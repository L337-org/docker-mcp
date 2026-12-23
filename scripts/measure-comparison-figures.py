#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = ["tiktoken==0.13.0", "docker-mcp-server"]
#
# [tool.uv.sources]
# docker-mcp-server = { path = "../", editable = true }
# ///
r"""Regenerate every measured figure quoted in `MCP_VS_SKILLS.md`.

Run it from anywhere with `uv run scripts/measure-comparison-figures.py` (add `--json` for the
machine-readable form).  `uv` builds a throwaway environment from the header above, installing the
working tree editable, so what gets measured is always the checked-out code and never a published
release.  `tiktoken` is pinned here rather than in `pyproject.toml`'s dev group deliberately: it is
needed by this script alone, so a developer who never runs it pays nothing for it, and a tokenizer
bump becomes a visible one-line edit here rather than a silent lockfile change that moves every
figure at once.

RUN IT FROM THE 2.3.1 TAG.  It needs that version's tools and tool catalogue, which this branch no longer
has, and the document it serves still describes 2.x.

REPORT ONLY, BY DESIGN.  This script never edits `MCP_VS_SKILLS.md`.  A tool that can rewrite the
figures is a tool that can quietly launder a wrong number into the document, so correcting the
prose stays a reviewed human (or agent) edit, informed by this output.

NEVER A CI GATE, ALSO BY DESIGN.  Token figures move by a handful of tokens on any docstring edit,
so asserting them on every PR would fail constantly while telling nobody anything - noise, not
signal.  Drift is watched on a schedule instead, by the "MCP vs skills figure drift" routine in
`L337-org/claude-routines`, which judges whether a movement is worth republishing.  Please do not
promote this to a merge gate; the one thing here worth asserting mechanically (that the script and
the document describe the same configurations) already is, in `tests/test_skill.py`.

THE METHOD
==========
Counted with `tiktoken`'s `cl100k_base`, which is not Claude's tokenizer: absolute numbers carry
roughly +/-10-15%, and the ratios between them are the finding.

Each item is measured as a client receives it, meaning the wire form: `model_dump_json` with
`by_alias=True, exclude_none=True`, the same flags the `mcp` package itself uses when serialising a
response.  That matters for exactly one field today - a client is sent `inputSchema`, never the
`input_schema` spelling the Python attribute uses - and it accounts for the whole 111-token
difference between this script's tools figure and the one published before it existed.  Prompts and
resources are unaffected by the alias.

- `tools`               sum over `list_tools()` of the wire form of each tool
- `tool_names`          sum over `list_tools()` of `name + "\\n"`, the lazy-client always-in-context cost
- `prompts`             sum over `list_prompts()` of the wire form
- `resources`           sum over `list_resources()` of the wire form
- `resource_templates`  sum over `list_resource_templates()` of the wire form
- `router`              the served `instructions` string
- `eager_idle`          tools + router: the floor every eager client pays
- `eager_idle_conditional`  the three components a client pays for only if it supports that call,
                        reported apart from the floor: `prompts`, `resources`, `resource_templates`
- `eager_idle_all`      that floor plus all three of the above
- `lazy_idle`           router + tool_names

WHY `eager_idle` IS ONLY TOOLS AND ROUTER.  There is no single eager cost, because a server
advertises across four calls and a client pays only for the ones it supports: `tools/list` (every
eager client), `prompts/list`, `resources/list` and `resources/templates/list`.  What a fully-featured
client pays over a tools-only one is a small share of the floor at full surface.  It does not scale
with the tools, though: only prompts shrink when you trim, while resources and resource templates are
byte-identical in every configuration.  So in the tightest configuration measured here, `floor`, the
same three components are around a third of the floor, a bigger lever there than some of the config
switches (the run's "spread" column gives the current figures).  Hence
`eager_idle` is the floor, the three conditional components are reported separately, and
`eager_idle_all` is the ceiling.  Quoting one blended number would state a figure for a client
nobody has identified.

And the grey area under the grey area, worth keeping in view: it is NOT established that a client
which supports resources puts the listings into the model's *context* rather than into its own
picker UI.  The conditional components are what the protocol advertises, which is an upper bound on
what the model is charged for.  Settling that needs an instrumented client session, not more
arithmetic.

THE WORK A TASK DOES, WITH --work
================================
A task's cost is what is in context before it starts plus what doing it puts there: every call and
everything it returns.  The figures above are the first half only.  `--work` measures the second: it
starts a throwaway Docker-in-Docker daemon (`--dind-image`, privileged, on a free loopback port),
builds the fixture `_fixture` describes, runs each task's `server_calls` through the server and its
`skill_commands` through a shell against that daemon, and counts every call and every result the
same way as everything else here.  The daemon is removed afterwards, whatever happens.

The fixture is CHOSEN, like the compositions, and the work figures scale with it - more containers
make every list longer on both sides, longer logs make every log read longer - so they describe that
host and not every host.  `_fixture` and `_reset` are its definition; the report states what they
built (containers by state, the crashed app's log length) as counted on the daemon, so a description
of the fixture is always copied from the output rather than from this docstring.  Skill commands are
the skill's own recipes, word for word apart from the container name, each naming the file it comes
from; one that no loaded file gives names none, and the report says so.

The local `docker` CLI, its Compose plugin and `jq` shape the skill side's output and the Compose
tools' output, so the report records their versions beside the Engine's: a figure that differs on
another machine can then be traced to a version rather than guessed at.

Without `--work` the work figures are reported as not measured, never as zero, and the per-task
totals quoted in the document cannot be regenerated: it needs a machine with Docker that can run a
privileged container and pull the fixture and dind images.  The weekly drift routine has no Docker,
so it cannot re-measure them; they are re-measured by hand when a tool's output changes.

MEASURED VERSUS CHOSEN
======================
The token counts above are measured.  The per-task figures are measured over *chosen* inputs: which
tools an agent fetches for a task, which skill files it loads, which calls and commands do the work,
and the `--work` fixture are judgement calls, not properties of the code.  They are named explicitly
in `_TASKS` and `_fixture` below so a reader can disagree with them rather than reverse-engineer them
from a total.  Two prose counts over the skill
(`prefer_passages`, `command_lines`) are heuristics, flagged as such in the output: treat a movement
in them as a prompt to look, never as a fact.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SKILL_DIR = _REPO_ROOT / "skills" / "l337-docker"
_ENCODING = "cl100k_base"

# Every configuration the document quotes, keyed by the name used in its tables.  A config is
# defined by the domains it KEEPS: the `DOCKER_MCP_SERVER_DISABLE` value is derived from the live
# domain list, so a new server domain lands in these configs automatically instead of silently
# staying enabled in a config that was meant to exclude it.
_CONFIGS: dict[str, dict[str, Any]] = {
    "full": {"doc_row": "Full whack: everything enabled", "keep": None, "readonly": False},
    "readonly": {"doc_row": "Read-only, all domains", "keep": None, "readonly": True},
    "triage": {
        "doc_row": "Triage config",
        "keep": {"containers", "images", "networks", "volumes", "system"},
        "readonly": False,
    },
    "core": {"doc_row": "Core only: `containers` + `system`", "keep": {"containers", "system"}, "readonly": False},
    "floor": {"doc_row": "Floor: core, read-only", "keep": {"containers", "system"}, "readonly": True},
}

# The per-task compositions.  CHOSEN, not measured - see MEASURED VERSUS CHOSEN above.
#
# `tools` is what an agent on a lazy client would fetch definitions for; the cost is those
# definitions on top of that config's lazy idle.  On an eager client every definition is already
# loaded, so the task costs exactly the eager idle, whatever the task is.
#
# `skill_files` is what the host would load: the router always, plus the reference and workflow
# files the task needs.
#
# `server_calls` and `skill_commands` are what `--work` runs: the calls an agent makes with those
# tools, and the commands the skill gives for the same steps.  Each skill command is `(command,
# source)`: `source` is the loaded skill file the command appears in word for word, with `{c}` standing
# for the skill's `<c>` container placeholder, or None for a plain command no loaded file gives (the
# skill's restart recipe is in reference/containers.md, which the triage does not load, and an agent
# needs none for `docker restart`).  `tests/test_skill.py` checks each source.  `workdir` is where the
# skill's commands run: Compose commands run in the project directory, as an agent would run them.
# Both sides list every container, stopped ones included, since a crashed container is what the
# triage is looking for.  The two sides differ where their defaults differ, and that is measured
# rather than evened out: `container_logs` adds no timestamps by default and the skill's recipe asks
# for them, `compose_logs` drops the service-name prefix the CLI adds, and the skill brings a project
# up with `--wait` where `compose_up` returns once its containers have started.
_TASKS: dict[str, dict[str, Any]] = {
    "List containers (one-off)": {
        "tools": ["container_list"],
        "skill_files": ["SKILL.md", "reference/observability.md"],
        "server_calls": [("container_list", {"all": True})],
        "skill_commands": [
            (
                "docker ps -a --format json | jq -rs '.[] | [.Names,.State,.Status,.Image] | @tsv'",
                "reference/observability.md",
            ),
        ],
    },
    "Triage a crashed container": {
        # Find it, learn why it exited (State.ExitCode / OOMKilled), read what it said, check whether
        # the host was under pressure, put it back.
        "tools": [
            "container_list",
            "container_inspect",
            "container_logs",
            "container_stats",
            "container_restart",
        ],
        "skill_files": ["SKILL.md", "reference/observability.md", "workflows/troubleshoot.md"],
        "server_calls": [
            ("container_list", {"all": True}),
            ("container_inspect", {"id_or_name": "api"}),
            ("container_logs", {"id_or_name": "api"}),
            ("container_stats", {"id_or_name": "api", "one_shot": True}),
            ("container_restart", {"id_or_name": "api"}),
        ],
        "skill_commands": [
            ("docker ps -a --format json | jq -rs '.[] | [.Names,.State,.Status] | @tsv'", "SKILL.md"),
            (
                "docker inspect {c} --format "
                "'{{.State.Status}} exit={{.State.ExitCode}} restarts={{.RestartCount}} oom={{.State.OOMKilled}}'",
                "workflows/troubleshoot.md",
            ),
            ("docker inspect {c} --format '{{json .State.Health}}' | jq", "workflows/troubleshoot.md"),
            ("docker logs --tail 200 --timestamps {c} 2>&1", "workflows/troubleshoot.md"),
            ("docker stats --no-stream {c}", "workflows/troubleshoot.md"),
            ("docker restart {c}", None),
        ],
    },
    "Bring up a Compose project": {
        # Validate the merged config, bring it up, confirm what came up, read the first logs.
        "tools": ["compose_config", "compose_up", "compose_ps", "compose_logs"],
        "skill_files": ["SKILL.md", "reference/compose.md", "workflows/deploy.md"],
        "server_calls": [
            ("compose_config", {"project_dir": "{project}"}),
            ("compose_up", {"project_dir": "{project}"}),
            ("compose_ps", {"project_dir": "{project}"}),
            ("compose_logs", {"project_dir": "{project}"}),
        ],
        "workdir": "{project}",
        "skill_commands": [
            ("docker compose config", "reference/compose.md"),
            ("docker compose up -d --wait --wait-timeout 110", "reference/compose.md"),
            ("docker compose ps", "reference/compose.md"),
            ("docker compose logs --tail 200", "reference/compose.md"),
        ],
    },
}

# Heuristics over the skill's prose.  Advisory: they reproduce the published counts exactly, which
# is why these definitions are the ones kept, but neither has a single defensible definition.
_PREFER_PATTERN = re.compile(r"(?i)\b(prefer|instead of|rather than)\b")
_FENCE_PATTERN = re.compile(r"```[a-z]*\n(.*?)```", re.S)


def _encoder():
    """The tokenizer, imported lazily so `--help` works without touching the network.

    `tiktoken` downloads the `cl100k_base` table on first use and caches it, so the first run of
    this script (or any run in a fresh environment) needs `openaipublic.blob.core.windows.net`.
    """
    import tiktoken

    return tiktoken.get_encoding(_ENCODING)


# --------------------------------------------------------------------------------------------
# Worker: measures one configuration.  Runs in its own process because the switches it varies are
# read at import time, so a single process could only ever measure one of them.
# --------------------------------------------------------------------------------------------


def _measure_current_surface() -> dict[str, Any]:
    """Measure the surface this process has registered, returning every server-side figure."""
    import asyncio

    import docker_mcp  # noqa: F401  (side-effect import: registers tools, prompts and resources)
    from docker_mcp.server import mcp, tool_catalog

    enc = _encoder()

    def count(text: str) -> int:
        return len(enc.encode(text))

    def wire(item: Any) -> int:
        return count(item.model_dump_json(by_alias=True, exclude_none=True))

    async def collect() -> dict[str, Any]:
        tools = await mcp.list_tools()
        prompts = await mcp.list_prompts()
        resources = await mcp.list_resources()
        templates = await mcp.list_resource_templates()

        per_tool = {t.name: wire(t) for t in tools}
        tools_tokens = sum(per_tool.values())
        names_tokens = sum(count(t.name + "\n") for t in tools)
        prompts_tokens = sum(wire(p) for p in prompts)
        resources_tokens = sum(wire(r) for r in resources)
        templates_tokens = sum(wire(r) for r in templates)
        router_tokens = count(mcp.instructions or "")

        catalog = tool_catalog()
        domains: dict[str, int] = {}
        for entry in catalog["tools"]:
            key = entry.get("domain") or "uncategorised"
            domains[key] = domains.get(key, 0) + 1

        return {
            "counts": {
                "tools": len(tools),
                "prompts": len(prompts),
                "resources": len(resources),
                "resource_templates": len(templates),
            },
            "tokens": {
                "tools": tools_tokens,
                "tool_names": names_tokens,
                "prompts": prompts_tokens,
                "resources": resources_tokens,
                "resource_templates": templates_tokens,
                "router": router_tokens,
                # The floor: what an eager client pays whatever else it supports.
                "eager_idle": tools_tokens + router_tokens,
                # The ceiling: every advertisement surface loaded.
                "eager_idle_all": (tools_tokens + router_tokens + prompts_tokens + resources_tokens + templates_tokens),
                "lazy_idle": router_tokens + names_tokens,
            },
            # Each is paid only by a client that supports that part of the protocol, so they are
            # reported apart from the floor rather than blended into it.
            "eager_idle_conditional": {
                "prompts": prompts_tokens,
                "resources": resources_tokens,
                "resource_templates": templates_tokens,
            },
            "tool_definition_tokens": {
                "median": statistics.median(per_tool.values()) if per_tool else 0,
                "min": min(per_tool.values()) if per_tool else 0,
                "max": max(per_tool.values()) if per_tool else 0,
            },
            "domains": dict(sorted(domains.items())),
            "per_tool_tokens": per_tool,
            "parameters": _parameter_stats(tools),
            "discriminators": _discriminator_stats(tools),
        }

    return asyncio.run(collect())


def _constrains_values(spec: Any) -> bool:
    """Whether a parameter's schema closes its value set anywhere within it.

    An `enum` reaches a parameter three ways: directly on the property, inside an `anyOf` branch (a
    nullable enum), or on an array's `items` (a list of allowed values, which is how
    `scout_cves`/`scout_compare` constrain `only_severity`).  All three constrain what a caller may
    send, so all three count.  The walk looks for the `enum` key rather than the string, so a
    description that happens to use the word does not register.
    """
    if isinstance(spec, dict):
        return "enum" in spec or any(_constrains_values(value) for value in spec.values())
    if isinstance(spec, list):
        return any(_constrains_values(item) for item in spec)
    return False


def _parameter_stats(tools: list[Any]) -> dict[str, int]:
    """Count declared parameters and how many carry a default, a requirement or a closed value set.

    Every parameter is typed by construction, so the interesting figures are the ones a schema does
    not have to have: an explicit default, presence in `required`, and a constrained set of legal
    values.
    """
    total = with_default = required = with_enum = 0
    for tool in tools:
        schema = tool.model_dump(by_alias=True, exclude_none=True).get("inputSchema") or {}
        properties: dict[str, Any] = schema.get("properties") or {}
        required_names = set(schema.get("required") or ())
        total += len(properties)
        required += len(required_names & properties.keys())
        for spec in properties.values():
            if "default" in spec:
                with_default += 1
            if _constrains_values(spec):
                with_enum += 1
    return {
        "total": total,
        "with_default": with_default,
        "required": required,
        "with_enum": with_enum,
    }


def _discriminator_stats(tools: list[Any]) -> dict[str, Any]:
    """Count how many tool descriptions name a sibling tool by its exact registered name.

    The docstring standard asks every description to say which neighbouring tool to prefer and
    when, so this is the mechanical half of that: an exact-name match, since that is also what a
    lazy client's keyword search matches on.  A tool naming itself does not count.
    """
    names = [t.name for t in tools]
    naming: dict[str, int] = {}
    for tool in tools:
        description = tool.description or ""
        siblings = {
            other for other in names if other != tool.name and re.search(rf"\b{re.escape(other)}\b", description)
        }
        naming[tool.name] = len(siblings)
    with_sibling = sum(1 for n in naming.values() if n)
    return {
        "tools": len(names),
        "naming_a_sibling": with_sibling,
        "mean_siblings_named": round(sum(naming.values()) / len(names), 2) if names else 0.0,
        "naming_none": sorted(name for name, n in naming.items() if not n),
    }


# --------------------------------------------------------------------------------------------
# Parent: drives one worker per configuration, then measures the skill and assembles the report.
# --------------------------------------------------------------------------------------------


def _child_env(env_overrides: dict[str, str]) -> dict[str, str]:
    """The environment a worker runs in: this process's, minus anything that could move a figure.

    The whole `DOCKER_MCP_SERVER_*` namespace is stripped rather than an enumerated few, because the
    enumerated version already missed one.  `DOCKER_MCP_SERVER_HOSTS` is read by `_hosts.load()` at
    import time, before any tool registers, and an ambient two-host value flips the server into
    multi-host mode: a `host` parameter is added to every daemon-targeting tool's schema,
    host-qualified resource variants register alongside the bare ones, `survey_hosts` registers as a
    31st prompt, and the router gains a caveat.  Measured, that moved the eager idle figure by 9%
    (48,671 to 53,089).  Nothing warns; the script simply prints different numbers.  A figure that
    depends on whose shell it was measured in is not a reproducible figure, and stripping the
    namespace wholesale means a tunable added later cannot reintroduce the same bug.

    The registry is then pinned to one deterministic local host rather than left to `DOCKER_HOST` or
    the active CLI context, since single-host is the mode the document's figures describe.  `local`
    resolves by probing socket paths and falls back to None, contacting no daemon, so this stays
    runnable on a machine with no Docker installed - which the rest of the measurement already is.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_MCP_SERVER_")}
    env["DOCKER_MCP_SERVER_HOSTS"] = "local"
    # Dropped rather than left to be overridden: an ambient DOCKER_HOST alongside the pin above is
    # ignored, but not silently - it prints a one-time notice onto the stderr a caller may be reading.
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"):
        env.pop(key, None)
    return {**env, **env_overrides}


