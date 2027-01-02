"""The anniversary, Journey and Trophy List: what is public, when, and what a page may say about the rest."""
import datetime as dt
import json
import logging
import re
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from anniversary.admin import fingerprint
from anniversary.campaign import Campaign, invitation
from anniversary.models import CHAPTERS, OPENING, PLATINUM, AnniversaryEntry
from core.sitemaps import StaticViewSitemap
from tests.anniversary_campaign import (AFTER, EASTERN, GRADES, HANDOVER, INVITATION_ENDS, SECOND, change, detailed_trophy_upload,
                                        make_campaign, make_entry, release, trophy_upload, upload)
from tests.factories import ProfileFactory, UserFactory
from tests.images import photo_with_gps

pytestmark = pytest.mark.django_db

HUB = '/anniversary/2027/'
OPENING_URL = f'{HUB}opening/'
TROPHIES_URL = f'{HUB}trophies/'


def chapter(n):
    return f'{HUB}{n}/'


def at(when):
    """Stand at `when`. Django's clock alone, not freezegun: the first request in a process imports the URLconf, and
    REST framework's throttles keep whatever `time.time` was at that moment, fake or not, for every later test."""
    return patch('django.utils.timezone.now', lambda: when.astimezone(dt.timezone.utc))


@pytest.fixture
def media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STORAGES = {**settings.STORAGES, 'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'}}
    return tmp_path


def _superuser(client):
    user = UserFactory(is_staff=True, is_superuser=True)
    client.force_login(user)
    return user


# ── Nothing, off, unfinished ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('url', [HUB, OPENING_URL, TROPHIES_URL, chapter(1), chapter(8)])
def test_an_empty_table_leaves_the_pages_unavailable_and_the_site_alone(client, url):
    assert client.get(url).status_code == 404
    home = client.get('/')
    assert home.status_code == 200 and 'anniversary' not in home.content.decode().lower().replace('css/', '')


@pytest.mark.parametrize('url', [HUB, OPENING_URL, TROPHIES_URL, chapter(1)])
def test_a_switched_off_campaign_is_unavailable_however_late_it_is(client, url):
    make_campaign(is_active=False)
    with at(AFTER):
        assert client.get(url).status_code == 404


def test_the_campaign_starts_switched_off():
    assert AnniversaryEntry().is_active is False


def test_an_unfinished_opening_keeps_the_whole_campaign_shut(client):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[OPENING].pk).update(body='')
    with at(AFTER):
        assert client.get(HUB).status_code == 404
        assert client.get(chapter(1)).status_code == 404
        assert invitation() is None


@pytest.mark.parametrize('field', ['heading', 'body', 'trophy_name', 'trophy_grade', 'trophy_description',
                                   'trophy_image', 'trophy_alt', 'environment_image', 'environment_alt', 'release_at'])
def test_an_unfinished_chapter_stays_locked_and_the_rest_carry_on(client, field):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[3].pk).update(**{field: None if field == 'release_at' else ''})
    with at(release(5)):
        assert client.get(chapter(3)).status_code == 302
        page = client.get(HUB)
    assert page.context['entry'].position == 5
    assert page.context['unlocked'] == 4


def test_a_due_but_unfinished_chapter_is_reported_once_not_once_per_visit(client, caplog):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[2].pk).update(body='')
    with at(release(4)), caplog.at_level(logging.ERROR, logger='anniversary'):
        client.get(HUB)
        client.get(HUB)
    assert [r.getMessage() for r in caplog.records if r.name.startswith('anniversary')] == [
        'Anniversary trophy 2 is due but unfinished, so it is still locked. Missing: text.']


def test_an_unfinished_platinum_is_reported_from_the_finales_second(client, caplog):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[PLATINUM].pk).update(body='')
    with caplog.at_level(logging.ERROR, logger='anniversary'):
        with at(release(7) - SECOND):
            client.get(HUB)
        assert 'Anniversary trophy' not in caplog.text
        with at(release(7)):
            client.get(HUB)
    assert 'Anniversary trophy 8 is due but unfinished' in caplog.text


def test_a_chapter_without_a_time_is_reported_once_it_holds_the_finale_back(client, caplog):
    """It has no moment of its own to miss, so nothing else would say why the last two never opened."""
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[4].pk).update(release_at=None)
    with caplog.at_level(logging.ERROR, logger='anniversary'):
        with at(release(7) - SECOND):
            client.get(HUB)
        assert 'Anniversary trophy' not in caplog.text
        with at(release(7)):
            client.get(HUB)
    assert 'Anniversary trophy 4 is due but unfinished, so it is still locked. Missing: release time.' in caplog.text


def test_a_preview_reports_nothing_overdue(client, caplog):
    """Its clock is not the real one: it would raise a false alarm, and silence the true one for an hour."""
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[2].pk).update(body='')
    with at(release(1)), caplog.at_level(logging.ERROR, logger='anniversary'):
        _superuser(client)      # in here, or the session is years out of date and this is the public page
        assert 'Team preview' in client.get(HUB + PREVIEW).content.decode()
        assert 'Anniversary trophy' not in caplog.text
    client.logout()
    with at(release(2)), caplog.at_level(logging.ERROR, logger='anniversary'):
        client.get(HUB)
    assert 'Anniversary trophy 2 is due but unfinished' in caplog.text


# ── The release boundaries ────────────────────────────────────────────────────────────────────────────────────

def test_the_opening_goes_public_on_its_second(client):
    make_campaign()
    with at(release(OPENING) - SECOND):
        assert client.get(HUB).status_code == 404
    with at(release(OPENING)):
        page = client.get(HUB)
    assert page.status_code == 200
    assert page.context['entry'].position == OPENING
    assert page.context['unlocked'] == 0
    assert page.content.decode().count('anv-tile--locked') == 8


@pytest.mark.parametrize('n', CHAPTERS)
def test_each_trophy_unlocks_on_its_second(client, n):
    make_campaign()
    with at(release(n) - SECOND):
        assert Campaign.load().released(n) is None
        early = client.get(chapter(n))
        assert client.get(HUB).context['entry'].position == n - 1
    assert (early.status_code, early['Location']) == (302, HUB)
    with at(release(n)):
        assert client.get(chapter(n)).context['entry'].position == n
        hub = client.get(HUB)
        assert hub.context['entry'].position == n, 'the hub features the newest chapter'
        assert hub.context['unlocked'] == (8 if n == 7 else n)
        for older in range(1, n):
            assert client.get(chapter(older)).status_code == 200, f'trophy {older} was withdrawn'


def test_the_platinum_arrives_with_the_seventh_and_not_a_second_before(client):
    make_campaign()
    with at(release(7) - SECOND):
        assert client.get(chapter(PLATINUM)).status_code == 302
        assert client.get(HUB).context['platinum'] is None
    with at(release(7)):
        assert client.get(chapter(PLATINUM)).context['entry'].position == PLATINUM
        hub = client.get(HUB)
    assert hub.context['entry'].position == 7 and hub.context['platinum'].position == PLATINUM
    assert 'Platinum unlocked' in hub.content.decode()


#: Everything that can hold the finale back: either half of it, or a chapter before it. (position, what is wrong)
HOLD_UPS = [(7, {'body': ''}), (7, {'release_at': None}), (7, None), (PLATINUM, {'body': ''}), (PLATINUM, {'trophy_image': ''}),
            (PLATINUM, None), (1, {'heading': ''}), (4, {'release_at': None}), (6, {'trophy_grade': ''}), (6, None)]


def _hold_up(rows, position, wrong):
    """Leave `position` unfinished, or without a row at all."""
    if wrong is None:
        rows[position].delete()
    else:
        change(position, **wrong)


@pytest.mark.parametrize('position,wrong', HOLD_UPS)
def test_the_last_two_open_together_or_not_at_all(client, position, wrong):
    """Six to eight. Never seven, in either view, at any address, however long the missing piece takes."""
    rows = make_campaign()
    _hold_up(rows, position, wrong)
    out = 6 if position in (7, PLATINUM) else 5
    newest = 5 if position == 6 else 6
    for when in (release(7) - SECOND, release(7), release(7) + SECOND, HANDOVER, AFTER):
        with at(when):
            hub, listed = client.get(HUB), client.get(TROPHIES_URL)
            for page in (hub, listed):
                assert page.context['unlocked'] == out and page.context['entry'].position == newest, when
            assert not _on_list(hub), 'an unfinished set is not an archive'
            for n in (7, PLATINUM):
                early = client.get(chapter(n))
                assert (early.status_code, early['Location']) == (302, HUB), (n, when)
                assert client.get(chapter(n), HTTP_HX_REQUEST='true')['HX-Redirect'] == HUB
                assert client.get(TROPHIES_URL, {'chapter': n}).context['entry'].position == newest
            if when >= release(7):
                rows_said = _rows(listed)
                assert rows_said[0].endswith('Coming soon')
                assert rows_said[7] == f'Hidden trophy {"" if (position, wrong) == (7, None) else "Gold "}Chapter 7 Coming soon'


@pytest.mark.parametrize('position', [4, 7, PLATINUM])
def test_a_late_finish_opens_the_last_two_at_the_same_moment(client, position):
    rows = make_campaign()
    _hold_up(rows, position, {'body': ''})
    with at(release(7) + dt.timedelta(hours=5)):
        assert client.get(HUB).context['unlocked'] == (5 if position == 4 else 6)
        change(position, body='Written at last.')
        hub = client.get(HUB)
        assert hub.context['unlocked'] == 8 and hub.context['entry'].position == 7
        assert hub.context['platinum'].position == PLATINUM and not _on_list(hub)
        assert client.get(chapter(PLATINUM)).context['scene'].position == 7


def test_the_platinum_cannot_be_given_a_release_time():
    entry = make_entry(PLATINUM, images=False)
    entry.release_at = AFTER
    with pytest.raises(ValidationError):
        entry.full_clean()
    with pytest.raises(IntegrityError), transaction.atomic():
        AnniversaryEntry.objects.filter(pk=entry.pk).update(release_at=AFTER)


def test_the_platinum_is_shown_with_the_final_chapters_picture(client):
    make_campaign()
    with at(AFTER):
        page = client.get(chapter(PLATINUM))
    assert page.context['scene'].position == 7
    assert 'Placeholder scene 7' in page.content.decode()


def test_the_opening_can_be_revisited_at_any_point(client):
    make_campaign()
    for when in (release(1), release(7), AFTER):
        with at(when):
            page = client.get(OPENING_URL)
        assert page.context['entry'].position == OPENING
        assert 'Placeholder body 0.' in page.content.decode()


def test_the_archive_outlives_the_invitation(client):
    make_campaign()
    with at(INVITATION_ENDS + dt.timedelta(days=400)):
        assert client.get(HUB).context['unlocked'] == 8
        assert 'Placeholder invitation' not in client.get('/').content.decode()


def test_switching_off_withdraws_everything_and_on_brings_it_back(client):
    make_campaign()
    with at(release(5)):
        assert 'Placeholder invitation' in client.get('/').content.decode()
        change(OPENING, is_active=False)
        assert client.get(chapter(2)).status_code == 404
        assert 'Placeholder invitation' not in client.get('/').content.decode()
        change(OPENING, is_active=True)
        assert client.get(chapter(2)).status_code == 200
        assert 'Placeholder invitation' in client.get('/').content.decode()


@pytest.mark.parametrize('bad', ['0/', '9/', '99/', 'nope/', '-1/'])
def test_an_address_that_never_existed_is_a_404(client, bad):
    make_campaign()
    with at(AFTER):
        assert client.get(HUB + bad).status_code == 404


# ── Which view the hub opens on ───────────────────────────────────────────────────────────────────────────────

def _on_list(response):
    return 'class="anv-rows"' in response.content.decode()


def test_the_hub_hands_over_to_the_trophy_list_a_full_day_after_the_finale(client):
    make_campaign()
    assert HANDOVER == dt.datetime(2032, 3, 20, 14, tzinfo=EASTERN)
    midnight = dt.datetime(2032, 3, 20, tzinfo=EASTERN)
    for when, expected in ((release(OPENING), False), (release(6), False), (release(7), False),
                           (midnight, False), (HANDOVER - SECOND, False), (HANDOVER, True), (HANDOVER + SECOND, True),
                           (AFTER, True)):
        with at(when):
            hub = client.get(HUB)
            assert _on_list(hub) is expected, when
            if when >= release(7):
                assert hub.context['entry'].position == 7, 'the finale stays featured, and selected in the archive'


