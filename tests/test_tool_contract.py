"""What every tool the server offers must do, whatever it does.  A new tool is covered as soon as it is registered.

Each test runs over the tools with actions, called as a client calls them.  `EXAMPLES` gives one working call for
each action, so a tool or an action added without one fails here.
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import typing

import pytest
from docker.errors import DockerException
from mcp import Client

from docker_mcp import _hosts, _output, server
from docker_mcp._actions import ROW_PARAMETERS, ToolSpec
from docker_mcp.exceptions import RemoteFailureError
from docker_mcp.redaction import settings, wire
from tests.conftest import docker_clients
from tests.stand_in import TOOLS as STAND_INS
from tests.test_container_tool import Docker, daemon, daemons, made  # noqa: F401 - fixtures

SPECS: dict[str, ToolSpec] = {
    tool.name: getattr(tool.fn, _output.WAY_OUT)
    for tool in server.mcp._tool_manager.list_tools()
    if hasattr(tool.fn, _output.WAY_OUT)
}

EXAMPLES: dict[str, dict[str, dict]] = {
    "container": {
        "list": {},
        "inspect": {"container": "web"},
        "logs": {"container": "web"},
        "stats": {"container": "web"},
        "top": {"container": "web"},
        "diff": {"container": "web"},
        "diagnose": {"container": "web"},
    },
}
CALLS = [(tool, action, arguments) for tool, actions in EXAMPLES.items() for action, arguments in actions.items()]


@pytest.fixture
def advertised():
    async def tools():
        async with Client(server.mcp) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    return asyncio.run(tools())


# --- every tool goes through the shared code --------------------------------------------------------


def test_every_tool_offered_leaves_through_the_one_way_out():
    offered = {tool.name for tool in server.mcp._tool_manager.list_tools()} - set(STAND_INS)
    assert offered == set(SPECS), "a tool registered without `@tool(spec=...)` writes its own results"


def test_every_action_is_called_through_the_protocol_here():
    assert {tool: set(spec.actions) for tool, spec in SPECS.items()} == {
        tool: set(actions) for tool, actions in EXAMPLES.items()
    }


def test_the_actions_a_tool_advertises_are_those_it_declares(advertised):
    for name, spec in SPECS.items():
        assert advertised[name].input_schema["properties"]["action"]["enum"] == list(spec.actions)


def test_every_parameter_belongs_to_an_action_and_every_action_to_the_tool(advertised):
    for name, spec in SPECS.items():
        used = set().union(*(action.accepts for action in spec.actions.values())) | {"action"}
        assert set(advertised[name].input_schema["properties"]) == used


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_result_is_compact_json_that_fits_its_published_schema(daemon, ask, tool, action, arguments):  # noqa: F811
    # `ask` checks the text and the structured content are the same data, and the client checks the schema.
    text = ask(tool, action=action, **arguments).content[0].text
    assert text == json.dumps(json.loads(text), separators=(",", ":"), ensure_ascii=False)
    for value in _values(json.loads(text)):
        assert value not in (None, "", {})


def _values(node):
    if isinstance(node, dict):
        for value in node.values():
            yield value
            yield from _values(value)
    elif isinstance(node, list):
        for value in node:
            yield from _values(value)


def test_schemas_refuse_what_is_not_in_them_and_are_objects(advertised):
    for name in SPECS:
        assert advertised[name].input_schema["additionalProperties"] is False
        schema = advertised[name].output_schema
        assert schema["type"] == "object"
        for definition in schema["$defs"].values():
            assert definition["additionalProperties"] is False


# --- arguments --------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", SPECS)
def test_an_unknown_argument_is_refused_and_its_value_not_repeated(ask, tool):
    result = ask(tool, action=next(iter(SPECS[tool].actions)), hots="hunter2")
    assert result.is_error
    assert "has no argument 'hots'" in result.content[0].text
    assert "Nothing was run" in result.content[0].text
    assert "hunter2" not in result.content[0].text


def test_a_very_long_name_is_cut_in_the_error(daemon, ask):  # noqa: F811
    text = ask("container", action="inspect", container="x" * 5000).content[0].text
    assert f"of '{'x' * 64}...' failed" in text


def test_a_tool_that_acts_on_something_says_how_to_find_it():
    for name, spec in SPECS.items():
        assert not spec.target or spec.not_found, name


def test_what_several_hosts_join_can_be_joined():
    for name, spec in SPECS.items():
        for action in spec.actions.values():
            kinds = typing.get_type_hints(action.result) if action.joins else {}
            for key in kinds.keys() - {"host", "next_cursor"}:
                assert (typing.get_origin(kinds[key]) or kinds[key]) in (int, list, dict), (name, key)


# --- failures ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("failure", [DockerException("socket closed"), KeyError("Id")])
@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_failure_names_what_was_done_to_what_and_why(ask, caplog, failure, tool, action, arguments):
    with docker_clients(side_effect=failure), caplog.at_level(logging.ERROR):
        result = ask(tool, action=action, **arguments)
    text = result.content[0].text
    assert result.is_error
    target = arguments.get(SPECS[tool].target)
    of = f" of {target!r}" if target else ""
    assert f"`{tool}` {action}{of} failed" in text
    # A fault in the server is named for the client, and its text and traceback are in the log.
    unexpected = isinstance(failure, KeyError)
    assert ("socket closed" in text) is not unexpected
    assert "Traceback" not in text
    assert ("KeyError" in text) is unexpected
    assert any(record.exc_info for record in caplog.records) is unexpected


# --- redaction --------------------------------------------------------------------------------------


@pytest.fixture
def redacted(monkeypatch):
    """Redaction on, having read this secret from the host."""
    secret = "s3cr3t-" + "q7Zk1" * 3
    monkeypatch.setattr(settings, "_global", True)
    monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", lambda self: None)
    monkeypatch.setattr(wire.HostHarvest, "harvest_if_unseen", lambda self, ids: False)
    for label in _hosts._registry:
        wire.REDACTOR.remember(secret, label)
    return secret


def test_a_call_refused_because_the_secrets_could_not_be_read_says_what_to_do(ask, monkeypatch):
    monkeypatch.setattr(settings, "_global", True)
    for failure in (DockerException("socket closed"), RemoteFailureError("socket closed")):

        def fail(self, failure=failure):
            raise failure

        monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", fail)
        text = ask("container", action="list").content[0].text
        assert "socket closed" in text
        assert "Check that Docker is running" in text or "Try again if the reason may pass" in text


def test_a_later_page_of_several_hosts_is_redacted_again(daemons, ask, redacted):  # noqa: F811
    later = "l4ter-" + "w8Xp2" * 3
    daemons["prod"].found["api"] = made("api")
    daemons["prod"].found["api"].entry["Image"] = later
    arguments = {"action": "list", "host": "*", "limit": 2}
    first = ask("container", **arguments).structured_content
    wire.REDACTOR.remember(later, "prod")
    second = ask("container", **arguments, cursor=first["next_cursor"]).content[0].text
    assert "[REDACTED:" in second
    assert later not in second


def test_why_a_host_could_not_be_read_is_redacted_again_on_a_later_page(daemons, ask, redacted):  # noqa: F811
    later = "l4ter-" + "w8Xp2" * 3
    daemons["dev"].found["api"] = made("api")
    daemons["prod"].containers.list.side_effect = DockerException(f"refused {later}")
    first = ask("container", action="list", host="*", limit=1).structured_content
    wire.REDACTOR.remember(later, "prod")
    second = ask("container", action="list", host="*", limit=1, cursor=first["next_cursor"]).structured_content
    assert "refused [REDACTED:" in second["unavailable"]["prod"]


def test_a_secret_is_hidden_everywhere_and_a_search_cannot_find_it(daemon, ask, redacted):  # noqa: F811
    web = made("web", Env=[f"DB_PASSWORD={redacted}"])
    web.logs.side_effect = lambda **_: iter([f"using {redacted}\nother\n".encode()])
    daemon.found["web"] = web
    for action, arguments in EXAMPLES["container"].items():
        assert redacted not in ask("container", action=action, **arguments).content[0].text
    for form in ({"full": True}, {"fields": ["Config.Env"]}):
        text = ask("container", action="inspect", container="web", **form).content[0].text
        assert "[REDACTED:" in text
        assert redacted not in text
    found = ask("container", action="logs", container="web", match=redacted).structured_content
    assert (found["searched"], found["matched"]) == (2, 0)


def test_reshaping_a_document_or_a_log_does_not_get_a_secret_past_redaction(daemon, ask, redacted):  # noqa: F811
    several = "first line pw\nsecond line pw"
    wire.REDACTOR.remember(several, "default")
    web = daemon.found["web"]
    web.attrs |= {
        "Path": "sh",
        "Args": ["-c", "app --password 'hunter2'", "--password", "it'sasecret", "--key", "ze77"],
    }
    web.attrs["State"]["Health"]["Log"] = [{"ExitCode": 1, "Output": "x" * 490 + redacted}]
    stamp = "2026-01-02T03:04:0{}Z "
    log = ["before", "x" * 490 + redacted, *several.split("\n"), "after"]
    web.logs.side_effect = lambda **_: iter(["\n".join(stamp.format(n) + line for n, line in enumerate(log)).encode()])
    calls = [("inspect", {}), ("inspect", {"fields": ["command", "Args.3", "Args.5"]}), ("logs", {}), ("diagnose", {})]
    for action, more in calls:
        text = ask("container", action=action, container="web", **more).content[0].text
        for leaked in (redacted[:8], "hunter2", "sasecret", "ze77", "first line", "second line"):
            assert leaked not in text, (action, leaked)
    lines = ask("container", action="logs", container="web", timestamps=True).structured_content["lines"]
    # The lines the secret ran over are one, at the time of its first, and those around keep their own times.
    assert [line[:20] for line in lines] == [stamp.format(n).strip() for n in (0, 1, 2, 4)]
    assert lines[-1].endswith(" after")


def test_an_empty_log_on_a_redacted_host_is_an_answer(daemon, ask, redacted):  # noqa: F811
    daemon.found["web"].logs.side_effect = lambda **_: iter([])
    assert ask("container", action="logs", container="web").structured_content == {"lines": []}


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_failures_text_is_redacted(ask, redacted, tool, action, arguments):
    with docker_clients(side_effect=DockerException(f"bad {redacted}")):
        text = ask(tool, action=action, **arguments).content[0].text
    assert "bad [REDACTED:" in text


def test_a_value_learnt_after_a_page_was_kept_is_hidden_on_the_next(daemon, ask, redacted):  # noqa: F811
    later = "l4ter-" + "w8Xp2" * 3
    daemon.found["web"].logs.side_effect = lambda **_: iter([f"old {later}\nnew\n".encode()])
    first = ask("container", action="logs", container="web", limit=1).structured_content
    wire.REDACTOR.remember(later, "default")
    second = ask("container", action="logs", container="web", limit=1, cursor=first["next_cursor"])
    assert later not in second.content[0].text
    assert "[REDACTED:" in second.content[0].text


def test_each_of_several_hosts_is_redacted_by_its_own_setting(
    daemons,  # noqa: F811
    ask,
    redacted,
    monkeypatch,
    configure_hosts,
):
    configure_hosts("dev=ssh://dev, prod=ssh://prod(redact)")
    monkeypatch.setattr(settings, "_global", False)
    for client in daemons.values():
        client.found["web"].logs.side_effect = lambda **_: iter([f"using {redacted}\n".encode()])
    dev, prod = ask("container", action="logs", container="web", host="*").structured_content["results"]
    assert dev["lines"] == [f"using {redacted}"]
    assert redacted not in prod["lines"][0]


# --- the switches ------------------------------------------------------------------------------------


def _child(code: str, **settings: str) -> str:
    """What a server started with these settings, and no others, prints."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("DOCKER_MCP_SERVER_")}
    child = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env | settings
    )
    assert child.returncode == 0, child.stderr
    return child.stdout


