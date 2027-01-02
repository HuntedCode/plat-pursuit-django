"""The guestbook on separate connections with real commits: two things at once, in both orders, and the migration as it would really run."""
import time

import pytest
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from anniversary.models import AnniversaryEntry, hold_campaign
from guestbook import rules, services
from guestbook.models import GuestbookSettings, OpenPreview, Signature, SignatureReport
from tests import concurrency
from tests.anniversary_campaign import release
from tests.engine.test_anniversary import _admin_url, _form_data, at, chapter
from tests.factories import UserFactory
from tests.guestbook_helpers import approve, decline, hand_in, make_guestbook, member, on_the_list, placeholder_deadline, press, question, read_now, set_switches, take_down, withdraw  # noqa: F401 -- a fixture
from trophies.models import Profile
from users.views import SettingsView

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
        except (services.Refused, services.LookAgain, services.TextRefused) as refused:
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


def test_a_late_preview_from_another_tab_cannot_be_used_by_an_old_press(who):
    """The newer preview is being made while the older one is pressed. Whichever is first, only one of them signs."""
    older = _agree(who.user, 'Older.')
    with transaction.atomic():
        newer = services.preview(who.user, rules.find(3), 'Newer.')
        other = concurrency.start(older, 'old press')
        other.wait_until_blocked()
    assert other.finish() == 'TextRefused' and not Signature.objects.exists()
    assert services.agree(who.user, newer).text == 'Newer.'


@pytest.mark.parametrize('press_first', [True, False])
def test_an_account_deleted_as_it_signs_leaves_nothing(who, press_first):
    press = _agree(who.user)
    first, second = (press, lambda: _delete(who.user)) if press_first else (lambda: _delete(who.user), press)
    with transaction.atomic():
        first()
        other = concurrency.start(second, 'second')
        other.wait_until_blocked()
    assert other.finish() == (None if press_first else 'Refused')
    assert not Signature.objects.exists() and not OpenPreview.objects.exists()


PROFILE_CHANGES = {'renamed': lambda p: _save(p, display_psn_username='Placeholder-New'), 'made private': lambda p: _save(p, psn_history_public=False),
                   'unlinked': lambda p: p.unlink_user()}


@pytest.mark.parametrize('what', PROFILE_CHANGES)
def test_signing_and_a_change_of_the_psn_profile_never_wait_for_each_other(who, what):
    """What was true when it was looked at is what is signed: a copy of the moment, either way round."""
    def change():
        PROFILE_CHANGES[what](Profile.objects.get(pk=who.pk))
    press = _agree(who.user)
    with transaction.atomic():
        change()
        assert concurrency.start(press, 'press').finish() == 'pending'
    assert Signature.objects.get().shown_as == 'Placeholder-One'
    other = member('Placeholder-Two')
    press = _agree(other.user)
    with transaction.atomic():
        assert press() == 'pending'
        concurrency.start(change, 'change').finish()


def test_signing_in_and_paying_never_wait_for_a_press(who):
    """They write to the account's row, which a press holds."""
    press, account = _agree(who.user), type(who.user).objects.filter(pk=who.user.pk)
    with transaction.atomic():
        assert press() == 'pending'
        assert concurrency.start(lambda: account.update(last_login=timezone.now(), premium_tier=None), 'sign in').finish() == 1


def _save(profile, **fields):
    for name, value in fields.items():
        setattr(profile, name, value)
    profile.save(update_fields=list(fields))


@pytest.mark.parametrize('first,second', [(approve, None), (None, approve), (decline, None), (None, decline)],
                         ids=['approve first', 'withdraw first', 'decline first', 'withdraw before a decline'])
