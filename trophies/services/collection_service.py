"""Collection Gallery page context builder (grouping-badge system).

The Collection (`/my-pursuit/collection/`) is the Pursuer's badge Gallery -- a single filter / sort / search
wall of the badges they've ENGAGED with: the live group badges (editions -- Legacy HD / Ultra HD) of every
series they either HOLD an edition of (a UserGroupBadge) or have STARTED (a SeriesBadgeStanding with progress).
Earned editions gleam and in-progress ones show that EDITION's own progress. An edition you have NO progress on
is dropped -- unless the whole series is untouched, so a series can never vanish from the wall entirely.
Full-catalog discovery lives on the Browse badge Gallery, not here.

Grouping-badge model: no tiers. The medallion frames reuse group_medallion_layers (so metals / avatars / holo
match the rest of the site) + group_rarity, with per-viewer state layered on: earned = held; in_progress = THIS
edition has partial progress; else unearned. Per-edition progress is READ from the materialized
SeriesBadgeStanding.group_progress read-model (written by the sync's recompute_standing), NOT live-evaluated --
so the wall stays a cheap fixed-cost read regardless of account size, and it derives state through the SAME
shared helper (badge_xp.edition_display_state) the live badge-detail view uses, so the wall and the modal can't
disagree. Both reflect the last sync. See docs/design/rebuild/badge-backend-rebuild.md. Read-only, whale-safe.
"""
import logging
from collections import defaultdict
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone

from trophies.models import BadgeSeries, GroupBadge, UserGroupBadge, SeriesBadgeStanding
from trophies.services.badge_detail_service import group_medallion_layers
from trophies.services.badge_rarity import group_rarity
from trophies.services.rarity import community_size
from trophies.services.badge_xp import edition_display_state

logger = logging.getLogger(__name__)

_RECENT_DAYS = 7   # window for the header's "+N this week" pill + the per-badge "new" ping

# Badge-type sections (for the Set filter) in the Collection's order + the palettes that cycle per section.
_SECTION_ORDER = ['series', 'franchise', 'collection', 'megamix', 'developer', 'user', 'event']
_PALETTES = ['cobalt', 'amber', 'emerald', 'violet']

#: The model's own choice labels ("User", "Megamix"): the words the Browse Badges chips and game-page badge
#: cards already show, so every badge surface names a type the same way. Singular everywhere, sections included.
_TYPE_LABELS = dict(BadgeSeries.BADGE_TYPES)


def badge_type_label(badge_type):
    """One badge type's display label, from BadgeSeries.BADGE_TYPES."""
    return _TYPE_LABELS.get(badge_type, str(badge_type).capitalize())


def badge_type_sections():
    """[(badge_type, label)] in the Collection's section order. PUBLIC so the Challenge Optimizer's badge step
    names whole types the way the Collection's Set filter does."""
    return [(key, badge_type_label(key)) for key in _SECTION_ORDER]

# Gallery sort options (client-side, applied by collection.js). Progress-forward by default so "what am I close
# on" is the first answer. (key, label) -- order = dropdown order.
COLLECTION_SORTS = [
    ('progress', 'Closest to complete'),
    ('earned', 'Recently earned'),
    ('rarity', 'Rarest first'),
    ('series', 'Series (A-Z)'),
    ('edition', 'Edition'),
]
DEFAULT_SORT = 'progress'


