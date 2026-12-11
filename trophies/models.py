import uuid

from django.db import models, DatabaseError, IntegrityError, OperationalError
from django.utils import timezone
from users.models import CustomUser
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import RegexValidator, MinValueValidator, MaxValueValidator
from django.db import transaction
from django.db.models import Count, F, IntegerField, Max, Min, OuterRef, Q, Subquery
from django.db.models.functions import Cast, Coalesce, Substr
from django.utils.text import slugify
import logging

logger = logging.getLogger("psn_api")
from datetime import date, timedelta
from tenacity import retry, stop_after_attempt, wait_fixed, retry_if_exception_type
from core.client_ip import client_ip
from trophies.catalogue_guard import GuardedDeleteQuerySet, require_delete_token
from trophies.managers import (
    ProfileManager, GameManager, ProfileGameManager,
    BadgeManager, BadgeSeriesQuerySet, CommentManager, ChecklistManager,
)
import re


def clean_title_field(value: str) -> str:
    """Strip trademark symbols and normalize Unicode Roman numerals."""
    from trophies.util_modules.roman_numerals import normalize_unicode_roman_numerals
    cleaned = re.sub(r'[™®]|\bTM\b|\(R\)', '', value).strip()
    return normalize_unicode_roman_numerals(cleaned)


_GAME_SUFFIX_PATTERNS = [
    re.compile(r'\s*-\s*trophy set\s*$', re.IGNORECASE),
    re.compile(r'\s+trophy set\s*$', re.IGNORECASE),
    re.compile(r'\s*-\s*trophies\s*$', re.IGNORECASE),
    re.compile(r'\s+trophies\s*$', re.IGNORECASE),
]


def clean_game_title(value: str) -> str:
    """Apply shared cleanup plus Game-specific suffix stripping."""
    cleaned = clean_title_field(value)
    for pattern in _GAME_SUFFIX_PATTERNS:
        cleaned = pattern.sub('', cleaned).strip()
    return cleaned


#: Code-point ranges that mark a name as NOT Latin-script for display_list_name's tiebreak.
#: Deliberately a "not CJK" test, not a script classifier -- Cyrillic/Greek count as Latin-enough.
#: The rule exists only to stop the JP/US locale flap on dual-region lists, nothing more.
_NON_LATIN_NAME_RANGES = (
    (0x3040, 0x30FF),   # Hiragana + Katakana
    (0x3400, 0x4DBF),   # CJK Extension A
    (0x4E00, 0x9FFF),   # CJK Unified Ideographs
    (0xAC00, 0xD7AF),   # Hangul syllables
    (0xF900, 0xFAFF),   # CJK Compatibility Ideographs
)


def _is_latin_script_name(value: str) -> bool:
    return not any(
        lo <= ord(ch) <= hi for ch in value for lo, hi in _NON_LATIN_NAME_RANGES
    )


def _pick_observed_name(observations, now):
    """Choose ONE observed raw name for a list from [(title_name_raw, last_seen_at), ...].

    The flap this exists to stop: a game synced by JP and US accounts holds two live
    trophy_titles observations, and plain freshest-wins alternates the label between syncs --
    made worse by last_seen_at's deliberate 24h damping, which makes same-day freshness
    arbitrary. Rule (docs/design/games-and-trophy-lists-ia.md): when SEVERAL names were seen in
    the last 30 days, prefer the freshest Latin-script one; otherwise freshest overall. A single
    recent name cannot flap and wins as-is. Returns the RAW string (cleaning is the caller's
    render concern) or None when there is nothing observed.
    """
    if not observations:
        return None
    ordered = sorted(observations, key=lambda pair: pair[1], reverse=True)
    window_start = now - timedelta(days=30)
    recent = [pair for pair in ordered if pair[1] >= window_start]
    # No length guard on `recent`: with a single recent name the scan can only return that same
    # name or nothing, so guarding on len(recent) > 1 was provably dead logic (an equivalent
    # mutant in the verification round) -- "a single recent name cannot flap" holds either way.
    latin = next((name for name, _seen in recent if _is_latin_script_name(name)), None)
    if latin:
        return latin
    return (recent or ordered)[0][0]


# Create your models here.

class DiscordAlreadyLinkedError(ValueError):
    """`Profile.link_discord` on a profile that already has a Discord account.

    Its own type so the bot's verify endpoint can show exactly this message, rather than the text of
    any ValueError raised elsewhere in the flow. A ValueError subclass, so existing handlers still
    catch it.
    """


class Profile(models.Model):
    user = models.OneToOneField(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="profile",
    )
    psn_username = models.CharField(
        max_length=16,
        unique=True,
        help_text="PSN Online ID (case-sensitive as per PSN)",
        validators=[
            RegexValidator(
                regex=r"^[a-zA-Z0-9_-]{3,16}$",
                message="PSN username must be 3-16 characters, using letters, numbers, hyphens or underscores.",
            )
        ],
    )
    display_psn_username = models.CharField(
        max_length=16,
        blank=True,
        null=True,
        help_text="PSN username with original capitalization (populated from PSN API)"
    )
    verification_code = models.CharField(max_length=32, blank=True, null=True, help_text="Temporary code for PSN About Me verification.")
    verification_expires_at = models.DateTimeField(blank=True, null=True, help_text="Expiration timestamp for verification code.")
    is_discord_verified = models.BooleanField(default=False, help_text="True if Discord ownership verified via code.")
    account_id = models.CharField(max_length=20, unique=True, blank=True, null=True)
    np_id = models.CharField(max_length=50, blank=True, null=True)
    avatar_url = models.URLField(blank=True, null=True)
    is_plus = models.BooleanField(default=False)
    about_me = models.TextField(blank=True)
    languages_used = models.JSONField(default=list, blank=True)
    trophy_level = models.IntegerField(default=0)
    progress = models.IntegerField(default=0)
    tier = models.IntegerField(default=0)
    earned_trophy_summary = models.JSONField(default=dict, blank=True)
    country = models.CharField(max_length=250, blank=True, null=True)
    country_code = models.CharField(max_length=5, blank=True, null=True)
    flag = models.CharField(max_length=5, blank=True, null=True)
    extra_data = models.JSONField(default=dict, blank=True)
    last_synced = models.DateTimeField(default=timezone.now)
    # When this hunter's celebration moments began (trophies/services/moment_service.py): stamped at the end of
    # their FIRST finished sync, with one welcome summary in place of the flood a first sync would otherwise
    # record. Null = not started, so nothing is recorded for them yet.
    moments_since = models.DateTimeField(null=True, blank=True)
    user_is_premium = models.BooleanField(default=False)
    # THE WORN MARK, denormalised: 'staff' | 'mod' | a supporter-ladder slug | ''. Precedence
    # (staff > mod > supporter) is baked at write time in users/services/marks.py -- surfaces
    # that render hundreds of names read this one field and never re-derive it. Writers:
    # reconcile_premium and CustomUser.save.
    display_mark = models.CharField(max_length=16, blank=True, default='')
    sync_tier = models.CharField(
        max_length=10,
        choices=[("basic", "Basic"), ("preferred", "Preferred")],
        default="basic",
    )
    sync_status = models.CharField(
        max_length=20,
        choices=[('synced', 'Synced'), ('syncing', 'Syncing'), ('error', 'Error')],
        default='synced',
        help_text='Current sync state of the profile'
    )
    sync_progress_value = models.IntegerField(default=0, help_text='Current sync progress value')
    sync_progress_target = models.IntegerField(default=0, help_text='Current sync progress target')
    is_linked = models.BooleanField(default=False)
    show_on_supporter_wall = models.BooleanField(
        default=True,
        help_text=(
            "Whether this hunter appears on the public supporter wall at /support/. Consulted ONLY "
            "for a profile with an active premium tier, so it is inert for everyone else. "
            "Defaults True on purpose: it auto-opts-in the people already supporting when the wall "
            "shipped, who never got a checkout step to be asked at. New supporters will be asked "
            "explicitly during checkout once the ladder's own checkout exists (lane 2) -- until then they are auto-opted-in too -- and anyone can flip it from subscription management."
        ),
    )
    psn_history_public = models.BooleanField(default=True, help_text="Flag indicating if PSN gaming history is public.")
    created_at = models.DateTimeField(auto_now_add=True)
    discord_id = models.BigIntegerField(unique=True, blank=True, null=True, help_text='Unique Discord user ID. Set on bot linking.')
    discord_linked_at = models.DateTimeField(blank=True, null=True, help_text='Timestamp when Discord was linked via bot.')
    total_trophies = models.PositiveIntegerField(default=0)
    total_unearned = models.PositiveIntegerField(default=0)
    total_bronzes = models.PositiveIntegerField(default=0)
    total_silvers = models.PositiveIntegerField(default=0)
    total_golds = models.PositiveIntegerField(default=0)
    total_plats = models.PositiveIntegerField(default=0)
    #: Every earned trophy we hold, IGNORING `hide_hiddens` -- i.e. the sum of the four type counters
    #: above, which are themselves unfiltered.
    #:
    #: It exists because `total_trophies` below is FILTER-RESPECTING, and a leaderboard cannot rank on
    #: that. A board figure has to mean the same thing on every row; `hide_hiddens` is a per-hunter
    #: display preference, so ranking on it interleaves two rankings and makes the board unreproducible
    #: by anyone but its owner. The Trophies board sorts on `total_plats` (unfiltered) and used to break
    #: ties on `total_trophies` (filtered), which was the inconsistency this closes.
    #:
    #: The NAMING is backwards and that is historical: every counter here is unfiltered except
    #: `total_trophies`, so the suffix landed on the new column rather than on the odd one out. Renaming
    #: `total_trophies` -> `total_trophies_filtered` would be the honest fix and touches ~44 call sites.
    #:
    #: Maintained exactly like the four type counters -- incrementally by the `EarnedTrophy` signals in
    #: `trophies/signals.py`, reconciled nightly from ground truth by `recalc_profile_counters`. That
    #: safety net is the point: `total_trophies` has no cron reconciling it (it cannot have one, since a
    #: filter-respecting figure needs each profile's settings), so a missed write there persists until
    #: that hunter next syncs.
    #: NOT YET ADOPTED EVERYWHERE, deliberately. Three surfaces still read the filtered `total_trophies`
    #: and each is its own decision: Browse Hunters' `?sort=trophies` (which ORDERS hunters against each
    #: other, so it has the same defect the boards just shed), `core/sitemaps.py`'s "has anything to
    #: show" gate, and `milestones/metrics.py` -- that last one compares against a GLOBAL ladder that
    #: grants Discord roles, so moving it would retroactively cross tiers and fire notifications, and it
    #: must not ride along with a leaderboard change.
    total_trophies_raw = models.PositiveIntegerField(
        default=0, help_text="All earned trophies, ignoring hide_hiddens. The leaderboard sort figure.")
    total_hiddens = models.PositiveIntegerField(default=0)
    total_games = models.PositiveIntegerField(default=0)
    total_completes = models.PositiveIntegerField(default=0)
    avg_progress = models.FloatField(default=0.0)
    recent_plat = models.ForeignKey('EarnedTrophy', on_delete=models.SET_NULL, null=True, blank=True, related_name='recent_for_profiles', help_text='Most recent earned platinum.')
    rarest_plat = models.ForeignKey('EarnedTrophy', on_delete=models.SET_NULL, null=True, blank=True, related_name='rarest_for_profiles', help_text='Rarest earned platinum by earn_rate.')
    hide_hiddens = models.BooleanField(default=False, help_text="If true, hide hidden/deleted games from list and totals.")
    hide_zeros = models.BooleanField(default=False, help_text="If true, hide games with no trophies earned.")
    guidelines_agreed = models.BooleanField(default=False, help_text="True if user has agreed to community guidelines for commenting.")
    guidelines_agreed_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when user agreed to community guidelines.")
    roadmap_role = models.CharField(
        max_length=20,
        choices=[
            ('none', 'None'),
            ('trial', 'Trial'),
            ('writer', 'Writer'),
            ('editor', 'Editor'),
            ('publisher', 'Publisher'),
        ],
        default='none',
        help_text=(
            "Roadmap authoring role. Independent of is_staff. "
            "trial: no global authoring power; publishers assign trials "
            "to specific roadmaps via Roadmap.trial_writers and the "
            "assignee acts as a writer on that roadmap only. "
            "writer: edit own sections on unpublished guides. "
            "editor: edit any field on unpublished guides. "
            "publisher: editor power plus toggle visibility and force-break locks."
        ),
    )

    objects = ProfileManager()

    class Meta:
        indexes = [
            models.Index(fields=["psn_username"], name="psn_username_idx"),
            models.Index(fields=["account_id"], name="account_id_idx"),
            models.Index(fields=['discord_id'], name='discord_id_idx'),
            models.Index(fields=['is_discord_verified', 'last_synced'], name='verified_synced_idx'),
            models.Index(fields=['sync_status'], name='profile_sync_status_idx'),
            models.Index(fields=['total_trophies'], name='profile_total_trophies_idx'),
            models.Index(fields=['total_unearned'], name='profile_total_unearned_idx'),
            models.Index(fields=['total_bronzes'], name='profile_total_bronzes_idx'),
            models.Index(fields=['total_silvers'], name='profile_total_silver_idx'),
            models.Index(fields=['total_golds'], name='profile_total_gold_idx'),
            models.Index(fields=['total_plats'], name='profile_total_plats_idx'),
            models.Index(fields=['total_games'], name='profile_total_games_idx'),
            models.Index(fields=['total_completes'], name='profile_total_completes_idx'),
            models.Index(fields=['avg_progress'], name='profile_avg_progress_idx'),
            models.Index(fields=['last_synced'], name='profile_last_synced_idx'),
            models.Index(fields=['created_at'], name='profile_created_at_idx'),
            models.Index(fields=['country_code'], name='profile_country_code_idx'),
            # The TROPHIES board on /leaderboards/, in board order. Platinums lead because a platinum takes
            # a whole game; total trophies is the tiebreak, and `id` closes the ordering so it is TOTAL
            # (see badge_leaderboards: rank and row position must agree, which needs a unique final key).
            #
            # It reads Profile's own counters -- signal-maintained in steady state, reconciled nightly by
            # `recalc_profile_counters` -- rather than a badge-scoped denorm. The board this replaced
            # counted trophies in badge-covered games, which needed a full-library aggregate per profile
            # and mostly measured how many badge games somebody had played.
            # PARTIAL on the board's own population. The board reads `is_linked=True, total_trophies > 0`
            # (see badge_leaderboards.trophy_store), and neither predicate used to be in the index, so
            # `is_linked` became a heap filter on every row scanned: measured at 300k profiles / 50k
            # linked, page 500 walked 149,308 index entries to yield 25,000 (49.7 ms), and `trophy_rank`
            # abandoned the index entirely for a seq scan of a 48-column table (16.0 ms) on EVERY
            # authenticated page view. Partial takes all three reads to Index Only Scans (2.6 / 4.2 /
            # 3.9 ms) and shrinks the index to the ranked population rather than every profile row.
            #
            # ON `total_trophies_raw` SINCE 2026-09, not `total_trophies`. The board's tiebreak and its
            # membership rule moved to the unfiltered column, and an index still keyed on the filtered one
            # would simply stop matching -- silently, and straight back into the seq scan measured above.
            # The two must move together, which is why they are named in one comment.
            models.Index(fields=['-total_plats', '-total_trophies_raw', 'id'], name='profile_board_idx',
                         condition=Q(is_linked=True, total_trophies_raw__gt=0)),
            models.Index(fields=['country_code', '-total_plats', '-total_trophies_raw', 'id'],
                         name='profile_board_cc_idx',
                         condition=Q(is_linked=True, total_trophies_raw__gt=0)),
            models.Index(fields=['is_linked', 'sync_tier'], name='profile_linked_tier_idx'),
            models.Index(fields=['is_discord_verified', 'discord_linked_at'], name='profile_discord_idx'),
        ]

    def __str__(self):
        return self.psn_username

    def has_roadmap_role(self, min_role, roadmap=None):
        """Return True if this profile's roadmap_role meets or exceeds min_role.

        Pass `roadmap` to enable per-roadmap trial escalation — a trial
        user assigned to that roadmap (via Roadmap.trial_writers) is
        treated as a writer on it. Without `roadmap`, the trial role
        evaluates as below-writer and most gates reject it.
        """
        from trophies.permissions.roadmap_permissions import has_roadmap_role
        return has_roadmap_role(self, min_role, roadmap)

    @property
    def is_roadmap_author(self):
        """True for any roadmap_role >= writer. Use in templates for edit-button gates."""
        return self.has_roadmap_role('writer')

    @property
    def is_roadmap_editor(self):
        return self.has_roadmap_role('editor')

    @property
    def is_roadmap_publisher(self):
        return self.has_roadmap_role('publisher')

    def save(self, *args, **kwargs):
        if self.psn_username:
            self.psn_username = self.psn_username.lower()
        super().save(*args, **kwargs)

    def link_to_user(self, user):
        """
        Link this PSN profile to a user account.

        Delegates to VerificationService for actual logic.
        Maintained for backward compatibility.

        Args:
            user: CustomUser instance to link to
        """
        from trophies.services.verification_service import VerificationService
        VerificationService.link_profile_to_user(self, user)

    def unlink_user(self):
        """
        Unlink this PSN profile from its user account.

        Delegates to VerificationService for actual logic.
        Maintained for backward compatibility.
        """
        from trophies.services.verification_service import VerificationService
        VerificationService.unlink_profile_from_user(self)
    
    def update_profile_premium(self, is_premium: bool):
        self.sync_tier = 'preferred' if is_premium else 'basic'
        self.user_is_premium = is_premium
        self.save(update_fields=['sync_tier', 'user_is_premium'])
        # The worn mark can change with premium (unless a service role outranks it).
        if self.user_id:
            from users.services.marks import refresh_display_mark
            refresh_display_mark(self.user, is_premium=is_premium)
        elif self.display_mark:
            # Unlinking nulls the user before this runs; an orphaned profile keeps rendering on
            # Browse Hunters and the boards, so the mark must come off with the account.
            self.display_mark = ''
            self.save(update_fields=['display_mark'])
    
    def get_time_since_last_sync(self) -> timedelta:
        """
        Get time elapsed since last successful sync.

        Delegates to SyncService for actual logic.
        Maintained for backward compatibility.

        Returns:
            timedelta: Time since last sync
        """
        from trophies.services.sync_service import SyncService
        return SyncService.get_time_since_last_sync(self)

    def attempt_sync(self):
        """
        Attempt to initiate profile synchronization.

        Delegates to SyncService for actual logic.
        Maintained for backward compatibility.

        Returns:
            bool: True if sync initiated, False if cooldown active
        """
        from trophies.services.sync_service import SyncService
        return SyncService.initiate_sync(self)

    def get_seconds_to_next_sync(self):
        """
        Get seconds remaining until next sync is allowed.

        Delegates to SyncService for actual logic.
        Maintained for backward compatibility.

        Returns:
            int: Seconds until next sync allowed
        """
        from trophies.services.sync_service import SyncService
        return SyncService.get_seconds_to_next_sync(self)
    
    def generate_verification_code(self):
        """
        Generate and set a secure, time-limited verification code.

        Delegates to VerificationService for actual logic.
        Maintained for backward compatibility.

        Returns:
            str: The generated verification code
        """
        from trophies.services.verification_service import VerificationService
        return VerificationService.generate_code(self)

    def verify_code(self, fetched_about_me: str) -> bool:
        """
        Verify that verification code appears in PSN About Me section.

        Delegates to VerificationService for actual logic.
        Maintained for backward compatibility.

        Args:
            fetched_about_me: About Me text from PSN API

        Returns:
            bool: True if verification successful
        """
        from trophies.services.verification_service import VerificationService
        return VerificationService.verify_code(self, fetched_about_me)

    def clear_verification_code(self):
        """
        Clear verification code and expiry from profile.

        Delegates to VerificationService for actual logic.
        Maintained for backward compatibility.
        """
        from trophies.services.verification_service import VerificationService
        VerificationService.clear_code(self)

    def get_total_trophies_from_summary(self):
        if self.earned_trophy_summary:
            return self.earned_trophy_summary.get('bronze', 0) + self.earned_trophy_summary.get('silver', 0) + self.earned_trophy_summary.get('gold', 0) + self.earned_trophy_summary.get('platinum', 0)

    def displayed_title(self):
        user_title = self.user_titles.filter(is_displayed=True).first()
        return user_title.title.name if user_title else None
    
    def get_earned_titles(self):
        return Title.objects.earned_by_user(self)

    def link_discord(self, discord_id: int):
        if self.discord_id:
            raise DiscordAlreadyLinkedError("Discord already linked to this profile.")
        self.discord_id = discord_id
        self.discord_linked_at = timezone.now()
        self.is_discord_verified = True
        self.save(update_fields=['discord_id', 'discord_linked_at', 'is_discord_verified'])

    def unlink_discord(self):
        # Collect all Discord roles to remove while discord_id is still set
        all_role_ids = set()
        should_remove_roles = self.discord_id and self.is_discord_verified

        if should_remove_roles:
            from trophies.services.discord_roles import notify_bot_role_removed

            # Badges no longer grant Discord roles (retired); only milestone + premium
            # roles are managed now.

            # Collect milestone roles. Use the MANAGED set (every configured milestone role,
            # including retired milestones' and superseded lower rungs), not just the currently
            # desired ones: after unlink `reconcile_discord_roles` early-returns on
            # is_discord_verified=False, so anything missed here is stranded permanently.
            # Removing a role the member doesn't hold is a no-op for the bot.
            from milestones.services import managed_milestone_roles
            all_role_ids.update(managed_milestone_roles())

            # Collect premium roles if applicable
            from django.conf import settings
            if self.user_is_premium:
                for role_setting in ('DISCORD_PREMIUM_ROLE', 'DISCORD_PREMIUM_PLUS_ROLE'):
                    role_id = getattr(settings, role_setting, 0)
                    if role_id:
                        all_role_ids.add(role_id)

        # Clear Discord fields immediately, defer role removal HTTP calls
        discord_id_snapshot = self.discord_id
        self.discord_id = None
        self.discord_linked_at = None
        self.is_discord_verified = False
        self.save(update_fields=['discord_id', 'discord_linked_at', 'is_discord_verified'])

        # Schedule role removal after transaction commits (avoid blocking HTTP calls)
        if should_remove_roles and all_role_ids and discord_id_snapshot:
            from django.db import transaction

            class _ProfileSnapshot:
                """Lightweight snapshot to pass discord_id to notify_bot_role_removed."""
                def __init__(self, discord_id, psn_username):
                    self.discord_id = discord_id
                    self.psn_username = psn_username

            snapshot = _ProfileSnapshot(discord_id_snapshot, self.psn_username)
            for role_id in all_role_ids:
                rid = role_id
                transaction.on_commit(lambda rid=rid: notify_bot_role_removed(snapshot, rid))
    
    def set_history_public_flag(self, value: bool):
        self.psn_history_public = value
        self.save(update_fields=['psn_history_public'])

    def set_sync_status(self, value: str) -> bool:
        """Set the sync status. Returns False if the profile was deleted (no account_id + error state)."""
        if value not in ['syncing', 'synced', 'error']:
            return True
        if value == 'error' and not self.account_id:
            logger.info(f"Deleting unlinked profile {self.id} (no account_id) after sync error.")
            self.delete()
            return False
        if value == 'error':
            # Every failed sync ends here, so this is the one place the cron's retry backoff
            # can learn about it. A successful sync_complete clears it.
            from trophies.services import sync_backoff
            sync_backoff.record_failure(self.id)
        self.sync_status = value
        self.save(update_fields=['sync_status'])
        self.refresh_from_db(fields=['sync_status'])
        return True
    
    @retry(stop=stop_after_attempt(5), wait=wait_fixed(0.2), retry=retry_if_exception_type(OperationalError))
    def add_to_sync_target(self, value: int):
        if not value:
            return

        try:
            with transaction.atomic():
                Profile.objects.select_for_update(nowait=True).filter(id=self.id).update(
                    sync_progress_target=F('sync_progress_target') + value
                )
                self.refresh_from_db(fields=['sync_progress_target'])
        except Profile.DoesNotExist:
            logger.error(f"Profile {self.id} not found in add_to_sync_target")
        except OperationalError:
            # Re-raise so @retry can handle lock contention
            raise
        except DatabaseError as db_err:
            logger.warning(f"Database error in add_to_sync_target for profile {self.id}: {db_err}")
        except Exception as e:
            logger.error(f"Unexpected error in add_to_sync_target for profile {self.id}: {e}")
    
    def increment_sync_progress(self, value: int = 1):
        self.sync_progress_value = F('sync_progress_value') + value
        self.save(update_fields=['sync_progress_value'])
        self.refresh_from_db(fields=['sync_progress_value'])

    def reset_sync_progress(self):
        self.sync_progress_target = 0
        self.sync_progress_value = 0
        self.save(update_fields=['sync_progress_target', 'sync_progress_value'])
        self.refresh_from_db(fields=['sync_progress_target', 'sync_progress_value'])
        # Clear the queued games dedup set for this sync cycle
        from trophies.util_modules.cache import redis_client
        redis_client.delete(f"sync_queued_games:{self.id}")

    @property
    def sync_percentage(self):
        if self.sync_progress_target > 0:
            return self.sync_progress_value / self.sync_progress_target * 100
        return 0
    
    def update_plats(self):
        """Recalculate and update recent and rarest platinums."""
        platinums = self.earned_trophy_entries.filter(earned=True, trophy__trophy_type='platinum')

        # Single aggregate for both max date and min earn rate (saves 2 queries)
        agg = platinums.aggregate(
            max_date=Max('earned_date_time'),
            min_rate=Min('trophy__trophy_earn_rate'),
        )

        max_date = agg['max_date']
        min_rate = agg['min_rate']

        if max_date is None:
            self.recent_plat = None
            self.rarest_plat = None
        else:
            self.recent_plat = platinums.filter(earned_date_time=max_date).first()
            self.rarest_plat = (
                platinums.filter(trophy__trophy_earn_rate=min_rate)
                .order_by('trophy__trophy_earn_rate').first()
                if min_rate is not None else None
            )

        self.save(update_fields=['recent_plat', 'rarest_plat'])

class FeaturedProfile(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE)
    priority = models.IntegerField(default=0, help_text='Higher = preferred for display')
    start_date = models.DateField(null=True, blank=True, help_text="Feature from this date")
    end_date = models.DateField(null=True, blank=True, help_text="Feature until this date")
    reason = models.CharField(max_length=100, blank=True, choices=[('admin_pick', 'Admin Pick'), ('top_week', 'Top of Week'), ('event', 'Event')])

    class Meta:
        ordering = ['-priority']


#: The `shovelware_status` values that DISQUALIFY a game -- the ONE definition of "this is shovelware",
#: read by `Game.is_shovelware` and by every queryset that filters on it.
#:
#: Note what is NOT here. `manually_cleared` means a human looked at a flagged game and said it was fine,
#: so under THIS rule it counts as clean; `clean` is merely the never-examined default.
#:
#: A STRICTER rule exists on purpose and must not be folded into this one. The community trophy tracker
#: counts only `status == 'clean'`, which also excludes the manually-cleared games, and
#: docs/features/community-trophy-tracker.md records that as deliberate: it is a daily celebration post,
#: so it takes the narrower reading. Two rules, two documented meanings. What this constant fixes is the
#: RE-TYPING of this particular tuple across the codebase, not the existence of a second policy.
SHOVELWARE_FLAGGED_STATUSES = ('auto_flagged', 'manually_flagged')


class Game(models.Model):
    np_communication_id = models.CharField(
        max_length=50, unique=True, blank=True, null=True
    )
    np_service_name = models.CharField(max_length=50, blank=True)
    trophy_set_version = models.CharField(max_length=10, blank=True)
    title_name = models.CharField(max_length=255)
    lock_title = models.BooleanField(default=False, help_text="Admin title override - won't be automatically updated.")
    title_detail = models.TextField(blank=True, null=True)
    title_image = models.URLField(blank=True, null=True)
    title_icon_url = models.URLField(blank=True, null=True)
    force_title_icon = models.BooleanField(default=False, help_text="Force displays to use the title icon instead of title image.")
    title_platform = models.JSONField(default=list, blank=True)
    has_trophy_groups = models.BooleanField(default=False)
    defined_trophies = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    # PROTECT, not SET_NULL: deleting a Concept that still has Games must fail loudly. SET_NULL orphaned
    # them silently (an admin delete skipped absorb() entirely, and a race between add_concept's
    # empty-check and its delete nulled any Game attached in between). Every legitimate path moves the
    # Games off first (absorb flows, cleanup_empty_concepts), so they never hit this.
    concept = models.ForeignKey('Concept', null=True, blank=True, on_delete=models.PROTECT, related_name='games')
    region = models.JSONField(default=list, blank=True)
    title_ids = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    played_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of profiles that have played the game (PP-specific).")
    # Denormalized community completion stats, recomputed nightly by recalc_earn_rates (same population as
    # played_count -- ALL ProfileGame rows -- so the four share one denominator). Surfaced on the game card.
    plats_earned_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of profiles that have earned this game's platinum.")
    full_completion_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of profiles at 100% completion (progress=100).")
    avg_completion = models.FloatField(default=0.0, help_text="Denormalized average of profiles' completion progress (0-100).")
    # The remaining two stats on the game-detail header row. These were the last live
    # aggregates on that page and both scaled with the game's popularity rather than its
    # size: total_earns counted EarnedTrophy across EVERY trophy in the game (players x
    # trophies rows, heap-fetched because `earned` is not covered by the trophy_id index),
    # which is the single most expensive query the anonymous game page could issue.
    # Recomputed nightly by recalc_earn_rates alongside the four above.
    total_earns_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of earned trophies across all of this game's trophies.")
    monthly_players_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of profiles that played this game in the last 30 days.")
    # Trending's signal, and the reason it is a SEPARATE column from monthly_players_count: this counts
    # owners who EARNED A TROPHY here in the window, not owners who merely launched it. On a trophy
    # site those differ -- booting a game and bouncing is not trending activity -- so the browse sort
    # would quietly change meaning if it read monthly_players_count instead. Costs nothing extra to
    # maintain: it is one more filtered Count on the ProfileGame GROUP BY recalc_earn_rates already
    # runs. Indexed because Trending ORDERS BY it across the whole filtered catalogue.
    monthly_earners_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of profiles that earned a trophy in this game in the last 30 days.")
    is_regional = models.BooleanField(default=False)
    region_lock = models.BooleanField(default=False, help_text="Admin region override lock - won't be automatically updated.")
    concept_lock = models.BooleanField(default=False, help_text="Admin concept override lock - won't be automatically updated.")
    concept_stale = models.BooleanField(default=False, help_text="Flag for concept re-lookup on next sync.")
    shovelware_status = models.CharField(
        max_length=20,
        choices=[
            ('clean', 'Clean'),
            ('auto_flagged', 'Auto-Flagged'),
            ('manually_flagged', 'Manually Flagged'),
            ('manually_cleared', 'Manually Cleared'),
        ],
        default='clean',
        help_text="Shovelware detection status. Manual statuses are never overwritten by auto-detection."
    )
    shovelware_lock = models.BooleanField(
        default=False,
        help_text="Admin lock: prevents auto-detection from changing this game's shovelware status."
    )
    trophy_groups_curated = models.BooleanField(
        default=False,
        help_text="Staff split this list's base group into curated DLC groups (pp001). Sync never "
                  "writes PSN's default back onto its trophies, never copies PSN's base count onto it "
                  "and keeps has_trophy_groups on. Set and cleared only by curated_group_service.",
    )
    shovelware_updated_at = models.DateTimeField(null=True, blank=True)
    is_obtainable= models.BooleanField(default=True)
    is_delisted = models.BooleanField(default=False)
    has_online_trophies = models.BooleanField(default=False)
    has_buggy_trophies = models.BooleanField(default=False)

    objects = GameManager()

    class Meta:
        indexes = [
            models.Index(fields=["np_communication_id", "title_name"], name="game_idx"),
            models.Index(fields=['played_count'], name='game_played_count_idx'),
            # Trending sorts on this across the catalogue before pagination. The other denormed
            # community stats are deliberately NOT indexed -- nothing orders by them, and every
            # index here is re-churned by the nightly full rewrite of these columns.
            # Plain, not DESC: Postgres scans a btree backwards, so an ascending index serves
            # `ORDER BY ... DESC` identically for a single column, and this matches
            # game_played_count_idx above (which is also ascending while its sorts are descending).
            models.Index(fields=['monthly_earners_count'], name='game_monthly_earners_idx'),
            models.Index(fields=['title_name'], name='game_title_idx'),
            GinIndex(fields=['title_platform'], name='game_platform_gin_idx'),
            models.Index(fields=['created_at'], name='game_created_idx'),
            models.Index(fields=['is_obtainable', 'title_platform'], name='game_obtainable_platform_idx'),
            models.Index(fields=['shovelware_status'], name='game_sw_status_idx'),
            models.Index(fields=['is_delisted'], name='game_delisted_idx'),
            models.Index(fields=['is_regional'], name='game_regional_idx'),
            models.Index(fields=['has_online_trophies'], name='game_online_trophies_idx'),
            models.Index(fields=['has_buggy_trophies'], name='game_buggy_trophies_idx'),
        ]
    
    def save(self, *args, **kwargs):
        if self.title_name:
            self.title_name = clean_game_title(self.title_name)
        super().save(*args, **kwargs)

    def add_concept(self, concept, force=False):
        """Assign this Game to a Concept (the migration-friendly version of
        the FK assignment).

        `concept_lock` is the admin's "don't let automated sync reassign this
        Game's concept" override. Live sync respects it by passing the
        default `force=False`. Staff-initiated paths (the `anchor_concepts`
        migration command and the `ConceptJoinReview` admin actions) pass
        `force=True` to override the lock, since the lock was meant to keep
        automation out, not to block deliberate migration moves.

        The lock guards an EXISTING assignment only. A locked Game with no
        concept (its concept was deleted out from under it: `Game.concept` is
        SET_NULL) must still accept one, or every placement path no-ops on it
        forever: sync_complete mints a stub per sync that never attaches, and
        the profile is forced onto the slow path on every sync.
        """
        if not concept:
            return
        if self.concept_lock and self.concept_id is not None and not force:
            return
        if self.concept == concept:
            if self.concept_stale:
                self.concept_stale = False
                self.save(update_fields=['concept_stale'])
            return
        old_concept = self.concept
        self.concept = concept
        self.concept_stale = False
        self.save(update_fields=['concept', 'concept_stale'])
        # Invalidate game page caches since concept data changed
        from django.core.cache import cache
        cache.delete(f"game:imageurls:{self.np_communication_id}")
        # Self-heal CTGs: if trophy groups were synced before the concept was
        # assigned (common for modern-platform games where sync_title_id runs
        # after sync_trophy_groups), back-fill ConceptTrophyGroups now so the
        # community section renders.
        if self.trophy_groups.exists() and not concept.concept_trophy_groups.exists():
            from trophies.services.concept_trophy_group_service import ConceptTrophyGroupService
            ConceptTrophyGroupService.sync_for_concept(concept)
        # Invalidate the target concept's title review: a new sibling game
        # might bring a PSN title variant that needs merging. Don't touch
        # title_lock — the admin's lock decision stands.
        if concept.title_reviewed_at is not None:
            concept.title_reviewed_at = None
            concept.save(update_fields=['title_reviewed_at'])
        if old_concept and old_concept.games.count() == 0:
            concept.merge_in(old_concept)
            from trophies.services.comment_service import CommentService
            from trophies.services.rating_service import RatingService
            CommentService.invalidate_cache(concept)
            RatingService.invalidate_cache(concept)
    
    @retry(stop=stop_after_attempt(3), wait=wait_fixed(0.5), retry=retry_if_exception_type(OperationalError))
    def add_title_id(self, title_id: str):
        if not title_id:
            return
        with transaction.atomic():
            game = Game.objects.select_for_update(nowait=True).get(pk=self.pk)
            if title_id not in game.title_ids:
                game.title_ids.append(title_id)
                game.save(update_fields=['title_ids'])
                self.title_ids = game.title_ids

    @property
    def is_shovelware(self):
        """Whether this game is flagged as shovelware (auto or manual).

        Reads the shared constant rather than repeating the tuple, so this property and the querysets
        that filter on the same rule cannot answer differently for one game.
        """
        return self.shovelware_status in SHOVELWARE_FLAGGED_STATUSES

    def get_total_defined_trophies(self):
        # Tolerate a missing/partial defined_trophies blob. It defaults to {} on the model, so indexing the
        # tiers directly raised KeyError and 500'd any page that summarises a not-yet-synced game.
        dt = self.defined_trophies or {}
        return sum(int(dt.get(tier) or 0) for tier in ('bronze', 'silver', 'gold', 'platinum'))

    def get_icon_url(self):
        if self.force_title_icon or not self.title_image:
            return self.title_icon_url
        return self.title_image

    @property
    def image_url(self):
        """Alias for get_icon_url() for template convenience."""
        return self.get_icon_url()

    def _display_image_url(self, igdb_size='cover_big'):
        """Internal helper for display_image_url* properties. The IGDB
        size is parameterized so share-card surfaces can request a
        higher-resolution variant; PSN fallback URLs are fixed strings
        and don't have a size knob.
        """
        if self.concept_id:
            igdb = self.concept.get_igdb_cover_url(size=igdb_size)
            if igdb:
                return igdb

        if self.force_title_icon:
            return self.title_icon_url or ''

        if self.concept_id:
            is_stub = self.concept.concept_id.startswith('PP_') if self.concept.concept_id else False
            if not is_stub and self.concept.concept_icon_url:
                return self.concept.concept_icon_url

        if self.title_image:
            return self.title_image

        return self.title_icon_url or ''

    @property
    def display_image_url(self):
        """Best cover-art URL for this game with the full fallback chain.

        Normal path (IGDB-first):
        1. Trusted IGDB cover (Concept.get_igdb_cover_url)
        2. PSN MASTER icon (Concept.concept_icon_url, skipped for PP_* stubs)
        3. PSN store art (Game.title_image)
        4. Generic PSN title icon (Game.title_icon_url)

        When force_title_icon is set (admin flag for games with bad PSN
        store art), PSN intermediate sources are skipped entirely: we try
        a trusted IGDB cover, otherwise fall straight to title_icon_url.
        """
        return self._display_image_url(igdb_size='cover_big')

    @property
    def display_image_url_large(self):
        """display_image_url variant that requests IGDB's `t_cover_big_2x`
        size (528x748) instead of `t_cover_big` (264x374). Same 3:4
        portrait aspect ratio — just at retina density. For surfaces that
        render the cover art larger than the default thumbnail, like the
        platinum share card. `t_720p` and `t_1080p` are 16:9 landscape
        and would distort/letterbox a portrait cover, so don't reach for
        them here. PSN fallback URLs are unchanged (PSN already serves
        large GAMEHUB art).
        """
        return self._display_image_url(igdb_size='cover_big_2x')

    @property
    def display_image_url_small(self):
        """display_image_url variant requesting IGDB's `t_cover_small_2x`
        (180x256) instead of `t_cover_big` (264x374). Same 3:4 portrait
        ratio. For surfaces that render MANY covers at thumbnail size --
        the challenge Hall of Fame board draws 25-26 of them per row.

        WHY THE `_2x` OF SMALL RATHER THAN `cover_small` ITSELF, which is
        the trap this exists to document. A phone is the HIGH-DPI case, so
        a 90x128 source looks comfortably big only at 1x. `cover_small`
        would be visibly soft on nearly every phone -- worst on the device
        class a smaller source is meant to help.

        THE TWO BOARDS ARE DIFFERENT SIZES, which an earlier version of
        this docstring got wrong by measuring one and describing both.
        A-Z is NINE squares across, Job Coverage is FIVE per shelf
        (`challenges.css`, `.pp-chero--az` / `--jobs .pp-chero__sq`):

            A-Z   32px at 375 -> 112px at the container cap
            jobs  60px at 375 ->  99px

        So the device-pixel demand spans ~97px (A-Z at 375 on a 3x phone)
        to ~225px (A-Z at the cap on a 2x desktop).

        180 IS THE DELIBERATE UNDER-SERVE, and the real figure is worth
        stating plainly: it covers a 3x phone on the jobs board (179)
        exactly, and is ~20% short of the A-Z board at desktop-retina.
        The only step up is `cover_big` (264), which would cover every
        case and surrender the whole 53% saving. A 1.25x upscale on a
        112px cell is the price; bandwidth on phones is what it buys.
        (An earlier version said "~10% short", which was derived from the
        wrong maximum -- the trade is twice what it claimed.)

        NOT FOR THE DETAIL PAGE. `.pp-csq-grid` renders 3-7 columns
        (3 / 4 at 640 / 6 at 768 / 7 at 1024), so its squares run ~109px
        at base, ~176px at the top of the 4-column band, and ~131px at
        1024 -- consistently larger than the hero's, and wanting
        `cover_big`. A density `srcset` would serve both properly, but
        the project has no precedent for one (`landing.html`'s is
        webp/png format switching, not resolution), so two named sizes
        stay the cheaper answer.

        PSN fallback URLs are unchanged -- they have no size knob, so a
        concept without a trusted IGDB match still serves full-size art.
        A partial win by construction, worth stating rather than finding.
        """
        return self._display_image_url(igdb_size='cover_small_2x')

    @property
    def has_cover_art(self):
        """True if display_image_url returns real cover art (IGDB/PSN), not
        just the generic title_icon_url fallback. Templates use this to
        choose object-cover vs object-contain styling.
        """
        if self.concept_id and self.concept.get_igdb_cover_url():
            return True
        if self.force_title_icon:
            return False
        if self.concept_id:
            is_stub = self.concept.concept_id.startswith('PP_') if self.concept.concept_id else False
            if not is_stub and self.concept.concept_icon_url:
                return True
        return bool(self.title_image)

    @property
    def page_players(self):
        """Players on this game's PAGE, each counted once (DS-08): the nightly distinct count across every
        list on the page, floored by this list's own live `played_count`. A page can never have fewer
        players than one of its lists, and the floor keeps a page that appeared since the last nightly run
        from reading 0. Callers that already hold `concept` (browse select_related) pay no query."""
        stored = self.concept.page_player_count if self.concept_id else 0
        return max(stored, self.played_count or 0)

    @property
    def platforms_display(self):
        """Format platforms for display: 'PS5, PS4' or 'PS5'."""
        if not self.title_platform:
            return 'Unknown'
        return ', '.join(self.title_platform)

    @classmethod
    def display_list_names(cls, games):
        """{np_communication_id: display name} for these lists -- the display_image_url of names.

        Why `title_name` alone cannot be the list's label: save() cleans it unconditionally, every
        sync rewrites it unless lock_title, and the IGDB CJK promotion replaces it and LOCKS the
        replacement -- so it is not reliably the list's own name, which is the entire point of a
        list label. Chain: freshest trophy_titles-source PSNTitleObservation raw name (Latin-script
        preference inside a 30-day window, see _pick_observed_name), display-cleaned HERE via
        clean_game_title (the raw stays raw in the table; cleaning is a render concern), falling
        back to title_name when nothing was observed or cleaning empties the string.

        BATCH-FIRST, one query for N games: the observation table's only index is the unique
        (np_communication_id, content_hash) btree, so the np `__in` read is indexed but a per-row
        property on a grid would N+1 it -- any grid surface MUST come through here. Coverage of the
        observation branch grows with every sync; the fallback carries the rest.
        """
        games = list(games)
        if not games:
            return {}
        observed = {}
        rows = PSNTitleObservation.objects.filter(
            np_communication_id__in=[g.np_communication_id for g in games],
            source='trophy_titles',
        ).exclude(title_name_raw='').values_list(
            'np_communication_id', 'title_name_raw', 'last_seen_at',
        )
        for np_id, raw_name, seen in rows:
            observed.setdefault(np_id, []).append((raw_name, seen))

        now = timezone.now()
        names = {}
        for game in games:
            raw = _pick_observed_name(observed.get(game.np_communication_id, []), now)
            cleaned = clean_game_title(raw) if raw else ''
            names[game.np_communication_id] = cleaned or game.title_name
        return names

    @property
    def display_list_name(self):
        """Single-row convenience over display_list_names -- costs one query; grids use the batch."""
        return type(self).display_list_names([self])[self.np_communication_id]

    @property
    def platform_release_date(self):
        """Earliest IGDB release date among the platforms this Game shipped on.

        Concept.release_date is the earliest PS release across ALL versions
        of the concept (e.g. a PS3 date for a PS5-only re-release), which
        is misleading on a per-Game detail page. This filters
        IGDBMatch.igdb_ps_release_dates to entries whose platform matches
        self.title_platform, prefers status=Released entries when present,
        and returns the earliest as a date. Falls back to
        concept.release_date when no platform-specific data is available.

        Requires `concept__igdb_match` to be prefetched/select_related on
        the caller's queryset, otherwise this triggers a query per Game.
        """
        fallback = self.concept.release_date if self.concept_id else None
        if not self.concept_id or not self.title_platform:
            return fallback

        igdb_match = getattr(self.concept, 'igdb_match', None)
        if igdb_match is None or not igdb_match.igdb_ps_release_dates:
            return fallback

        from trophies.services.igdb_service import (
            IGDB_RELEASE_STATUS_RELEASE,
            PLAT_TO_IGDB_ID,
        )

        wanted_ids = {
            PLAT_TO_IGDB_ID[p] for p in self.title_platform
            if p in PLAT_TO_IGDB_ID
        }
        if not wanted_ids:
            return fallback

        matches = [
            entry for entry in igdb_match.igdb_ps_release_dates
            if entry.get('platform') in wanted_ids and entry.get('date')
        ]
        if not matches:
            return fallback

        released = [
            e for e in matches
            if e.get('status') == IGDB_RELEASE_STATUS_RELEASE
        ]
        earliest = min(released or matches, key=lambda e: e['date'])
        try:
            return date.fromisoformat(earliest['date'])
        except (ValueError, TypeError):
            return fallback

    @property
    def controller_icon_set(self):
        """Which controller-icon asset set to render in roadmap markdown.

        Returns 'ps5' if the game ships on PS5, otherwise 'ps4' (covers PS4,
        PS3, Vita, and missing-platform fallbacks). Only the system-button
        glyphs (Share/Create, Options, Touchpad) actually differ between sets;
        face buttons, D-pad, triggers, and sticks are shared.
        """
        if self.title_platform and 'PS5' in self.title_platform:
            return 'ps5'
        return 'ps4'
    
    @property
    def regions_display(self):
        """Format regions for display"""
        if not self.is_regional:
            return 'Global'
        return ', '.join(self.region)

    @property
    def trophy_count_summary(self):
        """Format trophy counts: '32Total/8B/18S/5G/1P'."""
        if not self.defined_trophies:
            return '0 Trophies'

        total = self.get_total_defined_trophies()
        bronze = self.defined_trophies.get('bronze', 0)
        silver = self.defined_trophies.get('silver', 0)
        gold = self.defined_trophies.get('gold', 0)
        platinum = self.defined_trophies.get('platinum', 0)

        return f"{total}Total/{bronze}B/{silver}S/{gold}G/{platinum}P"

    def __str__(self):
        return self.title_name

class GameFamily(models.Model):
    """Groups related Concepts across generations/regions without merging them.

    Each Concept keeps its own comments, ratings, and checklists.
    GameFamily is a lightweight grouping layer for cross-gen unification.

    Keyed on IGDB id — one family per IGDB game. Creation is deterministic
    via `get_or_create(igdb_id=...)` during IGDB enrichment. Concepts that
    haven't matched IGDB yet are unfamilied; they join as matches come in.
    """
    canonical_name = models.CharField(max_length=255, db_index=True)
    igdb_id = models.IntegerField(unique=True, null=True, blank=True, db_index=True,
                                  help_text='IGDB game id this family maps to. Nullable to '
                                            'support admin-created families for edge cases IGDB '
                                            'does not cover; Unique when set.')
    # Denormalized "origin" fields — snapshot of the topmost canonical IGDB
    # ancestor (the entry that `igdb_id` keys on). Populated alongside
    # `canonical_name` in `_link_concept_to_family` whenever the recursive
    # resolver returns the canonical payload. Self-syncs on every
    # enrichment, so admin-edited `canonical_name` lives independently.
    origin_first_release_date = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text='First release date of the origin (topmost canonical) IGDB '
                  'entry. Used for the "Origin Release" sort on franchise / '
                  'company detail pages.'
    )
    origin_name = models.CharField(
        max_length=500, blank=True,
        help_text='IGDB name of the origin entry. Distinct from '
                  'canonical_name, which may be admin-edited.'
    )
    origin_cover_image_id = models.CharField(
        max_length=100, blank=True,
        help_text='IGDB cover image id for the origin entry. Used to '
                  'render the origin cover on family/lineage UI.'
    )
    origin_summary = models.TextField(
        blank=True,
        help_text='IGDB summary of the origin entry. Optional context for '
                  'family detail / lineage display.'
    )
    admin_notes = models.TextField(blank=True)
    is_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Game families"
        ordering = ['canonical_name']

    def save(self, *args, **kwargs):
        if self.canonical_name:
            self.canonical_name = clean_title_field(self.canonical_name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.canonical_name


class Concept(models.Model):
    concept_id = models.CharField(max_length=50, unique=True)
    unified_title = models.CharField(max_length=255, blank=True)
    title_lock = models.BooleanField(
        default=False,
        help_text=(
            "When True, PSN sync (`update_concept_english_fields`) will not "
            "overwrite `unified_title`. Set by admins who've manually merged a "
            "concept's title to the IGDB canonical (via `review_title_merges` "
            "or the admin), so subsequent regional sync passes don't regress "
            "the curated title back to the raw PSN titleName."
        ),
    )
    title_reviewed_at = models.DateTimeField(
        null=True, blank=True,
        help_text=(
            "Set by `review_title_merges` when an admin approves, leaves, or "
            "merges this concept's title. Distinct from title_lock: this flag "
            "only means 'already reviewed, don't re-surface', while title_lock "
            "means 'PSN sync can't touch this'. Cleared automatically by "
            "Game.add_concept when a new game joins the concept, so a fresh "
            "sibling title gets a re-review."
        ),
    )
    title_ids = models.JSONField(default=list, blank=True)
    franchises_locked = models.BooleanField(
        default=False,
        help_text=(
            "When True, IGDB refresh/enrichment will NOT wipe or rebuild this "
            "concept's Franchise/Collection links (ConceptFranchise rows), so "
            "manually-curated links and is_excluded / is_spinoff admin overrides "
            "survive every sync. Set by admins who've hand-tuned a concept's "
            "franchise/collection membership."
        ),
    )
    family = models.ForeignKey(
        GameFamily, null=True, blank=True, on_delete=models.SET_NULL, related_name='concepts'
    )
    publisher_name = models.CharField(max_length=255, blank=True)
    release_date = models.DateTimeField(null=True, blank=True)
    genres = models.JSONField(default=list, blank=True)
    subgenres = models.JSONField(default=list, blank=True)
    descriptions = models.JSONField(default=dict, blank=True)
    content_rating = models.JSONField(default=dict, blank=True)
    media = models.JSONField(default=dict, blank=True)
    bg_url = models.URLField(null=True, blank=True)
    concept_icon_url = models.URLField(null=True, blank=True)
    igdb_genres = models.JSONField(default=list, blank=True)
    igdb_themes = models.JSONField(default=list, blank=True)
    guide_slug = models.CharField(max_length=50, blank=True, null=True)
    guide_created_at = models.DateTimeField(null=True, blank=True)
    slug = models.SlugField(max_length=300, unique=True, blank=True, null=True)
    page_player_count = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Denormalized: distinct profiles across every trophy list on this concept's GAME PAGE "
            "(its trusted IGDB id's lists, else its own), so a hunter who owns two versions counts "
            "once. Concepts whose cards link the same page carry the same value. Nightly via "
            "recompute_tag_covers; read through Game.page_players, which floors it with live counts."
        ),
    )
    anchor_migration_completed_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text=(
            "Set when this Concept has been processed by the anchor_concepts "
            "migration (its identity has been resolved against a canonical IGDB "
            "id). Null means the Concept still needs migration. New Concepts "
            "created during a migration batch are stamped immediately because "
            "they are at canonical identity by construction."
        ),
    )
    anchor_migration_last_attempt_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text=(
            "Set every time the anchor_concepts migration touches this Concept "
            "(whether it succeeds, defers due to NO_MATCH, splits, collides, "
            "or hits any other terminal state). Combined with "
            "anchor_migration_completed_at, lets the admin distinguish "
            "'never attempted' from 'attempted but not anchored' — the latter "
            "are the concepts staff actually need to look at."
        ),
    )

    # Deleting refuses outside trophies.services.concept_merge (trophies/catalogue_guard.py).
    objects = GuardedDeleteQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=['concept_id'], name='concept_id_idx'),
            models.Index(fields=['unified_title'], name='concept_title_idx'),
            models.Index(fields=['publisher_name'], name='content_publisher_idx'),
            models.Index(fields=['release_date'], name='concept_release_date_idx'),
            models.Index(fields=['slug'], name='concept_slug_idx'),
            # Trigram GIN: serves substring (ILIKE '%q%') title search from the
            # universal nav-search typeahead, which a btree can't (leading wildcard).
            GinIndex(fields=['unified_title'], name='concept_title_trgm', opclasses=['gin_trgm_ops']),
        ]

    def delete(self, *args, **kwargs):
        require_delete_token(type(self), [self.pk])
        return super().delete(*args, **kwargs)

    def save(self, *args, **kwargs):
        if self.unified_title:
            self.unified_title = clean_title_field(self.unified_title)
        if not self.slug and self.unified_title:
            base_slug = slugify(self.unified_title)[:280]
            if not base_slug:
                base_slug = f"concept-{self.concept_id}"
            slug = base_slug
            counter = 1
            while Concept.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def get_igdb_cover_url(self, size='cover_big'):
        """IGDB cover URL if this concept has a trusted IGDB match, else None."""
        try:
            match = self.igdb_match
        except IGDBMatch.DoesNotExist:
            return None
        if match.is_trusted:
            return match.cover_url(size)
        return None

    def game_page_url(self):
        """THE concept Game page URL (Games/Trophy Lists IA slice 1) -- the one helper search,
        canonicals, sitemap and the identity chip all use, so the routing rule lives once.

        Page identity is the IGDB id: deliberately-split concepts sharing an igdb_id share one
        page, so a trusted match routes to /games/<igdb_id>/. The unmatched tail (PP_* stubs,
        PSN-only concepts) routes to /games/c/<concept_id>/, and the view 301s a concept URL to
        its igdb URL the moment the concept graduates to a trusted match.

        Callers rendering many concepts must select_related('igdb_match') (and defer
        raw_response, the house rule) or this walks the FK per row.
        """
        from django.urls import reverse

        match = getattr(self, 'igdb_match', None)
        if match is not None and match.is_trusted and match.igdb_id is not None:
            return reverse('game_page', kwargs={'igdb_id': match.igdb_id})
        return reverse('game_page_concept', kwargs={'concept_id': self.concept_id})

    def get_cover_url(self, size='cover_big'):
        """Return portrait cover art URL for display in square/portrait containers.

        Priority (IGDB-first, mirrors Game.display_image_url): trusted IGDB cover
        -> PSN MASTER icon (`concept_icon_url`, skipped for `PP_*` stubs).
        `bg_url` is deliberately excluded from this chain because it's
        landscape art (GAMEHUB_COVER_ART) and crops badly in portrait/square
        containers; callers that need a landscape image should use
        `landscape_url` / `get_landscape_url` (e.g. share-card backdrops).

        Stub concepts (PP_*) have `concept_icon_url` copied from the source
        game's `title_icon_url` at creation, so returning it would be
        equivalent to falling all the way through to the generic icon. Skip
        that step for stubs; IGDB may still exist if the stub was enriched.
        """
        igdb = self.get_igdb_cover_url(size)
        if igdb:
            return igdb
        is_stub = self.concept_id.startswith('PP_') if self.concept_id else False
        if not is_stub and self.concept_icon_url:
            return self.concept_icon_url
        return None

    @property
    def cover_url(self):
        """Template-friendly cover art URL (default size)."""
        return self.get_cover_url()

    @property
    def igdb_cover_url(self):
        """Template-friendly IGDB cover URL (trusted matches only, default size)."""
        return self.get_igdb_cover_url()

    def landscape_urls(self, limit=5, artwork_size='1080p', screenshot_size='screenshot_big'):
        """Ordered, deduped landscape image URLs for a banner / hover carousel.

        Priority: a trusted IGDB match's screenshots (in-game shots -- the consistent, preferred
        source) -> its artworks -> PSN `bg_url` (GAMEHUB art) as a LAST-RESORT fallback so concepts
        with no IGDB match still render a banner instead of going blank. IGDB leads because its
        imagery is consistent per game entry, whereas PSN art varies wildly by platform (PS3 games
        often have none, and a concept can span PS3/PS4/PS5). Reads only the `igdb_*_image_ids`
        columns, never `raw_response`. Returns [] when there is no landscape media at all.
        """
        urls = []
        try:
            match = self.igdb_match
        except IGDBMatch.DoesNotExist:
            match = None
        if match and match.is_trusted:
            urls.extend(match.screenshot_urls(size=screenshot_size))
            urls.extend(match.artwork_urls(size=artwork_size))
        if self.bg_url:
            urls.append(self.bg_url)   # PSN GAMEHUB art -- last-resort fallback, not preferred
        out, seen = [], set()
        for u in urls:
            if u and u not in seen:
                seen.add(u)
                out.append(u)
                if len(out) >= limit:
                    break
        return out

    def get_landscape_url(self, artwork_size='1080p', screenshot_size='screenshot_big'):
        """The single best landscape image (the first of `landscape_urls`), or None. The
        landscape counterpart to `get_cover_url` (which is portrait-only); see `landscape_urls`
        for the full priority chain."""
        urls = self.landscape_urls(limit=1, artwork_size=artwork_size, screenshot_size=screenshot_size)
        return urls[0] if urls else None

    @property
    def landscape_url(self):
        """Template-friendly landscape banner URL (default sizes)."""
        return self.get_landscape_url()

    @staticmethod
    def default_stub_title(game):
        """The `<title> (<platforms>)` name a PP_* stub takes from its Game. One rule, shared by
        stub creation and `repair_blank_titles`, which renames the stubs a blank title produced."""
        platforms = ', '.join(game.title_platform) if game.title_platform else 'Unknown'
        return f"{game.title_name} ({platforms})"

    @classmethod
    def create_default_concept(cls, game):
        """Create a stub Concept for games that couldn't be looked up via PSN API.

        Uses a Redis atomic counter for unique ID generation. Falls back to
        DB-based max+1 with retries if the counter isn't initialized.
        """
        from trophies.util_modules.cache import redis_client

        counter_key = "pp_concept_counter"

        # Initialize counter from DB if it doesn't exist yet
        if not redis_client.exists(counter_key):
            max_counter = (
                cls.objects
                .filter(concept_id__startswith='PP_')
                .annotate(numeric_suffix=Cast(Substr('concept_id', 4), output_field=IntegerField()))
                .aggregate(max_val=Max('numeric_suffix'))
            )['max_val'] or 0
            # SET NX to avoid overwriting if another worker initialized it first
            redis_client.set(counter_key, max_counter, nx=True)

        for attempt in range(5):
            next_id = redis_client.incr(counter_key)
            try:
                return cls.objects.create(
                    concept_id=f"PP_{next_id}",
                    unified_title=cls.default_stub_title(game),
                    concept_icon_url=game.title_icon_url or None,
                )
            except IntegrityError:
                if attempt == 4:
                    raise

    def merge_in(self, other):
        """Absorb `other` into this Concept, then delete it. Returns whether it was deleted.

        Callers check `other` is empty first, but nothing locks it between that check and the absorb,
        so a Game can attach in between. The delete is the merge exemption of the catalogue delete guard
        (`concept_merge.exempt_delete`), which locks `other` and rechecks that it has no games: if one
        attached, `other` is no longer orphaned and is kept, logged, rather than raising into a sync job
        whose own reassignment has already saved. absorb() is not transactional (and swallows an error
        inside without a savepoint), so it cannot be wrapped in an atomic block to roll the merge back; the
        absorbed social data stays on this Concept, where nothing is lost.
        """
        from trophies.services.concept_merge import DeletionRefused, Exemption, exempt_delete

        self.absorb(other)
        try:
            exempt_delete(other, Exemption.MERGE_IN, survivor=self)
        except Concept.DoesNotExist:
            # Two syncs emptied the same concept and both merged it; the other one deleted it first.
            logger.info(f"Concept {other.concept_id} was already deleted by a concurrent merge")
            return False
        except DeletionRefused as refused:
            logger.warning(
                f"Concept {other.concept_id} was not deleted after merging into {self.concept_id}; kept it "
                f"({refused.blockers})"
            )
            return False
        return True

    def absorb(self, other):
        """Migrate all related data from another concept to this one before deletion.

        IMPORTANT: When adding new models with FK/M2M to Concept, update this method.
        See CLAUDE.md for the full list of currently handled relationships.
        """
        if other == self:
            return

        # Comments (concept-level, trophy-level, checklist-level). Comments
        # FK Concept directly (trophy_id/checklist_id are plain ints, not a
        # CTG FK) so a bulk concept re-point is safe.
        other.comments.update(concept=self)

        # ConceptTrophyGroups: merge by trophy_group_id, re-point unique ones.
        # MUST run before ratings, roadmaps, and reviews so all three can
        # re-point onto the surviving CTG. Duplicate CTGs (a trophy_group_id
        # self already has) are LEFT on 'other' and cascade-delete when
        # 'other' is removed — so anything still FK'd to them (ratings,
        # reviews; both on_delete=CASCADE) MUST be moved onto self's
        # equivalent CTG first, or it gets silently cascade-deleted.
        existing_ctg_ids = set(
            self.concept_trophy_groups.values_list('trophy_group_id', flat=True)
        )
        for ctg in other.concept_trophy_groups.all():
            if ctg.trophy_group_id not in existing_ctg_ids:
                ctg.concept = self
                ctg.save(update_fields=['concept'])

        # Surviving CTG per trophy_group_id on self (post-merge). Ratings and
        # reviews re-point their concept_trophy_group onto these. Without this
        # they keep pointing at other's doomed duplicate CTG and ride its
        # cascade-delete into oblivion (the historical review/rating loss
        # bug). Also note: dedup below keys on trophy_group_id, NOT the CTG
        # primary key — self and other each have their own CTG row per
        # trophy_group_id, so a PK-based key never matched across concepts
        # and every cross-concept duplicate slipped through (then died on
        # the cascade anyway).
        surviving_ctg_by_group_id = {
            ctg.trophy_group_id: ctg
            for ctg in self.concept_trophy_groups.all()
        }

        # Stage trophy-group members (Stage.trophy_groups M2M). A CTG that moved above carries its
        # stages with it; the ones still on 'other' are the doomed duplicates, and their stage rows
        # would ride the cascade, silently dropping the group from its badge stage. Move each onto
        # the surviving CTG for the same trophy_group_id (add() skips a stage that already has it).
        for ctg in other.concept_trophy_groups.prefetch_related('stages'):
            target_ctg = surviving_ctg_by_group_id[ctg.trophy_group_id]
            for stage in ctg.stages.all():
                stage.trophy_groups.add(target_ctg)
                stage.trophy_groups.remove(ctg)

        # Ratings: re-point onto the surviving concept + equivalent CTG,
        # deduped by (profile, trophy_group_id). concept_trophy_group is
        # nullable here (null = base-game rating); null-CTG rows move safely
        # with a concept-only re-point since no CTG cascade touches them.
        existing_rating_keys = set(
            self.user_ratings.values_list(
                'profile_id', 'concept_trophy_group__trophy_group_id'
            )
        )
        for rating in other.user_ratings.select_related('concept_trophy_group').all():
            group_id = (
                rating.concept_trophy_group.trophy_group_id
                if rating.concept_trophy_group_id else None
            )
            key = (rating.profile_id, group_id)
            if key in existing_rating_keys:
                continue  # self already has this user's rating for this group
            if group_id is None:
                rating.concept = self
                rating.save(update_fields=['concept'])
            else:
                target_ctg = surviving_ctg_by_group_id.get(group_id)
                if target_ctg is None:
                    continue
                rating.concept = self
                rating.concept_trophy_group = target_ctg
                rating.save(update_fields=['concept', 'concept_trophy_group'])
            existing_rating_keys.add(key)

        # Roadmaps: per-CTG. For each source roadmap, re-point its CTG to the
        # equivalent surviving CTG on self (matched by trophy_group_id) and
        # move the roadmap to self. If self already has a roadmap for that
        # CTG the source one is left in place to cascade-delete with `other`.
        target_ctgs_by_group_id = {
            ctg.trophy_group_id: ctg
            for ctg in self.concept_trophy_groups.all()
        }
        existing_roadmap_ctg_ids = set(
            self.roadmaps.values_list('concept_trophy_group_id', flat=True)
        )
        for source_roadmap in other.roadmaps.select_related('concept_trophy_group').all():
            target_ctg = target_ctgs_by_group_id.get(
                source_roadmap.concept_trophy_group.trophy_group_id
            )
            if target_ctg is None:
                # No equivalent CTG on self — let the source roadmap cascade
                # away with `other`.
                continue
            if target_ctg.id in existing_roadmap_ctg_ids:
                # Self already covers this CTG — keep self's, drop source's
                # via cascade.
                continue
            source_roadmap.concept = self
            source_roadmap.concept_trophy_group = target_ctg
            source_roadmap.save(update_fields=['concept', 'concept_trophy_group'])
            existing_roadmap_ctg_ids.add(target_ctg.id)

        # Reviews: re-point onto the surviving concept + equivalent CTG,
        # deduped by (profile, trophy_group_id). concept_trophy_group is
        # non-null and on_delete=CASCADE, so it MUST be moved off other's
        # doomed duplicate CTG or the review cascade-deletes with 'other'.
        existing_review_keys = set(
            self.reviews.values_list(
                'profile_id', 'concept_trophy_group__trophy_group_id'
            )
        )
        for review in other.reviews.select_related('concept_trophy_group').all():
            group_id = review.concept_trophy_group.trophy_group_id
            key = (review.profile_id, group_id)
            if key in existing_review_keys:
                continue  # self already has this user's review for this group
            target_ctg = surviving_ctg_by_group_id.get(group_id)
            if target_ctg is None:
                continue
            review.concept = self
            review.concept_trophy_group = target_ctg
            review.save(update_fields=['concept', 'concept_trophy_group'])
            existing_review_keys.add(key)

        # Checklists
        other.checklists.update(concept=self)

        # Featured guides
        other.featured_entries.update(concept=self)

        # Badge most_recent_concept
        other.most_recent_for_badges.update(most_recent_concept=self)

        # Stages M2M
        for stage in other.stages.all():
            stage.concepts.add(self)
            stage.concepts.remove(other)

        # ConceptBundle membership (per-bundle M2M)
        for bundle in other.bundles.all():
            if not bundle.concepts.filter(pk=self.pk).exists():
                bundle.concepts.add(self)
            bundle.concepts.remove(other)

        # Contract home membership needs NO handling now: a Contract is keyed on the raw IGDB
        # id, so a concept's contract is DERIVED from its IGDBMatch (which migrates above, gated
        # on inherit_match). ContractMembership was removed with the igdb-keyed rework.

        # PSN concept data: re-point EVERY row, no dedup, no winner-picking.
        #
        # Deliberately unlike the IGDB branch below, and the asymmetry is the point. IGDB enrichment
        # is a deterministic projection of ONE match, so merging two concepts' worth would stack two
        # different games' companies and genres -- hence the `inherit_match` gate that drops the
        # source's when the survivor has its own. PSN rows are INDEPENDENT storefront entries, and one
        # concept legitimately has several (regional variants, editions) -- which is why `title_ids`
        # merges rather than choosing. Keyed on (psn_concept_id, country), and `concept` is not part
        # of that key, so re-pointing cannot collide.
        #
        # Dropping one here would be the exact data loss these tables were added to stop.
        #
        # GUARDED, unlike its neighbours, for one specific reason: absorb() is NOT wrapped in a
        # transaction and neither is its caller (`add_concept` -> absorb -> delete; see
        # docs/architecture/concept-model.md). Everything above this line has already COMMITTED by the
        # time we get here. If this raised -- the realistic trigger being a worker booting new code
        # before `migrate` has created the table during a rolling deploy -- the branches below would
        # be skipped and `other.delete()` would never run, leaving half-migrated relations and an
        # orphan Concept, silently. A capture table that nothing reads must not be able to do that to
        # a merge, so a failure here costs the association and nothing else.
        try:
            other.psn_data.update(concept=self)
        except Exception:
            logger.exception(
                "Failed to re-point PSN concept data from %s to %s; the merge continues",
                other.concept_id, self.concept_id,
            )

        # ContractBundle satisfier membership (per-bundle M2M): move other's links to self.
        for cbundle in other.contract_bundles.all():
            if not cbundle.concepts.filter(pk=self.pk).exists():
                cbundle.concepts.add(self)
            cbundle.concepts.remove(other)

        # GameFamilyProposal M2M removed — proposal model deleted in Phase 2.6.
        # Genre challenge/bonus slots removed — Challenge system retired (Lane 2 teardown).

        # GameFamily — inherit if this concept doesn't have one
        if other.family and not self.family:
            self.family = other.family
            self.save(update_fields=['family'])

        # StageCompletionEvent concept references
        StageCompletionEvent.objects.filter(concept=other).update(concept=self)

        # ConceptJoinReview.proposed_concept: re-point pending reviews that
        # targeted the absorbed concept to the survivor. The `game` OneToOne
        # is already safe (games move out before absorb runs, and each
        # join_review travels with its Game), but proposed_concept is
        # on_delete=SET_NULL and would silently null on other.delete().
        # Admin approve actions fall back to the IGDB ids, but the pointer
        # is useful context and shouldn't vanish. related_name='+' so we
        # query the model directly rather than via a reverse accessor.
        ConceptJoinReview.objects.filter(proposed_concept=other).update(proposed_concept=self)

        # ConceptSplitEvent: move parent/child references to the surviving concept.
        # The audit event's semantic meaning is preserved; whichever concept
        # ultimately represents the data carries the history.
        ConceptSplitEvent.objects.filter(parent_concept=other).update(parent_concept=self)
        for event in other.splits_as_child.all():
            event.child_concepts.add(self)
            event.child_concepts.remove(other)

        # IGDB-derived enrichment (companies, genres, themes, engines,
        # franchises) is a deterministic projection of a concept's IGDBMatch,
        # NOT independent data — it must travel WITH the match. `self` keeps
        # its own match when it has one (discarding `other`'s), so in that
        # case `other`'s enrichment describes a DIFFERENT IGDB game and must
        # be dropped (it cascade-deletes with `other`). Carrying it across
        # was the re-anchor bug: re-pointing an erroneously-matched concept
        # left the survivor showing both matches' developers/genres/etc.
        # Only when `self` has no match of its own (and therefore inherits
        # `other`'s below) do we move `other`'s enrichment rows along with it.
        inherit_match = hasattr(other, 'igdb_match') and not hasattr(self, 'igdb_match')

        if inherit_match:
            # ConceptCompany: move to target, merge roles on duplicates
            existing_ccs = {
                cc.company_id: cc for cc in self.concept_companies.all()
            }
            for cc in other.concept_companies.all():
                if cc.company_id in existing_ccs:
                    existing = existing_ccs[cc.company_id]
                    existing.is_developer = existing.is_developer or cc.is_developer
                    existing.is_publisher = existing.is_publisher or cc.is_publisher
                    existing.is_porting = existing.is_porting or cc.is_porting
                    existing.is_supporting = existing.is_supporting or cc.is_supporting
                    existing.save(update_fields=[
                        'is_developer', 'is_publisher', 'is_porting', 'is_supporting',
                    ])
                else:
                    cc.concept = self
                    cc.save(update_fields=['concept'])

            # ConceptGenre: move to target, skip duplicates
            existing_genre_ids = set(
                self.concept_genres.values_list('genre_id', flat=True)
            )
            for cg in other.concept_genres.all():
                if cg.genre_id not in existing_genre_ids:
                    cg.concept = self
                    cg.save(update_fields=['concept'])

            # ConceptTheme: move to target, skip duplicates
            existing_theme_ids = set(
                self.concept_themes.values_list('theme_id', flat=True)
            )
            for ct in other.concept_themes.all():
                if ct.theme_id not in existing_theme_ids:
                    ct.concept = self
                    ct.save(update_fields=['concept'])

            # ConceptEngine: move to target, skip duplicates
            existing_engine_ids = set(
                self.concept_engines.values_list('engine_id', flat=True)
            )
            for ce in other.concept_engines.all():
                if ce.engine_id not in existing_engine_ids:
                    ce.concept = self
                    ce.save(update_fields=['concept'])

            # ConceptFranchise: move to target. On duplicate franchise links,
            # `is_excluded` and `is_spinoff` each survive if EITHER side has
            # them set (curator decisions should never be silently lost on
            # merge). NOTE: this protection only applies inside the
            # `inherit_match=True` branch; the re-anchor case (above) drops
            # `other`'s enrichment entirely with the discarded match, including
            # any curator-set exclusions on `other`'s links. That's
            # architecturally consistent (the re-anchored match describes a
            # DIFFERENT IGDB game, so its curation is no longer meaningful),
            # but admins doing concept merges across mismatched matches need
            # to be aware they can lose `other`'s curation in that path.
            existing_links = {
                cf.franchise_id: cf for cf in self.concept_franchises.all()
            }
            for cf in other.concept_franchises.all():
                survivor = existing_links.get(cf.franchise_id)
                if survivor is None:
                    cf.concept = self
                    cf.save(update_fields=['concept'])
                    continue
                stale = []
                if cf.is_excluded and not survivor.is_excluded:
                    survivor.is_excluded = True
                    stale.append('is_excluded')
                if cf.is_spinoff and not survivor.is_spinoff:
                    survivor.is_spinoff = True
                    stale.append('is_spinoff')
                if stale:
                    survivor.save(update_fields=stale)

            # Inherit the franchises lock ONLY here, where `other`'s curated links
            # actually migrate to the survivor. In the re-anchor case (inherit_match
            # is False) other's links are dropped with its match, so the survivor
            # must NOT lock its own auto-generated links.
            if other.franchises_locked and not self.franchises_locked:
                self.franchises_locked = True
                self.save(update_fields=['franchises_locked'])

            # IGDBMatch: target lacks one, so inherit source's.
            other.igdb_match.concept = self
            other.igdb_match.save(update_fields=['concept'])
            # Propagate the anchor stamp with the match: Contract membership is DERIVED from
            # (anchor_migration_completed_at + igdb_match), so inheriting the match without the
            # anchor flag would silently drop the survivor from its Contract when an ANCHORED
            # concept is absorbed into an un-anchored survivor.
            if other.anchor_migration_completed_at and not self.anchor_migration_completed_at:
                self.anchor_migration_completed_at = other.anchor_migration_completed_at
                self.save(update_fields=['anchor_migration_completed_at'])

        # Merge title_ids
        for tid in other.title_ids:
            if tid not in self.title_ids:
                self.title_ids.append(tid)
        if other.title_ids:
            self.save(update_fields=['title_ids'])

        # Game list entries (gamelists.GameListItem -> Concept, added 2026-09 when the rebuilt lists
        # moved from Game keying to Concept keying).
        #
        # DELIBERATELY LAST. absorb() is not transactional, so a branch that raises commits
        # everything above it, skips everything below it, and stops the caller's `other.delete()` --
        # leaving a half-migrated orphan Concept. That risk is real here and not theoretical:
        # `gamelists` is a new app, so during a rolling deploy a worker running new code before
        # `migrate` has created the table raises `ProgrammingError` on the first query below. The
        # PSN branch above answers the same risk by swallowing, which is right for a capture table
        # nothing reads and wrong for hand-curated user content -- so this one is positioned instead
        # of silenced. A raise here costs only the list re-point.
        #
        # Re-pointed rather than left to cascade, because a cascade deletes a hunter's curation: they
        # added a game to their backlog and a catalogue merge they never saw would remove it.
        #
        # The dedup cannot be a bare `.update()`: a list may already hold the SURVIVOR, and
        # `unique(game_list, concept)` would then raise mid-merge. A subquery rather than a
        # materialized set of ids, both to keep it one statement and to narrow the window in which a
        # hunter adding the survivor between the read and the write reintroduces that collision.
        from gamelists.models import GameList, GameListItem

        # ONLY the lists that actually lose a row. A list holding just `other` has its entry
        # re-pointed and nothing deleted, so its positions stay dense and its count is unchanged --
        # walking it would be pure work. Collecting every list holding EITHER concept meant a popular
        # concept dragged thousands of untouched lists through a full re-walk.
        #
        # `unique(game_list, concept)` bounds this to exactly ONE deletion per colliding list, which
        # is what makes the repair below a single shift rather than a renumber.
        collisions = list(
            GameListItem.objects
            .filter(concept=other,
                    game_list_id__in=GameListItem.objects.filter(concept=self).values('game_list_id'))
            .values_list('game_list_id', 'position')
        )
        GameListItem.objects.filter(
            pk__in=GameListItem.objects.filter(
                concept=other,
                game_list_id__in=GameListItem.objects.filter(concept=self).values('game_list_id'),
            ).values('pk')
        ).delete()
        GameListItem.objects.filter(concept=other).update(concept=self)

        # Both denormalized invariants have to be restored, and neither is optional. `game_count` is
        # what the browse grid shows and sorts on, and a drop above leaves it high FOREVER (nothing
        # recomputes it, and the service's own decrements can never bring an inflated counter back
        # down past zero). Positions are consumed as dense by the cover prefetch, so the hole a drop
        # leaves shows three covers on a four-game list.
        #
        # SET-BASED, because this runs inside `Game.add_concept()` and therefore inside SYNC. The
        # first version materialized every row of every touched list and issued one `save()` per
        # shifted item: removing position 0 of a 50,000-item list was ~50,000 UPDATE statements in
        # the sync path, and a list can hold up to `gamelists.MAX_ITEMS_PER_LIST` rows. Exactly the shape
        # CLAUDE.md's whale rule forbids, in the worst place to put it.
        #
        # One shift per colliding list -- the same single-decrement `remove_concept` already uses --
        # and one COUNT-driven statement for every count, rather than a query per list.
        for game_list_id, gap in collisions:
            GameListItem.objects.filter(game_list_id=game_list_id, position__gt=gap).update(
                position=F('position') - 1)

        if collisions:
            GameList.objects.filter(pk__in={lid for lid, _ in collisions}).update(
                game_count=Coalesce(
                    Subquery(
                        GameListItem.objects.filter(game_list=OuterRef('pk'))
                        .values('game_list').annotate(c=Count('pk')).values('c')[:1]
                    ),
                    0,
                )
            )

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(0.5), retry=retry_if_exception_type(OperationalError))
    def add_title_id(self, title_id: str):
        if not title_id:
            return
        with transaction.atomic():
            concept = Concept.objects.select_for_update(nowait=True).get(pk=self.pk)
            if title_id not in concept.title_ids:
                concept.title_ids.append(title_id)
                concept.save(update_fields=['title_ids'])
                self.title_ids = concept.title_ids

    def update_media(self, media, icon_url, bg_url):
        if media:
            self.media = media
            self.concept_icon_url = icon_url
            self.bg_url = bg_url
            self.save(update_fields=['media', 'concept_icon_url', 'bg_url'])
    
    def update_release_date(self, date):
        if date:
            from django.utils.dateparse import parse_datetime, parse_date
            if isinstance(date, str):
                parsed = parse_datetime(date) or parse_date(date)
                if parsed is None:
                    logger.warning(f"Could not parse release_date '{date}' for concept {self.concept_id}")
                    return
                if not hasattr(parsed, 'hour'):
                    # parse_date returns a date, convert to datetime
                    from datetime import datetime, timezone as dt_tz
                    parsed = datetime.combine(parsed, datetime.min.time(), tzinfo=dt_tz.utc)
                date = parsed
            self.release_date = date
            self.save(update_fields=['release_date'])
    
    def has_user_earned_platinum(self, profile):
        platinum_trophies = Trophy.objects.filter(game__concept=self, trophy_type='platinum')
        return EarnedTrophy.objects.filter(profile=profile, trophy__in=platinum_trophies, earned=True).exists()

    def get_community_averages(self):
        """
        Calculate community rating averages for this game concept.

        Delegates to RatingService for actual logic.
        Maintained for backward compatibility.

        Returns:
            dict or None: Rating averages dictionary, or None if no ratings
        """
        from trophies.services.rating_service import RatingService
        return RatingService.get_community_averages(self)

    def __str__(self):
        return self.unified_title or self.concept_id

class TitleID(models.Model):
    """One PSN title ID (a product SKU, e.g. `PPSA03208_00`) and where it is sold.

    Two region sources, kept apart because they answer different questions (see
    docs/architecture/trophy-list-regions.md). `region` is the 2-letter content-id PREFIX, which names
    the account the product is published under; it is the only signal for a title ID no storefront
    sells any more. `store_regions` is the set of storefronts that sell this exact title ID, filled by
    the store walk, and is the truth whenever it has an answer.
    """
    REGION_SOURCE_DATASET = 'dataset'
    REGION_SOURCE_CHOICES = [
        (REGION_SOURCE_DATASET, 'andshrew PlayStation-Titles dataset'),
        ('', 'Unknown (auto-created, or written by sync before 2026-10)'),
    ]

    title_id = models.CharField(max_length=50, unique=True)
    platform = models.CharField(max_length=10)
    region = models.CharField(max_length=10, blank=True)
    region_source = models.CharField(
        max_length=10, blank=True, default='', choices=REGION_SOURCE_CHOICES,
        help_text="Where `region` came from. Only a dataset prefix is trusted: sync used to write the "
                  "US store's answer here, which named the store asked, not the title.",
    )
    store_regions = models.JSONField(
        default=list, blank=True,
        help_text="Region codes of the storefronts that sell this exact title ID (empty: sold nowhere).",
    )
    store_checked_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When every storefront last answered for this title ID. Null: never walked.",
    )

    class Meta:
        indexes = [
            models.Index(fields=['title_id'], name='title_id_idx'),
            models.Index(fields=['region'], name='title_region_idx'),
        ]

    def __str__(self):
        return self.title_id

class UserConceptRating(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='concept_ratings')
    concept = models.ForeignKey(Concept, on_delete=models.CASCADE, related_name='user_ratings')
    concept_trophy_group = models.ForeignKey(
        'ConceptTrophyGroup', null=True, blank=True, on_delete=models.CASCADE,
        related_name='user_ratings',
        help_text="Null = base game rating (backward compatible). Set = DLC-specific rating."
    )
    difficulty = models.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(10)], help_text='Platinum Difficulty rating (1-10)')
    grindiness = models.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(10)], help_text='Platinum grindiness rating (1-10)')
    hours_to_platinum = models.PositiveIntegerField(help_text='Estimated hours to achieve platinum.')
    fun_ranking = models.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(10)], help_text='Fun ranking for the platinum (1-10)')
    overall_rating = models.FloatField(validators=[MinValueValidator(0.5), MaxValueValidator(5.0)], help_text="Overall game rating (1-5 stars)")
    # The one DIRECTIVE field. Every score above describes what the platinum was LIKE; none of them says
    # whether anyone else should do it, which is the question a trophy site exists to answer. The archived
    # Review model carried `recommended` (a bool) and archiving reviews took it with it; this restores it.
    #
    # THREE values, and the middle one is the reason the field exists at all: a platinum can be a bad
    # experience attached to a game worth playing, and no single yes/no can say that.
    #
    # A fourth ("only for the trophy" -- a bad game with an easy platinum) was built and then dropped,
    # because these two fields already say it together: the STARS rate the game and the RECOMMENDATION
    # rates the platinum, so a shovelware plat is "Do it" at 1.5 stars. Splitting that across two controls
    # is what makes three enough.
    #
    # Deliberately NOT called `verdict`: `rating_verdict` (and its `verdictOf` JS twin, and
    # `.gd-cond__verdict` / `.pp-rcard__verdict`) already mean the plain-language WORDS for
    # difficulty/grind/fun ("Brutal", "A blast"). Two unrelated things under one name is a permanent tax.
    #
    # `blank=True` keeps every pre-existing row valid and makes `recommendation=''` the "needs one"
    # predicate the wizard queues on. The REQUIREMENT lives in UserConceptRatingForm, which every server
    # write path goes through -- permissive model, strict form.
    RECOMMENDATIONS = [
        ('worth_it', 'Do it'),
        ('good_game_bad_plat', 'Good game, tough plat'),
        ('skip', 'Skip it'),
    ]
    #: The same three for a trophy set with NO platinum in it -- every DLC pack, and the games that never
    #: had one. Only the middle option changes, because it is the only one that NAMES the thing that was
    #: rough; "Do it" and "Skip it" are about the set either way.
    #:
    #: Two lists rather than a format string, so the wording of an answer is always a literal you can read
    #: and grep. The VALUES are identical, which is what lets `choices` stay on the platinum list -- the
    #: field validates the value and never the label, so this needs no migration and no second column.
    RECOMMENDATIONS_NO_PLAT = [
        ('worth_it', 'Do it'),
        ('good_game_bad_plat', 'Good game, tough trophies'),
        ('skip', 'Skip it'),
    ]
    #: The same three again, worded for a PILL rather than a form option. The middle answer is the only
    #: one that was ever long, and its full phrasing exists because the form is asking a question --
    #: "Good game, tough plat" is an answer you pick. On a share card it is a label you read at a glance
    #: beside four "N/10" figures, where the phrase forced the verdict onto its own line and, on a card
    #: that also carried a quick take and a badge band, pushed the game's title clean off the top.
    #:
    #: A third list rather than truncation, for the reason the two above are lists: the wording of an
    #: answer stays a literal you can read and grep, instead of a phrase the renderer happens to cut.
    RECOMMENDATIONS_SHORT = [
        ('worth_it', 'Do it'),
        ('good_game_bad_plat', 'Tough Plat'),
        ('skip', 'Skip it'),
    ]
    RECOMMENDATIONS_SHORT_NO_PLAT = [
        ('worth_it', 'Do it'),
        ('good_game_bad_plat', 'Tough 100%'),
        ('skip', 'Skip it'),
    ]

    @classmethod
    def recommendation_choices(cls, has_platinum=True):
        """The three answers, worded for a set that does or does not end in a platinum."""
        return cls.RECOMMENDATIONS if has_platinum else cls.RECOMMENDATIONS_NO_PLAT

    def recommendation_label(self, has_platinum=True):
        """This rating's answer, worded for its set.

        Use this rather than `get_recommendation_display` anywhere the caller knows whether a platinum is
        involved -- which is everywhere that renders a specific game. `get_recommendation_display` cannot
        know, so it always says "platinum", which is wrong on a DLC pack.
        """
        return dict(self.recommendation_choices(has_platinum)).get(self.recommendation, '')

    def recommendation_short_label(self, has_platinum=True):
        """This rating's answer worded for a PILL -- what the share card renders.

        Same values, shorter words. Only the middle answer differs from `recommendation_label`; "Do
        it" and "Skip it" are already as short as they get, which is why the card can sit them in a
        row of numbers without the row noticing.
        """
        choices = self.RECOMMENDATIONS_SHORT if has_platinum else self.RECOMMENDATIONS_SHORT_NO_PLAT
        return dict(choices).get(self.recommendation, '')

    @classmethod
    def recommendation_copy(cls, has_platinum=True):
        """The two strings the rating FORM has to swap per game, as context/data-attribute keys.

        One helper because both halves have to move together: swapping the middle option to "rough
        trophies" while the question above it still asks about a platinum is worse than leaving both
        wrong. Hosts spread this into their context (`**UserConceptRating.recommendation_copy(has_plat)`)
        and the form picks it up through `RatingFields.label()`.
        """
        return {
            'rec_label': dict(cls.recommendation_choices(has_platinum))['good_game_bad_plat'],
            'rec_legend': ('Would you recommend the platinum?' if has_platinum
                           else 'Would you recommend these trophies?'),
        }
    recommendation = models.CharField(
        max_length=20, choices=RECOMMENDATIONS, blank=True, default='',
        help_text="Would you send someone else after this platinum? Blank = predates the field (re-asked by the wizard).",
    )
    # Optional public "quick take" (community micro-review), attached to the rating. Reactive moderation:
    # auto-filtered on submit (banned words / sanitize), reportable, staff soft-hide via blurb_hidden.
    blurb = models.CharField(max_length=140, blank=True, default='', help_text="Optional short public quick take (<=140 chars).")
    blurb_hidden = models.BooleanField(default=False, help_text="Staff soft-hide of an inappropriate blurb; the rating itself is unaffected.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'concept', 'concept_trophy_group']
        indexes = [
            models.Index(fields=['concept'], name='user_rating_concept_idx'),
            models.Index(fields=['profile', 'concept'], name='user_rating_unique_idx'),
            # Recent VISIBLE blurbs per concept/group (the ratings-card display query), partial so it only
            # covers rows that actually carry a shown blurb -- keeps it tiny even on heavily-rated games.
            models.Index(fields=['concept', 'concept_trophy_group', '-updated_at'], name='rating_blurb_idx',
                         condition=~Q(blurb='') & Q(blurb_hidden=False)),
        ]
        ordering = ['-updated_at']

    def __str__(self):
        group_label = f" ({self.concept_trophy_group.display_name})" if self.concept_trophy_group else ""
        return f"{self.profile.display_psn_username}'s rating for {self.concept.unified_title}{group_label}"

    def as_prefill(self):
        """This rating in the shape the client form prefills from.

        ONE definition, because the alternative is what shipped first: four hand-built copies of this
        object (the wizard queue, the plat-card service, and two in JS), each of which had to be updated
        when `recommendation` was added and three of which were not. That failure is invisible in review
        and near-invisible in use -- the field simply arrives blank, so the hunter re-answers a question
        they already answered, or worse, an omitted field is written back as its default.

        Keys are the input NAMES, which are the API contract (see partials/_rating_fields.html).
        """
        return {
            'recommendation': self.recommendation,
            'difficulty': self.difficulty,
            'grindiness': self.grindiness,
            'hours_to_platinum': self.hours_to_platinum,
            'fun_ranking': self.fun_ranking,
            'overall_rating': self.overall_rating,
        }

    @classmethod
    def visible_blurbs(cls):
        """The ONLY supported read path for public quick-take blurbs: present + not staff-hidden. Matches
        the partial `rating_blurb_idx` predicate exactly, so callers get the index (chain a
        `.filter(concept=..., concept_trophy_group=...)[:N]` on top). Route every display query through
        this so `blurb_hidden` can never be bypassed by a forgotten filter.

        SECURITY: the stored blurb is plain, UN-escaped text (sanitize_text un-escapes HTML entities before
        storing), so it is only safe in an auto-escaped Django ``{{ }}`` HTML text context. NEVER render it
        with ``|safe``, and never emit it into a raw JS / attribute / JSON-to-client context without
        re-escaping there.
        """
        return cls.objects.filter(blurb_hidden=False).exclude(blurb='')


class BlurbReport(models.Model):
    """A user report on a rating's public 'quick take' blurb (reactive moderation). Mirrors ReviewReport.
    FKs the RATING, so it follows the rating through Concept.absorb() automatically -- when absorb dedups a
    rating the report cascades with it, when it re-points a rating the report stays attached. No absorb
    branch needed (same reason RoadmapEditLock needs none: it hangs off a handled parent, not Concept)."""
    REPORT_REASONS = [
        ('spam', 'Spam'),
        ('harassment', 'Harassment'),
        ('inappropriate', 'Inappropriate Content'),
        ('spoiler', 'Unmarked Spoiler'),
        ('other', 'Other'),
    ]
    REPORT_STATUS = [
        ('pending', 'Pending Review'),
        ('reviewed', 'Reviewed'),
        ('dismissed', 'Dismissed'),
        ('action_taken', 'Action Taken'),
    ]

    rating = models.ForeignKey(UserConceptRating, on_delete=models.CASCADE, related_name='blurb_reports')
    reporter = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='submitted_blurb_reports')
    reason = models.CharField(max_length=20, choices=REPORT_REASONS)
    details = models.TextField(max_length=500, blank=True, help_text="Additional context for the report")
    status = models.CharField(max_length=20, choices=REPORT_STATUS, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='reviewed_blurb_reports')
    admin_notes = models.TextField(blank=True)

    class Meta:
        unique_together = ['rating', 'reporter']
        indexes = [
            models.Index(fields=['status', '-created_at'], name='blurbreport_status_idx'),
            models.Index(fields=['rating'], name='blurbreport_rating_idx'),
        ]

    def __str__(self):
        return f"Blurb report on rating {self.rating_id} by {self.reporter.psn_username}"


class ProfileGame(models.Model):
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="played_games"
    )
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="played_by")
    play_count = models.IntegerField(default=0)
    first_played_date_time = models.DateTimeField(blank=True, null=True)
    last_played_date_time = models.DateTimeField(blank=True, null=True)
    play_duration = models.DurationField(blank=True, null=True)
    progress = models.IntegerField(default=0)
    hidden_flag = models.BooleanField(default=False)
    earned_trophies = models.JSONField(default=dict, blank=True)
    last_updated_datetime = models.DateTimeField(blank=True, null=True)
    last_sync = models.DateTimeField(auto_now=True)
    most_recent_trophy_date = models.DateTimeField(null=True, blank=True, help_text="Date of most recent trophy earned.")
    earned_trophies_count = models.PositiveIntegerField(default=0, help_text="Number of earned trophies.")
    unearned_trophies_count = models.PositiveIntegerField(default=0, help_text="Number of unearned trophies.")
    has_plat = models.BooleanField(default=False, help_text="Whether the plat has been earned.")
    user_hidden = models.BooleanField(default=False, help_text="True if user has game hidden/deleted.")

    objects = ProfileGameManager()

    class Meta:
        unique_together = ["profile", "game"]
        indexes = [
            models.Index(fields=["last_updated_datetime"], name="profilegame_updated_idx"),
            models.Index(fields=["progress"], name="profilegame_progress_idx"),
            models.Index(fields=['most_recent_trophy_date'], name='pg_recent_trophy_idx'),
            models.Index(fields=['earned_trophies_count'], name='pg_earned_count_idx'),
            models.Index(fields=['unearned_trophies_count'], name='pg_unearned_count_idx'),
            models.Index(fields=['has_plat'], name='pg_has_plat_idx'),
            # Per-game leaderboard: rank players by completion, ties broken by who got there first.
            # Field order mirrors the query exactly -- game_id equality, then the sort keys.
            #
            # profile is a UNIQUE final key, not decoration: (progress, most_recent_trophy_date) ties
            # are common (everyone at 100%), and without a total order Postgres may order tied rows
            # differently between calls, so pagination can skip/duplicate players and a rank can
            # flicker between refreshes.
            #
            # Null handling lines up with Postgres defaults: ASC is NULLS LAST (players at 0% have a
            # null date and sort last, which is what we want) and progress is NOT NULL.
            #
            # Without this, the planner walks profilegame_progress_idx backward to satisfy
            # ORDER BY progress DESC and filters out ~458K non-matching rows to find 20 -- ~290 ms and
            # ~250 MB of buffers on beta for a game with 1,421 players.
            models.Index(
                fields=['game', '-progress', 'most_recent_trophy_date', 'profile'],
                name='pg_game_leaderboard_idx',
            ),
            # Playtime board: most-played first, for the whole game. PARTIAL -- only rows with a
            # PSN-reported duration can appear, so the ~24% with no reported time stay out of the index.
            # profile is the total-order tiebreak, same rationale as the leaderboard index above.
            models.Index(
                fields=['game', '-play_duration', 'profile'],
                condition=Q(play_duration__isnull=False),
                name='pg_playtime_idx',
            ),
        ]

    @property
    def total_trophies(self):
        return self.earned_trophies_count + self.unearned_trophies_count


class FeaturedGame(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    priority = models.IntegerField(default=0, help_text="Higher = shown first")
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=100, blank=True, choices=[('staff_pick', 'Staff Pick'), ('event', 'Event'), ('trending', 'Trending')])

    class Meta:
        ordering = ['-priority']

class FeaturedGuide(models.Model):
    concept = models.ForeignKey('Concept', on_delete=models.CASCADE, related_name='featured_entries')
    start_date = models.DateField(null=True, blank=True, help_text='Start of feature period')
    end_date = models.DateField(null=True, blank=True, help_text='End of featured period')
    priority = models.PositiveIntegerField(default=1, help_text='Higher = preferred if multiple overlap')

    class Meta:
        ordering = ['-priority', '-start_date']
        indexes = [
            models.Index(fields=['start_date', 'end_date'], name='featured_date_idx'),
        ]
    
    def __str__(self):
        return f"Featured: {self.concept.unified_title} ({self.start_date} to {self.end_date})"

class Trophy(models.Model):
    trophy_set_version = models.CharField(max_length=10, blank=True)
    trophy_id = models.IntegerField()
    trophy_type = models.CharField(max_length=20)
    trophy_name = models.CharField(max_length=255)
    trophy_detail = models.TextField(blank=True, null=True)
    trophy_icon_url = models.URLField(blank=True, null=True)
    trophy_group_id = models.CharField(max_length=10, default="default")
    progress_target_value = models.CharField(max_length=50, blank=True, null=True)
    reward_name = models.CharField(max_length=255, blank=True, null=True)
    reward_img_url = models.URLField(blank=True, null=True)
    trophy_rarity = models.IntegerField(blank=True, null=True, help_text='Common=3, Rare=2, Very_Rare=1, Ultra_Rare=0')  # PSN global
    trophy_earn_rate = models.FloatField(default=0.0)  # PSN global
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="trophies")
    earned_by = models.ManyToManyField(
        Profile, through="EarnedTrophy", related_name="earned_trophies"
    )
    earned_count = models.PositiveIntegerField(default=0, help_text="Denormalized count of profiles that have earned this trophy (PP-specific).")
    earn_rate = models.FloatField(default=0.0)
    # Staff-set, per list version (a trophy can be dead on one platform's list and alive on another's). Badges
    # count a list as finished once every trophy NOT flagged is earned; see trophies/services/excused_trophies.py.
    # Never written by sync: it is not PSN data.
    is_unobtainable = models.BooleanField(
        default=False,
        help_text="Can no longer be earned (servers closed, removed content). Badges excuse it: earning every "
                  "other trophy counts as finishing the list. A flag in the base list also excuses the platinum.",
    )

    class Meta:
        unique_together = ["trophy_id", "game"]
        indexes = [
            models.Index(fields=["trophy_name", "trophy_type"], name="trophy_idx"),
            # PARTIAL: a handful of flagged rows in a multi-million-row table, so "which of these lists have an
            # excused trophy?" (every badge catalogue build) is a seek on a tiny index.
            models.Index(fields=['game'], condition=Q(is_unobtainable=True), name='trophy_unobtainable_idx'),
            models.Index(fields=["earned_count"], name="trophy_earned_count_idx"),
            models.Index(fields=['trophy_earn_rate'], name="trophy_psn_rate_idx"),
            models.Index(fields=['earn_rate'], name='trophy_pp_rate_idx'),
        ]
    
    def save(self, *args, **kwargs):
        if self.trophy_name:
            self.trophy_name = clean_title_field(self.trophy_name)
        super().save(*args, **kwargs)

    def get_pp_rarity_tier(self):
        """Compute Plat Pursuit specific rarity tier based on earn_rate.
        
        PLACEHOLDER THRESHOLDS - Refine based on discussion.
        
        Returns a string tier (e.g., 'Common', 'Rare') for display/filtering.
        """
        rate = self.earn_rate
        # EXAMPLE THRESHOLDS - ADJUST LATER
        if rate > 0.5:
            return 'Common'
        elif rate > 0.2:
            return 'Uncommon'
        elif rate > 0.05:
            return 'Rare'
        elif rate > 0.01:
            return 'Very Rare'
        else:
            return 'Ultra Rare'

    def get_most_recent_earner(self):
        recent_entry = self.earned_trophy_entries.filter(earned=True).order_by(F('earned_date_time').desc(nulls_last=True)).first()
        if recent_entry:
            return recent_entry.profile.psn_username
        return None
    
    def get_most_recent_earned_date(self):
        recent_entry = self.earned_trophy_entries.filter(earned=True).order_by(F('earned_date_time').desc(nulls_last=True)).first()
        if recent_entry:
            return recent_entry.earned_date_time
        return None

    def __str__(self):
        return f"{self.trophy_name} ({self.game.title_name})"

class TrophyGroup(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='trophy_groups')
    trophy_group_id = models.CharField(max_length=10)
    trophy_group_name = models.CharField(max_length=255, blank=True)
    trophy_group_detail = models.TextField(blank=True, null=True)
    trophy_group_icon_url = models.URLField(blank=True, null=True)
    defined_trophies = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, help_text='When this trophy group was first added to the database.')

    class Meta:
        unique_together = ['game', 'trophy_group_id']
        indexes = [
            models.Index(fields=['trophy_group_id'], name='trophy_group_id_idx'),
            models.Index(fields=['-created_at'], name='trophy_group_created_idx'),
        ]
        ordering = ['trophy_group_id']
    
    def __str__(self):
        return f"{self.trophy_group_name or self.trophy_group_id} ({self.game.title_name})"

    def save(self, *args, **kwargs):
        if self.trophy_group_name:
            self.trophy_group_name = clean_title_field(self.trophy_group_name)
        super().save(*args, **kwargs)


class ConceptTrophyGroup(models.Model):
    """Concept-level abstraction of DLC trophy groups.

    Unifies trophy groups across game stacks of the same concept.
    trophy_group_id='default' is the base game; '001', '002', etc. are DLC.
    Auto-synced from game-level TrophyGroup records during PSN sync.
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='concept_trophy_groups'
    )
    trophy_group_id = models.CharField(
        max_length=10,
        help_text="Matches TrophyGroup.trophy_group_id ('default', '001', etc.)"
    )
    display_name = models.CharField(
        max_length=255,
        help_text="Canonical display name for this group (e.g., 'Base Game', 'DLC Pack 1')"
    )
    icon_url = models.URLField(blank=True, null=True)
    sort_order = models.PositiveIntegerField(default=0)

    # Deleting refuses outside trophies.services.concept_merge (trophies/catalogue_guard.py).
    objects = GuardedDeleteQuerySet.as_manager()

    class Meta:
        unique_together = ['concept', 'trophy_group_id']
        ordering = ['sort_order', 'trophy_group_id']
        indexes = [
            models.Index(
                fields=['concept', 'trophy_group_id'], name='ctg_concept_group_idx'
            ),
        ]

    def __str__(self):
        return f"{self.display_name} ({self.concept.unified_title})"

    def delete(self, *args, **kwargs):
        require_delete_token(type(self), [self.pk])
        return super().delete(*args, **kwargs)


class ProfileTrophyGroup(models.Model):
    """Per-(profile, trophy group) standings -- the denorm behind the group-scoped leaderboards.

    Phase 1's board ranks by ProfileGame.progress, one % across ALL of a game's trophies, whose denominator
    MOVES when DLC lands (a day-one platter slides down because of content that did not exist when they
    finished). This stores each profile's standing WITHIN a single trophy group, so a group's board -- the
    base-game platinum race, each DLC board, and the group speed boards -- is as cheap to rank as the overall
    board: an indexed slice, never a live aggregate over EarnedTrophy on the request path.

    Maintained on every sync by PSNApiService.update_profilegame_stats (the same place ProfileGame's
    earned/plat/recent-date denorms are refreshed) and seeded once by the backfill_profile_trophy_groups
    command. Rows are created for every group a profile has trophy data for, hidden or not; the board query
    filters hidden games at read time.

    FK grain is the game-level TrophyGroup, NOT Concept / ConceptTrophyGroup: a game's TrophyGroups travel
    with the Game during concept reassignment, so this model has NO direct Concept relation and therefore
    needs NO Concept.absorb() branch.
    """
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='trophy_group_standings')
    trophy_group = models.ForeignKey(TrophyGroup, on_delete=models.CASCADE, related_name='profile_standings')

    progress = models.PositiveSmallIntegerField(
        default=0,
        help_text='Completion % within this group, FLOORED -- so it reads 100 iff every trophy in the group is earned.'
    )
    earned_trophies = models.JSONField(
        default=dict, blank=True,
        help_text="Per-tier EARNED counts in this group, e.g. {'platinum':1,'gold':2,'silver':4,'bronze':9}. Feeds the row tier dots."
    )
    first_trophy_at = models.DateTimeField(null=True, blank=True, help_text='Earliest trophy earned in this group (the speed-board start).')
    last_trophy_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Latest trophy earned in this group -- the progress-board recency tiebreak AND the speed-board completion time.'
    )
    completion_seconds = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Elapsed first->last trophy in seconds, set ONLY when the group is fully earned and defines >=2 trophies. Null = not on the speed board.'
    )

    class Meta:
        unique_together = ['profile', 'trophy_group']
        indexes = [
            # Group PROGRESS board: rank by completion, ties broken by who reached their standing first.
            # Mirrors pg_game_leaderboard_idx field-for-field; `profile` is the load-bearing final key that
            # makes the order TOTAL, so adjacent virtual windows never skip/duplicate and a rank never
            # flickers (everyone at 100% shares progress, so ties are the common case, not an edge one).
            models.Index(fields=['trophy_group', '-progress', 'last_trophy_at', 'profile'], name='ptg_progress_idx'),
            # Group SPEED board: fastest first->last completion. PARTIAL -- completion_seconds is null for
            # everyone who has not fully completed the group, so only completers are indexed, keeping it far
            # smaller and hotter than the table.
            models.Index(
                fields=['trophy_group', 'completion_seconds', 'last_trophy_at', 'profile'],
                condition=Q(completion_seconds__isnull=False),
                name='ptg_speed_idx',
            ),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} @ {self.trophy_group} ({self.progress}%)"


class EarnedTrophy(models.Model):
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name="earned_trophy_entries"
    )
    trophy = models.ForeignKey(
        Trophy, on_delete=models.CASCADE, related_name="earned_trophy_entries"
    )
    earned = models.BooleanField(default=False)
    trophy_hidden = models.BooleanField(default=False)
    progress = models.IntegerField(default=0, blank=True, null=True)
    progress_rate = models.FloatField(default=0, blank=True, null=True)
    progressed_date_time = models.DateTimeField(blank=True, null=True)
    earned_date_time = models.DateTimeField(null=True, blank=True)
    last_updated = models.DateTimeField(auto_now=True)
    user_hidden = models.BooleanField(default=False, help_text="True if user has game hidden/deleted.")

    class Meta:
        unique_together = ["profile", "trophy"]
        indexes = [
            models.Index(fields=["last_updated"], name="earned_trophy_updated_idx"),
            models.Index(fields=['earned_date_time'], name="earned_trophy_earned_time_idx"),
            # Composite index for trophy type count queries (profile + earned status)
            models.Index(fields=['profile', 'earned'], name="earnedtrophy_profileearned_idx"),
            # Composite index for timeline queries (profile + earned + date for Window functions)
            models.Index(
                fields=['profile', 'earned', 'earned_date_time'],
                condition=Q(earned=True),
                name='earnedtrophy_timeline_idx'
            ),
        ]

class UserTrophySelection(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='trophy_selections')
    earned_trophy = models.ForeignKey(EarnedTrophy, on_delete=models.CASCADE, related_name='selections')

    class Meta:
        unique_together = ['profile', 'earned_trophy']
    
    def save(self, *args, **kwargs):
        if not self.pk:
            with transaction.atomic():
                # Lock the profile's selections to prevent concurrent inserts exceeding the limit
                count = UserTrophySelection.objects.select_for_update().filter(
                    profile=self.profile
                ).count()
                if count >= 20:
                    raise ValueError("Maximum 20 selections allowed.")
                super().save(*args, **kwargs)
        else:
            super().save(*args, **kwargs)

class Badge(models.Model):
    TIER_CHOICES = [
        (1, 'Bronze'),
        (2, 'Silver'),
        (3, 'Gold'),
        (4, 'Platinum'),
    ]
    BADGE_TYPES = [
        ('series', 'Series'),
        ('franchise', 'Franchise'),
        ('collection', 'Collection'),
        ('megamix', 'Megamix'),
        ('developer', 'Developer'),
        ('user', 'User'),
        ('event', 'Event'),
    ]

    name = models.CharField(max_length=255)
    series_slug = models.SlugField(max_length=100, blank=True, null=True, help_text='Groups tiers of the same series')
    description = models.TextField(blank=True)
    badge_image = models.ImageField(upload_to='badges/main/', blank=True, null=True, help_text='Main badge layer - defaults to static if blank.')
    base_badge = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='derived_badges', help_text='Reference a base (Tier 1) badge to inherit its icon')
    display_title = models.CharField(max_length=100, blank=True)
    display_series = models.CharField(max_length=100, blank=True)
    title = models.ForeignKey('Title', on_delete=models.SET_NULL, null=True, blank=True, related_name='badge_title', help_text='Title awarded to user upon earning.')
    tier = models.IntegerField(choices=TIER_CHOICES, default=1)
    badge_type = models.CharField(max_length=10, choices=BADGE_TYPES, default='series')
    requires_all = models.BooleanField(default=True, help_text="If True, user must complete all qualifying Concepts. If false, only the min_required.")
    min_required = models.PositiveIntegerField(default=0, help_text="For large series (e.g. 10 out of 30)")
    requirements = models.JSONField(default=dict, blank=True, help_text="For misc badges")
    most_recent_concept = models.ForeignKey(Concept, on_delete=models.SET_NULL, null=True, blank=True, related_name='most_recent_for_badges', help_text='Concept with the latest release_date')
    funded_by = models.ForeignKey('Profile', on_delete=models.SET_NULL, null=True, blank=True, related_name='funded_badges', help_text='Profile of the donor who funded this badge artwork.')
    submitted_by = models.ForeignKey('Profile', on_delete=models.SET_NULL, null=True, blank=True, related_name='submitted_badges', help_text='Profile who submitted this badge concept.')
    created_at = models.DateTimeField(auto_now_add=True)
    earned_count = models.PositiveIntegerField(default=0, help_text="Count of users who have earned this badge tier")
    required_stages = models.PositiveIntegerField(default=0, help_text="Denormalized count of required stages for series badges")
    required_value = models.PositiveIntegerField(default=0, help_text="Denormalized required value for misc badges")
    is_live = models.BooleanField(default=False, help_text="Whether this badge is visible to regular users. New badges start hidden until explicitly released.")

    # --- Frame display + smart-tracking data ---
    franchise = models.ForeignKey(
        'Franchise', on_delete=models.SET_NULL, null=True, blank=True, related_name='badges',
        help_text="Associated IGDB franchise (source_type='franchise'). Drives the Frame's subject name + enables franchise reporting.",
    )
    collection = models.ForeignKey(
        'Franchise', on_delete=models.SET_NULL, null=True, blank=True, related_name='collection_badges',
        help_text="Associated IGDB collection (source_type='collection'). Frame attribution + reporting. Franchise takes display precedence when both are set.",
    )
    developer = models.ForeignKey(
        'Company', on_delete=models.SET_NULL, null=True, blank=True, related_name='developed_badges',
        help_text="Associated developer/company (developer badges). Drives the Frame's subject name + enables developer reporting.",
    )
    rarity_pct = models.FloatField(
        null=True, blank=True,
        help_text="Denormalized: % of linked profiles who have earned this badge. Refreshed by the rarity command (not hand-edited).",
    )
    rarity_rank = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Denormalized: rank among live badges by rarity (1 = rarest). Refreshed by the rarity command.",
    )
    rarity_class = models.CharField(
        max_length=10, blank=True, default='',
        choices=[('common', 'Common'), ('uncommon', 'Uncommon'), ('rare', 'Rare'), ('mythic', 'Mythic')],
        help_text="Denormalized rarity bucket (drives the Frame's rarity icon). Refreshed by the rarity command.",
    )

    objects = BadgeManager()

    class Meta:
        ordering = ['tier', 'name']
        indexes = [
            models.Index(fields=['series_slug', 'tier'], name='badge_series_tier_idx'),
            models.Index(fields=['badge_type'], name='badge_type_idx'),
            models.Index(fields=['earned_count'], name='badge_earned_count_idx'),
            models.Index(fields=['most_recent_concept'], name='badge_recent_concept_idx'),
            models.Index(fields=['tier'], name='badge_tier_idx'),
            models.Index(fields=['is_live'], name='badge_is_live_idx'),
            # Trigram GIN: substring name search for the universal nav-search typeahead.
            GinIndex(fields=['name'], name='badge_name_trgm', opclasses=['gin_trgm_ops']),
        ]

    @property
    def effective_display_series(self):
        if self.display_series:
            return self.display_series
        elif self.base_badge and self.base_badge.display_series:
            return self.base_badge.display_series
        return None

    @property
    def effective_franchise(self):
        """Franchise on this badge, else inherited from the series' base (tier-1)
        badge, so it only needs to be set once per series."""
        if self.franchise_id:
            return self.franchise
        if self.base_badge and self.base_badge.franchise_id:
            return self.base_badge.franchise
        return None

    @property
    def effective_developer(self):
        """Developer on this badge, else inherited from the series' base badge."""
        if self.developer_id:
            return self.developer
        if self.base_badge and self.base_badge.developer_id:
            return self.base_badge.developer
        return None

    @property
    def effective_collection(self):
        """Collection on this badge, else inherited from the series' base badge."""
        if self.collection_id:
            return self.collection
        if self.base_badge and self.base_badge.collection_id:
            return self.base_badge.collection
        return None

    @property
    def effective_display_title(self):
        if self.display_title:
            return self.display_title
        elif self.base_badge and self.base_badge.display_title:
            return self.base_badge.display_title
        return None
    
    @property
    def effective_user_title(self):
        if self.title:
            return self.title.name
        elif self.base_badge and self.base_badge.title:
            return self.base_badge.title.name
        return None

    @property
    def effective_description(self):
        if self.description:
            return self.description
        elif self.base_badge and self.base_badge.description:
            return self.base_badge.description
        return None

    @property
    def effective_funded_by(self):
        if self.funded_by:
            return self.funded_by
        elif self.base_badge and self.base_badge.funded_by:
            return self.base_badge.funded_by
        return None

    @property
    def effective_submitted_by(self):
        if self.submitted_by:
            return self.submitted_by
        elif self.base_badge and self.base_badge.submitted_by:
            return self.base_badge.submitted_by
        return None

    def get_badge_layers(self):
        """Return dict of layer URLs for backdrop, main and foreground."""

        has_custom = bool(self.badge_image or (self.base_badge and self.base_badge.badge_image))
        main_url = self.badge_image.url if self.badge_image else self.base_badge.badge_image.url if self.base_badge and self.base_badge.badge_image else None
        backdrop_url = f"images/badges/backdrops/{self.tier}_backdrop.png"

        # For user-type badges without a custom image, use the submitter's avatar
        is_avatar = False
        if not main_url and self.badge_type == 'user':
            submitter = self.effective_submitted_by
            if submitter and submitter.avatar_url:
                main_url = submitter.avatar_url
                has_custom = True
                is_avatar = True

        if not main_url:
            main_url = 'images/badges/default.png'

        if has_custom:
            foreground_url = f"images/badges/foregrounds/{self.tier}_foreground.png"
            return {
                'backdrop': backdrop_url,
                'main': main_url,
                'foreground': foreground_url,
                'has_custom_image': True,
                'is_avatar': is_avatar,
            }
        return {
            'backdrop': backdrop_url,
            'main': main_url,
            'has_custom_image': False,
            'is_avatar': False,
        }

    # Rarity buckets by % of linked profiles who earned the badge (lower = rarer).
    RARITY_THRESHOLDS = ((1.0, 'mythic'), (5.0, 'rare'), (20.0, 'uncommon'))

    @staticmethod
    def rarity_class_for(pct):
        """Bucket a rarity percentage; lower percentages are rarer."""
        for ceiling, name in Badge.RARITY_THRESHOLDS:
            if pct < ceiling:
                return name
        return 'common'

    @classmethod
    def recompute_rarity(cls):
        """Refresh rarity_pct / rarity_class / rarity_rank for every badge from the
        current earner counts over the PSN-linked profile base:
          - rarity_pct  = linked profiles who earned it / all linked profiles * 100
          - rarity_class = bucket of that percentage (lower = rarer)
          - rarity_rank  = rank among LIVE badges, 1 = rarest (non-live get None)

        DB-aggregated; iterates the bounded set of badges (not per-user). Run via the
        recalc_badge_rarity command, off the request path. Returns a summary dict.
        """
        from django.db.models import Count

        linked = Profile.objects.filter(is_linked=True).count()
        # Numerator is linked earners only, so the ratio can't exceed 100%. Counts
        # every earner regardless of status (maintenance rows still "earned" it).
        earner_counts = dict(
            UserBadge.objects.filter(profile__is_linked=True)
            .values('badge_id').annotate(c=Count('id'))
            .values_list('badge_id', 'c')
        )

        badges = list(cls.objects.all())
        for badge in badges:
            earners = earner_counts.get(badge.id, 0)
            pct = (earners / linked * 100.0) if linked else 0.0
            badge.rarity_pct = round(pct, 2)
            badge.rarity_class = cls.rarity_class_for(pct)
            badge.rarity_rank = None  # only live badges are ranked (set below)

        # Rank live badges, rarest (lowest %) first; deterministic id tie-break.
        live = sorted((b for b in badges if b.is_live), key=lambda b: (b.rarity_pct, b.id))
        for index, badge in enumerate(live, start=1):
            badge.rarity_rank = index

        cls.objects.bulk_update(badges, ['rarity_pct', 'rarity_class', 'rarity_rank'])
        return {'badges': len(badges), 'live_ranked': len(live), 'linked_profiles': linked}

    def update_most_recent_concept(self):
        concepts = Concept.objects.filter(stages__series_slug=self.series_slug).distinct()
        if not concepts.exists():
            self.most_recent_concept = None
        else:
            max_date = concepts.aggregate(Max('release_date'))['release_date__max']
            self.most_recent_concept = concepts.filter(release_date=max_date).first() if max_date else None
        self.save(update_fields=['most_recent_concept'])


    def __str__(self):
        return f"{self.name} (Tier {self.tier})"
    
class UserBadge(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='badges')
    badge = models.ForeignKey(Badge, on_delete=models.CASCADE, related_name='earned_by')
    earned_at = models.DateTimeField(auto_now_add=True)
    is_displayed = models.BooleanField(default=False, help_text="User's selected display badge.")
    status = models.CharField(
        max_length=12, default='earned',
        choices=[('earned', 'Earned'), ('maintenance', 'Maintenance')],
        help_text="Earned badges are NEVER deleted. If a series grows and the user lapses, the badge enters 'maintenance' (repair) instead of being revoked, so earn_rank stays permanent.",
    )
    earn_rank = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Permanent all-time earn order (the Nth profile to earn this badge tier). Stamped at award; never changes.",
    )

    class Meta:
        unique_together = ['profile', 'badge']
        indexes = [
            models.Index(fields=['profile', 'is_displayed'], name='userbadge_display_idx'),
            models.Index(fields=['earned_at'], name='userbadge_earned_at_idx'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - {self.badge.name}"

class UserBadgeProgress(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='badge_progress')
    badge = models.ForeignKey(Badge, on_delete=models.CASCADE, related_name='progress_for')
    completed_concepts = models.PositiveIntegerField(default=0)
    progress_value = models.PositiveIntegerField(default=0)
    last_checked = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'badge']
        indexes = [
            models.Index(fields=['profile', 'badge'], name='userbadgeprogress_idx'),
        ]


class ProfileGamification(models.Model):
    """
    Denormalized gamification stats for a profile.

    Stores pre-computed totals and per-series breakdowns for badge XP.
    Updated in real-time via signals when UserBadgeProgress or UserBadge changes.
    Future stat types (power, luck, agility) will be added via migration when needed.
    """
    profile = models.OneToOneField(
        Profile,
        on_delete=models.CASCADE,
        related_name='gamification',
        primary_key=True
    )

    # Badge XP (denormalized)
    total_badge_xp = models.PositiveIntegerField(default=0, db_index=True)
    series_badge_xp = models.JSONField(default=dict, blank=True, help_text='Per-series XP breakdown: {"resident-evil": 1500, ...}')
    total_badges_earned = models.PositiveIntegerField(default=0)
    unique_badges_earned = models.PositiveIntegerField(default=0, help_text='Count of distinct badge series earned')

    # Tracking
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Profile Gamification Stats'
        verbose_name_plural = 'Profile Gamification Stats'
        indexes = [
            models.Index(fields=['total_badge_xp'], name='gamification_badge_xp_idx'),
            models.Index(fields=['total_badges_earned'], name='gamification_badges_idx'),
        ]

    def __str__(self):
        return f"Gamification for {self.profile.psn_username}"


class StageCompletionEvent(models.Model):
    """
    Records when a profile completed a specific stage for a specific badge tier.

    Used for time-series badge analytics (date-range filtering, charts).
    One record per (profile, badge, stage) triple. Automatically created/deleted
    by badge_service._record_stage_completions during badge evaluation.

    completed_at logic:
    - If user platted/100%'d the game AFTER the badge was created: use game completion date
    - If user platted/100%'d the game BEFORE the badge existed: use badge.created_at (retroactive credit)
    - If multiple concepts satisfy a stage: use the earliest qualifying completion
    """
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='stage_completions'
    )
    badge = models.ForeignKey(
        'Badge', on_delete=models.CASCADE, related_name='stage_completion_events'
    )
    stage = models.ForeignKey(
        'Stage', on_delete=models.CASCADE, related_name='completion_events'
    )
    concept = models.ForeignKey(
        'Concept', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='stage_completion_events',
        help_text="Which concept satisfied this stage completion."
    )
    completed_at = models.DateTimeField(
        db_index=True,
        help_text="Effective completion date (max of game completion vs badge creation)."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['profile', 'badge', 'stage']
        indexes = [
            models.Index(fields=['profile', 'completed_at'], name='stagecomp_profile_date_idx'),
            models.Index(fields=['profile', 'badge'], name='stagecomp_profile_badge_idx'),
        ]

    def __str__(self):
        return f"{self.profile.display_psn_username} - {self.badge.name} Stage {self.stage.stage_number}"


class StatType(models.Model):
    """
    Defines stat types for the gamification system.

    Initially includes 'badge_xp' but designed for future expansion
    to Power, Luck, Agility, etc.
    """
    slug = models.SlugField(max_length=50, unique=True, primary_key=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    icon = models.CharField(max_length=50, blank=True, default='')
    color = models.CharField(max_length=20, default='#FFD700', help_text='Hex color for UI theming')
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['display_order', 'name']
        verbose_name = 'Stat Type'
        verbose_name_plural = 'Stat Types'

    def __str__(self):
        return self.name


class StageStatValue(models.Model):
    """
    Defines stat values for specific stages.

    Allows different stages to grant different amounts of each stat type.
    For badge_xp, the current logic uses tier-based multipliers,
    but this model enables per-stage customization for future stats.
    """
    stage = models.ForeignKey(
        'Stage',
        on_delete=models.CASCADE,
        related_name='stat_values'
    )
    stat_type = models.ForeignKey(
        StatType,
        on_delete=models.CASCADE,
        related_name='stage_values'
    )

    # Values per tier when completing this stage
    bronze_value = models.PositiveIntegerField(default=0)
    silver_value = models.PositiveIntegerField(default=0)
    gold_value = models.PositiveIntegerField(default=0)
    platinum_value = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ['stage', 'stat_type']
        verbose_name = 'Stage Stat Value'
        verbose_name_plural = 'Stage Stat Values'
        indexes = [
            models.Index(fields=['stage', 'stat_type'], name='stage_stat_idx'),
        ]

    def __str__(self):
        return f"{self.stage} - {self.stat_type.name}"

    def get_value_for_tier(self, tier: int) -> int:
        """Return the stat value for a specific tier."""
        tier_map = {
            1: self.bronze_value,
            2: self.silver_value,
            3: self.gold_value,
            4: self.platinum_value,
        }
        return tier_map.get(tier, 0)


class Job(models.Model):
    """A gamification specialization (e.g. Gunslinger, Mage), auto-suggested from a
    Contract's IGDB genres/themes and confirmed by staff. The 24 specializations +
    the Freelancer fallback are seeded; each belongs to one of 5 disciplines (the
    radar axes). See docs/design/rebuild/job-board-contracts.md."""
    DISCIPLINES = [
        ('combat', 'Combat'),
        ('exploration', 'Exploration'),
        ('mind', 'Mind'),
        ('heart', 'Heart'),
        ('finesse', 'Finesse'),
    ]
    slug = models.SlugField(max_length=50, unique=True, primary_key=True)
    name = models.CharField(max_length=50)
    discipline = models.CharField(max_length=20, choices=DISCIPLINES, db_index=True)
    description = models.TextField(blank=True)
    # icon/color are populated in the visual-design pass (same convention as StatType).
    icon = models.CharField(max_length=50, blank=True, default='')
    color = models.CharField(max_length=20, blank=True, default='', help_text='Hex color for UI theming (set in the visual pass).')
    is_fallback = models.BooleanField(default=False, help_text='True only for Freelancer (the no-specialization catch-all).')
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)


    class Meta:
        ordering = ['discipline', 'display_order', 'name']

    def __str__(self):
        return self.name


class Contract(models.Model):
    """A curated Job Board entry: an IGDB game that grants job XP once per user. Keyed on the
    raw IGDB id -- every ANCHORED Concept sharing this Contract's `igdb_id` is a member
    automatically (usually one concept; same-entry multi-platform/regional siblings share the
    id). Only anchored concepts (resolved to a specific IGDB version) can key/join a contract.
    Decoupled from badges. ContractBundle handles the niche episodic case (individual trophy
    lists with different/no igdb ids that should count as one). See
    docs/design/rebuild/job-board-contracts.md."""
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    igdb_id = models.IntegerField(
        null=True, blank=True, unique=True, db_index=True,
        help_text=('The raw IGDB game id this Contract represents; its member concepts are all '
                   'ANCHORED Concepts sharing this id. Leave null for an admin/episodic Contract '
                   'whose concepts come from its bundles instead.'),
    )
    is_live = models.BooleanField(default=False, help_text='Visible/active to users. Curate while False.')
    went_live_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text=('When this Contract FIRST went live, i.e. when the community could first see '
                   'it. Distinct from created_at: the pipeline stages a contract (is_live=False) '
                   'possibly weeks before staff publish it, so created_at answers "when was this '
                   'drafted", not "what is new". Stamped once and never reset, so un-publishing '
                   'and re-publishing does not re-announce a contract.'),
    )
    announced_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text=('When `announce_contracts` posted this Contract to Discord. A COLUMN rather '
                   'than a cursor/watermark on the side: a watermark that is lost (a Redis flush, '
                   'a fresh environment) re-announces everything behind it, and one that is ahead '
                   'silently swallows a wave. Per-row, the answer is exact and survives both.'),
    )
    announcement_posted = models.BooleanField(
        default=False, db_index=True,
        help_text=('Whether the announcement was actually POSTED, as opposed to recorded. '
                   '`announced_at` means "the announcer has settled this row" and is what makes it '
                   'idempotent -- but `--baseline` settles a row by deciding NOT to post it, which '
                   'is the opposite outcome wearing the same stamp. Only a confirmed 2xx sets this. '
                   'The Career new-contracts modal reads it, so a backlog recorded as known (the '
                   '~1,000 launch contracts, which do carry `went_live_at` despite what the deploy '
                   'notes long claimed) is never announced to a reader who was never told.'),
    )
    jobs = models.ManyToManyField(
        Job, related_name='contracts', blank=True,
        help_text='The job profile -- job XP splits evenly across these jobs.',
    )
    xp_total_override = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Override the global base XP total for this Contract (special cases only).',
    )
    notes = models.TextField(blank=True, help_text='Staff curation notes.')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @classmethod
    def from_db(cls, db, field_names, values):
        """Remember whether this row was live when we loaded it, so `save()` can tell a PUBLISH
        from an ordinary edit of something already published. Django's standard previous-value
        pattern; there is no cheaper way for save() to know, and re-reading the row would be a
        query on every write."""
        instance = super().from_db(db, field_names, values)
        instance._was_live = instance.is_live
        return instance

    def save(self, *args, **kwargs):
        """Stamp `went_live_at` when this Contract TRANSITIONS to live.

        Set here rather than in a view so every save path gets it (admin edit, shell, the staging
        pipeline's later publish). The admin's bulk `make_live` uses `queryset.update()`, which
        bypasses this, so it applies the same transition rule itself -- keep the two in step.

        THE TRANSITION IS LOAD-BEARING, not a refinement of "is live and unstamped". Every contract
        published before this column existed is live with a NULL stamp, which is honest: their first
        publish predates the record. Stamping on any save of such a row meant a curator opening one
        to fix a typo silently republished it -- a New badge for 14 days and a Discord post
        announcing a game that had been on the board since launch. The launch set would have leaked
        into "new" one edit at a time.
        """
        if self.is_live and not getattr(self, '_was_live', False) and self.went_live_at is None:
            self.went_live_at = timezone.now()
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'went_live_at'}
        super().save(*args, **kwargs)
        self._was_live = self.is_live   # so a second save() in the same instance's life agrees

    def member_concept_ids(self):
        """Concept ids belonging to this Contract: every ANCHORED + TRUSTED-matched Concept
        sharing this Contract's raw IGDB id. Anchoring (`anchor_migration_completed_at`) is the
        authoritative "this concept is this specific IGDB version" signal (an anchored concept
        keeps its RAW igdb_id; canonical grouping lives on GameFamily, not here); the trusted
        gate guards the drift case where a later rematch leaves an anchored concept with a
        `pending_review` match. Empty for an admin/episodic Contract (igdb_id=None) whose
        concepts come only from its bundles."""
        if self.igdb_id is None:
            return []
        return list(
            Concept.objects.filter(
                anchor_migration_completed_at__isnull=False,
                igdb_match__igdb_id=self.igdb_id,
                igdb_match__status__in=IGDBMatch.TRUSTED_STATUSES,
            ).values_list('id', flat=True)
        )


class ContractCandidate(models.Model):
    """One row per uncontracted IGDB game the media-density rule has evaluated (the nightly
    evaluate_contract_candidates pipeline; rule in trophies/services/contract_candidates.py).

    Deliberately keyed on the RAW IGDB id with NO Concept FK -- the Contract precedent: member
    concepts are DERIVED from the id, so concept churn (splits, absorbs, re-anchors) never
    touches this table and Concept.absorb() needs no branch for it.

    Status is the STAFF ledger, tier is the RULE's current verdict; the nightly run refreshes
    tier/players/name but only moves status FORWARD (snoozed -> review/staged on promotion) --
    `dismissed` is a sticky staff verdict the rule never overrides, and `done` marks an id
    that gained a real contract. Shovelware-flagged games have NO row: the nightly run deletes
    their non-dismissed rows and re-admits them only once the flag is cleared.
    """
    TIER_CHOICES = [('A', 'A (auto)'), ('B', 'B (review)'), ('C', 'C (snooze)')]
    STATUS_STAGED = 'staged'       # contract auto-created (is_live=False), awaiting publish
    STATUS_REVIEW = 'review'       # needs staff eyes
    STATUS_SNOOZED = 'snoozed'     # no signal yet; re-checked nightly
    STATUS_DISMISSED = 'dismissed'  # staff said no; sticky
    STATUS_DONE = 'done'           # a contract exists for this igdb id
    STATUS_CHOICES = [
        (STATUS_STAGED, 'Staged'), (STATUS_REVIEW, 'Review'), (STATUS_SNOOZED, 'Snoozed'),
        (STATUS_DISMISSED, 'Dismissed'), (STATUS_DONE, 'Done'),
    ]

    igdb_id = models.IntegerField(unique=True)
    name = models.CharField(max_length=500, blank=True)   # snapshot of the IGDB name
    tier = models.CharField(max_length=1, choices=TIER_CHOICES)
    # '' | 'rescued'. Shovelware is excluded, never queued; only legacy rows (dismissed, or staged/done
    # before the exclusion shipped) still read 'blocked'.
    reason = models.CharField(max_length=16, blank=True)
    players = models.PositiveIntegerField(default=0)      # max played_count snapshot (demand rank)
    # No bare db_index: the (status, -players) composite below leads on status.
    status = models.CharField(max_length=12, choices=STATUS_CHOICES)
    contract = models.ForeignKey(
        Contract, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='candidates',
        help_text='The auto-staged Contract, when status is staged.',
    )
    # When the rule's verdict last CHANGED (unchanged rows are not rewritten nightly).
    evaluated_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-players']
        indexes = [
            models.Index(fields=['status', '-players'], name='contract_cand_queue_idx'),
        ]

    def __str__(self):
        return f'{self.name} [{self.tier}/{self.status}]'


class ContractBundle(models.Model):
    """A grouped set of Concepts that satisfy a Contract as one qualifier (ALL must hit 100%).
    Kept for the niche EPISODIC case: releases whose trophies are split across several Concepts
    with individual trophy lists and different/no IGDB ids (e.g. Telltale seasons), which the
    igdb_id keying can't group on its own. Also the manual escape hatch for a concept with no
    trusted IGDB id that still needs a Contract."""
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name='bundles')
    label = models.CharField(max_length=120, help_text="Display label, e.g. 'Collection list covers this game'.")
    concepts = models.ManyToManyField('Concept', related_name='contract_bundles')
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['sort_order']

    def __str__(self):
        return f"{self.contract} bundle: {self.label}"


class EarnedContract(models.Model):
    """Per-user state for a Contract across two gates. A tier is REACHED automatically on
    sync (you platinum / 100% the game) -- the reward becomes claimable but grants NO XP
    yet. It only counts toward levels once the user ACCEPTS it; accepting writes the
    ContractXPGrant rows and bumps ProfileJobXP. This forces interaction to level up (no
    'starting' a Contract, but you must 'end'/accept it). A tier is claimable when its
    *_reached_at is set and *_accepted_at is null, and the platinum tier only exists while
    `has_platinum` is True (contract_service.has_pending_tier / pending_tier_q, the one rule every
    reader uses); the accepted timestamps also make grants
    idempotent (a tier is paid at most once). See docs/design/rebuild/job-board-contracts.md."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='earned_contracts')
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name='earned_by')
    # Frozen at first reach: does this Contract have a platinum at all? Drives the tier
    # fractions. Recomputing it live at accept time would over/underpay the 100% tier if a
    # platinum is added/removed between split accepts, so it is snapshotted once.
    has_platinum = models.BooleanField(default=False)
    # Reached = completion detected on sync (reward becomes claimable; no XP yet).
    platinum_reached_at = models.DateTimeField(null=True, blank=True, help_text='When Platinum was completed (became claimable).')
    full_reached_at = models.DateTimeField(null=True, blank=True, help_text='When 100% was completed (became claimable).')
    # Accepted = user claimed the reward (XP granted at this point).
    platinum_accepted_at = models.DateTimeField(null=True, blank=True, help_text='When the user accepted the Platinum XP.')
    full_accepted_at = models.DateTimeField(null=True, blank=True, help_text='When the user accepted the 100% XP.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['profile', 'contract']
        indexes = [
            models.Index(fields=['profile'], name='earnedcontract_profile_idx'),
        ]

    def __str__(self):
        return f"{self.profile.display_psn_username} -> {self.contract.slug}"


class ContractXPGrant(models.Model):
    """Immutable job-XP ledger -- the SINGLE source of truth for ALL job-XP payouts, from
    any source. Each row records an amount AS PAID (base x multiplier at grant time) and is
    NEVER recomputed, so config changes never rewrite history. `job` + `profile` are
    denormalized so per-job totals aggregate in the DB (Sum), never by Python (whale-OOM).

    Originally contract-only (hence the name); now source-agnostic via `source`/`source_id`,
    so quests, double-XP events, and manual grants all write here too and `ProfileJobXP =
    Sum(all grants)` holds for every source. Contract grants set earned_contract + tier +
    base_t; other sources leave those null. (Model rename to JobXPGrant is optional polish.)
    """
    TIER_CHOICES = [('platinum', 'Platinum'), ('full', '100%')]
    # 'challenge' carries `source_id` = the ChallengeSlot id, which is also half of its idempotency
    # guard -- see the two constraints in Meta. `grant_job_xp` has no built-in idempotency for
    # null-`earned_contract` grants, and this ledger is append-only, so a double-pay can only ever be
    # offset, never removed.
    #
    # NOT the first non-contract source, despite being the first with constraints: `seed_career_demo`
    # writes `source='seed'`, and that value is absent from this list -- which is why no blanket
    # source check sits beside the two new constraints below. Adding one would break that command.
    # Either add 'seed' here or leave the gap knowingly; it is recorded rather than silently inherited.
    SOURCE_CHOICES = [('contract', 'Contract'), ('quest', 'Quest'), ('event', 'Event'),
                      ('manual', 'Manual'), ('challenge', 'Challenge')]

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='contract_xp_grants')
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='xp_grants')
    amount = models.PositiveIntegerField(help_text='XP granted to this job, as paid.')
    multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=1, help_text='Active XP multiplier at grant time (e.g. double-XP events).')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='contract', db_index=True, help_text='Where this XP came from.')
    source_id = models.PositiveIntegerField(null=True, blank=True, help_text='Id of the granting object (quest id, etc.) when not a contract.')
    granted_at = models.DateTimeField(auto_now_add=True)
    # Contract-source context (null for other sources):
    earned_contract = models.ForeignKey(EarnedContract, on_delete=models.CASCADE, related_name='grants', null=True, blank=True)
    tier = models.CharField(max_length=10, choices=TIER_CHOICES, null=True, blank=True)
    base_t = models.PositiveIntegerField(null=True, blank=True, help_text='The Contract total T in effect when granted (contract source only).')

    class Meta:
        # Idempotency for contract grants (one per earned_contract+job+tier). Rows with a
        # null earned_contract (quests/events) are unconstrained here -- those sources own
        # their own idempotency.
        unique_together = ['earned_contract', 'job', 'tier']
        indexes = [
            models.Index(fields=['profile', 'job'], name='xpgrant_profile_job_idx'),
        ]
        constraints = [
            # THE 'challenge' SOURCE OWNING ITS IDEMPOTENCY, as the comment above requires of every
            # null-`earned_contract` source. A challenge slot pays its job exactly once: `source_id`
            # is the slot's id, so this is one row per (profile, job, slot).
            #
            # A guard here rather than only in the service because this ledger is APPEND-ONLY: there
            # is no delete path to undo a double-pay, only a negating row, so the database is the
            # right place to refuse the second write. `challenges.models.ChallengeSlot.xp_redeemed_at`
            # is the other half, and catches the same mistake one layer earlier with a better message.
            # NOTE there is no writer yet: `challenges/services/` is empty until the rewards chunk, so
            # both of these rules are currently exercised only by tests.
            #
            # The condition is SCOPING, not protection, and it is worth being exact about that: a
            # blanket unique over these four columns would behave identically for the sibling sources,
            # because `contract` and `manual` rows carry `source_id=None` and Postgres treats NULLs as
            # DISTINCT in a unique index -- they would never collide either way. What naming the
            # source buys is that a future `quest` or `event` integration is left to own its own
            # idempotency, per the rule stated above, instead of silently inheriting this one.
            models.UniqueConstraint(
                fields=['profile', 'job', 'source', 'source_id'],
                condition=Q(source='challenge'),
                name='xpgrant_challenge_once_per_slot'),
            # AND THE HALF THAT MAKES THE UNIQUE ABOVE MEAN ANYTHING. Same NULL-distinctness fact,
            # pointing the other way this time: without this, a challenge grant written with
            # `source_id=None` collides with nothing and can be inserted without limit, which is
            # exactly the unbounded double-pay the unique index was added to prevent. Found by audit
            # after the unique had already been written and tested -- the tests used a real
            # `source_id`, so they never went near the hole.
            #
            # Expressed as "a challenge grant must identify its slot" rather than fixed with
            # `nulls_distinct=False`, because that is the true statement about the data. A challenge
            # grant with no slot is not a deduplication problem; it is a row nobody can trace.
            models.CheckConstraint(
                condition=~Q(source='challenge') | Q(source_id__isnull=False),
                name='xpgrant_challenge_needs_source_id'),
        ]

    def __str__(self):
        what = self.tier if self.source == 'contract' else self.source
        return f"{self.profile.display_psn_username} {self.job.slug} {what} +{self.amount}"


class ProfileJobXP(models.Model):
    """Denormalized read cache of a user's per-job XP + level (~24 rows/user). Bumped
    incrementally on each ContractXPGrant; fully rebuildable from
    Sum(ContractXPGrant.amount) grouped by (profile, job) via
    contract_service.recompute_profile_job_xp. The read side for the Lab + leaderboards.
    Pursuer Level = 1 + the levels gained across these rows (each job's level - 1), so it is NOT a
    bare Sum() of them. One definition: contract_service.gained_levels / pursuer_level_from."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='job_xp')
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='profile_xp')
    total_xp = models.PositiveIntegerField(default=0)
    level = models.PositiveIntegerField(default=0)
    # max_length MATCHES Profile.country_code (5), not the 2 that ISO alpha-2 implies. A denormalized
    # column narrower than its source turns any over-long value into a DataError on the propagating
    # UPDATE -- i.e. a 500 on profile save -- for data the source column happily accepts.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)

    # Denormalized from Profile, alongside `country_code` above and for the same reason: it is a board
    # PREDICATE, and a predicate that lives on another table cannot go in this table's indexes. Migration
    # 0307 made the Trophies-board indexes partial on `is_linked` and measured `trophy_rank` from 16.0 ms
    # (planner abandons the index, seq-scans a 48-column table, on every authenticated page view) to
    # 3.9 ms index-only. That fix could only reach Trophies, which reads Profile directly; this column is
    # what lets the same one reach the boards that read standings.
    #
    # Kept in step by TWO paths, exactly like country_code: every recompute seam stamps it on the rows it
    # writes, and `_propagate_profile_flags_to_standings` catches the edge those miss -- a hunter
    # VERIFYING, which changes this with no recompute behind it. Without that second path a hunter would
    # stay off every board until their next evaluation.
    #
    # NO `db_index` of its own: a standalone btree on a two-value column is close to useless (the planner
    # will seq-scan rather than walk half the table's tuples), and six of them would mean six locking
    # CREATE INDEXes for nothing. Where it earns its keep is as the PREDICATE of a partial index on the
    # board's real sort key -- which is what the migration builds, CONCURRENTLY, and only for the stores
    # whose reads are not already narrowed by a leading column.
    is_linked = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'job']
        indexes = [
            models.Index(fields=['profile'], name='profilejobxp_profile_idx'),
            # PARTIAL on the board's own population (`_linked` + the `> 0` membership rule), the
            # same shape migration 0307 measured on Profile. The tail is `profile_id`, so the index
            # expresses the board's FULL ordering and a rank COUNT can be index-only rather than
            # re-sorting. See the 0308 docstring for the numbers.
            models.Index(fields=['job', '-total_xp', 'profile'], name='profilejobxp_job_xp_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
            # Country-sliced per-job board. Same column order rationale as the series boards: the always-
            # filtered key first, then the slice, then the sort.
            models.Index(fields=['job', 'country_code', '-total_xp', 'profile'], name='pjx_job_cc_xp_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
        ]

    def __str__(self):
        return f"{self.profile.display_psn_username} {self.job.slug} Lv{self.level}"


class ProgressionMilestone(models.Model):
    """A logged achievement moment: when a Pursuer crosses a job prestige tier (Initiate..Legend)
    or an account Pursuer rank (Newbie..Ascendant). Written at ACCEPT time (the earning moment),
    forward-only -- there is no backfill, because XP does not exist until it is banked. Feeds the
    Career ladders (each reached rung shows its date) and the future 'your journey' view.

    Only the ~19 tier/rank crossings are logged, never the V..I rank divisions, so the journey stays
    meaningful. `from_first_claim` flags the onboarding catch-up burst (the first accept, when the
    profile had 0 banked XP) so it can be grouped/celebrated later."""
    JOB_TIER = 'job_tier'
    PURSUER_RANK = 'pursuer_rank'
    KIND_CHOICES = [(JOB_TIER, 'Job tier'), (PURSUER_RANK, 'Pursuer rank')]

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='milestones')
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    key = models.CharField(max_length=32)    # tier/rank key, e.g. 'adept' / 'warden'
    name = models.CharField(max_length=48)   # display name, e.g. 'Adept' / 'Warden'
    level_at = models.PositiveIntegerField()  # the job level / Pursuer Level at which the rung was reached
    job = models.ForeignKey(Job, on_delete=models.CASCADE, null=True, blank=True, related_name='milestones')  # job_tier only
    from_first_claim = models.BooleanField(default=False)
    reached_at = models.DateTimeField(default=timezone.now)   # settable (not auto_now_add) so the seed command can vary dates

    class Meta:
        indexes = [
            models.Index(fields=['profile', 'reached_at'], name='milestone_profile_time_idx'),
            models.Index(fields=['profile', 'kind'], name='milestone_profile_kind_idx'),
        ]
        constraints = [
            # A profile reaches each per-job tier once (job not null).
            models.UniqueConstraint(fields=['profile', 'kind', 'key', 'job'], name='uniq_milestone_job'),
            # Rank rows have job=NULL, and NULLs are distinct in the constraint above -- a partial unique
            # index enforces one-per-rank so concurrent accepts can't double-log the same crossing.
            models.UniqueConstraint(fields=['profile', 'kind', 'key'], condition=models.Q(job__isnull=True),
                                    name='uniq_milestone_rank'),
        ]

    def __str__(self):
        who = self.job.slug if self.job_id else 'pursuer'
        return f"{self.profile.display_psn_username} {who} -> {self.name}"


class Stage(models.Model):
    series_slug = models.SlugField(max_length=100, db_index=True, help_text="Series slug this stage applies to.")
    stage_number = models.IntegerField(validators=[MinValueValidator(1)], help_text="Stage number, from 1.")
    title = models.CharField(max_length=255, blank=True, help_text="Optional stage title")
    # A BONUS stage never counts toward the badge (it never gates it, its holo or its XP) but counts toward
    # Mastery, and having one is what makes a badge offer Mastery. Region-locked releases (a Japan-only game)
    # are the usual case. It replaced stage 0, which held every such game in ONE stage, so finishing any one
    # of them cleared it (see badge_engine and migration 0355).
    is_bonus = models.BooleanField(
        default=False,
        help_text="Bonus stage: doesn't count toward the badge, only toward Mastery (e.g. a region-locked game).",
    )
    # No stored icon: the badge page derives it from the stage's newest version
    # (badge_detail_service._stage_icon_url).
    concepts = models.ManyToManyField(Concept, related_name='stages', blank=True, help_text='Concepts required for this stage.')
    # One trophy group INSIDE a list, for a game that ships as part of another list (the Kingdom Hearts PS5
    # collections carry whole games as DLC groups). The group at 100% clears the stage AND counts for holo;
    # the rest of its list never does. See badge_orchestrator.stage_units and docs/architecture/badge-system.md.
    trophy_groups = models.ManyToManyField(
        ConceptTrophyGroup, related_name='stages', blank=True,
        help_text='Trophy groups that count for this stage on their own (a game shipped inside another list).',
    )

    class Meta:
        unique_together = ['series_slug', 'stage_number']
        ordering = ['stage_number']
        indexes = [
            models.Index(fields=['series_slug', 'stage_number'], name='stage_slug_number_idx'),
        ]
        constraints = [
            # Stage 0 is gone: an optional stage is a numbered stage with `is_bonus`.
            models.CheckConstraint(condition=Q(stage_number__gte=1), name='stage_number_from_one'),
        ]

    def __str__(self):
        return f"{self.series_slug} - Stage {self.stage_number}"


class ConceptBundle(models.Model):
    """A grouped set of Concepts that act as a single qualifier on a Stage.

    Models episodic releases where a game's trophies are split across multiple
    Concepts with no real platinum (e.g. Telltale PS3 episodic releases).

    The engine collapses the bundle into ONE synthetic GameState
    (`badge_orchestrator._bundle_state`), so it is evaluated exactly like a
    single qualifying game. Every member must pull its weight, on each fact:

      base_complete   every member has >= 1 game at the BASE bar (its default
                      trophy group at 100%: the platinum on a plat game, the
                      main list on one without, DLC-independent -- or the
                      whole game at 100%, which the orchestrator infers as
                      base so a stale default-group row cannot deny credit)
      full_complete   every member has >= 1 game at the HOLO bar (the whole
                      game at 100%, DLC included)
      platforms       the INTERSECTION of the members' platforms, never the
                      union: a bundle is only completable where every member
                      runs, so a union would gate an edition on work nobody
                      can do there
      is_obtainable   every member has >= 1 obtainable game
      is_delisted     ANY member has >= 1 delisted game. Existential like the
                      line above it, so a member holding one delisted and one
                      live game trips BOTH
      completion_date the LAST member to reach base -- but None if ANY
                      base-complete member has no dated game at all, because
                      a bundle cannot claim an earn date it only half knows.
                      That None propagates: the stage is still satisfied but
                      contributes no date, so under the `all` policy
                      `_earned_date` returns None for the whole badge. Under
                      `min_count` it need not: the threshold is `need`, not
                      the satisfied count, so enough OTHER dated stages still
                      yield a date. See the earn-date note in badge-system.md

    Note the base/holo split: a bundle cleared to its base bar earns the badge
    but does NOT make it holo. (This docstring previously described the holo
    rule, in the vocabulary of the pre-2026-08 tier engine, as if it were the
    earn rule.)

    Membership rule: a Concept must not appear both in Stage.concepts and in a
    ConceptBundle on the same Stage (enforced by StageAdmin and
    ConceptBundleInlineFormSet.clean).
    The same Concept may be a bundle member on Stage A and a standalone on
    Stage B; bundles only constrain membership within a single Stage.
    """
    stage = models.ForeignKey(Stage, on_delete=models.CASCADE, related_name='concept_bundles')
    label = models.CharField(max_length=120, help_text="Display label, e.g. 'PS3 Episodic'")
    concepts = models.ManyToManyField(Concept, related_name='bundles', help_text='Concepts grouped under this bundle.')
    sort_order = models.PositiveSmallIntegerField(default=0, help_text='Display order within the Stage.')

    class Meta:
        ordering = ['sort_order', 'id']
        indexes = [
            models.Index(fields=['stage'], name='conceptbundle_stage_idx'),
        ]

    def __str__(self):
        return f"{self.stage} - {self.label}"


# =====================================================================================================
#  BADGE REBUILD (sealed subsystem) — grouping badges: PlatformGroup / BadgeSeries / GroupBadge /
#  UserGroupBadge. These are NEW, isolated tables that REPLACE the tier-based Badge/UserBadge system at
#  cutover. They are dormant until the rebuild's evaluation engine + display flip to them; the legacy
#  Badge/UserBadge models above keep serving prod untouched in the meantime. Reuse Stage/Concept/Game/
#  ProfileGame as read-only inputs. Design: docs/design/rebuild/badge-backend-rebuild.md.
# =====================================================================================================

class PlatformGroup(models.Model):
    """A backward-compatibility platform grouping that a series' games route into (e.g. Legacy HD = PS3/Vita,
    Ultra HD = PS4/PS5). Each group is its own earnable badge per series. The group owns the shared medallion
    look (shape + backing + background) across every series, plus the delisted policy. Config-driven/extensible:
    adding a group (e.g. a future PS6 tier) is a row, not a schema change.

    One seeded row is not an edition: CURATED_KEY, which every curated badge points at for its medallion's look.
    It is inactive, so everything that offers or creates editions (they read `is_active=True`) passes over it. Its
    `platforms` are what pages say a curated badge covers: a platform added to an edition goes on it too."""
    CURATED_KEY = 'curated'

    key = models.SlugField(max_length=40, unique=True, help_text="Stable key, e.g. 'legacy-hd', 'ultra-hd'.")
    name = models.CharField(max_length=60, help_text="Display name, e.g. 'Legacy HD'.")
    platforms = ArrayField(
        models.CharField(max_length=20), default=list,
        help_text="PSN title_platform values in this group, e.g. ['PS3','PSVITA']. A Game joins the group when "
                  "its title_platform list intersects this.",
    )
    exclude_delisted = models.BooleanField(
        default=False,
        help_text="If True, delisted games do NOT gate this group's badges (they still SATISFY if earned). "
                  "Legacy HD=False (delisting is a no-op, immunizing it against the store closure); Ultra HD=True.",
    )
    medallion_shape = models.CharField(max_length=40, blank=True, help_text="Visual key for the group's medallion shape (shared across all series).")
    backing_key = models.CharField(max_length=40, blank=True, help_text="Visual key for the group's medallion backing (shared across all series).")
    background_image = models.ImageField(upload_to='badges/group_bg/', null=True, blank=True, help_text="Default backdrop shared by every badge in this group (bg1 for Legacy, bg2 for Ultra, ...).")
    holo_background_image = models.ImageField(upload_to='badges/group_bg/', null=True, blank=True, help_text="Optional upgraded backdrop shown when a badge in this group is holo.")
    sort_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError

        super().clean()
        if self.key == self.CURATED_KEY and self.is_active:
            raise ValidationError("The 'curated' row only holds the look of curated badges. It is not an edition, "
                                  "so it must stay inactive.")

    def matches_platforms(self, title_platform):
        """True if a Game's title_platform list intersects this group's platforms."""
        return bool(set(title_platform or []) & set(self.platforms))


class BadgeSeries(models.Model):
    """The abstract series-level definition (one row per series_slug). Holds the shared identity, subject
    attribution, and the DEFAULTS (title, artwork, funder) that each GroupBadge inherits unless it overrides
    them. Replaces the old tier-1 `base_badge` self-FK inheritance hack with an explicit parent.

    One series per subject: there is no 'franchise' type (folded into 'series', 2026-12). A smaller set inside a series
    is a curated badge on it."""
    BADGE_TYPES = [
        ('series', 'Series'), ('collection', 'Collection'),
        ('developer', 'Developer'), ('user', 'User'), ('event', 'Event'), ('megamix', 'Megamix'),
    ]
    COMPLETION_POLICIES = [
        ('all', 'All gating stages'),
        ('min_count', 'N of M gating stages (megamix)'),
    ]

    series_slug = models.SlugField(max_length=100, unique=True, help_text="Stable series identity; shared by this series' group badges.")
    name = models.CharField(max_length=255)
    badge_type = models.CharField(max_length=12, choices=BADGE_TYPES, default='series', help_text="Attribution/flavor (drives subject name and display label). All types share one earn engine.")
    completion_policy = models.CharField(max_length=12, choices=COMPLETION_POLICIES, default='all', help_text="How a group badge is earned: 'all' gating stages, or 'min_count' (megamix).")
    min_required = models.PositiveIntegerField(default=0, help_text="For completion_policy='min_count' (megamix): stages needed. Interpretation under the per-group split is resolved by the evaluator.")
    description = models.TextField(blank=True)

    # Subject attribution (which of these is relevant depends on badge_type).
    # `Franchise` holds BOTH IGDB franchises and IGDB collections, so an unscoped picker offers each
    # subject twice under the same name and the two FKs become interchangeable by accident. The scope
    # lives on the field, not in the admin: `limit_choices_to` is applied by every ModelForm AND by
    # `AutocompleteJsonView`, so the admin autocomplete, the staff authoring form, and any future
    # picker all inherit it. The admin-side version of this (a `get_search_results` hook keyed on the
    # request's `model_name`) silently stopped filtering the moment the badge rebuild renamed the
    # model out from under the string it matched on.
    franchise = models.ForeignKey('Franchise', on_delete=models.SET_NULL, null=True, blank=True, related_name='badge_series',
                                  limit_choices_to={'source_type': 'franchise'})
    collection = models.ForeignKey('Franchise', on_delete=models.SET_NULL, null=True, blank=True, related_name='collection_badge_series',
                                   limit_choices_to={'source_type': 'collection'})
    developer = models.ForeignKey('Company', on_delete=models.SET_NULL, null=True, blank=True, related_name='developed_badge_series')
    submitted_by = models.ForeignKey('Profile', on_delete=models.SET_NULL, null=True, blank=True, related_name='submitted_badge_series', help_text="Credited submitter for 'user' badges; also the source of the badge art (their avatar) when no image is set.")

    # Series-level defaults (each overrideable per GroupBadge).
    title = models.ForeignKey('Title', on_delete=models.SET_NULL, null=True, blank=True, related_name='badge_series', help_text="Given for earning ANY of the series' main editions (Legacy HD, Ultra HD). A curated badge gives its own title, or none.")
    badge_image = models.ImageField(upload_to='badges/series/', null=True, blank=True, help_text="Default subject artwork for the series (sits on the group background).")
    holo_badge_image = models.ImageField(upload_to='badges/series/', null=True, blank=True, help_text="Default upgraded subject artwork shown when a badge is holo.")
    # The 512px WebP display copy of badge_image (trophies/services/badge_thumbs.py). Written by save(), never by hand.
    badge_thumb = models.ImageField(upload_to='badges/thumbs/', blank=True, default='', editable=False)
    funded_by = models.ForeignKey('Profile', on_delete=models.SET_NULL, null=True, blank=True, related_name='funded_badge_series', help_text="Donor credited for the default artwork.")
    former_slugs = ArrayField(
        models.SlugField(max_length=100), default=list, blank=True,
        help_text="Slugs of deleted series this one replaced. Their old badge links redirect here. Written by "
                  "`delete_badge --replaced-by`.",
    )
    artwork_source = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='artwork_dependents',
        help_text=(
            "Borrow this OTHER series' artwork instead of holding your own, where one subject "
            "deserves one piece of art. The funder credit travels with "
            "it, so the donor is credited on both. A series pointing here is refused by BOTH the "
            "fundraiser's picker and its claim endpoint; claim the SOURCE and both badges light up."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)

    objects = BadgeSeriesQuerySet.as_manager()

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['series_slug'], name='badgeseries_slug_idx'),
            models.Index(fields=['badge_type'], name='badgeseries_type_idx'),
        ]
        constraints = [
            # `clean()` is only run by ModelForms, so the ORM, a data migration, `loaddata` or a
            # `queryset.update()` can all write a self-reference straight past it. That row is not
            # loud: it does not recurse, it just renders the placeholder forever AND drops the
            # series out of the claimable pool forever, so no donor can ever cause it to be drawn.
            # Silent and permanent is worth six lines of constraint. The one-hop/cycle rule needs a
            # subquery and cannot live here -- `clean()` plus the admin picker cover that.
            models.CheckConstraint(
                condition=~models.Q(artwork_source=models.F('id')),
                name='badgeseries_no_self_artwork_source',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_badge_type_display()})"

    @classmethod
    def from_db(cls, db, field_names, values):
        from trophies.services.badge_thumbs import remember_source
        instance = super().from_db(db, field_names, values)
        remember_source(instance, 'badge_image', field_names)
        return instance

    def save(self, *args, **kwargs):
        # The display copy of the art (trophies/services/badge_thumbs.py): re-rendered only when the art changed.
        from trophies.services.badge_thumbs import art_changed, sync_thumb
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'badge_image' not in update_fields:
            return super().save(*args, **kwargs)     # the art was not written, so neither is its copy
        changed = art_changed(self, 'badge_image')
        super().save(*args, **kwargs)
        sync_thumb(self, 'badge_image', 'badge_thumb', render=changed)
        self._loaded_badge_image = self.badge_image.name or ''

    def clean(self):
        """Keep `artwork_source` ONE HOP deep and acyclic.

        A chain (A borrows from B borrows from C) turns "where does this badge's art come from" into a
        traversal, and every reader would have to agree on the depth cap and the cycle guard or they
        would disagree about what a badge looks like. A pointer that always names the series actually
        holding the image needs neither.
        """
        from django.core.exceptions import ValidationError

        super().clean()
        if self.artwork_source_id is None:
            return
        if self.artwork_source_id == self.pk:
            raise ValidationError({'artwork_source': "A series cannot borrow its own artwork."})
        if BadgeSeries.objects.filter(pk=self.artwork_source_id,
                                      artwork_source__isnull=False).exists():
            raise ValidationError({'artwork_source': (
                "That series borrows its artwork from somewhere else. Point at the series that "
                "actually holds the image, so the art is one hop away rather than a chain."
            )})
        if self.pk and self.artwork_dependents.exists():
            raise ValidationError({'artwork_source': (
                "Other series borrow their artwork from this one, so it cannot borrow in turn -- "
                "that would make it the middle of a chain."
            )})
        # An OPEN claim means a donor has paid for this series to be drawn. Linking it now would
        # strand them: the claim stays pending forever because the whole point of the link is that
        # nobody will draw it, and there is no completion path or notification for that. It also
        # walks the fundraiser tracker's denominator -- `total_needing_art` would stop counting the
        # series while `pending_count` kept counting its claim, pushing the progress bar past 100%.
        # This is the ordinary curator workflow, not an exotic race: a donor claims the franchise
        # badge, and a curator later notices it duplicates the series badge.
        claim = getattr(self, 'artwork_claim', None) if self.pk else None
        if claim is not None:
            if claim.status != 'completed':
                raise ValidationError({'artwork_source': (
                    "A donor has an open artwork claim on this series. Complete or release that "
                    "claim first -- linking it now would leave them waiting for art nobody is "
                    "going to draw."
                )})

    # A `resolved_artwork_series` property lived here and was DELETED before this feature shipped.
    # It returned `self.artwork_source or self`, had no callers, and its docstring claimed to be the
    # thing "everything that resolves art or its funder credit goes through" -- which was false, and
    # false in a way that would have cost someone real money. The three properties go through
    # `GroupBadge._artwork_origin()`, which gives a series' OWN art precedence over its source; this
    # one did not, so for a series holding both, the two disagreed about whose artwork was on the
    # badge. The next person to build an art or credit surface would have reached for the helper
    # whose docstring promised it was authoritative and credited the wrong donor.
    #
    # Resolution lives on GroupBadge because it starts with the per-edition override. A series-level
    # helper cannot see that, so it can never be the whole answer -- which is why this shape was
    # wrong rather than merely unused.

    @property
    def representative_group_badge(self):
        """One edition to stand for the whole series when a surface needs art but has no edition in hand.

        Medallion composition lives on `GroupBadge.art_layers()` because the backdrop, backing and shape
        come from the `PlatformGroup` -- a series alone cannot draw itself. Callers that legitimately
        have no edition (the fundraiser's claim tiles, an art-reveal event page) resolve one here rather
        than re-deriving the layer dict, which is already duplicated once in the admin and should not be
        duplicated again.

        Prefers a LIVE edition in the group's own display order, then any edition, then None for a series
        whose editions have not been created yet. A curated badge only stands in when no main edition is live: it
        covers part of the series, and it may carry art of its own.

        Sorts in PYTHON off `group_badges.all()` deliberately. A `.filter()` or `.order_by()` on a
        related manager bypasses `_prefetched_objects_cache` and issues a fresh query, so the obvious
        queryset version cost one query per series even with `prefetch_related` warm -- and made the
        prefetch itself pure waste. Both callers loop over an unbounded claim list on a public page.
        """
        def order(gb):
            pg = gb.platform_group
            return (gb.is_curated, pg.sort_order, pg.name, gb.id or 0)

        editions = sorted(self.group_badges.all(), key=order)
        if not editions:
            return None
        return next((gb for gb in editions if gb.is_live), editions[0])


class GroupBadge(models.Model):
    """One earnable badge of a series. Two kinds share this model, its holds and its whole earn lifecycle:

    - A MAIN EDITION (Legacy HD, Ultra HD): one per (BadgeSeries x PlatformGroup), over every stage of the series
      its platforms cover.
    - A CURATED badge (`is_curated`): staff pick which of the series' stages it covers and name it ("Mainline").
      One badge across every platform. It pays no points per stage (the main editions already pay for those),
      only the flat finishing bonus, and never counts toward Full Set or Series Master. Its `platform_group` is
      the inactive 'curated' row (`PlatformGroup.CURATED_KEY`), which only supplies the medallion's look.

    Read `key` and `label`, never `platform_group.key` / `.name`, to tell a series' badges apart: every curated
    badge of a series shares one platform group. Carries denorm plus optional overrides of the series defaults."""
    RARITY_CLASSES = [('common', 'Common'), ('uncommon', 'Uncommon'), ('rare', 'Rare'), ('mythic', 'Mythic')]

    series = models.ForeignKey(BadgeSeries, on_delete=models.CASCADE, related_name='group_badges')
    platform_group = models.ForeignKey(PlatformGroup, on_delete=models.PROTECT, related_name='group_badges')
    is_live = models.BooleanField(default=False, help_text="Hidden until released. Dormant grouping badges stay False until the cutover flip.")
    # Stored, not derived: progress maps (`SeriesBadgeStanding.group_progress`) and `?group=` links are keyed on
    # it, so it is set once and a rename never moves it. `save()` fills it.
    key = models.SlugField(max_length=60, editable=False, help_text="Which badge of the series this is: the platform group's key, or the curated badge's slugified name. Set once.")

    # Curated badges only.
    is_curated = models.BooleanField(default=False, editable=False, help_text="A hand-picked badge over some of the series' stages, across every platform.")
    name = models.CharField(max_length=60, blank=True, default='', help_text="Curated badges only: what it is called inside its series, e.g. 'Mainline'.")
    stages = models.ManyToManyField('Stage', blank=True, related_name='curated_badges', help_text="Curated badges only: the stages it asks for. None picked means it cannot be earned.")
    title = models.ForeignKey('Title', on_delete=models.SET_NULL, null=True, blank=True, related_name='curated_group_badges', help_text="Curated badges only: the title earning it gives. Blank gives none; the series title comes from its main editions only.")

    # Per-group denormalization (owned by the evaluator's apply() step, not signals).
    earned_count = models.PositiveIntegerField(default=0, help_text="Active earners (status='earned'). Rarity uses the same count.")
    required_stages = models.PositiveIntegerField(default=0, help_text="Count of gating stages for THIS group (recomputed from the group's platform routing).")
    rarity_pct = models.FloatField(null=True, blank=True)
    rarity_rank = models.PositiveIntegerField(null=True, blank=True)
    rarity_class = models.CharField(max_length=10, blank=True, default='', choices=RARITY_CLASSES)

    # Overrides (null => inherit the series default).
    badge_image_override = models.ImageField(upload_to='badges/group/', null=True, blank=True, help_text="Per-group subject artwork; null inherits BadgeSeries.badge_image.")
    holo_badge_image_override = models.ImageField(upload_to='badges/group/', null=True, blank=True, help_text="Per-group holo artwork; null inherits BadgeSeries.holo_badge_image.")
    # The 512px WebP display copy of badge_image_override (trophies/services/badge_thumbs.py). Written by save().
    badge_override_thumb = models.ImageField(upload_to='badges/thumbs/', blank=True, default='', editable=False)
    funded_by_override = models.ForeignKey('Profile', on_delete=models.SET_NULL, null=True, blank=True, related_name='funded_group_badges', help_text="Per-group art funder; null inherits BadgeSeries.funded_by. Travels with badge_image_override.")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['series', 'platform_group']
        indexes = [
            models.Index(fields=['series', 'platform_group'], name='groupbadge_series_group_idx'),
            models.Index(fields=['is_live'], name='groupbadge_is_live_idx'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['series', 'platform_group'], condition=Q(is_curated=False),
                                    name='groupbadge_one_per_edition'),
            models.UniqueConstraint(fields=['series', 'key'], name='groupbadge_key_once_per_series'),
            models.CheckConstraint(condition=Q(is_curated=False) | ~Q(name=''), name='groupbadge_curated_is_named'),
        ]

    def __str__(self):
        return f"{self.series.name} - {self.label}"

    @property
    def label(self):
        """What this badge is called inside its series: 'Ultra HD', or a curated badge's own name."""
        return self.name if self.is_curated else self.platform_group.name

    @property
    def granted_title(self):
        """The title earning this badge gives, or None. A main edition gives its series' title; a curated badge
        gives its own or none, never the series'."""
        return self.title if self.is_curated else self.series.title

    @property
    def granted_title_id(self):
        return self.title_id if self.is_curated else self.series.title_id

    @classmethod
    def from_db(cls, db, field_names, values):
        from trophies.services.badge_thumbs import remember_source
        instance = super().from_db(db, field_names, values)
        remember_source(instance, 'badge_image_override', field_names)
        return instance

    def save(self, *args, **kwargs):
        # The display copy of the override art (trophies/services/badge_thumbs.py): re-rendered only when it changed.
        from trophies.services.badge_thumbs import art_changed, sync_thumb
        if not self.key:
            self.key = self.curated_key(self.name) if self.is_curated else self.platform_group.key
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'badge_image_override' not in update_fields:
            return super().save(*args, **kwargs)     # the art was not written, so neither is its copy
        changed = art_changed(self, 'badge_image_override')
        super().save(*args, **kwargs)
        sync_thumb(self, 'badge_image_override', 'badge_override_thumb', render=changed)
        self._loaded_badge_image_override = self.badge_image_override.name or ''

    @staticmethod
    def stages_make_a_badge(stages):
        """Can a curated badge over these stages be earned at all? A bonus stage is never required, so it takes at
        least one other. Asked by every way staff have of making one live."""
        return any(not stage.is_bonus for stage in stages)

    @classmethod
    def curated_key(cls, name):
        """The key a curated badge called `name` gets. Empty when the name holds nothing a slug can (the admin
        form refuses it)."""
        return slugify(name)[:cls._meta.get_field('key').max_length]

    def _artwork_origin(self):
        """(series_holding_the_art, is_borrowed) for the MAIN subject image, shared by the properties
        below so the image and the funder credited for it cannot come from different places.

        Keyed on the MAIN image only, at both levels. An earlier version tested
        `badge_image_override OR holo_badge_image_override`, and `badge_image OR holo_badge_image`,
        which reads naturally and is wrong twice over -- because partial art is a real state, not a
        theoretical one. `ArtRevealItem.release()` writes `badge_image` alone, and the fundraiser
        keys claimability on `badge_image` alone, so main-without-holo is the norm and the model has
        no opinion that the two travel together.

        Under the OR, a curator uploading a HOLO-only override to a borrowing edition flipped its
        origin to itself, whose main image is empty -- so a badge that wore real art yesterday fell
        back to the grey placeholder today, and lost its credit line with it. The curator's action
        was "add art". Same shape one level up: a series holding only a holo would refuse to borrow
        a main image it plainly needs.

        The holo resolves on its own axis in `effective_holo_image`, which deliberately does NOT
        borrow: composing your own main with someone else's holo would make the badge change subject
        when a hunter masters it. Refusing is the right half-measure there.
        """
        if self.badge_image_override:
            return self.series, False
        if self.series.badge_image:
            return self.series, False
        source = self.series.artwork_source
        if source is not None:
            return source, True
        return self.series, False

    @property
    def effective_funded_by(self):
        """Art funder credited on the badge page: per-group override, else whoever funded the art this
        badge actually displays -- which is the LENDER when the series borrows. Crediting the borrower's
        own (empty) funder would put someone else's paid-for artwork on a badge crediting nobody."""
        if self.funded_by_override:
            return self.funded_by_override
        origin, _ = self._artwork_origin()
        return origin.funded_by

    @property
    def effective_holo_image(self):
        """Holo subject artwork: per-edition override, else the holo belonging to whichever series
        supplied the MAIN image.

        Following the main's origin is what keeps the two halves of one drawing together, and it
        gets both cases right for the same reason. A badge that borrows its main image borrows the
        lender's holo too -- that holo IS the upgraded version of the picture it is already wearing.
        A badge showing its OWN main image takes its own holo or none, and never the lender's:
        composing one drawing's main with another's holo would make the medallion visibly change
        subject the moment a hunter masters it.
        """
        if self.holo_badge_image_override:
            return self.holo_badge_image_override
        origin, _ = self._artwork_origin()
        return origin.holo_badge_image

    def art_layers(self):
        """Single source of truth for the medallion's art composition (group backdrop/backing/shape + the
        resolved subject art). Subject art resolves: per-group override -> series default -> (user badge:
        submitter avatar) -> static default. Mirrors the legacy Badge.get_badge_layers behavior.

        `main` is what a medallion DRAWS: the 512px display copy when it is current for the source, else the
        upload itself (badge_thumbs.py, SW-06). `main_full` is always the upload, for the places that want the
        original: a link preview's og:image and the Discord embed."""
        from trophies.services.badge_thumbs import thumb_is_current
        from trophies.util_modules.assets import safe_static
        grp = self.platform_group
        main_url, full_url, is_avatar = None, None, False
        origin, _borrowed = self._artwork_origin()
        if self.badge_image_override:
            full_url = self.badge_image_override.url
            main_url = (self.badge_override_thumb.url
                        if thumb_is_current(self.badge_image_override, self.badge_override_thumb) else full_url)
        elif origin.badge_image:
            full_url = origin.badge_image.url
            main_url = (origin.badge_thumb.url
                        if thumb_is_current(origin.badge_image, origin.badge_thumb) else full_url)
        elif self.series.badge_type == 'user':
            submitter = self.series.submitted_by
            if submitter and submitter.avatar_url:
                main_url, is_avatar = submitter.avatar_url, True
        has_custom = main_url is not None
        if not main_url:
            # Resolve the placeholder to a real static URL -- the branches above return `.url`s, so a raw path
            # here would render as a broken relative <img src> (the default-art bug).
            #
            # safe_static: this runs BEFORE the backdrop in group_medallion_layers, so for a badge with
            # no custom art it is the first `static()` call on the whole medallion path -- and that path
            # is reached from cron as well as from page renders. An unresolvable placeholder degrades to
            # the bare metal plate rather than ending the caller.
            #
            # The default art has a committed 512px display copy (default.webp, made with badge_thumbs' size and
            # quality) for the same reason uploads do: the PNG is 583 KB. The original stays `main_full`.
            main_url = safe_static('images/badges/default.webp')
            full_url = safe_static('images/badges/default.png')
        return {
            'backdrop': grp.background_image.url if grp.background_image else None,
            'main': main_url,
            'main_full': full_url or main_url,
            'backing_key': grp.backing_key,
            'shape': grp.medallion_shape,
            'has_custom_image': has_custom,
            'is_avatar': is_avatar,
        }


class UserGroupBadge(models.Model):
    """A profile's CURRENT hold on a GroupBadge -- binary: the row exists iff the profile currently meets the
    badge's bar (revoked = row deleted; no 'maintenance' state). There is no permanent earn_rank: rank is the
    profile's LIVE position in the earners leaderboard (current holders ordered by earned_at), so if a series
    grows, whoever first clears the new, harder iteration takes #1. is_holo is a LIVE mastery flag the evaluator
    flips both ways (100% incl DLC) -- cosmetic, no XP. See docs/design/rebuild/badge-backend-rebuild.md."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='group_badges')
    group_badge = models.ForeignKey(GroupBadge, on_delete=models.CASCADE, related_name='earned_by')
    is_holo = models.BooleanField(default=False, help_text="LIVE holo flag: currently 100% on every gating stage. Flips both ways; cosmetic; no XP.")
    # MASTERY (badge rewards phase 4, owner 2026-10-25): every stage the edition covers, bonus and dead stages
    # included, at 100% with DLC. Null = not mastered. Binary and live like the hold: it goes when a stage is
    # added and comes back (with a new date) when re-earned. Worth no points. The date is "Mastered since".
    mastered_at = models.DateTimeField(null=True, blank=True)
    is_displayed = models.BooleanField(default=False, help_text="Profile's selected display badge.")
    earned_at = models.DateTimeField(
        default=timezone.now,
        help_text="CURRENT-iteration completion date (the engine's earned_date) -- the leaderboard sort key, "
                  "resynced on re-evaluation if the badge changes. NOT the sync time.",
    )
    created_at = models.DateTimeField(
        default=timezone.now, editable=False, db_index=True,
        help_text="When WE awarded this row. Distinct from earned_at, which is the hunter's completion "
                  "date and moves when the badge's iteration changes. Use this for 'earned this week'.",
    )

    # Denormalized from Profile, same reason as the `is_linked` mirror below and as the five standing
    # stores that already carry this: a predicate on another table cannot go in this table's indexes.
    #
    # Added LAST of the six, in 2026-08, and the lateness was not a decision -- `UserGroupBadge` is the
    # badge EARN-LIFECYCLE table, written by `badge_apply`, and it predates the Lane B standing stores that
    # established the mirror pattern. It got read as a board without ever being reframed as one.
    #
    # What it buys is a country-scoped `earners_rank` -- "4th in your country to earn this" reads better on
    # a medallion back than "#847 worldwide". It does NOT buy a sliceable list: `earners_rows` has no
    # production caller, so the earners board is a STAT rather than a surface.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)

    # Denormalized from Profile, for the same reason the standing stores carry it: it is a board
    # PREDICATE, and a predicate that lives on another table cannot go in this table's indexes. Migration
    # 0307 made the Trophies-board indexes partial on `is_linked` and measured `trophy_rank` from 16.0 ms
    # (planner abandons the index, seq-scans a 48-column table, on every authenticated page view) to
    # 3.9 ms index-only. That fix could only reach Trophies, which reads Profile directly; this column is
    # what lets the same one reach the boards that read standings.
    #
    # Kept in step by TWO paths, like the standing stores: `badge_apply.apply_changes` stamps it on award, and `_propagate_profile_flags_to_standings` catches the edge those miss -- a hunter
    # VERIFYING, which changes this with no recompute behind it. Without that second path a hunter would
    # stay off every board until their next evaluation.
    #
    # NO `db_index` of its own: a standalone btree on a two-value column is close to useless (the planner
    # will seq-scan rather than walk half the table's tuples), and six of them would mean six locking
    # CREATE INDEXes for nothing. Where it earns its keep is as the PREDICATE of a partial index on the
    # board's real sort key -- which is what the migration builds, CONCURRENTLY, and only for the stores
    # whose reads are not already narrowed by a leading column.
    is_linked = models.BooleanField(default=False)

    class Meta:
        unique_together = ['profile', 'group_badge']
        indexes = [
            models.Index(fields=['profile', 'is_displayed'], name='ugb_display_idx'),
            # Serves the per-badge earners leaderboard (ORDER BY earned_at) AND a profile's live rank
            # (COUNT earned_at < mine) -- the value shown on the medallion back.
            # PARTIAL on `is_linked`, with `profile` as the tail. `earners_rank` counts everyone ahead
            # and `earners_rows` seats them, and both express the same total ordering (earned_at, then
            # profile id) -- so the tail is what lets the COUNT be index-only. No `> 0` half here: a held
            # badge is the membership rule, and holding one has no quantity.
            models.Index(fields=['group_badge', 'earned_at', 'profile'], name='ugb_badge_earned_idx',
                         condition=Q(is_linked=True)),
            # The country-sliced form. Same column order as every other board's country index: the
            # always-filtered key first, then the slice, then the sort.
            models.Index(fields=['group_badge', 'country_code', 'earned_at', 'profile'],
                         name='ugb_badge_cc_earned_idx', condition=Q(is_linked=True)),
            # A badge's masters (the count and the list on its page): a seek on the few mastered rows.
            models.Index(fields=['group_badge', 'mastered_at', 'profile'], name='ugb_badge_mastered_idx',
                         condition=Q(mastered_at__isnull=False)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - {self.group_badge}"


class GroupBadgeAnnouncement(models.Model):
    """One row per (profile, group_badge) that has EVER been announced to Discord. Append-only.

    Exists because `UserGroupBadge` is binary: a revoke deletes the row, so a later re-earn is
    indistinguishable from a first earn and would announce again. PSN flux, a DLC drop, or a curator
    editing a stage can therefore re-ping a hunter about a badge they have held for a year -- something the
    legacy engine's `maintenance` state made structurally impossible.

    A Redis cooldown was the other candidate and is not sufficient: any TTL short enough to be a cooldown
    has expired by the time the year-later flux happens, which is the exact case that motivates this. So
    the marker is durable and is deliberately NEVER deleted -- not on revoke, not on re-earn. That
    permanence IS the feature; the row means "this hunter has been told", which stays true forever.

    Rows die only with their profile or their badge (both CASCADE), and at that point there is no one left
    to re-notify.
    """
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='badge_announcements')
    group_badge = models.ForeignKey(GroupBadge, on_delete=models.CASCADE, related_name='announcements')
    announced_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['profile', 'group_badge']

    def __str__(self):
        return f"{self.profile.psn_username} announced {self.group_badge}"


class SeriesAward(models.Model):
    """A profile's CURRENT series-level reward (badge rewards phase 4, owner 2026-10-25). Binary, like a hold:
    the row exists iff the hunter currently has it, and is deleted when they lose it.

    - FULL SET: every edition of the series that can be earned, held (2+ of them).
    - SERIES MASTER: every such edition mastered, offered only when no one edition covers every stage.

    Its own table because the per-series standing (`SeriesBadgeStanding`) is deleted and rebuilt on every
    evaluation, which would lose `since`. Written by `badge_apply` from `badge_engine.evaluate_series_rewards`.
    Worth no points, carries no title.
    """
    KIND_FULL_SET = 'full_set'
    KIND_SERIES_MASTER = 'series_master'
    KIND_CHOICES = [(KIND_FULL_SET, 'Full Set'), (KIND_SERIES_MASTER, 'Series Master')]

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='series_awards')
    series = models.ForeignKey(BadgeSeries, on_delete=models.CASCADE, related_name='awards')
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    since = models.DateTimeField(help_text='When the current hold began: the last edition held / mastered.')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['profile', 'series', 'kind'], name='seriesaward_once'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username}: {self.get_kind_display()} of {self.series}"


class RewardAnnouncement(models.Model):
    """One row per reward EVER announced to Discord: a mastery (`group_badge`), a Full Set or a Series Master
    (`series`). Append-only and never deleted, for the reason `GroupBadgeAnnouncement` gives: rewards are
    binary, so PSN flux or a new stage would otherwise re-ping a hunter about one they have had for a year.
    Owner, 2026-10-25: once ever per hunter.
    """
    KIND_MASTERED = 'mastered'
    KIND_CHOICES = [(KIND_MASTERED, 'Mastered')] + SeriesAward.KIND_CHOICES

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='reward_announcements')
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    group_badge = models.ForeignKey(GroupBadge, null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    series = models.ForeignKey(BadgeSeries, null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    announced_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['profile', 'group_badge'], condition=Q(kind='mastered'),
                                    name='rewardann_once_per_mastery'),
            models.UniqueConstraint(fields=['profile', 'series', 'kind'],
                                    condition=Q(kind__in=['full_set', 'series_master']),
                                    name='rewardann_once_per_series_reward'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} announced {self.kind}"


class Moment(models.Model):
    """A celebration, recorded WHEN IT HAPPENS and played ONCE (badge rewards phase 3, owner 2026-10-25).

    The platinum confetti this replaces fired from an inbox poll on whatever page came next (removed in
    adbffdd3). A moment is written at the earn instead, and plays only where the hunter looks: badge moments on
    their next My Pursuit page, platinums behind a pill, as a reel. `played_at` is server-side so a moment seen
    on one device never replays on another. Unplayed moments older than `moment_service.MOMENT_TTL` drop quietly.

    Kinds: `welcome` (the one summary a first sync gets, counts in `data`), `badge` and `mastered`
    (`group_badge`), `full_set` and `series_master` (`series`), `platinum` (`earned_trophy`), `milestone` (a
    platinum-count milestone tier, described in `data`). FKs reach Profile, GroupBadge, BadgeSeries and
    EarnedTrophy only, never Concept, so `Concept.absorb()` needs no branch.
    """
    KIND_WELCOME = 'welcome'
    KIND_BADGE = 'badge'
    # The reward kinds are the SAME strings as the reward tables' own (moment_service.pending joins on them).
    KIND_MASTERED = RewardAnnouncement.KIND_MASTERED
    KIND_FULL_SET = SeriesAward.KIND_FULL_SET
    KIND_SERIES_MASTER = SeriesAward.KIND_SERIES_MASTER
    KIND_PLATINUM = 'platinum'
    KIND_MILESTONE = 'milestone'
    KIND_CHOICES = [
        (KIND_WELCOME, 'Welcome'), (KIND_BADGE, 'Badge earned'), (KIND_MASTERED, 'Badge mastered'),
        (KIND_FULL_SET, 'Full Set'), (KIND_SERIES_MASTER, 'Series Master'),
        (KIND_PLATINUM, 'Platinum earned'), (KIND_MILESTONE, 'Milestone'),
    ]

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='moments')
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    group_badge = models.ForeignKey(GroupBadge, null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    series = models.ForeignKey(BadgeSeries, null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    earned_trophy = models.ForeignKey(
        'EarnedTrophy', null=True, blank=True, on_delete=models.CASCADE, related_name='+',
    )
    data = models.JSONField(default=dict, blank=True)
    occurred_at = models.DateTimeField(help_text='When it happened (the earn), which orders the queue.')
    created_at = models.DateTimeField(auto_now_add=True, help_text='When it was recorded; the expiry clock.')
    played_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            # The per-page check ("anything waiting?") and the queue read: a seek on a partial index of the
            # few unplayed rows, so a My Pursuit page never pays for a hunter's history.
            models.Index(fields=['profile', 'created_at'], condition=Q(played_at__isnull=True),
                         name='moment_pending_idx'),
        ]
        constraints = [
            # A badge that flips off and on before its moment plays waits as ONE moment, not a stack.
            models.UniqueConstraint(fields=['profile', 'group_badge'],
                                    condition=Q(kind='badge', played_at__isnull=True),
                                    name='moment_one_pending_badge'),
            # The same for a mastery, and for a series' Full Set / Series Master.
            models.UniqueConstraint(fields=['profile', 'group_badge'],
                                    condition=Q(kind='mastered', played_at__isnull=True),
                                    name='moment_one_pending_mastery'),
            models.UniqueConstraint(fields=['profile', 'series', 'kind'],
                                    condition=Q(kind__in=['full_set', 'series_master'], played_at__isnull=True),
                                    name='moment_one_pending_series'),
            # A platinum is celebrated once, ever.
            models.UniqueConstraint(fields=['earned_trophy'], condition=Q(kind='platinum'),
                                    name='moment_once_per_platinum'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username}: {self.kind} ({'played' if self.played_at else 'waiting'})"


class ProfileBadgeStanding(models.Model):
    """Sealed per-profile GRAND badge-XP total for the new subsystem -- the global XP leaderboard sort key (and
    a profile's overall total). Per-series XP + progress live in SeriesBadgeStanding. Recomputed from scratch on
    every evaluation (see services/badge_xp.py), so it can't drift. Isolated from the legacy tier-based
    ProfileGamification.total_badge_xp (repointed at cutover).

    This row is the ALL-EDITIONS standing. ProfileEditionStanding carries the same figures sliced per
    platform edition, and is a separate table rather than a JSON column here for the same reason country is
    denormalized rather than joined: a board is an ORDER BY that has to ride an index.

    It used to also carry `trophies_*` -- trophies earned across every badge-stage game, for a board then
    called Badge Trophies. Those are GONE (2026-08). Maintaining them meant a full-library `EarnedTrophy`
    aggregate per profile inside this write seam, which was affordable while the seam only ran from a
    management command and became a per-sync cost the moment the engine was wired into `sync_complete` --
    the same shape as the inline aggregates that `recalc_earn_rates` exists to undo. The board they fed was
    replaced by one reading `Profile`'s own trophy counters, which are already maintained; see
    `badge_leaderboards.trophy_rows`."""
    profile = models.OneToOneField(Profile, on_delete=models.CASCADE, related_name='badge_standing')
    total_xp = models.PositiveIntegerField(default=0, db_index=True)   # global leaderboard sort key

    # Group badges HELD -- the Badge Points board's supporting figure. Materialized here rather than counted
    # per render: it rode along as a `Count('group_badges', distinct=True)` annotation on the identity
    # hydrate, which is a LEFT JOIN + GROUP BY on every board page for a figure nothing was displaying.
    # As a column it is one more value off the board read the page already does.
    #
    # HELD in the new subsystem (UserGroupBadge), which includes lapsed maintenance tiers -- deliberately
    # the same surface the Collection and the milestones metric read, and NOT the legacy
    # ProfileGamification.total_badges_earned, which counts retired UserBadge tiers and is a different
    # number. One figure, one meaning, everywhere.
    badges_held = models.PositiveIntegerField(default=0)

    # Denormalized from Profile so a country slice is an index range scan instead of a join-then-filter.
    # See CountryStandingMixin for why this is copied rather than joined.
    # max_length MATCHES Profile.country_code (5), not the 2 that ISO alpha-2 implies. A denormalized
    # column narrower than its source turns any over-long value into a DataError on the propagating
    # UPDATE -- i.e. a 500 on profile save -- for data the source column happily accepts.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)

    # Denormalized from Profile, alongside `country_code` above and for the same reason: it is a board
    # PREDICATE, and a predicate that lives on another table cannot go in this table's indexes. Migration
    # 0307 made the Trophies-board indexes partial on `is_linked` and measured `trophy_rank` from 16.0 ms
    # (planner abandons the index, seq-scans a 48-column table, on every authenticated page view) to
    # 3.9 ms index-only. That fix could only reach Trophies, which reads Profile directly; this column is
    # what lets the same one reach the boards that read standings.
    #
    # Kept in step by TWO paths, exactly like country_code: every recompute seam stamps it on the rows it
    # writes, and `_propagate_profile_flags_to_standings` catches the edge those miss -- a hunter
    # VERIFYING, which changes this with no recompute behind it. Without that second path a hunter would
    # stay off every board until their next evaluation.
    #
    # NO `db_index` of its own: a standalone btree on a two-value column is close to useless (the planner
    # will seq-scan rather than walk half the table's tuples), and six of them would mean six locking
    # CREATE INDEXes for nothing. Where it earns its keep is as the PREDICATE of a partial index on the
    # board's real sort key -- which is what the migration builds, CONCURRENTLY, and only for the stores
    # whose reads are not already narrowed by a leading column.
    is_linked = models.BooleanField(default=False)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # PARTIAL on the board's own population (`_linked` + the `> 0` membership rule), the
            # same shape migration 0307 measured on Profile. The tail is `profile_id`, so the index
            # expresses the board's FULL ordering and a rank COUNT can be index-only rather than
            # re-sorting. See the 0308 docstring for the numbers.
            models.Index(fields=['-total_xp', 'profile'], name='pbs_board_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
            # The country-sliced form: a slice is a range scan rather than a filter over a board-ordered
            # scan. (`total_xp` keeps its own plain db_index for non-board reads.)
            models.Index(fields=['country_code', '-total_xp', 'profile'], name='pbs_country_xp_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - badge XP {self.total_xp}"


class SeriesEditionStanding(models.Model):
    """SeriesBadgeStanding sliced per PLATFORM EDITION -- what backs the per-edition board on badge detail.

    A TABLE, and it replaced a JSON annotation for the two reasons that made the JSON version wrong:

    ORDERING. The board sorted on `Cast(group_xp -> key)` and gated membership on
    `Cast(group_progress -> key -> 0) > 0`, so `sbs_series_board_idx` narrowed it to one badge's rows and
    then Postgres extracted JSON for EVERY one of them, to filter and to sort. Nothing could stop early,
    the count and the rank paid it too, and the virtualizer re-runs the query per window -- so scrolling a
    popular badge re-sorted tens of thousands of rows per screenful. The same argument
    `ProfileEditionStanding` makes against a `{key: xp}` blob on its parent, one level down.

    THE TIEBREAK. `SeriesBadgeStanding.advanced_at` is SERIES-wide: `compute_series_standings` derives it
    from the furthest-along edition, whichever that is. Ordering an edition's board by it meant two
    hunters tied on Legacy HD points were separated by their Ultra HD progress -- so ADVANCING IN ONE
    EDITION COULD DROP YOUR RANK IN ANOTHER, which is indefensible on a board a hunter is chasing.
    `advanced_at` here is the edition's own, from `badge_xp._advanced_at`, which has always taken a
    per-edition `GroupBadgeResult`; the value was computed and discarded.

    ONLY STARTED EDITIONS GET A ROW (`stages_cleared > 0`), which is the board's own membership rule. That
    is the difference between this and `SeriesBadgeStanding.group_progress`, which deliberately keeps
    untouched editions so the Collection wall has a denominator for "0 / 5 stages". A board needs no such
    row, and storing them would roughly double a table the nightly badge chain writes for every profile.

    TWO STORES THAT MUST AGREE. A series whose XP drops to zero deletes its SeriesBadgeStanding row, and
    these must go with it; an edition that stops being started must drop out on the next recompute. The
    write seam does both in one pass -- see `badge_xp.recompute_standing`, which already warns about exactly
    this shape one store up ("one of them holding a hunter the other has dropped is the kind of
    disagreement nobody would think to check").

    Same recompute-from-scratch rule as every other standing, so it cannot drift from its parent.
    """
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='series_edition_standings')
    series_slug = models.SlugField(max_length=100)
    # Denormalized as a slug rather than an FK, like `series_slug` above and
    # `ProfileEditionStanding.platform_group_key`: it keeps the board's composite indexes narrow and lets
    # a slice be filtered straight off the URL's value without resolving a row first.
    platform_group_key = models.SlugField(max_length=40)

    xp = models.PositiveIntegerField(default=0)                # Badge Points, this series, this edition
    stages_cleared = models.PositiveIntegerField(default=0)
    gating_count = models.PositiveIntegerField(default=0)      # this edition's denominator

    # The moment this profile reached its current standing IN THIS EDITION -- the board's tiebreak, and
    # the whole reason this table exists rather than another JSON key. A DateField, matching its parent:
    # `badge_xp._advanced_at` returns a stage's `base_date` or a badge's `earned_date`, both dates, and a
    # DateTimeField here would silently coerce them and warn on every write. Nullable for the same reason
    # its parent's is: a hunter with a row but no dated stage sorts last within their rung rather than
    # ahead of everyone.
    advanced_at = models.DateField(null=True, blank=True)

    # max_length MATCHES Profile.country_code (5). See ProfileBadgeStanding for why a narrower mirror is a
    # DataError waiting to happen.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)
    # Denormalized from Profile for the same reason every other standing store carries it: it is a board
    # PREDICATE, and a predicate on another table cannot go in this table's indexes. Kept in step by the
    # two paths the others use -- stamped by every recompute, and repaired by the `_propagate_*` receiver
    # in `signals` (over the store list `profile_mirrored_standings()` returns) for the edge those miss:
    # a hunter VERIFYING, which changes it with no recompute behind it.
    is_linked = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['profile', 'series_slug', 'platform_group_key'],
                                    name='uniq_profile_series_edition'),
        ]
        indexes = [
            # THE BOARD. Leading (series, edition) narrows to the one being read, then the sort key, then
            # the unique tail that lets a rank COUNT be index-only -- `badge_leaderboards` numbers a
            # window by SLOT and computes a rank by counting everyone ahead, and those agree only because
            # the ordering ends in a unique key.
            #
            # PARTIAL on `is_linked`, like every other scrolled board (0309/0311): the reads are gated on
            # it, so the index should not carry rows no board can return.
            models.Index(fields=['series_slug', 'platform_group_key', '-xp', 'advanced_at', 'profile'],
                         name='ses_board_idx', condition=Q(is_linked=True)),
            # Country-sliced. Column order matters: the two always-filtered keys, then the slice, then the
            # sort -- so both forms of the board are a range scan rather than a filter over a scan.
            models.Index(fields=['series_slug', 'platform_group_key', 'country_code', '-xp',
                                 'advanced_at', 'profile'],
                         name='ses_board_cc_idx', condition=Q(is_linked=True)),
        ]

    def __str__(self):
        return f'{self.profile_id} - {self.series_slug} [{self.platform_group_key}] xp {self.xp}'


class ProfileEditionStanding(models.Model):
    """ProfileBadgeStanding sliced per PLATFORM EDITION -- what backs the edition filter on the two badge boards.

    Legacy HD and Ultra HD are different games (the XP model says so explicitly: XP accrues PER GROUP BADGE),
    so "who leads Legacy HD" is a real question the all-editions board cannot answer. This is that answer,
    materialized.

    A TABLE rather than a JSON column on ProfileBadgeStanding, for the same reason `country_code` is
    denormalized rather than joined: a leaderboard is an ORDER BY over the whole population, and it has to
    ride a composite index. A `{key: xp}` blob would force a per-key expression index to sort at all, and the
    country slices would each need their own -- which is a table with extra steps.

    Same write seam and the same recompute-from-scratch rule as its parent (services/badge_xp.py), so it
    cannot drift from it. The columns are deliberately NAMED IDENTICALLY to ProfileBadgeStanding's, which is
    what lets the read layer swap stores by picking a manager instead of branching every query body.

    WHAT OVERLAPS AND WHAT DOES NOT -- these are easy to conflate and the two answers are opposite:

      GAMES overlap editions. A cross-gen game on ['PS3','PS4'] qualifies for both groups, because the
      engine's rule is platform INTERSECTION. So the same playthrough can advance a hunter in two editions
      at once, and can earn them the same series' badge twice.

      BADGES do not. A main edition belongs to exactly ONE `PlatformGroup`, so every row here partitions
      cleanly: `badges_held` and `total_xp` across a profile's editions SUM to the ProfileBadgeStanding
      row, less its curated badges and their bonuses, which are in no edition. `badge_xp.badges_held_counts`
      states the same rule from the write side.

    This docstring previously claimed the opposite ("per-edition figures do not sum to the all-editions
    row"), describing per-edition TROPHY columns that no longer exist. Left standing beside the current
    columns it read as license for exactly the double-count it was warning about, and the reason the
    all-editions total is read from ProfileBadgeStanding is NOT that these fail to add up -- it is that
    one indexed read beats an aggregate over a hunter's edition rows on every board render.
    """
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='edition_standings')
    # The PlatformGroup key, denormalized as a slug rather than an FK -- the same call SeriesBadgeStanding
    # makes with `series_slug`. It keeps the board's composite indexes narrow and lets a slice be filtered
    # straight off the URL's value without resolving a row first.
    platform_group_key = models.SlugField(max_length=40)

    total_xp = models.PositiveIntegerField(default=0)          # Badge Points, this edition
    # Badges held IN THIS EDITION. Sliced for the same reason the points total is: showing a global badge
    # count beside an edition-sliced points total would describe two different things in one row.
    badges_held = models.PositiveIntegerField(default=0)

    # max_length MATCHES Profile.country_code (5). See ProfileBadgeStanding for why a narrower mirror is a
    # DataError waiting to happen.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)

    # Denormalized from Profile, alongside `country_code` above and for the same reason: it is a board
    # PREDICATE, and a predicate that lives on another table cannot go in this table's indexes. Migration
    # 0307 made the Trophies-board indexes partial on `is_linked` and measured `trophy_rank` from 16.0 ms
    # (planner abandons the index, seq-scans a 48-column table, on every authenticated page view) to
    # 3.9 ms index-only. That fix could only reach Trophies, which reads Profile directly; this column is
    # what lets the same one reach the boards that read standings.
    #
    # Kept in step by TWO paths, exactly like country_code: every recompute seam stamps it on the rows it
    # writes, and `_propagate_profile_flags_to_standings` catches the edge those miss -- a hunter
    # VERIFYING, which changes this with no recompute behind it. Without that second path a hunter would
    # stay off every board until their next evaluation.
    #
    # NO `db_index` of its own: a standalone btree on a two-value column is close to useless (the planner
    # will seq-scan rather than walk half the table's tuples), and six of them would mean six locking
    # CREATE INDEXes for nothing. Where it earns its keep is as the PREDICATE of a partial index on the
    # board's real sort key -- which is what the migration builds, CONCURRENTLY, and only for the stores
    # whose reads are not already narrowed by a leading column.
    is_linked = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'platform_group_key']
        indexes = [
            # Edition first (always filtered), then the board's own ORDER BY -- so a sliced board is a range
            # scan. The country form puts the slice between the two, matching ProfileBadgeStanding's pattern.
            # Only Badge Points slices by edition now, so there is one ordering to serve rather than two.
            # PARTIAL on the board's membership rule, with `profile` as the tail -- see the note on
            # SeriesBadgeStanding's indexes for why 0309 skipped these and 0311 added them.
            models.Index(fields=['platform_group_key', '-total_xp', 'profile'], name='pes_ed_xp_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
            models.Index(fields=['platform_group_key', 'country_code', '-total_xp', 'profile'],
                         name='pes_ed_cc_xp_idx', condition=Q(is_linked=True, total_xp__gt=0)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - {self.platform_group_key} xp {self.total_xp}"


class ProfileCareerStanding(models.Model):
    """Per-profile roll-up of the JOBS economy -- the Career XP board's sort key, and Pursuer Level.

    A sibling of ProfileBadgeStanding, deliberately: the two economies are sealed apart ("Badge XP +
    leaderboards live inside the box. They never read/write the jobs/contracts economy"), so they get
    parallel stores rather than sharing one. It is NOT folded into ProfileGamification, which is the LEGACY
    badge-XP denorm that cutover repoints -- mixing a new economy into a model being retired would tie the
    two together at exactly the wrong moment.

    Both figures are derivable (total = Sum of the profile's ProfileJobXP.total_xp; level = Sum of their
    .level), which is why they are safe to materialize: recompute-from-scratch in the seam that already
    rebuilds ProfileJobXP from the ContractXPGrant ledger. Without this, a global board would aggregate
    ~24 rows per user across the whole population on every read."""
    profile = models.OneToOneField(Profile, on_delete=models.CASCADE, related_name='career_standing')
    total_xp = models.PositiveIntegerField(default=0, db_index=True)      # Career XP board sort key
    # Pursuer Level: 1 + every job level gained (contract_service.gained_levels / pursuer_level_from),
    # the same figure the Career page shows. Materialized, so a change to that definition needs a
    # backfill (`rescale_pursuer_levels`).
    pursuer_level = models.PositiveIntegerField(default=0, db_index=True)
    # max_length MATCHES Profile.country_code (5), not the 2 that ISO alpha-2 implies. A denormalized
    # column narrower than its source turns any over-long value into a DataError on the propagating
    # UPDATE -- i.e. a 500 on profile save -- for data the source column happily accepts.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)

    # Denormalized from Profile, alongside `country_code` above and for the same reason: it is a board
    # PREDICATE, and a predicate that lives on another table cannot go in this table's indexes. Migration
    # 0307 made the Trophies-board indexes partial on `is_linked` and measured `trophy_rank` from 16.0 ms
    # (planner abandons the index, seq-scans a 48-column table, on every authenticated page view) to
    # 3.9 ms index-only. That fix could only reach Trophies, which reads Profile directly; this column is
    # what lets the same one reach the boards that read standings.
    #
    # Kept in step by TWO paths, exactly like country_code: every recompute seam stamps it on the rows it
    # writes, and `_propagate_profile_flags_to_standings` catches the edge those miss -- a hunter
    # VERIFYING, which changes this with no recompute behind it. Without that second path a hunter would
    # stay off every board until their next evaluation.
    #
    # NO `db_index` of its own: a standalone btree on a two-value column is close to useless (the planner
    # will seq-scan rather than walk half the table's tuples), and six of them would mean six locking
    # CREATE INDEXes for nothing. Where it earns its keep is as the PREDICATE of a partial index on the
    # board's real sort key -- which is what the migration builds, CONCURRENTLY, and only for the stores
    # whose reads are not already narrowed by a leading column.
    is_linked = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # PARTIAL on the board's own population (`_linked` + the `> 0` membership rule), the
            # same shape migration 0307 measured on Profile. The tail is `profile_id`, so the index
            # expresses the board's FULL ordering and a rank COUNT can be index-only rather than
            # re-sorting. See the 0308 docstring for the numbers.
            models.Index(fields=['-total_xp', 'profile'], name='pcs_board_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
            models.Index(fields=['country_code', '-total_xp', 'profile'], name='pcs_country_xp_idx',
                         condition=Q(is_linked=True, total_xp__gt=0)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - career XP {self.total_xp} (Lv {self.pursuer_level})"


class ProfileTrophyStanding(models.Model):
    """Per-profile trophy counts with SHOVELWARE EXCLUDED -- the Shovelware Free board's store.

    A sibling of ProfileCareerStanding and built to the same rules; read that model's comments for why
    `country_code` and `is_linked` are denormalized rather than joined.

    WHY A TABLE AND NOT COLUMNS ON PROFILE. The Trophies board reads `Profile.total_plats` /
    `total_trophies` directly, so the obvious move is four more counters beside them. Two reasons not to.
    Profile is already the 48-column table whose width migration 0307 was measured fighting, and -- the
    real one -- counters living beside the existing ones would invite the existing `EarnedTrophy` signals
    to maintain them, which CANNOT work: shovelware status is a property of the GAME, so one game being
    re-flagged invalidates every profile that ever earned a trophy on it. That fan-out is invisible to a
    per-row signal. A separate store with ONE writer (the nightly recompute) has no incremental path to
    keep honest, which is the whole point.

    WHY THIS IS AFFORDABLE, given the history. `ProfileBadgeStanding` used to carry `trophies_*` and they
    were deleted in 2026-08: maintaining a full-library `EarnedTrophy` aggregate per profile inside the
    badge write seam became a per-sync cost the moment that seam ran from `sync_complete`. The board that
    replaced it reads Profile's own counters, which are maintained anyway -- it is free because it is a
    parasite. This store has no host: it is the first board whose figures exist ONLY for the board. That
    is affordable only while the aggregate stays in a BATCH seam and never enters a sync path. If a future
    change is tempted to freshen these rows during sync, it is re-making the 2026-08 mistake.

    The board's membership rule is `is_linked AND clean_trophies > 0` -- a hunter whose entire library is
    flagged is not on this board at all, which is the point of it.
    """
    profile = models.OneToOneField(Profile, on_delete=models.CASCADE, related_name='clean_standing')
    # The board's sort key and its tiebreak, mirroring the Trophies board's own ordering
    # (`badge_leaderboards.TROPHY_KEYS`) so the two boards rank by the same rule on different populations.
    #
    # UNFILTERED, both of them: every trophy synced to us counts, whatever the owner has chosen to hide
    # from their own profile view. A board figure has to mean the same thing on every row, and
    # `hide_hiddens` is a per-hunter DISPLAY preference -- ranking on it would interleave two rankings and
    # make the board unreproducible by anyone but its owner. The Trophies board's `total_plats` is
    # unfiltered for the same reason (see `Profile.total_trophies_raw`, which exists to finish the job).
    #
    # There were three more columns here (clean_bronzes / silvers / golds), justified as "the tier
    # breakdown the row renders". The row does not render it: `page()` passes only the two figures
    # `board_window`'s `extra` maps. Speculative storage, removed before it shipped.
    clean_plats = models.PositiveIntegerField(default=0)
    clean_trophies = models.PositiveIntegerField(default=0)
    # max_length MATCHES Profile.country_code (5), not the 2 that ISO alpha-2 implies -- see
    # ProfileCareerStanding: a mirror narrower than its source turns an over-long value into a DataError
    # on the propagating UPDATE, i.e. a 500 on profile save, for data the source column accepts.
    #
    # NO `db_index`, unlike every sibling store, and the divergence is deliberate. A standalone index here
    # would be TWO (Postgres adds a `varchar_pattern_ops` companion for a CharField) and neither would
    # have a reader: every country-sliced read of this board, INCLUDING the `active_countries()` DISTINCT,
    # goes through `pts_country_board_idx` below, which leads with this column. Two unread indexes are not
    # free on a table the nightly sweep visits in full, and the siblings carry theirs for non-board reads
    # that this store has none of.
    #
    # An earlier version of this comment justified the omission differently: that the store is not an
    # `active_countries()` source at all, because `clean_trophies > 0` implies `total_trophies > 0` and so
    # its countries are a subset of the Trophies board's. That was FALSE -- the two are written at
    # different times (`total_trophies` at `sync_complete`, this store nightly), so a hunter whose sync
    # wrote EarnedTrophy rows and then failed sits on this board with `total_trophies` at 0. The picker
    # was missing their country as a result. It is a fourth source now.
    country_code = models.CharField(max_length=5, blank=True, default='')
    # The board PREDICATE, denormalized for the same reason as everywhere else: a predicate on another
    # table cannot go in this table's partial indexes. No `db_index` of its own -- a standalone btree on
    # a two-value column is close to useless; it earns its keep as the CONDITION below.
    is_linked = models.BooleanField(default=False)
    # When this hunter's figures last CHANGED -- not when the recompute last ran. The sweep skips rows
    # whose values match, so most rows go untouched on most nights and this answers "how stale is this
    # hunter's standing", which is otherwise unanswerable without recounting.
    #
    # `auto_now` covers creation only. `bulk_update` does not call `Model.save()`, so the update path
    # stamps this by hand -- see `recompute_clean_standings`, where getting that wrong left the timestamp
    # frozen at row creation while the counts beside it moved.
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # PARTIAL on the board's own population, tail `profile`, exactly as migration 0309 built for
            # the other standing stores. The tail is not decoration: the board numbers a page by SLOT and
            # computes a rank by COUNTING everyone ahead, and those two agree only because the ordering
            # ends in a unique key -- having it in the index is what keeps the rank count index-only.
            #
            # Declared here rather than added CONCURRENTLY in a follow-up migration the way 0309 had to:
            # that dance exists to avoid write-locking a populated table, and this one is created empty.
            models.Index(fields=['-clean_plats', '-clean_trophies', 'profile'], name='pts_board_idx',
                         condition=Q(is_linked=True, clean_trophies__gt=0)),
            models.Index(fields=['country_code', '-clean_plats', '-clean_trophies', 'profile'],
                         name='pts_country_board_idx',
                         condition=Q(is_linked=True, clean_trophies__gt=0)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - {self.clean_plats} clean plats ({self.clean_trophies} trophies)"


class ProfileRarityStanding(models.Model):
    """Per-profile RARITY SCORE -- the third trophy board's store.

    Rarity Score sums `100 / earn_rate` over a hunter's rarest 1,000 BASE-GAME trophies. The rule itself lives
    in `services/rarity_score.py`; this is only where the answer is kept.

    A sibling of `ProfileTrophyStanding` and built to the same rules -- read that model, and
    `ProfileCareerStanding` before it, for why `country_code` and `is_linked` are mirrored here rather
    than joined.

    WHY IT IS MATERIALIZED, which is a stronger reason than the clean board had. That board reads columns
    that already exist on `Profile`; this one needs a RANKED SLICE per hunter -- order a hunter's earned
    trophies by rarity, take the first 1,000, sum a function of each. For a hunter with 250,000 trophies
    that is a 250,000-row sort, and no index can serve it: the rate lives on `Trophy`, so there is no
    `(profile, rarity)` ordering to walk. Once a night, chunked and cursored, is affordable; per request
    is not, by a wide margin.

    THE SCORE IS AN INTEGER on purpose. It is a sum of floats, but the board sorts and pages on it, and a
    float sort key with a unique tail behaves badly at the boundaries (two hunters "tied" at 41210.999999
    and 41211.000001 order arbitrarily under a different plan). Rounding costs nothing: scores run to the
    tens of thousands, where a fractional point is invisible.
    """
    profile = models.OneToOneField(Profile, on_delete=models.CASCADE, related_name='rarity_standing')
    #: The board's sort key. Bounded 0..1,000,000 by PSN's own rate range (1 point for a 100% trophy,
    #: 1,000 for a 0.1% one, over at most TOP_N trophies), so it needs no wider column than this.
    rarity_score = models.PositiveIntegerField(default=0)
    #: The SUPPORTING figure, and deliberately the average across the SCORED set rather than the whole
    #: library -- it has to explain the number beside it. A hunter whose 1,000 rarest average 2.4% has
    #: earned that score in a way "2.4% across everything they own" would not describe.
    avg_earn_rate = models.FloatField(default=0.0)
    #: How many trophies the sum actually found, capped at TOP_N. Below the cap the sum is structurally
    #: short, which is what the membership rule below is for -- but storing it means a short score is
    #: visible rather than mysterious.
    scored_count = models.PositiveIntegerField(default=0)
    #: Both mirrors, same contract as every other standing store. max_length MATCHES Profile (5); a
    #: narrower mirror turns an over-long value into a DataError on the propagating UPDATE.
    country_code = models.CharField(max_length=5, blank=True, default='')
    is_linked = models.BooleanField(default=False)
    #: When this hunter's figures last CHANGED, not when the sweep last ran -- the recompute skips rows
    #: whose values match. `auto_now` covers creation only; `bulk_update` does not call `Model.save()`, so
    #: the update path stamps it by hand.
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # PARTIAL on the board's own population, tail `profile`, as every other board index is.
            #
            # THE CONDITION IS THE MEMBERSHIP RULE: a full 1,000 scorable trophies. Below that the sum is
            # short by construction, so a hunter would rank low for having played less rather than for
            # having played easier -- which is the one thing this board is not meant to measure. The 1,000
            # here is `rarity_score.TOP_N` and the two MUST move together; a partial index cannot reference a
            # Python constant, so changing N means a migration, which is correct -- it redefines the board.
            models.Index(fields=['-rarity_score', 'profile'], name='prs_board_idx',
                         condition=Q(is_linked=True, scored_count__gte=1000)),
            models.Index(fields=['country_code', '-rarity_score', 'profile'], name='prs_country_board_idx',
                         condition=Q(is_linked=True, scored_count__gte=1000)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - PP {self.rarity_score:,} ({self.scored_count} scored)"


class SeriesBadgeStanding(models.Model):
    """Sealed per-(profile, series) standing -- backs the per-series XP + progress ("chasers") leaderboards and a
    profile's per-series breakdown. Recomputed from scratch on every evaluation; a row exists only while the
    profile has points or progress in the series. progress_bp is the furthest-along fraction (basis points, 0-10000)
    over the series' MAIN editions (a curated badge covers part of the series, so it speaks for it only when nothing
    else is live); stages_cleared/total describe that best edition for display.

    group_progress is the per-BADGE read-model: {GroupBadge.key: [stages_cleared, gating_count]} for every
    EARNABLE badge of the series, curated ones included -- started or not. An untouched edition is stored as [0, gating] rather than
    omitted, because the Collection needs its DENOMINATOR to offer "0 / 5 stages"; gating is per edition, so no
    series-level count can stand in for it. Editions with gating_count == 0 (not offered in that platform group)
    stay out: an unearnable edition must advertise no chase. Presence never means "started" -- only cleared > 0
    does, via edition_display_state. It's a materialized read-model (same pattern as stages_cleared/
    total -- factual, recompute-from-scratch here, so it can't drift), NOT a leaderboard key. It exists so the
    Collection wall can render each edition's OWN progress for MANY series in one cheap read, instead of live-
    evaluating the badge engine per page load. The badge-detail page still live-evals (it needs the full stage
    journey); both derive from the same engine + reflect the last sync, so they can't disagree. See
    docs/design/rebuild/badge-backend-rebuild.md."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='series_badge_standings')
    series_slug = models.SlugField(max_length=100)
    xp = models.PositiveIntegerField(default=0)
    progress_bp = models.PositiveIntegerField(default=0, help_text="Furthest-along fraction, basis points (0-10000).")
    stages_cleared = models.PositiveIntegerField(default=0)
    stages_total = models.PositiveIntegerField(default=0)
    group_progress = models.JSONField(
        default=dict, blank=True,
        help_text="Per-badge read-model {GroupBadge.key: [stages_cleared, gating_count]} for every EARNABLE badge "
                  "(gating_count > 0), started or not, so an untouched one still carries its denominator. Lets the "
                  "Collection show each badge's own progress without a live eval.",
    )
    # Per-edition XP for THIS series: {platform_group_key: xp}. Kept beside group_progress rather than folded
    # into it, because the two answer different questions and group_progress is a documented shape the
    # Collection unpacks as a 2-list -- widening it to a 3-list would break every reader to save a column.
    #
    # It exists to keep the per-edition GRAND total honest under scoped recomputes. `recompute_standing` may
    # be called for a SUBSET of series, and its invariant is that the profile-wide totals are re-summed from
    # every one of the profile's series rows rather than from the call's own results. `xp` gives that for the
    # overall total; this gives it per edition. Without it, a scoped run would have to either rewrite the
    # per-edition standing from partial data (undercount) or leave it stale.
    group_xp = models.JSONField(
        default=dict, blank=True,
        help_text="Per-edition XP {platform_group_key: xp} for this series. Re-summed across the profile's "
                  "series rows into ProfileEditionStanding, so scoped recomputes stay correct.",
    )
    # The moment this profile reached its current standing: the badge's earn date once earned, otherwise
    # the latest gating stage they cleared (services/badge_xp._advanced_at).
    #
    # This is the per-series board's TIEBREAK, and it is what lets earners and chasers be ONE board rather
    # than two. A 3-stage series stacks everyone on 1/3 or 2/3, so `progress_bp` alone leaves large ties
    # sorted by profile id -- arbitrary, and it reads as unranked. Ordering
    # `(-xp, advanced_at)` gives: the most badge points for this series on top, then each rung of
    # chasers with whoever got there first ahead. Same rule the earners board always used, applied the
    # whole way down.
    #
    # The board reads only rows with points, so there is no "tied at zero" cohort to rank at all. A row with no points
    # is a curated badge's progress and nothing else, and may have no `advanced_at`.
    advanced_at = models.DateField(null=True, blank=True)
    # max_length MATCHES Profile.country_code (5), not the 2 that ISO alpha-2 implies. A denormalized
    # column narrower than its source turns any over-long value into a DataError on the propagating
    # UPDATE -- i.e. a 500 on profile save -- for data the source column happily accepts.
    country_code = models.CharField(max_length=5, blank=True, default='', db_index=True)

    # Denormalized from Profile, alongside `country_code` above and for the same reason: it is a board
    # PREDICATE, and a predicate that lives on another table cannot go in this table's indexes. Migration
    # 0307 made the Trophies-board indexes partial on `is_linked` and measured `trophy_rank` from 16.0 ms
    # (planner abandons the index, seq-scans a 48-column table, on every authenticated page view) to
    # 3.9 ms index-only. That fix could only reach Trophies, which reads Profile directly; this column is
    # what lets the same one reach the boards that read standings.
    #
    # Kept in step by TWO paths, exactly like country_code: every recompute seam stamps it on the rows it
    # writes, and `_propagate_profile_flags_to_standings` catches the edge those miss -- a hunter
    # VERIFYING, which changes this with no recompute behind it. Without that second path a hunter would
    # stay off every board until their next evaluation.
    #
    # NO `db_index` of its own: a standalone btree on a two-value column is close to useless (the planner
    # will seq-scan rather than walk half the table's tuples), and six of them would mean six locking
    # CREATE INDEXes for nothing. Where it earns its keep is as the PREDICATE of a partial index on the
    # board's real sort key -- which is what the migration builds, CONCURRENTLY, and only for the stores
    # whose reads are not already narrowed by a leading column.
    is_linked = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'series_slug']
        indexes = [
            # The `(series_slug, -xp)` pair that used to sit here served `series_xp_rows`, a per-series XP
            # board deleted in the 2026-08 audit for having no caller. The indexes outlived it and were
            # dead write cost on a table every badge evaluation writes. Dropped in 0311.
            #
            # PARTIAL on `is_linked`, with `profile` as the tail. 0309 left the per-entity boards on plain
            # indexes, reasoning that a leading key narrows them enough that the flag is a cheap heap
            # filter -- true for PAGINATION, false for the virtual scrolling these boards use now. Scrolled
            # deep into a popular series the scan walks the index fetching `is_linked` per candidate, the
            # exact shape 0307 measured at 49.7 ms. The `profile` tail lets a rank COUNT be index-only,
            # since it completes the board's total ordering.
            #
            # KEYED ON `xp`, not `progress_bp`. The board ranks by BADGE POINTS for the series (summed
            # across editions) rather than by the furthest-along edition's fraction; these two indexes
            # existed only for that ordering, so they move with it rather than being kept alongside. The
            # other `progress_bp` orderings in the codebase (collection_service, monthly_recap_service)
            # are PROFILE-scoped and never used an index that leads with `series_slug`.
            models.Index(fields=['series_slug', '-xp', 'advanced_at', 'profile'],
                         name='sbs_series_board_idx', condition=Q(is_linked=True)),
            # Country-sliced. The column order matters: series first (always filtered), then country (the
            # slice), then the sort key -- so both forms of the board are a range scan, not a filter over
            # a scan.
            models.Index(fields=['series_slug', 'country_code', '-xp', 'advanced_at', 'profile'],
                         name='sbs_series_cc_board_idx', condition=Q(is_linked=True)),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} - {self.series_slug} xp {self.xp}"


class TitleManager(models.Manager):
    """Fetch titles earned by a user, ordered alphabetically. Usage: Title.objects.earned_by_user(profile)"""
    def earned_by_user(self, profile):
        return self.filter(user_titles__profile=profile).order_by('user_titles__title__name')

class Title(models.Model):
    name = models.CharField(max_length=100, unique=True, help_text="The title text.")
    created_at = models.DateTimeField(auto_now_add=True)


    objects = TitleManager()

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['name'], name='title_name_idx'),
        ]
        verbose_name = 'Title'
        verbose_name_plural = 'Titles'
    
    def __str__(self):
        return self.name
    
class UserTitle(models.Model):
    SOURCE_CHOICES = [
        ('badge', 'Badge'),
        ('milestone', 'Milestone'),
        ('badge_series', 'Badge Series'),   # grouping-badge rebuild: series-level title, kept distinct from legacy 'badge'
        # Challenge completion titles, to be granted by `challenges.services.rewards` (not yet built)
        # with `source_id` = the Challenge id. DELIBERATELY NOT routed through `BadgeSeries.title`, which is one nullable
        # FK meaning "the title for this series": challenges award TWO titles (first completion and
        # second), and expressing that as a second FK would ripple through `badge_adapters`,
        # `sync_series_titles` (which groups by title ACROSS series and would prune the second one as
        # orphaned) and `title_views`. The challenge system owns these rows outright instead, which
        # also keeps them standing while the badge half of the reward is still deferred.
        ('challenge', 'Challenge'),
    ]

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='user_titles')
    title = models.ForeignKey(Title, on_delete=models.CASCADE, related_name='user_titles')
    source_type = models.CharField(max_length=20, choices=SOURCE_CHOICES, help_text="Source of the title")
    source_id = models.PositiveIntegerField(null=True, blank=True, help_text="ID of the granting object")
    earned_at = models.DateTimeField(auto_now_add=True)
    is_displayed = models.BooleanField(default=False, help_text="Whether this is the user's selected display title")

    class Meta:
        unique_together = ['profile', 'title']
        indexes = [
            models.Index(fields=['profile', 'is_displayed'], name='usertitle_display_idx'),
            models.Index(fields=['earned_at'], name='usertitle_earned_at_idx'),
            models.Index(fields=['source_type', 'source_id'], name='usertitle_source_idx'),
        ]
        verbose_name = 'User Title'
        verbose_name_plural = 'User Titles'

    def __str__(self):
        return f"{self.profile.psn_username} - {self.title.name}"


class Median(models.Aggregate):
    """Postgres median (continuous percentile) ordered-set aggregate.

    ``percentile_cont(0.5)`` interpolates between the two middle values for an
    even count, matching Python's ``statistics.median`` so the DB-side
    shovelware proportion agrees with the in-Python rule-1 / shield check.
    """
    function = 'PERCENTILE_CONT'
    name = 'median'
    output_field = models.FloatField()
    template = "%(function)s(0.5) WITHIN GROUP (ORDER BY %(expressions)s)"


class DeveloperReputation(models.Model):
    """Tracks the shovelware reputation of an IGDB developer.

    ``is_blacklisted`` is set True when MORE THAN ``BLACKLIST_PROPORTION`` of
    a company's platinum-bearing, primary-developed concepts are independently
    shovelware (see ``ShovelwareDetectionService`` for the proportional rule
    and the 3-concept floor). It flips back to False via reconciliation when
    that proportion drops to or below 50% measured at ``EVIDENCE_THRESHOLD``.
    The 10% deadband between the flag threshold (80%) and the evidence
    threshold (70%) provides hysteresis and prevents boundary oscillation.

    ``is_whitelisted`` is an admin-curated full exemption: a whitelisted
    company's primary-developed concepts are never auto-flagged (rule 1
    included) and the company is never evaluated for blacklisting. Whitelist
    wins over blacklist. Per-concept ``manually_flagged`` locks remain the
    escape hatch for an individual bad title.

    Blacklist evidence is always derived from live data
    (``qualifying_concepts_for`` / ``primary_developed_concepts``), never from
    stored state, so concept mergers and IGDB company rewiring never leave
    stale entries behind. ``is_whitelisted`` is the only stored decision.
    """
    EVIDENCE_THRESHOLD = 70.0

    company = models.OneToOneField(
        'Company',
        on_delete=models.CASCADE,
        related_name='developer_reputation_entry',
    )
    date_added = models.DateTimeField(auto_now_add=True)
    is_blacklisted = models.BooleanField(
        default=False,
        help_text="True while >50% of the company's platinum-bearing primary-developed concepts are independently shovelware."
    )
    is_whitelisted = models.BooleanField(
        default=False,
        help_text="Admin full exemption: the company's primary-developed concepts are never auto-flagged. Wins over is_blacklisted."
    )
    notes = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['is_blacklisted'], name='dev_blacklist_active_idx'),
        ]

    @classmethod
    def primary_developed_concepts(cls, company):
        """QuerySet of Concepts primary-developed by ``company`` that have at
        least one non-admin-locked platinum with a known (non-null) earn rate.

        This is the DENOMINATOR for the proportional blacklist rule. Requiring
        a non-null earn rate (matching ``qualifying_concepts_for``) keeps the
        ratio apples-to-apples: a concept whose only platinum lacks an earn
        rate can never be in the numerator, so it must not pad the denominator.

        "Primary developer" = first ``ConceptCompany`` row with
        ``is_developer=True`` on the concept, ordered by id.
        """
        from django.db.models import OuterRef, Subquery
        from trophies.models import Concept, ConceptCompany

        primary_dev_id = ConceptCompany.objects.filter(
            concept=OuterRef('pk'),
            is_developer=True,
        ).order_by('id').values('company_id')[:1]

        return Concept.objects.annotate(
            _primary_dev_id=Subquery(primary_dev_id),
        ).filter(
            _primary_dev_id=company.id,
            games__shovelware_lock=False,
            games__trophies__trophy_type='platinum',
            games__trophies__trophy_earn_rate__isnull=False,
        ).distinct()

    @classmethod
    def qualifying_concepts_for(cls, company, threshold=None):
        """QuerySet of Concepts primary-developed by ``company`` whose MEDIAN
        platinum earn rate (across non-admin-locked versions) is at or above
        ``threshold`` (default: ``EVIDENCE_THRESHOLD``).

        This is the NUMERATOR for the proportional blacklist rule. Pass
        ``FLAG_THRESHOLD`` (80) for the enter check and ``EVIDENCE_THRESHOLD``
        (70) for the stay check. The median (not the max of any single version)
        mirrors rule 1, so a low-population version with an inflated earn rate
        cannot make a concept count as shovelware evidence here.

        "Primary developer" = first ``ConceptCompany`` row with
        ``is_developer=True`` on the concept, ordered by id.
        """
        from django.db.models import FloatField, OuterRef, Subquery
        from trophies.models import Concept, ConceptCompany, Trophy

        if threshold is None:
            threshold = cls.EVIDENCE_THRESHOLD

        primary_dev_id = ConceptCompany.objects.filter(
            concept=OuterRef('pk'),
            is_developer=True,
        ).order_by('id').values('company_id')[:1]

        # Per-concept median platinum earn rate over non-locked versions.
        median_rate = (
            Trophy.objects.filter(
                game__concept=OuterRef('pk'),
                game__shovelware_lock=False,
                trophy_type='platinum',
                trophy_earn_rate__isnull=False,
            )
            .order_by()
            .values('game__concept')
            .annotate(m=Median('trophy_earn_rate'))
            .values('m')[:1]
        )

        return Concept.objects.annotate(
            _primary_dev_id=Subquery(primary_dev_id),
            _median_rate=Subquery(median_rate, output_field=FloatField()),
        ).filter(
            _primary_dev_id=company.id,
            _median_rate__gte=threshold,
        )

    @property
    def flagged_concept_count(self):
        """Live count of concepts currently providing blacklist evidence."""
        return self.qualifying_concepts_for(self.company).count()

    def __str__(self):
        if self.is_whitelisted:
            status = "WHITELISTED"
        elif self.is_blacklisted:
            status = "BLACKLISTED"
        else:
            status = "inactive"
        return f"{self.company.name} ({status})"


class Comment(models.Model):
    """
    User-generated comment on Concepts or Trophies within Concepts.

    Comments are unified across game stacks:
    - Concept-level comments (trophy_id=null): Discussion about the game in general
    - Trophy-level comments (trophy_id=X): Discussion about a specific trophy across all stacks

    Supports threaded replies via parent_id self-referential FK.
    """
    # Concept-based relation instead of GenericFK
    concept = models.ForeignKey(
        'Concept',
        on_delete=models.CASCADE,
        related_name='comments',
        help_text="The game concept this comment belongs to",
    )
    trophy_id = models.IntegerField(
        null=True,
        blank=True,
        help_text="Trophy position within concept (null = concept-level comment)"
    )
    checklist_id = models.IntegerField(
        null=True,
        blank=True,
        help_text="Checklist ID within concept (null = concept-level comment)"
    )

    # Author info
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='comments'
    )

    # Threading - self-referential for nested replies
    parent = models.ForeignKey(
        'self',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='replies'
    )

    # Denormalized depth for query efficiency (0 = top-level, 1 = first reply, etc.)
    depth = models.PositiveIntegerField(default=0)

    # Content
    body = models.TextField(
        max_length=2000,
        help_text="Comment text, max 2000 characters"
    )

    # Vote count (denormalized for sorting efficiency)
    upvote_count = models.PositiveIntegerField(default=0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Edit tracking
    is_edited = models.BooleanField(default=False)

    # Soft delete
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = CommentManager()

    class Meta:
        indexes = [
            # Primary query: get comments for a concept sorted by upvotes
            models.Index(fields=['concept', 'trophy_id', '-upvote_count'], name='comment_concept_votes_idx'),
            # Get replies to a comment
            models.Index(fields=['parent', '-upvote_count'], name='comment_replies_idx'),
            # Get all comments by a profile
            models.Index(fields=['profile', '-created_at'], name='comment_profile_idx'),
            # Composite for threaded display
            models.Index(fields=['concept', 'trophy_id', 'depth', '-upvote_count'], name='comment_threaded_idx'),
            # For moderation queue
            models.Index(fields=['is_deleted', 'created_at'], name='comment_moderation_idx'),
            # Checklist comment indexes
            models.Index(fields=['concept', 'checklist_id', '-upvote_count'], name='comment_checklist_votes_idx'),
            models.Index(fields=['concept', 'checklist_id', 'depth', '-upvote_count'], name='comment_checklist_threaded_idx'),
        ]
        ordering = ['-upvote_count', '-created_at']

    def __str__(self):
        if self.checklist_id is not None:
            return f"Comment by {self.profile.psn_username} on {self.concept} (Checklist {self.checklist_id})"
        if self.trophy_id is not None:
            return f"Comment by {self.profile.psn_username} on {self.concept} (Trophy {self.trophy_id})"
        return f"Comment by {self.profile.psn_username} on {self.concept}"

    def save(self, *args, **kwargs):
        # Calculate depth based on parent
        if self.parent:
            self.depth = self.parent.depth + 1
        super().save(*args, **kwargs)

    def clean(self):
        """Validate that only one of trophy_id or checklist_id is set."""
        super().clean()
        if self.trophy_id is not None and self.checklist_id is not None:
            from django.core.exceptions import ValidationError
            raise ValidationError("A comment cannot belong to both a trophy and a checklist.")

    def soft_delete(self, moderator=None, reason="", request=None):
        """
        Soft delete preserving thread structure and logging to ModerationLog.

        Args:
            moderator: CustomUser performing deletion (None = user self-delete)
            reason: Reason for deletion (for audit trail)
            request: HttpRequest object to capture IP address
        """
        # Preserve original body before deletion
        original_body = self.body

        # Mark as deleted
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.body = '[deleted]'
        self.save(update_fields=['is_deleted', 'deleted_at', 'body'])

        # Log to ModerationLog if moderator action (not user self-delete)
        if moderator:
            ip_address = (client_ip(request) or None) if request else None

            ModerationLog.objects.create(
                moderator=moderator,
                action_type='delete',
                comment=self,
                comment_id_snapshot=self.id,
                comment_author=self.profile,
                original_body=original_body,
                concept=self.concept,
                trophy_id=self.trophy_id,
                reason=reason,
                ip_address=ip_address
            )

    @property
    def display_body(self):
        """Returns '[deleted]' if soft-deleted, else actual body."""
        return '[deleted]' if self.is_deleted else self.body


class CommentVote(models.Model):
    """
    Upvote on a comment. One vote per profile per comment.
    """
    comment = models.ForeignKey(
        Comment,
        on_delete=models.CASCADE,
        related_name='votes'
    )
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='comment_votes'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['comment', 'profile']
        indexes = [
            models.Index(fields=['comment', 'profile'], name='commentvote_unique_idx'),
            models.Index(fields=['profile'], name='commentvote_profile_idx'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} upvoted comment {self.comment.id}"


class CommentReport(models.Model):
    """
    User report for moderation review.
    """
    REPORT_REASONS = [
        ('spam', 'Spam'),
        ('harassment', 'Harassment'),
        ('inappropriate', 'Inappropriate Content'),
        ('misinformation', 'Misinformation'),
        ('other', 'Other'),
    ]
    REPORT_STATUS = [
        ('pending', 'Pending Review'),
        ('reviewed', 'Reviewed'),
        ('dismissed', 'Dismissed'),
        ('action_taken', 'Action Taken'),
    ]

    comment = models.ForeignKey(
        Comment,
        on_delete=models.CASCADE,
        related_name='reports'
    )
    reporter = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='submitted_reports'
    )
    reason = models.CharField(max_length=20, choices=REPORT_REASONS)
    details = models.TextField(
        max_length=500,
        blank=True,
        help_text="Additional context for the report"
    )
    status = models.CharField(
        max_length=20,
        choices=REPORT_STATUS,
        default='pending'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_reports'
    )
    admin_notes = models.TextField(blank=True)

    class Meta:
        unique_together = ['comment', 'reporter']
        indexes = [
            models.Index(fields=['status', '-created_at'], name='report_status_idx'),
            models.Index(fields=['comment'], name='report_comment_idx'),
        ]

    def __str__(self):
        return f"Report on comment {self.comment.id} by {self.reporter.psn_username}"

class APIAuditLog(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True)
    token_id = models.CharField(max_length=64)
    ip_used = models.CharField(max_length=45, blank=True)
    endpoint = models.CharField(max_length=100)
    profile = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True
    )
    status_code = models.IntegerField()
    response_time = models.FloatField()
    error_message = models.TextField(blank=True)
    calls_remaining = models.IntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=["timestamp", "status_code"])]

    def __str__(self):
        return f"{self.endpoint} at {self.timestamp}"


class ModerationLog(models.Model):
    """
    Audit trail for all comment moderation actions.

    Preserves full context including original comment text for accountability
    and appeal reviews.
    """
    ACTION_TYPES = [
        ('delete', 'Comment Deleted'),
        ('restore', 'Comment Restored'),
        ('dismiss_report', 'Report Dismissed'),
        ('approve_comment', 'Comment Approved'),
        ('warning_issued', 'Warning Issued'),
        ('bulk_delete', 'Bulk Delete'),
        ('report_reviewed', 'Report Reviewed'),
    ]

    # Core fields
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    moderator = models.ForeignKey(
        CustomUser,
        on_delete=models.PROTECT,  # Never delete moderator history
        related_name='moderation_actions'
    )
    action_type = models.CharField(max_length=20, choices=ACTION_TYPES, db_index=True)

    # Target comment (preserved even if comment deleted)
    comment = models.ForeignKey(
        Comment,
        on_delete=models.SET_NULL,
        null=True,
        related_name='moderation_logs'
    )
    comment_id_snapshot = models.IntegerField()  # Preserve ID if comment deleted
    comment_author = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True,
        related_name='moderated_comments'
    )

    # Context preservation (CRITICAL for appeals/review)
    original_body = models.TextField(
        help_text="Original comment text preserved for context"
    )
    concept = models.ForeignKey(
        'Concept',
        on_delete=models.SET_NULL,
        null=True
    )
    trophy_id = models.IntegerField(
        null=True,
        blank=True,
        help_text="Trophy ID if comment was on trophy (null = concept-level)"
    )

    # Moderation context
    related_report = models.ForeignKey(
        CommentReport,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='action_logs'
    )
    reason = models.TextField(
        help_text="Moderator's reason for action"
    )
    internal_notes = models.TextField(
        blank=True,
        help_text="Private staff notes (not shown to user)"
    )

    # IP tracking (for pattern detection)
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        help_text="IP address of comment author at time of action"
    )

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['-timestamp', 'moderator']),
            models.Index(fields=['action_type', '-timestamp']),
            models.Index(fields=['comment_author', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.get_action_type_display()} by {self.moderator.username} at {self.timestamp}"

    @property
    def comment_preview(self):
        """Return truncated original body for display."""
        return self.original_body[:100] + '...' if len(self.original_body) > 100 else self.original_body


# ==================== Review System ====================

class Review(models.Model):
    """User review for a game concept, scoped to a trophy group (base game or DLC).

    Separate from UserConceptRating. Reviews are text-based with a thumbs up/down
    recommendation, markdown formatting, and helpful/funny voting.
    One review per user per concept per trophy group.
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='reviews'
    )
    concept_trophy_group = models.ForeignKey(
        ConceptTrophyGroup, on_delete=models.CASCADE, related_name='reviews',
        help_text="Which trophy group this review is for (base game or specific DLC)"
    )
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='reviews'
    )

    # Content
    body = models.TextField(
        max_length=8000,
        help_text="Review text (50-8000 characters, markdown supported)"
    )
    recommended = models.BooleanField(
        help_text="True = thumbs up (recommended), False = thumbs down (not recommended)"
    )

    # Denormalized vote counts
    helpful_count = models.PositiveIntegerField(default=0)
    funny_count = models.PositiveIntegerField(default=0)

    # Denormalized reply count
    reply_count = models.PositiveIntegerField(default=0)

    # Computed word count (auto-set on create/update, used by milestone handlers)
    word_count = models.PositiveIntegerField(default=0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Edit tracking
    is_edited = models.BooleanField(default=False)

    # Soft delete
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ['profile', 'concept', 'concept_trophy_group']
        indexes = [
            models.Index(
                fields=['concept', 'concept_trophy_group', '-created_at'],
                name='review_concept_group_idx'
            ),
            models.Index(
                fields=['concept', 'concept_trophy_group', '-helpful_count'],
                name='review_helpful_idx'
            ),
            models.Index(
                fields=['profile', '-created_at'],
                name='review_profile_idx'
            ),
            models.Index(
                fields=['is_deleted', 'created_at'],
                name='review_moderation_idx'
            ),
        ]
        ordering = ['-helpful_count', '-created_at']

    def __str__(self):
        rec = "Recommended" if self.recommended else "Not Recommended"
        return f"Review by {self.profile.psn_username}: {rec} ({self.concept.unified_title})"

    @property
    def display_body(self):
        """Returns '[deleted]' if soft-deleted, else actual body."""
        return '[deleted]' if self.is_deleted else self.body

    def soft_delete(self, moderator=None, reason="", request=None, internal_notes=""):
        """Soft delete preserving thread structure and logging to ReviewModerationLog.

        Args:
            moderator: CustomUser performing deletion (None = user self-delete)
            reason: Reason for deletion (for audit trail)
            request: HttpRequest object to capture IP address
            internal_notes: Private staff notes (not shown to user)
        """
        original_body = self.body
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.body = '[deleted]'
        self.save(update_fields=['is_deleted', 'deleted_at', 'body'])

        if moderator:
            ip_address = (client_ip(request) or None) if request else None

            ReviewModerationLog.objects.create(
                moderator=moderator,
                review=self,
                review_id_snapshot=self.id,
                review_author=self.profile,
                original_body=original_body,
                concept=self.concept,
                reason=reason,
                internal_notes=internal_notes,
                ip_address=ip_address,
            )


class ReviewVote(models.Model):
    """Helpful or Funny vote on a review. One vote per type per profile per review."""
    VOTE_TYPES = [
        ('helpful', 'Helpful'),
        ('funny', 'Funny'),
    ]

    review = models.ForeignKey(
        Review, on_delete=models.CASCADE, related_name='votes'
    )
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='review_votes'
    )
    vote_type = models.CharField(max_length=10, choices=VOTE_TYPES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['review', 'profile', 'vote_type']
        indexes = [
            models.Index(
                fields=['review', 'profile'], name='reviewvote_lookup_idx'
            ),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} voted {self.vote_type} on review {self.review_id}"


class ReviewReply(models.Model):
    """Single-level reply to a review. No nesting (flat replies only)."""
    review = models.ForeignKey(
        Review, on_delete=models.CASCADE, related_name='replies'
    )
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='review_replies'
    )
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_edited = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(
                fields=['review', 'created_at'], name='reviewreply_review_idx'
            ),
        ]

    def __str__(self):
        return f"Reply by {self.profile.psn_username} on review {self.review_id}"

    @property
    def display_body(self):
        """Returns '[deleted]' if soft-deleted, else actual body."""
        return '[deleted]' if self.is_deleted else self.body


class ReviewReport(models.Model):
    """User report on a review for moderation. Follows CommentReport pattern."""
    REPORT_REASONS = [
        ('spam', 'Spam'),
        ('harassment', 'Harassment'),
        ('inappropriate', 'Inappropriate Content'),
        ('spoiler', 'Unmarked Spoiler'),
        ('misinformation', 'Misinformation'),
        ('other', 'Other'),
    ]
    REPORT_STATUS = [
        ('pending', 'Pending Review'),
        ('reviewed', 'Reviewed'),
        ('dismissed', 'Dismissed'),
        ('action_taken', 'Action Taken'),
    ]

    review = models.ForeignKey(
        Review, on_delete=models.CASCADE, related_name='reports'
    )
    reporter = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='submitted_review_reports'
    )
    reason = models.CharField(max_length=20, choices=REPORT_REASONS)
    details = models.TextField(
        max_length=500, blank=True,
        help_text="Additional context for the report"
    )
    status = models.CharField(
        max_length=20, choices=REPORT_STATUS, default='pending'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_review_reports'
    )
    admin_notes = models.TextField(blank=True)

    class Meta:
        unique_together = ['review', 'reporter']
        indexes = [
            models.Index(
                fields=['status', '-created_at'], name='reviewreport_status_idx'
            ),
            models.Index(
                fields=['review'], name='reviewreport_review_idx'
            ),
        ]

    def __str__(self):
        return f"Report on review {self.review_id} by {self.reporter.psn_username}"


class ReviewModerationLog(models.Model):
    """Audit trail for review moderation actions. Follows ModerationLog pattern."""
    ACTION_TYPES = [
        ('delete', 'Review Deleted'),
        ('restore', 'Review Restored'),
        ('dismiss_report', 'Report Dismissed'),
        ('report_reviewed', 'Report Reviewed'),
    ]

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    moderator = models.ForeignKey(
        CustomUser, on_delete=models.PROTECT,
        related_name='review_moderation_actions'
    )
    action_type = models.CharField(
        max_length=20, choices=ACTION_TYPES, default='delete', db_index=True
    )
    review = models.ForeignKey(
        Review, on_delete=models.SET_NULL, null=True,
        related_name='moderation_logs'
    )
    review_id_snapshot = models.IntegerField()
    review_author = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True,
        related_name='moderated_reviews'
    )
    original_body = models.TextField(
        help_text="Original review text preserved for context"
    )
    concept = models.ForeignKey(
        Concept, on_delete=models.SET_NULL, null=True
    )
    reason = models.TextField(blank=True, help_text="Moderator's reason for action")
    internal_notes = models.TextField(
        blank=True,
        help_text="Private staff notes (not shown to user)"
    )
    ip_address = models.GenericIPAddressField(
        null=True, blank=True,
        help_text="IP address of review author at time of action"
    )
    related_report = models.ForeignKey(
        ReviewReport, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='action_logs'
    )

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(
                fields=['-timestamp', 'moderator'], name='reviewmodlog_timestamp_idx'
            ),
            models.Index(
                fields=['action_type', '-timestamp'], name='reviewmodlog_action_idx'
            ),
            models.Index(
                fields=['review_author', '-timestamp'], name='reviewmodlog_author_idx'
            ),
        ]

    def __str__(self):
        return f"{self.get_action_type_display()} by {self.moderator.username} at {self.timestamp}"

    @property
    def review_preview(self):
        """Return truncated original body for display."""
        if len(self.original_body) > 100:
            return self.original_body[:100] + '...'
        return self.original_body


class BannedWord(models.Model):
    """
    Banned words that are automatically blocked in comments.

    Staff can manage this list through the admin interface to filter
    inappropriate content without code changes.
    """
    word = models.CharField(
        max_length=100,
        unique=True,
        help_text="Word or phrase to ban (case-insensitive)"
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether this filter is currently active"
    )
    use_word_boundaries = models.BooleanField(
        default=True,
        help_text="Match whole words only (recommended to avoid false positives)"
    )
    added_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name='banned_words_added'
    )
    added_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(
        blank=True,
        help_text="Internal notes about why this word was banned"
    )

    class Meta:
        ordering = ['word']
        indexes = [
            models.Index(fields=['is_active', 'word']),
        ]

    def __str__(self):
        status = "Active" if self.is_active else "Inactive"
        return f"{self.word} ({status})"


class Checklist(models.Model):
    """
    User-created checklist for a game Concept.

    Checklists are tied to Concepts and apply to all Games within that concept.
    Supports draft/published states and soft deletion.
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('published', 'Published'),
    ]

    # Concept-based relation (like Comment)
    concept = models.ForeignKey(
        'Concept',
        on_delete=models.CASCADE,
        related_name='checklists',
        help_text="The game concept this checklist belongs to"
    )

    # Selected game for trophy items (optional)
    selected_game = models.ForeignKey(
        'Game',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='checklists_using_game',
        help_text="Selected game for trophy items (from this concept's games)"
    )

    # Author info
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='checklists'
    )

    # Content
    title = models.CharField(max_length=200, help_text="Checklist title")
    description = models.TextField(
        max_length=2000,
        blank=True,
        help_text="Checklist description/overview"
    )
    thumbnail = models.ImageField(
        upload_to='checklists/thumbnails/',
        blank=True,
        null=True,
        help_text='Main thumbnail image (recommended: 800x800px, max 5MB)'
    )

    # Status
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='draft',
        db_index=True
    )

    # Vote count (denormalized for sorting efficiency, like Comment)
    upvote_count = models.PositiveIntegerField(default=0)

    # Usage tracking
    progress_save_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of users who have saved progress on this checklist"
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)

    # Soft delete
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = ChecklistManager()

    class Meta:
        indexes = [
            # Primary query: get checklists for a concept sorted by upvotes
            models.Index(fields=['concept', 'status', '-upvote_count'], name='checklist_concept_votes_idx'),
            # Get all checklists by a profile
            models.Index(fields=['profile', '-created_at'], name='checklist_profile_idx'),
            # Draft lookup for author
            models.Index(fields=['profile', 'status'], name='checklist_author_drafts_idx'),
            # For moderation queue
            models.Index(fields=['is_deleted', 'created_at'], name='checklist_moderation_idx'),
        ]
        ordering = ['-upvote_count', '-created_at']

    def __str__(self):
        return f"{self.title} by {self.profile.psn_username}"

    def soft_delete(self, moderator=None, reason="", request=None):
        """Soft delete preserving data for audit trail."""
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save(update_fields=['is_deleted', 'deleted_at'])

    @property
    def total_items(self):
        """Total number of trackable items across all sections (excludes sub-headers)."""
        return ChecklistItem.objects.filter(section__checklist=self, item_type__in=['item', 'trophy']).count()

    @property
    def is_draft(self):
        return self.status == 'draft'

    @property
    def is_published(self):
        return self.status == 'published'


class ChecklistSection(models.Model):
    """
    A section within a checklist containing grouped items.

    Sections have subtitles and contain ordered items.
    No arbitrary limits on number of sections per checklist.
    """
    checklist = models.ForeignKey(
        Checklist,
        on_delete=models.CASCADE,
        related_name='sections'
    )

    subtitle = models.CharField(max_length=200, help_text="Section subtitle/header")
    description = models.TextField(
        max_length=1000,
        blank=True,
        help_text="Optional section description"
    )
    thumbnail = models.ImageField(
        upload_to='checklists/sections/',
        blank=True,
        null=True,
        help_text='Section thumbnail (recommended: 400x400px, max 2MB)'
    )

    # Ordering
    order = models.PositiveIntegerField(default=0, help_text="Display order within checklist")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']
        indexes = [
            models.Index(fields=['checklist', 'order'], name='section_checklist_order_idx'),
        ]

    def __str__(self):
        return f"{self.subtitle} ({self.checklist.title})"

    @property
    def item_count(self):
        """Total count of trackable items (excludes sub-headers)."""
        return self.items.filter(item_type__in=['item', 'trophy']).count()

    @property
    def total_entry_count(self):
        """Total count of all entries (items + sub-headers)."""
        return self.items.count()


class ChecklistItem(models.Model):
    """
    Individual item within a checklist section.

    Items can be checked off by users to track progress.
    Sub-headers are visual separators that cannot be checked off.
    No arbitrary limits on number of items per section.
    """
    ITEM_TYPE_CHOICES = [
        ('item', 'Item'),
        ('sub_header', 'Sub-Header'),
        ('image', 'Image'),
        ('text_area', 'Text Area'),
        ('trophy', 'Trophy'),
    ]

    section = models.ForeignKey(
        ChecklistSection,
        on_delete=models.CASCADE,
        related_name='items'
    )

    text = models.CharField(max_length=2000, help_text="Item description/task")

    item_type = models.CharField(
        max_length=20,
        choices=ITEM_TYPE_CHOICES,
        default='item',
        help_text='Type of checklist entry'
    )

    # Optional: link to specific trophy (for future use)
    trophy_id = models.IntegerField(
        null=True,
        blank=True,
        help_text="Optional trophy_id if this item relates to a specific trophy"
    )

    # Image for image-type items
    image = models.ImageField(
        upload_to='checklists/items/',
        blank=True,
        null=True,
        help_text='Image for item_type=image (premium only, max 2MB)'
    )

    # Ordering
    order = models.PositiveIntegerField(default=0, help_text="Display order within section")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']
        indexes = [
            models.Index(fields=['section', 'order'], name='item_section_order_idx'),
            models.Index(fields=['section', 'item_type'], name='item_section_type_idx'),
        ]

    @property
    def is_sub_header(self):
        """Check if this is a sub-header."""
        return self.item_type == 'sub_header'

    def __str__(self):
        if self.item_type == 'image':
            return f"[Image] ({self.section.subtitle})"
        elif self.item_type == 'text_area':
            return f"[Text Area] ({self.section.subtitle})"
        elif self.item_type == 'trophy':
            return f"[Trophy] {self.text} ({self.section.subtitle})"
        prefix = "[Header] " if self.item_type == 'sub_header' else ""
        truncated = f"{self.text[:50]}..." if len(self.text) > 50 else self.text
        return f"{prefix}{truncated} ({self.section.subtitle})"

    def clean(self):
        """Validate item data."""
        pass

    def save(self, *args, **kwargs):
        """Validate image, text_area, and trophy items before saving."""
        from django.core.exceptions import ValidationError

        # Validate image items
        if self.item_type == 'image':
            if not self.image:
                raise ValidationError("Image items must have an image.")
            # Allow optional caption in text field
        elif self.image:
            # Clear image field if not image type
            self.image = None

        # Validate text_area items
        if self.item_type == 'text_area':
            if not self.text or not self.text.strip():
                raise ValidationError("Text area items must have content.")
            if len(self.text) > 2000:
                raise ValidationError("Text area content too long (max 2000 characters).")
            # Clear image field for text areas
            if self.image:
                self.image = None

        # Validate trophy items
        if self.item_type == 'trophy':
            if not self.trophy_id:
                raise ValidationError("Trophy items must have a trophy_id.")
            # Clear image field for trophies
            if self.image:
                self.image = None

        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        """Delete associated image file when item deleted."""
        if self.image:
            self.image.delete(save=False)
        super().delete(*args, **kwargs)


class ChecklistVote(models.Model):
    """
    Upvote on a checklist. One vote per profile per checklist.
    Following CommentVote pattern.
    """
    checklist = models.ForeignKey(
        Checklist,
        on_delete=models.CASCADE,
        related_name='votes'
    )
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='checklist_votes'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['checklist', 'profile']
        indexes = [
            models.Index(fields=['checklist', 'profile'], name='checklistvote_unique_idx'),
            models.Index(fields=['profile'], name='checklistvote_profile_idx'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username} upvoted {self.checklist.title}"


class UserChecklistProgress(models.Model):
    """
    Tracks a user's progress on a checklist.

    Premium users can save progress on any checklist.
    Non-premium users can only save progress on their OWN checklists.
    """
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='checklist_progress'
    )
    checklist = models.ForeignKey(
        Checklist,
        on_delete=models.CASCADE,
        related_name='user_progress'
    )

    # Track completed items as JSON array of item IDs
    completed_items = models.JSONField(
        default=list,
        help_text="List of completed ChecklistItem IDs"
    )

    # Denormalized progress tracking
    items_completed = models.PositiveIntegerField(default=0)
    total_items = models.PositiveIntegerField(default=0)
    progress_percentage = models.FloatField(default=0.0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_activity = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'checklist']
        indexes = [
            models.Index(fields=['profile', 'checklist'], name='userprogress_unique_idx'),
            models.Index(fields=['profile', '-last_activity'], name='userprogress_activity_idx'),
            models.Index(fields=['checklist', 'progress_percentage'], name='userprogress_completion_idx'),
        ]

    def __str__(self):
        return f"{self.profile.psn_username}'s progress on {self.checklist.title}"

    def update_progress(self):
        """Recalculate progress statistics."""
        total = self.checklist.total_items
        completed = len(self.completed_items)
        self.items_completed = completed
        self.total_items = total
        self.progress_percentage = (completed / total * 100) if total > 0 else 0.0
        self.save(update_fields=['completed_items', 'items_completed', 'total_items', 'progress_percentage', 'updated_at', 'last_activity'])

    def mark_item_complete(self, item_id):
        """Mark an item as complete."""
        if item_id not in self.completed_items:
            self.completed_items.append(item_id)
            self.update_progress()

    def mark_item_incomplete(self, item_id):
        """Mark an item as incomplete."""
        if item_id in self.completed_items:
            self.completed_items.remove(item_id)
            self.update_progress()


class ChecklistReport(models.Model):
    """
    User report for checklist moderation review.
    Following CommentReport pattern.
    """
    REPORT_REASONS = [
        ('spam', 'Spam'),
        ('inappropriate', 'Inappropriate Content'),
        ('misinformation', 'Misinformation/Inaccurate'),
        ('plagiarism', 'Plagiarism'),
        ('other', 'Other'),
    ]
    REPORT_STATUS = [
        ('pending', 'Pending Review'),
        ('reviewed', 'Reviewed'),
        ('dismissed', 'Dismissed'),
        ('action_taken', 'Action Taken'),
    ]

    checklist = models.ForeignKey(
        Checklist,
        on_delete=models.CASCADE,
        related_name='reports'
    )
    reporter = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='submitted_checklist_reports'
    )
    reason = models.CharField(max_length=20, choices=REPORT_REASONS)
    details = models.TextField(
        max_length=500,
        blank=True,
        help_text="Additional context for the report"
    )
    status = models.CharField(
        max_length=20,
        choices=REPORT_STATUS,
        default='pending'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_checklist_reports'
    )
    admin_notes = models.TextField(blank=True)

    class Meta:
        unique_together = ['checklist', 'reporter']
        indexes = [
            models.Index(fields=['status', '-created_at'], name='checklist_report_status_idx'),
            models.Index(fields=['checklist'], name='checklist_report_checklist_idx'),
        ]

    def __str__(self):
        return f"Report on {self.checklist.title} by {self.reporter.psn_username}"


class MonthlyRecap(models.Model):
    """
    Stores cached monthly recap data for a profile.

    Follows the same denormalization pattern as ProfileGamification - pre-computing
    stats to avoid expensive aggregation queries on every view. Recaps become
    immutable once the month ends (is_finalized=True).

    Access control:
    - All users can view their current month's recap
    - Premium users can access previous months' recaps
    """
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='monthly_recaps'
    )
    year = models.PositiveIntegerField()
    month = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(12)]
    )

    # Trophy aggregates
    total_trophies_earned = models.PositiveIntegerField(default=0)
    bronzes_earned = models.PositiveIntegerField(default=0)
    silvers_earned = models.PositiveIntegerField(default=0)
    golds_earned = models.PositiveIntegerField(default=0)
    platinums_earned = models.PositiveIntegerField(default=0)

    # Game stats
    games_started = models.PositiveIntegerField(default=0)
    games_completed = models.PositiveIntegerField(default=0)

    # Highlight data (JSON for flexibility)
    platinums_data = models.JSONField(
        default=list,
        blank=True,
        help_text='List of platinum dicts: [{game_name, game_image, earned_date, earn_rate}]'
    )
    rarest_trophy_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Rarest trophy: {name, game, earn_rate, icon_url, trophy_type}'
    )
    most_active_day = models.JSONField(
        default=dict,
        blank=True,
        help_text='Most active day: {date, day_name, trophy_count}'
    )
    activity_calendar = models.JSONField(
        default=dict,
        blank=True,
        help_text='Activity calendar: {days: [{day, count, level}], max_count, total_active_days, first_day_weekday, days_in_month}'
    )
    streak_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Streak data: {longest_streak, streak_start, streak_end, total_active_days}'
    )
    time_analysis_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Time of day analysis: {periods: {morning: N, afternoon: N, evening: N, night: N}, most_active_period, most_active_count}'
    )

    # Quiz data (denormalized for historical accuracy)
    quiz_total_trophies_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Total trophies quiz data: {correct_value, options: [numbers]}'
    )
    quiz_rarest_trophy_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Rarest trophy quiz data: {correct_trophy_id, options: [{id, name, icon_url, game, trophy_type}]}'
    )
    quiz_active_day_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Active day quiz data: {correct_day, correct_day_name, correct_count, day_counts, day_names}'
    )

    # Badge/XP stats
    badge_xp_earned = models.PositiveIntegerField(
        default=0,
        help_text="Badge XP earned in this month, bucketed from the engine's stage/badge completion "
                  "dates (badge_xp.monthly_xp). Snapshotted at generation; there is no XP ledger.",
    )
    badges_earned_count = models.PositiveIntegerField(default=0)
    taste_data = models.JSONField(
        default=dict, blank=True,
        help_text="Top genre + franchise for the month (get_taste_for_month).",
    )
    community_comparison_data = models.JSONField(
        default=dict, blank=True,
        help_text="This month's headline game vs the community's denormed stats "
                  "(get_community_comparison_for_month).",
    )
    month_in_history_data = models.JSONField(
        default=dict, blank=True,
        help_text="This same month across the hunter's other years, plus a first-platinum anniversary "
                  "when one falls here (get_month_in_history).",
    )
    badges_data = models.JSONField(
        default=list,
        blank=True,
        help_text='List of badges earned: [{name, tier, series_slug, image_url}]'
    )
    badge_progress_quiz_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Badge progress quiz data: {correct_badge_id, correct_badge_name, correct_progress_pct, correct_completed, correct_required, options: [{id, name, series, icon_url}]}'
    )

    # Comparison data
    comparison_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Comparison stats: {vs_prev_month_pct, personal_bests: []}'
    )

    # Status
    is_finalized = models.BooleanField(
        default=False,
        help_text='True once the month ends and stats are locked'
    )
    email_sent = models.BooleanField(
        default=False,
        help_text='True if recap notification email has been sent to user'
    )
    email_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when recap email was sent'
    )
    has_been_viewed = models.BooleanField(
        default=False,
        help_text='True once the user has viewed this recap on the slides page'
    )
    notification_sent = models.BooleanField(
        default=False,
        help_text='True if recap in-app notification has been sent to user'
    )
    notification_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when recap notification was sent'
    )
    generated_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['profile', 'year', 'month']
        ordering = ['-year', '-month']
        indexes = [
            models.Index(fields=['profile', 'year', 'month'], name='monthlyrecap_profile_ym_idx'),
            models.Index(fields=['year', 'month', 'is_finalized'], name='monthlyrecap_ym_final_idx'),
            models.Index(fields=['profile', 'is_finalized'], name='monthlyrecap_profile_final_idx'),
        ]
        verbose_name = 'Monthly Recap'
        verbose_name_plural = 'Monthly Recaps'

    def __str__(self):
        return f"{self.profile.psn_username} - {self.year}/{self.month:02d}"

    @property
    def month_name(self):
        """Return the full month name (e.g., 'January')"""
        import calendar
        return calendar.month_name[self.month]

    @property
    def short_month_name(self):
        """Return abbreviated month name (e.g., 'Jan')"""
        import calendar
        return calendar.month_abbr[self.month]


# ---------- Game Lists ----------

# Tier limits for game lists
GAME_LIST_FREE_MAX_LISTS = 3
GAME_LIST_FREE_MAX_ITEMS = 100


class GameList(models.Model):
    """
    User-created game collection. Users can organize games into named lists
    (e.g., "My Backlog", "Favorites", "Best Platinums").

    Free users: up to 3 private lists, 100 games each.
    Premium users: unlimited lists/games, public visibility, notes on items.
    """
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='game_lists'
    )
    name = models.CharField(max_length=200)
    description = models.TextField(max_length=1000, blank=True)
    is_public = models.BooleanField(default=False)
    selected_theme = models.CharField(
        max_length=50, blank=True, default='',
        help_text='Selected gradient theme key for list background (premium only).'
    )

    # Denormalized counts
    game_count = models.PositiveIntegerField(default=0)
    like_count = models.PositiveIntegerField(default=0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Soft delete
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['profile', 'is_deleted'], name='gl_profile_deleted_idx'),
            models.Index(fields=['is_public', 'is_deleted', '-like_count'], name='gl_public_likes_idx'),
            models.Index(fields=['is_public', 'is_deleted', '-created_at'], name='gl_public_created_idx'),
        ]
        ordering = ['-updated_at']

    def __str__(self):
        return f"{self.name} by {self.profile.psn_username}"

    def soft_delete(self):
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save(update_fields=['is_deleted', 'deleted_at'])

    @property
    def first_game_image(self):
        """Return the title_image of the first game in the list (for auto-thumbnail)."""
        first_item = self.items.select_related('game').order_by('position').first()
        if first_item and first_item.game.title_image:
            return first_item.game.title_image
        return None


class GameListItem(models.Model):
    """
    A game entry within a GameList. Tracks position for custom ordering
    and optional personal notes (premium only).
    """
    game_list = models.ForeignKey(
        GameList,
        on_delete=models.CASCADE,
        related_name='items'
    )
    game = models.ForeignKey(
        Game,
        on_delete=models.CASCADE,
        related_name='list_appearances'
    )
    note = models.CharField(max_length=500, blank=True)
    position = models.PositiveIntegerField(default=0)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['game_list', 'game']
        indexes = [
            models.Index(fields=['game_list', 'position'], name='gli_list_position_idx'),
        ]
        ordering = ['position']

    def __str__(self):
        return f"{self.game.title_name} in {self.game_list.name}"


class GameListLike(models.Model):
    """Tracks likes on public game lists (one per user per list)."""
    game_list = models.ForeignKey(
        GameList,
        on_delete=models.CASCADE,
        related_name='likes'
    )
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name='liked_lists'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['game_list', 'profile']

    def __str__(self):
        return f"{self.profile.psn_username} likes {self.game_list.name}"


# ─── Archived A-Z Challenge data (retired Challenge system, Lane 2 teardown) ─────

class ArchivedAZChallenge(models.Model):
    """Frozen A-Z Platinum Challenge progress, preserved when the Challenge system was retired.

    One row per archived A-Z challenge, keyed on stable PSN ids (psn_username + per-slot
    np_communication_id) so a future rebuilt Challenge system can re-import it. Read-only historical
    data, not wired into any live feature. Populated by the teardown migration from the dropped
    Challenge / AZChallengeSlot tables. Calendar/Genre progress was intentionally NOT preserved.
    """
    psn_username = models.CharField(max_length=32, db_index=True)
    profile = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    name = models.CharField(max_length=75, blank=True, default='')
    completed_count = models.PositiveIntegerField(default=0)
    is_complete = models.BooleanField(default=False)
    was_deleted = models.BooleanField(default=False, help_text="The source challenge was soft-deleted at archive time.")
    created_at = models.DateTimeField(null=True, blank=True, help_text="Original challenge creation time.")
    slots = models.JSONField(default=list, help_text="[{letter, game_np_communication_id, game_title, is_completed, completed_at}]")
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['psn_username']

    def __str__(self):
        return f"Archived A-Z ({self.psn_username}, {self.completed_count}/26)"


class ProfileCardSettings(models.Model):
    """
    Per-user profile card preferences: theme, public forum signature toggle,
    and pre-render cache metadata.

    The public_sig_token forms the URL for the publicly-accessible forum
    signature image. Users can regenerate the token to invalidate old embeds.
    """
    profile = models.OneToOneField(
        Profile,
        on_delete=models.CASCADE,
        related_name='card_settings',
        primary_key=True,
    )

    # Public access control
    public_sig_enabled = models.BooleanField(
        default=False,
        help_text='Whether the public forum signature URL is active.',
    )
    public_sig_token = models.UUIDField(
        default=uuid.uuid4, unique=True, db_index=True,
        help_text='Unique token for the public forum signature URL.',
    )

    # Card customization
    card_theme = models.CharField(
        max_length=50, default='default',
        help_text='Theme key for the profile card background.',
    )

    # Pre-rendered cache metadata
    sig_last_rendered = models.DateTimeField(
        null=True, blank=True,
        help_text='When the forum sig PNG/SVG was last rendered.',
    )
    sig_render_hash = models.CharField(
        max_length=32, blank=True,
        help_text='MD5 of the data used for last render (to skip unchanged).',
    )

    class Meta:
        verbose_name = 'Profile Card Settings'
        verbose_name_plural = 'Profile Card Settings'

    def __str__(self):
        return f"ProfileCardSettings for {self.profile.psn_username}"

    def regenerate_token(self):
        """Generate a new public sig token, invalidating old embed URLs."""
        self.public_sig_token = uuid.uuid4()
        self.save(update_fields=['public_sig_token'])


# ---------- Roadmap System ----------

class Roadmap(models.Model):
    """Staff-authored guide for one ConceptTrophyGroup (base game OR a single DLC).

    Each CTG of a concept has its own Roadmap so base + DLCs can publish,
    lock, and be authored independently. Concept-level navigation (the DLC
    strip on the detail page) joins them by `concept`.
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='roadmaps',
    )
    concept_trophy_group = models.ForeignKey(
        ConceptTrophyGroup, on_delete=models.CASCADE, related_name='roadmaps',
    )
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_roadmaps',
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_roadmaps',
    )
    status = models.CharField(
        max_length=20, default='draft',
        choices=[('draft', 'Draft'), ('published', 'Published')],
    )
    introduction = models.TextField(
        blank=True,
        help_text='Author intro / scope blurb shown at the very top of the '
                  'roadmap detail page. Reads ahead of General Tips: what this '
                  'guide covers vs. what to know while playing.',
    )
    general_tips = models.TextField(blank=True)
    youtube_url = models.URLField(blank=True)
    # Cached YouTube channel info from oEmbed lookup. Populated on save when
    # youtube_url is set/changed; cleared when youtube_url is cleared. Empty
    # strings (not null) keep the template-side `{% if %}` checks simple.
    youtube_channel_name = models.CharField(max_length=200, blank=True)
    youtube_channel_url = models.URLField(blank=True)

    # Author-supplied metadata, distinct from community ratings.
    difficulty = models.PositiveSmallIntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text='Author-assessed difficulty (1-10). Distinct from community ratings.',
    )
    estimated_hours = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text='Author-estimated hours to complete this trophy group.',
    )
    min_playthroughs = models.PositiveSmallIntegerField(
        default=1,
        help_text='Minimum playthroughs required for all trophies.',
    )
    # Publisher-curated suppression list: profiles in here are excluded
    # from the reader's author / contributor display even though their
    # created_by / last_edited_by FKs still point at this roadmap. Use
    # case: a publisher makes a one-off typo fix and doesn't want to
    # be credited as an author on someone else's guide. Per-roadmap so
    # the same publisher can stay credited on roadmaps they actually
    # contributed to. Publisher role required to mutate (see API).
    hidden_authors = models.ManyToManyField(
        Profile, related_name='hidden_from_roadmaps', blank=True,
        help_text='Profiles to hide from the public author/contributor '
                  'display for this roadmap.',
    )
    # Trial-writer assignment list: profiles with the global `trial`
    # role who have been granted writer powers on THIS roadmap by a
    # publisher. Lets the team vet new writers on a per-guide basis
    # before granting the global writer role. The escalation lives in
    # `roadmap_permissions.has_roadmap_role` — a trial user in this
    # set passes any `min_role='writer'` gate on this roadmap; trial
    # users not in this set look indistinguishable from `none`.
    # Publisher role required to mutate (see API).
    trial_writers = models.ManyToManyField(
        Profile, related_name='trial_assigned_roadmaps', blank=True,
        help_text='Trial-role profiles granted writer powers on this '
                  'roadmap. Has no effect on non-trial profiles.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['concept', 'concept_trophy_group']
        indexes = [
            models.Index(fields=['status'], name='roadmap_status_idx'),
            models.Index(
                fields=['concept', 'concept_trophy_group'],
                name='roadmap_concept_ctg_idx',
            ),
        ]
        ordering = [
            'concept_trophy_group__sort_order',
            'concept_trophy_group__trophy_group_id',
        ]

    def __str__(self):
        return f"Roadmap: {self.concept.unified_title} ({self.concept_trophy_group.display_name})"

    @property
    def is_published(self):
        return self.status == 'published'

    @property
    def is_draft(self):
        return self.status == 'draft'

    @property
    def online_required(self):
        """True if any trophy guide on this roadmap is flagged is_online.

        Derived rather than stored to keep the rollup in lockstep with the
        per-trophy flags writers actually set. If you tag a single trophy as
        online, the roadmap surfaces "Online required" automatically.

        Uses ``.all()`` (not ``.filter()``) so the author preview path works:
        the branch overlay swaps in a Python list via _prefetched_objects_cache,
        which ``.all()`` honors but ``.filter()`` would bypass.
        """
        return any(g.is_online for g in self.trophy_guides.all())

    @property
    def missable_count(self):
        """Count of trophy guides on this roadmap flagged is_missable.

        Derived for the same reason as ``online_required``. Iterates ``.all()``
        for prefetch + branch-overlay compatibility (see ``online_required``).
        """
        return sum(1 for g in self.trophy_guides.all() if g.is_missable)

    @property
    def active_lock(self):
        """Return the edit lock iff currently held by a real session (not stale).

        Cached on the instance per request. Pages that surface lock status in
        their UI (game detail, roadmap detail) should select_related the
        'edit_lock' to avoid an extra query.
        """
        if hasattr(self, '_active_lock_cache'):
            return self._active_lock_cache
        try:
            lock = self.edit_lock
        except RoadmapEditLock.DoesNotExist:
            self._active_lock_cache = None
            return None
        self._active_lock_cache = None if lock.is_expired() else lock
        return self._active_lock_cache

    def trophy_guides_for_display(self):
        """Real TrophyGuide rows + an unsaved placeholder for the platinum
        trophy if no real row exists for it.

        Platinum is "always shown in the guide" by product policy —
        readers want it surfaced even when the author hasn't written
        anything about it yet (it's the headline trophy of the set).
        Without this, a roadmap whose author skipped the platinum guide
        entirely would render the trophy list with the platinum
        missing, which reads as a content gap rather than a deliberate
        "nothing to say" signal. The placeholder card uses the normal
        template path; the card already handles `guide.body == ''` with
        a "No guide details added yet." line, so no template changes
        are needed beyond using this method as the source.

        Cached per instance (per request). Returns a plain Python list —
        callers that want to iterate twice are free to do so without
        re-querying.
        """
        if hasattr(self, '_guides_for_display_cache'):
            return self._guides_for_display_cache

        guides = list(self.trophy_guides.all())
        existing_trophy_ids = {g.trophy_id for g in guides}
        # Find the platinum trophy for this roadmap's CTG via the
        # concept's first game (multi-platform concepts have identical
        # trophy sets per CTG, so first is fine for platinum identity).
        concept = getattr(self.concept_trophy_group, 'concept', None)
        game = concept.games.first() if concept else None
        if game is None:
            self._guides_for_display_cache = guides
            return guides
        platinum = game.trophies.filter(
            trophy_group_id=self.concept_trophy_group.trophy_group_id,
            trophy_type='platinum',
        ).first()
        if platinum and platinum.trophy_id not in existing_trophy_ids:
            # Unsaved placeholder: surfaces as a card in the reader
            # but doesn't hit the DB. order=999_999 pushes it to the
            # end of the default-sorted list (authors typically use
            # small order values for their real entries).
            placeholder = TrophyGuide(
                roadmap=self,
                trophy_id=platinum.trophy_id,
                body='',
                youtube_url='',
                order=999_999,
            )
            guides.append(placeholder)
        self._guides_for_display_cache = guides
        return guides

    def contributors(self):
        """Return distinct Profiles who created or last-edited any part of this roadmap.

        Unions: roadmap.created_by, roadmap.last_edited_by, and the
        created_by/last_edited_by of every Step and TrophyGuide on this
        roadmap. Profiles in `hidden_authors` are excluded — the FK
        history still exists in the DB (useful for moderation /
        attribution audits) but they don't appear on the reader's
        author display. Cached on the instance per request.
        """
        if not hasattr(self, '_contributors_cache'):
            profile_ids = set()
            if self.created_by_id:
                profile_ids.add(self.created_by_id)
            if self.last_edited_by_id:
                profile_ids.add(self.last_edited_by_id)
            for step in self.steps.all():
                if step.created_by_id:
                    profile_ids.add(step.created_by_id)
                if step.last_edited_by_id:
                    profile_ids.add(step.last_edited_by_id)
            for guide in self.trophy_guides.all():
                if guide.created_by_id:
                    profile_ids.add(guide.created_by_id)
                if guide.last_edited_by_id:
                    profile_ids.add(guide.last_edited_by_id)
            if not profile_ids:
                self._contributors_cache = []
            else:
                # Single SQL: filter by union, exclude hidden via
                # subquery. Avoids the per-request second query that
                # `hidden_authors.values_list(...)` would otherwise
                # cost on pages listing many roadmaps.
                self._contributors_cache = list(
                    Profile.objects
                    .filter(id__in=profile_ids)
                    .exclude(id__in=self.hidden_authors.values('id'))
                    .order_by('psn_username')
                )
        return self._contributors_cache


class RoadmapStep(models.Model):
    """An ordered high-level stage/step within a roadmap.

    Examples: 'Complete first playthrough', 'Clean up collectibles'.
    Each step can have associated trophies via RoadmapStepTrophy.
    """
    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='steps',
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    youtube_url = models.URLField(blank=True)
    youtube_channel_name = models.CharField(max_length=200, blank=True)
    youtube_channel_url = models.URLField(blank=True)
    order = models.PositiveIntegerField(default=0)
    # Ordered list of {url, alt, caption}. Rendered as a thumbnail grid below
    # the step description. Inline images live inside `description` markdown.
    gallery_images = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_roadmap_steps',
        help_text='Profile that originally created this step. Used for writer-ownership scoping (writers can only edit steps they created).'
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_roadmap_steps',
    )

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"Step {self.order}: {self.title}"


class RoadmapStepTrophy(models.Model):
    """Associates a trophy with a roadmap step by PSN trophy_id.

    Uses trophy_id (IntegerField) instead of FK to Trophy because trophies
    belong to Game, not Concept, and a Concept can span multiple game stacks.
    trophy_id values are consistent across stacks within a concept.
    """
    step = models.ForeignKey(
        RoadmapStep, on_delete=models.CASCADE, related_name='step_trophies'
    )
    trophy_id = models.IntegerField()
    order = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ['step', 'trophy_id']
        ordering = ['order']

    def __str__(self):
        return f"StepTrophy: step={self.step_id}, trophy_id={self.trophy_id}"


class TrophyGuide(models.Model):
    """Per-trophy guide text within a roadmap.

    Every trophy in the roadmap's trophy group can have its own mini guide
    section with tips and walkthrough text.
    """
    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='trophy_guides',
    )
    trophy_id = models.IntegerField()
    body = models.TextField()
    youtube_url = models.URLField(blank=True)
    youtube_channel_name = models.CharField(max_length=200, blank=True)
    youtube_channel_url = models.URLField(blank=True)
    order = models.PositiveIntegerField(default=0)
    is_missable = models.BooleanField(default=False)
    is_online = models.BooleanField(default=False)
    is_unobtainable = models.BooleanField(default=False)
    # Optional phase tag — when in the playthrough this trophy belongs.
    # Choices defined in trophies/util_modules/trophy_phases.py. Blank = unphased.
    phase = models.CharField(
        max_length=20, blank=True, default='',
        help_text='Recommended phase of the playthrough (story / grindy / endgame / etc).'
    )
    # Ordered list of {url, alt, caption}. Rendered as a thumbnail grid below
    # the guide body. Inline images live inside `body` markdown.
    gallery_images = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_trophy_guides',
        help_text='Profile that originally wrote this trophy guide. Used for writer-ownership scoping.'
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_trophy_guides',
    )

    class Meta:
        unique_together = ['roadmap', 'trophy_id']
        ordering = ['order']

    def __str__(self):
        return f"TrophyGuide: roadmap={self.roadmap_id}, trophy_id={self.trophy_id}"


class RoadmapCollectibleType(models.Model):
    """A user-defined collectible category for a roadmap.

    Authors define types like "Riddler Trophy" or "Audio Log" once per
    roadmap, then reference them inline from any markdown text via
    `[[slug]]` syntax. The reader-side markdown filter swaps those tokens
    for color-coded pills that bridge scattered mentions across the
    guide.

    Set-level ownership: the writer who creates the FIRST type for a
    roadmap implicitly owns the whole set. Other writers can't add,
    edit, or delete types until the set is empty again. Editors+ bypass.
    Owner is derived from the oldest type's `created_by_id` rather than
    a stored field so deletion of all types naturally releases the set
    for the next writer.
    """
    COLOR_CHOICES = [
        ('primary', 'Primary'),
        ('secondary', 'Secondary'),
        ('accent', 'Accent'),
        ('info', 'Info'),
        ('success', 'Success'),
        ('warning', 'Warning'),
        ('error', 'Error'),
    ]

    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='collectible_types',
    )
    name = models.CharField(
        max_length=100,
        help_text='Singular form, used per-item ("Journal", "Riddler Trophy").',
    )
    # English pluralization is irregular ("Journal Entry" -> "Journal Entries",
    # "Riddler Trophy" -> "Riddler Trophies"), so authors enter the plural
    # explicitly. Falls back to `name` when blank so existing types render
    # without breaking. Used wherever the type is treated as a category:
    # filter chips, per-type progress cards, inline `[[slug]]` pills.
    name_plural = models.CharField(
        max_length=100, blank=True,
        help_text='Plural / category form ("Journals", "Journal Entries"). '
                  'Falls back to the singular name when blank.',
    )
    # Slug is derived from `name` on first save and is read-only afterwards
    # so existing `[[slug]]` references in markdown don't silently break
    # when a type is renamed.
    slug = models.SlugField(max_length=50)
    color = models.CharField(max_length=20, choices=COLOR_CHOICES, default='primary')
    icon = models.CharField(max_length=4, blank=True, help_text='Optional emoji prefix.')
    description = models.CharField(max_length=200, blank=True)
    total_count = models.PositiveIntegerField(null=True, blank=True)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_collectible_types',
        help_text='Profile that originally created this type. Set ownership is derived from the oldest type by created_by.',
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_collectible_types',
    )

    class Meta:
        unique_together = ['roadmap', 'slug']
        ordering = ['order', 'id']

    def __str__(self):
        return f"CollectibleType: roadmap={self.roadmap_id}, slug={self.slug}"

    @property
    def display_name_plural(self):
        """Plural form, falling back to singular when not explicitly set.

        Use anywhere the type reads as a category — filter chips,
        progress headers, inline `[[slug]]` pills. Single-item references
        (e.g. an item row labeled "Journal #3") use `.name` directly.
        """
        return self.name_plural or self.name


class RoadmapCollectibleArea(models.Model):
    """First-class area / chapter grouping for collectibles within a roadmap.

    Authored once per roadmap and selected (not retyped) per item, so the
    "Chapter 1" you set on Riddler Trophy #1 is byte-for-byte the same
    "Chapter 1" you pick later for Audio Log #3. That consistency is what
    drives the reader-side group-by-area sort, the filter chips, and the
    sticky TOC for the Collectibles section.

    Roadmap-scoped (not type-scoped): a "Chapter 1" container holds items
    from any type, so authors can navigate "everything in Chapter 1"
    rather than navigating Riddler Trophies and Audio Logs separately.

    Ownership is set-level (inherited from the parent type's set owner)
    — areas are part of the same author-curated vocabulary the types
    are. If you own the collectibles set, you own its areas.

    Slug is derived from `name` on first save and is read-only afterwards
    so existing items pointing at this area can't get orphaned by a
    rename. Renaming the display name is fine; the slug stays stable.
    """
    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='collectible_areas',
    )
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=50)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_collectible_areas',
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_collectible_areas',
    )

    class Meta:
        unique_together = ['roadmap', 'slug']
        ordering = ['order', 'id']

    def __str__(self):
        return f"CollectibleArea: roadmap={self.roadmap_id}, slug={self.slug}"


class RoadmapCollectibleSubarea(models.Model):
    """A second-level grouping inside a `RoadmapCollectibleArea`.

    Opt-in: authors can organize items / markers within an area into
    sub-areas (e.g. Chapter 1 -> Mansion / Garden / Caves) when the area
    is large or naturally sub-divided. Areas without sub-areas keep the
    original "flat list of items + markers" layout — sub-areas are
    additive, not required.

    Items and markers belong to an area (required) and OPTIONALLY to a
    sub-area within that area. Items with `subarea_id IS NULL` render
    as "loose" inside the area, before / after the sub-area sections.

    Slug is roadmap-scoped (not area-scoped) so `[[subarea:<slug>]]`
    references stay short and unambiguous. Server bumps collisions
    on first save the same way it does for areas (`mansion`,
    `mansion-2`, ...).

    Ownership follows the parent area's set ownership — sub-areas are
    part of the same author-curated vocabulary, no separate gate.
    """
    area = models.ForeignKey(
        RoadmapCollectibleArea,
        on_delete=models.CASCADE,
        related_name='subareas',
    )
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=50)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_collectible_subareas',
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_collectible_subareas',
    )

    class Meta:
        # Slug uniqueness scoped to the roadmap so [[subarea:slug]]
        # tokens resolve unambiguously. We can't put a single index on
        # roadmap_id (subarea doesn't carry the FK directly) — the
        # merge service enforces uniqueness in app code via the
        # roadmap-wide slug set passed into _apply_collectible_subareas.
        unique_together = ['area', 'slug']
        ordering = ['order', 'id']

    def __str__(self):
        return f"CollectibleSubarea: area={self.area_id}, slug={self.slug}"


class RoadmapCollectibleItem(models.Model):
    """A single collectible within a type — the unit a player checks off.

    Authored alongside the parent type in the editor. Structurally mirrors
    a TrophyGuide row: optional markdown `body`, optional `gallery_images`
    (inline + thumbnail strip), optional `youtube_url` with cached channel
    attribution. Collectible-specific fields take the place of the trophy
    flags / phase pickers: FK to a `RoadmapCollectibleArea`, plus
    `is_missable` and `is_dlc` booleans.

    Ownership is set-level (inherited from the parent type's set owner).
    Items do NOT carry their own writer-edit-own gate; if you own the
    type set on this roadmap, you can edit any item in any type.
    """
    collectible_type = models.ForeignKey(
        RoadmapCollectibleType,
        on_delete=models.CASCADE,
        related_name='items',
    )
    name = models.CharField(max_length=200)
    # Optional area FK — null means the item lands in the trailing "Misc"
    # group. SET_NULL on delete so removing an area orphans items into
    # Misc rather than nuking the items along with it.
    area = models.ForeignKey(
        RoadmapCollectibleArea,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='items',
    )
    # Optional sub-area FK within the parent area. Null means "loose"
    # (the item renders directly in the area, not inside a sub-area
    # section). SET_NULL on delete so removing a sub-area orphans
    # its items back to loose rather than nuking them.
    subarea = models.ForeignKey(
        RoadmapCollectibleSubarea,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='items',
    )
    # Optional rich notes — same markdown render pipeline as TrophyGuide.body.
    body = models.TextField(blank=True)
    # YouTube link + cached channel attribution (oEmbed) — same shape as
    # the existing youtube fields on Roadmap / RoadmapStep / TrophyGuide.
    youtube_url = models.URLField(blank=True)
    youtube_channel_name = models.CharField(max_length=200, blank=True)
    youtube_channel_url = models.URLField(blank=True)
    # Ordered list of {url, alt, caption} — same shape as roadmap step
    # and trophy guide galleries. Inline images live inside `body`.
    gallery_images = models.JSONField(default=list, blank=True)
    is_missable = models.BooleanField(default=False)
    is_dlc = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_collectible_items',
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_collectible_items',
    )

    class Meta:
        ordering = ['order', 'id']
        indexes = [
            models.Index(
                fields=['collectible_type', 'order'],
                name='ci_type_order_idx',
            ),
        ]

    def __str__(self):
        return f"CollectibleItem: type={self.collectible_type_id}, name={self.name[:40]!r}"


class RoadmapAreaMarker(models.Model):
    """A trophy-reference nav anchor inside a collectible area's playthrough sequence.

    Authors use these to flag "you'll earn trophy X around this point in the
    playthrough" without making it a checkable collectible. Renders inline
    in the area's items list, ordered by `order` interleaved with items
    (which share the same per-area numeric order space). Click in the
    reader jumps to the trophy guide row via the existing
    `#trophy-guide-<id>` deep link.

    Markers do NOT contribute to type counts, area completion, missable
    aggregates, or any user-progress signal — they are pure navigation.
    """
    area = models.ForeignKey(
        RoadmapCollectibleArea,
        on_delete=models.CASCADE,
        related_name='markers',
    )
    # Optional sub-area FK within the parent area. Same pattern as
    # `RoadmapCollectibleItem.subarea`: null means "loose" (the marker
    # renders directly in the area), set means the marker belongs to
    # a sub-area section. SET_NULL so deleting a sub-area orphans
    # its markers back to loose rather than nuking them.
    subarea = models.ForeignKey(
        'RoadmapCollectibleSubarea',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='markers',
    )
    # PSN trophy_id (matches Trophy.trophy_id, an integer scoped to the
    # game's trophy set). Stored as IntegerField to mirror the existing
    # trophy_id columns elsewhere in the schema.
    trophy_id = models.IntegerField()
    # Shares the area's item order space — render-time interleave is by
    # `order` regardless of kind so the playthrough sequence is preserved.
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_area_markers',
    )
    last_edited_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='last_edited_area_markers',
    )

    class Meta:
        ordering = ['order', 'id']
        indexes = [
            models.Index(
                fields=['area', 'order'],
                name='area_marker_order_idx',
            ),
        ]

    def __str__(self):
        return f"AreaMarker: area={self.area_id}, trophy_id={self.trophy_id}"


class UserCollectibleProgress(models.Model):
    """Per-user found state for a collectible item.

    One row per (profile, item) pair when a player has marked the item
    found. Absence of a row means not found. We intentionally don't model
    "unfound" rows — toggling off deletes the row — so the table only
    ever stores positive progress signal.

    Anonymous users persist their progress to localStorage instead; this
    model only exists for logged-in players who want cross-device sync.
    """
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='collectible_progress',
    )
    item = models.ForeignKey(
        RoadmapCollectibleItem, on_delete=models.CASCADE, related_name='user_progress',
    )
    found_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['profile', 'item']
        indexes = [
            models.Index(
                fields=['profile', 'item'],
                name='ci_progress_lookup_idx',
            ),
        ]

    def __str__(self):
        return f"UserCollectibleProgress: profile={self.profile_id}, item={self.item_id}"


class RoadmapEditLock(models.Model):
    """Single-writer guide-level edit lock with idle and absolute-time expiry.

    Acquired when a user opens the editor; refreshed by JS heartbeats every
    couple of minutes; auto-expires after 15 minutes of idle OR 1 hour total
    (whichever comes first). The `branch_payload` JSONField holds in-progress
    edits as a draft; autosaves write here and never touch live records. An
    explicit "Save" merges the payload into live records, creates a
    RoadmapRevision, and releases the lock. Cancel/expire discards the branch.
    """
    IDLE_TIMEOUT = timedelta(minutes=15)
    HARD_CAP = timedelta(hours=1)
    # v2 collapsed RoadmapTab into Roadmap (one Roadmap per CTG). The branch
    # payload is now a flat per-roadmap snapshot rather than a `tabs[]`
    # wrapper, so v1 payloads are not migration-compatible and must be
    # discarded.
    PAYLOAD_VERSION = 2

    roadmap = models.OneToOneField(
        Roadmap, on_delete=models.CASCADE, related_name='edit_lock'
    )
    holder = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='held_roadmap_locks'
    )
    acquired_at = models.DateTimeField(default=timezone.now)
    last_heartbeat = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    branch_payload = models.JSONField(default=dict)
    payload_version = models.PositiveSmallIntegerField(default=PAYLOAD_VERSION)

    class Meta:
        verbose_name = 'Roadmap Edit Lock'
        verbose_name_plural = 'Roadmap Edit Locks'
        indexes = [
            models.Index(fields=['expires_at'], name='roadmap_lock_expires_idx'),
        ]

    def __str__(self):
        return f"Lock: roadmap={self.roadmap_id}, holder={self.holder_id}, expires={self.expires_at}"

    def _compute_expires_at(self):
        """Earlier of (last_heartbeat + idle_timeout) and (acquired_at + hard_cap)."""
        idle_expiry = self.last_heartbeat + self.IDLE_TIMEOUT
        hard_cap_expiry = self.acquired_at + self.HARD_CAP
        return min(idle_expiry, hard_cap_expiry)

    def is_expired(self):
        return timezone.now() >= self.expires_at

    def seconds_until_expiry(self):
        return max(0, int((self.expires_at - timezone.now()).total_seconds()))

    def hard_cap_seconds_remaining(self):
        return max(0, int((self.acquired_at + self.HARD_CAP - timezone.now()).total_seconds()))

    @property
    def hard_cap_at(self):
        """Absolute timestamp at which the session cap expires.

        Used by surfaces that show 'lock releases by X' to other writers —
        the idle timer can keep getting extended, so the cap is the firm
        ceiling on how long an outsider may have to wait.
        """
        return self.acquired_at + self.HARD_CAP

    def is_held_by(self, profile):
        return profile is not None and self.holder_id == profile.id

    def heartbeat(self):
        """Bump last_heartbeat to now and recompute expires_at."""
        self.last_heartbeat = timezone.now()
        self.expires_at = self._compute_expires_at()
        self.save(update_fields=['last_heartbeat', 'expires_at'])

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = self._compute_expires_at()
        super().save(*args, **kwargs)


class RoadmapRevision(models.Model):
    """Permanent JSON snapshot of a roadmap, recorded on every explicit save.

    Wiki-style: kept forever. Captures full guide structure (tabs, steps,
    trophy guides, attribution) so a roadmap can be restored to any point in
    time. Restores create a new `restored` revision, so the restore itself
    is auditable.
    """
    ACTION_CREATED = 'created'
    ACTION_EDITED = 'edited'
    ACTION_PUBLISHED = 'published'
    ACTION_UNPUBLISHED = 'unpublished'
    ACTION_RESTORED = 'restored'
    ACTION_FORCE_UNLOCKED = 'force_unlocked'
    ACTION_AUTO_TAKEN_OVER = 'auto_taken_over'

    ACTION_CHOICES = [
        (ACTION_CREATED, 'Created'),
        (ACTION_EDITED, 'Edited'),
        (ACTION_PUBLISHED, 'Published'),
        (ACTION_UNPUBLISHED, 'Unpublished'),
        (ACTION_RESTORED, 'Restored'),
        (ACTION_FORCE_UNLOCKED, 'Force unlocked'),
        (ACTION_AUTO_TAKEN_OVER, 'Auto-taken over (stale lock)'),
    ]

    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='revisions'
    )
    author = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_roadmap_revisions',
        help_text='Profile that triggered this revision. NULL preserves history if profile is later deleted.'
    )
    action_type = models.CharField(max_length=20, choices=ACTION_CHOICES)
    snapshot = models.JSONField(
        help_text='Full guide state after this action: tabs, steps, trophy guides, attribution.'
    )
    summary = models.CharField(
        max_length=200, blank=True,
        help_text='Auto-generated short description (e.g., "edited 3 steps in Story Walkthrough").'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Roadmap Revision'
        verbose_name_plural = 'Roadmap Revisions'
        indexes = [
            models.Index(fields=['roadmap', '-created_at'], name='roadmap_rev_recent_idx'),
            models.Index(fields=['author', '-created_at'], name='roadmap_rev_author_idx'),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"Revision: roadmap={self.roadmap_id}, {self.action_type} @ {self.created_at:%Y-%m-%d %H:%M}"


class RoadmapNote(models.Model):
    """Author-only back-channel notes on a roadmap.

    Notes are meta-content (discussion between authors), separate from the
    lock + branch + revision flow. Posting a note never requires holding the
    edit lock; any writer+ can leave one any time, including while another
    author is mid-session. Notes are NOT serialized into revision snapshots
    because they're discussion, not guide state.

    Three target kinds:
      - the roadmap as a whole (`target_kind='guide'`) — covers what was
        previously split between "guide" and "tab" before each CTG became
        its own roadmap. Surfaced via the General Notes drawer.
      - a specific RoadmapStep (`target_kind='step'`, `target_step` set)
      - a specific TrophyGuide (`target_kind='trophy_guide'`, `target_trophy_guide` set)

    Notes are visible only to writer+ profiles; the public detail page never
    surfaces them.
    """
    TARGET_GUIDE = 'guide'
    TARGET_STEP = 'step'
    TARGET_TROPHY_GUIDE = 'trophy_guide'
    TARGET_KIND_CHOICES = [
        (TARGET_GUIDE, 'Guide'),
        (TARGET_STEP, 'Step'),
        (TARGET_TROPHY_GUIDE, 'Trophy guide'),
    ]

    STATUS_OPEN = 'open'
    STATUS_RESOLVED = 'resolved'
    STATUS_CHOICES = [
        (STATUS_OPEN, 'Open'),
        (STATUS_RESOLVED, 'Resolved'),
    ]

    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='notes',
    )
    target_kind = models.CharField(max_length=20, choices=TARGET_KIND_CHOICES)
    target_step = models.ForeignKey(
        'RoadmapStep', on_delete=models.CASCADE, null=True, blank=True,
        related_name='notes',
    )
    target_trophy_guide = models.ForeignKey(
        'TrophyGuide', on_delete=models.CASCADE, null=True, blank=True,
        related_name='notes',
    )
    author = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authored_roadmap_notes',
    )
    body = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_OPEN)
    resolved_by = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='resolved_roadmap_notes',
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Roadmap Note'
        verbose_name_plural = 'Roadmap Notes'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['roadmap', 'status', 'created_at'], name='roadmap_note_thread_idx'),
            models.Index(fields=['target_step'], name='roadmap_note_step_idx'),
            models.Index(fields=['target_trophy_guide'], name='roadmap_note_guide_idx'),
            models.Index(fields=['author', '-created_at'], name='roadmap_note_author_idx'),
        ]
        constraints = [
            # Enforce that target_<kind> FK is set iff target_kind matches.
            models.CheckConstraint(
                condition=(
                    models.Q(target_kind='guide', target_step__isnull=True, target_trophy_guide__isnull=True)
                    | models.Q(target_kind='step', target_step__isnull=False, target_trophy_guide__isnull=True)
                    | models.Q(target_kind='trophy_guide', target_step__isnull=True, target_trophy_guide__isnull=False)
                ),
                name='roadmap_note_target_consistency',
            ),
        ]

    def __str__(self):
        return f"Note: roadmap={self.roadmap_id}, {self.target_kind}, by {self.author_id} @ {self.created_at:%Y-%m-%d %H:%M}"

    @property
    def is_resolved(self):
        return self.status == self.STATUS_RESOLVED


class RoadmapNoteRead(models.Model):
    """Per-author last-seen tracker for the editor heads-up banner.

    Updated when a writer+ opens the editor for a roadmap. Used to compute
    the "X new notes since you were last here" count surfaced on editor
    open. Resolved notes don't count toward unread (per the design
    decision — if someone closed a loop before you saw it, treat it as
    handled).
    """
    profile = models.ForeignKey(
        Profile, on_delete=models.CASCADE, related_name='roadmap_note_reads'
    )
    roadmap = models.ForeignKey(
        Roadmap, on_delete=models.CASCADE, related_name='note_reads'
    )
    last_read_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = 'Roadmap Note Read'
        verbose_name_plural = 'Roadmap Note Reads'
        unique_together = ['profile', 'roadmap']
        indexes = [
            models.Index(fields=['profile', 'roadmap'], name='roadmap_note_read_idx'),
        ]

    def __str__(self):
        return f"NoteRead: profile={self.profile_id}, roadmap={self.roadmap_id} @ {self.last_read_at:%Y-%m-%d %H:%M}"


# ---------------------------------------------------------------------------
# IGDB Integration Models
# ---------------------------------------------------------------------------

class Company(models.Model):
    """Normalized game company from IGDB (developer, publisher, porter).

    One record per real-world company. Linked to Concepts via the
    ConceptCompany through table, which tracks per-game roles.
    """
    COMPANY_SIZE_CHOICES = [
        (1, '1'),
        (2, '2-10'),
        (3, '11-50'),
        (4, '51-200'),
        (5, '201-500'),
        (6, '501-1000'),
        (7, '1001-5000'),
        (8, '5001-10000'),
        (9, '10001+'),
    ]

    igdb_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=255)
    # Unique, and always slugified on write (`IGDBService._company_slug`): the company page is looked up by
    # slug, so a duplicate 500s it, and an unclean IGDB slug raised NoReverseMatch wherever it was linked.
    slug = models.SlugField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    country = models.IntegerField(null=True, blank=True, help_text='ISO 3166-1 numeric code')
    logo_image_id = models.CharField(max_length=100, blank=True, help_text='IGDB image hash')
    parent = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='subsidiaries'
    )
    company_size = models.IntegerField(
        null=True, blank=True, choices=COMPANY_SIZE_CHOICES
    )
    start_date = models.DateField(null=True, blank=True, help_text='Founding date')
    changed_company = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='previous_identities',
        help_text='Points to new company after merger/rename'
    )
    change_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Materialized browse-tile cover -- see Genre.representative_game. Recomputed by `recompute_tag_covers`.
    representative_game = models.ForeignKey(
        'Game', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )

    # Materialized browse counts (recompute_tag_covers, nightly): the live versions were
    # correlated aggregate subqueries per row, paid by the browse COUNT + page + every scroll
    # fetch (the 2026-08-31 browse-backend audit's landmine). game_count = distinct IGDB ids;
    # version_count = distinct Game rows (all links; ConceptCompany has no visibility flags).
    game_count = models.PositiveIntegerField(default=0)
    version_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name_plural = 'companies'
        ordering = ['name']
        indexes = [
            models.Index(fields=['name'], name='company_name_idx'),
            models.Index(fields=['igdb_id'], name='company_igdb_id_idx'),
            models.Index(fields=['country'], name='company_country_idx'),
        ]

    def logo_url(self, size='logo_med'):
        if not self.logo_image_id:
            return None
        return f'https://images.igdb.com/igdb/image/upload/t_{size}/{self.logo_image_id}.png'

    @property
    def country_info(self):
        """``(flag_emoji, name)`` tuple for the company's country, or None.

        Backed by ``trophies.util_modules.countries``. IGDB supplies country
        as an ISO 3166-1 numeric code; the template-facing templates should
        use ``country_display`` for the ready-to-render string, or this
        property when they need to arrange the flag and name separately.
        """
        from trophies.util_modules.countries import country_info
        return country_info(self.country)

    @property
    def country_display(self):
        """``"🇺🇸 United States"`` style string, or empty string if the
        country code is missing or unknown.
        """
        from trophies.util_modules.countries import country_display
        return country_display(self.country)

    @property
    def is_active(self):
        return self.changed_company is None

    def rename_chain(self):
        """``[self, next identity, ..., current identity]``, following ``changed_company``.

        Cycle-guarded: a rename loop in IGDB data stops at the first repeat. One query per hop.
        """
        chain = [self]
        seen = {self.pk}
        company = self
        while company.changed_company_id is not None:
            if company.changed_company_id in seen:
                break
            seen.add(company.changed_company_id)
            company = company.changed_company
            chain.append(company)
        return chain

    @property
    def current_company(self):
        """Follow the merger/rename chain to find the current company identity."""
        return self.rename_chain()[-1]

    def __str__(self):
        return self.name


class ConceptCompany(models.Model):
    """Links a Concept to a Company with role flags (developer, publisher, etc.).

    One entry per (concept, company) pair. Multiple roles can be true
    simultaneously (e.g. a studio that both developed and published a game).
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='concept_companies'
    )
    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name='company_concepts'
    )
    is_developer = models.BooleanField(default=False)
    is_publisher = models.BooleanField(default=False)
    is_porting = models.BooleanField(default=False)
    is_supporting = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = 'concept companies'
        unique_together = ['concept', 'company']
        indexes = [
            models.Index(fields=['concept'], name='conceptcompany_concept_idx'),
            models.Index(fields=['company'], name='conceptcompany_company_idx'),
            models.Index(fields=['is_developer'], name='conceptcompany_dev_idx'),
            models.Index(fields=['is_publisher'], name='conceptcompany_pub_idx'),
            # Composite indexes powering the per-role Exists() subqueries on
            # the company browse page. Each one lets the planner satisfy
            # "this company has at least one ConceptCompany with role=X" via
            # a single index seek instead of a heap scan.
            models.Index(fields=['company', 'is_developer'], name='cc_company_dev_idx'),
            models.Index(fields=['company', 'is_publisher'], name='cc_company_pub_idx'),
            models.Index(fields=['company', 'is_porting'], name='cc_company_port_idx'),
            models.Index(fields=['company', 'is_supporting'], name='cc_company_support_idx'),
        ]

    def __str__(self):
        roles = []
        if self.is_developer:
            roles.append('Dev')
        if self.is_publisher:
            roles.append('Pub')
        if self.is_porting:
            roles.append('Port')
        if self.is_supporting:
            roles.append('Support')
        return f"{self.company.name} ({', '.join(roles or ['No role'])}) - {self.concept}"


class Genre(models.Model):
    """Normalized IGDB genre (e.g. Shooter, RPG, Puzzle)."""
    igdb_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100, unique=True)
    # Materialized cover for the browse tile: a representative member game (contract-preferred, stable
    # per-tag variety, most-recent fallback), recomputed off the request path by `recompute_tag_covers`.
    # Read O(1) at render (a single FK) so the tile scales regardless of catalogue / contract-catalogue size.
    representative_game = models.ForeignKey(
        'Game', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    # Materialized "related genres" for the detail-page rail: an ordered list of genre SLUGS ranked by game
    # co-occurrence (genres whose games overlap this one's most), recomputed by `recompute_tag_covers`. A
    # JSON slug list (not an M2M) so the co-occurrence GROUP BY runs off the request path, not per page load.
    related_tags = models.JSONField(default=list, blank=True)

    # Materialized browse stats (recompute_tag_covers, nightly): the per-tag counts the live
    # sorts computed as correlated subqueries per request -- `players` scanned the whole
    # ProfileGame table per load (the 2026-08-31 browse-backend audit's landmine). game_count =
    # distinct member Games; player_count = distinct profiles across them; avg_rating = the
    # concept-level community average. Read as plain indexed-enough columns at render.
    game_count = models.PositiveIntegerField(default=0)
    player_count = models.PositiveIntegerField(default=0)
    avg_rating = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Theme(models.Model):
    """Normalized IGDB theme (e.g. Science fiction, Open world, Horror)."""
    igdb_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100, unique=True)
    # Materialized browse-tile cover -- see Genre.representative_game.
    representative_game = models.ForeignKey(
        'Game', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )
    # Materialized "related themes" (co-occurrence slug list) -- see Genre.related_tags.
    related_tags = models.JSONField(default=list, blank=True)

    # Materialized browse stats (recompute_tag_covers, nightly): the per-tag counts the live
    # sorts computed as correlated subqueries per request -- `players` scanned the whole
    # ProfileGame table per load (the 2026-08-31 browse-backend audit's landmine). game_count =
    # distinct member Games; player_count = distinct profiles across them; avg_rating = the
    # concept-level community average. Read as plain indexed-enough columns at render.
    game_count = models.PositiveIntegerField(default=0)
    player_count = models.PositiveIntegerField(default=0)
    avg_rating = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class GameEngine(models.Model):
    """Normalized IGDB game engine (e.g. Unreal Engine 5, Unity, Decima)."""
    igdb_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100, unique=True)
    description = models.TextField(
        blank=True, default='',
        help_text='IGDB engine description, surfaced in the engine detail header.',
    )
    logo_image_id = models.CharField(
        max_length=100, blank=True, default='',
        help_text='IGDB image hash for the engine logo. Used by logo_url().',
    )
    companies = models.ManyToManyField(
        Company, through='EngineCompany', related_name='engines', blank=True,
    )

    class Meta:
        ordering = ['name']
        verbose_name = 'game engine'
        verbose_name_plural = 'game engines'

    def __str__(self):
        return self.name

    def logo_url(self, size='logo_med'):
        """Build an IGDB image URL for the engine logo, or None when absent."""
        if not self.logo_image_id:
            return None
        return (
            f'https://images.igdb.com/igdb/image/upload/t_{size}/{self.logo_image_id}.png'
        )


class ConceptGenre(models.Model):
    """Links a Concept to a Genre (M2M through model)."""
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='concept_genres'
    )
    genre = models.ForeignKey(
        Genre, on_delete=models.CASCADE, related_name='genre_concepts'
    )

    class Meta:
        unique_together = ['concept', 'genre']
        indexes = [
            models.Index(fields=['concept'], name='conceptgenre_concept_idx'),
            models.Index(fields=['genre'], name='conceptgenre_genre_idx'),
        ]

    def __str__(self):
        return f"{self.concept} - {self.genre.name}"


class ConceptTheme(models.Model):
    """Links a Concept to a Theme (M2M through model)."""
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='concept_themes'
    )
    theme = models.ForeignKey(
        Theme, on_delete=models.CASCADE, related_name='theme_concepts'
    )

    class Meta:
        unique_together = ['concept', 'theme']
        indexes = [
            models.Index(fields=['concept'], name='concepttheme_concept_idx'),
            models.Index(fields=['theme'], name='concepttheme_theme_idx'),
        ]

    def __str__(self):
        return f"{self.concept} - {self.theme.name}"


class ConceptEngine(models.Model):
    """Links a Concept to a GameEngine (M2M through model).

    Note: ingestion only creates ONE ``ConceptEngine`` per concept — the first
    entry in IGDB's ``game_engines`` array. IGDB conflates engines with dev
    tools (Photoshop, Blender, Audacity get listed alongside Unity) so taking
    only the first entry is the pragmatic noise filter. Admin can override
    manually when IGDB's ordering is wrong.
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='concept_engines'
    )
    engine = models.ForeignKey(
        GameEngine, on_delete=models.CASCADE, related_name='engine_concepts'
    )

    class Meta:
        unique_together = ['concept', 'engine']
        indexes = [
            models.Index(fields=['concept'], name='conceptengine_concept_idx'),
            models.Index(fields=['engine'], name='conceptengine_engine_idx'),
        ]

    def __str__(self):
        return f"{self.concept} - {self.engine.name}"


class EngineCompany(models.Model):
    """Links a GameEngine to a Company that makes or maintains it (e.g. Epic
    Games -> Unreal, Unity Technologies -> Unity). Populated from IGDB's
    ``game_engines.companies`` field during enrichment.
    """
    engine = models.ForeignKey(
        GameEngine, on_delete=models.CASCADE, related_name='engine_companies'
    )
    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name='company_engines'
    )

    class Meta:
        unique_together = ['engine', 'company']
        indexes = [
            models.Index(fields=['engine'], name='enginecompany_engine_idx'),
            models.Index(fields=['company'], name='enginecompany_company_idx'),
        ]

    def __str__(self):
        return f"{self.engine.name} - {self.company.name}"


class Franchise(models.Model):
    """Normalized IGDB franchise or collection (e.g. Resident Evil, Final Fantasy).

    IGDB exposes franchises and collections as two SEPARATE resource types
    with their own ID namespaces — franchise id 222 is "NCAA", collection
    id 222 is "Army of Two". They are unrelated entities that happen to
    share an integer. The composite unique constraint on (igdb_id,
    source_type) enforces this.
    """
    SOURCE_TYPE_CHOICES = [
        ('franchise', 'Franchise'),
        ('collection', 'Collection'),
    ]

    igdb_id = models.IntegerField(db_index=True)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    source_type = models.CharField(
        max_length=20, choices=SOURCE_TYPE_CHOICES, default='franchise',
    )
    # Materialized browse-tile cover -- see Genre.representative_game. Recomputed by `recompute_tag_covers`
    # (the cover pick honours the ConceptFranchise is_excluded / is_spinoff flags).
    representative_game = models.ForeignKey(
        'Game', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )

    # Materialized browse counts (recompute_tag_covers, nightly): the live versions were
    # correlated aggregate subqueries per row, paid by the browse COUNT + page + every scroll
    # fetch (the 2026-08-31 browse-backend audit's landmine). game_count = distinct IGDB ids;
    # version_count = distinct Game rows, both over VISIBLE links (is_excluded=False, is_spinoff=False).
    game_count = models.PositiveIntegerField(default=0)
    version_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(
                fields=['igdb_id', 'source_type'],
                name='franchise_igdb_id_source_type_unique',
            ),
        ]
        indexes = [
            # Trigram GIN: substring name search for the universal nav-search typeahead.
            GinIndex(fields=['name'], name='franchise_name_trgm', opclasses=['gin_trgm_ops']),
        ]

    def __str__(self):
        return self.name


class ConceptFranchise(models.Model):
    """Links a Concept to a Franchise (M2M through model).

    All IGDB-listed franchises a game belongs to are treated equally — no
    "primary" or "tie-in" distinction. Curation lives on two flags that are
    admin territory, never set by the IGDB writer:

    `is_excluded` lets staff hide a specific link from browse / detail / badge
    coverage even though IGDB lists it. Survives IGDB refresh ONLY when the
    concept has ``franchises_locked=True`` — the lock is what makes manual
    curation sticky across enrichment cycles. Use `is_excluded=True` for the
    occasional bad link IGDB returns; lock the concept to keep it sticky.

    `is_spinoff` reflects IGDB's per-membership ``collection_membership`` type
    for COLLECTION links only (collections == IGDB "Series"). A game can be a
    normal "Member" of its own series yet a "Spin-off" of a parent series
    (e.g. Agents of Mayhem is a Member of the Agents of Mayhem series but a
    Spin-off of Saints Row). Because the flag is per-(game, collection) it
    lives here on the link, not on the Concept or Franchise. Always False for
    franchise-type links (IGDB franchises have no membership type). Like
    `is_excluded`, the IGDB writer sets it from the IGDB collection_memberships
    endpoint but admins can override; both survive enrichment refresh under the
    lock.
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='concept_franchises'
    )
    franchise = models.ForeignKey(
        Franchise, on_delete=models.CASCADE, related_name='franchise_concepts'
    )
    is_excluded = models.BooleanField(
        default=False,
        help_text="Admin override. When True, every consumer (browse list, "
                  "franchise detail page, game detail page, franchise-tier "
                  "badge coverage) filters this link out as if IGDB had never "
                  "listed it. Survives IGDB refresh only on locked concepts "
                  "(concept.franchises_locked=True).",
    )
    is_spinoff = models.BooleanField(
        default=False,
        help_text="True when IGDB types this game's membership in the collection "
                  "(Series) as a 'Spin-off' rather than a normal 'Member'. "
                  "Collection links only; always False for franchise links. "
                  "Spin-offs are suppressed from the Series' game list and from "
                  "collection badge stage coverage.",
    )

    class Meta:
        unique_together = ['concept', 'franchise']
        indexes = [
            models.Index(fields=['concept'], name='conceptfranchise_concept_idx'),
            models.Index(fields=['franchise'], name='conceptfranchise_franchise_idx'),
            # Partial index on the rare True case — most rows are is_excluded=False,
            # so we only need the index for admin-curation lookups.
            models.Index(
                fields=['is_excluded'],
                name='conceptfranchise_excl_idx',
                condition=Q(is_excluded=True),
            ),
            # Powers the collection-member-excluding-spin-off lookups (badge
            # coverage audit + Series detail list).
            models.Index(fields=['franchise', 'is_spinoff'], name='conceptfranchise_spinoff_idx'),
        ]

    def __str__(self):
        flags = ''.join(f for f, on in ((' (excluded)', self.is_excluded), (' (spin-off)', self.is_spinoff)) if on)
        return f"{self.concept} - {self.franchise.name}{flags}"


class IGDBMatch(models.Model):
    """Tracks the match between a PlatPursuit Concept and an IGDB game entry.

    Stores matching metadata (confidence, method, status), parsed Tier 1
    data (summary, time-to-beat, engine, franchises), and the full raw
    IGDB response for future Tier 2 parsing without re-querying.
    """
    MATCH_METHOD_CHOICES = [
        ('external_id', 'External ID'),
        ('exact_name', 'Exact Name'),
        ('fuzzy_name', 'Fuzzy Name'),
        ('manual', 'Manual'),
        ('name_no_platform', 'Name match (platform ignored)'),
        ('title_name_fallback', 'Title-name fallback (review only)'),
    ]

    STATUS_CHOICES = [
        ('auto_accepted', 'Auto-Accepted'),
        ('pending_review', 'Pending Review'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
        ('no_match', 'No Match Found'),
    ]
    # The statuses a match must be in to be TRUSTED (its igdb_id is reliable/usable). Single
    # source of truth for is_trusted + every igdb-derived query (Contract membership, etc.).
    TRUSTED_STATUSES = ('accepted', 'auto_accepted')

    GAME_CATEGORY_CHOICES = [
        (0, 'Main Game'),
        (1, 'DLC/Addon'),
        (2, 'Expansion'),
        (3, 'Bundle'),
        (4, 'Standalone Expansion'),
        (5, 'Mod'),
        (6, 'Episode'),
        (7, 'Season'),
        (8, 'Remake'),
        (9, 'Remaster'),
        (10, 'Expanded Game'),
        (11, 'Port'),
        (12, 'Fork'),
        (13, 'Pack'),
        (14, 'Update'),
    ]

    concept = models.OneToOneField(
        Concept, on_delete=models.CASCADE, related_name='igdb_match'
    )
    # Nullable for status='no_match' records, where there is no IGDB game to point at.
    igdb_id = models.IntegerField(db_index=True, null=True, blank=True)
    igdb_name = models.CharField(max_length=500, blank=True)
    igdb_slug = models.CharField(max_length=300, blank=True)

    # Matching metadata
    match_confidence = models.FloatField(null=True, blank=True, help_text='0.0 to 1.0')
    match_method = models.CharField(max_length=20, choices=MATCH_METHOD_CHOICES, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, db_index=True)

    # Raw IGDB response for Tier 2 parsing later
    raw_response = models.JSONField(default=dict, blank=True)

    # Parsed Tier 1 data
    game_category = models.IntegerField(
        null=True, blank=True, choices=GAME_CATEGORY_CHOICES
    )
    igdb_summary = models.TextField(blank=True)
    igdb_storyline = models.TextField(blank=True)
    time_to_beat_hastily = models.IntegerField(
        null=True, blank=True, help_text='Speedrun time in seconds'
    )
    time_to_beat_normally = models.IntegerField(
        null=True, blank=True, help_text='Average playthrough in seconds'
    )
    time_to_beat_completely = models.IntegerField(
        null=True, blank=True, help_text='100%% completion time in seconds (platinum estimate)'
    )
    igdb_first_release_date = models.DateTimeField(null=True, blank=True)
    igdb_ps_release_dates = models.JSONField(
        default=list, blank=True,
        help_text=(
            'Per-platform PlayStation release dates from IGDB. Sorted by '
            'date ascending. Format: [{"platform": <int>, "date": "YYYY-MM-DD"}, ...]. '
            'Populated from raw_response.release_dates by enrichment + backfill. '
            'Used by the matcher (any-PS-date proximity) and per-platform '
            'displays in admin review tools.'
        ),
    )
    game_engine_name = models.CharField(max_length=100, blank=True)
    igdb_cover_image_id = models.CharField(max_length=100, blank=True)
    franchise_names = models.JSONField(
        default=list, blank=True, help_text='Franchise/collection names for GameFamily suggestions'
    )
    similar_game_igdb_ids = models.JSONField(
        default=list, blank=True, help_text='IGDB IDs of similar games for future recommendations'
    )
    external_urls = models.JSONField(
        default=dict, blank=True, help_text='External links: {steam: url, wikipedia: url, ...}'
    )

    # Media captured from IGDB. Lists of opaque IDs; URLs constructed on demand
    # via the accessor methods below (mirrors the cover_url pattern).
    igdb_screenshot_image_ids = models.JSONField(
        default=list, blank=True,
        help_text='IGDB screenshot image_ids. Render via screenshot_urls(size).',
    )
    igdb_artwork_image_ids = models.JSONField(
        default=list, blank=True,
        help_text='IGDB artwork image_ids. Render via artwork_urls(size).',
    )
    igdb_video_youtube_ids = models.JSONField(
        default=list, blank=True,
        help_text='IGDB video YouTube ids. Embed via video_embed_urls().',
    )

    # Compilation detection: True when IGDB classifies this match as a bundle
    # (game_type.id in 3=Bundle, 13=Pack). Surfaces in admin as a triage list
    # for concepts that may need splitting into their component games.
    is_likely_compilation = models.BooleanField(default=False, db_index=True)

    # Set True by admins who have reviewed a splittable candidate and decided
    # no split is needed (single-SKU bundle, one unified trophy list, etc.).
    # Excluded from the "splittable compilation" filter so the triage queue
    # stays clean. Does not affect is_likely_compilation — the IGDB-side
    # signal stays intact.
    compilation_review_dismissed = models.BooleanField(default=False, db_index=True)

    # Sync tracking
    last_synced_at = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'IGDB match'
        verbose_name_plural = 'IGDB matches'
        indexes = [
            models.Index(fields=['igdb_id'], name='igdbmatch_igdb_id_idx'),
            models.Index(fields=['status'], name='igdbmatch_status_idx'),
            models.Index(fields=['match_confidence'], name='igdbmatch_confidence_idx'),
        ]

    @staticmethod
    def format_seconds(seconds):
        """Format a duration in seconds to a human-readable string like '42h' or '30m'."""
        if not seconds:
            return None
        hours = seconds / 3600
        if hours >= 1:
            return f'{hours:.0f}h' if hours % 1 == 0 else f'{hours:.1f}h'
        minutes = seconds / 60
        return f'{minutes:.0f}m'

    @property
    def completion_time_display(self):
        """Human-readable 100% completion time estimate.

        Returns None when the match isn't trusted — process_match writes
        TTB fields regardless of status, so pending_review / rejected
        matches still have values populated. Anything user-facing must
        only surface these values on accepted/auto_accepted matches.
        """
        if not self.is_trusted:
            return None
        return self.format_seconds(self.time_to_beat_completely)

    @property
    def speedrun_time_display(self):
        """Human-readable speedrun time estimate. None on untrusted matches."""
        if not self.is_trusted:
            return None
        return self.format_seconds(self.time_to_beat_hastily)

    @property
    def normal_time_display(self):
        """Human-readable average playthrough time estimate. None on untrusted matches."""
        if not self.is_trusted:
            return None
        return self.format_seconds(self.time_to_beat_normally)

    @property
    def has_time_to_beat(self):
        """True if any time-to-beat data exists on a trusted match.

        Returns False on pending_review / rejected matches even when the
        underlying integer fields are populated — the display properties
        gate on is_trusted and would all render as None anyway, so this
        flag's "does TTB exist for display?" semantic demands the same
        gate.
        """
        if not self.is_trusted:
            return False
        return bool(
            self.time_to_beat_hastily
            or self.time_to_beat_normally
            or self.time_to_beat_completely
        )

    @property
    def is_trusted(self):
        """True if the match has been accepted (manually or automatically)."""
        return self.status in IGDBMatch.TRUSTED_STATUSES

    def cover_url(self, size='cover_big'):
        if not self.igdb_cover_image_id:
            return None
        return f'https://images.igdb.com/igdb/image/upload/t_{size}/{self.igdb_cover_image_id}.png'

    def screenshot_urls(self, size='screenshot_big'):
        return [
            f'https://images.igdb.com/igdb/image/upload/t_{size}/{image_id}.jpg'
            for image_id in (self.igdb_screenshot_image_ids or [])
            if image_id
        ]

    def artwork_urls(self, size='1080p'):
        return [
            f'https://images.igdb.com/igdb/image/upload/t_{size}/{image_id}.jpg'
            for image_id in (self.igdb_artwork_image_ids or [])
            if image_id
        ]

    def video_embed_urls(self):
        return [
            f'https://www.youtube.com/embed/{video_id}'
            for video_id in (self.igdb_video_youtube_ids or [])
            if video_id
        ]

    EXTERNAL_LINK_META = [
        ('official', 'Official Site'),
        ('wikipedia', 'Wikipedia'),
        ('steam', 'Steam'),
        ('reddit', 'Reddit'),
        ('discord', 'Discord'),
        ('youtube', 'YouTube'),
        ('twitch', 'Twitch'),
        ('epicgames', 'Epic Games'),
        ('gog', 'GOG'),
        ('itch', 'itch.io'),
    ]

    @property
    def notable_external_urls(self):
        """Curated list of external links as {'key', 'label', 'url'} dicts."""
        if not self.external_urls:
            return []
        result = []
        for key, label in self.EXTERNAL_LINK_META:
            url = self.external_urls.get(key)
            if url:
                result.append({'key': key, 'label': label, 'url': url})
        return result

    def __str__(self):
        name = self.igdb_name or "(no match)"
        confidence = f", {self.match_confidence:.0%}" if self.match_confidence is not None else ""
        return f"{self.concept} -> {name} ({self.get_status_display()}{confidence})"


class ConceptJoinReview(models.Model):
    """Staff review queue for Games whose concept-join couldn't be auto-resolved.

    Written by the anchor_concepts migration command (and steady-state live sync
    once the migration completes) when a Game's proposed canonical IGDB id can't
    be auto-joined to its target Concept because trophy-metric homogeneity or
    identity cross-check fired a flag. Staff resolve each entry by approving the
    proposed move, overriding the canonical id, marking no-match, or deferring.

    One review per Game at a time (OneToOne). When a review is resolved, the
    Game either moves to its proposed Concept (or a manually-overridden one) and
    the review's status is set to 'approved'/'rejected'/'deferred'.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('deferred', 'Deferred'),
    ]

    FLAG_REASON_CHOICES = [
        'trophy_count_mismatch',
        'platinum_status_diverged',
        'trophy_group_count_diff',
        'region_split_suspected_japan',
        'low_match_confidence',
        'platform_overlap_insufficient',
        'platform_overlap_unverified',
        'identity_title_dissimilar',
        'release_date_gap_excessive',
        'concept_id_collision',
    ]

    game = models.OneToOneField(
        Game, on_delete=models.CASCADE, related_name='join_review',
        help_text='The Game whose concept placement needs review.',
    )
    proposed_canonical_igdb_id = models.IntegerField(
        db_index=True,
        help_text=(
            'Canonical IGDB id of the GameFamily this Game would land in. '
            'Different from `proposed_raw_igdb_id` — canonical is the FAMILY '
            'anchor (one canonical per family); raw is the SPECIFIC IGDB '
            'version (one per Concept within the family).'
        ),
    )
    proposed_raw_igdb_id = models.IntegerField(
        null=True, blank=True, db_index=True,
        help_text=(
            'Raw IGDB id of the specific version this Game represents (e.g. '
            'PS3 original = 1009, Remastered PS4 = 5328, Part I PS5 = 220104, '
            'all within the canonical=1009 family). Used by admin approve '
            'actions to anchor the Game at the right per-version Concept '
            'with version-specific metadata. Nullable for legacy reviews '
            'created before this field was added — admin actions fall back '
            'to proposed_canonical_igdb_id when null.'
        ),
    )
    proposed_concept = models.ForeignKey(
        Concept, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
        help_text=(
            'Existing Concept this Game would join. Null when the proposal is '
            'to create a new Concept, or when a collision was detected and the '
            'existing concept_id is unrelated.'
        ),
    )
    flag_reasons = models.JSONField(
        default=list, blank=True,
        help_text=(
            'List of strings from FLAG_REASON_CHOICES indicating why this '
            'Game needs review. Multiple reasons can fire at once.'
        ),
    )
    trophy_fingerprint = models.CharField(
        max_length=64, blank=True,
        help_text='Short hash of the Game trophy metrics at proposal time.',
    )
    identity_check_data = models.JSONField(
        default=dict, blank=True,
        help_text=(
            'Identity cross-check results: title similarity score, platform '
            'overlap, release-date proximity, etc. Populated for staff context.'
        ),
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True,
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        'users.CustomUser', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'concept join review'
        verbose_name_plural = 'concept join reviews'
        indexes = [
            models.Index(fields=['status'], name='cjreview_status_idx'),
            models.Index(fields=['proposed_canonical_igdb_id'], name='cjreview_igdb_idx'),
            models.Index(fields=['created_at'], name='cjreview_created_idx'),
        ]

    def __str__(self):
        return f"Review: {self.game} -> IGDB {self.proposed_canonical_igdb_id} ({self.status})"


class ConceptSplitEvent(models.Model):
    """Audit trail for a bundle-split operation: parent concept split into child concepts.

    Written by `concept_split_service.split_compilation()` when a staff admin
    splits a multi-game compilation concept into one parent + N-1 child concepts.
    The parent concept is preserved (retains existing ratings, reviews, comments)
    but renamed to represent its kept Game; each other Game is moved onto a new
    child concept.

    The snapshot fields (parent_original_title, parent_original_igdb_id) enable
    `reverse_split()` to restore the pre-split state if the split was wrong.
    """

    parent_concept = models.ForeignKey(
        Concept,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='splits_as_parent',
        help_text='The concept that was split. Kept attached to one Game and renamed.',
    )
    child_concepts = models.ManyToManyField(
        Concept,
        related_name='splits_as_child',
        blank=True,
        help_text='Newly created concepts, one per non-kept Game.',
    )

    parent_original_title = models.CharField(max_length=500, blank=True)
    parent_original_igdb_id = models.IntegerField(null=True, blank=True)
    parent_original_igdb_name = models.CharField(max_length=500, blank=True)
    kept_game_id = models.IntegerField(
        null=True, blank=True,
        help_text='Game.id retained on the parent concept after the split.',
    )

    is_reversed = models.BooleanField(default=False, db_index=True)
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='reversed_concept_splits',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_concept_splits',
    )

    class Meta:
        verbose_name = 'concept split event'
        verbose_name_plural = 'concept split events'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['is_reversed', '-created_at'], name='split_reversed_created_idx'),
        ]

    def __str__(self):
        reversed_tag = ' (reversed)' if self.is_reversed else ''
        parent = self.parent_concept.concept_id if self.parent_concept else '(deleted)'
        return f'Split {parent} -> {self.child_concepts.count()} children{reversed_tag}'


class RematchSuggestion(models.Model):
    """Staff-review queue entry for IGDB rematches that don't clear the auto-apply bar.

    Written by `rematch_auto_accepted` whenever a re-run of the matching pipeline
    produces a different IGDB id for an existing `auto_accepted` match but the new
    candidate either scores below the auto-accept threshold or doesn't beat the
    stored confidence. The existing IGDBMatch is preserved; the suggestion row
    surfaces the alternative for an admin to approve or dismiss.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('dismissed', 'Dismissed'),
    ]

    concept = models.ForeignKey(
        Concept, on_delete=models.CASCADE, related_name='rematch_suggestions'
    )

    old_igdb_id = models.IntegerField(null=True, blank=True, db_index=True)
    old_igdb_name = models.CharField(max_length=500, blank=True)
    old_confidence = models.FloatField(null=True, blank=True)
    old_match_method = models.CharField(max_length=20, blank=True)

    proposed_igdb_id = models.IntegerField(db_index=True)
    proposed_igdb_name = models.CharField(max_length=500, blank=True)
    proposed_confidence = models.FloatField()
    proposed_match_method = models.CharField(max_length=20, blank=True)
    proposed_raw_response = models.JSONField(
        default=dict, blank=True,
        help_text='Snapshot of the IGDB payload so the suggestion can be applied without re-querying.',
    )

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True
    )

    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='reviewed_rematch_suggestions',
    )

    class Meta:
        verbose_name = 'rematch suggestion'
        verbose_name_plural = 'rematch suggestions'
        indexes = [
            models.Index(fields=['status', '-created_at'], name='rematch_status_created_idx'),
            models.Index(fields=['concept', 'status'], name='rematch_concept_status_idx'),
        ]
        ordering = ['-created_at']

    @property
    def confidence_delta(self):
        """Signed delta between proposed and old confidence (positive = upgrade)."""
        if self.old_confidence is None:
            return self.proposed_confidence
        return self.proposed_confidence - self.old_confidence

    def __str__(self):
        return (
            f'{self.concept.concept_id}: '
            f'#{self.old_igdb_id} -> #{self.proposed_igdb_id} '
            f'({self.get_status_display()})'
        )


class GameFlag(models.Model):
    """Community flag for game data quality issues. Reviewed by staff in Django admin."""

    FLAG_TYPES = [
        ('delisted', 'Game has been delisted'),
        ('not_delisted', 'Game is NOT delisted'),
        ('unobtainable', 'Trophies are unobtainable'),
        ('obtainable', 'Trophies ARE obtainable'),
        ('is_shovelware', 'Game is shovelware'),
        ('not_shovelware', 'Game is NOT shovelware'),
        ('missing_vr', 'Game supports VR but is not tagged'),
        ('has_online_trophies', 'Game has online-required trophies'),
        ('no_online_trophies', 'Game does NOT have online trophies'),
        ('has_buggy_trophies', 'Game has buggy/broken trophies'),
        ('buggy_trophies_resolved', 'Buggy trophies have been fixed'),
        ('region_incorrect', 'Regional info is incorrect'),
        ('other', 'Other (please describe)'),
    ]

    FLAG_STATUS = [
        ('pending', 'Pending Review'),
        ('approved', 'Approved'),
        ('dismissed', 'Dismissed'),
    ]

    game = models.ForeignKey(
        Game, on_delete=models.CASCADE, related_name='flags'
    )
    reporter = models.ForeignKey(
        'Profile', on_delete=models.CASCADE, related_name='submitted_game_flags'
    )
    flag_type = models.CharField(max_length=30, choices=FLAG_TYPES)
    details = models.TextField(max_length=500, blank=True, help_text='Optional context for the flag.')
    status = models.CharField(max_length=20, choices=FLAG_STATUS, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_game_flags'
    )
    admin_notes = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', '-created_at'], name='gameflag_status_idx'),
            models.Index(fields=['game'], name='gameflag_game_idx'),
            models.Index(fields=['reporter'], name='gameflag_reporter_idx'),
            models.Index(fields=['flag_type'], name='gameflag_type_idx'),
        ]

    def __str__(self):
        return f"{self.get_flag_type_display()} on {self.game.title_name} by {self.reporter.psn_username}"


class ModerationAction(models.Model):
    """Every decision a moderator makes, why they made it, and what it changed.

    ONE table across every queue rather than a log per queue. A moderator's history is a single
    question -- "what has this person been doing" -- and answering it from three tables means three
    queries that can disagree about ordering and about what counts as an action.

    NOT `ModerationLog`, which already exists: that one is comment-shaped (`comment`,
    `original_body`, `trophy_id`), the comment system is legacy and read-only, and bending a table
    around a second unrelated subject is how a column ends up meaning two things. It is retained
    deliberately (see `test_staff_design_strip`) and left alone.

    THE SNAPSHOT IS THE POINT. `blurb_report` and `game_flag` are SET_NULL, so a deleted report
    would otherwise leave a row saying somebody did something to nothing. `target_label` and
    `changed` carry enough of the target to read the entry years later without it -- which is the
    lesson `ModerationLog.comment_id_snapshot` and `.original_body` already learned the hard way.
    """
    #: Every decision, and every undo of one. The reversals are named for what they DID rather than
    #: for what they undid ("reopened", not "dismissal reversed"), because the rail reads as a list
    #: of things that happened to a report and "dismissal reversed" describes the log instead.
    ACTIONS = [
        ('blurb_hidden', 'Quick take hidden'),
        # Its own action, never `blurb_hidden` with a null report: that pair is
        # indistinguishable from an entry whose report was later purged, and "nobody
        # reported this, a moderator went looking" is what an appeal turns on.
        ('blurb_hidden_proactive', 'Quick take hidden (no report)'),
        ('blurb_restored', 'Quick take restored'),
        ('blurb_restored_proactive', 'Quick take restored (was hidden without a report)'),
        ('blurb_report_dismissed', 'Quick take report dismissed'),
        ('blurb_report_reopened', 'Quick take report reopened'),
        # A LIST'S WORDS, not the list. `GameList.text_hidden` hides the name and description and
        # leaves the games, the likes and the owner's curation alone -- the same call `blurb_hidden`
        # makes, so the vocabulary mirrors it rather than inventing a second shape.
        ('list_text_hidden', 'List name and description hidden'),
        ('list_text_restored', 'List name and description restored'),
        ('list_report_dismissed', 'List report dismissed'),
        # The reversal of a dismissal, mirroring `blurb_report_reopened`. Added when the list
        # decisions were wired into `_UNDO`: they shipped with no reversal path at all, so hiding
        # somebody's words was a one-way door whose only exit bypassed this log.
        ('list_report_reopened', 'List report reopened'),
        ('game_flag_approved', 'Game flag approved'),
        ('game_flag_dismissed', 'Game flag dismissed'),
        ('game_flag_reversed', 'Game flag approval reversed'),
        ('game_flag_reopened', 'Game flag reopened'),
    ]

    actor = models.ForeignKey(
        # `moderation_actions` is already taken by the legacy comment-era ModerationLog, which is
        # retained deliberately. Another reason not to have bent that table into this job.
        # `db_index=False`: Django's automatic single-column FK index is a strict PREFIX of the
        # `modaction_actor_idx` composite below, so it answers nothing that one cannot. On an
        # append-only log that is an index of pure write cost.
        CustomUser, on_delete=models.SET_NULL, null=True, db_index=False,
        related_name='moderation_decisions',
        help_text='The moderator who acted. SET_NULL so deleting a staff account never erases what '
                  'they did -- `actor_label` keeps the name.',
    )
    actor_label = models.CharField(
        max_length=150, blank=True,
        help_text="The actor's name at the time, so the entry still reads after the account is gone.",
    )
    action = models.CharField(max_length=32, choices=ACTIONS)   # indexed via the composite below
    reason = models.TextField(
        help_text='REQUIRED, and required by the service rather than by a form the next caller might '
                  'not use. A log of timestamps with no reasons answers "what happened" and not "why", '
                  'and only the second one is any use in an appeal.',
    )
    created_at = models.DateTimeField(auto_now_add=True)        # indexed via the composites below

    blurb_report = models.ForeignKey(
        'BlurbReport', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_actions',
    )
    game_flag = models.ForeignKey(
        'GameFlag', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_actions',
    )
    # A STRING REFERENCE ACROSS APPS. `gamelists` imports `trophies.models`, so a real import here
    # would close the loop; Django resolves the label lazily and the dependency keeps running one
    # way, which is the direction `Concept.absorb` already reaches in.
    list_report = models.ForeignKey(
        'gamelists.GameListReport', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='moderation_actions',
    )
    subject_user = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, blank=True, db_index=False,
        related_name='moderation_decisions_received',
        help_text='The hunter whose BEHAVIOUR this entry is evidence about -- which is not always '
                  'the owner of the thing acted on. Hiding a take: its author. Dismissing a report: '
                  'the REPORTER, because a dismissal is evidence about them. Approving or dismissing '
                  'a flag: the reporter. Without one settled rule this column means two things.\n\n'
                  'It exists because the report FKs are SET_NULL: once a BlurbReport is purged, an '
                  'entry could no longer be traced to a person at all -- losing exactly the old '
                  'history an appeal is about.',
    )
    subject_label = models.CharField(
        max_length=150, blank=True,
        help_text="The subject's name at the time. Same reason as `actor_label`.",
    )
    target_id = models.IntegerField(
        null=True, blank=True,
        help_text='PK of the object acted on (the rating, the game), captured at the time. The '
                  'label alone is not identification: it is truncated at 255 and two long-titled '
                  'games can produce the same one, and once the report is purged the label is all '
                  'that is left. Mirrors ModerationLog.comment_id_snapshot, which learned this.',
    )
    target_label = models.CharField(
        max_length=255, blank=True,
        help_text='Human-readable identification of what was acted on, captured at the time.',
    )
    changed = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder,
        help_text="{field: [before, after]} for whatever the action actually WROTE -- read from the "
                  "object, never assumed. This is what makes a reversal possible without guessing "
                  "at the previous state, and `reverse_action` reads it rather than hardcoding. "
                  "DjangoJSONEncoder so a date or Decimal field added to a flag action later cannot "
                  "raise mid-transaction.",
    )
    evidence = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder,
        help_text="What the action was ABOUT but did not change -- the hidden blurb's text, most of "
                  "all. Separate from `changed` because an appeal needs the words while a diff view "
                  "must not render them as a field that was modified.",
    )

    reverses = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='reversed_by_action',
        help_text='Set when this entry UNDOES an earlier one. A reversal is logged as its own action '
                  'rather than by editing or deleting the original -- an audit trail that can be '
                  'rewritten is not one, and "who reversed this, and why" is exactly the question '
                  'asked when a decision is disputed.',
    )

    class Meta:
        # `-id` breaks ties: created_at is auto_now_add, so a bulk write can produce identical
        # timestamps and leave paging through the log non-deterministic across page boundaries.
        ordering = ['-created_at', '-id']
        # `-id` on every index, matching `ordering`. The tie-break is not decoration here:
        # `created_at` is auto_now_add, so a bulk write lands several rows on one timestamp, and an
        # index that stops short leaves paging needing a sort on top of it.
        indexes = [
            models.Index(fields=['-created_at', '-id'], name='modaction_recent_idx'),
            models.Index(fields=['actor', '-created_at', '-id'], name='modaction_actor_idx'),
            models.Index(fields=['action', '-created_at', '-id'], name='modaction_action_idx'),
            # "Everything ever decided about this hunter", in one indexed read. The per-person
            # history page is the whole reason `subject_user` exists.
            models.Index(fields=['subject_user', '-created_at', '-id'], name='modaction_subject_idx'),
        ]
        constraints = [
            # One reversal per decision, enforced by the DATABASE. `is_reversed` is a plain read, so
            # two admins reversing the same entry both see False and both insert; the service takes
            # a row lock, and this is what holds if anything ever writes without one.
            models.UniqueConstraint(
                fields=['reverses'], condition=Q(reverses__isnull=False),
                name='modaction_one_reversal_per_action',
            ),
            # The reason had this model's strongest rhetoric and none of its enforcement:
            # `create(reason='')` succeeded while the help_text called it REQUIRED. Same floor
            # `AdminAction` gets, for the same reason the reversal constraint exists -- what holds
            # when something writes without going through the service.
            models.CheckConstraint(
                condition=Q(reason__regex=r'\S'),
                name='modaction_reason_is_not_blank',
            ),
        ]

    def __str__(self):
        # `actor_label` only, never falling through to `self.actor.email`. That fallback did two
        # unwanted things: it JOINED in order to render a string, and it put a private email address
        # into the repr of a row that exists to be read by other people -- undoing, in every log
        # viewer and traceback, the reason `display_name` exists at all.
        who = self.actor_label or 'deleted user'
        return f"{self.get_action_display()} by {who} on {self.target_label or 'unknown target'}"

    @property
    def is_reversed(self):
        """Derived, not stored: a flag would be a second copy of a fact the FK already carries, and
        the two would eventually disagree."""
        return self.reversed_by_action.exists()


class ScoutAccount(models.Model):
    """PSN accounts synced on a tighter cadence to discover new trophy lists.

    Staff-curated via the Django admin. Scouts are regular Profile records with
    a OneToOne ScoutAccount controlling their refresh frequency. The existing
    PSNManager.profile_refresh() pipeline handles the actual sync; the only
    difference is the management command ``refresh_scouts`` checks these records
    on a shorter schedule than the standard tier-based ``refresh_profiles``.
    """

    STATUS_CHOICES = [
        ('active', 'Active'),
        ('paused', 'Paused'),
        ('retired', 'Retired'),
    ]

    profile = models.OneToOneField(
        Profile, on_delete=models.CASCADE, related_name='scout_account',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='active')
    refresh_frequency_hours = models.PositiveSmallIntegerField(
        default=2,
        help_text='Hours between refresh syncs for this scout.',
    )
    games_discovered = models.PositiveIntegerField(
        default=0,
        help_text='Count of new games first seen via this scout.',
    )
    staff_notes = models.TextField(blank=True)
    added_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='added_scouts',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'created_at'], name='scout_status_idx'),
        ]

    def __str__(self):
        return f"Scout: {self.profile.psn_username} ({self.get_status_display()})"



class PSNConceptData(models.Model):
    """PSN's own metadata for a concept, kept as PSN sent it.

    WHY THIS EXISTS. `Concept` is a blend: PSN writes `unified_title`, `publisher_name`, `genres`,
    `subgenres`, `descriptions` and `content_rating`, and IGDB writes over some of the same columns.
    Two sources, one row, and the referee logic has accumulated as guard rails -- `title_lock`, the
    CJK-regression guard, fill-when-empty on release_date/publisher. Each was added after a real
    regression.

    Worse, on the anchoring path PSN's payload is discarded outright. `_do_sync_trophies` holds the
    full `details` object when a Game anchors to IGDB and rescues exactly one field from it
    (`bg_url`, patched in after the profile-banner gap); the name, publisher, genres, subgenres,
    descriptions, content rating and media are dropped on the floor.

    This is the PSN half of a pattern that already exists on the IGDB side. `IGDBMatch` keeps parsed
    fields plus the raw response "for future Tier 2 parsing without re-querying"; PSN never got the
    same treatment. `Concept.genres` vs `Concept.igdb_genres` is the same idea, applied to one field
    and stopped there.

    ADDITIVE ONLY. Nothing reads this yet, and no existing write changed. Concept's columns are still
    written by the same code with the same guards, so nothing on any page can move. Whether Concept's
    values eventually become derived from an explicit precedence chain is a separate decision that
    this does not force.

    KEYED ON (psn_concept_id, country), NOT ON psn_concept_id ALONE. A row IS one PSN storefront
    record, and PSN returns a DIFFERENT name, rating and description per region for the same concept
    id. Keying on the id alone means the US sync overwrites the JP row's native name and its raw
    payload, which is precisely the loss this table exists to stop -- just relocated. The surrounding
    sync code already refuses to let a fallback-region response overwrite an existing Concept
    (`_job_sync_title_id`'s `concept_created or not used_fallback_region` gate); this honours the same
    rule by giving each region its own row instead of a shared one.

    THE FK IS A POINTER, NOT OWNERSHIP, and it is deliberately SET_NULL rather than CASCADE. One PSN
    concept id routinely spans several of OUR Concepts: `create_concept_from_details` makes one PSN
    concept hold the PS4 and PS5 Games together, and `try_anchor_new_game` then splits them into
    per-IGDB-version Concepts ("The now-empty PSN concept absorbs into the survivor(s)"). So `concept`
    records which Concept most recently resolved this storefront entry and may legitimately move.
    CASCADE on a pointer that moves would let deleting one of two Concepts destroy a payload the other
    still refers to -- deleting data that cost a PSN API call to gather, in the table whose entire
    purpose is to stop deleting data. `Concept.absorb()` still re-points rows so the association
    survives a merge; SET_NULL is the floor under it, not a replacement for it.
    """
    concept = models.ForeignKey(
        Concept, on_delete=models.SET_NULL, null=True, blank=True, related_name='psn_data',
        help_text='The concept that most recently resolved this PSN storefront entry. May move: one '
                  'PSN concept id can span several Concepts once IGDB anchoring splits editions.',
    )
    psn_concept_id = models.CharField(
        max_length=50, db_index=True,
        help_text="PSN's own concept id, unprefixed. Concept.concept_id may be an IGDB anchor or a "
                  "PP_* stub, so this is the only reliable record of the PSN identity. NOT unique on "
                  "its own -- one row per (id, region).",
    )
    #: PSN's native/regional name and its English name, kept SEPARATE. Concept.unified_title collapses
    #: them into one column, which is what the CJK-regression guard exists to referee.
    name = models.CharField(max_length=255, blank=True)
    name_en = models.CharField(max_length=255, blank=True)
    publisher_name = models.CharField(max_length=255, blank=True)
    genres = models.JSONField(default=list, blank=True)
    subgenres = models.JSONField(default=list, blank=True)
    descriptions = models.JSONField(default=dict, blank=True)
    content_rating = models.JSONField(default=dict, blank=True)
    media = models.JSONField(default=dict, blank=True)
    #: Which regional storefront answered. PSN returns different names and ratings per region, and
    #: without this a row cannot be interpreted -- a CJK name is only meaningful next to its region.
    country = models.CharField(max_length=8, blank=True)
    language = models.CharField(max_length=8, blank=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        # No explicit index on `concept`: the FK already gets one (db_index defaults True on a
        # non-unique FK), and adding a second identical btree only costs write time and disk.
        constraints = [
            models.UniqueConstraint(
                fields=['psn_concept_id', 'country'], name='psn_concept_data_unique_per_region',
            ),
        ]
        verbose_name = 'PSN concept data'
        verbose_name_plural = 'PSN concept data'

    def __str__(self):
        return f"PSN {self.psn_concept_id}: {self.name_en or self.name}"


class PSNRawPayload(models.Model):
    """The untouched PSN title-details response, in its own table on purpose.

    SEPARATE TABLE, NOT A COLUMN. `IGDBMatch.raw_response` is a ~30 KB blob living on the row that
    cover-art rendering `select_related`s, and it was the trigger for the May 2026 web-server OOM --
    CLAUDE.md now requires `.defer()` on every queryset that joins it. A blob nobody can accidentally
    join cannot repeat that, so this is deliberately one hop further away rather than a field on
    PSNConceptData.

    Latest response only, replaced on refresh. That bounds the table at one row per PSN concept
    (~18k) rather than growing without limit, and the goal here is to stop discarding what PSN sends
    -- not to build an archive of every sync.
    """
    psn_data = models.OneToOneField(
        PSNConceptData, on_delete=models.CASCADE, related_name='raw',
    )
    payload = models.JSONField(
        help_text='The full get_details response, exactly as PSN returned it. We consume ~8 keys of '
                  'it; keeping the rest is what makes "what does PSN actually send us?" answerable.',
    )
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'PSN raw payload'
        verbose_name_plural = 'PSN raw payloads'

    def __str__(self):
        return f"Raw PSN payload for {self.psn_data.psn_concept_id}"


class PSNTitleObservation(models.Model):
    """Every distinct title-level tuple PSN has ever sent us for a Game. APPEND-ON-CHANGE.

    `Game.title_name` cannot answer "what did PSN call this game?": `Game.save()` runs
    `clean_game_title()` unconditionally (strips (TM)/(R), normalizes Roman numerals, drops
    "Trophy Set" suffixes), so the raw string has never been stored -- and three writers replace the
    column wholesale (every sync unless `lock_title`, the IGDB CJK promotion which then LOCKS it,
    and review_title_merges renames). This table is where the answer lives.

    APPEND-ON-CHANGE, NOT LATEST-VALUE, deliberately unlike PSNConceptData. The question this table
    exists for is "what was it called BEFORE it was overwritten?" -- a latest-value sidecar gets
    overwritten too and answers nothing. One row per distinct content tuple per game: re-observing a
    known tuple bumps `last_seen_at`; anything else inserts. Renames are rare, so most games hold
    exactly one row forever. This shape also dissolves the region question without a locale key:
    `trophy_titles` names arrive in the syncing account's locale, so a JP name and a US name are
    simply two rows -- alternation bumps timestamps instead of ping-ponging a column, which was the
    (psn_concept_id, country) lesson one table up, solved here without needing to know the region.

    TITLE-LEVEL FIELDS ONLY. The `trophy_titles` payload mixes in per-user data (progress,
    earned_trophies, hidden_flag, last_updated) which must never land in a game-level table; the
    capture strips to the title-level tuple and the hash covers exactly what is stored.

    TWO SOURCES, tagged by `source`: `trophy_titles` (the sync walk) and `title_stats` (the playtime
    endpoint, whose independent `name`/`category` were previously discarded on arrival).

    `np_communication_id` is the durable key and `game` is a SET_NULL pointer, same reasoning as
    PSNConceptData.concept: a table whose purpose is not losing data must survive its Game row.
    No `Concept.absorb()` branch is needed -- this hangs off Game, and Games move between Concepts
    whole; nothing merges or deletes Games in that path.
    """
    SOURCE_CHOICES = [
        ('trophy_titles', 'Trophy titles walk'),
        ('title_stats', 'Title stats endpoint'),
    ]

    # max_length mirrors Game.np_communication_id (50): a narrower copy of the source column
    # raises DataError on values the source permits -- swallowed in the per-title path, and fatal
    # to a whole page's inserts in the bulk path (one statement). No standalone db_index: the
    # UniqueConstraint below already provides a btree whose LEADING column is this one, and a
    # second identical index only costs write time -- the same rule PSNConceptData.Meta documents.
    np_communication_id = models.CharField(max_length=50)
    game = models.ForeignKey(
        'Game', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='psn_observations',
        help_text='Pointer, not ownership: the observation outlives the Game row.',
    )
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES)
    #: The name exactly as PSN sent it. NOT cleaned -- storing what PSN said is the entire point.
    title_name_raw = models.CharField(max_length=255, blank=True)
    title_detail = models.TextField(blank=True)
    title_icon_url = models.CharField(max_length=500, blank=True)
    np_service_name = models.CharField(max_length=50, blank=True)
    trophy_set_version = models.CharField(max_length=16, blank=True)
    title_platform = models.JSONField(default=list, blank=True)
    has_trophy_groups = models.BooleanField(null=True, blank=True)
    defined_trophies = models.JSONField(default=dict, blank=True)
    np_title_id = models.CharField(max_length=32, blank=True)
    #: title_stats only; '' for trophy_titles rows. Stores PlatformCategory.value verbatim:
    #: 'ps4_game' / 'ps5_native_game' / 'unknown' (never None -- psnawp's _missing_ maps to UNKNOWN).
    stats_category = models.CharField(max_length=32, blank=True)
    #: sha256 hex of the canonical stored tuple. The dedup key: same content = same row.
    content_hash = models.CharField(max_length=64)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['np_communication_id', 'content_hash'],
                name='psn_title_obs_unique_content',
            ),
        ]
        verbose_name = 'PSN title observation'
        verbose_name_plural = 'PSN title observations'

    def __str__(self):
        return f"{self.np_communication_id} [{self.source}]: {self.title_name_raw}"