def test_the_homepage_card_goes_as_the_hub_hands_over(client):
    make_campaign()
    for when, before in ((HANDOVER - SECOND, True), (HANDOVER, False), (HANDOVER + SECOND, False)):
        with at(when):
            assert ('Placeholder invitation' in client.get('/').content.decode()) is before, when
            assert _on_list(client.get(HUB)) is not before, when


def test_the_handover_keeps_its_time_of_day_across_a_clock_change():
    """The clocks go forward on 14 March 2032: 2 PM to 2 PM, not 3."""
    make_campaign()
    for n in CHAPTERS:
        change(n, release_at=dt.datetime(2032, 3, 13, 14, tzinfo=EASTERN))
    handover = dt.datetime(2032, 3, 14, 18, tzinfo=dt.timezone.utc)
    assert not Campaign.load(now=handover - SECOND).is_archive
    assert Campaign.load(now=handover).is_archive


def test_the_handover_waits_for_no_optional_artwork_or_card(client):
    make_campaign(cover_image='', social_image='', invitation_title='', invitation_ends_at=None)
    with at(HANDOVER - SECOND):
        assert not _on_list(client.get(HUB))
    with at(HANDOVER):
        assert _on_list(client.get(HUB))


def test_the_archive_needs_all_eight(client):
    """Before its time, and long after: a chapter taken down puts the Journey back, and its return the list."""
    make_campaign()
    with at(AFTER):
        assert _on_list(client.get(HUB))
        change(3, body='')
        hub = client.get(HUB)
        assert not _on_list(hub) and hub.context['unlocked'] == 5
        change(3, body='Back.')
        assert _on_list(client.get(HUB))


@pytest.mark.parametrize('moved', [4, 7])
def test_moving_a_late_time_gives_the_finale_its_full_day(client, moved):
    """The final chapter's own time, or that of an earlier one the finale has to wait for: the last two open then, are
    dated then, and are featured for a day from then."""
    make_campaign()
    late = release(7) + dt.timedelta(hours=29)      # past the handover that was planned
    change(moved, release_at=late)
    with at(late - SECOND):
        hub, listed = client.get(HUB), client.get(TROPHIES_URL)
        assert hub.context['unlocked'] == (5 if moved == 4 else 6) and not _on_list(hub)
        assert _rows(listed)[7] == 'Hidden trophy Gold Chapter 7 Opens Mar 20, 7 PM ET'
        assert _rows(listed)[0].endswith('Opens Mar 20, 7 PM ET')
    for when, archived in ((late, False), (late + dt.timedelta(days=1) - SECOND, False), (late + dt.timedelta(days=1), True)):
        with at(when):
            hub = client.get(HUB)
            assert hub.context['unlocked'] == 8 and _on_list(hub) is archived, when
    with at(late):
        listed = _rows(client.get(TROPHIES_URL))
    assert 'Unlocked together Mar 20, 2032' in listed[0] and 'Unlocked together Mar 20, 2032' in listed[7]


def test_the_archive_keeps_every_chapter_at_its_own_address(client):
    make_campaign()
    with at(AFTER):
        for n in range(1, 9):
            page = client.get(chapter(n))
            assert not _on_list(page) and page.context['entry'].position == n
        assert client.get(OPENING_URL).context['entry'].position == OPENING


def test_the_finale_goes_from_six_to_eight_in_both_views(client):
    make_campaign()
    for url in (HUB, TROPHIES_URL):
        with at(release(7) - SECOND):
            assert client.get(url).context['unlocked'] == 6
        with at(release(7)):
            page = client.get(url)
            assert page.context['unlocked'] == 8 and page.context['entry'].position == 7


# ── The Trophy List ───────────────────────────────────────────────────────────────────────────────────────────

def _text(response):
    return ' '.join(re.sub(r'<[^>]+>', ' ', response.content.decode()).split())


def _rows(response):
    """The list's rows as text, top to bottom."""
    found = re.findall(r'<(?:a|div) class="anv-row[ "].*?</li>', response.content.decode(), re.S)
    return [' '.join(re.sub(r'<[^>]+>', ' ', '<' + row.split('<', 1)[1]).split()) for row in found]


def test_the_list_puts_the_platinum_first_and_says_when_each_one_opens(client):
    make_campaign()
    with at(release(2)):
        page = client.get(TROPHIES_URL)
    rows = _rows(page)
    assert rows[0] == 'Hidden Platinum Platinum Unlocks with the seventh trophy Opens Mar 19, 2 PM ET'
    assert rows[1] == 'Placeholder trophy 1 Silver Placeholder description 1 Unlocked together Mar 13, 2032 &rarr;'
    assert rows[3] == 'Hidden trophy Gold Chapter 3 Opens Mar 15, 2 PM ET'
    assert len(rows) == 8
    with at(AFTER):
        assert _rows(client.get(TROPHIES_URL))[0] == (
            'Placeholder trophy 8 Platinum Placeholder description 8 Unlocked together Mar 19, 2032 &rarr;')


def test_a_time_with_minutes_shows_them(client):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[3].pk).update(release_at=release(3) + dt.timedelta(minutes=30))
    with at(release(2)):
        assert 'Opens Mar 15, 2:30 PM ET' in _text(client.get(TROPHIES_URL))


@pytest.mark.parametrize('trouble', ['unfinished', 'no time', 'no row'])
def test_a_trophy_with_nothing_to_promise_is_coming_soon(client, trouble):
    """And never the date it missed, or a word about why."""
    rows = make_campaign()
    if trouble == 'no row':
        rows[3].delete()
    else:
        AnniversaryEntry.objects.filter(pk=rows[3].pk).update(**{'body': ''} if trouble == 'unfinished' else {'release_at': None})
    with at(release(4)):
        grade = '' if trouble == 'no row' else 'Gold '
        assert _rows(client.get(TROPHIES_URL))[3] == f'Hidden trophy {grade}Chapter 3 Coming soon'
        assert 'Trophy 3 of 8, locked: Coming soon' in _text(client.get(HUB))


@pytest.mark.parametrize('n,percent', [(0, '0%'), (1, '12.5%'), (3, '37.5%'), (6, '75%'), (7, '100%')])
def test_the_percentage_is_the_real_one(client, n, percent):
    make_campaign()
    with at(release(n)):
        assert f'unlocked together {percent}' in _text(client.get(TROPHIES_URL))


def test_the_grade_totals_count_the_whole_set_or_stay_away(client):
    rows = make_campaign()
    with at(release(OPENING)):
        page = client.get(TROPHIES_URL)
        assert '0 of 8 unlocked together 0% The full set 1 Platinum 2 Gold 2 Silver 3 Bronze' in _text(page), 'a total read as progress'
        AnniversaryEntry.objects.filter(pk=rows[6].pk).update(trophy_grade='')
        assert 'anv-grades' not in client.get(TROPHIES_URL).content.decode()


@pytest.mark.parametrize('url', [TROPHIES_URL, chapter(7), chapter(8)])
def test_neither_view_claims_anything_for_the_reader(client, url):
    """The trophies belong to everyone. A signed-in hunter sees what a stranger sees."""
    make_campaign()
    with at(AFTER):
        stranger = client.get(url, HTTP_HX_REQUEST='true').content
        client.force_login(ProfileFactory().user)
        assert client.get(url, HTTP_HX_REQUEST='true').content == stranger
    words = re.sub(r'<[^>]+>', ' ', stranger.decode())
    assert not re.search(r'\b(earned|you|your|rarity|rare|common|xp)\b', words, re.I)


@pytest.mark.parametrize('n,label', [(0, 'Start here'), (3, 'Latest chapter'), (7, 'Latest chapter')])
def test_the_list_leads_to_the_newest_chapter(client, n, label):
    make_campaign()
    with at(release(n)):
        page = client.get(TROPHIES_URL)
    block = re.search(r'<a class="anv-latest".*?</a>', page.content.decode(), re.S).group()
    assert label in block and f'Placeholder heading {n}' in block
    assert f'href="{chapter(n) if n else OPENING_URL}"' in block


def test_switching_view_keeps_the_chapter(client):
    make_campaign()
    with at(release(5)):
        for url, kept in ((chapter(2), 2), (OPENING_URL, 0), (HUB, 5)):
            assert f'href="{TROPHIES_URL}?chapter={kept}"' in client.get(url).content.decode()
        page = client.get(f'{TROPHIES_URL}?chapter=2')
    html = page.content.decode()
    assert page.context['entry'].position == 2
    assert re.search(rf'<a class="pp-switch__chip" href="{chapter(2)}"[^>]*>Journey', html)
    assert html.count('aria-current="true"') == 1


@pytest.mark.parametrize('asked', ['4', '5', '8', '9', '99', '-1', 'x', '', '\u00b2', '<script>'])
def test_a_choice_that_is_not_open_is_ignored_without_comment(client, asked):
    """Locked, unfinished or nonsense: the same page as no choice at all, to the byte."""
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[4].pk).update(body='')
    with at(release(3)):
        expected = client.get(TROPHIES_URL, HTTP_HX_REQUEST='true')
        found = client.get(TROPHIES_URL, {'chapter': asked}, HTTP_HX_REQUEST='true')
    assert found.status_code == 200 and found.content == expected.content


def test_the_collection_has_standard_words_until_it_is_given_its_own(client):
    make_campaign(collection_title='', collection_intro='')
    with at(release(1)):
        page = client.get(TROPHIES_URL)
    assert 'Platinum Pursuit Anniversary' in _text(page) and 'it unlocks for everyone.' in _text(page)
    assert '<title>Platinum Pursuit Anniversary' in page.content.decode()


def test_the_cover_is_the_openings_picture_until_there_is_one(client):
    rows = make_campaign(focal_x=20, focal_y=70)
    with at(release(1)):
        block = re.search(r'<div class="anv-cover">.*?</div>', client.get(TROPHIES_URL).content.decode(), re.S).group()
        assert 'scene-small-0.webp' in block and 'object-position: 20% 70%' in block and 'Placeholder scene 0' in block
        AnniversaryEntry.objects.filter(pk=rows[OPENING].pk).update(
            cover_image='anniversary/cover.webp', cover_small='anniversary/cover-small.webp', cover_alt='Placeholder cover')
        block = re.search(r'<div class="anv-cover">.*?</div>', client.get(TROPHIES_URL).content.decode(), re.S).group()
    assert 'cover-small.webp 300w' in block and 'alt="Placeholder cover"' in block and 'scene-small-0' not in block


# ── Moving through the Journey ────────────────────────────────────────────────────────────────────────────────

def _steps(response):
    return ' '.join(re.sub(r'<[^>]+>', ' ', re.search(r'<nav class="anv-steps".*?</nav>', response.content.decode(), re.S)
                           .group()).split())


def test_previous_and_next_walk_the_open_chapters(client):
    make_campaign()
    with at(release(3)):
        assert _steps(client.get(OPENING_URL)) == 'Next &rarr; Placeholder heading 1'
        assert _steps(client.get(chapter(2))) == '&larr; Previous Placeholder heading 1 Next &rarr; Placeholder heading 3'
        assert _steps(client.get(chapter(3))) == '&larr; Previous Placeholder heading 2 Next Opens Mar 16, 2 PM ET'
    with at(release(7)):
        assert _steps(client.get(chapter(7))) == '&larr; Previous Placeholder heading 6 Next &rarr; Placeholder trophy 8'
        assert _steps(client.get(chapter(8))) == '&larr; Previous Placeholder heading 7 The full set &rarr; Trophy List'


def test_previous_and_next_step_over_a_chapter_that_is_not_ready(client):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[2].pk).update(body='')
    with at(release(3)):
        assert _steps(client.get(chapter(1))) == '&larr; Previous Placeholder heading 0 Next &rarr; Placeholder heading 3'
        assert _steps(client.get(chapter(3))).endswith('Next Opens Mar 16, 2 PM ET'), 'the late one hid the next one'
    with at(release(7)):
        assert _steps(client.get(chapter(6))).endswith('Next Coming soon'), 'the finale is waiting for the late one'


