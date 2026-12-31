"""The `container` tool, which reads everything there is about containers, and `container_write`, which changes them."""

import functools
import re
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

from docker.errors import APIError, NotFound
from pydantic import Field

from docker_mcp import _hosts, _plans
from docker_mcp._actions import Match, Tool, action, names
from docker_mcp._failures import ANTICIPATED, explain, reason
from docker_mcp._fields import Fields, Full, as_spelt, select, summary_fields
from docker_mcp._jobs import Job
from docker_mcp._list import Filters, Label, Project, count_by, engine_filters, labels_wanted, several, with_fields
from docker_mcp._logs import ErrorLine, Logs, errors_marked, last_like_errors, looks_like_an_error, shortened, shown
from docker_mcp._output import Output, Result, Rows
from docker_mcp._together import NEVER_TOLERATED, on_host
from docker_mcp._words import age, moment, readable_size, short_id
from docker_mcp.backend import containers as backend
from docker_mcp.backend import files as stored_files
from docker_mcp.backend._log_lines import LogReading, Stream
from docker_mcp.backend._record import Done
from docker_mcp.backend._storage import Stored
from docker_mcp.backend._utils import drop_none
from docker_mcp.exceptions import (
    CapabilityError,
    CommandFailedError,
    DockerMcpError,
    OperationCancelledError,
    RemoteFailureError,
    StateUnreadError,
    ToolInputError,
)
from docker_mcp.objects import container_diagnosis as told
from docker_mcp.objects import containers as model
from docker_mcp.objects import files as file_model
from docker_mcp.objects.containers import Container, ContainerEvent, ContainerState, HealthCheck, Usage
from docker_mcp.objects.files import DestDir, Entry, Expanded, FileText, Saved
from docker_mcp.redaction.wire import redact_arrival
from docker_mcp.server import register

_InIt = Annotated[str, Field(description="In the container")]

_LOG_LINES = 200
_LIKE_ERRORS = 5
# What `diagnose` carries of each part: enough to see the cause, with the other actions there for more.
_DIAGNOSE_LINES = 30
# Docker times the two streams apart, so an error written last can come more than a hundred lines before the end.
_DIAGNOSE_SEARCHED = 500
_DIAGNOSE_CHECKS = 3
_DIAGNOSE_EVENTS = 20
_DIAGNOSE_CHARS = 500
_SPACE = "  "
# The longest to wait for Docker's event of a container that has just ended.
_LATE_SECONDS = 0.5
# Now and then Docker gives no events for some 30 ms while another container starts or ends.
_EMPTY_TRIES = 2
_AGAIN_SECONDS = 0.05
_SUMMARY_FIELDS = summary_fields(Container)


class Containers(Rows):  # noqa: DOC601,DOC603
    """The containers listed, or how many there are in each state."""

    containers: NotRequired[list[Container]]
    counts: NotRequired[Annotated[dict[str, int], Field(description="How many in each state, for `count`")]]


class OneContainer(Result):  # noqa: DOC601,DOC603
    """One container."""

    container: Container
    not_shown: NotRequired[str]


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
    mounts_not_covered: NotRequired[list[str]]
    no_mounts: NotRequired[Annotated[bool, Field(description="Present when nothing is mounted in it")]]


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


# Docker does not say whether a MAC address was asked for.
_THE_REST = "Any other setting but a MAC address is {}the default, of Docker or of the image."
# Those that agents read from Docker's document, even so, to make sure of them.
_LOOKED_FOR: tuple[Literal["environment", "mounts", "ports"], ...] = ("environment", "mounts", "ports")

# What several actions take, each once so that it means the same to all of them.
_Name = Annotated[str, Field(description="Name or ID")]


# --- list -------------------------------------------------------------------------------------------


def _runs(row: dict[str, Any]) -> bool:
    return row.get("state") in model.RUNNING


# Again once those of every host are together, though not where `fields` left the state out.
@action(rows="containers", largest_first=_runs)
def _list(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    name: Annotated[str | list[str] | None, Field(description="Part of the name, or a list of them")] = None,
    label: Label = None,
    state: ContainerState | list[ContainerState] | None = None,
    project: Project = None,
    filters: Filters = None,
    count: Annotated[bool, Field(description="How many in each state, instead of rows")] = False,
    fields: Fields = None,
    full: Full = False,
) -> Containers:
    """
    every container, running ones first, each with name, image, state, health, ports, Compose project, and networks
    while it runs.  `fields` or `full` for more costs a request per container, whatever the `limit`.
    """
    fields = as_spelt(fields, _SUMMARY_FIELDS)
    chosen = engine_filters(
        filters,
        model.LIST_FILTERS,
        "containers",
        {
            # Docker reads it as a regular expression; `match` with `regex` is there for those.
            "name": [re.escape(part) for part in several(name)] if name else None,
            "label": labels_wanted(label, project),
            "status": state,
        },
        one_only=("since", "before"),
    )
    if "name" in chosen:
        # Not for a prune, which would then remove more than was named.
        chosen["name"] = [f"(?i){name}" for name in chosen["name"]]
    rows = [model.row(entry) for entry in backend.container_list(chosen or None, host=host)]
    if count:
        return Containers(counts=count_by(rows, "state"))
    # So that a page is not all of what stopped lately.
    rows.sort(key=model.is_running, reverse=True)
    past, unread = _Past(None, None), None
    if rows and "status" in (fields or ()):
        # Of them all in one request, which is cheaper than one for each.
        past, unread = _past_of_all(host)
    containers, gone = with_fields(
        rows,
        fields,
        full,
        in_row=model.ROW_FIELDS,
        read=lambda row: backend.container_inspect(row["id"], host=host),
        summary=lambda document: _with_status(document, past, host),
        host=host,
    )
    if fields is None and not full:
        for each in containers:
            if each.get("state") not in ("running", "paused"):
                # It has no address on any, which would be said of every stopped one.
                each.pop("networks", None)
    return Containers(
        containers=containers,
        **drop_none(unavailable=gone | (unread or {}) or None),
    )


