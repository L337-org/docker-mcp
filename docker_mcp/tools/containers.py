"""The `container` tool, which reads everything there is about containers, and `container_write`, which changes them."""

import functools
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

from docker.errors import APIError, NotFound
from pydantic import Field

from docker_mcp import _hosts, _plans
from docker_mcp._actions import Match, Tool, action, names
from docker_mcp._failures import ANTICIPATED, explain, reason
from docker_mcp._fields import Fields, as_spelt, select, summary_fields
from docker_mcp._list import Filters, Label, Project, count_by, engine_filters, labels_wanted, with_fields
from docker_mcp._logs import ErrorLine, Logs, errors_marked, looks_like_an_error, shortened, shown
from docker_mcp._output import Result, Rows
from docker_mcp._together import NEVER_TOLERATED, on_host
from docker_mcp._words import age, moment, readable_size, short_id
from docker_mcp.backend import containers as backend
from docker_mcp.backend._log_lines import LogReading, Stream
from docker_mcp.backend._record import Done
from docker_mcp.backend._utils import drop_none
from docker_mcp.exceptions import (
    CapabilityError,
    CommandFailedError,
    RemoteFailureError,
    StateUnreadError,
    ToolInputError,
)
from docker_mcp.objects import container_diagnosis as told
from docker_mcp.objects import containers as model
from docker_mcp.objects.containers import Container, ContainerEvent, ContainerState, HealthCheck, Usage
from docker_mcp.server import register

