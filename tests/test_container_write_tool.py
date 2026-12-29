"""The `container_write` tool as a client calls it, on a Docker that answers from memory."""

import re
from unittest.mock import MagicMock

import pytest
import requests
import urllib3
from docker.errors import APIError, NotFound

from docker_mcp import _plans
from docker_mcp.tools import containers as tool
from tests.test_container_tool import Docker, daemon, daemons, made, wrote  # noqa: F401 - fixtures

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
    documents = iter(
        [
            state
            and container.attrs
            | {
                "State": dict(zip(("Status", "ExitCode"), state, strict=True)) | {"StartedAt": BEFORE},
                "RestartCount": count,
                "HostConfig": {"RestartPolicy": policy or {}},
            }
            for state, count in zip(states, restarts, strict=False)
        ]
    )

    def read(*_):
        document = next(documents)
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


@pytest.mark.parametrize(
    ("states", "restarts", "policy", "state"),
    [
        # Looked at once more a second later, since one that fails at once has by then.
        ([("running", 0), ("running", 0)], (0, 0), None, "exited (3) -> running"),
        ([("running", 0), ("exited", 1)], (0, 0), None, "exited (3) -> exited (1)"),
        # Ended by the first look, so there is no second.
        ([("exited", 0)], (0,), None, "exited (3) -> exited (0)"),
        ([("exited", 0)], (0,), "on-failure", "exited (3) -> exited (0)"),
        # Its policy is restarting it, which has shown already what it does.
        ([("restarting", 3)], (1,), "always", "exited (3) -> restarting (3), restarted 1 time"),
        ([("running", 0)], (2,), "always", "exited (3) -> running, restarted 2 times"),
        ([("running", 0), ("restarting", 3)], (0, 1), "always", "exited (3) -> restarting (3), restarted 1 time"),
        # It removed itself.
        ([None], (0,), None, "exited (3) -> removed"),
        ([("running", 0), None], (0, 0), None, "exited (3) -> removed"),
        ([("removing", 4)], (0,), None, "exited (3) -> removing (4)"),
    ],
)
@pytest.mark.parametrize("action", ["start", "restart"])
def test_a_start_says_what_came_of_it(web, write, monkeypatch, action, states, restarts, policy, state):
    slept = []
    monkeypatch.setattr(tool.time, "sleep", slept.append)
    web.attrs |= {"State": {"Status": "exited", "ExitCode": 3}, "RestartCount": 5}
    becomes(web, *states, restarts=restarts, policy=policy and {"Name": policy})
    found = write(action, container="web")
    assert found["state"] == state
    assert found.get("restart_policy") == (policy if states[-1] else None)
    assert len(slept) == len(states) - 1


def test_starting_one_that_runs_does_not_count_its_restarts_from_before(web, write):
    web.attrs["RestartCount"] = 5
    becomes(web, ("running", 0), ("running", 0), restarts=(5, 5), policy={"Name": "always"})
    assert write("start", container="web")["state"] == "running -> running"


@pytest.mark.parametrize(
    ("action", "after", "state"),
    [
        ("stop", ("exited", 0), "running -> exited (0)"),
        ("kill", ("exited", 137), "running -> exited (137)"),
        ("pause", ("paused", 0), "running -> paused"),
        ("unpause", ("running", 0), "running -> running"),
    ],
)
def test_each_change_gives_the_state_it_left(web, write, action, after, state):
    becomes(web, after)
    assert write(action, container="web") == {"name": "web", "id": "776562000000", "state": state}


def test_a_signal_is_given_a_moment_to_act(web, write):
    becomes(web, ("running", 0), ("exited", 0))
    assert write("kill", container="web", signal="TERM")["state"] == "running -> exited (0)"
    web.kill.assert_called_once_with(signal="TERM")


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
    assert write("create", image="app:1")["state"] == "running"
    becomes(web, ("exited", 4))
    assert write("run", image="app:1")["state"] == "exited (4)"


def test_a_new_container_gone_already_is_still_named(web, write):
    becomes(web, None)
    assert write("run", image="app:1", auto_remove=True) == {"name": "web", "id": "776562000000", "state": "removed"}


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


def test_one_that_cannot_start_is_removed_if_it_was_to_be(web, daemon, refused):  # noqa: F811
    web.start.side_effect = error(400, "no such binary")
    web.remove.side_effect = lambda **_: daemon.found.pop("web")
    assert "It was removed again." in refused("run", image="app:1", wait=True, auto_remove=True)
    web.remove.assert_called_once_with(v=True, force=False)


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
    assert found == {"name": "web", "id": "776562000000", "state": "exited (0)", "lines": ["out", "stderr: err"]}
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
    assert (found["state"], found["lines"]) == ("exited (0), then removed", ["out", "stderr: err"])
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
    assert (found["state"], found["lines"]) == ("running", ["out", "stderr: err"])
    assert found["still_running"].startswith("after 7 seconds: `container` logs has the rest")
    web.remove.assert_not_called()
    assert web.wait.call_args.kwargs["timeout"] == 7


