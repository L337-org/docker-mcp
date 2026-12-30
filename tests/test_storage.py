"""The files the server keeps: where they are, how long for, and what several servers sharing them may do."""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
import requests.exceptions

from docker_mcp.backend import _archives, _storage
from docker_mcp.backend._storage import Origin, Storage
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError, ToolRefusalError

HOUR = 3600.0
ORIGIN = Origin("web", "/etc", "default", "unix:///var/run/docker.sock")
# What a kept archive of that is called.
OUT = "web-etc.tar"
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def storage(tmp_path, clock):
    return Storage(tmp_path / "state", limit=1000, keep_seconds=24 * HOUR, clock=clock)


def save(storage, data=b"x" * 100, dest_dir=None, **more):
    return storage.save_archive(iter([data]), ORIGIN, lambda handle: len(handle.read()), dest_dir, **more)


def noise(size):
    """What does not compress, to take that much on the disk and a few bytes more."""
    return os.urandom(size)


def reads(storage, stored):
    with storage.opened(stored) as (handle, _):
        return handle.read()


def refs(storage):
    return {stored.ref for stored in storage.all()}


def files_in(storage):
    return sorted(path.name for path in (storage.root / "files").iterdir())


# --- saving ------------------------------------------------------------------------------------------------


def test_what_is_saved_is_found_again_by_another_server_on_the_same_storage(storage, tmp_path, clock):
    saved = save(storage, b"abc")
    again = Storage(tmp_path / "state", limit=1000, keep_seconds=24 * HOUR, clock=clock)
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
        save(storage, dest_dir=str(tmp_path))
    finally:
        os.umask(before)

    def mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    assert mode(storage.root) == mode(storage.root / "files") == 0o700
    assert mode(storage.root / "index.sqlite3") == mode(archive.path) == mode(tmp_path / OUT) == 0o600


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
    dest = tmp_path / OUT
    saved = save(storage, dest_dir=str(tmp_path))
    assert (saved.kept, saved.path, storage.expires_at(saved)) == (True, dest, None)
    clock.now += 400 * 24 * HOUR
    storage.sweep()
    assert storage.find(str(dest)) == storage.find(saved.ref) == saved
    assert storage.used() == 0


