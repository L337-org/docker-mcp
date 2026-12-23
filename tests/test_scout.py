import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from docker.errors import ImageNotFound

from docker_mcp._json_text import compact_json
from docker_mcp.backend import _results
from docker_mcp.backend._cli import CliResult
from docker_mcp.backend._results import OUTPUT_PATH, PAGE_BUDGET_CHARS, FileCapture
from docker_mcp.backend.scout import (
    _cve_items,
    _purl_name,
    _sbom_contents,
    scout_compare,
    scout_cves,
    scout_quickview,
    scout_recommendations,
    scout_sbom,
)
from docker_mcp.exceptions import RemoteFailureError, ToolInputError


@pytest.fixture(autouse=True)
def _stub_plugin_check():  # pyright: ignore[reportUnusedFunction]
    with patch("docker_mcp.backend.scout.require_plugin"):
        yield
    _results.RESULTS.clear()


def _ok(stdout: str = "", stderr: str = "") -> CliResult:
    return CliResult(returncode=0, stdout=stdout, stderr=stderr, truncated=False)


def _report(document) -> FileCapture:
    return FileCapture(result=_ok(), content=json.dumps(document).encode())


def _reports(*documents):
    """Patch `run_docker_to_file` to return these reports in turn; the mock records each argv."""
    return patch("docker_mcp.backend.scout.run_docker_to_file", side_effect=[_report(d) for d in documents])


# ---------- fixtures: trimmed from real Scout v1.28.0 output ----------

_DIFF_IDS = ["sha256:base", "sha256:apt", "sha256:node"]


def _artifact(name, type_="deb", licenses=("MIT",), diff_id="sha256:base", files=()):
    return {
        "type": type_,
        "name": name,
        "version": "1.0",
        "purl": f"pkg:{type_}/debian/{name}@1.0",
        "licenses": list(licenses),
        "locations": [{"path": f"/usr/share/doc/{name}/copyright", "diff_id": diff_id}],
        "files": [{"path": path, "diff_id": diff_id} for path in files],
    }


def _sbom(artifacts=None, provenance=True):
    source = {
        "type": "image",
        "image": {
            "name": "node",
            "digest": "sha256:abc",
            "tags": ["22"],
            "config": {"rootfs": {"diff_ids": _DIFF_IDS}, "config": {"Env": ["PATH=/usr/bin"]}},
            "distro": {"os_name": "debian", "os_version": "12"},
            "platform": {"os": "linux", "architecture": "amd64"},
        },
    }
    if provenance:
        source["provenance"] = {
            "source_map": {
                "instructions": [
                    {"digests": ["sha256:x"], "path": "Dockerfile"},
                    {
                        "diff_ids": ["sha256:node"],
                        "instruction": "RUN",
                        "path": "22/bookworm/Dockerfile",
                        "start_line": 8,
                        "end_line": 45,
                    },
                ]
            }
        }
    if artifacts is None:
        artifacts = [
            _artifact("openssl", licenses=["Apache-2.0"], files=["/usr/lib/libssl.so.3"]),
            _artifact("readline", licenses=["GPL-3.0-only"]),
            _artifact("npm", type_="npm", licenses=["Artistic-2.0"], diff_id="sha256:node"),
        ]
    return {"source": source, "attestations": None, "artifacts": artifacts, "descriptor": {"version": "1.28.0"}}


def _rule(cve, severity, score, purls, fixed="not fixed"):
    return {
        "id": cve,
        "properties": {
            "cvssV3_severity": severity.upper(),
            "security-severity": str(score),
            "purls": purls,
            "fixed_version": fixed,
        },
    }


def _result(index, cve, severity, purl, fixed="not fixed", score=None):
    lines = [f"Vulnerability   :{cve}", f"Severity        :{severity.upper()}", f"Package         :{purl}"]
    lines.append(f"Fixed version   :{fixed}")
    if score is not None:
        lines.append(f"CVSS Score      :{score}")
    return {"ruleId": cve, "ruleIndex": index, "message": {"text": "\n".join(f"{line}   " for line in lines)}}


