import threading
import time
from unittest.mock import MagicMock, patch

import docker.errors
import pytest
import requests.exceptions
import urllib3.exceptions
from docker.errors import APIError
from mcp.server.mcpserver.exceptions import ToolError

from docker_mcp.backend._utils import MAX_PAYLOAD_BYTES
from docker_mcp.backend.containers import (
    _wait_container,
    container_archive_get,
    container_archive_get_to_file,
    container_archive_put,
    container_commit,
    container_create,
    container_exec,
    container_export,
    container_kill,
    container_pause,
    container_prune,
    container_remove,
    container_rename,
    container_restart,
    container_run,
    container_start,
    container_stop,
    container_unpause,
    container_update,
)
from docker_mcp.exceptions import RemoteFailureError, ToolInputError


def wait_container(
    id_or_name, until="not-running", timeout_seconds=600.0, poll_interval=2.0, pattern=None, regex=False
):
    """The container helper with the defaults `system_wait` supplies, so these cases read as they did."""
    return _wait_container(id_or_name, until, timeout_seconds, poll_interval, pattern=pattern, regex=regex)


def _patch():
    return patch("docker_mcp.backend.containers._get_client")


def test_run_container_detached():
    container = MagicMock()
    container.attrs = {"Id": "abc", "Name": "/web"}
    with _patch() as mock_client:
        mock_client.return_value.containers.run.return_value = container
        result = container_run("nginx", name="web")
    assert result == {"Id": "abc", "Name": "/web"}
    args, kwargs = mock_client.return_value.containers.run.call_args
    assert args == ("nginx",)
    assert kwargs["detach"] is True
    assert kwargs["name"] == "web"
    # run hands back the object fetched before the start; it must be re-read to describe the started container.
    container.reload.assert_called_once_with()


def test_container_run_reports_a_container_auto_removed_before_it_was_reread():
    # It ran and exited before the re-read; raising NotFound would tell the agent it failed.
    import docker.errors

    container = MagicMock()
    container.attrs = {"Id": "abc", "State": {"Status": "created"}, "HostConfig": {"AutoRemove": True}}
    container.reload.side_effect = docker.errors.NotFound("No such container: abc")
    with _patch() as mock_client:
        mock_client.return_value.containers.run.return_value = container
        result = container_run("alpine", command="true", auto_remove=True)
    assert result == {**container.attrs, "removed_on_exit": True}


def test_container_run_still_raises_for_a_container_removed_by_something_else():
    import docker.errors

    container = MagicMock()
    container.attrs = {"Id": "abc", "HostConfig": {"AutoRemove": False}}
    container.reload.side_effect = docker.errors.NotFound("No such container: abc")
    with _patch() as mock_client, pytest.raises(docker.errors.NotFound):
        mock_client.return_value.containers.run.return_value = container
        container_run("alpine", command="true")


_ACTIONS = [
    pytest.param(lambda: container_start("abc"), id="start"),
    pytest.param(lambda: container_stop("abc"), id="stop"),
    pytest.param(lambda: container_restart("abc"), id="restart"),
    pytest.param(lambda: container_kill("abc"), id="kill"),
]


@pytest.mark.parametrize("act", _ACTIONS)
def test_an_auto_remove_container_gone_after_the_action_is_reported_not_raised(act):
    # Stopping an auto_remove container deletes it, so the re-read found nothing although the stop worked.
    import docker.errors

    container = MagicMock()
    container.attrs = {"Id": "abc", "HostConfig": {"AutoRemove": True}}
    container.reload.side_effect = docker.errors.NotFound("No such container: abc")
    with _patch() as mock_client, patch("docker_mcp.backend.containers.guard_not_self"):
        mock_client.return_value.containers.get.return_value = container
        assert act() == {**container.attrs, "removed_on_exit": True}


@pytest.mark.parametrize("act", _ACTIONS)
def test_a_container_removed_by_something_else_after_the_action_still_raises(act):
    import docker.errors

    container = MagicMock()
    container.attrs = {"Id": "abc", "HostConfig": {"AutoRemove": False}}
    container.reload.side_effect = docker.errors.NotFound("No such container: abc")
    with (
        _patch() as mock_client,
        patch("docker_mcp.backend.containers.guard_not_self"),
        pytest.raises(docker.errors.NotFound),
    ):
        mock_client.return_value.containers.get.return_value = container
        act()


@pytest.mark.parametrize("key", ["detach", "remove"])
def test_container_run_refuses_the_blocking_options_through_extra_kwargs(key):
    # Forwarded after the defaults, either would bring the unbounded blocking run back.
    with _patch() as mock_client, pytest.raises(ToolInputError, match=f"does not take \\['{key}'\\]"):
        container_run("alpine", extra_kwargs={key: False})
    mock_client.return_value.containers.run.assert_not_called()


def _one_shot_container(logs=(b"hello\n",), errors=(), wait=None, wait_error=None):
    container = MagicMock()
    container.id = "abc123"
    container.name = "job"
    container.attrs = {"Id": "abc123", "State": {"Running": True}}
    container.logs.side_effect = lambda stdout, stderr, **_: iter(logs if stdout else errors)
    if wait_error is not None:
        container.wait.side_effect = wait_error
    else:
        container.wait.return_value = wait if wait is not None else {"StatusCode": 0}
    return container


