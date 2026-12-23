"""Tests for the SSH remote-exec primitives in `docker_mcp.backend._ssh_proxy`.

Split out from `test_ssh_proxy.py`, which covers the dial-stdio proxy (the other, older mechanism
in that module). Follows the same conventions: paramiko is never really contacted — `SSHClient` is
patched wholesale, or a fake channel is injected — and the generated shell script is additionally
executed through the *real* `/bin/sh`, since its correctness is entirely about shell semantics that
a mock cannot verify.
"""

import contextlib
import io
import logging
import os
import pathlib
import posixpath
import re
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import time
import unittest.mock
from typing import cast

import paramiko
import pytest

from docker_mcp.backend._ssh_proxy import (
    _REMOTE_TERM_GRACE_SECONDS,
    _REMOTE_TIMEOUT_EXIT_CODE,
    PosixDialect,
    RemoteDialectKind,
    _clear_dialect_cache,
    _enforce_stage_limits,
    _is_remote_timeout,
    _tar_local_tree,
    detect_remote_dialect,
    encode_env_value,
    exec_remote,
    get_dialect,
    parse_ssh_url,
    remote_staging_session,
    run_remote_exec,
)
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError

_CAP = 1_048_576  # per-stream output cap used by tests that don't care about truncation


@pytest.fixture(autouse=True)
def _clear_caches():
    """Dialect detection is TTL-cached per host; isolate every test from its neighbours."""
    _clear_dialect_cache()
    yield
    _clear_dialect_cache()


class FakeChannel:
    """
    Minimal `paramiko.Channel` stand-in for the exec path.

    Serves stdout/stderr in scripted chunks so a test can interleave them, and only reports the exit
    status once both are drained (mirroring a real channel, where output precedes completion).
    """

    def __init__(self, *, stdout=(), stderr=(), exit_status=0, exit_ready_immediately=False):
        self.stdout_chunks = list(stdout)
        self.stderr_chunks = list(stderr)
        self._exit_status = exit_status
        self._exit_ready_immediately = exit_ready_immediately
        self.executed: str | None = None
        self.closed = False
        self.timeout: float | None = None
        # `Channel.sendall(s)` and `Channel.shutdown_write()`, as in the installed paramiko.
        self.sent = b""
        self.write_shut = False

    def settimeout(self, value):
        self.timeout = value

    def exec_command(self, command):
        self.executed = command

    def sendall(self, data):
        self.sent += data

    def shutdown_write(self):
        self.write_shut = True

    def recv_ready(self):
        return bool(self.stdout_chunks)

    def recv_stderr_ready(self):
        return bool(self.stderr_chunks)

    def recv(self, _n):
        return self.stdout_chunks.pop(0)

    def recv_stderr(self, _n):
        return self.stderr_chunks.pop(0)

    def exit_status_ready(self):
        if self._exit_ready_immediately:
            return True
        return not self.stdout_chunks and not self.stderr_chunks

    def recv_exit_status(self):
        return self._exit_status

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, channel):
        self.channel = channel

    def open_session(self):
        return self.channel


class FakeSshClient:
    def __init__(self, channel, *, transport=True):
        self._transport = FakeTransport(channel) if transport else None
        self.closed = False

    def get_transport(self):
        return self._transport

    def close(self):
        self.closed = True


def fake_client(channel, *, transport: bool = True) -> paramiko.SSHClient:
    """A FakeSshClient typed as the real thing, so these tests type-check without littering casts."""
    return cast(paramiko.SSHClient, FakeSshClient(channel, transport=transport))


# --- PosixDialect.wrap_with_timeout: script construction -----------------------------------------


def _script_body(argv, *, timeout, cwd=None) -> str:
    """
    The inner shell script, recovered from the `sh -c '<script>'` wrapper.

    Assertions must run against this rather than the wrapper string: the whole script is one quoted
    argument, so every single quote inside it appears as `'"'"'` in the outer form and a naive
    substring check either fails or (worse) passes for the wrong reason.
    """
    parts = shlex.split(PosixDialect().wrap_with_timeout(argv, timeout=timeout, cwd=cwd))
    assert parts[:2] == ["sh", "-c"], parts
    return parts[2]


def test_cwd_is_its_own_statement_never_joined_with_and():
    """
    Regression guard for the orphaned-remote-process bug.

    `cd X && cmd &` makes the whole AND-list one async job, so `$!` is the subshell's pid and killing
    it leaves the real command alive and reparented to init. Nothing fails visibly until a call times
    out, so the shape is pinned here rather than left to a functional test to notice.
    """
    for cwd in ("/srv/app", "/srv/my app"):
        body = _script_body(["docker", "ps"], timeout=30, cwd=cwd)
        cd_line = f"cd {shlex.quote(cwd)} || exit 127"
        assert cd_line in body.splitlines()
        # The backgrounded job is the command itself, on its own line — not tacked onto the cd.
        assert "docker ps & pid=$!" in body.splitlines()
        assert "&&" not in cd_line


def test_no_cd_statement_when_cwd_is_none():
    assert "cd " not in _script_body(["docker", "ps"], timeout=5)


def test_timeout_is_rounded_up_with_a_one_second_floor():
    """The deadline is the watchdog's loop bound (it counts one-second sleeps), rounded up because
    `sleep` takes whole seconds portably, with a floor of 1 so a sub-second timeout still waits."""
    assert 'while [ "$i" -lt 31 ]' in _script_body(["true"], timeout=30.2)
    assert 'while [ "$i" -lt 1 ]' in _script_body(["true"], timeout=0.1)


def test_argv_is_shell_quoted_not_concatenated():
    body = _script_body(["docker", "run", "a b; rm -rf /", "$HOME"], timeout=5)
    assert "'a b; rm -rf /'" in body
    assert "'$HOME'" in body


def test_reap_notice_is_suppressed_around_the_wait():
    """The shell's async "Terminated" job notice would otherwise land in the command's captured
    stderr when the watchdog kills it. A brace group, not a subshell, so `ec=$?` survives."""
    body = _script_body(["true"], timeout=5)
    assert "{ wait $pid; ec=$?; } 2>/dev/null" in body


def test_watchdog_stdio_is_detached_from_the_commands_streams():
    """A watchdog still holding the command's stdout/stderr keeps the stream open after the command
    has gone, which a consumer waiting for EOF sees as a hang."""
    body = _script_body(["true"], timeout=5)
    assert ">/dev/null 2>&1 &" in body


def test_watchdog_self_terminates_rather_than_being_killed():
    """
    Regression guard for a stray `sleep` on the remote host, one per call.

    A single `sleep <timeout>` cannot be cleaned up portably: killing the subshell that owns it leaves
    the `sleep` orphaned (verified on Linux/dash — one stray alive for the rest of the timeout window,
    which is 30 minutes for a build), and `set -m` plus `kill -- -$wpid` to reach the child hangs on a
    shell with no controlling terminal, which is what an SSH exec channel provides. So the watchdog
    counts in one-second sleeps and exits as soon as the command is gone, and nothing kills it.
    """
    body = _script_body(["true"], timeout=5)
    assert "kill $wpid" not in body  # nothing kills the watchdog any more
    assert "wpid" not in body  # so its pid is never even recorded
    watchdog = next(line for line in body.splitlines() if "printf t" in line)
    assert 'while [ "$i" -lt 5 ]' in watchdog  # counts to the timeout
    assert "sleep 1;" in watchdog  # in short sleeps, so a stray cannot outlive the call by long
    assert "kill -0 $pid 2>/dev/null || exit 0" in watchdog  # gives up once the command is gone


def test_watchdog_escalates_from_sigterm_to_sigkill():
    """
    SIGTERM first so the docker CLI can clean up, then SIGKILL so the timeout is a real guarantee.

    The local path is not a precedent for stopping at SIGTERM, as this once claimed: CPython's
    `subprocess.run(timeout=...)` calls `Popen.kill()`, which is SIGKILL on POSIX. Without escalation
    a command that traps or ignores SIGTERM outlives its own timeout while the caller is released.
    """
    watchdog = next(line for line in _script_body(["true"], timeout=5).splitlines() if "printf t" in line)
    assert watchdog.index("kill $pid") < watchdog.index("kill -9 $pid"), watchdog
    assert f"sleep {_REMOTE_TERM_GRACE_SECONDS}; kill -9 $pid" in watchdog


def test_timeout_is_reported_via_a_marker_not_the_signal_status():
    """A marker written only when the command was alive at the deadline, so a timeout is
    distinguishable from any other non-zero exit (143 would be indistinguishable from any SIGTERM
    death)."""
    body = _script_body(["true"], timeout=5)
    assert f'[ -s "$m" ] && ec={_REMOTE_TIMEOUT_EXIT_CODE}' in body


def test_marker_is_written_before_the_kill_not_after():
    """
    Race regression guard.

    The kill is what releases the main shell from `wait $pid`, and the main shell then kills the
    watchdog — so writing the marker *after* the kill leaves a window where the watchdog dies before
    the `printf` lands, and a genuine timeout is misreported as a plain SIGTERM death (observed as an
    intermittent 143). Writing it first means the main shell is provably still blocked.
    """
    body = _script_body(["true"], timeout=5)
    watchdog = next(line for line in body.splitlines() if "printf t" in line)
    assert watchdog.index('printf t >"$m"') < watchdog.index("kill $pid"), watchdog
    # Guarded on the command still being alive, so a command that already exited is not marked.
    assert "kill -0 $pid" in watchdog


