"""Files moved between real containers and the server's own storage, through the tools."""

import hashlib
import os
import shutil
import tarfile
import uuid
from pathlib import Path

import pytest

from docker_mcp.backend.containers import container_list, container_remove
from docker_mcp.server import _tool_registry

_IMAGE = "alpine:3"
FILE_ACTIONS = {"download", "upload", "export"}
_TOOLS = ("file", "file_write")
_USED: set[tuple[str, str]] = set()


@pytest.fixture
def named(host):
    """Names for containers on the host, each removed at the end."""
    run = f"docker-mcp-it-{uuid.uuid4().hex[:8]}"
    yield lambda part: f"{run}-{part}"
    for left in container_list({"name": run}, host=host):
        container_remove(left["Id"], force=True, host=host)


@pytest.fixture
def shared_folder():
    """A folder Docker Desktop shares with its containers, as the system's own for temporary files may not be."""
    folder = Path(__file__).parent / f".shared-{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    yield folder
    shutil.rmtree(folder)


@pytest.fixture
def asked(ask, host):
    def made(tool, action, **arguments):
        _USED.add((tool, action))
        if host and tool.startswith("container"):
            arguments["host"] = host
        return ask(tool, action=action, **arguments)

    return made


@pytest.fixture
def call(asked):
    def made(tool, action, **arguments):
        result = asked(tool, action, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content

    return made


@pytest.fixture
def refused(asked):
    def made(tool, action, **arguments):
        result = asked(tool, action, **arguments)
        assert result.is_error, result.structured_content
        return result.content[0].text

    return made


@pytest.fixture
def source(named, call):
    """A container that has stopped, with a folder of files, a link in it, and one that is not text."""
    script = (
        "mkdir -p /srv/app/conf && cd /srv/app && printf 'level = debug\\nport = 80\\n' > conf/app.conf "
        "&& ln -s conf/app.conf current && cp /bin/busybox tool && chmod 640 conf/app.conf"
    )
    name = named("source")
    ran = call("container_write", "run", image=_IMAGE, command=["sh", "-c", script], name=name, wait=True)
    assert ran["exit_code"] == 0
    return name


def test_a_folder_goes_from_one_container_to_another_unread(call, named, source):
    saved = call("container_write", "download", container=source, path="/srv/app")
    assert (saved["source"], saved["files"], saved["status"]) == (f"{source}:/srv/app", 3, "Temporary.")
    other = named("other")
    call("container_write", "create", image=_IMAGE, name=other)
    assert call("container_write", "upload", container=other, path="/srv", file=saved["file"])["files"] == 3
    again = call("container_write", "download", container=other, path="/srv/app/conf/app.conf")
    assert call("file", "read", file=again["file"])["lines"] == ["level = debug", "port = 80"]


def test_a_stopped_container_is_read_with_nothing_saved(call, source):
    before = call("file", "list")
    found = call("container", "contents", container=source, path="/srv/app")
    assert {entry["path"] for entry in found["entries"]} == {
        f"/srv/app/{name}" for name in ("conf", "conf/app.conf", "current", "tool")
    }
    for path in ("/srv/app/conf/app.conf", "/srv/app/current"):
        found = call("container", "read", container=source, path=path, match="port")
        assert (found["path"], found["lines"]) == ("/srv/app/conf/app.conf", ["port = 80"])
    assert call("container", "read", container=source, path="/srv/app/tool")["note"] == "It is not text."
    assert call("file", "list") == before


def test_an_upload_says_what_it_left(call, named, source):
    ref = call("container_write", "download", container=source, path="/srv/app")["file"]
    other = named("other")
    call("container_write", "run", image=_IMAGE, command=["sleep", "120"], name=other)
    given = {"container": other, "path": "/srv", "file": ref}
    found = call("container_write", "upload", **given)
    assert found["status"] == "Copied and checked: every file there matches the archive. It replaced nothing."
    assert found["paths"] == ["/srv/app"] and "replaced" not in found
    call(
        "container_write",
        "exec",
        container=other,
        command=["sh", "-c", "echo theirs > /srv/app/theirs; rm /srv/app/tool"],
    )
    found = call("container_write", "upload", **given)
    assert set(found["replaced"]) == {"/srv/app/conf/app.conf", "/srv/app/current"} and "differing" not in found


def test_what_the_container_would_not_see_is_not_uploaded(call, refused, named, source):
    ref = call("container_write", "download", container=source, path="/srv/app")["file"]
    other = named("memory")
    more = {"extra_kwargs": {"tmpfs": {"/scratch": ""}}}
    call("container_write", "run", image=_IMAGE, command=["sleep", "120"], name=other, **more)
    for path in ("/scratch", "/dev/shm"):
        assert "in memory" in refused("container_write", "upload", container=other, path=path, file=ref)


def test_what_is_in_a_folder_is_saved_and_expanded_without_it(call, source, tmp_path):
    dest = tmp_path / "old-api"
    found = call("container_write", "download", container=source, path="/srv/app/.", extract=True, dest_dir=str(dest))
    assert found["path"] == str(dest) and {path.name for path in dest.iterdir()} == {"conf", "current", "tool"}
    assert set(found["written"]) == {"conf/app.conf", "current", "tool"} and "archive" not in found


def test_an_archive_is_looked_into_after_its_container_has_gone(call, source, tmp_path):
    ref = call("container_write", "download", container=source, path="/srv/app")["file"]
    call("container_write", "remove", container=source)
    entries = {entry["path"]: entry for entry in call("file", "contents", file=ref)["entries"]}
    assert set(entries) == {"app", "app/conf", "app/conf/app.conf", "app/current", "app/tool"}
    assert entries["app/conf/app.conf"] == {"path": "app/conf/app.conf", "mode": "rw-r-----", "size": "24 B"}
    assert entries["app/current"]["link"] == "conf/app.conf"
    for path in ("app/current", "/srv/app/conf/app.conf"):
        assert call("file", "read", file=ref, path=path, match="port")["lines"] == ["port = 80"]
    assert call("file", "read", file=ref, path="app/tool")["note"] == "It is not text."
    found = call("file_write", "expand", file=ref, dest_dir=str(tmp_path / "e"))
    assert found["path"] == str(tmp_path / "e" / "app")
    assert (tmp_path / "e" / "app" / "current").read_text().startswith("level")
    found = call("file_write", "expand", file=ref, dest_dir=str(tmp_path / "e"), path="/srv/app/current")
    assert found["path"] == str(tmp_path / "e" / "app.conf") and Path(found["path"]).read_text().startswith("level")
    call("file_write", "delete", file=ref)


def test_a_container_is_exported_and_read(call, source):
    saved = call("container_write", "export", container=source)
    assert saved["source"] == source and saved["files"] > 50
    found = call("file", "read", file=saved["file"], path="/etc/os-release")
    assert any("Alpine" in line for line in found["lines"])


def test_a_link_is_followed(call, source):
    for path, text in {"/srv/app/current": "level = debug", "/etc/os-release": "ID=alpine"}.items():
        saved = call("container_write", "download", container=source, path=path)
        assert "is a link" in saved["note"] and saved["files"] == 1
        assert text in call("file", "read", file=saved["file"])["lines"]


def test_a_kept_file_is_where_it_was_asked_for(call, refused, source, tmp_path):
    dest = str(tmp_path / "new")
    saved = call("container_write", "download", container=source, path="/srv/app", dest_dir=dest)
    assert saved["path"] == str(tmp_path / "new" / f"{source}-app.tar") and saved["status"] == "Kept."
    assert Path(saved["path"]).is_file()
    folder = call("container_write", "download", container=source, path="/srv/app", extract=True, dest_dir=dest)
    assert folder["path"] == str(tmp_path / "new" / "app") and folder["files"] == 3
    assert (tmp_path / "new" / "app" / "conf" / "app.conf").is_file()
    assert "the user's to delete" in refused("file_write", "delete", file=saved["file"])


def test_what_is_not_there_is_said_to_be(refused, source):
    assert "could not be found in the container" in refused(
        "container_write", "download", container=source, path="/srv/none"
    )


def test_an_expanded_folder_can_be_mounted(host, call, named, source, shared_folder):
    if host:
        pytest.skip("a Docker elsewhere cannot see a folder on this machine")
    where = {"extract": True, "dest_dir": str(shared_folder)}
    path = call("container_write", "download", container=source, path="/srv/app", **where)["path"]
    # As somebody else, whom a private folder would shut out.
    given = {"command": ["ls", "/app"], "user": "1000", "volumes": [f"{path}:/app:ro"]}
    ran = call("container_write", "run", image=_IMAGE, name=named("user"), wait=True, **given)
    assert ran["lines"] == ["conf", "current", "tool"]


def test_a_program_with_two_names_still_runs_when_expanded(call, named, tmp_path):
    script = "mkdir /srv/app && cd /srv/app && cp /bin/busybox tool && ln tool twin && touch -d @1700000000 tool"
    name = named("twins")
    call("container_write", "run", image=_IMAGE, command=["sh", "-c", script], name=name, wait=True)
    call("container_write", "download", container=name, path="/srv/app", extract=True, dest_dir=str(tmp_path))
    tool, twin = ((tmp_path / "app" / each).stat() for each in ("tool", "twin"))
    assert tool.st_ino == twin.st_ino and os.access(tmp_path / "app" / "tool", os.X_OK)
    assert tool.st_mtime == 1_700_000_000


def test_a_whole_container_is_expanded_and_copied(call, source, tmp_path):
    ref = call("container_write", "export", container=source)["file"]
    everything = tmp_path / "all"
    found = call("file_write", "expand", file=ref, dest_dir=str(everything))
    assert found["path"] == str(everything)
    # What busybox is called by, each a link to an absolute path, and all of them in the folder.
    assert os.readlink(everything / "bin" / "ls") == "busybox" and "left_out" not in found
    outside = [path for path in everything.rglob("*") if not path.resolve().is_relative_to(tmp_path.resolve())]
    assert outside == []
    kept = call("file_write", "keep", file=ref, dest_dir=str(tmp_path))
    assert (kept["path"], kept["status"], kept["file"]) == (str(tmp_path / f"{source}.tar"), "Kept.", ref)
    with tarfile.open(kept["path"], "r:") as archive:
        settings = archive.extractfile("srv/app/conf/app.conf")
        assert settings is not None and settings.read() == b"level = debug\nport = 80\n"


def test_a_large_file_is_the_same_when_it_comes_back(call, named, tmp_path):
    script = "head -c 60000000 /dev/urandom > /srv/big && sha256sum /srv/big"
    name = named("big")
    [line] = call("container_write", "run", image=_IMAGE, command=["sh", "-c", script], name=name, wait=True)["lines"]
    saved = call("container_write", "download", container=name, path="/srv/big")
    # Sent back from the compressed copy, whose size on the disk is not what Docker is to be told.
    call("container_write", "create", image=_IMAGE, name=named("back"))
    call("container_write", "upload", container=named("back"), path="/srv", file=saved["file"])
    again = call("container_write", "download", container=named("back"), path="/srv/big")
    call("file_write", "expand", file=again["file"], dest_dir=str(tmp_path))
    with (tmp_path / "big").open("rb") as big:
        assert hashlib.file_digest(big, "sha256").hexdigest() == line.split()[0]


def test_every_action_on_files_was_tried(call):
    """Last, so that an action added later cannot go without a test against a real daemon."""
    if len(_USED) < 2:
        pytest.skip("the tests above were not run with this one")
    call("file", "list")
    tried = {tool: {action for name, action in _USED if name == tool} for tool in ("container_write", *_TOOLS)}
    assert tried["container_write"] >= FILE_ACTIONS
    for tool in _TOOLS:
        assert tried[tool] == set(_tool_registry[tool].tool.actions)