@pytest.mark.parametrize('n', [0, 3])
def test_the_opening_is_picture_then_welcome_then_trophies(client, n):
    """In that order in the page itself, so a phone, a screen reader and a desktop all get the same one. A returning
    visitor has a way past the welcome before it, and a way to the whole list after it."""
    make_campaign()
    with at(release(n)):
        html = client.get(OPENING_URL).content.decode()
        chapter_page = client.get(chapter(3)).content.decode() if n else ''
    marks = ['href="#anniversary-timeline"', 'class="anv-scene"', 'Placeholder body 0.', 'id="anniversary-timeline"',
             f'href="{TROPHIES_URL}?chapter=0" hx-get="{TROPHIES_URL}?chapter=0">All trophies', 'class="anv-rail"', 'class="anv-steps"']
    places = [html.index(mark) for mark in marks]
    assert places == sorted(places), dict(zip(marks, places))
    assert html.count('Placeholder body 0.') == html.count('id="anniversary-timeline"') == 1
    if n:
        assert '#anniversary-timeline' not in chapter_page and 'anv-welcome' not in chapter_page


def _one_timeline(html, phone=False):
    """A chapter as one kind of screen shows it: without the timeline that is hidden there."""
    return re.sub(r'<nav class="anv-timeline {}".*?</nav>'.format('max-md:hidden' if phone else 'md:hidden'), '', html, flags=re.S)


@pytest.mark.parametrize('n', CHAPTERS)
def test_a_chapter_is_read_in_the_order_each_screen_shows_it(client, n):
    """On a phone the trophy and the words come first, and the timeline sits with Previous and Next. Wider, it is under the picture."""
    make_campaign()
    change(n, prompt='A question?')
    with at(release(7)):
        html = client.get(chapter(n)).content.decode()
    picture, timeline, steps = 'class="anv-scene"', 'class="anv-rail"', 'class="anv-steps"'
    words = ['class="anv-award"', f'Placeholder body {n}.', 'A question?', *(['class="anv-plat"'] if n == 7 else [])]
    for phone, order in ((True, [picture, *words, timeline, steps]), (False, [picture, timeline, *words, steps])):
        shown = _one_timeline(html, phone)
        places = [shown.index(mark) for mark in ('<h1', *order)]
        assert places == sorted(places) and shown.count(timeline) == 1, (phone, places)


def test_the_opening_and_the_platinum_have_one_timeline_for_every_screen(client):
    make_campaign()
    with at(release(7)):
        for url in (OPENING_URL, chapter(8)):
            html = client.get(url).content.decode()
            assert html.count('class="anv-rail"') == html.count('class="anv-timeline"') == 1
            assert html.index('class="anv-scene"') < html.index('class="anv-rail"') < html.index('<article')


def test_every_open_trophy_says_its_grade_in_words(client):
    """In the timeline, beside its chapter and in the list. The cup's colour is never the only sign of it."""
    make_campaign()
    with at(release(7)):
        journey, listed = client.get(chapter(3)), _rows(client.get(TROPHIES_URL))
    tiles = [' '.join(re.sub(r'<[^>]+>', ' ', tile).split())
             for tile in re.findall(r'class="anv-tile"[^>]*>(.*?)</a>', _one_timeline(journey.content.decode()), re.S)]
    labels = [GRADES[n].capitalize() for n in CHAPTERS] + ['Platinum']
    assert tiles == [f'Trophy {n} of 8: Placeholder trophy {n} {label}' for n, label in enumerate(labels, 1)]
    assert all(f'Placeholder trophy {n} {label} ' in row for (n, label), row in zip(enumerate(labels, 1), listed[1:] + listed[:1]))
    assert 'Gold trophy Placeholder trophy 3 Placeholder description 3' in _text(journey)


def test_the_platinum_goes_by_its_own_name_with_the_seventh_picture(client):
    make_campaign()
    with at(release(7)):
        html = client.get(chapter(PLATINUM)).content.decode()
    assert re.search(r'<h1[^>]*>Placeholder trophy 8</h1>', html) and 'Placeholder body 8.' in html
    assert '<title>Placeholder trophy 8' in html and 'scene-7.webp' in html


# ── Confidentiality ───────────────────────────────────────────────────────────────────────────────────────────

def _secrets(n):
    """Everything that belongs to position `n`, words and file names alike."""
    words = ['heading', 'body', 'trophy', 'art', 'description', 'scene', 'prompt', 'link']
    return [f'Placeholder {word} {n}' for word in words] + [f'{kind}-{n}.webp' for kind in
                                                            ('scene', 'scene-small', 'art', 'art-small')] + [f'/placeholder-{n}/']


def _every_page(client, when, htmx=False):
    """Both views at every address and every selection, open or not, and the homepage."""
    urls = [HUB, OPENING_URL, *(chapter(k) for k in range(1, 10)), TROPHIES_URL,
            *(f'{TROPHIES_URL}?chapter={k}' for k in range(0, 10))]
    for k in range(0, 9):
        AnniversaryEntry.objects.filter(position=k).update(
            prompt=f'Placeholder prompt {k}', link_url=f'/placeholder-{k}/', link_label=f'Placeholder link {k}')
    with at(when):
        return [client.get(url, **({'HTTP_HX_REQUEST': 'true'} if htmx else {})) for url in urls] + [client.get('/')]


@pytest.mark.parametrize('htmx', [False, True])
@pytest.mark.parametrize('n', range(0, 7))
def test_no_page_says_anything_about_a_locked_trophy(client, n, htmx):
    make_campaign()
    for response in _every_page(client, release(n), htmx):
        said = response.content.decode() + json.dumps(dict(response.headers))
        for locked in range(n + 1, 9):
            for secret in _secrets(locked):
                assert secret not in said, f'{response.request["PATH_INFO"]} gave away {secret!r}'
            assert f'{HUB}{locked}/' not in response.content.decode(), f'a link to locked trophy {locked}'


@pytest.mark.parametrize('htmx', [False, True])
@pytest.mark.parametrize('position', [4, 7, PLATINUM])
def test_a_finale_that_is_held_back_says_nothing_about_either_half(client, position, htmx):
    """Its time has passed and one half may be finished. Nothing of either may show."""
    rows = make_campaign()
    _hold_up(rows, position, {'body': ''})
    for when in (release(7), AFTER):
        for response in _every_page(client, when, htmx):
            said = response.content.decode() + json.dumps(dict(response.headers))
            for locked in {position, 7, PLATINUM}:
                for secret in _secrets(locked):
                    assert secret not in said, f'{response.request["PATH_INFO"]} gave away {secret!r}'
                assert f'{HUB}{locked}/' not in response.content.decode()
        with at(when):
            answers = {(r.status_code, r['Location'], r['Cache-Control'], r.content)
                       for r in (client.get(chapter(n)) for n in (7, PLATINUM))}
        assert len(answers) == 1


def test_a_held_back_finale_looks_the_same_whichever_half_is_late(client):
    """To the byte, in both views: the seventh unfinished or untimed, or the Platinum unfinished or missing."""
    hold_ups = [*(h for h in HOLD_UPS if h[0] in (7, PLATINUM) and h != (7, None)), (7, {'trophy_name': ''})]
    seen = set()
    for position, wrong in hold_ups:
        AnniversaryEntry.objects.all().delete()
        _hold_up(make_campaign(), position, wrong)
        with at(release(7)):
            seen.add(tuple(client.get(url, HTTP_HX_REQUEST='true').content for url in (HUB, chapter(6), TROPHIES_URL)))
    assert len(seen) == 1


@pytest.mark.parametrize('htmx', [False, True])
@pytest.mark.parametrize('n', range(0, 7))
def test_a_title_that_repeats_a_locked_name_gives_away_nothing_else(client, n, htmx):
    """The collection's title is public from the opening, whatever words it uses. If they are a locked trophy's, they may
    turn up exactly where any other title would have, and every other secret is still searched for."""
    rows = make_campaign()
    plain = [r.content.decode() for r in _every_page(client, release(n), htmx)]
    name = rows[PLATINUM].trophy_name
    AnniversaryEntry.objects.filter(position=OPENING).update(collection_title=name)
    shared = [r.content.decode() for r in _every_page(client, release(n), htmx)]
    assert any(name in page for page in shared)
    for before, after in zip(plain, shared, strict=True):
        assert name not in before
        assert after.count(name) == before.count('Placeholder collection') - before.count('Placeholder collection line')
        for secret in _secrets(PLATINUM):
            assert secret == name or secret not in after


@pytest.mark.parametrize('n', range(0, 7))
def test_every_locked_trophy_says_its_own_grade_and_nothing_else(client, n):
    """In both views, from the opening: the cup, the word, and what the colour is taken from."""
    make_campaign()
    with at(release(n)):
        listed, journey = client.get(TROPHIES_URL).content.decode(), client.get(HUB).content.decode()
    rows = re.findall(r'<div class="anv-row anv-row--locked".*?</li>', listed, re.S)
    tiles = re.findall(r'<div class="anv-tile anv-tile--locked".*?</li>', _one_timeline(journey), re.S)
    assert len(rows) == len(tiles) == 8 - n
    grades = GRADES | {PLATINUM: 'platinum'}
    for blocks in (rows[1:] + rows[:1], tiles):
        for position, block in zip(range(n + 1, 9), blocks, strict=True):
            assert re.findall(r'data-grade="(\w*)"', block) == [grades[position]]
            assert re.search(rf'<span class="anv-grade">\s*<svg.*?</svg>\s*<span>{grades[position].capitalize()}</span></span>', block, re.S)
            assert '<a ' not in block and '<img' not in block and '/media/' not in block


@pytest.mark.parametrize('position,grade', [(3, ''), (3, 'Gold'), (3, 'junk'), (7, ''), (7, 'silver'), (7, 'junk')])
def test_a_grade_that_is_lost_or_wrong_is_never_shown_or_guessed(client, position, grade):
    """However it got there. That trophy stays locked with no grade, the totals step aside, and the last two stay shut."""
    make_campaign()
    AnniversaryEntry.objects.filter(position=position).update(trophy_grade=grade)
    with at(release(OPENING)):
        listed, journey = client.get(TROPHIES_URL), client.get(HUB)
        assert _rows(listed)[position].startswith(f'Hidden trophy Chapter {position} Opens')
        assert f'Trophy {position} of 8, locked: opens Mar {12 + position} 2 PM ET Trophy' in _text(journey)
        assert 'anv-grades' not in listed.content.decode()
        if grade:
            assert f'data-grade="{grade}"' not in re.search(rf'<li>(?:(?!<li>).)*Chapter {position}<.*?</li>', listed.content.decode(), re.S).group()
    for when in (release(7), AFTER):
        with at(when):
            assert client.get(HUB).context['unlocked'] == (5 if position == 3 else 6)
            assert {client.get(chapter(n)).status_code for n in (position, 7, PLATINUM)} == {302}


@pytest.mark.parametrize('url', [HUB, TROPHIES_URL])
def test_a_public_template_is_never_handed_the_unreleased_rows(client, url):
    """What a page prints is checked above. This checks what it could print if someone edited the template."""
    make_campaign()
    with at(release(3)):
        response = client.get(url)
    held = [value for layer in response.context for scope in layer.dicts for value in scope.values()]
    assert not any(isinstance(value, Campaign) or isinstance(getattr(value, 'campaign', None), Campaign) for value in held)
    entries = [v for v in held if isinstance(v, AnniversaryEntry)] + [s.entry for s in response.context['slots'] if s.entry]
    assert {e.position for e in entries} == {OPENING, 1, 2, 3}


def test_an_early_link_says_the_same_whatever_the_reason(client):
    """Early, unfinished and never created must be indistinguishable, or a prober learns the state of the staging."""
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[4].pk).update(body='')
    rows[5].delete()
    with at(release(3)):
        answers = {(r.status_code, r['Location'], r['Cache-Control'], r.content)
                   for r in (client.get(chapter(n)) for n in (4, 5, 6, PLATINUM))}
    assert len(answers) == 1


