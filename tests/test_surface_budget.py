"""A budget on the advertised surface, because AC.1.2 makes its size a tracked metric.

Every byte here is paid for by every client on every session, before it has asked for anything.
A surface as wide as Docker's makes that the dominant cost of using the server at all, which is why it needs a
number attached rather than an intention.

WHAT IS MEASURED IS THE WIRE FORM, not the docstring. A tool costs its name, its description and
its whole input schema, and the schema is a large share of it.  Measuring docstrings alone would go green on a
change that added twenty parameters.

Bytes rather than tokens, deliberately. Tokens are what a model actually pays, but they need a
tokenizer pinned to a model that changes under us, and the figure then moves without the surface
moving - which is why `scripts/measure-comparison-figures.py` reports tokens and is explicitly
not a gate. Bytes are deterministic, need no dependency, and move when and only when the surface
does. This is a ratchet, not an accounting system.

RAISING A BUDGET IS A DELIBERATE DECISION, not a way to make a red test green. The number is the
point: it forces the question "is this new parameter worth what every session will pay for it?"
to be asked once, in a pull request, rather than never.
"""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

from docker.errors import NotFound

from tests.conftest import docker_clients
from tests.test_archives import DIR, tar
from tests.test_container_tool import Docker, made
from tests.test_files import keep_as_stored
from tests.test_tool_contract import CALLS, EXAMPLES, a_job, with_new_places

# Each tool, prompt or resource added raises its ceiling to what it measures plus about two per cent: enough that
# ordinary rewording does not trip the gate, little enough that real growth does.
MAX_SINGLE_TOOL_WIRE_BYTES = 19_260
MAX_TOOL_WIRE_BYTES = 54_870
MAX_PROMPT_WIRE_BYTES = 0
MAX_RESOURCE_WIRE_BYTES = 0  # resources and templates together
# The default rendering only: the host caveat adds to it, and `tests/test_server.py` checks the longest
# rendering against `INSTRUCTIONS_CHAR_LIMIT`, so this ceiling only has to stop the default creeping up.
MAX_INSTRUCTIONS_BYTES = 750
MAX_TOTAL_WIRE_BYTES = 55_620
# What each action's default result may take on the sample objects below, held to the same two per cent.
MAX_DEFAULT_RESULT_BYTES = {
    "container list": 5_039,
    "container contents": 150,
    "container read": 3_130,
    "container inspect": 966,
    "container logs": 10_097,
    "container stats": 361,
    "container stats of all": 7_880,
    "container top": 602,
    "container diff": 650,
    "container diagnose": 3_745,
    "container_write run": 290,
    "container_write run with wait": 20_068,
    "container_write create": 194,
    "container_write start": 311,
    "container_write stop": 220,
    "container_write restart": 316,
    "container_write kill": 252,
    "container_write pause": 220,
    "container_write unpause": 226,
    "container_write exec": 117,
    "container_write update": 285,
    "container_write rename": 228,
    "container_write commit": 242,
    "container_write remove": 135,
    "container_write prune": 1_299,
    "container_write prune with dry_run": 2_870,
    "container_write download": 156,
    "container_write download with extract, dest_dir": 340,
    "container_write upload": 168,
    "container_write export": 134,
    # Those that write one give its path, which is as long as the test's own directory.
    "file list": 445,
    "file contents": 4_794,
    "file read": 3_200,
    "file_write expand": 830,
    "file_write keep": 260,
    "file_write delete": 62,
    "job wait": 105,
    "job wait with job": 87,
    "job list": 1_450,
    "job_write cancel": 200,
}