def _run_one_shot(container, **kwargs):
    with _patch() as mock_client:
        mock_client.return_value.containers.create.return_value = container
        mock_client.return_value.containers.get.return_value = container
        result = container_run("alpine", command="echo hello", **kwargs)
    # The one-shot path creates and starts the container itself, never through docker-py's run.
    mock_client.return_value.containers.run.assert_not_called()
    container.start.assert_called_once_with()
    return result, mock_client.return_value.containers.create.call_args.kwargs


def test_container_run_wait_returns_exit_code_and_output_in_one_call():
    container = _one_shot_container(logs=(b"hello\n", b"done\n"), errors=(b"warn\n",), wait={"StatusCode": 3})
    result, run_kwargs = _run_one_shot(container, timeout_seconds=30)
    assert result == {
        "id": "abc123",
        "name": "job",
        "exit_code": 3,
        "stdout": "hello\ndone\n",
        "stderr": "warn\n",
        "timed_out": False,
        "truncated": False,
        "removed": False,
        "error": None,
    }
    # Still started detached: the wait is the bounded one, never docker-py's unbounded blocking run.
    assert run_kwargs["detach"] is True
    container.wait.assert_called_once_with(timeout=30, condition="not-running")
    container.remove.assert_not_called()


def test_container_run_wait_with_auto_remove_removes_only_after_reading_the_output():
    container = _one_shot_container()
    order = []
    container.logs.side_effect = lambda stdout, **_: order.append("logs") or iter([b"hello\n" if stdout else b""])
    container.remove.side_effect = lambda **_: order.append("remove")
    result, run_kwargs = _run_one_shot(container, timeout_seconds=30, auto_remove=True)
    # The daemon's auto-remove would delete the logs and exit code at exit, racing the read.
    assert "auto_remove" not in run_kwargs
    assert order == ["logs", "logs", "remove"]
    container.remove.assert_called_once_with(v=True)
    assert result["removed"] is True
    assert result["stdout"] == "hello\n"


def test_container_run_wait_takes_auto_remove_from_extra_kwargs_too():
    container = _one_shot_container()
    result, run_kwargs = _run_one_shot(container, timeout_seconds=30, extra_kwargs={"auto_remove": True})
    assert "auto_remove" not in run_kwargs
    assert result["removed"] is True


def test_container_run_wait_timeout_leaves_the_container_running_and_says_so():
    container = _one_shot_container(logs=(b"partial\n",), wait_error=requests.exceptions.ReadTimeout())
    result, _ = _run_one_shot(container, timeout_seconds=5, auto_remove=True)
    assert result["timed_out"] is True
    assert result["exit_code"] is None
    assert result["stdout"] == "partial\n"
    # Removing a container that is still running would kill the job the caller is waiting on.
    assert result["removed"] is False
    container.remove.assert_not_called()


def test_container_run_wait_cuts_output_at_the_cap_and_says_so():
    container = _one_shot_container(logs=(b"a" * (MAX_PAYLOAD_BYTES - 1), b"bc", b"never read"))
    result, _ = _run_one_shot(container, timeout_seconds=30)
    assert result["truncated"] is True
    assert result["stdout"] == "a" * (MAX_PAYLOAD_BYTES - 1) + "b"


def test_container_run_wait_caps_each_stream_on_its_own():
    # A flood on stdout must not crowd out the stderr that says why the command failed.
    container = _one_shot_container(logs=(b"a" * (MAX_PAYLOAD_BYTES + 10),), errors=(b"fatal: disk full\n",))
    result, _ = _run_one_shot(container, timeout_seconds=30)
    assert len(result["stdout"]) == MAX_PAYLOAD_BYTES
    assert result["stderr"] == "fatal: disk full\n"
    assert result["truncated"] is True


def test_container_run_wait_output_exactly_at_the_cap_is_not_truncated():
    container = _one_shot_container(logs=(b"a" * MAX_PAYLOAD_BYTES,))
    result, _ = _run_one_shot(container, timeout_seconds=30)
    assert result["truncated"] is False
    assert len(result["stdout"]) == MAX_PAYLOAD_BYTES


@pytest.mark.parametrize("timeout_seconds", [0, -1, float("nan"), float("inf"), 2**31, 1e12])
def test_container_run_refuses_a_bad_wait_bound_before_starting_anything(timeout_seconds):
    with _patch() as mock_client, pytest.raises(ToolInputError, match="timeout_seconds must be"):
        container_run("alpine", timeout_seconds=timeout_seconds)
    mock_client.return_value.containers.run.assert_not_called()
    mock_client.return_value.containers.create.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"restart_policy": {"Name": "on-failure", "MaximumRetryCount": 3}},
        {"extra_kwargs": {"restart_policy": {"Name": "always"}}},
        {"extra_kwargs": {"restart_policy": "always"}},  # not a dict: refused, not an AttributeError
    ],
)
def test_container_run_wait_refuses_auto_remove_with_a_restart_policy_before_starting(kwargs):
    # The daemon refuses this pair itself ("can't create 'AutoRemove' container with restart policy"), but with
    # timeout_seconds auto_remove never reaches it, so the refusal has to happen here.
    with _patch() as mock_client, pytest.raises(ToolInputError, match="restart policy"):
        container_run("alpine", timeout_seconds=30, auto_remove=True, **kwargs)  # pyright: ignore[reportArgumentType]
    mock_client.return_value.containers.run.assert_not_called()
    mock_client.return_value.containers.create.assert_not_called()


