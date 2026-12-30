"""Every action of the `container_write` tool against a real daemon, and over SSH where a host is given to test with."""

import re
import time
import uuid

import pytest

from docker_mcp.backend.containers import container_inspect, container_list, container_remove, container_stop
from docker_mcp.backend.images import image_remove
from docker_mcp.backend.volumes import volume_remove
from docker_mcp.server import _tool_registry
from tests.integration.conftest import SSH_HOST
from tests.integration.test_stored_files import FILE_ACTIONS

_IMAGE = "alpine:3"
_FAILS = ["sh", "-c", "echo 'FATAL no such file' >&2; exit 4"]
_WAITS = ["sleep", "300"]
_USED: set[str] = set()
_US = " by `container_write`"
_SAID = {
    "start": "Started, and still up a second later.",
    "restart": "Started, and still up a second later.",
    "stop": f"Stopped{_US}: exited by itself after SIGTERM.",
    "kill": f"Killed{_US} with SIGTERM.",
    "pause": f"Paused{_US}.",
    "unpause": "Running again.",
    "remove": "Removed.  It had no volumes.",
}


@pytest.fixture
def run_id(host):
    """A label for everything one test makes, which is removed after it."""
    label = f"docker-mcp-it-write={uuid.uuid4().hex[:8]}"
    yield label
    for container in container_list({"label": [label]}, host=host):
        container_remove(container["Id"], anonymous_volumes=True, force=True, host=host)


@pytest.fixture
def call(ask, host):
    def made(action, **arguments):
        if host is not None:
            arguments.setdefault("host", host)
        _USED.add(action)
        return ask("container_write", action=action, **arguments)

    return made


@pytest.fixture
def write(call, host):
    def made(action, **arguments):
        result = call(action, **arguments)
        assert not result.is_error, result.content[0].text
        assert result.structured_content.pop("host", None) == host
        return result.structured_content

    return made


@pytest.fixture
def refused(call):
    def made(action, **arguments):
        result = call(action, **arguments)
        assert result.is_error, result.structured_content
        return result.content[0].text

    return made


@pytest.fixture
def new(write, run_id):
    """Run a container with a name of its own, or with `using=refused` give why it was not."""

    def made(command, action="run", using=write, **arguments):
        name = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
        key, value = run_id.split("=")
        return using(action, image=_IMAGE, command=command, name=name, labels={key: value}, **arguments)

    return made


@pytest.fixture
def inspect(host):
    return lambda name: container_inspect(name, host=host)


def test_run_makes_what_was_asked_for(new, inspect):
    made = new(
        _WAITS,
        environment={"LEVEL": "debug"},
        ports=["127.0.0.1::80", "81/udp"],
        volumes=["/tmp:/host:ro"],
        restart_policy="on-failure:3",
        mem_limit="64m",
        cpus=0.5,
        working_dir="/usr",
        extra_kwargs={"cap_add": ["NET_ADMIN"], "hostname": "box"},
    )
    assert (made["state"], made["restart_policy"]) == ("running", "on-failure:3")
    assert sorted(port.split("->")[1] for port in made["ports"]) == ["80/tcp", "81/udp"]
    settings = made["settings"]
    assert (settings["environment"], settings["working_dir"]) == (["LEVEL=debug"], "/usr")
    assert (settings["mounts"], settings["limits"]["cpus"]) == (["/tmp:/host:ro"], 0.5)
    assert settings["other_settings"]["Hostname"] == "box"
    document = inspect(made["name"])
    config, host_config = document["Config"], document["HostConfig"]
    assert "LEVEL=debug" in config["Env"]
    assert (config["WorkingDir"], config["Hostname"]) == ("/usr", "box")
    assert config["Labels"]["docker-mcp-server.tool"] == "container_run"
    [mount] = document["Mounts"]
    assert (mount["Type"], mount["Destination"], mount["RW"]) == ("bind", "/host", False)
    assert host_config["Memory"] == 64 * 1024 * 1024
    assert host_config["CpuQuota"] / host_config["CpuPeriod"] == 0.5
    assert host_config["CapAdd"] in (["NET_ADMIN"], ["CAP_NET_ADMIN"])


def test_a_folder_the_host_does_not_have_is_not_mounted(call):
    missing = f"/tmp/not-there-{uuid.uuid4().hex}"
    for how in ("", ":ro"):  # and has not been made by the first try
        result = call("create", image=_IMAGE, volumes=[f"{missing}:/data{how}"])
        assert result.is_error and f"'{missing}' is not there on the Docker host" in result.content[0].text


