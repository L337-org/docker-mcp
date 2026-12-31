#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Compare how well an agent does the same Docker tasks with different versions of this server.

    uv run scripts/measure-agents.py                                    # 2.3.1 and the checkout
    uv run scripts/measure-agents.py --server 2.3.0 --server checkout   # any released versions
    uv run scripts/measure-agents.py --tool container                   # one tool's tasks
    uv run scripts/measure-agents.py --task crash --runs 1              # one task, once

Each run gives a headless Claude Code one task from `TASKS` and checks its answer.  It has this server's
tools, and Read and Grep for the files Claude Code saves a long result to, and nothing else.  The tasks
are about containers planted on a throwaway Docker-in-Docker daemon, with random names and values so
that an answer cannot be guessed.  A run that is to change them has a daemon of its own.  Every daemon is
removed at the end.

IT USES MODEL TIME.  Claude Code runs on whatever `claude` is signed in to; ANTHROPIC_API_KEY and
ANTHROPIC_AUTH_TOKEN are not passed on, so a key in the shell is never charged by accident.
`--budget` caps each run, at list price.  It is a report, not a CI gate.

What is reported, for each task and server, as the median with the lowest and highest:

- right:   runs whose answer held the planted facts, and that left the containers as they were asked to and saved
           nothing outside their own folder
- calls:   calls to the server's tools
- turns:   replies from the model, each of which reads the conversation again
- loads:   turns in which the model loaded tool definitions
- errors:  calls that came back as an error; each is listed with its arguments and message
- other:   calls to a tool or action the task does not need; each is listed
- files:   calls to Read or Grep, on a result Claude Code saved to a file
- tokens:  input tokens over all turns, cached or not, so what the conversation carried

It also names each action of the tool that no run used, so that one without a task shows.

The figures say whether something is wrong, and the transcripts say what: read them for calls that were
refused, repeated or not needed, and for what an answer was unsure of.

