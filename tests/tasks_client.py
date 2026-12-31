"""A client that supports the protocol's tasks extension, for tests: it asks how a task is until it has ended.

Built from the extension's specification (github.com/modelcontextprotocol/ext-tasks, 2026-07-28) and the SDK's own
client, so that what the server sends is parsed as another client would parse it.
"""

from typing import Any, Literal

import anyio
from mcp import Client
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from mcp.types import CallToolResult, Request, RequestParams, Result

from docker_mcp.server import mcp

TASKS = "io.modelcontextprotocol/tasks"


class Task(Result):
    """What a call gives in place of a result."""

    result_type: Literal["task"]
    task_id: str
    status: str
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None


class TaskState(Result):
    """The answer to `tasks/get`."""

    task_id: str
    status: str
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class OfTask(RequestParams):
    """What each request about a task gives."""

    task_id: str


class TaskRequest(Request[OfTask, str]):
    """A request about a task."""

    method: str
    params: OfTask


class CancelledTaskError(Exception):
    """The task ended by being cancelled, so there is no result."""


async def about(session: Any, method: str, task_id: str, result: Any = Result) -> Any:
    """Ask the server about a task."""
    return await session.send_request(TaskRequest(method=method, params=OfTask(task_id=task_id)), result)


class TasksClient(ClientExtension):
    """Supports tasks.  `seen` has each task as the server first gave it, and `states` every answer since."""

    identifier = TASKS

    def __init__(self, *, poll_seconds: float = 0.1, cancel: bool = False) -> None:
        """Say how often to ask, and whether to cancel each task at once."""
        self.seen: list[Task] = []
        self.states: list[TaskState] = []
        self._poll, self._cancel = poll_seconds, cancel

    def claims(self) -> list[ResultClaim[Any]]:
        """The one result shape this adds."""
        return [ResultClaim(result_type="task", model=Task, resolve=self._resolve)]

    async def _resolve(self, task: Task, ctx: ClaimContext) -> CallToolResult:
        self.seen.append(task)
        if self._cancel:
            await about(ctx.session, "tasks/cancel", task.task_id)
        while True:
            state = await about(ctx.session, "tasks/get", task.task_id, TaskState)
            self.states.append(state)
            if state.status == "completed":
                return CallToolResult.model_validate(state.result)
            if state.status == "cancelled":
                raise CancelledTaskError(state.status_message)
            assert state.status == "working"
            await anyio.sleep(self._poll)


def call_with_tasks(tool: str, extension: TasksClient, **arguments: Any) -> CallToolResult:
    """Call a tool as a client that supports tasks does."""

    async def run() -> CallToolResult:
        async with Client(mcp, extensions=[extension]) as client:
            return await client.call_tool(tool, arguments)

    return anyio.run(run)