def test_the_home_directory_is_understood_in_a_path(storage, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert save(storage, dest_dir="~").path == tmp_path / OUT


def test_a_file_that_is_there_is_replaced_only_when_asked(storage, tmp_path):
    dest = tmp_path / OUT
    dest.write_bytes(b"theirs")
    numbered = [save(storage, data, str(tmp_path)).path for data in (b"one", b"two")]
    assert numbered == [tmp_path / "web-etc-2.tar", tmp_path / "web-etc-3.tar"]
    assert [path.read_bytes() for path in (dest, *numbered)] == [b"theirs", b"one", b"two"]
    first = save(storage, b"three", str(tmp_path), overwrite=True)
    second = save(storage, b"four", str(tmp_path), overwrite=True)
    assert first.path == second.path == dest and dest.read_bytes() == b"four"
    assert second.ref in refs(storage) and first.ref not in refs(storage)


def test_a_folder_is_not_replaced_even_when_asked(storage, tmp_path):
    (tmp_path / OUT).mkdir()
    assert save(storage, b"x", str(tmp_path), overwrite=True).path == tmp_path / "web-etc-2.tar"


def test_servers_saving_under_one_name_at_once_each_keep_their_own(tmp_path):
    def one(number):
        # A storage of its own for each, as each server has, over the same files.
        return save(Storage(tmp_path / "state", limit=1000, keep_seconds=HOUR), b"%d" % number, str(tmp_path / "out"))

    with ThreadPoolExecutor(8) as pool:
        saved = list(pool.map(one, range(24)))
    assert len({each.path for each in saved}) == 24
    assert [each.path.read_bytes() for each in saved] == [b"%d" % number for number in range(24)]
    assert len(list((tmp_path / "out").iterdir())) == 24


@pytest.mark.parametrize(
    ("path", "why"),
    [
        ("file", "file' is not a folder"),
        ("file/in", "file' is not a folder"),
        ("state", "own folder"),
    ],
)
def test_a_place_that_will_not_do_is_refused_before_anything_is_read(storage, tmp_path, path, why):
    save(storage)
    (tmp_path / "file").touch()
    dest = storage.root / "files" if path == "state" else tmp_path / path
    chunks = iter([b"x"])
    with pytest.raises(ToolInputError, match=why):
        storage.save_archive(chunks, ORIGIN, lambda handle: 1, str(dest), overwrite=True)
    assert next(chunks) == b"x"


@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (OSError("the socket closed"), RemoteFailureError),
        (requests.exceptions.ConnectionError("gone"), requests.exceptions.ConnectionError),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
def test_one_that_stops_arriving_leaves_nothing_and_loses_nothing(storage, tmp_path, kept, failure, raised):
    def stops():
        yield b"part"
        raise failure

    place = str(tmp_path) if kept else None
    if place:
        (tmp_path / OUT).write_bytes(b"theirs")
    with pytest.raises(raised):
        storage.save_archive(stops(), ORIGIN, lambda handle: 1, place, overwrite=True)
    assert files_in(storage) == [] and storage.all() == []
    assert not place or (tmp_path / OUT).read_bytes() == b"theirs"


def test_one_that_is_not_whole_is_not_saved(storage, tmp_path):
    def cut_short(handle):
        raise RemoteFailureError("it ends too soon")

    (tmp_path / OUT).write_bytes(b"theirs")
    with pytest.raises(RemoteFailureError):
        storage.save_archive(iter([b"x"]), ORIGIN, cut_short, str(tmp_path), overwrite=True)
    assert (tmp_path / OUT).read_bytes() == b"theirs"


def test_one_that_never_ends_is_stopped(storage, monkeypatch):
    monkeypatch.setattr(_storage, "MOST_SECONDS", -1)
    with pytest.raises(RemoteFailureError, match="stopped after"):
        save(storage)


@posix
@pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root can write anywhere")
def test_a_disk_that_cannot_be_written_to_says_so(storage, tmp_path):
    (tmp_path / "shut").mkdir(mode=0o500)
    with pytest.raises(CapabilityError, match="could not write to .*Permission denied"):
        save(storage, dest_dir=str(tmp_path / "shut"))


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
    (tmp_path / OUT).write_bytes(b"theirs")
    with pytest.raises(CapabilityError):
        save(storage, dest_dir=str(tmp_path), overwrite=True)
    assert (tmp_path / OUT).read_bytes() == b"theirs"


def test_a_temporary_one_is_compressed_and_reads_as_it_was(storage, tmp_path):
    data = b"level = debug\n" * 5000
    saved = save(storage, data)
    assert (saved.size, saved.files) == (len(data), len(data)) and saved.takes < 500
    assert zstd.decompress(saved.path.read_bytes()) == data
    with storage.opened(saved) as (handle, _):
        # What an HTTP request sending it goes by, which must not be the size of what is on the disk.
        assert requests.utils.super_len(handle) == len(data)
        assert handle.read() == data
        handle.seek(10)
        assert handle.read(4) == data[10:14]
    kept = save(storage, data, str(tmp_path))
    assert (kept.path.read_bytes(), kept.size, kept.takes) == (data, len(data), len(data))


# --- putting something outside it -------------------------------------------------------------------------


def test_what_is_put_elsewhere_is_there_whole_and_is_not_the_servers(storage, tmp_path):
    def make(called):
        into = called("app")
        assert into.parent.stat().st_mode & 0o077 == 0 or sys.platform == "win32"
        into.mkdir()
        (into / "a").write_text("x")
        return "told"

    # The folder is made, and so is what it is in.
    assert storage.place(str(tmp_path / "new" / "out"), make) == (tmp_path / "new" / "out" / "app", "told")
    assert (tmp_path / "new" / "out" / "app" / "a").read_text() == "x"
    assert storage.all() == [] and [path.name for path in (tmp_path / "new" / "out").iterdir()] == ["app"]


def test_what_is_put_elsewhere_never_replaces_anything(storage, tmp_path):
    (tmp_path / "a.d").mkdir()
    (tmp_path / "b.conf").write_text("theirs")
    folder, _ = storage.place(str(tmp_path), lambda called: called("a.d").mkdir())
    file, _ = storage.place(str(tmp_path), lambda called: called("b.conf").write_text("ours"))
    assert (folder, file) == (tmp_path / "a.d-2", tmp_path / "b-2.conf")
    # Nor what comes to be there meanwhile.
    late, _ = storage.place(
        str(tmp_path), lambda called: (called("c").write_text("ours"), (tmp_path / "c").write_text("theirs"))
    )
    assert (tmp_path / "c").read_text() == "theirs" and late == tmp_path / "c-2"


@pytest.mark.parametrize("there", [True, False])
def test_what_fails_part_way_leaves_nothing(storage, tmp_path, there):
    if there:
        (tmp_path / "out").mkdir()

    def fails(called):
        into = called("app")
        into.mkdir()
        (into / "a").write_text("x")
        raise ToolInputError("unsafe")

    with pytest.raises(ToolInputError, match="unsafe"):
        storage.place(str(tmp_path / "out" / "new"), fails)
    with pytest.raises(RemoteFailureError):
        storage.save_archive(iter(()), ORIGIN, _archives.count, str(tmp_path / "out" / "new"))
    assert [path.name for path in tmp_path.iterdir() if path.name != "state"] == ["out"] * there
    assert not (tmp_path / "out" / "new").exists()


def test_nothing_is_put_in_the_servers_own_folder(storage, tmp_path):
    save(storage)
    (tmp_path / "link").symlink_to(storage.root)
    for folder in (storage.root, storage.root / "files" / "out", tmp_path / "link"):
        with pytest.raises(ToolInputError, match="own folder"):
            storage.place(str(folder), lambda called: called("a").mkdir())


def _two(called):
    into = called(None)
    into.mkdir()
    for name in ("a", "b"):
        (into / name).mkdir()


def test_what_is_in_a_folder_can_be_put_in_one_that_is_new_or_empty(storage, tmp_path):
    (tmp_path / "empty").mkdir()
    before = (tmp_path / "empty").stat().st_ino
    # Another server's, which is not there yet as far as anybody else is to know.
    (tmp_path / "empty" / ".docker-mcp-server.abc123.partial").mkdir()
    for name in ("new", "empty"):
        assert storage.place(str(tmp_path / name), _two) == (tmp_path / name, None)
        assert {"a", "b"} <= {path.name for path in (tmp_path / name).iterdir()}
    # The same folder, which may be mounted or somebody's working directory.
    assert (tmp_path / "empty").stat().st_ino == before


def test_what_is_in_a_folder_is_not_mixed_with_what_is_there(storage, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "theirs").touch()
    with pytest.raises(ToolInputError, match="1 in it, such as 'theirs'"):
        storage.place(str(tmp_path / "out"), _two)

    def late(called):
        _two(called)
        (tmp_path / "late" / "theirs").touch()

    with pytest.raises(ToolInputError, match="'theirs'"):
        storage.place(str(tmp_path / "late"), late)
    for name in ("out", "late"):
        assert [path.name for path in (tmp_path / name).iterdir()] == ["theirs"]


def test_what_cannot_all_be_put_there_is_not_put_there_at_all(storage, tmp_path, monkeypatch):
    replace, put = os.replace, []

    def fails(source, target):
        put.append(target)
        if len(put) == 2:
            raise OSError(28, "No space left on device")
        replace(source, target)

    monkeypatch.setattr(_storage.os, "replace", fails)
    with pytest.raises(CapabilityError, match="No space left"):
        storage.place(str(tmp_path / "out"), _two)
    assert len(put) == 2 and not (tmp_path / "out").exists()


def test_a_name_no_file_can_have_is_replaced():
    # The first is how `tarfile` gives a byte that is no text.
    assert [_storage.file_name(name) for name in ("\udcff", "..", "", "a:1")] == ["_", "_", "_", "a_1"]


@pytest.mark.parametrize(
    ("inside", "name"),
    [
        ("/etc", "web-etc.tar"),
        ("/etc/nginx/", "web-nginx.tar"),
        ("/srv/app/.", "web-app.tar"),
        ("/etc/app.conf", "web-app.conf.tar"),
        (None, "web.tar"),
        ("/", "web.tar"),
        # From a container, and so to be trusted with nothing.
        ("/a/..\\..\\x:y\n*", "web-.._.._x_y__.tar"),
        ("/" + "\u00e9" * 300, "web-" + "\u00e9" * 98 + ".tar"),
    ],
)
def test_a_kept_archive_is_named_after_what_it_is_of(storage, tmp_path, inside, name):
    saved = storage.save_archive(iter([b"x"]), replace(ORIGIN, inside=inside), lambda handle: 1, str(tmp_path))
    assert saved.path == tmp_path / name and saved.path.exists()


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
    saved = save(storage, b"a" * 100, str(tmp_path))
    saved.path.write_bytes(b"b" * 100)
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved):
        pass


