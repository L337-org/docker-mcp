"""One call, from its checked arguments to its finished result.  Every tool's calls come through here.

`Route` reads top to bottom: each host asked for is read, by `_on_host`; the answers are joined, searched and paged;
and the result is checked and written.  Nothing about hosts, redaction, failures, paging or format is in a tool.

Nor is anything about how long a call may take.  `Route.call` runs an action that can take long as a job, gives its
outcome if that is quick, and otherwise a task or a reference, whichever this call's client can use.
"""

import contextlib
import functools
import logging
from typing import Any

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from docker_mcp import _hosts
from docker_mcp._actions import HOST, ROW_PARAMETERS, Action, Tool, shown, targets
from docker_mcp._failures import ANTICIPATED, explain
from docker_mcp._jobs import JOBS, Job
from docker_mcp._logs import last_lines
from docker_mcp._operations import guard
from docker_mcp._output import Shapes, StillRunning, tidy
from docker_mcp._rows import joined, page
from docker_mcp._tasks import ASKED, hand_over
from docker_mcp._together import NEVER_TOLERATED, together
from docker_mcp._words import lasting
from docker_mcp.backend import files
from docker_mcp.backend._results import call_identity, next_rows
from docker_mcp.exceptions import CommandFailedError, JobFailedError, OperationCancelledError, ToolInputError
from docker_mcp.redaction import wire

logger = logging.getLogger(__name__)

# How long a call waits before it becomes a task, which costs the client nothing.
TASK_AFTER_SECONDS = 2.0
# How long it waits before it gives a reference, which costs the client another call.
REFERENCE_AFTER_SECONDS = 10.0
# The longest that a wait holds up a call.  Some clients give up on one after a minute, and then lose its answer.
MOST_SECONDS = 50.0
# How much longer one may take to say that it is not over: one read of Docker's may be under way.
_LATE_SECONDS = 8.0
# How much of what a command wrote is given with an error, and before it has ended.
_ERROR_LINES = 200
_ERROR_CHARS = 10_000
_LINES_SO_FAR = 20
_CHARS_SO_FAR = 2_000


class _NotRedactedError(ToolError):
    """A call that could not be redacted, which fails for every host it was made on."""


