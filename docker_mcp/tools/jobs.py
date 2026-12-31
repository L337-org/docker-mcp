"""The `job` tool, which waits for what takes long, and `job_write`, which cancels it."""

import functools
import inspect
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field

from docker_mcp import _hosts
from docker_mcp._actions import Match, Regex, Tool, action, names
from docker_mcp._call import still_running
from docker_mcp._jobs import JOBS, STOPPING, Job
from docker_mcp._list import Project
from docker_mcp._output import Result, Rows, StillRunning
from docker_mcp._words import lasting, written
from docker_mcp.backend import waits as backend
from docker_mcp.backend._utils import drop_none
from docker_mcp.exceptions import ConditionLostError, JobFailedError, ToolInputError
from docker_mcp.objects.containers import state_in_words
from docker_mcp.server import DISABLED_DOMAINS, register

_Reference = Annotated[str, Field(description="The `job` that a result gave, or a task's ID")]
_DEFAULT_SECONDS = 600


class JobRow(TypedDict):  # noqa: DOC601,DOC603
    """An operation that outlasted its call."""

    job: str
    host: NotRequired[str]
    what: str
    status: Annotated[str, Field(description="`running`, `stopping`, `finished`, `failed` or `cancelled`")]
    started_at: str
    lasted: str
    left: NotRequired[Annotated[str, Field(description="What state cancelling it left, or why it could not be")]]


class JobList(Rows):  # noqa: DOC601,DOC603
    """The operations."""

    jobs: Annotated[list[JobRow], Field(description="The last started first")]


class Waited(Result):  # noqa: DOC601,DOC603
    """Whether what was waited for has happened."""

    met: bool
    status: str
    exit_code: NotRequired[int]
    line: NotRequired[Annotated[str, Field(description="The last that matched")]]
    parts: NotRequired[Annotated[dict[str, str], Field(description="Each container or service, and how it is")]]


Outcome = Annotated[dict[str, Any], Field(description="For `job`: what its own call would have given")]


def _row(job: Job) -> JobRow:
    return JobRow(
        job=job.ref,
        what=f"{job.action} {job.what}".strip(),
        status=job.status,
        started_at=written(datetime.fromtimestamp(job.started_at, UTC)) or "",
        lasted=lasting(job.lasted),
        **drop_none(host=job.host if _hosts.is_multi() else None, left=job.left),
    )


@action(rows="jobs")
def _list() -> JobList:  # noqa: DOC201
    """the operations this server is running or lately ran that outlasted their call."""
    return JobList(jobs=[_row(job) for job in JOBS.all()])


# --- waiting -----------------------------------------------------------------------------------------


def _outcome(ref: str, seconds: float, job: Job) -> dict[str, Any] | StillRunning:
    awaited = JOBS.find(ref)
    job.about(awaited.subject, f"for {awaited.action} {awaited.what}")
    if awaited.task_id and not awaited.ended and job.for_tasks:
        # Waiting would only start another task, to give the same outcome again.  The words are close to those Claude
        # Code has for a call that became a task, so that an agent takes this for the same thing.
        # What it has written is given only for a look, as new lines each time are a reason to go on asking.
        found = still_running(awaited, [] if seconds else awaited.lines_so_far())
        found["status"] = (
            f"{'It has been told to stop.  ' if awaited.stopping.is_set() else ''}This wait is in the background as "
            f"asynchronous task {awaited.task_id} and keeps running on the server; you'll receive a notification with "
            "the result when it completes, and you can keep working in the meantime.  To stop the operation, use "
            "`cancel` of `job_write`."
        )
        return found
    if not awaited.wait(job.at_most(seconds), job.stopping):
        return still_running(awaited, awaited.lines_so_far())
    if awaited.failure is not None:
        raise JobFailedError(awaited.failure)
    return awaited.answer


def _container_is(found: dict[str, Any]) -> str:
    if found["status_code"] is not None:
        return f"exited ({found['status_code']})"
    if found["timed_out"] and not found["status"]:
        return "still there" if found["until"] == "removed" else "still running"
    health = f", {found['health']}" if found["health"] else ""
    return f"{found['status']}{health}" if found["status"] else ""


