# integration tests for network tools that need a real daemon.
# run with: uv run pytest -m integration

import uuid

import pytest

from docker_mcp.backend.networks import network_create, network_list, network_remove
from tests.integration.conftest import fail_unless_environmental_error


@pytest.fixture
def managed_network():
    """Create a network through the server (so it gets the provenance stamp); remove it afterwards."""
    name = f"dmcp-it-{uuid.uuid4().hex[:8]}"
    try:
        attrs = network_create(name, driver="bridge")
    except Exception as exc:  # noqa: BLE001 — narrowed below: only a named environmental cause skips
        fail_unless_environmental_error(exc, what="creating the test network")
    yield name, attrs
    network_remove(name)


def test_create_network_stamps_provenance_and_managed_only_filters(managed_network):
    name, attrs = managed_network
    # The created network carries the managed label by default.
    assert attrs["Labels"]["docker-mcp-server.managed"] == "true"
    assert attrs["Labels"]["docker-mcp-server.tool"] == "network_create"
    # managed_only should find it, and only managed networks should come back.
    matched = network_list(managed_only=True)
    names = {n["Name"] for n in matched}
    assert name in names
    assert all(n["Labels"].get("docker-mcp-server.managed") == "true" for n in matched)
