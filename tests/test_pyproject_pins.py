import ast
import inspect
import json
import os
import re
import subprocess
import sys
import tomllib
from importlib.metadata import packages_distributions, requires
from pathlib import Path

import anyio
import anyio.from_thread
import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = _ROOT / "pyproject.toml"
MANIFEST = _ROOT / "manifest.json"
UV_LOCK = _ROOT / "uv.lock"
SERVER_JSON = _ROOT / "server.json"
README = _ROOT / "README.md"
PUBLISH_WORKFLOW = _ROOT / ".github" / "workflows" / "publish.yaml"


def _admits(requirement: str, version: str) -> bool:
    """
    Whether a requirement's specifiers allow `version` to be installed.

    This is the question the caps actually pose, and asking it directly avoids two mistakes a bound
    comparison makes. Ordering: PEP 508 does not fix specifier order, so `mcp<2,>=1.27.1` must read the
    same as `mcp>=1.27.1,<2`. Strictness: `<=2` *admits* 2.0.0 — the very release that cannot import —
    yet compares equal to a `<2` bound, so a guard built on bounds passes it. `packaging` answers the
    real question and handles markers, extras, `!=` and `~=` for free.

    Args:
        requirement: a PEP 508 requirement string from pyproject's dependency list
        version: the version to test, normally the first known-bad one

    Returns:
        bool: True if that version satisfies the requirement
    """
    return Requirement(requirement).specifier.contains(version)


def test_the_declared_mcp_bound_matches_what_the_code_imports():
    """
    `server.py` imports its MCP server class from a specific `mcp.*` submodule; assert that module
    is one the *locked* mcp actually provides. This is the permanent guard for the class of failure
    that bit the published 2.2.0 release: mcp 2.0.0 removed `mcp.server.fastmcp` (which `server.py`
    used to import `FastMCP` from), but CI stayed green because it installs `--locked` against a
    lockfile still pinning 1.x, so a *fresh* resolve broke at import while every test passed. Unlike
    that incident's hotfix (a version cap), this test needs no cap to stay current — it fails
    whenever an installed mcp stops providing the import path the code actually uses, including a
    future major bump, with no reliance on remembering to add a new cap first.
    """
    import importlib.util

    from docker_mcp import server as server_module

    source = Path(server_module.__file__).read_text(encoding="utf-8")
    match = re.search(r"from (mcp[\w.]*) import MCPServer", source)
    assert match, "server.py no longer imports MCPServer from an `mcp.*` module — update this guard"
    assert importlib.util.find_spec(match.group(1)) is not None, (
        f"server.py imports MCPServer from {match.group(1)!r}, which the installed mcp does not provide"
    )


def test_the_declared_mcp_floor_excludes_the_releases_that_withhold_a_refusal_reason():
    """
    `server.py` translates `DockerMcpError` into the SDK's `ToolError` so a refusal keeps its
    wording. That only works from mcp 2.1.0, where the SDK began classifying a failure by type -
    `ToolError`/`ResourceError` keep their message, everything else is reported as a generic crash.
    On 2.0.0 the translation is not merely redundant but wrong: that release flattened even a
    deliberately raised `ResourceError` to `Error reading resource <uri>`, so a resource explains
    nothing and a `(ro)` host refusal is indistinguishable from a bug.

    Asserted the way the two guards above are - against what the code depends on rather than a
    number someone must remember. The behaviour is named by `UnexpectedToolError`, which is the
    class the SDK introduced to carry a withheld crash, and the floor is checked by asking whether
    the declared requirement still admits the first release that lacks it.
    """
    from mcp.server.mcpserver import exceptions as mcp_exceptions

    assert hasattr(mcp_exceptions, "UnexpectedToolError"), (
        "the installed mcp no longer defines UnexpectedToolError, so it may no longer classify a "
        "failure by type - revisit docker_mcp/_call.py and the declared floor"
    )
    assert issubclass(mcp_exceptions.UnexpectedToolError, mcp_exceptions.ToolError), (
        "UnexpectedToolError no longer subclasses ToolError, so `except ToolError` around a call no "
        "longer catches a crash - revisit what the wire tests in test_server.py assert"
    )

    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    declared = [d for d in dependencies if Requirement(d).name == "mcp"]
    assert declared, "no direct 'mcp' dependency found in pyproject.toml"
    assert not _admits(declared[0], "2.0.0"), (
        f"{declared[0]!r} admits mcp 2.0.0, which flattens a deliberate ResourceError to a generic "
        "string - a fresh resolve could install it and every refusal would stop saying why"
    )


