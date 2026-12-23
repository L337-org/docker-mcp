"""Splitting a log Docker sends into its lines."""

import pytest

from docker_mcp.backend._log_lines import read_lines, to_ask_for
from docker_mcp.redaction import settings


def test_lines_are_split_from_their_times():
    text = "2026-01-02T03:04:05.123456789Z one\r\n2026-07-02T12:00:00+01:00 \nplain\n"
    assert read_lines(text, None, None) == {
        "lines": [
            {"at": "2026-01-02T03:04:05Z", "text": "one"},
            {"at": "2026-07-02T11:00:00Z", "text": ""},
            {"text": "plain"},
        ],
        "earlier": False,
    }


def test_an_empty_log_has_no_lines_and_an_empty_line_is_one():
    assert read_lines("", 5, None) == {"lines": [], "earlier": False}
    assert read_lines("\n", 5, None)["lines"] == [{"text": ""}]


@pytest.mark.parametrize(("sent", "earlier"), [(3, True), (2, False)])
def test_the_one_line_more_tells_whether_there_are_earlier_ones(sent, earlier):
    assert (to_ask_for(2), to_ask_for(None)) == (3, "all")
    reading = read_lines("".join(f"n{n}\n" for n in range(sent)), 2, None)
    assert [line["text"] for line in reading["lines"]] == [f"n{sent - 2}", f"n{sent - 1}"]
    assert reading["earlier"] is earlier


def test_a_key_over_several_lines_is_redacted_though_each_line_has_its_time(monkeypatch):
    monkeypatch.setattr(settings, "_global", True)
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw" + "ab" * 14
    key = ["-----BEGIN PRIVATE KEY-----", body, body, body, "-----END PRIVATE KEY-----"]
    text = "".join(f"2026-01-02T03:04:05Z {line}\n" for line in ["start", *key, "ready"])
    lines = [line["text"] for line in read_lines(text, None, None)["lines"]]
    assert (lines[0], lines[-1]) == ("start", "ready")
    assert "MIIEvQ" not in str(lines)
