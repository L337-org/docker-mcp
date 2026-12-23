import contextlib
from unittest.mock import MagicMock, patch

import pytest

from docker_mcp.backend._cli import CliResult
from docker_mcp.backend.compose import (
    _global_args,
    _split_cp_arg,
    _wait_compose,
    compose_build,
    compose_config,
    compose_cp,
    compose_down,
    compose_exec,
    compose_images,
    compose_kill,
    compose_list,
    compose_logs,
    compose_pause,
    compose_port,
    compose_ps,
    compose_pull,
    compose_restart,
    compose_run,
    compose_start,
    compose_stop,
    compose_top,
    compose_unpause,
    compose_up,
)
from docker_mcp.exceptions import RemoteFailureError, ToolInputError


@pytest.fixture(autouse=True)
def _stub_plugin_check():  # pyright: ignore[reportUnusedFunction]
    # Every test that calls `_run_compose` ultimately calls `require_plugin("compose")`.
    # We don't want those tests to shell out to a real `docker compose version` probe.
    with patch("docker_mcp.backend.compose.require_plugin"):
        yield


def _ok(stdout: str = "", stderr: str = "") -> CliResult:
    return CliResult(returncode=0, stdout=stdout, stderr=stderr, truncated=False)


def _fail(stderr: str, returncode: int = 1) -> CliResult:
    return CliResult(returncode=returncode, stdout="", stderr=stderr, truncated=False)


def _fake_session() -> MagicMock:
    session = MagicMock()
    session.stage_tree.return_value = "/tmp/remote/tree1"
    session.stage_file.return_value = "/tmp/remote/file1"
    session.reserve_path.return_value = "/tmp/remote/fetch1"
    return session


def _session_cm(session):
    """A `remote_cli_session`-shaped context manager yielding a pre-built fake session."""

    @contextlib.contextmanager
    def _cm(host, *, timeout):
        yield session

    return _cm


# ---------- _global_args ----------


def test_global_args_empty_when_all_none():
    assert _global_args(None, None, None) == []


def test_global_args_multiple_files_and_profiles():
    assert _global_args(["a.yml", "b.yml"], "demo", ["dev", "tools"]) == [
        "-f",
        "a.yml",
        "-f",
        "b.yml",
        "--project-name",
        "demo",
        "--profile",
        "dev",
        "--profile",
        "tools",
    ]


# ---------- compose_up ----------


def test_compose_up_minimal_uses_detach():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_up()
    args = run.call_args.args[0]
    assert args[:2] == ["compose", "up"]
    assert "-d" in args


def test_compose_up_passes_global_flags_and_subcommand_flags():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_up(
            project_dir="/tmp/proj",
            files=["docker-compose.yml", "docker-compose.override.yml"],
            project_name="demo",
            profiles=["dev"],
            services=["web", "db"],
            build=True,
            pull="always",
            remove_orphans=True,
        )
    args = run.call_args.args[0]
    # Global flags come before the subcommand
    assert args.index("-f") < args.index("up")
    assert args.index("--project-name") < args.index("up")
    assert args.index("--profile") < args.index("up")
    # Subcommand flags
    assert "--build" in args
    assert "--pull" in args and args[args.index("--pull") + 1] == "always"
    assert "--remove-orphans" in args
    # Never blocks: waiting for the project is system_wait(kind="compose").
    assert "--wait" not in args
    # Services tacked on at the end
    assert args[-2:] == ["web", "db"]
    # cwd forwarded
    assert run.call_args.kwargs["cwd"] == "/tmp/proj"


# ---------- compose_down ----------


def test_compose_down_includes_volumes_and_orphans_when_set():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_down(volumes=True, remove_orphans=True)
    args = run.call_args.args[0]
    assert "down" in args
    assert "--volumes" in args
    assert "--remove-orphans" in args


# ---------- compose_ps ----------


def test_compose_ps_parses_ndjson():
    body = '{"Name":"web","State":"running"}\n{"Name":"db","State":"running"}\n'
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok(body)):
        result = compose_ps()
    assert result["services"] == [
        {"Name": "web", "State": "running"},
        {"Name": "db", "State": "running"},
    ]
    assert result["raw"]["returncode"] == 0
    # `services` is stdout, parsed; the raw text would only repeat it.
    assert "stdout" not in result["raw"]


def test_compose_ps_handles_single_object_response():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok('{"Name":"web"}')):
        result = compose_ps()
    assert result["services"] == [{"Name": "web"}]


def test_compose_ps_returns_empty_services_on_failure():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_fail("no such project")):
        result = compose_ps()
    assert result["services"] == []
    assert result["raw"]["returncode"] == 1
    assert "no such project" in result["raw"]["stderr"]
    # Nothing was parsed, so stdout is the only copy of whatever the CLI printed there.
    assert "stdout" in result["raw"]


def test_compose_ps_passes_all_and_services():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("[]")) as run:
        compose_ps(services=["web"], all=True)
    args = run.call_args.args[0]
    assert args[-3:] == ["--all", "web"] or args[-2:] == ["--all", "web"] or "--all" in args


