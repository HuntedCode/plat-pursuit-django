import logging
import re
import time
from datetime import timedelta
from django.utils import timezone
from django.db import transaction, IntegrityError, OperationalError
from tenacity import retry, stop_after_attempt, wait_fixed, retry_if_exception_type
from collections import defaultdict
from django.db.models import CASCADE, Count, Max, Min, Q
from trophies.services.psn_metadata_service import capture_title_stats_observation
from trophies.models import Profile, Game, ProfileGame, ProfileTrophyGroup, Trophy, EarnedTrophy, Concept, TrophyGroup
from psnawp_api.models.title_stats import TitleStats
from psnawp_api.models.trophies import TrophyTitle, TrophyGroupSummary
from trophies.discord_utils.discord_notifications import PLATINUM_NEWS_WINDOW, queue_platinum_announcement
from trophies.util_modules.cache import redis_client
from trophies.util_modules.curated_groups import BASE_GROUP

logger = logging.getLogger("psn_api")


# CJK-character regex used to prevent title regressions: once a Concept's
# unified_title is Latin (either natively or promoted via IGDB rename), we
# don't let a later PSN sync clobber it back to a CJK form. Mirrors the
# pattern in IGDBService but kept local to avoid an import cycle.
_CJK_PATTERN = re.compile(
    '['
    '\u3040-\u309F\u30A0-\u30FF\u3400-\u4DBF\u4E00-\u9FFF'
    '\uAC00-\uD7AF\u1100-\u11FF\u3130-\u318F\uFF00-\uFFEF'
    ']'
)


# needs_list_refetch's per-game cooldown: one re-fetch a day for a list that stays short.
LIST_REFETCH_KEY_PREFIX = 'list_refetch:'
LIST_REFETCH_COOLDOWN_SECONDS = 24 * 60 * 60


def psn_trophy_total(counts) -> int:
    """Total trophies in one of PSN's per-tier count objects (earned_trophies/defined_trophies).

    Takes psnawp's attribute-style TrophySet, which is what the `trophy_titles` walk yields. Not
    every psnawp endpoint wraps these counts the same way, so pass it a TrophySet, not a raw dict.
    """
    return counts.bronze + counts.silver + counts.gold + counts.platinum


# What the profile step of a sync may write: PSN's own facts. NEVER the website or Discord link. The sync holds its copy of the
# profile while it waits for PSN, so the link in that copy may be older than what the member has done since.
PSN_PROFILE_FIELDS = (
    'psn_username', 'display_psn_username', 'account_id', 'np_id', 'avatar_url', 'is_plus', 'about_me', 'languages_used',
    'trophy_level', 'progress', 'earned_trophy_summary', 'psn_history_public', 'last_synced',
)