def test_the_declared_anyio_floor_has_what_wakes_a_call_from_a_jobs_thread():
    """Without either, the end of a job would go unheard, and each call would last as long as it is patient."""
    assert hasattr(anyio, "RunFinishedError")
    assert "token" in inspect.signature(anyio.from_thread.run_sync).parameters
    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    [declared] = [d for d in dependencies if Requirement(d).name == "anyio"]
    assert not _admits(declared, "4.10.0"), f"{declared!r} admits anyio 4.10.0, which has neither"


def test_every_package_the_code_imports_is_declared():
    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    required = [Requirement(d) for d in dependencies]
    declared = {canonicalize_name(each.name) for each in required}
    # What an extra is asked for brings, such as paramiko by `docker[ssh]`, is asked for too.
    for each in required:
        for brought in map(Requirement, requires(each.name) or []):
            if brought.marker and any(brought.marker.evaluate({"extra": extra}) for extra in each.extras):
                declared.add(canonicalize_name(brought.name))
    provided_by = packages_distributions()
    missing = {}
    for path in (PYPROJECT.parent / "docker_mcp").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module or ""]
            for name in {each.partition(".")[0] for each in names} - sys.stdlib_module_names - {"docker_mcp"}:
                if not declared & {canonicalize_name(each) for each in provided_by.get(name, [name])}:
                    missing.setdefault(name, path.name)
    assert not missing, f"imported, but only there because something else needs them: {missing}"


def test_the_declared_docker_floor_supports_the_kwarg_the_code_passes():
    """
    `_build_default_client` passes `use_context=False` to `docker.from_env()` so docker-py never
    resolves a Docker CLI context behind our back — `_hosts.py` does that itself and pins the answer
    at startup. That kwarg arrived in docker-py 7.2.0; on 7.1.0 `from_env` does not pop it and it
    reaches `kwargs_from_env` as an unexpected argument, so an install below the floor raises
    TypeError on the *first* client build rather than at import — invisible to a smoke test that only
    imports the package.

    Checked by introspection rather than by comparing version strings: this stays true if docker-py
    renames the release that carries the kwarg, and fails if a future version drops it (at which
    point the call site needs revisiting, not the floor). Mirrors the mcp guard above — assert what
    the code actually depends on, not a number someone has to remember to update.
    """
    import docker

    source = (Path(inspect.getfile(docker.DockerClient)).parent / "client.py").read_text(encoding="utf-8")
    assert "use_context" in source, (
        "the installed docker-py's from_env no longer mentions `use_context`, which "
        "system.py:_build_default_client passes — revisit that call site and the declared floor"
    )

    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    declared = [d for d in dependencies if Requirement(d).name == "docker"]
    assert declared, "no direct 'docker' dependency found in pyproject.toml"
    assert not _admits(declared[0], "7.1.0"), (
        f"{declared[0]!r} admits docker-py 7.1.0, which does not accept `use_context` — a fresh "
        "resolve could install it and every client build would raise TypeError"
    )


# The release pipeline's preflight job re-asserts these against the release tag; the tests
# below catch the drift earlier, at PR time. server.json is checked here too — see
# test_server_json_versions_match_pyproject for why, given the release job restamps it anyway.


def test_manifest_version_matches_pyproject():
    """
    manifest.json (the MCPB bundle manifest) is documented as kept in step with
    pyproject.toml; the publish workflow restamps it from the tag, but drift in the repo
    still confuses local bundle builds (scripts/build-mcpb.sh only warns).
    """
    pyproject_version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    manifest_version = json.loads(MANIFEST.read_text(encoding="utf-8"))["version"]
    assert manifest_version == pyproject_version, (
        f"manifest.json version {manifest_version!r} != pyproject.toml version {pyproject_version!r} — "
        "bump them together"
    )


def test_server_json_versions_match_pyproject():
    """
    Every version string in server.json agrees with pyproject.toml.

    The `registry` job restamps all of them from the release tag, so a stale committed value cannot
    reach the MCP Registry and this test is not protecting the published listing. It exists because
    the stale value was not free: server.json sat at 1.9.0 against a tree at 2.2.4, and a scheduled
    standards audit had to reason its way to "not drift, just stamped at release" and then flag that
    it would look like a finding on every future inspection. A recurring false positive costs more
    than a line in the version-bump checklist, and "deliberately inconsistent, see this comment" is
    weaker than being consistent.

    Scanning for version-shaped tokens rather than checking named fields is deliberate: the version
    appears in `version`, the pypi package's `version`, and inside both the oci and mcpb
    `identifier` strings, and a new package type would add more. The `$schema` date is hyphenated,
    so it does not match. The `fileSha256` placeholder is left alone - it can only be known after
    the artifact exists.
    """
    pyproject_version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    text = SERVER_JSON.read_text(encoding="utf-8")
    found = sorted(set(re.findall(r"\d+\.\d+\.\d+", text)))
    assert found == [pyproject_version], (
        f"server.json carries version-shaped tokens {found} but pyproject.toml is "
        f"{pyproject_version!r} — bump server.json (its `version`, the pypi package `version`, and "
        "the oci/mcpb identifiers) alongside pyproject.toml and manifest.json"
    )
    # The top-level field specifically, so a file that mentioned the right version only inside an
    # identifier could not satisfy the scan above.
    assert json.loads(text)["version"] == pyproject_version


