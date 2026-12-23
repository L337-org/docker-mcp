"""Redaction settings: the global switch, the names setting, and which hosts are redacted.

Read once at startup by `load()`, after `_hosts.load()`, and pinned for the life of the process like
the other switches.  Pure configuration: no daemon calls, and nothing here redacts anything.
"""

import fnmatch
import re
import sys
from dataclasses import dataclass
from typing import Any, NoReturn

from docker_mcp import _hosts
from docker_mcp._env import read_env
from docker_mcp.exceptions import RedactionConfigError

REDACT_VAR = "DOCKER_MCP_SERVER_REDACT"
NAMES_VAR = "DOCKER_MCP_SERVER_REDACT_NAMES"

# Whether every host is redacted when the operator has not said.  The one place the default is decided: the
# extension and the plugin always send their own setting, whose default a test holds to this.
REDACT_BY_DEFAULT = True

_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"0", "false", "no", "off"})

# Variable names whose values are harvested as credentials, as case-insensitive globs.  Kept to the
# words a credential is usually named with: every pattern here costs false replacements wherever a
# harmless value under a matching name appears (`*KEY*` harvests `SORT_KEY`), which is why the names
# setting can exclude one with `!`.  `PASS` is matched only as a whole word, on its own or after an
# underscore, because `*PASS` alone would harvest `CACHE_BYPASS` and `COMPASS`, and `*PASS*` `PASSTHROUGH`
# too; a flag such as `CACHE_BYPASS=1` would then make every `1` a marker.  Adding a pattern here is a
# one-line change plus its case in tests/test_redaction_settings.py.
BUILTIN_NAME_PATTERNS: tuple[str, ...] = (
    "*PASSWORD*",
    "*PASSWD*",
    "*PASSPHRASE*",
    "PASS",
    "*_PASS",
    "*_PASS_*",
    "*SECRET*",
    "*TOKEN*",
    "*KEY*",
    "*CERT*",
    "*CREDENTIAL*",
)

# Variable names never harvested, though a pattern above matches them, because what they hold is public:
# a public key, the signing-key fingerprints official images publish in `GPG_KEY` (`*KEY*` matched them),
# and the name of a Traefik certificate resolver, a label many containers have.  Anchored at the end, and
# exact names for GPG, so a credential word after the public-key one (`GPG_KEY_PASSPHRASE`,
# `SIGNING_PUB_KEY_PASSWORD`) is still harvested.  A name the names setting adds outright still overrides
# these, and its `!` entries add to them.
BUILTIN_EXCLUDED_PATTERNS: tuple[str, ...] = (
    "*PUBLIC_KEY",
    "*PUBKEY",
    "*_PUB_KEY",
    "GPG_KEY",
    "GPG_KEYS",
    "*CERTRESOLVER",
)

# A names entry: a variable name, optionally a glob, optionally preceded by `!`.  Deliberately narrow,
# because anything else is more likely a value pasted by mistake than a name.
_NAME_ENTRY = re.compile(r"[A-Za-z0-9_.*?\[\]-]+")


@dataclass(frozen=True)
class NameRules:
    """Which variable names are harvested: the built-in patterns, plus additions, minus exclusions.

    Attributes:
        added: globs from the names setting that extend the built-in patterns.
        excluded: globs from the names setting (written with a leading `!`) that are never harvested,
            whichever pattern they would otherwise match.
    """

    added: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()

    def matches(self, name: str) -> bool:
        """Whether a variable of this name is harvested.

        An exclusion from the names setting wins over everything, so a name both added and excluded is
        not harvested.  An addition wins over the built-in exclusions, so a user can harvest a name
        those leave out; the built-in exclusions win over the built-in patterns.

        Args:
            name: a variable name, in any case

        Returns:
            bool: True when its value is to be harvested
        """
        upper = name.upper()

        def any_of(patterns: tuple[str, ...]) -> bool:
            return any(fnmatch.fnmatchcase(upper, pattern.upper()) for pattern in patterns)

        if any_of(self.excluded):
            return False
        if any_of(self.added):
            return True
        return not any_of(BUILTIN_EXCLUDED_PATTERNS) and any_of(BUILTIN_NAME_PATTERNS)

    def report(self) -> dict[str, list[str]]:
        """The resolved name list, as shown wherever the effective settings are.

        Returns:
            dict: ``builtin``, ``builtin_excluded``, ``added`` and ``excluded`` glob lists
        """
        return {
            "builtin": list(BUILTIN_NAME_PATTERNS),
            "builtin_excluded": list(BUILTIN_EXCLUDED_PATTERNS),
            "added": list(self.added),
            "excluded": list(self.excluded),
        }


