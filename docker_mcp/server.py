"""The MCP server itself: what a tool or a prompt becomes when it is registered, and what the switches leave out.

A module in `tools/` describes its tool as a `Tool` and gives it to `register` here, never to `mcp` directly.  That
one place reads what the tool's actions do to state (`docker_mcp/_operations.py`), applies the switches, builds what
a client is shown, and sends every call through `docker_mcp/_call.py`.
"""

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mcp.server.extension import Extension
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolRequestParams, ToolAnnotations

import docker_mcp._hosts as _hosts
from docker_mcp._actions import ALL_HOSTS, HOST, Tool, check_arguments, without_nulls
from docker_mcp._call import Route
from docker_mcp._env import env_flag, read_env
from docker_mcp._operations import OPERATIONS, Effect, changes_host
from docker_mcp._output import as_error, published
from docker_mcp.backend._utils import package_version
from docker_mcp.exceptions import ToolInputError
from docker_mcp.redaction import settings as redaction_settings
from docker_mcp.redaction import wire as redaction_wire


class StrictArguments(Extension):
    """Refuses a call with an argument the tool does not have, which the SDK would drop without saying so.

    Works through the SDK's hook around `tools/call`, so nothing runs before the check.

    Attributes:
        identifier: the name the SDK advertises it to clients by.
    """

    identifier = "io.github.l337-org/strict-arguments"

    async def intercept_tool_call(self, params: CallToolRequestParams, ctx: Any, call_next: Any) -> Any:
        """Check the arguments, then make the call.

        Args:
            params: the call
            ctx: the request's context
            call_next: runs the call

        Returns:
            Any: the refusal, or the call's own result
        """
        record = _tool_registry.get(params.name)
        if record is not None and record.metadata is not None:
            params.arguments = without_nulls(record.metadata.arg_model, params.arguments or {})
            # As the SDK is about to read them: some clients send a list as a string of JSON.
            arguments = record.metadata.pre_parse_json(params.arguments)
            try:
                check_arguments(record.tool, record.metadata.arg_model, arguments)
            except ToolInputError as exc:
                return as_error(str(exc))
        return await call_next(ctx)


mcp = MCPServer("docker-mcp-server", version=package_version(), extensions=[StrictArguments()])


# Read-only env switches, evaluated once at import (registration time):
#   DOCKER_MCP_SERVER_READONLY       - register only READ_ONLY tools (a true read-only server).
#   DOCKER_MCP_SERVER_NO_DESTRUCTIVE - register everything except DESTRUCTIVE tools (a "no data loss" mode).
# READONLY is the stricter of the two and wins when both are set.
READONLY = env_flag("DOCKER_MCP_SERVER_READONLY")
NO_DESTRUCTIVE = env_flag("DOCKER_MCP_SERVER_NO_DESTRUCTIVE")

# The redaction switches (DOCKER_MCP_SERVER_REDACT, DOCKER_MCP_SERVER_REDACT_NAMES) live in
# docker_mcp/redaction/settings.py, since they are also set per host.  Redaction reduces accidental
# exposure only; it is not access control.  See REDACTION.md.


def _parse_domains(value: str | None) -> frozenset[str]:
    """Parse the comma-separated DOCKER_MCP_SERVER_DISABLE list into a normalised set of domain names.

    Args:
        value: the raw DOCKER_MCP_SERVER_DISABLE value

    Returns:
        frozenset: the domain names, lowercased and stripped
    """
    return frozenset(part.strip().lower() for part in (value or "").split(",") if part.strip())