def test_output_that_cannot_be_read_does_not_lose_the_exit_code_or_the_container(web, ends, write, refused):
    ends(0)
    web.logs.side_effect = error(500, "does not support reading")
    found = write("run", image="app:1", wait=True, auto_remove=True)
    assert found["state"] == "exited (0)"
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
    assert (found["state"], found["lines"]) == ("exited (0)", ["out", "stderr: err"])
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


def test_exec_gives_its_output_and_the_containers_state(daemon, write):  # noqa: F811
    found = write("exec", container="web", command="ls")
    assert found == {"name": "web", "id": "776562000000", "state": "running", "lines": ["ready", "stderr: careful"]}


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


# --- removing ----------------------------------------------------------------------------------------


def test_removing_one(web, write):
    assert write("remove", container="web", force=True)["state"] == "running -> removed"
    web.remove.assert_called_once_with(v=False, force=True)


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


def test_a_prune_removes_nothing_until_its_plan_is_given_back(stopped, write):
    planned = write("prune")
    assert planned["containers"][0] == {
        "name": "a",
        "id": "610000000000",
        "state": "exited (1)",
        "state_age": "2 days",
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
    plan = write("prune")["plan"]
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
    plan = write("prune")["plan"]
    racing = stopped.found["b"]

    def refuse(**_):
        racing.attrs["State"] = {"Status": "running", "StartedAt": AFTER}
        raise error(409, "container is running")

    racing.remove.side_effect = refuse
    assert write("prune", plan=plan)["left_alone"] == {"b": "started since it was listed; now running"}
    # Docker is what refuses, so it is never told to go ahead anyway.
    racing.remove.assert_called_once_with(v=False, force=False)


def test_one_gone_since_the_plan_is_said_to_be(stopped, write):
    plan = write("prune")["plan"]
    del stopped.found["b"]
    # The same name on another container, which was never on the plan.
    stopped.found["b"] = made("other")
    stopped.found["b"].entry["Names"] = ["/b"]
    done = write("prune", plan=plan)
    assert (done["removed"], done["already_gone"]) == (["a", "c"], ["b"])
    assert "b" in stopped.found


def test_one_that_cannot_be_removed_does_not_stop_the_rest_and_is_an_error(stopped, write, refused):
    plan = write("prune")["plan"]
    stopped.found["b"].remove.side_effect = error(500, "device busy")
    text = refused("prune", plan=plan)
    assert "2 of 3 were removed, freeing 4 KiB: a, c. Not removed: b: 500 Server Error: Reason" in text
    assert "device busy" in text
    assert set(stopped.found) == {"web", "b"}


def test_a_plan_no_longer_kept_removes_nothing_and_gives_another(stopped, write):
    plan = write("prune")["plan"]
    _plans._plans.clear()
    again = write("prune", plan=plan)
    assert again["note"].startswith(f"Plan {plan!r} is not kept here any more. This is a new one")
    assert again["plan"] != plan
    assert len(stopped.found) == 4


def test_a_prune_can_skip_the_plan(stopped, write, refused):
    assert "not both" in refused("prune", plan="p1", skip_plan=True)
    assert write("prune", skip_plan=True) == {"removed": ["a", "b", "c"], "freed": "6 KiB"}
    assert write("prune", skip_plan=True) == {"removed": [], "freed": "0 B"}


def test_there_may_be_nothing_to_prune(stopped, write):
    stopped.found = {}
    assert write("prune") == {
        "note": "Nothing matches, so there is nothing to remove.",
        "containers": [],
        "frees": "0 B",
    }


def test_a_long_plan_says_what_it_does_not_show(stopped, write, monkeypatch):
    monkeypatch.setattr(tool, "_PLAN_SHOWN", 1)
    planned = write("prune")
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


def test_a_plan_is_for_the_host_it_was_made_on(daemons, write, refused):  # noqa: F811
    for client in daemons.values():
        client.found = {"old": made("old", "exited", "Exited (0) 1 day ago")}
        client.found["old"].attrs["State"] = {"Status": "exited", "StartedAt": BEFORE}
    plan = write("prune", host="dev")["plan"]
    assert "is not kept here" in write("prune", host="prod", plan=plan)["note"]
    daemons["prod"].found["old"].remove.assert_not_called()
    assert write("prune", host="dev", plan=plan)["removed"] == ["old"]
    assert "`host` is required" in refused("prune")
    assert "one host at a time" in refused("prune", host="*")


@pytest.mark.parametrize("marker", ["ro", "nd"])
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