def _fail(message: str) -> NoReturn:
    raise RedactionConfigError(message)


def parse_names(raw: str | None) -> NameRules:
    """Parse the comma-separated names setting into NameRules.

    Entries are names or case-insensitive globs; a leading `!` excludes.  Empty entries are skipped.
    A malformed entry raises RedactionConfigError, whose message gives the entry's position rather
    than its text: the commonest malformed entry is `NAME=value`, and repeating that would print a
    credential to the log.

    Args:
        raw: the DOCKER_MCP_SERVER_REDACT_NAMES value, or None when unset

    Returns:
        NameRules: the additions and exclusions
    """
    added: list[str] = []
    excluded: list[str] = []
    for position, entry in enumerate((raw or "").split(","), start=1):
        entry = entry.strip()
        if not entry:
            continue
        exclude = entry.startswith("!")
        name = entry[1:].strip() if exclude else entry
        if not name:
            _fail(f"entry {position} is a bare '!'; write '!NAME' to exclude a name")
        if "=" in name:
            _fail(
                f"entry {position} contains '='; this setting takes variable names only, "
                "never values (the entry is not repeated here in case it holds one)"
            )
        if not _NAME_ENTRY.fullmatch(name):
            _fail(
                f"entry {position} is not a variable name or glob; allowed are letters, "
                "digits, '_', '.', '-' and the glob characters '*', '?', '[' and ']' (the entry is not "
                "repeated here in case it holds a value)"
            )
        (excluded if exclude else added).append(name)
    return NameRules(added=tuple(added), excluded=tuple(excluded))


def parse_switch(raw: str | None) -> bool | None:
    """Read the global switch's value.

    Args:
        raw: the DOCKER_MCP_SERVER_REDACT value, or None when unset

    Returns:
        bool or None: on or off, or None when the operator has not said

    Raises:
        RedactionConfigError: the value is neither, so what was wanted is not known
    """
    value = (raw or "").strip().lower()
    if not value:
        return None
    if value not in _ON | _OFF:
        raise RedactionConfigError(f"it must be one of {', '.join(sorted(_ON))} or {', '.join(sorted(_OFF))}")
    return value in _ON


# --- pinned module state + accessors -------------------------------------------------------------

_global = False
_names = NameRules()
_names_set = False