# Domain switch, orthogonal to the category switches above:
#   DOCKER_MCP_SERVER_DISABLE=swarm,plugins - skip every tool whose domain is listed, regardless of category.
# A tool's domain is the module that defines its function (e.g. containers, compose, scout), so a
# user who never touches swarm can drop the whole swarm/services/nodes/configs/secrets surface from the
# tool list the client has to reason about. This filters *registration*, not classification.
#
# `system` and `containers` cannot be disabled. `system` holds what an agent needs to orient itself and
# recover, and the one wait tool every other domain's waits go through. `containers` is what a Docker
# server is for, and the compose, stack and service tools hand back containers that only its tools can
# wait on, read or remove. Disabling it never stopped the agent running code either: compose, stack,
# service_create and image_build all do. The switch that does stop that, and registry logins, is
# DOCKER_MCP_SERVER_READONLY. Naming either is not silently accepted: disable_switch_warnings() reports it
# wherever that function's warnings go.
ALWAYS_ON_DOMAINS: frozenset[str] = frozenset({"system", "containers"})
_REQUESTED_DISABLED_DOMAINS = _parse_domains(read_env("DOCKER_MCP_SERVER_DISABLE"))
# What the switch asked for and was refused; disable_switch_warnings() reports it.
IGNORED_DISABLED_DOMAINS: frozenset[str] = _REQUESTED_DISABLED_DOMAINS & ALWAYS_ON_DOMAINS
# The effective set every gate reads, so an always-on domain needs no special case anywhere else.
DISABLED_DOMAINS = _REQUESTED_DISABLED_DOMAINS - ALWAYS_ON_DOMAINS


@dataclass(frozen=True)
class ToolRecord:
    """A tool the server has been given, registered or not.

    Attributes:
        tool: the tool, with only the actions the switches leave it.
        domain: the module it came from.
        registered: whether it is offered to clients.
        metadata: the SDK's own, which holds the model of the arguments; None when it is not registered.
    """

    tool: Tool
    domain: str
    registered: bool
    metadata: Any = None


# Every tool put together this run, by name, whether or not the switches let it register.
_tool_registry: dict[str, ToolRecord] = {}


@dataclass(frozen=True)
class PromptRecord:
    """What the `@prompt()` decorator saw for one prompt.

    Its (optional) domain, whether it is gated to multi-host mode, and whether it actually
    registered.

    Attributes:
        name: the prompt's advertised name.
        domain: the module it came from, or None.
        registered: whether it actually registered.
        multi_host: whether it is gated to multi-host mode.
    """

    name: str
    domain: str | None
    registered: bool
    multi_host: bool = False


# Prompts processed by `@prompt()` this run, registered or skipped by DOCKER_MCP_SERVER_DISABLE.
_prompt_registry: dict[str, PromptRecord] = {}


def _offers(operation: str) -> bool:
    """Whether the switches leave an operation in the tool that has it.

    Args:
        operation: the operation

    Returns:
        bool: False for one that destroys when nothing may, or that returns raw bytes, which cannot be redacted, when
            every host is redacted
    """
    if NO_DESTRUCTIVE and OPERATIONS[operation] is Effect.DESTRUCTIVE:
        return False
    return not (redaction_settings.enabled_globally() and operation in redaction_wire.BYTE_TOOLS)


def _domain_enabled(domain: str, disabled: frozenset[str]) -> bool:
    """Decide whether a tool's domain survives the DOCKER_MCP_SERVER_DISABLE switch.

    Args:
        domain: the domain to test
        disabled: the disabled domain names

    Returns:
        bool: True when that domain is not disabled
    """
    return domain not in disabled