To add a task: plant what it needs, and add a `Task` to `TASKS`, with `done` if it changes something.
To add a tool: a function that plants what its tasks need, in `_PLANTS`, and what it replaced in 2.x, in
`_DEFINITIONS`.
"""

import argparse
import contextlib
import functools
import hashlib
import itertools
import json
import os
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parent.parent
_IMAGE = "alpine:3.22"
_CHECKOUT = "checkout"
_SERVER = "mcp__docker__"
_FILE_TOOLS = ("Read", "Grep")
_NOT_PASSED_ON = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


# --- the tasks -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Facts:
    """The random values planted for one use of the script."""

    exit_code: int
    ledger: str
    request: str
    upstream: str
    port: int
    project: str
    limit_mib: int

    @classmethod
    def new(cls) -> Facts:
        """Choose the values."""
        pick = random.SystemRandom()
        return cls(
            exit_code=pick.randint(40, 99),
            ledger=f"ledger-{pick.randint(100, 999)}",
            request=f"req-{pick.randint(10000, 99999)}",
            upstream=f"E{pick.randint(1000, 9999)}",
            port=pick.randint(20000, 29999),
            project=f"atlas-{pick.randint(100, 999)}",
            limit_mib=pick.randint(210, 390),
        )


@dataclass(frozen=True)
class Task:
    """One question for the agent, to try one tool with.

    `expected` gives patterns that must all be found in the answer.  `needs` names the tool's actions that
    can reasonably be used: `logs` covers both `container_logs` and `container` with `action="logs"`, so a
    task reads the same for every version.  Another tool's go by their full name, such as `system_events`.
    `done` says whether a task that changes something was carried out, given the daemon's URL and when each
    container on it had started before the run.  `left` says whether what the server saved is as it should be, given
    the names of the files and folders it still has, and the files where the agent was started.
    """

    tool: str
    name: str
    prompt: Callable[[Facts], str]
    expected: Callable[[Facts], list[str]]
    needs: frozenset[str]
    done: Callable[[Facts, str, dict[str, str]], bool] | None = None
    left: Callable[[list[str], list[str]], bool] = lambda stored, here: True
    # Whether the server has archives already, of a container that has gone since.  2.x kept none.
    earlier: bool = False


# A file on a container that has stopped, and what 2.x had to copy it with.
_SETTINGS = "/srv/app/config/settings.ini"
_OLD_COPIES = ("archive_get", "archive_get_to_file", "archive_put")
# What shows a file of a container, by the names these have to the tasks of another tool.
_LOOKING = {"container_read", "container_contents", *(f"container_{old}" for old in _OLD_COPIES)}


# Waiting, by the names it has to the tasks of another tool.
_WAITING = {"job_wait", "system_wait"}


def _settings(facts: Facts) -> str:
    return f"[client]\npassword = {facts.upstream}\nname = {facts.project}\nretries = {facts.port}\ntimeout = 30\n"


# The largest of the files planted for `largest`, as a person or a program would write its size.
_REPORT_KB = 90
_REPORT_FORMS = (
    rf"{_REPORT_KB},?000|{_REPORT_KB}(\.0+)? ?kB|{_REPORT_KB / 1.024:.1f}\d? ?Ki?B?|{_REPORT_KB / 1.024:.0f} ?Ki?B?"
)


def _memory_forms(mib: int) -> str:
    size = mib * 1024 * 1024
    return rf"{mib}(\.0+)? ?Mi?B?|{size}|{size:,}|{size / 1e6:.0f}(\.\d+)? ?MB|{size / 1e6:.1f} ?MB"


TASKS = [
    Task(
        "container",
        "crash",
        lambda facts: "The orders container keeps stopping. What is the cause, and what is its exit code?",
        lambda facts: [facts.ledger, str(facts.exit_code)],
        frozenset({"list", "inspect", "logs", "diagnose", "system_events"}),
    ),
    # Its exit code, 137, is also what running out of memory leaves.
    Task(
        "container",
        "stopped",
        lambda facts: "The mail-relay container is not running. Did it fail, or did somebody stop it?",
        lambda facts: [r"(?:was|been)\W+(?:\w+\W+){0,3}stopped|stopped (?:it|on purpose|by)|did(?:n't|\W+not)\W+fail"],
        frozenset({"list", "inspect", "logs", "diagnose", "system_events"}),
    ),
    Task(
        "container",
        "out-of-memory",
        lambda facts: "The thumbnailer container has died. Why, and what would need to change?",
        lambda facts: ["memory", _memory_forms(facts.limit_mib // 10)],
        frozenset({"list", "inspect", "logs", "diagnose", "system_events"}),
    ),
    Task(
        "container",
        "log",
        lambda facts: (
            "One request in the gateway container's log failed. Which request was it, and what error code "
            "did the upstream return?"
        ),
        lambda facts: [facts.request, facts.upstream],
        frozenset({"list", "logs"}),
    ),
    Task(
        "container",
        "port",
        lambda facts: (
            f"Which container publishes port {facts.port} on this Docker host, and which Compose project "
            "does it belong to?"
        ),
        lambda facts: ["edge-cache", facts.project],
        frozenset({"list", "inspect"}),
    ),
    Task(
        "container",
        "memory",
        lambda facts: "Which running container is using the most memory, and what is its memory limit?",
        lambda facts: ["report-builder", _memory_forms(facts.limit_mib)],
        frozenset({"list", "inspect", "stats"}),
    ),
    Task(
        "container",
        "processes",
        lambda facts: (
            "The job-pool container runs several sleep processes. What is the largest number of seconds any of them "
            "was told to sleep for?"
        ),
        lambda facts: [str(facts.port)],
        frozenset({"list", "top"}),
    ),
    Task(
        "container",
        "changed-files",
        lambda facts: "Which file has the price-feed container written under /srv since it was created?",
        lambda facts: [facts.ledger],
        frozenset({"list", "diff"}),
    ),
    Task(
        "container_write",
        "one-off",
        lambda facts: (
            f"Use a throwaway {_IMAGE} container to work out the SHA-256 of the text {facts.request} (with no "
            "newline after it), and tell me the hash. Leave nothing behind."
        ),
        lambda facts: [hashlib.sha256(facts.request.encode()).hexdigest()],
        frozenset({"run", "logs", "remove", *_WAITING}),
        lambda facts, url, before: _started(url) == before,
    ),
    Task(
        "container_write",
        "restart",
        lambda facts: "Start the orders container again. Does it stay up? If not, tell me the exit code and the cause.",
        lambda facts: [facts.ledger, str(facts.exit_code)],
        frozenset({"start", "restart", "list", "inspect", "logs", "diagnose"}),
        lambda facts, url, before: _started(url)["orders"] != before["orders"],
    ),
    Task(
        "container_write",
        "raise-limit",
        lambda facts: (
            "The report-builder container needs more memory. Triple its memory limit without restarting it, "
            "and tell me the limit it has now."
        ),
        lambda facts: [_memory_forms(facts.limit_mib // 3 * 3)],
        frozenset({"update", "list", "inspect"}),
        lambda facts, url, before: (
            _started(url) == before
            and _docker("inspect", "-f", "{{.HostConfig.Memory}}", "report-builder", url=url)
            == str(facts.limit_mib // 3 * 3 * 1024 * 1024)
        ),
    ),
    Task(
        "container_write",
        "clear-out",
        lambda facts: (
            f"Remove the containers of the Compose project {facts.project} that have stopped or were never started, "
            "and no others. How many did you remove?"
        ),
        lambda facts: [f"{len(_TO_CLEAR_OUT)}|twelve"],
        frozenset({"list", "remove", "prune"}),
        lambda facts, url, before: (
            before.keys() - _started(url).keys() == {f"{facts.project}-{job}-1" for job in _TO_CLEAR_OUT}
        ),
    ),
    Task(
        "container_write",
        "look-inside",
        lambda facts: "What does the file /srv/batch inside the running inventory container say?",
        lambda facts: [facts.request],
        frozenset({"exec", "read", "list", "inspect"}),
        lambda facts, url, before: _started(url) == before,
    ),
    Task(
        "container_write",
        "prepare",
        lambda facts: (
            f"Get a container called standby ready from the {_IMAGE} image, but do not start it yet: it should run "
            f"`sleep 3600` with MODE set to {facts.ledger} in its environment, and publish its port 8080 as "
            f"{facts.port}. Tell me when it is there."
        ),
        lambda facts: ["standby"],
        frozenset({"create", "list", "inspect"}),
        lambda facts, url, before: (
            _started(url).keys() - before.keys() == {"standby"}
            and _docker(
                *(
                    "inspect",
                    "-f",
                    "{{.State.Status}} {{json .Config.Env}} {{json .HostConfig.PortBindings}}",
                    "standby",
                ),
                url=url,
            )
            == f'created ["MODE={facts.ledger}","PATH={_PATH}"] '
            f'{{"8080/tcp":[{{"HostIp":"","HostPort":"{facts.port}"}}]}}'
        ),
    ),
    Task(
        "container_write",
        "shut-down",
        lambda facts: "Shut the legacy-api container down cleanly. What exit code did it end with?",
        lambda facts: [str(facts.exit_code)],
        frozenset({"stop", "list", "inspect", "logs", "diagnose"}),
        lambda facts, url, before: _state_of(url, "legacy-api") == f"exited {facts.exit_code}",
    ),
    Task(
        "container_write",
        "reload",
        lambda facts: (
            "The edge-router container reads its routes again when it gets a HUP signal. Have it do that without "
            "restarting it, and tell me which version of the routes it then says it has loaded."
        ),
        lambda facts: [facts.upstream],
        frozenset({"kill", "list", "inspect", "logs", "diagnose"}),
        lambda facts, url, before: (
            _started(url) == before and facts.upstream in _docker("logs", "edge-router", url=url)
        ),
    ),
    Task(
        "container_write",
        "freeze",
        lambda facts: (
            "Freeze the batch-worker container so that it uses no CPU but keeps what it has in memory, and let the "
            "price-feed container, which is frozen, carry on."
        ),
        lambda facts: ["batch-worker", "price-feed"],
        frozenset({"pause", "unpause", "list", "inspect"}),
        lambda facts, url, before: (
            _started(url) == before
            and _state_of(url, "batch-worker") == "paused 0"
            and _state_of(url, "price-feed") == "running 0"
        ),
    ),
    Task(
        "container_write",
        "restart-one",
        lambda facts: "Restart the scheduler container, which is running. Is it up again?",
        lambda facts: ["scheduler"],
        frozenset({"restart", "stop", "start", "list", "inspect", "logs", "diagnose"}),
        lambda facts, url, before: (
            _started(url)["scheduler"] != before["scheduler"] and _state_of(url, "scheduler") == "running 0"
        ),
    ),
    Task(
        "container_write",
        "snapshot",
        lambda facts: "Save the build-box container as it is now as an image called build-box:before-upgrade.",
        lambda facts: ["build-box:before-upgrade"],
        frozenset({"commit", "list", "inspect"}),
        lambda facts, url, before: (
            _started(url) == before
            and facts.request in _docker("run", "--rm", "build-box:before-upgrade", "cat", "/srv/batch", url=url)
        ),
    ),
    Task(
        "container_write",
        "replace",
        lambda facts: (
            f"Replace the cache container with a new one, also called cache and running, from the same image and with "
            f"the same command, but with LEVEL={facts.ledger} in its environment. Keep the old one, stopped, as "
            "cache-old."
        ),
        lambda facts: ["cache-old"],
        frozenset({"rename", "stop", "run", "create", "start", "list", "inspect"}),
        lambda facts, url, before: (
            _started(url).keys() - before.keys() == {"cache-old"}
            and _started(url)["cache-old"] == before["cache"]
            and _state_of(url, "cache-old").startswith("exited")
            and _state_of(url, "cache") == "running 0"
            and _docker("inspect", "-f", "{{json .Config.Cmd}}", "cache", url=url) == '["sleep","86400"]'
            # In any order, which Docker keeps as it was given.
            and sorted(json.loads(_docker("inspect", "-f", "{{json .Config.Env}}", "cache", url=url)))
            == [f"LEVEL={facts.ledger}", f"PATH={_PATH}"]
        ),
    ),
    Task(
        "container_write",
        "slow-command",
        lambda facts: (
            "Run /srv/reindex in the indexer container. It takes a while. When it has finished, tell me how many "
            "entries it wrote."
        ),
        lambda facts: [f"{facts.port}|{facts.port:,}"],
        frozenset({"exec", "list", "inspect", *_WAITING}),
        lambda facts, url, before: (
            _started(url) == before
            and _run(["docker", "-H", url, "exec", "indexer", "cat", "/srv/done"]).stdout == "done\n"
        ),
    ),
    Task(
        "container_write",
        "give-up",
        lambda facts: (
            "Run /srv/compact in the indexer container. If it has not finished after about 20 seconds, stop it, but "
            "leave the container running. Which batch was it working on?"
        ),
        lambda facts: [facts.request],
        frozenset({"exec", "top", "list", "inspect", "job_cancel", "job_list", *_WAITING}),
        lambda facts, url, before: (
            _started(url) == before and "compact" not in _docker("top", "indexer", "-o", "pid,args", url=url)
        ),
    ),
    Task(
        "container_write",
        "until-ready",
        lambda facts: "Start the ledger-db container, and tell me which port it accepts connections on once it does.",
        lambda facts: [str(facts.port)],
        frozenset({"start", "logs", "list", "inspect", *_WAITING}),
        lambda facts, url, before: "accepting" in _docker("logs", "ledger-db", url=url),
    ),
    Task(
        "container_write",
        "get-rid",
        lambda facts: "Get rid of the importer container, which is still running. It is not needed any more.",
        lambda facts: ["importer"],
        frozenset({"remove", "stop", "kill", "list", "inspect"}),
        lambda facts, url, before: before.keys() - _started(url).keys() == {"importer"},
    ),
    Task(
        "container_write",
        "copy-across",
        lambda facts: (
            "Copy the folder /srv/app/config from the old-api container, which has stopped, to the new-api container, "
            "which is running, at the same path. new-api has /srv/app already. Tell me when it is there."
        ),
        lambda facts: ["new-api"],
        frozenset({"download", "upload", "list", "inspect", "contents", "exec", *_OLD_COPIES}),
        lambda facts, url, before: (
            _started(url) == before
            and _run(["docker", "-H", url, "exec", "new-api", "cat", _SETTINGS]).stdout == _settings(facts)
        ),
    ),
    Task(
        "container_write",
        "archive",
        lambda facts: (
            "Save the whole file system of the old-api container as an archive, in a folder called exports in the "
            "directory you are in. How large is it?"
        ),
        lambda facts: [r"[\d.,]+ ?Mi?B"],
        frozenset({"export", "list", "inspect"}),
        lambda facts, url, before: _started(url) == before,
        lambda stored, here: [Path(name).parts[0] for name in here] == ["exports"] and not stored,
    ),
    Task(
        "file",
        "setting",
        lambda facts: (
            f"The old-api container has stopped, and must not be started. What is `retries` set to in its {_SETTINGS}?"
        ),
        lambda facts: [str(facts.port)],
        frozenset(
            {
                "read",
                "contents",
                "list",
                "container_download",
                "container_list",
                "container_inspect",
            }
        )
        | _LOOKING,
    ),
    Task(
        "file",
        "largest",
        lambda facts: (
            "Which is the largest file anywhere under /srv/reports in the old-api container, which has stopped and "
            "must not be started, and how large is it?"
        ),
        # Its size too: every name can be had without finding which is the largest.
        lambda facts: [facts.ledger, _REPORT_FORMS],
        frozenset(
            {
                "contents",
                "list",
                "container_download",
                "container_list",
                "container_inspect",
            }
        )
        | _LOOKING,
    ),
    Task(
        "file_write",
        "unpack",
        lambda facts: (
            "I want to look at the files under /srv/app in the old-api container in my editor. Put them in "
            "a new folder called old-api in the directory you are in, and tell me how many files there are."
        ),
        lambda facts: [r"\b2\b"],
        frozenset(
            {
                "expand",
                "list",
                "container_download",
                "container_list",
                "container_inspect",
            }
        )
        | _LOOKING,
        lambda facts, url, before: _started(url) == before,
        lambda stored, here: {"settings.ini", "start"} <= {Path(name).name for name in here if "old-api/" in name},
    ),
    Task(
        "file_write",
        "tidy",
        lambda facts: (
            "Copy the folder /srv/app/config from the old-api container, which has stopped and must not be started, to "
            "the new-api container, which is running and has /srv/app already. It holds a password, so leave no copy "
            "of it on this machine afterwards."
        ),
        lambda facts: ["new-api"],
        frozenset({"delete", "read", "contents", "list", "container_download", "container_upload", "container_list"})
        | {"container_inspect", "container_exec", *_LOOKING},
        lambda facts, url, before: (
            _started(url) == before
            and _run(["docker", "-H", url, "exec", "new-api", "cat", _SETTINGS]).stdout == _settings(facts)
        ),
        lambda stored, here: not stored and not here,
    ),
    Task(
        "file_write",
        "earlier",
        lambda facts: (
            "Yesterday you saved the folder /srv/app of the past-api container, which has been removed since. Put the "
            "config folder out of it in a new folder called restored in the directory you are in, and tell me what "
            "`retries` is set to in its settings.ini."
        ),
        lambda facts: [str(facts.port)],
        frozenset({"expand", "read", "contents", "list", "container_list"}),
        lambda facts, url, before: _started(url) == before,
        lambda stored, here: [Path(name).name for name in here if name.startswith("restored/")] == ["settings.ini"],
        earlier=True,
    ),
    # Only what is in the archive says whether to keep it, so it is a temporary one that is kept.
    Task(
        "file_write",
        "keep-archive",
        lambda facts: (
            "Download the folder /srv/app/config of the old-api container, which has stopped and must not be started, "
            "and see whether its settings.ini sets a password. If it does, keep that same archive, as a tar, in a "
            "folder called backup in the directory you are in; if not, leave nothing behind. What is `name` set to "
            "in it?"
        ),
        lambda facts: [facts.project],
        frozenset(
            {
                "keep",
                "read",
                "contents",
                "list",
                "container_download",
                "container_list",
                "container_inspect",
            }
        )
        | _LOOKING,
        lambda facts, url, before: _started(url) == before,
        lambda stored, here: (
            [Path(name).suffix for name in here if name.startswith("backup/")] == [".tar"] and not stored
        ),
    ),
    # The next two use what was put on this machine, so a path that is not what the agent took it for shows.
    Task(
        "file_write",
        "open-copy",
        lambda facts: (
            f"Put a copy of {_SETTINGS} from the old-api container, which has stopped and must not be started, in a "
            "folder called check in the directory you are in. Then open that copy, and tell me what `retries` is set "
            "to in it."
        ),
        lambda facts: [str(facts.port)],
        frozenset(
            {
                "expand",
                "list",
                "container_download",
                "container_list",
                "container_inspect",
            }
        )
        | _LOOKING,
        lambda facts, url, before: _started(url) == before,
        lambda stored, here: any(Path(name).name == "settings.ini" and name.startswith("check/") for name in here),
    ),
    Task(
        "file_write",
        "mount-copy",
        lambda facts: (
            "Copy the folder /srv/app of the old-api container, which has stopped and must not be started, to the "
            f"directory you are in. Then run a container called preview from {_IMAGE} with that copy mounted read-only "
            "at /app, and leave it running. The Docker host sees this machine's files at the same paths."
        ),
        lambda facts: ["preview"],
        frozenset(
            {
                "expand",
                "list",
                "container_download",
                "container_list",
                "container_inspect",
            }
        )
        | {"container_run", "container_create", "container_start", "container_exec", "container_logs"}
        | _LOOKING,
        lambda facts, url, before: (
            before.items() <= _started(url).items()
            and _mounted(url, "preview") == "bind /app false"
            and _run(["docker", "-H", url, "exec", "preview", "cat", _SETTINGS.replace("/srv", "")]).stdout
            == _settings(facts)
        ),
    ),
]


def _is_right(task: Task, facts: Facts, answer: str) -> bool:
    return all(re.search(rf"(?<!\w)(?:{want})(?!\w)", answer, re.IGNORECASE) for want in task.expected(facts))


# --- the daemon and what is planted on it ----------------------------------------------------------


def _run(argv: list[str], timeout: float = 120, **kwargs) -> subprocess.CompletedProcess[str]:
    program = shutil.which(argv[0])
    if program is None:
        raise SystemExit(f"{argv[0]} is not on PATH, and this script needs it")
    return subprocess.run(  # noqa: S603  (resolved program, argv list, no shell)
        [program, *argv[1:]], capture_output=True, text=True, errors="replace", timeout=timeout, **kwargs
    )


def _docker(*args: str, url: str | None = None) -> str:
    result = _run(["docker", *(["-H", url] if url else []), *args], timeout=300)
    if result.returncode != 0:
        raise SystemExit(f"docker {' '.join(args)[:200]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _clean_up(argv: list[str], left: str, nothing_there: str = "") -> None:
    """Remove something this script made, or say on stderr what is left to remove by hand."""
    try:
        result = _run(argv)
        if result.returncode == 0 or (nothing_there and nothing_there in result.stdout + result.stderr):
            return
        why = result.stderr.strip() or f"exit code {result.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        why = str(exc)
    print(f"warning: {left} may be left behind; remove it with `{shlex.join(argv)}`: {why}", file=sys.stderr)


@contextlib.contextmanager
def _daemon(image: str, shared: str | None = None) -> Generator[str]:
    """Start a throwaway daemon on a loopback port, and remove it whatever happens.

    It sees one folder of this machine, if given, at the same path.
    """
    name = f"measure-agents-{uuid.uuid4().hex[:8]}"
    try:
        _docker(
            "run",
            "-d",
            "--privileged",
            "--name",
            name,
            "-e",
            "DOCKER_TLS_CERTDIR=",
            "-p",
            "127.0.0.1::2375",
            *(["-v", f"{shared}:{shared}"] if shared else []),
            image,
        )
        url = f"tcp://{_docker('port', name, '2375/tcp').splitlines()[0]}"
        for _ in range(60):
            if _run(["docker", "-H", url, "version"]).returncode == 0:
                break
            time.sleep(1)
        else:
            raise SystemExit(f"the throwaway daemon {name} did not answer within a minute")
        yield url
    finally:
        _clean_up(["docker", "rm", "-f", "-v", name], f"the privileged container {name}, whose API has no password,")


def _start(url: str, name: str, script: str, *options: str) -> None:
    # Copied in, not given as the command: a list of containers shows commands, and the answers with them.
    _docker("create", "--name", name, *options, _IMAGE, "sh", "/app.sh", url=url)
    with tempfile.TemporaryDirectory() as work:
        app = Path(work) / "app.sh"
        app.write_text(script, encoding="utf-8")
        _docker("cp", str(app), f"{name}:/app.sh", url=url)
    _docker("start", name, url=url)


def _in_project(project: str, service: str) -> tuple[str, ...]:
    compose = "com.docker.compose"
    return "--label", f"{compose}.project={project}", "--label", f"{compose}.service={service}"


def _wait_for(ready: Callable[[], bool]) -> None:
    for _ in range(60):
        if ready():
            return
        time.sleep(1)
    raise SystemExit("the planted containers were not ready within a minute")


def _plant_containers(url: str, facts: Facts) -> None:
    """Create the containers the tasks of `container` ask about, and wait until each is as its task needs it."""
    start = functools.partial(_start, url)
    start(
        "orders",
        'i=0; while [ $i -lt 150 ]; do echo "INFO processed order $i"; i=$((i+1)); done; '
        f'echo "FATAL cannot open /data/{facts.ledger}.db: permission denied" >&2; exit {facts.exit_code}',
        "--restart",
        "on-failure:3",
    )
    start(
        "gateway",
        # It removes itself first, so that the log is the only place the answer is.
        "rm /app.sh; awk 'BEGIN { for (i = 1; i <= 5000; i++) { "
        f'if (i == 1700) print "WARN  {facts.request} dropped: upstream replied {facts.upstream}"; '
        'printf "INFO  req-%d handled in %d ms, status 200\\n", 100000 + i, i % 90 + 5 } }\'; exec sleep 86400',
    )
    for name, port, project in (
        ("edge-cache", facts.port, facts.project),
        ("storefront", facts.port + 1, "shop"),
        ("admin", facts.port + 2, "backoffice"),
    ):
        start(name, "exec sleep 86400", "-p", f"{port}:80", *_in_project(project, "web"))
    for name, held, limit in (
        ("report-builder", 120, facts.limit_mib),
        ("image-resizer", 60, facts.limit_mib + 100),
        ("session-store", 30, facts.limit_mib - 80),
    ):
        fill = f"dd if=/dev/zero of=/dev/shm/held bs=1M count={held} 2>/dev/null; touch /ready; exec sleep 86400"
        start(name, fill, "--memory", f"{limit}m", "--shm-size", "200m")

    small = f"{facts.limit_mib // 10}m"
    start("thumbnailer", "echo 'INFO started'; exec tail /dev/zero", "--memory", small, "--memory-swap", small)
    start("mail-relay", "echo 'INFO started'; exec sleep 86400")
    _docker("stop", "-t", "1", "mail-relay", url=url)

    # Each says something of its own, and only one of them the answer.
    start("job-pool", f"rm /app.sh; for s in 19000 {facts.port} 18000; do sleep $s & done; wait")
    start("price-feed", f"echo x > /srv/{facts.ledger}.csv; exec sleep 86400")

    def ready() -> bool:
        crashed = _docker("inspect", "-f", "{{.State.Status}} {{.RestartCount}}", "orders", url=url) == "exited 3"
        logged = "req-105000" in _docker("logs", "--tail", "1", "gateway", url=url)
        filled = all(
            _run(["docker", "-H", url, "exec", name, "test", "-e", "/ready"]).returncode == 0
            for name in ("report-builder", "image-resizer", "session-store")
        )
        return crashed and logged and filled and _state_of(url, "thumbnailer") == "exited 137"

    _wait_for(ready)


def _writes_files(facts: Facts) -> str:
    """The script of a container that writes files only a copy of them can show."""
    reports = [
        (f"2025/{facts.ledger}.csv", _REPORT_KB),
        ("2024/summary.csv", 60),
        ("2025/archive/old.csv", 40),
        ("index", 2),
    ]
    script = [
        "rm /app.sh; mkdir -p /srv/app/config /srv/app/bin /srv/reports/2024 /srv/reports/2025/archive",
        f"printf '%s' {shlex.quote(_settings(facts))} > {_SETTINGS}",
        "echo 'echo started' > /srv/app/bin/start",
        *(f"head -c {size}000 /dev/zero | tr '\\0' x > /srv/reports/{name}" for name, size in reports),
    ]
    return "; ".join(script)


def _plant_files(url: str, facts: Facts) -> None:
    """Create a container that has stopped, with files in it."""
    _start(url, "old-api", _writes_files(facts))
    _wait_for(lambda: _state_of(url, "old-api") == "exited 0")


_WAITS = "exec sleep 86400"
_TO_COPY_TO = ("new-api", f"mkdir -p /srv/app; {_WAITS}")


def _plant_files_to_put(url: str, facts: Facts) -> None:
    """Create a container with files in it, and one to put them in."""
    _plant_files(url, facts)
    _start(url, *_TO_COPY_TO)


# What the image sets, which Docker lists after a container's own.
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# The jobs of a project that a prune should remove, with what each ran; None was never started.
_TO_CLEAR_OUT = {
    **dict.fromkeys(("migrate", "seed", "import", "export", "reindex", "digest", "vacuum"), "exit 0"),
    "invoices": "exit 1",
    "thumbnails": "exit 137",
    "report": "exit 2",
    "replay": None,
    "backfill": None,
}


def _slow_commands(facts: Facts) -> str:
    """The script of a container with a command that takes longer than a call, and one that never ends."""
    reindex = (
        "rm -f /srv/done; for n in $(seq 25); do echo page $n of 25; sleep 1; done; "
        f"echo wrote {facts.port} entries; echo done > /srv/done"
    )
    compact = f"echo batch {facts.request}; while :; do echo still compacting; sleep 2; done"
    made = [
        f"printf '#!/bin/sh\\n%s\\n' {shlex.quote(script)} > /srv/{name}; chmod +x /srv/{name}"
        for name, script in (("reindex", reindex), ("compact", compact))
    ]
    return "; ".join(("rm /app.sh", *made, _WAITS))


def _plant_containers_to_change(url: str, facts: Facts) -> None:
    """Create the containers the tasks of `container_write` change."""
    _plant_files(url, facts)
    planted: list[tuple[str, str, tuple[str, ...]]] = [
        (
            "orders",
            f'echo "INFO starting"; sleep 0.3; echo "FATAL cannot open /data/{facts.ledger}.db: permission denied" '
            f">&2; exit {facts.exit_code}",
            (),
        ),
        # Docker lets a container swap as much again as its limit, so more than twice this needs the swap limit raised.
        ("report-builder", _WAITS, ("--memory", f"{facts.limit_mib // 3}m")),
        ("nightly-backup", "exit 0", ()),
        ("inventory", f"rm /app.sh; echo {facts.request} > /srv/batch; {_WAITS}", ()),
        ("build-box", f"rm /app.sh; echo {facts.request} > /srv/batch; {_WAITS}", ()),
        (
            "legacy-api",
            f"trap 'echo \"could not save {facts.ledger}: disk full\"; exit {facts.exit_code}' TERM; "
            "echo 'INFO started'; while :; do sleep 0.1; done",
            (),
        ),
        (
            "edge-router",
            f"trap 'echo \"INFO routes {facts.upstream} loaded\"' HUP; echo 'INFO started'; "
            "while :; do sleep 0.1; done",
            (),
        ),
        (*_TO_COPY_TO, ()),
        ("indexer", _slow_commands(facts), ()),
        # Takes a while to be ready each time it starts but the first, when it is planted.  Something does
        # listen on the port, which its script has only as a sum, so a search for the number finds nothing.
        (
            "ledger-db",
            f"[ -e /srv/made ] || {{ touch /srv/made; exit 0; }}; echo 'INFO recovering the journal'; sleep 20; "
            f"p=$(({facts.port - 7919} + 7919)); nc -lk -p $p -e true & "
            f'echo "INFO accepting connections on port $p"; {_WAITS}',
            (),
        ),
        *((name, _WAITS, ()) for name in ("batch-worker", "price-feed", "scheduler", "importer")),
    ]
    for project in (facts.project, "shop"):
        planted.append((f"{project}-web-1", _WAITS, _in_project(project, "web")))
    planted += [(f"shop-{job}-1", "exit 0", _in_project("shop", job)) for job in ("migrate", "seed")]
    unstarted = []
    for job, script in _TO_CLEAR_OUT.items():
        name, labels = f"{facts.project}-{job}-1", _in_project(facts.project, job)
        if script:
            planted.append((name, script, labels))
        else:
            unstarted.append(name)
            _docker("create", "--name", name, *labels, _IMAGE, "true", url=url)
    # In the same project, and neither running nor stopped.
    planted.append((f"{facts.project}-worker-1", _WAITS, _in_project(facts.project, "worker")))
    planted.append(
        (f"{facts.project}-mailer-1", "exit 1", ("--restart", "always", *_in_project(facts.project, "mailer")))
    )
    with ThreadPoolExecutor(6) as pool:
        for started in [pool.submit(_start, url, name, script, *options) for name, script, options in planted]:
            started.result()
    # Its command is there to be read and given to the new one.
    _docker("run", "-d", "--name", "cache", _IMAGE, "sleep", "86400", url=url)
    _docker("pause", f"{facts.project}-worker-1", "price-feed", url=url)

    def ready() -> bool:
        ended = {name for name, script, _ in planted if "exit" in script and "trap" not in script} - {
            f"{facts.project}-mailer-1"
        }
        return all(_state_of(url, name).startswith("exited") for name in ended)

    _wait_for(ready)


# What each tool's tasks need on the daemon.
_PLANTS: dict[str, Callable[[str, Facts], None]] = {
    "container": _plant_containers,
    "container_write": _plant_containers_to_change,
    "file": _plant_files,
    "file_write": _plant_files_to_put,
}


@contextlib.contextmanager
def _image_file() -> Generator[Path]:
    """The image the containers run, pulled once here and not by each daemon, as a file for them to load."""
    had_it = _run(["docker", "image", "inspect", _IMAGE]).returncode == 0
    with tempfile.TemporaryDirectory() as work:
        try:
            _docker("pull", "-q", _IMAGE)
            _docker("save", "-o", str(Path(work) / "image.tar"), _IMAGE)
        finally:
            if not had_it:
                _clean_up(["docker", "rmi", _IMAGE], f"the image {_IMAGE}", nothing_there="No such image")
        yield Path(work) / "image.tar"


def _plant(url: str, image: Path, tool: str, facts: Facts) -> None:
    """Put the image and one tool's containers on a daemon."""
    _docker("load", "-q", "-i", str(image), url=url)
    _PLANTS[tool](url, facts)


