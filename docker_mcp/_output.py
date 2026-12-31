"""The one way a result reaches a client: its shape, its schema and its form.

A tool returns plain data and does nothing else with it.  Here its empty values are dropped, it is checked against
the shape its action's function declares, and it is written.  Changing the format, or no longer publishing schemas,
is a change here and in no tool.  `docker_mcp/_call.py` is what sends every result through.
"""

import logging
from typing import Annotated, Any, NotRequired, TypedDict, Union, get_args, get_origin, get_type_hints

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import ConfigDict, Field, RootModel, TypeAdapter, ValidationError, with_config

from docker_mcp._actions import Action, Tool
from docker_mcp._json_text import compact_json

logger = logging.getLogger(__name__)

# Whether clients are sent each tool's output schema.  Results are checked against it either way.
PUBLISH_SCHEMAS = True

# The key a result carries a raw Docker document, or values out of one, under.  Its contents are Docker's, so they are
# left as they are: nothing empty is dropped from them.
RAW = "raw"
# Keys whose contents are left as they are for that reason.  A label is often a name alone, with an empty value.
_VERBATIM = frozenset({RAW, "labels"})


class Result(TypedDict):  # noqa: DOC601,DOC603
    """What any grouped tool's result can carry; each action's shape extends it."""

    host: NotRequired[Annotated[str, Field(description="The host it came from, when several are configured")]]
    unavailable: NotRequired[Annotated[dict[str, str], Field(description="What could not be read, and why")]]


class Rows(Result):  # noqa: DOC601,DOC603
    """What a result made of rows can also carry."""

    total: NotRequired[Annotated[int, Field(description="How many there are, when this is not all of them")]]
    next_cursor: NotRequired[Annotated[str, Field(description="Pass as `cursor` for the next page")]]
    searched: NotRequired[Annotated[int, Field(description="How many `match` was tried on")]]
    matched: NotRequired[Annotated[int, Field(description="How many matched")]]


class Output(Rows):  # noqa: DOC601,DOC603
    """What a command wrote."""

    lines: NotRequired[list[str]]
    log: NotRequired[Annotated[str, Field(description="Present when some is left out here: the `file` with it all")]]


class StillRunning(Result):  # noqa: DOC601,DOC603
    """What any action that is taking long gives instead of its outcome."""

    job: Annotated[str, Field(description="Its reference")]
    status: str
    lines: NotRequired[Annotated[list[str], Field(description="The last it has written")]]


def as_result(data: dict[str, Any]) -> CallToolResult:
    """A result as the client receives it: compact JSON in one text block, and the same as structured content.

    Args:
        data: the result

    Returns:
        CallToolResult: the result to hand the SDK
    """
    return CallToolResult(
        content=[TextContent(type="text", text=compact_json(data))],
        structured_content=data if PUBLISH_SCHEMAS else None,
    )


def as_error(message: str) -> CallToolResult:
    """A failure as the client receives it.

    Args:
        message: what failed, why, and what to do next

    Returns:
        CallToolResult: the result, with the protocol's error flag set
    """
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _forbid_unknown_keys(shape: Any, seen: set[Any]) -> None:
    # pydantic ignores a key a TypedDict does not declare, so a misspelt one would reach the client unchecked.
    if get_origin(shape) is not None:
        for part in get_args(shape):
            _forbid_unknown_keys(part, seen)
    elif isinstance(shape, type) and hasattr(shape, "__required_keys__") and shape not in seen:
        seen.add(shape)
        with_config(ConfigDict(extra="forbid"))(shape)
        for part in get_type_hints(shape, include_extras=True).values():
            _forbid_unknown_keys(part, seen)


def _checked(shape: Any) -> TypeAdapter[Any]:
    _forbid_unknown_keys(shape, set())
    return TypeAdapter(shape)


def _shape_of(action: Action) -> Any:
    # One that only waits says itself what it gives when that is not over.
    return action.result | StillRunning if action.takes_job and not action.waits else action.result


