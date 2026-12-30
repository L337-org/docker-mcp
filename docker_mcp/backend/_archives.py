"""Looking inside a tar archive, and expanding one.

An archive holds whatever was in a container, so nothing in one is trusted: not a name, a link or a size.
"""

import posixpath
import stat
import tarfile
import tempfile
import unicodedata
from collections.abc import Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from docker_mcp._actions import closest
from docker_mcp._words import readable_size
from docker_mcp.exceptions import RemoteFailureError, ToolInputError, ToolRefusalError

# The most files one archive may be listed or expanded with.  Of thirteen images, the one with the most has 31,000.
MOST_FILES = 200_000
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
    "Its files can still be read with `file`, and it can be uploaded as it is; or download only the folder needed."
)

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


def _each(tar: tarfile.TarFile) -> Iterator[tarfile.TarInfo]:
    for found, member in enumerate(tar, 1):
        if found > MOST_FILES:
            raise ToolRefusalError(f"it has more than {MOST_FILES:,} files, which is the most that is read")
        yield member


def _name(member: str) -> str:
    # Docker writes `./a` for a folder asked for by its contents, and `/a` for the whole of a file system.
    return posixpath.normpath(member).lstrip("/") or "."


def _from_the_root(path: str) -> str:
    # `normpath` keeps two slashes at the start, as POSIX lets a system give them a meaning.
    return posixpath.normpath(f"/{path.lstrip('/')}")


def count(archive: IO[bytes]) -> int:
    """How many files are in an archive, not counting folders.  Reads it to its end.

    Args:
        archive: the archive

    Returns:
        int: the number

    Raises:
        RemoteFailureError: it ends too soon, or is not an archive
    """
    files = 0
    with _reading(archive, keep=False) as tar:
        while (member := tar.next()) is not None:
            files += not member.isdir()
        # tarfile takes one cut off between two files for a whole one.  A whole one ends with zeros.
        archive.seek(tar.offset)
        if archive.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
            raise RemoteFailureError("it is not a whole tar archive: it ends too soon")
    return files


class _Inside:
    """An archive's entries by path, as `download` was given it or as the container has it."""

    def __init__(self, tar: tarfile.TarFile, downloaded: str | None) -> None:
        """Read what is in it.

        Args:
            tar: the archive
            downloaded: the path in the container it is of, or None for the whole file system
        """
        self.entries = {_name(member.name): member for member in _each(tar)}
        path = _from_the_root(downloaded or "")
        # Docker names what is in a folder from the folder's own name on, unless its contents were asked for.
        self._top = path if path == "/" or "." in self.entries else posixpath.dirname(path)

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

    def path(self, given: str) -> str:
        """The path in the archive of what a caller named.

        Args:
            given: a path in the archive, or in the container; or the end of one, if only one ends so

        Returns:
            str: the path in the archive

        Raises:
            ToolInputError: there is none
        """
        name = _name(given)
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
            end, links = _name(entry.linkname), links + 1
        return end

    def _leads_out(self, path: str) -> ToolInputError:
        entry = self.entries.get(path)
        where = f" to {entry.linkname!r}" if entry is not None and entry.issym() else ""
        return ToolInputError(f"{path!r} is a link{where}, which is not in the archive: download that instead.")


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
        return [
            Member(
                path=path,
                kind=_KINDS.get(entry.type, "file"),
                size=entry.size,
                mode=stat.filemode(entry.mode)[1:],
                owner=f"{entry.uid}:{entry.gid}",
                link=entry.linkname,
            )
            for path, entry in inside.entries.items()
            if top in (".", path) or path.startswith(f"{top}/")
        ]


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
        read = source.read(MOST_TEXT + _SPARE)
    if b"\0" in read[:_JUDGED]:
        return Text(found, entry.size, None, 0)
    spare = read[MOST_TEXT:].decode("utf-8", errors="replace")
    return Text(found, entry.size, read[:MOST_TEXT].decode("utf-8", errors="replace") + spare, len(spare))


def _one_for_another(names: Iterable[str], into: Path) -> tuple[str, str] | None:
    """Two names the file system takes for one, so that one would overwrite the other.

    Args:
        names: the paths in the archive
        into: a folder on that file system, empty

    Returns:
        tuple or None: the two
    """
    with tempfile.NamedTemporaryFile(prefix="a", dir=into) as probe:
        if not Path(probe.name).with_name(Path(probe.name).name.upper()).exists():
            return None
    seen: dict[str, str] = {}
    for name in names:
        if (other := seen.setdefault(unicodedata.normalize("NFD", name).casefold(), name)) != name:
            return other, name
    return None


def expand(archive: IO[bytes], into: Path, most: int) -> tuple[int, int]:
    """Put an archive's files in a folder.  Whoever calls it removes what is there if it fails.

    Args:
        archive: the archive
        into: the folder, empty
        most: the most bytes its files may take together

    Returns:
        tuple: how many bytes they take, and how many files there are

    Raises:
        ToolInputError: one of its entries could reach outside the folder or is not a file, or it is too large
    """
    with _reading(archive) as tar:
        entries = list(_each(tar))
        size = sum(entry.size for entry in entries if entry.isreg())
        if size > most:
            raise ToolInputError(
                f"its files take {readable_size(size)}, more than the {readable_size(most)} that one may expand to, "
                f"so nothing was expanded. {_WITHOUT}"
            )
        if two := _one_for_another((_name(entry.name) for entry in entries), into):
            raise ToolInputError(
                f"{two[0]!r} and {two[1]!r} are one file to this server's disk, which ignores case, so nothing was "
                f"expanded. {_WITHOUT}"
            )
        try:
            tar.extractall(into, filter="data")
        except tarfile.FilterError as exc:
            raise ToolInputError(f"{exc}, which is not safe to expand, so nothing was. {_WITHOUT}") from exc
        except KeyError as exc:
            raise ToolInputError(f"a link in it is to nothing, so nothing was expanded: {exc}. {_WITHOUT}") from exc
    return size, sum(not entry.isdir() for entry in entries)
