"""Tools for containers.

Their lifecycle, and reaching inside a running one for logs, execution, stats and files.
"""

# library of mcp tools relating to container management

import contextlib
import math
import posixpath
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict, cast

import docker.errors
import requests.exceptions
import urllib3.exceptions
from docker.models.containers import Container
from docker.types import Mount
from docker.utils import convert_volume_binds, parse_bytes

from docker_mcp import _hosts
from docker_mcp._failures import ANTICIPATED, reason
from docker_mcp._jobs import Job
from docker_mcp._words import moment
from docker_mcp.backend import _uploads, files
from docker_mcp.backend._archives import Member, Text, TimeUpError, contents_arriving, is_contents, text_arriving
from docker_mcp.backend._labels import with_provenance
from docker_mcp.backend._log_lines import LogReading, Stream, arrived_lines, read_lines, to_ask_for
from docker_mcp.backend._record import Done, done_to, note, recorded
from docker_mcp.backend._results import hits
from docker_mcp.backend._storage import Stored
from docker_mcp.backend._utils import (
    MAX_PAYLOAD_BYTES,
    as_byte_chunks,
    close_stream_quietly,
    drop_none,
    join_bounded,
    pause,
)
from docker_mcp.backend.system import _event_time, _get_client, guard_not_self, system_events
from docker_mcp.exceptions import (
    CapabilityError,
    DockerMcpError,
    OperationCancelledError,
    RemoteFailureError,
    StateUnreadError,
    ToolInputError,
)
from docker_mcp.redaction import settings
from docker_mcp.redaction.wire import redact_arrival, refuse_markers

# --- reading containers -------------------------------------------------------------------------------
#
# Each gives what Docker said, redacted as it arrives and otherwise as it came.  What a client is shown of it is
# decided in `docker_mcp/objects/containers.py`.

# What `docker ps` counts as running, and so shows by default.
RUNNING = frozenset({"running", "paused", "restarting"})


def container_inspect(id_or_name: str, host: str | None = None) -> dict[str, Any]:
    """Read one container.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        dict: Docker's own document
    """
    return redact_arrival(_get_client(host).containers.get(id_or_name).attrs, host)


def container_list(filters: dict[str, Any] | None = None, host: str | None = None) -> list[dict[str, Any]]:
    """List containers, running or not.

    Args:
        filters: which ones, by the Engine's own filters; None for all
        host: the host label to target, or None for the default

    Returns:
        list: Docker's entry for each, newest first; it says less than an inspect does
    """
    # `since` and `before` belong in `filters` with the rest: docker-py also takes them as arguments and sends
    # them as query parameters, which the Engine no longer reads, so the whole list would come back.
    found = _get_client(host).containers.list(all=True, sparse=True, **drop_none(filters=filters))
    return redact_arrival([container.attrs for container in found], host)


def _read_bounded_container_logs(container: Any, what: str, **log_kwargs: Any) -> str:
    """Read a container's logs incrementally and return them decoded, capped at MAX_PAYLOAD_BYTES.

    `stream=True` with `follow=False` is what makes the cap effective: docker-py returns a
    generator that terminates at EOF, so `join_bounded` can abort part-way through. Passing
    `stream=False` instead would have docker-py buffer the whole payload before returning, so any
    cap applied afterwards would measure memory that had already been committed. Raises ToolInputError
    when the cap is hit, matching `service_logs`.

    Args:
        container: the container to read from
        what: what is being read, for the error message
        **log_kwargs: forwarded to ``container.logs``

    Returns:
        str: the decoded logs, capped at MAX_PAYLOAD_BYTES
    """
    # as_byte_chunks handles both shapes: docker-py returns a stream for stream=True today, and a
    # whole-payload return would be yielded as one chunk rather than iterated into digit soup.
    output = container.logs(stream=True, follow=False, **log_kwargs)
    # The cap here is fixed, so the caller cannot raise it; what they can do is ask for less.
    raw = join_bounded(
        as_byte_chunks(output),
        MAX_PAYLOAD_BYTES,
        what,
        remedy="Request fewer lines with `tail`, or narrow the window with `since`/`until`.",
    )
    return raw.decode("utf-8", errors="replace")


def container_logs(
    id_or_name: str,
    tail: int | None = None,
    since: str | float | None = None,
    until: str | float | None = None,
    stream: Stream | None = None,
    host: str | None = None,
) -> LogReading:
    """Read a container's log.

    Args:
        id_or_name: the container
        tail: how many lines from the end, or None for all
        since: only lines from this time on: a unix timestamp, a duration before now ("10m") or an RFC 3339 time
        until: only lines up to this time, in the same forms
        stream: only this stream, or None for both
        host: the host label to target, or None for the default

    Returns:
        LogReading: the lines, oldest first
    """
    begins = None if since is None else _event_time(since, "since")
    window = drop_none(
        # docker-py refuses a time at or before 1970, which here only means the start of the log.
        since=begins if begins is not None and begins > 0 else None,
        until=None if until is None else _event_time(until, "until"),
    )
    container = _get_client(host).containers.get(id_or_name)
    streams: tuple[Stream, ...] = (stream,) if stream else ("stdout", "stderr")
    texts: dict[Stream, str] = {
        each: _read_bounded_container_logs(
            container,
            f"logs of container {id_or_name}",
            stdout=each == "stdout",
            stderr=each == "stderr",
            timestamps=True,
            tail=to_ask_for(tail),
            **window,
        )
        for each in streams
    }
    return read_lines(texts, tail, host)


def container_stats(id_or_name: str, host: str | None = None) -> dict[str, Any] | None:
    """Sample what a container is using, which takes about a second.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        dict or None: Docker's sample, or None when the container is not running and so uses nothing
    """
    container = _get_client(host).containers.get(id_or_name)
    if (container.attrs.get("State") or {}).get("Status") not in ("running", "paused"):
        return None
    return redact_arrival(cast(dict, container.stats(stream=False)), host)


def container_top(id_or_name: str, ps_args: str | None = None, host: str | None = None) -> dict[str, Any]:
    """List the processes in a container, with the host's `ps`, so nothing is run inside it.

    Args:
        id_or_name: the container
        ps_args: arguments for `ps`, or None for the Engine's own
        host: the host label to target, or None for the default

    Returns:
        dict: the table `ps` printed, as `Titles` and `Processes`

    Raises:
        ToolInputError: the container is not running, so it has no processes
    """
    container = _get_client(host).containers.get(id_or_name)
    status = (container.attrs.get("State") or {}).get("Status")
    if status not in RUNNING:
        raise ToolInputError(
            f"container {id_or_name!r} is not running ({status}), so it has no processes.  Start it first."
        )
    return redact_arrival(cast(dict, container.top(ps_args=ps_args)), host)