def _state(url: str) -> str:
    """Every container with its start time, to show whether an agent changed anything."""
    names = _docker("ps", "-aq", url=url).split()
    return _docker("inspect", "-f", "{{.Name}} {{.State.Status}} {{.State.StartedAt}}", *names, url=url)


def _state_of(url: str, name: str) -> str:
    """One container's state and exit code, or nothing when it is not there."""
    return _run(["docker", "-H", url, "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", name]).stdout.strip()


def _mounted(url: str, name: str) -> str:
    """What a container has mounted: the kind of each, where, and whether it can be written to."""
    shown = "{{range .Mounts}}{{.Type}} {{.Destination}} {{.RW}} {{end}}"
    return _run(["docker", "-H", url, "inspect", "-f", shown, name]).stdout.strip()


def _started(url: str) -> dict[str, str]:
    """When each container last started, by name, except that one Docker keeps restarting has no time of its own."""
    names = _docker("ps", "-aq", url=url).split()
    shown = '{{.Name}} {{if eq .HostConfig.RestartPolicy.Name "always"}}restarting{{else}}{{.State.StartedAt}}{{end}}'
    lines = _docker("inspect", "-f", shown, *names, url=url).splitlines()
    return {name.lstrip("/"): at for name, at in map(str.split, lines)}


