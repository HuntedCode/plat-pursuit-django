"""The anniversary on separate connections with real commits: a homepage that overlaps a withdrawal, and two saves at once."""
import threading

import pytest
from django.db import transaction
from django.test import Client
from django.urls import reverse

from anniversary import campaign
from anniversary.admin import fingerprint
from anniversary.models import OPENING, PLATINUM, AnniversaryEntry
from tests import concurrency
from tests.anniversary_campaign import AFTER, change, make_campaign, release
from tests.engine.test_anniversary import _form_data, at
from tests.factories import UserFactory

pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)


@pytest.mark.parametrize('withdraw', [
    lambda: change(OPENING, is_active=False), lambda: change(OPENING, release_at=AFTER), lambda: change(OPENING, invitation_title=''),
    lambda: AnniversaryEntry.objects.get(position=OPENING).delete(),
], ids=['switched off', 'postponed', 'title cleared', 'removed'])
def test_a_slow_homepage_cannot_put_the_card_back(monkeypatch, withdraw):
    """It read the row before the withdrawal and finishes after it. Its own page is old news; the next one must not be."""
    make_campaign()
    read, go_on = threading.Event(), threading.Event()
    real = campaign._opening_if_on

    def slowly():
        row = real()
        if threading.current_thread().name == 'slow':
            read.set()
            assert go_on.wait(concurrency.JOIN_SECONDS)
        return row

    monkeypatch.setattr(campaign, '_opening_if_on', slowly)
    with at(release(3)):
        slow = concurrency.start(campaign.invitation, 'slow')
        assert read.wait(concurrency.JOIN_SECONDS)
        withdraw()
        assert campaign.invitation() is None
        go_on.set()
        assert slow.finish()['title'] == 'Placeholder invitation', 'it was not the overlap this test is about'
        assert campaign.invitation() is None, 'the old card came back'


def test_a_homepage_never_waits_for_a_save_and_follows_what_is_committed():
    make_campaign()
    with at(release(3)):
        with transaction.atomic():
            change(OPENING, is_active=False)
            assert concurrency.start(campaign.invitation, 'visitor').finish(), 'not withdrawn until it is committed'
        assert concurrency.start(campaign.invitation, 'visitor').finish() is None


def test_the_last_two_things_finished_at_once_still_start_the_finales_day():
    """Neither save can see the other's work, so without taking turns both would find the set unfinished."""
    make_campaign()
    change(4, body='')
    change(PLATINUM, body='')
    late = release(7) + (release(1) - release(OPENING)) * 3
    with at(late):
        with transaction.atomic():
            change(4, body='Written at last.')
            other = concurrency.start(lambda: change(PLATINUM, body='Written at last.') and None, 'other')
            other.wait_until_blocked()
        other.finish()
    assert AnniversaryEntry.objects.get(position=OPENING).finale_opens_at == late


def test_a_save_during_a_withdrawal_does_not_restart_or_lose_the_day():
    make_campaign()
    with at(release(7)):
        with transaction.atomic():
            change(OPENING, is_active=False)
            other = concurrency.start(lambda: change(3, body='Reworded.') and None, 'other')
            other.wait_until_blocked()
        other.finish()
    assert AnniversaryEntry.objects.get(position=OPENING).finale_opens_at is None


def test_a_delete_waits_for_a_save_that_finishes_the_set():
    """Or it would leave a time for a finale with a row missing."""
    make_campaign()
    change(4, body='')
    with transaction.atomic():
        change(4, body='Written at last.')
        other = concurrency.start(lambda: AnniversaryEntry.objects.filter(position=3).delete() and None, 'other')
        other.wait_until_blocked()
    other.finish()
    assert AnniversaryEntry.objects.get(position=OPENING).finale_opens_at is None


@pytest.mark.parametrize('position,taken_down,has_opening', [
    (OPENING, {'is_active': None}, True), (OPENING, {'invitation_title': ''}, True), (7, {'release_at_0': '2033-01-01'}, True),
    (7, {'release_at_0': '2033-01-01'}, False),      # nothing to hold the campaign by: the entry's own row has to do
])
def test_of_two_presses_from_the_same_page_only_the_first_counts(position, taken_down, has_opening):
    """Both pages were opened before either was sent. The second arrives while the first is not committed yet."""
    rows = make_campaign()
    if not has_opening:
        rows[OPENING].delete()
    first, second, user = Client(), Client(), UserFactory(is_staff=True, is_superuser=True)
    for client in (first, second):
        client.force_login(user)
    url = reverse('admin:anniversary_anniversaryentry_change', args=[rows[position].pk])
    page = _form_data(first.get(url))
    sent = {name: value for name, value in (page | taken_down).items() if value is not None}
    with transaction.atomic():
        assert first.post(url, sent).status_code == 302
        other = concurrency.start(lambda: second.post(url, page | {'prompt': 'A new question?'}).content.decode(), 'other')
        other.wait_until_blocked()
    assert 'this press saved nothing' in other.finish()
    after = AnniversaryEntry.objects.get(position=position)
    assert after.prompt == ''
    assert not after.is_active if 'is_active' in taken_down else not after.invitation_title if position == OPENING else after.release_at > AFTER


def test_a_deletion_waiting_behind_a_save_does_not_delete_what_was_saved():
    client, entry = Client(), make_campaign(is_active=False)[OPENING]
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    url, sent = reverse('admin:anniversary_anniversaryentry_delete', args=[entry.pk]), {'post': 'yes', 'seen': fingerprint(AnniversaryEntry.objects.get(pk=entry.pk))}
    with transaction.atomic():
        change(OPENING, is_active=True)
        other = concurrency.start(lambda: client.post(url, sent).status_code, 'other')
        other.wait_until_blocked()
    assert other.finish() == 302
    assert AnniversaryEntry.objects.get(position=OPENING).is_active


@pytest.mark.parametrize('press', ['blank its grade', 'delete it'])
def test_a_grade_cannot_be_lost_while_the_campaign_is_being_switched_on(press):
    """The press is made while the switch is not committed yet. It must be judged by what is true once it is."""
    client, pk = Client(), make_campaign(is_active=False)[5].pk
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    form = _form_data(client.get(reverse('admin:anniversary_anniversaryentry_change', args=[pk])))
    url, data = {
        'blank its grade': (reverse('admin:anniversary_anniversaryentry_change', args=[pk]), form | {'trophy_grade': ''}),
        'delete it': (reverse('admin:anniversary_anniversaryentry_delete', args=[pk]),
                      {'post': 'yes', 'seen': fingerprint(AnniversaryEntry.objects.get(pk=pk))}),
    }[press]
    with transaction.atomic():
        change(OPENING, is_active=True)
        other = concurrency.start(lambda: client.post(url, data).status_code, 'other')
        other.wait_until_blocked()
    assert other.finish() in (200, 403)
    assert AnniversaryEntry.objects.get(position=5).grade == 'bronze'
