<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Server internals: registration, the two layers and prompts

Deep detail behind the summaries in [../AGENTS.md](../AGENTS.md).
Read this before changing `docker_mcp/server.py` or anything under `docker_mcp/backend/` or `docker_mcp/tools/`.

## Entry point

The `docker_mcp` package is the entry point. `docker_mcp/__init__.py` defines `main()` and side-effect-imports the `server` and `tools` submodules (which registers every tool). `docker_mcp/__main__.py` calls `main()` so `python -m docker_mcp` works; the installed `docker-mcp` console script also targets `docker_mcp:main`.

## Server singleton (`docker_mcp/server.py`)

Instantiates `MCPServer` (from `mcp.server.mcpserver`), exports the `mcp` object, and exports `register`, for tools, and `prompt`. **A module under `tools/` imports those, never `mcp`**: a tool given to the SDK directly would skip the guard, redaction and everything else on the one route, and `tests/test_tool_contract.py` fails on it. Both gate on `DOCKER_MCP_SERVER_DISABLE`.

```python
from docker_mcp.server import register  # tool modules: register(Tool(...))
from docker_mcp.server import prompt  # prompt modules (with domain=...)
```

**What a tool does to state** is in `OPERATIONS` (`docker_mcp/_operations.py`): every back-end operation and every action -> `READ_ONLY` / `MUTATING` / `DESTRUCTIVE`. `register` uses it to (a) leave out what the switches turn off and (b) attach `ToolAnnotations`. `DOCKER_MCP_SERVER_READONLY` leaves out a whole tool unless all its actions are read-only, because an action that only reads may sit in a tool that changes things for a reason: a swarm's join tokens are secrets. `DOCKER_MCP_SERVER_NO_DESTRUCTIVE` leaves out the destructive actions of a tool, and the tool only when none is left. The hints are a client's only way to decide without reading the arguments, and there is one set for a tool, so they give the most that any action offered does.  `destructiveHint` is true for every tool that is not read-only, whatever `OPERATIONS` says, as the protocol has false mean "only additive updates": `cancel` of `job_write` ends work, but destroys nothing that `DOCKER_MCP_SERVER_NO_DESTRUCTIVE` is there to keep. `title` is what a person asked to allow the tool reads, in clients that show it, so each tool gives its own ("Change containers"); some external directories (e.g. the Claude Connectors Directory) also require one on every tool.

**Env-var naming.** All server tunables are namespaced `DOCKER_MCP_SERVER_*` (matching the published package/image name `docker-mcp-server`); the pre-rename `DOCKER_MCP_*` alias spellings were removed in 2.0. Read env vars through `docker_mcp/_env.py` - `read_env("DOCKER_MCP_SERVER_NAME")` or `env_flag(...)`. The helper still supports alias fallbacks (`read_env(canonical, *aliases)` with a one-time stderr deprecation notice) for any future rename; no alias is currently registered. `_env.py` lives at the package root (not under `tools/`) so `server.py` can import it without pulling in `docker_mcp.tools`, which would be a circular import at registration time; `_utils.py` re-exports `env_flag` / `read_env` for tool modules. A new tunable adds a canonical `DOCKER_MCP_SERVER_*` name.

After registering each tool, `register` also calls `_slim_schema` on the tool's advertised `inputSchema` to delete four information-free patterns: (a) pydantic's `title` annotations (the title-cased field name on every property/`$def`, plus the top-level `<tool>Arguments` title); (b) the `{"type": "null"}` branch of a nullable `anyOf` (an `X | None` param - redundant with the field's optionality, dropped only when a sibling `default` is present so a required nullable can't be misrepresented); (c) `additionalProperties: true` (the JSON Schema default; a schema-valued `additionalProperties` is kept); and (d) `default: null` (absence from `required` says it already; any other default is kept). It's display-only: call-time validation runs off the tool's separate `fn_metadata`, so the slim never changes behaviour. `tests/test_server.py` asserts none of the four survive on any registered tool.

