"""Registers every back-end operation as a tool, so the registration machinery is tested on real functions.

The host guard, the switches, redaction, schema slimming and failure wording all act on whatever `register` is
given.  Testing them on the back end's own operations covers every signature in it, and does not tie those
tests to the tools the server offers.  Importing this module registers them: `tests/conftest.py` does so for the
suite, and a test that starts a child process imports it there.  A test of what the server itself offers must
start a child that does not.
"""

import ast
import functools
import importlib
import inspect
import pkgutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import docker_mcp.backend as backend
import docker_mcp.tools
from docker_mcp._actions import Action, Tool
from docker_mcp._call import Route
from docker_mcp._operations import OPERATIONS, Effect
from docker_mcp._output import Result
from docker_mcp.server import _tool_registry, finalize_instructions, prompt, register


def operations() -> dict[str, Callable[..., Any]]:
    """The back end's operations: the functions its modules define that `OPERATIONS` classifies.

    Returns:
        dict: each operation by name, in module order then definition order
    """
    found: dict[str, Callable[..., Any]] = {}
    for info in pkgutil.iter_modules(backend.__path__):
        module = importlib.import_module(f"docker_mcp.backend.{info.name}")
        for name, value in vars(module).items():
            if name in OPERATIONS and callable(value) and value.__module__ == module.__name__:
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
        if isinstance(node, ast.Attribute) and node.attr in OPERATIONS
    }


def operations_offered() -> set[str]:
    """The operations that are an action of a tool in `docker_mcp/tools/`, by whatever function it does them.

    Returns:
        set: their names
    """
    tools = [record.tool for record in _tool_registry.values() if not isinstance(record.tool, StandIn)]
    return {tool.operation(action) for tool in tools for action in tool.actions}


class Answer(Result):
    """What an operation returns, whatever it is."""

    raw: Any


class StandIn(Tool):
    """A tool of one action, `call`, named after the operation it runs."""

    def operation(self, name: str) -> str:
        """The operation, whose rules are under the tool's own name.

        Args:
            name: the action

        Returns:
            str: the operation
        """
        return self.name


def _as_action(operation: Callable[..., Any]) -> Action:
    signature = inspect.signature(operation)

    @functools.wraps(operation)
    def run(*args: Any, **kwargs: Any) -> Any:
        return Answer(raw=operation(*args, **kwargs))

    run.__annotations__ = {"return": Answer}
    vars(run)["__signature__"] = signature
    return Action(run)


def through_the_route(name: str, operation: Callable[..., Any], *, command_line: bool = False) -> Callable[..., Any]:
    """A function standing in for an operation, called as a client's call to it is.

    Args:
        name: the operation whose rules apply
        operation: what to run in its place
        command_line: whether its tool is one that uses the docker CLI

    Returns:
        Callable: takes the arguments and returns what the client gets of the function's result
    """
    route = Route(StandIn(name, "", "", {"call": _as_action(operation)}), command_line=command_line)

    def call(**arguments: Any) -> Any:
        return (route(action="call", **arguments).structured_content or {})["raw"]

    return call


TOOLS = {
    name: StandIn(name, name.replace("_", " ").capitalize(), "A back-end operation.", {"call": _as_action(operation)})
    for name, operation in operations().items()
}
for stand_in in TOOLS.values():
    register(stand_in)


def actions_that_change_things() -> list[tuple[str, dict[str, inspect.Parameter]]]:
    """Every action that does more than read: the server's own, and the stand-ins for those no tool has yet.

    Returns:
        list: the operation each is, and what its function takes
    """
    offered = operations_offered()
    return [
        (record.tool.operation(name), action.takes)
        for record in _tool_registry.values()
        for name, action in record.tool.actions.items()
        if OPERATIONS[record.tool.operation(name)] is not Effect.READ_ONLY
        and not (isinstance(record.tool, StandIn) and record.tool.name in offered)
    ]


# One of each kind of prompt `prompt` treats differently.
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


finalize_instructions()
