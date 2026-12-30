"""Consistency checks over the repo's own prose.

Documentation cannot be type-checked, and one list has now been wrong in six places across a single
feature branch: the enumeration of the CLI-backed domains, which predated `stack` in several files and
got corrected only where a reviewer happened to point. The check below is derived from `server.py`'s own
domain tuples rather than a copy of them, so adding a CLI-backed domain fails here until every
enumeration in the docs names it.
"""

import asyncio
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from docker_mcp.server import _CLI_DOMAINS, _REMOTE_EXEC_DOMAINS, ALWAYS_ON_DOMAINS, _tool_registry, mcp
from tests.conftest import repository_files

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ARCHITECTURE_DIR = _REPO_ROOT / "architecture"

# The architecture/ layer is derived rather than listed, so a file added there is covered without
# anyone remembering to update this tuple. The cost of deriving it is that `Path.glob` answers a
# missing directory with an empty iterator rather than an error, so a rename or removal of
# architecture/ would shrink this set in silence and the suite would stay green while covering none
# of that layer. `test_the_derived_half_of_the_doc_set_is_not_empty` is what makes that loud.
# `.as_posix()` rather than `str()`: on Windows the latter yields "architecture\\server.md", which
# still *opens* correctly (WindowsPath splits on either separator) but reads inconsistently beside
# the forward-slash entries above when a failure message quotes it.
_ARCHITECTURE_DOCS = tuple(sorted(p.relative_to(_REPO_ROOT).as_posix() for p in _ARCHITECTURE_DIR.glob("*.md")))
_DOC_FILES = (
    "README.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
) + _ARCHITECTURE_DOCS

# Only lines that *claim to describe the CLI-backed surface* are enumerations. Without this the check
# false-positives on prose using the same words as nouns ("a build context", "Compose files") and on the
# image-variant tables, which list the plugin binaries installed in each image — where `stack` correctly
# does not appear, being part of the core CLI rather than a plugin.
_ENUMERATION_MARKERS = ("cli-backed", "cli shell-out", "docker cli feature")

# Two domain names is already a list: the mistake this exists to catch shipped as "(Compose, Context)".
_ENUMERATION_THRESHOLD = 2

# Lines that carry a marker phrase without enumerating the surface. Kept as an explicit list with a
# reason each, rather than loosening the rule until it catches nothing: an exemption anyone can read is
# better than a heuristic nobody can predict.
_NOT_ENUMERATIONS = (
    # About which *containers* carry provenance labels. Buildx and scout create no containers and
    # `context` is unrelated, so naming them here would be wrong rather than complete.
    "containers (created via CLI shell-out) are also unstamped",
)

# The two sets a legitimate enumeration can be: every CLI-backed domain, or the subset with the
# remote-exec fallback (`context` deliberately excluded — its tools manage this host's own contexts).
_VALID_SETS = (frozenset(_CLI_DOMAINS), frozenset(_REMOTE_EXEC_DOMAINS))


def _named_domains(line: str) -> frozenset[str]:
    """
    Which CLI-backed domains a line names as whole words.

    Word boundaries matter: `compose_up` and `scout_cves` are tool names rather than domain names, and
    `\\bcompose\\b` skips them because `_` is a word character.

    Args:
        line: one line of documentation

    Returns:
        frozenset[str]: the domains named
    """
    return frozenset(d for d in _CLI_DOMAINS if re.search(rf"\b{d}\b", line, re.IGNORECASE))


def _incomplete_enumeration(line: str) -> list[str] | None:
    """
    The domains a line omits, if it enumerates the CLI-backed surface incompletely.

    Args:
        line: one line of documentation

    Returns:
        list[str] | None: the missing domains, or None when the line is fine or not an enumeration
    """
    # Backticks are stripped before the marker test, not before anything else: the real lines carry
    # the marker phrase as "`docker` CLI feature", and a plain-substring match against the raw line
    # silently misses that - the guard stops firing on exactly the sentence it was written for. The
    # exemption test below still matches the raw line, since those are quoted verbatim from the docs.
    lowered = line.lower().replace("`", "")
    if not any(marker in lowered for marker in _ENUMERATION_MARKERS):
        return None
    if any(exemption in line for exemption in _NOT_ENUMERATIONS):
        return None
    named = _named_domains(line)
    if len(named) < _ENUMERATION_THRESHOLD or named in _VALID_SETS:
        return None
    closest = min(_VALID_SETS, key=lambda candidate: len(candidate ^ named))
    return sorted(closest - named)


