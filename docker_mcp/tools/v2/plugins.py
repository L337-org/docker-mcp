"""Tools for Engine plugins: installing and upgrading them, and controlling whether they are enabled."""

from docker_mcp.backend import plugins as backend
from docker_mcp.server import tool

plugin_inspect = tool()(backend.plugin_inspect)
plugin_install = tool()(backend.plugin_install)
plugin_list = tool()(backend.plugin_list)
plugin_configure = tool()(backend.plugin_configure)
plugin_disable = tool()(backend.plugin_disable)
plugin_enable = tool()(backend.plugin_enable)
plugin_remove = tool()(backend.plugin_remove)
plugin_upgrade = tool()(backend.plugin_upgrade)