# ---------- compose_logs ----------


def test_compose_logs_default_tail_and_no_color():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("hello")) as run:
        result = compose_logs()
    args = run.call_args.args[0]
    assert "--no-color" in args
    # The prefix is the only thing that says which service wrote a line.
    assert "--no-log-prefix" not in args
    assert args[args.index("--tail") + 1] == "200"
    assert result["stdout"] == "hello"


def test_compose_logs_tail_all_literal():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_logs(tail="all")
    args = run.call_args.args[0]
    assert args[args.index("--tail") + 1] == "all"


def test_compose_logs_tail_defaults_bounded():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_logs()
    args = run.call_args.args[0]
    assert args[args.index("--tail") + 1] == "200"


def test_compose_logs_with_since_until_timestamps_services():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_logs(since="10m", until="2024-01-01T00:00:00", timestamps=True, services=["web"])
    args = run.call_args.args[0]
    assert args[args.index("--since") + 1] == "10m"
    assert args[args.index("--until") + 1] == "2024-01-01T00:00:00"
    assert "--timestamps" in args
    assert args[-1] == "web"


# ---------- compose_config ----------


def test_compose_config_default_returns_yaml_text():
    yaml_text = "services:\n  web:\n    image: nginx\n"
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok(yaml_text)) as run:
        result = compose_config()
    args = run.call_args.args[0]
    assert "config" in args
    assert "--format" not in args  # default is yaml
    assert result["config"] == yaml_text


def test_compose_config_json_returns_parsed_dict():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok('{"services": {"web": {}}}')) as run:
        result = compose_config(format="json")
    args = run.call_args.args[0]
    assert args[args.index("--format") + 1] == "json"
    assert result["config"] == {"services": {"web": {}}}


def test_compose_config_services_only_lists_names():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("web\ndb\n")) as run:
        result = compose_config(services_only=True)
    args = run.call_args.args[0]
    assert "--services" in args
    assert "--format" not in args  # services list and --format json are exclusive
    assert result["config"] == "web\ndb\n"


def test_compose_config_returns_none_on_failure():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_fail("invalid compose file")):
        result = compose_config(format="json")
    assert result["config"] is None
    assert result["raw"]["returncode"] == 1
    assert "stdout" in result["raw"]


def test_compose_config_leaves_stdout_out_of_raw_once_config_carries_it():
    yaml_body = "services:\n  web: {}\n"
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok(yaml_body)):
        rendered = compose_config()
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok('{"services": {"web": {}}}')):
        parsed = compose_config(format="json")
    assert (rendered["config"], parsed["config"]) == (yaml_body, {"services": {"web": {}}})
    for result in (rendered, parsed):
        assert set(result["raw"]) == {"returncode", "stderr", "truncated"}


# ---------- compose_build / compose_pull / compose_restart ----------


def test_compose_build_flags():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_build(pull=True, no_cache=True, services=["web"])
    args = run.call_args.args[0]
    assert "build" in args
    assert "--pull" in args
    assert "--no-cache" in args
    assert args[-1] == "web"


def test_compose_pull_ignore_failures():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_pull(ignore_pull_failures=True, services=["web", "db"])
    args = run.call_args.args[0]
    assert "pull" in args
    assert "--ignore-pull-failures" in args
    assert args[-2:] == ["web", "db"]


def test_compose_restart_with_stop_timeout():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_restart(stop_timeout_seconds=30, services=["web"])
    args = run.call_args.args[0]
    assert "restart" in args
    assert args[args.index("--timeout") + 1] == "30"
    assert args[-1] == "web"


# ---------- compose_run / compose_exec ----------


def test_compose_run_is_always_detached_keeps_its_container_and_has_no_tty():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_run(service="web", command=["python", "-V"])
    args = run.call_args.args[0]
    assert args[:2] == ["compose", "run"]
    assert "-T" in args
    assert "-d" in args
    # Removing it on exit would delete the logs and exit code before anything could read them.
    assert "--rm" not in args
    # service must come before command argv so docker can distinguish them
    assert args.index("web") < args.index("python")
    assert args[-2:] == ["python", "-V"]


def test_compose_run_with_env_workdir_user_name():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_run(
            service="web",
            command=["sh", "-c", "echo hi"],
            workdir="/srv",
            user="1000:1000",
            env={"FOO": "1", "BAR": "two"},
            name="oneoff",
            no_deps=True,
        )
    args = run.call_args.args[0]
    assert "--no-deps" in args
    assert args[args.index("--workdir") + 1] == "/srv"
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[args.index("--name") + 1] == "oneoff"
    # One --env per name, with the values in the CLI's environment rather than its command line.
    env_values = [args[i + 1] for i, a in enumerate(args) if a == "--env"]
    assert set(env_values) == {"FOO", "BAR"}
    assert run.call_args.kwargs["extra_env"] == {"FOO": "1", "BAR": "two"}


