"""The files the server keeps: where they are, how long for, and what several servers sharing them may do."""

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import requests.exceptions

from docker_mcp.backend import _storage
from docker_mcp.backend._storage import Holder, Origin, Storage
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError, ToolRefusalError

HOUR = 3600.0
ORIGIN = Origin("web", "/etc", "default", "unix:///var/run/docker.sock")
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


class Hosts:
    """Stands in for asking every host which folders are in use."""

    def __init__(self) -> None:
        self.held: dict[str, Holder] = {}
        self.asked: list[list[str]] = []
        self.then = lambda: None

    def __call__(self, folders):
        self.asked.append([folder.ref for folder in folders])
        self.then()
        return {folder.ref: self.held[folder.ref] for folder in folders if folder.ref in self.held}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def hosts():
    return Hosts()


@pytest.fixture
def storage(tmp_path, clock, hosts):
    return Storage(tmp_path / "state", limit=1000, keep_seconds=24 * HOUR, in_use=hosts, clock=clock)


def save(storage, data=b"x" * 100, dest_path=None, **more):
    return storage.save_archive(iter([data]), ORIGIN, lambda handle: len(handle.read()), dest_path, **more)


def folder(storage, archive, size=100, dest_path=None):
    def expand(into: Path) -> tuple[int, int]:
        (into / "a").write_bytes(b"x" * size)
        return size, 1

    return storage.save_folder(archive, expand, dest_path)


def refs(storage):
    return {stored.ref for stored in storage.all()}


def files_in(storage):
    return sorted(path.name for path in (storage.root / "files").iterdir())


# --- saving ------------------------------------------------------------------------------------------------


def test_what_is_saved_is_found_again_by_another_server_on_the_same_storage(storage, tmp_path, clock, hosts):
    saved = save(storage, b"abc")
    again = Storage(tmp_path / "state", limit=1000, keep_seconds=24 * HOUR, in_use=hosts, clock=clock)
    assert again.find(saved.ref) == saved
    with again.opened(saved) as (handle, _):
        assert handle.read() == b"abc"


def test_nothing_is_made_until_something_is_saved(storage):
    assert storage.all() == []
    storage.sweep()
    assert not storage.root.exists()


@posix
def test_everything_is_private_to_the_servers_user(storage, tmp_path):
    before = os.umask(0)
    try:
        archive = save(storage)
        save(storage, dest_path=str(tmp_path / "kept.tar"))
        kept = folder(storage, archive, dest_path=str(tmp_path / "kept"))
        temporary = folder(storage, archive)
    finally:
        os.umask(before)

    def mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    assert mode(storage.root) == mode(storage.root / "files") == mode(kept.path) == 0o700
    assert mode(storage.root / "index.sqlite3") == mode(archive.path) == mode(tmp_path / "kept.tar") == 0o600
    # Nobody else can reach it, and a container it is mounted in may run as another user.
    assert mode(temporary.path) == 0o755


@posix
def test_a_storage_folder_others_could_read_is_closed_to_them(storage):
    storage.root.mkdir(parents=True, mode=0o755)
    save(storage)
    assert stat.S_IMODE(storage.root.stat().st_mode) == 0o700


