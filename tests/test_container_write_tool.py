"""The `container_write` tool as a client calls it, on a Docker that answers from memory."""

import re
from datetime import datetime
from unittest.mock import MagicMock

import docker.errors
import pytest
import requests
import urllib3
from docker.errors import APIError, NotFound

from docker_mcp import _plans
from docker_mcp._words import age, moment
from docker_mcp.exceptions import RedactionResetError
from docker_mcp.tools import containers as tool
from tests.test_container_tool import Docker, daemon, daemons, made, wrote  # noqa: F401 - fixtures
from tests.test_files import stored_archive  # noqa: F401 - a fixture

BEFORE, AFTER = "2026-01-02T03:00:00Z", "2026-01-02T05:00:00Z"  # either side of the time the stand-in's clock says


@pytest.fixture
def write(ask):
    def call(action, **arguments):
        result = ask("container_write", action=action, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return call


@pytest.fixture
def refused(ask):
    def call(action, **arguments):
        result = ask("container_write", action=action, **arguments)
        assert result.is_error
        return result.content[0].text

    return call


def error(status, text):
    return APIError("failed", MagicMock(status_code=status, reason="Reason", url="http://localhost/v1/x"), text)


def becomes(container, *states, policy=None, restarts=(0, 0, 0)):
    """Have a container go through these states, one each time it is read after it is acted on; None is gone."""
    documents = [
        state
        and container.attrs
        | {
            "State": dict(zip(("Status", "ExitCode"), state, strict=True)) | {"StartedAt": BEFORE},
            "RestartCount": count,
            "HostConfig": {"RestartPolicy": policy or {}},
        }
        for state, count in zip(states, restarts, strict=False)
    ]

    def read(*_):
        # Its log is read of it as it was last seen.
        document = documents.pop(0) if len(documents) > 1 else documents[0]
        if document is None:
            raise NotFound("No such container")
        container.attrs = document
        return container

    def acted(*_, **__):
        container.reload.side_effect = read
        container.collection.get = read

    for name in ("start", "stop", "restart", "kill", "pause", "unpause", "update", "rename"):
        getattr(container, name).side_effect = acted
    return read


@pytest.fixture
def web(daemon):  # noqa: F811
    """The container `web`, whose later reads give what `becomes` was told."""
    container = daemon.found["web"]
    find = daemon.containers.get.side_effect

    def get(wanted):
        found = find(wanted)
        if found is container and container.reload.side_effect:
            return container.collection.get()
        return found

    daemon.containers.get.side_effect = get
    return container


# --- the state an action left it in ------------------------------------------------------------------

_UP = "Started, and still up a second later."
# What the stand-in has in its log.
_LOGGED = 'Last line logged like an error: "Error: boom".'
_LOST = "It failed or was stopped: Docker's events from then are no longer kept."
_ENDED = "Started, but did not stay up.  Exited with code 0."
_SINCE = f"Running for {age(moment(BEFORE))}."
_GONE = "Started, then stopped and was removed."


def _failed(code):
    return f"Started, but did not stay up.  Exited with code {code}.  {_LOST}  {_LOGGED}"


def _looping(code, count):
    policy = f"In a restart loop: restarted {count} by policy always."
    return f"Exited with code {code}.  {_LOST}  {policy}  {_LOGGED}"


@pytest.mark.parametrize(
    ("states", "restarts", "policy", "expected"),
    [
        # Looked at once more a second later, since one that fails at once has by then.
        ([("running", 0), ("running", 0)], (0, 0), None, {"state": "running", "status": f"{_UP}  {_LOGGED}"}),
        ([("running", 0), ("exited", 1)], (0, 0), None, {"state": "exited", "exit_code": 1, "status": _failed(1)}),
        # Ended by the first look, so there is no second.
        ([("exited", 0)], (0,), None, {"state": "exited", "exit_code": 0, "status": _ENDED}),
        ([("exited", 0)], (0,), "on-failure", {"state": "exited", "exit_code": 0, "status": _ENDED}),
        # Its policy is restarting it, which has shown already what it does.
        (
            [("restarting", 3)],
            (1,),
            "always",
            {"state": "restarting", "exit_code": 3, "restart_count": 1, "status": _looping(3, "once")},
        ),
        (
            [("running", 0)],
            (2,),
            "always",
            {
                "state": "running",
                "restart_count": 2,
                "status": f"{_SINCE}  Restarted 2 times by its restart policy.  {_LOGGED}",
            },
        ),
        (
            [("running", 0), ("restarting", 3)],
            (0, 1),
            "always",
            {"state": "restarting", "exit_code": 3, "restart_count": 1, "status": _looping(3, "once")},
        ),
        # It removed itself.
        ([None], (0,), None, {"state": "removed", "status": _GONE}),
        ([("running", 0), None], (0, 0), None, {"state": "removed", "status": _GONE}),
        ([("removing", 4)], (0,), None, {"state": "removing", "exit_code": 4, "status": _failed(4)}),
    ],
)
@pytest.mark.parametrize("action", ["start", "restart"])
def test_a_start_says_what_came_of_it(web, write, monkeypatch, action, states, restarts, policy, expected):
    slept = []
    monkeypatch.setattr(tool.time, "sleep", slept.append)
    web.attrs |= {"State": {"Status": "exited", "ExitCode": 3}, "RestartCount": 5}
    becomes(web, *states, restarts=restarts, policy=policy and {"Name": policy})
    found = write(action, container="web")
    if policy:
        expected = expected | {"restart_policy": policy}
    assert found == {"name": "web", "id": "776562000000", "state_before": "exited"} | expected
    # Not those between readings of the events.
    assert slept.count(tool._SETTLE_SECONDS) == len(states) - 1


def test_starting_one_that_runs_does_not_count_its_restarts_from_before(web, write):
    web.attrs["RestartCount"] = 5
    becomes(web, ("running", 0), ("running", 0), restarts=(5, 5), policy={"Name": "always"})
    found = write("start", container="web")
    assert (found["state_before"], found["state"]) == ("running", "running")
    assert found["status"].startswith("Already running, so not started.")
    assert "restart_count" not in found


@pytest.fixture
def happening(web, monkeypatch):
    """Have Docker record what an action did, at the time the stand-in's clock says."""

    def will(action):
        now = datetime.fromisoformat("2026-01-02T04:00:00Z").timestamp()
        first = {"stop": ["kill 15", "stop", "die 0"], "kill": ["kill 9", "die 137"]}.get(action, [action])
        events = [
            {"time": now + at, "Action": name, "Actor": {"ID": web.id, "Attributes": {key: code} if code else {}}}
            for at, (name, _, code) in enumerate(event.partition(" ") for event in ["start", *first])
            for key in ["signal" if name == "kill" else "exitCode"]
        ]
        events[0]["time"] -= 60
        monkeypatch.setattr("docker_mcp.backend.containers.system_events", lambda **_: events)

    return will


def test_a_change_is_not_lost_when_why_cannot_be_read(web, write, monkeypatch):
    def fails(**_):
        raise ConnectionResetError(54, "reset")

    monkeypatch.setattr("docker_mcp.backend.containers.system_events", fails)
    becomes(web, ("exited", 0))
    found = write("stop", container="web")
    assert (found["state"], found["status"]) == (
        "exited",
        "Exited with code 0.",
    )
    assert "reset" in found["unavailable"]["events"]


@pytest.mark.parametrize(
    ("action", "after", "expected"),
    [
        (
            "stop",
            ("exited", 0),
            {
                "state": "exited",
                "exit_code": 0,
                "status": "Stopped by `container_write`: exited by itself after SIGTERM.",
            },
        ),
        (
            "kill",
            ("exited", 137),
            {
                "state": "exited",
                "exit_code": 137,
                "status": "Killed by `container_write` with SIGKILL.",
            },
        ),
        (
            "pause",
            ("paused", 0),
            {
                "state": "paused",
                "status": "Paused by `container_write`.",
            },
        ),
        ("unpause", ("running", 0), {"state": "running", "status": "Running again."}),
    ],
)
def test_each_change_gives_the_state_it_left(web, write, happening, action, after, expected):
    becomes(web, after)
    happening(action)
    found = write(action, container="web")
    assert found == {"name": "web", "id": "776562000000", "state_before": "running"} | expected


def test_a_signal_is_given_a_moment_to_act(web, write):
    becomes(web, ("running", 0), ("exited", 0))
    assert write("kill", container="web", signal="TERM")["state"] == "exited"
    web.kill.assert_called_once_with(signal="TERM")


def logs(container, before, after=b""):
    """Have a container's log be `before`, and `after` too once it is sent a signal."""

    def read(**asked):
        sent = container.kill.called or container.stop.called
        lines = (before + (after if sent else b"")).splitlines(keepends=True)
        return wrote(b"".join(lines if asked["tail"] == "all" else lines[-asked["tail"] :]))(**asked)

    container.kill.reset_mock()
    container.stop.reset_mock()
    container.logs.side_effect = read


_BEGUN = b"2026-01-02T04:00:00.400000000Z started\n"


def test_a_signal_it_lives_through_is_said_to_be(web, write):
    becomes(web, ("running", 0), ("running", 0))
    logs(web, _BEGUN)
    found = write("kill", container="web", signal="HUP")
    assert found["status"] == "Still running a second after the signal.  Nothing logged since."
    assert "lines" not in found
    # Its logging driver gives no times, so there is no telling which lines are new.
    logs(web, b"started\n", b"routes loaded\n")
    found = write("kill", container="web", signal="HUP")
    assert found["status"] == "Still running a second after the signal."
    assert "lines" not in found


def test_a_signal_gives_what_was_logged_after_it(web, write, monkeypatch):
    # Docker can note the signal only once the container has answered it.
    sent = {"time": 1767326400, "timeNano": 1767326400_602000000, "Action": "kill"}
    sent |= {"Actor": {"ID": web.id, "Attributes": {"signal": "1"}}}
    monkeypatch.setattr("docker_mcp.backend.containers.system_events", lambda **_: [sent])
    becomes(web, ("running", 0), ("running", 0))
    loaded = b"2026-01-02T04:00:00.600000000Z routes loaded\n"
    for before in (_BEGUN, b""):
        logs(web, before, loaded)
        assert write("kill", container="web", signal="HUP")["lines"] == ["routes loaded"]
    logs(web, _BEGUN, b"".join(b"2026-01-02T04:00:01Z line %d\n" % number for number in range(60)))
    lines = write("kill", container="web", signal="HUP")["lines"]
    assert (len(lines), lines[-1]) == (20, "line 59")


@pytest.mark.parametrize("readable", [0, 2])
def test_a_log_that_cannot_be_read_around_a_signal_does_not_stop_it(web, write, readable):
    becomes(web, ("running", 0), ("running", 0))
    logs(web, _BEGUN)
    read, asked = web.logs.side_effect, []

    def fails(**options):
        asked.append(options)
        if len(asked) > readable:
            raise docker.errors.DockerException("no log")
        return read(**options)

    web.logs.side_effect = fails
    found = write("kill", container="web", signal="HUP")
    web.kill.assert_called_once_with(signal="HUP")
    assert "no log" in found["unavailable"]["lines"]
    assert "Nothing logged" not in found["status"]


@pytest.mark.parametrize(
    ("code", "signal", "given"), [(79, "", True), (0, "", False), (143, "", False), (137, "", False), (130, "2", False)]
)
def test_a_stop_gives_the_log_of_one_that_ended_in_an_error_of_its_own(web, write, code, signal, given):
    logs(web, b"2026-01-02T03:00:00Z started\n", b"2026-01-02T04:00:01Z could not save\n")
    web.attrs["Config"]["StopSignal"] = signal
    becomes(web, ("exited", code))
    assert write("stop", container="web").get("lines") == (["could not save"] if given else None)
    # It ended before this stop, which has nothing to do with why.
    assert "lines" not in write("stop", container="web")


@pytest.mark.parametrize("action", ["start", "restart"])
def test_a_start_that_fails_says_why_from_the_log(web, write, action):
    web.logs.side_effect = lambda **asked: iter([b"ready\nFATAL no such file: /data/x.db\n"] if asked["stderr"] else [])
    becomes(web, ("exited", 3))
    assert write(action, container="web")["status"].endswith(
        '  Last line logged like an error: "FATAL no such file: /data/x.db".'
    )


def test_a_restart_says_how_the_run_before_ended(web, write, monkeypatch):
    now = datetime.fromisoformat("2026-01-02T04:00:00Z").timestamp()
    happened = [("start", {}), ("kill", {"signal": "15"}), ("kill", {"signal": "9"}), ("stop", {})]
    happened += [("die", {"exitCode": "137"}), ("start", {}), ("restart", {})]
    events = [
        {"time": now + at, "Action": name, "Actor": {"ID": web.id, "Attributes": more}}
        for at, (name, more) in enumerate(happened)
    ]
    monkeypatch.setattr("docker_mcp.backend.containers.system_events", lambda **_: events)
    becomes(web, ("running", 0), ("running", 0))
    assert write("restart", container="web")["status"].startswith(f"Ignored SIGTERM, so killed after 1 s.  {_UP}")


def test_a_start_that_goes_well_says_what_that_rests_on(web, write):
    web.logs.side_effect = lambda **_: iter([])
    becomes(web, ("running", 0), ("running", 0))
    assert write("restart", container="web")["status"] == f"{_UP}  Nothing like an error logged.  No health check."


def test_the_log_is_read_only_for_what_starting_it_came_to(web, write):
    becomes(web, ("exited", 0))
    write("start", container="web")
    web.logs.assert_not_called()
    becomes(web, ("exited", 143))
    write("stop", container="web")
    # Only where it had got to before the signal, of each stream, and nothing of a stop that needs no explaining.
    assert [call.kwargs["tail"] for call in web.logs.call_args_list] == [2, 2]


def test_what_explains_a_state_is_with_it(web, write):
    web.attrs["State"] |= {"Status": "exited", "ExitCode": 137, "OOMKilled": True, "Error": "no space left"}
    found = write("start", container="web")
    assert (found["oom_killed"], found["error"], found["health"]) == (True, "no space left", "unhealthy")


@pytest.mark.parametrize("action", ["stop", "restart", "kill", "pause", "remove"])
def test_the_servers_own_container_is_not_one_it_will_stop(web, refused, monkeypatch, action):
    # Any of these would end the server, and the session with it, in the middle of the call.
    monkeypatch.setattr("docker_mcp.backend.system._self_container_id", web.id)
    assert "own container" in refused(action, container="web")
    getattr(web, action).assert_not_called()


# --- making one --------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["run", "create"])
def test_what_is_asked_for_reaches_docker(daemon, write, action):  # noqa: F811
    write(
        action,
        image="app:1",
        command=["serve"],
        name="web",
        environment={"A": "b"},
        ports=["8080:80", "127.0.0.1:53:53/udp", "[::1]:81:80", "443", "127.0.0.1::9"],
        volumes=["data:/data:ro"],
        network="shop",
        restart_policy="on-failure:3",
        mem_limit="512m",
        cpus=1.5,
        user="app",
        labels={"team": "a"},
        privileged=True,
        extra_kwargs={"cap_add": ["NET_ADMIN"], "tty": True},
    )
    args, kwargs = daemon.containers.create.call_args
    labels = kwargs.pop("labels")
    assert args == ("app:1", ["serve"])
    assert (labels["team"], labels["docker-mcp-server.tool"]) == ("a", f"container_{action}")
    assert kwargs == {
        "name": "web",
        "environment": {"A": "b"},
        "ports": {
            "80/tcp": [("", 8080), ("::1", 81)],
            "53/udp": [("127.0.0.1", 53)],
            "443/tcp": [("", None)],
            "9/tcp": [("127.0.0.1", None)],
        },
        "volumes": ["data:/data:ro"],
        "network": "shop",
        "restart_policy": {"Name": "on-failure", "MaximumRetryCount": 3},
        "mem_limit": "512m",
        "cpu_period": 100_000,
        "cpu_quota": 150_000,
        "user": "app",
        "privileged": True,
        "cap_add": ["NET_ADMIN"],
        "tty": True,
    }
    assert daemon.found["web"].start.called is (action == "run")


@pytest.mark.parametrize("action", ["run", "create"])
def test_a_new_container_is_shown_as_docker_has_it(web, write, action):
    more = {"CapAdd": ["CAP_NET_ADMIN"], "Memory": 64 * 1024 * 1024}
    web.attrs["Config"] |= {
        "Env": ["LEVEL=debug", "FROM_THE_IMAGE=1"],
        "Labels": {"team": "a", "docker-mcp-server.managed": "true"},
    }
    web.attrs |= {"HostConfig": more, "Path": "serve"}
    asked = {"environment": {"LEVEL": "debug"}, "labels": {"team": "a"}, "mem_limit": "64m", "command": "serve"}
    settings = write(action, image="app:1", **asked, extra_kwargs={"cap_add": ["NET_ADMIN"]})["settings"]
    assert settings.pop("limits")["memory"] == "64 MiB"
    assert settings == {
        "command": "serve",
        "environment": ["LEVEL=debug"],
        "labels": {"team": "a"},
        "other_settings": {"CapAdd": ["CAP_NET_ADMIN"]},
    }
    # Only what was asked for: the image and the server set the rest.
    assert write(action, image="app:1", environment=["LEVEL=debug"])["settings"] == {"environment": ["LEVEL=debug"]}
    assert "settings" not in write(action, image="app:1", name="web")


@pytest.mark.parametrize(
    ("arguments", "why"),
    [
        ({"ports": ["8080:80", "x:80"]}, "`ports.1` must be one port as `docker run -p` takes it"),
        ({"ports": ["8000-8010:80"]}, "`ports.0` must be one port"),
        ({"restart_policy": "sometimes"}, "`restart_policy`"),
        ({"name": "a", "extra_kwargs": {"name": "b"}}, "`name` given twice"),
        ({"timeout_seconds": 5}, "`timeout_seconds` is how long to `wait`"),
        ({"wait": True, "timeout_seconds": 51}, "less than or equal to 50"),
        ({"wait": True, "auto_remove": True, "restart_policy": "always"}, "`auto_remove` does not go with"),
        (
            {"wait": True, "auto_remove": True, "extra_kwargs": {"restart_policy": {"Name": "always"}}},
            "`auto_remove` does not go with",
        ),
        ({"wait": True, "extra_kwargs": {"auto_remove": True, "restart_policy": "always"}}, "does not go with"),
        ({"labels": {"a": "b"}, "extra_kwargs": {"labels": {"c": "d"}}}, "`labels` given twice"),
    ],
)
def test_a_container_that_could_not_be_as_asked_is_not_made(daemon, refused, arguments, why):  # noqa: F811
    assert why in refused("run", image="app:1", **arguments)
    daemon.containers.create.assert_not_called()


def test_labels_given_with_the_other_options_do_not_replace_the_servers_own(daemon, write):  # noqa: F811
    write("run", image="app:1", extra_kwargs={"labels": {"app": "x"}})
    labels = daemon.containers.create.call_args.kwargs["labels"]
    assert (labels["app"], labels["docker-mcp-server.managed"]) == ("x", "true")


def test_a_new_container_has_no_state_from_before(web, write):
    assert "state_before" not in write("create", image="app:1")
    becomes(web, ("exited", 4))
    found = write("run", image="app:1")
    assert found == {"name": "web", "id": "776562000000", "state": "exited", "exit_code": 4, "status": _failed(4)}


def test_a_new_container_gone_already_is_still_named(web, write):
    becomes(web, None)
    found = write("run", image="app:1", auto_remove=True)
    assert found == {"name": "web", "id": "776562000000", "state": "removed", "status": _GONE}


@pytest.mark.parametrize(("status", "again"), [(400, False), (500, True)])
def test_one_that_cannot_start_is_named_as_it_is_still_there(web, refused, status, again):
    web.start.side_effect = error(status, "no such binary")
    text = refused("run", image="app:1")
    assert "made but could not start" in text
    assert "no such binary" in text
    assert "still there, as 'web'" in text
    # What the call itself got wrong will be wrong again.
    assert ("Try again" in text) is again
    web.remove.assert_not_called()


@pytest.mark.parametrize("arguments", [{}, {"wait": True, "auto_remove": True}])
@pytest.mark.parametrize("settled", [False, True])
def test_one_that_started_is_never_said_not_to_have(web, refused, arguments, settled):
    """Whether its state cannot be read at once, or only at the second look."""
    reset = ConnectionResetError(54, "reset")
    if settled:
        becomes(web, ("running", 0))
        web.collection.get = MagicMock(side_effect=reset)
        started = web.start.side_effect

        def start(**_):
            started()
            web.collection.get = MagicMock(side_effect=reset)

        web.start.side_effect = start
    else:
        web.collection.get = MagicMock(return_value=web)
        web.reload.side_effect = reset
    text = refused("run", image="app:1", **arguments)
    assert "could not start" not in text
    assert "'web'" in text
    if not arguments:
        assert text.endswith("Do not repeat it: read its state first.")
    # `auto_remove` was asked for, and nothing will do it now.
    assert ("It is not removed by itself now" in text) == bool(arguments)
    web.remove.assert_not_called()


def test_what_was_done_is_told_though_the_containers_state_cannot_be_read(web, daemon, write, refused):  # noqa: F811
    reset = ConnectionResetError(54, "reset")
    daemon.containers.get.side_effect = [web, reset]
    found = write("exec", container="web", command="ls")
    assert (found["state"], found["lines"]) == ("unknown", ["ready", "stderr: careful"])
    assert "reset" in found["unavailable"]["state"]
    daemon.containers.get.side_effect = [web, reset]
    text = refused("commit", container="web", repository="app")
    assert "it made the image app:latest (bbbbbbbbbbbb)" in text
    assert "Do not repeat it" in text


def test_one_that_cannot_start_is_removed_if_it_was_to_be(web, daemon, refused):  # noqa: F811
    web.start.side_effect = error(400, "no such binary")
    web.remove.side_effect = lambda **_: daemon.found.pop("web")
    assert "It was removed again." in refused("run", image="app:1", wait=True, auto_remove=True)
    web.remove.assert_called_once_with(v=True, force=False)


@pytest.fixture
def warned(daemon):  # noqa: F811
    """Docker ignores a setting of every container it makes or changes, and says so."""

    def create(*_, **__):
        daemon.containers.client.api.create_container()
        return daemon.found["web"]

    daemon.api.create_container.return_value = {"Id": "x", "Warnings": ["limit discarded"]}
    daemon.containers.create.side_effect = create
    daemon.found["web"].update.return_value = {"Warnings": ["limit discarded"]}


def test_what_docker_warned_of_is_in_the_result(warned, web, ends, write):
    for action in ("create", "run"):
        assert write(action, image="app")["warnings"] == ["limit discarded"]
    assert write("update", container="web", cpus=1)["warnings"] == ["limit discarded"]
    ends(0)
    assert write("run", image="app", wait=True)["warnings"] == ["limit discarded"]


def test_what_docker_warned_of_is_in_a_failure_too(warned, web, ends, refused):
    ends(3)
    failed = refused("run", image="app", wait=True)
    assert "exit code 3" in failed
    assert failed.endswith("Docker warned as it was made: limit discarded")
    web.start.side_effect = error(400, "no such binary")
    for wait in (True, False):
        failed = refused("run", image="app", wait=wait)
        assert "no such binary" in failed
        assert failed.endswith("Docker warned as it was made: limit discarded")


def test_one_that_can_be_neither_started_nor_removed_is_named(web, refused):
    web.start.side_effect = error(500, "port in use")
    web.remove.side_effect = error(500, "device busy")
    text = refused("run", image="app:1", wait=True, auto_remove=True)
    assert "port in use" in text
    assert "may still be there, as 'web': " in text
    assert "device busy" in text


# --- running a command -------------------------------------------------------------------------------


@pytest.fixture
def ends(web):
    """Have `web` end with an exit code, or not at all."""

    def end(code, **state):
        if code is None:
            web.wait.side_effect = requests.exceptions.ReadTimeout()
            return
        web.wait.return_value = {"StatusCode": code}
        web.attrs["State"] = {"Status": "exited", "ExitCode": code, **state}

    web.logs.side_effect = wrote(b"2026-01-02T03:04:05Z out\n", b"2026-01-02T03:04:06Z err\n")
    return end


def test_waiting_for_a_run_gives_its_output(web, ends, write, daemon):  # noqa: F811
    ends(0)
    found = write("run", image="app:1", wait=True)
    ended = {"state": "exited", "exit_code": 0}
    assert found == {"name": "web", "id": "776562000000", **ended, "lines": ["out", "stderr: err"]}
    web.remove.assert_not_called()
    assert "auto_remove" not in daemon.containers.create.call_args.kwargs


@pytest.mark.parametrize("arguments", [{"auto_remove": True}, {"extra_kwargs": {"auto_remove": True}}])
def test_it_is_removed_only_once_its_output_is_read(web, ends, write, daemon, arguments):  # noqa: F811
    ends(0)
    order = []
    read = web.logs.side_effect
    web.logs.side_effect = lambda **asked: order.append("read") or read(**asked)
    web.remove.side_effect = lambda **_: order.append("remove")
    found = write("run", image="app:1", wait=True, **arguments)
    assert (found["state"], found["exit_code"], found["removed"]) == ("exited", 0, True)
    assert found["lines"] == ["out", "stderr: err"]
    assert order == ["read", "read", "remove"]
    # Docker's own would have it gone, output and all, before that could be read.
    assert "auto_remove" not in daemon.containers.create.call_args.kwargs


@pytest.mark.parametrize(("arguments", "kept"), [({}, "still there, as 'web'"), ({"auto_remove": True}, "was removed")])
def test_a_run_that_fails_is_an_error_with_its_output(ends, refused, arguments, kept):
    ends(3, OOMKilled=True, Error="killed")
    text = refused("run", image="app:1", wait=True, **arguments)
    assert text.endswith("Its output:\nout\nstderr: err")
    for part in ("exit code 3", kept, "ran out of memory", "Docker says: killed"):
        assert part in text


def test_a_run_past_the_time_limit_is_left_running_and_said_to_be(web, ends, write):
    ends(None)
    found = write("run", image="app:1", wait=True, auto_remove=True, timeout_seconds=7)
    assert web.wait.call_args.kwargs["timeout"] == 7
    assert (found["state"], found["lines"]) == ("running", ["out", "stderr: err"])
    assert not {"exit_code", "removed"} & found.keys()
    assert found["still_running"].startswith("after 7 seconds: `container` logs has the rest")
    # `auto_remove` was asked for, and nothing will do it now.
    assert found["still_running"].endswith("so remove it once it has ended")
    assert "remove it once" not in write("run", image="app:1", wait=True)["still_running"]
    web.remove.assert_not_called()


def test_output_that_cannot_be_read_does_not_lose_the_exit_code_or_the_container(web, ends, write, refused):
    ends(0)
    web.logs.side_effect = error(500, "does not support reading")
    found = write("run", image="app:1", wait=True, auto_remove=True)
    assert (found["state"], found["exit_code"]) == ("exited", 0)
    assert "removed" not in found
    assert "does not support reading" in found["unavailable"]["lines"]
    ends(3)
    text = refused("run", image="app:1", wait=True, auto_remove=True)
    assert "exit code 3" in text
    assert "could not be read" in text
    web.remove.assert_not_called()


def test_one_that_cannot_be_removed_afterwards_still_gives_its_output(web, ends, write):
    ends(0)
    web.remove.side_effect = error(500, "device busy")
    found = write("run", image="app:1", wait=True, auto_remove=True)
    assert (found["exit_code"], found["lines"]) == (0, ["out", "stderr: err"])
    assert "removed" not in found
    assert "device busy" in found["unavailable"]["auto_remove"]


@pytest.mark.parametrize(
    "failure",
    [
        error(500, "lost"),
        requests.exceptions.ConnectionError("lost"),
        ConnectionResetError(54, "lost"),
        urllib3.exceptions.ProtocolError("lost"),
    ],
)
def test_when_the_wait_itself_fails_the_container_is_named_and_kept(web, refused, failure):
    web.wait.side_effect = failure
    text = refused("run", image="app:1", wait=True, auto_remove=True)
    assert "'web' was started, but waiting for it failed" in text
    assert "lost" in text
    web.remove.assert_not_called()


def test_a_failed_run_blames_only_what_docker_does(ends, refused):
    ends(3)
    text = refused("run", image="app:1", wait=True)
    assert "exit code 3; it is still there, as 'web'. Its output:" in text


def test_the_volumes_docker_made_for_a_run_go_with_it(web, ends, write):
    ends(0)
    write("run", image="app:1", wait=True, auto_remove=True)
    web.remove.assert_called_once_with(v=True, force=False)


def test_a_runs_output_is_searched_and_paged_from_its_end(web, ends, write):
    ends(0)
    web.logs.side_effect = wrote(b"".join(b"line %d\n" % number for number in range(100)))
    assert write("run", image="app:1", wait=True, match="line 7", limit=2)["lines"] == ["line 78", "line 79"]


def test_exec_gives_its_output_and_the_containers_state(daemon, write):  # noqa: F811
    found = write("exec", container="web", command="ls")
    ended = {"state": "running", "exit_code": 0}
    assert found == {"name": "web", "id": "776562000000", **ended, "lines": ["ready", "stderr: careful"]}


def test_exec_output_can_be_searched_and_paged_without_running_it_again(daemon, write):  # noqa: F811
    daemon.wrote = [("stdout", f"line {number}") for number in range(100)]
    assert write("exec", container="web", command="ls", match="line 7", limit=2)["lines"] == ["line 78", "line 79"]
    daemon.api.exec_create.reset_mock()
    first = write("exec", container="web", command="ls", limit=2)
    earlier = write("exec", container="web", command="ls", limit=2, cursor=first["next_cursor"])
    assert (first["lines"], earlier["lines"]) == (["line 98", "line 99"], ["line 96", "line 97"])
    daemon.api.exec_create.assert_called_once()


def test_a_command_that_fails_is_an_error_with_the_end_of_its_output(daemon, refused, monkeypatch):  # noqa: F811
    daemon.api.exec_inspect.return_value = {"ExitCode": 7}
    text = refused("exec", container="web", command="ls")
    assert "exec of 'web' failed: exit code 7; the container is running. Its output:\nready\nstderr: careful" in text
    # Nothing went wrong in running it, so no advice is given that would be a guess.
    assert "ry again" not in text
    daemon.wrote = [("stdout", f"line {number}") for number in range(500)]
    text = refused("exec", container="web", command="ls")
    assert "The last 200 of its 500 lines of output:\nline 300\n" in text
    assert text.endswith("line 499")
    monkeypatch.setattr(tool, "_ERROR_CHARS", 20)
    assert refused("exec", container="web", command="ls").endswith(
        "The last 2 of its 500 lines of output:\nline 498\nline 499"
    )
    daemon.wrote = [("stdout", "x" * 30)]
    assert refused("exec", container="web", command="ls").endswith(f"Its output:\n{'x' * 20}... (10 more characters)")
    daemon.wrote = []
    assert refused("exec", container="web", command="ls").endswith("It wrote nothing.")


def test_a_command_still_running_is_an_answer_that_says_so(daemon, write, monkeypatch):  # noqa: F811
    daemon.api.exec_inspect.return_value = {"ExitCode": None}
    monkeypatch.setattr("docker_mcp.backend.containers.MAX_PAYLOAD_BYTES", 3)
    found = write("exec", container="web", command="yes")
    assert found["lines"] == ["rea", "stderr: car"]
    assert found["still_running"].startswith("when its output was cut: Docker cannot stop it")
    assert "cut" in found
    monkeypatch.undo()
    found = write("exec", container="web", command="sleep", timeout_seconds=7)
    assert found["still_running"].startswith("after 7 seconds: Docker cannot stop it")


# --- what it is --------------------------------------------------------------------------------------


def test_update_changes_what_is_given_and_shows_what_there_now_is(web, write, refused):
    web.attrs["HostConfig"] = {"Memory": 1 << 30, "RestartPolicy": {"Name": "always"}}
    found = write(
        "update", container="web", mem_limit="1g", cpus=0.5, restart_policy="always", extra_kwargs={"cpu_shares": 5}
    )
    web.update.assert_called_once_with(
        mem_limit="1g", cpu_period=100_000, cpu_quota=50_000, restart_policy={"Name": "always"}, cpu_shares=5
    )
    assert found["limits"] == {"memory_bytes": 1 << 30, "memory": "1 GiB"}
    assert found["restart_policy"] == "always"
    assert "give what to change" in refused("update", container="web")


@pytest.mark.parametrize(
    ("has", "asked", "both", "said"),
    [
        ((100, 200), {"mem_limit": "300m"}, 400, "keep its 100 MiB of swap"),
        # Docker would take this one, and leave it 50 MiB of swap.
        ((100, 200), {"mem_limit": "150m"}, 250, "keep its 100 MiB of swap"),
        ((100, 100), {"mem_limit": "300m"}, 300, "stay without swap"),
        ((100, 200), {"mem_limit": "50m"}, None, None),
        ((100, 200), {"mem_limit": "300m", "extra_kwargs": {"memswap_limit": -1}}, None, None),
        ((100, -1), {"mem_limit": "300m"}, None, None),
        ((0, 0), {"mem_limit": "300m"}, None, None),
        ((100, 200), {"cpus": 2}, None, None),
    ],
)
def test_more_memory_does_not_cost_a_container_its_swap(web, write, has, asked, both, said):
    memory, swap = (each << 20 if each > 0 else each for each in has)
    web.attrs["HostConfig"] = {"Memory": memory, "MemorySwap": swap}
    status = write("update", container="web", **asked)["status"]
    given = web.update.call_args.kwargs.get("memswap_limit")
    if both is None:
        assert given == (asked.get("extra_kwargs") or {}).get("memswap_limit")
        assert "swap" not in status
    else:
        assert given == both << 20
        assert status.endswith(f"Its limit of memory and swap together was raised too, to {said}.")


def test_a_cpu_limit_docker_py_cannot_change_is_said_to_be_one(web, refused):
    web.update.side_effect = error(409, "CPU Period cannot be updated as NanoCPUs has already been set")
    assert "`docker update --cpus 2` can, in a shell" in refused("update", container="web", cpus=2)
    # Any other refusal is Docker's own to word.
    web.update.side_effect = error(409, "Memory limit should be smaller than already set memoryswap limit")
    assert "memoryswap" in refused("update", container="web", cpus=2, mem_limit="1g")


def test_rename_and_commit_say_what_they_made(web, write):
    web.rename.side_effect = lambda name: setattr(web, "attrs", web.attrs | {"Name": f"/{name}"})
    found = write("rename", container="web", name="api")
    assert (found["name"], found["renamed_from"]) == ("api", "web")
    web.commit.return_value.attrs = {"Id": "sha256:" + "b" * 64, "RepoTags": ["app:v1"]}
    found = write("commit", container="web", repository="app", tag="v1", changes=["ENV A=b"], pause=False)
    assert (found["image"], found["image_id"], found["state"]) == ("app:v1", "b" * 12, "running")
    assert web.commit.call_args.kwargs["pause"] is False
    web.commit.return_value.attrs = {"Id": "sha256:" + "b" * 64, "RepoTags": []}
    assert write("commit", container="web")["image"] == "untagged"
    assert web.commit.call_args.kwargs["pause"] is True


# --- removing ----------------------------------------------------------------------------------------


def test_removing_one(web, write):
    found = write("remove", container="web", force=True)
    assert found == {"name": "web", "id": "776562000000", "state_before": "running", "state": "removed"} | {
        "status": "Removed.  It had no volumes."
    }
    web.remove.assert_called_once_with(v=False, force=True)


def test_what_became_of_its_volumes_is_said(web, daemon, write):  # noqa: F811
    unnamed = "ab" * 32
    web.attrs["Mounts"] = [
        {"Type": "volume", "Name": "data"},
        {"Type": "volume", "Name": unnamed},
        {"Type": "bind", "Source": "/srv"},
    ]
    daemon.volumes = MagicMock()
    found = write("remove", container="web")
    assert (found["status"], found["volumes_kept"]) == ("Removed.", ["data", unnamed])
    # Docker was asked to remove none, so there is nothing to ask it.
    daemon.volumes.get.assert_not_called()

    def get(name):
        if name == unnamed:
            raise NotFound("no such volume")

    daemon.volumes.get.side_effect = get
    found = write("remove", container="web", anonymous_volumes=True)
    assert (found["volumes_kept"], found["volumes_removed"]) == (["data"], [unnamed])
    daemon.volumes.get.side_effect = docker.errors.DockerException("no answer")
    found = write("remove", container="web", anonymous_volumes=True)
    assert (found["state"], "no answer" in found["unavailable"]["volumes"]) == ("removed", True)
    assert not {"volumes_kept", "volumes_removed"} & set(found)


def test_one_is_forced_only_when_that_is_asked_for(web, write):
    write("remove", container="web")
    web.remove.assert_called_once_with(v=False, force=False)


@pytest.fixture
def stopped(daemon):  # noqa: F811
    """Three stopped containers, `a` the largest, which go when removed.  `web` runs, on the network of `a`."""
    daemon.found = {name: made(name, "exited", "Exited (1) 2 days ago") for name in "bac"} | {"web": made("web")}
    for size, name in enumerate("cba", 1):
        container = daemon.found[name]
        container.attrs["State"] = {"Status": "exited", "ExitCode": 1, "StartedAt": BEFORE}
        container.entry["SizeRw"] = size * 1024
        container.remove.side_effect = lambda name=name, **_: daemon.found.pop(name)
    daemon.found["a"].entry["Labels"] = {"com.docker.compose.project": "shop"}
    daemon.found["web"].entry["HostConfig"] = {"NetworkMode": f"container:{daemon.found['a'].attrs['Id']}"}
    daemon.api.containers.side_effect = lambda **_: [
        {"Created": 1767323045, **container.entry} for name, container in daemon.found.items() if name != "web"
    ]
    return daemon


def test_a_prune_removes_what_matches_at_once(stopped, write):
    assert write("prune") == {"removed": ["a", "b", "c"], "freed": "6 KiB"}
    assert set(stopped.found) == {"web"}
    assert write("prune") == {"removed": [], "freed": "0 B"}


def test_a_dry_run_removes_nothing_until_its_plan_is_given_back(stopped, write):
    planned = write("prune", dry_run=True)
    assert planned["containers"][0] == {
        "name": "a",
        "id": "610000000000",
        "state": "exited",
        "exit_code": 1,
        "state_age": "2 days ago",
        "size": "3 KiB",
        "image": "app:1",
        "project": "shop",
        "network_used_by": ["web"],
    }
    assert [container["name"] for container in planned["containers"]] == ["a", "b", "c"]
    assert planned["frees"] == "6 KiB"
    assert f'`plan` "{planned["plan"]}"' in planned["note"]
    assert len(stopped.found) == 4
    # One that stopped after the plan was made is not on it.
    stopped.found["late"] = made("late", "exited", "Exited (0) 1 second ago")
    done = write("prune", plan=planned["plan"])
    assert done == {"removed": ["a", "b", "c"], "freed": "6 KiB"}
    assert set(stopped.found) == {"web", "late"}


@pytest.mark.parametrize(
    ("state", "now"),
    [
        ({"Status": "running", "StartedAt": AFTER}, "running"),
        ({"Status": "paused", "StartedAt": AFTER}, "paused"),
        # Stopped again, but it has done something since, which the plan did not show.
        ({"Status": "exited", "ExitCode": 0, "StartedAt": AFTER}, "exited (0)"),
    ],
)
def test_one_started_since_the_plan_is_left_and_the_rest_still_go(stopped, write, state, now):
    plan = write("prune", dry_run=True)["plan"]
    left = stopped.found["b"]
    left.attrs["State"] = state
    done = write("prune", plan=plan)
    assert done == {
        "removed": ["a", "c"],
        "freed": "4 KiB",
        "left_alone": {"b": f"started since it was listed; now {now}"},
    }
    left.remove.assert_not_called()


def test_one_started_as_it_was_being_removed_is_left_too(stopped, write):
    plan = write("prune", dry_run=True)["plan"]
    racing = stopped.found["b"]

    def refuse(**_):
        racing.attrs["State"] = {"Status": "running", "StartedAt": AFTER}
        raise error(409, "container is running")

    racing.remove.side_effect = refuse
    assert write("prune", plan=plan)["left_alone"] == {"b": "started since it was listed; now running"}
    # Docker is what refuses, so it is never told to go ahead anyway.
    racing.remove.assert_called_once_with(v=False, force=False)


def test_one_gone_since_the_plan_is_said_to_be(stopped, write):
    plan = write("prune", dry_run=True)["plan"]
    del stopped.found["b"]
    # The same name on another container, which was never on the plan.
    stopped.found["b"] = made("other")
    stopped.found["b"].entry["Names"] = ["/b"]
    done = write("prune", plan=plan)
    assert (done["removed"], done["already_gone"]) == (["a", "c"], ["b"])
    assert "b" in stopped.found


def test_one_that_cannot_be_removed_does_not_stop_the_rest_and_is_an_error(stopped, write, refused):
    plan = write("prune", dry_run=True)["plan"]
    stopped.found["b"].remove.side_effect = error(500, "device busy")
    text = refused("prune", plan=plan)
    assert "2 of 3 were removed, freeing 4 KiB: a, c. Not removed: b: 500 Server Error: Reason" in text
    assert "device busy" in text
    assert set(stopped.found) == {"web", "b"}


def test_a_plan_no_longer_kept_removes_nothing_and_gives_another(stopped, write):
    plan = write("prune", dry_run=True)["plan"]
    _plans._plans.clear()
    again = write("prune", plan=plan)
    assert again["note"].startswith(f"Plan {plan!r} is not kept here any more. This is a new one")
    assert again["plan"] != plan
    assert len(stopped.found) == 4


def test_a_plan_is_not_carried_out_as_a_dry_run(stopped, refused):
    assert "not both" in refused("prune", plan="p1", dry_run=True)
    assert len(stopped.found) == 4


def test_one_started_before_a_prune_reached_it_is_left(stopped, write):
    # Its state is read again before it goes, with or without a plan.
    stopped.found["b"].attrs["State"] = {"Status": "running", "StartedAt": AFTER}
    done = write("prune")
    assert (done["removed"], list(done["left_alone"])) == (["a", "c"], ["b"])


def test_there_may_be_nothing_to_prune(stopped, write):
    stopped.found = {}
    assert write("prune", dry_run=True) == {
        "note": "Nothing stopped matches, so there is nothing to remove.",
        "containers": [],
        "frees": "0 B",
    }


def test_a_prune_says_which_that_match_were_not_stopped(stopped, write, monkeypatch):
    stopped.found["pg"] = made("pg", "paused", "Up 5 minutes (Paused)")

    def listed(filters, **_):
        states = filters["status"]
        return [
            {"Created": 1767323045, **each.entry} for each in stopped.found.values() if each.entry["State"] in states
        ]

    stopped.api.containers.side_effect = listed
    others = {"web": "running", "pg": "paused"}
    planned = write("prune", project="shop", dry_run=True)
    assert planned["left_alone"] == others
    done = write("prune", project="shop")
    assert (done["removed"], done["left_alone"]) == (["a", "b", "c"], others)
    # None is left to remove, and those are still why something is there.
    assert write("prune", project="shop", dry_run=True)["left_alone"] == others
    # Everything that runs is no news where nothing was chosen.
    assert "left_alone" not in write("prune")
    monkeypatch.setattr(tool, "_LEFT_SHOWN", 1)
    assert write("prune", project="shop")["left_alone"] == {"web": "running", "and 1 more": "not stopped"}


def test_a_long_plan_says_what_it_does_not_show(stopped, write, monkeypatch):
    monkeypatch.setattr(tool, "_PLAN_SHOWN", 1)
    planned = write("prune", dry_run=True)
    assert ([container["name"] for container in planned["containers"]], planned["not_shown"]) == (["a"], 2)
    assert write("prune", plan=planned["plan"])["removed"] == ["a", "b", "c"]


def test_every_way_to_choose_reaches_docker(stopped, write, refused):
    write("prune", label="team", project="shop", filters={"exited": 3, "label!": "keep"}, until="24h")
    assert stopped.api.containers.call_args.kwargs["filters"] == {
        "exited": [3],
        "label": ["team", "com.docker.compose.project=shop"],
        "status": ["created", "exited", "dead"],
    }
    assert "did you mean `label`?" in refused("prune", filters={"labels": "x"})


# --- hosts and their markers -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "arguments", "part"),
    [
        ("start", {}, "container_past"),
        ("start", {}, "container_logs"),
        ("start", {}, "container_inspect"),
        ("exec", {"command": "ls"}, "container_inspect"),
        ("commit", {}, "container_inspect"),
        ("run", {"image": "app:1", "wait": True}, "container_logs"),
    ],
)
def test_an_answer_that_cannot_be_redacted_is_refused_whatever_was_done(
    web, ends, ask, monkeypatch, action, arguments, part
):
    """What an action did is otherwise told though a part cannot be read, but never by way of what may hold a secret."""
    if action == "run":
        ends(0)
    else:
        becomes(web, ("exited", 3) if part != "container_inspect" else ("running", 0), ("running", 0))
        arguments = {"container": "web", **arguments}

    def refuses(*_, **__):
        raise RedactionResetError("start again")

    monkeypatch.setattr(tool.backend, part, refuses)
    answer = ask("container_write", action=action, **arguments)
    assert answer.is_error
    assert "start again" in answer.content[0].text
    assert "Do not repeat it" not in answer.content[0].text


