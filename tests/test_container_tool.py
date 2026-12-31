"""The `container` tool as a client calls it, on a Docker that answers from memory."""

import itertools
import tarfile
from datetime import datetime
from unittest.mock import MagicMock, patch

import docker.errors
import pytest

from docker_mcp.backend import _results
from docker_mcp.exceptions import RedactionResetError
from tests.conftest import docker_clients
from tests.test_archives import DIR, tar

HOSTS = "dev=ssh://dev, prod=ssh://prod"


def wrote(stdout=b"", stderr=b""):
    """What `container.logs` does for a container that wrote these."""
    return lambda **asked: iter([stdout if asked["stdout"] else b"", stderr if asked["stderr"] else b""])


# What Docker sends of every container's `/etc`.
ETC = tar(("etc", *DIR), ("etc/app.conf", "level = debug\nport = 80\n"), ("etc/link", tarfile.SYMTYPE, "app.conf"))

APP_CONF = tar(("app.conf", "level = debug\nport = 80\n"))


def made(name, status="running", text="Up 5 minutes", **config):
    """A container docker-py would give: its list entry and its inspect document."""
    full_id = name.encode().hex().ljust(64, "0")
    log = [{"End": f"2026-01-02T03:04:0{n}Z", "ExitCode": 1, "Output": f"check {n}"} for n in range(5)]
    document = {
        "Id": full_id,
        "Name": f"/{name}",
        "Created": "2026-01-02T03:04:05Z",
        "State": {"Status": status, "Health": {"Status": "unhealthy", "Log": log}},
        "Config": {"Image": "app:1", "Env": ["LEVEL=debug"], **config},
        "Mounts": [{"Source": "/srv", "Destination": "/s", "RW": True}],
    }
    entry = {"Id": full_id, "Names": [f"/{name}"], "Image": "app:1", "State": status, "Status": text}
    container = MagicMock(entry=entry, id=full_id)
    type(container).name = property(lambda self: self.attrs["Name"].removeprefix("/"))
    container.commit.return_value.attrs = {"Id": "sha256:" + "b" * 64, "RepoTags": ["app:latest"]}
    container.attrs = document
    container.logs.side_effect = wrote(b"2026-01-02T03:04:05Z ready\n", b"2026-01-02T03:04:06Z Error: boom\n")
    container.stats.return_value = {"memory_stats": {"usage": 2048, "limit": 4096}}
    container.wait.return_value = {"StatusCode": 0}
    container.top.return_value = {"Titles": ["PID"], "Processes": [["1"]]}
    container.diff.return_value = [{"Kind": 1, "Path": "/new"}]
    container.get_archive.side_effect = lambda path: (
        iter([(APP_CONF if path.endswith("/app.conf") else ETC).getvalue()]),
        {"linkTarget": ""},
    )
    container.export.side_effect = lambda: iter([ETC.getvalue()])
    return container


class Docker:
    """docker-py's client for one host."""

    def __init__(self, *containers):
        self.found = {container.entry["Names"][0][1:]: container for container in containers}
        self.containers = MagicMock()
        self.containers.list.side_effect = lambda **_: [MagicMock(attrs=c.entry) for c in self.found.values()]
        self.containers.get.side_effect = self._get
        self.info = lambda: {"SystemTime": "2026-01-02T04:00:00Z"}
        # What `container_write` also asks for.  One made is the first there is.
        self.containers.create.side_effect = lambda *_, **__: next(iter(self.found.values()))
        self.images, self.api = MagicMock(), MagicMock()
        self.api.containers.side_effect = lambda **_: [{"Created": 1767323045, **c.entry} for c in self.found.values()]
        self.wrote = [("stdout", "ready"), ("stderr", "careful")]
        self.api.exec_create.return_value = {"Id": "e" * 64}
        self.api.exec_start.side_effect = self._exec_start
        self.api.exec_inspect.return_value = {"Running": False, "ExitCode": 0}

    def _exec_start(self, *_, **__):
        pairs = itertools.starmap(lambda stream, text: (stream, f"{text}\n".encode()), self.wrote)
        return iter([(data, None) if stream == "stdout" else (None, data) for stream, data in pairs])

    def _get(self, wanted):
        for name, container in self.found.items():
            if wanted == name or container.attrs["Id"].startswith(wanted):
                return container
        raise docker.errors.NotFound(f'404 Client Error for http://localhost/v1/{wanted}/json: Not Found ("No such")')


