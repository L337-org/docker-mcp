import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import docker_mcp._hosts as hosts
from docker_mcp._hosts import parse_registry
from docker_mcp._json_text import compact_json
from docker_mcp.backend import _results
from docker_mcp.backend._cli import CliResult
from docker_mcp.backend._results import (
    IDLE_EXPIRY_SECONDS,
    OUTPUT_PATH,
    PAGE_BUDGET_CHARS,
    ResultStore,
    call_identity,
    first_page,
    first_rows,
    keep_matching,
    matches,
    next_page,
    next_rows,
    redact_for_host,
    run_docker_to_file,
)
from docker_mcp.exceptions import ToolInputError, ToolRefusalError
from docker_mcp.redaction import settings, wire
from docker_mcp.redaction.markers import MARKER_PATTERN
from docker_mcp.redaction.redactor import Redactor
from docker_mcp.redaction.settings import NameRules

_SECRET = "correct-horse-battery-staple-42"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(hosts, "_registry", parse_registry("dev=ssh://dev, prod=ssh://prod(ro,redact)"))
    monkeypatch.setattr(settings, "_global", False)
    monkeypatch.setattr(settings, "_names", NameRules())
    redactor = Redactor(host_labels=hosts.labels)
    monkeypatch.setattr(wire, "REDACTOR", redactor)
    return SimpleNamespace(redactor=redactor)


def _items(count: int, width: int = 200) -> list[dict]:
    return [{"name": f"package-{index}", "pad": "x" * width} for index in range(count)]


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ---------- capturing output through a file ----------


def _writes(content: bytes | None, returncode: int = 0):
    def fake_run(args, **kwargs):
        if content is not None:
            Path(args[args.index("-o") + 1]).write_bytes(content)
        return CliResult(returncode=returncode, stdout="", stderr="boom" if returncode else "", truncated=False)

    return fake_run


def test_run_docker_to_file_returns_the_file_and_removes_it():
    seen: list[Path] = []

    def fake_run(args, **kwargs):
        path = Path(args[args.index("-o") + 1])
        seen.append(path)
        path.write_bytes(b'{"ok": true}')
        return CliResult(returncode=0, stdout="", stderr="", truncated=False)

    with (
        patch.object(_results, "should_remote_exec", return_value=False),
        patch.object(_results, "require_plugin") as require,
        patch.object(_results, "run_docker", side_effect=fake_run) as run,
    ):
        capture = run_docker_to_file(["scout", "sbom", "-o", OUTPUT_PATH, "img"], timeout=5, plugin="scout")
    assert capture.content == b'{"ok": true}'
    assert capture.result.returncode == 0
    require.assert_called_once_with("scout")
    assert run.call_args.kwargs["timeout"] == 5
    assert OUTPUT_PATH not in run.call_args.args[0]
    assert not seen[0].exists() and not seen[0].parent.exists()


def test_run_docker_to_file_reads_nothing_after_a_failure():
    with (
        patch.object(_results, "should_remote_exec", return_value=False),
        patch.object(_results, "run_docker", side_effect=_writes(b"partial", returncode=1)),
    ):
        capture = run_docker_to_file(["x", "-o", OUTPUT_PATH], timeout=5)
    assert capture.content is None
    assert capture.result.stderr == "boom"


def test_run_docker_to_file_reports_no_file_as_none():
    with (
        patch.object(_results, "should_remote_exec", return_value=False),
        patch.object(_results, "run_docker", side_effect=_writes(None)),
    ):
        assert run_docker_to_file(["x", "-o", OUTPUT_PATH], timeout=5).content is None


def test_run_docker_to_file_refuses_a_file_too_large_to_parse(monkeypatch):
    monkeypatch.setattr(_results, "MAX_OUTPUT_FILE_BYTES", 4)
    with (
        patch.object(_results, "should_remote_exec", return_value=False),
        patch.object(_results, "run_docker", side_effect=_writes(b"12345")),
        pytest.raises(ToolRefusalError, match="limit"),
    ):
        run_docker_to_file(["x", "-o", OUTPUT_PATH], timeout=5)


def test_run_docker_to_file_needs_the_placeholder_exactly_once():
    with patch.object(_results, "should_remote_exec", return_value=False), pytest.raises(ValueError):
        run_docker_to_file(["x"], timeout=5)


def _remote_session(files: dict[str, bytes]):
    session = MagicMock()
    session.reserve_path.return_value = "/remote/fetch1"
    session.file_size.side_effect = lambda path: len(files[path]) if path in files else None
    session.read_file.side_effect = lambda path: files[path]
    return session


