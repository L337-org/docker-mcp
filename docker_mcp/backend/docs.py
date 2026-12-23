"""Docker's reference documentation: the docker-py SDK's, and pages for what is reached without it."""

from collections.abc import Collection

import httpx

from docker_mcp.backend._utils import package_version
from docker_mcp.exceptions import ToolInputError, ToolRefusalError

DOCKER_DOCS_BASE_URL = "https://docker-py.readthedocs.io/en/stable"

# Bounded wait for a docs fetch - a stalled readthedocs connection must not hang the call.
_DOCS_TIMEOUT = 30.0
_USER_AGENT = f"docker-mcp-server/{package_version()}"

# Cap on the (decoded) bytes we'll buffer from a single docs fetch. These are fixed, known-good
# doc URLs (not agent-pointed like registry.py's targets), but a compromised/redesigned upstream
# page could still serve something huge, so it is bounded as registry.py bounds registry responses.
_MAX_DOCS_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB


def _read_capped_docs_response(url: str) -> bytes:
    """Stream a docs page bounded by `_MAX_DOCS_RESPONSE_BYTES`, raising if it's exceeded.

    Args:
        url: the documentation page to fetch

    Returns:
        bytes: the page body, undecoded

    Raises:
        ToolRefusalError: the page exceeds the response cap.
    """
    with httpx.stream(
        "GET", url, timeout=_DOCS_TIMEOUT, follow_redirects=True, headers={"User-Agent": _USER_AGENT}
    ) as resp:
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > _MAX_DOCS_RESPONSE_BYTES:
                raise ToolRefusalError(
                    f"Docs response from {url} exceeded the {_MAX_DOCS_RESPONSE_BYTES}-byte limit; "
                    f"refusing to buffer a response this large."
                )
            chunks.append(chunk)
        return b"".join(chunks)


# Sections served from the docker-py SDK documentation. Each maps to
# DOCKER_DOCS_BASE_URL/<section>.html for backwards compatibility.
SDK_SECTIONS: tuple[str, ...] = (
    "index",
    "client",
    "containers",
    "images",
    "networks",
    "volumes",
    "configs",
    "secrets",
    "nodes",
    "services",
    "swarm",
    "plugins",
)

# Sections served from external documentation sources (not docker-py). These cover the
# functionality that this MCP server exposes via the docker CLI or by talking to a
# registry directly, which the SDK does not document.
EXTERNAL_SECTIONS: dict[str, str] = {
    "compose": "https://docs.docker.com/compose/intro/compose-application-model/",
    "compose-cli": "https://docs.docker.com/reference/cli/docker/compose/",
    "compose-file": "https://docs.docker.com/reference/compose-file/",
    "context": "https://docs.docker.com/engine/manage-resources/contexts/",
    "context-cli": "https://docs.docker.com/reference/cli/docker/context/",
    "stack": "https://docs.docker.com/engine/swarm/stack-deploy/",
    "stack-cli": "https://docs.docker.com/reference/cli/docker/stack/",
    "registry-api": "https://distribution.github.io/distribution/spec/api/",
    "oci-distribution-spec": "https://github.com/opencontainers/distribution-spec/blob/main/spec.md",
    "hub-api": "https://docs.docker.com/reference/api/hub/latest/",
    "buildx": "https://docs.docker.com/build/builders/",
    "buildx-cli": "https://docs.docker.com/reference/cli/docker/buildx/",
    "buildx-bake": "https://docs.docker.com/build/bake/reference/",
    "scout": "https://docs.docker.com/scout/",
    "scout-cli": "https://docs.docker.com/reference/cli/docker/scout/",
    "dockerfile": "https://docs.docker.com/reference/dockerfile/",
    "build-best-practices": "https://docs.docker.com/build/building/best-practices/",
    "engine-security": "https://docs.docker.com/engine/security/",
    "engine-api": "https://docs.docker.com/reference/api/engine/",
}

# The domain each section documents, for `enabled_sections`.  A section with no entry documents no one domain.
SECTION_DOMAINS: dict[str, str] = {
    "containers": "containers",
    "images": "images",
    "networks": "networks",
    "volumes": "volumes",
    "configs": "configs",
    "secrets": "secrets",
    "nodes": "nodes",
    "services": "services",
    "swarm": "swarm",
    "plugins": "plugins",
    "compose": "compose",
    "compose-cli": "compose",
    "compose-file": "compose",
    "context": "context",
    "context-cli": "context",
    "stack": "stack",
    "stack-cli": "stack",
    "registry-api": "registry",
    "oci-distribution-spec": "registry",
    "hub-api": "registry",
    "buildx": "buildx",
    "buildx-cli": "buildx",
    "buildx-bake": "buildx",
    "scout": "scout",
    "scout-cli": "scout",
}


def enabled_sections(disabled: Collection[str]) -> list[str]:
    """The sections to offer when some domains are disabled.

    A tool that offers these pages offers only these, so a disabled domain's are absent rather than refused.

    Args:
        disabled: the disabled domains

    Returns:
        list: the section names, without those that document a disabled domain
    """
    return [s for s in (*SDK_SECTIONS, *EXTERNAL_SECTIONS) if SECTION_DOMAINS.get(s) not in disabled]


def section_url(section: str) -> str:
    """The page a documentation section is served from.

    Args:
        section: a name from `SDK_SECTIONS` or `EXTERNAL_SECTIONS`

    Returns:
        str: the page's URL

    Raises:
        ToolInputError: the section is not one of them
    """
    if section in SDK_SECTIONS:
        return f"{DOCKER_DOCS_BASE_URL}/{section}.html"
    if section in EXTERNAL_SECTIONS:
        return EXTERNAL_SECTIONS[section]
    raise ToolInputError(
        f"Unknown documentation section {section!r}. Sections: {', '.join([*SDK_SECTIONS, *EXTERNAL_SECTIONS])}."
    )


def fetch_section(section: str) -> str:  # noqa: DOC502
    """Fetch the documentation page for a section.

    Args:
        section: a name from `SDK_SECTIONS` or `EXTERNAL_SECTIONS`

    Returns:
        str: the page's HTML, or its Markdown where the source serves that

    Raises:
        ToolInputError: the section is not one of them
        ToolRefusalError: the page exceeds the response cap
        httpx.HTTPError: the page could not be fetched
    """
    return _read_capped_docs_response(section_url(section)).decode("utf-8", errors="replace")
