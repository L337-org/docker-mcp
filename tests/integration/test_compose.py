# integration tests for compose — require a real Docker daemon AND the `docker compose` plugin.
# run with: uv run pytest -m integration

import uuid
from pathlib import Path

import pytest

from docker_mcp.backend._cli import has_plugin
from docker_mcp.backend.compose import (
    compose_config,
    compose_down,
    compose_images,
    compose_list,
    compose_pause,
    compose_ps,
    compose_run,
    compose_top,
    compose_unpause,
    compose_up,
)
from docker_mcp.backend.containers import container_logs, container_remove
from docker_mcp.backend.system import system_wait
from tests.integration.conftest import fail_unless_environmental

# A tiny compose project: one alpine container that sleeps. Avoids pulling a large image
# while still exercising the up/ps/down cycle.  `init: true` because `sleep` as PID 1 ignores SIGTERM,
# so without an init every `down` waits out the stop grace period before the container is killed.
_COMPOSE_YAML = """\
services:
  sleeper:
    image: alpine:3
    init: true
    command: ["sleep", "300"]
"""


@pytest.fixture(scope="module", autouse=True)
def _require_compose_plugin():
    if not has_plugin("compose"):
        pytest.skip("docker compose plugin not installed on this host; skipping compose integration tests")
    yield


@pytest.fixture
def compose_project(tmp_path: Path):
    """Create a temp compose project with a unique name and tear it down after the test."""
    project = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    compose_file = tmp_path / "docker-compose.yaml"
    compose_file.write_text(_COMPOSE_YAML, encoding="utf-8")
    yield {"dir": str(tmp_path), "name": project, "file": str(compose_file)}
    # Best-effort teardown; ignore failures so a missing project doesn't mask the real assertion.
    compose_down(project_dir=str(tmp_path), project_name=project, volumes=True, remove_orphans=True)


def test_compose_config_renders_yaml(compose_project):
    result = compose_config(project_dir=compose_project["dir"], project_name=compose_project["name"])
    assert result["raw"]["returncode"] == 0
    assert "sleeper" in (result["config"] or "")


def test_compose_config_json_parses(compose_project):
    result = compose_config(
        project_dir=compose_project["dir"],
        project_name=compose_project["name"],
        format="json",
    )
    assert result["raw"]["returncode"] == 0
    assert isinstance(result["config"], dict)
    assert "sleeper" in result["config"].get("services", {})


def _pull_or_skip(compose_project):
    """Pull project images upfront. Skip the test if the registry can't be reached in a reasonable time."""
    import subprocess

    from docker_mcp.backend.compose import compose_pull

    try:
        result = compose_pull(
            project_dir=compose_project["dir"],
            project_name=compose_project["name"],
            timeout_seconds=180.0,
        )
    except subprocess.TimeoutExpired:
        # A slow registry makes the pull subprocess time out (run_docker raises rather than returning
        # non-zero), so catch it here and skip cleanly instead of failing the lifecycle test.
        pytest.skip("compose pull timed out (slow network/registry); skipping")
    fail_unless_environmental(
        returncode=result["returncode"],
        stderr=result["stderr"],
        stdout=result["stdout"],
        what="compose pull",
    )


def test_compose_lifecycle_up_ps_down(compose_project):
    _pull_or_skip(compose_project)

    up_result = compose_up(
        project_dir=compose_project["dir"],
        project_name=compose_project["name"],
        timeout_seconds=120.0,
    )
    assert up_result["returncode"] == 0, up_result["stderr"]

    ps_result = compose_ps(project_dir=compose_project["dir"], project_name=compose_project["name"])
    assert ps_result["raw"]["returncode"] == 0
    service_names = {svc.get("Service") for svc in ps_result["services"]}
    assert "sleeper" in service_names

    down_result = compose_down(
        project_dir=compose_project["dir"],
        project_name=compose_project["name"],
        volumes=True,
        remove_orphans=True,
    )
    assert down_result["returncode"] == 0, down_result["stderr"]


def test_compose_ls_after_up_includes_project(compose_project):
    _pull_or_skip(compose_project)
    compose_up(
        project_dir=compose_project["dir"],
        project_name=compose_project["name"],
        timeout_seconds=120.0,
    )
    projects = compose_list()
    names = {p.get("Name") for p in projects}
    assert compose_project["name"] in names


