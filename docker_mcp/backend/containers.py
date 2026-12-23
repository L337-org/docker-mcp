"""Tools for containers.

Their lifecycle, and reaching inside a running one for logs, execution, stats and files.
"""

# library of mcp tools relating to container management

import math
import re
import shlex
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NotRequired, Required, TypedDict, cast

import docker.errors
import docker.models.containers
import requests.exceptions
import urllib3.exceptions
from pydantic import Field

from docker_mcp.backend._labels import with_provenance
from docker_mcp.backend._utils import (
    MAX_PAYLOAD_BYTES,
    as_byte_chunks,
    close_stream_quietly,
    drop_none,
    join_bounded,
    keep_up_to,
    open_host_read_file,
    stream_to_file,
)
from docker_mcp.backend.system import _MAX_WAIT_SECONDS, _event_time, _get_client, guard_not_self, system_events
from docker_mcp.exceptions import RemoteFailureError, ToolInputError
from docker_mcp.redaction.wire import redact_arrival, redact_arriving_lines


class RestartPolicy(TypedDict, total=False):  # noqa: DOC601,DOC603
    """Restart policy for container_run, mirroring the `docker` module's expected dict shape.

    Attributes:
        Name: the policy name the docker module expects.
        MaximumRetryCount: how many restarts to attempt, where the policy uses one.
    """

    Name: Literal["no", "always", "on-failure", "unless-stopped"]
    MaximumRetryCount: int  # only meaningful with Name="on-failure"


def _reread(container: docker.models.containers.Container) -> dict:
    """Re-read a container after acting on it, allowing for one that `auto_remove` has already deleted.

    Docker deletes an `auto_remove` container as soon as it stops, so a re-read straight after starting,
    stopping or signalling one can find it gone although the action worked. Reporting `NotFound` then
    would tell the agent the action failed and invite it to try again.

    Args:
        container: the docker-py Container acted on, as fetched before the action

    Returns:
        dict: the inspect payload after the action; for an `auto_remove` container already gone, the one
            fetched before it, with `removed_on_exit: true`

    Raises:
        docker.errors.NotFound: the container is gone and was not `auto_remove`, so something else removed it
    """
    try:
        container.reload()
    except docker.errors.NotFound:
        if not (container.attrs.get("HostConfig") or {}).get("AutoRemove"):
            raise
        return {**container.attrs, "removed_on_exit": True}
    return container.attrs


def container_run(  # noqa: DOC101,DOC103,DOC501,DOC503
    image: str,
    command: str | list | None = None,
    name: str | None = None,
    environment: dict | list | None = None,
    ports: dict | None = None,
    volumes: dict | list | None = None,
    network: str | None = None,
    hostname: str | None = None,
    user: str | None = None,
    working_dir: str | None = None,
    entrypoint: str | list | None = None,
    restart_policy: RestartPolicy | None = None,
    labels: dict | list | None = None,
    auto_remove: bool = False,
    privileged: bool = False,
    tty: bool = False,
    stdin_open: bool = False,
    mem_limit: int | str | None = None,
    cpu_count: int | None = None,
    timeout_seconds: float | None = None,
    extra_kwargs: dict | None = None,
    host: str | None = None,
) -> dict:
    """
    Run a container from an image (create and start in one call, like `docker run`).

    Returns once the container has started. For a one-shot command set `timeout_seconds` (with `auto_remove`,
    like `docker run --rm`) to wait for it to exit and get its exit code and output; one still running then
    is reported `timed_out` and left, never auto-removed: remove it with `container_remove(force=True)`. For
    a long job, wait with `system_wait` instead. `container_create` prepares one without starting it;
    `container_exec` runs a command in an existing one. Created containers get provenance labels.

    Args:
        environment: Environment variables, as `{"KEY": "value"}` or a list of "KEY=value" strings
        ports: Port mappings, e.g. {'2222/tcp': 3333}
        volumes: Volumes to mount, as `{"/host/path": {"bind": "/in/container", "mode": "rw"}}`
            or a list of "host:container:mode" strings
        user: Username or UID to run as
        restart_policy: Restart policy, e.g. {'Name': 'on-failure', 'MaximumRetryCount': 3}
        labels: Labels to set on the container
        auto_remove: Delete the container on exit, logs and exit code included; with `timeout_seconds`, after
            they are read. Not with a restart policy
        privileged: Give extended privileges to the container
        mem_limit: Memory limit: bytes as an int, or a units string ("100000b", "1000k", "128m", "1g")
        cpu_count: Usable CPUs, on a Windows daemon only
        timeout_seconds: Seconds to wait for exit before returning with timed_out=true
        extra_kwargs: Additional keyword arguments forwarded to ContainerCollection.run (call
            `docs_lookup(section="containers")` for the full accepted set)

    Returns:
        dict: Without `timeout_seconds`, the started container's full inspect payload; an `auto_remove` container
            already gone returns the payload from before the start, with `removed_on_exit: true`. With it,
            {"id", "name", "exit_code", "stdout", "stderr", "timed_out", "truncated", "removed", "error"}: each
            stream cut at 32 MiB (truncated=true); tty=True puts all in stdout; exit_code null if timed_out;
            error says why a stream is null or why a requested removal did not happen
    """
    # Checked before anything runs, so a bad bound never leaves a started container behind. The ceiling is
    # system_wait's: past it the socket timeout the wait sets overflows.
    if timeout_seconds is not None and not (
        math.isfinite(timeout_seconds) and 0 < timeout_seconds <= _MAX_WAIT_SECONDS
    ):
        raise ToolInputError(
            f"timeout_seconds must be a finite number above 0 and at most {_MAX_WAIT_SECONDS}, got {timeout_seconds}."
        )
    # Always detached: docker-py's blocking run waits for the image to finish with no bound, so an image that
    # never exits would hang the call for good. `timeout_seconds` waits through system_wait's bounded helper
    # instead - the one blocking option an action tool has (architecture/server.md, "Waiting").
    kwargs: dict = {
        "detach": True,
        **drop_none(
            command=command,
            name=name,
            environment=environment,
            ports=ports,
            volumes=volumes,
            network=network,
            hostname=hostname,
            user=user,
            working_dir=working_dir,
            entrypoint=entrypoint,
            restart_policy=restart_policy,
            labels=labels,
            mem_limit=mem_limit,
            cpu_count=cpu_count,
        ),
    }
    for key, value in {
        "auto_remove": auto_remove,
        "privileged": privileged,
        "tty": tty,
        "stdin_open": stdin_open,
    }.items():
        if value:
            kwargs[key] = value
    if extra_kwargs:
        # Forwarded after the defaults, so these two would bring back docker-py's unbounded blocking run.
        blocked = sorted({"detach", "remove"} & set(extra_kwargs))
        if blocked:
            raise ToolInputError(
                f"container_run does not take {blocked} in extra_kwargs. For a one-shot command set timeout_seconds, "
                "with auto_remove=True to clean up; otherwise wait with system_wait(kind='container'), read the "
                "output with container_logs, and clean up with container_remove."
            )
        kwargs.update(extra_kwargs)
    remove_after = False
    if timeout_seconds is not None:
        # The daemon's own auto-remove would delete the logs and exit code the moment the container exits,
        # racing the read below. Removal is done here instead, once both have been read.
        remove_after = bool(kwargs.pop("auto_remove", False))
        # Taking auto_remove off the daemon also takes away the daemon's refusal of auto-remove with a restart
        # policy, and the removal below would then meet a container the daemon is restarting. Refused here
        # instead, in the daemon's terms, before anything starts.
        restart = kwargs.get("restart_policy")
        policy = restart.get("Name") if isinstance(restart, dict) else restart
        if remove_after and policy not in (None, "", "no"):
            raise ToolInputError(
                f"auto_remove cannot be combined with restart policy {policy!r}: the daemon refuses an auto-removed "
                "container with a restart policy. Drop one of them."
            )
    # Stamped after extra_kwargs, matching container_create/service_create. Stamping before the
    # update let extra_kwargs={"labels": ...} replace the whole dict and drop the managed labels,
    # which silently hid the container from managed_only listings. A caller still
    # wins on an individual key collision, which is the documented behaviour of with_provenance.
    provenance = with_provenance(kwargs.get("labels"), "container_run")
    if provenance is not None:
        kwargs["labels"] = provenance
    client = _get_client(host)
    if timeout_seconds is None:
        container = client.containers.run(image, **kwargs)
        # docker-py's run returns the object it fetched before starting it, so its attrs still say "created";
        # re-read it, as container_start does, so the payload describes the started container.
        return _reread(container)
    return _run_to_completion(_start_one_shot(client, image, kwargs, remove_after), timeout_seconds, remove_after, host)


