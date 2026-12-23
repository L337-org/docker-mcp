"""Tools for containers."""

from docker_mcp.backend import containers as backend
from docker_mcp.server import tool

container_run = tool()(backend.container_run)
container_create = tool()(backend.container_create)
container_inspect = tool()(backend.container_inspect)
container_list = tool()(backend.container_list)
container_prune = tool()(backend.container_prune)
container_start = tool()(backend.container_start)
container_stop = tool()(backend.container_stop)
container_restart = tool()(backend.container_restart)
container_kill = tool()(backend.container_kill)
container_pause = tool()(backend.container_pause)
container_unpause = tool()(backend.container_unpause)
container_remove = tool()(backend.container_remove)
container_logs = tool()(backend.container_logs)
container_stats = tool()(backend.container_stats)
container_top = tool()(backend.container_top)
container_exec = tool()(backend.container_exec)
container_commit = tool()(backend.container_commit)
container_diff = tool()(backend.container_diff)
container_rename = tool()(backend.container_rename)
container_update = tool()(backend.container_update)
container_export = tool()(backend.container_export)
container_archive_get = tool()(backend.container_archive_get)
container_archive_get_to_file = tool()(backend.container_archive_get_to_file)
container_archive_put = tool()(backend.container_archive_put)