@posix
def test_a_link_where_the_storage_should_be_is_refused(storage, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    storage.root.parent.mkdir()
    storage.root.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(CapabilityError, match="not a folder of this server's own user"):
        save(storage)
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_a_kept_file_is_where_it_was_asked_for_and_never_expires(storage, tmp_path, clock):
    dest = tmp_path / "out.tar"
    saved = save(storage, dest_path=str(dest))
    assert (saved.kept, saved.path, storage.expires_at(saved)) == (True, dest, None)
    clock.now += 400 * 24 * HOUR
    storage.sweep()
    assert storage.find(str(dest)) == storage.find(saved.ref) == saved
    assert storage.used() == 0


def test_the_home_directory_is_understood_in_a_path(storage, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert save(storage, dest_path="~/out.tar").path == tmp_path / "out.tar"


def test_a_file_that_is_there_is_replaced_only_when_asked(storage, tmp_path):
    dest = tmp_path / "out.tar"
    dest.write_bytes(b"theirs")
    with pytest.raises(ToolInputError, match="there already"):
        save(storage, dest_path=str(dest))
    assert dest.read_bytes() == b"theirs"
    first = save(storage, b"one", str(dest), overwrite=True)
    second = save(storage, b"two", str(dest), overwrite=True)
    assert dest.read_bytes() == b"two"
    assert refs(storage) == {second.ref} != {first.ref}


@pytest.mark.parametrize(
    ("path", "why"), [("there", "is a folder"), ("missing/out.tar", "is not a directory"), ("state", "own folder")]
)
def test_a_place_that_will_not_do_is_refused_before_anything_is_read(storage, tmp_path, path, why):
    save(storage)
    (tmp_path / "there").mkdir()
    dest = storage.root / "files" / "x.tar" if path == "state" else tmp_path / path
    chunks = iter([b"x"])
    with pytest.raises(ToolInputError, match=why):
        storage.save_archive(chunks, ORIGIN, lambda handle: 1, str(dest), overwrite=True)
    assert next(chunks) == b"x"


def test_a_folder_never_replaces_anything(storage, tmp_path):
    archive = save(storage)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").write_text("theirs")
    for name in "ab":
        with pytest.raises(ToolInputError, match="there already"):
            folder(storage, archive, dest_path=str(tmp_path / name))
        with pytest.raises(ToolInputError, match="there already"):
            storage.check_new_folder(str(tmp_path / name))


@pytest.mark.parametrize("dest", [None, "out.tar"])
@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (OSError("the socket closed"), RemoteFailureError),
        (requests.exceptions.ConnectionError("gone"), requests.exceptions.ConnectionError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
def test_one_that_stops_arriving_leaves_nothing_and_loses_nothing(storage, tmp_path, dest, failure, raised):
    def stops():
        yield b"part"
        raise failure

    place = str(tmp_path / dest) if dest else None
    if place:
        Path(place).write_bytes(b"theirs")
    with pytest.raises(raised):
        storage.save_archive(stops(), ORIGIN, lambda handle: 1, place, overwrite=True)
    assert files_in(storage) == [] and storage.all() == []
    assert not place or Path(place).read_bytes() == b"theirs"


def test_one_that_is_not_whole_is_not_saved(storage, tmp_path):
    def cut_short(handle):
        raise RemoteFailureError("it ends too soon")

    (tmp_path / "out.tar").write_bytes(b"theirs")
    with pytest.raises(RemoteFailureError):
        storage.save_archive(iter([b"x"]), ORIGIN, cut_short, str(tmp_path / "out.tar"), overwrite=True)
    assert (tmp_path / "out.tar").read_bytes() == b"theirs"


def test_one_that_never_ends_is_stopped(storage, monkeypatch):
    monkeypatch.setattr(_storage, "MOST_SECONDS", -1)
    with pytest.raises(RemoteFailureError, match="stopped after"):
        save(storage)


@posix
@pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root can write anywhere")
def test_a_disk_that_cannot_be_written_to_says_so(storage, tmp_path):
    (tmp_path / "shut").mkdir(mode=0o500)
    with pytest.raises(CapabilityError, match="could not write to .*Permission denied"):
        save(storage, dest_path=str(tmp_path / "shut" / "out.tar"))


@pytest.mark.parametrize("spoil", ["another version", "not an index"])
def test_an_index_that_cannot_be_used_stops_a_save_before_anything_is_written(storage, tmp_path, spoil):
    save(storage)
    index = storage.root / "index.sqlite3"
    if spoil == "not an index":
        index.write_bytes(b"something else entirely" * 100)
    else:
        with sqlite3.connect(index) as connection:
            connection.execute("PRAGMA user_version = 99")
        connection.close()
    (tmp_path / "out.tar").write_bytes(b"theirs")
    with pytest.raises(CapabilityError):
        save(storage, dest_path=str(tmp_path / "out.tar"), overwrite=True)
    assert (tmp_path / "out.tar").read_bytes() == b"theirs"


def test_a_folder_that_fails_part_way_leaves_nothing(storage, tmp_path):
    def fails(into):
        (into / "a").write_text("x")
        raise ToolInputError("unsafe")

    archive = save(storage)
    for dest in (None, str(tmp_path / "out")):
        with pytest.raises(ToolInputError, match="unsafe"):
            storage.save_folder(archive, fails, dest)
    assert files_in(storage) == [archive.path.name]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["state"]


# --- finding and opening -----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["f00000000", "/etc/passwd", "../index.sqlite3", "index.sqlite3", ""])
def test_only_what_was_saved_can_be_named(storage, name):
    save(storage)
    with pytest.raises(ToolInputError, match="only what this server saved"):
        storage.find(name)


def test_opening_one_is_using_it(storage, clock):
    saved = save(storage)
    clock.now += 20 * HOUR
    with storage.opened(saved) as (_, used):
        assert storage.expires_at(used) == clock.now + 24 * HOUR
    clock.now += 20 * HOUR
    assert storage.find(saved.ref)


def test_a_kept_archive_that_has_changed_is_refused(storage, tmp_path):
    saved = save(storage, b"a" * 100, str(tmp_path / "out.tar"))
    saved.path.write_bytes(b"b" * 100)
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved):
        pass


def test_a_kept_archive_changed_without_changing_its_times_is_refused(storage, tmp_path):
    saved = save(storage, b"a" * 100, str(tmp_path / "out.tar"))
    was = saved.path.stat()
    saved.path.write_bytes(b"b" * 100)
    os.utime(saved.path, ns=(was.st_atime_ns, was.st_mtime_ns))
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved):
        pass


def test_a_kept_archive_only_touched_is_read_once_more_and_then_known(storage, tmp_path, monkeypatch):
    saved = save(storage, b"a" * 100, str(tmp_path / "out.tar"))
    os.utime(saved.path, (1, 1))
    read = []
    digest = _storage._digest
    monkeypatch.setattr(_storage, "_digest", lambda handle: read.append(1) or digest(handle))
    for _ in range(2):
        with storage.opened(saved) as (handle, _):
            assert handle.read() == b"a" * 100
    assert read == [1]


@posix
def test_a_pipe_put_in_its_place_is_refused_and_not_waited_for(storage, tmp_path):
    saved = save(storage, dest_path=str(tmp_path / "out.tar"))
    saved.path.unlink()
    os.mkfifo(saved.path)
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved):
        pass