def test_every_answer_is_private_and_unstorable(client):
    make_campaign()
    with at(release(OPENING) - SECOND):      # kept by a cache, "not here yet" would outlive the opening
        for url in (HUB, TROPHIES_URL, chapter(1), f'{HUB}99/'):
            early = client.get(url)
            assert early.status_code == 404 and 'no-store' in early['Cache-Control'], url
    with at(release(2)):
        for response in (client.get(HUB), client.get(chapter(1)), client.get(chapter(5)), client.get(TROPHIES_URL),
                         client.get(HUB, HTTP_HX_REQUEST='true'), client.get(TROPHIES_URL, HTTP_HX_REQUEST='true')):
            assert 'no-store' in response['Cache-Control'] and 'private' in response['Cache-Control']
            assert 'HX-Request' in response['Vary']


def test_link_previews_use_the_neutral_image_on_every_page(client):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[OPENING].pk).update(social_image='anniversary/neutral.jpg')
    with at(AFTER):
        for url in (HUB, TROPHIES_URL, chapter(3), chapter(8)):
            html = client.get(url).content.decode()
            for tag in ('og:image', 'twitter:image'):
                value = re.search(rf'"{tag}" content="([^"]+)"', html).group(1)
                assert value.startswith('http') and value.endswith('/anniversary/neutral.jpg'), value


def test_the_sitemap_mentions_the_hub_only_once_it_is_open():
    make_campaign()
    with at(release(OPENING) - SECOND):
        assert 'anniversary' not in StaticViewSitemap().items()
    with at(release(OPENING)):
        assert 'anniversary' in StaticViewSitemap().items()


# ── htmx, and the page itself ─────────────────────────────────────────────────────────────────────────────────

def test_an_htmx_selection_gets_the_display_alone_and_a_page_title(client):
    make_campaign()
    with at(release(3)):
        body = client.get(chapter(2), HTTP_HX_REQUEST='true').content.decode()
    assert '<html' not in body and body.count('id="anniversary-stage"') == 1
    assert '<title>Placeholder heading 2 - Platinum Pursuit</title>' in body


def test_an_htmx_request_for_a_locked_trophy_is_sent_to_the_hub(client):
    """A plain redirect would swap the hub into the display under the locked trophy's address."""
    make_campaign()
    with at(release(3)):
        response = client.get(chapter(6), HTTP_HX_REQUEST='true')
    assert response.status_code == 200 and response['HX-Redirect'] == HUB


def test_the_rail_names_each_trophy_its_grade_and_its_state(client):
    make_campaign()
    with at(release(3)):
        raw = _one_timeline(client.get(chapter(3)).content.decode())
    html = ' '.join(re.sub(r'<[^>]+>', ' ', raw).split())
    assert 'Trophy 3 of 8: Placeholder trophy 3 Gold' in html
    assert 'Trophy 4 of 8, locked: opens Mar 16 2 PM ET Bronze Trophy 5' in html
    assert '3 of 8 unlocked together' in html
    assert raw.count('aria-current="step"') == 1


def test_editorial_text_is_shown_as_typed_never_as_markup(client):
    rows = make_campaign()
    AnniversaryEntry.objects.filter(pk=rows[1].pk).update(
        body='<script>alert(1)</script>\n\n<b>bold</b>', heading='<i>h</i>', prompt='<u>p</u>')
    with at(release(1)):
        html = client.get(chapter(1)).content.decode()
    for raw in ('<script>alert(1)', '<b>bold', '<i>h</i>', '<u>p</u>'):
        assert raw not in html
    assert '&lt;b&gt;bold&lt;/b&gt;' in html


def test_a_prompt_and_its_link_appear_only_when_written(client):
    rows = make_campaign()
    with at(release(1)):
        assert 'anv-prompt' not in client.get(chapter(1)).content.decode()
        AnniversaryEntry.objects.filter(pk=rows[1].pk).update(
            prompt='What was yours?', link_url='/badges/', link_label='See the badges')
        html = client.get(chapter(1)).content.decode()
    assert 'What was yours?' in html and 'href="/badges/">See the badges</a>' in html


def test_the_hub_reads_the_table_once(client, django_assert_num_queries):
    make_campaign()
    with at(AFTER), django_assert_num_queries(1):
        Campaign.load().slots
    with at(AFTER):
        client.get(HUB)      # warm whatever the page chrome caches
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries:
            client.get(HUB)
    assert sum('anniversary_anniversaryentry' in q['sql'] for q in queries) == 1


# ── The team preview ──────────────────────────────────────────────────────────────────────────────────────────

PREVIEW = '?preview=anniversary'


@pytest.mark.parametrize('who', ['anonymous', 'member', 'moderator', 'admin'])
def test_the_preview_door_is_shut_to_everyone_but_a_superuser(client, who):
    """The site's other previews open for staff and moderators. The founder closed this one to them."""
    make_campaign(is_active=False)
    if who != 'anonymous':
        user = UserFactory()
        if who != 'member':
            user.role = who
        user.save()
        client.force_login(user)
    for url in (HUB, OPENING_URL, TROPHIES_URL, chapter(3)):
        assert client.get(url + PREVIEW).status_code == 404
        assert client.get(url + PREVIEW, HTTP_HX_REQUEST='true').status_code == 404
    assert 'Placeholder' not in client.get('/' + PREVIEW).content.decode()


def test_the_preview_never_moves_the_clock_for_a_visitor(client):
    make_campaign()
    with at(release(2)):
        response = client.get(f'{chapter(6)}{PREVIEW}&at=2032-06-01T10:00')
    assert response.status_code == 302


@pytest.mark.parametrize('url', [HUB, TROPHIES_URL])
def test_a_superuser_sees_staged_content_before_it_is_on(client, url):
    make_campaign(is_active=False)
    _superuser(client)
    page = client.get(url + PREVIEW)
    html = page.content.decode()
    assert page.context['unlocked'] == 8 and 'Team preview' in html and 'The campaign is off' in html
    assert 'content="noindex, nofollow"' in html and 'no-store' in page['Cache-Control']
    assert f'href="{chapter(3)}?preview=anniversary"' in html, 'a preview link that leaves the preview'


def test_the_preview_can_stand_at_a_moment(client):
    make_campaign(is_active=False)
    _superuser(client)
    page = client.get(f'{HUB}{PREVIEW}&at=2032-03-14T14:00')
    assert page.context['unlocked'] == 2
    assert 'as of Mar 14, 2032, 2:00 PM Eastern' in page.content.decode()
    assert client.get(f'{HUB}{PREVIEW}&at=2032-03-14T13:59').context['unlocked'] == 1
    assert client.get(f'{HUB}{PREVIEW}&at=nonsense').context['unlocked'] == 8
    assert client.get(f'{HUB}{PREVIEW}&at=2032-02-31T10:00').context['unlocked'] == 8


@pytest.mark.parametrize('position', [7, PLATINUM])
def test_a_preview_keeps_the_last_two_together_and_says_what_is_missing(client, position):
    """It shows what a visitor would get, so an unfinished half holds the other back here too."""
    rows = make_campaign(is_active=False)
    _hold_up(rows, position, {'body': ''})
    _superuser(client)
    for moment in ('', '&at=2032-03-19T14:00', '&at=2032-03-20T14:00'):
        page = client.get(HUB + PREVIEW + moment)
        assert page.context['unlocked'] == 6 and not _on_list(page)
        assert client.get(chapter(7) + PREVIEW + moment).status_code == 302
    assert f'{rows[position]}: needs text.' in page.content.decode()
    AnniversaryEntry.objects.filter(pk=rows[position].pk).update(body='Written.')
    for moment, archived in (('&at=2032-03-19T13:59:59', False), ('&at=2032-03-19T14:00', False),
                             ('&at=2032-03-20T13:59:59', False), ('&at=2032-03-20T14:00', True)):
        page = client.get(HUB + PREVIEW + moment)
        assert page.context['unlocked'] == (6 if '13:59' in moment and '-19T' in moment else 8), moment
        assert _on_list(page) is archived, moment


def test_a_preview_with_nothing_staged_lists_the_work(client):
    _superuser(client)
    page = client.get(HUB + PREVIEW)
    assert page.status_code == 200 and '9 things to finish' in page.content.decode()


# ── The homepage ──────────────────────────────────────────────────────────────────────────────────────────────

def _visit_home(client, state):
    if state != 'anonymous':
        profile = ProfileFactory(**{'no_psn': {'is_linked': False},
                                    'syncing': {'is_linked': True, 'sync_status': 'syncing'},
                                    'synced': {'is_linked': True, 'sync_status': 'synced'}}[state])
        client.force_login(profile.user)
    return client.get('/')


STATES = ['anonymous', 'no_psn', 'syncing', 'synced']
#: What each state's page is for. The card must never cost the visitor this.
STATE_JOB = {'anonymous': 'data-land-search', 'no_psn': '/link-psn/', 'syncing': 'data-sync-card', 'synced': 'data-home-syncnow'}


@pytest.mark.parametrize('state', STATES)
def test_the_card_shows_on_every_homepage_inside_its_window_only(client, state):
    make_campaign()
    with at(INVITATION_ENDS - SECOND):
        response = _visit_home(client, state)
        assert response.context['home_state'] == state
        html = response.content.decode()
        assert html.count('Placeholder invitation text.') == 1 and f'href="{HUB}"' in html
    for outside in (release(OPENING) - SECOND, INVITATION_ENDS):
        with at(outside):
            assert 'Placeholder invitation' not in client.get('/').content.decode()


@pytest.mark.parametrize('state', STATES)
def test_the_homepage_still_does_its_job_with_the_card_up(client, state):
    make_campaign()
    with at(release(3)):
        html = _visit_home(client, state).content.decode()
    assert STATE_JOB[state] in html
    card = html.index('Placeholder invitation text.')
    assert html.index('<h1') < card, 'the card sits above the page it is a guest on'


@pytest.mark.parametrize('state', STATES)
def test_a_broken_campaign_never_breaks_the_homepage(client, state, monkeypatch, caplog):
    def boom():
        raise RuntimeError('no table')
    monkeypatch.setattr('anniversary.campaign._opening_if_on', boom)
    assert _visit_home(client, state).status_code == 200
    assert 'invitation could not be worked out' in caplog.text


def test_the_card_costs_every_homepage_one_small_query(django_assert_num_queries):
    """On or off. It is the price of never showing a card that has been taken down."""
    with django_assert_num_queries(1):
        assert invitation() is None
    make_campaign()
    with at(release(1)), django_assert_num_queries(1) as seen:
        assert invitation()
    assert 'LIMIT 1' in seen[0]['sql']


#: Every way to take the card down, and what each does.
WITHDRAWALS = {'switched off': lambda: change(OPENING, is_active=False), 'title cleared': lambda: change(OPENING, invitation_title=''),
               'postponed': lambda: change(OPENING, release_at=AFTER), 'unfinished': lambda: change(OPENING, body=''),
               'removed': lambda: AnniversaryEntry.objects.get(position=OPENING).delete(),
               'behind the model\'s back': lambda: AnniversaryEntry.objects.filter(position=OPENING).update(is_active=False)}


@pytest.mark.parametrize('how', list(WITHDRAWALS))
@pytest.mark.parametrize('when', [release(3), release(7)])
def test_the_card_goes_with_the_save_that_takes_it_down(client, how, when):
    """During the week, and during the finale's day, when it is the hub's change and not a typed end that would close it."""
    make_campaign()
    with at(when):
        assert 'Placeholder invitation' in client.get('/').content.decode()
        WITHDRAWALS[how]()
        assert 'Placeholder invitation' not in client.get('/').content.decode()


def test_the_card_does_not_depend_on_the_cache(client, monkeypatch):
    """Not to appear, and not to go: a server that has lost the cache can still take it down everywhere."""
    class Broken:
        def __getattr__(self, name):
            raise ConnectionError('no cache')
    make_campaign()
    monkeypatch.setattr('anniversary.campaign.cache', Broken())
    with at(release(3)):
        assert invitation()['title'] == 'Placeholder invitation'
        change(OPENING, is_active=False)
        assert invitation() is None


HOUR = dt.timedelta(hours=1)


