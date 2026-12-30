"""`fields` and `full`: which parts of an object a result carries."""

import pytest

from docker_mcp._fields import as_spelt, select
from docker_mcp.exceptions import ToolInputError

SUMMARY = {"name": "web", "id": "abc", "image": "app:1"}
DOCUMENT = {
    "State": {"Pid": 7, "Error": ""},
    "Config": {"Labels": {"com.example.team": "core"}},
    "Mounts": [{"Source": "/a"}, {"Source": "/b", "Mode": "z"}],
}


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("State.Pid", 7),
        ("State.Error", ""),
        ("State", DOCUMENT["State"]),
        ("Config.Labels.com.example.team", "core"),
        ("Mounts.1.Source", "/b"),
        ("Mounts.Source", ["/a", "/b"]),
        ("Mounts.Mode", ["z"]),
        ("Mounts.9.Source", None),
        # Docker leaves out what is not set, so this may be a right path to nothing.
        ("State.Health", None),
    ],
)
def test_a_path_leads_into_dockers_document(path, value):
    assert select(SUMMARY, DOCUMENT, [path], False) == {"name": "web", "id": "abc", "raw": {path: value}}


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("State.Pids", "did you mean `State.Pid`"),
        ("Stat.Pid", "did you mean `State.Pid`"),
        ("Networks", "Docker's own document has `State`, `Config`, `Mounts`"),
    ],
)
def test_a_path_that_is_wrong_is_refused_with_what_is_there(path, message):
    with pytest.raises(ToolInputError, match=message):
        select(SUMMARY, DOCUMENT, [path], False)


def test_the_summary_some_of_it_or_the_whole_document():
    assert select(SUMMARY, DOCUMENT, None, False) is SUMMARY
    assert select(SUMMARY, DOCUMENT, ["image"], False) == SUMMARY
    # A field the summary has no value for is left out, as it is from the summary.
    assert select(SUMMARY, DOCUMENT, ["error"], False) == {"name": "web", "id": "abc"}
    assert select(SUMMARY, DOCUMENT, ["image"], True) == {"name": "web", "id": "abc", "raw": DOCUMENT}


def test_an_object_docker_gives_no_id_is_told_by_its_name():
    assert select({"name": "data", "driver": "local"}, {"Name": "data"}, ["driver"], False) == {
        "name": "data",
        "driver": "local",
    }
    assert select({"name": "data"}, {"Name": "data"}, None, True) == {"name": "data", "raw": {"Name": "data"}}


def test_a_name_that_is_neither_a_field_nor_a_path_is_refused():
    for wrong, message in (("imge", "did you mean `image`"), ("zzz", "summary has `name`, `id`, `image`")):
        with pytest.raises(ToolInputError, match=message):
            select(SUMMARY, DOCUMENT, as_spelt([wrong], SUMMARY), False)


def test_a_field_may_be_given_in_any_case():
    known = ["name", "state", "status"]
    asked = ["NAME", "Status", "state", "config", "MOUNTS", "state.pid", "Other"]
    spelt = as_spelt(asked, known)
    assert spelt == ["name", "status", "state", "Config", "MOUNTS", "state.pid", "Other"]
    # Docker's document has a `State` too, but agents that ask for that want the word.
    assert as_spelt(["State", "STATE", "State.Pid"], known) == ["state", "state", "State.Pid"]
    assert as_spelt(None, known) is None


def test_a_path_may_be_given_in_any_case():
    assert select(SUMMARY, DOCUMENT, ["state.PID"], False)["raw"] == {"state.PID": 7}
    assert select(SUMMARY, DOCUMENT, ["config.labels.COM.example.team"], False)["raw"] == {
        "config.labels.COM.example.team": "core"
    }
    with pytest.raises(ToolInputError, match="did you mean `state.Pid`"):
        select(SUMMARY, DOCUMENT, ["state.pids"], False)
    # Labels may differ only in case, so what is spelt right is that one, and what fits both is neither.
    labels = {"Config": {"Labels": {"a": 1, "A": 2, "bc": 3, "bC": 4}}}
    assert select({}, labels, ["Config.Labels.A"], False)["raw"] == {"Config.Labels.A": 2}
    with pytest.raises(ToolInputError, match="did you mean `Config.Labels.b[cC]`"):
        select({}, labels, ["Config.Labels.BC"], False)


@pytest.mark.parametrize("name", ["NewSetting", "newsetting", "newSetting", "NEWSETTING"])
def test_what_docker_adds_later_is_found_in_any_case(name):
    document = DOCUMENT | {"NewSetting": {"On": True}}
    [value] = select(SUMMARY, document, as_spelt([name], SUMMARY), False)["raw"].values()
    assert value == {"On": True}
