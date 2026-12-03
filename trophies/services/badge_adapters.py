"""Thin, severable adapters for the badge subsystem's OUTBOUND couplings.

The sealed badge engine reaches other systems ONLY through these, so those systems (titles, notifications) can
be reworked or archived without opening the engine. Kept deliberately crude. See
docs/design/rebuild/badge-backend-rebuild.md §3.6.
"""
import logging

from django.db.models import Q

from trophies.models import UserTitle, UserGroupBadge

logger = logging.getLogger(__name__)

# Distinct from the legacy 'badge' source so the old and new title systems never collide during the interim.
TITLE_SOURCE = 'badge_series'

#: The retiring tier-badge system's source. The ONLY source this system will adopt a row from (see
#: grant_badge_title): a 'milestone' row is a one-off award with its own meaning and label, and claiming
#: one would silently reclassify a hunter's award.
LEGACY_TITLE_SOURCE = 'badge'


def badge_gives_title_q(title_id, prefix=''):
    """Badges that give this title: a main edition gives its series' title, a curated badge its own
    (`GroupBadge.granted_title`, as a filter). The ONE statement of that rule for queries. `prefix` reaches
    GroupBadge from the queried model, e.g. 'group_badge__'."""
    return (Q(**{f'{prefix}is_curated': False, f'{prefix}series__title_id': title_id})
            | Q(**{f'{prefix}is_curated': True, f'{prefix}title_id': title_id}))


def grant_badge_title(profile_id, group_badge):
    """Grant the title this badge gives, if any (`GroupBadge.granted_title`). Idempotent. Takes profile_id so the
    batch path never has to hold Profile objects.

    UserTitle is unique on (profile, title) WITHOUT source_type, so when a series reuses a legacy Badge's Title
    the row may already exist under another source. get_or_create alone would return it untouched and this
    system would have recorded nothing -- the hunter holds the title, but every count filtered to TITLE_SOURCE
    is blind to them, and `revoke_badge_title_if_orphaned` can never clean it up. That shipped: titles read as
    "Be the first" while the viewer was wearing them, and rarity graded off a fraction of the real holders.

    So a LEGACY row is ADOPTED. They hold a badge in this series, which is the whole bar for the title; which
    system first wrote the row is bookkeeping. `earned_at` is left alone -- it is a real date, and this is a
    correction rather than a re-grant.

    Only `LEGACY_TITLE_SOURCE`, never 'milestone': a one-off award carries its own label ("Special award") and
    its own dashboard bucket, so adopting one would reclassify a hunter's award and overwrite the source_id
    that points at what granted it.

    NOTE the consequence, which is deliberate: an adopted row becomes revocable by this system, so if the
    group badge later lapses `revoke_badge_title_if_orphaned` deletes it even though the hunter's legacy
    UserBadge may still stand. That follows the cutover decision -- the new system is the authority on who
    holds a series title -- but it IS a behaviour change for legacy holders. See test_badge_apply."""
    title_id, series_id = group_badge.granted_title_id, group_badge.series_id
    if not title_id:
        return
    _, created = UserTitle.objects.get_or_create(
        profile_id=profile_id, title_id=title_id,
        defaults={'source_type': TITLE_SOURCE, 'source_id': series_id},
    )
    if not created:
        UserTitle.objects.filter(
            profile_id=profile_id, title_id=title_id, source_type=LEGACY_TITLE_SOURCE,
        ).update(source_type=TITLE_SOURCE, source_id=series_id)


def revoke_badge_title_if_orphaned(profile_id, group_badge):
    """Remove the title this badge gave, only when no badge the profile still holds gives the same one (call AFTER
    the hold is deleted, so it no longer counts). ANY badge, in any series: one title can sit on a series and on
    its curated badge, so hunters keep it whichever of the two they hold."""
    title_id = group_badge.granted_title_id
    if not title_id:
        return
    still_given = UserGroupBadge.objects.filter(
        badge_gives_title_q(title_id, 'group_badge__'), profile_id=profile_id,
    ).exists()   # binary model: a row IS a current hold
    if not still_given:
        UserTitle.objects.filter(
            profile_id=profile_id, title_id=title_id, source_type=TITLE_SOURCE,
        ).delete()


