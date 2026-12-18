"""The MCP server itself: the registration decorators, the tool catalog and the shared plumbing.

`tool`, `prompt` and `resource` here are what every module in `tools/` decorates with, and what
`pyproject.toml`'s ruff `ignore-decorators` names - an advertised docstring is governed by the
AI-consumer rules rather than by the docstring convention.
"""

# MCP server singleton plus the central tool-registration helper.
#
# Tool modules import `tool` from here (never `mcp` directly) and decorate with `@tool()`.
# That indirection lets one place own (a) the read-only / destructive classification of every
# tool, (b) the two env switches that decide what gets registered, and (c) the ToolAnnotations
# attached to each registered tool. `mcp` is still exported for `@mcp.prompt` / `@mcp.resource`.

import functools
import inspect
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, NoReturn, cast

import docker.errors
import httpx
import paramiko
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.mcpserver.utilities.types import Audio, Image
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel

import docker_mcp._hosts as _hosts
from docker_mcp._env import env_flag, read_env
from docker_mcp._json_text import compact_json
from docker_mcp.redaction import settings as redaction_settings
from docker_mcp.redaction import wire as redaction_wire
from docker_mcp.exceptions import DockerMcpError, HostGuardError, RemoteFailureError, ToolInputError

mcp = MCPServer("docker-mcp-server")


class ToolCategory(Enum):
    """How a tool affects state - drives both ToolAnnotations and the read-only env switches.

    Attributes:
        READ_ONLY: reads state and changes nothing.
        MUTATING: changes state without destroying anything.
        DESTRUCTIVE: removes or replaces something that cannot be recovered.
    """

    READ_ONLY = "read_only"  # no state change: queries, log/data reads, scans
    MUTATING = "mutating"  # changes state but does not destroy data
    DESTRUCTIVE = "destructive"  # removes/destroys data, kills a process, or prunes


# Central classification of every @tool. Auditable in one place and consumed by both the
# read-only env switches (what to register) and the ToolAnnotations we attach. Adding a tool
# without an entry here makes `tests/test_server.py::test_every_registered_tool_is_classified`
# fail, so the taxonomy can't silently drift.
TOOL_CATEGORIES: dict[str, ToolCategory] = {
    # system
    "system_ping": ToolCategory.READ_ONLY,
    "system_version": ToolCategory.READ_ONLY,
    "system_info": ToolCategory.READ_ONLY,
    "system_df": ToolCategory.READ_ONLY,
    "system_events": ToolCategory.READ_ONLY,
    "system_wait": ToolCategory.READ_ONLY,
    "host_list": ToolCategory.READ_ONLY,
    "system_login": ToolCategory.MUTATING,
    "system_logout": ToolCategory.MUTATING,
    "system_close": ToolCategory.MUTATING,
    "system_reconnect": ToolCategory.MUTATING,
    # containers
    "container_run": ToolCategory.MUTATING,
    "container_create": ToolCategory.MUTATING,
    "container_inspect": ToolCategory.READ_ONLY,
    "container_list": ToolCategory.READ_ONLY,
    "container_prune": ToolCategory.DESTRUCTIVE,
    "container_start": ToolCategory.MUTATING,
    "container_stop": ToolCategory.MUTATING,
    "container_restart": ToolCategory.MUTATING,
    "container_kill": ToolCategory.DESTRUCTIVE,
    "container_pause": ToolCategory.MUTATING,
    "container_unpause": ToolCategory.MUTATING,
    "container_remove": ToolCategory.DESTRUCTIVE,
    "container_logs": ToolCategory.READ_ONLY,
    "container_stats": ToolCategory.READ_ONLY,
    "container_top": ToolCategory.READ_ONLY,
    "container_exec": ToolCategory.MUTATING,
    "container_commit": ToolCategory.MUTATING,
    "container_diff": ToolCategory.READ_ONLY,
    "container_rename": ToolCategory.MUTATING,
    "container_update": ToolCategory.MUTATING,
    "container_export": ToolCategory.MUTATING,  # can write a file on the server host (dest_path)
    "container_archive_get": ToolCategory.READ_ONLY,
    "container_archive_get_to_file": ToolCategory.MUTATING,  # writes a file on the server host
    "container_archive_put": ToolCategory.MUTATING,
    # images
    "image_build": ToolCategory.MUTATING,
    "image_inspect": ToolCategory.READ_ONLY,
    "image_registry_data": ToolCategory.READ_ONLY,
    "image_list": ToolCategory.READ_ONLY,
    "image_pull": ToolCategory.MUTATING,
    "image_push": ToolCategory.MUTATING,
    "image_remove": ToolCategory.DESTRUCTIVE,
    "image_search": ToolCategory.READ_ONLY,
    "image_prune": ToolCategory.DESTRUCTIVE,
    "image_load": ToolCategory.MUTATING,
    "image_import": ToolCategory.MUTATING,
    "image_save": ToolCategory.MUTATING,  # can write a file on the server host (dest_path)
    "image_tag": ToolCategory.MUTATING,
    "image_history": ToolCategory.READ_ONLY,
    # networks
    "network_create": ToolCategory.MUTATING,
    "network_inspect": ToolCategory.READ_ONLY,
    "network_list": ToolCategory.READ_ONLY,
    "network_prune": ToolCategory.DESTRUCTIVE,
    "network_remove": ToolCategory.DESTRUCTIVE,
    "network_connect": ToolCategory.MUTATING,
    "network_disconnect": ToolCategory.MUTATING,
    # volumes
    "volume_create": ToolCategory.MUTATING,
    "volume_inspect": ToolCategory.READ_ONLY,
    "volume_list": ToolCategory.READ_ONLY,
    "volume_prune": ToolCategory.DESTRUCTIVE,
    "volume_remove": ToolCategory.DESTRUCTIVE,
    # configs
    "config_create": ToolCategory.MUTATING,
    "config_inspect": ToolCategory.READ_ONLY,
    "config_list": ToolCategory.READ_ONLY,
    "config_remove": ToolCategory.DESTRUCTIVE,
    # secrets
    "secret_create": ToolCategory.MUTATING,
    "secret_inspect": ToolCategory.READ_ONLY,
    "secret_list": ToolCategory.READ_ONLY,
    "secret_remove": ToolCategory.DESTRUCTIVE,
    # nodes
    "node_inspect": ToolCategory.READ_ONLY,
    "node_list": ToolCategory.READ_ONLY,
    "node_update": ToolCategory.MUTATING,
    "node_remove": ToolCategory.DESTRUCTIVE,
    # services
    "service_create": ToolCategory.MUTATING,
    "service_inspect": ToolCategory.READ_ONLY,
    "service_list": ToolCategory.READ_ONLY,
    "service_update": ToolCategory.MUTATING,
    "service_remove": ToolCategory.DESTRUCTIVE,
    "service_ps": ToolCategory.READ_ONLY,
    "service_logs": ToolCategory.READ_ONLY,
    "service_scale": ToolCategory.MUTATING,
    "service_rollback": ToolCategory.MUTATING,
    # swarm
    "swarm_init": ToolCategory.MUTATING,
    "swarm_join": ToolCategory.MUTATING,
    "swarm_leave": ToolCategory.DESTRUCTIVE,
    "swarm_update": ToolCategory.MUTATING,
    "swarm_inspect": ToolCategory.READ_ONLY,
    "swarm_unlock": ToolCategory.MUTATING,
    "swarm_unlock_key": ToolCategory.READ_ONLY,
    "swarm_join_tokens": ToolCategory.READ_ONLY,
    # plugins
    "plugin_inspect": ToolCategory.READ_ONLY,
    "plugin_install": ToolCategory.MUTATING,
    "plugin_list": ToolCategory.READ_ONLY,
    "plugin_configure": ToolCategory.MUTATING,
    "plugin_disable": ToolCategory.MUTATING,
    "plugin_enable": ToolCategory.MUTATING,
    "plugin_remove": ToolCategory.DESTRUCTIVE,
    "plugin_upgrade": ToolCategory.MUTATING,
    # compose
    "compose_up": ToolCategory.MUTATING,
    "compose_down": ToolCategory.DESTRUCTIVE,
    "compose_ps": ToolCategory.READ_ONLY,
    "compose_logs": ToolCategory.READ_ONLY,
    "compose_config": ToolCategory.READ_ONLY,
    "compose_build": ToolCategory.MUTATING,
    "compose_pull": ToolCategory.MUTATING,
    "compose_restart": ToolCategory.MUTATING,
    "compose_stop": ToolCategory.MUTATING,
    "compose_start": ToolCategory.MUTATING,
    "compose_run": ToolCategory.MUTATING,
    "compose_exec": ToolCategory.MUTATING,
    "compose_list": ToolCategory.READ_ONLY,
    "compose_images": ToolCategory.READ_ONLY,
    "compose_port": ToolCategory.READ_ONLY,
    "compose_top": ToolCategory.READ_ONLY,
    "compose_cp": ToolCategory.MUTATING,
    "compose_kill": ToolCategory.DESTRUCTIVE,
    "compose_pause": ToolCategory.MUTATING,
    "compose_unpause": ToolCategory.MUTATING,
    # stack (Compose-on-Swarm; deploy via the CLI, the rest via docker-py)
    "stack_deploy": ToolCategory.MUTATING,
    "stack_list": ToolCategory.READ_ONLY,
    "stack_ps": ToolCategory.READ_ONLY,
    "stack_services": ToolCategory.READ_ONLY,
    "stack_remove": ToolCategory.DESTRUCTIVE,
    # context
    "context_list": ToolCategory.READ_ONLY,
    "context_inspect": ToolCategory.READ_ONLY,
    "context_create": ToolCategory.MUTATING,
    "context_use": ToolCategory.MUTATING,
    "context_remove": ToolCategory.DESTRUCTIVE,
    # buildx
    "buildx_build": ToolCategory.MUTATING,
    "buildx_bake": ToolCategory.MUTATING,
    "buildx_imagetools_inspect": ToolCategory.READ_ONLY,
    "buildx_imagetools_create": ToolCategory.MUTATING,
    "buildx_list": ToolCategory.READ_ONLY,
    "buildx_history_list": ToolCategory.READ_ONLY,
    "buildx_history_inspect": ToolCategory.READ_ONLY,
    "buildx_inspect": ToolCategory.READ_ONLY,
    "buildx_du": ToolCategory.READ_ONLY,
    "buildx_prune": ToolCategory.DESTRUCTIVE,
    "buildx_create": ToolCategory.MUTATING,
    "buildx_use": ToolCategory.MUTATING,
    "buildx_remove": ToolCategory.DESTRUCTIVE,
    # scout
    "scout_cves": ToolCategory.READ_ONLY,
    "scout_quickview": ToolCategory.READ_ONLY,
    "scout_recommendations": ToolCategory.READ_ONLY,
    "scout_compare": ToolCategory.READ_ONLY,
    "scout_sbom": ToolCategory.READ_ONLY,
    # registry (HTTPS, no daemon)
    "registry_tags": ToolCategory.READ_ONLY,
    "registry_manifest": ToolCategory.READ_ONLY,
    "registry_image_config": ToolCategory.READ_ONLY,
    "hub_tags": ToolCategory.READ_ONLY,
    "hub_repo_info": ToolCategory.READ_ONLY,
    "hub_rate_limit": ToolCategory.READ_ONLY,
    # docs and catalog (no domain - always registered, see _NO_DOMAIN_TOOLS)
    "docs_lookup": ToolCategory.READ_ONLY,
    "tool_list": ToolCategory.READ_ONLY,
}