def _run_worker(env_overrides: dict[str, str]) -> dict[str, Any]:
    """Measure one configuration in a fresh process, with the given switches in its environment."""
    env = _child_env(env_overrides)
    proc = subprocess.run(  # noqa: S603  (fixed argv, no shell, interpreter resolved from sys.executable)
        [sys.executable, str(Path(__file__).resolve()), "--measure-current-surface"],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"measuring the surface failed (exit {proc.returncode}) with "
            f"{env_overrides or 'no switches'}:\n{proc.stderr.strip()}"
        )
    return json.loads(proc.stdout)


def _disable_value(all_domains: set[str], keep: set[str] | None) -> str | None:
    """The `DOCKER_MCP_SERVER_DISABLE` value that keeps exactly `keep`, or None to keep everything."""
    if keep is None:
        return None
    unknown = keep - all_domains
    if unknown:
        raise RuntimeError(
            f"config keeps domains that no longer exist: {sorted(unknown)}. "
            "A domain has been renamed or removed - update _CONFIGS."
        )
    return ",".join(sorted(all_domains - keep))


def _measure_server() -> dict[str, Any]:
    """Measure every configuration the document quotes, deriving domain lists from the live surface."""
    full = _run_worker({})
    all_domains = {d for d in full["domains"] if d != "uncategorised"}

    measured: dict[str, Any] = {}
    for name, config in _CONFIGS.items():
        disable = _disable_value(all_domains, config["keep"])
        env: dict[str, str] = {}
        if disable:
            env["DOCKER_MCP_SERVER_DISABLE"] = disable
        if config["readonly"]:
            env["DOCKER_MCP_SERVER_READONLY"] = "1"
        result = full if name == "full" else _run_worker(env)
        measured[name] = {
            "doc_row": config["doc_row"],
            "switches": env or {"(none)": "everything enabled"},
            **result,
        }
    return measured


