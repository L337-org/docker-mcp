"""What a client is shown of an archive this server saved, and the parameters every tool that takes or saves one has."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NotRequired, TypedDict, cast

from pydantic import Field

from docker_mcp._logs import shortened
from docker_mcp._output import Result, Rows
from docker_mcp._words import readable_size, written
from docker_mcp.backend._archives import MOST_TEXT, Member, Text
from docker_mcp.backend._archives import Expanded as Written
from docker_mcp.backend._storage import Stored, settings

# Said by every tool that can save one, since this parameter is where a client chooses.
DestDir = Annotated[
    str | None,
    Field(
        description="The folder to keep it in, on this server's machine.  Without this it is temporary: deleted "
        f"{settings().hours:g} hours after its last use, or sooner to make room"
    ),
]
# For what is not saved here but written for others.
Elsewhere = Annotated[
    str,
    Field(description="The folder to put it in, on this server's machine.  What is put there is the user's to delete"),
]
FileName = Annotated[str, Field(description="The `file` that a result gave, or the path of one that is kept")]
_DeletedForRoom = Annotated[list[str], Field(description="Temporary files deleted to make room")]


class StoredFile(TypedDict):  # noqa: DOC601,DOC603
    """An archive this server saved."""

    file: Annotated[str, Field(description="What to pass to other tools as `file`")]
    source: Annotated[str, Field(description="The container, and the path in it unless it is all of it")]
    path: NotRequired[Annotated[str, Field(description="On this server's machine, if it is kept")]]
    files: int
    size: str
    status: Annotated[str, Field(description="Whether it is kept or temporary, and anything wrong with it")]
    expires_at: NotRequired[str]


class Saved(Result, StoredFile):  # noqa: DOC601,DOC603
    """An archive just saved."""

    holds: NotRequired[Annotated[list[str], Field(description="What is at its top, a folder with `/` after it")]]
    deleted_for_room: NotRequired[_DeletedForRoom]
    note: NotRequired[str]


class ExpandedFrom(TypedDict):  # noqa: DOC601,DOC603
    """The archive that was expanded, where it is still stored."""

    file: str
    status: str
    expires_at: NotRequired[str]


class Expanded(Result):  # noqa: DOC601,DOC603
    """An archive's files, written where Docker or the user can have them."""

    path: Annotated[str, Field(description="Where they are, on this server's machine")]
    files: int
    size: str
    status: str
    written: NotRequired[Annotated[list[str], Field(description="The files, by their paths in `path`")]]
    archive: NotRequired[Annotated[ExpandedFrom, Field(description="Still stored; `extract` leaves none")]]
    left_out: NotRequired[Annotated[list[str], Field(description="Links to what is not in the archive, and devices")]]
    renamed: NotRequired[Annotated[list[str], Field(description="Names this disk takes for another's")]]
    deleted_for_room: NotRequired[_DeletedForRoom]
    note: NotRequired[str]


class Entry(TypedDict):  # noqa: DOC601,DOC603
    """One thing in an archive."""

    path: str
    size: NotRequired[str]
    type: NotRequired[Annotated[str, Field(description="Unless it is a file")]]
    mode: str
    owner: NotRequired[Annotated[str, Field(description="User and group IDs, unless both are 0")]]
    link: NotRequired[Annotated[str, Field(description="Where a link leads")]]


class FileText(Rows):  # noqa: DOC601,DOC603
    """The text of a file from a container."""

    path: Annotated[str, Field(description="Of the file read, once any link is followed")]
    size: str
    lines: NotRequired[Annotated[list[str], Field(description="Absent for a file that is not text")]]
    note: NotRequired[Annotated[str, Field(description="Why there is no text, or not all of it")]]


# The most of one line that is shown.  A file made by a program can be all one line, and a page holds little more.
_LINE_CHARS = 20_000
# The most that are given of what was written, left out or renamed.
_MOST_NAMED = 20


