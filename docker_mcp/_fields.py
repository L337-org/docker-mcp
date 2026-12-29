"""Choosing which fields of an object a result carries: `fields` and `full`, the same on every tool that has them."""

from collections.abc import Iterable
from typing import Annotated, Any

from pydantic import Field

from docker_mcp._actions import closest, names
from docker_mcp._output import RAW
from docker_mcp.exceptions import ToolInputError

# Given where the object has them, so a row can be told from its neighbours.
IDENTITY = ("name", "id")
# The types of the two parameters.
Fields = Annotated[
    list[str] | None,
    Field(
        description="Only these fields: names from the summary, or paths in Docker's own document, such as `Config.Env`"
    ),
]
Full = Annotated[bool, Field(description="Docker's own document instead, as `raw`")]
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


def _spelt(name: str, known: Iterable[str]) -> str | None:
    """A name as it is spelt where it is looked for, whatever case it was given in.

    Args:
        name: the name given
        known: the names there are

    Returns:
        str or None: the name itself where there is one, or the only one that differs just in case, or None
    """
    known = list(known)
    if name in known:
        return name
    same = [each for each in known if each.casefold() == name.casefold()]
    return same[0] if len(same) == 1 else None


def as_spelt(fields: Iterable[str] | None, known: Iterable[str], in_both: Iterable[str]) -> list[str] | None:
    """The fields asked for as the summary spells them, before anything is read.

    Args:
        fields: the fields asked for, in any case, or None
        known: the summary's fields
        in_both: the top-level keys of Docker's own document that differ from one of those only in case

    Returns:
        list or None: a summary's field, or else a path, for each; None when none were asked for
    """
    if fields is None:
        return None
    known, in_both, spelt = list(known), set(in_both), []
    for field in fields:
        # `State` is Docker's own and `state` the summary's, so what is spelt right for either is that one.
        found = field if field in in_both else _spelt(field, known)
        # Any other name is looked for in the document itself, in any case, so nothing here need know what Docker has.
        spelt.append(found or (field if _looks_raw(field) else field[:1].upper() + field[1:]))
    return spelt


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
            if (key := _spelt(".".join(parts[:size]), node)) is not None:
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
        if (key := _spelt(part, node)) is None:
            near = closest(part, node, cutoff=0.8)
            return ".".join([*parts[:index], near, *parts[index + 1 :]]) if near else None
        node = node[key]
    return None


def _raw_value(document: dict[str, Any], path: str, summary: Iterable[str]) -> Any:
    parts = path.split(".")
    value = _follow(document, parts)
    if value is not _MISSING:
        return value
    near = _near_miss(document, parts)
    if len(parts) == 1:
        near = closest(path, summary) or near
    if near:
        raise ToolInputError(f"`fields` has an unknown name or path: did you mean `{near}`?")
    if _spelt(parts[0], document) is None:
        raise ToolInputError(
            f"`fields` has an unknown name or path. The summary has {names(summary)}; Docker's own document has "
            f"{names(document)}."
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
        chosen[RAW] = {path: _raw_value(document, path, summary) for path in paths}
    return chosen
