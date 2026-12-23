"""The back end reaches Docker and depends on nothing above it: not MCP, not the server, not the tools."""

import subprocess
import sys

from tests.conftest import _REPO_ROOT

# Run in a child: this process has MCP loaded already.  The package's own `__init__` starts the server, so a bare
# package stands in for it, and anything the back end may not depend on fails to import.
_IMPORT_ALONE = """
import importlib, importlib.abc, pkgutil, sys, types

BLOCKED = ("mcp", "mcp_types", "docker_mcp.server", "docker_mcp.tools", "docker_mcp.objects")

class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if any(name == blocked or name.startswith(blocked + ".") for blocked in BLOCKED):
            raise ImportError(f"the back end may not import {name}")

package = types.ModuleType("docker_mcp")
package.__path__ = [sys.argv[1]]
sys.modules["docker_mcp"] = package
sys.meta_path.insert(0, Block())

import docker_mcp.backend as backend
for module in pkgutil.iter_modules(backend.__path__):
    importlib.import_module(f"docker_mcp.backend.{module.name}")
    print(module.name)
"""


def test_the_back_end_imports_without_mcp_the_server_or_the_tools():
    child = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
        [sys.executable, "-c", _IMPORT_ALONE, str(_REPO_ROOT / "docker_mcp")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert child.returncode == 0, child.stderr
    imported = set(child.stdout.split())
    assert {"system", "containers", "_cli", "_ssh_proxy"} <= imported, "the walk did not reach the back end"


def test_no_back_end_function_imports_what_is_above_it_when_called():
    """An import inside a function runs only when called, so the check above cannot see it."""
    import ast

    above = ("mcp", "mcp_types", "docker_mcp.server", "docker_mcp.tools", "docker_mcp.objects")
    offenders = []
    for path in sorted((_REPO_ROOT / "docker_mcp" / "backend").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                names = [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]
            if any(name == a or name.startswith(a + ".") for name in names for a in above):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"the back end imports the layer above it at {offenders}"
