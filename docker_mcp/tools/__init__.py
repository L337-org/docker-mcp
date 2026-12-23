"""The advertised surface, one module per Docker domain.

Importing this package is what registers everything: each module decorates its functions at
import time, so a module missing from here is a domain the server does not advertise.
"""

# library of MCP tools for managing docker

from docker_mcp.tools.prompts import *
from docker_mcp.tools.resources import *
from docker_mcp.tools.v2.buildx import *
from docker_mcp.tools.v2.compose import *
from docker_mcp.tools.v2.configs import *
from docker_mcp.tools.v2.containers import *
from docker_mcp.tools.v2.context import *
from docker_mcp.tools.v2.images import *
from docker_mcp.tools.v2.networks import *
from docker_mcp.tools.v2.nodes import *
from docker_mcp.tools.v2.plugins import *
from docker_mcp.tools.v2.registry import *
from docker_mcp.tools.v2.scout import *
from docker_mcp.tools.v2.secrets import *
from docker_mcp.tools.v2.services import *
from docker_mcp.tools.v2.stack import *
from docker_mcp.tools.v2.swarm import *
from docker_mcp.tools.v2.system import *
from docker_mcp.tools.v2.volumes import *
