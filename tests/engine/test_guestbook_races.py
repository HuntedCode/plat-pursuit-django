"""The guestbook on separate connections with real commits: two presses at once, and a member who changes mid-press."""
import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.test import Client

from anniversary.models import hold_campaign
from guestbook import rules, services, watch
from guestbook.models import GuestbookSettings, Signature, SignatureReport
from tests import concurrency
from tests.anniversary_campaign import release
from tests.engine.test_anniversary import at
from tests.factories import UserFactory
from tests.guestbook_helpers import approve, decline, hand_in, make_guestbook, member, on_the_list, read_now, set_switches, take_down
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
    assert approve(signature.pk)
    return signature


def test_two_presses_at_once_sign_once(who):
    press = _agree(who.user)
    with transaction.atomic():
        assert press() == 'pending'
        other = concurrency.start(press, 'second')
        other.wait_until_blocked()
    assert other.finish() == 'Refused'
    assert Signature.objects.count() == 1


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
    assert signature is None if left == 'erased' else not Signature.objects.under_their_name().exists()


def _save(profile, **fields):
    for name, value in fields.items():
        setattr(profile, name, value)
    profile.save(update_fields=list(fields))


@pytest.mark.parametrize('first,second', [(approve, None), (None, approve), (decline, None), (None, decline)],
                         ids=['approve first', 'withdraw first', 'decline first', 'withdraw before a decline'])
def test_a_decision_and_a_withdrawal_at_once_end_with_the_words_erased(who, first, second):
    signature = services.agree(who.user, services.preview(who.user, rules.find(3), 'Placeholder answer.'))

    def withdraw(pk):
        return services.withdraw(who.user, pk)
    with transaction.atomic():
        assert (first or withdraw)(signature.pk) is True
        other = concurrency.start(lambda: (second or withdraw)(signature.pk), 'other')
        other.wait_until_blocked()
    assert other.finish() is (first is approve), 'only an approval leaves something to withdraw'
    signature.refresh_from_db()
    assert signature.text == '' and signature.status in ('withdrawn', 'declined')


# ── A report and its sender's account ──

def _report(signature, reporter, details='My own words.'):
    try:
        return services.report(reporter, signature, 'spam', details)
    except services.Refused:
        return 'Refused'


def _delete(user):
    type(user).objects.get(pk=user.pk).delete()


def test_a_report_sent_just_before_its_senders_account_goes_is_left_without_them(who):
    signature, reporter = _approved(who.user), member('Placeholder-Two').user
    with transaction.atomic():
        assert _report(signature, reporter) is True
        other = concurrency.start(lambda: _delete(reporter), 'deletion')
        other.wait_until_blocked()
    other.finish()
    assert SignatureReport.objects.values_list('reporter', 'details', 'reason').get() == (None, '', 'spam')


def test_a_report_that_arrives_while_its_senders_account_goes_is_refused(who):
    signature, reporter = _approved(who.user), member('Placeholder-Two').user
    with transaction.atomic():
        _delete(reporter)
        other = concurrency.start(lambda: _report(signature, reporter), 'report')
        other.wait_until_blocked()
    assert other.finish() == 'Refused'
    assert not SignatureReport.objects.exists()


@pytest.mark.parametrize('report_first', [True, False])
def test_a_report_and_the_deletion_of_the_signatures_own_account(who, report_first):
    """Somebody reporting a signature, their own included, as its writer's account goes. The deletion must not fail or hang."""
    signature, reporter = _approved(who.user), who.user if report_first else member('Placeholder-Two').user
    first, second = (lambda: _report(signature, reporter)), (lambda: _delete(who.user))
    with transaction.atomic():
        (first if report_first else second)()
        other = concurrency.start(second if report_first else first, 'other')
        other.wait_until_blocked()
    other.finish()
    assert not SignatureReport.objects.exists() and not Signature.objects.exists()