def _part(row: dict[str, Any]) -> str:
    if "status" in row:
        state = {"Status": row["status"], "ExitCode": row["exit_code"]}
        return f"{state_in_words({'State': state})}{', ' + row['health'] if row['health'] else ''}"
    if "running_tasks" not in row:
        return "still there"
    update = f", update {row['update_state'].replace('_', ' ')}" if row["update_state"] else ""
    failed = f", {row['failed_tasks']} failed" if row["failed_tasks"] else ""
    return f"{row['running_tasks']} of {row['desired_tasks']} running{failed}{update}"


def _how_it_is(kind: str, found: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """How what was waited for was at the end.

    Args:
        kind: what it is
        found: its last reading

    Returns:
        tuple: that in words, and how each part of it is where it has several
    """
    if kind == "container":
        return _container_is(found), {}
    if kind == "node":
        return f"{found['state']}, {found['availability']}", {}
    if kind == "service":
        return _part(found), {}
    if kind == "image":
        return "" if found["met"] else "not in its registry", {}
    rows = found["containers"] if kind == "project" else found["services"]
    parts = {row["name" if kind == "project" else "service"]: _part(row) for row in rows}
    return "" if parts else f"nothing of it is there{' any more' if found['met'] else ''}", parts


def _lost(kind: str, name: str, condition: str, now: str, parts: dict[str, str]) -> str:
    if kind == "container" and condition == "healthy" and now == "running":
        return f"{name!r} has no health check, so it cannot be waited for until healthy. It is running."
    how = "; ".join([now, *(f"{part} is {state}" for part, state in parts.items())]).strip("; ")
    why = " `diagnose` of `container` says why." if parts or kind == "container" else ""
    will_not = condition.replace("logged", "log") if condition.startswith("logged") else f"be {condition}"
    return f"{kind} {name!r} will not {will_not}: {how}.{why}"


def _condition(
    host: str | None, job: Job, kind: str, name: str, condition: str, seconds: float, match: str | None, regex: bool
) -> Waited:
    """Wait for something this server need not have started.

    Args:
        host: the host label it is on, or None for the default
        job: the wait itself
        kind: what it is
        name: its name
        condition: how it is to be
        seconds: how long to wait at most
        match: what a line of its log is to contain
        regex: whether that is a regular expression

    Returns:
        Waited: whether it has happened

    Raises:
        ConditionLostError: it no longer can
    """
    said = f"{condition} a line with {match!r}" if condition == "logged" else condition
    job.about(name, f"for {kind} {name} to {'log a line' if condition == 'logged' else f'be {condition}'}")
    ended = backend.wait_until(kind, name, condition, job.at_most(seconds), match, regex, host=host, stop=job.stopping)
    now, parts = _how_it_is(kind, ended.found)
    if not (ended.met or ended.timed_out):
        raise ConditionLostError(_lost(kind, name, said, now, parts))
    after = lasting(ended.waited_seconds).lower()
    if ended.met:
        status = f"{kind} {name!r} {'has' if condition in ('exited', 'converged', 'logged') else 'is'} {said}"
        status += f", after {after}." + (f"  It is {now}." if now and not now.startswith(condition) else "")
    else:
        status = f"Not yet, after {after}." + (f"  It is {now}." if now else "") + "  Call this again to go on waiting."
    return Waited(
        met=ended.met,
        status=status,
        **drop_none(
            exit_code=ended.found.get("status_code"), line=ended.found.get("matched_line"), parts=parts or None
        ),
    )


def _offered[**P, R](wait: Callable[P, R]) -> Callable[P, R]:
    """The wait with what there is to wait for described, leaving out what belongs to the domains that are off.

    Args:
        wait: the action's function

    Returns:
        Callable: the same function, taking no more than it can wait for
    """
    offered, everything = backend.enabled_waits(DISABLED_DOMAINS), backend.enabled_waits(())

    @functools.wraps(wait)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        return wait(*args, **kwargs)

    signature = inspect.signature(wait)
    kept = [each for name, each in signature.parameters.items() if name not in everything.keys() - offered.keys()]
    conditions: Any = Literal[tuple(dict.fromkeys(condition for some in offered.values() for condition in some))]
    note = "; ".join(f"for `{kind}`: {', '.join(some)}" for kind, some in offered.items())
    said = Annotated[conditions | None, Field(description=f"{note}.  `logged` is a line with `match`")]
    kept = [each.replace(annotation=said) if each.name == "condition" else each for each in kept]
    vars(run)["__signature__"] = signature.replace(parameters=kept)
    return run


@action(rows="lines", in_time_order=True, waits=True, follows="job")
@_offered
def _wait(  # noqa: DOC101,DOC103,DOC201,DOC501,DOC503
    host: str | None,
    own: Job,
    job: _Reference | None = None,
    container: Annotated[str | None, Field(description="Name or ID")] = None,
    project: Project = None,
    service: Annotated[str | None, Field(description="Swarm service")] = None,
    stack: Annotated[str | None, Field(description="Swarm stack")] = None,
    node: Annotated[str | None, Field(description="Swarm node")] = None,
    image: Annotated[str | None, Field(description="With a tag, in its registry")] = None,
    condition: backend.Condition | None = None,
    match: Match = None,
    regex: Regex = False,
    timeout_seconds: Annotated[
        float, Field(ge=0, description="The most to wait; a call may return sooner, saying it is not over")
    ] = _DEFAULT_SECONDS,
) -> Waited | StillRunning | Outcome:
    """
    waits for one thing.  For a `job`, gives its outcome, or an error if it failed.  For anything else, give its name
    and a `condition`; it is an error if that can no longer happen.  A call lasts at most 50 seconds, then says that it
    is not over, and can be made again.
    """
    things = {
        "container": container,
        "project": project,
        "service": service,
        "stack": stack,
        "node": node,
        "image": image,
    }
    given = {kind: name for kind, name in things.items() if name}
    if len(given) + bool(job) != 1:
        raise ToolInputError(f"give one thing to wait for: {names(['job', *backend.enabled_waits(DISABLED_DOMAINS)])}.")
    if job:
        if condition:
            raise ToolInputError("a `job` is waited for until it has ended, so leave out `condition`.")
        return _outcome(job, timeout_seconds, own)
    [(kind, name)] = given.items()
    conditions = backend.enabled_waits(DISABLED_DOMAINS)[kind]
    if condition is None and len(conditions) > 1:
        raise ToolInputError(f"say what to wait for with `condition`: {names(conditions)}.")
    wanted = condition or next(iter(conditions))
    if (wanted == "logged") != bool(match):
        raise ToolInputError("`match` is what the line is to contain, so it goes with `condition` `logged` alone.")
    return _condition(host, own, kind, name, wanted, timeout_seconds, match, regex)


register(
    Tool(
        name="job",
        title="Wait for operations",
        about="Wait for a long operation to end, or for a container, service or anything else to be as you need it, "
        "instead of checking again and again.  An operation that is not over in a few seconds gives you its `job`.  "
        "One that your client runs as a background task reports by itself, so it needs no `wait`.",
        actions={
            "wait": _wait,
            "list": _list,
        },
        to_change="To cancel one, use `job_write`.",
    )
)


# --- job_write ---------------------------------------------------------------------------------------


class Cancelled(Result, JobRow):  # noqa: DOC601,DOC603
    """An operation that was told to stop."""

    note: NotRequired[str]


@action()
def _cancel(job: _Reference) -> Cancelled:  # noqa: DOC101,DOC103,DOC201
    """
    asks an operation to end, then forces it, and says what state that left.  A command from `exec` ends with everything
    it started, and its container runs on.  For `run`, the container is stopped, and removed if the run had
    `auto_remove`.  It is an error if the operation had already ended or cannot be stopped.
    """
    found = JOBS.find(job)
    found.cancel()
    row = Cancelled(**_row(found))
    if found.status == STOPPING:
        row["note"] = "It has been told to stop but has not yet: `wait` of `job` says when it has."
    return row


register(
    Tool(
        name="job_write",
        title="Cancel operations",
        about="Cancel an operation that is still running.  To wait for one, or see which there are, use `job`.",
        actions={"cancel": _cancel},
        target="job",
    )
)
