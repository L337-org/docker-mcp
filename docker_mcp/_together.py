"""Running calls to Docker at the same time, for a tool that needs several answers to give one."""

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from docker_mcp import _hosts
from docker_mcp.exceptions import RedactionBudgetError, RedactionResetError

# How many channels one SSH connection may have by sshd's own default, its `MaxSessions`.
SSHD_SESSIONS = 10
# Calls to one host at once.  Each is a channel on the one connection to a remote host, which other calls to the server
# share.
PER_HOST = 4
# Workers for one call; the rest wait their turn.
_WORKERS = 16

# A call that cannot be redacted is refused whole, so neither is ever one part's failure.
NEVER_TOLERATED = (RedactionBudgetError, RedactionResetError)

_slots: dict[str, threading.BoundedSemaphore] = {}
_slots_lock = threading.Lock()


def _slot(host: str) -> threading.BoundedSemaphore:
    with _slots_lock:
        return _slots.setdefault(host, threading.BoundedSemaphore(PER_HOST))


def together[K](  # noqa: DOC502,DOC503 - what a call raises
    calls: Mapping[K, Callable[[], Any]],
    tolerated: tuple[type[BaseException], ...] = (),
    *,
    slot: AbstractContextManager[Any] | None = None,
) -> tuple[dict[K, Any], dict[K, Exception]]:
    """Run calls at the same time and wait for them all.

    Args:
        calls: what to run, by name
        tolerated: the failures to return rather than raise; any other propagates, and so does a refusal to redact
        slot: entered around each call, to limit how many run at once

    Returns:
        tuple: the results by name, and the tolerated failures by name, each in the order given

    Raises:
        BaseException: a call failed in a way not tolerated
    """
    if not calls:
        return {}, {}
    slot = slot or nullcontext()

    def run(call: Callable[[], Any]) -> Any:
        with slot:
            return call()

    results: dict[K, Any] = {}
    failures: dict[K, Exception] = {}
    # A pool of its own, so a call that itself uses this cannot wait for a worker it is holding.
    # That does not extend to `slot`: a call holding one that waits for another on the same host could wait for ever.
    with ThreadPoolExecutor(max_workers=min(len(calls), _WORKERS)) as pool:
        futures = {name: pool.submit(run, call) for name, call in calls.items()}
        for name, future in futures.items():
            try:
                results[name] = future.result()
            except tolerated as exc:
                if not isinstance(exc, Exception) or isinstance(exc, NEVER_TOLERATED):
                    raise
                failures[name] = exc
    return results, failures


def on_host[K](
    calls: Mapping[K, Callable[[], Any]], host: str | None, tolerated: tuple[type[BaseException], ...] = ()
) -> tuple[dict[K, Any], dict[K, Exception]]:
    """Run calls to one host at the same time, sharing its limit with every other call that does.

    Args:
        calls: what to run, by name
        host: the host label they all read, or None for the default
        tolerated: the failures to return rather than raise; any other propagates

    Returns:
        tuple: the results by name, and the tolerated failures by name
    """
    return together(calls, tolerated, slot=_slot(_hosts.resolve(host).label))
