"""Checking a call's arguments before anything runs, through the `container` tool as a client calls it."""

from typing import Annotated, Literal

import pytest
from pydantic import Field, create_model

from docker_mcp import _actions, server
from docker_mcp._actions import Match, Tool, action, check_arguments
from docker_mcp._output import Result, Rows
from docker_mcp.exceptions import ToolInputError
from tests.test_container_tool import daemon, daemons  # noqa: F401 - fixtures


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"nmae": "x"}, "did you mean `name`?"),
        ({"zzzzzz": "x"}, "it accepts `action`, `container`"),
        ({"hosts": "x"}, "has no argument 'hosts': it accepts"),
        ({"z" * 90: "x"}, "'" + "z" * 64 + "...'"),
        ({"action": "lst"}, "`action` must be one of 'list', 'inspect'"),
        ({"action": None}, "`action` must be one of"),
        ({"state": "exitd"}, "`state` must be one of 'created'"),
        ({"limit": 0}, "`limit`: input should be greater than or equal to 1."),
        ({"action": "logs"}, 'action "logs" needs `container`'),
        ({"action": "logs", "container": ""}, 'action "logs" needs `container`'),
        ({"count": True, "match": "x", "fields": ["name"]}, "`count` gives no rows, so leave out `fields`, `match`"),
        ({"action": "stats", "container": "x", "tail": 5}, '`tail` does not apply to action "stats", only to logs'),
        ({"action": "inspect", "container": "x", "match": "y"}, '"inspect" accepts `container`, `fields`, `full`'),
        ({"host": "prod"}, "Only one host is configured"),
    ],
)
def test_a_call_that_does_not_fit_says_what_would(ask, arguments, message):
    result = ask("container", **{"action": "list", **arguments})
    assert result.is_error
    assert message in result.content[0].text
    assert "pydantic" not in result.content[0].text


@pytest.mark.parametrize(
    ("tool", "arguments", "owner"),
    [
        ("container", {"action": "exec", "container": "web", "command": ["ls"]}, "container_write"),
        ("container_write", {"action": "logs", "container": "web", "tail": 5}, "container"),
        ("file", {"action": "expand", "file": "f1", "dest_dir": "/x"}, "file_write"),
    ],
)
def test_an_action_of_the_tools_other_half_is_said_to_be(ask, tool, arguments, owner):
    result = ask(tool, **arguments)
    assert result.is_error
    assert result.content[0].text == (
        f'action "{arguments["action"]}" is one of `{owner}`, not of `{tool}`. Nothing was run.'
    )


def test_an_action_of_a_tool_that_is_not_offered_is_not_pointed_to():
    model = create_model("Arguments", action=(Literal["stop"], ...))
    tool = Tool("container", "", "", {"stop": acts})
    with pytest.raises(ToolInputError, match="`action` must be one of 'stop'"):
        check_arguments(tool, model, {"action": "exec"}, [tool])


@pytest.mark.parametrize("action", [None, ["exec"], {"exec": 1}])
def test_an_action_that_is_not_a_name_is_refused(ask, action):
    assert "`action`" in ask("container", action=action).content[0].text


def test_a_choice_may_be_given_in_any_case():
    # Every one that any tool offers, so that none can be added that is refused for its case.
    tried = set()
    for record in server._tool_registry.values():
        if record.metadata is None:
            continue
        model = record.metadata.arg_model
        for name, field in model.model_fields.items():
            for choice in _actions._choices(field.annotation):
                tried.add((name, choice))
                assert _actions.as_offered(model, {name: choice.upper()}) == {name: choice}
                assert _actions.as_offered(model, {name: [choice.title()]}) == {name: [choice]}
        assert _actions.as_offered(model, {"action": "none of these"}) == {"action": "none of these"}
    assert {("state", "running"), ("stream", "stderr"), ("tail", "all"), ("action", "expand")} <= tried


def test_a_call_with_its_choices_in_another_case_is_made(daemon, ask):  # noqa: F811
    result = ask("container", action="List", name="WEB", state="Running", filters={"Health": "Healthy"}, project="Shop")
    assert not result.is_error
    assert daemon.containers.list.call_args.kwargs["filters"] == {
        "health": ["healthy"],
        "name": ["(?i)WEB"],
        "label": ["com.docker.compose.project=shop"],
        "status": ["running"],
    }
    assert "is one of `container_write`" in ask("container", action="STOP", container="web").content[0].text


def test_a_host_may_be_named_in_any_case(daemons, ask):  # noqa: F811
    assert ask("container", action="inspect", container="api", host="PROD").structured_content["host"] == "prod"


def test_a_missing_action_is_named(ask):
    assert "`action` is required" in ask("container").content[0].text


def test_a_default_given_for_another_action_is_not_a_mistake(daemon, ask):  # noqa: F811
    # Some clients fill in every default they are shown.
    assert not ask("container", action="inspect", container="web", count=False, tail=None, context=0).is_error


def test_a_null_for_a_parameter_the_tool_does_not_have_is_still_refused(ask):
    assert "has no argument 'nmae'" in ask("container", action="list", nmae=None).content[0].text


