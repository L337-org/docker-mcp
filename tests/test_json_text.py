"""Tool results and JSON resource bodies reach a client as compact JSON, carrying the same data as before.

Asserted on the wire - through `call_tool` and `read_resource`, the paths a client uses - because the
layout is decided by the registration wrappers and the SDK together, which no direct call of a tool
function can see.
"""

import ast
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import anyio
import pytest
from mcp.types import CallToolResult, InputRequiredResult, TextContent

import docker_mcp._hosts as hosts
from docker_mcp._hosts import parse_registry
from docker_mcp._json_text import compact_json
from docker_mcp._output import WAY_OUT
from docker_mcp.redaction import settings, wire
from docker_mcp.redaction.redactor import Redactor
from docker_mcp.redaction.settings import NameRules
from docker_mcp.server import COMPACTS_RESULTS, mcp
from tests.conftest import repository_files

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _assert_compact(text: str) -> None:
    # Re-rendering the parsed text compactly gives it back unchanged only when there is no whitespace
    # outside its string values: json.loads keeps key order, and both sides use the same encoder.
    assert text == compact_json(json.loads(text)), f"not compact JSON: {text[:200]!r}"


def _call(name: str, arguments: dict) -> CallToolResult:
    result = anyio.run(mcp.call_tool, name, arguments)
    assert isinstance(result, CallToolResult)
    return result


def _texts(result: CallToolResult) -> list[str]:
    assert all(isinstance(block, TextContent) for block in result.content)
    return [block.text for block in result.content if isinstance(block, TextContent)]


def _read(uri: str) -> str:
    result = anyio.run(mcp.read_resource, uri)
    assert not isinstance(result, InputRequiredResult)
    [contents] = list(result)
    assert isinstance(contents.content, str)
    return contents.content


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


def test_every_registered_tool_renders_its_results_through_its_own_conversion():
    """The guard that a bypass of `@tool()`, or an SDK change to where the conversion lives, cannot pass.

    Either leaves a tool whose lists reach the client split into one block per item again, and only a
    walk of the built server sees every tool, including one in a module that does not exist yet.
    """
    missing = []
    for name, registered in mcp._tool_manager._tools.items():
        if hasattr(registered.fn, WAY_OUT):
            continue  # writes its own results, which tests/test_tool_contract.py checks
        conversion = getattr(registered.fn, COMPACTS_RESULTS, None)
        if conversion is None or conversion.get("convert") != registered.fn_metadata.convert_result:
            missing.append(name)
    assert not missing, f"tools {sorted(missing)} would send a list as one text block per item"


def test_without_its_conversion_a_tool_result_is_handed_to_the_sdk_unchanged():
    """The degrade path the registration comment promises: if the SDK internals the conversion comes
    from move, results go out as the SDK renders them rather than the call failing."""
    from docker_mcp.server import _compact_results

    value = {"a": [1, 2]}
    assert _compact_results(lambda: value, {})() is value

    async def async_tool():
        return value

    assert anyio.run(_compact_results(async_tool, {})) is value


def test_a_dict_result_is_one_compact_block_with_the_same_data():
    expected = {"ApiVersion": "1.51", "Components": [{"Name": "Engine", "Details": {"Os": "linux"}}]}
    with patch("docker_mcp.backend.system._get_client") as client:
        client.return_value.version.return_value = expected
        texts = _texts(_call("system_version", {}))
    assert len(texts) == 1
    _assert_compact(texts[0])
    assert json.loads(texts[0]) == expected