# --- how one is, and why -------------------------------------------------------------------------------


# What happened to some containers, or None for what could not be read.
@dataclass
class _Past:
    events: list[dict[str, Any]] | None
    done: list[Done] | None
    read_at: datetime | None = None

    def of(self, document: dict[str, Any]) -> list[told.Happening] | None:
        if self.events is None:
            return None
        full_id = document["Id"]
        events = [event for event in self.events if (event.get("Actor") or {}).get("ID", full_id) == full_id]
        return told.history(document, events, [done for done in self.done or [] if done.container == full_id])


def _events_of(document: dict[str, Any] | None, host: str | None) -> backend.Past:
    # Of one container, or of all of them.  Asked again while they lack an end that Docker must be about to give, or
    # are none at all, but that not for long: on a busy host there may be none left of a container.
    full_id = document["Id"] if document else None
    since = model.summary(document).get("created_at", "0") if document else "0"
    give_up, empty = time.monotonic() + _LATE_SECONDS, 0
    while True:
        past = backend.container_past(full_id, since, told.TELLING_EVENTS, host=host)
        if document and told.lacks_its_end(document, past["events"], past["read_at"]):
            again = time.monotonic() < give_up
        else:
            again = not past["events"] and empty < _EMPTY_TRIES
            empty += 1
        if not again:
            return past
        time.sleep(_AGAIN_SECONDS)


def _past_of_all(host: str | None) -> tuple[_Past, dict[str, str] | None]:
    # Of every container there is, and why not where that could not be read.
    try:
        past = _events_of(None, host)
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        return _Past(None, None), {"events": explain(exc)}
    return _Past(past["events"], past["done"], past["read_at"]), None


def _with_status(document: dict[str, Any], past: _Past, host: str | None) -> Container:
    shown, happened = model.summary(document), past.of(document)
    ours = [event for event in past.events or [] if (event.get("Actor") or {}).get("ID") == document["Id"]]
    if past.events is not None and told.lacks_its_end(document, ours, past.read_at):
        # It ended after they were all read, or just before.
        its_own = _events_of(document, host)
        happened = told.history(document, its_own["events"], its_own["done"])
    shown["status"] = _SPACE.join(told.findings(told.Evidence(document, shown, happened)))
    return shown


def _errors_in(reading: LogReading | None) -> list[tuple[datetime | None, str]]:
    lines = reading["lines"] if reading else []
    return [(line.get("at"), line["text"]) for line in lines if looks_like_an_error(line["text"])]


def _last_line(reading: LogReading | None) -> tuple[datetime | None, str] | None:
    lines = reading["lines"] if reading else []
    return (lines[-1].get("at"), lines[-1]["text"]) if lines else None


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
        reads["events"] = functools.partial(_events_of, document, host)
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
        last_line=_last_line(lines),
    )
    first = told.before_it_started_again(happened) if restarted else ""
    shown["status"] = _SPACE.join(told.findings(evidence, _SPACE.join(filter(None, [first, just]))))
    return shown, {part: explain(exc) for part, exc in failures.items()} or None


# --- one container ----------------------------------------------------------------------------------


def _not_shown(summary: Container, document: dict[str, Any]) -> str:
    # The settings most looked for are named, since a summary that only leaves them out is not believed.
    unset: list[str] = [name for name in _LOOKED_FOR if not summary.get(name)]
    if not (document.get("Config") or {}).get("Entrypoint"):
        unset.append("entrypoint")
    if "restart_policy" not in summary:
        unset.append("restart policy")
    if not unset:
        return _THE_REST.format("")
    return f"Not set: {', '.join(unset)}.{_SPACE}{_THE_REST.format('also ')}"


@action()
def _inspect(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, fields: Fields = None, full: Full = False
) -> OneContainer:
    """one container's state, and every setting that is not the default: enough to run another like it."""
    fields = as_spelt(fields, _SUMMARY_FIELDS)
    document = backend.container_inspect(container, host=host)
    if full or (fields is not None and "status" not in fields):
        return OneContainer(container=select(model.summary(document), document, fields, full))
    summary, unread = _in_words(document, host)
    rest = _not_shown(summary, document) if fields is None else None
    chosen = select(summary, document, fields, full)
    return OneContainer(container=chosen, **drop_none(not_shown=rest, unavailable=unread))


def _none_matched(lines: list[str]) -> dict[str, Any]:
    return drop_none(like_errors=last_like_errors(lines, _DIAGNOSE_CHARS, _LIKE_ERRORS) or None)