def test_a_decision_and_a_withdrawal_at_once_end_with_the_words_erased(who, first, second):
    signature = services.agree(who.user, services.preview(who.user, rules.find(3), 'Placeholder answer.'))

    def take_back(pk):
        return withdraw(who.user, pk)
    with transaction.atomic():
        assert (first or take_back)(signature.pk) is True
        other = concurrency.start(lambda: (second or take_back)(signature.pk), 'other')
        other.wait_until_blocked()
    assert other.finish() is (first is approve), 'only an approval leaves something to withdraw'
    signature.refresh_from_db()
    assert signature.text == '' and signature.status in ('withdrawn', 'declined')


# ── A report and its sender's account ──

def _report(signature, reporter, details='My own words.'):
    try:
        return services.report(reporter, signature.pk, services.to_report(signature), 'spam', details)
    except services.Refused:
        return 'Refused'


def _delete(user):
    type(user).objects.get(pk=user.pk).delete()


def test_a_report_sent_just_before_its_senders_account_goes_goes_with_it(who):
    signature, reporter = _approved(who.user), member('Placeholder-Two').user
    with transaction.atomic():
        assert _report(signature, reporter) is True
        other = concurrency.start(lambda: _delete(reporter), 'deletion')
        other.wait_until_blocked()
    other.finish()
    assert not SignatureReport.objects.exists() and Signature.objects.get() == signature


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
    """The deletion waits for the account's row, and the report passes it by. Then the deletion takes both."""
    signature = _approved(who.user)
    with transaction.atomic():
        type(who.user).objects.select_for_update(no_key=True).get(pk=who.user.pk)
        deletion = concurrency.start(lambda: _delete(who.user), 'deletion')
        deletion.wait_until_blocked()
        assert concurrency.start(lambda: _report(signature, who.user), 'report').finish() is True
    deletion.finish()
    assert not Signature.objects.exists() and not SignatureReport.objects.exists()


def test_two_members_who_reported_each_other_can_both_go(who):
    """At the very same moment each can hold a report the other needs, and the database stops one of them. That one is whole, and goes the next time."""
    other = member('Placeholder-Two')
    one, two = _approved(who.user), _approved(other.user)
    assert _report(one, other.user) is True and _report(two, who.user) is True
    going = [concurrency.start(lambda user=user: _delete(user), user.username) for user in (who.user, other.user)]
    left = []
    for deletion, user, signature in zip(going, (who.user, other.user), (one, two)):
        try:
            deletion.finish()
        except DatabaseError:
            left.append(user)
            assert Signature.objects.get(pk=signature.pk).text
    assert len(left) < 2
    for user in left:
        _delete(user)
    assert not Signature.objects.exists() and not SignatureReport.objects.exists()


@pytest.mark.parametrize('agree_first', [True, False])
def test_a_reporters_account_going_as_a_held_signature_is_agreed_to_again(who, agree_first):
    """The report must not bring the reporter back."""
    signature, reporter = _approved(who.user), member('Placeholder-Two').user
    assert _report(signature, reporter) is True
    call_command('recover_guestbook')
    set_switches()
    seen = services.preview_again(who.user, rules.find(3))

    def again():
        return services.agree(who.user, seen).status
    first, second = (again, lambda: _delete(reporter)) if agree_first else (lambda: _delete(reporter), again)
    with at(timezone.now() + rules.timedelta(minutes=1)), transaction.atomic():
        first()
        concurrency.start(second, 'second').finish()      # neither needs what the other holds
    assert not SignatureReport.objects.exists() and Signature.objects.get().status == 'pending'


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

def test_a_late_copy_of_a_press_arriving_during_a_withdrawal_does_not_sign_again(who):
    seen = services.preview(who.user, rules.find(3), 'I took this back.')
    signature = services.agree(who.user, seen)

    def late():
        try:
            return services.agree(who.user, seen).status
        except services.Refused as refused:
            return str(refused)
    with transaction.atomic():
        assert withdraw(who.user, signature.pk)
        assert 'cannot sign this one again' in concurrency.start(late, 'during').finish()
    assert 'earlier answer' in late()
    assert [s.status for s in Signature.objects.all()] == ['withdrawn']