def _measure_skill() -> dict[str, Any]:
    """Measure the skill: its always-in-context frontmatter, every file, and the two prose counts."""
    enc = _encoder()
    files = sorted(_SKILL_DIR.rglob("*.md"))
    if not files:
        raise RuntimeError(f"no skill markdown found under {_SKILL_DIR}")

    per_file = {str(p.relative_to(_SKILL_DIR)): len(enc.encode(p.read_text(encoding="utf-8"))) for p in files}

    # What the host keeps in context when the skill is installed but untriggered: the `name` and
    # `description` frontmatter fields, nothing else.  `license` is in the block but is metadata the
    # model is never shown.
    frontmatter = _SKILL_DIR.joinpath("SKILL.md").read_text(encoding="utf-8").split("---")[1]
    advertised = "\n".join(
        line for line in frontmatter.strip().splitlines() if line.startswith(("name:", "description:"))
    )

    prefer = command_lines = 0
    for path in files:
        text = path.read_text(encoding="utf-8")
        prefer += len(_PREFER_PATTERN.findall(text))
        command_lines += sum(
            1
            for block in _FENCE_PATTERN.findall(text)
            for line in block.splitlines()
            if line.strip().startswith("docker ")
        )

    return {
        "tokens": {
            "advertised": len(enc.encode(advertised)),
            "router": per_file["SKILL.md"],
            "all_files": sum(per_file.values()),
        },
        "per_file_tokens": per_file,
        "heuristics": {
            "prefer_passages": prefer,
            "command_lines": command_lines,
            "definitions": {
                "prefer_passages": "case-insensitive matches of 'prefer', 'instead of' or 'rather than'",
                "command_lines": "lines inside fenced blocks that start with 'docker '",
            },
        },
    }


