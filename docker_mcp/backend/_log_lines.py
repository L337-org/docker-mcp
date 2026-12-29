"""Splitting a log Docker sends into its lines, common to everything that has one."""

import heapq
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Literal, NotRequired, TypedDict

from docker_mcp._words import moment
from docker_mcp.redaction.wire import redact_arriving_lines

Stream = Literal["stdout", "stderr"]


class LogLine(TypedDict):  # noqa: DOC601,DOC603
    """One log line; `at` is absent where the logging driver gave no time."""

    at: NotRequired[datetime]
    text: str
    stream: Stream


class LogReading(TypedDict):  # noqa: DOC601,DOC603
    """Log lines, oldest first, and whether there are earlier ones that were not asked for."""

    lines: list[LogLine]
    earlier: bool


_LINE_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d) ")
# When a line was written: the second, and the digits after it, which as text are in order already.
type _Moment = tuple[float, str]
_NO_TIME: _Moment = (0.0, "")


def _timed(line: str) -> tuple[_Moment, datetime | None, str]:
    """Split the time Docker puts before a log line from the line.

    Args:
        line: the line as Docker sent it

    Returns:
        tuple: what to order it by, its time or None without one, and the line itself
    """
    stamp = _LINE_TIME.match(line)
    time = moment(stamp[0].rstrip()) if stamp else None
    if stamp is None or time is None:
        return _NO_TIME, None, line
    return (time.replace(microsecond=0).timestamp(), stamp[2] or ""), time, line[stamp.end() :]


def to_ask_for(tail: int | None) -> int | str:
    """How many lines to ask Docker for: one more than wanted, which is how to tell whether there are earlier ones.

    Args:
        tail: how many are wanted from the end, or None for all

    Returns:
        int or str: Docker's `tail`
    """
    return "all" if tail is None else tail + 1


def read_lines(texts: Mapping[Stream, str], tail: int | None, host: str | None) -> LogReading:
    """The lines of a log read with its times, redacted.

    Docker does not promise the order of lines from different streams in one read, and docker-py does not say which
    stream a line of it came from.  So each is read alone, and they are put in order here by their times.
    Docker times each stream apart too, so lines written within microseconds of each other may still be swapped.

    Args:
        texts: each stream's log as Docker sent it, asked for with `timestamps` and with `to_ask_for(tail)` lines
        tail: how many lines are wanted from the end of them all, or None for all
        host: the host label they came from, or None for the default

    Returns:
        LogReading: the lines wanted
    """
    times: dict[Stream, list[datetime | None]] = {}
    kept: dict[Stream, dict[int, str]] = {}
    orders: list[list[tuple[_Moment, Stream, int]]] = []
    for stream, text in texts.items():
        read = [_timed(line.removesuffix("\r")) for line in text.removesuffix("\n").split("\n")] if text else []
        times[stream] = [at for _, at, _ in read]
        # Redacted together, without the times between them, so a credential written over several lines is found.
        # Those not wanted are left in for that, and taken off after.
        kept[stream] = dict(redact_arriving_lines([line for _, _, line in read], host))
        orders.append([(when, stream, position) for position, (when, _, _) in enumerate(read)])
    # A merge and not a sort keeps the order within a stream, where a clock was put back or a line has no time.
    merged = list(heapq.merge(*orders, key=lambda entry: entry[0]))
    wanted = merged if tail is None else merged[-tail:]
    lines: list[LogLine] = []
    for _, stream, position in wanted:
        if position in kept[stream]:
            line: LogLine = {"text": kept[stream][position], "stream": stream}
            lines.append({"at": at, **line} if (at := times[stream][position]) else line)
    return {"lines": lines, "earlier": len(wanted) < len(merged)}


def arrived_lines(chunks: Iterable[tuple[Stream, bytes]], host: str | None) -> LogReading:
    """The lines of output that came with no times, redacted, in the order each began to arrive.

    Args:
        chunks: the output in the order it arrived, each piece with its stream
        host: the host label it came from, or None for the default

    Returns:
        LogReading: every line
    """
    pieces: dict[Stream, list[bytes]] = {}
    begins: dict[Stream, list[int]] = {}
    for arrival, (stream, data) in enumerate(chunks):
        lines = pieces.setdefault(stream, [b""])
        first, *more = data.split(b"\n")
        # A line begins with its first byte, which may come in a later piece than the end of the one before it.
        begun = begins.setdefault(stream, [arrival])
        if not lines[-1]:
            begun[-1] = arrival
        lines[-1] += first
        lines += more
        begun += [arrival] * len(more)
    orders: list[list[tuple[int, LogLine]]] = []
    for stream, lines in pieces.items():
        if not lines[-1]:
            lines.pop()
        texts = [line.decode("utf-8", errors="replace").removesuffix("\r") for line in lines]
        orders.append(
            [
                (begins[stream][position], {"text": text, "stream": stream})
                for position, text in redact_arriving_lines(texts, host)
            ]
        )
    return {"lines": [line for _, line in heapq.merge(*orders, key=lambda entry: entry[0])], "earlier": False}