def test_one_that_does_not_stay_up_is_said_not_to(new, write):
    ended = new(_FAILS)
    assert (ended["state"], ended["exit_code"]) == ("exited", 4)
    assert ended["status"].startswith("Started, but did not stay up.  Failed with exit code 4 after ")
    assert ended["status"].endswith('Last line logged like an error: "FATAL no such file".')
    # Still up when first looked at, and not a second later.
    late = new(["sh", "-c", "sleep 0.6; exit 5"])
    assert (late["state"], late["exit_code"]) == ("exited", 5)
    restarted = new(_FAILS, restart_policy="always")
    assert restarted["restart_count"] >= 1
    assert restarted["restart_policy"] == "always"
    again = write("start", container=late["name"])
    assert (again["state_before"], again["state"], again["exit_code"]) == ("exited", "exited", 5)
    assert again["status"].startswith("Started, but did not stay up.")


def test_create_start_and_the_rest_of_its_life(new, write, refused, inspect):
    name = new(["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 0.1; done"], action="create")["name"]

    def state(action, **arguments):
        found = write(action, container=name, **arguments)
        assert found["status"].startswith(_SAID[action]), found["status"]
        return found["state_before"], found["state"], found.get("exit_code")

    assert state("start") == ("created", "running", None)
    assert state("pause") == ("running", "paused", None)
    assert state("unpause") == ("paused", "running", None)
    before = inspect(name)["State"]["StartedAt"]
    assert state("restart") == ("running", "running", None)
    assert inspect(name)["State"]["StartedAt"] > before
    assert state("stop") == ("running", "exited", 0)
    assert state("start") == ("exited", "running", None)
    assert state("kill", signal="TERM") == ("running", "exited", 0)
    assert "is not running" in refused("kill", container=name)
    assert state("remove") == ("exited", "removed", None)
    assert "No such container" in refused("remove", container=name)


def test_a_diagnosis_knows_what_was_done_through_this_tool(new, write, ask, host):
    def diagnose():
        found = ask("container", action="diagnose", container=name, **({"host": host} if host else {}))
        return found.structured_content["findings"], [event["event"] for event in found.structured_content["events"]]

    us = " by `container_write`"
    name = new(_WAITS)["name"]
    assert write("restart", container=name, stop_timeout_seconds=1)["status"].startswith("Ignored SIGTERM, so killed")
    write("kill", container=name, signal="HUP")
    image_remove(write("commit", container=name)["image_id"], force=True, host=host)
    findings, events = diagnose()
    assert findings[1:] == ["Nothing like an error logged.", "No health check."]
    assert events == [
        f"created{us}",
        f"started{us}",
        f"restarted{us}: ignored SIGTERM, so killed after 1 s, exit code 137",
        f"sent SIGHUP{us}",
        f"committed to an image{us}",
    ]
    container_stop(name, stop_timeout_seconds=0, host=host)
    findings, events = diagnose()
    assert findings[0].startswith(f"Stopped{us}: ignored SIGTERM, so killed after 0 s.")


def test_a_signal_gives_what_it_made_the_container_log(new, write):
    name = new(["sh", "-c", "trap 'echo reloaded' HUP; echo begun; while :; do sleep 0.1; done"])["name"]
    found = write("kill", container=name, signal="HUP")
    assert (found["lines"], found["status"]) == (["reloaded"], "Still running a second after the signal.")
    found = write("kill", container=name, signal="WINCH")
    assert found["status"] == "Still running a second after the signal.  Nothing logged since."


def test_what_is_said_of_a_failure_that_logs_no_error(new, write, ask, host):
    where = {} if host is None else {"host": host}

    def findings(name):
        return ask("container", action="diagnose", container=name, **where).structured_content["findings"]

    failed = new(["sh", "-c", "echo loading rules; exit 4"])
    why, last = findings(failed["name"])
    assert re.fullmatch(r"Failed with exit code 4 after \d\.\d s\.", why)
    assert last == 'Last line logged: "loading rules".'
    # Ended by a SIGKILL that Docker neither sent nor was told of.
    killed = new(["sh", "-c", "echo begun; sleep 0.1; kill -9 $$; exit 137"])
    [why, last] = findings(killed["name"])
    assert "Nobody asked Docker to stop it; the usual cause is too little memory." in why
    assert last == 'Last line logged: "begun".'