def test_compose_exec_uses_no_tty_and_passes_argv():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_exec(service="web", command=["ls", "/srv"])
    args = run.call_args.args[0]
    assert args[:2] == ["compose", "exec"]
    assert "-T" in args
    assert args.index("web") < args.index("ls")
    assert args[-2:] == ["ls", "/srv"]


def test_compose_exec_with_index_workdir_user_env():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_exec(
            service="web",
            command=["env"],
            index=3,
            workdir="/app",
            user="root",
            env={"DEBUG": "1"},
        )
    args = run.call_args.args[0]
    assert args[args.index("--index") + 1] == "3"
    assert args[args.index("--workdir") + 1] == "/app"
    assert args[args.index("--user") + 1] == "root"
    assert args[args.index("--env") + 1] == "DEBUG"
    assert run.call_args.kwargs["extra_env"] == {"DEBUG": "1"}


# ---------- compose_list ----------


def test_compose_ls_parses_array():
    body = '[{"Name":"demo","Status":"running(2)"}]'
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok(body)):
        result = compose_list()
    assert result == [{"Name": "demo", "Status": "running(2)"}]


def test_compose_ls_all_flag():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("[]")) as run:
        compose_list(all=True)
    args = run.call_args.args[0]
    assert "--all" in args


def test_compose_ls_raises_on_failure():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_fail("daemon unreachable")):
        with pytest.raises(RemoteFailureError, match="daemon unreachable"):
            compose_list()


# ---------- compose_stop / compose_start ----------


def test_compose_stop_with_timeout_and_services():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_stop(project_dir="/srv/app", stop_timeout_seconds=15, services=["web"])
    args = run.call_args.args[0]
    assert "stop" in args
    assert args[args.index("--timeout") + 1] == "15"
    assert args[-1] == "web"
    assert run.call_args.kwargs["cwd"] == "/srv/app"


def test_compose_stop_rejects_flag_like_service():
    with pytest.raises(ToolInputError, match="parses as a flag"):
        compose_stop(services=["--all"])


def test_compose_start_passes_services_last():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_start(project_name="demo", services=["web", "db"])
    args = run.call_args.args[0]
    assert "start" in args
    assert args[args.index("--project-name") + 1] == "demo"
    assert args[-2:] == ["web", "db"]


def test_compose_start_returns_raw_dict_on_failure():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_fail("no such project")):
        result = compose_start()
    assert result["returncode"] == 1
    assert "no such project" in result["stderr"]


# ---------- compose_images ----------


def test_compose_images_parses_json_list():
    body = '[{"Service":"web","Repository":"nginx","Tag":"1.27"}]'
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok(body)) as run:
        result = compose_images(project_dir="/srv/app", services=["web"])
    assert result == [{"Service": "web", "Repository": "nginx", "Tag": "1.27"}]
    argv = run.call_args.args[0]
    assert argv[:1] == ["compose"]
    assert "images" in argv and "--format" in argv and "json" in argv
    assert argv[-1] == "web"


def test_compose_images_single_object_wrapped():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok('{"Service":"web"}')):
        assert compose_images() == [{"Service": "web"}]


def test_compose_images_raises_on_failure():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_fail("no such project")):
        with pytest.raises(RemoteFailureError, match="compose images"):
            compose_images()


# ---------- compose_port ----------


def test_compose_port_parses_host_and_port():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("0.0.0.0:49153\n")) as run:
        result = compose_port("web", 80, protocol="tcp")
    assert result["published"] == "0.0.0.0:49153"
    assert result["host"] == "0.0.0.0"  # noqa: S104 — asserting parsed CLI output, not binding a socket
    assert result["port"] == 49153
    argv = run.call_args.args[0]
    assert "port" in argv
    assert "--protocol" in argv and "tcp" in argv
    assert argv[-2:] == ["web", "80"]


def test_compose_port_passes_index_and_udp():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("0.0.0.0:5353")) as run:
        compose_port("dns", 53, protocol="udp", index=2)
    argv = run.call_args.args[0]
    assert "udp" in argv
    assert "--index" in argv and "2" in argv


def test_compose_port_unpublished_is_none():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("")):
        result = compose_port("web", 80)
    assert result["published"] is None
    assert result["host"] is None and result["port"] is None
    assert result["bindings"] == []


def test_compose_port_multiline_parses_first_binding_and_lists_all():
    # A port can be published on several addresses (IPv4 + IPv6); each is its own line.
    out = "0.0.0.0:8080\n[::]:8080\n"
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok(out)):
        result = compose_port("web", 80)
    # First binding drives the scalar fields; no newline/second-line leakage into host.
    assert result["published"] == "0.0.0.0:8080"
    assert result["host"] == "0.0.0.0"  # noqa: S104 — asserting parsed CLI output, not binding a socket
    assert result["port"] == 8080
    # All bindings are preserved, and the IPv6 line splits on the last colon (port stays intact).
    assert result["bindings"] == ["0.0.0.0:8080", "[::]:8080"]


def test_compose_port_raises_on_failure():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_fail("no such service")):
        with pytest.raises(RemoteFailureError, match="compose port"):
            compose_port("web", 80)


