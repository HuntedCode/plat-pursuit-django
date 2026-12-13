"""Which database errors are worth trying again, for the sync worker and the manual commands.

Judged by SQLSTATE where the server sent one. The class alone is not enough: when `transaction_timeout` ends a session
in the middle of a statement, psycopg raises an `InternalError`, not an `OperationalError`. The message is the fallback,
for an error raised by code rather than the server and for a connection that died before the server could say why.
"""

from django.db import InternalError, OperationalError, connection

#: What to catch a database error as, so that the functions below see everything they classify.
RETRYABLE_CLASSES = (OperationalError, InternalError)

_DEADLOCK = '40P01'
_LOCK_TIMEOUT = '55P03'
#: The server ended the session or is not accepting one: transaction timeout, shutdown, crash, starting up.
_SESSION_ENDED = {'25P04', '57P01', '57P02', '57P03', '57P05'}
_CONNECTION_CLASS = '08'

_CONNECTION_PHRASES = (
    'connection failed', 'the connection is closed', 'the connection is lost', 'not yet accepting connections',
    'could not connect', 'could not receive data from server', 'could not send data to server',
    'server closed the connection', 'terminating connection', 'connection refused', 'connection timed out',
    'ssl connection has been closed', 'ssl syscall error', 'connection reset by peer',
    'database is locked',
)


def _sqlstate(exc):
    return getattr(exc.__cause__, 'sqlstate', None)


def lock_error(exc):
    """`'Deadlock'` or `'Lock timeout'` when another transaction's locks stopped this one, else None."""
    if not isinstance(exc, RETRYABLE_CLASSES):
        return None
    state, message = _sqlstate(exc), str(exc).lower()
    if state == _DEADLOCK or 'deadlock detected' in message:
        return 'Deadlock'
    if state == _LOCK_TIMEOUT or 'lock timeout' in message:
        return 'Lock timeout'
    return None


def is_connection_error(exc):
    """Whether the session is gone, or could not be opened. Django opens a new one for the next query."""
    if not isinstance(exc, RETRYABLE_CLASSES):
        return False
    state = _sqlstate(exc)
    if state is not None:
        return state in _SESSION_ENDED or state.startswith(_CONNECTION_CLASS)
    message = str(exc).lower()
    return any(phrase in message for phrase in _CONNECTION_PHRASES)


def is_transient(exc):
    """Whether running the same work again can succeed: a lost race for a lock, or a lost connection."""
    return lock_error(exc) is not None or is_connection_error(exc)


def drop_broken_connection():
    """Between the units of a batch, after one failed: close a connection the failure broke, so the next unit opens its
    own. Does nothing inside a transaction, where the connection is not this caller's to close."""
    if not connection.in_atomic_block:
        connection.close_if_unusable_or_obsolete()
