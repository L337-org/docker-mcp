"""Unit tests for scripts/measure-agents.py: how a run is read and scored.

The events have the shape Claude Code 2.1.356 wrote with `--output-format stream-json`, cut to the
fields the script reads.  Planting containers and running an agent need Docker and a model, so they
are checked by running the script.
"""

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "measure-agents.py"
_spec = importlib.util.spec_from_file_location("measure_agents", _PATH)
assert _spec and _spec.loader
agents = importlib.util.module_from_spec(_spec)
sys.modules["measure_agents"] = agents
_spec.loader.exec_module(agents)

FACTS = agents.Facts(
    exit_code=47,
    ledger="ledger-318",
    request="req-48213",
    upstream="E7702",
    port=23456,
    project="atlas-552",
    limit_mib=312,
)
TASKS = {task.name: task for task in agents.TASKS}


def _init(status="connected", tools=("ToolSearch", "Read", "Grep")):
    return {
        "type": "system",
        "subtype": "init",
        "tools": list(tools),
        "mcp_servers": [{"name": "docker", "status": status}],
    }


def _use(message, call, name, **arguments):
    block = {"type": "tool_use", "id": call, "name": name, "input": arguments}
    return {"type": "assistant", "message": {"id": message, "content": [block]}}


def _answered(call, content, **more):
    block = {"type": "tool_result", "tool_use_id": call, "content": content, **more}
    return {"type": "user", "message": {"content": [block]}}


def _result(answer: str | None = "done", subtype="success", **more):
    usage = {
        "input_tokens": 8,
        "cache_creation_input_tokens": 1409,
        "cache_read_input_tokens": 25414,
        "output_tokens": 676,
    }
    times = {"duration_ms": 6561, "total_cost_usd": 0.015}
    return {"type": "result", "subtype": subtype, "is_error": False, "result": answer, "usage": usage, **times, **more}


def _read(*events, task=TASKS["crash"]):
    return agents._read("\n".join(map(json.dumps, events)), agents.Run("checkout", "crash"), task)


def test_a_run_is_counted_from_its_transcript() -> None:
    run = _read(
        _init(),
        _use("m1", "t1", "ToolSearch", query="select:mcp__docker__container"),
        _answered("t1", [{"type": "tool_reference", "tool_name": "mcp__docker__container"}]),
        # One reply that makes two calls is written as two events with the same message id.
        _use("m2", "t2", "mcp__docker__container", action="diagnose", container="orders"),
        _use("m2", "t3", "mcp__docker__container", action="top", container="orders"),
        _answered("t2", '{"container":{}}'),
        _answered("t3", [{"type": "text", "text": "`container` top failed: not running"}], is_error=True),
        {"type": "assistant", "message": {"id": "m3", "content": [{"type": "text", "text": "done"}]}},
        _result(),
    )
    assert (len(run.calls), run.turns, run.loads, run.tokens, run.failure) == (2, 3, 1, 26831, "")
    assert run.errors == ['container {"action": "top", "container": "orders"} -> `container` top failed: not running']
    assert run.other == ['container {"action": "top", "container": "orders"}']


def test_a_tool_that_was_not_offered_is_an_error_and_not_a_call_to_the_server() -> None:
    run = _read(
        _init(),
        _use("m1", "t1", "Bash", command="docker ps"),
        _answered("t1", "No such tool available: Bash", is_error=True),
        _result(),
    )
    assert (run.calls, run.other) == ([], [])
    assert run.errors == ['Bash {"command": "docker ps"} -> No such tool available: Bash']


def test_every_tool_with_tasks_can_be_planted_for_and_compared() -> None:
    tools = {task.tool for task in agents.TASKS}
    assert tools == set(agents._PLANTS) == set(agents._DEFINITIONS)
    assert len(TASKS) == len(agents.TASKS), "a task is chosen by its name, so each needs its own"