def test_a_kept_archive_changed_without_changing_its_times_is_refused(storage, tmp_path):
    saved = save(storage, b"a" * 100, str(tmp_path))
    was = saved.path.stat()
    saved.path.write_bytes(b"b" * 100)
    os.utime(saved.path, ns=(was.st_atime_ns, was.st_mtime_ns))
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved):
        pass


def test_a_kept_archive_only_touched_is_read_once_more_and_then_known(storage, tmp_path, monkeypatch):
    saved = save(storage, b"a" * 100, str(tmp_path))
    os.utime(saved.path, (1, 1))
    read = []
    digest = _storage._digest
    monkeypatch.setattr(_storage, "_digest", lambda handle: read.append(1) or digest(handle))
    for _ in range(2):
        with storage.opened(saved) as (handle, _):
            assert handle.read() == b"a" * 100
    assert read == [1]


@pytest.mark.parametrize("kept", [True, False])
def test_damage_that_changes_nothing_but_the_contents_is_found_before_they_are_passed_on(
    storage, tmp_path, monkeypatch, kept
):
    monkeypatch.setattr(_storage, "_identity", lambda found: "the same")
    saved = save(storage, bytes(range(256)) * 40, str(tmp_path) if kept else None)
    with storage.opened(saved, whole=True) as (handle, _):
        assert handle.read() == bytes(range(256)) * 40
    damaged = bytearray(saved.path.read_bytes())
    damaged[len(damaged) // 2] ^= 1
    saved.path.write_bytes(damaged)
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved, whole=True):
        pass