def _engaged_series(profile):
    """The series the viewer is engaged with: they HOLD an edition (a UserGroupBadge) or have STARTED it (a
    SeriesBadgeStanding row exists only while there are points or progress in it). ONE bounded read of the held editions
    (with every field the wall needs off them) + one of the standings -- both catalog-bounded, not
    trophy-bounded. Returns (engaged_slugs, holds, earned_at, standings, mastered) where holds = {group_badge_id:
    is_holo}, earned_at = {group_badge_id: dt}, standings = {series_slug: SeriesBadgeStanding} (carries
    group_progress) and mastered = the set of mastered group_badge ids."""
    held_rows = list(
        UserGroupBadge.objects.filter(profile=profile)
        .values_list('group_badge_id', 'is_holo', 'group_badge__series__series_slug', 'earned_at', 'mastered_at')
    )
    holds = {gid: is_holo for gid, is_holo, _slug, _ea, _ma in held_rows}
    earned_at = {gid: ea for gid, _holo, _slug, ea, _ma in held_rows}
    held_slugs = {slug for _gid, _holo, slug, _ea, _ma in held_rows}
    mastered = {gid for gid, _holo, _slug, _ea, ma in held_rows if ma is not None}
    standings = {sb.series_slug: sb for sb in SeriesBadgeStanding.objects.filter(profile=profile)}
    return (held_slugs | set(standings)), holds, earned_at, standings, mastered


def badge_frame(gb, holds, standings, participants, mastered=frozenset()):
    """A collection Gallery frame for one group badge (edition), with the viewer's PER-EDITION state layered on.
    Progress is READ from the series' materialized SeriesBadgeStanding.group_progress read-model (per-edition
    {GroupBadge.key: [cleared, gating]}), then run through the shared badge_xp.edition_display_state -- the
    SAME derivation the live badge-detail view uses, so the wall and the modal can't disagree:
      - held                                    -> 'earned' (holo at 100% on the gating stages; MASTERED,
                                                   in `mastered`, at 100% on every stage, phase 4),
      - not held, THIS edition has partial progress -> 'in_progress' + its own progress,
      - else                                    -> 'unearned' (an edition the viewer has 0% on, which the series
                                                   furthest-along would wrongly paint). build_collection_context
                                                   then drops these unless the whole series is untouched.
    Reuses group_medallion_layers (art) + group_rarity (live rarity), so it matches the browse pages exactly."""
    series, pg = gb.series, gb.platform_group
    tier, layers, is_avatar = group_medallion_layers(gb)
    held = gb.id in holds
    st = standings.get(series.series_slug)
    # THIS edition's [cleared, gating] from the read-model. Shape-guard the value: a malformed row must fall
    # back to "no progress" for THIS badge, never raise (a raise here degrades the WHOLE wall, not one cell).
    raw = st.group_progress.get(gb.key) if st else None
    cleared, gating = raw if isinstance(raw, (list, tuple)) and len(raw) == 2 else (0, 0)

    state, progress_pct = edition_display_state(held, cleared, gating)
    is_holo = bool(holds.get(gb.id)) if held else False
    # EVERY state carries the "X / Y stages" count now -- the collection surfaces render a permanent meter,
    # so a held badge reads N / N behind a full bar rather than dropping the figure that gives the bar its
    # meaning. (It used to be in-progress only, when earned badges showed no meter at all.)
    #
    # An earned badge takes its count from `gating`, NOT from `cleared`: edition_display_state short-circuits
    # on `held` and returns 100 without reading either, so nothing has ever depended on what the read-model
    # stores in `cleared` for a held row. Deriving the numerator from it would newly depend on that, and a
    # row that stopped tracking at hold would render a full bar over "0 / 5".
    stages_done, stages_total = (gating, gating) if state == 'earned' else (cleared, gating)
    # How many stages this edition takes. Straight from `gating` -- the read-model now materializes every
    # EARNABLE edition, not just started ones (badge_xp.recompute_standing), so an untouched edition
    # carries its real [0, gating] and needs no fallback.
    #
    # An earlier pass derived this from the series' Stage count when the entry was missing. That is wrong
    # and was reverted: gating is PER EDITION, so a series with stages that don't run on this platform
    # group would read "0 / 8" and then SHRINK to "1 / 5" on the first clear. It also gave a chase to
    # editions that cannot be earned at all, and turned the deliberate `(0, 0)` shape-guard above into a
    # confident wrong number. There is no safe series-level approximation of a per-edition count.
    chase_total = gating

    pct, cls = group_rarity(gb.earned_count, participants)
    return {
        'tier': tier,
        'state': state,
        'art_layers': layers,
        'is_avatar': is_avatar,
        'is_holographic': held and is_holo,
        'is_mastered': held and gb.id in mastered,
        'series_name': series.name,
        # The badge's KIND ("Series", "Franchise" ...), on the caption: a series and a franchise badge can share a
        # name, art and edition, and without it the pair read as one badge twice (review ID-08).
        'badge_kind': series.get_badge_type_display(),
        'franchise': series.franchise.name if series.franchise_id else None,
        'collection': series.collection.name if series.collection_id else None,
        'developer': series.developer.name if series.developer_id else None,
        'badge_id': gb.id,
        'dom_id': f'card-{gb.id}',
        'series_slug': series.series_slug,
        'group_key': gb.key,            # the `?group=` deep link
        'group_name': gb.label,         # "Ultra HD", or a curated badge's name: for search + the caption stat
        'badge_name': gb.label,
        'edition_key': pg.key,          # the wall's Edition filter, where every curated badge is one group
        'edition_order': pg.sort_order,  # ... and the Edition sort: the editions in their order, curated last
        'progress_pct': progress_pct,
        'stages_done': stages_done,
        'stages_total': stages_total,   # medallion renders "stages_done / stages_total" below the meter when > 0
        # The CAPTION's chase count, deliberately separate from stages_* above: it is what is LEFT, so it
        # empties for an earned badge (nothing left to chase) where stages_* reports what the badge took.
        # It used to exist mainly to give an unstarted edition a "0 / 5 stages" caption, on the argument
        # that this was the most motivating number on the card; those editions are no longer built for a
        # series already in play, so its remaining job is the in-progress caption.
        'chase_done': cleared if not held else 0,
        'chase_total': chase_total if not held else 0,
        'rarity_pct': pct or 0,
        'rarity_class': cls,
    }


