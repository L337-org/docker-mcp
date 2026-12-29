"""How every tool writes what Docker sends: sizes, times, ages, IDs and labels.

Common to all of them, so the same thing reads the same wherever it is shown.  A tool adds none of its own.

A time is read with `moment`, kept exact while times are compared, and rounded only by `written`, as it is shown.
"""

from datetime import UTC, datetime
from typing import Any

COMPOSE_LABEL = "com.docker.compose."
SWARM_LABEL = "com.docker.swarm."
_SHORT_ID = 12


def short_id(full: str) -> str:
    """A Docker ID as the CLI shortens it.

    Args:
        full: the ID, with or without its algorithm

    Returns:
        str: its first 12 characters
    """
    return full.removeprefix("sha256:")[:_SHORT_ID]


def image_name(image: str) -> str:
    """An image as something using it names it, which is by ID once its tag has moved on.

    Args:
        image: the name or ID

    Returns:
        str: the name, or the ID shortened
    """
    return short_id(image) if image.startswith("sha256:") else image


def moment(value: Any) -> datetime | None:
    """A time Docker sent.

    Args:
        value: the time as Docker writes it, or anything else for none

    Returns:
        datetime or None: the time in UTC, or None where Docker means never
    """
    # Docker writes the zero time for "never".
    if not isinstance(value, str) or not value or value.startswith("0001-01-01"):
        return None
    return datetime.fromisoformat(value).astimezone(UTC)


def written(time: datetime | None) -> str | None:
    """A time as a result gives it.

    Args:
        time: the time in UTC, or None

    Returns:
        str or None: RFC 3339, to the second
    """
    return None if time is None else time.isoformat(timespec="seconds").replace("+00:00", "Z")


def age(since: datetime | None) -> str | None:
    """How long ago a time was, in the words the Engine uses in its own lists, so both read the same.

    Args:
        since: the time, or None

    Returns:
        str or None: such as "2 minutes", or None without a time
    """
    return None if since is None else lasting((datetime.now(UTC) - since).total_seconds())


def lasting(duration: float) -> str:
    """How long something took, in the words the Engine uses in its own lists.

    Args:
        duration: how many seconds

    Returns:
        str: such as "2 minutes"
    """
    seconds = max(int(duration), 0)
    minutes, hours = seconds // 60, round(seconds / 3600)
    for below, text in (
        (seconds < 1, "Less than a second"),
        (seconds == 1, "1 second"),
        (seconds < 60, f"{seconds} seconds"),
        (minutes == 1, "About a minute"),
        (minutes < 60, f"{minutes} minutes"),
        (hours == 1, "About an hour"),
        (hours < 48, f"{hours} hours"),
        (hours < 24 * 14, f"{hours // 24} days"),
        (hours < 24 * 60, f"{hours // 24 // 7} weeks"),
        (hours < 24 * 365 * 2, f"{hours // 24 // 30} months"),
    ):
        if below:
            return text
    return f"{hours // 24 // 365} years"


def readable_size(count: float) -> str:
    """A size for a person to read beside the exact one.

    Args:
        count: the size in bytes

    Returns:
        str: such as "512 MiB" or "1.5 GiB"
    """
    unit = "B"
    for larger in ("KiB", "MiB", "GiB", "TiB"):
        if count < 1024:
            break
        count, unit = count / 1024, larger
    return f"{count:.1f}".removesuffix(".0") + f" {unit}"


def belongs_to(labels: dict[str, str]) -> dict[str, str]:
    """The Compose project and the service an object is part of, from its labels.

    Args:
        labels: the object's labels

    Returns:
        dict: `project` and `service`, each only where there is one
    """
    found = {
        "project": labels.get(f"{COMPOSE_LABEL}project"),
        "service": labels.get(f"{COMPOSE_LABEL}service") or labels.get(f"{SWARM_LABEL}service.name"),
    }
    return {key: value for key, value in found.items() if value}


def own_labels(labels: dict[str, str]) -> dict[str, str]:
    """An object's labels without those Compose and Swarm keep their own records in.

    Args:
        labels: the object's labels

    Returns:
        dict: the rest
    """
    return {key: value for key, value in labels.items() if not key.startswith((COMPOSE_LABEL, SWARM_LABEL))}