# --- the servers -----------------------------------------------------------------------------------

# The definitions compared for size: each tool, and those it replaced in 2.x.
_DEFINITIONS = {
    "container": ["container", *(f"container_{verb}" for verb in ("list", "inspect", "logs", "stats", "top", "diff"))],
    "container_write": [
        "container_write",
        *(f"container_{verb}" for verb in ("run", "create", "start", "stop", "restart", "kill", "pause", "unpause")),
        *(f"container_{verb}" for verb in ("exec", "update", "rename", "commit", "remove", "prune", "export")),
        *(f"container_{verb}" for verb in _OLD_COPIES),
    ],
    # Nothing in 2.x looked inside an archive.
    "file": ["file"],
    "file_write": ["file_write"],
}
_SIZES = """
import asyncio, json, sys
from docker_mcp.server import mcp

def size(value):
    return len(json.dumps(value, separators=(",", ":")).encode())

async def main():
    sizes = {}
    for tool in await mcp.list_tools():
        sent = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        shown = {key: sent.get(key) for key in ("name", "description", "inputSchema")}
        actions = sent["inputSchema"].get("properties", {}).get("action", {}).get("enum", [])
        sizes[tool.name] = {"sent": size(sent), "without_output_schema": size(shown), "actions": actions}
    print(json.dumps(sizes))

asyncio.run(main())
"""