@action(rows="lines", in_time_order=True, none_matched=_none_matched)
def _logs(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    tail: Annotated[
        Annotated[int, Field(ge=1)] | Literal["all"] | None,
        Field(description=f"Lines from the end, or `all`.  If left out, {_LOG_LINES}, or `all` with `match`"),
    ] = None,
    since: Annotated[str | float | None, Field(description="Such as `10m` ago, or an RFC 3339 or Unix time")] = None,
    until: Annotated[str | float | None, Field(description="In the same forms")] = None,
    stream: Annotated[Stream | None, Field(description="Both if left out")] = None,
    timestamps: Annotated[bool, Field(description="Start each line with its time")] = False,
    match: Match = None,
) -> Logs:
    """its last lines, oldest first; each from stderr starts `stderr: `."""
    # A search is for lines wherever they are, so it reads the whole log unless told how much.
    if tail is None and match is None:
        tail = _LOG_LINES
    reading = backend.container_logs(container, None if tail == "all" else tail, since, until, stream, host=host)
    result = shown(reading, timestamps, mark_stderr=stream is None)
    if since is until is stream is None and not reading["earlier"]:
        result["whole_log"] = True
    return result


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
    host: str | None, container: _Name | None = None, full: Full = False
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


class FolderContents(Rows):  # noqa: DOC601,DOC603
    """What is in a folder of a container."""

    entries: list[Entry]


@action(rows="entries")
def _contents(host: str | None, container: _Name, path: _InIt) -> FolderContents:  # noqa: DOC101,DOC103,DOC201
    """every file and folder under a path in it, running or not, with sizes, permissions and links."""
    return FolderContents(entries=file_model.entries(backend.container_contents(container, path, host=host)))


@action(rows="lines", text=True)
def _read(host: str | None, container: _Name, path: _InIt) -> FileText:  # noqa: DOC101,DOC103,DOC201
    """the text of a file in it, running or not, up to its first 4 MiB; only the size of one that is not text."""
    found, lines = backend.container_read(container, path, host=host)
    return file_model.text(found, lines, found.path)


@action(rows="changes")
def _diff(host: str | None, container: _Name) -> Changes:  # noqa: DOC101,DOC103,DOC201
    """files added, changed or deleted since it was created; not those in its mounts, which it names."""
    found = backend.container_diff(container, host=host)
    mounts = model.summary(found["document"]).get("mounts")
    return Changes(
        changes=model.changes(found["changes"]),
        **drop_none(mounts_not_covered=mounts or None, no_mounts=None if mounts else True),
    )


@action()
def _diagnose(host: str | None, container: _Name) -> Diagnosis:  # noqa: DOC101,DOC103,DOC201
    """
    what is wrong, if anything, and what shows it: the inspect summary, health checks, events, last log lines
    and use.
    """
    document = backend.container_inspect(container, host=host)
    summary = model.summary(document)
    # By ID from here on, so every part is about the same container even if the name is reused meanwhile.
    full_id = document["Id"]
    parts, failures = on_host(
        {
            "lines": functools.partial(backend.container_logs, full_id, _DIAGNOSE_SEARCHED, host=host),
            "events": functools.partial(_events_of, document, host),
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
        last_line=_last_line(parts.get("lines")),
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
        title="Read containers",
        about="Read about containers: list and inspect them, and read their logs, their files and their CPU and "
        "memory use.  Changes nothing.  Start with `diagnose` for one that is failing, restarting or unhealthy.  For "
        "files already saved from one, use `file`.",
        actions={
            "list": _list,
            "inspect": _inspect,
            "logs": _logs,
            "stats": _stats,
            "top": _top,
            "contents": _contents,
            "read": _read,
            "diff": _diff,
            "diagnose": _diagnose,
        },
        target="container",
        not_found='Use action "list" for the containers there are.',
        to_change="To change one, use `container_write`.",
        without={"files": {"  For files already saved from one, use `file`.": ""}},
    )
)


# --- container_write --------------------------------------------------------------------------------

# How long after a start to look again at a container that was running: one that fails at once has by then.
_SETTLE_SECONDS = 1.0
_STILL_UP = "Started, and still up a second later."
# How much of what a container logged after a signal is given with the result.
_SINCE_SIGNAL_LINES = 20
_NOT_BY_ITSELF = "It is not removed by itself now, so remove it once it has ended"
# How much of a command is shown where it is only to be recognised.
_COMMAND_CHARS = 100
_PLAN_SHOWN = 100
_LEFT_SHOWN = 20
_NOT_SETTINGS = frozenset({"host", "image", "name", "extra_kwargs"})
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
_Cpus = Annotated[float | None, Field(gt=0, description="How many, such as `0.5`")]
_Image = Annotated[str, Field(description="Its name, with a tag or digest unless `latest` is wanted; or its ID")]
_Network = Annotated[str | None, Field(description="Docker's `bridge` if left out")]
_User = Annotated[str | None, Field(description="Name or ID, with `:group` to give that too")]
_Entrypoint = Annotated[str | list[str] | None, Field(description="In place of the image's")]
_Privileged = Annotated[bool, Field(description="Docker's extended privileges; unsafe for code you do not trust")]
_Tty = Annotated[bool, Field(description="Give it a terminal, which puts its stderr in stdout")]
_More = Annotated[
    dict[str, Any] | None, Field(description="Any other argument of docker-py's method, such as `cap_add`")
]
_Grace = Annotated[int | None, Field(ge=0, description="Before it is killed; the container's own setting, or 10")]
_Ports = Annotated[list[str] | None, Field(description="`8080:80`, `127.0.0.1:8080:80/udp`, or `80` for any free port")]
_Volumes = Annotated[
    list[str] | None, Field(description="`source:destination`, `:ro` for read-only; a host path must exist")
]


