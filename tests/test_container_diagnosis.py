"""What a container's events are put together as, and what a diagnosis says they and the rest show."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from docker_mcp._operations import OPERATIONS, Effect
from docker_mcp._words import moment
from docker_mcp.backend import _record, containers
from docker_mcp.backend._record import Done
from docker_mcp.objects import container_diagnosis as diagnosis
from docker_mcp.objects import containers as model

US = " by `container_write`"


def event(at, action, **attributes):
    return {"time": int(at), "timeNano": int(at * 1e9), "Action": action, "Actor": {"Attributes": attributes}}


def killed(at, signal):
    return event(at, "kill", signal=str(signal))


def died(at, code):
    return event(at, "die", exitCode=str(code))


def said(*events, done=(), **document):
    return [told["event"] for told in diagnosis.events(diagnosis.history(document, events, done))]


MADE = (event(0, "create"), event(1, "start"))


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([killed(20, 15), event(21, "stop"), died(21, 0)], "stopped: exit code 0"),
        # As an older Engine orders them.
        ([killed(20, 15), died(21, 0), event(21, "stop")], "stopped: exit code 0"),
        (
            [killed(20, 15), killed(30, 9), event(30, "stop"), died(30, 137)],
            "stopped: ignored SIGTERM, so killed after 10 s, exit code 137",
        ),
        (
            [killed(20, 15), event(21, "stop"), died(21, 0), event(21.2, "start"), event(21.2, "restart")],
            "restarted: exit code 0",
        ),
        ([killed(20, 9), died(20.1, 137)], "sent SIGKILL and exited with code 137"),
        ([killed(20, 15), died(30, 0)], "sent SIGTERM and exited with code 0"),
        ([killed(20, 1)], "sent SIGHUP"),
        ([killed(20, 34)], "sent signal 34"),
        ([event(20, "kill")], "sent a signal"),
        ([died(20, 3)], "exited with code 3"),
        ([event(20, "die")], "exited"),
        ([event(20, "oom"), died(22, 137)], "ran out of memory and exited with code 137"),
        ([event(20, "oom")], "a process in it was killed for want of memory"),
        ([event(20, "stop"), event(20, "die")], "stopped"),
        ([event(20, "health_status: unhealthy")], "became unhealthy"),
        ([event(20, "rename", oldName="/old")], "renamed, from old"),
        ([event(20, "rename")], "renamed"),
        ([event(20, "update")], "limits or restart policy changed"),
        ([event(20, "pause")], "paused"),
        ([event(20, "novel")], "novel"),
    ],
)
def test_what_docker_records_as_several_events_is_one_thing(events, expected):
    assert said(*MADE, *events) == ["created", "started", expected]


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        # A signal long before is not why it ended.
        ([killed(5, 1), died(15.1, 3)], ["sent SIGHUP", "exited with code 3"]),
        ([killed(5, 1), killed(20, 15), event(21, "stop"), died(21, 0)], ["sent SIGHUP", "stopped: exit code 0"]),
        # Nor did a SIGHUP it lived through begin the stop that a later SIGKILL ended.
        (
            [killed(5, 1), killed(20, 9), event(20, "stop"), died(20, 137)],
            ["sent SIGHUP", "stopped: exit code 137"],
        ),
        (
            [event(5, "oom"), died(7.1, 1)],
            ["a process in it was killed for want of memory", "exited with code 1"],
        ),
        (
            [event(5, "oom"), event(6, "oom"), killed(6.5, 9), died(6.5, 137)],
            ["a process in it was killed for want of memory", "sent SIGKILL and exited with code 137"],
        ),
        ([killed(5, 15), event(6, "stop"), died(6, 0), event(60, "start")], ["stopped: exit code 0", "started"]),
        (
            [killed(5, 15), event(6, "stop"), died(6, 0), event(11.1, "start"), event(11.1, "restart")],
            ["stopped: exit code 0", "restarted"],
        ),
        ([died(5, 3), event(5.1, "start"), event(5.1, "restart")], ["exited with code 3", "restarted"]),
        ([killed(5, 15), event(6, "unpause"), event(6, "stop"), died(6, 0)], ["stopped: exit code 0", "unpaused"]),
    ],
)
def test_what_is_not_one_thing_is_kept_apart(events, expected):
    assert said(*MADE, *events) == ["created", "started", *expected]


def test_the_stop_signal_is_the_containers_own():
    events = [killed(20, 3), killed(21, 9), event(21, "stop"), died(21, 137)]
    for signal in ("SIGQUIT", "quit", "3"):
        assert "ignored SIGQUIT" in said(*events, Config={"StopSignal": signal})[0]
    # Not what this one is stopped with, so not what the stop sent first.
    assert said(*events) == ["sent SIGQUIT", "stopped: exit code 137"]
    kills = [killed(20, 9), killed(21, 9), event(21, "stop"), died(21, 137)]
    assert said(*kills, Config={"StopSignal": "SIGKILL"}) == ["sent SIGKILL", "stopped: exit code 137"]


def test_a_start_is_put_down_to_the_restart_policy_only_when_docker_counts_it():
    loop = [died(2, 3), event(3, "start"), died(4, 3), event(5, "start"), died(6, 3)]
    again = "exited with code 3; its restart policy started it again"
    assert said(*MADE, *loop, RestartCount=2)[2:] == [again, "exited with code 3"]
    assert said(*MADE, *loop, RestartCount=1)[2:] == ["exited with code 3", "started", again, "exited with code 3"]
    assert said(*MADE, *loop)[2:] == ["exited with code 3", "started"] * 2 + ["exited with code 3"]


def test_the_same_thing_several_times_running_is_given_once():
    happened = diagnosis.history({}, [killed(5, 1), killed(7, 1), killed(9, 1), event(10, "pause")], [])
    assert diagnosis.events(happened) == [
        {"at": "1970-01-01T00:00:05Z", "event": "sent SIGHUP", "times": 3, "last_at": "1970-01-01T00:00:09Z"},
        {"at": "1970-01-01T00:00:10Z", "event": "paused"},
    ]


RESTART = [killed(20, 15), killed(30, 9), event(30, "stop"), died(30, 137), event(30, "start"), event(30, "restart")]


def test_what_this_server_did_is_said_to_be_its_doing():
    done = [Done("web", "restart", 19.5, 30.5)]
    assert said(*RESTART, done=done)[0].startswith(f"restarted{US}: ignored SIGTERM")
    for action in ("create", "start", "pause", "unpause", "update"):
        [text] = said(event(20, action), done=[Done("web", action, 20, 20)])
        assert text.endswith(US)
    assert said(killed(20, 1), done=[Done("web", "kill", 20, 20)]) == [f"sent SIGHUP{US}"]
    assert said(event(20, "rename", oldName="/a"), done=[Done("web", "rename", 20, 20)]) == [f"renamed{US}, from a"]


@pytest.mark.parametrize(
    "done",
    [
        [Done("web", "stop", 19.5, 30.5)],
        [Done("web", "restart", 22.1, 30.5)],
        [Done("web", "restart", 5, 17.9)],
    ],
)
def test_nothing_else_is(done):
    assert US not in said(*RESTART, done=done)[0]


def test_the_pause_docker_makes_to_commit_is_part_of_the_commit():
    events = [event(20, "pause"), event(25, "commit"), event(25.1, "unpause")]
    assert said(*events) == ["committed to an image"]
    assert said(*events, done=[Done("web", "commit", 20, 25)]) == [f"committed to an image{US}"]
    # Somebody else's pause, that the commit came in the middle of.
    events[2] = event(26.1, "unpause")
    assert said(*events) == ["paused", "committed to an image", "unpaused"]


def test_one_thing_done_accounts_for_one_that_happened():
    done = [Done("web", "kill", 20, 20)]
    assert said(killed(20, 1), killed(21, 1), done=done) == [f"sent SIGHUP{US}", "sent SIGHUP"]
    assert said(killed(20, 1), killed(21, 1), done=done * 2) == [f"sent SIGHUP{US}"]


# --- the record ---------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    _record._done.clear()
    times = iter(range(100, 200))
    monkeypatch.setattr(_record.time, "time", lambda: next(times))


def test_what_was_done_is_given_by_the_hosts_clock():
    with _record.recorded("web", "stop"):
        [doing] = _record.done_to("web", 0)
    assert (doing.began, doing.ended) == (100, 101)
    _record.note("web", "create", 90)
    with _record.recorded("other", "stop"):
        pass
    assert _record.done_to("web", 1000) == [Done("web", "stop", 1100, 1102), Done("web", "create", 1090, 1103)]


def test_what_failed_is_recorded_too_since_it_may_have_been_done():
    with pytest.raises(TimeoutError), _record.recorded("web", "stop"):
        raise TimeoutError
    assert _record.done_to("web", 0) == [Done("web", "stop", 100, 101)]


def test_only_so_much_is_kept():
    for number in range(_record._KEPT + 1):
        _record._done.append(Done(str(number), "stop", 0, 0))
    assert not _record.done_to("0", 0)
    assert _record.done_to("1", 0)


# --- the findings ---------------------------------------------------------------------------------------


def found(
    *events,
    state="exited",
    code=0,
    errors=(),
    log_lines: int | None = 3,
    last_line=None,
    usage=None,
    done=(),
    **document: Any,
):
    """The findings on a container in a state, that had these events since it started."""
    status = {"Status": state, "ExitCode": code, "StartedAt": "1970-01-01T00:00:01Z", **document.pop("State", {})}
    document = {"Id": "a" * 64, "State": status, **document}
    happened = None if events == (None,) else diagnosis.history(document, [*MADE, *events], done)
    logged = {"errors": list(errors), "log_lines": log_lines, "last_line": last_line}
    evidence = diagnosis.Evidence(document, model.summary(document), happened, usage=usage, **logged)
    return diagnosis.findings(evidence)


STOPPED = (killed(20, 15), event(21, "stop"), died(21, 0))
FORCED = (killed(20, 15), killed(30, 9), event(30, "stop"), died(30, 137))
BOOM = [(None, "Error: boom")]


@pytest.mark.parametrize(
    ("events", "code", "expected"),
    [
        (STOPPED, 0, "Stopped on request: exited by itself after SIGTERM."),
        # Told to stop with SIGKILL, or with a signal that is not known.
        ((killed(20, 9), event(20, "stop"), died(20, 137)), 137, "Stopped on request."),
        ((event(20, "stop"), died(20, 0)), 0, "Stopped on request."),
        (
            FORCED,
            137,
            "Stopped on request: ignored SIGTERM, so killed after 10 s.",
        ),
        (
            (killed(20, 9), died(20, 137)),
            137,
            "Killed on request with SIGKILL.",
        ),
        ((died(20, 0),), 0, "Finished with exit code 0."),
    ],
)
def test_a_container_that_is_down_and_did_not_fail(events, code, expected):
    # Whatever its log says is not why.
    assert found(*events, code=code, errors=BOOM) == [expected]


def test_who_stopped_it_is_said_where_it_was_this_server():
    assert found(*STOPPED, done=[Done("a", "stop", 20, 21)]) == [f"Stopped{US}: exited by itself after SIGTERM."]
    ours = [Done("a", "kill", 20, 21)]
    assert found(killed(20, 9), died(20, 137), code=137, done=ours) == [f"Killed{US} with SIGKILL."]


@pytest.mark.parametrize(
    ("code", "meaning"),
    [
        (3, ""),
        (126, " (usually a command that could not be run)"),
        (127, " (usually a command that was not found)"),
        (139, " (usually SIGSEGV)"),
        (255, ""),
    ],
)
def test_one_that_failed(code, meaning):
    [failed, cause] = found(died(20, code), code=code, errors=[*BOOM, (None, "x" * 201)])
    assert failed == f"Failed with exit code {code}{meaning}."
    assert cause == f'Last line logged like an error: "{"x" * 200}...".'


@pytest.mark.parametrize(
    ("ended", "after"),
    [("10.4", " after 0.4 s"), ("19", " after 9.0 s"), ("09", ""), (None, "")],
)
def test_a_failure_says_how_long_that_run_lasted(ended, after):
    state = {"StartedAt": "1970-01-01T00:00:10Z"}
    if ended:
        state["FinishedAt"] = f"1970-01-01T00:00:{ended}Z"
    assert found(died(20, 3), code=3, State=state)[0] == f"Failed with exit code 3{after}."
    assert found(event(20, "oom"), died(20, 137), code=137, State=state)[0].startswith(f"Failed{after}: out of memory")
    state["FinishedAt"] = "1970-01-01T03:00:10Z"
    assert found(died(20, 3), code=3, State=state)[0] == "Failed with exit code 3 after 3 hours."


@pytest.mark.parametrize(
    ("lines", "why"),
    [
        (None, "its log could not be read"),
        (0, "its log is empty"),
    ],
)
def test_a_failure_nothing_explains_is_said_to_be_one(lines, why):
    assert found(died(20, 3), code=3, log_lines=lines)[1] == f"Cause not found: {why}."


def test_an_error_from_an_earlier_run_is_not_the_cause():
    state = {"StartedAt": "1970-01-01T00:00:10Z"}
    before = (moment("1970-01-01T00:00:08Z"), "Error: old")
    at_once = (moment("1970-01-01T00:00:09.5Z"), "Error: new")
    assert found(died(20, 3), code=3, errors=[before], State=state)[1].startswith("Cause not found")
    assert found(died(20, 3), code=3, errors=[before, at_once], State=state)[1].endswith('"Error: new".')


def test_one_that_ran_out_of_memory():
    events = (event(20, "oom"), died(20, 137))
    limited: dict[str, Any] = {"HostConfig": {"Memory": 16 * 1024 * 1024}}
    assert found(*events, code=137, **limited) == ["Failed: out of memory, limit 16 MiB."]
    assert found(*events, code=137) == ["Failed: out of memory, with no limit of its own."]


@pytest.mark.parametrize(("events", "gone"), [((None,), "could not be read"), ((), "are no longer kept")])
def test_how_it_ended_is_not_guessed_without_the_events(events, gone):
    text = found(*events, code=137)[0]
    assert text == (
        f"Exited with code 137 (usually SIGKILL).  It failed or was stopped: Docker's events from then {gone}."
    )
    assert found(*events) == ["Exited with code 0."]


def test_nor_from_an_end_whose_beginning_is_missing():
    document = {"Id": "a" * 64, "State": {"Status": "exited", "ExitCode": 3, "StartedAt": "1970-01-01T00:00:01Z"}}
    happened = diagnosis.history(document, [died(20, 3)], [])
    evidence = diagnosis.Evidence(document, model.summary(document), happened, [], 0)
    assert "It failed or was stopped" in diagnosis.findings(evidence)[0]


def _policy(name, most=0) -> dict[str, Any]:
    return {"HostConfig": {"RestartPolicy": {"Name": name, "MaximumRetryCount": most}}}


def test_a_restart_policy_that_goes_on_or_gave_up():
    loop = (died(2, 3), event(3, "start"), died(4, 3))
    looping = found(*loop, state="restarting", code=3, RestartCount=1, errors=BOOM, **_policy("always"))
    assert looping[1:] == [
        "In a restart loop: restarted once by policy always.",
        'Last line logged like an error: "Error: boom".',
    ]
    assert found(*loop, code=3, RestartCount=1, **_policy("on-failure", 1))[1] == (
        "Restarted once by policy on-failure:1, which has given up."
    )
    # It has tries left, so something else ended it.
    assert "given up" not in str(found(*loop, code=3, RestartCount=1, **_policy("on-failure", 2)))


def test_one_that_never_ran():
    document = {"Id": "a" * 64, "State": {"Status": "created"}}
    evidence = diagnosis.Evidence(document, model.summary(document), [], [], 0)
    assert diagnosis.findings(evidence) == ["Never started."]
    failed = replace(evidence, shown=evidence.shown | {"error": "no such file"})
    assert diagnosis.findings(failed) == ['Docker could not start it: "no such file".']
    long = replace(evidence, shown=evidence.shown | {"error": "x" * 501})
    assert diagnosis.findings(long) == [f'Docker could not start it: "{"x" * 500}...".']


HEALTHY = {"Health": {"Status": "healthy"}}


def test_one_that_is_up_with_nothing_wrong():
    passes = ["Health check passes.", "Nothing like an error logged."]
    assert found(state="running", State=HEALTHY)[1:] == passes
    assert found(state="running")[1:] == ["Nothing like an error logged.", "No health check."]
    # What an earlier run wrote is not about this one.
    assert found(state="running", State=HEALTHY, errors=[(moment("1970-01-01T00:00:00Z"), "Error: old")])[1:] == passes
    assert found(state="running", log_lines=None)[1:] == ["Its log could not be read.", "No health check."]


def test_runs_that_meet_within_a_second_are_told_apart():
    def said(at):
        state = {"StartedAt": "1970-01-01T00:00:01.5Z"}
        return found(state="running", errors=[(moment(at), "Error: x")], State=state)[1]

    assert said("1970-01-01T00:00:01.6Z") == 'Last line logged like an error: "Error: x".'
    assert said("1970-01-01T00:00:01.4Z") == "Nothing like an error logged."


def test_one_that_is_up_with_something_wrong():
    def first(*events, **given):
        return found(*events, **given)[1]

    paused = [Done("a", "pause", 5, 5)]
    assert found(event(5, "pause"), state="paused", done=paused)[0] == f"Paused{US}."
    assert found(state="paused")[0] == "Paused."
    policy = _policy("always")
    assert first(died(2, 3), event(3, "start"), state="running", RestartCount=1, **policy) == (
        "Restarted once by its restart policy, last after exit code 3."
    )
    assert first(None, state="running", RestartCount=2, **policy) == "Restarted 2 times by its restart policy."
    assert first(state="running", State={"OOMKilled": True}) == "A process in it ran out of memory."
    assert first(state="running", usage={"memory_percent": 90.0}) == "Using 90.0% of its memory."
    assert "memory" not in str(found(state="running", usage={"memory_percent": 89.9}))


def test_only_the_last_thing_of_its_kind_is_told_of():
    # Paused by this server, and then by somebody else after being let go on.
    events = (event(5, "pause"), event(6, "unpause"), event(50, "pause"))
    assert found(*events, state="paused", done=[Done("a", "pause", 5, 5)])[0] == "Paused."
    # Whatever came after it is not a pause.
    ours = [Done("a", "pause", 50, 50)]
    assert found(*events, event(51, "rename"), state="paused", done=ours)[0] == f"Paused{US}."
    # Somebody stopped it after its policy had restarted it, so the code before that is the policy's.
    policy = (died(2, 3), event(3, "start"), died(4, 5), event(20, "start"))
    [_, restarted, *_] = found(*policy, event(21, "rename"), state="running", RestartCount=1, **_policy("always"))
    assert restarted.startswith("Restarted once by its restart policy, last after exit code 5")


def test_its_health():
    def health(status, streak=0, output=""):
        return {"Health": {"Status": status, "FailingStreak": streak, "Log": [{"Output": "old"}, {"Output": output}]}}

    def said(**given):
        return found(state="running", State=health(**given))[1]

    assert said(status="unhealthy", streak=6, output=" refused\n") == 'Health check failed 6 times running: "refused".'
    assert said(status="unhealthy", streak=1) == "Health check failed once running."
    assert said(status="starting") == "Health check has not passed yet."
    # Docker leaves it at what it was when the container went down.
    assert "ealth" not in str(found(*STOPPED, State=health("unhealthy", 6)))


# --- what puts something on the record --------------------------------------------------------------------

_ASKED = {
    "container_create": ("alpine:3",),
    "container_rename": ("web", "api"),
    "container_update": ("web", {"mem_limit": "1g"}),
}
# A container removed is not there to diagnose, and Docker's events for an exec are not read.
_UNRECORDED = {"container_remove", "container_prune", "container_exec", "container_archive_put"}
# Made of others here, or writing on the server's side.
_NOT_ONE_CHANGE = {"container_run", "container_export", "container_archive_get_to_file"}


@pytest.mark.parametrize(
    "operation",
    sorted(
        name
        for name, effect in OPERATIONS.items()
        if name.startswith("container_") and effect is not Effect.READ_ONLY
        if name not in _UNRECORDED | _NOT_ONE_CHANGE
    ),
)
def test_every_change_to_a_container_is_recorded(operation):
    """So that one added later is not taken by a diagnosis for somebody else's."""
    container = MagicMock(id="a" * 64, attrs={"Id": "a" * 64, "Name": "/web"})
    client = MagicMock()
    client.containers.get.return_value = client.containers.create.return_value = container
    container.commit.return_value.attrs = {}
    with (
        patch("docker_mcp.backend.containers._get_client", return_value=client),
        patch("docker_mcp.backend.containers.guard_not_self"),
    ):
        getattr(containers, operation)(*_ASKED.get(operation, ("web",)))
    word = operation.removeprefix("container_")
    assert [done.action for done in _record.done_to("a" * 64, 0)] == [word]
    assert word in diagnosis.TELLING_EVENTS


