# integration tests for the registry/Hub tools — require network access to docker.io.
# These do NOT need a Docker daemon, so the daemon-required autouse fixture from
# tests/integration/conftest.py is overridden below.
# run with: uv run pytest -m integration

import httpx
import pytest

from docker_mcp.backend.registry import (
    hub_rate_limit,
    hub_repo_info,
    hub_tags,
    registry_image_config,
    registry_manifest,
    registry_tags,
)
from docker_mcp.backend.system import system_wait
from docker_mcp.exceptions import RemoteFailureError


@pytest.fixture(autouse=True, scope="module")
def skip_if_no_daemon():
    """Override the conftest fixture — these tests don't need a daemon."""
    yield


@pytest.fixture(autouse=True, scope="module")
def _skip_if_no_hub_network():
    """Skip the whole module if docker.io is unreachable so we don't fail on offline CI."""
    try:
        httpx.get("https://hub.docker.com/v2/", timeout=5.0)
    except httpx.HTTPError as exc:
        pytest.skip(f"Docker Hub unreachable; skipping registry integration tests: {exc}")
    yield


def _call_or_skip(fn, *args, **kwargs):
    """
    Run a registry/Hub call, skipping (not failing) on a sustained upstream 5xx or a 429 rate-limit.

    The tool already retries a transient blip internally (see _get_with_retry_policy); only a
    sustained outage reaches here. These tests validate our parsing, not Docker Hub's uptime, so
    a 502/503/504 from docker.io is an upstream problem, not a regression in this code.

    A 429 is the same kind of out-of-our-control condition: Docker Hub caps anonymous pulls at
    ~100 requests / 6h *per IP*, and CI runners share an egress IP with countless other jobs, so
    the budget is routinely exhausted by unrelated traffic. The tool surfaces it as a RuntimeError
    carrying the stable `(HTTP 429)` marker (see registry.py:_raise_rate_limited).
    """
    try:
        return fn(*args, **kwargs)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (502, 503, 504):
            pytest.skip(f"Docker Hub returned a sustained {exc.response.status_code}; skipping: {exc}")
        raise
    except RemoteFailureError as exc:
        if "(HTTP 429)" in str(exc):
            pytest.skip(f"Docker Hub rate-limited the shared CI IP (HTTP 429); skipping: {exc}")
        raise


def test_registry_list_tags_alpine_public():
    result = _call_or_skip(registry_tags, "alpine", limit=20)
    assert result["registry"] == "registry-1.docker.io"
    assert result["name"] == "library/alpine"
    assert result["tags"], "expected at least one tag for library/alpine"
    assert len(result["tags"]) <= 20


def test_system_wait_registry_tag_already_present_real():
    # A true "wait for a not-yet-published tag" test isn't practical here (nothing can publish
    # mid-test) — this covers the immediate-match fast path against a known-stable public tag.
    result = _call_or_skip(
        system_wait, kind="registry_tag", target="alpine:latest", until="present", timeout_seconds=15
    )
    assert result["met"] is True
    assert result["timed_out"] is False


def test_registry_inspect_manifest_alpine_latest():
    result = _call_or_skip(registry_manifest, "alpine", reference="latest")
    assert result["digest"].startswith("sha256:")
    assert result["media_type"]
    assert isinstance(result["manifest"], dict)


def test_hub_list_tags_alpine_returns_metadata():
    result = _call_or_skip(hub_tags, "alpine", limit=10)
    assert result["name"] == "library/alpine"
    assert result["tags"]
    entry = result["tags"][0]
    # Hub returns these metadata keys; they may be None for some tags but the keys exist.
    assert "name" in entry
    assert "last_updated" in entry


def test_hub_repo_info_alpine_has_pull_count():
    info = _call_or_skip(hub_repo_info, "alpine")
    assert info.get("name") == "alpine"
    assert info.get("user") == "library"
    assert isinstance(info.get("pull_count"), int)


def test_registry_get_config_alpine_amd64():
    result = _call_or_skip(registry_image_config, "alpine", reference="latest", platform="linux/amd64")
    assert result["config_digest"].startswith("sha256:")
    # alpine publishes a multi-platform index, so a platform should have been selected.
    assert result["platform"] == "linux/amd64"
    config = result["config"]
    assert config.get("architecture") == "amd64"
    assert config.get("os") == "linux"
    # The config blob carries the runtime config (Cmd/Entrypoint live under "config").
    assert "config" in config


def test_hub_rate_limit_anonymous_returns_budget():
    result = _call_or_skip(hub_rate_limit)
    assert result["authenticated"] is False
    # Anonymous Hub pulls are metered, so we expect a numeric budget (unless Docker changes policy,
    # in which case "unlimited" would be True — accept either rather than asserting a brittle number).
    assert result["unlimited"] or isinstance(result["remaining"], int)
