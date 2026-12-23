"""Tools for networks, and for attaching containers to them."""

from docker_mcp.backend import networks as backend
from docker_mcp.server import tool

network_create = tool()(backend.network_create)
network_inspect = tool()(backend.network_inspect)
network_list = tool()(backend.network_list)
network_prune = tool()(backend.network_prune)
network_remove = tool()(backend.network_remove)
network_connect = tool()(backend.network_connect)
network_disconnect = tool()(backend.network_disconnect)
