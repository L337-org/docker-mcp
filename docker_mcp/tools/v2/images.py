"""Tools for images."""

from docker_mcp.backend import images as backend
from docker_mcp.server import tool

image_build = tool()(backend.image_build)
image_inspect = tool()(backend.image_inspect)
image_registry_data = tool()(backend.image_registry_data)
image_list = tool()(backend.image_list)
image_pull = tool()(backend.image_pull)
image_push = tool()(backend.image_push)
image_remove = tool()(backend.image_remove)
image_search = tool()(backend.image_search)
image_prune = tool()(backend.image_prune)
image_load = tool()(backend.image_load)
image_import = tool()(backend.image_import)
image_save = tool()(backend.image_save)
image_tag = tool()(backend.image_tag)
image_history = tool()(backend.image_history)
