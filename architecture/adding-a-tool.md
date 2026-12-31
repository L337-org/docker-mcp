<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Adding a tool

One tool covers one kind of Docker object, and an `action` says what to do with it.  A tool reads or it
changes things, never both, because a client decides what to allow by tool, not by action.
`docker_mcp/tools/containers.py` is the example to copy.

## How a call travels

`Route` in `docker_mcp/_call.py` is the one way through the server, and reads in this order:

1. **The arguments are checked** (`docker_mcp/_actions.py`) before anything runs.  An unknown argument, a wrong
   value, a missing one, or one that belongs to another action is refused, saying what is accepted.  The value
   given is never repeated: it may be a credential in the wrong place.
2. **Each host asked for is read**, several at once: the guard (`docker_mcp/_operations.py`) refuses what the host
   does not accept, the arguments are made ready (`wire.prepare`), and the action's function runs.  The back end
   redacts what Docker sends as it arrives, and the answer is redacted once more.  A failure is worded here.
3. **The rows are joined, searched and paged** (`docker_mcp/_rows.py`).  This comes after redaction, so a search
   cannot find out a hidden value.
4. **The result is finished** (`docker_mcp/_output.py`): empty values dropped, checked against its published shape
   and written as compact JSON.

So a tool never writes JSON, names its host, pages, searches or words a failure from Docker.  To change how any
of that works, change the shared module, once.

## Steps

1. **Back end** (`docker_mcp/backend/<domain>.py`): thin.  A function for each call to Docker, returning what Docker
   said and raising the project's exceptions.  Use the one there is, if there is one.  It decides nothing about what a
   client sees, so any tool can use it.  A log is the exception, split into lines there by `backend/_log_lines.py`.
   Its docstring is for whoever writes the tool.  Changing what an existing one returns means moving its tests, and
   any entry for it in `tests/test_naming.py`.

   **Redact what Docker sends as it arrives**: pass it through `redact_arrival`, or lines of text through
   `redact_arriving_lines`, before cutting, joining, quoting or splitting it, or turning it into an error's text.
   A credential in pieces no longer looks like one, so the later pass cannot be relied on to find it.

   **A docker command that exits non-zero is an error**: raise it with `raise_on_cli_failure`, whose text carries the
   exit code and all the output.  A result has no `returncode`.
2. **The object** (`docker_mcp/objects/<object>s.py`): what a client is shown of one, made from what the back end
   returns: its shape, and the function that makes its summary.  Give it the fields that are useful and leave out
   defaults.  It is here and not in the tool because several tools show the same object, and each must show it alike:
   the one that reads it, the one that changes it, and any whose own object has some, as a Compose project has
   containers.  One object's module may use another's.
   `docker_mcp/objects/containers.py` is the example.

   **A `diagnose` says what is wrong, and not only what it read.**  Docker's events have to be put together first: a
   restart is up to six of them, and shown singly the first reads as somebody killing the container.
   `docker_mcp/objects/container_diagnosis.py` does both, and says that a cause is not known where nothing shows it.
   A `status` is the same findings in a line, on whatever shows or changes the object, so that a client need not ask
   again.  Keep each to a few words, and leave out what another field says already.
   What this server itself did comes from `docker_mcp/backend/_record.py`, so whatever changes a container is recorded
   there.
3. **What it does to state**: an entry in `OPERATIONS` (`docker_mcp/_operations.py`) for each action, named
   `<object>_<action>`: `remove` of `container_write` is `container_remove`.  The guard, the switches and the tables
   in `docker_mcp/redaction/` all go by that name, so an action named like the back-end operation it calls has its
   rules already, as long as its parameters keep their names too: which files are searched and which arguments may
   hold a marker go by those.  One that saves files, returns bytes or needs no Docker is also listed in
   `docker_mcp/redaction/wire.py`.
4. **Shapes** (`docker_mcp/tools/<object>s.py`, which has both the tool that reads the object and the one that
   changes it, so they share these and their parameters): a `TypedDict` for each action's result, extending `Result`, or
   `Rows` where it is a list of things.  These are the published schema, so describe a key only where its name
   does not say enough.  Mark the class `# noqa: DOC601,DOC603`.  A key whose value can be empty is
   `NotRequired`, since empty values are dropped.  Rows that are joined from several hosts are dicts whose shape has
   `host: NotRequired[str]`.
5. **A function for each action**, decorated `@action()`, or `@action(rows="<key>")` where the result is a list of
   things under that key.  The function is all there is to declare:
   - its parameters are what the action accepts, and those without a default are needed.  Describe one in its
     annotation, with `Field`, and only where the name, type and default do not say it.  A parameter several actions
     take must be the same in each, so give it a name of its own above them.  Where only some of them need it, the
     others take `<its name> | None = None`;
   - `host: str | None` says it reaches Docker.  It is called once for each host;
   - `job: Job` says that it can take long.  It then waits for as long as its work does, and its call gives a task or a
     reference if that is not quick.  It says what it is doing with `job.about`, and looks at `job.stopping`: when that
     is set it stops the work and raises `OperationCancelledError`, saying what state that left, or says with
     `job.cannot_stop` why it could not;
   - its return annotation is the shape;
   - its docstring is the line a client reads about it: what comes back, for one that reads, and what it does, for one
     that changes something.  One whose name says it all, such as `start`, has none.  The names of its parameters are
     added after it, so do not list them.  It has no `Args:` or `Returns:`: mark it
     `# noqa: DOC101,DOC103,DOC201`.

   With `rows`, a client can also give `match`, `regex`, `limit` and `cursor`, and with `in_time_order=True`,
   `context`.  Take `match` only where the action itself does something different for a search.
   Rank rows with `largest_first=`, not in the function, which sees one host.  Where a search that finds nothing
   leaves the client no nearer, `none_matched=` gives something else from the same rows, as `logs` does its errors.
   An action that covers every object when `target` is left out returns a union of two shapes, with the rows in the
   second; for one named object there are none, so these parameters are refused.