# DOC503: the bare `raise` re-raises whichever of _DAEMON_FAILURES the start raised, which pydoclint cannot name.
def _start_one_shot(client: Any, image: str, kwargs: dict, remove_after: bool) -> Any:  # noqa: DOC503
    """Create and start a one-shot container, removing it again if it was to be removed and cannot start.

    docker-py's `run` is create-then-start and does not clean up when the start fails, which the daemon's
    own auto-remove would have done (a missing command fails exactly there). With `timeout_seconds` the daemon
    is not given auto-remove, so this does the same three steps `run` does - create, pulling the image first
    if it is missing, then start - and removes the container itself when the start fails.

    Args:
        client: the Docker client for the target host
        image: the image to run
        kwargs: the container options, as for `ContainerCollection.run`
        remove_after: whether the caller asked for the container to be removed

    Returns:
        Any: the started container

    Raises:
        RemoteFailureError: the start failed and the container is still there; the message names it
        docker.errors.DockerException: the start failed and the container was removed; the start's own error
    """
    try:
        container = client.containers.create(image, **kwargs)
    except docker.errors.ImageNotFound:
        # What docker-py's run does on a missing image: pull it, then create again.
        client.images.pull(image, platform=kwargs.get("platform"))
        container = client.containers.create(image, **kwargs)
    try:
        container.start()
    except _DAEMON_FAILURES as exc:
        if remove_after:
            try:
                container.remove(force=True, v=True)
            except _DAEMON_FAILURES as cleanup:
                raise RemoteFailureError(
                    f"Container {container.name!r} ({container.id[:12]}) could not start ({exc}), and removing it "
                    f"failed too ({cleanup}). Remove it with container_remove(force=True)."
                ) from exc
            # Removed, as the daemon's auto-remove would have done; the start failure says what went wrong.
            raise
        raise RemoteFailureError(
            f"Created container {container.name!r} ({container.id[:12]}), but it could not start ({exc}). It is "
            "still there: remove it with container_remove."
        ) from exc
    return container


# What a daemon call can fail with once the container has started. docker-py reads a log stream straight off
# the raw urllib3 response, with the socket timeout disabled, so a dropped connection mid-read surfaces as a
# urllib3 or socket error rather than one of docker-py's own; requests' errors are OSErrors too.
_DAEMON_FAILURES = (docker.errors.DockerException, OSError, urllib3.exceptions.HTTPError)


def _run_to_completion(container: Any, timeout_seconds: float, remove_after: bool, host: str | None) -> dict:
    """Wait a bounded time for a started container to exit, then collect its output and optionally remove it.

    Returns rather than raises on a timeout, because the output so far is still worth having: a container
    still running at the bound is reported with `timed_out: true` and a null exit code, and left running
    (and not removed) for the caller to deal with. Once the wait has an answer, a failure to read a stream or
    to remove the container is reported in the result rather than raised, so the exit code survives it, and
    a container whose output could not be read is kept so the output can still be fetched.

    Args:
        container: the container `container_run` just started
        timeout_seconds: how long to wait for it to exit
        remove_after: remove it, with its anonymous volumes, once its output has been read
        host: the host label to target, or None for the default

    Returns:
        dict: {"id", "name", "exit_code", "stdout", "stderr", "timed_out", "truncated", "removed", "error"}

    Raises:
        RemoteFailureError: the wait itself failed; the message names the container, which is still there
    """
    try:
        waited = _wait_container(container.id, "not-running", timeout_seconds, poll_interval=1.0, host=host)
    except _DAEMON_FAILURES as exc:
        # Without this the caller would not learn the id of a container that may now be running unattended.
        raise RemoteFailureError(
            f"Started container {container.name!r} ({container.id[:12]}), but waiting for it to exit failed "
            f"({exc}). It is still there: check it with container_inspect, and remove it with "
            "container_remove(force=True)."
        ) from exc
    errors: list[str] = []
    if waited["error"]:
        # The daemon's own explanation from the wait response, e.g. why the container could not run.
        errors.append(f"the daemon reported: {waited['error']}")
    # One read per stream: Docker logs the two through separate pipes, so a combined read can return lines
    # from different streams out of order and gives no way to tell which stream a line came from. Each is
    # read and reported on its own, so a failure reading one does not throw away the other.
    streams: dict[str, str | None] = {}
    truncated = False
    for which in ("stdout", "stderr"):
        try:
            text, cut = _read_capped_output(container, stdout=which == "stdout", stderr=which == "stderr")
        except _DAEMON_FAILURES as exc:
            # Reported in the result rather than raised, because the exit code is already known and still worth
            # having - e.g. a container on the `none` log driver, which "does not support reading".
            streams[which] = None
            errors.append(f"reading {which} failed: {exc}")
        else:
            streams[which] = text
            truncated = truncated or cut
    removed = False
    if remove_after and not waited["timed_out"]:
        if None in streams.values():
            # Removing it now would destroy the only copy of output that may yet be readable, if the failure
            # was transient. Kept, and said so.
            errors.append("not removed, in case a later container_logs read succeeds; remove it with container_remove")
        else:
            try:
                # v=True matches `docker run --rm`, which also removes the container's anonymous volumes.
                container.remove(v=True)
                removed = True
            except _DAEMON_FAILURES as exc:
                # Reported in the result for the same reason; removed=false tells the caller it is still there.
                errors.append(f"removing the container failed: {exc}")
    return {
        "id": container.id,
        "name": container.name,
        "exit_code": None if waited["timed_out"] else waited["status_code"],
        "stdout": streams["stdout"],
        "stderr": streams["stderr"],
        "timed_out": waited["timed_out"],
        "truncated": truncated,
        "removed": removed,
        "error": "; ".join(errors) or None,
    }


def _read_capped_output(container: Any, *, stdout: bool, stderr: bool) -> tuple[str, bool]:
    """Read a container's logs so far, keeping at most MAX_PAYLOAD_BYTES and saying whether it cut them.

    Unlike `_read_bounded_container_logs`, which refuses an over-cap read, this keeps the first part: a
    one-shot run has already happened, so its output is worth returning even when it is too long to keep
    whole, as `container_exec` does.

    Args:
        container: the container to read from
        stdout: include the container's stdout
        stderr: include the container's stderr

    Returns:
        tuple[str, bool]: the decoded output, and whether it was cut at the cap
    """
    stream = container.logs(stdout=stdout, stderr=stderr, stream=True, follow=False)
    kept = bytearray()
    truncated = False
    try:
        for chunk in as_byte_chunks(stream):
            if keep_up_to(kept, chunk, MAX_PAYLOAD_BYTES):
                truncated = True
                break
    finally:
        close_stream_quietly(stream)
    return kept.decode("utf-8", errors="replace"), truncated


