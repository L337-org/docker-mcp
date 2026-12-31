"""What a tool is made of, and the check every call's arguments pass first.

A tool covers one kind of Docker object, and each of its actions is one function marked `@action`.  The function says
everything about it once: its parameters are the ones the action accepts, those without a default are the ones it
needs, its return type is the shape of the result, and its docstring is the line describing it.  What a client is
shown, what a call is checked against and what is run are all read from there.

A tool advertises the parameters of all its actions together, and `check_arguments` refuses a call that does not fit
before anything runs.  The description lists what each action takes.  A schema that branches on the action would say
so too, but at the top level some clients show the model an empty one, and inside a parameter of its own it repeats
what the actions share.

A refusal names what is accepted, so a wrong guess costs one retry.  It never repeats a value, which may be a
credential put in the wrong place.
"""

import difflib
import inspect
import re
import textwrap
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from types import NoneType, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel, Field, ValidationError

from docker_mcp import _hosts
from docker_mcp._jobs import Job
from docker_mcp._operations import OPERATIONS, Effect
from docker_mcp.exceptions import ToolInputError

ALL_HOSTS = "*"
HOST = "host"

# The parameters shared code handles for every action that returns rows, so none declares them.  Explained once in
# the server's instructions, hence the few words here.  An action whose reading depends on one also takes it.
Match = Annotated[str | None, Field(description="Only rows or lines containing this, ignoring case")]
Regex = Annotated[bool, Field(description="Read `match` as a regular expression")]
CONTEXT = "context"
ROW_PARAMETERS: dict[str, inspect.Parameter] = {
    name: inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=annotation)
    for name, default, annotation in (
        ("match", None, Match),
        ("regex", False, Regex),
        ("limit", None, Annotated[int | None, Field(ge=1, description="Most rows or lines to return")]),
        ("cursor", None, Annotated[str | None, Field(description="`next_cursor` of the previous page")]),
        (CONTEXT, 0, Annotated[int, Field(ge=0, description="Lines to show either side of each match")]),
    )
}

# Means the same on every list: how many in each state instead of rows, so nothing that chooses or shapes rows goes
# with it.
COUNT = "count"
_OF_ROWS = frozenset({*ROW_PARAMETERS, "fields", "full"})

# A name is the caller's text too, so what an error repeats of it is bounded.
_NAME_CHARS = 64  # a full Docker ID


@dataclass(frozen=True)
class Action:
    """One action of a tool.  Made with `@action`.

    Attributes:
        run: the function that does it, for one host.
        rows: the result's key holding its rows, which `match`, `regex`, `limit` and `cursor` then act on.
        in_time_order: the rows run oldest to newest, so the first page is the last of them, a cursor gives earlier
            ones, and `context` applies.
        text: the rows are lines from the start of a file, so `context` applies to them too.
        largest_first: what to put the rows in order of, largest first, once those of every host are together.
        none_matched: what else to give, from all the rows, when `match` finds none of them.
        waits: it can take long but only waits for something, so changes nothing and is not worth a reference.
        follows: the parameter holding the reference of the job it waits for, whose outcome it then gives.
    """

    run: Callable[..., Any]
    rows: str | None = None
    in_time_order: bool = False
    text: bool = False
    largest_first: Callable[[dict[str, Any]], float] | None = None
    none_matched: Callable[[list[Any]], dict[str, Any]] | None = None
    waits: bool = False
    follows: str | None = None

    @cached_property
    def _parameters(self) -> dict[str, inspect.Parameter]:
        return dict(inspect.signature(self.run).parameters)

    @cached_property
    def takes_job(self) -> str | None:  # noqa: DOC201 - an attribute
        """The parameter that is its own `Job`, which one that can take long has, or None."""
        found = (
            name for name, each in self._parameters.items() if Job in (each.annotation, *get_args(each.annotation))
        )
        return next(found, None)

    @cached_property
    def takes(self) -> dict[str, inspect.Parameter]:  # noqa: DOC201 - an attribute
        """What the function takes, by name, without its `Job`, which no client gives."""
        return {name: parameter for name, parameter in self._parameters.items() if name != self.takes_job}

    @cached_property
    def needs(self) -> frozenset[str]:  # noqa: DOC201 - an attribute
        """The parameters it cannot do without."""
        return frozenset(name for name, parameter in self.takes.items() if parameter.default is parameter.empty)

    @cached_property
    def accepts(self) -> frozenset[str]:  # noqa: DOC201 - an attribute
        """Every parameter a call to it can give, besides `action` and `host`."""
        lines = self.in_time_order or self.text
        shared = {name for name in ROW_PARAMETERS if self.rows and (name != CONTEXT or lines)}
        return frozenset(self.takes) - {HOST} | shared

    @property
    def usage(self) -> str:  # noqa: DOC201 - an attribute
        """Its parameters as the tool's description lists them, those it needs first."""
        order = [name for name in (*self.takes, *ROW_PARAMETERS) if name in self.accepts]
        needed = [name for name in order if name in self.needs]
        others = [name for name in dict.fromkeys(order) if name not in self.needs]
        parts = [f"{verb} {', '.join(some)}" for verb, some in (("needs", needed), ("takes", others)) if some]
        return f"{'; '.join(parts).capitalize()}." if parts else "Takes nothing else."

    @cached_property
    def result(self) -> Any:  # noqa: DOC201 - an attribute
        """The shape of its result, which it is checked against and published as."""
        return get_type_hints(self.run, include_extras=True)["return"]


