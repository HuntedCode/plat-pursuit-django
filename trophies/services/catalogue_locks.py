"""The catalogue lock order, as a checked rule: every lock a catalogue operation takes goes through here.

A catalogue operation (one game's reassignment and the merge it triggers, a standalone merge, a guarded delete, a
multi-game apply) locks rows level by level and never goes back up:

| Level | Rows |
|---|---|
| `SPLIT` (L0) | the curated split's advisory lock |
| `GAME` (L1) | Game rows |
| `CONCEPT` (L2) | Concept rows: the doomed, the survivor, the delete target |
| `TROPHY_GROUP` (L3) | the doomed concept's trophy groups |
| `GAME_LIST` (L4) | the game lists holding the doomed concept |
| `MERGE_ROWS` (L5) | the rows a merge moves or drops, one table at a time in registry order |

Within a level, rows are taken in primary-key order. Two operations that both follow this order cannot deadlock on
these rows. The ledger enforces it: per database transaction it records every row held and its mode, and refuses
(`LockOrderError`) a lock that sorts below the highest one already held. Asking again for a row already held, in
the same or a weaker mode, is reuse and takes nothing. Asking for a stronger mode on a held row is refused: a
lock upgrade is where deadlocks come from.

Locks are only taken inside `operation()`, and only at its own savepoint depth, never inside a savepoint someone
else opened within it. Postgres releases the row locks taken inside a savepoint when that savepoint rolls back, so
a lock taken in one could be lost without the ledger knowing. When an `operation()` itself rolls back, the ledger
forgets what it took. Nested `operation()` blocks share one ledger, which lives until the transaction ends.

A caller may still run a whole operation inside a savepoint of its own. Once that savepoint has ended the ledger
cannot know whether it rolled back, so it forgets the rows taken in it: asked for again, they are really locked again.
The price is that the order is then only checked against what is still remembered.

`locks_held()` tells other code (the IGDB client) that this connection holds catalogue locks, so it can refuse to
make a network call while other workers wait on them.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field

from django.conf import settings
from django.db import connection, transaction

SPLIT = 0
GAME = 1
CONCEPT = 2
TROPHY_GROUP = 3
GAME_LIST = 4
MERGE_ROWS = 5

UPDATE = 'UPDATE'
KEY_SHARE = 'KEY SHARE'
_STRENGTH = {KEY_SHARE: 0, UPDATE: 1}

# `transaction_timeout` exists from PostgreSQL 17. Production and CI run 18; the dev docker-compose database is 15.
_TRANSACTION_TIMEOUT_MIN_VERSION = 170000


class LockOrderError(RuntimeError):
    """A catalogue lock asked for out of order, as an upgrade, or inside a nested savepoint. A bug in the caller."""


@dataclass
class _Frame:
    outside: tuple              # the savepoints open around this operation's atomic block
    depth: int                  # len(connection.savepoint_ids) inside it
    nested_savepoint: bool      # whether someone's savepoint lies between it and an operation around it
    outermost: bool             # whether its atomic block began the transaction
    taken: list = field(default_factory=list)


@dataclass
class _Ledger:
    root: tuple                 # what began the transaction (`_root_block`)
    xid: str | None = None      # the transaction the held rows belong to, recorded at the first lock
    held: dict = field(default_factory=dict)    # (label, pk) -> (rank, mode)
    within: dict = field(default_factory=dict)  # (label, pk) -> the savepoints the lock was taken in
    timed_within: tuple | None = None           # the savepoints `transaction_timeout` was set in
    ranks: dict = field(default_factory=dict)   # label -> rank, so one table is always taken at one rank
    frames: list = field(default_factory=list)
    high: tuple | None = None   # (rank, pk) of the highest row held

    def forget(self, keys):
        for key in keys:
            self.held.pop(key, None)
            self.within.pop(key, None)
        self.recompute_high()

    def recompute_high(self):
        self.high = max(((rank, pk) for (_, pk), (rank, _) in self.held.items()), default=None)


def _ledger():
    return getattr(connection, '_catalogue_ledger', None)


def _root_block():
    """What began this transaction: `(atomic block, its savepoint)`, or None in autocommit.

    The blocks Django's TestCase wraps every ordinary test in do not count (Django marks them, for `durable=True`): to
    the code under test they are not there. Under one, the block after them opens a savepoint, which tells two calls of
    the same `@atomic` function apart. In production there is none (None), and the transaction id does that."""
    for index, block in enumerate(connection.atomic_blocks):
        if not block._from_testcase:
            return block, connection.savepoint_ids[index - 1] if index else None
    return None


def _current_xid(assign=False):
    """This transaction's id. Only `assign=True` gives it one if it has none: an advisory lock, or a lock that
    found no rows, leaves a transaction without an id, and two such transactions would look the same."""
    function = 'pg_current_xact_id' if assign else 'pg_current_xact_id_if_assigned'
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {function}()::text')
        return cursor.fetchone()[0]


def _set_transaction_timeout():
    seconds = getattr(settings, 'CATALOGUE_TRANSACTION_TIMEOUT_SECONDS', None)
    if not seconds or connection.pg_version < _TRANSACTION_TIMEOUT_MIN_VERSION:
        return
    with connection.cursor() as cursor:
        # Counted from this statement, and it ends the SESSION when it fires, not just the transaction.
        #
        # Off first, because the server only starts its timer when none is running. A savepoint that rolled back takes
        # the setting with it and leaves the timer, even into this connection's next transaction, which would then be
        # ended on the old one's clock.
        cursor.execute("SELECT set_config('transaction_timeout', '0', true), "
                       "set_config('transaction_timeout', %s, true)", [f'{int(seconds)}s'])


def _still_open(savepoints):
    """Whether none of these savepoints has ended. Django never reuses a savepoint's name within a connection."""
    return tuple(connection.savepoint_ids[:len(savepoints)]) == savepoints