@pytest.fixture
def daemon():
    """The one host's Docker: two running containers and three stopped, one of which failed."""
    docker_client = Docker(
        made("web"),
        made("db"),
        made("job", "exited", "Exited (3) 2 days ago"),
        made("done", "exited", "Exited (0) 2 days ago"),
        made("new", "created", "Created"),
    )
    with (
        docker_clients(return_value=docker_client),
        patch("docker_mcp.backend.containers.system_events", return_value=[]),
        patch("docker_mcp.tools.containers._SETTLE_SECONDS", 0),
        patch("docker_mcp.tools.containers._AGAIN_SECONDS", 0.001),
    ):
        yield docker_client


@pytest.fixture
def daemons(configure_hosts):
    """Two hosts: `web` on both, `api` on prod only."""
    configure_hosts(HOSTS)
    clients = {"dev": Docker(made("web")), "prod": Docker(made("web"), made("api"))}
    with (
        docker_clients(side_effect=lambda host=None: clients[host or "dev"]),
        patch("docker_mcp.backend.containers.system_events", return_value=[]),
    ):
        yield clients


@pytest.fixture
def read(ask):
    def call(action, **arguments):
        result = ask("container", action=action, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return call


@pytest.fixture
def refused(ask):
    def call(action, **arguments):
        result = ask("container", action=action, **arguments)
        assert result.is_error
        return result.content[0].text

    return call


def names(found):
    return [container["name"] for container in found["containers"]]


# --- list ----------------------------------------------------------------------------------------


def test_a_list_shows_every_container_with_what_runs_first(daemon, read):
    daemon.found = dict(reversed(daemon.found.items()))
    found = read("list")
    assert names(found)[:2] == ["db", "web"] and len(names(found)) == 5
    assert "running" not in {row["state"] for row in found["containers"][2:]}
    assert found["containers"][1] == {
        "name": "web",
        "id": "776562000000",
        "image": "app:1",
        "state": "running",
        "state_age": "5 minutes",
    }
    # In the same order where the rows no longer say which run.
    assert names(read("list", fields=["name"])) == names(found)
    daemon.containers.get.assert_not_called()


def test_an_empty_list_is_still_a_list(daemon, read):
    daemon.found = {}
    assert read("list") == {"containers": []}


def test_two_containers_to_list_from_are_refused(refused):
    assert "`since` in `filters` takes one value" in refused("list", filters={"since": ["web", "db"]})


def test_a_regular_expression_that_never_ends_is_stopped(daemon, read, refused, monkeypatch):
    daemon.found["web"].logs.side_effect = wrote(b"a" * 40 + b"!\n")
    monkeypatch.setattr(_results, "_MATCH_SECONDS", 1.0)
    assert "was stopped after 1 seconds" in refused("logs", container="web", match="(a+)+$", regex=True)
    assert read("logs", container="web", match="^A+!$", regex=True)["matched"] == 1


def test_every_way_to_choose_reaches_docker_as_its_filter(daemon, read):
    read(
        "list",
        name="w.b",
        label="team",
        project="shop",
        state=["exited", "dead"],
        filters={"label": "x=1", "network": ["n"], "is-task": True, "since": "a", "before": "b"},
    )
    assert daemon.containers.list.call_args.kwargs["filters"] == {
        "name": [r"(?i)w\.b"],
        "label": ["x=1", "team", "com.docker.compose.project=shop"],
        "status": ["exited", "dead"],
        "since": ["a"],
        "before": ["b"],
        "network": ["n"],
        "is-task": ["true"],
    }


def test_an_unknown_filter_is_refused_with_the_ones_there_are(daemon, refused):
    message = refused("list", filters={"stauts": "exited"})
    assert "did you mean `status`?" in message
    assert "`volume`" in message
    daemon.containers.list.assert_not_called()


def test_count_gives_every_state_and_no_rows(daemon, read):
    assert read("list", count=True) == {"counts": {"running": 2, "exited": 2, "created": 1}}


def test_fields_in_a_row_cost_nothing_and_others_an_inspect_each(daemon, read):
    found = read("list", fields=["state"])
    assert found["containers"][0] == {"name": "web", "id": "776562000000", "state": "running"}
    daemon.containers.get.assert_not_called()
    found = read("list", fields=["mounts", "State.Status"])
    assert found["containers"][1]["mounts"] == ["/srv:/s:rw"]
    assert found["containers"][1]["raw"] == {"State.Status": "running"}
    assert daemon.containers.get.call_count == 5


def test_a_container_removed_while_it_is_listed_does_not_lose_the_rest(daemon, read):
    listing = [MagicMock(attrs=container.entry) for container in daemon.found.values()]
    daemon.containers.list.side_effect = lambda **_: listing
    del daemon.found["db"]
    found = read("list", fields=["mounts"])
    assert names(found) == ["web", "job", "done", "new"]
    assert found["unavailable"] == {"db": "removed while it was being read"}


def test_rows_can_be_searched_and_paged(daemon, read):
    found = read("list", match="^(web|job)$", regex=True)
    assert (found["searched"], found["matched"], names(found)) == (5, 0, [])
    assert names(read("list", match="^W.B", regex=True)) == ["web"]
    found = read("list", match="JOB")
    assert (found["matched"], names(found)) == (1, ["job"])
    daemon.containers.list.reset_mock()
    first = read("list", limit=2)
    assert (names(first), first["total"]) == (["web", "db"], 5)
    second = read("list", limit=2, cursor=first["next_cursor"])
    assert names(second) == ["job", "done"]
    last = read("list", limit=2, cursor=second["next_cursor"])
    assert names(last) == ["new"]
    assert "next_cursor" not in last
    daemon.containers.list.assert_called_once()


def test_a_search_that_is_not_a_regular_expression_is_refused(daemon, refused):
    message = refused("list", match="(", regex=True)
    assert "`match` is not a valid regular expression" in message
    assert "leave out `regex`" in message


def test_a_cursor_is_refused_for_another_call(daemon, read, refused):
    cursor = read("list", limit=2)["next_cursor"]
    assert "different arguments" in refused("list", limit=3, cursor=cursor)
    assert "not one this server issued" in refused("list", cursor="nonsense")


# --- one container -------------------------------------------------------------------------------


def test_inspect_names_the_usual_settings_that_are_not_set(daemon, read):
    rest = "Any other setting but a MAC address is also the default, of Docker or of the image."
    document = daemon.found["web"].attrs
    document["Config"] |= {"Env": [], "Entrypoint": None}
    document |= {"Mounts": [], "HostConfig": {}, "NetworkSettings": {}}
    told = read("inspect", container="web")["not_shown"]
    assert told == f"Not set: environment, mounts, ports, entrypoint, restart policy.  {rest}"
    document["Config"] |= {"Env": ["LEVEL=debug"], "Entrypoint": ["/start"]}
    assert read("inspect", container="web")["not_shown"] == f"Not set: mounts, ports, restart policy.  {rest}"
    document["Mounts"] = [{"Type": "bind", "Source": "/srv", "Destination": "/data", "RW": True}]
    document["HostConfig"] = {"RestartPolicy": {"Name": "always"}}
    document["NetworkSettings"] = {"Ports": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}}
    assert read("inspect", container="web")["not_shown"] == rest.replace("also ", "")


