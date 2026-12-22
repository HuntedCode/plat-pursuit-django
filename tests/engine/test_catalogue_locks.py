"""The catalogue lock ledger: locks are only taken in the catalogue order, and the ledger always knows what it holds.

The ledger ignores the transaction Django wraps an ordinary test in, so each `operation()` here is a transaction of
its own, as it is in sync. Tests that need one inside a caller's transaction (an admin action's) open that
themselves. The committed tests at the end cover what only a real transaction boundary shows.
"""

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from tests.factories import ConceptFactory, GameFactory
from trophies.models import Concept, Game
from trophies.services import catalogue_locks
from trophies.services.catalogue_locks import (
    CONCEPT, GAME, KEY_SHARE, MERGE_ROWS, LockOrderError, lock, lock_advisory, locks_held, operation,
)

from trophies.services.concept_merge import hold_concept

pytestmark = pytest.mark.django_db


def _concepts(n):
    return sorted(ConceptFactory().pk for _ in range(n))


def test_a_lock_outside_an_operation_is_refused():
    with pytest.raises(LockOrderError, match='outside'):
        lock(Concept, [ConceptFactory().pk], rank=(CONCEPT,))


def test_locks_taken_down_the_order_are_granted_and_reported():
    game = GameFactory()
    low, high = _concepts(2)
    with operation():
        assert lock(Game, [game.pk], rank=(GAME,)) == {game.pk}
        assert lock(Concept, [high, low], rank=(CONCEPT,)) == {low, high}


def test_a_row_that_no_longer_exists_is_absent_from_the_result():
    pk = ConceptFactory().pk
    with operation():
        assert lock(Concept, [pk, pk + 10_000], rank=(CONCEPT,)) == {pk}


def test_going_back_up_a_level_is_refused():
    game = GameFactory()
    with operation():
        lock(Concept, _concepts(1), rank=(CONCEPT,))
        with pytest.raises(LockOrderError, match='below a lock already held'):
            lock(Game, [game.pk], rank=(GAME,))


def test_a_lower_key_at_the_same_level_after_a_higher_one_is_refused():
    low, high = _concepts(2)
    with operation():
        lock(Concept, [high], rank=(CONCEPT,))
        with pytest.raises(LockOrderError, match='below a lock already held'):
            lock(Concept, [low], rank=(CONCEPT,))


def test_one_table_is_always_taken_at_one_rank():
    with operation():
        lock(Concept, _concepts(1), rank=(CONCEPT,))
        with pytest.raises(LockOrderError, match='took it at'):
            lock(Concept, _concepts(1), rank=(MERGE_ROWS, 0))


def test_asking_again_for_a_held_row_is_reuse_even_below_the_high_mark():
    low, high = _concepts(2)
    with operation():
        lock(Concept, [low, high], rank=(CONCEPT,))
        assert lock(Concept, [low], rank=(CONCEPT,)) == {low}
        assert lock(Concept, [low], rank=(CONCEPT,), mode=KEY_SHARE) == {low}


def test_upgrading_a_held_lock_is_refused():
    pk = ConceptFactory().pk
    with operation():
        lock(Concept, [pk], rank=(CONCEPT,), mode=KEY_SHARE)
        with pytest.raises(LockOrderError, match='upgrading'):
            lock(Concept, [pk], rank=(CONCEPT,))


def test_a_lock_inside_a_savepoint_opened_within_the_operation_is_refused():
    with operation():
        with transaction.atomic():
            with pytest.raises(LockOrderError, match='nested savepoint'):
                lock(Concept, _concepts(1), rank=(CONCEPT,))


def test_an_operation_inside_such_a_savepoint_may_reuse_locks_but_take_none():
    """A merge called from code that wrapped it in `atomic()`: the savepoint could roll back on its own and release
    what was taken in it, while the operation around it goes on as if it were held."""
    low, high = _concepts(2)
    with operation():
        lock(Concept, [low], rank=(CONCEPT,))
        with transaction.atomic():
            with operation():
                assert lock(Concept, [low], rank=(CONCEPT,)) == {low}
                with pytest.raises(LockOrderError, match='nested savepoint'):
                    lock(Concept, [high], rank=(CONCEPT,))
                with operation():
                    with pytest.raises(LockOrderError, match='nested savepoint'):
                        lock(Concept, [high], rank=(CONCEPT,))


