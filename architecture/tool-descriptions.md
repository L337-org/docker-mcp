<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Tool docstrings: format and quality standard

Deep detail behind the summaries in [../AGENTS.md](../AGENTS.md).
Read this before changing any tool's description.

A tool follows [adding-a-tool.md](adding-a-tool.md) for its format: no `Args:` or `Returns:`, since its parameters are
described in their annotations and its results by a published schema.  The format below is that of a back-end operation
no tool calls yet, whose docstring is the starting point for the tool built on it.  What makes a description good is
the same for both.

## Tool function format

Such a function follows this exact docstring format:

```python
def mcp_example(name: str):
    """Say hello to someone by name.

    Use it for a single greeting; use `mcp_example_bulk` to greet many names in one call.
    Read-only, no side effects.

    Args:
        name: The name to say hello to (any non-empty string)

    Returns:
        str: The greeting
    """
    return f"Hello, {name}!"
```

(`mcp_example` and `mcp_example_bulk` are illustrative only and exist nowhere in the repo - in a
real docstring the discriminator must name an actually-registered sibling tool.)

- One-line summary sentence on the opening line, then a blank line
- Google style throughout: an `Args:` section listing each parameter as `name: description`, and a
  `Returns:` section. This is CS.6.12's format for Python, and the surface uses it for the same
  reason the rest of the code does - one convention is cheaper to read and to check than two.
- Do **not** repeat the parameter's type. The type annotation already lands in the tool's
  `inputSchema`, which the client sees alongside the description, so `name (str): ...` duplicates
  it as prose tokens. The `Returns:` entry keeps its type, since the return shape is not in the
  input schema.
- Keep descriptions terse: state every functional fact (defaults, accepted formats/values, return
  keys, important caveats) but cut redundancy and verbose phrasing. The docstring is the entire
  tool `description` the client pays tokens for on every session.

## What a description has to say

A description has two jobs of equal weight: it gets an agent to the right call, and it holds the server's rating on
Glama, which sets it apart from other Docker servers.  Every session pays for it, so a fact is in it because an agent
without it would choose or call the tool wrongly, or do harm nobody expected, or because the rating counts it.  Leave out
what the name, the schema or the result already says: neither has a use for it.  Where in doubt, run the tasks in `scripts/measure-agents.py` and read what the agents did.  Where they keep using a tool in a way it was
not made for, change the tool: a `prune` that gave a plan first was reworded, and they still listed everything before it.

This applies to **every description added or modified in a PR** (a ratchet: untouched ones are cleaned
opportunistically, not churned):

1. **What it is for comes first**, as a specific verb and resource.  Of a tool's actions, one that reads says what comes
   back, and one that changes something says what it does.  An action whose name says it all, such as `start`, has no
   docstring.