# ── A question and its first answer ──

def _reword(client, n=3):
    url = _admin_url(AnniversaryEntry.objects.get(position=n))
    return client.post(url, _form_data(client.get(url)) | {'prompt': 'Reworded?'})


def test_a_question_being_changed_makes_the_first_answer_look_again(who):
    press, owner = _agree(who.user), _owner()
    with transaction.atomic():
        assert _reword(owner).status_code == 302
        other = concurrency.start(press, 'first answer')
        other.wait_until_blocked()
    assert other.finish() == 'LookAgain' and not Signature.objects.exists()
    assert AnniversaryEntry.objects.get(position=3).prompt == 'Reworded?'


def test_a_first_answer_being_signed_stops_the_question_from_changing(who):
    press, owner = _agree(who.user), _owner()
    with transaction.atomic():
        assert press() == 'pending'
        refused = concurrency.start(lambda: _reword(owner).content.decode(), 'reword').finish()
    assert 'cannot be changed right now' in refused and AnniversaryEntry.objects.get(position=3).prompt == question(3)
    assert 'so it stays as it was' in _reword(owner).content.decode()


# ── A recovery while somebody is signing ──

@pytest.mark.parametrize('press_first', [True, False])
def test_nothing_signed_around_a_recovery_slips_past_it(who, press_first):
    press = _agree(who.user)

    def recover():
        call_command('recover_guestbook')
    with transaction.atomic():
        (press if press_first else recover)()
        other = concurrency.start(recover if press_first else press, 'second')
        other.wait_until_blocked()
    assert other.finish() == (None if press_first else 'Refused')
    set_switches()
    assert Signature.objects.count() == int(press_first)
    assert not Signature.objects.agreed_since(GuestbookSettings.load().recovery).exists()


@pytest.mark.parametrize('withdrawal_first', [True, False])
def test_a_withdrawal_around_a_recovery_counts_only_if_it_was_first(who, withdrawal_first):
    """Its page was opened before. Pressed first, it is done. Waiting behind the recovery, it finds that the page no longer counts."""
    signature = _approved(who.user)
    seen = services.to_withdraw(signature)

    def press():
        try:
            return services.withdraw(who.user, signature.pk, seen)
        except services.LookAgain:
            return 'LookAgain'

    def recover():
        call_command('recover_guestbook')
    with transaction.atomic():
        (press if withdrawal_first else recover)()
        other = concurrency.start(recover if withdrawal_first else press, 'second')
        other.wait_until_blocked()
    assert other.finish() == (None if withdrawal_first else 'LookAgain')
    assert Signature.objects.get().is_live is not withdrawal_first


def test_a_withdrawal_waiting_while_it_is_agreed_to_again_has_to_look_again(who):
    """In another tab. The one on the page was hidden, and this one is on its way to being public."""
    signature = _approved(who.user)
    call_command('recover_guestbook')
    set_switches()
    signature.refresh_from_db()
    seen, again = services.to_withdraw(signature), services.preview_again(who.user, rules.find(3))

    def press():
        try:
            return services.withdraw(who.user, signature.pk, seen)
        except services.LookAgain:
            return 'LookAgain'
    with transaction.atomic():
        assert services.agree(who.user, again).status == 'pending'
        other = concurrency.start(press, 'withdrawal')
        other.wait_until_blocked()
    assert other.finish() == 'LookAgain' and Signature.objects.get().is_live
    assert withdraw(who.user, signature.pk)


def test_two_presses_of_the_same_withdrawal_close_it_once(who):
    signature = _approved(who.user)
    seen = services.to_withdraw(signature)
    with transaction.atomic():
        assert services.withdraw(who.user, signature.pk, seen) is True
        other = concurrency.start(lambda: services.withdraw(who.user, signature.pk, seen), 'second press')
        other.wait_until_blocked()
    assert other.finish() is False


# ── Locked tables ──