def _measure_tasks(server: dict[str, Any], skill: dict[str, Any]) -> dict[str, Any]:
    """Cost each task on every configuration, and on the skill.

    A task whose tools are not all registered in a configuration is reported as unavailable rather
    than as a number, which is what the document's "n/a" footnote says in prose: a trimmed surface
    is trimmed for a purpose, and a task outside it needs a different one.
    """
    tasks: dict[str, Any] = {}
    for label, composition in _TASKS.items():
        entry: dict[str, Any] = {
            "tools": composition["tools"],
            "skill_files": composition["skill_files"],
            "server": {},
        }
        for config_name, config in server.items():
            per_tool = config["per_tool_tokens"]
            missing = [t for t in composition["tools"] if t not in per_tool]
            if missing:
                entry["server"][config_name] = {"available": False, "missing_tools": missing}
                continue
            fetched = sum(per_tool[t] for t in composition["tools"])
            entry["server"][config_name] = {
                "available": True,
                "lazy": config["tokens"]["lazy_idle"] + fetched,
                "eager": config["tokens"]["eager_idle"],
                "definitions_fetched": fetched,
            }
        unknown = [f for f in composition["skill_files"] if f not in skill["per_file_tokens"]]
        if unknown:
            raise RuntimeError(f"task {label!r} names skill files that do not exist: {unknown}")
        entry["skill"] = sum(skill["per_file_tokens"][f] for f in composition["skill_files"])
        tasks[label] = entry
    return tasks


# --------------------------------------------------------------------------------------------
# --work: what doing each task returns, on a throwaway daemon holding a fixed fixture.
# --------------------------------------------------------------------------------------------

# The fixture's crashed app: a plausible start-up log, then a fatal error and exit 1.  Baked into an
# image so the container's command is as short as a real one: `container_list` and
# `container_inspect` return the command in full, and a long inline script would inflate them.
_CRASHING_APP = textwrap.dedent(r"""
    #!/bin/sh
    i=0
    while [ $i -lt 240 ]; do
      t="2026-12-18T10:$(printf %02d $((i/60))):$(printf %02d $((i%60))).123Z"
      echo "$t INFO  [worker-$((i%4))] processed order id=$((100000+i)) items=$((i%7+1)) latency_ms=$((i%90+12))"
      i=$((i+1))
    done
    echo "2026-12-18T10:04:00.001Z WARN  [db-pool] connection to db:5432 lost, retrying (1/3)"
    echo "2026-12-18T10:04:02.004Z WARN  [db-pool] connection to db:5432 lost, retrying (2/3)"
    echo "2026-12-18T10:04:06.009Z WARN  [db-pool] connection to db:5432 lost, retrying (3/3)"
    echo "2026-12-18T10:04:06.010Z FATAL [main] cannot reach database at db:5432: connection refused" >&2
    exit 1
""").lstrip()

_COMPOSE_PROJECT = textwrap.dedent("""
    name: shop
    services:
      web:
        image: {image}
        command:
          - sh
          - -c
          - i=0; while [ $$i -lt 40 ]; do echo "GET /health 200 $$i"; i=$$((i+1)); done; sleep 3600
        environment:
          APP_ENV: production
          LOG_LEVEL: info
        ports: ["8080:80"]
        labels: {{com.example.team: storefront}}
        healthcheck:
          test: ["CMD", "true"]
          interval: 2s
          retries: 3
        depends_on: [worker]
      worker:
        image: {image}
        command:
          - sh
          - -c
          - i=0; while [ $$i -lt 40 ]; do echo "job $$i done"; i=$$((i+1)); done; sleep 3600
        environment:
          QUEUE: orders
""")

