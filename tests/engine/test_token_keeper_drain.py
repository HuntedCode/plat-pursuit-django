"""The TokenKeeper's SIGTERM drain: no new jobs, in-flight jobs finish, overruns are re-queued, counts stay right.

`trophies/job_drain.py` is tested by behaviour, with real threads. The worker loop that uses it lives in
`trophies/token_keeper.py`, which cannot be imported under test (the module starts a live TokenKeeper), so its
wiring is pinned on its source with `ast`, like the other token_keeper tests.
"""

import ast
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import fakeredis
import pytest

from trophies import job_drain, psn_manager
from trophies.job_drain import JobDrain, requeue_overrun, sync_trophies_lock_key

ROOT = Path(__file__).resolve().parents[2]
PROFILE = 7


def _until(condition, message='condition never held', seconds=5):
    """Wait for another thread; fail rather than hang if it never gets there."""
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, message
        time.sleep(0.01)


def _drain(drain, requeue, deadline_seconds=None):
    """What `TokenKeeper.drain()` does with its JobDrain."""
    assert drain.begin()
    return drain.wait(requeue, deadline_seconds)


class _Worker:
    """A worker thread doing what the loop does around one job, inside its counted loop: start, run, then claim it
    back and count it (taking `counting` seconds) only if the drain did not re-queue it."""

    def __init__(self, drain, counting=0.0):
        self.release = threading.Event()
        self.running = threading.Event()
        self.completed = 0
        self.counting = counting
        self.drain = drain
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self.running.wait(5)

    def _run(self):
        with self.drain.worker_loop():
            assert self.drain.start('sync_profile_data', [], PROFILE, 'low_priority')
            self.running.set()
            self.release.wait(10)
            if self.drain.claim():
                try:
                    time.sleep(self.counting)          # _complete_job's Redis round-trips
                    self.completed += 1
                finally:
                    self.drain.release()


def _in_background(fn):
    result = []
    thread = threading.Thread(target=lambda: result.append(fn()), daemon=True)
    thread.start()
    return thread, result


def test_an_in_flight_job_finishes_inside_the_deadline_and_is_counted_once():
    drain, requeued = JobDrain(10), []
    worker = _Worker(drain)

    drainer, result = _in_background(lambda: _drain(drain, requeued.append))
    _until(lambda: drain.draining)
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

    overrun = _drain(drain, requeued.append, deadline_seconds=0.2)

    assert [job['job_type'] for job in overrun] == ['sync_profile_data']
    assert requeued == overrun
    assert 'OVERRAN the drain' in caplog.text
    worker.release.set()                  # it finishes before the process exits
    worker.thread.join(5)
    assert worker.completed == 0, 'the re-queued copy owes the count; the abandoned thread must not settle it'


def test_a_job_that_finishes_at_the_deadline_is_counted_before_the_drain_returns():
    """It claimed itself just before the deadline and is still counting: not an overrun, and the drain gives it
    the grace to finish counting rather than letting the process exit under it."""
    drain, requeued = JobDrain(10), []
    worker = _Worker(drain, counting=0.6)
    threading.Timer(0.1, worker.release.set).start()

    overrun = _drain(drain, requeued.append, deadline_seconds=0.3)

    assert overrun == [] and requeued == []
    assert worker.completed == 1, 'the drain returned while the job was still being counted'


def test_a_job_whose_requeue_failed_is_still_counted_by_its_thread(caplog):
    """No copy was queued, so the count is still the thread's to settle if it finishes before the exit."""
    drain = JobDrain(10)
    worker = _Worker(drain)

    def broken(job):
        raise ConnectionError('redis gone')

    assert len(_drain(drain, broken, deadline_seconds=0.1)) == 1
    failed = next(r.getMessage() for r in caplog.records if 'could not be re-queued' in r.getMessage())
    assert json.loads(failed[failed.index('{'):]) == {
        'job_type': 'sync_profile_data', 'args': [], 'profile_id': PROFILE, 'queue_name': 'low_priority'}, \
        'the line must carry the whole job, ready to re-queue by hand'
    worker.release.set()
    worker.thread.join(5)
    assert worker.completed == 1