# ---------- the compose wait (system_wait(kind="compose")) ----------


def _compose_container(name, service, status, health=None, exit_code=0, oneoff=False, depends_on=None):
    """A container as the Engine API lists it, with the labels compose stamps."""
    container = MagicMock()
    container.name = name
    container.labels = {
        "com.docker.compose.project": "app",
        "com.docker.compose.service": service,
        "com.docker.compose.oneoff": "True" if oneoff else "False",
    }
    if depends_on is not None:
        container.labels["com.docker.compose.depends_on"] = depends_on
    state = {"Status": status, "ExitCode": exit_code}
    if health is not None:
        state["Health"] = {"Status": health}
    container.attrs = {"State": state}
    return container


def _compose_wait(readings, until, **kwargs):
    """Run the compose wait against successive container listings, without sleeping."""
    with (
        patch("docker_mcp.backend.compose._get_client") as get_client,
        patch("docker_mcp.backend.compose.time.sleep") as sleep,
    ):
        get_client.return_value.containers.list.side_effect = readings
        kwargs.setdefault("timeout_seconds", 5)
        kwargs.setdefault("poll_interval", 0.01)
        timeout, interval = kwargs.pop("timeout_seconds"), kwargs.pop("poll_interval")
        result = _wait_compose("app", until, timeout, interval, **kwargs)
    return result, get_client.return_value.containers.list, sleep


def test_compose_wait_reads_the_project_by_label_including_stopped_containers():
    _, listing, _ = _compose_wait([[_compose_container("app-web-1", "web", "running")]], "running")
    # `ignore_removed`: a container gone between the list and docker-py's inspect must not fail the wait.
    listing.assert_called_with(all=True, ignore_removed=True, filters={"label": "com.docker.compose.project=app"})


def test_compose_wait_running_is_met_once_every_container_runs():
    readings = [
        [_compose_container("app-web-1", "web", "created"), _compose_container("app-db-1", "db", "running")],
        [_compose_container("app-web-1", "web", "running"), _compose_container("app-db-1", "db", "running")],
    ]
    result, _, sleep = _compose_wait(readings, "running")
    assert (result["met"], result["timed_out"]) == (True, False)
    assert [c["name"] for c in result["containers"]] == ["app-db-1", "app-web-1"]
    assert sleep.call_count == 1


def test_compose_wait_leaves_out_one_off_containers_and_unasked_services():
    reading = [
        _compose_container("app-web-1", "web", "running"),
        _compose_container("app-web-run-1", "web", "exited", oneoff=True),
        _compose_container("app-db-1", "db", "exited"),
    ]
    result, _, _ = _compose_wait([reading], "running", services=["web"])
    assert result["met"] is True
    assert [c["name"] for c in result["containers"]] == ["app-web-1"]


def test_compose_wait_healthy_counts_a_container_without_a_healthcheck_once_it_runs():
    readings = [
        [
            _compose_container("app-web-1", "web", "running", health="starting"),
            _compose_container("app-db-1", "db", "running"),
        ],
        [
            _compose_container("app-web-1", "web", "running", health="healthy"),
            _compose_container("app-db-1", "db", "running"),
        ],
    ]
    result, _, _ = _compose_wait(readings, "healthy")
    assert result["met"] is True
    assert {c["name"]: c["health"] for c in result["containers"]} == {"app-db-1": None, "app-web-1": "healthy"}


def test_compose_wait_healthy_waits_for_a_container_without_a_healthcheck_to_start():
    # No HEALTHCHECK means "running is enough", not "ready already": a created container is still settling.
    readings = [
        [_compose_container("app-web-1", "web", "created")],
        [_compose_container("app-web-1", "web", "running")],
    ]
    result, _, sleep = _compose_wait(readings, "healthy")
    assert result["met"] is True
    assert sleep.call_count == 1


def test_compose_wait_healthy_gives_up_at_once_on_an_unhealthy_container():
    reading = [_compose_container("app-web-1", "web", "running", health="unhealthy")]
    result, _, sleep = _compose_wait([reading], "healthy")
    assert (result["met"], result["timed_out"]) == (False, False)
    sleep.assert_not_called()


def test_compose_wait_running_gives_up_at_once_when_a_container_has_stopped():
    reading = [
        _compose_container("app-web-1", "web", "running"),
        _compose_container("app-job-1", "job", "exited", exit_code=1),
    ]
    result, _, sleep = _compose_wait([reading], "running")
    assert (result["met"], result["timed_out"]) == (False, False)
    sleep.assert_not_called()


_WEB_AFTER_MIGRATE = "db:service_healthy:false,migrate:service_completed_successfully:false"


@pytest.mark.parametrize("until", ["running", "healthy"])
def test_compose_wait_accepts_a_completed_dependency_that_exited_zero(until):
    # What `docker compose up --wait` accepts: a job another service waits on to complete may have exited 0.
    reading = [
        _compose_container("app-migrate-1", "migrate", "exited", exit_code=0),
        _compose_container("app-db-1", "db", "running", health="healthy"),
        _compose_container("app-web-1", "web", "running", depends_on=_WEB_AFTER_MIGRATE),
    ]
    result, _, _ = _compose_wait([reading], until)
    assert (result["met"], result["timed_out"]) == (True, False)


