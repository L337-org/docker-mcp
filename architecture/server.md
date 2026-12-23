<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Server internals: registration, tools package, resources and prompts

Deep detail behind the summaries in [../AGENTS.md](../AGENTS.md).
Read this before changing `docker_mcp/server.py` or anything under `docker_mcp/backend/` or `docker_mcp/tools/`.

## Entry point

The `docker_mcp` package is the entry point. `docker_mcp/__init__.py` defines `main()` and side-effect-imports the `server` and `tools` submodules (which registers all `@tool()` decorators). `docker_mcp/__main__.py` calls `main()` so `python -m docker_mcp` works; the installed `docker-mcp` console script also targets `docker_mcp:main`.

## Server singleton (`docker_mcp/server.py`)

Instantiates `MCPServer` (from `mcp.server.mcpserver`), exports the `mcp` object, and exports the `tool` and `prompt` registration helpers. **Tool modules import `tool`, prompt modules `prompt`, resource modules `resource`** - never `mcp` itself, which would be a circular import in a tool or prompt module and skips the failure translation everywhere. `tool` and `prompt` gate on `DOCKER_MCP_SERVER_DISABLE`; resource modules take `is_domain_disabled` / `register_resource_domains` alongside, for section gating.

```python
from docker_mcp.server import tool  # tool modules
from docker_mcp.server import prompt  # prompt modules (with domain=...)
from docker_mcp.server import resource  # resource modules
```

`server.py` also owns the central **`TOOL_CATEGORIES`** map (every tool name -> `READ_ONLY` / `MUTATING` / `DESTRUCTIVE`). The `@tool()` decorator uses it to (a) attach `ToolAnnotations` (`title` - mechanically derived from the tool name by `_title_for`, e.g. `container_list` -> "Container List", with a small `_TITLE_ACRONYMS` fixup list so names like `scout_cves`/`scout_sbom` title-case to "Scout CVEs"/"Scout SBOM" rather than "Cves"/"Sbom"; plus `readOnlyHint` / `destructiveHint`, and `idempotentHint` for the prune family) and (b) skip registration entirely under the read-only env switches `DOCKER_MCP_SERVER_READONLY` (only read-only tools) and `DOCKER_MCP_SERVER_NO_DESTRUCTIVE` (everything except destructive). Every registered tool must have a `TOOL_CATEGORIES` entry - `tests/test_server.py` fails if the map and the registered set drift. The `title` annotation exists because some external directories (e.g. the Claude Connectors Directory) mechanically require one on every tool, independent of description quality - see the docstring quality standard in [tool-descriptions.md](tool-descriptions.md), point 2's "annotations don't substitute for prose" is the opposite failure mode, not a contradiction.

**Env-var naming.** All server tunables are namespaced `DOCKER_MCP_SERVER_*` (matching the published package/image name `docker-mcp-server`); the pre-rename `DOCKER_MCP_*` alias spellings were removed in 2.0. Read env vars through `docker_mcp/_env.py` - `read_env("DOCKER_MCP_SERVER_NAME")` or `env_flag(...)`. The helper still supports alias fallbacks (`read_env(canonical, *aliases)` with a one-time stderr deprecation notice) for any future rename; no alias is currently registered. `_env.py` lives at the package root (not under `tools/`) so `server.py` can import it without pulling in `docker_mcp.tools`, which would be a circular import at registration time; `_utils.py` re-exports `env_flag` / `read_env` for tool modules. A new tunable adds a canonical `DOCKER_MCP_SERVER_*` name.

After registering each tool the decorator also calls `_slim_schema` on the tool's advertised `inputSchema` to delete three information-free patterns - together ~18% of the advertised schema tokens: (a) pydantic's `title` annotations (the title-cased field name on every property/`$def`, plus the top-level `<tool>Arguments` title); (b) the `{"type": "null"}` branch of a nullable `anyOf` (an `X | None` param - redundant with the field's optionality, dropped only when a sibling `default` is present so a required nullable can't be misrepresented); and (c) `additionalProperties: true` (the JSON Schema default; a schema-valued `additionalProperties` is kept). It's display-only: call-time validation runs off the tool's separate `fn_metadata`, so the slim never changes behaviour. `tests/test_server.py` asserts none of the three survive on any registered tool.