# One-line router blurb per tool domain (the module leaf), keyed in display order. The server's
# `instructions` string - pre-loaded into a client's context alongside the server name and tool names,
# *before* any per-tool schema - is built from these. For a lazy-loading client (e.g. Claude Code) that
# fetches tool schemas on demand, `instructions` is the main surface we control that's always in context,
# so it acts as a router: it maps user vocabulary onto the domain keyword a tool search will hit. It does
# not enumerate tools - it's a map, not a manual. A job that has no tool of its own name (every task in the
# swarm, one task's logs, a plugin's privileges) is named here under the domain of the tool that does it,
# because the tool names alone would send a searching agent elsewhere.
# A domain's line is emitted only when that domain has a *registered* tool, so DOCKER_MCP_SERVER_DISABLE
# and the read-only switches never leave the router advertising a domain the client can't actually call.
_DOMAIN_BLURBS: dict[str, str] = {
    "containers": "what is running, logs, resource use, why one is failing; run, change and remove them",
    "images": "pull/push/build/tag/save/load/import, prune",
    "networks": "connect/disconnect",
    "volumes": "create/remove",
    "compose": "Compose v2; CLI-backed",
    "stack": "Compose on Swarm; deploy CLI-backed",
    "swarm": "init/join/leave/unlock; manager node only",
    "services": "Swarm services and tasks: ps/logs of one task or all in the swarm; manager node only",
    "nodes": "Swarm nodes; manager node only",
    "secrets": "Swarm secrets; manager node only",
    "configs": "Swarm configs; manager node only",
    "buildx": "builds, multi-arch, build cache prune, imagetools; CLI-backed",
    "scout": "CVEs, SBOM; CLI-backed",
    "context": "docker CLI contexts; CLI-backed",
    "registry": "tags/manifests over HTTPS; no daemon needed",
    "plugins": "install (dry run shows privileges), upgrade",
    "system": "wait (healthy/exited/converged), info, df (disk usage), events, login",
}

# The parameters that mean the same on every tool with actions, explained here once rather than on each.
_VOCABULARY = (
    "The same on every tool:",
    "- Results leave out empty values, and say what else they left out.",
    "- `fields`: summary fields, or paths into Docker's own document (`State.Pid`); `full`: that document.",
    "- `match` (with `regex`, `context`) keeps the rows or lines containing it; `limit`, and `cursor` from "
    "`next_cursor`, page them.",
    "- `since`, `until`: `10m` (ago), RFC 3339 or a unix time.",
)

# CLI- and swarm-tied caveats are only worth emitting when the relevant domains actually registered.
_CLI_DOMAINS = ("compose", "stack", "buildx", "scout", "context")
# The CLI-backed domains that fall back to running on an ssh:// host when no local CLI/plugin is
# installed. `context` is absent deliberately and permanently: its tools manage *this* host's CLI
# context registry, which a remote host knows nothing about.
_REMOTE_EXEC_DOMAINS = ("compose", "stack", "buildx", "scout")

# Claude Code cuts a server's `instructions` at 2,048 UTF-16 code units without telling the server or
# the model (anthropics/claude-code issues #39106 and #81268; not in its documentation). The router is
# ordered by what is worst to lose - the domain words first, the caveats last -
# and `tests/test_server.py` holds its longest rendering under this limit.
INSTRUCTIONS_CHAR_LIMIT = 2048


# A bound on what the operator's DOCKER_MCP_SERVER_DISABLE value can add to text every session reads.
_WARNING_NAMES_SHOWN = 3
_WARNING_NAME_CHARS = 24


def _quote_names(names: list[str]) -> str:
    """Quote operator-supplied names for a warning, keeping their length bounded.

    Args:
        names: the names, sorted

    Returns:
        str: up to `_WARNING_NAMES_SHOWN` names, each quoted and cut to `_WARNING_NAME_CHARS`, then a count
            of the rest
    """
    shown = [repr(n if len(n) <= _WARNING_NAME_CHARS else n[:_WARNING_NAME_CHARS] + "...") for n in names]
    more = len(shown) - _WARNING_NAMES_SHOWN
    return ", ".join(shown[:_WARNING_NAMES_SHOWN]) + (f" and {more} more" if more > 0 else "")


def _unknown_disabled_domains() -> list[str]:
    """The names DOCKER_MCP_SERVER_DISABLE gives that match no domain - usually a typo.

    A domain is known by its line in the instructions, whether or not any tool in it is registered, so one
    that has no tools, or whose tools a read-only switch dropped, is not mistaken for a typo.

    Returns:
        list: the unknown names, sorted
    """
    return sorted(DISABLED_DOMAINS - set(_DOMAIN_BLURBS))