@pytest.mark.parametrize('typed,ends', [
    (release(5), release(5)),                       # before the finale: as typed
    (release(7), release(7)),
    (release(7) + SECOND, HANDOVER),                # up when the finale opens: it stays for the whole day
    (HANDOVER - HOUR, HANDOVER), (HANDOVER, HANDOVER), (AFTER, HANDOVER),
])
def test_when_the_card_ends(client, typed, ends):
    make_campaign(invitation_ends_at=typed)
    for when, up in ((ends - SECOND, True), (ends, False), (ends + SECOND, False), (AFTER + HOUR, False)):
        with at(when):
            assert bool(invitation()) is up, when


def test_the_card_stops_at_its_typed_end_if_the_finale_never_opens():
    make_campaign()
    change(PLATINUM, body='')
    for when, up in ((INVITATION_ENDS - SECOND, True), (INVITATION_ENDS, False), (AFTER, False)):
        with at(when):
            assert bool(invitation()) is up


def test_a_finale_that_opens_after_the_card_has_ended_does_not_bring_it_back(client):
    make_campaign()
    change(PLATINUM, body='')
    with at(INVITATION_ENDS + HOUR):
        assert invitation() is None
        change(PLATINUM, body='Written at last.')
        assert client.get(HUB).context['unlocked'] == 8 and not _on_list(client.get(HUB)), 'the finale still gets its day'
        assert invitation() is None


def test_a_withdrawal_after_the_typed_end_does_not_bring_the_card_back():
    """Past its typed end and up only because of the finale's day, it goes with the finale and stays gone."""
    make_campaign(invitation_ends_at=release(7) + HOUR)
    with at(release(7) + 2 * HOUR):
        assert invitation()
        change(4, body='')
        assert invitation() is None
        change(4, body='Back.')
        assert invitation() is None


# ── The finale's day ──────────────────────────────────────────────────────────────────────────────────────────

def _clock():
    return AnniversaryEntry.objects.values_list('finale_opens_at', flat=True).get(position=OPENING)


def _has_its_day_from(client, opened):
    """Journey and card for exactly a day from `opened`, then the Trophy List and no card, on the same second."""
    day = dt.timedelta(days=1)
    for when, over in ((opened, False), (opened + day - SECOND, False), (opened + day, True), (opened + 30 * day, True)):
        with at(when):
            hub = client.get(HUB)
            assert hub.context['unlocked'] == 8 and hub.context['entry'].position == 7, when
            assert _on_list(hub) is over and bool(invitation()) is not over, when


def test_a_finale_that_is_ready_early_opens_on_schedule_with_nobody_there(client):
    make_campaign()
    assert _clock() == release(7), 'kept ahead, so nothing has to be written or visited at the time'
    _has_its_day_from(client, release(7))


def test_nothing_is_kept_until_the_whole_set_is_ready_and_on():
    rows = make_campaign(is_active=False)
    assert _clock() is None
    change(PLATINUM, trophy_name='')
    change(OPENING, is_active=True)
    assert _clock() is None
    change(PLATINUM, trophy_name=rows[PLATINUM].trophy_name)
    assert _clock() == release(7)


@pytest.mark.parametrize('position', [1, 4, 7, PLATINUM])
def test_content_finished_late_still_gets_a_full_day(client, position):
    """With nobody moving a release time. The last two are dated by when they opened, too."""
    make_campaign(invitation_ends_at=AFTER)
    change(position, body='')
    late = release(7) + dt.timedelta(days=2, hours=3)
    with at(late):
        change(position, body='Written at last.')
        listed = _rows(client.get(TROPHIES_URL))
    assert _clock() == late
    assert 'Unlocked together Mar 21, 2032' in listed[0] and 'Unlocked together Mar 21, 2032' in listed[7]
    assert 'Unlocked together Mar 18, 2032' in listed[6], 'an earlier trophy was redated'
    _has_its_day_from(client, late)


def test_a_campaign_switched_on_late_still_gives_the_finale_its_day(client):
    make_campaign(is_active=False, invitation_ends_at=AFTER)
    late = release(7) + dt.timedelta(days=5)
    with at(late):
        change(OPENING, is_active=True)
    _has_its_day_from(client, late)


@pytest.mark.parametrize('position,moved,now,opens', [
    (7, release(7) + 5 * HOUR, release(6), release(7) + 5 * HOUR),          # put off before it opens
    (7, release(6) + 5 * HOUR, release(6), release(6) + 5 * HOUR),          # brought forward
    (7, release(6), release(6) + 3 * HOUR, release(6) + 3 * HOUR),          # brought forward into the past: it opens now
    (4, release(7) + 9 * HOUR, release(3), release(7) + 9 * HOUR),          # an earlier one the last two must wait for
    (7, release(7) + 9 * HOUR, release(7) + HOUR, release(7) + 9 * HOUR),   # put off on the day itself
    (OPENING, release(7) + 9 * HOUR, release(7) + HOUR, release(7) + 9 * HOUR),
])
def test_moving_a_release_moves_the_finales_day(client, position, moved, now, opens):
    make_campaign(invitation_ends_at=AFTER)
    with at(now):
        change(position, release_at=moved)
    assert _clock() == opens
    with at(opens - SECOND):
        shown = client.get(HUB)
        if moved > now:
            assert shown.status_code == 404 if position == OPENING else shown.context['unlocked'] < 8
    _has_its_day_from(client, opens)


@pytest.mark.parametrize('position', [4, 7])
def test_a_release_moved_to_a_later_moment_that_has_passed_keeps_one_time_for_everything(client, position):
    """The last two stay out. The hub, the card and every save after it go by the new time."""
    make_campaign(invitation_ends_at=AFTER)
    moved = release(7) + 20 * HOUR
    with at(moved + HOUR):
        change(position, release_at=moved)
        assert client.get(HUB).context['unlocked'] == 8
    assert _clock() == moved
    with at(release(7) + 30 * HOUR):
        change(3, body='Reworded.')
    assert _clock() == moved
    _has_its_day_from(client, moved)


#: Taking the last two down and putting them back: (down, up)
ROUND_TRIPS = {
    'switched off': (lambda: change(OPENING, is_active=False), lambda: change(OPENING, is_active=True)),
    'content': (lambda: change(PLATINUM, body=''), lambda: change(PLATINUM, body='Back.')),
    'an earlier chapter': (lambda: change(2, trophy_alt=''), lambda: change(2, trophy_alt='Back.')),
    'its time': (lambda: change(7, release_at=AFTER), lambda: change(7, release_at=release(7))),
    'the row': (lambda: AnniversaryEntry.objects.filter(position=PLATINUM).delete(), lambda: _put_back(PLATINUM)),
}


def _put_back(position):
    make_entry(position, images=False)
    change(position)


@pytest.mark.parametrize('how', list(ROUND_TRIPS))
def test_a_return_during_its_day_starts_a_fresh_one(client, how):
    down, up = ROUND_TRIPS[how]
    make_campaign(invitation_ends_at=AFTER)
    with at(release(7) + 20 * HOUR):
        down()
        assert how == 'switched off' or client.get(HUB).context['unlocked'] < 8
    back = release(7) + 23 * HOUR
    with at(back):
        up()
    assert _clock() == back
    _has_its_day_from(client, back)


@pytest.mark.parametrize('how', list(ROUND_TRIPS))
def test_a_return_after_its_day_does_not_start_another(client, how):
    down, up = ROUND_TRIPS[how]
    make_campaign(invitation_ends_at=AFTER)
    with at(HANDOVER):
        down()
        assert invitation() is None
    with at(HANDOVER + 5 * HOUR):
        up()
        assert _on_list(client.get(HUB)) and client.get(HUB).context['unlocked'] == 8
        assert invitation() is None
    assert _clock() == release(7)


def test_only_a_change_that_matters_touches_the_clock(client):
    """Not a visit, not a preview at any moment, not an unrelated edit, before the finale, during its day or after it."""
    make_campaign()
    for when in (release(2), release(7) + HOUR, AFTER):
        with at(when):
            for url in (HUB, chapter(7), chapter(8), TROPHIES_URL, '/'):
                client.get(url)
            change(3, body='Reworded.')
            change(OPENING, invitation_text=f'Reworded at {when}.', collection_title='Another placeholder')
            change(PLATINUM, trophy_description='Reworded.')
            _superuser(client)
            before = _contents()
            for moment in ('', '&at=2032-03-19T14:00', '&at=2032-06-01T10:00'):
                assert client.get(HUB + PREVIEW + moment).status_code == 200
            assert _contents() == before
            client.logout()
        assert _clock() == release(7), when


def test_an_old_copy_of_the_opening_does_not_put_an_old_time_back():
    """Two tabs: the opening was read before the finale's time moved, and saved after."""
    make_campaign()
    old = AnniversaryEntry.objects.get(position=OPENING)
    change(7, release_at=release(7) + HOUR)
    old.body = 'Reworded.'
    old.save()
    assert _clock() == old.finale_opens_at == release(7) + HOUR


def test_an_old_copy_of_the_opening_does_not_start_the_finales_day_again():
    """The same two tabs, when the last two opened late: the old copy has no time in it at all."""
    make_campaign()
    change(PLATINUM, trophy_description='')
    old = AnniversaryEntry.objects.get(position=OPENING)
    assert old.finale_opens_at is None
    with at(release(7) + 3 * HOUR):
        change(PLATINUM, trophy_description='Finished late.')
    with at(release(7) + 10 * HOUR):
        old.body = 'Reworded.'
        old.save()
    assert _clock() == old.finale_opens_at == release(7) + 3 * HOUR


@pytest.mark.parametrize('who', ['moderator', 'admin', 'superuser'])
@pytest.mark.parametrize('slug', ['anniversary', 'landing', 'syncing', 'launch-welcome', 'whats-new', 'career-markers', 'career-markers&n=12'])
def test_no_cache_may_keep_a_homepage_preview(client, who, slug):
    make_campaign(is_active=False)
    _sign_in(client, who)
    response = client.get(f'/?preview={slug}')
    kept = {part.strip() for part in response['Cache-Control'].split(',')}
    assert response.status_code == 200 and {'private', 'no-store'} <= kept
    assert ('Placeholder invitation' in response.content.decode()) is (who == 'superuser' and slug == 'anniversary')


@pytest.mark.parametrize('state', ['no_psn', 'syncing', 'synced'])
def test_no_cache_may_keep_a_preview_of_any_homepage(client, state):
    make_campaign(is_active=False)
    _visit_home(client, state)
    user = ProfileFactory._meta.model.objects.latest('pk').user
    user.is_staff = user.is_superuser = True
    user.save()
    response = client.get('/' + PREVIEW)
    assert response.context['home_state'] == state and 'no-store' in response['Cache-Control']
    assert 'Placeholder invitation' in response.content.decode()


@pytest.mark.parametrize('who', ['anonymous', 'member'])
def test_the_public_homepage_is_as_it_was(client, who):
    """Including for somebody who types a preview's address."""
    if who == 'member':
        _sign_in(client, who)
    plain = client.get('/')
    for url in ('/?preview=anniversary', '/?preview=landing', '/?preview='):
        assert client.get(url).get('Cache-Control') == plain.get('Cache-Control')
    assert 'no-store' not in (plain.get('Cache-Control') or '')


def test_an_ordinary_visit_by_the_team_is_not_a_preview(client):
    _sign_in(client, 'superuser')
    assert 'no-store' not in (client.get('/').get('Cache-Control') or '')


def _sign_in(client, who):
    if who == 'superuser':
        return _superuser(client)
    user = UserFactory()
    if who != 'member':
        user.role = who
    user.save()
    client.force_login(user)


def test_a_superuser_can_preview_the_card(client):
    make_campaign(is_active=False)
    _superuser(client)
    html = client.get('/' + PREVIEW).content.decode()
    assert 'Placeholder invitation text.' in html and f'{HUB}?preview=anniversary' in html


# ── Images ────────────────────────────────────────────────────────────────────────────────────────────────────

def _files(root):
    return sorted(p for p in root.rglob('*') if p.is_file())


