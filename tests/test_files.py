"""The files the server saved, where they meet Docker: what uses a folder, and the redaction of what is read."""

import gzip
import json
import os
import threading
import time
from unittest.mock import MagicMock

import pytest
from docker.errors import DockerException

from docker_mcp import _hosts
from docker_mcp.backend import _storage, files
from docker_mcp.backend._storage import Holder, Origin
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError
from docker_mcp.redaction import settings, wire
from docker_mcp.redaction.redactor import Redactor
from tests.conftest import docker_clients
from tests.test_archives import DIR, tar

# The reference of the archive that `stored_archive` keeps.
STORED = "f0000e7c0"
_CONF = "level = debug\nport = 80\n"


def keep(archive=None, storage=None, dest_path=None, *, container="web", inside="/etc", host="default", url=""):
    """Save an archive as a download does."""
    archive = archive or tar(("etc", *DIR), ("etc/app.conf", _CONF))
    origin = Origin(container, inside, host, url)
    return (storage or files.storage()).save_archive(
        iter([archive.getvalue()]), origin, files._archives.count, dest_path
    )


def keep_as_stored(monkeypatch, archive=None):
    """Save an archive of `/etc` as `STORED`, so that a list of calls can name it."""
    with monkeypatch.context() as patched:
        patched.setattr("docker_mcp.backend._storage.secrets.token_hex", lambda _: STORED[1:])
        return keep(archive)


@pytest.fixture
def stored_archive(monkeypatch):
    """The archive that is always `STORED`."""
    return keep_as_stored(monkeypatch)


def folder(dest_path=None, **origin):
    """Expand an archive into a stored folder, as `expand` does."""
    return files.file_expand(keep(**origin).ref, dest_path)


# --- whether a folder is in use --------------------------------------------------------------------------


def container(name="web", mounts=(), **labels):
    labels = {f"com.docker.compose.project.{key}": value for key, value in labels.items()}
    return MagicMock(attrs={"Id": "a" * 64, "Names": [f"/{name}"], "Mounts": mounts, "Labels": labels or None})


@pytest.fixture
def hosts(monkeypatch):
    """What each host's Docker says is on it, by label: a list of containers, or how asking it fails."""
    found = {}

    def client(label=None):
        listing = found[label or "default"]
        docker_client = MagicMock()
        docker_client.containers.list.side_effect = listing if callable(listing) else lambda **_: listing
        return docker_client

    with docker_clients(side_effect=client):
        yield found


@pytest.mark.parametrize(
    "using",
    [
        {"mounts": [{"Source": "{path}"}]},
        {"mounts": [{"Source": "{path}/etc/nginx"}]},
        # As Docker Desktop has it.
        {"mounts": [{"Source": "/host_mnt{path}/etc"}]},
        {"working_dir": "{path}/etc"},
        {"config_files": "/srv/compose.yaml,{path}/etc/compose.yaml"},
    ],
)
def test_a_folder_mounted_or_run_from_is_in_use(hosts, using):
    stored = folder()
    using = json.loads(json.dumps(using).replace("{path}", stored.path.as_posix()))
    hosts["default"] = [container("other"), container(**using)]
    assert files.in_use([stored]) == {stored.ref: Holder("in use by container 'web'", True)}
    with pytest.raises(ToolInputError, match="in use by container 'web'"):
        files.file_delete(stored.ref)
    hosts["default"] = [container("other", [{"Source": f"/srv/{stored.ref}0"}, {"Type": "volume"}])]
    assert files.in_use([stored]) == {}
    files.file_delete(stored.ref)
    assert not stored.path.exists()


def test_a_folder_may_be_in_use_on_a_host_that_does_not_answer(hosts, configure_hosts, monkeypatch):
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    monkeypatch.setattr(files, "_ASK_SECONDS", 0.2)
    stored = folder(host="dev", url="ssh://dev")
    never = threading.Event()
    hosts.update(dev=[], prod=lambda **_: never.wait() and [])
    began = time.monotonic()
    [holder] = files.in_use([stored]).values()
    assert time.monotonic() - began < 5
    never.set()
    assert holder == Holder("it may be in use on prod, which did not answer", False)
    hosts["prod"] = MagicMock(side_effect=DockerException("refused"))
    assert files.in_use([stored]) == {stored.ref: holder}
    hosts["dev"] = [container(mounts=[{"Source": str(stored.path)}])]
    assert files.in_use([stored])[stored.ref] == Holder("in use by container 'web' on host 'dev'", True)


def test_a_folder_may_be_in_use_on_a_host_that_only_the_server_that_saved_it_had(hosts, configure_hosts):
    configure_hosts("dev=ssh://dev, prod=ssh://prod")
    stored = folder()
    configure_hosts("dev=ssh://dev")
    hosts["dev"] = []
    assert files.in_use([stored]) == {
        stored.ref: Holder("it may be in use on a host that this server does not have", False)
    }


# --- redaction -------------------------------------------------------------------------------------------

_SECRET = "s3cr3t-" + "q7Zk1" * 3


@pytest.fixture
def known(monkeypatch):
    """Two hosts, `prod` redacted and with a credential the server has read from it."""
    monkeypatch.setattr(_hosts, "_registry", _hosts.parse_registry("dev=ssh://dev, prod=ssh://prod(redact)"))
    monkeypatch.setattr(settings, "_global", False)
    monkeypatch.setattr(wire, "REDACTOR", Redactor(host_labels=_hosts.labels))
    read = []
    monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", lambda self: read.append(self))
    wire.REDACTOR.remember(_SECRET, "prod")
    return read


