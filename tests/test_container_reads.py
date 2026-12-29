"""The back end's reads of containers: what Docker sends turned into what a client is told."""

from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from docker_mcp._words import moment
from docker_mcp.backend import _record, containers
from docker_mcp.backend._utils import MAX_PAYLOAD_BYTES
from docker_mcp.exceptions import ToolInputError
from docker_mcp.objects import containers as model
from docker_mcp.objects.container_diagnosis import TELLING_EVENTS

FULL_ID = "ab" * 32
MIB = 1024 * 1024


@pytest.fixture
def client():
    """The docker-py client every read gets."""
    with patch("docker_mcp.backend.containers._get_client") as get_client:
        yield get_client.return_value


@pytest.fixture
def container(client):
    """The one container it has, running."""
    found = MagicMock()
    found.attrs = {"Id": FULL_ID, "Name": "/web", "State": {"Status": "running"}}
    client.containers.get.return_value = found
    return found


def inspected(client, **parts) -> dict[str, Any]:
    """The summary of an inspect document with these parts."""
    client.containers.get.return_value = MagicMock(attrs={"Id": FULL_ID, "Name": "/web", **parts})
    return dict(model.summary(containers.container_inspect("web")))


def listed(client, **entry) -> dict[str, Any]:
    """The row of a list entry with these parts."""
    client.containers.list.return_value = [MagicMock(attrs={"Id": FULL_ID, "Names": ["/web"], **entry})]
    [entry] = containers.container_list()
    return dict(model.row(entry))


def ago(**span):
    return (datetime.now(UTC) - timedelta(**span)).isoformat().replace("+00:00", "Z")


# --- inspect -------------------------------------------------------------------------------------


def test_inspect_gives_dockers_own_document_and_the_summary_is_made_from_it(client, container):
    document = containers.container_inspect("web")
    assert document is container.attrs
    summary = model.summary(document)
    assert (summary["name"], summary["id"], summary.get("state")) == ("web", FULL_ID[:12], "running")


def test_a_running_container_has_no_exit_code_and_a_stopped_one_does(client):
    running = inspected(client, State={"Status": "running", "ExitCode": 0, "StartedAt": ago(minutes=5, seconds=2)})
    assert "exit_code" not in running
    assert running["state_age"] == "5 minutes"
    stopped = inspected(
        client,
        State={"Status": "exited", "ExitCode": 0, "StartedAt": ago(hours=5), "FinishedAt": ago(hours=3, seconds=2)},
    )
    assert stopped["exit_code"] == 0
    assert stopped["state_age"] == "3 hours ago"


def test_long_ids_are_short_in_a_summary(client):
    mounts = [{"Name": "ab" * 32, "Destination": "/data", "RW": True}, {"Name": "db", "Destination": "/db"}]
    summary = inspected(client, Config={"Image": "sha256:" + "cd" * 32}, Mounts=mounts)
    assert summary["image"] == "cd" * 6
    assert summary["mounts"] == [f"{'ab' * 6}...:/data:rw", "db:/db:ro"]


def test_a_restarting_container_is_described_by_its_last_exit(client):
    state = {
        "Status": "restarting",
        "ExitCode": 137,
        "StartedAt": ago(hours=9),
        "FinishedAt": ago(minutes=3, seconds=2),
    }
    summary = inspected(client, State=state)
    assert (summary["exit_code"], summary["state_age"]) == (137, "3 minutes ago")


def test_a_container_that_never_ran_has_an_exit_code_only_if_it_failed_to_start(client):
    never = {"Status": "created", "StartedAt": "0001-01-01T00:00:00Z", "FinishedAt": "0001-01-01T00:00:00Z"}
    summary = inspected(client, State={**never, "ExitCode": 0})
    assert not {"exit_code", "started_at", "finished_at", "state_age"} & set(summary)
    failed = inspected(client, State={**never, "ExitCode": 127, "Error": "no such file"})
    assert failed["exit_code"] == 127
    assert failed["error"] == "no such file"


def test_times_are_rfc_3339_in_utc_to_the_second(client):
    summary = inspected(client, Created="2026-01-02T05:04:05.123456789+02:00")
    assert summary["created_at"] == "2026-01-02T03:04:05Z"