def _start_fails(container, **kwargs):
    container.start.side_effect = APIError('OCI runtime create failed: exec: "no-such-binary": not found')
    with _patch() as mock_client:
        mock_client.return_value.containers.create.return_value = container
        try:
            container_run("alpine", command=["no-such-binary"], timeout_seconds=30, **kwargs)
        finally:
            mock_client.return_value.containers.run.assert_not_called()


def test_container_run_wait_removes_a_container_that_cannot_start_when_asked_to():
    # docker-py's run does not clean up a failed start; the daemon's auto-remove would have, so this must.
    container = _one_shot_container()
    with pytest.raises(APIError, match="no-such-binary"):
        _start_fails(container, auto_remove=True)
    container.remove.assert_called_once_with(force=True, v=True)


def test_container_run_wait_names_a_container_that_cannot_start_and_is_kept():
    container = _one_shot_container()
    with pytest.raises(RemoteFailureError, match="'job' \\(abc123\\).*could not start.*still there") as raised:
        _start_fails(container)
    assert isinstance(raised.value.__cause__, APIError)
    container.remove.assert_not_called()


def test_container_run_wait_names_the_container_when_removing_it_after_a_failed_start_fails():
    container = _one_shot_container()
    container.remove.side_effect = APIError("removal of container abc123 is already in progress")
    with pytest.raises(RemoteFailureError, match="could not start.*removing it failed too.*force=True"):
        _start_fails(container, auto_remove=True)


def test_container_run_wait_pulls_a_missing_image_then_creates_again():
    container = _one_shot_container()
    with _patch() as mock_client:
        client = mock_client.return_value
        client.containers.create.side_effect = [docker.errors.ImageNotFound("no such image"), container]
        client.containers.get.return_value = container
        result = container_run("alpine:3", command="true", timeout_seconds=30, extra_kwargs={"platform": "linux/arm64"})
    client.images.pull.assert_called_once_with("alpine:3", platform="linux/arm64")
    assert client.containers.create.call_count == 2
    assert result["exit_code"] == 0


@pytest.mark.parametrize("policy", [{"Name": "no"}, {"Name": ""}])
def test_container_run_wait_accepts_auto_remove_with_no_restart_policy(policy):
    container = _one_shot_container()
    result, _ = _run_one_shot(container, timeout_seconds=30, auto_remove=True, restart_policy=policy)
    assert result["removed"] is True


def test_container_run_wait_keeps_the_exit_code_when_the_output_cannot_be_read():
    # The `none` log driver answers a logs read with "configured logging driver does not support reading".
    container = _one_shot_container(wait={"StatusCode": 2})
    container.logs.side_effect = APIError("configured logging driver does not support reading")
    result, _ = _run_one_shot(container, timeout_seconds=30, auto_remove=True)
    assert (result["exit_code"], result["stdout"], result["stderr"]) == (2, None, None)
    assert "reading stdout failed" in result["error"]
    assert "does not support reading" in result["error"]
    # Removing it would destroy output that a transient failure may yet let a later read recover.
    assert result["removed"] is False
    assert "not removed" in result["error"]
    container.remove.assert_not_called()


def test_container_run_wait_keeps_stdout_when_only_stderr_cannot_be_read():
    container = _one_shot_container(wait={"StatusCode": 0})

    def logs(stdout, stderr, **_):
        if stderr:
            raise urllib3.exceptions.ProtocolError("Connection broken: IncompleteRead")
        return iter([b"hello\n"])

    container.logs.side_effect = logs
    result, _ = _run_one_shot(container, timeout_seconds=30, auto_remove=True)
    assert (result["stdout"], result["stderr"], result["removed"]) == ("hello\n", None, False)
    assert "reading stderr failed" in result["error"]


def test_container_run_wait_reports_the_daemons_own_wait_error():
    container = _one_shot_container(wait={"StatusCode": 128, "Error": {"Message": "exec format error"}})
    result, _ = _run_one_shot(container, timeout_seconds=30)
    assert result["exit_code"] == 128
    assert result["error"] == "the daemon reported: exec format error"


def test_container_run_wait_keeps_the_result_when_removal_fails():
    container = _one_shot_container(errors=(b"oops\n",), wait={"StatusCode": 1})
    container.remove.side_effect = APIError("removal of container abc123 is already in progress")
    result, _ = _run_one_shot(container, timeout_seconds=30, auto_remove=True)
    assert (result["exit_code"], result["stdout"], result["stderr"]) == (1, "hello\n", "oops\n")
    assert result["removed"] is False
    assert "removing the container failed" in result["error"]


@pytest.mark.parametrize(
    "failure",
    [
        requests.exceptions.ConnectionError("Connection aborted."),
        ConnectionResetError(54, "Connection reset by peer"),
        urllib3.exceptions.ProtocolError("Connection broken"),
    ],
)
def test_container_run_wait_names_the_container_when_the_wait_itself_fails(failure):
    container = _one_shot_container(wait_error=failure)
    with pytest.raises(RemoteFailureError, match="'job' \\(abc123\\).*still there") as raised:
        _run_one_shot(container, timeout_seconds=30, auto_remove=True)
    # It may still be running, which container_remove refuses without force.
    assert "container_remove(force=True)" in str(raised.value)
    assert raised.value.__cause__ is failure
    container.remove.assert_not_called()