def test_mktemp_failure_aborts_before_running_the_command():
    """
    A silent `mktemp` failure would misreport timeouts, not merely lose the marker.

    With `m` empty the marker write fails while the kill still happens, so a genuine timeout returns a
    plain SIGTERM status and is reported as an ordinary failure — verified as rc=143 instead of the
    sentinel. Exit 125 follows GNU `timeout`'s convention for "the wrapper itself could not run".
    """
    body = _script_body(["true"], timeout=5)
    mktemp_line = next(line for line in body.splitlines() if "mktemp" in line)
    assert "|| {" in mktemp_line
    assert "exit 125" in mktemp_line
    assert "cannot create a temp file" in mktemp_line  # says why, on stderr


def test_mktemp_is_given_an_explicit_template():
    """The bare `mktemp` form is accepted by macOS but rejected by FreeBSD/OpenBSD/NetBSD, which
    require a template — there it would fail before running argv at all, on hosts this dialect
    claims to support."""
    body = _script_body(["true"], timeout=5)
    assert 'mktemp "${TMPDIR:-/tmp}/docker-mcp-server.XXXXXXXX"' in body


def test_marker_is_removed_on_any_exit_not_just_the_happy_path():
    """The `cd` failure path returns without reaching the end of the script, and a dropped channel
    has sshd signal the shell — both stranded the marker in the remote temp dir before the trap."""
    cwd = "/srv/app"
    lines = _script_body(["true"], timeout=5, cwd=cwd).splitlines()
    trap = "trap 'rm -f \"$m\"' EXIT HUP INT TERM"
    assert trap in lines
    # The trap must be armed before anything that can exit early, or it cannot cover it.
    assert lines.index(trap) < lines.index(f"cd {shlex.quote(cwd)} || exit 127")


# --- argument validation -------------------------------------------------------------------------


@pytest.mark.parametrize("timeout", [0, -1, -0.5])
def test_non_positive_timeout_matches_the_local_backends_behaviour(timeout):
    """
    `subprocess.run` raises TimeoutExpired immediately for these values and never lets the command
    complete. Without this check the watchdog's one-second floor would quietly grant a second of
    runtime instead, so a mutating command would actually execute where the local backend refused it.
    """
    channel = FakeChannel(stdout=[b"must not run"])
    with pytest.raises(subprocess.TimeoutExpired):
        exec_remote(fake_client(channel), ["docker", "compose", "down"], max_output_bytes=_CAP, timeout=timeout)
    assert channel.executed is None, "the command must not reach the remote host"


def test_empty_argv_is_rejected():
    """The wrapper interpolates the joined argv, so an empty one emits a bare `& pid=$!` and the remote
    shell dies with a syntax error — a caller bug must not surface as a broken wrapper script."""
    channel = FakeChannel(stdout=[b"x"])
    with pytest.raises(ValueError, match="at least the binary"):
        exec_remote(fake_client(channel), [], max_output_bytes=_CAP, timeout=5)
    assert channel.executed is None


def test_negative_output_cap_is_rejected():
    channel = FakeChannel(stdout=[b"x"])
    with pytest.raises(ValueError, match="must not be negative"):
        exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=-1, timeout=5)
    assert channel.executed is None


def test_run_remote_exec_validates_before_opening_a_connection(monkeypatch):
    """Rejecting the caller's own arguments must not cost an SSH handshake first."""
    connected = []
    monkeypatch.setattr(
        "docker_mcp.backend._ssh_proxy.connect_ssh_client",
        lambda *a, **k: connected.append(True),  # pyright: ignore[reportUnknownLambdaType]
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_remote_exec("ssh://h", ["docker", "ps"], max_output_bytes=_CAP, timeout=0)
    assert not connected, "connected before validating its arguments"


# --- timeout attribution -------------------------------------------------------------------------


@contextlib.contextmanager
def _clock_advanced_past_the_watchdog():
    """
    Make an instant fake channel look like it ran long enough for the watchdog to have fired.

    Attribution deliberately requires corroborating elapsed time, so a fake that returns immediately
    is (correctly) not a timeout. Driving the clock is how a test exercises the raising path without
    a degenerate timeout value that would sidestep the very check under test.
    """
    calls = iter([0.0])  # first reading is the start; every later reading is far in the future

    def fake_monotonic():
        return next(calls, 10_000.0)

    with unittest.mock.patch("docker_mcp.backend._ssh_proxy.time.monotonic", fake_monotonic):
        yield


def test_timeout_attribution_uses_the_watchdogs_sleep_not_the_raw_timeout():
    """
    The two differ whenever the timeout is not a whole number of seconds, and the gap is not benign.

    At `timeout=30.2` the watchdog cannot fire before 31s, so comparing against 30.2 would misattribute
    a sentinel exit at 30.5s; at `timeout=0.1` the raw threshold goes negative and would misattribute
    *every* sentinel exit, including an instant one.
    """
    # Sub-second timeout: the watchdog still sleeps its 1s floor, so nothing quicker is a timeout.
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=0.02, timeout=0.1) is False
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=0.5, timeout=0.1) is False
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=1.0, timeout=0.1) is True
    # Fractional timeout: the deadline is the rounded-up 31s, not 30.2s.
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=30.5, timeout=30.2) is False
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=31.0, timeout=30.2) is True


def test_timeout_attribution_requires_the_full_budget_to_have_elapsed():
    """
    The sentinel exit code alone must not decide it.

    `docker run`/`compose run` propagate the *container's* status, so a container may legitimately
    exit with the sentinel code — no exit code is collision-proof. Corroborating elapsed time keeps
    such a command an ordinary failure instead of a spurious TimeoutExpired.
    """
    # Genuine timeout: ran its whole budget.
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=30.0, timeout=30.0) is True
    # Same status, but finished early — a real exit status, not a timeout.
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=0.4, timeout=30.0) is False
    # Any other status is never a timeout, however long it ran.
    assert _is_remote_timeout(0, elapsed=99.0, timeout=30.0) is False
    assert _is_remote_timeout(143, elapsed=99.0, timeout=30.0) is False


def test_timeout_attribution_tolerates_sub_second_measurement_noise():
    """A 1s timeout elapses at just under 1s often enough that an exact comparison would flap."""
    assert _is_remote_timeout(_REMOTE_TIMEOUT_EXIT_CODE, elapsed=0.99, timeout=1.0) is True


def test_exec_remote_reports_an_early_sentinel_exit_as_an_ordinary_failure():
    """End to end for the collision case: the status is returned, not raised as a timeout."""
    channel = FakeChannel(stdout=[b"container said no"], exit_status=_REMOTE_TIMEOUT_EXIT_CODE)
    result = exec_remote(fake_client(channel), ["docker", "run", "img"], max_output_bytes=_CAP, timeout=600)
    assert result.returncode == _REMOTE_TIMEOUT_EXIT_CODE
    assert result.stdout == b"container said no"


# --- PosixDialect: behaviour through a real shell -------------------------------------------------
#
# The script's correctness is shell semantics, which no mock can check. These run it for real.

pytestmark_posix = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX /bin/sh")


# Deliberately odd sleep durations, so a `pgrep` for one cannot plausibly match an unrelated process
# on a developer machine or a concurrently running test. Matches are additionally diffed against a
# pre-existing snapshot rather than trusted outright.
_WATCHDOG_MARKER_SECONDS = 4517
_GRANDCHILD_MARKER_SECONDS = 4519
# How long the watchdog may legitimately take to notice the command has gone. It ticks once a second,
# so it is normally alive when the call returns; this bounds "promptly exits" without asserting an
# impossible zero.
_WATCHDOG_EXIT_GRACE_SECONDS = 10.0


def _processes_naming(seconds: int) -> list[str]:
    """
    Pids whose command line names this timeout, via pgrep. Empty when pgrep finds nothing (exit 1).

    Matches two shapes on purpose, because the watchdog's footprint changed and both are worth
    catching. `-lt <seconds>` finds the watchdog subshell, whose argv is the whole wrapper script —
    that is what a lingering watchdog looks like today. `sleep <seconds>` finds the single long sleep
    the watchdog used to be, which is the regression this most needs to catch: it leaked one stray per
    call on Linux for the remainder of the timeout window.

    Both were confirmed against `/proc` on dash. Probing only `sleep <seconds>` — as this helper did
    when the watchdog was one long sleep — silently matches nothing under the current implementation,
    making its caller vacuous. The watchdog's own `sleep 1` is deliberately not matched: it is
    indistinguishable from any other second-long sleep on the machine.

    Skips the calling test when `pgrep` is absent — it is not in a minimal container image, and an
    unavailable probe should not look like a failing assertion.
    """
    probe = ["pgrep", "-f", f"sleep {seconds}|-lt {seconds}"]
    try:
        completed = subprocess.run(probe, capture_output=True, text=True, check=False)  # noqa: S603
    except (FileNotFoundError, PermissionError) as exc:
        pytest.skip(f"pgrep unavailable, cannot inspect stray processes: {exc}")
    return completed.stdout.split()


def _run_script(argv, *, timeout, cwd=None, capture_timeout=30):
    script = PosixDialect().wrap_with_timeout(argv, timeout=timeout, cwd=cwd)
    return subprocess.run(  # noqa: S603 — fixed argv, no shell; the script itself is under test
        ["/bin/sh", "-c", script], capture_output=True, text=True, timeout=capture_timeout, check=False
    )


@pytestmark_posix
def test_real_shell_preserves_exit_status_and_streams():
    result = _run_script(["sh", "-c", "echo out; echo err >&2; exit 7"], timeout=30)
    assert result.returncode == 7
    assert result.stdout.strip() == "out"
    # Exactly the command's own stderr — no shell job-reap notice mixed in.
    assert result.stderr.strip() == "err"


