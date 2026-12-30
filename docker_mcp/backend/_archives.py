"""Looking inside a tar archive, and expanding one.

An archive holds whatever was in a container, so nothing in one is trusted: not a name, a link or a size.

Expanded, its files are for Docker or the user, on a disk that may not hold what the archive does.  So a link is made
to lead to the same file among those expanded, or is left out if there is none, and a name that the disk takes for
another's is changed.  Whoever asked is told of both.
"""

import hashlib
import os
import posixpath
import stat
import tarfile
import tempfile
import time
import unicodedata
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, cast

from docker_mcp._actions import closest
from docker_mcp._words import readable_size
from docker_mcp.exceptions import RemoteFailureError, ToolInputError, ToolRefusalError

# The most files one archive may be listed or expanded with.  Of thirteen images, the one with the most has 31,000.
MOST_FILES = 200_000
# The most that is said of what is at the top of an archive.
MOST_TOPS = 20
# The most of one file that is read, which is more than anybody reads and little enough to redact in a second or two.
MOST_TEXT = 4 * 1024 * 1024
# What says that a file is not text is near its start, as git judges it.
_JUDGED = 8 * 1024
# How much more is read, for a credential that goes on past that.
_SPARE = 64 * 1024
# A link to a link may go on for ever.
_MOST_LINKS = 40
# The most names compared with a wrong one, for the likeliest.
_COMPARED = 2_000

_WITHOUT = (
    "Its files can still be read with `file`, and it can be uploaded as it is; or give the `path` of the folder needed."
)
# In the name of a file that could not have its own, so that it is known for what it is.
_RENAMED = "docker-mcp-server"

_KINDS = {
    tarfile.DIRTYPE: "folder",
    tarfile.SYMTYPE: "symlink",
    tarfile.LNKTYPE: "hard link",
    tarfile.CHRTYPE: "device",
    tarfile.BLKTYPE: "device",
    tarfile.FIFOTYPE: "pipe",
}


@dataclass(frozen=True)
class Member:
    """One thing in an archive.

    Attributes:
        path: where it is in the archive.
        kind: "file", "folder", "symlink", "hard link", "device" or "pipe".
        size: a file's size in bytes.
        mode: its permissions, as `ls` writes them.
        owner: its user and group, by number.
        link: what a link points at, as the link has it.
    """

    path: str
    kind: str
    size: int
    mode: str
    owner: str
    link: str


@dataclass(frozen=True)
class Text:
    """What was read of a file.

    Attributes:
        path: where it is in the archive, once links are followed.
        size: its size in bytes.
        text: its text, or None for one that is not text.
        spare: how many characters at the end are past the most that is given.  They are there so that a credential
            the limit falls in the middle of is recognised, and are to be left out once it is redacted.
    """

    path: str
    size: int
    text: str | None
    spare: int


@contextmanager
def _reading(archive: IO[bytes], *, keep: bool = True) -> Generator[tarfile.TarFile]:
    try:
        # Never compressed: what Docker sends is not, and a small one could then be made to hold anything.
        with tarfile.TarFile(fileobj=archive, stream=not keep) as tar:
            yield tar
    except (tarfile.ReadError, EOFError) as exc:
        raise RemoteFailureError(f"it is not a whole tar archive: {exc}") from exc


def each(tar: tarfile.TarFile) -> Iterator[tarfile.TarInfo]:
    """The entries of an archive, and no more than any archive may have.

    Args:
        tar: the archive

    Yields:
        TarInfo: each

    Raises:
        ToolRefusalError: there are too many
    """
    for found, member in enumerate(tar, 1):
        if found > MOST_FILES:
            raise ToolRefusalError(f"it has more than {MOST_FILES:,} files, which is the most that is read")
        yield member


def name_of(member: str) -> str:
    """An entry's path in its archive, written one way.

    Args:
        member: the path as the archive has it

    Returns:
        str: the path, or `.` for the top
    """
    # Docker writes `./a` for a folder asked for by its contents, and `/a` for the whole of a file system.
    return posixpath.normpath(member).lstrip("/") or "."