def test_compose_wait_fails_at_once_on_a_completed_dependency_that_exited_non_zero():
    reading = [
        _compose_container("app-migrate-1", "migrate", "exited", exit_code=1),
        _compose_container("app-web-1", "web", "running", depends_on=_WEB_AFTER_MIGRATE),
    ]
    result, _, sleep = _compose_wait([reading], "running")
    assert (result["met"], result["timed_out"]) == (False, False)
    sleep.assert_not_called()


def test_compose_wait_fails_at_once_on_a_stopped_service_nothing_waits_on_to_complete():
    # `db` is a dependency, but `service_healthy` means it must stay up: exiting 0 is still a failure.
    reading = [
        _compose_container("app-db-1", "db", "exited", exit_code=0),
        _compose_container("app-web-1", "web", "running", depends_on=_WEB_AFTER_MIGRATE),
    ]
    result, _, _ = _compose_wait([reading], "running")
    assert (result["met"], result["timed_out"]) == (False, False)


def test_compose_wait_reads_dependencies_from_containers_the_services_filter_leaves_out():
    reading = [
        _compose_container("app-migrate-1", "migrate", "exited", exit_code=0),
        _compose_container("app-web-1", "web", "running", depends_on=_WEB_AFTER_MIGRATE),
    ]
    result, _, _ = _compose_wait([reading], "running", services=["migrate"])
    assert result["met"] is True
    assert [c["service"] for c in result["containers"]] == ["migrate"]


def test_compose_wait_exited_reports_each_exit_code():
    readings = [
        [_compose_container("app-job-1", "job", "running")],
        [_compose_container("app-job-1", "job", "exited", exit_code=3)],
    ]
    result, _, _ = _compose_wait(readings, "exited")
    assert result["met"] is True
    assert result["containers"] == [
        {"name": "app-job-1", "service": "job", "status": "exited", "health": None, "exit_code": 3}
    ]


def test_compose_wait_reports_no_exit_code_for_a_container_still_running():
    result, _, _ = _compose_wait([[_compose_container("app-web-1", "web", "running", exit_code=0)]], "running")
    assert result["containers"][0]["exit_code"] is None


def test_compose_wait_with_no_containers_is_not_met_and_does_not_poll():
    result, _, sleep = _compose_wait([[]], "running")
    assert (result["met"], result["timed_out"], result["containers"]) == (False, False, [])
    sleep.assert_not_called()


def test_compose_wait_times_out_with_the_last_reading():
    reading = [_compose_container("app-job-1", "job", "running")]
    result, _, _ = _compose_wait([reading], "exited", timeout_seconds=0.0)
    assert (result["met"], result["timed_out"]) == (False, True)
    assert result["containers"][0]["status"] == "running"


@pytest.mark.parametrize(
    ("timeout", "interval", "message"),
    [(-1, 1.0, "timeout_seconds must be >= 0"), (5, 0, "poll_interval must be > 0")],
)
def test_compose_wait_rejects_a_bad_bound_before_reading(timeout, interval, message):
    with patch("docker_mcp.backend.compose._get_client") as get_client, pytest.raises(ToolInputError, match=message):
        _wait_compose("app", "running", timeout, interval)
    get_client.assert_not_called()


# ---------- compose_top ----------


def test_compose_top_returns_raw_output():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok("UID PID ...")) as run:
        result = compose_top(services=["web"])
    assert result["stdout"] == "UID PID ..."
    argv = run.call_args.args[0]
    assert "top" in argv
    assert argv[-1] == "web"


# ---------- compose_cp ----------


def test_compose_cp_builds_args_both_positionals():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_cp("web:/app/log.txt", "/tmp/log.txt", index=2, all_containers=True)
    argv = run.call_args.args[0]
    assert "cp" in argv
    assert "--index" in argv and "2" in argv
    assert "--all" in argv
    assert argv[-2:] == ["web:/app/log.txt", "/tmp/log.txt"]


def test_compose_cp_rejects_stdout_dash_dest():
    # `-` (stdout) starts with '-', so safe_positional blocks it; binary streaming isn't supported here.
    with pytest.raises(ToolInputError, match="flag"):
        compose_cp("web:/app/log.txt", "-")


# ---------- compose_kill / pause / unpause ----------


def test_compose_kill_default_signal_omits_flag():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_kill(services=["web"])
    argv = run.call_args.args[0]
    assert "kill" in argv
    assert "--signal" not in argv  # SIGKILL is the default; no flag needed
    assert argv[-1] == "web"


def test_compose_kill_custom_signal():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_kill(signal="SIGTERM", remove_orphans=True)
    argv = run.call_args.args[0]
    assert "--signal" in argv and "SIGTERM" in argv
    assert "--remove-orphans" in argv


