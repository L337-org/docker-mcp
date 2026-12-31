"""How every tool shows log lines, whatever wrote them."""

import re
from collections.abc import Iterable
from typing import Annotated, NotRequired, TypedDict

from pydantic import Field

from docker_mcp._output import Rows
from docker_mcp._words import written
from docker_mcp.backend._log_lines import LogLine, LogReading

_ERROR_LINE = re.compile(
    r"(?i:\b(?:err|errors?|fatal|panic|exceptions?|critical|crit|emerg|traceback|fail|failed|failure)\b)"
    # A class name, such as ConnectionError.
    r"|[a-z](?:Error|Exception)\b"
    # What programs, shells and the kernel say went wrong without any of those words.
    r"|(?i:\b(?:denied|refused|killed|aborted|segmentation fault|core dumped|out of memory|timed out|gave up)\b)"
    r"|(?i:\b(?:no such (?:file|host|device)|not found|cannot|can(?:'|no)?t|could(?: not|n't)|unable to)\b)"
)
_WARNING_LINE = re.compile(r"(?i:\bwarn(?:ing)?\b)")
# Only stderr is marked, as most lines are not from it.  By its whole name, since much of what goes there is no error.
_STDERR = "stderr: "
_SHOWN_FROM_STDERR = re.compile(rf"^(\d{{4}}-\d\d-\S+Z )?{_STDERR}")


class Logs(Rows):  # noqa: DOC601,DOC603
    """Log lines, oldest first."""

    lines: list[str]
    first_at: NotRequired[Annotated[str, Field(description="When the first line read was written")]]
    last_at: NotRequired[Annotated[str, Field(description="When the last line read was written")]]
    earlier_lines: NotRequired[Annotated[bool, Field(description="There are lines before these: raise `tail`")]]
    whole_log: NotRequired[Annotated[bool, Field(description="Present when every line Docker has was read")]]
    like_errors: NotRequired[
        Annotated[list[str], Field(description="When nothing matched: the last that look like errors or warnings")]
    ]


class ErrorLine(TypedDict):  # noqa: DOC601,DOC603
    """A log line that looks like an error."""

    error: str


def _time_of(line: LogLine) -> str:
    return f"{written(line['at'])} " if "at" in line else ""


def _from_stderr(line: LogLine) -> str:
    return _STDERR if line["stream"] == "stderr" else ""


def as_written(line: str) -> str:
    """A line `shown` gave, without the mark for stderr: what a search looks in, so that "err" does not find them all.

    Args:
        line: the line as shown

    Returns:
        str: the line, still with its time where that was shown
    """
    return _SHOWN_FROM_STDERR.sub(lambda mark: mark[1] or "", line, count=1) if _STDERR in line else line


def shown(reading: LogReading, timestamps: bool, *, mark_stderr: bool = True) -> Logs:
    """A log as a `logs` action gives it.

    Args:
        reading: the lines read
        timestamps: start each line with its time
        mark_stderr: start each line from stderr with `stderr: `; needless where only one stream was asked for

    Returns:
        Logs: the lines, with when the first and last were written
    """
    lines = [
        (_time_of(line) if timestamps else "") + (_from_stderr(line) if mark_stderr else "") + line["text"]
        for line in reading["lines"]
    ]
    result = Logs(lines=lines)
    times = [text for line in reading["lines"] if (text := written(line.get("at")))]
    if times:
        result["first_at"], result["last_at"] = times[0], times[-1]
    if reading["earlier"]:
        result["earlier_lines"] = True
    return result


def shortened(text: str, most: int) -> str:
    """Text cut to a length, saying how much was cut.

    Args:
        text: the text
        most: how many characters to keep

    Returns:
        str: the text, whole where it fits
    """
    more = len(text) - most
    return text if more <= 0 else f"{text[:most]}... ({more} more characters)"


def last_lines(lines: list[str], most: int, chars: int) -> list[str]:
    """The end of a command's output, for an error to carry.

    Args:
        lines: all of it
        most: how many lines to give
        chars: how many characters to give

    Returns:
        list: as many of the last lines as fit, or the end of the last where that alone does not
    """
    kept, room = [], chars
    for line in reversed(lines[-most:]):
        if len(line) > room:
            break
        kept.insert(0, line)
        room -= len(line) + 1
    return kept or [shortened(line, chars) for line in lines[-1:]]


def looks_like_an_error(text: str) -> bool:
    """Whether a log line reads like an error.

    Args:
        text: the whole line, since what says so may be anywhere in it

    Returns:
        bool: whether it does
    """
    return bool(_ERROR_LINE.search(text))


def last_like_errors(lines: Iterable[str], most: int, count: int) -> list[str]:
    """The last lines that look like errors and the last like warnings, to offer where a search found nothing.

    Args:
        lines: the lines as `shown` gave them
        most: how many characters of each to keep
        count: how many lines of each kind to give, so that many of one do not push out the other

    Returns:
        list: those lines, oldest first
    """
    errors: list[tuple[int, str]] = []
    warnings: list[tuple[int, str]] = []
    for at, line in enumerate(lines):
        if looks_like_an_error(text := as_written(line)):
            errors.append((at, line))
        elif _WARNING_LINE.search(text):
            warnings.append((at, line))
    return [shortened(line, most) for _, line in sorted(errors[-count:] + warnings[-count:])]


def errors_marked(lines: Iterable[LogLine], most: int) -> list[str | ErrorLine]:
    """Log lines for a diagnosis: each cut to a length and given its time, to set beside the events.

    Those from stderr are marked, and those that look like errors.

    Args:
        lines: the lines
        most: how many characters of each to keep

    Returns:
        list: each line, as `{"error": line}` where it looks like one
    """
    marked: list[str | ErrorLine] = []
    for line in lines:
        text = _time_of(line) + _from_stderr(line) + shortened(line["text"], most)
        # Judged whole, since what says it is an error may be in the part cut off.
        marked.append(ErrorLine(error=text) if looks_like_an_error(line["text"]) else text)
    return marked
