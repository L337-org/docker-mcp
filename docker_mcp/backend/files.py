"""The files this server saved: finding them, looking inside them, expanding and deleting them.

Where they are is `_storage.py`, and what is in an archive `_archives.py`.  Here they meet Docker: whether a container
uses a folder, and the redaction of what is read, which is by the host each file came from.  None of these takes a
host, so nothing after them redacts it.
"""

import logging
import re
import threading
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from docker_mcp import _hosts
from docker_mcp._failures import ANTICIPATED, reason
from docker_mcp._words import COMPOSE_LABEL
from docker_mcp.backend import _archives, _storage
from docker_mcp.backend._archives import MOST_TEXT as MOST_TEXT
from docker_mcp.backend._storage import Holder, Origin, Storage, Stored
from docker_mcp.backend._utils import _host_backed, host_read_path, in_container, open_host_read_file
from docker_mcp.backend.system import _get_client
from docker_mcp.exceptions import DockerMcpError, RemoteFailureError, ToolInputError
from docker_mcp.redaction import settings, wire
from docker_mcp.redaction.disk import COMPRESSED

logger = logging.getLogger(__name__)

# How long to wait for the hosts to say whether a folder is in use, before it is taken to be.
_ASK_SECONDS = 15
_SWEEP_SECONDS = 60 * 60


def storage() -> Storage:
    """This server's storage.

    Returns:
        Storage: as the settings have it
    """
    chosen = _storage.settings()
    return Storage(chosen.base, limit=chosen.limit, keep_seconds=chosen.hours * 3600, in_use=in_use)


# --- whether a folder is in use --------------------------------------------------------------------------


def _users_on(label: str) -> list[tuple[str, str]]:
    """The containers on a host, each with every path on the host's side that it was given.

    Args:
        label: the host's label

    Returns:
        list: the name of each, and the paths in one text
    """
    found = []
    for container in _get_client(label).containers.list(all=True, sparse=True):
        entry = container.attrs
        labels = entry.get("Labels") or {}
        # Compose reads its project again each time it is used, whether or not anything is mounted from it.
        project = [labels.get(f"{COMPOSE_LABEL}project.{part}") or "" for part in ("working_dir", "config_files")]
        paths = [mount.get("Source") or "" for mount in entry.get("Mounts") or []]
        found.append(((entry.get("Names") or [entry["Id"]])[0].lstrip("/"), "\n".join(paths + project)))
    return found


def in_use(folders: Sequence[Stored]) -> dict[str, Holder]:
    """Which folders a container has mounted or a Compose project runs from, stopped ones too.

    Asks every host at once, and does not wait long.  Where one cannot be asked, a folder may be in use there.

    Args:
        folders: the folders

    Returns:
        dict: those in use, or that may be, by reference
    """
    answers: dict[str, list[tuple[str, str]]] = {}
    failures: dict[str, str] = {}

    def ask(label: str) -> None:
        try:
            answers[label] = _users_on(label)
        except ANTICIPATED as exc:
            failures[label] = reason(exc)

    # Not `together`, which waits for every call to end.
    asking = {
        label: threading.Thread(target=ask, args=(label,), daemon=True, name=f"in-use-{label}")
        for label in (_hosts.labels() if folders else [])
    }
    for thread in asking.values():
        thread.start()
    give_up = time.monotonic() + _ASK_SECONDS
    for thread in asking.values():
        thread.join(max(give_up - time.monotonic(), 0))
    answered = {label: found for label, found in list(answers.items()) if label in asking}
    reached = {_hosts.resolve(label).url or "" for label in answered}
    silent = [label for label in asking if label not in answered]
    for label in silent:
        logger.info(
            "host %r could not say whether stored folders are in use: %s", label, failures.get(label, "no answer")
        )
    held: dict[str, Holder] = {}
    for folder in folders:
        # Its reference is in its path, however the host's own path to it begins.
        mention = re.compile(rf"(?<![0-9A-Za-z]){re.escape(folder.ref)}(?![0-9A-Za-z])")
        users = [
            f"container {name!r}" + (f" on host {label!r}" if _hosts.is_multi() else "")
            for label, found in answered.items()
            for name, paths in found
            if mention.search(paths)
        ]
        if users:
            held[folder.ref] = Holder(
                f"in use by {users[0]}" + (f" and {len(users) - 1} more" * (len(users) > 1)), True
            )
        elif silent:
            held[folder.ref] = Holder(f"it may be in use on {', '.join(silent)}, which did not answer", False)
        elif not set(folder.hosts) <= reached:
            held[folder.ref] = Holder("it may be in use on a host that this server does not have", False)
    return held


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
    dest_path: str | None,
    *,
    overwrite: bool = False,
    host: str | None = None,
) -> Stored:
    """Save an archive Docker is sending.

    Args:
        chunks: the archive
        container: the name of the container it is from
        inside: the path in it, or None for its whole file system
        dest_path: where to keep it, or None for a temporary one
        overwrite: whether to replace a file that is there
        host: the host label it is from, or None for the default

    Returns:
        Stored: the archive
    """
    source = _hosts.resolve(host)
    origin = Origin(container, inside, source.label, source.url or "")
    return storage().save_archive(chunks, origin, _archives.count, dest_path, overwrite=overwrite)


@contextmanager
def to_send(file: str) -> Generator[tuple[IO[bytes], str, int | None]]:
    """An archive to copy into a container: one this server saved, or any on its machine.

    Args:
        file: a reference, or the path of a tar archive

    Yields:
        tuple: the archive, what to call it in an error, and how many files it has, or None for a compressed one

    Raises:
        ToolInputError: there is no such file, or it is not a tar archive
    """
    if _storage.is_reference(file):
        kept = storage()
        with kept.opened(kept.find(file)) as (archive, stored):
            yield archive, repr(file), stored.files
        return
    path = host_read_path(file)
    if path.is_dir():
        raise ToolInputError(f"{str(path)!r} is a folder: make a tar archive of it, and give the path of that.")
    if path.exists() and not path.is_file():
        raise ToolInputError(f"{str(path)!r} is not a file.")
    with open_host_read_file(file) as archive:
        yield archive, repr(str(path)), _count_to_send(archive, path)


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


def file_expand(file: str, dest_path: str | None = None) -> Stored:
    """Expand a stored archive into a folder.

    Args:
        file: the archive's reference or path
        dest_path: a folder to make and keep, or None for a temporary one

    Returns:
        Stored: the folder
    """
    return _with_archive(
        file,
        lambda kept, archive, stored: kept.save_folder(
            stored, lambda into: _archives.expand(archive, into, kept.limit), dest_path
        ),
    )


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