def test_compose_images_top_pause_unpause(compose_project):
    _pull_or_skip(compose_project)
    up = compose_up(
        project_dir=compose_project["dir"],
        project_name=compose_project["name"],
        timeout_seconds=120.0,
    )
    assert up["returncode"] == 0, up["stderr"]

    # images: the sleeper service runs an alpine image.
    images = compose_images(project_dir=compose_project["dir"], project_name=compose_project["name"])
    assert any("alpine" in (img.get("Repository") or "") for img in images)

    # top: the sleeper's process table is returned as raw stdout.
    top = compose_top(project_dir=compose_project["dir"], project_name=compose_project["name"])
    assert top["returncode"] == 0, top["stderr"]

    # pause then unpause round-trips cleanly.
    paused = compose_pause(project_dir=compose_project["dir"], project_name=compose_project["name"])
    assert paused["returncode"] == 0, paused["stderr"]
    unpaused = compose_unpause(project_dir=compose_project["dir"], project_name=compose_project["name"])
    assert unpaused["returncode"] == 0, unpaused["stderr"]


def test_system_wait_compose_running(compose_project):
    _pull_or_skip(compose_project)
    up = compose_up(project_dir=compose_project["dir"], project_name=compose_project["name"], timeout_seconds=120.0)
    assert up["returncode"] == 0, up["stderr"]
    result = system_wait(
        kind="compose", target=compose_project["name"], until="running", timeout_seconds=60, poll_interval=1.0
    )
    assert (result["met"], result["timed_out"]) == (True, False)
    assert [c["service"] for c in result["detail"]["containers"]] == ["sleeper"]


def test_system_wait_compose_exited_reports_the_exit_code(compose_project):
    # A one-shot service instead of the sleeper: it exits with a known code, which the wait must report.
    Path(compose_project["file"]).write_text(
        'services:\n  job:\n    image: alpine:3\n    command: ["sh", "-c", "exit 3"]\n', encoding="utf-8"
    )
    _pull_or_skip(compose_project)
    up = compose_up(project_dir=compose_project["dir"], project_name=compose_project["name"], timeout_seconds=120.0)
    assert up["returncode"] == 0, up["stderr"]
    result = system_wait(
        kind="compose", target=compose_project["name"], until="exited", timeout_seconds=60, poll_interval=1.0
    )
    assert (result["met"], result["timed_out"]) == (True, False)
    assert [(c["service"], c["exit_code"]) for c in result["detail"]["containers"]] == [("job", 3)]


def test_system_wait_compose_running_accepts_a_completed_dependency(compose_project):
    # Holds the `com.docker.compose.depends_on` label format the wait parses to what compose really stamps:
    # `docker compose up --wait` accepts a job another service waits on to complete once it exits 0.
    Path(compose_project["file"]).write_text(
        "services:\n"
        '  migrate:\n    image: alpine:3\n    command: ["sh", "-c", "exit 0"]\n'
        '  web:\n    image: alpine:3\n    init: true\n    command: ["sleep", "300"]\n'
        "    depends_on:\n      migrate:\n        condition: service_completed_successfully\n",
        encoding="utf-8",
    )
    _pull_or_skip(compose_project)
    up = compose_up(project_dir=compose_project["dir"], project_name=compose_project["name"], timeout_seconds=120.0)
    assert up["returncode"] == 0, up["stderr"]
    result = system_wait(
        kind="compose", target=compose_project["name"], until="running", timeout_seconds=60, poll_interval=1.0
    )
    assert (result["met"], result["timed_out"]) == (True, False)
    assert {(c["service"], c["status"], c["exit_code"]) for c in result["detail"]["containers"]} == {
        ("migrate", "exited", 0),
        ("web", "running", None),
    }


def test_a_one_shot_compose_run_gives_its_exit_code_and_output_afterwards(compose_project):
    # compose_run never blocks: its stdout is the new container's id, which system_wait and
    # container_logs take; the container is kept so its logs survive the exit.
    _pull_or_skip(compose_project)
    run = compose_run(
        service="sleeper",
        command=["sh", "-c", "echo compose-one-shot; exit 4"],
        project_dir=compose_project["dir"],
        project_name=compose_project["name"],
    )
    assert run["returncode"] == 0, run["stderr"]
    container = run["stdout"].strip()
    try:
        done = system_wait(kind="container", target=container, until="not-running", timeout_seconds=60)
        assert (done["met"], done["detail"]["status_code"]) == (True, 4)
        assert [line["text"] for line in container_logs(container)["lines"]] == ["compose-one-shot"]
    finally:
        container_remove(container, force=True)