# Destructive tools whose effect is idempotent - re-running has no additional effect (the targets
# are already gone). Surfaced via ToolAnnotations.idempotent_hint so clients can treat retries as safe.
_IDEMPOTENT_TOOLS = frozenset({"container_prune", "image_prune", "network_prune", "volume_prune", "buildx_prune"})

# The optional per-call parameter that selects which configured host a daemon-targeting tool acts on.
_HOST_PARAM = "host"

# Tools that take a `host` param but are client-connection control, not daemon writes: they're exempt
# from the "host required for writes" rule and the (ro)-host refusal (you must be able to close/reconnect
# a read-only host's client, and login/logout touch an in-process cache). The unknown-host check still
# applies to them. They are MUTATING in TOOL_CATEGORIES but never mutate daemon state.
_CONNECTION_CONTROL = frozenset({"system_close", "system_reconnect", "system_login", "system_logout"})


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
# A tool's domain is its defining module under docker_mcp.tools (e.g. containers, compose, scout), so a
# user who never touches swarm can drop the whole swarm/services/nodes/configs/secrets surface from the
# tool list the client has to reason about. This filters *registration*, not classification - disabled
# tools still appear in the tool-catalog resource so the choice is auditable.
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
# What the switch asked for and was refused; disable_switch_warnings() and the catalog report it.
IGNORED_DISABLED_DOMAINS: frozenset[str] = _REQUESTED_DISABLED_DOMAINS & ALWAYS_ON_DOMAINS
# The effective set every gate reads, so an always-on domain needs no special case anywhere else.
DISABLED_DOMAINS = _REQUESTED_DISABLED_DOMAINS - ALWAYS_ON_DOMAINS


@dataclass(frozen=True)
class ToolRecord:
    """What the `@tool()` decorator saw for one tool: its taxonomy and whether it actually registered.

    Attributes:
        name: the tool's advertised name.
        domain: the module it came from, or None.
        category: its ToolCategory.
        registered: whether the switches actually registered it.
        summary: the first line of its docstring.
        params: its parameter names.
    """

    name: str
    domain: str | None
    category: ToolCategory
    registered: bool
    # Captured at registration so a catalog query needs no reach-in to MCPServer's tool manager:
    # `summary` is the docstring's first line (the one-liner a briefing shows instead of a full
    # definition), `params` the declared parameter names (so "which tools take a host?" is answerable).
    summary: str = ""
    params: tuple[str, ...] = ()


# Every tool the `@tool()` decorator has processed this run, whether or not it was registered (the
# restrictive modes and domain switch skip registration). `_seen_tool_names` keeps the drift test's
# simple set comparison; `_tool_registry` carries the richer per-tool record the catalog resource renders.
_seen_tool_names: set[str] = set()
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


# Prompts processed by `@prompt()` this run (registered or skipped by DOCKER_MCP_SERVER_DISABLE), plus the
# doc-resource section -> domain map that resources.py registers at import. Both let tool_catalog()
# report the prompts and doc sections a domain switch hides, so the non-tool surface is auditable too.
_prompt_registry: dict[str, PromptRecord] = {}
_resource_domains: dict[str, str] = {}


def register_resource_domains(section_to_domain: dict[str, str]) -> None:
    """Record which doc-resource sections belong to which domain (called by resources.py at import).

    Args:
        section_to_domain: resource section to the domain that owns it
    """
    _resource_domains.update(section_to_domain)