def kind_of(member: tarfile.TarInfo) -> str:
    """What an entry is.

    Args:
        member: the entry

    Returns:
        str: such as "folder" or "device"; "file" for whatever is none of the others
    """
    return _KINDS.get(member.type, "file")


def _from_the_root(path: str) -> str:
    # `normpath` keeps two slashes at the start, as POSIX lets a system give them a meaning.
    return posixpath.normpath(f"/{path.lstrip('/')}")


def is_contents(path: str | None) -> bool:
    """Whether a path asks for what is in a folder and not for the folder, as `/etc/nginx/.` does to Docker.

    Args:
        path: a path in a container or an archive, or None for a whole file system

    Returns:
        bool: True for one that ends so, and for the root, which has no name to be put under
    """
    return path is None or name_of(path) == "." or path.endswith("/.")


def _is_in(path: str, folder: str) -> bool:
    return folder in (".", path) or path.startswith(f"{folder}/")


def count(archive: IO[bytes], tops: list[str] | None = None) -> int:
    """How many files are in an archive, not counting folders.  Reads it to its end.

    Args:
        archive: the archive
        tops: if given, gets the first `MOST_TOPS` of what is at the top of it, a folder with `/` after it

    Returns:
        int: the number

    Raises:
        RemoteFailureError: it ends too soon, or is not an archive
    """
    files = 0
    with _reading(archive, keep=False) as tar:
        while (member := tar.next()) is not None:
            files += not member.isdir()
            name = name_of(member.name)
            if tops is not None and len(tops) < MOST_TOPS and name != "." and "/" not in name:
                tops.append(f"{name}/" if member.isdir() else name)
        # tarfile takes one cut off between two files for a whole one.  A whole one ends with zeros.
        archive.seek(tar.offset)
        if archive.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
            raise RemoteFailureError("it is not a whole tar archive: it ends too soon")
    return files


def size_of_files(archive: IO[bytes]) -> int:
    """How many bytes the files in an archive take, without what the archive itself adds.

    Args:
        archive: the archive, which is left at its start

    Returns:
        int: the bytes
    """
    with _reading(archive, keep=False) as tar:
        size = sum(member.size for member in each(tar) if member.isreg())
    archive.seek(0)
    return size


