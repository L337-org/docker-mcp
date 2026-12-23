<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Adding a tool

One tool covers one kind of Docker object, and an `action` says what to do with it.  A tool reads or it
changes things, never both, because a client decides what to allow by tool, not by action.
`docker_mcp/tools/containers.py` is the example to copy.

## How a call travels

1. **Arguments are checked** (`docker_mcp/_actions.py`) before anything runs.  An unknown argument, a wrong
   value, a missing one, or one that belongs to another action is refused, saying what is accepted.  The value
   given is never repeated: it may be a credential in the wrong place.
2. **The tool runs once for each host asked for**, inside the host guard, the failure wording and redaction
   (`docker_mcp/server.py`).  It returns plain data for that one host.
3. **The result leaves by one route** (`docker_mcp/_output.py`), which joins several hosts, searches and pages
   rows, names the host, drops empty values, checks the result against its published shape and writes compact
   JSON.  Search and paging come after redaction, so neither can find out a hidden value.

So a tool never writes JSON, names its host, pages, searches or words a failure from Docker.  To change how any
of that works, change the shared module, once.

## Steps

1. **Back end** (`docker_mcp/backend/<domain>.py`): a function for each read or change, returning plain data
   and raising the project's exceptions.  Give a summary the fields that are useful, leaving out defaults,
   and Docker's own document beside it under `raw`.  Its docstring is for whoever writes the tool.  Changing what
   an existing one returns means moving its tests, and any entry for it in `tests/test_naming.py`.

   **Redact before reshaping.**  Pass what Docker sent through `redact_for_host`, or lines of text through
   `redact_lines_for_host`, before cutting, joining, quoting or splitting it.  Redaction also runs on the result,
   but by then a credential that was cut or quoted no longer looks like one.
2. **Shapes** (`docker_mcp/tools/<domain>.py`): a `TypedDict` for each action's result, extending `Result`, or
   `Rows` where it is a list of things.  These are the published schema, so describe a key only where its name
   does not say enough.  Mark the class `# noqa: DOC601,DOC603`.
3. **`ToolSpec`**: every action, with its shape, the parameters it `takes` and `needs`, and which key holds its
   `rows`.  An action with `rows` has `match`, `regex`, `limit` and `cursor` without declaring them.  Set
   `several_hosts` only on a tool that changes nothing, and `not_found` to how to find the right name.  Where an
   action `joins`, every other value in its result is a number, a list or a dict.
4. **The function**, decorated `@tool(spec=SPEC)`.  Its docstring is the description: what the tool is for and
   one line for each action.  Describe a parameter in its annotation, with `Field`, and only where the name,
   type and default do not say it.
5. **`docker_mcp/server.py`**: one entry for the tool in `TOOL_CATEGORIES`, and make the domain's line in
   `_DOMAIN_BLURBS` say what its tools are for, without listing their actions.  A tool that saves files or needs no Docker also goes in the lists
   by name in `docker_mcp/redaction/wire.py`.
6. **`docker_mcp/tools/__init__.py`**: import the module.
7. **Tests**: a working call for each action in `EXAMPLES` in `tests/test_tool_contract.py`, and what those calls
   find in the `Docker` stand-in they use; that then holds the tool to everything above.  Add it to the tools
   `tests/test_server.py` says are offered.  Its own behaviour in `tests/test_<name>_tool.py`, called through the `ask` fixture
   as a client would; and every action against a real daemon, locally and over SSH, in `tests/integration/`.
8. **Sizes**: raise the ceilings in `tests/test_surface_budget.py` to what the tool measures plus about two per
   cent, and add its default results there, on objects of ordinary size.
9. **`README.md`**, if what an agent can do has changed.

## Names that mean the same on every tool

Use these where they apply, and explain them nowhere else: the server's instructions do it once.

| Parameter | Meaning |
|---|---|
| `fields`, `full` | Which summary fields or paths into Docker's document to return, or all of that document (`docker_mcp/_fields.py`) |
| `match`, `regex`, `context` | Which rows or lines to keep |
| `limit`, `cursor` | Paging |
| `since`, `until` | `10m` for ten minutes ago, RFC 3339, or a unix time |
| `host` | One label; several, or `*` for all, where the tool allows it |

## What the shared code does with a result

- An empty value is dropped at any depth, except inside `raw`, which is Docker's.  Zero and `false` are answers
  and stay, and so does an empty list at the top, which says there are none.
- What a tool leaves out, it says: `stopped_not_shown`, `earlier_lines`.  A part that could not be read goes in
  `unavailable`, with the reason, rather than failing the rest.  `docker_mcp/_together.py` runs such parts
  together, and limits how many calls one host gets at a time.
- Rows from several hosts make one list where the action `joins`; otherwise each host's result is given apart.
- A result that does not fit its shape is a fault in the server.  It fails, naming the place and no value.
- `PUBLISH_SCHEMAS` in `docker_mcp/_output.py` is the one switch for sending output schemas to clients.
