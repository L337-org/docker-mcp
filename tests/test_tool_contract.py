"""What every tool the server offers must do, whatever it does.  A new tool is covered as soon as it is registered.

Each test runs over the tools with actions, called as a client calls them.  `EXAMPLES` gives one working call for
each action, so a tool or an action added without one fails here.
"""

import ast
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import typing
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from docker.errors import DockerException
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

import docker_mcp
from docker_mcp import _fields, _hosts, _list, server
from docker_mcp._actions import ROW_PARAMETERS, Tool
from docker_mcp._jobs import JOBS
from docker_mcp._operations import Effect
from docker_mcp.backend import _storage
from docker_mcp.exceptions import RemoteFailureError
from docker_mcp.redaction import settings, wire
from tests.conftest import _REPO_ROOT, docker_clients, repository_files
from tests.stand_in import TOOLS as STAND_INS
from tests.test_archives import DIR, SYM, tar
from tests.test_container_tool import Docker, daemon, daemons, made, wrote  # noqa: F401 - fixtures
from tests.test_files import STORED, keep, stored_archive  # noqa: F401 - a fixture

pytestmark = pytest.mark.usefixtures("stored_archive")

OFFERED: dict[str, Tool] = {
    name: record.tool for name, record in server._tool_registry.items() if record.registered and name not in STAND_INS
}

EXAMPLES: dict[str, dict[str, dict]] = {
    "container": {
        "list": {},
        "inspect": {"container": "web"},
        "logs": {"container": "web"},
        "stats": {"container": "web"},
        "top": {"container": "web"},
        "contents": {"container": "web", "path": "/etc"},
        "read": {"container": "web", "path": "/etc/app.conf"},
        "diff": {"container": "web"},
        "diagnose": {"container": "web"},
    },
    "container_write": {
        "run": {"image": "app:1"},
        "create": {"image": "app:1"},
        "start": {"container": "web"},
        "stop": {"container": "web"},
        "restart": {"container": "web"},
        "kill": {"container": "web"},
        "pause": {"container": "web"},
        "unpause": {"container": "web"},
        "exec": {"container": "web", "command": "ls"},
        "update": {"container": "web", "mem_limit": "1g"},
        "rename": {"container": "web", "name": "api"},
        "commit": {"container": "web", "repository": "app"},
        "download": {"container": "web", "path": "/etc"},
        "upload": {"container": "web", "path": "/etc", "file": STORED},
        "export": {"container": "web"},
        "remove": {"container": "web"},
        "prune": {},
    },
    "file": {
        "list": {},
        "contents": {"file": STORED},
        "read": {"file": STORED, "path": "etc/app.conf"},
    },
    "job": {
        "wait": {"container": "web", "condition": "exited"},
        "list": {},
    },
    "job_write": {
        "cancel": {"job": "{job}"},
    },
    "file_write": {
        "expand": {"file": STORED, "dest_dir": "{new}"},
        "keep": {"file": STORED, "dest_dir": "{new}"},
        "delete": {"file": STORED},
    },
}
CALLS = [(tool, action, arguments) for tool, actions in EXAMPLES.items() for action, arguments in actions.items()]
# An action that covers every object when none is named reads Docker another way and has another shape.
CALLS += [("container", "stats", {})]
# So does one that waits for an answer, and one that skips the plan.
CALLS += [
    ("container_write", "run", {"image": "app:1", "wait": True}),
    ("container_write", "prune", {"dry_run": True}),
    ("container_write", "download", {"container": "web", "path": "/etc", "extract": True, "dest_dir": "{new}"}),
    ("job", "wait", {"job": "{ended}"}),
]
# Those that ask a host for something.
ASKING = [call for call in CALLS if "host" in OFFERED[call[0]].actions[call[1]].takes and call[2] != {"job": "{ended}"}]


def a_job(ended):
    """The reference of an operation, which has ended or runs until it is cancelled."""
    job = JOBS.new("container_write", "exec", "default")
    job.about("web", "in web: ls")

    def work():
        if ended:
            job.answer = {"name": "web", "id": "776562000000", "state": "running", "exit_code": 0, "lines": ["ready"]}
        elif job.stopping.wait(30):
            job.was_cancelled("the command and all it started in 'web' were stopped.")

    job.start(work, lambda: None)
    assert not ended or job.wait(5, threading.Event())
    return job.ref


