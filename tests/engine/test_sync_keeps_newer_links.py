"""The profile step of a sync reads a profile, waits for PSN, then saves. Whatever a member decided about their website or Discord
link in those seconds must still be there afterwards. Only PSN's own facts are the sync's to write.

Two rows for one PSN account are never joined here. The second one goes if it is only a name, and otherwise waits for a person.

`_saves_late` is the whole race in one order: the sync has its copy, the member acts, the sync saves. The other order, and two saves at
once, run on separate connections at the end of the file.
"""
import datetime as dt

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from fundraiser.models import Donation, Fundraiser
from gamelists.models import GameList
from notifications.models import Notification, NotificationTemplate
from tests.concurrency import start
from tests.factories import ProfileFactory, ProfileGameFactory, UserFactory
from trophies.models import APIAuditLog, Profile, ProfileBadgeStanding
from trophies.services.psn_api_service import PSN_PROFILE_FIELDS, PsnApiService
from trophies.services.verification_service import VerificationService
from users.models import CustomUser, UserRestriction

pytestmark = pytest.mark.django_db
COMMITS = pytest.mark.django_db(transaction=True, serialized_rollback=True)

ACCOUNT = '1111111111111111111'
LONG_AGO = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
LINKS = ('user_id', 'is_linked', 'discord_id', 'is_discord_verified')


@pytest.fixture(autouse=True)
def no_welcome_email(monkeypatch):
    monkeypatch.setattr('core.services.email_service.send_welcome_email', lambda profile: None)
    monkeypatch.setattr('trophies.services.discord_roles.notify_bot_role_removed', lambda *args: None)


def _answer(account=ACCOUNT, name='Hunter-One', level=250):
    """What PSN says about the account."""
    return {'profile': {'accountId': account, 'onlineId': name, 'npId': 'np', 'avatarUrls': [{'avatarUrl': 'https://x.test/a.png'}],
                        'plus': 1, 'aboutMe': 'Hello', 'languagesUsed': ['en'],
                        'trophySummary': {'level': level, 'progress': 7, 'earnedTrophies': {'bronze': 3}}}}


def _profile(**fields):
    return ProfileFactory(**{'psn_username': 'hunter-one', 'account_id': ACCOUNT, 'user': None, 'is_linked': False, **fields})


def _copy(profile):
    return Profile.objects.get(pk=profile.pk)


def _links(profile):
    return Profile.objects.values_list(*LINKS).get(pk=profile.pk)


def _saves_late(profile, act):
    held = _copy(profile)
    act(_copy(profile))
    return PsnApiService.update_profile_from_legacy(held, _answer(), True)


# ── An ordinary sync ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_link_made_during_the_sync_stays():
    profile, user = _profile(), UserFactory()
    _saves_late(profile, lambda now: VerificationService.link_profile_to_user(now, user))
    assert _links(profile) == (user.pk, True, None, False)


def test_an_unlink_made_during_the_sync_stays():
    profile = _profile(user=UserFactory(), is_linked=True)
    _saves_late(profile, VerificationService.unlink_profile_from_user)
    assert _links(profile) == (None, False, None, False)


def test_a_link_that_moved_to_another_account_during_the_sync_stays():
    profile, newer = _profile(user=UserFactory(), is_linked=True), UserFactory()

    def relink(now):
        VerificationService.unlink_profile_from_user(now)
        VerificationService.link_profile_to_user(now, newer)
    _saves_late(profile, relink)
    assert _links(profile)[:2] == (newer.pk, True)


def test_a_discord_link_made_during_the_sync_stays():
    profile = _profile()
    _saves_late(profile, lambda now: now.link_discord(42))
    assert _links(profile)[2:] == (42, True) and _copy(profile).discord_linked_at


def test_a_discord_unlink_made_during_the_sync_stays():
    profile = _profile(discord_id=42, is_discord_verified=True, discord_linked_at=timezone.now())
    _saves_late(profile, lambda now: now.unlink_discord())
    assert _links(profile)[2:] == (None, False) and _copy(profile).discord_linked_at is None


def test_nobody_is_told_their_discord_was_verified_just_after_removing_it():
    """The sync's old copy still says verified, and every save of it used to look like a new verification."""
    NotificationTemplate.objects.update_or_create(name='discord_verified', defaults={
        'notification_type': 'discord_verified', 'title_template': 'Verified', 'message_template': 'Verified', 'auto_trigger_enabled': True})
    profile = _profile(user=UserFactory(), is_linked=True, discord_id=42, is_discord_verified=True, discord_linked_at=timezone.now())
    _saves_late(profile, lambda now: now.unlink_discord())
    assert not Notification.objects.filter(recipient=profile.user).exists()
    _copy(profile).link_discord(42)
    assert Notification.objects.filter(recipient=profile.user).count() == 1


