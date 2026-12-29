"""What a failure tells the client: the library failures given a project type, and what to do next.

Kept out of `server.py` so a tool that tolerates one failed read, and the redaction wire, can word it the same way.
"""

import re
import subprocess

import docker.errors
import httpx
import paramiko
import requests.exceptions
import urllib3.exceptions

from docker_mcp.exceptions import (
    CapabilityError,
    DockerMcpError,
    RemoteFailureError,
    StateUnreadError,
    ToolInputError,
    ToolRefusalError,
)

# Failures raised by a library rather than by this code, and the project type whose meaning each
# one carries. Converting them here rather than at every call site that touches the SDK is the
# whole point: a client only ever sees a message when the exception is a `ToolError`,
# and before this table the daemon's own "No such container: x", a registry's 401, and a CLI timeout
# all reached the model as `Error executing tool <name>` with the text withheld and a traceback
# logged at ERROR - the same failure the project-exception translation was written to prevent,
# left standing for the exceptions this server does not raise itself.
#
# Order matters and is load-bearing: `NotFound` subclasses `APIError` subclasses `DockerException`,
# so the narrower entry has to come first or every missing container reads as a daemon failure. That
# is the only place a narrow entry earns its keep - everywhere else the base is listed deliberately,
# because a leaf is only ever the one you happened to think of. `HTTPStatusError` was listed here
# once and every httpx timeout and connection failure went out generic as a result.
#
# So: when adding to this table, name the base of the family unless a subclass genuinely maps to a
# different project type, and put that subclass first when it does.
#
# `docker.errors.APIError` is also an `OSError` (via `requests`), so do not add `OSError` here
# expecting it to mean "a local file or socket problem": it would capture every daemon error too.
LIBRARY_FAILURES: tuple[tuple[type[BaseException], type[DockerMcpError]], ...] = (
    # The caller named something the daemon does not have: an argument they can correct.
    (docker.errors.NotFound, ToolInputError),
    # docker-py's own refusals of an argument, before it asks the daemon anything.
    (docker.errors.InvalidArgument, ToolInputError),
    (docker.errors.NullResource, ToolInputError),
    # Anything else the daemon or the SDK reports. Its own text is the useful part, so it travels.
    (docker.errors.DockerException, RemoteFailureError),
    # A URL that cannot be formed at all, which here means a caller-supplied registry or reference
    # that is not usable in one - a fixable argument, and not an `HTTPError` at all (it derives
    # straight from `Exception`), so it needs its own entry rather than riding the family below.
    (httpx.InvalidURL, ToolInputError),
    # Anything httpx reports: a 4xx/5xx from `raise_for_status()`, and equally a connection refused,
    # a DNS failure or a timeout, which never reach that call at all. The base rather than
    # `HTTPStatusError`, because both mean the same thing to a caller and naming the narrower one
    # left every transport failure arriving generic.
    (httpx.HTTPError, RemoteFailureError),
    # A CLI call that outran its bound. `run_docker` checks `returncode` itself rather than passing
    # `check=True`, so only `TimeoutExpired` is expected - the base is named anyway, for the same
    # reason as above: the leaf is the one you happen to think of while reading the code that raises it.
    (subprocess.SubprocessError, RemoteFailureError),
    # paramiko's failures on an ssh:// host: an unknown host key, refused authentication, a dropped
    # channel. docker-py lets them through unwrapped, so without this entry an agent saw only
    # `Error executing tool` for a host key it could have been told to verify.
    (paramiko.SSHException, RemoteFailureError),
    # A daemon that stops answering once connected: docker-py wraps only its errors while connecting.
    (requests.exceptions.RequestException, RemoteFailureError),
    # The same while a log or event stream is being read, which docker-py does without `requests`.
    (urllib3.exceptions.HTTPError, RemoteFailureError),
    # A connection reset or closed under a socket that docker-py or paramiko reads directly.
    (ConnectionError, RemoteFailureError),
)

LIBRARY_FAILURE_TYPES: tuple[type[BaseException], ...] = tuple(exc for exc, _ in LIBRARY_FAILURES)

# The request a docker-py or `requests` error names, which is this server's own and means nothing to the caller.
_REQUEST_URL = re.compile(r" for (?:url: )?\w[\w+.-]*://\S*?(?=:?(?:\s|$))| with url: \S+")

_UNREACHABLE = "Check that Docker is running and can be reached there, then try again."
_REFUSED = "Correct the call if the reason names something in it; otherwise tell the user."


def as_project_failure(exc: BaseException) -> DockerMcpError:
    """The project exception a library failure corresponds to, carrying the library's own message.

    Only called for the types in `LIBRARY_FAILURE_TYPES`, which is derived from the table above, so
    the fallback cannot be reached by any edit to the table: adding an entry adds it to both. It
    exists for the caller that invokes this directly with something outside the table, and names the
    class in its message rather than silently classifying it as something it is not.

    Args:
        exc: the exception a library raised

    Returns:
        DockerMcpError: the failure, typed for the project kind it came from
    """
    for library_type, project_type in LIBRARY_FAILURES:
        if isinstance(exc, library_type):
            text = str(exc)
            if isinstance(exc, docker.errors.DockerException | requests.exceptions.RequestException):
                text = _REQUEST_URL.sub("", text)
            return project_type(text)
    return DockerMcpError(f"{type(exc).__name__}: {exc}")


def _next_step(exc: BaseException, not_found: str) -> str:
    if isinstance(exc, docker.errors.NotFound):
        return not_found
    if isinstance(exc, docker.errors.APIError):
        return _REFUSED
    if isinstance(exc, LIBRARY_FAILURE_TYPES):
        return "" if isinstance(as_project_failure(exc), ToolInputError) else _UNREACHABLE
    if isinstance(exc, CapabilityError):
        return "Trying again will not help: tell the user what is missing."
    if isinstance(exc, ToolRefusalError):
        return "Trying again will not help: tell the user why it was refused."
    if isinstance(exc, StateUnreadError):
        return "Do not repeat it: read its state first."
    if isinstance(exc, RemoteFailureError):
        return "Try again if the reason may pass; otherwise tell the user."
    # An argument the caller can correct, whose message says how.
    return ""


def reason(exc: BaseException) -> str:
    """An anticipated failure's reason alone, for a message that says itself what to do.

    Args:
        exc: a `DockerMcpError` or one of `LIBRARY_FAILURE_TYPES`

    Returns:
        str: the reason, as a sentence
    """
    text = str(exc if isinstance(exc, DockerMcpError) else as_project_failure(exc)).strip()
    return text if text.endswith((".", "!", "?")) else f"{text}."


def explain(exc: BaseException, not_found: str = "") -> str:
    """An anticipated failure's reason and what to do about it.

    Args:
        exc: a `DockerMcpError` or one of `LIBRARY_FAILURE_TYPES`
        not_found: what to do when Docker has no such object

    Returns:
        str: the reason, then the next step
    """
    step = _next_step(exc, not_found)
    if not step:
        return str(exc if isinstance(exc, DockerMcpError) else as_project_failure(exc)).strip()
    return f"{reason(exc)} {step}"


# What a read may tolerate and report rather than fail on.
ANTICIPATED: tuple[type[BaseException], ...] = (DockerMcpError, *LIBRARY_FAILURE_TYPES)
