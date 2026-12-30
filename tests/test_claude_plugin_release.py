"""Unit tests for scripts/claude_plugin_release.py: the decisions and checks a release relies on.

The parts that talk to PyPI, GitHub and a running server are exercised by the pre-merge rehearsal
job instead (premerge.yaml), against the real services; what is here is the logic that decides
whether a publish may go ahead, and the checks whose failure must stop it.
"""

import argparse
import base64
import http.client
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

from tests.conftest import copy_plugin

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("claude_plugin_release", _ROOT / "scripts" / "claude_plugin_release.py")
assert _spec and _spec.loader
release = importlib.util.module_from_spec(_spec)
sys.modules["claude_plugin_release"] = release
_spec.loader.exec_module(release)

_VERSION = json.loads((_ROOT / "claude-plugin" / ".claude-plugin" / "plugin.json").read_text())["version"]


def _state(head=None, head_version=None, head_tree=None, published=None):
    if published is None:
        published = [head_version] if head_version else []
    return release.BranchState(head=head, head_version=head_version, head_tree=head_tree, published=published)


# --------------------------------------------------------------------------------------------
# decide(): every way a publish can go, and every way it must refuse
# --------------------------------------------------------------------------------------------


def test_first_release_creates_the_branch():
    decision = release.decide("2.2.7", "t1", _state())
    assert decision.action == "create"
    assert "first commit" in decision.reason


def test_a_newer_release_creates_a_new_commit():
    decision = release.decide("2.3.0", "t2", _state("c1", "2.2.7", "t1"))
    assert decision.action == "create"


def test_versions_compare_numerically_not_as_strings():
    assert release.decide("2.10.0", "t", _state("c", "2.9.0", "x")).action == "create"
    with pytest.raises(release.ReleaseError, match="which is newer"):
        release.decide("2.9.0", "t", _state("c", "2.10.0", "x"))


def test_an_older_release_never_published_is_refused():
    with pytest.raises(release.ReleaseError, match="already holds 2.3.0, which is newer"):
        release.decide("2.2.7", "t", _state("c", "2.3.0", "x"))


def test_rerunning_the_current_release_does_nothing():
    decision = release.decide("2.2.7", "t", _state("c", "2.2.7", "t"))
    assert decision.action == "noop"


def test_rerunning_the_current_release_with_a_different_lock_does_nothing_and_says_so():
    decision = release.decide("2.2.7", "new-tree", _state("c", "2.2.7", "old-tree"))
    assert decision.action == "noop"
    assert "differs from the published one" in decision.reason


def test_rerunning_a_superseded_release_is_refused():
    with pytest.raises(release.ReleaseError, match="published before.*moved to 2.2.7"):
        release.decide("2.2.6", "t", _state("c", "2.2.7", "x", published=["2.2.7", "2.2.6"]))


def test_a_reverted_release_is_not_published_again():
    """After a revert takes the branch from 2.2.7 back to 2.2.6, a re-run of 2.2.7 is newer than the
    head but must still be refused, or it would undo the rollback."""
    with pytest.raises(release.ReleaseError, match="by a newer release or a revert"):
        release.decide("2.2.7", "t", _state("r", "2.2.6", "x", published=["2.2.6", "2.2.7"]))


def test_a_new_release_after_a_revert_is_published():
    decision = release.decide("2.2.8", "t", _state("r", "2.2.6", "x", published=["2.2.6", "2.2.7"]))
    assert decision.action == "create"


def test_a_head_without_a_plugin_version_is_replaced_and_named():
    decision = release.decide("2.2.7", "t", _state("c", None, "x", published=[]))
    assert decision.action == "create"
    assert "no readable plugin.json" in decision.reason


def test_a_version_that_is_not_a_plain_release_is_refused():
    with pytest.raises(release.ReleaseError, match="not a plain dotted release version"):
        release.version_key("2.2.7rc1")


# --------------------------------------------------------------------------------------------
# git_tree_sha(): the id we compare GitHub's commit against must be git's own
# --------------------------------------------------------------------------------------------