def test_container_create():
    container = MagicMock()
    container.attrs = {"Id": "abc"}
    with _patch() as mock_client:
        mock_client.return_value.containers.create.return_value = container
        result = container_create("nginx", command="nginx -g daemon off;")
    assert result == {"Id": "abc"}
    mock_client.return_value.containers.create.assert_called_once()


def test_run_container_stamps_provenance_label():
    container = MagicMock()
    container.attrs = {"Id": "abc"}
    with _patch() as mock_client:
        mock_client.return_value.containers.run.return_value = container
        container_run("nginx", labels={"team": "infra"})
    labels = mock_client.return_value.containers.run.call_args.kwargs["labels"]
    assert labels["docker-mcp-server.managed"] == "true"
    assert labels["team"] == "infra"  # caller label preserved


def test_run_container_keeps_provenance_when_extra_kwargs_supplies_labels():
    """
    extra_kwargs must not be able to drop the managed set.

    Stamping before `kwargs.update(extra_kwargs)` meant a caller-supplied `labels` replaced the
    whole dict, so the container was created unstamped and went missing from
    `container_list(managed_only=True)` and `prune_managed`.
    """
    container = MagicMock()
    container.attrs = {"Id": "abc"}
    with _patch() as mock_client:
        mock_client.return_value.containers.run.return_value = container
        container_run("nginx", extra_kwargs={"labels": {"app": "x"}})
    labels = mock_client.return_value.containers.run.call_args.kwargs["labels"]
    assert labels["docker-mcp-server.managed"] == "true"
    assert labels["docker-mcp-server.tool"] == "container_run"
    assert labels["app"] == "x"


def test_run_container_extra_kwargs_labels_merge_with_the_labels_parameter():
    container = MagicMock()
    container.attrs = {"Id": "abc"}
    with _patch() as mock_client:
        mock_client.return_value.containers.run.return_value = container
        container_run("nginx", labels={"team": "infra"}, extra_kwargs={"labels": {"app": "x"}})
    labels = mock_client.return_value.containers.run.call_args.kwargs["labels"]
    # extra_kwargs still wins the `labels` key outright, as dict.update implies - the point of the
    # fix is that provenance survives it, not that the two caller sources are merged.
    assert labels["app"] == "x"
    assert labels["docker-mcp-server.managed"] == "true"


def test_run_container_caller_label_still_wins_a_provenance_key_collision():
    container = MagicMock()
    container.attrs = {"Id": "abc"}
    with _patch() as mock_client:
        mock_client.return_value.containers.run.return_value = container
        container_run("nginx", extra_kwargs={"labels": {"docker-mcp-server.tool": "mine"}})
    labels = mock_client.return_value.containers.run.call_args.kwargs["labels"]
    assert labels["docker-mcp-server.tool"] == "mine"  # documented in _labels.py
    assert labels["docker-mcp-server.managed"] == "true"


def test_create_container_stamps_provenance_label():
    container = MagicMock()
    container.attrs = {"Id": "abc"}
    with _patch() as mock_client:
        mock_client.return_value.containers.create.return_value = container
        container_create("nginx")
    labels = mock_client.return_value.containers.create.call_args.kwargs["labels"]
    assert labels["docker-mcp-server.managed"] == "true"
    assert labels["docker-mcp-server.tool"] == "container_create"


def test_container_prune():
    with _patch() as mock_client:
        mock_client.return_value.containers.prune.return_value = {"SpaceReclaimed": 100}
        assert container_prune() == {"SpaceReclaimed": 100}


def test_container_start():
    container = MagicMock()
    container.attrs = {"State": {"Status": "running"}}
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_start("web")
    container.start.assert_called_once()
    container.reload.assert_called_once()


def test_stop_container_uses_timeout():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_stop("web", stop_timeout_seconds=5)
    container.stop.assert_called_once_with(timeout=5)


def test_container_restart():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_restart("web", stop_timeout_seconds=30)
    container.restart.assert_called_once_with(timeout=30)


def test_container_kill():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_kill("web", signal="SIGTERM")
    container.kill.assert_called_once_with(signal="SIGTERM")


def test_pause_and_unpause_container():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_pause("web")
        container_unpause("web")
    container.pause.assert_called_once()
    container.unpause.assert_called_once()


def test_container_remove():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        assert container_remove("web", volumes=True, force=True) is True
    container.remove.assert_called_once_with(v=True, link=False, force=True)


class _ExecStream:
    """An exec output stream: yields `chunks`, then optionally blocks until closed, like a live command."""

    def __init__(self, chunks, block=False, error=None):
        self.chunks, self.block, self.error = chunks, block, error
        self.closed = threading.Event()

    def __iter__(self):
        yield from self.chunks
        if self.error is not None:
            raise self.error
        if self.block:
            self.closed.wait(10)

    def close(self):
        self.closed.set()


def _exec(stream, inspect=None, **kwargs):
    """Run container_exec against `stream`; return the result and the mocked APIClient."""
    with _patch() as mock_client:
        client = mock_client.return_value
        client.containers.get.return_value.id = "cid"
        client.api.exec_create.return_value = {"Id": "exec123456789"}
        client.api.exec_start.return_value = stream
        client.api.exec_inspect.return_value = inspect if inspect is not None else {"ExitCode": 0}
        result = container_exec("web", ["sh", "-c", "echo ok"], **kwargs)
    return result, client.api