def test_nested_operations_share_one_ledger():
    low, high = _concepts(2)
    with operation():
        lock(Concept, [high], rank=(CONCEPT,))
        with operation():
            assert lock(Concept, [high], rank=(CONCEPT,)) == {high}
            with pytest.raises(LockOrderError):
                lock(Concept, [low], rank=(CONCEPT,))


def test_an_inner_operation_that_rolls_back_forgets_the_locks_it_took():
    """Its savepoint rolled back, so Postgres released those locks. The ledger must not think it still holds them,
    or a later lock would be wrongly refused, or a later reuse would wrongly take nothing."""
    low, high = _concepts(2)
    with operation():
        with pytest.raises(ZeroDivisionError):
            with operation():
                lock(Concept, [high], rank=(CONCEPT,))
                1 / 0
        assert lock(Concept, [low], rank=(CONCEPT,)) == {low}


def test_an_inner_operation_that_completes_hands_its_locks_to_the_outer_one():
    """If the outer one then rolls back, the inner one's locks went with it."""
    low, high = _concepts(2)
    with operation():
        with pytest.raises(ZeroDivisionError):
            with operation():
                with operation():
                    lock(Concept, [high], rank=(CONCEPT,))
                1 / 0
        assert lock(Concept, [low], rank=(CONCEPT,)) == {low}


def test_locks_handed_over_are_not_taken_twice_in_the_same_transaction():
    pk, = _concepts(1)
    with transaction.atomic():
        with operation(), operation():
            lock(Concept, [pk], rank=(CONCEPT,))
        with operation(), CaptureQueriesContext(connection) as queries:
            assert lock(Concept, [pk], rank=(CONCEPT,)) == {pk}
    assert not any('FOR UPDATE' in query['sql'] for query in queries)


def test_the_advisory_lock_is_refused_inside_a_savepoint_too():
    with operation():
        with transaction.atomic():
            with pytest.raises(LockOrderError, match='nested savepoint'):
                lock_advisory(1)
            with operation(), pytest.raises(LockOrderError, match='nested savepoint'):
                lock_advisory(1)


def test_the_locks_are_still_held_after_the_operation_while_its_transaction_lasts():
    """An operation inside someone else's transaction (an admin action's) keeps its locks until that commits."""
    assert not locks_held()
    with transaction.atomic():
        with operation():
            lock(Concept, _concepts(1), rank=(CONCEPT,))
            assert locks_held()
        assert locks_held()
    assert not locks_held()


def test_a_second_operation_in_the_same_transaction_continues_the_ledger():
    low, high = _concepts(2)
    with transaction.atomic():
        with operation():
            lock(Concept, [high], rank=(CONCEPT,))
        with operation():
            with pytest.raises(LockOrderError):
                lock(Concept, [low], rank=(CONCEPT,))


def test_operations_with_nothing_around_them_are_unrelated():
    low, high = _concepts(2)
    with operation():
        lock(Concept, [high], rank=(CONCEPT,))
    with operation():
        assert lock(Concept, [low], rank=(CONCEPT,)) == {low}


def test_one_atomic_function_called_twice_in_a_test_is_two_transactions_there_too():
    """The committed version is below. Here the savepoint under Django's test transaction tells the calls apart;
    without that, every ordinary test calling a service twice would look out of order."""
    low, high = _concepts(2)

    @transaction.atomic
    def take(pk):
        with operation():
            return lock(Concept, [pk], rank=(CONCEPT,))

    assert take(high) == {high}
    assert take(low) == {low}


def test_an_operation_rolled_back_without_an_exception_forgets_its_locks():
    """How a dry run ends (`set_rollback(True)`): Postgres has released the row, so the ledger must not claim it."""
    pk, = _concepts(1)
    with operation():
        with operation():
            lock(Concept, [pk], rank=(CONCEPT,))
            transaction.set_rollback(True)
        assert not locks_held()


def test_locks_meant_to_outlive_their_block_need_a_transaction_around_them():
    with pytest.raises(LockOrderError, match='inside the transaction they protect'):
        hold_concept(ConceptFactory().pk)


