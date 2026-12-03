"""Delete a badge series, or one badge of it, with everything that hangs off it.

A plain delete is not enough: stages and the standings join a series by its SLUG, so nothing cascades to them, and a
hunter's title is a row of its own. Deleting the row alone left the stages (counted in the site's totals), a points
row per hunter, and a title nobody could earn or lose again (`sync_series_titles` only knows titles some badge gives).

`plan_delete` reads what would go and why it might be refused; `execute_delete` does it in one transaction. Points
totals are not touched here: they leave out a series that is gone, and are re-summed at the next evaluation.
"""
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Exists, OuterRef

from trophies.models import (
    GroupBadge, SeriesBadgeStanding, SeriesEditionStanding, Stage, UserGroupBadge, UserTitle,
)
from trophies.services.badge_adapters import TITLE_SOURCE, badge_gives_title_q


class BadgeDeleteError(Exception):
    """The delete is refused. The message says what to do first."""


@dataclass
class LeftOut:
    """What the hunters holding one badge that goes have in the series that replaces it."""
    badge: object
    holders: int
    without_same: int     # do not hold the replacement's badge of the same key (its Ultra HD, say)
    without_any: int      # hold none of its badges


@dataclass
class DeletePlan:
    series: object
    badges: list                     # the GroupBadges that go
    whole_series: bool
    replaced_by: object = None       # BadgeSeries the old links go to, or None
    holders: int = 0                 # hunters who hold at least one of them
    stages: int = 0                  # stages that go (a whole series only)
    titles: list = field(default_factory=list)      # [(Title, hunters who lose it, hunters who keep it)]
    left_out: list = field(default_factory=list)    # [LeftOut], one per badge that goes, when there is a replacement
    blockers: list = field(default_factory=list)    # sentences; any of them refuses the delete


def _titles_lost(title_id, doomed_ids):
    """The hunters' title rows no badge that stays still backs. Titles from other sources (a one-off award) are not
    this system's to take."""
    staying = (UserGroupBadge.objects
               .filter(badge_gives_title_q(title_id, 'group_badge__'), profile_id=OuterRef('profile_id'))
               .exclude(group_badge_id__in=doomed_ids))
    return UserTitle.objects.filter(title_id=title_id, source_type=TITLE_SOURCE).exclude(Exists(staying))


def plan_delete(series, badge_key=None, replaced_by=None) -> DeletePlan:
    """What deleting `series` (or only its badge `badge_key`) takes with it. Reads only."""
    badges = list(series.group_badges.select_related('series__title', 'title', 'platform_group'))
    if badge_key:
        badges = [gb for gb in badges if gb.key == badge_key]
        if not badges:
            keys = ', '.join(sorted(series.group_badges.values_list('key', flat=True))) or 'none'
            raise BadgeDeleteError(f'"{series.series_slug}" has no badge "{badge_key}". It has: {keys}.')
        if replaced_by is not None:
            raise BadgeDeleteError('Only a whole series can be replaced by another: one badge has no page of its own.')
    if replaced_by == series:
        raise BadgeDeleteError('A series cannot be replaced by itself.')

    plan = DeletePlan(series=series, badges=badges, whole_series=not badge_key, replaced_by=replaced_by)
    ids = [gb.id for gb in badges]
    plan.holders = UserGroupBadge.objects.filter(group_badge_id__in=ids).values('profile_id').distinct().count()

    titles = {gb.granted_title_id: gb.granted_title for gb in badges if gb.granted_title_id}
    if plan.whole_series and series.title_id:
        titles[series.title_id] = series.title       # its editions may all be gone already
    for title_id, title in titles.items():
        lost = _titles_lost(title_id, ids).count()
        held = UserTitle.objects.filter(title_id=title_id, source_type=TITLE_SOURCE).count()
        plan.titles.append((title, lost, held - lost))

    if replaced_by is not None:
        plan.left_out = [_left_out(gb, replaced_by) for gb in badges]
    if plan.whole_series:
        plan.stages = Stage.objects.filter(series_slug=series.series_slug).count()
        plan.blockers = _series_blockers(series)
    return plan


def _series_blockers(series) -> list:
    blockers = []
    claim = getattr(series, 'artwork_claim', None)
    if claim is not None:
        blockers.append(f'A donor paid for its artwork ({claim}). Keep this series, or move that claim to the series '
                        f'that keeps the art first.')
    borrowers = list(series.artwork_dependents.values_list('series_slug', flat=True))
    if borrowers:
        blockers.append(f"These series show its artwork: {', '.join(borrowers)}. Change their shared artwork first.")
    if series.art_reveal_items.exists():
        blockers.append('It is part of an art reveal event, which would lose that reveal.')
    return blockers


def _left_out(badge, replaced_by) -> LeftOut:
    holds = UserGroupBadge.objects.filter(group_badge=badge)
    there = UserGroupBadge.objects.filter(group_badge__series=replaced_by, group_badge__is_live=True,
                                          profile_id=OuterRef('profile_id'))
    return LeftOut(badge, holds.count(),
                   without_same=holds.exclude(Exists(there.filter(group_badge__key=badge.key))).count(),
                   without_any=holds.exclude(Exists(there)).count())


@transaction.atomic
def execute_delete(plan: DeletePlan) -> None:
    """Do what `plan` says. Refuses a plan with blockers."""
    if plan.blockers:
        raise BadgeDeleteError(' '.join(plan.blockers))
    series, ids = plan.series, [gb.id for gb in plan.badges]
    # Titles first: which ones go is decided by the holds that are about to be deleted.
    for title, _, _ in plan.titles:
        _titles_lost(title.id, ids).delete()

    if not plan.whole_series:
        SeriesEditionStanding.objects.filter(
            series_slug=series.series_slug,
            platform_group_key__in=[gb.key for gb in plan.badges if not gb.is_curated]).delete()
        GroupBadge.objects.filter(id__in=ids).delete()
        return

    slug = series.series_slug
    SeriesEditionStanding.objects.filter(series_slug=slug).delete()
    SeriesBadgeStanding.objects.filter(series_slug=slug).delete()
    if plan.replaced_by is not None:
        into = plan.replaced_by
        # The old series may itself have replaced others: their links move on with it.
        into.former_slugs = list(dict.fromkeys([*into.former_slugs, *series.former_slugs, slug]))
        into.save(update_fields=['former_slugs'])
    series.delete()
    Stage.objects.filter(series_slug=slug).delete()