def test_inspect_gives_the_summary_some_fields_or_the_document(daemon, read):
    daemon.found["web"].attrs["Config"]["Labels"] = {"traefik.enable": "", "team": "x"}
    summary = read("inspect", container="web")["container"]
    # A label is often a name alone.
    assert summary["labels"] == {"traefik.enable": "", "team": "x"}
    assert summary["environment"] == ["LEVEL=debug"]
    assert "raw" not in summary
    assert "default" in read("inspect", container="web")["not_shown"]
    for part in ({"fields": ["status"]}, {"full": True}):
        assert "not_shown" not in read("inspect", container="web", **part)
    chosen = read("inspect", container="web", fields=["image", "Config.Env"])["container"]
    assert chosen == {"name": "web", "id": "776562000000", "image": "app:1", "raw": {"Config.Env": ["LEVEL=debug"]}}
    daemon.found["web"].attrs["Config"]["Entrypoint"] = None
    whole = read("inspect", container="web", full=True)["container"]
    assert whole == {"name": "web", "id": "776562000000", "raw": daemon.found["web"].attrs}


def test_a_missing_container_says_how_to_find_one(daemon, refused):
    message = refused("inspect", container="nope")
    assert "`container` inspect of 'nope' failed: 404 Client Error: Not Found" in message
    assert message.endswith('Use action "list" for the containers there are.')
    assert "http" not in message


def test_logs_give_the_last_lines_and_say_when_there_are_more(daemon, read):
    assert read("logs", container="web") == {
        "lines": ["ready", "stderr: Error: boom"],
        "first_at": "2026-01-02T03:04:05Z",
        "last_at": "2026-01-02T03:04:06Z",
        "whole_log": True,
    }
    assert daemon.found["web"].logs.call_args.kwargs["tail"] == 201
    fewer = read("logs", container="web", tail=1)
    assert (fewer["earlier_lines"], "whole_log" in fewer) == (True, False)
    assert read("logs", container="web", timestamps=True)["lines"][0] == "2026-01-02T03:04:05Z ready"


def test_a_search_reads_the_whole_log_unless_told_how_much(daemon, read):
    found = read("logs", container="web", match="ERROR")
    assert (found["lines"], found["searched"], found["matched"]) == (["stderr: Error: boom"], 2, 1)
    assert daemon.found["web"].logs.call_args.kwargs["tail"] == "all"
    read("logs", container="web", match="ERROR", tail=5)
    assert daemon.found["web"].logs.call_args.kwargs["tail"] == 6


