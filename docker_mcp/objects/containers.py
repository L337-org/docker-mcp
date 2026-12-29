"""What a client is shown of a container, made from what Docker says of it."""

import re
import shlex
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Any, Literal, NotRequired, Required, TypedDict, cast

from pydantic import Field

from docker_mcp._words import age, belongs_to, image_name, moment, own_labels, readable_size, short_id, written
from docker_mcp.backend._utils import drop_none
from docker_mcp.backend.containers import RUNNING


class Limits(TypedDict, total=False):  # noqa: DOC601,DOC603
    """The limits set on a container; one that is not set is absent."""

    memory_bytes: int
    memory: str
    memory_and_swap: Annotated[str, Field(description="The two together")]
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
    state_age: Annotated[str, Field(description="How long it has been running, or ago it stopped")]
    status: Annotated[str, Field(description="How it is, and why, in words")]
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
    environment: Annotated[list[str], Field(description="Without PATH where it is Docker's usual one")]
    other_settings: Annotated[dict[str, Any], Field(description="Not the default, by Docker's name for each")]
    raw: Annotated[dict[str, Any], Field(description="From Docker's own document")]


# What a row has, from the list Docker gives without inspecting each container.
ROW_FIELDS = ("name", "id", "image", "state", "state_age", "exit_code", "health", "ports", "networks", "project")
ROW_FIELDS += ("service",)


class HealthCheck(TypedDict):  # noqa: DOC601,DOC603
    """One run of a container's health check."""

    at: NotRequired[str]
    exit_code: int
    output: NotRequired[str]


class Usage(TypedDict, total=False):  # noqa: DOC601,DOC603
    """What a running container is using, as `docker stats` works it out."""

    cpu_percent: Annotated[float, Field(description="100 is one CPU fully used")]
    memory_used_bytes: int
    memory_used: str
    memory_limit_bytes: int
    memory_limit: str
    memory_percent: float
    network_received: Annotated[str, Field(description="Absent, as the next three are, when it is nothing")]
    network_sent: str
    disk_read: str
    disk_written: str
    processes: int


class ContainerEvent(TypedDict, total=False):  # noqa: DOC601,DOC603
    """Something that happened to a container."""

    at: Required[str]
    event: Required[str]
    times: Annotated[int, Field(description="How many times running, the last at `last_at`")]
    last_at: str


# What Docker's own document and the summary both have, by names that differ only in case.
IN_BOTH = ("Id", "Name", "Image", "State", "Mounts")
# The Engine's filters for a container list (its API reference, `ContainerList`), and the states it accepts.
LIST_FILTERS = frozenset(
    "ancestor annotation before expose exited health id isolation is-task label name network publish since status "
    "volume".split()
)
ContainerState = Literal["created", "restarting", "running", "removing", "paused", "exited", "dead"]
_STATUS_TEXT = re.compile(
    r"(?:Up |(?:Exited|Restarting) \((?P<code>\d+)\) )(?P<age>.+?)(?: ago)?(?: \((?P<note>[^)]*)\))?$"
)
_HEALTH_NOTES = {"healthy": "healthy", "unhealthy": "unhealthy", "health: starting": "starting"}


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


def row(entry: dict[str, Any]) -> Container:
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
    own = next((name for name in names if name.count("/") == 1), names[0] if names else short_id(entry["Id"]))
    return cast(
        Container,
        {
            "name": own.lstrip("/"),
            "id": short_id(entry["Id"]),
            "image": image_name(entry.get("Image") or ""),
            "state": entry.get("State"),
            **drop_none(
                state_age=f"{status['age']}{' ago' if code else ''}" if status else None,
                exit_code=int(code) if code else None,
                health=_HEALTH_NOTES.get(status["note"] or "") if status else None,
            ),
            "ports": _without_ipv6_twins(ports),
            "networks": _addresses((entry.get("NetworkSettings") or {}).get("Networks")),
            **belongs_to(entry.get("Labels") or {}),
        },
    )


