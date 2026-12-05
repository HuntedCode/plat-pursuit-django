"""Batched, whale-safe assembly of badge-LIST cards for the grouping-badge system.

The list page (Gallery + Series views) renders many badges at once, so this NEVER calls the per-series
badge_detail_service.get_badge_detail (a heavy single-series pass -- catalog build, games/ratings/contracts,
stage journeys, per-group user stats). Instead it does a fixed handful of BULK queries for a page of group
badges -- pursuer counts for live rarity, the viewer's holds -- and builds each card's medallion frame from the
shared group_medallion_layers helper. Zero per-card queries, no engine pass; the query count does not grow with
the number of cards. Rarity is derived live (see badge_rarity); state on the list is binary (earned / not),
since per-badge in-progress is engine-derived and not whale-safe across a catalog.
"""
from collections import defaultdict

from django.db.models import Count, Q
from django.utils.text import slugify

from trophies.models import BadgeSeries, GroupBadge, SeriesBadgeStanding, UserGroupBadge
from trophies.services.badge_detail_service import group_medallion_layers
from trophies.services.badge_rarity import group_rarity
from trophies.services.rarity import community_size

#: Badges a Series tile shows before it says "+2 more". One row on a desktop, two by two on a phone.
SERIES_TILE_BADGES = 4


def known_badge_types(values):
    """The badge types in `values` that exist. Both Browse views drop the rest, so an old link to a type that is gone
    (`?badge_type=franchise`) shows every badge, as its chips do, not an empty page."""
    known = dict(BadgeSeries.BADGE_TYPES)
    return [value for value in values if value in known]


def live_editions(*, groups=(), badge_types=(), query=''):
    """Live GroupBadges (editions), filtered DB-side by platform-group keys, badge types and a name search, with
    the select_related every card builder here needs (no per-card FK query). UNSORTED: each caller orders it.

    The Browse Gallery's filter body, lifted out so the Challenge Optimizer's badge picker filters editions by
    exactly the same rules rather than a copy. The search matches the series slug OR name, like the gallery."""
    qs = GroupBadge.objects.filter(is_live=True).select_related(
        'series', 'series__artwork_source', 'series__franchise', 'series__collection', 'series__developer',
        'platform_group',
    )
    groups = [k for k in groups if k]
    if groups:
        qs = qs.filter(platform_group__key__in=groups)
    badge_types = known_badge_types(badge_types)
    if badge_types:
        qs = qs.filter(series__badge_type__in=badge_types)
    query = (query or '').strip()
    if query:
        qs = qs.filter(Q(series__series_slug__icontains=slugify(query)) | Q(series__name__icontains=query))
    return qs


def _list_frame(gb, tier, layers, is_avatar, held, is_holo, stages_done=None, stages_total=None,
                mastered=False) -> dict:
    """A SHOWCASE medallion frame for a list card: the full-colour display piece (ownership is shown by a
    separate card marker, not by desaturating the art). No progress meter / engraving rank -- those need the
    engine / Redis and stay off the catalog wall. A holo hold shimmers, and a mastered one wears its rim and
    crown, as a personal flourish."""
    series = gb.series
    return {
        'tier': tier,
        'state': 'earned',                          # showcase full-colour; the card carries the owned marker
        'art_layers': layers,
        'is_avatar': is_avatar,                     # user-badge avatar subject -> circle-masked + shrunk
        'is_holographic': bool(held and is_holo),
        'is_mastered': bool(held and mastered),
        'series_name': series.name,
        'franchise': series.franchise.name if series.franchise_id else None,
        'collection': series.collection.name if series.collection_id else None,
        'developer': series.developer.name if series.developer_id else None,
        # BOTH halves or neither. The medallion renders `{{ stages_done|default:0 }} / {{ total }}`
        # behind `{% if total %}`, so a total without a done reads "0 / 5" to a hunter who has
        # finished the badge. While `required_stages` was the unwritten 0 that gate was always false
        # and the count was simply absent -- giving the column a writer is what made this reachable.
        # `stages_done` is None for an anonymous viewer, which zeroes the total and keeps the count
        # off the card: on a catalogue wall, "0 / 5" for someone with no account is noise, not data.
        'stages_total': (stages_total or 0) if stages_done is not None else 0,
        'stages_done': stages_done or 0,
        'badge_id': gb.id,
    }


def _edition_progress(gb, held, progress):
    """(stages_done, stages_total) for ONE edition, from the per-edition read-model.

    Shape-guarded the way collection_service guards it: a malformed row falls back to no progress for
    this badge rather than raising, because a raise here degrades the whole wall instead of one cell.

    A held badge reads N / N from its own gating count, not from the stored `cleared`: the read-model
    can stop tracking a row once it is held, and a full bar over "0 / 5" is the failure that produces.
    An edition with no entry (never touched, or no standing row at all) reads 0 over its catalogue
    count, which is what `required_stages` is for.
    """
    raw = (progress.get(gb.series.series_slug) or {}).get(gb.key)
    cleared, gating = raw if isinstance(raw, (list, tuple)) and len(raw) == 2 else (0, 0)
    if held:
        total = gating or gb.required_stages
        return total, total
    return cleared, (gating or gb.required_stages)


