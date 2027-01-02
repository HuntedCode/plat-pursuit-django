"""The profile step of a sync reads a profile, waits for PSN, then saves. Whatever a member decided about their website or Discord
link in those seconds must still be there afterwards. Only PSN's own facts are the sync's to write.

`_saves_late` is the whole race in one order: the sync has its copy, the member acts, the sync saves. The other order, and two saves at
once, run on separate connections at the end of the file.
"""
import pytest
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from gamelists.models import GameList
from notifications.models import Notification, NotificationTemplate
from tests.concurrency import start
from tests.factories import ProfileFactory, UserFactory
from trophies.models import Profile, ProfileBadgeStanding
from trophies.services.psn_api_service import PsnApiService
from trophies.services.verification_service import VerificationService
from users.models import CustomUser

pytestmark = pytest.mark.django_db
COMMITS = pytest.mark.django_db(transaction=True, serialized_rollback=True)

ACCOUNT = '1111111111111111111'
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
    return (_profile(psn_username='hunter-one', account_id=None, **duplicate or {}), _profile(psn_username='old-name', **kept or {}))


def _merge(duplicate):
    return PsnApiService.update_profile_from_legacy(duplicate, _answer(), True)


@COMMITS
def test_the_duplicates_links_move_to_the_row_that_is_kept():
    user, linked = UserFactory(), timezone.now()
    duplicate, kept = _pair({'user': user, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True, 'discord_linked_at': linked})
    ProfileBadgeStanding.objects.create(profile=kept, is_linked=False)
    saved = _merge(_copy(duplicate))
    assert saved.pk == kept.pk and _links(kept) == (user.pk, True, 42, True) and _copy(kept).discord_linked_at == linked
    assert _links(duplicate) == (None, False, None, False) and _copy(duplicate).discord_linked_at is None
    assert ProfileBadgeStanding.objects.get().is_linked is True, 'the boards follow'
    assert PsnApiService.delete_duplicate_profile(duplicate.pk, kept.pk) and not Profile.objects.filter(pk=duplicate.pk).exists()


@COMMITS
def test_a_duplicate_without_links_changes_nothing_about_the_kept_rows():
    """Also the save that is tried again without the name, which the duplicate still has."""
    user = UserFactory()
    duplicate, kept = _pair(kept={'user': user, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True})
    _merge(_copy(duplicate))
    now = _copy(kept)
    assert _links(kept) == (user.pk, True, 42, True)
    assert (now.psn_username, now.display_psn_username, now.trophy_level) == ('old-name', 'Hunter-One', 250)


@COMMITS
def test_the_save_that_is_tried_again_keeps_a_newer_link(monkeypatch):
    duplicate, kept = _pair()
    user, save, tries = UserFactory(), Profile.save, []

    def acts_first(self, *args, **kwargs):
        if 'about_me' in kwargs['update_fields'] and not tries:
            tries.append(1)
            VerificationService.link_profile_to_user(_copy(kept), user)
        return save(self, *args, **kwargs)
    monkeypatch.setattr(Profile, 'save', acts_first)
    _merge(_copy(duplicate))
    assert tries and _links(kept)[:2] == (user.pk, True)


@COMMITS
def test_only_what_the_duplicate_still_has_is_moved():
    user = UserFactory()
    duplicate, kept = _pair({'user': user, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True})
    held = _copy(duplicate)
    VerificationService.unlink_profile_from_user(_copy(duplicate))
    _copy(duplicate).unlink_discord()
    _merge(held)
    assert _links(kept) == (None, False, None, False), 'a removed link does not come back'


@COMMITS
def test_when_both_rows_are_linked_both_stay_and_the_duplicate_is_not_deleted(caplog):
    first, second = UserFactory(), UserFactory()
    duplicate, kept = _pair({'user': first, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True},
                            {'user': second, 'is_linked': True, 'discord_id': 43, 'is_discord_verified': True})
    _merge(_copy(duplicate))
    assert _links(duplicate) == (first.pk, True, 42, True) and _links(kept) == (second.pk, True, 43, True)
    assert caplog.text.count('Manual review required') == 2
    assert PsnApiService.delete_duplicate_profile(duplicate.pk, kept.pk) is False and Profile.objects.filter(pk=duplicate.pk).exists()


@COMMITS
def test_one_link_can_move_while_the_other_stays():
    first, second = UserFactory(), UserFactory()
    duplicate, kept = _pair({'user': first, 'is_linked': True, 'discord_id': 42, 'is_discord_verified': True}, {'user': second, 'is_linked': True})
    _merge(_copy(duplicate))
    assert _links(duplicate) == (first.pk, True, None, False) and _links(kept) == (second.pk, True, 42, True)


@COMMITS
def test_nothing_moves_from_a_row_with_a_psn_account_of_its_own():
    """A PSN ID can pass to somebody else. Their profile must not go to whoever had the name before."""
    user = UserFactory()
    duplicate, kept = _pair({'user': user, 'is_linked': True})
    held = _copy(duplicate)
    Profile.objects.filter(pk=duplicate.pk).update(account_id='3333333333333333333')
    _merge(held)
    assert _links(duplicate)[0] == user.pk and _links(kept) == (None, False, None, False)


