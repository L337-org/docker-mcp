"""Unit tests for scripts/measure-definitions.py: how the model is asked, and what the report makes of the answers.

The script has `tdqs` in an environment of its own, so `_Method` stands in for it here.  The real one, and the
model, are checked by running the script.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "measure-definitions.py"
_spec = importlib.util.spec_from_file_location("measure_definitions", _PATH)
assert _spec and _spec.loader
script = importlib.util.module_from_spec(_spec)
sys.modules["measure_definitions"] = script
_spec.loader.exec_module(script)


class _Answer(BaseModel):
    mark: int


def _claude():
    return script.Claude("a-model", 0.05, "/tmp")  # noqa: S108 - never written to


def _says(monkeypatch, *results, returncode=0, stderr=b"", **more):
    """Have `claude` give these answers in turn, and keep what it was started with."""
    asked = []

    def run(argv, timeout, **kwargs):
        asked.append((argv, kwargs))
        answer = {"subtype": "success", "result": results[len(asked) - 1], "total_cost_usd": 0.001} | more
        return subprocess.CompletedProcess(argv, returncode, json.dumps(answer).encode(), stderr)

    monkeypatch.setattr(script, "_run", run)
    return asked


def _ask(claude):
    return claude.complete_json(system="the method", user="the tool", response_type=_Answer)


def test_an_answer_may_be_fenced_and_have_words_round_it(monkeypatch) -> None:
    asked = _says(monkeypatch, 'Here it is:\n```json\n{"mark": 4}\n```\n')
    claude = _claude()
    assert _ask(claude) == _Answer(mark=4)
    assert claude.costs == [0.001]
    [(argv, kwargs)] = asked
    assert argv[argv.index("--system-prompt") + 1] == "the method"
    assert kwargs["input"] == b"the tool"


def test_the_model_has_no_tools_and_reads_no_settings_or_project(monkeypatch) -> None:
    asked = _says(monkeypatch, '{"mark": 4}')
    _ask(_claude())
    [(argv, kwargs)] = asked
    assert argv[argv.index("--tools") + 1] == argv[argv.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert kwargs["cwd"] == "/tmp"  # noqa: S108 - never written to


def test_a_key_that_would_be_charged_is_not_passed_on(monkeypatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DOCKER_MCP_SERVER_READONLY", "DOCKER_HOST"):
        monkeypatch.setenv(name, "set")
    asked = _says(monkeypatch, '{"mark": 4}')
    _ask(_claude())
    assert "set" not in asked[0][1]["env"].values()


def test_an_answer_of_the_wrong_shape_is_asked_for_once_more(monkeypatch) -> None:
    asked = _says(monkeypatch, "I would give it 4", '{"mark": 3}')
    assert _ask(_claude()) == _Answer(mark=3)
    assert len(asked) == 2


def test_two_answers_of_the_wrong_shape_are_an_error_that_shows_the_last(monkeypatch) -> None:
    _says(monkeypatch, "I would give it 4", '{"mark": "high"}')
    with pytest.raises(ValueError, match=r"two answers had the wrong shape.*high"):
        _ask(_claude())


def test_a_call_that_claude_stopped_is_an_error_and_still_costs(monkeypatch) -> None:
    _says(monkeypatch, "", subtype="error_max_budget_usd")
    claude = _claude()
    with pytest.raises(ValueError, match="error_max_budget_usd"):
        _ask(claude)
    assert claude.costs == [0.001]


def test_claude_giving_no_result_shows_what_it_said(monkeypatch) -> None:
    failed = subprocess.CompletedProcess([], 1, b"", b"Please run /login")
    monkeypatch.setattr(script, "_run", lambda *_, **__: failed)
    with pytest.raises(ValueError, match="exited 1 with no result: Please run /login"):
        _ask(_claude())


def test_a_ref_git_does_not_know_is_named() -> None:
    with pytest.raises(SystemExit, match="git could not read 'no-such-ref'"):
        script._definitions_at("no-such-ref")


# --- the runs ---------------------------------------------------------------------------------------


def _reason(why="because"):
    return SimpleNamespace(justification=why)


class _Method:
    """`tdqs`, marking a tool by the number its description ends with."""

    compute_input_hash = staticmethod(lambda tool: tool.description)
    compute_context_signals = staticmethod(lambda _tool: "signals")
    CoherencePromptTool = SimpleNamespace

    def __init__(self) -> None:
        self.asked: list[tuple[str, list[str]]] = []
        self.CoherencePromptTool = lambda signals, description, name: name

    def score_tool_definition(self, *, llm, sibling_tool_names, tool):
        self.asked.append((tool.description, sibling_tool_names))
        if tool.description == "fails":
            raise ValueError("no answer")
        mark = int(tool.description[-1])
        return SimpleNamespace(
            name=tool.name, tdqs=float(mark), scores={"purpose": mark}, justifications={"purpose": _reason()}, flags=[]
        )

    def score_server_coherence(self, *, llm, server_name, tools):
        self.asked.append(("the set", tools))
        return SimpleNamespace(scores={"count": 2}, justifications={"count": _reason()}, shadowing_risks=())

    def rollup_server_score(self, *, coherence, tool_count, tool_scores):
        return SimpleNamespace(overall_score=sum(score.tdqs for score in tool_scores) / tool_count)


@pytest.fixture
def method(monkeypatch):
    stand_in = _Method()
    monkeypatch.setitem(sys.modules, "tdqs", stand_in)
    return stand_in


def _tools(**described):
    return [SimpleNamespace(name=name, description=text) for name, text in described.items()]


def _measured(versions, *wanted, runs=1):
    return script._measure(versions, list(wanted), runs, 2, _claude())


def test_a_definition_that_did_not_change_is_scored_once_for_both(method) -> None:
    versions = {"old": _tools(a="same 4", b="old 3"), "checkout": _tools(a="same 4", b="new 5")}
    scores, sets, failures = _measured(versions, runs=2)
    asked = [description for description, _ in method.asked]
    assert sorted(asked) == ["new 5"] * 2 + ["old 3"] * 2 + ["same 4"] * 2 + ["the set"] * 4
    assert {(s.tool, s.version, s.total) for s in scores} == {
        ("a", "old", 4),
        ("a", "checkout", 4),
        ("b", "old", 3),
        ("b", "checkout", 5),
    }
    assert [s.total for s in sets] == [3.5, 3.5, 4.5, 4.5]
    assert not failures


def test_a_tool_asked_for_alone_is_scored_among_the_others_and_not_as_a_set(method) -> None:
    scores, sets, _ = _measured({"checkout": _tools(a="4", b="5")}, "b")
    assert method.asked == [("5", ["a"])]
    assert [score.tool for score in scores] == ["b"]
    assert not sets


def test_a_call_that_fails_is_reported_and_loses_only_its_own_run(method) -> None:
    scores, sets, failures = _measured({"checkout": _tools(a="4", b="fails")})
    assert [score.tool for score in scores] == ["a"]
    assert not sets  # the server's score needs every tool's
    assert failures == ["- b (checkout): no answer"]


# --- the report -------------------------------------------------------------------------------------


def _parsed(tools):
    return SimpleNamespace(tools=tools)


def _linted(monkeypatch, *findings, described=90, parameters=10):
    signals = SimpleNamespace(param_count=parameters, schema_description_coverage=described)
    report = SimpleNamespace(
        findings=[SimpleNamespace(rule=rule, tool="a", message=f"a: {rule}") for rule in findings],
        tools=[SimpleNamespace(name="a", context_signals=signals)],
    )
    monkeypatch.setitem(sys.modules, "tdqs", SimpleNamespace(lint_server=lambda **_: report))


def test_a_note_that_costs_no_marks_is_kept_apart(monkeypatch) -> None:
    _linted(monkeypatch, "shadow-candidate", "no-output-schema")
    assert script._notes([], []) == (["- a: no-output-schema"], ["- a: shadow-candidate"])
    assert script._notes([], ["b"]) == ([], [])


@pytest.mark.parametrize(("described", "parameters", "costs"), [(80, 10, True), (81, 11, False), (80, 0, False)])
def test_it_takes_more_than_80_per_cent_of_the_parameters_described(monkeypatch, described, parameters, costs) -> None:
    _linted(monkeypatch, described=described, parameters=parameters)
    costly, _ = script._notes([], [])
    assert bool(costly) is costs


@pytest.mark.parametrize(("rule", "fails"), [("no-description", True), ("shadow-candidate", False)])
def test_only_a_note_that_costs_marks_fails_the_lint_and_no_model_is_asked(monkeypatch, capsys, rule, fails) -> None:
    _linted(monkeypatch, rule)
    monkeypatch.setattr(sys.modules["tdqs"], "parse_tool_definitions", _parsed, raising=False)
    monkeypatch.setattr(sys.modules["tdqs"], "SPEC_VERSION", "6.5-fake", raising=False)
    monkeypatch.setattr(script.metadata, "version", {"tdqs": "9.8.7-fake"}.__getitem__)
    monkeypatch.setattr(script, "_definitions", lambda *_: [SimpleNamespace(name="a")])
    monkeypatch.setattr(script, "_measure", lambda *_: pytest.fail("a model was asked"))
    monkeypatch.setattr(sys, "argv", ["measure-definitions.py", "--lint"])
    if fails:
        with pytest.raises(SystemExit, match="1 of these would lose marks"):
            script.main()
    else:
        script.main()
    said = capsys.readouterr().out
    assert said == f"tdqs 9.8.7-fake, version 6.5-fake of the method\n1 tools, 1 notes\n- a: {rule}\n"


def _score(tool, version, total, mark=5, why="fine", flags=()):
    return script.Score(version, tool, total, {"usage_guidelines": mark}, {"usage_guidelines": why}, list(flags))


def test_the_report_gives_averages_and_the_checkouts_reasons_for_marks_below_the_top() -> None:
    scores = [
        _score("a", "main", 3.0, 3, "was vague"),
        _score("a", "checkout", 4.0, 4, "names no\n alternative"),
        _score("a", "checkout", 4.5),
    ]
    report = script._report([], scores, [], [], "main")
    assert "| a | main | 3.00 | 3.0 |" in report
    assert "| a | checkout | 4.25 (4.0-4.5) | 4.5 |" in report
    assert "- a, usage guidelines, 4: names no alternative" in report
    assert "was vague" not in report
    assert "Lower than before: none" in report


def test_a_fall_says_whether_it_may_be_chance() -> None:
    clear = [_score("a", "main", 4.5), _score("a", "checkout", 4.0)]
    chance = [_score("b", "main", 4.5), _score("b", "main", 4.0), _score("b", "checkout", 4.1)]
    found = script._falls([*clear, *chance], "main")
    assert found[0] == "- a: from 4.50 to 4.00; every run was lower"
    assert "from 4.25 (4.0-4.5) to 4.10; the runs overlap" in found[1]


def test_a_new_tool_has_not_fallen_and_a_defect_is_listed_once() -> None:
    scores = [_score("a", "checkout", 4.0, flags=["Annotation Contradiction"])] * 2
    report = script._report(["- a note"], scores, [], ["- a (checkout): no answer"], "main")
    assert "Lower than before: none" in report
    assert report.count("Annotation Contradiction") == 1
    assert "Notes, with no model: 1\n- a note" in report
    assert "Calls that failed: 1\n- a (checkout): no answer" in report