def test_compose_pause_and_unpause():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_pause(services=["web"])
    assert "pause" in run.call_args.args[0]
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_unpause(services=["web"])
    assert "unpause" in run.call_args.args[0]


# ---------- remote-exec fallback ----------


def test_compose_stages_the_project_directory_when_there_is_no_local_plugin():
    """
    Every compose subcommand reads its file from a working directory, so the remote path has to copy
    that directory over first — and the `-f` values go with it so an absolute one can be reconciled.
    """
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True) as should,
        patch("docker_mcp.backend.compose.remote_stage_and_exec", return_value=_ok("")) as staged,
        patch("docker_mcp.backend.compose.run_docker") as run,
        patch("docker_mcp.backend.compose.require_plugin") as require,
    ):
        compose_up(project_dir="/srv/app", files=["docker-compose.yml"], host="prod")
    run.assert_not_called()
    require.assert_not_called()  # a *local* capability question, irrelevant once we go remote
    should.assert_called_with("prod", plugin="compose")
    assert staged.call_args.args == ("prod", ["compose", "-f", "docker-compose.yml", "up", "-d"])
    assert staged.call_args.kwargs["cwd"] == "/srv/app"
    assert staged.call_args.kwargs["path_values"] == ["docker-compose.yml"]


def test_compose_passes_project_dir_none_through_so_the_backend_resolves_it():
    # The backend turns None into the server's own cwd; the tool must not pre-empt that with a guess.
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_stage_and_exec", return_value=_ok("")) as staged,
    ):
        compose_ps(host="prod")
    assert staged.call_args.kwargs["cwd"] is None


def test_compose_uses_the_local_cli_when_it_can():
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=False),
        patch("docker_mcp.backend.compose.remote_stage_and_exec") as staged,
        patch("docker_mcp.backend.compose.run_docker", return_value=_ok("")) as run,
        patch("docker_mcp.backend.compose.require_plugin") as require,
    ):
        compose_down(project_dir="/srv/app", host="prod")
    staged.assert_not_called()
    require.assert_called_once_with("compose")
    assert run.call_args.kwargs["cwd"] == "/srv/app"


def test_compose_list_runs_remotely_without_staging_anything():
    # The one compose tool that asks the daemon rather than reading a directory.
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_stage_and_exec") as staged,
        patch("docker_mcp.backend.compose.remote_exec_cli", return_value=_ok("[]")) as remote,
    ):
        assert compose_list(host="prod") == []
    staged.assert_not_called()
    assert remote.call_args.args == ("prod", ["compose", "ls", "--format", "json"])


def test_compose_cp_still_works_on_the_local_path():
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=False),
        patch("docker_mcp.backend.compose.run_docker", return_value=_ok("")) as run,
    ):
        compose_cp("web:/etc/app.conf", "/tmp/app.conf")
    assert run.call_args.args[0][-2:] == ["web:/etc/app.conf", "/tmp/app.conf"]


def test_compose_cp_prefers_the_local_cli_even_when_ssh_is_configured():
    """A usable local CLI always wins — the remote session is never even opened."""
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=False),
        patch("docker_mcp.backend.compose.remote_cli_session") as session_cm,
        patch("docker_mcp.backend.compose.run_docker", return_value=_ok("")),
    ):
        compose_cp("web:/etc/app.conf", "/tmp/app.conf", host="prod")
    session_cm.assert_not_called()


# ---------- compose_cp: remote-exec fallback ----------


def test_split_cp_arg_recognizes_a_service_path_reference():
    assert _split_cp_arg("web:/app/log.txt") == ("web", "/app/log.txt")


def test_split_cp_arg_treats_a_posix_absolute_path_as_local():
    assert _split_cp_arg("/tmp/log.txt") == ("", "/tmp/log.txt")


def test_split_cp_arg_treats_a_dot_relative_path_as_local():
    # "./file:name.txt" looks like it has a "file" service, but the leading "." marks it explicitly local.
    assert _split_cp_arg("./file:name.txt") == ("", "./file:name.txt")


def test_split_cp_arg_treats_a_windows_absolute_path_as_local(monkeypatch):
    # os.path.isabs reflects the platform docker-mcp-server itself runs on; simulate the Windows
    # answer here rather than relying on the CI runner's own platform.
    monkeypatch.setattr("docker_mcp.backend.compose.os.path.isabs", lambda p: p.startswith("C:\\"))
    assert _split_cp_arg("C:\\Users\\me\\log.txt") == ("", "C:\\Users\\me\\log.txt")


def test_split_cp_arg_treats_a_bare_relative_path_with_no_colon_as_local():
    assert _split_cp_arg("log.txt") == ("", "log.txt")


