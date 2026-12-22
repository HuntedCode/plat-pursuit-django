"""Support for tests that commit to the database for real (`django_db(transaction=True)`).

Concurrency tests need real commits: two connections can only see each other's work, and wait on each other's
locks, outside the per-test transaction an ordinary test runs in. Django cleans up after such a test by FLUSHING
every table, which is what gutted the seeded Job catalog in 2026-08. The two pieces here make that safe:

- `restore_serialized_contents_after_flush` puts the migrated snapshot back as soon as the flush is done;
- `transactional_without_restore` is the rule the root conftest enforces at collection: a committing test must ask
  for that snapshot (`serialized_rollback=True`).

`tests/engine/test_committed_db.py` proves both.
"""


def restore_serialized_contents_after_flush():
    """Make a transactional test leave the database as it found it, not empty.

    With `serialized_rollback=True` Django restores a snapshot of the migrated database, but at the START of the
    next transactional test, not at the end of this one. pytest-django runs transactional tests last, so inside one
    run that is enough; with `--reuse-db`, the last one would leave the database empty for the NEXT run. Restoring
    right after the flush closes that gap. Idempotent: installing it twice wraps the flush once.
    """
    from django.db import connections
    from django.test import TransactionTestCase

    flush = TransactionTestCase._fixture_teardown
    if getattr(flush, "restores_serialized_contents", False):
        return

    def _fixture_teardown(self):
        flush(self)
        if not self.serialized_rollback:
            return
        for alias in self._databases_names(include_mirrors=False):
            conn = connections[alias]
            if hasattr(conn, "_test_serialized_contents"):
                conn.creation.deserialize_db_from_string(conn._test_serialized_contents)

    _fixture_teardown.restores_serialized_contents = True
    TransactionTestCase._fixture_teardown = _fixture_teardown


def transactional_without_restore(transaction, reset_sequences, serialized_rollback, fixturenames):
    """True when a test would commit for real but has not asked for the snapshot that puts the database back.

    The flags are the test's `django_db` marker settings. Such a test's teardown flush would leave every table
    empty, seeded catalogs included, for every later test and, with `--reuse-db`, every later run.
    """
    transactional = (
        transaction or reset_sequences or "transactional_db" in fixturenames or "live_server" in fixturenames
    )
    restores = serialized_rollback or "django_db_serialized_rollback" in fixturenames
    return bool(transactional and not restores)
