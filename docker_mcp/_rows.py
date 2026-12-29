"""Choosing and laying out a result's rows: the search, one list from several hosts, and paging.

Rows are redacted before they get here, so a search cannot find out whether a hidden value is there.
"""

import json
import subprocess
from collections.abc import Mapping
from typing import Any

from docker_mcp._actions import CONTEXT, Action
from docker_mcp._logs import as_written
from docker_mcp.backend._cli import run_python
from docker_mcp.backend._results import PAGE_BUDGET_CHARS, first_rows
from docker_mcp.exceptions import ToolInputError

# Between lines of text in a search's context that were not next to each other, as grep prints it.
_GAP = "--"


def _text_of(row: Any) -> str:
    if isinstance(row, dict):
        return " ".join(_text_of(value) for key, value in row.items() if key != "host")
    if isinstance(row, list):
        return " ".join(map(_text_of, row))
    return str(row)


# Matching holds Python's one lock and cannot be interrupted, so a pattern that backtracks without end would stop
# every other call too.  In a process of its own it can be stopped.
_MATCH_SECONDS = 10.0
_MATCHER = """
import json, re, sys
pattern, texts = json.load(sys.stdin.buffer)
try:
    found = re.compile(pattern, re.IGNORECASE).search
except (re.error, OverflowError, RecursionError) as exc:
    answer = str(exc)
else:
    answer = [index for index, text in enumerate(texts) if found(text)]
json.dump(answer, sys.stdout)
"""


def _hits(texts: list[str], match: str, regex: bool) -> list[int]:
    if not regex:
        folded = match.casefold()
        return [index for index, text in enumerate(texts) if folded in text.casefold()]
    try:
        answer = json.loads(run_python(_MATCHER, json.dumps([match, texts]).encode(), timeout=_MATCH_SECONDS))
    except subprocess.TimeoutExpired:
        raise ToolInputError(
            f"`match` was stopped after {_MATCH_SECONDS:.0f} seconds as a regular expression: simplify it, as a "
            "repeat inside a repeat such as `(a+)+` can take for ever, or leave out `regex`."
        ) from None
    if isinstance(answer, str):
        raise ToolInputError(
            f"`match` is not a valid regular expression ({answer}): correct it, or leave out `regex` to search for it "
            "as text."
        )
    return answer


def _search(rows: list[Any], match: str, regex: bool, context: int) -> tuple[list[Any], int]:
    """The rows that match, with their neighbours when asked for.

    The rows are already redacted, so a search cannot find out whether a hidden value is there.

    Args:
        rows: the rows
        match: what to look for
        regex: whether it is a regular expression
        context: how many rows to keep either side of each match

    Returns:
        tuple: the rows to return, and how many matched
    """
    hits = _hits([as_written(row) if isinstance(row, str) else _text_of(row) for row in rows], match, regex)
    if not context:
        return [rows[index] for index in hits], len(hits)
    keep = sorted({near for hit in hits for near in range(max(hit - context, 0), min(hit + context + 1, len(rows)))})
    shown: list[Any] = []
    for position, index in enumerate(keep):
        if position and index != keep[position - 1] + 1 and isinstance(rows[index], str):
            shown.append(_GAP)
        shown.append(rows[index])
    return shown, len(hits)


def joined(answers: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    """One result from several hosts': rows and names tagged with their host, and numbers added up.

    Args:
        answers: each host's result

    Returns:
        dict: the joined result
    """
    result: dict[str, Any] = {}
    for label, answer in answers.items():
        for key, value in answer.items():
            if isinstance(value, list):
                rows = [{"host": label, **row} if isinstance(row, dict) else f"{label}: {row}" for row in value]
                result.setdefault(key, []).extend(rows)
            elif isinstance(value, dict):
                result.setdefault(key, {}).update({f"{label}: {name}": item for name, item in value.items()})
            else:
                result[key] = result.get(key, 0) + value
    return result


def page(
    action: Action, payload: dict[str, Any], shared: dict[str, Any], identity: str, *, share: int = 1
) -> dict[str, Any]:
    """A result's rows searched, and as many as fit, with the rest kept for later pages.

    Args:
        action: the action whose result it is
        payload: the result
        shared: the call's row parameters, by name
        identity: the call's identity, which a cursor is tied to
        share: how many results the page's room is divided between

    Returns:
        dict: the result, as it was when it has no rows
    """
    if action.rows is None or action.rows not in payload:
        return payload
    header = {key: value for key, value in payload.items() if key != action.rows}
    rows = payload[action.rows]
    if action.largest_first is not None:
        # Here and not in the action, which sees one host: `limit` must take the largest of them all.
        rows = sorted(rows, key=action.largest_first, reverse=True)
    if shared["match"] is not None:
        header["searched"] = len(rows)
        found, header["matched"] = _search(rows, shared["match"], bool(shared["regex"]), shared[CONTEXT] or 0)
        if not found and action.none_matched is not None:
            header |= action.none_matched(rows)
        rows = found
    return first_rows(
        identity,
        header,
        rows,
        name=action.rows,
        limit=shared["limit"],
        from_end=action.in_time_order,
        budget=PAGE_BUDGET_CHARS // share,
    )