`register` also records each tool's **domain** - the leaf of the module its actions are in (`docker_mcp.tools.containers` -> `containers`) - so the orthogonal `DOCKER_MCP_SERVER_DISABLE=<domains>` switch can drop a whole feature area (e.g. `swarm,plugins`) from the registered surface regardless of category. A tool registers only if an action survives the read-only switches *and* its domain is not disabled. `DOCKER_MCP_SERVER_DISABLE` reaches beyond tools: the `prompt(domain=...)` helper skips a disabled domain's prompts too. **`system` and `containers` cannot be disabled** (`ALWAYS_ON_DOMAINS`): `DISABLED_DOMAINS` is the *effective* set with them removed, so no gate needs a special case, while `IGNORED_DISABLED_DOMAINS` keeps what was asked for and refused. `disable_switch_warnings()` turns both that and an unknown domain name into operator-worded sentences. `configuration_warnings()` joins those to the redaction settings' warnings (see [redaction.md](redaction.md)) and is the single source for the startup `WARNING` lines (`startup_preflight`) and a fixed pointer line at the very top of the instructions router, which tells the agent to tell the user. The pointer is fixed text, not the warnings: the operator's names would make its length unbounded, and the longest rendering, misconfigured switch included, is held under `INSTRUCTIONS_CHAR_LIMIT` by `test_instructions_fit_claude_codes_cut_off_at_their_longest_end_to_end`.

**Server `instructions` router.** `server.py` also builds the MCPServer `instructions` string - the text a client pre-loads into context alongside the server name and tool names, *before* any per-tool schema. For a lazy-loading client (e.g. Claude Code, which fetches tool schemas on demand) that's the main always-in-context surface we control, so it's written as a **router**, not docs: a per-domain one-liner mapping user vocabulary onto the domain keyword a tool search will hit, then a few tool-selection caveats. It deliberately does not enumerate tools. **Order it by what is worst to lose, and keep it under `INSTRUCTIONS_CHAR_LIMIT`** (the client cut-off, documented at the constant): the domain words first, caveats last; `tests/test_server.py` enforces both. **Name a job that has no tool of its own in the blurb of the domain whose tool does it** (every task in the swarm goes under `services`), because tool names alone would send a searching agent elsewhere. It's built dynamically by `build_instructions()` from `_DOMAIN_BLURBS`, emitting a domain's line **only when that domain has a registered tool** - so `DOCKER_MCP_SERVER_DISABLE` / `_READONLY` / `_NO_DESTRUCTIVE` are all honoured through the one registration flag, and the router never advertises a domain whose tools didn't register. `finalize_instructions()` (called from `docker_mcp/__init__.py` *after* every tool module imports) writes the result through to `mcp._lowlevel_server.instructions` - MCPServer's `instructions` is a read-only property whose value is read at `run()` time, so a late write propagates to the MCP initialize handshake; the `_lowlevel_server` reach-in is guarded like `_slim_schema`. **A new tool *domain* needs a `_DOMAIN_BLURBS` entry** or the router silently omits it (`tests/test_server.py` checks the router tracks the registered domain set).

**One route.** `Route` (`docker_mcp/_call.py`) is what the SDK is given for every tool, and
[adding-a-tool.md](adding-a-tool.md) says what it does in order.  It gives the SDK a finished `CallToolResult`, so
nothing about a result is left to the SDK, and its text is written with `docker_mcp/_json_text.py:compact_json`,
which a test compares with the SDK's own encoder.  `tests/test_json_text.py` fails on any `indent=` keyword argument
anywhere in the package.

**Arguments are checked before the call.** The SDK drops an argument a tool does not have without saying so, and
the agent then reads an answer to a question it did not ask.  `StrictArguments` works through the SDK's hook around
`tools/call`, so it runs only for a call that comes over the protocol: `mcp.call_tool` goes round it, and a test of a
refusal needs a client (the `ask` fixture).

