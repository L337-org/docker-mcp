"""Tools for Swarm configs."""

from docker_mcp.backend import configs as backend
from docker_mcp.server import tool

config_create = tool()(backend.config_create)
config_inspect = tool()(backend.config_inspect)
config_list = tool()(backend.config_list)
config_remove = tool()(backend.config_remove)