class _Inside:
    """An archive's entries by path, as `download` was given it or as the container has it."""

    def __init__(self, tar: tarfile.TarFile, downloaded: str | None) -> None:
        """Read what is in it.

        Args:
            tar: the archive
            downloaded: the path in the container it is of, or None for the whole file system
        """
        self.entries = {name_of(member.name): member for member in each(tar)}
        path = _from_the_root(downloaded or "")
        # Docker names what is in a folder from the folder's own name on, unless its contents were asked for.
        whole = is_contents(downloaded) or "." in self.entries
        self._top = path if whole else posixpath.dirname(path)
        # What everything in it is under, which is the last part of the path.
        self._root = "." if whole else posixpath.basename(path)
        self._path = path

    def name_for(self, top: str, asked: str | None) -> str | None:
        """What to call the part that is expanded, which is as `contents` lists it.

        Args:
            top: its path in the archive
            asked: the path that was asked for, or None for all of it

        Returns:
            str or None: its name, or None for what is in a folder without the folder
        """
        entry = self.entries.get(top)
        if entry is not None and not entry.isdir():
            return posixpath.basename(top)
        if is_contents(asked) if asked else top == ".":
            return None
        return posixpath.basename(self._path if top == "." else top)

    def everything(self) -> str:
        """What everything is in, to expand all of it.

        Returns:
            str: the path in the archive, or `.` where not all of it is in one thing of the name it should have
        """
        return self._root if all(_is_in(path, self._root) for path in self.entries) else "."

    def _relative(self, path: str) -> str | None:
        """A path in the container as one in the archive.

        Args:
            path: the path in the container

        Returns:
            str or None: the path in the archive, or None for one that is not in it
        """
        path = _from_the_root(path)
        inside = path == self._top or path.startswith(self._top.rstrip("/") + "/")
        return path.removeprefix(self._top).lstrip("/") or "." if inside else None

    def target(self, path: str) -> str | None:
        """Where a symlink leads, without following any other on the way.

        Args:
            path: the link's path in the archive

        Returns:
            str or None: the path that would have in the archive, or None if it is of what was not downloaded
        """
        found = self._relative(posixpath.join(self._top, posixpath.dirname(path), self.entries[path].linkname))
        return found if found is not None and _is_in(found, self._root) else None

    def shared(self, path: str) -> tuple[str, tarfile.TarInfo]:
        """What a hard link shares its contents with.

        Args:
            path: the link's path in the archive

        Returns:
            tuple: the path and the entry of the first of them, which is not a hard link

        Raises:
            ToolInputError: there is none
        """
        links, end = 0, path
        while (entry := self.entries.get(end)) is not None and entry.islnk() and links <= _MOST_LINKS:
            end, links = name_of(entry.linkname), links + 1
        if entry is None or entry.islnk():
            raise ToolInputError(f"{path!r} is a hard link to what is not in the archive, so nothing was expanded.")
        return end, entry

    def path(self, given: str) -> str:
        """The path in the archive of what a caller named.

        Args:
            given: a path in the archive, or in the container; or the end of one, if only one ends so

        Returns:
            str: the path in the archive

        Raises:
            ToolInputError: there is none
        """
        name = name_of(given)
        if name == "." or name in self.entries:
            return name
        if given.startswith("/") and (name := self._relative(given) or name) in self.entries:
            return name
        like = [path for path in self.entries if path.endswith(f"/{name}")]
        if len(like) == 1:
            return like[0]
        # Its folder is the likelier part to be right, and looking through every name would take seconds.
        folder, base = posixpath.split(name)
        like = like or [path for path in self.entries if posixpath.basename(path) == base]
        if not like:
            beside = [path for path in self.entries if posixpath.dirname(path) == folder]
            like = [near] if (near := closest(name, beside[:_COMPARED])) else []
        hint = f"did you mean {' or '.join(map(repr, like[:3]))}?" if like else "its files are given by `contents`."
        raise ToolInputError(f"{given!r} is not in the archive: {hint}")

    def followed(self, path: str) -> str:  # noqa: DOC503 - made by `_leads_out`
        """Where a path leads once every link on the way is followed, as it would in the container.

        Args:
            path: a path in the archive

        Returns:
            str: the path of something that is not a link

        Raises:
            ToolInputError: a link on the way leads out of the archive, or nowhere
        """
        links, at = 0, list[str]()
        left = path.split("/")[::-1]
        while left:
            part = left.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if not at and self._top != "/":
                    raise self._leads_out(path)
                at = at[:-1]
                continue
            here = "/".join([*at, part])
            entry = self.entries.get(here)
            # An archive need not have an entry for a folder that something in it is in.
            folder = entry is None and any(name.startswith(f"{here}/") for name in self.entries)
            if (entry is None and not folder) or links > _MOST_LINKS:
                raise self._leads_out(path)
            if entry is None or not entry.issym():
                at.append(part)
                continue
            links += 1
            target: str | None = entry.linkname
            if target.startswith("/"):
                target, at = self._relative(target), []
                if target is None:
                    raise self._leads_out(path)
            left += target.split("/")[::-1]
        end = "/".join(at) or "."
        while (entry := self.entries.get(end)) is not None and entry.islnk() and links <= _MOST_LINKS:
            # A hard link names what it shares its contents with by its whole path in the archive.
            end, links = name_of(entry.linkname), links + 1
        return end

    def _leads_out(self, path: str) -> ToolInputError:
        entry = self.entries.get(path)
        where = f" to {entry.linkname!r}" if entry is not None and entry.issym() else ""
        return ToolInputError(f"{path!r} is a link{where}, which is not in the archive: download that instead.")


