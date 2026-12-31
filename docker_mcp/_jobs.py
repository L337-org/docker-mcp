"""Operations that may outlast the call that started them.

An action that can take long takes a `Job`, and is run in a thread of its own.  Its call gives the outcome if that is
quick.  Otherwise the operation carries on, and the client collects the outcome as a task or by the job's reference:
which of those is decided for each call in `docker_mcp/_call.py`, and is nothing to do with the action.  All an action
does with its `Job` is say what it is doing, and look at `stopping`.

Jobs are kept in memory alone, so none outlives the server.  Each reference says which run of the server gave it, so
one from an earlier run is told from one that was never given.
"""

import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from docker_mcp._together import PER_HOST, SSHD_SESSIONS
from docker_mcp.exceptions import DockerMcpError, ToolInputError

# How many that have ended are kept, for how long, and how much their outcomes may take together.
KEPT = 100
KEPT_SECONDS = 60 * 60
KEPT_CHARS = 64 * 1024 * 1024
# Most at once.  Following each may take a channel of the one SSH connection to a host, so those leave the ones that
# `together` may use.
MOST = 50
MOST_OVER_SSH = SSHD_SESSIONS - PER_HOST
# How long a cancel waits for the end.  A container is given ten seconds to stop unless it asks for more.
_CANCEL_SECONDS = 40.0

_REFERENCE = re.compile(r"j([0-9a-f]{6})-([1-9]\d{0,8})")

RUNNING, STOPPING = "running", "stopping"
FINISHED, FAILED, CANCELLED = "finished", "failed", "cancelled"


class Job:
    """One operation, as the action that carries it out, its call and whoever collects its outcome all see it."""

    def __init__(
        self,
        ref: str,
        tool: str,
        action: str,
        host: str | None = None,
        *,
        waits: bool = False,
        most_seconds: float | None = None,
    ) -> None:
        """Begin one, which `Jobs.new` does.

        Args:
            ref: its reference
            tool: the tool called
            action: its action
            host: the label of the host it keeps busy, or None for none
            waits: it only waits for something, so changes nothing and has no outcome worth keeping
            most_seconds: the longest its action may take, or None for as long as it needs
        """
        self.ref = ref
        self.tool = tool
        self.action = action
        self.host = host
        self.waits = waits
        self.most_seconds = most_seconds
        # Set when it is cancelled.  The action ends what it is doing and raises `OperationCancelledError`, or says
        # with `cannot_stop` why it could not.
        self.stopping = threading.Event()
        self.task_id: str | None = None
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.subject = ""
        self.what = ""
        # What state cancelling it left, or why it could not be.
        self.left: str | None = None
        # The whole answer, redacted, and what its call chose of it; then the file with all of a command's output.
        self.answer: dict[str, Any] = {}
        self.chosen: dict[str, Any] = {}
        # The `Action` that gave that, which knows how its rows are paged.
        self.made_by: Any = None
        self.log: str | None = None
        # The outcome as the client is given it: one of these.
        self.result: Any = None
        self.failure: str | None = None
        self._ended = threading.Event()
        self._cancelled = False
        self._refused: DockerMcpError | None = None
        self._read: Callable[[], list[str]] | None = None

    # --- for its action ---------------------------------------------------------------------------------

    def about(self, subject: str, what: str) -> None:
        """Say what is being done, as soon as that is known.

        Args:
            subject: the name of what it is done to, such as the container
            what: what it is, redacted
        """
        self.subject, self.what = subject, what

    def follow(self, read: Callable[[], list[str]]) -> None:
        """Say how to read what a command has written so far, where Docker cannot be asked for it.

        Args:
            read: gives its last whole lines, redacted
        """
        self._read = read

    def cannot_stop(self, why: DockerMcpError) -> None:
        """Say that it carries on although it was cancelled.

        Args:
            why: the reason, for whoever cancelled it.  Its type says whether cancelling again may help
        """
        self.left, self._refused = str(why), why
        self.stopping.clear()

    def at_most(self, seconds: float) -> float:
        """How long the action may wait for something.

        Args:
            seconds: how long it was asked to

        Returns:
            float: the same, or less where its call cannot be held up for as long
        """
        return seconds if self.most_seconds is None else min(seconds, self.most_seconds)

    @property
    def for_tasks(self) -> bool:  # noqa: DOC201 - an attribute
        """Whether this wait's client supports tasks, so that nothing bounds how long it may take."""
        return self.waits and self.most_seconds is None

    # --- for its call -----------------------------------------------------------------------------------

    def start(self, work: Callable[[], None], then: Callable[[], None]) -> None:
        """Do the work in a thread of its own.

        Args:
            work: does it, and sets `result` or `failure`
            then: called in that thread once it has ended
        """

        def run() -> None:
            try:
                work()
            finally:
                self.ended_at = time.time()
                # It holds all that the command wrote, and the outcome has as much of that as is kept.
                self._read = None
                self._ended.set()
                then()

        threading.Thread(target=run, name=f"job {self.ref}", daemon=True).start()

    def was_cancelled(self, left: str) -> None:
        """Say that it ended because it was cancelled.

        Args:
            left: what state that left, redacted
        """
        self.left, self._cancelled = left, True

    @property
    def ended(self) -> bool:  # noqa: DOC201 - an attribute
        """Whether there is an outcome."""
        return self._ended.is_set()

    @property
    def status(self) -> str:  # noqa: DOC201 - an attribute
        """In a word, how it is."""
        if not self.ended:
            return STOPPING if self.stopping.is_set() else RUNNING
        if self._cancelled:
            return CANCELLED
        return FINISHED if self.failure is None else FAILED

    @property
    def lasted(self) -> float:  # noqa: DOC201 - an attribute
        """How many seconds it took, or has so far."""
        return max((self.ended_at or time.time()) - self.started_at, 0.0)

    def lines_so_far(self) -> list[str]:
        """What it has written, where only this server can say.

        Returns:
            list: its last whole lines
        """
        read = self._read
        return read() if read and not self.ended else []

    def wait(self, seconds: float, stop: threading.Event) -> bool:
        """Wait for it to end.

        Args:
            seconds: how long
            stop: set to stop waiting

        Returns:
            bool: whether it has ended
        """
        deadline = time.monotonic() + seconds
        while not stop.is_set() and (left := deadline - time.monotonic()) > 0:
            if self._ended.wait(min(left, 0.25)):
                break
        return self.ended

    # DOC503: what it raises for one that carries on has the type its action gave, which pydoclint cannot name.
    def cancel(self, seconds: float = _CANCEL_SECONDS) -> None:  # noqa: DOC503
        """Tell it to stop, and wait until it has.

        Args:
            seconds: how long to wait.  One that has still not ended then is `stopping`

        Raises:
            ToolInputError: it had already ended
            DockerMcpError: it could not be stopped, and carries on.  Of the type its action gave
        """
        if self.ended:
            raise ToolInputError(f"{self.ref!r} had already {_AS_IT_ENDED[self.status]}, so nothing was cancelled.")
        self._refused = None
        self.stopping.set()
        deadline = time.monotonic() + seconds
        while not self._ended.wait(0.1) and time.monotonic() < deadline:
            if self._refused:
                raise type(self._refused)(f"it is still running: {self._refused}")

    def _size(self) -> int:
        return sum(map(len, self.answer.get("lines", ()))) + len(self.failure or "")