def test_tree_id_matches_git_for_the_plugin_folder(tmp_path):
    """Mutation-proof by construction: any byte change in any file changes git's id and ours."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed, so the tree id cannot be compared with git's")
    copy_plugin(tmp_path / "claude-plugin")
    (tmp_path / "claude-plugin" / "uv.lock").write_text("lock\n")
    # Git sorts a subtree as if its name ended in "/", which only shows when a directory's name is a
    # prefix of a file's: "x.txt" sorts before "x/" but after "x".
    (tmp_path / "claude-plugin" / "x").mkdir()
    (tmp_path / "claude-plugin" / "x" / "inner").write_text("inner\n")
    (tmp_path / "claude-plugin" / "x.txt").write_text("outer\n")
    git = [shutil.which("git") or "git", "-C", str(tmp_path), "-c", "core.fileMode=false"]
    subprocess.run([*git, "init", "-q"], check=True)  # noqa: S603 - fixed argv, resolved binary, no shell
    subprocess.run([*git, "add", "-A"], check=True)  # noqa: S603 - as above
    written = subprocess.run([*git, "write-tree"], check=True, capture_output=True, text=True)  # noqa: S603
    expected = written.stdout.strip()
    assert release.git_tree_sha(release.read_folder(tmp_path / "claude-plugin")) == expected


def test_a_symlink_in_the_plugin_folder_is_refused(tmp_path):
    folder = tmp_path / "claude-plugin"
    folder.mkdir()
    (folder / "real.txt").write_text("x")
    (folder / "link.txt").symlink_to(folder / "real.txt")
    with pytest.raises(release.ReleaseError, match="symlink"):
        release.read_folder(folder)


# --------------------------------------------------------------------------------------------
# check_plugin_folder() and check_lock()
# --------------------------------------------------------------------------------------------


def _plugin_copy(tmp_path) -> Path:
    return copy_plugin(tmp_path / "claude-plugin")


def test_the_repository_plugin_folder_passes_its_release_checks(tmp_path):
    release.check_plugin_folder(_plugin_copy(tmp_path), _VERSION)


def test_folder_checks_name_each_problem(tmp_path):
    plugin = _plugin_copy(tmp_path)
    (plugin / "README.md").write_text("too short, and names icon.png\n")
    manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())
    manifest["mcpServers"]["docker-mcp-server"]["args"] = ["docker-mcp-server"]
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
    with pytest.raises(release.ReleaseError) as caught:
        release.check_plugin_folder(plugin, _VERSION)
    message = str(caught.value)
    assert "fewer than 40 words" in message
    assert "names icon.png" in message
    assert f"must launch `uvx docker-mcp-server=={_VERSION}`" in message


def test_folder_checks_refuse_a_version_the_plugin_does_not_declare(tmp_path):
    with pytest.raises(release.ReleaseError, match=r"plugin.json version .* != '9.9.9'"):
        release.check_plugin_folder(_plugin_copy(tmp_path), "9.9.9")


def _write_lock(plugin: Path, packages: list[str]) -> None:
    plugin.mkdir(exist_ok=True)
    (plugin / "uv.lock").write_text("version = 1\n\n" + "\n".join(packages))


_SERVER = """[[package]]
name = "docker-mcp-server"
version = "2.2.7"
source = {{ registry = "{registry}" }}
sdist = {{ url = "https://x/s.tar.gz", hash = "sha256:aaa" }}
wheels = [{{ url = "https://x/w.whl", hash = "sha256:bbb" }}]
"""
_DEP = """[[package]]
name = "docker"
version = "7.1.0"
source = {{ registry = "{registry}" }}
wheels = [{{ url = "https://x/d.whl", hash = "{hash}" }}]
"""


def test_a_lock_pinned_from_pypi_with_hashes_passes(tmp_path):
    _write_lock(
        tmp_path,
        [_SERVER.format(registry=release.PYPI_INDEX), _DEP.format(registry=release.PYPI_INDEX, hash="sha256:ccc")],
    )
    release.check_lock(tmp_path, "2.2.7", {"aaa", "bbb"})


def test_lock_checks_name_each_problem(tmp_path):
    _write_lock(
        tmp_path,
        [
            _SERVER.format(registry=release.PYPI_INDEX),
            _DEP.format(registry="https://evil.example/simple", hash="md5:1"),
        ],
    )
    with pytest.raises(release.ReleaseError) as caught:
        release.check_lock(tmp_path, "2.2.8", {"other"})
    message = str(caught.value)
    assert "pins docker-mcp-server '2.2.7', not '2.2.8'" in message
    assert "hashes do not match what PyPI serves" in message
    assert "docker comes from" in message and "evil.example" in message
    assert "docker has an artefact without a sha256 hash" in message


def test_a_local_rehearsal_lock_exempts_only_the_servers_own_source(tmp_path):
    _write_lock(
        tmp_path, [_SERVER.format(registry="../dist"), _DEP.format(registry=release.PYPI_INDEX, hash="sha256:c")]
    )
    release.check_lock(tmp_path, "2.2.7", None)
    _write_lock(tmp_path, [_SERVER.format(registry="../dist"), _DEP.format(registry="../dist", hash="sha256:c")])
    with pytest.raises(release.ReleaseError, match="docker comes from"):
        release.check_lock(tmp_path, "2.2.7", None)


def test_a_lock_without_the_server_is_refused(tmp_path):
    _write_lock(tmp_path, [_DEP.format(registry=release.PYPI_INDEX, hash="sha256:c")])
    with pytest.raises(release.ReleaseError, match="no docker-mcp-server entry"):
        release.check_lock(tmp_path, "2.2.7", None)


def test_an_oversized_lock_is_refused(tmp_path):
    _write_lock(tmp_path, [_SERVER.format(registry=release.PYPI_INDEX), "# " + "x" * release.MAX_FILE_BYTES])
    with pytest.raises(release.ReleaseError, match="the directory reads up to"):
        release.check_lock(tmp_path, "2.2.7", {"aaa", "bbb"})


# --------------------------------------------------------------------------------------------
# plugin_env(): the smoke test drives the server through the plugin's own settings mapping
# --------------------------------------------------------------------------------------------


def test_unset_settings_reach_the_server_as_the_mcpb_sends_them():
    env = release.plugin_env(_ROOT / "claude-plugin", {})
    assert env == {
        "DOCKER_MCP_SERVER_HOSTS": "",
        "DOCKER_MCP_SERVER_READONLY": "false",
        "DOCKER_MCP_SERVER_REDACT": "true",
        "DOCKER_MCP_SERVER_REDACT_NAMES": "",
        "DOCKER_MCP_SERVER_NO_DESTRUCTIVE": "false",
        "DOCKER_MCP_SERVER_DISABLE": "",
        "DOCKER_MCP_SERVER_FILES_DIR": "",
        "DOCKER_MCP_SERVER_FILES_LIMIT_GB": "10",
        "DOCKER_MCP_SERVER_FILES_KEEP_HOURS": "24",
    }


def test_set_settings_reach_the_server_as_strings():
    env = release.plugin_env(_ROOT / "claude-plugin", {"read_only": True, "disable_domains": "swarm"})
    assert env["DOCKER_MCP_SERVER_READONLY"] == "true"
    assert env["DOCKER_MCP_SERVER_DISABLE"] == "swarm"


def test_an_env_reference_to_an_undeclared_option_is_refused(tmp_path):
    plugin = _plugin_copy(tmp_path)
    manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())
    manifest["mcpServers"]["docker-mcp-server"]["env"]["X"] = "${user_config.nope}"
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
    with pytest.raises(release.ReleaseError, match="undeclared option 'nope'"):
        release.plugin_env(plugin, {})


# --------------------------------------------------------------------------------------------
# GitHub.state(): what the branch holds, read from its own history
# --------------------------------------------------------------------------------------------


class _HistoryGitHub(release.GitHub):
    """A GitHub whose API calls are served from a fixed history, shaped on the REST responses the
    class reads: a ref's ``object.sha``, the commits list's ``sha`` and ``commit.tree.sha``, and a
    file's base64 ``content``."""

    def __init__(self, history, versions_by_tree):
        super().__init__("o/r", None)
        self._history, self._versions = history, versions_by_tree
        self.reads: list[str] = []

    def call(self, method, path, body=None):
        self.reads.append(path)
        if path.startswith("git/ref/"):
            return (404, None) if not self._history else (200, {"object": {"sha": self._history[0][0]}})
        if path.startswith("commits?"):
            page = int(path.rsplit("page=", 1)[1])
            chunk = self._history[(page - 1) * 100 : page * 100]
            return 200, [{"sha": c, "commit": {"tree": {"sha": t}}} for c, t in chunk]
        commit = path.rsplit("ref=", 1)[1]
        version = self._versions[dict(self._history)[commit]]
        if version is None:
            return 404, None
        content = base64.b64encode(json.dumps({"version": version}).encode()).decode()
        return 200, {"content": content}


