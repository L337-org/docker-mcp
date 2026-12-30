"""Every action of the `container` tool against a real daemon, and over SSH where a host is given to test with."""

import re
import uuid

import pytest
import requests

from docker_mcp.backend.containers import container_diff, container_inspect, container_remove
from docker_mcp.backend.system import system_wait
from docker_mcp.objects import containers as model
from docker_mcp.server import _tool_registry
from tests.integration.conftest import SSH_HOST, start_container

# Written so the test's own source and the container's command line do not hold the line it logs.
# The pause is because Docker times each stream apart, and so may swap lines written at the same moment.
_SCRIPT = 'echo starting; sleep 0.2; printf "%s: no database\\n" ERROR >&2; touch /made; sleep 300'


@pytest.fixture
def running(host):
    """A container that logs a line and an error, changes a file and fails its health check."""
    name = f"docker-mcp-it-read-{uuid.uuid4().hex[:8]}"
    check = {"test": ["CMD-SHELL", "echo refused; exit 1"], "interval": 1_000_000_000, "retries": 1}
    options = {"environment": {"LEVEL": "debug"}, "healthcheck": check, "mem_limit": "64m"}
    start_container(name, ["sh", "-c", _SCRIPT], host, **options)
    system_wait(kind="container", target=name, until="healthy", timeout_seconds=20, poll_interval=0.5, host=host)
    yield name
    container_remove(name, force=True, host=host)


@pytest.fixture
def read(ask, host):
    def call(action, **arguments):
        if host is not None:
            arguments.setdefault("host", host)
        result = ask("container", action=action, **arguments)
        assert not result.is_error, result.content[0].text
        assert result.structured_content.get("host") == (host if isinstance(arguments.get("host"), str) else None)
        return result.structured_content

    return call


def test_list_and_inspect_agree(read, running):
    [row] = read("list", name=running)["containers"]
    container = read("inspect", container=running)["container"]
    assert row["health"] == "unhealthy"
    assert {key: container[key] for key in row if key != "state_age"} == {
        key: value for key, value in row.items() if key != "state_age"
    }
    assert container["status"].startswith("Running for ")
    assert "Health check failed " in container["status"]
    [row] = read("list", name=running, fields=["Status", "hostconfig.memory"])["containers"]
    assert "Health check failed " in row["status"]
    assert row["raw"] == {"hostconfig.memory": 64 * 1024 * 1024}
    assert "LEVEL=debug" in container["environment"]
    assert container["limits"]["memory"] == "64 MiB"
    document = read("inspect", container=running, full=True)["container"]["raw"]
    assert len(document["Id"]) == 64
    known = {name.casefold() for name in model.Container.__annotations__}
    in_both = {key for key in document if key.casefold() in known}
    assert in_both == {"Id", "Name", "Image", "State", "Mounts"}
    assert "raw" not in read("inspect", container=running, fields=list(in_both))["container"]
    # Each of Docker's own names is found in any case, whatever this Docker has.
    others = {key.lower(): value for key, value in document.items() if key not in in_both}
    found = read("inspect", container=running, fields=list(others))["container"]["raw"]
    found = {key.lower(): value for key, value in found.items()}
    # Its check runs every second, and is among these only while it does.
    assert "execids" in found
    assert found | {"execids": None} == others | {"execids": None}
    [row] = read("list", name=["no-such-container", running.upper()], state="Running")["containers"]
    assert row["name"] == running
    [row] = read("list", name=running, fields=["State.Pid", "limits"])["containers"]
    assert row["raw"]["State.Pid"] > 0
    assert row["limits"] == container["limits"]
    # A filter given as true or false, which Docker refuses in any spelling but its own.
    assert read("list", name=running, filters={"is-task": False})["containers"]
    assert not read("list", name=running, filters={"is-task": True})["containers"]


def test_logs(read, running):
    assert read("logs", container=running)["lines"] == ["starting", "stderr: ERROR: no database"]
    found = read("logs", container=running, match="error")
    assert (found["lines"], found["searched"], found["matched"]) == (["stderr: ERROR: no database"], 2, 1)
    assert read("logs", container=running, match="^error:", regex=True)["matched"] == 1
    assert read("logs", container=running, match="stderr")["matched"] == 0
    assert read("logs", container=running, stream="stdout")["lines"] == ["starting"]
    assert read("logs", container=running, stream="stderr")["lines"] == ["ERROR: no database"]
    assert read("logs", container=running, tail=1)["earlier_lines"] is True
    assert len(read("logs", container=running, tail="all")["lines"]) == 2


def test_stats_top_and_diff(read, running):
    stats = read("stats", container=running)
    assert stats["running"] is True
    assert stats["usage"]["memory_limit"] == "64 MiB"
    [row] = read("stats", match=running)["containers"]
    assert row["usage"]["memory_limit"] == "64 MiB"
    assert any("sleep 300" in str(process) for process in read("top", container=running)["processes"])
    assert "added /made" in read("diff", container=running)["changes"]


def test_diagnose(read, running):
    found = read("diagnose", container=running)
    assert "unavailable" not in found
    assert found["no_mounts"] is True
    assert found["container"]["health"] == "unhealthy"
    assert found["health_checks"][-1]["output"] == "refused"
    events = [event["event"] for event in found["events"]]
    assert [event.removesuffix(" by `container_write`") for event in events][:3] == [
        *("created", "started", "became unhealthy")
    ]
    assert found["findings"][1].startswith("Health check failed ")
    assert found["findings"][1].endswith(' running: "refused".')
    [error] = [line["error"] for line in found["lines"] if isinstance(line, dict)]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ stderr: ERROR: no database", error)
    assert found["usage"]["processes"] >= 1


def test_reading_changes_nothing(read, running, host, monkeypatch):
    def state():
        document = container_inspect(running, host=host)
        # Its check runs every second, whoever is looking, and is listed in the second while it does.
        document["State"].pop("Health")
        document.pop("ExecIDs")
        return document, container_diff(running, host=host)["changes"]

    # What else is on the daemon may change under other hands, so what is asked of it is checked instead.
    asked = []
    send = requests.Session.send

    def recorded(session, request, **options):
        asked.append(request.method)
        return send(session, request, **options)

    before = state()
    monkeypatch.setattr(requests.Session, "send", recorded)
    for action in _tool_registry["container"].tool.actions:
        asked.clear()
        path = {"contents": {"path": "/etc"}, "read": {"path": "/etc/passwd"}}.get(action, {})
        read(action, **({} if action == "list" else {"container": running}), **path)
        assert set(asked) == {"GET"}, action
    assert state() == before


@pytest.mark.skipif(not SSH_HOST, reason="no SSH host")
def test_several_hosts_in_one_call(ask, host, running):
    found = ask("container", action="list", host="*", name=running).structured_content
    assert [row["host"] for row in found["containers"]] == [host]
    diagnosed = ask("container", action="diagnose", host=["local", "remote"], container=running).structured_content
    assert [result["host"] for result in diagnosed["results"]] == [host]
    [other] = {"local", "remote"} - {host}
    assert "No such container" in diagnosed["unavailable"][other]