@pytest.mark.parametrize("part", [{"since": "1h"}, {"until": "2026-01-02T03:04:30Z"}, {"stream": "stderr"}])
def test_part_of_a_log_is_never_said_to_be_all_of_it(daemon, read, part):
    assert read("logs", container="web", match="boom")["whole_log"] is True
    assert "whole_log" not in read("logs", container="web", match="boom", **part)


def test_a_search_that_finds_nothing_gives_what_looks_like_an_error(daemon, read):
    log = b"".join(b"2026-01-02T03:04:%02dZ %s\n" % (n, b"WARN gave up %d" % n if n % 2 else b"ok") for n in range(20))
    daemon.found["web"].logs.side_effect = wrote(log, b"2026-01-02T03:04:30Z ready\n")
    found = read("logs", container="web", match="zebra")
    assert (found["searched"], found["matched"], found["lines"]) == (21, 0, [])
    assert found["like_errors"] == [f"WARN gave up {n}" for n in (11, 13, 15, 17, 19)]
    # Many of one kind do not push out the other, and both are in the order they were written.
    log = b"2026-01-02T03:04:00Z WARN dropped\n2026-01-02T03:04:00Z ready\n"
    log += b"".join(b"2026-01-02T03:04:%02dZ ERROR %d\n" % (n, n) for n in range(1, 8))
    daemon.found["web"].logs.side_effect = wrote(log + b"2026-01-02T03:04:09Z warning: slow\n")
    expected = ["WARN dropped", *(f"ERROR {n}" for n in range(3, 8)), "warning: slow"]
    assert read("logs", container="web", match="zebra")["like_errors"] == expected
    assert "like_errors" not in read("logs", container="web", match="ready")
    # What only stderr's mark could make look like one does not.
    daemon.found["web"].logs.side_effect = wrote(b"", b"2026-01-02T03:04:30Z ready\n")
    assert "like_errors" not in read("logs", container="web", match="zebra")


def test_networks_are_left_out_only_where_a_list_has_none_to_show(daemon, read):
    for container in daemon.found.values():
        container.entry["NetworkSettings"] = {"Networks": {"shop": {"IPAddress": ""}}}
    rows = {row["name"]: row.get("networks") for row in read("list")["containers"]}
    # One that runs with no address, as on the host's network, is told from one that is stopped.
    assert (rows["web"], rows["job"]) == ({"shop": "no address"}, None)
    asked = read("list", name="job", fields=["networks"])["containers"]
    assert {row["name"]: row["networks"] for row in asked}["job"] == {"shop": "no address"}


def test_a_search_looks_in_what_was_written_and_not_in_the_mark(daemon, read):
    for match, regex, matched in (("stderr", False, 0), ("^error", True, 1), ("^ready", True, 1)):
        assert read("logs", container="web", match=match, regex=regex)["matched"] == matched
    timed = read("logs", container="web", match="stderr", timestamps=True)
    assert timed["matched"] == 0
    assert read("logs", container="web", timestamps=True)["lines"][1] == "2026-01-02T03:04:06Z stderr: Error: boom"


def test_one_stream_alone_is_not_marked(daemon, read):
    assert read("logs", container="web", stream="stderr")["lines"] == ["Error: boom"]
    assert read("logs", container="web", stream="stdout")["lines"] == ["ready"]


def test_context_shows_the_neighbours_and_marks_the_gaps(daemon, read):
    web = daemon.found["web"]
    web.logs.side_effect = wrote("\n".join(f"n{n}" for n in range(10)).encode())
    assert read("logs", container="web", match="n[28]", regex=True, context=1)["lines"] == [
        *("n1", "n2", "n3", "--", "n7", "n8", "n9")
    ]


def test_a_log_is_paged_from_its_end(daemon, read):
    web = daemon.found["web"]
    web.logs.side_effect = wrote(b"a\nb\nc\nd\ne\n")
    first = read("logs", container="web", limit=2)
    assert (first["lines"], first["total"]) == (["d", "e"], 5)
    second = read("logs", container="web", limit=2, cursor=first["next_cursor"])
    assert second["lines"] == ["b", "c"]
    last = read("logs", container="web", limit=2, cursor=second["next_cursor"])
    assert (last["lines"], "next_cursor" in last) == (["a"], False)


def test_stats_top_and_diff(daemon, read):
    stats = read("stats", container="web")
    assert (stats["running"], stats["usage"]["memory_used"]) == (True, "2 KiB")
    assert read("stats", container="web", full=True) == {"running": True, "raw": daemon.found["web"].stats()}
    assert read("stats", container="job") == {"running": False}
    assert read("top", container="web", ps_args="aux") == {"processes": [{"PID": "1"}]}
    assert read("diff", container="web") == {"changes": ["added /new"], "mounts_not_covered": ["/srv:/s:rw"]}
    daemon.found["web"].attrs["Mounts"] = []
    assert read("diff", container="web") == {"changes": ["added /new"], "no_mounts": True}