_LOG_LINES = 200
_FAILED_SHOWN = 20
# What `diagnose` carries of each part: enough to see the cause, with the other actions there for more.
_DIAGNOSE_LINES = 30
# Docker times the two streams apart, so an error written last can come more than a hundred lines before the end.
_DIAGNOSE_SEARCHED = 500
_DIAGNOSE_CHECKS = 3
_DIAGNOSE_EVENTS = 20
_DIAGNOSE_CHARS = 500
_SPACE = "  "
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

    findings: Annotated[list[str], Field(description="What the rest shows, most important first")]
    container: Container
    no_mounts: NotRequired[Annotated[bool, Field(description="Present when nothing is mounted in it")]]
    health_checks: NotRequired[Annotated[list[HealthCheck], Field(description="The last few, oldest first")]]
    events: NotRequired[Annotated[list[ContainerEvent], Field(description="What happened to it, oldest first")]]
    earlier_events: NotRequired[
        Annotated[bool, Field(description="There were others, not shown or no longer kept by Docker")]
    ]
    lines: NotRequired[Annotated[list[str | ErrorLine], Field(description="Its last log lines, each with its time")]]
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
    state: ContainerState | list[ContainerState] | None = None,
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
    fields = as_spelt(fields, _SUMMARY_FIELDS, model.DOCUMENT_KEYS)
    chosen = engine_filters(
        filters,
        model.LIST_FILTERS,
        "containers",
        {
            # Docker reads it as a regular expression; `match` with `regex` is there for those.
            "name": re.escape(name) if name else None,
            "label": labels_wanted(label, project),
            "status": state,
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
    past, unread = _Past(None, None), None
    if listed and "status" in (fields or ()):
        # Of them all in one request, which is cheaper than one for each.
        past, unread = _past(None, "0", host)
    containers, gone = with_fields(
        listed,
        fields,
        full,
        in_row=model.ROW_FIELDS,
        read=lambda row: backend.container_inspect(row["id"], host=host),
        summary=lambda document: _with_status(document, past),
        host=host,
    )
    return Containers(
        containers=containers,
        **drop_none(
            stopped_not_shown=len(hidden) or None,
            failed_not_shown=failed or None,
            unavailable=gone | (unread or {}) or None,
        ),
    )


# --- how one is, and why -------------------------------------------------------------------------------


# What happened to some containers, or None for what could not be read.
@dataclass
class _Past:
    events: list[dict[str, Any]] | None
    done: list[Done] | None

    def of(self, document: dict[str, Any]) -> list[told.Happening] | None:
        if self.events is None:
            return None
        full_id = document["Id"]
        events = [event for event in self.events if (event.get("Actor") or {}).get("ID", full_id) == full_id]
        return told.history(document, events, [done for done in self.done or [] if done.container == full_id])


def _past(full_id: str | None, since: str, host: str | None) -> tuple[_Past, dict[str, str] | None]:
    # Of one container or of every one there is, and why not where that could not be read.
    try:
        past = backend.container_past(full_id, since, told.TELLING_EVENTS, host=host)
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        return _Past(None, None), {"events": explain(exc)}
    return _Past(past["events"], past["done"]), None


def _with_status(document: dict[str, Any], past: _Past) -> Container:
    shown = model.summary(document)
    shown["status"] = _SPACE.join(told.findings(told.Evidence(document, shown, past.of(document))))
    return shown


def _errors_in(reading: LogReading | None) -> list[tuple[datetime | None, str]]:
    lines = reading["lines"] if reading else []
    return [(line.get("at"), line["text"]) for line in lines if looks_like_an_error(line["text"])]


def _in_words(
    document: dict[str, Any], host: str | None, just: str = "", *, started: bool = False, restarted: bool = False
) -> tuple[Container, dict[str, str] | None]:
    """A container's summary with its `status`, which is what `diagnose` finds, in a line.

    Args:
        document: its inspect document
        host: the host label it is on, or None for the default
        just: what was just seen of it, said first
        started: it was just started, so its log is looked at too, for what came of that
        restarted: it was running before that, so how that run ended is said first

    Returns:
        tuple: the summary, and what could not be read for it, with why
    """
    shown, full_id = model.summary(document), document["Id"]
    reads: dict[str, Callable[[], Any]] = {}
    if restarted or told.needs_past(document):
        since = shown.get("created_at", "0")
        reads["events"] = functools.partial(backend.container_past, full_id, since, told.TELLING_EVENTS, host=host)
    # One that finished has nothing in its log to explain, and with `auto_remove` may have no log by now.
    if started and ((document.get("State") or {}).get("Status") == "running" or shown.get("exit_code")):
        reads["lines"] = functools.partial(backend.container_logs, full_id, _DIAGNOSE_SEARCHED, host=host)
    parts, failures = on_host(reads, host, ANTICIPATED) if reads else ({}, {})
    past, lines = parts.get("events"), parts.get("lines")
    happened = told.history(document, past["events"], past["done"]) if past else None if "events" in reads else []
    evidence = told.Evidence(
        document,
        shown,
        happened,
        errors=_errors_in(lines) if started else None,
        log_lines=len(lines["lines"]) if lines else None,
    )
    first = told.before_it_started_again(happened) if restarted else ""
    shown["status"] = _SPACE.join(told.findings(evidence, _SPACE.join(filter(None, [first, just]))))
    return shown, {part: explain(exc) for part, exc in failures.items()} or None


# --- one container ----------------------------------------------------------------------------------


@action()
def _inspect(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, fields: Fields = None, full: bool = False
) -> OneContainer:
    """one container's settings and state: also restarts, command, mounts, limits, labels, environment."""
    fields = as_spelt(fields, _SUMMARY_FIELDS, model.DOCUMENT_KEYS)
    document = backend.container_inspect(container, host=host)
    if full or (fields is not None and "status" not in fields):
        return OneContainer(container=select(model.summary(document), document, fields, full))
    summary, unread = _in_words(document, host)
    return OneContainer(container=select(summary, document, fields, full), **drop_none(unavailable=unread))


@action(rows="lines", in_time_order=True)
def _logs(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    tail: Annotated[
        Annotated[int, Field(ge=1)] | Literal["all"] | None,
        Field(description=f"Lines from the end; {_LOG_LINES}, or `all` with `match`"),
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
    reading = backend.container_logs(container, None if tail == "all" else tail, since, until, stream, host=host)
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
    says what is wrong, if anything, and what shows it: the inspect summary, health checks, what happened to
    it, last log lines (errors marked) and use.  A part that cannot be read is named in `unavailable`.
    """
    document = backend.container_inspect(container, host=host)
    summary = model.summary(document)
    # By ID from here on, so every part is about the same container even if the name is reused meanwhile.
    full_id = document["Id"]
    parts, failures = on_host(
        {
            "lines": functools.partial(backend.container_logs, full_id, _DIAGNOSE_SEARCHED, host=host),
            "events": functools.partial(
                backend.container_past, full_id, summary.get("created_at", "0"), told.TELLING_EVENTS, host=host
            ),
            "usage": functools.partial(backend.container_stats, full_id, host=host),
        },
        host,
        ANTICIPATED,
    )
    logs = parts.get("lines") or {"lines": [], "earlier": False}
    past = parts.get("events")
    happened = told.history(document, past["events"], past["done"]) if past else None
    events = told.events(happened or [])
    sample = parts.get("usage")
    usage = model.usage(sample) if sample else None
    whole = len(events) <= _DIAGNOSE_EVENTS and any(happening.kind == "create" for happening in happened or [])
    checks = [
        check | {"output": shortened(check.get("output", ""), _DIAGNOSE_CHARS)}
        for check in model.health_checks(document)[-_DIAGNOSE_CHECKS:]
    ]
    evidence = told.Evidence(
        document=document,
        shown=summary,
        happened=happened,
        errors=_errors_in(parts.get("lines")),
        log_lines=len(logs["lines"]) if "lines" in parts else None,
        usage=usage,
    )
    return Diagnosis(
        findings=told.findings(evidence),
        container=summary,
        **drop_none(
            # Said outright: agents took its absence from the summary to be something still to check.
            no_mounts=None if summary.get("mounts") else True,
            health_checks=checks or None,
            events=events[-_DIAGNOSE_EVENTS:] or None,
            earlier_events=True if "events" in parts and not whole else None,
            lines=errors_marked(logs["lines"][-_DIAGNOSE_LINES:], _DIAGNOSE_CHARS) or None,
            earlier_lines=logs["earlier"] or len(logs["lines"]) > _DIAGNOSE_LINES or None,
            usage=usage,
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


# --- container_write --------------------------------------------------------------------------------

# How long after a start to look again at a container that was running: one that fails at once has by then.
_SETTLE_SECONDS = 1.0
# The most an action waits for a command.  Some clients give up on a call after a minute, and then lose its answer.
_MOST_SECONDS = 50
_STILL_UP = "Started, and still up a second later."
# How much of a failed command's output its error carries, from the end.
_ERROR_LINES = 200
_ERROR_CHARS = 10_000
_PLAN_SHOWN = 100
_CPU_PERIOD = 100_000
_UNMARKED = "label!"
_PORT = re.compile(
    r"(?:(?:(?P<address>\[[\da-fA-F:.]+\]|[\d.]+):)?(?P<public>\d*):)?(?P<private>\d+)(?:/(?P<protocol>tcp|udp|sctp))?"
)

_AutoRemove = Annotated[bool, Field(description="Remove it once it stops")]
_NewName = Annotated[str, Field(description="Its name, or its new one")]
_Command = Annotated[
    str | list[str],
    Field(description='No shell runs it, so for `|`, `&&` or `$VAR` give `["sh", "-c", "..."]`'),
]
_Environment = Annotated[dict[str, str] | list[str] | None, Field(description="A list has `NAME=value` items")]
_RestartPolicy = Annotated[
    str | None,
    Field(pattern=r"^(no|always|unless-stopped|on-failure(:\d+)?)$", description="Such as `on-failure:3`, or `no`"),
]
_Memory = Annotated[str | int | None, Field(description="Such as `512m`")]
_Cpus = Annotated[float | None, Field(gt=0)]
_More = Annotated[
    dict[str, Any] | None, Field(description="Any other argument of docker-py's method, such as `cap_add`")
]
_Timeout = Annotated[
    float, Field(gt=0, le=_MOST_SECONDS, description="How long to wait for the command, which is left running after it")
]
_Grace = Annotated[int | None, Field(ge=0, description="Before it is killed; the container's own setting, or 10")]
_Ports = Annotated[list[str] | None, Field(description="`8080:80`, `127.0.0.1:8080:80/udp`, or `80` for any free port")]
_Volumes = Annotated[list[str] | None, Field(description="`source:destination`, with `:ro` for read-only")]


class Changed(Result):  # noqa: DOC601,DOC603
    """A container after something was done to it."""

    name: str
    id: str
    state: str
    state_before: NotRequired[str]
    exit_code: NotRequired[int]
    restart_count: NotRequired[Annotated[int, Field(description="Since it was started")]]
    status: Annotated[str, Field(description="How that left it, and why, in words")]
    renamed_from: NotRequired[str]
    health: NotRequired[str]
    error: NotRequired[Annotated[str, Field(description="Docker's own error")]]
    oom_killed: NotRequired[Annotated[bool, Field(description="Present when it ran out of memory")]]
    restart_policy: NotRequired[str]
    ports: NotRequired[list[str]]
    limits: NotRequired[model.Limits]
    image: NotRequired[Annotated[str, Field(description="The image made")]]
    image_id: NotRequired[str]


class Ran(Rows):  # noqa: DOC601,DOC603
    """What a command wrote, when it succeeded or was still running at the time limit."""

    name: str
    id: str
    state: Annotated[str, Field(description="The container's")]
    exit_code: NotRequired[Annotated[int, Field(description="The command's")]]
    removed: NotRequired[Annotated[bool, Field(description="Present when it was removed afterwards")]]
    lines: NotRequired[list[str]]
    still_running: NotRequired[Annotated[str, Field(description="Present when it had not finished, with what to do")]]
    cut: NotRequired[Annotated[str, Field(description="Present when some output was dropped")]]


class Prunable(TypedDict):  # noqa: DOC601,DOC603
    """A stopped container on a plan."""

    name: str
    id: str
    state: str
    exit_code: NotRequired[int]
    state_age: NotRequired[str]
    size: str
    image: NotRequired[str]
    project: NotRequired[str]
    network_used_by: NotRequired[Annotated[list[str], Field(description="Containers that need it for their network")]]


class PrunePlan(Result):  # noqa: DOC601,DOC603
    """What a prune would remove.  Nothing has been removed."""

    plan: NotRequired[str]
    note: str
    containers: Annotated[list[Prunable], Field(description="Largest first")]
    not_shown: NotRequired[Annotated[int, Field(description="How many more are on the plan")]]
    frees: str


class Pruned(Result):  # noqa: DOC601,DOC603
    """What a prune removed."""

    removed: list[str]
    freed: str
    left_alone: NotRequired[Annotated[dict[str, str], Field(description="Those not removed, and why")]]
    already_gone: NotRequired[list[str]]


def _bindings(ports: list[str]) -> dict[str, list[tuple[str, int | None]]]:
    """Published ports as docker-py takes them.

    Args:
        ports: each as `docker run -p` takes it

    Returns:
        dict: the addresses and ports of the host, by port in the container

    Raises:
        ToolInputError: one is not in that form
    """
    found: dict[str, list[tuple[str, int | None]]] = {}
    for position, port in enumerate(ports):
        given = _PORT.fullmatch(port)
        if given is None:
            raise ToolInputError(
                f"`ports.{position}` must be one port as `docker run -p` takes it: `[[address:]port:]container port"
                "[/protocol]`, such as `8080:80`. Nothing was run."
            )
        public = int(given["public"]) if given["public"] else None
        inside = f"{given['private']}/{given['protocol'] or 'tcp'}"
        found.setdefault(inside, []).append(((given["address"] or "").strip("[]"), public))
    return found


def _limits_as_docker_py(mem_limit: str | int | None, cpus: float | None, restart_policy: str | None) -> dict[str, Any]:
    policy, _, retries = (restart_policy or "").partition(":")
    return drop_none(
        mem_limit=mem_limit,
        # Not `nano_cpus`, which docker-py cannot change on a container that has it.
        cpu_period=_CPU_PERIOD if cpus else None,
        cpu_quota=int(cpus * _CPU_PERIOD) if cpus else None,
        restart_policy=drop_none(Name=policy, MaximumRetryCount=int(retries) if retries else None) if policy else None,
    )


def _with_more(own: dict[str, Any], more: dict[str, Any] | None) -> dict[str, Any]:
    if twice := sorted(own.keys() & (more or {}).keys()):
        raise ToolInputError(f"{names(twice)} given twice: as an argument and in `extra_kwargs`. Nothing was run.")
    return own | (more or {})


def _shown(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    *,
    of: dict[str, Any] | None = None,
    host: str | None = None,
    started: bool = False,
    restarted: bool = False,
    just: str = "",
    **more: Any,
) -> Changed:
    """What an action did to a container, and how that left it.

    Args:
        before: its document from before, or None when the action made it or does not alter its state
        after: its document from after, or None when it is gone
        of: a document of it, needed only where both of those may be None
        host: the host label it is on, or None for the default
        started: the action started it, so what came of that is worth saying
        restarted: the action also ended the run before
        just: what is to be said of it first, where it is up
        **more: anything else the action's result has

    Returns:
        Changed: the result
    """
    found, unread = model.summary(after or before or of or {}), None
    if after:
        # One that has been restarted already was not looked at again, and its `status` says what it did instead.
        up = (after.get("State") or {}).get("Status") == "running" and not (started and _restarts(before, after))
        ended = started and not model.running_now(after)
        first = "Started, but did not stay up." if ended else just if up else ""
        found, unread = _in_words(after, host, first, started=started, restarted=restarted)
    telling: dict[str, Any] = {"state_before": model.summary(before).get("state") if before else None}
    if after:
        telling |= {"exit_code": found.get("exit_code")}
        telling |= {key: found.get(key) or None for key in ("health", "error", "oom_killed", "ports")}
    if started and after:
        telling |= {"restart_policy": found.get("restart_policy"), "restart_count": _restarts(before, after) or None}
    return Changed(
        name=found["name"],
        id=found["id"],
        state=found.get("state", "unknown") if after else "removed",
        status=found.get("status") or ("Started, then stopped and was removed." if started else "Removed."),
        **drop_none(**telling, unavailable=unread),
        **more,
    )


def _restarts(before: dict[str, Any] | None, after: dict[str, Any]) -> int:
    """How many times Docker has restarted a container since it was started.

    Args:
        before: its document from before the start, or None for a new container
        after: its document from after

    Returns:
        int: the number
    """
    # Starting a stopped container puts Docker's own count back to 0.  Starting one that runs does nothing.
    already = (before.get("RestartCount") or 0) if before and model.running_now(before) else 0
    return max((after.get("RestartCount") or 0) - already, 0)


def _read_or_none(full_id: str, host: str | None) -> dict[str, Any] | None:
    try:
        return backend.container_inspect(full_id, host=host)
    except NotFound:
        return None


def _read_after(full_id: str, name: str, host: str | None) -> dict[str, Any] | None:
    try:
        return _read_or_none(full_id, host)
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        raise StateUnreadError(
            f"it was done, but the state of {name!r} afterwards could not be read: {reason(exc)}"
        ) from exc


def _settled(before: dict[str, Any] | None, after: dict[str, Any] | None, host: str | None) -> dict[str, Any] | None:
    """A container's document once it has had a moment to fail.

    One that has already ended, or been restarted, has shown what it does; one still running is looked at once more.

    Args:
        before: its document from before it was started or signalled, or None for a new container
        after: the document from just after, or None when it is gone
        host: the host label it is on, or None for the default

    Returns:
        dict or None: the document, or None when it is gone
    """
    if after is None or not model.running_now(after):
        return after
    if after["State"]["Status"] == "restarting" or _restarts(before, after):
        return after
    time.sleep(_SETTLE_SECONDS)
    return _read_after(after["Id"], model.summary(after)["name"], host)


# --- making one --------------------------------------------------------------------------------------


def _made(created_by: str, given: dict[str, Any]) -> dict[str, Any]:
    """Make a container.

    Args:
        created_by: the operation making it, for its provenance label
        given: the action's arguments, by name

    Returns:
        dict: Docker's document for it
    """
    host, image, command, more = (given.pop(key) for key in ("host", "image", "command", "extra_kwargs"))
    limits = _limits_as_docker_py(given.pop("mem_limit"), given.pop("cpus"), given.pop("restart_policy"))
    given["ports"] = _bindings(given["ports"]) if given["ports"] else None
    # What is empty or off is left out, so that `extra_kwargs` may still set it.
    options = {key: value for key, value in given.items() if value} | limits
    return backend.container_create(image, command, _with_more(options, more), created_by=created_by, host=host)


@action()
def _create(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    image: str,
    command: _Command | None = None,
    name: _NewName | None = None,
    environment: _Environment = None,
    ports: _Ports = None,
    volumes: _Volumes = None,
    network: str | None = None,
    restart_policy: _RestartPolicy = None,
    mem_limit: _Memory = None,
    cpus: _Cpus = None,
    user: str | None = None,
    working_dir: str | None = None,
    entrypoint: str | list[str] | None = None,
    labels: dict[str, str] | None = None,
    privileged: bool = False,
    tty: bool = False,
    auto_remove: _AutoRemove = False,
    extra_kwargs: _More = None,
) -> Changed:
    """makes a container as `run` does, without starting it."""
    # First, while the arguments are the only names there are.
    given = dict(locals())
    return _shown(None, _made("container_create", given), host=host)


def _start_new(document: dict[str, Any], host: str | None, *, remove: bool = False) -> dict[str, Any] | None:
    """Start a container just made, and say what became of it if it cannot be.

    Args:
        document: its document
        host: the host label it is on, or None for the default
        remove: remove it if it cannot start, as Docker itself does one with `auto_remove`

    Returns:
        dict or None: its document from after, or None when it is gone

    Raises:
        ToolInputError: it could not start, for a reason in how it was made
        RemoteFailureError: it could not start, for any other reason
        StateUnreadError: it started, but its state could not be read
    """
    try:
        return backend.container_start(document["Id"], host=host)["after"]
    except StateUnreadError:
        # It did start.
        raise
    except ANTICIPATED as exc:
        failure = exc
    name = model.summary(document)["name"]
    try:
        if remove:
            backend.container_remove(document["Id"], anonymous_volumes=True, host=host)
        gone = _read_or_none(document["Id"], host) is None
        left = "It was removed again." if gone else f"It is still there, as {name!r}: remove it before using the name."
    except ANTICIPATED as exc:
        left = f"It may still be there, as {name!r}: {reason(exc)}"
    message = f"the container was made but could not start: {reason(failure)} {left}"
    if isinstance(failure, APIError) and failure.is_client_error():
        raise ToolInputError(message) from failure
    raise RemoteFailureError(message) from failure


def _failed_output(reading: LogReading | None, unread: str | None) -> str:
    if reading is None:
        return f"Its output could not be read: {unread}"
    lines = shown(reading, False)["lines"]
    if not lines:
        return "It wrote nothing."
    kept, room = [], _ERROR_CHARS
    for line in reversed(lines[-_ERROR_LINES:]):
        if len(line) > room:
            break
        kept.insert(0, line)
        room -= len(line) + 1
    # One line longer than all the room there is.
    kept = kept or [shortened(lines[-1], _ERROR_CHARS)]
    which = "Its output" if len(kept) == len(lines) else f"The last {len(kept)} of its {len(lines)} lines of output"
    return "\n".join([f"{which}:", *kept])


# DOC503: the bare `raise` is a redaction that failed, which pydoclint cannot name.
def _to_its_end(  # noqa: DOC503
    document: dict[str, Any], seconds: float, remove: bool, host: str | None
) -> Ran:
    """Wait for a container just started, and give what it wrote.

    Args:
        document: its document
        seconds: how long to wait
        remove: remove it once it has stopped and its output has been read
        host: the host label it is on, or None for the default

    Returns:
        Ran: its output, whole or so far

    Raises:
        CommandFailedError: it stopped with an exit code other than 0
        RemoteFailureError: waiting for it failed
    """
    full_id, name = document["Id"], model.summary(document)["name"]
    try:
        stopped = backend.container_wait(full_id, seconds, host=host)
        after = backend.container_inspect(full_id, host=host)
    except ANTICIPATED as exc:
        why = reason(exc)
        raise RemoteFailureError(
            f"{name!r} was started, but waiting for it failed: {why} It may still be there."
        ) from exc
    reading, unread, removed = None, None, False
    try:
        reading = backend.container_logs(full_id, host=host)
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        unread = reason(exc)
    troubles = drop_none(lines=unread)
    # Kept when its output could not be read, as removing it would lose the only copy.
    if remove and stopped and reading is not None:
        try:
            backend.container_remove(full_id, anonymous_volumes=True, host=host)
            removed = True
        except ANTICIPATED as exc:
            troubles["auto_remove"] = f"it is still there: {reason(exc)}"
    code = (after.get("State") or {}).get("ExitCode")
    if stopped and code:
        error = f" Docker says: {after['State']['Error']}." if after["State"].get("Error") else ""
        memory = " It ran out of memory." if after["State"].get("OOMKilled") else ""
        kept = "it was removed" if removed else f"it is still there, as {name!r}"
        raise CommandFailedError(f"exit code {code}; {kept}.{memory}{error} {_failed_output(reading, unread)}")
    waiting = None
    if not stopped:
        waiting = f"after {seconds:g} seconds: `container` logs has the rest, and `remove` with `force` ends it"
        if remove:
            waiting += ". It is not removed by itself now, so remove it once it has ended"
    return Ran(
        name=name,
        id=short_id(full_id),
        state=model.summary(after).get("state", "unknown"),
        **({} if reading is None else {"lines": shown(reading, False)["lines"]}),
        **drop_none(
            exit_code=code if stopped else None,
            removed=removed or None,
            still_running=waiting,
            unavailable=troubles or None,
        ),
    )


@action(rows="lines", in_time_order=True)
def _run(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    image: str,
    command: _Command | None = None,
    name: _NewName | None = None,
    environment: _Environment = None,
    ports: _Ports = None,
    volumes: _Volumes = None,
    network: str | None = None,
    restart_policy: _RestartPolicy = None,
    mem_limit: _Memory = None,
    cpus: _Cpus = None,
    user: str | None = None,
    working_dir: str | None = None,
    entrypoint: str | list[str] | None = None,
    labels: dict[str, str] | None = None,
    privileged: bool = False,
    tty: bool = False,
    auto_remove: _AutoRemove = False,
    extra_kwargs: _More = None,
    wait: Annotated[bool, Field(description="Give its output once it ends, not its state once it starts")] = False,
    timeout_seconds: _Timeout = _MOST_SECONDS,
) -> Changed | Ran:
    """
    starts a new container from an image, pulled if missing.  For a one-shot command give `wait`, and usually
    `auto_remove`: it returns the output, or an error with it when the exit code is not 0.
    """
    # First, while the arguments are the only names there are.
    given = dict(locals())
    del given["wait"], given["timeout_seconds"]
    if not wait:
        if timeout_seconds != _MOST_SECONDS:
            raise ToolInputError("`timeout_seconds` is how long to `wait`, so give both. Nothing was run.")
        document = _made("container_run", given)
        after = _settled(None, _start_new(document, host), host)
        return _shown(None, after, of=document, host=host, started=True, just=_STILL_UP)
    more = dict(extra_kwargs or {})
    remove = bool(more.pop("auto_remove", False)) or auto_remove
    if remove:
        if restart_policy not in (None, "no") or more.get("restart_policy"):
            raise ToolInputError("`auto_remove` does not go with a `restart_policy`: give one. Nothing was run.")
        # Docker would remove it, output and all, the moment it stopped, so it is removed here once that is read.
        given |= {"auto_remove": False, "extra_kwargs": more}
    document = _made("container_run", given)
    _start_new(document, host, remove=remove)
    return _to_its_end(document, timeout_seconds, remove, host)


# --- its state ---------------------------------------------------------------------------------------


@action()
def _start(host: str | None, container: _Name) -> Changed:  # noqa: DOC101,DOC103,DOC201
    """starts it."""
    change = backend.container_start(container, host=host)
    before = change["before"]
    just = "Already running, so not started." if model.running_now(before) else _STILL_UP
    return _shown(before, _settled(before, change["after"], host), host=host, started=True, just=just)


@action()
def _stop(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, stop_timeout_seconds: _Grace = None
) -> Changed:
    """asks it to stop, and kills it if it has not in time."""
    change = backend.container_stop(container, stop_timeout_seconds, host=host)
    return _shown(change["before"], change["after"], host=host)


@action()
def _restart(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, stop_timeout_seconds: _Grace = None
) -> Changed:
    """stops it and starts it again."""
    change = backend.container_restart(container, stop_timeout_seconds, host=host)
    # It was stopped in between, so Docker's count of restarts began again, whatever it was before.
    before, after = change["before"], _settled(None, change["after"], host)
    return _shown(before, after, host=host, started=True, restarted=model.running_now(before), just=_STILL_UP)


@action()
def _kill(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    signal: Annotated[str | None, Field(description="Such as `HUP`; `KILL` if left out")] = None,
) -> Changed:
    """sends it a signal; `stop` lets it finish what it is doing."""
    change = backend.container_kill(container, signal, host=host)
    after = _settled(change["before"], change["after"], host) if signal else change["after"]
    return _shown(change["before"], after, host=host, just="Still running a second after the signal.")


@action()
def _pause(host: str | None, container: _Name) -> Changed:  # noqa: DOC101,DOC103,DOC201
    """freezes its processes, which keep their memory."""
    change = backend.container_pause(container, host=host)
    return _shown(change["before"], change["after"], host=host)


@action()
def _unpause(host: str | None, container: _Name) -> Changed:  # noqa: DOC101,DOC103,DOC201
    """lets them go on."""
    change = backend.container_unpause(container, host=host)
    return _shown(change["before"], change["after"], host=host, just="Running again.")


# --- a command in one --------------------------------------------------------------------------------


@action(rows="lines", in_time_order=True)
def _exec(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    container: _Name,
    command: _Command,
    environment: _Environment = None,
    user: str | None = None,
    working_dir: str | None = None,
    privileged: bool = False,
    tty: bool = False,
    timeout_seconds: _Timeout = _MOST_SECONDS,
) -> Ran:
    """
    runs a command in a running container and returns its output, or an error with it when the exit code is not 0.
    Each line from stderr starts `stderr: `.
    """
    ran = backend.container_exec(
        container, command, user, environment, working_dir, privileged, tty, timeout_seconds, host=host
    )
    code, unread = ran["exit_code"], None
    try:
        state = model.state_in_words(_read_or_none(ran["id"], host))
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        # The command has run, so its output is not lost for this.
        state, unread = "unknown", {"state": reason(exc)}
    if code:
        raise CommandFailedError(f"exit code {code}; the container is {state}. {_failed_output(ran, None)}")
    waiting = None
    if code is None:
        waiting = f"after {timeout_seconds:g} seconds" if not ran["cut"] else "when its output was cut"
        waiting += ": Docker cannot stop it, and `container` top shows it"
    return Ran(
        name=ran["name"],
        id=short_id(ran["id"]),
        state=state,
        lines=shown(ran, False)["lines"],
        **drop_none(
            exit_code=code,
            still_running=waiting,
            cut="anything after the first 32 MiB" if ran["cut"] else None,
            unavailable=unread,
        ),
    )


# --- what it is --------------------------------------------------------------------------------------


@action()
def _update(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    container: _Name,
    mem_limit: _Memory = None,
    cpus: _Cpus = None,
    restart_policy: _RestartPolicy = None,
    extra_kwargs: _More = None,
) -> Changed:
    """changes its limits or restart policy; for anything else, remove it and run another."""
    updates = _with_more(_limits_as_docker_py(mem_limit, cpus, restart_policy), extra_kwargs)
    if not updates:
        raise ToolInputError("give what to change: `mem_limit`, `cpus`, `restart_policy` or `extra_kwargs`.")
    try:
        change = backend.container_update(container, updates, host=host)
    except APIError as exc:
        # docker-py's update has no `nano_cpus`, and Docker will not have both.
        if cpus and "NanoCPUs" in str(exc):
            raise CapabilityError(
                "its CPU limit was set as `docker run --cpus` and Compose set it, which docker-py cannot change. "
                f"`docker update --cpus {cpus:g}` can, in a shell. Nothing was changed."
            ) from exc
        raise
    found = model.summary(change["after"] or change["before"])
    now = drop_none(limits=found.get("limits"), restart_policy=found.get("restart_policy", "no"))
    return _shown(None, change["after"], of=change["before"], host=host, **now)


@action()
def _rename(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, name: _NewName
) -> Changed:
    """gives it another name."""
    change = backend.container_rename(container, name, host=host)
    was = change["before"]
    return _shown(None, change["after"], of=was, host=host, renamed_from=model.summary(was)["name"])


@action()
def _commit(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    container: _Name,
    repository: Annotated[str | None, Field(description="The new image's name")] = None,
    tag: str | None = None,
    message: str | None = None,
    author: str | None = None,
    changes: Annotated[list[str] | None, Field(description="Dockerfile instructions, such as `ENV A=b`")] = None,
    pause: Annotated[bool, Field(description="Pause it meanwhile")] = True,
) -> Changed:
    """makes an image of it as it is now, without its volumes."""
    image = backend.container_commit(container, repository, tag, message, author, changes, pause, host=host)
    made, image_id = ", ".join(image.get("RepoTags") or []) or "untagged", short_id(image["Id"])
    try:
        document = backend.container_inspect(container, host=host)
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        raise StateUnreadError(
            f"it made the image {made} ({image_id}), but the container's state could not be read: {reason(exc)}"
        ) from exc
    return _shown(None, document, host=host, image=made, image_id=image_id)


# --- removing ----------------------------------------------------------------------------------------


@action()
def _remove(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    force: Annotated[bool, Field(description="Even if it is running")] = False,
    anonymous_volumes: Annotated[bool, Field(description="And the volumes nobody named")] = False,
) -> Changed:
    """removes one container, and what it wrote outside volumes."""
    return _shown(backend.container_remove(container, anonymous_volumes, force, host=host), None)


def _planned(entries: list[dict[str, Any]], everyone: list[dict[str, Any]]) -> list[Prunable]:
    """Containers as a plan lists them.

    Args:
        entries: Docker's list entry for each
        everyone: its entry for every container there is, to find those that use another's network

    Returns:
        list: the containers, in the order given
    """
    users: dict[str, list[str]] = {}
    for entry in everyone:
        mode = (entry.get("HostConfig") or {}).get("NetworkMode") or ""
        if mode.startswith("container:"):
            users.setdefault(mode.removeprefix("container:"), []).append(model.row(entry)["name"])
    listed: list[Prunable] = []
    for entry in entries:
        row = model.row(entry)
        since = row.get("state_age") or age(datetime.fromtimestamp(entry["Created"], UTC))
        shown: dict[str, Any] = {
            "name": row["name"],
            "id": row["id"],
            "state": row.get("state") or "unknown",
            "size": readable_size(entry.get("SizeRw") or 0),
        }
        shown |= drop_none(
            exit_code=row.get("exit_code"),
            state_age=since,
            image=row.get("image"),
            project=row.get("project"),
            network_used_by=users.get(entry["Id"]),
        )
        listed.append(cast(Prunable, shown))
    return listed


def _prune_one(since: datetime | None, host: str | None) -> Callable[[_plans.Listed], str | None]:
    """What removes one container of a plan.

    Args:
        since: when the plan was made, by the host's clock, or None if it did not say
        host: the host label they are on, or None for the default

    Returns:
        Callable: removes one and gives None, or says why it was left alone
    """

    def why_not(document: dict[str, Any] | None) -> str | None:
        if document is None:
            return _plans.GONE
        state, started = model.state_in_words(document), model.started_at(document)
        if model.running_now(document) or (since and started and started > since):
            return f"started since it was listed; now {state}"
        return None

    def remove(item: _plans.Listed) -> str | None:
        if kept := why_not(_read_or_none(item.id, host)):
            return kept
        try:
            # Never forced, so Docker itself refuses one started since it was looked at.
            backend.container_remove(item.id, host=host)
        except APIError:
            if kept := why_not(_read_or_none(item.id, host)):
                return kept
            raise
        return None

    return remove


def _pruned(listed: tuple[_plans.Listed, ...], since: datetime | None, host: str | None) -> Pruned:
    done = _plans.carry_out(listed, _prune_one(since, host), ANTICIPATED, reason)
    freed = readable_size(sum(item.size for item in done.removed))
    removed = [item.name for item in done.removed]
    if done.failed:
        left = "; ".join(f"{name}: {why}" for name, why in (done.failed | done.left).items())
        raise RemoteFailureError(
            f"{len(removed)} of {len(listed)} were removed, freeing {freed}: {', '.join(removed) or 'none'}. "
            f"Not removed: {left}"
        )
    return Pruned(
        removed=removed, freed=freed, **drop_none(left_alone=done.left or None, already_gone=done.gone or None)
    )


@action()
def _prune(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    label: Label = None,
    project: Project = None,
    until: Annotated[str | float | None, Field(description="Only those created before this")] = None,
    filters: Filters = None,
    dry_run: Annotated[bool, Field(description="Only list them")] = False,
    plan: Annotated[str | None, Field(description="From a `dry_run`")] = None,
) -> PrunePlan | Pruned:
    """
    removes every stopped container that matches, and says which.  With `dry_run` it removes nothing, and gives the
    list and the ID of a `plan`, which removes those and no others, except any started since.
    """
    if plan and dry_run:
        raise ToolInputError("give `plan` or `dry_run`, not both. Nothing was removed.")
    where = _hosts.resolve(host).label
    if plan and (kept := _plans.find(plan, "container", where)):
        return _pruned(kept.listed, kept.made_at, host)
    chosen = engine_filters(
        filters, model.LIST_FILTERS | {_UNMARKED}, "containers", {"label": labels_wanted(label, project)}
    )
    found = backend.container_prunable(chosen or None, until, host=host)
    entries = sorted(found["containers"], key=lambda entry: entry.get("SizeRw") or 0, reverse=True)
    listed = tuple(_plans.Listed(entry["Id"], model.row(entry)["name"], entry.get("SizeRw") or 0) for entry in entries)
    read_at = moment(found["read_at"])
    # Given a plan that is not kept any more, what matches now may not be what was on it, so that is only listed.
    if not (dry_run or plan):
        return _pruned(listed, read_at, host)
    unknown = f"Plan {plan!r} is not kept here any more. " if plan else ""
    frees = readable_size(sum(item.size for item in listed))
    if not listed:
        return PrunePlan(note=f"{unknown}Nothing matches, so there is nothing to remove.", containers=[], frees=frees)
    made = _plans.keep("container", where, read_at or datetime.now(UTC), listed)
    note = f'Nothing has been removed. To remove what is listed, call prune with `plan` "{made.id}".'
    if unknown:
        note = f"{unknown}This is a new one, of what matches this call. {note}"
    return PrunePlan(
        plan=made.id,
        note=note,
        containers=_planned(entries[:_PLAN_SHOWN], backend.container_list(None, host=host)),
        **drop_none(not_shown=max(len(listed) - _PLAN_SHOWN, 0) or None),
        frees=frees,
    )


register(
    Tool(
        name="container_write",
        about="Make, run, change and remove containers.  Each action gives the `status` it left the container in, so "
        "there is no need to look again; one that starts it looks a second later.",
        actions={
            "run": _run,
            "create": _create,
            "start": _start,
            "stop": _stop,
            "restart": _restart,
            "kill": _kill,
            "pause": _pause,
            "unpause": _unpause,
            "exec": _exec,
            "update": _update,
            "rename": _rename,
            "commit": _commit,
            "remove": _remove,
            "prune": _prune,
        },
        target="container",
        not_found='Use action "list" of `container` with `all` for the containers there are.',
    )
)