def container_create(  # noqa: DOC101,DOC103
    image: str, command: str | list | None = None, extra_kwargs: dict | None = None, host: str | None = None
) -> dict:
    """
    Create a container from an image without starting it.

    Use this when you need to configure a container (with `extra_kwargs`) before its first
    start, or want creation and start as separate observable steps. For the common case of
    create-then-start-immediately use `container_run` instead - it does both in one call.
    Start the created container with `container_start`. Common `extra_kwargs` keys: `name`
    (str), `environment` (list of "KEY=VAL" or dict), `ports` (dict, e.g. `{"80/tcp": 8080}`),
    `volumes` (dict, e.g. `{"/host/path": {"bind": "/container/path", "mode": "rw"}}`), `labels`
    (dict). For anything else docker-py's `ContainerCollection.create` accepts, call
    `docs_lookup(section="containers")` rather than guessing a key name.

    Args:
        image: Image to create the container from, e.g. "nginx:alpine"
        command: Override the image's default command; string or list of strings
        extra_kwargs: Additional docker-py ContainerCollection.create keyword arguments

    Returns:
        dict: The created container's full inspect payload (not yet running)
    """
    kwargs = dict(extra_kwargs or {})
    labels = with_provenance(kwargs.get("labels"), "container_create")
    if labels is not None:
        kwargs["labels"] = labels
    container = _get_client(host).containers.create(image, command=command, **kwargs)
    return container.attrs


# --- reading containers -------------------------------------------------------------------------------
#
# Each read returns what a client is told, already in words, readable sizes and RFC 3339 times, so no tool formats.
# Each redacts what Docker sent before anything else: joining, quoting or cutting a credential would hide it.


class Limits(TypedDict, total=False):  # noqa: DOC601,DOC603
    """The limits set on a container; one that is not set is absent."""

    memory_bytes: int
    memory: str
    cpus: float
    cpuset: str
    pids: int


class Container(TypedDict, total=False):  # noqa: DOC601,DOC603
    """A container, wherever a result shows one.  A list row carries the first part, from `name` to `service`."""

    host: str
    name: Required[str]
    id: Required[str]
    image: str
    state: Annotated[str, Field(description="created, running, paused, restarting, removing, exited or dead")]
    state_age: Annotated[str, Field(description="How long it has been running, or stopped")]
    exit_code: Annotated[int, Field(description="Of the last run, when it is not running")]
    health: str
    ports: Annotated[list[str], Field(description="Published as address:port->port/protocol")]
    networks: Annotated[dict[str, str], Field(description="Each network and its address there")]
    project: Annotated[str, Field(description="Compose project")]
    service: Annotated[str, Field(description="Compose or Swarm service")]
    error: Annotated[str, Field(description="Docker's own error, such as why it could not start")]
    oom_killed: Annotated[bool, Field(description="Present when it ran out of memory")]
    created_at: str
    started_at: str
    finished_at: str
    restart_count: Annotated[int, Field(description="By its restart policy")]
    restart_policy: Annotated[str, Field(description="Absent when it is never restarted")]
    command: str
    user: str
    working_dir: str
    mounts: Annotated[list[str], Field(description="source:destination:mode")]
    limits: Limits
    labels: Annotated[dict[str, str], Field(description="Without Compose's and Swarm's own")]
    environment: list[str]
    raw: Annotated[dict[str, Any], Field(description="From Docker's own document")]


# What `container_list` fills in without inspecting each container.
ROW_FIELDS = ("name", "id", "image", "state", "state_age", "exit_code", "health", "ports", "networks", "project")
ROW_FIELDS += ("service",)


class HealthCheck(TypedDict):  # noqa: DOC601,DOC603
    """One run of a container's health check."""

    at: NotRequired[str]
    exit_code: int
    output: NotRequired[str]


class ContainerReading(TypedDict):  # noqa: DOC601,DOC603
    """One container, as its summary, its last health checks and Docker's own document."""

    summary: Container
    health_checks: list[HealthCheck]
    raw: dict[str, Any]


class LogLine(TypedDict):  # noqa: DOC601,DOC603
    """One log line; `at` is absent where the logging driver gave no time."""

    at: NotRequired[str]
    text: str


class LogReading(TypedDict):  # noqa: DOC601,DOC603
    """Log lines, oldest first, and whether the container has earlier ones that were not asked for."""

    lines: list[LogLine]
    earlier: bool


class Usage(TypedDict, total=False):  # noqa: DOC601,DOC603
    """What a running container is using, as `docker stats` works it out."""

    cpu_percent: Annotated[float, Field(description="100 is one CPU fully used")]
    memory_used_bytes: int
    memory_used: str
    memory_limit_bytes: int
    memory_limit: str
    memory_percent: float
    network_received_bytes: int
    network_received: str
    network_sent_bytes: int
    network_sent: str
    disk_read_bytes: int
    disk_read: str
    disk_written_bytes: int
    disk_written: str
    processes: int


class ContainerEvent(TypedDict, total=False):  # noqa: DOC601,DOC603
    """Something that happened to a container."""

    at: Required[str]
    event: Required[str]
    exit_code: int


# The Engine's filters for a container list (its API reference, `ContainerList`), and the states it accepts.
LIST_FILTERS = frozenset(
    "ancestor annotation before expose exited health id isolation is-task label name network publish since status "
    "volume".split()
)
ContainerState = Literal["created", "restarting", "running", "removing", "paused", "exited", "dead"]
# What `docker ps` counts as running, and so shows by default.
_RUNNING = frozenset({"running", "paused", "restarting"})

_COMPOSE_LABEL = "com.docker.compose."
_SWARM_LABEL = "com.docker.swarm."
_SHORT_ID = 12
_STATUS_TEXT = re.compile(
    r"(?:Up |(?:Exited|Restarting) \((?P<code>\d+)\) )(?P<age>.+?)(?: ago)?(?: \((?P<note>[^)]*)\))?$"
)
_HEALTH_NOTES = {"healthy": "healthy", "unhealthy": "unhealthy", "health: starting": "starting"}


def short_id(full: str) -> str:
    """A Docker ID as the CLI shortens it.

    Args:
        full: the ID, with or without its algorithm

    Returns:
        str: its first 12 characters
    """
    return full.removeprefix("sha256:")[:_SHORT_ID]


def _image_name(image: str) -> str:
    return short_id(image) if image.startswith("sha256:") else image


def _moment(value: Any) -> datetime | None:
    # Docker writes the zero time for "never".
    if not isinstance(value, str) or not value or value.startswith("0001-01-01"):
        return None
    return datetime.fromisoformat(value).astimezone(UTC)


