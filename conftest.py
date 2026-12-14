"""Root pytest configuration and shared fixtures.

pytest-django reads DJANGO_SETTINGS_MODULE from pyproject.toml, so no settings
wiring is needed here. Fixtures below are convenience wrappers over the factories.
"""

import types

import pytest

from tests import worker_import_guard

# Before any test module is imported. Django is already set up by then, but starting it does not import the worker.
worker_import_guard.install()


@pytest.fixture(autouse=True)
def _live_worker_is_never_imported():
    """Fail the test during which anything tried to import the live sync worker (tests/worker_import_guard.py), even if
    the code that tried swallowed the refusal."""
    yield
    worker_import_guard.fail_on_attempt()


@pytest.fixture(autouse=True)
def _cache_starts_empty():
    """Every test starts with an empty Django cache, so none can depend on what an earlier one left behind.

    The test cache is in-memory per process (`settings_test.CACHES`), and it was never cleared between tests, so
    site-wide values a render caches (the live group badges, the current art-reveal event, the milestone rarity
    denominator) leaked from one test into the next. Whichever test ran FIRST in a process paid for filling them;
    every later one found them warm. So a query-count test passed or failed depending on which test ran before it,
    and a test that read a cached value passed only when some earlier test had set it. Parallel runs (`pytest -n`)
    deal tests to workers in a different order, which is how three of these surfaced (2026-10-10), and a shuffled
    run found the fourth. Clearing here makes every test's starting state the same.
    """
    from django.core.cache import cache

    cache.clear()


@pytest.fixture(autouse=True)
def _optimizer_line_is_in_memory(monkeypatch):
    """The Challenge Optimizer's build line (`challenges.services.build_line`) talks to raw Redis. Every test gets a
    fresh in-memory fake, so no test reaches a real Redis through it and none inherits another's line or slots."""
    import fakeredis

    monkeypatch.setattr('challenges.services.build_line.redis_client',
                        fakeredis.FakeStrictRedis(server=fakeredis.FakeServer()))


@pytest.fixture(autouse=True)
def _ratelimit_clock_is_fixed(monkeypatch):
    """Pin the RATE LIMITER's clock for every test, and nothing else's.

    `django_ratelimit` counts in FIXED windows keyed on `int(time.time())`, so a test that spends a whole
    minute's budget (60 requests, then expects a 403) failed at random whenever its requests straddled a window
    boundary: the count reset partway and the 61st was answered. That is what flaked
    `test_the_hall_of_fame_meters_each_caller_separately...` on 2026-10-10, and six other tests shared the shape.

    One fixture for the whole class rather than one per file. The per-file version (`frozen_window`) patched
    `time.time` on the `time` MODULE, which froze it for every caller in the test, not just the limiter; this
    swaps only the limiter's own `time` reference for a stand-in, so nothing else notices.
    Every limiter call reads `time.time()` (`django_ratelimit/core.py`), which is all the stand-in provides.
    """
    import time as real_time

    import django_ratelimit.core as rl_core

    now = real_time.time()
    monkeypatch.setattr(rl_core, 'time', types.SimpleNamespace(time=lambda: now))


@pytest.fixture(scope="session")
def _redis_preflight(request):
    """Stop the run with a clear message if the test Redis is down (tests/redis_preflight.py).

    Database tests write through the raw redis client, and on Windows a missing Redis makes the
    run crawl instead of fail. Requested by the django_db_setup wrapper below, AHEAD of
    pytest-django's own fixture, so it runs before the test DB is created or migrated (minutes
    under --create-db) and, like the re-seed, never for a DB-free run.
    """
    import os

    from tests.redis_preflight import redis_unreachable_reason

    # settings_test points REDIS_URL at the test Redis before anything imports the client.
    reason = redis_unreachable_reason(os.environ["REDIS_URL"])
    if reason:
        # Stop the run after this test rather than pytest.exit(): an exit inside a pytest-xdist
        # worker reads as a crash and buries the message under an INTERNALERROR traceback.
        request.session.shouldstop = reason
        pytest.fail(reason, pytrace=False)


