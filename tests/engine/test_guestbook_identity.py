"""Who a signature belongs to, and what an agreement is good for: changes that are undone, changes nobody recorded, another PSN
account behind the same name, late and repeated presses, older code, a restored backup, and a sync that read the profile too early."""
import pytest
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.test.utils import CaptureQueriesContext

from guestbook import rules, services, watch
from guestbook.models import GuestbookSettings, IdentityVersion, Signature, SignatureReport
from tests.engine.test_anniversary import at
from tests.engine.test_guestbook import (ALL_OUT, MINE, WEEK, _client, _private, _public, _relink, _rename, _signed, _signed_in, _unlink,
                                         _withdraw_url)
from tests.factories import ProfileFactory, UserFactory
from tests.guestbook_helpers import address, approve, decline, hand_in, make_guestbook, member, press, set_switches, take_down
from trophies.models import Profile
from trophies.services.psn_api_service import PsnApiService

pytestmark = pytest.mark.django_db


def _sync(profile, name=None, account=None, public=True):
    """The profile step of a full sync, saving from the copy `profile`, which may be an old one."""
    return PsnApiService.update_profile_from_legacy(profile, {'profile': {
        'accountId': account or profile.account_id, 'onlineId': name or profile.display_psn_username, 'npId': 'x', 'avatarUrls': [],
        'trophySummary': {'level': 1, 'progress': 1, 'earnedTrophies': {}}}}, public)


def _copy(profile):
    return Profile.objects.get(pk=profile.pk)


def _version(profile):
    return IdentityVersion.of(profile)


# ── The database keeps count ──────────────────────────────────────────────────────────────────────────────────

CHANGES = {'user_id': None, 'is_linked': False, 'psn_history_public': False, 'display_psn_username': 'Placeholder-New', 'account_id': 'psn-Other'}


@pytest.mark.parametrize('field', CHANGES)
def test_a_change_made_and_undone_behind_our_back_is_remembered(field):
    """A bulk update sends no signal, and older code after a rollback knows nothing about signatures. The database sees both."""
    make_guestbook()
    signature = _signed(text='Still mine?')
    table = Profile.objects.filter(pk=signature.profile_id)
    before = table.values_list(field, flat=True).get()
    with connection.cursor() as cursor:
        cursor.execute(f'UPDATE trophies_profile SET {field} = %s WHERE id = %s', [CHANGES[field], signature.profile_id])
        cursor.execute(f'UPDATE trophies_profile SET {field} = %s WHERE id = %s', [before, signature.profile_id])
    assert table.values_list(field, flat=True).get() == before and _version(signature.profile) == 2
    assert 'Still mine?' not in _public()


def test_a_change_that_cannot_be_counted_is_not_made_and_an_ordinary_sync_never_notices():
    make_guestbook()
    who = _signed(text='Sync first.').profile
    with connection.cursor() as cursor:
        cursor.execute("CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'placeholder fault'; END $$; "
                       'CREATE TRIGGER refuse BEFORE INSERT OR UPDATE ON guestbook_identityversion FOR EACH ROW EXECUTE FUNCTION refuse()')
    for changed in (lambda: _private(who), lambda: _sync(_copy(who), name='Placeholder-New'), lambda: _unlink(who)):
        with pytest.raises(DatabaseError, match='placeholder fault'), transaction.atomic():
            changed()
        assert 'Sync first.' in _public(), 'nothing changed, so there is nothing to hide'
    _sync(_copy(who))
    _private(who, False)      # "history is public", after nearly every PSN call
    _copy(who).increment_sync_progress()
    Profile.objects.filter(pk=who.pk).update(total_trophies=5)
    assert 'Sync first.' in _public()


def test_an_ordinary_sync_counts_nothing_and_asks_nothing():
    make_guestbook()
    who = _copy(_signed(text='Here to stay.').profile)
    with CaptureQueriesContext(connection) as queries:
        _sync(who)
        who.set_history_public_flag(True)
        who.save()
    assert not [q for q in queries if 'guestbook' in q['sql']] and _version(who) == 0
    assert 'Here to stay.' in _public()


def test_profiles_nobody_has_linked_are_not_counted():
    stranger = ProfileFactory(user=None, is_linked=False)
    _rename(stranger, 'Placeholder-New')
    assert not IdentityVersion.objects.exists()
    _relink(stranger, UserFactory())
    assert _version(stranger) == 1


# ── PSN's account number decides ──────────────────────────────────────────────────────────────────────────────