def action(
    *,
    rows: str | None = None,
    in_time_order: bool = False,
    text: bool = False,
    largest_first: Callable[[dict[str, Any]], float] | None = None,
    none_matched: Callable[[list[Any]], dict[str, Any]] | None = None,
    waits: bool = False,
    follows: str | None = None,
) -> Callable[[Callable[..., Any]], Action]:
    """Make a function an action of a tool.

    One that takes a `Job` can take long: if it does, its call gives a task or a reference instead of holding the
    client up.  It says what it is doing with `Job.about`, and ends when `Job.stopping` is set.

    Args:
        rows: the result's key holding its rows, for one that returns a list of things
        in_time_order: its rows run oldest to newest, as a log's lines do
        text: its rows are the lines of a file, in order
        largest_first: gives the figure in a row that puts the rows in order, largest first
        none_matched: gives what else the result has when `match` finds none of the rows
        waits: it takes a `Job` but only waits for something
        follows: the parameter holding the reference of a job it waits for

    Returns:
        Callable: a decorator turning the function into an `Action`
    """
    return lambda run: Action(run, rows, in_time_order, text, largest_first, none_matched, waits, follows)


def _optional(parameter: inspect.Parameter) -> inspect.Parameter:
    # Needed by some actions and not others, so the tool itself cannot require it.
    annotation = parameter.annotation
    if get_origin(annotation) is Annotated:
        kind, *notes = get_args(annotation)
        annotation = Annotated[kind | None, *notes]
    else:
        annotation = annotation | None
    return parameter.replace(annotation=annotation, default=None)


def _kind(annotation: Any) -> Any:
    """What a parameter holds, whether or not it can be left out.

    Args:
        annotation: its annotation

    Returns:
        Any: the annotation without `None`
    """
    if get_origin(annotation) not in (Union, UnionType):
        return annotation
    kept = tuple(part for part in get_args(annotation) if part is not NoneType)
    return Union[kept]  # noqa: UP007  # pyright: ignore - known only at run time


def _same_meaning(one: inspect.Parameter, other: inspect.Parameter) -> bool:
    if _kind(one.annotation) != _kind(other.annotation):
        return False
    # One action may need what another can do without, whose default is then None: the one the tool advertises.
    either = (one.default, other.default)
    return one.default == other.default or either in ((one.empty, None), (None, one.empty))


def _one_of(names: Iterable[str]) -> Any:
    choice: Any = Literal[tuple(names)]  # pyright: ignore - known only at run time
    # What a rating of the definition counts is how many parameters say something.
    return Annotated[choice, Field(description="One of those listed above")]


