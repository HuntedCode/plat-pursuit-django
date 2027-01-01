"""The finale's time when the rows were changed without it: a campaign from before there was such a column, and older code
running for a while after a rollback. What the hub opens on before the next save, and after it, must be the same thing."""
import datetime as dt
import random
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from anniversary.campaign import Campaign, invitation
from anniversary.models import CHAPTERS, OPENING, PLATINUM, AnniversaryEntry
from tests.anniversary_campaign import AFTER, change, make_campaign, release
from tests.engine.test_anniversary import HOUR, HUB, _clock, _has_its_day_from, _on_list, at

pytestmark = pytest.mark.django_db

DAY = dt.timedelta(days=1)
migration = import_module('anniversary.migrations.0005_finale_baseline')

#: Saves that have nothing to do with when anything opens.
EDITORIAL = {'a chapter': (3, {'body': 'Reworded.'}), 'the opening': (OPENING, {'invitation_text': 'Reworded.'}),
             'the seventh': (7, {'prompt': 'A question?'}), 'the Platinum': (PLATINUM, {'trophy_description': 'Reworded.'})}


def _older_code(position, when, **fields):
    """A save by code that knows nothing of the finale's time: the row and its `updated_at` change, and that is all."""
    AnniversaryEntry.objects.filter(position=position).update(updated_at=when, **fields)


def _made(**opening):
    """Everything written well ahead, by the clock the tests stand on."""
    with at(release(OPENING) - 5 * DAY):
        make_campaign(**({'invitation_ends_at': AFTER} | opening))


def _forget():
    AnniversaryEntry.objects.filter(position=OPENING).update(finale_opens_at=None)


def _migrate():
    migration.give_the_finale_its_time(apps, SimpleNamespace(connection=connection))


@pytest.mark.parametrize('what', list(EDITORIAL))
@pytest.mark.parametrize('later', [-DAY, 5 * HOUR, 23 * HOUR, DAY, 40 * DAY])
def test_an_editorial_save_never_starts_the_day_of_a_campaign_with_no_time_kept(client, what, later):
    """Before the finale, during its day, and long after it."""
    _made()
    _forget()
    position, fields = EDITORIAL[what]
    with at(release(7) + later):
        before = _on_list(client.get(HUB))
        change(position, **fields)
        assert _on_list(client.get(HUB)) is before is (later >= DAY), 'an edit changed what the hub opens on'
    assert _clock() == release(7)
    _has_its_day_from(client, release(7))


def test_a_rollback_in_the_middle_of_a_late_finales_day_leaves_the_day_alone(client):
    _made()
    change(PLATINUM, body='')
    late = release(7) + 2 * DAY
    with at(late):
        change(PLATINUM, body='Written at last.')
    _older_code(3, late + 2 * HOUR, body='Reworded by the older code.')
    with at(late + 5 * HOUR):
        change(OPENING, collection_title='Another placeholder')
    assert _clock() == late
    _has_its_day_from(client, late)


@pytest.mark.parametrize('position,moved,restored', [
    *((n, 2 * DAY + n * HOUR, when) for n in (4, 7) for when in (-HOUR, 3 * HOUR, 5 * DAY)),
    # Sooner, and only until the old time has passed too: from then on the rows read as a finale that opened late.
    (7, -5 * HOUR, -HOUR), (7, -5 * HOUR, 3 * HOUR),
])
def test_a_schedule_moved_by_older_code_is_the_one_that_counts(client, position, moved, restored):
    """Later or sooner; put right before the new time, during its day or after it."""
    _made()
    opens = release(7) + moved
    _older_code(position, release(6) - HOUR, release_at=opens)
    with at(opens + restored):
        change(3, body='Reworded.')
    assert _clock() == opens
    _has_its_day_from(client, opens)


TAKEN_DOWN = {'switched off': (OPENING, {'is_active': False}, {'is_active': True}), 'unfinished': (PLATINUM, {'body': ''}, {'body': 'Back.'}),
              'an earlier chapter': (2, {'trophy_alt': ''}, {'trophy_alt': 'Back.'}), 'put off': (7, {'release_at': AFTER}, {'release_at': release(7)})}


