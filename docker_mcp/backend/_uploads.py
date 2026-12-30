"""Checking an upload: what it replaced, and whether what is in the container is what was sent.

Docker says no more of one than that it did not fail, so an agent that is told no more looks for itself.  What was sent
is read back and compared by SHA-256.

That is not the whole of it.  Docker reads and writes under what is mounted in memory, so what is copied there reads
back as it was sent and is nowhere the container can see: `Mounts` tells that from what is mounted.
"""

import hashlib
import posixpath
import time
from collections.abc import Collection, Iterable, Iterator
from typing import IO, Any, cast

import docker.errors

from docker_mcp._failures import LIBRARY_FAILURE_TYPES, reason
from docker_mcp.backend import _archives
from docker_mcp.backend._utils import close_stream_quietly
from docker_mcp.exceptions import RemoteFailureError, ToolRefusalError

# The most that looking before an upload, and again after it, may each take.
SECONDS = 10.0
# More than this many things side by side are read back with the folder they are in, not each by itself.
_MOST_APART = 10
_CHUNK = 1024 * 1024
# What the container has of its own in these, whatever its image holds there.
_ITS_OWN = ("/dev", "/proc", "/sys")

type Prints = dict[str, str | None]


class NotCheckedError(Exception):
    """What was copied could not be compared; its text says why."""


def _prints(chunks: Iterable[bytes], until: float, wanted: Collection[str] | None = None) -> Prints:
    """What tells each entry of an archive from another of its name.

    Args:
        chunks: the archive
        until: when to give up, by `time.monotonic`
        wanted: the only entries that matter, or None for all; it is read no further than the last of them

    Returns:
        dict: by path, the kind of each with a file's SHA-256 or where a link leads; None for a hard link to what is
            not among them

    Raises:
        NotCheckedError: it could not be read in time, or at all
    """
    found: Prints = {}
    try:
        with _archives.arriving(chunks, until) as tar:
            for member in _archives.each(tar):
                name = _archives.name_of(member.name)
                if name == "." or (wanted is not None and name not in wanted):
                    continue
                if member.isreg():
                    digest, source = hashlib.sha256(), cast(IO[bytes], tar.extractfile(member))
                    while chunk := source.read(_CHUNK):
                        digest.update(chunk)
                    found[name] = f"file {digest.hexdigest()}"
                elif member.islnk():
                    found[name] = found.get(_archives.name_of(member.linkname))
                else:
                    found[name] = f"link {member.linkname}" if member.issym() else _archives.kind_of(member)
                if wanted is not None and len(found) == len(wanted):
                    break
    except _archives.TimeUpError as exc:
        raise NotCheckedError(f"that would take more than {SECONDS:g} seconds") from exc
    except (RemoteFailureError, ToolRefusalError) as exc:
        raise NotCheckedError(f"it could not be read: {exc}") from exc
    return found


def _tops(prints: Prints) -> list[str]:
    return list(dict.fromkeys(name.split("/")[0] for name in prints))


