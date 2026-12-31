"""The wire: applying redaction to every call that reaches a redacted host.

`docker_mcp/_call.py` takes each call through here twice.  `prepare` comes before it runs: it refuses what cannot be
redacted, swaps markers in the arguments back, and reads the host's credentials so there is something to look for.
`redact_answer` comes after.  Between the two, the back end passes what Docker sent through `redact_arrival` as it
arrives, before anything cuts, quotes or splits it, since a credential in pieces no longer looks like one.  So the
last pass is a safety net, for what an answer gained on the way or a credential learnt meanwhile.

Each call is judged by the host it reaches.  A call to a host that is not redacted passes through untouched, even
where its output holds a value harvested from a redacted host, since redacting it would confirm the value is reused
there.  Operations that reach no host are listed as such and never redacted; a test holds the list to the tools.
"""

import logging
import os
import re
import threading
from pathlib import Path
from typing import IO, Any

from docker_mcp import _hosts
from docker_mcp._failures import ANTICIPATED, explain
from docker_mcp._operations import CONNECTION_CONTROL, OPERATIONS, Effect
from docker_mcp.exceptions import DockerMcpError, RedactionBudgetError, RemoteFailureError
from docker_mcp.redaction import disk, settings, swap
from docker_mcp.redaction.harvest import HostHarvest, credential_values
from docker_mcp.redaction.redactor import Redactor
from docker_mcp.redaction.store import BUDGET_MESSAGE

logger = logging.getLogger("docker_mcp.redaction")

REDACTOR = Redactor()

# Operations with no `host` argument, each because it reaches no daemon: the CLI context registry on this
# machine, registries and Docker Hub over HTTPS, and the files this server saved, whose back end redacts them itself
# for the host each came from.  What is said of a job was redacted for its host as that was learnt.
# tests/test_operations.py holds this to the operations that take no `host`, so adding one means deciding here
# whether its output is daemon data.
NO_DAEMON_TOOLS = frozenset(
    {
        "context_create",
        "context_inspect",
        "context_list",
        "context_remove",
        "context_use",
        "file_contents",
        "file_delete",
        "file_expand",
        "file_keep",
        "file_list",
        "file_read",
        "hub_rate_limit",
        "hub_repo_info",
        "hub_tags",
        "job_cancel",
        "job_list",
        "registry_image_config",
        "registry_manifest",
        "registry_tags",
    }
)

# Operations that write daemon output to a file on the server host, which is not redacted.  A test holds this to
# those that take a `dest_dir` or a `dest_path`.
FILE_TOOLS = ("container_download", "container_export", "file_expand", "file_keep", "image_save")

# A Compose project's `.env` file larger than this is not read for the harvest.
_MAX_ENV_FILE_BYTES = 1024 * 1024
# Keys under which a result names a container or service, for asking the harvest about ones it has not
# seen.
_ID_KEYS = frozenset({"id", "Id", "ID", "ContainerID", "ServiceID", "Container"})
_ID_VALUE = re.compile(r"[0-9a-f]{12,64}")

_harvests: dict[str, HostHarvest] = {}
_harvests_lock = threading.Lock()


def _client_for(label: str) -> Any:
    # Imported here: the back end imports this package, so at the top this could be circular.
    from docker_mcp.backend.system import _get_client

    return _get_client(label)


def _harvest_for(label: str) -> HostHarvest:
    with _harvests_lock:
        harvest = _harvests.get(label)
        if harvest is None:
            harvest = HostHarvest(label, _client_for, REDACTOR.remember)
            _harvests[label] = harvest
        return harvest


def _redacted_host(operation: str, host: str | None) -> str | None:
    """The host a call's output is redacted for.

    Args:
        operation: the operation called
        host: the host label it was sent to, or None for the default

    Returns:
        str or None: the host's label, or None when the output is not redacted
    """
    if operation in NO_DAEMON_TOOLS:
        return None
    label = _hosts.default().label if host is None else host
    # An unknown label is left for the call itself to refuse, with its own message.
    return label if label in _hosts.labels() and settings.host_redacted(label) else None