def _holding(text, **origin):
    return keep(tar(("app.conf", text)), inside="/app.conf", **origin).ref


def test_text_is_redacted_by_the_host_it_came_from(known):
    read = files.file_read(_holding(f"pw={_SECRET}\n", host="prod", url="ssh://prod"))[2]
    assert _SECRET not in read[0] and "[REDACTED:" in read[0]
    assert len(known) == 1
    # As another host's credentials are its own, seeing one there says nothing about it.
    assert files.file_read(_holding(f"pw={_SECRET}\n", host="dev", url="ssh://dev"))[2] == [f"pw={_SECRET}"]
    assert len(known) == 1


def test_a_host_is_known_by_its_address_and_not_by_what_another_server_calls_it(known):
    assert "[REDACTED:" in files.file_read(_holding(_SECRET, host="dev", url="ssh://prod"))[2][0]


def test_text_from_a_host_that_is_no_longer_here_is_redacted_if_any_is(known, monkeypatch):
    ref = _holding(_SECRET, host="old", url="ssh://old")
    assert "[REDACTED:" in files.file_read(ref)[2][0]
    monkeypatch.setattr(_hosts, "_registry", _hosts.parse_registry("dev=ssh://dev"))
    assert files.file_read(ref)[2] == [_SECRET]


def test_a_credential_over_several_lines_or_across_the_most_that_is_read_is_redacted(known, monkeypatch):
    several = "-----first line\nsecond line-----"
    wire.REDACTOR.remember(several, "prod")
    lines = files.file_read(_holding(f"a\n{several}\nb", host="prod", url="ssh://prod"))[2]
    assert "second line" not in "\n".join(lines) and (lines[0], lines[-1]) == ("a", "b")
    monkeypatch.setattr(files._archives, "MOST_TEXT", 10)
    [line] = files.file_read(_holding(f"pw={_SECRET}\nlater", host="prod", url="ssh://prod"))[2]
    assert line.startswith("pw=[REDACTED:")


def test_text_is_refused_when_the_hosts_credentials_cannot_be_read(known, monkeypatch):
    def fails(self):
        raise DockerException("socket closed")

    monkeypatch.setattr(wire.HostHarvest, "ensure_fresh", fails)
    ref = _holding(_SECRET, host="prod", url="ssh://prod")
    with pytest.raises(RemoteFailureError, match="socket closed"):
        files.file_read(ref)


def test_a_name_in_an_error_is_redacted(known):
    ref = keep(tar((f"{_SECRET}/x", "1"), (f"{_SECRET}/y", "2")), host="prod", url="ssh://prod", inside="/a").ref
    for call in (lambda: files.file_read(ref, "x/z"), lambda: files.file_read(ref, _SECRET)):
        with pytest.raises(ToolInputError) as caught:
            call()
        assert _SECRET not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None


# --- what may be sent ------------------------------------------------------------------------------------


def test_a_tar_from_elsewhere_can_be_sent_and_anything_else_cannot(tmp_path):
    data = tar(("a", "x"), ("b", "y")).getvalue()
    (tmp_path / "a.tar").write_bytes(data)
    (tmp_path / "a.tgz").write_bytes(gzip.compress(data))
    (tmp_path / "a.txt").write_text("hello")
    for name, count in {"a.tar": 2, "a.tgz": None}.items():
        with files.to_send(str(tmp_path / name)) as (archive, _, counted):
            assert (archive.read(), counted) == ((tmp_path / name).read_bytes(), count)
    for name, why in {"a.txt": "not a whole tar", "": "is a folder", "gone.tar": "gone.tar"}.items():
        with pytest.raises(ToolInputError, match=why), files.to_send(str(tmp_path / name)):
            pass


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX pipes")
def test_a_pipe_is_not_waited_for(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(ToolInputError, match="is not a file"), files.to_send(str(tmp_path / "pipe")):
        pass


# --- while the server runs -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("inside", "mounted", "warned"), [(True, False, True), (True, True, False), (False, False, False)]
)
def test_a_server_in_a_container_says_when_its_files_will_be_lost(monkeypatch, inside, mounted, warned):
    monkeypatch.setattr(files, "in_container", lambda: inside)
    monkeypatch.setattr(files, "_host_backed", lambda path: mounted)
    found = files.startup_warnings()
    assert len(found) == warned
    if warned:
        assert "lost with this container" in found[0] and f":{files.storage().root}" in found[0]


def test_what_is_due_goes_when_the_server_starts_and_every_hour(monkeypatch, caplog):
    saved, done = keep(), []

    def sleep(seconds):
        done.append(seconds)
        if len(done) == 3:
            raise SystemExit

    monkeypatch.setattr(files.time, "sleep", sleep)
    chosen = _storage.settings()
    monkeypatch.setattr(_storage, "_settings", _storage.Settings(chosen.base, chosen.limit, 1e-9))
    sweep, swept = _storage.Storage.sweep, []

    def fails_once(self):
        swept.append(1)
        if len(swept) == 1:
            raise CapabilityError("the disk is away")
        sweep(self)

    monkeypatch.setattr(_storage.Storage, "sweep", fails_once)
    with pytest.raises(SystemExit):
        files._sweep_for_ever()
    assert done == [3600] * 3 and "the disk is away" in caplog.text
    assert not saved.path.exists()
