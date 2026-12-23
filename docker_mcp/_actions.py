"""What a grouped tool declares about its actions, and the check every call's arguments pass first.

A tool's actions differ in what they return and which parameters they take, and JSON Schema can say neither
without a form some clients show the model as empty.  So a tool declares its actions as `Action`s, and shared
code does the rest: `check_arguments` here refuses a call that does not fit before anything runs, and
`docker_mcp/_output.py` holds each result to its action's shape.

A refusal names what is accepted, so a wrong guess costs one retry.  It never repeats a value, which may be a
credential put in the wrong place.
"""

import difflib
import inspect
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, Field, ValidationError

from docker_mcp import _hosts
from docker_mcp.exceptions import ToolInputError

ALL_HOSTS = "*"

# The parameters shared code handles for every action that returns rows, so no tool declares or reads them.
# Explained once in the server's instructions, hence the few words here.
ROW_PARAMETERS: dict[str, Any] = {
    "match": Annotated[str | None, Field(description="Only rows or lines containing this, ignoring case")],
    "regex": Annotated[bool, Field(description="Read `match` as a regular expression")],
    "limit": Annotated[int | None, Field(ge=1, description="Most rows or lines to return")],
    "cursor": Annotated[str | None, Field(description="`next_cursor` of the previous page")],
}
# With them for an action whose rows have neighbours worth seeing, such as log lines.
CONTEXT = "context"
_SHARED: dict[str, Any] = ROW_PARAMETERS | {
    CONTEXT: Annotated[int, Field(ge=0, description="Lines to show either side of each match")]
}
_SHARED_DEFAULTS: dict[str, Any] = {"match": None, "regex": False, "limit": None, "cursor": None, CONTEXT: 0}
# A tool that must read more when its rows will be searched takes this; it is never advertised.
SEARCHING = "searching"

# What chooses or shapes rows, whoever handles it.
_OF_ROWS = frozenset({*_SHARED, "fields", "full"})

# A name is the caller's text too, so what an error repeats of it is bounded.
_NAME_CHARS = 64  # a full Docker ID


@dataclass(frozen=True)
class Action:
    """One action of a grouped tool.

    Attributes:
        result: the `TypedDict` its result is checked against and published as.
        takes: the parameters it accepts, besides `action`, `host` and those `rows` brings.
        needs: those of them it cannot do without.
        rows: the result's key holding its rows, which `match`, `regex`, `limit` and `cursor` then act on.
        newest_last: the rows run oldest to newest, so the first page is the last rows and a cursor gives earlier ones.
        joins: rows from several hosts make one list; otherwise each host's result is given apart.  Everything else
            in the result is joined too, so it must be a number, a list or a dict.
        context: `context` applies, as the rows have neighbours worth seeing.
        instead: a parameter that asks for something other than rows, so none that choose or shape rows go with it.
    """

    result: type
    takes: frozenset[str] = frozenset()
    needs: frozenset[str] = frozenset()
    rows: str | None = None
    newest_last: bool = False
    joins: bool = False
    context: bool = False
    instead: str | None = None

    @property
    def accepts(self) -> frozenset[str]:
        """Every parameter the action accepts, besides `action` and `host`."""
        shared = {*(ROW_PARAMETERS if self.rows else ()), *([CONTEXT] if self.context else ())}
        return self.takes | self.needs | shared


@dataclass(frozen=True)
class ToolSpec:
    """What a grouped tool declares.

    Attributes:
        name: the tool's name.
        actions: its actions, by name.
        target: the parameter naming the object acted on, for errors.
        not_found: what to do when Docker has no such object, added to that error.
        several_hosts: `host` can name several, which only a tool that changes nothing should allow.
    """

    name: str
    actions: Mapping[str, Action]
    target: str = ""
    not_found: str = ""
    several_hosts: bool = False


def with_shared_parameters(func: Callable[..., Any], spec: ToolSpec) -> inspect.Signature:
    """The signature a grouped tool is advertised with: its own parameters plus the shared ones its actions use.

    Args:
        func: the tool function
        spec: what it declares

    Returns:
        inspect.Signature: the signature, `host` last
    """
    signature = inspect.signature(func)
    parameters = dict(signature.parameters)
    parameters.pop(SEARCHING, None)
    host = parameters.pop("host", None)
    used = frozenset().union(*(action.accepts for action in spec.actions.values()))
    keyword = inspect.Parameter.KEYWORD_ONLY
    for name, annotation in _SHARED.items():
        if name in used:
            parameters[name] = inspect.Parameter(name, keyword, default=_SHARED_DEFAULTS[name], annotation=annotation)
    if host is not None:
        annotation = str | list[str] | None if spec.several_hosts else str | None
        parameters["host"] = inspect.Parameter("host", keyword, default=None, annotation=annotation)
    return signature.replace(parameters=[parameter.replace(kind=keyword) for parameter in parameters.values()])


def closest(word: str, accepted: Iterable[str], cutoff: float = 0.6) -> str | None:
    """The accepted name most like a word, for a refusal to suggest.

    Args:
        word: what was given
        accepted: the names it could have been
        cutoff: how alike they must be, from 0 to 1

    Returns:
        str or None: the closest, or None when none is close
    """
    by_folded = {name.casefold(): name for name in accepted}
    found = difflib.get_close_matches(word.casefold(), by_folded, n=1, cutoff=cutoff)
    return by_folded[found[0]] if found else None


