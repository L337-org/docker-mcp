"""Splitting a log Docker sends into its lines."""

import pytest

from docker_mcp._words import moment
from docker_mcp.backend import _log_lines
from docker_mcp.backend._log_lines import Stream, read_lines, to_ask_for
from docker_mcp.redaction import settings


def test_lines_are_split_from_their_times():
    text = "2026-01-02T03:04:05.123456789Z one\r\n2026-07-02T12:00:00+01:00 \nplain\n"
    assert read_lines({"stdout": text}, None, None) == {
        "lines": [
            {"at": moment("2026-01-02T03:04:05.123456Z"), "text": "one", "stream": "stdout"},
            {"at": moment("2026-07-02T11:00:00Z"), "text": "", "stream": "stdout"},
            {"text": "plain", "stream": "stdout"},
        ],
        "earlier": False,
    }


def test_an_empty_log_has_no_lines_and_an_empty_line_is_one():
    assert read_lines({"stdout": ""}, 5, None) == {"lines": [], "earlier": False}
    assert read_lines({"stdout": "\n"}, 5, None)["lines"] == [{"text": "", "stream": "stdout"}]


@pytest.mark.parametrize(("sent", "earlier"), [(3, True), (2, False)])
def test_the_one_line_more_tells_whether_there_are_earlier_ones(sent, earlier):
    assert (to_ask_for(2), to_ask_for(None)) == (3, "all")
    reading = read_lines({"stdout": "".join(f"n{n}\n" for n in range(sent))}, 2, None)
    assert [line["text"] for line in reading["lines"]] == [f"n{sent - 2}", f"n{sent - 1}"]
    assert reading["earlier"] is earlier


def test_a_key_over_several_lines_is_redacted_though_each_line_has_its_time(monkeypatch):
    monkeypatch.setattr(settings, "_global", True)
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw" + "ab" * 14
    key = ["-----BEGIN PRIVATE KEY-----", body, body, body, "-----END PRIVATE KEY-----"]
    text = "".join(f"2026-01-02T03:04:05Z {line}\n" for line in ["start", *key, "ready"])
    lines = [line["text"] for line in read_lines({"stdout": text}, None, None)["lines"]]
    assert (lines[0], lines[-1]) == ("start", "ready")
    assert "MIIEvQ" not in str(lines)


def told(reading):
    return [line["text"] for line in reading["lines"]]


def test_two_streams_are_put_in_the_order_they_were_written():
    # Docker leaves out zeros at the end of a fraction, so as text these would sort otherwise.
    at = "2026-01-02T03:04:05"
    out = f"{at}Z o1\n{at}.12Z o2\n{at}.2Z o3\n"
    err = f"{at}.1Z e1\n{at}.123456789Z e2\nno time\n2026-01-02T04:04:06+01:00 e3\n"
    reading = read_lines({"stdout": out, "stderr": err}, None, None)
    assert told(reading) == ["o1", "e1", "o2", "e2", "no time", "o3", "e3"]
    assert [line["stream"][3] for line in reading["lines"]] == list("oeoeeoe")


def test_a_clock_put_back_does_not_reorder_a_stream():
    out = "2026-01-02T03:04:09Z o1\n2026-01-02T03:04:01Z o2\n"
    assert told(read_lines({"stdout": out, "stderr": "2026-01-02T03:04:05Z e1\n"}, None, None)) == ["e1", "o1", "o2"]


def test_the_last_lines_wanted_are_the_last_of_both_streams():
    at = "2026-01-02T03:04:0{}Z {}\n".format
    texts: dict[Stream, str] = {"stdout": at(1, "o1") + at(3, "o3"), "stderr": at(2, "e2") + at(4, "e4")}
    reading = read_lines(texts, 3, None)
    assert (told(reading), reading["earlier"]) == (["e2", "o3", "e4"], True)
    assert read_lines(texts, 4, None)["earlier"] is False


def test_a_key_is_redacted_though_another_stream_wrote_between_its_lines(monkeypatch):
    monkeypatch.setattr(settings, "_global", True)
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw" + "ab" * 14
    key = ["-----BEGIN PRIVATE KEY-----", body, body, "-----END PRIVATE KEY-----"]
    at = "2026-01-02T03:04:0{}Z {}\n".format
    texts: dict[Stream, str] = {
        "stderr": "".join(at(2 * n, line) for n, line in enumerate(key)),
        "stdout": "".join(at(2 * n + 1, "tick") for n in range(4)),
    }
    lines = told(read_lines(texts, None, None))
    assert "MIIEvQ" not in str(lines)
    assert lines.count("tick") == 4


# --- output with no times ---------------------------------------------------------------------------


def _arrived(*chunks):
    return [(line["stream"], line["text"]) for line in _log_lines.arrived_lines(chunks, None)["lines"]]


def test_output_is_split_into_lines_wherever_its_pieces_end():
    assert _arrived() == []
    assert _arrived(("stdout", b"a\nb"), ("stdout", b"c\r\n\nd")) == [
        ("stdout", "a"),
        ("stdout", "bc"),
        ("stdout", ""),
        ("stdout", "d"),
    ]
    # A character split between two pieces.
    assert _arrived(("stdout", b"\xc3"), ("stdout", b"\xa9\n")) == [("stdout", "\u00e9")]


def test_lines_of_two_streams_are_in_the_order_each_began():
    chunks = [
        ("stdout", b"one\ntw"),
        ("stderr", b"bad\n"),
        ("stdout", b"o\n"),
        ("stdout", b"three\n"),
        ("stderr", b"worse"),
    ]
    assert _arrived(*chunks) == [
        ("stdout", "one"),
        ("stdout", "two"),
        ("stderr", "bad"),
        ("stdout", "three"),
        ("stderr", "worse"),
    ]


def test_a_key_in_output_is_redacted_though_another_stream_wrote_between_its_lines(monkeypatch):
    whole = []

    def redact(lines, host):
        whole.append(lines)
        return [(0, "[REDACTED]")] if lines[0] == "KEY" else list(enumerate(lines))

    monkeypatch.setattr(_log_lines, "redact_arriving_lines", redact)
    assert _arrived(("stdout", b"KEY\n"), ("stderr", b"note\n"), ("stdout", b"abc\n")) == [
        ("stdout", "[REDACTED]"),
        ("stderr", "note"),
    ]
    assert whole == [["KEY", "abc"], ["note"]]
