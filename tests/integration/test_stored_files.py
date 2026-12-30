"""Files moved between real containers and the server's own storage, through the tools."""

import hashlib
import uuid

import pytest

from docker_mcp.backend import files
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
def asked(ask, host):
    def made(tool, action, **arguments):
        _USED.add((tool, action))
        if host and tool == "container_write":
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


def test_an_archive_is_looked_into_after_its_container_has_gone(call, source):
    ref = call("container_write", "download", container=source, path="/srv/app")["file"]
    call("container_write", "remove", container=source)
    entries = {entry["path"]: entry for entry in call("file", "contents", file=ref)["entries"]}
    assert set(entries) == {"app", "app/conf", "app/conf/app.conf", "app/current", "app/tool"}
    assert entries["app/conf/app.conf"] == {"path": "app/conf/app.conf", "mode": "rw-r-----", "size": "24 B"}
    assert entries["app/current"]["link"] == "conf/app.conf"
    for path in ("app/current", "/srv/app/conf/app.conf"):
        assert call("file", "read", file=ref, path=path, match="port")["lines"] == ["port = 80"]
    assert call("file", "read", file=ref, path="app/tool")["note"] == "It is not text."
    folder = call("file_write", "expand", file=ref)
    assert (files.storage().find(folder["file"]).path / "app" / "current").read_text().startswith("level")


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
    dest = tmp_path / "app.tar"
    saved = call("container_write", "download", container=source, path="/srv/app", dest_path=str(dest))
    assert dest.is_file() and saved["status"] == "Kept."
    folder = call(
        "container_write", "download", container=source, path="/srv/app", extract=True, dest_path=str(tmp_path / "e")
    )
    assert (tmp_path / "e" / "app" / "conf" / "app.conf").is_file() and folder["files"] == 3
    assert "the user's to delete" in refused("file_write", "delete", file=saved["file"])


def test_what_is_not_there_is_said_to_be(refused, source):
    assert "could not be found in the container" in refused(
        "container_write", "download", container=source, path="/srv/none"
    )


def test_a_mounted_folder_is_not_deleted(call, refused, named, source):
    folder = call("container_write", "download", container=source, path="/srv/app", extract=True)
    user = named("user")
    call("container_write", "create", image=_IMAGE, name=user, volumes=[f"{folder['path']}/app:/app"])
    assert f"in use by container '{user}'" in refused("file_write", "delete", file=folder["file"])
    call("container_write", "remove", container=user)
    assert call("file_write", "delete", file=folder["file"])["deleted"] == folder["file"]


def test_a_large_file_is_the_same_when_it_comes_back(call, named, source):
    script = "head -c 60000000 /dev/urandom > /srv/big && sha256sum /srv/big"
    name = named("big")
    [line] = call("container_write", "run", image=_IMAGE, command=["sh", "-c", script], name=name, wait=True)["lines"]
    saved = call("container_write", "download", container=name, path="/srv/big", extract=True)
    with (files.storage().find(saved["file"]).path / "big").open("rb") as big:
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