def _sarif():
    rules = [
        _rule("CVE-1", "low", 3.1, ["pkg:deb/debian/tiff@4.5"]),
        _rule("CVE-2", "critical", 9.8, ["pkg:deb/debian/openssl@3.0"], fixed="3.1"),
        # One rule naming two packages: only the message says which a result is about.
        _rule("CVE-3", "high", 7.7, ["pkg:npm/pacote@19.0.2", "pkg:npm/pacote@20.0.1"], fixed="21.5.1"),
    ]
    results = [
        _result(0, "CVE-1", "low", "pkg:deb/debian/tiff@4.5"),
        _result(1, "CVE-2", "critical", "pkg:deb/debian/openssl@3.0", fixed="3.1"),
        _result(2, "CVE-3", "high", "pkg:npm/pacote@19.0.2", fixed="21.5.1", score=7.7),
        _result(2, "CVE-3", "high", "pkg:npm/pacote@20.0.1", fixed="21.5.1", score=7.7),
    ]
    return {
        "version": "2.1.0",
        "runs": [{"tool": {"driver": {"name": "docker scout", "rules": rules}}, "results": results}],
    }


def _side(name, critical, total):
    return {
        "name": name,
        "digest": f"sha256:{name}",
        "platform": "linux/amd64",
        "size": 1,
        "packages": 2,
        "vulnerabilities": {"critical": critical, "high": 0, "medium": 0, "low": 0, "unspecified": 0, "total": total},
        "base_image": {"name": "debian:12-slim"},
    }


def _comparison(package_changes=None):
    if package_changes is None:
        package_changes = [
            {
                "change": "upgraded",
                "name": "openssl",
                "type": "deb",
                "from_version": "2.9",
                "to_version": "3.0",
                "vulnerabilities": [
                    {"change": "added", "id": "CVE-2", "severity": "CRITICAL"},
                    {"change": "removed", "id": "CVE-9", "severity": "HIGH"},
                ],
            },
            {"change": "added", "name": "tiff", "type": "deb", "to_version": "4.5"},
        ]
    return {
        "from": _side("app:v1", 0, 1),
        "to": _side("app:v2", 1, 2),
        "env_changes": [{"change": "changed", "key": "VERSION", "from_value": "1", "to_value": "2"}],
        "package_changes": package_changes,
        "policies": [
            {"name": "Default non-root user", "change": "No Change", "delta": ""},
            {"name": "No fixable critical or high vulnerabilities", "change": "Worsened", "delta": "+1"},
        ],
    }


def _images(**configs):
    client = MagicMock()

    def get(name):
        if name not in configs:
            raise ImageNotFound(f"No such image: {name}")
        return SimpleNamespace(attrs={"Config": configs[name]})

    client.images.get.side_effect = get
    return patch("docker_mcp.backend.scout._get_client", return_value=client)


# ---------- shared ----------


@pytest.mark.parametrize(
    ("purl", "name"),
    [
        ("pkg:deb/debian/openssl@3.0?os_name=debian", "openssl"),
        ("pkg:npm/%40babel/core@7.0.0", "core"),
        ("pkg:generic/node", "node"),
        ("pkg:golang/example.com/mod@v1.2.3#sub/path", "mod"),
        (None, None),
    ],
)
def test_purl_name(purl, name):
    assert _purl_name(purl) == name


@pytest.mark.parametrize(
    "call", [lambda: scout_sbom("a"), lambda: scout_cves("a"), lambda: scout_compare("a", to_latest=True)]
)
def test_a_failed_scout_run_raises_with_its_stderr(call):
    failed = FileCapture(result=CliResult(1, "", "Log in with your Docker ID", False), content=None)
    with (
        patch("docker_mcp.backend.scout.run_docker_to_file", return_value=failed),
        pytest.raises(RemoteFailureError, match="Log in with your Docker ID"),
    ):
        call()


def test_a_report_that_is_not_json_raises():
    capture = FileCapture(result=_ok(), content=b"{cut off")
    with (
        patch("docker_mcp.backend.scout.run_docker_to_file", return_value=capture),
        pytest.raises(RemoteFailureError, match="not valid JSON"),
    ):
        scout_sbom("a")


def test_a_run_that_wrote_no_report_raises():
    capture = FileCapture(result=_ok(stderr="odd"), content=None)
    with (
        patch("docker_mcp.backend.scout.run_docker_to_file", return_value=capture),
        pytest.raises(RemoteFailureError, match="wrote no report"),
    ):
        scout_cves("a")


@pytest.mark.parametrize(
    "call",
    [
        lambda: scout_sbom("a", cursor="k.1"),
        lambda: scout_cves("a", cursor="k.1"),
        lambda: scout_compare("a", to_latest=True, cursor="k.1"),
    ],
)
def test_a_cursor_needs_verbose(call):
    with pytest.raises(ToolInputError, match="verbose=True"):
        call()