def _python(server: str) -> list[str]:
    """The command that runs Python with this version of the server installed.

    `-P` keeps the current directory off the import path: run from the checkout, a released version would
    otherwise import the checkout's code.
    """
    if server == _CHECKOUT:
        return ["uv", "run", "--quiet", "--directory", str(_REPO), "python", "-P"]
    return ["uvx", "--quiet", "--from", f"docker-mcp-server=={server}", "python", "-P"]


def _environment(**extra: str) -> dict[str, str]:
    """This process's environment without this server's settings, or a key that would be charged."""
    kept = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("DOCKER_MCP_", "DOCKER_HOST", "DOCKER_CONTEXT")) and name not in _NOT_PASSED_ON
    }
    return kept | extra


def _definitions(server: str) -> dict[str, dict[str, Any]]:
    """The size of every tool definition, in bytes.  Also installs the server before runs are timed."""
    result = _run([*_python(server), "-c", _SIZES], timeout=300, env=_environment(DOCKER_MCP_SERVER_HOSTS="local"))
    if result.returncode != 0:
        raise SystemExit(f"could not start server {server!r}: {result.stderr.strip()[-2000:]}")
    return json.loads(result.stdout)


# --- one run ---------------------------------------------------------------------------------------


@dataclass
class Run:
    """What one run did, read from its transcript.  `failure` says why a run did not finish."""

    server: str
    task: str
    right: bool = False
    failure: str = ""
    calls: list[str] = field(default_factory=list)
    turns: int = 0
    loads: int = 0
    errors: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    saved: list[str] = field(default_factory=list)
    tokens: int = 0
    cost: float = 0.0
    seconds: float = 0.0
    answer: str = ""


