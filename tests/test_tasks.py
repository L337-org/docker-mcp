"""The protocol's tasks: what a client that supports them gets of a call that takes long, and one that does not."""

import threading

import anyio
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from docker_mcp import _call
from docker_mcp._actions import Tool, action
from docker_mcp._jobs import JOBS, Job
from docker_mcp._output import Result, Rows
from docker_mcp._tasks import ASKED, Asked, hand_over
from docker_mcp.exceptions import OperationCancelledError
from docker_mcp.redaction import settings
from docker_mcp.redaction.wire import redact_arrival
from docker_mcp.server import mcp
from docker_mcp.tools import jobs as tool
from tests.tasks_client import TASKS, CancelledTaskError, Task, TasksClient, TaskState, about, call_with_tasks
from tests.test_container_tool import daemon  # noqa: F401 - a fixture
from tests.test_job_tool import Command


@pytest.fixture(autouse=True)
def _soon(monkeypatch):
    monkeypatch.setattr(_call, "TASK_AFTER_SECONDS", 0.6)
    monkeypatch.setattr(_call, "REFERENCE_AFTER_SECONDS", 0.6)


EXEC = {"action": "exec", "container": "web", "command": ["sh", "-c", "work"]}


def _only(group):
    """The one error inside the groups that task groups wrap it in."""
    while isinstance(group, BaseExceptionGroup):
        [group] = group.exceptions
    return group


def test_a_quick_call_is_answered_without_a_task(daemon):  # noqa: F811
    client = TasksClient()
    result = call_with_tasks("container_write", client, **EXEC)
    assert result.structured_content is not None
    assert result.structured_content["lines"] == ["ready", "stderr: careful"]
    assert client.seen == []


@pytest.mark.parametrize("exit_code", [0, 3])
def test_a_slow_one_becomes_a_task_with_the_outcome_a_reference_gives(daemon, ask, exit_code):  # noqa: F811
    command, client = Command(daemon, exit_code=exit_code), TasksClient()
    threading.Timer(1.2, command.over.set).start()
    by_task = call_with_tasks("container_write", client, **EXEC)
    [task] = client.seen
    job = JOBS.of_task(task.task_id)
    assert job is not None
    ref = job.ref
    assert (task.status, task.ttl_ms, task.poll_interval_ms) == ("working", None, 2000)
    assert task.status_message == f"exec in web: sh -c work (job {ref})"
    # A command that failed is an outcome like any other, and not a fault of the protocol's.
    assert client.states[-1].status == "completed"
    assert (client.states[-1].ttl_ms or 0) > 3_600_000
    assert by_task.is_error is bool(exit_code)
    # The `job` tool says the same of it.
    by_reference = ask("job", action="wait", job=ref)
    assert by_reference.structured_content == by_task.structured_content
    said = [result.model_dump()["content"][0]["text"] for result in (by_reference, by_task)]
    assert said[0].replace(" tool job:", " tool container_write:") == said[1]


def test_the_same_server_gives_a_reference_to_a_client_that_has_no_tasks(daemon, ask):  # noqa: F811
    command = Command(daemon)
    assert "job" in ask("container_write", **EXEC).structured_content
    command.over.set()


def test_cancelling_a_task_stops_the_operation_and_says_what_that_left(daemon):  # noqa: F811
    command, client = Command(daemon), TasksClient(cancel=True)
    with pytest.raises(BaseExceptionGroup) as raised:
        call_with_tasks("container_write", client, **EXEC)
    error = _only(raised.value)
    assert isinstance(error, CancelledTaskError)
    assert "the command and all it started in 'web' were stopped" in str(error)
    assert command.signals == ["TERM"]
    assert client.states[-1].result is None


def test_a_wait_becomes_a_task_too_and_may_take_as_long_as_it_was_given(daemon, monkeypatch):  # noqa: F811
    given = []

    def waits_on(*asked, stop, **_):
        given.append(asked[3])
        assert not stop.wait(1.0)
        found = {"met": True, "until": "", "timed_out": False, "status_code": 0, "health": None, "status": None}
        return tool.backend.Wait(True, False, 1.0, found)

    monkeypatch.setattr(tool.backend, "wait_until", waits_on)
    client = TasksClient()
    asked = {"action": "wait", "container": "web", "condition": "exited", "timeout_seconds": 3600}
    result = call_with_tasks("job", client, **asked)
    assert result.structured_content["met"] is True
    assert given == [3600]
    # It changes nothing, so there is nothing for the `job` tool to say of it.
    assert client.seen[0].status_message == "wait for container web to be exited"