def emit_badge_earned(profile_id, group_badge_id):
    """The per-badge 'earned' event seam.

    DELIBERATELY still just a log. The ON-SITE notification path is not being ported at cutover: the
    notification inbox is parked pending its own rebuild (`plat_pursuit/urls.py` -- every view in
    `notifications/views.py` is unrouted and `/notifications/` 302s home), so a ported adapter would write
    rows nobody can read. Worse, the legacy consolidation rule is "group by series, keep the highest TIER",
    and this system has no tiers -- it has editions -- so porting means designing a new rule for invisible
    output, against an inbox that is itself being redesigned.

    So this stays the seam. When the notifications rebuild lands it consumes THIS, and the legacy
    `notify_badge_awarded` post_save on UserBadge dies with the rest of the old engine.

    DISCORD is different and is NOT deferred -- it is live and user-visible today. It is announced once per
    run from `announce_badges_earned` below rather than per badge from here, because three editions of one
    series finishing together is one event to a hunter, not three.
    """
    logger.info("badge_earned: profile=%s group_badge=%s", profile_id, group_badge_id)


def announce_badges_earned(profile, group_badges, rewards=()):
    """Announce a run's newly earned group badges to Discord, as ONE consolidated embed.

    Replaces the legacy `send_badge_earned_notification`, which reads tier-shaped `Badge` rows. The shape of
    the message is deliberately the same -- hunters already recognise it -- but a badge is now identified by
    its series AND its edition ("Soulsborne -- Ultra HD"), because in this system those are different badges
    and saying only the series name would make two distinct earns look like a duplicate.

    AT MOST ONCE per (hunter, badge), enforced by `GroupBadgeAnnouncement`. `UserGroupBadge` is binary, so
    a revoke deletes the row and a later re-earn looks exactly like a first earn -- meaning PSN flux, a DLC
    drop, or a curator editing a stage would re-ping a hunter about a badge they have held for a year. The
    legacy engine's `maintenance` state made that impossible; this marker restores the property.

    The guard lives HERE rather than at the call site so every caller inherits it: the sync path, the bot's
    recheck, a Discord link, and any future one.

    Markers are written BEFORE the send, so a crash mid-send loses an announcement rather than duplicating
    one. That is the right way round -- duplicate pings are the failure being fixed, and a missed one is
    invisible.

    Never raises: an announcement is the least important thing happening in a sync, and the badges are
    already written by the time this runs.

    `rewards` (phase 4): [(kind, group_badge or None, series)], masteries / Full Sets / Series Masters gained
    in the same run. ONCE EVER per hunter and reward too (owner, 2026-10-25), by `RewardAnnouncement`, and in
    the SAME embed as the run's badges, so finishing a series is one ping.
    """
    from trophies.models import GroupBadgeAnnouncement
    from trophies.discord_utils.discord_notifications import (
        send_badge_rewards_notification, send_group_badges_earned_notification,
    )

    if not profile or not (group_badges or rewards):
        return
    try:
        already = set(
            GroupBadgeAnnouncement.objects
            .filter(profile=profile, group_badge__in=group_badges)
            .values_list('group_badge_id', flat=True)
        ) if group_badges else set()
        fresh = [gb for gb in group_badges if gb.id not in already]
        fresh_rewards = _fresh_rewards(profile, list(rewards))
        if not fresh and not fresh_rewards:
            return

        # ignore_conflicts: two syncs racing the same profile would otherwise raise on the unique
        # constraint, and the loser should simply stay silent -- which is exactly what this produces.
        GroupBadgeAnnouncement.objects.bulk_create(
            [GroupBadgeAnnouncement(profile=profile, group_badge=gb) for gb in fresh],
            ignore_conflicts=True,
        )
        if fresh:
            send_group_badges_earned_notification(profile, fresh, fresh_rewards)
        else:
            send_badge_rewards_notification(profile, fresh_rewards)
    except Exception:
        logger.exception("badge announce failed: profile=%s", getattr(profile, 'id', None))


def _fresh_rewards(profile, rewards):
    """The rewards never announced to this hunter, marked announced (before the send, as badges are)."""
    from trophies.models import RewardAnnouncement

    if not rewards:
        return []
    seen = set(
        RewardAnnouncement.objects.filter(profile=profile)
        .filter(Q(group_badge__in=[gb for _, gb, _ in rewards if gb])
                | Q(series__in=[s for _, gb, s in rewards if gb is None]))
        .values_list('kind', 'group_badge_id', 'series_id')
    )

    def key(kind, gb, series):
        return (kind, gb.id, None) if gb else (kind, None, series.id)

    fresh = [r for r in rewards if key(*r) not in seen]
    RewardAnnouncement.objects.bulk_create(
        [RewardAnnouncement(profile=profile, kind=k, group_badge=gb, series=None if gb else s) for k, gb, s in fresh],
        ignore_conflicts=True,
    )
    return fresh
