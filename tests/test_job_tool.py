"""The `job` and `job_write` tools, and the operations they are about, as a client that has no tasks sees them.

`tests/test_tasks.py` has what a client that supports tasks sees of the same.
"""

import json
import os
import re
import subprocess
import sys
import threading
from unittest.mock import patch

import docker.errors
import pytest

from docker_mcp import _call
from docker_mcp._jobs import JOBS
from docker_mcp.backend import containers as backend
from docker_mcp.backend import waits
from docker_mcp.exceptions import CapabilityError
from docker_mcp.server import _tool_registry
from docker_mcp.tools import jobs as tool
from tests.test_container_tool import daemon, daemons, wrote  # noqa: F401 - fixtures


class Command:
    """What Docker does for a command that runs until it is told to end, or is stopped by a signal."""

    def __init__(self, client, *, lines=(b"begun\n",), exit_code=0, ended_by=("TERM",), shell=True):
        self.over, self.signals, self.environment, self._asked = threading.Event(), [], None, {}
        self._lines, self._exit_code, self._ended_by, self._shell = lines, exit_code, ended_by, shell
        client.api.exec_create.side_effect = self._create
        client.api.exec_start.side_effect = self._start
        client.api.exec_inspect.side_effect = self._inspect

    def _create(self, _, command, environment=None, **__):
        exec_id = f"{len(self._asked):064}"
        self._asked[exec_id] = command
        self.environment = environment or self.environment
        return {"Id": exec_id}

    def _signals(self, exec_id):
        return self._asked[exec_id][:3] == ["sh", "-c", backend._SIGNAL_MARKED]

    def _start(self, exec_id, **_):
        if not self._signals(exec_id):
            return self._output()
        assert self._asked[exec_id][-2] in self.environment
        if signal := self._asked[exec_id][-1]:
            self.signals.append(signal)
        if signal in self._ended_by and self._shell:
            self.over.set()
        return b"" if self.over.is_set() else b"12 13\n"

    def _output(self):
        yield from ((line, None) for line in self._lines)
        self.over.wait(30)

    def _inspect(self, exec_id):
        if self._signals(exec_id):
            return {"Running": False, "ExitCode": 0 if self._shell else 127}
        return {"Running": not self.over.is_set(), "ExitCode": self._exit_code if self.over.is_set() else None}


@pytest.fixture(autouse=True)
def _soon(monkeypatch):
    monkeypatch.setattr(_call, "REFERENCE_AFTER_SECONDS", 0.6)


@pytest.fixture
def slow(daemon):  # noqa: F811
    """Give the next command to be one that runs on."""
    begun = []

    def begin(**how):
        begun.append(Command(daemon, **how))
        return begun[-1]

    yield begin
    for command in begun:
        command.over.set()