def test_an_unlink_during_the_sync_does_not_block_linking_elsewhere():
    """Both links are unique. Written back, the old one either took the member's new link away or failed the sync."""
    user = UserFactory()
    profile = _profile(user=user, is_linked=True)
    elsewhere = _profile(psn_username='hunter-two', account_id='2222222222222222222')

    def move(now):
        VerificationService.unlink_profile_from_user(now)
        VerificationService.link_profile_to_user(_copy(elsewhere), user)
    _saves_late(profile, move)
    assert _links(profile)[0] is None and _links(elsewhere)[0] == user.pk


def test_the_boards_keep_the_newer_link_too():
    """The standings hold a copy of `is_linked` that a profile save passes on."""
    profile = _profile()
    ProfileBadgeStanding.objects.create(profile=profile, is_linked=False)
    _saves_late(profile, lambda now: VerificationService.link_profile_to_user(now, UserFactory()))
    assert ProfileBadgeStanding.objects.get(profile=profile).is_linked is True


@pytest.mark.parametrize('field,old,new', [('is_linked', False, True), ('country_code', 'US', 'CA')])
def test_any_save_passes_only_what_it_wrote_on_to_the_boards(field, old, new):
    profile = _profile(**{field: old})
    ProfileBadgeStanding.objects.create(profile=profile, **{field: old})
    held = _copy(profile)
    now = _copy(profile)
    setattr(now, field, new)
    now.save(update_fields=[field])
    held.set_history_public_flag(True)
    assert getattr(ProfileBadgeStanding.objects.get(), field) == new
    held.save()
    assert getattr(ProfileBadgeStanding.objects.get(), field) == old, 'a save of everything still passes everything on'


def test_a_sync_still_saves_everything_psn_says():
    profile = _profile(user=UserFactory(), is_linked=True, psn_username='old-name', psn_history_public=False)
    before = timezone.now()
    saved = PsnApiService.update_profile_from_legacy(_copy(profile), _answer(), True)
    now = _copy(profile)
    assert saved.pk == profile.pk
    assert (now.psn_username, now.display_psn_username, now.account_id, now.np_id, now.avatar_url, now.is_plus, now.about_me,
            now.languages_used, now.trophy_level, now.progress, now.earned_trophy_summary, now.psn_history_public) == (
        'hunter-one', 'Hunter-One', ACCOUNT, 'np', 'https://x.test/a.png', True, 'Hello', ['en'], 250, 7, {'bronze': 3}, True)
    assert now.last_synced >= before and _links(profile)[:2] == (profile.user_id, True)


# ── Two rows for one PSN account ──────────────────────────────────────────────────────────────────────────────

def _pair(duplicate=None, kept=None):
    """The member renamed on PSN and the new name was looked up here, which made a second row nobody has synced."""
    return (_profile(psn_username='hunter-one', account_id=None, last_synced=LONG_AGO, **duplicate or {}),
            _profile(psn_username='old-name', **kept or {}))


def _sync_of(duplicate, held=None):
    """What the worker does with a duplicate: the profile step, then the cleanup of the row it did not go on with. True if that is gone."""
    saved = PsnApiService.update_profile_from_legacy(held or _copy(duplicate), _answer(), True)
    assert saved.pk != duplicate.pk, 'the sync goes on with the row that has the account'
    return PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk)


def _row(profile, *but):
    return {name: value for name, value in Profile.objects.filter(pk=profile.pk).values().get().items() if name not in but}


@COMMITS
def test_a_duplicate_that_is_only_a_name_is_still_cleaned_up():
    """With what a lookup leaves on a row before any game is loaded, a code somebody asked for included. Nothing is ever checked against that code:
    the About Me it should be in is saved on the other row."""
    owner = UserFactory()
    duplicate, kept = _pair({'verification_code': 'A3F2B1', 'verification_expires_at': timezone.now(), 'sync_status': 'syncing', 'country_code': 'CA'},
                            {'user': owner, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True})
    call = APIAuditLog.objects.create(profile=duplicate, endpoint='get_profile_legacy', status_code=200, response_time=1)
    assert _sync_of(duplicate) is True
    assert list(Profile.objects.all()) == [kept] and _links(kept) == (owner.pk, True, 42, True)
    call.refresh_from_db()
    assert call.profile_id is None
    _saves_late(kept, lambda now: None)
    assert _copy(kept).psn_username == 'hunter-one', 'and the next sync gives the kept row its new name'