def test_a_cursor_pages_without_running_scout_again():
    artifacts = [_artifact(f"package-{index}", licenses=["MIT"] * 20) for index in range(400)]
    with _reports(_sbom(artifacts)) as run:
        page = scout_sbom("node:22", verbose=True)
        collected = list(page["items"])
        while page["next_cursor"]:
            assert len(compact_json(page)) <= PAGE_BUDGET_CHARS
            page = scout_sbom("node:22", verbose=True, cursor=page["next_cursor"])
            collected.extend(page["items"])
    assert run.call_count == 1
    assert [item["name"] for item in collected] == [f"package-{index}" for index in range(400)]


def test_a_cursor_from_one_image_is_refused_for_another():
    artifacts = [_artifact(f"package-{index}", licenses=["MIT"] * 20) for index in range(400)]
    with _reports(_sbom(artifacts)):
        page = scout_sbom("node:22", verbose=True)
    with pytest.raises(ToolInputError, match="different arguments"):
        scout_sbom("node:20", verbose=True, cursor=page["next_cursor"])


# ---------- scout_sbom ----------


def test_scout_sbom_has_scout_write_its_own_json_to_a_file():
    with _reports(_sbom()) as run, patch("docker_mcp.backend.scout.should_remote_exec", return_value=False):
        scout_sbom("node:22", platform="linux/arm64", host="prod")
    args = run.call_args.args[0]
    assert args[:4] == ["scout", "sbom", "--format", "json"]
    assert args[args.index("-o") + 1] == OUTPUT_PATH
    assert args[args.index("--platform") + 1] == "linux/arm64"
    assert args[-1] == "node:22"
    assert run.call_args.kwargs == {"timeout": 300.0, "host": "prod", "plugin": "scout"}


def test_scout_sbom_summarises_by_default():
    with _reports(_sbom()):
        result = scout_sbom("node:22")
    assert result == {
        "image": "node",
        "tags": ["22"],
        "digest": "sha256:abc",
        "platform": "linux/amd64",
        "distro": "debian 12",
        "packages": 3,
        "by_type": {"deb": 2, "npm": 1},
    }


def test_scout_sbom_verbose_lists_compact_packages_with_their_layers():
    with _reports(_sbom()):
        result = scout_sbom("node:22", verbose=True)
    assert result["layers"] == [
        {"layer": 2, "instruction": "RUN", "dockerfile": "22/bookworm/Dockerfile", "lines": "8-45"}
    ]
    assert result["items"][2] == {
        "name": "npm",
        "version": "1.0",
        "type": "npm",
        "purl": "pkg:npm/debian/npm@1.0",
        "licenses": ["Artistic-2.0"],
        "layers": [2],
    }
    assert result["total"] == 3 and result["next_cursor"] is None
    assert "paths" not in json.dumps(result)


def test_scout_sbom_without_provenance_has_no_layer_sources():
    with _reports(_sbom(provenance=False)):
        result = scout_sbom("node:22", verbose=True)
    assert result["layers"] == []
    assert result["items"][0]["layers"] == [0]


@pytest.mark.parametrize(
    ("arguments", "names"),
    [
        ({"name": "SSL"}, ["openssl"]),
        ({"license": "gpl"}, ["readline"]),
        ({"path": "libssl.so"}, ["openssl"]),
        ({"path": "/copyright"}, ["openssl", "readline", "npm"]),
        ({"name": "open", "license": "GPL"}, []),
    ],
)
def test_scout_sbom_filters(arguments, names):
    with _reports(_sbom(), _sbom()):
        verbose = scout_sbom("node:22", verbose=True, **arguments)
        summary = scout_sbom("node:22", **arguments)
    assert [item["name"] for item in verbose["items"]] == names
    assert summary["packages"] == len(names)


def test_sbom_contents_tolerates_missing_sections():
    identity, layers, packages = _sbom_contents({"artifacts": [{"name": "x"}]})
    assert identity["image"] is None and layers == []
    assert packages == [
        {"item": {"name": "x", "version": None, "type": None, "purl": None, "licenses": [], "layers": []}, "paths": []}
    ]


# ---------- scout_cves ----------