def test_a_fault_between_what_arrives_and_what_is_written_is_found(storage, monkeypatch):
    compressed = _storage._compressed
    monkeypatch.setattr(_storage, "_compressed", lambda chunks: compressed(c.replace(b"80", b"81") for c in chunks))
    saved = save(storage, b"port = 80")
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved, whole=True):
        pass


@posix
def test_a_pipe_put_in_its_place_is_refused_and_not_waited_for(storage, tmp_path):
    saved = save(storage, dest_dir=str(tmp_path))
    saved.path.unlink()
    os.mkfifo(saved.path)
    with pytest.raises(ToolInputError, match="has changed since"), storage.opened(saved):
        pass


def test_an_error_about_a_temporary_one_does_not_say_where_it_is(storage):
    changed, gone = save(storage), save(storage)
    changed.path.write_bytes(b"something else")
    gone.path.unlink()
    for stored in (changed, gone):
        with pytest.raises(ToolInputError, match=stored.ref) as caught, storage.opened(stored):
            pass
        assert str(storage.root) not in str(caught.value)


def test_a_kept_archive_that_has_gone_is_said_to_be(storage, tmp_path):
    saved = save(storage, dest_dir=str(tmp_path))
    assert storage.problem(saved) is None
    saved.path.write_bytes(b"shorter")
    assert "changed" in storage.problem(saved)
    saved.path.unlink()
    assert "not there" in storage.problem(saved)
    with pytest.raises(ToolInputError, match="cannot be read"), storage.opened(saved):
        pass
    storage.sweep()
    assert refs(storage) == set()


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


# --- the limit ----------------------------------------------------------------------------------------------


def test_the_least_recently_used_go_to_make_room(storage, clock):
    saved = []
    for _ in range(4):
        saved.append(save(storage, noise(230)))
        clock.now += 1
    with storage.opened(saved[0]):
        pass
    clock.now += 1
    new = save(storage, noise(400))
    assert new.made_room == (saved[1].ref, saved[2].ref)
    assert refs(storage) == {saved[0].ref, saved[3].ref, new.ref}
    assert files_in(storage) == sorted(f"{ref}.tar.zst" for ref in refs(storage))
    assert storage.used() <= storage.limit


def test_one_larger_than_the_limit_is_refused_as_soon_as_it_is(storage):
    other = save(storage)
    read = []

    def endless():
        while True:
            read.append(1)
            yield noise(1024 * 1024)

    with pytest.raises(ToolInputError, match="larger than the 1000 B"):
        storage.save_archive(endless(), ORIGIN, lambda handle: 1)
    assert len(read) == 1
    assert files_in(storage) == [other.path.name]


def test_a_kept_file_is_not_held_to_the_limit(storage, tmp_path):
    other = save(storage, noise(900))
    save(storage, noise(5000), str(tmp_path))
    assert other.ref in refs(storage)


def free(monkeypatch, *left):
    """Have the disk say how much is free, each time it is asked, the last for ever after."""
    left = list(left)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=left.pop(0) if left[1:] else left[0]))


GB = 1024**3