@dataclass(frozen=True)
class Tool:
    """A tool: the actions on one kind of object that a client allows or refuses together.

    Attributes:
        name: its name: the object's, with `_write` after it for a tool that changes things.
        title: what a person asked to allow it is shown, in clients that show one.
        about: what it is for, before the line on each action.
        actions: its actions, by name.
        target: the parameter naming the object acted on, for errors.
        not_found: what to do when Docker has no such object, added to that error.
        to_change: for a tool that only reads, which to use to change something; a read-only server leaves it out.
        without: for each domain it names the tools of, what in its description does, and what to say if that is off.
    """

    name: str
    title: str
    about: str
    actions: Mapping[str, Action]
    target: str = ""
    not_found: str = ""
    to_change: str = ""
    without: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def operation(self, name: str) -> str:
        """The name `docker_mcp/_operations.py` has an action's rules under.

        Args:
            name: the action

        Returns:
            str: the operation
        """
        return f"{self.name.removesuffix('_write')}_{name}"

    @cached_property
    def effect(self) -> Effect:  # noqa: DOC201 - an attribute
        """The most that any of its actions does to state."""
        effects = {OPERATIONS[self.operation(name)] for name in self.actions}
        return next(effect for effect in (Effect.DESTRUCTIVE, Effect.MUTATING, Effect.READ_ONLY) if effect in effects)

    @cached_property
    def takes_host(self) -> bool:  # noqa: DOC201 - an attribute
        """Whether its actions reach a Docker host, and so can be told which."""
        return any(HOST in action.takes for action in self.actions.values())

    @cached_property
    def several_hosts(self) -> bool:  # noqa: DOC201 - an attribute
        """Whether one call can cover several hosts, which only one that changes nothing and takes no time may."""
        quick = all(action.takes_job is None for action in self.actions.values())
        return self.takes_host and quick and self.effect is Effect.READ_ONLY

    def joins(self, name: str) -> bool:
        """Whether an action's rows from several hosts make one list, as those about no one object do.

        Not rows in time order, which one host after another would put out of order.  Everything else in its result is
        joined too, so must be a number, a list or a dict.

        Args:
            name: the action

        Returns:
            bool: False when each host's result is given apart
        """
        action = self.actions[name]
        rows = action.rows is not None and not action.in_time_order
        return self.several_hosts and rows and self.target not in action.needs

    @cached_property
    def description(self) -> str:  # noqa: DOC201 - an attribute
        """What a client is told about it."""
        lines = [
            # One whose name says it all has no docstring.
            f"- {name}: {textwrap.indent(said, '  ').strip()}\n  {action.usage}"
            if (said := inspect.getdoc(action.run))
            else f"- {name}.  {action.usage}"
            for name, action in self.actions.items()
        ]
        return "\n".join([f"{self.about}  {self.to_change}".rstrip(), "", *lines])

    def described(self, off: Collection[str]) -> str:
        """Its description, for a server with some domains off.

        Args:
            off: the domains

        Returns:
            str: the description, which names no tool of theirs
        """
        said = self.description
        for domain in self.without.keys() & set(off):
            for words, instead in self.without[domain].items():
                said = said.replace(words, instead)
        return said

    @cached_property
    def signature(self) -> inspect.Signature:  # noqa: DOC201 - an attribute
        """The parameters a client is shown: those of every action, `action` first and `host` last.

        Raises:
            TypeError: two actions give one parameter different meanings
        """
        keyword = inspect.Parameter.KEYWORD_ONLY
        merged: dict[str, inspect.Parameter] = {}
        for name, act in sorted(self.actions.items(), key=lambda item: self.target not in item[1].needs):
            for key, parameter in act.takes.items():
                own = parameter.replace(kind=keyword)
                if key != HOST and not _same_meaning(merged.setdefault(key, own), own):
                    raise TypeError(f"{self.name}: `{key}` does not mean the same to `{name}` as to an earlier action")
        for key, parameter in merged.items():
            if any(key in act.needs for act in self.actions.values()) and not all(
                key in act.needs for act in self.actions.values()
            ):
                merged[key] = _optional(parameter)
        for key, shared in ROW_PARAMETERS.items():
            if any(act.rows and key in act.accepts for act in self.actions.values()):
                if merged.setdefault(key, shared) != shared:
                    raise TypeError(f"{self.name}: `{key}` does not mean what it does on every other tool")
        first = inspect.Parameter("action", keyword, annotation=_one_of(self.actions))
        host = str | list[str] | None if self.several_hosts else str | None
        last = [inspect.Parameter(HOST, keyword, default=None, annotation=host)] if self.takes_host else []
        return inspect.Signature([first, *merged.values(), *last])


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


