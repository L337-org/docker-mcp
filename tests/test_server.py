import ast
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import docker.errors
import httpx
import paramiko
import pytest

import docker_mcp._hosts as _hosts
from docker_mcp._hosts import parse_registry
from docker_mcp._operations import CONNECTION_CONTROL, OPERATIONS, Effect
from docker_mcp.server import (
    _SCHEMA_NAME_MAPS,
    ALWAYS_ON_DOMAINS,
    _domain_enabled,
    _parse_domains,
    _prompt_registry,
    _slim_schema,
    _tool_registry,
    build_instructions,
    mcp,
)
from tests.stand_in import TOOLS as STAND_INS

# Every tool there is in this process: one for each back-end operation, and those the server offers.
_ALL_TOOLS = set(_tool_registry)
_OFFERED = _ALL_TOOLS - set(STAND_INS)


def _set_multi_host(monkeypatch, spec="local=auto, prod=ssh://h(ro)"):
    """Pin a deterministic 2-host registry so the host machinery sees multi-host mode."""
    monkeypatch.setattr(_hosts, "resolve_auto", lambda: "unix:///auto.sock")
    monkeypatch.setattr(_hosts, "resolve_local", lambda: "unix:///local.sock")
    monkeypatch.setattr(_hosts, "_registry", parse_registry(spec))


_VARS_TOOLS = {"compose_up", "compose_run", "compose_build", "stack_deploy", "buildx_build", "buildx_bake"}


def _tools_taking_vars_in_child(env_vars: list[str]) -> set[str]:
    code = (
        "import asyncio, docker_mcp, tests.stand_in; from docker_mcp.server import mcp; "
        "print(','.join(t.name for t in asyncio.run(mcp.list_tools())"
        " if 'vars' in t.input_schema.get('properties', {})))"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code], capture_output=True, text=True, env=_env_with(env_vars), check=True
    )
    return set(filter(None, result.stdout.strip().split(",")))


@pytest.mark.parametrize(
    ("document", "start", "end"),
    [
        ("README.md", "- **Credentials for the CLI-backed tools", "take `vars`"),
        ("architecture/cli-shell-out.md", "## Values in the CLI's environment", "(Compose substitution"),
    ],
)
def test_the_docs_name_exactly_the_tools_that_take_vars(document, start, end):
    # The prose lists the set rather than describing it, so it is held to `_VARS_TOOLS` here.
    text = (Path(__file__).parent.parent / document).read_text(encoding="utf-8")
    passage = text.split(start, 1)[1].split(end, 1)[0]
    assert set(re.findall(r"`([a-z_]+)`", passage)) & set(OPERATIONS) == _VARS_TOOLS


def test_vars_is_offered_by_exactly_the_cli_tools_that_take_a_credential_and_never_under_readonly():
    # `vars` puts values in the docker CLI's environment for the tools that turn a compose or bake file
    # into containers or images. Each of them is a write, so READONLY drops every one; a read-only
    # tool gaining `vars` would survive READONLY and fail here.
    assert _tools_taking_vars_in_child([]) == _VARS_TOOLS
    assert _tools_taking_vars_in_child(["DOCKER_MCP_SERVER_READONLY=1"]) == set()


def test_the_file_tools_are_exactly_the_operations_that_write_to_a_place_they_are_given():
    from docker_mcp.redaction import wire

    given_a_place = {
        record.tool.operation(name)
        for record in _tool_registry.values()
        for name, action in record.tool.actions.items()
        if {"dest_dir", "dest_path"} & set(action.takes)
    }
    assert set(wire.FILE_TOOLS) == given_a_place


def _registered_tools() -> dict:
    return mcp._tool_manager._tools


def _registered_prompts() -> dict:
    return mcp._prompt_manager._prompts


# ---------- what is offered ----------


def test_the_server_offers_these_tools_and_no_prompts_or_resources():
    """In a child without the stand-in, so this is the surface a client gets."""
    code = (
        "import asyncio, docker_mcp; from docker_mcp.server import mcp\n"
        "print([tool.name for tool in asyncio.run(mcp.list_tools())])\n"
        "for kind in (mcp.list_prompts, mcp.list_resources, mcp.list_resource_templates):\n"
        "    print(len(asyncio.run(kind())))\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code], capture_output=True, text=True, env=_env_with([]), check=True
    )
    assert result.stdout.splitlines() == [
        "['container', 'container_write', 'file', 'file_write', 'job', 'job_write']",
        "0",
        "0",
        "0",
    ]


def test_every_tool_is_registered_by_default():
    assert set(_registered_tools()) == _ALL_TOOLS


# ---------- annotations ----------


def test_registered_tools_carry_annotations_matching_what_they_do():
    for name, registered in _registered_tools().items():
        ann = registered.annotations
        assert ann is not None, f"{name} has no ToolAnnotations"
        effect = _tool_registry[name].tool.effect
        assert ann.read_only_hint is (effect is Effect.READ_ONLY), name
        # The protocol has false mean "only additive updates", which is said of no tool that changes things.
        assert ann.destructive_hint is not ann.read_only_hint, name
        assert ann.destructive_hint or not name.endswith("_write"), name


def test_registered_tools_carry_a_title_distinct_from_their_name():
    # Directory review (e.g. the Claude Connectors Directory) reads `title` mechanically, independent
    # of description quality — a tool missing one fails review however good its docstring is.
    for name, registered in _registered_tools().items():
        ann = registered.annotations
        assert ann is not None and ann.title, f"{name} has no title annotation"
        assert ann.title != name, f"{name}'s title is just its own name, not a human-readable label"


# ---------- domain switch (DOCKER_MCP_SERVER_DISABLE) ----------


def test_parse_domains_splits_normalizes_and_drops_blanks():
    assert _parse_domains("swarm, Plugins ,, SCOUT") == frozenset({"swarm", "plugins", "scout"})
    assert _parse_domains(None) == frozenset()
    assert _parse_domains("") == frozenset()


def test_domain_enabled_respects_disabled_set():
    assert _domain_enabled("compose", frozenset()) is True
    assert _domain_enabled("swarm", frozenset({"swarm", "plugins"})) is False
    assert _domain_enabled("compose", frozenset({"swarm"})) is True


def test_a_tools_domain_is_the_module_its_actions_are_in():
    assert _tool_registry["container"].domain == "containers"
    assert _tool_registry["container_list"].domain == "containers"
    assert _tool_registry["compose_up"].domain == "compose"


# ---------- end-to-end registration under the env switches (separate processes) ----------


def _registered_names(env_vars: list[str]) -> set[str]:
    """Import the package in a child process with the given env assignments; return the tool names."""
    code = "import tests.stand_in; from docker_mcp.server import mcp; print('\\n'.join(mcp._tool_manager._tools))"
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_env_with(env_vars),
        check=True,
    )
    return {line for line in result.stdout.splitlines() if line}


def _env_with(assignments: list[str]) -> dict:
    import os

    env = dict(os.environ)
    # Clear every switch first so the parent environment can't leak into the child.
    for switch in ("READONLY", "NO_DESTRUCTIVE", "DISABLE"):
        env.pop(f"DOCKER_MCP_SERVER_{switch}", None)
    for assignment in assignments:
        key, _, value = assignment.partition("=")
        env[key] = value
    return env


def test_some_domains_cannot_be_disabled_and_the_instructions_say_something_is_wrong():
    assert {"system", "containers", "jobs"} == ALWAYS_ON_DOMAINS
    env = ["DOCKER_MCP_SERVER_DISABLE=System,Containers,jobs,scout"]
    names = _registered_names(env)
    assert _names_by_domain("system", "containers", "jobs") <= names
    assert not _names_by_domain("scout") & names
    assert "configuration has warnings" in _live_instructions(env)


