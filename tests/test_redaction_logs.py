"""What reaches the server's log.  `test_tool_contract.py` has what reaches a client."""

import io
import logging
import os
import subprocess
import sys

import pytest
from docker.errors import DockerException
from mcp.server.mcpserver.exceptions import ToolError

from docker_mcp._actions import Tool, action
from docker_mcp._call import Route
from docker_mcp._output import Result
from docker_mcp.redaction import logs, settings, wire
from docker_mcp.redaction.redactor import Redactor

SECRET = "s3cr3t-" + "q7Zk1" * 3


@pytest.fixture
def log(monkeypatch):
    """All that a handler writes, with redaction on and one credential known."""
    monkeypatch.setattr(settings, "_global", True)
    redactor = Redactor()
    redactor.remember(SECRET, "default")
    monkeypatch.setattr(logs, "REDACTOR", redactor)
    monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", lambda self: None)
    before = logging.getLogRecordFactory()
    logs.redact_the_log()
    written = io.StringIO()
    handler = logging.StreamHandler(written)
    logging.getLogger().addHandler(handler)
    yield written
    logging.getLogger().removeHandler(handler)
    logging.setLogRecordFactory(before)


@pytest.mark.parametrize("name", ["docker_mcp.x", "docker_mcp.redaction", "paramiko.transport", "mcp.server"])
def test_a_credential_in_any_librarys_message_is_replaced(log, name):
    logging.getLogger(name).warning("sent %s, and password=%s", SECRET, "hunter2xyz")
    assert log.getvalue().count("[REDACTED:") == 2
    assert SECRET not in log.getvalue() and "hunter2xyz" not in log.getvalue()


def test_an_unexpected_failures_text_is_redacted_with_its_cause_and_the_traceback_kept(log):
    @action()
    def fails(host: str | None) -> Result:
        try:
            raise KeyError(f"cause {SECRET}")
        except KeyError as exc:
            raise ZeroDivisionError(f"bad {SECRET}") from exc

    with pytest.raises(ToolError, match="failed unexpectedly: ZeroDivisionError"):
        Route(Tool("container", "", "", {"list": fails}))(action="list", host=None)
    text = log.getvalue()
    assert SECRET not in text
    assert "ZeroDivisionError: bad [REDACTED:" in text and "KeyError: 'cause [REDACTED:" in text
    assert "in fails" in text, "where it failed is what the log is for"


def test_no_handler_is_given_the_exception_itself(log):
    # One that writes tracebacks its own way would write this one's text again.
    try:
        raise KeyError(SECRET)
    except KeyError as exc:
        info = (type(exc), exc, exc.__traceback__)
    record = logging.getLogRecordFactory()("x", logging.INFO, "f", 1, "m", (), info)
    assert record.exc_info is None
    assert "KeyError: '[REDACTED:" in (record.exc_text or "")


def test_the_server_redacts_its_log_from_the_start():
    code = (
        "import logging, docker_mcp\n"
        "docker_mcp.mcp.run = lambda **_: logging.getLogger('any').error('--password hunter2xyz')\n"
        "docker_mcp.main()"
    )
    env = {name: value for name, value in os.environ.items() if not name.startswith("DOCKER_MCP_SERVER_")}
    for switch, shown in (("1", False), ("0", True)):
        child = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
            # Nowhere, so no daemon is needed.
            env=env | {"DOCKER_MCP_SERVER_REDACT": switch, "DOCKER_HOST": "tcp://127.0.0.1:1"},
        )
        assert "--password" in child.stderr, child.stderr
        assert ("hunter2xyz" in child.stderr) is shown


def test_a_stack_is_redacted(log):
    record = logging.getLogRecordFactory()("x", logging.INFO, "f", 1, "m", (), None, "f", f"stack {SECRET}")
    assert SECRET not in (record.stack_info or "")


def test_what_cannot_be_redacted_is_withheld_and_fails_nothing(log, monkeypatch):
    def broken(text, host):
        raise RuntimeError(text)

    monkeypatch.setattr(logs.REDACTOR, "redact", broken)
    logging.getLogger("x").error("bad %s", SECRET)
    assert log.getvalue() == "(log text withheld, as it could not be redacted: RuntimeError)\n"


def test_a_message_that_does_not_fit_its_arguments_does_not_show_them(log, capsys):
    logging.getLogger("x").error("bad %d", SECRET)
    assert "could not be put together: TypeError" in log.getvalue()
    assert SECRET not in capsys.readouterr().err


def test_the_store_can_say_it_is_full_when_nothing_more_can_be_redacted(log, monkeypatch):
    monkeypatch.setattr(logs.REDACTOR, "budget_reached", lambda: True)
    logging.getLogger("docker_mcp.redaction.store").error("reached its overall budget of %d bytes", 5)
    logging.getLogger("x").error("other")
    assert log.getvalue().splitlines() == [
        "reached its overall budget of 5 bytes",
        "(log text withheld, as it could not be redacted: RedactionBudgetError)",
    ]


def test_with_redaction_off_the_log_is_as_written(log, monkeypatch):
    monkeypatch.setattr(settings, "_global", False)
    logging.getLogger("x").error("bad %s", SECRET, exc_info=DockerException("why"))
    assert f"bad {SECRET}\n" in log.getvalue() and "DockerException: why" in log.getvalue()
