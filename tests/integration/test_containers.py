# integration tests for waiting on containers, which need a real daemon (and to actually run a container).
# run with: uv run pytest -m integration

import uuid

import pytest

from docker_mcp.backend.containers import container_remove
from docker_mcp.backend.waits import wait_until
from tests.integration.conftest import start_container


@pytest.fixture
def healthy_container():
    """Run a tiny container whose healthcheck passes immediately; remove it afterwards."""
    name = f"dmcp-it-{uuid.uuid4().hex[:8]}"
    # Healthcheck intervals are nanoseconds in the Engine API; "exit 0" is always healthy.
    healthcheck = {
        "test": ["CMD-SHELL", "exit 0"],
        "interval": 1_000_000_000,
        "timeout": 1_000_000_000,
        "retries": 1,
    }
    start_container(name, ["sleep", "120"], healthcheck=healthcheck)
    yield name
    container_remove(name, force=True)


def test_waiting_for_container_healthy_real(healthy_container):
    result = wait_until("container", healthy_container, "healthy", 30)
    assert result.met is True
    assert result.found["health"] == "healthy"
    assert result.timed_out is False


@pytest.fixture
def log_emitting_container():
    """Run a container that sleeps briefly then logs a marker line; remove it afterwards."""
    name = f"dmcp-it-{uuid.uuid4().hex[:8]}"
    start_container(name, ["sh", "-c", "sleep 2; echo READY_MARKER; sleep 120"])
    yield name
    container_remove(name, force=True)


def test_waiting_for_container_log_match_real(log_emitting_container):
    result = wait_until("container", log_emitting_container, "logged", 15, match="READY_MARKER")
    assert result.met is True
    assert result.found["matched_line"] == "READY_MARKER"


def test_waiting_for_not_running_reports_a_timeout_instead_of_raising():
    # The Engine sends the wait's headers at once, so the bound expires mid-body, which requests raises as a
    # ConnectionError; that must still come back as timed_out.
    name = f"docker-mcp-it-wait-timeout-{uuid.uuid4().hex[:8]}"
    start_container(name, ["sleep", "300"])
    try:
        result = wait_until("container", name, "exited", 2)
        assert (result.met, result.timed_out) == (False, True)
    finally:
        container_remove(name, force=True)
