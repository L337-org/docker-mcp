"""Moving files between containers and tools, as a client does it, on a Docker that answers from memory."""

import gzip
import json
import tarfile
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError, NotFound

from docker_mcp import server
from docker_mcp._words import readable_size
from docker_mcp.backend import _archives, _storage, files
from docker_mcp.backend import containers as backend
from docker_mcp.objects import files as model
from docker_mcp.redaction import settings, wire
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
        "source": "web:/etc",
        "holds": ["etc/"],
        "files": 2,
        "size": f"{len(ETC.getvalue()) / 1024:g} KiB",
        "status": "Temporary.",
    }


def test_an_export_gives_a_reference_to_all_of_it(web, call):
    found = call("container_write", "export", container="web")
    assert (found["source"], found["files"], found["status"]) == ("web", 2, "Temporary.")


@pytest.mark.parametrize("action", ["download", "export"])
def test_a_file_given_a_place_is_kept_there(web, call, tmp_path, action):
    path = {"path": "/etc"} if action == "download" else {}
    dest = tmp_path / ("web-etc.tar" if path else "web.tar")
    dest.write_bytes(b"theirs")
    other = call("container_write", action, container="web", dest_dir=str(tmp_path), **path)
    assert other["path"] == str(dest.with_name(f"{dest.stem}-2.tar")) and dest.read_bytes() == b"theirs"
    found = call("container_write", action, container="web", dest_dir=str(tmp_path), overwrite=True, **path)
    assert dest.read_bytes() == ETC.getvalue()
    assert (found["path"], found["status"]) == (str(dest), "Kept.") and "expires_at" not in found
    assert call("file", "contents", file=str(dest))["file"] == found["file"]


def test_a_download_can_be_expanded_as_it_is_saved(web, call, tmp_path):
    dest = str(tmp_path / "e")
    found = call("container_write", "download", container="web", path="/etc", extract=True, dest_dir=dest)
    assert (found["path"], found["files"], found["status"]) == (str(tmp_path / "e" / "etc"), 2, "Kept.")
    assert (tmp_path / "e" / "etc" / "link").read_text().startswith("level")
    # What was asked for is all there is: no copy of it is left behind.
    assert found["written"] == ["app.conf", "link"] and "archive" not in found
    assert call("file", "list")["files"] == []
    one = call("container_write", "download", container="web", path="/etc/app.conf", extract=True, dest_dir=dest)
    assert one["path"] == str(tmp_path / "e" / "app.conf") and "written" not in one


def test_one_that_cannot_be_expanded_as_it_is_saved_is_still_there_to_read(web, call, refused, tmp_path):
    sends(web, tar(("etc", *DIR), ("etc/a", "x"), ("../out", "x")))
    text = refused(
        "container_write", "download", container="web", path="/etc", extract=True, dest_dir=str(tmp_path / "e")
    )
    [archive] = call("file", "list")["files"]
    assert archive["file"] in text and "../out" in text and not (tmp_path / "e").exists()
    assert call("file", "read", file=archive["file"], path="etc/a")["lines"] == ["x"]


def test_a_folder_that_will_not_do_is_refused_before_anything_is_downloaded(web, refused, tmp_path):
    (tmp_path / "e").touch()
    for more, why in (
        ({"dest_dir": str(tmp_path / "e")}, "is not a folder"),
        ({}, "needs a `dest_dir`"),
        ({"dest_dir": str(tmp_path), "overwrite": True}, "replaces nothing"),
    ):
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
    monkeypatch.setattr(_storage, "_settings", _storage.Settings(chosen.base, keep(ETC).takes + 10, 24.0))
    first = call("container_write", "download", container="web", path="/etc")
    second = call("container_write", "download", container="web", path="/etc")
    assert second["deleted_for_room"] == [first["file"]]


def test_one_too_large_to_extract_is_refused_with_what_would_work(web, call, refused, monkeypatch, tmp_path):
    chosen = _storage.settings()
    monkeypatch.setattr(_storage, "_settings", _storage.Settings(chosen.base, 10, 24.0))
    given = {"container": "web", "path": "/etc", "dest_dir": str(tmp_path / "out")}
    why = refused("container_write", "download", **given, extract=True)
    assert "Save less of it, give a `dest_dir` without `extract`" in why
    assert call("container_write", "download", **given)["status"] == "Kept."


# --- reading in a container, with nothing saved ----------------------------------------------------------------