def _compose_env_file(arguments: dict[str, Any]) -> Path:
    # Compose reads `.env` from the project directory, which is the directory of the first compose file
    # when one is named.  The tools run Compose from `project_dir`, so a relative file is relative to it.
    working = Path(arguments.get("project_dir") or os.getcwd())
    files = arguments.get("files") or []
    if files:
        return (working / files[0]).parent / ".env"
    return working / ".env"


def _env_file_value(raw: str) -> str:
    # Compose's `.env` rules, as compose-go's dotenv parser applies them: a quoted value runs to its first
    # unescaped closing quote, a backslash before that quote escaping it and any other backslash kept; an
    # unquoted value ends at ` #`, which starts a comment.  Not followed: the escape sequences Compose
    # expands in double quotes, variable interpolation, and quoted values spanning lines.
    raw = raw.strip()
    if raw[:1] not in ("'", '"'):
        return raw.split(" #", 1)[0].rstrip()
    quote, chars, escaped = raw[0], [], False
    for char in raw[1:]:
        if escaped:
            chars.append(char if char == quote else "\\" + char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            return "".join(chars)
        else:
            chars.append(char)
    return ""  # unterminated: Compose refuses the file, so there is no value to harvest


def _harvest_compose_env(arguments: dict[str, Any], label: str) -> None:
    env_file = _compose_env_file(arguments)
    try:
        if not env_file.is_file() or env_file.stat().st_size > _MAX_ENV_FILE_BYTES:
            return
        lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.info("redaction harvest: could not read %s: %s", env_file, exc)
        return
    assignments = [line.strip().removeprefix("export ").strip() for line in lines if not line.lstrip().startswith("#")]
    for value in credential_values(assignments):
        if value := _env_file_value(value):
            REDACTOR.remember(value, label)


def _mentioned_ids(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _ID_KEYS and isinstance(item, str) and _ID_VALUE.fullmatch(item):
                found.add(item)
            else:
                found |= _mentioned_ids(item)
    elif isinstance(value, list | tuple):
        for item in value:
            found |= _mentioned_ids(item)
    return found


def _harvest_failure(exc: BaseException, label: str, outcome: str) -> RemoteFailureError:
    # A failed harvest refuses the call: going ahead would return output that a value the harvest could not read
    # might be in.
    return RemoteFailureError(
        f"Reading the values to redact from host {label!r} failed, {outcome}, since it could not be redacted "
        f"reliably: {explain(exc)}"
    )


def read_credentials(label: str) -> None:  # noqa: DOC503 - raised outside the handler, so as not to chain
    """Read a redacted host's credentials again, unless that was done a moment ago, so there is something to look for.

    Args:
        label: the host's label

    Raises:
        RemoteFailureError: they could not be read
    """
    try:
        _harvest_for(label).ensure_fresh()
    except ANTICIPATED as exc:
        failure = _harvest_failure(exc, label, "so the call was not made")
    else:
        return
    raise failure


def prepare(  # noqa: DOC503 - some raised by what it calls, one outside its handler so as not to chain
    operation: str, arguments: dict[str, Any], *, command_line: bool = False
) -> dict[str, Any]:
    """What a call needs before it runs: refusals, markers swapped back, files searched, a fresh harvest.

    Args:
        operation: the operation about to run
        arguments: its arguments, by name; not modified
        command_line: they mostly reach the docker CLI's command line, where a credential is refused unless it
            goes through the CLI's environment

    Returns:
        dict: the arguments to call with, the same object when no marker was swapped back

    Raises:
        MarkerRefusedError: a marker cannot be swapped back or is in a file the call reads
        RedactionBudgetError: no more can be redacted until the server restarts
        RemoteFailureError: the host's credentials could not be read
    """
    host = arguments.get("host")
    label = _redacted_host(operation, host)
    writes = OPERATIONS[operation] is not Effect.READ_ONLY
    if writes and settings.any_redacted():
        arguments = _swap(operation, arguments, redacted=label is not None, command_line=command_line)
    if label is None:
        return arguments
    if REDACTOR.budget_reached():
        raise RedactionBudgetError(BUDGET_MESSAGE)
    if writes and not _hosts.is_read_only(label):
        disk.search_files(operation, arguments, label)
    # Connection control must work on a host whose client is wedged, which a harvest would fail on.
    if operation not in CONNECTION_CONTROL:
        read_credentials(label)
    if operation.startswith("compose_"):
        _harvest_compose_env(arguments, label)
    return arguments


def _swap(operation: str, arguments: dict[str, Any], *, redacted: bool, command_line: bool) -> dict[str, Any]:
    if operation in NO_DAEMON_TOOLS:
        # No host to swap a marker back for.
        return swap.swap_markers(REDACTOR, operation, arguments, None, swaps=False, command_line=command_line)
    label = _hosts.resolve(arguments.get("host")).label
    # A marker is swapped back only on a redacted host that accepts writes.  Elsewhere every one is refused rather
    # than reaching the daemon or a registry as literal text: no marker was issued for an unfiltered host, and a
    # read-only one never swaps back.  Only connection control gets here for a read-only host.
    return swap.swap_markers(
        REDACTOR,
        operation,
        arguments,
        label,
        swaps=redacted and not _hosts.is_read_only(label),
        command_line=command_line,
    )


def redact_arrival[T](value: T, host: str | None) -> T:  # noqa: DOC503 - raised outside the handler, so as not to chain
    """What Docker sent, redacted.  Every back-end read starts with this, before it reshapes anything.

    Reads the host's credentials again first if the value names a container or service not seen before, which one
    created during the call is.

    Args:
        value: the data: a string, dict or list, nested to any depth
        host: the host label it came from, or None for the default

    Returns:
        T: a copy with credentials replaced by markers on a redacted host, else the value itself

    Raises:
        RemoteFailureError: the host's credentials could not be read again
    """
    label = _hosts.resolve(host).label
    if not settings.host_redacted(label):
        return value
    try:
        if _harvest_for(label).harvest_if_unseen(_mentioned_ids(value)):
            logger.debug("redaction harvest: refreshed for host %r after an unseen ID", label)
    except ANTICIPATED as exc:
        failure = _harvest_failure(exc, label, "and what it answered is withheld")
    else:
        return REDACTOR.redact(value, label)
    raise failure


def redact_arriving_lines(lines: list[str], host: str | None) -> list[tuple[int, str]]:
    """Lines Docker sent, redacted as the one text they came from, as `redact_arrival` redacts a value.

    Args:
        lines: the lines, without their line ends
        host: the host label they came from, or None for the default

    Returns:
        list: each line left, with its position in `lines`; a credential written over several leaves one
    """
    label = _hosts.resolve(host).label
    if not settings.host_redacted(label):
        return list(enumerate(lines))
    return REDACTOR.redact_lines(lines, label)


def refuse_markers(operation: str, archive: IO[bytes], source: str, host: str | None) -> None:
    """Refuse an archive about to go into a container if it holds a marker, which is never swapped back in one.

    Args:
        operation: the operation about to send it
        archive: the archive, seekable, which is left at its start
        source: what to call it in an error
        host: the host label it is for, or None for the default
    """
    label = _hosts.resolve(host).label
    if settings.host_redacted(label):
        disk.search_archive(operation, archive, source, label)
        archive.seek(0)


def redact_answer[T](operation: str, answer: T, host: str | None) -> T:
    """An operation's answer on its way to the client, redacted once more.

    Args:
        operation: the operation it answers
        answer: the answer
        host: the host label it came from, or None for the default

    Returns:
        T: a copy with credentials replaced by markers on a redacted host, else the answer itself
    """
    label = _redacted_host(operation, host)
    if label is None:
        return answer
    if operation in CONNECTION_CONTROL:
        return REDACTOR.redact(answer, label)
    return redact_arrival(answer, label)


def redact_message(operation: str, message: str, host: str | None) -> str:
    """A failure's message, which can carry what Docker or Compose printed, redacted.

    Args:
        operation: the operation that failed
        message: what the client is to be told
        host: the host label it was sent to, or None for the default

    Returns:
        str: the message, or why it cannot be given
    """
    label = _redacted_host(operation, host)
    if label is None:
        return message
    try:
        return REDACTOR.redact(message, label)
    except DockerMcpError as refusal:
        return str(refusal)


def disable_core_dumps() -> None:
    """Stop a crash from writing the process's memory, and so the stored values, to disk.

    Called at startup while redaction is on.  POSIX only; elsewhere there is nothing to set, and macOS
    crash reports do not include memory by default.
    """
    try:
        import resource
    except ImportError:
        return
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
