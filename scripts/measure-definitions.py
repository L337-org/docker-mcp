#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = ["tdqs"]
# [tool.uv]
# upgrade = true
# ///
"""Score the tools' definitions as Glama does for the rating this project shows, on your own Claude login.

    uv run scripts/measure-definitions.py                            # every tool in the checkout
    uv run scripts/measure-definitions.py --tool container           # one tool
    uv run scripts/measure-definitions.py --against release/3.0.0    # also as they are on a branch, tag or commit
    uv run scripts/measure-definitions.py --lint                     # only what needs no model, as CI does

A definition is what a client is sent: the name, title, description, schemas and annotations.  The method,
https://tdqs.dev/spec, is Glama's, and so are the prompts, the arithmetic and the notes that need no model:
all come from its `tdqs` package.  Only the model is another, a headless Claude Code.

IT USES MODEL TIME.  Claude Code runs on whatever `claude` is signed in to; ANTHROPIC_API_KEY and
ANTHROPIC_AUTH_TOKEN are not passed on, so a key in the shell is never charged by accident.
`--budget` caps each call, at list price.  The scores are a report, not a CI gate.  `--lint` calls no model, and
fails if a definition would lose marks whatever a model made of it.

`tdqs` is in this script's own environment and not among the project's development dependencies, since it would
hold the `mcp` the server is built and tested with to the versions it works with itself.  It is the newest there
is at each run, and not pinned, so that this marks as Glama does now.

What is reported:

- notes:   what `tdqs lint` finds, with no model
- scores:  for each tool, out of 5, the average of the runs with the lowest and highest; A is 3.5 or more
- server:  with every tool scored, all of them together, and how well they work as a set
- reasons: why each mark of the checkout's was below 5
- falls:   with `--against`, each tool whose average is lower than it was

Marks for one wording vary from run to run.  So compare averages, from one model, and do not read a
difference inside the spread of the runs as a change.  Glama may use another model, so its figure
will not be the same.

With `--against`, a tool whose definition is the same on both sides is scored once.  Score both sides in one
run, as the method may have changed since an earlier one: the first line says which it was.
"""

import argparse
import io
import json
import os
import shutil
import statistics
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parent.parent
_CHECKOUT = "checkout"
_TOP = 5
_DESCRIBED = 80  # the percentage of its parameters a tool must have more than described
_NOT_PASSED_ON = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# What a client is sent for `tools/list`.
_LIST = """
import asyncio, json
import docker_mcp
listed = asyncio.run(docker_mcp.server.mcp.list_tools())
tools = getattr(listed, "tools", listed)
print(json.dumps([tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]))
"""


# --- the definitions -------------------------------------------------------------------------------


def _run(argv: list[str], timeout: float, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    program = shutil.which(argv[0])
    if program is None:
        raise SystemExit(f"{argv[0]} is not on PATH, and this script needs it")
    return subprocess.run(  # noqa: S603  (resolved program, argv list, no shell)
        [program, *argv[1:]], capture_output=True, timeout=timeout, **kwargs
    )


def _environment(**extra: str) -> dict[str, str]:
    """This process's environment without this server's settings, or a key that would be charged."""
    kept = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("DOCKER_MCP_", "DOCKER_HOST", "DOCKER_CONTEXT")) and name not in _NOT_PASSED_ON
    }
    return kept | extra


def _definitions(project: Path, called: str) -> list[dict[str, Any]]:
    """Every tool the server in this directory offers, as a client is sent it."""
    # `-P` keeps the current directory off the import path, so that only the project's own code is imported.
    argv = ["uv", "run", "--quiet", "--frozen", "--no-dev", "--directory", str(project), "python", "-P", "-c", _LIST]
    if project == _REPO:
        argv.remove("--no-dev")  # which would take the development tools out of the checkout's own environment
    environment = _environment(DOCKER_MCP_SERVER_HOSTS="local")
    environment.pop("VIRTUAL_ENV", None)  # this script's own
    result = _run(argv, timeout=300, env=environment)
    if result.returncode != 0:
        raise SystemExit(f"could not list the tools of {called!r}: {result.stderr.decode(errors='replace')[-2000:]}")
    return json.loads(result.stdout)


def _definitions_at(ref: str) -> list[dict[str, Any]]:
    """Every tool offered by the server as it is at a branch, tag or commit, without touching the checkout."""
    archive = _run(["git", "-C", str(_REPO), "archive", "--format=tar", "--end-of-options", ref], timeout=60)
    if archive.returncode != 0:
        raise SystemExit(f"git could not read {ref!r}: {archive.stderr.decode(errors='replace').strip()}")
    with tempfile.TemporaryDirectory(prefix="measure-definitions-") as directory:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
            files.extractall(directory, filter="data")
        return _definitions(Path(directory).resolve(), ref)


