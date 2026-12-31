# internal helpers shared across tool modules

import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from functools import lru_cache
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import IO, Any

from docker_mcp._env import env_flag, read_env  # noqa: F401

# Alias-aware env lookups, re-exported so tool modules can keep importing them from _utils.
from docker_mcp.exceptions import OperationCancelledError, ToolInputError

# Default cap (32 MiB) for tools that buffer a daemon-side byte stream *in band* and return it
# through the MCP protocol (where it is base64-encoded into the agent's context). Anything larger
# is impractical in band - use the `*_to_file` / `*_from_file` tool variants, which stream to/from
# a host path instead. The cap is per-call and overridable via each tool's `max_bytes` argument.
MAX_PAYLOAD_BYTES = 33_554_432

# Set in our published container images so the in-container guards engage even if /.dockerenv is
# ever absent (e.g. an unusual runtime). On the host (uvx) install neither signal is present, so
# every guard below is a no-op and the existing behaviour is unchanged.
IN_CONTAINER_ENV = "DOCKER_MCP_SERVER_IN_CONTAINER"

# /proc/self/mountinfo fstypes that never represent a host bind mount: the container's own overlay
# root and the assorted pseudo / in-memory filesystems. A path whose nearest mount is one of these
# is NOT backed by the host, so a write there is lost when the container exits. Real bind mounts
# (ext4, xfs, virtiofs, fuse.grpcfuse on Docker Desktop, ...) fall outside this set.
_PSEUDO_FSTYPES = frozenset(
    {
        "overlay",
        "tmpfs",
        "proc",
        "sysfs",
        "cgroup",
        "cgroup2",
        "devpts",
        "mqueue",
        "shm",
        "devtmpfs",
        "fuse.lxcfs",
        "nsfs",
        "tracefs",
        "debugfs",
        "securityfs",
        "pstore",
        "bpf",
        "configfs",
        "hugetlbfs",
        "fusectl",
        "ramfs",
        "binfmt_misc",
    }
)


@lru_cache(maxsize=1)
def package_version() -> str:
    """Installed docker-mcp-server version, or 'unknown' when it can't be resolved.

    The single version resolver for every externally-visible surface (User-Agent strings, provenance
    labels), so they always agree. Called at import time to build module-level User-Agent constants,
    so it must never raise - any metadata-lookup failure (not just a missing package) falls back to
    'unknown' rather than crashing the importing module. Cached: the metadata lookup is done once.

    Returns:
        str: the installed version, or 'unknown' when it cannot be resolved
    """
    try:
        return _pkg_version("docker-mcp-server")
    except Exception:  # noqa: BLE001 - import-time helper must never raise; any failure -> safe fallback
        return "unknown"


def in_container() -> bool:
    """True when this server is running inside a container.

    Docker writes `/.dockerenv` into every container, and our published images additionally set
    `DOCKER_MCP_SERVER_IN_CONTAINER=1`. Either signal flips on the in-container filesystem and
    self-termination guards; on the host install neither is present so those guards are inert.

    Returns:
        bool: True when this server is running inside a container
    """
    return env_flag(IN_CONTAINER_ENV) or Path("/.dockerenv").exists()


def _unescape_mountinfo_field(field: str) -> str:
    r"""Decode the octal escapes the kernel applies to mountinfo path fields (space/tab/newline/\\).

    Args:
        field: one mountinfo field, octal escapes included

    Returns:
        str: the field with its escapes decoded
    """
    return field.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def _read_mountinfo() -> list[tuple[str, str]]:
    """Return (mount_point, fstype) pairs from /proc/self/mountinfo, or [] if it can't be read.

    The format is `ID PARENT MAJ:MIN ROOT MOUNT_POINT OPTIONS... - FSTYPE SOURCE SUPER_OPTS`; the
    number of optional fields before the literal ` - ` separator varies, so we split on it.

    Returns:
        list: ``(mount_point, fstype)`` pairs, empty when mountinfo cannot be read
    """
    try:
        raw = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    mounts: list[tuple[str, str]] = []
    for line in raw.splitlines():
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        left_fields = left.split()
        right_fields = right.split()
        if len(left_fields) < 5 or not right_fields:
            continue
        mounts.append((_unescape_mountinfo_field(left_fields[4]), right_fields[0]))
    return mounts