def _names_by_effect(*effects: Effect) -> set[str]:
    return {name for name, record in _tool_registry.items() if record.tool.effect in effects}


def test_a_switch_leaves_out_an_action_but_a_read_only_server_the_whole_tool():
    code = (
        "import docker_mcp\n"
        "from docker_mcp import server\n"
        "from docker_mcp._actions import Tool, action\n"
        "from docker_mcp._output import Result\n"
        "@action()\n"
        "def _do(host: str | None) -> Result:\n"
        "    return Result()\n"
        "server.register(Tool('swarm_write', '', '', {'leave': _do, 'init': _do, 'join_tokens': _do}))\n"
        "tool = server.mcp._tool_manager.get_tool('swarm_write')\n"
        "print(tool and tool.parameters['properties']['action']['enum'], tool and tool.annotations.destructive_hint)\n"
    )

    def offered(*env_vars):
        result = subprocess.run(  # noqa: S603 - fixed argv, sys.executable, no shell; trusted test input
            [sys.executable, "-c", code], capture_output=True, text=True, env=_env_with(list(env_vars)), check=True
        )
        return result.stdout.strip()

    assert offered() == "['leave', 'init', 'join_tokens'] True"
    assert offered("DOCKER_MCP_SERVER_NO_DESTRUCTIVE=1") == "['init', 'join_tokens'] True"
    # Its join tokens are only read, but are secrets, so they go with the tool.
    assert offered("DOCKER_MCP_SERVER_READONLY=1") == "None None"


def test_readonly_env_registers_exactly_the_read_only_tools():
    # Exact set comparison, not a count: registering the right number of wrong tools must fail.
    assert _registered_names(["DOCKER_MCP_SERVER_READONLY=1"]) == _names_by_effect(Effect.READ_ONLY)


def test_no_destructive_env_registers_exactly_the_non_destructive_tools():
    # A tool with some destructive actions stays, without them.
    expected = {
        name
        for name, record in _tool_registry.items()
        if any(OPERATIONS[record.tool.operation(action)] is not Effect.DESTRUCTIVE for action in record.tool.actions)
    }
    assert _registered_names(["DOCKER_MCP_SERVER_NO_DESTRUCTIVE=1"]) == expected


@pytest.mark.parametrize("switch", [None, "DOCKER_MCP_SERVER_READONLY=1", "DOCKER_MCP_SERVER_NO_DESTRUCTIVE=1"])
def test_a_description_names_no_tool_that_is_left_out(switch):
    described = _descriptions([switch] if switch else [])
    named = {name for text in described.values() for name in _ALL_TOOLS if f"`{name}`" in text}
    assert named <= described.keys()
    assert ("container_write" in named) == (switch != "DOCKER_MCP_SERVER_READONLY=1")


def test_a_description_names_no_tool_of_a_domain_that_is_off():
    described = _descriptions(["DOCKER_MCP_SERVER_DISABLE=files"])
    off = _names_by_domain("files")
    assert off and not off & described.keys()
    # What `download` gives is called `file` too, whether or not there is a tool of that name.
    text = "\n".join(described.values()).replace("give a `file` to pass on", "")
    assert [name for name in off if f"`{name}`" in text] == []


def _descriptions(env_vars: list[str]) -> dict[str, str]:
    code = (
        "import json, docker_mcp\n"
        "from docker_mcp import server\n"
        "print(json.dumps({tool.name: tool.description for tool in server.mcp._tool_manager.list_tools()}))\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_env_with(env_vars),
        check=True,
    )
    return json.loads(result.stdout)


def test_default_env_registers_all_tools():
    assert _registered_names([]) == _ALL_TOOLS


def test_both_switches_set_readonly_wins_end_to_end():
    names = _registered_names(["DOCKER_MCP_SERVER_READONLY=1", "DOCKER_MCP_SERVER_NO_DESTRUCTIVE=1"])
    assert names == _names_by_effect(Effect.READ_ONLY)


def test_truthy_spelling_accepted_end_to_end():
    # The switches accept "true"/"yes"/"on" spellings, not just "1".
    assert _registered_names(["DOCKER_MCP_SERVER_READONLY=true"]) == _names_by_effect(Effect.READ_ONLY)


def _names_by_domain(*domains: str) -> set[str]:
    wanted = set(domains)
    return {name for name, record in _tool_registry.items() if record.domain in wanted}


def test_disable_env_drops_whole_domains_end_to_end():
    # Disabling swarm + plugins removes exactly those domains' tools and nothing else.
    dropped = _names_by_domain("swarm", "plugins")
    assert dropped, "fixture sanity: expected swarm/plugins tools to exist"
    names = _registered_names(["DOCKER_MCP_SERVER_DISABLE=swarm,plugins"])
    assert names == _ALL_TOOLS - dropped


def test_disable_env_normalizes_whitespace_and_case_end_to_end():
    names = _registered_names(["DOCKER_MCP_SERVER_DISABLE= Compose , SCOUT "])
    assert names == _ALL_TOOLS - _names_by_domain("compose", "scout")


def test_disable_env_combines_with_readonly_end_to_end():
    # The domain switch and the category switch stack: read-only AND not in a disabled domain.
    names = _registered_names(["DOCKER_MCP_SERVER_READONLY=1", "DOCKER_MCP_SERVER_DISABLE=registry"])
    expected = _names_by_effect(Effect.READ_ONLY) - _names_by_domain("registry")
    assert names == expected


def test_unknown_disabled_domain_is_a_no_op_end_to_end():
    # A typo'd domain disables nothing; disable_switch_warnings() reports it.
    assert _registered_names(["DOCKER_MCP_SERVER_DISABLE=swrm"]) == _ALL_TOOLS


# ---------- instructions router stays in sync with the registered surface ----------


def test_instructions_emit_a_line_only_for_present_domains():
    text = build_instructions(registered_domains={"containers", "images"})
    assert "- containers -" in text
    assert "- images -" in text
    # A domain that didn't register must not be advertised — the whole point of building it dynamically.
    assert "- swarm -" not in text
    assert "- compose -" not in text


def test_instructions_drop_cli_and_swarm_guidance_when_those_domains_are_absent():
    # No CLI-backed or swarm domains present -> neither the caveat nor the per-domain markers appear.
    text = build_instructions(registered_domains={"containers", "networks"})
    assert "CLI-backed" not in text
    assert "manager node only" not in text
    # The manager-node requirement rides on each swarm domain's own blurb rather than a group caveat,
    # so it appears exactly where a domain that needs it registered — and nowhere else.
    swarm = build_instructions(registered_domains={"secrets", "containers"})
    assert "manager node only" in swarm
    assert "Picking the right tool:" not in swarm, "a caveat would repeat what the domain's own line says"
    # The caveat no longer re-lists the CLI domains: each one is already marked in its own blurb.
    text = build_instructions(registered_domains={"compose", "buildx"})
    assert "CLI-backed domains (marked above)" in text
    assert "scout" not in text


def test_instructions_put_the_domains_first_and_the_caveats_last():
    """Ordered by what is worst to lose, because a client may cut the text short without saying so.

    The domain words are what a tool search needs, so they lead, and the caveats come last.
    """
    text = build_instructions()
    domains = text.index("Domains (and the words that find them):")
    caveats = text.index("Picking the right tool:")
    assert domains < caveats


def test_multi_host_caveat_leads_the_caveats_end_to_end():
    # A call landing on the wrong daemon is the most consequential thing a caveat warns about, so it
    # comes before the CLI fallback and the payload-size advice.
    text = _live_instructions(["DOCKER_MCP_SERVER_HOSTS=local=ssh://a, prod=ssh://b(ro)"])
    assert text.index("Multiple hosts are configured") < text.index("CLI-backed domains (marked above)")


