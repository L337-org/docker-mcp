"""How rows are searched, joined over hosts and cut into pages.  `test_container_tool.py` has the rest."""

import pytest

from docker_mcp._actions import ROW_PARAMETERS, action
from docker_mcp._output import Rows
from docker_mcp._rows import joined, page
from docker_mcp.exceptions import ToolInputError

NONE_GIVEN = dict.fromkeys(ROW_PARAMETERS)


class Lines(Rows):
    lines: list[str]


@action(rows="lines")
def _newest_first() -> Lines:
    return Lines(lines=[])


@action(rows="lines", in_time_order=True)
def _oldest_first() -> Lines:
    return Lines(lines=[])


def _searched(lines, **given):
    return page(_oldest_first, {"lines": lines}, NONE_GIVEN | given, "call")


@pytest.mark.parametrize(
    ("context", "kept"),
    [(0, ["b!", "f!"]), (1, ["a", "b!", "c", "--", "e", "f!"]), (2, ["a", "b!", "c", "d", "e", "f!"])],
)
def test_neighbours_of_a_match_are_kept_once_with_a_mark_where_some_are_missing(context, kept):
    found = _searched(["a", "b!", "c", "d", "e", "f!"], match="!", context=context)
    assert found == {"lines": kept, "searched": 6, "matched": 2}


def test_a_search_ignores_case_and_reads_every_value_of_a_row_but_not_its_host():
    rows = [{"host": "web", "name": "db", "ports": ["80"]}, {"host": "x", "name": "a", "image": {"of": "WEB"}}]
    assert _searched(rows, match="web")["lines"] == rows[1:]
    assert _searched(rows, match="80")["lines"] == rows[:1]


def test_text_is_not_a_pattern_unless_said_to_be():
    assert _searched(["a.c", "abc"], match="a.c")["lines"] == ["a.c"]
    assert _searched(["a.c", "abc"], match="a.c", regex=True)["lines"] == ["a.c", "abc"]


@pytest.mark.parametrize("pattern", ["(", "a{99999999999999999999}", "(" * 3000 + ")" * 3000])
def test_a_pattern_python_cannot_read_is_refused_with_the_reason(pattern):
    with pytest.raises(ToolInputError, match=r"not a valid regular expression \(\w.*\): correct it"):
        _searched(["a"], match=pattern, regex=True)


def test_only_lines_of_text_are_marked_where_some_are_missing():
    rows = [{"at": n, "text": "hit" if n in (0, 4) else "no"} for n in range(5)]
    assert _searched(rows, match="hit", context=1)["lines"] == [rows[0], rows[1], rows[3], rows[4]]


def test_hosts_results_are_joined_by_kind():
    whole = joined(
        {
            "a": {"rows": [{"name": "x"}], "failed": ["y"], "left_out": 2, "unavailable": {"z": "gone"}},
            "b": {"rows": [{"name": "x"}], "left_out": 3},
        }
    )
    assert whole == {
        "rows": [{"host": "a", "name": "x"}, {"host": "b", "name": "x"}],
        "failed": ["a: y"],
        "left_out": 5,
        "unavailable": {"a: z": "gone"},
    }


def test_a_page_is_the_first_rows_or_the_latest_of_those_in_time_order():
    rows = {"lines": ["1", "2", "3"]}
    assert page(_newest_first, rows, NONE_GIVEN | {"limit": 2}, "call")["lines"] == ["1", "2"]
    assert page(_oldest_first, rows, NONE_GIVEN | {"limit": 2}, "call")["lines"] == ["2", "3"]


def test_ranked_rows_are_put_in_order_before_the_limit_takes_the_first():
    ranked = action(rows="lines", largest_first=len)(lambda: Lines(lines=[]))
    rows = {"lines": ["a", "ccc", "bb"]}
    assert page(ranked, rows, NONE_GIVEN | {"limit": 2}, "call")["lines"] == ["ccc", "bb"]


def test_a_result_without_its_rows_is_left_as_it_is():
    counts = {"counts": {"running": 1}}
    assert page(_newest_first, counts, NONE_GIVEN, "call") is counts
