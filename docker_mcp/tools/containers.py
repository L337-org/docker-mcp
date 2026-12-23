"""The `container` tool: everything that can be asked about containers."""

import functools
import re
from collections.abc import Iterable
from typing import Annotated, Any, Literal, NotRequired, TypedDict

import docker.errors
from pydantic import Field

from docker_mcp._actions import Match, Tool, action, closest, names
from docker_mcp._failures import ANTICIPATED, explain
from docker_mcp._fields import refuse_unknown_summary_fields, select
from docker_mcp._output import RAW, Result, Rows
from docker_mcp._together import on_host
from docker_mcp.backend import containers as backend
from docker_mcp.backend._utils import drop_none
from docker_mcp.backend.containers import Container, ContainerEvent, ContainerState, HealthCheck, Usage
from docker_mcp.exceptions import ToolInputError
from docker_mcp.server import register

_LOG_LINES = 200
_FAILED_SHOWN = 20
# What `diagnose` carries of each part: enough to see the cause, with the other actions there for more.
_DIAGNOSE_LINES = 30
_DIAGNOSE_CHECKS = 3
_DIAGNOSE_EVENTS = 20
_DIAGNOSE_CHARS = 500
_ERROR_LINE = re.compile(
    r"(?i:\b(?:err|errors?|fatal|panic|exceptions?|critical|crit|emerg|traceback|fail|failed|failure)\b)"
    # A class name, such as ConnectionError.
    r"|[a-z](?:Error|Exception)\b"
)

_SUMMARY_FIELDS = tuple(key for key in Container.__annotations__ if key not in ("host", RAW))


class Containers(Rows):  # noqa: DOC601,DOC603
    """The containers listed, or how many there are in each state."""

    containers: NotRequired[list[Container]]
    counts: NotRequired[Annotated[dict[str, int], Field(description="How many in each state, for `count`")]]
    stopped_not_shown: NotRequired[Annotated[int, Field(description="Give `all` to list them")]]
    failed_not_shown: NotRequired[
        Annotated[list[str], Field(description="Those that exited with an error, newest first")]
    ]


class OneContainer(Result):  # noqa: DOC601,DOC603
    """One container."""

    container: Container


class Logs(Rows):  # noqa: DOC601,DOC603
    """A container's log lines, oldest first."""

    lines: list[str]
    first_at: NotRequired[Annotated[str, Field(description="When the first line read was written")]]
    last_at: NotRequired[Annotated[str, Field(description="When the last line read was written")]]
    earlier_lines: NotRequired[Annotated[bool, Field(description="There are lines before these: raise `tail`")]]


class Stats(Result):  # noqa: DOC601,DOC603
    """What a container is using."""

    running: Annotated[bool, Field(description="False when it is not running, and so uses nothing")]
    usage: NotRequired[Usage]
    raw: NotRequired[dict[str, Any]]


class Processes(Rows):  # noqa: DOC601,DOC603
    """The processes in a container."""

    processes: list[dict[str, str]]


class Changes(Rows):  # noqa: DOC601,DOC603
    """What a container has changed in its own file system."""

    changes: Annotated[list[str], Field(description="Each `added`, `changed` or `deleted`, then the path")]


class ErrorLine(TypedDict):  # noqa: DOC601,DOC603
    """A log line that looks like an error."""

    error: str


class Diagnosis(Result):  # noqa: DOC601,DOC603
    """What explains a container's state."""

    container: Container
    health_checks: NotRequired[Annotated[list[HealthCheck], Field(description="The last few, oldest first")]]
    events: NotRequired[Annotated[list[ContainerEvent], Field(description="Oldest first")]]
    earlier_events: NotRequired[
        Annotated[bool, Field(description="There were others, not shown or no longer kept by Docker")]
    ]
    lines: NotRequired[Annotated[list[str | ErrorLine], Field(description="Its last log lines")]]
    earlier_lines: NotRequired[bool]
    usage: NotRequired[Usage]


# What several actions take, each once so that it means the same to all of them.
_Name = Annotated[str, Field(description="Name or ID; every action but list needs it")]
_Fields = list[str] | None


# --- list -------------------------------------------------------------------------------------------


def _several(value: Any) -> list[Any]:
    if value is None:
        return []
    # The Engine reads only "true" and "false", and docker-py writes a bool in a list as Python does.
    given = value if isinstance(value, list) else [value]
    return [str(item).lower() if isinstance(item, bool) else item for item in given]


