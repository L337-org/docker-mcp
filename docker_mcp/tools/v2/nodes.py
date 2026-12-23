"""Tools for Swarm nodes: the machines a cluster schedules onto."""

from docker_mcp.backend import nodes as backend
from docker_mcp.server import tool

node_inspect = tool()(backend.node_inspect)
node_list = tool()(backend.node_list)
node_update = tool()(backend.node_update)
node_remove = tool()(backend.node_remove)