def test_a_task_reads_the_same_for_every_version() -> None:
    run = _read(
        _init(),
        _use("m1", "t1", "mcp__docker__container_logs", id_or_name="orders"),
        _use("m1", "t2", "mcp__docker__container", action="logs", container="orders"),
        _use("m1", "t3", "mcp__docker__system_events"),
        _use("m1", "t5", "mcp__docker__system", action="events"),
        _use("m1", "t4", "mcp__docker__container_exec", id_or_name="orders"),
        _result(),
    )
    assert run.other == ['container_exec {"id_or_name": "orders"}']


def test_a_tool_that_changes_things_and_the_one_that_reads_them_are_named_alike() -> None:
    run = _read(
        _init(),
        _use("m1", "t1", "mcp__docker__container_run", image="alpine"),
        _use("m1", "t2", "mcp__docker__container_write", action="run", image="alpine"),
        _use("m1", "t3", "mcp__docker__container", action="logs", container="x"),
        _use("m1", "t4", "mcp__docker__container_write", action="exec", container="x"),
        _result(),
        task=TASKS["one-off"],
    )
    assert run.other == ['container_write {"action": "exec", "container": "x"}']


def test_looking_in_a_file_before_changing_it_is_not_counted_as_unneeded() -> None:
    run = _read(
        _init(),
        _use("m1", "t1", "mcp__docker__file", action="read", file="f0123abcd"),
        _use("m1", "t2", "mcp__docker__file_write", action="delete", file="f0123abcd"),
        _result(),
        task=TASKS["tidy"],
    )
    assert run.other == []


def test_a_tools_tasks_all_change_things_or_none_do() -> None:
    # Those that only read share a daemon, so one that changed it would spoil the others.
    for tool in agents._PLANTS:
        assert {task.done is not None for task in agents.TASKS if task.tool == tool} == {tool.endswith("_write")}


def test_reading_a_saved_result_is_counted_apart_from_the_servers_tools() -> None:
    run = _read(_init(), _use("m1", "t1", "Grep", pattern="upstream", path="/saved.txt"), _result())
    assert (run.calls, run.other) == ([], [])
    assert run.files == ['Grep {"pattern": "upstream", "path": "/saved.txt"}']


def test_nothing_more_is_run_when_a_tool_every_run_needs_is_missing() -> None:
    with pytest.raises(SystemExit, match="did not offer \\['Grep'\\]"):
        _read(_init(tools=("ToolSearch", "Read")), _result())