@pytest.fixture(scope="session")
def django_db_setup(_redis_preflight, django_db_setup, django_db_blocker):
    """Re-seed the migration-seeded Job catalog if the (reused) test DB has lost it.

    Data migrations run only when the test DB is CREATED, but --reuse-db keeps the DB across
    runs -- and any transactional-DB test (live_server / TransactionTestCase, committed or a
    throwaway repro) TRUNCATES every table at teardown, migration-seeded rows included. That
    combination gutted the Job catalog in 2026-08 and silently zeroed every contract-claim
    test: XP splits across a contract's jobs, so zero jobs banks zero XP, and the failures
    pointed nowhere near the cause (an idempotency test even kept passing vacuously, 0 == 0).

    Shape matters (both from the final audit of this guard):
    - This WRAPS pytest-django's django_db_setup rather than being an autouse fixture, so it
      runs only when some collected test actually requests the DB -- the ~25 DB-free
      source-guard suites keep running with no database (and no db-test container) at all.
    - The repair is announced via warnings.warn, not print: a session-fixture print lands in
      the first test's captured-setup buffer and a green -q run shows nothing, which defeats
      the point of the notice (the flush it detects should get diagnosed, not resurface).

    The repair is the seed migration's own idempotent function, run once per session and
    committed OUTSIDE any test transaction so it sticks in the reused DB. Import via
    importlib because the module name starts with a digit.
    """
    import importlib
    import warnings

    from django.apps import apps as django_apps

    from tests.committed_db import restore_serialized_contents_after_flush

    # Before any test runs: a transactional test now restores the migrated snapshot after its flush instead of
    # leaving the database empty (tests/committed_db.py).
    restore_serialized_contents_after_flush()

    with django_db_blocker.unblock():
        from trophies.models import Job

        if not Job.objects.exists():
            # BOTH Job data migrations, not just the seed: 0256 assigned every job its icon
            # AFTER 0247 created them, and a seed-only repair left 25 icon-less jobs that
            # failed test_job_icons (the full-suite run that proved this guard's first cut
            # incomplete). If a future data migration mutates Jobs again, add it here.
            seed_mod = importlib.import_module("trophies.migrations.0247_seed_jobs")
            seed_mod.seed_jobs(django_apps, None)
            icons_mod = importlib.import_module("trophies.migrations.0256_job_icons")
            icons_mod.set_icons(django_apps, None)
            warnings.warn(
                "Job catalog was EMPTY in the reused test DB -- re-seeded "
                f"{Job.objects.count()} jobs. A transactional test truncated it; "
                "see docs/guides/testing.md Gotchas.",
                stacklevel=1,
            )
            # pytest-django took its snapshot for serialized_rollback BEFORE this repair, so the snapshot has no
            # jobs either, and every transactional test would put the catalog back to empty. Retake it.
            from django.db import connections

            for conn in connections.all(initialized_only=True):
                if hasattr(conn, "_test_serialized_contents"):
                    conn._test_serialized_contents = conn.creation.serialize_db_to_string()


def pytest_collection_modifyitems(config, items):
    """Refuse to run a test that commits for real without `serialized_rollback=True` (tests/committed_db.py)."""
    from django.test import TestCase, TransactionTestCase
    from pytest_django.fixtures import validate_django_db

    from tests.committed_db import transactional_without_restore

    offenders = []
    for item in items:
        cls = getattr(item, "cls", None)
        if (cls is not None and issubclass(cls, TransactionTestCase) and not issubclass(cls, TestCase)
                and not cls.serialized_rollback):
            offenders.append(item.nodeid)   # a unittest-style committing test class
            continue
        marker = item.get_closest_marker("django_db")
        transaction, reset_sequences, _databases, serialized_rollback, _apps = (
            validate_django_db(marker) if marker else (False, False, None, False, None)
        )
        if transactional_without_restore(transaction, reset_sequences, serialized_rollback,
                                         getattr(item, "fixturenames", ())):
            offenders.append(item.nodeid)
    if offenders:
        raise pytest.UsageError(
            "These tests commit for real without `serialized_rollback=True`, so their teardown would empty the "
            "test database (docs/guides/testing.md, Gotchas):\n  " + "\n  ".join(offenders)
        )


