"""JSON text as this server puts it on the wire: compact, with no layout whitespace.

Indentation carries nothing an agent can use, yet it is a large share of every structured result and the
share grows with nesting depth.  Tool results and JSON resource bodies are both written through here, so
the two cannot drift apart.
"""

from typing import Any

from pydantic import TypeAdapter

_ANY = TypeAdapter(Any)


def compact_json(value: Any) -> str:
    """Render a value as JSON text with no layout whitespace.

    This is the encoder the MCP SDK uses for a tool's text block (`pydantic_core.to_json`, reached
    through pydantic's public API), so a tool result parses to exactly the data it did when the SDK
    indented it: a type JSON has no form for is written as its `str()`, and non-ASCII text is written
    as itself rather than escaped.

    Args:
        value: the data to render

    Returns:
        str: the JSON text, with no whitespace outside string values
    """
    return _ANY.dump_json(value, fallback=str).decode()
