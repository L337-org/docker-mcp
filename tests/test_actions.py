"""Checking a call's arguments before anything runs, through the `container` tool as a client calls it."""

import pytest

from docker_mcp import _actions, _output
from docker_mcp._actions import Action, ToolSpec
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
        ({"status": "exitd"}, "`status` must be one of 'created'"),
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


def test_a_missing_action_is_named(ask):
    assert "`action` is required" in ask("container").content[0].text


def test_a_default_given_for_another_action_is_not_a_mistake(daemon, ask):  # noqa: F811
    # Some clients fill in every default they are shown.
    assert not ask("container", action="inspect", container="web", all=False, tail=None, context=0).is_error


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
    spec = ToolSpec("thing_write", {"stop": Action(_output.Result)})
    for host in ("*", ["dev", "prod"]):
        with pytest.raises(ToolInputError, match="one host at a time"):
            _actions._refuse_hosts(spec, {"action": "stop", "host": host})
    _actions._refuse_hosts(spec, {"action": "stop", "host": ["dev"]})