class PsnApiService:
    """Service class for PSN API data processing and model updates."""

    @classmethod
    def update_profile_from_legacy(cls, profile: Profile, legacy: dict, is_public: bool) -> Profile:
        """Update Profile model from PSN legacy profile data."""
        account_id = legacy["profile"].get("accountId")
        new_psn_username = legacy["profile"].get("onlineId").lower()

        duplicate = None
        # Check if another profile already has this account_id (duplicate detection)
        if account_id and profile.account_id != account_id:
            existing_profile = Profile.objects.filter(account_id=account_id).exclude(id=profile.id).first()

            if existing_profile:
                # A duplicate exists - automatically merge into the existing profile
                logger.warning(
                    f"Duplicate account_id detected: Profile {profile.id} ({profile.psn_username}) "
                    f"has same account_id {account_id} as Profile {existing_profile.id} ({existing_profile.psn_username}). "
                    f"Auto-merging: updating existing profile to new username '{new_psn_username}' and deleting duplicate."
                )

                # Update the existing profile with new data and continue sync on it
                duplicate, profile = profile, existing_profile
                logger.info(f"Switched to existing profile {profile.id} for sync continuation")

        # Update profile data from PSN
        profile.psn_username = new_psn_username
        profile.display_psn_username = legacy["profile"].get("onlineId")
        profile.account_id = account_id
        profile.np_id = legacy["profile"].get("npId")
        profile.avatar_url = (
            legacy["profile"]["avatarUrls"][0]["avatarUrl"]
            if legacy["profile"]["avatarUrls"]
            else None
        )
        profile.is_plus = legacy["profile"].get("plus", 0) == 1
        profile.about_me = legacy["profile"].get("aboutMe", "")
        profile.languages_used = legacy["profile"].get("languagesUsed", [])

        if is_public:
            profile.trophy_level = legacy["profile"]["trophySummary"].get("level", 0)
            profile.progress = legacy["profile"]["trophySummary"].get("progress", 0)
            profile.earned_trophy_summary = legacy["profile"]["trophySummary"][
                "earnedTrophies"
            ]

        profile.psn_history_public = is_public
        profile.last_synced = timezone.now()

        try:
            profile.save(update_fields=PSN_PROFILE_FIELDS)
        except IntegrityError as e:
            error_msg = str(e).lower()
            if 'account_id' in error_msg:
                # Race condition - another sync just saved the same account_id
                logger.error(f"Race condition on account_id {account_id} for profile {profile.id}")
                profile.set_sync_status('error')
                raise ValueError(f"Race condition: account_id {account_id} already exists")
            elif 'psn_username' in error_msg:
                # The username we're trying to update to already exists as another profile
                # This means we successfully merged into existing but the old duplicate still exists
                logger.warning(f"Username {new_psn_username} already exists - this is expected during merge cleanup")
                # Just re-save without updating psn_username since it's already correct on existing profile
                profile.save(update_fields=[field for field in PSN_PROFILE_FIELDS if field != 'psn_username'])
            else:
                raise

        if duplicate is not None:
            cls._move_links(duplicate.id, profile.id)
        return profile

    @staticmethod
    @transaction.atomic
    def _move_links(duplicate_id: int, kept_id: int) -> None:
        """Move the website and Discord link from a duplicate row to the kept row of the same PSN account, as both are NOW.

        Each link moves only if the kept row has none. If both have one, both stay: `delete_duplicate_profile` then refuses, and a
        person decides. Nor does anything move from a row that has a PSN account of its own, since that is somebody else's row.

        Both links are unique, so they leave the duplicate before they reach the kept row. Both rows are held for this short
        transaction alone, lowest id first, and no network call happens inside it.
        """
        rows = {row.id: row for row in Profile.objects.select_for_update().filter(id__in=[duplicate_id, kept_id]).order_by('id')}
        if len(rows) < 2:
            return
        duplicate, kept = rows[duplicate_id], rows[kept_id]
        if duplicate.account_id:
            logger.warning(f"Profile {duplicate_id} has a PSN account of its own. Its links stay. Manual review required.")
            return

        moving, emptied = {}, {}
        if duplicate.user_id and kept.user_id:
            logger.warning(f"Profiles {duplicate_id} and {kept_id} are both linked to a website account. Manual review required.")
        elif duplicate.user_id:
            moving |= {'user_id': duplicate.user_id, 'is_linked': duplicate.is_linked}
            emptied |= {'user_id': None, 'is_linked': False}
        if duplicate.discord_id and kept.discord_id:
            logger.warning(f"Profiles {duplicate_id} and {kept_id} are both linked to Discord. Manual review required.")
        elif duplicate.discord_id:
            moving |= {'discord_id': duplicate.discord_id, 'discord_linked_at': duplicate.discord_linked_at,
                       'is_discord_verified': duplicate.is_discord_verified}
            emptied |= {'discord_id': None, 'discord_linked_at': None, 'is_discord_verified': False}
        if not moving:
            return
        for row, values in ((duplicate, emptied), (kept, moving)):
            for name, value in values.items():
                setattr(row, name, value)
            row.save(update_fields=list(values))
        logger.info(f"Moved {', '.join(sorted(moving))} from duplicate profile {duplicate_id} to profile {kept_id}")

    @classmethod
    def delete_duplicate_profile(cls, duplicate_profile_id: int, merged_into_profile_id: int):
        """
        Safely delete a duplicate profile after it has been merged into another profile.

        This should only be called after all data has been transferred to the target profile.
        """
        try:
            # Held while it is looked at, or a link made between the look and the deletion would go with it.
            with transaction.atomic():
                duplicate = Profile.objects.select_for_update().get(id=duplicate_profile_id)

                # Safety check: ensure this profile doesn't have a user or Discord link that wasn't transferred
                if duplicate.user_id:
                    logger.warning(
                        f"Duplicate profile {duplicate_profile_id} still has user {duplicate.user_id} linked. "
                        f"Not deleting to prevent data loss. Manual review required."
                    )
                    return False

                if duplicate.discord_id:
                    logger.warning(
                        f"Duplicate profile {duplicate_profile_id} still has Discord ID {duplicate.discord_id}. "
                        f"Not deleting to prevent data loss. Manual review required."
                    )
                    return False

                if duplicate.account_id:
                    logger.warning(f"Profile {duplicate_profile_id} has a PSN account of its own. Not deleting. Manual review required.")
                    return False

                # Anything the deletion would take along (trophies, lists, challenges, comments...) is somebody's. None of it is moved.
                kept_for = [
                    relation.related_model._meta.label for relation in Profile._meta.related_objects
                    if relation.on_delete is CASCADE
                    and relation.related_model._base_manager.filter(**{relation.field.name: duplicate}).exists()
                ]
                if kept_for:
                    logger.warning(
                        f"Duplicate profile {duplicate_profile_id} still has {', '.join(kept_for)}. "
                        f"Not deleting to prevent data loss. Manual review required."
                    )
                    return False

                # Safe to delete: nothing hangs on it
                username = duplicate.psn_username
                duplicate.delete()
                logger.info(
                    f"Successfully deleted duplicate profile {duplicate_profile_id} ({username}) "
                    f"which was merged into profile {merged_into_profile_id}"
                )
                return True

        except Profile.DoesNotExist:
            logger.info(f"Duplicate profile {duplicate_profile_id} already deleted")
            return True
        except Exception as e:
            logger.error(f"Error deleting duplicate profile {duplicate_profile_id}: {e}")
            return False

    @classmethod
    def update_profile_region(cls, profile: Profile, region_data) -> Profile:
        """Update profile with region data from PSN."""
        profile.country = region_data.name if region_data.name else ''
        profile.country_code = region_data.alpha_2 if region_data.alpha_2 else ''
        profile.flag = region_data.flag if region_data.flag else ''
        profile.save(update_fields=['country', 'country_code', 'flag'])
        return profile

    @classmethod
    @retry(stop=stop_after_attempt(3), wait=wait_fixed(1), retry=retry_if_exception_type(OperationalError), reraise=True)
    def create_or_update_game(cls, trophy_title: TrophyTitle):
        """Create or update Game model from PSN trophy title data.

        The defaults dict only contains fields derived from the TrophyTitle payload.
        Any other Game field (flags, counters, status fields) should rely on its
        model-level default. Do NOT hardcode values here just to mirror model defaults,
        the list will rot every time a new field is added to Game.
        """
        psn_defined = {
            "bronze": trophy_title.defined_trophies.bronze,
            "silver": trophy_title.defined_trophies.silver,
            "gold": trophy_title.defined_trophies.gold,
            "platinum": trophy_title.defined_trophies.platinum,
        }
        game, created = Game.objects.get_or_create(
            np_communication_id=trophy_title.np_communication_id.strip(),
            defaults={
                "np_service_name": trophy_title.np_service_name,
                "trophy_set_version": trophy_title.trophy_set_version,
                # psnawp types this `str | None`; the column is NOT NULL. A blank here is
                # filled by the first walk that sees a real name (see the update branch).
                "title_name": (trophy_title.title_name or '').strip(),
                "title_detail": trophy_title.title_detail,
                "title_icon_url": trophy_title.title_icon_url,
                "title_platform": [platform.value for platform in trophy_title.title_platform],
                "has_trophy_groups": trophy_title.has_trophy_groups,
                "defined_trophies": psn_defined,
            },
        )
        needs_trophy_update = created
        if not created:
            if trophy_title.trophy_set_version != game.trophy_set_version:
                # NEED TO UPDATE ALL TROPHIES FOR THIS GAME!
                needs_trophy_update = True
                logger.warning(f"TROPHIES NEED TO BE UPDATED FOR {game.title_name}")
            update_fields = [
                'trophy_set_version', 'np_service_name', 'title_detail',
                'title_icon_url', 'has_trophy_groups',
            ]
            # A trophy list never has zero trophies, so an all-zero total is a blank payload, the
            # same flake as the blank titles below. Copying it wiped six games' totals (Nov 2026).
            if psn_trophy_total(trophy_title.defined_trophies) > 0:
                game.defined_trophies = psn_defined
                update_fields.append('defined_trophies')
            # PSN intermittently sends a BLANK trophyTitleName for a title it names correctly on
            # other syncs (all 86 blank-title Games in Nov 2026 had both on record). A blank is
            # never a rename: copying it wiped good titles, and every stub minted after that was
            # named "(PS4)" with no title for IGDB to match on.
            psn_title = (trophy_title.title_name or '').strip()
            if not game.lock_title and psn_title:
                game.title_name = psn_title
                update_fields.append('title_name')
            game.trophy_set_version = trophy_title.trophy_set_version
            game.np_service_name = trophy_title.np_service_name
            game.title_detail = trophy_title.title_detail
            game.title_icon_url = trophy_title.title_icon_url
            # A list staff split into curated groups has groups whatever PSN says (PSN calls these PS3
            # lists group-less), and False would hide the group nav, the DLC toggle and the DLC chip. Read
            # from the row loaded above, so a walk that loaded it while a split was committing writes PSN's
            # False once; the next walk puts it back. Not worth an extra UPDATE per title on every walk.
            game.has_trophy_groups = trophy_title.has_trophy_groups or game.trophy_groups_curated
            game.save(update_fields=update_fields)
        return game, created, needs_trophy_update

    @staticmethod
    def needs_list_refetch(game_id: int, psn_defined_total: int, stored_trophy_rows: int) -> bool:
        """Whether the library walk should re-fetch this game's trophies AND trophy groups because
        PSN's list holds more trophies than we have rows for.

        PSN adds DLC packs and base-game trophies without bumping trophySetVersion (Grime II, Frutz,
        Flamecraft, Nov 2026), and a new trophy nobody has earned causes no earned-count drift, so
        nothing else re-fetches it. The comparison is against the ROWS we hold, not the total we last
        stored, on purpose: the stored total is overwritten during the walk, so a walk or job that
        failed afterwards would leave no trace. Each hunter's walk also reports that hunter's own
        copy of the total, and if two copies differ, comparing against the last one stored would
        re-fetch on every alternating walk. Rows only grow when trophies really arrive, so a list
        stays flagged until it is complete, and a smaller total never flags it.

        A per-game cooldown caps it at one re-fetch a day, so a list one fetch cannot complete
        cannot re-fetch on every walk (psnawp pairs the title's trophies with the hunter's
        progress by position and stops at the shorter of the two lists). A True answer claims the
        cooldown, and the walk claims it in its first pass but queues the jobs at its end, so a walk
        that aborts in between delays that list by up to a day. Rows stay short, so it is never
        lost. Claiming at queue time instead would mean unwinding job counts game by game.
        """
        if psn_defined_total <= stored_trophy_rows:
            return False
        return bool(redis_client.set(
            f"{LIST_REFETCH_KEY_PREFIX}{game_id}", 1, nx=True, ex=LIST_REFETCH_COOLDOWN_SECONDS,
        ))
    
    @classmethod
    def create_or_update_trophy_groups_from_summary(cls, game: Game, summary: TrophyGroupSummary):
        trophy_group, created = TrophyGroup.objects.get_or_create(
            game=game, trophy_group_id=summary.trophy_group_id,
            defaults={
                'trophy_group_name': summary.trophy_group_name,
                'trophy_group_detail': summary.trophy_group_detail,
                'trophy_group_icon_url': summary.trophy_group_icon_url,
                'defined_trophies': {
                    'bronze': summary.defined_trophies.bronze,
                    'silver': summary.defined_trophies.silver,
                    'gold': summary.defined_trophies.gold,
                    'platinum': summary.defined_trophies.platinum
                }
            }
        )

        if not created:
            trophy_group.trophy_group_name = summary.trophy_group_name
            trophy_group.trophy_group_detail = summary.trophy_group_detail
            trophy_group.trophy_group_icon_url = summary.trophy_group_icon_url
            trophy_group.save(update_fields=['trophy_group_name', 'trophy_group_detail', 'trophy_group_icon_url'])
            # The counts are written on their own, and never onto the base group of a list staff split:
            # PSN's base count still includes the trophies moved into curated groups, and copying it back
            # would leave the base header unable to reach 100%. There the base count comes from its Trophy
            # rows instead (recount_curated_list), which also heals the one race the lock in this UPDATE
            # cannot close: a split committing between this statement's snapshot and its write.
            defined = {
                'bronze': summary.defined_trophies.bronze,
                'silver': summary.defined_trophies.silver,
                'gold': summary.defined_trophies.gold,
                'platinum': summary.defined_trophies.platinum
            }
            if TrophyGroup.objects.filter(pk=trophy_group.pk).exclude(
                trophy_group_id=BASE_GROUP, game__trophy_groups_curated=True,
            ).update(defined_trophies=defined):
                trophy_group.defined_trophies = defined
            if trophy_group.trophy_group_id == BASE_GROUP:
                from trophies.services.curated_group_service import recount_curated_list
                recount_curated_list(game)
        return trophy_group, created
    
    @classmethod
    def create_concept_from_details(cls, details):
        try:
            descriptions_short = next((d['desc'] for d in details['descriptions'] if d['type'] == 'SHORT'), '')
        except Exception:
            descriptions_short = ''
        try:
            descriptions_long = next((d['desc'] for d in details['descriptions'] if d['type'] == 'LONG'), '')
        except Exception:
            descriptions_long = ''

        # Prefix the PSN concept_id with 'PSN_' so it shares no identifier
        # namespace with IGDB raw ids. Without the prefix, a PSN concept at
        # str(psn_id) can collide with an IGDB anchor target at str(igdb_id)
        # whenever the two integers happen to match, surfacing as a
        # `concept_id_collision` review. Distinct from the 'PP_' prefix used
        # by `Concept.create_default_concept` stubs (a no-PSN-details
        # placeholder) — those still get treated as stubs by `is_stub` checks
        # in cover-url chains, while PSN concepts here carry real PSN data
        # (icon, bg_url, title) and should be displayed normally. Existing
        # bare-int PSN concepts stay valid until they drain through the
        # sync_complete auto-anchor.
        psn_id = details.get('id')
        prefixed_id = f'PSN_{psn_id}' if psn_id else None

        return Concept.objects.get_or_create(
            concept_id=prefixed_id,
            defaults={
                'unified_title': details.get('nameEn') or details.get('name', ''),
                'publisher_name': details.get('publisherName', ''),
                'genres': details.get('genres', []),
                'subgenres': details.get('subGenres', []),
                'descriptions': {
                    'short': descriptions_short,
                    'long': descriptions_long
                },
                'content_rating': details.get('contentRating', {}),
            })

    @classmethod
    def update_concept_english_fields(cls, concept, details):
        """Refresh language-sensitive concept fields from a US/en-US PSN response.

        Called only on the English sync path for an already-existing concept, so a
        concept first created from an Asian-region fallback upgrades to canonical
        English metadata once we finally see it. Only overwrites when the new value
        is non-empty, so a sparse refresh cannot blank out previously-good data.
        """
        try:
            descriptions_short = next((d['desc'] for d in details['descriptions'] if d['type'] == 'SHORT'), '')
        except Exception:
            descriptions_short = ''
        try:
            descriptions_long = next((d['desc'] for d in details['descriptions'] if d['type'] == 'LONG'), '')
        except Exception:
            descriptions_long = ''

        update_fields = []

        new_title = details.get('nameEn') or details.get('name', '')
        if new_title and concept.unified_title != new_title:
            # Admin title-lock: the concept's unified_title was manually
            # curated (typically via `review_title_merges`). Sync must not
            # touch it, period.
            if concept.title_lock:
                logger.info(
                    f'Skipping unified_title update for concept {concept.concept_id}: '
                    f'title_lock=True (current: "{concept.unified_title}", '
                    f'PSN: "{new_title}")'
                )
            # CJK-regression guard: once a concept's title is Latin (either
            # natively or promoted via IGDB rename), don't let a later PSN
            # sync overwrite it back to a CJK form. Without this, a Japanese
            # PSN sync response would undo our IGDB-English rename.
            elif (_CJK_PATTERN.search(new_title)
                    and concept.unified_title
                    and not _CJK_PATTERN.search(concept.unified_title)):
                logger.info(
                    f'Skipping unified_title update for concept {concept.concept_id}: '
                    f'refusing to regress "{concept.unified_title}" (Latin) -> '
                    f'"{new_title}" (CJK)'
                )
            else:
                concept.unified_title = new_title
                update_fields.append('unified_title')

        new_publisher = details.get('publisherName', '')
        if new_publisher and concept.publisher_name != new_publisher:
            concept.publisher_name = new_publisher
            update_fields.append('publisher_name')

        new_genres = details.get('genres', [])
        if new_genres and concept.genres != new_genres:
            concept.genres = new_genres
            update_fields.append('genres')

        new_subgenres = details.get('subGenres', [])
        if new_subgenres and concept.subgenres != new_subgenres:
            concept.subgenres = new_subgenres
            update_fields.append('subgenres')

        new_descriptions = {'short': descriptions_short, 'long': descriptions_long}
        if (descriptions_short or descriptions_long) and concept.descriptions != new_descriptions:
            concept.descriptions = new_descriptions
            update_fields.append('descriptions')

        new_content_rating = details.get('contentRating', {})
        if new_content_rating and concept.content_rating != new_content_rating:
            concept.content_rating = new_content_rating
            update_fields.append('content_rating')

        if update_fields:
            concept.save(update_fields=update_fields)
            logger.info(
                f"Concept {concept.concept_id} refreshed English fields: "
                f"{', '.join(update_fields)}"
            )
    
    @classmethod
    def update_profile_game_with_title_stats(cls, profile: Profile, title_stats: TitleStats):
        games = Game.objects.filter(title_ids__contains=title_stats.title_id)
        if games:
            needs_refresh = False
            for game in games:
                # Ahead of the ProfileGame guard below: the observation is about the TITLE, and a
                # missing ProfileGame row (the early return) is no reason to drop it.
                capture_title_stats_observation(game, title_stats)
                try:
                    profile_game = ProfileGame.objects.get(profile=profile, game=game)
                except ProfileGame.DoesNotExist:
                    logger.error(f"Could not find ProfileGame entry for {profile} - {game}")
                    return False
                game.title_image = title_stats.image_url
                game.save(update_fields=['title_image'])
                profile_game.play_count = title_stats.play_count
                profile_game.first_played_date_time = title_stats.first_played_date_time
                profile_game.last_played_date_time = title_stats.last_played_date_time
                profile_game.play_duration = title_stats.play_duration
                profile_game.save(update_fields=['play_count', 'first_played_date_time', 'last_played_date_time', 'play_duration'])

                if game.concept_lock:
                    continue
                if game.concept and not str(game.concept.concept_id).startswith('PP_'):
                    if game.concept_stale:
                        logger.info(f"Game {game} marked as concept_stale. Queuing for concept refresh.")
                        needs_refresh = True
                    elif title_stats.title_id not in game.concept.title_ids:
                        logger.info(f"Game {game} has concept {game.concept.concept_id} but title_id "
                                    f"{title_stats.title_id} not in concept's title_ids. Queuing for concept refresh.")
                        needs_refresh = True
                else:
                    logger.warning(f"Game {title_stats.title_id} does not have an expected concept.")
                    needs_refresh = True

            return not needs_refresh
        logger.warning(f"No games found for {title_stats.title_id}")
        return False

    @classmethod
    def _psn_progress(cls, trophy_title: TrophyTitle) -> tuple[int, bool]:
        """PSN's title `progress` clamped into 0-100, plus whether the payload was self-consistent.

        `progress` is Sony's number, not ours: a grade-weighted fraction (the tiers are not equal
        shares) of the title's DEFINED set. During a trophy-list restructure that arithmetic can
        contradict itself. The Long Dark (NPWR13317_00) reported earned=88 against defined=76 in
        April 2026 and handed us a progress of 111, which we stored verbatim.

        An out-of-range percentage is not a display nuisance. `progress == 100` is an EQUALITY
        test wherever completion is read: badge full_complete (badge_engine), contract completion
        (contract_service, process_contracts), the plat-card gate (game_views),
        Profile.total_completes and Game.full_completion_count. A row stuck at 111 satisfies none
        of them, so it denies a hunter every scrap of credit for a game they did finish.

        The caller gets the inconsistency flag rather than a decision, because the clamped value is
        NOT sufficient on its own. An earned count that outnumbers the defined count compares
        COUNTS and cannot establish set containment: a hunter holding 12 trophies from a group PSN
        dropped can outnumber the defined set while still missing base-game trophies. Clamping such
        a row to 100 would invent a completion. Only our own EarnedTrophy rows can settle that,
        which the caller has and this does not.
        """
        progress = trophy_title.progress or 0
        earned_total = psn_trophy_total(trophy_title.earned_trophies)
        defined_total = psn_trophy_total(trophy_title.defined_trophies)
        consistent = 0 <= progress <= 100 and earned_total <= defined_total
        if not consistent:
            # Deliberately does NOT promise a fallback: whether one happens is the caller's call
            # and depends on us holding rows for this game at all. Says what PSN sent and what we
            # will store at worst, so the log stays true on the create path too.
            logger.warning(
                "PSN payload contradicts itself for %s: progress=%s, earned=%s defined=%s. "
                "The title's trophy list likely moved under Sony; storing at most %s.",
                trophy_title.np_communication_id, progress, earned_total, defined_total,
                min(100, max(0, progress)),
            )
        return min(100, max(0, progress)), consistent

    @staticmethod
    def _progress_from_own_rows(profile_game) -> int | None:
        """Count-based completion from our own EarnedTrophy denorms, or None when we have no rows.

        FLOORED, matching ProfileTrophyGroup and detect_dlc_and_refresh: it reads 100 if and only
        if every trophy we hold a row for is earned, so it can never round a near-miss up into a
        completion. This is what outranks an impossible PSN percentage.

        These two denorms are refreshed by update_profilegame_stats at sync_complete, i.e. AFTER
        the walk that calls this, so during a sync where the hunter also earned new trophies on
        the same title they still hold the PREVIOUS sync's counts. That is accepted rather than
        worked around: it only bites when an inconsistent payload and fresh trophies land in the
        same sync, and the next walking sync converges it. The alternative -- an EarnedTrophy
        aggregate per title, inside the walk -- is a per-row query on the sync hot path.
        """
        total = (profile_game.earned_trophies_count or 0) + (profile_game.unearned_trophies_count or 0)
        if not total:
            return None
        return min(100, (profile_game.earned_trophies_count or 0) * 100 // total)

    @classmethod
    def create_or_update_profile_game(cls, profile, game, trophy_title: TrophyTitle):
        """Create or update ProfileGame model from PSN trophy title data.

        Returns (profile_game, created, drifted) -- `drifted` being the PSN-owned field names this
        call actually wrote. The caller needs it: badge and contract evaluation are scoped to the
        ProfileGames a sync touched, so a row whose `progress` we corrected here has to enter that
        list or the number gets fixed while the completion credit it gates does not.
        """
        psn_progress, psn_consistent = cls._psn_progress(trophy_title)
        # The fields PSN owns on this row, built once so the create and update paths cannot drift
        # apart and so the update can ask "did any of them actually change?".
        psn_fields = {
            "progress": psn_progress,
            # bool(): the column is NOT NULL and psnawp types this as optional.
            "hidden_flag": bool(trophy_title.hidden_flag),
            "earned_trophies": {
                "bronze": trophy_title.earned_trophies.bronze,
                "silver": trophy_title.earned_trophies.silver,
                "gold": trophy_title.earned_trophies.gold,
                "platinum": trophy_title.earned_trophies.platinum
            },
            "last_updated_datetime": trophy_title.last_updated_datetime,
        }

        profile_game, created = ProfileGame.objects.get_or_create(
            profile=profile,
            game=game,
            defaults={**psn_fields, "user_hidden": False},
        )

        drifted = []
        # Accept a CORRECTION, not just fresh activity. This gated solely on
        # last_updated_datetime moving, which meant a value PSN revised in place could never
        # reach us: Sony walked The Long Dark's earned count back from 88 to 76 and its progress
        # from 111 to 100 without touching that timestamp, so every sync for five months fetched
        # the corrected payload, compared timestamps, and threw the correction away. Every other
        # gate in the pipeline (has_drift, needs_groups) asks "is there MORE than before?" and so
        # is blind to a retraction in exactly the same way. Comparing the values themselves keeps
        # the original intent -- no pointless write when nothing moved -- while letting a
        # retraction through.
        if not created:
            if not psn_consistent:
                # Our own rows outrank a payload that fails its own arithmetic. Update path only:
                # a freshly created row has no EarnedTrophy rows yet, so there is nothing to
                # outrank it with, and the clamped value stands until the next sync.
                own_progress = cls._progress_from_own_rows(profile_game)
                if own_progress is not None:
                    psn_fields["progress"] = own_progress

            drifted = [f for f, value in psn_fields.items() if getattr(profile_game, f) != value]
            if drifted:
                for field in drifted:
                    setattr(profile_game, field, psn_fields[field])
                # PSN returned this game, so it is not hidden. Deliberately outside the drift
                # comparison above: the visibility set-diff later in the sync owns this flag, and
                # this line is belt-and-braces, not a reason to write a row.
                profile_game.user_hidden = False
                # Scoped rather than a full save: this fires on any PSN correction now, not only
                # on fresh activity, and a full save would rewrite nine columns owned by other
                # steps of the sync from values read microseconds earlier. last_sync is auto_now
                # and only bumps when listed.
                profile_game.save(update_fields=[*drifted, "user_hidden", "last_sync"])

        # Game.played_count is maintained by the post_save signal
        # update_game_played_count_on_save (trophies/signals.py). Do NOT
        # increment it here as well: doing so was the historical double-count
        # bug (signal +1 plus this +1 = +2 per newly linked game, while a
        # removal only decremented by 1, so the counter ratcheted upward).
        return profile_game, created, drifted

    @classmethod
    def create_or_update_trophy_from_trophy_data(cls, game: Game, trophy_data):
        """Create or update Trophy model from PSN trophy data."""
        trophy_rarity = getattr(trophy_data, 'trophy_rarity', None) or None
        trophy_earn_rate = getattr(trophy_data, 'trophy_earn_rate', 0.0) or 0.0

        trophy, created = Trophy.objects.get_or_create(
            trophy_id=trophy_data.trophy_id,
            game=game,
            defaults={
                "trophy_set_version": trophy_data.trophy_set_version,
                "trophy_type": trophy_data.trophy_type.value,
                "trophy_name": trophy_data.trophy_name,
                "trophy_detail": trophy_data.trophy_detail,
                "trophy_icon_url": trophy_data.trophy_icon_url,
                "trophy_group_id": trophy_data.trophy_group_id,
                "progress_target_value": trophy_data.trophy_progress_target_value,
                "reward_name": trophy_data.trophy_reward_name,
                "reward_img_url": trophy_data.trophy_reward_img_url,
                "trophy_rarity": trophy_rarity.value if trophy_rarity else None,
                "trophy_earn_rate": trophy_earn_rate if trophy_earn_rate else 0.0,
                "earned_count": 0,
                "earn_rate": 0.0
            },
        )
        if not created:
            trophy.trophy_set_version = trophy_data.trophy_set_version
            trophy.trophy_type = trophy_data.trophy_type.value
            trophy.trophy_name = trophy_data.trophy_name
            trophy.trophy_detail = trophy_data.trophy_detail
            trophy.trophy_icon_url = trophy_data.trophy_icon_url
            trophy.progress_target_value = trophy_data.trophy_progress_target_value
            trophy.reward_name = trophy_data.trophy_reward_name
            trophy.reward_img_url = trophy_data.trophy_reward_img_url
            trophy.trophy_rarity = trophy_data.trophy_rarity.value if trophy_data.trophy_rarity else None
            trophy.trophy_earn_rate = trophy_data.trophy_earn_rate if trophy_data.trophy_earn_rate else 0.0
            # PSN's fields only. A full save writes back every column as it was read, so a staff flag set
            # between the read above and this write (`is_unobtainable`) would be silently undone.
            trophy.save(update_fields=[
                'trophy_set_version', 'trophy_type', 'trophy_name', 'trophy_detail', 'trophy_icon_url',
                'progress_target_value', 'reward_name', 'reward_img_url', 'trophy_rarity',
                'trophy_earn_rate',
            ])
            # The group is written on its own, and only when PSN moved the trophy. On a list staff split
            # into curated groups, PSN's `default` is never written back: PSN files those trophies in the
            # base group, and writing it would undo the split (and every badge and standing built on it).
            # A move into one of PSN's real DLC groups is still taken, since then PSN has split it itself.
            # A row read before a split committed still says `default`, equal to PSN's value, so no write
            # is attempted; the lock in the UPDATE covers a row read after.
            psn_group = trophy_data.trophy_group_id
            if trophy.trophy_group_id != psn_group:
                move = Trophy.objects.filter(pk=trophy.pk)
                if psn_group == BASE_GROUP:
                    move = move.filter(game__trophy_groups_curated=False)
                if move.update(trophy_group_id=psn_group):
                    trophy.trophy_group_id = psn_group
        
        if trophy.trophy_type == 'platinum':
            from trophies.services.shovelware_detection_service import ShovelwareDetectionService
            ShovelwareDetectionService.evaluate_game(game)
            # Refresh in-memory game object: evaluate_game uses queryset .update()
            # which changes DB but not the in-memory instance. Downstream checks
            # (deferred notifications, post_save signal) need fresh shovelware_status.
            game.refresh_from_db()
        return trophy, created

    @classmethod
    def create_or_update_earned_trophy_from_trophy_data(
        cls, profile: Profile, trophy: Trophy, trophy_data
    ):
        """Create or update EarnedTrophy model from PSN trophy data."""
        earned_trophy, created = EarnedTrophy.objects.get_or_create(
            profile=profile,
            trophy=trophy,
            defaults={
                "earned": trophy_data.earned,
                "trophy_hidden": trophy_data.trophy_hidden,
                "progress": trophy_data.progress,
                "progress_rate": trophy_data.progress_rate,
                "progressed_date_time": trophy_data.progressed_date_time,
                "earned_date_time": trophy_data.earned_date_time,
                "user_hidden": False,
            },
        )
        # Stamp the trophy type so the post_save signal handlers maintaining
        # Trophy.earned_count and Profile.total_<type> counters can read it
        # without an extra SELECT for the Trophy row. See trophies/signals.py.
        earned_trophy._trophy_type = trophy.trophy_type

        # Detect earned flip (unearned -> earned) for notification purposes
        is_earned_flip = (not created) and earned_trophy.earned == False and trophy_data.earned == True
        is_new_earn = (created and trophy_data.earned == True) or is_earned_flip

        notify = False
        if is_new_earn:
            threshold = timezone.now() - PLATINUM_NEWS_WINDOW
            notify = (
                profile.discord_id
                and earned_trophy.trophy.trophy_type == 'platinum'
                and trophy_data.earned_date_time is not None
                and trophy_data.earned_date_time >= threshold
            )

        if not created:
            # Stamp the previous earned value so the post_save signals that
            # maintain Trophy.earned_count and Profile.total_<type> can detect
            # transitions during sync. We use `_sync_previous_earned` (not
            # `_previous_earned`) deliberately: the existing pre_save handler
            # in notifications/signals.py overwrites `_previous_earned` to
            # None during sync to disable the post_save notification handler,
            # which would otherwise clobber any stamp we put on that name.
            # See trophies/signals.py for the consumer.
            earned_trophy._sync_previous_earned = earned_trophy.earned
            earned_trophy.earned = trophy_data.earned
            earned_trophy.trophy_hidden = trophy_data.trophy_hidden
            earned_trophy.progress = trophy_data.progress
            earned_trophy.progress_rate = trophy_data.progress_rate
            earned_trophy.progressed_date_time = trophy_data.progressed_date_time
            earned_trophy.earned_date_time = trophy_data.earned_date_time
            earned_trophy.user_hidden = False  # PSN returned this trophy, so it's not hidden
            earned_trophy.save()

        # The platinum reel's moment (moment_service): after the save, so the live `total_plats` it numbers the
        # platinum by already counts this one. Shovelware included: the reel is the hunter's own.
        if is_new_earn and trophy.trophy_type == 'platinum':
            from trophies.services.moment_service import record_platinum
            record_platinum(profile, earned_trophy, trophy_data.earned_date_time)

        # Held, not sent: `sync_complete` announces the whole sync's platinums as ONE Discord ping, rarest
        # first (see `flush_platinum_announcements`).
        if notify:
            queue_platinum_announcement(profile.id, earned_trophy.id)

        # During sync with pre_save suppressed, the post_save signal won't detect earned
        # flips (it relies on _previous_earned from pre_save). Queue the deferred platinum
        # notification directly for the flip case so in-app notifications are still created.
        if is_earned_flip and trophy.trophy_type == 'platinum' and profile.sync_status == 'syncing':
            if trophy_data.earned_date_time and not trophy.game.is_shovelware and profile.user:
                threshold = timezone.now() - timedelta(days=2)
                if trophy_data.earned_date_time >= threshold:
                    try:
                        from notifications.services.deferred_notification_service import DeferredNotificationService
                        DeferredNotificationService.queue_platinum_notification(
                            profile=profile, game=trophy.game,
                            trophy=trophy, earned_date=trophy_data.earned_date_time,
                        )
                    except Exception:
                        logger.exception(f"Failed to queue deferred platinum notification for earned flip")

        return earned_trophy, created

    @classmethod
    def get_db_fingerprint(cls, profile: Profile):
        """Compute the DB-side fingerprint for sync v2.

        Returns (bronze, silver, gold, platinum, visible_game_count) describing
        the local DB's view of the profile's library. Compared against the PSN
        fingerprint at the start of every sync to decide fast-path vs. slow-path.

        Trophy type counts come from EarnedTrophy aggregated across ALL games
        regardless of user_hidden, because PSN's trophy_summary endpoint
        includes hidden trophies in its totals. The visible_game_count excludes
        user_hidden games to match PSN trophy_titles' totalItemCount, which
        excludes hidden titles.
        """
        type_counts = EarnedTrophy.objects.filter(
            profile=profile, earned=True
        ).aggregate(
            bronze=Count('id', filter=Q(trophy__trophy_type='bronze')),
            silver=Count('id', filter=Q(trophy__trophy_type='silver')),
            gold=Count('id', filter=Q(trophy__trophy_type='gold')),
            platinum=Count('id', filter=Q(trophy__trophy_type='platinum')),
        )
        visible_game_count = ProfileGame.objects.filter(
            profile=profile, user_hidden=False
        ).count()
        return (
            type_counts['bronze'] or 0,
            type_counts['silver'] or 0,
            type_counts['gold'] or 0,
            type_counts['platinum'] or 0,
            visible_game_count,
        )

    @classmethod
    def recompute_total_hiddens(cls, profile: Profile):
        """Recompute Profile.total_hiddens from authoritative DB state.

        Replaces the legacy subtraction trick (summary_total - tracked_trophies),
        which used a snapshot taken before the visibility sweep flipped flags
        and could go stale. This counts hidden EarnedTrophies directly.
        """
        profile.total_hiddens = EarnedTrophy.objects.filter(
            profile=profile, earned=True, user_hidden=True
        ).count()
        profile.save(update_fields=['total_hiddens'])
        return profile.total_hiddens

    
    @classmethod
    def get_tracked_trophies_for_game(cls, profile: Profile, np_comm_id: str):
        """Get trophy counts for a game using a single aggregation query."""
        try:
            game = Game.objects.get(np_communication_id=np_comm_id)
        except Game.DoesNotExist:
            logger.error(f"Could not find game {np_comm_id}")
            raise

        trophies = EarnedTrophy.objects.filter(
            profile=profile, trophy__game=game, earned=True
        ).aggregate(
            total=Count('id'),
            bronze=Count('id', filter=Q(trophy__trophy_type='bronze')),
            silver=Count('id', filter=Q(trophy__trophy_type='silver')),
            gold=Count('id', filter=Q(trophy__trophy_type='gold')),
            platinum=Count('id', filter=Q(trophy__trophy_type='platinum')),
        )

        return game, trophies
    
    @classmethod
    @retry(stop=stop_after_attempt(3), wait=wait_fixed(1), retry=retry_if_exception_type(OperationalError), reraise=True)
    def update_profilegame_stats(cls, profilegame_ids: list[int]):
        start_time = time.time()
        batch_size = 500

        pg_qs = ProfileGame.objects.filter(id__in=profilegame_ids).select_related('game', 'profile')
        total_pgs = pg_qs.count()

        if total_pgs == 0:
            logger.debug("update_profilegame_stats: nothing to update")
            return

        # Collect profile_id/game_id pairs for the batch annotated query
        pg_list = list(pg_qs)
        profile_ids = {pg.profile_id for pg in pg_list}
        game_ids_set = {pg.game_id for pg in pg_list}

        # Single annotated query: compute all 4 stats grouped by (profile_id, game_id)
        stats_qs = (
            EarnedTrophy.objects
            .filter(profile_id__in=profile_ids, trophy__game_id__in=game_ids_set)
            .values('profile_id', 'trophy__game_id')
            .annotate(
                earned_count=Count('id', filter=Q(earned=True)),
                unearned_count=Count('id', filter=Q(earned=False)),
                plat_earned=Count('id', filter=Q(earned=True, trophy__trophy_type='platinum')),
                max_earned_date=Max('earned_date_time', filter=Q(earned=True)),
            )
        )
        stats_dict = {
            (row['profile_id'], row['trophy__game_id']): row
            for row in stats_qs
        }

        pg_to_update = []
        unique_game_ids = set()

        for pg in pg_list:
            row = stats_dict.get((pg.profile_id, pg.game_id), {})
            pg.earned_trophies_count = row.get('earned_count', 0)
            pg.unearned_trophies_count = row.get('unearned_count', 0)
            pg.has_plat = row.get('plat_earned', 0) > 0
            pg.most_recent_trophy_date = row.get('max_earned_date')
            pg_to_update.append(pg)
            unique_game_ids.add(pg.game_id)

        # Bulk update in batches
        for i in range(0, len(pg_to_update), batch_size):
            batch = pg_to_update[i:i + batch_size]
            ProfileGame.objects.bulk_update(batch, ['earned_trophies_count', 'unearned_trophies_count', 'has_plat', 'most_recent_trophy_date'])
            logger.debug(f"profilegame stats batch update count={len(batch)}")

        # NOTE: Trophy.earned_count / earn_rate / Game.played_count used to be
        # recomputed inline here on every sync_complete. Under concurrent
        # sync_completes, those global GROUP BY queries fanned out into
        # massive contention and pegged DB CPU until the web container OOM'd
        # (May 2026 incident). Those aggregates are global stats that don't
        # need real-time updates per-profile — they're now reconciled by the
        # daily `recalc_earn_rates` cron, with incremental signal updates
        # keeping them live between cron runs. See
        # docs/guides/cron-jobs.md#recalc_earn_rates.

        # Per-group standings (the group/speed leaderboards) ride on the same populations. Isolated so a
        # denorm hiccup only leaves group boards stale -- it can never break the core sync stats above.
        try:
            cls.update_trophy_group_stats(profile_ids, game_ids_set)
        except Exception:
            logger.exception("update_trophy_group_stats failed; leaderboard group denorm left stale")

        duration = time.time() - start_time
        logger.info(f"profilegame stats updated games={total_pgs} dur={duration:.2f}s")


    @classmethod
    def update_trophy_group_stats(cls, profile_ids, game_ids):
        """Upsert ProfileTrophyGroup rows (per-group standings) for these (profile, game) populations.

        One grouped aggregate over EarnedTrophy -- earned counts (total + per tier) and the first/last earned
        timestamps per (profile, game, trophy_group_id) -- over the actual Trophy-row count per group for the
        percentage. Pure DB aggregation, whale-safe: no per-row Python iteration over EarnedTrophy. Same shape
        as update_profilegame_stats; called from it on every sync and from backfill_profile_trophy_groups.

        A row is written for each (profile, group) the profile has earned at least one trophy in (the aggregate
        filters earned=True, so a group with nothing earned yields no row). `completion_seconds` is set only
        when the group is fully earned AND has >=2 trophies -- that is what puts a row on the speed board;
        everyone else stays null and out of the partial speed index. Upsert-only: earned counts never fall,
        so rows are created or refreshed, never deleted here.

        Denominator note: total comes from COUNT(Trophy), the real trophies in the group, NOT
        TrophyGroup.defined_trophies (a PSN summary that can drift from the actual Trophy rows -- see
        token_keeper). This guarantees earned <= total, so progress never falsely reads 100 and no bogus row
        reaches the speed board.
        """
        if not profile_ids or not game_ids:
            return

        profile_ids = list(profile_ids)
        game_ids = list(game_ids)

        # Each group's TrophyGroup PK, and its denominator = the real number of Trophy rows in the group.
        tg_pk = {}          # (game_id, trophy_group_id) -> TrophyGroup pk
        for tg in TrophyGroup.objects.filter(game_id__in=game_ids).only('id', 'game_id', 'trophy_group_id'):
            tg_pk[(tg.game_id, tg.trophy_group_id)] = tg.id
        trophy_totals = {   # (game_id, trophy_group_id) -> count of trophies defined in the group
            (r['game_id'], r['trophy_group_id']): r['n']
            for r in Trophy.objects.filter(game_id__in=game_ids)
            .values('game_id', 'trophy_group_id').annotate(n=Count('id'))
        }

        rows = (
            EarnedTrophy.objects
            .filter(profile_id__in=profile_ids, trophy__game_id__in=game_ids, earned=True)
            .values('profile_id', 'trophy__game_id', 'trophy__trophy_group_id')
            .annotate(
                earned=Count('id'),
                platinum=Count('id', filter=Q(trophy__trophy_type='platinum')),
                gold=Count('id', filter=Q(trophy__trophy_type='gold')),
                silver=Count('id', filter=Q(trophy__trophy_type='silver')),
                bronze=Count('id', filter=Q(trophy__trophy_type='bronze')),
                first_at=Min('earned_date_time'),
                last_at=Max('earned_date_time'),
            )
        )

        to_upsert = []
        for r in rows:
            key = (r['trophy__game_id'], r['trophy__trophy_group_id'])
            pk = tg_pk.get(key)
            total = trophy_totals.get(key, 0)
            if pk is None or total <= 0:
                continue                       # group not in the DB, or no trophies on record yet -- skip
            earned = r['earned']
            progress = min(100, earned * 100 // total)     # earned <= total, so this reads 100 iff complete
            first_at, last_at = r['first_at'], r['last_at']

            completion_seconds = None
            if earned >= total and total >= 2 and first_at and last_at:
                delta = int((last_at - first_at).total_seconds())
                if delta >= 0:                 # data hygiene: never sort a negative/garbage row onto the speed board
                    completion_seconds = delta

            to_upsert.append(ProfileTrophyGroup(
                profile_id=r['profile_id'],
                trophy_group_id=pk,
                progress=progress,
                earned_trophies={
                    'platinum': r['platinum'], 'gold': r['gold'],
                    'silver': r['silver'], 'bronze': r['bronze'],
                },
                first_trophy_at=first_at,
                last_trophy_at=last_at,
                completion_seconds=completion_seconds,
            ))

        for i in range(0, len(to_upsert), 500):
            ProfileTrophyGroup.objects.bulk_create(
                to_upsert[i:i + 500],
                update_conflicts=True,
                unique_fields=['profile', 'trophy_group'],
                update_fields=['progress', 'earned_trophies', 'first_trophy_at', 'last_trophy_at', 'completion_seconds'],
            )