def is_domain_disabled(domain: str | None) -> bool:
    """True if a (non-None) domain is currently dropped by DOCKER_MCP_SERVER_DISABLE.

    Reads the live set, so it reflects test monkeypatching of DISABLED_DOMAINS, unlike the
    import-time tool and prompt gating.

    Args:
        domain: the domain to test, or None

    Returns:
        bool: True when that domain is disabled
    """
    return domain is not None and domain in DISABLED_DOMAINS


# Tools with no domain at all - never gated by DOCKER_MCP_SERVER_DISABLE, since their value doesn't
# correspond to a specific Docker feature area being enabled/disabled. Mirrors `@prompt(domain=None)`'s
# identical "cross-cutting, always available" semantics for prompts (see `docs_lookup` in resources.py).
_NO_DOMAIN_TOOLS: frozenset[str] = frozenset({"docs_lookup", "tool_list"})


def _domain_for(func: Callable) -> str | None:
    """Derive a tool's domain from its defining module: docker_mcp.tools.containers -> 'containers'.

    Returns None for `_NO_DOMAIN_TOOLS` members, which then never get gated by
    DOCKER_MCP_SERVER_DISABLE (see `_domain_enabled`'s call sites).

    Args:
        func: the decorated function

    Returns:
        str or None: the module it came from, or None when it has none
    """
    if func.__name__ in _NO_DOMAIN_TOOLS:
        return None
    return (func.__module__ or "").rsplit(".", 1)[-1]


def _should_register(category: ToolCategory, *, readonly: bool, no_destructive: bool) -> bool:
    """Decide whether a tool of `category` is registered under the given category-switch state.

    Args:
        category: the tool's category
        readonly: whether the read-only switch is set
        no_destructive: whether the no-destructive switch is set

    Returns:
        bool: True when this tool registers under those switches
    """
    if readonly:
        return category is ToolCategory.READ_ONLY
    if no_destructive:
        return category is not ToolCategory.DESTRUCTIVE
    return True


def _domain_enabled(domain: str, disabled: frozenset[str]) -> bool:
    """Decide whether a tool's domain survives the DOCKER_MCP_SERVER_DISABLE switch.

    Args:
        domain: the domain to test
        disabled: the disabled domain names

    Returns:
        bool: True when that domain is not disabled
    """
    return domain not in disabled


def _summary_for(func: Callable[..., Any]) -> str:
    """First line of a tool's docstring -- the one-liner a catalog row carries instead of the full text.

    The house docstring format puts a standalone summary sentence first, so the first non-empty line
    is the summary by construction. Returns "" for an undocumented tool rather than raising, since a
    missing summary should degrade the catalog row, not prevent registration.

    Args:
        func: the decorated function

    Returns:
        str: the docstring's first line, or empty for an undocumented tool
    """
    for line in (func.__doc__ or "").strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


# Words a plain-language query carries that say nothing about which tool is wanted. Matching is by
# substring, so left in they would hit almost every tool ("the" is inside "other") and bury the real
# matches. Deliberately short: a Docker verb that happens to be common English ("list", "show",
# "run") is a real search term and must stay out of this set. Single characters are dropped
# separately. Two-letter words are listed one by one rather than dropped by length, because the
# docker CLI's own vocabulary is full of them (`ps`, `cp`, `df`, `rm`, `up`).
_KEYWORD_FILLER = frozenset(
    "about all and any are can does each every for from have how into its not off one that the their "
    "them then this what when which who why will with you your "
    "an as at be by do if in is it me my of on or so to we".split()
)
# Endings trimmed so a word finds its other forms: "failing" also tries "fail", "tasks" tries "task".
# Crude on purpose - the search errs towards returning too much rather than missing the tool.
_KEYWORD_SUFFIXES = ("ing", "ed", "es", "s")


def _keyword_terms(keyword: str) -> list[tuple[str, ...]]:
    """Split a `tool_list` keyword into search terms, each with the forms it may match as.

    Args:
        keyword: the caller's keyword, one word or several separated by whitespace

    Returns:
        list[tuple[str, ...]]: one tuple per distinct usable word, holding the word and its trimmed form; empty when
            every word was filler or a single character
    """
    terms: list[tuple[str, ...]] = []
    seen: set[str] = set()
    for word in keyword.lower().split():
        if len(word) < 2 or word in _KEYWORD_FILLER or word in seen:
            continue
        seen.add(word)
        forms = [word]
        for suffix in _KEYWORD_SUFFIXES:
            stem = word.removesuffix(suffix)
            if stem != word and len(stem) >= 3:
                forms.append(stem)
                break
        terms.append(tuple(forms))
    return terms


def _keyword_rank(record: ToolRecord, terms: list[tuple[str, ...]]) -> tuple[int, int, int] | None:
    """How well one tool matches the search terms, or None if it matches none of them.

    Args:
        record: the tool's registry record
        terms: the output of `_keyword_terms`

    Returns:
        tuple[int, int, int] | None: (terms matched anywhere, terms matched in the name, terms matched in the summary),
            larger is better; None when no term matches the name, summary or a parameter name
    """
    name = record.name.lower()
    summary = record.summary.lower()
    params = [param.lower() for param in record.params]
    anywhere = in_name = in_summary = 0
    for forms in terms:
        name_hit = any(form in name for form in forms)
        summary_hit = any(form in summary for form in forms)
        if name_hit or summary_hit or any(form in param for form in forms for param in params):
            anywhere += 1
            in_name += name_hit
            in_summary += summary_hit
    return (anywhere, in_name, in_summary) if anywhere else None


def query_catalog(
    domain: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
) -> dict[str, Any]:
    """Registered tools matching the given filters, as compact rows.

    Only registered tools are listed. A tool dropped by a read-only switch or a disabled domain is
    absent rather than present-and-flagged: advertising a capability the server will refuse leaks its
    existence and invites a bypass attempt. What each domain is *hiding* is still visible in
    aggregate through `hidden_by_configuration`, so the configuration stays auditable without naming
    the tools it removed.

    Args:
        domain: Exact domain name to restrict to, or None for every domain
        category: Exact category value ("read_only"/"mutating"/"destructive"), or None for all
        keyword: One or more case-insensitive words, each matched as a substring of the name, summary and parameter
            names; a tool matching any word is returned, tools matching more words first

    Returns:
        dict: {"matched", "tools", "domains", "no_domain", "hidden_by_configuration", "configuration_warnings",
            "switches", "filters"}. `domains` and `hidden_by_configuration` are keyed by real domain names only;
            `no_domain` counts the always-registered domain-less tools, whose rows carry `domain: None` and which
            no `domain=` value selects. `configuration_warnings` is a list of sentences about a
            DOCKER_MCP_SERVER_DISABLE mistake or a redaction setting weaker than it looks, empty when sound.
            `filters` echoes the arguments, plus `keyword_terms`: the words the keyword was actually searched for.
    """
    # Any word may match, ranked by how many do: an agent's words for a job rarely all appear in the
    # summary of the tool that does it, so requiring every word would miss more than it filters out.
    # A keyword made only of filler searches for nothing and matches nothing, rather than everything.
    terms = _keyword_terms(keyword) if keyword else None
    ranked: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    for record in sorted(_tool_registry.values(), key=lambda r: (r.domain or "", r.name)):
        if not record.registered:
            continue
        if domain is not None and record.domain != domain:
            continue
        if category is not None and record.category.value != category:
            continue
        rank = (0, 0, 0)
        if terms is not None:
            found = _keyword_rank(record, terms)
            if found is None:
                continue
            rank = found
        ranked.append(
            (
                rank,
                {
                    "name": record.name,
                    "domain": record.domain,
                    "category": record.category.value,
                    "summary": record.summary,
                },
            )
        )
    # A stable sort on the rank alone keeps the domain-then-name order within each rank.
    ranked.sort(key=lambda item: item[0], reverse=True)
    rows = [row for _, row in ranked]
    # Both maps are keyed by real domain names only, so every key is a value `domain=` accepts.
    # The `_NO_DOMAIN_TOOLS` are counted separately rather than under an empty-string key: "" is not
    # a domain, `domain=""` would match nothing (their rows carry `domain: None`), and offering it as
    # if it were selectable is the kind of near-miss that costs a caller a wasted call to discover.
    counts: dict[str, int] = {}
    no_domain = 0
    for record in _tool_registry.values():
        if not record.registered:
            continue
        if record.domain is None:
            no_domain += 1
        else:
            counts[record.domain] = counts.get(record.domain, 0) + 1
    hidden: dict[str, int] = {}
    for record in _tool_registry.values():
        # A domain-less tool cannot be hidden *by domain*; only a category switch could drop one, and
        # `switches` already reports that, so it would be misleading to attribute it to a domain here.
        if not record.registered and record.domain is not None:
            hidden[record.domain] = hidden.get(record.domain, 0) + 1
    return {
        "matched": len(rows),
        "tools": rows,
        # Always present, so a query matching nothing still shows what does exist to search instead.
        "domains": dict(sorted(counts.items())),
        "no_domain": no_domain,
        "hidden_by_configuration": dict(sorted(hidden.items())),
        # What the disable switch asked for and did not get; empty when it is fine.
        "configuration_warnings": configuration_warnings(),
        "switches": _switch_report(),
        "filters": {
            "domain": domain,
            "category": category,
            "keyword": keyword,
            "keyword_terms": [forms[0] for forms in terms] if terms is not None else None,
        },
    }


