"""One last day for every entry: January 31, 2027, Eastern. These run on the real deadline, with a placeholder campaign moved to that month. The
days it opens here are made up."""
import datetime as dt

import pytest
from django.db import connection, transaction
from django.test import Client

from anniversary.campaign import Campaign
from anniversary.models import OPENING, PLATINUM, AnniversaryEntry
from guestbook import rules, services
from guestbook.models import GuestbookSettings, Signature
from tests import concurrency
from tests.anniversary_campaign import EASTERN, SECOND, change, release
from tests.engine.test_anniversary import at, chapter
from tests.factories import UserFactory
from tests.guestbook_helpers import address, approve, decline, hand_in, make_guestbook, member, press, set_switches, take_down
from users.models import CustomUser

CLOSED = dt.datetime(2027, 2, 1, tzinfo=EASTERN)
LAST = CLOSED - SECOND
DAY = dt.timedelta(days=1)
MINE = '/anniversary/2027/guestbook/mine/'

pytestmark = pytest.mark.django_db


def _opens(n):
    return dt.datetime(2027, 1, 10 + n, 14, tzinfo=EASTERN)


@pytest.fixture
def january():
    make_guestbook()
    AnniversaryEntry.objects.filter(position=OPENING).update(invitation_ends_at=_opens(8), finale_opens_at=_opens(7))
    for n in range(PLATINUM):
        AnniversaryEntry.objects.filter(position=n).update(release_at=_opens(n))


def _client(who, now=LAST):
    client = Client()
    with at(now):
        client.force_login(who if isinstance(who, CustomUser) else who.user)
    return client


def _closed(client, n=3):
    """Nothing to write in, and a press by hand is refused."""
    page = client.get(address(n)).content.decode()
    assert 'Signing has closed.' in page and 'name="text"' not in page
    return 'Signing is closed.' in press(client, n, 'preview', text='Late.').content.decode()


def test_the_real_deadline_is_the_end_of_january_in_the_east():
    assert rules.CLOSES_AT == dt.datetime(2027, 2, 1, 5, tzinfo=dt.UTC) and rules.last_day() == 'January 31'


def test_open_to_the_last_second_and_closed_from_the_next(january):
    client = _client(member())
    with at(LAST):
        assert 'Open through January 31, Eastern time' in client.get(address(3)).content.decode()
        assert hand_in(client, 3).status_code == 302
        seen = press(client, 4, 'preview', text='Just in time?').context['preview']
    for now in (CLOSED, CLOSED + SECOND, CLOSED + DAY * 10):
        with at(now):
            assert _closed(client, 4)
            assert 'Signing is closed.' in press(client, 4, 'agree', token=seen.token, agreed='yes').content.decode()
    assert Signature.objects.get().signed_on == dt.date(2027, 1, 31)


def test_every_released_entry_can_be_caught_up_in_the_archive_after_the_homepage_card_has_gone(january):
    client = _client(member())
    with at(LAST):
        campaign = Campaign.load()
        assert campaign.is_archive and campaign.opening.invitation_ends_at < LAST
        for n in range(OPENING, PLATINUM + 1):
            assert hand_in(client, n, f'Caught up on {n}.').status_code == 302
    assert Signature.objects.count() == PLATINUM + 1


def test_the_date_shows_from_the_first_day(january):
    client = _client(member())
    with at(_opens(0)):
        assert 'Open through January 31, Eastern time' in client.get(address(0)).content.decode()
        assert client.get(address(1)).status_code == 404, 'an entry still has to be out'
        unlinked = UserFactory()
        for reader in (Client(), _client(unlinked, _opens(0))):
            assert 'Open through January 31, Eastern time.' in reader.get(address(0)).content.decode()


@pytest.mark.parametrize('finale', ['late', 'never finished', 'after the deadline'])
def test_a_late_finale_moves_nothing(january, finale):
    if finale == 'late':
        AnniversaryEntry.objects.filter(position=7).update(release_at=_opens(20))
        AnniversaryEntry.objects.filter(position=OPENING).update(finale_opens_at=_opens(20))
    elif finale == 'never finished':
        change(PLATINUM, body='')
    else:
        change(7, release_at=CLOSED + DAY)
    client, other = _client(member()), _client(member('Placeholder-Two'))
    with at(LAST):
        assert hand_in(client, 3).status_code == 302
    with at(CLOSED):
        assert _closed(other, 3)
    if finale == 'after the deadline':
        with at(CLOSED + DAY * 2):
            assert _closed(other, PLATINUM), 'out, and never open for signing'