def test_compose_cp_remote_stages_the_project_dir_then_the_local_source(tmp_path):
    """host->container: the local source is staged (as a file or a tree) alongside the project dir."""
    source_file = tmp_path / "log.txt"
    source_file.write_text("hi", encoding="utf-8")
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch("docker_mcp.backend.compose.run_in_session", return_value=_ok("")) as run_in_session,
    ):
        result = compose_cp(str(source_file), "web:/app/log.txt", project_dir=str(tmp_path), host="prod")
    assert result == {"returncode": 0, "stdout": "", "stderr": "", "truncated": False}
    session.stage_tree.assert_any_call(tmp_path)  # the project_dir
    session.stage_file.assert_called_once_with(source_file)
    full_args = run_in_session.call_args.args[1]
    assert full_args == ["compose", "cp", "/tmp/remote/file1", "web:/app/log.txt"]
    assert run_in_session.call_args.kwargs["cwd"] == "/tmp/remote/tree1"
    session.reserve_path.assert_not_called()
    session.fetch_path.assert_not_called()


def test_compose_cp_remote_stages_a_local_source_directory_as_a_tree(tmp_path):
    source_dir = tmp_path / "assets"
    source_dir.mkdir()
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch("docker_mcp.backend.compose.run_in_session", return_value=_ok("")),
    ):
        compose_cp(str(source_dir), "web:/app/assets", project_dir=str(tmp_path), host="prod")
    session.stage_tree.assert_any_call(source_dir)
    session.stage_file.assert_not_called()


def test_compose_cp_remote_fetches_a_container_result_on_success(tmp_path):
    """container->host: a fresh scratch path is reserved and fetched back only once the copy succeeds."""
    session = _fake_session()
    local_dest = tmp_path / "log.txt"
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch("docker_mcp.backend.compose.run_in_session", return_value=_ok("")) as run_in_session,
    ):
        compose_cp("web:/app/log.txt", str(local_dest), project_dir=str(tmp_path), host="prod")
    session.reserve_path.assert_called_once()
    full_args = run_in_session.call_args.args[1]
    assert full_args == ["compose", "cp", "web:/app/log.txt", "/tmp/remote/fetch1"]
    session.fetch_path.assert_called_once_with("/tmp/remote/fetch1", local_dest)


def test_compose_cp_remote_does_not_fetch_when_the_copy_fails(tmp_path):
    """A failed remote `docker compose cp` is reported in the result, exactly like the local path — the
    fallback never raises for an ordinary copy failure, and there is nothing worth fetching."""
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch("docker_mcp.backend.compose.run_in_session", return_value=_fail("no container found")),
    ):
        result = compose_cp("web:/app/log.txt", str(tmp_path / "log.txt"), project_dir=str(tmp_path), host="prod")
    assert result["returncode"] != 0
    assert "no container found" in result["stderr"]
    session.fetch_path.assert_not_called()


def test_compose_cp_remote_passes_through_ambiguous_direction_untouched(tmp_path):
    """Neither side looks like SERVICE:PATH (or both do): stage nothing beyond project_dir, and let the
    real remote CLI give the same validation error `docker compose cp` would locally."""
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch(
            "docker_mcp.backend.compose.run_in_session", return_value=_fail("unknown copy direction")
        ) as run_in_session,
    ):
        result = compose_cp("/tmp/a.txt", "/tmp/b.txt", project_dir=str(tmp_path), host="prod")
    assert result["returncode"] != 0
    full_args = run_in_session.call_args.args[1]
    assert full_args == ["compose", "cp", "/tmp/a.txt", "/tmp/b.txt"]
    session.stage_file.assert_not_called()
    session.reserve_path.assert_not_called()


def test_compose_cp_remote_refuses_an_existing_local_destination_before_opening_a_session(tmp_path):
    existing = tmp_path / "already-here.txt"
    existing.write_text("here", encoding="utf-8")
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session") as session_cm,
    ):
        with pytest.raises(ToolInputError, match="already exists"):
            compose_cp("web:/app/log.txt", str(existing), host="prod")
    session_cm.assert_not_called()


def test_compose_cp_remote_passes_index_all_containers_and_project_name_through(tmp_path):
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch("docker_mcp.backend.compose.run_in_session", return_value=_ok("")) as run_in_session,
    ):
        compose_cp(
            "web:/app/log.txt",
            str(tmp_path / "log.txt"),
            index=3,
            all_containers=True,
            project_name="myproj",
            files=["docker-compose.yml"],
            project_dir=str(tmp_path),
            host="prod",
        )
    full_args = run_in_session.call_args.args[1]
    assert full_args[:1] == ["compose"]
    assert "-f" in full_args and "docker-compose.yml" in full_args
    assert "--project-name" in full_args and "myproj" in full_args
    assert "cp" in full_args
    assert "--index" in full_args and "3" in full_args
    assert "--all" in full_args


def test_compose_cp_remote_passes_timeout_seconds_through(tmp_path):
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
        patch("docker_mcp.backend.compose.run_in_session", return_value=_ok("")) as run_in_session,
    ):
        compose_cp(
            "web:/app/log.txt", str(tmp_path / "log.txt"), project_dir=str(tmp_path), timeout_seconds=42.0, host="prod"
        )
    assert run_in_session.call_args.kwargs["timeout"] == 42.0