APP = {
    "/srv/app": (("app", *DIR), ("app/conf", *DIR), ("app/conf/a.ini", "port = 80"), ("app/now", SYM, "conf/a.ini")),
    "/srv/app/.": ((".", *DIR), ("./conf", *DIR), ("./conf/a.ini", "port = 80"), ("./now", SYM, "conf/a.ini")),
    "/srv/app/conf/a.ini": (("a.ini", "port = 80"),),
    "/srv/app/now": (("now", SYM, "conf/a.ini"), "/srv/app/conf/a.ini"),
    "/srv/link": (("link", SYM, "app"), "/srv/app"),
    "/srv/pipe": (("pipe", tarfile.FIFOTYPE, ""),),
}


@pytest.fixture
def app(web):
    def get_archive(path):
        if path not in APP:
            raise NOWHERE
        # After a link comes what it leads to.
        entries = [entry for entry in APP[path] if isinstance(entry, tuple)]
        [leads] = [entry for entry in APP[path] if isinstance(entry, str)] or [""]
        return iter([tar(*entries).getvalue()]), {"linkTarget": leads}

    web.get_archive.side_effect = get_archive
    return web


@pytest.mark.parametrize("path", ["/srv/app", "/srv/app/.", "/srv/link"])
def test_a_folder_of_a_container_is_listed_by_paths_that_can_be_read(app, call, path):
    found = call("container", "contents", container="web", path=path)
    assert found["entries"] == [
        {"path": "/srv/app/conf", "type": "folder", "mode": "rw-r--r--"},
        {"path": "/srv/app/conf/a.ini", "size": "9 B", "mode": "rw-r--r--"},
        {"path": "/srv/app/now", "type": "symlink", "mode": "rw-r--r--", "link": "conf/a.ini"},
    ]
    for entry in found["entries"][1:]:
        read = call("container", "read", container="web", path=entry["path"])
        assert read == {"path": "/srv/app/conf/a.ini", "size": "9 B", "lines": ["port = 80"]}
    assert call("file", "list")["files"] == [] and app.start.call_count == 0


def test_a_file_can_be_listed_and_a_folder_cannot_be_read(app, call, refused):
    [entry] = call("container", "contents", container="web", path="/srv/app/conf/a.ini")["entries"]
    assert entry["path"] == "/srv/app/conf/a.ini"
    assert "is a folder: `contents`" in refused("container", "read", container="web", path="/srv/app")
    assert "is a pipe" in refused("container", "read", container="web", path="/srv/pipe")
    for action in ("contents", "read"):
        assert "could not be found" in refused("container", action, container="web", path="/srv/none")


def test_what_docker_cannot_see_is_not_read_from_beneath_it(app, refused, daemon):  # noqa: F811
    app.attrs["HostConfig"] = {"Tmpfs": {"/srv/app": ""}}
    for path in ("/srv/app", "/srv/link", "/dev/shm/x"):
        for name, action in (("container", "contents"), ("container", "read"), ("container_write", "download")):
            text = refused(name, action, container="web", path=path)
            assert "has in memory" in text and "`exec` can read it" in text


def test_only_so_much_of_a_file_is_read_and_of_one_that_is_not_text_none(web, call, monkeypatch):
    line = "x" * 99 + "\n"
    monkeypatch.setattr(_archives, "MOST_TEXT", 1000)
    monkeypatch.setattr(_archives, "_SPARE", 200)
    taken = []
    whole = tar(("big", line * 20_000)).getvalue()
    web.get_archive.side_effect = lambda path: (
        (taken.append(at) or whole[at : at + 5000] for at in range(0, len(whole), 5000)),
        {},
    )
    found = call("container", "read", container="web", path="/big")
    assert len(found["lines"]) == 10 and "was read" in found["note"] and len(taken) < 60
    sends(web, tar(("tool", b"\x7fELF\0\0")))
    found = call("container", "read", container="web", path="/tool")
    assert found == {"path": "/tool", "size": "6 B", "note": "It is not text."}


def test_a_folder_with_too_much_in_it_is_refused_with_what_to_do(web, refused, monkeypatch):
    monkeypatch.setattr(backend, "_READ_SECONDS", -1)
    assert "Ask for a folder in it" in refused("container", "contents", container="web", path="/etc")
    assert "did not arrive" in refused("container", "read", container="web", path="/etc/app.conf")


def test_a_credential_in_a_container_is_redacted_whether_read_or_named(web, call, monkeypatch):
    monkeypatch.setattr(settings, "_global", True)
    monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", lambda self: None)
    sends(web, tar(("a.ini", "user = me\npassword = hunter2hunter2\n")))
    text = json.dumps(call("container", "read", container="web", path="/a.ini"))
    assert "user = me" in text and "hunter2" not in text