def test_a_summary_leaves_out_what_is_only_a_default(client):
    summary = inspected(
        client,
        State={"Status": "exited", "OOMKilled": False, "Error": "", "Health": {"Status": "none"}},
        RestartCount=0,
        HostConfig={"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}},
        Config={"WorkingDir": "/", "User": ""},
    )
    assert not {"oom_killed", "error", "health", "restart_count", "restart_policy", "working_dir"} & set(summary)


def test_root_is_named_where_docker_leaves_the_user_blank(client):
    assert inspected(client, Config={"User": ""})["user"] == "root"
    assert inspected(client, Config={"User": "app"})["user"] == "app"
    assert "user" not in inspected(client, Config={"User": ""}, Platform="windows")


def test_usage_leaves_out_what_was_not_used():
    assert not {"network_received", "network_sent", "disk_read", "disk_written"} & model.usage({}).keys()


def test_restarts_are_counted_when_there_is_a_policy(client):
    policy = {"RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3}}
    summary = inspected(client, RestartCount=0, HostConfig=policy, State={"OOMKilled": True})
    assert summary["restart_policy"] == "on-failure:3"
    assert summary["restart_count"] == 0
    assert summary["oom_killed"] is True


@pytest.mark.parametrize(
    ("host_config", "limits"),
    [
        ({"Memory": 256 * MIB}, {"memory_bytes": 256 * MIB, "memory": "256 MiB"}),
        (
            {"Memory": 256 * MIB, "MemorySwap": 512 * MIB},
            {"memory_bytes": 256 * MIB, "memory": "256 MiB", "memory_and_swap": "512 MiB"},
        ),
        (
            {"Memory": 256 * MIB, "MemorySwap": -1},
            {"memory_bytes": 256 * MIB, "memory": "256 MiB", "memory_and_swap": "unlimited"},
        ),
        ({"NanoCpus": 500_000_000}, {"cpus": 0.5}),
        ({"CpuQuota": 150_000}, {"cpus": 1.5}),
        ({"CpuQuota": 50_000, "CpuPeriod": 50_000}, {"cpus": 1.0}),
        ({"CpuQuota": -1, "PidsLimit": -1, "CpusetCpus": ""}, {}),
        ({"PidsLimit": 100, "CpusetCpus": "0-1"}, {"pids": 100, "cpuset": "0-1"}),
    ],
)
def test_only_limits_that_are_set_are_given(client, host_config, limits):
    assert inspected(client, HostConfig=host_config)["limits"] == limits


def test_mounts_give_source_destination_and_mode(client):
    mounts = [
        {"Type": "volume", "Name": "data", "Source": "/var/lib/docker/volumes/data", "Destination": "/d", "RW": True},
        {"Type": "bind", "Source": "/srv", "Destination": "/s", "RW": False},
    ]
    summary = inspected(client, Mounts=mounts, HostConfig={"Tmpfs": {"/run": "size=1m"}})
    assert summary["mounts"] == ["data:/d:rw", "/srv:/s:ro", "tmpfs:/run:rw"]


def test_compose_and_swarm_labels_become_project_and_service(client):
    labels = {"com.docker.compose.project": "shop", "com.docker.compose.service": "api", "team": "core"}
    summary = inspected(client, Config={"Labels": labels, "Env": ["A=1"]})
    assert (summary["project"], summary["service"], summary["labels"]) == ("shop", "api", {"team": "core"})
    assert summary["environment"] == ["A=1"]
    usual, own = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "PATH=/opt/bin:/usr/bin"
    assert inspected(client, Config={"Env": [usual, "A=1"]})["environment"] == ["A=1"]
    assert inspected(client, Config={"Env": [own]})["environment"] == [own]
    assert inspected(client, Config={"Labels": {"com.docker.swarm.service.name": "s"}})["service"] == "s"


def test_the_command_is_quoted_as_a_shell_would_need(client):
    assert inspected(client, Path="sh", Args=["-c", "echo a b"])["command"] == "sh -c 'echo a b'"


def test_the_health_checks_docker_kept_are_given(client):
    log = [{"End": "2026-01-02T03:04:05Z", "ExitCode": 1, "Output": "refused\n"}]
    client.containers.get.return_value = MagicMock(attrs={"Id": FULL_ID, "State": {"Health": {"Log": log}}})
    checks = model.health_checks(containers.container_inspect("web"))
    assert checks == [{"at": "2026-01-02T03:04:05Z", "exit_code": 1, "output": "refused"}]


# --- list ----------------------------------------------------------------------------------------


def test_a_list_asks_docker_once_for_all_and_inspects_nothing(client):
    client.containers.list.return_value = []
    assert containers.container_list() == []
    client.containers.list.assert_called_once_with(all=True, sparse=True)


def test_filters_reach_docker_as_filters(client):
    # docker-py also takes `since` and `before` as arguments, which the Engine ignores.
    client.containers.list.return_value = []
    containers.container_list({"since": ["abc"], "status": ["exited"]})
    assert client.containers.list.call_args.kwargs["filters"] == {"since": ["abc"], "status": ["exited"]}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("Up 5 minutes", {"state_age": "5 minutes"}),
        ("Up 2 hours (healthy)", {"state_age": "2 hours", "health": "healthy"}),
        ("Up 3 seconds (health: starting)", {"state_age": "3 seconds", "health": "starting"}),
        ("Up 3 days (Paused)", {"state_age": "3 days"}),
        ("Exited (137) 3 weeks ago", {"state_age": "3 weeks ago", "exit_code": 137}),
        ("Exited (0) About a minute ago", {"state_age": "About a minute ago", "exit_code": 0}),
        ("Restarting (1) 4 seconds ago", {"state_age": "4 seconds ago", "exit_code": 1}),
        ("Created", {}),
        ("Something new", {}),
        ("", {}),
    ],
)
def test_a_rows_state_is_read_from_dockers_text(client, status, expected):
    row = listed(client, Status=status, State="x")
    assert {key: row[key] for key in ("state_age", "exit_code", "health") if key in row} == expected


