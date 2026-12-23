"""Tools for Compose projects: their lifecycle, and inspecting what one is running."""

from docker_mcp.backend import compose as backend
from docker_mcp.server import tool

compose_up = tool()(backend.compose_up)
compose_down = tool()(backend.compose_down)
compose_ps = tool()(backend.compose_ps)
compose_logs = tool()(backend.compose_logs)
compose_config = tool()(backend.compose_config)
compose_build = tool()(backend.compose_build)
compose_pull = tool()(backend.compose_pull)
compose_restart = tool()(backend.compose_restart)
compose_stop = tool()(backend.compose_stop)
compose_start = tool()(backend.compose_start)
compose_run = tool()(backend.compose_run)
compose_exec = tool()(backend.compose_exec)
compose_images = tool()(backend.compose_images)
compose_port = tool()(backend.compose_port)
compose_top = tool()(backend.compose_top)
compose_cp = tool()(backend.compose_cp)
compose_kill = tool()(backend.compose_kill)
compose_pause = tool()(backend.compose_pause)
compose_unpause = tool()(backend.compose_unpause)
compose_list = tool()(backend.compose_list)