def test_only_renamed_reencoded_copies_ever_reach_storage(media):
    entry = make_entry(1, images=False, environment_image='', trophy_image='')
    entry.environment_image = upload(size=(1920, 1080))
    entry.trophy_image = trophy_upload(size=1024)
    entry.full_clean()
    entry.save()
    files = _files(media)
    assert len(files) == 4, 'the original upload was stored'
    for path in files:
        assert re.fullmatch(r'[0-9a-f]{32}\.webp', path.name), f'{path.name} says something'
    sizes = {f: Image.open(getattr(entry, f).path).size for f in
             ('environment_image', 'environment_small', 'trophy_image', 'trophy_small')}
    assert sizes == {'environment_image': (1600, 900), 'environment_small': (800, 450),
                     'trophy_image': (512, 512), 'trophy_small': (192, 192)}
    assert Image.open(entry.trophy_small.path).convert('RGBA').getpixel((0, 0))[3] == 0, 'transparency was lost'


def test_a_trophy_may_be_a_full_picture(media):
    """An object on transparency (above) or a scene that fills its square: both are taken as they are, corners included."""
    entry = make_entry(1, images=False, environment_image='', trophy_image='')
    entry.trophy_image = detailed_trophy_upload()
    entry.full_clean()
    entry.save()
    for field, size, budget in (('trophy_image', 512, 50_000), ('trophy_small', 192, 15_000)):
        path = Path(getattr(entry, field).path)
        copy = Image.open(path)
        assert copy.size == (size, size) and re.fullmatch(r'[0-9a-f]{32}\.webp', path.name)
        assert copy.mode == 'RGB', 'a full picture was given a transparency layer it does not need'
        assert path.stat().st_size <= budget, 'a painted square no longer fits its budget'


@pytest.mark.parametrize('transparent', [True, False])
def test_encoding_a_detailed_trophy_is_nowhere_near_the_request_timeout(transparent):
    """At WebP's highest effort this picture took over six seconds an attempt, and there are up to four attempts."""
    from anniversary import images
    noise = Image.effect_noise((128, 128), 90).resize((1024, 1024)).convert('RGBA')
    if transparent:
        noise.putalpha(Image.radial_gradient('L').resize((1024, 1024)))
    out = BytesIO()
    noise.save(out, format='PNG')
    started = time.process_time()      # not the wall clock: CI shares its cores
    images.trophy_sizes(SimpleUploadedFile('noise.png', out.getvalue()))
    assert time.process_time() - started < 5


def test_a_cover_is_stored_as_two_copies_and_goes_when_cleared(media):
    entry = make_entry(OPENING, images=False)
    entry.cover_image, entry.cover_alt = upload(size=(1200, 1600)), 'Placeholder cover'
    entry.full_clean()
    entry.save()
    assert [Image.open(f.path).size for f in (entry.cover_image, entry.cover_small)] == [(600, 800), (300, 400)]
    assert all(re.fullmatch(r'[0-9a-f]{32}\.webp', p.name) for p in _files(media))
    entry.cover_image = ''
    entry.save()
    entry.refresh_from_db()
    assert not entry.cover_small


def test_a_cover_must_be_described_but_never_holds_up_the_campaign(media):
    entry = make_entry(OPENING, images=False)
    assert entry.missing() == []
    entry.cover_image = upload(size=(1200, 1600))
    with pytest.raises(ValidationError) as refused:
        entry.full_clean()
    assert 'cover_alt' in refused.value.message_dict and entry.missing() == []


def test_metadata_does_not_survive_the_upload(media):
    entry = make_entry(OPENING, images=False)
    entry.environment_image = photo_with_gps(size=(1600, 900))
    entry.social_image = photo_with_gps(size=(1600, 900))
    entry.full_clean()
    entry.save()
    assert entry.social_image.name.endswith('.jpg') and Image.open(entry.social_image.path).size == (1200, 675)
    for path in _files(media):
        img = Image.open(path)
        assert not dict(img.getexif()) and not {'exif', 'xmp', 'icc_profile', 'comment'} & set(img.info), path.name


@pytest.mark.parametrize('field,file,words', [
    ('environment_image', lambda: upload(size=(1600, 1200)), '16:9'),
    ('environment_image', lambda: upload(size=(1280, 720)), 'at least 1600'),
    ('environment_image', lambda: upload(name='x.png', fmt='TIFF'), 'Accepted'),
    ('trophy_image', lambda: upload(size=(512, 600)), 'square'),
    ('trophy_image', lambda: trophy_upload(size=256), 'at least 512'),
    ('social_image', lambda: upload(size=(800, 450)), 'at least 1200'),
    ('cover_image', lambda: upload(size=(1600, 900)), '3:4'),
    ('cover_image', lambda: upload(size=(600, 800)), 'at least 900'),
])
def test_the_wrong_picture_is_refused_with_a_reason(media, field, file, words):
    entry = make_entry(OPENING if field in ('social_image', 'cover_image') else 1, images=False)
    setattr(entry, field, file())
    with pytest.raises(ValidationError) as refused:
        entry.full_clean()
    assert words in ' '.join(refused.value.message_dict[field])
    assert _files(media) == []


def test_clearing_a_picture_clears_its_small_copy_and_relocks_the_chapter(media):
    entry = make_entry(1)
    entry.trophy_image = ''
    entry.save()
    entry.refresh_from_db()
    assert not entry.trophy_small and entry.missing() == ['trophy artwork']


def test_saving_words_leaves_the_pictures_alone(media):
    entry = make_entry(1)
    before = (entry.environment_image.name, entry.trophy_small.name, len(_files(media)))
    entry = AnniversaryEntry.objects.get(pk=entry.pk)
    entry.heading = 'Changed'
    entry.full_clean()
    entry.save()
    assert (entry.environment_image.name, entry.trophy_small.name, len(_files(media))) == before


# ── The admin ─────────────────────────────────────────────────────────────────────────────────────────────────

def _admin_url(entry):
    return reverse('admin:anniversary_anniversaryentry_change', args=[entry.pk])


def _form_data(page):
    """The change form as the browser would send it back."""
    form = page.context['adminform'].form
    data = {}
    for bound in form:
        value = bound.value()
        if bound.name in ('environment_image', 'trophy_image', 'social_image', 'cover_image'):
            continue
        if hasattr(bound.field.widget, 'widgets'):      # date and time are two inputs
            with timezone.override(EASTERN):
                parts = bound.field.widget.decompress(value)
            for i, part in enumerate(parts):
                data[f'{bound.html_name}_{i}'] = part or ''
        elif value is True:
            data[bound.html_name] = 'on'
        elif value not in (None, False):
            data[bound.html_name] = value
    return data


@pytest.mark.parametrize('day,utc_hour', [('2032-07-01', 18), ('2032-12-01', 19)])
def test_the_admin_reads_and_writes_eastern_time(client, day, utc_hour):
    """Summer and winter: 14:00 Eastern is a different UTC hour in each."""
    _superuser(client)
    entry = make_entry(1, images=False)
    page = client.get(_admin_url(entry))
    assert 'value="14:00:00"' in page.content.decode(), 'the release time is not shown in Eastern'
    data = _form_data(page) | {'release_at_0': day, 'release_at_1': '14:00:00'}
    assert client.post(_admin_url(entry), data).status_code == 302
    entry.refresh_from_db()
    assert entry.release_at.astimezone(dt.timezone.utc).isoformat() == f'{day}T{utc_hour}:00:00+00:00'


def test_each_position_offers_only_its_own_fields(client):
    _superuser(client)
    add = client.get(reverse('admin:anniversary_anniversaryentry_add'))
    assert set(add.context['adminform'].form.fields) == {'position', 'seen', 'change_question'}
    rows = make_campaign()
    for page in (add, *(client.get(_admin_url(row)) for row in rows.values())):
        assert 'name="change_question"' not in page.content.decode(), 'offered only once signing has begun'

    def fields(n):
        return set(client.get(_admin_url(rows[n])).context['adminform'].form.fields)
    ours = {'is_active', 'invitation_title', 'social_image', 'collection_title', 'collection_intro', 'cover_image', 'cover_alt',
            'focal_x'}
    assert ours <= fields(OPENING) and 'trophy_name' not in fields(OPENING)
    assert {'trophy_name', 'release_at'} <= fields(3) and not ours & fields(3)
    assert {'trophy_name', 'body'} <= fields(PLATINUM)
    assert not (ours | {'release_at', 'trophy_grade', 'heading', 'environment_image'}) & fields(PLATINUM)
    assert client.get(reverse('admin:anniversary_anniversaryentry_add')).status_code == 403, 'a tenth position'


def test_an_unfinished_campaign_cannot_be_switched_on(client):
    _superuser(client)
    entry = make_entry(OPENING, images=False, is_active=False, body='')
    page = client.get(_admin_url(entry))
    refused = client.post(_admin_url(entry), _form_data(page) | {'is_active': 'on'})
    assert refused.status_code == 200 and 'The opening is not finished' in refused.content.decode()
    entry.refresh_from_db()
    assert entry.is_active is False


@pytest.mark.parametrize('url,ok', [
    ('/badges/', True), ('https://example.com/talk', True), ('http://example.com', False), ('javascript:alert(1)', False),
    ('//evil.example', False), ('/\\evil.example', False), ('badges', False),
])
def test_a_link_goes_to_this_site_or_to_https(url, ok):
    entry = make_entry(1, images=False, link_url=url, link_label='Go')
    if ok:
        entry.full_clean()
    else:
        with pytest.raises(ValidationError) as refused:
            entry.full_clean()
        assert 'link_url' in refused.value.message_dict


@pytest.mark.parametrize('fields,named', [
    ({'link_url': '/badges/'}, 'link_label'), ({'link_label': 'Go'}, 'link_label'), ({'focal_x': 101}, 'focal_x'),
])
def test_half_written_or_impossible_values_are_refused(fields, named):
    entry = make_entry(1, images=False, **fields)
    with pytest.raises(ValidationError) as refused:
        entry.full_clean()
    assert named in refused.value.message_dict


def test_a_homepage_card_needs_an_end():
    entry = make_entry(OPENING, images=False, invitation_ends_at=None)
    with pytest.raises(ValidationError):
        entry.full_clean()


def test_the_list_says_what_is_left_to_do(client):
    _superuser(client)
    make_entry(OPENING, images=False)
    make_entry(1, images=False, body='')
    make_entry(2, images=False, release_at=release(1))
    html = client.get(reverse('admin:anniversary_anniversaryentry_changelist')).content.decode()
    assert 'Ready. Campaign is on' in html and html.count('Campaign is') == 1
    assert 'Trophy 1: needs text.' in html
    assert 'Trophy 3: not created yet.' in html
    assert 'Trophy 2 is set to release no later than Trophy 1.' in html


def test_the_staging_screens_belong_to_the_site_owner(client):
    make_campaign()
    user = UserFactory()
    user.role = 'admin'
    user.save()
    client.force_login(user)
    response = client.get(reverse('admin:anniversary_anniversaryentry_changelist'))
    assert response.status_code == 302


def test_a_homepage_card_cannot_end_before_it_starts():
    entry = make_entry(OPENING, images=False, invitation_ends_at=release(OPENING))
    with pytest.raises(ValidationError) as refused:
        entry.full_clean()
    assert 'invitation_ends_at' in refused.value.message_dict


def test_a_position_can_be_used_once():
    make_entry(1, images=False)
    with pytest.raises(IntegrityError), transaction.atomic():
        AnniversaryEntry.objects.create(position=1)
    with pytest.raises(IntegrityError), transaction.atomic():
        AnniversaryEntry.objects.create(position=9)


# ── The admin's shortcuts ─────────────────────────────────────────────────────────────────────────────────────

LIST = 'admin:anniversary_anniversaryentry_changelist'
CREATE, FILL, PROOF = 'admin:anniversary_create_all', 'admin:anniversary_fill_times', 'admin:anniversary_proof'


def _contents():
    return {row['position']: row for row in AnniversaryEntry.objects.values()}


def _said(response):
    return ' '.join(str(message) for message in response.context['messages'])


def test_creating_every_entry_fills_the_gaps_and_touches_nothing_else(client):
    _superuser(client)
    make_entry(2, images=False)
    before = _contents()[2]
    response = client.post(reverse(CREATE), follow=True)
    rows = _contents()
    assert sorted(rows) == list(range(9)) and rows[2] == before
    assert rows[OPENING]['is_active'] is False and rows[3]['release_at'] is None
    assert 'Created blank: Opening and campaign settings, Trophy 1, Trophy 3' in _said(response)
    client.post(reverse(CREATE))
    assert _contents() == rows, 'a second press changed something'
    assert client.get(HUB).status_code == 404