The decorator also records each tool's **domain** - the leaf of its defining module (`docker_mcp.backend.containers` -> `containers`) - so the orthogonal `DOCKER_MCP_SERVER_DISABLE=<domains>` switch can drop a whole feature area (e.g. `swarm,plugins`) from the registered surface regardless of category. A tool registers only if its category survives the read-only switches *and* its domain is not disabled. `DOCKER_MCP_SERVER_DISABLE` reaches beyond tools: the `prompt(domain=...)` helper skips a disabled domain's prompts, and `resources.py` hides a disabled domain's doc sections - so disabling e.g. `scout` drops its tools, its prompts, and its `docker-docs://scout` sections together. **`system` and `containers` cannot be disabled** (`ALWAYS_ON_DOMAINS`): `DISABLED_DOMAINS` is the *effective* set with them removed, so no gate needs a special case, while `IGNORED_DISABLED_DOMAINS` keeps what was asked for and refused. `disable_switch_warnings()` turns both that and an unknown domain name into operator-worded sentences. `configuration_warnings()` joins those to the redaction settings' warnings (see [redaction.md](redaction.md)) and is the single source for the startup `WARNING` lines (`startup_preflight`), `tool_list`'s `configuration_warnings` and a fixed pointer line at the very top of the instructions router, which tells the agent to check `tool_list` and tell the user. The pointer is fixed text, not the warnings: the operator's names would make its length unbounded, and the longest rendering, misconfigured switch included, is held under `INSTRUCTIONS_CHAR_LIMIT` by `test_instructions_fit_claude_codes_cut_off_at_their_longest_end_to_end`. The full picture (every tool's domain/category, plus the `prompts` list and `disabled_doc_sections`) is exposed via `tool_catalog()` and the `docker-mcp://tool-catalog` resource, so the classification is auditable at runtime, not just in the source map.

A handful of tools have **no domain at all** - `_NO_DOMAIN_TOOLS` (today `docs_lookup` and `tool_list`) - because their value isn't tied to any single Docker feature area being enabled or disabled. `_domain_for` returns `None` for these, and `None` short-circuits the `_domain_enabled` check entirely, so `DOCKER_MCP_SERVER_DISABLE` can never drop them (not even by their own name). This mirrors `@prompt(domain=None)`'s identical "cross-cutting, always available" semantics for prompts. They still register/deregister normally under `DOCKER_MCP_SERVER_READONLY`/`_NO_DESTRUCTIVE` based on their own category (a domain-less tool should still be `READ_ONLY` for this to matter in practice).

**Server `instructions` router.** `server.py` also builds the MCPServer `instructions` string - the text a client pre-loads into context alongside the server name and tool names, *before* any per-tool schema. For a lazy-loading client (e.g. Claude Code, which fetches tool schemas on demand) that's the main always-in-context surface we control, so it's written as a **router**, not docs: how to find a tool, then a per-domain one-liner mapping user vocabulary onto the domain keyword a tool search will hit, then a few tool-selection caveats. It deliberately does not enumerate tools. **Order it by what is worst to lose, and keep it under `INSTRUCTIONS_CHAR_LIMIT`** (the client cut-off, documented at the constant): the `tool_list` pointer first, domain words next, caveats last; `tests/test_server.py` enforces both. **Name a job that has no tool of its own in the blurb of the domain whose tool does it** (every task in the swarm goes under `services`), because tool names alone would send a searching agent elsewhere. It's built dynamically by `build_instructions()` from `_DOMAIN_BLURBS`, emitting a domain's line **only when that domain has a registered tool** - so `DOCKER_MCP_SERVER_DISABLE` / `_READONLY` / `_NO_DESTRUCTIVE` are all honoured through the one registration flag, and the router never advertises a domain whose tools didn't register. `finalize_instructions()` (called from `docker_mcp/__init__.py` *after* every tool module imports) writes the result through to `mcp._lowlevel_server.instructions` - MCPServer's `instructions` is a read-only property whose value is read at `run()` time, so a late write propagates to the MCP initialize handshake; the `_lowlevel_server` reach-in is guarded like `_slim_schema`. **A new tool *domain* needs a `_DOMAIN_BLURBS` entry** or the router silently omits it (`tests/test_server.py` checks the router tracks the registered domain set).

**Failure translation.** The SDK classifies a failure by exception type: a `ToolError`/`ResourceError`
keeps its message and logs at INFO, and anything else is a crash - the client gets `Error executing
tool <name>` or `Error reading resource <uri>`, the original text is withheld, and a traceback is
logged at ERROR. So `@tool()` wraps each registration in `_translate_failures`, which re-raises a
`DockerMcpError` (`docker_mcp/exceptions.py`) as `ToolError` and lets everything else through as the
crash it is. The pair is the whole contract: a refusal the model cannot read is one it will retry,
and a bug dressed as a refusal loses its traceback while putting internals on the wire.

Outside the translation sits `redaction_wire.wrap` (`docker_mcp/redaction/wire.py`), registered
outside it because a failure only becomes client-visible text at the translation: it redacts
results and error text from a redacted host.  `@resource()` therefore takes a required `scope=`, saying
which host a resource's output belongs to.  `architecture/redaction.md` covers the wire.  Redaction
reduces accidental exposure only; it is not access control.  What it does for users is in
[../REDACTION.md](../REDACTION.md).

**Results are compact JSON.** Outermost of all, `_compact_results` turns a tool's returned data into
the result a client receives. Left to itself the SDK renders a list as one text block per
item, with nothing to say they are one list. So the wrapper calls the registered tool's own
`fn_metadata.convert_result`, keeping the SDK's structured content and its output-schema check exactly
as they were, and swaps the text for the whole value as one compact block (`docker_mcp/_json_text.py:compact_json`,
matching the SDK's own encoder). The SDK passes a returned `CallToolResult` through,
checking it against the output schema again. A string, or any MCP content type, is left for the SDK to
handle unchanged. The wrapper sits outside redaction because data becomes text only once redaction has
finished with it. The conversion is looked up with the same guarded `_tool_manager` reach-in as the
schema slimming, filled in after registration. If that lookup fails, lists degrade to one block per
item rather than the server failing to start. `tests/test_json_text.py` walks the built server and fails if
that has happened to any tool, or if a tool bypassed `@tool()`. JSON resource bodies are written with
`compact_json` too, including a redacted body that the wire parses and writes back. The same test file
fails on any `indent=` keyword argument anywhere in the package, and on any JSON resource it does not
read and check itself.

The wrapper is registered but **not** returned - `@tool()` hands the module back the untranslated
callable, because translation is a wire concern. An internal caller wants the project type it can
branch on; only a client needs the SDK's. It composes outside `_wrap_with_host_guard`, so a `(ro)`
refusal is carried across too, and it preserves the signature and sync/async-ness for the reasons
that wrapper already does. This needs mcp 2.1.0 or later: 2.0.0 flattened even a
deliberately raised `ResourceError`, so the translation cannot work there.

`@resource()` is the same wrapper with `ResourceError`, and covers templates as well as static
resources: the SDK routes both through `read_resource` and classifies a template's own creation
failure identically. This too needs mcp 2.1.0 or later: 2.0.0
flattened even a deliberately raised `ResourceError`, so a resource could not explain itself at all.

**Two families are translated, and the second is the larger one.** `DockerMcpError` covers what this
code raises deliberately. `_LIBRARY_FAILURES` covers what a library raises through it: a
`docker.errors.NotFound` for any Docker object the caller named that the daemon does not have - a container, image, network, volume or plugin alike (a fixable argument) - any other
`DockerException`, any `httpx.HTTPError` from a registry or the docs endpoints (a 4xx/5xx, and
equally a connection refused or a timeout, which never reach a status check), and any
`subprocess.SubprocessError` from a CLI call. Converting at this one point rather than at the ~106
call sites that touch the SDK is the reason the table exists at all; without it the daemon's own
"No such container" never reached the model, which is most of what a caller actually hits.

Each entry names the **base** of its family, because a leaf is only ever the one whoever wrote the
entry happened to be reading: `httpx.HTTPStatusError` was listed once, and every registry timeout and
connection refusal went out generic as a result. `docker.errors.NotFound` is the only narrow entry
that earns its place, being a fixable argument where the rest of `DockerException` is a far-end
failure - and because it is narrow, order is load-bearing and it must match first. `OSError` must
never be added, because `docker.errors.APIError` is an `OSError` via `requests` and would be captured
wholesale. A test asserts the ordering against
the installed SDK rather than trusting the hierarchy to stay put.

`TRANSLATES_FAILURES` marks each wrapper so `tests/test_server.py` can walk the built server and fail
any registration that bypassed `@tool()`/`@resource()`. That check is on the server rather than on
the source of the modules that register things today, which is what lets it reach a module nobody
has written yet.

## Two layers: `docker_mcp/backend/` and `docker_mcp/tools/`

**The back end does everything that reaches Docker**, through docker-py, the CLI, SSH or a registry, and knows
nothing about MCP: it returns data and raises the project's own exceptions.  **The tools decide what a client
is offered and told.**  Dependencies run one way, from the tools to the back end.  What a function needs to know
from above, such as the configuration warnings `startup_preflight` prints, is passed in.
`tests/test_backend.py` holds this: it imports every back-end module with MCP, the server and the tools blocked,
and fails on an import of them inside a function.

`docker_mcp/tools/v2/` registers the 2.x tools from the back end until the 3.0 tools replace them, so a back-end
function that a 2.x tool is registered from still carries that tool's description as its docstring.  What
depends on the server's switches stays there: `host_list`, and leaving disabled kinds out of `system_wait`.

Each back-end file maps to one Docker SDK domain (or, for CLI-only and registry-only features, one Docker feature area) and contains the functions its tools are registered from. `docker_mcp/tools/__init__.py` imports all public modules with `*` so `docker_mcp/__init__.py` only needs `from docker_mcp import tools`. Underscore-prefixed modules (`_cli.py`, `_utils.py`) are private helpers and stay out of the star-import.

| File | Domain | Backed by |
|------|--------|-----------|
| `docker_mcp/backend/_cli.py` | Cross-platform subprocess helper (private) | - |
| `docker_mcp/backend/_ssh_proxy.py` | Per-call paramiko proxy (dial-stdio) plus the remote-exec and file-staging primitives, so CLI-backed tools reach `ssh://` daemons without a system `ssh` binary (private) | - |
| `docker_mcp/backend/_utils.py` | Shared helpers (private) | - |
| `docker_mcp/backend/_labels.py` | Provenance labels stamped on created resources (private) | - |
| `docker_mcp/backend/_results.py` | Results too large for one reply: output through a file, search filters, paging from memory (private) | - |
| `docker_mcp/backend/system.py` | `DockerClient` - connection and low-level client | docker-py |
| `docker_mcp/backend/containers.py` | Container lifecycle and management | docker-py |
| `docker_mcp/backend/images.py` | Image pull, build, push, inspect | docker-py |
| `docker_mcp/backend/networks.py` | Network create, connect, inspect | docker-py |
| `docker_mcp/backend/volumes.py` | Volume create, list, remove | docker-py |
| `docker_mcp/backend/configs.py` | Swarm configs | docker-py |
| `docker_mcp/backend/nodes.py` | Swarm nodes | docker-py |
| `docker_mcp/backend/plugins.py` | Plugin install and management | docker-py |
| `docker_mcp/backend/secrets.py` | Swarm secrets | docker-py |
| `docker_mcp/backend/services.py` | Swarm services | docker-py |
| `docker_mcp/backend/swarm.py` | Swarm init, join, leave | docker-py |
| `docker_mcp/backend/compose.py` | Docker Compose v2 | `docker compose` CLI via `_cli.py` |
| `docker_mcp/backend/stack.py` | Docker stacks (Compose-on-Swarm) | `stack_deploy`: `docker stack deploy` via `_cli.py` (core CLI, no plugin probe); the rest: docker-py, filtered on the stack label |
| `docker_mcp/backend/context.py` | Docker CLI contexts | `docker context` CLI via `_cli.py` |
| `docker_mcp/backend/buildx.py` | Buildx / BuildKit (multi-arch builds, imagetools - supersedes `docker manifest` - and build history) | `docker buildx` CLI via `_cli.py` |
| `docker_mcp/backend/scout.py` | Vulnerability scanning, SBOMs, base-image recommendations | `docker scout` CLI via `_cli.py` |
| `docker_mcp/backend/registry.py` | OCI v2 registries + Docker Hub (with 429 retry policy) | HTTPS via `httpx` (no daemon) |
| `docker_mcp/tools/prompts.py` | `@prompt(domain=...)` workflow templates | - |
| `docker_mcp/tools/resources.py` | `@mcp.resource()` doc endpoints | - |

### Waiting

`system_wait` is the one wait tool, and action tools return once their work is started (AGENTS.md), so that no
call can hang: docker-py's blocking `run` waits for the container with no timeout, and an image that never exits
would hold the call for good.

There are two exceptions, `container_exec` and `container_run(timeout_seconds=...)`, and they exist for one use
case: running something quick and getting the answer straight back. Spread over separate calls, that is too heavy
for the job: a one-shot command in a fresh container took four (`container_run`, `system_wait`, `container_logs`,
`container_remove`) where `docker run --rm` takes one, and a skipped last step left a stopped container behind.

Both are kept safe the same way. The bound is checked before anything starts - `container_run`'s against the
same `_MAX_WAIT_SECONDS` ceiling `system_wait` enforces, the most a socket timeout can carry - and running out of
time is reported as `timed_out` rather than hanging, with the command or container left running. Neither uses
docker-py's blocking calls: `container_run` waits through `system_wait`'s own container helper, and
`container_exec` reads its stream in a thread it waits on for at most `timeout_seconds`. Any failure after
`container_run` starts a container names it so it can be cleaned up.

A new exception needs the same case: a quick run-and-answer that would otherwise take several calls, with the
wait bounded in the same way.

### Results too large for one reply

A client does not show a large result: past a size limit of its own it sets the result aside rather than
showing it.  Captured CLI output is also capped at `MAX_CLI_OUTPUT_BYTES`, so a large document arrives cut
off.  `_results.py` holds what a tool needs to return such a result anyway.  The pattern is a summary by
default, and `verbose=True` for compact items, paged:

1. **Capture.** For CLI output past the capture cap, have the subcommand write a file and run it with
   `run_docker_to_file`, putting `OUTPUT_PATH` where the path goes.  It runs locally or on the `ssh://` host as
   `should_remote_exec` decides, reads the file (refusing past `MAX_OUTPUT_FILE_BYTES`) and removes it before
   returning.  It does not raise on a non-zero exit; a parsed-query tool then calls `raise_on_cli_failure`.
2. **Reduce.** Parse the output into compact items, keeping only fields an agent can act on.  A field a
   filter searches but the reply should not carry (sbom's file paths) can ride along and be dropped after
   filtering.
3. **Filter.** `keep_matching(items, [(needle, values), ...], host=host)`: case-insensitive substring
   matches, judged on each item's redacted copy so a filter cannot probe a redacted value.  It returns the
   originals.
4. **Page.** Build the call's identity with `call_identity(<tool>, <every argument but cursor>)`.  With a
   `cursor`, return `next_page(call, cursor)` before running anything; otherwise return
   `first_page(call, header, items, host=host)`.  Pages are sized by the redacted text, to
   `PAGE_BUDGET_CHARS`; a result that does not fit one page is kept in `RESULTS` (bounded by
   `STORE_CAP_CHARS`, least recently read evicted first, dropped after `IDLE_EXPIRY_SECONDS` unread), so
   every page comes from one run.  A cursor is refused for a call with any other argument changed.
5. **Return the original, not the redacted copy.**  The wire redacts every result on its way out and stays the
   one place that decides what the client receives; the redactor leaves its own markers alone, so a copy
   returned by mistake would come out unchanged, but the work would be done twice.
6. **Describe it.**  The docstring says what the default result holds, what `verbose` adds, how to pass
   `next_cursor` back, and how long a result is kept after its last read, which
   `tests/test_results.py` holds to `IDLE_EXPIRY_SECONDS` for every tool taking a `cursor`.

## MCP resources

`docker_mcp/tools/resources.py` exposes `@mcp.resource(uri, mime_type=...)` endpoints (not tools) for read-only data: the Docker SDK for Python documentation under the `docker-docs://` URI scheme, plus `docker-mcp://tool-catalog` (the live tool/domain/category snapshot from `server.tool_catalog()`), `docker-mcp://hosts` (the resolved host registry, mirroring `host_list`), and two families of "watch this specific thing over time" observability resources - **containers** (`docker-logs://{id_or_name}` bounded log tail, `docker-stats://{id_or_name}` computed usage summary) and **services** (`service-logs://{id_or_name}` bounded log tail, `service-tasks://{id_or_name}` computed task/rollout summary - running vs. desired task counts, failing tasks, and `UpdateStatus.State` if a rolling update is in progress). Each family is attachment-only: there is no `docker://containers`-style listing resource, because enumerating is what `container_list` / `service_list` / `node_list` are for and a second spelling of the same answer earned nothing (a test asserts no such index is registered). Nodes therefore have no resources at all, an index being the only thing they ever had - a per-node child would need an unbounded fan-out across every service's tasks with no single cheap call, unlike the other two families. **In multi-host mode both families are host-aware:** the default-host forms become empty-authority (`docker-logs:///{id}`, `service-tasks:///{id}`, ...) and host-qualified variants (`docker-logs://{host}/{id}`, `service-logs://{host}/{id}`, ...) are registered alongside, disambiguated by path-segment count; single-host keeps the bare forms unchanged. Registration is gated on `_hosts.is_multi()`. Container resources reuse the private `_read_log_tail` / `_read_stats_summary` helpers in `containers.py`; service resources reuse `_read_service_log_tail` / `_read_service_task_summary` in `services.py` (the latter also backs the service and stack waits behind `system_wait`); the service ones refuse at read time when `services` is disabled (mirroring `get_docs_section`), and the container ones need no such gate, since `containers` cannot be disabled. Each doc section maps to a domain via `_SECTION_DOMAINS` (registered with the server through `register_resource_domains`), so `DOCKER_MCP_SERVER_DISABLE` hides a disabled domain's sections from `docker-docs://contents` and makes `get_docs_section` refuse them. Resources follow the same docstring format as tools and are also star-imported via `docker_mcp/tools/__init__.py`.

`resources.py` also has one `@tool()`: **`docs_lookup(section=None)`** - a tool-callable mirror of the `docker-docs://` family for clients that can't read MCP resources (e.g. Claude Desktop, Cursor). It calls `list_docs_sections()`/`get_docs_section()` directly rather than duplicating their logic, so behaviour (including the per-section domain refusal above) is identical either way. It's one of `_NO_DOMAIN_TOOLS` (see "Server singleton" above) - always registered regardless of `DOCKER_MCP_SERVER_DISABLE` - since looking something up isn't tied to any one feature area. Several tool docstrings (`container_run`/`container_create`/`service_create`'s `extra_kwargs`) and prompts (`lookup_docker_docs`, `verify_docker_method`, `review_dockerfile`, `audit_container_security`) point at it as the fallback when a client can't read the equivalent resource - a new passthrough-heavy tool or docs-reliant prompt should do the same.

`resources.py` carries a second `@tool()`: **`tool_list(domain=None, category=None, keyword=None)`** - the fallback the router points an agent at when its client's own tool search misses, and the only way to ask questions no per-tool description search can express (which tools are destructive, what this server actually registered). Its `keyword` matches **any** of its words, best matches first, because an agent's words for a job rarely all appear in one summary; filler words are dropped and common endings trimmed (see `_keyword_terms`). It is a thin pass-through to `server.py:query_catalog()`, which reads `_tool_registry` directly - no reach-in to MCPServer's tool manager, because `ToolRecord` captures each tool's docstring summary and parameter names at registration. **Only registered tools are listed**: one dropped by a read-only switch or a disabled domain is absent rather than present-and-flagged, since advertising a capability the server will refuse leaks its existence; `hidden_by_configuration` reports the per-domain counts so the configuration stays auditable without naming them. Like `docs_lookup` it is in `_NO_DOMAIN_TOOLS`, so it still answers when `DOCKER_MCP_SERVER_DISABLE` has dropped every domain - a catalog that vanished exactly when the surface was most reduced would be useless. **A new tool automatically appears in it**; what needs maintaining is the docstring's first line, which is the summary a catalog row carries.

## MCP prompts

`docker_mcp/tools/prompts.py` exposes `@prompt(description=..., domain=...)` templates (the `prompt` helper imported from `docker_mcp.server`, **not** `@mcp.prompt` directly) that return rendered prompt strings to guide multi-step docker workflows (deploy, migrate, troubleshoot, prune, audit/security, networking, volume backup/restore, doc lookup). Each prompt declares its primary `domain` so `DOCKER_MCP_SERVER_DISABLE` skips it when that domain is off; use `domain=None` for general / cross-domain prompts (doc lookup, prune, disk usage) that should always register. Prompts follow the same docstring format as tools and are star-imported via `docker_mcp/tools/__init__.py`.