def _member(path: str, entry: tarfile.TarInfo) -> Member:
    return Member(
        path=path,
        kind=kind_of(entry),
        size=entry.size,
        mode=stat.filemode(entry.mode)[1:],
        owner=f"{entry.uid}:{entry.gid}",
        link=entry.linkname,
    )


def contents(  # noqa: DOC502 - raised by `_Inside`
    archive: IO[bytes], downloaded: str | None, within: str | None = None
) -> list[Member]:
    """What is in an archive.

    Args:
        archive: the archive
        downloaded: the path in the container it is of, or None for the whole file system
        within: a folder in it, to give only what is in that, or a file

    Returns:
        list: each entry, in the order of the archive

    Raises:
        ToolInputError: `within` is not in it
    """
    with _reading(archive) as tar:
        inside = _Inside(tar, downloaded)
        top = inside.path(within) if within else "."
        return [_member(path, entry) for path, entry in inside.entries.items() if _is_in(path, top)]


def text(archive: IO[bytes], downloaded: str | None, path: str | None) -> Text:
    """The text of one file in an archive.

    Args:
        archive: the archive
        downloaded: the path in the container it is of, or None for the whole file system
        path: the file; may be None where the archive holds only one

    Returns:
        Text: the text

    Raises:
        ToolInputError: there is no such file in it, or it is not a file
    """
    with _reading(archive) as tar:
        inside = _Inside(tar, downloaded)
        if path is None:
            files = [name for name, entry in inside.entries.items() if not entry.isdir()]
            if len(files) != 1:
                raise ToolInputError(f"it holds {len(files):,} files: give the `path` of one, from `contents`.")
            [path] = files
        found = inside.followed(inside.path(path))
        entry = inside.entries.get(found)
        if entry is None or entry.isdir():
            raise ToolInputError(f"{path!r} is a folder: `contents`, with it as `path`, gives what is in it.")
        source = tar.extractfile(entry) if entry.isreg() else None
        if source is None:
            raise ToolInputError(f"{path!r} is a {_KINDS.get(entry.type, 'special file')}, which has no text to read.")
        return _text_of(source, found, entry.size)


def _text_of(source: IO[bytes], path: str, size: int) -> Text:
    read = source.read(MOST_TEXT + _SPARE)
    if b"\0" in read[:_JUDGED]:
        return Text(path, size, None, 0)
    spare = read[MOST_TEXT:].decode("utf-8", errors="replace")
    return Text(path, size, read[:MOST_TEXT].decode("utf-8", errors="replace") + spare, len(spare))


# --- one that is arriving, read as it comes and kept nowhere ------------------------------------------------


class TimeUpError(Exception):
    """An archive did not arrive in the time there was for it."""


class Arriving:
    """An archive Docker is sending, to read from start to end for so long and no longer."""

    def __init__(self, chunks: Iterable[bytes], until: float) -> None:
        """Read from one.

        Args:
            chunks: its bytes
            until: when to stop, by `time.monotonic`
        """
        self._chunks, self._until, self._held = iter(chunks), until, b""

    def read(self, size: int) -> bytes:
        """The next of it.

        Args:
            size: how many bytes

        Returns:
            bytes: as many, or fewer at its end

        Raises:
            TimeUpError: the time is up
        """
        parts, short = [self._held], size - len(self._held)
        while short > 0 and (chunk := next(self._chunks, b"")):
            if time.monotonic() > self._until:
                raise TimeUpError
            parts.append(chunk)
            short -= len(chunk)
        whole = b"".join(parts)
        self._held = whole[size:]
        return whole[:size]