class Check:
    """One upload, looked at before it is made and after."""

    def __init__(self, container: Any, path: str, archive: IO[bytes]) -> None:
        """Read what is to be sent, and look for what is there already.  The archive is left at its start.

        Args:
            container: the container
            path: the folder in it that the archive is to go in
            archive: the archive, which is not compressed
        """
        self._container, self._path = container, path
        self._mounts = Mounts(container.attrs)
        self._sent: Prints = {}
        self._why_not = ""
        # What is to be replaced, or None where that could not be told.
        self.replaced: list[str] | None = None
        # Where the folder is, if the path is a link to it.
        self._real = self._leads_to(path) or path
        until = time.monotonic() + SECONDS
        try:
            self._sent = _prints(_chunks(archive), until)
            there = self._there(until)
            self.replaced = [
                self._in_container(name)
                for name, print_ in self._sent.items()
                if name in there and not (print_ == there[name] == "folder")
            ]
        except NotCheckedError as exc:
            # Looking again afterwards would fail in the same way, and take as long.
            self._why_not = str(exc)
        archive.seek(0)

    @property
    def hidden_by(self) -> str | None:  # noqa: DOC201 - an attribute
        """What is mounted where the archive is to go, if the container would see nothing of what is copied there."""
        return self._mounts.hides(self._real)

    @property
    def paths(self) -> list[str]:  # noqa: DOC201 - an attribute
        """What is put in the folder, by its path in the container, without what is in that in turn."""
        return [self._in_container(top) for top in _tops(self._sent)]

    def differing(self) -> list[str]:
        """What is not there as it was sent, once it has been.

        Returns:
            list: the paths in the container

        Raises:
            NotCheckedError: that could not be told
        """
        if self._why_not:
            raise NotCheckedError(self._why_not)
        there = self._there(time.monotonic() + SECONDS, sent=True)
        return [
            self._in_container(name)
            for name, print_ in self._sent.items()
            # A hard link to what was not read says nothing either way.
            if (print_ is not None and (name not in there or there[name] not in (print_, None)))
            or (print_ != "folder" and self._mounts.hides(posixpath.join(self._real, name)))
        ]

    def _in_container(self, name: str) -> str:
        return posixpath.join(self._path, name)

    def _leads_to(self, path: str) -> str | None:
        chunks: Iterable[bytes] = ()
        try:
            chunks, about = self._container.get_archive(path)
        except LIBRARY_FAILURE_TYPES:
            return None  # the upload will say what is wrong
        finally:
            close_stream_quietly(chunks)
        return (about or {}).get("linkTarget") or None

    def _there(self, until: float, *, sent: bool = False) -> Prints:
        tops = _tops(self._sent)
        found: Prints = {}
        for top in tops if len(tops) <= _MOST_APART else ["."]:
            wanted = {name for name in self._sent if top in (".", name) or name.startswith(f"{top}/")}
            chunks: Iterable[bytes] = ()
            try:
                # As Docker takes it, `/.` is what is in the folder.
                chunks, about = self._container.get_archive(f"{self._path.rstrip('/')}/{top}")
                leads = (about or {}).get("linkTarget")
                if sent and leads and top != "." and not (self._sent.get(top) or "").startswith("link "):
                    raise NotCheckedError(f"{self._in_container(top)!r} is a link there")
                found |= _prints(chunks, until, wanted)
            except docker.errors.NotFound:
                continue
            except LIBRARY_FAILURE_TYPES as exc:
                raise NotCheckedError(f"reading it back failed: {reason(exc)}") from exc
            finally:
                close_stream_quietly(chunks)
        return found


def _chunks(archive: IO[bytes]) -> Iterator[bytes]:
    while chunk := archive.read(_CHUNK):
        yield chunk


class Mounts:
    """What is mounted in a container, by whether what Docker copies there is seen in it."""

    def __init__(self, document: dict[str, Any]) -> None:
        """Read them.

        Args:
            document: Docker's own document of the container
        """
        config = document.get("HostConfig") or {}
        # Before it has first started, some of them are only in what it was made with.
        mounts = [
            (mount.get("Type") == "tmpfs", mount.get("Destination") or mount.get("Target"))
            for mount in (*(document.get("Mounts") or ()), *(config.get("Mounts") or ()))
        ]
        seen = {"/", *(where for in_memory, where in mounts if where and not in_memory)}
        hides = {
            *_ITS_OWN,
            *(config.get("Tmpfs") or {}),
            *(where for in_memory, where in mounts if in_memory and where),
        }
        self._hides = {posixpath.normpath(where): where not in seen for where in seen | hides}

    def hides(self, path: str) -> str | None:
        """What hides something copied to a path, if anything does.

        Args:
            path: the path in the container

        Returns:
            str or None: where that is mounted
        """
        where = posixpath.normpath(f"/{path.lstrip('/')}")
        while where not in self._hides:
            where = posixpath.dirname(where)
        return where if self._hides[where] else None