def test_container_exec_returns_the_output_and_exit_code():
    result, api = _exec(_ExecStream([b"o", b"k\n"]), inspect={"ExitCode": 3}, user="app", workdir="/srv")
    assert result == {
        "exit_code": 3,
        "output": "ok\n",
        "timed_out": False,
        "truncated": False,
        "exec_id": "exec123456789",
    }
    assert api.exec_create.call_args.args == ("cid", ["sh", "-c", "echo ok"])
    assert api.exec_create.call_args.kwargs["user"] == "app"
    assert api.exec_create.call_args.kwargs["workdir"] == "/srv"
    assert api.exec_start.call_args.kwargs == {"tty": False, "stream": True, "demux": False}


def test_container_exec_demux_returns_stdout_and_stderr_apart():
    result, _ = _exec(_ExecStream([(b"out\n", None), (None, b"err\n")]), demux=True)
    assert (result["stdout"], result["stderr"]) == ("out\n", "err\n")
    assert "output" not in result


def test_container_exec_cuts_output_at_max_bytes_and_says_so():
    # The stream never ends by itself, like `yes`: reaching the cap has to stop the read and return at once,
    # not sit out the timeout and report it.
    stream = _ExecStream([b"abcdef", b"ghij"], block=True)
    started = time.monotonic()
    result, api = _exec(stream, inspect={"ExitCode": None, "Running": True}, max_bytes=8, timeout_seconds=5)
    assert time.monotonic() - started < 2
    assert (result["output"], result["truncated"], result["timed_out"]) == ("abcdefgh", True, False)
    # The command may still be running once the read stops: the Engine has no exit code for it yet.
    assert result["exit_code"] is None
    assert stream.closed.is_set()


@pytest.mark.parametrize(
    ("chunks", "output", "truncated"),
    [
        ([b"abcdefg", b"h"], "abcdefgh", False),  # exactly fills the cap: nothing was cut
        ([b"abcdefg", b"hi"], "abcdefgh", True),  # one byte over: cut, and said so
    ],
)
def test_container_exec_cap_boundary(chunks, output, truncated):
    result, _ = _exec(_ExecStream(chunks), max_bytes=8)
    assert (result["output"], result["truncated"]) == (output, truncated)


def test_container_exec_caps_stdout_and_stderr_each_on_their_own():
    # A flood on stdout must not crowd out the stderr that says why the command failed.
    result, _ = _exec(_ExecStream([(b"123456789", None), (None, b"fatal")]), demux=True, max_bytes=7)
    assert (result["stdout"], result["stderr"], result["truncated"]) == ("1234567", "fatal", True)


def test_container_exec_demux_keeps_reading_stderr_after_stdout_is_cut():
    # With only stdout cut, the read carries on for stderr until the command ends.
    stream = _ExecStream([(b"123456789", None), (b"more", None), (None, b"err")])
    result, _ = _exec(stream, demux=True, max_bytes=4)
    assert (result["stdout"], result["stderr"], result["truncated"], result["timed_out"]) == (
        "1234",
        "err",
        True,
        False,
    )


def test_container_exec_demux_returns_at_once_when_both_streams_are_cut():
    stream = _ExecStream([(b"123456", None), (None, b"abcdef")], block=True)
    started = time.monotonic()
    result, _ = _exec(stream, inspect={"ExitCode": None}, demux=True, max_bytes=4, timeout_seconds=5)
    assert time.monotonic() - started < 2
    assert (result["stdout"], result["stderr"], result["truncated"], result["timed_out"]) == (
        "1234",
        "abcd",
        True,
        False,
    )


@pytest.mark.parametrize(
    ("kwargs", "chunks", "expected"),
    [
        # Only stdout requested: stderr never arrives, so a cut stdout is everything there is to keep.
        ({"stderr": False}, [(b"123456", None)], ("1234", "")),
        # A TTY merges stderr into stdout, so stderr never arrives either.
        ({"tty": True}, [(b"123456", None)], ("1234", "")),
        ({"stdout": False}, [(None, b"abcdef")], ("", "abcd")),
    ],
)
def test_container_exec_demux_returns_at_once_when_the_only_kept_stream_is_cut(kwargs, chunks, expected):
    stream = _ExecStream(chunks, block=True)
    started = time.monotonic()
    result, _ = _exec(stream, inspect={"ExitCode": None}, demux=True, max_bytes=4, timeout_seconds=5, **kwargs)
    assert time.monotonic() - started < 2
    assert (result["stdout"], result["stderr"]) == expected
    assert (result["truncated"], result["timed_out"]) == (True, False)


class _UnclosableFlood:
    """An ssh:// exec stream: close() does nothing, and the command floods stdout without end, like `yes`."""

    def __init__(self):
        self.reads = 0

    def __iter__(self):
        while True:
            self.reads += 1
            time.sleep(0.001)
            yield (b"y\n" * 64, None)

    def close(self):
        pass


def test_container_exec_stops_reading_an_unclosable_stream_once_it_has_returned():
    # Stdout is cut but stderr is still being kept, so the read goes on until the timeout. On ssh:// the
    # stream cannot be closed, and the reader thread must not go on draining the flood after the call returns.
    stream = _UnclosableFlood()
    result, _ = _exec(stream, inspect={"ExitCode": None}, demux=True, max_bytes=16, timeout_seconds=0.2)
    assert (result["truncated"], result["timed_out"]) == (True, True)
    time.sleep(0.05)
    reads_after_return = stream.reads
    time.sleep(0.3)
    assert stream.reads <= reads_after_return + 1