def _switch_report() -> dict[str, Any]:
    """The effective value of every server-wide switch, as tool_list and the tool catalog report them.

    Returns:
        dict: each switch by its environment variable name, plus the effective redaction settings
    """
    return {
        "DOCKER_MCP_SERVER_READONLY": READONLY,
        "DOCKER_MCP_SERVER_NO_DESTRUCTIVE": NO_DESTRUCTIVE,
        "DOCKER_MCP_SERVER_DISABLE": sorted(DISABLED_DOMAINS),
        **redaction_settings.report(),
    }


def tool_catalog() -> dict[str, Any]:
    """Snapshot of the tool surface.

    Which tools exist, their domain and category, and what the active env switches registered.
    Drives the `docker-mcp://tool-catalog` resource so a client can see the blast radius of each
    tool - and which whole domains a server has disabled - before calling anything.

    Returns:
        dict: the tool surface - every tool's domain and category, and which switches registered it
    """
    # `r.domain or ""` only affects sort order - the stored/reported domain stays None for the
    # handful of `_NO_DOMAIN_TOOLS` (e.g. docs_lookup), sorting before every named domain.
    records = sorted(_tool_registry.values(), key=lambda r: (r.domain or "", r.name))
    domains = sorted({r.domain for r in records}, key=lambda d: d or "")
    domain_summary = [
        {
            "domain": d,
            "total": sum(1 for r in records if r.domain == d),
            "registered": sum(1 for r in records if r.domain == d and r.registered),
        }
        for d in domains
    ]
    return {
        "switches": _switch_report(),
        # Disabled domains that match no known tool - usually a typo in DOCKER_MCP_SERVER_DISABLE.
        "unknown_disabled_domains": _unknown_disabled_domains(),
        # Domains DOCKER_MCP_SERVER_DISABLE named but cannot drop (see ALWAYS_ON_DOMAINS).
        "ignored_disabled_domains": sorted(IGNORED_DISABLED_DOMAINS),
        "domains": domain_summary,
        "tools": [
            {"name": r.name, "domain": r.domain, "category": r.category.value, "registered": r.registered}
            for r in records
        ],
        # The non-tool surface DOCKER_MCP_SERVER_DISABLE also affects: prompts tied to a disabled domain are
        # skipped, and doc-resource sections for a disabled domain are hidden from docker-docs://contents.
        "prompts": [
            {"name": r.name, "domain": r.domain, "registered": r.registered, "multi_host": r.multi_host}
            for r in sorted(_prompt_registry.values(), key=lambda r: r.name)
        ],
        "disabled_doc_sections": sorted(s for s, d in _resource_domains.items() if d in DISABLED_DOMAINS),
    }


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
    "containers": "run, logs, stats, exec, cp, commit",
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
    "system": "wait (healthy/exited/converged), info, df (disk usage), events, login, host_list",
}

# CLI- and swarm-tied caveats are only worth emitting when the relevant domains actually registered.
_CLI_DOMAINS = ("compose", "stack", "buildx", "scout", "context")
# The CLI-backed domains that fall back to running on an ssh:// host when no local CLI/plugin is
# installed. `context` is absent deliberately and permanently: its tools manage *this* host's CLI
# context registry, which a remote host knows nothing about.
_REMOTE_EXEC_DOMAINS = ("compose", "stack", "buildx", "scout")

# Claude Code cuts a server's `instructions` at 2,048 UTF-16 code units without telling the server or
# the model (anthropics/claude-code issues #39106 and #81268; not in its documentation). The router is
# ordered by what is worst to lose - how to find a tool first, the domain words next, the caveats last -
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
    """The names DOCKER_MCP_SERVER_DISABLE gives that no tool's domain matches - usually a typo.

    Unregistered records count as known, so a domain whose tools a read-only switch dropped is not
    mistaken for a typo. Read after every tool module has registered.

    Returns:
        list: the unknown names, sorted
    """
    return sorted(DISABLED_DOMAINS - {record.domain for record in _tool_registry.values() if record.domain})


