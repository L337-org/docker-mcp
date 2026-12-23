"""The `container` tool: everything that can be asked about containers."""

import functools
import re
from typing import Annotated, Any, NotRequired, TypedDict

from pydantic import Field

from docker_mcp._actions import Match, Tool, action
from docker_mcp._failures import ANTICIPATED, explain
from docker_mcp._fields import Fields, refuse_unknown_summary_fields, select, summary_fields
from docker_mcp._list import Filters, Label, Project, count_by, engine_filters, labels_wanted, with_fields
from docker_mcp._logs import ErrorLine, Logs, errors_marked, shortened, shown
from docker_mcp._output import Result, Rows
from docker_mcp._together import on_host
from docker_mcp.backend import containers as backend
from docker_mcp.backend._log_lines import Stream
from docker_mcp.backend._utils import drop_none
from docker_mcp.objects import containers as model
from docker_mcp.objects.containers import Container, ContainerEvent, ContainerState, HealthCheck, Usage
from docker_mcp.server import register

_LOG_LINES = 200
_FAILED_SHOWN = 20
# What `diagnose` carries of each part: enough to see the cause, with the other actions there for more.
_DIAGNOSE_LINES = 30
_DIAGNOSE_CHECKS = 3
_DIAGNOSE_EVENTS = 20
_DIAGNOSE_CHARS = 500
_SUMMARY_FIELDS = summary_fields(Container)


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


class ContainerUsage(TypedDict):  # noqa: DOC601,DOC603
    """What one of several containers is using."""

    host: NotRequired[str]
    name: str
    id: str
    usage: NotRequired[Usage]
    raw: NotRequired[dict[str, Any]]


class Stats(Result):  # noqa: DOC601,DOC603
    """What a container is using."""

    running: Annotated[bool, Field(description="False when it is not running, and so uses nothing")]
    usage: NotRequired[Usage]
    raw: NotRequired[dict[str, Any]]


class StatsOfAll(Rows):  # noqa: DOC601,DOC603
    """What every running container is using."""

    containers: Annotated[list[ContainerUsage], Field(description="Most memory first")]


class Processes(Rows):  # noqa: DOC601,DOC603
    """The processes in a container."""

    processes: list[dict[str, str]]


class Changes(Rows):  # noqa: DOC601,DOC603
    """What a container has changed in its own file system."""

    changes: Annotated[list[str], Field(description="Each `added`, `changed` or `deleted`, then the path")]


class Diagnosis(Result):  # noqa: DOC601,DOC603
    """What explains a container's state."""

    container: Container
    no_mounts: NotRequired[Annotated[bool, Field(description="Present when nothing is mounted in it")]]
    health_checks: NotRequired[Annotated[list[HealthCheck], Field(description="The last few, oldest first")]]
    events: NotRequired[Annotated[list[ContainerEvent], Field(description="Oldest first")]]
    earlier_events: NotRequired[
        Annotated[bool, Field(description="There were others, not shown or no longer kept by Docker")]
    ]
    lines: NotRequired[Annotated[list[str | ErrorLine], Field(description="Its last log lines")]]
    earlier_lines: NotRequired[bool]
    usage: NotRequired[Usage]


# What several actions take, each once so that it means the same to all of them.
_Name = Annotated[str, Field(description="Name or ID")]


# --- list -------------------------------------------------------------------------------------------


@action(rows="containers")
def _list(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    name: Annotated[str | None, Field(description="Part of the name")] = None,
    label: Label = None,
    status: ContainerState | list[ContainerState] | None = None,
    project: Project = None,
    all: Annotated[bool, Field(description="Include stopped containers")] = False,  # noqa: A002 - docker's own word
    filters: Filters = None,
    created_after: Annotated[str | None, Field(description="A container, not a time")] = None,
    created_before: Annotated[str | None, Field(description="A container, not a time")] = None,
    count: Annotated[bool, Field(description="How many in each state, instead of rows")] = False,
    fields: Fields = None,
    full: bool = False,
) -> Containers:
    """
    running containers (`all` for every one), each with name, image, state, health, ports, networks and Compose
    project; says how many stopped ones it left out and which had failed.  `fields` or `full` for more costs a
    request per container, whatever the `limit`.
    """
    refuse_unknown_summary_fields(fields, _SUMMARY_FIELDS)
    chosen = engine_filters(
        filters,
        model.LIST_FILTERS,
        "containers",
        {
            # Docker reads it as a regular expression; `match` with `regex` is there for those.
            "name": re.escape(name) if name else None,
            "label": labels_wanted(label, project),
            "status": status,
            "since": created_after,
            "before": created_before,
        },
        one_only={"since": "created_after", "before": "created_before"},
    )
    rows = [model.row(entry) for entry in backend.container_list(chosen or None, host=host)]
    if count:
        return Containers(counts=count_by(rows, "state"))
    by_state = "status" in chosen or "exited" in chosen
    listed = rows if all or by_state else [row for row in rows if model.is_running(row)]
    hidden = [] if all or by_state else [row for row in rows if not model.is_running(row)]
    failed = [row["name"] for row in hidden if row.get("exit_code")]
    if len(failed) > _FAILED_SHOWN:
        failed[_FAILED_SHOWN:] = [f"and {len(failed) - _FAILED_SHOWN} more"]
    containers, gone = with_fields(
        listed,
        fields,
        full,
        in_row=model.ROW_FIELDS,
        read=lambda row: backend.container_inspect(row["id"], host=host),
        summary=model.summary,
        host=host,
    )
    return Containers(
        containers=containers,
        **drop_none(stopped_not_shown=len(hidden) or None, failed_not_shown=failed or None, unavailable=gone or None),
    )