def test_stats_of_every_running_container_start_with_the_most_memory(daemon, read):
    daemon.found["db"].stats.return_value = {"memory_stats": {"usage": 4096, "limit": 4096}}
    found = read("stats")
    assert [(row["name"], row["usage"]["memory_used"]) for row in found["containers"]] == [
        ("db", "4 KiB"),
        ("web", "2 KiB"),
    ]
    assert not {"running", "usage", "unavailable"} & set(found)
    daemon.found["job"].stats.assert_not_called()
    assert read("stats", full=True)["containers"][0]["raw"] == daemon.found["db"].stats()
    assert names(read("stats", limit=1)) == ["db"]
    assert names(read("stats", match="web")) == ["web"]


def test_stats_say_which_containers_could_not_be_read(daemon, read):
    daemon.found["web"].stats.side_effect = docker.errors.APIError("no such cgroup")
    # Listed as running, and stopped before its turn came.
    daemon.found["db"].attrs["State"]["Status"] = "exited"
    found = read("stats")
    assert found["containers"] == []
    assert found["unavailable"]["web"].startswith("no such cgroup")
    assert found["unavailable"]["db"] == "not running when it was read"


def test_what_chooses_rows_is_refused_for_one_container(daemon, refused):
    message = refused("stats", container="web", limit=1)
    assert "gives no rows for one `container`, so leave out `limit`" in message
    daemon.found["web"].stats.assert_not_called()


# --- status --------------------------------------------------------------------------------------


def _died(name, code, daemon):
    web = daemon.found[name]
    actor = {"ID": web.id, "Attributes": {"exitCode": str(code)}}
    return [{"time": 1, "Action": "start", "Actor": {"ID": web.id}}, {"time": 2, "Action": "die", "Actor": actor}]


def test_a_list_gives_the_status_of_each_from_one_read_of_the_events(daemon, read):
    events = [*_died("job", 3, daemon), *_died("done", 0, daemon)]
    for name, code in (("job", 3), ("done", 0)):
        daemon.found[name].attrs["State"] |= {"ExitCode": code, "StartedAt": "2026-01-02T03:04:05Z"}
    with patch("docker_mcp.backend.containers.system_events", return_value=events) as asked:
        rows = read("list", fields=["Status"])["containers"]
    found = {row["name"]: row["status"] for row in rows}
    assert found["job"] == "Failed with exit code 3."
    assert found["done"] == "Finished with exit code 0."
    assert found["new"] == "Never started."
    asked.assert_called_once()
    assert asked.call_args.kwargs["filters"]["type"] == "container"
    assert "container" not in asked.call_args.kwargs["filters"]


def test_the_events_are_not_read_where_no_status_is_asked_for(daemon, read):
    daemon.found["web"].attrs["State"]["Status"] = "exited"
    created = {"time": 1767323045, "Action": "create", "Actor": {"ID": daemon.found["web"].id}}
    with patch("docker_mcp.backend.containers.system_events", return_value=[created]) as asked:
        read("list", fields=["command"])
        read("inspect", container="web", fields=["command"])
        read("inspect", container="web", full=True)
        read("list", name="nothing", fields=["status"], match="nothing")
    assert asked.call_count == 1
    with patch("docker_mcp.backend.containers.system_events", side_effect=docker.errors.DockerException("gone")):
        found = read("inspect", container="web", fields=["status"])
        assert "could not be read" in found["container"]["status"]
        assert found["unavailable"]["events"].startswith("gone.")
        assert read("list", fields=["status"])["unavailable"]["events"].startswith("gone.")


def test_the_whole_log_may_be_asked_for_as_dockers_own_command_does(daemon, read, refused):
    daemon.found["web"].logs.side_effect = lambda **asked: iter([b"x\n" * 300] if asked["stdout"] else [])
    assert read("logs", container="web")["earlier_lines"] is True
    found = read("logs", container="web", tail="all", limit=1000)
    assert (len(found["lines"]), "earlier_lines" in found) == (300, False)
    assert {call.kwargs["tail"] for call in daemon.found["web"].logs.call_args_list[-2:]} == {"all"}
    text = refused("logs", container="web", tail=0)
    assert "`tail`: input should be greater than or equal to 1; or it can be 'all'." in text
    assert "or it can be 'all'" in refused("logs", container="web", tail="most")


# --- diagnose ------------------------------------------------------------------------------------


