"""The TokenKeeper's graceful drain on SIGTERM: stop taking jobs, let in-flight ones finish, re-queue overruns.

Job threads are daemons, so whatever is still running when the worker process exits is cut off mid-way. Before
this, the SIGTERM handler cleaned up and exited at once, killing every in-flight job on every deploy. `JobDrain`
gives them a bounded window:

- `draining` turns on. A worker that takes a job from then on gets False from `start()` and puts the job back,
  untouched, at the end its queue is served from; every worker stops at its next poll (`JOB_POLL_SECONDS`).
- `drain()` waits, up to the deadline, until every worker loop has exited. It counts the loops themselves rather
  than joining a list of threads: a lock-error restart starts new workers and leaves the thread that ran it
  outside any list, and a worker between taking a job and starting it has nothing in flight yet.
- Each job still running then is logged and re-queued (`requeue_overrun`), and `finished()` tells its thread not to
  count it complete if it does end before the exit, so the per-profile job count stays owed by exactly one copy.

Separate from `trophies/token_keeper.py` because importing that module starts a live TokenKeeper, so tests cannot.
`tests/engine/test_token_keeper_drain.py` tests this module and pins the worker loop's use of it.
"""

import logging
import os
import threading
import time
from contextlib import contextmanager

logger = logging.getLogger("psn_api")

#: How long a worker blocks waiting for a job before looking at the shutdown flags again. Without a timeout an
#: idle worker sat in BRPOP forever and could take a job after shutdown had begun.
JOB_POLL_SECONDS = 2
#: How long a SIGTERM drain waits for in-flight jobs (TOKEN_KEEPER_DRAIN_SECONDS overrides). The platform's shutdown
#: delay must exceed it by at least 10s for cleanup: docs/architecture/token-keeper.md, "Graceful Shutdown".
DEFAULT_DRAIN_SECONDS = 20
#: Render allows a shutdown delay of at most 300s; less the 10s cleanup margin.
MAX_DRAIN_SECONDS = 290


def drain_seconds_from_env():
    """TOKEN_KEEPER_DRAIN_SECONDS, whole seconds within 0 to MAX_DRAIN_SECONDS. A value that cannot be read falls
    back to the default rather than stopping the worker from starting."""
    raw = os.getenv('TOKEN_KEEPER_DRAIN_SECONDS')
    if raw is None:
        return DEFAULT_DRAIN_SECONDS
    try:
        seconds = int(raw)
    except ValueError:
        logger.error(f"TOKEN_KEEPER_DRAIN_SECONDS={raw!r} is not whole seconds; using {DEFAULT_DRAIN_SECONDS}")
        return DEFAULT_DRAIN_SECONDS
    clamped = min(max(seconds, 0), MAX_DRAIN_SECONDS)
    if clamped != seconds:
        logger.error(f"TOKEN_KEEPER_DRAIN_SECONDS={seconds} is outside 0 to {MAX_DRAIN_SECONDS}; using {clamped}")
    return clamped


class JobDrain:
    """The live worker loops, their in-flight jobs and the draining flag, shared by a keeper's worker threads."""

    def __init__(self, deadline_seconds):
        self.deadline_seconds = deadline_seconds
        self.draining = False
        self._in_flight = {}        # worker thread ident -> the job it is running
        self._loops = 0
        self._changed = threading.Condition()

    @contextmanager
    def worker_loop(self):
        """Wrap a worker thread's whole job loop, so the drain waits for it to exit."""
        with self._changed:
            self._loops += 1
        try:
            yield
        finally:
            with self._changed:
                self._loops -= 1
                self._changed.notify_all()

    def start(self, job_type, args, profile_id, queue_name):
        """Record the calling worker thread's job and return True; or, once draining has begun, record nothing and
        return False: the worker must then put the job back and stop. One step, so a job cannot start unseen just
        as the drain begins."""
        with self._changed:
            if self.draining:
                return False
            self._in_flight[threading.get_ident()] = {
                'job_type': job_type, 'args': args, 'profile_id': profile_id, 'queue_name': queue_name,
                'started': time.monotonic(),
            }
            return True

    def finished(self):
        """Forget the calling thread's job. False when the drain already gave up on it and re-queued it: the
        worker must then not count it complete, or the re-queued copy would be counted twice."""
        with self._changed:
            found = self._in_flight.pop(threading.get_ident(), None) is not None
            self._changed.notify_all()
            return found

    def begin(self):
        """Turn draining on. False if it already was."""
        with self._changed:
            if self.draining:
                return False
            self.draining = True
            return True

    def drain(self, requeue, deadline_seconds=None):
        """`begin()`, then `wait()`. Idempotent: a second call while draining returns [] at once."""
        return self.wait(requeue, deadline_seconds) if self.begin() else []

    def wait(self, requeue, deadline_seconds=None):
        """Wait up to the deadline for every worker loop to exit, then `requeue(job)` each job still running.
        Returns those."""
        deadline_seconds = self.deadline_seconds if deadline_seconds is None else deadline_seconds
        started = time.monotonic()
        with self._changed:
            logger.warning(f"TokenKeeper draining: taking no new jobs, waiting up to {deadline_seconds}s "
                           f"for {len(self._in_flight)} in-flight job(s) on {self._loops} worker(s)")
            self._changed.wait_for(lambda: self._loops == 0, timeout=deadline_seconds)
            overrun = list(self._in_flight.values())
            self._in_flight.clear()
        for job in overrun:
            logger.error(f"[profile {job['profile_id']}] {job['job_type']} OVERRAN the drain after "
                         f"{time.monotonic() - job['started']:.1f}s queue={job['queue_name']} "
                         f"args={job['args']}; re-queuing")
            try:
                requeue(job)
            except Exception:
                logger.exception(f"[profile {job['profile_id']}] {job['job_type']} could not be re-queued")
        if overrun:
            logger.error(f"TokenKeeper drain: {len(overrun)} job(s) still running after {deadline_seconds}s, "
                         f"re-queued")
        else:
            logger.warning(f"TokenKeeper drained cleanly in {time.monotonic() - started:.1f}s")
        return overrun


def requeue_overrun(job, redis_client, assign_job):
    """Put an overrunning job back to be served next, with `skip_counter` (its count is still owed).

    Its thread dies at the exit without reaching the `finally` that releases its Redis guard, so the guard goes here,
    or the re-queued copy would meet it:
    - `sync_complete`: the in-progress guard, which would park the copy as pending for 30 minutes;
    - `sync_trophies`: the per-game lock, which would make the copy skip the game as a duplicate for 2 minutes.
    """
    profile_id = job['profile_id']
    if job['job_type'] == 'sync_complete':
        redis_client.delete(f"sync_complete_in_progress:{profile_id}", f"finalize_phase:{profile_id}")
    elif job['job_type'] == 'sync_trophies':
        redis_client.delete(f"sync_trophies_lock:{job['args'][0]}")
    assign_job(job['job_type'], args=job['args'], profile_id=profile_id, priority_override=job['queue_name'],
               skip_counter=True, jump_queue=True)