def test_uv_lock_self_version_matches_pyproject():
    """
    Catches "bumped pyproject.toml, forgot `uv lock`": the lockfile embeds this package's
    own version, and a stale entry ships a lockfile that disagrees with the metadata.
    """
    pyproject_version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    packages = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))["package"]
    self_entries = [
        p for p in packages if p["name"] == "docker-mcp-server" and p.get("source", {}).get("editable") == "."
    ]
    assert len(self_entries) == 1, f"expected exactly one editable self-entry in uv.lock, found {len(self_entries)}"
    lock_version = self_entries[0]["version"]
    assert lock_version == pyproject_version, (
        f"uv.lock self-entry version {lock_version!r} != pyproject.toml version {pyproject_version!r} — "
        "run `uv lock` after bumping the version"
    )


@pytest.mark.parametrize(
    ("requirement", "admits_two"),
    [
        # Specifier order is not guaranteed; these three declare the same real cap.
        ("mcp>=1.27.1,<2", False),
        ("mcp<2,>=1.27.1", False),
        ("mcp<2", False),
        # `<=2` reads like a cap and is not one: it admits 2.0.0, the release that cannot import.
        ("mcp<=2", True),
        ("mcp<=2.0.0", True),
        # Uncapped, and a cap above the bad version — both states the guard must reject.
        ("mcp>=1.27.1", True),
        ("mcp>=1.27.1,<3", True),
        # Markers and extras are the parser's problem, not the guard's.
        ("mcp<2; python_version >= '3.14'", False),
        ("mcp[ws]<2", False),
    ],
)
def test_admits_answers_the_question_the_caps_actually_pose(requirement, admits_two):
    """
    A guard is only as good as its predicate. `<=2` is the case a bound comparison gets wrong, and a
    guard that cries wolf on a reordered specifier gets disabled — so both are pinned here.
    """
    assert _admits(requirement, "2.0.0") is admits_two


# The MCP Registry proves we own each listed package by matching an ownership marker against
# server.json's `name`. The markers live in files edited for entirely unrelated reasons - a
# readme and a publish workflow - and a mismatch used to break the listing silently: no build
# failed, nothing errored, and the registry simply stopped believing the claim. The two
# assertions below are what makes that loud, at the point the marker is changed rather than
# whenever someone next looks.
#
# The third marker, the .mcpb asset's checksum in server.json, is deliberately not here: it is
# stamped at release time against a published artefact, so there is nothing for a test on a
# working tree to compare.


def _server_name() -> str:
    return json.loads(SERVER_JSON.read_text(encoding="utf-8"))["name"]


def test_readme_ownership_marker_matches_server_json():
    """
    README.md's PyPI long-description marker names whatever server.json declares.

    This is the marker the registry reads from the published package, so a mismatch means the
    package no longer proves it belongs to us.
    """
    match = re.search(r"<!--\s*mcp-name:\s*(\S+)\s*-->", README.read_text(encoding="utf-8"))
    assert match, "README.md carries no <!-- mcp-name: ... --> marker at all"
    marker, expected = match.group(1), _server_name()
    assert marker == expected, (
        f"README.md marker {marker!r} != server.json name {expected!r} - "
        f"the MCP Registry listing for the PyPI package will stop verifying"
    )


def test_image_label_ownership_marker_matches_server_json():
    """
    The io.modelcontextprotocol.server.name label the images job stamps names the same server.

    Read from the workflow rather than from a built image, so this fails on the pull request
    that changes the label rather than after a release has already published the wrong one.
    """
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(r"io\.modelcontextprotocol\.server\.name=(\S+)", text)
    assert match, "publish.yaml stamps no io.modelcontextprotocol.server.name label"
    label, expected = match.group(1), _server_name()
    assert label == expected, (
        f"publish.yaml image label {label!r} != server.json name {expected!r} - "
        f"the MCP Registry listing for the OCI image will stop verifying"
    )