def test_a_list_sent_as_a_string_of_json_is_read_as_the_sdk_reads_it(daemon, ask):  # noqa: F811
    result = ask("container", action="inspect", container="web", fields='["image"]')
    assert set(result.structured_content["container"]) == {"name", "id", "image"}


def test_an_unknown_host_is_refused_with_the_ones_there_are(daemons, ask):  # noqa: F811
    for host in ("prd", ["dev", "prd"], []):
        assert (
            "one of the configured hosts: `dev`, `prod`" in ask("container", action="list", host=host).content[0].text
        )


def test_a_tool_that_changes_things_acts_on_one_host_at_a_time(configure_hosts):
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    tool = Tool("container_write", "", "", {"stop": acts})
    for host in ("*", ["dev", "prod"]):
        with pytest.raises(ToolInputError, match="one host at a time"):
            _actions._refuse_hosts(tool, "stop", host)
    _actions._refuse_hosts(tool, "stop", ["dev"])


# --- what a tool is made of --------------------------------------------------------------------------


@action()
def acts(host: str | None, container: str, force: bool = False) -> Result:
    """Does it.

    In more than one line.
    """
    return Result()


@action(rows="rows")
def lists(host: str | None, name: str | None = None) -> Rows:
    """Lists them."""
    return Rows()


def test_an_action_says_what_it_takes_needs_and_gives_by_its_function_alone():
    assert acts.needs - {"host"} == {"container"}
    assert acts.accepts == {"container", "force"}
    assert acts.result is Result
    assert lists.accepts == {"name", "match", "regex", "limit", "cursor"}


def test_a_tool_shows_every_actions_parameters_once_and_needs_only_what_they_all_do():
    both = Tool("container", "", "About.", {"list": lists, "inspect": acts}, target="container").signature.parameters
    assert list(both) == ["action", "container", "force", "name", "match", "regex", "limit", "cursor", "host"]
    assert both["container"].default is None
    alone = Tool("container", "", "", {"inspect": acts}).signature.parameters
    assert alone["container"].default is alone["container"].empty


def test_a_tool_is_described_by_a_line_for_each_action():
    described = Tool("container", "", "About.", {"list": lists, "inspect": acts}).description
    assert described == (
        "About.\n\n"
        "- list: Lists them.\n  Takes name, match, regex, limit, cursor.\n"
        "- inspect: Does it.\n\n  In more than one line.\n  Needs container; takes force."
    )


def test_an_action_that_takes_nothing_says_so():
    @action()
    def info(host: str | None) -> Result:
        return Result()

    assert info.usage == "Takes nothing else."


def test_a_parameter_cannot_mean_two_things():
    @action()
    def other(host: str | None, name: int = 0) -> Result:
        return Result()

    @action(rows="rows")
    def own_limit(host: str | None, limit: str = "") -> Rows:
        return Rows()

    @action(rows="rows")
    def same_match(host: str | None, match: Match = None) -> Rows:
        return Rows()

    with pytest.raises(TypeError, match="`name` does not mean the same"):
        _ = Tool("container", "", "", {"list": lists, "inspect": other}).signature
    with pytest.raises(TypeError, match="`limit` does not mean what it does on every other tool"):
        _ = Tool("container", "", "", {"list": own_limit}).signature
    assert "match" in Tool("container", "", "", {"list": same_match}).signature.parameters


def test_an_action_nobody_has_said_the_effect_of_cannot_be_in_a_tool():
    with pytest.raises(KeyError, match="container_explode"):
        _ = Tool("container_write", "", "", {"explode": acts}).effect


def test_rows_about_no_one_object_are_what_several_hosts_join():
    tool = Tool("container", "", "", {"list": lists, "inspect": acts}, target="container")
    assert tool.joins("list")
    assert not tool.joins("inspect")


Volume = Annotated[str, Field(description="Its name")]


def test_one_action_may_need_what_another_can_do_without():
    @action()
    def remove(host: str | None, volume: Volume) -> Result:
        return Result()

    @action()
    def create(host: str | None, volume: Volume | None = None) -> Result:
        return Result()

    @action()
    def other(host: str | None, volume: Volume = "x") -> Result:
        return Result()

    for actions in ({"remove": remove, "create": create}, {"create": create, "remove": remove}):
        assert Tool("volume_write", "", "", actions).signature.parameters["volume"].default is None
    # The tool would advertise None, which an action expecting a name would then be given.
    with pytest.raises(TypeError, match="`volume` does not mean the same"):
        _ = Tool("volume_write", "", "", {"remove": remove, "create": other}).signature


def test_a_refused_argument_is_named_whatever_is_in_its_name():
    @action()
    def create(host: str | None, enable_ipv6: bool = False) -> Result:
        return Result()

    model = create_model("Arguments", action=(str, ...), enable_ipv6=(bool, False))
    with pytest.raises(ToolInputError, match="`enable_ipv6`: input should be a valid boolean"):
        check_arguments(
            Tool("network_write", "", "", {"create": create}), model, {"action": "create", "enable_ipv6": "x"}
        )
