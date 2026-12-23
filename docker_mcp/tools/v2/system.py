"""Tools for the daemon itself, and for this server's view of it."""

import functools
import inspect
import re
from collections.abc import Callable
from typing import Any, Literal

from docker_mcp._hosts import Host
from docker_mcp._hosts import default as _default_host
from docker_mcp._hosts import registry as _host_registry
from docker_mcp.backend import system as backend
from docker_mcp.backend.system import _WAIT_KINDS
from docker_mcp.exceptions import ToolInputError
from docker_mcp.redaction import settings as redaction_settings
from docker_mcp.redaction import wire as redaction_wire
from docker_mcp.server import READONLY, is_domain_disabled, tool, tool_usable_on

system_ping = tool()(backend.system_ping)
system_version = tool()(backend.system_version)
system_info = tool()(backend.system_info)
system_df = tool()(backend.system_df)


def _redaction_details(host: Host) -> dict:
    """What an agent needs to know about markers on one redacted host, and the store's state there.

    The server's instructions only point here, because what applies differs by host.  A host that accepts
    writes swaps markers back in them; a read-only one (its own `ro`, or `DOCKER_MCP_SERVER_READONLY`)
    never does.  The tools named are only those an agent could call there: a read-only host refuses the
    file-writing tools, and global redaction withdraws `container_archive_get`, so naming them would
    mislead.

    Args:
        host: a redacted host

    Returns:
        dict: `notes`, the rules that apply on this host, and `store`, its value counts and bytes
    """
    read_only = host.read_only or READONLY
    notes = ["Credentials in this host's output show as [REDACTED:...] markers."]
    if read_only:
        # Nothing is written here, so markers are never swapped back: to a read tool one is literal text.
        notes.append(
            "Never pass a marker to a tool or write one to a file: it is not swapped back, so it would be used "
            "as literal text."
        )
    else:
        notes += [
            "Pass a marker where a write to this host needs its credential: the real value is used. A marker "
            "from another host or an earlier server run is refused, as is one in a name, image label, build "
            "argument, or a CLI tool's command line (use `env` or `vars` there).",
            "Never write a marker to a file: a call reading a file or archive that holds one is refused.",
        ]
    in_band = sorted(name for name in redaction_wire.BYTE_TOOLS if tool_usable_on(name, read_only=read_only))
    if in_band:
        notes.append(f"Bytes in band are refused here: {', '.join(in_band)}.")
    writers = [name for name in redaction_wire.FILE_TOOLS if tool_usable_on(name, read_only=read_only)]
    if writers:
        notes.append(f"Files written to disk by {', '.join(writers)} are not redacted.")
    return {"notes": notes, "store": redaction_wire.REDACTOR.report(host.label)}


@tool()
def host_list() -> list[dict]:
    """
    List the Docker hosts configured via DOCKER_MCP_SERVER_HOSTS.

    With a single host (or the var unset) this is the one resolved daemon; with several it is
    the set that the `host` argument selects from. The `default` entry is the one used when
    `host` is omitted; pass a `name` as the `host` argument of daemon-backed tools
    (`system_ping(host=...)` checks one entry). The `docker-mcp://hosts` resource mirrors this
    tool.

    Returns:
        list[dict]: one per host: name; url (resolved daemon URL, null = docker-py platform default); read_only;
            non_destructive (blocks destructive calls only); redact (whether its output is redacted, by its own
            option or the global switch); redaction (for a redacted host, `notes` on how markers behave there and
            the `store` state; else null); tls (whether a per-host cert dir is configured); default
            (the omitted-host fallback)
    """
    hosts = _host_registry()
    default_label = _default_host().label if hosts else None
    return [
        {
            "name": host.label,
            "url": host.url,
            "read_only": host.read_only,
            "non_destructive": host.non_destructive,
            "redact": redaction_settings.redacts(host),
            "redaction": _redaction_details(host) if redaction_settings.redacts(host) else None,
            "tls": host.cert_dir is not None,
            "default": host.label == default_label,
        }
        for host in hosts.values()
    ]


system_login = tool()(backend.system_login)
system_logout = tool()(backend.system_logout)
system_events = tool()(backend.system_events)