def test_settings_that_are_not_the_default_are_shown(new, ask, host):
    where = {} if host is None else {"host": host}
    more = {"cap_add": ["NET_ADMIN"], "read_only": True, "hostname": "elsewhere"}
    names = [new(_WAITS)["name"], new(_WAITS, extra_kwargs=more)["name"]]
    plain, other = (
        ask("container", action="inspect", container=name, **where).structured_content["container"] for name in names
    )
    assert "other_settings" not in plain
    # Docker 28 and later write a capability with its prefix.
    [capability] = other["other_settings"].pop("CapAdd")
    assert capability.removeprefix("CAP_") == "NET_ADMIN"
    assert other["other_settings"] == {"ReadonlyRootfs": True, "Hostname": "elsewhere"}


def test_a_setting_docker_ignores_is_said_to_be(new):
    # No Docker on control groups v2, which every one these run on is, can do this.
    ignored = {"oom_kill_disable": True}
    for action in ("create", "run"):
        [warning] = new(_WAITS, action=action, mem_limit="64m", extra_kwargs=ignored)["warnings"]
        assert "OomKillDisable" in warning
    assert "warnings" not in new(_WAITS)


def test_a_stop_that_ends_in_an_error_says_what_was_logged(new, write):
    script = "echo started; trap 'echo could not save; exit 79' TERM; while :; do sleep 0.1; done"
    name = new(["sh", "-c", script])["name"]
    stopped = write("stop", container=name)
    assert (stopped["exit_code"], stopped["lines"]) == (79, ["could not save"])


def test_stop_kills_one_that_will_not_stop(new, write):
    name = new(["sh", "-c", "trap '' TERM; while :; do sleep 0.1; done"])["name"]
    assert write("stop", container=name, stop_timeout_seconds=0)["exit_code"] == 137
    assert write("restart", container=name)["state"] == "running"
    assert write("kill", container=name)["exit_code"] == 137


def test_a_container_not_started_has_the_ports_it_will_have(new):
    made = new(_WAITS, action="create", ports=["127.0.0.1:18080:80", "81/udp"])
    assert made["ports"] == ["127.0.0.1:18080->80/tcp", "any->81/udp"]


def test_removing_one_says_what_became_of_its_volumes(new, write, host):
    named = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    unnamed = {"mounts": [{"Type": "volume", "Target": "/cache"}]}
    names = [new(["true"], action="create", volumes=[f"{named}:/data"], extra_kwargs=unnamed)["name"] for _ in range(2)]
    try:
        kept = write("remove", container=names[0])["volumes_kept"]
        assert (len(kept), named in kept) == (2, True)
        volume_remove(next(name for name in kept if name != named), host=host)
        found = write("remove", container=names[1], anonymous_volumes=True)
        assert (found["volumes_kept"], len(found["volumes_removed"])) == ([named], 1)
    finally:
        volume_remove(named, host=host)


def test_a_running_container_is_removed_only_by_force(new, write, refused):
    name = new(_WAITS)["name"]
    assert "container is running" in refused("remove", container=name)
    assert write("remove", container=name, force=True)["state"] == "removed"


def test_run_and_wait_gives_the_output_and_leaves_nothing(new, refused, run_id, host):
    done = new(["sh", "-c", "echo out; sleep 0.2; echo err >&2"], wait=True, auto_remove=True)
    assert (done["exit_code"], done["removed"], done["lines"]) == (0, True, ["out", "stderr: err"])
    failed = new(["sh", "-c", "echo out; exit 3"], using=refused, wait=True, auto_remove=True)
    assert failed.endswith("exit code 3; it was removed. Its output:\nout")
    # Docker cannot start this one at all, once it is made.
    unstarted = new(["no-such-binary"], using=refused, wait=True, auto_remove=True)
    assert "no-such-binary" in unstarted
    assert unstarted.endswith("It was removed again.")
    assert container_list({"label": [run_id]}, host=host) == []


def test_run_and_wait_leaves_a_slow_one_running(new, inspect):
    slow = new(["sh", "-c", "echo begun; sleep 300"], wait=True, auto_remove=True, timeout_seconds=2)
    assert (slow["state"], slow["lines"]) == ("running", ["begun"])
    assert slow["still_running"].startswith("after 2 seconds")
    assert slow["still_running"].endswith("so remove it once it has ended")
    assert inspect(slow["name"])["State"]["Running"] is True


def test_exec(new, write, refused):
    name = new(_WAITS)["name"]
    script = 'echo "$LEVEL in $PWD"; sleep 0.2; echo bad >&2; sleep 0.2; id -un'
    options = {"environment": {"LEVEL": "debug"}, "working_dir": "/usr", "user": "nobody"}
    done = write("exec", container=name, command=["sh", "-c", script], **options)
    assert (done["state"], done["exit_code"]) == ("running", 0)
    assert done["lines"] == ["debug in /usr", "stderr: bad", "nobody"]
    failed = refused("exec", container=name, command=["sh", "-c", "echo hello; exit 5"])
    assert "exit code 5; the container is running. Its output:\nhello" in failed
    assert "executable file not found" in refused("exec", container=name, command="no-such-binary")
    found = write("exec", container=name, command="seq 1 5000", match="99$", regex=True, limit=2)
    assert (found["lines"], found["searched"]) == (["4899", "4999"], 5000)