def _any_of(shapes: tuple[Any, ...]) -> Any:
    return Union[shapes]  # noqa: UP007  # pyright: ignore - a tuple known only at run time


def _on_several_hosts(tool: Tool) -> Any:
    """The shape of a result with one part for each of several hosts.

    Args:
        tool: the tool

    Returns:
        Any: a `TypedDict` whose `results` are the actions' own shapes
    """
    shapes = tuple(dict.fromkeys(action.result for action in tool.actions.values()))
    several = TypedDict(  # noqa: UP013 - a class cannot be named at run time
        f"{tool.name.title()}OnSeveralHosts",
        {
            "results": list[_any_of(shapes)],  # pyright: ignore[reportInvalidTypeForm]
            "unavailable": NotRequired[dict[str, str]],
        },
    )
    _forbid_unknown_keys(several, set())
    return several


def published(tool: Tool) -> Any:
    """The return annotation the SDK builds the published schema from: any one of the actions' shapes.

    Args:
        tool: the tool

    Returns:
        Any: the annotation
    """
    if not PUBLISH_SCHEMAS:
        return CallToolResult
    shapes: tuple[Any, ...] = tuple(dict.fromkeys(map(_shape_of, tool.actions.values())))
    if tool.several_hosts:
        shapes += (_on_several_hosts(tool),)
    # Without `type: object` at its root the SDK wraps a union in {"result": ...}, and the structured content would
    # then differ from the text.
    union = type(
        f"{tool.name.title()}Result",
        (RootModel[_any_of(shapes)],),
        {"model_config": ConfigDict(json_schema_extra={"type": "object"}), "__module__": __name__},
    )
    return Annotated[CallToolResult, union]


def _without_empties(value: Any) -> Any:
    if isinstance(value, dict):
        kept = {key: item if key in _VERBATIM else _without_empties(item) for key, item in value.items()}
        return {key: item for key, item in kept.items() if key == RAW or item not in (None, "", [], {})}
    if isinstance(value, list):
        return [item for item in map(_without_empties, value) if item not in (None, [], {})]
    return value


def tidy(answer: dict[str, Any]) -> dict[str, Any]:
    """A result without null or empty values, at any depth.

    Zero and false are answers, and stay.  So does an empty list at the top: it says there are none.

    Args:
        answer: what the tool returned

    Returns:
        dict: a copy
    """
    tidied = {key: item if key in _VERBATIM else _without_empties(item) for key, item in answer.items()}
    return {key: item for key, item in tidied.items() if key == RAW or item not in (None, "", {})}


class Shapes:
    """The shapes of one tool's results, for checking each against."""

    def __init__(self, tool: Tool) -> None:
        """Read them from its actions.

        Args:
            tool: the tool
        """
        self._tool = tool.name
        self._of_action = {name: _checked(_shape_of(action)) for name, action in tool.actions.items()}
        self._of_several = _checked(_on_several_hosts(tool)) if tool.several_hosts else None

    def finish(self, action: str | None, payload: dict[str, Any]) -> CallToolResult:
        """Check a result and write it.

        Args:
            action: the action whose result it is, or None for one with a part for each of several hosts
            payload: the result

        Returns:
            CallToolResult: what the client receives

        Raises:
            ToolError: it does not have the shape declared, which is a fault in this server
        """
        shape = self._of_several if action is None else self._of_action[action]
        assert shape is not None  # noqa: S101 - only a tool that takes several hosts gets here without an action
        try:
            shape.validate_python(payload, strict=True)
        except ValidationError as exc:
            # Only the places are named: the values are what the client was not sent.
            found = exc.errors(include_url=False, include_input=False)
            places = ", ".join(dict.fromkeys(".".join(map(str, error["loc"])) for error in found))
        else:
            return as_result(payload)
        logger.error("%s: the result does not have the shape its action declares, at %s", self._tool, places)
        raise ToolError(
            f"`{self._tool}` read the answer, but it does not have the shape this action declares, at {places}. This "
            "is a fault in docker-mcp-server: tell the user. Another action, or `fields` naming what you need, may "
            "still work."
        )