def with_new_places(arguments, folder):
    """A call's arguments with something of its own for each placeholder.

    `{new}` is a path that is not there yet, as nothing is written over; `{job}` runs, and `{ended}` has ended.
    """
    made_for = {
        "{new}": lambda: str(folder / f"new-{uuid.uuid4().hex[:8]}"),
        "{job}": lambda: a_job(ended=False),
        "{ended}": lambda: a_job(ended=True),
    }
    return {
        name: made_for[value]() if isinstance(value, str) and value in made_for else value
        for name, value in arguments.items()
    }


@pytest.fixture
def ask(ask, tmp_path):
    return lambda tool, **arguments: ask(tool, **with_new_places(arguments, tmp_path))


@pytest.fixture
def advertised():
    async def tools():
        async with Client(server.mcp) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    return asyncio.run(tools())


# --- every tool goes through the shared code --------------------------------------------------------


def test_every_tool_offered_goes_through_the_one_route():
    offered = {tool.name for tool in server.mcp._tool_manager.list_tools()} - set(STAND_INS)
    assert offered == set(OFFERED), "a tool given to the SDK other than by `register` writes its own results"


def test_every_action_is_called_through_the_protocol_here():
    assert {name: set(tool.actions) for name, tool in OFFERED.items()} == {
        tool: set(actions) for tool, actions in EXAMPLES.items()
    }


def test_every_tool_has_what_docker_sends_it_here():
    assert set(SENT) == set(OFFERED), "add what Docker sends the tool, so a secret can be planted in all of it"


def test_the_actions_a_tool_advertises_are_those_it_declares(advertised):
    for name, tool in OFFERED.items():
        given = advertised[name].input_schema["properties"]["action"]
        # One action alone is given as a constant.
        assert (given.get("enum") or [given["const"]]) == list(tool.actions)


def test_every_parameter_belongs_to_an_action_and_every_action_to_the_tool(advertised):
    for name, tool in OFFERED.items():
        used = set().union(*(action.accepts for action in tool.actions.values())) | {"action"}
        assert set(advertised[name].input_schema["properties"]) == used


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_result_is_compact_json_that_fits_its_published_schema(daemon, ask, tool, action, arguments):  # noqa: F811
    # `ask` checks the text and the structured content are the same data, and the client checks the schema.
    text = ask(tool, action=action, **arguments).content[0].text
    assert text == json.dumps(json.loads(text), separators=(",", ":"), ensure_ascii=False)
    for value in _values(json.loads(text)):
        assert value not in (None, "", {})


_TIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d\S*")


def _times(value, key=""):
    # Every time in a result with the field it is in, but for what is shown just as Docker wrote it.
    if isinstance(value, dict):
        for name, inner in value.items():
            if name != "raw":
                yield from _times(inner, name)
    elif isinstance(value, list):
        for inner in value:
            yield from _times(inner, key)
    elif isinstance(value, str):
        yield from ((key, text) for text in _TIME.findall(value))


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_result_gives_every_time_in_one_form(daemon, ask, tool, action, arguments):  # noqa: F811
    for key, text in _times(ask(tool, action=action, **arguments).structured_content):
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", text), (key, text)
        assert key in ("at", "lines", "error") or key.endswith("_at"), key


def test_times_are_written_in_one_place():
    """So that one shown by a tool added later is not in a form of its own."""
    package = Path(docker_mcp.__file__).parent
    others = [
        path.name
        for path in package.rglob("*.py")
        if path.name != "_words.py" and re.search(r"\.(isoformat|strftime|ctime)\(", path.read_text())
    ]
    assert others == []


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_result_has_no_long_ids(daemon, ask, tool, action, arguments):  # noqa: F811
    assert not re.search(r"[0-9a-f]{64}", ask(tool, action=action, **arguments).content[0].text)


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_null_may_be_sent_for_every_parameter_not_used(daemon, ask, advertised, tool, action, arguments):  # noqa: F811
    nulls = dict.fromkeys(advertised[tool].input_schema["properties"])
    assert not ask(tool, **{**nulls, "action": action, **arguments}).is_error


def _values(node):
    if isinstance(node, dict):
        for value in node.values():
            yield value
            yield from _values(value)
    elif isinstance(node, list):
        for value in node:
            yield from _values(value)


def test_the_description_lists_what_each_action_takes(advertised):
    for name, tool in OFFERED.items():
        described = re.split(r"^- (\w+)(?:: |\.  )", advertised[name].description, flags=re.M)[1:]
        for action, text in zip(described[::2], described[1::2], strict=True):
            words = re.findall(r"\w+", text.strip().splitlines()[-1])
            listed = set(words) - {"Needs", "Takes", "takes", "nothing", "else"}
            assert listed == tool.actions[action].accepts