def test_a_port_published_on_ipv4_and_ipv6_is_given_once(client):
    ports = [
        {"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},  # noqa: S104
        {"IP": "::", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
        {"IP": "::1", "PrivatePort": 90, "PublicPort": 90, "Type": "udp"},
        {"PrivatePort": 443, "Type": "tcp"},
    ]
    assert listed(client, Ports=ports)["ports"] == ["0.0.0.0:8080->80/tcp", "443/tcp", "[::1]:90->90/udp"]


def test_a_row_and_a_summary_write_ports_and_networks_alike(client):
    networks = {"Networks": {"n": {"IPAddress": "10.0.0.2"}, "off": {"IPAddress": ""}}}
    row = listed(
        client,
        Ports=[{"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"}],  # noqa: S104
        NetworkSettings=networks,
    )
    published = {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]}}  # noqa: S104
    summary = inspected(client, NetworkSettings=networks | published, State={"Status": "running"})
    assert row["ports"] == summary["ports"] == ["0.0.0.0:8080->80/tcp"]
    assert row["networks"] == summary["networks"] == {"n": "10.0.0.2", "off": "no address"}


def test_one_that_is_not_running_has_the_ports_it_was_asked_to_publish(client):
    bindings = {
        "80/tcp": [{"HostIp": "", "HostPort": "8080"}, {"HostIp": "::1", "HostPort": "81"}],
        "53/udp": [{"HostIp": "127.0.0.1", "HostPort": ""}],
        "443/tcp": [{"HostIp": "", "HostPort": ""}],
    }
    config = {"ExposedPorts": {"80/tcp": {}, "9/tcp": {}}}
    summary = inspected(client, State={"Status": "exited"}, HostConfig={"PortBindings": bindings}, Config=config)
    assert summary["ports"] == [
        "127.0.0.1:any->53/udp",
        "8080->80/tcp",
        "9/tcp",
        "[::1]:81->80/tcp",
        "any->443/tcp",
    ]


def test_what_it_was_given_on_its_networks_is_shown(client):
    labels = {"com.docker.compose.project": "shop", "com.docker.compose.service": "api"}
    own = {"IPAMConfig": None, "Aliases": ["web", "api", FULL_ID[:12]]}
    given = {"IPAMConfig": {"IPv4Address": "10.0.0.9"}, "Aliases": ["web", "cache"], "DriverOpts": {"a": "b"}}
    networks = {"Networks": {"front": own, "back": given}}
    summary = inspected(client, Name="/web", NetworkSettings=networks, Config={"Labels": labels})
    assert summary["other_settings"] == {
        "IPAMConfig": {"back": {"IPv4Address": "10.0.0.9"}},
        "Aliases": {"back": ["cache"]},
        "DriverOpts": {"back": {"a": "b"}},
    }


def test_nothing_is_a_setting_where_docker_leaves_the_default_blank(client):
    summary = inspected(client, HostConfig={"Init": False, "CpuShares": 0}, Config={"StopTimeout": 0})
    assert summary["other_settings"] == {"Init": False, "StopTimeout": 0}
    summary = inspected(client, HostConfig={"Init": None}, Config={"StopTimeout": None})
    assert not summary.get("other_settings")


def test_a_linked_containers_row_has_its_own_name_and_an_untagged_image_a_short_id(client):
    row = listed(client, Names=["/other/alias", "/db"], Image="sha256:" + "c" * 64)
    assert (row["name"], row["image"]) == ("db", "c" * 12)


