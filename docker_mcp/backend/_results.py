"""Large results: capturing a CLI command's output through a file, then filtering, redacting and paging it.

Some `docker` subcommands produce output far larger than an MCP client will accept in one result, such as
Docker Scout's SBOM of a large image.  Captured stdout is capped at
`MAX_CLI_OUTPUT_BYTES`, so such output arrives cut off and fails to parse.  This module holds the pieces a
tool needs to return a result like that anyway, none of them specific to Scout:

- `run_docker_to_file` runs a command that writes its output to a file, locally or over the remote-exec
  fallback, and returns the file's bytes.  The file lives in a private temporary directory that is removed
  before the call returns, so nothing persists on disk.
- `redact_for_host` redacts a copy of a value the way the redaction wire will, so a tool can filter and
  page by what the client will actually see.  Only the copy is redacted: the tool returns the original and
  the wire redacts it on the way out, as it does every result, so the wire stays the one place that
  decides what the client receives.
- `matches` and `keep_matching` are the search filters: case-insensitive substring matches against one or
  more fields of each item, judged on its redacted copy.
- `first_page` and `next_page` page a list of items to `PAGE_BUDGET_CHARS` of serialised result.  When the
  items do not fit one page they are kept in `RESULTS`, an in-memory store with a total size cap,
  least-recently-used eviction and an idle expiry, and the page carries a cursor for the next one.  Every
  page of a result therefore comes from one run of the command.

Filtering and paging by the redacted copy matters: a filter then matches only the text the client could see
anyway, so it cannot be used to probe a redacted value, and a page's size is that of what the client receives.
"""

import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from docker_mcp import _hosts
from docker_mcp._json_text import compact_json
from docker_mcp.backend._cli import (
    CliResult,
    remote_cli_session,
    require_plugin,
    run_docker,
    run_in_session,
    should_remote_exec,
)
from docker_mcp.exceptions import ToolInputError, ToolRefusalError

# Well under the largest text result a client shows inline rather than setting aside (Claude Code's limit
# is a character count, which is why this is one), leaving room for redaction markers the wire may add.
# Measured as compact JSON, which is how a tool result reaches the client.
PAGE_BUDGET_CHARS = 30_000

# The stored results' total size, measured as their serialised JSON: room for many results at once, while
# bounding the memory they take.  Python's own objects take more than the serialised size.
STORE_CAP_CHARS = 64 * 1024 * 1024

# How long a stored result outlives its last read.  Paging normally happens within minutes; an expired
# cursor costs one run of the command again.
IDLE_EXPIRY_SECONDS = 15 * 60

# The largest output file `run_docker_to_file` reads: above any report expected, since parsing JSON takes
# several times the file's size in memory.
MAX_OUTPUT_FILE_BYTES = 128 * 1024 * 1024

# Stands in for the output file's path in the argv given to `run_docker_to_file`, which replaces it with
# a real path on whichever host runs the command.  A NUL cannot occur in a real argument.
OUTPUT_PATH = "\0output-path\0"


# --- capturing output through a file ----------------------------------------------------------------


@dataclass(frozen=True)
class FileCapture:
    """The outcome of a command that wrote its output to a file.

    Attributes:
        result: the command's exit status and its captured stdout and stderr
        content: the output file's bytes, or None when the command failed or wrote no file
    """

    result: CliResult
    content: bytes | None


def _with_output_path(args: Sequence[str], path: str) -> list[str]:
    if args.count(OUTPUT_PATH) != 1:
        raise ValueError("run_docker_to_file needs OUTPUT_PATH exactly once in its argv")
    return [path if arg == OUTPUT_PATH else arg for arg in args]


def _local_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return None


def _check_size(size: int | None, args: Sequence[str]) -> bool:
    """Whether there is an output file to read, refusing one too large to parse safely.

    Args:
        size: the file's size, or None when the command wrote none
        args: the command's argv, for the error message

    Returns:
        bool: True when there is a file to read

    Raises:
        ToolRefusalError: the file is larger than `MAX_OUTPUT_FILE_BYTES`
    """
    if size is None:
        return False
    if size > MAX_OUTPUT_FILE_BYTES:
        raise ToolRefusalError(
            f"`docker {' '.join(a for a in args if a != OUTPUT_PATH)}` wrote {size // (1024 * 1024)} MiB of output, "
            f"past this server's limit of {MAX_OUTPUT_FILE_BYTES // (1024 * 1024)} MiB for parsing it; narrow "
            "the request (a platform, for example) or run the command with the docker CLI directly."
        )
    return True