def test_instructions_fit_claude_codes_cut_off_at_their_longest_end_to_end():
    """Every domain, every caveat and three hosts still fit in what Claude Code shows the agent.

    A router that grows past `INSTRUCTIONS_CHAR_LIMIT` loses its tail silently in the client that
    applies it, so the limit is checked here rather than discovered there. Three hosts with realistic
    labels and endpoints stand in for "several": the host caveat is the only part whose length the
    operator controls, and the ordering test above is what limits the damage beyond that.
    """
    from docker_mcp.server import INSTRUCTIONS_CHAR_LIMIT

    text = _live_instructions(
        [
            "DOCKER_MCP_SERVER_HOSTS=local=unix:///var/run/docker.sock, "
            "staging=ssh://deploy@staging.example.org(ro), production=ssh://deploy@production.example.org(nd,redact)",
            # A misconfigured switch adds its pointer line; the operator's names must not lengthen it.
            "DOCKER_MCP_SERVER_DISABLE=system," + ",".join(f"unknown-{i}-{'x' * 40}" for i in range(5)),
        ]
    ).rstrip("\n")
    assert "Multiple hosts are configured" in text, "the longest rendering must include the host caveat"
    assert "[REDACTED:...]" in text, "the longest rendering must include the redaction caveat"
    assert "configuration has warnings" in text, "the longest rendering must include the warning"
    units = len(text.encode("utf-16-le")) // 2
    assert units <= INSTRUCTIONS_CHAR_LIMIT, f"instructions are {units} UTF-16 units, over {INSTRUCTIONS_CHAR_LIMIT}"


def test_router_names_the_jobs_that_have_no_tool_of_their_own():
    """A job folded into another tool is findable only if the router says where it went.

    The tool names alone point elsewhere: nothing called `service_ps` suggests every task in the
    swarm, and nothing called `plugin_install` suggests a privileges preview. A lazy-loading client
    sees these blurbs before any description, so each job is named under the domain that does it.
    """
    lines = {line.split(" - ", 1)[0][2:]: line for line in build_instructions().splitlines() if line.startswith("- ")}
    assert "every task" in lines["services"] or "all in the swarm" in lines["services"]
    assert "one task" in lines["services"]
    assert "privileges" in lines["plugins"]
    assert "build cache prune" in lines["buildx"]


def test_instructions_mention_the_remote_exec_fallback_only_for_domains_that_have_it():
    """
    The fallback changes which host a call runs on - its credentials, its filesystem - so it belongs in
    the always-in-context router. `context` is the one CLI-backed domain without it (its tools manage
    *this* host's context registry), so a surface of only `context` must not advertise it.
    """
    text = build_instructions(registered_domains={"compose", "context"})
    assert "Applies to compose;" in text
    several = build_instructions(registered_domains={"compose", "buildx", "context"})
    assert "Applies to compose, buildx;" in several
    # The condition is both halves — the CLI/plugin missing *and* an ssh:// target — because a client
    # reading only the router would otherwise expect every ssh:// call to execute remotely.
    assert "With it or a needed plugin missing locally" in text
    # The blanket "those calls raise" is gone where a fallback exists — it contradicted the sentence
    # after it — and the domain without one is named instead.
    assert "those calls raise" not in text
    assert "no fallback for context." in text
    assert "an `ssh://` host runs it itself" in text
    assert "a usable local CLI always wins" in text
    assert "Applies to context" not in text  # named only where the fallback exists

    context_only = build_instructions(registered_domains={"context", "containers"})
    assert "CLI-backed domains (marked above)" in context_only
    assert "- context - docker CLI contexts; CLI-backed" in context_only, "the blurb carries the marking"
    assert "ssh://" not in context_only