def test_holding_a_concept_lasts_until_the_callers_transaction_ends():
    pk, = _concepts(1)
    with transaction.atomic():
        assert hold_concept(pk) is True
        assert locks_held()
    assert not locks_held()


def test_holding_a_concept_already_locked_by_a_merge_takes_nothing_new():
    pk, = _concepts(1)
    with operation():
        lock(Concept, [pk], rank=(CONCEPT,))
        assert hold_concept(pk) is True


def test_the_advisory_lock_sits_above_everything():
    game = GameFactory()
    with operation():
        lock_advisory(7)
        lock(Game, [game.pk], rank=(GAME,))
        with pytest.raises(LockOrderError):
            lock_advisory(8)


def test_an_operation_bounds_its_transaction(settings):
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 120
    with operation():
        with connection.cursor() as cursor:
            cursor.execute('SHOW transaction_timeout')
            assert cursor.fetchone()[0] == '2min'


def test_no_bound_when_the_setting_is_off(settings):
    settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = None
    with operation():
        with connection.cursor() as cursor:
            cursor.execute('SHOW transaction_timeout')
            assert cursor.fetchone()[0] == '0'


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
class TestAcrossTransactions:

    def test_a_new_transaction_starts_a_new_ledger(self):
        """The rows the last transaction held were released at its end, even when nothing told the ledger."""
        low, high = _concepts(2)
        with transaction.atomic():
            with operation():
                lock(Concept, [high], rank=(CONCEPT,))
            assert locks_held()
        assert not locks_held()
        with transaction.atomic():
            with operation():
                assert lock(Concept, [low], rank=(CONCEPT,)) == {low}

    def test_a_transaction_holding_only_an_advisory_lock_is_still_told_apart(self):
        """An advisory lock gives a transaction no id of its own; the ledger must give it one."""
        with transaction.atomic():
            with operation():
                lock_advisory(7)
        with transaction.atomic():
            with operation():
                assert not catalogue_locks._ledger().held

    def test_one_atomic_function_called_twice_is_two_transactions(self):
        """`@atomic` reuses one block object, so the ledger cannot tell its calls apart by the block alone."""
        low, high = _concepts(2)

        @transaction.atomic
        def take(pk):
            with operation():
                return lock(Concept, [pk], rank=(CONCEPT,))

        assert take(high) == {high}
        assert take(low) == {low}

    def test_an_advisory_lock_in_one_atomic_function_called_twice_is_taken_twice(self):
        """Each call must reach Postgres: the first one's lock went with its transaction."""
        def held():
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = 7 "
                               'AND pid = pg_backend_pid()')
                return cursor.fetchone()[0]

        @transaction.atomic
        def take():
            with operation():
                lock_advisory(7)
                return held()

        assert (take(), held(), take()) == (1, 0, 1)

    def test_a_row_locked_in_a_savepoint_that_rolled_back_is_really_locked_again(self):
        """The database released it, so the ledger must not answer "already held"."""
        pk, = _concepts(1)
        with transaction.atomic():
            with pytest.raises(ZeroDivisionError):
                with transaction.atomic():
                    with operation():
                        lock(Concept, [pk], rank=(CONCEPT,))
                    1 / 0
            with operation():
                assert not locks_held()
                with CaptureQueriesContext(connection) as queries:
                    assert lock(Concept, [pk], rank=(CONCEPT,)) == {pk}
                assert any('FOR UPDATE' in query['sql'] for query in queries)

    def test_the_bound_is_set_again_when_the_savepoint_it_was_set_in_rolled_back(self, settings):
        settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS = 120

        def bound():
            with connection.cursor() as cursor:
                cursor.execute('SHOW transaction_timeout')
                return cursor.fetchone()[0]

        for operation_finished in (False, True):
            with transaction.atomic():
                with pytest.raises(ZeroDivisionError):
                    with transaction.atomic():
                        with operation():
                            lock(Concept, _concepts(1), rank=(CONCEPT,))
                            1 / operation_finished
                        1 / 0
                assert bound() == '0'
                with operation():
                    assert bound() == '2min'

    def test_an_outermost_operation_drops_its_ledger_when_it_ends(self):
        with operation():
            lock(Concept, _concepts(1), rank=(CONCEPT,))
        assert catalogue_locks._ledger() is None
