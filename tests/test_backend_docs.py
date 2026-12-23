"""The documentation pages the back end can fetch."""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from docker_mcp.backend.docs import (
    _MAX_DOCS_RESPONSE_BYTES,
    DOCKER_DOCS_BASE_URL,
    EXTERNAL_SECTIONS,
    SDK_SECTIONS,
    fetch_section,
    section_url,
)
from docker_mcp.exceptions import ToolInputError, ToolRefusalError


def test_every_section_has_an_https_page_and_no_name_is_in_both_lists():
    assert not set(SDK_SECTIONS) & set(EXTERNAL_SECTIONS)
    for section in [*SDK_SECTIONS, *EXTERNAL_SECTIONS]:
        assert section_url(section).startswith("https://"), section


def _docs_response(body: bytes) -> MagicMock:
    """Build a mock `httpx.stream(...)` context manager yielding `body` as a single chunk."""
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.iter_bytes.return_value = [body] if body else []
    ctx = MagicMock()
    ctx.__enter__.return_value = response
    ctx.__exit__.return_value = None
    return ctx


def test_fetch_section_fetches_sdk_section_at_base_url():
    with patch(
        "docker_mcp.backend.docs.httpx.stream", return_value=_docs_response(b"<html>containers</html>")
    ) as mock_stream:
        result = fetch_section("containers")
    assert result == "<html>containers</html>"
    args, kwargs = mock_stream.call_args
    assert args == ("GET", f"{DOCKER_DOCS_BASE_URL}/containers.html")
    # A bounded timeout is mandatory — a stalled fetch must not hang the call.
    assert kwargs["timeout"] == 30.0


def test_fetch_section_fetches_external_section_at_absolute_url():
    with patch(
        "docker_mcp.backend.docs.httpx.stream", return_value=_docs_response(b"<html>compose</html>")
    ) as mock_stream:
        result = fetch_section("compose")
    assert result == "<html>compose</html>"
    assert mock_stream.call_args.args == ("GET", EXTERNAL_SECTIONS["compose"])


def test_fetch_section_raises_for_status():
    response = MagicMock()
    response.iter_bytes.return_value = []
    response.raise_for_status.side_effect = httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock())
    ctx = MagicMock()
    ctx.__enter__.return_value = response
    ctx.__exit__.return_value = None
    with patch("docker_mcp.backend.docs.httpx.stream", return_value=ctx):
        with pytest.raises(httpx.HTTPStatusError):
            fetch_section("containers")


def test_fetch_section_rejects_a_response_over_the_byte_cap():
    ctx = _docs_response(b"x" * (_MAX_DOCS_RESPONSE_BYTES + 1))
    with patch("docker_mcp.backend.docs.httpx.stream", return_value=ctx):
        with pytest.raises(ToolRefusalError, match="exceeded the .*-byte limit"):
            fetch_section("containers")


def test_fetch_section_rejects_unknown_section():
    with pytest.raises(ToolInputError, match="Unknown documentation section"):
        fetch_section("not-a-section")


def test_the_sections_of_a_disabled_domain_are_left_out():
    import docker_mcp.backend.docs as backend_docs
    from docker_mcp.server import _DOMAIN_BLURBS

    everything = backend_docs.enabled_sections(frozenset())
    assert everything == [*backend_docs.SDK_SECTIONS, *backend_docs.EXTERNAL_SECTIONS]
    assert set(everything) - set(backend_docs.enabled_sections({"scout", "volumes"})) == {
        "scout",
        "scout-cli",
        "volumes",
    }
    # A section or domain spelt wrongly in the map would quietly stay on offer.
    assert set(backend_docs.SECTION_DOMAINS) <= set(everything)
    assert set(backend_docs.SECTION_DOMAINS.values()) <= set(_DOMAIN_BLURBS)
    # Every section outside the map is a decision: a page about a domain belongs in it.
    assert set(everything) - set(backend_docs.SECTION_DOMAINS) == {
        "index",
        "client",
        "dockerfile",
        "build-best-practices",
        "engine-security",
        "engine-api",
    }
