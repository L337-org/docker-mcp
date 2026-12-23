"""Tools for Docker contexts: the named endpoints a client can switch between."""

from docker_mcp.backend import context as backend
from docker_mcp.server import tool

context_list = tool()(backend.context_list)
context_inspect = tool()(backend.context_inspect)
context_create = tool()(backend.context_create)
context_use = tool()(backend.context_use)
context_remove = tool()(backend.context_remove)
