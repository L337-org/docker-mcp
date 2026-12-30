"""Looking inside an archive and expanding one, when nothing in it can be trusted."""

import errno
import gzip
import io
import os
import stat
import sys
import tarfile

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


links = pytest.mark.skipif(sys.platform == "win32", reason="making a symlink takes a privilege there")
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


@pytest.fixture
def names():
    """What each archive that was expanded was called."""
    return []


@pytest.fixture
def expand(tmp_path, names):
    """Expand an archive into a folder that is not there yet, and give what was written, by path, and what was said."""

    def made(archive, downloaded=None, path=None, most=1000, room=lambda size: None):
        into = tmp_path / "out" / "into"
        into.parent.mkdir(exist_ok=True)
        found = _archives.expand(archive, downloaded, lambda name: names.append(name) or into, most, room, path)
        return into, found

    return made


@pytest.fixture
def case(monkeypatch):
    """Have the disk ignore case, or not, whichever this one does."""
    return lambda ignored: monkeypatch.setattr(_archives, "_ignores_case", lambda folder: ignored)


def written(into):
    """Every path in a folder: a file's text, where a link leads, or None for a folder."""
    return {
        path.relative_to(into).as_posix(): os.readlink(path)
        if path.is_symlink()
        else None
        if path.is_dir()
        else path.read_text()
        for path in into.rglob("*")
    }


@links
def test_an_archive_is_expanded_with_links_that_lead_nowhere_else(expand):
    into, found = expand(tar(*NGINX), "/etc/nginx")
    assert written(into) == {
        "conf.d": None,
        "conf.d/default.conf": "listen 80;",
        "nginx.conf": "worker_processes 1;",
        "hard": "worker_processes 1;",
        "link": "nginx.conf",
        "conf": "conf.d",
        "loop": "loop",
    }
    assert found.left_out == ["modules -> /usr/lib/nginx/modules", "up -> ../../usr/share"]
    assert (found.size, found.files, found.renamed) == (29, 6, [])


@links
def test_the_links_of_a_whole_file_system_all_lead_where_they_did(expand):
    into, found = expand(tar(*WHOLE, ("etc/mtab", SYM, "/proc/mounts"), ("etc/sh", SYM, "/bin/sh")))
    assert found.left_out == []
    there = written(into)
    assert (there["bin"], there["etc/far"], there["etc/mtab"]) == ("usr/bin", "os-release", "../proc/mounts")
    assert there["etc/sh"] == "../bin/sh" and (into / "etc" / "sh").read_text() == "#!"


@links
@pytest.mark.parametrize("path", ["nginx/conf.d", "/etc/nginx/conf.d", "nginx/conf"])
def test_one_folder_of_it_can_be_expanded(expand, path):
    more = (
        ("nginx/conf.d/up", SYM, "../nginx.conf"),
        ("nginx/conf.d/abs", SYM, "/etc/nginx/conf.d/default.conf"),
        ("nginx/conf.d/hard", HARD, "nginx/nginx.conf"),
        ("nginx/conf.d/again", HARD, "nginx/nginx.conf"),
        ("nginx/conf.d/self", SYM, "."),
    )
    into, found = expand(tar(*NGINX, *more), "/etc/nginx", path)
    assert written(into) == {
        "default.conf": "listen 80;",
        "abs": "default.conf",
        "hard": "worker_processes 1;",
        "again": "worker_processes 1;",
        "self": ".",
    }
    # What it shared with is not there, so there is one more file, and not two.
    assert found.left_out == ["up -> ../nginx.conf"] and found.size == 10 + 19
    assert (into / "hard").stat().st_ino == (into / "again").stat().st_ino


def test_a_hard_link_leaves_the_file_it_shares_as_it_was(expand):
    archive = tar(("bin", *DIR), ("bin/perl", "#!"), ("bin/perl5", HARD, "bin/perl"))
    given = io.BytesIO()
    with tarfile.open(fileobj=archive) as plain, tarfile.open(fileobj=given, mode="w") as made:
        for entry in plain:
            data = plain.extractfile(entry) if entry.isreg() else None
            made.addfile(entry.replace(mode=0o755, mtime=1_700_000_000, deep=False), data)
    given.seek(0)
    into, _ = expand(given, "/usr/bin")
    found = [(into / name).stat() for name in ("perl", "perl5")]
    assert found[0].st_ino == found[1].st_ino
    assert (stat.S_IMODE(found[0].st_mode), found[0].st_mtime) == (0o755, 1_700_000_000)