class Difference(TypedDict):
    """What a container has changed in its own file system.

    Attributes:
        changes: the `Path` of each change and its `Kind`: 0 changed, 1 added, 2 deleted
        document: the container's inspect document
    """

    changes: list[dict[str, Any]]
    document: dict[str, Any]


def container_diff(id_or_name: str, host: str | None = None) -> Difference:
    """List what a container has changed in its own file system since it was created; no mount is part of it.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        Difference: the changes, and the container they are of
    """
    container = _get_client(host).containers.get(id_or_name)
    # docker-py's stubs type `Kind` as text or a number; the Engine sends the number.
    changes = cast(list[dict[str, Any]], container.diff() or [])
    return {"changes": redact_arrival(changes, host), "document": redact_arrival(container.attrs, host)}


# More than the Engine keeps, so the newest are never the ones cut off.
_EVENTS_READ = 1000
_EVENTS_SECONDS = 10.0


class Past(TypedDict):
    """What happened to a container, or to all of them.

    Attributes:
        events: Docker's document for each event, oldest first
        done: what this server did to it, by the clock those events have
        read_at: when that was read, by the same clock, or None when the daemon did not say
    """

    events: list[dict[str, Any]]
    done: list[Done]
    read_at: datetime | None


def container_past(full_id: str | None, since: str, events: list[str] | None = None, host: str | None = None) -> Past:
    """Read what the Engine remembers happening to a container; it keeps only its most recent events.

    Args:
        full_id: the container's whole ID, or None for every container on the host
        since: the earliest time to read from, RFC 3339
        events: only these events, or None for all
        host: the host label to target, or None for the default

    Returns:
        Past: the events, and which of what happened this server did
    """
    # The daemon's own clock, because it waits for `until` to pass, and a stream over SSH cannot be cut short.
    asked = time.time()
    now = _get_client(host).info().get("SystemTime")
    answered = time.time()
    found = system_events(
        since=since,
        until=now or time.time(),
        filters=drop_none(type="container", container=full_id, event=events),
        limit=_EVENTS_READ,
        timeout_seconds=_EVENTS_SECONDS,
        host=host,
    )
    theirs = moment(now)
    # Without that clock there is no telling which events are this server's doing, so none is said to be.
    done = done_to(full_id, theirs.timestamp() - (asked + answered) / 2) if theirs else []
    return {"events": redact_arrival(found, host), "done": done, "read_at": theirs}


# --- changing containers -----------------------------------------------------------------------------------
#
# Each does one thing to a container and gives Docker's documents from either side of it, redacted.  Which of
# them make up an action, and what a client is told, is decided in `docker_mcp/tools/containers.py`.


class Change(TypedDict):
    """A container before and after something was done to it.

    Attributes:
        before: Docker's document from just before
        after: the document from just after, or None when the container is gone, as one that removes itself is
            once it stops
    """

    before: dict[str, Any]
    after: dict[str, Any] | None


def _change(container: Container, host: str | None, action: str, act: Callable[[], Any]) -> Change:
    # Redacted before anything is done, so that failing to is not reported of something that was.
    before = redact_arrival(container.attrs, host)
    with recorded(cast(str, container.id), action):
        act()
    try:
        container.reload()
    except docker.errors.NotFound:
        # What was asked for was done, so this is an answer and not a failure.
        return {"before": before, "after": None}
    except ANTICIPATED as exc:
        raise StateUnreadError(
            f"it was done, but the state of {container.name!r} afterwards could not be read: {reason(exc)}"
        ) from exc
    return {"before": before, "after": redact_arrival(container.attrs, host)}


class _Through:
    # Something of docker-py's with a few of its attributes replaced, for one call and nobody else's.
    def __init__(self, target: Any, **replaced: Any) -> None:
        self.__dict__ |= replaced | {"_target": target}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def _hearing(client: Any, warnings: list[str]) -> Any:
    """The client's containers, whose `create` also notes what Docker warned of.

    docker-py's own `create` drops it, and with it that Docker ignored a setting.

    Args:
        client: docker-py's client
        warnings: where to add each warning

    Returns:
        Any: docker-py's `ContainerCollection`
    """

    def create_container(**options: Any) -> dict[str, Any]:
        answer = client.api.create_container(**options)
        warnings.extend(answer.get("Warnings") or [])
        return answer

    # docker-py makes a new one each time it is asked, so this one is not shared.
    containers = client.containers
    containers.client = _Through(client, api=_Through(client.api, create_container=create_container))
    return containers


class Created(TypedDict):
    """A container just made.

    Attributes:
        document: Docker's document for it
        warnings: what Docker warned of, such as a setting it ignored
    """

    document: dict[str, Any]
    warnings: list[str]


# docker-py refuses an option it does not have with a bare TypeError, which would pass for a fault here.
_NO_SUCH_OPTION = "`extra_kwargs` has an option docker-py does not: {}"


# A host's folder or file, and where in the container.  Not a Windows pipe, which starts with two slashes.
_FROM_THE_HOST = re.compile(
    r"(?P<source>/(?!/)[^:]*|[A-Za-z]:[\\/][^:]*):(?P<target>/[^:]*|[A-Za-z]:[\\/][^:]*)(?::(?P<how>[^:]*))?"
)
_PROPAGATIONS = {"private", "rprivate", "shared", "rshared", "slave", "rslave"}
_CONSISTENCIES = {"consistent", "cached", "delegated"}
_NOT_THERE = "bind source path does not exist"


def _as_mount(volume: str) -> Mount | None:
    """A host's folder as a mount, which Docker refuses if it is not there; as a volume it makes an empty one.

    Args:
        volume: it as `docker run --volume` takes it

    Returns:
        Mount or None: the mount, or None for what is not one or cannot be: only a volume can be relabelled for SELinux
    """
    if not (found := _FROM_THE_HOST.fullmatch(volume)):
        return None
    how = set(filter(None, (found["how"] or "").split(",")))
    propagation, consistency = how & _PROPAGATIONS, how & _CONSISTENCIES
    access = how - propagation - consistency
    if not access <= {"ro", "rw"} or max(map(len, (propagation, consistency, access))) > 1:
        return None
    return Mount(
        found["target"],
        found["source"],
        type="bind",
        read_only=access == {"ro"},
        propagation=next(iter(propagation), None),
        # One of `_CONSISTENCIES`, which the type checker cannot tell.
        consistency=cast(Any, next(iter(consistency), None)),
    )