# --- the status --------------------------------------------------------------------------------------------


def status(*events, state="exited", code=0, just="", **document: Any):
    """What is found where the log was not looked at, as a line."""
    given = {"Status": state, "ExitCode": code, "StartedAt": "1970-01-01T00:00:01Z", **document.pop("State", {})}
    document = {"Id": "a" * 64, "State": given, **document}
    shown = model.summary(document)
    shown["state_age"] = "About a minute"
    evidence = diagnosis.Evidence(document, shown, diagnosis.history(document, [*MADE, *events], []))
    return "  ".join(diagnosis.findings(evidence, just))


def test_a_status_is_how_it_is_and_why_in_a_line():
    assert status(state="running") == "Running for about a minute."
    assert status(state="running", State=HEALTHY) == "Running for about a minute.  Health check passes."
    assert status(state="running", just="Started.") == "Started."
    assert status(event(5, "pause"), state="paused") == "Paused."
    assert status(*STOPPED, just="Started.") == "Started.  Stopped on request: exited by itself after SIGTERM."
    # That the log was not looked at is no reason to say that nothing was found in it.
    assert status(died(20, 3), code=3) == "Failed with exit code 3."


def _restarted(*events):
    return diagnosis.history({}, [*MADE, killed(20, 15), *events, event(31, "start"), event(31, "restart")], [])