def test_schemas_refuse_what_is_not_in_them_and_are_objects(advertised):
    for name in OFFERED:
        assert advertised[name].input_schema["additionalProperties"] is False
        schema = advertised[name].output_schema
        assert schema["type"] == "object"
        for definition in schema["$defs"].values():
            assert definition["additionalProperties"] is False


# --- what tools share is in one place ---------------------------------------------------------------

SHARED = {"label": _list.Label, "project": _list.Project, "filters": _list.Filters, "fields": _fields.Fields}


def test_a_parameter_every_tool_has_is_the_shared_one():
    for name, tool in OFFERED.items():
        for action in tool.actions.values():
            for parameter in SHARED.keys() & action.takes.keys():
                assert action.takes[parameter].annotation == SHARED[parameter], (
                    f"`{parameter}` of `{name}` is described again; take it from `_list.py` or `_fields.py`"
                )


def test_no_tool_takes_anything_from_another():
    """What two tools need belongs to neither: an object's shape in `objects/`, the rest in a shared module."""
    paths = [path for path in repository_files("docker_mcp/tools/*.py") if not path.endswith("__init__.py")]
    assert paths
    for path in paths:
        for node in ast.walk(ast.parse((_REPO_ROOT / path).read_text(encoding="utf-8"))):
            modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                modules = [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]
                assert not node.level, f"{path}: a relative import"
            assert not [module for module in modules if module.startswith("docker_mcp.tools")], path


# --- arguments --------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", OFFERED)
def test_an_unknown_argument_is_refused_and_its_value_not_repeated(ask, tool):
    result = ask(tool, action=next(iter(OFFERED[tool].actions)), hots="hunter2")
    assert result.is_error
    assert "has no argument 'hots'" in result.content[0].text
    assert "Nothing was run" in result.content[0].text
    assert "hunter2" not in result.content[0].text


def test_a_very_long_name_is_cut_in_the_error(daemon, ask):  # noqa: F811
    text = ask("container", action="inspect", container="x" * 5000).content[0].text
    assert f"of '{'x' * 64}...' failed" in text


def test_a_tool_that_acts_on_something_says_how_to_find_it(ask):
    for name, tool in OFFERED.items():
        if any("host" in action.takes for action in tool.actions.values()):
            assert not tool.target or tool.not_found, name
    # Docker never says that one of these is not found: the storage does.
    assert 'action "list" of `file`' in ask("file", action="contents", file="f00000000").content[0].text


def test_whatever_can_save_a_temporary_file_says_when_it_expires(advertised):
    from docker_mcp.objects.files import DestDir, Elsewhere, Saved

    saving = set()
    for name, tool in OFFERED.items():
        for action_name, action in tool.actions.items():
            if "dest_dir" not in action.takes:
                assert Saved not in _results(action), f"{name} {action_name}"
                continue
            # Without one it is temporary; where one has to be given, it never is.
            temporary = action.takes["dest_dir"].default is None
            assert action.takes["dest_dir"].annotation is (DestDir if temporary else Elsewhere)
            if temporary:
                assert Saved in _results(action)
                saving.add(name)
    assert saving
    for name in saving:
        assert (
            "deleted 24 hours after its last use"
            in advertised[name].input_schema["properties"]["dest_dir"]["description"]
        )


def _results(action):
    return typing.get_args(action.result) or (action.result,)


def _shapes(action):
    """The keys of each shape an action's result can have; one that takes a name or none has two."""
    return [typing.get_type_hints(shape) for shape in _results(action)]


def test_what_several_hosts_join_can_be_joined():
    for name, tool in OFFERED.items():
        for action_name, action in tool.actions.items():
            if not tool.joins(action_name):
                continue
            # The shape for one named object has no rows and is not joined.
            [kinds] = [shape for shape in _shapes(action) if action.rows in shape]
            for key in kinds.keys() - {"host", "next_cursor"}:
                assert (typing.get_origin(kinds[key]) or kinds[key]) in (int, list, dict), (name, key)
            if action.rows and tool.joins(action_name):
                [row] = typing.get_args(kinds[action.rows])
                assert "host" in typing.get_type_hints(row), f"{name} {action_name}: a row says which host it is from"


