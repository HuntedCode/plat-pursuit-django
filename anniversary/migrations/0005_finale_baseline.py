"""Give a campaign that was already finished and switched on the time its last two trophies open.

Their schedule is that time, passed or not: it is what the pages went by before there was a column for it. Left empty, the
homepage card would not know when to go. Anything unfinished or switched off stays empty, and gets its time, and its full
day, from the save that completes it: nothing in the rows says whether it was ever out before.

"Finished" is written out here as it was when this was added. A migration must not follow `AnniversaryEntry.missing()`
wherever it goes next.
"""
from django.db import migrations

OPENING, FINAL_CHAPTER, PLATINUM = 0, 7, 8
CHAPTER = ('heading', 'body', 'release_at', 'environment_image', 'environment_alt')
TROPHY = ('trophy_name', 'trophy_description', 'trophy_image', 'trophy_alt')


def is_finished(entry):
    needs = {OPENING: CHAPTER, PLATINUM: ('body', *TROPHY)}.get(entry.position, (*CHAPTER, *TROPHY))
    grades = {OPENING: None, PLATINUM: None, FINAL_CHAPTER: ('gold',)}.get(entry.position, ('bronze', 'silver', 'gold'))
    return all(getattr(entry, name) for name in needs) and (grades is None or entry.trophy_grade in grades)


def give_the_finale_its_time(apps, schema_editor):
    entries = apps.get_model('anniversary', 'AnniversaryEntry').objects.using(schema_editor.connection.alias)
    rows = {entry.position: entry for entry in entries.all()}
    if len(rows) == PLATINUM + 1 and rows[OPENING].is_active and all(map(is_finished, rows.values())):
        opens = max(entry.release_at for entry in rows.values() if entry.position != PLATINUM)
        entries.filter(position=OPENING, finale_opens_at=None).update(finale_opens_at=opens)


class Migration(migrations.Migration):

    dependencies = [
        ("anniversary", "0004_finale_opens_at"),
    ]

    operations = [
        migrations.RunPython(give_the_finale_its_time, migrations.RunPython.noop),
    ]