**What a failure says.** The SDK classifies one by its type: a `ToolError` keeps its message, and anything else is
reported as `Error executing tool <name>` with the text withheld.  `Route` raises a `ToolError` for every failure.
One the project or a library raises on purpose is given with its text, after what was being done and to what, and
before what to do next (`docker_mcp/_failures.py:explain`).  One nobody anticipated is a fault in this server: the
client is given its type and told to tell the user, and its text and traceback go to the log.  An agent told nothing
can only try again.  Every message is redacted, and raised outside the handler so that the cause, which is not, is
not chained to it.  Redaction reduces accidental exposure only; it is not access control.  See
[redaction.md](redaction.md) for how it works and [../REDACTION.md](../REDACTION.md) for what it does for users.

**Two families are anticipated, and the second is the larger one.** `DockerMcpError` covers what this
code raises deliberately. `LIBRARY_FAILURES` covers what a library raises through it: a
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

## Two layers: the back end, and what is built on it

**The back end does everything that reaches Docker**, through docker-py, the CLI, SSH or a registry, and knows
nothing about MCP: it returns what Docker said and raises the project's own exceptions.  It is thin, so that several
tools can use one function.  **The front end decides what a client is offered and told**: `docker_mcp/objects/` says
what is shown of each kind of object, once for every tool that shows one, and `docker_mcp/tools/` has the tools.
Dependencies run one way, from the tools to the objects to the back end.

A log is the exception: the back end splits it into lines and takes the times off (`backend/_log_lines.py`).
Redaction has to see the lines together and without Docker's times between them, or it misses a credential written
over several.

What a back-end function needs to know from above, such as the configuration warnings `startup_preflight` prints, is passed in.
`tests/test_backend.py` holds this: it imports every back-end module with MCP, the server, the objects and the tools blocked,
and fails on an import of them inside a function.

A back-end function no tool calls may carry a tool's description as its docstring, as the starting point for the
tool built on it.  Once one calls it, its docstring is for whoever writes that tool.
`OPERATIONS`, and the tables in `docker_mcp/redaction/`, go by the name of a back-end function or of a tool's action,
and `tests/test_operations.py` holds the first to exactly those.

`tests/stand_in.py` registers every back-end operation as a tool, so the guards, switches, redaction and schema
handling are tested on real signatures without depending on what the server offers.  A test of what it does offer
must start a child process that does not import the stand-in.

Each back-end file maps to one Docker SDK domain (or, for CLI-only and registry-only features, one Docker feature
area).  Underscore-prefixed modules (`_cli.py`, `_utils.py`) are helpers the others share.

| File | Domain | Backed by |
|------|--------|-----------|
| `docker_mcp/backend/_cli.py` | Cross-platform subprocess helper (private) | - |
| `docker_mcp/backend/_ssh_proxy.py` | Per-call paramiko proxy (dial-stdio) plus the remote-exec and file-staging primitives, so CLI-backed tools reach `ssh://` daemons without a system `ssh` binary (private) | - |
| `docker_mcp/backend/_utils.py` | Shared helpers (private) | - |
| `docker_mcp/backend/_labels.py` | Provenance labels stamped on created resources (private) | - |
| `docker_mcp/backend/_record.py` | What this server did to each container, kept in memory so that a diagnosis can say what was its own doing (private) | - |
| `docker_mcp/backend/_storage.py` | The files the server keeps ([files.md](files.md)) (private) | - |
| `docker_mcp/backend/_archives.py` | Looking inside a tar archive and expanding one (private) | - |
| `docker_mcp/backend/_uploads.py` | Reading back what was copied into a container (private) | - |
| `docker_mcp/backend/files.py` | The stored files where they meet Docker: putting them elsewhere, and redaction | - |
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
| `docker_mcp/backend/docs.py` | Docker's reference documentation pages | HTTPS via `httpx` (no daemon) |

### Operations that take long

No call is held up for as long as its work may take: some clients give a call up after a minute, and then lose its
answer.  An action that can take long takes a `Job` (`docker_mcp/_jobs.py`) and runs in a thread of its own.  `Route`
does the rest, for every tool alike:

