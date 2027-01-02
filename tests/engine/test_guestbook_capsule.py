"""The time capsule: a signature is a copy of the day, tied to the website account and to nothing on PSN. An agreement is good once, for what
was on the screen. A restored backup is believed about nothing until the writers say so. And no other page needs the guestbook to work."""
import datetime as dt
import re
from uuid import UUID

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from anniversary.models import AnniversaryEntry
from guestbook import rules, services
from guestbook.models import GuestbookSettings, OpenPreview, Signature, SignatureReport
from tests.anniversary_campaign import change, release
from tests.engine.test_anniversary import OPENING_URL, _admin_url, at, chapter
from tests.engine.test_guestbook import (ALL_OUT, MINE, WEEK, _client, _private, _public, _relink, _rename, _report_url, _signed, _signed_in, _unlink,
                                         _withdraw_url, owner)  # noqa: F401 -- `owner` is a fixture
from tests.factories import ProfileFactory, UserFactory
from tests.guestbook_helpers import address, approve, decline, hand_in, make_guestbook, member, placeholder_deadline, press, question, set_switches, take_down  # noqa: F401 -- a fixture
from trophies.models import Profile
from trophies.services.psn_api_service import PsnApiService

pytestmark = pytest.mark.django_db


def _sync(profile, name=None, account=None, public=True):
    """The profile step of a full sync."""
    return PsnApiService.update_profile_from_legacy(Profile.objects.get(pk=profile.pk), {'profile': {
        'accountId': account or profile.account_id, 'onlineId': name or profile.display_psn_username, 'npId': 'x', 'avatarUrls': [],
        'trophySummary': {'level': 1, 'progress': 1, 'earnedTrophies': {}}}}, public)


# ── Nothing on PSN touches it ─────────────────────────────────────────────────────────────────────────────────

AFTERWARDS = {
    'renamed by a sync': lambda p: _sync(p, name='Placeholder-New'),
    'made private': _private,
    'unlinked': _unlink,
    'linked by somebody else': lambda p: (_unlink(p), _relink(p, UserFactory())),
    'another PSN account behind the profile': lambda p: _sync(p, account='psn-Other'),
    'the profile deleted': lambda p: Profile.objects.filter(pk=p.pk).delete(),
}


@pytest.mark.parametrize('approved', [True, False], ids=['approved', 'waiting'])
@pytest.mark.parametrize('what', AFTERWARDS)
def test_what_happens_to_the_psn_profile_later_changes_nothing(what, approved):
    make_guestbook()
    who = member()
    signature, user = _signed(who, text='How it was.', approved=approved), who.user
    before = Signature.objects.values().get()
    with CaptureQueriesContext(connection) as queries:
        AFTERWARDS[what](who)
    assert not [q['sql'] for q in queries if 'guestbook' in q['sql']], 'not even a look'
    assert Signature.objects.values().get() == before
    assert approved or approve(signature.pk), 'and it can still be approved'
    assert 'Signed as <bdi>Placeholder-One</bdi> on <time datetime="2032-03-19">March 19, 2032</time>' in _public()
    client = _signed_in(user)
    with at(ALL_OUT):
        assert 'How it was.' in client.get(address(3)).content.decode() and 'How it was.' in client.get(MINE).content.decode()
        client.post(_withdraw_url(signature))
    assert Signature.objects.get().status == 'withdrawn'


def test_nothing_in_the_row_leads_to_the_psn_account():
    make_guestbook()
    who = member()
    with at(ALL_OUT):
        seen = press(_client(who), 3, 'preview', text='Hello.').context['preview']
    signature = _signed(who)
    assert {f.name for f in Signature._meta.get_fields()} == {
        'id', 'reports', 'position', 'user', 'attempt', 'text', 'shown_as', 'signed_on', 'question', 'status', 'consent_version', 'consented_at', 'decided_at'}
    for kept in (Signature.objects.values().get(), seen, services.signing.loads(seen.token, salt=services._SALT)):
        assert who.account_id not in str(kept)
    page = _public()
    drawn = page[page.index('<figure'):page.index('</figure>')]
    assert signature.shown_as in drawn and 'href' not in drawn and who.psn_username not in page