def test_scout_cves_asks_for_sarif_in_a_file_and_passes_its_filters():
    with _reports(_sarif()) as run:
        scout_cves("alpine:3.19", only_fixed=True, ignore_base=True, only_severity=["critical", "high"], platform="p")
    args = run.call_args.args[0]
    assert args[:4] == ["scout", "cves", "--format", "sarif"]
    assert args[args.index("-o") + 1] == OUTPUT_PATH
    assert args[args.index("--only-severity") + 1] == "critical,high"
    assert "--only-fixed" in args and "--ignore-base" in args
    assert args[args.index("--platform") + 1] == "p"
    assert args[-1] == "alpine:3.19"


def test_scout_cves_summarises_by_severity_and_fixability():
    with _reports(_sarif()):
        result = scout_cves("img")
    assert result["vulnerabilities"] == 4
    assert result["packages"] == 4
    assert result["by_severity"]["critical"] == {"fixable": 1, "not_fixed": 0}
    assert result["by_severity"]["high"] == {"fixable": 2, "not_fixed": 0}
    assert result["by_severity"]["low"] == {"fixable": 0, "not_fixed": 1}
    assert "items" not in result


def test_cve_items_take_each_result_s_package_from_its_message():
    items = _cve_items(_sarif())
    assert [item["id"] for item in items] == ["CVE-2", "CVE-3", "CVE-3", "CVE-1"]
    assert {item["purl"] for item in items if item["id"] == "CVE-3"} == {
        "pkg:npm/pacote@19.0.2",
        "pkg:npm/pacote@20.0.1",
    }
    assert items[0] == {
        "id": "CVE-2",
        "severity": "critical",
        "score": 9.8,
        "purl": "pkg:deb/debian/openssl@3.0",
        "fixed_version": "3.1",
    }
    assert items[-1]["fixed_version"] is None


def test_scout_cves_verbose_filters_by_package_name():
    with _reports(_sarif()):
        result = scout_cves("img", verbose=True, name="pacote")
    assert [item["purl"] for item in result["items"]] == ["pkg:npm/pacote@19.0.2", "pkg:npm/pacote@20.0.1"]
    assert result["vulnerabilities"] == 2


def test_scout_cves_name_filter_matches_the_package_name_not_the_whole_purl():
    with _reports(_sarif()):
        assert scout_cves("img", name="debian")["vulnerabilities"] == 0


# ---------- scout_compare ----------


def test_scout_compare_target_flags():
    with _reports(_comparison()) as run, _images():
        scout_compare("org/app:v2", to="org/app:v1", ignore_unchanged=True, only_severity=["critical"])
    args = run.call_args.args[0]
    assert args[:4] == ["scout", "compare", "--format", "json"]
    assert args[args.index("--to") + 1] == "org/app:v1"
    assert "--to-latest" not in args
    assert "--ignore-unchanged" in args
    assert args[args.index("--only-severity") + 1] == "critical"
    assert args[-1] == "org/app:v2"


def test_scout_compare_to_latest_and_to_env_targets():
    with _reports(_comparison(), _comparison()) as run:
        scout_compare("org/app:v2", to_latest=True)
        scout_compare("org/app:v2", to_env="prod")
    first, second = (call.args[0] for call in run.call_args_list)
    assert "--to-latest" in first and "--to" not in first
    assert second[second.index("--to-env") + 1] == "prod"


def test_scout_compare_requires_exactly_one_target():
    with pytest.raises(ToolInputError, match="exactly one of"):
        scout_compare("org/app:v2")
    with pytest.raises(ToolInputError, match="exactly one of"):
        scout_compare("org/app:v2", to="org/app:v1", to_latest=True)


def test_scout_compare_summary():
    old = {"Cmd": ["node"], "User": "", "Labels": {"a": "1"}}
    new = {"Cmd": ["node", "server.js"], "User": "", "Labels": {"a": "1"}}
    with _reports(_comparison()) as run, _images(**{"app:v2": new, "app:v1": old}):
        result = scout_compare("app:v2", to="app:v1")
    assert run.call_count == 1  # no second scan without verbose
    assert result["image"]["name"] == "app:v2" and result["baseline"]["name"] == "app:v1"
    assert result["vulnerability_change"]["critical"] == 1 and result["vulnerability_change"]["total"] == 1
    assert result["package_changes"] == {"added": 1, "upgraded": 1}
    assert [policy["name"] for policy in result["policy_changes"]] == ["No fixable critical or high vulnerabilities"]
    assert result["env_changes"][0]["key"] == "VERSION"
    assert result["config_changes"] == [{"key": "Cmd", "from": ["node"], "to": ["node", "server.js"]}]
    assert "items" not in result