def test_it_is_the_last_restart_that_is_told_of_and_nothing_since():
    first = [killed(20, 15), event(21, "stop"), died(21, 1), event(22, "start"), event(22, "restart")]
    last = [killed(40, 15), event(41, "stop"), died(41, 2), event(42, "start"), event(42, "restart")]
    happened = diagnosis.history({}, [*MADE, *first, *last, event(43, "rename")], [])
    assert diagnosis.before_it_started_again(happened) == "Stopped with exit code 2."


@pytest.mark.parametrize(
    ("happened", "expected"),
    [
        (None, ""),
        ([], ""),
        (diagnosis.history({}, [*MADE, *STOPPED], []), ""),
        (_restarted(event(30, "stop"), died(30, 0)), ""),
        (_restarted(event(30, "stop"), died(30, 143)), ""),
        (_restarted(event(30, "stop"), died(30, 1)), "Stopped with exit code 1."),
        (_restarted(killed(30, 9), event(30, "stop"), died(30, 137)), "Ignored SIGTERM, so killed after 10 s."),
    ],
)
def test_how_the_run_a_restart_ended_did_so(happened, expected):
    assert diagnosis.before_it_started_again(happened) == expected


@pytest.mark.parametrize(
    ("document", "needed"),
    [
        ({"State": {"Status": "running"}}, False),
        ({"State": {"Status": "running"}, "RestartCount": 1}, True),
        ({"State": {"Status": "created"}}, False),
        ({"State": {"Status": "paused"}}, True),
        ({"State": {"Status": "exited"}}, True),
    ],
)
def test_the_events_are_read_only_where_they_would_say_more(document, needed):
    assert diagnosis.needs_past(document) is needed