def _engine_filters(filters: dict[str, Any] | None, **named: Any) -> dict[str, list[Any]]:
    """The Engine's filters for a list, from `filters` and the parameters that name the common ones.

    Args:
        filters: the caller's own
        **named: the values of the named ones, by the Engine's name

    Returns:
        dict: every value asked for, by the Engine's name

    Raises:
        ToolInputError: the Engine has no such filter for containers
    """
    chosen: dict[str, list[Any]] = {}
    for key, value in (filters or {}).items():
        if key not in backend.LIST_FILTERS:
            near = closest(key, backend.LIST_FILTERS)
            hint = f"did you mean `{near}`? " if near else ""
            raise ToolInputError(
                f"`filters` has a key Docker does not accept for containers: {hint}It accepts "
                f"{names(sorted(backend.LIST_FILTERS))}."
            )
        chosen[key] = _several(value)
    for key, value in named.items():
        if value:
            chosen.setdefault(key, []).extend(value)
    for key, parameter in {"since": "created_after", "before": "created_before"}.items():
        # Docker acts on only one of several, without saying which.
        if len(set(map(str, chosen.get(key, [])))) > 1:
            raise ToolInputError(
                f"give one container to list from: `{parameter}` and `{key}` in `filters` are the same."
            )
    return chosen


def _read_fields(
    rows: list[Container], fields: list[str] | None, full: bool, host: str | None
) -> tuple[list[Container], dict[str, str]]:
    if fields is None and not full:
        return rows, {}
    if not full and set(fields or ()) <= set(backend.ROW_FIELDS):
        return [select(row, {}, fields, False) for row in rows], {}
    # A container removed since the list was read is reported rather than failing the rest.
    read, gone = on_host(
        {row["name"]: functools.partial(backend.container_inspect, row["id"], host=host) for row in rows},
        host,
        (docker.errors.NotFound,),
    )
    chosen = [select(reading["summary"], reading["raw"], fields, full) for reading in read.values()]
    return chosen, dict.fromkeys(gone, "removed while it was being read")


@action(rows="containers")
def _list(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    name: Annotated[str | None, Field(description="Part of the name")] = None,
    label: Annotated[str | list[str] | None, Field(description="`key` or `key=value`")] = None,
    status: ContainerState | list[ContainerState] | None = None,
    project: Annotated[str | None, Field(description="Compose project")] = None,
    all: Annotated[bool, Field(description="Include stopped containers")] = False,  # noqa: A002 - docker's own word
    filters: Annotated[
        dict[str, str | int | bool | list[str]] | None, Field(description="Docker's other filters for a list")
    ] = None,
    created_after: Annotated[str | None, Field(description="A container, not a time")] = None,
    created_before: Annotated[str | None, Field(description="A container, not a time")] = None,
    count: Annotated[bool, Field(description="How many in each state, instead of rows")] = False,
    fields: _Fields = None,
    full: bool = False,
) -> Containers:
    """
    running containers (`all` for every one), each with name, image, state, health, ports, networks and Compose
    project; says how many stopped ones it left out and which had failed.  `fields` or `full` for more costs a
    request per container, whatever the `limit`.
    """
    if fields is not None:
        refuse_unknown_summary_fields(fields, _SUMMARY_FIELDS)
    labels = _several(label) + ([f"com.docker.compose.project={project}"] if project else [])
    chosen = _engine_filters(
        filters,
        # Docker reads it as a regular expression; `match` with `regex` is there for those.
        name=[re.escape(name)] if name else [],
        label=labels,
        status=_several(status),
        since=_several(created_after),
        before=_several(created_before),
    )
    rows = backend.container_list(chosen or None, host=host)
    if count:
        counts: dict[str, int] = {}
        for row in rows:
            state = row.get("state", "unknown")
            counts[state] = counts.get(state, 0) + 1
        return Containers(counts=counts)
    by_state = "status" in chosen or "exited" in chosen
    shown = rows if all or by_state else [row for row in rows if backend.is_running(row)]
    hidden = [] if all or by_state else [row for row in rows if not backend.is_running(row)]
    failed = [row["name"] for row in hidden if row.get("exit_code")]
    if len(failed) > _FAILED_SHOWN:
        failed[_FAILED_SHOWN:] = [f"and {len(failed) - _FAILED_SHOWN} more"]
    containers, gone = _read_fields(shown, fields, full, host)
    return Containers(
        containers=containers,
        **drop_none(stopped_not_shown=len(hidden) or None, failed_not_shown=failed or None, unavailable=gone or None),
    )


# --- one container ----------------------------------------------------------------------------------


@action()
def _inspect(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, fields: _Fields = None, full: bool = False
) -> OneContainer:
    """one container's settings and state: also restarts, command, mounts, limits, labels, environment."""
    if fields is not None:
        refuse_unknown_summary_fields(fields, _SUMMARY_FIELDS)
    reading = backend.container_inspect(container, host=host)
    return OneContainer(container=select(reading["summary"], reading["raw"], fields, full))