def test_it_belongs_to_the_website_account_and_so_does_the_one_try():
    """Linking another PSN account brings no second signature, and whoever links the first one next has their own."""
    make_guestbook()
    who = member()
    user = who.user
    _signed(who, text='From my first PSN account.')
    _unlink(who)
    _relink(ProfileFactory(user=None, is_linked=False, display_psn_username='Placeholder-Two', account_id='psn-Two'), user)
    newcomer = UserFactory()
    _relink(who, newcomer)
    with at(ALL_OUT):
        assert 'cannot sign this one again' in press(_signed_in(user), 3, 'preview', text='Again.').content.decode()
        theirs = _signed_in(newcomer)
        assert 'name="text"' in theirs.get(address(3)).content.decode() and 'first PSN' not in theirs.get(MINE).content.decode()
        assert hand_in(theirs, 3, 'From the next owner.').status_code == 302
    assert [s.shown_as for s in Signature.objects.all()] == ['Placeholder-One'] * 2, 'the same name twice is allowed'


# ── An agreement is good once, for what was on the screen ─────────────────────────────────────────────────────

def test_the_newest_preview_is_kept_in_the_database_without_its_words():
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        for text in ('First thoughts.', 'Second thoughts.'):
            seen = press(client, 3, 'preview', text=text).context['preview']
        assert OpenPreview.objects.values_list('user', 'position', 'serial').get() == (who.user_id, 3, UUID(seen.serial))
        assert {f.name for f in OpenPreview._meta.fields} == {'id', 'user', 'position', 'serial'}
        cache.clear()
        assert press(client, 3, 'agree', token=seen.token, agreed='yes').status_code == 302, 'the cache has no say'
    assert not OpenPreview.objects.exists(), 'used up'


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
    assert Signature.objects.get().text == 'Second thoughts.', 'and the old press did not use the new one up'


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


def test_a_signing_that_fails_does_not_use_the_preview_up():
    make_guestbook()
    who = member()
    with at(ALL_OUT):
        seen = services.preview(who.user, rules.find(3), 'Hello.')
        with pytest.MonkeyPatch.context() as patched, pytest.raises(DatabaseError):
            patched.setattr(Signature.objects, 'create', _fails)
            services.agree(who.user, seen)
        assert OpenPreview.objects.exists() and not Signature.objects.exists()
        assert services.agree(who.user, seen).text == 'Hello.'


def _fails(*args, **kwargs):
    raise DatabaseError('placeholder fault')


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


@pytest.mark.parametrize('what,words', [
    (lambda who: _private(who), 'trophy history is private'), (lambda who: _unlink(who), 'Link your PSN account'),
    (lambda who: Profile.objects.filter(pk=who.pk).update(account_id=None), 'has not finished syncing'),
], ids=['private', 'unlinked', 'no PSN account number'])
def test_everything_is_asked_again_at_the_last_press(what, words):
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']
        what(who)
        assert words in press(client, 3, 'agree', token=seen.token, agreed='yes').content.decode()
    assert not Signature.objects.exists()


def _another_profile_with_the_same_name(who):
    user = who.user
    _unlink(who)
    Profile.objects.filter(pk=who.pk).update(psn_username='retired')
    _relink(ProfileFactory(user=None, is_linked=False, display_psn_username='Placeholder-One', account_id='psn-Two'), user)


@pytest.mark.parametrize('what', [lambda who: _sync(who, account='psn-Other'), _another_profile_with_the_same_name], ids=['same profile', 'another profile'])
def test_another_psn_account_behind_the_same_name_has_to_look_again(what):
    """A PSN ID can be given up and taken by somebody else, so the name alone does not say who it is."""
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']
        what(who)
        page = press(client, 3, 'agree', token=seen.token, agreed='yes')
        assert 'Something changed since your preview' in page.content.decode() and not Signature.objects.exists()
        assert press(client, 3, 'agree', token=page.context['preview'].token).status_code == 200 and not Signature.objects.exists(), 'the box again'
        assert press(client, 3, 'agree', token=page.context['preview'].token, agreed='yes').status_code == 302


def test_midnight_in_the_east_asks_for_another_look():
    make_guestbook()
    client = _client(member())
    midnight = release(7).replace(hour=0) + dt.timedelta(days=1)
    with at(midnight - dt.timedelta(seconds=1)):
        seen = press(client, 3, 'preview', text='Late night.').context['preview']
        assert seen.signed_on == '2032-03-19'
    with at(midnight):
        page = press(client, 3, 'agree', token=seen.token, agreed='yes')
        assert 'March 20, 2032' in page.content.decode() and not Signature.objects.exists()
        press(client, 3, 'agree', token=page.context['preview'].token, agreed='yes')
    assert Signature.objects.get().signed_on == dt.date(2032, 3, 20)


