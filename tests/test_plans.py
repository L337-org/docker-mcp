"""The plans a prune makes, and carrying one out."""

import re
from datetime import UTC, datetime

import pytest

from docker_mcp import _plans
from docker_mcp._plans import GONE, Listed

NOW = datetime(2026, 1, 2, tzinfo=UTC)
A, B, C, D = (Listed(name * 3, name, size) for size, name in enumerate("abcd", 1))


@pytest.fixture(autouse=True)
def _none_kept():
    _plans._plans.clear()


def test_a_plan_is_found_only_for_what_and_where_it_was_made():
    plan = _plans.keep("container", "dev", NOW, [A, B])
    assert re.fullmatch(r"p[0-9a-f]{8}", plan.id)
    assert _plans.find(plan.id, "container", "dev") == plan
    assert plan.listed == (A, B)
    assert _plans.find(plan.id, "container", "prod") is None
    assert _plans.find(plan.id, "image", "dev") is None
    assert _plans.find("p0", "container", "dev") is None


def test_only_the_latest_plans_are_kept():
    made = [_plans.keep("container", "dev", NOW, [A]).id for _ in range(_plans._KEPT + 1)]
    assert len(set(made)) == len(made)
    assert [_plans.find(name, "container", "dev") is not None for name in made] == [False] + [True] * _plans._KEPT


def test_an_id_in_use_is_not_given_again(monkeypatch):
    drawn = iter(["aaaa", "aaaa", "bbbb"])
    monkeypatch.setattr(_plans.secrets, "token_hex", lambda size: next(drawn))
    assert [_plans.keep("container", "dev", NOW, [A]).id for _ in range(2)] == ["paaaa", "pbbbb"]


def test_one_that_fails_does_not_stop_the_rest():
    def remove(item):
        if item is B:
            raise ValueError("in use")
        return {C: GONE, D: "started"}.get(item)

    done = _plans.carry_out([A, B, C, D], remove, (ValueError,), str)
    assert (done.removed, done.failed, done.gone, done.left) == ([A], {"b": "in use"}, ["c"], {"d": "started"})
    with pytest.raises(ValueError, match="in use"):
        _plans.carry_out([B], remove, (KeyError,), str)
