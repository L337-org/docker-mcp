# docker-mcp-server

Manage one or more Docker daemons from Claude: containers, images, networks, volumes, Compose,
Swarm, Buildx, Scout and OCI registries, each exposed as its own typed MCP tool.  Reads are marked
read-only and destructive actions are flagged separately, so a client can auto-approve reads while
always confirming anything destructive.

## What this plugin runs

The plugin starts one local MCP server with `uvx docker-mcp-server==<version>`, pinned to the
release this plugin version was built from.  The `pyproject.toml` and `uv.lock` in this folder lock
that release and every one of its dependencies, with hashes, and the plugin directory describes its
locked launch as installing exactly that set.  Loaded any other way, `uvx` resolves the
dependencies when it installs them.  On first use `uv` downloads the packages from
[PyPI](https://pypi.org/project/docker-mcp-server/) and caches them; after that it runs from the
cache.  You need [uv](https://docs.astral.sh/uv/) installed, and `uv` fetches a
suitable Python (3.14 or later) itself if you do not have one.  On Intel (x86_64) macOS, check the
[project requirements](https://github.com/L337-org/docker-mcp#requirements) first.

Once running, the server's network activity is limited to:

- the Docker daemons you configure, over the local socket, TCP, TLS or SSH (using your own SSH
  keys and agent);
- container registries and Docker Hub, only when you ask for a pull, push or image query;
- Docker's Scout service, through Docker's own `scout` CLI plugin, only for the Scout tools and
  only when that plugin is installed;
- a fixed list of documentation hosts (docs.docker.com, docker-py.readthedocs.io,
  distribution.github.io and github.com) for its built-in Docker reference lookups.

It sends no telemetry and has no backend - see the
[Privacy Policy](https://github.com/L337-org/docker-mcp/blob/main/PRIVACY.md).

## Settings

Set these in the plugin's settings in Claude Code (`/plugin`).  All are optional.

- **Docker host(s)**: blank uses your default Docker context or socket.  One endpoint
  (`ssh://user@host`, `tcp://host:2376(tls=/path/to/certs)`) manages a remote daemon; a
  comma-separated `label=endpoint` list manages several, with `(ro)` or `(nd)` after an endpoint
  to make that host read-only or non-destructive.
- **Read-only mode**: register only read-only tools.
- **Disable destructive tools**: register everything except removals, prunes and kills.
- **Disabled domains**: a comma-separated list of tool domains to drop, such as `swarm,scout`.
- **Redact credentials**: replace credentials in everything the server returns with
  `[REDACTED:...]` markers, on every host.  On by default; turn it off to redact only the hosts with
  `(redact)` after their endpoint, or none.
  **This reduces accidental exposure only.  It is not access control**, and an agent that can run
  commands in a container can still read a credential.  Use it with read-only mode, and read
  [REDACTION.md](https://github.com/L337-org/docker-mcp/blob/main/REDACTION.md) first.
- **Folder for stored files**: where files taken out of containers are kept until they expire.  Blank uses the
  server's own folder under your home directory.
- **Most space for stored files (GB)**: when they reach this, those used longest ago are deleted first.
  10 unless you change it, and never more than half of the free space.
- **Hours to keep stored files**: how long after its last use one is deleted.  24 unless you change it.
- **Redacted variable names**: extra variable names whose values redaction treats as credentials,
  with `*` and `?` globs and `!` to exclude a built-in name.  Names only, never values.

Full documentation, including remote daemons and the security model, is in the
[project README](https://github.com/L337-org/docker-mcp#readme).  Licensed MIT.

## Trademarks

docker-mcp-server is an independent open-source project.  It is not affiliated with, endorsed by or sponsored by Docker, Inc.  Docker is a trademark or registered trademark of Docker, Inc.