def test_other_pages_do_not_wait_for_a_guestbook_that_is_locked(who):
    client, owner = Client(), _owner()
    client.force_login(who.user)
    edit = _admin_url(AnniversaryEntry.objects.get(position=3))

    def pages():
        started = time.monotonic()
        codes = [client.get(chapter(3)).status_code, client.get(reverse('settings')).status_code, owner.get(edit).status_code]
        Profile.objects.get(pk=who.pk).unlink_user()
        return codes, time.monotonic() - started
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute('LOCK TABLE guestbook_guestbooksettings, guestbook_signature, guestbook_signaturereport, guestbook_openpreview IN ACCESS EXCLUSIVE MODE')
        codes, seconds = concurrency.start(pages, 'pages').finish()
    assert codes == [200, 200, 200] and seconds < 8, seconds


def test_asking_the_guestbook_leaves_the_callers_patience_as_it_was(who):
    def patience():
        with connection.cursor() as cursor:
            cursor.execute('SHOW lock_timeout')
            return cursor.fetchone()[0]
    usual = patience()
    with transaction.atomic():
        rules.has_signatures(who.user)
        assert patience() == usual
        with pytest.raises(DatabaseError), rules.briefly(), connection.cursor() as cursor:
            assert patience() == '500ms'
            cursor.execute('SELECT 1 FROM not_a_table')
        assert patience() == usual
    with rules.briefly():
        pass
    assert patience() == usual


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
    assert (switches.accepting, switches.showing) == (True, False)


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


def test_an_old_copy_of_the_switches_cannot_undo_a_recovery(who):
    """Made from a copy read before the recovery, and saved after. Everything held would be shown."""
    early, held = GuestbookSettings.load(), _approved(who.user)
    call_command('recover_guestbook')
    early.save()
    assert GuestbookSettings.load().recovered_at and not Signature.objects.agreed_since(GuestbookSettings.load().recovery).filter(pk=held.pk).exists()


# ── The migration ──

def _tables():
    return {name for name in connection.introspection.table_names() if name.startswith('guestbook')}


@pytest.fixture
def uninstalled(who):
    call_command('migrate', 'guestbook', 'zero', verbosity=0)
    assert not _tables()
    yield who
    call_command('migrate', 'guestbook', verbosity=0)
    assert len(_tables()) == 4


def test_the_migration_gives_up_after_five_seconds_and_leaves_nothing_behind(uninstalled):
    """Somebody is writing to the accounts table and does not finish. Afterwards the same command simply works."""
    account = type(uninstalled.user).objects.filter(pk=uninstalled.user.pk)
    with transaction.atomic():
        account.update(last_login=timezone.now())
        started = time.monotonic()
        with pytest.raises(DatabaseError):
            concurrency.start(lambda: call_command('migrate', 'guestbook', verbosity=0), 'migrate').finish()
        assert time.monotonic() - started < 12
    assert not _tables()


def test_an_earlier_draft_is_refused_before_anything_is_touched(uninstalled):
    with connection.cursor() as cursor:
        cursor.execute("CREATE FUNCTION guestbook_account_deleted() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$")
        try:
            with pytest.raises(DatabaseError, match='An earlier draft'):
                call_command('migrate', 'guestbook', verbosity=0)
            assert not _tables()
        finally:
            cursor.execute('DROP FUNCTION guestbook_account_deleted()')


def test_without_the_tables_an_account_can_still_be_deleted(uninstalled):
    _delete(uninstalled.user)
    assert not type(uninstalled.user).objects.filter(pk=uninstalled.user.pk).exists()