def test_compose_cp_remote_raises_when_project_dir_is_unusable(tmp_path):
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session") as session_cm,
    ):
        with pytest.raises(ToolInputError, match="not a usable project directory"):
            compose_cp(
                "web:/app/log.txt", str(tmp_path / "out.txt"), project_dir=str(tmp_path / "missing"), host="prod"
            )
    session_cm.assert_not_called()


def test_compose_cp_remote_raises_when_the_local_source_is_missing(tmp_path):
    session = _fake_session()
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
    ):
        with pytest.raises(ToolInputError, match="does not exist"):
            compose_cp(str(tmp_path / "missing.txt"), "web:/app/log.txt", project_dir=str(tmp_path), host="prod")


def test_compose_cp_remote_propagates_a_staging_failure(tmp_path):
    """A staging/fetch infrastructure failure (as opposed to an ordinary copy failure) raises, matching
    how every other remote-exec'd compose tool's staging failures already raise."""
    session = _fake_session()
    session.stage_tree.side_effect = ValueError("past the staging limit")
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_cli_session", _session_cm(session)),
    ):
        with pytest.raises(ValueError, match="past the staging limit"):
            compose_cp("web:/app/log.txt", str(tmp_path / "out.txt"), project_dir=str(tmp_path), host="prod")


def test_compose_run_command_tokens_are_not_mistaken_for_compose_files():
    """
    `compose_run` / `compose_exec` append an arbitrary container command, so a `-f` inside *that* is not
    a compose file: `command=["python", "-f", "/etc/hosts"]` must not make the remote path upload
    /etc/hosts and rewrite the argument. Only the global prefix `_global_args` emits counts.
    """
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_stage_and_exec", return_value=_ok("")) as staged,
    ):
        compose_run(
            service="app",
            command=["python", "-f", "/etc/hosts"],
            project_dir="/srv/app",
            files=["docker-compose.yml"],
            host="prod",
        )
    assert staged.call_args.kwargs["path_values"] == ["docker-compose.yml"]


def test_compose_exec_command_tokens_are_not_mistaken_for_compose_files():
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_stage_and_exec", return_value=_ok("")) as staged,
    ):
        compose_exec(service="app", command=["tar", "-f", "/etc/hosts", "-x"], host="prod")
    assert staged.call_args.kwargs["path_values"] == []


def test_compose_cp_docstring_now_carries_the_staging_clause_like_every_other_project_dir_tool():
    """
    `compose_cp` used to be the one project_dir-taking tool that refused rather than staged, and its
    docstring deliberately omitted this clause; now that it stages like everything else, it should
    carry the same clause instead of being a silent exception to the sweep that put it everywhere.
    """
    assert compose_cp.__doc__ is not None
    assert "copied to the target host" in compose_cp.__doc__
    assert "copied to the target host" in (compose_up.__doc__ or "")


# ---------- vars: values for the compose CLI's own environment ----------

_VARS_TOOLS = [
    pytest.param(lambda **kw: compose_up(**kw), id="compose_up"),
    pytest.param(lambda **kw: compose_build(**kw), id="compose_build"),
    pytest.param(lambda **kw: compose_run(service="web", **kw), id="compose_run"),
]


@pytest.mark.parametrize("call", _VARS_TOOLS)
def test_vars_reach_the_cli_environment_and_never_its_command_line(call):
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        call(vars={"DB_PASS": "s3 cret", "TAG": "v1"})
    assert run.call_args.kwargs["extra_env"] == {"DB_PASS": "s3 cret", "TAG": "v1"}
    assert not any("s3 cret" in token for token in run.call_args.args[0])


@pytest.mark.parametrize("call", _VARS_TOOLS)
def test_a_reserved_name_in_vars_is_refused_before_anything_runs(call):
    with (
        patch("docker_mcp.backend.compose.run_docker") as run,
        pytest.raises(ToolInputError, match="'DOCKER_HOST' is reserved"),
    ):
        call(vars={"DOCKER_HOST": "tcp://elsewhere:2375"})
    run.assert_not_called()


def test_compose_run_carries_vars_and_env_together_and_refuses_one_name_with_two_values():
    with patch("docker_mcp.backend.compose.run_docker", return_value=_ok()) as run:
        compose_run(service="web", env={"MODE": "x"}, vars={"TAG": "v1"})
    assert run.call_args.kwargs["extra_env"] == {"TAG": "v1", "MODE": "x"}
    with (
        patch("docker_mcp.backend.compose.run_docker") as run,
        pytest.raises(ToolInputError, match="also set in `vars`"),
    ):
        compose_run(service="web", env={"TAG": "other"}, vars={"TAG": "v1"})
    run.assert_not_called()


def test_compose_values_reach_the_remote_backend_as_extra_env():
    with (
        patch("docker_mcp.backend.compose.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.compose.remote_stage_and_exec", return_value=_ok()) as staged,
    ):
        compose_run(service="web", env={"MODE": "x"}, vars={"TAG": "v1"})
    assert staged.call_args.kwargs["extra_env"] == {"TAG": "v1", "MODE": "x"}
    assert not any("=" in token for token in staged.call_args.args[1] if token.startswith(("MODE", "TAG")))