@pytestmark_posix
def test_real_shell_reports_timeout_exit_code_and_kills_the_command():
    # `exec` so the killed process is the leaf. Without it the shell would fork `sleep` as a child
    # that survives the SIGTERM to its parent and keeps holding this capture's pipes — the documented
    # direct-child-only limitation (identical on the local subprocess path), not something under test
    # here; `test_real_shell_grandchildren_are_a_known_limitation` covers that explicitly.
    result = _run_script(["sh", "-c", "echo pre >&2; exec sleep 60"], timeout=1, capture_timeout=15)
    assert result.returncode == _REMOTE_TIMEOUT_EXIT_CODE
    assert "pre" in result.stderr  # the command's own output up to the kill is kept
    assert "Terminated" not in result.stderr


@pytestmark_posix
def test_real_shell_returns_promptly_when_the_command_beats_a_long_timeout():
    """The watchdog's stdio is detached, so a fast command with a long timeout must not keep the
    caller's captured streams open waiting for an orphaned `sleep` to finish."""
    result = _run_script(["true"], timeout=120, capture_timeout=10)
    assert result.returncode == 0


@pytestmark_posix
def test_real_shell_grandchildren_are_a_known_limitation():
    """
    Pins the accepted limitation rather than pretending it away: the watchdog SIGTERMs only the
    direct child, so a process the command itself forked survives and keeps the streams open.

    `subprocess.run(capture_output=True)` waits for EOF and so blocks here — which is exactly why
    `_drain_exec_channel` keys completion on the exit status instead, making the real remote path
    return promptly where this local-style capture cannot. The local `run_docker` path has the
    identical limitation, so it is parity, not a regression.
    """
    # A duration nothing else plausibly uses, so the cleanup below cannot match another process. It
    # is reaped by the pids this test's own probe found — never by a `pkill -f` pattern, which would
    # signal unrelated processes on a developer's machine.
    with pytest.raises(subprocess.TimeoutExpired):
        _run_script(["sh", "-c", f"sleep {_GRANDCHILD_MARKER_SECONDS} & wait"], timeout=1, capture_timeout=4)
    for pid in _processes_naming(_GRANDCHILD_MARKER_SECONDS):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(int(pid), signal.SIGKILL)


@pytestmark_posix
def test_real_shell_honours_cwd_and_refuses_an_unreachable_one():
    assert _run_script(["pwd"], timeout=30, cwd="/tmp").stdout.strip().endswith("/tmp")
    refused = _run_script(["echo", "must-not-run"], timeout=30, cwd="/no-such-dir-zzz")
    assert refused.returncode == 127
    assert "must-not-run" not in refused.stdout


@pytestmark_posix
def test_real_shell_kills_a_command_that_ignores_sigterm():
    """
    The case the old "same as subprocess.run" claim got wrong.

    A command trapping SIGTERM survives the watchdog's first signal. Locally that cannot happen —
    `subprocess.run` uses SIGKILL — so without escalation the remote path had the weaker guarantee:
    the caller would be released by the local deadline while the remote command kept running.
    """
    # `trap '' TERM` ignores SIGTERM outright; only SIGKILL can end this.
    result = _run_script(
        ["sh", "-c", "trap '' TERM; while :; do sleep 1; done"],
        timeout=1,
        capture_timeout=30,
    )
    # Killed by SIGKILL (128+9) rather than exiting on its own, and still attributed as a timeout via
    # the marker the watchdog wrote before signalling.
    assert result.returncode in (_REMOTE_TIMEOUT_EXIT_CODE, 137), result.returncode


@pytestmark_posix
def test_real_shell_mktemp_failure_exits_125_without_running_argv():
    """The command must not run at all when the wrapper cannot set up its marker, since without one a
    genuine timeout is indistinguishable from an ordinary SIGTERM exit."""
    canary = "/tmp/docker-mcp-mktemp-canary"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(canary)
    script = PosixDialect().wrap_with_timeout(["touch", canary], timeout=5)
    # Shadow mktemp so it fails, exactly as an absent binary or unwritable TMPDIR would. The function
    # definition is POSIX, and shadowing an external command this way is honoured by dash, busybox ash
    # and macOS sh alike (verified) — so this runs under /bin/sh like every other real-shell test here,
    # rather than depending on bash, which a minimal image such as Alpine does not ship at all.
    result = subprocess.run(  # noqa: S603 — fixed argv, no shell; the script itself is under test
        ["/bin/sh", "-c", "mktemp() { return 1; }\n" + shlex.split(script)[2]],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 125
    assert "cannot create a temp file" in result.stderr
    assert not os.path.exists(canary), "argv ran despite the wrapper being unable to set itself up"


@pytestmark_posix
def test_real_shell_leaves_no_marker_file_behind(tmp_path, monkeypatch):
    """Covers the happy path and the early-`cd`-failure path, which used to strand its marker."""
    # A directory of its own: in the shared one, another test run's live marker looks like a stray.
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    _run_script(["true"], timeout=5)
    _run_script(["echo", "x"], timeout=5, cwd="/no-such-dir-zzz")
    _run_script(["sh", "-c", "exec sleep 30"], timeout=1, capture_timeout=15)  # timeout path
    assert list(tmp_path.iterdir()) == []


@pytestmark_posix
def test_real_shell_watchdog_does_not_outlive_the_call_for_long():
    """
    A watchdog armed for 4517s must not still be around long after a command that took no time.

    Asserting zero *immediately* would be wrong, not merely flaky: the watchdog is legitimately still
    mid-`sleep 1` when the call returns (confirmed against `/proc` on dash), and only notices the
    command has gone on its next tick. The guarantee worth testing is that it exits promptly rather
    than living for the whole timeout window — which is exactly what leaked one stray per call before.

    Note this bites on Linux, not on macOS: the leak it guards is dash's, and bash cleans up the same
    construct. Reverting the fix locally leaves this test green, so a passing run here is not evidence
    the guard works — CI's Linux job is what exercises it. That asymmetry is precisely how the leak
    reached CI in the first place.
    """
    # Diff against pre-existing matches so an unrelated process cannot fail this; the duration is also
    # deliberately implausible, making a collision unlikely to begin with.
    before = set(_processes_naming(_WATCHDOG_MARKER_SECONDS))
    result = _run_script(["true"], timeout=_WATCHDOG_MARKER_SECONDS, capture_timeout=15)
    assert result.returncode == 0

    deadline = time.monotonic() + _WATCHDOG_EXIT_GRACE_SECONDS
    leaked = set(_processes_naming(_WATCHDOG_MARKER_SECONDS)) - before
    while leaked and time.monotonic() < deadline:
        time.sleep(0.25)
        leaked = set(_processes_naming(_WATCHDOG_MARKER_SECONDS)) - before
    for pid in leaked:  # don't leave our own strays behind if the assertion is about to fail
        with contextlib.suppress(ProcessLookupError, PermissionError, ValueError):
            os.kill(int(pid), signal.SIGKILL)
    assert not leaked, (
        f"watchdog still alive {_WATCHDOG_EXIT_GRACE_SECONDS}s after the command finished: {sorted(leaked)}"
    )


@pytestmark_posix
def test_real_shell_quoting_blocks_metacharacter_injection():
    result = _run_script(["sh", "-c", 'printf "%s" "$1"', "x", 'a"b;touch /tmp/pwned-$$'], timeout=30)
    assert result.stdout == 'a"b;touch /tmp/pwned-$$'


# --- URL scheme validation -----------------------------------------------------------------------


@pytest.mark.parametrize("url", ["tcp://10.0.0.5:2375", "unix:///var/run/docker.sock", "npipe:////./pipe/x", ""])
def test_non_ssh_urls_are_rejected_before_any_connection_attempt(url):
    """
    A wrong scheme was parsed as if it were ssh://: `tcp://10.0.0.5:2375` yielded a plausible target
    and would be attempted as SSH on port 2375, failing with advice about keys and known_hosts for
    what is really a caller bug. Checked in `parse_ssh_url`, so both the dial-stdio proxy and the
    remote-exec fallback are covered at the one place that already validates the URL.
    """
    with pytest.raises(ValueError, match="Expected an ssh:// URL"):
        parse_ssh_url(url)


def test_ssh_urls_still_parse():
    target = parse_ssh_url("ssh://bob@example.com:2222")
    assert (target.hostname, target.port, target.username) == ("example.com", 2222, "bob")


# --- get_dialect ---------------------------------------------------------------------------------


def test_get_dialect_returns_the_posix_implementation():
    assert isinstance(get_dialect(RemoteDialectKind.POSIX), PosixDialect)


def test_get_dialect_refuses_a_non_posix_host_without_claiming_it_is_windows():
    """
    Detection routes a failed probe, an unrecognised kernel and a restricted shell to WINDOWS too, so
    the refusal must not assert the host *is* Windows — it names the causes instead, and points at the
    log line that records what the host actually reported.
    """
    with pytest.raises(CapabilityError, match="no supported POSIX shell") as excinfo:
        get_dialect(RemoteDialectKind.WINDOWS)
    message = str(excinfo.value)
    assert "WSL" in message  # the supported alternative a Windows user needs to be told about
    assert "restricted shell" in message  # the non-Windows causes are acknowledged
    assert not message.startswith("Remote-exec fallback: this host needs")  # the old, wrong framing


# --- detect_remote_dialect -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uname", "expected"),
    [
        # WSL reports plain "Linux" — sshd inside a WSL distro is a genuine Linux target and must be
        # accepted, not refused as "Windows".
        ("Linux\n", RemoteDialectKind.POSIX),
        ("Darwin\n", RemoteDialectKind.POSIX),
        ("FreeBSD\n", RemoteDialectKind.POSIX),
        ("SunOS\n", RemoteDialectKind.POSIX),
        # The false positive an exit-status-only probe would let through: a Windows host with Git Bash
        # or Cygwin on PATH answers `uname -s` successfully.
        ("MINGW64_NT-10.0-19045\n", RemoteDialectKind.WINDOWS),
        ("CYGWIN_NT-10.0\n", RemoteDialectKind.WINDOWS),
        ("MSYS_NT-10.0-19045\n", RemoteDialectKind.WINDOWS),
        ("Windows_NT\n", RemoteDialectKind.WINDOWS),
        ("SomethingExotic\n", RemoteDialectKind.WINDOWS),
        ("\n", RemoteDialectKind.WINDOWS),
    ],
)
def test_detect_remote_dialect_classifies_uname_output(uname, expected):
    channel = FakeChannel(stdout=[uname.encode()], exit_ready_immediately=True)
    client = fake_client(channel)
    assert detect_remote_dialect(client, "ssh://host") is expected


