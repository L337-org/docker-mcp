"""Top-level pytest configuration.

`docker_mcp.server` reads `DOCKER_MCP_SERVER_READONLY` / `DOCKER_MCP_SERVER_NO_DESTRUCTIVE` /
`DOCKER_MCP_SERVER_DISABLE` once at import time to decide which tools to register. If a developer runs
the suite with any of them set in their shell, the first import of `docker_mcp` during collection
would register a reduced tool set and break the default-mode assertions in `tests/test_server.py`.
Clear them here — this top-level conftest is imported before any test module (and thus before
`docker_mcp`), keeping the unit suite hermetic.

The subprocess-based tests in test_server.py set these vars explicitly for the *child* process via a
freshly built environment, so clearing them in this (parent) process does not affect those cases.
"""

import contextlib
import importlib
import os
import pkgutil
import shutil
import subprocess
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

for _tunable in (
    "DOCKER_MCP_SERVER_READONLY",
    "DOCKER_MCP_SERVER_NO_DESTRUCTIVE",
    "DOCKER_MCP_SERVER_DISABLE",
    # Registry credential fallbacks are read at call time (not import time), but clear them too so a
    # developer's shell credentials can't leak basic-auth headers into the registry tests' mock flows.
    "DOCKER_MCP_SERVER_REGISTRY_USERNAME",
    "DOCKER_MCP_SERVER_REGISTRY_PASSWORD",
    # The container guards key off these; clear shell values so they can't perturb default-mode tests.
    "DOCKER_MCP_SERVER_IN_CONTAINER",
    "DOCKER_MCP_SERVER_ALLOW_SELF_TERMINATE",
    # Provenance stamping is on by default and the label tests assert it; a shell opt-out would
    # break them.
    "DOCKER_MCP_SERVER_NO_LABELS",
    # Read at import by `redaction.settings.load()`: a malformed value would abort collection with SystemExit.
    "DOCKER_MCP_SERVER_REDACT_NAMES",
    # Read at import too, and the tools' descriptions say how long a file is kept.
    "DOCKER_MCP_SERVER_FILES_DIR",
    "DOCKER_MCP_SERVER_FILES_LIMIT_GB",
    "DOCKER_MCP_SERVER_FILES_KEEP_HOURS",
):
    os.environ.pop(_tunable, None)

# Set rather than cleared, so no test depends on whether redaction is on by default: one that needs it on says so.
os.environ["DOCKER_MCP_SERVER_REDACT"] = "0"

# Net-new (canonical only, no alias). `docker_mcp/__init__.py` calls `_hosts.load()` on first import,
# which parses this var and fail-fasts (SystemExit) on a malformed value — so a developer's shell value
# could otherwise abort collection or skew the default single-host assumption the unit suite makes.
os.environ.pop("DOCKER_MCP_SERVER_HOSTS", None)

# After the clearing above, which it depends on: importing it imports `docker_mcp`.
import tests.stand_in  # noqa: E402, F401 - registers the back end's operations as tools


@pytest.fixture(autouse=True)
def _force_host_install(monkeypatch):
    """
    Default every test to the host (non-container) code path.

    The filesystem guard reads `_utils.in_container()`; pinning it False keeps the suite hermetic
    even when run inside a devcontainer (where `/.dockerenv` exists), so existing `stream_to_file`
    tests don't trip the mount check. Tests that exercise the in-container behaviour re-patch it.
    """
    monkeypatch.setattr("docker_mcp.backend._utils.in_container", lambda: False)


@pytest.fixture(autouse=True)
def _pin_registry_to_local_daemon(monkeypatch):
    """
    Pin the host registry to one deterministic local daemon.

    With DOCKER_MCP_SERVER_HOSTS cleared above, the registry's single host is resolved from the
    developer's own DOCKER_HOST or active docker context, which may perfectly well be `ssh://`. That
    is not inert: the CLI-backed tools ask `should_remote_exec` whether the remote-exec fallback
    applies, and an ssh:// default would send unit tests down that path — probing plugins, and
    connecting, for real. Tests needing a specific registry set `_registry` themselves, which (running
    after this fixture) wins.
    """
    from docker_mcp import _hosts

    monkeypatch.setattr(_hosts, "_registry", {"default": _hosts.Host("default", "unix:///var/run/docker.sock")})


@pytest.fixture(autouse=True)
def _no_jobs_of_another_test():
    """Begin each test with no operation running or kept, as a server just started has none."""
    from docker_mcp._jobs import JOBS

    JOBS._jobs.clear()