@pytest.fixture
def did(ask):
    def call(tool_name, action, **arguments):
        result = ask(tool_name, action=action, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return call


@pytest.fixture
def failed(ask):
    def call(tool_name, action, **arguments):
        result = ask(tool_name, action=action, **arguments)
        assert result.is_error, result.content[0].text
        return result.content[0].text

    return call


def _exec(call, **arguments):
    return call("container_write", "exec", container="web", command=["sh", "-c", "work"], **arguments)


# --- an operation that outlasts its call -------------------------------------------------------------


def test_a_quick_command_gives_its_outcome_and_leaves_nothing_behind(daemon, did):  # noqa: F811
    before = JOBS.all()
    assert _exec(did)["lines"] == ["ready", "stderr: careful"]
    assert JOBS.all() == before


def test_a_slow_one_gives_a_reference_and_then_the_same_outcome(slow, did, failed):
    command = slow(lines=(b"one\n", b"two\n", b"par"))
    begun = _exec(did)
    ref = begun["job"]
    assert begun["status"].startswith("Still running after ")
    # Not the line that has not ended.
    assert begun["lines"] == ["one", "two"]
    row = did("job", "list")["jobs"][0]
    assert (row["job"], row["status"], row["what"]) == (ref, "running", "exec in web: sh -c work")
    again = did("job", "wait", job=ref, timeout_seconds=0)
    assert (again["job"], again["lines"]) == (ref, ["one", "two"])
    command.over.set()
    outcome = {"name": "web", "id": "776562000000", "state": "running", "exit_code": 0, "lines": ["one", "two", "par"]}
    assert "leave out `condition`" in failed("job", "wait", job=ref, condition="exited")
    # Whoever asks again is told again.
    assert did("job", "wait", job=ref) == did("job", "wait", job=ref) == outcome
    assert did("job", "list")["jobs"][0]["status"] == "finished"


def test_a_key_that_is_still_being_written_is_not_shown(slow, did):
    slow(lines=(b"before\n-----BEGIN PRIVATE KEY-----\nMIIabc\n",))
    assert _exec(did)["lines"] == ["before"]


def test_what_its_call_asked_for_of_the_output_holds_and_can_be_changed(slow, did):
    command = slow(lines=(b"".join(b"line %d\n" % number for number in range(100)),))
    ref = _exec(did, match="line 7", limit=2)["job"]
    command.over.set()
    kept = did("job", "wait", job=ref)
    assert (kept["lines"], kept["matched"]) == (["line 78", "line 79"], 11)
    other = did("job", "wait", job=ref, limit=1)
    assert other["lines"] == ["line 99"]
    earlier = did("job", "wait", job=ref, limit=1, cursor=other["next_cursor"])
    assert earlier["lines"] == ["line 98"]


def test_one_that_fails_later_fails_in_the_same_words(slow, failed, did):
    slow(exit_code=3).over.set()
    at_once = _exec(failed)
    command = slow(exit_code=3)
    ref = _exec(did)["job"]
    command.over.set()
    later = failed("job", "wait", job=ref)
    assert "exit code 3; the container is running. Its output:\nbegun" in at_once
    assert later.removeprefix("Error executing tool job: ") == at_once.removeprefix(
        "Error executing tool container_write: "
    )


def test_a_reference_the_server_does_not_know_is_an_error(failed):
    assert "is no longer tracked" in failed("job", "wait", job="j000000-1")
    assert "is no longer tracked" in failed("job_write", "cancel", job="j000000-1")


def test_too_many_at_once_are_refused_before_anything_runs(slow, daemon, did, failed, monkeypatch):  # noqa: F811
    monkeypatch.setattr("docker_mcp._jobs.MOST", 1)
    command = slow()
    ref = _exec(did)["job"]
    begun = daemon.api.exec_create.call_count
    text = _exec(failed)
    assert "`container_write` exec was not run: 1 operations and waits are running there already" in text
    assert ref in text
    assert daemon.api.exec_create.call_count == begun
    # What has to be waited for or cancelled still can be.
    assert did("job", "wait", job=ref, timeout_seconds=0)["job"] == ref
    command.over.set()


# --- all of a command's output ------------------------------------------------------------------------


def test_what_a_result_leaves_out_is_in_a_file(daemon, did):  # noqa: F811
    daemon.wrote = [("stdout", f"line {number}") for number in range(30)]
    whole = [f"line {number}" for number in range(30)]
    assert "log" not in _exec(did)
    for part in ({"limit": 2}, {"match": "line 7"}):
        found = _exec(did, **part)
        saved = did("file", "read", file=found["log"], limit=100)
        assert saved["lines"] == whole
        assert re.fullmatch(r"exec-j[0-9a-f]{6}-\d+\.log", saved["path"])


def test_the_file_is_made_once_for_each_operation(slow, did):
    command = slow(lines=(b"one\ntwo\n",))
    ref = _exec(did, limit=1)["job"]
    command.over.set()
    assert did("job", "wait", job=ref)["log"] == did("job", "wait", job=ref, match="one")["log"]


def test_output_that_cannot_be_saved_does_not_lose_the_rest(daemon, did, monkeypatch):  # noqa: F811
    def full(*_, **__):
        raise CapabilityError("no file can be saved: No space left on device")

    monkeypatch.setattr(_call.files, "save_log", full)
    found = _exec(did, limit=1)
    assert found["lines"] == ["stderr: careful"]
    assert "No space left on device" in found["unavailable"]["log"]


# --- cancelling ---------------------------------------------------------------------------------------


def test_cancelling_a_command_stops_it_and_says_what_that_left(slow, did, failed):
    command = slow()
    ref = _exec(did, environment={"LEVEL": "1"})["job"]
    assert command.environment == ["LEVEL=1", f"DOCKER_MCP_SERVER_JOB={ref}"]
    left = "the command and all it started in 'web' were stopped."
    row = did("job_write", "cancel", job=ref)
    assert (row["status"], row["left"]) == ("cancelled", left)
    assert command.signals == ["TERM"]
    assert did("job", "list")["jobs"][0]["left"] == left
    assert f"`container_write` exec of 'web' was cancelled: {left} Its output:\nbegun" in failed("job", "wait", job=ref)
    assert "had already been cancelled" in failed("job_write", "cancel", job=ref)


def test_a_command_that_ignores_being_told_to_end_is_killed(slow, did, monkeypatch):
    monkeypatch.setattr(backend, "_STOP_SECONDS", 0)
    command = slow(ended_by=("KILL",))
    assert did("job_write", "cancel", job=_exec(did)["job"])["status"] == "cancelled"
    assert command.signals == ["TERM", "KILL"]


def test_a_command_that_cannot_be_stopped_is_said_to_run_on(slow, did, failed):
    command = slow(shell=False)
    ref = _exec(did)["job"]
    text = failed("job_write", "cancel", job=ref)
    assert "it is still running: only a shell in the container could stop the command" in text
    assert "Trying again will not help" in text
    row = did("job", "list")["jobs"][0]
    assert (row["status"], row["left"][:12]) == ("running", "only a shell")
    command.over.set()
    # So it still has an outcome.
    assert did("job", "wait", job=ref)["exit_code"] == 0


@pytest.fixture
def running(daemon):  # noqa: F811
    """A container just made, which runs until it is stopped."""
    web = daemon.found["web"]
    over = threading.Event()
    web.logs.side_effect = wrote(b"2026-01-02T03:04:05Z up\n")

    def wait(**_):
        if not over.wait(0.02):
            raise backend.requests.exceptions.ReadTimeout
        return {"StatusCode": 143}

    def stop(**_):
        over.set()
        web.attrs["State"] = {"Status": "exited", "ExitCode": 143}

    web.wait.side_effect, web.stop.side_effect = wait, stop
    web.remove.side_effect = lambda **_: daemon.found.pop("web")
    yield web
    over.set()


@pytest.mark.parametrize(("remove", "kept"), [(False, "it is still there, as 'web'"), (True, "it was removed")])
def test_cancelling_a_run_stops_its_container_and_keeps_its_output(running, did, failed, remove, kept):
    begun = did("container_write", "run", image="app:1", command=["serve"], wait=True, auto_remove=remove)
    row = did("job_write", "cancel", job=begun["job"])
    assert row["what"] == "run of app:1 serve as web"
    assert row["left"] == f"the container was stopped, and {kept}."
    assert running.remove.called is remove
    text = failed("job", "wait", job=begun["job"])
    assert "`container_write` run was cancelled: the container was stopped" in text
    assert text.endswith("Its output:\nup")


def test_a_container_that_cannot_be_stopped_is_said_to_run_on(running, did, failed):
    stops = running.stop.side_effect
    running.stop.side_effect = docker.errors.APIError("permission denied")
    ref = did("container_write", "run", image="app:1", wait=True)["job"]
    text = failed("job_write", "cancel", job=ref)
    assert "it is still running: 'web' could not be stopped: permission denied" in text
    assert "Try again if the reason may pass" in text
    running.stop.side_effect = stops
    assert did("job_write", "cancel", job=ref)["status"] == "cancelled"


@pytest.mark.parametrize("wait", [True, False])
def test_a_run_cancelled_while_its_image_is_pulled_starts_nothing(daemon, did, wait):  # noqa: F811
    web, pulled = daemon.found["web"], threading.Event()

    def create(*_, **__):
        pulled.wait(30)
        return web

    daemon.containers.create.side_effect = create
    ref = did("container_write", "run", image="app:1", wait=wait)["job"]
    threading.Timer(0.2, pulled.set).start()
    row = did("job_write", "cancel", job=ref)
    assert (row["status"], row["what"]) == ("cancelled", "run of app:1")
    assert row["left"] == "nothing was started, and the container made for it was removed."
    web.start.assert_not_called()
    web.remove.assert_called_once()


# --- waiting for something else -----------------------------------------------------------------------


@pytest.fixture
def found(monkeypatch):
    """Have the next wait end with this reading."""

    def reads(met=False, timed_out=False, **reading):
        monkeypatch.setattr(
            tool.backend,
            "wait_until",
            lambda *_, **__: waits.Wait(met, timed_out, 3.2, {"met": met, "timed_out": timed_out, **reading}),
        )

    return reads


_CONTAINER = {"condition": "", "timed_out": False, "status_code": None, "health": None, "status": None}
_TASKS = {"failed_tasks": 0, "update_state": None}


@pytest.mark.parametrize(
    ("asked", "reading", "said"),
    [
        (
            {"container": "web", "condition": "healthy"},
            _CONTAINER | {"met": True, "status": "running", "health": "healthy"},
            {"met": True, "status": "container 'web' is healthy, after 3 seconds.  It is running, healthy."},
        ),
        (
            {"container": "web", "condition": "exited"},
            _CONTAINER | {"met": True, "status_code": 3},
            {"met": True, "status": "container 'web' has exited, after 3 seconds.", "exit_code": 3},
        ),
        (
            {"container": "web", "condition": "logged", "match": "ready"},
            _CONTAINER | {"met": True, "status": "running", "matched_line": "now ready"},
            {
                "met": True,
                "status": "container 'web' has logged a line with 'ready', after 3 seconds.  It is running.",
                "line": "now ready",
            },
        ),
        (
            {"service": "api", "condition": "converged"},
            {"timed_out": True, "running_tasks": 1, "desired_tasks": 3, "failed_tasks": 2, "update_state": "updating"},
            {
                "met": False,
                "status": "Not yet, after 3 seconds.  It is 1 of 3 running, 2 failed, update updating.  "
                "Call this again to go on waiting.",
            },
        ),
        (
            {"stack": "shop", "condition": "converged"},
            {"met": True, "services": [{"service": "shop_db", "running_tasks": 1, "desired_tasks": 1, **_TASKS}]},
            {
                "met": True,
                "status": "stack 'shop' has converged, after 3 seconds.",
                "parts": {"shop_db": "1 of 1 running"},
            },
        ),
        (
            {"stack": "shop", "condition": "removed"},
            {"timed_out": True, "services": [{"service": "shop_db"}]},
            {
                "met": False,
                "status": "Not yet, after 3 seconds.  Call this again to go on waiting.",
                "parts": {"shop_db": "still there"},
            },
        ),
        (
            {"node": "n1"} | {"condition": "ready"},
            {"met": True, "state": "ready", "availability": "active"},
            {"met": True, "status": "node 'n1' is ready, after 3 seconds."},
        ),
        # The only thing there is to wait for, so it need not be said.
        (
            {"image": "app:2"},
            {"timed_out": True},
            {
                "met": False,
                "status": "Not yet, after 3 seconds.  It is not in its registry.  Call this again to go on waiting.",
            },
        ),
    ],
)
def test_a_wait_says_how_it_ended_and_how_things_are(did, found, asked, reading, said):
    found(**reading)
    assert did("job", "wait", **asked) == said


@pytest.mark.parametrize(
    ("asked", "reading", "why"),
    [
        (
            {"container": "web", "condition": "healthy"},
            _CONTAINER | {"status_code": 1},
            "container 'web' will not be healthy: exited (1). `diagnose` of `container` says why.",
        ),
        ({"container": "web", "condition": "healthy"}, _CONTAINER | {"status": "running"}, "'web' has no health check"),
        (
            {"container": "web", "condition": "logged", "match": "up"},
            _CONTAINER | {"status_code": 0},
            "container 'web' will not log a line with 'up': exited (0).",
        ),
        (
            {"project": "shop", "condition": "running"},
            {"containers": [{"name": "shop-db-1", "status": "exited", "exit_code": 2, "health": None}]},
            "project 'shop' will not be running: shop-db-1 is exited (2).",
        ),
        (
            {"project": "shop", "condition": "running"},
            {"containers": []},
            "will not be running: nothing of it is there.",
        ),
        (
            {"service": "api", "condition": "converged"},
            {"running_tasks": 1, "desired_tasks": 3, "failed_tasks": 0, "update_state": "paused"},
            "service 'api' will not be converged: 1 of 3 running, update paused.",
        ),
    ],
)
def test_what_can_no_longer_happen_is_an_error_that_says_why(failed, found, asked, reading, why):
    found(**reading)
    assert why in failed("job", "wait", **asked)


def test_a_container_is_waited_for_until_its_time_is_up_and_can_be_again(running, did):
    waited = did("job", "wait", container="web", condition="exited", timeout_seconds=0.1)
    assert waited["met"] is False
    running.stop()
    assert did("job", "wait", container="web", condition="exited")["exit_code"] == 143


def test_a_logged_line_is_found_redacted_and_only_since_the_last_start(daemon, did):  # noqa: F811
    web = daemon.found["web"]
    web.attrs["State"] |= {"Running": True, "StartedAt": "2026-01-02T03:00:00Z"}
    web.logs.side_effect = wrote(b"2026-01-02T03:04:05Z Server READY\n")
    waited = did("job", "wait", container="web", condition="logged", match="^server ready$", regex=True)
    assert waited["line"] == "Server READY"
    assert {call.kwargs["since"] for call in web.logs.call_args_list} == {1767322800.0}


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        ({}, "give one thing to wait for: `job`, `container`, `project`"),
        ({"container": "web", "service": "api", "condition": "exited"}, "give one thing to wait for"),
        ({"container": "web"}, "say what to wait for with `condition`: `healthy`, `exited`"),
        ({"container": "web", "condition": "ready"}, "a container can be waited for until healthy or exited"),
        ({"container": "web", "condition": "logged"}, "`match` is what the line is to contain"),
        ({"container": "web", "condition": "exited", "match": "x"}, "`match` is what the line is to contain"),
        ({"container": "web", "condition": "exited", "timeout_seconds": -1}, "greater than or equal to 0"),
    ],
)
def test_a_wait_that_makes_no_sense_is_refused_saying_what_would(daemon, failed, asked, why):  # noqa: F811
    assert why in failed("job", "wait", **asked)