def _calls_function(source: str, name: str) -> bool:
    """
    Whether `source` contains a real call to `name`, by AST rather than substring.

    A substring search would count a mention in a docstring or comment - and modules legitimately
    document helpers they do not call - so the scan below looks for actual `Call` nodes, matching both
    the bare `name(...)` and the `module.name(...)` attribute form.

    Args:
        source: Python source text
        name: the function name to look for

    Returns:
        bool: True if the source calls it
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if called == name:
                return True
    return False


def _tool_modules_calling(name: str) -> set[str]:
    """Leaf tool-module names whose source actually calls `name` (private `_*` helpers excluded)."""
    import pkgutil

    import docker_mcp.backend as tools_package

    root = Path(tools_package.__path__[0])
    found = set()
    for module in pkgutil.iter_modules(tools_package.__path__):
        path = root / f"{module.name}.py"
        # Skip subpackages and anything without a plain module file; `_cli.py` and friends define the
        # helpers rather than consuming them and are not domains.
        if module.ispkg or not path.is_file() or module.name.startswith("_"):
            continue
        if _calls_function(path.read_text(encoding="utf-8"), name):
            found.add(module.name)
    return found


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("should_remote_exec(host, plugin='compose')", True),
        ("_cli.should_remote_exec(host)", True),
        ('"""Docs mentioning should_remote_exec(host) without calling it."""', False),
        ("# see should_remote_exec(host) in _cli.py" + chr(10) + "x = 1", False),
        ("x = should_remote_exec", False),  # referenced, not called
    ],
)
def test_the_call_scan_distinguishes_calls_from_mentions(source, expected):
    """The guard below is only as good as this scan: a docstring mention must not count as wiring."""
    assert _calls_function(source, "should_remote_exec") is expected


def test_remote_exec_domains_match_the_modules_that_implement_the_fallback():
    """
    `_REMOTE_EXEC_DOMAINS` drives what the router advertises, and it is hand-maintained - so a domain
    that wires the fallback without being added here would run remotely while the router still promised
    a hard failure. Derived from the modules that actually call `should_remote_exec`, so the tuple cannot
    drift from the code either way.
    """
    from docker_mcp.server import _REMOTE_EXEC_DOMAINS

    implementing = _tool_modules_calling("should_remote_exec")
    assert implementing == set(_REMOTE_EXEC_DOMAINS), (
        f"modules calling should_remote_exec: {sorted(implementing)}; "
        f"_REMOTE_EXEC_DOMAINS: {sorted(_REMOTE_EXEC_DOMAINS)} - the router advertises the latter"
    )


def test_instructions_default_to_the_live_registered_surface():
    # No argument -> reads _tool_registry; with everything registered, every domain blurb appears.
    text = build_instructions()
    present = {record.domain for record in _tool_registry.values() if record.registered}
    for domain in present:
        assert f"- {domain} -" in text


def _live_instructions(env_vars: list[str]) -> str:
    """Import the package in a child process with the given env and return the server's `instructions`
    string the client would actually receive (built by finalize_instructions() at import)."""
    code = "import docker_mcp, tests.stand_in; print(docker_mcp.mcp.instructions)"
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_env_with(env_vars),
        check=True,
    )
    return result.stdout


def _router_domain_lines(instructions: str) -> set[str]:
    """The domains listed in the router's 'Domains' block. Scoped to that block so the caveat bullets -
    which also start with '- ' and contain an em-dash (e.g. the `*_to_file` line) - aren't mistaken for
    domain lines."""
    lines = instructions.splitlines()
    start = lines.index("Domains (and the words that find them):") + 1
    domains = set()
    for line in lines[start:]:
        if not line.strip():
            break
        domains.add(line[2:].split(" - ", 1)[0])
    return domains


def test_live_instructions_exclude_a_disabled_domain_end_to_end():
    # finalize_instructions() runs at package import, so a disabled domain must be gone from the string
    # the client actually receives — not just from the registered tool set.
    text = _live_instructions(["DOCKER_MCP_SERVER_DISABLE=swarm,services,nodes,secrets,configs"])
    assert "- swarm -" not in text
    assert "- services -" not in text
    assert "manager node only" not in text  # the fact rides on the domain blurbs, which are gone too
    assert "- containers -" in text  # untouched domains survive


def test_router_domain_lines_track_registered_domains_under_every_switch():
    # The invariant that makes the router safe for lazy-loading clients: it advertises a domain iff that
    # domain actually has a registered tool — under READONLY and NO_DESTRUCTIVE too, not just DISABLE.
    # (No domain loses *all* its tools to the category switches today — every domain keeps a read-only and
    # a non-destructive tool — so this proves the router doesn't wrongly drop a still-present domain.)
    for env in (
        [],
        ["DOCKER_MCP_SERVER_READONLY=1"],
        ["DOCKER_MCP_SERVER_NO_DESTRUCTIVE=1"],
        ["DOCKER_MCP_SERVER_DISABLE=swarm,scout"],
        ["DOCKER_MCP_SERVER_READONLY=1", "DOCKER_MCP_SERVER_DISABLE=registry"],
    ):
        expected = {_tool_registry[name].domain for name in _registered_names(env)}
        assert _router_domain_lines(_live_instructions(env)) == expected, env


# ---------- typed parameter schemas ----------


def test_node_update_advertises_its_closed_values_and_refuses_unknown_keys():
    # What a client is shown, from list_tools: the enums and additionalProperties: false are what let a model
    # get the call right first time. Validation refusing a bad call is tested separately in test_nodes.
    tool = {t.name: t for t in asyncio.run(mcp.list_tools())}["node_update"]
    advertised = json.loads(tool.model_dump_json(by_alias=True, exclude_none=True))["inputSchema"]
    updates = advertised["$defs"]["NodeSpecUpdates"]
    assert updates["additionalProperties"] is False
    assert set(updates["properties"]) == {"Availability", "Role", "Name", "Labels", "RemoveLabels"}
    assert set(updates["properties"]["Availability"]["enum"]) == {"active", "pause", "drain"}
    assert set(updates["properties"]["Role"]["enum"]) == {"worker", "manager"}


def _key_anywhere(node, target: str, *, match=lambda v: True) -> bool:
    # Mirror _slim_schema's traversal: a schema keyword used as a *property name* inside a name-map
    # (e.g. a param literally named "title"/"anyOf") is a name, not an annotation, so don't count it.
    if isinstance(node, dict):
        if target in node and match(node[target]):
            return True
        for key, value in node.items():
            if key in _SCHEMA_NAME_MAPS and isinstance(value, dict):
                if any(_key_anywhere(sub, target, match=match) for sub in value.values()):
                    return True
            elif _key_anywhere(value, target, match=match):
                return True
        return False
    if isinstance(node, list):
        return any(_key_anywhere(item, target, match=match) for item in node)
    return False


# Parameters whose legal values are a genuinely closed set, each verified against a primary source
# (the subcommand's own `--help`, or docker-py's documented value list) rather than inferred. Keyed
# tool -> param -> expected enum. Guards against a Literal being loosened back to a bare `str`,
# which would silently restore the failure modes below.
_EXPECTED_ENUMS = {
    "compose_config": {"format": ["yaml", "json"]},
    "compose_up": {"pull": ["always", "missing", "never"]},
    "network_create": {"scope": ["local", "global", "swarm"]},
    "network_inspect": {"scope": ["local", "global", "swarm"]},
    "stack_deploy": {"resolve_image": ["always", "changed", "never"]},
    "scout_cves": {"only_severity": ["critical", "high", "medium", "low", "unspecified"]},
    "scout_compare": {"only_severity": ["critical", "high", "medium", "low", "unspecified"]},
}


def test_closed_value_sets_are_advertised_as_enums():
    # Two of these convert a *silent wrong answer* into a validation error, which is why they are
    # asserted rather than left to the docstring: `docker scout cves --only-severity CRITICAL`
    # exits 0 reporting "No vulnerable packages detected" on an image whose lowercase `critical`
    # run reports three, and the daemon records an unrecognised `--scope` verbatim on the network.
    tools = _registered_tools()
    for tool_name, params in _EXPECTED_ENUMS.items():
        assert tool_name in tools, f"{tool_name} is not registered"
        properties = tools[tool_name].parameters["properties"]
        for param, expected in params.items():
            assert param in properties, f"{tool_name}.{param} missing from the advertised schema"
            schema = properties[param]
            # A list-valued param carries its enum on `items`; a scalar carries it directly.
            found = schema.get("enum") or schema.get("items", {}).get("enum")
            assert found is not None, f"{tool_name}.{param} advertises no enum, expected {expected!r}"
            # Compared as a sorted multiset: order carries no meaning in JSON Schema, so pinning
            # pydantic's emission order would assert an implementation detail. Sorting still catches
            # a missing, extra or duplicated value, which is the whole promise here.
            assert sorted(found) == sorted(expected), (
                f"{tool_name}.{param} advertises enum {found!r}, expected {expected!r}"
            )


def test_no_registered_tool_schema_carries_title_annotations():
    # pydantic stamps an information-free `title` on every property/$def and the top-level schema;
    # _slim_schema drops them (~10% of the advertised tool surface). Assert none survive.
    offenders = [name for name, t in _registered_tools().items() if _key_anywhere(t.parameters, "title")]
    assert not offenders, f"tools still advertising `title` annotations: {offenders}"


def test_no_registered_tool_schema_carries_nullable_anyof_or_redundant_additional_properties():
    # _slim_schema drops the `{"type": "null"}` branch of nullable anyOf and the default-valued
    # `additionalProperties: true`. Assert neither pattern survives on any registered tool.
    null_offenders = [
        name
        for name, t in _registered_tools().items()
        if _key_anywhere(t.parameters, "anyOf", match=lambda v: {"type": "null"} in v)
    ]
    assert not null_offenders, f"tools still advertising nullable anyOf: {null_offenders}"
    ap_offenders = [
        name
        for name, t in _registered_tools().items()
        if _key_anywhere(t.parameters, "additionalProperties", match=lambda v: v is True)
    ]
    assert not ap_offenders, f"tools still advertising `additionalProperties: true`: {ap_offenders}"


def test_no_registered_tool_schema_carries_a_default_of_null():
    offenders = [
        name
        for name, tool in _registered_tools().items()
        for schema in (tool.parameters, tool.output_schema)
        if _key_anywhere(schema, "default", match=lambda value: value is None)
    ]
    assert not offenders, f"tools still advertising `default: null`: {offenders}"


def test_slim_schema_keeps_a_default_that_says_something():
    schema = {"properties": {"default": {"type": "string", "default": None}, "all": {"default": False}}}
    _slim_schema(schema)
    assert schema == {"properties": {"default": {"type": "string"}, "all": {"default": False}}}


def test_slim_schema_preserves_a_param_named_title():
    # Defensive: a parameter (or $def) literally named "title" is a name, not an annotation —
    # its schema's own title is dropped, but the property key itself is preserved.
    schema = {
        "title": "DropMe",
        "type": "object",
        "properties": {
            "title": {"title": "Drop This Too", "type": "string"},
            "count": {"title": "Count", "type": "integer"},
        },
    }
    _slim_schema(schema)
    assert "title" not in schema  # top-level annotation gone
    assert set(schema["properties"]) == {"title", "count"}  # the param NAMED title survives
    assert "title" not in schema["properties"]["title"]  # its own annotation is gone
    assert schema["properties"]["title"]["type"] == "string"  # type preserved


def test_slim_schema_collapses_nullable_anyof_hoisting_the_non_null_branch():
    schema = {
        "type": "object",
        "properties": {
            "name": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            "tags": {
                "anyOf": [{"type": "object", "additionalProperties": True}, {"type": "null"}],
                "default": None,
            },
        },
    }
    _slim_schema(schema)
    name = schema["properties"]["name"]
    assert "anyOf" not in name and name["type"] == "string" and "default" not in name
    tags = schema["properties"]["tags"]
    # Hoisted object branch keeps its type; its redundant additionalProperties:true is dropped too.
    assert "anyOf" not in tags and tags["type"] == "object" and "additionalProperties" not in tags


def test_slim_schema_keeps_multi_branch_anyof_minus_null():
    # int | str | None -> drop only the null branch, keep the two real branches.
    schema = {"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}], "default": None}
    _slim_schema(schema)
    assert schema["anyOf"] == [{"type": "integer"}, {"type": "string"}]


def test_slim_schema_keeps_nullable_anyof_without_a_default():
    # The default-gate: a nullable union with no `default` is left intact (could be a required
    # nullable field, where dropping null would misrepresent it as non-nullable).
    schema = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    _slim_schema(schema)
    assert schema["anyOf"] == [{"type": "string"}, {"type": "null"}]


def test_slim_schema_keeps_schema_valued_additional_properties():
    # Only `additionalProperties: true` is redundant; a schema value (dict[str, str]) is meaningful.
    schema = {"type": "object", "additionalProperties": {"type": "string"}}
    _slim_schema(schema)
    assert schema["additionalProperties"] == {"type": "string"}


def test_slim_schema_preserves_enum_including_through_a_nullable_collapse():
    # The slim exists to delete information-free noise, and an enum is the opposite of that: it is
    # the only thing in the advertised schema that stops an out-of-set value. A `Literal[...] | None`
    # param arrives as a nullable anyOf, so the enum has to survive the hoist as well as the walk.
    schema = {
        "type": "object",
        "properties": {
            "plain": {"enum": ["yaml", "json"], "type": "string", "default": "yaml"},
            "nullable": {
                "anyOf": [{"enum": ["always", "missing", "never"], "type": "string"}, {"type": "null"}],
                "default": None,
            },
            "in_items": {"items": {"enum": ["critical", "high"], "type": "string"}, "type": "array"},
        },
    }
    _slim_schema(schema)
    props = schema["properties"]
    assert props["plain"]["enum"] == ["yaml", "json"]
    assert "anyOf" not in props["nullable"] and props["nullable"]["enum"] == ["always", "missing", "never"]
    assert props["in_items"]["items"]["enum"] == ["critical", "high"]


# ---------- prompt disabling (DOCKER_MCP_SERVER_DISABLE covers more than tools) ----------


def test_every_prompt_recorded_in_registry():
    # Every registered prompt has a record; by default (no switches) all of them register, except the
    # multi-host-gated prompts (e.g. survey_hosts), which are hidden in the single-host test environment.
    registered = set(_registered_prompts())
    assert registered, "fixture sanity: expected prompts to exist"
    assert registered <= set(_prompt_registry)
    assert all(r.registered for r in _prompt_registry.values() if not r.multi_host)
    assert any(r.multi_host and not r.registered for r in _prompt_registry.values())  # the gate works


def _registered_prompt_names(env_vars: list[str]) -> set[str]:
    code = "import tests.stand_in; from docker_mcp.server import mcp; print('\\n'.join(mcp._prompt_manager._prompts))"
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_env_with(env_vars),
        check=True,
    )
    return {line for line in result.stdout.splitlines() if line}


def _all_prompt_names() -> set[str]:
    return set(_prompt_registry)


def _prompt_names_by_domain(*domains: str) -> set[str]:
    wanted = set(domains)
    return {name for name, r in _prompt_registry.items() if r.domain in wanted}


def test_disable_env_drops_matching_prompts_end_to_end():
    # Disabling scout removes exactly the scout prompts and leaves every other prompt registered —
    # except the multi-host-gated prompts, which stay hidden in this single-host subprocess.
    scout_prompts = _prompt_names_by_domain("scout")
    assert scout_prompts, "fixture sanity: expected scout prompts to exist"
    multi_host_prompts = {name for name, r in _prompt_registry.items() if r.multi_host}
    names = _registered_prompt_names(["DOCKER_MCP_SERVER_DISABLE=scout"])
    assert names == _all_prompt_names() - scout_prompts - multi_host_prompts


def test_disable_env_keeps_general_prompts_end_to_end():
    # General (domain=None) prompts survive even when several domains are disabled.
    names = _registered_prompt_names(["DOCKER_MCP_SERVER_DISABLE=scout,buildx,compose,swarm"])
    assert "stand_in_general" in names


# ---------- slice 4: host threaded through tools; end-to-end schema + routing ----------


def _tool_schema_in(env_vars: list[str], tool_name: str) -> dict:
    """Import the package in a child process with the given env; return one tool's advertised schema."""
    code = (
        "import json, docker_mcp, tests.stand_in; from docker_mcp.server import mcp; "
        f"print(json.dumps(mcp._tool_manager.get_tool({tool_name!r}).parameters))"
    )
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable, no shell; trusted test input
        [sys.executable, "-c", code], capture_output=True, text=True, env=_env_with(env_vars), check=True
    )
    return json.loads(result.stdout)


