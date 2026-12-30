"""The `file` tool, which looks inside the files this server saved, and `file_write`, which expands or deletes them."""

from typing import Annotated, Any, NotRequired, TypedDict, cast

from pydantic import Field

from docker_mcp import _hosts
from docker_mcp._actions import Tool, action
from docker_mcp._logs import shortened
from docker_mcp._output import Result, Rows
from docker_mcp._words import readable_size
from docker_mcp.backend import files as backend
from docker_mcp.backend._storage import Stored
from docker_mcp.objects import files as model
from docker_mcp.objects.files import Elsewhere, Expanded, FileName, Saved, StoredFile
from docker_mcp.server import register

# The most of one line that is shown.  A file made by a program can be all one line, and a page holds little more.
_LINE_CHARS = 20_000

_Within = Annotated[str | None, Field(description="In the archive, or as the container has it")]


class StoredFileRow(StoredFile):  # noqa: DOC601,DOC603
    """A stored file in a list."""

    host: NotRequired[str]


class StoredFiles(Rows):  # noqa: DOC601,DOC603
    """The stored files."""

    files: Annotated[list[StoredFileRow], Field(description="The last used first")]
    temporary: Annotated[str, Field(description="How much space the temporary ones take, compressed, of how much")]


class Entry(TypedDict):  # noqa: DOC601,DOC603
    """One thing in an archive."""

    path: str
    size: NotRequired[str]
    type: NotRequired[Annotated[str, Field(description="Unless it is a file")]]
    mode: str
    owner: NotRequired[Annotated[str, Field(description="User and group IDs, unless both are 0")]]
    link: NotRequired[Annotated[str, Field(description="Where a link leads")]]


class Contents(Rows):  # noqa: DOC601,DOC603
    """What is in an archive."""

    file: str
    status: str
    expires_at: NotRequired[str]
    entries: list[Entry]


class Read(Rows):  # noqa: DOC601,DOC603
    """The text of a file in an archive."""

    file: str
    status: str
    expires_at: NotRequired[str]
    path: Annotated[str, Field(description="Of the file read, once any link is followed")]
    size: str
    lines: NotRequired[Annotated[list[str], Field(description="Absent for a file that is not text")]]
    note: NotRequired[Annotated[str, Field(description="Why there is no text, or not all of it")]]


class Deleted(Result):  # noqa: DOC601,DOC603
    """A temporary file that was deleted."""

    deleted: str
    freed: str


def _lifetime(stored: Stored) -> dict[str, Any]:
    return {"file": stored.ref, **model.lifetime(stored, backend.storage().expires_at(stored))}


@action(rows="files")
def _list() -> StoredFiles:  # noqa: DOC201
    """every archive that was saved, whichever session or server did."""
    kept = backend.storage()
    found = backend.file_list()
    rows = []
    for stored in found:
        row = backend.redacted(model.summary(stored, kept.expires_at(stored), kept.problem(stored)), stored.origin)
        rows.append(cast(StoredFileRow, {**row, **({"host": stored.origin.host} if _hosts.is_multi() else {})}))
    used = sum(stored.takes for stored in found if not stored.kept)
    return StoredFiles(files=rows, temporary=f"{readable_size(used)} of {readable_size(kept.limit)}")


@action(rows="entries")
def _contents(file: FileName, path: _Within = None) -> Contents:  # noqa: DOC101,DOC103,DOC201
    """what is in an archive, or in one folder of it: paths, sizes, permissions and links."""
    stored, found = backend.file_contents(file, path)
    entries = []
    for member in found:
        entry: dict[str, Any] = {"path": member.path, "mode": member.mode}
        if member.kind == "file":
            entry["size"] = readable_size(member.size)
        else:
            entry["type"] = member.kind
        if member.owner != "0:0":
            entry["owner"] = member.owner
        entries.append(entry | ({"link": member.link} if member.link else {}))
    return Contents(entries=backend.redacted(entries, stored.origin), **_lifetime(stored))


@action(rows="lines", text=True)
def _read(file: FileName, path: _Within = None) -> Read:  # noqa: DOC101,DOC103,DOC201
    """the text of one file in an archive.  `path` can be left out where it holds only one."""
    stored, found, lines = backend.file_read(file, path)
    result = Read(path=backend.redacted(found.path, stored.origin), size=readable_size(found.size), **_lifetime(stored))
    if found.text is None:
        return {**result, "note": "It is not text."}
    result["lines"] = [shortened(line, _LINE_CHARS) for line in lines]
    if found.spare:
        result["note"] = f"Only its first {readable_size(backend.MOST_TEXT)} was read."
    return result


register(
    Tool(
        name="file",
        title="Look inside saved files",
        about="Look inside the archives saved from containers.  It needs no container, as they are on this server's "
        "machine.",
        actions={"list": _list, "contents": _contents, "read": _read},
        target="file",
        to_change="To expand or delete one, use `file_write`.",
    )
)


# --- file_write ------------------------------------------------------------------------------------------


@action()
def _expand(  # noqa: DOC101,DOC103,DOC201
    file: FileName,
    dest_dir: Elsewhere,
    path: Annotated[str | None, Field(description="Only this file or folder in the archive")] = None,
) -> Expanded:
    """
    puts what is in an archive in the folder `dest_dir`, such as to mount or build from.  A download of `/etc/nginx`
    becomes `nginx` there.  Links lead to the same file there, or are left out if it is not in the archive.
    """
    stored, place, written = backend.file_expand(file, dest_dir, path)
    return backend.redacted(model.expanded(stored, backend.storage().expires_at(stored), place, written), stored.origin)


@action()
def _copy(  # noqa: DOC101,DOC103,DOC201
    file: FileName,
    dest_dir: Elsewhere,
    overwrite: Annotated[
        bool, Field(description="Replace a file of the same name, instead of adding a number")
    ] = False,
) -> Saved:
    """writes an archive itself in `dest_dir`, as a tar that is kept, such as before a temporary one expires."""
    kept = backend.file_copy(file, dest_dir, overwrite=overwrite)
    return backend.redacted(model.saved(kept, None), kept.origin)


@action()
def _delete(file: FileName) -> Deleted:  # noqa: DOC101,DOC103,DOC201
    """deletes a temporary file.  A kept one is the user's own."""
    stored = backend.file_delete(file)
    return Deleted(deleted=stored.ref, freed=readable_size(stored.takes))


register(
    Tool(
        name="file_write",
        title="Expand, copy or delete saved files",
        about="Put an archive saved from a container, or the files in it, where Docker or the user can have them, or "
        "delete a temporary one.  To look inside one, use `file`, which needs no expanding.",
        actions={"expand": _expand, "copy": _copy, "delete": _delete},
        target="file",
    )
)