def test_the_derived_half_of_the_doc_set_is_not_empty():
    """
    architecture/ still exists and still contributes files to the checked set.

    Without this, renaming or removing that directory would leave `Path.glob` returning nothing and
    every check in this module quietly narrowing to the five hand-listed files - passing, while
    covering none of the layer the enumerations were moved into. A guard that stops guarding without
    saying so is the failure this whole module exists to prevent, so it gets a guard of its own.
    """
    assert _ARCHITECTURE_DIR.is_dir(), (
        f"{_ARCHITECTURE_DIR} is missing. If the architecture/ layer was deliberately renamed or "
        "removed, update _DOC_FILES to match rather than letting the glob silently cover nothing."
    )
    assert _ARCHITECTURE_DOCS, (
        f"{_ARCHITECTURE_DIR} exists but holds no *.md files, so the derived half of _DOC_FILES is "
        "empty and this module is checking only the five hand-listed documents."
    )


def test_doc_enumerations_of_cli_backed_domains_are_complete():
    problems = []
    for relative in _DOC_FILES:
        path = _REPO_ROOT / relative
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            missing = _incomplete_enumeration(line)
            if missing:
                problems.append(f"{relative}:{number} names {sorted(_named_domains(line))} but omits {missing}")
    assert not problems, (
        "A line describing the CLI-backed surface enumerates only some of its domains. Name every domain "
        "in the set it means (all of them, or the four with the remote-exec fallback), or reword so it is "
        "not an enumeration:\n  " + "\n  ".join(problems)
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # The exact shape that shipped in SECURITY.md, and the reason the threshold is two.
        ("docker CLI features (Compose, Context) and direct registry HTTPS access.", ["buildx", "scout", "stack"]),
        ("CLI-backed tools (Compose, Buildx, Context, Scout) shell out to `docker`", ["stack"]),
        # Complete sets: the whole CLI-backed surface, or the four with the fallback.
        ("CLI-backed tools (Compose, Stack, Buildx, Scout, Context) shell out", None),
        ("the CLI-backed ones (**Compose, Stack, Buildx, Scout**) fall back to the remote host", None),
        # Not enumerations: same words, different job — these are why the marker gate exists.
        ("| `full` | docker CLI + compose + buildx + **scout** |", None),
        ("name files that exist here — Compose files, a bake file, a build context", None),
        ("a single domain mentioned in passing: CLI-backed compose only", None),
        # The one recorded exemption: a marker phrase in a sentence about containers, not about tools.
        ("Compose/stack containers (created via CLI shell-out) are also unstamped.", None),
        # Backticked marker phrase: the form AGENTS.md and architecture/cli-shell-out.md actually use.
        # Before the backticks were stripped these returned None, so those two lines were unguarded.
        (
            "Any tool wrapping a `docker` CLI feature (Compose, Context) MUST go through run_docker",
            ["buildx", "scout", "stack"],
        ),
        ("Any tool wrapping a `docker` CLI feature (Compose, Stack, Buildx, Scout, Context) MUST", None),
        ("`CLI-backed` tools (Compose, Buildx, Context, Scout) shell out", ["stack"]),
    ],
)
def test_the_enumeration_check_itself_flags_what_it_should(line, expected):
    """The guard is only worth having if it catches the real cases and leaves ordinary prose alone."""
    assert _incomplete_enumeration(line) == expected


