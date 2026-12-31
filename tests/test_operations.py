"""What each operation does to state, and the hosts that refuse it."""

import importlib
import inspect
import pkgutil

import pytest

import docker_mcp.backend as backend
from docker_mcp import _hosts, server
from docker_mcp._hosts import parse_registry
from docker_mcp._operations import CONNECTION_CONTROL, OPERATIONS, Effect, guard
from docker_mcp.exceptions import HostGuardError, ToolInputError
from docker_mcp.redaction import wire
from tests.stand_in import TOOLS as STAND_INS

# Public functions of the back end that are not an operation on Docker a tool would offer, each with what it is.
_NOT_OPERATIONS = {
    "containers.container_past": "part of what the `container` tool reads to diagnose one",
    "containers.container_prunable": "what a prune would remove, read before it removes any",
    "containers.container_wait": "part of running a container to its end",
    "containers.volumes_left": "tells, of a container that was removed, which of its volumes were not",
    "docs.enabled_sections": "says which sections to offer",
    "docs.fetch_section": "fetches a documentation page, and reaches no daemon",
    "docs.section_url": "a lookup `fetch_section` uses",
    "files.keep_sweeping": "run once, by `main()`",
    "files.lines_of": "redacts the text of a file for the operations that read one",
    "files.redacted": "redacts what a tool says of a stored file",
    "files.save": "how the operations that save a file do it",
    "files.save_log": "keeps what a result leaves out of a command's output",
    "files.startup_warnings": "run once, by `main()`",
    "files.storage": "where the stored files are",
    "files.to_send": "opens an archive for the operation that sends it",
    "system.guard_not_self": "a check other operations make",
    "system.startup_preflight": "run once, by `main()`",
    "waits.enabled_waits": "says which waits to offer",
    "waits.wait_until": "part of what `wait` of the `job` tool does",
}


def _hosted(monkeypatch, spec):
    monkeypatch.setattr(_hosts, "_registry", parse_registry(spec))


# --- the table ---------------------------------------------------------------------------------------


def test_the_table_holds_the_back_ends_operations_and_the_tools_and_nothing_else():
    """What an operation does to Docker decides who may call it, so none may be missing from the table."""
    public = set()
    for info in pkgutil.iter_modules(backend.__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"docker_mcp.backend.{info.name}")
        public |= {
            f"{info.name}.{name}"
            for name, value in vars(module).items()
            if inspect.isfunction(value) and value.__module__ == module.__name__ and not name.startswith("_")
        }
    assert {entry for entry in public if entry.split(".")[1] not in OPERATIONS} == set(_NOT_OPERATIONS)
    offered = {
        record.tool.operation(action)
        for name, record in server._tool_registry.items()
        if name not in STAND_INS
        for action in record.tool.actions
    }
    assert set(OPERATIONS) == {entry.split(".")[1] for entry in public - set(_NOT_OPERATIONS)} | offered


def test_what_needs_no_host_is_what_reaches_none():
    # Its output is never redacted, so each has to be put in the list by someone who knows it holds no daemon data.
    no_host = {
        record.tool.operation(name)
        for record in server._tool_registry.values()
        for name, action in record.tool.actions.items()
        if "host" not in action.takes
    }
    assert no_host == wire.NO_DAEMON_TOOLS


# --- the guard ---------------------------------------------------------------------------------------

READ, CHANGE, DESTROY, CONTROL = "container_list", "container_start", "container_remove", "system_close"


def test_the_guard_cases_are_what_they_say():
    assert [OPERATIONS[name] for name in (READ, CHANGE, DESTROY)] == list(Effect)
    assert CONTROL in CONNECTION_CONTROL


@pytest.mark.parametrize(
    ("hosts", "operation", "host", "refusal"),
    [
        # Several hosts: a change must say which, and a marker is that host's own.
        ("a=ssh://a, b=ssh://b(ro)", READ, None, None),
        ("a=ssh://a, b=ssh://b(ro)", READ, "b", None),
        ("a=ssh://a, b=ssh://b(ro)", READ, "c", "unknown host 'c'"),
        ("a=ssh://a, b=ssh://b(ro)", DESTROY, None, "`host` is required"),
        ("a=ssh://a, b=ssh://b(ro)", DESTROY, "a", None),
        ("a=ssh://a, b=ssh://b(ro)", DESTROY, "b", "read-only"),
        ("a=ssh://a, b=ssh://b(ro)", CHANGE, "b", "read-only"),
        ("a=ssh://a, b=ssh://b(ro)", CONTROL, None, None),
        ("a=ssh://a, b=ssh://b(ro)", CONTROL, "b", None),
        ("a=ssh://a, b=ssh://b(ro)", CONTROL, "c", "unknown host 'c'"),
        ("a=ssh://a, b=ssh://b(nd)", CHANGE, "b", None),
        ("a=ssh://a, b=ssh://b(nd)", DESTROY, "b", "non-destructive"),
        ("a=ssh://a, b=ssh://b(nd)", CONTROL, "b", None),
        ("a=ssh://a, b=ssh://b(ro)(nd)", DESTROY, "b", "read-only"),
        # One host: none is named, and its marker still holds.
        ("ssh://h", DESTROY, None, None),
        ("ssh://h(ro)", READ, None, None),
        ("ssh://h(ro)", DESTROY, None, "read-only"),
        ("ssh://h(ro)", CONTROL, None, None),
        ("ssh://h(nd)", READ, None, None),
        ("ssh://h(nd)", CHANGE, None, None),
        ("ssh://h(nd)", DESTROY, None, "non-destructive"),
    ],
)
def test_a_host_refuses_what_its_markers_say(monkeypatch, hosts, operation, host, refusal):
    _hosted(monkeypatch, hosts)
    if refusal is None:
        guard(operation, host)
        return
    # Naming a host corrects the one, so its error does not say that trying again is useless.
    with pytest.raises(ToolInputError if "required" in refusal else HostGuardError, match=refusal):
        guard(operation, host)