def test_state_of_an_absent_branch():
    assert release.GitHub.state(_HistoryGitHub([], {}), "b") == _state()


def test_state_lists_every_version_the_branch_has_held_newest_first():
    # 2.2.7 published, then reverted: the revert commit restores 2.2.6's tree.
    history = [("revert", "t6"), ("c7", "t7"), ("c6", "t6"), ("c5", "t5")]
    gh = _HistoryGitHub(history, {"t5": "2.2.5", "t6": "2.2.6", "t7": "2.2.7"})
    state = gh.state("b")
    assert state == release.BranchState("revert", "2.2.6", "t6", ["2.2.6", "2.2.7", "2.2.5"])
    assert sum(r.startswith("contents/") for r in gh.reads) == 3, "each tree's version is read once"


def test_state_reads_every_page_of_history():
    history = [(f"c{i}", f"t{i}") for i in range(250)]
    gh = _HistoryGitHub(history, {f"t{i}": f"1.0.{i}" for i in range(250)})
    assert len(gh.state("b").published) == 250


def test_state_refuses_rather_than_reading_part_of_a_long_history(monkeypatch):
    monkeypatch.setattr(release, "MAX_HISTORY_COMMITS", 150)
    history = [(f"c{i}", f"t{i}") for i in range(250)]
    with pytest.raises(release.ReleaseError, match="more than 150 commits"):
        _HistoryGitHub(history, {f"t{i}": "1.0.0" for i in range(250)}).state("b")


def test_state_skips_commits_without_a_plugin_version():
    gh = _HistoryGitHub([("c2", "t2"), ("c1", "t1")], {"t2": None, "t1": "2.2.6"})
    assert gh.state("b") == release.BranchState("c2", None, "t2", ["2.2.6"])


# --------------------------------------------------------------------------------------------
# publish(): what is written, and what happens when a write goes wrong
# --------------------------------------------------------------------------------------------


class _FakeGitHub:
    """Stands in for the GitHub class: serves a fixed state and records every write in order.

    Shaped on the class's own methods (state, commit, call) and on the REST responses the script
    reads - a ref's ``object.sha`` and a created object's ``sha`` - per the Git refs and Git
    database API reference; nothing here is a GitHub behaviour the tests assert on.
    """

    def __init__(self, state, tree, *, verified=True, refuse_move=False, move_lands_on=None):
        self._state, self._tree, self._verified = state, tree, verified
        self._refuse_move, self._move_lands_on = refuse_move, move_lands_on
        self._parents: list[str] = []
        self.writes: list[tuple[str, str, dict]] = []

    def state(self, branch):
        return self._state

    def commit(self, sha):
        return {"tree": self._tree, "parents": self._parents, "verified": self._verified, "reason": "valid"}

    def ref(self, ref):
        raise AssertionError("publish must confirm refs from write responses, not reads")

    def call(self, method, path, body=None):
        body = body or {}
        self.writes.append((method, path, body))
        if path in ("git/blobs", "git/trees"):
            return 201, {"sha": "x"}
        if path == "git/commits":
            self._parents = body["parents"]
            return 201, {"sha": "new-commit"}
        if self._refuse_move:
            raise release.ReleaseError("PATCH git/refs failed with HTTP 422: Update is not a fast forward")
        return 200, {"object": {"sha": self._move_lands_on or body["sha"]}}


def _built(tmp_path) -> tuple[Path, str]:
    build_dir = tmp_path / "build"
    copy_plugin(build_dir / "claude-plugin")
    tree = release.git_tree_sha(release.read_folder(build_dir / "claude-plugin"))
    release.write_build_record(build_dir, _VERSION, "pypi", tree)
    return build_dir, tree


def _publish(monkeypatch, fake, build_dir, *extra):
    monkeypatch.setattr(release, "GitHub", lambda repo, token: fake)
    return release.main(["publish", "--version", _VERSION, "--build", str(build_dir), *extra])


def _ref_writes(fake):
    return [(m, p, b) for m, p, b in fake.writes if p.startswith("git/refs")]


def test_publish_adds_a_commit_on_the_head_and_fast_forwards(tmp_path, monkeypatch):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("old", "0.0.1", "t0"), tree)
    assert _publish(monkeypatch, fake, build_dir) == 0
    commit = next(b for _, p, b in fake.writes if p == "git/commits")
    assert commit["parents"] == ["old"]
    branch = f"git/refs/heads/{release.DEFAULT_BRANCH}"
    assert _ref_writes(fake) == [("PATCH", branch, {"sha": "new-commit", "force": False})]


def test_the_first_publish_creates_the_branch_from_a_parentless_commit(tmp_path, monkeypatch):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state(), tree)
    assert _publish(monkeypatch, fake, build_dir) == 0
    assert next(b for _, p, b in fake.writes if p == "git/commits")["parents"] == []
    ref = f"refs/heads/{release.DEFAULT_BRANCH}"
    assert _ref_writes(fake) == [("POST", "git/refs", {"ref": ref, "sha": "new-commit"})]


