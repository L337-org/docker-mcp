"""The archives this server saved: finding them, looking inside them, and putting what is in them elsewhere.

Where they are is `_storage.py`, and what is in one `_archives.py`.  Here they meet Docker: what is read is redacted,
by the host each came from.  None of these takes a host, so nothing after them redacts it.
"""

import logging
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, NamedTuple

from docker_mcp import _hosts
from docker_mcp.backend import _archives, _storage
from docker_mcp.backend._archives import MOST_TEXT as MOST_TEXT
from docker_mcp.backend._archives import Expanded
from docker_mcp.backend._storage import Origin, Storage, Stored
from docker_mcp.backend._utils import _host_backed, host_read_path, in_container, open_host_read_file
from docker_mcp.exceptions import DockerMcpError, RemoteFailureError, ToolInputError
from docker_mcp.redaction import settings, wire
from docker_mcp.redaction.disk import COMPRESSED

logger = logging.getLogger(__name__)

# How much of an archive is copied at a time.
_CHUNK = 1024 * 1024
_SWEEP_SECONDS = 60 * 60


def storage() -> Storage:
    """This server's storage.

    Returns:
        Storage: as the settings have it
    """
    chosen = _storage.settings()
    return Storage(chosen.base, limit=chosen.limit, keep_seconds=chosen.hours * 3600)


# --- redaction -------------------------------------------------------------------------------------------


def _redacting(origin: Origin) -> tuple[str | None, bool]:
    """The host whose redaction applies to a file.

    By the address of the host it came from, as another server may have saved it under another label.

    Args:
        origin: where the file came from

    Returns:
        tuple: the label, or None where it is not redacted; and whether it is the host the file came from
    """
    same = [label for label in _hosts.labels() if (_hosts.resolve(label).url or "") == origin.host_url]
    if same:
        return next((label for label in same if settings.host_redacted(label)), None), True
    # Of a host that is not configured here, nothing says that it need not be redacted.
    return next(iter(settings.redacted_hosts()), None), False


def redacted[T](value: T, origin: Origin) -> T:
    """Something said of a stored file, with credentials replaced where what came from its host is redacted.

    Args:
        value: the value
        origin: where the file came from

    Returns:
        T: a copy, or the value itself
    """
    label, _ = _redacting(origin)
    return value if label is None else wire.REDACTOR.redact(value, label)


def _with_archive[T](  # noqa: DOC503 - raised outside its handler, so as not to chain
    file: str, use: Callable[[Storage, IO[bytes], Stored], T]
) -> T:
    """Do something with a stored archive, its errors redacted, as they quote names that came from a container.

    Args:
        file: its reference or path
        use: what to do, given the storage, the archive to read, and what is known of it

    Returns:
        T: what that returned

    Raises:
        DockerMcpError: of the type that was raised, its text redacted
    """
    kept = storage()
    stored = kept.find(file)
    try:
        with kept.opened(stored) as (archive, stored):
            return use(kept, archive, stored)
    except DockerMcpError as exc:
        failure = type(exc)(redacted(str(exc), stored.origin))
    # Raised here so that the first one, with the same text unredacted, is not its context.
    raise failure


# --- the operations ---------------------------------------------------------------------------------------


def save(
    chunks: Iterable[bytes],
    container: str,
    inside: str | None,
    dest_dir: str | None,
    *,
    overwrite: bool = False,
    host: str | None = None,
) -> Stored:
    """Save an archive Docker is sending.

    Args:
        chunks: the archive
        container: the name of the container it is from
        inside: the path in it, or None for its whole file system
        dest_dir: the folder to keep it in, or None for a temporary one
        overwrite: whether to replace a file that is there
        host: the host label it is from, or None for the default

    Returns:
        Stored: the archive
    """
    source = _hosts.resolve(host)
    origin = Origin(container, inside, source.label, source.url or "")
    return storage().save_archive(chunks, origin, _archives.count, dest_dir, overwrite=overwrite)


class Sending(NamedTuple):
    """An archive to copy into a container.

    Attributes:
        archive: the archive, at its start.
        called: what to call it in an error.
        size: how many bytes it is.
        files: how many files are in it, or None for a compressed one from elsewhere.
    """

    archive: IO[bytes]
    called: str
    size: int
    files: int | None


@contextmanager
def to_send(file: str) -> Generator[Sending]:
    """An archive to copy into a container: one this server saved, or any on its machine.

    Args:
        file: a reference, or the path of a tar archive

    Yields:
        Sending: the archive

    Raises:
        ToolInputError: there is no such file, or it is not a tar archive
    """
    if _storage.is_reference(file):
        kept = storage()
        with kept.opened(kept.find(file)) as (archive, stored):
            yield Sending(archive, repr(file), stored.size, stored.files)
        return
    path = host_read_path(file)
    if path.resolve().is_relative_to(storage().root.resolve()):
        raise ToolInputError(f"that is in the server's own folder, which only it uses. {_storage.HOW_TO_FIND}")
    if path.is_dir():
        raise ToolInputError(f"{str(path)!r} is a folder: make a tar archive of it, and give the path of that.")
    if path.exists() and not path.is_file():
        raise ToolInputError(f"{str(path)!r} is not a file.")
    with open_host_read_file(file) as archive:
        yield Sending(archive, repr(str(path)), path.stat().st_size, _count_to_send(archive, path))