# --- the requests about a task -----------------------------------------------------------------------


def _refusal(method, extensions, task_id="nothing"):
    async def run():
        async with Client(mcp, extensions=extensions) as client:
            await about(client.session, method, task_id, TaskState)

    with pytest.raises((MCPError, BaseExceptionGroup)) as raised:
        anyio.run(run)
    error = _only(raised.value)
    assert isinstance(error, MCPError)
    return error


@pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "tasks/update"])
def test_a_task_there_is_not_and_a_client_without_tasks_are_refused_as_the_protocol_says(method):
    unknown = _refusal(method, [TasksClient()])
    assert (unknown.code, unknown.message) == (-32602, "Failed to retrieve task: Task not found")
    unsupported = _refusal(method, [])
    assert unsupported.code == -32021
    assert unsupported.data == {"requiredCapabilities": {"extensions": {TASKS: {}}}}


@pytest.mark.parametrize("by", ["ref", "task_id"])
def test_waiting_for_what_is_a_task_already_says_so_at_once_and_starts_no_other(daemon, ask, by):  # noqa: F811
    command, answers = Command(daemon), []

    async def run():
        client = TasksClient()
        async with Client(mcp, extensions=[client]) as session, anyio.create_task_group() as group:
            group.start_soon(session.call_tool, "container_write", EXEC)
            while not client.seen:
                await anyio.sleep(0.05)
            job = JOBS.of_task(client.seen[0].task_id)
            assert job is not None
            waited = await session.call_tool("job", {"action": "wait", "job": getattr(job, by)})
            looked = await session.call_tool("job", {"action": "wait", "job": getattr(job, by), "timeout_seconds": 0})
            assert len(client.seen) == 1
            answers.append((job, waited.structured_content, looked.structured_content))
            command.over.set()

    anyio.run(run)
    [(job, waited, looked)] = answers
    assert waited["job"] == job.ref
    # What it wrote so far is only for one who asks how it is, and not for one who would wait.
    assert "lines" not in waited
    assert looked == waited | {"lines": ["begun"]}
    # It names the task there is, and claims no other.
    assert waited["status"].startswith(f"This wait is in the background as asynchronous task {job.task_id} and keeps")
    # Once it has ended there is an outcome to give, to whoever asks.
    assert ask("job", action="wait", job=getattr(job, by)).structured_content["exit_code"] == 0


def test_a_tasks_id_is_not_taken_for_a_credential(monkeypatch):
    monkeypatch.setattr(settings, "_global", True)
    for _ in range(100):
        job = Job("j000000-1", "container_write", "exec")
        hand_over(job, Asked())
        said = {"status": f"in the background as asynchronous task {job.task_id} and keeps running on the server"}
        assert redact_arrival(said, None) == said


def test_a_client_without_tasks_can_wait_for_one(daemon, ask):  # noqa: F811
    command, asked = Command(daemon), Asked()

    async def begin():
        token = ASKED.set(asked)
        try:
            await mcp.call_tool("container_write", EXEC)
        finally:
            ASKED.reset(token)

    anyio.run(begin)
    assert asked.job is not None
    threading.Timer(0.5, command.over.set).start()
    assert ask("job", action="wait", job=asked.job.task_id).structured_content["exit_code"] == 0


def test_a_task_can_be_cancelled_by_its_id(daemon, ask):  # noqa: F811
    command, asked = Command(daemon), Asked()

    async def begin():
        token = ASKED.set(asked)
        try:
            await mcp.call_tool("container_write", EXEC)
        finally:
            ASKED.reset(token)

    anyio.run(begin)
    assert asked.job is not None
    row = ask("job_write", action="cancel", job=asked.job.task_id).structured_content
    assert (row["job"], row["status"]) == (asked.job.ref, "cancelled")
    assert command.signals == ["TERM"]


def test_a_jobs_reference_is_not_a_tasks_id(daemon, ask):  # noqa: F811
    """A reference can be guessed from another, and whoever has a task's ID may read its outcome."""
    command = Command(daemon)
    ref = ask("container_write", **EXEC).structured_content["job"]
    assert _refusal("tasks/get", [TasksClient()], ref).code == -32602
    command.over.set()