@contextmanager
def arriving(chunks: Iterable[bytes], until: float) -> Generator[tarfile.TarFile]:
    """An archive to read in order, each entry before the next.

    Args:
        chunks: its bytes
        until: when to stop, by `time.monotonic`

    Yields:
        TarFile: the archive

    Raises:
        RemoteFailureError: it is not a whole archive
    """
    try:
        with tarfile.open(mode="r|", fileobj=cast(IO[bytes], Arriving(chunks, until))) as tar:
            yield tar
    except (tarfile.TarError, EOFError) as exc:
        raise RemoteFailureError(f"it is not a whole tar archive: {exc}") from exc


def contents_arriving(chunks: Iterable[bytes], until: float) -> list[Member]:
    """What is in an archive, without keeping any of it.

    Args:
        chunks: its bytes
        until: when to stop, by `time.monotonic`

    Returns:
        list: each entry, in the order of the archive
    """
    with arriving(chunks, until) as tar:
        return [_member(name_of(entry.name), entry) for entry in each(tar)]


def text_arriving(chunks: Iterable[bytes], until: float, path: str) -> Text:
    """The text of the file an archive holds, without keeping any of it, or reading more of it than that.

    Args:
        chunks: the archive's bytes
        until: when to stop, by `time.monotonic`
        path: what to call the file

    Returns:
        Text: the text

    Raises:
        ToolInputError: what it holds is not a file
    """
    with arriving(chunks, until) as tar:
        entry = tar.next()
        if entry is None or entry.isdir():
            raise ToolInputError(f"{path!r} is a folder: `contents` gives what is in it.")
        source = tar.extractfile(entry) if entry.isreg() else None
        if source is None:
            raise ToolInputError(f"{path!r} is a {_KINDS.get(entry.type, 'special file')}, which has no text to read.")
        return _text_of(source, path, entry.size)


@dataclass(frozen=True)
class Expanded:
    """What was written of an archive.

    Attributes:
        size: how many bytes its files take.
        files: how many there are, not counting folders.
        left_out: what was not written, and why.
        renamed: what has another name than in the archive, and what that is.
        written: each file, by its path in the folder that was written; none where that is itself a file.
    """

    size: int
    files: int
    left_out: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)


def _ignores_case(folder: Path) -> bool:
    with tempfile.NamedTemporaryFile(prefix="a", dir=folder) as probe:
        return Path(probe.name).with_name(Path(probe.name).name.upper()).exists()


def _alike(path: str) -> str:
    # What a disk that ignores case, as macOS and Windows have, takes a path for.
    return unicodedata.normalize("NFD", path).casefold()