def test_exec_returns_at_its_time_limit_while_the_command_runs_on(new, write, ask, host):
    name = new(_WAITS)["name"]
    started = time.monotonic()
    found = write("exec", container=name, command=["sh", "-c", "echo begun; sleep 61"], timeout_seconds=2)
    assert time.monotonic() - started < 10
    assert found["lines"] == ["begun"]
    assert "Docker cannot stop it" in found["still_running"]
    where = {} if host is None else {"host": host}
    processes = ask("container", action="top", container=name, **where).structured_content["processes"]
    assert any("sleep 61" in str(process) for process in processes)


def test_update_and_rename(new, write, refused, inspect):
    name = new(_WAITS, mem_limit="64m")["name"]
    changed = write("update", container=name, mem_limit="128m", cpus=0.5, restart_policy="unless-stopped")
    assert {key: changed["limits"][key] for key in ("memory", "cpus")} == {"memory": "128 MiB", "cpus": 0.5}
    assert changed["restart_policy"] == "unless-stopped"
    assert inspect(name)["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped"
    # More than it had of memory and swap together, which Docker refuses by itself.
    raised = write("update", container=name, mem_limit="512m")
    assert (raised["limits"]["memory"], raised["limits"]["memory_and_swap"]) == ("512 MiB", "576 MiB")
    assert "keep its 64 MiB of swap" in raised["status"]
    assert "docker-py does not" in refused("update", container=name, extra_kwargs={"colour": "red"})
    renamed = write("rename", container=name, name=f"{name}-new")
    assert (renamed["name"], renamed["renamed_from"]) == (f"{name}-new", name)
    assert inspect(f"{name}-new")["State"]["Running"] is True


def test_commit(new, write, host):
    container = new(["sh", "-c", "echo made > /made; exec sleep 300"])
    repository = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    made = write("commit", container=container["name"], repository=repository, tag="v1", changes=["CMD cat /made"])
    try:
        assert (made["image"], made["state"]) == (f"{repository}:v1", "running")
        done = write("run", image=f"{repository}:v1", wait=True, auto_remove=True)
        assert done["lines"] == ["made"]
    finally:
        image_remove(f"{repository}:v1", force=True, host=host)


def test_prune_by_plan(new, write, run_id, host):
    going, busy, gone = (new(_FAILS)["name"] for _ in range(3))
    running = new(_WAITS)["name"]
    planned = write("prune", label=run_id, dry_run=True)
    assert {container["name"] for container in planned["containers"]} == {going, busy, gone}
    assert planned["left_alone"] == {running: "running"}
    write("start", container=busy)
    write("remove", container=gone)
    late = new(_FAILS)["name"]
    done = write("prune", plan=planned["plan"])
    assert (done["removed"], done["already_gone"]) == ([going], [gone])
    assert done["left_alone"] == {busy: "started since it was listed; now exited (4)"}
    left = {name.lstrip("/") for item in container_list({"label": [run_id]}, host=host) for name in item["Names"]}
    assert left == {busy, running, late}


def test_prune_without_a_plan(new, write, run_id, host):
    names = {new(_FAILS)["name"], new(["true"], action="create")["name"]}
    running = new(_WAITS)
    paused = new(_WAITS)["name"]
    write("pause", container=paused)
    done = write("prune", label=run_id)
    assert set(done["removed"]) == names
    assert done["left_alone"] == {running["name"]: "running", paused: "paused"}
    write("remove", container=paused, force=True)
    assert [item["Id"][:12] for item in container_list({"label": [run_id]}, host=host)] == [running["id"]]
    assert write("prune", label=run_id)["removed"] == []


@pytest.mark.skipif(not SSH_HOST, reason="no SSH host")
def test_a_host_must_be_named_when_there_are_two(ask, host):
    assert "`host` is required" in ask("container_write", action="prune").content[0].text


def test_every_action_was_tried():
    """Last, so that an action added later cannot go without a test against a real daemon."""
    if len(_USED) < 2:
        pytest.skip("the tests above were not run with this one")
    assert _USED == set(_tool_registry["container_write"].tool.actions) - FILE_ACTIONS
