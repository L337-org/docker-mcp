"""The archives this server keeps for its tools.

One given a destination by whoever asked for it is kept: it is an ordinary tar there until they delete it.  Any other
is temporary: compressed, in a folder of the server's own, and deleted some hours after it was last used, or sooner to
make room.  An index says what was saved, so nothing else can be opened through it, and an archive that has changed
since is refused.

That folder is for this server alone, so what is in it is never given out as a path.  An archive holds links, owners
and names that differ only by case as they were in the container, whatever this machine's disk makes of them.  What
Docker or the user is to have is written outside it, by `place` or as a kept archive.

Several servers may share the storage, as a client may start one for each session.  So the index is an SQLite database:
each change to it is one transaction, and a file is in its place before the index names it, and out of the index
before it is deleted.  Whatever a server that died left behind is in no index, and goes once it is old.

Nothing here is redacted, as it is not on its way to a client.
"""

import contextlib
import functools
import hashlib
import io
import itertools
import json
import logging
import os
import posixpath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from compression import zstd
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any, cast

from docker_mcp._env import read_env
from docker_mcp._failures import LIBRARY_FAILURE_TYPES
from docker_mcp._words import readable_size
from docker_mcp.backend._utils import (
    assert_host_writable,
    close_stream_quietly,
    write_atomically,
)
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError, ToolRefusalError

logger = logging.getLogger(__name__)

DIRECTORY_VAR = "DOCKER_MCP_SERVER_FILES_DIR"
LIMIT_VAR = "DOCKER_MCP_SERVER_FILES_LIMIT_GB"
HOURS_VAR = "DOCKER_MCP_SERVER_FILES_KEEP_HOURS"

_GB = 1024**3
# Of thirteen images a whole container took up to 1.5 GB, and compressed about a third of that.  A folder out of one
# took up to 54 MB.  So this holds twenty of the largest there are, or thousands of what is usually wanted.
DEFAULT_LIMIT = 10 * _GB
DEFAULT_HOURS = 24.0
# Nothing is saved that would leave less than this on its disk, which in a container is Docker's own.
LEAVE_FREE = _GB
# How much is written before that is looked at again.
_LOOK_EVERY = 64 * 1024 * 1024
_CHUNK = 1024 * 1024
# The least effort that still makes a container a third of its size: it keeps up with what Docker sends.
_ZSTD_LEVEL = 3

# The longest that saving or expanding one may take.  Each read has a time limit of its own, which a stream that never
# ends would not reach.
MOST_SECONDS = 60 * 60
# What is in the storage and in no index is a server's that died, once it is older than anything can take to save.
_LEFT_BEHIND_SECONDS = 2 * MOST_SECONDS
# A reference to a kept file whose folder is not there either goes after this long, as it may be on a disk not mounted.
_FORGET_SECONDS = 30 * 24 * 60 * 60
_LOCK_SECONDS = 30
_READ = 1024 * 1024
_VERSION = 1
_REFERENCE = re.compile(r"f[0-9a-f]{8}")
# What is being made in a folder outside the storage, until it is put in place there.
_PREFIX, _PARTIAL = ".docker-mcp-server.", ".partial"
_MAKING = re.compile(re.escape(_PREFIX) + r"\w+" + re.escape(_PARTIAL))
# What a server has in the storage, in the index or on its way there.
_OURS = re.compile(r"f[0-9a-f]{8}\.tar\.zst|\.f[0-9a-f]{8}\.tar\.zst\.\w+\.partial")
# What Windows allows in no file name, and Docker not in what it is told to mount, for `:`.
_NOT_IN_A_NAME = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
# Of the 255 bytes most file systems allow, as what is being written has a longer name until it is done.
_MOST_OF_A_NAME = 200

HOW_TO_FIND = 'Use action "list" of `file` for the stored files there are.'