def test_a_worker_still_polling_is_waited_for_and_cannot_start_a_job_it_takes_late():
    """A worker with nothing in flight can still be about to take a job: the drain waits for its loop to exit, and
    a job it takes once draining has begun is refused, to be put back."""
    drain = JobDrain(10)
    took_job, refused = threading.Event(), []

    def poll():
        with drain.worker_loop():
            took_job.wait(10)
            refused.append(drain.start('sync_profile_data', [], PROFILE, 'low_priority') is False)

    threading.Thread(target=poll, daemon=True).start()
    _until(lambda: drain._loops == 1, 'the poller never registered its loop')

    drainer, result = _in_background(lambda: _drain(drain, lambda job: None))
    _until(lambda: drain.draining)
    time.sleep(0.3)
    assert drainer.is_alive(), 'a worker that may still take a job must be waited for'
    took_job.set()
    drainer.join(10)

    assert refused == [True]
    assert result == [[]]


def test_starting_a_job_is_refused_once_draining_has_begun():
    drain = JobDrain(10)
    assert drain.start('sync_profile_data', [], PROFILE, 'low_priority') is True
    assert drain.claim() is True
    drain.release()
    drain.begin()
    assert drain.start('sync_profile_data', [], PROFILE, 'low_priority') is False
    assert drain.claim() is False


def test_draining_begins_once():
    drain = JobDrain(10)
    assert drain.begin() is True
    assert drain.begin() is False