def test_detect_remote_dialect_treats_a_failed_probe_as_non_posix():
    """A non-zero `uname` (cmd/PowerShell: command not found) means no POSIX shell answered."""
    channel = FakeChannel(stdout=[b""], exit_status=127, exit_ready_immediately=True)
    assert detect_remote_dialect(fake_client(channel), "ssh://host") is RemoteDialectKind.WINDOWS


def test_detect_remote_dialect_treats_a_dead_transport_as_non_posix():
    assert detect_remote_dialect(fake_client(None, transport=False), "ssh://h") is RemoteDialectKind.WINDOWS


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [(None, 30.0), (5, 5.0), (900, 30.0)],  # None falls back to the cap; a large timeout is capped
)
def test_detect_remote_dialect_always_bounds_the_probe_channel(timeout, expected):
    """
    The channel must be bounded even when the caller passes no timeout.

    `channel.recv` runs before the exit-status deadline can help, so leaving the channel unbounded
    means a remote that wedges without writing anything hangs detection outright — the deadline below
    it never gets a chance to fire.
    """
    channel = FakeChannel(stdout=[b"Linux\n"], exit_ready_immediately=True)
    detect_remote_dialect(fake_client(channel), "ssh://h", timeout=timeout)
    assert channel.timeout == expected


def test_detect_remote_dialect_does_not_hang_on_a_wedged_remote():
    """
    `Channel.settimeout` bounds reads and writes only. `recv_exit_status()` waits on an Event with no
    timeout — paramiko's own docstring warns it "will hang indefinitely" — so a shell that never
    reports a status would hang detection, and with it `run_remote_exec`, whatever timeout the caller
    passed. Expiry is treated as "no POSIX shell answered", which is what it is.
    """

    class NeverFinishes(FakeChannel):
        def __init__(self):
            super().__init__(stdout=[b"Linux\n"])

        def exit_status_ready(self):
            return False  # the remote never reports a status

        def recv_exit_status(self):  # pragma: no cover — reaching this means the guard failed
            raise AssertionError("recv_exit_status() would have blocked indefinitely")

    started = time.monotonic()
    kind = detect_remote_dialect(fake_client(NeverFinishes()), "ssh://wedged", timeout=1)
    elapsed = time.monotonic() - started
    assert kind is RemoteDialectKind.WINDOWS
    assert elapsed < 10, f"detection took {elapsed:.1f}s — the deadline did not bound it"


def test_refusal_message_matches_the_allow_list():
    """The message used to name only Linux/macOS/BSD/WSL while the allow-list also accepts SunOS and
    AIX, so a supported-but-unusual host hitting the failure path was told its OS was unsupported."""
    with pytest.raises(CapabilityError) as excinfo:
        get_dialect(RemoteDialectKind.WINDOWS)
    message = str(excinfo.value).lower()
    for kernel in ("sunos", "aix", "linux", "darwin"):
        assert kernel in message, f"{kernel} is accepted by detection but absent from the refusal"


def test_detect_remote_dialect_warns_on_every_refusal_path(caplog):
    """
    `get_dialect`'s refusal cannot name a cause, so this log is the only record of why a host was
    rejected. Both paths must warn, or the refusal is undiagnosable without reproducing it — the
    failed-probe path is the least self-evident of the two and was previously only at debug.
    """
    with caplog.at_level("WARNING"):
        detect_remote_dialect(
            fake_client(FakeChannel(stdout=[b"MINGW64_NT-10.0\n"], exit_ready_immediately=True)), "ssh://a"
        )
        detect_remote_dialect(fake_client(None, transport=False), "ssh://b")
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2, [r.getMessage() for r in warnings]
    # And nothing is logged for a host that *is* supported — this runs on every uncached call, so a
    # successful detection must stay silent.
    caplog.clear()
    with caplog.at_level("WARNING"):
        detect_remote_dialect(fake_client(FakeChannel(stdout=[b"Linux\n"], exit_ready_immediately=True)), "ssh://ok")
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    answered, failed = warnings
    assert "mingw64_nt-10.0" in answered.getMessage().lower()  # what the host reported
    assert "ssh://a" in answered.getMessage()
    assert "could not be" in failed.getMessage()  # the probe never completed
    assert "ssh://b" in failed.getMessage()


def test_detect_remote_dialect_caches_per_host():
    channel = FakeChannel(stdout=[b"Linux\n"], exit_ready_immediately=True)
    client = fake_client(channel)
    assert detect_remote_dialect(client, "ssh://host") is RemoteDialectKind.POSIX
    # The fake serves its stdout once; a second probe would see empty output and classify WINDOWS.
    # Getting POSIX back proves the cached value was used instead of re-probing.
    assert detect_remote_dialect(client, "ssh://host") is RemoteDialectKind.POSIX


def test_detect_remote_dialect_does_not_share_results_between_hosts():
    posix = fake_client(FakeChannel(stdout=[b"Linux\n"], exit_ready_immediately=True))
    windows = fake_client(FakeChannel(stdout=[b"MINGW64_NT-10.0\n"], exit_ready_immediately=True))
    assert detect_remote_dialect(posix, "ssh://a") is RemoteDialectKind.POSIX
    assert detect_remote_dialect(windows, "ssh://b") is RemoteDialectKind.WINDOWS


# --- exec_remote ---------------------------------------------------------------------------------


def test_exec_remote_returns_status_and_both_streams():
    channel = FakeChannel(stdout=[b"out"], stderr=[b"err"], exit_status=3)
    result = exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert (result.returncode, result.stdout, result.stderr, result.truncated) == (3, b"out", b"err", False)
    assert channel.closed


def test_exec_remote_drains_stderr_as_well_as_stdout():
    """Both streams are pumped: paramiko stops advertising window space for an unread stream, so a
    chatty stderr would otherwise block the remote command until our deadline."""
    channel = FakeChannel(stdout=[b"a", b"b"], stderr=[b"x", b"y", b"z"])
    result = exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert result.stdout == b"ab"
    assert result.stderr == b"xyz"


class LateChunkChannel(FakeChannel):
    """
    A channel whose final chunk only becomes readable after `quiet_polls` empty readiness checks.

    Models the real ordering hazard: paramiko surfaces data from its transport thread, so a chunk can
    land in the window between both streams last reading as quiet and the exit status being observed.
    The exit status reads ready throughout, as it does once the server has sent it.
    """

    def __init__(self, *, quiet_polls: int, chunk: bytes = b"LATE"):
        super().__init__(stdout=[chunk], exit_ready_immediately=True)
        self._quiet_polls = quiet_polls
        self._polls = 0

    def recv_ready(self):
        self._polls += 1
        return self._polls > self._quiet_polls and bool(self.stdout_chunks)


@pytest.mark.parametrize("quiet_polls", [1, 3, 5])
def test_exec_remote_captures_output_that_surfaces_after_the_exit_status(quiet_polls):
    """
    Breaking on the first quiet poll drops such a chunk *silently*, which is worse than truncating
    loudly because the caller cannot tell its output is incomplete — an agent would then act on a
    partial `docker ps` or build log. Reproduced before fixing: the chunk was never read.
    """
    channel = LateChunkChannel(quiet_polls=quiet_polls)
    result = exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert result.stdout == b"LATE"
    assert not channel.stdout_chunks


def test_exec_remote_caps_each_stream_and_flags_truncation():
    channel = FakeChannel(stdout=[b"0123456789"], stderr=[b"abcdefghij"])
    result = exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=4, timeout=5)
    assert result.stdout == b"0123"
    assert result.stderr == b"abcd"
    assert result.truncated is True


def test_exec_remote_keeps_draining_after_the_cap_is_reached():
    """Past the cap we must keep reading and discard — an unread stream hangs the remote command
    rather than merely truncating its output."""
    channel = FakeChannel(stdout=[b"aaaa", b"bbbb", b"cccc"])
    result = exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=2, timeout=5)
    assert result.stdout == b"aa"
    assert result.truncated is True
    assert not channel.stdout_chunks, "later chunks were left unread, which would block the remote"


def test_exec_remote_raises_timeout_expired_on_the_watchdog_exit_code():
    """The remote watchdog's 124 becomes the same exception the local subprocess path raises, so
    callers see one contract regardless of which backend ran."""
    channel = FakeChannel(stdout=[b"partial"], exit_status=_REMOTE_TIMEOUT_EXIT_CODE)
    # Advance the clock so the instant fake looks like it consumed its budget: attribution needs the
    # watchdog to have plausibly fired, which is what separates a timeout from a plain sentinel exit.
    with _clock_advanced_past_the_watchdog(), pytest.raises(subprocess.TimeoutExpired) as excinfo:
        exec_remote(fake_client(channel), ["docker", "build", "."], max_output_bytes=_CAP, timeout=7)
    assert excinfo.value.timeout == 7
    assert excinfo.value.cmd == ["docker", "build", "."]
    assert excinfo.value.output == b"partial"  # output captured before the kill is preserved


def test_exec_remote_refuses_a_non_posix_dialect_before_running_anything():
    channel = FakeChannel()
    with pytest.raises(CapabilityError, match="no supported POSIX shell"):
        exec_remote(
            fake_client(channel),
            ["docker", "ps"],
            max_output_bytes=_CAP,
            timeout=5,
            dialect=RemoteDialectKind.WINDOWS,
        )
    assert channel.executed is None


