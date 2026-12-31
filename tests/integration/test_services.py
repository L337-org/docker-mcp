# integration tests for swarm service tools that need a real daemon in swarm mode.
# run with: uv run pytest -m integration (requires `docker swarm init` first)

import uuid

import pytest

from docker_mcp.backend.services import (
    _read_service_task_summary,
    service_create,
    service_remove,
    service_scale,
)
from docker_mcp.backend.waits import wait_until


def _wait_running(service):
    return wait_until("service", service, "converged", 30)


pytestmark = pytest.mark.usefixtures("skip_if_no_swarm")


@pytest.fixture
def running_service():
    """Create a tiny replicated service; remove it afterwards."""
    name = f"dmcp-it-{uuid.uuid4().hex[:8]}"
    try:
        # init: `sleep` as PID 1 ignores SIGTERM, so without one each removal waits out the grace period.
        service_create(
            "alpine:3",
            command=["sleep", "120"],
            extra_kwargs={"name": name, "init": True, "mode": {"Replicated": {"Replicas": 2}}},
        )
        yield name
    finally:
        try:
            service_remove(name)
        except Exception:  # noqa: S110, BLE001 — best-effort teardown, don't mask the real test failure
            pass


def test_waiting_for_service_running_converges_real(running_service):
    result = _wait_running(running_service)
    assert result.met is True
    assert result.found["running_tasks"] == 2
    assert result.found["desired_tasks"] == 2
    assert result.timed_out is False


def test_waiting_for_service_running_converges_after_scale_real(running_service):
    _wait_running(running_service)
    service_scale(running_service, 3)
    result = _wait_running(running_service)
    assert result.met is True
    assert result.found["running_tasks"] == 3


def test_service_task_summary_reflects_running_service(running_service):
    _wait_running(running_service)
    summary = _read_service_task_summary(running_service)
    assert summary["running_tasks"] == 2