2. **Which to use instead, and when**: a tool names the one nearest to it by its exact name ("To only read about them,
   use `container`").  An action does so where one could be taken for another ("`stop` lets it finish what it is doing").
3. **What it needs, where a call would otherwise go wrong**, such as a swarm manager or a plugin.
4. **What it does that its name does not say.  What data is lost is always said**, even if no agent has gone wrong for
   want of it.  `readOnlyHint` and `destructiveHint` are no substitute.
5. **How it fails, where that is not what an agent would expect.**  A CLI-backed tool always says, because there are two
   ways: it raises `RemoteFailureError` on a non-zero exit, or it fails with an error carrying `returncode`, `stdout` and
   `stderr`.  Do not promise "never raises": a missing binary or plugin, or a timeout, still does.
6. **A parameter's description adds what the schema cannot carry**: a format, a unit, the shape inside a permissive type,
   how two parameters interact.  The client has its name, type, default and enum already, so
   `stdout: Include stdout` says nothing.  One with nothing to add has no description, but more than 80% of a tool's
   have one: at that share the rating takes the schema to have done the work.  A prompt's argument is different:
   it has no type or default on the wire, so a default written in its prose is the only copy there is.
   In a back-end operation's `Args:`, the canonical prefixes in `tests/test_naming.py` apply, and
   `tests/test_naming.py::test_no_args_entry_only_echoes_its_parameter_name` flags an entry that only echoes its name; a
   deliberate exception goes in `_ECHO_EXCEPTIONS` there, with the reason.
7. **A tool's result is described by its published schema**, a key only where its name does not say enough.  A back-end
   operation no tool calls yet has a `Returns:` that names the shape and not just the type: the load-bearing keys of a
   computed result, or which document a full one is ("full inspect payload, as `docker inspect`").
8. **Every claim is verified** against the live docker-py docs, the Engine API spec or a real daemon, as the Docker SDK
   Policy says.  So is what a result says in words: "any other setting is the default" was false until it was tried on
   containers with unusual settings.

The rating is worked out by a [published method](https://tdqs.dev/spec), on Glama's six-dimension Tool Definition Quality
rubric (<https://glama.ai/mcp/servers/L337-org/docker-mcp/score>): Purpose Clarity 25%, Usage Guidelines 20%, Behavioral
Transparency 20%, Parameter Semantics 15%, Conciseness & Structure 10%, Contextual Completeness 10%.  Those are Glama's
own names, quoted verbatim.  Repeating what the schema or the annotations say earns nothing.  The worst tool makes up
40% of what the tools score together, so one weak description costs the whole server.  Score a new or changed description
before merging it: `uv run scripts/measure-definitions.py --against <branch>` does it by the same method, and says what
lost each mark.

**Division of labour across the three discovery layers.** For a lazy-loading client (e.g. Claude
Code), tool schemas load on demand; what is always in context is only (1) the **tool names** and
(2) the **`instructions` router**. Docstrings are layer (3): a deferred tool cannot be invoked
without fetching its definition, so the docstring is guaranteed to be read at the moment of
choice - typically side by side with the sibling definitions the same search returned, which is
where the item-2 discriminators do their work. Consequences: pre-fetch discoverability belongs to
the naming convention and the router, not the docstring (don't pad docstrings with search
keywords); a *cross-domain* selection caveat that must be visible before any schema is fetched
(e.g. "prefer `dest_path` for large output") goes in the router's caveat list (`_DOMAIN_BLURBS` /
`build_instructions()` - see "Server singleton" in [server.md](server.md)), while *sibling-level* discriminators stay
in docstrings and are never duplicated into the router; and sibling references must use the exact
tool name (`container_kill`, never "the kill tool") - lazy clients keyword-search descriptions, so
exact names double as retrieval anchors that surface the right alternative even when the agent
searched for the wrong one.

Self-check before opening the PR: read the description as an agent holding every other tool's name and
nothing else - could you pick this tool over its neighbours and call it correctly on the first try?
**Write it this way the first time a tool is added or its behaviour changes** - don't wait for a
future Glama pass to catch it.

## What is gated, and what is not

Four of the rules above fail CI rather than waiting for a reviewer, all in
`tests/test_docstrings.py`:

- `test_every_sibling_reference_names_a_registered_tool` - a backticked tool-shaped token in a
  tool docstring must name a registered tool. Tokens matching one of the function's own
  parameters are skipped, so a parameter like `compose_files` does not trip it.
- `test_every_verbatim_attrs_return_names_its_document` - a tool whose `return` hands back a
  docker-py model's `.attrs` unchanged must name the document in its `Returns:` entry ("full
  inspect payload", "full document"). A tool that computes its own dict from `.attrs` returns a
  shape of its own making and is out of scope, so the guard reads the returned expression rather
  than the body.

- `test_no_advertised_docstring_carries_a_raises_section` - an advertised docstring documents no
  exceptions. The type is unobservable anyway: the client gets the message and never the
  class. Where a `DOC50x` code
  fires, mark the definition. Error behaviour a caller can act on belongs in the usage paragraph,
  in terms of what happens rather than which class was constructed.

- `test_every_cli_backed_tool_states_its_error_convention` - a tool in a `_CLI_DOMAINS` domain
  names one of the two behaviours in [cli-shell-out.md](cli-shell-out.md): it returns the raw
  `CliResult` and does not raise on a non-zero exit, or it raises through `raise_on_cli_failure`.
  Fourteen tools stated neither, `compose_up` among them - an omission has nothing to catch a
  reviewer's eye, which is why this one is mechanical.

Everything else here - the usage-guidance paragraph, the discriminators, `Args:` entries that add
semantics - is still prose a reviewer has to check. The byte
budget in `tests/test_surface_budget.py` prices any addition: it is the gate that forces "is this
worth what every session pays for it?" to be answered in the pull request.