def _mounting(options: dict[str, Any]) -> list[Mount]:
    """Turn the volumes among the options that are a host's folders into mounts.

    Args:
        options: docker-py's, which this changes

    Returns:
        list: those mounts
    """
    volumes = convert_volume_binds(options.pop("volumes", None) or [])
    made = {volume: _as_mount(volume) for volume in volumes}
    mounts = [mount for mount in made.values() if mount]
    if others := [volume for volume, mount in made.items() if not mount]:
        options["volumes"] = others
    if mounts:
        options["mounts"] = [*(options.get("mounts") or ()), *mounts]
    return mounts


def container_create(  # noqa: DOC503 - Docker's own error is raised again as it is
    image: str,
    command: str | list[str] | None = None,
    extra_kwargs: dict[str, Any] | None = None,
    created_by: str = "container_create",
    host: str | None = None,
) -> Created:
    """Create a container without starting it, pulling its image first if the host does not have it.

    Args:
        image: the image
        command: what to run in place of the image's own command; docker-py splits a string into words, with no shell
        extra_kwargs: any other argument of docker-py's `ContainerCollection.create`
        created_by: the operation its provenance label names
        host: the host label to target, or None for the default

    Returns:
        Created: it, and what Docker warned of

    Raises:
        ToolInputError: docker-py has no such option, or the host no such folder to mount
    """
    options = dict(extra_kwargs or {})
    mounts = _mounting(options)
    options |= drop_none(labels=with_provenance(options.get("labels"), created_by))
    client = _get_client(host)
    warnings: list[str] = []
    containers = _hearing(client, warnings)
    began = time.time()
    try:
        try:
            container = containers.create(image, command, **options)
        except docker.errors.ImageNotFound:
            client.images.pull(image, platform=options.get("platform"))
            began = time.time()
            container = containers.create(image, command, **options)
    except TypeError as exc:
        raise ToolInputError(_NO_SUCH_OPTION.format(exc)) from exc
    except docker.errors.APIError as exc:
        said = str(exc.explanation)
        if _NOT_THERE not in said:
            raise
        # Docker Desktop puts a folder of its own before the path.
        sources = [mount["Source"] for mount in mounts if said.endswith(mount["Source"])]
        source = max(sources, key=len, default=said.rpartition(": ")[2])
        raise ToolInputError(
            f"{source!r} is not there on the Docker host, so it cannot be mounted. Nothing was made. Correct the "
            "path, or make the folder first."
        ) from exc
    note(cast(str, container.id), "create", began)
    return {"document": redact_arrival(container.attrs, host), "warnings": redact_arrival(warnings, host)}


def container_start(id_or_name: str, host: str | None = None) -> Change:
    """Start a container; one already running is left as it is.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    return _change(container, host, "start", container.start)


def _grace(container: Container, seconds: int | None) -> int:
    # docker-py would have Docker wait 10 seconds in a restart whatever the container is set to, and would give up
    # on a stop that takes longer than that and its own timeout.
    if seconds is None:
        seconds = (container.attrs.get("Config") or {}).get("StopTimeout")
    return 10 if seconds is None else seconds


def container_stop(id_or_name: str, stop_timeout_seconds: int | None = None, host: str | None = None) -> Change:
    """Stop a container: its stop signal, then SIGKILL if it is still running after a time.

    Args:
        id_or_name: the container
        stop_timeout_seconds: how long to give it, or None for as long as it is set to have
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    return _change(container, host, "stop", lambda: container.stop(timeout=_grace(container, stop_timeout_seconds)))


def container_restart(id_or_name: str, stop_timeout_seconds: int | None = None, host: str | None = None) -> Change:
    """Stop a container, as `container_stop` does, and start it again.

    Args:
        id_or_name: the container
        stop_timeout_seconds: how long to give it to stop, or None for as long as it is set to have
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    return _change(
        container, host, "restart", lambda: container.restart(timeout=_grace(container, stop_timeout_seconds))
    )


def container_kill(id_or_name: str, signal: str | None = None, host: str | None = None) -> Change:
    """Send a signal to a running container.

    Args:
        id_or_name: the container
        signal: its name or number, or None for SIGKILL
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    return _change(container, host, "kill", lambda: container.kill(signal=signal))


def container_pause(id_or_name: str, host: str | None = None) -> Change:
    """Freeze every process in a container.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    return _change(container, host, "pause", container.pause)


def container_unpause(id_or_name: str, host: str | None = None) -> Change:
    """Let the processes in a paused container go on.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    return _change(container, host, "unpause", container.unpause)


def container_rename(id_or_name: str, name: str, host: str | None = None) -> Change:
    """Give a container another name.

    Args:
        id_or_name: the container
        name: the new name
        host: the host label to target, or None for the default

    Returns:
        Change: it before and after
    """
    container = _get_client(host).containers.get(id_or_name)
    return _change(container, host, "rename", lambda: container.rename(name))


class Update(Change):
    """What changing a container's limits did.

    Attributes:
        kept_swap: the bytes of swap it kept by having its limit of both raised with the one of memory, absent when
            that was not done
        warnings: what Docker warned of, such as a setting it ignored; absent when nothing
    """

    kept_swap: NotRequired[int]
    warnings: NotRequired[list[str]]


def _swap_to_keep(updates: dict[str, Any], has: dict[str, Any]) -> int | None:
    # Docker limits memory and swap together, and refuses to raise the memory above that.  Below it the swap would
    # shrink by as much as the memory grew, which nobody asked for either.
    memory, both = has.get("Memory") or 0, has.get("MemorySwap") or 0
    if not updates.get("mem_limit") or "memswap_limit" in updates or not 0 < memory <= both:
        return None
    return both - memory if parse_bytes(updates["mem_limit"]) > memory else None


def container_update(id_or_name: str, updates: dict[str, Any], host: str | None = None) -> Update:
    """Change a container's limits or restart policy, without recreating it.

    Args:
        id_or_name: the container
        updates: the arguments of docker-py's `Container.update`; a higher `mem_limit` without a `memswap_limit`
            keeps the swap the container has
        host: the host label to target, or None for the default

    Returns:
        Update: it before and after, and the swap it was made to keep

    Raises:
        ToolInputError: docker-py has no such option
    """
    container = _get_client(host).containers.get(id_or_name)
    swap = _swap_to_keep(updates, container.attrs.get("HostConfig") or {})
    if swap is not None:
        updates = updates | {"memswap_limit": parse_bytes(updates["mem_limit"]) + swap}
    warnings: list[str] = []

    def update() -> None:
        warnings.extend((container.update(**updates) or {}).get("Warnings") or [])

    try:
        change = _change(container, host, "update", update)
    except TypeError as exc:
        raise ToolInputError(_NO_SUCH_OPTION.format(exc)) from exc
    done = Update(**change)
    if swap is not None:
        done["kept_swap"] = swap
    if warnings:
        done["warnings"] = redact_arrival(warnings, host)
    return done