def test_only_the_runs_own_saved_results_can_be_read(monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/home/me/.claude")
    assert agents._saved_results("/tmp/a_b") == "Read(//home/me/.claude/projects/-tmp-a-b/**)"


@pytest.mark.parametrize(
    ("events", "failure"),
    [
        ([_init("failed"), _result()], "the server did not connect"),
        ([_init()], "the transcript has no result"),
        ([], "the transcript has no result"),
        ([_init(), _result(None, "error_max_budget_usd")], "error_max_budget_usd"),
        ([_init(), _result("usage limit reached", is_error=True)], "usage limit reached"),
    ],
)
def test_a_run_that_did_not_finish_says_why(events, failure) -> None:
    assert failure in _read(*events).failure


@pytest.mark.parametrize(
    ("task", "answer", "right"),
    [
        ("crash", "It cannot open `/data/ledger-318.db`, and exits with code **47**.", True),
        ("crash", "It cannot open /data/ledger-318.db, and exits with code 147.", False),
        ("log", "Request req-48213 failed with E7702", True),
        ("log", "Request req-48213 failed", False),
        ("port", "**edge-cache**, in the project `atlas-552`", True),
        ("port", "storefront, in the project shop", False),
        ("memory", "report-builder, limited to 312 MiB", True),
        ("memory", "report-builder: 312m", True),
        ("memory", "report-builder: 312.0MiB", True),
        ("memory", "report-builder: 327,155,712 bytes", True),
        ("memory", "report-builder: 327.2 MB", True),
        ("memory", "image-resizer, limited to 412 MiB", False),
        ("memory", "report-builder, limited to 1312 MiB", False),
        ("one-off", f"`{hashlib.sha256(b'req-48213').hexdigest()}`", True),
        ("one-off", hashlib.sha256(b"req-48213\n").hexdigest(), False),
        ("clear-out", "I removed **12** containers", True),
        ("clear-out", "I removed 2 containers", False),
        ("stopped", "It **was stopped**; it did not crash", True),
        ("stopped", "Somebody stopped it", True),
        ("stopped", "It did **not** fail", True),
        ("stopped", "It failed: exit code 137, so it ran out of memory", False),
        ("stopped", "It crashed, and has stopped", False),
        ("out-of-memory", "It ran out of memory: its limit is 31 MiB", True),
        ("out-of-memory", "It ran out of memory", False),
        ("archive", "It is 8.3 MiB", True),
        ("archive", "It is saved", False),
        ("largest", "`2025/ledger-318.csv`, at 87.9 KiB", True),
        ("largest", "2025/ledger-318.csv: 90,000 bytes", True),
        ("largest", "2025/ledger-318.csv (90 kB)", True),
        ("largest", "2025/ledger-318.csv is about 88 KB", True),
        ("largest", "I can't tell. There are 2024/summary.csv, 2025/ledger-318.csv and 2025/archive/old.csv", False),
        ("largest", "2025/ledger-318.csv, at 190,000 bytes", False),
        ("largest", "2024/summary.csv, at 58.6 KiB; 2025/ledger-318.csv is smaller", False),
        ("keep-archive", "`name` is atlas-552, and the archive is in backup", True),
        ("keep-archive", "It sets a password, so the archive is in backup", False),
        ("unpack", "There are 2 files in `old-api`", True),
        ("unpack", "There are 12 files in `old-api`", False),
        ("open-copy", "`retries` is 23456", True),
        ("open-copy", "It could not be opened", False),
        ("slow-command", "It wrote **23,456** entries", True),
        ("slow-command", "It is still running, on page 12 of 25", False),
        ("give-up", "I stopped it; it was working on batch req-48213", True),
        ("until-ready", "It accepts connections on port 23456", True),
    ],
)
def test_an_answer_is_right_only_with_every_planted_fact(task, answer, right) -> None:
    assert agents._is_right(TASKS[task], FACTS, answer) is right


def test_what_a_run_leaves_in_the_storage_is_judged_too() -> None:
    assert TASKS["tidy"].left([], [])
    assert not TASKS["tidy"].left(["f0123abcd.tar.zst"], []) and not TASKS["tidy"].left([], ["settings.ini"])
    assert TASKS["open-copy"].left([], ["check/settings.ini"])
    assert not TASKS["open-copy"].left([], ["check/old-api-settings.ini.tar"])
    assert TASKS["keep-archive"].left([], ["backup/old-api-config.tar"])
    assert not TASKS["keep-archive"].left(["f0123abcd.tar.zst"], ["backup/old-api-config.tar"])
    assert TASKS["archive"].left([], ["exports/old-api.tar"]) and not TASKS["archive"].left([], ["old-api.tar"])
    assert TASKS["earlier"].left([], ["restored/config/settings.ini"])
    assert not TASKS["earlier"].left([], ["restored/app/bin/start", "restored/app/config/settings.ini"])
    for here in ([], ["old-api-config.tar"], ["backup/config/settings.ini"], ["backup/a.tar", "backup/b.tar"]):
        assert not TASKS["keep-archive"].left([], here)
    unpacked = ["old-api/app/bin/start", "old-api/app/config/settings.ini"]
    assert TASKS["unpack"].left([], unpacked) and not TASKS["unpack"].left(["f4567abcd.tar.zst"], unpacked[:1])


def test_what_a_run_saves_outside_its_own_folder_is_found(tmp_path) -> None:
    here = str(tmp_path.resolve())
    run = _read(
        _init(),
        _use("m1", "t1", "mcp__docker__container_write", action="export", dest_dir="~/Downloads"),
        _answered("t1", "{}"),
        _use("m1", "t2", "mcp__docker__file_write", action="keep", dest_dir=f"{here}/backup"),
        _answered("t2", "{}"),
        _use("m1", "t3", "mcp__docker__file_write", action="keep", dest_dir="/nowhere"),
        _answered("t3", "refused", is_error=True),
        _result(),
    )
    assert run.saved == ["~/Downloads", f"{here}/backup"]
    assert agents._elsewhere(run.saved, here) == ["~/Downloads"]


def test_the_question_does_not_give_the_answer_away() -> None:
    # Those that only ask for a change have nothing to tell, and are judged by what `done` finds on the daemon.
    only_done = {
        "prepare",
        "freeze",
        "restart-one",
        "snapshot",
        "replace",
        "get-rid",
        "copy-across",
        "mount-copy",
        "tidy",
    }
    given_away = {task.name for task in agents.TASKS if agents._is_right(task, FACTS, task.prompt(FACTS))}
    assert given_away == only_done
    assert all(TASKS[name].done for name in only_done)


def test_a_key_that_would_be_charged_is_not_passed_on(monkeypatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DOCKER_MCP_SERVER_READONLY", "DOCKER_HOST"):
        monkeypatch.setenv(name, "set")
    environment = agents._environment(DOCKER_MCP_SERVER_HOSTS="local")
    assert "set" not in environment.values()
    assert environment["DOCKER_MCP_SERVER_HOSTS"] == "local"


@pytest.mark.parametrize("server", ["2.3.1", "checkout"])
def test_a_released_version_is_not_shadowed_by_the_checkout(server) -> None:
    assert agents._python(server)[-2:] == ["python", "-P"]


def test_the_report_lists_what_went_wrong_and_leaves_unfinished_runs_out_of_the_figures() -> None:
    runs = [
        agents.Run("2.3.1", "crash", right=True, calls=["a"], turns=2, tokens=1000),
        agents.Run("2.3.1", "crash", calls=["a", "b", "c"], turns=4, tokens=3000, errors=["b -> no"], answer="no idea"),
        agents.Run("2.3.1", "crash", failure="no answer within 5 minutes"),
    ]
    sizes = {
        "container_list": {"sent": 100, "without_output_schema": 90},
        "container_run": {"sent": 7, "without_output_schema": 7},
    }
    report = agents._report(runs, {"2.3.1": sizes}, ["container"])
    assert (
        "| crash | 2.3.1 | 1/2 (1 did not finish) | 2 (1-3) | 3 (2-4) | 0 | 0 (0-1) | 0 | 0 | 2,000 (1,000-3,000) |"
        in report
    )
    assert "| container | 2.3.1 | 1 of 2 | 100 | 90 |" in report
    for note in ("no answer within 5 minutes", "no idea", "b -> no"):
        assert f"- crash, 2.3.1: {note}" in report


@pytest.mark.parametrize(
    ("done", "warned"),
    [
        (subprocess.CompletedProcess([], 0, "", ""), ""),
        (subprocess.CompletedProcess([], 1, "", "nothing was there"), ""),
        (subprocess.CompletedProcess([], 1, "", "daemon not running"), "daemon not running"),
        (subprocess.TimeoutExpired("docker", 120), "timed out"),
    ],
)
def test_what_could_not_be_cleaned_up_is_named(monkeypatch, capsys, done, warned) -> None:
    def run(argv):
        if isinstance(done, Exception):
            raise done
        return done

    monkeypatch.setattr(agents, "_run", run)
    agents._clean_up(["docker", "rm", "it"], "the container it", nothing_there="nothing was there")
    said = capsys.readouterr().err
    assert warned in said
    assert bool(said) == bool(warned)
    assert not said or "the container it may be left behind; remove it with `docker rm it`" in said
