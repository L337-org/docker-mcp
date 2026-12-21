"""Tools for networks, and for attaching containers to them."""

# library of mcp tools relating to network management

from typing import Literal

from docker_mcp.server import tool
from docker_mcp.tools._labels import managed_filter, with_provenance
from docker_mcp.tools._utils import drop_none
from docker_mcp.tools.system import _get_client


@tool()
def network_create(  # noqa: DOC101,DOC103
    name: str,
    driver: str | None = None,
    options: dict | None = None,
    ipam: dict | None = None,
    internal: bool = False,
    labels: dict | None = None,
    enable_ipv6: bool = False,
    attachable: bool | None = None,
    scope: Literal["local", "global", "swarm"] | None = None,
    ingress: bool | None = None,
    host: str | None = None,
) -> dict:
    """
    Create a network.

    The daemon default driver is `bridge` (single-host); use `overlay` for swarm-wide networks.
    Creating a network attaches nothing - connect containers afterwards with `network_connect` or
    at start via `container_run(network=...)`. Created networks carry provenance labels.
    A duplicate `name` is always rejected,
    so creating is not idempotent - check `network_list` first when the network may already exist.

    Args:
        driver: Driver name (daemon default `bridge`; `overlay` for swarm scope)
        options: Driver-specific options dict
        ipam: IPAM configuration as a dict (engine shape: {"Driver", "Config": [{"Subnet", "Gateway", ...}]})
        internal: Restrict external access
        labels: Labels to set on the network
        attachable: Allow standalone containers to attach (swarm overlay networks)
        scope: Network scope; the driver picks a sensible default when omitted
        ingress: Make this an ingress network for swarm routing-mesh

    Returns:
        dict: The created network's full inspect payload
    """
    # No `check_duplicate`: the Engine removed `CheckDuplicate` from NetworkCreateRequest at API
    # v1.44 and now rejects a duplicate name unconditionally (moby's postNetworkCreate errors on a
    # name hit before reaching the backend), so the field is dropped on unmarshal by every current
    # daemon. docker-py still puts it in the request body unconditionally, so passing it through
    # advertised an opt-out that no daemon honors. Do not re-add it.
    kwargs: dict = {
        "internal": internal,
        "enable_ipv6": enable_ipv6,
        **drop_none(
            driver=driver,
            options=options,
            ipam=ipam,
            labels=with_provenance(labels, "network_create"),
            attachable=attachable,
            scope=scope,
            ingress=ingress,
        ),
    }
    return _get_client(host).networks.create(name, **kwargs).attrs


@tool()
def network_inspect(  # noqa: DOC101,DOC103
    id_or_name: str,
    verbose: bool | None = None,
    scope: Literal["local", "global", "swarm"] | None = None,
    host: str | None = None,
) -> dict:
    """
    Return the full inspect detail for a single network.

    Includes the connected containers (`Containers`, keyed by container id, with each
    entry's assigned IP), IPAM config, and driver options. For a quick overview of many
    networks use `network_list` instead - its default (non-`greedy`) response omits the
    per-network `Containers` detail for speed. `verbose` is the swarm-overlay troubleshooting
    switch: it adds the cluster-wide `Services` breakdown that a plain inspect never carries,
    which is what shows whether the tasks on other nodes have actually joined the network.

    Args:
        verbose: Add the cluster-wide service/peer detail for an overlay network (needs daemon API v1.28+); omit on a
            single-host network, where it adds nothing
        scope: Disambiguate when the same name exists at more than one scope; omit to let the daemon choose (needs
            daemon API v1.31+)

    Returns:
        dict: Full network inspect attrs (equivalent to `docker network inspect`); with `verbose` also a `Services` map
            of service name to its tasks and peers on this network
    """
    # Both default to None and are dropped rather than forwarded, so neither version guard is
    # tripped by a caller who did not ask for one. docker-py checks each on `is not None` (verbose
    # was introduced at API v1.28, scope at v1.31), so it is a *non-None* value that raises
    # InvalidVersion: were `verbose` a plain `bool = False`, that False would trip the v1.28 guard
    # and break the plain inspect on an older daemon it has always worked on, which is why the
    # annotation is `bool | None`. A caller who does pass `scope` to a pre-v1.31 daemon gets the
    # error, and should - they asked for it.
    return _get_client(host).networks.get(id_or_name, **drop_none(verbose=verbose, scope=scope)).attrs


