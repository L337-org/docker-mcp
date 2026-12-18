"""JSON text as this server puts it on the wire: compact, with no layout whitespace.

Indentation carries nothing an agent can use, yet it is a large share of every structured result and the
share grows with nesting depth.  Tool results and JSON resource bodies are both written through here, so
the two cannot drift apart.
"""

from typing import Any

from pydantic import ConfigDict, TypeAdapter

# `constants` writes NaN and Infinity as the SDK's `pydantic_core.to_json` does by default, rather than as
# the `null` pydantic's own default would turn them into, so no float changes value on the way out.
_ANY = TypeAdapter(Any, config=ConfigDict(ser_json_inf_nan="constants"))


def compact_json(value: Any) -> str:
    """Render a value as JSON text with no layout whitespace.

    Renders as the MCP SDK does for a tool's text block (`pydantic_core.to_json` with `fallback=str`),
    reached through pydantic's public API, so a tool result parses to exactly the data it did when the
    SDK indented it: a type JSON has no form for is written as its `str()`, NaN and Infinity as those
    literals, and non-ASCII text as itself rather than escaped.  tests/test_json_text.py holds the two
    renderings equal.

    Args:
        value: the data to render

    Returns:
        str: the JSON text, with no whitespace outside string values
    """
    return _ANY.dump_json(value, fallback=str).decode()
