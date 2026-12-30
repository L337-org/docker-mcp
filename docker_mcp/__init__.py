"""MCP server for managing Docker resources and searching Docker documentation."""

from docker_mcp import _hosts
from docker_mcp.backend import _storage
from docker_mcp.redaction import settings as _redaction_settings
from docker_mcp.server import READONLY, configuration_warnings, finalize_instructions, mcp

# Parse DOCKER_MCP_SERVER_HOSTS and pin the host registry before any tool registers, which reads it. A
# malformed value fail-fasts here (one stderr line + non-zero exit).
_hosts.load()
# The redaction settings read the host registry (a host's `redact` option), so they load after it,
# and fail fast the same way on a malformed DOCKER_MCP_SERVER_REDACT_NAMES.
_redaction_settings.load()
# Where the files the tools save go and for how long, which the tools' descriptions say.
_storage.load()

# Side-effect import: registers the tools, and must follow _hosts.load().
from docker_mcp import tools  # noqa: F401, E402

# Build the server `instructions` router now that every tool has registered, so it reflects exactly the
# domains the active env switches (DOCKER_MCP_SERVER_DISABLE / _READONLY / _NO_DESTRUCTIVE) left registered.
finalize_instructions()


def main() -> None:
    """Run the MCP server."""
    import sys

    # Exit-fast version report, so the published package can be smoke-tested (the weekly canary
    # workflow runs `uvx docker-mcp-server --version` on each platform) without starting a server
    # that never returns. Handled before startup_preflight: no daemon, no network. Printing to
    # stdout is safe here - the stdio-channel constraint only applies once the server is serving.
    if "--version" in sys.argv[1:]:
        from importlib.metadata import version

        print(version("docker-mcp-server"))
        return

    from docker_mcp.backend import files
    from docker_mcp.backend.system import startup_preflight

    if _redaction_settings.any_redacted():
        from docker_mcp.redaction.logs import redact_the_log
        from docker_mcp.redaction.wire import disable_core_dumps

        redact_the_log()
        # A crash must not write the stored credentials to disk in a core file.
        disable_core_dumps()
    # A read-only server saves nothing, so it has nothing to lose and nothing of its own to delete.
    about_files = [] if READONLY else files.startup_warnings()
    startup_preflight([*configuration_warnings(), *_redaction_settings.unredacted_notice(), *about_files])
    if not READONLY:
        files.keep_sweeping()
    mcp.run(transport="stdio")