def build_collection_context(profile, sort=DEFAULT_SORT):
    """Assemble the Collection Gallery context: a flat `list_badges` of the viewer's engaged editions + a
    summary (held / in-progress / per-edition composition) + the Set themes. Read-only + whale-safe: a fixed
    handful of bulk reads (held rows, standings, pursuer counts, catalog count) -- no live eval, no per-badge
    queries. Per-edition progress comes from the standings' materialized group_progress read-model.
    `sort` picks the initial dropdown value (the wall is sorted client-side); unknown values fall back."""
    if sort not in dict(COLLECTION_SORTS):
        sort = DEFAULT_SORT
    context = {
        'list_badges': [], 'themes': [],
        'summary': {'total': 0, 'catalog_total': 0, 'earned': 0, 'in_progress': 0, 'holo': 0, 'mastered': 0,
                    'pct': 0, 'recent': 0, 'editions': []},
        # sort_options was dropped from the context 2026-08-23 (audit): the gallery template
        # hardcodes its <option>s, so the key had no consumer and could silently drift from
        # the server-side validation list (COLLECTION_SORTS stays for exactly that check).
        'sort': sort,
    }
    try:
        engaged, holds, earned_at, standings, mastered = _engaged_series(profile)
        if not engaged:
            return context

        group_badges = list(
            GroupBadge.objects.filter(is_live=True, series__series_slug__in=engaged)
            .select_related('series', 'series__franchise', 'series__collection', 'series__developer',
                            'series__submitted_by', 'series__artwork_source', 'platform_group')
            .order_by('series__name', 'platform_group__sort_order', 'id')
        )
        if not group_badges:
            return context

        # Live rarity denominator: the whole community, one cached scalar (was a grouped per-series
        # pursuer count -- one query fewer on a page that grades every engaged badge).
        participants = community_size()
        recent_cutoff = timezone.now() - timedelta(days=_RECENT_DAYS)

        # Palette per badge type (for the Set filter theme swatches), in section order.
        by_type = defaultdict(list)
        for gb in group_badges:
            by_type[gb.series.badge_type].append(gb)
        ordered_types = ([t for t in _SECTION_ORDER if t in by_type]
                         + [t for t in by_type if t not in _SECTION_ORDER])
        palette_of = {t: _PALETTES[i % len(_PALETTES)] for i, t in enumerate(ordered_types)}

        catalog_total = GroupBadge.objects.filter(is_live=True).count()   # the whole earnable catalog (denominator)

        list_badges, edition_counts = [], {}
        earned = in_progress = recent = holo = mastered_count = 0
        for gb in group_badges:
            fr = badge_frame(gb, holds, standings, participants, mastered)
            btype = gb.series.badge_type
            fr['theme'] = badge_type_label(btype)
            fr['palette'] = palette_of.get(btype, _PALETTES[0])
            ea = earned_at.get(gb.id)
            fr['earned_ts'] = int(ea.timestamp()) if ea else 0
            fr['earned_date'] = ea.strftime('%b %d, %Y') if ea else ''
            fr['is_new'] = bool(ea and ea >= recent_cutoff)
            list_badges.append(fr)

            # Edition composition: EVERY engaged edition is counted (0 allowed). The header's facts line names
            # only the editions with something earned (rule 3, PR-04), so a 0 here is simply not printed.
            ec = edition_counts.get(gb.platform_group.key)
            if ec is None:
                ec = edition_counts[gb.platform_group.key] = {
                    'key': gb.platform_group.key, 'label': gb.platform_group.name,
                    'count': 0, 'sort': gb.platform_group.sort_order, 'tier': fr['tier'],
                }

            if fr['state'] == 'earned':
                earned += 1
                ec['count'] += 1
                if fr['is_new']:
                    recent += 1
                if fr['is_mastered']:
                    mastered_count += 1
                elif fr['is_holographic']:
                    holo += 1       # holo short of mastery: a mastered badge is counted once, as mastered
            elif fr['state'] == 'in_progress':
                in_progress += 1

        # Drop the untouched EDITIONS of a series the hunter is already on. Engagement is per SERIES, so
        # clearing a stage on Ultra HD also mounts the Legacy HD edition of the same series -- and a wall
        # could be mostly badges nobody had touched. Every new compatibility grouping multiplies that.
        #
        # Scoped per series, and only where something in that series survives: a series with no progress on
        # ANY edition keeps all of them. Blanket-dropping every unearned frame also deleted those series
        # outright -- a standing whose `group_progress` is empty (stale, or written before that read-model
        # materialized every earnable edition) reads as unearned on every edition, so a series the hunter
        # genuinely holds progress in would silently vanish. Losing a series is a worse failure than
        # showing a spare edition of one.
        #
        # Filtered AFTER the summary loop: `earned` / `in_progress` / `holo` / `recent` count what the
        # hunter HAS and the filter cannot change them. `editions` is built from every engaged edition; the
        # header's facts line prints only the ones with a count.
        #
        # The gallery labels what survives "N started" (PR-04). That holds for the kept untouched editions
        # too: they belong to a series with a standing, i.e. one the hunter has genuinely begun.
        #
        # This reverses an earlier call -- the untouched edition was kept as a "waiting mount" on the theory
        # that "0 / 5 stages" was motivating there. In practice it read as clutter and crowded out the
        # editions actually being chased.
        touched = {fr['series_slug'] for fr in list_badges if fr['state'] != 'unearned'}
        list_badges = [
            fr for fr in list_badges
            if fr['state'] != 'unearned' or fr['series_slug'] not in touched
        ]

        # Counted from the filtered wall so the header cannot claim more badges than are shown.
        total = len(list_badges)
        on_wall = {fr['edition_key'] for fr in list_badges}
        themes = [{'name': badge_type_label(t), 'palette': palette_of[t]} for t in ordered_types]
        context.update({
            'list_badges': list_badges,
            'themes': themes,
            'summary': {
                'total': total,                     # CARDS SHOWN, not engaged editions (gates the header + tally)
                'catalog_total': catalog_total,     # ALL live group badges -- the "N of M collected" denominator
                'earned': earned,
                'in_progress': in_progress,
                'holo': holo,
                'mastered': mastered_count,
                'pct': round(earned / catalog_total * 100) if catalog_total else 0,
                'recent': recent,
                # Held-badge composition by EDITION (Ultra HD / Legacy HD / every curated badge); each engaged one is
                # present. `on_wall`: a card of it is shown, so a filter for it has something to show.
                'editions': [
                    {'key': v['key'], 'label': v['label'], 'count': v['count'], 'tier': v['tier'],
                     'on_wall': v['key'] in on_wall}
                    for v in sorted(edition_counts.values(), key=lambda e: e['sort'])
                ],
            },
        })
    except Exception:
        logger.exception("Collection Gallery build failed for profile %s", getattr(profile, 'id', '?'))
    return context


