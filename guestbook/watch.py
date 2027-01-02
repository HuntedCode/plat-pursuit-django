"""Is the database keeping watch? Its two triggers are what remember a change of identity and erase with an account
(`models.py`). If either is missing, nobody can say what changed meanwhile, so the guestbook is not switched on."""
from django.db import connection

TRIGGERS = ('guestbook_identity_changed', 'guestbook_account_deleted')


def is_kept():
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(DISTINCT tgname) FROM pg_trigger WHERE tgname = ANY(%s) AND tgenabled IN ('O', 'A')", [list(TRIGGERS)])
        return cursor.fetchone()[0] == len(TRIGGERS)