def test_container_exec_returns_at_its_timeout_with_what_arrived():
    stream = _ExecStream([b"partial\n"], block=True)
    started = time.monotonic()
    result, api = _exec(stream, timeout_seconds=0.2)
    assert time.monotonic() - started < 5
    assert result == {
        "exit_code": None,
        "output": "partial\n",
        "timed_out": True,
        "truncated": False,
        "exec_id": "exec123456789",
    }
    # Closing the stream is what ends the read; the command itself keeps running, so no exit code is asked for.
    assert stream.closed.is_set()
    api.exec_inspect.assert_not_called()


def test_container_exec_raises_a_read_failure():
    with pytest.raises(APIError, match="stream broke"):
        _exec(_ExecStream([b"x"], error=APIError("stream broke")))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeout_seconds": 0}, "timeout_seconds must be a finite number above 0"),
        # Thread.join raises on these, and only after the command has started.
        ({"timeout_seconds": float("nan")}, "timeout_seconds must be a finite number above 0"),
        ({"timeout_seconds": float("inf")}, "timeout_seconds must be a finite number above 0"),
        ({"timeout_seconds": 1e10}, "timeout_seconds must be a finite number above 0"),
        ({"max_bytes": 0}, "max_bytes must be > 0"),
    ],
)
def test_container_exec_refuses_a_bad_bound_before_touching_the_daemon(kwargs, message):
    with _patch() as mock_client, pytest.raises(ToolInputError, match=message):
        container_exec("web", ["true"], **kwargs)
    mock_client.assert_not_called()


def test_container_commit():
    container = MagicMock()
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    container.commit.return_value = image
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = container_commit("web", repository="myrepo", tag="v1")
    assert result == {"Id": "img1"}
    container.commit.assert_called_once_with(
        repository="myrepo",
        tag="v1",
        message=None,
        author=None,
        pause=True,
        changes=None,
        conf=None,
    )


def test_container_rename():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_rename("web", "api")
    container.rename.assert_called_once_with("api")


def test_container_update():
    container = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        container_update("web", {"cpu_shares": 512})
    container.update.assert_called_once_with(cpu_shares=512)


def test_wait_container_uses_finite_default_timeout():
    container = MagicMock()
    container.wait.return_value = {"StatusCode": 0}
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web")
    assert result["met"] is True
    assert result["timed_out"] is False
    assert result["status_code"] == 0
    # Default timeout is finite so the tool can't block the server indefinitely.
    container.wait.assert_called_once_with(timeout=600, condition="not-running")


def test_wait_container_rounds_fractional_timeout_up():
    container = MagicMock()
    container.wait.return_value = {"StatusCode": 0}
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        wait_container("web", timeout_seconds=0.5)
    # int() would truncate 0.5 to an immediate 0s daemon timeout; the tool rounds up instead.
    container.wait.assert_called_once_with(timeout=1, condition="not-running")


def test_wait_container_rejects_negative_timeout():
    with pytest.raises(ToolInputError, match="timeout_seconds"):
        wait_container("web", timeout_seconds=-1)


def test_wait_container_returns_timed_out_instead_of_raising():
    container = MagicMock()
    container.wait.side_effect = requests.exceptions.ReadTimeout("timed out")
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web")
    assert result["met"] is False
    assert result["timed_out"] is True
    assert result["status_code"] is None


def test_wait_container_treats_a_mid_body_read_timeout_as_a_timeout():
    # The Engine answers the wait with headers at once and the body only when the condition holds, so the
    # bound expires mid-body, which requests raises exactly like this (requests/models.py, iter_content).
    container = MagicMock()
    container.wait.side_effect = requests.exceptions.ConnectionError(
        urllib3.exceptions.ReadTimeoutError(MagicMock(), "/containers/web/wait", "Read timed out.")
    )
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web")
    assert (result["met"], result["timed_out"]) == (False, True)


def test_wait_container_still_raises_a_real_connection_failure():
    container = MagicMock()
    container.wait.side_effect = requests.exceptions.ConnectionError("Connection aborted.")
    with _patch() as mock_client, pytest.raises(requests.exceptions.ConnectionError, match="aborted"):
        mock_client.return_value.containers.get.return_value = container
        wait_container("web")


@pytest.mark.parametrize(
    ("until", "running", "expected"),
    [
        ("not-running", False, (True, False, 3)),
        ("not-running", True, (False, True, None)),
        ("next-exit", False, (False, True, None)),
        ("removed", False, (False, True, None)),
    ],
)
def test_wait_container_with_a_zero_timeout_checks_once_without_the_daemon_wait(until, running, expected):
    # requests refuses a zero timeout with a builtin ValueError, so the daemon's wait must not be called.
    container = MagicMock()
    container.attrs = {"State": {"Running": running, "ExitCode": 3, "Error": ""}}
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until=until, timeout_seconds=0)
    container.wait.assert_not_called()
    assert (result["met"], result["timed_out"], result["status_code"]) == expected


def test_wait_container_surfaces_daemon_error_message():
    container = MagicMock()
    container.wait.return_value = {"StatusCode": 137, "Error": {"Message": "oom"}}
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="next-exit")
    assert result["status_code"] == 137
    assert result["error"] == "oom"
    container.wait.assert_called_once_with(timeout=600, condition="next-exit")


