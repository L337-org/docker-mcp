"""The files this server keeps for its tools: archives it saved, and folders it expanded them into.

A file given a destination by whoever asked for it is kept: it stays there until they delete it.  Any other is
temporary: in a folder of the server's own, deleted some hours after it was last used, or sooner to make room.  An
index says what was saved, so nothing else can be opened through it, and an archive that has changed since is refused.

Several servers may share the storage, as a client may start one for each session.  So the index is an SQLite database:
each change to it is one transaction, and a file is in its place before the index names it, and out of the index
before it is deleted.  Whatever a server that died left behind is in no index, and goes once it is old.

Nothing here is redacted, as it is not on its way to a client.
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any, Literal, NamedTuple

from docker.errors import DockerException
from docker.utils import parse_bytes

from docker_mcp import _hosts
from docker_mcp._env import read_env
from docker_mcp._failures import LIBRARY_FAILURE_TYPES
from docker_mcp._words import readable_size
from docker_mcp.backend._utils import (
    assert_host_writable,
    close_stream_quietly,
    refuse_missing_parent,
    write_atomically,
)
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError, ToolRefusalError

logger = logging.getLogger(__name__)

DIRECTORY_VAR = "DOCKER_MCP_SERVER_FILES_DIR"
LIMIT_VAR = "DOCKER_MCP_SERVER_FILES_LIMIT"
HOURS_VAR = "DOCKER_MCP_SERVER_FILES_HOURS"

# Of thirteen images, a whole container took up to 1.5 GB and most of them under 1.3; a folder out of one, up to 54 MB.
# So this holds a few of the largest there are, or hundreds of what is usually wanted.
DEFAULT_LIMIT = "5g"
DEFAULT_HOURS = 24.0

type Kind = Literal["archive", "folder"]

# The longest that saving or expanding one may take.  Each read has a time limit of its own, which a stream that never
# ends would not reach.
MOST_SECONDS = 60 * 60
# What is in the storage and in no index is a server's that died, once it is older than anything can take to save.
_LEFT_BEHIND_SECONDS = 2 * MOST_SECONDS
# A record of a kept file that is not there any more goes after this long; until then it may be on a disk not mounted.
_FORGET_SECONDS = 30 * 24 * 60 * 60
_LOCK_SECONDS = 30
_READ = 1024 * 1024
_VERSION = 1
_REFERENCE = re.compile(r"f[0-9a-f]{8}")

HOW_TO_FIND = 'Use action "list" of `file` for the stored files there are.'

_TABLE = """
CREATE TABLE IF NOT EXISTS stored (
    ref TEXT PRIMARY KEY, kind TEXT NOT NULL, path TEXT NOT NULL, kept INTEGER NOT NULL,
    container TEXT NOT NULL, inside TEXT, host TEXT NOT NULL, host_url TEXT NOT NULL, hosts TEXT NOT NULL,
    size INTEGER NOT NULL, files INTEGER NOT NULL, saved_at REAL NOT NULL, used_at REAL NOT NULL,
    made_from TEXT, sha256 TEXT, identity TEXT, held TEXT
)
"""


@dataclass(frozen=True)
class Origin:
    """Where a file came from.

    Attributes:
        container: the container's name.
        inside: the path in it that was downloaded, or None for its whole file system.
        host: the label of the host it is on.
        host_url: that host's address, since another server may give it another label.
    """

    container: str
    inside: str | None
    host: str
    host_url: str


@dataclass(frozen=True)
class Stored:
    """One file or folder the server saved.

    Attributes:
        ref: the short name tools pass it by.
        kind: an archive, or a folder one was expanded into.
        path: where it is.
        kept: whether whoever asked for it chose the place, so that it is theirs to delete.
        origin: where it came from.
        hosts: the addresses of the hosts that a folder's users may be on: all that its server could reach.
        size: how many bytes it takes.
        files: how many files are in it.
        saved_at: when, in seconds since 1970.
        used_at: when it was last used, in the same.
        made_from: the archive a folder was expanded from.
        held: why a temporary folder that was due to go may be in use, which could not be found out.
        made_room: the temporary files deleted to make room for it, known only as it is saved.
    """

    ref: str
    kind: Kind
    path: Path
    kept: bool
    origin: Origin
    hosts: tuple[str, ...]
    size: int
    files: int
    saved_at: float
    used_at: float
    made_from: str | None = None
    held: str | None = None
    made_room: tuple[str, ...] = ()


class Holder(NamedTuple):
    """Why a folder may not be deleted.

    Attributes:
        why: what uses it, or why that could not be found out.
        certain: whether it is in use, and not only possibly.
    """

    why: str
    certain: bool


# Says which of some folders are in use, or may be, by reference.  One it does not name is not.
type InUse = Callable[[Sequence[Stored]], Mapping[str, Holder]]


def _identity(found: os.stat_result) -> str:
    # What the file system changes whenever the contents do, so a file with the same has not to be read again.
    return json.dumps([found.st_size, found.st_mtime_ns, found.st_ctime_ns, found.st_ino, found.st_dev])


def _digest(handle: IO[bytes]) -> str:
    handle.seek(0)
    found = hashlib.sha256()
    while chunk := handle.read(_READ):
        found.update(chunk)
    handle.seek(0)
    return found.hexdigest()


def _delete(path: Path) -> None:
    # Out of the index already, so one that cannot be deleted now goes with what is left behind.
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not delete the temporary file %r, which is tried again later: %s", str(path), exc)


def _unwritable(path: Path, exc: OSError) -> CapabilityError:
    return CapabilityError(f"could not write to {str(path)!r}: {exc.strerror or exc}")


class Storage:
    """The stored files, in one directory.  Thread-safe, and safe to share with other servers."""

    def __init__(
        self,
        base: Path,
        *,
        limit: int,
        keep_seconds: float,
        in_use: InUse,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Say where it is.  Nothing is made there until something is saved.

        Args:
            base: the directory to make the storage in
            limit: the most bytes the temporary files may take together
            keep_seconds: how long after its last use a temporary file is deleted
            in_use: says which folders are in use, or may be
            clock: the time, in seconds since 1970
        """
        # A folder of its own, so that a shared one given as the base is left as it is.
        self.root = base / "docker-mcp-server"
        self.limit = limit
        self.keep_seconds = keep_seconds
        self._files = self.root / "files"
        self._index = self.root / "index.sqlite3"
        self._in_use = in_use
        self._clock = clock

    # --- the index --------------------------------------------------------------------------------------

    def _make(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        found = self.root.lstat()
        if not stat.S_ISDIR(found.st_mode) or (hasattr(os, "getuid") and found.st_uid != os.getuid()):
            raise CapabilityError(
                f"{str(self.root)!r}, where stored files go, is not a folder of this server's own user. Set "
                f"{DIRECTORY_VAR} to a directory that is."
            )
        if stat.S_IMODE(found.st_mode) & 0o077:
            self.root.chmod(0o700)
        self._files.mkdir(mode=0o700, exist_ok=True)

    @contextlib.contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        """One change to the index, which other servers see all of or none of.

        Yields:
            sqlite3.Connection: the index, with every other server kept waiting

        Raises:
            CapabilityError: the index cannot be made, read or written
        """
        try:
            self._make()
            # One for each change: they are few, and none is then shared between threads.
            index = sqlite3.connect(self._index, timeout=_LOCK_SECONDS, isolation_level=None)
        except OSError as exc:
            raise CapabilityError(
                f"the folder for stored files could not be made: {exc}. Set {DIRECTORY_VAR} to a directory this "
                "server can write to."
            ) from exc
        except sqlite3.Error as exc:
            raise CapabilityError(self._unreadable(exc)) from exc
        try:
            # By name and not by opening it: closing a file drops the locks this process has on it, SQLite's too.
            if stat.S_IMODE(self._index.stat().st_mode) & 0o077:
                self._index.chmod(0o600)
            index.row_factory = sqlite3.Row
            index.execute("BEGIN IMMEDIATE")
            [made_by] = index.execute("PRAGMA user_version").fetchone()
            if made_by not in (0, _VERSION):
                raise CapabilityError(
                    f"the stored files in {str(self.root)!r} are another version of this server's. Set "
                    f"{DIRECTORY_VAR} to another directory for this one."
                )
            if not made_by:
                index.execute(_TABLE)
                index.execute(f"PRAGMA user_version = {_VERSION}")
            yield index
            index.execute("COMMIT")
        except sqlite3.Error as exc:
            raise CapabilityError(self._unreadable(exc)) from exc
        finally:
            # Whatever was not committed is undone.
            index.close()

    def _unreadable(self, exc: sqlite3.Error) -> str:
        return f"the index of stored files, {str(self._index)!r}, could not be used: {exc}"

    def _rows(self, index: sqlite3.Connection, where: str = "", *values: Any) -> list[Stored]:
        # `where` is always one of this module's own.
        return [_from_row(row) for row in index.execute(f"SELECT * FROM stored {where}", values)]  # noqa: S608

    def _add(self, index: sqlite3.Connection, stored: Stored, sha256: str | None, identity: str | None) -> None:
        # One saved over another takes its place in the index too.
        index.execute("DELETE FROM stored WHERE path = ?", (str(stored.path),))
        origin = stored.origin
        values = (
            *(stored.ref, stored.kind, str(stored.path), stored.kept),
            *(origin.container, origin.inside, origin.host, origin.host_url, json.dumps(stored.hosts)),
            *(stored.size, stored.files, stored.saved_at, stored.used_at),
            *(stored.made_from, sha256, identity, stored.held),
        )
        index.execute(f"INSERT INTO stored VALUES ({', '.join('?' * len(values))})", values)  # noqa: S608

    # --- finding them -----------------------------------------------------------------------------------

    def _is_due(self, stored: Stored) -> bool:
        return not stored.kept and stored.used_at + self.keep_seconds <= self._clock()

    def expires_at(self, stored: Stored) -> float | None:
        """When a temporary file will be deleted unless it is used first.

        Args:
            stored: the file

        Returns:
            float or None: seconds since 1970, or None for one that is kept or is due already
        """
        return None if stored.kept or self._is_due(stored) else stored.used_at + self.keep_seconds

    def all(self) -> list[Stored]:
        """Every stored file, the last used first.

        Returns:
            list: the files, without the temporary archives whose time is up
        """
        if not self._index.exists():
            return []
        with self._transaction() as index:
            found = self._rows(index, "ORDER BY used_at DESC, saved_at DESC")
        # A folder whose time is up may be in use, so it is there until that is known.
        return [stored for stored in found if stored.kind == "folder" or not self._is_due(stored)]

    def used(self) -> int:
        """How much the temporary files take.

        Returns:
            int: bytes
        """
        return sum(stored.size for stored in self.all() if not stored.kept)

    def find(self, name: str) -> Stored:
        """A stored file.

        Args:
            name: its reference, or its path

        Returns:
            Stored: the file

        Raises:
            ToolInputError: this server has saved no such file, or has deleted it
        """
        path = None if is_reference(name) else _absolute(name)
        for stored in self.all():
            if name == stored.ref or (path is not None and path == stored.path):
                return stored
        raise ToolInputError(
            "there is no stored file by that name: only what this server saved can be used, and a temporary one is "
            f"deleted {self.keep_seconds / 3600:g} hours after its last use, or sooner to make room. {HOW_TO_FIND}"
        )

    @contextlib.contextmanager
    def opened(self, stored: Stored) -> Generator[tuple[IO[bytes], Stored]]:
        """An archive to read, once it is known to be what was saved, and noted as used.

        Args:
            stored: the archive

        Yields:
            tuple: the archive to read, and what the index now says of it

        Raises:
            ToolInputError: it is a folder, is not there any more, or has changed since it was saved
        """
        if stored.kind == "folder":
            archive = f"use the archive it was made from, {stored.made_from!r}, if that is still stored"
            raise ToolInputError(f"{stored.ref!r} is a folder, and this takes an archive: {archive}.")
        try:
            # Anything else in its place may never answer.
            if not stat.S_ISREG(stored.path.stat().st_mode):
                raise ToolInputError(self._changed(stored))
            handle = stored.path.open("rb")
        except OSError as exc:
            why = f"{stored.ref!r} cannot be read at {str(stored.path)!r}: {exc.strerror or exc}."
            raise ToolInputError(why) from exc
        with handle:
            identity = _identity(os.fstat(handle.fileno()))
            with self._transaction() as index:
                row = index.execute("SELECT sha256, identity FROM stored WHERE ref = ?", (stored.ref,)).fetchone()
            # Reading a large one takes seconds, so other servers are not kept waiting for it.
            if row is None or (identity != row["identity"] and _digest(handle) != row["sha256"]):
                raise ToolInputError(self._changed(stored))
            now = self._clock()
            with self._transaction() as index:
                index.execute("UPDATE stored SET used_at = ?, identity = ? WHERE ref = ?", (now, identity, stored.ref))
            yield handle, replace(stored, used_at=now)

    def _changed(self, stored: Stored) -> str:
        return (
            f"{stored.ref!r}, at {str(stored.path)!r}, is not what this server saved there: it has changed since. "
            "Download it again to use it."
        )

    def problem(self, stored: Stored) -> str | None:
        """What is wrong with a stored file, as far as can be told without reading it.

        Args:
            stored: the file

        Returns:
            str or None: the problem
        """
        try:
            size = stored.path.stat().st_size
        except OSError:
            return "not there any more"
        return "changed since it was saved" if stored.kind == "archive" and size != stored.size else None

    # --- saving them -----------------------------------------------------------------------------------

    def _new(self) -> str:
        # Long enough that one deleted is not taken for one saved later, and that a path holds it by nothing else.
        return f"f{secrets.token_hex(4)}"

    def save_archive(  # noqa: DOC503 - made by `_unwritable`
        self,
        chunks: Iterable[bytes],
        origin: Origin,
        count: Callable[[IO[bytes]], int],
        dest_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> Stored:
        """Save an archive as it arrives.

        Args:
            chunks: its bytes; closed afterwards if it can be
            origin: where it came from
            count: counts the files in it, or raises if it is not whole
            dest_path: where to keep it, or None for a temporary one
            overwrite: whether to replace a file that is there

        Returns:
            Stored: the archive

        Raises:
            CapabilityError: it could not be written
        """
        try:
            ref, kept = self._new(), dest_path is not None
            path = self._chosen(dest_path, overwrite) if dest_path is not None else self._files / f"{ref}.tar"
            self._ready()
            found = hashlib.sha256()
            counted: list[int] = []
            size = write_atomically(
                self._limited(chunks, found, None if kept else self.limit),
                path,
                # Before it is put in its place, so that one cut short does not replace one that is whole.
                check=lambda handle: counted.append(count(handle)),
            )
            identity = _identity(path.stat())
        except LIBRARY_FAILURE_TYPES:
            raise  # some of these are `OSError` too, and are Docker's
        except OSError as exc:
            raise _unwritable(Path(dest_path) if dest_path else self._files, exc) from exc
        finally:
            close_stream_quietly(chunks)
        now = self._clock()
        stored = Stored(ref, "archive", path, kept, origin, _reachable(), size, counted[0], now, now)
        return self._committed(stored, found.hexdigest(), identity)

    def save_folder(  # noqa: DOC503 - made by `_unwritable`
        self, archive: Stored, expand: Callable[[Path], tuple[int, int]], dest_path: str | None = None
    ) -> Stored:
        """Save a folder made from an archive.  Nothing of it is left if that fails.

        Args:
            archive: the archive
            expand: fills an empty folder, and gives how many bytes and files it put there
            dest_path: where to keep it, or None for a temporary one

        Returns:
            Stored: the folder

        Raises:
            CapabilityError: it could not be written
        """
        ref, kept = self._new(), dest_path is not None
        path = self._chosen(dest_path, None) if dest_path is not None else self._files / ref
        self._ready()
        filling = path.with_name(f".{path.name}.{ref}.partial")
        try:
            filling.mkdir(mode=0o700)
            try:
                size, files = expand(filling)
                # Private either way: a temporary one is inside a private folder.  A container it is mounted in sees
                # only the folder itself, and may run as another user.
                filling.chmod(0o700 if kept else 0o755)
                filling.rename(path)
            except BaseException:
                shutil.rmtree(filling, ignore_errors=True)
                raise
        except OSError as exc:
            raise _unwritable(path, exc) from exc
        now = self._clock()
        stored = Stored(ref, "folder", path, kept, archive.origin, _reachable(), size, files, now, now, archive.ref)
        return self._committed(stored, None, None)

    def _ready(self) -> None:
        # Before anything is written, so that what cannot be entered in the index is not saved, least of all over
        # something else.
        with self._transaction():
            pass
        self.sweep(folders=False)

    def check_new_folder(self, dest_path: str) -> None:
        """Refuse a path a folder could not be kept at, before spending time on what goes in it.

        Args:
            dest_path: the path
        """
        self._chosen(dest_path, None)

    def _chosen(self, dest_path: str, overwrite: bool | None) -> Path:
        # `overwrite` is None for a folder, which never replaces anything.
        path = _absolute(dest_path)
        if path.is_relative_to(self.root) or path.resolve().is_relative_to(self.root.resolve()):
            raise ToolInputError("`dest_path` is in the server's own folder: leave it out for a temporary file.")
        assert_host_writable(str(path))
        if path.is_dir():
            advice = "give one that does not exist yet" if overwrite is None else "give the path of the file to write"
            raise ToolInputError(f"{str(path)!r} is a folder that is there already: {advice}.")
        if os.path.lexists(path) and not overwrite:
            advice = "give another" if overwrite is None else "give another, or `overwrite` to replace it"
            raise ToolInputError(f"{str(path)!r} is there already: {advice}.")
        refuse_missing_parent(path)
        return path

    def _limited(self, chunks: Iterable[bytes], found: Any, limit: int | None) -> Iterator[bytes]:
        give_up, written, arriving = time.monotonic() + MOST_SECONDS, 0, iter(chunks)
        while True:
            try:
                chunk = next(arriving, None)
            except LIBRARY_FAILURE_TYPES:
                raise
            except OSError as exc:
                # A socket's own.  Told apart here from one of the disk's.
                raise RemoteFailureError(f"it stopped arriving, and nothing was saved: {exc}") from exc
            if chunk is None:
                return
            written += len(chunk)
            if limit is not None and written > limit:
                raise self._no_room("it is larger than")
            if time.monotonic() > give_up:
                raise RemoteFailureError(f"it was stopped after {MOST_SECONDS // 60} minutes, and nothing was saved.")
            found.update(chunk)
            yield chunk

    def _no_room(self, why: str) -> ToolInputError:
        return ToolInputError(
            f"{why} the {readable_size(self.limit)} there is for temporary files, so nothing was saved. Give a "
            f"`dest_path` to keep it elsewhere, delete temporary files, or have the user raise {LIMIT_VAR}."
        )

    def _committed(  # noqa: DOC503 - anything else is raised again as it is
        self, stored: Stored, sha256: str | None, identity: str | None
    ) -> Stored:
        """Enter a file that is in its place in the index, once there is room for it.

        Args:
            stored: the file
            sha256: the digest of an archive
            identity: what its file system says of it

        Returns:
            Stored: the file, with what was deleted for it

        Raises:
            CapabilityError: the index could not be written
        """
        try:
            gone = self._enter(stored, sha256, identity)
        except CapabilityError as exc:
            if stored.kept:
                # Not deleted, as it may have replaced something.
                raise CapabilityError(f"{exc}. It was written to {str(stored.path)!r}, but no tool can use it") from exc
            _delete(stored.path)
            raise
        except BaseException:
            _delete(stored.path)
            raise
        for deleted in gone:
            _delete(deleted.path)
        return replace(stored, made_room=tuple(deleted.ref for deleted in gone))

    def _enter(self, stored: Stored, sha256: str | None, identity: str | None) -> list[Stored]:
        if stored.kept:
            with self._transaction() as index:
                self._add(index, stored, sha256, identity)
            return []
        held: Mapping[str, Holder] = {}
        asked: set[str] = set()
        while True:
            with self._transaction() as index:
                temporary = self._rows(index, "WHERE NOT kept ORDER BY used_at")
                over = sum(other.size for other in temporary) + stored.size - self.limit
                unknown = {other.ref for other in temporary if other.kind == "folder"} - asked
                gone: list[Stored] = []
                for other in temporary:
                    # The least recently used go first, so one that may be in use is asked about, not passed over.
                    if over <= 0 or other.ref in unknown:
                        break
                    if other.ref not in held:
                        gone.append(other)
                        over -= other.size
                if over <= 0:
                    index.executemany("DELETE FROM stored WHERE ref = ?", [(other.ref,) for other in gone])
                    self._add(index, stored, sha256, identity)
                    return gone
            if not unknown:
                raise self._no_room("even with every other that is not in use deleted, it would not fit in")
            # Asking a host can take seconds, so other servers are not kept waiting for it.
            held = {**held, **self._in_use([other for other in temporary if other.ref in unknown])}
            asked |= unknown

    # --- deleting them -----------------------------------------------------------------------------------

    def delete(self, stored: Stored) -> None:
        """Delete a temporary file.

        Args:
            stored: the file

        Raises:
            ToolRefusalError: it is kept
            ToolInputError: it is in use, or may be
        """
        if stored.kept:
            raise ToolRefusalError(
                f"{stored.ref!r} was given a place of its own, {str(stored.path)!r}, so it is the user's to delete."
            )
        if stored.kind == "folder" and (holder := self._in_use([stored]).get(stored.ref)):
            raise ToolInputError(f"{stored.ref!r} was not deleted: {holder.why}.")
        with self._transaction() as index:
            index.execute("DELETE FROM stored WHERE ref = ?", (stored.ref,))
        _delete(stored.path)

    def sweep(self, *, folders: bool = True) -> None:
        """Delete the temporary files whose time is up and that are not in use, and what dead servers left.

        Args:
            folders: whether to delete folders too, which means asking every host whether they are in use
        """
        if not self._index.exists():
            return
        now = self._clock()
        with self._transaction() as index:
            due = [stored for stored in self._rows(index, "WHERE NOT kept") if self._is_due(stored)]
            gone = [stored for stored in due if stored.kind == "archive"]
            index.executemany("DELETE FROM stored WHERE ref = ?", [(stored.ref,) for stored in gone])
            for stored in self._rows(index, "WHERE kept AND used_at < ?", now - _FORGET_SECONDS):
                if not stored.path.exists():
                    index.execute("DELETE FROM stored WHERE ref = ?", (stored.ref,))
            known = {stored.path.name for stored in self._rows(index, "WHERE NOT kept")}
            old = [path for path in self._files.iterdir() if path.name not in known and _age(path, now) > 0]
        if folders and (due := [stored for stored in due if stored.kind == "folder"]):
            gone += self._not_in_use(due)
        for path in [*(stored.path for stored in gone), *old]:
            _delete(path)

    def _not_in_use(self, due: list[Stored]) -> list[Stored]:
        held = self._in_use(due)
        gone: list[Stored] = []
        with self._transaction() as index:
            used_at = {stored.ref: stored.used_at for stored in self._rows(index)}
            for stored in due:
                if used_at.get(stored.ref) != stored.used_at:
                    continue  # used, or deleted, while the hosts were asked
                holder = held.get(stored.ref)
                if holder is None:
                    index.execute("DELETE FROM stored WHERE ref = ?", (stored.ref,))
                    gone.append(stored)
                    continue
                # Being in use is using it, so its time starts again.
                last, why = (self._clock(), None) if holder.certain else (stored.used_at, holder.why)
                index.execute("UPDATE stored SET held = ?, used_at = ? WHERE ref = ?", (why, last, stored.ref))
        return gone


def _age(path: Path, now: float) -> float:
    # How long past being taken for left behind.
    try:
        found = path.lstat()
        # Expanding gives a folder the times in the archive, so the change of its own entry counts too.
        return now - max(found.st_mtime, found.st_ctime) - _LEFT_BEHIND_SECONDS
    except OSError:
        return 0


def is_reference(name: str) -> bool:
    """Whether a name is a stored file's reference, and not a path.

    Args:
        name: what was given

    Returns:
        bool: whether it is one, stored or not
    """
    return _REFERENCE.fullmatch(name) is not None


def _absolute(path: str) -> Path:
    # `os.path` leaves an unknown `~user` alone, where pathlib raises a bare RuntimeError.
    return Path(os.path.abspath(os.path.expanduser(path)))


def _reachable() -> tuple[str, ...]:
    return tuple(_hosts.resolve(label).url or "" for label in _hosts.labels())


def _from_row(row: sqlite3.Row) -> Stored:
    return Stored(
        ref=row["ref"],
        kind=row["kind"],
        path=Path(row["path"]),
        kept=bool(row["kept"]),
        origin=Origin(row["container"], row["inside"], row["host"], row["host_url"]),
        hosts=tuple(json.loads(row["hosts"])),
        size=row["size"],
        files=row["files"],
        saved_at=row["saved_at"],
        used_at=row["used_at"],
        made_from=row["made_from"],
        held=row["held"],
    )


# --- the storage of this server -------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """What the operator chose.

    Attributes:
        base: the directory to make the storage in.
        limit: the most bytes the temporary files may take together, and one expanded folder.
        hours: how long after its last use a temporary file is deleted.
    """

    base: Path
    limit: int
    hours: float


def _default_base() -> Path:
    # Under the home directory, which Docker Desktop shares with its containers, so an expanded folder can be mounted.
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    given = os.environ.get("XDG_STATE_HOME") or ""
    return Path(given) if os.path.isabs(given) else Path.home() / ".local" / "state"


def _parsed() -> Settings:
    # Empty is what a client's form sends for a setting left blank.
    size, hours = (read_env(LIMIT_VAR) or "").strip() or DEFAULT_LIMIT, (read_env(HOURS_VAR) or "").strip()
    try:
        limit = int(parse_bytes(size))
    except DockerException as exc:
        raise ToolInputError(f"{LIMIT_VAR} must be a size such as `5g`") from exc
    try:
        keep = float(hours) if hours else DEFAULT_HOURS
    except ValueError as exc:
        raise ToolInputError(f"{HOURS_VAR} must be a number of hours") from exc
    if limit <= 0 or not 0 < keep < float("inf"):
        raise ToolInputError(f"{LIMIT_VAR if limit <= 0 else HOURS_VAR} must be more than 0")
    base = (read_env(DIRECTORY_VAR) or "").strip()
    return Settings(_absolute(base) if base else _default_base(), limit, keep)


_settings: Settings | None = None


def load() -> None:
    """Read the settings and pin them.  Call once at startup, before the tools are imported.

    Raises:
        SystemExit: one is malformed, so the server must not start
    """
    global _settings
    try:
        _settings = _parsed()
    except ToolInputError as exc:
        print(f"docker-mcp-server: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc


def settings() -> Settings:
    """The settings in effect.

    Returns:
        Settings: as `load` read them
    """
    return _settings or _parsed()