def test_another_psn_account_behind_the_same_name_and_profile_hides_it_and_cannot_agree():
    make_guestbook()
    signature = _signed(text='Who said this?')
    _sync(_copy(signature.profile), account='psn-Other')
    assert 'Who said this?' not in _public()
    client = _client(_copy(signature.profile))
    with at(ALL_OUT):
        page = client.get(address(3)).content.decode()
        assert 'you signed with a different PSN account' in page and 'value="again"' not in page
        mine = client.get(MINE).content.decode()
        assert 'you signed with a different PSN account' in mine and 'Show it again' not in mine
        assert 'nothing to show again' in press(client, 3, 'again').content.decode()
    _sync(_copy(signature.profile), account=signature.psn_account)
    assert 'Who said this?' not in _public(), 'putting it right lets the member agree again. It does not agree for them'
    with at(ALL_OUT):
        seen = press(client, 3, 'again').context['preview']
        press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert 'Who said this?' in _public()


def test_a_count_that_was_put_back_does_not_help_another_psn_account():
    """The number alone is enough to hide it, even if everything else matches."""
    make_guestbook()
    signature = _signed(text='Who said this?')
    Profile.objects.filter(pk=signature.profile_id).update(account_id='psn-Other')
    IdentityVersion.objects.update(number=signature.identity_version)
    assert 'Who said this?' not in _public() and not approve(signature.pk)


def test_linking_another_psn_account_does_not_carry_a_signature_over():
    make_guestbook()
    signature = _signed(text='From my old account.')
    user = signature.user
    _unlink(signature.profile)
    other = ProfileFactory(user=None, is_linked=False, display_psn_username='Placeholder-Two', account_id='psn-Two')
    _relink(other, user)
    client = _signed_in(user)
    with at(ALL_OUT):
        assert 'different PSN account' in client.get(address(3)).content.decode()
        assert client.post(_withdraw_url(signature)).status_code == 302
        assert hand_in(client, 3, 'From my new account.').status_code == 302


def test_the_same_psn_account_on_another_profile_row_agrees_again_and_is_read_again():
    """What a merge of two profile rows leaves: PSN says it is the same person, and our row is a new one."""
    make_guestbook()
    signature = _signed(text='Same person.')
    user, account = signature.user, signature.psn_account
    _unlink(signature.profile)
    Profile.objects.filter(pk=signature.profile_id).update(account_id=None, psn_username='retired')
    _relink(ProfileFactory(user=None, is_linked=False, display_psn_username='Placeholder-One', account_id=account), user)
    client = _signed_in(user)
    with at(ALL_OUT):
        press(client, 3, 'agree', token=press(client, 3, 'again').context['preview'].token, agreed='yes')
    assert Signature.objects.get().status == 'pending' and 'Same person.' not in _public()


# ── A sync that read the profile too early ────────────────────────────────────────────────────────────────────

def test_a_full_sync_that_read_the_profile_before_the_member_linked_shows_nothing_it_should_not():
    """The sync saves the link it read at the start, so it can undo a link made meanwhile. The guestbook must hide, and must not
    come back without an agreement when the member links again."""
    make_guestbook()
    who = member()
    user = who.user
    _unlink(who)
    early = _copy(who)
    _relink(who, user)
    signature = _signed(_copy(who), text='Signed during the sync.')
    _sync(early)
    assert 'Signed during the sync.' not in _public() and not approve(signature.pk)
    if not _copy(who).user_id:
        _relink(who, user)
    assert 'Signed during the sync.' not in _public()
    client = _signed_in(user)
    with at(ALL_OUT):
        press(client, 3, 'agree', token=press(client, 3, 'again').context['preview'].token, agreed='yes')
    assert 'Signed during the sync.' in _public()


@pytest.mark.parametrize('somebody_else', [False, True], ids=['nobody linked it since', 'somebody else did'])
def test_a_full_sync_that_read_the_profile_before_it_was_unlinked_brings_nothing_back(somebody_else):
    make_guestbook()
    signature = _signed(text='Before I left.')
    early = _copy(signature.profile)
    assert early.user_id
    _unlink(signature.profile)
    if somebody_else:
        newcomer = UserFactory()
        _relink(signature.profile, newcomer)
        with at(ALL_OUT):
            hand_in(_signed_in(newcomer), 3, 'After you left.')
            assert approve(Signature.objects.get(user=newcomer).pk)
    _sync(early)
    page = _public()
    assert 'Before I left.' not in page and 'After you left.' not in page


def test_a_sync_that_only_marks_the_history_public_hides_nothing_signed_meanwhile():
    """A first sync keeps one copy of the profile for its whole walk, and the member can link and sign meanwhile."""
    make_guestbook()
    who = member()
    user = who.user
    _unlink(who)
    early = _copy(who)
    _relink(who, user)
    _signed(_copy(who), text='Signed during the first sync.')
    early.set_history_public_flag(True)
    early.increment_sync_progress()
    assert 'Signed during the first sync.' in _public()


