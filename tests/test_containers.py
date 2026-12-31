import threading
import time
from unittest.mock import MagicMock, patch

import docker.errors
import pytest
import requests.exceptions
import urllib3.exceptions
from docker.errors import APIError, NotFound

from docker_mcp.backend.containers import (
    _wait_container,
    container_commit,
    container_create,
    container_exec,
    container_kill,
    container_pause,
    container_prunable,
    container_remove,
    container_rename,
    container_restart,
    container_start,
    container_stop,
    container_unpause,
    container_update,
    container_wait,
)
from docker_mcp.exceptions import OperationCancelledError, RemoteFailureError, StateUnreadError, ToolInputError


def wait_container(
    id_or_name, until="not-running", timeout_seconds=600.0, poll_interval=2.0, pattern=None, regex=False
):
    """The container helper with defaults, so that a case says only what it is about."""
    return _wait_container(id_or_name, until, timeout_seconds, poll_interval, pattern=pattern, regex=regex)


def _patch():
    return patch("docker_mcp.backend.containers._get_client")


def _document(status="running", **more):
    return {"Id": "abc", "Name": "/web", "State": {"Status": status}, **more}


@pytest.fixture
def container():
    """A container as docker-py gives it, and the client that finds it."""
    found = MagicMock(id="abc", attrs=_document())
    found.name = "web"
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = found
        mock_client.return_value.containers.create.return_value = found
        found.client = mock_client.return_value
        yield found


# ---------- making one ----------


def test_a_container_is_made_with_docker_pys_options_and_its_provenance(container):
    options = {"name": "web", "labels": {"team": "infra", "docker-mcp-server.tool": "mine"}}
    assert container_create("nginx", ["nginx", "-t"], options) == {"document": container.attrs, "warnings": []}
    args, kwargs = container.client.containers.create.call_args
    assert (args, kwargs["name"]) == (("nginx", ["nginx", "-t"]), "web")
    # A label the caller gives wins over the one of the same name.
    assert kwargs["labels"]["docker-mcp-server.managed"] == "true"
    assert (kwargs["labels"]["team"], kwargs["labels"]["docker-mcp-server.tool"]) == ("infra", "mine")
    assert options["labels"] == {"team": "infra", "docker-mcp-server.tool": "mine"}


@pytest.mark.parametrize(
    ("volume", "mount"),
    [
        ("/srv/a:/a", {"Source": "/srv/a", "ReadOnly": False}),
        ("/srv/a:/a:ro", {"Source": "/srv/a", "ReadOnly": True}),
        ("/srv/a:/a:rw,cached", {"Source": "/srv/a", "ReadOnly": False, "Consistency": "cached"}),
        ("/srv/a:/a:ro,rslave", {"Source": "/srv/a", "ReadOnly": True, "BindOptions": {"Propagation": "rslave"}}),
        ("C:\\srv:/a:ro", {"Source": "C:\\srv", "ReadOnly": True}),
        # Volumes, a pipe, what only a volume can have, and what is Docker's to refuse.
        *((each, None) for each in ("data:/a:ro", "/a", "//./pipe/docker_engine://./pipe/x", "/srv/a:/a:ro,z")),
        *((each, None) for each in ("/srv/a:/a:ro,rw", "./a:/a", "/srv/a:/a:new")),
    ],
)
def test_a_hosts_folder_is_mounted_so_that_docker_refuses_one_that_is_not_there(container, volume, mount):
    container_create("app", extra_kwargs={"volumes": [volume], "mounts": [{"Target": "/b"}]})
    given = container.client.containers.create.call_args.kwargs
    if mount is None:
        assert (given["volumes"], given["mounts"]) == ([volume], [{"Target": "/b"}])
    else:
        assert "volumes" not in given
        assert given["mounts"] == [{"Target": "/b"}, {"Target": "/a", "Type": "bind"} | mount]


def test_a_folder_that_is_not_there_is_named_as_it_was_given(container):
    said = 'invalid mount config for type "bind": bind source path does not exist: /host_mnt/srv/a'
    container.client.containers.create.side_effect = APIError("400", MagicMock(status_code=400), said)
    with pytest.raises(ToolInputError, match="'/srv/a' is not there on the Docker host.*Nothing was made"):
        container_create(
            "app", extra_kwargs={"volumes": {"/a": {"bind": "/x"}, "/srv/a": {"bind": "/a", "mode": "ro"}}}
        )
    container.client.containers.create.side_effect = APIError("400", MagicMock(status_code=400), "something else")
    with pytest.raises(APIError):
        container_create("app", extra_kwargs={"volumes": ["/srv/a:/a"]})