# Measured in a child, because this process also has the tools `tests/stand_in.py` registers.
_MEASURE = """
import asyncio, json
from docker_mcp.server import mcp

def wire(item):
    return len(json.dumps(item.model_dump(mode="json"), separators=(",", ":")).encode())

async def measure():
    resources = [*await mcp.list_resources(), *await mcp.list_resource_templates()]
    return {
        "per_tool": {tool.name: wire(tool) for tool in await mcp.list_tools()},
        "prompts": sum(map(wire, await mcp.list_prompts())),
        "resources": sum(map(wire, resources)),
        "instructions": len((mcp.instructions or "").encode()),
    }

print(json.dumps(asyncio.run(measure())))
"""


@dataclass(frozen=True)
class Surface:
    """The advertised surface, measured in bytes as a client would receive it."""

    per_tool: dict[str, int]
    prompts: int
    resources: int
    instructions: int

    @property
    def tools(self) -> int:
        return sum(self.per_tool.values())


def _surface() -> Surface:
    """Measure what the server offers with its default configuration.

    Every server setting is left out of the child's environment, since a switch would shrink the surface
    and the budgets would then pass on a fragment.

    Returns:
        Surface: wire sizes of the tools, prompts, resources and instructions
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith("DOCKER_MCP_SERVER_")}
    child = subprocess.run(  # noqa: S603 - our own interpreter and a fixed script
        [sys.executable, "-c", _MEASURE], capture_output=True, text=True, timeout=60, env=env
    )
    assert child.returncode == 0, child.stderr
    return Surface(**json.loads(child.stdout))


def test_no_single_tool_exceeds_its_share_of_the_surface() -> None:
    """One tool should not be able to grow without anyone noticing which one it was.

    The per-tool ceiling is what makes a total-only budget honest: without it, one tool can take
    a thousand bytes while another gives them back, and the total says nothing happened.
    """
    per_tool = _surface().per_tool
    over = {name: size for name, size in per_tool.items() if size > MAX_SINGLE_TOOL_WIRE_BYTES}
    assert not over, (
        f"over the {MAX_SINGLE_TOOL_WIRE_BYTES}-byte per-tool ceiling: "
        + ", ".join(f"{n} at {s}" for n, s in sorted(over.items(), key=lambda kv: -kv[1]))
        + ". Either trim it, or raise the ceiling deliberately and say in the commit message "
        "what the extra bytes buy on every session"
    )


def test_the_advertised_surface_stays_within_budget() -> None:
    """Each component and the whole, so a regression names the part that grew.

    Reported together rather than one assertion at a time: a change that moves bytes from tools
    into prompts should be legible as that, not as two separate runs.
    """
    surface = _surface()
    budgets = {
        "tools": (surface.tools, MAX_TOOL_WIRE_BYTES),
        "prompts": (surface.prompts, MAX_PROMPT_WIRE_BYTES),
        "resources": (surface.resources, MAX_RESOURCE_WIRE_BYTES),
        "instructions": (surface.instructions, MAX_INSTRUCTIONS_BYTES),
    }
    total = sum(actual for actual, _ in budgets.values())
    budgets["TOTAL"] = (total, MAX_TOTAL_WIRE_BYTES)

    over = {part: (actual, cap) for part, (actual, cap) in budgets.items() if actual > cap}
    assert not over, (
        "the advertised surface is over budget:\n  "
        + "\n  ".join(f"{part}: {actual} bytes, over {cap} by {actual - cap}" for part, (actual, cap) in over.items())
        + "\n\nRaising a budget is a deliberate decision, not a way to make this green. "
        "Every byte is paid for by every client on every session before it asks for anything."
    )


# --- default results -------------------------------------------------------------------------------


def _busy_container(number: int):
    """A container as a Compose project of ordinary size has them: published ports, networks, mounts, limits, a log."""
    name = f"shop-service{number}-1"
    networks = {"Networks": {net: {"IPAddress": f"172.18.{index}.{number + 2}"} for index, net in enumerate("ab")}}
    labels = {f"com.docker.compose.{key}": value for key, value in {"project": "shop", "service": name[5:-2]}.items()}
    labels |= {f"com.docker.compose.{key}": "x" * 40 for key in ("config-hash", "image", "version", "container-number")}
    container = made(
        name,
        text="Up 5 hours (healthy)",
        Labels=labels,
        Env=[f"SETTING_{index}=value-{index}" for index in range(15)],
    )
    container.attrs |= {
        "Path": "docker-entrypoint.sh",
        "Args": ["server", "--port", "8080"],
        "NetworkSettings": networks
        | {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(8000 + number)}]}},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "Memory": 512 * 1024 * 1024},
    }
    container.entry |= {
        "Labels": labels,
        "NetworkSettings": networks,
        "Ports": [{"IP": "127.0.0.1", "PrivatePort": 8080, "PublicPort": 8000 + number, "Type": "tcp"}],
    }
    lines = [
        f"2026-01-02T03:04:05.000000000Z INFO request {line:04} handled in 12 ms, status 200" for line in range(400)
    ]
    container.logs.side_effect = lambda **asked: iter(
        ["\n".join(lines if asked["tail"] == "all" else lines[-asked["tail"] :]).encode()] if asked["stdout"] else []
    )
    container.top.return_value = {
        "Titles": ["UID", "PID", "PPID", "C", "STIME", "TTY", "TIME", "CMD"],
        "Processes": [["root", str(pid), "1", "0", "10:00", "?", "00:00:01", "server --port 8080"] for pid in range(5)],
    }
    container.diff.return_value = [{"Kind": 1, "Path": f"/var/cache/app/file{index}"} for index in range(20)]
    return container


def test_default_results_stay_within_budget(ask, monkeypatch, tmp_path) -> None:
    """What a call costs an agent that asked for nothing in particular, on twenty containers like the one above.

    A definition is paid for once a session and a result on every call, so the results are the larger cost.
    """
    docker_client = Docker(*map(_busy_container, range(20)))
    # A folder of settings as a service has it.
    setting = "".join(f"setting_{line:03} = value-{line}\n" for line in range(120))
    pages = [(f"etc/service.d/{number:02}-part.conf", setting) for number in range(60)]
    settings = tar(("etc", *DIR), ("etc/app.conf", setting), ("etc/service.d", *DIR), *pages)
    keep_as_stored(monkeypatch, settings)
    web = docker_client.containers.get("shop-service1-1")
    downloaded = web.get_archive

    def get_archive(path):
        if path == "/etc/app.conf":
            return iter([tar(("app.conf", setting)).getvalue()]), {}
        if path != "/etc/etc":  # where the upload puts it
            return downloaded(path)
        if not web.put_archive.called:
            raise NotFound("no such file", MagicMock(status_code=404))
        return iter([settings.getvalue()]), {}

    web.get_archive = get_archive
    events = [{"time": 1767323045 + index, "Action": "start"} for index in range(10)]
    with (
        docker_clients(return_value=docker_client),
        patch("docker_mcp.backend.containers.system_events", return_value=events),
    ):
        sizes = {}
        for _ in range(10):
            a_job(ended=True)
        for tool, action, arguments in CALLS:
            named = {key: "shop-service1-1" if value == "web" else value for key, value in arguments.items()}
            if tool == "file_write":
                keep_as_stored(monkeypatch, settings)  # again, as the last action may have moved it
            result = ask(tool, action=action, **with_new_places(named, tmp_path))
            assert not result.is_error, result.content[0].text
            call = f"{tool} {action}"
            if call in sizes:
                asked = ", ".join(key for key in arguments if key not in EXAMPLES[tool][action])
                call += f" with {asked}" if asked else " of all"
            sizes[call] = len(result.content[0].text.encode())
    assert set(sizes) == set(MAX_DEFAULT_RESULT_BYTES), "every action needs a ceiling, and only actions there are"
    over = {call: size for call, size in sizes.items() if size > MAX_DEFAULT_RESULT_BYTES[call]}
    assert not over, f"default results over their ceilings: {over}"