def test_an_unsigned_commit_is_never_published(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("old", "0.0.1", "t0"), tree, verified=False)
    assert _publish(monkeypatch, fake, build_dir) == 1
    assert not _ref_writes(fake)
    assert "not signed by GitHub" in capsys.readouterr().err


def test_a_branch_that_moved_since_it_was_read_is_left_alone(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("old", "0.0.1", "t0"), tree, refuse_move=True)
    assert _publish(monkeypatch, fake, build_dir) == 1
    assert len(_ref_writes(fake)) == 1, "one fast-forward attempt, never a forced retry"
    err = capsys.readouterr().err
    assert "changed after it was read" in err
    assert "Update is not a fast forward" in err


def test_a_move_reported_elsewhere_fails_the_run(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("old", "0.0.1", "t0"), tree, move_lands_on="somewhere-else")
    assert _publish(monkeypatch, fake, build_dir) == 1
    assert "reported it at somewhere-else" in capsys.readouterr().err


def test_rerunning_a_published_release_writes_nothing(tmp_path, monkeypatch):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("head", _VERSION, tree), tree)
    assert _publish(monkeypatch, fake, build_dir) == 0
    assert fake.writes == []


def test_a_dry_run_reports_a_refusal_without_failing_or_writing(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("newer", "99.0.0", "t9"), tree)
    assert _publish(monkeypatch, fake, build_dir, "--dry-run") == 0
    assert fake.writes == []
    assert "would be refused" in capsys.readouterr().out


