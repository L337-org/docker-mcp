"""The one way a grouped tool's result reaches a client.

A tool returns plain data for one host and does nothing else with it.  This module runs it for each host asked for,
joins the answers, applies the search and the paging, says which host answered, drops what is empty, checks the
result against the shape its action declares, and writes it.  Changing the format, or no longer publishing schemas,
is a change here and in no tool.
"""

import functools
import inspect
import json
import logging
import re
import subprocess
from collections.abc import Callable
from typing import Annotated, Any, NotRequired, TypedDict, Union, cast, get_args, get_origin, get_type_hints

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import ConfigDict, Field, RootModel, TypeAdapter, ValidationError, with_config

from docker_mcp import _hosts
from docker_mcp._actions import CONTEXT, ROW_PARAMETERS, SEARCHING, Action, ToolSpec, targets, with_shared_parameters
from docker_mcp._json_text import compact_json
from docker_mcp._together import together
from docker_mcp.backend._cli import run_python
from docker_mcp.backend._results import PAGE_BUDGET_CHARS, call_identity, first_rows, next_rows, redact_for_host
from docker_mcp.exceptions import DockerMcpError

logger = logging.getLogger(__name__)

# Whether clients are sent each tool's output schema.  Results are checked against it either way.
PUBLISH_SCHEMAS = True

# Set on the callable a grouped tool is registered as, holding its `ToolSpec`.  A test walks the server and fails any
# offered tool without it, whose results would not have come through here.
WAY_OUT = "docker_mcp_way_out"

# The key a result carries a raw Docker document, or values out of one, under.  Its contents are Docker's, so they are
# left as they are: nothing empty is dropped from them.
RAW = "raw"
# Keys whose contents are left as they are for that reason.  A label is often a name alone, with an empty value.
_VERBATIM = frozenset({RAW, "labels"})
# Between lines of a search's context that were not next to each other, as grep prints it.
_GAP = "--"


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


def as_result(data: Any, *, structured: Any = None) -> CallToolResult:
    """Data as the client receives it: compact JSON in one text block, with structured content where there is any.

    Args:
        data: the result
        structured: the same result for the structured content, or None for none

    Returns:
        CallToolResult: the result to hand the SDK
    """
    return CallToolResult(content=[TextContent(type="text", text=compact_json(data))], structured_content=structured)


def as_error(message: str) -> CallToolResult:
    """A failure as the client receives it.

    Args:
        message: what failed, why, and what to do next

    Returns:
        CallToolResult: the result, with the protocol's error flag set
    """
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


# --- shapes -----------------------------------------------------------------------------------------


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


def _any_of(shapes: tuple[Any, ...]) -> Any:
    return Union[shapes]  # noqa: UP007  # pyright: ignore - a tuple known only at run time


def _per_host(spec: ToolSpec) -> Any:
    """The shape of a result with one part for each of several hosts.

    Args:
        spec: what the tool declares

    Returns:
        Any: a `TypedDict` whose `results` are the actions' own shapes
    """
    shapes = tuple(dict.fromkeys(action.result for action in spec.actions.values()))
    several = TypedDict(  # noqa: UP013 - a class cannot be named at run time
        f"{spec.name.title()}OnSeveralHosts",
        {
            "results": list[_any_of(shapes)],  # pyright: ignore[reportInvalidTypeForm]
            "unavailable": NotRequired[dict[str, str]],
        },
    )
    _forbid_unknown_keys(several, set())
    return several