def disable_switch_warnings() -> list[str]:
    """What DOCKER_MCP_SERVER_DISABLE asked for and did not get, worded for the operator who set it.

    Both cases leave the server running with a different surface from the one asked for, and
    the operator may not be watching stderr, so the server instructions tell the agent there is a problem.

    Returns:
        list: one sentence per kind of problem, each starting "DOCKER_MCP_SERVER_DISABLE names"; empty when
            the switch is fine
    """
    unknown = _unknown_disabled_domains()
    warnings = []
    if unknown:
        warnings.append(
            f"DOCKER_MCP_SERVER_DISABLE names {_quote_names(unknown)}, which "
            f"{'matches' if len(unknown) == 1 else 'match'} no domain, so nothing was disabled for "
            f"{'it' if len(unknown) == 1 else 'them'} (a typo?); the README lists the domains."
        )
    ignored = sorted(IGNORED_DISABLED_DOMAINS)
    if ignored:
        # One alternative serves every always-on domain: what anyone disabling one could want is to keep
        # the agent from changing things (running containers, logging in to a registry), which READONLY does.
        warnings.append(
            f"DOCKER_MCP_SERVER_DISABLE names {_quote_names(ignored)}, which cannot be disabled and "
            f"{'stays' if len(ignored) == 1 else 'stay'} registered; DOCKER_MCP_SERVER_READONLY=1 is the "
            "switch that keeps the agent from running containers or logging in to a registry."
        )
    return warnings


def configuration_warnings() -> list[str]:
    """Every configuration warning, worded for the operator: the disable switch and the redaction settings.

    The single source for the startup `WARNING` lines and the pointer at the top of the instructions,
    because an MCP client rarely shows a server's stderr to anyone and the agent is often the only party
    who will see a warning this session.

    Returns:
        list: one sentence per problem; empty when the configuration is sound
    """
    return [*disable_switch_warnings(), *redaction_settings.startup_warnings(readonly=READONLY)]


