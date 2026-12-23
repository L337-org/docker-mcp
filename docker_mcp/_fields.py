"""Choosing which fields of an object a result carries: `fields` and `full`, the same on every tool that has them."""

from collections.abc import Iterable
from typing import Any

from docker_mcp._actions import closest, names
from docker_mcp._output import RAW
from docker_mcp.exceptions import ToolInputError

# Given where the object has them, so a row can be told from its neighbours.
IDENTITY = ("name", "id")
# The type of the `fields` parameter.
Fields = list[str] | None
_MISSING = object()


def _looks_raw(field: str) -> bool:
    # Docker's documents name every top-level key in capitals, and a summary names none so.
    return "." in field or field[:1].isupper()


def summary_fields(shape: type) -> tuple[str, ...]:
    """The names `fields` accepts for an object, from the shape of its summary.

    Args:
        shape: the summary's `TypedDict`

    Returns:
        tuple: its keys, without those that are about the result rather than the object
    """
    return tuple(key for key in shape.__annotations__ if key not in ("host", RAW))


def refuse_unknown_summary_fields(fields: Iterable[str] | None, known: Iterable[str]) -> None:
    """Refuse a field that is neither in the summary nor a path, before anything is read.

    Args:
        fields: the fields asked for, or None
        known: the summary's fields

    Raises:
        ToolInputError: a field is neither
    """
    known = list(known)
    for field in fields or ():
        if field in known or _looks_raw(field):
            continue
        near = closest(field, known)
        hint = f"did you mean `{near}`? " if near else ""
        raise ToolInputError(
            f"`fields` has an unknown name: {hint}Summary fields are {names(known)}; anything else is a path into "
            "Docker's own document, such as `State.Pid`."
        )


def _follow(node: Any, parts: list[str]) -> Any:
    """What a path leads to, or `_MISSING`.

    A key may itself hold dots, as labels do, so the longest that exists is taken.  A list is entered by position, or
    else gives the value from each of its items.

    Args:
        node: where to start
        parts: the path

    Returns:
        Any: the value
    """
    if not parts:
        return node
    if isinstance(node, dict):
        for size in range(len(parts), 0, -1):
            if (key := ".".join(parts[:size])) in node:
                return _follow(node[key], parts[size:])
        return _MISSING
    if isinstance(node, list):
        if parts[0].isdigit():
            return _follow(node[int(parts[0])], parts[1:]) if int(parts[0]) < len(node) else _MISSING
        found = [value for value in (_follow(item, parts) for item in node) if value is not _MISSING]
        return found or _MISSING
    return _MISSING


def _near_miss(node: Any, parts: list[str]) -> str | None:
    # The path's first step that does not exist, corrected, if a key beside it is spelt almost the same.
    for index, part in enumerate(parts):
        if not isinstance(node, dict):
            return None
        if part not in node:
            near = closest(part, node, cutoff=0.8)
            return ".".join([*parts[:index], near, *parts[index + 1 :]]) if near else None
        node = node[part]
    return None


def _raw_value(document: dict[str, Any], path: str) -> Any:
    parts = path.split(".")
    value = _follow(document, parts)
    if value is not _MISSING:
        return value
    if near := _near_miss(document, parts):
        raise ToolInputError(f"`fields` has a path Docker's document does not: did you mean `{near}`?")
    if parts[0] not in document:
        raise ToolInputError(
            f"`fields` has a path Docker's document does not. Its top-level keys are {names(document)}."
        )
    # Docker leaves out what is not set, so a path that goes no further may be right.
    return None


def select(summary: Any, document: dict[str, Any], fields: list[str] | None, full: bool) -> Any:
    """An object as asked for: its summary, only some fields, or Docker's own document.

    Args:
        summary: its summary
        document: Docker's own document
        fields: summary fields and paths into the document, or None for the summary
        full: give the document instead of the summary

    Returns:
        Any: a dict of what was asked for, always with the name and ID of an object that has them; what is the
            document's is under `raw`
    """
    if fields is None and not full:
        return summary
    chosen: dict[str, Any] = {key: summary[key] for key in IDENTITY if key in summary}
    if full:
        return chosen | {RAW: document}
    asked = fields or []
    chosen |= {field: summary[field] for field in asked if field in summary}
    paths = [field for field in asked if _looks_raw(field)]
    if paths:
        chosen[RAW] = {path: _raw_value(document, path) for path in paths}
    return chosen