def test_a_kept_archive_that_has_gone_is_said_to_be(storage, tmp_path, clock):
    saved = save(storage, dest_path=str(tmp_path / "out.tar"))
    assert storage.problem(saved) is None
    saved.path.write_bytes(b"shorter")
    assert "changed" in storage.problem(saved)
    saved.path.unlink()
    assert "not there" in storage.problem(saved)
    with pytest.raises(ToolInputError, match="cannot be read"), storage.opened(saved):
        pass
    storage.sweep()
    assert refs(storage) == {saved.ref}  # it may be on a disk that is not mounted
    clock.now += 31 * 24 * HOUR
    storage.sweep()
    assert refs(storage) == set()


def test_a_folder_is_not_opened_as_an_archive(storage):
    archive = save(storage)
    made = folder(storage, archive)
    with pytest.raises(ToolInputError, match=f"it was made from, '{archive.ref}'"), storage.opened(made):
        pass


# --- expiry ------------------------------------------------------------------------------------------------


def test_a_temporary_archive_goes_a_day_after_its_last_use(storage, clock):
    saved = save(storage)
    clock.now += 24 * HOUR - 1
    storage.sweep()
    assert refs(storage) == {saved.ref}
    clock.now += 1
    # At once for whoever asks, whether or not it has been deleted yet.
    assert refs(storage) == set()
    storage.sweep()
    assert files_in(storage) == []


def test_a_folder_in_use_does_not_go_and_its_time_starts_again(storage, clock, hosts):
    made = folder(storage, save(storage))
    hosts.held[made.ref] = Holder("in use by container 'web'", True)
    clock.now += 30 * HOUR
    storage.sweep()
    [found] = storage.all()
    assert storage.expires_at(found) == clock.now + 24 * HOUR and found.path.is_dir()
    hosts.held.clear()
    clock.now += 24 * HOUR
    storage.sweep()
    assert refs(storage) == set() and files_in(storage) == []


def test_a_folder_that_may_be_in_use_does_not_go_and_says_why(storage, clock, hosts):
    made = folder(storage, save(storage))
    hosts.held[made.ref] = Holder("prod did not answer", False)
    clock.now += 30 * HOUR
    storage.sweep()
    [found] = storage.all()
    assert (found.held, storage.expires_at(found)) == ("prod did not answer", None)


def test_a_folder_used_while_the_hosts_are_asked_does_not_go(storage, clock, hosts):
    made = folder(storage, save(storage))
    clock.now += 30 * HOUR

    def used_meanwhile():
        with storage._transaction() as index:
            index.execute("UPDATE stored SET used_at = ?", (clock.now,))

    hosts.then = used_meanwhile
    storage.sweep()
    assert made.path.is_dir() and refs(storage) == {made.ref}


def test_a_save_asks_no_host_about_a_folder_that_is_due(storage, clock, hosts):
    made = folder(storage, save(storage))
    clock.now += 30 * HOUR
    save(storage)
    assert hosts.asked == [] and made.path.is_dir()


# --- the limit ----------------------------------------------------------------------------------------------