def closest_badge(profile):
    """The series this Pursuer is nearest to finishing, or None. `{series_slug, series_name, cleared,
    total, pct}`.

    Home's Collection CTA reads this: a forward-looking reason to click, beside the backward-looking proof
    of the medallions they already hold.

    It replaces `dashboard_service.provide_badge_progress`, which Home borrowed when it was built and which
    read the LEGACY `UserBadgeProgress` table -- so the rebuilt homepage was showing "the next earnable
    TIER per series", a shape this system does not have. `progress_bp` is the materialized
    furthest-along fraction over a series' editions and means exactly "how close are they", so this is a
    read rather than a computation.

    Three exclusions, and the last two are not the same as the first:

    1. **The finished (`10000` bp).** Pointing at a completed series is not a reason to click.
    2. **Series the hunter already HOLDS.** Under `completion_policy='min_count'` (megamix) a badge is
       earned at `min_required` gating stages while `progress_bp` measures cleared/gating, so a hunter can
       hold the badge at 3750 bp. Filtering on progress alone offered them a medallion already on their
       wall. Under policy `'all'` the two coincide, which is why this only shows up on megamix series.
       HOLDS means a main edition: a curated badge covers part of the series, and the progress below is a main
       edition's, so holding one is no reason to stop pointing at the rest.
    3. **Series with no live edition.** `recompute_standing` only ever deletes standings for the series it
       was handed, and it is only ever handed live ones -- so a standing written while a series was live
       (or by `evaluate_badges --series`, which deliberately includes dormant badges for testing) survives
       the series going dormant, forever. Without this gate a curator smoke-testing an unreleased series
       against real profiles put that series in those hunters' Home CTA and weekly email.

    Ordered by the same `(-progress_bp, advanced_at)` the per-series board uses, so the tie-break is
    "whoever got to this rung first" rather than an arbitrary row.

    Bounded, catalog-scoped reads: the profile's standings (indexed by the `(profile, series_slug)` unique
    constraint), two small slug sets, and one name lookup.
    """
    held_slugs = set(
        UserGroupBadge.objects
        .filter(profile=profile, group_badge__is_curated=False)
        .values_list('group_badge__series__series_slug', flat=True)
    )
    live_slugs = set(BadgeSeries.objects.live().values_list('series_slug', flat=True))
    candidate_slugs = live_slugs - held_slugs
    if not candidate_slugs:
        return None

    standing = (
        SeriesBadgeStanding.objects
        .filter(profile=profile, progress_bp__gt=0, progress_bp__lt=10000,
                series_slug__in=candidate_slugs)
        .order_by('-progress_bp', 'advanced_at')
        .values('series_slug', 'stages_cleared', 'stages_total')
        .first()
    )
    if not standing:
        return None

    name = (
        BadgeSeries.objects.filter(series_slug=standing['series_slug'])
        .values_list('name', flat=True).first()
    )
    total = standing['stages_total'] or 0
    return {
        'series_slug': standing['series_slug'],
        # The slug is a poor label but a correct one; a series row can lag a standing after a rename.
        'series_name': name or standing['series_slug'],
        'cleared': standing['stages_cleared'],
        'total': total,
        'pct': round(100 * standing['stages_cleared'] / total) if total else 0,
    }