# Never empty: `containers` cannot be disabled (ALWAYS_ON_DOMAINS), so the container kind is always here.
_WAIT_ENABLED = tuple(kind for kind, (domain, _) in _WAIT_KINDS.items() if not is_domain_disabled(domain))
WaitKind = Literal[_WAIT_ENABLED]  # pyright: ignore[reportInvalidTypeForm]
WaitUntil = Literal[  # pyright: ignore[reportInvalidTypeForm]
    tuple(dict.fromkeys(until for kind in _WAIT_ENABLED for until in _WAIT_KINDS[kind][1]))
]
# Parameters only one kind uses: they leave the schema with their kind, so nothing disabled is advertised.
_WAIT_KIND_PARAMS: dict[str, tuple[str, ...]] = {
    "container": ("pattern", "regex"),
    "service": ("replicas",),
    "compose": ("services",),
    "registry_tag": ("username", "password", "limit"),
}
# The summary when some kind is disabled; with every kind enabled the hand-written first line stands,
# because it is tuned for what `tool_list` matches within one source line.
_WAIT_SUMMARY_CLAUSES = {
    "container": "a container exits or is healthy",
    "service": "a service converges",
    "node": "a node is ready",
    "stack": "a stack converges or is removed",
    "compose": "a compose project is up or done",
    "registry_tag": "a tag lands in a registry",
}


def _fit_to_enabled_kinds(func: Callable[..., dict]) -> Callable[..., dict]:
    """Take a disabled kind out of the wait tool's description and schema, so neither offers it.

    Drops the kind's bullet, the `Args:` entries and parameters only it uses, and rebuilds the summary
    from the enabled kinds. Works on a wrapper, so the back end's function keeps every kind. With every
    kind enabled it changes nothing.

    Args:
        func: the wait tool

    Returns:
        Callable: `func`, or a wrapper with its `__doc__` and `__signature__` fitted to the enabled kinds
    """
    disabled = [kind for kind in _WAIT_KINDS if kind not in _WAIT_ENABLED]
    if not disabled:
        return func
    signature = inspect.signature(func)
    dropped = {param for kind in disabled for param in _WAIT_KIND_PARAMS.get(kind, ())}
    kept, skipping, item_indent, in_args = [], False, 0, False
    for line in (func.__doc__ or "").splitlines(keepends=True):
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped.endswith(":") and " " not in stripped:
            in_args = stripped == "Args:"
        bullet = re.match(r"^(\s*)- (\w+):", line)
        entry = re.match(r"^(\s*)(\w+): ", line) if in_args else None
        if bullet:
            item_indent = len(bullet.group(1))
            skipping = bullet.group(2) in disabled
        elif entry and entry.group(2) in signature.parameters:
            item_indent = len(entry.group(1))
            skipping = entry.group(2) in dropped
        elif not stripped or indent <= item_indent:
            # A continuation is indented past its item. Measured relative to the item, because the compiler
            # dedents docstrings (Python 3.13+), so absolute columns differ by context.
            skipping = False
        if not skipping:
            kept.append(line)
    clauses = [_WAIT_SUMMARY_CLAUSES[kind] for kind in _WAIT_ENABLED]
    summary = clauses[0] if len(clauses) == 1 else ", ".join(clauses[:-1]) + " or " + clauses[-1]
    body = "".join(kept).lstrip("\n").split("\n", 1)[1]
    narrowed = {"kind": WaitKind, "until": WaitUntil}

    @functools.wraps(func)
    def fitted(*args: Any, **kwargs: Any) -> dict:
        kind = signature.bind(*args, **kwargs).arguments["kind"]
        if kind in disabled:
            raise ToolInputError(f"system_wait cannot wait on kind={kind!r} here; enabled kinds: {list(_WAIT_ENABLED)}")
        return func(*args, **kwargs)

    fitted.__doc__ = f"Wait until {summary}.\n{body}"
    fitted.__signature__ = signature.replace(  # pyright: ignore[reportAttributeAccessIssue]
        parameters=[
            param.replace(annotation=narrowed.get(name, param.annotation))
            for name, param in signature.parameters.items()
            if name not in dropped
        ]
    )
    return fitted


system_wait = tool()(_fit_to_enabled_kinds(backend.system_wait))
system_close = tool()(backend.system_close)
system_reconnect = tool()(backend.system_reconnect)