_AS_IT_ENDED = {FINISHED: "finished", FAILED: "failed", CANCELLED: "been cancelled"}


class Jobs:
    """The jobs of this run of the server.  Thread-safe."""

    def __init__(self) -> None:
        """Begin with none."""
        self._run = secrets.token_hex(3)
        self._last = 0
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def new(
        self,
        tool: str,
        action: str,
        host: str | None = None,
        *,
        over_ssh: bool = False,
        waits: bool = False,
        most_seconds: float | None = None,
    ) -> Job:
        """Begin one.

        Args:
            tool: the tool called
            action: its action
            host: the label of the host it keeps busy, or None for none
            over_ssh: whether that is reached over SSH
            waits: it only waits for something
            most_seconds: the longest its action may take, or None for as long as it needs

        Returns:
            Job: the job, not yet started

        Raises:
            ToolInputError: too many are running on that host
        """
        most = MOST_OVER_SSH if over_ssh else MOST
        with self._lock:
            self._drop_old()
            running = [job for job in self._jobs.values() if job.host == host and not job.ended]
            if len(running) >= most:
                named = ", ".join(job.ref for job in running if not job.waits)
                raise ToolInputError(
                    f"{most} operations and waits are running there already, which is the most at once. Wait for one "
                    f"or cancel one first{f': {named}' if named else ''}. Nothing was run."
                )
            self._last += 1
            ref = f"j{self._run}-{self._last}"
            job = Job(ref, tool, action, host, waits=waits, most_seconds=most_seconds)
            self._jobs[job.ref] = job
        return job

    def _drop_old(self) -> None:
        ended = sorted(
            (job for job in self._jobs.values() if job.ended), key=lambda job: job.ended_at or 0, reverse=True
        )
        size = 0
        for place, job in enumerate(ended):
            size += job._size()
            # The last to end stays however large, as nobody can have collected its outcome yet.
            if place >= KEPT or (place and size > KEPT_CHARS) or time.time() - (job.ended_at or 0) > KEPT_SECONDS:
                del self._jobs[job.ref]

    def forget(self, job: Job) -> None:
        """Drop one whose outcome its own call gave.

        Args:
            job: the job
        """
        with self._lock:
            self._jobs.pop(job.ref, None)

    def all(self) -> list[Job]:
        """The operations running or lately ended, without those that only wait.

        Returns:
            list: them, the last started first
        """
        with self._lock:
            self._drop_old()
            return [job for job in self._jobs.values() if not job.waits][::-1]

    def find(self, ref: str) -> Job:
        """The job a reference names, or a task's ID, which is all that some clients show of it.

        Args:
            ref: either of them

        Returns:
            Job: the job

        Raises:
            ToolInputError: there is none, or this server knows no more of it
        """
        given = _REFERENCE.fullmatch(ref.strip())
        if given is None and (job := self.of_task(ref.strip())) is not None:
            return job
        if given is None:
            raise ToolInputError(
                f"{ref[:40]!r} is not the reference of a job. If it is your client's own ID for an asynchronous task, "
                "that will notify you when it is done, and nothing more is needed. Otherwise `list` of `job` gives the "
                "jobs there are."
            )
        with self._lock:
            self._drop_old()
            job = self._jobs.get(given[0])
        if job is not None:
            return job
        if given[1] != self._run:
            raise ToolInputError(
                f"{given[0]!r} is no longer tracked, as the server that started it has stopped or is another one. It "
                "may have finished, or still be running: look at what it was done to."
            )
        if int(given[2]) > self._last:
            raise ToolInputError(f"{given[0]!r} was never given to a job: `list` of `job` gives those there are.")
        raise ToolInputError(f"{given[0]!r} has ended, and its outcome was given or is no longer kept.")

    def of_task(self, task_id: str) -> Job | None:
        """The job a client knows as a task.

        Args:
            task_id: the task's ID

        Returns:
            Job or None: the job, or None when there is none or it is no longer kept
        """
        with self._lock:
            self._drop_old()
            return next((job for job in self._jobs.values() if job.task_id == task_id), None)


JOBS = Jobs()