# ── Recovering ────────────────────────────────────────────────────────────────────────────────────────────────

def _recover(capsys, now=ALL_OUT + WEEK, **options):
    with at(now):
        call_command('recover_guestbook', **options)
    switches = GuestbookSettings.load()
    assert (switches.accepting, switches.showing, switches.recovered_at) == (False, False, now)
    return capsys.readouterr().out


def test_after_a_restored_backup_nothing_shows_until_it_is_agreed_to_and_read_again(capsys):
    """Agreeing again takes the website account alone: the PSN link may be long gone. Nothing about the signature is new."""
    make_guestbook()
    signature = _signed(text='From the backup.')
    user = signature.user
    _unlink(user.profile)
    assert 'again: 1.' in _recover(capsys)
    set_switches(accepting=False)
    later = ALL_OUT + WEEK * 3
    client = _signed_in(user)
    assert 'From the backup.' not in _public(now=later) and not approve(signature.pk)
    with at(later):
        assert services.find_public(signature.pk) is None
        assert 'the site was restored from a backup, so please agree to this one again' in client.get(address(3)).content.decode()
        mine = client.get(MINE).content.decode()
        assert 'It stays hidden until you agree to it again.' in mine and f'href="{address(3)}"' in mine
        seen = press(client, 3, 'again', text='Different words.').context['preview']
        assert (seen.text, seen.shown_as, seen.signed_on) == ('From the backup.', 'Placeholder-One', '2032-03-19'), 'as it was on the day'
        assert 'Tick the box' in press(client, 3, 'agree', token=seen.token).content.decode()
        press(client, 3, 'agree', token=seen.token, agreed='yes')
    again = Signature.objects.get()
    assert (again.pk, again.status, again.consented_at, again.signed_on) == (signature.pk, 'pending', later, dt.date(2032, 3, 19))
    assert 'From the backup.' not in _public(now=later)
    assert services.approve(signature.pk, signature.version) is False, 'a page from before the recovery could approve it unseen'
    assert approve(signature.pk) and 'From the backup.' in _public(now=later)


def test_every_preview_from_before_the_recovery_is_void(capsys):
    """Its page may still be open, and the backup may hold the preview itself."""
    make_guestbook()
    who, held = member(), _signed(member('Placeholder-Two'))
    with at(ALL_OUT):
        seen = services.preview(who.user, rules.find(3), 'Hello.')
    row = OpenPreview.objects.values().get()
    _recover(capsys, now=ALL_OUT + dt.timedelta(minutes=1))
    assert not OpenPreview.objects.exists()
    set_switches()
    with at(ALL_OUT + dt.timedelta(minutes=2)):
        client = _client(who)
        assert 'out of date' in press(client, 3, 'agree', token=seen.token, agreed='yes').content.decode()
        OpenPreview.objects.create(**row)
        with pytest.raises(services.LookAgain):
            services.agree(who.user, seen)
        again = services.preview_again(held.user, rules.find(3))
    _recover(capsys, now=ALL_OUT + dt.timedelta(minutes=3))
    set_switches()
    with at(ALL_OUT + dt.timedelta(minutes=4)), pytest.raises(services.LookAgain):
        services.agree(held.user, again)
    assert list(Signature.objects.values_list('pk', 'consented_at')) == [(held.pk, ALL_OUT)]


def test_a_held_signature_can_be_withdrawn_and_what_is_signed_since_is_not_held(capsys):
    make_guestbook()
    held = _signed()
    _recover(capsys)
    set_switches()
    after = ALL_OUT + WEEK - dt.timedelta(seconds=1)
    GuestbookSettings.objects.update(recovered_at=after - dt.timedelta(seconds=1))
    _signed(member('Placeholder-Two'), text='Since then.', now=after)
    assert 'Since then.' in _public(now=after)
    assert services.withdraw(held.user, held.pk)
    with pytest.raises(services.Refused, match='nothing to show again'), at(after):
        services.preview_again(held.user, rules.find(3))