def test_container_export_needs_a_dest_path(on_the_wire):
    with pytest.raises(ToolError, match="dest_path"):
        on_the_wire("container_export", {"id_or_name": "web"})


def test_container_archive_get():
    container = MagicMock()
    container.get_archive.return_value = (iter([b"tar"]), {"name": "etc"})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = container_archive_get("web", "/etc")
    assert result == {"archive": b"tar", "stat": {"name": "etc"}}


def test_container_archive_get_raises_when_max_bytes_exceeded():
    container = MagicMock()
    container.get_archive.return_value = (iter([b"x" * 50, b"x" * 60]), {"name": "etc"})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        with pytest.raises(ToolInputError, match="exceeded max_bytes=100"):
            container_archive_get("web", "/etc", max_bytes=100)


def test_container_archive_put_rejects_ambiguous_source(tmp_path):
    src = tmp_path / "payload.tar"
    src.write_bytes(b"archive-bytes")
    with pytest.raises(ToolInputError, match="exactly one"):
        container_archive_put("web", "/dest")
    with pytest.raises(ToolInputError, match="exactly one"):
        container_archive_put("web", "/dest", data=b"tar", from_file=str(src))


def test_container_archive_put():
    container = MagicMock()
    container.put_archive.return_value = True
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        assert container_archive_put("web", "/etc", b"tar") is True
    container.put_archive.assert_called_once_with("/etc", b"tar")


# ---------- file-path archive variants ----------


def test_container_export_to_dest_path_streams_and_returns_metadata(tmp_path):
    container = MagicMock()
    container.export.return_value = iter([b"aa", b"bbb"])
    dest = tmp_path / "ct.tar"
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = container_export("web", dest_path=str(dest))
    assert dest.read_bytes() == b"aabbb"
    assert result == {"path": str(dest), "bytes_written": 5}


def test_container_export_to_dest_path_refuses_existing(tmp_path):
    dest = tmp_path / "ct.tar"
    dest.write_bytes(b"old")
    container = MagicMock()
    container.export.return_value = iter([b"new"])
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        with pytest.raises(ToolInputError):
            container_export("web", dest_path=str(dest))


def test_container_archive_get_to_file_writes_and_returns_stat(tmp_path):
    container = MagicMock()
    container.get_archive.return_value = (iter([b"tar", b"data"]), {"name": "etc", "size": 7})
    dest = tmp_path / "etc.tar"
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = container_archive_get_to_file("web", "/etc", str(dest))
    assert dest.read_bytes() == b"tardata"
    assert result == {"path": str(dest), "bytes_written": 7, "stat": {"name": "etc", "size": 7}}


def test_container_archive_put_from_file_streams_handle(tmp_path):
    src = tmp_path / "payload.tar"
    src.write_bytes(b"archive-bytes")
    container = MagicMock()
    container.put_archive.return_value = True
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        assert container_archive_put("web", "/dest", from_file=str(src)) is True
    call = container.put_archive.call_args
    assert call.args[0] == "/dest"
    assert hasattr(call.args[1], "read")  # an open file handle, not raw bytes


# ---------- wait_container(until="healthy") ----------


def _health_container(*states: dict) -> MagicMock:
    """A mock container whose attrs advance through `states` on each reload() call."""
    container = MagicMock()
    container.attrs = states[0]
    seq = {"i": 0}

    def _reload():
        container.attrs = states[min(seq["i"], len(states) - 1)]
        seq["i"] += 1

    container.reload.side_effect = _reload
    return container


def test_wait_container_healthy_returns_when_healthy():
    container = _health_container({"State": {"Status": "running", "Health": {"Status": "healthy"}}})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="healthy", timeout_seconds=5)
    assert result["met"] is True
    assert result["health"] == "healthy"
    assert result["timed_out"] is False
    container.reload.assert_called()


def test_wait_container_healthy_polls_through_starting():
    container = _health_container(
        {"State": {"Status": "running", "Health": {"Status": "starting"}}},
        {"State": {"Status": "running", "Health": {"Status": "healthy"}}},
    )
    with _patch() as mock_client, patch("docker_mcp.backend.containers.time.sleep") as sleep:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="healthy", timeout_seconds=10, poll_interval=0.01)
    assert result["met"] is True
    assert container.reload.call_count == 2  # starting, then healthy
    sleep.assert_called_once()  # slept once between the two polls


def test_wait_container_healthy_reports_unhealthy():
    container = _health_container({"State": {"Status": "running", "Health": {"Status": "unhealthy"}}})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="healthy", timeout_seconds=5)
    assert result["met"] is False
    assert result["health"] == "unhealthy"


def test_wait_container_healthy_stops_if_container_exits():
    container = _health_container({"State": {"Status": "exited", "Health": {"Status": "starting"}}})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("batch", until="healthy", timeout_seconds=5)
    assert result["met"] is False
    assert result["status"] == "exited"


def test_wait_container_healthy_no_healthcheck_returns_promptly():
    # Running container with no Health key (no HEALTHCHECK): return at once, health=None.
    container = _health_container({"State": {"Status": "running"}})
    with _patch() as mock_client, patch("docker_mcp.backend.containers.time.sleep") as sleep:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="healthy", timeout_seconds=5)
    assert result["met"] is False
    assert result["health"] is None
    assert result["status"] == "running"
    sleep.assert_not_called()  # did not poll-wait


