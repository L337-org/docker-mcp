"""Tools for Swarm stacks: a Compose file deployed as a set of services."""

from docker_mcp.backend import stack as backend
from docker_mcp.server import tool

stack_deploy = tool()(backend.stack_deploy)
stack_list = tool()(backend.stack_list)
stack_services = tool()(backend.stack_services)
stack_ps = tool()(backend.stack_ps)
stack_remove = tool()(backend.stack_remove)
