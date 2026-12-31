"""The back end's one wait: which helper reads each kind of thing, and what is refused before anything is waited for.

How each helper decides is tested with the module it is in.
"""

import threading
from contextlib import ExitStack
from typing import get_args
from unittest.mock import patch

import pytest

from docker_mcp.backend import waits
from docker_mcp.exceptions import ToolInputError
from docker_mcp.server import _DOMAIN_BLURBS

_HELPERS = {
    "container": "_wait_container",
    "project": "_wait_compose",
    "service": "_wait_service",
    "stack": "_wait_stack",
    "node": "_wait_node",
    "image": "_wait_registry_tag",
}


@pytest.fixture
def helpers():
    """Each kind's helper, which finds that it is so."""
    reading = {"met": True, "timed_out": False, "waited_seconds": 0.5, "state": "s"}
    with ExitStack() as stack:
        yield {
            kind: stack.enter_context(patch.object(waits, name, return_value=reading))
            for kind, name in _HELPERS.items()
        }


@pytest.mark.parametrize(
    ("kind", "condition", "helpers_own"),
    [
        ("container", "healthy", "healthy"),
        ("container", "exited", "not-running"),
        ("container", "removed", "removed"),
        ("project", "running", "running"),
        ("project", "healthy", "healthy"),
        ("project", "exited", "exited"),
        ("service", "converged", None),  # has only the one
        ("stack", "converged", "converged"),
        ("stack", "removed", "removed"),
        ("node", "ready", "ready"),
        ("node", "down", "down"),
    ],
)
def test_each_kind_is_read_by_its_own_helper(helpers, kind, condition, helpers_own):
    stop = threading.Event()
    ended = waits.wait_until(kind, "it", condition, 7, host="h", stop=stop)
    [call] = [helper.call_args for helper in helpers.values() if helper.called]
    assert call == helpers[kind].call_args
    assert call.args == ("it", *([helpers_own] if helpers_own else []), 7, 1.0)
    assert (call.kwargs["host"], call.kwargs["stop"]) == ("h", stop)
    assert (ended.met, ended.timed_out, ended.waited_seconds, ended.found["state"]) == (True, False, 0.5, "s")


def test_a_line_to_look_for_is_passed_on(helpers):
    waits.wait_until("container", "it", "logged", 7, match="rea.y", regex=True)
    call = helpers["container"].call_args
    assert (call.args[1], call.kwargs["pattern"], call.kwargs["regex"]) == ("log-match", "rea.y", True)


@pytest.mark.parametrize(
    ("image", "repository", "tag"),
    [
        ("alpine:3.20", "alpine", "3.20"),
        ("ghcr.io/org/app:1.2", "ghcr.io/org/app", "1.2"),
        # A registry port is not a tag: only a colon after the last slash is.
        ("localhost:5000/app:dev", "localhost:5000/app", "dev"),
        # As Docker reads one without.
        ("localhost:5000/app", "localhost:5000/app", "latest"),
    ],
)
def test_an_image_is_split_and_its_registry_asked_less_often(helpers, image, repository, tag):
    waits.wait_until("image", image, "present", 7)
    assert helpers["image"].call_args.args == (repository, tag, 7, 5.0)


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (("container", "it", "running", 7), "a container can be waited for until healthy or exited"),
        (("stack", "it", "healthy", 7), "a stack can be waited for until converged or removed"),
        (("image", "alpine@sha256:" + "a" * 64, "present", 7), "given by digest"),
        (("container", "it", "exited", float("nan")), "must be a number of seconds"),
        (("container", "it", "exited", float("inf")), "must be a number of seconds"),
        (("container", "it", "exited", -1), "must be a number of seconds"),
    ],
)
def test_what_cannot_be_waited_for_is_refused_before_waiting(helpers, call, message):
    with pytest.raises(ToolInputError, match=message):
        waits.wait_until(*call)
    assert not any(helper.called for helper in helpers.values())


def test_the_waits_of_a_disabled_domain_are_left_out():
    everything = waits.enabled_waits(())
    assert set(everything) == set(_HELPERS)
    offered = waits.enabled_waits(frozenset({"services", "registry"}))
    assert set(everything) - set(offered) == {"service", "image"}
    # Each kind's domain is a real one, or the switch would never match it.
    assert {kind.domain for kind in waits._KINDS.values()} <= set(_DOMAIN_BLURBS)


def test_the_type_spells_out_exactly_the_conditions_there_are():
    assert set(get_args(waits.Condition)) == {each for some in waits.enabled_waits(()).values() for each in some}