# --- one container ----------------------------------------------------------------------------------


@action()
def _inspect(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, fields: Fields = None, full: bool = False
) -> OneContainer:
    """one container's settings and state: also restarts, command, mounts, limits, labels, environment."""
    refuse_unknown_summary_fields(fields, _SUMMARY_FIELDS)
    document = backend.container_inspect(container, host=host)
    return OneContainer(container=select(model.summary(document), document, fields, full))


@action(rows="lines", in_time_order=True)
def _logs(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    tail: Annotated[
        int | None, Field(ge=1, description=f"Lines from the end; {_LOG_LINES}, or all with `match`")
    ] = None,
    since: str | float | None = None,
    until: str | float | None = None,
    stream: Stream | None = None,
    timestamps: Annotated[bool, Field(description="Start each line with its time")] = False,
    match: Match = None,
) -> Logs:
    """its last lines, both streams, oldest first; each from stderr starts `stderr: `."""
    # A search is for lines wherever they are, so it reads the whole log unless told how much.
    if tail is None and match is None:
        tail = _LOG_LINES
    reading = backend.container_logs(container, tail, since, until, stream, host=host)
    return shown(reading, timestamps, mark_stderr=stream is None)


def _stats_of_all(host: str | None, full: bool) -> StatsOfAll:
    rows = [row for row in map(model.row, backend.container_list(None, host=host)) if model.is_running(row)]
    samples, failures = on_host(
        {at: functools.partial(backend.container_stats, row["id"], host=host) for at, row in enumerate(rows)},
        host,
        ANTICIPATED,
    )
    unavailable = {rows[at]["name"]: explain(exc) for at, exc in failures.items()}
    containers: list[ContainerUsage] = []
    for at, sample in samples.items():
        if sample is None:
            unavailable[rows[at]["name"]] = "not running when it was read"
            continue
        shown: ContainerUsage = {"name": rows[at]["name"], "id": rows[at]["id"]}
        if full:
            shown["raw"] = sample
        else:
            shown["usage"] = model.usage(sample)
        containers.append(shown)
    return StatsOfAll(containers=containers, **drop_none(unavailable=unavailable or None))


def _memory_used(row: dict[str, Any]) -> float:
    return (row.get("usage") or model.usage(row.get("raw") or {})).get("memory_used_bytes", 0)


@action(rows="containers", largest_first=_memory_used)
def _stats(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name | None = None, full: bool = False
) -> Stats | StatsOfAll:
    """
    CPU, memory, network and disk use now: of one container, or of every running one, most memory first.  Takes a
    second or two, and longer for many.
    """
    if container is None:
        return _stats_of_all(host, full)
    sample = backend.container_stats(container, host=host)
    if sample is None:
        return Stats(running=False)
    return Stats(running=True, raw=sample) if full else Stats(running=True, usage=model.usage(sample))


@action(rows="processes")
def _top(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    ps_args: Annotated[str | None, Field(description="Arguments for `ps`, such as `aux`")] = None,
) -> Processes:
    """its processes."""
    return Processes(processes=model.processes(backend.container_top(container, ps_args, host=host)))


@action(rows="changes")
def _diff(host: str | None, container: _Name) -> Changes:  # noqa: DOC101,DOC103,DOC201
    """files changed since it was created, outside volumes."""
    return Changes(changes=model.changes(backend.container_diff(container, host=host)))


@action()
def _diagnose(host: str | None, container: _Name) -> Diagnosis:  # noqa: DOC101,DOC103,DOC201
    """
    the inspect summary with recent health checks, events, last log lines (errors marked) and use, in one
    call; a part that cannot be read is named in `unavailable`.
    """
    document = backend.container_inspect(container, host=host)
    summary = model.summary(document)
    # By ID from here on, so every part is about the same container even if the name is reused meanwhile.
    full_id = document["Id"]
    parts, failures = on_host(
        {
            "lines": functools.partial(backend.container_logs, full_id, _DIAGNOSE_LINES, host=host),
            "events": functools.partial(
                backend.container_events, full_id, summary.get("created_at", "0"), model.TELLING_EVENTS, host=host
            ),
            "usage": functools.partial(backend.container_stats, full_id, host=host),
        },
        host,
        ANTICIPATED,
    )
    logs = parts.get("lines") or {"lines": [], "earlier": False}
    events = model.events(parts.get("events") or [])
    sample = parts.get("usage")
    whole = len(events) <= _DIAGNOSE_EVENTS and any(event["event"] == "create" for event in events)
    checks = [
        check | {"output": shortened(check.get("output", ""), _DIAGNOSE_CHARS)}
        for check in model.health_checks(document)[-_DIAGNOSE_CHECKS:]
    ]
    return Diagnosis(
        container=summary,
        **drop_none(
            # Said outright: agents took its absence from the summary to be something still to check.
            no_mounts=None if summary.get("mounts") else True,
            health_checks=checks or None,
            events=events[-_DIAGNOSE_EVENTS:] or None,
            earlier_events=True if "events" in parts and not whole else None,
            lines=errors_marked(logs["lines"], _DIAGNOSE_CHARS) or None,
            earlier_lines=logs["earlier"] or None,
            usage=model.usage(sample) if sample else None,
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