def test_diagnose_brings_everything_together(daemon, read):
    events = [{"time": 1767323045 + n, "Action": action} for n, action in enumerate(["create", "start"])]
    with patch("docker_mcp.backend.containers.system_events", return_value=events):
        found = read("diagnose", container="web")
    inspected = read("inspect", container="web")["container"]
    # The status is what is found without the log.
    assert inspected.pop("status") == "  ".join(found["findings"][:-1])
    assert found["container"] == inspected
    assert [check["output"] for check in found["health_checks"]] == ["check 2", "check 3", "check 4"]
    assert [event["event"] for event in found["events"]] == ["created", "started"]
    assert found["findings"][1:] == [
        'Health check failed once running: "check 4".',
        'Last line logged like an error: "Error: boom".',
    ]
    assert found["lines"] == [
        "2026-01-02T03:04:05Z ready",
        {"error": "2026-01-02T03:04:06Z stderr: Error: boom"},
    ]
    assert found["usage"]["memory_percent"] == 50.0
    assert not {"unavailable", "earlier_events", "earlier_lines", "no_mounts"} & set(found)


def test_diagnose_says_when_nothing_is_mounted(daemon, read):
    daemon.found["web"].attrs["Mounts"] = []
    assert read("diagnose", container="web")["no_mounts"] is True


_MANY = [{"time": n, "Action": action} for n, action in enumerate(["create", *["pause", "unpause"] * 10])]


@pytest.mark.parametrize("events", [[], [{"time": 1, "Action": "start"}], _MANY])
def test_diagnose_says_when_events_are_missing(daemon, read, events):
    with patch("docker_mcp.backend.containers.system_events", return_value=events):
        found = read("diagnose", container="web")
    assert found["earlier_events"] is True
    assert len(found.get("events", [])) == min(len(events), 20)


def test_a_part_that_cannot_be_read_does_not_lose_the_others(daemon, read):
    daemon.found["web"].logs.side_effect = docker.errors.APIError("logging driver does not support reading")
    daemon.found["web"].stats.side_effect = docker.errors.DockerException("gone")
    found = read("diagnose", container="web")
    assert found["container"]["name"] == "web"
    assert found["unavailable"]["lines"].startswith("logging driver does not support reading. ")
    assert found["unavailable"]["usage"].startswith("gone. Check that Docker is running")


def test_list_takes_part_of_a_name_or_of_several(daemon, read):
    read("list", name=["web", "a.b"])
    assert daemon.containers.list.call_args.kwargs["filters"]["name"] == ["(?i)web", r"(?i)a\.b"]
    read("list", name="web")
    assert daemon.containers.list.call_args.kwargs["filters"]["name"] == ["(?i)web"]


def test_inspect_gives_every_setting_that_is_not_the_default(daemon, read):
    web = daemon.found["web"]
    shown = {"CapAdd": ["NET_ADMIN"], "Privileged": True, "Sysctls": {"a": "1"}, "NewToDocker": "x"}
    usual = {"NetworkMode": "bridge", "ShmSize": 67108864, "Runtime": "runc", "IpcMode": "private", "CapDrop": None}
    usual |= {
        "LogConfig": {"Type": "local", "Config": {}},
        "MaskedPaths": ["/proc/kcore"],
        "Memory": 5,
        "Binds": ["/a:/b"],
        "ConsoleSize": [0, 0],
    }
    web.attrs["HostConfig"] = shown | usual
    web.attrs["Config"] |= {"Hostname": web.id[:12], "Tty": True, "StopSignal": "SIGTERM", "Entrypoint": ["/init"]}
    expected = shown | {"Tty": True, "Entrypoint": ["/init"]}
    assert read("inspect", container="web")["container"]["other_settings"] == expected
    for unusual in ({"LogConfig": {"Type": "none"}}, {"CgroupnsMode": "host"}, {"MaskedPaths": []}):
        web.attrs["HostConfig"] = unusual
        found = read("inspect", container="web")["container"]["other_settings"]
        # A result leaves out what is empty.
        [(name, value)] = unusual.items()
        assert found == {name: value or "none", "Tty": True, "Entrypoint": ["/init"]}
    web.attrs["HostConfig"] = {"NetworkMode": "container:abc", "LogConfig": {"Type": "x", "Config": {"max-size": "1m"}}}
    web.attrs["Config"] = {"Hostname": "theirs"}
    assert read("inspect", container="web")["container"]["other_settings"] == web.attrs["HostConfig"]
    web.attrs["HostConfig"] = {}
    assert read("inspect", container="web")["container"]["other_settings"] == {"Hostname": "theirs"}