def test_multi_host_injects_host_enum_into_tool_schemas_end_to_end():
    env = ["DOCKER_MCP_SERVER_HOSTS=local=ssh://a, prod=ssh://b(ro)"]
    read = _tool_schema_in(env, "container_list")  # reads: one, several or all, and optional
    assert read["properties"]["host"] == {
        "anyOf": [
            {"type": "string", "enum": ["local", "prod", "*"]},
            {"type": "array", "items": {"type": "string", "enum": ["local", "prod"]}},
        ],
        "description": "`*` for all; omit for 'local'.",
    }
    assert "host" not in read.get("required", [])
    dest = _tool_schema_in(env, "container_remove")  # DESTRUCTIVE: enum + required
    assert dest["properties"]["host"]["enum"] == ["local", "prod"]
    assert "default" not in dest["properties"]["host"]
    assert "host" in dest["required"]
    for control in sorted(CONNECTION_CONTROL):  # changes nothing on the host, so need not name one
        schema = _tool_schema_in(env, control)
        assert schema["properties"]["host"]["enum"] == ["local", "prod"]
        assert "default" not in schema["properties"]["host"]
        assert "host" not in schema.get("required", [])
    reg = _tool_schema_in(env, "registry_tags")  # daemon-agnostic: no host param
    assert "host" not in reg.get("properties", {})


def test_single_host_strips_host_from_tool_schemas_end_to_end():
    assert "host" not in _tool_schema_in([], "container_list").get("properties", {})


def test_single_read_only_host_still_strips_host_param_end_to_end():
    # A single (ro) host is footprint-neutral: no host param surfaces (there's only one daemon to choose),
    # the (ro) marker is enforced by the call-time guard, not the schema.
    schema = _tool_schema_in(["DOCKER_MCP_SERVER_HOSTS=ssh://h(ro)"], "container_remove")
    assert "host" not in schema.get("properties", {})


def test_single_non_destructive_host_still_strips_host_param_end_to_end():
    schema = _tool_schema_in(["DOCKER_MCP_SERVER_HOSTS=ssh://h(nd)"], "container_remove")
    assert "host" not in schema.get("properties", {})


@pytest.mark.parametrize(
    ("marker", "tool", "reason"), [("ro", "container_stop", "read-only"), ("nd", "container_remove", "non-destructive")]
)
def test_a_single_marked_host_refuses_what_it_should_end_to_end(marker, tool, reason):
    kind, _, message = _call_tool_in_child(f"ssh://h({marker})", tool, {"id_or_name": "x"}).partition("|")
    assert kind == "ToolError", message
    assert reason in message