class _Part:
    """The part of an archive that is to be expanded, each entry under its path from the top of that part."""

    def __init__(self, tar: tarfile.TarFile, inside: _Inside, top: str) -> None:
        """Choose it.

        Args:
            tar: the archive
            inside: its entries
            top: the folder to expand, or `.` for all of it

        Raises:
            ToolInputError: something in it would be written elsewhere
        """
        self._tar, self._inside, self._top = tar, inside, top
        self._entries = {
            self._from_top(path): entry for path, entry in inside.entries.items() if path != top and _is_in(path, top)
        }
        self._names: dict[str, str] = {}
        self.expanded = Expanded(0, 0)
        for path in self._entries:
            if path == ".." or path.startswith("../"):
                raise ToolInputError(f"{path!r} would go outside the folder, so nothing was expanded. {_WITHOUT}")
            folder, entry = posixpath.dirname(path), None
            while folder and (entry := self._entries.get(folder)) is None:
                folder = posixpath.dirname(folder)
            if folder and entry is not None and not entry.isdir():
                raise ToolInputError(
                    f"{path!r} is in {folder!r}, which is not a folder, so nothing was expanded. {_WITHOUT}"
                )

    def _from_top(self, path: str) -> str:
        return path if self._top == "." else path.removeprefix(self._top).lstrip("/") or "."

    def _in_archive(self, path: str) -> str:
        return path if self._top == "." else f"{self._top}/{path}"

    # --- names ----------------------------------------------------------------------------------------

    def name_apart(self) -> None:
        """Give each entry a name that a disk which ignores case does not take for another's."""
        taken: dict[str, str] = {}
        for path in sorted(self._entries, key=lambda path: path.count("/")):
            parts = path.split("/")
            for end in range(1, len(parts) + 1):
                if (part := "/".join(parts[:end])) not in self._names:
                    self._name_apart(part, taken)

    def _name_apart(self, path: str, taken: dict[str, str]) -> None:
        folder, base = posixpath.split(path)
        name = first = posixpath.join(self._names.get(folder, ""), base)
        tries = 1
        while (other := taken.get(_alike(name))) is not None:
            if self._same(path, other):
                self._names[path] = self._names[other]
                self.expanded.renamed.append(f"{path} is the same as {other}, and only that was written")
                del self._entries[path]
                return
            tries += 1
            name = f"{first}.{_RENAMED}-{tries}"
        taken[_alike(name)], self._names[path] = path, name
        if name != first:
            self.expanded.renamed.append(f"{path} is {name}")

    def _same(self, one: str, other: str) -> bool:
        first, second = self._entries.get(one), self._entries.get(other)
        if first is None or second is None or first.isdir() or second.isdir():
            return False
        for link, end in ((one, other), (other, one)):
            if self._entries[link].issym() and self._inside.target(self._in_archive(link)) == self._in_archive(end):
                return True
        if first.issym() or second.issym():
            return first.type == second.type and first.linkname == second.linkname
        (_, first), (_, second) = (self._inside.shared(self._in_archive(path)) for path in (one, other))
        if not first.isreg() or not second.isreg() or first.size != second.size:
            return False
        return first is second or self._digest(first) == self._digest(second)

    def _digest(self, entry: tarfile.TarInfo) -> bytes:
        found, source = hashlib.sha256(), cast(IO[bytes], self._tar.extractfile(entry))
        while chunk := source.read(1024 * 1024):
            found.update(chunk)
        return found.digest()

    def _name_of(self, path: str) -> str:
        # Something it has no entry for is in the folder it is in, whatever that is called now.
        folder, rest = path, ""
        while folder and folder not in self._names:
            folder, base = posixpath.split(folder)
            rest = posixpath.join(base, rest) if rest else base
        return posixpath.join(self._names.get(folder, ""), rest) if rest else self._names[folder]

    # --- what to write --------------------------------------------------------------------------------

    def members(self) -> list[tarfile.TarInfo]:
        """What to write, in the order to write it.

        Returns:
            list: folders, then files in the order of the archive, then links to them, so nothing is written through one
        """
        folders, files, hard, soft = [], [], [], []
        copied: dict[str, str] = {}
        for path, entry in self._entries.items():
            name = self._names.get(path, path)
            if entry.isdir():
                folders.append(entry.replace(name=name, deep=False))
                continue
            if entry.islnk():
                shares, entry = self._inside.shared(self._in_archive(path))
                if entry.isreg():
                    within = self._from_top(shares) if _is_in(shares, self._top) else None
                    # One that shares with a file not expanded is a file itself, and any more share with that.
                    if (first := self._name_of(within) if within else copied.setdefault(shares, name)) != name:
                        # Extracting a link sets the mode and time of the file it shares, so it has that file's.
                        hard.append(entry.replace(name=name, linkname=first, deep=False))
                        hard[-1].type, hard[-1].size = tarfile.LNKTYPE, 0
                        continue
            if entry.isreg():
                files.append(entry.replace(name=name, deep=False))
            elif entry.issym():
                if (link := self._link(path, name, entry.linkname)) is None:
                    self.leave_out(f"{path} -> {entry.linkname}")
                else:
                    soft.append(entry.replace(name=name, linkname=link, deep=False))
            else:
                self.leave_out(f"{path}, a {_KINDS.get(entry.type, 'special file')}")
        return [*folders, *sorted(files, key=lambda entry: entry.offset_data), *hard, *soft]

    def leave_out(self, what: str) -> None:
        """Note something that is not written.

        Args:
            what: its path, and why
        """
        self.expanded.left_out.append(what)

    def _link(self, path: str, name: str, given: str) -> str | None:
        target = self._inside.target(self._in_archive(path))
        if target is None or not _is_in(target, self._top):
            return None
        target = self._from_top(target)
        renamed = "." if target == "." else self._name_of(target)
        plain = posixpath.normpath(posixpath.join(posixpath.dirname(path), given))
        if (plain, renamed, name) == (target, target, path):
            return given
        return posixpath.relpath(f"/{renamed}", f"/{posixpath.dirname(name)}")