@pytest.mark.parametrize("created_by", ["container_create", "container_run"])
def test_the_provenance_label_names_what_made_it(container, created_by):
    container_create("nginx", created_by=created_by)
    assert container.client.containers.create.call_args.kwargs["labels"]["docker-mcp-server.tool"] == created_by


def test_a_missing_image_is_pulled_for_its_platform_then_the_container_made(container):
    client = container.client
    client.containers.create.side_effect = [docker.errors.ImageNotFound("no such image"), container]
    assert container_create("alpine:3", extra_kwargs={"platform": "linux/arm64"})["document"] == container.attrs
    client.images.pull.assert_called_once_with("alpine:3", platform="linux/arm64")
    assert client.containers.create.call_count == 2


def test_what_docker_warned_of_is_kept_though_docker_py_drops_it():
    # docker-py's own client, so that it is its own `create` this listens to.
    client = docker.DockerClient(base_url="tcp://127.0.0.1:1", version="1.44")
    answers = [{"Id": "abc", "Warnings": ["OomKillDisable discarded."]}, {"Id": "abc", "Warnings": None}]
    with (
        patch("docker_mcp.backend.containers._get_client", return_value=client),
        patch.object(client.api, "create_container", side_effect=answers) as asked,
        patch.object(client.api, "inspect_container", return_value=_document()),
    ):
        assert container_create("alpine", "true") == {
            "document": _document(),
            "warnings": ["OomKillDisable discarded."],
        }
        # Nothing of one is left for the next.
        assert container_create("alpine")["warnings"] == []
        assert client.api.create_container is asked
        assert client.containers.client is client


def test_what_docker_warned_of_an_update_is_kept(container):
    container.update.return_value = {"Warnings": ["limit discarded"]}
    assert container_update("web", {"cpu_shares": 512}).get("warnings") == ["limit discarded"]
    container.update.return_value = {"Warnings": None}
    assert "warnings" not in container_update("web", {"cpu_shares": 512})


def test_an_option_docker_py_does_not_have_is_the_callers_to_correct(container):
    refusal = TypeError("got an unexpected keyword argument 'colour'")
    container.client.containers.create.side_effect = refusal
    with pytest.raises(ToolInputError, match="colour"):
        container_create("alpine", extra_kwargs={"colour": "red"})
    container.update.side_effect = refusal
    with pytest.raises(ToolInputError, match="colour"):
        container_update("web", {"colour": "red"})


# ---------- changing one ----------

