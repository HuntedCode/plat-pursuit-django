"""The ground the committed (real-transaction) tests stand on.

Concurrency tests commit for real, and Django cleans up after them by flushing every table. These tests prove the
flush is followed by a full restore (`tests/committed_db.py`), that a committing test which skips the restore is
refused at collection, and the two server facts the catalogue-integrity tests rely on: the Postgres major version,
and that foreign keys into Concept and ConceptTrophyGroup are checked at commit, not at each statement.
"""

import importlib.util
import re
import types
import unittest
from pathlib import Path

import pytest
from django.db import connection
from django.test import TransactionTestCase

from tests.committed_db import transactional_without_restore
from tests.factories import ConceptFactory

COMMITTED = pytest.mark.django_db(transaction=True, serialized_rollback=True)


@COMMITTED
def test_a_committing_test_leaves_the_seeded_database_exactly_as_it_found_it():
    """Run a committing test from inside this one and compare the whole database before and after.

    The inner test commits a concept; its teardown flushes every table, which on its own would leave the database
    empty (the 2026-08 loss of the Job catalog). The seeded Job catalog is the canary, and the full serialized
    comparison catches anything else the restore missed or left behind.
    """
    from trophies.models import Concept, Job

    snapshot = _as_restored(connection._test_serialized_contents)
    jobs = Job.objects.count()
    assert jobs > 0, 'the seeded Job catalog is the canary; an empty one proves nothing'
    assert _as_restored(connection.creation.serialize_db_to_string()) == snapshot, \
        'the database did not start at the snapshot'

    committed = []

    class _Commits(TransactionTestCase):
        serialized_rollback = True

        def test_commits(self):
            committed.append(ConceptFactory().concept_id)

    result = unittest.TestResult()
    # Called, not `.run()`: Django hangs its setup and its flush on `__call__`, and `.run()` skips both.
    _Commits('test_commits')(result)
    assert result.wasSuccessful(), result.errors + result.failures

    assert Job.objects.count() == jobs, 'the flush emptied the seeded catalog and nothing put it back'
    assert committed and not Concept.objects.filter(concept_id__in=committed).exists(), \
        'the committed concept survived the teardown'
    assert _as_restored(connection.creation.serialize_db_to_string()) == snapshot


def _as_restored(serialized):
    """The serialized database as a restore leaves it. The serializer cuts datetimes to milliseconds, so a seeded
    timestamp with under a millisecond of microseconds is written `...04.000Z`, restored as exactly `...04`, and
    serialized from then on as `...04Z`: the same value, spelled two ways. Normalised to the short spelling."""
    return re.sub(r'(T\d\d:\d\d:\d\d)\.000(Z|[+-]\d\d:\d\d)"', r'\1\2"', serialized)


def test_a_timestamp_restored_at_millisecond_precision_compares_equal():
    """The CI failure of 2026-12-07: one seeded Job's created_at had under a millisecond of microseconds."""
    seeded = '"created_at": "2026-12-07T05:34:04.000Z"}'
    restored = '"created_at": "2026-12-07T05:34:04Z"}'
    assert _as_restored(seeded) == _as_restored(restored)
    assert _as_restored('"t": "2026-12-07T05:34:04.120Z"') == '"t": "2026-12-07T05:34:04.120Z"', \
        'only an all-zero millisecond part is the same value'


@pytest.mark.django_db
def test_the_suite_runs_on_postgres_18():
    """Production runs PostgreSQL 18. Lock, timeout and constraint behaviour is tested against the same major
    version (CI's service image and docker-compose.test.yml)."""
    assert connection.vendor == 'postgresql'
    assert connection.pg_version // 10000 == 18, connection.pg_version


@pytest.mark.django_db
def test_every_foreign_key_into_concept_and_its_trophy_groups_is_checked_at_commit():
    """Django creates Postgres foreign keys DEFERRABLE INITIALLY DEFERRED, so a row pointing at a concept another
    transaction deleted fails at COMMIT, not at the INSERT. The deletion guards and their concurrency tests are
    written for that timing; a constraint checked immediately would fail earlier and in a different place."""
    from trophies.models import Concept, ConceptTrophyGroup

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT conrelid::regclass::text, conname, condeferrable, condeferred
            FROM pg_constraint
            WHERE contype = 'f' AND confrelid IN (%s::regclass, %s::regclass)
            """,
            [Concept._meta.db_table, ConceptTrophyGroup._meta.db_table],
        )
        rows = cursor.fetchall()

    assert len(rows) >= 30, f'expected every relationship into the two tables, found {len(rows)}'
    immediate = [(table, name) for table, name, deferrable, deferred in rows if not (deferrable and deferred)]
    assert immediate == []


@pytest.mark.parametrize('transaction, reset_sequences, serialized_rollback, fixtures, refused', [
    (True, False, False, (), True),
    (False, True, False, (), True),
    (False, False, False, ('transactional_db',), True),
    (False, False, False, ('live_server',), True),
    (True, False, True, (), False),
    (False, False, False, ('transactional_db', 'django_db_serialized_rollback'), False),
    (False, False, False, ('db',), False),
])
def test_a_committing_test_must_ask_for_the_restore(transaction, reset_sequences, serialized_rollback, fixtures,
                                                    refused):
    assert transactional_without_restore(transaction, reset_sequences, serialized_rollback, fixtures) is refused


def test_collection_refuses_a_committing_test_without_the_restore():
    """The rule is applied by the root conftest's collection hook, which stops the run before any test starts."""
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location('_root_conftest', root / 'conftest.py')
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)

    def item(nodeid, mark):
        return types.SimpleNamespace(nodeid=nodeid, fixturenames=('_django_db_helper',),
                                     get_closest_marker=lambda name: mark if name == 'django_db' else None)

    unsafe = item('tests/x.py::unsafe', pytest.mark.django_db(transaction=True).mark)
    safe = item('tests/x.py::safe', pytest.mark.django_db(transaction=True, serialized_rollback=True).mark)
    plain = item('tests/x.py::plain', pytest.mark.django_db.mark)

    conftest.pytest_collection_modifyitems(None, [safe, plain])
    with pytest.raises(pytest.UsageError, match=r'tests/x\.py::unsafe'):
        conftest.pytest_collection_modifyitems(None, [safe, unsafe, plain])


def test_collection_refuses_a_unittest_style_committing_class_without_the_restore():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location('_root_conftest', root / 'conftest.py')
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)

    class Unsafe(TransactionTestCase):
        pass

    class Safe(TransactionTestCase):
        serialized_rollback = True

    def item(nodeid, cls):
        return types.SimpleNamespace(nodeid=nodeid, cls=cls, fixturenames=(), get_closest_marker=lambda name: None)

    conftest.pytest_collection_modifyitems(None, [item('t.py::Safe::test', Safe)])
    with pytest.raises(pytest.UsageError, match=r't\.py::Unsafe::test'):
        conftest.pytest_collection_modifyitems(None, [item('t.py::Unsafe::test', Unsafe)])
