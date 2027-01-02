"""Erase a member's signatures, and their name and words on reports, in the same transaction as their account.

A trigger, so that older code after a rollback erases them too. If it fails the account is not deleted either, and can be tried
again. The signatures are locked before their reports are erased: a report being sent at that moment holds the same lock, so it is
either seen here or refused. Then every report involved, in one order, so that two members who reported each other can go at the same time. About the five seconds, and why this is a migration of its own, see 0002.
"""
from django.conf import settings
from django.db import migrations

WATCH = """
SET LOCAL lock_timeout = '5s';
CREATE FUNCTION guestbook_account_deleted() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM guestbook_signature WHERE user_id = OLD.id ORDER BY id FOR UPDATE;
    PERFORM 1 FROM guestbook_signaturereport
        WHERE reporter_id = OLD.id OR signature_id IN (SELECT id FROM guestbook_signature WHERE user_id = OLD.id) ORDER BY id FOR UPDATE;
    DELETE FROM guestbook_signaturereport WHERE signature_id IN (SELECT id FROM guestbook_signature WHERE user_id = OLD.id);
    DELETE FROM guestbook_signature WHERE user_id = OLD.id;
    UPDATE guestbook_signaturereport SET reporter_id = NULL, details = '' WHERE reporter_id = OLD.id;
    RETURN NULL;
END $$;
CREATE TRIGGER guestbook_account_deleted AFTER DELETE ON users_customuser
FOR EACH ROW EXECUTE FUNCTION guestbook_account_deleted();
"""
STOP = """
SET LOCAL lock_timeout = '5s';
DROP TRIGGER IF EXISTS guestbook_account_deleted ON users_customuser;
DROP FUNCTION IF EXISTS guestbook_account_deleted();
"""


class Migration(migrations.Migration):
    dependencies = [('guestbook', '0002_watch_identity'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [migrations.RunSQL(WATCH, STOP)]