def test_run_docker_to_file_runs_remotely_and_reads_the_file_into_memory():
    session = _remote_session({"/remote/fetch1": b"remote output"})
    with (
        patch.object(_results, "should_remote_exec", return_value=True),
        patch.object(_results, "remote_cli_session") as open_session,
        patch.object(_results, "run_in_session", return_value=CliResult(0, "", "", False)) as run,
    ):
        open_session.return_value.__enter__.return_value = session
        capture = run_docker_to_file(["scout", "sbom", "-o", OUTPUT_PATH, "img"], timeout=5, host="dev", plugin="scout")
    assert capture.content == b"remote output"
    assert run.call_args.args[1] == ["scout", "sbom", "-o", "/remote/fetch1", "img"]
    open_session.assert_called_once_with("dev", timeout=5)
    # Read into memory, never fetched to this host's disk, which a server in a container could refuse.
    session.fetch_path.assert_not_called()


def test_run_docker_to_file_reports_no_remote_file_as_none():
    session = _remote_session({})
    with (
        patch.object(_results, "should_remote_exec", return_value=True),
        patch.object(_results, "remote_cli_session") as open_session,
        patch.object(_results, "run_in_session", return_value=CliResult(0, "", "", False)),
    ):
        open_session.return_value.__enter__.return_value = session
        assert run_docker_to_file(["x", "-o", OUTPUT_PATH], timeout=5, host="dev").content is None


def test_run_docker_to_file_refuses_a_remote_file_too_large_before_reading_it(monkeypatch):
    monkeypatch.setattr(_results, "MAX_OUTPUT_FILE_BYTES", 4)
    session = _remote_session({"/remote/fetch1": b"12345"})
    with (
        patch.object(_results, "should_remote_exec", return_value=True),
        patch.object(_results, "remote_cli_session") as open_session,
        patch.object(_results, "run_in_session", return_value=CliResult(0, "", "", False)),
        pytest.raises(ToolRefusalError, match="limit"),
    ):
        open_session.return_value.__enter__.return_value = session
        run_docker_to_file(["x", "-o", OUTPUT_PATH], timeout=5, host="dev")
    session.read_file.assert_not_called()


def test_run_docker_to_file_fetches_nothing_after_a_remote_failure():
    session = MagicMock()
    with (
        patch.object(_results, "should_remote_exec", return_value=True),
        patch.object(_results, "remote_cli_session") as open_session,
        patch.object(_results, "run_in_session", return_value=CliResult(1, "", "denied", False)),
    ):
        open_session.return_value.__enter__.return_value = session
        capture = run_docker_to_file(["x", "-o", OUTPUT_PATH], timeout=5, host="dev")
    assert capture.content is None
    session.read_file.assert_not_called()


# ---------- filters ----------


def test_matches_ignores_case_and_none_values():
    assert matches("SSL", ["libssl3"])
    assert matches(None, [])
    assert not matches("ssl", [None, "zlib"])


def test_keep_matching_needs_every_filter_to_match():
    items = [{"name": "openssl", "licenses": ["Apache-2.0"]}, {"name": "openssh", "licenses": ["BSD"]}]
    kept = keep_matching(
        items, [("open", lambda i: [i["name"]]), ("bsd", lambda i: i["licenses"]), (None, lambda i: [])], host="dev"
    )
    assert kept == [items[1]]


def test_a_filter_cannot_probe_a_redacted_value(_setup):
    _setup.redactor.remember(_SECRET, "prod")
    items = [{"name": "app", "env": f"PASS={_SECRET}"}]
    probe = [(_SECRET[:12], lambda i: [i["env"]])]
    assert keep_matching(items, probe, host="prod") == []
    assert keep_matching(items, probe, host="dev") == items


def test_keep_matching_returns_the_originals_not_the_redacted_copies(_setup):
    # The wire redacts the result on its way out and stays the one place that decides what the client
    # receives, so the tool returns what it was given.
    _setup.redactor.remember(_SECRET, "prod")
    items = [{"name": "app", "env": f"PASS={_SECRET}"}]
    assert keep_matching(items, [("app", lambda i: [i["name"]])], host="prod")[0] is items[0]


def test_redact_for_host_leaves_an_unredacted_host_alone(_setup):
    _setup.redactor.remember(_SECRET, "prod")
    value = {"env": _SECRET}
    assert redact_for_host(value, "dev") is value
    assert MARKER_PATTERN.search(redact_for_host(value, "prod")["env"])