def test_the_least_recently_used_go_to_make_room(storage, clock):
    saved = []
    for _ in range(4):
        saved.append(save(storage, b"x" * 250))
        clock.now += 1
    with storage.opened(saved[0]):
        pass
    clock.now += 1
    new = save(storage, b"x" * 400)
    assert new.made_room == (saved[1].ref, saved[2].ref)
    assert refs(storage) == {saved[0].ref, saved[3].ref, new.ref}
    assert files_in(storage) == sorted(f"{ref}.tar" for ref in refs(storage))
    assert storage.used() <= storage.limit


def test_one_larger_than_the_limit_is_refused_as_soon_as_it_is(storage):
    other = save(storage)
    read = []

    def endless():
        while True:
            read.append(1)
            yield b"x" * 100

    with pytest.raises(ToolInputError, match="larger than the 1000 B"):
        storage.save_archive(endless(), ORIGIN, lambda handle: 1)
    assert len(read) == 11
    assert files_in(storage) == [other.path.name]


def test_a_kept_file_is_not_held_to_the_limit(storage, tmp_path):
    other = save(storage, b"x" * 900)
    save(storage, b"x" * 5000, str(tmp_path / "out.tar"))
    assert other.ref in refs(storage)


@pytest.mark.parametrize("certain", [True, False])
def test_a_folder_in_use_never_goes_to_make_room(storage, clock, hosts, certain):
    archive = save(storage, b"x" * 100)
    clock.now += 1
    made = folder(storage, archive, 600)
    clock.now += 1
    later = save(storage, b"x" * 200)
    clock.now += 1
    hosts.held[made.ref] = Holder("in use", certain)
    # Room is made from what is newer than it.
    new = save(storage, b"x" * 400)
    assert new.made_room == (archive.ref, later.ref) and made.path.is_dir()
    with pytest.raises(ToolInputError, match="would not fit"):
        save(storage, b"x" * 401)
    assert refs(storage) == {made.ref, new.ref}
    assert files_in(storage) == sorted([made.ref, f"{new.ref}.tar"])


def test_a_folder_saved_while_the_hosts_are_asked_is_asked_about_too(storage, clock, hosts, tmp_path):
    archive = save(storage, dest_path=str(tmp_path / "kept.tar"))
    first = folder(storage, archive, 500)
    second = []

    def another_server_saves_one():
        if not second:
            second.append(None)
            second[0] = folder(storage, archive, 500)
            hosts.held[second[0].ref] = Holder("in use", True)

    hosts.then = another_server_saves_one
    with pytest.raises(ToolInputError, match="would not fit"):
        save(storage, b"x" * 600)
    assert second[0].path.is_dir()
    assert first.ref in refs(storage)  # not deleted either, as that would not have been enough


# --- deleting ------------------------------------------------------------------------------------------------


def test_a_temporary_one_can_be_deleted(storage):
    archive = save(storage)
    made = folder(storage, archive)
    storage.delete(archive)
    storage.delete(made)
    assert files_in(storage) == [] and storage.all() == []


def test_a_kept_one_is_not_deleted(storage, tmp_path):
    saved = save(storage, dest_path=str(tmp_path / "out.tar"))
    with pytest.raises(ToolRefusalError, match="the user's to delete"):
        storage.delete(saved)
    assert saved.path.exists()


def test_a_folder_in_use_is_not_deleted(storage, hosts):
    made = folder(storage, save(storage))
    hosts.held[made.ref] = Holder("in use by container 'web'", True)
    with pytest.raises(ToolInputError, match="in use by container 'web'"):
        storage.delete(made)
    assert made.path.is_dir()


@posix
def test_deleting_a_folder_does_not_follow_a_link_out_of_it(storage, tmp_path):
    (tmp_path / "theirs").mkdir()
    (tmp_path / "theirs" / "a").write_text("x")
    made = folder(storage, save(storage))
    (made.path / "out").symlink_to(tmp_path / "theirs")
    storage.delete(made)
    assert (tmp_path / "theirs" / "a").exists()


# --- several servers, and ones that die ---------------------------------------------------------------------

_ANOTHER_SERVER = """
import sys
from pathlib import Path
from docker_mcp.backend._storage import Origin, Storage

storage = Storage(Path(sys.argv[1]), limit=2000, keep_seconds=3600, in_use=lambda folders: {})
origin = Origin("web", "/etc", "default", "")

def expand(into):
    (into / "a").write_bytes(b"x" * 150)
    return 150, 1

def endless():
    yield b"x" * 100
    print("saving", flush=True)
    sys.stdin.read()

if sys.argv[2] == "die":
    storage.save_archive(endless(), origin, lambda handle: 1)
for _ in range(25):
    archive = storage.save_archive(iter([b"x" * 150]), origin, lambda handle: 1)
    try:
        with storage.opened(archive) as (handle, stored):
            storage.save_folder(stored, expand)
    except Exception as exc:
        # The others may have needed the room already.
        if "cannot be read" not in str(exc) and "changed since" not in str(exc):
            raise
"""