# A tool docstring is not an internal comment: the server advertises it verbatim as the tool's
# `description`, so it is product prose that a model reads when choosing between tools. The rule is
# pinned here rather than left to be remembered.
#
# This is ASCII-only, not merely ASCII *punctuation*, and that is deliberate: the house style lets a
# symbol carrying meaning survive elsewhere in shipped prose, but an allow-list is a thing to argue
# over and no description has needed one. The three arrows and one ellipsis found during
# the sweep all read better as words (`dict of str to str`). If a description ever genuinely needs a
# symbol, widen this check deliberately rather than working around it - and update the rule in
# AGENTS.md in the same change, since it promises exactly what this enforces.
#
# The assertion runs against what `list_tools()` actually advertises rather than against the source,
# because the advertised text is the thing that ships and the two could drift.
#
# Scope is deliberately only tool descriptions. Comments, tests and workflow files still hold em
# dashes; none of them ship, and sweeping them is a separate decision rather than a gap here.
def test_the_readme_lists_every_domain_that_can_be_disabled():
    # The DOCKER_MCP_SERVER_DISABLE bullet names the domains by hand; it had to be edited when containers and
    # system became impossible to disable, and nothing else would notice a domain added or removed.
    readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"A domain is a tool module's name - (.*?)\.", readme)
    assert match, "README.md no longer has the 'A domain is a tool module's name - ...' sentence this checks"
    listed = set(re.findall(r"`([a-z]+)`", match.group(1)))
    can_disable = {record.domain for record in _tool_registry.values() if record.domain} - ALWAYS_ON_DOMAINS
    assert listed == can_disable, (
        f"README lists {sorted(listed)}; the domains that can be disabled are {sorted(can_disable)}"
    )


def test_advertised_tool_descriptions_are_plain_ascii():
    offenders = [
        f"{t.name}: {char!r} (U+{ord(char):04X})"
        for t in asyncio.run(mcp.list_tools())
        for char in sorted({c for c in (t.description or "") if ord(c) > 127})
    ]
    assert not offenders, "non-ASCII in advertised tool descriptions:\n" + "\n".join(offenders)


def test_the_ascii_check_reads_distinct_real_descriptions():
    # Guards the check above rather than the code it checks. A first attempt at this measurement
    # walked `_tool_registry`, which held each tool's wrapper, so every tool reported the
    # wrapper's own docstring: one string, and the check would have passed no matter what the tools
    # actually said. Distinctness is what makes that failure visible.
    descriptions = [t.description or "" for t in asyncio.run(mcp.list_tools())]
    assert len(descriptions) > 100
    assert len(set(descriptions)) > 100