# --- copying in ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [True, False])
def test_an_archive_is_copied_in_by_its_reference_or_its_path(web, call, tmp_path, stored):
    copied = []
    web.put_archive.side_effect = lambda path, archive: copied.append((path, archive.read()))
    (tmp_path / "a.tar").write_bytes(ETC.getvalue())
    file = keep(ETC).ref if stored else str(tmp_path / "a.tar")
    found = call("container_write", "upload", container="web", path="/srv", file=file)
    assert copied == [("/srv", ETC.getvalue())]
    # This container has it all along, so it is replaced and is there afterwards.
    assert found == {
        "name": "web",
        "status": "Copied and checked: every file there matches the archive.",
        "paths": ["/srv/etc"],
        "replaced": ["/srv/etc/app.conf", "/srv/etc/link"],
        # Of the files, as `contents` has them, and not of the archive.
        "size": "24 B",
        "files": 2,
    }


@pytest.mark.parametrize(
    ("there", "status", "differing"),
    [
        (NotFound("404", MagicMock(status_code=404)), "3 of what was sent is not there as it was sent.", 3),
        (APIError("500", MagicMock(status_code=500), "boom"), "Copied, but not checked: reading it back failed", None),
    ],
)
def test_an_upload_that_is_not_there_or_cannot_be_checked_says_so(web, call, there, status, differing):
    web.get_archive.side_effect = there
    found = call("container_write", "upload", container="web", path="/srv", file=keep(ETC).ref)
    assert status in found["status"] and len(found.get("differing", ())) == (differing or 0)
    assert ("It replaced nothing." in found["status"]) == bool(differing)
    assert ("What it replaced is not known." in found["status"]) != bool(differing) and ".." not in found["status"]


def test_an_upload_of_very_much_names_only_some_of_it(web, call):
    web.get_archive.side_effect = NotFound("404", MagicMock(status_code=404))
    ref = keep(tar(*((str(number), "x") for number in range(30)))).ref
    found = call("container_write", "upload", container="web", path="/srv", file=ref)
    assert len(found["paths"]) == len(found["differing"]) == 20
    assert found["note"] == "`paths` has 20 of 30. `differing` has 20 of 30."


def test_a_compressed_archive_from_elsewhere_is_copied_and_said_not_to_be_checked(web, call, tmp_path):
    (tmp_path / "a.tgz").write_bytes(gzip.compress(ETC.getvalue()))
    found = call("container_write", "upload", container="web", path="/srv", file=str(tmp_path / "a.tgz"))
    assert "not checked: it is compressed" in found["status"] and "What it replaced is not known." in found["status"]


def test_an_upload_the_container_would_not_see_is_refused(web, refused):
    text = refused("container_write", "upload", container="web", path="/dev/shm", file=keep(ETC).ref)
    assert "'/dev/shm' is in '/dev', which the container has in memory" in text
    web.put_archive.assert_not_called()


@pytest.mark.parametrize("action", ["upload", "expand", "keep"])
def test_a_stored_archive_that_is_not_what_docker_sent_goes_nowhere(web, refused, monkeypatch, tmp_path, action):
    compressed = _storage._compressed
    monkeypatch.setattr(_storage, "_compressed", lambda chunks: compressed(c.replace(b"80", b"81") for c in chunks))
    ref, to = keep(ETC).ref, str(tmp_path / "out")
    if action == "upload":
        text = refused("container_write", "upload", container="web", path="/srv", file=ref)
    else:
        text = refused("file_write", action, file=ref, dest_dir=to)
    assert "is not what this server saved" in text and not (tmp_path / "out").exists()
    web.put_archive.assert_not_called()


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
    monkeypatch.setattr(model, "MOST_TEXT", 1024)
    monkeypatch.setattr(model, "_LINE_CHARS", 100)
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
        ("file_write", "keep", {}),
        ("file_write", "delete", {}),
    ],
)
def test_what_the_server_did_not_save_is_refused(refused, tmp_path, name, action, more):
    theirs = tmp_path / "theirs.tar"
    theirs.write_bytes(ETC.getvalue())
    if action in ("expand", "keep"):
        more = {"dest_dir": str(tmp_path / "out")}
    for file in (str(theirs), "f00000000", "/etc/passwd"):
        assert "only what this server saved" in refused(name, action, file=file, **more)
    assert theirs.exists()