def test_multi_host_router_caveat_present_end_to_end():
    code = "import docker_mcp, tests.stand_in; print(docker_mcp.mcp.instructions)"
    env = _env_with(["DOCKER_MCP_SERVER_HOSTS=local=ssh://a, prod=ssh://b(ro)"])
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    ).stdout
    assert "Multiple hosts are configured" in out
    assert "['local', 'prod']" in out


def test_multi_host_router_caveat_mentions_non_destructive_end_to_end():
    code = "import docker_mcp, tests.stand_in; print(docker_mcp.mcp.instructions)"
    env = _env_with(["DOCKER_MCP_SERVER_HOSTS=local=ssh://a, prod=ssh://b(nd)"])
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    ).stdout
    assert "(nd)" in out


def test_sdk_tool_threads_host_to_get_client(monkeypatch):
    from docker_mcp.backend import containers

    captured = {}

    def fake_get_client(host=None):
        captured["host"] = host
        client = MagicMock()
        client.containers.list.return_value = []
        return client

    _set_multi_host(monkeypatch)
    monkeypatch.setattr(containers, "_get_client", fake_get_client)
    containers.container_list(host="prod")
    assert captured["host"] == "prod"


def test_cli_tool_threads_host_to_run_docker(monkeypatch):
    from docker_mcp.backend import stack
    from docker_mcp.backend._cli import CliResult

    captured = {}

    def fake_run_docker(args, **kwargs):
        captured.update(kwargs)
        return CliResult(returncode=0, stdout="", stderr="", truncated=False)

    # A *non-ssh* second host on purpose: `_run_stack` now asks `should_remote_exec` first, and only a
    # non-ssh transport makes that answer False regardless of whether this machine has a docker binary.
    _set_multi_host(monkeypatch, spec="local=auto, prod=tcp://prod:2376")
    monkeypatch.setattr(stack, "run_docker", fake_run_docker)
    stack.stack_deploy("web", compose_files=["c.yml"], host="prod")
    assert captured.get("host") == "prod"


# ---------- what a failure says on the wire ----------
#
# Everything else in this file calls a tool function directly, which asserts a message no client
# ever sees: the SDK decides what reaches the caller from the exception's *type*, and only
# ToolError keeps its text. These go through `call_tool`, the path a client uses.


def _call_tool_in_child(hosts: str, tool: str, arguments: dict) -> str:
    """Drive `call_tool` in a child process with `hosts` configured.

    What a tool is shown to take depends on the hosts it was registered with, so this starts a server with them.
    Prints `<exception class>|<message>` for the caller to assert on.
    """
    code = (
        "import anyio, json\n"
        "from docker_mcp.server import mcp\n"
        "import docker_mcp, tests.stand_in\n"
        "try:\n"
        f"    anyio.run(mcp.call_tool, {tool!r}, { ({'action': 'call'} | arguments)!r})\n"
        "    print('NORAISE|')\n"
        "except Exception as e:\n"
        "    print(f'{type(e).__name__}|{e}')\n"
    )
    env = _env_with([f"DOCKER_MCP_SERVER_HOSTS={hosts}"])
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    ).stdout.strip()


def test_a_host_guard_refusal_reaches_the_caller_with_its_reason():
    """A refusal the model cannot read is one it will retry against the same host.

    Asserts the type as well as the text: an `UnexpectedToolError` is logged at ERROR with a
    traceback and its message withheld, a plain `ToolError` at INFO with the message kept. Matching
    on the message alone would still pass if the SDK began reporting crashes verbosely, and the log
    level would silently be wrong.
    """
    kind, _, message = _call_tool_in_child(
        "local=auto, prod=ssh://h(ro)", "container_stop", {"id_or_name": "x", "host": "prod"}
    ).partition("|")
    assert kind == "ToolError", f"refusal arrived as {kind}: {message}"
    assert "read-only" in message and "prod" in message


def test_an_unknown_host_names_the_configured_hosts_on_the_wire():
    kind, _, message = _call_tool_in_child(
        "local=auto, prod=ssh://h", "container_remove", {"id_or_name": "x", "host": "staging"}
    ).partition("|")
    assert kind == "ToolError", f"refusal arrived as {kind}: {message}"
    assert "unknown host 'staging'" in message


# Every bare `raise ValueError`/`RuntimeError` left in `docker_mcp`, with why it stays one. These
# say this server is broken or in a state it did not expect: text for the log, not for the model, so
# the SDK withholding it and logging the traceback is the wanted behaviour. Keyed by function rather
# than line so ordinary edits do not churn it, and exact rather than a ceiling so removing one is
# noticed too.
DELIBERATE_CRASHES = {
    # A tool whose actions disagree about a parameter: raised at import, by whoever is adding it.
    ("_actions.py", "signature"): 2,
    # An internal guard, not an answer to a caller: the comment at the site reads "no consumer needs
    # it today", so reaching it means an internal caller passed something unforwardable.
    ("backend/_cli.py", "_reject_stdin"): 1,
    # The last guard before a variable is written into the remote script. Every tool validates its
    # `vars`, `env` and `build_args` first with a ToolInputError worded for the argument, so reaching
    # this means an internal caller skipped that.
    ("backend/_ssh_proxy.py", "_validate_env_names"): 2,
    # The docker CLI emitted something this server cannot parse - our bug or a format change.
    ("backend/_cli.py", "parse_ndjson"): 1,
    # `docker buildx du` printed its table without the totals beneath it: a buildx format change.
    ("backend/buildx.py", "_du_summary"): 1,
    # Empty argv, negative max_output_bytes: internal misuse of the helper.
    ("backend/_ssh_proxy.py", "_validate_exec_args"): 2,
    # "SSH transport is not connected" in three places: a torn-down session or a missing connect.
    # Two: the transport check above, plus a `TimeoutError` when the probe never reports an exit
    # status. That one is caught two lines later by this function's own `except OSError` arm
    # (TimeoutError subclasses OSError) and falls through to WINDOWS, which is the documented
    # "no POSIX shell here" answer - it never leaves the function.
    ("backend/_ssh_proxy.py", "detect_remote_dialect"): 2,
    ("backend/_ssh_proxy.py", "exec_remote"): 1,
    ("backend/_ssh_proxy.py", "factory"): 1,
    # `_hosts` validated the URL at startup, so reaching these means a caller skipped `is_ssh_url`.
    ("backend/_ssh_proxy.py", "parse_ssh_url"): 2,
    # Negative max_bytes: internal misuse.
    ("backend/_utils.py", "join_bounded"): 1,
    # An argv without exactly one output-path placeholder: internal misuse of `run_docker_to_file`.
    ("backend/_results.py", "_with_output_path"): 1,
    # `SystemExit` on a malformed DOCKER_MCP_SERVER_HOSTS, raised at import before any tool is
    # registered. It ends the process rather than answering a caller; there is no client to tell.
    ("_hosts.py", "load"): 1,
    # `SystemExit` on an unreadable DOCKER_MCP_SERVER_REDACT or DOCKER_MCP_SERVER_REDACT_NAMES, for the same
    # reason as the DOCKER_MCP_SERVER_HOSTS one above: raised at import, before there is a client to tell.
    ("redaction/settings.py", "load"): 2,
    # `SystemExit` on a storage setting that cannot be read, for the same reason.
    ("backend/_storage.py", "load"): 1,
    # Pickling a stored credential would copy it out of this process's memory; only a programming error
    # tries, and no caller can act on the refusal, so its text belongs in the log.
    ("redaction/store.py", "__reduce__"): 1,
    # Every resolved address failed to connect. `connect_ssh_client` catches OSError from this
    # helper and re-raises it as a RemoteFailureError carrying actionable guidance, so this text
    # never reaches a client on its own.
    ("backend/_ssh_proxy.py", "connect_socket_with_family_fallback"): 1,
}