def run_docker_to_file(  # noqa: DOC502
    args: Sequence[str],
    *,
    timeout: float,
    host: str | None = None,
    plugin: str | None = None,
) -> FileCapture:
    """Run `docker <args...>` with its output written to a temporary file, and return the file's bytes.

    For a subcommand whose output is too large for captured stdout (`MAX_CLI_OUTPUT_BYTES`) but which can
    write it to a file, such as `docker scout sbom -o FILE`.  `OUTPUT_PATH` marks where the file's path
    goes in `args`.  The file is written to a private temporary directory, read, and removed before this
    returns, whether or not the command succeeded.  Like `run_docker`, this does not raise on a non-zero
    exit: check `result.returncode`.

    The command runs where `run_docker` would run it, or with no usable local CLI (or `plugin`) on the
    `ssh://` host itself, as `should_remote_exec` decides; the file is then written in the session's
    private directory there and read straight into memory, never onto this host's disk, so a server in a
    container needs no host bind mount for it.

    Args:
        args: the docker argv without the binary, holding `OUTPUT_PATH` exactly once
        timeout: seconds allowed for the command (also bounds the SSH handshake on the remote path)
        host: configured host label, or None for the default host
        plugin: the CLI plugin the command needs, such as "scout", or None

    Returns:
        FileCapture: the command's result and the file's bytes, which are None when it wrote no file

    Raises:
        ToolRefusalError: the file is larger than `MAX_OUTPUT_FILE_BYTES`
        CapabilityError: the CLI or plugin is missing and there is no remote host to run it on
    """
    if should_remote_exec(host, plugin=plugin):
        # The remote file is removed with the session's private directory.
        with remote_cli_session(host, timeout=timeout) as session:
            remote_file = session.reserve_path()
            result = run_in_session(session, _with_output_path(args, remote_file), timeout=timeout)
            wrote = result.returncode == 0 and _check_size(session.file_size(remote_file), args)
            content = session.read_file(remote_file) if wrote else None
        return FileCapture(result=result, content=content)
    if plugin is not None:
        require_plugin(plugin)
    with tempfile.TemporaryDirectory(prefix="docker-mcp-server-") as scratch:
        local_file = Path(scratch) / "output"
        result = run_docker(_with_output_path(args, str(local_file)), timeout=timeout, host=host)
        wrote = result.returncode == 0 and _check_size(_local_size(local_file), args)
        content = local_file.read_bytes() if wrote else None
    return FileCapture(result=result, content=content)


# --- redaction --------------------------------------------------------------------------------------


def redact_for_host(value: Any, host: str | None) -> Any:
    """A redacted copy of a value, as the redaction wire will redact it for a result from this host.

    For a tool that filters or pages its output: doing either by the unredacted value would let a filter
    match text the client never sees, and size pages by text the wire then changes.  The wire has already
    refreshed the host's harvest before the tool runs, so this uses the same values it will.  Return the
    original, not this copy: the wire redacts the result on its way out, as it does every result.

    Args:
        value: the data to redact: a string, dict or list, nested to any depth
        host: the host label the call targets, or None for the default host

    Returns:
        Any: a copy with credentials replaced by markers on a redacted host, else the value itself
    """
    # Imported here: docker_mcp.redaction imports the back end, so at the top this could be circular.
    from docker_mcp.redaction import settings
    from docker_mcp.redaction.wire import REDACTOR

    label = _hosts.resolve(host).label
    if not settings.host_redacted(label):
        return value
    return REDACTOR.redact(value, label)


def redact_lines_for_host(lines: list[str], host: str | None) -> list[tuple[int, str]]:
    """Lines redacted as the one text they came from, as `redact_for_host` redacts a value.

    Args:
        lines: the lines, without their line ends
        host: the host label the call targets, or None for the default host

    Returns:
        list: each line left, with its position in `lines`; a credential written over several leaves one
    """
    from docker_mcp.redaction import settings
    from docker_mcp.redaction.wire import REDACTOR

    label = _hosts.resolve(host).label
    if not settings.host_redacted(label):
        return list(enumerate(lines))
    return REDACTOR.redact_lines(lines, label)