def _limits(config: dict[str, Any]) -> Limits:
    limits: dict[str, Any] = {}
    if memory := config.get("Memory"):
        limits |= {"memory_bytes": memory, "memory": readable_size(memory)}
        # Shown because Docker refuses to raise the memory above it.  0 is a host that does not limit swap.
        if swap := config.get("MemorySwap"):
            limits["memory_and_swap"] = "unlimited" if swap < 0 else readable_size(swap)
    if nano := config.get("NanoCpus"):
        limits["cpus"] = nano / 1e9
    elif (quota := config.get("CpuQuota") or 0) > 0:
        limits["cpus"] = quota / (config.get("CpuPeriod") or 100_000)
    if cpuset := config.get("CpusetCpus"):
        limits["cpuset"] = cpuset
    if (pids := config.get("PidsLimit") or 0) > 0:
        limits["pids"] = pids
    return cast(Limits, limits)


# Settings the summary has already, or that say nothing of what was asked for: the daemon's own choice, or the image's.
# Those whose value may still say something are looked at below.
_NO_OTHER = frozenset(
    "Binds Mounts PortBindings RestartPolicy Memory MemorySwap NanoCpus CpuQuota CpuPeriod CpusetCpus PidsLimit "
    "ContainerIDFile ConsoleSize CgroupnsMode MaskedPaths ReadonlyPaths "
    "User Env Cmd Image WorkingDir Labels Volumes ExposedPorts OnBuild Shell ArgsEscaped "
    "AttachStdin AttachStdout AttachStderr StdinOnce".split()
)
# Those Docker leaves blank unless they are set, so that nothing is a value too.
_BLANK_UNLESS_SET = ("Init", "MemorySwappiness", "StopTimeout")
_DEFAULTS = {"ShmSize": 64 * 1024 * 1024, "Runtime": "runc", "StopSignal": "SIGTERM", "Isolation": "default"}


def _other_settings(attrs: dict[str, Any]) -> dict[str, Any]:
    # By what is left out and not by what is put in, so that a setting Docker adds is shown.
    config, host_config = attrs.get("Config") or {}, attrs.get("HostConfig") or {}
    found = {
        key: value
        for key, value in {**host_config, **config}.items()
        if key not in _NO_OTHER
        and value != _DEFAULTS.get(key)
        and (value or (key in _BLANK_UNLESS_SET and value is not None))
    }
    network = str(found.pop("NetworkMode", ""))
    # Any other is among its networks.
    if network.startswith("container:"):
        found["NetworkMode"] = network
    # One that has the network of the host, or of another container, has its name too.
    if attrs["Id"].startswith(found.get("Hostname", "")) or network == "host" or network.startswith("container:"):
        found.pop("Hostname", None)
    if found.get("IpcMode") in ("private", "shareable"):
        del found["IpcMode"]
    # Which driver is the daemon's default is not known here.  These two are the usual ones, and read alike.
    logging = found.get("LogConfig") or {}
    if not logging.get("Config") and logging.get("Type") in (None, "", "json-file", "local"):
        found.pop("LogConfig", None)
    if host_config.get("CgroupnsMode") == "host":
        found["CgroupnsMode"] = "host"
    # Empty is what `systempaths=unconfined` makes of it, where the default is a list.  In words, as a result leaves
    # out what is empty.
    if host_config.get("MaskedPaths") == []:
        found["MaskedPaths"] = "none"
    return found | _on_networks(attrs)


def _on_networks(attrs: dict[str, Any]) -> dict[str, Any]:
    # What it was given on its networks: a fixed address, options, and names besides those it has anyway.
    networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
    labels = (attrs.get("Config") or {}).get("Labels") or {}
    own = {(attrs.get("Name") or "").lstrip("/"), short_id(attrs["Id"]), belongs_to(labels).get("service")}
    given: dict[str, dict[str, Any]] = {}
    for name, each in networks.items():
        each = dict(each or {}, Aliases=[alias for alias in (each or {}).get("Aliases") or [] if alias not in own])
        for setting in ("IPAMConfig", "DriverOpts", "GwPriority", "Aliases"):
            if value := each.get(setting):
                given.setdefault(setting, {})[name] = value
    return given


