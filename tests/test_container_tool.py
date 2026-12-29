"""The `container` tool as a client calls it, on a Docker that answers from memory."""

import itertools
from unittest.mock import MagicMock, patch

import docker.errors
import pytest

from docker_mcp import _rows
from docker_mcp.exceptions import RedactionResetError
from tests.conftest import docker_clients

HOSTS = "dev=ssh://dev, prod=ssh://prod"


def wrote(stdout=b"", stderr=b""):
    """What `container.logs` does for a container that wrote these."""
    return lambda **asked: iter([stdout if asked["stdout"] else b"", stderr if asked["stderr"] else b""])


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
    container.name = name
    container.commit.return_value.attrs = {"Id": "sha256:" + "b" * 64, "RepoTags": ["app:latest"]}
    container.attrs = document
    container.logs.side_effect = wrote(b"2026-01-02T03:04:05Z ready\n", b"2026-01-02T03:04:06Z Error: boom\n")
    container.stats.return_value = {"memory_stats": {"usage": 2048, "limit": 4096}}
    container.top.return_value = {"Titles": ["PID"], "Processes": [["1"]]}
    container.diff.return_value = [{"Kind": 1, "Path": "/new"}]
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
        self.api.exec_inspect.return_value = {"ExitCode": 0}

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


def test_a_list_shows_what_runs_and_says_what_it_left_out(daemon, read):
    found = read("list")
    assert names(found) == ["web", "db"]
    assert (found["stopped_not_shown"], found["failed_not_shown"]) == (3, ["job"])
    assert found["containers"][0] == {
        "name": "web",
        "id": "776562000000",
        "image": "app:1",
        "state": "running",
        "state_age": "5 minutes",
    }
    daemon.containers.get.assert_not_called()


def test_a_long_list_of_failures_is_cut_and_says_so(daemon, read):
    daemon.found = {f"j{n}": made(f"j{n}", "exited", "Exited (1) 1 day ago") for n in range(23)}
    failed = read("list")["failed_not_shown"]
    assert len(failed) == 21
    assert failed[-2:] == ["j19", "and 3 more"]


@pytest.mark.parametrize("arguments", [{"all": True}, {"state": "exited"}, {"filters": {"exited": 3}}])
def test_asking_for_stopped_containers_leaves_none_out(daemon, read, arguments):
    found = read("list", **arguments)
    assert len(found["containers"]) == 5
    assert "stopped_not_shown" not in found


def test_an_empty_list_is_still_a_list(daemon, read):
    daemon.found = {}
    assert read("list") == {"containers": []}


@pytest.mark.parametrize(("parameter", "key"), [("created_after", "since"), ("created_before", "before")])
def test_two_containers_to_list_from_are_refused_and_one_given_twice_is_not(daemon, read, refused, parameter, key):
    assert f"`{parameter}` and `{key}`" in refused("list", **{parameter: "web", "filters": {key: "db"}})
    read("list", **{parameter: "web", "filters": {key: "web"}})


def test_a_regular_expression_that_never_ends_is_stopped(daemon, read, refused, monkeypatch):
    daemon.found["web"].logs.side_effect = wrote(b"a" * 40 + b"!\n")
    monkeypatch.setattr(_rows, "_MATCH_SECONDS", 1.0)
    assert "was stopped after 1 seconds" in refused("logs", container="web", match="(a+)+$", regex=True)
    assert read("logs", container="web", match="^A+!$", regex=True)["matched"] == 1


