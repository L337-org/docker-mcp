"""How every tool shows log lines."""

import pytest

from docker_mcp._logs import errors_marked, shortened, shown
from docker_mcp.backend._log_lines import LogReading

FIRST, LAST = "2026-01-02T03:04:05Z", "2026-01-02T03:04:06Z"


def test_a_log_says_when_it_starts_and_ends_and_gives_each_time_only_when_asked():
    reading: LogReading = {
        "lines": [{"at": FIRST, "text": "a"}, {"text": "b"}, {"at": LAST, "text": "c"}],
        "earlier": False,
    }
    assert shown(reading, False) == {"lines": ["a", "b", "c"], "first_at": FIRST, "last_at": LAST}
    assert shown(reading, True)["lines"] == [f"{FIRST} a", "b", f"{LAST} c"]


def test_a_log_says_when_there_are_earlier_lines_and_nothing_about_times_it_has_not():
    assert shown({"lines": [{"text": "a"}], "earlier": True}, True) == {"lines": ["a"], "earlier_lines": True}
    assert shown({"lines": [], "earlier": False}, False) == {"lines": []}


def test_text_too_long_is_cut_and_says_by_how_much():
    assert shortened("x" * 5, 5) == "xxxxx"
    assert shortened("x" * 8, 5) == "xxxxx... (3 more characters)"


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("ERROR: x", True),
        ("level=error msg", True),
        ("panic: runtime", True),
        ("requests.ConnectionError: x", True),
        ("Task failed", True),
        ("0 errors", True),
        ("terror", False),
        ("failover ready", False),
        ("GET /health 200", False),
    ],
)
def test_lines_that_look_like_errors_are_marked(line, error):
    assert errors_marked([line], 100) == [{"error": line} if error else line]


def test_a_line_is_judged_by_the_part_cut_off_too():
    assert errors_marked(["request 7 failed"], 9) == [{"error": "request 7... (7 more characters)"}]