def test_a_sync_that_renames_the_hunter_hides_it():
    make_guestbook()
    signature = _signed(text='Under my old name.')
    _sync(_copy(signature.profile), name='Placeholder-New')
    page = _public()
    assert 'Under my old name.' not in page and 'Placeholder-New' not in page


# ── An agreement is good once, for what was on the screen ─────────────────────────────────────────────────────

UNDONE = {'privacy': lambda who: (_private(who), _private(who, False)), 'name': lambda who: (_rename(who, 'Placeholder-New'), _rename(who, 'Placeholder-One')),
          'link': lambda who: (user := who.user, _unlink(who), _relink(who, user))}


@pytest.mark.parametrize('what', UNDONE)
def test_a_change_since_the_preview_asks_again_even_if_it_was_undone(what):
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']
        UNDONE[what](who)
        page = press(client, 3, 'agree', token=seen.token, agreed='yes')
        assert 'Something changed since your preview' in page.content.decode() and not Signature.objects.exists()
        assert press(client, 3, 'agree', token=page.context['preview'].token).status_code == 200 and not Signature.objects.exists(), 'the box again'
        assert press(client, 3, 'agree', token=page.context['preview'].token, agreed='yes').status_code == 302


@pytest.mark.parametrize('how', ['withdrawn', 'declined'])
def test_a_late_copy_of_an_old_press_does_not_sign_again(how):
    """The browser, or the line in between, sends the first press once more after the signature is closed."""
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='I took this back.').context['preview']
        press(client, 3, 'agree', token=seen.token, agreed='yes')
        first = Signature.objects.get()
        assert services.withdraw(who.user, first.pk) if how == 'withdrawn' else decline(first.pk)
        late = press(client, 3, 'agree', token=seen.token, agreed='yes')
        assert 'I took this back.' not in late.content.decode() and 'You can write a new one.' in late.content.decode()
        assert list(Signature.objects.values_list('status', flat=True)) == [how], 'the second try is still theirs'
        assert hand_in(client, 3, 'My second try.').status_code == 302
        press(client, 3, 'agree', token=seen.token, agreed='yes')
        assert client.post(_withdraw_url(first)).status_code == 302
    assert Signature.objects.live().get().text == 'My second try.'


def test_a_newer_preview_replaces_an_older_one():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        older = press(client, 3, 'preview', text='First thoughts.').context['preview']
        newer = press(client, 3, 'preview', text='Second thoughts.').context['preview']
        refused = press(client, 3, 'agree', token=older.token, agreed='yes')
        assert 'That preview is out of date' in refused.content.decode() and refused.context['typed'] == 'First thoughts.'
        assert not Signature.objects.exists()
        press(client, 3, 'agree', token=newer.token, agreed='yes')
    assert Signature.objects.get().text == 'Second thoughts.'


def test_going_back_to_change_the_words_lets_go_of_the_preview():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Not quite.').context['preview']
        press(client, 3, 'edit', token=seen.token)
        assert 'out of date' in press(client, 3, 'agree', token=seen.token, agreed='yes').content.decode()
    assert not Signature.objects.exists()


def test_previews_of_two_entries_do_not_replace_each_other():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = {n: press(client, n, 'preview', text=f'For {n}.').context['preview'] for n in (3, 4)}
        for n in seen:
            assert press(client, n, 'agree', token=seen[n].token, agreed='yes').status_code == 302


@pytest.mark.parametrize('then', ['hidden again', 'withdrawn', 'taken down', 'nothing'])
def test_a_late_copy_of_agreeing_again_changes_nothing(then):
    make_guestbook()
    signature = _signed(text='Show me again.')
    who = signature.profile
    UNDONE['privacy'](who)
    client = _client(_copy(who))
    with at(ALL_OUT):
        seen = press(client, 3, 'again').context['preview']
        press(client, 3, 'agree', token=seen.token, agreed='yes')
        {'hidden again': lambda: UNDONE['privacy'](who), 'withdrawn': lambda: services.withdraw(signature.user, signature.pk),
         'taken down': lambda: take_down(signature.pk), 'nothing': lambda: None}[then]()
        before = Signature.objects.values().get()
        press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert Signature.objects.values().get() == before
    assert ('Show me again.' in _public()) is (then == 'nothing')


def test_the_sealed_preview_does_not_carry_the_account_number():
    """It is signed, not secret: the browser can read it."""
    make_guestbook()
    who = member()
    with at(ALL_OUT):
        seen = services.preview(who.user, rules.find(3), 'Hello.')
    assert who.account_id not in str(seen) and 'psn-' not in str(services.signing.loads(seen.token, salt=services._SALT))