HOLDS = {
    'a website link': lambda p: VerificationService.link_profile_to_user(p, UserFactory()),
    'a Discord link': lambda p: p.link_discord(42),
    'a link, Discord and Premium': lambda p: (VerificationService.link_profile_to_user(p, UserFactory()), p.link_discord(42), p.update_profile_premium(True)),
    'Premium alone': lambda p: p.update_profile_premium(True),
    'a role': lambda p: Profile.objects.filter(pk=p.pk).update(roadmap_role='writer'),
    'a setting': lambda p: Profile.objects.filter(pk=p.pk).update(hide_zeros=True),
    'a PSN account of its own': lambda p: Profile.objects.filter(pk=p.pk).update(account_id='3333333333333333333'),
    'a private list': lambda p: GameList.objects.create(owner=p, name='Placeholder'),
    'a played game': lambda p: ProfileGameFactory(profile=p),
    'a restriction': lambda p: UserRestriction.objects.create(profile=p, scope='all_ugc', reason='Placeholder'),
    'a donation': lambda p: Donation.objects.create(profile=p, fundraiser=Fundraiser.objects.create(
        name='Placeholder', slug='placeholder', start_date=timezone.now()), amount=5, provider='stripe'),
}


@COMMITS
@pytest.mark.parametrize('what', HOLDS)
def test_any_other_duplicate_is_left_just_as_it_is(what, caplog):
    """Both rows, all they hold, and whoever they belong to. The one thing that moves is when it was last looked at."""
    owner = UserFactory()
    duplicate, kept = _pair(kept={'user': owner, 'is_linked': True} if 'link' not in what else None)
    HOLDS[what](_copy(duplicate))
    was, kept_was = _row(duplicate, 'last_synced'), _row(kept, *PSN_PROFILE_FIELDS)
    held = [(r.related_model, r.field.name) for r in Profile._meta.related_objects if r.related_model._base_manager.filter(**{r.field.name: duplicate}).exists()]
    Notification.objects.all().delete()
    caplog.clear()
    before = timezone.now()
    assert _sync_of(duplicate) is False
    assert _row(duplicate, 'last_synced') == was and _row(kept, *PSN_PROFILE_FIELDS) == kept_was
    assert all(model._base_manager.filter(**{field: duplicate}).exists() and not model._base_manager.filter(**{field: kept}).exists() for model, field in held)
    assert not Notification.objects.exists(), 'nothing was verified'
    assert _copy(kept).trophy_level == 250, 'what PSN said is saved on the row that has the account'
    assert before <= _copy(duplicate).last_synced, 'or every run of the scheduler would queue it again'
    left = [r.getMessage() for r in caplog.records if 'Manual review required' in r.getMessage()]
    assert len(left) == 1 and f'Profile {duplicate.pk} ' in left[0]
    assert not any(said in caplog.text for said in ('hunter-one', 'old-name', ACCOUNT, '333333', 'example.com', 'Deleted', 'Moved', 'merged'))


@COMMITS
@pytest.mark.parametrize('minutes, stamped', [(30, False), (-30, True)], ids=['a live code', 'an old code'])
def test_a_member_waiting_for_a_verification_is_not_told_that_it_was_checked(minutes, stamped):
    """The verify pages take a newer `last_synced` to mean that this row's About Me was read. It never is, on a duplicate."""
    duplicate, _ = _pair({'discord_id': 42, 'verification_code': 'A3F2B1', 'verification_expires_at': timezone.now() + dt.timedelta(minutes=minutes)})
    assert _sync_of(duplicate) is False
    assert (_copy(duplicate).last_synced > LONG_AGO) is stamped


@COMMITS
def test_two_owners_both_keep_their_row():
    first, second = UserFactory(), UserFactory()
    duplicate, kept = _pair({'user': first, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True},
                            {'user': second, 'is_linked': True, 'discord_id': 43, 'is_discord_verified': True})
    assert _sync_of(duplicate) is False and _sync_of(duplicate) is False, 'however often it is synced'
    assert _links(duplicate) == (first.pk, True, 42, True) and _links(kept) == (second.pk, True, 43, True)


@COMMITS
def test_a_member_told_nothing_about_discord_when_their_link_is_on_the_duplicate():
    NotificationTemplate.objects.update_or_create(name='discord_verified', defaults={
        'notification_type': 'discord_verified', 'title_template': 'Verified', 'message_template': 'Verified', 'auto_trigger_enabled': True})
    duplicate, kept = _pair({'discord_id': 42, 'is_discord_verified': True}, {'user': UserFactory(), 'is_linked': True})
    _sync_of(duplicate)
    assert not Notification.objects.exists() and _links(kept)[2:] == (None, False)


