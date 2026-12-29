"""How every tool shows log lines."""

from datetime import datetime

import pytest

from docker_mcp._logs import as_written, errors_marked, shortened, shown
from docker_mcp.backend._log_lines import LogLine, LogReading

FIRST, LAST = "2026-01-02T03:04:05Z", "2026-01-02T03:04:06Z"


def test_a_log_says_when_it_starts_and_ends_and_gives_each_time_only_when_asked():
    reading: LogReading = {
        "lines": [
            {"at": datetime.fromisoformat("2026-01-02T03:04:05.9Z"), "text": "a", "stream": "stdout"},
            {"text": "b", "stream": "stderr"},
            {"at": datetime.fromisoformat(LAST), "text": "c", "stream": "stderr"},
        ],
        "earlier": False,
    }
    assert shown(reading, False) == {"lines": ["a", "stderr: b", "stderr: c"], "first_at": FIRST, "last_at": LAST}
    assert shown(reading, True)["lines"] == [f"{FIRST} a", "stderr: b", f"{LAST} stderr: c"]
    assert shown(reading, False, mark_stderr=False)["lines"] == ["a", "b", "c"]


def test_a_log_says_when_there_are_earlier_lines_and_nothing_about_times_it_has_not():
    assert shown({"lines": [{"text": "a", "stream": "stdout"}], "earlier": True}, True) == {
        "lines": ["a"],
        "earlier_lines": True,
    }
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
        ("open /data/x.db: permission denied", True),
        ("dial tcp 10.0.0.2:5432: connect: connection refused", True),
        ("sh: can't open 'x': No such file or directory", True),
        ("sh: exec: line 1: app: not found", True),
        ("Segmentation fault", True),
        ("Killed", True),
        ("could not bind to port 80", True),
        ("request 7 gave up", True),
        ("terror", False),
        ("scanned 40 files, status 200", False),
        ("failover ready", False),
        ("GET /health 200", False),
    ],
)
def test_lines_that_look_like_errors_are_marked(line, error):
    assert errors_marked([{"text": line, "stream": "stdout"}], 100) == [{"error": line} if error else line]


def test_a_line_is_judged_by_the_part_cut_off_too():
    assert errors_marked([{"text": "request 7 failed", "stream": "stderr"}], 9) == [
        {"error": "stderr: request 7... (7 more characters)"}
    ]


def test_a_line_of_a_diagnosis_has_its_time():
    at = datetime.fromisoformat(FIRST)
    lines: list[LogLine] = [
        {"at": at, "text": "ready", "stream": "stdout"},
        {"at": at, "text": "failed", "stream": "stderr"},
    ]
    assert errors_marked(lines, 100) == [f"{FIRST} ready", {"error": f"{FIRST} stderr: failed"}]


def test_being_from_stderr_does_not_make_a_line_an_error():
    assert errors_marked([{"text": "INFO started", "stream": "stderr"}], 100) == ["stderr: INFO started"]


def test_a_line_as_written_has_no_mark_and_keeps_its_time():
    assert as_written("stderr: a stderr: b") == "a stderr: b"
    assert as_written(f"{FIRST} stderr: a") == f"{FIRST} a"
    assert as_written("said stderr: a") == "said stderr: a"