@pytest.mark.parametrize('opened', [_opens(0), _opens(15), LAST, CLOSED + DAY], ids=['on time', 'late', 'at the last second', 'too late'])
def test_switching_on_late_or_pausing_moves_nothing(january, opened):
    set_switches(accepting=False)
    client = _client(member())
    with at(min(opened, LAST) - DAY if opened > _opens(0) else opened):
        assert not rules.find(0).is_open
    with at(opened):
        set_switches(accepting=True)
        assert rules.find(0).is_open is (opened < CLOSED)
        set_switches(accepting=False)
        assert 'Signing is not open right now.' in client.get(address(0)).content.decode() or opened >= CLOSED
        set_switches(accepting=True)
    with at(CLOSED):
        assert _closed(client, 0)


@pytest.mark.parametrize('how', ['withdrawn', 'declined'])
def test_a_second_try_ends_with_the_day_too_and_withdrawing_says_so(january, how):
    who = member()
    client = _client(who)
    with at(LAST):
        hand_in(client, 3)
        signature = Signature.objects.get()
        url = f'{MINE}{signature.pk}/withdraw/'
        assert 'You can sign this one once more until signing closes at the end of January 31, Eastern time. After that you cannot.' in client.get(url).content.decode()
    with at(CLOSED):
        assert 'Signing has closed, so you cannot sign this one again.' in client.get(url).content.decode()
        if how == 'withdrawn':
            assert client.post(url).status_code == 302
        else:
            assert decline(signature.pk)
        assert _closed(client, 3) and 'You can write one more' not in client.get(address(3)).content.decode()
    assert Signature.objects.get().status == how


def test_the_preview_says_what_a_late_withdrawal_means(january):
    with at(LAST):
        page = press(_client(member()), 3, 'preview', text='Hello.').content.decode()
    assert 'Signing closes at the end of January 31, Eastern time: after that you can&#x27;t sign again in its place.' in page.replace("can't", 'can&#x27;t')


def test_what_was_signed_in_time_goes_on_as_before(january):
    """Approval, reading, reporting, taking down, withdrawing after unlinking, and deleting the account."""
    who, other, gone = member(), member('Placeholder-Two'), member('Placeholder-Tri')
    with at(LAST):
        for one in (who, other, gone):
            hand_in(_client(one), 3, f'In time, {one.psn_username}.')
    first, second, third = Signature.objects.order_by('pk')
    with at(CLOSED + DAY * 30):
        assert all(approve(s.pk) for s in (first, second, third))
        page = _client(UserFactory()).get(address(3)).content.decode()
        assert page.count('<time datetime="2027-01-31">January 31, 2027</time>') == 3 and 'In time, placeholder-one.' in page
        assert services.report(other.user, first, 'spam', '') is True
        assert take_down(second.pk)
        who.unlink_user()
        assert _client(CustomUser.objects.get(pk=first.user_id), CLOSED + DAY * 30).post(f'{MINE}{first.pk}/withdraw/').status_code == 302
        CustomUser.objects.get(pk=third.user_id).delete()
        assert Client().get(chapter(3)).status_code == 200
    assert set(Signature.objects.values_list('status', flat=True)) == {'withdrawn', 'removed'}


def test_agreeing_again_after_a_recovery_is_not_signing(january):
    """It brings no new words and keeps its date, so the deadline does not stop it."""
    who = member()
    with at(LAST):
        hand_in(_client(who), 3)
    GuestbookSettings.objects.update(recovered_at=CLOSED + DAY)
    with at(CLOSED + DAY * 2):
        client = _client(who, CLOSED + DAY * 2)
        seen = press(client, 3, 'again').context['preview']
        assert press(client, 3, 'agree', token=seen.token, agreed='yes').status_code == 302
    signature = Signature.objects.get()
    assert (signature.signed_on, signature.consented_at) == (dt.date(2027, 1, 31), CLOSED + DAY * 2)


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize('now,later,answer', [(LAST, CLOSED, 'Refused'), (LAST - DAY, CLOSED - DAY, 'LookAgain')], ids=['the last midnight', 'any other'])
def test_a_press_that_waits_past_midnight_leaves_nothing_behind(january, monkeypatch, now, later, answer):
    """It looked at the clock in time, then had to wait for the table."""
    who, clock = member(), [now]
    monkeypatch.setattr('django.utils.timezone.now', lambda: clock[0].astimezone(dt.UTC))
    seen = services.preview(who.user, rules.find(3), 'Waited.')

    def agree():
        try:
            return services.agree(who.user, seen)
        except (services.Refused, services.LookAgain) as refused:
            return type(refused).__name__
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute('LOCK TABLE guestbook_signature IN SHARE MODE')
        waiting = concurrency.start(agree, 'press')
        waiting.wait_until_blocked()
        clock[0] = later
    assert waiting.finish() == answer and not Signature.objects.exists()