# Calls that go further than the examples: a container that is down, one that ended, and one that is there to remove.
_FURTHER = [
    ("container_write", "run", {"image": "app:1", "wait": True, "auto_remove": True}),
    ("container_write", "stop", {"container": "old"}),
    ("container_write", "start", {"container": "old"}),
    ("container_write", "kill", {"container": "web", "signal": "HUP"}),
    ("container", "list", {"fields": ["status"]}),
    ("container", "inspect", {"container": "old"}),
    ("container", "diagnose", {"container": "old"}),
]


@pytest.mark.parametrize(("tool", "action", "arguments"), ASKING + _FURTHER)
def test_a_call_reaches_no_host_but_the_one_it_names(configure_hosts, ask, monkeypatch, tool, action, arguments):
    """One part of it left to the default would read, or change, what has the same name on another machine."""
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    monkeypatch.setattr("docker_mcp.tools.containers._SETTLE_SECONDS", 0)
    old = made("old", "exited", "Exited (3) 2 days ago")
    old.attrs["State"] = {"Status": "exited", "ExitCode": 3, "StartedAt": "2026-01-02T03:00:00Z"}
    client, asked = Docker(made("web"), old), []
    client.found["web"].wait.return_value = {"StatusCode": 0}
    # So that what happened to it is asked for too, whatever is done.
    client.found["web"].attrs["RestartCount"] = 1

    def reached(host=None):
        asked.append(host)
        return client

    def events(**given):
        asked.append(given.get("host"))
        return []

    with docker_clients(side_effect=reached), patch("docker_mcp.backend.containers.system_events", side_effect=events):
        ask(tool, action=action, host="prod", **arguments)
    assert set(asked) == {"prod"}


def test_a_failed_command_is_an_error_not_a_result():
    for name, tool in OFFERED.items():
        for action_name, action in tool.actions.items():
            assert not any("returncode" in shape for shape in _shapes(action)), f"{name} {action_name}: raise instead"


# --- failures ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("failure", [DockerException("socket closed"), KeyError("Id")])
@pytest.mark.parametrize(("tool", "action", "arguments"), ASKING)
def test_a_failure_names_what_was_done_to_what_and_why(ask, caplog, failure, tool, action, arguments):
    with docker_clients(side_effect=failure), caplog.at_level(logging.ERROR):
        result = ask(tool, action=action, **arguments)
    text = result.content[0].text
    assert result.is_error
    target = arguments.get(OFFERED[tool].target)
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
    web.logs.side_effect = wrote(f"using {redacted}\nother\n".encode())
    daemon.found["web"] = web
    for action, arguments in EXAMPLES["container"].items():
        assert redacted not in ask("container", action=action, **arguments).content[0].text
    for form in ({"full": True}, {"fields": ["Config.Env"]}):
        text = ask("container", action="inspect", container="web", **form).content[0].text
        assert "[REDACTED:" in text
        assert redacted not in text
    found = ask("container", action="logs", container="web", match=redacted).structured_content
    assert (found["searched"], found["matched"]) == (2, 0)


def _answer(tool, **arguments):
    """The text of a result or of an error, without a client checking the schema again for each of many calls."""
    try:
        result = typing.cast(CallToolResult, asyncio.run(server.mcp.call_tool(tool, arguments)))
    except ToolError as exc:
        return str(exc)
    return json.dumps(result.structured_content, ensure_ascii=False)


def _texts_in(node):
    """Where each text in a document is, as a list of (holder, key)."""
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        if isinstance(value, str):
            yield node, key
        elif isinstance(value, dict | list):
            yield from _texts_in(value)


def _what_docker_sends_the_container_tool(docker_client, monkeypatch):
    """Every document and text the actions of `container` read, to be changed in place."""
    web = docker_client.found["web"]
    web.attrs |= {"Path": "sh", "Args": ["-c", "run"], "RestartCount": 1}
    web.attrs["Config"] |= {"Labels": {"team": "a"}, "Entrypoint": ["sh"], "Cmd": ["run"], "WorkingDir": "/w"}
    web.attrs["State"]["Error"] = "none"
    web.stats.return_value["name"] = "/web"
    attributes = {"name": "web", "exitCode": "1"}
    events = [{"time": 1767323045, "Action": "die", "Actor": {"ID": web.attrs["Id"], "Attributes": attributes}}]
    monkeypatch.setattr("docker_mcp.backend.containers.system_events", lambda **_: events)
    log = ["ready", "Error: boom"]
    web.logs.side_effect = lambda **asked: iter(
        [f"2026-01-02T03:04:05Z {line}\n".encode() for line in (log[:1] if asked["stdout"] else log[1:])]
    )
    inside = {"file": "app.conf", "text": "level = debug", "link": "app.conf"}

    def get_archive(path):
        file = (inside["file"], inside["text"])
        folder = (("etc", *DIR), (f"etc/{file[0]}", file[1]), ("etc/link", SYM, inside["link"]))
        return iter([tar(*([file] if path.endswith("/app.conf") else folder)).getvalue()]), {"linkTarget": ""}

    web.get_archive.side_effect = get_archive
    documents = [web.attrs, web.entry, web.stats.return_value, web.top.return_value, web.diff.return_value]
    return [*documents, events, log, inside]