def _ports_to_be(attrs: dict[str, Any]) -> list[str]:
    # Docker has a container's ports only while it runs, so of any other what it was asked to publish is told.
    bindings = (attrs.get("HostConfig") or {}).get("PortBindings") or {}
    asked = [
        _published(binding["HostIp"], binding.get("HostPort") or "any", private)
        if binding.get("HostIp")
        else f"{binding.get('HostPort') or 'any'}->{private}"
        for private, given in bindings.items()
        for binding in given or []
    ]
    return asked + [port for port in (attrs.get("Config") or {}).get("ExposedPorts") or {} if port not in bindings]


# What Docker sets where the image and the caller do not.
_USUAL_PATH = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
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


def summary(attrs: dict[str, Any]) -> Container:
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
    started, finished = moment(state.get("StartedAt")), moment(state.get("FinishedAt"))
    policy = host_config.get("RestartPolicy") or {}
    retries = policy.get("MaximumRetryCount")
    restarts = policy.get("Name") not in (None, "", "no")
    labels = config.get("Labels") or {}
    ports = [
        _published(binding["HostIp"], binding["HostPort"], private) if binding else private
        for private, bindings in (settings.get("Ports") or {}).items()
        for binding in bindings or [None]
    ]
    found = {
        "name": (attrs.get("Name") or short_id(attrs["Id"])).lstrip("/"),
        "id": short_id(attrs["Id"]),
        "image": image_name(config.get("Image") or ""),
        "state": status,
        "state_age": age(started) if running else finished and f"{age(finished)} ago",
        # Docker reports exit code 0 for a container that has never exited.
        "exit_code": None if running or started is None and not state.get("ExitCode") else state.get("ExitCode"),
        "health": (state.get("Health") or {}).get("Status"),
        "ports": _without_ipv6_twins(ports if running else _ports_to_be(attrs)),
        "networks": _addresses(settings.get("Networks")),
        **belongs_to(labels),
        "error": state.get("Error") or None,
        "oom_killed": state.get("OOMKilled") or None,
        "created_at": written(moment(attrs.get("Created"))),
        "started_at": written(started),
        "finished_at": written(finished),
        # Without a policy Docker never restarts it, so there is nothing to count.
        "restart_count": attrs.get("RestartCount") if restarts else None,
        "restart_policy": f"{policy['Name']}{f':{retries}' if retries else ''}" if restarts else None,
        "command": shlex.join(filter(None, [attrs.get("Path"), *(attrs.get("Args") or [])])),
        # Docker leaves it blank for root, which is worth saying where a permission is denied.
        "user": config.get("User") or (None if attrs.get("Platform") == "windows" else "root"),
        "working_dir": None if config.get("WorkingDir") in ("", "/") else config.get("WorkingDir"),
        "mounts": _mounts(attrs),
        "limits": _limits(host_config),
        "labels": own_labels(labels),
        "environment": [each for each in config.get("Env") or [] if each != _USUAL_PATH],
        "other_settings": _other_settings(attrs),
    }
    if found["health"] == "none":
        found["health"] = None
    return cast(Container, drop_none(**found))


def volumes(attrs: dict[str, Any]) -> list[str]:
    """The volumes mounted in a container, by the whole names Docker finds them by.

    Args:
        attrs: its inspect document

    Returns:
        list: the names
    """
    return [mount["Name"] for mount in attrs.get("Mounts") or [] if mount.get("Type") == "volume" and mount.get("Name")]


# Where the summary has what each argument of `run` sets.  Any other is among `other_settings`.
_SHOWN_AS = {
    **{"command": "command", "entrypoint": "command", "environment": "environment", "ports": "ports"},
    **{"volumes": "mounts", "mounts": "mounts", "tmpfs": "mounts", "network": "networks", "labels": "labels"},
    **{"mem_limit": "limits", "cpus": "limits", "memswap_limit": "limits", "cpuset_cpus": "limits"},
    **{"pids_limit": "limits", "restart_policy": "restart_policy", "user": "user", "working_dir": "working_dir"},
}


def _names_in(given: Any) -> set[str]:
    # Of an environment or of labels, each of which docker-py takes as a dict or a list.
    return {str(item).partition("=")[0] for item in given or ()}


