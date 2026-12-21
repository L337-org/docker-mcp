"""Tools for Docker Scout: what is wrong with an image, and what to do about it."""

# library of mcp tools for `docker scout`.
#
# Scout is a CLI plugin that talks to Docker's vulnerability database. Every subcommand that
# consults it - cves, quickview, recommendations, compare - refuses without `docker login`, even
# for a public image: the CLI exits 1 with "Log in with your Docker ID or email address to use
# docker scout". Only `sbom`, which lists packages without vulnerability matching, works anonymously.
#
# Scout is the first consumer of the remote-exec fallback in `_cli.py`: when the target host is
# reached over ssh:// and this machine has no scout plugin (or no `docker` binary at all), the
# subcommand runs on that host instead of failing. Scout is the simplest shape for it - every
# subcommand takes image references and reads nothing from the local filesystem, so there is nothing
# to stage; the one exception (`scout_compare`'s `to`, which may name a local directory or archive)
# is refused rather than resolved against the remote filesystem. Consequence to keep in mind: Hub
# credentials then come from the *remote* user's `~/.docker/config.json`, so `sbom` may succeed there
# while the other subcommands fail asking to log in.

import json
import logging
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import requests
from docker.errors import DockerException, ImageNotFound

from docker_mcp.exceptions import RemoteFailureError, ToolInputError
from docker_mcp.server import tool
from docker_mcp.tools._cli import (
    CliResult,
    raise_on_cli_failure,
    remote_exec_cli,
    require_plugin,
    run_docker,
    safe_positional,
    should_remote_exec,
)
from docker_mcp.tools._results import (
    OUTPUT_PATH,
    call_identity,
    first_page,
    keep_matching,
    next_page,
    refuse_cursor_without_verbose,
    run_docker_to_file,
)
from docker_mcp.tools.system import _get_client

logger = logging.getLogger(__name__)

# Scout calls are CDN-backed network queries; 5 minutes is plenty for any one image.
_TIMEOUT_SCOUT = 300.0

# Scout's severity vocabulary, shared by `cves` and `compare`. Closed set, verified against
# `docker scout cves --help` ("Filter by severity, comma separated (default [], accepts:
# critical, high, medium, low, unspecified])"). Constraining it as a Literal makes an invalid
# value a schema-validation failure rather than a CLI error the agent has to interpret.
Severity = Literal["critical", "high", "medium", "low", "unspecified"]


def _refuse_local_path_args(candidates: dict[str, str | None]) -> None:
    """Refuse a parameter that names an existing *local* path when the call is about to run remotely.

    Only reached on the remote-exec path. Existence is the test rather than the value's shape, because
    an image reference and a relative path are not distinguishable by syntax (`org/app:v1` contains a
    '/' too). A path that exists here would resolve on the remote host to something else or nothing at
    all, so refusing names the cause; a value that is not a local path passes through untouched.

    Args:
        candidates: parameter name to value, for the parameters to check

    Raises:
        ToolInputError: one names a path that exists locally, which would be read
            on the remote host instead and silently mean something else.
    """
    for name, value in candidates.items():
        if value and Path(value).exists():
            raise ToolInputError(
                f"Refusing to run `docker scout` on the remote host with {name}={value!r}: that names a path on "
                f"the host running this MCP server, but with no local scout plugin available the command runs "
                f"on the target host over SSH, where the path means something else (or nothing). Pass an image "
                f"reference instead, or install the docker CLI and its scout plugin on this host."
            )


def _run_scout(
    args: list[str],
    *,
    timeout: float = _TIMEOUT_SCOUT,
    host: str | None = None,
    local_path_args: dict[str, str | None] | None = None,
) -> CliResult:
    """Run `docker scout <args...>`, locally or - with no usable local plugin - on the ssh:// host itself.

    Args:
        args: the scout subcommand argv, without the leading `scout`
        timeout: seconds allowed for the call (also bounds the SSH handshake on the remote path)
        host: configured host label, or None for the default host
        local_path_args: `{param: value}` pairs that may name a local path; each is refused on the
                          remote path if it exists here (see `_refuse_local_path_args`)

    Returns:
        CliResult: the same shape from either backend
    """
    if should_remote_exec(host, plugin="scout"):
        _refuse_local_path_args(local_path_args or {})
        return remote_exec_cli(host, ["scout", *args], timeout=timeout)
    require_plugin("scout")
    return run_docker(["scout", *args], timeout=timeout, host=host)