def build_list_cards(group_badges, profile) -> list:
    """Cards for a page of GroupBadges (already select_related'd on series + platform_group), in the SAME order.
    Each card: {group_badge, series, platform_group, frame, rarity_pct, rarity_class, earned, is_holo, is_mastered,
    earned_count}. TWO bulk queries beyond the caller's queryset for a signed-in viewer (their holds,
    and their per-edition standings), ZERO for an anonymous one -- whale-safe regardless of page size.
    The community-size denominator is a cached scalar, so it usually costs no query at all."""
    group_badges = list(group_badges)
    if not group_badges:
        return []

    # Live-rarity denominator: the whole community, one cached scalar (was a grouped per-series
    # pursuer count -- one query fewer, and it cannot disagree with the badge detail page).
    community = community_size()

    # The viewer's holds (earned + holo + mastered), one query. Anonymous -> no holds -> everything reads as
    # not-earned.
    holds, mastered = {}, set()
    cleared = {}
    if profile:
        rows = list(
            UserGroupBadge.objects.filter(profile=profile, group_badge__in=group_badges)
            .values_list('group_badge_id', 'is_holo', 'mastered_at')
        )
        holds = {gid: holo for gid, holo, _ in rows}
        mastered = {gid for gid, _, at in rows if at is not None}
        # The viewer's PER-EDITION progress, one bulk query keyed on series_slug (SeriesBadgeStanding
        # has no FK to the series).
        #
        # `group_progress`, NOT `stages_cleared`. The first cut read `stages_cleared`, which is a
        # SERIES-level figure -- specifically the best edition's count (badge_xp picks
        # `max(results, key=_fraction)`) -- and paired it with `required_stages`, which is strictly
        # per-edition. A hunter holding Ultra HD (5 stages) with nothing on Legacy HD (3) rendered
        # "5 / 3" on the Legacy card: a numerator above its denominator, on a badge with no progress.
        # collection_service.py already carries the comment explaining why no series-level
        # approximation of a per-edition count is safe; this is the same read-model it uses.
        progress = dict(
            SeriesBadgeStanding.objects
            .filter(profile=profile, series_slug__in={gb.series.series_slug for gb in group_badges})
            .values_list('series_slug', 'group_progress')
        )

    cards = []
    for gb in group_badges:
        held = gb.id in holds
        is_holo = bool(holds.get(gb.id, False))
        tier, layers, is_avatar = group_medallion_layers(gb)
        pct, cls = group_rarity(gb.earned_count, community)
        cards.append({
            'group_badge': gb,
            'series': gb.series,
            'platform_group': gb.platform_group,
            'frame': _list_frame(
                gb, tier, layers, is_avatar, held, is_holo,
                *_edition_progress(gb, held, progress) if profile else (None, gb.required_stages),
                mastered=gb.id in mastered,
            ),
            'rarity_pct': pct,
            'rarity_class': cls,
            'earned': held,
            'is_holo': is_holo,
            'is_mastered': held and gb.id in mastered,
            'earned_count': gb.earned_count,
        })
    return cards


def _series_card_name(series) -> str:
    """The series' broadest affiliation for the tile heading: franchise > collection > developer > name."""
    fr = series.franchise.name if series.franchise_id else None
    co = series.collection.name if series.collection_id else None
    dv = series.developer.name if series.developer_id else None
    return fr or co or dv or series.name


def build_series_items(series_list, profile) -> list:
    """Per-SERIES tiles for the Series view: each series' live group badges as cards, grouped by series. Reuses
    build_list_cards, so it's the same batched/whale-safe path -- one group-badge fetch for the page + the two
    bulk maps. Returns items in the input series order:
    {series, card_name, badge_type, total_earned, cards, more}. `cards` is the first SERIES_TILE_BADGES and `more` how
    many are left, so a big series never makes its whole row of tiles taller; `total_earned` counts every badge."""
    series_list = list(series_list)
    if not series_list:
        return []
    slugs = [s.series_slug for s in series_list]
    gbs = list(
        GroupBadge.objects.filter(is_live=True, series__series_slug__in=slugs)
        .select_related('series', 'series__artwork_source', 'series__franchise', 'series__collection', 'series__developer', 'platform_group')
        .order_by('platform_group__sort_order', 'id')
    )
    by_series = defaultdict(list)
    for card in build_list_cards(gbs, profile):
        by_series[card['series'].series_slug].append(card)

    items = []
    for s in series_list:
        s_cards = by_series.get(s.series_slug, [])
        items.append({
            'series': s,
            'card_name': _series_card_name(s),
            'badge_type': s.badge_type,
            'total_earned': sum(c['earned_count'] for c in s_cards),
            'cards': s_cards[:SERIES_TILE_BADGES],
            'more': max(0, len(s_cards) - SERIES_TILE_BADGES),
        })
    return items