def test_only_a_tool_that_changes_nothing_can_be_asked_of_several_hosts():
    for name, spec in SPECS.items():
        assert not spec.several_hosts or server.TOOL_CATEGORIES[name] is server.ToolCategory.READ_ONLY, name


def test_read_only_mode_offers_exactly_the_tools_that_change_nothing():
    code = (
        "import asyncio, docker_mcp; from docker_mcp.server import mcp\n"
        "print(*sorted(tool.name for tool in asyncio.run(mcp.list_tools())))"
    )
    offered = set(_child(code, DOCKER_MCP_SERVER_READONLY="1").split())
    reading = {name for name in SPECS if server.TOOL_CATEGORIES[name] is server.ToolCategory.READ_ONLY}
    assert offered == reading


def test_a_client_is_told_which_tools_only_read(advertised):
    for name in SPECS:
        reads = server.TOOL_CATEGORIES[name] is server.ToolCategory.READ_ONLY
        assert advertised[name].annotations.read_only_hint is reads


def test_with_several_hosts_the_schema_names_them_and_only_a_reading_tool_takes_a_list():
    code = (
        "import asyncio, json, docker_mcp; from docker_mcp.server import mcp\n"
        "tools = asyncio.run(mcp.list_tools())\n"
        "print(json.dumps({tool.name: tool.input_schema['properties'].get('host') for tool in tools}))"
    )
    for name, host in json.loads(_child(code, DOCKER_MCP_SERVER_HOSTS="a=ssh://a, b=ssh://b")).items():
        if not SPECS[name].several_hosts:
            assert "anyOf" not in host
            continue
        assert host["anyOf"] == [
            {"type": "string", "enum": ["a", "b", "*"]},
            {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
        ]


def test_the_shared_parameters_are_explained_once_in_the_instructions():
    text = server.build_instructions({"containers"})
    for name in (*ROW_PARAMETERS, "context", "fields", "full", "since", "until"):
        assert f"`{name}`" in text
    assert re.search(r"empty values", text)