@pytest.fixture(scope="session")
def _files_dir(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("stored-files")


@pytest.fixture(autouse=True)
def stored_files_dir(monkeypatch, _files_dir) -> Path:
    """Give every test a storage of its own for the files the server saves, in place of the developer's.

    Only a path: nothing is made there until something is saved.
    """
    from docker_mcp.backend import _storage

    base = _files_dir / uuid.uuid4().hex
    monkeypatch.setattr(_storage, "_settings", _storage.Settings(base, 5 * 1024**3, 24.0))
    return base


@pytest.fixture
def on_the_wire():
    """Call a registered tool through `call_tool`, the path a client uses.

    Calling the function directly - what nearly every test here does, and rightly for a unit check -
    cannot see what a *client* is told, because the SDK decides that from the exception's type and
    only `ToolError`/`ResourceError` keep their message. So a message assertion on a direct call
    proves nothing about the wire. Use this for the refusals whose wording a caller acts on.

    Whatever `call_tool` raises comes straight back out, so assert on the type as well as the text:
    a plain `ToolError` is a deliberate failure logged at INFO with its message kept, while an
    `UnexpectedToolError` is a crash logged at ERROR with the message withheld.
    """

    def call(name: str, arguments: dict):
        import anyio

        from docker_mcp.server import mcp

        return anyio.run(mcp.call_tool, name, {"action": "call", **arguments})

    return call


@pytest.fixture
def ask():
    """Call a tool as a client does, over the protocol in memory: the argument check included, which `call_tool` skips.

    Returns the client's own `CallToolResult`, after checking that the text and the structured content agree.
    """

    def call(tool: str, **arguments):
        import json

        import anyio
        from mcp import Client
        from mcp.types import TextContent

        from docker_mcp.server import mcp

        async def run():
            async with Client(mcp) as client:
                return await client.call_tool(tool, arguments)

        result = anyio.run(run)
        [block] = result.content
        assert isinstance(block, TextContent)
        if not result.is_error:
            assert json.loads(block.text) == result.structured_content
        return result

    return call


@pytest.fixture
def configure_hosts(monkeypatch):
    """Give the running server these hosts, as `DOCKER_MCP_SERVER_HOSTS` would have at startup."""
    from docker_mcp import _hosts

    def configure(value: str) -> None:
        monkeypatch.setattr(_hosts, "_registry", _hosts.parse_registry(value))

    return configure


@contextlib.contextmanager
def docker_clients(**behaviour: Any) -> Generator[None]:
    """Replace the Docker client in every back-end module, so no call in a test can reach a real daemon.

    Args:
        **behaviour: `return_value` or `side_effect` for what stands in for `_get_client(host)`

    Yields:
        None: while it is replaced
    """
    from docker_mcp import backend

    with contextlib.ExitStack() as stack:
        for info in pkgutil.iter_modules(backend.__path__, "docker_mcp.backend."):
            if hasattr(importlib.import_module(info.name), "_get_client"):
                stack.enter_context(patch(f"{info.name}._get_client", **behaviour))
        yield


_REPO_ROOT = Path(__file__).resolve().parent.parent


def repository_files(pathspec: str) -> list[str]:
    """The files matching `pathspec` that git would commit: tracked ones, and untracked ones not ignored.

    Checks over the repository read this rather than walking the disk.  An untracked file is
    included so a problem is caught before it is committed; a git-ignored file is left out, because
    it never reaches a commit or a release, which builds from CI's clean checkout.  That is what
    keeps a developer's tools from failing the suite: an IDE that gives `claude-plugin/`'s launch
    project its own virtualenv also writes a `uv.lock` there, and both are ignored.  A tracked file
    deleted from disk is left out too, as `git add -A` would leave it out.

    Args:
        pathspec: a git pathspec, such as a directory or a glob like `*.py`

    Returns:
        list[str]: POSIX paths relative to the repository root, sorted; fails the test if git cannot
        list them or lists none
    """
    git = shutil.which("git")
    assert git, "git is needed to list the repository's files"
    argv = [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", pathspec]
    listed = subprocess.run(  # noqa: S603 - fixed argv, resolved binary, no shell
        argv, cwd=_REPO_ROOT, capture_output=True, timeout=30, check=False
    )
    stderr = listed.stderr.decode("utf-8", errors="replace").strip()
    assert listed.returncode == 0, f"git ls-files {pathspec!r} failed with exit {listed.returncode}: {stderr!r}"
    names = {name for name in listed.stdout.decode("utf-8", errors="replace").split("\0") if name}
    # lexists, not exists: a committed symlink must still be listed, even a dangling one.
    paths = sorted(name for name in names if os.path.lexists(_REPO_ROOT / name))
    assert paths, f"git lists no files matching {pathspec!r} in {str(_REPO_ROOT)!r}"
    return paths


def copy_plugin(target: Path) -> Path:
    """Copy the plugin folder's files, as `repository_files` lists them, into `target`.

    Symlinks are copied as symlinks, so a committed one still reaches the checks that refuse it.

    Args:
        target: the directory to create, standing in for `claude-plugin/`

    Returns:
        Path: `target`
    """
    for path in repository_files("claude-plugin"):
        destination = target / Path(path).relative_to("claude-plugin")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_REPO_ROOT / path, destination, follow_symlinks=False)
    return target
