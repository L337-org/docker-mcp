<!-- Architecture note: implementation detail for contributors and assistants.
     Not user documentation - see README.md for that. -->

# Docker SDK Policy

Deep detail behind the summaries in [../AGENTS.md](../AGENTS.md).
Read this before changing any code that calls the `docker` package.

**Before writing or modifying any code that calls the Docker SDK (`docker` package), you MUST run `/docker-sdk` (or `/docker-sdk <topic>`) to:**
1. Verify exact method signatures from the live Docker SDK for Python documentation
2. Confirm parameter names and return types before writing code
3. Never use a `docker` module method that has not been confirmed in the docs

Do not assume any method exists because it sounds plausible. If you cannot confirm it from the documentation, say so and do not use it.

When the high-level SDK has no method for an operation (e.g. service rollback, or swarm task inspection, which has no model collection at all), drop to the low-level **`APIClient` via `_get_client(host).api`** - its methods (`update_service`, `inspect_service`, `inspect_task`, ...) are documented at https://docker-py.readthedocs.io/en/stable/api.html and must be verified the same way. Prefer the high-level object API when it exists; reach for `client.api` only for the gaps.

**Pass `host` through - always.** `_get_client(host: str | None = None)` makes it optional, so `_get_client()` compiles, reads as idiomatic and silently talks to the default daemon, discarding the caller's host selection. That is the one failure this server's whole multi-host design exists to prevent (see [hosts.md](hosts.md)). Every low-level call site in `docker_mcp/tools/` passes it, and a new one must not be the first that does not. The single deliberate exception is `startup_preflight`, which pings the default host before any caller exists (see [hosts.md](hosts.md)); nothing in a tool body should use the bare form.

**Verify against the source, not just the rendered docs, and treat "the method exists" as separate from "the method works."** The rendered docs show a method's docstring, not the URL it builds, so a method can be documented, importable, and still non-functional. docker-py's `Plugin.push()` is the standing example: `Plugin.push()` / `APIClient.push_plugin()` both POST to `/plugins/{name}/pull`, a route the Engine does not define (push is `POST /plugins/{name}/push`), so they 404 against every daemon. Where a *documented* method is provably broken, the fallback ladder is: (1) another public SDK path, (2) the correct endpoint through docker-py's private request helpers (`_url`/`_post`/`_raise_for_status`/`_stream_helper`), resolved via `getattr` and guarded so a missing helper raises an actionable message rather than an `AttributeError` - the same treatment as `system_logout`'s `api._auth_configs` reach-in and `stage_build_context`'s use of docker-py's `tar`/`exclude_paths`, (3) a CLI shell-out, if the domain is already CLI-backed. Each such reach-in must name the bug and the escape hatch in the tool's docstring, so it can be removed when upstream fixes it.

**Rungs (2) and (3) are not an agent's call to make.** Rung (1) is ordinary work; anything below it leaves the supported surface, so an agent - a routine, or anyone implementing from an audit issue - must **stop, write up what it found and why the public path fails, and escalate for a human decision** rather than implementing it. **Document and escalate is the correct behaviour, not a failure to finish the job** - a parked candidate with a clear rationale is a better outcome than an autonomous workaround. Sign-off is needed once, when the reach-in is introduced: the ones listed here are already blessed, so touching or refactoring them later needs no fresh approval.