@pytest.mark.parametrize("most", [10 * GB, 40 * GB])
def test_the_limit_is_what_was_set_or_half_of_what_there_is_room_for(tmp_path, clock, monkeypatch, most):
    storage = Storage(tmp_path, limit=most, keep_seconds=HOUR, clock=clock)
    free(monkeypatch, 100 * GB)
    assert storage.limit == most
    free(monkeypatch, 6 * GB)
    assert storage.limit == 3 * GB
    # What is stored already does not make it smaller.
    saved = save(storage, noise(5000))
    assert storage.limit == 3 * GB + saved.takes // 2

    def unknown(path):
        raise OSError("not supported")

    monkeypatch.setattr(shutil, "disk_usage", unknown)
    assert storage.limit == most


def test_what_to_do_about_the_limit_depends_on_what_sets_it(storage, monkeypatch):
    with pytest.raises(ToolInputError, match="or have the user raise DOCKER_MCP_SERVER_FILES_LIMIT_GB"):
        save(storage, noise(5000))
    storage._limit = GB
    monkeypatch.setattr(_storage, "LEAVE_FREE", 0)
    free(monkeypatch, 1000)
    with pytest.raises(ToolInputError, match="than the 500 B .* or have the user free some of the disk"):
        save(storage, noise(5000))


@pytest.mark.parametrize("kept", [False, True])
def test_nothing_is_saved_that_would_fill_the_disk(storage, tmp_path, monkeypatch, kept):
    monkeypatch.setattr(_storage, "_LOOK_EVERY", 100)
    storage._limit = GB
    place = str(tmp_path) if kept else None
    free(monkeypatch, GB - 1)
    with pytest.raises(ToolInputError, match="less than the 1 GiB that is always left"):
        save(storage, dest_dir=place)
    # Or is found to as it is written.
    free(monkeypatch, 2 * GB, GB - 1)
    with pytest.raises(ToolInputError, match="always left"):
        storage.save_archive(iter([noise(400_000)] * 3), ORIGIN, lambda handle: 1, place)
    assert files_in(storage) == [] and not (tmp_path / OUT).exists()
    with pytest.raises(ToolInputError, match="always left"):
        _storage.refuse_to_fill(tmp_path, GB)


# --- deleting ------------------------------------------------------------------------------------------------


def test_a_temporary_one_can_be_deleted(storage):
    archive = save(storage)
    storage.delete(archive)
    assert files_in(storage) == [] and storage.all() == []


def test_a_kept_one_is_not_deleted(storage, tmp_path):
    saved = save(storage, dest_dir=str(tmp_path))
    with pytest.raises(ToolRefusalError, match="the user's to delete"):
        storage.delete(saved)
    assert saved.path.exists()


def test_they_make_way_when_something_else_fills_the_disk(storage, clock, monkeypatch):
    saved = []
    for _ in range(3):
        saved.append(save(storage, noise(230)))
        clock.now += 1
    storage.sweep()
    assert len(refs(storage)) == 3
    # Half of what there is room for is now less than two of them take.
    monkeypatch.setattr(_storage, "LEAVE_FREE", 0)
    free(monkeypatch, 0)
    assert storage.sweep() == (saved[0].ref, saved[1].ref)
    assert refs(storage) == {saved[2].ref} and files_in(storage) == [saved[2].path.name]


def test_what_a_save_clears_out_first_is_said_too(storage, clock, monkeypatch, tmp_path):
    first, second = save(storage, noise(230)), save(storage, noise(230))
    monkeypatch.setattr(_storage, "LEAVE_FREE", 0)
    free(monkeypatch, 0)
    assert save(storage, b"x", str(tmp_path / "out")).made_room == (first.ref,)
    assert refs(storage) >= {second.ref}


def test_what_is_not_the_servers_is_deleted_from_its_folder(storage, tmp_path):
    saved = save(storage)
    (tmp_path / "theirs").mkdir()
    (tmp_path / "theirs" / "kept").touch()
    (storage.root / "files" / "notes.txt").touch()
    (storage.root / "files" / "folder" / "in").mkdir(parents=True)
    (storage.root / "files" / "link").symlink_to(tmp_path / "theirs")
    # Another server may be saving these now.
    arriving = ["f00000000.tar.zst", ".f00000000.tar.zst.abc_123.partial"]
    for name in arriving:
        (storage.root / "files" / name).touch()
    storage.sweep()
    assert files_in(storage) == sorted([saved.path.name, *arriving])
    assert (tmp_path / "theirs" / "kept").exists()