def test_every_way_to_choose_reaches_docker_as_its_filter(daemon, read):
    read(
        "list",
        name="w.b",
        label="team",
        project="shop",
        state=["exited", "dead"],
        created_after="a",
        created_before="b",
        filters={"label": "x=1", "network": ["n"], "is-task": True},
    )
    assert daemon.containers.list.call_args.kwargs["filters"] == {
        "name": [r"w\.b"],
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
    assert daemon.containers.get.call_count == 2


def test_a_container_removed_while_it_is_listed_does_not_lose_the_rest(daemon, read):
    listing = [MagicMock(attrs=container.entry) for container in daemon.found.values()]
    daemon.containers.list.side_effect = lambda **_: listing
    del daemon.found["db"]
    found = read("list", fields=["mounts"])
    assert names(found) == ["web"]
    assert found["unavailable"] == {"db": "removed while it was being read"}


def test_rows_can_be_searched_and_paged(daemon, read):
    found = read("list", all=True, match="^(web|job)$", regex=True)
    assert (found["searched"], found["matched"], names(found)) == (5, 0, [])
    assert names(read("list", all=True, match="^W.B", regex=True)) == ["web"]
    found = read("list", all=True, match="JOB")
    assert (found["matched"], names(found)) == (1, ["job"])
    daemon.containers.list.reset_mock()
    first = read("list", all=True, limit=2)
    assert (names(first), first["total"]) == (["web", "db"], 5)
    second = read("list", all=True, limit=2, cursor=first["next_cursor"])
    assert names(second) == ["job", "done"]
    last = read("list", all=True, limit=2, cursor=second["next_cursor"])
    assert names(last) == ["new"]
    assert "next_cursor" not in last
    daemon.containers.list.assert_called_once()


def test_a_search_that_is_not_a_regular_expression_is_refused(daemon, refused):
    message = refused("list", match="(", regex=True)
    assert "`match` is not a valid regular expression" in message
    assert "leave out `regex`" in message


def test_a_cursor_is_refused_for_another_call(daemon, read, refused):
    cursor = read("list", all=True, limit=2)["next_cursor"]
    assert "different arguments" in refused("list", all=True, limit=3, cursor=cursor)
    assert "not one this server issued" in refused("list", cursor="nonsense")


# --- one container -------------------------------------------------------------------------------


def test_inspect_gives_the_summary_some_fields_or_the_document(daemon, read):
    daemon.found["web"].attrs["Config"]["Labels"] = {"traefik.enable": "", "team": "x"}
    summary = read("inspect", container="web")["container"]
    # A label is often a name alone.
    assert summary["labels"] == {"traefik.enable": "", "team": "x"}
    assert summary["environment"] == ["LEVEL=debug"]
    assert "raw" not in summary
    chosen = read("inspect", container="web", fields=["image", "Config.Env"])["container"]
    assert chosen == {"name": "web", "id": "776562000000", "image": "app:1", "raw": {"Config.Env": ["LEVEL=debug"]}}
    daemon.found["web"].attrs["Config"]["Entrypoint"] = None
    whole = read("inspect", container="web", full=True)["container"]
    assert whole == {"name": "web", "id": "776562000000", "raw": daemon.found["web"].attrs}


def test_a_missing_container_says_how_to_find_one(daemon, refused):
    message = refused("inspect", container="nope")
    assert "`container` inspect of 'nope' failed: 404 Client Error: Not Found" in message
    assert message.endswith('Use action "list" with `all` for the containers there are.')
    assert "http" not in message


def test_logs_give_the_last_lines_and_say_when_there_are_more(daemon, read):
    assert read("logs", container="web") == {
        "lines": ["ready", "stderr: Error: boom"],
        "first_at": "2026-01-02T03:04:05Z",
        "last_at": "2026-01-02T03:04:06Z",
    }
    assert daemon.found["web"].logs.call_args.kwargs["tail"] == 201
    assert read("logs", container="web", tail=1)["earlier_lines"] is True
    assert read("logs", container="web", timestamps=True)["lines"][0] == "2026-01-02T03:04:05Z ready"


def test_a_search_reads_the_whole_log_unless_told_how_much(daemon, read):
    found = read("logs", container="web", match="ERROR")
    assert (found["lines"], found["searched"], found["matched"]) == (["stderr: Error: boom"], 2, 1)
    assert daemon.found["web"].logs.call_args.kwargs["tail"] == "all"
    read("logs", container="web", match="ERROR", tail=5)
    assert daemon.found["web"].logs.call_args.kwargs["tail"] == 6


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
    assert read("diff", container="web") == {"changes": ["added /new"]}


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
        rows = read("list", all=True, fields=["Status"])["containers"]
    found = {row["name"]: row["status"] for row in rows}
    assert found["job"] == "Failed with exit code 3."
    assert found["done"] == "Finished with exit code 0."
    assert found["new"] == "Never started."
    asked.assert_called_once()
    assert asked.call_args.kwargs["filters"]["type"] == "container"
    assert "container" not in asked.call_args.kwargs["filters"]


def test_the_events_are_not_read_where_no_status_is_asked_for(daemon, read):
    daemon.found["web"].attrs["State"]["Status"] = "exited"
    with patch("docker_mcp.backend.containers.system_events", return_value=[]) as asked:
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
        assert "start again" in refused("list", all=True, fields=["status"])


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
    ]
    assert (found["stopped_not_shown"], found["failed_not_shown"]) == (1, ["prod: old"])
    assert "host" not in found
    daemons["dev"].found["old"] = daemons["prod"].found["old"]
    assert read("list", host="*")["stopped_not_shown"] == 2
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


@pytest.mark.parametrize("action", ["inspect", "logs", "stats", "top", "diff", "diagnose"])
def test_every_other_action_gives_each_host_apart_and_names_one_without_the_container(daemons, read, action):
    found = read(action, container="web", host="*")
    assert [result["host"] for result in found["results"]] == ["dev", "prod"]
    found = read(action, container="api", host="*")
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