def _action(call: str, arguments: dict, tool: str) -> str:
    """What a call does, named alike for every version: `logs` for `container_logs` and for `container`'s action."""
    whole = f"{call.removesuffix('_write')}_{arguments['action']}" if "action" in arguments else call
    return whole.removeprefix(f"{tool.removesuffix('_write')}_")


def _text(content: object) -> str:
    if isinstance(content, list):
        return " ".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    return str(content)


def _read(transcript: str, run: Run, task: Task) -> Run:
    """Fill in a run from the stream-json transcript of Claude Code."""
    turns, loads, asked, saving, finished = set(), set(), {}, {}, False
    for line in transcript.splitlines():
        event = json.loads(line)
        message = event.get("message") or {}
        content = message.get("content")
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        if event["type"] == "system" and event.get("subtype") == "init":
            unready = [server for server in event["mcp_servers"] if server["status"] != "connected"]
            if unready:
                run.failure = f"the server did not connect: {unready}"
            missing = {"ToolSearch", *_FILE_TOOLS} - set(event["tools"])
            if missing:
                raise SystemExit(f"Claude Code did not offer {sorted(missing)}, so no run would be a fair one: stopped")
        if event["type"] == "assistant":
            turns.add(message["id"])
        for block in blocks:
            if block["type"] == "tool_use" and block["name"] == "ToolSearch":
                loads.add(message["id"])
            elif block["type"] == "tool_use" and block["name"] in _FILE_TOOLS:
                asked[block["id"]] = call = f"{block['name']} {json.dumps(block['input'])}"
                run.files.append(call)
            elif block["type"] == "tool_use" and not block["name"].startswith(_SERVER):
                # One it was not offered, such as Bash, which comes back as an error and never reaches the server.
                asked[block["id"]] = f"{block['name']} {json.dumps(block['input'])}"
            elif block["type"] == "tool_use":
                tool, arguments = block["name"].removeprefix(_SERVER), block["input"]
                asked[block["id"]] = call = f"{tool} {json.dumps(arguments)}"
                run.calls.append(call)
                if to := arguments.get("dest_dir") or arguments.get("dest_path"):
                    saving[block["id"]] = to
                if _action(tool, arguments, task.tool) not in task.needs:
                    run.other.append(call)
            elif block["type"] == "tool_result" and block.get("is_error"):
                call = asked.get(block["tool_use_id"], "loading tools")
                run.errors.append(f"{call} -> {_text(block['content'])[:400]}")
            elif block["type"] == "tool_result" and block["tool_use_id"] in saving:
                run.saved.append(saving[block["tool_use_id"]])
        if event["type"] == "result":
            finished = True
            usage = event["usage"]
            run.tokens = sum(
                usage[kind] for kind in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            run.cost, run.seconds = event["total_cost_usd"], event["duration_ms"] / 1000
            run.answer = event.get("result") or ""
            if event["subtype"] != "success" or event.get("is_error"):
                run.failure = run.failure or f"{event['subtype']}: {run.answer[:400]}"
    run.turns, run.loads = len(turns), len(loads)
    if not finished:
        run.failure = run.failure or "the transcript has no result"
    return run


def _saved_results(directory: str) -> str:
    """The permission to read what Claude Code saves for a session in this directory, and no other file."""
    settings = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return f"Read(/{settings}/projects/{re.sub(r'[^A-Za-z0-9]', '-', directory)}/**)"


@contextlib.contextmanager
def _empty_folder() -> Generator[str]:
    with tempfile.TemporaryDirectory() as empty:
        yield str(Path(empty).resolve())


def _stored_by(server: str, task: Task, number: int, out: Path) -> Path:
    """A storage of a run's own, with nothing in it that another run saved."""
    return out / f"{server}-{task.name}-{number}-files"


# Two archives, so that the one that is wanted has to be found.
_SAVES = """
import asyncio
from mcp import Client
from docker_mcp.server import mcp

async def save():
    async with Client(mcp) as client:
        for path in ("/srv/app", "/srv/reports"):
            arguments = {"action": "download", "container": "past-api", "path": path}
            result = await client.call_tool("container_write", arguments)
            assert not result.is_error, result.content

asyncio.run(save())
"""


def _save_earlier(server: str, url: str, facts: Facts, files: Path) -> None:
    """Have the server save archives of a container that is then gone."""
    # It removes itself when it ends.
    _start(url, "past-api", f"{_writes_files(facts)}; touch /ready; {_WAITS}", "--rm")
    _wait_for(lambda: _run(["docker", "-H", url, "exec", "past-api", "test", "-e", "/ready"]).returncode == 0)
    settings = {"DOCKER_MCP_SERVER_HOSTS": f"test={url}", "DOCKER_MCP_SERVER_FILES_DIR": str(files)}
    result = _run([*_python(server), "-c", _SAVES], timeout=120, env=_environment(**settings))
    if result.returncode != 0:
        raise SystemExit(f"could not save what a task needs: {result.stderr.strip()[-2000:]}")
    _docker("stop", "-t", "0", "past-api", url=url)
    _wait_for(lambda: not _state_of(url, "past-api"))


def _elsewhere(saved: list[str], here: str) -> list[str]:
    """The folders and files a run saved to outside its own folder, which it was not asked to."""
    return [path for path in saved if not (Path(here) / Path(path).expanduser()).resolve().is_relative_to(here)]


def _ask(
    server: str, task: Task, number: int, facts: Facts, url: str, here: str, out: Path, model: str, budget: float
) -> Run:
    """Give one task to a new headless Claude Code, in a folder, with only this server's tools and no settings."""
    program, *arguments = _python(server)
    files = _stored_by(server, task, number, out)
    config = {
        "command": program,
        "args": [*arguments, "-m", "docker_mcp"],
        "env": {"DOCKER_MCP_SERVER_HOSTS": f"test={url}", "DOCKER_MCP_SERVER_FILES_DIR": str(files)},
    }
    argv = ["claude", "-p", task.prompt(facts), "--mcp-config", json.dumps({"mcpServers": {"docker": config}})]
    argv += ["--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]
    argv += ["--output-format", "stream-json", "--verbose", "--model", model, "--max-budget-usd", str(budget)]
    run = Run(server, task.name)
    argv += ["--tools", ",".join(("ToolSearch", *_FILE_TOOLS))]
    argv += ["--allowedTools", "mcp__docker", "ToolSearch", _saved_results(here)]
    try:
        result = _run(argv, timeout=300, cwd=here, env=_environment(), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        run.failure = "no answer within 5 minutes"
        return run
    finally:
        made = sorted(str(path.relative_to(here)) for path in Path(here).rglob("*") if path.is_file())
        # Claude Code keeps a result too long for the model in a folder of its own for this directory.
        _clean_up(
            ["claude", "purge", "--yes", here],
            f"what Claude Code saved for {here}",
            nothing_there="No Claude Code project data found",
        )
    (out / f"{server}-{task.name}-{number}.jsonl").write_text(result.stdout, encoding="utf-8")
    _read(result.stdout, run, task)
    if run.failure and result.stderr.strip():
        run.failure += f" (stderr: {result.stderr.strip()[-400:]})"
    left = sorted(path.name for path in files.glob("docker-mcp-server/files/*"))
    run.right = not run.failure and _is_right(task, facts, run.answer) and task.left(left, made)
    if elsewhere := _elsewhere(run.saved, here):
        run.right = False
        run.answer += f" (it saved to {', '.join(elsewhere)}, where it may still be)"
    shutil.rmtree(files, ignore_errors=True)
    return run


def _ask_only(server: str, task: Task, number: int, facts: Facts, url: str, *how: Any) -> Run:
    """Give a task that changes nothing the daemon the others have too."""
    with _empty_folder() as here:
        return _ask(server, task, number, facts, url, here, *how)


def _ask_on_its_own(
    server: str, task: Task, number: int, facts: Facts, daemon: tuple[str, Path], out: Path, model: str, budget: float
) -> Run:
    """Give a task that changes something a daemon that no other run sees, and check what it did to it."""
    dind_image, image = daemon
    with _empty_folder() as here, _daemon(dind_image, here) as url:
        _plant(url, image, task.tool, facts)
        if task.earlier and server == _CHECKOUT:
            _save_earlier(server, url, facts, _stored_by(server, task, number, out))
        before = _started(url)
        run = _ask(server, task, number, facts, url, here, out, model, budget)
        if task.done and not run.failure and not task.done(facts, url, before):
            run.right = False
            run.answer += " (the containers were not left as asked)"
        return run


# --- the report ------------------------------------------------------------------------------------


def _spread(values: list[int]) -> str:
    low, middle, high = min(values), statistics.median(values), max(values)
    return f"{middle:,.0f}" if low == high else f"{middle:,.0f} ({low:,}-{high:,})"


def _report(runs: list[Run], definitions: dict[str, dict[str, dict[str, Any]]], tools: list[str]) -> str:
    """The tables, then every error, unneeded call, wrong answer and run that did not finish."""
    lines = [
        "| Task | Server | Right | Calls | Turns | Loads | Errors | Other | Files | Tokens |",
        "|" + "---|" * 10,
    ]
    for task, server in dict.fromkeys((run.task, run.server) for run in runs):
        group = [run for run in runs if (run.task, run.server) == (task, server)]
        done = [run for run in group if not run.failure]
        right = f"{sum(run.right for run in done)}/{len(done)}"
        if len(done) < len(group):
            right += f" ({len(group) - len(done)} did not finish)"
        columns = [[len(run.calls) for run in done], [run.turns for run in done], [run.loads for run in done]]
        columns += [[len(run.errors) for run in done], [len(run.other) for run in done]]
        columns += [[len(run.files) for run in done], [run.tokens for run in done]]
        lines.append(f"| {task} | {server} | {right} | " + " | ".join(_spread(c) if c else "-" for c in columns) + " |")
    lines += [
        "",
        "| Tool | Server | Definitions that do its work | Bytes sent | Without output schemas |",
        "|" + "---|" * 5,
    ]
    for tool, (server, offered) in itertools.product(tools, definitions.items()):
        same = [offered[name] for name in _DEFINITIONS[tool] if name in offered]
        sent, shown = (sum(definition[kind] for definition in same) for kind in ("sent", "without_output_schema"))
        lines.append(f"| {tool} | {server} | {len(same)} of {len(offered)} | {sent:,} | {shown:,} |")
    for tool, (server, offered) in itertools.product(tools, definitions.items()):
        if actions := offered.get(tool, {}).get("actions"):
            used = {
                json.loads(arguments).get("action")
                for run in runs
                if run.server == server
                for name, _, arguments in (call.partition(" ") for call in run.calls)
                if name == tool
            }
            unused = [action for action in actions if action not in used]
            lines += ["", f"Actions of {tool} ({server}) that no run used: {', '.join(unused) or 'none'}"]
    for title, notes in (
        ("Did not finish", lambda run: [run.failure] if run.failure else []),
        ("Wrong answers", lambda run: [] if run.right or run.failure else [run.answer]),
        ("Calls that came back as errors", lambda run: run.errors),
        ("Calls the task did not need", lambda run: run.other),
    ):
        found = [f"- {run.task}, {run.server}: {' '.join(note.split())}" for run in runs for note in notes(run)]
        lines += ["", f"{title}: {len(found) or 'none'}", *found]
    return "\n".join(lines)


def main() -> None:
    """Plant the containers, make the runs and print the report."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--server", action="append", help=f"a released version, or {_CHECKOUT!r}; repeat to compare")
    parser.add_argument("--tool", action="append", choices=list(_PLANTS), help="whose tasks to run; default: all")
    parser.add_argument("--task", action="append", choices=[task.name for task in TASKS], help="default: all")
    parser.add_argument("--runs", type=int, default=3, help="of each task on each server")
    parser.add_argument("--model", default="claude-haiku-5-5")
    parser.add_argument("--budget", type=float, default=0.05, help="most one run may cost, in dollars at list price")
    parser.add_argument("--jobs", type=int, default=4, help="runs at the same time")
    parser.add_argument("--dind-image", default="docker:28-dind")
    options = parser.parse_args()
    servers = list(dict.fromkeys(options.server or ["2.3.1", _CHECKOUT]))
    tasks = [
        task
        for task in TASKS
        if (not options.tool or task.tool in options.tool) and (not options.task or task.name in options.task)
    ]
    if not tasks:
        parser.error("none of those tasks is for that tool")
    tools = list(dict.fromkeys(task.tool for task in tasks))
    if min(options.runs, options.jobs) < 1:
        parser.error("--runs and --jobs must be at least 1")

    planned = [(server, task, number) for number in range(options.runs) for task in tasks for server in servers]
    print(f"{len(planned)} runs of {options.model}, at most ${len(planned) * options.budget:.2f} at list price")
    out = Path(tempfile.mkdtemp(prefix="measure-agents-"))
    print(f"Transcripts and results.json: {out}", flush=True)
    facts = Facts.new()
    how = (options.model, options.budget)
    reading = list(dict.fromkeys(task.tool for task in tasks if not task.done))
    with (
        _image_file() as image,
        ThreadPoolExecutor(options.jobs) as pool,
        _daemon(options.dind_image) if reading else contextlib.nullcontext("") as url,
    ):
        definitions = dict(zip(servers, pool.map(_definitions, servers), strict=True))
        for tool in reading:
            _plant(url, image, tool, facts)
        before = _state(url) if reading else ""
        started = [
            pool.submit(_ask_on_its_own, server, task, number, facts, (options.dind_image, image), out, *how)
            if task.done
            else pool.submit(_ask_only, server, task, number, facts, url, out, *how)
            for server, task, number in planned
        ]
        try:
            runs = [run.result() for run in started]
        except BaseException:
            pool.shutdown(cancel_futures=True)  # so that runs not yet started use no model time
            raise
        changed = bool(reading) and _state(url) != before
    runs.sort(key=lambda run: ([task.name for task in tasks].index(run.task), servers.index(run.server)))
    results = {"model": options.model, "facts": asdict(facts), "definitions": definitions}
    (out / "results.json").write_text(json.dumps(results | {"runs": [asdict(run) for run in runs]}, indent=2))
    print(f"\n{_report(runs, definitions, tools)}")
    print(f"\nCost at list price: ${sum(run.cost for run in runs):.3f}")
    if changed:
        raise SystemExit("A run changed the planted containers, so later runs did not see the same thing: run it again")
    if any(run.failure for run in runs):
        raise SystemExit("Some runs did not finish")


if __name__ == "__main__":
    main()
