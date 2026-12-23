"""Tools for the Swarm cluster itself: forming one, joining and leaving it, and its unlock key."""

from docker_mcp.backend import swarm as backend
from docker_mcp.server import tool

swarm_init = tool()(backend.swarm_init)
swarm_join = tool()(backend.swarm_join)
swarm_leave = tool()(backend.swarm_leave)
swarm_update = tool()(backend.swarm_update)
swarm_inspect = tool()(backend.swarm_inspect)
swarm_unlock = tool()(backend.swarm_unlock)
swarm_unlock_key = tool()(backend.swarm_unlock_key)
swarm_join_tokens = tool()(backend.swarm_join_tokens)