def build_instructions(registered_domains: set[str] | None = None) -> str:
    """Render the server `instructions` router from the domains that actually registered tools.

    Pass `registered_domains` to render for an arbitrary set (tests); by default it reads the live
    `_tool_registry`, so the switches (DOCKER_MCP_SERVER_DISABLE / _READONLY / _NO_DESTRUCTIVE) are
    reflected - a domain with no registered tool contributes no line, so the router never points the
    client at tools that aren't there.

    Args:
        registered_domains: the domains to render for; None reads the live registry

    Returns:
        str: the rendered instructions router
    """
    present = (
        registered_domains
        if registered_domains is not None
        else {record.domain for record in _tool_registry.values() if record.registered}
    )

    lines = [
        "docker-mcp-server: Docker through docker-py and the docker CLI.",
        "",
    ]
    # Ahead of everything, so a client that cuts the text short still shows it: the operator asked for a
    # surface they did not get, and the agent is often the only party who will see that this session.
    # A fixed pointer, not the warnings themselves: the operator's own names would make the length
    # unbounded, and the longest rendering, this line included, has to stay under INSTRUCTIONS_CHAR_LIMIT
    # (held by tests/test_server.py). The startup log carries the full text.
    if configuration_warnings():
        lines += ["The server's configuration has warnings, in its startup log: tell the user.", ""]
    domain_lines = [f"- {domain} - {blurb}" for domain, blurb in _DOMAIN_BLURBS.items() if domain in present]
    if domain_lines:
        lines += ["Domains (and the words that find them):", *domain_lines]
    if any(record.registered for record in _tool_registry.values()):
        lines += ["", *_VOCABULARY]

    # Most consequential first: a wrong host or a call that runs on another machine is worse than a
    # large payload or a missed filter.
    caveats = []
    if _hosts.is_multi():
        caveats.append(
            f"Multiple hosts are configured ({_hosts.labels()}): read-only tools default to the first; "
            "writes need an explicit `host`; `(ro)` hosts refuse writes, `(nd)` destructive calls."
        )
    if redaction_settings.any_redacted():
        caveats.append("Credentials show as `[REDACTED:...]`.")
    cli_present = [d for d in _CLI_DOMAINS if d in present]
    if cli_present:
        # Only worth the tokens when a domain that actually has the fallback is registered.
        fallback_present = [d for d in _REMOTE_EXEC_DOMAINS if d in present]
        if not fallback_present:
            caveats.append(
                "CLI-backed domains (marked above) shell out to the docker CLI/plugins; those calls "
                "raise if the CLI or a required plugin isn't installed."
            )
        else:
            # One statement of what happens when the local CLI can't serve a call, rather than a blanket
            # "raises" followed by a fallback that contradicts it. Every domain list here is an object
            # rather than a subject: the lists are whatever registered, so a subject would need its verb
            # to agree with a length that varies.
            no_fallback = [d for d in cli_present if d not in fallback_present]
            caveat = (
                "CLI-backed domains (marked above) use the docker CLI. With it or a needed plugin missing "
                "locally, an `ssh://` host runs it itself, copying local files; a usable local CLI "
                f"always wins. Applies to {', '.join(fallback_present)}"
            )
            caveat += f"; no fallback for {', '.join(no_fallback)}." if no_fallback else "."
            caveats.append(caveat)
    # No swarm caveat: every domain in that family carries "manager node only" in its own blurb
    # above, so a group-level restatement is a sixth copy of a fact already on five lines. If the
    # requirement ever stops being per-domain, change the blurbs rather than adding a caveat back.
    if caveats:
        lines += ["", "Picking the right tool:"]
        lines += [f"- {c}" for c in caveats]
    return "\n".join(lines).rstrip("\n")


def finalize_instructions() -> None:
    """Set the server's `instructions` from the actually-registered surface.

    Called once after every tool module has imported (docker_mcp/__init__.py), so the
    switch-dependent registration is already known.

    MCPServer.instructions is a read-only property backed by the low-level server's `instructions`, which
    is read at run() time (create_initialization_options), so writing it through here after registration
    propagates to the MCP initialise handshake. Reaching into `_lowlevel_server` is guarded the same way as
    the schema-title strip below: an MCPServer refactor degrades to "instructions stay unset" rather than
    raising.
    """
    try:
        mcp._lowlevel_server.instructions = build_instructions()
    except AttributeError:
        pass


# Acronyms that a naive title-case of a snake_case tool name gets wrong (e.g. "scout_cves" ->
# "Scout Cves"). Keyed by the title-cased word so `_title_for` can substitute in place.
_TITLE_ACRONYMS: dict[str, str] = {"Cves": "CVEs", "Sbom": "SBOM"}


def _title_for(name: str) -> str:
    """Human-readable display title for a tool, derived from its snake_case name.

    For example "container_list" becomes "Container List", so every tool has one without
    hand-authoring them. Distinct from the schema `title` `_slim_schema` strips - this is the
    ToolAnnotations field some directories (e.g. the Claude Connectors Directory) require
    independent of prose.

    Args:
        name: the tool's name

    Returns:
        str: a human title, with known acronyms cased correctly
    """
    words = name.replace("_", " ").title().split(" ")
    return " ".join(_TITLE_ACRONYMS.get(word, word) for word in words)


def _annotations_for(tool: Tool) -> ToolAnnotations:
    """The hints a client groups tools and asks for approval by.

    Args:
        tool: the tool

    Returns:
        ToolAnnotations: the annotations advertised for it
    """
    return ToolAnnotations(
        title=_title_for(tool.name),
        read_only_hint=tool.effect is Effect.READ_ONLY,
        destructive_hint=tool.effect is Effect.DESTRUCTIVE,
    )


