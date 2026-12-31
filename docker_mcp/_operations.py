"""What each operation does to state, and which hosts accept it.

An operation is one action on one kind of object, named `<object>_<action>`: `container_remove` is the action
`remove` of the tool `container_write`.  The rules that depend on what a call does go by that name: which tools the
switches leave out, which hosts refuse a call, and in `docker_mcp/redaction/` how its arguments and result are
treated.
"""

from enum import Enum

from docker_mcp import _hosts
from docker_mcp.exceptions import HostGuardError, ToolInputError


class Effect(Enum):
    """What an operation does to state.

    Attributes:
        READ_ONLY: reads state and changes nothing.
        MUTATING: changes state without destroying anything.
        DESTRUCTIVE: removes or replaces something that cannot be recovered.
    """

    READ_ONLY = "read_only"
    MUTATING = "mutating"
    DESTRUCTIVE = "destructive"


# Every operation, auditable in one place.  A tool with an action that is not here cannot be registered, and
# tests/test_operations.py holds this to the back end and the tools in both directions.
OPERATIONS: dict[str, Effect] = {
    # system
    "system_ping": Effect.READ_ONLY,
    "system_version": Effect.READ_ONLY,
    "system_info": Effect.READ_ONLY,
    "system_df": Effect.READ_ONLY,
    "system_events": Effect.READ_ONLY,
    "system_login": Effect.MUTATING,
    "system_logout": Effect.MUTATING,
    "system_close": Effect.MUTATING,
    "system_reconnect": Effect.MUTATING,
    # containers
    "container_run": Effect.MUTATING,
    "container_create": Effect.MUTATING,
    "container_inspect": Effect.READ_ONLY,
    "container_list": Effect.READ_ONLY,
    "container_prune": Effect.DESTRUCTIVE,
    "container_start": Effect.MUTATING,
    "container_stop": Effect.MUTATING,
    "container_restart": Effect.MUTATING,
    "container_kill": Effect.DESTRUCTIVE,
    "container_pause": Effect.MUTATING,
    "container_unpause": Effect.MUTATING,
    "container_remove": Effect.DESTRUCTIVE,
    "container_logs": Effect.READ_ONLY,
    "container_stats": Effect.READ_ONLY,
    "container_top": Effect.READ_ONLY,
    "container_exec": Effect.MUTATING,
    "container_commit": Effect.MUTATING,
    "container_contents": Effect.READ_ONLY,
    "container_diff": Effect.READ_ONLY,
    "container_diagnose": Effect.READ_ONLY,
    "container_read": Effect.READ_ONLY,
    "container_rename": Effect.MUTATING,
    "container_update": Effect.MUTATING,
    "container_download": Effect.MUTATING,  # writes a file on the server host, as does an export
    "container_upload": Effect.MUTATING,
    "container_export": Effect.MUTATING,
    # operations still running, and waiting for them or for a condition
    "job_list": Effect.READ_ONLY,
    "job_wait": Effect.READ_ONLY,
    "job_cancel": Effect.MUTATING,
    # the files this server saved
    "file_list": Effect.READ_ONLY,
    "file_contents": Effect.READ_ONLY,
    "file_read": Effect.READ_ONLY,
    "file_expand": Effect.MUTATING,
    "file_keep": Effect.MUTATING,
    "file_delete": Effect.DESTRUCTIVE,
    # images
    "image_build": Effect.MUTATING,
    "image_inspect": Effect.READ_ONLY,
    "image_registry_data": Effect.READ_ONLY,
    "image_list": Effect.READ_ONLY,
    "image_pull": Effect.MUTATING,
    "image_push": Effect.MUTATING,
    "image_remove": Effect.DESTRUCTIVE,
    "image_search": Effect.READ_ONLY,
    "image_prune": Effect.DESTRUCTIVE,
    "image_load": Effect.MUTATING,
    "image_import": Effect.MUTATING,
    "image_save": Effect.MUTATING,  # can write a file on the server host (dest_path)
    "image_tag": Effect.MUTATING,
    "image_history": Effect.READ_ONLY,
    # networks
    "network_create": Effect.MUTATING,
    "network_inspect": Effect.READ_ONLY,
    "network_list": Effect.READ_ONLY,
    "network_prune": Effect.DESTRUCTIVE,
    "network_remove": Effect.DESTRUCTIVE,
    "network_connect": Effect.MUTATING,
    "network_disconnect": Effect.MUTATING,
    # volumes
    "volume_create": Effect.MUTATING,
    "volume_inspect": Effect.READ_ONLY,
    "volume_list": Effect.READ_ONLY,
    "volume_prune": Effect.DESTRUCTIVE,
    "volume_remove": Effect.DESTRUCTIVE,
    # configs
    "config_create": Effect.MUTATING,
    "config_inspect": Effect.READ_ONLY,
    "config_list": Effect.READ_ONLY,
    "config_remove": Effect.DESTRUCTIVE,
    # secrets
    "secret_create": Effect.MUTATING,
    "secret_inspect": Effect.READ_ONLY,
    "secret_list": Effect.READ_ONLY,
    "secret_remove": Effect.DESTRUCTIVE,
    # nodes
    "node_inspect": Effect.READ_ONLY,
    "node_list": Effect.READ_ONLY,
    "node_update": Effect.MUTATING,
    "node_remove": Effect.DESTRUCTIVE,
    # services
    "service_create": Effect.MUTATING,
    "service_inspect": Effect.READ_ONLY,
    "service_list": Effect.READ_ONLY,
    "service_update": Effect.MUTATING,
    "service_remove": Effect.DESTRUCTIVE,
    "service_ps": Effect.READ_ONLY,
    "service_logs": Effect.READ_ONLY,
    "service_scale": Effect.MUTATING,
    "service_rollback": Effect.MUTATING,
    # swarm
    "swarm_init": Effect.MUTATING,
    "swarm_join": Effect.MUTATING,
    "swarm_leave": Effect.DESTRUCTIVE,
    "swarm_update": Effect.MUTATING,
    "swarm_inspect": Effect.READ_ONLY,
    "swarm_unlock": Effect.MUTATING,
    "swarm_unlock_key": Effect.READ_ONLY,
    "swarm_join_tokens": Effect.READ_ONLY,
    # plugins
    "plugin_inspect": Effect.READ_ONLY,
    "plugin_install": Effect.MUTATING,
    "plugin_list": Effect.READ_ONLY,
    "plugin_configure": Effect.MUTATING,
    "plugin_disable": Effect.MUTATING,
    "plugin_enable": Effect.MUTATING,
    "plugin_remove": Effect.DESTRUCTIVE,
    "plugin_upgrade": Effect.MUTATING,
    # compose
    "compose_up": Effect.MUTATING,
    "compose_down": Effect.DESTRUCTIVE,
    "compose_ps": Effect.READ_ONLY,
    "compose_logs": Effect.READ_ONLY,
    "compose_config": Effect.READ_ONLY,
    "compose_build": Effect.MUTATING,
    "compose_pull": Effect.MUTATING,
    "compose_restart": Effect.MUTATING,
    "compose_stop": Effect.MUTATING,
    "compose_start": Effect.MUTATING,
    "compose_run": Effect.MUTATING,
    "compose_exec": Effect.MUTATING,
    "compose_list": Effect.READ_ONLY,
    "compose_images": Effect.READ_ONLY,
    "compose_port": Effect.READ_ONLY,
    "compose_top": Effect.READ_ONLY,
    "compose_cp": Effect.MUTATING,
    "compose_kill": Effect.DESTRUCTIVE,
    "compose_pause": Effect.MUTATING,
    "compose_unpause": Effect.MUTATING,
    # stack (Compose-on-Swarm; deploy via the CLI, the rest via docker-py)
    "stack_deploy": Effect.MUTATING,
    "stack_list": Effect.READ_ONLY,
    "stack_ps": Effect.READ_ONLY,
    "stack_services": Effect.READ_ONLY,
    "stack_remove": Effect.DESTRUCTIVE,
    # context
    "context_list": Effect.READ_ONLY,
    "context_inspect": Effect.READ_ONLY,
    "context_create": Effect.MUTATING,
    "context_use": Effect.MUTATING,
    "context_remove": Effect.DESTRUCTIVE,
    # buildx
    "buildx_build": Effect.MUTATING,
    "buildx_bake": Effect.MUTATING,
    "buildx_imagetools_inspect": Effect.READ_ONLY,
    "buildx_imagetools_create": Effect.MUTATING,
    "buildx_list": Effect.READ_ONLY,
    "buildx_history_list": Effect.READ_ONLY,
    "buildx_history_inspect": Effect.READ_ONLY,
    "buildx_inspect": Effect.READ_ONLY,
    "buildx_du": Effect.READ_ONLY,
    "buildx_prune": Effect.DESTRUCTIVE,
    "buildx_create": Effect.MUTATING,
    "buildx_use": Effect.MUTATING,
    "buildx_remove": Effect.DESTRUCTIVE,
    # scout
    "scout_cves": Effect.READ_ONLY,
    "scout_quickview": Effect.READ_ONLY,
    "scout_recommendations": Effect.READ_ONLY,
    "scout_compare": Effect.READ_ONLY,
    "scout_sbom": Effect.READ_ONLY,
    # registry (HTTPS, no daemon)
    "registry_tags": Effect.READ_ONLY,
    "registry_manifest": Effect.READ_ONLY,
    "registry_image_config": Effect.READ_ONLY,
    "hub_tags": Effect.READ_ONLY,
    "hub_repo_info": Effect.READ_ONLY,
    "hub_rate_limit": Effect.READ_ONLY,
}