def test_a_kept_archive_that_has_changed_is_refused_and_its_listing_says_so(call, refused, tmp_path):
    ref = keep(dest_dir=str(tmp_path)).ref
    (tmp_path / "web-etc.tar").write_bytes(ETC.getvalue() + b"\0" * 512)
    for action in ("contents", "read"):
        assert "has changed since" in refused("file", action, file=ref)
    assert "has changed since" in refused("file_write", "expand", file=ref, dest_dir=str(tmp_path / "new"))
    assert call("file", "list")["files"][0]["status"].startswith("Kept, but ")


# --- putting it elsewhere, and deleting ------------------------------------------------------------------------


def test_an_archive_is_expanded_whether_or_not_its_container_is_there(call, tmp_path):
    ref = keep().ref
    found = call("file_write", "expand", file=ref, dest_dir=str(tmp_path / "all"))
    assert (tmp_path / "all" / "etc" / "app.conf").exists() and found["archive"]["file"] == ref
    assert found["written"] == ["app.conf"] and len(call("file", "list")["files"]) == 1
    call("file_write", "expand", file=ref, dest_dir=str(tmp_path / "one"), path="/etc/app.conf")
    assert (tmp_path / "one" / "app.conf").read_text() == "level = debug\nport = 80\n"


def test_what_is_in_a_folder_is_expanded_without_it_where_there_is_nothing_else(web, call, refused, tmp_path):
    archive = tar((".", *DIR), ("./bin", *DIR), ("./bin/start", "x"), ("./a.ini", "y"))
    sends(web, archive)
    saved = call("container_write", "download", container="web", path="/srv/app/.")
    assert saved["holds"] == ["bin/", "a.ini"]
    listed = {entry["path"] for entry in call("file", "contents", file=saved["file"])["entries"]}
    found = call("file_write", "expand", file=saved["file"], dest_dir=str(tmp_path / "old-api"))
    assert found["written"] == ["bin/start", "a.ini"]
    # What `contents` lists is what is there.
    there = {path.relative_to(tmp_path / "old-api").as_posix() for path in (tmp_path / "old-api").rglob("*")}
    assert found["path"] == str(tmp_path / "old-api") and there == listed - {"."}
    assert "new or empty" in refused("file_write", "expand", file=saved["file"], dest_dir=found["path"])
    web.get_archive.reset_mock()
    more = {"container": "web", "path": "/srv/app/.", "extract": True}
    assert "new or empty" in refused("container_write", "download", dest_dir=found["path"], **more)
    web.get_archive.assert_not_called()
    assert call("container_write", "download", dest_dir=str(tmp_path / "e"), **more)["path"] == str(tmp_path / "e")


def test_what_was_left_out_is_said_and_only_so_much_of_it(call, tmp_path):
    ref = keep(tar(("etc", *DIR), *[(f"etc/{number}", SYM, "/usr/bin/x") for number in range(30)])).ref
    found = call("file_write", "expand", file=ref, dest_dir=str(tmp_path / "e"))
    assert len(found["left_out"]) == 20 and found["left_out"][0] == "0 -> /usr/bin/x"
    assert found["note"] == "`left_out` has 20 of 30." and found["files"] == 0


def test_a_temporary_archive_is_moved_to_where_it_is_kept_and_its_reference_with_it(call, refused, tmp_path):
    ref, dest = keep(ETC).ref, tmp_path / "web-etc.tar"
    found = call("file_write", "keep", file=ref, dest_dir=str(tmp_path))
    assert dest.read_bytes() == ETC.getvalue()
    assert (found["path"], found["status"], found["source"]) == (str(dest), "Kept.", "web:/etc")
    [row] = call("file", "list")["files"]
    assert row["file"] == found["file"] == ref and list((files.storage().root / "files").iterdir()) == []
    assert "80" in call("file", "read", file=ref, path="etc/app.conf")["lines"][-1]
    assert "is kept already" in refused("file_write", "keep", file=ref, dest_dir=str(tmp_path / "b"))
    again = call("file_write", "keep", file=keep(ETC).ref, dest_dir=str(tmp_path))
    assert again["path"] == str(tmp_path / "web-etc-2.tar")
    over = call("file_write", "keep", file=keep(ETC).ref, dest_dir=str(tmp_path), overwrite=True)
    assert over["path"] == str(dest)


def test_an_archive_that_could_not_be_moved_is_still_there(call, refused, monkeypatch, tmp_path):
    ref = keep(ETC).ref
    with monkeypatch.context() as patch:
        patch.setattr(_storage.shutil, "disk_usage", lambda path: MagicMock(free=1024**3 - 1))
        assert "always left" in refused("file_write", "keep", file=ref, dest_dir=str(tmp_path / "e"))
    assert not (tmp_path / "e").exists()
    assert call("file", "contents", file=ref)["entries"]


