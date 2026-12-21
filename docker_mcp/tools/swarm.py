"""Tools for the Swarm cluster itself: forming one, joining and leaving it, and its unlock key."""

# library of mcp tools relating to docker swarm

from docker_mcp.exceptions import RemoteFailureError
from docker_mcp.server import tool
from docker_mcp.tools._utils import drop_none
from docker_mcp.tools.system import _get_client


@tool()
def swarm_init(  # noqa: DOC101,DOC103
    advertise_addr: str | None = None,
    listen_addr: str = "0.0.0.0:2377",
    force_new_cluster: bool = False,
    default_addr_pool: list | None = None,
    subnet_size: int | None = None,
    data_path_addr: str | None = None,
    data_path_port: int | None = None,
    name: str | None = None,
    labels: dict | None = None,
    autolock_managers: bool | None = None,
    log_driver: dict | None = None,
    host: str | None = None,
) -> str:
    """
    Initialize a new swarm, making this Engine its first manager node.

    Fails if the Engine is already part of a swarm - call `swarm_leave` first to reset it.
    `advertise_addr` only needs setting when the host has multiple network interfaces or is
    behind NAT (otherwise it is auto-detected); it must be reachable by every other node
    that will join. To add more nodes afterwards, retrieve join tokens with
    `swarm_join_tokens` and call `swarm_join` on each one. Set `autolock_managers=True` to
    require the unlock key (`swarm_unlock_key`) on every manager restart - store that key
    securely immediately, since it is only shown once autolock is enabled.

    Args:
        name: Name for the swarm cluster itself, not for the node running init
        advertise_addr: Externally reachable address advertised to other nodes
        listen_addr: Listen address used for inter-manager communication
        force_new_cluster: Force a new single-node cluster from this node's current state (disaster recovery when a
            majority of managers is lost)
        default_addr_pool: IP address pools for swarm overlay networks
        subnet_size: Prefix length of each network carved from the default address pool, e.g. 24
        data_path_addr: Address or interface for data-path (VXLAN) traffic, e.g. "192.168.1.1" or "eth0"
        data_path_port: UDP port for data-path traffic, 1024-49151 (the daemon's default is 4789)
        labels: Labels to set on the swarm
        autolock_managers: Require the unlock key after every manager restart
        log_driver: Default log driver for tasks, as {"Name": "json-file", "Options": {...}}

    Returns:
        str: The node id of the newly created swarm manager
    """
    kwargs: dict = {
        "listen_addr": listen_addr,
        "force_new_cluster": force_new_cluster,
        **drop_none(
            advertise_addr=advertise_addr,
            default_addr_pool=default_addr_pool,
            subnet_size=subnet_size,
            data_path_addr=data_path_addr,
            data_path_port=data_path_port,
            name=name,
            labels=labels,
            autolock_managers=autolock_managers,
            log_driver=log_driver,
        ),
    }
    return _get_client(host).swarm.init(**kwargs)


@tool()
def swarm_join(  # noqa: DOC101,DOC103
    remote_addrs: list,
    join_token: str,
    listen_addr: str = "0.0.0.0:2377",
    advertise_addr: str | None = None,
    data_path_addr: str | None = None,
    host: str | None = None,
) -> bool:
    """
    Join this Engine to an existing swarm as a worker or manager.

    Fails if the Engine is already part of a swarm. Whether this node joins as a worker or
    a manager is determined entirely by which token is passed - `join_token` must be one of
    the two tokens from `swarm_join_tokens`, called against any existing manager. `advertise_addr`
    only needs setting when this host has multiple network interfaces or is behind NAT
    (otherwise it is auto-detected from the interface used to reach `remote_addrs`); it must
    be reachable by every other node in the swarm.

    Args:
        remote_addrs: Address(es) of existing swarm managers to connect to
        join_token: The worker or manager join token (from `swarm_join_tokens`) - determines the role this node joins as
        listen_addr: Listen address for inter-manager communication
        advertise_addr: Externally reachable address advertised to other nodes
        data_path_addr: Address or interface for data-path (VXLAN) traffic, e.g. "192.168.1.1" or "eth0"

    Returns:
        bool: True after the engine joins the swarm
    """
    kwargs: dict = {
        "remote_addrs": remote_addrs,
        "join_token": join_token,
        "listen_addr": listen_addr,
        **drop_none(advertise_addr=advertise_addr, data_path_addr=data_path_addr),
    }
    return _get_client(host).swarm.join(**kwargs)