def _what_docker_sends_container_write(docker_client, monkeypatch):
    """Every document and text the actions of `container_write` read, to be changed in place."""
    sent = _what_docker_sends_the_container_tool(docker_client, monkeypatch)
    web = docker_client.found["web"]
    web.wait.return_value = {"StatusCode": 0}
    image = web.commit.return_value.attrs
    wrote = ["ready", "careful"]
    docker_client.api.exec_start.side_effect = lambda *_, **__: iter(
        [(f"{wrote[0]}\n".encode(), None), (None, f"{wrote[1]}\n".encode())]
    )
    return [*sent, image, wrote]


def _what_is_in_a_stored_archive(docker_client, monkeypatch):
    """Everything an archive says that the actions on stored files read, saved again each time one is looked for."""
    sent = {"container": "web", "inside": "/etc", "file": "app.conf", "text": "level = debug", "link": "app.conf"}

    def saved(kept, _=None):
        links = (("etc/link", SYM, sent["link"]), ("etc/out", SYM, f"/usr/{sent['link']}"))
        archive = tar(("etc", *DIR), (f"etc/{sent['file']}", sent["text"]), *links)
        return keep(archive, kept, container=sent["container"], inside=sent["inside"])

    monkeypatch.setattr(_storage.Storage, "find", saved)
    monkeypatch.setattr(_storage.Storage, "all", lambda kept: [saved(kept)])
    return [sent]


def _what_a_wait_reads(docker_client, monkeypatch):
    """What `wait` of `job` says of a container, looked at once."""
    web = docker_client.found["web"]
    web.wait.return_value = {"StatusCode": 0, "Error": {"Message": "none"}}
    return [web.attrs, web.wait.return_value]


SENT = {
    "container": _what_docker_sends_the_container_tool,
    "container_write": _what_docker_sends_container_write,
    "file": _what_is_in_a_stored_archive,
    "file_write": _what_is_in_a_stored_archive,
    "job": _what_a_wait_reads,
    "job_write": lambda *_: [],
}
# The forms of a result that show more than its default does.
MORE = [{}, {"full": True}, {"timestamps": True}, {"fields": ["Config", "State", "Args"]}]


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_a_secret_is_replaced_as_it_arrives_wherever_docker_sends_it(
    daemon,  # noqa: F811
    redacted,
    monkeypatch,
    tmp_path,
    tool,
    action,
    arguments,
):
    """With the last pass switched off, so nothing covers for a read that skipped `redact_arrival`.

    That pass sees a result after it has been cut, quoted and split, when a credential in pieces is no longer
    recognised.  So the planted one is placed where a cut would divide it, and holds a quote.
    """
    monkeypatch.setattr(wire, "redact_answer", lambda operation, answer, host: answer)
    head, tail = "pl4nted-'", "k9Vw3" * 3
    wire.REDACTOR.remember(head + tail, "default")
    documents = SENT[tool](daemon, monkeypatch)
    takes = OFFERED[tool].actions[action].accepts
    calls = [arguments | more for more in MORE if more.keys() <= takes]
    shown = 0
    for holder, key in [place for document in documents for place in _texts_in(document)]:
        kept = holder[key]
        for planted in (head + tail, "x" * 490 + head + tail):
            holder[key] = planted
            for call in calls:
                text = _answer(tool, action=action, **with_new_places(call, tmp_path))
                assert "pl4nted" not in text and "k9Vw3" not in text, (key, call)
                shown += "[REDACTED:" in text
        holder[key] = kept
    # A deletion says only the reference, which is the server's own.
    # And what is said of a job was redacted as it was learnt, by the action that it is of.
    silent = tool in ("job", "job_write") or (tool, action) == ("file_write", "delete")
    assert shown or silent, "nothing planted reached a result, so this showed nothing"