# These act on this server's own connection to a host, not on the host.  So a read-only host accepts them, they need
# no host named, and they work while the host cannot be read.
CONNECTION_CONTROL = frozenset({"system_close", "system_reconnect", "system_login", "system_logout"})


def changes_host(operation: str) -> bool:
    """Whether an operation changes something on the host it is sent to.

    Args:
        operation: its name

    Returns:
        bool: True for one that must name its host, and that a read-only host refuses
    """
    return OPERATIONS[operation] is not Effect.READ_ONLY and operation not in CONNECTION_CONTROL


def guard(operation: str, host: str | None) -> None:
    """Refuse an operation the host does not accept.

    Args:
        operation: its name
        host: the host label the call named, or None

    Raises:
        ToolInputError: no host is named when one must be
        HostGuardError: the host is unknown, or marked `(ro)` or `(nd)` against this
    """
    known = _hosts.labels()
    if host is not None and host not in known:
        raise HostGuardError(f"unknown host {host!r}; configured hosts: {known}.")
    if not changes_host(operation):
        return
    if host is None and _hosts.is_multi():
        raise ToolInputError(f"`host` is required when multiple hosts are configured; choose one of {known}.")
    label = _hosts.resolve(host).label
    effect = OPERATIONS[operation]
    if _hosts.is_read_only(label):
        raise HostGuardError(
            f"host {label!r} is read-only (configured with the (ro) marker); refusing this {effect.value} operation. "
            "For a fully read-only server use DOCKER_MCP_SERVER_READONLY."
        )
    if effect is Effect.DESTRUCTIVE and _hosts.is_non_destructive(label):
        raise HostGuardError(
            f"host {label!r} is non-destructive (configured with the (nd) marker); refusing this {effect.value} "
            "operation. For a fully non-destructive server use DOCKER_MCP_SERVER_NO_DESTRUCTIVE."
        )
