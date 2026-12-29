"""The route every call takes, on tools made for the purpose.  `test_tool_contract.py` holds the real ones to it."""

import typing

import pytest
from docker.errors import NotFound
from mcp.server.mcpserver.exceptions import ToolError

from docker_mcp import _call
from docker_mcp._actions import Tool, action
from docker_mcp._call import Route
from docker_mcp._output import Result, Rows
from docker_mcp.exceptions import RedactionBudgetError, RedactionResetError, RemoteFailureError

HOSTS = "dev=ssh://dev, prod=ssh://prod"


class Tags(Rows):
    tags: list[str]


def test_a_change_that_names_no_host_is_refused_when_there_are_several(configure_hosts):
    configure_hosts(HOSTS)
    asked = []

    @action()
    def stop(host: str | None) -> Result:
        asked.append(host)
        return Result()

    route = Route(Tool("container_write", "", "", {"stop": stop}))
    with pytest.raises(ToolError, match="`host` is required"):
        route(action="stop", host=None)
    assert asked == []
    assert route(action="stop", host="prod").structured_content == {"host": "prod"}
    assert asked == ["prod"]


def test_the_rules_for_a_host_are_those_of_the_action_not_of_its_tool(configure_hosts):
    configure_hosts("dev=ssh://dev, prod=ssh://prod(nd), spare=ssh://spare(ro)")

    @action()
    def harmless(host: str | None) -> Result:
        return Result()

    route = Route(Tool("container_write", "", "", {"stop": harmless, "remove": harmless}))
    assert not route(action="stop", host="prod").is_error
    with pytest.raises(ToolError, match="`container_write` remove on host 'prod' failed: host 'prod' is non-destr"):
        route(action="remove", host="prod")
    with pytest.raises(ToolError, match="is read-only"):
        route(action="stop", host="spare")


def test_an_action_is_given_only_what_it_takes():
    given = {}

    @action()
    def one(host: str | None, name: str | None = None) -> Result:
        given.update(host=host, name=name)
        return Result()

    @action()
    def other(host: str | None, size: int = 1) -> Result:
        return Result()

    Route(Tool("container", "", "", {"list": one, "inspect": other}))(action="list", name="x", size=1, host=None)
    assert given == {"host": None, "name": "x"}


def test_a_tool_that_reaches_no_host_runs_once_and_names_none(configure_hosts):
    configure_hosts(HOSTS)

    @action()
    def tags(repository: str) -> Tags:
        return Tags(tags=[repository])

    route = Route(Tool("registry", "", "", {"tags": tags}))
    assert route(action="tags", repository="alpine").structured_content == {"tags": ["alpine"]}


@pytest.mark.parametrize("hosts", [HOSTS, "ssh://prod(ro)"])
def test_a_change_that_reaches_no_host_needs_none_named_and_none_can_refuse_it(configure_hosts, hosts):
    configure_hosts(hosts)

    @action()
    def create(name: str) -> Result:
        return Result()

    route = Route(Tool("context_write", "", "", {"create": create}))
    assert not route(action="create", name="staging").is_error


def test_a_failure_carries_no_cause_whose_text_was_not_redacted():
    @action()
    def broken(host: str | None) -> Result:
        raise KeyError("hunter2")

    with pytest.raises(ToolError) as caught:
        Route(Tool("container", "", "", {"list": broken}))(action="list", host=None)
    assert "hunter2" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_a_key_no_shape_declares_is_a_failure_and_dockers_own_empty_values_are_kept():
    class Shape(Result):
        raw: dict[str, typing.Any]

    @action()
    def fits() -> Shape:
        return Shape(raw={"Error": ""})

    @action()
    def has_more() -> Shape:
        return typing.cast(Shape, {"raw": {}, "extra": 1})

    route = Route(Tool("registry", "", "", {"tags": fits, "manifest": has_more}))
    assert route(action="tags").structured_content == {"raw": {"Error": ""}}
    with pytest.raises(ToolError, match="at extra"):
        route(action="manifest")


def test_how_to_find_the_object_is_said_only_when_it_is_what_is_missing():
    missing = {}

    @action()
    def connect(host: str | None, network: str, container: str) -> Result:
        raise NotFound(f"No such object: {missing['name']}")

    route = Route(Tool("network_write", "", "", {"connect": connect}, target="network", not_found="List the networks."))
    for missing["name"], helps in (("lan", True), ("web", False)):
        with pytest.raises(ToolError) as caught:
            route(action="connect", host=None, network="lan", container="web")
        assert ("List the networks." in str(caught.value)) is helps


def test_a_fault_in_the_shared_code_is_worded_like_any_other(monkeypatch, caplog):
    @action(rows="tags")
    def tags(repository: str) -> Tags:
        return Tags(tags=[repository])

    def fail(*_, **__):
        raise ZeroDivisionError("s3cret")

    monkeypatch.setattr(_call, "page", fail)
    with pytest.raises(ToolError, match="`registry` tags failed unexpectedly: ZeroDivisionError") as caught:
        Route(Tool("registry", "", "", {"tags": tags}))(action="tags", repository="alpine")
    assert "s3cret" not in str(caught.value)
    assert "s3cret" in caplog.text


def test_rows_in_time_order_are_given_by_host(configure_hosts):
    configure_hosts(HOSTS)

    @action(rows="tags", in_time_order=True)
    def events(host: str | None) -> Tags:
        return Tags(tags=["old", "new"])

    found = Route(Tool("container", "", "", {"list": events}))(action="list", host="*").structured_content
    assert found == {"results": [{"host": of, "tags": ["old", "new"]} for of in ("dev", "prod")]}


@pytest.mark.parametrize("refusal", [RedactionResetError("start again"), RedactionBudgetError("restart the server")])
def test_a_refusal_to_redact_on_one_host_fails_the_call_on_them_all(configure_hosts, refusal):
    configure_hosts(HOSTS)

    @action(rows="tags")
    def tags(host: str | None) -> Tags:
        if host == "prod":
            raise refusal
        return Tags(tags=["latest"])

    with pytest.raises(ToolError, match=f"`image` list on host 'prod' failed: {refusal}"):
        Route(Tool("image", "", "", {"list": tags}))(action="list", host="*")


def test_any_other_failure_on_one_host_leaves_the_rest(configure_hosts):
    configure_hosts(HOSTS)

    @action(rows="tags")
    def tags(host: str | None) -> Tags:
        if host == "prod":
            raise RemoteFailureError("gone")
        return Tags(tags=["latest"])

    found = Route(Tool("image", "", "", {"list": tags}))(action="list", host="*").structured_content
    assert found is not None
    assert "gone" in found["unavailable"]["prod"]
    assert "latest" in str(found)