def disable_switch_warnings() -> list[str]:
    """What DOCKER_MCP_SERVER_DISABLE asked for and did not get, worded for the operator who set it.

    Read after every tool module has registered, since "unknown" means no registered tool has that
    domain. Both cases leave the server running with a different surface from the one asked for, and
    the operator may not be watching stderr, so the same text also reaches the agent through the server
    instructions and `tool_list`.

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
            f"{'it' if len(unknown) == 1 else 'them'} (a typo?); the README and `tool_list` list the domains."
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

    The single source for the startup `WARNING` lines, `tool_list`'s `configuration_warnings`, and the
    pointer at the top of the instructions, because an MCP client rarely shows a server's stderr to
    anyone and the agent is often the only party who will see a warning this session.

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
        else {r.domain for r in _tool_registry.values() if r.registered}
    )

    lines = [
        "docker-mcp-server: Docker through docker-py and the docker CLI.",
        "",
    ]
    # Ahead of everything, so a client that cuts the text short still shows it: the operator asked for a
    # surface they did not get, and the agent is often the only party who will see that this session.
    # A fixed pointer, not the warnings themselves: the operator's own names would make the length
    # unbounded, and the longest rendering, this line included, has to stay under INSTRUCTIONS_CHAR_LIMIT
    # (held by tests/test_server.py). `tool_list` carries the full text in `configuration_warnings`.
    if configuration_warnings():
        lines += ["Server configuration warnings: see `tool_list`, tell the user.", ""]
    lines += [
        # First because it is the one thing an agent cannot work out for itself: what to do when its
        # client's own search misses. Name each tool by the occasion that should trigger it, not by why
        # it exists: "if your client can't read resources" tells every client that can to skip it.
        "Finding a tool: search for a word from the domains below; if that misses, call `tool_list` "
        "with a few words as `keyword` (best matches first; `matched: 0` means none exists). Call "
        "`docs_lookup` before guessing Compose/Dockerfile/bake syntax or an `extra_kwargs` key.",
        "",
        "Domains (and the words that find them):",
    ]
    lines += [f"- {domain} - {blurb}" for domain, blurb in _DOMAIN_BLURBS.items() if domain in present]

    # Most consequential first: a wrong host or a call that runs on another machine is worse than a
    # large payload or a missed filter.
    caveats = []
    if _hosts.is_multi():
        caveats.append(
            f"Multiple hosts are configured ({_hosts.labels()}): read-only tools default to the first; "
            "writes need an explicit `host`; `(ro)` hosts refuse writes, `(nd)` destructive calls."
        )
    if redaction_settings.any_redacted():
        # A pointer, not the rules: what applies differs per host (a read-only host writes no files), and
        # `host_list` says it for each, while every character here is paid by every session that has
        # redaction on.
        caveats.append("Credentials show as `[REDACTED:...]`; see `host_list`.")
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
    if present & {"containers", "images"}:
        caveats.append("Large output: `dest_path` or `container_archive_get_to_file` writes to disk.")
    if present & {"containers", "networks", "volumes", "services"}:
        caveats.append("`list_*(managed_only=True)` returns only what this server created.")
    if caveats:
        lines += ["", "Picking the right tool:"]
        lines += [f"- {c}" for c in caveats]

    lines += [
        "",
        "Multi-step jobs: prefer the matching MCP prompt.",
    ]
    return "\n".join(lines)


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


def _annotations_for(name: str, category: ToolCategory) -> ToolAnnotations:
    """Build the ToolAnnotations a client uses to auto-allow reads and gate destructive calls.

    Args:
        name: the tool's name
        category: the tool's category

    Returns:
        ToolAnnotations: the annotations advertised for that tool
    """
    return ToolAnnotations(
        title=_title_for(name),
        read_only_hint=category is ToolCategory.READ_ONLY,
        destructive_hint=category is ToolCategory.DESTRUCTIVE,
        idempotent_hint=True if name in _IDEMPOTENT_TOOLS else None,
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
    information-free, together ~18% of the advertised schema tokens:

    - **`title`** (~10%): pydantic stamps one on every property/`$def` (the title-cased field name,
      e.g. `cache_from` -> "Cache From") plus a top-level `<tool>Arguments` title - it duplicates the
      property name.
    - **nullable `anyOf`** (~7%): an `X | None` param emits `anyOf: [<X>, {"type": "null"}]`; the null
      branch is redundant with the field's optionality (absence from `required` + its `default`), so
      drop it - hoisting the sole remaining branch, or keeping a multi-branch `anyOf` minus the null.
      Gated on a sibling `default` so a (hypothetical) required nullable with no default is never
      collapsed to look non-nullable.
    - **`additionalProperties: true`** (~1%): the JSON Schema default - an explicit `true` says nothing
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


def _has_host_param(func: Callable) -> bool:
    """A tool is daemon-targeting iff its signature declares the `host` param.

    Registry, hub and context tools and host_list do not, so they are untouched by the host
    machinery.

    Args:
        func: the function to inspect

    Returns:
        bool: True when it takes a ``host`` parameter
    """
    return _HOST_PARAM in inspect.signature(func).parameters


def tool_usable_on(name: str, *, read_only: bool) -> bool:
    """Whether a tool is registered and would be allowed on a host, for describing that host to an agent.

    Registration already reflects `DOCKER_MCP_SERVER_DISABLE`, `DOCKER_MCP_SERVER_READONLY` and the
    tools withdrawn under global redaction; a read-only host additionally refuses every write.

    Args:
        name: the tool's name
        read_only: whether the host is marked `ro`

    Returns:
        bool: True when a call to the tool on that host would not be refused for what it is
    """
    if mcp._tool_manager.get_tool(name) is None:
        return False
    return not (read_only and _is_host_write(name, TOOL_CATEGORIES.get(name, ToolCategory.READ_ONLY)))


def _is_host_write(name: str, category: ToolCategory) -> bool:
    """A host-targeting *write*: a MUTATING or DESTRUCTIVE tool that is not connection-control.

    These require an explicit host in multi-host mode and refuse an (ro) host; everything else may
    default.

    Args:
        name: the tool's name, for the message
        category: the tool's category

    Returns:
        bool: True when the tool writes to the daemon
    """
    return category in (ToolCategory.MUTATING, ToolCategory.DESTRUCTIVE) and name not in _CONNECTION_CONTROL


def _is_host_destructive(name: str, category: ToolCategory) -> bool:
    """A host-targeting *destructive* call: a DESTRUCTIVE tool that is not connection-control.

    This is what the per-host (nd) marker blocks, while still allowing READ_ONLY and MUTATING
    calls.

    Args:
        name: the tool's name, for the message
        category: the tool's category

    Returns:
        bool: True when the tool destroys daemon state
    """
    return category is ToolCategory.DESTRUCTIVE and name not in _CONNECTION_CONTROL


def _host_param_description(name: str, category: ToolCategory) -> str:
    """The advertised `host` description in multi-host mode - the enum carries the valid labels.

    Args:
        name: the tool's name, for the message
        category: the tool's category

    Returns:
        str: the description advertised for the ``host`` parameter
    """
    if _is_host_write(name, category):
        return "Target host label (required when multiple hosts are configured)."
    return f"Target host label; omit to use the default ({_hosts.default().label!r})."


def _raise_read_only(name: str, label: str, category: ToolCategory) -> NoReturn:
    """Refuse a write to a host carrying the per-host (ro) marker.

    Distinct from the DOCKER_MCP_SERVER_READONLY switch, which drops write tools from the surface
    entirely.

    Args:
        name: the tool's name, for the message
        label: the host label that refused
        category: the tool's category

    Raises:
        HostGuardError: always; the message names the host and why it refused.
    """
    raise HostGuardError(
        f"{name}: host {label!r} is read-only (configured with the (ro) marker); refusing this "
        f"{category.value} operation. For a fully read-only server use DOCKER_MCP_SERVER_READONLY."
    )


def _raise_non_destructive(name: str, label: str, category: ToolCategory) -> NoReturn:
    """Refuse a DESTRUCTIVE call to a host carrying the per-host (nd) marker.

    Distinct from the DOCKER_MCP_SERVER_NO_DESTRUCTIVE switch, which drops destructive tools from
    the surface entirely.

    Args:
        name: the tool's name, for the message
        label: the host label that refused
        category: the tool's category

    Raises:
        HostGuardError: always; the message names the host and why it refused.
    """
    raise HostGuardError(
        f"{name}: host {label!r} is non-destructive (configured with the (nd) marker); refusing this "
        f"{category.value} operation. For a fully non-destructive server use DOCKER_MCP_SERVER_NO_DESTRUCTIVE."
    )


def _enforce_host_guard(name: str, category: ToolCategory, host: str | None) -> None:
    """Central call-time guard for a daemon-targeting tool.

    Wired whenever there is something to enforce: multiple hosts (host selection plus per-host
    (ro)/(nd) refusal) or a single host flagged (ro) or (nd). Raises when a write omits `host` in
    multi-host mode, when `host` is not a configured label, when a write targets an (ro) host, or
    when a destructive call targets an (nd) host. A host carrying both markers is refused by the
    (ro) check first - (ro) is strictly stronger, so (nd) never fires for it. Read-only and
    connection-control tools may omit `host` (None -> default / all).

    Args:
        name: the tool's name, for the message
        category: the tool's category
        host: the host label the call targeted, or None for the default

    Raises:
        HostGuardError: the host is flagged read-only, or non-destructive and this
            call is destructive.
    """
    known = _hosts.labels()
    write = _is_host_write(name, category)
    destructive = _is_host_destructive(name, category)
    if host is None:
        # Multi-host: a write must name its target. Single-host: the schema carries no host param to
        # pass, but an (ro)/(nd) default host must still refuse writes/destructive calls.
        if write and _hosts.is_multi():
            raise HostGuardError(
                f"{name}: 'host' is required when multiple hosts are configured; choose one of {known}."
            )
        if write and _hosts.is_read_only():
            _raise_read_only(name, _hosts.default().label, category)
        if destructive and _hosts.is_non_destructive():
            _raise_non_destructive(name, _hosts.default().label, category)
        return
    if host not in known:
        raise HostGuardError(f"{name}: unknown host {host!r}; configured hosts: {known}.")
    if write and _hosts.is_read_only(host):
        _raise_read_only(name, host, category)
    if destructive and _hosts.is_non_destructive(host):
        _raise_non_destructive(name, host, category)


def _apply_host_schema(parameters: Any, name: str, category: ToolCategory) -> None:
    """Display-only surgery on a daemon-targeting tool's advertised `host` property.

    Runs after _slim_schema; call-time validation runs off the separate fn_metadata, so this never
    changes behaviour.

    Single-host mode: drop `host` entirely so the schema is byte-for-byte today's (footprint-neutral).
    Multi-host mode: constrain `host` to an `enum` of the configured labels with a generated description,
    and for writes mark it required (advisory - the guard is the teeth) by adding it to `required` and
    dropping its default.

    Args:
        parameters: the advertised schema, modified in place
        name: the tool's name, for the message
        category: the tool's category
    """
    if not isinstance(parameters, dict):
        return
    properties = parameters.get("properties")
    if not isinstance(properties, dict) or _HOST_PARAM not in properties:
        return
    if not _hosts.is_multi():
        del properties[_HOST_PARAM]
        required = parameters.get("required")
        if isinstance(required, list) and _HOST_PARAM in required:
            required.remove(_HOST_PARAM)
            if not required:
                parameters.pop("required", None)
        return
    host_schema = properties[_HOST_PARAM]
    if not isinstance(host_schema, dict):
        return
    host_schema["enum"] = _hosts.labels()
    host_schema["description"] = _host_param_description(name, category)
    if _is_host_write(name, category):
        host_schema.pop("default", None)
        required = parameters.setdefault("required", [])
        if isinstance(required, list) and _HOST_PARAM not in required:
            required.append(_HOST_PARAM)


def _host_guard_needed() -> bool:
    """Whether daemon-targeting tools need the call-time host guard wrapped on.

    Two cases: multiple hosts (host selection plus per-host (ro)/(nd) refusal), or a single host
    flagged (ro) or (nd), which refuses writes and destructive calls even though the schema carries
    no host param. A single unrestricted host needs no guard - the footprint-neutral path.

    Returns:
        bool: True when any host is flagged, or several are configured
    """
    return _hosts.is_multi() or _hosts.is_read_only() or _hosts.is_non_destructive()


# The `[F: Callable[..., Any]]` type parameter on this and on `tool` below is what lets a decorator
# say "returns exactly what it was given". The bare `Callable` these used to return carries no
# parameter list, which silently disabled argument checking for every call to every decorated tool,
# in the tests as well as at internal call sites.
def _wrap_with_host_guard[F: Callable[..., Any]](func: F, name: str, category: ToolCategory) -> F:
    """Wrap a daemon-targeting tool so the host guard runs before it.

    Applies when `_host_guard_needed()` - multi-host, or a single host flagged (ro) or (nd).
    Preserves the signature so MCPServer builds the same schema and fn_metadata, and matches the
    function's sync/async-ness.

    Args:
        func: the tool function
        name: the tool's name, for the message
        category: the tool's category

    Returns:
        F: the function wrapped so the guard runs before it
    """
    signature = inspect.signature(func)

    def _host_of(args: tuple, kwargs: dict) -> str | None:
        try:
            bound = signature.bind_partial(*args, **kwargs)
        except TypeError:
            return kwargs.get(_HOST_PARAM)
        return bound.arguments.get(_HOST_PARAM)

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            _enforce_host_guard(name, category, _host_of(args, kwargs))
            return await func(*args, **kwargs)

        async_wrapper.__signature__ = signature  # pyright: ignore[reportAttributeAccessIssue]
        # cast because functools.wraps is opaque to the type checker: it produces a _Wrapped[...],
        # not the wrapped function's own type. The claim being made is true at run time -- the
        # signature assigned just above is the original's, which is exactly what callers and
        # MCPServer's schema builder see.
        return cast(F, async_wrapper)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _enforce_host_guard(name, category, _host_of(args, kwargs))
        return func(*args, **kwargs)

    wrapper.__signature__ = signature  # pyright: ignore[reportAttributeAccessIssue]
    return cast(F, wrapper)  # see the note on the async branch


# Set on every wrapper `_translate_failures` builds. `tests/test_server.py` walks the built server
# and fails any registered tool or resource whose callable lacks it, so a registration that bypasses
# the registrars is caught wherever it is written, including in a module that does not exist yet.
TRANSLATES_FAILURES = "docker_mcp_translates_failures"


# Failures raised by a library rather than by this code, and the project type whose meaning each
# one carries. Converting them here rather than at the ~106 call sites that touch the SDK is the
# whole point: a client only ever sees a message when the exception is a `ToolError`/`ResourceError`,
# and before this table the daemon's own "No such container: x", a registry's 401, and a CLI timeout
# all reached the model as `Error executing tool <name>` with the text withheld and a traceback
# logged at ERROR - the same failure the project-exception translation was written to prevent,
# left standing for the exceptions this server does not raise itself.
#
# Order matters and is load-bearing: `NotFound` subclasses `APIError` subclasses `DockerException`,
# so the narrower entry has to come first or every missing container reads as a daemon failure. That
# is the only place a narrow entry earns its keep - everywhere else the base is listed deliberately,
# because a leaf is only ever the one you happened to think of. `HTTPStatusError` was listed here
# once and every httpx timeout and connection failure went out generic as a result.
#
# So: when adding to this table, name the base of the family unless a subclass genuinely maps to a
# different project type, and put that subclass first when it does.
#
# `docker.errors.APIError` is also an `OSError` (via `requests`), so do not add `OSError` here
# expecting it to mean "a local file or socket problem": it would capture every daemon error too.
_LIBRARY_FAILURES: tuple[tuple[type[BaseException], type[DockerMcpError]], ...] = (
    # The caller named something the daemon does not have: an argument they can correct.
    (docker.errors.NotFound, ToolInputError),
    # Anything else the daemon or the SDK reports. Its own text is the useful part, so it travels.
    (docker.errors.DockerException, RemoteFailureError),
    # A URL that cannot be formed at all, which here means a caller-supplied registry or reference
    # that is not usable in one - a fixable argument, and not an `HTTPError` at all (it derives
    # straight from `Exception`), so it needs its own entry rather than riding the family below.
    (httpx.InvalidURL, ToolInputError),
    # Anything httpx reports: a 4xx/5xx from `raise_for_status()`, and equally a connection refused,
    # a DNS failure or a timeout, which never reach that call at all. The base rather than
    # `HTTPStatusError`, because both mean the same thing to a caller and naming the narrower one
    # left every transport failure arriving generic.
    (httpx.HTTPError, RemoteFailureError),
    # A CLI call that outran its bound. `run_docker` checks `returncode` itself rather than passing
    # `check=True`, so `TimeoutExpired` is the only member reached today - the base is named anyway,
    # for the same reason as above: the leaf is the one you happen to think of while reading the
    # code that raises it.
    (subprocess.SubprocessError, RemoteFailureError),
    # paramiko's failures on an ssh:// host: an unknown host key, refused authentication, a dropped
    # channel. docker-py lets them through unwrapped, so without this entry an agent saw only
    # `Error executing tool` for a host key it could have been told to verify.
    (paramiko.SSHException, RemoteFailureError),
)

_LIBRARY_FAILURE_TYPES: tuple[type[BaseException], ...] = tuple(exc for exc, _ in _LIBRARY_FAILURES)


def _as_project_failure(exc: BaseException) -> DockerMcpError:
    """The project exception a library failure corresponds to, carrying the library's own message.

    Only called for the types in `_LIBRARY_FAILURE_TYPES`, which is derived from the table above, so
    the fallback cannot be reached by any edit to the table: adding an entry adds it to both. It
    exists for the caller that invokes this directly with something outside the table, and names the
    class in its message rather than silently classifying it as something it is not.

    Args:
        exc: the exception raised by the compose or stack call

    Returns:
        DockerMcpError: the failure, typed for the project kind it came from
    """
    for library_type, project_type in _LIBRARY_FAILURES:
        if isinstance(exc, library_type):
            return project_type(str(exc))
    return DockerMcpError(f"{type(exc).__name__}: {exc}")


def _translate_failures[F: Callable[..., Any]](func: F, error_cls: type[ToolError] | type[ResourceError]) -> F:
    """Re-raise a `DockerMcpError` as the SDK error whose message the client is allowed to see.

    The SDK classifies a failure by type: `ToolError`/`ResourceError` keep their message and log at
    INFO, and everything else is a crash - the client gets `Error executing tool <name>` or `Error
    reading resource <uri>`, the original text is withheld, and a traceback is logged at ERROR. So a
    refusal raised as a bare `RuntimeError` reaches the model saying nothing it can act on.

    Two families are translated and nothing else. `DockerMcpError` - what this code raises
    deliberately. And the named library failures in `_LIBRARY_FAILURES`, because a daemon rejection,
    a registry status or a CLI timeout is equally deliberate from the caller's side and its text is
    equally useful; leaving them out meant the majority of real failures still arrived generic.
    Never `Exception`: a bug dressed as a deliberate refusal loses its traceback and puts internal
    text on the wire, which is what the SDK's rule exists to prevent.

    Preserves the signature (the SDK builds the input schema from it) and the sync/async-ness (the
    SDK decides whether to await by asking `is_async_callable`), the same way `_wrap_with_host_guard`
    does and for the same reasons.

    Args:
        func: the tool or resource function
        error_cls: the SDK error to re-raise as

    Returns:
        F: the function wrapped so anticipated failures keep their message
    """
    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await func(*args, **kwargs)
            except DockerMcpError as exc:
                raise error_cls(str(exc)) from exc
            except _LIBRARY_FAILURE_TYPES as exc:
                raise error_cls(str(_as_project_failure(exc))) from exc

        async_wrapper.__signature__ = inspect.signature(func)  # pyright: ignore[reportAttributeAccessIssue]
        # After functools.wraps, which copies the wrapped function's __dict__ and would drop this.
        setattr(async_wrapper, TRANSLATES_FAILURES, True)
        # cast for the same reason as _wrap_with_host_guard: functools.wraps is opaque to the type
        # checker, and the signature assigned above is the original's.
        return cast(F, async_wrapper)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except DockerMcpError as exc:
            raise error_cls(str(exc)) from exc
        except _LIBRARY_FAILURE_TYPES as exc:
            raise error_cls(str(_as_project_failure(exc))) from exc

    wrapper.__signature__ = inspect.signature(func)  # pyright: ignore[reportAttributeAccessIssue]
    setattr(wrapper, TRANSLATES_FAILURES, True)
    return cast(F, wrapper)  # see the note on the async branch


# Set on every wrapper `_compact_results` builds, holding the conversion it was given.  tests/test_json_text.py
# walks the built server and fails any registered tool without it, or whose conversion was never filled in,
# which is how a bypass of `@tool()` or a change in the SDK internals the conversion comes from shows up.
COMPACTS_RESULTS = "docker_mcp_compacts_results"


def _is_content(result: Any) -> bool:
    """Whether a tool result is content the SDK renders as itself rather than data it renders as JSON.

    A string, an `Image`/`Audio`, or any MCP type (a content block, a whole `CallToolResult`), alone or in
    a list.  No tool here returns any of these but a string today; the rest are passed through untouched
    so one that starts to keeps the SDK's handling.

    Args:
        result: the value a tool returned

    Returns:
        bool: True when the SDK's own conversion should handle the value unchanged
    """
    items = result if isinstance(result, list | tuple) else (result,)
    return result is None or any(isinstance(item, str | BaseModel | Image | Audio) for item in items)


def _compact_results[F: Callable[..., Any]](func: F, conversion: dict[str, Callable[[Any], Any]]) -> F:
    """Return a tool's data as one compact JSON text block, keeping the SDK's structured content.

    The SDK renders a returned value as indented JSON text, and a list as one text block per item, so a
    client reading the text pays for the indentation and gets an empty list as no block at all.  Here
    the SDK's own conversion still builds the result, structured content and its output-schema
    validation included, and only the text is replaced: the whole value as compact JSON in one block.
    The SDK passes a returned `CallToolResult` through, checking its structured content against the
    output schema again.

    `conversion` is filled in once the tool is registered, because the conversion belongs to the
    registered tool; until then, or if it cannot be found, the value goes to the SDK unchanged.

    Preserves the signature and the sync/async-ness for the same reasons `_translate_failures` does.

    Args:
        func: the tool function, already wrapped by the redaction wire
        conversion: holds the registered tool's `convert_result` under "convert"

    Returns:
        F: the function wrapped so its data reaches the client as compact JSON
    """

    def finish(result: Any) -> Any:
        convert = conversion.get("convert")
        if convert is None or _is_content(result):
            return result
        converted = convert(result)
        if not isinstance(converted, CallToolResult):
            return converted
        return converted.model_copy(update={"content": [TextContent(type="text", text=compact_json(result))]})

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            return finish(await func(*args, **kwargs))

        async_wrapper.__signature__ = inspect.signature(func)  # pyright: ignore[reportAttributeAccessIssue]
        setattr(async_wrapper, COMPACTS_RESULTS, conversion)
        return cast(F, async_wrapper)  # see the note in _translate_failures

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return finish(func(*args, **kwargs))

    wrapper.__signature__ = inspect.signature(func)  # pyright: ignore[reportAttributeAccessIssue]
    setattr(wrapper, COMPACTS_RESULTS, conversion)
    return cast(F, wrapper)


def _bytes_only_in_band_under_global_redaction(name: str) -> bool:
    """Whether a tool returns only raw bytes and redaction is on for every host, so it is not registered.

    A disabled capability is not registered rather than registered-and-refusing.  Per-host redaction
    cannot do the same, since the tool is still needed for the other hosts; the wire refuses it there.

    Args:
        name: the tool's name

    Returns:
        bool: True for a byte tool with no file form while `DOCKER_MCP_SERVER_REDACT` is on
    """
    return (
        redaction_settings.enabled_globally()
        and name in redaction_wire.BYTE_TOOLS
        and redaction_wire.BYTE_TOOLS[name] is None
    )


def _require_byte_destination_under_global_redaction(parameters: dict, name: str) -> None:
    """Advertise a byte tool's file destination as required while every host is redacted.

    Display only, like the other schema surgery: the in-band form is refused at call time by the wire.

    Args:
        parameters: the tool's advertised input schema, edited in place
        name: the tool's name
    """
    destination = redaction_wire.BYTE_TOOLS.get(name)
    if destination and redaction_settings.enabled_globally() and destination in parameters.get("properties", {}):
        required = parameters.setdefault("required", [])
        if destination not in required:
            required.append(destination)


def tool[F: Callable[..., Any]](**kwargs: Any) -> Callable[[F], F]:
    """Register an @mcp.tool with central classification - the drop-in `@tool()` every tool module uses.

    The tool's category comes from TOOL_CATEGORIES (defaulting to MUTATING, the safe assumption, for
    anything unclassified) and its domain from the defining module. We skip registration when a
    read-only env switch forbids the category or DOCKER_MCP_SERVER_DISABLE drops the domain, and otherwise
    attach the matching ToolAnnotations.

    Args:
        **kwargs: passed to the SDK's own tool decorator

    Returns:
        Callable: a decorator registering the function it wraps as a tool
    """

    def decorator(func: F) -> F:
        name = func.__name__
        domain = _domain_for(func)
        category = TOOL_CATEGORIES.get(name, ToolCategory.MUTATING)
        registered = (
            _should_register(category, readonly=READONLY, no_destructive=NO_DESTRUCTIVE)
            and (domain is None or _domain_enabled(domain, DISABLED_DOMAINS))
            and not _bytes_only_in_band_under_global_redaction(name)
        )
        _seen_tool_names.add(name)
        _tool_registry[name] = ToolRecord(
            name=name,
            domain=domain,
            category=category,
            registered=registered,
            summary=_summary_for(func),
            params=tuple(inspect.signature(func).parameters),
        )
        if not registered:
            return func
        # Daemon-targeting tools (those declaring a `host` param) get a call-time host guard when there's
        # something to enforce - multiple hosts, or a single host flagged (ro); wrap before registering so
        # MCPServer builds the schema from the wrapper, whose signature mirrors the original. A single
        # writable host (and host-agnostic tools) register func unchanged.
        target = func
        if _has_host_param(func) and _host_guard_needed():
            target = _wrap_with_host_guard(func, name, category)
        # Register the translated wrapper, but leave `target` - the untranslated one - as what this
        # decorator returns. The translation is a wire concern: a client must be told why a call was
        # refused, while an internal caller (another tool, or a test) wants the project type it can
        # branch on. `mcp.tool()` returns its argument unchanged, so registering one callable and
        # returning the other is the whole of the difference. Translating outermost carries a
        # host-guard refusal across as well as one raised by the tool body.
        # Redaction outside the translation, because that is where a failure becomes the text a client
        # sees; it judges each call by the host it reaches.
        scope = (
            redaction_wire.Scope.NO_DAEMON
            if name in redaction_wire.NO_DAEMON_TOOLS
            else redaction_wire.Scope.HOST_ARGUMENT
        )
        # Outermost of all, the compact rendering: data becomes text only once redaction has finished with it.
        conversion: dict[str, Callable[[Any], Any]] = {}
        mcp.tool(annotations=_annotations_for(name, category), **kwargs)(
            _compact_results(
                redaction_wire.wrap(
                    _translate_failures(target, ToolError),
                    name,
                    scope,
                    ToolError,
                    # A connection-control tool must work on a host whose client is wedged, which a harvest
                    # first would fail on, and returns no daemon data a harvest could add to.
                    harvest=name not in _CONNECTION_CONTROL,
                    # Every tool that is not read-only has markers in its arguments swapped back, connection
                    # control included: logging in with a credential read from the daemon is legitimate.
                    writes=category is not ToolCategory.READ_ONLY,
                    guarded=_is_host_write(name, category),
                    # A CLI-backed tool puts its arguments on the docker CLI's command line, where a credential
                    # is refused unless it reaches the CLI through its environment.
                    command_line=domain in _CLI_DOMAINS,
                ),
                conversion,
            )
        )
        # Slim the advertised input schema (drop information-free titles, nullable-anyOf null branches,
        # and redundant `additionalProperties: true`), then apply the host-param surgery (enum + required
        # in multi-host, or strip it in single-host), and hand the compact rendering the tool's own result
        # conversion. All of it reaches into MCPServer internals (`_tool_manager.get_tool(...)`); guard it
        # so a future MCPServer refactor degrades to "schema not slimmed" and "results indented" (tests
        # catch both) rather than crashing the server at import time.
        try:
            registered_tool = mcp._tool_manager.get_tool(kwargs.get("name") or name)
        except AttributeError, KeyError:
            registered_tool = None
        if registered_tool is not None:
            conversion["convert"] = registered_tool.fn_metadata.convert_result
        parameters = registered_tool.parameters if registered_tool is not None else None
        if isinstance(parameters, dict):
            _slim_schema(parameters)
            _apply_host_schema(parameters, name, category)
            _require_byte_destination_under_global_redaction(parameters, name)
        return target

    return decorator


def resource[F: Callable[..., Any]](uri: str, *, scope: redaction_wire.Scope, **kwargs: Any) -> Callable[[F], F]:
    """Register an `@mcp.resource` whose anticipated failures keep their message.

    The `@resource()` every resource registration uses, decorator or call form.

    The SDK applies the same type rule to a read as to a tool call: a `ResourceError` keeps its
    message and logs at INFO, and anything else becomes `Error reading resource <uri>` with the text
    withheld and a traceback logged at ERROR. Without the translation an unusable path, a disabled
    domain and a bug in this server are indistinguishable to a client, which is a poor answer for a
    URI it attached as context.

    Like `@tool()`, the translated wrapper is registered while the plain function is returned, so an
    internal caller still gets the project type. Applies to a template as well as a static resource:
    the SDK routes both through `read_resource`, and a template's own creation failure is classified
    the same way.

    Args:
        uri: the resource URI or URI template, passed straight to `mcp.resource`
        scope: which host its body belongs to, for redaction; required, so a new resource has to decide
        **kwargs: passed to `mcp.resource` (name, title, description, mime_type, ...)

    Returns:
        Callable: a decorator registering the function as a resource
    """

    def decorator(func: F) -> F:
        json_text = kwargs.get("mime_type") == "application/json"
        mcp.resource(uri, **kwargs)(
            redaction_wire.wrap(
                _translate_failures(func, ResourceError), uri, scope, ResourceError, json_text=json_text
            )
        )
        return func

    return decorator


def prompt(description: str, *, domain: str | None = None, multi_host: bool = False) -> Callable[[Callable], Callable]:
    """Register an `@mcp.prompt`, honoring DOCKER_MCP_SERVER_DISABLE - the `@prompt()` every prompt module uses.

    A prompt tied to a feature area (`domain`) is skipped when that domain is disabled, so a server that
    drops e.g. `scout` doesn't keep prompts that steer the agent toward tools that are no longer
    registered. `domain=None` is for general / cross-domain prompts (doc lookup, prune, disk usage) that
    always register. A `multi_host=True` prompt registers only when 2+ hosts are configured (via
    DOCKER_MCP_SERVER_HOSTS), so a multi-host workflow prompt stays hidden in the common single-host case
    - the prompt-side parallel of the per-tool host param. Gating happens at import like `@tool()`, and
    the choice is recorded for tool_catalog().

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