@tool()
def network_list(  # noqa: DOC101,DOC103
    names: list | None = None,
    ids: list | None = None,
    filters: dict | None = None,
    greedy: bool = False,
    managed_only: bool = False,
    host: str | None = None,
) -> list:
    """
    List networks.

    Valid filter keys: `driver` (driver name), `label` (key or key=value), `type`
    ("custom" or "builtin"). `names`/`ids` are a separate shorthand for filtering by name/id,
    applied in addition to `filters`. Set `greedy` to fetch each network's attrs
    individually (adds the connected-containers detail that `network_inspect` returns, at
    the cost of one extra daemon call per network) - leave it False for a fast summary list.

    Args:
        names: Network names, each an unanchored regular expression, so `web` also matches `webapp`;
            use `^web$` for one name
        ids: Network ids, matched the same way, so an id prefix finds its network
        filters: Additional server-side filters; see description for valid keys
        greedy: Fetch extended per-network details (including connected containers)
        managed_only: Only return networks created by this MCP server (filters on the docker-mcp-server.managed label);
            combines with any `filters` given

    Returns:
        list: One dict ({"Id", "Name", "Driver", "Scope", ...}) per network: summary attrs without "Containers"
            by default, full inspect attrs (adding "Containers") when greedy=True
    """
    if managed_only:
        filters = managed_filter(filters)
    kwargs: dict = {"greedy": greedy, **drop_none(names=names, ids=ids, filters=filters)}
    networks = [n.attrs for n in _get_client(host).networks.list(**kwargs)]
    if greedy:
        return networks
    # The Engine's list call returns `Containers` empty whatever is attached, which reads as "nothing on this
    # network"; it is left out so only the greedy or inspect form, which fills it, ever carries it.
    return [{key: value for key, value in network.items() if key != "Containers"} for network in networks]


@tool()
def network_prune(filters: dict | None = None, host: str | None = None) -> dict:  # noqa: DOC101,DOC103
    """
    Remove networks that have no active container endpoints.

    Built-in networks (bridge, host, none) are never removed. Only networks with zero
    connected containers are eligible. Valid filter keys: `until` (RFC3339 timestamp or
    duration - removes networks created before that point), `label` (key or key=value). Use
    `network_remove` to delete one specific network instead.

    Args:
        filters: Narrow which networks to remove; omit to remove all unused custom networks

    Returns:
        dict: {"NetworksDeleted": [...]}
    """
    return _get_client(host).networks.prune(filters=filters)


@tool()
def network_remove(id_or_name: str, host: str | None = None) -> bool:  # noqa: DOC101,DOC103
    """
    Remove a single custom network by id or name.

    Fails if any container is still attached (disconnect with `network_disconnect` or stop
    the containers first). Built-in networks (`bridge`, `host`, `none`) can never be removed
    and return an error regardless of attachment state. For bulk cleanup of every unused
    custom network at once use `network_prune` instead.

    Returns:
        bool: True after removal
    """
    _get_client(host).networks.get(id_or_name).remove()
    return True


@tool()
def network_connect(  # noqa: DOC101,DOC103
    id_or_name: str,
    container: str,
    aliases: list | None = None,
    links: list | None = None,
    ipv4_address: str | None = None,
    ipv6_address: str | None = None,
    link_local_ips: list | None = None,
    driver_opt: dict | None = None,
    mac_address: str | None = None,
    host: str | None = None,
) -> bool:
    """
    Attach a running container to an additional network without restarting it.

    Use this to give a container access to services on a network it was not started with.
    `aliases` sets extra DNS names for this container within the network (other containers
    can reach it by those names in addition to its container name). `ipv4_address` /
    `ipv6_address` assign a specific IP on the network; omit to let the driver assign one.
    `links` is a legacy feature (deprecated; prefer DNS aliases). Use `network_disconnect`
    to undo.

    Args:
        id_or_name: Network id or name to connect the container to
        container: Container id or name to attach
        aliases: Additional DNS names for this container within the network
        links: Legacy container links (deprecated)
        ipv4_address: Static IPv4 address to assign on this network
        ipv6_address: Static IPv6 address to assign on this network
        link_local_ips: Link-local IP addresses to assign
        driver_opt: Driver-specific endpoint options
        mac_address: Static MAC address for this endpoint, e.g. "02:42:ac:11:00:04"; per-network
            rather than per-container, and a driver is free to ignore it

    Returns:
        bool: True after the container is connected
    """
    network = _get_client(host).networks.get(id_or_name)
    network.connect(
        container,
        aliases=aliases,
        links=links,
        ipv4_address=ipv4_address,
        ipv6_address=ipv6_address,
        link_local_ips=link_local_ips,
        driver_opt=driver_opt,
        mac_address=mac_address,
    )
    return True


@tool()
def network_disconnect(  # noqa: DOC101,DOC103
    id_or_name: str,
    container: str,
    force: bool = False,
    host: str | None = None,
) -> bool:
    """
    Disconnect a container from a network.

    The container keeps running with its other network attachments; only this endpoint is removed
    (the reverse of `network_connect`). A network with connected containers cannot be deleted, so
    disconnect them before `network_remove`.

    Args:
        container: The container id or name to disconnect
        force: Force the disconnect; use to clear a stale endpoint (e.g. from a deleted container)

    Returns:
        bool: True after the container is disconnected
    """
    network = _get_client(host).networks.get(id_or_name)
    network.disconnect(container, force=force)
    return True