CHANGES = {
    "start": (lambda: container_start("web"), {}),
    "stop": (lambda: container_stop("web", 5), {"timeout": 5}),
    "restart": (lambda: container_restart("web", 30), {"timeout": 30}),
    "kill": (lambda: container_kill("web", "HUP"), {"signal": "HUP"}),
    "pause": (lambda: container_pause("web"), {}),
    "unpause": (lambda: container_unpause("web"), {}),
    "update": (lambda: container_update("web", {"cpu_shares": 512}), {"cpu_shares": 512}),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_gives_the_container_before_and_after(container, name):
    before, after = container.attrs, _document("exited")
    container.reload.side_effect = lambda: setattr(container, "attrs", after)
    call, passed = CHANGES[name]
    assert call() == {"before": before, "after": after}
    getattr(container, name).assert_called_once_with(**passed)


def test_renaming(container):
    container_rename("web", "api")
    container.rename.assert_called_once_with("api")


@pytest.mark.parametrize("name", CHANGES)
def test_a_container_gone_after_the_change_is_an_answer_and_a_change_that_failed_is_not(container, name):
    # One that removes itself is gone as soon as it stops, though what was asked for was done.
    container.reload.side_effect = docker.errors.NotFound("gone")
    call, _ = CHANGES[name]
    assert call() == {"before": container.attrs, "after": None}
    getattr(container, name).side_effect = APIError("refused")
    with pytest.raises(APIError, match="refused"):
        call()


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_whose_result_cannot_be_read_is_not_said_to_have_failed(container, name):
    # Told that it failed, an agent would do it again.
    container.reload.side_effect = ConnectionResetError(54, "reset")
    with pytest.raises(StateUnreadError, match="it was done, but the state of 'web' afterwards could not be read"):
        CHANGES[name][0]()
    getattr(container, name).assert_called_once()


@pytest.mark.parametrize(("own", "asked", "given"), [(None, None, 10), (90, None, 90), (90, 5, 5), (90, 0, 0)])
@pytest.mark.parametrize("name", ["stop", "restart"])
def test_a_container_has_the_time_to_stop_it_is_set_to_have(container, name, own, asked, given):
    container.attrs = _document(Config={"StopTimeout": own})
    {"stop": container_stop, "restart": container_restart}[name]("web", asked)
    getattr(container, name).assert_called_once_with(timeout=given)


def test_nothing_is_done_when_what_was_there_cannot_be_redacted(container):
    # Done first, a removal would be reported as having failed.
    with patch("docker_mcp.backend.containers.redact_arrival", side_effect=RemoteFailureError("cannot")):
        for call in (lambda: container_remove("web"), *(call for call, _ in CHANGES.values())):
            with pytest.raises(RemoteFailureError):
                call()
    container.remove.assert_not_called()
    for name in CHANGES:
        getattr(container, name).assert_not_called()


def test_removing(container):
    assert container_remove("web", anonymous_volumes=True, force=True) == container.attrs
    container.remove.assert_called_once_with(v=True, force=True)


def test_committing(container):
    container.commit.return_value.attrs = {"Id": "img1"}
    assert container_commit("web", "myrepo", "v1", changes=["ENV A=b"]) == {"Id": "img1"}
    container.commit.assert_called_once_with(
        repository="myrepo", tag="v1", message=None, author=None, changes=["ENV A=b"], pause=True
    )


# ---------- what a prune would remove ----------


def _entry(name, created=100, **labels):
    return {"Id": name, "Names": [f"/{name}"], "Created": created, "Labels": labels}


def _prunable(container, *entries, **arguments):
    container.client.api.containers.return_value = list(entries)
    container.client.info.return_value = {"SystemTime": "2026-01-02T04:00:00Z"}
    found = container_prunable(**arguments)
    assert found["read_at"] == "2026-01-02T04:00:00Z"
    return [entry["Id"] for entry in found["containers"]], container.client.api.containers


def test_only_stopped_containers_can_be_pruned_and_their_sizes_are_read(container):
    found, asked = _prunable(container, _entry("a"), filters={"label": ["x"]})
    assert found == ["a"]
    stopped, others = asked.call_args_list
    assert stopped.kwargs == {
        "all": True,
        "size": True,
        "filters": {"label": ["x"], "status": ["created", "exited", "dead"]},
    }
    # Without sizes, which Docker takes long to work out for one that runs.
    assert others.kwargs == {"all": True, "filters": {"label": ["x"], "status": ["paused", "restarting", "running"]}}


def test_a_state_asked_for_narrows_a_prune_and_never_widens_it(container):
    _, asked = _prunable(container, filters={"status": ["exited", "running"]})
    assert asked.call_args.kwargs["filters"] == {"status": ["exited"]}
    asked.reset_mock()
    # No state at all would be every container to Docker.
    assert _prunable(container, _entry("a"), filters={"status": ["running"]})[0] == []
    asked.assert_not_called()


def test_prunes_own_filters_are_applied_here_as_its_list_has_neither(container):
    entries = (_entry("old", 100, keep="yes"), _entry("older", 50, keep="no"), _entry("new", 300))
    assert _prunable(container, *entries, until=200)[0] == ["old", "older"]
    assert _prunable(container, *entries, filters={"label!": ["keep"]})[0] == ["new"]
    found, asked = _prunable(container, *entries, filters={"label!": ["keep=yes"]})
    assert found == ["older", "new"]
    assert "label!" not in asked.call_args.kwargs["filters"]


# ---------- a command in one ----------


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


OUT, ERR = "stdout", "stderr"


def _exec(container, stream, exit_code: int | None = 0, **kwargs):
    """Run a command whose output is `stream`: what it wrote, the whole answer, and how long the call took."""
    api = container.client.api
    api.exec_create.return_value = {"Id": "exec123456789"}
    api.exec_start.return_value = stream
    api.exec_inspect.return_value = {"Running": False, "ExitCode": exit_code}
    started = time.monotonic()
    result = container_exec("web", ["sh", "-c", "echo ok"], **kwargs)
    return [(line["stream"], line["text"]) for line in result["lines"]], result, time.monotonic() - started


@pytest.fixture
def room(monkeypatch):
    """The most kept of each stream, made small enough to reach."""
    return lambda size: monkeypatch.setattr("docker_mcp.backend.containers.MAX_PAYLOAD_BYTES", size)


def test_a_command_gives_its_exit_code_and_both_streams_in_order(container):
    stream = _ExecStream([(b"o", None), (b"k\n", b"warn\n"), (b"done\n", None)])
    wrote, result, _ = _exec(container, stream, 3, user="app", working_dir="/srv", environment={"A": "b"})
    assert wrote == [(OUT, "ok"), (ERR, "warn"), (OUT, "done")]
    assert (result["id"], result["name"], result["exit_code"], result["cut"]) == ("abc", "web", 3, None)
    api = container.client.api
    assert api.exec_create.call_args.args == ("abc", ["sh", "-c", "echo ok"])
    assert api.exec_create.call_args.kwargs == {
        "tty": False,
        "privileged": False,
        "user": "app",
        "environment": ["A=b"],
        "workdir": "/srv",
    }
    assert api.exec_start.call_args.kwargs == {"tty": False, "stream": True, "demux": True}


@pytest.mark.parametrize(
    ("chunks", "wrote", "cut"),
    [
        ([(b"abcdefg", None), (b"h", None)], [(OUT, "abcdefgh")], False),  # exactly fills it: nothing was cut
        ([(b"abcdefg", None), (b"hi", None)], [(OUT, "abcdefgh")], True),  # one byte over: cut, and said so
        # A flood on stdout does not crowd out the stderr that says why, however late that comes.
        ([(b"123456789", None), (b"more", None), (None, b"fatal")], [(OUT, "12345678"), (ERR, "fatal")], True),
    ],
)
def test_each_stream_is_kept_up_to_a_size_of_its_own(container, room, chunks, wrote, cut):
    room(8)
    found, result, _ = _exec(container, _ExecStream(chunks))
    assert (found, bool(result["cut"]), result["exit_code"]) == (wrote, cut, 0)


def test_what_is_past_that_size_is_still_read_so_that_the_command_can_go_on(container, room):
    # One that nobody reads from stops in its tracks, and would never end.
    room(4)
    left = iter([(b"y" * 64, None)] * 100)
    _, result, _ = _exec(container, _ExecStream(left))
    assert next(left, None) is None
    assert result["exit_code"] == 0


@pytest.fixture
def _no_patience(monkeypatch):
    monkeypatch.setattr("docker_mcp.backend.containers._LOOK_SECONDS", 0.1)
    monkeypatch.setattr("docker_mcp.backend.containers._LAST_OUTPUT_SECONDS", 0.2)


@pytest.mark.usefixtures("_no_patience")
def test_a_command_has_ended_though_something_it_started_holds_its_output_open(container):
    stream = _ExecStream([(b"partial\n", None)], block=True)
    wrote, result, took = _exec(container, stream, 0)
    assert took < 5
    assert (wrote, result["exit_code"], result["cut"]) == ([(OUT, "partial")], 0, None)
    assert stream.closed.is_set()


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


@pytest.mark.usefixtures("_no_patience")
def test_a_stream_that_cannot_be_closed_is_not_read_once_the_call_has_returned(container):
    # On ssh:// it cannot be, and the reader thread must not go on draining the flood after the call returns.
    stream = _UnclosableFlood()
    _exec(container, stream)
    time.sleep(0.05)
    reads_after_return = stream.reads
    time.sleep(0.3)
    assert stream.reads <= reads_after_return + 1


def test_output_that_ends_before_its_command_does_was_cut_off(container):
    # docker-py takes a connection that was lost for the end of the output, and says nothing of it.
    api = container.client.api
    api.exec_create.return_value, api.exec_start.return_value = {"Id": "e"}, _ExecStream([(b"begun\n", None)])
    running = {"Running": True, "ExitCode": None}
    api.exec_inspect.side_effect = [running, running, {"Running": False, "ExitCode": 5}]
    result = container_exec("web", ["work"])
    assert (result["exit_code"], result["cut"]) == (5, "anything after the connection to Docker was lost")
    # One that had only just ended lost nothing.
    api.exec_start.return_value = _ExecStream([(b"begun\n", None)])
    api.exec_inspect.side_effect = [running, {"Running": False, "ExitCode": 5}]
    assert container_exec("web", ["work"])["cut"] is None


def test_output_that_stops_short_is_not_given_as_all_of_it(container):
    wrote, result, _ = _exec(container, _ExecStream([(b"begun\n", None)], error=APIError("stream broke")), 3)
    # How the command ended is known all the same, as that is asked for apart.
    assert (wrote, result["exit_code"]) == ([(OUT, "begun")], 3)
    assert "anything after reading it failed: stream broke" in (result["cut"] or "")


# ---------- waiting ----------


def test_a_container_is_waited_for_until_it_stops_however_long_that_takes(container):
    container.wait.side_effect = [requests.exceptions.ReadTimeout()] * 3 + [{"StatusCode": 3}]
    container_wait("web", threading.Event())
    # A few seconds at a time, so that being told to stop is soon seen.
    assert [call.kwargs for call in container.wait.call_args_list] == [{"timeout": 5, "condition": "not-running"}] * 4


def test_waiting_ends_when_it_is_told_to(container):
    container.wait.side_effect = requests.exceptions.ReadTimeout()
    stop = threading.Event()
    stop.set()
    with pytest.raises(OperationCancelledError, match="only the waiting has ended"):
        container_wait("web", stop)
    container.wait.assert_called_once()


def test_one_removed_between_two_looks_has_stopped(container):
    container.wait.side_effect = [requests.exceptions.ReadTimeout(), NotFound("no such container")]
    result = wait_container("web")
    assert (result["met"], result["status"], result["status_code"]) == (True, "removed", None)


def test_wait_container_rounds_fractional_timeout_up(container):
    container.wait.return_value = {"StatusCode": 0}
    wait_container("web", timeout_seconds=0.5)
    # int() would truncate 0.5 to an immediate 0s daemon timeout; the tool rounds up instead.
    container.wait.assert_called_once_with(timeout=1, condition="not-running")


def test_wait_container_rejects_negative_timeout():
    with pytest.raises(ToolInputError, match="timeout_seconds"):
        wait_container("web", timeout_seconds=-1)


def _late(failure):
    """The daemon's wait when its time runs out."""

    def wait(**_):
        time.sleep(0.03)
        raise failure

    return wait


def test_wait_container_returns_timed_out_instead_of_raising():
    container = MagicMock()
    container.wait.side_effect = _late(requests.exceptions.ReadTimeout("timed out"))
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", timeout_seconds=0.05)
    assert result["met"] is False
    assert result["timed_out"] is True
    assert result["status_code"] is None


def test_wait_container_treats_a_mid_body_read_timeout_as_a_timeout():
    # The Engine answers the wait with headers at once and the body only when the condition holds, so the
    # bound expires mid-body, which requests raises exactly like this (requests/models.py, iter_content).
    container = MagicMock()
    container.wait.side_effect = _late(
        requests.exceptions.ConnectionError(
            urllib3.exceptions.ReadTimeoutError(MagicMock(), "/containers/web/wait", "Read timed out.")
        )
    )
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        result = wait_container("web", timeout_seconds=0.05)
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
        result = wait_container("web", until="not-running")
    assert result["status_code"] == 137
    assert result["error"] == "oom"
    container.wait.assert_called_once_with(timeout=5, condition="not-running")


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
    """A running container whose log is each of `log_outputs` in turn as it is read again, and then stays."""
    container = MagicMock(id="abc", attrs=_document(), reads=0)
    container.name = "web"

    def logs(**asked):
        if not asked["stdout"]:
            return iter([])
        container.reads += 1
        return iter([log_outputs[min(container.reads, len(log_outputs)) - 1]])

    container.logs.side_effect = logs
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
    assert container.reads == 2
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


def test_a_line_logged_just_before_a_container_ended_is_not_missed():
    container = _log_container(b"still waiting\n", b"still waiting\nREADY\n")
    container.attrs = {"State": {"Status": "exited"}}
    with _patch() as mock_client:
        mock_client.return_value.containers.get.return_value = container
        assert wait_container("web", until="log-match", pattern="READY")["matched_line"] == "READY"


def test_wait_container_log_match_requires_pattern():
    with pytest.raises(ToolInputError, match="pattern"):
        wait_container("web", until="log-match")


def test_wait_container_log_match_rejects_nonpositive_poll_interval():
    with pytest.raises(ToolInputError, match="poll_interval"):
        wait_container("web", until="log-match", pattern="x", poll_interval=0)
