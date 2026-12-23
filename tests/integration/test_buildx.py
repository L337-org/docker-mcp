# integration tests for buildx — require a real Docker daemon AND the `docker buildx` plugin.
# run with: uv run pytest -m integration

from pathlib import Path

import pytest

from docker_mcp._json_text import compact_json
from docker_mcp.backend._cli import has_plugin
from docker_mcp.backend._results import PAGE_BUDGET_CHARS
from docker_mcp.backend.buildx import (
    buildx_build,
    buildx_du,
    buildx_history_inspect,
    buildx_history_list,
    buildx_imagetools_inspect,
    buildx_list,
)
from docker_mcp.exceptions import RemoteFailureError
from tests.integration.conftest import fail_unless_environmental

# A minimal Dockerfile that produces a tiny image without pulling anything large.
# `scratch` is the empty base image and ships with the buildx plugin's defaults.
_DOCKERFILE = """\
FROM scratch
COPY hello.txt /hello.txt
"""


@pytest.fixture(scope="module", autouse=True)
def _require_buildx_plugin():
    if not has_plugin("buildx"):
        pytest.skip("docker buildx plugin not installed on this host; skipping buildx integration tests")
    yield


@pytest.fixture
def build_context(tmp_path: Path) -> Path:
    (tmp_path / "Dockerfile").write_text(_DOCKERFILE, encoding="utf-8")
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    return tmp_path


def test_buildx_ls_lists_at_least_one_builder():
    builders = buildx_list()
    assert isinstance(builders, list)
    assert builders, "expected at least one buildx builder to be configured"
    assert all("Name" in b for b in builders)


def test_buildx_du_summarises_and_lists_records_on_request():
    # An empty cache is allowed, but the CLI always prints Reclaimable and Total, so both must be read.
    summary = buildx_du()
    assert {"Total", "Reclaimable", "Records"} <= summary.keys()
    assert "Items" not in summary
    detailed = buildx_du(verbose=True)
    pages = [detailed]
    while pages[-1]["next_cursor"]:
        pages.append(buildx_du(verbose=True, cursor=pages[-1]["next_cursor"]))
    assert sum(len(page["items"]) for page in pages) == detailed["total"]
    assert all(len(compact_json(page)) <= PAGE_BUDGET_CHARS for page in pages)


def test_buildx_build_scratch_context_succeeds(build_context: Path):
    result = buildx_build(
        context=str(build_context),
        tags=["docker-mcp-it-buildx-scratch:test"],
        load=True,
        timeout_seconds=300.0,
    )
    assert result["returncode"] == 0, result["stderr"]


def test_buildx_imagetools_inspect_alpine_returns_manifest():
    # `alpine:3` is a multi-arch manifest list on Docker Hub. The call hits the registry
    # over HTTPS via buildx; no local image is required.
    import subprocess

    try:
        result = buildx_imagetools_inspect("alpine:3", raw=True)
    except subprocess.TimeoutExpired:
        # A slow registry makes the inspect subprocess time out (run_docker raises rather than
        # returning non-zero); skip cleanly instead of failing on a network hiccup.
        pytest.skip("buildx imagetools inspect timed out (slow registry/network); skipping")
    fail_unless_environmental(
        returncode=result["returncode"],
        stderr=result["stderr"],
        stdout=result["stdout"],
        what="buildx imagetools inspect",
    )
    assert result["stdout"].strip().startswith("{")


def test_buildx_history_ls_and_inspect_after_build(build_context: Path):
    # Produce a build record, then list/inspect it. `history` needs buildx >= v0.13.
    build = buildx_build(
        context=str(build_context), tags=["docker-mcp-it-history:test"], load=True, timeout_seconds=300.0
    )
    assert build["returncode"] == 0, build["stderr"]
    try:
        records = buildx_history_list()
    except RemoteFailureError as exc:
        if "unknown" in str(exc).lower() or "history" in str(exc).lower():
            pytest.skip(f"buildx history not supported on this buildx version: {exc}")
        raise
    assert isinstance(records, list)
    assert records, "expected at least one build record after a build"
    assert all("ref" in r for r in records)
    # Inspect the most recent record by its ref.
    detail = buildx_history_inspect(ref=records[0]["ref"])
    assert isinstance(detail, dict)