def expand(
    archive: IO[bytes],
    downloaded: str | None,
    place: Callable[[str | None], Path],
    most: int,
    room: Callable[[int], None],
    path: str | None,
) -> Expanded:
    """Write an archive's files.  Whoever calls it removes what is there if it fails.

    Args:
        archive: the archive
        downloaded: the path in the container it is of, or None for the whole file system
        place: given the name of what is written, or None for what is in a folder without the folder, says where to
            write it, which is not there yet
        most: the most bytes the files may take
        room: given how many they do take, and raises if there is no room for that
        path: the only file or folder of it to write, or None for all of it as `contents` lists it

    Returns:
        Expanded: what was written, and what was not

    Raises:
        ToolInputError: something in it would be written elsewhere, or it is too large
    """
    with _reading(archive) as tar:
        inside = _Inside(tar, downloaded)
        top = inside.followed(inside.path(path)) if path else inside.everything()
        into, entry = place(inside.name_for(top, path)), inside.entries.get(top)
        if entry is not None and not entry.isdir():
            if not entry.isreg():
                raise ToolInputError(
                    f"{path or top!r} is a {_KINDS.get(entry.type, 'special file')}, which is not expanded."
                )
            _judge(entry.size, most, room)
            tar.extract(entry.replace(name=into.name, deep=False), into.parent, filter="data")
            return Expanded(entry.size, 1)
        part = _Part(tar, inside, top)
        members = part.members()
        _judge(sum(member.size for member in members if member.isreg()), most, room)
        into.mkdir()
        if _ignores_case(into):
            part = _Part(tar, inside, top)
            part.name_apart()
            members = part.members()
        found, skipped = part.expanded, list[tarfile.TarInfo]()

        def checked(member: tarfile.TarInfo, folder: str) -> tarfile.TarInfo | None:
            try:
                return tarfile.data_filter(member, folder)
            except tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError:
                if not member.issym():
                    raise
                # Through another link, which is known only once that is written.
                skipped.append(member)
                part.leave_out(f"{member.name} -> {member.linkname}")
                return None

        try:
            tar.extractall(into, members=members, filter=checked)  # noqa: S202 - `data_filter`, as `checked` has it
        except tarfile.FilterError as exc:
            raise ToolInputError(f"{exc}, which is not safe to expand, so nothing was. {_WITHOUT}") from exc
    for member in members:
        if member.islnk() and not os.path.lexists(into / member.name):
            # `tarfile` says nothing of a link it could not make, as on a disk that has no hard links.
            skipped.append(member)
            part.leave_out(f"{member.name}, the same file as {member.linkname}, which could not be linked to")
    not_written = {member.name for member in skipped}
    written = [member.name for member in members if not member.isdir() and member.name not in not_written]
    size = sum(member.size for member in members if member.isreg())
    return Expanded(size, len(written), found.left_out, found.renamed, written)


def _judge(size: int, most: int, room: Callable[[int], None]) -> None:
    if size > most:
        raise ToolInputError(
            f"its files take {readable_size(size)}, more than the {readable_size(most)} that one may expand to, "
            f"so nothing was expanded. {_WITHOUT}"
        )
    room(size)