def _newest_release_check() -> str:
    """The Python the verify job runs to refuse a release that is not the newest on PyPI."""
    text = PUBLISH_WORKFLOW.read_text()
    step = text[text.index("- name: Verify no newer version is on PyPI") :]
    body = step[step.index("<<'PY'\n") + len("<<'PY'\n") : step.index("\n          PY\n")]
    return "\n".join(line.removeprefix("          ") for line in body.splitlines())


@pytest.mark.parametrize(
    ("version", "ok", "message"),
    [
        ("2.2.6", True, "no release newer than 2.2.6"),
        ("2.2.7", True, "no release newer than 2.2.7"),
        ("2.10.0", True, "no release newer than 2.10.0"),
        ("2.2.5", False, "2.2.5 is not the newest release on PyPI (2.2.6 is)"),
        ("2.2.6rc1", False, "it is not a plain dotted version"),
    ],
)
def test_verify_refuses_a_release_that_is_not_the_newest_on_pypi(tmp_path, version, ok, message):
    """A re-run of a superseded release moves :latest backwards and every other verify check still
    passes, so this one must fail it.  The JSON is shaped on PyPI's project API (`releases`, each a
    list of files with `yanked`); 2.3.0 is fully yanked and 2.2.9 has no files, so neither counts."""

    def files(yanked):
        return [{"yanked": yanked}]

    releases = {"2.2.4": files(False), "2.2.5": files(False), "2.2.6": files(False), "2.3.0": files(True), "2.2.9": []}
    data = tmp_path / "pypi.json"
    data.write_text(json.dumps({"releases": releases}))
    script = tmp_path / "check.py"
    script.write_text(_newest_release_check())
    result = subprocess.run(  # noqa: S603  (this interpreter, a script written here)
        [sys.executable, str(script), str(data)],
        env={**os.environ, "VERSION": version},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    assert message in result.stdout


def test_a_stray_pre_release_on_pypi_does_not_block_later_releases(tmp_path):
    releases = {"2.2.6": [{"yanked": False}], "2.3.0rc1": [{"yanked": False}]}
    data = tmp_path / "pypi.json"
    data.write_text(json.dumps({"releases": releases}))
    script = tmp_path / "check.py"
    script.write_text(_newest_release_check())
    result = subprocess.run(  # noqa: S603  (this interpreter, a script written here)
        [sys.executable, str(script), str(data)],
        env={**os.environ, "VERSION": "2.2.7"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::not compared" in result.stdout
    assert "2.3.0rc1" in result.stdout


def test_the_plugin_build_compares_with_the_pypi_jobs_files_only_when_that_run_uploaded():
    """Three pieces must agree: the pypi job's `uploaded` output, the build job's download of its
    files, and the build step passing --expect-dist.  A re-run uploads nothing, and comparing PyPI
    with its rebuild would fail whenever the build backend has changed since."""
    text = PUBLISH_WORKFLOW.read_text()
    pypi = text[text.index("\n  pypi:\n") : text.index("\n  images:\n")]
    assert "uploaded: ${{ steps.existing.outputs.uploaded }}" in pypi
    existing = pypi[pypi.index("id: existing") : pypi.index("- name: Publish to PyPI")]
    assert '200) echo "uploaded=false"' in existing
    assert '404) echo "uploaded=true"' in existing
    assert "exit 1" in existing.split("*)", 1)[1], "an unexpected PyPI status must fail, not guess"
    build = text[text.index("\n  claude-plugin-build:\n") : text.index("\n  claude-plugin-smoke:\n")]
    download = build[build.index("- name: Fetch the files the pypi job built") :]
    assert "needs.pypi.outputs.uploaded == 'true'" in download.split("- name:", 2)[1]
    step = build[build.index("- name: Build and check the plugin") :]
    assert "UPLOADED: ${{ needs.pypi.outputs.uploaded }}" in step
    assert re.search(r'if \[ "\$UPLOADED" = true \]; then\s+args\+=\(--expect-dist release-dist\)', step)
    assert "--expect-dist" not in step.split("args=(", 1)[1].split(")", 1)[0], "never unconditionally"


def test_the_installed_pyahocorasick_still_provides_what_the_matcher_relies_on():
    """The redaction matcher needs `Automaton.iter` to report every match, overlapping ones included.

    No upper cap on pyahocorasick: this fails instead the day an installed release stops doing so.
    """
    import ahocorasick

    automaton = ahocorasick.Automaton()
    for word in ("abc", "abcdef", "cde"):
        automaton.add_word(word, (word, len(word)))
    automaton.make_automaton()
    assert sorted(automaton.iter("xabcdefx")) == [(3, ("abc", 3)), (5, ("cde", 3)), (6, ("abcdef", 6))]