# JSON Schema keywords whose value is a {name: subschema-or-other} map - their keys are caller-supplied
# names (a property literally named "title", a $def called "title"), NOT schema keywords, so we must
# recurse into the values without ever treating those keys as a title annotation to drop. Covers the
# full set across draft-07 / 2019-09 / 2020-12 so a future pydantic emitting any of them stays safe.
_SCHEMA_NAME_MAPS = frozenset(
    {
        "properties",
        "$defs",
        "definitions",
        "patternProperties",
        "dependentSchemas",
        "dependencies",
        "dependentRequired",
    }
)


def _slim_schema(node: Any) -> None:
    """Slim a JSON Schema in place, dropping annotations the client already has.

    Applied recursively, and to annotations that only restate a default. All three transforms
    are display-only - call-time validation runs off
    the tool's separate `fn_metadata`, so none changes behaviour - and were measured to be
    information-free:

    - **`title`**: pydantic stamps one on every property/`$def` (the title-cased field name,
      e.g. `cache_from` -> "Cache From") plus a top-level `<tool>Arguments` title - it duplicates the
      property name.
    - **nullable `anyOf`**: an `X | None` param emits `anyOf: [<X>, {"type": "null"}]`; the null
      branch is redundant with the field's optionality (absence from `required` + its `default`), so
      drop it - hoisting the sole remaining branch, or keeping a multi-branch `anyOf` minus the null.
      Gated on a sibling `default` so a (hypothetical) required nullable with no default is never
      collapsed to look non-nullable.
    - **`additionalProperties: true`**: the JSON Schema default - an explicit `true` says nothing
      an omitted key wouldn't. A *schema-valued* `additionalProperties` (e.g. `dict[str, str]`) is
      meaningful and kept.

    `tests/test_server.py` asserts none of the three survive on any registered tool.

    Args:
        node: the schema fragment to slim, modified in place
    """
    if isinstance(node, dict):
        node.pop("title", None)
        any_of = node.get("anyOf")
        if isinstance(any_of, list) and {"type": "null"} in any_of and "default" in node:
            non_null = [sub for sub in any_of if sub != {"type": "null"}]
            if len(non_null) == 1:
                # Sole remaining branch: hoist its keys onto this node (setdefault never clobbers an
                # existing sibling like `default`), then drop the now-empty anyOf.
                node.pop("anyOf")
                for key, value in non_null[0].items():
                    node.setdefault(key, value)
            else:
                node["anyOf"] = non_null
        # After the anyOf hoist, so a hoisted `additionalProperties: true` (the null branch of a
        # `dict[str, Any] | None` param lives in anyOf[0]) is also caught.
        if node.get("additionalProperties") is True:
            node.pop("additionalProperties")
        for key, value in node.items():
            if key in _SCHEMA_NAME_MAPS and isinstance(value, dict):
                for subschema in value.values():
                    _slim_schema(subschema)
            else:
                _slim_schema(value)
    elif isinstance(node, list):
        for item in node:
            _slim_schema(item)


def _apply_host_schema(parameters: dict[str, Any], tool: Tool) -> None:
    """Fit the advertised `host` to the hosts configured.  Display only: calls are checked by `check_arguments`.

    With one host it goes, as there is no choice to offer.  With several it names them, and a tool that changes
    things requires it.

    Args:
        parameters: the advertised schema, modified in place
        tool: the tool
    """
    if not tool.takes_host:
        return
    if not _hosts.is_multi():
        del parameters["properties"][HOST]
        return
    labels, default = _hosts.labels(), _hosts.default().label
    if tool.several_hosts:
        parameters["properties"][HOST] = {
            "anyOf": [
                {"type": "string", "enum": [*labels, ALL_HOSTS]},
                {"type": "array", "items": {"type": "string", "enum": labels}},
            ],
            "default": None,
            "description": f"`{ALL_HOSTS}` for all; omit for {default!r}.",
        }
        return
    host: dict[str, Any] = {"type": "string", "enum": labels}
    if any(changes_host(tool.operation(name)) for name in tool.actions):
        host["description"] = "Target host label (required when multiple hosts are configured)."
        parameters["required"] = [*parameters.get("required", []), HOST]
    else:
        host |= {"default": None, "description": f"Target host label; omit to use the default ({default!r})."}
    parameters["properties"][HOST] = host