def _written(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _age(since: datetime | None) -> str | None:
    """How long ago a time was, in the words the Engine uses in a container list, so both read the same.

    Args:
        since: the time, or None

    Returns:
        str or None: such as "2 minutes", or None without a time
    """
    if since is None:
        return None
    seconds = max(int((datetime.now(UTC) - since).total_seconds()), 0)
    minutes, hours = seconds // 60, round(seconds / 3600)
    for below, text in (
        (seconds < 1, "Less than a second"),
        (seconds == 1, "1 second"),
        (seconds < 60, f"{seconds} seconds"),
        (minutes == 1, "About a minute"),
        (minutes < 60, f"{minutes} minutes"),
        (hours == 1, "About an hour"),
        (hours < 48, f"{hours} hours"),
        (hours < 24 * 14, f"{hours // 24} days"),
        (hours < 24 * 60, f"{hours // 24 // 7} weeks"),
        (hours < 24 * 365 * 2, f"{hours // 24 // 30} months"),
    ):
        if below:
            return text
    return f"{hours // 24 // 365} years"


def readable_size(count: float) -> str:
    """A size for a person to read beside the exact one.

    Args:
        count: the size in bytes

    Returns:
        str: such as "512 MiB" or "1.5 GiB"
    """
    unit = "B"
    for larger in ("KiB", "MiB", "GiB", "TiB"):
        if count < 1024:
            break
        count, unit = count / 1024, larger
    return f"{count:.1f}".removesuffix(".0") + f" {unit}"


def _published(address: str, public: Any, private: str) -> str:
    where = f"[{address}]" if ":" in address else address
    return f"{where}:{public}->{private}"


def _without_ipv6_twins(ports: Iterable[str]) -> list[str]:
    # Docker lists a port published everywhere once for IPv4 and again for IPv6.
    seen = sorted(set(ports))
    everywhere = {port.removeprefix("0.0.0.0:") for port in seen if port.startswith("0.0.0.0:")}  # noqa: S104
    return [port for port in seen if not (port.startswith("[::]:") and port.removeprefix("[::]:") in everywhere)]


def _addresses(networks: dict[str, Any] | None) -> dict[str, str]:
    found = {}
    for name, details in (networks or {}).items():
        given = [(details or {}).get(key) for key in ("IPAddress", "GlobalIPv6Address")]
        found[name] = ", ".join(address for address in given if address) or "no address"
    return found


def _belongs_to(labels: dict[str, str]) -> dict[str, str]:
    project = labels.get(f"{_COMPOSE_LABEL}project")
    service = labels.get(f"{_COMPOSE_LABEL}service") or labels.get(f"{_SWARM_LABEL}service.name")
    return drop_none(project=project, service=service)


def _row(entry: dict[str, Any]) -> Container:
    """A container from the Engine's list, which has its state only as text for people.

    Args:
        entry: the list entry

    Returns:
        Container: the fields in `ROW_FIELDS`
    """
    status = _STATUS_TEXT.match(entry.get("Status") or "")
    code = status and status["code"]
    ports = [
        _published(port["IP"], port["PublicPort"], f"{port['PrivatePort']}/{port['Type']}")
        if port.get("PublicPort")
        else f"{port['PrivatePort']}/{port['Type']}"
        for port in entry.get("Ports") or []
    ]
    names = [name for name in entry.get("Names") or [] if name]
    # A linked container also has a name under each container it is linked from; its own has one slash.
    own = next((name for name in names if name.count("/") == 1), names[0] if names else entry["Id"][:_SHORT_ID])
    return cast(
        Container,
        {
            "name": own.lstrip("/"),
            "id": short_id(entry["Id"]),
            "image": _image_name(entry.get("Image") or ""),
            "state": entry.get("State"),
            **drop_none(
                state_age=status["age"] if status else None,
                exit_code=int(code) if code else None,
                health=_HEALTH_NOTES.get(status["note"] or "") if status else None,
            ),
            "ports": _without_ipv6_twins(ports),
            "networks": _addresses((entry.get("NetworkSettings") or {}).get("Networks")),
            **_belongs_to(entry.get("Labels") or {}),
        },
    )


def _limits(config: dict[str, Any]) -> Limits:
    limits: dict[str, Any] = {}
    if memory := config.get("Memory"):
        limits |= {"memory_bytes": memory, "memory": readable_size(memory)}
    if nano := config.get("NanoCpus"):
        limits["cpus"] = nano / 1e9
    elif (quota := config.get("CpuQuota") or 0) > 0:
        limits["cpus"] = quota / (config.get("CpuPeriod") or 100_000)
    if cpuset := config.get("CpusetCpus"):
        limits["cpuset"] = cpuset
    if (pids := config.get("PidsLimit") or 0) > 0:
        limits["pids"] = pids
    return cast(Limits, limits)


_UNNAMED_VOLUME = re.compile(r"[0-9a-f]{64}")


def _mounts(attrs: dict[str, Any]) -> list[str]:
    found = []
    for mount in attrs.get("Mounts") or []:
        source = mount.get("Name") or mount.get("Source") or mount.get("Type")
        # A volume nobody named; Docker takes only its whole name, which `Mounts` in its own document has.
        if _UNNAMED_VOLUME.fullmatch(source or ""):
            source = f"{short_id(source)}..."
        found.append(f"{source}:{mount.get('Destination')}:{'rw' if mount.get('RW') else 'ro'}")
    return found + [f"tmpfs:{path}:rw" for path in ((attrs.get("HostConfig") or {}).get("Tmpfs") or {})]


def _summary(attrs: dict[str, Any]) -> Container:
    """A container from its inspect document.

    Args:
        attrs: the document

    Returns:
        Container: every field that has a value
    """
    state, config, host_config = (attrs.get(key) or {} for key in ("State", "Config", "HostConfig"))
    settings = attrs.get("NetworkSettings") or {}
    status = state.get("Status") or "unknown"
    # Between attempts a restarting container has exited, and its last exit is what matters.
    running = status in ("running", "paused")
    started, finished = _moment(state.get("StartedAt")), _moment(state.get("FinishedAt"))
    policy = host_config.get("RestartPolicy") or {}
    retries = policy.get("MaximumRetryCount")
    restarts = policy.get("Name") not in (None, "", "no")
    labels = config.get("Labels") or {}
    ports = [
        _published(binding["HostIp"], binding["HostPort"], private) if binding else private
        for private, bindings in (settings.get("Ports") or {}).items()
        for binding in bindings or [None]
    ]
    summary = {
        "name": (attrs.get("Name") or short_id(attrs["Id"])).lstrip("/"),
        "id": short_id(attrs["Id"]),
        "image": _image_name(config.get("Image") or ""),
        "state": status,
        "state_age": _age(started if running else finished),
        # Docker reports exit code 0 for a container that has never exited.
        "exit_code": None if running or started is None and not state.get("ExitCode") else state.get("ExitCode"),
        "health": (state.get("Health") or {}).get("Status"),
        "ports": _without_ipv6_twins(ports),
        "networks": _addresses(settings.get("Networks")),
        **_belongs_to(labels),
        "error": state.get("Error") or None,
        "oom_killed": state.get("OOMKilled") or None,
        "created_at": _written(_moment(attrs.get("Created"))),
        "started_at": _written(started),
        "finished_at": _written(finished),
        # Without a policy Docker never restarts it, so there is nothing to count.
        "restart_count": attrs.get("RestartCount") if restarts else None,
        "restart_policy": f"{policy['Name']}{f':{retries}' if retries else ''}" if restarts else None,
        "command": shlex.join(filter(None, [attrs.get("Path"), *(attrs.get("Args") or [])])),
        "user": config.get("User") or None,
        "working_dir": None if config.get("WorkingDir") in ("", "/") else config.get("WorkingDir"),
        "mounts": _mounts(attrs),
        "limits": _limits(host_config),
        "labels": {k: v for k, v in labels.items() if not k.startswith((_COMPOSE_LABEL, _SWARM_LABEL))},
        "environment": config.get("Env") or [],
    }
    if summary["health"] == "none":
        summary["health"] = None
    return cast(Container, drop_none(**summary))


def container_inspect(id_or_name: str, host: str | None = None) -> ContainerReading:
    """Read one container.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        ContainerReading: its summary, its last health checks (Docker keeps five) and Docker's own document
    """
    attrs = redact_arrival(_get_client(host).containers.get(id_or_name).attrs, host)
    checks = ((attrs.get("State") or {}).get("Health") or {}).get("Log") or []
    return {
        "summary": _summary(attrs),
        "health_checks": [
            {
                "at": _written(_moment(check.get("End"))) or "",
                "exit_code": check.get("ExitCode") or 0,
                "output": (check.get("Output") or "").strip(),
            }
            for check in checks
        ],
        "raw": attrs,
    }


def container_list(filters: dict[str, Any] | None = None, host: str | None = None) -> list[Container]:
    """List containers, running or not.

    Args:
        filters: which ones, by the Engine's own filters; None for all
        host: the host label to target, or None for the default

    Returns:
        list: a row for each, newest first
    """
    # `since` and `before` belong in `filters` with the rest: docker-py also takes them as arguments and sends
    # them as query parameters, which the Engine no longer reads, so the whole list would come back.
    found = _get_client(host).containers.list(all=True, sparse=True, **drop_none(filters=filters))
    return [_row(entry) for entry in redact_arrival([container.attrs for container in found], host)]


def is_running(container: Container) -> bool:
    """Whether `docker ps` would show a container without being asked for all of them.

    Args:
        container: the container

    Returns:
        bool: True when it is running, paused or restarting
    """
    return container.get("state") in _RUNNING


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


_LINE_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d) ")