def container_remove(
    id_or_name: str, anonymous_volumes: bool = False, force: bool = False, host: str | None = None
) -> dict[str, Any]:
    """Remove a container.

    Args:
        id_or_name: the container
        anonymous_volumes: remove the volumes nobody named with it
        force: kill it first if it is running, which Docker otherwise refuses
        host: the host label to target, or None for the default

    Returns:
        dict: Docker's document for it from just before
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    before = redact_arrival(container.attrs, host)
    container.remove(v=anonymous_volumes, force=force)
    return before


def volumes_left(names: list[str], host: str | None = None) -> list[str]:
    """Which volumes there still are.

    Args:
        names: the volumes
        host: the host label to target, or None for the default

    Returns:
        list: the names of those not removed
    """
    left: list[str] = []
    for name in names:
        with contextlib.suppress(docker.errors.NotFound):
            _get_client(host).volumes.get(name)
            left.append(name)
    return left


def container_commit(
    id_or_name: str,
    repository: str | None = None,
    tag: str | None = None,
    message: str | None = None,
    author: str | None = None,
    changes: list[str] | None = None,
    pause: bool = True,
    host: str | None = None,
) -> dict[str, Any]:
    """Make an image of a container as it is now, without what is in its volumes.

    Args:
        id_or_name: the container
        repository: the image's name, or None for an image without one
        tag: its tag, or None for "latest"
        message: a message to keep in the image
        author: an author to keep in the image
        changes: Dockerfile instructions to apply to it
        pause: pause the container meanwhile, so that its files are not half written
        host: the host label to target, or None for the default

    Returns:
        dict: Docker's document for the image
    """
    container = _get_client(host).containers.get(id_or_name)
    with recorded(cast(str, container.id), "commit"):
        image = container.commit(
            repository=repository, tag=tag, message=message, author=author, changes=changes, pause=pause
        )
    return redact_arrival(image.attrs, host)


def container_wait(id_or_name: str, stop: threading.Event, host: str | None = None) -> None:
    """Wait for a container to stop, however long that takes.

    Args:
        id_or_name: the container
        stop: set to end the wait early, which then raises `OperationCancelledError`
        host: the host label to target, or None for the default
    """
    _wait_container(id_or_name, "not-running", math.inf, poll_interval=1.0, host=host, stop=stop)


# What Docker's own prune takes: a container in any other state is running, or already being removed.
_PRUNABLE = ("created", "exited", "dead")


class Prunable(TypedDict):
    """The stopped containers there were at one moment.

    Attributes:
        read_at: the host's own time just before they were read, or None if it did not say
        containers: Docker's list entry for each, with `SizeRw`, the bytes it has written, where there are any
        not_stopped: Docker's list entry for each other that was chosen; empty where none were, or only by state
    """

    read_at: str | None
    containers: list[dict[str, Any]]
    not_stopped: list[dict[str, Any]]


def container_prunable(
    filters: dict[str, list[Any]] | None = None, until: str | float | None = None, host: str | None = None
) -> Prunable:
    """The stopped containers a prune would remove, with their sizes.

    Docker's prune does not say beforehand what it will remove, and has fewer filters than its list.

    Args:
        filters: which ones, by the Engine's filters for a list, and its prune's own `label!` for those without a label
        until: only those created before this: a unix timestamp, a duration before now ("10m") or an RFC 3339 time
        host: the host label to target, or None for the default

    Returns:
        Prunable: them, and when they were read
    """
    client = _get_client(host)
    read_at = client.info().get("SystemTime")
    chosen = dict(filters or {})
    unwanted = [label.partition("=") for label in chosen.pop("label!", [])]
    states = [state for state in _PRUNABLE if state in chosen.get("status", _PRUNABLE)]
    if not states:
        return {"read_at": read_at, "containers": [], "not_stopped": []}
    before = None if until is None else _event_time(until, "until")
    # The low-level call, because the high-level one cannot ask for sizes.
    found = client.api.containers(all=True, size=True, filters=chosen | {"status": states})

    def wanted(entry: dict[str, Any]) -> bool:
        labels = entry.get("Labels") or {}
        if any(key in labels and (not equals or labels[key] == value) for key, equals, value in unwanted):
            return False
        return before is None or entry["Created"] < before

    stopped = [entry for entry in found if wanted(entry)]
    others: list[dict[str, Any]] = []
    if chosen and not chosen.keys() & {"status", "exited"}:
        running = client.api.containers(all=True, filters=chosen | {"status": sorted(RUNNING)})
        # Read after, so one may have stopped since, or been started.
        ids = {entry["Id"] for entry in found}
        others = [each for each in running if each["Id"] not in ids and each.get("State") in RUNNING and wanted(each)]
    return {
        "read_at": read_at,
        "containers": redact_arrival(stopped, host),
        "not_stopped": redact_arrival(others, host),
    }


class Execution(LogReading):
    """What a command run in a container wrote, and how it ended.

    Attributes:
        id: the container's whole ID
        name: the container's name
        exit_code: its exit code, or None when the container was removed while it ran
        cut: which of its output is missing, or None when all of it is there
    """

    id: str
    name: str
    exit_code: int | None
    cut: str | None


# What a command and everything it starts inherit, so that they can be found in the container again.  Docker cannot
# stop one, and the process ID it gives is the host's, which means nothing in the container.
JOB_VARIABLE = "DOCKER_MCP_SERVER_JOB"
# Every process with the mark, given as `$1`, except those of this script, which has it only as an argument.  They are
# signalled in one call: one at a time, a shell would go on to its next command when the first had gone.  Prints them.
_SIGNAL_MARKED = """
found=
for each in /proc/[0-9]*; do
  if tr '\\0' '\\n' < "$each/environ" 2>/dev/null | grep -qxF "$1"; then found="$found ${each#/proc/}"; fi
