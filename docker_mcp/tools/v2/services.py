"""Tools for Swarm services: their lifecycle, scaling, and the tasks they produce."""

from docker_mcp.backend import services as backend
from docker_mcp.server import tool

service_create = tool()(backend.service_create)
service_inspect = tool()(backend.service_inspect)
service_list = tool()(backend.service_list)
service_update = tool()(backend.service_update)
service_remove = tool()(backend.service_remove)
service_ps = tool()(backend.service_ps)
service_logs = tool()(backend.service_logs)
service_scale = tool()(backend.service_scale)
service_rollback = tool()(backend.service_rollback)