# The container the triage task is about; the server calls in `_TASKS` name it too.
_CRASHED_APP = "api"

# Pulled by digest, because a tag moves with every patch release and the image's size is in several
# results, then tagged locally so the fixture uses an ordinary name: the image reference is in every
# container listing, and a 64-character digest in it would make each row longer than on a typical
# host.  Re-pin deliberately, and expect the figures to move a little when you do.
_FIXTURE_DIGEST = "alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"
_FIXTURE_IMAGE = "alpine:3.22"


def _outer_env() -> dict[str, str]:
    """This process's environment without DOCKER_HOST, for commands that must reach the local daemon.

    Once a throwaway daemon is running, everything aimed at it sets DOCKER_HOST explicitly; starting
    and removing the daemon itself has to reach the daemon that runs it, which an inherited
    DOCKER_HOST would silently redirect.
    """
    return {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT")}


def _executable(name: str) -> str:
    """The full path of a program --work needs, found on PATH."""
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"--work needs {name!r} on PATH and could not find it")
    return path


def _shell(command: str, url: str, *, check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a shell command against the throwaway daemon, as the skill's recipes run.

    `pipefail` so that a failing `docker` at the head of a pipe fails the command: without it the
    exit status is the last stage's, and `jq` exits 0 on an empty input, so a connection error
    would be counted as a recipe's output.  It changes what fails, not what a command prints.
    """
    result = subprocess.run(  # noqa: S603  (the commands are this script's own fixture and recipes)
        [_executable("bash"), "-o", "pipefail", "-c", command],
        cwd=cwd,
        capture_output=True,
        text=True,
        errors="replace",
        env={**_outer_env(), "DOCKER_HOST": url},
        timeout=300,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"fixture command {command!r} exited {result.returncode}: {result.stderr.strip()[:400]}")
    return result


def _free_port() -> int:
    """A loopback port free at the moment of asking; the daemon's own bind can still lose a race."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextlib.contextmanager
def _throwaway_daemon(dind_image: str) -> Generator[str]:
    """Start a privileged dind daemon on a free loopback port, yield its URL, and always remove it."""
    port = _free_port()
    name = f"dm-figures-work-{os.getpid()}"
    url = f"tcp://127.0.0.1:{port}"
    # Started inside the `try`: `docker run` creates the container before it can fail to start it (a
    # port taken between the probe above and the bind, say), and a timeout can fire after creation,
    # so the removal has to run whether or not the start succeeded.  Removing a name that was never
    # created is harmless.
    try:
        started = subprocess.run(  # noqa: S603  (fixed argv)
            [_executable("docker"), "run", "-d", "--privileged", "--name", name, "-e", "DOCKER_TLS_CERTDIR=",
             "-p", f"127.0.0.1:{port}:2375", dind_image],
            capture_output=True, text=True, env=_outer_env(), timeout=300, check=False,
        )  # fmt: skip
        if started.returncode != 0:
            raise RuntimeError(f"could not start the {dind_image} daemon --work needs: {started.stderr.strip()[:400]}")
        for _ in range(90):
            if _shell("docker version", url, check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError(f"the throwaway daemon {name} did not answer within 90 s")
        yield url
    finally:
        subprocess.run(  # noqa: S603  (fixed argv)
            [_executable("docker"), "rm", "-f", "-v", name],
            capture_output=True,
            env=_outer_env(),
            timeout=120,
            check=False,
        )


def _fixture(url: str, project: Path) -> None:
    """Build the host the tasks run against: see THE WORK A TASK DOES in the module docstring."""
    _shell(f"docker pull -q {_FIXTURE_DIGEST} && docker tag {_FIXTURE_DIGEST} {_FIXTURE_IMAGE}", url)
    for name in ("proxy", "cache", "metrics", "auth", "billing", "search"):
        _shell(
            f"docker run -d --name {name} --label com.example.team=platform --restart unless-stopped "
            f"{_FIXTURE_IMAGE} sleep 86400",
            url,
        )
    for name in ("migrate-0412", "backup-nightly"):
        _shell(f"docker run --name {name} {_FIXTURE_IMAGE} true", url)
    encoded = base64.b64encode(_CRASHING_APP.encode()).decode()
    _shell(
        f"docker run --name seed {_FIXTURE_IMAGE} sh -c "
        f"{shlex.quote(f'echo {encoded} | base64 -d > /app.sh && chmod +x /app.sh')}",
        url,
    )
    _shell("docker commit --change 'CMD [\"/app.sh\"]' seed orders-api:1.4.2 && docker rm seed", url)
    project.mkdir()
    (project / "compose.yaml").write_text(_COMPOSE_PROJECT.format(image=_FIXTURE_IMAGE), encoding="utf-8")


def _reset(url: str, project: Path) -> None:
    """Put the fixture back to its starting state before each side of each task: crashed, not up."""
    _shell(f"cd {shlex.quote(str(project))} && docker compose down -t 0", url, check=False)
    _shell(f"docker rm -f {_CRASHED_APP}", url, check=False)
    _shell(f"docker create --name {_CRASHED_APP} -e DB_HOST=db --label com.example.team=orders orders-api:1.4.2", url)
    _shell(f"docker start -a {_CRASHED_APP}", url, check=False)  # exits 1, as it should


def _describe_fixture(url: str, project: Path) -> dict[str, Any]:
    """What the fixture holds once reset, counted on the daemon rather than restated from the code."""
    states = _shell("docker ps -a --format '{{.State}}'", url).stdout.split()
    exits = _shell("docker ps -a --filter status=exited --format '{{.Status}}'", url).stdout.splitlines()
    return {
        "containers": len(states),
        "running": states.count("running"),
        "exited_cleanly": sum(1 for status in exits if status.startswith("Exited (0)")),
        "exited_failed": sum(1 for status in exits if not status.startswith("Exited (0)")),
        "crashed_app_log_lines": len(_shell(f"docker logs {_CRASHED_APP} 2>&1", url).stdout.splitlines()),
        "compose_services": len(_shell("docker compose config --services", url, cwd=project).stdout.split()),
    }


def _tool_versions(url: str) -> dict[str, str]:
    """The versions that shape a work figure: the dind Engine, and the local tools that format output."""
    jq = subprocess.run(  # noqa: S603  (fixed argv)
        [_executable("jq"), "--version"], capture_output=True, text=True, timeout=30, check=False
    )
    return {
        "engine": _shell("docker version --format '{{.Server.Version}}'", url).stdout.strip(),
        "docker_cli": _shell("docker version --format '{{.Client.Version}}'", url).stdout.strip(),
        "compose": _shell("docker compose version --short", url).stdout.strip(),
        "jq": jq.stdout.strip(),
    }


def _run_work_worker(task: str, url: str, project: Path) -> list[dict[str, Any]]:
    """Make one task's server calls in a fresh server process pointed at the throwaway daemon."""
    env = _child_env({"DOCKER_MCP_SERVER_HOSTS": f"work={url}"})
    proc = subprocess.run(  # noqa: S603  (fixed argv, no shell, interpreter resolved from sys.executable)
        [sys.executable, str(Path(__file__).resolve()), "--measure-task-calls", task, str(project)],
        capture_output=True, text=True, env=env, timeout=900, check=False,
    )  # fmt: skip
    if proc.returncode != 0:
        raise RuntimeError(f"the server calls for {task!r} failed (exit {proc.returncode}):\n{proc.stderr.strip()}")
    return json.loads(proc.stdout)


def _measure_task_calls(task: str, project: str) -> list[dict[str, Any]]:
    """Worker: make a task's server calls through the server's own call path, counting each one.

    A call that errors is a fault in the fixture or the composition, not a figure, so it fails the
    run rather than being counted.
    """
    import asyncio

    import docker_mcp  # noqa: F401  (side-effect import: registers tools, prompts and resources)
    from docker_mcp.server import mcp

    enc = _encoder()

    async def run() -> list[dict[str, Any]]:
        rows = []
        for name, arguments in _TASKS[task]["server_calls"]:
            arguments = {k: v.replace("{project}", project) if isinstance(v, str) else v for k, v in arguments.items()}
            result = await mcp.call_tool(name, arguments)
            text = "\n".join(getattr(item, "text", "") for item in result.content)
            if result.is_error:
                raise RuntimeError(f"{name}({arguments}) failed during --work: {text[:400]}")
            rows.append({
                "call": name,
                "call_tokens": len(enc.encode(name + json.dumps(arguments, separators=(",", ":")))),
                "result_tokens": len(enc.encode(text)),
            })  # fmt: skip
        return rows

    return asyncio.run(run())


def _measure_skill_commands(task: str, url: str, project: Path) -> list[dict[str, Any]]:
    """Run a task's skill commands through bash against the throwaway daemon, counting each one."""
    enc = _encoder()
    rows = []
    workdir = project if _TASKS[task].get("workdir") == "{project}" else None
    for template, source in _TASKS[task]["skill_commands"]:
        command = template.replace("{c}", _CRASHED_APP)
        result = _shell(command, url, check=False, cwd=workdir)
        if result.returncode != 0:
            raise RuntimeError(f"skill command {command!r} exited {result.returncode}: {result.stderr.strip()[:400]}")
        rows.append({
            "call": command,
            "source": source or "(none: a plain command no loaded file gives)",
            "call_tokens": len(enc.encode(command)),
            "result_tokens": len(enc.encode(result.stdout + result.stderr)),
        })  # fmt: skip
    return rows


def _measure_work(dind_image: str) -> dict[str, Any]:
    """Measure what doing each task returns, both ways, against the same fixture."""
    work: dict[str, Any] = {
        "measured": True,
        "fixture_image": f"{_FIXTURE_IMAGE} ({_FIXTURE_DIGEST})",
        "dind_image": dind_image,
        "tasks": {},
    }
    with _throwaway_daemon(dind_image) as url, tempfile.TemporaryDirectory(prefix="dm-figures-") as scratch:
        project = Path(scratch) / "shop"
        _fixture(url, project)
        work["versions"] = _tool_versions(url)
        _reset(url, project)
        work["fixture"] = _describe_fixture(url, project)
        for task in _TASKS:
            _reset(url, project)
            server = _run_work_worker(task, url, project)
            _reset(url, project)
            skill = _measure_skill_commands(task, url, project)
            work["tasks"][task] = {
                "server_calls": server,
                "skill_commands": skill,
                "server": sum(row["call_tokens"] + row["result_tokens"] for row in server),
                "skill": sum(row["call_tokens"] + row["result_tokens"] for row in skill),
            }
    return work


# The task whose work is one listing of every container, so its result divides by the container count.
_LIST_TASK = "List containers (one-off)"


def _work_derived(tasks: dict[str, Any], work: dict[str, Any]) -> dict[str, float]:
    """The per-container listing cost on each side, and where a one-off listing would cross over.

    `crossover_containers` assumes each side's listing grows by its per-container average, which is
    an extrapolation from one host rather than a measurement, and is labelled as one wherever it is
    shown.  It is the container count at which the lazy full-surface server's one-off listing, set-up
    included, would cost as much as the skill's.
    """
    done = work["tasks"][_LIST_TASK]
    containers = work["fixture"]["containers"]
    per = {}
    calls = {}
    for side, rows in (("server", done["server_calls"]), ("skill", done["skill_commands"])):
        per[side] = sum(row["result_tokens"] for row in rows) / containers
        calls[side] = sum(row["call_tokens"] for row in rows)
    task = tasks[_LIST_TASK]
    server_fixed = task["server"]["full"]["lazy"] + calls["server"]
    skill_fixed = task["skill"] + calls["skill"]
    return {
        "server_tokens_per_container": per["server"],
        "skill_tokens_per_container": per["skill"],
        "crossover_containers": (skill_fixed - server_fixed) / (per["server"] - per["skill"]),
    }


def _apply_work(tasks: dict[str, Any], work: dict[str, Any]) -> None:
    """Add each task's work to its set-up cost, giving the totals the document's per-task table quotes."""
    for label, task in tasks.items():
        done = work["tasks"][label]
        task["work"] = {"server": done["server"], "skill": done["skill"]}
        task["skill_total"] = task["skill"] + done["skill"]
        for result in task["server"].values():
            if result["available"]:
                result["lazy_total"] = result["lazy"] + done["server"]
                result["eager_total"] = result["eager"] + done["server"]


def _two_figures(value: float) -> str:
    """A ratio to two significant figures, as the document writes them: 4.6, 9.5, 140, 350."""
    rounded = float(f"{value:.2g}")
    return f"{rounded:,.0f}" if rounded >= 10 else f"{rounded:.1f}"


def _summary_ratios(server: dict[str, Any], skill: dict[str, Any], tasks: dict[str, Any]) -> dict[str, Any]:
    """The ranges the document's "honest summary" bullets quote, so a refresh copies them too.

    Each is the lowest and highest ratio across the chosen tasks: on an eager client the server's
    floor over the skill's cost for the task, on a lazy client the skill's cost over the server's,
    so every ratio reads "how many times cheaper the winner is".  At idle the eager floors of the
    trimmed (triage) and full surfaces are each compared with what the skill costs to advertise.
    A task a configuration cannot run is left out of that configuration's range.
    """

    def task_range(config_name: str, mode: str) -> dict[str, Any]:
        # With --work the ratios compare whole tasks; without it, only what is loaded before them.
        ratios = []
        for task in tasks.values():
            result = task["server"][config_name]
            if not result["available"]:
                continue
            worked = "work" in task
            server_cost = result[f"{mode}_total"] if worked else result[mode]
            skill_cost = task["skill_total"] if worked else task["skill"]
            ratios.append(server_cost / skill_cost if mode == "eager" else skill_cost / server_cost)
        basis = (
            "whole tasks (set-up plus work)" if tasks and all("work" in t for t in tasks.values()) else "set-up only"
        )
        return {"low": min(ratios), "high": max(ratios), "over": f"{len(ratios)} tasks, {basis}"}

    advertised = skill["tokens"]["advertised"]
    idle = [server[name]["tokens"]["eager_idle"] / advertised for name in ("triage", "full")]
    return {
        "eager_full": task_range("full", "eager"),
        "eager_trimmed": task_range("triage", "eager"),
        "eager_idle": {"low": min(idle), "high": max(idle), "over": "the triage and full configurations"},
        "lazy_full": task_range("full", "lazy"),
        "lazy_trimmed": task_range("triage", "lazy"),
    }


# The context window the document measures the full surface's idle cost against.
_CONTEXT_WINDOW = 128_000


def _derived_figures(server: dict[str, Any]) -> dict[str, float]:
    """The other figures the document works out from the configuration table, so they are copied too.

    `eager_spread` and `lazy_spread` compare the full surface with the floor configuration (a ratio on
    an eager client, a saving in tokens on a lazy one); `triage_cut` is the full eager floor over the
    triage one; `lazy_drop` is how much smaller the full surface is on a lazy client than an eager one;
    `window_share` is the full eager floor as a share of a 128k context window.
    """
    full, triage, floor = (server[name]["tokens"] for name in ("full", "triage", "floor"))
    return {
        "eager_spread": full["eager_idle"] / floor["eager_idle"],
        "lazy_spread": full["lazy_idle"] - floor["lazy_idle"],
        "triage_cut": full["eager_idle"] / triage["eager_idle"],
        "lazy_drop": full["eager_idle"] / full["lazy_idle"],
        "window_share": full["eager_idle"] / _CONTEXT_WINDOW,
    }


def _build_report(work_dind_image: str | None) -> dict[str, Any]:
    """Measure everything and return the full structured report; the work too, given a dind image."""
    import tiktoken

    server = _measure_server()
    skill = _measure_skill()
    tasks = _measure_tasks(server, skill)
    if work_dind_image is None:
        work: dict[str, Any] = {"measured": False, "why": "not requested: run with --work (needs Docker)"}
    else:
        work = _measure_work(work_dind_image)
        _apply_work(tasks, work)
        work["derived"] = _work_derived(tasks, work)
    return {
        "method": {
            "tokenizer": f"tiktoken {tiktoken.__version__} ({_ENCODING})",
            "serialisation": "model_dump_json(by_alias=True, exclude_none=True) - the wire form a client receives",
            "eager_idle": "tools + router - the floor every eager client pays, whatever else it supports",
            "eager_idle_conditional": "prompts / resources / resource_templates, each paid only by a client "
            "supporting that call; an upper bound, since a supporting client may keep a listing in its own "
            "UI rather than the model's context",
            "eager_idle_all": "the floor plus all three conditional components",
            "lazy_idle": "router + tool names",
            "caveat": "cl100k_base is not Claude's tokenizer: absolute values +/-10-15%, ratios are the finding",
            "task_compositions": "chosen, not measured - see the script's docstring",
            "work": "calls and results of each task on a fixed throwaway daemon (--work); fixture chosen",
        },
        "server": server,
        "skill": skill,
        "tasks": tasks,
        "work": work,
        "summary_ratios": _summary_ratios(server, skill, tasks),
        "derived": _derived_figures(server),
    }


def _render(report: dict[str, Any]) -> str:
    """Render the report as text for a human reader."""
    out: list[str] = []
    out.append("Method")
    for key, value in report["method"].items():
        out.append(f"  {key:<18} {value}")

    out.append("")
    out.append(
        f"{'Configuration':<34} {'Tools':>6} {'Eager floor':>12} {'Eager all':>10} {'Lazy idle':>10} {'Router':>7}"
    )
    for config in report["server"].values():
        tokens = config["tokens"]
        out.append(
            f"{config['doc_row'][:33]:<34} {config['counts']['tools']:>6} {tokens['eager_idle']:>12,} "
            f"{tokens['eager_idle_all']:>10,} {tokens['lazy_idle']:>10,} {tokens['router']:>7,}"
        )

    out.append("")
    out.append("Eager idle: the floor, then what each client capability adds")
    header = f"  {'config':<10} {'tools+router':>13}"
    for part in ("prompts", "resources", "resource_templates"):
        header += f" {part[:11]:>12}"
    out.append(header + f" {'all':>10} {'spread':>8}")
    for name, config in report["server"].items():
        tokens = config["tokens"]
        row = f"  {name:<10} {tokens['eager_idle']:>13,}"
        for part in ("prompts", "resources", "resource_templates"):
            row += f" {config['eager_idle_conditional'][part]:>12,}"
        spread = tokens["eager_idle_all"] - tokens["eager_idle"]
        out.append(row + f" {tokens['eager_idle_all']:>10,} {spread:>7,} (+{100 * spread / tokens['eager_idle']:.0f}%)")

    definition = report["server"]["full"]["tool_definition_tokens"]
    params = report["server"]["full"]["parameters"]
    disc = report["server"]["full"]["discriminators"]
    pct = lambda part, whole: f"{round(100 * part / whole)}%" if whole else "n/a"  # noqa: E731
    out.append("")
    out.append("Full surface, description and schema statistics")
    out.append(
        f"  tool definition tokens: median {definition['median']:,.0f}, "
        f"range {definition['min']:,}-{definition['max']:,}"
    )
    out.append(
        f"  parameters: {params['total']:,} total, {params['with_default']:,} with a default "
        f"({pct(params['with_default'], params['total'])}), {params['required']:,} required, "
        f"{params['with_enum']:,} with an enum ({pct(params['with_enum'], params['total'])})"
    )
    out.append(
        f"  descriptions naming a sibling: {disc['naming_a_sibling']} of {disc['tools']} "
        f"({pct(disc['naming_a_sibling'], disc['tools'])}), {disc['mean_siblings_named']} on average"
    )
    if disc["naming_none"]:
        out.append(f"  naming none: {', '.join(disc['naming_none'])}")

    skill = report["skill"]
    out.append("")
    out.append("Skill")
    out.append(f"  {skill['tokens']['advertised']:>7,}  advertised (name + description frontmatter)")
    out.append(f"  {skill['tokens']['router']:>7,}  router (SKILL.md)")
    out.append(f"  {skill['tokens']['all_files']:>7,}  every file at once (the worst case)")
    for name, tokens in skill["per_file_tokens"].items():
        if name != "SKILL.md":
            out.append(f"  {tokens:>7,}  {name}")
    out.append(
        f"  heuristics: {skill['heuristics']['prefer_passages']} prefer-this passages, "
        f"{skill['heuristics']['command_lines']} worked command lines (advisory - see --json for definitions)"
    )

    out.append("")
    out.append("Per task (chosen compositions)")
    for label, task in report["tasks"].items():
        out.append(f"  {label}")
        out.append(f"    tools: {', '.join(task['tools'])}")
        out.append(f"    skill files: {', '.join(task['skill_files'])}  ->  {task['skill']:,}")
        for config_name, result in task["server"].items():
            if not result["available"]:
                out.append(f"    {config_name:<10} n/a - not registered: {', '.join(result['missing_tools'])}")
            else:
                out.append(
                    f"    {config_name:<10} lazy {result['lazy']:>7,}   eager {result['eager']:>7,}"
                    f"   (definitions fetched: {result['definitions_fetched']:,})"
                )

    work = report["work"]
    out.append("")
    if not work["measured"]:
        out.append(f"Work per task: NOT MEASURED ({work['why']}); per-task totals and summary ranges are set-up only")
    else:
        versions = ", ".join(f"{name} {version}" for name, version in work["versions"].items())
        fixture = work["fixture"]
        out.append(f"Work per task ({versions}; fixture image {work['fixture_image']})")
        out.append(
            f"  fixture: {fixture['containers']} containers ({fixture['running']} running, "
            f"{fixture['exited_cleanly']} exited cleanly, {fixture['exited_failed']} crashed after "
            f"{fixture['crashed_app_log_lines']} log lines), "
            f"and a {fixture['compose_services']}-service Compose project"
        )
        for label in report["tasks"]:
            done = work["tasks"][label]
            out.append(f"  {label}: server {done['server']:,}, skill {done['skill']:,}")
            for side in ("server_calls", "skill_commands"):
                for row in done[side]:
                    who = side.split("_")[0]
                    out.append(f"    {who:<6} {row['call_tokens']:>5} + {row['result_tokens']:>6,}  {row['call'][:70]}")
                    if who == "skill" and row["source"].startswith("(none"):
                        out.append(f"{'':<23}source: {row['source']}")
        derived = work["derived"]
        out.append(
            f"  listing, per container: server {derived['server_tokens_per_container']:,.0f}, "
            f"skill {derived['skill_tokens_per_container']:,.0f}; a one-off listing on a lazy full-surface server "
            f"would cost more than the skill's from ~{derived['crossover_containers']:.0f} containers "
            "(an extrapolation from the per-container averages, not a measurement)"
        )
        out.append("")
        out.append("Per task, set-up plus work (the document's per-task table)")
        heads = ("lazy full", 10), ("lazy triage", 12), ("eager full", 11), ("eager triage", 13), ("skill", 7)
        out.append(f"  {'task':<30} " + " ".join(f"{h:>{w}}" for h, w in heads))
        for label, task in report["tasks"].items():
            cells = []
            for config_name, mode in (("full", "lazy"), ("triage", "lazy"), ("full", "eager"), ("triage", "eager")):
                result = task["server"][config_name]
                cells.append(f"{result[f'{mode}_total']:,}" if result["available"] else "n/a")
            cells.append(f"{task['skill_total']:,}")
            out.append(f"  {label[:30]:<30} " + " ".join(f"{c:>{w}}" for c, (_, w) in zip(cells, heads, strict=True)))

    ratios = report["summary_ratios"]
    span = lambda key: f"~{_two_figures(ratios[key]['low'])}-{_two_figures(ratios[key]['high'])}x"  # noqa: E731
    out.append("")
    out.append(
        'Summary ranges (the "So the honest summary is" bullets; how many times cheaper the winner is), over '
        + ratios["lazy_full"]["over"].split(", ", 1)[1]
    )
    out.append(f"  eager client, skill cheaper:  {span('eager_full')} on a real task at full surface,")
    out.append(f"                                {span('eager_trimmed')} against a trimmed (triage) server,")
    out.append(f"                                {span('eager_idle')} at idle (trimmed to full, over advertised)")
    out.append(f"  lazy client, server cheaper:  {span('lazy_full')} at full surface, {span('lazy_trimmed')} trimmed")

    derived = report["derived"]
    out.append("")
    out.append("Derived from the configuration table (quoted in the prose around it)")
    out.append(f"  eager spread, full over floor:        {_two_figures(derived['eager_spread'])}x")
    out.append(f"  lazy spread, full minus floor:        {derived['lazy_spread']:,.0f} tokens")
    out.append(f"  triage cut, full over triage (eager): {_two_figures(derived['triage_cut'])}x")
    out.append(f"  lazy drop, eager over lazy (full):    {_two_figures(derived['lazy_drop'])}x")
    out.append(f"  full eager floor in a 128k window:    {derived['window_share']:.0%}")
    return "\n".join(out)


def main() -> int:
    """Parse arguments, measure, and print the report."""
    parser = argparse.ArgumentParser(
        description="Regenerate the measured figures quoted in MCP_VS_SKILLS.md.  Reports only; never edits.",
    )
    parser.add_argument("--json", action="store_true", help="emit the structured report instead of a table")
    parser.add_argument(
        "--work",
        action="store_true",
        help="also measure what each task's calls return, on a throwaway privileged dind daemon (needs Docker)",
    )
    parser.add_argument("--dind-image", default="docker:28-dind", help="the image the --work daemon runs")
    parser.add_argument(
        "--measure-current-surface",
        action="store_true",
        help=argparse.SUPPRESS,  # internal: one worker process per configuration
    )
    parser.add_argument("--measure-task-calls", nargs=2, metavar=("TASK", "PROJECT"), help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.measure_current_surface:
        json.dump(_measure_current_surface(), sys.stdout)
        return 0
    if args.measure_task_calls:
        json.dump(_measure_task_calls(*args.measure_task_calls), sys.stdout)
        return 0

    report = _build_report(args.dind_image if args.work else None)
    if args.json:
        json.dump(report, sys.stdout, indent=2, sort_keys=False)
        print()
    else:
        print(_render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
