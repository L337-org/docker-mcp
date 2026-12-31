"""What is kept of the operations that outlast their call, and for how long."""

import gc
import threading
import time
import weakref

import pytest

from docker_mcp import _jobs
from docker_mcp._jobs import Job, Jobs
from docker_mcp.exceptions import CapabilityError, ToolInputError


@pytest.fixture
def jobs():
    """Those of a server just started."""
    return Jobs()


def _ended(jobs, work=lambda job: None, **given):
    job = jobs.new("container_write", "exec", **given)
    job.start(lambda: work(job), lambda: None)
    assert job.wait(5, threading.Event())
    return job


def _until_cancelled(jobs, **given):
    job = jobs.new("container_write", "exec", **given)
    job.start(lambda: job.stopping.wait(30) and job.was_cancelled("it was stopped."), lambda: None)
    return job


def test_an_operation_goes_from_running_to_how_it_ended(jobs):
    job = _until_cancelled(jobs)
    assert (job.status, job.ended) == ("running", False)
    job.cancel()
    assert (job.status, job.left) == ("cancelled", "it was stopped.")

    def fails(job):
        job.failure = "exit code 1"

    assert _ended(jobs).status == "finished"
    assert _ended(jobs, fails).status == "failed"
    assert [each.status for each in jobs.all()] == ["failed", "finished", "cancelled"]


def test_the_time_it_took_stops_with_it(jobs):
    job = _ended(jobs)
    took = job.lasted
    time.sleep(0.02)
    assert job.lasted == took


def test_one_that_ended_cannot_be_cancelled(jobs):
    job = _ended(jobs)
    with pytest.raises(ToolInputError, match=f"'{job.ref}' had already finished, so nothing was cancelled"):
        job.cancel()


def test_one_that_cannot_be_stopped_says_so_at_once_and_can_be_told_again(jobs):
    job = jobs.new("container_write", "exec")
    over = threading.Event()

    def work():
        while not over.wait(0.01):
            if job.stopping.is_set():
                job.cannot_stop(CapabilityError("it has no shell."))

    job.start(work, lambda: None)
    for _ in range(2):
        with pytest.raises(CapabilityError, match="it is still running: it has no shell"):
            job.cancel()
        assert (job.status, job.left) == ("running", "it has no shell.")
    over.set()
    assert job.wait(5, threading.Event())
    assert job.status == "finished"


def test_one_slow_to_stop_is_said_to_be_stopping(jobs):
    job, over = jobs.new("container_write", "run"), threading.Event()
    job.start(lambda: over.wait(30), lambda: None)
    job.cancel(seconds=0.05)
    assert job.status == "stopping"
    over.set()


def test_waiting_for_one_ends_with_it_or_the_time_or_when_told_to(jobs):
    job = _until_cancelled(jobs)
    assert job.wait(0.01, threading.Event()) is False
    told = threading.Event()
    told.set()
    began = time.monotonic()
    assert job.wait(30, told) is False
    assert time.monotonic() - began < 5
    job.cancel()
    assert job.wait(0, threading.Event()) is True


# --- references ------------------------------------------------------------------------------------


def test_a_reference_from_another_run_of_the_server_is_not_said_to_be_lost_or_over(jobs):
    ref = _ended(Jobs()).ref
    with pytest.raises(ToolInputError) as refused:
        jobs.find(ref)
    assert f"{ref!r} is no longer tracked" in str(refused.value)
    assert "It may have finished, or still be running" in str(refused.value)


def test_a_reference_that_names_nothing_says_why(jobs):
    job = _ended(jobs)
    assert jobs.find(f" {job.ref} ") is job
    with pytest.raises(ToolInputError, match="is not the reference of a job"):
        jobs.find("web")
    with pytest.raises(ToolInputError, match="was never given to a job"):
        jobs.find(job.ref.replace("-1", "-2"))
    jobs.forget(job)
    with pytest.raises(ToolInputError, match="has ended, and its outcome was given or is no longer kept"):
        jobs.find(job.ref)


def test_a_wait_is_not_among_the_operations(jobs):
    _ended(jobs, waits=True)
    assert jobs.all() == []


# --- limits ----------------------------------------------------------------------------------------


def test_the_oldest_that_ended_go_first_and_none_that_runs(jobs, monkeypatch):
    monkeypatch.setattr(_jobs, "KEPT", 2)
    running = _until_cancelled(jobs)
    ended = [_ended(jobs) for _ in range(4)]
    assert jobs.all() == [ended[3], ended[2], running]
    running.cancel()


def test_none_is_kept_for_longer_than_it_says(jobs, monkeypatch):
    job = _ended(jobs)
    monkeypatch.setattr(_jobs, "KEPT_SECONDS", -1)
    with pytest.raises(ToolInputError, match="no longer kept"):
        jobs.find(job.ref)


def test_large_outcomes_are_not_kept_together_but_the_last_always_is(jobs, monkeypatch):
    monkeypatch.setattr(_jobs, "KEPT_CHARS", 10)

    def writes(job):
        job.answer = {"lines": ["x" * 8]}

    first, second = _ended(jobs, writes), _ended(jobs, writes)
    assert jobs.all() == [second]
    monkeypatch.setattr(_jobs, "KEPT_CHARS", 1)
    assert jobs.find(second.ref) is second
    assert first not in jobs.all()


@pytest.mark.parametrize(("over_ssh", "most"), [(True, 6), (False, 50)])
def test_a_host_has_only_so_many_at_once(jobs, over_ssh, most):
    running = [_until_cancelled(jobs, host="prod", over_ssh=over_ssh) for _ in range(most)]
    with pytest.raises(ToolInputError, match=f"^{most} operations and waits are running .* Nothing was run") as refused:
        jobs.new("container_write", "exec", "prod", over_ssh=over_ssh)
    assert running[0].ref in str(refused.value)
    # Another host has its own.
    jobs.new("container_write", "exec", "dev", over_ssh=over_ssh)
    for job in running:
        job.cancel()
    jobs.new("container_write", "exec", "prod", over_ssh=over_ssh)


def test_one_that_has_ended_does_not_hold_all_that_its_command_wrote():
    # That can be 64 MiB, for each of the many that are kept, and is not in what they are counted to take.
    class Output:
        pass

    def work():
        output = Output()
        held.append(weakref.ref(output))
        job.follow(lambda: [str(output)])
        assert job.lines_so_far()

    held: list[weakref.ref] = []
    job = Job("j000000-1", "container_write", "exec")
    job.start(work, lambda: None)
    assert job.wait(5, threading.Event())
    assert job.lines_so_far() == []
    gc.collect()
    assert held[0]() is None
