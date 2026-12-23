"""Tool results reach a client as compact JSON.

Asserted on the wire, through `call_tool`, because the SDK has a part in the layout, which no direct call can see.
"""

import ast
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import anyio
import pytest
from mcp.types import CallToolResult, TextContent

import docker_mcp._hosts as hosts
from docker_mcp._hosts import parse_registry
from docker_mcp._json_text import compact_json
from docker_mcp.redaction import settings, wire
from docker_mcp.redaction.redactor import Redactor
from docker_mcp.redaction.settings import NameRules
from docker_mcp.server import mcp
from tests.conftest import repository_files

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _assert_compact(text: str) -> None:
    # Re-rendering the parsed text compactly gives it back unchanged only when there is no whitespace
    # outside its string values: json.loads keeps key order, and both sides use the same encoder.
    assert text == compact_json(json.loads(text)), f"not compact JSON: {text[:200]!r}"


def _call(name: str, arguments: dict) -> CallToolResult:
    result = anyio.run(mcp.call_tool, name, {"action": "call", **arguments})
    assert isinstance(result, CallToolResult)
    return result


def _texts(result: CallToolResult) -> list[str]:
    assert all(isinstance(block, TextContent) for block in result.content)
    return [block.text for block in result.content if isinstance(block, TextContent)]


# ---------- the encoder ----------


def test_compact_json_has_no_layout_whitespace_and_keeps_whitespace_inside_values():
    value = {"a": [1, {"b": "two words\nand a newline"}], "c": None, "d": 1.5}
    text = compact_json(value)
    assert text == '{"a":[1,{"b":"two words\\nand a newline"}],"c":null,"d":1.5}'
    assert json.loads(text) == value


def test_compact_json_renders_exactly_as_the_sdks_encoder_does():
    """The docstring's claim, held against the SDK's own rendering rather than a copy of it.

    pydantic's own default would write NaN and Infinity as `null`, which is what the floats are here for.
    An SDK that lays its JSON out differently fails this, which is what guards the `mcp` floor in
    pyproject.toml: a result the registration wrappers hand back to the SDK must look like the others.
    """
    import datetime
    import math

    from mcp.server.mcpserver.utilities.func_metadata import _convert_to_content

    class Odd:
        def __str__(self) -> str:
            return "odd"

    value = {
        "nan": math.nan,
        "inf": math.inf,
        "neg_inf": -math.inf,
        "when": datetime.datetime(2026, 1, 2, 3, 4, 5),
        "raw": b"bytes",
        "name": "caf\u00e9",
        "odd": Odd(),
        "nested": [1, 2.5, None, True],
    }
    [block] = _convert_to_content(value)
    assert isinstance(block, TextContent)
    assert compact_json(value) == block.text


def test_compact_json_writes_non_ascii_as_itself_and_unknown_types_as_their_str():
    class Odd:
        def __str__(self) -> str:
            return "odd"

    assert compact_json({"name": "caf\u00e9", "odd": Odd()}) == '{"name":"caf\u00e9","odd":"odd"}'


# ---------- tool results ----------


@pytest.mark.parametrize(
    "value",
    [{"Components": [{"Name": "Engine", "Details": {"Os": "linux"}}]}, [{"Labels": {"k": "v w"}}], [], True, "a\n{}"],
)
def test_a_result_is_one_compact_block_with_the_same_data_as_its_structured_content(value):
    with patch("docker_mcp.backend.system._get_client") as client:
        client.return_value.version.return_value = value
        result = _call("system_version", {})
    [text] = _texts(result)
    _assert_compact(text)
    assert json.loads(text) == result.structured_content == {"raw": value}


@pytest.fixture
def _redacted_prod(monkeypatch):
    monkeypatch.setattr(hosts, "_registry", parse_registry("dev=ssh://dev, prod=ssh://prod(redact)"))
    monkeypatch.setattr(settings, "_global", False)
    monkeypatch.setattr(settings, "_names", NameRules())
    redactor = Redactor(host_labels=hosts.labels)
    monkeypatch.setattr(wire, "REDACTOR", redactor)
    harvest = MagicMock()
    harvest.harvest_if_unseen.return_value = False
    monkeypatch.setattr(wire, "_harvest_for", lambda label: harvest)
    return redactor


def test_a_result_from_a_redacted_host_is_compact_and_redacted(_redacted_prod):
    secret = 'multi\nline "quoted" credential'
    _redacted_prod.remember(secret, "prod")
    with patch("docker_mcp.backend.containers._get_client") as client:
        client.return_value.containers.get.return_value.attrs = {
            "Id": "a" * 64,
            "Config": {"Env": [f"PASSWORD={secret}"]},
        }
        result = _call("container_inspect", {"id_or_name": "web", "host": "prod"})
    [text] = _texts(result)
    _assert_compact(text)
    assert secret not in json.loads(text)["raw"]["raw"]["Config"]["Env"][0]


# ---------- the source ----------


def test_nothing_in_the_package_lays_json_out_with_indentation():
    """A body or result written with `indent=` goes back to costing an agent its context.

    The wire checks above cover tool results; this covers every rendering.
    """
    offenders = [
        f"{path}:{node.lineno}"
        for path in repository_files("docker_mcp/*.py")
        for node in ast.walk(ast.parse((_REPO_ROOT / path).read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and any(keyword.arg == "indent" for keyword in node.keywords)
    ]
    assert not offenders, f"JSON laid out with indentation at {offenders}; use docker_mcp._json_text.compact_json"