def register(tool: Tool) -> None:
    """Offer a tool to clients, with the actions the switches leave it, if they leave it at all.

    Args:
        tool: the tool; each of its actions must be in `docker_mcp/_operations.py`
    """
    offered = dataclasses.replace(
        tool, actions={name: action for name, action in tool.actions.items() if _offers(tool.operation(name))}
    )
    domain = next(iter(tool.actions.values())).run.__module__.rsplit(".", 1)[-1]
    # A read-only server leaves out a whole tool that changes things, with any action in it that only reads.
    registered = bool(
        offered.actions
        and _domain_enabled(domain, DISABLED_DOMAINS)
        and not (READONLY and tool.effect is not Effect.READ_ONLY)
    )
    metadata = _advertise(offered, domain) if registered else None
    _tool_registry[tool.name] = ToolRecord(offered, domain, registered, metadata)


def _advertise(tool: Tool, domain: str) -> Any:
    """Give a tool to the SDK, and fit what clients are shown to this server.

    Args:
        tool: the tool
        domain: the module it came from

    Returns:
        Any: the SDK's metadata for it, which holds the model of its arguments
    """
    route = Route(tool, command_line=domain in _CLI_DOMAINS)

    def call(**arguments: Any) -> Any:
        return route(**arguments)

    call.__name__ = tool.name
    # What the SDK builds the input and output schemas from.
    setattr(call, "__signature__", tool.signature.replace(return_annotation=published(tool)))  # noqa: B010
    mcp.tool(name=tool.name, description=tool.description, annotations=_annotations_for(tool))(call)
    registered = mcp._tool_manager.get_tool(tool.name)
    assert registered is not None  # noqa: S101 - the line above registered it
    _slim_schema(registered.parameters)
    _slim_schema(registered.output_schema)
    _apply_host_schema(registered.parameters, tool)
    # What `StrictArguments` holds every call to.
    registered.parameters["additionalProperties"] = False
    return registered.fn_metadata


def prompt(description: str, *, domain: str | None = None, multi_host: bool = False) -> Callable[[Callable], Callable]:
    """Register an `@mcp.prompt`, honoring DOCKER_MCP_SERVER_DISABLE - the `@prompt()` every prompt module uses.

    A prompt tied to a feature area (`domain`) is skipped when that domain is disabled, so a server that
    drops e.g. `scout` doesn't keep prompts that steer the agent toward tools that are no longer
    registered. `domain=None` is for general / cross-domain prompts (doc lookup, prune, disk usage) that
    always register. A `multi_host=True` prompt registers only when 2+ hosts are configured (via
    DOCKER_MCP_SERVER_HOSTS), so a multi-host workflow prompt stays hidden in the common single-host case
    - the prompt-side parallel of the per-tool host param. Gating happens at import, as for a tool.

    Args:
        description: the prompt's advertised description
        domain: the domain that owns it, or None
        multi_host: whether to register only in multi-host mode

    Returns:
        Callable: a decorator registering the function it wraps as a prompt
    """

    def decorator(func: Callable) -> Callable:
        registered = (domain is None or _domain_enabled(domain, DISABLED_DOMAINS)) and (
            not multi_host or _hosts.is_multi()
        )
        _prompt_registry[func.__name__] = PromptRecord(
            name=func.__name__, domain=domain, registered=registered, multi_host=multi_host
        )
        if not registered:
            return func
        return mcp.prompt(description=description)(func)

    return decorator