@pytest.mark.parametrize('then', ['withdrawn', 'taken down', 'nothing'])
def test_a_late_copy_of_agreeing_again_changes_nothing(capsys, then):
    make_guestbook()
    signature = _signed()
    _recover(capsys)
    set_switches()
    client = _client(signature.user.profile)
    with at(ALL_OUT + WEEK * 2):
        seen = press(client, 3, 'again').context['preview']
        press(client, 3, 'agree', token=seen.token, agreed='yes')
        approve(signature.pk)
        {'withdrawn': lambda: services.withdraw(signature.user, signature.pk), 'taken down': lambda: take_down(signature.pk), 'nothing': lambda: None}[then]()
        before = Signature.objects.values().get()
        press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert Signature.objects.values().get() == before


def test_a_restricted_member_cannot_agree_again(capsys):
    from users.services.restriction_service import apply_restriction
    make_guestbook()
    signature = _signed()
    _recover(capsys)
    set_switches()
    apply_restriction(signature.user, 'all_ugc', UserFactory(is_staff=True), 'Placeholder reason')
    with at(ALL_OUT + WEEK * 2):
        assert 'currently restricted' in press(_client(signature.user.profile), 3, 'again').content.decode()


def test_what_the_lost_database_closed_is_closed_again(capsys, tmp_path):
    """By account, entry and try. The numbers of the rows start over after a restore, so they may now be somebody else's."""
    make_guestbook()
    who, kept = member(), _signed(member('Placeholder-Two'), text='Never closed.')
    for n in (3, 4, 5):
        _signed(who, n=n, text='Closed since.')
    SignatureReport.objects.create(signature=Signature.objects.get(user=who.user, position=5), reporter=kept.user, reason='spam')
    told = tmp_path / 'closed.txt'
    told.write_text(f'{who.user_id} 3 1 withdrawn\n{who.user_id} 4 1 declined\n{who.user_id} 5 1 removed\n\n{who.user_id} 6 1 withdrawn\n999999 3 1 removed\n')
    said = _recover(capsys, closed=str(told))
    assert 'after the backup was made: 3.' in said and 'again: 1.' in said
    assert 'from signing again: account 999999 on entry 3.' in said, 'its signature was made after the backup, so nothing here remembers the take-down'
    assert set(Signature.objects.filter(user=who.user).values_list('position', 'status', 'text')) == {(3, 'withdrawn', ''), (4, 'declined', ''), (5, 'removed', '')}
    assert Signature.objects.live().get() == kept and not SignatureReport.objects.exists()


@pytest.mark.parametrize('line', ['1 3 1 approved', '1 3 withdrawn', 'x 3 1 withdrawn', 'withdrawn'])
def test_a_list_that_is_not_right_changes_nothing(tmp_path, line):
    make_guestbook()
    signature = _signed()
    told = tmp_path / 'closed.txt'
    told.write_text(f'{signature.user_id} 3 1 withdrawn\n{line}\n')
    with pytest.raises(CommandError, match='Line 2'):
        call_command('recover_guestbook', closed=str(told))
    assert Signature.objects.get().is_live and GuestbookSettings.load().accepting


def test_an_entry_never_collects_answers_to_two_questions():
    """Older code lets an answered question be changed. Nobody can answer the new words, and the old ones can be put back."""
    make_guestbook()
    _signed(text='To the old words.')
    other = _client(member('Placeholder-Two'))
    with at(ALL_OUT):
        seen = press(other, 3, 'preview', text='Hello.').context['preview']
        change(3, prompt='Other words?')
        assert 'cannot be signed right now' in press(other, 3, 'preview', text='Hello.').content.decode()
        assert 'cannot be signed right now' in press(other, 3, 'agree', token=seen.token, agreed='yes').content.decode()
        assert rules.settled_question(3) == question(3)
        change(3, prompt=question(3))
        assert hand_in(other, 3).status_code == 302


# ── Accounts that go ──────────────────────────────────────────────────────────────────────────────────────────

def test_older_code_deleting_an_account_erases_it_all_the_same():
    """Older code does not know these tables. It deletes the account's row, and the database does the rest."""
    make_guestbook()
    signature, kept = _signed(), _signed(member('Placeholder-Two'), text='Somebody else.')
    user = signature.user
    SignatureReport.objects.create(signature=signature, reporter=kept.user, reason='spam')
    SignatureReport.objects.create(signature=kept, reporter=user, reason='spam', details='My own words.')
    OpenPreview.objects.create(user=user, position=4)
    with connection.cursor() as cursor:
        cursor.execute('UPDATE trophies_profile SET user_id = NULL, is_linked = false WHERE user_id = %s', [user.pk])
        cursor.execute('DELETE FROM users_customuser WHERE id = %s', [user.pk])
    assert list(Signature.objects.all()) == [kept] and not SignatureReport.objects.exists() and not OpenPreview.objects.exists()