def test_the_server_says_that_it_supports_tasks():
    async def run():
        async with Client(mcp) as client:
            return client.server_capabilities

    capabilities = anyio.run(run)
    assert TASKS in (capabilities.extensions or {})


def test_a_task_is_written_as_the_specification_has_it():
    given = {
        "resultType": "task",
        "taskId": "t",
        "status": "working",
        "createdAt": "2026-01-02T03:04:05Z",
        "lastUpdatedAt": "2026-01-02T03:04:05Z",
        "ttlMs": None,
    }
    assert Task.model_validate(given).task_id == "t"


# --- a tool added later -------------------------------------------------------------------------------


class _Pulled(Result):
    image: str


@action()
def _pull(job: Job, image: str) -> _Pulled:
    """Pulls an image, knowing nothing of tasks or references."""
    job.about(image, f"of {image}")
    if job.stopping.wait(1.0 if image == "slow" else 0):
        raise OperationCancelledError("what was pulled of it is kept.")
    return _Pulled(image=image)


@pytest.fixture
def later():
    """The way to a tool that does not exist yet, whose action says only what it does and how it is stopped."""
    return _call.Route(Tool("registry", "", "", {"tags": _pull}))


def test_a_tool_added_later_needs_nothing_of_its_own_for_any_of_this(later, ask):
    async def with_a_reference():
        return await later.call(action="tags", image="slow")

    async def with_a_task():
        token = ASKED.set(asked := Asked())
        try:
            await later.call(action="tags", image="slow")
        finally:
            ASKED.reset(token)
        return asked.job

    async def quickly():
        return await later.call(action="tags", image="quick")

    assert anyio.run(quickly).structured_content == {"image": "quick"}
    ref = anyio.run(with_a_reference).structured_content["job"]
    assert ask("job", action="wait", job=ref).structured_content == {"image": "slow"}
    task = anyio.run(with_a_task)
    assert task is not None and task.task_id
    row = ask("job_write", action="cancel", job=task.ref).structured_content
    assert (row["what"], row["left"]) == ("tags of slow", "what was pulled of it is kept.")


class _Listed(Rows):
    layers: list[dict[str, int]]


@action(rows="layers", largest_first=lambda row: row["size"])
def _measure(job: Job) -> _Listed:
    """Gives rows of another kind than a command's lines."""
    job.stopping.wait(1.0)
    return _Listed(layers=[{"size": size} for size in range(5)])


def test_a_wait_pages_an_outcome_as_its_own_call_would(ask):
    route = _call.Route(Tool("registry", "", "", {"tags": _measure}), keeps_logs=True)
    asked = {"action": "tags", "match": None, "regex": False, "limit": 2, "context": None, "cursor": None}
    ref = anyio.run(lambda: route.call(**asked)).structured_content["job"]
    first = ask("job", action="wait", job=ref).structured_content
    assert first["layers"] == [{"size": 4}, {"size": 3}]
    # It is no command's output, so there is no log of it.
    assert "log" not in first
    rest = ask("job", action="wait", job=ref, cursor=first["next_cursor"]).structured_content
    assert rest["layers"][0] == {"size": 2}


def test_a_wait_ends_with_its_call_and_an_operation_does_not(later, daemon, monkeypatch):  # noqa: F811
    """A client that gives up on a call cannot be told anything, but what changes something may be half done."""
    ended = threading.Event()

    def waits_on(*_, stop, **__):
        if stop.wait(10):
            ended.set()
        raise OperationCancelledError("only the waiting has ended.")

    monkeypatch.setattr(tool.backend, "wait_until", waits_on)

    async def given_up_on(route, **arguments):
        with anyio.move_on_after(0.2):
            await route.call(**arguments)

    from docker_mcp.server import _tool_registry

    waiting = _call.Route(_tool_registry["job"].tool)
    defaults = {name: each.default for name, each in waiting.tool.actions["wait"].takes.items()}
    asked = {"action": "wait", "container": "web", "condition": "exited"}
    anyio.run(lambda: given_up_on(waiting, **(defaults | {"host": None} | asked)))
    assert ended.wait(5)
    anyio.run(lambda: given_up_on(later, action="tags", image="slow"))
    left = JOBS.all()[0]
    assert (left.what, left.status) == ("of slow", "running")
    assert left.wait(5, threading.Event())
    assert left.status == "finished"