@tool()
def swarm_leave(force: bool = False, host: str | None = None) -> bool:  # noqa: DOC101,DOC103
    """
    Leave the current swarm.

    The daemon's service tasks are rescheduled to the remaining nodes. A manager refuses to leave
    without force=True, since leaving can break raft quorum. The departed node lingers as "down"
    in `node_list` until a manager runs `node_remove`.

    Args:
        force: Force leave even if the node is a manager

    Returns:
        bool: True after leaving the swarm
    """
    return _get_client(host).swarm.leave(force=force)


@tool()
def swarm_update(  # noqa: DOC101,DOC103,DOC501,DOC503
    rotate_worker_token: bool = False,
    rotate_manager_token: bool = False,
    rotate_manager_unlock_key: bool = False,
    updates: dict | None = None,
    host: str | None = None,
) -> bool:
    """
    Update swarm-wide settings: the single home for join-token rotation and cluster spec changes.

    Must be called on a swarm manager node. Token rotation invalidates the old join token
    immediately - nodes that have not yet joined using the old token must use the new one.
    Existing joined nodes are unaffected. Use `swarm_join_tokens` to retrieve the new
    tokens after rotation. Rotating the unlock key requires all managers to be re-unlocked
    on restart with the new key; retrieve it immediately via `swarm_unlock_key`. Rotation and
    `updates` are independent and may be combined in one call; `swarm_init` sets these same
    fields when the swarm is first created, and `swarm_inspect` reads the current values back.

    The Engine replaces the whole cluster spec on every update, so this reads the current spec
    first and resubmits it, merging `updates` over it - omitting `updates` therefore changes
    nothing but the requested rotation.

    Args:
        rotate_worker_token: Issue a new worker join token, invalidating the current one
        rotate_manager_token: Issue a new manager join token, invalidating the current one
        rotate_manager_unlock_key: Issue a new autolock unlock key for manager restart
        updates: Engine SwarmSpec fields to change, merged over the current spec one top-level key at a time, so a named
            block is replaced whole rather than field by field: keys are "Name", "Labels", "Orchestration", "Raft",
            "Dispatcher", "CAConfig", "EncryptionConfig" and "TaskDefaults", e.g. {"EncryptionConfig":
            {"AutoLockManagers": True}} to turn manager autolock on. Read the current blocks from `swarm_inspect`

    Returns:
        bool: True after the update completes
    """
    client = _get_client(host)
    swarm = client.swarm
    # `POST /swarm/update` replaces the cluster spec outright: the Engine's own note on the handler
    # is "client should provide the complete spec of the swarm, including Name and Labels. If a
    # field is specified with 0 or nil, then the default value will be used", so anything left out
    # is reset. Read the live spec and send it back, which is what `docker swarm update` itself does.
    swarm.reload()
    spec = {**(swarm.attrs.get("Spec") or {}), **(updates or {})}
    # `Version.Index` is the optimistic-concurrency token the endpoint requires, and the reload above
    # is what keeps it current. Taken from the inspect document rather than the `swarm.version`
    # property, which returns this same value but is typed `str | None` by typeshed - contradicting
    # `update_swarm(version: int)` in that same stub set.
    version = (swarm.attrs.get("Version") or {}).get("Index")
    if not isinstance(version, int):
        raise RemoteFailureError(
            "Swarm inspect returned no Version.Index, so the update cannot be version-guarded. "
            "Check `swarm_inspect` - this node may not be a swarm manager."
        )
    # Stays on the low-level `client.api`, and deliberately: the high-level `Swarm.update()` builds
    # the outgoing spec from *docker-py kwargs* via `create_swarm_spec`, so it cannot resubmit the
    # daemon's own spec document. Called with no spec kwargs it sends exactly
    # {"CAConfig": {"NodeCertExpiry": 7776000000000000}} (verified against docker-py 7.2.0) - which,
    # against a replace-semantics endpoint, silently clears manager autolock, cluster labels, the
    # default task log driver and any Raft/Orchestration/Dispatcher tuning. Round-tripping the
    # document through its kwargs would also be lossy (`SwarmSpec` drops the whole `Raft` block
    # unless one of its five values is truthy, and knows nothing of Engine fields added later), so
    # the documented `APIClient.update_swarm` is the only faithful path.
    client.api.update_swarm(
        version=version,
        swarm_spec=spec,
        rotate_worker_token=rotate_worker_token,
        rotate_manager_token=rotate_manager_token,
        rotate_manager_unlock_key=rotate_manager_unlock_key,
    )
    return True