def _refuse_elsewhere(tool: Tool, name: object, others: Iterable[Tool]) -> None:
    # Checked before the arguments, as those it was given fit the action and not this tool.
    if not isinstance(name, str) or name in tool.actions:
        return
    name = name.lower()
    for other in others:
        if other.name.removesuffix("_write") == tool.name.removesuffix("_write") and name in other.actions:
            raise ToolInputError(f'action "{name}" is one of `{other.name}`, not of `{tool.name}`. Nothing was run.')


def _refuse_unknown(tool: str, arguments: Iterable[str], accepted: list[str]) -> None:
    for name in arguments:
        if name in accepted:
            continue
        near = closest(name, accepted)
        hint = f"did you mean `{near}`?" if near else f"it accepts {names(accepted)}."
        raise ToolInputError(f"`{tool}` has no argument {shown(name)}: {hint} Nothing was run.")


def _describe(error: Any, others: Collection[Any]) -> str:
    # `msg` states the rule and never the value; a list position is part of the place, not a value.
    places = [part for part in error["loc"] if isinstance(part, int) or re.fullmatch(r"[a-z][a-z0-9_]*", part)]
    where = ".".join(map(str, places))
    if error["type"] == "missing":
        return f"`{where}` is required"
    if error["type"] == "literal_error":
        expected = error["ctx"]["expected"].replace(" or ", ", ")
        # `others` are those with something else wrong, so for them a name is only one of the ways to be right.
        return f"or it can be {expected}" if error["loc"][0] in others else f"`{where}` must be one of {expected}"
    return f"`{where}`: {error['msg'][:1].lower()}{error['msg'][1:]}"


def _refuse_invalid(tool: str, model: type[BaseModel], arguments: dict[str, Any]) -> None:
    try:
        model.model_validate(arguments)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        # Where one of several names was expected, that the value is not a list of them either says nothing more.
        named = {error["loc"][0] for error in errors if error["type"] == "literal_error"}
        errors = [error for error in errors if error["type"] != "list_type" or error["loc"][0] not in named]
        others = {error["loc"][0] for error in errors if error["type"] != "literal_error"}
        problems = list(dict.fromkeys(_describe(error, others) for error in errors))
    else:
        return
    # Outside the handler, so the validation error, which holds the values, is not chained to this one.
    raise ToolInputError(f"`{tool}` was not run: {'; '.join(problems)}.")


def _refuse_for_action(tool: Tool, model: type[BaseModel], arguments: Mapping[str, Any]) -> None:
    name = arguments["action"]
    action = tool.actions[name]
    # A client may fill in every default, so only a value that differs from it counts as given.
    given = {
        key
        for key, value in arguments.items()
        if value not in (None, "") and value != model.model_fields[key].get_default()
    }
    for key in sorted(given - action.accepts - {"action", HOST}):
        users = [other for other, candidate in tool.actions.items() if key in candidate.accepts]
        accepted = names(sorted(action.accepts)) or "no other argument"
        raise ToolInputError(
            f'`{key}` does not apply to action "{name}", only to {", ".join(users)}; "{name}" accepts '
            f"{accepted}. Nothing was run."
        )
    if COUNT in given and (unused := given & _OF_ROWS):
        raise ToolInputError(f"`{COUNT}` gives no rows, so leave out {names(sorted(unused))}. Nothing was run.")
    if action.rows and tool.target in given - action.needs and (unused := given & ROW_PARAMETERS.keys()):
        raise ToolInputError(
            f'action "{name}" gives no rows for one `{tool.target}`, so leave out {names(sorted(unused))}, or '
            f"`{tool.target}` for all of them. Nothing was run."
        )
    for key in sorted(action.needs - given - {HOST}):
        raise ToolInputError(f'action "{name}" needs `{key}`. Nothing was run.')