_Warnings = Annotated[list[str], Field(description="Docker's own, such as of a setting it ignored")]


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
    lines: NotRequired[Annotated[list[str], Field(description="The last it logged after the signal")]]
    warnings: NotRequired[_Warnings]
    settings: NotRequired[Annotated[dict[str, Any], Field(description="What was asked for, as Docker now has it")]]
    volumes_kept: NotRequired[list[str]]
    volumes_removed: NotRequired[list[str]]
    ports: NotRequired[list[str]]
    limits: NotRequired[model.Limits]
    image: NotRequired[Annotated[str, Field(description="The image made")]]
    image_id: NotRequired[str]


class Ran(Output):  # noqa: DOC601,DOC603
    """What a command that succeeded wrote."""

    name: str
    id: str
    state: Annotated[str, Field(description="The container's")]
    exit_code: Annotated[int, Field(description="The command's")]
    removed: NotRequired[Annotated[bool, Field(description="Present when it was removed afterwards")]]
    cut: NotRequired[Annotated[str, Field(description="Which of its output is missing")]]
    warnings: NotRequired[_Warnings]


_LeftAlone = Annotated[dict[str, str], Field(description="Those that match but were not stopped, or could not go")]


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
    left_alone: NotRequired[_LeftAlone]


class Pruned(Result):  # noqa: DOC601,DOC603
    """What a prune removed."""

    removed: list[str]
    freed: str
    left_alone: NotRequired[_LeftAlone]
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
    policy, _, retries = (restart_policy or "").lower().partition(":")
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


def _asked_for(given: dict[str, Any]) -> dict[str, Any]:
    # By name, and what `extra_kwargs` has as if it were given itself.  The name and the image are not in doubt.
    asked = {key: value for key, value in given.items() if value and key not in _NOT_SETTINGS}
    return asked | (given["extra_kwargs"] or {})


def _as_docker_has_it(document: dict[str, Any], asked: dict[str, Any], shown: Changed) -> Changed:
    found = model.settings(model.summary(document), asked)
    # Not twice, for what the result has already.
    if settings := {key: value for key, value in found.items() if key not in shown}:
        shown["settings"] = settings
    return shown