def test_a_local_build_is_never_published(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    release.write_build_record(build_dir, _VERSION, "local", tree)
    fake = _FakeGitHub(_state(), tree)
    assert _publish(monkeypatch, fake, build_dir) == 1
    assert fake.writes == []
    assert "local wheel" in capsys.readouterr().err


def test_a_published_commit_with_another_tree_is_never_published(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("old", "0.0.1", "t0"), "some-other-tree")
    assert _publish(monkeypatch, fake, build_dir) == 1
    assert not _ref_writes(fake)
    assert "nothing was moved" in capsys.readouterr().err


def test_a_published_commit_with_other_parents_is_never_published(tmp_path, monkeypatch, capsys):
    build_dir, tree = _built(tmp_path)
    fake = _FakeGitHub(_state("old", "0.0.1", "t0"), tree)
    fake.commit = lambda sha: {"tree": tree, "parents": ["elsewhere"], "verified": True, "reason": "valid"}
    assert _publish(monkeypatch, fake, build_dir) == 1
    assert not _ref_writes(fake)
    assert "parents ['elsewhere']" in capsys.readouterr().err


# --------------------------------------------------------------------------------------------
# pypi_release_files(): PyPI must serve exactly what was uploaded
# --------------------------------------------------------------------------------------------


def _fake_pypi(monkeypatch, files: dict[str, bytes], digests: dict[str, str] | None = None):
    """Serve a release's JSON and its files, shaped on PyPI's JSON API (`urls[].filename`,
    `packagetype`, `digests.sha256`, `url`); digests default to the files' real ones."""
    import hashlib

    urls = [
        {
            "filename": name,
            "packagetype": "sdist" if name.endswith(".tar.gz") else "bdist_wheel",
            "digests": {"sha256": (digests or {}).get(name, hashlib.sha256(data).hexdigest())},
            "url": f"https://files.invalid/{name}",
        }
        for name, data in files.items()
    ]

    def http(method, url, *, token=None, body=None, raw=False):
        if url.startswith("https://pypi.org/pypi/"):
            return 200, {"urls": urls}
        return 200, files[url.rsplit("/", 1)[1]]

    monkeypatch.setattr(release, "http", http)


_FILES = {"pkg-1.0-py3-none-any.whl": b"wheel", "pkg-1.0.tar.gz": b"sdist"}


def test_pypi_files_matching_this_runs_build_pass(tmp_path, monkeypatch):
    _fake_pypi(monkeypatch, _FILES)
    built = tmp_path / "built"
    built.mkdir()
    for name, data in _FILES.items():
        (built / name).write_bytes(data)
    (tmp_path / "dl").mkdir()
    assert len(release.pypi_release_files("1.0", tmp_path / "dl", built)) == 2


def test_a_pypi_file_differing_from_this_runs_build_is_refused(tmp_path, monkeypatch):
    _fake_pypi(monkeypatch, _FILES)
    built = tmp_path / "built"
    built.mkdir()
    (built / "pkg-1.0-py3-none-any.whl").write_bytes(b"another wheel")
    (built / "pkg-1.0.tar.gz").write_bytes(b"sdist")
    (tmp_path / "dl").mkdir()
    with pytest.raises(release.ReleaseError, match="differs from the file this run's pypi job built"):
        release.pypi_release_files("1.0", tmp_path / "dl", built)


def test_a_pypi_file_this_run_did_not_build_is_refused(tmp_path, monkeypatch):
    _fake_pypi(monkeypatch, _FILES)
    built = tmp_path / "built"
    built.mkdir()
    (built / "pkg-1.0-py3-none-any.whl").write_bytes(b"wheel")
    (tmp_path / "dl").mkdir()
    with pytest.raises(release.ReleaseError, match="which the release job did not build"):
        release.pypi_release_files("1.0", tmp_path / "dl", built)


def test_a_download_not_matching_pypis_own_digest_is_refused(tmp_path, monkeypatch):
    _fake_pypi(monkeypatch, _FILES, digests={"pkg-1.0.tar.gz": "0" * 64})
    (tmp_path / "dl").mkdir()
    with pytest.raises(release.ReleaseError, match="does not match PyPI's own sha256"):
        release.pypi_release_files("1.0", tmp_path / "dl", None)


def test_a_rerun_checks_pypis_digests_without_a_build_to_compare(tmp_path, monkeypatch):
    _fake_pypi(monkeypatch, _FILES)
    (tmp_path / "dl").mkdir()
    assert len(release.pypi_release_files("1.0", tmp_path / "dl", None)) == 2


# --------------------------------------------------------------------------------------------
# wait_for_pypi(): PyPI's JSON API must serve the release and uv must resolve it before anything reads it
# --------------------------------------------------------------------------------------------

# Shapes recorded from pypi.org for docker-mcp-server 2.2.8 on 2026-10-22: the JSON API's
# `urls[].filename`/`digests.sha256`, and the CDN headers it carries.
_WHL, _SDIST = "docker_mcp_server-1.0-py3-none-any.whl", "docker_mcp_server-1.0.tar.gz"
_DIGESTS = {_WHL: "a" * 64, _SDIST: "b" * 64}
_CDN = {"x-served-by": "cache-iad-1-IAD, cache-lcy-2-LCY", "x-cache": "MISS, HIT", "x-pypi-last-serial": "42"}
_MISSING = (404, b"", dict(_CDN))
# uv 0.11.21's own wording, captured from `uv pip compile --no-deps` against pypi.org on 2026-10-26.
_RESOLVED = (True, "uv resolves docker-mcp-server==1.0: docker-mcp-server==1.0 Resolved 1 package in 254ms")
_UNRESOLVED = (
    False,
    "uv does not resolve docker-mcp-server==1.0: 'uv pip compile ...' exited 1: error: No solution found when "
    "resolving dependencies cause: Because there is no version of docker-mcp-server==1.0 and you require "
    "docker-mcp-server==1.0, we can conclude that your requirements are unsatisfiable.",
)


def _api(files=_DIGESTS):
    urls = [{"filename": n, "digests": {"sha256": d}} for n, d in files.items()]
    return 200, json.dumps({"urls": urls}).encode(), dict(_CDN)


def _serve(monkeypatch, api_answers, uv_answers):
    """Answer each JSON API read and each uv check with the next scripted answer; the last one
    repeats.  An exception in the script is raised, as the real call would raise it."""
    answers = {"api": list(api_answers), "uv": list(uv_answers)}
    sleeps = []
    clock = [0.0]

    def next_answer(kind):
        queue = answers[kind]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def fetch(method, url, *, headers, data=None):
        assert url.startswith("https://pypi.org/pypi/"), url
        return next_answer("api")

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(release, "_fetch_once", fetch)
    monkeypatch.setattr(release, "uv_resolves", lambda version, cache=None: next_answer("uv"))
    monkeypatch.setattr(release.time, "sleep", sleep)
    monkeypatch.setattr(release.time, "monotonic", lambda: clock[0])
    return sleeps


def test_a_release_pypi_serves_and_uv_resolves_returns_at_once(monkeypatch, capsys):
    sleeps = _serve(monkeypatch, [_api()], [_RESOLVED])
    assert release.wait_for_pypi("1.0", dict(_DIGESTS)) == _DIGESTS
    assert sleeps == []
    assert "and uv resolves it (attempt 1)" in capsys.readouterr().out


def test_uv_not_resolving_the_release_is_waited_out_and_each_attempt_logged(monkeypatch, capsys):
    """The JSON API serves the release while the copy of the index uv is served does not list it yet."""
    sleeps = _serve(monkeypatch, [_api()], [_UNRESOLVED, _UNRESOLVED, _RESOLVED])
    assert release.wait_for_pypi("1.0", None, interval=10) == _DIGESTS
    assert sleeps == [10, 10]
    out = capsys.readouterr().out
    assert "attempt 1: PyPI does not serve 1.0 on its JSON API and to uv yet" in out
    assert "there is no version of docker-mcp-server==1.0" in out
    assert "x-served-by=cache-iad-1-IAD, cache-lcy-2-LCY; x-cache=MISS, HIT; x-pypi-last-serial=42" in out
    assert "and uv resolves it (attempt 3)" in out


def test_uv_resolving_while_the_json_api_lacks_the_release_is_waited_out(monkeypatch):
    sleeps = _serve(monkeypatch, [_MISSING, _api({_WHL: _DIGESTS[_WHL]}), _api()], [_RESOLVED])
    assert release.wait_for_pypi("1.0", None, interval=5) == _DIGESTS
    assert sleeps == [5, 5]


def test_a_transient_json_api_failure_is_waited_out_and_its_error_kept(monkeypatch, capsys):
    error = release._TransientHTTPError(
        "GET https://pypi.org/pypi/docker-mcp-server/1.0/json failed with HTTP 503: busy"
    )
    _serve(monkeypatch, [error, _api()], [_RESOLVED])
    assert release.wait_for_pypi("1.0", None, interval=1) == _DIGESTS
    assert "JSON API: GET https://pypi.org/pypi/docker-mcp-server/1.0/json failed with HTTP 503: busy" in (
        capsys.readouterr().out
    )


def test_a_failure_waiting_cannot_fix_fails_at_once(monkeypatch):
    error = release.ReleaseError("GET https://pypi.org/pypi/docker-mcp-server/1.0/json failed with HTTP 403: no")
    sleeps = _serve(monkeypatch, [error], [_RESOLVED])
    with pytest.raises(release.ReleaseError, match="HTTP 403"):
        release.wait_for_pypi("1.0", None)
    assert sleeps == []


def test_the_json_api_read_goes_through_the_same_transport_checks_as_http(monkeypatch):
    """A body cut short is caught by the transport's Content-Length check, as a GitHub one is, and
    waited out rather than parsed."""

    class Cut:
        status, headers = 200, {"Content-Length": "100", "Content-Type": "application/json"}

        def read(self, _limit):
            return b'{"urls"'

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(release.urllib.request, "urlopen", lambda request, timeout: Cut())
    view = release.read_json_api("1.0")
    assert view.files is None
    assert "body cut short: 7 of 100 bytes" in view.summary


def test_a_json_api_body_that_is_not_json_is_a_release_error(monkeypatch):
    _serve(monkeypatch, [(200, b"<html>", dict(_CDN))], [_RESOLVED])
    with pytest.raises(release.ReleaseError, match="not JSON"):
        release.wait_for_pypi("1.0", None)


def test_giving_up_says_what_the_json_api_and_uv_last_said(monkeypatch):
    _serve(monkeypatch, [_MISSING], [_UNRESOLVED])
    with pytest.raises(release.ReleaseError) as caught:
        release.wait_for_pypi("1.0", None, timeout=30, interval=10)
    message = str(caught.value)
    assert "did not serve docker-mcp-server 1.0 on its JSON API and to uv within 30s (4 attempts)" in message
    assert "JSON API https://pypi.org/pypi/docker-mcp-server/1.0/json: HTTP 404 [x-served-by=" in message
    assert "there is no version of docker-mcp-server==1.0" in message


def test_pypi_serving_other_files_than_were_uploaded_fails_at_once(monkeypatch):
    sleeps = _serve(monkeypatch, [_api()], [_UNRESOLVED])
    with pytest.raises(release.ReleaseError, match="PyPI is not serving what was uploaded"):
        release.wait_for_pypi("1.0", {**_DIGESTS, _WHL: "e" * 64})
    assert sleeps == []


def test_the_upload_is_read_from_the_build_output_and_must_be_complete(tmp_path):
    (tmp_path / _WHL).write_bytes(b"wheel")
    (tmp_path / "docker_mcp_server-0.9.tar.gz").write_bytes(b"old")
    (tmp_path / ".gitignore").write_text("*")
    with pytest.raises(release.ReleaseError, match=r"lacks a wheel or an sdist .* \['docker_mcp_server-1.0-py3"):
        release.dist_digests(tmp_path, "1.0")
    (tmp_path / _SDIST).write_bytes(b"sdist")
    assert set(release.dist_digests(tmp_path, "1.0")) == {_WHL, _SDIST}


# --------------------------------------------------------------------------------------------
# uv_resolves(): the index check is uv's own request, from an empty cache every time
# --------------------------------------------------------------------------------------------


@pytest.fixture
def uv_calls(monkeypatch):
    """Record each uv command and its environment, answering with the scripted output or error."""
    calls: list[tuple[list[str], dict[str, str]]] = []
    script: list = []

    def run(argv, *, timeout, env=None, cwd=None):
        calls.append((argv, env or {}))
        answer = script.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(release, "run", run)
    monkeypatch.setattr(release.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    return calls, script


def test_uv_resolves_asks_uv_for_exactly_the_release_from_pypi(uv_calls):
    calls, script = uv_calls
    script.append("docker-mcp-server==1.0\nResolved 1 package in 254ms\n")
    resolved, note = release.uv_resolves("1.0")
    assert resolved is True
    assert "uv resolves docker-mcp-server==1.0" in note
    [(argv, _)] = calls
    assert argv[:3] == ["uv", "pip", "compile"]
    assert "--no-deps" in argv
    assert argv[argv.index("--default-index") + 1] == release.PYPI_INDEX


def test_uv_resolves_starts_from_an_empty_cache_every_time(uv_calls, tmp_path):
    """A copy of the index uv cached on an earlier attempt must never answer for a later one."""
    calls, script = uv_calls
    script.extend(["docker-mcp-server==1.0\n", "docker-mcp-server==1.0\n"])
    release.uv_resolves("1.0")
    release.uv_resolves("1.0")
    caches = [env["UV_CACHE_DIR"] for _, env in calls]
    assert caches[0] != caches[1]
    assert not any(Path(c).exists() for c in caches), "each attempt's cache must be gone afterwards"
    assert all(env["UV_NO_CONFIG"] == "1" for _, env in calls)


def test_the_wait_leaves_only_the_successful_attempts_cache(tmp_path, monkeypatch):
    """The caller's next uv command must read the index copy that passed, never an earlier one."""
    cache = tmp_path / "cache"
    api = [_MISSING, _api(), _api()]
    monkeypatch.setattr(release, "_fetch_once", lambda *a, **kw: api.pop(0))
    monkeypatch.setattr(release.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(release.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    attempts = []

    def run(argv, *, env: dict[str, str], **kw):
        used = Path(env["UV_CACHE_DIR"])
        assert used == cache
        assert not used.exists(), "an attempt started with an earlier attempt's cache"
        used.mkdir()
        attempts.append(len(attempts) + 1)
        (used / f"attempt-{attempts[-1]}").touch()
        if attempts[-1] == 2:
            raise release.ReleaseError("there is no version of docker-mcp-server==1.0")
        return "docker-mcp-server==1.0\n"

    monkeypatch.setattr(release, "run", run)
    # Attempt 1: uv resolves but the JSON API lacks the release.  Attempt 2: the reverse.
    assert release.wait_for_pypi("1.0", None, cache=cache) == _DIGESTS
    assert [p.name for p in cache.iterdir()] == ["attempt-3"]


def test_uvs_cache_log_is_dropped_from_a_successful_commands_output():
    # Lines captured from uv 0.11.21's `uv lock` with UV_CACHE_LOG set.
    output = (
        "Using CPython 3.14.8\n"
        "DEBUG Found fresh response for: https://pypi.org/simple/docker-mcp-server/\n"
        "Resolved 44 packages in 943ms\n"
    )
    assert release.without_debug(output) == "Using CPython 3.14.8\nResolved 44 packages in 943ms"


def test_uv_failing_to_resolve_is_returned_with_uvs_own_words(uv_calls):
    calls, script = uv_calls
    script.append(
        release.ReleaseError("'uv pip compile' exited 1:\nBecause there is no version of docker-mcp-server==1.0")
    )
    resolved, note = release.uv_resolves("1.0")
    assert resolved is False
    assert "there is no version of docker-mcp-server==1.0" in note


def test_uv_resolving_some_other_version_does_not_count(uv_calls):
    calls, script = uv_calls
    script.append("docker-mcp-server==1.0.1\n")
    assert release.uv_resolves("1.0")[0] is False


def test_a_missing_uv_fails_at_once(monkeypatch):
    monkeypatch.setattr(release.shutil, "which", lambda name, path=None: None)
    with pytest.raises(release.ReleaseError, match="'uv' is not on PATH"):
        release.uv_resolves("1.0")


class _Stop(Exception):
    """Raised by a stub to end a command once the step under test has been reached."""


def _record_waits(monkeypatch, events: list[str]):
    def wait(version, expect, **_):
        events.append("wait")
        raise _Stop

    monkeypatch.setattr(release, "wait_for_pypi", wait)


def _build_args(tmp_path: Path) -> argparse.Namespace:
    # build() copies the source's plugin folder whole, so hand it the files git would commit rather
    # than the working tree, which may hold a developer's git-ignored files.
    source_root = tmp_path / "source"
    copy_plugin(source_root / "claude-plugin")
    shutil.copy2(_ROOT / "pyproject.toml", source_root / "pyproject.toml")
    return argparse.Namespace(
        version=_VERSION, out=str(tmp_path / "out"), source_root=str(source_root), source="pypi", expect_dist=None
    )


def test_build_waits_for_pypi_before_reading_it(tmp_path, monkeypatch):
    events: list[str] = []
    _record_waits(monkeypatch, events)
    monkeypatch.setattr(release, "pypi_release_files", lambda *a: events.append("read PyPI"))
    monkeypatch.setattr(release, "run", lambda argv, **kw: events.append(" ".join(argv[:2])))
    with pytest.raises(_Stop):
        release.build(_build_args(tmp_path))
    assert events == ["wait"], "the wait must come before PyPI's files are read and before `uv lock`"


def test_build_locks_with_the_cache_the_wait_left(tmp_path, monkeypatch):
    """`uv lock` asking PyPI again could be served an older index than the one the wait saw."""
    waited: list[Path] = []
    monkeypatch.setattr(release, "wait_for_pypi", lambda version, expect, *, cache: waited.append(cache))
    monkeypatch.setattr(release, "pypi_release_files", lambda *a: set())

    def run(argv, *, env: dict[str, str], **kw):
        assert argv[:2] == ["uv", "lock"]
        assert [Path(env["UV_CACHE_DIR"])] == waited
        assert env["RUST_LOG"] == release.UV_CACHE_LOG["RUST_LOG"]
        raise _Stop

    monkeypatch.setattr(release, "run", run)
    with pytest.raises(_Stop):
        release.build(_build_args(tmp_path))


def _build_dir(tmp_path: Path, source: str) -> Path:
    build = tmp_path / "build"
    copy_plugin(build / "claude-plugin")
    release.write_build_record(build, _VERSION, source, "tree")
    return build


@pytest.mark.parametrize(("source", "expected"), [("pypi", ["uv sync", "wait"]), ("local", ["uv sync", "--version"])])
def test_smoke_waits_for_pypi_before_the_manifest_install_only_for_a_pypi_build(
    tmp_path, monkeypatch, source, expected
):
    """Install 1 fetches by the lock's URLs; install 2 resolves through the index, so only it waits,
    and a rehearsal's local wheels never touch PyPI at all."""
    events: list[str] = []
    _record_waits(monkeypatch, events)

    def run(argv, **kw):
        if "--version" in argv:
            events.append("--version")
            raise _Stop
        events.append(" ".join(argv[:2]))
        return ""

    monkeypatch.setattr(release, "run", run)
    args = argparse.Namespace(build=str(_build_dir(tmp_path, source)), docker=False)
    with pytest.raises(_Stop):
        release.smoke(args)
    assert events == expected


def test_smoke_runs_the_manifest_install_with_the_cache_the_wait_left(tmp_path, monkeypatch):
    waited: list[Path] = []
    sync_caches: list[Path] = []
    monkeypatch.setattr(release, "wait_for_pypi", lambda version, expect, *, cache: waited.append(cache))

    def run(argv, *, env: dict[str, str], **kw):
        cache = Path(env["UV_CACHE_DIR"])
        if argv[:2] == ["uv", "sync"]:
            sync_caches.append(cache)
        elif argv[0] == "uvx":
            assert [cache] == waited
            assert env["RUST_LOG"] == release.UV_CACHE_LOG["RUST_LOG"]
            raise _Stop
        return _VERSION

    monkeypatch.setattr(release, "run", run)
    with pytest.raises(_Stop):
        release.smoke(argparse.Namespace(build=str(_build_dir(tmp_path, "pypi")), docker=False))
    assert sync_caches != waited, "the wait empties its cache, so it must not be given the first install's"


def test_the_pypi_job_waits_after_publishing_and_verify_checks_too():
    """The order is the point: the pypi job is only done once PyPI serves what it uploaded."""
    pypi = _job("publish.yaml", "pypi")
    assert pypi.index("wait-pypi") > pypi.index("pypa/gh-action-pypi-publish")
    assert "--expect-dist dist" in pypi
    assert "wait-pypi" in _job("publish.yaml", "verify")


# --------------------------------------------------------------------------------------------
# The rehearsal must run with the release jobs' tools
# --------------------------------------------------------------------------------------------


def _job(workflow: str, job: str) -> str:
    text = (_ROOT / ".github" / "workflows" / workflow).read_text()
    start = text.index(f"\n  {job}:\n")
    following = re.search(r"\n  [a-z][a-z0-9-]*:\n", text[start + 1 :])
    return text[start : start + 1 + following.start()] if following else text[start:]


def _pins(block: str) -> set[tuple[str, str]]:
    # In these jobs only setup-uv takes a bare `version:` (setup-python's is `python-version:`).
    uv = {("uv", v) for v in re.findall(r'^\s+version: "([^"]+)"', block, flags=re.MULTILINE)}
    claude = {("claude-code", v) for v in re.findall(r"@anthropic-ai/claude-code@(\S+)", block)}
    return uv | claude


def test_the_rehearsal_pins_the_release_jobs_uv_and_claude_code():
    """The rehearsal exists to fail where the release would; a lock or a validate run by another
    uv or Claude Code version would not show that."""
    release_pins = _pins(_job("publish.yaml", "claude-plugin-build") + _job("publish.yaml", "claude-plugin-smoke"))
    rehearsal_pins = _pins(
        _job("premerge.yaml", "claude-plugin-rehearsal-build") + _job("premerge.yaml", "claude-plugin-rehearsal-smoke")
    )
    assert {kind for kind, _ in release_pins} == {"uv", "claude-code"}, release_pins
    assert len({v for kind, v in release_pins if kind == "uv"}) == 1, f"the release jobs pin uv twice: {release_pins}"
    assert rehearsal_pins == release_pins


def test_verify_checks_pypi_with_the_uv_the_plugin_jobs_install_with():
    """Asking uv only shows what uv will be served while it is the same uv; a version that sends
    other request headers can be given another copy of the index."""
    release_uv = {v for kind, v in _pins(_job("publish.yaml", "claude-plugin-smoke")) if kind == "uv"}
    verify_uv = {v for kind, v in _pins(_job("publish.yaml", "verify")) if kind == "uv"}
    assert verify_uv == release_uv


# --------------------------------------------------------------------------------------------
# http(): a transient failure on a read is retried; a write never is
# --------------------------------------------------------------------------------------------


class _Response:
    def __init__(self, body: bytes, status: int = 200, content_length: int | None = None):
        self._body, self.status = body, status
        self.headers = {} if content_length is None else {"Content-Length": str(content_length)}

    def read(self, _limit: int) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _http_error(code: int) -> urllib.error.HTTPError:
    body = io.BytesIO(b"server said no")
    return urllib.error.HTTPError("https://api.github.com/x", code, "error", {}, body)  # type: ignore[arg-type]


@pytest.fixture
def urlopen(monkeypatch):
    """Replace the network with a scripted sequence of outcomes, and record the sleeps between them."""
    script: list = []
    calls: list[str] = []
    sleeps: list[float] = []

    def fake(request, timeout):
        calls.append(request.get_method())
        outcome = script.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(release.urllib.request, "urlopen", fake)
    monkeypatch.setattr(release.time, "sleep", sleeps.append)
    return script, calls, sleeps


def test_a_get_that_meets_a_server_error_is_retried_and_succeeds(urlopen, capsys):
    script, calls, sleeps = urlopen
    script.extend([_http_error(500), urllib.error.URLError("connection reset"), _Response(b'{"ok": true}')])
    assert release.http("GET", "https://api.github.com/x") == (200, {"ok": True})
    assert calls == ["GET", "GET", "GET"]
    assert sleeps == [release.HTTP_RETRY_DELAY, 2 * release.HTTP_RETRY_DELAY]
    logged = capsys.readouterr().out
    assert "HTTP 500" in logged and "retrying" in logged, "a tolerated failure must be logged"


def test_a_get_that_keeps_failing_gives_up_with_the_last_error(urlopen):
    script, calls, _ = urlopen
    script.extend(_http_error(503) for _ in range(release.HTTP_GET_ATTEMPTS))
    with pytest.raises(release.ReleaseError, match=r"HTTP 503: server said no \(attempt 3 of 3\)") as raised:
        release.http("GET", "https://api.github.com/x")
    assert isinstance(raised.value.__cause__, urllib.error.HTTPError)
    assert len(calls) == release.HTTP_GET_ATTEMPTS


@pytest.mark.parametrize(
    "dropped",
    [
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        http.client.IncompleteRead(b"partial", 100),
        ConnectionResetError(54, "Connection reset by peer"),
    ],
    ids=["remote-disconnected", "incomplete-read", "reset-mid-read"],
)
def test_a_get_whose_connection_drops_after_sending_is_retried(urlopen, dropped):
    """urllib wraps only errors raised while sending; these arrive as themselves, not as URLError."""
    script, calls, _ = urlopen
    script.extend([dropped, _Response(b"{}")])
    assert release.http("GET", "https://api.github.com/x") == (200, {})
    assert len(calls) == 2


def test_a_dropped_connection_that_persists_ends_as_a_release_error(urlopen):
    script, _, _ = urlopen
    script.extend(http.client.RemoteDisconnected("closed") for _ in range(release.HTTP_GET_ATTEMPTS))
    with pytest.raises(release.ReleaseError, match=r"RemoteDisconnected: closed \(attempt 3 of 3\)") as raised:
        release.http("GET", "https://api.github.com/x")
    assert isinstance(raised.value.__cause__, http.client.RemoteDisconnected)


def test_a_get_timeout_is_retried(urlopen):
    script, calls, _ = urlopen
    script.extend([TimeoutError("read timed out"), _Response(b"[]")])
    assert release.http("GET", "https://api.github.com/x") == (200, [])
    assert len(calls) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 422])
def test_a_client_error_is_not_retried(urlopen, code):
    script, calls, _ = urlopen
    script.append(_http_error(code))
    with pytest.raises(release.ReleaseError, match=f"HTTP {code}"):
        release.http("GET", "https://api.github.com/x")
    assert len(calls) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_write_is_never_retried_because_it_may_already_have_happened(urlopen, method):
    script, calls, sleeps = urlopen
    script.append(_http_error(502))
    with pytest.raises(release.ReleaseError, match=r"HTTP 502: server said no \(attempt 1 of 1\)"):
        release.http(method, "https://api.github.com/x", body={"sha": "abc"})
    assert calls == [method]
    assert sleeps == []


def test_a_body_shorter_than_its_content_length_is_retried(urlopen):
    """A sized read returns a truncated body without raising; the declared length is what shows it."""
    script, calls, _ = urlopen
    script.extend([_Response(b'{"a', content_length=100), _Response(b"{}", content_length=2)])
    assert release.http("GET", "https://api.github.com/x") == (200, {})
    assert len(calls) == 2


def test_a_body_that_is_not_json_is_a_release_error(urlopen):
    script, _, _ = urlopen
    script.append(_Response(b"<html>oops</html>"))
    with pytest.raises(release.ReleaseError, match="not JSON"):
        release.http("GET", "https://api.github.com/x")
