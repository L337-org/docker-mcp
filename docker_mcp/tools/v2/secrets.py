"""Tools for Swarm secrets."""

from docker_mcp.backend import secrets as backend
from docker_mcp.server import tool

secret_create = tool()(backend.secret_create)
secret_inspect = tool()(backend.secret_inspect)
secret_list = tool()(backend.secret_list)
secret_remove = tool()(backend.secret_remove)
