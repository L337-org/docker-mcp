"""The `file` tool, which looks inside the files this server saved, and `file_write`, which expands or deletes them."""

from typing import Annotated, Any, NotRequired, cast

from pydantic import Field

from docker_mcp import _hosts
from docker_mcp._actions import Tool, action
from docker_mcp._output import Result, Rows
from docker_mcp._words import readable_size
from docker_mcp.backend import files as backend
from docker_mcp.backend._storage import Stored
from docker_mcp.objects import files as model
from docker_mcp.objects.files import Elsewhere, Entry, Expanded, FileName, FileText, Saved, StoredFile
from docker_mcp.server import register

_Within = Annotated[str | None, Field(description="In the archive, or as the container has it")]


class StoredFileRow(StoredFile):  # noqa: DOC601,DOC603
    """A stored file in a list."""

    host: NotRequired[str]


class StoredFiles(Rows):  # noqa: DOC601,DOC603
    """The stored files."""

    files: Annotated[list[StoredFileRow], Field(description="The last used first")]
    temporary: Annotated[str, Field(description="How much space the temporary ones take, compressed, of how much")]


class Contents(Rows):  # noqa: DOC601,DOC603
    """What is in an archive."""

    file: str
    status: str
    expires_at: NotRequired[str]
    entries: list[Entry]


class Read(FileText):  # noqa: DOC601,DOC603
    """The text of a file in an archive."""

    file: str
    status: str
    expires_at: NotRequired[str]


class Deleted(Result):  # noqa: DOC601,DOC603
    """A temporary file that was deleted."""

    deleted: str
    freed: str
    temporary_left: Annotated[int, Field(description="How many other temporary files there are")]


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
    return Contents(entries=backend.redacted(model.entries(found), stored.origin), **_lifetime(stored))


@action(rows="lines", text=True)
def _read(file: FileName, path: _Within = None) -> Read:  # noqa: DOC101,DOC103,DOC201
    """the text of one file in an archive.  `path` can be left out where it holds only one."""
    stored, found, lines = backend.file_read(file, path)
    shown = model.text(found, lines, backend.redacted(found.path, stored.origin))
    return Read(**shown, **_lifetime(stored))


register(
    Tool(
        name="file",
        title="Look inside saved files",
        about="Look inside the archives saved from containers, on this server's machine.  For what is still in a "
        "container, use `container`, which saves nothing.",
        actions={"list": _list, "contents": _contents, "read": _read},
        target="file",
        to_change="To save one, use `download` of `container_write`, and to expand or delete one, `file_write`.",
    )
)


# --- file_write ------------------------------------------------------------------------------------------


@action()
def _expand(  # noqa: DOC101,DOC103,DOC201
    file: FileName,
    dest_dir: Elsewhere,
    path: Annotated[str | None, Field(description="Only this in the archive, as `download` takes it")] = None,
) -> Expanded:
    """
    puts what `contents` lists in the folder `dest_dir`, such as to mount or build from.  A download of `/etc/nginx`
    becomes `nginx` there; one of `/etc/nginx/.`, or a whole container, has no folder of its own, so needs a new or
    empty `dest_dir`.  Links lead to the same file there, or are left out if it is not in the archive.
    """
    stored, place, written = backend.file_expand(file, dest_dir, path)
    return backend.redacted(model.expanded(place, written, stored, backend.storage().expires_at(stored)), stored.origin)


@action()
def _keep(  # noqa: DOC101,DOC103,DOC201
    file: FileName,
    dest_dir: Elsewhere,
    overwrite: Annotated[
        bool, Field(description="Replace a file of the same name, instead of adding a number")
    ] = False,
) -> Saved:
    """moves a temporary archive itself to `dest_dir`, as a tar that never expires, with the same `file`."""
    kept = backend.file_keep(file, dest_dir, overwrite=overwrite)
    return backend.redacted(model.saved(kept, None), kept.origin)


@action()
def _delete(file: FileName) -> Deleted:  # noqa: DOC101,DOC103,DOC201
    """deletes a temporary file.  A kept one is the user's own."""
    stored = backend.file_delete(file)
    left = sum(not other.kept for other in backend.file_list())
    return Deleted(deleted=stored.ref, freed=readable_size(stored.takes), temporary_left=left)


register(
    Tool(
        name="file_write",
        title="Expand, keep or delete saved files",
        about="Put an archive saved from a container, or the files in it, where Docker or the user can have them, or "
        "delete a temporary one.  To look inside one, use `file`, which needs no expanding.",
        actions={"expand": _expand, "keep": _keep, "delete": _delete},
        target="file",
    )
)