def _published(spec: ToolSpec) -> Any:
    """The return annotation the SDK builds the published schema from: any one of the actions' shapes.

    Args:
        spec: what the tool declares

    Returns:
        Any: the annotation
    """
    if not PUBLISH_SCHEMAS:
        return CallToolResult
    shapes: tuple[Any, ...] = tuple(dict.fromkeys(action.result for action in spec.actions.values()))
    if spec.several_hosts:
        shapes += (_per_host(spec),)
    # Without `type: object` at its root the SDK wraps a union in {"result": ...}, and the structured content would
    # then differ from the text.
    union = type(
        f"{spec.name.title()}Result",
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


def _tidy(answer: dict[str, Any]) -> dict[str, Any]:
    """A result without null or empty values, at any depth.

    Zero and false are answers, and stay.  So does an empty list at the top: it says there are none.

    Args:
        answer: what the tool returned

    Returns:
        dict: a copy
    """
    tidied = {key: item if key == RAW else _without_empties(item) for key, item in answer.items()}
    return {key: item for key, item in tidied.items() if key == RAW or item not in (None, "", {})}


def _misfit(tool: str, exc: ValidationError) -> ToolError:
    # A bug in this server, not in the call.  Only the places are named: the values are what the client was not sent.
    places = ", ".join(
        dict.fromkeys(".".join(map(str, e["loc"])) for e in exc.errors(include_url=False, include_input=False))
    )
    logger.error("%s: the result does not have the shape its action declares, at %s", tool, places)
    return ToolError(
        f"`{tool}` read the answer, but it does not have the shape this action declares, at {places}. This is a fault "
        "in docker-mcp-server: tell the user. Another action, or `fields` naming what you need, may still work."
    )


# --- search -----------------------------------------------------------------------------------------


def _text_of(row: Any) -> str:
    if isinstance(row, dict):
        return " ".join(_text_of(value) for key, value in row.items() if key != "host")
    if isinstance(row, list):
        return " ".join(map(_text_of, row))
    return str(row)


# Matching holds Python's one lock and cannot be interrupted, so a pattern that backtracks without end would stop
# every other call too.  In a process of its own it can be stopped.
_MATCH_SECONDS = 10.0
_MATCHER = """
import json, re, sys
pattern, texts = json.load(sys.stdin.buffer)
found = re.compile(pattern, re.IGNORECASE).search
json.dump([index for index, text in enumerate(texts) if found(text)], sys.stdout)
"""


def _hits(texts: list[str], match: str, regex: bool) -> list[int]:
    if not regex:
        folded = match.casefold()
        return [index for index, text in enumerate(texts) if folded in text.casefold()]
    try:
        re.compile(match, re.IGNORECASE)
    except re.error as exc:
        raise ToolError(
            f"`match` is not a valid regular expression ({exc.msg} at position {exc.pos}): correct it, or leave out "
            "`regex` to search for it as text."
        ) from None
    try:
        return json.loads(run_python(_MATCHER, json.dumps([match, texts]).encode(), timeout=_MATCH_SECONDS))
    except subprocess.TimeoutExpired:
        raise ToolError(
            f"`match` was stopped after {_MATCH_SECONDS:.0f} seconds as a regular expression: simplify it, as a "
            "repeat inside a repeat such as `(a+)+` can take for ever, or leave out `regex`."
        ) from None


def _search(rows: list[Any], match: str, regex: bool, context: int) -> tuple[list[Any], int]:
    """The rows that match, with their neighbours when asked for.

    The rows are already redacted, so a search cannot find out whether a hidden value is there.

    Args:
        rows: the rows
        match: what to look for
        regex: whether it is a regular expression
        context: how many rows to keep either side of each match

    Returns:
        tuple: the rows to return, and how many matched
    """
    hits = _hits([_text_of(row) for row in rows], match, regex)
    if not context:
        return [rows[index] for index in hits], len(hits)
    keep = sorted({near for hit in hits for near in range(max(hit - context, 0), min(hit + context + 1, len(rows)))})
    shown: list[Any] = []
    for position, index in enumerate(keep):
        if position and index != keep[position - 1] + 1:
            shown.append(_GAP)
        shown.append(rows[index])
    return shown, len(hits)


# --- several hosts ----------------------------------------------------------------------------------


def _joined(answers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One result from several hosts': rows and names tagged with their host, and numbers added up.

    Args:
        answers: each host's result

    Returns:
        dict: the joined result
    """
    joined: dict[str, Any] = {}
    for label, answer in answers.items():
        for key, value in answer.items():
            if isinstance(value, list):
                rows = [{"host": label, **row} if isinstance(row, dict) else f"{label}: {row}" for row in value]
                joined.setdefault(key, []).extend(rows)
            elif isinstance(value, dict):
                joined.setdefault(key, {}).update({f"{label}: {name}": item for name, item in value.items()})
            else:
                joined[key] = joined.get(key, 0) + value
    return joined


# --- the way out ------------------------------------------------------------------------------------


class _WayOut:
    """One grouped tool's calls, from its checked arguments to the finished result."""

    def __init__(self, call: Callable[..., Any], spec: ToolSpec) -> None:
        """Prepare what every call needs.

        Args:
            call: the tool, already guarded, translated and redacted for the one host it is called with
            spec: what it declares
        """
        self._call = call
        self._spec = spec
        for action in spec.actions.values():
            _forbid_unknown_keys(action.result, set())
        self._adapters = {name: TypeAdapter(action.result) for name, action in spec.actions.items()}
        self._several = TypeAdapter(_per_host(spec)) if spec.several_hosts else None
        parameters = inspect.signature(call).parameters
        self._takes_host = "host" in parameters
        self._takes_searching = SEARCHING in parameters

    def __call__(self, arguments: dict[str, Any]) -> CallToolResult:
        action = self._spec.actions[arguments["action"]]
        host = arguments.pop("host", None)
        labels = targets(host) if self._takes_host else []
        shared = {name: arguments.pop(name, None) for name in (*ROW_PARAMETERS, CONTEXT)}
        if self._takes_searching:
            arguments[SEARCHING] = shared["match"] is not None
        identity = call_identity(self._spec.name, {**arguments, **shared, "host": labels})
        try:
            if action.rows and shared["cursor"] is not None:
                return self._later_page(action, arguments["action"], labels, identity, shared["cursor"])
            if len(labels) < 2:
                payload = self._read(arguments, labels[0] if labels else None, named=host is not None)
                return self._finish(arguments["action"], self._page(action, payload, shared, identity))
            return self._on_several(action, arguments, labels, shared, identity)
        except DockerMcpError as exc:
            # From paging or redacting again, which are outside the tool's own translation.
            raise ToolError(str(exc)) from None

    def _read(self, arguments: dict[str, Any], label: str | None, *, named: bool = True) -> dict[str, Any]:
        if label is None:
            return _tidy(self._call(**arguments))
        multi = _hosts.is_multi()
        # A host left out stays left out, so the guard can refuse a change that does not name one.
        answer = _tidy(self._call(**arguments, host=label if multi and named else None))
        return {"host": label, **answer} if multi else answer

    def _page(
        self, action: Action, payload: dict[str, Any], shared: dict[str, Any], identity: str, share: int = 1
    ) -> dict[str, Any]:
        key = action.rows
        if key is None or key not in payload:
            return payload
        rows = payload.pop(key)
        if shared["match"] is not None:
            payload["searched"] = len(rows)
            rows, payload["matched"] = _search(rows, shared["match"], bool(shared["regex"]), shared[CONTEXT] or 0)
        budget = PAGE_BUDGET_CHARS // share
        return first_rows(
            identity, payload, rows, name=key, limit=shared["limit"], from_end=action.newest_last, budget=budget
        )

    def _on_several(
        self, action: Action, arguments: dict[str, Any], labels: list[str], shared: dict[str, Any], identity: str
    ) -> CallToolResult:
        answers, failures = together(
            {label: functools.partial(self._read, arguments, label) for label in labels}, (ToolError,)
        )
        reasons = {label: str(exc) for label, exc in failures.items()}
        if not answers:
            raise ToolError("No host could be read. " + " ".join(f"{label}: {why}" for label, why in reasons.items()))
        if action.joins and all(action.rows in answer for answer in answers.values()):
            for answer in answers.values():
                del answer["host"]
            joined = _joined(answers)
            if reasons:
                joined.setdefault("unavailable", {}).update(reasons)
            return self._finish(arguments["action"], self._page(action, joined, shared, identity))
        results = []
        for label, answer in answers.items():
            # As if this host had been asked alone, so its cursor works in a call that names it alone.
            own = call_identity(self._spec.name, {**arguments, **shared, "host": [label]})
            results.append(self._page(action, answer, shared, own, share=len(answers)))
        payload = {"results": results, **({"unavailable": reasons} if reasons else {})}
        return self._finish(None, payload)

    def _later_page(self, action: Action, name: str, labels: list[str], identity: str, cursor: str) -> CallToolResult:
        if len(labels) > 1 and not action.joins:
            raise ToolError("Each host's result has its own `next_cursor`: pass it with `host` naming that host alone.")
        key = cast(str, action.rows)
        page = next_rows(identity, cursor, name=key)
        # Redacted when it was stored, and again now in case a value has been learnt since.
        if len(labels) > 1:
            page[key] = [redact_for_host(row, row["host"]) for row in page[key]]
            for name_, reason in page.get("unavailable", {}).items():
                page["unavailable"][name_] = redact_for_host(reason, name_.partition(": ")[0])
        else:
            page = redact_for_host(page, labels[0] if labels else None)
        return self._finish(name, page)

    def _finish(self, name: str | None, payload: dict[str, Any]) -> CallToolResult:
        adapter = cast(TypeAdapter[Any], self._several if name is None else self._adapters[name])
        try:
            adapter.validate_python(payload, strict=True)
        except ValidationError as exc:
            failure = _misfit(self._spec.name, exc)
        else:
            return as_result(payload, structured=payload if PUBLISH_SCHEMAS else None)
        # Outside the handler, so the validation error, which holds the values, is not chained to this one.
        raise failure


def way_out(call: Callable[..., Any], spec: ToolSpec) -> Callable[..., CallToolResult]:
    """Build the callable a grouped tool is registered as.

    Args:
        call: the tool, already guarded, translated and redacted for the one host it is called with
        spec: what it declares

    Returns:
        Callable: takes the advertised arguments and returns the finished result
    """
    finish = _WayOut(call, spec)

    @functools.wraps(call)
    def wrapper(**arguments: Any) -> CallToolResult:
        return finish(arguments)

    signature = with_shared_parameters(call, spec)
    setattr(wrapper, "__signature__", signature.replace(return_annotation=_published(spec)))  # noqa: B010
    setattr(wrapper, WAY_OUT, spec)
    return wrapper
