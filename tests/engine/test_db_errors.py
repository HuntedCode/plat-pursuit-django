"""Which database errors are retried, judged against what Postgres really sends.

The committed tests raise each error for real, including the one `transaction_timeout` causes: it ends the session, not
just the transaction, so what matters is that the caller can tell, that nothing was kept, and that the next piece of
work on the same thread gets a new connection.
"""

import time

import pytest
from django.db import DataError, InternalError, OperationalError, connection, transaction

from tests import concurrency
from tests.factories import ConceptFactory, GameFactory, UserConceptRatingFactory
from trophies.models import Concept, UserConceptRating
from trophies.services import checked_merge
from trophies.services.catalogue_locks import CONCEPT, lock, operation
from trophies.util_modules.db_errors import (
    RETRYABLE_CLASSES, drop_broken_connection, is_connection_error, is_transient, lock_error,
)

committed = pytest.mark.django_db(transaction=True, serialized_rollback=True)


# --- by message: errors that carry no SQLSTATE ----------------------------------------------------------------------


@pytest.mark.parametrize('message', [
    'connection failed: connection refused', 'the connection is closed', 'the connection is lost',
    'consuming input failed: server closed the connection unexpectedly', 'FATAL: the database system is not yet '
    'accepting connections', 'consuming input failed: could not receive data from server: Connection reset by peer',
    'connection timed out', 'SSL connection has been closed unexpectedly', 'SSL SYSCALL error: EOF detected',
    'SSL SYSCALL error: Connection reset by peer',
])
def test_a_connection_that_died_is_retried(message):
    error = OperationalError(message)
    assert is_connection_error(error) and is_transient(error)
    assert lock_error(error) is None


@pytest.mark.parametrize('error', [
    OperationalError('canceling statement due to statement timeout'),
    OperationalError('out of shared memory'),
    InternalError('current transaction is aborted, commands ignored until end of transaction block'),
    DataError('connection refused'),
    ValueError('deadlock detected'),
])
def test_anything_else_is_not(error):
    assert not is_transient(error)


# --- by SQLSTATE: the real thing --------------------------------------------------------------------------------------


@committed
def test_a_real_lock_timeout_is_named():
    concept = ConceptFactory()

    def wait_briefly():
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '100ms'")
            Concept.objects.select_for_update().get(pk=concept.pk)

    with transaction.atomic():
        Concept.objects.select_for_update().get(pk=concept.pk)
        with pytest.raises(OperationalError) as caught:
            concurrency.start(wait_briefly, 'waiter').finish()
    assert lock_error(caught.value) == 'Lock timeout'
    assert not is_connection_error(caught.value)


@committed
def test_a_real_deadlock_is_named():
    low, high = ConceptFactory(), ConceptFactory()

    def high_then_low():
        with transaction.atomic():
            Concept.objects.select_for_update().get(pk=high.pk)
            Concept.objects.select_for_update().get(pk=low.pk)

    errors = []
    other = None
    try:
        with transaction.atomic():
            Concept.objects.select_for_update().get(pk=low.pk)
            other = concurrency.start(high_then_low, 'other')
            other.wait_until_blocked()
            Concept.objects.select_for_update().get(pk=high.pk)
    except OperationalError as exc:
        errors.append(exc)
    try:
        other.finish()
    except OperationalError as exc:
        errors.append(exc)
    assert [lock_error(error) for error in errors] == ['Deadlock']


# --- the transaction timeout ------------------------------------------------------------------------------------------


def _backend_pid():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_backend_pid()')
        return cursor.fetchone()[0]


def _terminate(pid):
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_terminate_backend(%s)', [pid])


def _busy():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_sleep(5)')


def _idle():
    time.sleep(1.5)


@committed
@pytest.mark.parametrize('overrun', [_busy, _idle], ids=['in a statement', 'between statements'])
def test_an_operation_that_overruns_loses_its_session_and_the_next_one_gets_a_new_one(settings, overrun):
    """In a statement the error is an `InternalError`, between statements an `OperationalError`: both must be caught
    by `RETRYABLE_CLASSES` and read as a lost connection."""
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 1
    concept = ConceptFactory(unified_title='Before')
    old_session = _backend_pid()

    with pytest.raises(RETRYABLE_CLASSES) as caught:
        with operation():
            lock(Concept, [concept.pk], rank=(CONCEPT,))
            Concept.objects.filter(pk=concept.pk).update(unified_title='After')
            overrun()
            concept.refresh_from_db()

    assert is_connection_error(caught.value) and is_transient(caught.value)
    assert _backend_pid() != old_session
    concept.refresh_from_db()
    assert concept.unified_title == 'Before'
    with operation():
        assert lock(Concept, [concept.pk], rank=(CONCEPT,)) == {concept.pk}


def _sleep(seconds):
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_sleep(%s)', [seconds])


def _rolled_back_operation(settings, seconds):
    """An operation that set the limit inside a savepoint and was undone, in a transaction that went on."""
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = seconds
    with transaction.atomic():
        with pytest.raises(ZeroDivisionError), operation():
            1 / 0


@committed
def test_an_undone_operations_clock_does_not_end_the_next_one(settings):
    """Undoing the savepoint undoes the setting but not the server's running timer, which outlives the transaction."""
    _rolled_back_operation(settings, 1)
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 60
    with operation():
        _sleep(1.5)


@committed
def test_an_undone_operations_clock_does_not_replace_the_next_ones(settings):
    _rolled_back_operation(settings, 60)
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 1
    with pytest.raises(RETRYABLE_CLASSES) as caught, operation():
        _sleep(5)
    assert is_connection_error(caught.value)


@committed
def test_a_batch_replaces_a_connection_one_of_its_units_broke():
    broken = _backend_pid()
    concurrency.start(lambda: _terminate(broken), 'killer').finish()
    with pytest.raises(RETRYABLE_CLASSES) as caught:
        _backend_pid()
    assert is_connection_error(caught.value)
    drop_broken_connection()
    assert _backend_pid() != broken


@pytest.mark.django_db
def test_a_connection_inside_a_transaction_is_left_alone():
    drop_broken_connection()
    assert Concept.objects.count() >= 0, 'the test transaction is still usable'


@committed
def test_a_merge_that_overruns_changes_nothing_and_works_the_next_time(settings, monkeypatch):
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 1
    old, new = ConceptFactory(), ConceptFactory()
    game, rating = GameFactory(concept=old), UserConceptRatingFactory(concept=old)

    with monkeypatch.context() as slow:
        slow.setattr(checked_merge, '_after_locks', lambda *_: _idle())
        with pytest.raises(RETRYABLE_CLASSES) as caught:
            game.add_concept(new)
    assert is_transient(caught.value)
    game.refresh_from_db()
    assert game.concept_id == old.pk
    assert UserConceptRating.objects.get(pk=rating.pk).concept_id == old.pk

    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 60     # a busy test machine may need more than a second
    game.add_concept(new)
    assert UserConceptRating.objects.get(pk=rating.pk).concept_id == new.pk
    assert not Concept.objects.filter(pk=old.pk).exists()