@action(rows="lines", in_time_order=True)
def _logs(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    tail: Annotated[int | None, Field(ge=1, description="Lines from the end; 200, or all with `match`")] = None,
    since: str | float | None = None,
    until: str | float | None = None,
    stream: Literal["stdout", "stderr"] | None = None,
    timestamps: Annotated[bool, Field(description="Start each line with its time")] = False,
    match: Match = None,
) -> Logs:
    """its last lines, both streams, oldest first."""
    # A search is for lines wherever they are, so it reads the whole log unless told how much.
    if tail is None and match is None:
        tail = _LOG_LINES
    reading = backend.container_logs(container, tail, since, until, stream, host=host)
    times = [line["at"] for line in reading["lines"] if "at" in line]
    return Logs(
        lines=[
            f"{line['at']} {line['text']}" if timestamps and "at" in line else line["text"] for line in reading["lines"]
        ],
        **drop_none(
            first_at=times[0] if times else None,
            last_at=times[-1] if times else None,
            earlier_lines=reading["earlier"] or None,
        ),
    )


@action()
def _stats(host: str | None, container: _Name, full: bool = False) -> Stats:  # noqa: DOC101,DOC103,DOC201
    """CPU, memory, network and disk use now; takes a second or two."""
    reading = backend.container_stats(container, host=host)
    if reading is None:
        return Stats(running=False)
    return Stats(running=True, raw=reading["raw"]) if full else Stats(running=True, usage=reading["usage"])


@action(rows="processes")
def _top(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    ps_args: Annotated[str | None, Field(description="Arguments for `ps`, such as `aux`")] = None,
) -> Processes:
    """its processes."""
    return Processes(processes=backend.container_top(container, ps_args, host=host))


@action(rows="changes")
def _diff(host: str | None, container: _Name) -> Changes:  # noqa: DOC101,DOC103,DOC201
    """files changed since it was created, outside volumes."""
    return Changes(changes=[f"{change} {path}" for change, path in backend.container_diff(container, host=host)])


def _shortened(text: str) -> str:
    more = len(text) - _DIAGNOSE_CHARS
    return text if more <= 0 else f"{text[:_DIAGNOSE_CHARS]}... ({more} more characters)"


def _marked(lines: Iterable[str]) -> list[str | dict[str, str]]:
    return [{"error": _shortened(line)} if _ERROR_LINE.search(line) else _shortened(line) for line in lines]


@action()
def _diagnose(host: str | None, container: _Name) -> Diagnosis:  # noqa: DOC101,DOC103,DOC201
    """
    the inspect summary with recent health checks, events, last log lines (errors marked) and use, in one
    call; a part that cannot be read is named in `unavailable`.
    """
    reading = backend.container_inspect(container, host=host)
    summary = reading["summary"]
    # By ID from here on, so every part is about the same container even if the name is reused meanwhile.
    full_id = reading["raw"]["Id"]
    parts, failures = on_host(
        {
            "lines": functools.partial(backend.container_logs, full_id, _DIAGNOSE_LINES, host=host),
            "events": functools.partial(backend.container_events, full_id, summary.get("created_at", "0"), host=host),
            "usage": functools.partial(backend.container_stats, full_id, host=host),
        },
        host,
        ANTICIPATED,
    )
    logs = parts.get("lines") or {"lines": [], "earlier": False}
    events = parts.get("events") or []
    usage = parts.get("usage")
    whole = len(events) <= _DIAGNOSE_EVENTS and any(event["event"] == "create" for event in events)
    checks = [check | {"output": _shortened(check.get("output", ""))} for check in reading["health_checks"]]
    return Diagnosis(
        container=summary,
        **drop_none(
            health_checks=checks[-_DIAGNOSE_CHECKS:] or None,
            events=events[-_DIAGNOSE_EVENTS:] or None,
            earlier_events=True if "events" in parts and not whole else None,
            lines=_marked(line["text"] for line in logs["lines"]) or None,
            earlier_lines=logs["earlier"] or None,
            usage=usage["usage"] if usage else None,
            unavailable={part: explain(exc) for part, exc in failures.items()} or None,
        ),
    )


register(
    Tool(
        name="container",
        about="Read about containers; changes nothing.  Start with `diagnose` for one that is failing, restarting or "
        "unhealthy.",
        actions={
            "list": _list,
            "inspect": _inspect,
            "logs": _logs,
            "stats": _stats,
            "top": _top,
            "diff": _diff,
            "diagnose": _diagnose,
        },
        target="container",
        not_found='Use action "list" with `all` for the containers there are.',
    )
)
