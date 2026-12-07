"""The TokenKeeper's graceful drain on SIGTERM: stop taking jobs, let in-flight ones finish, re-queue overruns.

Job threads are daemons, so whatever is still running when the worker process exits is cut off mid-way. Before
this, the SIGTERM handler cleaned up and exited at once, killing every in-flight job on every deploy. `JobDrain`
gives them a bounded window:

- `draining` turns on, and workers stop at their next poll (`JOB_POLL_SECONDS`). A worker that pops a job as
  draining begins puts it back, untouched, at the end its queue is served from.
- `drain()` waits for the worker threads up to the deadline.
- Each job still running then is logged and re-queued (`requeue_overrun`), and `finished()` tells its thread not to
  count it complete if it does end before the exit, so the per-profile job count stays owed by exactly one copy.

Separate from `trophies/token_keeper.py` because importing that module starts a live TokenKeeper, so tests cannot.
`tests/engine/test_token_keeper_drain.py` tests this module and pins the worker loop's use of it.
"""

import logging
import os
import threading
import time

logger = logging.getLogger("psn_api")

#: How long a worker blocks waiting for a job before looking at the shutdown flags again. Without a timeout an
#: idle worker sat in BRPOP forever and could take a job after shutdown had begun.
JOB_POLL_SECONDS = 2
#: How long a SIGTERM drain waits for in-flight jobs (TOKEN_KEEPER_DRAIN_SECONDS overrides). Keep it below the
#: platform's shutdown delay with a margin for cleanup: docs/architecture/token-keeper.md, "Graceful shutdown".
DEFAULT_DRAIN_SECONDS = 25


def drain_seconds_from_env():
    return int(os.getenv('TOKEN_KEEPER_DRAIN_SECONDS', DEFAULT_DRAIN_SECONDS))


class JobDrain:
    """The in-flight job registry and the draining flag, shared by a keeper's worker threads."""

    def __init__(self, deadline_seconds):
        self.deadline_seconds = deadline_seconds
        self.draining = False
        self._in_flight = {}        # worker thread ident -> the job it is running
        self._lock = threading.Lock()

    def started(self, job_type, args, profile_id, queue_name):
        """Record the calling worker thread's job."""
        with self._lock:
            self._in_flight[threading.get_ident()] = {
                'job_type': job_type, 'args': args, 'profile_id': profile_id, 'queue_name': queue_name,
                'started': time.monotonic(),
            }

    def finished(self):
        """Forget the calling thread's job. False when the drain already gave up on it and re-queued it: the
        worker must then not count it complete, or the re-queued copy would be counted twice."""
        with self._lock:
            return self._in_flight.pop(threading.get_ident(), None) is not None

    def begin(self):
        """Turn draining on. False if it already was."""
        with self._lock:
            if self.draining:
                return False
            self.draining = True
            return True

    def drain(self, workers, requeue, deadline_seconds=None):
        """`begin()`, then `wait()`. Idempotent: a second call while draining returns [] at once."""
        return self.wait(workers, requeue, deadline_seconds) if self.begin() else []

    def wait(self, workers, requeue, deadline_seconds=None):
        """Wait for `workers` up to the deadline, then `requeue(job)` each job still running. Returns those."""
        deadline_seconds = self.deadline_seconds if deadline_seconds is None else deadline_seconds
        with self._lock:
            running = len(self._in_flight)
        logger.warning(f"TokenKeeper draining: taking no new jobs, waiting up to {deadline_seconds}s "
                       f"for {running} in-flight")
        started = time.monotonic()
        end = started + deadline_seconds
        for worker in list(workers):
            worker.join(max(0.0, end - time.monotonic()))
        with self._lock:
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

    A `sync_complete` also releases its in-progress guard, which would otherwise make the re-queued copy park
    itself as pending for 30 minutes.
    """
    profile_id = job['profile_id']
    if job['job_type'] == 'sync_complete':
        redis_client.delete(f"sync_complete_in_progress:{profile_id}", f"finalize_phase:{profile_id}")
    assign_job(job['job_type'], args=job['args'], profile_id=profile_id, priority_override=job['queue_name'],
               skip_counter=True, jump_queue=True)