def test_filling_the_times_follows_the_opening_and_the_clock_on_the_wall(client):
    """Clocks go forward on 14 March 2032, in the middle of this one."""
    _superuser(client)
    make_entry(OPENING, images=False, is_active=False)
    kept = make_entry(3, images=False, release_at=AFTER)
    client.post(reverse(CREATE))
    response = client.post(reverse(FILL), follow=True)
    rows = _contents()
    assert rows[3]['release_at'] == AFTER == kept.release_at, 'a time that was already set was changed'
    for n in (1, 2, 4, 5, 6, 7):
        assert rows[n]['release_at'] == release(n), n
    assert rows[PLATINUM]['release_at'] is None and rows[OPENING]['is_active'] is False
    assert 'Trophy 1 on March 13' in _said(response) and 'Trophy 3' not in _said(response).split('Times that')[0].split('Filled')[1]
    client.post(reverse(FILL))
    assert _contents() == rows, 'a second press changed something'


@pytest.mark.parametrize('opening', [None, {'release_at': None, 'is_active': False}, {'is_active': True}])
def test_times_are_not_filled_without_an_opening_time_or_while_the_campaign_is_on(client, opening):
    """On, a time in the past would release a finished chapter at the press of a button."""
    _superuser(client)
    make_entry(1, images=False, release_at=None)
    if opening is not None:
        make_entry(OPENING, images=False, **opening)
    response = client.post(reverse(FILL), follow=True)
    assert _contents()[1]['release_at'] is None and 'Nothing was changed' in _said(response)


def test_the_proof_sheet_has_every_word_on_one_page(client):
    _superuser(client)
    rows = make_campaign(collection_title='')
    AnniversaryEntry.objects.filter(pk=rows[4].pk).update(body='', prompt='A placeholder question?')
    page = client.get(reverse(PROOF))
    said = _text(page)
    for n in range(0, 9):
        for word in ('body', *(['heading', 'scene'] if n != 8 else []), *(['trophy', 'art', 'description'] if n else [])):
            assert f'Placeholder {word} {n}' in said or (n, word) == (4, 'body')
    assert 'Still needs: text' in said and 'A placeholder question?' in said
    assert 'Platinum Pursuit Anniversary (standard wording)' in said and 'Placeholder invitation text.' in said
    assert 'Saturday, March 13, 2032, 2:00 PM' in said and '1 Platinum, 2 Gold, 2 Silver, 3 Bronze' in said
    assert 'no-store' in page['Cache-Control']


def test_the_shortcuts_refuse_a_forged_press():
    from django.test import Client
    client = Client(enforce_csrf_checks=True)
    _superuser(client)
    for name in (CREATE, FILL):
        assert client.post(reverse(name)).status_code == 403
    assert not _contents()


def test_an_overdue_chapter_asks_for_its_date_to_be_moved(client):
    """Otherwise it would open under the day it missed."""
    _superuser(client)
    make_entry(1, images=False, body='', release_at=dt.datetime(2020, 1, 1, tzinfo=EASTERN))
    make_entry(2, images=False, body='')
    html = client.get(reverse(LIST)).content.decode()
    assert 'Trophy 1: needs text. Its time has passed' in html and 'Trophy 2: needs text.</li>' in html


def test_an_overdue_platinum_says_it_is_holding_the_final_chapter_back(client):
    _superuser(client)
    make_entry(7, images=False, release_at=dt.datetime(2020, 1, 1, tzinfo=EASTERN))
    row = make_entry(PLATINUM, images=False, body='')
    said = 'Platinum: needs text. It is holding Trophy 7 back'
    assert said in client.get(reverse(LIST)).content.decode()
    AnniversaryEntry.objects.filter(position=7).update(release_at=release(7))
    assert said not in client.get(reverse(LIST)).content.decode()
    # Trophy 7's own time has passed, but an earlier chapter was moved later: that is the wait, not the Platinum.
    AnniversaryEntry.objects.filter(position=7).update(release_at=dt.datetime(2020, 1, 1, tzinfo=EASTERN))
    for n in range(0, 7):
        make_entry(n, images=False)
    assert said not in client.get(reverse(LIST)).content.decode()
    assert 'Opens together with the Platinum.' in client.get(_admin_url(AnniversaryEntry.objects.get(position=7))).content.decode()
    assert 'Opens together with Trophy 7' in client.get(_admin_url(row)).content.decode()


def test_the_list_says_when_the_card_would_go_before_the_finale(client):
    _superuser(client)
    make_campaign(is_active=False)
    assert 'The homepage card ends' not in client.get(reverse(LIST)).content.decode()
    change(OPENING, invitation_ends_at=release(7))
    assert ('The homepage card ends Mar 19, 2032, 2:00 PM, before the last two open on Mar 19, 2032, 2:00 PM.'
            in client.get(reverse(LIST)).content.decode())
    change(OPENING, invitation_title='')
    assert 'The homepage card ends' not in client.get(reverse(LIST)).content.decode()


def test_the_list_offers_a_preview_of_every_moment(client):
    _superuser(client)
    make_campaign(is_active=False)
    links = re.findall(r'href="([^"]+)">([^<]+)</a>', client.get(reverse(LIST)).content.decode())
    previews = {label: url.replace('&amp;', '&') for url, label in links if 'preview=anniversary&amp;at=' in url}
    assert list(previews) == ['Opening', *(f'Trophy {n}' for n in CHAPTERS), 'Archive']
    for label, unlocked in (('Opening', 0), ('Trophy 6', 6), ('Trophy 7', 8), ('Archive', 8)):
        page = client.get(previews[label])
        assert page.context['unlocked'] == unlocked and _on_list(page) is (label == 'Archive'), label


@pytest.mark.parametrize('name', [CREATE, FILL, PROOF])
def test_the_shortcuts_belong_to_superusers_and_change_things_only_by_post(client, name):
    make_entry(OPENING, images=False, is_active=False)
    before = _contents()
    user = UserFactory()
    user.role = 'admin'
    user.save()
    client.force_login(user)
    for response in (client.get(reverse(name)), client.post(reverse(name))):
        assert response.status_code == 302 and '/login/' in response['Location']
    client.logout()
    _superuser(client)
    if name != PROOF:
        assert client.get(reverse(name)).status_code == 405
    assert _contents() == before


# ── Grades, checked where they are entered ────────────────────────────────────────────────────────────────────

def _post(client, position, **data):
    url = _admin_url(AnniversaryEntry.objects.get(position=position))
    form = _form_data(client.get(url)) | data
    return client.post(url, {k: v for k, v in form.items() if v is not None})


@pytest.mark.parametrize('position,grade', [(1, 'platinum'), (3, 'junk'), (7, 'bronze'), (7, 'silver')])
def test_a_grade_the_position_cannot_have_is_refused(client, position, grade):
    _superuser(client)
    make_campaign(is_active=False)
    refused = _post(client, position, trophy_grade=grade)
    assert refused.status_code == 200 and 'trophy_grade' in refused.context['adminform'].form.errors
    assert _contents()[position]['trophy_grade'] == GRADES[position]


@pytest.mark.parametrize('trouble', ['blank', 'wrong', 'no row'])
def test_the_campaign_cannot_be_switched_on_without_all_seven_grades(client, trouble):
    _superuser(client)
    make_campaign(is_active=False)
    chapters = AnniversaryEntry.objects.filter(position=5)
    chapters.delete() if trouble == 'no row' else chapters.update(trophy_grade='' if trouble == 'blank' else 'junk')
    refused = _post(client, OPENING, is_active='on')
    assert refused.status_code == 200 and 'a grade for Trophy 5 (Trophy 7 is Gold)' in refused.content.decode()
    assert _contents()[OPENING]['is_active'] is False
    if trouble == 'no row':
        make_entry(5, images=False)
    chapters.update(trophy_grade='bronze')
    assert _post(client, OPENING, is_active='on').status_code == 302
    assert _contents()[OPENING]['is_active'] is True


def test_a_chapter_may_be_ungraded_until_the_campaign_is_on(client):
    _superuser(client)
    make_campaign(is_active=False)
    assert _post(client, 5, trophy_grade='').status_code == 302
    assert _post(client, 5, trophy_grade='bronze').status_code == 302
    change(OPENING, is_active=True)
    refused = _post(client, 5, trophy_grade='')
    assert refused.status_code == 200 and 'every grade is public from the opening' in refused.content.decode()
    assert _post(client, 5, trophy_grade='silver').status_code == 302


@pytest.mark.parametrize('position,grade', [(5, ''), (5, 'junk'), (7, 'silver')])
def test_a_lost_grade_never_stands_in_the_way_of_taking_something_down(client, position, grade):
    """Lost outside the admin, with the campaign on. Everything that withdraws must still save."""
    _superuser(client)
    make_campaign()
    AnniversaryEntry.objects.filter(position=position).update(trophy_grade=grade)
    sent = '' if grade == 'junk' else grade      # a list of choices has no such choice to send back
    assert _post(client, position, trophy_grade=sent, release_at_0='2033-01-01').status_code == 302, 'postponing the chapter itself'
    assert _post(client, OPENING, invitation_title='').status_code == 302, 'removing the card'
    assert _post(client, OPENING, is_active=None).status_code == 302, 'switching off'
    assert _contents()[OPENING]['is_active'] is False


def _delete_url(entry):
    return reverse('admin:anniversary_anniversaryentry_delete', args=[entry.pk])


def _delete_form(entry):
    """What the confirmation sends, for a page opened now."""
    return {'post': 'yes', 'seen': fingerprint(AnniversaryEntry.objects.get(pk=entry.pk))}


def test_a_trophy_cannot_be_deleted_while_the_campaign_is_on(client):
    _superuser(client)
    rows = make_campaign()
    for n in (3, 7, PLATINUM):
        assert client.post(_delete_url(rows[n]), _delete_form(rows[n])).status_code == 403
    client.post(reverse(LIST), {'action': 'delete_selected', '_selected_action': [rows[3].pk, rows[4].pk], 'post': 'yes'})
    assert len(_contents()) == 9
    change(OPENING, is_active=False)
    asked = client.get(_delete_url(rows[3])).content.decode()
    assert 'Delete Trophy 3?' in asked and f'name="seen" value="{_delete_form(rows[3])["seen"]}"' in asked
    assert client.post(_delete_url(rows[3]), _delete_form(rows[3])).status_code == 302
    assert 3 not in _contents()


def test_a_selection_cannot_be_deleted_from_the_list(client):
    """It could not say what each entry looked like when it was chosen."""
    _superuser(client)
    rows = make_campaign(is_active=False)
    assert 'delete_selected' not in client.get(reverse(LIST)).content.decode()
    client.post(reverse(LIST), {'action': 'delete_selected', '_selected_action': [rows[3].pk], 'post': 'yes'})
    assert len(_contents()) == 9


def test_the_whole_campaign_can_be_deleted_while_it_is_on(client):
    _superuser(client)
    rows = make_campaign()
    assert client.post(_delete_url(rows[OPENING]), _delete_form(rows[OPENING])).status_code == 302
    with at(release(3)):
        client.logout()
        assert client.get(HUB).status_code == 404 and invitation() is None


#: Decisions made while an older page was open: (which entry, how the campaign was, what was decided)
DECISIONS = {
    'switched off': (OPENING, True, {'is_active': False}), 'switched on': (OPENING, False, {'is_active': True}),
    'opening put off': (OPENING, True, {'release_at': release(OPENING) + HOUR}), 'card taken down': (OPENING, True, {'invitation_title': ''}),
    'card end moved': (OPENING, True, {'invitation_ends_at': release(3)}),
    'chapter put off': (3, True, {'release_at': AFTER}), 'chapter brought forward': (3, True, {'release_at': release(2) + HOUR}),
    'finale put off': (7, True, {'release_at': AFTER}), 'chapter held back': (3, True, {'body': ''}),
    'Platinum held back': (PLATINUM, True, {'body': ''}),
}