def _continues(ledger):
    """Whether `ledger` still describes the current transaction. The same block can begin several transactions in turn
    (an `@atomic` function reuses one), so the transaction id decides whenever rows are held."""
    if ledger is None or ledger.root != _root_block():
        return False
    return bool(ledger.frames) or bool(ledger.held) and ledger.xid == _current_xid()


@contextmanager
def operation(*, joins_transaction=False):
    """One catalogue operation: an atomic block whose catalogue locks are taken through `lock()`, in order.

    The first operation of a transaction bounds the rest of it with `transaction_timeout`
    (`settings.CATALOGUE_TRANSACTION_TIMEOUT_SECONDS`), so a merge can never hold its locks for long.

    `joins_transaction=True` is for locks meant to outlive this block: it refuses to run as a transaction of its own,
    where they would be released the moment the block ended.
    """
    outermost = _root_block() is None
    if outermost and joins_transaction:
        raise LockOrderError('these locks must be taken inside the transaction they protect')
    outside = tuple(connection.savepoint_ids)
    with transaction.atomic():
        ledger = _ledger()
        if not _continues(ledger):
            ledger = connection._catalogue_ledger = _Ledger(root=_root_block())
        ledger.forget([key for key, savepoints in ledger.within.items() if not _still_open(savepoints)])
        if ledger.timed_within is None or not _still_open(ledger.timed_within):
            _set_transaction_timeout()
            ledger.timed_within = outside
        around = ledger.frames[-1] if ledger.frames else None
        frame = _Frame(
            outside=outside, depth=len(connection.savepoint_ids), outermost=outermost,
            nested_savepoint=around is not None and (around.nested_savepoint or len(outside) != around.depth),
        )
        ledger.frames.append(frame)
        try:
            yield
        except BaseException:
            _forget(ledger, frame)
            raise
        else:
            if connection.needs_rollback:       # `set_rollback(True)`: this block ends quietly, and keeps nothing
                _forget(ledger, frame)
                return
            ledger.frames.pop()
            if outermost:
                connection._catalogue_ledger = None    # the transaction ends with this block
            elif ledger.frames:
                # This block's savepoint is released, and its locks now belong to the one around it.
                ledger.frames[-1].taken.extend(frame.taken)
                for key in frame.taken:
                    ledger.within[key] = ledger.frames[-1].outside


