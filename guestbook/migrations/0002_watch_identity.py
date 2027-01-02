"""Count every change to who a PSN profile is, in the change's own transaction.

A trigger, because only the database sees every writer: sync jobs, bulk updates, and older code after a rollback. It runs for
a real change to one of five columns of a profile that is or was linked. An ordinary sync writes the same values back and never runs it.
If the count cannot be saved, neither is the change, so there is never a change nobody recorded.

THE LOCK. Creating a trigger waits for writes in progress on the profile table, and holds up new ones while it waits. So it gives up
after five seconds: the deploy stops with nothing changed, and can be run again. One table to a migration, because holding
two of them at once could deadlock with an account being deleted.

ANY SIGNATURE ALREADY THERE IS HELD until its writer agrees again: nobody was watching before this ran.
"""
from django.db import migrations

WATCH = """
SET LOCAL lock_timeout = '5s';
CREATE FUNCTION guestbook_identity_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO guestbook_identityversion AS kept (profile_id, number) VALUES (NEW.id, 1)
    ON CONFLICT (profile_id) DO UPDATE SET number = kept.number + 1;
    RETURN NULL;
END $$;
CREATE TRIGGER guestbook_identity_changed
AFTER UPDATE OF user_id, is_linked, psn_history_public, display_psn_username, account_id ON trophies_profile
FOR EACH ROW WHEN (
    (OLD.user_id IS NOT NULL OR NEW.user_id IS NOT NULL)
    AND (OLD.user_id, OLD.is_linked, OLD.psn_history_public, OLD.display_psn_username, OLD.account_id)
        IS DISTINCT FROM (NEW.user_id, NEW.is_linked, NEW.psn_history_public, NEW.display_psn_username, NEW.account_id)
) EXECUTE FUNCTION guestbook_identity_changed();
UPDATE guestbook_signature SET identity_version = NULL;
"""
STOP = """
SET LOCAL lock_timeout = '5s';
DROP TRIGGER IF EXISTS guestbook_identity_changed ON trophies_profile;
DROP FUNCTION IF EXISTS guestbook_identity_changed();
"""


class Migration(migrations.Migration):
    dependencies = [('guestbook', '0001_initial'), ('trophies', '0360_one_series_badge_type')]
    operations = [migrations.RunSQL(WATCH, STOP)]
