# MCP server vs. agent skill

This repo ships two ways to give an AI agent control of Docker:

- **`docker-mcp-server`** - an MCP server exposing 154 typed tools, 30 prompts and a set of
  resources, over the Docker SDK plus the docker CLI.
- **`l337-docker`** - a Claude Code [agent skill](skills/l337-docker/) that drives the `docker`
  CLI directly, with no server process at all. Download it from the
  [releases page](https://github.com/L337-org/docker-mcp/releases).

## Why the skill exists

Agent skills and MCP servers overlap enough that "should this have been a skill?" is a fair
question to ask of any MCP server, including this one. Rather than assert an answer, we built the
skill properly - every command verified against a real daemon, its shell snippets executed by CI
so they cannot drift - and measured both.

**The skill turned out to be genuinely useful, and you should feel free to use it.** For a single
local daemon and everyday work it covers essentially the same ground, costs nothing to install,
and needs no Python. For some setups it is the better choice, and the numbers below show where.

It is also not a like-for-like replacement, and the gaps are not the ones people usually expect.
They are less about *what* you can do - coverage is near-total - and more about **enforcement,
output handling, and who needs shell access**. This document sets all of that out, including the
places the skill wins.

We have no commercial interest in either. Both are MIT-licensed and free.

## At a glance

| | MCP server | `l337-docker` skill |
|---|---|---|
| **Agent needs shell access** | **No** - calls typed tools; can run with no Bash tool at all | **Yes** - it is Bash all the way down |
| **Needs a local `docker` binary** | No for SDK-backed domains (talks to the socket/TCP/SSH). Compose/buildx/scout and `stack_deploy` need the CLI, or an `ssh://` host to run it on; the `context_*` tools always need a local one | **Yes**, always |
| **Other prerequisites** | Python ≥3.14 + uv, or a container runtime | None |
| **Works with** | Any MCP client: Claude Code, Claude Desktop, Cursor, Zed, Continue, ... | Claude Code and GitHub Copilot. Not Claude's own apps (claude.ai, Desktop), where skills run in a hosted sandbox that can't reach your Docker |
| **Ships executable code** | Yes - a Python package you run | **No** - markdown only |
| **Choosing the right operation** | 154 names anchored to the CLI's own structure, and every description names a sibling to prefer or avoid | A router table points at one domain file, which carries prose discriminators and worked examples |
| **Getting the arguments right** | Every argument typed, 81% with an explicit default. A wrong type, or a value outside a declared set, is **rejected before the call runs**; a misspelt argument *name* is silently ignored and the call runs with that argument's default | The model composes a shell string; wrong flags surface only when Docker rejects them, at execution |
| **Searching the documentation** | Names are a complete always-in-context index, and `tool_list` answers structured queries (by domain, category or parameter) with a definitive negative; full descriptions are still fetched one at a time, through whatever search the client implements | The whole corpus is files on disk: greppable with standard tools, and readable end to end |
| **Output** | JSON, much of it the Engine API's full objects; CLI-backed tools often wrap the CLI's text in a JSON field. Default arguments limit *counts* (log tails, list limits), not size, so a default call can still be very large; hard memory caps behind them set a `truncated` flag | Raw text/NDJSON the model must parse; bounding is a written rule |
| **Waiting** | No action tool waits for a container or service to converge (bar `container_exec` and a timed `container_run`, each with its own timeout); one wait tool does, with a timeout | Several commands the skill uses block with no timeout of their own (`docker run`, `exec`, `service update` without `-d`); the skill's rule and loops bound them, and the host's shell timeout is the backstop |
| **Read-only / no-destructive mode** | **Enforced** - tools are never registered | A written rule |
| **Per-daemon write protection** | **Enforced**: mark a host `(ro)` for read-only, or `(nd)` for non-destructive, which allows writes but refuses removals, kills and prunes | Not available |
| **Self-termination guard** | **Enforced** | A written rule |
| **Multi-daemon** | Labels resolved and **pinned at startup** | `--context <name>` on every command, by rule, and `DOCKER_CONTEXT=<name>` before a wait loop; the ambient context and `DOCKER_HOST` still apply to any command that leaves it out |
| **Runtime auditability** | `tool-catalog` resource reports exactly what is registered | None |
| **Updates** | Version-pinned via `uvx`/image tag | Manual re-download; goes stale silently |
| **Trim the surface to fit the job** | `DOCKER_MCP_SERVER_DISABLE` drops whole domains; read-only / no-destructive drop categories - **and the router and prompts shrink with them** | Not really - the router is one file, though you can delete reference files you'll never use |
| **Token cost, eager client, idle** | **~47,800** at full surface; **~19,500** trimmed to a triage-shaped config. Add up to ~2,100 for a client that also loads prompts, resources and resource templates | **~140** |
| **Token cost, lazy client, idle** | ~1,000 full; ~400 trimmed | ~140 |
| **Token cost, a typical task done once, set-up plus work** | ~4,100-16,200 (lazy); ~49,800-61,400 (eager) | ~8,100-21,300 |
| **Token cost, the same work again later in a session** | ~1,900-13,600: what the calls return | ~190-11,100 |
| **Failure mode** | Server can fail to start / resolve deps; a wrong argument type or value is rejected before anything runs, but a misspelt argument name is ignored | Cannot fail to "start"; a wrong command usually errors, but some wrong values exit 0 with a plausible result (see below) |

Two rows deserve emphasis because they cut in opposite directions and are easy to skim past.

**The agent needs a shell for the skill.** That is the biggest practical difference, and it is not
about Docker at all. A skill is instructions telling the model to run commands, so it only works if
the agent already has Bash - and an agent with Bash can do anything the user can, not just Docker.
With the MCP server the agent can be given Docker capability and *no shell whatsoever*. If you are
building a constrained agent, that distinction is the whole ballgame.

**Skills reach less far than MCP, but they are not Claude-only.** Agent skills are an
[open specification](https://agentskills.io/specification) with more than one implementation.
GitHub Copilot reads them from `.github/skills`, `.agents/skills` or, notably, the very same
`.claude/skills` directory Claude Code uses, with the same required `name` and `description`
frontmatter. This skill is spec-compliant as it stands, so a Copilot user can drop it in and it
works: nothing here is Claude-specific.

MCP still reaches further for this job. Cursor, Zed and Continue speak it and do not load skills.
Claude's own apps do load skills, but run them in Anthropic's hosted code-execution container rather
than on your machine, so the skill cannot reach your daemon through its local socket or your
contexts; a Claude Desktop user who wants to drive their own Docker needs the server. So the honest
framing is that skills are narrower *today* and the gap is closing, rather than that they are one
vendor's format.

Client support changes without this repository changing, so check a client's own documentation
before relying on this paragraph.

## Guiding the model to the right call

Unlike the token figures below, this section is reasoned from mechanism and from counting what each
side actually carries. It is **not** an empirical measurement of first-try accuracy, which would
need a proper evaluation harness. Treat it accordingly.

It splits into two jobs that do not come out the same way.

**Picking the operation is closer than you would expect.** The server has the more systematic
machinery: all 154 of its descriptions name at least one sibling tool by exact name, 2.1 on
average, saying which to prefer and when. On a lazy client that text is fetched at the exact moment
of choice, usually alongside the siblings it names, so the disambiguation arrives when it is
needed. The skill answers with a router table pointing at one domain file, plus 52 explicit
"prefer this over that" passages and 470 worked command lines.

What closes the gap is prior knowledge. `docker ps -a` is one of the most widely documented
commands in existence and a model reproduces it without reading anything, whereas
`container_list(all=True)` is a bespoke API it has never seen. The server hedges against this
deliberately, which is why its naming convention is anchored to the CLI's own structure
(`docker container ls` becomes `container_list`) rather than being invented freely. Call this one
roughly level, with the server ahead on unusual or easily-confused operations and the CLI ahead on
the common ones.

**Getting the arguments right is where the server is properly ahead**, and this is the substantial
half. Across 590 parameters, every one carries a declared type, 81% carry an explicit default and
115 are marked required. The server validates every call against that schema before running it, so
a wrong type or a missing required argument is rejected with nothing executed.

The schema does not cover argument *names*, though. No tool's schema forbids properties it does not
declare, and the server drops an unknown name without a word: `container_list(alll=True)` runs as
`container_list()` and returns running containers only, with no sign that anything was ignored.  The
CLI is stricter on this one point - `docker ps --alll` is an error. The skill
composes a shell string, and a wrong flag is caught by Docker itself at execution, which may be
after a side effect has already happened.

Writing the skill produced its own evidence: argument-level errors in hand-written CLI that survived
review and were caught only by running them - `--until now` rejected outright, `timeout` absent on
macOS, `status` fatal as a variable name in zsh, `jq -s` applied to something that was already an
array. A JSON Schema makes the type and value halves of that class of mistake unrepresentable.
Nothing in the skill can, because the CLI has no machine-readable description of its own flags.

One honest qualification: only 13 of those 590 parameters carry an `enum`. The other 98% have their
legal values documented in prose on both sides, so the server's advantage is mostly over argument
types and requiredness rather than over the set of legal values.

Where the values *are* constrained it matters more than it sounds, because a wrong CLI value is not
always rejected. `docker scout cves --only-severity CRITICAL` exits 0 and reports "No vulnerable
packages detected" for an image that `--only-severity critical` reports three critical CVEs for:
severity is matched case-sensitively, a non-matching value filters every finding out, and the
empty result is worded as a clean scan. `--exit-code` does not catch it either, since it counts
what survived the filter. `docker network create --scope bogus` likewise succeeds, recording the
unrecognised scope on the network.

On the server both are schema-validation errors before anything runs. The skill can only warn, as
its Scout reference does, and a warning is advisory where a schema is not. So the argument
advantage is less "the server catches bad flags sooner" than "some bad values are never caught at
all, and only a schema can make them unrepresentable".

**Searching splits, rather than one side simply winning.** The skill is plain files on disk, so a
model can grep the entire corpus in one command and read a whole file when it wants breadth.
Nothing on the server matches that: full descriptions are reachable only through the protocol, one
tool at a time, using whatever search the client implements.

What the server answers instead are the questions no text search over descriptions can express,
because they are properties of the live surface rather than words in it. `tool_list` filters by
domain, by category and by parameter name, so "which of these destroy data" and "which accept a
`host`" are single calls rather than an inference from prose. Being generated from what actually
registered, it also reports the surface *this* server has, not the one the documentation describes:
a disabled domain's tools are absent, and `hidden_by_configuration` says how many were withheld. And
an empty result is a definitive negative - `matched: 0` means the capability is not there, which a
fuzzy search over descriptions can never assert. A domain briefing is the everyday use: one line per
tool for an unfamiliar area, at roughly a tenth of what fetching every definition in it costs.

The skill can reach none of those. Its files describe what the CLI can do, not what is enabled here,
and grep returns matching lines rather than an authoritative "no".

**Net:** the server on argument types and values, the CLI on misspelt argument names, roughly level
on choosing the operation, and split on searching - the skill for free-text breadth over the whole
corpus, the server for structured questions about the live surface. The server's advantage is
narrower than it first appears and concentrated in argument types and values.

## Token usage

Measured, not estimated - tool definitions serialized exactly as a client receives them in
`tools/list`, skill files as loaded from disk, and for the per-task figures every call made and
everything it returned, on a real daemon. Counted with `tiktoken` (`cl100k_base`), which
is not Claude's tokenizer, so treat the absolute numbers as ±10-15% and the **ratios** as the
finding.  Every figure below, ratios included, comes from `uv run scripts/measure-comparison-figures.py`
run on the code it describes; the per-task figures need its `--work` option, which needs Docker.
They move whenever a tool description or a tool's output does, so run it again before relying on
one. The weekly drift check has no Docker, so it watches only the figures that need none; the
per-task figures are re-measured by hand when a tool's output changes.

### Eager and lazy clients, and why it decides everything below

An MCP client chooses how much of a server it puts in front of the model, and the two strategies
differ by orders of magnitude.

**Eager loading** sends every tool definition at the start of the conversation: all 154 names,
descriptions and JSON schemas, present whether or not Docker ever comes up. **Lazy loading**
advertises only the tool *names* plus the server's `instructions` string, and fetches a tool's full
definition at the moment the model reaches for it. Claude Code is a lazy client. Several others,
including Claude Desktop today, still load eagerly.

**The trend is firmly towards lazy loading**, and it is the single biggest variable in this
document. As a client adopts it, the server's idle cost falls by roughly 50x and the skill's idle
advantage goes with it, though not its lower cost per call (see [In use](#in-use---the-cost-of-actually-doing-something)). So read the column that matches your client, and treat the eager
numbers as a snapshot of a situation that is improving rather than a permanent property of MCP.

The skill loads in a coarser unit: whole markdown files. The router loads when the skill triggers,
and a reference file loads when a task needs that domain. There is no equivalent of fetching a
single tool, and no client-side strategy that changes it.

### Configuring the server down

The server's surface is not fixed, and this matters more than it first appears. Three switches trim
it, and they compose:

- **`DOCKER_MCP_SERVER_DISABLE=<domains>`** drops whole feature areas: `swarm`, `scout`, `compose`
  and so on.
- **`DOCKER_MCP_SERVER_READONLY=1`** registers only read-only tools.
- **`DOCKER_MCP_SERVER_NO_DESTRUCTIVE=1`** registers everything except the destructive ones.

All three drop tools from registration rather than refusing them at call time, so they are a
footprint lever and a safety control at once. And because the router is generated from what
actually registered, **the instructions and prompts shrink with the tools** rather than continuing
to describe things that are no longer there.

The range between the loosest and tightest usable configuration is wide:

| Config | Tools | Eager idle | Lazy idle |
|---|---|---|---|
| Full whack: everything enabled | 154 | 47,807 | 967 |
| Read-only, all domains | 69 | 19,393 | 683 |
| **Triage config** (below) | **63** | **19,545** | **417** |
| Core only: `containers` + `system` | 37 | 11,273 | 305 |
| Floor: core, read-only | 16 | 4,921 | 235 |

The eager column is **tools plus the router**: what every eager client pays. Prompts, resources and
resource templates are counted separately, because each is fetched by a separate call and only by a
client that supports it - see [Idle](#idle---loaded-but-not-used).

**On an eager client that spread is 4,921 to 47,807 tokens, roughly 10x**, which makes trimming
the single biggest lever available to you. **On a lazy client the same spread is 235 to 967: the
whole saving is around 730 tokens**, so there is little to gain from trimming for footprint alone.
On a lazy client, configure the surface for safety or clarity and treat any context saving as
incidental.

<a id="the-triage-config"></a>
The "trimmed" columns throughout this document mean one specific configuration: a realistic
"monitor, triage and resolve a failed container" setup that keeps `containers`, `images`,
`networks`, `volumes` and `system`, and drops the other twelve domains. Nothing else is changed,
so all categories (read-only, mutating and destructive) remain registered for the domains that are
kept:

```
DOCKER_MCP_SERVER_DISABLE=compose,stack,swarm,services,nodes,secrets,configs,buildx,scout,registry,plugins,context
```

That is a **2.4x** cut, with the router falling from 431 tokens to 212 as it stops advertising
absent domains, and the prompts from 30 to 16. The trade is real, though: a disabled tool is not
merely hidden, it is *gone*. If the triage turns out to need `compose_logs`, you have to change the
config and restart, whereas the skill always has every recipe available at no idle cost.

### Idle - loaded but not used

| | MCP (eager, full) | MCP (eager, triage config) | MCP (lazy, full) | Skill |
|---|---|---|---|---|
| Always in context | all 154 tool defs + router | 63 tool defs + router | router + tool names | name + description |
| | 47,376 (tools) | 19,333 (tools) | 431 (router) | 136 |
| | 431 (router) | 212 (router) | 536 (names) | |
| **Floor - every eager client** | **~47,800 tok** | **~19,500 tok** | **~1,000 tok** | **~140 tok** |
| *plus, for a client that loads them:* | | | | |
| prompts | +1,113 (30) | +596 (16) | - | - |
| resources | +420 (3) | +420 (3) | - | - |
| resource templates | +572 (5) | +572 (5) | - | - |
| **Ceiling - all of them** | **~49,900 tok** | **~21,100 tok** | **~1,000 tok** | **~140 tok** |

"Triage config" here and below means the `DOCKER_MCP_SERVER_DISABLE` line in
[Configuring the server down](#the-triage-config): `containers`, `images`, `networks`, `volumes`
and `system` kept, the other twelve domains dropped.

**Why a floor and a ceiling rather than one number.** A server advertises itself across four
calls - `tools/list`, `prompts/list`, `resources/list` and `resources/templates/list` - and a
client pays only for the ones it implements. Every eager client fetches tools, so that plus the
router is the floor; the other three are conditional. At full surface they come to ~2,100 tokens,
4% of that configuration's 47,800-token floor. They do not shrink the way the tools do when you
trim, though - resources and resource templates do not shrink at all - so in the tightest
configuration in the table above (*Floor: core, read-only*) they are ~1,460 tokens against a
4,921-token floor, or **30%**. That is why, on a trimmed server, your client's feature support
matters more than some of the config switches. Quoting a single blended total would state a figure
for a client we have not identified, so both ends are given and the figures elsewhere in this
document use the floor.

One honest limit on the ceiling: we have confirmed what the protocol advertises, not that a
client which supports resources puts those listings into the model's *context* rather than into
its own attachment picker. So treat the conditional rows as an upper bound on what the model is
charged for. Settling it needs an instrumented client, not more arithmetic.

This is still the skill's strongest result. On a client that eagerly loads every tool, the server
at full surface costs roughly **47,800 tokens of every conversation** whether or not Docker comes
up - around a third of a 128k window before you have said anything. Trimming to the triage config
cuts that to ~19,500 - a large and genuine saving, though still around 140 times what the skill
costs to sit installed.

On a lazy client the server's idle cost drops ~50x to ~1,000 (or ~400 trimmed), and the gap
narrows to something most people would not notice either way.

### In use - the cost of actually doing something

A task costs what is in context before it starts, plus everything doing it puts there: each call
the agent makes and everything that call returns. **An earlier version of this table counted only
the first half** - the definitions fetched and the skill files loaded - and so reported the server
as 2.9-9.5x cheaper on a lazy client. With the work counted, the margin is far smaller.

The work is measured on a real daemon. `--work` starts a throwaway Docker-in-Docker daemon holding a
fixed host, which the script reports as it counts it: 9 containers (6 running, 2 exited cleanly, and
1 app that crashed after 244 log lines) and a 2-service Compose project. Each task is then done both
ways against the same state: through the server's tools, and through the skill's own commands, word
for word from the files the task loads (bar `docker restart`, which none of them gives).
The script also records the Engine, `docker` CLI, Compose and `jq` versions, since the last three
shape the output on both sides. That
host is a chosen input, like the choice of tools and files for each task, and **the work figures
scale with it**: more containers make every listing longer, longer logs make every log read longer.

| Task | MCP (lazy, full) | MCP (lazy, triage cfg) | MCP (eager, full) | MCP (eager, triage cfg) | Skill |
|---|---|---|---|---|---|
| List containers (one-off) | 4,144 | **3,594** | 50,568 | 22,306 | 8,122 |
| Triage a crashed container | 16,183 | **15,633** | 61,397 | 33,135 | 21,314 |
| Bring up a Compose project | 4,411 | n/a¹ | 49,755 | n/a¹ | 8,506 |

¹ Compose is disabled in the triage config (`containers`, `images`, `networks`, `volumes`,
`system` only), which is the point: a trimmed surface is trimmed for a purpose, and a task outside
it needs a different one.

Split into its two halves, on a lazy client at full surface:

| Task | MCP set-up | MCP work | Skill set-up | Skill work |
|---|---|---|---|---|
| List containers | 1,383 | 2,761 | 7,937 | 185 |
| Triage a crashed container | 2,593 | 13,590 | 10,223 | 11,091 |
| Bring up a Compose project | 2,463 | 1,948 | 7,079 | 1,427 |

**The server is cheaper to set up, and the skill is cheaper to use.** A tool definition is small -
median 272 tokens, range 119-1,216 - so the server's set-up is the ~1,000-token baseline plus a few
definitions, where the skill loads its router (3,349), a domain reference (~1,400-4,600) and often a
workflow (~1,600-2,600), because prose cannot be fetched a paragraph at a time. But for every
task measured, the server's calls return more in total than the skill's commands do, because the skill's
recipes ask the CLI for the fields they need and most of the server's tools return the Engine API's
whole object:

- **Listing.** `container_list` returns each container's full summary - 306 tokens a
  container on this host - where the skill's recipe asks for four columns (17).
- **Inspecting and acting.** `container_inspect` returns the whole inspect document (1,575 tokens)
  where the recipe formats the four fields it reads (13). `container_restart` returns the restarted
  container's full inspect (1,758); `docker restart` prints its name.
- **Logs** are where the skill paid more. Both read the last 200 lines, but the skill's recipe asks
  for timestamps and `container_logs` leaves them off by default (7,199 against 10,799), and
  `compose_logs` drops the service name the CLI puts at the start of every line (536 against 920) -
  which also leaves no way to tell from its output which service wrote a line.

So the totals above favour the server on a lazy client only because the skill's set-up is large,
and that advantage does not hold up in use:

- **Later in a session the set-up is already paid** on both sides, and only the work counts. Listing
  the same containers a second time costs 2,761 tokens through the server and 185 through the skill.
- **A bigger host widens the gap** in the skill's favour. Taking the per-container figures above as
  a rough guide (an extrapolation, not a measurement), a single listing on a lazy client would cost
  more through the server than through the skill, set-up included, from around 23 containers.

The eager+trimmed column never beats the skill on these tasks - 22,306-33,135 against
8,122-21,314 - but it is the difference between "too expensive to leave installed" and "fine". If you
are on an eager client and want the server, disabling the domains you do not use is the single
highest-value change available.

So the honest summary is:

- **Eager-loading client** -> the skill is much cheaper: ~2.9-6.2x on a real task at full surface,
  ~1.6-2.7x even against a trimmed server, and ~140-350x at idle.
- **Lazy-loading client** -> the server is somewhat cheaper for a task done once in a conversation,
  by ~1.3-2.0x at full surface and ~1.4-2.3x when trimmed, and both are cheap at idle. Repeated work
  in the same conversation, or a host with many containers, turns that round in the skill's favour,
  because the server's tools return more per call.
- **Docker rarely comes up in your work** -> the skill, decisively; it costs ~140 tokens to have
  installed and you may never pay more.
- **Docker is most of what you do** -> not settled by tokens. On a lazy client neither side is
  reliably cheaper, so choose on the other differences in this document: shell access, enforced
  guards, multi-daemon pinning, and which clients you use. On an eager client the server costs more
  whichever way it is configured, and trimming it to the domains you use is what makes it viable.
- **Eager client and you want everything available** -> the skill, unless you need something only
  the server enforces.

Worst case for the skill is ~39,600 tokens if a single task somehow needed every reference and
workflow file at once; in practice a task touches one or two.

## Where each one genuinely wins

**Reasons to prefer the skill**

- Nothing to install or run beyond `docker` itself - no Python, no uv, no container, no server
  process, no dependency resolution.
- Ships no executable code. It is markdown; you can read every command it will ever run before
  installing it. The supply-chain surface is a text file.
- Far cheaper on eager-loading clients, and near-free when idle on any client.
- Cheaper per call. Its recipes ask the CLI for the fields they need, where most of the server's
  tools return the Engine API's whole object, so repeated work costs less.
- Transparent and hackable: disagree with a recipe, edit the markdown.
- Fewer moving parts of its own: no server process to crash, no dependency set to resolve, no
  startup to fail. It is not dependency-free, though. It needs a working local `docker` CLI for
  everything, which is precisely the dependency the server can often do without.

**Reasons to prefer the MCP server**

- The agent needs no shell. This is the one that matters most for constrained or shared agents.
- Works on a machine with no Docker installed, managing remote daemons over SSH/TLS/TCP.
- Works in any MCP client, not just Claude's.
- Safety modes that actually refuse rather than ask nicely - read-only, no-destructive, per-daemon
  `(ro)`/`(nd)`, self-termination protection.
- Output has hard caps, which set a `truncated` flag, and default arguments limit how many log
  lines and list entries come back. Those limits count items rather than size, though, so a default
  call can still return a lot: `hub_tags` with its default of 100 tags can return more than a whole
  128k context window for a repository that publishes many platforms per tag, as `library/alpine`
  did when this was measured.
- No action tool waits for a container or service to converge, and the one wait tool takes a
  timeout, so a container that never exits or a service that never converges cannot hang the
  session.
- JSON returns, so the NDJSON-versus-array and stringified-size traps the skill documents (see
  "Structural gaps" below) do not arise. Several CLI-backed tools return the CLI's text inside a
  JSON field, though, which the model still has to read as text.
- Multi-daemon targeting pinned at startup, so a stray `docker context use` cannot silently move
  what "production" means mid-session. The skill's rule is `--context` on every command, which
  works as long as no command leaves it out.
- Cheaper for a task done once on a lazy client: ~1.3-2.0x less than through the skill, though repeated work turns that round (see [In use](#in-use---the-cost-of-actually-doing-something)).
- **The surface is configurable.** Disable the domains you do not use and the tools, prompts *and*
  router shrink together - a triage-shaped config is 63 tools and ~19,500 eager tokens instead of
  154 and ~47,800. The skill has no equivalent lever beyond deleting reference files by hand.
- Auditable at runtime - one resource reports exactly which tools are registered under the current
  configuration, so you can confirm what a given config actually exposes rather than inferring it.
- **Credential redaction.** The server can replace credentials in everything it returns with
  markers, and swap a marker back when a write needs the real value.  The skill cannot: it runs the
  docker CLI directly, so nothing sits between the daemon's output and the agent.  Redaction reduces
  accidental exposure only; **it is not access control**, and an agent that can run commands in a
  container can still read a credential.  See [REDACTION.md](REDACTION.md).

**Reasons that apply to neither as much as you'd think**

- *Capability.* The two are kept in step, so coverage is near-total in both directions; see the
  mapping below. If a task is possible at all it is possible in both. The skill reaches some of it
  by recipe rather than one command: the registry queries need `curl`, and the waits are shell
  loops.
- *Speed.* Both end up talking to the same daemon. The CLI adds process-startup overhead per call;
  the server adds a JSON-RPC round trip. Neither is the bottleneck.
- *Safety from a determined agent.* Against a **careless** one the server genuinely helps: a tool
  that was never registered cannot be reached by accident, and that is most of what goes wrong in
  practice. Against a determined one, neither holds. The server narrows what is reachable; it does
  not make `docker rm` safe, and an agent that also has a shell can run `docker rm` itself.
  What actually refuses in both cases is the host: permission rules that deny `docker` commands in
  the agent's shell apply to the skill, and are what stops an agent going around the server.

## Picking one, in practice

Three situations where the answer is clear, and they are mostly about the client rather than the
Docker work:

- **Occasional Docker use from an agent with a shell whose MCP client loads eagerly.** Use the
  skill. Paying ~47,800 tokens of every conversation for a capability you reach for once a
  fortnight is a bad trade, and ~140 is not. This is the skill's strongest case by a distance, and
  it is worth being clear that **it is a case created by the client, not by the skill being
  better**. As the client moves to lazy loading, the idle cost drops to ~1,000 and this narrows
  sharply, to genuinely rare use only. It does not cover Claude Desktop: Claude's apps run skills
  in a hosted container rather than on your machine, so to drive your own daemon from there you
  need the server.
- **Regular Docker work from a lazy-loading client, Claude Code being the common case.** Tokens do
  not decide this one: the server is cheaper for a task done once, the skill for repeated work and
  for hosts with many containers. Choose on the guarantees instead. If you want enforced read-only or
  non-destructive modes, credential redaction, an agent without a shell, or JSON instead of parsing
  NDJSON, use the server; if you want the cheapest output per call and nothing to install, use the
  skill.
- **Several environments with different rules: production, staging, a developer box.** Use the
  server, and it is not close. Name each daemon, mark production `(ro)` or `(nd)`, and those
  refusals are enforced at the call boundary with the endpoints pinned at startup so nothing moves
  mid-session. Add the runtime tool-catalog to confirm what a given configuration actually exposes.
  The skill has no answer here at all: it has one ambient Docker context, no notion of a
  per-environment policy, and its safety rules are text a model is asked to follow.

---

# Detailed mapping

**Everything from here on is written from the skill's point of view.** It takes the MCP server's
surface as the reference: 154 tools, 31 prompts (30 of them registered on a single-host server, as
[Prompts](#prompts-31-defined-30-registered-on-a-single-host-server) explains, which is why the
measured figures above say 30) and the resource endpoints, in the server's own categories, and for
each one records what the skill does instead. It is a coverage record for the skill, not a
description of the server, so a row saying "no CLI equivalent" is a statement about the skill's
limits and never about the server's.

Read it to answer "is X covered?" or "how would the skill do X?". It is not needed to choose
between the two, which is what everything above is for.

Legend: **✓** direct CLI equivalent; **≈** covered by a documented recipe (loop, `curl`, template);
**-** no equivalent, see [Structural gaps](#structural-gaps).

## Tools

### containers (24) - `reference/containers.md`

| Tool | CLI |
|---|---|
| container_list ✓ | `docker ps -a --format json` |
| container_run ✓ | `docker run -d`; with `timeout_seconds`, a foreground `docker run [--rm]` |
| container_create ✓ | `docker create` |
| container_start / stop / restart ✓ | `docker start` / `stop` / `restart` |
| container_pause / unpause ✓ | `docker pause` / `unpause` |
| container_kill ✓ | `docker kill [-s SIG]` |
| container_remove ✓ | `docker rm` |
| container_rename ✓ | `docker rename` |
| container_inspect ✓ | `docker inspect` |
| container_logs ✓ | `docker logs --tail N` |
| container_stats ✓ | `docker stats --no-stream` |
| container_top ✓ | `docker top` |
| container_diff ✓ | `docker diff` |
| container_exec ✓ | `docker exec` |
| container_commit ✓ | `docker commit` |
| container_export ✓ | `docker export -o` |
| container_update ✓ | `docker update` |
| container_prune ✓ | `docker container prune` |
| container_archive_get ✓ | `docker cp <c>:<path> -` |
| container_archive_get_to_file ✓ | `docker cp <c>:<path> <dest>` |
| container_archive_put ✓ | `docker cp <src> <c>:<path>` |

### images (14) - `reference/images.md`

| Tool | CLI |
|---|---|
| image_list ✓ | `docker image ls` |
| image_pull / push ✓ | `docker pull` / `push` |
| image_build ≈ | `docker build` - which is BuildKit and accepts a Dockerfile outside the context, where `image_build` uses the classic builder and refuses one; `buildx_build` is the server's BuildKit route |
| image_tag ✓ | `docker tag` |
| image_remove ✓ | `docker image rm` |
| image_history ✓ | `docker history` |
| image_inspect ✓ | `docker image inspect` |
| image_save / load ✓ | `docker save -o` / `load -i` |
| image_import ✓ | `docker import` |
| image_prune ✓ | `docker image prune` (`build_cache=True` adds `docker builder prune`) |
| image_search ✓ | `docker search` (Hub only) |
| image_registry_data ✓ | `docker buildx imagetools inspect` |

### networks (7) / volumes (5) - `reference/networks-volumes.md`

All ✓: `docker network create/ls/inspect/connect/disconnect/rm/prune`,
`docker volume create/ls/inspect/rm/prune`.

### compose (20) - `reference/compose.md`

All ✓ - each maps to the identically-named `docker compose <sub>`: `up`, `down`, `ps`, `ls`,
`logs`, `build`, `pull`, `config`, `cp`, `exec`, `run`, `start`, `stop`, `restart`, `kill`,
`pause`, `unpause`, `port`, `top`, `images`. (`compose_list` -> `docker compose ls`.) Waiting on a project is
`system_wait(kind="compose")`, under system. Two differ in behaviour, not coverage: `compose_up`
returns once the containers are started and leaves the waiting to `system_wait`, where the skill
uses `up --wait --wait-timeout`; and `docker compose run` blocks until the command exits.

### swarm (8) / services (9) / nodes (4) / secrets (4) / configs (4) / stack (5) - `reference/swarm.md`

| Tool | CLI |
|---|---|
| swarm_init / join / leave ✓ | `docker swarm init` / `join` / `leave` |
| swarm_update ≈ | `docker swarm update`, except the swarm's name, labels and default task log driver, which no `docker swarm` flag sets |
| swarm_join_tokens ✓ | `docker swarm join-token <worker\|manager>` |
| swarm_unlock / unlock_key ✓ | `docker swarm unlock` / `unlock-key` |
| swarm_inspect ✓ | `docker info --format '{{json .Swarm.Cluster}}'` (on a manager; the rest of `.Swarm` is this node's view) |
| service_create / update / remove / logs / ps / inspect / list ✓ | `docker service <sub>` |
| service_ps with no service ≈ | `docker service ps $(docker service ls -q)`, `reference/swarm.md` - no CLI command lists the cluster's tasks in one shot; one task by `id`/`name` filter is `docker inspect --type task` |
| service_logs with `task` ✓ | `docker service logs <task-id>` - the CLI takes SERVICE\|TASK; docker-py has no task-logs method |
| service_scale ✓ | `docker service scale` |
| service_rollback ✓ | `docker service rollback` |
| node_list / inspect / update / remove ✓ | `docker node <sub>` |
| secret_* / config_* ✓ | `docker secret <sub>` / `docker config <sub>` |
| stack_deploy / list / ps / remove / services ✓ | `docker stack <sub>` |

### buildx (13) - `reference/buildx.md`

All ✓: `docker buildx build/bake/create/rm/use/ls/inspect/du/prune`,
`imagetools create/inspect`, `history ls/inspect`.

### scout (5) - `reference/scout.md`

All ✓: `docker scout cves/quickview/compare/recommendations/sbom`.

### context (5) - `reference/system.md`

All ✓: `docker context create/ls/inspect/rm/use`.

### plugins (8) - `reference/system.md`

All ✓: `docker plugin install/ls/inspect/enable/disable/set/upgrade/rm`.
`plugin_configure` -> `docker plugin set`.
`plugin_install` / `plugin_upgrade` with `dry_run` ≈ no `docker plugin` subcommand prints the
privileges, and `docker plugin inspect` needs the plugin installed first; the skill reads the
plugin's registry config blob over `curl` instead (`reference/system.md`), reproducing the install
prompt's privilege list without installing anything. The recipe mirrors the daemon's own
`computePrivileges`, so it reports whichever of the seven privilege kinds a given plugin declares
rather than a fixed subset.

### registry (6) - `reference/registry.md`

| Tool | Equivalent |
|---|---|
| registry_manifest ✓ | `docker buildx imagetools inspect --raw` |
| registry_image_config ≈ | registry API: manifest → config blob (two hops, documented) |
| registry_tags ≈ | `curl` `/v2/<repo>/tags/list` - **no CLI equivalent** |
| hub_tags ≈ | `curl` Hub API `?ordering=last_updated` |
| hub_repo_info ≈ | `curl` Hub API repository endpoint |
| hub_rate_limit ≈ | `curl -I` `ratelimitpreview/test` - **no CLI equivalent** |

### system (11) - `reference/system.md`

| Tool | CLI |
|---|---|
| system_version ✓ | `docker version` |
| system_info ✓ | `docker system info` |
| system_ping ✓ | `docker version --format '{{.Server.Version}}'` (fails if unreachable) |
| system_df ✓ | `docker system df [-v]` |
| system_events ✓ | `docker events --since ... --until 0s` |
| system_wait, container `not-running` ✓ | `docker wait` - no timeout of its own, so bounded by polling as `wait_healthy` does |
| system_wait, container `next-exit` / `removed` ≈ | a bounded `docker events --filter container=<c> --filter event=die` (or `destroy`) window |
| system_wait, compose `exited` ✓ | `docker compose wait` |
| system_wait, container `healthy` / `log-match`, service, node, stack, compose `running`/`healthy` ≈ | `wait_healthy` / `wait_log` / `wait_service` / `wait_node` / `wait_stack_removed` loops, `reference/observability.md`; stack `converged` is `wait_service` per service; `docker compose up --wait --wait-timeout` for compose `healthy` |
| system_wait, registry_tag ≈ | `wait_tag` poll loop |
| system_login / logout ≈ | `docker login --password-stdin` / `docker logout` - which write to `~/.docker/config.json`, so they last beyond the session and affect every process on the machine, where the server's login lasts only for its own connection |
| host_list ≈ | `docker context ls` (see [Structural gaps](#structural-gaps)) |
| system_close / system_reconnect - | not applicable: the CLI is stateless per invocation |

### uncategorised (2)

| Tool | Equivalent |
|---|---|
| docs_lookup ≈ | `docker <cmd> --help` + the URL table in `reference/docs.md` |
| tool_list ✗ | no equivalent - see below |

`tool_list` has no CLI counterpart because it does not describe Docker, it describes *this server*:
which tools registered under the current configuration, and their domain, category and one-line
summary. The nearest skill equivalent is grepping `reference/` for a command, which answers a
different question - what the CLI can do, rather than what is enabled here - and cannot report a
category or an authoritative "nothing matches".

## Prompts (31 defined; 30 registered on a single-host server)

`survey_hosts` registers only when two or more daemons are configured, which is why the measured
figures above say 30.


| Prompt | Covered by |
|---|---|
| deploy_container, migrate_container | `workflows/deploy.md` |
| plan_compose_stack, deploy_compose_project | `workflows/deploy.md` |
| deploy_swarm_stack | `workflows/deploy.md` |
| troubleshoot_container, triage_incident, monitor_container_fleet | `workflows/troubleshoot.md` |
| troubleshoot_compose_project, debug_container_networking | `workflows/troubleshoot.md` |
| audit_swarm_health | `workflows/troubleshoot.md` |
| audit_container_security, review_dockerfile | `workflows/security.md` |
| audit_image_cves, compare_image_versions, recommend_base_image | `workflows/security.md` |
| clean_environment, prune_managed, investigate_disk_usage | `workflows/maintenance.md` |
| inspect_stack, backup_volume, restore_volume | `workflows/maintenance.md` |
| audit_docker_contexts, survey_hosts | `workflows/maintenance.md` |
| plan_multiarch_build, inspect_multiarch_manifest | `workflows/build-publish.md` |
| create_multiarch_manifest, migrate_from_docker_manifest | `workflows/build-publish.md` |
| find_latest_image_tag | `workflows/build-publish.md` |
| lookup_docker_docs | `reference/docs.md` |
| verify_docker_method | not covered - it checks Docker SDK for Python method signatures, which the skill does not use |

Prompts are *invoked* in MCP and *read* in the skill - the trade is losing the explicit
slash-command entry point in exchange for the router selecting a workflow automatically.

## Resources

| Resource | Equivalent |
|---|---|
| `docker-logs://{id}` | `docker logs --tail N` |
| `docker-stats://{id}` | `docker stats --no-stream --format json` |
| `service-logs://{id}` | `docker service logs --tail N` |
| `service-tasks://{id}` | `docker service ps --no-trunc` + `inspect .UpdateStatus` |
| `docker-docs://contents` | `reference/docs.md` URL tables, read as their own index |
| `docker-docs://{section}` | `reference/docs.md` URL table |
| `docker-mcp://hosts` | `docker context ls` |
| `docker-mcp://tool-catalog` | n/a - describes the MCP server itself |

All snapshot commands are collected in the table at the top of `reference/observability.md`.

## Structural gaps

Everything above is a command difference. These are differences in *kind*, and they are the
honest answer to "is this equivalent?" - it is not.

**1. Guards are conventions in the skill, not enforcement.** The server refuses at the call
boundary: `DOCKER_MCP_SERVER_READONLY` and `_NO_DESTRUCTIVE` drop tools from the surface entirely,
per-host `(ro)`/`(nd)` markers reject writes, and a self-termination guard blocks acting on the
server's own container. A skill has no call boundary - its rules are instructions a model can
misread, skip under pressure, or lose to a prompt injection in a container log it just read.
**Where a hard guarantee is needed, that is the reason to use the MCP server.** The skill
deliberately declares no tool-permission frontmatter (`tools` / `disallowedTools`, nor the
`allowed-tools` spelling slash commands use), so the host's own permission prompts stay in force on
every destructive command rather than being pre-approved wholesale.

**2. Output has no hard cap in the skill.** The server caps what it buffers, sets a `truncated`
flag when it cuts something off, and can stream large payloads to files. Its default arguments
limit counts rather than size, so a default call can still be large (see "Output" in the at-a-glance
table). In the skill, `docker logs` on a chatty container will fill the context window. Mitigated by
the `--tail` / `--no-stream` / `--until` discipline in SKILL.md - again a convention, not a limit.

**3. Waits are bounded by convention in the skill.** On the server no action tool waits for a
container or service to converge (bar `container_exec` and a timed `container_run`, each with its
own timeout), and the one wait tool takes a timeout. That is not a bound on every call: a long
`image_pull` runs for as long as data keeps arriving. Several CLI commands block with none: `docker
run` without `-d`, `docker exec`, and `docker service create`/`update`/`scale`/`rollback` without
`-d`. The skill's rule and its wait loops bound them, and the host's own limit on a shell command is
the backstop, which ends the session's wait rather than reporting a timeout.

**4. Multi-daemon targeting is weaker in the skill.** The server resolves and **pins** each host
label at startup, so a mid-session `docker context use` cannot silently move a target, and SDK and
CLI provably agree. Contexts are ambient and mutable, and `DOCKER_HOST` silently overrides them.
The mitigation is per-invocation `docker --context <name>` and naming the host in every report line.

**5. No SSH fallback for missing local plugins.** The server routes CLI-backed calls to an `ssh://`
host when a plugin is missing locally. In the skill a missing `compose`/`buildx`/`scout` plugin is a
hard stop - run the command on the remote host yourself, or install the plugin.

**6. Structured returns.** Most MCP tools return JSON, though several CLI-backed ones wrap the
CLI's text output in a JSON field. In the skill everything is text that must be parsed, with the
NDJSON-vs-array and stringified-sizes traps documented in SKILL.md.

**7. Provenance labels differ.** The skill stamps `l337-docker-skill.managed=true`; the server
stamps `docker-mcp-server.managed=true`. Separate footprints - check both before calling a daemon
clean, and never report one as the other. The two can safely coexist on one daemon.