def _timed(line: str) -> tuple[str | None, str]:
    """Split the time Docker puts before a log line from the line.

    Args:
        line: the line as Docker sent it

    Returns:
        tuple: the time in UTC, or None without one, and the line itself
    """
    stamp = _LINE_TIME.match(line)
    if stamp is None:
        return None, line
    return _written(_moment(stamp[1] + stamp[2])), line[stamp.end() :]


def container_logs(
    id_or_name: str,
    tail: int | None = None,
    since: str | float | None = None,
    until: str | float | None = None,
    stream: Literal["stdout", "stderr"] | None = None,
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
    # One line more than asked for, which is how to tell whether there are earlier ones.
    text = _read_bounded_container_logs(
        container,
        f"logs of container {id_or_name}",
        stdout=stream != "stderr",
        stderr=stream != "stdout",
        timestamps=True,
        tail="all" if tail is None else tail + 1,
        **window,
    )
    read = [_timed(line.removesuffix("\r")) for line in text.removesuffix("\n").split("\n")] if text else []
    earlier = tail is not None and len(read) > tail
    # Redacted together, without the times between them, so a credential written over several lines is found.  The
    # extra line is left in for that, and taken off after.
    lines: list[LogLine] = []
    for position, line in redact_arriving_lines([line for _, line in read], host):
        if earlier and tail is not None and position < len(read) - tail:
            continue
        at = read[position][0]
        lines.append({"at": at, "text": line} if at else {"text": line})
    return {"lines": lines, "earlier": earlier}


def _usage(sample: dict[str, Any]) -> Usage:
    """Work out usage from one stats sample the way `docker stats` does.

    Read defensively, because the sample's shape differs between cgroup versions and platforms; what is
    missing counts as zero.

    Args:
        sample: the Engine's sample, which holds the one before it too

    Returns:
        Usage: the figures
    """

    def cpu_times(part: str) -> tuple[int, int]:
        stats = sample.get(part) or {}
        return (stats.get("cpu_usage") or {}).get("total_usage") or 0, stats.get("system_cpu_usage") or 0

    (used, system), (used_before, system_before) = cpu_times("cpu_stats"), cpu_times("precpu_stats")
    cpu = sample.get("cpu_stats") or {}
    online = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    busy, elapsed = used - used_before, system - system_before

    memory = sample.get("memory_stats") or {}
    detail = memory.get("stats") or {}
    # `docker stats` leaves out the page cache the kernel can take back; cgroup v1 also has a figure for the
    # container's own processes alone, which is not the one.
    in_use = max((memory.get("usage") or 0) - (detail.get("total_inactive_file", detail.get("inactive_file")) or 0), 0)
    limit = memory.get("limit") or 0

    interfaces = (sample.get("networks") or {}).values()
    disk = (sample.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []

    def moved(operation: str) -> int:
        return sum(entry.get("value") or 0 for entry in disk if str(entry.get("op")).lower() == operation)

    sizes = {
        "memory_used": in_use,
        "memory_limit": limit,
        "network_received": sum(interface.get("rx_bytes") or 0 for interface in interfaces),
        "network_sent": sum(interface.get("tx_bytes") or 0 for interface in interfaces),
        "disk_read": moved("read"),
        "disk_written": moved("write"),
    }
    usage: dict[str, Any] = {"cpu_percent": round(busy / elapsed * online * 100, 2) if min(busy, elapsed) > 0 else 0.0}
    for name, size in sizes.items():
        usage |= {f"{name}_bytes": size, name: readable_size(size)}
    usage["memory_percent"] = round(in_use / limit * 100, 1) if limit else 0.0
    usage["processes"] = (sample.get("pids_stats") or {}).get("current") or 0
    return cast(Usage, usage)


class UsageReading(TypedDict):  # noqa: DOC601,DOC603
    """What a container is using, as figures and as Docker's own document."""

    usage: Usage
    raw: dict[str, Any]


def container_stats(id_or_name: str, host: str | None = None) -> UsageReading | None:
    """Sample what a container is using, which takes about a second.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        UsageReading or None: the sample, or None when the container is not running and so uses nothing
    """
    container = _get_client(host).containers.get(id_or_name)
    if ((container.attrs.get("State") or {}).get("Status")) not in ("running", "paused"):
        return None
    sample = redact_arrival(cast(dict, container.stats(stream=False)), host)
    return {"usage": _usage(sample), "raw": sample}


def container_top(id_or_name: str, ps_args: str | None = None, host: str | None = None) -> list[dict[str, str]]:
    """List the processes in a container, with the host's `ps`, so nothing is run inside it.

    Args:
        id_or_name: the container
        ps_args: arguments for `ps`, or None for the Engine's own
        host: the host label to target, or None for the default

    Returns:
        list: each process, by the column names `ps` printed

    Raises:
        ToolInputError: the container is not running, so it has no processes
    """
    container = _get_client(host).containers.get(id_or_name)
    status = (container.attrs.get("State") or {}).get("Status")
    if status not in _RUNNING:
        raise ToolInputError(
            f"container {id_or_name!r} is not running ({status}), so it has no processes.  Start it first."
        )
    table = redact_arrival(cast(dict, container.top(ps_args=ps_args)), host)
    titles = table.get("Titles") or []
    return [dict(zip(titles, row, strict=False)) for row in table.get("Processes") or []]


_CHANGES = {0: "changed", 1: "added", 2: "deleted"}


def container_diff(id_or_name: str, host: str | None = None) -> list[tuple[str, str]]:
    """List what a container has changed in its own file system since it was created; volumes are not part of it.

    Args:
        id_or_name: the container
        host: the host label to target, or None for the default

    Returns:
        list: ("added", "changed" or "deleted", path) for each
    """
    # docker-py's stubs type `Kind` as text or a number; the Engine sends the number.
    changes = cast(list[dict[str, Any]], _get_client(host).containers.get(id_or_name).diff() or [])
    return [(_CHANGES[change["Kind"]], change["Path"]) for change in redact_arrival(changes, host)]


# What says how a container got to where it is.  The rest, chiefly the exec events of each health check, would
# push these out.
_TELLING_EVENTS = "create start restart die oom kill stop pause unpause health_status update rename destroy".split()
# More than the Engine keeps, so the newest are never the ones cut off.
_EVENTS_READ = 1000
_EVENTS_SECONDS = 10.0


def container_events(id_or_name: str, since: str, host: str | None = None) -> list[ContainerEvent]:
    """Read what the Engine remembers happening to a container; it keeps only its most recent events.

    Args:
        id_or_name: the container
        since: the earliest time to read from, RFC 3339
        host: the host label to target, or None for the default

    Returns:
        list: the events, oldest first
    """
    # The daemon's own clock, because it waits for `until` to pass, and a stream over SSH cannot be cut short.
    now = _get_client(host).info().get("SystemTime")
    events = system_events(
        since=since,
        until=now or time.time(),
        filters={"container": id_or_name, "event": _TELLING_EVENTS},
        limit=_EVENTS_READ,
        timeout_seconds=_EVENTS_SECONDS,
        host=host,
    )
    found: list[ContainerEvent] = []
    for event in redact_arrival(events, host):
        at = _written(datetime.fromtimestamp(event["time"], UTC)) or ""
        entry: ContainerEvent = {"at": at, "event": event.get("Action") or event.get("status") or "unknown"}
        code = ((event.get("Actor") or {}).get("Attributes") or {}).get("exitCode")
        if code is not None:
            entry["exit_code"] = int(code)
        found.append(entry)
    return found


def container_prune(filters: dict | None = None, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Remove all stopped containers to reclaim disk space.

    Only removes containers that are not running - running containers are never affected.
    Use `container_list(all=True)` to preview what would be removed before calling this.
    Valid filter keys: `until` (RFC3339 timestamp or duration like "24h" - removes containers
    stopped before that point), `label` (key or key=value). For a broader cleanup of
    containers plus unused images, networks, and volumes see the `prune_managed` prompt.

    Args:
        filters: Narrow which stopped containers to remove; omit to remove all stopped

    Returns:
        dict: {"ContainersDeleted": [...], "SpaceReclaimed": <bytes>}
    """
    return _get_client(host).containers.prune(filters=filters)


def container_start(id_or_name: str, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Start an existing stopped container.

    Use this to restart a container that was previously created or stopped without removing it.
    To create and start a new container in one step use `container_run` instead. Calling on
    an already-running container has no effect (the daemon returns 304 and no error is
    raised). To stop then start a running container use `container_restart`.

    Returns:
        dict: The container's full inspect payload after starting; for an `auto_remove` container already
            gone, the one from before, with `removed_on_exit: true`
    """
    container = _get_client(host).containers.get(id_or_name)
    container.start()
    return _reread(container)


def container_stop(  # noqa: DOC101,DOC103
    id_or_name: str,
    stop_timeout_seconds: int = 10,
    host: str | None = None,
) -> dict:
    """
    Gracefully stop a running container (its configured stop signal, then SIGKILL after a timeout).

    Prefer this over `container_kill` for a clean shutdown: the main process receives the
    container's stop signal (`STOPSIGNAL`, default SIGTERM) and has stop_timeout_seconds to exit
    before the daemon force-kills it. Use `container_restart` to stop and start again in one call,
    or `container_pause` to freeze processes without stopping. When the server runs containerized
    it refuses to stop its own container.

    Args:
        stop_timeout_seconds: Seconds between the stop signal and SIGKILL

    Returns:
        dict: The container's full inspect payload after the stop (exit code under State.ExitCode); for an
            `auto_remove` container, which the stop deletes, the one from before, with `removed_on_exit: true`
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    container.stop(timeout=stop_timeout_seconds)
    return _reread(container)


def container_restart(  # noqa: DOC101,DOC103
    id_or_name: str,
    stop_timeout_seconds: int = 10,
    host: str | None = None,
) -> dict:
    """
    Restart a container: stop then start again in one call.

    The container receives its configured stop signal (`STOPSIGNAL`, default SIGTERM), SIGKILL
    after stop_timeout_seconds, and is then started. Use `container_stop`/`container_start` to do
    the halves separately. When the server runs containerized it refuses to restart its own
    container.

    Args:
        stop_timeout_seconds: Seconds between the stop signal and SIGKILL

    Returns:
        dict: The container's full inspect payload after the restart; for an `auto_remove` container already
            gone, the one from before, with `removed_on_exit: true`
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    container.restart(timeout=stop_timeout_seconds)
    return _reread(container)


def container_kill(id_or_name: str, signal: str | None = None, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Send a signal to a running container (default SIGKILL - immediate, no graceful shutdown).

    Use it to force-kill a container that ignores `container_stop`, or with `signal` to poke a
    process without stopping it (e.g. SIGHUP for a config reload). For a normal shutdown prefer
    `container_stop`, which sends the container's configured stop signal first. Fails with a
    conflict error if the container is not running. When the server runs containerized it refuses
    to signal its own container.

    Args:
        signal: Signal name or number as a string (e.g. "SIGHUP", "9"); default SIGKILL

    Returns:
        dict: The container's full inspect payload after the signal; for an `auto_remove` container already
            gone, the one from before, with `removed_on_exit: true`
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    container.kill(signal=signal)
    return _reread(container)


def container_pause(id_or_name: str, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Suspend all processes in a container using the kernel freezer cgroup.

    Unlike sending SIGSTOP, the freezer cgroup suspends processes without their being able
    to observe or intercept the suspension. A paused container keeps its resources (memory,
    open file descriptors) but consumes no CPU. Resume with `container_unpause` -
    `container_exec` fails against a paused container until it is unpaused.

    Returns:
        dict: The container's full inspect payload after pause (State.Paused true)
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    container.pause()
    container.reload()
    return container.attrs


def container_unpause(id_or_name: str, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Resume all processes in a paused container (the reverse of `container_pause`).

    Only valid on a paused container - it fails if the container is merely stopped; use
    `container_start` for stopped containers. Processes continue from where they were frozen.

    Returns:
        dict: The container's full inspect payload after unpause (State.Paused becomes false)
    """
    container = _get_client(host).containers.get(id_or_name)
    container.unpause()
    container.reload()
    return container.attrs


def container_remove(  # noqa: DOC101,DOC103
    id_or_name: str, volumes: bool = False, link: bool = False, force: bool = False, host: str | None = None
) -> bool:
    """
    Remove a container, deleting its writable layer.

    The image is untouched (`image_remove` deletes images); named volumes are never removed -
    volumes=True only covers anonymous ones. A running container is refused unless force=True,
    which kills it first. When the server runs containerized it refuses to remove its own
    container.

    Args:
        volumes: Also remove anonymous volumes (the CLI's `--volumes`); named volumes persist
        link: Remove the legacy link named `id_or_name`, not the container
        force: Kill a running container before removing it (default False: running is an error)

    Returns:
        bool: True after removal completes
    """
    container = _get_client(host).containers.get(id_or_name)
    guard_not_self(container, host=host)
    container.remove(v=volumes, link=link, force=force)
    return True


# container_exec's default bound. A command run this way is expected to finish; anything longer passes its
# own `timeout_seconds`.
_EXEC_TIMEOUT_SECONDS = 120.0


def container_exec(  # noqa: DOC101,DOC103,DOC501,DOC503
    id_or_name: str,
    cmd: str | list,
    stdout: bool = True,
    stderr: bool = True,
    stdin: bool = False,
    tty: bool = False,
    privileged: bool = False,
    user: str = "",
    environment: dict | list | None = None,
    workdir: str | None = None,
    demux: bool = False,
    timeout_seconds: float = _EXEC_TIMEOUT_SECONDS,
    max_bytes: int = MAX_PAYLOAD_BYTES,
    host: str | None = None,
) -> dict:
    """
    Run a command inside a running container and return its output (for a compose service, prefer `compose_exec`).

    Waits for the command, bounded by `timeout_seconds` (default 120). A command still running then is
    reported with `timed_out: true` and whatever output arrived. Each stream past `max_bytes` (default
    32 MiB) is cut off with `truncated: true`; once every stream being kept is cut, the call returns at once
    rather than waiting for the command. A command still running then has a null `exit_code` and keeps
    running in the container, because the
    Engine has no way to stop an exec: `container_top` shows it, and another `container_exec` can kill it. For a
    long-running or background job, start a container with `container_run` and wait with `system_wait`.

    Security: when any element of `cmd` is agent-controlled, use an exec-form argv list that does not
    invoke a shell (e.g. `["python", "-V"]`, `["ls", path]`). A string `cmd`, or a shell form like
    `["sh", "-c", template]`, interprets shell metacharacters in the untrusted parts.

    Args:
        cmd: Command to execute (prefer exec-form argv, no shell, when any element is agent-controlled)
        privileged: Run with extended privileges
        environment: Environment variables, as `{"KEY": "value"}` or a list of "KEY=value" strings
        workdir: Working directory inside the container
        demux: Return `stdout` and `stderr` as separate keys instead of one combined `output`
        timeout_seconds: Wall-clock seconds to wait for the command before returning with timed_out=true
        max_bytes: Most bytes to keep of each stream (stdout and stderr each, with `demux`)

    Returns:
        dict: {"exit_code", "output", "timed_out", "truncated", "exec_id"}, with "stdout" and "stderr" in place of
            "output" when demux=True; exit_code is null when the command had not finished
    """
    # Thread.join rejects NaN and anything past threading.TIMEOUT_MAX, and it runs only once the command has
    # started, so a bound it would refuse is refused here instead, before anything runs.
    if not (math.isfinite(timeout_seconds) and 0 < timeout_seconds <= threading.TIMEOUT_MAX):
        raise ToolInputError(
            f"timeout_seconds must be a finite number above 0 and at most {threading.TIMEOUT_MAX:.0f}, "
            f"got {timeout_seconds}."
        )
    if max_bytes <= 0:
        raise ToolInputError(f"max_bytes must be > 0, got {max_bytes}.")
    client = _get_client(host)
    container = client.containers.get(id_or_name)
    # Not Container.exec_run: it has no timeout, and its non-blocking mode discards the exec id and returns
    # neither output nor exit code. The documented APIClient calls give a stream this can bound.
    exec_id = client.api.exec_create(
        container.id,
        cmd,
        stdout=stdout,
        stderr=stderr,
        stdin=stdin,
        tty=tty,
        privileged=privileged,
        user=user,
        environment=environment,
        workdir=workdir,
    )["Id"]
    # With stream=True, exec_start returns a CancellableStream of chunks (or of (stdout, stderr) pairs).
    stream = cast(Iterable[Any], client.api.exec_start(exec_id, tty=tty, stream=True, demux=demux))
    buffers = (bytearray(), bytearray())
    lock = threading.Lock()
    state: dict[str, Any] = {"truncated": False, "error": None, "abandoned": False}
    # Each stream is capped on its own, so a command that floods stdout cannot crowd out the stderr that says
    # why it failed. Without demux everything arrives as one stream in the first buffer. A stream that will
    # never deliver - not requested, or stderr under a TTY, which merges it into stdout - starts out done, or
    # the call could never return early once the other one is cut.
    cut = [not stdout, not stderr or tty] if demux else [False, True]

    def read() -> None:
        try:
            for chunk in stream:
                parts = enumerate(chunk) if demux else ((0, chunk),)
                with lock:
                    # The call has returned without this thread. On ssh:// the stream cannot be closed, so
                    # without this a command still flooding the stream would keep being read and thrown away.
                    if state["abandoned"]:
                        return
                    for index, data in parts:
                        if not data or cut[index]:
                            continue
                        if keep_up_to(buffers[index], data, max_bytes):
                            state["truncated"] = True
                            cut[index] = True
                    # Nothing more would be kept, so stop rather than wait for the command to finish.
                    if all(cut):
                        return
        except Exception as exc:  # noqa: BLE001 - handed to the caller below, unless the close caused it
            state["error"] = exc

    # The read runs in a thread the call waits on for at most `timeout_seconds`, so the bound holds on every
    # transport: closing the stream ends the read on a local or TCP daemon, but docker-py cannot close an
    # ssh:// stream, where the thread instead ends at its next chunk, or stays blocked waiting for one until
    # the command ends or the connection drops.
    reader = threading.Thread(target=read, name=f"container_exec {exec_id[:12]}", daemon=True)
    reader.start()
    reader.join(timeout_seconds)
    timed_out = reader.is_alive()
    with lock:
        state["abandoned"] = True
    close_stream_quietly(stream)
    if not timed_out and state["error"] is not None:
        raise state["error"]
    with lock:
        out = buffers[0].decode("utf-8", errors="replace")
        err = buffers[1].decode("utf-8", errors="replace")
    # Still running after a timeout or a cut-off read, in which case the Engine reports no exit code yet.
    exit_code = None if timed_out else client.api.exec_inspect(exec_id).get("ExitCode")
    return {
        "exit_code": exit_code,
        **({"stdout": out, "stderr": err} if demux else {"output": out}),
        "timed_out": timed_out,
        "truncated": state["truncated"],
        "exec_id": exec_id,
    }


def container_commit(  # noqa: DOC101,DOC103
    id_or_name: str,
    repository: str | None = None,
    tag: str | None = None,
    message: str | None = None,
    author: str | None = None,
    pause: bool = True,
    changes: str | list | None = None,
    conf: dict | None = None,
    host: str | None = None,
) -> dict:
    """
    Snapshot a container's current filesystem state as a new image.

    Useful for capturing a debugging state or saving manual changes made inside a container.
    For repeatable builds use `image_build` with a Dockerfile instead; publish the result with
    `image_tag` + `image_push`. The container is paused by default during
    the snapshot to ensure filesystem consistency - set `pause=False` only if the container
    cannot be paused. `changes` accepts Dockerfile instructions to apply on top of the
    snapshot, e.g. `["CMD [\"python\", \"app.py\"]", "ENV FOO=bar"]`.

    Args:
        repository: Repository name for the new image, e.g. "myorg/myimage"
        tag: Tag for the new image (default: "latest")
        message: Commit message stored in the image metadata
        pause: Pause the container during commit for consistency
        changes: Dockerfile instructions (CMD, ENV, EXPOSE, etc.) to apply to the image
        conf: Additional image configuration overrides as a dict

    Returns:
        dict: The new image's full inspect payload (Id is the new image id)
    """
    container = _get_client(host).containers.get(id_or_name)
    image = container.commit(
        repository=repository,
        tag=tag,
        message=message,
        author=author,
        pause=pause,
        changes=changes,
        conf=conf,
    )
    return image.attrs


def container_rename(id_or_name: str, name: str, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Rename a container in place; its id, state, and configuration are unchanged.

    Use it to free up or claim a container name (names are unique per daemon) - e.g. before
    starting a replacement under the old name. Fails with a conflict error if the new name is
    already taken. Not related to `image_tag`, which names images.

    Args:
        name: The new name; must not be in use by any other container

    Returns:
        dict: The container's full inspect payload after the rename
    """
    container = _get_client(host).containers.get(id_or_name)
    container.rename(name)
    container.reload()
    return container.attrs


def container_update(id_or_name: str, updates: dict, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Update resource limits on a container without recreating it.

    Changes take effect immediately on Linux (cgroups); not all fields are updatable on
    every platform. Common `updates` keys: `mem_limit` (bytes, e.g. 134217728 for 128 MB),
    `memswap_limit` (memory+swap in bytes; -1 = unlimited), `cpu_shares` (relative weight,
    default 1024), `cpu_period` / `cpu_quota` (microseconds for CFS throttling),
    `cpuset_cpus` (e.g. "0-1"), `restart_policy` (dict with `Name` such as
    "on-failure"/"always"/"unless-stopped" and optional `MaximumRetryCount`). To change
    image, env, or volumes the container must be recreated (`container_remove` +
    `container_run`).

    Args:
        updates: Resource fields to update; see description for valid keys

    Returns:
        dict: The container's full inspect payload after the update
    """
    container = _get_client(host).containers.get(id_or_name)
    container.update(**updates)
    container.reload()
    return container.attrs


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


def _wait_container(
    id_or_name: str,
    until: str,
    timeout_seconds: float,
    poll_interval: float,
    pattern: str | None = None,
    regex: bool = False,
    host: str | None = None,
) -> dict:
    """Wait for a container condition; `system_wait(kind="container")` is the tool that calls this.

    Never raises on timeout: the result always carries `met` and `timed_out`. The stop conditions
    ("not-running"/"next-exit"/"removed") use the daemon's blocking wait and fill `status_code`/`error`;
    "healthy" polls the HEALTHCHECK and fills `health`/`status`, returning promptly with `health: null`
    and `met: false` when no HEALTHCHECK is defined; "log-match" polls recent logs for `pattern`, as a
    plain substring unless `regex` is set, since a hostile regex run over attacker-influenced logs can
    exhaust CPU. A container that exits before the condition holds returns promptly with `met: false`.

    Args:
        id_or_name: the container to wait on
        until: "not-running", "next-exit", "removed", "healthy" or "log-match"
        timeout_seconds: seconds to wait before returning with timed_out=true
        poll_interval: seconds between re-checks for "healthy"/"log-match", capped by the time left
        pattern: "log-match" only: the substring, or with `regex` the regular expression, to look for
        regex: "log-match" only: treat `pattern` as a regular expression
        host: the host label to target, or None for the default

    Returns:
        dict: {"container", "until", "met", "timed_out", "status_code", "error", "health", "status",
            "matched_line", "waited_seconds"}

    Raises:
        ToolInputError: a negative timeout, a non-positive poll interval, or "log-match" without a pattern
        requests.exceptions.ConnectionError: the daemon connection failed for a reason other than the wait's
            own read timeout
    """
    if timeout_seconds < 0:
        raise ToolInputError(f"timeout_seconds must be >= 0, got {timeout_seconds}.")
    if until in ("healthy", "log-match") and poll_interval <= 0:
        raise ToolInputError(f"poll_interval must be > 0, got {poll_interval}.")
    if until == "log-match" and not pattern:
        raise ToolInputError("`pattern` is required when until='log-match'.")
    container = _get_client(host).containers.get(id_or_name)
    start = time.monotonic()
    if until not in ("healthy", "log-match") and math.ceil(timeout_seconds) == 0:
        # A zero timeout means check once, as for every other kind. The daemon's wait cannot express it:
        # requests refuses a zero timeout with a builtin ValueError. A next exit has not happened yet, and
        # a container just fetched has not been removed, so only "not-running" can already be met.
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
        try:
            # The daemon wait takes whole seconds; round up so a small fractional timeout still
            # waits (int() would truncate 0.5 to an immediate 0s timeout).
            result = cast(
                dict,
                container.wait(
                    timeout=math.ceil(timeout_seconds),
                    condition=cast(Literal["not-running", "next-exit", "removed"], until),
                ),
            )
        except requests.exceptions.ReadTimeout:
            return _wait_result(id_or_name, until, met=False, start=start, timed_out=True)
        except requests.exceptions.ConnectionError as exc:
            # The Engine sends the wait's response headers at once and the body only when the condition
            # is met, so the bound usually expires mid-body. requests reports that as its generic
            # ConnectionError wrapping urllib3's ReadTimeoutError, not as ReadTimeout (requests/models.py,
            # iter_content). Only that cause is a timeout; any other connection failure is real and
            # propagates.
            if not (exc.args and isinstance(exc.args[0], urllib3.exceptions.ReadTimeoutError)):
                raise
            return _wait_result(id_or_name, until, met=False, start=start, timed_out=True)
        return _wait_result(
            id_or_name,
            until,
            met=True,
            start=start,
            status_code=result.get("StatusCode"),
            error=(result.get("Error") or {}).get("Message") if isinstance(result.get("Error"), dict) else None,
        )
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
            time.sleep(min(poll_interval, remaining))
    # "log-match"
    matcher = (lambda line: re.search(cast(str, pattern), line)) if regex else (lambda line: pattern in line)
    while True:
        output = container.logs(stdout=True, stderr=True, stream=False, tail=_LOG_MATCH_TAIL_LINES)
        text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
        for line in reversed(text.splitlines()):
            if matcher(line):
                return _wait_result(id_or_name, until, met=True, start=start, matched_line=line)
        container.reload()
        status = (container.attrs.get("State", {}) or {}).get("Status")
        if status in ("exited", "dead"):
            # Stopped without ever matching - no further logs will arrive, don't poll to the timeout.
            return _wait_result(id_or_name, until, met=False, start=start, status=status)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _wait_result(id_or_name, until, met=False, start=start, timed_out=True, status=status)
        # Bound the sleep by the time left so a large poll_interval can't push past the timeout.
        time.sleep(min(poll_interval, remaining))


def container_export(  # noqa: DOC101,DOC103
    id_or_name: str,
    dest_path: str,
    overwrite: bool = False,
    host: str | None = None,
) -> dict:
    """
    Export a container's filesystem as a tar archive written to a file on the server host.

    The tar is a flat filesystem snapshot with no image metadata or layers - use `image_save` for
    an archive that `image_load` can restore, and `container_archive_get` for a single file or
    directory. The archive streams straight to disk (no byte cap), so it handles large containers -
    the file is written by the server's user, `~` is expanded, and an existing file is refused
    unless `overwrite=True`.

    Args:
        dest_path: Destination path on the server host
        overwrite: Replace dest_path if it already exists

    Returns:
        dict: {"path": <resolved path>, "bytes_written": int}
    """
    container = _get_client(host).containers.get(id_or_name)
    path, written = stream_to_file(cast(Iterable[bytes], container.export()), dest_path, overwrite=overwrite)
    return {"path": str(path), "bytes_written": written}


def container_archive_get(  # noqa: DOC101,DOC103
    id_or_name: str, path: str, max_bytes: int = MAX_PAYLOAD_BYTES, host: str | None = None
) -> dict:
    """
    Retrieve a file or directory from a container as a tar archive, returned in band.

    In-band bytes are capped (default 32 MiB) because MCP base64-encodes them;
    `container_archive_get_to_file` streams to a host path instead.

    Args:
        path: Path inside the container
        max_bytes: Abort with ToolInputError if the archive exceeds this many bytes (defaults to 32 MiB)

    Returns:
        dict: Mapping with archive (bytes) and stat (dict) keys
    """
    container = _get_client(host).containers.get(id_or_name)
    stream, stat = container.get_archive(path)
    return {"archive": join_bounded(stream, max_bytes, f"archive of {id_or_name}:{path}"), "stat": stat}


def container_archive_get_to_file(  # noqa: DOC101,DOC103
    id_or_name: str, path: str, dest_path: str, overwrite: bool = False, host: str | None = None
) -> dict:
    """
    Retrieve a file or directory from a container as a tar archive written to a file on the server host.

    File-writing variant of `container_archive_get` - prefer it for anything large, since in-band
    bytes are base64-encoded by MCP. For the whole filesystem use `container_export`. Streams
    straight to disk (no in-band byte cap). The file is written by the server's user; `~` is
    expanded and an existing file is refused unless `overwrite=True`.

    Args:
        path: Path inside the container
        dest_path: Destination path on the server host for the tarball
        overwrite: Replace dest_path if it already exists

    Returns:
        dict: {"path": <resolved path>, "bytes_written": int, "stat": dict}
    """
    container = _get_client(host).containers.get(id_or_name)
    stream, stat = container.get_archive(path)
    written_path, written = stream_to_file(stream, dest_path, overwrite=overwrite)
    return {"path": str(written_path), "bytes_written": written, "stat": stat}


def container_archive_put(  # noqa: DOC101,DOC103,DOC501,DOC503
    id_or_name: str,
    path: str,
    data: bytes | None = None,
    from_file: str | None = None,
    host: str | None = None,
) -> bool:
    """
    Upload a tar archive to a path inside a container, from in-band bytes or a file on the server host.

    Inverse of `container_archive_get`: the archive is extracted at `path` inside the container.
    Pass exactly one of `data` (tar bytes in band) or `from_file` (a path on the server host, streamed
    straight to the daemon - preferred for large archives, since in-band bytes are base64-encoded by
    MCP). `from_file` is read by the server's user; `~` is expanded.

    Args:
        path: Destination path inside the container (must already exist)
        data: Tar archive bytes; exactly one of data/from_file
        from_file: Path on the server host to the tar archive to upload; exactly one of data/from_file

    Returns:
        bool: True if the upload succeeded
    """
    if (data is None) == (from_file is None):
        raise ToolInputError("Pass exactly one of `data` (in-band tar bytes) or `from_file` (a server-host path).")
    container = _get_client(host).containers.get(id_or_name)
    if data is not None:
        return container.put_archive(path, data)
    with open_host_read_file(cast(str, from_file)) as handle:
        return container.put_archive(path, handle)