def test_a_deletion_that_fails_undoes_everything_says_so_and_can_be_tried_again(caplog):
    make_guestbook()
    user = _signed(text='My own words.').user
    user.set_password('placeholder')
    user.save()
    client = _client(user.profile)
    with connection.cursor() as cursor:
        cursor.execute("CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'cannot erase %', OLD.text; END $$; "
                       'CREATE TRIGGER refuse BEFORE DELETE ON guestbook_signature FOR EACH ROW EXECUTE FUNCTION refuse()')

    def delete():
        return client.post(reverse('settings'), {'action': 'delete_account', 'password': 'placeholder'}, follow=True)
    page = delete()
    assert 'nothing has been deleted and your account is as it was' in page.content.decode()
    assert page.context['user'] == user, 'still signed in'
    assert Profile.objects.get(user=user).is_linked and Signature.objects.get().text == 'My own words.'
    alert = [r for r in caplog.records if 'Account deletion FAILED' in r.getMessage()]
    assert [r.levelname for r in alert] == ['ERROR'] and str(user.pk) in alert[0].getMessage() and 'My own words' not in caplog.text
    with connection.cursor() as cursor:
        cursor.execute('DROP TRIGGER refuse ON guestbook_signature')
    delete()
    assert not get_user_model().objects.filter(pk=user.pk).exists() and not Signature.objects.exists()


# ── No other page needs it ────────────────────────────────────────────────────────────────────────────────────

TABLES = ('guestbook_guestbooksettings', 'guestbook_signature', 'guestbook_signaturereport', 'guestbook_openpreview')


@pytest.mark.parametrize('switched_on', [True, False])
def test_the_rest_of_the_site_works_without_the_guestbooks_tables(owner, switched_on, caplog):  # noqa: F811
    make_guestbook(accepting=switched_on, showing=switched_on)
    who = member()
    with connection.cursor() as cursor:
        for table in TABLES:
            cursor.execute(f'ALTER TABLE {table} RENAME TO {table}_gone')
    client = _client(who)
    with at(ALL_OUT):
        for page in (client.get(chapter(3)), client.get(OPENING_URL), client.get(reverse('settings')), owner.get(reverse('settings')),
                     owner.get(reverse('admin:anniversary_anniversaryentry_changelist')), owner.get(_admin_url(AnniversaryEntry.objects.get(position=3)))):
            assert page.status_code == 200 and 'id="guestbook"' not in page.content.decode()
    _sync(who, name='Placeholder-New')
    _private(who)
    _unlink(who)
    _relink(who, who.user)
    with pytest.raises(DatabaseError), transaction.atomic():
        Signature.objects.exists()
    assert 'could not be' in caplog.text


@pytest.mark.parametrize('url', [address(3), MINE, '{report}', '{withdraw}', address(5) + '?missing'])
def test_no_guestbook_page_is_for_search_engines(url):
    """The parts htmx loads too, which have no head to say it in. The campaign's own pages stay as they were."""
    make_guestbook()
    change(5, prompt='')
    signature = _signed()
    url = url.format(report=_report_url(signature), withdraw=_withdraw_url(signature))
    client = _client(signature.user.profile)
    with at(ALL_OUT):
        for headers in ({}, {'hx-request': 'true'}):
            assert client.get(url, headers=headers)['X-Robots-Tag'] == 'noindex'
        journey = client.get(chapter(3))
    assert 'X-Robots-Tag' not in journey and 'noindex' not in journey.content.decode()
    assert re.search(r'<section id="guestbook"[^>]* data-nosnippet', journey.content.decode())


def test_the_policies_say_what_really_happens(client):
    privacy, terms = (re.sub(r'\s+', ' ', client.get(reverse(name)).content.decode()) for name in ('privacy', 'terms'))
    assert 'solely to provide trophy tracking' not in privacy and 'PSN account number with it' not in privacy
    assert 'unlinking your PSN account does not change it, hide it or remove it. Withdrawing it does.' in privacy
    assert 'any reports you sent about other signatures, are erased' in privacy and 'backups may keep erased words' in privacy
    assert 'You can withdraw them at any time.' in terms and question(3) not in privacy