def test_a_duplicate_is_deleted_only_when_nothing_is_left_on_it():
    """Only links move. Deleting the row would take the member's lists, challenges and the rest with it."""
    (empty, kept), others = _pair(), [_profile(psn_username=f'other-{number}', account_id=None) for number in range(2)]
    GameList.objects.create(owner=others[0], name='Placeholder')
    Profile.objects.filter(pk=others[1].pk).update(account_id='3333333333333333333')
    assert [PsnApiService.delete_duplicate_profile(row.pk, kept.pk) for row in (empty, *others)] == [True, False, False]
    assert set(Profile.objects.values_list('pk', flat=True)) == {kept.pk, *(row.pk for row in others)}


@COMMITS
def test_a_move_that_fails_moves_nothing(monkeypatch):
    user, save = UserFactory(), Profile.save
    duplicate, kept = _pair({'user': user, 'is_linked': True})

    def fails(self, *args, **kwargs):
        if self.pk == kept.pk and 'user_id' in kwargs['update_fields']:
            raise DatabaseError('placeholder')
        return save(self, *args, **kwargs)
    monkeypatch.setattr(Profile, 'save', fails)
    with pytest.raises(DatabaseError):
        _merge(_copy(duplicate))
    assert _links(duplicate)[:2] == (user.pk, True) and _links(kept)[0] is None


# ── At the same moment, on separate connections ───────────────────────────────────────────────────────────────

def _first_then(first, second):
    """`first` has written and not yet committed when `second` arrives and has to wait for it."""
    with transaction.atomic():
        first()
        behind = start(second, 'second')
        behind.wait_until_blocked()
    return behind.finish()


@COMMITS
@pytest.mark.parametrize('sync_first', [True, False])
def test_a_sync_and_a_link_at_once_both_count(sync_first):
    profile, user = _profile(), UserFactory()
    held, linking = _copy(profile), _copy(profile)
    steps = [lambda: PsnApiService.update_profile_from_legacy(held, _answer(), True),
             lambda: VerificationService.link_profile_to_user(linking, user)]
    _first_then(*(steps if sync_first else reversed(steps)))
    assert _links(profile)[:2] == (user.pk, True) and _copy(profile).trophy_level == 250


@COMMITS
@pytest.mark.parametrize('sync_first', [True, False])
def test_a_sync_and_an_unlink_at_once_both_count(sync_first):
    profile = _profile(user=UserFactory(), is_linked=True, discord_id=42, is_discord_verified=True)
    held, unlinking = _copy(profile), _copy(profile)

    def unlink():
        VerificationService.unlink_profile_from_user(unlinking)
        unlinking.unlink_discord()
    steps = [lambda: PsnApiService.update_profile_from_legacy(held, _answer(), True), unlink]
    _first_then(*(steps if sync_first else reversed(steps)))
    assert _links(profile) == (None, False, None, False) and _copy(profile).trophy_level == 250


@COMMITS
def test_a_move_waiting_behind_an_unlink_moves_nothing():
    duplicate, kept = _pair({'user': UserFactory(), 'is_linked': True})
    _first_then(lambda: VerificationService.unlink_profile_from_user(_copy(duplicate)),
                lambda: PsnApiService._move_links(duplicate.pk, kept.pk))
    assert _links(duplicate)[0] is None and _links(kept)[0] is None


@COMMITS
def test_a_move_waiting_behind_a_link_to_the_kept_row_leaves_it():
    first, second = UserFactory(), UserFactory()
    duplicate, kept = _pair({'user': first, 'is_linked': True})
    _first_then(lambda: VerificationService.link_profile_to_user(_copy(kept), second),
                lambda: PsnApiService._move_links(duplicate.pk, kept.pk))
    assert _links(duplicate)[0] == first.pk and _links(kept)[0] == second.pk


@COMMITS
def test_an_account_deleted_just_as_its_link_moves_is_kept_whole_and_can_be_deleted_after():
    user = UserFactory()
    duplicate, kept = _pair({'user': user, 'is_linked': True})
    with pytest.raises(IntegrityError):
        _first_then(lambda: PsnApiService._move_links(duplicate.pk, kept.pk), CustomUser.objects.get(pk=user.pk).delete)
    assert _links(kept)[:2] == (user.pk, True)
    CustomUser.objects.get(pk=user.pk).delete()
    assert _links(kept)[0] is None


@COMMITS
def test_a_duplicate_linked_at_the_last_moment_is_not_deleted():
    duplicate, kept = _pair()
    user = UserFactory()
    assert _first_then(lambda: VerificationService.link_profile_to_user(_copy(duplicate), user),
                       lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, kept.pk)) is False
    assert _links(duplicate)[0] == user.pk


@COMMITS
def test_a_link_to_a_duplicate_that_is_being_deleted_is_refused_and_not_lost_quietly():
    duplicate, kept = _pair()
    late = _copy(duplicate)
    with pytest.raises(DatabaseError):
        _first_then(lambda: PsnApiService.delete_duplicate_profile(duplicate.pk, kept.pk),
                    lambda: VerificationService.link_profile_to_user(late, UserFactory()))


def test_an_ordinary_sync_costs_no_more_than_it_did(django_assert_num_queries):
    """Two looks by the signals and one write, as before. No lock and no transaction of its own."""
    held = _copy(_profile())
    with django_assert_num_queries(3) as seen:
        PsnApiService.update_profile_from_legacy(held, _answer(), True)
    assert not any('FOR UPDATE' in q['sql'] for q in seen.captured_queries)