def settings(container: Container, given: dict[str, Any]) -> dict[str, Any]:
    """What a container was made with, as Docker has it, of what was asked for.

    Args:
        container: its summary
        given: the arguments it was made with, by docker-py's names

    Returns:
        dict: the summary's fields that show those, with only the labels and the environment that were given
    """
    wanted = {_SHOWN_AS.get(name, "other_settings") for name in given}
    found: dict[str, Any] = {key: value for key, value in container.items() if key in wanted and value}
    if "environment" in found:
        names = _names_in(given.get("environment"))
        found["environment"] = [each for each in found["environment"] if each.partition("=")[0] in names]
    if "labels" in found:
        names = _names_in(given.get("labels"))
        found["labels"] = {key: value for key, value in found["labels"].items() if key in names}
    return found


def state_in_words(attrs: dict[str, Any] | None) -> str:
    """A container's state in a word, with the exit code of its last run where it has ended.

    Args:
        attrs: its inspect document, or None when it is gone

    Returns:
        str: such as "running", "exited (0)" or "removed"
    """
    if attrs is None:
        return "removed"
    state = attrs.get("State") or {}
    status = state.get("Status") or "unknown"
    # One that has never run has no exit code, unless running it is what failed.
    ended = status in ("exited", "dead", "restarting", "removing") or (status == "created" and state.get("ExitCode"))
    return f"{status} ({state.get('ExitCode') or 0})" if ended else status


def running_now(attrs: dict[str, Any]) -> bool:
    """Whether a container is running, paused or between restarts.

    Args:
        attrs: its inspect document

    Returns:
        bool: True when it is
    """
    return (attrs.get("State") or {}).get("Status") in RUNNING


def started_at(attrs: dict[str, Any]) -> datetime | None:
    """When a container was last started.

    Args:
        attrs: its inspect document

    Returns:
        datetime or None: the time in UTC, or None if it never was
    """
    return moment((attrs.get("State") or {}).get("StartedAt"))


def is_running(container: Container) -> bool:
    """Whether `docker ps` would show a container without being asked for all of them.

    Args:
        container: the container

    Returns:
        bool: True when it is running, paused or restarting
    """
    return container.get("state") in RUNNING


def health_checks(attrs: dict[str, Any]) -> list[HealthCheck]:
    """A container's last health checks, of which Docker keeps five.

    Args:
        attrs: its inspect document

    Returns:
        list: the checks, oldest first
    """
    return [
        {
            "at": written(moment(check.get("End"))) or "",
            "exit_code": check.get("ExitCode") or 0,
            "output": (check.get("Output") or "").strip(),
        }
        for check in ((attrs.get("State") or {}).get("Health") or {}).get("Log") or []
    ]


def usage(sample: dict[str, Any]) -> Usage:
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

    moved_sizes = {
        "network_received": sum(interface.get("rx_bytes") or 0 for interface in interfaces),
        "network_sent": sum(interface.get("tx_bytes") or 0 for interface in interfaces),
        "disk_read": moved("read"),
        "disk_written": moved("write"),
    }
    figures: dict[str, Any] = {
        "cpu_percent": round(busy / elapsed * online * 100, 2) if min(busy, elapsed) > 0 else 0.0
    }
    for name, size in {"memory_used": in_use, "memory_limit": limit}.items():
        figures |= {f"{name}_bytes": size, name: readable_size(size)}
    figures |= {name: readable_size(size) for name, size in moved_sizes.items() if size}
    figures["memory_percent"] = round(in_use / limit * 100, 1) if limit else 0.0
    figures["processes"] = (sample.get("pids_stats") or {}).get("current") or 0
    return cast(Usage, figures)


def processes(table: dict[str, Any]) -> list[dict[str, str]]:
    """The processes in a container.

    Args:
        table: what `ps` printed, as Docker gives it

    Returns:
        list: each process, by the column names `ps` printed
    """
    titles = table.get("Titles") or []
    return [dict(zip(titles, row, strict=False)) for row in table.get("Processes") or []]


_CHANGES = {0: "changed", 1: "added", 2: "deleted"}


def changes(found: list[dict[str, Any]]) -> list[str]:
    """What a container has changed in its own file system.

    Args:
        found: Docker's list of changes

    Returns:
        list: "added", "changed" or "deleted", then the path, for each
    """
    return [f"{_CHANGES[change['Kind']]} {change['Path']}" for change in found]