def test_deleting_says_how_many_temporary_files_are_left(call, tmp_path):
    keep(dest_dir=str(tmp_path))
    first, second = keep().ref, keep().ref
    assert call("file_write", "delete", file=first)["temporary_left"] == 1
    assert call("file_write", "delete", file=second)["temporary_left"] == 0


def test_nothing_says_where_the_storage_is_or_writes_in_it(call, refused, web, tmp_path):
    root = str(files.storage().root)
    saved = call("container_write", "download", container="web", path="/etc")
    found = [saved, call("file", "list"), call("file", "contents", file=saved["file"])]
    found.append(call("file_write", "expand", file=saved["file"], dest_dir=str(tmp_path / "e")))
    found.append(call("file_write", "delete", file=saved["file"]))
    assert root not in json.dumps(found)
    for action in ("expand", "keep"):
        text = refused("file_write", action, file=keep().ref, dest_dir=f"{root}/files/x")
        assert "own folder, which only it uses" in text


@pytest.mark.parametrize("spoil", ["a name that leads outside", "too many files", "no room"])
def test_an_archive_that_cannot_be_expanded_leaves_nothing(refused, monkeypatch, tmp_path, spoil):
    ref = keep(tar(("ok", "x"), ("../evil" if spoil.startswith("a name") else "b", "x"))).ref
    if spoil == "too many files":
        monkeypatch.setattr(_archives, "MOST_FILES", 1)
    if spoil == "no room":
        monkeypatch.setattr(_storage.shutil, "disk_usage", lambda path: MagicMock(free=1024**3))
    text = refused("file_write", "expand", file=ref, dest_dir=str(tmp_path / "e"))
    why = {"a name that leads outside": "'../evil' would go outside", "too many files": "more than 1 files"}
    assert why.get(spoil, "always left") in text
    left = [path.name for path in tmp_path.iterdir()]
    assert not [name for name in left if name.startswith((".e", "e", "evil"))]


def test_a_temporary_file_is_deleted_and_a_kept_one_is_not(call, refused, tmp_path):
    temporary, kept = keep(), keep(dest_dir=str(tmp_path))
    listed = call("file", "list")
    assert {row["file"]: row["status"] for row in listed["files"]} == {temporary.ref: "Temporary.", kept.ref: "Kept."}
    assert call("file_write", "delete", file=temporary.ref)["deleted"] == temporary.ref
    assert "the user's to delete" in refused("file_write", "delete", file=kept.ref)
    assert [row["file"] for row in call("file", "list")["files"]] == [kept.ref] and kept.path.exists()


def test_containers_of_one_name_on_two_hosts_are_not_mixed_up(call, configure_hosts):
    configure_hosts("test=ssh://test, prod=ssh://prod")
    for host in ("test", "prod"):
        archive = tar(("grafana.ini", f"env = {host}"))
        keep(archive, container="grafana", inside="/etc/grafana/grafana.ini", host=host, url=f"ssh://{host}")
    rows = call("file", "list")["files"]
    assert {row["source"] for row in rows} == {"grafana:/etc/grafana/grafana.ini"}
    found = {row["host"]: call("file", "read", file=row["file"])["lines"] for row in rows}
    assert found == {"test": ["env = test"], "prod": ["env = prod"]}


def test_containers_of_one_name_can_be_saved_and_expanded_in_one_folder(call, configure_hosts, tmp_path):
    configure_hosts("test=ssh://test, prod=ssh://prod")
    paths = []
    for host in ("test", "prod"):
        archive = tar(("grafana.ini", f"env = {host}"))
        ref = keep(archive, container="grafana", inside="/etc/grafana.ini", host=host, url=f"ssh://{host}").ref
        paths += [call("file_write", action, file=ref, dest_dir=str(tmp_path))["path"] for action in ("expand", "keep")]
    names = ["grafana.ini", "grafana-grafana.ini.tar", "grafana-2.ini", "grafana-grafana.ini-2.tar"]
    assert paths == [str(tmp_path / name) for name in names]
    assert [(tmp_path / name).read_text() for name in names[::2]] == ["env = test", "env = prod"]


def test_several_hosts_say_which_a_file_is_from(call, configure_hosts):
    keep(host="prod")
    assert "host" not in call("file", "list")["files"][0]
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    assert call("file", "list")["files"][0]["host"] == "prod"


@pytest.mark.parametrize("name", ["container", "file"])
def test_the_most_text_that_is_read_is_said(name):
    assert f"first {readable_size(_archives.MOST_TEXT)}" in server._tool_registry[name].tool.description