@pytest.mark.parametrize('edit_first', [False, True])
@pytest.mark.parametrize('how', list(TAKEN_DOWN))
@pytest.mark.parametrize('back', [9 * HOUR, 3 * DAY])
def test_a_day_cut_short_by_older_code_is_given_again(client, how, back, edit_first):
    """Taken down two hours into its day, and still down when the code comes back, that same day or later."""
    _made()
    position, down, up = TAKEN_DOWN[how]
    _older_code(position, release(7) + 2 * HOUR, **down)
    with at(release(7) + back):
        if edit_first:
            change(5, body='Reworded.')
        change(position, **up)
    assert _clock() == release(7) + back
    _has_its_day_from(client, release(7) + back)


@pytest.mark.parametrize('how', list(TAKEN_DOWN))
def test_a_day_that_was_had_is_not_given_again_whoever_took_it_down(client, how):
    _made()
    position, down, up = TAKEN_DOWN[how]
    _older_code(position, release(7) + DAY + HOUR, **down)
    with at(release(7) + 3 * DAY):
        change(position, **up)
        assert _on_list(client.get(HUB)) and invitation() is None
    assert _clock() == release(7)


@pytest.mark.parametrize('seed', range(12))
def test_whatever_is_done_a_rewording_never_moves_the_finale(client, seed):
    """Any run of changes, at any times: what is kept always fits the rows, so the pages, the card and the next save agree."""
    _made()
    pick = random.Random(seed)
    now = release(5)
    for _ in range(14):
        now += dt.timedelta(minutes=pick.randrange(1, 18 * 60))
        what = pick.choice(['switch', 'switch', 'words', 'words', 'time', 'time', 'time', 'back on schedule'])
        with at(now):
            if what == 'switch':
                change(OPENING, is_active=pick.random() < 0.6)
            elif what == 'words':
                change(pick.choice([3, 7, PLATINUM]), body=pick.choice(['', 'Written.', 'Written.']))
            elif what == 'time':
                change(pick.choice([4, 7]), release_at=now + dt.timedelta(minutes=pick.randrange(-30 * 60, 30 * 60)))
            else:
                change(7, release_at=release(7))
            kept = _clock()
            assert Campaign.load().kept_finale == kept, (what, now)
        with at(now + dt.timedelta(minutes=pick.randrange(1, 60))):
            change(5, prompt=f'Reworded {now}.')
            assert _clock() == kept, (what, now)


# ── The migration ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('now', [release(2), release(7) + 5 * HOUR, AFTER])
@pytest.mark.parametrize('latest', [7, 4])
def test_the_migration_gives_a_finished_campaign_its_schedule(client, now, latest):
    _made()
    opens = release(7) + (2 * HOUR if latest == 4 else 0 * HOUR)
    AnniversaryEntry.objects.filter(position=latest).update(release_at=opens)
    _forget()
    with at(now):
        _migrate()
        assert _clock() == opens
        change(3, body='Reworded.')
    _has_its_day_from(client, opens)


@pytest.mark.parametrize('position,fields', [(OPENING, {'is_active': False}), (PLATINUM, {'body': ''}), (7, {'trophy_grade': 'silver'}),
                                             (4, {'release_at': None}), (4, None)])
def test_the_migration_leaves_an_unfinished_one_to_the_save_that_finishes_it(client, position, fields):
    _made()
    rows = AnniversaryEntry.objects.filter(position=position)
    kept = AnniversaryEntry.objects.get(position=position)
    rows.delete() if fields is None else rows.update(**fields)
    _forget()
    late = release(7) + 6 * HOUR
    with at(late):
        _migrate()
        assert _clock() is None
        kept.pk = None if fields is None else kept.pk
        kept.save()
    assert _clock() == late
    _has_its_day_from(client, late)


def test_the_migration_keeps_a_time_that_is_already_there_and_minds_an_empty_table():
    _migrate()
    _made()
    change(PLATINUM, body='')
    late = release(7) + 6 * HOUR
    with at(late):
        change(PLATINUM, body='Written at last.')
        _migrate()
    assert _clock() == late


def test_the_migrations_idea_of_finished_is_the_sites():
    """Field by field, today. If a later change to `missing()` fails this, the migration stays as it is and this test goes."""
    make_campaign()
    names = [f.name for f in AnniversaryEntry._meta.fields if f.name not in ('id', 'position', 'updated_at')]
    for position in (OPENING, *CHAPTERS, PLATINUM):
        for name in names:
            entry = AnniversaryEntry.objects.get(position=position)
            setattr(entry, name, None if AnniversaryEntry._meta.get_field(name).null else '')
            assert migration.is_finished(entry) is not bool(entry.missing()), (position, name)