done 2>/dev/null
[ -z "$found" ] && exit 0
[ -n "$2" ] && kill "-$2" $found 2>/dev/null
echo "$found"
"""
# As `docker stop` gives a container.
_STOP_SECONDS = 10.0
# How often to look at a command that has written nothing, as a connection can be lost without a sign.
_LOOK_SECONDS = 10.0
# How long the last of its output may take to come once a command has ended.
_LAST_OUTPUT_SECONDS = 5.0


class _Reader:
    """Reads what a command writes, in a thread of its own, so that no transport can hold up whoever waits for it."""

    def __init__(self, stream: Iterable[Any], *, tty: bool, name: str) -> None:
        """Begin reading.

        Args:
            stream: pairs of stdout and stderr, as docker-py gives them with `demux`
            tty: it has a terminal, so nothing comes from stderr
            name: what to call the thread
        """
        self._stream = stream
        self._names: tuple[Stream, Stream] = ("stdout", "stderr")
        self._chunks: list[tuple[Stream, bytes]] = []
        # Each stream has its own cap, so one that floods stdout cannot crowd out the stderr that says why it failed.
        self._room = dict.fromkeys(self._names, MAX_PAYLOAD_BYTES)
        self._lock = threading.Lock()
        self._abandoned = False
        self.cut = False
        # It ended before the command did, which Docker never has it do.
        self.lost = False
        self.error: Exception | None = None
        self._thread = threading.Thread(target=self._read, name=name, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        try:
            for pair in self._stream:
                with self._lock:
                    # On ssh:// the stream cannot be closed, so without this one nobody waits for would be read on.
                    if self._abandoned:
                        return
                    for name, data in zip(self._names, pair, strict=True):
                        # What does not fit is read and dropped, as a command nobody reads from stops in its tracks.
                        if data and self._room[name]:
                            self._chunks.append((name, data[: self._room[name]]))
                        self.cut = self.cut or len(data or b"") > self._room[name]
                        self._room[name] -= min(len(data or b""), self._room[name])
        except Exception as exc:  # noqa: BLE001 - for whoever waits, unless closing the stream caused it
            self.error = exc

    def ended(self, seconds: float) -> bool:
        """Wait for the end of the output.

        Args:
            seconds: how long

        Returns:
            bool: whether it has ended
        """
        self._thread.join(seconds)
        return not self._thread.is_alive()

    def leave(self) -> None:
        """Stop reading, whatever is still to come."""
        with self._lock:
            self._abandoned = True
        close_stream_quietly(self._stream)

    def output(self) -> list[tuple[Stream, bytes]]:
        """What has been read so far.

        Returns:
            list: each piece with its stream, in the order they came
        """
        with self._lock:
            return list(self._chunks)


def _written_so_far(reader: _Reader, most: int, host: str | None) -> list[str]:
    # Only what is sure to be whole, as part of a credential would not be recognised as one: no line without its end,
    # and nothing from the start of a key on that has not ended yet.
    pieces: dict[Stream, bytes] = {}
    for stream, data in reader.output():
        pieces[stream] = pieces.get(stream, b"") + data
    whole: list[tuple[Stream, bytes]] = []
    for stream, data in pieces.items():
        data = data[: data.rfind(b"\n") + 1]
        begins = data.rfind(b"-----BEGIN")
        if begins >= 0 and b"-----END" not in data[begins:]:
            data = data[:begins]
        whole.append((stream, data))
    lines = arrived_lines(whole, host)["lines"]
    return [line["text"] for line in lines[-most:]]


def container_exec(
    id_or_name: str,
    command: str | list[str],
    user: str | None = None,
    environment: dict[str, str] | list[str] | None = None,
    working_dir: str | None = None,
    privileged: bool = False,
    tty: bool = False,
    job: Job | None = None,
    host: str | None = None,
) -> Execution:
    """Run a command in a running container, and wait for it to end, however long that takes.

    Args:
        id_or_name: the container
        command: the command; docker-py splits a string into words, with no shell
        user: who to run it as, or None for the container's own user
        environment: variables to add
        working_dir: where to run it, or None for the container's own
        privileged: give it extended privileges
        tty: give it a terminal, which puts all its output in stdout
        job: the operation it is part of, by which it can be cancelled and followed
        host: the host label to target, or None for the default

    Returns:
        Execution: its output, in the order it arrived, and its exit code

    Raises:
        OperationCancelledError: it was cancelled, and has been stopped
        StateUnreadError: it was started, but cannot be followed any more
    """
    client = _get_client(host)
    container = client.containers.get(id_or_name)
    full_id = cast(str, container.id)
    if job is None:
        job = Job("", "", "")
    name = redact_arrival(container.name or "", host)
    mark = f"{JOB_VARIABLE}={job.ref}"
    given = [f"{key}={value}" for key, value in environment.items()] if isinstance(environment, dict) else environment
    # Not Container.exec_run: it has no timeout, and its non-blocking mode discards the exec id and returns
    # neither output nor exit code. The documented APIClient calls give a stream this can leave.
    exec_id = client.api.exec_create(
        full_id,
        command,
        tty=tty,
        privileged=privileged,
        user=user or "",
        environment=[*(given or []), *([mark] if job.ref else [])] or None,
        workdir=working_dir,
    )["Id"]
    if job.stopping.is_set():
        raise OperationCancelledError("the command was not started.")
    # With `stream` and `demux`, exec_start returns a CancellableStream of (stdout, stderr) pairs.
    stream = cast(Iterable[Any], client.api.exec_start(exec_id, tty=tty, stream=True, demux=True))
    reader = _Reader(stream, tty=tty, name=f"container_exec {exec_id[:12]}")
    job.follow(lambda: _written_so_far(reader, 200, host))

    def stop_it() -> DockerMcpError | None:
        return _stop_marked(client, full_id, mark, user or "", privileged)

    lost = None
    try:
        exit_code, cancelled = _to_the_end(client, exec_id, reader, job, stop_it)
        # Before it is left, as closing the stream can be an error too.
        lost = reader.error
    except ANTICIPATED as exc:
        raise StateUnreadError(
            f"the command was started in {name!r}, but following it failed: {reason(exc)} It may still be running."
        ) from exc
    finally:
        reader.leave()
    reading = arrived_lines(reader.output(), host)
    if cancelled:
        texts = [line["text"] for line in reading["lines"]]
        raise OperationCancelledError(f"the command and all it started in {name!r} were stopped.", texts)
    cut = f"anything after the first {MAX_PAYLOAD_BYTES // 1024**2} MiB" if reader.cut else None
    if reader.lost:
        cut = "anything after the connection to Docker was lost"
    if lost is not None:
        cut = f"anything after reading it failed: {redact_arrival(reason(lost), host)}"
    return {**reading, "id": full_id, "name": name, "exit_code": exit_code, "cut": cut}


def _to_the_end(
    client: Any, exec_id: str, reader: _Reader, job: Job, stop_it: Callable[[], DockerMcpError | None]
) -> tuple[int | None, bool]:
    """Wait for a command to end, or to be cancelled.

    Args:
        client: the Docker client
        exec_id: Docker's ID for the command
        reader: what reads its output
        job: the operation it is part of
        stop_it: stops it, and gives the reason if it could not

    Returns:
        tuple: its exit code, and whether it ended because it was cancelled
    """
    looked_at, looked_again = time.monotonic(), False
    while True:
        output_ended = reader.ended(0.25)
        cancelled = job.stopping.is_set()
        if not (output_ended or cancelled) and time.monotonic() - looked_at < _LOOK_SECONDS:
            continue
        looked_at = time.monotonic()
        # One that has just ended by itself was not stopped.
        running, exit_code = _how_it_is(client, exec_id)
        if running and cancelled:
            why_not = stop_it()
            if why_not is None:
                reader.ended(_LAST_OUTPUT_SECONDS)
            running, exit_code = _how_it_is(client, exec_id)
            if running:
                not_found = RemoteFailureError("none of its processes could be found in the container to stop.")
                job.cannot_stop(why_not or not_found)
            else:
                return exit_code, True
        if not running:
            reader.ended(_LAST_OUTPUT_SECONDS)
            return exit_code, False
        if output_ended:
            # Its output ends with it even where it closed that itself.  So one that runs on, and is not just about to
            # end, lost its connection, which docker-py takes for the end and says nothing of.
            reader.lost = looked_again
            looked_again = True
            job.stopping.wait(1.0)


def _how_it_is(client: Any, exec_id: str) -> tuple[bool, int | None]:
    # Whether a command is running, and its exit code.
    try:
        found = client.api.exec_inspect(exec_id)
    except docker.errors.NotFound:
        # Its container was removed, which ended it.
        return False, None
    return found["Running"], found.get("ExitCode")


def _stop_marked(client: Any, full_id: str, mark: str, user: str, privileged: bool) -> DockerMcpError | None:
    """Stop a command and all it started: ask each to end, and kill what has not in time.

    Args:
        client: the Docker client
        full_id: the container's ID
        mark: the variable that they have, with its value
        user: who the command runs as.  Another user may not be allowed to signal it
        privileged: whether it has extended privileges

    Returns:
        DockerMcpError or None: why it could not be stopped, or None once nothing of it is left
    """

    def signal(name: str) -> tuple[int, str]:
        ask = ["sh", "-c", _SIGNAL_MARKED, "sh", mark, name]
        exec_id = client.api.exec_create(full_id, ask, user=user, privileged=privileged)["Id"]
        found = client.api.exec_start(exec_id)
        return client.api.exec_inspect(exec_id)["ExitCode"], found.decode("utf-8", "replace").strip()

    try:
        code, left = signal("TERM")
        deadline = time.monotonic() + _STOP_SECONDS
        while code == 0 and left and time.monotonic() < deadline:
            time.sleep(0.5)
            code, left = signal("")
        if code == 0 and left:
            signal("KILL")
            time.sleep(0.2)
            code, left = signal("")
    except docker.errors.NotFound:
        # The container has gone, and the command with it.
        return None
    except docker.errors.APIError as exc:
        if exc.status_code == 409 and "not running" in str(exc):
            return None
        return RemoteFailureError(f"the command could not be stopped: {reason(exc)}")
    if code != 0:
        return CapabilityError(
            "only a shell in the container could stop the command, and its image has none that works."
        )
    if left:
        return RemoteFailureError(f"what it runs could not be killed: process {left} in the container.")
    return None


def _wait_result(
    id_or_name: str,
    until: str,
    *,
    met: bool,
    start: float,
    timed_out: bool = False,
    status_code: int | None = None,
    error: str | None = None,
    health: str | None = None,
    status: str | None = None,
    matched_line: str | None = None,
) -> dict:
    """Build the unified container wait result snapshot - the same shape for every `until` mode.

    Args:
        id_or_name: the container waited on
        until: which wait mode was used
        met: whether the condition was satisfied
        start: when the wait began, for the elapsed time
        timed_out: whether the wait hit its deadline
        status_code: the container's exit status, where the mode produces one
        error: the failure text, where the wait failed
        health: the health state, for the health mode
        status: the container's status, where the mode reports one
        matched_line: the log line that matched, for the log mode

    Returns:
        dict: the unified snapshot - the same shape for every ``until`` mode
    """
    return {
        "container": id_or_name,
        "until": until,
        "met": met,
        "timed_out": timed_out,
        "status_code": status_code,
        "error": error,
        "health": health,
        "status": status,
        "matched_line": matched_line,
        "waited_seconds": round(time.monotonic() - start, 2),
    }


# Cap each log-match poll's read so a chatty container can't grow the buffer we search unbounded.
_LOG_MATCH_TAIL_LINES = 1000


# How long one wait of the daemon's lasts, which is how late a cancelled one can be.
_SLICE_SECONDS = 5


def _daemon_wait(container: Container, until: str, seconds: int) -> dict[str, Any] | None:
    """Have the daemon wait for a container, for a few seconds.

    Args:
        container: the container
        until: "not-running" or "removed"
        seconds: how long, in whole seconds

    Returns:
        dict or None: what it said, or None when that did not happen in time

    Raises:
        requests.exceptions.ConnectionError: the connection failed for a reason other than that time being up
    """
    condition = cast(Literal["not-running", "removed"], until)
    try:
        return cast(dict, container.wait(timeout=seconds, condition=condition))
    except requests.exceptions.ReadTimeout:
        return None
    except requests.exceptions.ConnectionError as exc:
        # The Engine sends the wait's response headers at once and the body only when the condition is met, so the
        # bound usually expires mid-body. requests reports that as its generic ConnectionError wrapping urllib3's
        # ReadTimeoutError, not as ReadTimeout (requests/models.py, iter_content). Only that cause is a timeout; any
        # other connection failure is real and propagates.
        if not (exc.args and isinstance(exc.args[0], urllib3.exceptions.ReadTimeoutError)):
            raise
        return None


def _wait_container(
    id_or_name: str,
    until: str,
    timeout_seconds: float,
    poll_interval: float,
    pattern: str | None = None,
    regex: bool = False,
    host: str | None = None,
    stop: threading.Event | None = None,
) -> dict:
    """Wait for a container condition.

    Never raises on timeout: the result always carries `met` and `timed_out`. The stop conditions
    ("not-running"/"removed") use the daemon's blocking wait, a few seconds at a time so that `stop` is
    seen, and fill `status_code`/`error`;
    "healthy" polls the HEALTHCHECK and fills `health`/`status`, returning promptly with `health: null`
    and `met: false` when no HEALTHCHECK is defined; "log-match" polls recent logs for `pattern`,
    ignoring case. A container that exits before the condition holds returns promptly with `met: false`.

    Args:
        id_or_name: the container to wait on
        until: "not-running", "removed", "healthy" or "log-match"
        timeout_seconds: seconds to wait before returning with timed_out=true
        poll_interval: seconds between re-checks for "healthy"/"log-match", capped by the time left
        pattern: "log-match" only: the substring, or with `regex` the regular expression, to look for
        regex: "log-match" only: treat `pattern` as a regular expression
        host: the host label to target, or None for the default
        stop: set to end the wait early

    Returns:
        dict: {"container", "until", "met", "timed_out", "status_code", "error", "health", "status",
            "matched_line", "waited_seconds"}

    Raises:
        ToolInputError: a negative timeout, a non-positive poll interval, or "log-match" without a pattern
    """
    if timeout_seconds < 0:
        raise ToolInputError(f"timeout_seconds must be >= 0, got {timeout_seconds}.")
    if until in ("healthy", "log-match") and poll_interval <= 0:
        raise ToolInputError(f"poll_interval must be > 0, got {poll_interval}.")
    if until == "log-match" and not pattern:
        raise ToolInputError("`pattern` is required when until='log-match'.")
    container = _get_client(host).containers.get(id_or_name)
    start = time.monotonic()
    if until not in ("healthy", "log-match") and timeout_seconds == 0:
        # A zero timeout means check once, as for every other kind. The daemon's wait cannot express it:
        # requests refuses a zero timeout with a builtin ValueError. A container just fetched has not been
        # removed, so only "not-running" can already be met.
        state = container.attrs.get("State") or {}
        if until == "not-running" and not state.get("Running"):
            return _wait_result(
                id_or_name,
                until,
                met=True,
                start=start,
                status_code=state.get("ExitCode"),
                error=state.get("Error") or None,
            )
        return _wait_result(id_or_name, until, met=False, start=start, timed_out=True)
    if until not in ("healthy", "log-match"):
        while True:
            left = timeout_seconds - (time.monotonic() - start)
            if left <= 0:
                return _wait_result(id_or_name, until, met=False, start=start, timed_out=True)
            # The daemon wait takes whole seconds; round up so a small fractional timeout still waits.
            slice_seconds = math.ceil(min(left, _SLICE_SECONDS))
            try:
                result = _daemon_wait(container, until, slice_seconds)
            except docker.errors.NotFound:
                # Gone between two looks: it has stopped, and Docker has forgotten its exit code.
                return _wait_result(id_or_name, until, met=True, start=start, status="removed")
            if result is not None:
                error = result.get("Error")
                return _wait_result(
                    id_or_name,
                    until,
                    met=True,
                    start=start,
                    status_code=result.get("StatusCode"),
                    error=error.get("Message") if isinstance(error, dict) else None,
                )
            pause(0, stop)
    deadline = start + timeout_seconds
    if until == "healthy":
        while True:
            container.reload()
            state = container.attrs.get("State", {}) or {}
            status = state.get("Status")  # created / running / exited / dead / paused / restarting
            health = (state.get("Health") or {}).get("Status")  # starting / healthy / unhealthy, or None

            if health == "healthy":
                return _wait_result(id_or_name, until, met=True, start=start, health=health, status=status)
            if health == "unhealthy":
                return _wait_result(id_or_name, until, met=False, start=start, health=health, status=status)
            if status in ("exited", "dead"):
                # Stopped before ever becoming healthy.
                return _wait_result(id_or_name, until, met=False, start=start, health=health, status=status)
            if health is None and status == "running":
                # No HEALTHCHECK defined: there's nothing to converge to, so don't poll to the timeout.
                return _wait_result(id_or_name, until, met=False, start=start, health=health, status=status)
            # Otherwise still settling (health "starting", or status created/restarting/paused): keep polling.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _wait_result(
                    id_or_name, until, met=False, start=start, timed_out=True, health=health, status=status
                )
            # Bound the sleep by the time left so a large poll_interval can't push past the timeout.
            pause(min(poll_interval, remaining), stop)
    # "log-match"
    ended, status = False, None
    while True:
        # Not what it logged before it last started, which would be found at once after a restart.
        since = (container.attrs.get("State") or {}).get("StartedAt") or None
        texts = [
            line["text"] for line in container_logs(id_or_name, _LOG_MATCH_TAIL_LINES, since=since, host=host)["lines"]
        ]
        if found := hits(texts, cast(str, pattern), regex):
            return _wait_result(id_or_name, until, met=True, start=start, matched_line=texts[found[-1]])
        if ended:
            return _wait_result(id_or_name, until, met=False, start=start, status=status)
        container.reload()
        status = (container.attrs.get("State", {}) or {}).get("Status")
        if status in ("exited", "dead"):
            # No more will be logged, but the last of it may have been since it was read.
            ended = True
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _wait_result(id_or_name, until, met=False, start=start, timed_out=True, status=status)
        # Bound the sleep by the time left so a large poll_interval can't push past the timeout.
        pause(min(poll_interval, remaining), stop)


# What the Engine says of a path that is not in a container, whose error is otherwise the one for no such container.
_NO_SUCH_PATH = "Could not find the file"


def container_export(
    id_or_name: str, dest_dir: str | None = None, overwrite: bool = False, host: str | None = None
) -> Stored:
    """Save a container's whole file system as an archive, without its volumes or the image's own metadata.

    Args:
        id_or_name: the container
        dest_dir: the folder to keep it in, or None for a temporary one
        overwrite: whether to replace a file that is there
        host: the host label to target, or None for the default

    Returns:
        Stored: the archive
    """
    container = _get_client(host).containers.get(id_or_name)
    chunks = cast(Iterable[bytes], container.export())
    return files.save(chunks, cast(str, container.name), None, dest_dir, overwrite=overwrite, host=host)


class Downloaded(TypedDict):  # noqa: DOC601,DOC603
    """A path saved out of a container; `link` is what was saved instead, when it is a link."""

    stored: Stored
    link: NotRequired[str]


def _archive_of(  # noqa: DOC503 - another `NotFound` is raised again as it is
    container: Any, path: str
) -> tuple[Iterable[bytes], str | None]:
    """A file or folder of a container as Docker sends it, and for a link, what it leads to.

    Args:
        container: the container, running or not
        path: the path in it

    Returns:
        tuple: the archive, and where a link led, not redacted, or None for what is not one

    Raises:
        ToolInputError: there is no such path in it, or only where Docker does not see what the container does
    """
    mounts, link = _uploads.Mounts(container.attrs), None
    try:
        _refuse_hidden(mounts, path)
        chunks, about = container.get_archive(path)
        # Docker sends a link by itself, and says what it leads to once every link on the way is followed.
        link = (about or {}).get("linkTarget") or None
        if link:
            close_stream_quietly(chunks)
            _refuse_hidden(mounts, link)
            chunks, _ = container.get_archive(link)
    except docker.errors.NotFound as exc:
        if _NO_SUCH_PATH not in str(exc):
            raise
        raise ToolInputError(f"{path!r} could not be found in the container.") from exc
    return chunks, link


def _refuse_hidden(mounts: _uploads.Mounts, path: str) -> None:
    if where := mounts.hides(path):
        raise ToolInputError(
            f"{path!r} is in {where!r}, which the container has in memory, where Docker cannot read: `exec` can read "
            "it while the container runs."
        )


# The longest that reading something of a container may take.  Until it ends Docker keeps every other call about that
# container waiting, a stop among them, and Docker Desktop does so until it has read it all, even once this gives up.
_READ_SECONDS = 10


def container_contents(id_or_name: str, path: str, host: str | None = None) -> list[Member]:
    """What is in a folder of a container.  Nothing is saved.

    Args:
        id_or_name: the container, running or not
        path: the folder, or a file
        host: the host label to target, or None for the default

    Returns:
        list: each thing in it, at any depth, by its path in the container, without the folder itself

    Raises:
        ToolInputError: there is no such path in it, or too much in it to read in the time there is
    """
    container = _get_client(host).containers.get(id_or_name)
    chunks, link = _archive_of(container, path)
    top = posixpath.normpath(f"/{(link or path).lstrip('/')}")
    above = top if is_contents(link or path) else posixpath.dirname(top)
    try:
        found = contents_arriving(chunks, time.monotonic() + _READ_SECONDS)
    except TimeUpError as exc:
        raise ToolInputError(
            f"there is too much in {path!r} to list in {_READ_SECONDS} seconds, as Docker sends what is in the files "
            "too. Ask for a folder in it."
        ) from exc
    finally:
        close_stream_quietly(chunks)
    listed = [replace(each, path=posixpath.normpath(posixpath.join(above, each.path))) for each in found]
    listed = [each for each in listed if each.path != top or each.kind != "folder"]
    names = redact_arrival([[each.path, each.link] for each in listed], host)
    return [replace(each, path=path, link=link) for each, (path, link) in zip(listed, names, strict=True)]


def container_read(id_or_name: str, path: str, host: str | None = None) -> tuple[Text, list[str]]:
    """The text of a file in a container, redacted.  Nothing is saved.

    Args:
        id_or_name: the container, running or not
        path: the file; for a link, what it leads to is read
        host: the host label to target, or None for the default

    Returns:
        tuple: what was read, and its lines, which are none for a file that is not text

    Raises:
        RemoteFailureError: it did not arrive in time
    """
    container = _get_client(host).containers.get(id_or_name)
    chunks, link = _archive_of(container, path)
    try:
        found = text_arriving(chunks, time.monotonic() + _READ_SECONDS, redact_arrival(link or path, host))
    except TimeUpError as exc:
        raise RemoteFailureError(f"{path!r} did not arrive in {_READ_SECONDS} seconds.") from exc
    finally:
        close_stream_quietly(chunks)
    label = _hosts.resolve(host).label
    return found, files.lines_of(found, label if settings.host_redacted(label) else None)


def container_download(
    id_or_name: str,
    path: str,
    dest_dir: str | None = None,
    overwrite: bool = False,
    host: str | None = None,
) -> Downloaded:
    """Save a file or folder of a container as an archive.

    Args:
        id_or_name: the container, running or not
        path: the path in it
        dest_dir: the folder to keep the archive in, or None for a temporary one
        overwrite: whether to replace a file that is there
        host: the host label to target, or None for the default

    Returns:
        Downloaded: the archive; for a path that is a link, of what it leads to
    """
    container = _get_client(host).containers.get(id_or_name)
    chunks, link = _archive_of(container, path)
    stored = files.save(chunks, cast(str, container.name), link or path, dest_dir, overwrite=overwrite, host=host)
    return {"stored": stored, "link": redact_arrival(link, host)} if link else {"stored": stored}


class Uploaded(TypedDict):  # noqa: DOC601,DOC603
    """What was copied into a container.

    `files`, `paths` and `replaced` are absent where they could not be told, as for a compressed archive; `differing`
    is what is not there as it was sent, and `unchecked` why that could not be told.
    """

    name: str
    size: int
    files: NotRequired[int]
    paths: NotRequired[list[str]]
    replaced: NotRequired[list[str]]
    differing: NotRequired[list[str]]
    unchecked: NotRequired[str]


def container_upload(  # noqa: DOC503 - another `NotFound` is raised again as it is
    id_or_name: str, path: str, file: str, host: str | None = None
) -> Uploaded:
    """Copy an archive's files into a container.

    Args:
        id_or_name: the container, running or not
        path: a folder in it, to put them in
        file: the archive: a reference to one this server saved, or the path of a tar on its machine
        host: the host label to target, or None for the default

    Returns:
        Uploaded: how much was copied, what it replaced, and whether it is there as it was sent

    Raises:
        ToolInputError: there is no such archive, or no such folder in the container that it would see the files in
    """
    container = _get_client(host).containers.get(id_or_name)
    with files.to_send(file) as sending:
        refuse_markers("container_upload", sending.archive, sending.called, host)
        check = None if sending.files is None else _uploads.Check(container, path, sending.archive)
        if check and check.hidden_by:
            raise ToolInputError(
                f"{path!r} is in {check.hidden_by!r}, which the container has in memory, where Docker cannot copy: "
                "nothing in it would see the files. Nothing was copied. Copy them to another folder, and `exec` can "
                "move them once it runs."
            )
        try:
            container.put_archive(path, sending.archive)
        except docker.errors.NotFound as exc:
            if _NO_SUCH_PATH not in str(exc):
                raise
            raise ToolInputError(
                f"{path!r} is not in the container, and must be a folder there already: `exec` can make it. Nothing "
                "was copied."
            ) from exc
    found: Uploaded = {"name": redact_arrival(cast(str, container.name), host), "size": sending.size}
    if check is None:
        return {**found, "unchecked": "it is compressed, which only Docker reads"}
    if sending.files is not None:
        found["files"] = sending.files
    if check.paths:
        found["paths"] = redact_arrival(check.paths, host)
    if check.replaced is not None:
        found["replaced"] = redact_arrival(check.replaced, host)
    try:
        found["differing"] = redact_arrival(check.differing(), host)
    except _uploads.NotCheckedError as exc:
        found["unchecked"] = redact_arrival(str(exc), host)
    return found
