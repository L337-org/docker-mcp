"""Checking an upload, on a container that is a dictionary of tar entries, with what can go wrong put in it."""

import io
import tarfile
from unittest.mock import MagicMock

import docker.errors
import pytest

from docker_mcp.backend import _uploads
from docker_mcp.backend._uploads import Check, NotCheckedError
from tests.test_archives import DIR, HARD, SYM, tar

CONFIG = (
    ("config", *DIR),
    ("config/a.ini", "port = 80"),
    ("config/link", SYM, "a.ini"),
    ("config/same", HARD, "config/a.ini"),
)


class Container:
    """What a container has, by path, which `put_archive` adds to and `get_archive` reads."""

    def __init__(self, *there, **document):
        self.attrs, self.asked = document, []
        self.has: dict[str, tuple] = {"/srv": DIR, "/shm": DIR}
        self.has.update({name: tuple(rest) for name, *rest in there})

    def put_archive(self, path, archive):
        with tarfile.open(fileobj=archive, mode="r:") as sent:
            for member in sent:
                text = member.isreg() and sent.extractfile(member).read()  # pyright: ignore
                self.has[f"{path}/{member.name}".replace("/./", "/")] = (
                    (text,) if member.isreg() else (member.type, member.linkname)
                )

    def get_archive(self, path):
        self.asked.append(path)
        whole, path = path.endswith("/."), path.removesuffix("/.")
        if path not in self.has:
            raise docker.errors.NotFound("no such file", MagicMock(status_code=404))
        [kind, *link] = self.has[path]
        leads = link[0] if link and kind == SYM else ""
        above = path if whole else path.rpartition("/")[0]
        found = [
            (name.removeprefix(f"{above}/"), *rest)
            for name, rest in self.has.items()
            if f"{name}/".startswith(f"{path}/")
        ]
        return iter([tar(*found).getvalue()]), {"linkTarget": leads}


def upload(container, *entries, path="/srv", meanwhile=lambda has: None):
    archive = tar(*entries)
    check = Check(container, path, archive)
    assert archive.tell() == 0
    container.put_archive(path, archive)
    meanwhile(container.has)
    return check


def test_what_is_there_as_it_was_sent_is_said_to_be():
    check = upload(Container(), *CONFIG)
    assert (check.paths, check.replaced, check.differing()) == (["/srv/config"], [], [])


def test_what_is_replaced_is_told_from_what_is_beside_it():
    there = (("/srv/config", *DIR), ("/srv/config/a.ini", "port = 1"), ("/srv/config/theirs", "x"))
    check = upload(Container(*there), *CONFIG)
    assert check.replaced == ["/srv/config/a.ini"] and check.differing() == []


def test_a_link_that_a_folder_replaces_is_said_to_have_been():
    assert upload(Container(("/srv/config", SYM, "/etc")), *CONFIG).replaced == ["/srv/config"]


@pytest.mark.parametrize(
    ("name", "now"),
    [
        ("a.ini", ("port = 81",)),
        ("a.ini", None),
        ("link", (SYM, "/etc/passwd")),
        ("link", ("port = 80",)),
        ("a.ini", DIR),
    ],
)
def test_what_is_not_as_it_was_sent_is_named(name, now):
    def change(has):
        has.pop(f"/srv/config/{name}")
        if now:
            has[f"/srv/config/{name}"] = now

    assert f"/srv/config/{name}" in upload(Container(), *CONFIG, meanwhile=change).differing()


def test_many_things_side_by_side_are_read_back_at_once():
    container = Container(("/srv/7", "old"), ("/srv/theirs", "x"))
    check = upload(container, (".", *DIR), *((f"./{number}", str(number)) for number in range(30)))
    assert check.replaced == ["/srv/7"] and check.differing() == [] and len(check.paths) == 30
    assert container.asked == ["/srv", "/srv/.", "/srv/."]


