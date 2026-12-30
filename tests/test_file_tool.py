"""Moving files between containers and tools, as a client does it, on a Docker that answers from memory."""

import tarfile
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError, NotFound

from docker_mcp.backend import _archives, _storage, files
from docker_mcp.redaction import settings, wire
from docker_mcp.tools import files as tool
from tests.test_archives import DIR, SYM, tar
from tests.test_container_tool import ETC, daemon  # noqa: F401 - a fixture
from tests.test_files import keep


@pytest.fixture
def call(ask):
    def made(name, action, **arguments):
        result = ask(name, action=action, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return made


@pytest.fixture
def refused(ask):
    def made(name, action, **arguments):
        result = ask(name, action=action, **arguments)
        assert result.is_error
        return result.content[0].text

    return made


@pytest.fixture
def web(daemon):  # noqa: F811
    return daemon.found["web"]


def sends(container, archive):
    container.get_archive.side_effect = lambda path: (iter([archive.getvalue()]), {"linkTarget": ""})


NOWHERE = NotFound("404 Client Error", MagicMock(status_code=404), "Could not find the file /x in container web")


# --- saving -----------------------------------------------------------------------------------------------


def test_a_download_gives_a_reference_and_not_the_contents(web, call):
    found = call("container_write", "download", container="web", path="/etc")
    assert found.pop("file").startswith("f") and found.pop("expires_at")
    assert found == {
        "kind": "archive",
        "source": "web:/etc",
        "files": 2,
        "size": f"{len(ETC.getvalue()) / 1024:g} KiB",
        "status": "Temporary.",
    }


def test_an_export_gives_a_reference_to_all_of_it(web, call):
    found = call("container_write", "export", container="web")
    assert (found["source"], found["files"], found["status"]) == ("web", 2, "Temporary.")


@pytest.mark.parametrize("action", ["download", "export"])
def test_a_file_given_a_place_is_kept_there(web, call, refused, tmp_path, action):
    path = {"path": "/etc"} if action == "download" else {}
    dest = tmp_path / "out.tar"
    dest.write_bytes(b"theirs")
    text = refused("container_write", action, container="web", dest_path=str(dest), **path)
    assert "there already" in text and dest.read_bytes() == b"theirs"
    found = call("container_write", action, container="web", dest_path=str(dest), overwrite=True, **path)
    assert dest.read_bytes() == ETC.getvalue()
    assert (found["path"], found["status"]) == (str(dest), "Kept.") and "expires_at" not in found
    assert call("file", "contents", file=str(dest))["file"] == found["file"]


def test_a_download_can_be_expanded_as_it_is_saved(web, call, tmp_path):
    found = call("container_write", "download", container="web", path="/etc", extract=True)
    assert (found["kind"], found["status"], found["files"]) == ("folder", "Temporary.", 2)
    assert (files.storage().find(found["file"]).path / "etc" / "app.conf").read_text().startswith("level")
    # The archive is there too, which is what can be read or uploaded.
    assert call("file", "read", file=found["archive"], path="app.conf")["lines"] == ["level = debug", "port = 80"]
    kept = call(
        "container_write", "download", container="web", path="/etc", extract=True, dest_path=str(tmp_path / "e")
    )
    assert (tmp_path / "e" / "etc" / "link").read_text().startswith("level") and kept["status"] == "Kept."


def test_one_that_cannot_be_expanded_as_it_is_saved_is_still_there_to_read(web, call, refused, tmp_path):
    sends(web, tar(("etc", *DIR), ("etc/a", "x"), ("etc/out", SYM, "/usr/lib")))
    text = refused(
        "container_write", "download", container="web", path="/etc", extract=True, dest_path=str(tmp_path / "e")
    )
    [archive] = call("file", "list")["files"]
    assert archive["file"] in text and "etc/out" in text and not (tmp_path / "e").exists()
    assert call("file", "read", file=archive["file"], path="etc/a")["lines"] == ["x"]


def test_a_folder_that_could_not_be_made_is_refused_before_anything_is_downloaded(web, refused, tmp_path):
    (tmp_path / "e").mkdir()
    for more, why in (({"dest_path": str(tmp_path / "e")}, "there already"), ({"overwrite": True}, "only a file")):
        assert why in refused("container_write", "download", container="web", path="/etc", extract=True, **more)
    web.get_archive.assert_not_called()


def test_what_a_link_leads_to_is_what_is_downloaded(web, call):
    target = "/usr/lib/os-release"
    sent = {
        "/etc/os-release": (tar(("os-release", SYM, f"..{target}")), {"linkTarget": target}),
        target: (tar(("os-release", "ID=alpine")), {"linkTarget": ""}),
    }
    web.get_archive.side_effect = lambda path: (iter([sent[path][0].getvalue()]), sent[path][1])
    found = call("container_write", "download", container="web", path="/etc/os-release")
    assert (found["source"], found["files"]) == (f"web:{target}", 1) and repr(target) in found["note"]
    assert call("file", "read", file=found["file"])["lines"] == ["ID=alpine"]


def test_a_path_that_is_not_there_is_not_said_to_be_the_container(web, refused):
    web.get_archive.side_effect = web.put_archive.side_effect = NOWHERE
    text = refused("container_write", "download", container="web", path="/x")
    assert "'/x' could not be found in the container" in text and "`exec` can read it" not in text
    assert "`exec` can read it" in refused("container_write", "download", container="web", path="/proc/1/environ")
    text = refused("container_write", "upload", container="web", path="/x", file=keep().ref)
    assert "'/x' is not in the container" in text


def test_a_container_that_is_not_there_is_said_to_be(daemon, refused):  # noqa: F811
    text = refused("container_write", "download", container="gone", path="/x")
    assert "could not be found in the container" not in text and "gone" in text


def test_a_download_that_docker_cuts_short_is_not_saved(web, call, refused):
    web.get_archive.side_effect = lambda path: (iter([ETC.getvalue()[:1500]]), {})
    assert "not a whole tar archive" in refused("container_write", "download", container="web", path="/etc")
    assert call("file", "list") == {"files": [], "temporary": "0 B of 5 GiB"}


def test_what_is_deleted_to_make_room_is_said(web, call, monkeypatch):
    chosen = _storage.settings()
    monkeypatch.setattr(_storage, "_settings", _storage.Settings(chosen.base, len(ETC.getvalue()) + 10, 24.0))
    first = call("container_write", "download", container="web", path="/etc")
    assert "deleted_for_room" not in first
    second = call("container_write", "download", container="web", path="/etc")
    assert second["deleted_for_room"] == [first["file"]]


# --- copying in ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [True, False])
def test_an_archive_is_copied_in_by_its_reference_or_its_path(web, call, tmp_path, stored):
    copied = []
    web.put_archive.side_effect = lambda path, archive: copied.append((path, archive.read()))
    (tmp_path / "a.tar").write_bytes(ETC.getvalue())
    file = keep(ETC).ref if stored else str(tmp_path / "a.tar")
    found = call("container_write", "upload", container="web", path="/srv", file=file)
    assert copied == [("/srv", ETC.getvalue())]
    assert found == {"name": "web", "path": "/srv", "size": f"{len(ETC.getvalue()) / 1024:g} KiB", "files": 2}


def test_an_upload_docker_refuses_says_why(web, refused):
    web.put_archive.side_effect = APIError("400", MagicMock(status_code=400), "extraction point is not a directory")
    text = refused("container_write", "upload", container="web", path="/etc/hosts", file=keep().ref)
    assert "extraction point is not a directory" in text


def test_an_archive_holding_a_marker_is_not_copied_into_a_redacted_host(web, refused, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "_global", True)
    monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", lambda self: None)
    archive = tar(("ok", "x"), ("etc/app.conf", "pw=[REDACTED:" + "Q" * 22 + "]"))
    (tmp_path / "a.tar").write_bytes(archive.getvalue())
    for file in (keep(archive).ref, str(tmp_path / "a.tar")):
        text = refused("container_write", "upload", container="web", path="/srv", file=file)
        assert "'etc/app.conf'" in text and "marker" in text
    web.put_archive.assert_not_called()


# --- looking inside -------------------------------------------------------------------------------------------


def test_an_archive_is_listed_with_what_each_entry_is(call):
    ref = keep(ETC).ref
    found = call("file", "contents", file=ref)
    assert found["entries"] == [
        {"path": "etc", "type": "folder", "mode": "rw-r--r--"},
        {"path": "etc/app.conf", "size": "24 B", "mode": "rw-r--r--"},
        {"path": "etc/link", "type": "symlink", "mode": "rw-r--r--", "link": "app.conf"},
    ]
    assert found["status"] == "Temporary." and found["expires_at"]
    assert len(call("file", "contents", file=ref, path="etc/app.conf")["entries"]) == 1


def test_a_long_listing_or_text_comes_in_pages_and_can_be_searched(call):
    lines = "\n".join(f"line {number}" for number in range(300))
    ref = keep(tar(*[(f"d/{number}", "x") for number in range(300)], ("d/log", lines)), inside="/d").ref
    for action, rows, more in (("contents", "entries", {}), ("read", "lines", {"path": "log"})):
        first = call("file", action, file=ref, limit=100, **more)
        second = call("file", action, file=ref, limit=100, cursor=first["next_cursor"], **more)
        assert len(first[rows]) == len(second[rows]) == 100 and first[rows][0] != second[rows][0]
    found = call("file", "read", file=ref, path="log", match="line 150", context=1)
    assert found["lines"] == ["line 149", "line 150", "line 151"]


def test_a_file_that_is_not_text_gives_its_size_and_says_so(call):
    found = call("file", "read", file=keep(tar(("sh", b"\x7fELF\0\0")), inside="/bin/sh").ref)
    assert (found["size"], found["note"]) == ("6 B", "It is not text.") and "lines" not in found


def test_an_empty_file_is_an_answer(call):
    assert call("file", "read", file=keep(tar(("a", "")), inside="/a").ref)["lines"] == []


def test_only_so_much_of_a_file_or_a_line_is_read_and_it_says_so(call, monkeypatch):
    monkeypatch.setattr(_archives, "MOST_TEXT", 1024)
    monkeypatch.setattr(files, "MOST_TEXT", 1024)
    monkeypatch.setattr(tool, "_LINE_CHARS", 100)
    found = call("file", "read", file=keep(tar(("a", "x" * 500 + "\n" + "y\n" * 800)), inside="/a").ref)
    assert found["note"] == "Only its first 1 KiB was read."
    assert len(found["lines"][0]) < 200


# --- what the server did not save, or can no longer vouch for ------------------------------------------------


@pytest.mark.parametrize(
    ("name", "action", "more"),
    [
        ("file", "contents", {}),
        ("file", "read", {"path": "a"}),
        ("file_write", "expand", {}),
        ("file_write", "delete", {}),
    ],
)
def test_what_the_server_did_not_save_is_refused(refused, tmp_path, name, action, more):
    theirs = tmp_path / "theirs.tar"
    theirs.write_bytes(ETC.getvalue())
    for file in (str(theirs), "f00000000", "/etc/passwd"):
        assert "only what this server saved" in refused(name, action, file=file, **more)
    assert theirs.exists()


def test_a_kept_archive_that_has_changed_is_refused_and_its_listing_says_so(call, refused, tmp_path):
    ref = keep(dest_path=str(tmp_path / "out.tar")).ref
    (tmp_path / "out.tar").write_bytes(ETC.getvalue() + b"\0" * 512)
    for name, action in (("file", "contents"), ("file", "read"), ("file_write", "expand")):
        assert "has changed since" in refused(name, action, file=ref)
    assert call("file", "list")["files"][0]["status"].startswith("Kept, but ")


# --- expanding and deleting -----------------------------------------------------------------------------------


def test_an_archive_is_expanded_whether_or_not_its_container_is_there(call):
    ref = keep().ref
    found = call("file_write", "expand", file=ref)
    assert (files.storage().find(found["file"]).path / "etc" / "app.conf").exists()
    assert found["path"] and found["source"] == "web:/etc"


@pytest.mark.parametrize("entry", [("../evil", "x"), ("out", SYM, "/etc"), ("device", tarfile.CHRTYPE, "")])
def test_an_archive_with_an_unsafe_entry_leaves_nothing(refused, tmp_path, entry):
    ref = keep(tar(("ok", "x"), entry)).ref
    for more in ({}, {"dest_path": str(tmp_path / "e")}):
        text = refused("file_write", "expand", file=ref, **more)
        assert entry[0].rpartition("/")[2] in text and "not safe to expand" in text
    assert [path.name for path in (files.storage().root / "files").iterdir()] == [f"{ref}.tar"]
    assert not (tmp_path / "e").exists()


def test_an_archive_over_a_limit_leaves_nothing(refused, monkeypatch):
    ref = keep(tar(("a", "x"), ("b", "x"))).ref
    monkeypatch.setattr(_archives, "MOST_FILES", 1)
    assert "more than 1 files" in refused("file_write", "expand", file=ref)
    assert [path.name for path in (files.storage().root / "files").iterdir()] == [f"{ref}.tar"]


def test_a_temporary_file_is_deleted_and_a_kept_one_is_not(call, refused, tmp_path):
    temporary, kept = keep(), keep(dest_path=str(tmp_path / "out.tar"))
    listed = call("file", "list")
    assert {row["file"]: row["status"] for row in listed["files"]} == {temporary.ref: "Temporary.", kept.ref: "Kept."}
    assert call("file_write", "delete", file=temporary.ref)["deleted"] == temporary.ref
    assert "the user's to delete" in refused("file_write", "delete", file=kept.ref)
    assert [row["file"] for row in call("file", "list")["files"]] == [kept.ref] and kept.path.exists()


def test_several_hosts_say_which_a_file_is_from(call, configure_hosts):
    keep(host="prod")
    assert "host" not in call("file", "list")["files"][0]
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    assert call("file", "list")["files"][0]["host"] == "prod"
