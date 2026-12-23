"""Tools for registries: what a registry holds, without pulling it."""

from docker_mcp.backend import registry as backend
from docker_mcp.server import tool

registry_tags = tool()(backend.registry_tags)
registry_manifest = tool()(backend.registry_manifest)
registry_image_config = tool()(backend.registry_image_config)
hub_tags = tool()(backend.hub_tags)
hub_repo_info = tool()(backend.hub_repo_info)
hub_rate_limit = tool()(backend.hub_rate_limit)