def _made(created_by: str, given: dict[str, Any]) -> backend.Created:
    """Make a container.

    Args:
        created_by: the operation making it, for its provenance label
        given: the action's arguments, by name

    Returns:
        Created: Docker's document for it, and what Docker warned of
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
    image: _Image,
    command: _Command | None = None,
    name: _NewName | None = None,
    environment: _Environment = None,
    ports: _Ports = None,
    volumes: _Volumes = None,
    network: _Network = None,
    restart_policy: _RestartPolicy = None,
    mem_limit: _Memory = None,
    cpus: _Cpus = None,
    user: _User = None,
    working_dir: str | None = None,
    entrypoint: _Entrypoint = None,
    labels: dict[str, str] | None = None,
    privileged: _Privileged = False,
    tty: _Tty = False,
    auto_remove: _AutoRemove = False,
    extra_kwargs: _More = None,
) -> Changed:
    """makes a container as `run` does, without starting it."""
    # First, while the arguments are the only names there are.
    given = dict(locals())
    asked = _asked_for(given)
    made = _made("container_create", given)
    found = _shown(None, made["document"], host=host, **_warned(made["warnings"]))
    return _as_docker_has_it(made["document"], asked, found)


def _warned(warnings: list[str] | None) -> dict[str, Any]:
    return {"warnings": warnings} if warnings else {}


@contextmanager
def _warning_with_a_failure(warnings: list[str]) -> Generator[None]:
    # What Docker ignored of how a container was to be made may well be why it failed.
    try:
        yield
    except (ToolInputError, RemoteFailureError, StateUnreadError, CommandFailedError) as exc:
        if not warnings:
            raise
        said = f"{exc} Docker warned as it was made: {' '.join(warnings)}"
        if isinstance(exc, CommandFailedError):
            raise CommandFailedError(said, exc.lines) from exc
        raise type(exc)(said) from exc


def _recognisable(command: str | list[str] | None, host: str | None) -> str:
    text = command if isinstance(command, str) else " ".join(command or [])
    # Redacted whole, as a credential cut short is not recognised.
    return shortened(" ".join(redact_arrival(text, host).split()), _COMMAND_CHARS)


def _unless_cancelled(job: Job, document: dict[str, Any], host: str | None) -> None:
    """End an operation that was cancelled while its container was being made, as a pull can take long.

    Args:
        job: the operation
        document: the container's document
        host: the host label it is on, or None for the default

    Raises:
        OperationCancelledError: it was cancelled
    """
    if not job.stopping.is_set():
        return
    left = "nothing was started, and the container made for it was removed."
    try:
        backend.container_remove(document["Id"], anonymous_volumes=True, host=host)
    except ANTICIPATED as exc:
        name = model.summary(document)["name"]
        left = f"nothing was started, but the container made for it, {name!r}, may still be there: {reason(exc)}"
    raise OperationCancelledError(left)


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
    except StateUnreadError as exc:
        # It did start.
        if remove:
            raise StateUnreadError(f"{exc} {_NOT_BY_ITSELF}.") from exc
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


def _ended(full_id: str, name: str, job: Job, host: str | None) -> bool:
    """Wait for a container to stop, and stop it if the operation is cancelled.

    Args:
        full_id: the container's ID
        name: its name
        job: the operation it was started for
        host: the host label it is on, or None for the default

    Returns:
        bool: whether it was stopped because of that
    """
    while True:
        try:
            backend.container_wait(full_id, job.stopping, host=host)
        except OperationCancelledError:
            try:
                backend.container_stop(full_id, host=host)
            except NotFound:
                return True
            except ANTICIPATED as exc:
                job.cannot_stop(RemoteFailureError(f"{name!r} could not be stopped: {reason(exc)}"))
                continue
            return True
        return False


# DOC503: the bare `raise` is a redaction that failed, which pydoclint cannot name.
def _to_its_end(  # noqa: DOC503
    document: dict[str, Any], job: Job, remove: bool, host: str | None
) -> Ran:
    """Wait for a container just started, and give what it wrote.

    Args:
        document: its document
        job: the operation it was started for
        remove: remove it once it has stopped and its output has been read
        host: the host label it is on, or None for the default

    Returns:
        Ran: its output

    Raises:
        CommandFailedError: it stopped with an exit code other than 0
        OperationCancelledError: it was stopped because the operation was cancelled
        RemoteFailureError: waiting for it failed
    """
    full_id, name = document["Id"], model.summary(document)["name"]
    try:
        cancelled = _ended(full_id, name, job, host)
        after = backend.container_inspect(full_id, host=host)
    except ANTICIPATED as exc:
        why = reason(exc)
        left = f"It may still be there. {_NOT_BY_ITSELF}." if remove else "It may still be there."
        raise RemoteFailureError(f"{name!r} was started, but waiting for it failed: {why} {left}") from exc
    lines, unread, removed = None, None, False
    try:
        lines = shown(backend.container_logs(full_id, host=host), False)["lines"]
    except ANTICIPATED as exc:
        if isinstance(exc, NEVER_TOLERATED):
            raise
        unread = reason(exc)
    troubles = drop_none(lines=unread)
    # Kept when its output could not be read, as removing it would lose the only copy.
    if remove and lines is not None:
        try:
            backend.container_remove(full_id, anonymous_volumes=True, host=host)
            removed = True
        except ANTICIPATED as exc:
            troubles["auto_remove"] = f"it is still there: {reason(exc)}"
    code = (after.get("State") or {}).get("ExitCode") or 0
    kept = "it was removed" if removed else f"it is still there, as {name!r}"
    unread = f" Its output could not be read: {unread}" if unread else ""
    if cancelled:
        raise OperationCancelledError(f"the container was stopped, and {kept}.{unread}", lines)
    if code:
        error = f" Docker says: {after['State']['Error']}." if after["State"].get("Error") else ""
        memory = " It ran out of memory." if after["State"].get("OOMKilled") else ""
        raise CommandFailedError(f"exit code {code}; {kept}.{memory}{error}{unread}", lines)
    return Ran(
        name=name,
        id=short_id(full_id),
        state=model.summary(after).get("state", "unknown"),
        exit_code=code,
        **({} if lines is None else {"lines": lines}),
        **drop_none(removed=removed or None, unavailable=troubles or None),
    )


@action(rows="lines", in_time_order=True)
def _run(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    job: Job,
    image: _Image,
    command: _Command | None = None,
    name: _NewName | None = None,
    environment: _Environment = None,
    ports: _Ports = None,
    volumes: _Volumes = None,
    network: _Network = None,
    restart_policy: _RestartPolicy = None,
    mem_limit: _Memory = None,
    cpus: _Cpus = None,
    user: _User = None,
    working_dir: str | None = None,
    entrypoint: _Entrypoint = None,
    labels: dict[str, str] | None = None,
    privileged: _Privileged = False,
    tty: _Tty = False,
    auto_remove: _AutoRemove = False,
    extra_kwargs: _More = None,
    wait: Annotated[bool, Field(description="Give its output once it ends, not its state once it starts")] = False,
) -> Changed | Ran:
    """
    starts a new container from an image, pulled if missing.  For a one-shot command give `wait`, and usually
    `auto_remove`.
    """
    # First, while the arguments are the only names there are.
    given = dict(locals())
    del given["wait"], given["job"]
    asked = _asked_for(given)
    what = f"of {' '.join(filter(None, (redact_arrival(image, host), _recognisable(command, host))))}"
    job.about(name or "", what)
    if not wait:
        made = _made("container_run", given)
        document, warned = made["document"], _warned(made["warnings"])
        _unless_cancelled(job, document, host)
        with _warning_with_a_failure(made["warnings"]):
            after = _settled(None, _start_new(document, host), host)
        found = _shown(None, after, of=document, host=host, started=True, just=_STILL_UP, **warned)
        return _as_docker_has_it(after or document, asked, found)
    more = dict(extra_kwargs or {})
    remove = bool(more.pop("auto_remove", False)) or auto_remove
    if remove:
        if restart_policy not in (None, "no") or more.get("restart_policy"):
            raise ToolInputError("`auto_remove` does not go with a `restart_policy`: give one. Nothing was run.")
        # Docker would remove it, output and all, the moment it stopped, so it is removed here once that is read.
        given |= {"auto_remove": False, "extra_kwargs": more}
    made = _made("container_run", given)
    _unless_cancelled(job, made["document"], host)
    job.about((called := model.summary(made["document"])["name"]), f"{what} as {called}")
    with _warning_with_a_failure(made["warnings"]):
        _start_new(made["document"], host, remove=remove)
        ran = _to_its_end(made["document"], job, remove, host)
    return Ran(**ran, **_warned(made["warnings"]))


# --- its state ---------------------------------------------------------------------------------------


@action()
def _start(host: str | None, container: _Name) -> Changed:  # noqa: DOC101,DOC103,DOC201
    change = backend.container_start(container, host=host)
    before = change["before"]
    just = "Already running, so not started." if model.running_now(before) else _STILL_UP
    return _shown(before, _settled(before, change["after"], host), host=host, started=True, just=just)


@action()
def _stop(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, stop_timeout_seconds: _Grace = None
) -> Changed:
    """asks it to stop, and kills it if it has not in time."""
    last = _last_logged(container, host)
    change = backend.container_stop(container, stop_timeout_seconds, host=host)
    before, after = change["before"], change["after"]
    found = _shown(before, after, host=host)
    if after and model.running_now(before) and told.ended_with_its_own_code(after):
        _add_what_it_logged(found, after["Id"], last, host)
    return found


@action()
def _restart(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, stop_timeout_seconds: _Grace = None
) -> Changed:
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
    last = _last_logged(container, host) if signal else None
    change = backend.container_kill(container, signal, host=host)
    after = _settled(change["before"], change["after"], host) if signal else change["after"]
    found = _shown(change["before"], after, host=host, just="Still running a second after the signal.")
    if last and after:
        _add_what_it_logged(found, after["Id"], last, host)
    return found


type _Logged = tuple[dict[str, LogReading], dict[str, Exception]]


def _last_logged(container: str, host: str | None) -> _Logged:
    # Read before a signal is sent, to know its answer by.  Docker's own time for the signal is no use for that: it is
    # when Docker noted it, which can be after the container has already logged something because of it.
    return on_host({"lines": functools.partial(backend.container_logs, container, 1, host=host)}, host, ANTICIPATED)


def _add_what_it_logged(found: Changed, full_id: str, last: _Logged, host: str | None) -> None:
    # The last lines it logged after `last`, that it logged none, or why neither can be told.
    read, failures = last
    now: dict[str, LogReading] = {}
    if not failures:
        now, failures = on_host(
            {"lines": functools.partial(backend.container_logs, full_id, _DIAGNOSE_SEARCHED, host=host)},
            host,
            ANTICIPATED,
        )
    if failures:
        found["unavailable"] = found.get("unavailable", {}) | {part: explain(exc) for part, exc in failures.items()}
        return
    before, lines = read["lines"], now["lines"]["lines"]
    if before["lines"] or before["earlier"]:
        # A line with no time, or left out as part of a credential, does not say where the rest begin.
        since = before["lines"][-1].get("at") if before["lines"] else None
        if since is None:
            return
        lines = [line for line in lines if "at" in line and line["at"] > since]
    if not lines:
        found["status"] += f"{_SPACE}Nothing logged since."
        return
    kept = shown({"lines": lines[-_SINCE_SIGNAL_LINES:], "earlier": False}, False)["lines"]
    found["lines"] = [shortened(line, _DIAGNOSE_CHARS) for line in kept]


@action()
def _pause(host: str | None, container: _Name) -> Changed:  # noqa: DOC101,DOC103,DOC201
    """freezes its processes, which keep their memory."""
    change = backend.container_pause(container, host=host)
    return _shown(change["before"], change["after"], host=host)


@action()
def _unpause(host: str | None, container: _Name) -> Changed:  # noqa: DOC101,DOC103,DOC201
    change = backend.container_unpause(container, host=host)
    return _shown(change["before"], change["after"], host=host, just="Running again.")


# --- a command in one --------------------------------------------------------------------------------


@action(rows="lines", in_time_order=True)
def _exec(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    job: Job,
    container: _Name,
    command: _Command,
    environment: _Environment = None,
    user: _User = None,
    working_dir: str | None = None,
    privileged: _Privileged = False,
    tty: _Tty = False,
) -> Ran:
    """runs a command in a running container."""
    job.about(container, f"in {container}: {_recognisable(command, host)}")
    ran = backend.container_exec(container, command, user, environment, working_dir, privileged, tty, job, host=host)
    lines = shown(ran, False)["lines"]
    cut = f" Some of its output is missing: {ran['cut']}." if ran["cut"] else ""
    if ran["exit_code"] is None:
        raise CommandFailedError(
            f"the container was removed while the command ran, so it has no exit code.{cut}", lines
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
        raise CommandFailedError(f"exit code {code}; the container is {state}.{cut}", lines)
    return Ran(
        name=ran["name"],
        id=short_id(ran["id"]),
        state=state,
        exit_code=code,
        lines=lines,
        **drop_none(cut=ran["cut"], unavailable=unread),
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
    """
    changes its limits or restart policy, running or stopped; for anything else, remove it and run another.  A higher
    `mem_limit` keeps the swap it has.
    """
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
    result = _shown(None, change["after"], of=change["before"], host=host, **now, **_warned(change.get("warnings")))
    if (swap := change.get("kept_swap")) is not None:
        kept = f"keep its {readable_size(swap)} of swap" if swap else "stay without swap"
        result["status"] += f"{_SPACE}Its limit of memory and swap together was raised too, to {kept}."
    return result


@action()
def _rename(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, name: _NewName
) -> Changed:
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


# --- files ---------------------------------------------------------------------------------------------

# The most that are given of what an upload put there, replaced or got wrong.
_MOST_NAMED = 20

_Overwrite = Annotated[bool, Field(description="Replace a file of the same name, instead of adding a number")]


class Uploaded(Result):  # noqa: DOC601,DOC603
    """What was copied into a container."""

    name: str
    status: Annotated[str, Field(description="Whether it was read back and matches the archive")]
    paths: NotRequired[list[str]]
    replaced: NotRequired[list[str]]
    differing: NotRequired[Annotated[list[str], Field(description="What is not there as it was sent")]]
    files: NotRequired[Annotated[int, Field(description="How many; not known of a compressed archive")]]
    size: Annotated[str, Field(description="Of the files, or of a compressed archive")]
    note: NotRequired[str]


def _saved(stored: Stored, **more: Any) -> Saved:
    shown = {**file_model.saved(stored, stored_files.storage().expires_at(stored)), **more}
    return cast(Saved, stored_files.redacted(shown, stored.origin))


@action()
def _download(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    container: _Name,
    path: _InIt,
    dest_dir: DestDir = None,
    overwrite: _Overwrite = False,
    extract: Annotated[bool, Field(description="Write its files in `dest_dir`, and save no archive")] = False,
) -> Saved | Expanded:
    """
    saves a file or folder of it, running or not, for the `file` tool to read.  `/etc/nginx/.` is what is in `nginx`,
    without the folder.
    """
    if not extract:
        saved = backend.container_download(container, path, dest_dir, overwrite, host=host)
        return _saved(saved["stored"], holds=list(saved["stored"].tops), **_about_a_link(path, saved))
    if dest_dir is None or overwrite:
        why = (
            "`extract` needs a `dest_dir`"
            if dest_dir is None
            else "`extract` makes something new, and replaces nothing"
        )
        raise ToolInputError(f"{why}. Nothing was saved.")
    stored_files.storage().folder(dest_dir, empty=stored_files.is_contents(path))
    saved = backend.container_download(container, path, host=host)
    archive = saved["stored"]
    try:
        stored, place, written = stored_files.file_expand(archive.ref, dest_dir)
    except DockerMcpError as exc:
        raise type(exc)(f"it is saved as the archive {archive.ref!r}, but not expanded: {exc}") from exc
    # They are what was asked for, and a copy of them left in the storage is one nobody thinks to mention or delete.
    stored_files.file_delete(archive.ref)
    shown = file_model.expanded(place, written)
    if archive.made_room:
        shown["deleted_for_room"] = list(archive.made_room)
    notes = [note for note in (shown.get("note"), _about_a_link(path, saved).get("note")) if note]
    return cast(
        Expanded, {**stored_files.redacted(shown, stored.origin), **({"note": " ".join(notes)} if notes else {})}
    )


def _about_a_link(path: str, saved: backend.Downloaded) -> dict[str, str]:
    if "link" not in saved:
        return {}
    return {"note": f"{path!r} is a link, so what it leads to was saved: {saved['link']!r}."}


@action()
def _export(  # noqa: DOC101,DOC103,DOC201
    host: str | None, container: _Name, dest_dir: DestDir = None, overwrite: _Overwrite = False
) -> Saved:
    """saves its whole file system, without its volumes, as `download` does one path."""
    return _saved(backend.container_export(container, dest_dir, overwrite, host=host))


@action()
def _upload(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    path: _InIt,
    file: Annotated[str, Field(description="A stored `file`, or the path of a tar archive on this server's machine")],
) -> Uploaded:
    """
    puts an archive's files in the folder `path`, replacing any of the same name, and checks them.  A download of
    `/etc/nginx` holds `nginx/`, so goes back in `/etc`.
    """
    done = backend.container_upload(container, path, file, host=host)
    differing, unchecked = done.get("differing") or [], done.get("unchecked")
    if differing:
        status = f"Copied, but {len(differing):,} of what was sent is not there as it was sent."
    elif unchecked:
        status = f"Copied, but not checked: {unchecked.rstrip('.')}."
    else:
        status = "Copied and checked: every file there matches the archive."
    if (replaced := done.get("replaced")) is None:
        status += " What it replaced is not known."
    elif not replaced:
        status += " It replaced nothing."
    shown = Uploaded(name=done["name"], status=status, size=readable_size(done["size"]))
    notes = []
    for key, named in (("paths", done.get("paths")), ("replaced", replaced), ("differing", differing)):
        if named:
            shown[key] = named[:_MOST_NAMED]
        if named and len(named) > _MOST_NAMED:
            notes.append(f"`{key}` has {_MOST_NAMED} of {len(named):,}.")
    if notes:
        shown["note"] = " ".join(notes)
    if "files" in done:
        shown["files"] = done["files"]
    return shown


# --- removing ----------------------------------------------------------------------------------------


def _volumes_after(before: dict[str, Any], removed_some: bool, host: str | None) -> dict[str, Any]:
    # What became of the volumes of a container that was removed, as that adds to the result.
    volumes = model.volumes(before)
    if not volumes:
        return {"status": f"Removed.{_SPACE}It had no volumes."}
    kept = volumes
    if removed_some:
        # Docker does not say which it removed, nor that it kept one another container has.
        try:
            kept = backend.volumes_left(volumes, host=host)
        except ANTICIPATED as exc:
            if isinstance(exc, NEVER_TOLERATED):
                raise
            return {"unavailable": {"volumes": explain(exc)}}
    gone = [name for name in volumes if name not in kept]
    return drop_none(volumes_kept=kept or None, volumes_removed=gone or None)


@action()
def _remove(  # noqa: DOC101,DOC103,DOC201
    host: str | None,
    container: _Name,
    force: Annotated[bool, Field(description="Even if it is running")] = False,
    anonymous_volumes: Annotated[bool, Field(description="And the volumes nobody named")] = False,
) -> Changed:
    """removes one container, and what it wrote outside volumes; says which volumes that leaves."""
    before = backend.container_remove(container, anonymous_volumes, force, host=host)
    return cast(Changed, _shown(before, None) | _volumes_after(before, anonymous_volumes, host))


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
        since = row.get("state_age") or f"{age(datetime.fromtimestamp(entry['Created'], UTC))} ago"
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


def _not_stopped(entries: list[dict[str, Any]]) -> dict[str, str]:
    rows = [model.row(entry) for entry in entries]
    found = {row["name"]: row.get("state", "unknown") for row in rows[:_LEFT_SHOWN]}
    return found | ({f"and {len(rows) - _LEFT_SHOWN} more": "not stopped"} if len(rows) > _LEFT_SHOWN else {})


def _pruned(
    listed: tuple[_plans.Listed, ...], since: datetime | None, host: str | None, others: dict[str, str] | None = None
) -> Pruned:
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
        removed=removed,
        freed=freed,
        **drop_none(left_alone=(others or {}) | done.left or None, already_gone=done.gone or None),
    )


@action()
def _prune(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    label: Label = None,
    project: Project = None,
    until: Annotated[
        str | float | None, Field(description="Only those created before this: `24h` ago, or an RFC 3339 or Unix time")
    ] = None,
    filters: Filters = None,
    dry_run: Annotated[bool, Field(description="Only list them")] = False,
    plan: Annotated[str | None, Field(description="From a `dry_run`")] = None,
) -> PrunePlan | Pruned:
    """
    removes every stopped container that matches, and what they wrote outside volumes.  `dry_run` only lists them, and
    gives a `plan`, which removes those and no others, except any started since.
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
    read_at, others = moment(found["read_at"]), _not_stopped(found["not_stopped"])
    # Given a plan that is not kept any more, what matches now may not be what was on it, so that is only listed.
    if not (dry_run or plan):
        return _pruned(listed, read_at, host, others)
    unknown = f"Plan {plan!r} is not kept here any more. " if plan else ""
    frees = readable_size(sum(item.size for item in listed))
    if not listed:
        nothing = f"{unknown}Nothing stopped matches, so there is nothing to remove."
        return PrunePlan(note=nothing, containers=[], frees=frees, **drop_none(left_alone=others or None))
    made = _plans.keep("container", where, read_at or datetime.now(UTC), listed)
    note = f'Nothing has been removed. To remove what is listed, call prune with `plan` "{made.id}".'
    if unknown:
        note = f"{unknown}This is a new one, of what matches this call. {note}"
    return PrunePlan(
        plan=made.id,
        note=note,
        containers=_planned(entries[:_PLAN_SHOWN], backend.container_list(None, host=host)),
        **drop_none(not_shown=max(len(listed) - _PLAN_SHOWN, 0) or None, left_alone=others or None),
        frees=frees,
    )


register(
    Tool(
        name="container_write",
        title="Change containers",
        about="Make, run, change and remove containers, and run commands in them.  To only read about them, or a "
        "file in one, use `container`.  Each result gives the state it left the container in, checked a second after "
        "any start, so there is no need to look again.  `exec`, and `run` with `wait`, give the command's output "
        "instead, as an error if its exit code is not 0.  What takes long gives a `job`, whose outcome `wait` of `job` "
        "gives.  `download` and `export` give a `file` to pass on, never the contents.",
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
            "download": _download,
            "upload": _upload,
            "export": _export,
            "remove": _remove,
            "prune": _prune,
        },
        target="container",
        not_found='Use action "list" of `container` for the containers there are.',
        without={"files": {", for the `file` tool to read": ""}},
    )
)
