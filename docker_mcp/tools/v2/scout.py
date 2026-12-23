"""Tools for Docker Scout: what is wrong with an image, and what to do about it."""

from docker_mcp.backend import scout as backend
from docker_mcp.server import tool

scout_quickview = tool()(backend.scout_quickview)
scout_recommendations = tool()(backend.scout_recommendations)
scout_sbom = tool()(backend.scout_sbom)
scout_cves = tool()(backend.scout_cves)
scout_compare = tool()(backend.scout_compare)