def test_exec_remote_raises_when_the_transport_is_gone():
    with pytest.raises(RuntimeError, match="transport is not connected"):
        exec_remote(fake_client(None, transport=False), ["docker", "ps"], max_output_bytes=_CAP, timeout=5)


def test_exec_remote_closes_the_channel_even_when_the_command_raises(monkeypatch):
    channel = FakeChannel(stdout=[b"x"], exit_status=_REMOTE_TIMEOUT_EXIT_CODE)
    with _clock_advanced_past_the_watchdog(), pytest.raises(subprocess.TimeoutExpired):
        exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=7)
    assert channel.closed


# --- run_remote_exec -----------------------------------------------------------------------------


def test_run_remote_exec_connects_detects_runs_and_closes(monkeypatch):
    channel = FakeChannel(stdout=[b"Linux\n"], exit_ready_immediately=True)
    fake = FakeSshClient(channel)
    client = cast(paramiko.SSHClient, fake)
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy.connect_ssh_client", lambda *a, **k: client)

    # After the uname probe the same fake channel serves the command; reload its scripted output.
    def fake_exec_remote(ssh_client, argv, **kwargs):
        assert ssh_client is client
        return "sentinel"

    monkeypatch.setattr("docker_mcp.backend._ssh_proxy.exec_remote", fake_exec_remote)
    result = run_remote_exec("ssh://bob@example.com", ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert result == "sentinel"
    assert fake.closed


def test_run_remote_exec_closes_the_client_even_on_failure(monkeypatch):
    fake = FakeSshClient(FakeChannel(stdout=[b"Linux\n"], exit_ready_immediately=True))
    client = cast(paramiko.SSHClient, fake)
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy.connect_ssh_client", lambda *a, **k: client)
    monkeypatch.setattr(
        "docker_mcp.backend._ssh_proxy.exec_remote",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError, match="boom"):
        run_remote_exec("ssh://h", ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert fake.closed


def test_run_remote_exec_refuses_a_non_posix_host(monkeypatch):
    """End to end: a cmd/PowerShell host is refused with guidance, and the client still gets closed."""
    fake = FakeSshClient(FakeChannel(stdout=[b""], exit_status=127, exit_ready_immediately=True))
    client = cast(paramiko.SSHClient, fake)
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy.connect_ssh_client", lambda *a, **k: client)
    with pytest.raises(CapabilityError, match="no supported POSIX shell"):
        run_remote_exec("ssh://win-host", ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert fake.closed


# --- staging: fakes ------------------------------------------------------------------------------
#
# The staging path runs several commands over one connection (mktemp, tar -xf, rm, plus the caller's)
# and talks to SFTP, which the FakeChannel/FakeSshClient pair above cannot express: they serve one
# scripted channel. These fakes extend the same convention — paramiko is never contacted — with a host
# that answers per command and an in-memory SFTP subsystem.


class ScriptedChannel(FakeChannel):
    """A FakeChannel whose output and exit status are decided by the command it is asked to run."""

    def __init__(self, host):
        super().__init__(exit_ready_immediately=False)
        self._host = host

    def exec_command(self, command):
        super().exec_command(command)
        stdout, stderr, status = self._host.respond(command)
        self.stdout_chunks = [stdout] if stdout else []
        self.stderr_chunks = [stderr] if stderr else []
        self._exit_status = status


class FakeSFTPFile:
    """Minimal `paramiko.SFTPFile` stand-in: readable, a no-op `prefetch`, a context manager."""

    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)

    def prefetch(self, file_size=None, max_concurrent_requests=None):
        pass

    def read(self, size=-1):
        return self._buf.read(size)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeSFTPClient:
    """In-memory SFTP subsystem recording directories created and payloads uploaded/downloaded."""

    def __init__(self, *, sees_exec_filesystem: bool = True):
        self.dirs: list[tuple[str, int]] = []
        self.uploads: dict[str, bytes] = {}
        self.stats: list[str] = []
        self.closed = False
        self._sees_exec_filesystem = sees_exec_filesystem
        # Populated either directly by a test (simulating a file already on the remote host) or by
        # ScriptedHost.respond() when it sees a `tar -cf` command — the download-direction counterpart
        # of `uploads`.
        self.remote_files: dict[str, bytes] = {}
        # Paths a fetch-path test wants to behave as genuinely absent (ENOENT), distinct from a path
        # simply not registered above — those still get the generic MagicMock the filesystem-guard
        # tests rely on, so this must be opted into explicitly rather than inferred.
        self.missing: set[str] = set()

    def stat(self, path):
        self.stats.append(path)
        if not self._sees_exec_filesystem:
            raise FileNotFoundError(f"No such file: {path}")
        if path in self.missing:
            raise FileNotFoundError(f"No such file: {path}")
        if path in self.remote_files:
            return unittest.mock.MagicMock(st_size=len(self.remote_files[path]))
        return unittest.mock.MagicMock()

    def mkdir(self, path, mode=0o777):
        self.dirs.append((path, mode))

    def putfo(self, fl, remotepath, confirm=True):
        self.uploads[remotepath] = fl.read()

    def put(self, localpath, remotepath, confirm=True):
        self.uploads[remotepath] = pathlib.Path(localpath).read_bytes()

    def getfo(self, remotepath, fl, callback=None, prefetch=True, max_concurrent_prefetch_requests=None):
        fl.write(self.remote_files[remotepath])

    def open(self, remotepath, mode="rb"):
        return FakeSFTPFile(self.remote_files[remotepath])

    def close(self):
        self.closed = True


class ScriptedHost:
    """
    Fake SSH host for the staging path: one channel per session, every command recorded.

    `failures` maps a substring of the wrapped command to the `(stderr, exit status)` it should answer
    with, which is how a test makes exactly one of the session's steps fail.
    """

    _STAGE_ROOT = "/tmp/docker-mcp-server.stage.abc12345"

    def __init__(
        self, *, uname=b"Linux\n", temp_dir=_STAGE_ROOT, failures=None, sftp=None, directories=None, remote_content=None
    ):
        self.commands: list[str] = []
        self.uname = uname
        self.temp_dir = temp_dir
        self.failures = failures or {}
        self.sftp = sftp if sftp is not None else FakeSFTPClient()
        self.sftp_opens = 0
        self.closed = False
        # Fetch-direction fixtures: which remote paths are directories, and what a `tar -cf` of one
        # should contain. `remote_content[path]` is `bytes` for a file, `dict[str, bytes]` for a
        # directory (relative path -> content, packed under the directory's own basename), or
        # `list[tuple[str, bytes]]` for a test that needs to control tar member names directly (e.g.
        # a member crafted to escape the extraction directory).
        self.directories: set[str] = directories or set()
        self.remote_content: dict = remote_content or {}

    def _pack(self, source: str) -> bytes:
        """Build the tar `tar -cf archive -C parent name` would produce for a registered fixture."""
        content = self.remote_content[source]
        name = posixpath.basename(source)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as bundle:
            if isinstance(content, bytes):
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                bundle.addfile(info, io.BytesIO(content))
            elif isinstance(content, dict):
                dir_info = tarfile.TarInfo(name=name)
                dir_info.type = tarfile.DIRTYPE
                dir_info.mode = 0o755
                bundle.addfile(dir_info)
                for relative, data in content.items():
                    info = tarfile.TarInfo(name=f"{name}/{relative}")
                    info.size = len(data)
                    bundle.addfile(info, io.BytesIO(data))
            else:  # list[tuple[str, bytes]]: member names used verbatim, no `name/` prefix
                for member_name, data in content:
                    info = tarfile.TarInfo(name=member_name)
                    info.size = len(data)
                    bundle.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def respond(self, command):
        self.commands.append(command)
        for needle, (stderr, status) in self.failures.items():
            if needle in command:
                return b"", stderr, status
        if "uname -s" in command:
            return self.uname, b"", 0
        if "mktemp -d" in command:
            return f"{self.temp_dir}\n".encode(), b"", 0
        is_dir_probe = re.search(r"\btest -d (\S+)", command)
        if is_dir_probe:
            return b"", b"", 0 if is_dir_probe.group(1) in self.directories else 1
        create_tar = re.search(r"\btar -cf (\S+) -C (\S+) (\S+)", command)
        if create_tar:
            archive, parent, name = create_tar.groups()
            self.sftp.remote_files[archive] = self._pack(posixpath.join(parent, name))
            return b"", b"", 0
        return b"", b"", 0

    def get_transport(self):
        host = self

        class _Transport:
            def open_session(self):
                return ScriptedChannel(host)

        return _Transport()

    def open_sftp(self):
        self.sftp_opens += 1
        return self.sftp

    def close(self):
        self.closed = True

    # -- assertions helpers used by the tests below --

    def ran(self, needle: str) -> bool:
        return any(needle in command for command in self.commands)

    def staged_tar(self, remote_path: str) -> list[str]:
        """Member names of an uploaded tar, so a test can assert on what actually got packed."""
        with tarfile.open(fileobj=io.BytesIO(self.sftp.uploads[remote_path])) as bundle:
            return sorted(name.removeprefix("./") for name in bundle.getnames() if name not in (".", "./"))


@contextlib.contextmanager
def _staging(host, *, docker_host="ssh://ops@prod"):
    """Open a staging session against a ScriptedHost, with paramiko's connect patched out."""
    client = cast(paramiko.SSHClient, host)
    with unittest.mock.patch("docker_mcp.backend._ssh_proxy.connect_ssh_client", return_value=client):
        with remote_staging_session(docker_host) as session:
            yield session


# --- staging: dialect argv -------------------------------------------------------------------------


def test_temp_dir_argv_uses_an_explicit_mktemp_template_under_tmpdir():
    argv = PosixDialect().temp_dir_argv()
    assert argv[:2] == ["sh", "-c"]
    # An explicit template (bare `mktemp -d` fails on the BSDs) under $TMPDIR, and named after the
    # project so an abandoned directory on a shared host is attributable.
    # The `stage.` infix separates a staging directory (holds copied content) from the watchdog's own
    # marker files, which share the project prefix and are empty.
    assert 'mktemp -d "${TMPDIR:-/tmp}/docker-mcp-server.stage.XXXXXXXX"' == argv[2]


def test_remove_and_extract_argv_pass_paths_as_arguments_never_interpolated():
    dialect = PosixDialect()
    assert dialect.remove_tree_argv("/tmp/x y") == ["rm", "-rf", "/tmp/x y"]
    # Uncompressed: `-z` autodetection is a GNU/bsdtar extension, not a POSIX guarantee.
    assert dialect.extract_tar_argv("/tmp/a.tar", "/tmp/dest") == ["tar", "-xf", "/tmp/a.tar", "-C", "/tmp/dest"]


def test_join_path_uses_the_remote_separator_not_the_local_one():
    # posixpath, not os.path: a server running on Windows must still compose '/' paths for a Linux target.
    assert PosixDialect().join_path("/tmp/root", "tree1") == "/tmp/root/tree1"


# --- staging: session lifecycle --------------------------------------------------------------------


def test_session_creates_a_temp_root_opens_sftp_and_verifies_the_filesystem():
    host = ScriptedHost()
    with _staging(host) as session:
        assert session.root == ScriptedHost._STAGE_ROOT
    assert host.ran("mktemp -d")
    assert host.sftp_opens == 1
    # The guard stats exactly the directory the exec channel created.
    assert host.sftp.stats == [ScriptedHost._STAGE_ROOT]


def test_session_removes_the_temp_root_and_closes_everything_on_success():
    host = ScriptedHost()
    with _staging(host):
        pass
    assert host.ran(f"rm -rf {ScriptedHost._STAGE_ROOT}")
    assert host.sftp.closed
    assert host.closed


def test_session_removes_the_temp_root_when_the_body_raises():
    host = ScriptedHost()
    with pytest.raises(ValueError, match="body blew up"):
        with _staging(host):
            raise ValueError("body blew up")
    assert host.ran(f"rm -rf {ScriptedHost._STAGE_ROOT}")
    assert host.sftp.closed
    assert host.closed


def test_session_removes_the_temp_root_when_the_body_times_out():
    # A timeout is the exit path most likely to be special-cased wrongly; here it is just an exception.
    host = ScriptedHost()
    with pytest.raises(subprocess.TimeoutExpired):
        with _staging(host):
            raise subprocess.TimeoutExpired(cmd=["docker", "compose", "up"], timeout=1)
    assert host.ran(f"rm -rf {ScriptedHost._STAGE_ROOT}")
    assert host.closed


def test_teardown_failure_is_logged_and_never_masks_the_bodys_exception(caplog):
    """
    A failing `rm` must not replace what the body was already reporting — but it must be visible:
    a surviving temp dir holds remote disk, and possibly a staged secret, until someone clears /tmp.
    """
    host = ScriptedHost(failures={"rm -rf": (b"rm: permission denied", 1)})
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="the real problem"):
        with _staging(host):
            raise ValueError("the real problem")
    assert "could not remove the staging directory" in caplog.text
    assert host.closed


def test_teardown_failure_on_the_success_path_does_not_raise(caplog):
    host = ScriptedHost(failures={"rm -rf": (b"rm: permission denied", 1)})
    with caplog.at_level(logging.WARNING):
        with _staging(host) as session:
            assert session.root  # the body succeeded; teardown trouble must not turn that into an error
    assert "could not remove the staging directory" in caplog.text


def test_session_refuses_a_non_posix_remote_before_creating_anything():
    # MINGW is the false positive exit-status-only detection would accept; nothing should be created.
    host = ScriptedHost(uname=b"MINGW64_NT-10.0\n")
    with pytest.raises(CapabilityError, match="no supported POSIX shell"):
        with _staging(host):
            pytest.fail("the session body must not run")
    assert not host.ran("mktemp -d")
    assert host.sftp_opens == 0
    assert host.closed


def test_session_refuses_when_mktemp_cannot_create_a_directory():
    host = ScriptedHost(failures={"mktemp -d": (b"mktemp: /tmp: read-only file system", 1)})
    with pytest.raises(RemoteFailureError, match="Could not create a staging directory"):
        with _staging(host):
            pytest.fail("the session body must not run")
    assert host.sftp_opens == 0
    assert host.closed


# --- staging: the exec/SFTP split-brain guard ------------------------------------------------------


def test_staging_is_refused_when_sftp_cannot_see_the_exec_channels_filesystem():
    """
    A Windows sshd whose shell is `wsl.exe` runs exec inside WSL (so `uname -s` says Linux and the
    watchdog works) while SFTP stays on the Windows side. Staging would otherwise fail somewhere in
    the middle; one stat of the directory we just made names the cause instead.
    """
    host = ScriptedHost(sftp=FakeSFTPClient(sees_exec_filesystem=False))
    with pytest.raises(CapabilityError, match="not looking at the same filesystem") as excinfo:
        with _staging(host):
            pytest.fail("the session body must not run")
    assert "wsl.exe" in str(excinfo.value)
    # Still tidied up, and the failure does not leave the connection open.
    assert host.ran(f"rm -rf {ScriptedHost._STAGE_ROOT}")
    assert host.closed


def test_exec_only_calls_still_work_against_a_split_brain_host(monkeypatch):
    """The guard is scoped to staging: a host whose SFTP is unusable can still run remote commands."""
    host = ScriptedHost(sftp=FakeSFTPClient(sees_exec_filesystem=False))
    client = cast(paramiko.SSHClient, host)
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy.connect_ssh_client", lambda *a, **k: client)
    result = run_remote_exec("ssh://ops@prod", ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert result.returncode == 0
    assert host.sftp_opens == 0  # never even asked for SFTP


# --- staging: stage_tree --------------------------------------------------------------------------


def _project(tmp_path) -> pathlib.Path:
    root = tmp_path / "project"
    (root / "sub").mkdir(parents=True)
    (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (root / "sub" / "app.env").write_text("A=1\n", encoding="utf-8")
    return root


def test_stage_tree_uploads_a_tar_of_the_whole_tree_and_unpacks_it(tmp_path):
    host = ScriptedHost()
    source = _project(tmp_path)
    with _staging(host) as session:
        destination = session.stage_tree(source)
    assert destination == f"{ScriptedHost._STAGE_ROOT}/tree1"
    archive_path = f"{ScriptedHost._STAGE_ROOT}/tree1.tar"
    # The archive really is a tar of the tree — an unfiltered copy, no .dockerignore involved.
    assert host.staged_tar(archive_path) == ["docker-compose.yml", "sub", "sub/app.env"]
    assert host.ran(f"tar -xf {archive_path} -C {destination}")
    assert (destination, 0o700) in host.sftp.dirs


def test_stage_tree_keeps_the_archive_outside_the_staged_directory_and_removes_it(tmp_path):
    """
    A tar left inside the staged directory would be seen by whatever reads it next — for a build
    context that means it lands in the image. It is written beside the directory, and removed once
    unpacked so the session does not hold two copies of a large tree.
    """
    host = ScriptedHost()
    with _staging(host) as session:
        destination = session.stage_tree(_project(tmp_path))
    archive_path = next(iter(host.sftp.uploads))
    assert not archive_path.startswith(f"{destination}/")
    assert host.ran(f"rm -rf {archive_path}")


def test_stage_tree_gives_each_call_its_own_slot(tmp_path):
    host = ScriptedHost()
    first = _project(tmp_path / "a")
    second = _project(tmp_path / "b")  # same basenames inside; must not collide remotely
    with _staging(host) as session:
        one = session.stage_tree(first)
        two = session.stage_tree(second)
    assert one != two


def test_stage_tree_rejects_a_path_that_is_not_a_directory(tmp_path):
    file_path = tmp_path / "docker-compose.yml"
    file_path.write_text("services: {}\n", encoding="utf-8")
    host = ScriptedHost()
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="not a directory"):
            session.stage_tree(file_path)
    assert not host.sftp.uploads


def test_stage_tree_refuses_an_oversized_tree_with_actionable_guidance(tmp_path, monkeypatch):
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_BYTES", 1024)
    source = _project(tmp_path)
    (source / "big.bin").write_bytes(b"x" * 4096)
    host = ScriptedHost()
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="past the staging limit") as excinfo:
            session.stage_tree(source)
    message = str(excinfo.value)
    assert "project_dir" in message  # names the way out, not just the limit
    assert not host.sftp.uploads  # nothing was uploaded before the refusal


def test_stage_tree_refuses_too_many_entries(tmp_path, monkeypatch):
    # A large node_modules/.git can sit well under the byte cap and still make tar and the remote
    # extraction pathological.
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_FILES", 3)
    source = _project(tmp_path)
    for index in range(10):
        (source / f"f{index}").write_text("x", encoding="utf-8")
    host = ScriptedHost()
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="past the staging limit"):
            session.stage_tree(source)


