"""The TokenKeeper's SIGTERM drain: no new jobs, in-flight jobs finish, overruns are re-queued, counts stay right.

`trophies/job_drain.py` is tested by behaviour, with real threads. The worker loop that uses it lives in
`trophies/token_keeper.py`, which cannot be imported under test (the module starts a live TokenKeeper), so its
wiring is pinned on its source with `ast`, like the other token_keeper tests.
"""

import ast
import json
import threading
import time
from pathlib import Path

import fakeredis
import pytest

from trophies import psn_manager
from trophies.job_drain import JobDrain, requeue_overrun

ROOT = Path(__file__).resolve().parents[2]
PROFILE = 7


class _Worker:
    """A worker thread doing what the loop does around one job: started, run, finished, then count it complete
    only if `finished()` says the drain did not take it over."""

    def __init__(self, drain, job_type='sync_profile_data', queue='low_priority'):
        self.release = threading.Event()
        self.running = threading.Event()
        self.completed = 0
        self.job = (job_type, [], PROFILE, queue)
        self.drain = drain
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self.running.wait(5)

    def _run(self):
        self.drain.started(*self.job)
        self.running.set()
        self.release.wait(10)
        if self.drain.finished():
            self.completed += 1


def test_an_in_flight_job_finishes_inside_the_deadline_and_is_counted_once():
    drain, requeued = JobDrain(10), []
    worker = _Worker(drain)

    result = []
    drainer = threading.Thread(target=lambda: result.append(drain.drain([worker.thread], requeued.append)))
    drainer.start()
    while not drain.draining:
        time.sleep(0.01)
    time.sleep(0.3)
    assert drainer.is_alive(), 'the drain must wait for the running job, not read it as an overrun at once'
    worker.release.set()
    drainer.join(10)

    assert result == [[]]
    assert worker.completed == 1
    assert requeued == []


def test_a_job_still_running_at_the_deadline_is_logged_requeued_and_never_counted_by_its_thread(caplog):
    drain, requeued = JobDrain(10), []
    worker = _Worker(drain)

    overrun = drain.drain([worker.thread], requeued.append, deadline_seconds=0.2)

    assert [job['job_type'] for job in overrun] == ['sync_profile_data']
    assert requeued == overrun
    assert 'OVERRAN the drain' in caplog.text
    worker.release.set()                  # it finishes before the process exits
    worker.thread.join(5)
    assert worker.completed == 0, 'the re-queued copy owes the count; the abandoned thread must not settle it'


def test_a_failed_requeue_is_logged_and_the_drain_still_returns(caplog):
    drain = JobDrain(10)
    worker = _Worker(drain)

    def broken(job):
        raise ConnectionError('redis gone')

    assert len(drain.drain([worker.thread], broken, deadline_seconds=0.1)) == 1
    assert 'could not be re-queued' in caplog.text
    worker.release.set()


def test_draining_starts_once():
    drain = JobDrain(10)
    assert drain.begin() is True
    assert drain.begin() is False
    started = time.monotonic()
    assert drain.drain([], lambda job: None) == []
    assert time.monotonic() - started < 1


@pytest.fixture
def redis(monkeypatch):
    client = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(psn_manager, 'redis_client', client)
    return client


def _job(job_type='sync_profile_data', args=None):
    return {'job_type': job_type, 'args': args or [], 'profile_id': PROFILE, 'queue_name': 'low_priority',
            'started': 0}


def test_an_overrun_goes_back_to_be_served_next_with_its_count_still_owed(redis):
    counter = f'profile_jobs:{PROFILE}:low_priority'
    redis.set(counter, 1)                                   # owed by the job that overran
    redis.lpush('low_priority_jobs', json.dumps({'job_type': 'other', 'args': [], 'profile_id': 9}))

    requeue_overrun(_job(), redis, psn_manager.PSNManager.assign_job)

    assert json.loads(redis.lindex('low_priority_jobs', -1))['job_type'] == 'sync_profile_data', \
        'BRPOP serves the tail, so the overrun is next'
    assert int(redis.get(counter)) == 1, 'skip_counter: re-queuing must not count it twice'


def test_an_overrunning_sync_complete_releases_its_guard(redis):
    redis.set(f'sync_complete_in_progress:{PROFILE}', '1')
    redis.set(f'finalize_phase:{PROFILE}', 'badges')

    requeue_overrun(_job('sync_complete', [[], 'low_priority']), redis, psn_manager.PSNManager.assign_job)

    assert not redis.exists(f'sync_complete_in_progress:{PROFILE}')
    assert not redis.exists(f'finalize_phase:{PROFILE}')
    assert json.loads(redis.lindex('low_priority_jobs', -1))['job_type'] == 'sync_complete'


# --- the wiring in token_keeper.py and start_token_keeper.py ----------------------------------------------------


def _function(path, name):
    tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def _attr_calls(node):
    """`(line, attribute name)` of every `x.name(...)` call under `node`, in source order."""
    return sorted((n.lineno, n.func.attr) for n in ast.walk(node)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute))


def _line_of(calls, name):
    return next(line for line, attr in calls if attr == name)


def test_the_worker_loop_polls_puts_back_late_jobs_and_tracks_in_flight_ones():
    loop = _function('trophies/token_keeper.py', '_job_worker_loop')
    calls = _attr_calls(loop)

    brpop = next(n for n in ast.walk(loop) if isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'brpop')
    assert any(k.arg == 'timeout' for k in brpop.keywords), 'an unbounded BRPOP never sees the drain'

    late = next(n for n in ast.walk(loop) if isinstance(n, ast.If) and 'draining' in ast.unparse(n.test))
    assert 'rpush' in ast.unparse(late) and any(isinstance(n, ast.Break) for n in ast.walk(late))

    first_job = min(line for line, attr in calls if attr.startswith('_job_'))
    assert _line_of(calls, 'brpop') < late.lineno < _line_of(calls, 'started') < first_job

    final = next(n for n in ast.walk(loop) if isinstance(n, ast.Try) and n.finalbody)
    finally_src = '\n'.join(ast.unparse(n) for n in final.finalbody)
    assert '_drain.finished()' in finally_src and 'not abandoned' in finally_src


def test_draining_and_the_restart_reset_exclude_each_other():
    drain = ast.unparse(_function('trophies/token_keeper.py', 'drain'))
    assert 'with self._db_lock_lock' in drain
    assert drain.index('self._drain.begin()') < drain.index('self._shutdown_requested = True') \
        < drain.index('self._drain.wait(')

    restart = ast.unparse(_function('trophies/token_keeper.py', '_initiate_restart'))
    reset = restart.index('self._shutdown_requested = False')
    assert restart.rindex('with self._db_lock_lock', 0, reset) < restart.rindex('self._drain.draining', 0, reset)


def test_sigterm_drains_before_it_cleans_up_and_exits():
    calls = [attr for _, attr in _attr_calls(_function('trophies/management/commands/start_token_keeper.py',
                                                       'signal_handler'))]
    assert calls.index('drain') < calls.index('_cleanup') < calls.index('exit')
