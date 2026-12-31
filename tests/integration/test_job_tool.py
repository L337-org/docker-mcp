"""Operations that outlast their call, and the waits, against a real daemon, and over SSH where a host is given.

Each as both kinds of client have it: one that supports the protocol's tasks, and one that does not.
"""

import time
import uuid

import pytest

from docker_mcp import _call
from docker_mcp.backend.containers import container_inspect, container_remove, container_stop
from tests.integration.conftest import SSH_HOST, start_container
from tests.tasks_client import CancelledTaskError, TasksClient, call_with_tasks

_HOSTS = [
    pytest.param(None, id="local"),
    pytest.param("far", id="ssh", marks=pytest.mark.skipif(SSH_HOST is None, reason="no DOCKER_MCP_TEST_SSH_HOST")),
]
_COUNTS = ["sh", "-c", "for n in 1 2 3 4 5 6; do echo line $n; sleep 1; done; exit 3"]
# Two processes, neither its container's first, so that ending only what Docker started would leave the other.
_LASTS = ["sh", "-c", "echo begun; sleep 7777 & sleep 7778; touch /went-on"]


@pytest.fixture(params=_HOSTS)
def host(request, configure_hosts):
    """No host named, or the one reached over SSH."""
    if request.param:
        configure_hosts(f"near=unix:///var/run/docker.sock, far={SSH_HOST}")
    return request.param


@pytest.fixture(autouse=True)
def _soon(monkeypatch):
    monkeypatch.setattr(_call, "REFERENCE_AFTER_SECONDS", 2.5)


@pytest.fixture
def box(host):
    """A container that does nothing."""
    name = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    start_container(name, ["sleep", "600"], init=True, host=host)
    yield name
    container_remove(name, force=True, host=host)


@pytest.fixture
def call(ask, host):
    def made(tool, action, **arguments):
        if host is not None and "job" not in arguments and action != "list":
            arguments["host"] = host
        return ask(tool, action=action, **arguments)

    return made


@pytest.fixture
def did(call):
    def made(tool, action, **arguments):
        result = call(tool, action, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return made


@pytest.fixture
def running(did):
    """The commands of a container's processes."""

    def read(name):
        return [str(process) for process in did("container", "top", container=name)["processes"]]

    return read


def test_a_slow_command_is_collected_later_with_all_it_wrote(box, did, call):
    begun = did("container_write", "exec", container=box, command=_COUNTS)
    assert begun["lines"][:2] == ["line 1", "line 2"]
    assert did("job", "wait", job=begun["job"], timeout_seconds=0)["job"] == begun["job"]
    ended = call("job", "wait", job=begun["job"])
    assert ended.is_error
    text = ended.content[0].text
    assert "exit code 3; the container is running. Its output:\nline 1\n" in text
    assert text.endswith("line 6")


def test_cancelling_a_command_ends_all_it_started_and_not_its_container(box, did, running):
    ref = did("container_write", "exec", container=box, command=_LASTS)["job"]
    assert sum("777" in process for process in running(box)) >= 2
    row = did("job_write", "cancel", job=ref)
    assert (row["status"], row["left"]) == ("cancelled", f"the command and all it started in {box!r} were stopped.")
    assert not any("777" in process for process in running(box))
    # Nor did the shell go on to what came next.
    assert "went-on" not in str(did("container", "diff", container=box))


def test_cancelling_a_run_stops_its_container_and_removes_it_if_asked(did, host):
    name = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    asked = {"image": "alpine:3", "command": ["sleep", "600"], "name": name, "extra_kwargs": {"init": True}}
    try:
        ref = did("container_write", "run", wait=True, auto_remove=True, **asked)["job"]
        assert did("job_write", "cancel", job=ref)["left"] == "the container was stopped, and it was removed."
        ref = did("container_write", "run", wait=True, **asked)["job"]
        assert "it is still there, as" in did("job_write", "cancel", job=ref)["left"]
        assert container_inspect(name, host=host)["State"]["Status"] == "exited"
    finally:
        container_remove(name, force=True, host=host)


def test_a_client_with_tasks_gets_the_same_outcome_and_can_cancel(box, host, running):
    where = {} if host is None else {"host": host}
    client = TasksClient()
    result = call_with_tasks("container_write", client, action="exec", container=box, command=_COUNTS, **where)
    assert result.is_error and len(client.seen) == 1
    assert client.states[-1].status == "completed"
    assert str(result.model_dump()["content"][0]["text"]).endswith("line 6")
    client = TasksClient(cancel=True)
    with pytest.raises(BaseExceptionGroup) as raised:
        call_with_tasks("container_write", client, action="exec", container=box, command=_LASTS, **where)
    assert raised.group_contains(CancelledTaskError, match="and all it started")
    assert not any("777" in process for process in running(box))


def test_each_wait_for_a_container(did, call, host):
    name = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    # Healthy a second after it starts.
    check = {"test": ["CMD-SHELL", "test -e /ready"], "interval": 500_000_000, "retries": 60}
    script = "sleep 1; touch /ready; echo now READY; sleep 600"
    start_container(name, ["sh", "-c", script], healthcheck=check, init=True, host=host)
    try:
        assert "is healthy" in did("job", "wait", container=name, condition="healthy")["status"]
        assert did("job", "wait", container=name, condition="logged", match="ready")["line"] == "now READY"
        began = time.monotonic()
        waited = did("job", "wait", container=name, condition="exited", timeout_seconds=2)
        assert (waited["met"], "still running" in waited["status"]) == (False, True)
        assert time.monotonic() - began < 10
        container_stop(name, host=host)
        assert did("job", "wait", container=name, condition="exited")["exit_code"] == 143
        lost = call("job", "wait", container=name, condition="healthy")
        assert lost.is_error and "will not be healthy: exited" in lost.content[0].text
    finally:
        container_remove(name, force=True, host=host)