def test_stage_limits_are_checked_lazily_rather_than_after_a_full_walk(monkeypatch):
    """
    The check consumes its entry stream, so a pathological tree is refused after a few thousand
    entries instead of being walked, tarred to local disk and pushed over SSH first.
    """
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_FILES", 3)
    consumed = 0

    def endless():
        nonlocal consumed
        while True:
            consumed += 1
            yield f"entry{consumed}"

    with pytest.raises(ToolInputError, match="past the staging limit"):
        _enforce_stage_limits(pathlib.Path("/nonexistent"), endless(), what="directory")
    assert consumed <= 5  # stopped as soon as the cap was passed, not "eventually"


# --- staging: stage_file --------------------------------------------------------------------------


def test_stage_file_uploads_directly_and_keeps_the_basename(tmp_path):
    config = tmp_path / "buildkitd.toml"
    config.write_text("[worker]\n", encoding="utf-8")
    host = ScriptedHost()
    with _staging(host) as session:
        remote = session.stage_file(config)
    assert remote == f"{ScriptedHost._STAGE_ROOT}/file1/buildkitd.toml"
    assert host.sftp.uploads[remote] == b"[worker]\n"
    assert not host.ran("tar -xf")  # a single file needs no archive or remote extraction


def test_stage_file_rejects_a_directory_and_an_oversized_file(tmp_path, monkeypatch):
    host = ScriptedHost()
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 4096)
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_BYTES", 1024)
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="not a file"):
            session.stage_file(tmp_path)
        with pytest.raises(ToolInputError, match="past the staging limit"):
            session.stage_file(big)
    assert not host.sftp.uploads