def test_a_list_result_is_one_compact_array_and_its_structured_content_is_the_sdks_own():
    # A tool of its own, because no back-end operation is annotated as a list of anything in particular, and
    # only a parametrised list gives the SDK an output schema to build structured content from.
    from docker_mcp.server import _seen_tool_names, _tool_registry, tool

    expected = [{"Name": "a", "Labels": None}, {"Name": "b", "Labels": {"k": "v w"}}]

    def typed_listing() -> list[dict]:
        return expected

    tool()(typed_listing)
    try:
        result = _call("typed_listing", {})
        sdk_own = mcp._tool_manager._tools["typed_listing"].fn_metadata.convert_result(expected)
    finally:
        mcp._tool_manager.remove_tool("typed_listing")
        _seen_tool_names.discard("typed_listing")
        _tool_registry.pop("typed_listing")
    texts = _texts(result)
    assert len(texts) == 1, "a list must not be split into one text block per item"
    _assert_compact(texts[0])
    assert json.loads(texts[0]) == expected
    assert isinstance(sdk_own, CallToolResult)
    assert result.structured_content == sdk_own.structured_content == {"result": expected}


def test_a_string_result_reaches_the_client_exactly_as_returned():
    text = 'first line\n{"not": "parsed"}\n'
    with patch("docker_mcp.backend.services._get_client") as client:
        client.return_value.services.get.return_value.logs.return_value = iter([text.encode()])
        result = _call("service_logs", {"id_or_name": "web"})
    assert _texts(result) == [text]


def test_an_empty_list_result_is_an_empty_array_rather_than_no_text_at_all():
    with patch("docker_mcp.backend.containers._get_client") as client:
        client.return_value.containers.list.return_value = []
        result = _call("container_list", {})
    assert _texts(result) == ["[]"]


def test_a_bool_result_is_compact_json_with_its_structured_content():
    with patch("docker_mcp.backend.system._get_client") as client:
        client.return_value.ping.return_value = True
        result = _call("system_ping", {})
    assert _texts(result) == ["true"]
    assert result.structured_content == {"result": True}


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
    assert secret not in json.loads(text)["raw"]["Config"]["Env"][0]


# ---------- resources ----------


def test_a_json_resource_body_is_compact():
    _assert_compact(_read("stand-in://json"))


def test_a_json_resource_from_a_redacted_host_is_written_back_compact(_redacted_prod, monkeypatch):
    secret = 'multi\nline "quoted" credential'
    _redacted_prod.remember(secret, "prod")
    monkeypatch.setattr(hosts, "_registry", parse_registry("prod=ssh://prod(redact), dev=ssh://dev"))
    with patch("tests.stand_in.body", return_value={"log": secret}):
        body = _read("stand-in://json")
    _assert_compact(body)
    assert secret not in json.loads(body)["log"]


def test_a_resource_says_why_an_anticipated_failure_happened_and_withholds_a_bug():
    from mcp.server.mcpserver.exceptions import ResourceError, UnexpectedResourceError

    from docker_mcp.exceptions import ToolInputError

    for uri in ("stand-in://json", "stand-in://prod/web"):  # static, and a template
        with patch("tests.stand_in.body", side_effect=ToolInputError("no such thing")):
            with pytest.raises(ResourceError, match="no such thing") as refused:
                _read(uri)
        assert not isinstance(refused.value, UnexpectedResourceError)
        with patch("tests.stand_in.body", side_effect=AttributeError("'NoneType' object")):
            with pytest.raises(UnexpectedResourceError) as crashed:
                _read(uri)
        assert "NoneType" not in str(crashed.value)


# ---------- the source ----------


def test_nothing_in_the_package_lays_json_out_with_indentation():
    """A body or result written with `indent=` goes back to costing an agent its context.

    The wire checks above cover what is registered in this process, which in a single-host run leaves
    out the host-qualified resources; this covers every rendering, registered or not.
    """
    offenders = [
        f"{path}:{node.lineno}"
        for path in repository_files("docker_mcp/*.py")
        for node in ast.walk(ast.parse((_REPO_ROOT / path).read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and any(keyword.arg == "indent" for keyword in node.keywords)
    ]
    assert not offenders, f"JSON laid out with indentation at {offenders}; use docker_mcp._json_text.compact_json"
