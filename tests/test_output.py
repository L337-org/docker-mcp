"""What a result looks like and how it is published.  Rows and several hosts are in `test_container_tool.py`."""

import dataclasses
import typing

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from docker_mcp import _output, server

CONTAINER = server._tool_registry["container"].tool


@pytest.fixture
def answering(monkeypatch):
    """Make an action of the `container` tool answer this."""

    def answer(name, value):
        found = dataclasses.replace(CONTAINER.actions[name])
        found.__dict__.update(CONTAINER.actions[name].__dict__, run=lambda **_: value)
        monkeypatch.setitem(typing.cast(dict, CONTAINER.actions), name, found)

    return answer


def test_a_result_that_does_not_fit_its_shape_is_a_failure_that_shows_no_value(ask, answering):
    # Reads the action's own signature first; refused, so it does not reach Docker.
    assert "Nothing was run" in ask("container", action="stats", container="web", limit=1).content[0].text
    answering("stats", {"running": "hunter2"})
    result = ask("container", action="stats", container="web")
    assert result.is_error
    assert "at Stats.running" in result.content[0].text
    assert "tell the user" in result.content[0].text
    assert "hunter2" not in result.content[0].text


def test_publishing_schemas_is_one_switch(monkeypatch):
    shapes = _output.Shapes(CONTAINER)
    assert typing.get_origin(_output.published(CONTAINER)) is typing.Annotated
    monkeypatch.setattr(_output, "PUBLISH_SCHEMAS", False)
    assert _output.published(CONTAINER) is _output.CallToolResult
    result = shapes.finish("list", {"containers": []})
    [block] = result.content
    assert isinstance(block, TextContent)
    assert (block.text, result.structured_content) == ('{"containers":[]}', None)
    with pytest.raises(ToolError, match="does not have the shape"):
        shapes.finish("list", {"container": 1})


def test_empty_values_go_at_any_depth_but_answers_stay():
    given = {
        "none": None,
        "zero": 0,
        "no": False,
        "rows": [],
        "deep": {"a": "", "b": [{}, {"c": 1}]},
        "labels": {"x": ""},
    }
    assert _output.tidy(given) == {"zero": 0, "no": False, "rows": [], "deep": {"b": [{"c": 1}]}, "labels": {"x": ""}}