def _count_to_send(archive: IO[bytes], path: Path) -> int | None:
    head = archive.read(8)
    archive.seek(0)
    if head.startswith(COMPRESSED):
        return None  # Docker reads it, and here it could turn out to be of any size
    try:
        files = _archives.count(archive)
    except RemoteFailureError as exc:
        raise ToolInputError(f"{str(path)!r} cannot be copied in: {exc}.") from exc
    archive.seek(0)
    return files


def file_list() -> list[Stored]:
    """Every stored file, the last used first.

    Returns:
        list: the files
    """
    return storage().all()


def file_contents(file: str, path: str | None = None) -> tuple[Stored, list[_archives.Member]]:
    """What is in a stored archive.

    Args:
        file: its reference or path
        path: a folder in it, to give only what is in that

    Returns:
        tuple: the archive, and its entries, not redacted
    """
    return _with_archive(
        file, lambda _, archive, stored: (stored, _archives.contents(archive, stored.origin.inside, path))
    )


def file_read(file: str, path: str | None = None) -> tuple[Stored, _archives.Text, list[str]]:
    """The text of one file in a stored archive, redacted.

    Args:
        file: the archive's reference or path
        path: the file in it; may be None where there is only one

    Returns:
        tuple: the archive, what was read, and its lines, which are none for a file that is not text
    """
    stored, found = _with_archive(
        file, lambda _, archive, stored: (stored, _archives.text(archive, stored.origin.inside, path))
    )
    if found.text is None:
        return stored, found, []
    lines = [line.removesuffix("\r") for line in found.text.removesuffix("\n").split("\n")] if found.text else []
    wanted = _within(lines, len(found.text) - found.spare)
    label, known = _redacting(stored.origin)
    if label is None:
        return stored, found, lines[:wanted]
    if known:
        wire.read_credentials(label)
    # Redacted together, so a credential written over several lines is found, and before any is left out.
    return stored, found, [line for at, line in wire.redact_arriving_lines(lines, label) if at < wanted]


def _within(lines: list[str], most: int) -> int:
    # How many lines start within that many characters.
    at = 0
    for count, line in enumerate(lines):
        if at >= most:
            return count
        at += len(line) + 1
    return len(lines)


def file_expand(file: str, dest_dir: str, path: str | None = None) -> tuple[Stored, Path, Expanded]:
    """Write what is in a stored archive to a folder outside the storage, for Docker or the user.

    Args:
        file: the archive's reference or path
        dest_dir: the folder to put it in, under the name it has in the container, and a number if
            something there has that
        path: the only file or folder in it to write, or None for all of it

    Returns:
        tuple: the archive, where its files are, and what was written; not redacted
    """

    def use(kept: Storage, archive: IO[bytes], stored: Stored) -> tuple[Stored, Path, Expanded]:
        def make(called: Callable[[str], Path]) -> Expanded:
            def place(name: str) -> Path:
                return called(name or stored.origin.container)

            def room(size: int) -> None:
                _storage.refuse_to_fill(kept.folder(dest_dir), size)

            return _archives.expand(archive, stored.origin.inside, place, kept.limit, room, path)

        return stored, *kept.place(dest_dir, make)

    return _with_archive(file, use)


def file_copy(file: str, dest_dir: str, *, overwrite: bool = False) -> Stored:
    """Write a stored archive, as the tar it is, outside the storage.  The one it is copied from stays.

    Args:
        file: its reference or path
        dest_dir: the folder to put it in
        overwrite: whether to replace a file that is there

    Returns:
        Stored: the copy, which is kept
    """

    def use(kept: Storage, archive: IO[bytes], stored: Stored) -> Stored:
        return kept.save_archive(_chunks(archive), stored.origin, _archives.count, dest_dir, overwrite=overwrite)

    return _with_archive(file, use)


def _chunks(archive: IO[bytes]) -> Iterator[bytes]:
    while chunk := archive.read(_CHUNK):
        yield chunk


def file_delete(file: str) -> Stored:
    """Delete a temporary file.

    Args:
        file: its reference or path

    Returns:
        Stored: what it was
    """
    kept = storage()
    stored = kept.find(file)
    kept.delete(stored)
    return stored


# --- while the server runs -----------------------------------------------------------------------------------


def startup_warnings() -> list[str]:
    """What the operator should know about the storage.

    Returns:
        list: a sentence, when this server runs in a container and the storage will go when that does
    """
    root = storage().root
    if not in_container() or _host_backed(root):
        return []
    return [
        f"stored files go in {str(root)!r}, which is lost with this container. Mount a volume there to keep them, such "
        f"as `-v docker-mcp-files:{root}`."
    ]


def _sweep_for_ever() -> None:
    while True:
        try:
            storage().sweep()
        except Exception as exc:  # noqa: BLE001 - housekeeping is tried again, and must not stop for good
            logger.warning("the stored files that are due to go were not deleted: %s: %s", type(exc).__name__, exc)
        time.sleep(_SWEEP_SECONDS)


def keep_sweeping() -> None:
    """Delete what is due now and every hour from then on, in the background."""
    threading.Thread(target=_sweep_for_ever, daemon=True, name="stored-files").start()