def test_the_wire_redacting_a_redacted_copy_again_would_change_nothing(_setup):
    once = _setup.redactor.redact({"env": "PASSWORD=hunter2hunter2"}, "prod")
    assert _setup.redactor.redact(once, "prod") == once


# ---------- paging ----------


def _call(**arguments) -> str:
    return call_identity("t", {"image": "img", **arguments})


def test_a_result_that_fits_is_one_page_and_is_not_stored():
    store = ResultStore()
    page = first_page(_call(), {"image": "img"}, _items(3), host="dev", store=store)
    assert page["next_cursor"] is None
    assert page["total"] == 3 and len(page["items"]) == 3 and page["offset"] == 0
    assert page["image"] == "img"
    assert store._results == {}


def test_pages_stay_within_the_budget_and_cover_every_item_once():
    store = ResultStore()
    items = _items(600)
    call = _call()
    page = first_page(call, {"image": "img"}, items, host="dev", store=store)
    collected = list(page["items"])
    pages = 1
    while page["next_cursor"] is not None:
        assert len(compact_json(page)) <= PAGE_BUDGET_CHARS
        page = next_page(call, page["next_cursor"], store=store)
        assert page["offset"] == len(collected)
        collected.extend(page["items"])
        pages += 1
    assert len(compact_json(page)) <= PAGE_BUDGET_CHARS
    assert collected == items
    assert pages > 2


def test_a_page_is_filled_close_to_the_budget():
    page = first_page(_call(), {}, _items(600), host="dev", store=ResultStore())
    item_chars = len(compact_json(_items(1)[0]))
    assert len(compact_json(page)) > PAGE_BUDGET_CHARS - item_chars - 64


def test_an_item_larger_than_the_budget_is_returned_alone_so_paging_ends():
    store = ResultStore()
    items = [{"pad": "x" * (PAGE_BUDGET_CHARS * 2)}, {"pad": "y"}]
    page = first_page(_call(), {}, items, host="dev", store=store)
    assert page["items"] == items[:1]
    assert next_page(_call(), page["next_cursor"], store=store)["items"] == items[1:]


def test_pages_are_sized_by_the_redacted_text(_setup):
    # A marker is longer than a short secret, so the client receives more than the unredacted size.
    secret = "pw-0123456789"
    _setup.redactor.remember(secret, "prod")
    items = [{"env": " ".join([secret] * 20)} for _ in range(200)]
    store = ResultStore()
    page = first_page(_call(), {}, items, host="prod", store=store)
    assert len(compact_json(wire.REDACTOR.redact(page, "prod"))) <= PAGE_BUDGET_CHARS


def test_a_cursor_is_bound_to_the_call_that_issued_it():
    store = ResultStore()
    page = first_page(_call(name="a"), {}, _items(600), host="dev", store=store)
    with pytest.raises(ToolInputError, match="different arguments"):
        next_page(_call(name="b"), page["next_cursor"], store=store)


def test_the_cursor_is_not_part_of_the_call_identity():
    assert call_identity("t", {"a": 1, "cursor": "x"}) == call_identity("t", {"a": 1, "cursor": None})
    assert call_identity("t", {"a": 1}) != call_identity("u", {"a": 1})


@pytest.mark.parametrize("cursor", ["", "nodot", "key.", "key.-1", "key.abc"])
def test_a_malformed_cursor_is_refused(cursor):
    with pytest.raises(ToolInputError, match="not a cursor"):
        next_page(_call(), cursor, store=ResultStore())


def test_an_offset_past_the_end_is_refused():
    store = ResultStore()
    page = first_page(_call(), {}, _items(600), host="dev", store=store)
    key = page["next_cursor"].rsplit(".", 1)[0]
    with pytest.raises(ToolInputError, match="not a cursor"):
        next_page(_call(), f"{key}.600", store=store)


def test_an_idle_result_expires():
    clock = _Clock()
    store = ResultStore(idle_seconds=60, clock=clock)
    page = first_page(_call(), {}, _items(600), host="dev", store=store)
    clock.now += 59
    second = next_page(_call(), page["next_cursor"], store=store)
    clock.now += 61
    with pytest.raises(ToolInputError, match="expired"):
        next_page(_call(), second["next_cursor"], store=store)