6. **`register(Tool(...))`**: the name, a title for a person asked to allow it, what the tool is for, its actions, which
   parameter names the object (`target`) and how to find the right name (`not_found`).  Everything else follows from the
   actions: a tool that changes nothing can be asked about several hosts at once, and an action whose rows are not about
   one object gives one list for all of them.
7. **`docker_mcp/server.py`**: make the domain's line in `_DOMAIN_BLURBS` say what its tools are for, without
   listing their actions.
8. **`docker_mcp/tools/__init__.py`**: import the module.
9. **Tests**: in `tests/test_tool_contract.py`, a working call for each action in `EXAMPLES`, and in `SENT` what
   Docker sends the tool, so that a secret is planted in all of it; that then holds the tool to everything above.
   Add it to the tools `tests/test_server.py` says are offered.  Its own behaviour in `tests/test_<name>_tool.py`,
   called through the `ask` fixture as a client would; and every action against a real daemon, locally and over SSH,
   in `tests/integration/`, with a test like `test_reading_changes_nothing` for a tool that only reads.  Each action
   that changes an object gives the state it left it in, read back from Docker, and one that fails after making
   something names what it made.
10. **Sizes**: raise the ceilings in `tests/test_surface_budget.py` to what the tool measures plus about two per
   cent, and add its default results there, on objects of ordinary size.
11. **Tasks for an agent**: in `scripts/measure-agents.py`, a few everyday questions the tool should answer, on
   objects planted for them.  One that changes something has a `done`, which checks the daemon afterwards, and each
   run of it gets a daemon of its own.  Run them with `--tool <name>` and read the transcripts it saves: a call that was
   refused, repeated or not needed, or an answer unsure of something the result could have said, is a reason to change
   the tool.  A run uses model time, so an assistant asks before making one.
12. **Its rating**: `uv run scripts/measure-definitions.py --against <branch>` scores its definition as Glama will, and
   the tools as a set.  Read why each mark was lost.  This uses model time too, so an assistant asks first.  `--lint`
   uses none: it checks only what needs no model, such as too few parameters described, and CI fails on that.
13. **`README.md`**, if what an agent can do has changed.

## Names that mean the same on every tool

Use these where they apply, and explain them nowhere else: the server's instructions do it once.

| Parameter | Meaning |
|---|---|
| `fields`, `full` | Which summary fields or paths into Docker's document to return, or all of that document (`docker_mcp/_fields.py`) |
| `match`, `regex`, `context` | Which rows or lines to keep |
| `limit`, `cursor` | Paging |
| `since`, `until` | `10m` for ten minutes ago, RFC 3339, or a unix time |
| `host` | One label; several, or `*` for all, where the tool allows it |

A time in a result is UTC to the second, such as `2026-01-02T03:04:05Z`, in a field called `at` or ending in `_at`, and
how long ago it was is in words.  `docker_mcp/_words.py` writes both.  Keep a time exact until then: one rounded early
compares wrongly with one that was not.  Only what `raw` and `full` give is as Docker wrote it.

## What every tool shares

Look here before writing a helper in a tool.  What two tools need goes in one of these, or in the object's module;
`tests/test_tool_contract.py` fails if a tool imports from another or describes a shared parameter again.

| Module | What it has |
|---|---|
| `docker_mcp/_list.py` | For a `list`: the `label`, `project` and `filters` parameters, `engine_filters`, `count_by`, and `with_fields` for more of each row |
| `docker_mcp/_fields.py` | The `fields` parameter, the names it accepts, in any case, and `select` |
| `docker_mcp/_logs.py` | For log lines: the `Logs` shape, `shown`, which marks those from stderr, `errors_marked` and `shortened` |
| `docker_mcp/backend/_log_lines.py` | For the back end: a log split into lines, redacted, its streams put in order by time, with whether there are earlier ones; and a command's output, which has no times, in the order it arrived |
| `docker_mcp/_words.py` | Sizes, times, ages, short IDs, and what an object's labels say it belongs to |
| `docker_mcp/_plans.py` | For a `prune`: removing what it found one by one, and the plan a dry run gives for a later call to carry out |
| `docker_mcp/_together.py` | Several calls to one host at the same time |
| `docker_mcp/_jobs.py` | An operation that can outlast its call, for its action to follow and stop |
| `docker_mcp/backend/waits.py` | Waiting for an object to be as it is wanted |

## What the shared code does with a result

- An empty value is dropped at any depth, except inside `raw`, which is Docker's.  Zero and `false` are answers
  and stay, and so does an empty list at the top, which says there are none.
- A word that is one of a choice is taken in any case, as are the names of fields and filters.  Never add one that is
  refused, or finds nothing, for its case alone.  The name of one object is left as given, since Docker can have both
  `web` and `Web`, and so is what chooses the objects to remove.
- What a tool leaves out, it says: `not_shown`, `earlier_lines`.  A part that could not be read goes in
  `unavailable`, with the reason, rather than failing the rest.  `docker_mcp/_together.py` runs such parts
  together, and limits how many calls one host gets at a time.
- Rows from several hosts make one list, unless they are about one named object or in time order; then each host's
  result is given apart.
- A result that does not fit its shape is a fault in the server.  It fails, naming the place and no value.
- `PUBLISH_SCHEMAS` in `docker_mcp/_output.py` is the one switch for sending output schemas to clients.