def _host_backed(path: Path) -> bool:
    """True if `path` falls under a real host bind mount inside the container.

    Finds the longest mount point in /proc/self/mountinfo that is a prefix of the path (matching the
    directory it would live in, since the file itself may not exist yet) and checks that mount's
    fstype is not a pseudo / overlay filesystem. Conservative: returns False when mountinfo is
    unavailable, so the guards prefer a (recoverable) false alarm over a silent data-loss write.

    Args:
        path: the path to test; its directory is matched, since the file may not exist yet

    Returns:
        bool: True when it falls under a real host bind mount
    """
    mounts = _read_mountinfo()
    if not mounts:
        return False
    try:
        target = str(path.resolve())
    except OSError:
        target = str(path)
    best_len = -1
    best_fstype = ""
    for mount_point, fstype in mounts:
        mp = mount_point.rstrip("/") or "/"
        covers = mp == "/" or target == mp or target.startswith(mp + "/")
        if covers and len(mp) > best_len:
            best_len, best_fstype = len(mp), fstype
    return best_len >= 0 and best_fstype not in _PSEUDO_FSTYPES


def _unmapped_path_message(path: Path, *, for_write: bool, folder: bool = False) -> str:
    """Actionable error text telling the user how to bind-mount a host directory into the container.

    Args:
        path: the path that is not mounted
        for_write: whether the caller was writing, which changes the verb and the consequence
        folder: whether the path is that of a folder, which is then the one to mount

    Returns:
        str: the error text, naming the bind mount to add
    """
    if for_write:
        verb, consequence = (
            "write to",
            ("it would land in the container's ephemeral filesystem and be lost when the container exits"),
        )
        instead = ""
    else:
        verb, consequence = "read from", "no such path is visible inside the container"
        instead = " Where the tool takes `data`, a small payload can use that instead, which needs no mount."
    parent = path if folder else path.parent
    return (
        f"Cannot {verb} {path}: {consequence}. This docker-mcp-server is running in a container, so "
        f"host paths must be bind-mounted in. Add a mount for the directory to the `docker run` args "
        f"in your MCP client config - e.g. `-v {parent}:{parent}` (using the same path inside and out "
        f"keeps host and container paths identical) - then retry.{instead}"
    )


def assert_host_writable(dest_path: str, *, folder: bool = False) -> None:
    """Refuse a `dest_path` or `dest_dir` that is not on a host bind mount, before anything is written.

    A no-op outside a container. Inside one, a write to a non-mounted path silently lands in the
    container's overlay layer and vanishes on `--rm`, so we fail up front with mount instructions
    rather than reporting a phantom success.

    Args:
        dest_path: the destination the caller asked to write to
        folder: whether that is a folder to write in

    Raises:
        ToolInputError: running in a container and the destination is not on a host
            bind mount, so the write would land in the overlay and vanish with the container.
    """
    if not in_container():
        return
    if not _host_backed(Path(dest_path).expanduser()):
        raise ToolInputError(_unmapped_path_message(Path(dest_path).expanduser(), for_write=True, folder=folder))


def host_read_path(file_path: str) -> Path:
    """Resolve a host read path, enriching the "missing file" case with mount guidance in a container.

    Returns the expanded path unchanged on the host install, or when the file genuinely exists (it
    may legitimately live inside the container's image). Only when running in a container, the file
    is absent, and its location isn't a host bind mount do we raise the actionable mount message
    instead of letting a bare FileNotFoundError surface.

    Args:
        file_path: the path the caller supplied

    Returns:
        Path: the expanded path

    Raises:
        ToolInputError: running in a container and the file is missing because its
            directory is not mounted; the message names the mount to add.
    """
    path = Path(file_path).expanduser()
    if in_container() and not path.exists() and not _host_backed(path):
        raise ToolInputError(_unmapped_path_message(path, for_write=False))
    return path


def open_host_read_file(file_path: str) -> IO[bytes]:
    """Open a caller-supplied file for reading, as a `ToolInputError` when it cannot be opened.

    `host_read_path` resolves the path and explains an unmapped one inside a container; this adds the
    open itself, because a missing file, a directory passed where a file belongs, or a permission
    denial all raise a builtin `OSError` subclass - which the SDK reports as a crash with the text
    withheld, leaving the caller nothing to act on for an argument only they control.

    Converting `OSError` wholesale is safe here in a way it is not for writes: every failure mode of
    opening a named file for reading is something the caller can address by naming a different one.

    Args:
        file_path: the caller's path

    Returns:
        IO[bytes]: the open binary handle, for use as a context manager and for handing straight to a docker-py call
            that wants a binary file-like

    Raises:
        ToolInputError: the path could not be opened - missing, a directory where a
            file belongs, or not permitted.
    """
    path = host_read_path(file_path)
    try:
        return path.open("rb")
    except OSError as exc:
        raise ToolInputError(
            f"Cannot read {str(path)!r}: {exc.strerror or exc}. Pass a path to an existing, "
            f"readable file on the host running this server."
        ) from exc


