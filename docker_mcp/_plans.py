"""Removing what a prune found, and the plan a dry run of one leaves for a later call to carry out.

A prune removes what matches at once, as Docker's own does.  A dry run removes nothing and gives a plan, and a prune
given the plan's ID removes only what was on it, so what somebody was shown and agreed to is what goes.
"""

import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime

# A plan names a few objects, so these are few enough to forget about and enough for a caller to go back to one.
_KEPT = 20
# What carrying a plan out says of one that is not there any more.
GONE = "already gone"


@dataclass(frozen=True)
class Listed:
    """One object on a plan.

    Attributes:
        id: its whole ID, so that another given its name since is not taken for it.
        name: its name.
        size: the bytes removing it frees.
    """

    id: str
    name: str
    size: int


@dataclass(frozen=True)
class Plan:
    """What one call said it would remove.

    Attributes:
        id: what the caller gives to have it carried out.
        of: the kind of object listed.
        host: the label of the host they are on.
        made_at: when it was made, by that host's clock.
        listed: the objects.
    """

    id: str
    of: str
    host: str
    made_at: datetime
    listed: tuple[Listed, ...]


@dataclass
class Outcome:
    """What came of removing the objects on a plan.

    Attributes:
        removed: those removed.
        left: those left alone, by name, with why.
        gone: the names of those that were not there any more.
        failed: those that could not be removed, by name, with why.
    """

    removed: list[Listed] = field(default_factory=list)
    left: dict[str, str] = field(default_factory=dict)
    gone: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


_plans: OrderedDict[str, Plan] = OrderedDict()
_lock = threading.Lock()


def keep(of: str, host: str, made_at: datetime, listed: Iterable[Listed]) -> Plan:
    """Make a plan, and keep it for the call that carries it out.  Only the latest few are kept.

    Args:
        of: the kind of object
        host: the label of the host they are on
        made_at: that host's time, from before the objects were read
        listed: the objects

    Returns:
        Plan: the plan
    """
    with _lock:
        # Long enough that an ID forgotten here is not given to another plan while a caller still holds it.
        while (name := f"p{secrets.token_hex(4)}") in _plans:
            pass
        _plans[name] = Plan(name, of, host, made_at, tuple(listed))
        while len(_plans) > _KEPT:
            _plans.popitem(last=False)
        return _plans[name]


def find(name: str, of: str, host: str) -> Plan | None:
    """A plan made earlier.

    Args:
        name: its ID
        of: the kind of object it must be for
        host: the label of the host it must be for

    Returns:
        Plan or None: the plan, or None if there is none kept for these
    """
    with _lock:
        plan = _plans.get(name)
    return plan if plan and (plan.of, plan.host) == (of, host) else None


def carry_out(
    listed: Iterable[Listed],
    remove: Callable[[Listed], str | None],
    tolerated: tuple[type[BaseException], ...],
    explain: Callable[[BaseException], str],
) -> Outcome:
    """Remove objects one by one, carrying on past any that cannot be.

    Args:
        listed: the objects
        remove: removes one and gives None, or `GONE`, or why it was left alone
        tolerated: the failures to note and carry on from; any other propagates
        explain: gives the reason in such a failure

    Returns:
        Outcome: what became of each
    """
    outcome = Outcome()
    for item in listed:
        try:
            kept = remove(item)
        except tolerated as exc:
            outcome.failed[item.name] = explain(exc)
            continue
        if kept is None:
            outcome.removed.append(item)
        elif kept == GONE:
            outcome.gone.append(item.name)
        else:
            outcome.left[item.name] = kept
    return outcome
