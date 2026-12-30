"""What a client is shown of a file this server saved, and the parameters every tool that takes or saves one has."""

from datetime import UTC, datetime
from typing import Annotated, NotRequired, TypedDict

from pydantic import Field

from docker_mcp._output import Result
from docker_mcp._words import readable_size, written
from docker_mcp.backend._storage import Stored, settings

# Said by every tool that can save one, since this parameter is where a client chooses.
DestPath = Annotated[
    str | None,
    Field(
        description="Where to keep it on this server's machine.  Without this it is temporary: deleted "
        f"{settings().hours:g} hours after its last use, or sooner to make room"
    ),
]
FileName = Annotated[str, Field(description="The `file` that a result gave, or the path of one that is kept")]


class StoredFile(TypedDict):  # noqa: DOC601,DOC603
    """A file this server saved."""

    file: Annotated[str, Field(description="What to pass to other tools as `file`")]
    kind: Annotated[str, Field(description="`archive` or `folder`")]
    source: Annotated[str, Field(description="The container, and the path in it unless it is all of it")]
    path: NotRequired[Annotated[str, Field(description="On this server's machine")]]
    files: int
    size: str
    status: Annotated[str, Field(description="Whether it is kept or temporary, and anything wrong with it")]
    expires_at: NotRequired[str]


class Saved(Result, StoredFile):  # noqa: DOC601,DOC603
    """A file just saved."""

    archive: NotRequired[Annotated[str, Field(description="The archive it was expanded from, as a temporary `file`")]]
    deleted_for_room: NotRequired[Annotated[list[str], Field(description="Temporary files deleted to make room")]]
    note: NotRequired[str]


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
    if not stored.kept and expires_at is None:
        said += f", and past its time, but {stored.held or 'not deleted yet'}"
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
        kind=stored.kind,
        source=origin.container if origin.inside is None else f"{origin.container}:{origin.inside}",
        files=stored.files,
        size=readable_size(stored.size),
        **lifetime(stored, expires_at, problem),
    )
    # A temporary archive is for this server's tools, but a folder is there to be mounted or built from.
    if stored.kept or stored.kind == "folder":
        shown["path"] = str(stored.path)
    return shown