def test_scout_compare_reads_config_changes_for_local_image_schemes():
    # The daemon rejects a reference that still carries Scout's scheme.
    with _reports(_comparison(), _comparison()), _images(**{"app:v2": {"User": "app"}, "app:v1": {}}):
        result = scout_compare("local://app:v2", to="image://app:v1")
    assert result["config_changes"] == [{"key": "User", "from": None, "to": "app"}]


@pytest.mark.parametrize("to", ["registry://app:v1", "archive://app.tar"])
def test_scout_compare_does_not_read_config_for_what_scout_did_not_take_from_the_host(to):
    # Under registry:// Scout analyses the registry's image; a local image of that name may differ.
    with _reports(_comparison(), _comparison()), _images(**{"app:v2": {}, "app:v1": {"User": "other"}}):
        result = scout_compare("app:v2", to=to)
    assert result["config_changes"] is None and "registry://" in result["config_changes_unavailable"]


def test_scout_compare_says_why_config_changes_are_missing():
    with _reports(_comparison(), _comparison()), _images(**{"app:v2": {}}):
        missing = scout_compare("app:v2", to="app:v1")
        environment = scout_compare("app:v2", to_env="prod")
    assert missing["config_changes"] is None and "No such image" in missing["config_changes_unavailable"]
    assert environment["config_changes"] is None and "Scout environments" in environment["config_changes_unavailable"]


@pytest.mark.parametrize(
    "failure",
    [
        RemoteFailureError("Cannot reach the Docker daemon for host 'default'"),
        requests.exceptions.ConnectionError("Connection aborted"),
    ],
)
def test_scout_compare_still_answers_when_the_daemon_cannot_be_read(failure):
    # Building the client fails with RemoteFailureError; a cached client whose daemon has gone fails with
    # requests' own error.  Either way the comparison has run and is returned.
    with _reports(_comparison()), patch("docker_mcp.backend.scout._get_client", side_effect=failure):
        result = scout_compare("app:v2", to="app:v1")
    assert result["config_changes"] is None
    assert "could not be read" in result["config_changes_unavailable"]
    assert result["package_changes"] == {"added": 1, "upgraded": 1}


def test_scout_compare_verbose_scores_vulnerabilities_still_in_the_image():
    with _reports(_comparison(), _sarif()) as run, _images():
        result = scout_compare("app:v2", to="app:v1", verbose=True, platform="linux/arm64")
    scan = run.call_args_list[1].args[0]
    assert scan[:4] == ["scout", "cves", "--format", "sarif"] and scan[-1] == "app:v2"
    assert scan[scan.index("--platform") + 1] == "linux/arm64"
    openssl = result["items"][0]
    assert openssl["vulnerabilities"] == [
        {"change": "added", "id": "CVE-2", "severity": "critical", "score": 9.8, "fixed_version": "3.1"},
        {"change": "removed", "id": "CVE-9", "severity": "high"},
    ]
    assert result["total"] == 2


def test_scout_compare_verbose_still_answers_when_the_second_scan_fails():
    failed = FileCapture(result=CliResult(1, "", "rate limited", False), content=None)
    with (
        patch("docker_mcp.backend.scout.run_docker_to_file", side_effect=[_report(_comparison()), failed]),
        _images(),
    ):
        result = scout_compare("app:v2", to="app:v1", verbose=True)
    assert "rate limited" in result["vulnerability_details_unavailable"]
    assert "score" not in result["items"][0]["vulnerabilities"][0]


def test_scout_compare_filters_by_package_name():
    with _reports(_comparison()), _images():
        result = scout_compare("app:v2", to="app:v1", name="TIFF")
    assert result["package_changes"] == {"added": 1}


# ---------- scout_quickview and scout_recommendations ----------


def test_scout_quickview_returns_scout_s_text():
    body = "Target  alpine:3.19\n  0C  2H"
    with patch("docker_mcp.backend.scout.run_docker", return_value=_ok(body)) as run:
        result = scout_quickview("alpine:3.19")
    assert "--format" not in run.call_args.args[0]
    assert result == {"result": body, "raw": {"returncode": 0, "stderr": "", "truncated": False}}


def test_scout_quickview_rejects_a_format_argument():
    """The parameter is gone rather than accepted-and-ignored, so a caller cannot silently get
    output in a shape the tool never produced."""
    with pytest.raises(TypeError):
        scout_quickview("alpine:3.19", format="text")  # type: ignore[call-arg]