def test_reporting_your_own_signature_while_deleting_your_account_does_not_jam(who):
    """Both wait for the account's row, the deletion first. If the report already held the signature, each would hold what the other wants."""
    signature = _approved(who.user)
    with transaction.atomic():
        type(who.user).objects.select_for_update(no_key=True).get(pk=who.user.pk)
        deletion = concurrency.start(lambda: _delete(who.user), 'deletion')
        deletion.wait_until_blocked()
        report = concurrency.start(lambda: _report(signature, who.user), 'report')
        report.wait_until_blocked()
    deletion.finish()
    assert report.finish() == 'Refused' and not Signature.objects.exists() and not SignatureReport.objects.exists()


def test_two_members_who_reported_each_other_can_both_go_at_once(who):
    other = member('Placeholder-Two')
    one, two = _approved(who.user), _approved(other.user)
    assert _report(one, other.user) is True and _report(two, who.user) is True
    with transaction.atomic():
        list(SignatureReport.objects.select_for_update())
        gone = []
        for user in (who.user, other.user):
            gone.append(concurrency.start(lambda user=user: _delete(user), user.username))
            gone[-1].wait_until_blocked()
    for deletion in gone:
        deletion.finish()
    assert not Signature.objects.exists() and not SignatureReport.objects.exists()


@pytest.mark.parametrize('agree_first', [True, False])
def test_a_reporters_account_going_as_a_renamed_member_agrees_again(who, agree_first):
    """The report stays with the signature under its new name, and must not bring the reporter back with it."""
    signature, reporter = _approved(who.user), member('Placeholder-Two').user
    assert _report(signature, reporter) is True
    _save(Profile.objects.get(pk=who.pk), display_psn_username='Placeholder-New')
    seen = services.preview_again(who.user, rules.find(3))

    def again():
        return services.agree(who.user, seen).status
    first, second = (again, lambda: _delete(reporter)) if agree_first else (lambda: _delete(reporter), again)
    with transaction.atomic():
        first()
        concurrency.start(second, 'second').finish()      # neither needs what the other holds
    assert SignatureReport.objects.values_list('signature', 'reporter', 'details', 'reason').get() == (signature.pk, None, '', 'spam')
    assert Signature.objects.values_list('shown_as', 'status').get() == ('Placeholder-New', 'pending')


def test_a_report_that_arrives_while_the_others_are_dealt_with_stays_open(who):
    signature, reporters = _approved(who.user), [member(f'Placeholder-{n}').user for n in 'AB']
    assert _report(signature, reporters[0]) is True
    read = SignatureReport.objects.get().pk
    with transaction.atomic():
        assert services.dismiss_reports(signature.pk, read_now(signature.pk), read)
        other = concurrency.start(lambda: _report(signature, reporters[1]), 'report')
        other.wait_until_blocked()
    assert other.finish() is True
    assert [(r.handled_at is None, r.details) for r in SignatureReport.objects.order_by('pk')] == [(False, ''), (True, 'My own words.')]


# ── The same agreement twice, and a withdrawal in between ──

def test_a_late_copy_of_a_press_waiting_behind_a_withdrawal_does_not_sign_again(who):
    seen = services.preview(who.user, rules.find(3), 'I took this back.')
    signature = services.agree(who.user, seen)

    def late():
        try:
            return services.agree(who.user, seen).status
        except services.Refused as refused:
            return str(refused)
    with transaction.atomic():
        Profile.objects.select_for_update().get(pk=who.pk)
        other = concurrency.start(late, 'late copy')
        other.wait_until_blocked()
        assert services.withdraw(who.user, signature.pk)
    assert 'closed now' in other.finish()
    assert [s.status for s in Signature.objects.all()] == ['withdrawn']


# ── The switches ──

SWITCHES = '/admin/guestbook/guestbooksettings/'


def _owner():
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    return client