def _forget(ledger, frame):
    """This operation rolled back, and its locks with it."""
    ledger.frames.remove(frame)
    if frame.outermost:
        connection._catalogue_ledger = None
        return
    ledger.forget(frame.taken)


def lock(model, pks, *, rank, mode=UPDATE):
    """Lock the rows of `model` with these primary keys, in key order, at `rank` (a tuple starting with a level).

    Returns the set of primary keys locked or already held: a row that no longer exists is simply absent.
    Raises `LockOrderError` when called outside `operation()`, inside a nested savepoint, out of order, at a rank
    this table was not first taken at, or as an upgrade of a lock already held.
    """
    ledger = _ledger()
    if ledger is None or not ledger.frames:
        raise LockOrderError(f'{model._meta.label} locked outside catalogue_locks.operation()')
    frame = ledger.frames[-1]
    if len(connection.savepoint_ids) != frame.depth:
        raise LockOrderError(f'{model._meta.label} locked inside a nested savepoint')
    label = model._meta.label
    if ledger.ranks.setdefault(label, rank) != rank:
        raise LockOrderError(f'{label} locked at rank {rank}, but this transaction took it at {ledger.ranks[label]}')

    wanted = sorted(set(pks))
    held, new = set(), []
    for pk in wanted:
        current = ledger.held.get((label, pk))
        if current is None:
            new.append(pk)
        elif _STRENGTH[current[1]] < _STRENGTH[mode]:
            raise LockOrderError(f'{label} pk={pk} is held {current[1]}; upgrading it to {mode} could deadlock')
        else:
            held.add(pk)
    if not new:
        return held
    if frame.nested_savepoint:
        raise LockOrderError(f'{label} locked by an operation inside a nested savepoint')
    if ledger.high is not None and (rank, new[0]) < ledger.high:
        raise LockOrderError(f'{label} pk={new[0]} at rank {rank} is below a lock already held ({ledger.high})')

    opts = model._meta
    quote = connection.ops.quote_name
    pk_column = quote(opts.pk.column)
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT {pk_column} FROM {quote(opts.db_table)} WHERE {pk_column} = ANY(%s) '
            f'ORDER BY {pk_column} FOR {mode}',
            [new],
        )
        locked = [row[0] for row in cursor.fetchall()]
    for pk in locked:
        ledger.held[(label, pk)] = (rank, mode)
        ledger.within[(label, pk)] = frame.outside
        frame.taken.append((label, pk))
    if locked:
        ledger.high = max(ledger.high, (rank, locked[-1])) if ledger.high else (rank, locked[-1])
        if ledger.xid is None:
            ledger.xid = _current_xid(assign=True)
    return held | set(locked)


def lock_advisory(key):
    """Take the transaction-scoped advisory lock `key` at `SPLIT`, the top of the order."""
    ledger = _ledger()
    if ledger is None or not ledger.frames:
        raise LockOrderError('advisory lock taken outside catalogue_locks.operation()')
    frame = ledger.frames[-1]
    if len(connection.savepoint_ids) != frame.depth:
        raise LockOrderError('advisory lock taken inside a nested savepoint')
    entry = ('advisory', key)
    if entry in ledger.held:
        return
    if frame.nested_savepoint:
        raise LockOrderError('advisory lock taken by an operation inside a nested savepoint')
    if ledger.high is not None and ((SPLIT,), key) < ledger.high:
        raise LockOrderError(f'advisory lock {key} taken below a lock already held ({ledger.high})')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])
    ledger.held[entry] = ((SPLIT,), UPDATE)
    ledger.within[entry] = frame.outside
    frame.taken.append(entry)
    ledger.high = max(ledger.high, ((SPLIT,), key)) if ledger.high else ((SPLIT,), key)
    if ledger.xid is None:
        ledger.xid = _current_xid(assign=True)


def locks_held():
    """Whether this connection's current transaction holds catalogue locks."""
    ledger = _ledger()
    return bool(ledger and ledger.held) and _root_block() is not None and _continues(ledger)
