"""One call, from its checked arguments to its finished result.  Every tool's calls come through here.

`Route` reads top to bottom: each host asked for is read, by `_on_host`; the answers are joined, searched and paged;
and the result is checked and written.  Nothing about hosts, redaction, failures, paging or format is in a tool.
"""

import functools
import logging
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from docker_mcp import _hosts
from docker_mcp._actions import HOST, ROW_PARAMETERS, Tool, shown, targets
from docker_mcp._failures import ANTICIPATED, explain
from docker_mcp._operations import guard
from docker_mcp._output import Shapes, tidy
from docker_mcp._rows import joined, page
from docker_mcp._together import NEVER_TOLERATED, together
from docker_mcp.backend._results import call_identity, next_rows
from docker_mcp.redaction import wire

logger = logging.getLogger(__name__)


class _NotRedactedError(ToolError):
    """A call that could not be redacted, which fails for every host it was made on."""


class Route:
    """The way every call to one tool goes."""

    def __init__(self, tool: Tool, *, command_line: bool = False) -> None:
        """Prepare what every call needs.

        Args:
            tool: the tool
            command_line: its actions put their arguments on the docker CLI's command line
        """
        self.tool = tool
        self._command_line = command_line
        self._shapes = Shapes(tool)

    def __call__(self, **arguments: Any) -> CallToolResult:  # noqa: DOC503 - raised outside the handler
        """Make a call.

        Args:
            **arguments: the call's arguments, already checked, with every default filled in

        Returns:
            CallToolResult: what the client receives

        Raises:
            ToolError: the call failed; the message says what was being done, why it failed and what to do next
        """
        name, host = arguments.pop("action"), arguments.pop(HOST, None)
        action = self.tool.actions[name]
        shared = {key: arguments.get(key) for key in ROW_PARAMETERS} if action.rows else {}
        own = {key: value for key, value in arguments.items() if key in action.takes}
        labels: list[Any] = targets(host) if self.tool.takes_host else [None]

        def identity(*of: str | None) -> str:
            return call_identity(self.tool.name, {"action": name, **own, **shared, HOST: of})

        def read(label: str | None) -> dict[str, Any]:
            # A host left out stays left out, so the guard can refuse a change that does not name one.
            answer = tidy(self._on_host(name, own, label if host is not None else None))
            return {HOST: label, **answer} if label is not None and _hosts.is_multi() else answer

        try:
            if (cursor := shared.get("cursor")) is not None:
                return self._later_page(name, labels, identity(*labels), cursor)
            if len(labels) == 1:
                return self._shapes.finish(name, page(action, read(labels[0]), shared, identity(*labels)))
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

    def _on_host(self, name: str, arguments: dict[str, Any], host: str | None) -> dict[str, Any]:
        """Run an action on one host: guarded, its arguments prepared, its answer redacted and any failure worded.

        Args:
            name: the action
            arguments: the ones its function takes
            host: the host label, or None when the call named none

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
            return wire.redact_answer(operation, action.run(**arguments), host)
        except Exception as exc:
            # What is missing may be something else the call names, such as the image of a container to run.
            missing = target and str(target) in str(exc)
            message = _worded(doing, exc, self.tool.not_found if missing else "")
            not_redacted = isinstance(exc, NEVER_TOLERATED)
        # Outside the handler, so the cause, whose text is not redacted, is not chained to this one.
        message = wire.redact_message(operation, message, host)
        if not_redacted:
            raise _NotRedactedError(message)
        raise ToolError(message)

    def _later_page(self, name: str, labels: list[Any], identity: str, cursor: str) -> CallToolResult:
        rows = self.tool.actions[name].rows or ""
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


def _worded(doing: str, exc: Exception, not_found: str = "") -> str:
    """A failure for the client: what was being done, why it failed and what to do next.

    Args:
        doing: what was being done
        exc: the failure
        not_found: what to do when Docker has no such object

    Returns:
        str: the message, not yet redacted
    """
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
