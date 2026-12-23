"""Redacting the server's own log, which credentials must reach no more than a client.

An error's text or traceback can quote what Docker sent.  So every record is redacted as it is made, whichever
library makes it and whatever handles it, rather than at each place that logs.
"""

import logging
import traceback
from typing import Any

from docker_mcp.redaction import settings
from docker_mcp.redaction.store import logger as _store_logger
from docker_mcp.redaction.wire import REDACTOR


def redacted(text: str) -> str:
    """Text for the log, with credentials replaced while any host is redacted.

    A record does not say which host it is about, so it is redacted if any is.

    Args:
        text: the text

    Returns:
        str: the text to log, or why it is withheld when it could not be redacted
    """
    hosts = settings.redacted_hosts()
    if not hosts:
        return text
    try:
        # What was read from one host is recognised whichever is named here.
        return REDACTOR.redact(text, hosts[0])
    except Exception as exc:
        # Logging must not fail a call, and the text cannot be shown.
        return f"(log text withheld, as it could not be redacted: {type(exc).__name__})"


def _record(name: str, *args: Any, **kwargs: Any) -> logging.LogRecord:
    record = logging.LogRecord(name, *args, **kwargs)
    if name == _store_logger.name:
        # Counts and host labels only, and logged when it can redact nothing more.
        return record
    try:
        message = record.getMessage()
    except Exception as exc:
        message = f"(a log message could not be put together: {type(exc).__name__})"
    record.msg, record.args = redacted(message), None
    if record.exc_info:
        record.exc_text = redacted("".join(traceback.format_exception(*record.exc_info)).rstrip("\n"))
        # A handler given the exception would write its text again.
        record.exc_info = None
    if record.stack_info:
        record.stack_info = redacted(record.stack_info)
    return record


def redact_the_log() -> None:
    """Redact every log record made from now on.  Called at startup."""
    logging.setLogRecordFactory(_record)
