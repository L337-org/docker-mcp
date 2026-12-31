# Contributing to docker-mcp-server

Contributions are welcome. The project values a tight mapping between the Docker SDK's public surface and the MCP tools we expose. By participating, you're expected to uphold the [Code of Conduct](CODE_OF_CONDUCT.md).

## Before you start

This is an [MCP](https://modelcontextprotocol.io) server: it exposes Docker operations as tools that an AI agent calls over the Model Context Protocol. If that sentence is new to you, the short version is: each function in `docker_mcp/tools/` becomes one callable "tool" an agent can invoke, with the function's docstring as the description the agent sees and its type-annotated parameters as the input schema.

The practical mental model for finding your way around:

- One file per Docker feature area (`containers.py`, `images.py`, `swarm.py`, ...), each backed by either the [docker-py SDK](https://docker-py.readthedocs.io/en/stable/) or a `docker` CLI shell-out (`compose.py`, `stack.py` for `stack_deploy` only, `context.py`, `buildx.py`, `scout.py`). See the tree below for the full map.
- Every tool function is registered centrally in `docker_mcp/server.py`, which is also where read-only/destructive classification, naming enforcement, and the domain-disable switches live.
- `AGENTS.md` (repo root) is the always-loaded brief for every assistant, and the map of everything else: it carries the conventions and a table pointing at the deeper notes. Those notes live in `architecture/` - one file per area, listed in `AGENTS.md`'s table - and they are the canonical detail for humans and assistants alike. This file (`CONTRIBUTING.md`) covers the practical day-to-day: setup, the checklist for adding a tool, testing conventions, and submitting changes. If something isn't covered here, look at `AGENTS.md`'s table and follow it into `architecture/`.

## Project layout

```
.
├── docker_mcp/            # the package - `python -m docker_mcp` runs the server
│   ├── __init__.py        # defines `main()`; side-effect-imports `server` and `tools`
│   ├── __main__.py        # calls `main()` so `python -m docker_mcp` works
│   ├── server.py          # the `MCPServer` singleton `register(Tool(...))` and the `@prompt()` decorator
│   ├── _actions.py        # what a tool and its actions are, read from their functions, and the check on a call's arguments (private)
│   ├── _call.py           # the one route every call takes, top to bottom (private)
│   ├── _failures.py       # library failures given a project type, and what to do about each (private)
│   ├── _fields.py         # `fields` and `full`: which parts of an object a result carries (private)
│   ├── _jobs.py           # the operations that outlast their call, until their outcome is collected (private)
│   ├── _list.py           # what every `list` does: filters, counting, more fields for each row (private)
│   ├── _logs.py           # how every tool shows log lines (private)
│   ├── _operations.py     # what each operation does to state, and the hosts that refuse it (private)
│   ├── _output.py         # what a result looks like and how it is published (private)
│   ├── _plans.py          # removing what a prune found, and the plan a dry run gives (private)
│   ├── _rows.py           # the rows of a result: joined over hosts, searched and paged (private)
│   ├── _tasks.py          # the protocol's tasks extension: such an operation as a client that supports it sees it (private)
│   ├── _together.py       # calls made at the same time, with a limit for each host (private)
│   ├── _words.py          # how every tool writes sizes, times, ages, IDs and labels (private)
│   ├── _env.py            # environment-variable lookup with alias support (private)
│   ├── _hosts.py          # DOCKER_MCP_SERVER_HOSTS registry: label -> pinned daemon URL (private)
│   ├── _json_text.py      # compact JSON for tool results (private)
│   ├── exceptions.py      # the project's exception types
│   ├── redaction/         # credential redaction of what the server returns; not access control (see REDACTION.md)
│   ├── backend/           # everything that reaches Docker, one file per Docker feature area; knows nothing about MCP
│   │   ├── _archives.py   # looking inside a tar archive and expanding one, trusting nothing in it (private)
│   │   ├── _uploads.py    # reading back what was copied into a container, to say whether it is right (private)
│   │   ├── _cli.py        # cross-platform subprocess helper for docker CLI shell-outs (private)
│   │   ├── _labels.py     # provenance labels stamped on the objects the server creates (private)
│   │   ├── _log_lines.py  # a log split into its lines, redacted (private)
│   │   ├── _record.py     # what this server did to each container, for a diagnosis to go by (private)
│   │   ├── _results.py    # large results: output through a file, search filters, paging from memory (private)
│   │   ├── _ssh_proxy.py  # paramiko SSH plumbing shared by the CLI-backed tools (private)
│   │   ├── _storage.py    # the archives the server keeps: where, how long for, and what is deleted to make room (private)
│   │   ├── _utils.py      # shared helpers (drop_none, join_bounded, MAX_PAYLOAD_BYTES) (private)
│   │   ├── system.py      # DockerClient connection + lazy `_get_client()` helper
│   │   ├── containers.py
│   │   ├── files.py       # the stored files where they meet Docker: putting them elsewhere, and redaction
│   │   ├── images.py
│   │   ├── networks.py
│   │   ├── volumes.py
│   │   ├── configs.py
│   │   ├── secrets.py
│   │   ├── nodes.py
│   │   ├── services.py
│   │   ├── swarm.py
│   │   ├── plugins.py
│   │   ├── compose.py     # `docker compose` CLI plugin (shells out via _cli.py)
│   │   ├── stack.py       # Compose-on-Swarm: `docker stack deploy` via _cli.py, the rest via docker-py
│   │   ├── context.py     # `docker context` CLI (shells out via _cli.py)
│   │   ├── buildx.py      # `docker buildx` CLI plugin (shells out via _cli.py)
│   │   ├── scout.py       # `docker scout` CLI plugin (shells out via _cli.py)
│   │   ├── docs.py        # Docker's reference documentation pages, over HTTPS (no daemon)
│   │   ├── waits.py       # waiting for any of these to be as it is wanted
│   │   └── registry.py    # OCI v2 registries + Docker Hub HTTPS APIs (no daemon)
│   ├── objects/           # what a client is shown of each kind of Docker object, one module for each
│   └── tools/             # what the server offers to clients, built on `backend/`
│       ├── containers.py  # the `container` and `container_write` tools
│       ├── files.py       # the `file` and `file_write` tools
│       └── jobs.py        # the `job` and `job_write` tools
├── tests/                 # pytest suite, mirrors `docker_mcp/backend/` and `docker_mcp/tools/`
│   └── integration/       # tests that hit a real Docker daemon or docker.io
├── assets/                # bundle assets (e.g. the .mcpb icon) packed into the Desktop Extension
├── scripts/               # developer convenience scripts (not used by CI) - e.g. build-mcpb.sh
└── dist/                  # build output (git-ignored) - local .mcpb test bundles land here
```

Each `docker_mcp/backend/<file>.py` has a matching `tests/test_<file>.py`, except `docs.py`, whose tests are in `tests/test_backend_docs.py` because `tests/test_docs.py` checks the documentation. `tests/test_backend.py` fails if the back end imports MCP, the server or the tools. Back-end modules that wrap CLI features must funnel every subprocess call through `docker_mcp/backend/_cli.py` so the cross-platform safety concerns (binary discovery, no shell, UTF-8 decoding, output capping, Windows console suppression, env scrubbing) live in one place.

New Docker functionality goes in the matching existing file (e.g. a new volume operation goes in `volumes.py`), not a new file - a new `docker_mcp/backend/<domain>.py` is only for a Docker feature area that doesn't exist in the tree above.

## Conventions

**Adding a tool, or an action to one: follow [`architecture/adding-a-tool.md`](architecture/adding-a-tool.md).**  An
action is one Python function: its parameters, return type and docstring are what a client is shown and what is checked.
[`architecture/tool-descriptions.md`](architecture/tool-descriptions.md) says what makes a good description.

- A tool module registers with `register` from `docker_mcp.server`, and a prompt module with `prompt`. Nothing registers on `mcp` directly: that skips the guard, redaction and the rest of the one route, and `tests/test_tool_contract.py` fails on it.
- Every back-end operation and every action needs an entry in `OPERATIONS` in `docker_mcp/_operations.py` (`READ_ONLY` / `MUTATING` / `DESTRUCTIVE`); it drives the tool's `ToolAnnotations`, the host guard and the read-only env switches, and `tests/test_operations.py` fails if it drifts. A tool's *domain* (for `DOCKER_MCP_SERVER_DISABLE`) is its module's name, so putting it in the right `docker_mcp/tools/<domain>.py` file is all that's needed.
- A tool is named for its object (`container`), with `_write` after it if it changes things. A back-end operation's name follows `<management-command>_<verb>`, anchored to the docker CLI's own management-command structure (`docker container ls` -> `container_list`), with long-form verbs (`list`/`remove`/`inspect`, never `ls`/`rm`/`get`). `tests/test_naming.py` enforces this - a new tool with a short-form verb or an unapproved prefix fails CI. See the "Conventions" section of `AGENTS.md` for the full rule, including identifier parameter naming (`id_or_name`, `name`/`names`, `repository`).
- Line length is 120 characters, enforced by `tests/test_docstrings.py::test_no_python_line_exceeds_the_documented_limit` over every `.py` file git would commit. Do not rely on ruff for it: its E501 exempts some long lines by design, such as one that is long only because of a trailing `# noqa`.
- CLI shell-outs must go through `docker_mcp/backend/_cli.py:run_docker` - never call `subprocess.run` directly from a tool module. The helper enforces `shell=False`, resolves the binary via `shutil.which` (cross-platform), decodes output as UTF-8 with replace, caps the captured bytes, scrubs the environment, and suppresses console pop-ups on Windows.
- A tool with non-obvious behaviour (side effects, preconditions, a non-obvious failure mode, or overlap with another tool) needs more than a one-line summary - add a short paragraph covering when to use it vs. the alternative, side effects/preconditions, and concrete parameter formats. Verify any factual claim against the live docker-py docs / Engine API spec rather than assuming; see [`architecture/tool-descriptions.md`](architecture/tool-descriptions.md) for the full convention, the quality standard it is scored against, and why it matters.

## Verifying the SDK before writing code

To prevent hallucinated method names, the project includes a `/docker-sdk` Claude Code skill that fetches the live Docker SDK for Python documentation, inventories what's already exposed, and produces a gap analysis. Run it before adding new tools:

```
/docker-sdk                    # full gap analysis
/docker-sdk containers         # focus on a single domain
```

If you're not using Claude Code, check method names and signatures directly against the [docker-py docs](https://docker-py.readthedocs.io/en/stable/index.html) (or, for SDK gaps, the [low-level `APIClient`](https://docker-py.readthedocs.io/en/stable/api.html)) before writing a call - don't assume a method exists because it sounds plausible.

## Testing conventions

Unit tests mock the Docker client rather than hitting a real daemon, patching `_get_client` (or, for CLI-backed modules, `run_docker`) at the point the tool module looks it up. A minimal example, from `tests/test_volumes.py`:

```python
from unittest.mock import MagicMock, patch

from docker_mcp.backend.volumes import volume_inspect


def test_volume_inspect():
    volume = MagicMock()
    volume.attrs = {"Name": "myvol"}
    with patch("docker_mcp.backend.volumes._get_client") as mock_client:
        mock_client.return_value.volumes.get.return_value = volume
        assert volume_inspect("myvol") == {"Name": "myvol"}
```

Integration tests (`tests/integration/`) call the real tool function against an actual Docker daemon and are auto-marked `@pytest.mark.integration` by `tests/integration/conftest.py`, which also provides an autouse `skip_if_no_daemon` fixture - they're skipped automatically (not failed) when no daemon is reachable, so it's safe to run the full suite without Docker running. They're excluded from the default `pytest` invocation (`-m 'not integration'` in `pyproject.toml`); run them explicitly with `uv run pytest -m integration -v`.

Beyond the one-test-module-per-source-module rule, four test modules are not tied to a source module
and are easy to break without noticing:

- **`tests/test_docs.py`** checks the repo's own prose: today, that any line describing the CLI-backed
  surface enumerates a complete set of those domains. It derives the expected set from `server.py`'s
  `_CLI_DOMAINS` / `_REMOTE_EXEC_DOMAINS` rather than copying it, so adding a CLI-backed domain fails
  here until every enumeration in the docs names it. It exists because that one list was wrong in six
  places across a single feature branch. A line that legitimately carries a marker phrase without
  enumerating gets a recorded exemption there, rather than the rule being loosened.
- **`tests/test_skill.py`** checks the `skills/l337-docker/` agent skill: frontmatter,
  cross-references, no orphaned files, licence and attribution, and one canonical lowercase provenance
  label, plus a regression guard per shell or CLI trap the skill hit while being written. It also
  fails if a domain of the server is never mentioned in the skill. Its negative guards deliberately police fenced code blocks only: prose has to be able to
  name an invalid form in order to warn about it.
- **`tests/integration/test_cli_flag_drift.py`** reads the argv each CLI-backed tool builds and asserts
  every literal flag still appears in the installed CLI's `--help`. A mocked unit test cannot catch
  this class of drift, because what changed is outside the mock. It carries a `_MIN_FUNCTIONS_CHECKED`
  floor so an extractor that stops matching fails loudly rather than passing while verifying nothing,
  and it has no exemption list by design: a flag surviving only as a hidden alias gets migrated, not
  exempted.
- **`tests/integration/test_remote_exec.py`** is the exception to needing a daemon. It exercises the
  SSH remote-exec fallback against a real remote host, gated on `DOCKER_MCP_TEST_SSH_HOST=ssh://user@host`
  (deliberately *not* in the `DOCKER_MCP_SERVER_*` namespace: it configures the test, not the server).
  It overrides the autouse daemon fixture and skips cleanly when unset. Everything it runs remotely is
  read-only.
- **`tests/integration/test_container_tool.py`** runs every action against the local daemon and, with the same
  variable set, over SSH. There it creates a container of its own and removes it.

**An integration test skips only for a cause it can name.** `tests/integration/conftest.py` provides
`fail_unless_environmental` (for a CLI result) and `fail_unless_environmental_error` (for a raised
exception). Each matches the failure against `_ENVIRONMENTAL_SIGNALS` and **fails** when nothing
matches, on the basis that an unrecognised failure is a product defect until shown otherwise. Both
search stdout *and* stderr, because the CLI and its plugins are inconsistent about which stream an
error lands on. This exists because three `scout` tools shipped passing a `--format` flag that
`docker scout quickview` and `recommendations` do not define: the tests skipped on *any* non-zero exit,
so on a fully working machine the defect was reported as "unreachable (offline or auth required?)" and
nobody looked. A precondition check (plugin absent, daemon not a swarm manager) is a legitimate skip
and stays; a blanket `except Exception` around a fixture is not. **Widen `_ENVIRONMENTAL_SIGNALS`
rather than the skip.**

## Checklist when adding a new tool module

The tool itself is covered step by step in [`architecture/adding-a-tool.md`](architecture/adding-a-tool.md); this is what a new Docker feature area needs around it.

When you add a new `docker_mcp/backend/<domain>.py` (especially for a CLI feature outside docker-py),
update **all** of these. Several fail CI if missed, but not all of them do:

1. **`docker_mcp/tools/__init__.py`** - import the module that registers its tools.
2. **`docker_mcp/_operations.py`** - an `OPERATIONS` entry for every new operation (`READ_ONLY` / `MUTATING` / `DESTRUCTIVE`), or `tests/test_operations.py` fails. Tool names must follow the naming convention (`tests/test_naming.py` fails otherwise; a new domain also adds its prefix to that test's approved list). A new module is a new **domain**, so it also needs a `_DOMAIN_BLURBS` entry in `docker_mcp/server.py` - a one-line router blurb - or the `instructions` router omits it; `tests/test_server.py` fails and names the missing domain.
3. **`tests/test_<domain>.py`** - unit tests using mocks (no real daemon).
4. **`tests/integration/test_<domain>.py`** - at least one happy-path test against a real daemon (or override the `skip_if_no_daemon` fixture if the module doesn't need one).
5. **`docker_mcp/backend/docs.py`** - a section under `SDK_SECTIONS` or `EXTERNAL_SECTIONS` pointing at the authoritative docs, and its domain in `SECTION_DOMAINS`.
6. **`README.md`** - append to "What the agent can do", and to "Security considerations" if the module introduces a new class of risk.
7. **`SECURITY.md`** - only if that new class of risk goes beyond what is already documented.
8. **`MCP_VS_SKILLS.md`** - it describes the released 2.x tools, so its counts stay as they are. Do add a `reference/` entry to the skill covering the CLI equivalent; a genuinely uncoverable tool is recorded under "Structural gaps" rather than left out silently.
9. **`AGENTS.md` and the matching `architecture/` file** - carry the architecture or convention change into whichever of them holds the rule. `AGENTS.md` is what every assistant loads, including the reviewer on each pull request, so a rule that never reaches it is a rule nobody applies.

If you are only adding a tool or two to an *existing* domain file rather than a whole new module,
items 1 and 7 don't apply, but the rest still do wherever relevant: a new tool still needs its
`OPERATIONS` entry, and unit and integration test cases, even
where the files themselves already exist.

## Local development

```bash
# install dependencies (creates .venv, installs runtime + dev deps)
uv sync

# run the server
uv run python -m docker_mcp
# ...or via the installed console script
uv run docker-mcp

# unit tests (integration tests are excluded by default)
uv run pytest -v

# integration tests - require a running Docker daemon at $DOCKER_HOST
uv run pytest -m integration -v

# lint, format, type-check, docstring/signature agreement
uv run ruff check .
uv run ruff format .
uv run pyright
uv run pydoclint docker_mcp

# install the pre-commit hook (one-time, runs ruff on every commit)
uv run pre-commit install

# add a runtime dependency
uv add <package>

# add a development dependency
uv add --group dev <package>
```

## Submitting your change

CI (`.github/workflows/premerge.yaml`) runs on every pull request and push to `main`, and must pass before merging:

- `pytest` - two separate jobs: unit tests (`uv run pytest -v`, same as local) and integration tests (`uv run pytest -m integration -v`) against the real Docker Engine the `ubuntu-latest` runner ships with. You don't need a local daemon to contribute - `uv run pytest -v` alone (which excludes integration tests by default) is enough to check your change; the integration job will exercise it in CI.
- `ruff check` and `ruff format --check` - lint and formatting; run `uv run ruff check . && uv run ruff format .` locally to fix both before committing (the pre-commit hook from `uv run pre-commit install` runs `ruff check --fix` and `ruff format` automatically on each commit, so this is usually already handled for you).
- `pyright` - type-check.
- `pydoclint` - every docstring agrees with its signature; run `uv run pydoclint docker_mcp` locally.
- CI installs with `uv sync --locked`, which **fails** if `uv.lock` disagrees with `pyproject.toml` rather than silently re-locking. If you change a dependency, run `uv lock` and commit the updated lockfile alongside `pyproject.toml`.

Not required: `Check tool definitions` - what the rating on Glama takes marks off for without a model; run `uv run scripts/measure-definitions.py --lint` locally. It uses the newest release of Glama's method, so it can fail with nothing wrong in your change.

`AGENTS.md` is the single instruction file, so there is no documentation pair to keep in step and
no mirror check. A rule belongs in it, or in the `architecture/` file that owns the detail.

Keep PRs focused - one logical change per PR is easier to review than a bundle of unrelated fixes. For anything beyond a small, self-contained fix, consider opening an issue first (see "Reporting issues" below) so the approach can be discussed before you invest time in an implementation.

## Building a local Desktop Extension (.mcpb)

To smoke-test the Claude Desktop Extension locally, pack a bundle with the developer helper in `scripts/`:

```bash
# pack dist/docker-mcp-server-<version>.mcpb (auto-increments -1, -2, ... if it exists)
scripts/build-mcpb.sh

# ...or give it an explicit name (a .mcpb extension is added if missing)
scripts/build-mcpb.sh my-test-bundle
```

It reads the version from `pyproject.toml`, creates `dist/` if needed, writes a `.sha256` alongside the bundle, and packs via Anthropic's `mcpb` CLI (a global `mcpb`, else `npx @anthropic-ai/mcpb`; see `--help` for the `MCPB=` override). The official release bundle is built separately by the `mcpb` job in `.github/workflows/publish.yaml` - this script is for local testing only and is **not** used by CI.

## Reporting issues

Bug reports and feature requests have templates that you can choose when you [`create an issue`](https://github.com/L337-org/docker-mcp/issues/new/choose). Please select the correct issue type and follow the template.
