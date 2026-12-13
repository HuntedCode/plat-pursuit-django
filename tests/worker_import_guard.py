"""No test run may import `trophies.token_keeper`: importing it starts a live worker in the test process.

The module ends by building a `TokenKeeper`, which logs in to PSN with whatever credentials the environment holds and
starts its health and job threads. Two management commands import it at the top, so a test can reach it without naming
it. `install()` (from the root conftest, before any test module is imported) makes the import itself fail, so nothing is started.

Code that catches every exception would hide that, so each attempt is also recorded, and `fail_on_attempt()` fails the
test that made it. To test the worker's methods, compile them from source: `tests/worker_source.py`.
"""

import sys
import traceback

FORBIDDEN = 'trophies.token_keeper'


class LiveWorkerImport(RuntimeError):
    """Something in this test run tried to import the live sync worker."""


class _Refuse:
    """An import finder that answers for one module only, by refusing it."""

    def __init__(self):
        self.attempts = []

    def find_spec(self, name, path=None, target=None):
        if name != FORBIDDEN:
            return None
        importer = next((f'{frame.filename}:{frame.lineno}' for frame in reversed(traceback.extract_stack()[:-1])
                         if 'importlib' not in frame.filename), 'unknown')
        self.attempts.append(importer)
        raise LiveWorkerImport(f'{FORBIDDEN} imported by {importer}: that would start a live worker. '
                               f'See tests/worker_source.py.')


_guard = _Refuse()


def install():
    if FORBIDDEN in sys.modules:
        raise LiveWorkerImport(f'{FORBIDDEN} was already imported when the test run began')
    if _guard not in sys.meta_path:
        sys.meta_path.insert(0, _guard)


def fail_on_attempt():
    """Raise if anything tried since the last call, whether or not the refusal was swallowed."""
    attempts, _guard.attempts = _guard.attempts, []
    if attempts or FORBIDDEN in sys.modules:
        raise LiveWorkerImport(f'{FORBIDDEN} was imported during the test run, by {attempts or "a way round the guard"}')