def expanded(path: Path, what: Written, stored: Stored | None = None, expires_at: float | None = None) -> Expanded:
    """What was expanded, as the action that has just done it shows it.

    Args:
        path: where its files are
        what: what was written
        stored: the archive, if it is still stored
        expires_at: when that goes unless it is used first, in seconds since 1970

    Returns:
        Expanded: the summary, not yet redacted
    """
    found = Expanded(
        path=str(path),
        files=what.files,
        size=readable_size(what.size),
        status="Kept.",
    )
    if stored:
        found["archive"] = cast(ExpandedFrom, {"file": stored.ref, **lifetime(stored, expires_at)})
    more = []
    for key, named in (("written", what.written), ("left_out", what.left_out), ("renamed", what.renamed)):
        if named:
            found[key] = named[:_MOST_NAMED]
        if len(named) > _MOST_NAMED:
            more.append(f"`{key}` has {_MOST_NAMED} of {len(named):,}.")
    if more:
        found["note"] = " ".join(more)
    return found


def lifetime(stored: Stored, expires_at: float | None, problem: str | None = None) -> dict[str, str]:
    """Whether a file is kept or temporary, and until when.

    Args:
        stored: the file
        expires_at: when it goes unless it is used first, in seconds since 1970
        problem: what is wrong with it

    Returns:
        dict: `status`, and `expires_at` for one that has a time to go
    """
    said = "Kept" if stored.kept else "Temporary"
    if problem:
        said += f", but {problem}"
    at = written(datetime.fromtimestamp(expires_at, UTC)) if expires_at else None
    return {"status": f"{said}."} | ({"expires_at": at} if at else {})


def saved(stored: Stored, expires_at: float | None) -> Saved:
    """A file as the action that has just saved it shows it.

    Args:
        stored: the file
        expires_at: when it goes unless it is used first, in seconds since 1970

    Returns:
        Saved: its summary, with what was deleted for it
    """
    found = Saved(**summary(stored, expires_at))
    if stored.made_room:
        found["deleted_for_room"] = list(stored.made_room)
    return found


def summary(stored: Stored, expires_at: float | None, problem: str | None = None) -> StoredFile:
    """A stored file as every tool shows it.

    Args:
        stored: the file
        expires_at: when it goes unless it is used first, in seconds since 1970
        problem: what is wrong with it

    Returns:
        StoredFile: the summary, not yet redacted
    """
    origin = stored.origin
    shown = StoredFile(
        file=stored.ref,
        source=origin.container if origin.inside is None else f"{origin.container}:{origin.inside}",
        files=stored.files,
        size=readable_size(stored.size),
        **lifetime(stored, expires_at, problem),
    )
    # Where a temporary one is is for this server alone.
    if stored.kept:
        shown["path"] = str(stored.path)
    return shown


def entries(found: list[Member]) -> list[Entry]:
    """What is in an archive or a folder, as every tool lists it.

    Args:
        found: each thing in it

    Returns:
        list: the entries, as redacted as what they are made from
    """
    listed = []
    for member in found:
        entry: dict[str, Any] = {"path": member.path, "mode": member.mode}
        if member.kind == "file":
            entry["size"] = readable_size(member.size)
        else:
            entry["type"] = member.kind
        if member.owner != "0:0":
            entry["owner"] = member.owner
        listed.append(entry | ({"link": member.link} if member.link else {}))
    return listed


def text(found: Text, lines: list[str], path: str) -> FileText:
    """A file's text, as every tool shows it.

    Args:
        found: what was read of it
        lines: its lines, redacted
        path: its path, redacted

    Returns:
        FileText: the text, or why there is none
    """
    shown = FileText(path=path, size=readable_size(found.size))
    if found.text is None:
        shown["note"] = "It is not text."
        return shown
    shown["lines"] = [shortened(line, _LINE_CHARS) for line in lines]
    if found.spare:
        shown["note"] = f"Only its first {readable_size(MOST_TEXT)} was read."
    return shown
