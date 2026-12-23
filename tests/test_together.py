"""Calls made at the same time, and the limit on how many reach one host."""

import threading
import time

import pytest

from docker_mcp import _together
from docker_mcp._together import on_host, together


def test_calls_run_at_the_same_time_and_answer_in_the_order_given():
    met = threading.Barrier(2, timeout=5)
    assert list(together({"a": met.wait, "b": met.wait})[0]) == ["a", "b"]
    assert together({}) == ({}, {})


def test_a_tolerated_failure_is_returned_and_any_other_raised():
    def fail():
        raise KeyError("x")

    results, failures = together({"a": lambda: 1, "b": fail}, (KeyError,))
    assert results == {"a": 1}
    assert isinstance(failures["b"], KeyError)
    with pytest.raises(KeyError):
        together({"b": fail}, (ValueError,))


def test_one_host_gets_a_few_calls_at_a_time_and_another_has_its_own(configure_hosts):
    configure_hosts("a=ssh://a, b=ssh://b")
    running, most, lock = 0, 0, threading.Lock()

    def call():
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.02)
        with lock:
            running -= 1

    on_host(dict.fromkeys(range(12), call), "a")
    assert most == _together._PER_HOST
    assert _together._slot("a") is not _together._slot("b")