def load() -> None:
    """Read the redaction settings and pin them.

    Call once at startup, after `_hosts.load()` and before the tool modules import.  A malformed value
    prints one stderr line and exits non-zero: a misread setting must never silently leave a credential
    unredacted.

    With the switch unset, a host marked `redact` means the operator chose which hosts are redacted, so the
    others are left alone; otherwise `REDACT_BY_DEFAULT` applies.

    Raises:
        SystemExit: a setting is malformed, so the server must not start.
    """
    global _global, _names, _names_set
    try:
        switch = parse_switch(read_env(REDACT_VAR))
    except RedactionConfigError as exc:
        print(f"docker-mcp-server: invalid {REDACT_VAR} - {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc
    chosen_by_host = any(host.redact for host in _hosts.registry().values())
    _global = switch if switch is not None else REDACT_BY_DEFAULT and not chosen_by_host
    raw = read_env(NAMES_VAR)
    try:
        _names = parse_names(raw)
    except RedactionConfigError as exc:
        print(f"docker-mcp-server: invalid {NAMES_VAR} - {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc
    _names_set = bool(_names.added or _names.excluded)


def enabled_globally() -> bool:
    """Whether every host is redacted, by DOCKER_MCP_SERVER_REDACT or by default.

    Returns:
        bool: True when redaction is on for every host
    """
    return _global


def names() -> NameRules:
    """The pinned name rules.

    Returns:
        NameRules: the additions and exclusions from DOCKER_MCP_SERVER_REDACT_NAMES
    """
    return _names


def redacts(host: _hosts.Host) -> bool:
    """Whether output from this host is redacted: the global switch or the host's own option.

    The one place the two are combined; `Host.redact` alone misses the global switch.

    Args:
        host: a configured host

    Returns:
        bool: True when output from that host is redacted
    """
    return _global or host.redact


def host_redacted(host: str | None = None) -> bool:
    """Whether calls to the named (or default) host are redacted.

    Args:
        host: the host label, or None for the default

    Returns:
        bool: True when output from that host is redacted
    """
    return redacts(_hosts.resolve(host))


def redacted_hosts() -> list[str]:
    """The labels of every redacted host, in declared order.

    Returns:
        list: the redacted host labels
    """
    return [label for label, host in _hosts.registry().items() if redacts(host)]


def any_redacted() -> bool:
    """Whether redaction is on for at least one host.

    Returns:
        bool: True when any host is redacted
    """
    return bool(redacted_hosts())


def report() -> dict[str, Any]:
    """The effective redaction settings, for a tool to report.

    Returns:
        dict: the global switch, the resolved name list, and the redacted host labels
    """
    return {REDACT_VAR: _global, NAMES_VAR: _names.report(), "redacted_hosts": redacted_hosts()}


def startup_warnings(*, readonly: bool) -> list[str]:
    """What the redaction settings leave weaker than they look, worded for the operator who set them.

    Judged per host marked `redact`.  Redaction of every host warns only while that is not the default: warning
    every user of the default, or of the extension, which always sends the switch, would teach them to ignore
    warnings.  Exec and the tools that write daemon data to files are writes, so a host is covered if it is `ro`
    or READONLY is on.

    Args:
        readonly: whether DOCKER_MCP_SERVER_READONLY is on, which the recommended setup pairs with redaction

    Returns:
        list: one sentence per problem; empty when there is none
    """
    warnings: list[str] = []
    if not readonly:
        for label, host in _hosts.registry().items():
            asked_for = host.redact or (_global and not REDACT_BY_DEFAULT)
            if asked_for and not host.read_only:
                warnings.append(
                    f"host {label!r} is redacted without ro or DOCKER_MCP_SERVER_READONLY: exec and the tools "
                    "that write daemon data to files stay available on it, and either can show an agent a "
                    "credential redaction cannot catch. Mark it (ro,redact) or set DOCKER_MCP_SERVER_READONLY=1. "
                    "See REDACTION.md."
                )
    if _names_set and not any_redacted():
        warnings.append(
            f"{NAMES_VAR} is set but redaction is not on for any host, so it does nothing. Set {REDACT_VAR}=1 "
            "or mark a host redact in DOCKER_MCP_SERVER_HOSTS."
        )
    return warnings


def unredacted_notice() -> list[str]:
    """Which hosts are not redacted although redaction is on by default, for the startup log.

    Kept apart from `startup_warnings`, which the agent is told about: leaving a host unredacted is the
    operator's choice, not a mistake to raise with them each session.

    Returns:
        list: one sentence, or empty when every host is redacted or the default is off
    """
    open_hosts = [label for label, host in _hosts.registry().items() if not redacts(host)]
    if not REDACT_BY_DEFAULT or not open_hosts:
        return []
    which = ", ".join(map(repr, open_hosts))
    return [f"redaction is off for {which}: credentials in its output reach the agent and its model as they are."]
