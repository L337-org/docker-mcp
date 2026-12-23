"""What every `list` action does, whatever it lists."""

import docker.errors
import pytest

from docker_mcp._list import count_by, engine_filters, labels_wanted, several, with_fields
from docker_mcp.exceptions import ToolInputError

ACCEPTED = {"driver", "label", "since", "dangling"}


def filters(given=None, named=None, **options):
    return engine_filters(given, ACCEPTED, "volumes", named or {}, **options)


@pytest.mark.parametrize(
    ("given", "values"),
    [(None, []), ("a", ["a"]), (["a", "b"], ["a", "b"]), (True, ["true"]), ([False, 3], ["false", 3])],
)
def test_one_value_or_several_are_a_list_the_engine_can_read(given, values):
    assert several(given) == values


def test_a_project_is_one_more_label():
    assert labels_wanted(None, None) == []
    assert labels_wanted(["a", "b=1"], "shop") == ["a", "b=1", "com.docker.compose.project=shop"]


def test_filters_and_the_parameters_that_name_them_are_put_together():
    named = {"label": ["team"], "driver": "local", "since": None}
    assert filters({"label": "x=1", "dangling": True}, named) == {
        "label": ["x=1", "team"],
        "dangling": ["true"],
        "driver": ["local"],
    }
    assert filters() == {}


def test_a_filter_docker_does_not_have_is_refused_with_the_ones_it_has():
    with pytest.raises(ToolInputError) as refusal:
        filters({"drivr": "secret-value"})
    message = str(refusal.value)
    assert "does not accept for volumes: did you mean `driver`? It accepts `dangling`, `driver`, `label`" in message
    assert "secret-value" not in message


def test_two_values_are_refused_only_where_docker_reads_one():
    one_only = {"since": "created_after"}
    with pytest.raises(ToolInputError, match="`created_after` and `since` in `filters`"):
        filters({"since": "a"}, {"since": "b"}, one_only=one_only)
    assert filters({"since": "a"}, {"since": "a"}, one_only=one_only) == {"since": ["a", "a"]}
    assert filters({"label": "a"}, {"label": "b"}, one_only=one_only) == {"label": ["a", "b"]}


def test_rows_are_counted_by_what_a_field_holds():
    rows = [{"driver": "local"}, {"driver": "nfs"}, {"driver": "local"}, {}]
    assert count_by(rows, "driver") == {"local": 2, "nfs": 1, "unknown": 1}
    assert count_by([], "driver") == {}


# --- more of each row ----------------------------------------------------------------------------

ROWS = [{"name": "a", "id": "1", "driver": "x"}, {"name": "b", "id": "2", "driver": "y"}]


def summary(document):
    return {"name": document["Name"], "id": document["Id"], "scope": "local"}


def chosen(rows, fields, full=False, missing=()):
    """What `with_fields` gives, and the rows it read in full."""
    reads = []

    def read(row):
        reads.append(row["id"])
        if row["id"] in missing:
            raise docker.errors.NotFound("gone")
        return {"Id": row["id"], "Name": row["name"]}

    in_row = ("name", "id", "driver")
    return *with_fields(rows, fields, full, in_row=in_row, read=read, summary=summary, host=None), sorted(reads)


def test_a_row_is_read_in_full_only_for_what_it_does_not_have():
    assert chosen(ROWS, None) == (ROWS, {}, [])
    assert chosen(ROWS, ["driver"]) == (ROWS, {}, [])
    found, gone, reads = chosen(ROWS, ["scope"])
    assert found == [{"name": "a", "id": "1", "scope": "local"}, {"name": "b", "id": "2", "scope": "local"}]
    assert (gone, reads) == ({}, ["1", "2"])
    found, _, reads = chosen(ROWS, None, full=True)
    assert (found[0], reads) == ({"name": "a", "id": "1", "raw": {"Id": "1", "Name": "a"}}, ["1", "2"])


def test_one_removed_meanwhile_is_reported_and_the_rest_are_given():
    found, gone, _ = chosen(ROWS, ["scope"], missing={"1"})
    assert [row["name"] for row in found] == ["b"]
    assert gone == {"a": "removed while it was being read"}


def test_two_objects_with_one_name_are_both_given():
    # Docker allows it for networks.
    twins = [{"name": "net", "id": "1"}, {"name": "net", "id": "2"}]
    assert [row["id"] for row in chosen(twins, ["scope"])[0]] == ["1", "2"]


def test_any_other_failure_fails_the_list():
    def read(row):
        raise docker.errors.DockerException("no daemon")

    with pytest.raises(docker.errors.DockerException, match="no daemon"):
        with_fields(ROWS, ["scope"], False, in_row=("name",), read=read, summary=summary, host=None)
