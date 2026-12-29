"""What happened to a container and what that shows, worked out from what Docker says of it.

Docker records a stop as two or three events and a restart as up to six, none of which says that they are one thing.
Read singly they mislead: the signal that begins a restart looks like somebody killing the container.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from docker_mcp._words import lasting, moment, written
from docker_mcp.backend._record import Done
from docker_mcp.objects.containers import Container, ContainerEvent, Usage

# What says how a container got to where it is.  The rest, chiefly the exec events of each health check, would
# push these out.
TELLING_EVENTS = [
    *("create", "start", "restart", "die", "oom", "kill", "stop"),
    *("pause", "unpause", "commit", "health_status", "update", "rename", "destroy"),
]
# Linux's numbers, which are the container's; Python's `signal` has those of whatever this runs on.
_SIGNALS = {1: "HUP", 2: "INT", 3: "QUIT", 4: "ILL", 6: "ABRT", 7: "BUS", 8: "FPE", 9: "KILL", 10: "USR1", 11: "SEGV"}
_SIGNALS |= {12: "USR2", 13: "PIPE", 14: "ALRM", 15: "TERM", 18: "CONT", 19: "STOP", 28: "WINCH"}
_NUMBERS = {name: number for number, name in _SIGNALS.items()}
_KILL, _TERM = 9, 15
_KILLED = 128 + _KILL
_JUST_NOW = timedelta(seconds=5)
# How long after a signal an exit is put down to it, and after running out of memory.
_SIGNAL_SECONDS = 10
_OOM_SECONDS = 2
# A restart starts the container as soon as it has stopped.
_RESTART_SECONDS = 5
# Docker pauses a container to commit it, and lets it go on as soon as it has.
_COMMIT_SECONDS = 1
# How far an event may be from when this server did something and still be its: the clocks are only compared to
# within the time a call takes.
_CLOCK_SECONDS = 2
_PLAIN = {
    "create": "created",
    "start": "started",
    "restart": "restarted",
    "pause": "paused",
    "unpause": "unpaused",
    "commit": "committed to an image",
    "update": "limits or restart policy changed",
    "destroy": "removed",
}
_BY_US = " by `container_write`"
_NEARLY_FULL = 90
_QUOTED = 200
# Docker says what it was doing before it says what went wrong, which is what must not be cut off.
_ERROR_QUOTED = 500


@dataclass
class Happening:
    """One thing that happened to a container, from however many events Docker has for it.

    Attributes:
        kind: "exit" when it ended without Docker being asked to end it, or else the word of Docker's event.
        at: when it began, in seconds since 1970.
        ended: when the container's process ended, if this ended it.
        exit_code: what the process ended with.
        signal: the signal Docker sent first.
        forced_after: how many seconds it was given to stop before it was killed.
        out_of_memory: it ended just as a process in it was killed for want of memory.
        policy_started: its restart policy started it again.
        since_start: the run this ended began within the events there are, so nothing about it is missing.
        ours: this server did it.
        detail: what else the event says.
    """

    kind: str
    at: float
    ended: float | None = None
    exit_code: int | None = None
    signal: int | None = None
    forced_after: int | None = None
    out_of_memory: bool = False
    policy_started: bool = False
    since_start: bool = False
    ours: bool = False
    detail: str = ""


@dataclass
class _Event:
    action: str
    at: float
    attributes: dict[str, Any]

    def number(self, name: str) -> int | None:
        text = str(self.attributes.get(name) or "")
        return int(text) if re.fullmatch(r"-?\d+", text) else None


def _signal_name(number: int | None) -> str:
    return "a signal" if number is None else f"SIG{_SIGNALS[number]}" if number in _SIGNALS else f"signal {number}"


def _stop_signal(document: dict[str, Any]) -> int:
    given = str((document.get("Config") or {}).get("StopSignal") or "").upper().removeprefix("SIG")
    return int(given) if given.isdecimal() else _NUMBERS.get(given, _TERM)


def _in_order(found: Iterable[dict[str, Any]]) -> list[_Event]:
    events = [
        _Event(
            event.get("Action") or event.get("status") or "unknown",
            event["timeNano"] / 1e9 if event.get("timeNano") else float(event["time"]),
            (event.get("Actor") or {}).get("Attributes") or {},
        )
        for event in found
    ]
    # Older Engines record the end of the process before the stop that ended it.
    for index in range(len(events) - 1):
        if (events[index].action, events[index + 1].action) == ("die", "stop"):
            events[index], events[index + 1] = events[index + 1], events[index]
    return events


class _Reader:
    # Goes through a container's events and puts together those that are one thing.
    def __init__(self, document: dict[str, Any], events: list[_Event]) -> None:
        self.events = events
        self.stop_signal = _stop_signal(document)
        self.found: list[Happening] = []
        self.signals: list[_Event] = []
        self.stopping = self.running = False
        self.oom: float | None = None
        # Docker counts the starts its restart policy made since the last one somebody asked for.
        starts = [index for index, event in enumerate(events) if event.action == "start"]
        count = document.get("RestartCount") or 0
        self.by_policy = set(starts[-count:]) if count else set()
        self.by_commit: set[int] = set()
        for index in range(1, len(events) - 1):
            before, commit, after = events[index - 1 : index + 2]
            if [before.action, commit.action, after.action] == ["pause", "commit", "unpause"]:
                self.by_commit |= {index - 1, index + 1} if after.at - commit.at <= _COMMIT_SECONDS else set()

    def read(self) -> list[Happening]:
        for index, event in enumerate(self.events):
            following = self.events[index + 1].action if index + 1 < len(self.events) else None
            match event.action:
                case "kill":
                    self.signals.append(event)
                case "stop":
                    self.stopping = True
                case "oom":
                    self._out_of_memory()
                    self.oom = event.at
                case "die":
                    self._end(event)
                case "start":
                    self._start(event, restart=following == "restart", by_policy=index in self.by_policy)
                case "restart" if index and self.events[index - 1].action == "start":
                    pass
                case "pause" | "unpause" if index in self.by_commit:
                    pass
                case _:
                    self._other(event)
        self._sent(self.signals)
        self._out_of_memory()
        return sorted(self.found, key=lambda happening: happening.at)

    def _sent(self, signals: Iterable[_Event]) -> None:
        self.found += [Happening("kill", event.at, signal=event.number("signal")) for event in signals]

    def _out_of_memory(self) -> None:
        if self.oom is not None:
            self.found.append(Happening("oom", self.oom))
        self.oom = None

    def _ended_by(self, at: float) -> list[_Event]:
        # The signals that ended it: none, the one that did, or the one it ignored and the SIGKILL after it.
        numbers = [event.number("signal") for event in self.signals]
        if self.stopping:
            given_time = numbers[-2:] == [self.stop_signal, _KILL] and self.stop_signal != _KILL
            return self.signals[-2:] if given_time else self.signals[-1:]
        return [event for event in self.signals[-1:] if at - event.at <= _SIGNAL_SECONDS]

    def _end(self, event: _Event) -> None:
        by = self._ended_by(event.at)
        self._sent(self.signals[: len(self.signals) - len(by)])
        kind = "stop" if self.stopping else "kill" if by else "exit"
        out_of_memory = kind == "exit" and self.oom is not None and event.at - self.oom <= _OOM_SECONDS
        if out_of_memory:
            self.oom = None
        self._out_of_memory()
        self.found.append(
            Happening(
                kind,
                by[0].at if by else event.at,
                ended=event.at,
                exit_code=event.number("exitCode"),
                signal=by[0].number("signal") if by else None,
                forced_after=round(by[1].at - by[0].at) if len(by) > 1 else None,
                out_of_memory=out_of_memory,
                since_start=self.running,
            )
        )
        self.signals, self.stopping, self.running = [], False, False

    def _start(self, event: _Event, *, restart: bool, by_policy: bool) -> None:
        self.running = True
        last = next((happening for happening in reversed(self.found) if happening.ended is not None), None)
        if restart and last and last.kind == "stop" and event.at - (last.ended or 0) <= _RESTART_SECONDS:
            last.kind = "restart"
        elif by_policy and last:
            last.policy_started = True
        else:
            self.found.append(Happening("restart" if restart else "start", event.at))

    def _other(self, event: _Event) -> None:
        kind, _, detail = event.action.partition(": ")
        if kind == "rename":
            detail = str(event.attributes.get("oldName") or "").lstrip("/")
        self.found.append(Happening(kind, event.at, detail=detail))


def history(document: dict[str, Any], found: Iterable[dict[str, Any]], done: Iterable[Done]) -> list[Happening]:
    """What happened to a container.

    Args:
        document: its inspect document
        found: Docker's document for each event, oldest first
        done: what this server did to it, by its host's clock

    Returns:
        list: what happened, oldest first
    """
    happened = _Reader(document, _in_order(found)).read()
    for ours in done:
        for happening in happened:
            near = ours.began - _CLOCK_SECONDS <= happening.at <= (ours.ended or ours.began) + _CLOCK_SECONDS
            if near and happening.kind == ours.action and not happening.ours:
                happening.ours = True
                break
    return happened


def _ignored(happening: Happening) -> str:
    return f"ignored {_signal_name(happening.signal)}, so killed after {happening.forced_after} s"


def _how_it_went(happening: Happening) -> str:
    # A SIGKILL leaves it no choice, and one signalled in a way its events do not tell of may have had none.
    if happening.forced_after is not None:
        return f": {_ignored(happening)}"
    chose = happening.signal not in (None, _KILL)
    return f": exited by itself after {_signal_name(happening.signal)}" if chose else ""


def _how_it_stopped(happening: Happening) -> str:
    code = "" if happening.exit_code is None else f"exit code {happening.exit_code}"
    if happening.forced_after is None:
        return code
    return f"{_ignored(happening)}, {code}" if code else _ignored(happening)


def _said(happening: Happening) -> str:
    by = _BY_US if happening.ours else ""
    code = "" if happening.exit_code is None else f" with code {happening.exit_code}"
    match happening.kind:
        case "exit":
            text = f"ran out of memory and exited{code}" if happening.out_of_memory else f"exited{code}"
        case "stop" | "restart" if happening.ended is not None:
            how = _how_it_stopped(happening)
            text = ("stopped" if happening.kind == "stop" else "restarted") + by + (f": {how}" if how else "")
        case "kill":
            text = f"sent {_signal_name(happening.signal)}{by}"
            text += "" if happening.ended is None else f" and exited{code}"
        case "oom":
            text = "a process in it was killed for want of memory"
        case "health_status":
            text = f"became {happening.detail or 'of another health'}"
        case "rename":
            text = f"renamed{by}" + (f", from {happening.detail}" if happening.detail else "")
        case kind:
            text = _PLAIN.get(kind, kind) + by
    return text + ("; its restart policy started it again" if happening.policy_started else "")


def _time(seconds: float) -> str:
    return written(datetime.fromtimestamp(seconds, UTC)) or ""


def events(happened: Iterable[Happening]) -> list[ContainerEvent]:
    """What happened to a container, as a client is shown it.

    Args:
        happened: what happened, oldest first

    Returns:
        list: each, with what came several times running given once
    """
    told: list[ContainerEvent] = []
    for happening in happened:
        at, text = _time(happening.at), _said(happening)
        if told and told[-1]["event"] == text:
            told[-1]["times"], told[-1]["last_at"] = told[-1].get("times", 1) + 1, at
        else:
            told.append({"at": at, "event": text})
    return told


# --- what it shows ----------------------------------------------------------------------------------


@dataclass
class Evidence:
    """What was read of a container for a diagnosis.

    Attributes:
        document: its inspect document.
        shown: the summary made from that.
        happened: what happened to it, or None when that could not be read.
        errors: the lines of its log that look like errors, with when each was written if that is known; None when the
            log was not looked at.
        log_lines: how many lines were read, or None when the log could not be.
        last_line: the last of them, as `errors` has them, or None when there is none.
        usage: what it is using, when that was looked at.
    """

    document: dict[str, Any]
    shown: Container
    happened: list[Happening] | None
    errors: list[tuple[datetime | None, str]] | None = None
    log_lines: int | None = None
    last_line: tuple[datetime | None, str] | None = None
    usage: Usage | None = None


def _meaning(code: int | None) -> str:
    if code == 126:
        return " (usually a command that could not be run)"
    if code == 127:
        return " (usually a command that was not found)"
    if code is not None and code - 128 in _SIGNALS:
        return f" (usually {_signal_name(code - 128)})"
    return ""


def _quoted(text: str, most: int = _QUOTED) -> str:
    return f'"{text}"' if len(text) <= most else f'"{text[:most]}..."'


def _after(document: dict[str, Any]) -> str:
    # How long the run that failed lasted, which its age since then was taken for.
    state = document.get("State") or {}
    started, finished = moment(state.get("StartedAt")), moment(state.get("FinishedAt"))
    if not (started and finished) or finished < started:
        return ""
    seconds = (finished - started).total_seconds()
    long = lasting(seconds)
    return f" after {seconds:.1f} s" if seconds < 60 else f" after {long[:1].lower()}{long[1:]}"


def _why_down(evidence: Evidence, last: Happening | None) -> tuple[str, bool]:
    # Why it is not running, and whether that is a failure whose cause is still to be found.
    code = evidence.shown.get("exit_code")
    if last is None or (last.kind == "exit" and not last.since_start):
        if code == 0:
            return "Exited with code 0.", False
        gone = "could not be read" if evidence.happened is None else "are no longer kept"
        ended = f"Exited with code {code}{_meaning(code)}."
        return f"{ended}  It failed or was stopped: Docker's events from then {gone}.", True
    # That somebody asked for it is what tells it from a failure, which 137 is otherwise taken for.
    by = _BY_US if last.ours else " on request"
    if last.kind == "stop":
        return f"Stopped{by}{_how_it_went(last)}.", False
    if last.kind == "kill":
        return f"Killed{by} with {_signal_name(last.signal)}.", False
    if last.out_of_memory:
        limit = (evidence.shown.get("limits") or {}).get("memory")
        given = f"limit {limit}" if limit else "with no limit of its own"
        return f"Failed{_after(evidence.document)}: out of memory, {given}.", False
    if last.exit_code == 0:
        return "Finished with exit code 0.", False
    failed = f"Failed with exit code {code}{_meaning(code)}{_after(evidence.document)}."
    if code == _KILLED:
        # Docker does not always note that it was for memory, so that is offered and not said.
        failed += "  Nobody asked Docker to stop it; the usual cause is too little memory."
    return failed, True


def _down(evidence: Evidence) -> tuple[list[str], bool]:
    shown, state = evidence.shown, evidence.shown.get("state")
    if error := shown.get("error"):
        return [f"Docker could not start it: {_quoted(error, _ERROR_QUOTED)}."], False
    if state == "created":
        return ["Never started."], False
    ends = [happening for happening in evidence.happened or [] if happening.ended is not None]
    why, unexplained = _why_down(evidence, ends[-1] if ends else None)
    found = [why]
    count, policy = shown.get("restart_count") or 0, shown.get("restart_policy", "")
    if state == "restarting":
        found.append(f"In a restart loop: restarted {_times(count)} by policy {policy}.")
    elif count and policy == f"on-failure:{count}":
        found.append(f"Restarted {_times(count)} by policy {policy}, which has given up.")
    return found, unexplained


def needs_past(document: dict[str, Any]) -> bool:
    """Whether what happened to a container has anything to add to its `status`.

    Args:
        document: its inspect document

    Returns:
        bool: False for one that is simply running, or never has
    """
    state = document.get("State") or {}
    return state.get("Status") not in ("running", "created") or bool(document.get("RestartCount"))


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def _up(evidence: Evidence) -> list[str]:
    shown, found = evidence.shown, []
    state = evidence.document.get("State") or {}
    health = state.get("Health") or {}
    if shown.get("state") == "paused":
        pauses = [happening for happening in evidence.happened or [] if happening.kind == "pause"]
        found.append(f"Paused{_BY_US if pauses and pauses[-1].ours else ''}.")
    if count := shown.get("restart_count"):
        ends = [happening for happening in evidence.happened or [] if happening.policy_started]
        code = f", last after exit code {ends[-1].exit_code}{_meaning(ends[-1].exit_code)}" if ends else ""
        found.append(f"Restarted {_times(count)} by its restart policy{code}.")
    if health.get("Status") == "unhealthy":
        last = (health.get("Log") or [{}])[-1]
        output = (last.get("Output") or "").strip()
        said = f": {_quoted(output)}" if output else ""
        found.append(f"Health check failed {_times(health.get('FailingStreak') or 1)} running{said}.")
    elif health.get("Status") in ("starting", "healthy"):
        found.append("Health check " + ("passes." if health["Status"] == "healthy" else "has not passed yet."))
    if state.get("OOMKilled"):
        found.append("A process in it ran out of memory.")
    if (percent := (evidence.usage or {}).get("memory_percent") or 0) >= _NEARLY_FULL:
        found.append(f"Using {percent}% of its memory.")
    return found


def _how_long(shown: Container) -> list[str]:
    # One that is paused is said to be, and that is what matters of it.
    if shown.get("state") != "running":
        return []
    since = shown.get("state_age", "")
    return [f"Running for {since[:1].lower()}{since[1:]}." if since else "Running."]


def _since_it_started(evidence: Evidence, up: bool, lines: list[tuple[datetime | None, str]]) -> list[str]:
    started = moment((evidence.document.get("State") or {}).get("StartedAt"))
    # The log keeps what earlier runs wrote, which says nothing about the last one.  One that failed may have written
    # its first lines before Docker noted that it had started.
    since = started and started - timedelta(seconds=0 if up else 1)
    return [text for at, text in lines if since is None or (at or since) >= since]


def _what_went_well(evidence: Evidence) -> list[str]:
    log = "Its log could not be read." if evidence.log_lines is None else "Nothing like an error logged."
    return [log] if evidence.shown.get("health") else [log, "No health check."]


def findings(evidence: Evidence, just: str = "") -> list[str]:
    """How a container is, and why, as far as the evidence shows; the `status` of one is these in a line.

    Args:
        evidence: what was read
        just: what was just seen of it, said first

    Returns:
        list: a sentence or two each, most important first; never empty
    """
    up = evidence.shown.get("state") in ("running", "paused")
    errors = _since_it_started(evidence, up, evidence.errors or [])
    last = [f"Last line logged like an error: {_quoted(errors[-1])}."] if errors else []
    if up:
        found = ([just] if just else _how_long(evidence.shown)) + _up(evidence) + last
        # Only where the log was looked at: that it was not is no news.
        if evidence.errors is not None and not last:
            found += _what_went_well(evidence)
        return found
    down, unexplained = _down(evidence)
    found = ([just] if just else []) + down
    if unexplained and evidence.errors is not None:
        found += last or [_no_error_logged(evidence)]
    return found


def _no_error_logged(evidence: Evidence) -> str:
    if evidence.log_lines is None:
        return "Cause not found: its log could not be read."
    if evidence.last_line is None:
        return "Cause not found: its log is empty."
    # Whatever it wrote last is the best there is to go on, and may well say why in words not looked for.
    written = _since_it_started(evidence, False, [evidence.last_line])
    return f"Last line logged: {_quoted(written[0])}." if written else "Cause not found: that run logged nothing."


def lacks_its_end(document: dict[str, Any], events: list[dict[str, Any]], read_at: datetime | None) -> bool:
    """Whether a container has only just ended, and Docker's events do not say so yet.

    Docker shows one as exited up to a tenth of a second before it has the event, or gives no events at all then.

    Args:
        document: its inspect document
        events: Docker's events for it
        read_at: when those were read, by the daemon's clock, or None when that is not known

    Returns:
        bool: False too for one that ended longer ago, whose events may simply be gone
    """
    state = document.get("State") or {}
    started, finished = moment(state.get("StartedAt")), moment(state.get("FinishedAt"))
    if state.get("Status") in ("running", "paused", "created") or not (started and finished and read_at):
        return False
    if read_at - finished > _JUST_NOW:
        return False
    return not any(each.ended is not None and each.ended >= started.timestamp() for each in history({}, events, []))


def ended_with_its_own_code(document: dict[str, Any]) -> bool:
    """Whether a stopped container gave an exit code of its own choosing, and not 0.

    Args:
        document: its inspect document

    Returns:
        bool: False where the code only says that it was killed, or ended on the signal that asked it to stop
    """
    code = (document.get("State") or {}).get("ExitCode") or 0
    return code not in (0, _KILLED, 128 + _stop_signal(document))


def last_signalled(events: list[dict[str, Any]]) -> datetime | None:
    """When a container was last sent a signal, by the clock its log lines have too.

    Args:
        events: Docker's events for it

    Returns:
        datetime or None: when, or None when no event says so
    """
    sent = [each for each in history({}, events, []) if each.signal is not None]
    return datetime.fromtimestamp(sent[-1].at, UTC) if sent else None


def before_it_started_again(happened: list[Happening] | None) -> str:
    """How the run that a restart ended did so, for the `status` it gives.

    Args:
        happened: what happened to the container, or None when that could not be read

    Returns:
        str: a sentence, or nothing where it was not running, ended as it was asked to, or that is not known
    """
    last = next((each for each in reversed(happened or []) if each.kind == "restart"), None)
    if last is None or last.ended is None:
        return ""
    if last.forced_after is not None:
        how = _ignored(last)
        return f"{how[:1].upper()}{how[1:]}."
    # Ending cleanly, or on the signal itself, is what was asked of it.
    expected = (None, 0, 128 + (last.signal or 0))
    return "" if last.exit_code in expected else f"Stopped with exit code {last.exit_code}."
