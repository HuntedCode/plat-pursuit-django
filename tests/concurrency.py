"""Run database work on real, separate connections and watch them block each other. For committed tests only.

Each `Worker` runs a function on its own thread, so on its own Django connection with its own transactions. The
test then waits on what Postgres itself reports (`pg_blocking_pids`), never on sleeps, so a race is staged in the
same order on every run. Nothing can hang the suite:

- every worker connection gets `lock_timeout` and `statement_timeout`, so a lock wait the test did not plan for
  ends in an error rather than forever;
- `finish()` joins with a deadline, and on expiry terminates the worker's backend and fails the test.

Use inside a test marked `django_db(transaction=True, serialized_rollback=True)`; inside an ordinary test the
other connections cannot see its uncommitted rows. `tests/engine/test_concept_merge_races.py` is the user.
"""

import threading
import time

from django.db import connection, connections

LOCK_TIMEOUT = '5s'
STATEMENT_TIMEOUT = '10s'
JOIN_SECONDS = 15


class Worker:
    """`fn()` on a thread with its own connection. Start with `start()`, collect with `finish()`."""

    def __init__(self, fn, name):
        self.fn = fn
        self.name = name
        self.pid = None
        self.result = None
        self.error = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def _run(self):
        conn = connections['default']   # this thread's own connection
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, false), "
                               "set_config('statement_timeout', %s, false), pg_backend_pid()",
                               [LOCK_TIMEOUT, STATEMENT_TIMEOUT])
                self.pid = cursor.fetchone()[2]
            self._ready.set()
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001 -- handed to the test thread by finish()
            self.error = exc
        finally:
            self._ready.set()
            conn.close()

    def start(self):
        self._thread.start()
        if not self._ready.wait(JOIN_SECONDS) or self.pid is None:
            raise AssertionError(f'{self.name} never connected: {self.error!r}')
        return self

    def wait_until_blocked(self, seconds=5.0):
        """Return once Postgres reports this worker waiting on another backend's lock."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.error is not None or not self._thread.is_alive():
                raise AssertionError(f'{self.name} finished instead of blocking: {self.error!r}')
            with connection.cursor() as cursor:
                cursor.execute('SELECT cardinality(pg_blocking_pids(%s))', [self.pid])
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.02)
        raise AssertionError(f'{self.name} never blocked within {seconds}s')

    def finish(self, seconds=JOIN_SECONDS):
        """Join the thread. Returns `fn`'s result, or raises what it raised. A hung worker is terminated."""
        self._thread.join(seconds)
        if self._thread.is_alive():
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_terminate_backend(%s)', [self.pid])
            self._thread.join(5)
            raise AssertionError(f'{self.name} hung for {seconds}s and was terminated')
        if self.error is not None:
            raise self.error
        return self.result


def start(fn, name):
    return Worker(fn, name).start()
