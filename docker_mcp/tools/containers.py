"""The `container` tool: everything that can be asked about containers."""

import functools
import re
from collections.abc import Iterable, Sequence
from typing import Annotated, Any, Literal, NotRequired, TypedDict

import docker.errors
from pydantic import Field

from docker_mcp._actions import Action, ToolSpec, closest, names
from docker_mcp._failures import ANTICIPATED, explain
from docker_mcp._fields import refuse_unknown_summary_fields, select
from docker_mcp._output import RAW, Result, Rows
from docker_mcp._together import on_host
from docker_mcp.backend import containers as backend
from docker_mcp.backend.containers import Container, ContainerEvent, ContainerState, HealthCheck, Usage
from docker_mcp.exceptions import ToolInputError
from docker_mcp.server import tool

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


_CONTAINER = frozenset({"container"})

SPEC = ToolSpec(
    name="container",
    target="container",
    not_found='Use action "list" with `all` for the containers there are.',
    several_hosts=True,
    actions={
        "list": Action(
            Containers,
            takes=frozenset(
                "name label status project all filters created_after created_before count fields full".split()
            ),
            rows="containers",
            joins=True,
            instead="count",
        ),
        "inspect": Action(OneContainer, takes=frozenset({"fields", "full"}), needs=_CONTAINER),
        "logs": Action(
            Logs,
            takes=frozenset({"tail", "since", "until", "stream", "timestamps"}),
            needs=_CONTAINER,
            rows="lines",
            newest_last=True,
            context=True,
        ),
        "stats": Action(Stats, takes=frozenset({"full"}), needs=_CONTAINER),
        "top": Action(Processes, takes=frozenset({"ps_args"}), needs=_CONTAINER, rows="processes"),
        "diff": Action(Changes, needs=_CONTAINER, rows="changes"),
        "diagnose": Action(Diagnosis, needs=_CONTAINER),
    },
)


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
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if fields is None and not full:
        return [dict(row) for row in rows], {}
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


def _list(
    host: str | None,
    *,
    name: str | None,
    label: str | list[str] | None,
    status: Sequence[str] | None,
    project: str | None,
    all: bool,  # noqa: A002 - docker's own word
    filters: dict[str, Any] | None,
    created_after: str | None,
    created_before: str | None,
    count: bool,
    fields: list[str] | None,
    full: bool,
) -> dict[str, Any]:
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
        return {"counts": counts}
    by_state = "status" in chosen or "exited" in chosen
    shown = rows if all or by_state else [row for row in rows if backend.is_running(row)]
    hidden = [] if all or by_state else [row for row in rows if not backend.is_running(row)]
    failed = [row["name"] for row in hidden if row.get("exit_code")]
    if len(failed) > _FAILED_SHOWN:
        failed[_FAILED_SHOWN:] = [f"and {len(failed) - _FAILED_SHOWN} more"]
    containers, gone = _read_fields(shown, fields, full, host)
    return {
        "containers": containers,
        "stopped_not_shown": len(hidden) or None,
        "failed_not_shown": failed or None,
        "unavailable": gone,
    }


# --- one container ----------------------------------------------------------------------------------


def _inspect(host: str | None, container: str, fields: list[str] | None, full: bool) -> dict[str, Any]:
    if fields is not None:
        refuse_unknown_summary_fields(fields, _SUMMARY_FIELDS)
    reading = backend.container_inspect(container, host=host)
    return {"container": select(reading["summary"], reading["raw"], fields, full)}


def _logs(
    host: str | None,
    container: str,
    tail: int | None,
    since: str | float | None,
    until: str | float | None,
    stream: Literal["stdout", "stderr"] | None,
    timestamps: bool,
    searching: bool,
) -> dict[str, Any]:
    # A search is for lines wherever they are, so it reads the whole log unless told how much.
    if tail is None and not searching:
        tail = _LOG_LINES
    reading = backend.container_logs(container, tail, since, until, stream, host=host)
    times = [line["at"] for line in reading["lines"] if "at" in line]
    return {
        "lines": [
            f"{line['at']} {line['text']}" if timestamps and "at" in line else line["text"] for line in reading["lines"]
        ],
        "first_at": times[0] if times else None,
        "last_at": times[-1] if times else None,
        "earlier_lines": reading["earlier"] or None,
    }


def _stats(host: str | None, container: str, full: bool) -> dict[str, Any]:
    reading = backend.container_stats(container, host=host)
    if reading is None:
        return {"running": False}
    return {"running": True, **({RAW: reading["raw"]} if full else {"usage": reading["usage"]})}