def test_a_hard_link_the_disk_cannot_have_is_said_to_be_left_out(expand, monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(os, "link", unsupported)
    into, found = expand(tar(("bin", *DIR), ("bin/perl", "#!"), ("bin/perl5", HARD, "bin/perl")), "/usr/bin")
    assert written(into) == {"perl": "#!"}
    assert (found.files, found.written) == (1, ["perl"])
    assert found.left_out == ["perl5, the same file as perl, as this disk has no hard links"]


@pytest.mark.parametrize("path", ["nginx/nginx.conf", "nginx/link", "nginx/hard", "nginx.conf"])
def test_one_file_of_it_can_be_expanded(expand, path):
    into, found = expand(tar(*NGINX), "/etc/nginx", path)
    assert into.read_text() == "worker_processes 1;" and (found.files, found.size) == (1, 19)


@pytest.mark.parametrize(
    ("entries", "downloaded", "path", "name"),
    [
        (NGINX, "/etc/nginx", None, "nginx"),
        (NGINX, "/etc/nginx/", None, "nginx"),
        (NGINX, "/etc/nginx", "conf.d", "conf.d"),
        # What a link leads to is what is written, and `download` names it so too.
        (NGINX, "/etc/nginx", "nginx/link", "nginx.conf"),
        ((("app.conf", "x"),), "/etc/app.conf", None, "app.conf"),
        # What is in a folder was asked for and not the folder, whichever of the two paths says so.
        (((".", *DIR), ("a", "x")), "/srv/app/.", None, None),
        (((".", *DIR), ("a", "x")), "/srv/app/.", "/srv/app/.", None),
        (((".", *DIR), ("a", "x")), "/srv/app/.", "/srv/app", "app"),
        (NGINX, "/etc/nginx", "/etc/nginx/.", None),
        (NGINX, "/etc/nginx", "nginx/conf.d/.", None),
        (NGINX, "/etc/nginx", "nginx/nginx.conf/.", "nginx.conf"),
        (WHOLE, None, None, None),
        (WHOLE, "/", None, None),
        (WHOLE, None, "/", None),
        (WHOLE, None, "/etc", "etc"),
        # Not as Docker sends it, so none of it is taken for the folder that was asked for.
        ((*NGINX, ("other", "x")), "/etc/nginx", None, None),
    ],
)
def test_what_is_written_has_the_name_it_has_in_the_container(expand, names, entries, downloaded, path, name):
    into, _ = expand(tar(*entries), downloaded, path)
    assert names == [name] and into.exists()
    assert (into / "nginx").exists() == (("other", "x") in entries)


def test_a_part_that_is_not_there_or_is_no_file_is_refused(expand):
    archive = (*NGINX, ("nginx/p", tarfile.FIFOTYPE, ""))
    for path, why in {"nginx/none": "not in the archive", "nginx/modules": "is a link to", "nginx/p": "a pipe"}.items():
        with pytest.raises(ToolInputError, match=why):
            expand(tar(*archive), "/etc/nginx", path)


@pytest.mark.parametrize("name", ["../evil", "a/../../evil", ".."])
def test_a_name_that_leads_outside_is_refused(expand, tmp_path, name):
    with pytest.raises(ToolInputError, match="outside the folder, so nothing was expanded"):
        expand(tar(("first", "x"), (name, "x")))
    assert list((tmp_path / "out").iterdir()) == []


@links
def test_a_link_that_leads_outside_is_left_out(expand, tmp_path):
    entries = [("ok", "x"), ("a", SYM, "/etc/passwd"), ("b", SYM, "../../outside"), ("c", SYM, "..")]
    into, found = expand(tar(*[(f"d/{name}", *rest) for name, *rest in entries]), "/srv/d")
    assert written(into) == {"ok": "x"}
    assert found.left_out == ["a -> /etc/passwd", "b -> ../../outside", "c -> .."]


@links
def test_a_link_that_leads_outside_only_through_another_is_left_out(expand):
    # Each is in the folder by its name, and the second is not once the first is followed.
    entries = (("d/deep/er", *DIR), ("d/x", SYM, "deep/er"), ("d/y", SYM, "x/../../../../out"))
    into, found = expand(tar(*entries), "/srv/d")
    assert not any(path.is_symlink() and not path.resolve().is_relative_to(into) for path in into.rglob("*"))
    assert found.files == len([path for path in into.rglob("*") if path.is_symlink()])


@pytest.mark.parametrize("kind", [tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE])
def test_what_is_neither_a_file_nor_a_link_is_left_out(expand, kind):
    into, found = expand(tar(("ok", "x"), ("odd", kind, "")))
    assert written(into) == {"ok": "x"} and found.left_out[0].startswith("odd, a ")


@pytest.mark.parametrize("entry", [("a", SYM, ".."), ("a", "x")])
def test_a_file_in_what_is_not_a_folder_is_refused(expand, tmp_path, entry):
    for name in ("a/evil", "a/b/evil"):
        with pytest.raises(ToolInputError, match="is in 'a', which is not a folder"):
            expand(tar(entry, (name, "x")))
    assert [path.name for path in tmp_path.rglob("*")] == ["out"]


def test_a_name_from_the_root_stays_in_the_folder(expand):
    assert written(expand(tar(("/abs", "x")))[0]) == {"abs": "x"}


@pytest.mark.parametrize("entries", [[("a", HARD, "gone")], [("a", HARD, "b"), ("b", HARD, "a")]])
def test_a_hard_link_to_nothing_is_refused(expand, entries):
    with pytest.raises(ToolInputError, match="hard link to what is not in the archive"):
        expand(tar(*entries))


def test_one_too_large_or_with_too_many_files_is_refused_before_anything_is_written(expand, tmp_path, monkeypatch):
    two = (("a", "x" * 14), ("b", "x" * 14))
    with pytest.raises(ToolInputError, match="28 B, more than the 27 B"):
        expand(tar(*two), most=27)

    def full(size):
        raise ToolInputError(f"no room for {size}")

    with pytest.raises(ToolInputError, match="no room for 28"):
        expand(tar(*two), room=full)
    with pytest.raises(ToolInputError, match="no room for 14"):
        expand(tar(*two), path="a", room=full)
    monkeypatch.setattr(_archives, "MOST_FILES", 1)
    with pytest.raises(ToolRefusalError, match="more than 1 files"):
        expand(tar(*two))
    assert list((tmp_path / "out").iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_permissions_that_would_let_others_in_or_run_as_another_user_are_dropped(expand):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as out:
        for name, mode in {"b": 0o6777, "shut": 0}.items():
            info = tarfile.TarInfo(name)
            info.mode = mode
            out.addfile(info)
    raw.seek(0)
    into, _ = expand(raw)
    assert (into / "b").stat().st_mode & 0o7022 == 0 and (into / "shut").stat().st_mode & 0o600 == 0o600


def test_a_sparse_file_counts_as_the_size_it_expands_to(expand):
    # A few bytes in the archive, and a gigabyte on the disk of whoever trusts them.
    info = tarfile.TarInfo("GNUSparseFile.0/big")
    data = b"0\n".ljust(512, b"\0")  # a map of no data at all
    info.pax_headers = {
        "GNU.sparse.major": "1",
        "GNU.sparse.minor": "0",
        "GNU.sparse.name": "big",
        "GNU.sparse.realsize": str(1024**3),
    }
    info.size = len(data)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as out:
        out.addfile(info, io.BytesIO(data))
    raw.seek(0)
    with pytest.raises(ToolInputError, match="1 GiB, more than"):
        expand(raw, most=1024**2)


# --- names a disk takes for each other --------------------------------------------------------------------


def test_names_that_differ_only_by_case_are_kept_apart_on_a_disk_that_ignores_it(expand, case):
    case(True)
    entries = (("d", *DIR), ("d/README", "one"), ("d/readme", "two"), ("d/Readme", "three"))
    into, found = expand(tar(*entries), "/d")
    assert written(into) == {
        "README": "one",
        "readme.docker-mcp-server-2": "two",
        "Readme.docker-mcp-server-3": "three",
    }
    assert found.renamed == [
        "readme is readme.docker-mcp-server-2",
        "Readme is Readme.docker-mcp-server-3",
    ]


def test_names_are_left_alone_on_a_disk_that_does_not_ignore_case(expand, case, tmp_path):
    if _archives._ignores_case(tmp_path):
        pytest.skip("this disk ignores case")
    into, found = expand(tar(("README", "one"), ("readme", "two")))
    assert written(into) == {"README": "one", "readme": "two"} and found.renamed == []


@links
@pytest.mark.parametrize(
    "second",
    [("a", "same"), ("a", SYM, "A"), ("a", SYM, "/A"), ("a", HARD, "A")],
)
def test_of_two_that_are_the_same_one_is_written(expand, case, second):
    case(True)
    into, found = expand(tar(("A", "same"), second, ("to", SYM, "a"), ("hard", HARD, "a")))
    assert written(into).items() >= {"A": "same", "to": "A"}.items() and (into / "hard").read_text() == "same"
    assert len(written(into)) == 3
    assert found.renamed == ["a is the same as A, and only that was written"]


@links
def test_what_is_in_or_leads_to_something_renamed_is_there(expand, case):
    case(True)
    entries = (
        *(("Pod", *DIR), ("Pod/x", "1"), ("pod", *DIR), ("pod/x", "2"), ("pod/up", SYM, "../Pod/x")),
        *(("rel", SYM, "pod/x"), ("abs", SYM, "/pod/x"), ("gone", SYM, "pod/none"), ("hard", HARD, "pod/x")),
        ("deep/pod/y", "3"),
    )
    into, _ = expand(tar(*entries))
    found = {path: (into / path).read_text() for path in ("Pod/x", "rel", "abs", "hard", "deep/pod/y")}
    assert found == {"Pod/x": "1", "rel": "2", "abs": "2", "hard": "2", "deep/pod/y": "3"}
    assert (into / "pod.docker-mcp-server-2" / "up").read_text() == "1"
    assert os.readlink(into / "gone") == "pod.docker-mcp-server-2/none"


def test_a_name_that_is_already_what_another_would_be_given_is_kept_apart_too(expand, case):
    case(True)
    into, _ = expand(tar(("A", "1"), ("a", "2"), ("a.docker-mcp-server-2", "3")))
    assert sorted(path.read_text() for path in into.iterdir()) == ["1", "2", "3"]


def test_what_this_disk_does_is_found_out(tmp_path):
    (tmp_path / "Probe").touch()
    assert _archives._ignores_case(tmp_path) is (tmp_path / "pROBE").exists()
    assert [path.name for path in tmp_path.iterdir()] == ["Probe"]