@tool()
def swarm_inspect(host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Inspect the swarm this daemon belongs to (id, spec, CA info).

    Works on a manager node only. Cluster-level configuration - for per-node state use
    `node_list`. The join tokens are left out, because a manager token lets its holder join
    with full control; `swarm_join_tokens` returns them when they are wanted.

    Returns:
        dict: The swarm's attrs, as returned by the daemon's swarm inspect endpoint, without `JoinTokens`
    """
    swarm = _get_client(host).swarm
    swarm.reload()
    return {key: value for key, value in swarm.attrs.items() if key != "JoinTokens"}


@tool()
def swarm_unlock(key: str, host: str | None = None) -> bool:  # noqa: DOC101,DOC103
    """
    Unlock a manager node that is locked after restart due to autolock being enabled.

    When autolock is enabled (via `swarm_init` or `swarm_update`), manager nodes require
    the unlock key after every restart before they can rejoin the swarm and resume
    scheduling. Must be called on the locked manager node directly. Retrieve the current
    unlock key with `swarm_unlock_key` from any unlocked manager - store it securely
    when enabling autolock. A locked node cannot serve API requests and cannot return its
    own key while locked; other unlocked managers in the swarm can still serve the key.
    Once unlocked the manager resumes automatically.

    Args:
        key: The swarm unlock key (from `swarm_unlock_key`)

    Returns:
        bool: True after the swarm is unlocked
    """
    return _get_client(host).swarm.unlock(key)


@tool()
def swarm_unlock_key(host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Return the swarm's current unlock key.

    The key only serves a purpose when autolock is enabled (see `swarm_init`'s /
    `swarm_update`'s `autolock_managers` / `rotate_manager_unlock_key`). Must be called
    against an unlocked manager - a locked manager cannot serve API requests, including
    this one. Feed the result's key to `swarm_unlock` to unlock a manager after restart.
    Treat the key as a sensitive credential.

    Returns:
        dict: {"UnlockKey": <the current unlock key>}
    """
    return _get_client(host).swarm.get_unlock_key()


def _read_join_tokens(swarm: object) -> dict:
    """Pull the {Worker, Manager} join tokens out of a (freshly reloaded) swarm's raw attrs.

    Args:
        swarm: a freshly reloaded swarm object, for its raw attrs

    Returns:
        dict: the ``Worker`` and ``Manager`` join tokens
    """
    tokens = getattr(swarm, "attrs", {}).get("JoinTokens", {})
    return {"Worker": tokens.get("Worker"), "Manager": tokens.get("Manager")}


@tool()
def swarm_join_tokens(host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Return the swarm's worker and manager join tokens.

    These are the tokens a new node passes to `swarm_join` - without one, `swarm_join` cannot be
    called, so this closes the init -> join loop. The tokens are secret bearer credentials (anyone
    holding the manager token can join as a manager); treat the result as sensitive and avoid logging
    it. Reads `swarm.attrs["JoinTokens"]` after a reload, so it always reflects the current tokens.

    Returns:
        dict: {"Worker": <worker join token>, "Manager": <manager join token>}
    """
    swarm = _get_client(host).swarm
    swarm.reload()
    return _read_join_tokens(swarm)