# ── Accounts that go ──────────────────────────────────────────────────────────────────────────────────────────

def test_older_code_deleting_an_account_erases_it_all_the_same():
    """Older code does not know these tables. It deletes the account's row, and the database does the rest."""
    make_guestbook()
    signature, kept = _signed(text='Left behind?'), _signed(member('Placeholder-Two'), text='Somebody else.')
    user = signature.user
    SignatureReport.objects.create(signature=signature, reporter=kept.user, reason='spam')
    SignatureReport.objects.create(signature=kept, reporter=user, reason='spam', details='My own words.')
    with connection.cursor() as cursor:
        cursor.execute('UPDATE trophies_profile SET user_id = NULL, is_linked = false WHERE user_id = %s', [user.pk])
        cursor.execute('DELETE FROM users_customuser WHERE id = %s', [user.pk])
    assert list(Signature.objects.all()) == [kept]
    assert SignatureReport.objects.values_list('reporter', 'details', 'reason').get() == (None, '', 'spam')


# ── Recovering ────────────────────────────────────────────────────────────────────────────────────────────────

def _recover(capsys, **options):
    call_command('recover_guestbook', **options)
    switches = GuestbookSettings.load()
    assert (switches.accepting, switches.showing) == (False, False)
    return capsys.readouterr().out


def _left_behind(signature):
    """As it would be if nothing had erased it: made for an account that does not exist."""
    Signature.objects.filter(pk=signature.pk).update(user_id=10 ** 9)
    SignatureReport.objects.update(reporter_id=10 ** 9)


def test_recovering_after_older_code_erases_what_was_left_and_keeps_the_rest(capsys):
    make_guestbook()
    signature, kept = _signed(text='Left behind.'), _signed(member('Placeholder-Two'), text='Still here.')
    SignatureReport.objects.create(signature=kept, reporter=signature.user, reason='spam', details='My own words.')
    IdentityVersion.objects.create(pk=10 ** 9)
    opened = GuestbookSettings.load().first_accepted_at
    _left_behind(signature)
    said = _recover(capsys)
    assert '1 signatures' in said and '1 reports' in said and 'again: 0' in said and 'NOT KEEPING' not in said
    assert SignatureReport.objects.values_list('reporter', 'details').get() == (None, '') and not IdentityVersion.objects.filter(pk=10 ** 9).exists()
    set_switches()
    assert 'Left behind.' not in _public() and 'Still here.' in _public()
    assert GuestbookSettings.load().first_accepted_at == opened, 'nobody gets another week'


def test_after_a_restored_backup_nothing_shows_until_it_is_agreed_to_and_read_again(capsys):
    """The backup may hold what was since withdrawn, taken down, or hidden by a change of name."""
    make_guestbook()
    signature = _signed(text='From the backup.')
    assert 'again: 1' in _recover(capsys, hold=True)
    set_switches()
    client = _client(signature.user.profile)
    assert 'From the backup.' not in _public() and not approve(signature.pk)
    with at(ALL_OUT + WEEK * 3):
        assert 'please agree to it again' in client.get(address(3)).content.decode()
        assert 'Hidden until you agree to it again' in client.get(MINE).content.decode()
        press(client, 3, 'agree', token=press(client, 3, 'again').context['preview'].token, agreed='yes')
    assert Signature.objects.get().status == 'pending' and 'From the backup.' not in _public()
    assert approve(signature.pk) and 'From the backup.' in _public()


def test_without_the_database_watching_everything_is_held_and_it_cannot_be_switched_on(capsys):
    make_guestbook()
    _signed(text='Nobody was watching.')
    assert watch.is_kept()
    with connection.cursor() as cursor:
        cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')      # or this transaction may not alter the table
        cursor.execute('ALTER TABLE trophies_profile DISABLE TRIGGER guestbook_identity_changed')
    assert not watch.is_kept()
    said = _recover(capsys)
    assert 'NOT KEEPING WATCH' in said and 'again: 1' in said
    owner = _signed_in(UserFactory(is_staff=True, is_superuser=True))
    url = '/admin/guestbook/guestbooksettings/1/change/'
    set_switches(accepting=True, showing=False)
    assert owner.post(url, {'accepting': 'on', 'seen': owner.get(url).context['adminform'].form.initial['seen']}).status_code == 302, 'on already'
    set_switches(showing=False, accepting=False)
    for switch in ('accepting', 'showing'):
        seen = owner.get(url).context['adminform'].form.initial['seen']
        assert 'cannot be switched on' in owner.post(url, {switch: 'on', 'seen': seen}).content.decode()
    assert owner.post(url, {'seen': owner.get(url).context['adminform'].form.initial['seen']}).status_code == 302, 'off always works'