def test_two_first_saves_of_the_switches_at_once_keep_the_first(who):
    """Neither page had a row to show, so only the table itself can make the second one wait."""
    GuestbookSettings.objects.all().delete()
    one, two = _owner(), _owner()
    with transaction.atomic():
        with at(release(2)):
            assert one.post(f'{SWITCHES}add/', {'accepting': 'on', 'seen': ''}).status_code == 302
        other = concurrency.start(lambda: two.post(f'{SWITCHES}add/', {'showing': 'on', 'seen': ''}).content.decode(), 'second')
        other.wait_until_blocked()
    assert 'this press saved nothing' in other.finish()
    switches = GuestbookSettings.objects.get()
    assert (switches.accepting, switches.showing, switches.first_accepted_at) == (True, False, release(2))


def test_two_later_saves_at_once_keep_the_first(who):
    """Switching off in a hurry, while another tab that still shows it on is saved."""
    one, two = _owner(), _owner()
    seen = one.get(f'{SWITCHES}1/change/').context['adminform'].form.initial['seen']
    with transaction.atomic():
        assert one.post(f'{SWITCHES}1/change/', {'seen': seen}).status_code == 302
        other = concurrency.start(lambda: two.post(f'{SWITCHES}1/change/', {'accepting': 'on', 'showing': 'on', 'seen': seen}).content.decode(), 'second')
        other.wait_until_blocked()
    assert 'this press saved nothing' in other.finish()
    switches = GuestbookSettings.objects.get()
    assert (switches.accepting, switches.showing) == (False, False)


def test_a_save_that_does_not_come_from_the_page_keeps_when_signing_first_opened(who):
    """Made from a copy read before signing opened, and saved after."""
    GuestbookSettings.objects.all().delete()
    early = GuestbookSettings.load()

    def late_save():
        early.accepting = True
        early.save()
    with at(release(2)), transaction.atomic():
        set_switches()
        with at(release(7)):
            other = concurrency.start(late_save, 'late')
            other.wait_until_blocked()
    other.finish()
    assert GuestbookSettings.objects.get().first_accepted_at == release(2)


def test_taking_the_watch_away_and_putting_it_back_holds_everything_signed_before(who):
    """The migrations backwards and forwards, as they would really run. Nobody was watching in between."""
    signature = _approved(who.user)
    try:
        call_command('migrate', 'guestbook', '0001', verbosity=0)
        assert not watch.is_kept()
        _save(Profile.objects.get(pk=who.pk), display_psn_username='Placeholder-New')
        _save(Profile.objects.get(pk=who.pk), display_psn_username='Placeholder-One')
    finally:
        call_command('migrate', 'guestbook', verbosity=0)
    assert watch.is_kept()
    signature.refresh_from_db()
    assert signature.identity_version is None and not Signature.objects.under_their_name().exists()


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


def test_an_approval_during_a_change_of_name_shows_nothing_afterwards(who):
    """Neither waits for the other: the change is counted with itself, and reading compares the count."""
    signature = services.agree(who.user, services.preview(who.user, rules.find(3), 'Placeholder answer.'))
    with transaction.atomic():
        _save(Profile.objects.get(pk=who.pk), display_psn_username='Placeholder-New')
        concurrency.start(lambda: approve(signature.pk), 'approve').finish()
    assert 'Placeholder answer.' not in Client().get('/anniversary/2027/guestbook/3/').content.decode()
    assert approve(signature.pk) is False


def test_a_reader_never_waits(who):
    signature = _approved(who.user)
    with transaction.atomic():
        take_down(signature.pk)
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
    assert 'Approved: 1.' in owner.post(queue, {'action': 'approve', **on_the_list(owner.get(queue), signature)}, follow=True).content.decode()


def test_the_whole_way_works_outside_a_test_transaction(who):
    client = Client()
    client.force_login(who.user)
    assert hand_in(client, 8).status_code == 302
    assert Signature.objects.get().position == 8