# --- search filters ---------------------------------------------------------------------------------


def matches(needle: str | None, values: Iterable[str | None]) -> bool:
    """Whether a filter matches: `needle` occurs in any of `values`, ignoring case.

    Args:
        needle: the filter's text, or None for no filter, which matches everything
        values: the item's values the filter searches; a None among them is skipped

    Returns:
        bool: True when there is no filter or any value contains it
    """
    if needle is None:
        return True
    folded = needle.casefold()
    return any(value is not None and folded in value.casefold() for value in values)


type Filter[T] = tuple[str | None, Callable[[T], Iterable[str | None]]]


def keep_matching[T](items: Sequence[T], filters: Sequence[Filter[T]], *, host: str | None) -> list[T]:
    """The items every filter matches, judged on their redacted copies, in their original order.

    Args:
        items: the items to search
        filters: (needle, values) pairs, where `values` returns the values of an item's redacted copy that the
            filter searches, and a None needle is no filter
        host: the host label the call targets, or None for the default host

    Returns:
        list: the matching items themselves, not their redacted copies
    """
    active = [(needle, values) for needle, values in filters if needle is not None]
    if not active:
        return list(items)
    seen = redact_for_host(list(items), host)
    return [
        item for item, copy in zip(items, seen, strict=True) if all(matches(n, values(copy)) for n, values in active)
    ]


# --- stored results and paging -----------------------------------------------------------------------


@dataclass
class _Stored:
    call: str
    header: dict[str, Any]
    reserve: int
    items: list[Any]
    lengths: list[int]
    size: int
    last_read: float = field(default=0.0)
    limit: int | None = None
    from_end: bool = False
    budget: int = PAGE_BUDGET_CHARS