def test_no_more_is_read_than_what_was_sent():
    container = Container(
        ("/srv/config", *DIR), ("/srv/config/a", "1"), *((f"/srv/config/z{n}", b"x" * 9000) for n in range(300))
    )
    read = []

    def counted(path, ask=container.get_archive):
        [whole], about = ask(path)
        return (read.append(1) or whole[at : at + 9000] for at in range(0, len(whole), 9000)), about

    container.get_archive = counted
    assert upload(container, ("config", *DIR), ("config/a", "2")).replaced == ["/srv/config/a"]
    assert len(read) < 10


# --- what cannot be told ----------------------------------------------------------------------------------------


def test_one_that_takes_too_long_is_said_not_to_be_checked(monkeypatch):
    monkeypatch.setattr(_uploads, "SECONDS", -1)
    check = upload(Container(), *CONFIG)
    assert check.replaced is None and check.paths == []
    with pytest.raises(NotCheckedError, match="would take more than"):
        check.differing()


def test_one_that_could_not_be_looked_for_in_time_is_not_looked_for_again(monkeypatch):
    container = Container(("/srv/config", *DIR), ("/srv/config/a.ini", "port = 1"))
    monkeypatch.setattr(Check, "_there", MagicMock(side_effect=NotCheckedError("that would take more than 10 seconds")))
    check = upload(container, *CONFIG)
    with pytest.raises(NotCheckedError, match="would take more than"):
        check.differing()
    assert check.replaced is None and check.paths == ["/srv/config"] and Check._there.call_count == 1  # pyright: ignore


@pytest.mark.parametrize("failure", [docker.errors.APIError("boom"), ConnectionError("gone")])
def test_a_failure_to_read_it_back_is_not_a_failed_upload(failure):
    container = Container()
    check = upload(container, *CONFIG)
    container.get_archive = MagicMock(side_effect=failure)
    with pytest.raises(NotCheckedError, match="reading it back failed"):
        check.differing()


def test_one_cut_short_on_its_way_back_is_not_said_to_differ():
    container = Container()
    check = upload(container, ("a", "x" * 5000))
    container.get_archive = lambda path: (iter([tar(("a", "x" * 5000)).getvalue()[:2000]]), {})
    with pytest.raises(NotCheckedError, match="could not be read"):
        check.differing()


def test_what_goes_through_a_link_is_not_said_to_be_missing():
    check = upload(Container(("/srv/lib", SYM, "/usr/lib")), ("lib/a", "x"))
    with pytest.raises(NotCheckedError, match="'/srv/lib' is a link"):
        check.differing()


# --- what the container cannot see ------------------------------------------------------------------------------

TMPFS = {"Type": "tmpfs", "Destination": "/srv/cache"}


@pytest.mark.parametrize(
    ("document", "path", "by"),
    [
        ({}, "/srv", None),
        ({}, "/dev/shm", "/dev"),
        ({}, "dev/shm/", "/dev"),
        ({}, "/devices", None),
        ({"HostConfig": {"Tmpfs": {"/run/": "size=1m"}}}, "/run/app", "/run"),
        ({"Mounts": [TMPFS]}, "/srv/cache/x", "/srv/cache"),
        ({"HostConfig": {"Mounts": [{"Type": "tmpfs", "Target": "/srv/cache"}]}}, "/srv/cache", "/srv/cache"),
        # What is mounted in it is seen, whatever is above that.
        ({"Mounts": [TMPFS, {"Type": "volume", "Destination": "/srv/cache/v"}]}, "/srv/cache/v/x", None),
        ({"Mounts": [{"Type": "bind", "Destination": "/dev"}]}, "/dev/x", None),
    ],
)
def test_what_is_in_memory_hides_what_docker_copies_there(document, path, by):
    assert _uploads.Mounts(document).hides(path) == by


def test_a_part_that_is_hidden_is_not_as_it_was_sent_though_it_reads_back_the_same():
    check = upload(Container(Mounts=[TMPFS]), ("cache", *DIR), ("cache/a", "x"), ("b", "x"))
    assert check.hidden_by is None and check.differing() == ["/srv/cache/a"]


def test_a_link_to_what_is_in_memory_is_hidden_too():
    container = Container(("/run", SYM, "/shm"), HostConfig={"Tmpfs": {"/shm": ""}})
    assert Check(container, "/run", io.BytesIO(tar(("a", "x")).getvalue())).hidden_by == "/shm"