_TABLE = """
CREATE TABLE IF NOT EXISTS stored (
    ref TEXT PRIMARY KEY, path TEXT NOT NULL, kept INTEGER NOT NULL,
    container TEXT NOT NULL, inside TEXT, host TEXT NOT NULL, host_url TEXT NOT NULL,
    size INTEGER NOT NULL, takes INTEGER NOT NULL, files INTEGER NOT NULL,
    saved_at REAL NOT NULL, used_at REAL NOT NULL, sha256 TEXT NOT NULL, identity TEXT NOT NULL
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
    """One archive the server saved.

    Attributes:
        ref: the short name tools pass it by.
        path: where it is.  Not to be given out for one that is temporary.
        kept: whether whoever asked for it chose the place, so that it is theirs to delete.
        origin: where it came from.
        size: how many bytes the archive is.
        takes: how many it takes on disk, which for a temporary one is fewer.
        files: how many files are in it.
        saved_at: when, in seconds since 1970.
        used_at: when it was last used, in the same.
        made_room: the temporary files deleted to make room for it, known only as it is saved.
        tops: what is at the top of it, known only then too.
    """

    ref: str
    path: Path
    kept: bool
    origin: Origin
    size: int
    takes: int
    files: int
    saved_at: float
    used_at: float
    made_room: tuple[str, ...] = ()
    tops: tuple[str, ...] = ()


class Unpacked(zstd.ZstdFile):
    """A compressed archive, read as the archive it was."""

    def __init__(self, compressed: IO[bytes], size: int) -> None:
        """Read from one.

        Args:
            compressed: the file
            size: how many bytes the archive is
        """
        super().__init__(compressed, "rb")
        self._whole = size

    def __len__(self) -> int:  # noqa: DOC201
        """How much there is, which is what an HTTP request sending it is to say."""
        return self._whole

    def fileno(self) -> int:  # noqa: DOC201 - it never returns
        """There is none: the one beneath is of the compressed file, whose size would be taken for this one's.

        Raises:
            io.UnsupportedOperation: always
        """
        raise io.UnsupportedOperation("fileno")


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


def file_name(called: str) -> str:
    """What to call a file, whatever a container calls it.

    Args:
        called: the name there

    Returns:
        str: the same, but for what a file system may refuse
    """
    name = called.encode("utf-8", "replace")[:_MOST_OF_A_NAME].decode("utf-8", "ignore")
    return _NOT_IN_A_NAME.sub("_", name).rstrip(". ") or "_"


def _archive_name(origin: Origin) -> str:
    base = posixpath.basename(posixpath.normpath(origin.inside or "/"))
    return f"{file_name(f'{origin.container}-{base}' if base else origin.container)}.tar"


@contextlib.contextmanager
def _made(folder: Path) -> Generator[None]:
    """Have a folder there, and not leave it there if nothing comes of that.

    Args:
        folder: the folder, which may be there already

    Yields:
        None: once it is there
    """
    missing = [each for each in (folder, *folder.parents) if not each.exists()]
    try:
        folder.mkdir(parents=True, exist_ok=True)
        yield
        missing.clear()
    finally:
        for each in missing:
            # What somebody else has put something in since stays.
            with contextlib.suppress(OSError):
                each.rmdir()


def _free(path: Path) -> int | None:
    """How much space is left on a disk.

    Args:
        path: a path on it, which need not be there yet

    Returns:
        int or None: bytes, or None where it cannot be found out
    """
    there = next((folder for folder in (path, *path.parents) if folder.is_dir()), path)
    try:
        return shutil.disk_usage(there).free
    except OSError as exc:
        logger.debug("the space left at %r could not be found out: %s", str(there), exc)
        return None


def refuse_to_fill(path: Path, size: int = 0) -> None:
    """Refuse to write something that would fill the disk.

    Args:
        path: where it is to go
        size: how many bytes are still to be written

    Raises:
        ToolInputError: too little would be left
    """
    free = _free(path)
    if free is not None and free - size < LEAVE_FREE:
        raise ToolInputError(
            f"the disk has {readable_size(free)} free, and this would leave less than the {readable_size(LEAVE_FREE)} "
            "that is always left, so nothing was saved. Delete temporary files, give a `dest_dir` on another disk, or "
            "tell the user."
        )


def _refuse_unless_empty(folder: Path) -> None:
    # What another server is making there has no name of its own yet, and is judged when that is put in place.
    there = [] if not folder.exists() else [each.name for each in folder.iterdir() if not _MAKING.fullmatch(each.name)]
    if there:
        raise ToolInputError(
            f"what is in a folder, without the folder, goes only in one that is new or empty, and {str(folder)!r} has "
            f"{len(there):,} in it, such as {min(there)!r}. Give another `dest_dir`."
        )


def _unwritable(path: Path, exc: OSError) -> CapabilityError:
    return CapabilityError(f"could not write to {str(path)!r}: {exc.strerror or exc}")


class Storage:
    """The stored files, in one directory.  Thread-safe, and safe to share with other servers."""

    def __init__(self, base: Path, *, limit: int, keep_seconds: float, clock: Callable[[], float] = time.time) -> None:
        """Say where it is.  Nothing is made there until something is saved.

        Args:
            base: the directory to make the storage in
            limit: the most bytes the temporary files may take together, however much room there is
            keep_seconds: how long after its last use a temporary file is deleted
            clock: the time, in seconds since 1970
        """
        # A folder of its own, so that a shared one given as the base is left as it is.
        self.root = base / "docker-mcp-server"
        self._limit = limit
        self.keep_seconds = keep_seconds
        self._files = self.root / "files"
        self._index = self.root / "index.sqlite3"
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
        # What is not this server's is deleted from there, so it must not be a folder that was somebody's already.
        if not self._index.exists() and any(not _OURS.fullmatch(path.name) for path in self._files.iterdir()):
            raise CapabilityError(
                f"{str(self._files)!r}, where stored files go, has files in it that are not this server's. Set "
                f"{DIRECTORY_VAR} to another directory."
            )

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

    def _add(self, index: sqlite3.Connection, stored: Stored, sha256: str, identity: str) -> None:
        # One saved over another takes its place in the index too, and one that is moved its own.
        index.execute("DELETE FROM stored WHERE path = ? OR ref = ?", (str(stored.path), stored.ref))
        origin = stored.origin
        values = (
            *(stored.ref, str(stored.path), stored.kept),
            *(origin.container, origin.inside, origin.host, origin.host_url),
            *(stored.size, stored.takes, stored.files, stored.saved_at, stored.used_at),
            *(sha256, identity),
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
            float or None: seconds since 1970, or None for one that is kept
        """
        return None if stored.kept else stored.used_at + self.keep_seconds

    def all(self) -> list[Stored]:
        """Every stored file, the last used first.

        Returns:
            list: the files, without the temporary ones whose time is up
        """
        if not self._index.exists():
            return []
        with self._transaction() as index:
            found = self._rows(index, "ORDER BY used_at DESC, saved_at DESC")
        return [stored for stored in found if not self._is_due(stored)]

    def used(self) -> int:
        """How much the temporary files take.

        Returns:
            int: bytes
        """
        if not self._index.exists():
            return 0
        with self._transaction() as index:
            return sum(stored.takes for stored in self._rows(index, "WHERE NOT kept") if not self._is_due(stored))

    @property
    def limit(self) -> int:  # noqa: DOC201 - an attribute
        """The most bytes the temporary files may take together, and the files of one that is expanded."""
        return self._most(self.used())

    def _most(self, used: int) -> int:
        free = _free(self.root)
        # What they take now is room for them too, or the limit would fall as they were saved.
        return self._limit if free is None else min(self._limit, (free + used) // 2)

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
    def opened(self, stored: Stored, *, whole: bool = False) -> Generator[tuple[IO[bytes], Stored]]:
        """An archive to read, once it is known to be what was saved, and noted as used.

        Args:
            stored: the archive
            whole: whether to read all of it first, and refuse one that is not, byte for byte, what Docker sent.
                Otherwise that is done only where its size, times or inode have changed, which damage to a disk does not

        Yields:
            tuple: the archive to read, and what the index now says of it

        Raises:
            ToolInputError: it is not there any more, or has changed since it was saved
        """
        try:
            # Anything else in its place may never answer.
            if not stat.S_ISREG(stored.path.stat().st_mode):
                raise ToolInputError(self._changed(stored))
            handle = stored.path.open("rb")
        except OSError as exc:
            why = f"{_called(stored)} cannot be read: {exc.strerror or exc}."
            raise ToolInputError(why) from exc
        with handle:
            identity = _identity(os.fstat(handle.fileno()))
            with self._transaction() as index:
                row = index.execute("SELECT sha256, identity FROM stored WHERE ref = ?", (stored.ref,)).fetchone()
            # Reading a large one takes seconds, so other servers are not kept waiting for it.
            changed = row is None
            if not changed and (whole or identity != row["identity"]):
                changed = self._arrived_as(handle, stored) != row["sha256"]
            if changed:
                raise ToolInputError(self._changed(stored))
            now = self._clock()
            with self._transaction() as index:
                index.execute("UPDATE stored SET used_at = ?, identity = ? WHERE ref = ?", (now, identity, stored.ref))
            found = handle if stored.kept else Unpacked(handle, stored.size)
            yield cast(IO[bytes], found), replace(stored, used_at=now)

    @staticmethod
    def _arrived_as(handle: IO[bytes], stored: Stored) -> str | None:
        """The SHA-256 of an archive as it was before it was compressed.

        Args:
            handle: the file, which is left at its start
            stored: what is known of it

        Returns:
            str or None: the digest, or None if it cannot be read as an archive
        """
        try:
            return _digest(handle if stored.kept else cast(IO[bytes], Unpacked(handle, stored.size)))
        except zstd.ZstdError, EOFError:
            return None
        finally:
            handle.seek(0)

    def _changed(self, stored: Stored) -> str:
        return (
            f"{_called(stored)} is not what this server saved there: it has changed since. Download it again to use it."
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
        return "changed since it was saved" if size != stored.takes else None

    # --- saving them -----------------------------------------------------------------------------------

    def _new(self) -> str:
        # Long enough that one deleted is not taken for one saved later, and that a path holds it by nothing else.
        return f"f{secrets.token_hex(4)}"

    def save_archive(  # noqa: DOC503 - made by `_unwritable`
        self,
        chunks: Iterable[bytes],
        origin: Origin,
        count: Callable[[IO[bytes]], int],
        dest_dir: str | None = None,
        *,
        overwrite: bool = False,
        instead_of: Stored | None = None,
    ) -> Stored:
        """Save an archive as it arrives.

        Args:
            chunks: its bytes; closed afterwards if it can be
            origin: where it came from
            count: counts the files in it, or raises if it is not whole
            dest_dir: the folder to keep it in, or None for a temporary one
            overwrite: whether to replace a file of the same name, which otherwise gives this one a number
            instead_of: the stored archive this is, whose reference it takes over; that one's file is still there

        Returns:
            Stored: the archive

        Raises:
            CapabilityError: it could not be written
        """
        try:
            ref, kept = instead_of.ref if instead_of else self._new(), dest_dir is not None
            folder = self.folder(dest_dir) if dest_dir is not None else self._files
            path = folder / f"{'.' * kept}{ref}.tar{'' if kept else '.zst'}"
            crowded = self._ready()
            found, sizes, counted = hashlib.sha256(), list[int](), list[int]()
            # Its digest is of what Docker sent and not of what is written, so a fault in between shows.
            arriving = _digested(_arriving(chunks, sizes), found)
            with _made(folder):
                takes = write_atomically(
                    self._checked(arriving if kept else _compressed(arriving), path, None if kept else self.limit),
                    path,
                    # Before it is put in its place, so that one cut short does not replace one that is whole.
                    check=lambda handle: counted.append(
                        count(handle if kept else cast(IO[bytes], Unpacked(handle, sum(sizes))))
                    ),
                )
                if kept:
                    path = self._put(path, folder / _archive_name(origin), overwrite=overwrite)
            identity = _identity(path.stat())
        except LIBRARY_FAILURE_TYPES:
            raise  # some of these are `OSError` too, and are Docker's
        except OSError as exc:
            raise _unwritable(Path(dest_dir) if dest_dir else self._files, exc) from exc
        finally:
            close_stream_quietly(chunks)
        now = self._clock()
        stored = Stored(ref, path, kept, origin, sum(sizes), takes, counted[0], now, now)
        stored = self._committed(stored, found.hexdigest(), identity)
        return replace(stored, made_room=(*crowded, *stored.made_room))

    def keep(
        self, stored: Stored, dest_dir: str, count: Callable[[IO[bytes]], int], *, overwrite: bool = False
    ) -> Stored:
        """Move a temporary archive outside the storage, as an ordinary tar, where it is kept.

        Args:
            stored: the archive
            dest_dir: the folder to keep it in
            count: counts the files in it, or raises if it is not whole
            overwrite: whether to replace a file of the same name, which otherwise gives this one a number

        Returns:
            Stored: the archive where it is now, by the same reference

        Raises:
            ToolInputError: it is kept already
        """
        if stored.kept:
            raise ToolInputError(f"{_called(stored)} is kept already, and is the user's own to copy or move.")
        with self.opened(stored, whole=True) as (archive, found):
            chunks = iter(functools.partial(archive.read, _CHUNK), b"")
            kept = self.save_archive(chunks, found.origin, count, dest_dir, overwrite=overwrite, instead_of=found)
        # Only now, as Windows does not delete a file that is open.
        _delete(stored.path)
        return kept

    def place[T](  # noqa: DOC503 - made by `_unwritable`
        self, dest_dir: str, make: Callable[[Callable[[str | None], Path]], T]
    ) -> tuple[Path, T]:
        """Put a file or folder outside the storage, for the user or Docker.  Nothing of it is left if that fails.

        Args:
            dest_dir: the folder to put it in, which is made if it is not there
            make: makes it, at the path it is given for the name it says it is to have, which it asks for once; the
                name is None for a folder whose contents are to be put there without it

        Returns:
            tuple: where it is, and what `make` returned

        Raises:
            CapabilityError: it could not be written
        """
        folder, places = self.folder(dest_dir), list[Path]()
        try:
            # In the folder itself, so that putting it in place is a rename, and where nobody else can look till then.
            with (
                _made(folder),
                tempfile.TemporaryDirectory(
                    dir=folder, prefix=_PREFIX, suffix=_PARTIAL, ignore_cleanup_errors=True
                ) as making,
            ):

                def called(name: str | None) -> Path:
                    if name is None:
                        _refuse_unless_empty(folder)
                    places.append(folder if name is None else folder / file_name(name))
                    return Path(making) / "made"

                told = make(called)
                if places[0] == folder:
                    self._put_all(Path(making) / "made", folder)
                else:
                    places[0] = self._put(Path(making) / "made", places[0])
        except OSError as exc:
            raise _unwritable(places[0] if places else folder, exc) from exc
        return places[0], told

    def _put(self, made: Path, wanted: Path, *, overwrite: bool = False) -> Path:
        """Put what was made where it is to be, under the first name that is free.

        Args:
            made: where it is now, in the same file system
            wanted: where it is to be, which gets a number if something is there
            overwrite: whether to replace a file there instead

        Returns:
            Path: where it is
        """
        base, extension = (wanted.name, "") if made.is_dir() else (wanted.stem, wanted.suffix)
        numbered = (wanted.with_name(f"{base}-{number}{extension}") for number in itertools.count(2))
        try:
            # One server at a time, or two could find the same name free and one lose what it saved.
            with self._transaction():
                free = (
                    path
                    for path in itertools.chain([wanted], numbered)
                    if not os.path.lexists(path) or (overwrite and not path.is_dir())
                )
                path = next(free)
                os.replace(made, path)
        finally:
            _delete(made)  # which is not there if it was put in place
        return path

    def _put_all(self, made: Path, folder: Path) -> None:
        """Put what is in a folder that was made in another, which must be empty: all of it, or none.

        Not the folder itself in its place: that may be mounted, or where whoever asked is working.

        Args:
            made: the folder that was made, in the same file system
            folder: the one to put its contents in

        Raises:
            OSError: one could not be put there
        """
        put: list[Path] = []
        with self._transaction():
            _refuse_unless_empty(folder)
            try:
                for each in list(made.iterdir()):
                    os.replace(each, folder / each.name)
                    put.append(folder / each.name)
            except OSError:
                for each in put:
                    _delete(each)
                raise

    def _ready(self) -> tuple[str, ...]:
        # Before anything is written, so that what cannot be entered in the index is not saved, least of all over
        # something else.
        with self._transaction():
            pass
        return self.sweep()

    def folder(self, dest_dir: str, *, empty: bool = False) -> Path:
        """A folder to put something in, refused before any time is spent on it if nothing could be put there.

        Args:
            dest_dir: the folder, which need not be there
            empty: whether there must be nothing in it

        Returns:
            Path: the same, whole

        Raises:
            ToolInputError: it is the server's own, or is not a folder
        """
        folder = _absolute(dest_dir)
        if folder.is_relative_to(self.root) or folder.resolve().is_relative_to(self.root.resolve()):
            raise ToolInputError("`dest_dir` is in the server's own folder, which only it uses: give one elsewhere.")
        assert_host_writable(str(folder), folder=True)
        there = next(each for each in (folder, *folder.parents) if os.path.lexists(each))
        if not there.is_dir():
            raise ToolInputError(f"{str(there)!r} is not a folder: give as `dest_dir` the folder to put it in.")
        if empty:
            _refuse_unless_empty(folder)
        return folder

    def _checked(self, chunks: Iterable[bytes], path: Path, limit: int | None) -> Iterator[bytes]:
        # What is on its way to the disk, stopped if it would be too much.
        written = looked = 0
        refuse_to_fill(path)
        for chunk in chunks:
            written += len(chunk)
            if limit is not None and written > limit:
                raise self._no_room("it is larger than", limit)
            if written - looked >= _LOOK_EVERY:
                looked = written
                refuse_to_fill(path)
            yield chunk

    def _no_room(self, why: str, limit: int) -> ToolInputError:
        # Less than was set is half of the disk's free space, which raising the setting would not change.
        more = f"raise {LIMIT_VAR}" if limit == self._limit else "free some of the disk, half of which they may take"
        return ToolInputError(
            f"{why} the {readable_size(limit)} there is for temporary files, so nothing was saved. Save less of it, "
            f"give a `dest_dir` without `extract` to keep it elsewhere as a tar, delete temporary files, or have the "
            f"user {more}."
        )

    def _committed(  # noqa: DOC503 - anything else is raised again as it is
        self, stored: Stored, sha256: str, identity: str
    ) -> Stored:
        """Enter a file that is in its place in the index, once there is room for it.

        Args:
            stored: the file
            sha256: its digest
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

    def _enter(self, stored: Stored, sha256: str, identity: str) -> list[Stored]:
        gone: list[Stored] = []
        with self._transaction() as index:
            if not stored.kept:
                gone, needed, limit = self._too_many(index, stored.takes)
                if needed > limit:
                    raise self._no_room("even with every other deleted, it would not fit in", limit)
                _forget(index, [other.ref for other in gone])
            self._add(index, stored, sha256, identity)
        return gone

    # --- deleting them -----------------------------------------------------------------------------------

    def delete(self, stored: Stored) -> None:
        """Delete a temporary file.

        Args:
            stored: the file

        Raises:
            ToolRefusalError: it is kept
        """
        if stored.kept:
            raise ToolRefusalError(
                f"{stored.ref!r} was given a place of its own, {str(stored.path)!r}, so it is the user's to delete."
            )
        with self._transaction() as index:
            index.execute("DELETE FROM stored WHERE ref = ?", (stored.ref,))
        _delete(stored.path)

    def sweep(self) -> tuple[str, ...]:
        """Delete the temporary files whose time is up or that there is no more room for, and what is not this server's.

        A reference to a kept file that somebody has deleted goes too.

        Returns:
            tuple: the references of those deleted for want of room
        """
        if not self._index.exists():
            return ()
        now = self._clock()
        with self._transaction() as index:
            kept = self._rows(index, "WHERE kept")
        # Not while other servers wait, as a disk that is slow to answer may be one of theirs.
        lost = [stored.ref for stored in kept if self._is_lost(stored, now)]
        with self._transaction() as index:
            due = [stored for stored in self._rows(index, "WHERE NOT kept") if self._is_due(stored)]
            _forget(index, [*lost, *(stored.ref for stored in due)])
            # The disk may have filled with something else since the last of them was saved.
            crowded, _, _ = self._too_many(index)
            _forget(index, [stored.ref for stored in crowded])
            known = {stored.path.name for stored in self._rows(index, "WHERE NOT kept")}
            others = [path for path in self._files.iterdir() if path.name not in known]
        # Not through a link, which may have been made since to a folder that is somebody's.
        linked = self._files.is_symlink()
        strange = [path for path in others if not linked and not _OURS.fullmatch(path.name)]
        if strange:
            logger.warning("deleting what is not this server's from %r: %r", str(self._files), sorted(strange)[:20])
        old = [path for path in others if _OURS.fullmatch(path.name) and _is_old(path, now)]
        for path in [*(stored.path for stored in (*due, *crowded)), *old, *strange]:
            _delete(path)
        return tuple(stored.ref for stored in crowded)

    def _is_lost(self, stored: Stored, now: float) -> bool:
        if os.path.lexists(stored.path):
            return False
        # Without the folder it was in, it may be on a disk that is not there for now.
        return stored.path.parent.is_dir() or stored.used_at + _FORGET_SECONDS < now

    def _too_many(self, index: sqlite3.Connection, arriving: int = 0) -> tuple[list[Stored], int, int]:
        """The temporary files to delete to be within the limit, the least recently used first.

        Args:
            index: the index
            arriving: the bytes that one about to be entered takes

        Returns:
            tuple: the files, the bytes the others and that one take, and the limit
        """
        temporary = self._rows(index, "WHERE NOT kept ORDER BY used_at")
        left = sum(stored.takes for stored in temporary) + arriving
        limit, gone = self._most(left), list[Stored]()
        for stored in temporary:
            if left <= limit:
                break
            gone.append(stored)
            left -= stored.takes
        return gone, left, limit


def _forget(index: sqlite3.Connection, refs: list[str]) -> None:
    index.executemany("DELETE FROM stored WHERE ref = ?", [(ref,) for ref in refs])


def _called(stored: Stored) -> str:
    # Where a temporary one is is nobody else's business.
    return f"{stored.ref!r}, at {str(stored.path)!r}," if stored.kept else repr(stored.ref)


def _arriving(  # noqa: DOC503 - anything else is raised again as it is
    chunks: Iterable[bytes], sizes: list[int]
) -> Iterator[bytes]:
    """An archive as it comes, stopped if it takes too long.

    Args:
        chunks: its bytes
        sizes: given how many bytes are in each

    Yields:
        bytes: each

    Raises:
        RemoteFailureError: it took too long, or stopped
    """
    give_up, coming = time.monotonic() + MOST_SECONDS, iter(chunks)
    while True:
        try:
            chunk = next(coming, None)
        except LIBRARY_FAILURE_TYPES:
            raise
        except OSError as exc:
            # A socket's own.  Told apart here from one of the disk's.
            raise RemoteFailureError(f"it stopped arriving, and nothing was saved: {exc}") from exc
        if chunk is None:
            return
        if time.monotonic() > give_up:
            raise RemoteFailureError(f"it was stopped after {MOST_SECONDS // 60} minutes, and nothing was saved.")
        sizes.append(len(chunk))
        yield chunk


def _digested(chunks: Iterable[bytes], found: Any) -> Iterator[bytes]:
    for chunk in chunks:
        found.update(chunk)
        yield chunk


def _compressed(chunks: Iterable[bytes]) -> Iterator[bytes]:
    squeeze = zstd.ZstdCompressor(level=_ZSTD_LEVEL)
    for chunk in chunks:
        if squeezed := squeeze.compress(chunk):
            yield squeezed
    yield squeeze.flush()


def _is_old(path: Path, now: float) -> bool:
    try:
        return path.lstat().st_mtime + _LEFT_BEHIND_SECONDS < now
    except OSError:
        return False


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


def _from_row(row: sqlite3.Row) -> Stored:
    return Stored(
        ref=row["ref"],
        path=Path(row["path"]),
        kept=bool(row["kept"]),
        origin=Origin(row["container"], row["inside"], row["host"], row["host_url"]),
        size=row["size"],
        takes=row["takes"],
        files=row["files"],
        saved_at=row["saved_at"],
        used_at=row["used_at"],
    )


# --- the storage of this server -------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """What the operator chose.

    Attributes:
        base: the directory to make the storage in.
        limit: the most bytes the temporary files may take together.
        hours: how long after its last use a temporary file is deleted.
    """

    base: Path
    limit: int
    hours: float


def _default_base() -> Path:
    # Where programs keep what is to outlast a restart and is no concern of the user's.
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    given = os.environ.get("XDG_STATE_HOME") or ""
    return Path(given) if os.path.isabs(given) else Path.home() / ".local" / "state"


def _number(name: str, of: str) -> float | None:
    # Empty is what a client's form sends for a setting left blank.
    given = (read_env(name) or "").strip()
    if not given:
        return None
    try:
        number = float(given)
    except ValueError:
        number = 0
    if not 0 < number < float("inf"):
        raise ToolInputError(f"{name} must be a number of {of} more than 0, such as `10`, and not {given!r}")
    return number


def _parsed() -> Settings:
    limit, hours = _number(LIMIT_VAR, "gigabytes"), _number(HOURS_VAR, "hours")
    base = (read_env(DIRECTORY_VAR) or "").strip()
    most = DEFAULT_LIMIT if limit is None else int(limit * _GB)
    return Settings(_absolute(base) if base else _default_base(), most, DEFAULT_HOURS if hours is None else hours)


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