def test_every_link_is_the_databases_own_and_erases():
    with connection.cursor() as cursor:
        cursor.execute("SELECT conrelid::regclass::text, confrelid::regclass::text, confdeltype FROM pg_constraint "
                       "WHERE contype = 'f' AND conrelid::regclass::text LIKE 'guestbook%' ORDER BY 1, 2")
        assert cursor.fetchall() == [
            ('guestbook_openpreview', 'users_customuser', 'c'), ('guestbook_signature', 'users_customuser', 'c'),
            ('guestbook_signaturereport', 'guestbook_signature', 'c'), ('guestbook_signaturereport', 'users_customuser', 'c')]
        cursor.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND (tgname LIKE 'guestbook%' OR tgrelid::regclass::text LIKE 'guestbook%')")
        assert cursor.fetchall() == [], 'no triggers of our own'


# ── Nobody waits who should not ──

def test_signing_never_waits_for_a_campaign_being_edited(who):
    press = _agree(who.user)
    with transaction.atomic():
        hold_campaign()
        assert concurrency.start(press, 'press').finish() == 'pending'


def test_a_sync_adding_rows_for_the_hunter_does_not_wait_for_a_press(who):
    """Nor one that saves the profile: a press only reads it."""
    press = _agree(who.user)

    def hold_the_profile():
        with transaction.atomic():
            return Profile.objects.select_for_update().get(pk=who.pk).pk
    with transaction.atomic():
        press()
        assert concurrency.start(hold_the_profile, 'sync').finish() == who.pk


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


def _leaving(user):
    if not user.check_password('placeholder'):      # a new one would sign the other press out
        user.set_password('placeholder')
        user.save()
    client = Client()
    client.force_login(user)
    return client, lambda: client.post(reverse('settings'), {'action': 'delete_account', 'password': 'placeholder'})


def test_a_deletion_the_database_refuses_at_the_very_end_leaves_the_member_signed_in(who):
    """Some of its checks only run as the transaction commits."""
    client, leave = _leaving(who.user)
    with connection.cursor() as cursor:
        cursor.execute("CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'no'; END $$; "
                       'CREATE CONSTRAINT TRIGGER refuse AFTER DELETE ON users_customuser DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse()')
    try:
        assert leave().url == reverse('settings')
        page = client.get(reverse('settings'))
        assert page.context['user'] == who.user and 'nothing has been deleted' in page.content.decode()
    finally:
        with connection.cursor() as cursor:      # another one: the view may have closed the connection to be sure of its answer
            cursor.execute('DROP TRIGGER refuse ON users_customuser; DROP FUNCTION refuse()')
    assert leave().url == reverse('account_deleted') and not type(who.user).objects.filter(pk=who.user.pk).exists()


def test_deleting_an_account_twice_at_once_is_no_error(who):
    _approved(who.user)
    (_, first), (_, second) = _leaving(who.user), _leaving(who.user)
    with transaction.atomic():
        assert first().url == reverse('account_deleted')
        other = concurrency.start(second, 'second press')
        other.wait_until_blocked()
    assert other.finish().status_code == 302 and not Signature.objects.exists()


def _waiting_for_us():      # from the locks: inside a transaction `pg_stat_activity` stays as it was first read
    with connection.cursor() as cursor:
        cursor.execute('SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))')
        return cursor.fetchone()[0]


@pytest.mark.parametrize('committed', [True, False])
def test_asking_whether_an_account_is_gone_waits_for_a_deletion_that_is_still_finishing(who, committed):
    """A connection can be lost while the database is still at it. Looking without waiting would call it undone."""
    pk = who.user_id
    with transaction.atomic():
        who.user.delete()
        asking = concurrency.start(lambda: SettingsView._is_gone(pk), 'asking')
        deadline = time.monotonic() + 4
        while not _waiting_for_us():      # not `wait_until_blocked`: it opens a connection of its own, as it would after losing one
            assert time.monotonic() < deadline, 'it did not wait'
            time.sleep(0.02)
        transaction.set_rollback(not committed)
    assert asking.finish() is committed


def test_asking_whether_an_account_is_gone_gives_up_and_says_it_does_not_know(who):
    pk = who.user_id
    with transaction.atomic():
        who.user.delete()
        assert concurrency.start(lambda: SettingsView._is_gone(pk), 'asking').finish() is None
