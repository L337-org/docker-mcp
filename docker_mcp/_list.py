"""What every `list` action does, whatever it lists: choosing with Docker's filters, counting, and reading more of each.

Common to all of them.  A tool says what its objects are and which filters Docker has for them.
"""

import functools
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Annotated, Any

import docker.errors
from pydantic import Field

from docker_mcp._actions import closest, names
from docker_mcp._fields import select
from docker_mcp._together import on_host
from docker_mcp._words import COMPOSE_LABEL
from docker_mcp.exceptions import ToolInputError

# The parameters every list takes, so that each means and says the same everywhere.
Label = Annotated[str | list[str] | None, Field(description="`key` or `key=value`")]
Project = Annotated[str | None, Field(description="Compose project")]
Filters = Annotated[
    dict[str, str | int | bool | list[str]] | None, Field(description="Docker's other filters for a list")
]

# The Engine's filters whose values are its own words, each of them in small letters.
_WORDS = ("status", "health")


def several(value: Any) -> list[Any]:
    """The values given to a parameter that takes one or a list.

    Args:
        value: one, a list, or None

    Returns:
        list: the values, as the Engine reads them in a filter
    """
    if value is None:
        return []
    # The Engine reads only "true" and "false", and docker-py writes a bool in a list as Python does.
    given = value if isinstance(value, list) else [value]
    return [str(item).lower() if isinstance(item, bool) else item for item in given]


def labels_wanted(label: str | list[str] | None, project: str | None) -> list[str]:
    """What the Engine's `label` filter is given for the labels and the Compose project asked for.

    Args:
        label: the labels
        project: the Compose project

    Returns:
        list: every label an object must have
    """
    # Compose accepts a project's name only in small letters.
    return several(label) + ([f"{COMPOSE_LABEL}project={project.lower()}"] if project else [])


def engine_filters(
    filters: Mapping[str, Any] | None,
    accepted: Collection[str],
    of: str,
    named: Mapping[str, Any],
    one_only: Collection[str] = (),
) -> dict[str, list[Any]]:
    """The Engine's filters for a list, from `filters` and from the parameters that name the common ones.

    Args:
        filters: the caller's own
        accepted: every filter the Engine has for this list; it ignores some it does not know, and lists everything
        of: what is listed, in the plural, for the error
        named: what the parameters were given, by the Engine's name for each
        one_only: the filters the Engine reads only one value of

    Returns:
        dict: every value asked for, by the Engine's name

    Raises:
        ToolInputError: the Engine has no such filter for these, or reads only one of the values
    """
    chosen: dict[str, list[Any]] = {}
    for given, value in (filters or {}).items():
        key = given.lower()
        if key not in accepted:
            near = closest(key, accepted)
            hint = f"did you mean `{near}`? " if near else ""
            raise ToolInputError(
                f"`filters` has a key Docker does not accept for {of}: {hint}It accepts {names(sorted(accepted))}."
            )
        chosen[key] = [str(item).lower() for item in several(value)] if key in _WORDS else several(value)
    for key, value in named.items():
        if value:
            chosen.setdefault(key, []).extend(several(value))
    for key in one_only:
        # Docker acts on only one of several, without saying which.
        if len(set(map(str, chosen.get(key, [])))) > 1:
            raise ToolInputError(f"`{key}` in `filters` takes one value, and was given several.")
    return chosen


def count_by(rows: Iterable[Mapping[str, Any]], key: str) -> dict[str, int]:
    """How many rows have each value of a field.

    Args:
        rows: the rows
        key: the field

    Returns:
        dict: the number for each value, in the order first met; `unknown` for rows without one
    """
    counts: dict[str, int] = {}
    for row in rows:
        value = row.get(key, "unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def with_fields(
    rows: list[Any],
    fields: list[str] | None,
    full: bool,
    *,
    in_row: Collection[str],
    read: Callable[[Any], dict[str, Any]],
    summary: Callable[[dict[str, Any]], Any],
    host: str | None,
) -> tuple[list[Any], dict[str, str]]:
    """The rows with only the fields asked for, reading each object in full where a row does not have them.

    Args:
        rows: the rows, each with a `name`
        fields: the fields asked for, or None for the row as it is
        full: give Docker's own document for each
        in_row: the fields a row has already
        read: gives Docker's own document for one row's object
        summary: makes the object's summary from that document
        host: the host label they are all on, or None for the default

    Returns:
        tuple: the rows, and the names of those that could not be read, with why
    """
    if fields is None and not full:
        return rows, {}
    if not full and set(fields or ()) <= set(in_row):
        return [select(row, {}, fields, False) for row in rows], {}
    # By position, because Docker allows two networks one name.  One removed since the list was read is reported
    # rather than failing the rest.
    found, gone = on_host(
        {position: functools.partial(read, row) for position, row in enumerate(rows)}, host, (docker.errors.NotFound,)
    )
    chosen = [select(summary(document), document, fields, full) for document in found.values()]
    return chosen, {rows[position]["name"]: "removed while it was being read" for position in gone}