@pytest.mark.parametrize("tool", [scout_sbom, scout_cves])
def test_the_document_formats_are_gone(tool):
    with pytest.raises(TypeError):
        tool("alpine:3.19", format="spdx")  # type: ignore[call-arg]


def test_scout_recommendations_passes_only_flags():
    with patch("docker_mcp.backend.scout.run_docker", return_value=_ok("[]")) as run:
        scout_recommendations("alpine:3.19", only_refresh=True, only_update=True, tag="3.*")
    args = run.call_args.args[0]
    assert "--only-refresh" in args
    assert "--only-update" in args
    assert args[args.index("--tag") + 1] == "3.*"


# ---------- remote-exec fallback ----------


def test_scout_runs_remotely_when_no_local_plugin_is_available():
    # The whole point of the fallback: no local scout plugin, an ssh:// target, so the subcommand
    # runs there instead of raising. The plugin probe must not gate the remote path.
    with (
        patch("docker_mcp.backend.scout.should_remote_exec", return_value=True) as should,
        patch("docker_mcp.backend.scout.remote_exec_cli", return_value=_ok("ok")) as remote,
        patch("docker_mcp.backend.scout.run_docker") as run,
        patch("docker_mcp.backend.scout.require_plugin") as require,
    ):
        result = scout_quickview("alpine:3.19", host="prod")
    run.assert_not_called()
    require.assert_not_called()
    should.assert_called_once_with("prod", plugin="scout")
    assert remote.call_args.args == ("prod", ["scout", "quickview", "alpine:3.19"])
    assert remote.call_args.kwargs == {"timeout": 300.0}
    assert result["result"] == "ok"


def test_scout_uses_the_local_cli_when_it_can():
    with (
        patch("docker_mcp.backend.scout.should_remote_exec", return_value=False),
        patch("docker_mcp.backend.scout.remote_exec_cli") as remote,
        patch("docker_mcp.backend.scout.run_docker", return_value=_ok("{}")) as run,
        patch("docker_mcp.backend.scout.require_plugin") as require,
    ):
        scout_quickview("alpine:3.19", host="prod")
    remote.assert_not_called()
    require.assert_called_once_with("scout")
    assert run.call_args.kwargs["host"] == "prod"


def test_scout_compare_refuses_a_local_path_target_on_the_remote_path(tmp_path):
    # `to` may be a directory or archive; staging isn't supported here, so a path that exists locally
    # would silently resolve against the *remote* filesystem. Refuse and name the reason instead.
    local_dir = tmp_path / "old-image"
    local_dir.mkdir()
    with (
        patch("docker_mcp.backend.scout.should_remote_exec", return_value=True),
        patch("docker_mcp.backend.scout.run_docker_to_file") as run,
    ):
        with pytest.raises(ToolInputError, match="names a path on the host running this MCP server"):
            scout_compare("org/app:v2", to=str(local_dir), host="prod")
    run.assert_not_called()


def test_scout_compare_allows_an_image_ref_target_on_the_remote_path():
    # Only an existing local path is refused - an ordinary reference (even one with a '/') goes through.
    with (
        patch("docker_mcp.backend.scout.should_remote_exec", return_value=True),
        _reports(_comparison()) as run,
        _images(),
    ):
        scout_compare("org/app:v2", to="org/app:v1", host="prod")
    assert run.call_args.args[0][-1] == "org/app:v2"


def test_scout_compare_allows_a_local_path_target_when_running_locally(tmp_path):
    local_dir = tmp_path / "old-image"
    local_dir.mkdir()
    with (
        patch("docker_mcp.backend.scout.should_remote_exec", return_value=False),
        _reports(_comparison()) as run,
        _images(),
    ):
        scout_compare("org/app:v2", to=str(local_dir))
    assert run.call_args.args[0][run.call_args.args[0].index("--to") + 1] == str(local_dir)


# ---------- argument-injection defense ----------


@pytest.mark.parametrize(
    "call",
    [
        lambda: scout_cves(image="--output=/etc/passwd"),
        lambda: scout_sbom(image="-o"),
        lambda: scout_compare(image="-x", to="alpine:3.19"),
    ],
)
def test_a_flag_like_image_is_refused(call):
    with pytest.raises(ToolInputError, match="parses as a flag"):
        call()
