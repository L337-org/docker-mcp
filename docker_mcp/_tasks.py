"""The protocol's tasks extension: a call that takes long becomes a task, for a client that supports them.

A client says on each call whether it does.  Where it does, `docker_mcp/_call.py` hands over a job that is still
running, and the client is sent a task in place of a result.  It then asks here how the task is, until the answer to
that has the result the call would have had.

https://github.com/modelcontextprotocol/ext-tasks, revision 2026-07-28.
"""

import secrets
from collections.abc import Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, RequestParams
from mcp_types import INVALID_PARAMS
from mcp_types.jsonrpc import MISSING_REQUIRED_CLIENT_CAPABILITY
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from docker_mcp._jobs import CANCELLED, JOBS, KEPT_SECONDS, Job
from docker_mcp._output import as_error
from docker_mcp._words import written

IDENTIFIER = "io.modelcontextprotocol/tasks"
_POLL_MS = 2000


class Asked:
    """What one call's client can be given."""

    def __init__(self) -> None:
        """Begin with nothing handed over."""
        self.job: Job | None = None


# Set while a call is made for a client that supports tasks.  The call puts its job in it to have it become one.
ASKED: ContextVar[Asked | None] = ContextVar("asked", default=None)


def outcome(job: Job) -> CallToolResult:
    """What the call would have returned, had it waited.

    Args:
        job: a job that has ended

    Returns:
        CallToolResult: its result, or its failure in the words the SDK gives one
    """
    if job.failure is None:
        return job.result
    return as_error(f"Error executing tool {job.tool}: {job.failure}")


def _message(job: Job) -> str:
    said = f"{job.action} {job.what}".strip()
    # The reference finds it with the `job` tool too, and says more once a restarted server has forgotten the task.
    named = said if job.waits else f"{said} (job {job.ref})"
    return f"{named}: {job.left}" if job.left else named


def _described(job: Job) -> dict[str, Any]:
    status = "working"
    if job.ended:
        # A command that failed is a completed task whose result says so: `failed` is for faults of the protocol.
        status = "cancelled" if job.status == CANCELLED else "completed"
    started = datetime.fromtimestamp(job.started_at, UTC)
    changed = datetime.fromtimestamp(job.ended_at or job.started_at, UTC)
    return {
        "taskId": job.task_id,
        "status": status,
        "statusMessage": _message(job),
        "createdAt": written(started),
        "lastUpdatedAt": written(changed),
        # Counted from its creation, and only known once it has ended.
        "ttlMs": int((job.lasted + KEPT_SECONDS) * 1000) if job.ended else None,
        "pollIntervalMs": _POLL_MS,
    }


class _OfTask(RequestParams):
    task_id: str


def _supports_tasks(ctx: Any) -> bool:
    capabilities = ctx.session.client_capabilities
    declared = capabilities is not None and IDENTIFIER in (capabilities.extensions or {})
    return declared and ctx.protocol_version in MODERN_PROTOCOL_VERSIONS


def _task(ctx: Any, params: _OfTask) -> Job:
    if not _supports_tasks(ctx):
        raise MCPError(
            MISSING_REQUIRED_CLIENT_CAPABILITY,
            f"This needs the client to support {IDENTIFIER}.",
            {"requiredCapabilities": {"extensions": {IDENTIFIER: {}}}},
        )
    job = JOBS.of_task(params.task_id)
    if job is None:
        raise MCPError(INVALID_PARAMS, "Failed to retrieve task: Task not found")
    return job


async def _get(ctx: Any, params: _OfTask) -> dict[str, Any]:
    job = _task(ctx, params)
    found = _described(job)
    if found["status"] == "completed":
        found["result"] = outcome(job).model_dump(mode="json", by_alias=True, exclude_none=True)
    return found


async def _cancel(ctx: Any, params: _OfTask) -> dict[str, Any]:
    # Only told to stop: the client sees how that went when it next asks.
    _task(ctx, params).stopping.set()
    return {}


async def _update(ctx: Any, params: _OfTask) -> dict[str, Any]:
    # It answers questions a task asks, and none here does.
    _task(ctx, params)
    return {}


class Tasks(Extension):
    """Offers tasks to the clients that support them.

    Attributes:
        identifier: the name the protocol has for the extension.
    """

    identifier = IDENTIFIER

    def methods(self) -> Sequence[MethodBinding]:
        """The requests a client makes about a task.

        Returns:
            Sequence: each, and what answers it
        """
        modern = frozenset(MODERN_PROTOCOL_VERSIONS)
        return [
            MethodBinding(f"tasks/{name}", _OfTask, answer, modern)
            for name, answer in (("get", _get), ("cancel", _cancel), ("update", _update))
        ]

    async def intercept_tool_call(self, params: CallToolRequestParams, ctx: Any, call_next: Any) -> Any:
        """Make the call, and turn it into a task if it is taking long.

        Args:
            params: the call
            ctx: the request's context
            call_next: runs the call

        Returns:
            Any: the call's result, or a task
        """
        if not _supports_tasks(ctx):
            return await call_next(ctx)
        asked = Asked()
        token = ASKED.set(asked)
        try:
            result = await call_next(ctx)
        finally:
            ASKED.reset(token)
        return result if asked.job is None else {"resultType": "task", **_described(asked.job)}


def hand_over(job: Job, asked: Asked) -> None:
    """Have a call that is still being made become a task.

    Args:
        job: what is still running
        asked: the call's own
    """
    # Whoever has it can read the outcome, so it is not to be guessed.  In hexadecimal, as redaction takes most random
    # text of more kinds of character for a credential.
    job.task_id = secrets.token_hex(24)
    asked.job = job