@tool()
def scout_quickview(image: str, platform: str | None = None, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Render a compact summary of an image's CVE posture.

    The fastest triage step - counts per severity plus base-image status and policy results. List
    individual findings with `scout_cves(verbose=True)`; get upgrade
    suggestions with `scout_recommendations`. Needs `docker login`, as `scout_cves` does.
    Output is plain text only: `docker scout quickview` has no output-format option, so `result`
    is always the rendered text rather than a parsed document.
    Does not raise on a non-zero CLI exit - inspect `raw.stderr`.

    Args:
        platform: Platform of the image to analyse, e.g. "linux/amd64"

    Returns:
        dict: {"result": <rendered text>, "raw": {"returncode", "stderr", "truncated"}}
    """
    args: list[str] = ["quickview"]
    if platform is not None:
        args.extend(["--platform", platform])
    args.append(safe_positional(image, "image"))
    result = _run_scout(args, host=host)
    return {"result": result.stdout, "raw": result.to_dict(include_stdout=False)}


@tool()
def scout_recommendations(  # noqa: DOC101,DOC103
    image: str,
    only_refresh: bool = False,
    only_update: bool = False,
    tag: str | None = None,
    platform: str | None = None,
    host: str | None = None,
) -> dict:
    """
    Suggest base-image upgrades for an image.

    Computed against Docker Scout's catalog; needs `docker login`, as `scout_cves` does. The natural
    follow-up to `scout_cves` when the fix is a newer base image.
    Output is plain text only: `docker scout recommendations` has no output-format option, so
    `result` is always the rendered text rather than a parsed document.
    Does not raise on a non-zero CLI exit - inspect `raw.stderr`.

    Args:
        only_refresh: Only show "refresh" recommendations (same major/minor)
        only_update: Only show "update" recommendations (newer minor/major)
        tag: Restrict to suggestions matching this tag pattern
        platform: Which platform of a multi-platform image to analyse, e.g. "linux/arm64"

    Returns:
        dict: {"result": <rendered text>, "raw": {"returncode", "stderr", "truncated"}}
    """
    args: list[str] = ["recommendations"]
    if only_refresh:
        args.append("--only-refresh")
    if only_update:
        args.append("--only-update")
    if tag is not None:
        args.extend(["--tag", tag])
    if platform is not None:
        args.extend(["--platform", platform])
    args.append(safe_positional(image, "image"))
    result = _run_scout(args, host=host)
    return {"result": result.stdout, "raw": result.to_dict(include_stdout=False)}


# --- reports too large for one reply ------------------------------------------------------------------
#
# `scout_sbom`, `scout_cves` and `scout_compare` have Scout write its JSON report to a file rather than
# stdout, which is capped at MAX_CLI_OUTPUT_BYTES and which a large image's report far exceeds.  Each
# reduces the report to a summary, or with `verbose=True` to compact items paged from memory, using the
# helpers in `_results.py`.  The standard documents themselves (SPDX, CycloneDX, SARIF) are never
# returned: they are too large to page usefully, and a cut-off or redacted document is no use to a tool
# that reads one.

_SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low", "unspecified")
_SEVERITY_RANK = {severity: rank for rank, severity in enumerate(_SEVERITIES)}

# The lines of a SARIF result's message that carry per-package details.  A rule (one CVE) can name several
# packages, each with its own fixed version and score, and the message is the only place SARIF says which
# one a result is about.
_MESSAGE_FIELD = re.compile(r"^(Severity|Package|Fixed version|CVSS Score)\s*:\s*(.*?)\s*$", re.MULTILINE)

# The image configuration keys `scout_compare` diffs.  `Env` is left out because Scout reports it.
_CONFIG_KEYS = (
    "Cmd",
    "Entrypoint",
    "User",
    "WorkingDir",
    "ExposedPorts",
    "Volumes",
    "StopSignal",
    "Healthcheck",
    "Shell",
    "OnBuild",
    "Labels",
)


def _scout_report(args: list[str], *, host: str | None, local_path_args: dict[str, str | None] | None = None) -> Any:
    """Run a scout subcommand that writes a JSON report with `-o`, and parse the report.

    Args:
        args: the subcommand argv without the leading `scout`, holding `OUTPUT_PATH` once
        host: configured host label, or None for the default host
        local_path_args: parameters that may name a local path, refused on the remote path

    Returns:
        Any: the parsed report

    Raises:
        RemoteFailureError: the subcommand failed, wrote no report, or wrote one that is not JSON
    """
    if should_remote_exec(host, plugin="scout"):
        _refuse_local_path_args(local_path_args or {})
    capture = run_docker_to_file(["scout", *args], timeout=_TIMEOUT_SCOUT, host=host, plugin="scout")
    command = f"scout {args[0]}"
    raise_on_cli_failure(capture.result, command)
    if capture.content is None:
        raise RemoteFailureError(
            f"`docker {command}` exited 0 but wrote no report; its stderr: {capture.result.stderr.strip() or '<none>'}"
        )
    try:
        return json.loads(capture.content)
    except ValueError as exc:
        raise RemoteFailureError(
            f"`docker {command}` wrote a report of {len(capture.content)} bytes that is not valid JSON: {exc}"
        ) from exc


def _purl_name(purl: str | None) -> str | None:
    """The package name in a package URL: `pkg:type/namespace/name@version?qualifiers#subpath`.

    Args:
        purl: the package URL, or None

    Returns:
        str | None: the name, percent-decoded, or None when there is no URL
    """
    if not purl:
        return None
    path = purl.split("#", 1)[0].split("?", 1)[0]
    last = path.rsplit("/", 1)[-1]
    return unquote(last.rsplit("@", 1)[0] if "@" in last else last)


def _counts(values: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(values).items()))


# --- scout_sbom ---------------------------------------------------------------------------------------


def _platform_text(platform: dict) -> str | None:
    return (
        "/".join(part for part in (platform.get("os"), platform.get("architecture"), platform.get("variant")) if part)
        or None
    )


def _sbom_contents(report: dict) -> tuple[dict, list[dict], list[dict]]:
    """Reduce Scout's own SBOM JSON to the image's identity, its layers' sources, and one entry per package.

    Args:
        report: the parsed output of `docker scout sbom --format json`

    Returns:
        tuple: the image's identity; the layers the image's provenance maps to Dockerfile instructions; and
            for each package its compact item under "item" and every file path Scout recorded under "paths"
    """
    image = (report.get("source") or {}).get("image") or {}
    config = image.get("config") or {}
    layer_of = {diff_id: index for index, diff_id in enumerate((config.get("rootfs") or {}).get("diff_ids") or [])}
    distro = image.get("distro") or {}
    identity = {
        "image": image.get("name"),
        "tags": image.get("tags") or [],
        "digest": image.get("digest"),
        "platform": _platform_text(image.get("platform") or {}),
        "distro": " ".join(part for part in (distro.get("os_name"), distro.get("os_version")) if part) or None,
    }
    provenance = (report.get("source") or {}).get("provenance") or {}
    layers = []
    for instruction in (provenance.get("source_map") or {}).get("instructions") or []:
        for diff_id in instruction.get("diff_ids") or []:
            if diff_id in layer_of and instruction.get("instruction"):
                layers.append(
                    {
                        "layer": layer_of[diff_id],
                        "instruction": instruction["instruction"],
                        "dockerfile": instruction.get("path"),
                        "lines": f"{instruction.get('start_line')}-{instruction.get('end_line')}",
                    }
                )
    layers.sort(key=lambda entry: entry["layer"])
    packages = []
    for artifact in report.get("artifacts") or []:
        found = [*(artifact.get("locations") or []), *(artifact.get("files") or [])]
        packages.append(
            {
                "item": {
                    "name": artifact.get("name"),
                    "version": artifact.get("version"),
                    "type": artifact.get("type"),
                    "purl": artifact.get("purl"),
                    "licenses": artifact.get("licenses") or [],
                    "layers": sorted(
                        {layer_of[entry["diff_id"]] for entry in found if entry.get("diff_id") in layer_of}
                    ),
                },
                "paths": [entry["path"] for entry in found if entry.get("path")],
            }
        )
    return identity, layers, packages


@tool()
def scout_sbom(  # noqa: DOC101,DOC103
    image: str,
    verbose: bool = False,
    name: str | None = None,
    license: str | None = None,
    path: str | None = None,
    cursor: str | None = None,
    platform: str | None = None,
    host: str | None = None,
) -> dict:
    """
    List the packages in an image (its SBOM), summarised or one compact entry per package.

    Package inventory only - `scout_cves` adds vulnerability matching. The one Scout tool that works
    without `docker login`. Returns counts by package type unless `verbose=True`, which adds each
    package's version, purl, licences and the image layers it came from, plus the Dockerfile lines that
    built each layer when the image has provenance. Filters narrow both forms, e.g. `path` finds the
    package owning a file. Large results come in pages: pass `next_cursor` back as `cursor` with the
    same arguments; a result is kept 15 minutes after its last read. Raises RemoteFailureError if the CLI call fails.

    Args:
        verbose: Return the packages themselves, paged, not only counts
        name: Keep packages whose name contains this text (case-insensitive)
        license: Keep packages with a licence containing this text, e.g. "GPL"
        path: Keep packages with a file path containing this text
        cursor: The previous page's `next_cursor`, with `verbose=True` and the other arguments unchanged
        platform: Platform of the image to analyse, e.g. "linux/arm64"

    Returns:
        dict: {"image", "tags", "digest", "platform", "distro", "packages", "by_type"}; with `verbose`
            also "layers" ([{"layer", "instruction", "dockerfile", "lines"}]), "items" ([{"name",
            "version", "type", "purl", "licenses", "layers"}]), "total", "offset", "next_cursor"
    """
    arguments = {"image": image, "verbose": verbose, "name": name, "license": license, "path": path}
    call = call_identity("scout_sbom", {**arguments, "platform": platform, "host": host})
    refuse_cursor_without_verbose(cursor, verbose)
    if cursor is not None:
        return next_page(call, cursor)
    args = ["sbom", "--format", "json", "-o", OUTPUT_PATH]
    if platform is not None:
        args.extend(["--platform", platform])
    args.append(safe_positional(image, "image"))
    identity, layers, packages = _sbom_contents(_scout_report(args, host=host))
    kept = keep_matching(
        packages,
        [
            (name, lambda package: [package["item"]["name"]]),
            (license, lambda package: package["item"]["licenses"]),
            (path, lambda package: package["paths"]),
        ],
        host=host,
    )
    items = [package["item"] for package in kept]
    summary = {**identity, "packages": len(items), "by_type": _counts(item["type"] or "unknown" for item in items)}
    if not verbose:
        return summary
    return first_page(call, {**summary, "layers": layers}, items, host=host)


# --- scout_cves ---------------------------------------------------------------------------------------


def _score(text: Any) -> float | None:
    try:
        return float(text)
    except TypeError, ValueError:
        return None


def _cve_items(sarif: dict) -> list[dict]:
    """One compact item per vulnerable package in a Scout SARIF report, the most severe first.

    Args:
        sarif: the parsed output of `docker scout cves --format sarif`

    Returns:
        list: [{"id", "severity", "score", "purl", "fixed_version"}], `fixed_version` None when there is no fix
    """
    items = []
    for run in sarif.get("runs") or []:
        rules = ((run.get("tool") or {}).get("driver") or {}).get("rules") or []
        for result in run.get("results") or []:
            index = result.get("ruleIndex")
            rule = rules[index] if isinstance(index, int) and 0 <= index < len(rules) else {}
            properties = rule.get("properties") or {}
            fields = dict(_MESSAGE_FIELD.findall((result.get("message") or {}).get("text") or ""))
            purls = properties.get("purls") or []
            fixed = fields.get("Fixed version") or properties.get("fixed_version")
            items.append(
                {
                    "id": result.get("ruleId") or rule.get("id"),
                    "severity": (fields.get("Severity") or properties.get("cvssV3_severity") or "unspecified").lower(),
                    "score": _score(fields.get("CVSS Score") or properties.get("security-severity")),
                    "purl": fields.get("Package") or (purls[0] if len(purls) == 1 else None),
                    "fixed_version": None if fixed in (None, "", "not fixed") else fixed,
                }
            )
    items.sort(key=lambda item: (_SEVERITY_RANK.get(item["severity"], len(_SEVERITIES)), -(item["score"] or 0)))
    return items


def _by_severity(items: list[dict]) -> dict[str, dict[str, int]]:
    counts = {severity: {"fixable": 0, "not_fixed": 0} for severity in _SEVERITIES}
    for item in items:
        bucket = counts.setdefault(item["severity"], {"fixable": 0, "not_fixed": 0})
        bucket["fixable" if item["fixed_version"] else "not_fixed"] += 1
    return counts


@tool()
def scout_cves(  # noqa: DOC101,DOC103
    image: str,
    only_fixed: bool = False,
    only_severity: list[Severity] | None = None,
    ignore_base: bool = False,
    verbose: bool = False,
    name: str | None = None,
    cursor: str | None = None,
    platform: str | None = None,
    host: str | None = None,
) -> dict:
    """
    List vulnerabilities (CVEs) in an image via Docker Scout, as counts or one entry per finding.

    Needs `docker login` on the host that runs the CLI, even for a public image - this server's host,
    or the target `ssh://` host itself when no local scout plugin is installed. Returns counts by
    severity, split into fixable or not, unless `verbose=True`, which lists each finding most severe
    first. `scout_quickview` adds base-image counts and policy status; `scout_sbom` lists packages
    without vulnerability matching. Large results come in pages: pass `next_cursor` back as `cursor`
    with the same arguments; a result is kept 15 minutes after its last read.
    Raises RemoteFailureError if the CLI call fails.

    Args:
        image: Image reference (a tag or a digest)
        only_fixed: Only report CVEs with a fixed version available
        only_severity: Filter to these severities (omit for all)
        ignore_base: Exclude CVEs introduced by the base image
        verbose: Return the findings themselves, paged, not only counts
        name: Keep findings in packages whose name contains this text (case-insensitive)
        cursor: The previous page's `next_cursor`, with `verbose=True` and the other arguments unchanged
        platform: Platform of the image to analyse, e.g. "linux/amd64"

    Returns:
        dict: {"image", "platform", "vulnerabilities", "packages", "by_severity": {<severity>: {"fixable",
            "not_fixed"}}}; with `verbose` also "items" ([{"id", "severity", "score", "purl",
            "fixed_version"}]), "total", "offset", "next_cursor"
    """
    arguments = {"image": image, "only_fixed": only_fixed, "only_severity": only_severity, "ignore_base": ignore_base}
    call = call_identity(
        "scout_cves", {**arguments, "verbose": verbose, "name": name, "platform": platform, "host": host}
    )
    refuse_cursor_without_verbose(cursor, verbose)
    if cursor is not None:
        return next_page(call, cursor)
    args = ["cves", "--format", "sarif", "-o", OUTPUT_PATH]
    if only_fixed:
        args.append("--only-fixed")
    if only_severity:
        args.extend(["--only-severity", ",".join(only_severity)])
    if ignore_base:
        args.append("--ignore-base")
    if platform is not None:
        args.extend(["--platform", platform])
    args.append(safe_positional(image, "image"))
    items = keep_matching(
        _cve_items(_scout_report(args, host=host)), [(name, lambda i: [_purl_name(i["purl"])])], host=host
    )
    summary = {
        "image": image,
        "platform": platform,
        "vulnerabilities": len(items),
        "packages": len({item["purl"] for item in items}),
        "by_severity": _by_severity(items),
    }
    if not verbose:
        return summary
    return first_page(call, summary, items, host=host)


# --- scout_compare ------------------------------------------------------------------------------------


def _overview(side: dict) -> dict:
    return {
        key: side.get(key)
        for key in ("name", "digest", "platform", "size", "packages", "vulnerabilities", "base_image")
        if key in side
    }


def _vulnerability_change(new: dict, old: dict) -> dict[str, int]:
    new_counts, old_counts = new.get("vulnerabilities") or {}, old.get("vulnerabilities") or {}
    return {
        key: (new_counts.get(key) or 0) - (old_counts.get(key) or 0)
        for key in (*_SEVERITIES, "total")
        if key in new_counts or key in old_counts
    }


# Scout's schemes under which it analyses the local image, so the daemon's copy is the one compared;
# the daemon accepts only the reference without the scheme.  Under registry:// Scout reads the
# registry's image, which a local image of the same name need not match, and the other schemes name
# no image.
_LOCAL_IMAGE_SCHEMES = ("image://", "local://")


def _daemon_reference(reference: str) -> str | None:
    """`reference` as the daemon names it, or None when the daemon's copy is not what Scout analysed.

    Args:
        reference: an image reference as Scout takes it, with or without a scheme

    Returns:
        str | None: the reference without a local-image scheme, or None for any other scheme
    """
    for scheme in _LOCAL_IMAGE_SCHEMES:
        if reference.startswith(scheme):
            return reference[len(scheme) :]
    return None if "://" in reference else reference


def _config_changes(image: str, to: str | None, host: str | None) -> dict:
    """The image configuration keys that differ between `to` and `image`, read from the host's daemon.

    Scout's JSON does not carry them.  Only possible when both are images on the host: a tolerated
    failure is returned with its reason rather than failing a comparison that has already run.

    Args:
        image: the analysed image
        to: the image compared against, or None when the comparison named a Scout environment or scan
        host: configured host label, or None for the default host

    Returns:
        dict: {"config_changes": [{"key", "from", "to"}]}, or {"config_changes": None,
            "config_changes_unavailable": <why>}
    """
    if to is None:
        return {
            "config_changes": None,
            "config_changes_unavailable": "only read when `to` names an image; Scout environments and earlier scans "
            "are not on the host",
        }
    new_ref, old_ref = _daemon_reference(image), _daemon_reference(to)
    if new_ref is None or old_ref is None:
        return {
            "config_changes": None,
            "config_changes_unavailable": "only read for images Scout analysed from the host; a registry://, "
            "directory, archive or SBOM reference is not read from the host's daemon",
        }
    try:
        images = _get_client(host).images
        new = images.get(new_ref).attrs.get("Config") or {}
        old = images.get(old_ref).attrs.get("Config") or {}
    except ImageNotFound as exc:
        logger.info("scout_compare: config changes not read for %r against %r: %s", image, to, exc)
        return {"config_changes": None, "config_changes_unavailable": f"both images must be on the host: {exc}"}
    # A daemon that cannot be reached: `_get_client` raises RemoteFailureError when it first builds the
    # client, and a cached client whose daemon has gone raises requests' own ConnectionError.
    except (DockerException, RemoteFailureError, requests.RequestException) as exc:
        logger.info("scout_compare: config changes not read for %r against %r: %s", image, to, exc)
        return {"config_changes": None, "config_changes_unavailable": f"the host's daemon could not be read: {exc}"}
    return {
        "config_changes": [
            {"key": key, "from": old.get(key), "to": new.get(key)}
            for key in _CONFIG_KEYS
            if old.get(key) != new.get(key)
        ]
    }


def _vulnerability_details(image: str, platform: str | None, host: str | None) -> dict[str, Any]:
    """Score and fixed version for each vulnerability in `image`, keyed by (id, package name) and by id.

    Args:
        image: the analysed image
        platform: the platform analysed, or None
        host: configured host label, or None for the default host

    Returns:
        dict: {"by_package": {(id, name): item}, "by_id": {id: item or None}}, None for an id found in more
            than one package; or {"unavailable": <why>} when the scan failed
    """
    args = ["cves", "--format", "sarif", "-o", OUTPUT_PATH]
    if platform is not None:
        args.extend(["--platform", platform])
    args.append(safe_positional(image, "image"))
    try:
        items = _cve_items(_scout_report(args, host=host))
    except RemoteFailureError as exc:
        logger.info("scout_compare: vulnerability details not read for %r: %s", image, exc)
        return {"unavailable": str(exc)}
    by_id: dict[str, dict | None] = {}
    for item in items:
        by_id[item["id"]] = item if item["id"] not in by_id else None
    return {"by_package": {(item["id"], _purl_name(item["purl"])): item for item in items}, "by_id": by_id}


def _with_details(change: dict, details: dict[str, Any]) -> dict:
    vulnerabilities = []
    for vulnerability in change.get("vulnerabilities") or []:
        entry = {**vulnerability, "severity": (vulnerability.get("severity") or "unspecified").lower()}
        if vulnerability.get("change") != "removed":
            found = details["by_package"].get((vulnerability.get("id"), change.get("name"))) or details["by_id"].get(
                vulnerability.get("id")
            )
            if found is not None:
                entry.update(score=found["score"], fixed_version=found["fixed_version"])
        vulnerabilities.append(entry)
    return {**change, "vulnerabilities": vulnerabilities}


@tool()
def scout_compare(  # noqa: DOC101,DOC103,DOC501,DOC503
    image: str,
    to: str | None = None,
    to_env: str | None = None,
    to_latest: bool = False,
    only_severity: list[Severity] | None = None,
    ignore_unchanged: bool = False,
    verbose: bool = False,
    name: str | None = None,
    cursor: str | None = None,
    platform: str | None = None,
    host: str | None = None,
) -> dict:
    """
    Compare an image with another and report what changed: CVEs, packages, policies, config.

    Exactly one of `to`, `to_env`, or `to_latest=True` names the baseline. Use it after a rebuild to
    check the new image against the old (`scout_cves` scans a single image). Needs `docker login`, as
    `scout_cves` does. Returns both images' overviews and the changes in counts, policies, environment
    and config (config only when `to` and `image` are both images on the host), unless `verbose=True`,
    which lists each package change with its vulnerabilities, scored by a second scan of `image`.
    Large results come in pages, kept 15 minutes after their last read, as `scout_sbom` describes.
    When the call runs on a remote `ssh://` host, a local directory or archive in `to` is refused.
    Raises RemoteFailureError if the CLI call fails.

    Args:
        image: The new / candidate image reference
        to: Compare against this image reference, directory, or archive (a local directory/archive only when the CLI
            runs on this host - see above)
        to_env: Compare against an image associated with this Scout environment
        to_latest: Compare against the latest scan of `image`
        only_severity: Filter to these severities (omit for all)
        ignore_unchanged: Exclude unchanged packages from the diff
        verbose: Return the package changes themselves, paged, not only counts
        name: Keep package changes whose package name contains this text (case-insensitive)
        cursor: The previous page's `next_cursor`, with `verbose=True` and the other arguments unchanged
        platform: Which platform of a multi-platform image to analyse, e.g. "linux/arm64"

    Returns:
        dict: {"image", "baseline" (each {"name", "digest", "platform", "size", "packages", "vulnerabilities",
            "base_image"}), "vulnerability_change", "package_changes" (counts by kind), "policy_changes",
            "env_changes", "config_changes"}; with `verbose` also "items" ([{"change", "name", "type",
            "from_version", "to_version", "vulnerabilities": [{"id", "severity", "change", "score",
            "fixed_version"}]}]), "total", "offset", "next_cursor"
    """
    targets = [bool(to), bool(to_env), bool(to_latest)]
    if sum(targets) != 1:
        raise ToolInputError("scout_compare requires exactly one of `to`, `to_env`, or `to_latest=True`")
    call = call_identity(
        "scout_compare",
        {
            "image": image,
            "to": to,
            "to_env": to_env,
            "to_latest": to_latest,
            "only_severity": only_severity,
            "ignore_unchanged": ignore_unchanged,
            "verbose": verbose,
            "name": name,
            "platform": platform,
            "host": host,
        },
    )
    refuse_cursor_without_verbose(cursor, verbose)
    if cursor is not None:
        return next_page(call, cursor)
    args: list[str] = ["compare", "--format", "json", "-o", OUTPUT_PATH]
    if to is not None:
        args.extend(["--to", to])
    if to_env is not None:
        args.extend(["--to-env", to_env])
    if to_latest:
        args.append("--to-latest")
    if only_severity:
        args.extend(["--only-severity", ",".join(only_severity)])
    if ignore_unchanged:
        args.append("--ignore-unchanged")
    if platform is not None:
        args.extend(["--platform", platform])
    args.append(safe_positional(image, "image"))
    report = _scout_report(args, host=host, local_path_args={"to": to})
    # Scout names the analysed image "to" and the baseline "from".
    new, old = report.get("to") or {}, report.get("from") or {}
    changes = keep_matching(report.get("package_changes") or [], [(name, lambda c: [c.get("name")])], host=host)
    summary = {
        "image": _overview(new),
        "baseline": _overview(old),
        "vulnerability_change": _vulnerability_change(new, old),
        "package_changes": _counts(change.get("change") or "unknown" for change in changes),
        "policy_changes": [
            policy for policy in report.get("policies") or [] if (policy.get("change") or "No Change") != "No Change"
        ],
        "env_changes": report.get("env_changes") or [],
        **_config_changes(image, to, host),
    }
    if not verbose:
        return summary
    details = _vulnerability_details(image, platform, host)
    if "unavailable" in details:
        summary["vulnerability_details_unavailable"] = details["unavailable"]
        items = changes
    else:
        items = [_with_details(change, details) for change in changes]
    return first_page(call, summary, items, host=host)