def test_the_description_says_how_long_a_call_may_last():
    description = _tool_registry["job"].tool.description
    assert f"A call lasts at most {_call.MOST_SECONDS:g} seconds" in " ".join(description.split())


def test_no_wait_holds_a_call_up_for_longer_than_clients_allow(daemon, did):  # noqa: F811
    ended = waits.Wait(True, False, 0.0, _CONTAINER | {"met": True, "timed_out": False, "status_code": 0})
    with patch.object(tool.backend, "wait_until", return_value=ended) as waited:
        for asked, bound in ((3600, 50), (5, 5)):
            did("job", "wait", container="web", condition="exited", timeout_seconds=asked)
            assert waited.call_args.args[3] == bound


def test_a_wait_docker_does_not_answer_is_an_error_and_ends(daemon, failed, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_call, "MOST_SECONDS", 0.05)
    monkeypatch.setattr(_call, "_LATE_SECONDS", 0.05)
    stopped = threading.Event()

    def silent(*_, stop, **__):
        if stop.wait(10):
            stopped.set()

    monkeypatch.setattr(tool.backend, "wait_until", silent)
    assert "had no answer from Docker" in failed("job", "wait", container="web", condition="exited")
    assert stopped.wait(5)


# --- hosts and switches -------------------------------------------------------------------------------


