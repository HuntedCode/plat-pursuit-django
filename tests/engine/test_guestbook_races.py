"""The guestbook on separate connections with real commits: two presses at once, and a member who changes mid-press."""
import pytest
from django.db import connection, transaction
from django.test import Client

from anniversary.models import hold_campaign
from guestbook import rules, services
from guestbook.models import GuestbookSettings, Signature
from tests import concurrency
from tests.anniversary_campaign import release
from tests.engine.test_anniversary import at
from tests.factories import UserFactory
from tests.guestbook_helpers import hand_in, make_guestbook, member
from trophies.models import Profile

pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)


@pytest.fixture
def who():
    make_guestbook()
    with at(release(7)):
        yield member()


def _agree(user, text='Placeholder answer.'):
    """Everything up to the last press now, and that press as a function to make later."""
    seen = services.preview(user, rules.find(3), text)

    def press():
        try:
            return services.agree(user, seen).status
        except (services.Refused, services.LookAgain) as refused:
            return type(refused).__name__
    return press


def _approved(user):
    signature = services.agree(user, services.preview(user, rules.find(3), 'Placeholder answer.'))
    assert services.approve(signature.pk)
    return signature


def test_two_presses_at_once_sign_once(who):
    first, second = _agree(who.user, 'First.'), _agree(who.user, 'Second.')
    with transaction.atomic():
        assert first() == 'pending'
        other = concurrency.start(second, 'second')
        other.wait_until_blocked()
    assert other.finish() == 'Refused'
    assert Signature.objects.get().text == 'First.'


@pytest.mark.parametrize('change,answer', [
    (lambda p: _save(p, display_psn_username='Placeholder-New'), 'LookAgain'), (lambda p: _save(p, psn_history_public=False), 'Refused'),
    (lambda p: p.unlink_user(), 'Refused'), (lambda p: p.user.delete(), 'Refused'),
], ids=['renamed', 'made private', 'unlinked', 'account deleted'])
def test_a_change_that_is_first_is_seen_by_the_press_behind_it(who, change, answer):
    press = _agree(who.user)
    with transaction.atomic():
        change(Profile.objects.get(pk=who.pk))
        other = concurrency.start(press, 'press')
        other.wait_until_blocked()
    assert other.finish() == answer
    assert not Signature.objects.exists()


@pytest.mark.parametrize('change,left', [
    (lambda p: _save(p, psn_history_public=False), 'hidden'), (lambda p: p.unlink_user(), 'hidden'), (lambda p: p.user.delete(), 'erased'),
], ids=['made private', 'unlinked', 'account deleted'])
def test_a_change_that_is_second_still_reaches_the_signature(who, change, left):
    press = _agree(who.user)
    with transaction.atomic():
        assert press() == 'pending'
        other = concurrency.start(lambda: change(Profile.objects.get(pk=who.pk)) and None, 'change')
        other.wait_until_blocked()
    other.finish()
    signature = Signature.objects.first()
    assert signature is None if left == 'erased' else signature.lapsed_at


def _save(profile, **fields):
    for name, value in fields.items():
        setattr(profile, name, value)
    profile.save(update_fields=list(fields))


@pytest.mark.parametrize('first,second', [(services.approve, None), (None, services.approve), (services.decline, None), (None, services.decline)],
                         ids=['approve first', 'withdraw first', 'decline first', 'withdraw before a decline'])
def test_a_decision_and_a_withdrawal_at_once_end_with_the_words_erased(who, first, second):
    signature = services.agree(who.user, services.preview(who.user, rules.find(3), 'Placeholder answer.'))

    def withdraw(pk):
        return services.withdraw(who.user, pk)
    with transaction.atomic():
        assert (first or withdraw)(signature.pk) is True
        other = concurrency.start(lambda: (second or withdraw)(signature.pk), 'other')
        other.wait_until_blocked()
    assert other.finish() is (first is services.approve), 'only an approval leaves something to withdraw'
    signature.refresh_from_db()
    assert signature.text == '' and signature.status in ('withdrawn', 'declined')


def test_signing_never_waits_for_a_campaign_being_edited(who):
    press = _agree(who.user)
    with transaction.atomic():
        hold_campaign()
        assert concurrency.start(press, 'press').finish() == 'pending'


def test_a_sync_adding_rows_for_the_hunter_does_not_wait_for_a_press(who):
    """A new row pointing at the profile needs only its key. A plain lock would hold up every trophy the sync saves."""
    press = _agree(who.user)

    def point_at_the_profile():
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM trophies_profile WHERE id = %s FOR KEY SHARE', [who.pk])
            return cursor.fetchone()[0]
    with transaction.atomic():
        press()
        assert concurrency.start(point_at_the_profile, 'sync').finish() == 1


def test_an_approval_waits_for_a_name_being_taken_away(who):
    signature = services.agree(who.user, services.preview(who.user, rules.find(3), 'Placeholder answer.'))
    with transaction.atomic():
        _save(Profile.objects.get(pk=who.pk), display_psn_username='Placeholder-New')
        other = concurrency.start(lambda: services.approve(signature.pk), 'approve')
        other.wait_until_blocked()
    assert other.finish() is False


def test_a_reader_never_waits(who):
    signature = _approved(who.user)
    with transaction.atomic():
        services.take_down(signature.pk)
        page = concurrency.start(lambda: Client().get('/anniversary/2027/guestbook/3/').content.decode(), 'reader').finish()
        assert 'Placeholder answer.' in page, 'not gone until it is committed'
    assert 'Placeholder answer.' not in Client().get('/anniversary/2027/guestbook/3/').content.decode()


@pytest.mark.parametrize('saved', [False, True], ids=['first time', 'again'])
def test_the_founders_pages_open_and_save_outside_a_test_transaction(who, saved):
    """Opening one of these has no transaction, so nothing it does may need one. Inside a test's own, that would pass."""
    if not saved:
        GuestbookSettings.objects.all().delete()
    owner = Client()
    owner.force_login(UserFactory(is_staff=True, is_superuser=True))
    switches = '/admin/guestbook/guestbooksettings/' + ('1/change/' if saved else 'add/')
    page = owner.get(switches)
    assert page.status_code == 200
    seen = page.context['adminform'].form.initial['seen']
    assert bool(seen) is saved
    assert owner.post(switches, {'accepting': 'on', 'showing': 'on', 'seen': seen}).status_code == 302
    signature = services.agree(who.user, services.preview(who.user, rules.find(3), 'Placeholder answer.'))
    queue = '/admin/guestbook/signature/'
    assert owner.get(queue).status_code == owner.get(f'{queue}{signature.pk}/change/').status_code == 200
    assert 'Approved: 1.' in owner.post(queue, {'action': 'approve', '_selected_action': [signature.pk]}, follow=True).content.decode()


def test_the_whole_way_works_outside_a_test_transaction(who):
    client = Client()
    client.force_login(who.user)
    assert hand_in(client, 8).status_code == 302
    assert Signature.objects.get().position == 8
