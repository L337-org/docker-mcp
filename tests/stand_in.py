"""Registers every back-end operation as a tool, so the registration machinery is tested on real functions.

The host guard, the switches, redaction, schema slimming and failure translation all act on whatever `@tool()`
is given.  Testing them on the back end's own operations covers every signature in it, and does not tie those
tests to the tools the server offers.  Importing this module registers them: `tests/conftest.py` does so for the
suite, and a test that starts a child process imports it there.  A test of what the server itself offers must
start a child that does not.
"""

import ast
import importlib
import pkgutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import docker_mcp.backend as backend
import docker_mcp.tools
from docker_mcp._json_text import compact_json
from docker_mcp.redaction.wire import Scope
from docker_mcp.server import TOOL_CATEGORIES, finalize_instructions, prompt, resource, tool


def operations() -> dict[str, Callable[..., Any]]:
    """The back end's operations: the functions its modules define that `TOOL_CATEGORIES` classifies.

    Returns:
        dict: each operation by name, in module order then definition order
    """
    found: dict[str, Callable[..., Any]] = {}
    for info in pkgutil.iter_modules(backend.__path__):
        module = importlib.import_module(f"docker_mcp.backend.{info.name}")
        for name, value in vars(module).items():
            if name in TOOL_CATEGORIES and callable(value) and value.__module__ == module.__name__:
                found[name] = value
    return found


def called_by_a_tool() -> set[str]:
    """The operations a tool in `docker_mcp/tools/` calls, whose docstrings are for whoever writes that tool.

    One no tool calls yet still has the docstring a client was sent, which the checks on those hold it to.

    Returns:
        set: their names
    """
    return {
        node.attr
        for path in Path(docker_mcp.tools.__file__).parent.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in TOOL_CATEGORIES
    }


# What `@tool()` returned for each, which is the guarded function when the hosts call for a guard.
TOOLS = {name: tool()(operation) for name, operation in operations().items()}


# One of each kind of prompt and resource the registrars treat differently.
@prompt(description="A prompt about no one domain.")
def stand_in_general() -> str:
    """Registered whatever is disabled."""
    return "general"


@prompt(description="A prompt about scout.", domain="scout")
def stand_in_scout() -> str:
    """Goes when its domain is disabled."""
    return "scout"


@prompt(description="A prompt about several hosts.", multi_host=True)
def stand_in_hosts() -> str:
    """Registered only when several hosts are configured."""
    return "hosts"


@resource("stand-in://json", scope=Scope.DEFAULT_HOST, mime_type="application/json")
def stand_in_json() -> str:
    """A JSON body from the default host."""
    return compact_json(body())


@resource("stand-in://{host}/{name}", scope=Scope.HOST_ARGUMENT, mime_type="text/plain")
def stand_in_text(host: str, name: str) -> str:
    """A text body from a named host."""
    return f"{host} {name} {body()}"


def body() -> dict[str, Any]:
    """What the resources serve; a test patches it to plant a value or a failure.

    Returns:
        dict: the body
    """
    return {"name": "web", "values": [1, 2], "nested": {"text": "a b\nc"}}


finalize_instructions()