@pytest.fixture(autouse=True)
def _clear_rarity_cache():
    """Drop the caches that would otherwise leak a population figure between tests.

    settings_test uses LocMemCache, which lives for the whole run, so anything cached inside one test
    leaks into every test after it. `rarity.community_size` counts linked profiles once an hour, so
    without this the FIRST test to grade anything would fix the denominator for the entire session and
    every later rarity assertion would be measured against the wrong population.

    Deliberately ONE KEY, not `cache.clear()`. A full clear is the better isolation and was tried first
    -- but it fails four unrelated tests (company list/detail, franchise detail, milestones) that assert
    query counts and currently pass only because an earlier test happened to warm a cache for them.
    That order-dependence is real and pre-existing (they fail in isolation on unchanged code too), but
    it is not this change's to fix. Widen this to cache.clear() when those four are made self-contained.

    The leaderboard PICKER caches are here for the same reason: they answer "which countries and editions
    have anyone in them", cached for an hour because they are viewer-independent and change roughly never.
    In a test run that means the first test to open a board fixes the country list for every test after
    it, so a test that creates a hunter in a new country finds their country unselectable.
    """
    from django.core.cache import cache

    from trophies.services.rarity import COMMUNITY_SIZE_CACHE_KEY

    # site_heartbeat_{date}_{hour} is deliberately NOT here: the consuming views only cache.get
    # (the hourly cron is the sole writer in prod), so a render can never warm it -- every test
    # that seeds it does its own try/finally delete. A future test that forgets the finally
    # would leak it; add the dated key here if that class of bug ever shows up.
    from trophies.management.commands.recompute_clean_standings import CURSOR_KEY
    from trophies.management.commands.recompute_rarity_standings import (
        CURSOR_KEY as RARITY_CURSOR_KEY,
    )

    # CURSOR_KEY is the Shovelware Free sweep's resume point, written with a SEVEN-DAY ttl. A test that
    # exercises the budget cap leaves one behind, so a later test calling `recompute_clean_standings`
    # bare would resume after it and silently skip profiles -- a cross-test leak that only shows up in a
    # group run, which is the same shape as the `lb:picker:` bug documented below.
    keys = [COMMUNITY_SIZE_CACHE_KEY, 'lb:picker:countries', 'lb:picker:editions', CURSOR_KEY, RARITY_CURSOR_KEY]

    def _drop():
        for key in keys:
            cache.delete(key)
        # The rest are keyed on the thing they describe -- a code set, a series slug, a job slug, a game
        # and its board -- so they have no single key to delete. LocMemCache exposes its own store, and
        # nothing in the suite relies on any `lb:picker:` entry surviving.
        #
        # Swept by PREFIX rather than by an enumerated list, because the list was the bug: the per-board
        # country pickers added in 2026-08 (`lb:picker:cc:*`) were not on it, so a fixture that reused a
        # series slug with different hunters got the previous test's country list -- which fails only in
        # a group run, never alone.
        store = getattr(cache, '_cache', None)
        if store is not None:
            for raw in [k for k in list(store) if 'lb:picker:' in k]:
                store.pop(raw, None)

    _drop()
    yield
    _drop()


@pytest.fixture
def user(db):
    """A saved CustomUser."""
    from tests.factories import UserFactory

    return UserFactory()


@pytest.fixture
def profile(db):
    """A saved Profile with a linked CustomUser."""
    from tests.factories import ProfileFactory

    return ProfileFactory()


@pytest.fixture
def ending_rule_settled(monkeypatch):
    """The two calendar dates the ending rule began with, moved long into the past. Without this a test that ends
    a membership would depend on the day it runs. The dates themselves are tested in `test_paid_through_decides`."""
    from datetime import datetime, timezone
    for name in ('SETTLED_BY_STAFF_BEFORE', 'TENURE_RULE_FROM'):
        monkeypatch.setattr(f'users.services.subscription_service.{name}', datetime(2020, 1, 1, tzinfo=timezone.utc))


@pytest.fixture
def on_commit_now(db, monkeypatch):
    """Run `transaction.on_commit` callbacks when the code under test would really commit: as its outermost
    `atomic()` ends. An ordinary test sits in a transaction of its own that never commits, so without this they
    never run, and a test that nothing was sent would pass whatever the code does. Not on the spot either: a
    callback that reads an object after the change would then see it from before."""
    from django.db import connection, transaction

    depth = len(connection.savepoint_ids)
    register, leave = transaction.on_commit, transaction.Atomic.__exit__

    def run_if_committed():
        if len(connection.savepoint_ids) > depth:
            return
        callbacks, connection.run_on_commit = connection.run_on_commit, []
        for _, fn, robust in callbacks:
            try:
                fn()
            except Exception:
                if not robust:
                    raise

    def on_commit(fn, using=None, robust=False):
        register(fn, using=using, robust=robust)
        run_if_committed()

    def exit_and_run(self, exc_type, exc_value, traceback):
        leave(self, exc_type, exc_value, traceback)
        if exc_type is None:
            run_if_committed()

    monkeypatch.setattr(transaction, 'on_commit', on_commit)
    monkeypatch.setattr(transaction.Atomic, '__exit__', exit_and_run)


@pytest.fixture
def fake_redis(monkeypatch):
    """Swap the raw redis client for an in-memory fake.

    Use in any test that exercises token_keeper / leaderboard code paths that
    talk to Redis directly (the Django cache framework already uses locmem in
    test settings). Extend the patch targets here as spine tests need them.
    """
    import fakeredis

    server = fakeredis.FakeServer()
    client = fakeredis.FakeStrictRedis(server=server)
    # NOTE: patch targets are added as spine tests are written, e.g.:
    #   monkeypatch.setattr("trophies.util_modules.cache.redis_client", client)
    return client