def test_a_folder_that_was_somebody_elses_is_not_taken_over(storage):
    theirs = storage.root / "files" / "thesis.txt"
    theirs.parent.mkdir(parents=True)
    theirs.touch()
    with pytest.raises(CapabilityError, match="not this server's. Set DOCKER_MCP_SERVER_FILES_DIR"):
        save(storage)
    storage.sweep()
    assert theirs.exists()


def test_what_is_in_a_folder_that_the_servers_was_made_a_link_to_is_left_alone(storage, tmp_path):
    save(storage)
    theirs = tmp_path / "theirs"
    (storage.root / "files").rename(theirs)
    (storage.root / "files").symlink_to(theirs)
    (theirs / "thesis.txt").touch()
    storage.sweep()
    assert (theirs / "thesis.txt").exists()


def test_a_reference_goes_once_the_kept_file_it_is_to_has_gone(storage, tmp_path, clock):
    there, gone = (save(storage, dest_dir=str(tmp_path / name)) for name in ("there", "gone"))
    away = save(storage, dest_dir=str(tmp_path / "disk"))
    gone.path.unlink()
    (tmp_path / "disk").rename(tmp_path / "not mounted")
    storage.sweep()
    assert refs(storage) == {there.ref, away.ref}
    (tmp_path / "not mounted").rename(tmp_path / "disk")
    with storage.opened(away):
        pass
    (tmp_path / "disk").rename(tmp_path / "not mounted")
    clock.now += 31 * 24 * HOUR
    storage.sweep()
    assert refs(storage) == {there.ref}


# --- several servers, and ones that die ---------------------------------------------------------------------

_ANOTHER_SERVER = """
import os
import sys
from pathlib import Path
from docker_mcp.backend._storage import Origin, Storage

storage = Storage(Path(sys.argv[1]), limit=2000 if sys.argv[2] == "save" else 10**9, keep_seconds=3600)
origin = Origin("web", "/etc", "default", "")

def endless():
    yield os.urandom(1000000)
    print("saving", flush=True)
    sys.stdin.read()

if sys.argv[2] == "die":
    storage.save_archive(endless(), origin, lambda handle: 1)
for _ in range(40):
    data = os.urandom(300)
    archive = storage.save_archive(iter([data]), origin, lambda handle: 1)
    try:
        with storage.opened(archive) as (handle, stored):
            assert handle.read() == data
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
    storage = Storage(tmp_path, limit=2000, keep_seconds=HOUR)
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


def test_what_a_server_killed_part_way_left_goes_once_it_is_old(tmp_path, clock):
    server = _another_server(tmp_path, "die")
    assert server.stdout is not None and server.stdout.readline() == "saving\n"
    server.kill()
    server.communicate()
    storage = Storage(tmp_path, limit=2000, keep_seconds=HOUR, clock=clock)
    assert len(files_in(storage)) == 1 and storage.all() == []
    # It could be another server's that is still saving.
    storage.sweep()
    assert len(files_in(storage)) == 1
    clock.now += 2 * HOUR + 60
    storage.sweep()
    assert files_in(storage) == []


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
    chosen = _load(monkeypatch, DIR=str(tmp_path), LIMIT_GB="0.5", KEEP_HOURS="1.5")
    assert (chosen.base, chosen.limit, chosen.hours) == (tmp_path, 512 * 1024**2, 1.5)


def test_what_is_left_blank_is_the_default(monkeypatch):
    chosen = _load(monkeypatch, DIR="", LIMIT_GB=" ", KEEP_HOURS="")
    assert (chosen.limit, chosen.hours) == (10 * GB, 24.0)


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
    [(name, value) for name in ("LIMIT_GB", "KEEP_HOURS") for value in ("lots", "5g", "0", "-1", "nan", "inf")],
)
def test_a_setting_that_cannot_be_read_stops_the_server(monkeypatch, capsys, name, value):
    with pytest.raises(SystemExit):
        _load(monkeypatch, **{name: value})
    assert f"DOCKER_MCP_SERVER_FILES_{name} must be a number of " in capsys.readouterr().err


def test_the_index_holds_what_was_saved(storage):
    saved = save(storage, b"abc")
    on_disk = saved.path.read_bytes()
    connection = sqlite3.connect(storage.root / "index.sqlite3")
    [(digest, identity)] = connection.execute("SELECT sha256, identity FROM stored").fetchall()
    connection.close()
    # Of what arrived, before it was compressed.
    assert digest == hashlib.sha256(b"abc").hexdigest()
    assert json.loads(identity)[0] == saved.takes == len(on_disk)