def names(accepted: Iterable[str]) -> str:
    """Accepted names as a list for an error.

    Args:
        accepted: the names, in the order to show

    Returns:
        str: the names in backticks, joined by commas
    """
    return ", ".join(f"`{name}`" for name in accepted)


def shown(name: str) -> str:
    """A caller's own name for something, as an error repeats it.

    Args:
        name: the name

    Returns:
        str: it in quotes, cut when it is longer than any name should be
    """
    return repr(name if len(name) <= _NAME_CHARS else name[:_NAME_CHARS] + "...")


def _refuse_unknown(tool: str, arguments: Mapping[str, Any], accepted: list[str]) -> None:
    for name in arguments:
        if name in accepted:
            continue
        near = closest(name, accepted)
        hint = f"did you mean `{near}`?" if near else f"it accepts {names(accepted)}."
        raise ToolInputError(f"`{tool}` has no argument {shown(name)}: {hint} Nothing was run.")


def _describe(error: Any) -> str:
    # `msg` states the rule and never the value; a list position is part of the place, not a value.
    where = ".".join(str(part) for part in error["loc"] if isinstance(part, int) or re.fullmatch(r"[a-z_]+", part))
    if error["type"] == "missing":
        return f"`{where}` is required"
    if error["type"] == "literal_error":
        return f"`{where}` must be one of {error['ctx']['expected'].replace(' or ', ', ')}"
    return f"`{where}`: {error['msg'][:1].lower()}{error['msg'][1:]}"


def _refuse_invalid(tool: str, model: type[BaseModel], arguments: dict[str, Any]) -> None:
    try:
        model.model_validate(arguments)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        # Where one of several names was expected, that the value is not a list of them either says nothing more.
        named = {error["loc"][0] for error in errors if error["type"] == "literal_error"}
        errors = [error for error in errors if error["type"] == "literal_error" or error["loc"][0] not in named]
        problems = list(dict.fromkeys(map(_describe, errors)))
    else:
        return
    # Outside the handler, so the validation error, which holds the values, is not chained to this one.
    raise ToolInputError(f"`{tool}` was not run: {'; '.join(problems)}.")


def _refuse_for_action(spec: ToolSpec, model: type[BaseModel], arguments: Mapping[str, Any]) -> None:
    name = arguments["action"]
    action = spec.actions[name]
    # A client may fill in every default, so only a value that differs from it counts as given.
    given = {
        key
        for key, value in arguments.items()
        if value not in (None, "") and value != model.model_fields[key].get_default()
    }
    for key in sorted(given - action.accepts - {"action", "host"}):
        users = [other for other, candidate in spec.actions.items() if key in candidate.accepts]
        accepted = names(sorted(action.accepts)) or "no other argument"
        raise ToolInputError(
            f'`{key}` does not apply to action "{name}", only to {", ".join(users)}; "{name}" accepts '
            f"{accepted}. Nothing was run."
        )
    if action.instead in given and (unused := given & _OF_ROWS):
        raise ToolInputError(
            f"`{action.instead}` gives no rows, so leave out {names(sorted(unused))}. Nothing was run."
        )
    for key in sorted(action.needs - given):
        raise ToolInputError(f'action "{name}" needs `{key}`. Nothing was run.')


def _refuse_hosts(spec: ToolSpec, arguments: Mapping[str, Any]) -> None:
    host = arguments.get("host")
    if host is None:
        return
    asked = host if isinstance(host, list) else [host]
    known = _hosts.labels() if _hosts.is_multi() else []
    if not known:
        raise ToolInputError("Only one host is configured, so omit `host`. Nothing was run.")
    if not asked or any(label != ALL_HOSTS and label not in known for label in asked):
        raise ToolInputError(f"`host` must be one of the configured hosts: {names(known)}. Nothing was run.")
    if not spec.several_hosts and (ALL_HOSTS in asked or len(set(asked)) > 1):
        raise ToolInputError(f"`{spec.name}` acts on one host at a time: name one of {names(known)}. Nothing was run.")


def targets(host: str | list[str] | None) -> list[str]:
    """The host labels a call reads.

    Args:
        host: the call's `host` argument: a label, several, `*` for all, or None for the default

    Returns:
        list: the labels, each once, in the order asked for
    """
    if host is None:
        return [_hosts.default().label]
    asked = host if isinstance(host, list) else [host]
    return list(dict.fromkeys(_hosts.labels() if ALL_HOSTS in asked else asked))


def check_arguments(  # noqa: DOC502 - raised by the helpers
    tool: str, spec: ToolSpec | None, model: type[BaseModel], arguments: dict[str, Any], hidden: frozenset[str]
) -> None:
    """Refuse a call whose arguments do not fit, naming what does.

    Args:
        tool: the tool's name
        spec: what a grouped tool declares, or None for a tool without actions
        model: the SDK's model of the tool's arguments
        arguments: the call's arguments, by name
        hidden: parameters not advertised, which are left out of what is suggested

    Raises:
        ToolInputError: an argument is unknown, invalid, missing or does not apply to the action
    """
    accepted = [name for name in model.model_fields if name not in hidden]
    _refuse_unknown(tool, {k: v for k, v in arguments.items() if k not in hidden}, accepted)
    _refuse_invalid(tool, model, arguments)
    if spec is not None:
        _refuse_for_action(spec, model, arguments)
        _refuse_hosts(spec, arguments)
