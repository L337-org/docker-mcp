"""Looking inside an archive and expanding one, when nothing in it can be trusted."""

import gzip
import io
import tarfile
from pathlib import Path

import pytest

from docker_mcp.backend import _archives
from docker_mcp.exceptions import RemoteFailureError, ToolInputError, ToolRefusalError


def tar(*entries: tuple) -> io.BytesIO:
    """An archive of (name, text) files, and of (name, type, link) for anything else."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, *rest in entries:
            info = tarfile.TarInfo(name)
            if len(rest) == 1:
                data = rest[0] if isinstance(rest[0], bytes) else rest[0].encode()
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                info.type, info.linkname = rest
                archive.addfile(info)
    buffer.seek(0)
    return buffer


DIR, SYM, HARD = (tarfile.DIRTYPE, ""), tarfile.SYMTYPE, tarfile.LNKTYPE

# As Docker sends `/etc/nginx`.
NGINX = (
    ("nginx", *DIR),
    ("nginx/conf.d", *DIR),
    ("nginx/conf.d/default.conf", "listen 80;"),
    ("nginx/nginx.conf", "worker_processes 1;"),
    ("nginx/link", SYM, "nginx.conf"),
    ("nginx/conf", SYM, "/etc/nginx/conf.d"),
    ("nginx/hard", HARD, "nginx/nginx.conf"),
    ("nginx/modules", SYM, "/usr/lib/nginx/modules"),
    ("nginx/up", SYM, "../../usr/share"),
    ("nginx/loop", SYM, "loop"),
)
# As Docker sends a whole file system.
WHOLE = (
    ("bin", SYM, "usr/bin"),
    ("etc", *DIR),
    ("etc/os-release", SYM, "../usr/lib/os-release"),
    ("usr", *DIR),
    ("usr/bin", *DIR),
    ("usr/bin/sh", "#!"),
    ("usr/lib", *DIR),
    ("usr/lib/os-release", "ID=alpine"),
    ("etc/far", SYM, "../../../../etc/os-release"),
)


# --- counting -----------------------------------------------------------------------------------------------


def test_files_are_counted_and_folders_are_not():
    assert _archives.count(tar(*NGINX)) == 8
    assert _archives.count(tar(("empty", *DIR))) == 0


def test_one_cut_short_anywhere_is_not_whole():
    whole = tar(("a", "x" * 600), ("b", "y" * 600)).getvalue()
    end = 2 * (512 + 1024)
    for cut in range(0, end + 512, 128):
        with pytest.raises(RemoteFailureError, match="not a whole tar archive"):
            _archives.count(io.BytesIO(whole[:cut]))
    assert _archives.count(io.BytesIO(whole[: end + 512])) == 2


@pytest.mark.parametrize("data", [b"", b"not a tar" * 200, gzip.compress(tar(("a", "b")).getvalue())])
def test_anything_else_is_not_an_archive(data):
    for look in (_archives.count, lambda archive: _archives.contents(archive, None)):
        with pytest.raises(RemoteFailureError, match="not a whole tar archive"):
            look(io.BytesIO(data))


# --- listing ------------------------------------------------------------------------------------------------


def paths(archive, downloaded, within=None):
    return [member.path for member in _archives.contents(archive, downloaded, within)]


def test_what_is_listed_says_what_each_is():
    found = {member.path: member for member in _archives.contents(tar(*NGINX, ("nginx/p", tarfile.FIFOTYPE, "")), "/x")}
    assert {path: member.kind for path, member in found.items()} == {
        "nginx": "folder",
        "nginx/conf.d": "folder",
        "nginx/conf.d/default.conf": "file",
        "nginx/nginx.conf": "file",
        "nginx/link": "symlink",
        "nginx/conf": "symlink",
        "nginx/hard": "hard link",
        "nginx/modules": "symlink",
        "nginx/up": "symlink",
        "nginx/loop": "symlink",
        "nginx/p": "pipe",
    }
    conf = found["nginx/nginx.conf"]
    assert (conf.size, conf.mode, conf.owner, conf.link) == (19, "rw-r--r--", "0:0", "")


@pytest.mark.parametrize("within", ["nginx/conf.d", "nginx/conf.d/", "/etc/nginx/conf.d", "conf.d"])
def test_one_folder_can_be_listed_by_its_path_in_the_archive_or_the_container(within):
    assert paths(tar(*NGINX), "/etc/nginx", within) == ["nginx/conf.d", "nginx/conf.d/default.conf"]


def test_a_folder_whose_name_starts_like_another_is_not_in_it():
    archive = tar(("a", *DIR), ("a/x", "1"), ("ab", *DIR), ("ab/y", "2"))
    assert paths(archive, None, "a") == ["a", "a/x"]


def test_the_names_docker_gives_the_contents_of_a_folder_or_a_whole_file_system_are_plain():
    assert paths(tar(("./", *DIR), ("./a", "x")), "/srv/.", "/srv/a") == ["a"]
    assert paths(tar(("/", *DIR), ("/etc", *DIR), ("/etc/a", "x")), "/", "/etc") == ["etc", "etc/a"]


def test_one_with_too_many_files_is_refused(monkeypatch):
    monkeypatch.setattr(_archives, "MOST_FILES", 3)
    with pytest.raises(ToolRefusalError, match="more than 3 files"):
        _archives.contents(tar(*NGINX), "/etc/nginx")


# --- reading ------------------------------------------------------------------------------------------------


def read(archive, downloaded, path=None):
    found = _archives.text(archive, downloaded, path)
    return found.path, found.text


@pytest.mark.parametrize(
    ("path", "found"),
    [
        ("nginx/nginx.conf", "nginx/nginx.conf"),
        ("/etc/nginx/nginx.conf", "nginx/nginx.conf"),
        ("nginx.conf", "nginx/nginx.conf"),
        ("nginx/link", "nginx/nginx.conf"),
        ("nginx/hard", "nginx/nginx.conf"),
        ("default.conf", "nginx/conf.d/default.conf"),
    ],
)
def test_a_file_is_read_by_any_name_it_has(path, found):
    assert read(tar(*NGINX), "/etc/nginx", path)[0] == found


def test_a_folder_the_archive_has_no_entry_for_is_still_one():
    archive = (("d/log", "x"), ("d/link", SYM, "../d/log"))
    assert read(tar(*archive), "/srv/.", "d/link") == read(tar(*archive), None, "d/log") == ("d/log", "x")


def test_links_lead_where_they_would_in_the_container():
    for path in ("/etc/os-release", "/etc/far"):
        assert read(tar(*WHOLE), None, path) == ("usr/lib/os-release", "ID=alpine")


@pytest.mark.parametrize("path", ["nginx/modules", "nginx/up", "nginx/loop"])
def test_a_link_to_what_is_not_in_the_archive_says_where_it_leads(path):
    with pytest.raises(ToolInputError, match="is a link to .* not in the archive"):
        _archives.text(tar(*NGINX), "/etc/nginx", path)


def test_a_folder_reached_by_a_link_is_a_folder():
    with pytest.raises(ToolInputError, match="is a folder"):
        _archives.text(tar(*NGINX), "/etc/nginx", "nginx/conf")


def test_hard_links_that_go_round_end():
    with pytest.raises(ToolInputError):
        _archives.text(tar(("a", HARD, "b"), ("b", HARD, "a")), "/srv/.", "a")


@pytest.mark.parametrize(
    ("path", "hint"),
    [
        ("nginx/nginx.cnf", "did you mean 'nginx/nginx.conf'"),
        ("/etc/apache/default.conf", "did you mean 'nginx/conf.d/default.conf'"),
        ("zzz", "given by `contents`"),
    ],
)
def test_a_file_that_is_not_there_is_refused_with_the_likeliest(path, hint):
    with pytest.raises(ToolInputError, match=hint):
        _archives.text(tar(*NGINX), "/etc/nginx", path)


def test_two_files_a_short_name_fits_are_both_named():
    with pytest.raises(ToolInputError, match="'a/x' or 'b/x'"):
        _archives.text(tar(("a/x", "1"), ("b/x", "2")), None, "x")


def test_the_only_file_needs_no_path():
    assert read(tar(("hosts", "127.0.0.1")), "/etc/hosts") == ("hosts", "127.0.0.1")
    with pytest.raises(ToolInputError, match="8 files"):
        _archives.text(tar(*NGINX), "/etc/nginx", None)


def test_what_is_not_text_is_said_not_to_be():
    found = _archives.text(tar(("a", b"\x7fELF\0\0")), "/a", None)
    assert (found.text, found.size) == (None, 6)
    with pytest.raises(ToolInputError, match="is a pipe"):
        _archives.text(tar(("p", tarfile.FIFOTYPE, ""), ("a", "x")), "/srv/.", "p")


def test_bytes_that_are_not_utf_8_are_replaced():
    assert read(tar(("a", b"caf\xe9")), "/a") == ("a", "caf\ufffd")


def test_no_more_than_the_limit_is_read_with_a_little_to_spare(monkeypatch):
    monkeypatch.setattr(_archives, "MOST_TEXT", 10)
    monkeypatch.setattr(_archives, "_SPARE", 4)
    found = _archives.text(tar(("a", "0123456789abcdefgh")), "/a", None)
    assert (found.text, found.spare, found.size) == ("0123456789abcd", 4, 18)
    assert _archives.text(tar(("a", "0123456789")), "/a", None).spare == 0


# --- expanding ----------------------------------------------------------------------------------------------

SAFE = [entry for entry in NGINX if entry[0] not in ("nginx/conf", "nginx/modules", "nginx/up", "nginx/loop")]


def test_an_archive_is_expanded(tmp_path):
    assert _archives.expand(tar(*SAFE), tmp_path, 1000) == (29, 4)
    assert (tmp_path / "nginx" / "conf.d" / "default.conf").read_text() == "listen 80;"
    assert (tmp_path / "nginx" / "link").read_text() == "worker_processes 1;"


@pytest.mark.parametrize(
    "entry",
    [
        ("../evil", "x"),
        ("a/../../evil", "x"),
        ("link", SYM, "/etc/passwd"),
        ("link", SYM, "../../outside"),
        ("link", HARD, "../outside"),
        ("link", HARD, "/etc/passwd"),
        ("device", tarfile.CHRTYPE, ""),
        ("device", tarfile.BLKTYPE, ""),
        ("pipe", tarfile.FIFOTYPE, ""),
    ],
)
def test_an_entry_that_is_not_safe_is_refused_by_name(tmp_path, entry):
    into = tmp_path / "into"
    into.mkdir()
    with pytest.raises(ToolInputError, match=f"{Path(entry[0]).name}.*not safe to expand"):
        _archives.expand(tar(("first", "x"), entry), into, 1000)
    assert [path.name for path in tmp_path.iterdir()] == ["into"]


def test_a_file_cannot_be_written_through_a_link_in_the_archive(tmp_path):
    into = tmp_path / "into"
    into.mkdir()
    with pytest.raises(ToolInputError, match="not safe to expand"):
        _archives.expand(tar(("a", SYM, ".."), ("a/evil", "x")), into, 1000)
    assert not (tmp_path / "evil").exists()


def test_a_name_from_the_root_stays_in_the_folder(tmp_path):
    _archives.expand(tar(("/abs", "x")), tmp_path, 1000)
    assert (tmp_path / "abs").read_text() == "x"


def test_a_hard_link_to_nothing_is_refused(tmp_path):
    with pytest.raises(ToolInputError, match="link in it is to nothing"):
        _archives.expand(tar(("a", HARD, "gone")), tmp_path, 1000)


def test_one_too_large_or_with_too_many_files_is_refused_before_anything_is_written(tmp_path, monkeypatch):
    with pytest.raises(ToolInputError, match="28 B, more than the 27 B"):
        _archives.expand(tar(("a", "x" * 14), ("b", "x" * 14)), tmp_path, 27)
    monkeypatch.setattr(_archives, "MOST_FILES", 1)
    with pytest.raises(ToolRefusalError, match="more than 1 files"):
        _archives.expand(tar(("a", "x"), ("b", "x")), tmp_path, 1000)
    assert list(tmp_path.iterdir()) == []


def test_permissions_that_would_let_others_in_or_run_as_another_user_are_dropped(tmp_path):
    archive = tar(("a", "x"))
    info = tarfile.TarInfo("b")
    info.mode = 0o6777
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as out:
        out.addfile(info)
    _archives.expand(archive, tmp_path, 1000)
    raw.seek(0)
    _archives.expand(raw, tmp_path, 1000)
    assert (tmp_path / "b").stat().st_mode & 0o7022 == 0


def test_two_names_the_disk_takes_for_one_are_refused(tmp_path):
    archive = tar(("README", "one"), ("readme", "two"))
    (tmp_path / "Probe").touch()
    ignores_case = (tmp_path / "pROBE").exists()
    into = tmp_path / "into"
    into.mkdir()
    if ignores_case:
        with pytest.raises(ToolInputError, match="'README' and 'readme' are one file"):
            _archives.expand(archive, into, 1000)
    else:
        assert _archives.expand(archive, into, 1000) == (6, 2)


def test_a_sparse_file_counts_as_the_size_it_expands_to(tmp_path):
    # A few bytes in the archive, and a gigabyte on the disk of whoever trusts them.
    info = tarfile.TarInfo("GNUSparseFile.0/big")
    data = b"0\n"  # a map of no data at all
    info.pax_headers = {
        "GNU.sparse.major": "1",
        "GNU.sparse.minor": "0",
        "GNU.sparse.name": "big",
        "GNU.sparse.realsize": str(1024**3),
    }
    data = data.ljust(512, b"\0")
    info.size = len(data)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as out:
        out.addfile(info, io.BytesIO(data))
    raw.seek(0)
    with pytest.raises(ToolInputError, match="1 GiB, more than"):
        _archives.expand(raw, tmp_path, 1024**2)
    assert list(tmp_path.iterdir()) == []


def test_files_that_cannot_be_written_or_run_again_can_still_be_deleted(tmp_path):
    import shutil

    shut = tarfile.TarInfo("shut")
    shut.type, shut.mode = tarfile.DIRTYPE, 0
    inside = tarfile.TarInfo("shut/a")
    inside.mode = 0
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as out:
        out.addfile(shut)
        out.addfile(inside)
    raw.seek(0)
    into = tmp_path / "into"
    into.mkdir()
    _archives.expand(raw, into, 1000)
    shutil.rmtree(into)
    assert not into.exists()
