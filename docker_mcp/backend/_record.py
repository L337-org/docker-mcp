"""What this server did to each container, so that a diagnosis does not take it for somebody else's doing.

Docker's events say what happened and never who asked for it.  Kept in memory: a restart forgets it, and another
server has its own, so what is not here was not necessarily done by anybody else.
"""

import time
from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

_KEPT = 1_000


@dataclass
class Done:
    """One thing done to a container.

    Attributes:
        container: its whole ID.
        action: what was done, in the word Docker's own event for it has.
        began: when it was asked for, in seconds since 1970.
        ended: when Docker answered, or None while it has not.
    """

    container: str
    action: str
    began: float
    ended: float | None = None


_done: deque[Done] = deque(maxlen=_KEPT)


@contextmanager
def recorded(container: str, action: str) -> Generator[None]:
    """Note something as done, whether or not Docker says it worked: a call that times out may still have.

    Args:
        container: the container's whole ID
        action: what is being done

    Yields:
        None: while it is done
    """
    entry = Done(container, action, time.time())
    _done.append(entry)
    try:
        yield
    finally:
        entry.ended = time.time()


def note(container: str, action: str, began: float) -> None:
    """Note something done to a container that had no ID until it was.

    Args:
        container: the container's whole ID
        action: what was done
        began: when it was asked for
    """
    _done.append(Done(container, action, began, time.time()))


def done_to(container: str | None, ahead: float) -> list[Done]:
    """What was done to a container, by its host's clock.

    Args:
        container: its whole ID, or None for every container
        ahead: how many seconds the host's clock is ahead of this one

    Returns:
        list: what was done, oldest first
    """
    return [
        Done(entry.container, entry.action, entry.began + ahead, (entry.ended or time.time()) + ahead)
        for entry in list(_done)
        if container in (None, entry.container)
    ]