@pytest.mark.parametrize('raw, expected', [
    (None, job_drain.DEFAULT_DRAIN_SECONDS),
    ('105', 105),
    ('25.5', job_drain.DEFAULT_DRAIN_SECONDS),
    ('soon', job_drain.DEFAULT_DRAIN_SECONDS),
    ('900', job_drain.MAX_DRAIN_SECONDS),
    ('-5', 0),
])
def test_the_drain_deadline_from_the_environment_is_read_defensively(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv('TOKEN_KEEPER_DRAIN_SECONDS', raising=False)
    else:
        monkeypatch.setenv('TOKEN_KEEPER_DRAIN_SECONDS', raw)
    assert job_drain.drain_seconds_from_env() == expected


def test_the_default_deadline_and_grace_leave_the_cleanup_margin_inside_the_platform_default():
    """Render's default shutdown delay is 30s; the docs promise at least 10s of it for cleanup, which includes
    the completion grace."""
    assert job_drain.DEFAULT_DRAIN_SECONDS <= 30 - 10
    assert job_drain.MAX_DRAIN_SECONDS <= 300 - 10
    assert job_drain.COMPLETING_GRACE_SECONDS < 10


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


def test_an_overrunning_trophy_sync_releases_its_game_lock(redis):
    """Otherwise the re-queued copy meets the dead thread's lock and skips the game as a duplicate."""
    redis.set(sync_trophies_lock_key('NPWR00001_00'), str(PROFILE))
    redis.set(sync_trophies_lock_key('NPWR00002_00'), str(PROFILE))

    requeue_overrun(_job('sync_trophies', ['NPWR00001_00', 'PS5']), redis, psn_manager.PSNManager.assign_job)

    assert not redis.exists(sync_trophies_lock_key('NPWR00001_00'))
    assert redis.exists(sync_trophies_lock_key('NPWR00002_00')), "only the overrunning game's lock"
    assert json.loads(redis.lindex('low_priority_jobs', -1))['job_type'] == 'sync_trophies'


def test_a_game_lock_another_profile_now_holds_is_left_alone(redis):
    """Past its expiry the lock may belong to another profile's sync of the same game."""
    redis.set(sync_trophies_lock_key('NPWR00001_00'), '9')

    requeue_overrun(_job('sync_trophies', ['NPWR00001_00', 'PS5']), redis, psn_manager.PSNManager.assign_job)

    assert redis.get(sync_trophies_lock_key('NPWR00001_00')) == b'9'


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


def _releases_in_a_finally(node):
    """Some `try` under `node` releases the claim in its `finally`, guarded by owning it."""
    return any(isinstance(n, ast.Try) and n.finalbody
               and 'if owned:\n    self._drain.release()' in '\n'.join(ast.unparse(s) for s in n.finalbody)
               for n in ast.walk(node))


def test_each_worker_loop_is_counted_for_the_drain():
    wrapper = ast.unparse(_function('trophies/token_keeper.py', '_job_worker_loop'))
    assert 'with self._drain.worker_loop():' in wrapper and 'self._run_jobs()' in wrapper


def test_the_trophy_sync_takes_the_lock_the_drain_releases():
    sync = ast.unparse(_function('trophies/token_keeper.py', '_job_sync_trophies'))
    assert 'lock_key = sync_trophies_lock_key(np_communication_id)' in sync


def test_the_worker_loop_polls_puts_back_late_jobs_and_tracks_in_flight_ones():
    loop = _function('trophies/token_keeper.py', '_run_jobs')
    calls = _attr_calls(loop)

    brpop = next(n for n in ast.walk(loop) if isinstance(n, ast.Call) and getattr(n.func, 'attr', '') == 'brpop')
    assert any(k.arg == 'timeout' for k in brpop.keywords), 'an unbounded BRPOP never sees the drain'

    late = next(n for n in ast.walk(loop) if isinstance(n, ast.If) and '_drain.start(' in ast.unparse(n.test))
    assert ast.unparse(late.test).startswith('not ')
    assert 'rpush' in ast.unparse(late) and any(isinstance(n, ast.Break) for n in ast.walk(late))
    assert 'requeued = True' in ast.unparse(late), 'a job put back is not counted complete'

    first_job = min(line for line, attr in calls if attr.startswith('_job_'))
    assert _line_of(calls, 'brpop') < late.lineno < first_job

    final = next(n for n in loop.body[0].body if isinstance(n, ast.Try) and n.finalbody)
    finally_src = '\n'.join(ast.unparse(n) for n in final.finalbody)
    assert 'owned = tracked and self._drain.claim()' in finally_src
    assert '(owned or not tracked)' in finally_src, 'a job the drain re-queued must not be counted here'
    assert _releases_in_a_finally(ast.Module(body=final.finalbody, type_ignores=[]))


def test_the_db_error_retry_claims_its_job_back_from_the_drain_before_requeuing_it():
    """The retry sleeps 2 to 5s; a drain that hit its deadline meanwhile has re-queued the job already."""
    loop = _function('trophies/token_keeper.py', '_run_jobs')
    handler = next(h for n in ast.walk(loop) if isinstance(n, ast.Try) for h in n.handlers
                   if h.type is not None and ast.unparse(h.type) == 'RETRYABLE_CLASSES')
    calls = _attr_calls(handler)
    assert _line_of(calls, 'sleep') < _line_of(calls, 'claim') < _line_of(calls, 'assign_job')

    source = ast.unparse(handler)
    assert 'owned = self._drain.claim() if tracked else None' in source
    assert 'tracked = False' in source, 'settled here: the finally must not claim it again'
    drains_copy = next(n for n in ast.walk(handler) if isinstance(n, ast.If) and ast.unparse(n.test) == 'owned is False')
    assert [ast.unparse(s) for s in drains_copy.body] == ['requeued = True'], 'the drain\'s copy owes the count'
    assert 'assign_job' in ast.unparse(drains_copy.orelse[0])
    assert _releases_in_a_finally(handler)


def test_draining_and_the_restart_reset_exclude_each_other():
    drain = ast.unparse(_function('trophies/token_keeper.py', 'drain'))
    assert 'with self._db_lock_lock' in drain
    assert drain.index('self._drain.begin()') < drain.index('self._shutdown_requested = True') \
        < drain.index('self._drain.wait(')

    restart = ast.unparse(_function('trophies/token_keeper.py', '_initiate_restart'))
    reset = restart.index('self._shutdown_requested = False')
    assert restart.rindex('with self._db_lock_lock', 0, reset) < restart.rindex('self._drain.draining', 0, reset)


def test_sigterm_drains_before_it_cleans_up_and_exits_and_a_second_signal_is_ignored():
    handler = _function('trophies/management/commands/start_token_keeper.py', 'signal_handler')
    calls = [attr for _, attr in _attr_calls(handler)]
    assert calls.index('drain') < calls.index('_cleanup') < calls.index('_exit')
    shutdown = handler.body[-1]
    assert isinstance(shutdown, ast.Try) and ast.unparse(shutdown.finalbody[-1]) == 'os._exit(code)', \
        'the exit must happen even when the drain or the cleanup raises'
    assert 'exit' not in calls, 'sys.exit() lets overrunning job threads run on (see the test below)'

    first = handler.body[0]
    assert isinstance(first, ast.If) and isinstance(first.body[0], ast.Return), \
        'a second signal would re-enter the handler on the same thread'
    assert ast.unparse(first.test) == 'not stopping.acquire(blocking=False)', \
        'check and set in one call, so a second signal cannot land between them'


#: Runs the real SIGTERM handler in its own process. `trophies.token_keeper` is replaced by a stand-in before the
#: command imports it (the real module starts a live TokenKeeper). The stand-in's drain leaves one job thread
#: overrunning inside a thread pool, as the orchestrator's page fetch does; the thread writes a tick every 20 ms.
_HANDLER_RUN = '''
import signal, sys, threading, time, types
from concurrent.futures import ThreadPoolExecutor

log = open(sys.argv[1], 'a', buffering=1)


class TokenKeeper:
    drain_seconds = 0

    def drain(self):
        def overrun():
            with ThreadPoolExecutor(max_workers=1) as pool:
                fetch = pool.submit(time.sleep, 1.0)
                while not fetch.done():
                    log.write('tick\\n')
                    time.sleep(0.02)
        threading.Thread(target=overrun, daemon=True).start()
        time.sleep(0.1)
        return []

    def _cleanup(self):
        log.write('exit\\n')
        if sys.argv[2] == 'cleanup-fails':
            raise RuntimeError('Redis refused the cleanup')


sys.modules['trophies.token_keeper'] = types.SimpleNamespace(TokenKeeper=TokenKeeper)
from trophies.management.commands import start_token_keeper

start_token_keeper.time = types.SimpleNamespace(sleep=lambda seconds: signal.raise_signal(signal.SIGTERM))
start_token_keeper.Command().handle()
'''


@pytest.mark.parametrize('cleanup, returncode', [('cleanup-works', 0), ('cleanup-fails', 1)])
def test_no_job_thread_runs_on_once_the_handler_exits(tmp_path, cleanup, returncode):
    """The drain has re-queued the overrun by now, so anything its old thread still does runs beside the copy.
    Under sys.exit() the interpreter waits for the thread pool first, and the old thread runs for that whole second
    (about 45 ticks after the exit). os._exit() stops it at once, also when the cleanup raised (Redis refusing
    writes), which would otherwise fall back to the slow exit. The bound leaves room for a stalled CI runner."""
    log = tmp_path / 'ticks.log'
    run = subprocess.run([sys.executable, '-c', _HANDLER_RUN, str(log), cleanup], cwd=ROOT, capture_output=True,
                         text=True, timeout=60)
    assert run.returncode == returncode, run.stderr
    if returncode:
        assert 'Redis refused the cleanup' in run.stderr
    else:
        assert 'TokenKeeper stopped and Redis state cleaned' in run.stdout

    lines = log.read_text().split()
    assert 'tick' in lines[:lines.index('exit')], 'the overrun was not running when the handler began'
    assert lines[lines.index('exit') + 1:].count('tick') < 10, 'the overrunning thread ran on after the exit'


def test_the_health_loop_stops_before_setting_the_running_key_again():
    """A shutdown that began during its sleep deletes the running key; setting it again would refuse every
    replacement worker for an hour."""
    loop = next(n for n in _function('trophies/token_keeper.py', '_health_loop').body if isinstance(n, ast.While))
    after_sleep = [ast.unparse(s) for s in loop.body[:3]]
    assert after_sleep[0] == 'time.sleep(self.health_interval)'
    assert after_sleep[1] == 'if self._shutdown_requested:\n    break'
    assert 'token_keeper:running:' in after_sleep[2]