class Route:
    """The way every call to one tool goes."""

    def __init__(self, tool: Tool, *, command_line: bool = False, keeps_logs: bool = False) -> None:
        """Prepare what every call needs.

        Args:
            tool: the tool
            command_line: its actions put their arguments on the docker CLI's command line
            keeps_logs: a command's output is saved when a result leaves some of it out, as there is a tool to read it
        """
        self.tool = tool
        self._command_line = command_line
        self._keeps_logs = keeps_logs
        self._shapes = Shapes(tool)

    async def call(self, **arguments: Any) -> CallToolResult:
        """Make a call for a client, without holding it up for long.

        Args:
            **arguments: the call's arguments, already checked, with every default filled in

        Returns:
            CallToolResult: the result, or how to get it later.  For a client that supports tasks its place is taken
                by a task

        Raises:
            ToolError: the call failed, or there are too many running already
        """
        name = arguments["action"]
        action = self.tool.actions[name]
        # A later page is of what was kept of an earlier call.
        if action.takes_job is None or arguments.get("cursor") is not None:
            return await anyio.to_thread.run_sync(functools.partial(self, **arguments))
        asked = ASKED.get()
        bound = MOST_SECONDS if action.waits and asked is None else None
        # Waiting for another job keeps no host busy.
        on = None if action.follows and arguments.get(action.follows) else _hosts.resolve(arguments.get(HOST))
        try:
            job = JOBS.new(
                self.tool.name,
                name,
                on.label if on else None,
                over_ssh=on is not None and on.is_ssh,
                waits=action.waits,
                most_seconds=bound,
            )
        except ToolInputError as exc:
            refusal = str(exc)
        else:
            return await self._carried(job, arguments, asked)
        raise ToolError(f"`{self.tool.name}` {name} was not run: {refusal}")

    async def _carried(self, job: Job, arguments: dict[str, Any], asked: Any) -> CallToolResult:
        done, token = anyio.Event(), anyio.lowlevel.current_token()

        def work() -> None:
            try:
                job.result = self._make(dict(arguments), job)
            except Exception as exc:  # noqa: BLE001 - in a thread of its own, so nobody else would hear of it
                job.failure = str(exc) if isinstance(exc, ToolError) else _worded(f"`{job.tool}` {job.action}", exc)

        def ended() -> None:
            # The server may have stopped by then.
            with contextlib.suppress(anyio.RunFinishedError):
                anyio.from_thread.run_sync(done.set, token=token)

        job.start(work, ended)
        patience = REFERENCE_AFTER_SECONDS if job.most_seconds is None else job.most_seconds + _LATE_SECONDS
        try:
            with anyio.move_on_after(TASK_AFTER_SECONDS if asked is not None else patience):
                await done.wait()
        except anyio.get_cancelled_exc_class():
            # Nobody is there to be told, so a wait is of no more use.  What changes something is left to finish: it
            # may be half done, and `list` of `job` has it.
            if job.waits:
                job.stopping.set()
            raise
        if job.ended:
            JOBS.forget(job)
            if job.failure is not None:
                raise ToolError(job.failure)
            return job.result
        lines: list[str] = []
        if asked is not None:
            hand_over(job, asked)
        elif job.waits:
            job.stopping.set()
            raise ToolError(f"`{job.tool}` {job.action} had no answer from Docker in {patience:g} seconds.")
        else:
            lines = await anyio.to_thread.run_sync(job.lines_so_far)
        return self._shapes.finish(job.action, dict(still_running(job, lines)))

    def __call__(self, **arguments: Any) -> CallToolResult:
        """Make a call, however long it takes.

        Args:
            **arguments: the call's arguments, already checked, with every default filled in

        Returns:
            CallToolResult: what the client receives
        """
        return self._make(arguments, Job("", self.tool.name, arguments["action"]))

    def _make(self, arguments: dict[str, Any], job: Job) -> CallToolResult:  # noqa: DOC503 - outside the handler
        """Make a call.

        Args:
            arguments: the call's arguments, already checked, with every default filled in
            job: what the action is told of itself, if it can take long

        Returns:
            CallToolResult: what the client receives

        Raises:
            ToolError: the call failed; the message says what was being done, why it failed and what to do next
        """
        name, host = arguments.pop("action"), arguments.pop(HOST, None)
        action = self.tool.actions[name]
        shared = {key: arguments.get(key) for key in ROW_PARAMETERS} if action.rows else {}
        own = {key: value for key, value in arguments.items() if key in action.takes}
        labels: list[Any] = [None]
        # Whose outcome this gives: its own, or that of the job it waits for.
        of = job

        def identity(*of: str | None) -> str:
            return call_identity(self.tool.name, {"action": name, **own, **shared, HOST: of})

        def read(label: str | None) -> dict[str, Any]:
            # A host left out stays left out, so the guard can refuse a change that does not name one.
            answer = tidy(self._on_host(name, own, label if host is not None else None, job))
            return {HOST: label, **answer} if label is not None and _hosts.is_multi() else answer

        try:
            if action.follows and own.get(action.follows):
                of = JOBS.find(own[action.follows])
                host = _host_of(of, host)
            labels = targets(host) if self.tool.takes_host else labels
            if (cursor := shared.get("cursor")) is not None:
                return self._later_page(name, labels, identity(*labels), cursor, of.made_by or action)
            if len(labels) == 1:
                answer = read(labels[0])
                job.answer, job.chosen, job.made_by = answer, shared, action
                # What its own call asked for of the output still holds, unless this one asks for something else.
                chosen = of.chosen if of is not job and not any(shared.values()) else shared
                if action.takes_job and "job" in answer:
                    return self._shapes.finish(name, answer)
                # As its own call would have paged it, whatever it is that waited.
                how = of.made_by or action
                found = page(how, answer, chosen or shared, identity(*labels))
                if how.takes_job and how.in_time_order and how.rows in answer:
                    found |= self._log_of(of, answer[how.rows], found[how.rows])
                return self._shapes.finish(name, found)
            answers, failures = together({label: functools.partial(read, label) for label in labels}, (ToolError,))
            # What the other hosts said may have been redacted without the values just forgotten.
            for exc in failures.values():
                if isinstance(exc, _NotRedactedError):
                    raise exc
            reasons = {label: str(exc) for label, exc in failures.items()}
            if not answers:
                raise ToolError("No host could be read. " + " ".join(f"{of}: {why}" for of, why in reasons.items()))
            if self.tool.joins(name) and all(action.rows in answer for answer in answers.values()):
                whole = joined({label: _without_host(answer) for label, answer in answers.items()})
                if reasons:
                    whole["unavailable"] = whole.get("unavailable", {}) | reasons
                return self._shapes.finish(name, page(action, whole, shared, identity(*labels)))
            # Each paged as if its host had been asked alone, so its cursor works in a call that names it alone.
            parts = [
                page(action, answer, shared, identity(label), share=len(answers)) for label, answer in answers.items()
            ]
            return self._shapes.finish(None, {"results": parts} | ({"unavailable": reasons} if reasons else {}))
        except ToolError:
            raise
        except Exception as exc:
            message = _worded(f"`{self.tool.name}` {name}", exc)
        raise ToolError(message)

    def _log_of(self, job: Job, lines: list[str], shown: list[str]) -> dict[str, Any]:
        """All of a command's output, saved where some of it is left out of a result, as Docker keeps none of it.

        Args:
            job: the operation that ran it
            lines: its whole output, redacted
            shown: what the client is given of that

        Returns:
            dict: what the result says of it: nothing where the client has it all
        """
        if shown == lines or not self._keeps_logs:
            return {}
        if job.log is None:
            try:
                job.log = files.save_log(lines, job.subject, f"{job.action}-{job.ref}.log", host=job.host)
            except ANTICIPATED as exc:
                # The command has run, so what there is of its output is not lost for this.
                return {"unavailable": {"log": explain(exc)}}
        return {"log": job.log}

    def _end_of(self, job: Job, lines: list[str]) -> str:
        # An error is one text, so it can carry only so much of what a command wrote.
        if not lines:
            return "It wrote nothing."
        kept = last_lines(lines, _ERROR_LINES, _ERROR_CHARS)
        which = "Its output" if len(kept) == len(lines) else f"The last {len(kept)} of its {len(lines)} lines of output"
        saved = self._log_of(job, lines, kept)
        if "log" in saved:
            which += f" (all of it is in `file` {saved['log']!r})"
        elif saved:
            which += f" (the rest could not be saved: {saved['unavailable']['log']})"
        return "\n".join([f"{which}:", *kept])

    def _on_host(self, name: str, arguments: dict[str, Any], host: str | None, job: Job) -> dict[str, Any]:
        """Run an action on one host: guarded, its arguments prepared, its answer redacted and any failure worded.

        Args:
            name: the action
            arguments: the ones its function takes
            host: the host label, or None when the call named none
            job: what the action is told of itself, if it can take long

        Returns:
            dict: the answer, redacted

        Raises:
            ToolError: it failed
            _NotRedactedError: it failed because its answer could not be redacted
        """
        action, operation = self.tool.actions[name], self.tool.operation(name)
        target = arguments.get(self.tool.target)
        doing = f"`{self.tool.name}` {name}{f' of {shown(str(target))}' if target else ''}"
        if host is not None:
            doing += f" on host {host!r}"
        try:
            # An operation without the parameter reaches no host, so there is none for it to name or to refuse it.
            if HOST in action.takes:
                guard(operation, host)
                arguments = arguments | {HOST: host}
            arguments = wire.prepare(operation, arguments, command_line=self._command_line)
            own_job = {action.takes_job: job} if action.takes_job else {}
            return wire.redact_answer(operation, action.run(**arguments, **own_job), host)
        except Exception as exc:
            # What is missing may be something else the call names, such as the image of a container to run.
            missing = target and str(target) in str(exc)
            message = _worded(doing, exc, self.tool.not_found if missing else "")
            if isinstance(exc, OperationCancelledError):
                job.was_cancelled(wire.redact_message(operation, str(exc), host))
            if isinstance(exc, CommandFailedError | OperationCancelledError) and exc.lines is not None:
                message += f" {self._end_of(job, exc.lines)}"
            not_redacted = isinstance(exc, NEVER_TOLERATED)
        # Outside the handler, so the cause, whose text is not redacted, is not chained to this one.
        message = wire.redact_message(operation, message, host)
        if not_redacted:
            raise _NotRedactedError(message)
        raise ToolError(message)

    def _later_page(self, name: str, labels: list[Any], identity: str, cursor: str, how: Action) -> CallToolResult:
        rows = how.rows or ""
        if len(labels) > 1 and not self.tool.joins(name):
            raise ToolError("Each host's result has its own `next_cursor`: pass it with `host` naming that host alone.")
        found = next_rows(identity, cursor, name=rows)
        # Redacted when it was stored, and again now in case a value has been learnt since.
        if len(labels) == 1:
            return self._shapes.finish(name, wire.redact_arrival(found, labels[0]) if self.tool.takes_host else found)
        found[rows] = [wire.redact_arrival(row, row[HOST]) for row in found[rows]]
        if "unavailable" in found:
            found["unavailable"] = {
                of: wire.redact_arrival(why, of.partition(": ")[0]) for of, why in found["unavailable"].items()
            }
        return self._shapes.finish(name, found)