def classify_host_kernel() -> str:
    """Best-effort host-OS classification from the shared kernel string.

    Containers share the host kernel, so this tailors socket-mount hints when the daemon is
    unreachable.

    Returns 'wsl2' (Windows/WSL2), 'docker-desktop' (LinuxKit VM - usually macOS), 'linux' (a native
    Linux daemon), or 'unknown' when os.uname() is unavailable (non-POSIX).

    Returns:
        str: the classification, used to tailor socket-mount hints
    """
    try:
        release = os.uname().release.lower()
    except AttributeError:  # os.uname() is POSIX-only
        return "unknown"
    if "microsoft" in release or "wsl" in release:
        return "wsl2"
    if "linuxkit" in release:
        return "docker-desktop"
    return "linux"


def pause(seconds: float, stop: threading.Event | None = None) -> None:
    """Pass the time between two looks at what is being waited for.

    Args:
        seconds: how long
        stop: set by whoever no longer wants the wait, which then ends at once

    Raises:
        OperationCancelledError: it was set
    """
    if stop is None:
        time.sleep(seconds)
    elif stop.wait(seconds):
        raise OperationCancelledError("only the waiting has ended.")


def close_stream_quietly(stream: Any) -> None:
    """Best-effort close of a docker `CancellableStream` (or anything with `.close()`).

    Used by the log/event tools that arm a watchdog timer to `stream.close()` on a wall-clock
    deadline: when the tool finishes first we still close to free the socket, and a close that
    races with the timer (or a stream that's already shut down) must not surface as an error.

    Catches broadly on purpose: docker-py's `CancellableStream.close()` reaches into the response's
    private socket internals, so beyond the expected `OSError` (already-shut-down socket) it can
    raise `AttributeError` on transports whose internals differ, and it *always* raises
    `DockerException` for an `ssh://` daemon (SSH streams aren't cancellable). This helper runs in a
    watchdog-timer thread and in tool `finally` blocks, so none of those may escape - mirrors
    `client.py:_close_client_quietly`.

    Args:
        stream: a docker ``CancellableStream``, or anything with ``.close()``
    """
    close = getattr(stream, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # noqa: S110, BLE001 - best-effort close; see docstring for why it's broad
        pass


def drop_none(**kwargs: Any) -> dict[str, Any]:
    """Return a dict containing only the kwargs whose value is not None.

    Used at `docker` module call sites where None means "let the SDK pick the default"
    and passing the key explicitly with value=None would override that default.

    Args:
        **kwargs: the candidate keyword arguments

    Returns:
        dict: only those whose value is not None
    """
    return {k: v for k, v in kwargs.items() if v is not None}


def refuse_missing_parent(path: Path) -> None:
    """Refuse a path to write to whose directory is not there.

    Checked rather than caught: making a file raises an `OSError` for a missing parent, which is the caller's path to
    fix, and for a full or read-only disk too, which is not the caller's doing.

    Args:
        path: the path

    Raises:
        ToolInputError: its parent is missing, or is a file
    """
    if not path.parent.is_dir():
        raise ToolInputError(
            f"Cannot write {str(path)!r}: {str(path.parent)!r} is not a directory. Create it first, "
            f"or choose a dest_path inside one that exists."
        )


def write_atomically(  # noqa: DOC502,DOC503 - whatever writing, the chunks or the check raises
    chunks: Iterable[bytes], path: Path, *, check: Callable[[IO[bytes]], Any] | None = None
) -> int:
    """Write a file whole or not at all, readable only by this user, replacing one that is there.

    Args:
        chunks: what to write
        path: where; its directory must exist
        check: given what was written before it is put in place, and raises if that is not right

    Returns:
        int: how many bytes were written

    Raises:
        OSError: it could not be written; what was at the path is untouched
    """
    # Beside it, so that putting it in place is a rename and never a copy.
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".partial")
    partial, written = Path(name), 0
    try:
        with os.fdopen(descriptor, "w+b") as handle:
            for chunk in chunks:
                handle.write(chunk)
                written += len(chunk)
            if check is not None:
                handle.seek(0)
                check(handle)
        # Closed first, as Windows needs.
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return written