def test_the_instruction_file_names_a_check_that_exists():
    # `AGENTS.md` names this module's checks by full node id, so that the rule points at
    # its own enforcement. A rename would leave the docs promising a check that no longer runs, which is
    # the same failure this file exists to catch in the domain enumerations - documentation that reads
    # as authoritative while being quietly wrong.
    referenced: set[str] = set()
    text = (_REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    referenced |= set(re.findall(r"tests/test_docs\.py::(test_\w+)", text))
    assert referenced, "AGENTS.md no longer names any check in this module"
    defined = set(re.findall(r"^def (test_\w+)", Path(__file__).read_text(encoding="utf-8"), re.M))
    missing = sorted(referenced - defined)
    assert not missing, f"named in AGENTS.md but not defined here: {missing}"


def test_every_test_the_docs_name_exists():
    tests = "\n".join((_REPO_ROOT / path).read_text(encoding="utf-8") for path in repository_files("tests/*.py"))
    known = set(re.findall(r"def (test_\w+)", tests)) | {Path(p).stem for p in repository_files("tests/*.py")}
    named = {
        (path, name)
        for path in _DOC_FILES
        for name in re.findall(r"`(test_\w+)`", (_REPO_ROOT / path).read_text(encoding="utf-8"))
    }
    assert named
    assert not sorted((path, name) for path, name in named if name not in known)


def test_the_pre_commit_hook_the_docs_tell_contributors_to_install_exists_and_is_committable():
    # CONTRIBUTING.md and AGENTS.md tell contributors to run `uv run pre-commit install`, so the config must be
    # committed. The root `/.*` rule in .gitignore hides every dotfile it does not re-include, so the config
    # needs its own re-include, or a local copy never reaches a commit.
    git = shutil.which("git")
    assert git, "git is needed to check the ignore rules"
    config = _REPO_ROOT / ".pre-commit-config.yaml"
    assert config.is_file()
    ignored = subprocess.run(  # noqa: S603 - fixed argv, resolved binary, no shell
        [git, "check-ignore", "--quiet", config.name], cwd=_REPO_ROOT, capture_output=True, timeout=30, check=False
    )
    assert ignored.returncode == 1, ".pre-commit-config.yaml is git-ignored; re-include it in .gitignore"
    # The hooks CONTRIBUTING.md promises, run through `uv run` so they use the locked ruff CI uses.
    text = config.read_text(encoding="utf-8")
    assert "entry: uv run ruff check --fix" in text
    assert "entry: uv run ruff format" in text


# ---------- credential redaction: every mention warns and links to REDACTION.md ----------

_REDACTION_URL = "https://github.com/L337-org/docker-mcp/blob/main/REDACTION.md"

# Each place users or contributors meet redaction outside REDACTION.md itself.  Docker Hub and the
# settings dialogs render outside the repository, so those need the absolute URL; the rest may link
# relatively.
_REDACTION_MENTIONS = {
    "README.md": False,
    "SECURITY.md": False,
    "MCP_VS_SKILLS.md": False,
    "CONTRIBUTING.md": False,
    "architecture/server.md": False,
    "architecture/files.md": False,
    "docker_mcp/server.py": False,
    "DOCKERHUB.md": True,
    "claude-plugin/README.md": True,
}


@pytest.mark.parametrize(("path", "absolute"), sorted(_REDACTION_MENTIONS.items()))
def test_every_mention_of_redaction_warns_it_is_not_access_control_and_links_to_redaction_md(path, absolute):
    text = (_REPO_ROOT / path).read_text(encoding="utf-8")
    flat = " ".join(text.replace("#", " ").split())
    assert "not access control" in flat, f"{path} mentions redaction without saying it is not access control"
    if absolute:
        assert _REDACTION_URL in text, f"{path} renders outside the repository, so it needs {_REDACTION_URL}"
    else:
        assert "REDACTION.md" in text, f"{path} does not link to REDACTION.md"


@pytest.mark.parametrize("path", ["manifest.json", "claude-plugin/.claude-plugin/plugin.json"])
def test_every_redaction_setting_warns_and_links_absolutely(path):
    import json

    data = json.loads((_REPO_ROOT / path).read_text(encoding="utf-8"))
    options = data.get("user_config") or data["userConfig"]
    mentioning = {key: option for key, option in options.items() if "redact" in option["description"].lower()}
    assert {"docker_hosts", "redact", "redact_names"} <= set(mentioning)
    for key, option in mentioning.items():
        assert _REDACTION_URL in option["description"], f"{path} setting {key!r} does not link to REDACTION.md"
    assert "not access control" in options["redact"]["description"]


@pytest.mark.parametrize("path", ["manifest.json", "claude-plugin/.claude-plugin/plugin.json"])
def test_the_extension_and_plugin_redact_by_default_if_the_server_does(path):
    """Both always send the setting, so theirs is the default their users get."""
    import json

    from docker_mcp.redaction.settings import REDACT_BY_DEFAULT

    options = json.loads((_REPO_ROOT / path).read_text(encoding="utf-8"))
    options = options.get("user_config") or options["userConfig"]
    assert options["redact"]["default"] is REDACT_BY_DEFAULT


def test_no_other_shipped_document_mentions_redaction_unwarned():
    """A new mention of the mode has to be added above, with its warning and link."""
    # Every shipped markdown file: the root documents, the architecture notes, the plugin and the skill,
    # which ships as a release asset.
    candidates = [
        *_REPO_ROOT.glob("*.md"),
        *(_REPO_ROOT / "architecture").glob("*.md"),
        *(_REPO_ROOT / path for path in repository_files("claude-plugin") if path.endswith(".md")),
        *(_REPO_ROOT / "skills").rglob("*.md"),
    ]
    assert any("skills" in path.parts for path in candidates), "the skill's files moved; update this scan"
    # REDACTION.md is the full treatment; architecture/redaction.md and hosts.md are its contributor
    # notes, which route to it; docker-sdk.md only names the harvest module among the SDK calls it lists;
    # adding-a-tool.md only says where in a call redaction comes;
    # AGENTS.md and CLAUDE.md are assistant instructions, not documentation a user reads to decide whether
    # to rely on the mode.
    exempt = {
        "REDACTION.md",
        "AGENTS.md",
        "CLAUDE.md",
        "architecture/redaction.md",
        "architecture/hosts.md",
        "architecture/docker-sdk.md",
        "architecture/adding-a-tool.md",
    }
    unlisted = [
        rel
        for path in candidates
        if (rel := path.relative_to(_REPO_ROOT).as_posix()) not in exempt
        and rel not in _REDACTION_MENTIONS
        and re.search(r"\bredact", path.read_text(encoding="utf-8"), re.IGNORECASE)
    ]
    assert not unlisted, f"These mention redaction; add each to _REDACTION_MENTIONS with its warning: {unlisted}"


def _contributing_layout_tree() -> str:
    text = (_REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    match = re.search(r"^## Project layout\n.*?^```\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
    assert match, "CONTRIBUTING.md has no fenced tree under '## Project layout'; update this test's parser"
    return match.group(1)


def test_contributing_layout_tree_names_every_package_module():
    """The hand-drawn tree in CONTRIBUTING.md names every module and subpackage git would commit.

    Covers `docker_mcp/`, `backend/` and `tools/`, one level each: a subpackage such as `redaction/`
    is named as a directory, not file by file.  Dunder modules are left out, since the tree describes
    only the ones a contributor needs.
    """
    tree = _contributing_layout_tree()
    # Anchored to the branch glyph so a name a comment mentions (`# shells out via _cli.py`) cannot
    # stand in for its own missing entry.
    named = set(re.findall(r"[├└]── (\S+)", tree))
    expected = set()
    for path in repository_files("docker_mcp"):
        parts = path.split("/")
        if len(parts) >= 3 and parts[1] in ("backend", "tools"):
            child, is_dir = parts[2], len(parts) > 3
        else:
            child, is_dir = parts[1], len(parts) > 2
        if child.startswith("__") or (child in ("backend", "tools") and is_dir):
            continue
        if not is_dir and not child.endswith(".py"):
            continue
        expected.add(child + "/" if is_dir else child)
    assert len(expected) > 20, f"found only {sorted(expected)}; the package moved, so update this scan"
    missing = sorted(expected - named)
    assert not missing, f"CONTRIBUTING.md's 'Project layout' tree does not name: {missing}"


def _canary_source_builds() -> dict[str, list[str]]:
    """The canary's per-target known-source-build lists, as {target variable: [package, ...]}."""
    workflow = (_REPO_ROOT / ".github" / "workflows" / "canary.yaml").read_text(encoding="utf-8")
    return {
        name: packages.split()
        for name, packages in re.findall(r"^\s*(SOURCE_BUILDS_\w+):\s*(.+?)\s*$", workflow, re.MULTILINE)
    }


def test_the_canary_finds_its_source_build_lists():
    # Without this, renaming the variables would leave the check below looping over nothing.
    assert _canary_source_builds(), "no SOURCE_BUILDS_<target> variable found in canary.yaml"


def test_every_dependency_the_canary_lets_build_from_source_is_named_in_the_readme():
    # The canary's resolution check leaves these out of its wheels-only comparison, so a user on
    # that platform needs a build toolchain for each one: the README's install notes must say so.
    readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    missing = [
        f"{variable}: {package}"
        for variable, packages in _canary_source_builds().items()
        for package in packages
        if f"`{package}`" not in readme
    ]
    assert not missing, f"listed as source builds in canary.yaml but not named in README.md: {missing}"
