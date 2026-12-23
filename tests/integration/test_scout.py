# integration tests for scout — require a real Docker daemon AND the `docker scout` plugin.
# Scout is NOT pre-installed on plain Engine hosts (only Docker Desktop), so the whole
# module skips cleanly when the plugin isn't available.
# run with: uv run pytest -m integration

import pytest

from docker_mcp._json_text import compact_json
from docker_mcp.backend._cli import has_plugin
from docker_mcp.backend._results import PAGE_BUDGET_CHARS
from docker_mcp.backend.scout import scout_compare, scout_cves, scout_quickview, scout_sbom
from docker_mcp.exceptions import RemoteFailureError
from tests.integration.conftest import fail_unless_environmental, fail_unless_environmental_error


@pytest.fixture(scope="module", autouse=True)
def _require_scout_plugin():
    if not has_plugin("scout"):
        pytest.skip("docker scout plugin not installed on this host; skipping scout integration tests")
    yield


def test_scout_quickview_alpine_runs_with_default_arguments():
    # Skips only for a named environmental cause (Scout's CDN unreachable, or no credentials).
    # Any other non-zero exit fails: this test exists to catch exactly the kind of drift that had
    # `quickview` passing a --format flag Scout does not define, which the old "skip on any
    # non-zero exit" form reported as "offline or auth required" on a working machine.
    result = scout_quickview("alpine:3")
    fail_unless_environmental(
        returncode=result["raw"]["returncode"],
        stderr=result["raw"]["stderr"],
        stdout=result["result"],  # quickview is text-only, so `result` is its stdout
        what="scout quickview",
    )
    assert result["result"] is not None
    assert "format" not in result  # quickview defines no --format flag, so the tool must not send one


def _every_page(call, **arguments) -> list[dict]:
    """Every page of a verbose call, failing on a page past the budget or one that repeats an offset."""
    pages = [call(verbose=True, **arguments)]
    while pages[-1]["next_cursor"]:
        pages.append(call(verbose=True, cursor=pages[-1]["next_cursor"], **arguments))
    assert all(len(compact_json(page)) <= PAGE_BUDGET_CHARS for page in pages)
    assert [page["offset"] for page in pages] == sorted({page["offset"] for page in pages})
    return pages


def test_scout_sbom_summarises_and_pages_a_real_report():
    # `sbom` works without `docker login`, so this runs wherever the plugin does; it exercises the
    # `--format json -o FILE` call the tool depends on against the real plugin.
    try:
        summary = scout_sbom("alpine:3")
        pages = _every_page(scout_sbom, image="alpine:3")
    except RemoteFailureError as exc:
        fail_unless_environmental_error(exc, what="scout sbom")
    assert summary["packages"] > 0 and summary["by_type"]
    items = [item for page in pages for item in page["items"]]
    assert len(items) == summary["packages"] == pages[0]["total"]
    assert all(item["name"] and item["purl"] for item in items)
    owner = scout_sbom("alpine:3", verbose=True, path="/bin/busybox")
    # A substring match: `busybox-binsh` records a path under /bin/busybox as well.
    assert "busybox" in [item["name"] for item in owner["items"]]
    assert len(owner["items"]) < len(items)


def test_scout_cves_summarises_and_pages_a_real_report():
    try:
        summary = scout_cves("alpine:3")
        pages = _every_page(scout_cves, image="alpine:3")
    except RemoteFailureError as exc:
        fail_unless_environmental_error(exc, what="scout cves")
    assert set(summary["by_severity"]) >= {"critical", "high", "medium", "low", "unspecified"}
    assert sum(len(page["items"]) for page in pages) == summary["vulnerabilities"]


def test_scout_compare_summarises_a_real_comparison():
    try:
        result = scout_compare("alpine:3", to="alpine:3.19", verbose=True)
    except RemoteFailureError as exc:
        fail_unless_environmental_error(exc, what="scout compare")
    assert result["image"]["name"] and result["baseline"]["name"]
    assert "vulnerability_change" in result and "package_changes" in result
    assert "vulnerability_details_unavailable" not in result