| The client | The outcome comes in the call within | After that |
|---|---|---|
| says on this call that it supports the protocol's tasks | `TASK_AFTER_SECONDS` | the call becomes a task (`docker_mcp/_tasks.py`) |
| does not | `REFERENCE_AFTER_SECONDS` | a reference, with what has been written so far, for `job` to wait for |

- **The outcome is made once**, by the route, so it is the same as a direct answer, a task's or a `wait`'s.  A task's
  status message has the reference, so either way leads to the other.
- **`wait` holds a call for `MOST_SECONDS`** without tasks, then says that it is not over, and can be asked again.  With
  them it is a task itself, and waits for as long as `timeout_seconds` says.
- **An operation that is a task already is not waited for** by a client that has tasks: `wait` says at once that its
  outcome comes by itself.  An agent may ask whatever its client told it, and each such wait would be one more task.  It
  is not held until the outcome is there either, since a task is there to leave the agent free.  A client may show the
  model only the task's ID and not the reference, so `job` takes either.  With `timeout_seconds` 0 the answer also has
  what the command has written so far.
- **A condition that can no longer be met is an error**, saying why, and is found at once: one that has exited will not
  become healthy.
- **All of a command's output can be had.**  Where a result leaves any out, for its size, `limit`, `match` or a cut
  error, the whole log is saved, redacted, and the result has its reference for `file`.  What Docker's connection lost,
  or went past `MAX_PAYLOAD_BYTES`, cannot be, and `cut` says so.
- **Jobs are in memory alone.**  A reference says which run of the server gave it, so one from before a restart is
  answered with "no longer tracked, and may have finished", and not as one that never was.  Nothing is written to disk
  to say more, since what it said could be out of date.  A task has no such words: the protocol has one error for it.
- **A job lets go of its reader when it ends**, or each one kept would hold all its command wrote.
- **On an `ssh://` host few may run at once** (`MOST_OVER_SSH`): each can hold a channel, of which
  sshd allows only so many (`SSHD_SESSIONS`).

Docker cannot stop an exec.  So a command is started with `JOB_VARIABLE` in its environment, which all that it starts
inherits, and cancelling looks in the container for the processes that have it.  They are signalled in one call: one at
a time, a shell would go on to its next command when the first had gone.  In an image with no shell there is nothing to
look with, and the result says that the command is still running.  Neither the process ID Docker gives, which is the
host's, nor stopping the container, which has work of its own, would do.

docker-py takes a lost connection for the end of a command's output.  `container_exec` therefore asks Docker whether the
command has ended too, and says that output is missing where it had not.

`run`, `start` and `restart` also look at the container again a second after starting it, unless it has already
stopped or been restarted, since one that fails usually does so at once and Docker reports the start as a success.
`kill` with a `signal` does the same, since a container takes a moment to act on one.

### Results too large for one reply

A client does not show a large result: past a size limit of its own it sets the result aside rather than
showing it.  Captured CLI output is also capped at `MAX_CLI_OUTPUT_BYTES`, so a large document arrives cut
off.  `_results.py` holds what a tool needs to return such a result anyway.  A tool made of actions uses only the first
step: the rows it returns are searched and paged for it (`docker_mcp/_rows.py`, and `first_rows` and `next_rows`
here).  Any other gives a summary by default, and `verbose=True` for compact items, paged:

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
5. **Return the original, not the redacted copy.**  Every result is redacted on its way out; the redactor leaves its
   own markers alone, so a copy returned by mistake would come out unchanged, but the work would be done twice.
6. **Describe it.**  The docstring says what the default result holds, what `verbose` adds, how to pass
   `next_cursor` back, and how long a result is kept after its last read, which
   `tests/test_results.py` holds to `IDLE_EXPIRY_SECONDS` for every tool taking a `cursor`.

## MCP prompts

Use `@prompt(description=..., domain=...)` from `docker_mcp.server`, **not**
`@mcp.prompt`: it skips a prompt whose `domain` is disabled, and with `multi_host=True` registers one only when
several hosts are configured.  Use `domain=None` for a prompt about no one domain.
