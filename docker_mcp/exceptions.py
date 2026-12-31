"""Project exception types.

Lives at the package root (not under `tools/`) so `docker_mcp.server` can import it for the host
guard without importing `docker_mcp.tools` - a circular import at tool-registration time - mirroring
`_env.py` and `_hosts.py`.

The split that matters is anticipated versus not. The MCP SDK decides what a failure tells the
client purely by exception type: a `ToolError` keeps its message, and anything else
is reported as `Error executing tool <name>` with the original text withheld and a traceback logged
at ERROR. `docker_mcp/_call.py` words the types here for the client and raises the SDK's, so a failure the
caller can act on arrives with its text, and a bug in this server is reported as one, by its type alone.

Raise one of these for a refusal, an invalid argument, or a diagnostic naming what to do about it.
Leave a bare `RuntimeError`/`ValueError` where the failure means this server is broken or in a state
it did not expect: that text is for the log, not the model.
"""

from __future__ import annotations


class DockerMcpError(Exception):
    """Base for every failure this server raises deliberately.

    Catching this catches an anticipated failure and nothing else, which is what makes the
    wording in `_call.py` safe to apply at one chokepoint.
    """


class ToolInputError(DockerMcpError):
    """An argument a caller can correct.

    Unknown, malformed, out of range, or a required combination not supplied.

    Includes a daemon `NotFound`, which `LIBRARY_FAILURES` maps here: the caller named a Docker
    object the daemon does not have - a container, image, network, volume, plugin, service or any
    other type docker-py reports this way - and the remedy is a different argument. A daemon
    rejection belongs here rather than being left to carry its own error, because the SDK withholds
    the text of anything it does not recognise as deliberate. Other daemon failures are
    `RemoteFailureError`.
    """


class ToolRefusalError(DockerMcpError):
    """A well-formed call this server declined on policy grounds.

    Distinct from `ToolInputError` because nothing about the arguments was wrong: changing them is
    not the remedy, and a caller that reads this should report it rather than retry. The wording
    reaches the model deliberately - a refusal it cannot read is one it will retry.
    """


class HostGuardError(ToolRefusalError):
    """A call refused by the host guard.

    An unknown host label, a write to a host marked `(ro)`, or a destructive call to one marked `(nd)`.  A
    write that names no host is a `ToolInputError`, which naming one corrects.
    """


class RemoteFailureError(DockerMcpError):
    """The far end failed and said why.

    A non-zero `docker` exit, an SSH connection that would not open, a registry rate limit, a
    daemon that cannot be reached.

    Separate from `CapabilityError` because this one may be worth retrying - a 429 and an
    unreachable daemon both often clear - and because the far end's own text is the useful part, so
    it is carried through rather than paraphrased.
    """


class StateUnreadError(RemoteFailureError):
    """What was asked for was done, but what it led to could not be read.

    Apart from `RemoteFailureError` because doing it again would do it twice: the caller should look first.
    """


class CommandFailedError(DockerMcpError):
    """A command finished with an exit code other than 0.

    Apart from `RemoteFailureError` because nothing went wrong in running it: what to do next is in its
    output, and trying again or telling the user is no better a guess than any other.
    """

    def __init__(self, message: str, lines: list[str] | None = None) -> None:
        """Say how it ended.

        Args:
            message: how, without its output
            lines: its whole output, redacted, of which the client is given the end; None if it could not be read
        """
        super().__init__(message)
        self.lines = lines


class ConditionLostError(DockerMcpError):
    """What was waited for can no longer happen, such as a container being healthy once it has exited."""


class JobFailedError(DockerMcpError):
    """The operation a call waited for had failed.  The message is the one that operation's own call would give."""


class OperationCancelledError(DockerMcpError):
    """An operation ended early because it was cancelled.  The message says what state that left."""

    def __init__(self, message: str, lines: list[str] | None = None) -> None:
        """Say what it left.

        Args:
            message: what state things are in now
            lines: what a command had written, redacted, or None for something other than a command
        """
        super().__init__(message)
        self.lines = lines


class CapabilityError(DockerMcpError):
    """This host or installation cannot do it at all.

    A missing CLI plugin, no POSIX shell on the remote host, a docker-py without the API the call
    needs, a feature area switched off.

    Never worth retrying, which is what separates it from `RemoteFailureError`. The message names
    what is missing so the caller can tell the user rather than route around it.
    """


class HostConfigError(DockerMcpError):
    """A malformed `DOCKER_MCP_SERVER_HOSTS` value.

    `_hosts.load()` turns this into a stderr line and `exit(1)`.

    Raised before any tool is registered, so it never reaches a client; it subclasses the base for
    one exception hierarchy rather than because it is translated.
    """


class RedactionConfigError(DockerMcpError):
    """A malformed redaction setting, such as `DOCKER_MCP_SERVER_REDACT_NAMES`.

    `redaction.settings.load()` turns this into a stderr line and `exit(1)`, like `HostConfigError`
    and for the same reason: it is raised before any tool is registered, so it never reaches a client.
    """


class RedactionBudgetError(ToolRefusalError):
    """The credential store reached its overall budget, so every call to a redacted host is refused.

    Only a restart clears it, which also makes every marker issued so far invalid; the message says so.
    """


class MarkerRefusedError(ToolRefusalError):
    """A write refused before it ran because of a redaction marker in its arguments or in a file it reads.

    The marker could not be swapped back (from another host, from an earlier process, altered, or for a
    value that was not stored), or it sat where a credential is never legitimate, or it was in a file or
    archive, where it is never swapped back.  The message names the argument or file and the reason, never
    a value.
    """


class RedactionResetError(DockerMcpError):
    """The redactor started a new generation partway through this call, so the call was refused.

    Unlike a refusal, the same call may be retried as it is: the next attempt runs against the new
    generation and reads its values again.  Raised rather than finishing the call against an emptied
    store, where a value no shape rule recognises would come back unredacted.
    """