# --- staging: stage_build_context -----------------------------------------------------------------


def _context(tmp_path, dockerignore: str, *, dockerfile_name: str = "Dockerfile") -> pathlib.Path:
    root = tmp_path / "ctx"
    root.mkdir()
    (root / dockerfile_name).write_text("FROM alpine\n", encoding="utf-8")
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "secrets.env").write_text("TOKEN=x\n", encoding="utf-8")
    (root / ".dockerignore").write_text(dockerignore, encoding="utf-8")
    return root


def test_stage_build_context_honours_dockerignore(tmp_path):
    host = ScriptedHost()
    source = _context(tmp_path, "secrets.env\n# a comment\n\n")
    with _staging(host) as session:
        destination = session.stage_build_context(source)
    members = host.staged_tar(f"{ScriptedHost._STAGE_ROOT}/context1.tar")
    assert "app.py" in members
    assert "Dockerfile" in members
    assert "secrets.env" not in members  # excluded paths are never even read, let alone uploaded
    assert host.ran(f"tar -xf {ScriptedHost._STAGE_ROOT}/context1.tar -C {destination}")


def test_stage_build_context_keeps_a_named_dockerfile_the_patterns_would_exclude(tmp_path):
    """
    `.dockerignore` patterns routinely sweep up the Dockerfile itself (`*.dockerfile`); docker-py
    negates that for the file named by `-f`, and a staged context has to do the same or the build
    fails remotely for a file that was present locally.
    """
    host = ScriptedHost()
    source = _context(tmp_path, "*.dockerfile\n", dockerfile_name="app.dockerfile")
    with _staging(host) as session:
        session.stage_build_context(source, dockerfile="app.dockerfile")
    assert "app.dockerfile" in host.staged_tar(f"{ScriptedHost._STAGE_ROOT}/context1.tar")


def test_stage_build_context_measures_only_what_dockerignore_includes(tmp_path, monkeypatch):
    # Excluding a large dataset is exactly why .dockerignore exists; the size check must respect it
    # rather than refusing a context whose staged form is tiny.
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_BYTES", 4096)
    source = _context(tmp_path, "data\n")
    (source / "data").mkdir()
    (source / "data" / "dump.bin").write_bytes(b"x" * 65_536)
    host = ScriptedHost()
    with _staging(host) as session:
        session.stage_build_context(source)
    assert "data/dump.bin" not in host.staged_tar(f"{ScriptedHost._STAGE_ROOT}/context1.tar")


def test_stage_build_context_rejects_a_path_that_is_not_a_directory(tmp_path):
    host = ScriptedHost()
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="not a directory"):
            session.stage_build_context(tmp_path / "missing")


# --- staging: session.exec ------------------------------------------------------------------------


def test_session_exec_reuses_the_connection_and_runs_in_a_staged_directory(tmp_path):
    host = ScriptedHost()
    with unittest.mock.patch(
        "docker_mcp.backend._ssh_proxy.connect_ssh_client", return_value=cast(paramiko.SSHClient, host)
    ) as connect:
        with remote_staging_session("ssh://ops@prod") as session:
            destination = session.stage_tree(_project(tmp_path))
            result = session.exec(["docker", "compose", "up", "-d"], timeout=30, max_output_bytes=_CAP, cwd=destination)
    assert connect.call_count == 1  # staging and running share one handshake
    assert result.returncode == 0
    ran = [command for command in host.commands if "docker compose up" in command]
    assert len(ran) == 1
    # cwd is a *remote* path — the one staging just returned — and is entered as its own statement.
    assert f"cd {shlex.quote(destination)} || exit 127" in ran[0]


def test_session_exec_propagates_a_timeout(tmp_path, monkeypatch):
    host = ScriptedHost()
    monkeypatch.setattr(
        "docker_mcp.backend._ssh_proxy.exec_remote",
        lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=["docker"], timeout=1)),
    )
    client = cast(paramiko.SSHClient, host)
    with unittest.mock.patch("docker_mcp.backend._ssh_proxy.connect_ssh_client", return_value=client):
        with pytest.raises(subprocess.TimeoutExpired):
            with remote_staging_session("ssh://ops@prod") as session:
                session.exec(["docker", "ps"], timeout=1, max_output_bytes=_CAP)


# --- staging: tar and extraction through a real shell ----------------------------------------------


@pytestmark_posix
def test_real_shell_temp_dir_argv_creates_a_private_directory(tmp_path):
    """`mktemp -d`'s mode is what keeps a staged secret off a shared host's world-readable /tmp."""
    result = _run_script(PosixDialect().temp_dir_argv(), timeout=30)
    assert result.returncode == 0
    created = pathlib.Path(result.stdout.strip())
    try:
        assert created.is_dir()
        assert created.name.startswith("docker-mcp-server.stage.")
        assert stat.S_IMODE(created.stat().st_mode) == 0o700
    finally:
        created.rmdir()


@pytestmark_posix
def test_real_shell_round_trips_a_staged_tree_through_tar(tmp_path):
    """
    The pairing that matters: what `_tar_local_tree` writes must be what `extract_tar_argv` unpacks.
    Exercised through a real `tar` and a real shell, since a mock can only confirm the argv.
    """
    source = _project(tmp_path)
    (source / "link").symlink_to("docker-compose.yml")
    destination = tmp_path / "dest"
    destination.mkdir()
    archive = tmp_path / "stage.tar"
    with _tar_local_tree(source) as packed:
        archive.write_bytes(packed.read())
    result = _run_script(PosixDialect().extract_tar_argv(str(archive), str(destination)), timeout=60)
    assert result.returncode == 0, result.stderr
    assert (destination / "docker-compose.yml").read_text(encoding="utf-8") == "services: {}\n"
    assert (destination / "sub" / "app.env").read_text(encoding="utf-8") == "A=1\n"
    # A symlink inside the tree survives as a symlink and still resolves on the far side.
    assert (destination / "link").is_symlink()
    assert (destination / "link").read_text(encoding="utf-8") == "services: {}\n"


@pytestmark_posix
def test_tar_skips_entries_that_cannot_be_recreated_remotely(tmp_path):
    # A FIFO in a project directory would otherwise be staged as one, which is a surprise rather than
    # a service; sockets never even reach the filter (tarfile skips them itself).
    source = _project(tmp_path)
    os.mkfifo(source / "pipe")
    with _tar_local_tree(source) as packed:
        with tarfile.open(fileobj=io.BytesIO(packed.read())) as bundle:
            names = {name.removeprefix("./") for name in bundle.getnames()}
    assert "pipe" not in names
    assert "docker-compose.yml" in names


def test_missing_docker_py_helpers_fail_only_the_call_that_needs_them(tmp_path, monkeypatch):
    """
    The context-tarring helpers are undocumented docker-py internals, so a release can rename them
    away. That must not stop the server from importing — every tool module imports `_ssh_proxy`, so a
    module-level `from docker.utils import tar` would take startup down with it (confirmed against a
    live interpreter) — which is why the import sits inside the one method that uses them.

    Deleting the attribute is the faithful simulation: the module still imports (docker-py's own
    package needs it), only the name is gone.
    """
    import docker.utils

    monkeypatch.delattr(docker.utils, "tar")
    host = ScriptedHost()
    with _staging(host) as session:
        with pytest.raises(CapabilityError, match="does not provide the context-tarring helpers"):
            session.stage_build_context(_context(tmp_path, ""))
        # Staging a plain tree does its own tarring, so it keeps working.
        assert session.stage_tree(_project(tmp_path / "p"))


# --- staging: reserve_path / fetch_path (the download direction) ------------------------------------


def test_create_tar_argv_packs_the_basename_under_its_parent():
    dialect = PosixDialect()
    assert dialect.create_tar_argv("/tmp/root/out3", "/tmp/root/out3.tar") == [
        "tar",
        "-cf",
        "/tmp/root/out3.tar",
        "-C",
        "/tmp/root",
        "out3",
    ]


def test_reserve_path_gives_each_call_a_fresh_unused_path():
    host = ScriptedHost()
    with _staging(host) as session:
        first = session.reserve_path()
        second = session.reserve_path()
    assert first != second
    # Unlike stage_tree/stage_file, nothing is created for a reserved path — the caller's own
    # command is what's expected to create it.
    assert not host.sftp.dirs
    assert not host.sftp.uploads


def test_fetch_path_pulls_a_remote_file_directly(tmp_path):
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.remote_files[remote_path] = b"hello from the container"
    local_dest = tmp_path / "out.txt"
    with _staging(host) as session:
        session.fetch_path(remote_path, local_dest)
    assert local_dest.read_bytes() == b"hello from the container"
    assert host.ran(f"test -d {remote_path}")
    assert not host.ran("tar -cf")  # a file never goes through the tar path