def test_a_job_is_on_the_host_it_was_started_on(daemons, did, failed):  # noqa: F811
    command = Command(daemons["prod"])
    ref = _exec(did, host="prod")["job"]
    row = did("job", "list")["jobs"][0]
    assert (row["job"], row["host"]) == (ref, "prod")
    # Which need not be said again, and cannot be another.
    assert did("job", "wait", job=ref, timeout_seconds=0)["host"] == "prod"
    assert f"'{ref}' is on host 'prod'" in failed("job", "wait", job=ref, host="dev")
    assert did("job_write", "cancel", job=ref)["host"] == "prod"
    assert command.signals == ["TERM"]


def test_one_host_is_waited_on_and_a_read_only_one_can_be(daemons, did, failed, configure_hosts):  # noqa: F811
    configure_hosts("dev=ssh://dev, prod=ssh://prod(ro)")
    daemons["prod"].found["api"].wait.return_value = {"StatusCode": 0}
    assert did("job", "wait", container="api", condition="exited", host="prod")["met"] is True
    assert "one host at a time" in failed("job", "wait", container="api", condition="exited", host="*")


def test_what_a_disabled_domain_has_cannot_be_waited_for():
    code = (
        "import json, docker_mcp; from docker_mcp.server import mcp\n"
        "print(json.dumps(mcp._tool_manager.get_tool('job').parameters['properties']))\n"
    )
    env = {name: value for name, value in os.environ.items() if not name.startswith("DOCKER_MCP_SERVER_")}
    disabled = {"DOCKER_MCP_SERVER_DISABLE": "compose,services,stack,nodes,registry"}
    child = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env | disabled, check=True
    )
    offered = json.loads(child.stdout)
    assert "container" in offered
    assert not {"project", "service", "stack", "node", "image"} & offered.keys()
    assert offered["condition"]["enum"] == ["healthy", "exited", "removed", "logged"]
    everything = _tool_registry["job"].tool.actions["wait"].takes
    assert {"project", "service", "stack", "node", "image"} <= everything.keys()