def _raised_builtin(node: ast.AST) -> str | None:
    """The builtin name a `raise` statement raises, or None.

    Covers both spellings, because they are equivalent at runtime and only one of them was matched
    to begin with: `raise ValueError("...")` instantiates, `raise ValueError` lets Python do it. A
    guard that sees only the first is one a future bare `raise ValueError` walks straight past -
    which is the whole failure mode this check exists to prevent. Attribute forms
    (`builtins.ValueError`) count too.

    And every builtin exception, not a chosen few: the message withheld from the model is withheld
    whatever the class is called.
    """
    import builtins

    if not isinstance(node, ast.Raise) or node.exc is None:
        return None
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    if isinstance(target, ast.Name):
        name = target.id
    elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "builtins":
        # Only a `builtins.`-qualified attribute. Matching on the attribute name alone counted
        # `somelib.TimeoutError` as a builtin raise, over-reporting a third-party class that merely
        # shares a name and forcing a DELIBERATE_CRASHES entry for something this rule never meant.
        name = target.attr
    else:
        return None
    # Any builtin exception, not a hand-written pair of names. The pair was a copied list and it had
    # already gone stale: `raise FileNotFoundError("pass from_url instead")` is exactly as invisible
    # to the model as a bare ValueError, and walked straight past a check written to catch it.
    # `builtins` is the enumeration, so there is nothing left to keep current.
    candidate = getattr(builtins, name, None)
    return name if isinstance(candidate, type) and issubclass(candidate, BaseException) else None


def _builtin_raise_sites() -> dict:
    """Every bare raise of a builtin exception in `docker_mcp`, counted per enclosing function.

    Any builtin, not the two names this once looked for - see `_raised_builtin`.
    """
    import ast
    import collections
    import pathlib as _pathlib

    root = _pathlib.Path(__file__).resolve().parent.parent / "docker_mcp"
    counts: collections.Counter = collections.Counter()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        spans = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                    spans[line] = node.name
        for node in ast.walk(tree):
            # The isinstance check stays here as well as inside the helper: it is what narrows the
            # type for `node.lineno` below, which `ast.walk`'s `AST` does not carry.
            if isinstance(node, ast.Raise) and _raised_builtin(node):
                counts[(path.relative_to(root).as_posix(), spans.get(node.lineno, "?"))] += 1
    return dict(counts)


def test_the_builtin_raise_scan_sees_both_spellings():
    """The scan itself, on both forms plus the ones it must not count.

    Tested directly rather than by planting a raise in the package, because the guard below reports
    a count and a miscount looks identical to a clean tree from outside it.
    """
    import ast

    def scan(source: str) -> list:
        return [name for node in ast.walk(ast.parse(source)) if (name := _raised_builtin(node))]

    assert scan("raise ValueError('x')") == ["ValueError"]
    assert scan("raise ValueError") == ["ValueError"], "a parenless raise slips past the guard"
    assert scan("raise RuntimeError") == ["RuntimeError"]
    assert scan("import builtins\nraise builtins.ValueError('x')") == ["ValueError"]
    assert scan("import somelib\nraise somelib.TimeoutError('x')") == [], (
        "a third-party class sharing a builtin name is not a builtin raise"
    )
    assert scan("raise ToolInputError('x')") == []
    assert scan("try:\n    pass\nexcept Exception:\n    raise") == [], "a bare re-raise is not a site"


# ---------- library failures on the wire ----------


def test_the_library_failure_table_orders_narrow_before_broad():
    """`NotFound` subclasses `APIError` subclasses `DockerException`.

    Ordering is the whole correctness of the table: put the broad entry first and every missing
    container is classified as a daemon failure instead of a fixable argument. Asserted against the
    installed docker SDK rather than from memory, so a hierarchy change fails here.
    """
    import docker.errors

    from docker_mcp._failures import LIBRARY_FAILURES

    assert issubclass(docker.errors.NotFound, docker.errors.DockerException), "hierarchy assumption is stale"
    types = [library_type for library_type, _ in LIBRARY_FAILURES]
    for index, library_type in enumerate(types):
        for later in types[index + 1 :]:
            assert not issubclass(later, library_type), (
                f"{later.__name__} subclasses {library_type.__name__} but is listed after it, so it "
                f"can never match - move the narrower entry first"
            )


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        (docker.errors.NotFound("No such container: x"), "ToolInputError"),
        (docker.errors.APIError("500 Server Error: something broke"), "RemoteFailureError"),
        (subprocess.TimeoutExpired(cmd=["docker", "ps"], timeout=60), "RemoteFailureError"),
        # Transport failures never reach `raise_for_status()`, so listing only `HTTPStatusError`
        # left every registry timeout and connection refusal arriving as a generic crash.
        (httpx.InvalidURL("not a usable URL"), "ToolInputError"),
        (httpx.ConnectError("connection refused"), "RemoteFailureError"),
        (httpx.ConnectTimeout("timed out"), "RemoteFailureError"),
        (
            httpx.HTTPStatusError("404", request=httpx.Request("GET", "https://x"), response=httpx.Response(404)),
            "RemoteFailureError",
        ),
        # An unknown host key on an ssh:// host: actionable text the client must see.
        (paramiko.SSHException("Server '[2001:db8::1]:22' not found in known_hosts"), "RemoteFailureError"),
    ],
    ids=[
        "NotFound",
        "APIError",
        "TimeoutExpired",
        "InvalidURL",
        "ConnectError",
        "ConnectTimeout",
        "HTTPStatusError",
        "SSHException",
    ],
)
def test_a_library_failure_is_classified_by_the_table(exception, expected):
    from docker_mcp._failures import as_project_failure

    assert type(as_project_failure(exception)).__name__ == expected


def test_a_daemon_rejection_reaches_the_caller_with_its_own_text(monkeypatch, on_the_wire):
    """The daemon's message is the useful part, and before the table none of it arrived.

    106 of the tools reach the daemon through docker-py, and every one of them reported
    `Error executing tool <name>` with the daemon's explanation withheld and a traceback logged at
    ERROR - the same failure the project-exception translation was written to prevent, left standing
    for the exceptions this server does not raise itself.
    """
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("404 Client Error: No such container: nope")
    monkeypatch.setattr("docker_mcp.backend.containers._get_client", MagicMock(return_value=client))

    with pytest.raises(ToolError) as excinfo:
        on_the_wire("container_inspect", {"id_or_name": "nope"})
    assert not isinstance(excinfo.value, UnexpectedToolError)
    assert "No such container: nope" in str(excinfo.value)


def test_a_missing_docker_binary_says_how_to_fix_it(monkeypatch, on_the_wire):
    """The most likely first-run failure there is, and it used to say nothing."""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    monkeypatch.setattr("docker_mcp.backend._cli.shutil.which", lambda _binary: None)
    with pytest.raises(ToolError) as excinfo:
        on_the_wire("context_list", {})
    assert not isinstance(excinfo.value, UnexpectedToolError)
    assert "was not found on PATH" in str(excinfo.value)


def test_a_bare_builtin_raise_is_a_deliberate_crash_or_a_mistake():
    """A new bare `raise ValueError`/`RuntimeError` is almost always the wrong choice now.

    The SDK reports anything that is not a `DockerMcpError` as `Error executing tool <name>` with the
    text withheld, so a refusal or a bad-argument message written as a builtin reaches the model
    saying nothing it can act on - and nothing else fails when that happens, which is why this is a
    test rather than a note. Adding a site means either raising the right `DockerMcpError` subclass
    or adding it here with the reason it is genuinely a crash.
    """
    assert _builtin_raise_sites() == DELIBERATE_CRASHES, (
        "the bare builtin raises in docker_mcp no longer match DELIBERATE_CRASHES - raise a "
        "DockerMcpError subclass (see docker_mcp/exceptions.py) so the caller is told why, or add "
        "the site above with the reason its text belongs only in the log"
    )


