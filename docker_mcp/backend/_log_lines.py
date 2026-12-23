"""Splitting a log Docker sends into its lines, common to everything that has one."""

import re
from typing import NotRequired, TypedDict

from docker_mcp._words import moment, written
from docker_mcp.redaction.wire import redact_arriving_lines


class LogLine(TypedDict):  # noqa: DOC601,DOC603
    """One log line; `at` is absent where the logging driver gave no time."""

    at: NotRequired[str]
    text: str


class LogReading(TypedDict):  # noqa: DOC601,DOC603
    """Log lines, oldest first, and whether there are earlier ones that were not asked for."""

    lines: list[LogLine]
    earlier: bool


_LINE_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d) ")


def _timed(line: str) -> tuple[str | None, str]:
    """Split the time Docker puts before a log line from the line.

    Args:
        line: the line as Docker sent it

    Returns:
        tuple: the time in UTC, or None without one, and the line itself
    """
    stamp = _LINE_TIME.match(line)
    if stamp is None:
        return None, line
    return written(moment(stamp[1] + stamp[2])), line[stamp.end() :]


def to_ask_for(tail: int | None) -> int | str:
    """How many lines to ask Docker for: one more than wanted, which is how to tell whether there are earlier ones.

    Args:
        tail: how many are wanted from the end, or None for all

    Returns:
        int or str: Docker's `tail`
    """
    return "all" if tail is None else tail + 1


def read_lines(text: str, tail: int | None, host: str | None) -> LogReading:
    """The lines of a log read with its times, redacted.

    Args:
        text: the log as Docker sent it, asked for with `timestamps` and with `to_ask_for(tail)` lines
        tail: how many are wanted from the end, or None for all
        host: the host label it came from, or None for the default

    Returns:
        LogReading: the lines wanted
    """
    read = [_timed(line.removesuffix("\r")) for line in text.removesuffix("\n").split("\n")] if text else []
    earlier = tail is not None and len(read) > tail
    # Redacted together, without the times between them, so a credential written over several lines is found.  The
    # extra line is left in for that, and taken off after.
    lines: list[LogLine] = []
    for position, line in redact_arriving_lines([line for _, line in read], host):
        if earlier and tail is not None and position < len(read) - tail:
            continue
        at = read[position][0]
        lines.append({"at": at, "text": line} if at else {"text": line})
    return {"lines": lines, "earlier": earlier}