class ResultStore:
    """Results kept in memory so later pages come from the same run.  Thread-safe.

    Bounded by the total serialised size of what it holds: storing past the cap evicts the least
    recently read results first, and a result idle for longer than the expiry is dropped.
    """

    def __init__(
        self,
        *,
        cap_chars: int = STORE_CAP_CHARS,
        idle_seconds: float = IDLE_EXPIRY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start empty.

        Args:
            cap_chars: the most serialised characters held across every result
            idle_seconds: how long a result outlives its last read
            clock: the time source, in seconds
        """
        self._lock = threading.Lock()
        self._results: dict[str, _Stored] = {}
        self._cap = cap_chars
        self._idle = idle_seconds
        self._clock = clock

    def _expire(self, now: float) -> None:
        for key in [key for key, stored in self._results.items() if now - stored.last_read > self._idle]:
            del self._results[key]

    def put(self, stored: _Stored) -> str:
        """Keep a result, evicting the least recently read ones if the cap needs the room.

        Args:
            stored: the result

        Returns:
            str: the result's identifier, for a cursor

        Raises:
            ToolRefusalError: the result alone is larger than the cap
        """
        if stored.size > self._cap:
            raise ToolRefusalError(
                f"This result is too large to page: {stored.size} characters, past the limit of {self._cap} for "
                "results held between calls. Narrow it with the tool's filters."
            )
        with self._lock:
            now = self._clock()
            self._expire(now)
            held = sum(result.size for result in self._results.values())
            for key in sorted(self._results, key=lambda key: self._results[key].last_read):
                if held + stored.size <= self._cap:
                    break
                held -= self._results.pop(key).size
            stored.last_read = now
            key = secrets.token_urlsafe(9)
            self._results[key] = stored
            return key

    def get(self, key: str, call: str) -> _Stored:
        """The stored result a cursor names, marked as read now.

        Args:
            key: the result's identifier, from the cursor
            call: the identity of the call asking for it, which must be the one that stored it

        Returns:
            _Stored: the result

        Raises:
            ToolInputError: no result is stored under the key (it expired, was evicted or never existed), or
                it was stored for a call with different arguments
        """
        with self._lock:
            now = self._clock()
            self._expire(now)
            stored = self._results.get(key)
            if stored is None:
                raise ToolInputError(
                    f"The cursor {key!r} has expired or is unknown: results are kept for "
                    f"{self._idle // 60:.0f} minutes after their last page was read, and less when many are "
                    "held. Repeat the call without `cursor` to start again."
                )
            if stored.call != call:
                raise ToolInputError(
                    "This cursor was issued for a call with different arguments. Repeat the call that returned "
                    "it, changing only `cursor`, or omit `cursor` to start a new result."
                )
            stored.last_read = now
            return stored

    def clear(self) -> None:
        """Drop every stored result."""
        with self._lock:
            self._results.clear()


RESULTS = ResultStore()


def call_identity(tool: str, arguments: dict[str, Any]) -> str:
    """The identity of a call, which a cursor is bound to: the tool and every argument but `cursor`.

    Args:
        tool: the tool's name
        arguments: the call's arguments, by name

    Returns:
        str: a string equal for two calls exactly when they would produce the same result
    """
    return compact_json([tool, sorted((name, value) for name, value in arguments.items() if name != "cursor")])


# A cursor is the stored result's key and the offset of the page's first item.  The longest a key can
# be, for reserving room in the page budget before the key exists.
_KEY_CHARS = 12
_CURSOR_SEPARATOR = "."


def _reserve(header: dict[str, Any], total: int) -> int:
    # The page with no items and the longest cursor it could carry: every number at its widest, and a key
    # of full length.  `header` is the redacted copy, the form the client receives.
    cursor = "x" * (_KEY_CHARS + len(_CURSOR_SEPARATOR) + len(str(total)))
    return len(compact_json({**header, "items": [], "total": total, "offset": total, "next_cursor": cursor}))


def _page(stored: _Stored, offset: int, key: str | None) -> dict:
    total = len(stored.items)
    used = stored.reserve
    end = offset
    while end < total:
        cost = stored.lengths[end] + (1 if end > offset else 0)
        # A single item larger than the budget is still returned alone on its page, so paging always ends.
        if end > offset and used + cost > PAGE_BUDGET_CHARS:
            break
        used += cost
        end += 1
    next_cursor = f"{key}{_CURSOR_SEPARATOR}{end}" if key is not None and end < total else None
    return {
        **stored.header,
        "items": stored.items[offset:end],
        "total": total,
        "offset": offset,
        "next_cursor": next_cursor,
    }


def first_page(  # noqa: DOC502 - the refusal is raised by ResultStore.put
    call: str, header: dict[str, Any], items: list[Any], *, host: str | None, store: ResultStore | None = None
) -> dict:
    """The first page of a result, keeping the result for later pages when it does not fit in one.

    A page is `header` with `items` (this page's), `total` (across every page), `offset` (of this page's
    first item) and `next_cursor` (pass it back for the next page, or None on the last) added.  It is at
    most `PAGE_BUDGET_CHARS` of compact JSON as the client receives it, redacted, unless a single item is
    larger alone.  Pass items already filtered, with `keep_matching`, and unredacted: see the module's
    docstring.

    Args:
        call: the call's identity, from `call_identity`
        header: the fields repeated on every page, such as what the result describes
        items: every item of the result, in order
        host: the host label the call targets, or None for the default host, for sizing pages as redacted
        store: where to keep the result; `RESULTS` when None

    Returns:
        dict: the first page

    Raises:
        ToolRefusalError: the result does not fit one page and is too large to keep
    """
    shown_header, shown_items = redact_for_host([header, items], host)
    lengths = [len(compact_json(item)) for item in shown_items]
    stored = _Stored(
        call=call,
        header=header,
        reserve=_reserve(shown_header, len(items)),
        items=items,
        lengths=lengths,
        size=sum(lengths),
    )
    page = _page(stored, 0, None)
    if page["next_cursor"] is None and len(page["items"]) == len(items):
        return page
    key = (store or RESULTS).put(stored)
    return _page(stored, 0, key)


def refuse_cursor_without_verbose(cursor: str | None, verbose: bool) -> None:
    """Refuse a cursor on a call that pages nothing, for a tool whose items come only with `verbose=True`.

    Args:
        cursor: the call's `cursor` argument
        verbose: the call's `verbose` argument

    Raises:
        ToolInputError: a cursor was passed without `verbose=True`
    """
    if cursor is not None and not verbose:
        raise ToolInputError("`cursor` pages the items of a `verbose=True` call; pass it with `verbose=True`.")


def next_page(call: str, cursor: str, *, store: ResultStore | None = None) -> dict:
    """The page a cursor from `first_page` or an earlier `next_page` names.

    Args:
        call: the call's identity, from `call_identity`; it must match the call that started the result
        cursor: the `next_cursor` of the previous page
        store: where the result is kept; `RESULTS` when None

    Returns:
        dict: the page, shaped as `first_page`'s

    Raises:
        ToolInputError: the cursor is malformed, expired or unknown, or was issued for different arguments
    """
    key, separator, offset_text = cursor.rpartition(_CURSOR_SEPARATOR)
    valid = bool(separator and key and offset_text.isdigit())
    stored = (store or RESULTS).get(key, call) if valid else None
    if stored is None or int(offset_text) >= len(stored.items):
        raise ToolInputError(f"{cursor!r} is not a cursor this server issued: pass a `next_cursor` value unchanged.")
    offset = int(offset_text)
    return _page(stored, offset, key)


# --- rows of a grouped tool's result --------------------------------------------------------------------


def _rows(stored: _Stored, name: str, at: int, key: str | None) -> dict[str, Any]:
    """One page of rows, saying how many there are only when it is not all of them.

    Args:
        stored: the result
        name: the key its rows go under
        at: the row the page starts from, or ends before when paged from the end
        key: the stored result's identifier, or None before it is stored

    Returns:
        dict: the page
    """
    total = len(stored.items)
    start = end = at
    used, most = stored.reserve, stored.limit or total
    while end - start < most and (start > 0 if stored.from_end else end < total):
        used += stored.lengths[start - 1 if stored.from_end else end] + 1
        # A row larger than a page is still returned, alone, so paging always ends.
        if end > start and used > stored.budget:
            break
        if stored.from_end:
            start -= 1
        else:
            end += 1
    page = {**stored.header, name: stored.items[start:end]}
    if end - start < total:
        page["total"] = total
    onward, more = (start, start > 0) if stored.from_end else (end, end < total)
    if more:
        page["next_cursor"] = f"{key or ''}{_CURSOR_SEPARATOR}{onward}"
    return page


def first_rows(  # noqa: DOC502 - the refusal is raised by ResultStore.put
    call: str,
    header: dict[str, Any],
    rows: list[Any],
    *,
    name: str,
    limit: int | None = None,
    from_end: bool = False,
    budget: int = PAGE_BUDGET_CHARS,
    store: ResultStore | None = None,
) -> dict[str, Any]:
    """The first page of a grouped tool's rows, keeping them for later pages when they do not fit.

    Args:
        call: the call's identity, from `call_identity`
        header: the rest of the result, repeated on every page
        rows: every row, as the client will see it: searched and redacted
        name: the key the rows go under
        limit: the most rows on a page, or None for as many as fit
        from_end: start with the last rows and page towards the first
        budget: the most characters of JSON on a page
        store: where to keep the rows; `RESULTS` when None

    Returns:
        dict: the page, with `total` when it is not every row and `next_cursor` when more follow

    Raises:
        ToolRefusalError: the rows do not fit one page and are too large to keep
    """
    lengths = [len(compact_json(row)) for row in rows]
    stored = _Stored(
        call=call,
        header=header,
        reserve=_reserve(header, len(rows)),
        items=rows,
        lengths=lengths,
        size=sum(lengths),
        limit=limit,
        from_end=from_end,
        budget=budget,
    )
    at = len(rows) if from_end else 0
    page = _rows(stored, name, at, None)
    if "next_cursor" not in page:
        return page
    return _rows(stored, name, at, (store or RESULTS).put(stored))


def next_rows(call: str, cursor: str, *, name: str, store: ResultStore | None = None) -> dict[str, Any]:
    """The page of rows a cursor from `first_rows` or an earlier `next_rows` names.

    Args:
        call: the call's identity, which must match the call that started the result
        cursor: the `next_cursor` of the previous page
        name: the key the rows go under
        store: where the rows are kept; `RESULTS` when None

    Returns:
        dict: the page

    Raises:
        ToolInputError: the cursor is malformed, expired or unknown, or was issued for different arguments
    """
    key, _, at = cursor.rpartition(_CURSOR_SEPARATOR)
    stored = (store or RESULTS).get(key, call) if key and at.isascii() and at.isdigit() else None
    if stored is None or not 0 <= int(at) <= len(stored.items):
        raise ToolInputError("`cursor` is not one this server issued: pass a `next_cursor` value unchanged.")
    return _rows(stored, name, int(at), key)