@pytest.mark.parametrize(("tool", "action", "arguments"), CALLS)
def test_whatever_docker_leaves_empty_the_result_has_its_shape(
    daemon,  # noqa: F811
    monkeypatch,
    tmp_path,
    tool,
    action,
    arguments,
):
    # An empty value is dropped from a result, so a key that can be empty must not be one its shape requires.
    for holder, key in [place for sent in SENT[tool](daemon, monkeypatch) for place in _texts_in(sent)]:
        if str(key).casefold() == "id" or key == "Name":
            continue  # which Docker always gives
        kept, holder[key] = holder[key], ""
        assert "does not have the shape" not in _answer(tool, action=action, **with_new_places(arguments, tmp_path)), (
            key
        )
        holder[key] = kept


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
    web.logs.side_effect = wrote("\n".join(stamp.format(n) + line for n, line in enumerate(log)).encode())
    calls = [("inspect", {}), ("inspect", {"fields": ["command", "Args.3", "Args.5"]}), ("logs", {}), ("diagnose", {})]
    for action, more in calls:
        text = ask("container", action=action, container="web", **more).content[0].text
        for leaked in (redacted[:8], "hunter2", "sasecret", "ze77", "first line", "second line"):
            assert leaked not in text, (action, leaked)
    lines = ask("container", action="logs", container="web", timestamps=True).structured_content["lines"]
    # The lines the secret ran over are one, at the time of its first, and those around keep their own times.
    assert [line[:20] for line in lines] == [stamp.format(n).strip() for n in (0, 1, 2, 4)]
    assert lines[-1].endswith(" after")


def test_a_quoted_password_in_a_command_does_not_hide_every_quote_mark_after_it(daemon, ask, redacted):  # noqa: F811
    web = daemon.found["web"]
    web.attrs |= {"Path": "sh", "Args": ["-c", "app --password 'hunter2'; sleep 1"]}
    web.logs.side_effect = wrote(b'he said " and left\n')
    assert "[REDACTED:" in ask("container", action="inspect", container="web").content[0].text
    assert ask("container", action="logs", container="web").structured_content["lines"] == ['he said " and left']


def test_an_empty_log_on_a_redacted_host_is_an_answer(daemon, ask, redacted):  # noqa: F811
    daemon.found["web"].logs.side_effect = wrote()
    assert ask("container", action="logs", container="web").structured_content == {"lines": [], "whole_log": True}


@pytest.mark.parametrize(("tool", "action", "arguments"), ASKING)
def test_a_failures_text_is_redacted(ask, redacted, tool, action, arguments):
    with docker_clients(side_effect=DockerException(f"bad {redacted}")):
        text = ask(tool, action=action, **arguments).content[0].text
    assert "bad [REDACTED:" in text


def test_a_value_learnt_after_a_page_was_kept_is_hidden_on_the_next(daemon, ask, redacted):  # noqa: F811
    later = "l4ter-" + "w8Xp2" * 3
    daemon.found["web"].logs.side_effect = wrote(f"old {later}\nnew\n".encode())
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
        client.found["web"].logs.side_effect = wrote(f"using {redacted}\n".encode())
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


def test_read_only_mode_offers_exactly_the_tools_that_change_nothing():
    code = (
        "import asyncio, docker_mcp; from docker_mcp.server import mcp\n"
        "print(*sorted(tool.name for tool in asyncio.run(mcp.list_tools())))"
    )
    offered = set(_child(code, DOCKER_MCP_SERVER_READONLY="1").split())
    reading = {name for name in OFFERED if OFFERED[name].effect is Effect.READ_ONLY}
    assert offered == reading


def test_a_tools_name_says_whether_it_changes_things():
    for name, tool in OFFERED.items():
        assert name.endswith("_write") is (tool.effect is not Effect.READ_ONLY), name


def test_a_client_is_told_which_tools_only_read(advertised):
    for name in OFFERED:
        reads = OFFERED[name].effect is Effect.READ_ONLY
        assert advertised[name].annotations.read_only_hint is reads


def test_with_several_hosts_the_schema_names_them_and_only_a_reading_tool_takes_a_list():
    code = (
        "import asyncio, json, docker_mcp; from docker_mcp.server import mcp\n"
        "tools = asyncio.run(mcp.list_tools())\n"
        "print(json.dumps({tool.name: tool.input_schema['properties'].get('host') for tool in tools}))"
    )
    for name, host in json.loads(_child(code, DOCKER_MCP_SERVER_HOSTS="a=ssh://a, b=ssh://b")).items():
        if host is None:
            assert not OFFERED[name].takes_host
            continue
        if not OFFERED[name].several_hosts:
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