def test_the_docstring_exemption_names_the_decorators_in_use() -> None:
    """The docstring rules must keep skipping the registrations that advertise a schema.

    CS.6.14 hands an advertised docstring to the AI-consumer rules rather than to the docstring
    convention, on the grounds that an `Args:` block duplicates what the schema already carries
    and is paid for on every session that loads the surface. That argument holds only where
    there is a schema to duplicate:

    - an **action** advertises its docstring in the tool's description *and* an `inputSchema` carrying
      every parameter's type, so an `Args:` entry naming a type duplicates the schema. Exempt.
    - a **prompt** takes its advertised description from `@prompt(description=...)`, so its
      docstring reaches no client at all and there is nothing to trade off. Not exempt.
    `prompt` is therefore asserted *absent* below.  It was exempt once on the assumption that "advertised" was
    the test; the test is actually whether a schema would be duplicated, and only a tool has one.

    pyproject.toml exempts by fully-qualified decorator path, and a path goes stale silently:
    move or rename `action` and every advertised description falls under D417 with nothing saying
    so.
    """
    import tomllib

    root = Path(__file__).resolve().parent.parent
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    exempt = config["tool"]["ruff"]["lint"]["pydocstyle"]["ignore-decorators"]
    # ruff matches the fully-qualified path; the call site uses the bare name it imported.
    bare = {path.rsplit(".", 1)[-1] for path in exempt}

    missing = sorted({"action"} - bare)
    assert not missing, (
        f"pyproject.toml's ignore-decorators does not cover {missing}, so those advertised "
        f"docstrings would fall under the docstring convention. It names {sorted(bare)}."
    )
    assert "prompt" not in bare, (
        "ignore-decorators names `prompt`, but its advertised description comes from `@prompt(description=...)`, so "
        "its docstring reaches no client and follows the ordinary convention."
    )

    # And the qualified paths must actually resolve, or ruff silently matches nothing.
    import importlib

    for path in exempt:
        module_name, _, attribute = path.rpartition(".")
        assert hasattr(importlib.import_module(module_name), attribute), (
            f"ignore-decorators names {path!r}, which does not exist - ruff would match nothing "
            f"and every advertised docstring would fall under the convention"
        )


# ---------- DOCKER_MCP_SERVER_DISABLE misconfiguration warnings ----------


def _warnings(monkeypatch, disabled, ignored=frozenset()):
    import docker_mcp.server as server

    monkeypatch.setattr(server, "DISABLED_DOMAINS", frozenset(disabled))
    monkeypatch.setattr(server, "IGNORED_DISABLED_DOMAINS", frozenset(ignored))
    return server.disable_switch_warnings()


def test_disable_switch_warnings_are_empty_for_a_sound_switch(monkeypatch):
    assert _warnings(monkeypatch, {"scout", "swarm"}) == []


def test_the_server_does_not_call_a_domain_without_tools_a_typo():
    # In a child without the stand-in, where a domain may have no tool yet.  The no-scout image sets this switch.
    code = "import docker_mcp; from docker_mcp.server import configuration_warnings as w; print(w())"
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_MCP_SERVER_")}
    for value, expected in (("scout", False), ("swram", True)):
        child = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
            env={**env, "DOCKER_MCP_SERVER_DISABLE": value},
        )
        assert child.returncode == 0, child.stderr
        assert ("matches no domain" in child.stdout) is expected, (value, child.stdout)


def test_disable_switch_warnings_name_an_unknown_domain(monkeypatch):
    assert _warnings(monkeypatch, {"swram", "scout"}) == [
        "DOCKER_MCP_SERVER_DISABLE names 'swram', which matches no domain, so nothing was disabled for it "
        "(a typo?); the README lists the domains."
    ]


def test_disable_switch_warnings_agree_in_number_and_cap_what_they_quote(monkeypatch):
    names = {"aa", "bb", "cc", "dd", "e" * 30}
    [warning] = _warnings(monkeypatch, names)
    # Sorted, at most three shown, each cut to 24 characters, and the rest counted.
    assert warning.startswith("DOCKER_MCP_SERVER_DISABLE names 'aa', 'bb', 'cc' and 2 more, which match no domain")
    assert "nothing was disabled for them" in warning
    assert _warnings(monkeypatch, {"e" * 30})[0].startswith(f"DOCKER_MCP_SERVER_DISABLE names '{'e' * 24}...'")
    # Exactly the limit is shown whole.
    assert _warnings(monkeypatch, {"f" * 24})[0].startswith(f"DOCKER_MCP_SERVER_DISABLE names '{'f' * 24}', which")


def test_disable_switch_warnings_name_an_always_on_domain_and_the_alternative(monkeypatch):
    assert _warnings(monkeypatch, set(), ignored=frozenset({"system"})) == [
        "DOCKER_MCP_SERVER_DISABLE names 'system', which cannot be disabled and stays registered; "
        "DOCKER_MCP_SERVER_READONLY=1 is the switch that keeps the agent from running containers or logging in "
        "to a registry."
    ]
    [both] = _warnings(monkeypatch, set(), ignored=frozenset({"system", "containers"}))
    assert both.startswith(
        "DOCKER_MCP_SERVER_DISABLE names 'containers', 'system', which cannot be disabled and stay registered;"
    )


def test_instructions_point_the_agent_at_a_misconfigured_switch_first(monkeypatch):
    monkeypatch.setattr("docker_mcp.server.configuration_warnings", lambda: ["anything"])
    lines = build_instructions().splitlines()
    assert lines[2] == "The server's configuration has warnings, in its startup log: tell the user."
    monkeypatch.setattr("docker_mcp.server.configuration_warnings", lambda: [])
    assert "configuration has warnings" not in build_instructions()


def test_configuration_warnings_carry_the_disable_switch_then_redaction_judged_against_readonly(monkeypatch):
    import docker_mcp.server as server

    judged = []
    monkeypatch.setattr(server, "disable_switch_warnings", lambda: ["disable"])
    monkeypatch.setattr(
        server.redaction_settings, "startup_warnings", lambda *, readonly: judged.append(readonly) or ["redact"]
    )
    monkeypatch.setattr(server, "READONLY", True)
    assert server.configuration_warnings() == ["disable", "redact"]
    assert judged == [True]


def test_the_instructions_explain_markers_only_while_redaction_is_on():
    redacted = _live_instructions(["DOCKER_MCP_SERVER_HOSTS=dev=local, prod=ssh://ops@prod.invalid(ro,redact)"])
    assert "Credentials show as `[REDACTED:...]`." in redacted
    assert "configuration has warnings" not in redacted
    assert "[REDACTED:" not in _live_instructions([])


def test_a_connection_control_tool_still_works_on_a_redacted_host_whose_harvest_would_fail(monkeypatch, on_the_wire):
    # system_reconnect and system_close exist to recover a wedged client, which a harvest run first would
    # fail on; the registered tool must not run one.
    from docker_mcp.redaction import wire

    _set_multi_host(monkeypatch, spec="local=auto, prod=ssh://h(redact)")

    class _Wedged:
        def ensure_fresh(self):
            raise AssertionError("a connection-control tool ran a harvest")

        harvest_if_unseen = ensure_fresh

    monkeypatch.setattr(wire, "_harvest_for", lambda label: _Wedged())
    assert on_the_wire("system_close", {"host": "prod"}).structured_content == {"host": "prod", "raw": True}
