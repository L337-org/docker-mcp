"""Tools for BuildKit."""

from docker_mcp.backend import buildx as backend
from docker_mcp.server import tool

buildx_build = tool()(backend.buildx_build)
buildx_bake = tool()(backend.buildx_bake)
buildx_imagetools_inspect = tool()(backend.buildx_imagetools_inspect)
buildx_imagetools_create = tool()(backend.buildx_imagetools_create)
buildx_list = tool()(backend.buildx_list)
buildx_history_list = tool()(backend.buildx_history_list)
buildx_history_inspect = tool()(backend.buildx_history_inspect)
buildx_inspect = tool()(backend.buildx_inspect)
buildx_du = tool()(backend.buildx_du)
buildx_prune = tool()(backend.buildx_prune)
buildx_create = tool()(backend.buildx_create)
buildx_use = tool()(backend.buildx_use)
buildx_remove = tool()(backend.buildx_remove)