def test_a_row_has_only_the_fields_said_to_be_in_one(client):
    labels = {"com.docker.compose.project": "p", "com.docker.compose.service": "s"}
    row = listed(client, Status="Exited (1) 2 days ago (unhealthy)", State="exited", Image="i", Labels=labels)
    assert set(row) == set(model.ROW_FIELDS)


# --- logs ----------------------------------------------------------------------------------------


def test_logs_are_read_without_following_and_split_into_timed_lines(container):
    container.logs.return_value = iter([b"2026-01-02T03:04:05.123456789Z one\r\n2026-01-02T03:0", b"4:06Z \nplain\n"])
    reading = containers.container_logs("web", stream="stdout")
    assert reading == {
        "lines": [
            {"at": moment("2026-01-02T03:04:05.123456Z"), "text": "one", "stream": "stdout"},
            {"at": moment("2026-01-02T03:04:06Z"), "text": "", "stream": "stdout"},
            {"text": "plain", "stream": "stdout"},
        ],
        "earlier": False,
    }
    assert container.logs.call_args.kwargs == {
        "stream": True,
        "follow": False,
        "stdout": True,
        "stderr": False,
        "timestamps": True,
        "tail": "all",
    }


@pytest.mark.parametrize(("written", "earlier"), [(3, True), (2, False), (0, False)])
def test_one_line_more_is_read_to_tell_whether_there_are_earlier_ones(container, written, earlier):
    container.logs.return_value = iter([b"line\n" * written])
    reading = containers.container_logs("web", tail=2)
    assert container.logs.call_args.kwargs["tail"] == 3
    assert (len(reading["lines"]), reading["earlier"]) == (min(written, 2), earlier)


def test_both_streams_are_read_each_alone(container):
    container.logs.side_effect = lambda **asked: iter([b"out\n" if asked["stdout"] else b"err\n"])
    assert containers.container_logs("web")["lines"] == [
        {"text": "out", "stream": "stdout"},
        {"text": "err", "stream": "stderr"},
    ]
    asked = [(call.kwargs["stdout"], call.kwargs["stderr"]) for call in container.logs.call_args_list]
    assert asked == [(True, False), (False, True)]


def test_a_log_time_with_an_offset_is_given_in_utc(container):
    container.logs.return_value = iter([b"2026-07-02T12:00:00.123456789+01:00 hi\n"])
    assert containers.container_logs("web")["lines"] == [
        {"at": moment("2026-07-02T11:00:00.123456Z"), "text": "hi", "stream": "stdout"}
    ]


@pytest.mark.parametrize("since", [0, "600000h"])
def test_a_start_before_1970_is_the_start_of_the_log(container, since):
    container.logs.return_value = iter([])
    containers.container_logs("web", since=since)
    assert "since" not in container.logs.call_args.kwargs


def test_one_stream_and_a_window_are_asked_of_docker(container):
    container.logs.return_value = iter([])
    containers.container_logs("web", since="2026-01-02T03:04:05Z", until=1800000000, stream="stderr")
    asked = container.logs.call_args.kwargs
    assert (asked["stdout"], asked["stderr"]) == (False, True)
    assert (asked["since"], asked["until"]) == (1767323045.0, 1800000000.0)


@pytest.mark.parametrize("payload", [bytearray(b"whole\n"), iter([bytearray(b"who"), "le\n"])])
def test_a_log_in_any_form_docker_py_gives_is_text(container, payload):
    container.logs.return_value = payload
    assert containers.container_logs("web", stream="stdout")["lines"] == [{"text": "whole", "stream": "stdout"}]


def test_a_log_too_large_to_hold_is_refused_without_reading_it_all(container):
    chunk, pulled = b"x" * MIB, 0

    def endless():
        nonlocal pulled
        while True:
            pulled += 1
            yield chunk

    container.logs.return_value = endless()
    with pytest.raises(ToolInputError, match="exceeded max_bytes.*Request fewer lines"):
        containers.container_logs("web", tail=5)
    assert pulled == MAX_PAYLOAD_BYTES // MIB + 1


# --- stats ---------------------------------------------------------------------------------------