@pytest.mark.parametrize('what', list(DECISIONS))
def test_a_page_opened_before_a_decision_cannot_undo_it(client, what):
    """The old page is sent back for a small rewording. It carries the old switch and the old time with it."""
    position, is_active, decided = DECISIONS[what]
    _superuser(client)
    rows = make_campaign(is_active=is_active)
    url = _admin_url(rows[position])
    old = _form_data(client.get(url)) | {'prompt': 'A new question?'}
    change(position, **decided)
    before = _contents()
    for _ in range(2):      # sending the refused page again changes nothing either
        refused = client.post(url, old)
        html = refused.content.decode()
        assert refused.status_code == 200 and 'this press saved nothing' in html and 'A new question?' in html, 'the wording was lost'
        assert _contents() == before
        assert refused.context['adminform'].form['seen'].value() == old['seen'], 'a refused page would pass the next time'
    assert client.post(url, _form_data(client.get(url)) | {'prompt': 'A new question?'}).status_code == 302
    after = _contents()[position]
    assert after['prompt'] == 'A new question?' and all(after[name] == value for name, value in decided.items())


def test_a_decision_on_the_same_tick_of_the_clock_still_counts(client):
    """Or one written straight to the table, which leaves `updated_at` alone."""
    with at(release(3)):
        _superuser(client)
        url = _admin_url(make_campaign()[OPENING])
        old = _form_data(client.get(url))
        for decide in (lambda: change(OPENING, invitation_title=''), lambda: AnniversaryEntry.objects.filter(position=OPENING).update(is_active=False)):
            decide()
            before = _contents()
            assert 'this press saved nothing' in client.post(url, old).content.decode() and _contents() == before
            old = _form_data(client.get(url))


def test_times_filled_in_from_the_list_are_not_blanked_by_an_older_page(client):
    _superuser(client)
    make_entry(OPENING, images=False, is_active=False)
    client.post(reverse(CREATE))
    url = _admin_url(AnniversaryEntry.objects.get(position=2))
    old = _form_data(client.get(url))
    client.post(reverse(FILL))
    assert 'this press saved nothing' in client.post(url, old).content.decode()
    assert _contents()[2]['release_at'] == release(2)


def test_a_page_that_does_not_say_when_it_was_opened_is_refused(client):
    _superuser(client)
    rows = make_campaign()
    data = _form_data(client.get(_admin_url(rows[3])))
    for seen in (None, '', 'nonsense', _delete_form(rows[4])['seen']):
        sent = {k: v for k, v in (data | {'seen': seen}).items() if v is not None}
        assert 'this press saved nothing' in client.post(_admin_url(rows[3]), sent).content.decode()


def test_saving_one_entry_leaves_the_pages_open_on_the_others_good(client):
    """The finale's time is on the opening's row, and moves with the seventh trophy. That is not a decision about the opening."""
    _superuser(client)
    rows = make_campaign()
    pages = {n: _form_data(client.get(_admin_url(rows[n]))) for n in (OPENING, 3)}
    change(7, release_at=release(7) + HOUR)
    for n, data in pages.items():
        assert client.post(_admin_url(rows[n]), data | {'prompt': 'A new question?'}).status_code == 302
    assert _clock() == release(7) + HOUR


@pytest.mark.parametrize('position,decided', [(OPENING, {'is_active': True}), (3, {'release_at': AFTER})])
def test_a_deletion_confirmed_on_an_older_page_is_refused(client, position, decided):
    _superuser(client)
    rows = make_campaign(is_active=False)
    old = _delete_form(rows[position])
    change(position, **decided)
    before = _contents()
    for sent in (old, {'post': 'yes'}):
        assert 'so it was not deleted' in _said(client.post(_delete_url(rows[position]), sent, follow=True))
    assert _contents() == before


def test_deleting_an_entry_that_is_already_gone_says_so(client):
    _superuser(client)
    rows = make_campaign(is_active=False)
    old, url = _delete_form(rows[3]), _delete_url(rows[3])
    AnniversaryEntry.objects.filter(position=3).delete()
    assert client.post(url, old).status_code == 302


# ── To the minute ─────────────────────────────────────────────────────────────────────────────────────────────

def test_times_are_kept_to_the_minute_the_pages_show(client):
    """The admin's own "Now" fills in seconds. A trophy that opens at 2:30:45 would be a promise broken for most of a minute."""
    _superuser(client)
    make_campaign()
    assert _post(client, 3, release_at_1='14:30:45').status_code == 302
    assert _post(client, OPENING, invitation_ends_at_1='09:15:59').status_code == 302
    rows = _contents()
    opens = release(3) + HOUR / 2
    assert rows[3]['release_at'] == opens and rows[OPENING]['invitation_ends_at'] == INVITATION_ENDS.replace(hour=9, minute=15)
    with at(opens - SECOND):
        assert 'Opens Mar 15, 2:30 PM ET' in _text(client.get(TROPHIES_URL)) and client.get(HUB).context['unlocked'] == 2
    with at(opens):
        assert client.get(HUB).context['unlocked'] == 3


def test_a_card_that_would_end_in_the_minute_the_opening_releases_is_refused(client):
    _superuser(client)
    make_campaign()
    refused = _post(client, OPENING, release_at_1='14:00:05', invitation_ends_at_0='2032-03-12', invitation_ends_at_1='14:00:50')
    assert refused.status_code == 200 and 'would end before the opening releases' in refused.content.decode()


def test_times_filled_in_from_the_opening_are_whole_minutes(client):
    _superuser(client)
    make_entry(OPENING, images=False, is_active=False, release_at=release(OPENING) + 45 * SECOND)
    client.post(reverse(CREATE))
    client.post(reverse(FILL))
    assert [_contents()[n]['release_at'] for n in CHAPTERS] == [release(n) for n in CHAPTERS]


# ── The preview, looking back ─────────────────────────────────────────────────────────────────────────────────

def test_a_preview_of_the_past_opens_the_finale_when_it_really_opened(client):
    """It was finished two days late. Standing at its planned time, a visitor saw six."""
    make_campaign(invitation_ends_at=AFTER)
    change(PLATINUM, body='')
    late = release(7) + dt.timedelta(days=2)
    with at(late):
        change(PLATINUM, body='Written at last.')
    with at(AFTER):
        _superuser(client)
        for when, unlocked, archived in ((release(7), 6, False), (HANDOVER, 6, False), (late - SECOND, 6, False), (late, 8, False),
                                         (late + 24 * HOUR - SECOND, 8, False), (late + 24 * HOUR, 8, True)):
            moment = f'&at={when.replace(tzinfo=None).isoformat()}'
            page = client.get(HUB + PREVIEW + moment)
            assert (page.context['unlocked'], _on_list(page)) == (unlocked, archived), when
            assert client.get(chapter(7) + PREVIEW + moment).status_code == (200 if unlocked == 8 else 302)
        assert client.get(HUB + PREVIEW).context['unlocked'] == 8


def test_the_list_promises_the_finale_its_day_only_if_it_will_get_one(client):
    """The last two are taken down in the archive (`had`), or before it: what the list says is what the hub then does."""
    make_campaign()
    for when, had in ((release(7) + HOUR, False), (AFTER, True)):
        with at(when):
            _superuser(client)
            assert 'already had their day' not in client.get(reverse(LIST)).content.decode()
            for down in ({'body': ''}, {'release_at': when + 9 * HOUR}):
                before = AnniversaryEntry.objects.get(position=7)
                change(7, **down)
                said = client.get(reverse(LIST)).content.decode()
                assert ('already had their day' in said) is had
                assert 'body' not in down or ('get their full day in front' in said) is not had
                change(7, body=before.body, release_at=before.release_at)
            assert _on_list(client.get(HUB)) is had


def test_the_previews_follow_a_finale_put_off_after_its_day(client):
    make_campaign()
    with at(AFTER):
        _superuser(client)
        change(7, release_at=AFTER + 5 * HOUR)
        links = {label: url.replace('&amp;', '&') for url, label in
                 re.findall(r'href="([^"]+&amp;at=[^"]+)">([^<]+)</a>', client.get(reverse(LIST)).content.decode())}
        for label in ('Trophy 7', 'Archive'):
            page = client.get(links[label])
            assert page.context['unlocked'] == 8 and _on_list(page), 'its day is not repeated'


def test_a_restored_backup_keeps_its_time():
    """Row by row, with the opening first, the set looks unfinished until the last."""
    from django.core import serializers
    make_campaign()
    with at(release(7) + HOUR):
        change(3, body='Reworded.')
        saved = serializers.serialize('json', AnniversaryEntry.objects.order_by('position'))
        AnniversaryEntry.objects.all().delete()
        for row in serializers.deserialize('json', saved):
            row.save()
    assert _clock() == release(7)


def test_a_card_that_was_removed_does_not_block_a_postponement():
    make_campaign(invitation_title='')
    opening = AnniversaryEntry.objects.get(position=OPENING)
    opening.release_at = AFTER
    opening.full_clean()


def test_the_opening_shows_when_the_last_two_open(client):
    _superuser(client)
    rows = make_campaign()
    page = client.get(_admin_url(rows[OPENING]))
    assert 'March 19, 2032, 2 p.m.' in page.content.decode() and 'finale_opens_at' not in page.context['adminform'].form.fields


# ── The nights the clocks change ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('opens,named', [
    (dt.datetime(2032, 3, 12, 2, 30), '2:30 AM, March 14, 2032'),       # skipped
    (dt.datetime(2032, 11, 5, 1, 30), '1:30 AM, November 7, 2032'),     # twice
])
def test_a_time_the_clocks_skip_or_repeat_fills_in_nothing(client, opens, named):
    _superuser(client)
    make_entry(OPENING, images=False, is_active=False, release_at=opens.replace(tzinfo=EASTERN), invitation_ends_at=AFTER.replace(year=2033))
    client.post(reverse(CREATE))
    before = _contents()
    said = _said(client.post(reverse(FILL), follow=True))
    assert f'Trophy 2 would open at {named}' in said and 'Nothing was changed' in said and 'give Trophy 2 its time by hand' in said
    assert _contents() == before, 'a schedule was left half filled'
    change(2, release_at=opens.replace(tzinfo=EASTERN) + dt.timedelta(days=2, hours=4))
    client.post(reverse(FILL))
    rows = _contents()
    assert all(rows[n]['release_at'] for n in CHAPTERS)
    assert rows[3]['release_at'].astimezone(EASTERN).time() == opens.time(), 'the days after keep the time of day'


def test_an_ordinary_january_fills_in_one_a_day(client):
    _superuser(client)
    make_entry(OPENING, images=False, is_active=False, release_at=dt.datetime(2032, 1, 20, 9, 15, tzinfo=EASTERN))
    client.post(reverse(CREATE))
    client.post(reverse(FILL))
    rows = _contents()
    assert [rows[n]['release_at'] for n in CHAPTERS] == [dt.datetime(2032, 1, 20 + n, 14, 15, tzinfo=dt.timezone.utc) for n in CHAPTERS]


def test_a_preview_link_opens_on_the_right_one_of_two_hours(client):
    """1:30 AM comes twice on 7 November 2032. Trophy 2 is set for the second."""
    _superuser(client)
    make_campaign(is_active=False)
    for n in (OPENING, *CHAPTERS):
        change(n, release_at=dt.datetime(2032, 11, 5 + n, 1, 30, fold=1, tzinfo=EASTERN))
    links = {label: url.replace('&amp;', '&') for url, label in
             re.findall(r'href="([^"]+&amp;at=[^"]+)">([^<]+)</a>', client.get(reverse(LIST)).content.decode())}
    assert links['Trophy 1'].endswith('T01%3A30%3A00-04%3A00') and links['Trophy 2'].endswith('T01%3A30%3A00-05%3A00')
    assert client.get(links['Trophy 2']).context['unlocked'] == 2
    assert client.get(links['Trophy 2'].replace('-05', '-04')).context['unlocked'] == 1, 'the first 1:30'
    for neither in ('2032-11-07T01:30', '2032-03-14T02:30'):
        assert 'with everything released' in client.get(f'{HUB}{PREVIEW}&at={neither}').content.decode(), 'one of the two was guessed'
