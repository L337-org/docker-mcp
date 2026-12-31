"""Waiting for something in Docker, or in a registry, to be as it is wanted.

One function for everything there is to wait for.  Each is read by a helper in the module of the domain it belongs to.
Whatever it is, how a wait ends is told the same way, and it can be ended early.
"""

import math
import threading
from collections.abc import Collection
from typing import Any, Literal, NamedTuple

from docker.utils import parse_repository_tag

from docker_mcp.backend.compose import _wait_compose
from docker_mcp.backend.containers import _wait_container
from docker_mcp.backend.nodes import _wait_node
from docker_mcp.backend.registry import _wait_registry_tag
from docker_mcp.backend.services import _wait_service
from docker_mcp.backend.stack import _wait_stack
from docker_mcp.exceptions import ToolInputError

Condition = Literal["healthy", "exited", "removed", "logged", "converged", "running", "ready", "down", "present"]


class _Kind(NamedTuple):
    domain: str
    # Each condition as a caller gives it, and as the helper has it.
    conditions: dict[str, str]


_KINDS: dict[str, _Kind] = {
    "container": _Kind(
        "containers", {"healthy": "healthy", "exited": "not-running", "removed": "removed", "logged": "log-match"}
    ),
    "project": _Kind("compose", {"running": "running", "healthy": "healthy", "exited": "exited"}),
    "service": _Kind("services", {"converged": "converged"}),
    "stack": _Kind("stack", {"converged": "converged", "removed": "removed"}),
    "node": _Kind("nodes", {"ready": "ready", "down": "down"}),
    "image": _Kind("registry", {"present": "present"}),
}
_POLL_SECONDS = 1.0
# A registry is polled over HTTPS and may limit how often; everything else is a read of the daemon's.
_REGISTRY_POLL_SECONDS = 5.0


def enabled_waits(disabled: Collection[str]) -> dict[str, tuple[str, ...]]:
    """What can be waited for when some domains are disabled.

    Args:
        disabled: the disabled domains

    Returns:
        dict: each kind of thing whose domain is enabled, and the conditions there are for it
    """
    return {kind: tuple(each.conditions) for kind, each in _KINDS.items() if each.domain not in disabled}


class Wait(NamedTuple):
    """How a wait ended.

    Attributes:
        met: whether it is as it was wanted.
        timed_out: whether it still may be.  Where neither, it no longer can.
        waited_seconds: how long that took.
        found: how it was at the end, as its own helper gives it.
    """

    met: bool
    timed_out: bool
    waited_seconds: float
    found: dict[str, Any]


def _repository_and_tag(image: str) -> tuple[str, str]:
    repository, tag = parse_repository_tag(image)
    if "@" in image:
        raise ToolInputError(f"`image` {image!r} is given by digest, which names what is there already: give a tag.")
    return repository, tag or "latest"


def wait_until(
    kind: str,
    name: str,
    condition: str,
    seconds: float,
    match: str | None = None,
    regex: bool = False,
    host: str | None = None,
    stop: threading.Event | None = None,
) -> Wait:
    """Wait for one thing to be as it is wanted.

    Args:
        kind: what it is, one of those `enabled_waits` gives
        name: its name, or for an image its repository and tag
        condition: how it is to be, one of those for that kind
        seconds: how long to wait at most; 0 looks once
        match: for a log line, what it is to contain
        regex: whether that is a regular expression
        host: the host label to target, or None for the default.  An image is looked for in its registry
        stop: set to end the wait early, which then raises `OperationCancelledError`

    Returns:
        Wait: how it ended, without raising where the time is up

    Raises:
        ToolInputError: that kind has no such condition, or the time is not a number of seconds
    """
    conditions = _KINDS[kind].conditions
    if condition not in conditions:
        raise ToolInputError(f"a {kind} can be waited for until {' or '.join(conditions)}, not {condition!r}.")
    if not (math.isfinite(seconds) and seconds >= 0):
        raise ToolInputError(f"the time to wait must be a number of seconds, not {seconds}.")
    how, poll = conditions[condition], _POLL_SECONDS
    if kind == "container":
        found = _wait_container(name, how, seconds, poll, pattern=match, regex=regex, host=host, stop=stop)
    elif kind == "project":
        found = _wait_compose(name, how, seconds, poll, host=host, stop=stop)
    elif kind == "service":
        found = _wait_service(name, seconds, poll, host=host, stop=stop)
    elif kind == "stack":
        found = _wait_stack(name, how, seconds, poll, host=host, stop=stop)
    elif kind == "node":
        found = _wait_node(name, how, seconds, poll, host=host, stop=stop)
    else:
        found = _wait_registry_tag(*_repository_and_tag(name), seconds, _REGISTRY_POLL_SECONDS, stop=stop)
    return Wait(found["met"], found["timed_out"], found["waited_seconds"], found)