def still_running(job: Job, lines: list[str]) -> StillRunning:
    """What is said of a job that has not ended.

    Args:
        job: the job
        lines: the last it has written, or none

    Returns:
        StillRunning: its reference, and what to do with it
    """
    how = "Told to stop, and not stopped yet" if job.stopping.is_set() else "Still running"
    found = StillRunning(
        job=job.ref,
        status=f"{how} after {lasting(job.lasted)}.  `wait` of `job` with this gives its outcome, `list` says how "
        "it is without waiting, and `cancel` of `job_write` ends it.",
    )
    if last := last_lines(lines, _LINES_SO_FAR, _CHARS_SO_FAR):
        found["lines"] = last
    return found


def _host_of(job: Job, host: str | None) -> str | None:
    """The host a call about a job is for, which is the job's.

    Args:
        job: the job
        host: the host label the call named, or None

    Returns:
        str or None: the host label, or None where there is only one

    Raises:
        ToolInputError: the call named another
    """
    if host is not None and host != job.host:
        raise ToolInputError(f"{job.ref!r} is on host {job.host!r}, so leave out `host`.")
    return job.host if _hosts.is_multi() else None


def _worded(doing: str, exc: Exception, not_found: str = "") -> str:
    """A failure for the client: what was being done, why it failed and what to do next.

    Args:
        doing: what was being done
        exc: the failure
        not_found: what to do when Docker has no such object

    Returns:
        str: the message, not yet redacted
    """
    if isinstance(exc, JobFailedError):
        # It says already what was being done, by the operation that failed.
        return str(exc)
    if isinstance(exc, OperationCancelledError):
        return f"{doing} was cancelled: {exc}"
    if isinstance(exc, ANTICIPATED):
        return f"{doing} failed: {explain(exc, not_found)}"
    # Nobody anticipated it, so it is a fault here.  Its text stays in the log, redacted, with its traceback.
    logger.error("%s failed unexpectedly", doing, exc_info=exc)
    return (
        f"{doing} failed unexpectedly: {type(exc).__name__}. This may be a fault in docker-mcp-server: tell the user, "
        "whose server log has the details."
    )


def _without_host(answer: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in answer.items() if key != HOST}