def stream_to_file(
    chunks: Iterable[bytes],
    dest_path: str,
    *,
    overwrite: bool = False,
) -> tuple[Path, int]:
    """Stream byte chunks to a host file, returning the resolved path and the number of bytes written.

    Used by the `*_to_file` tool variants so a large daemon-side payload (image save, container
    export/archive) is written straight to disk instead of being buffered in memory and returned
    through MCP. `~` in `dest_path` is expanded; an existing file is refused unless `overwrite=True`,
    so the agent can't silently clobber a file the server's user can write.

    Writes to a sibling temp file and `os.replace()`s it into place on success, so a mid-stream
    failure (daemon disconnect, disk full, iterator error) never leaves a partial/corrupt file at
    `dest_path` and never truncates an existing file it ends up not replacing. The source iterator
    is best-effort closed either way, so an aborted docker stream doesn't leak its socket.

    When running in a container, refuses up front if `dest_path` isn't on a host bind mount (the
    write would otherwise be silently discarded on `--rm`); see `assert_host_writable`.

    Args:
        chunks: the byte chunks to write
        dest_path: where to write them
        overwrite: whether an existing file may be replaced

    Returns:
        tuple: ``(resolved path, bytes written)``

    Raises:
        ToolInputError: the destination already exists without ``overwrite``, its parent is
            not a directory, or it is not on a host bind mount.
    """
    assert_host_writable(dest_path)
    path = Path(dest_path).expanduser()
    if path.exists() and not overwrite:
        raise ToolInputError(f"{path} already exists; pass overwrite=True to replace it.")
    refuse_missing_parent(path)
    try:
        return path, write_atomically(chunks, path)
    finally:
        close_stream_quietly(chunks)


def as_byte_chunks(chunks: Iterable | bytes | bytearray | str) -> Iterable[bytes]:
    """Normalise a docker log/stream payload to bytes chunks, ready for `join_bounded`.

    Accepts either a stream of chunks or a whole payload. A whole `bytes`/`bytearray` is yielded as a
    single chunk rather than iterated, because iterating one yields ints that would stringify to
    decimal text and silently corrupt the result. `bytearray` is handled alongside `bytes` for the
    same reason at chunk level: it is not a subclass of `bytes`, so `str()` on one produces the
    literal text "bytearray(b'...')". Anything else is encoded.

    Closes the source in a `finally`. This generator sits between the caller's stream and
    `join_bounded`, and `join_bounded` can only close what it is handed - this wrapper - so without
    this the underlying docker stream's socket leaks whenever the byte cap aborts iteration, which
    is exactly the guarantee `join_bounded`'s own docstring makes.

    Args:
        chunks: a stream of chunks, or a whole payload as bytes, bytearray or str

    Yields:
        bytes: each chunk; a whole payload is yielded as one rather than iterated
    """
    if isinstance(chunks, (bytes, bytearray)):
        yield bytes(chunks)
        return
    if isinstance(chunks, str):
        yield chunks.encode("utf-8", errors="replace")
        return
    try:
        for chunk in chunks:
            if isinstance(chunk, (bytes, bytearray)):
                yield bytes(chunk)
            else:
                yield str(chunk).encode("utf-8", errors="replace")
    finally:
        close_stream_quietly(chunks)


def join_bounded(chunks: Iterable[bytes], max_bytes: int, what: str, remedy: str | None = None) -> bytes:
    """Concatenate bytes chunks, aborting if the running total would exceed max_bytes.

    Aborts with ToolInputError. A negative `max_bytes` is a caller bug rather than an answer to
    give a model, and stays a `ValueError`.

    `remedy` is what the message tells the caller to do about it, and it has to be passed by any
    caller whose own cap is fixed. The default names `max_bytes`, which is right for the tools that
    expose it as a parameter and useless for the ones that do not - being told to raise something
    they cannot reach is worse guidance than none, because it reads as actionable.

    Wraps the `b"".join(stream)` pattern used by tools that buffer a whole daemon-side
    payload (container export, image save, container archive) so a pathological input can't
    OOM the MCP server process. The cap is checked *before* the next chunk is appended, so
    the in-memory buffer never grows past `max_bytes`. The source iterator is best-effort closed
    in a finally so aborting on the cap doesn't leak the underlying docker stream's socket.

    Args:
        chunks: the byte chunks to concatenate
        max_bytes: the ceiling on the running total
        what: what is being joined, for the error message
        remedy: what the caller could do instead, for the error message

    Returns:
        bytes: the concatenated payload

    Raises:
        ToolInputError: the total would exceed ``max_bytes``.
        ValueError: ``max_bytes`` is negative, which is a caller bug rather than an answer to
            give a model.
    """
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be non-negative, got {max_bytes}")
    collected = bytearray()
    try:
        for chunk in chunks:
            if len(collected) + len(chunk) > max_bytes:
                advice = remedy or "Raise max_bytes if a larger payload is intended."
                raise ToolInputError(
                    f"{what} exceeded max_bytes={max_bytes}; aborted to prevent memory exhaustion. {advice}"
                )
            collected.extend(chunk)
    finally:
        close_stream_quietly(chunks)
    return bytes(collected)