def _refuse_hosts(tool: Tool, name: str, host: str | list[str] | None) -> None:
    if host is None:
        return
    if tool.takes_host and HOST not in tool.actions[name].takes:
        raise ToolInputError(f'action "{name}" covers every host, so leave out `{HOST}`. Nothing was run.')
    if not _hosts.is_multi():
        raise ToolInputError("Only one host is configured, so omit `host`. Nothing was run.")
    asked = host if isinstance(host, list) else [host]
    known = _hosts.labels()
    if not asked or any(label != ALL_HOSTS and label not in known for label in asked):
        raise ToolInputError(f"`host` must be one of the configured hosts: {names(known)}. Nothing was run.")
    if not tool.several_hosts and (ALL_HOSTS in asked or len(set(asked)) > 1):
        raise ToolInputError(f"`{tool.name}` acts on one host at a time: name one of {names(known)}. Nothing was run.")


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


def without_nulls(model: type[BaseModel], arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments a call gives, leaving out each that is null and need not be given.

    Some clients send every parameter a tool has, with null for those the model did not use.

    Args:
        model: the SDK's model of the tool's arguments
        arguments: the call's arguments, by name

    Returns:
        dict: those given; a null for a name the tool does not have, or for one it needs, stays to be refused
    """
    optional = {name for name, field in model.model_fields.items() if not field.is_required()}
    return {name: value for name, value in arguments.items() if value is not None or name not in optional}


def _choices(annotation: Any) -> set[str]:
    # The words a parameter offers, wherever in its annotation they are.
    if get_origin(annotation) is Literal:
        return {choice for choice in get_args(annotation) if isinstance(choice, str)}
    return {choice for part in get_args(annotation) for choice in _choices(part)}


def as_offered(model: type[BaseModel], arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments a call gives, with each word that is one of a choice spelt as the choice has it.

    Args:
        model: the SDK's model of the tool's arguments
        arguments: the call's arguments, by name

    Returns:
        dict: the same, but for the case of those; a word that is no choice stays to be refused
    """
    spelt = {}
    for name, value in arguments.items():
        field = model.model_fields.get(name)
        choices = _hosts.labels() if name == HOST else _choices(field.annotation) if field else ()
        if choices and isinstance(value, str | list):
            words = [_in_its_case(word, choices) for word in (value if isinstance(value, list) else [value])]
            value = words if isinstance(value, list) else words[0]
        spelt[name] = value
    return spelt


def _in_its_case(word: Any, choices: Collection[str]) -> Any:
    if not isinstance(word, str) or word in choices:
        return word
    same = [choice for choice in choices if choice.casefold() == word.casefold()]
    return same[0] if len(same) == 1 else word


def check_arguments(  # noqa: DOC502 - raised by the helpers
    tool: Tool, model: type[BaseModel], arguments: dict[str, Any], others: Iterable[Tool] = ()
) -> None:
    """Refuse a call whose arguments do not fit, naming what does.

    Args:
        tool: the tool called
        model: the SDK's model of its arguments
        arguments: the call's arguments, by name
        others: the tools this server offers, one of which may have the action asked for

    Raises:
        ToolInputError: the action is another tool's, or an argument is unknown, invalid, missing or does not apply
            to it
    """
    # With one host there is no choice to offer, so `host` is not suggested.
    accepted = [name for name in model.model_fields if name != HOST or _hosts.is_multi()]
    given = [name for name in arguments if name != HOST or not tool.takes_host]
    _refuse_elsewhere(tool, arguments.get("action"), others)
    _refuse_unknown(tool.name, given, accepted)
    _refuse_invalid(tool.name, model, arguments)
    _refuse_for_action(tool, model, arguments)
    _refuse_hosts(tool, arguments["action"], arguments.get(HOST))