def test_read_file_reads_a_remote_file_into_memory_without_writing_here(monkeypatch):
    # Nothing lands on this host, so the in-container host-writable guard must not be reached: a server
    # in a container reading its own scratch output has no bind mount to write it to.
    from docker_mcp.backend import _ssh_proxy

    monkeypatch.setattr(_ssh_proxy, "assert_host_writable", lambda path: pytest.fail("wrote to this host"))
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.remote_files[remote_path] = b'{"report": true}'
    with _staging(host) as session:
        assert session.file_size(remote_path) == 16
        assert session.read_file(remote_path) == b'{"report": true}'


def test_file_size_is_none_when_the_command_wrote_nothing():
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.missing.add(remote_path)
    with _staging(host) as session:
        assert session.file_size(remote_path) is None


def test_fetch_path_pulls_a_remote_directory_via_tar(tmp_path):
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host = ScriptedHost(
        directories={remote_path},
        remote_content={remote_path: {"a.txt": b"A", "sub/b.txt": b"B"}},
    )
    local_dest = tmp_path / "outdir"
    with _staging(host) as session:
        session.fetch_path(remote_path, local_dest)
    assert (local_dest / "a.txt").read_bytes() == b"A"
    assert (local_dest / "sub" / "b.txt").read_bytes() == b"B"
    # The temporary download archive is packed beside the source and removed once fetched, mirroring
    # how an uploaded one is cleaned up during staging.
    archive_path = f"{ScriptedHost._STAGE_ROOT}/fetchout1.tar"
    assert host.ran(f"tar -cf {archive_path} -C {ScriptedHost._STAGE_ROOT} fetch1")
    assert host.ran(f"rm -rf {archive_path}")


def test_fetch_path_refuses_when_the_intermediate_extraction_path_already_exists(tmp_path):
    """
    The tar's top-level member is named after `remote_path`'s basename, so extraction lands at
    `local_dest.parent / <that basename>` before the final rename to `local_dest`. If something
    unrelated already occupies that intermediate path, `extractall` would merge into it rather than
    fail — refused upfront instead, before any remote work happens.
    """
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host = ScriptedHost(directories={remote_path}, remote_content={remote_path: {"a.txt": b"A"}})
    local_dest = tmp_path / "outdir"
    (tmp_path / "fetch1").mkdir()
    (tmp_path / "fetch1" / "unrelated.txt").write_text("do not touch", encoding="utf-8")
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="already exists"):
            session.fetch_path(remote_path, local_dest)
    assert (tmp_path / "fetch1" / "unrelated.txt").read_text(encoding="utf-8") == "do not touch"
    assert not local_dest.exists()
    assert not host.ran("tar -cf")  # refused before any remote work


def test_fetch_path_refuses_an_existing_local_destination(tmp_path):
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.remote_files[remote_path] = b"data"
    local_dest = tmp_path / "already-here.txt"
    local_dest.write_text("existing", encoding="utf-8")
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="already exists"):
            session.fetch_path(remote_path, local_dest)
    assert local_dest.read_text(encoding="utf-8") == "existing"  # untouched
    assert not host.ran(f"test -d {remote_path}")  # refused before ever contacting the remote


def test_fetch_path_refuses_when_local_dest_parent_is_missing(tmp_path):
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.remote_files[remote_path] = b"data"
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="not a directory"):
            session.fetch_path(remote_path, tmp_path / "nope" / "out.txt")


def test_fetch_path_raises_when_the_remote_path_is_missing(tmp_path):
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.missing.add(remote_path)
    with _staging(host) as session:
        with pytest.raises(FileNotFoundError):
            session.fetch_path(remote_path, tmp_path / "out.txt")


def test_fetch_path_refuses_an_oversized_file(tmp_path, monkeypatch):
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_BYTES", 4)
    host = ScriptedHost()
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host.sftp.remote_files[remote_path] = b"this is definitely too big"
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="past the staging limit"):
            session.fetch_path(remote_path, tmp_path / "out.txt")


def test_fetch_path_refuses_an_oversized_directory_by_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_BYTES", 4)
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    host = ScriptedHost(directories={remote_path}, remote_content={remote_path: {"big.bin": b"x" * 4096}})
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="past the staging limit"):
            session.fetch_path(remote_path, tmp_path / "outdir")
    # Refused before extraction, but the remote archive is still cleaned up.
    assert host.ran("rm -rf")
    assert not (tmp_path / "outdir").exists()


def test_fetch_path_refuses_a_directory_with_too_many_entries(tmp_path, monkeypatch):
    monkeypatch.setattr("docker_mcp.backend._ssh_proxy._MAX_STAGE_FILES", 2)
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    content = {f"f{i}": b"x" for i in range(5)}
    host = ScriptedHost(directories={remote_path}, remote_content={remote_path: content})
    with _staging(host) as session:
        with pytest.raises(ToolInputError, match="past the staging limit"):
            session.fetch_path(remote_path, tmp_path / "outdir")
    assert not (tmp_path / "outdir").exists()


def test_fetch_path_refuses_an_archive_member_that_escapes_the_destination(tmp_path):
    """
    A well-behaved `docker compose cp`/`tar` would never produce this, but the whole point of
    `tarfile`'s "data" extraction filter is not needing to trust that: a member naming a path outside
    the destination is refused rather than silently written there.
    """
    remote_path = f"{ScriptedHost._STAGE_ROOT}/fetch1"
    evil = [("../escaped.txt", b"pwned")]
    host = ScriptedHost(directories={remote_path}, remote_content={remote_path: evil})
    with _staging(host) as session:
        with pytest.raises(tarfile.TarError, match="outside the destination"):
            session.fetch_path(remote_path, tmp_path / "outdir")
    assert not (tmp_path / "escaped.txt").exists()
    # Cleaned up remotely even though extraction failed.
    assert host.ran("rm -rf")


# --- variables sent on stdin ---------------------------------------------------------------------

# Values a shell or `printf %b` could mangle: newlines (including a trailing one), quotes, expansions,
# backslashes, a literal octal escape and printf directives, non-ASCII, and empty.
_TRICKY_VALUES = {
    "MULTI": "line1\nline2\n\n",
    "QUOTED": 'it\'s "q" $(x) `y` ;&| \\ \\0101 %s %b',
    "UNICODE": "caf\u00e9 \u2603",
    "EMPTY": "",
}


def _run_wrapped_locally(env, *, stdin=None):
    """Run the real wrapper script under this machine's /bin/sh, feeding `env` the way exec_remote does."""
    names = list(env)
    printer = 'for n in "$@"; do eval "printf \'%s\\\\0\' \\"\\${$n}\\""; done'
    script = PosixDialect().wrap_with_timeout(["sh", "-c", printer, "sh", *names], timeout=20, env_names=names)
    payload = stdin if stdin is not None else "".join(f"{encode_env_value(v)}\n" for v in env.values()).encode()
    body = shlex.split(script)[2]
    return subprocess.run(["/bin/sh", "-c", body], input=payload, capture_output=True, timeout=60)  # noqa: S603


def test_values_sent_on_stdin_reach_the_command_exactly():
    result = _run_wrapped_locally(_TRICKY_VALUES)
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"".join(v.encode() + b"\0" for v in _TRICKY_VALUES.values())


def test_a_callers_variable_cannot_change_the_wrappers_own(tmp_path):
    # The wrapper's trap removes the file named by its own `m`; a caller's `m` must not redirect it.
    victim = tmp_path / "keep-me"
    victim.write_text("x")
    result = _run_wrapped_locally({"m": str(victim), "pid": "1", "ec": "9", "i": "5"})
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{victim}\0".encode() + b"1\0" + b"9\0" + b"5\0"
    assert victim.exists()


def test_stdin_ending_early_exits_125_without_running_the_command():
    result = _run_wrapped_locally({"A": "1", "B": "2"}, stdin=f"{encode_env_value('1')}\n".encode())
    assert result.returncode == 125
    assert b"did not receive every variable" in result.stderr
    assert result.stdout == b""


def test_without_variables_the_wrapper_launches_the_command_as_before():
    body = shlex.split(PosixDialect().wrap_with_timeout(["docker", "ps"], timeout=5))[2]
    assert "docker ps & pid=$!" in body.splitlines()
    assert "read" not in body


def test_exec_remote_sends_the_values_on_stdin_and_closes_it():
    channel = FakeChannel(stdout=[b"ok"])
    exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5, env={"TOKEN": "s3 cret"})
    assert channel.sent == f"{encode_env_value('s3 cret')}\n".encode()
    assert channel.write_shut
    assert channel.executed is not None and "s3 cret" not in channel.executed


def test_exec_remote_sends_nothing_without_variables():
    channel = FakeChannel(stdout=[b"ok"])
    exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5)
    assert (channel.sent, channel.write_shut) == (b"", False)


@pytest.mark.parametrize(
    "name", ["1ABC", "A-B", "A B", "A;rm", "DOCKER_MCP_SERVER_LINE", "docker_mcp_server_value_0", "UID", "BASH_ENV"]
)
def test_exec_remote_refuses_a_name_that_could_break_or_reach_into_the_script(name):
    channel = FakeChannel()
    with pytest.raises(ValueError, match="not a plain variable name a shell can assign"):
        exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5, env={name: "x"})
    assert channel.executed is None


def test_exec_remote_refuses_a_nul_byte_without_repeating_the_value():
    channel = FakeChannel()
    with pytest.raises(ValueError, match="'TOKEN'.*NUL") as caught:
        exec_remote(fake_client(channel), ["docker", "ps"], max_output_bytes=_CAP, timeout=5, env={"TOKEN": "a\0b"})
    assert "a\0b" not in str(caught.value)
