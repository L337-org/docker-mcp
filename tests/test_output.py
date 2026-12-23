"""The one way out for a result.  Search, paging and several hosts are in `tests/test_container_tool.py`."""

import inspect
import typing

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from docker_mcp import _output, server
from docker_mcp._actions import Action, ToolSpec
from docker_mcp.tools.containers import SPEC


def test_a_change_that_names_no_host_is_refused_when_there_are_several(configure_hosts):
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    asked = []

    def stop(action, host=None):
        server._enforce_host_guard("container_stop", server.ToolCategory.DESTRUCTIVE, host)
        asked.append(host)
        return {}

    call = _output.way_out(stop, ToolSpec("thing_write", {"stop": Action(_output.Result)}))
    with pytest.raises(ToolError, match="'host' is required"):
        call(action="stop")
    assert call(action="stop", host="prod").structured_content == {"host": "prod"}
    assert asked == ["prod"]


def test_a_result_that_does_not_fit_its_shape_is_a_failure_that_shows_no_value(ask, monkeypatch):
    monkeypatch.setattr("docker_mcp.tools.containers._stats", lambda *_: {"running": "hunter2"})
    result = ask("container", action="stats", container="web")
    assert result.is_error
    assert "at running" in result.content[0].text
    assert "tell the user" in result.content[0].text
    assert "hunter2" not in result.content[0].text


def test_publishing_schemas_is_one_switch(monkeypatch):
    spec = SPEC

    def listed(action, host=None):
        return {"containers": []}

    published = _output.way_out(listed, spec)
    assert typing.get_origin(inspect.signature(published).return_annotation) is typing.Annotated
    monkeypatch.setattr(_output, "PUBLISH_SCHEMAS", False)
    unpublished = _output.way_out(listed, spec)
    assert inspect.signature(unpublished).return_annotation is _output.CallToolResult
    result = unpublished(action="list", match=None, cursor=None, limit=None)
    [block] = result.content
    assert isinstance(block, TextContent)
    assert (block.text, result.structured_content) == ('{"containers":[]}', None)
    with pytest.raises(ToolError, match="does not have the shape"):
        _output.way_out(lambda action, host=None: {"container": 1}, spec)(action="list", cursor=None)


def test_a_key_no_shape_declares_is_a_failure_and_dockers_own_empty_values_are_kept():
    class Shape(_output.Result):
        raw: dict[str, typing.Any]

    spec = ToolSpec("thing", {"read": Action(Shape)})
    result = _output.way_out(lambda action: {"raw": {"Error": ""}}, spec)(action="read")
    assert result.structured_content == {"raw": {"Error": ""}}
    with pytest.raises(ToolError, match="at extra"):
        _output.way_out(lambda action: {"raw": {}, "extra": 1}, spec)(action="read")