@COMMITS
@pytest.mark.parametrize('change', [lambda kept: kept.delete(), lambda kept: Profile.objects.filter(pk=kept.pk).update(account_id=None),
                                    lambda kept: Profile.objects.filter(pk=kept.pk).update(display_psn_username='Somebody-Else')],
                         ids=['gone', 'without an account', 'renamed'])
def test_an_empty_duplicate_stays_when_the_other_row_is_no_longer_the_one(change):
    duplicate, kept = _pair()
    saved = PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    change(_copy(saved))
    assert PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk) is False and Profile.objects.filter(pk=duplicate.pk).exists()


@COMMITS
def test_the_save_that_is_tried_again_keeps_a_newer_link(monkeypatch):
    """The duplicate still has the new name, so the first save fails and a second one leaves the name out."""
    duplicate, kept = _pair()
    user, save, tries = UserFactory(), Profile.save, []

    def acts_first(self, *args, **kwargs):
        if 'about_me' in kwargs['update_fields'] and not tries:
            tries.append(1)
            VerificationService.link_profile_to_user(_copy(kept), user)
        return save(self, *args, **kwargs)
    monkeypatch.setattr(Profile, 'save', acts_first)
    PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    now = _copy(kept)
    assert tries and _links(kept)[:2] == (user.pk, True)
    assert (now.psn_username, now.display_psn_username, now.trophy_level) == ('old-name', 'Hunter-One', 250)


@COMMITS
def test_a_deletion_that_fails_changes_nothing_and_does_not_fail_the_sync(monkeypatch, caplog):
    duplicate, kept = _pair()

    def fails(self, *args, **kwargs):
        raise DatabaseError('Key (psn_username)=(hunter-one)')
    monkeypatch.setattr(Profile, 'delete', fails)
    was = _row(duplicate)
    assert _sync_of(duplicate) is False and _row(duplicate) == was
    assert 'was not deleted and nothing changed (DatabaseError)' in caplog.text and 'hunter-one' not in caplog.text


# ── At the same moment, on separate connections ───────────────────────────────────────────────────────────────

def _first_then(first, second):
    """`first` has written and not yet committed when `second` arrives and has to wait for it."""
    with transaction.atomic():
        done = first()
        behind = start(second, 'second')
        behind.wait_until_blocked()
    return done, behind.finish()


def _unlink(profile):
    VerificationService.unlink_profile_from_user(profile)
    profile.unlink_discord()


def _reassign(profile, newer):
    with transaction.atomic():
        VerificationService.unlink_profile_from_user(profile)
        VerificationService.link_profile_to_user(profile, newer)


def _leave(user):
    """As the Settings page deletes an account."""
    with transaction.atomic():
        _copy(user.profile).unlink_user()
        CustomUser.objects.get(pk=user.pk).delete()


#: What a member does, and what the row's links must say after it: whoever came first.
DECISIONS = {
    'link': (False, lambda p, newer: VerificationService.link_profile_to_user(_copy(p), newer), lambda newer: (newer.pk, True)),
    'unlink': (True, lambda p, newer: _unlink(_copy(p)), lambda newer: (None, False)),
    'reassign': (True, lambda p, newer: _reassign(_copy(p), newer), lambda newer: (newer.pk, True)),
    'delete the account': (True, lambda p, newer: _leave(p.user), lambda newer: (None, False)),
}


@COMMITS
@pytest.mark.parametrize('sync_first', [True, False], ids=['sync first', 'member first'])
@pytest.mark.parametrize('decision', DECISIONS)
def test_a_sync_and_a_member_at_once_both_count(decision, sync_first):
    linked, act, after = DECISIONS[decision]
    profile, newer = _profile(**({'user': UserFactory(), 'is_linked': True} if linked else {})), UserFactory()
    held = _copy(profile)
    steps = [lambda: PsnApiService.update_profile_from_legacy(held, _answer(), True) and None, lambda: act(profile, newer)]
    _first_then(*(steps if sync_first else reversed(steps)))
    assert _links(profile)[:2] == after(newer) and _copy(profile).trophy_level == 250