**Confirm the real route from the Engine API spec (`moby/moby`'s `api/swagger.yaml`) before writing a hand-built path, and note which kind of bet it is** - the two are not equivalent risks:

- **A published endpoint reached through private client plumbing** (what `service_logs(task=...)` does): `GET /tasks/{id}/logs` is in the Engine API spec and is what `docker service logs` itself calls for a task, so the *contract* is stable and unlikely to move; only docker-py's `_url`/`_get`/`_raise_for_status`/`_get_result_tty` internals are unofficial, which is what the `getattr` guard covers. This is the acceptable shape.
- **An endpoint that is not in the spec at all** is a different proposition - no compatibility promise, no deprecation cycle, nothing to pin the behaviour. Do not use one, even guarded, without explicit human sign-off recorded in the PR; never on an agent's own initiative.

## SDK audit exclusions (deliberate non-candidates)

An SDK audit covers coverage gaps in docker-py, low-level `client.api.*` calls a high-level method
could replace, and CLI shell-outs a first-party Python API (docker-py, or any Python package Docker
publishes covering this server's functionality) could now replace. A CLI-to-API candidate is
reported for a human decision and never implemented by the audit, because leaving the CLI also
leaves the SSH remote-exec fallback and file staging described in
[cli-shell-out.md](cli-shell-out.md), which changes what a caller gets. A migration declined on the
merits belongs in this list like any other. The decisions below were made once, on the merits, and
are **not** to be re-proposed - a periodic audit has no memory of last time, so without this list it
re-files the same rejected candidates forever. Removing an entry is a real decision; say why.
**Anything deliberately not wrapped, or wrapped in an unobvious way, belongs here.**

- **`Container.attach` / `attach_socket` / `resize`** - real methods, deliberately unwrapped: they
  open an interactive bidirectional stream/TTY, which does not fit a request/response tool call.
  `container_exec` covers scripted one-shot execution.
- **`service_rollback`'s `api.inspect_service` + `api.update_service`** - stays low-level
  permanently. The high-level `Service`/`ServiceCollection` expose no `rollback`.
- **`_FamilyFallbackSSHAdapter` in `docker_mcp/backend/system.py`** - a reach-in past the public SDK, kept
  deliberately (the owner's decision is recorded on PR #309).  It subclasses docker-py's
  `SSHHTTPAdapter`, overrides its private `_connect` and reads its `ssh_params`, and `_ssh_with_family_fallback` rebinds
  `docker.api.client.SSHHTTPAdapter` while `_build_client` runs.  The public paths fail: paramiko's own
  connect gives up on a timed-out address instead of trying the next, and docker-py builds and connects
  its adapter inside `APIClient` with no way to pass a connected socket; splicing the answering address
  into the URL instead made paramiko check `known_hosts` by address, not by name.  `use_ssh_client=True`
  was the public alternative, rejected because it moves every SSH host onto the local `ssh` binary.
  `test_docker_py_still_builds_and_connects_its_ssh_adapter_the_way_the_subclass_relies_on` builds the
  adapter against the installed docker-py, so an upgrade that renames either internal fails it.
  Remove it if docker-py accepts a socket, or paramiko tries every address.
- **`system_logout`'s `api._auth_configs`** - stays low-level permanently. There is no `logout`
  anywhere in the SDK and no server-side session to end, so there is nothing to migrate to.
- **An `api.tasks()` call not scoped to one service** (every task in the swarm, or every task with a
  stack's label) - stays low-level permanently. docker-py has no task collection at all (there is no
  `client.tasks`, and `docker/models/` has no `tasks.py`), so this documented `APIClient` method is the
  only public path to tasks across services. Nothing to migrate to; do not propose one. A call scoped
  to one service is not covered: `Service.tasks(filters=...)` is the public path for that, sending the
  same request with the service filter added, so such a call is a fair candidate.
- **The redaction harvest's ID lists** - `api.containers(all=True, quiet=True)`, `api.images(quiet=True)`,
  `api.services()` and `api.configs()` in `docker_mcp/redaction/harvest.py` stay low-level. The snapshot
  runs on every call to a redacted host and needs only IDs (and a service's version), and the harvest
  lists image IDs to fetch each image once, skipping one removed meanwhile; the high-level collections
  fetch or inspect every object as they list, which is the cost these calls exist to avoid.
- **`image_list`'s `api.images()`** - stays low-level by default. `ImageCollection.list` inspects every
  image the list names, one call each, and returns the inspect payload; the low-level call returns
  `GET /images/json` as the daemon sends it, which is the compact default. `verbose=True` uses the
  high-level call. Migrating the default would add a call per image and change what it returns.
- **`APIClient.reload_config`** - deliberately not wrapped, because it is redundant. It contacts no
  daemon: it reloads `~/.docker/config.json` into the client's in-process credential cache, replacing
  it wholesale, which `system_reconnect` and `system_close` already do by rebuilding the client. All
  three drop a login `system_login` made; none keeps it across the reload.
- **`image_import`'s `api.import_image_from_{file,data,url}`** - stay low-level permanently.
  `ImageCollection` has no import method at all, so there is no high-level path to migrate onto.
  Note the call-site comment explaining why the per-source methods are used rather than
  `import_image(src=...)`: `import_image_from_file` and `import_image_from_url` both
  `return self.import_image(...)`, so choosing them does **not** avoid
  its "unreadable path is retried as a URL" behaviour - that is a documented hazard guarded at our
  call site, not a fix. (`import_image_from_data` is the one exception: it posts directly via
  `self._result`.)
- **The `plugin_install` / `plugin_upgrade` dry run's `api.plugin_privileges`** - stays low-level
  permanently. `PluginCollection` exposes no privileges call; docker-py's own `install` and `upgrade`
  call this same low-level method internally and grant what it returns.
- **`swarm_update`'s `api.update_swarm`** - stays low-level permanently. The high-level
  `Swarm.update()` builds its request body from docker-py kwargs via `create_swarm_spec`, so it
  cannot resubmit the daemon's own spec document; against a replace-semantics endpoint that silently
  clears manager autolock, cluster labels, the default task log driver and any
  Raft/Orchestration/Dispatcher tuning. Round-tripping the document through those kwargs is lossy in
  its own right: `SwarmSpec` drops the whole `Raft` block unless one of its five values is truthy,
  and knows nothing of Engine fields added later. `APIClient.update_swarm` is the only faithful path.
- **`container_prunable`'s `api.containers(size=True)`** - stays low-level.  The high-level `containers.list`
  takes no `size`, and inspects each container it finds.  What a prune would free has to be known before it
  removes anything, which the Engine's own prune cannot say.
- **`container_exec`'s `api.exec_create` + `api.exec_start(stream=True)` + `api.exec_inspect`** - stays
  low-level permanently. `Container.exec_run` takes no timeout, so a command that never ends would hold
  the call open, and its `detach=True` mode returns neither output nor exit code and discards the exec id.
  The streamed `exec_start` lets the tool bound the read by wall clock and cap the output, then ask
  `exec_inspect` for the exit code. Do not propose moving it back onto `exec_run`.
- **`DockerClient.from_context()`** (new public surface in docker-py 7.2.0) - never adopt it. It
  resolves the daemon from the local CLI context, which is exactly what `use_context=False` and
  `_hosts.resolve_auto()` exist to prevent: this server selects its daemon per call from its own host
  registry, not from whatever context the machine happens to be on. It reads as an obvious uncovered
  candidate precisely because it is new and plausible, which is why it is recorded here.
- **`ServiceSpec.Networks` on `create_service` / `update_service`** - not a deprecation we are
  exposed to, and not to be re-raised. `networks` is in `TASK_TEMPLATE_KWARGS`
  (`docker/models/services.py`), so `ServiceCollection.create` - the high-level path behind
  `service_create` - moves `networks` into `TaskTemplate` before calling `create_service`. That call
  then sends `"Networks": convert_service_networks(None)`, and `convert_service_networks` returns its
  falsy input unchanged, so the deprecated top-level field goes out empty.
  `update_service` writes `data['TaskTemplate']['Networks']` on anything from API v1.25 upwards.
  Two audit runs reached opposite conclusions on this in the same week; the above is what the 7.2.0
  source actually does.
- **`service_logs(task=...)`'s hand-built `GET /tasks/{id}/logs`** - stays low-level permanently, for
  the same reason as `service_ps`'s task list, and one rung further down: no documented `APIClient`
  method either, so it drives the private helpers. The endpoint is in the Engine spec and is what `docker
  service logs` calls for a `SERVICE|TASK` reference, so only the plumbing is unofficial. Replace
  if docker-py grows a public method.
- **`POST /configs/{id}/update`, `POST /secrets/{id}/update`** - no docker-py surface, deliberately
  not wrapped. Declined on cost, not merit: it needs *two* tools, since one taking a resource kind
  would stay registered under a partial `DOCKER_MCP_SERVER_DISABLE` and refuse at call time, which
  SU.8.1 forbids. Roughly 1,600 bytes for a rare need. Re-propose only with evidence of demand, not
  because the routes are uncovered - that much is known.
- **`PUT /volumes/{name}`** - no docker-py surface (`APIClient` has no `update_volume`, `Volume` no
  `update`, and `create_volume` takes only a name, driver, driver options and labels, so there is no
  cluster-volume support to build on). It changes only a Swarm cluster volume's `Availability`.
  Declined as the config and secret updates above are; re-propose only with evidence of demand.
- **The `context_*` tools on `docker.context.ContextAPI`** - declined until docker-py fixes it, not
  on the merits: leaving the CLI here is wanted, and it would let `context_create` refuse plaintext.
  docker-py 7.2.0 writes and reads the CLI's own context store but disagrees with the CLI on three
  points, each checkable against the published release before this is re-proposed:
  `skip_tls_verify=True` makes `create_context` save `tcp://` as `http://`, so skipping verification
  also drops encryption (`set_endpoint` passes `not skip_tls_verify` to `get_context_host` as its
  `tls` flag); a description cannot be set, and one the CLI wrote is dropped on read, because
  `Context.Metadata` rebuilds the metadata from the orchestrator alone; and `get_current_context()`
  reads `currentContext` from `config.json` and ignores `DOCKER_CONTEXT`, which the CLI honours.
  `DockerClient.from_context()` above is a separate decision and stays excluded either way.
- **The `compose_*` tools on the Engine API**, by the `com.docker.compose.project` /
  `com.docker.compose.service` labels - declined on the merits. Compose decides a lot on the client:
  which compose files apply, how the project name is normalised, profiles, one-off and orphan
  containers, and dependency order. A re-implementation would have to reproduce all of it, and
  wherever it fell short its answers would quietly disagree with `docker compose`. docker-py has no
  compose support to build on.
- **`GET /images/{name}/attestations`** - no docker-py surface, deliberately not wrapped. Declined
  as covered: `buildx_imagetools_inspect` handles attestations, with `scout_sbom` and
  `registry_manifest` nearby. The residue is a local-only image, since imagetools resolves against a
  registry. Narrow, and unasked for.
- **`image_build` on the Engine's classic builder** - deprecated surface we depend on, deferred
  rather than declined.  The classic builder is `/build`'s `version=1`, which the Engine spec marks
  deprecated and uses as the default; its status and any removal version are in moby's deprecation
  list under "Legacy builder for Linux images", and it is what a daemon building native Windows
  images uses.  docker-py 7.2.0's `BuildApiMixin.build()` has no `version` parameter, so the public
  SDK cannot ask for BuildKit (upstream: docker/docker-py#2230, and docker/docker-py#3344, which adds
  one).  The Engine itself does not need the SDK's help: `POST /build?version=2` with the context as
  the request-body tarball builds with BuildKit, with no session and no CLI, and reports the image as
  a `moby.image.id` aux message.  So moving `image_build` onto BuildKit is possible through
  docker-py's private request helpers (the second rung of the ladder above).  What it costs: BuildKit
  streams progress as encoded `moby.buildkit.trace` messages rather than text lines, so the readable
  build log is lost unless they are decoded, and a daemon that advertises builder version 1 still
  needs the classic path.  `buildx_build` is the BuildKit route, through the CLI, and `image_build`'s
  docstring points there.  Revisit when docker-py adds a builder `version`, when the move is
  scheduled, or when an Engine release removes the classic builder - whichever comes first.
- **Engine plugin authoring: `POST /plugins/create`, `POST /plugins/{name}/push`** - deliberately
  not wrapped, on the merits; do not re-add `plugin_create` or `plugin_push` (removed in #262).
  Building and publishing an Engine plugin is a build-pipeline job for the `docker plugin` CLI, not
  an agent's, and each tool would cost every eager session its description.  docker-py's
  `Plugin.push()` also posts to the pull route (see above), so push would need a private reach-in on
  top.  The exclusion covers authoring only, not the tools that manage an installed plugin.

The audit must also **check the latest published docker-py, not the pinned one**: `uv.lock` is
routinely behind what `pyproject.toml`'s floor lets a fresh `uvx`/`pip install` resolve, so auditing
the installed tree alone misses whatever published users are already running. And it should flag
**deprecated** surface we still depend on, not only missing coverage. Sort those by failure mode:
one that will fail loudly can wait, one that will fail *silently* is worth acting on early.
`keep_storage` is never sent - not from `image_prune(build_cache=True)`, nor from `buildx_prune`'s
Engine API fallback, where a space limit asked for is refused. docker-py sends only that deprecated
name, so once moby drops the fallback an ignored value would prune the whole cache while the caller
believed a floor was set.

Docker SDK docs: https://docker-py.readthedocs.io/en/stable/index.html  
Docker SDK low-level API: https://docker-py.readthedocs.io/en/stable/api.html  
Docker SDK GitHub: https://github.com/docker/docker-py