@pytest.mark.parametrize("call", [("diagnose", {"container": "job"}), ("list", {"fields": ["status"]})])
def test_an_end_docker_has_not_told_of_yet_is_asked_for_again(daemon, read, call):
    job = daemon.found["job"]
    ran = {"StartedAt": "2026-01-02T03:59:58Z", "FinishedAt": "2026-01-02T03:59:59.9Z"}
    job.attrs["State"] = {"Status": "exited", "ExitCode": 3, **ran}
    at = datetime.fromisoformat("2026-01-02T03:59:58Z").timestamp()
    actor = {"ID": job.id, "Attributes": {"exitCode": "3"}}
    whole = [{"time": at + n, "Action": name, "Actor": actor} for n, name in enumerate(["create", "start", "die"])]
    action, arguments = call
    # Nothing at all, then all but the end, then the end too.
    with patch("docker_mcp.backend.containers.system_events", side_effect=[[], whole[:2], whole, whole]):
        found = read(action, **arguments)
    told = (
        found["findings"][0]
        if action == "diagnose"
        else next(row["status"] for row in found["containers"] if row["name"] == "job")
    )
    assert told.startswith("Failed with exit code 3 after 1.9 s.")
    with (
        patch("docker_mcp.backend.containers.system_events", return_value=[]) as asked,
        patch("docker_mcp.tools.containers._LATE_SECONDS", 0.05),
        patch("docker_mcp.tools.containers._AGAIN_SECONDS", 0.005),
    ):
        assert "are no longer kept" in read("diagnose", container="job")["findings"][0]
    assert 1 < asked.call_count < 20


def test_an_empty_answer_about_events_is_not_taken_at_once_for_there_being_none(daemon, read):
    created = {"time": 1767323045, "Action": "create", "Actor": {"ID": daemon.found["web"].id}}
    with patch("docker_mcp.backend.containers.system_events", side_effect=[[], [], [created]]):
        assert [event["event"] for event in read("diagnose", container="web")["events"]] == ["created"]
    with patch("docker_mcp.backend.containers.system_events", return_value=[]) as asked:
        found = read("diagnose", container="web")
    assert ("events" in found, found["earlier_events"], asked.call_count) == (False, True, 3)


def test_a_diagnosis_uses_what_it_read_of_the_log_and_of_the_memory(daemon, read):
    web = daemon.found["web"]
    web.stats.return_value["memory_stats"]["usage"] = web.stats.return_value["memory_stats"]["limit"]
    web.logs.side_effect = wrote(b"ready\n")
    findings = read("diagnose", container="web")["findings"]
    assert "Using 100.0% of its memory." in findings
    assert "Nothing like an error logged." in findings
    web.logs.side_effect = docker.errors.DockerException("no log")
    assert "Its log could not be read." in read("diagnose", container="web")["findings"]
    web.attrs["State"] |= {"Status": "exited", "ExitCode": 3}
    web.logs.side_effect = wrote()
    assert "Cause not found: its log is empty." in read("diagnose", container="web")["findings"]


def test_a_list_is_refused_whole_when_its_events_cannot_be_redacted(daemon, refused):
    with patch("docker_mcp.backend.containers.system_events", side_effect=RedactionResetError("start again")):
        assert "start again" in refused("list", fields=["status"])


@pytest.mark.parametrize("failure", [KeyError("Id"), RedactionResetError("start again")])
def test_a_fault_or_a_refusal_to_redact_fails_the_whole_diagnosis(daemon, refused, failure):
    daemon.found["web"].stats.side_effect = failure
    assert "`container` diagnose of 'web' failed" in refused("diagnose", container="web")


def test_events_that_could_not_be_read_are_not_also_called_incomplete(daemon, read):
    with patch("docker_mcp.backend.containers.system_events", side_effect=docker.errors.DockerException("gone")):
        found = read("diagnose", container="web")
    assert "events" in found["unavailable"]
    assert "earlier_events" not in found


def test_diagnose_says_when_the_log_has_more(daemon, read):
    daemon.found["web"].logs.side_effect = wrote(b"x\n" * 31)
    found = read("diagnose", container="web")
    assert (len(found["lines"]), found["earlier_lines"]) == (30, True)


def test_diagnose_finds_an_error_that_is_earlier_than_the_lines_it_shows(daemon, read):
    daemon.found["web"].logs.side_effect = wrote(
        b"2026-01-02T03:04:06Z x\n" * 499, b"2026-01-02T03:04:05Z Error: boom\n"
    )
    found = read("diagnose", container="web")
    assert found["lines"] == ["2026-01-02T03:04:06Z x"] * 30
    assert found["findings"][-1] == 'Last line logged like an error: "Error: boom".'


def test_an_error_in_the_first_second_is_found_by_its_exact_time(daemon, read):
    daemon.found["web"].attrs["State"]["StartedAt"] = "2026-01-02T03:04:05.019315882Z"
    daemon.found["web"].logs.side_effect = wrote(b"2026-01-02T03:04:05.126788387Z Error: boom\n", b"")
    assert read("diagnose", container="web")["findings"][-1] == 'Last line logged like an error: "Error: boom".'
    assert read("logs", container="web")["first_at"] == "2026-01-02T03:04:05Z"