def _another_server(base, doing):
    return subprocess.Popen(  # noqa: S603 - our own interpreter and a fixed script
        [sys.executable, "-c", _ANOTHER_SERVER, str(base), doing],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_several_servers_can_share_it(tmp_path):
    servers = [_another_server(tmp_path, "save") for _ in range(4)]
    for server in servers:
        _, errors = server.communicate(timeout=60)
        assert server.returncode == 0, errors
    storage = Storage(tmp_path, limit=2000, keep_seconds=HOUR, in_use=lambda folders: {})
    assert 0 < storage.used() <= storage.limit
    assert files_in(storage) == sorted(stored.path.name for stored in storage.all())


def test_threads_of_one_server_can_share_it(storage):
    failures = []

    def work():
        try:
            for _ in range(10):
                storage.delete(save(storage, b"x" * 10))
        except Exception as exc:
            failures.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures and storage.all() == [] and files_in(storage) == []


def test_what_a_server_killed_part_way_left_goes_once_it_is_old(tmp_path, clock, hosts):
    server = _another_server(tmp_path, "die")
    assert server.stdout is not None and server.stdout.readline() == "saving\n"
    server.kill()
    server.communicate()
    storage = Storage(tmp_path, limit=2000, keep_seconds=HOUR, in_use=hosts, clock=clock)
    assert len(files_in(storage)) == 1 and storage.all() == []
    # It could be another server's that is still saving.
    storage.sweep()
    assert len(files_in(storage)) == 1
    clock.now += 2 * HOUR + 60
    storage.sweep()
    assert files_in(storage) == []


def test_a_folder_with_old_times_in_it_is_not_taken_for_left_behind(storage, clock):
    save(storage)
    new = storage.root / "files" / "f12345678"
    new.mkdir()
    os.utime(new, (1, 1))
    storage.sweep()
    assert new.exists()


# --- the settings --------------------------------------------------------------------------------------------


def _load(monkeypatch, **values):
    for name in (_storage.DIRECTORY_VAR, _storage.LIMIT_VAR, _storage.HOURS_VAR):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(f"DOCKER_MCP_SERVER_FILES_{name}", value)
    monkeypatch.setattr(_storage, "_settings", None)
    _storage.load()
    return _storage.settings()


def test_the_settings_say_where_how_much_and_how_long(monkeypatch, tmp_path):
    chosen = _load(monkeypatch, DIR=str(tmp_path), LIMIT="200m", HOURS="1.5")
    assert (chosen.base, chosen.limit, chosen.hours) == (tmp_path, 200 * 1024**2, 1.5)


def test_what_is_left_blank_is_the_default(monkeypatch):
    chosen = _load(monkeypatch, DIR="", LIMIT=" ", HOURS="")
    assert (chosen.limit, chosen.hours) == (5 * 1024**3, 24.0)


@posix
def test_by_default_it_is_under_the_home_directory_with_other_programs_state(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    assert _load(monkeypatch).base == tmp_path / ".local" / "state"
    monkeypatch.setenv("XDG_STATE_HOME", "relative")  # which the specification says to ignore
    assert _load(monkeypatch).base == tmp_path / ".local" / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert _load(monkeypatch).base == tmp_path / "state"


@pytest.mark.parametrize(
    ("name", "value"),
    [("LIMIT", "lots"), ("LIMIT", "0"), ("LIMIT", "-1"), ("HOURS", "soon"), ("HOURS", "0"), ("HOURS", "nan")]
    + [("HOURS", "inf")],
)
def test_a_setting_that_cannot_be_read_stops_the_server(monkeypatch, capsys, name, value):
    with pytest.raises(SystemExit):
        _load(monkeypatch, **{name: value})
    assert f"DOCKER_MCP_SERVER_FILES_{name} must be" in capsys.readouterr().err


def test_the_index_holds_what_was_saved(storage):
    saved = save(storage, b"abc")
    connection = sqlite3.connect(storage.root / "index.sqlite3")
    [(digest, identity)] = connection.execute("SELECT sha256, identity FROM stored").fetchall()
    connection.close()
    assert digest == hashlib.sha256(b"abc").hexdigest()
    assert json.loads(identity)[0] == saved.size == 3
