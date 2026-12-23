"""Tools for volumes: container storage that outlives the container."""

from docker_mcp.backend import volumes as backend
from docker_mcp.server import tool

volume_create = tool()(backend.volume_create)
volume_inspect = tool()(backend.volume_inspect)
volume_list = tool()(backend.volume_list)
volume_prune = tool()(backend.volume_prune)
volume_remove = tool()(backend.volume_remove)