# --- the model -------------------------------------------------------------------------------------


@dataclass
class Claude:
    """A headless Claude Code with no tools, settings or project, as the model `tdqs` asks.

    Attributes:
        model: its name.
        budget: the most one call may cost, in dollars at list price.
        directory: an empty directory to run in, so that no project's instructions are read.
        costs: what each call made so far cost.
    """

    model: str
    budget: float
    directory: str
    costs: list[float] = field(default_factory=list)

    def complete_json(self, *, system: str, user: str, response_type: Any) -> Any:
        """The answer to one prompt, asked for again once if it does not have the shape wanted.

        Args:
            system: the system prompt
            user: the message
            response_type: the pydantic model the answer must fit

        Returns:
            Any: the answer, as that model

        Raises:
            ValueError: neither answer fitted
        """
        for last in (False, True):
            answer = self._ask(system, user)
            try:
                # Between the first and last brace: it may be fenced as code, or have a word before it.
                return response_type.model_validate_json(answer[answer.index("{") : answer.rindex("}") + 1])
            except ValueError as error:
                if last:
                    raise ValueError(f"two answers had the wrong shape; the last: {answer[:300]!r}: {error}") from error
        raise AssertionError("not reached")

    def _ask(self, system: str, user: str) -> str:
        argv = ["claude", "-p", "--model", self.model, "--system-prompt", system, "--tools", ""]
        argv += ["--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]
        argv += ["--output-format", "json", "--max-budget-usd", str(self.budget)]
        # The method's own examples were marked with thinking off.
        environment = _environment(MAX_THINKING_TOKENS="0")
        result = _run(argv, timeout=180, input=user.encode(), cwd=self.directory, env=environment)
        said = result.stdout.decode(errors="replace")
        try:
            answer = json.loads(said)
        except ValueError:
            errors = result.stderr.decode(errors="replace").strip()
            raise ValueError(
                f"claude exited {result.returncode} with no result: {errors[-400:] or said[-400:]}"
            ) from None
        self.costs.append(answer.get("total_cost_usd") or 0)
        if answer.get("is_error") or answer.get("subtype") != "success":
            raise ValueError(f"claude stopped with {answer.get('subtype')!r}: {str(answer.get('result'))[:400]}")
        return answer["result"]


# --- what needs no model ---------------------------------------------------------------------------


def _notes(tools: Sequence[Any], wanted: Sequence[str]) -> tuple[list[str], list[str]]:
    """What `tdqs lint` finds: what loses marks, and what only a model could tell.

    Args:
        tools: the tools, as `tdqs` reads them
        wanted: the tools to look at, or none for all

    Returns:
        tuple: a line for each, of the two kinds
    """
    import tdqs  # noqa: PLC0415  (only this script's own environment has it, and the unit tests have not)

    report = tdqs.lint_server(server_name="docker-mcp-server", tools=tools)
    costly, unsure = [], []
    for note in report.findings:
        if not wanted or note.tool in wanted:
            # That a cheaper tool may be chosen instead is reported beside the score, and is not part of it.
            (unsure if note.rule == "shadow-candidate" else costly).append(f"- {note.message}")
    # The lint is content with exactly this many, and the marks are not.
    costly += [
        f"- {tool.name}: {_DESCRIBED}% of its parameters have a schema description, and it takes more than that."
        for tool in report.tools
        if (not wanted or tool.name in wanted)
        and tool.context_signals.param_count
        and tool.context_signals.schema_description_coverage == _DESCRIBED
    ]
    return costly, unsure


# --- the scores ------------------------------------------------------------------------------------


@dataclass
class Score:
    """What one run made of one tool, or of all of them as a set.

    Attributes:
        version: the checkout, or the ref compared with.
        tool: its name.
        total: out of 5.
        marks: each dimension's, out of 5.
        reasons: why, for each dimension.
        flags: what the method calls defects, whatever the score.
    """

    version: str
    tool: str
    total: float
    marks: dict[str, int]
    reasons: dict[str, str]
    flags: list[str]


def _scored(version: str, given: Any) -> Score:
    """A tool's score from `tdqs`, in the shape the report uses."""
    reasons = {name: reason.justification for name, reason in given.justifications.items()}
    return Score(version, given.name, given.tdqs, dict(given.scores), reasons, list(given.flags))


def _attempt(job: Callable[[], Any]) -> Any:
    """What a call to the model gave, or the error, so that one failure does not lose the other runs."""
    try:
        return job()
    except (ValueError, subprocess.TimeoutExpired) as error:
        return error


# --- the report ------------------------------------------------------------------------------------


def _average(values: Iterable[float]) -> str:
    values = list(values)
    middle, low, high = statistics.fmean(values), min(values), max(values)
    return f"{middle:.2f}" if low == high else f"{middle:.2f} ({low:.1f}-{high:.1f})"


def _table(scores: Sequence[Score]) -> list[str]:
    """One row for each tool and version, with the average of each dimension's marks."""
    if not scores:
        return ["None"]
    dimensions = list(scores[0].marks)
    lines = [
        "| Tool | Version | Score | " + " | ".join(name.replace("_", " ").capitalize() for name in dimensions) + " |",
        "|" + "---|" * (3 + len(dimensions)),
    ]
    for tool, version in dict.fromkeys((score.tool, score.version) for score in scores):
        group = [score for score in scores if (score.tool, score.version) == (tool, version)]
        marks = [f"{statistics.fmean(score.marks[name] for score in group):.1f}" for name in dimensions]
        lines.append(f"| {tool} | {version} | {_average(s.total for s in group)} | " + " | ".join(marks) + " |")
    return lines


def _falls(scores: Sequence[Score], against: str) -> list[str]:
    """Each tool whose average is lower in the checkout than it was, and whether that is more than chance."""
    found = []
    for tool in dict.fromkeys(score.tool for score in scores):
        now, before = (
            [score.total for score in scores if (score.tool, score.version) == (tool, version)]
            for version in (_CHECKOUT, against)
        )
        if now and before and statistics.fmean(now) < statistics.fmean(before):
            apart = max(now) < min(before)
            why = "every run was lower" if apart else "the runs overlap, so it may be chance: use more --runs"
            found.append(f"- {tool}: from {_average(before)} to {_average(now)}; {why}")
    return found


def _reasons(scores: Sequence[Score]) -> list[str]:
    return [
        f"- {score.tool}, {name.replace('_', ' ')}, {score.marks[name]}: {' '.join(why.split())}"
        for score in scores
        if score.version == _CHECKOUT
        for name, why in score.reasons.items()
        if score.marks[name] < _TOP
    ]


def _report(notes: list[str], scores: list[Score], sets: list[Score], failures: list[str], against: str | None) -> str:
    """The notes and tables, then every reason, flag, fall and call that failed."""
    lines = ["Notes, with no model: " + (str(len(notes)) if notes else "none"), *notes, "", *_table(scores)]
    if sets:
        lines += [
            "",
            "All of them together; the score is the server's, and the marks are for the set:",
            "",
            *_table(sets),
        ]
    sections = [
        ("Reasons for marks below 5", _reasons([*scores, *sets])),
        ("Defects", sorted({f"- {s.tool} ({s.version}): {flag}" for s in [*scores, *sets] for flag in s.flags})),
    ]
    if against:
        sections.append(("Lower than before", _falls([*scores, *sets], against)))
    for title, found in [*sections, ("Calls that failed", failures)]:
        lines += ["", f"{title}: {len(found) or 'none'}", *found]
    return "\n".join(lines)


# --- the runs --------------------------------------------------------------------------------------


def _measure(
    versions: Mapping[str, Sequence[Any]], wanted: list[str], runs: int, jobs: int, claude: Claude
) -> tuple[list[Score], list[Score], list[str]]:
    """Score the tools wanted, and with none named, each version's as a set.

    Args:
        versions: each version's tools, as `tdqs` reads them
        wanted: the tools to score, or none for all
        runs: how many times to score each
        jobs: how many calls to make at once
        claude: the model

    Returns:
        tuple: the tools' scores, the sets' scores, and the calls that failed
    """
    import tdqs  # noqa: PLC0415  (only this script's own environment has it, and the unit tests have not)

    made: dict[tuple[str, int], str] = {}  # which version a definition was first seen in, and scored for
    planned: list[tuple[str, str, int, Callable[[], Any]]] = []
    hashes = {
        (version, tool.name): tdqs.compute_input_hash(tool) for version, tools in versions.items() for tool in tools
    }
    for run in range(runs):
        for version, tools in versions.items():
            for tool in tools:
                key = (f"{tool.name} {hashes[version, tool.name]}", run)
                if (wanted and tool.name not in wanted) or made.setdefault(key, version) != version:
                    continue
                others = [other.name for other in tools if other.name != tool.name]
                planned.append(
                    (
                        version,
                        tool.name,
                        run,
                        lambda tool=tool, others=others: tdqs.score_tool_definition(
                            llm=claude, sibling_tool_names=others, tool=tool
                        ),
                    )
                )
            if not wanted:
                told = [
                    tdqs.CoherencePromptTool(tdqs.compute_context_signals(tool), tool.description, tool.name)
                    for tool in tools
                ]
                planned.append(
                    (
                        version,
                        "",
                        run,
                        lambda told=told: tdqs.score_server_coherence(
                            llm=claude, server_name="docker-mcp-server", tools=told
                        ),
                    )
                )
    print(
        f"{len(planned)} calls to {claude.model}, and one more for each answer of the wrong shape; "
        f"each at most ${claude.budget:.2f} at list price",
        flush=True,
    )
    with ThreadPoolExecutor(jobs) as pool:
        started = [pool.submit(_attempt, job) for *_, job in planned]
        try:
            answers = [answer.result() for answer in started]
        except BaseException:
            pool.shutdown(cancel_futures=True)  # so that calls not yet made use no model time
            raise
    given = {(version, name, run): answer for (version, name, run, _), answer in zip(planned, answers, strict=True)}
    failures = [
        f"- {name or 'the set'} ({version}): {answer}"
        for (version, name, _), answer in given.items()
        if isinstance(answer, Exception)
    ]
    scores, sets = [], []
    for version, tools in versions.items():
        for run in range(runs):
            found = [
                given.get((made.get((f"{tool.name} {hashes[version, tool.name]}", run), ""), tool.name, run))
                for tool in tools
            ]
            right = [answer for answer in found if answer is not None and not isinstance(answer, Exception)]
            scores += [_scored(version, answer) for answer in right]
            whole = given.get((version, "", run))
            if whole is None or isinstance(whole, Exception) or len(right) < len(tools):
                continue
            total = tdqs.rollup_server_score(coherence=whole, tool_count=len(tools), tool_scores=right)
            reasons = {name: reason.justification for name, reason in whole.justifications.items()}
            shadowed = [f"{risk.tool} may be passed over for {risk.cheaper_sibling}" for risk in whole.shadowing_risks]
            sets.append(Score(version, "the server", total.overall_score, dict(whole.scores), reasons, shadowed))
    scores.sort(key=lambda score: score.tool)
    return scores, sets, failures


def main() -> None:
    """Read the definitions, have them scored, and print the report."""
    import tdqs  # noqa: PLC0415  (only this script's own environment has it, and the unit tests have not)

    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--tool", action="append", help="a tool to score; repeat for more; default: all, and the set")
    parser.add_argument("--against", metavar="REF", help="a branch, tag or commit to score as well")
    parser.add_argument("--lint", action="store_true", help="only what needs no model; fails if marks would be lost")
    parser.add_argument("--runs", type=int, default=3, help="how many times to score each")
    parser.add_argument("--model", default="claude-haiku-5-5")
    parser.add_argument("--budget", type=float, default=0.05, help="most one call may cost, in dollars at list price")
    parser.add_argument("--jobs", type=int, default=6, help="calls at the same time")
    options = parser.parse_args()
    if min(options.runs, options.jobs) < 1:
        parser.error("--runs and --jobs must be at least 1")
    if options.lint and options.against:
        parser.error("--lint looks at the checkout only, so it cannot be used with --against")
    # Said before anything can fail, as a newer one may be why it did.
    method = {"tdqs": metadata.version("tdqs"), "method": tdqs.SPEC_VERSION}
    print(f"tdqs {method['tdqs']}, version {method['method']} of the method", flush=True)
    listed = {_CHECKOUT: _definitions(_REPO, _CHECKOUT)}
    if options.against:
        listed = {options.against: _definitions_at(options.against)} | listed
    versions = {version: tdqs.parse_tool_definitions(tools).tools for version, tools in listed.items()}
    wanted = options.tool or []
    if unknown := set(wanted) - {tool.name for tool in versions[_CHECKOUT]}:
        parser.error(f"the checkout has no tool {', '.join(map(repr, sorted(unknown)))}")
    costly, unsure = _notes(versions[_CHECKOUT], wanted)
    notes = costly + unsure
    if options.lint:
        print("\n".join([f"{len(wanted or versions[_CHECKOUT])} tools, {len(notes)} notes", *notes]), flush=True)
        if costly:
            raise SystemExit(f"{len(costly)} of these would lose marks whatever a model made of the definition")
        return
    out = Path(tempfile.mkdtemp(prefix="measure-definitions-")) / "results.json"
    with tempfile.TemporaryDirectory() as empty:
        claude = Claude(options.model, options.budget, empty)
        scores, sets, failures = _measure(versions, wanted, options.runs, options.jobs, claude)
    results = {"model": options.model, **method, "definitions": listed}
    out.write_text(json.dumps(results | {"scores": [asdict(s) for s in [*scores, *sets]]}, indent=2), encoding="utf-8")
    print(f"\n{_report(notes, scores, sets, failures, options.against)}")
    print(f"\n{len(claude.costs)} calls, ${sum(claude.costs):.3f} at list price.  Every answer: {out}")
    if failures:
        raise SystemExit("Some calls failed, so the figures leave those runs out")


if __name__ == "__main__":
    main()
