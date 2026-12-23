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

# What the server offers now, which is nothing: the 2.x tools are gone and the 3.0 ones are not here yet.  Each
# tool, prompt or resource added raises its ceiling to what it measures plus about two per cent: enough that
# ordinary rewording does not trip the gate, little enough that real growth does.
MAX_SINGLE_TOOL_WIRE_BYTES = 0
MAX_TOOL_WIRE_BYTES = 0
MAX_PROMPT_WIRE_BYTES = 0
MAX_RESOURCE_WIRE_BYTES = 0  # resources and templates together
# The default rendering only: the host caveat adds to it, and `tests/test_server.py` checks the longest
# rendering against `INSTRUCTIONS_CHAR_LIMIT`, so this ceiling only has to stop the default creeping up.
MAX_INSTRUCTIONS_BYTES = 64  # 63
MAX_TOTAL_WIRE_BYTES = 64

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
