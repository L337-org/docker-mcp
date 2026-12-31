"""What the server offers to clients, built on `docker_mcp.backend`.

Importing this package is what registers everything: each module decorates its functions at
import time, so a module missing from here is a domain the server does not advertise.
"""

from docker_mcp.tools import containers, files, jobs  # noqa: F401