def _top(host: str | None, container: str, ps_args: str | None) -> dict[str, Any]:
    return {"processes": backend.container_top(container, ps_args, host=host)}


def _diff(host: str | None, container: str) -> dict[str, Any]:
    return {"changes": [f"{change} {path}" for change, path in backend.container_diff(container, host=host)]}


def _shortened(text: str) -> str:
    more = len(text) - _DIAGNOSE_CHARS
    return text if more <= 0 else f"{text[:_DIAGNOSE_CHARS]}... ({more} more characters)"


def _marked(lines: Iterable[str]) -> list[str | dict[str, str]]:
    return [{"error": _shortened(line)} if _ERROR_LINE.search(line) else _shortened(line) for line in lines]


def _diagnose(host: str | None, container: str) -> dict[str, Any]:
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
    return {
        "container": summary,
        "health_checks": [
            check | {"output": _shortened(check["output"])} for check in reading["health_checks"][-_DIAGNOSE_CHECKS:]
        ]
        or None,
        "events": events[-_DIAGNOSE_EVENTS:] or None,
        "earlier_events": True if "events" in parts and not whole else None,
        "lines": _marked(line["text"] for line in logs["lines"]) or None,
        "earlier_lines": logs["earlier"] or None,
        "usage": usage["usage"] if usage else None,
        "unavailable": {part: explain(exc) for part, exc in failures.items()},
    }


@tool(spec=SPEC)
def container(  # noqa: DOC101,DOC103,DOC201,DOC203,DOC501,DOC503
    action: Literal["list", "inspect", "logs", "stats", "top", "diff", "diagnose"],
    container: Annotated[str | None, Field(description="Name or ID; every action but list needs it")] = None,
    name: Annotated[str | None, Field(description="Part of the name")] = None,
    label: Annotated[str | list[str] | None, Field(description="`key` or `key=value`")] = None,
    status: ContainerState | list[ContainerState] | None = None,
    project: Annotated[str | None, Field(description="Compose project")] = None,
    all: Annotated[bool, Field(description="Include stopped containers")] = False,
    filters: Annotated[
        dict[str, str | int | bool | list[str]] | None, Field(description="Docker's other filters for a list")
    ] = None,
    created_after: Annotated[str | None, Field(description="A container, not a time")] = None,
    created_before: Annotated[str | None, Field(description="A container, not a time")] = None,
    count: Annotated[bool, Field(description="How many in each state, instead of rows")] = False,
    fields: list[str] | None = None,
    full: bool = False,
    tail: Annotated[int | None, Field(ge=1, description="Lines from the end; 200, or all with `match`")] = None,
    since: str | float | None = None,
    until: str | float | None = None,
    stream: Literal["stdout", "stderr"] | None = None,
    timestamps: Annotated[bool, Field(description="Start each line with its time")] = False,
    ps_args: Annotated[str | None, Field(description="Arguments for `ps`, such as `aux`")] = None,
    searching: bool = False,
    host: str | None = None,
) -> dict[str, Any]:
    """
    Read about containers; changes nothing.  Start with `diagnose` for one that is failing, restarting or unhealthy.

    - list: running containers (`all` for every one), each with name, image, state, health, ports, networks and Compose
      project; says how many stopped ones it left out and which had failed.  `fields` or `full` for more costs a
      request per container.
    - inspect: one container's settings and state: also restarts, command, mounts, limits, labels, environment.
    - logs: its last lines, both streams, oldest first.
    - stats: CPU, memory, network and disk use now; takes a second or two.
    - top: its processes.
    - diff: files changed since it was created, outside volumes.
    - diagnose: the inspect summary with recent health checks, events, last log lines (errors marked) and use, in one
      call; a part that cannot be read is named in `unavailable`.
    """
    if action == "list":
        return _list(
            host,
            name=name,
            label=label,
            status=status,
            project=project,
            all=all,
            filters=filters,
            created_after=created_after,
            created_before=created_before,
            count=count,
            fields=fields,
            full=full,
        )
    # Checked before the call for a client; a caller within the server is held to it here.
    if container is None:
        raise ToolInputError(f'action "{action}" needs `container`.')
    if action == "inspect":
        return _inspect(host, container, fields, full)
    if action == "logs":
        return _logs(host, container, tail, since, until, stream, timestamps, searching)
    if action == "stats":
        return _stats(host, container, full)
    if action == "top":
        return _top(host, container, ps_args)
    if action == "diff":
        return _diff(host, container)
    return _diagnose(host, container)