def test_reading_a_result_keeps_it_alive():
    clock = _Clock()
    store = ResultStore(idle_seconds=60, clock=clock)
    page = first_page(_call(), {}, _items(1000), host="dev", store=store)
    for _ in range(3):
        clock.now += 50
        page = next_page(_call(), page["next_cursor"], store=store)


def test_the_least_recently_read_result_is_evicted_for_room():
    clock = _Clock()
    one = len(compact_json(_items(600)))
    store = ResultStore(cap_chars=int(one * 2.5), clock=clock)
    first = first_page(_call(n=1), {}, _items(600), host="dev", store=store)
    clock.now += 1
    second = first_page(_call(n=2), {}, _items(600), host="dev", store=store)
    clock.now += 1
    next_page(_call(n=1), first["next_cursor"], store=store)  # the first is now the more recent
    clock.now += 1
    first_page(_call(n=3), {}, _items(600), host="dev", store=store)
    with pytest.raises(ToolInputError, match="expired or is unknown"):
        next_page(_call(n=2), second["next_cursor"], store=store)
    next_page(_call(n=1), first["next_cursor"], store=store)


def test_a_result_larger_than_the_whole_store_is_refused():
    store = ResultStore(cap_chars=1000)
    with pytest.raises(ToolRefusalError, match="too large to page"):
        first_page(_call(), {}, _items(600), host="dev", store=store)


def test_a_page_round_trips_through_json():
    page = first_page(_call(), {"image": "img"}, _items(600), host="dev", store=ResultStore())
    assert json.loads(compact_json(page)) == page


def test_every_paging_tool_states_the_expiry_the_store_applies():
    # The expiry is written into each paging tool's description; nothing else ties the two together.
    import docker_mcp  # noqa: F401 - registers every tool
    from docker_mcp._output import WAY_OUT
    from docker_mcp.server import mcp

    expiry = f"{IDLE_EXPIRY_SECONDS // 60} minutes after"
    paging = {
        name: tool.description or ""
        for name, tool in mcp._tool_manager._tools.items()
        # A tool with actions takes `cursor` as every other does, and its refusal of an expired one says the time.
        if "cursor" in tool.parameters.get("properties", {}) and not hasattr(tool.fn, WAY_OUT)
    }
    assert {"scout_sbom", "scout_cves", "scout_compare"} <= set(paging)
    assert not [name for name, text in paging.items() if expiry not in text], f"missing {expiry!r}"


# --- rows of a tool with actions -------------------------------------------------------------------


def test_rows_that_fit_are_one_page_and_nothing_is_kept():
    store = ResultStore()
    assert first_rows("c", {"a": 1}, [1, 2], name="rows", store=store) == {"a": 1, "rows": [1, 2]}
    assert first_rows("c", {}, [], name="rows", limit=1, store=store) == {"rows": []}
    assert not store._results


@pytest.mark.parametrize("from_end", [False, True])
@pytest.mark.parametrize("limit", [None, 7])
def test_every_row_is_on_exactly_one_page(from_end, limit):
    store, rows = ResultStore(), [{"n": n, "text": "x" * 90} for n in range(50)]
    page = first_rows("c", {"a": 1}, rows, name="rows", limit=limit, from_end=from_end, budget=2000, store=store)
    pages = [page]
    while cursor := page.get("next_cursor"):
        page = next_rows("c", cursor, name="rows", store=store)
        pages.append(page)
    assert len(pages) > 1
    for page in pages:
        assert (page["a"], page["total"]) == (1, 50)
        assert len(compact_json(page)) <= 2000
        assert limit is None or len(page["rows"]) <= limit
    seen = [row for page in (reversed(pages) if from_end else pages) for row in page["rows"]]
    assert seen == rows


def test_a_row_larger_than_a_page_still_gets_one():
    store = ResultStore()
    page = first_rows("c", {}, ["x" * 500, "y"], name="rows", budget=100, store=store)
    assert page["rows"] == ["x" * 500]
    assert next_rows("c", page["next_cursor"], name="rows", store=store)["rows"] == ["y"]


@pytest.mark.parametrize("cursor", ["", "x", "x.", ".0", "nope.0", "{key}.99", "{key}.-1", "{key}.\u0661"])
def test_a_cursor_not_issued_is_refused(cursor):
    store = ResultStore()
    key = first_rows("c", {}, [1, 2], name="rows", limit=1, store=store)["next_cursor"].rpartition(".")[0]
    with pytest.raises(ToolInputError, match="cursor"):
        next_rows("c", cursor.replace("{key}", key), name="rows", store=store)