def test_a_failure_with_no_error_logged_gives_its_last_line():
    state = {"StartedAt": "1970-01-01T00:00:10Z"}

    def last(at, text):
        return found(died(20, 3), code=3, last_line=(datetime.fromtimestamp(at, UTC), text), State=state)[1]

    assert last(15, "loading rules") == 'Last line logged: "loading rules".'
    # What an earlier run wrote says nothing about this one.
    assert last(5, "loading rules") == "Cause not found: that run logged nothing."


def test_one_killed_by_no_request_is_not_left_without_a_cause():
    [why, _] = found(died(20, 137), code=137)
    assert why.startswith("Failed with exit code 137 (usually SIGKILL).  Nobody asked Docker to stop it;")
    # Somebody did ask, or Docker noted the reason.
    assert "Nobody" not in found(killed(19.5, 9), died(20, 137), code=137)[0]
    assert "Nobody" not in found(event(19.5, "oom"), died(20, 137), code=137)[0]


def test_when_a_container_was_last_signalled():
    assert diagnosis.last_signalled([killed(5, 1), killed(20.25, 1)]) == datetime.fromtimestamp(20.25, UTC)
    assert diagnosis.last_signalled([]) is None


def test_an_end_docker_is_about_to_tell_of_is_known_to_be_missing():
    state = {"Status": "exited", "StartedAt": "1970-01-01T00:00:10Z", "FinishedAt": "1970-01-01T00:00:20Z"}
    now = datetime.fromtimestamp(20.1, UTC)

    def lacks(*events, at: datetime | None = now, **more):
        return diagnosis.lacks_its_end({"State": state | more}, list(events), at)

    assert lacks()
    assert lacks(*MADE)
    # The end of the run before is not this one's.
    assert lacks(*MADE, died(9, 1), event(10, "start"))
    assert not lacks(*MADE, died(20, 1))
    # Long over, not over, or not known.
    assert not lacks(at=datetime.fromtimestamp(60, UTC))
    assert not lacks(Status="running")
    assert not lacks(FinishedAt="0001-01-01T00:00:00Z")
    assert not lacks(at=None)