@COMMITS
@pytest.mark.parametrize('cleanup_first', [True, False], ids=['cleanup first', 'member first'])
@pytest.mark.parametrize('decision', [d for d in DECISIONS if d != 'link'])
def test_the_cleanup_and_a_member_with_a_linked_duplicate_at_once(decision, cleanup_first):
    """Cleanup first: it leaves the linked row, and the member's change then counts. Member first: it judges the row as they left it."""
    _, act, after = DECISIONS[decision]
    duplicate, kept = _pair({'user': UserFactory(), 'is_linked': True})
    newer, saved = UserFactory(), PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    steps = [lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk), lambda: act(duplicate, newer)]
    done = _first_then(*(steps if cleanup_first else reversed(steps)))[not cleanup_first]
    assert _links(kept)[:2] == (None, False), 'the other row never gets any of it'
    if cleanup_first or decision == 'reassign':
        assert done is False and _links(duplicate)[:2] == after(newer)
    else:
        assert done is True and not Profile.objects.filter(pk=duplicate.pk).exists(), 'nothing was left on it'


@COMMITS
def test_a_duplicate_linked_at_the_last_moment_stays():
    (duplicate, _), user = _pair(), UserFactory()
    saved = PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    assert _first_then(lambda: VerificationService.link_profile_to_user(_copy(duplicate), user),
                       lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk))[1] is False
    assert _links(duplicate)[:2] == (user.pk, True)


@COMMITS
def test_a_duplicate_that_gets_a_psn_account_at_the_last_moment_stays():
    duplicate, _ = _pair()
    saved = PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    assert _first_then(lambda: Profile.objects.filter(pk=duplicate.pk).update(account_id='3333333333333333333'),
                       lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk))[1] is False
    assert _copy(duplicate).account_id == '3333333333333333333'


@COMMITS
@pytest.mark.parametrize('late', [lambda row: VerificationService.link_profile_to_user(row, UserFactory()),
                                  lambda row: GameList.objects.create(owner=row, name='Placeholder'),
                                  lambda row: UserRestriction.objects.create(profile=row, scope='all_ugc', reason='Placeholder')],
                         ids=['link', 'list', 'restriction'])
def test_what_arrives_while_an_empty_duplicate_goes_is_refused_and_not_lost_quietly(late):
    duplicate, _ = _pair()
    saved = PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    row = _copy(duplicate)
    with pytest.raises(DatabaseError):
        _first_then(lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk), lambda: late(row))
    assert not GameList.objects.exists() and not UserRestriction.objects.exists()


@COMMITS
def test_a_list_still_being_saved_as_an_empty_duplicate_goes_is_refused_too():
    """The database only ties the list to the row as it commits, so the cleanup cannot see it yet. The member gets an error, not a list that vanishes."""
    duplicate, _ = _pair()
    saved = PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    with pytest.raises(IntegrityError), transaction.atomic():
        GameList.objects.create(owner=duplicate, name='Placeholder')
        assert start(lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, saved.pk), 'cleanup').finish() is True
    assert not GameList.objects.exists()


@COMMITS
def test_records_of_the_kept_row_are_saved_while_its_duplicate_goes():
    duplicate, kept = _pair()
    PsnApiService.update_profile_from_legacy(_copy(duplicate), _answer(), True)
    with transaction.atomic():
        assert PsnApiService.delete_duplicate_profile(duplicate.pk, kept.pk) is True
        start(lambda: GameList.objects.create(owner=kept, name='Placeholder'), 'list').finish()
    assert GameList.objects.get().owner_id == kept.pk


# ── What it costs ─────────────────────────────────────────────────────────────────────────────────────────────

def test_an_ordinary_sync_costs_no_more_than_it_did(django_assert_num_queries):
    """Two looks by the signals and one write, as before. No lock and no transaction of its own."""
    held = _copy(_profile())
    with django_assert_num_queries(3) as seen:
        PsnApiService.update_profile_from_legacy(held, _answer(), True)
    assert not any('FOR UPDATE' in q['sql'] for q in seen.captured_queries)


@COMMITS
def test_leaving_a_duplicate_costs_one_look_at_everything(django_assert_num_queries):
    """The transaction, the row, one question to every table that points at a profile, and the time it was looked at."""
    duplicate, kept = _pair({'user': UserFactory(), 'is_linked': True})
    with django_assert_num_queries(5) as seen:
        PsnApiService.delete_duplicate_profile(duplicate.pk, kept.pk)
    asked = max((q['sql'] for q in seen.captured_queries), key=len)
    with connection.cursor() as cursor:
        cursor.execute("SELECT DISTINCT conrelid::regclass::text FROM pg_constraint WHERE contype = 'f' AND confrelid = 'trophies_profile'::regclass")
        tables = {table for table, in cursor.fetchall()}
    missed = {table for table in tables if f'FROM "{table}"' not in asked}
    assert len(tables) > 50 and missed == {APIAuditLog._meta.db_table}, 'the database says what points at a profile'