def test_diagnose_shortens_a_long_line_and_says_by_how_much(daemon, read):
    daemon.found["web"].logs.side_effect = wrote(b"x" * 600)
    assert read("diagnose", container="web")["lines"] == ["x" * 500 + "... (100 more characters)"]


# --- several hosts -------------------------------------------------------------------------------


def test_one_of_several_hosts_is_named_in_the_result(daemons, read):
    assert read("list")["host"] == "dev"
    assert read("inspect", container="api", host="prod")["host"] == "prod"


def test_a_list_of_several_hosts_is_one_list_with_each_row_tagged(daemons, read):
    daemons["prod"].found["old"] = made("old", "exited", "Exited (1) 1 day ago")
    found = read("list", host="*")
    assert [(row["host"], row["name"]) for row in found["containers"]] == [
        ("dev", "web"),
        ("prod", "web"),
        ("prod", "api"),
        ("prod", "old"),
    ]
    assert "host" not in found
    # What runs on any host comes before what has stopped on another.
    daemons["dev"].found["old"] = daemons["prod"].found["old"]
    assert [row["name"] for row in read("list", host="*")["containers"]] == ["web", "web", "api", "old", "old"]
    # Whose host each row came from is not part of what is searched.
    assert read("list", host="*", match="prod")["matched"] == 0


def test_a_host_that_cannot_be_read_does_not_lose_the_others(daemons, read):
    daemons["prod"].containers.list.side_effect = docker.errors.DockerException("socket closed")
    found = read("list", host="*")
    assert [row["host"] for row in found["containers"]] == ["dev"]
    assert "socket closed" in found["unavailable"]["prod"]


def test_several_hosts_share_what_one_page_may_hold(daemons, read):
    line = b"x" * 1000 + b"\n"
    for client in daemons.values():
        client.found["web"].logs.side_effect = wrote(line * 100)
    results = read("logs", container="web", host="*")["results"]
    alone = read("logs", container="web", host="dev")
    assert len(results[0]["lines"]) <= len(alone["lines"]) // 2


def test_a_joined_list_is_paged_across_the_hosts(daemons, read):
    first = read("list", host=["prod", "dev"], limit=2)
    assert [(row["host"], row["name"]) for row in first["containers"]] == [("prod", "web"), ("prod", "api")]
    second = read("list", host=["prod", "dev"], limit=2, cursor=first["next_cursor"])
    assert [(row["host"], row["name"]) for row in second["containers"]] == [("dev", "web")]


@pytest.mark.parametrize("action", ["inspect", "logs", "stats", "top", "contents", "diff", "diagnose"])
def test_every_other_action_gives_each_host_apart_and_names_one_without_the_container(daemons, read, action):
    path = {"path": "/etc"} if action == "contents" else {}
    found = read(action, container="web", host="*", **path)
    assert [result["host"] for result in found["results"]] == ["dev", "prod"]
    found = read(action, container="api", host="*", **path)
    assert [result["host"] for result in found["results"]] == ["prod"]
    assert "Not Found" in found["unavailable"]["dev"]


def test_stats_of_several_hosts_are_one_list_with_the_most_memory_first(daemons, read):
    prod = daemons["prod"].found
    prod["api"].stats.return_value = {"memory_stats": {"usage": 9000, "limit": 9000}}
    prod["web"].stats.return_value = {"memory_stats": {"usage": 1024, "limit": 4096}}
    found = read("stats", host="*")
    assert [(row["host"], row["name"]) for row in found["containers"]] == [
        ("prod", "api"),
        ("dev", "web"),
        ("prod", "web"),
    ]
    assert names(read("stats", host="*", limit=1)) == ["api"]
    assert names(read("stats", host="*", limit=1, full=True)) == ["api"]


def test_counts_are_kept_apart_by_host(daemons, read):
    assert read("list", host="*", count=True) == {
        "results": [{"host": "dev", "counts": {"running": 1}}, {"host": "prod", "counts": {"running": 2}}]
    }


def test_a_page_of_one_of_several_hosts_continues_with_that_host_alone(daemons, read, refused):
    found = read("logs", container="web", host="*", limit=1)
    cursor = found["results"][1]["next_cursor"]
    assert "naming that host alone" in refused("logs", container="web", host="*", limit=1, cursor=cursor)
    assert read("logs", container="web", host="prod", limit=1, cursor=cursor)["lines"] == ["ready"]


def test_no_host_having_the_container_is_a_failure(daemons, refused):
    message = refused("inspect", container="nope", host="*")
    assert "No host could be read. dev: " in message
    assert "prod: " in message