def test_a_plan_is_for_the_host_it_was_made_on(daemons, write, refused):  # noqa: F811
    for client in daemons.values():
        client.found = {"old": made("old", "exited", "Exited (0) 1 day ago")}
        client.found["old"].attrs["State"] = {"Status": "exited", "StartedAt": BEFORE}
    plan = write("prune", host="dev", dry_run=True)["plan"]
    assert "is not kept here" in write("prune", host="prod", plan=plan)["note"]
    daemons["prod"].found["old"].remove.assert_not_called()
    assert write("prune", host="dev", plan=plan)["removed"] == ["old"]
    assert "`host` is required" in refused("prune")
    assert "one host at a time" in refused("prune", host="*")


def test_one_that_cannot_start_is_removed_from_the_host_it_was_made_on(daemons, refused):  # noqa: F811
    for client in daemons.values():
        client.found["web"].start.side_effect = error(400, "no such binary")
    refused("run", host="prod", image="app:1", wait=True, auto_remove=True)
    daemons["prod"].found["web"].remove.assert_called_once()
    daemons["dev"].found["web"].remove.assert_not_called()


@pytest.mark.parametrize("marker", ["ro", "nd"])
@pytest.mark.usefixtures("stored_archive")
def test_a_hosts_marker_is_held_to_for_each_action(daemons, ask, configure_hosts, marker):  # noqa: F811
    from tests.test_tool_contract import EXAMPLES

    configure_hosts(f"dev=ssh://dev, prod=ssh://prod({marker})")
    destructive = {"kill", "remove", "prune"}
    for action, arguments in EXAMPLES["container_write"].items():
        answer = ask("container_write", action=action, host="prod", **arguments)
        stopped = marker == "ro" or action in destructive
        text = answer.content[0].text
        assert answer.is_error is stopped, (action, text)
        if stopped:
            assert re.search("read-only" if marker == "ro" else "non-destructive", text), action