def test_usage_is_worked_out_as_docker_stats_does(container):
    container.stats.return_value = sample = {
        "cpu_stats": {"cpu_usage": {"total_usage": 200}, "system_cpu_usage": 2000, "online_cpus": 2},
        "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 1000},
        "memory_stats": {"usage": 200 * MIB, "limit": 500 * MIB, "stats": {"inactive_file": 50 * MIB}},
        "networks": {"eth0": {"rx_bytes": MIB, "tx_bytes": 5}, "eth1": {"rx_bytes": MIB, "tx_bytes": 5}},
        "blkio_stats": {
            "io_service_bytes_recursive": [{"op": "Read", "value": 8}, {"op": "write", "value": 4}, {"op": "x"}]
        },
        "pids_stats": {"current": 7},
    }
    reading = containers.container_stats("web")
    assert reading is sample
    assert model.usage(sample) == {
        "cpu_percent": 20.0,
        "memory_used_bytes": 150 * MIB,
        "memory_used": "150 MiB",
        "memory_limit_bytes": 500 * MIB,
        "memory_limit": "500 MiB",
        "memory_percent": 30.0,
        "network_received": "2 MiB",
        "network_sent": "10 B",
        "disk_read": "8 B",
        "disk_written": "4 B",
        "processes": 7,
    }
    # `decode` is only for a stream, and a first sample has no earlier one to compare with.
    container.stats.assert_called_once_with(stream=False)


def test_memory_on_cgroup_v1_leaves_out_the_cache_docker_stats_does(container):
    stats = {"inactive_file": 1, "total_inactive_file": 100, "cache": 900}
    container.stats.return_value = {"memory_stats": {"usage": 1000, "limit": 2000, "stats": stats}}
    reading = containers.container_stats("web")
    assert reading is not None
    assert model.usage(reading).get("memory_used_bytes") == 900


def test_a_sample_missing_what_a_platform_does_not_report_counts_as_zero(container):
    container.stats.return_value = {}
    reading = containers.container_stats("web")
    assert reading is not None
    assert {value for value in model.usage(reading).values() if not isinstance(value, str)} == {0}


def test_a_stopped_container_uses_nothing_and_is_not_sampled(container):
    container.attrs["State"]["Status"] = "exited"
    assert containers.container_stats("web") is None
    container.stats.assert_not_called()


# --- top, diff, events ---------------------------------------------------------------------------


def test_each_process_is_named_by_its_columns(container):
    container.top.return_value = {"Titles": ["PID", "CMD"], "Processes": [["1", "sh"], ["7", "sleep"]]}
    assert model.processes(containers.container_top("web", "aux")) == [
        {"PID": "1", "CMD": "sh"},
        {"PID": "7", "CMD": "sleep"},
    ]
    container.top.assert_called_once_with(ps_args="aux")


def test_a_stopped_container_has_no_processes_to_list(container):
    container.attrs["State"]["Status"] = "exited"
    with pytest.raises(ToolInputError, match=r"'web' is not running \(exited\)"):
        containers.container_top("web")


def test_changes_are_words(container):
    container.diff.return_value = [{"Kind": 0, "Path": "/a"}, {"Kind": 1, "Path": "/b"}, {"Kind": 2, "Path": "/c"}]
    assert model.changes(containers.container_diff("web")["changes"]) == ["changed /a", "added /b", "deleted /c"]
    container.diff.return_value = None
    assert containers.container_diff("web") == {"changes": [], "document": container.attrs}


def test_events_are_read_up_to_the_daemons_own_time_and_only_the_telling_ones(client):
    client.info.return_value = {"SystemTime": "2026-01-02T03:04:05Z"}
    events = [{"time": 1767323045, "Action": "die", "Actor": {"Attributes": {"exitCode": "3"}}}]
    with patch("docker_mcp.backend.containers.system_events", return_value=events) as read:
        past = containers.container_past("web", "2026-01-01T00:00:00Z", TELLING_EVENTS)
    assert past == {"events": events, "done": [], "read_at": moment("2026-01-02T03:04:05Z")}
    asked = read.call_args.kwargs
    assert asked["until"] == "2026-01-02T03:04:05Z"
    assert asked["filters"]["container"] == "web"
    assert not [event for event in asked["filters"]["event"] if event.startswith("exec")]


def test_what_this_server_did_is_told_by_the_daemons_clock(client, monkeypatch):
    # The host is an hour ahead, and took two seconds to say so.
    here = 1767323045
    monkeypatch.setattr(_record, "_done", deque([_record.Done("web", "stop", here - 60, here - 50)]))
    ticks = iter([here - 1, here + 1])
    monkeypatch.setattr(containers.time, "time", lambda: next(ticks))
    client.info.return_value = {"SystemTime": "2026-01-02T04:04:05Z"}
    with patch("docker_mcp.backend.containers.system_events", return_value=[]):
        assert containers.container_past("web", "0")["done"] == [_record.Done("web", "stop", here + 3540, here + 3550)]


def test_without_the_daemons_clock_nothing_is_said_to_be_this_servers_doing(client):
    client.info.return_value = {}
    with _record.recorded("web", "stop"), patch("docker_mcp.backend.containers.system_events", return_value=[]):
        assert containers.container_past("web", "0")["done"] == []