def test_wait_container_healthy_times_out():
    container = _health_container({"State": {"Status": "running", "Health": {"Status": "starting"}}})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="healthy", timeout_seconds=0.0)  # deadline already passed
    assert result["met"] is False
    assert result["timed_out"] is True
    assert result["health"] == "starting"


def test_wait_container_healthy_sleep_bounded_by_timeout():
    # A poll_interval far larger than the timeout must NOT push the total wait past the timeout:
    # the sleep is clamped to the remaining time, so this returns in ~timeout, not ~poll_interval.
    container = _health_container({"State": {"Status": "running", "Health": {"Status": "starting"}}})
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        started = time.monotonic()
        result = wait_container("web", until="healthy", timeout_seconds=0.05, poll_interval=100)
        elapsed = time.monotonic() - started
    assert result["timed_out"] is True
    assert elapsed < 2.0, f"sleep overshot the timeout ({elapsed:.2f}s); should be bounded near 0.05s"


def test_wait_container_healthy_rejects_nonpositive_poll_interval():
    with pytest.raises(ToolInputError, match="poll_interval"):
        wait_container("web", until="healthy", poll_interval=0)


def _log_container(*log_outputs: bytes) -> MagicMock:
    """A mock container whose logs() output advances through `log_outputs` on each call."""
    container = MagicMock()
    container.logs.side_effect = list(log_outputs)
    return container


def test_wait_container_log_match_finds_existing_line():
    container = _log_container(b"starting up\nREADY\n")
    with _patch() as mock_client, patch("docker_mcp.backend.containers.time.sleep") as sleep:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="log-match", pattern="READY", timeout_seconds=5)
    assert result["met"] is True
    assert result["matched_line"] == "READY"
    sleep.assert_not_called()


def test_wait_container_log_match_polls_until_line_appears():
    container = _log_container(b"starting up\n", b"starting up\nREADY\n")
    with _patch() as mock_client, patch("docker_mcp.backend.containers.time.sleep") as sleep:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="log-match", pattern="READY", timeout_seconds=5, poll_interval=0.01)
    assert result["met"] is True
    assert container.logs.call_count == 2
    sleep.assert_called_once()


def test_wait_container_log_match_is_substring_by_default_not_regex():
    # A literal-looking-but-regex-special pattern must be treated as a plain substring by default.
    container = _log_container(b"cost: $5.00 (ok)\n")
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="log-match", pattern="$5.00 (ok)", timeout_seconds=5)
    assert result["met"] is True


def test_wait_container_log_match_regex_opt_in():
    container = _log_container(b"error code: 42\n")
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="log-match", pattern=r"error code: \d+", regex=True, timeout_seconds=5)
    assert result["met"] is True
    assert result["matched_line"] == "error code: 42"


def test_wait_container_log_match_regex_false_treats_special_chars_literally():
    # Without regex=True, a regex metacharacter in `pattern` must not be interpreted specially.
    container = _log_container(b"no digits here\n")
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="log-match", pattern=r"\d+", timeout_seconds=0.0)
    assert result["met"] is False  # literal backslash-d-plus isn't in the log


def test_wait_container_log_match_times_out():
    container = _log_container(b"still waiting\n")
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", until="log-match", pattern="READY", timeout_seconds=0.0)
    assert result["met"] is False
    assert result["timed_out"] is True
    assert result["matched_line"] is None


def test_wait_container_log_match_returns_promptly_when_container_exits_unmatched():
    # A container that exits without ever printing the pattern must not poll to the full
    # timeout — there are no further logs coming, so this should return immediately.
    container = _log_container(b"still waiting\n")
    container.attrs = {"State": {"Status": "exited"}}
    with _patch() as mock_client, patch("docker_mcp.backend.containers.time.sleep") as sleep:
        mock_client.return_value.containers.get.return_value = container
        started = time.monotonic()
        result = wait_container("web", until="log-match", pattern="READY", timeout_seconds=60)
        elapsed = time.monotonic() - started
    assert result["met"] is False
    assert result["timed_out"] is False
    assert result["status"] == "exited"
    sleep.assert_not_called()
    assert elapsed < 2.0, f"should return promptly on exit, not poll toward the 60s timeout ({elapsed:.2f}s)"


def test_wait_container_log_match_requires_pattern():
    with pytest.raises(ToolInputError, match="pattern"):
        wait_container("web", until="log-match")


def test_wait_container_log_match_rejects_nonpositive_poll_interval():
    with pytest.raises(ToolInputError, match="poll_interval"):
        wait_container("web", until="log-match", pattern="x", poll_interval=0)


def test_a_bad_timeout_says_what_is_wrong_on_the_wire(on_the_wire):
    """`timeout_seconds` is validated unconditionally, before the daemon is touched, so this is a
    pure caller mistake and the model needs the bound in order to correct it. (`poll_interval` is
    checked only for the `healthy`/`log-match` modes, which is why this uses the timeout instead.)"""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    with pytest.raises(ToolError) as excinfo:
        on_the_wire("system_wait", {"kind": "container", "target": "x", "until": "not-running", "timeout_seconds": -1})
    assert not isinstance(excinfo.value, UnexpectedToolError)
    assert "timeout_seconds must be >= 0" in str(excinfo.value)
