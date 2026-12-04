"""Assembles the badge-detail page context from the NEW grouping-badge models + the sealed engine.

Replaces the legacy tier-based BadgeDetailView data layer. A series is now N parallel PlatformGroup badges
(Legacy HD / Ultra HD), not a 4-tier ladder. The viewer's per-group state + progress come from ONE whale-safe
engine pass (badge_orchestrator.evaluate_with_catalog); XP/progress are computed live from that same pass (so
they match the per-group numbers); live RANKS come from badge_leaderboards (stored standings).
"""
import logging
from dataclasses import dataclass, field
from itertools import groupby
from math import ceil
from typing import Optional

from django.urls import NoReverseMatch, reverse

from trophies.models import (
    Company, Game, PlatformGroup, ProfileGame, ProfileTrophyGroup, SeriesAward, SeriesBadgeStanding, UserGroupBadge,
)
from trophies.services.badge_engine import (
    delisting_blocks, evaluate_series_rewards, _gates as engine_gates, _qualifies as engine_qualifies,
)
from trophies.services.badge_orchestrator import (
    badge_group_input, badge_stages, build_catalog, catalog_results, catalog_stage_units, evaluate_with_catalog,
    group_members, unit_obtainable,
)
from trophies.services.excused_trophies import ExcusedProgress, candidates
from trophies.services.badge_xp import (
    compute_series_standings, edition_display_state, stage_points, XP_BADGE_COMPLETION_BONUS,
)
from trophies.services.badge_rarity import group_rarity
from trophies.services.developer_family_service import (
    concepts_filing_studio, developer_family_ids, family_developer_credits, is_developer_badge,
    studio_filing_map, studio_sort_key,
)
from trophies.services.rarity import community_size
from trophies.services.rating_service import RatingService
from trophies.services import badge_leaderboards as lb
from trophies.util_modules.assets import safe_static

logger = logging.getLogger(__name__)

# Default medallion metal per platform group until backing_key is set in admin (user pick 2026-08):
# Legacy HD -> gold, Ultra HD -> platinum. Curated badges -> bronze, the one round plate (user pick 2026-12).
_GROUP_BACKING = {'legacy-hd': 'gold', 'ultra-hd': 'platinum', PlatformGroup.CURATED_KEY: 'bronze'}
# Legacy tier backdrops double as the group plates for now (bronze/silver/gold/platinum = 1..4).
TIER_BACKDROP = {'bronze': 1, 'silver': 2, 'gold': 3, 'platinum': 4}
# The studio section for a developer badge's stages that no family studio is credited as developing.
OTHER_STUDIOS_LABEL = 'Other studios'


@dataclass
class GroupView:
    """One badge of the series (a main edition, or a curated badge) for the selector + its panel."""
    group_badge: object          # GroupBadge (id, key, label, effective_funded_by, ... for the template)
    platform_group: object       # PlatformGroup (platforms, medallion_shape, ...); its key/name are NOT the badge's
    art: dict                    # GroupBadge.art_layers()
    state: str                   # 'holo' | 'earned' | 'in_progress' | 'none'
    is_holo: bool
    earned_at: object            # datetime or None
    earners_rank: Optional[int]  # LIVE earners position (the medallion-back value), or None if not held
    earned_count: int
    rarity_pct: Optional[float]  # % of the series' pursuers who earned this group's badge (live-derived), or None
    rarity_class: str            # bucket of rarity_pct: common | uncommon | rare | mythic (or '' when pending)
    stages_cleared: int          # viewer's base-satisfied gating stages
    gating_count: int            # required gating stages for this group
    holo_satisfied_count: int
    progress_pct: int            # 0-100, for the Horizon bar
    segments: list               # one bool per gating stage (True = cleared) for the segmented Horizon
    # Badge-specific facts (this platform group only): games that route to it, its ratings, its XP.
    games_count: int
    avg_difficulty: Optional[float]
    avg_hours: Optional[float]
    xp_on_offer: int
    stages: list                 # the REQUIRED stage ladder, numbered 1..N -- see _group_journey
    #: In scope for this edition but no longer gating: every game of theirs on this edition's platforms is
    #: unobtainable (or delisted where the group excludes them). They do not count toward completion and
    #: carry no stage number, but they still PAY whoever cleared them, so they are shown in their own
    #: labelled section below the ladder rather than dropped.
    retired_stages: list
    #: BONUS stages (`Stage.is_bonus`): never toward the badge, only toward Mastery. Their own labelled section,
    #: unnumbered like the retired ones, and ahead of them: these can still be played.
    bonus_stages: list
    #: A developer badge whose stages in this edition span 2+ studios: the same stages as `stages` /
    #: `retired_stages`, split into `[{'name', 'stages', 'cleared'}]` by filing studio (the developer first,
    #: then its studios A-Z, then "Other studios"). Each section also carries `company` (the Company, for
    #: its logo; None for "Other studios") and `url` (its company page, or None). None when the page shows
    #: one flat ladder, when that ladder is empty, or when the caller did not ask for sections
    #: (`get_badge_detail(studio_sections=)`).
    studio_sections: Optional[list]
    retired_studio_sections: Optional[list]
    #: Nothing left to gate -- the badge cannot be earned by anyone any more. Held rows are revoked and the
    #: page has to say so, because every "0 of 0 stages / N Points on offer" figure around it otherwise
    #: reads as a live chase.
    is_unearnable: bool
    user_stats: Optional[dict]   # the viewer's per-group My Stats (haul/play/games/stages); None for anon
    frame: dict                  # medallion frame dict for components/badge_medallion.html
    #: MASTERY (phase 4): every stage the edition covers at 100% with DLC. `mastered_at` is "Mastered since"
    #: (None = not mastered); `mastery_done` of `mastery_total` stages is the viewer's progress (0 of 0 for anon).
    #: `mastery_offered`: the edition asks more than holo (badge_engine), so its page speaks of Mastery at all.
    mastered_at: object = None
    mastery_done: int = 0
    mastery_total: int = 0
    mastery_offered: bool = False
    #: The edition's current masters: how many, and the first few holds (`badge_leaderboards.badge_masters`).
    masters_count: int = 0
    masters: list = field(default_factory=list)
    masters_more: int = 0        # how many masters the list leaves out ("+N")
    #: The two rates `xp_on_offer` is made of (over `stages` AND `retired_stages`). A curated badge's stages pay 0.
    points_per_stage: int = 0
    points_for_badge: int = 0

    @property
    def scope(self) -> str:
        """What the badge covers, beside its name: an edition's platforms. A curated badge covers them all, so
        listing them says nothing about it; it says what kind of badge it is."""
        return 'Curated' if self.group_badge.is_curated else ' · '.join(self.platform_group.platforms)


@dataclass
class BadgeDetail:
    series: object
    groups: list                 # [GroupView], ordered by platform sort_order
    has_multiple_groups: bool    # drives whether the selector renders
    viewer_state: str            # best across groups: holo > earned > in_progress > none
    series_xp: int               # live from this pass
    series_progress_pct: int     # live, furthest-along across groups
    series_rank: Optional[int]   # stored (relative to all earners), or None
    series_size: Optional[int]   # total profiles with a standing in this series (the rank's denominator)
    community_max_earned: int    # max earned_count across groups (scales the community band's earners bars)
    target_profile: object       # whose state is shown (may be None for anon)
    #: The series' Full Set / Series Master for the viewer (phase 4), or None when fewer than two editions can
    #: be earned (no set to collect): see `_series_rewards`.
    rewards: Optional[dict] = None

    def switcher_columns(self, most) -> int:
        """Columns for the badge switcher on a screen that fits `most` to a row: the fewest rows, filled evenly
        (six badges at five a row are 3 + 3, not 5 + 1)."""
        count = len(self.groups)
        return ceil(count / ceil(count / most)) if count else 1

    @property
    def has_curated(self) -> bool:
        return any(g.group_badge.is_curated for g in self.groups)

    @property
    def switcher_columns_tablet(self) -> int:
        return self.switcher_columns(3)     # 768 to 1279px

    @property
    def switcher_columns_desktop(self) -> int:
        return self.switcher_columns(5)

    @property
    def comparison(self) -> dict:
        """Every stage some live badge has and what it is to each badge, for "How do these badges differ?":
        `{'rows': [{'name', 'icon_url', 'cells': [{'group', 'kind', 'done'}]}], 'kinds', 'any_done'}` (the last two
        are what its key has to explain), rows in stage order, one cell per badge in the switcher's order, and
        `badges`: the column heads, each medallion in full colour whatever the viewer holds (it names a column here,
        and a visitor's would all be the same dark mount). `kind` is 'required', 'bonus' (toward
        Mastery only), 'retired' (no longer obtainable there) or None (not in that badge). Read off the journeys
        already built, so it can never disagree with the stages listed under each badge. No queries."""
        rows, kinds, any_done = {}, set(), False
        for column, g in enumerate(self.groups):
            for kind, stages in (('required', g.stages), ('bonus', g.bonus_stages), ('retired', g.retired_stages)):
                for s in stages:
                    row = rows.setdefault(s['stage'].id, {
                        'number': s['stage'].stage_number, 'name': s['name'], 'icon_url': None,
                        'cells': [{'group': other, 'kind': None, 'done': False} for other in self.groups],
                    })
                    row['icon_url'] = row['icon_url'] or s['icon_url']
                    done = s['completion_state'] == 'complete'
                    row['cells'][column].update(kind=kind, done=done)
                    kinds.add(kind)
                    any_done = any_done or (done and kind == 'required')
        badges = [{'label': g.group_badge.label,
                   'frame': {**g.frame, 'state': 'earned', 'is_holographic': False, 'is_mastered': False}}
                  for g in self.groups]
        return {'badges': badges, 'rows': sorted(rows.values(), key=lambda r: r['number']),
                'kinds': kinds, 'any_done': any_done}


def _contract_map(concept_ids) -> dict:
    """{concept_id: contract dict} for the game cards' contract band (name / slug / XP / jobs + family-blended
    band colours). Mirrors the old view's _game_contract. Concepts with no live contract are absent."""
    from trophies.services.contract_service import contract_by_concept_map, CONTRACT_XP_TOTAL
    out = {}
    for cid, contract in contract_by_concept_map(set(concept_ids), live_only=True).items():
        jobs = list(contract.jobs.all())
        disc = list(dict.fromkeys(j.discipline for j in jobs if j.discipline))
        band_bg, accent = '', ''
        if disc:
            stops = [f'color-mix(in oklab, var(--disc-{d}) 15%, var(--pp-bg-1))' for d in disc]
            if len(stops) == 1:
                stops *= 2   # a gradient needs >=2 stops; repeat -> a clean solid
            band_bg = f'linear-gradient(105deg, {", ".join(stops)})'
            accent = f'var(--disc-{disc[0]})'
        out[cid] = {
            'name': contract.name, 'slug': contract.slug,
            'xp': contract.xp_total_override or CONTRACT_XP_TOTAL,
            'jobs': jobs, 'band_bg': band_bg, 'accent': accent,
        }
    return out


def _group_stats(journey, ratings_map) -> dict:
    """Facts for THIS group's badge: how many games it puts on screen and their community difficulty/hours.

    Derived from the JOURNEY rather than re-walking the catalogue with a platform filter, so the headline
    numbers describe the cards a reader can actually see. The two came apart when the ladder stopped
    filtering by platform: "4 games" sat above a ladder showing 7, and the difficulty average described a
    different set than the one on screen.

    A trophy-group card is a game of its own here, rated by its own group's ratings: the list it ships in
    is a different game (a whole collection), so its averages would describe the wrong thing.
    """
    ratings = {}   # one entry per game on screen -> its community averages
    for s in journey:
        for e in (s['obtainable_games'] + s['delisted_games']):
            if e['group']:
                ratings[('group', e['group'].id)] = e['ratings']
            elif e['game'].concept_id:
                ratings[e['game'].concept_id] = ratings_map.get(e['game'].concept_id)
        for bundle in s['bundles']:
            for member in bundle['members']:
                ratings[member['concept'].id] = ratings_map.get(member['concept'].id)

    diffs, hours = [], []
    for avg in ratings.values():
        if avg:
            if avg.get('avg_difficulty'):
                diffs.append(avg['avg_difficulty'])
            if avg.get('avg_hours'):
                hours.append(avg['avg_hours'])

    return {
        'games_count': len(ratings),
        'avg_difficulty': round(sum(diffs) / len(diffs), 1) if diffs else None,
        'avg_hours': round(sum(hours) / len(hours), 1) if hours else None,
        # `xp_on_offer` moved to `_group_view`: it is priced off the IN-SCOPE stage count, which is exactly
        # what the journey produces (required + retired), and pricing it off `gating_count` under-reported
        # every badge holding a stage that stopped gating -- XP pays for those, the offer did not say so.
    }


_STATE_ORDER = {'none': 0, 'in_progress': 1, 'earned': 2, 'holo': 3}
# GroupView.state -> the medallion component's state vocabulary (it has no 'holo'/'none').
_MED_STATE = {'holo': 'earned', 'earned': 'earned', 'in_progress': 'in_progress', 'none': 'unearned'}


def group_medallion_layers(gb) -> tuple:
    """(tier, art_layers, is_avatar) for a group badge's medallion -- the backing metal + the composed layers
    with a backdrop-plate fallback (without a plate the subject's white rim-light traces the bare art), plus
    whether the subject is a user's avatar (a square/4:3 PSN image -> the template circle-masks + shrinks it).
    Shared by the detail hero frame and the batched list-card frames, so they compose identically."""
    art = gb.art_layers()
    pg = gb.platform_group
    tier = pg.backing_key or _GROUP_BACKING.get(pg.key, 'gold')   # data-tier drives the medallion coloring
    backdrop = art['backdrop']
    if not backdrop and tier in TIER_BACKDROP:
        backdrop = _backdrop_url(TIER_BACKDROP[tier])
    return tier, [url for url in (backdrop, art['main']) if url], art['is_avatar']


def _backdrop_url(n):
    """The tier backdrop plate, or None if it cannot be resolved. See util_modules.assets."""
    return safe_static(f"images/badges/backdrops/{n}_backdrop.png")


def _medallion_frame(gv: GroupView, series, target_profile) -> dict:
    """Map a GroupView onto the frame dict components/badge_medallion.html reads (reused unchanged, so the
    Collection/Case pages that still pass legacy frames keep working)."""
    tier, layers, is_avatar = group_medallion_layers(gv.group_badge)
    owner = None
    if target_profile and gv.state in ('earned', 'holo'):
        owner = target_profile.display_psn_username or target_profile.psn_username
    return {
        'tier': tier,
        'state': _MED_STATE[gv.state],
        'art_layers': layers,
        'is_avatar': is_avatar,
        'is_holographic': gv.is_holo,
        'is_mastered': gv.mastered_at is not None,
        'series_name': series.name,
        'franchise': series.franchise.name if series.franchise_id else None,
        'collection': series.collection.name if series.collection_id else None,
        'developer': series.developer.name if series.developer_id else None,
        'stages_total': gv.gating_count,
        'stages_done': gv.stages_cleared,
        'progress_pct': gv.progress_pct,
        'segments': [i < gv.stages_cleared for i in range(gv.gating_count)],
        'engraving_rank': gv.earners_rank,   # live earners position (was a permanent stamp in the legacy frame)
        'owner_name': owner,
        'badge_id': gv.group_badge.id,
        # The upload itself for the page's og:image: medallions draw the 512px copy (SW-06), a link preview
        # wants the original.
        'art_full': gv.art.get('main_full'),
    }


def _game_entry(game, profile_games, ratings_map, contract_map, excused) -> dict:
    """A game card's data bundle: the game + the viewer's ProfileGame + community ratings + guide flag + its
    home contract. Shared by the stage grid and bundle members.

    `excused_count` / `excused_done`: the list's unobtainable trophies (`excused_trophies`), and whether the
    viewer has earned every other one. A list finished that way counts as finished for badges, so its card
    reads done at PSN's own % and says how many trophies were excused."""
    return {
        'game': game, 'pgame': profile_games.get(game.id),
        'ratings': ratings_map.get(game.concept_id),
        'has_guide': bool(game.concept and game.concept.guide_slug),
        'contract': contract_map.get(game.concept_id),
        'group': None, 'obtainable': unit_obtainable(game, excused),
        'excused_count': excused.excused_count(game.id), 'excused_done': excused.full(game.id)[0],
        'plat_excused': excused.plat_excused(game.id),
    }


@dataclass(frozen=True)
class ExcusedNote:
    """One banner sentence for a list with excused trophies: "In <list> (<platforms>), <what> can no longer be
    earned, so <it isn't / they aren't> needed here." `group` names a trophy-group member's group; `plat` adds that
    the platinum is not needed either. Hashable, so several versions saying the same thing say it once."""
    list_name: str
    platforms: str
    what: str
    count: int
    plat: bool = False
    group: Optional[str] = None


def _trophies(n) -> str:
    return f'{n} troph{"y" if n == 1 else "ies"}'


def _excused_note(e, excused) -> ExcusedNote:
    """Where a card's excused trophies are, in words (owner, 2026-10-25): base game, DLC or both, and whether the
    platinum went with them. A trophy-group card names its group instead, since it counts only that group."""
    game = e['game']
    platforms = ' / '.join(game.title_platform or [])
    if e['group']:
        return ExcusedNote(game.title_name, platforms, _trophies(e['excused_count']), e['excused_count'],
                           group=e['group_name'])
    base, dlc, plat = excused.split(game.id)
    if base and dlc:
        what = f'{base} base-game and {dlc} DLC trophies'     # two or more in all, so always plural
    elif base:
        what = _trophies(base).replace(' ', ' base-game ', 1)
    elif dlc:
        what = _trophies(dlc).replace(' ', ' DLC ', 1)
    else:
        return ExcusedNote(game.title_name, platforms, 'the platinum', 1)
    return ExcusedNote(game.title_name, platforms, what, base + dlc, plat=plat)


def _entry_finished(e) -> bool:
    """The card's own bar met: 100% on PSN, or every trophy but the excused ones."""
    return bool(e['pgame'] and e['pgame'].progress == 100) or e['excused_done']


def _group_entry(ctg, game, tg, group_progress, group_ratings, excused) -> dict:
    """A trophy-group member's card: one version of the list that carries the group, shown AS the group,
    because the group is the game the stage asks for.

    `pgame` is the viewer's ProfileTrophyGroup row for the group, not the list's ProfileGame: it has the same
    `progress` and `earned_trophies` shape, so the card's bar, % and done state describe the group, and so does
    everything else that reads an entry's progress (the delisted rows, the stage's partial state). The ratings
    are the group's own. No guide flag or contract band: both belong to the whole list, and finishing the list
    is not what this stage asks for.

    `group_name`: the CTG's display name, except for a list's MAIN ('default') group, whose CTG name is always
    "Base Game" (ConceptTrophyGroupService); there PSN's own group name, else the list's, names the game. It is
    tagged "(Base Game)" or "(DLC)" (owner, 2026-10-25): PSN usually names the main group after the list, so
    untagged, "only the trophies in X" read as the whole list."""
    if ctg.trophy_group_id == 'default':
        name = f'{tg.trophy_group_name or game.title_name} (Base Game)'
    else:
        name = f'{ctg.display_name} (DLC)'
    return {
        'game': game, 'pgame': group_progress.get(tg.id), 'ratings': group_ratings.get(ctg.id),
        'has_guide': False, 'contract': None, 'group': ctg, 'group_name': name,
        'obtainable': unit_obtainable(game, excused, tg.trophy_group_id),
        'excused_count': excused.excused_count(game.id, tg.trophy_group_id),
        'excused_done': excused.group(game.id, tg.trophy_group_id)[0],
    }


def _stage_bundles(st, games_map, profile_games, ratings_map, contract_map, excused) -> list:
    """Episodic bundles on a stage: a grouped set of concepts that TOGETHER satisfy the stage. Each member is a
    concept + ALL of its games; member 'done' = a whole-game 100% on any of them.

    Deliberately NOT filtered to this group's platforms (owner's call, 2026-09). Satisfaction is
    cross-platform now, so hiding the other versions produced the worst of both worlds: a bundle could be
    satisfied by lists the page refused to show, leaving a ticked bundle whose visible members all read
    unfinished. Showing every version is the honest picture; each card carries its own platform chips.

    Takes no `platforms`: nothing in here is platform-scoped any more. The GATING decision is the engine's
    (`catalog_stage_units` + `engine_gates`), not this function's.
    """
    bundles = []
    for b in st.concept_bundles.all():
        members, completed = [], 0
        for concept in b.concepts.all():
            entries = [
                _game_entry(games_map[cg.id], profile_games, ratings_map, contract_map, excused)
                for cg in concept.games.all()
                if cg.id in games_map
            ]
            if not entries:
                continue
            done = any(_entry_finished(e) for e in entries)
            completed += 1 if done else 0
            members.append({'concept': concept, 'games': entries, 'done': done})
        if members:
            bundles.append({
                'label': b.label or 'Bundle', 'members': members,
                'completed_members': completed, 'total_members': len(members),
                'is_satisfied': completed == len(members),
            })
    return bundles


def _version_date(game):
    """A version's OWN release date for the stage-icon pick: its trusted IGDB first PlayStation release
    (a PS4 remaster's 2015, not the 2001 original's), else the concept's PSN date. None when neither is known."""
    match = getattr(game.concept, 'igdb_match', None)
    igdb_date = match.igdb_first_release_date if match is not None and match.is_trusted else None
    return igdb_date or game.concept.release_date


def _stage_icon_url(obtainable, delisted, bundles, group_input) -> Optional[str]:
    """The stage's icon, picked from its versions in this order (owner's call):

    1. REAL cover art (`has_cover_art`) only. The icon is a picture of the game, so a delisted version's real
       cover beats the generic PlayStation title icon. With no real art anywhere the stage gets NO icon, as
       the stored icon it replaced never showed the placeholder (which would also crop badly in the square).
    2. Still obtainable on this edition, by the SAME rule as the stage's own grid (`_display_playable`),
       bundle members included, so a delisted episode cannot outrank a live game where delisted titles are
       excluded.
    3. Most recently released (`_version_date`), undated last, ties to the highest game id so the pick is
       stable.

    Derived at render time instead of stored: every game here is already loaded for the stage's cards, so
    this costs no queries, and the icon can never drift from the stage's games the way a stored copy did
    (it was set from whichever concept happened to come first, and re-derived on every edit).

    A trophy-group card is never a candidate: its list's cover is a different game (the whole collection).
    A stage held only by groups shows the first group's own icon instead.
    """
    versions = ([(e['game'], True) for e in obtainable if not e['group']]
                + [(e['game'], False) for e in delisted if not e['group']])
    for bundle in bundles:
        for member in bundle['members']:
            for e in member['games']:
                versions.append((e['game'], _display_playable(e, group_input)))

    with_art = [(game, playable) for game, playable in versions if game.has_cover_art]
    if not with_art:
        return next((e['group'].icon_url for e in obtainable + delisted if e['group'] and e['group'].icon_url),
                    None)

    def rank(version):
        game, playable = version
        date = _version_date(game)
        return (playable, date.timestamp() if date else float('-inf'), game.id)

    return max(with_art, key=rank)[0].display_image_url or None


def _stage_name(stage, obtainable, delisted, bundles) -> str:
    """The stage's title or, with none authored, the first thing it holds."""
    if stage.title:
        return stage.title
    for e in obtainable + delisted:
        return e['group_name'] if e['group'] else e['game'].title_name
    return bundles[0]['label'] if bundles else 'Untitled stage'


def _display_playable(entry, group_input) -> bool:
    """Does this game go in the stage's main grid, or in the collapsed "unobtainable / delisted" list?

    A DISPLAY question, not the gating one. The delisted policy belongs to an EDITION, so it is applied
    only to games on that edition's platforms: a PS3 list that is alive on PS3 must not be filed under
    "unobtainable" on the Ultra HD page just because Ultra HD excludes delisted titles. Doing that put the
    game that satisfied a stage cross-platform inside a collapsed <details> while the grid above it showed
    only untouched cards -- the exact "ticked stage, nothing done" "bug this change set out to fix, one
    bucket deeper.

    Obtainable is the ENTRY's (`unit_obtainable`), not the list's flag alone: a version whose bar has every
    trophy excused cannot be finished, so it files with the unobtainable ones, as the engine gates it.
    """
    game = entry['game']
    if not entry['obtainable']:
        return False
    return not (game.is_delisted and delisting_blocks(frozenset(game.title_platform or []), group_input))


def _stage_concept_ids(st) -> set:
    """Every concept on a stage: direct, inside a bundle, or the list holding a trophy-group member. Reads the
    catalogue's prefetch: no queries."""
    ids = {c.id for c in st.concepts.all()}
    for b in st.concept_bundles.all():
        ids.update(c.id for c in b.concepts.all())
    ids.update(ctg.concept_id for ctg in st.trophy_groups.all())
    return ids


@dataclass(frozen=True)
class _Studio:
    """A stage's filing studio. `key` orders the sections (`studio_sort_key`); `company` is None for
    OTHER_STUDIOS_LABEL. Equality is by key and name, so it groups and counts like the studio it names."""
    key: tuple
    name: str
    company: Optional[Company] = field(default=None, compare=False)


def _stage_studios(series, stages) -> dict:
    """{stage id: _Studio} for a developer badge, `{}` for every other badge.

    Each stage is filed as ONE unit, by `concepts_filing_studio` over all of its games: the same rule
    `generate_badge_stages` orders by, so a freshly generated badge's sections come out in its stage order
    (stages added later with `--append` go after the last one, and the page moves them into their studio).
    Stages no family studio developed file under OTHER_STUDIOS_LABEL, last.

    Queries: the family walk and the filing map (each with one per rename hop of the developer, the walk
    also one per tree level), the credits for the stages' own concepts only, and, when a studio other than
    the developer files a stage, one for those studios' rows (name, slug, logo). Bounded by the badge, never
    by the family's catalogue.
    """
    if not stages or not is_developer_badge(series):
        return {}
    developer = series.developer
    concepts_by_stage = {st.id: _stage_concept_ids(st) for st in stages}
    family_ids = developer_family_ids(developer)
    filing_map = studio_filing_map(developer, family_ids)
    credits = family_developer_credits(family_ids, set().union(*concepts_by_stage.values()))
    filed = {
        stage_id: concepts_filing_studio(concept_ids, credits, filing_map, developer)
        for stage_id, concept_ids in concepts_by_stage.items()
    }
    other_ids = {studio[0] for studio in filed.values() if studio} - {developer.id}
    companies = Company.objects.only('id', 'name', 'slug', 'logo_image_id').in_bulk(other_ids) if other_ids else {}
    companies[developer.id] = developer
    other = _Studio(studio_sort_key(None, developer), OTHER_STUDIOS_LABEL)
    return {
        stage_id: _Studio(studio_sort_key(studio, developer), studio[1], companies.get(studio[0])) if studio else other
        for stage_id, studio in filed.items()
    }


def _company_url(company) -> Optional[str]:
    """A studio's company page, or None. Company slugs are slugified on write now (`IGDBService._company_slug`,
    migration 0343), so this is a backstop: a slug the `<slug:>` converter rejects costs this link, never a
    NoReverseMatch that 500s the badge page."""
    if company is None or not company.slug:
        return None
    try:
        return reverse('company_detail', kwargs={'slug': company.slug})
    except NoReverseMatch:
        return None


def _studio_sections(stages, stage_studios) -> list:
    """Consecutive runs of `stages` (already sorted by studio) as
    `[{'name', 'company', 'url', 'stages', 'cleared'}]`."""
    sections = []
    for studio, run in groupby(stages, key=lambda s: stage_studios[s['stage'].id]):
        run = list(run)
        sections.append({
            'name': studio.name, 'company': studio.company, 'url': _company_url(studio.company), 'stages': run,
            'cleared': sum(1 for s in run if s['completion_state'] == 'complete'),
        })
    return sections


def _group_journey(gb, result, catalog, games_map, profile_games, ratings_map, contract_map,
                   stage_studios, group_progress, group_ratings, excused) -> tuple:
    """The stage spine for THIS group, as `(required, retired, bonus, studio_sections, retired_studio_sections)`.

    IN SCOPE (the stage appears at all) is platform-based: a stage with no game on this group's platforms
    credits this badge nothing and is not shown here. Once in scope, EVERY game in the stage is listed
    regardless of platform (owner's call, 2026-09) -- satisfaction is cross-platform, so hiding the other
    versions left a ticked stage whose visible games were all untouched, which reads as a rendering bug.

    REQUIRED vs RETIRED is the gating question. A retired stage is in scope but no longer gates: its games
    on this group's platforms are unobtainable (or delisted where the group excludes them). It cannot be
    required of anyone any more, but it still PAYS whoever cleared it, so it is shown -- below the required
    ladder, in its own labelled section, and without a stage number, because a number reads as "step N of
    this badge" and these are explicitly not steps.

    BONUS stages (`Stage.is_bonus`) are their own list whatever their gating: they never count toward the
    badge, so a bonus stage whose games went unobtainable is still a bonus, not a retired requirement. Flat
    (never split by studio) and unnumbered, like the retired ones.

    Required stages carry `display_number`: a fresh 1..N over the REQUIRED ladder only, never `stage_number`.
    Authored numbers have gaps (a stage can be retired, renumbered, or authored out of order), and a badge
    that reads "Stage 1, Stage 2, Stage 5" invites the reader to hunt for the missing ones.

    STUDIO SECTIONS (developer badges, `stage_studios` from `_stage_studios`): when this edition's stages
    span 2+ studios, both ladders are reordered by studio (authored order kept within each), so the numbers
    run 1..N continuously ACROSS the sections and "Up next" follows the order on screen. The 2+ test counts
    retired stages too, so a studio whose only stages are retired is still named. The retired ladder keeps its
    one fenced section; it is labelled by studio inside it, not split into a fence per studio.
    """
    stage_results = {sr.stage_number: sr for sr in (result.stages + result.bonus_stages if result else [])}
    group_input = badge_group_input(gb, catalog)

    required, retired, bonus = [], [], []
    for st in sorted(badge_stages(gb, catalog), key=lambda s: s.stage_number):
        # SCOPE and GATING come from the engine's own predicates over the engine's own units, so the page
        # and the evaluation can never disagree -- including on bundles, whose synthetic platforms are the
        # INTERSECTION of their members' (a bundle needs every member, so it is completable only where all
        # of them run).
        # The exact units the ENGINE evaluates (`catalog_stage_units`), so "in scope / does it gate" is the
        # engine's own predicates, never a re-derivation. An anonymous visitor gets no evaluation, and the first
        # attempt at filling that gap was a hand-written mirror of `_gates` + `_qualifies` + `_bundle_state`
        # that drifted on three bundle shapes. Two implementations of one rule is the bug. No queries.
        units = catalog_stage_units(st, catalog)
        qualifying = [u for u in units if engine_qualifies(u, group_input)]
        if not qualifying:
            continue                          # nothing on this group's platforms -> credits it nothing
        gates = any(engine_gates(u, group_input) for u in qualifying)

        obtainable, delisted = [], []
        for c in st.concepts.all():
            for cg in c.games.all():
                game = games_map.get(cg.id)
                if not game:
                    continue
                entry = _game_entry(game, profile_games, ratings_map, contract_map, excused)
                bucket = obtainable if _display_playable(entry, group_input) else delisted
                bucket.append(entry)
        # A trophy-group member is filed like any other version of the stage: by its list's own status.
        for ctg, cg, tg in group_members(st):
            game = games_map.get(cg.id)
            if not game:
                continue
            entry = _group_entry(ctg, game, tg, group_progress, group_ratings, excused)
            bucket = obtainable if _display_playable(entry, group_input) else delisted
            bucket.append(entry)
        bundles = _stage_bundles(st, games_map, profile_games, ratings_map, contract_map, excused)
        group_games = [e for e in obtainable if e['group']]
        excused_games = [e for e in obtainable if not e['group'] and e['excused_count']]
        sr = stage_results.get(st.stage_number)
        any_progress = any(e['pgame'] and e['pgame'].progress for e in (obtainable + delisted))
        state = 'complete' if (sr and sr.base_satisfied) else ('partial' if any_progress else 'todo')
        entry = {
            'stage': st, 'name': _stage_name(st, obtainable, delisted, bundles),
            'obtainable_games': obtainable, 'delisted_games': delisted,
            'bundles': bundles,
            # DISPLAY split of `obtainable_games` (which every count above and below still reads whole): the full
            # lists keep the stage's grid; lists with excused trophies, then trophy groups, each get their own row
            # under it with a banner, so neither sits in a row of full lists looking like one (owner, 2026-10-25).
            'list_games': [e for e in obtainable if not e['group'] and not e['excused_count']],
            'excused_games': excused_games,
            'excused_notes': list(dict.fromkeys(_excused_note(e, excused) for e in excused_games)),
            'group_games': group_games,
            'group_excused_notes': list(dict.fromkeys(
                _excused_note(e, excused) for e in group_games if e['excused_count']
            )),
            # The row's banner: one plain sentence per group, scoped to its LIST, so groups from two different
            # lists each say which list they come from. Several versions of one list carry the same group, so
            # it is said once.
            'group_notes': list(dict.fromkeys((e['group_name'], e['game'].title_name) for e in group_games)),
            'icon_url': _stage_icon_url(obtainable, delisted, bundles, group_input),
            'completion_state': state, 'is_next': False,
            'display_number': None,
            # Counted HERE, not in the template. `{{ a|length|add:b|length }}` is not valid Django -- a
            # filter argument cannot itself be filtered -- and it silently evaluated to 0, so every stage
            # header on the page read "0 games". Template arithmetic that fails quietly is exactly the kind
            # this belongs out of.
            'games_shown': len(obtainable) + len(delisted),
            # A stage held only by trophy groups says so on its collapsed header too, not just once opened.
            'only_groups': bool(obtainable + delisted) and all(e['group'] for e in obtainable + delisted),
            # The stage's HOLO bar: a game in it at 100% including DLC, which is a real reward (it is what
            # makes the badge holographic) and was invisible here -- a platted stage and a 100%'d one
            # rendered identically, so the page asked for something it never acknowledged.
            # `completion_state` deliberately stays three-valued: base completion is what earns the badge,
            # and everything downstream keying on 'complete' should keep meaning exactly that.
            'is_mastered': bool(sr and sr.holo_satisfied),
        }
        (bonus if st.is_bonus else required if gates else retired).append(entry)

    studio_sections = retired_studio_sections = None
    if stage_studios and len({stage_studios[s['stage'].id] for s in required + retired}) >= 2:
        # sort() is stable, so each studio keeps the authored (stage_number) order the loop built.
        required.sort(key=lambda s: stage_studios[s['stage'].id].key)
        retired.sort(key=lambda s: stage_studios[s['stage'].id].key)
        studio_sections = _studio_sections(required, stage_studios) or None
        retired_studio_sections = _studio_sections(retired, stage_studios) or None

    for i, s in enumerate(required, start=1):
        s['display_number'] = i
    out = required

    # "Up next" is a suggestion grounded in the viewer's OWN progress, so only mark it when a profile is on
    # display (result present). Anon has no known progress -> no up-next (every stage would falsely be "next").
    if result:
        for s in out:                         # mark the first unfinished REQUIRED stage as "up next"
            if s['completion_state'] != 'complete':
                s['is_next'] = True
                break
    return required, retired, bonus, studio_sections, retired_studio_sections


def _entry_platted(e) -> bool:
    """Has the viewer platted this card? A trophy-group card's `pgame` is a ProfileTrophyGroup, which has no
    `has_plat`: it is platted when the group itself holds an earned platinum."""
    if not e['pgame']:
        return False
    if e['group']:
        return bool((e['pgame'].earned_trophies or {}).get('platinum'))
    return e['pgame'].has_plat


def _group_user_stats(profile_games, journey, ladder, target_profile) -> Optional[dict]:
    """The viewer's My Stats for THIS group's badge: trophy haul, play time, games platted / 100%'d, the
    stage-progress split (platted vs 100%'d), and the first-played / last-trophy span. Everything is read from
    DENORMALIZED ProfileGame fields over the games the JOURNEY lists (a bounded set -- so this is whale-safe,
    NOT a scan of the viewer's whole library). Returns None ONLY for anon (no profile on display); a signed-in viewer
    who owns none of this badge's games gets an all-zeros dict, so the My Stats panel always renders.

    `journey` is every stage on screen (the games, haul and play time); `ladder` is the REQUIRED stages alone,
    which the stage split counts, because the panel prints it as "N of {gating_count}". Counting the bonus
    and retired stages there read "2 of 1" for a hunter with one counting stage and a bonus platted."""
    if target_profile is None:
        return None
    # Over the games the JOURNEY shows, not a platform-filtered re-derivation. Those came apart when
    # satisfaction went cross-platform: a hunter who cleared every stage on PS3 held a mastered Ultra HD
    # badge whose My Stats panel read "0 of 2 platted, 0 games played, 0 trophies, 0 hours" -- the hero and
    # the panel one tap apart, describing the same badge, disagreeing completely. Reading the journey also
    # means the two can no longer drift: whatever is listed is what is counted.
    #
    # A trophy-group card counts its GROUP (its ProfileTrophyGroup row), never its list: the list is a whole
    # collection, and counting its haul would credit this badge with every other game in it. The group is a
    # game of its own in the game counts, as on the cards and in the hero's "N games". Its TROPHIES are
    # skipped only when its list is also on screen as a whole list, which already counted them.
    game_ids, group_rows = set(), {}
    for s in journey:
        for e in (s['obtainable_games'] + s['delisted_games']):
            if e['group']:
                group_rows[(e['group'].id, e['game'].id)] = e['pgame']
            else:
                game_ids.add(e['game'].id)
        for bundle in s['bundles']:
            for member in bundle['members']:
                for e in member['games']:
                    game_ids.add(e['game'].id)

    pgs = [profile_games[gid] for gid in game_ids if gid in profile_games]
    haul = {'bronze': 0, 'silver': 0, 'gold': 0, 'platinum': 0}
    trophies_total = games_platted = games_hundred = 0
    playtime = first_played = last_trophy = None
    for pg in pgs:
        et = pg.earned_trophies or {}
        for k in haul:
            haul[k] += et.get(k, 0)
        trophies_total += pg.earned_trophies_count
        if pg.has_plat:
            games_platted += 1
        if pg.progress == 100:
            games_hundred += 1
        if pg.play_duration:
            playtime = pg.play_duration if playtime is None else playtime + pg.play_duration
        if pg.first_played_date_time and (first_played is None or pg.first_played_date_time < first_played):
            first_played = pg.first_played_date_time
        if pg.most_recent_trophy_date and (last_trophy is None or pg.most_recent_trophy_date > last_trophy):
            last_trophy = pg.most_recent_trophy_date
    # Play time stays the lists' own: PSN reports it per list, so a group's share of it is unknowable.
    played_groups = [(key, ptg) for key, ptg in group_rows.items() if ptg is not None]
    for (_, game_id), ptg in played_groups:
        et = ptg.earned_trophies or {}
        if game_id not in game_ids:
            for k in haul:
                haul[k] += et.get(k, 0)
            trophies_total += sum(et.get(k, 0) for k in haul)
        if et.get('platinum'):
            games_platted += 1
        if ptg.progress == 100:
            games_hundred += 1
        if ptg.first_trophy_at and (first_played is None or ptg.first_trophy_at < first_played):
            first_played = ptg.first_trophy_at
        if ptg.last_trophy_at and (last_trophy is None or ptg.last_trophy_at > last_trophy):
            last_trophy = ptg.last_trophy_at

    # Stage split: a stage counts as platted / 100%'d when ANY of its games clears that bar.
    #
    # BUNDLES COUNT TOO. This walked only the loose games, so a stage whose qualifier is a
    # ConceptBundle -- an episodic set, where the stage is satisfied only by finishing EVERY member --
    # could never be reported here at all. A hunter who had done exactly that read "0 of 3 platted" on
    # a badge the hero said they had finished, which is the same hero-vs-panel contradiction the
    # journey rewrite fixed one level up.
    #
    # A bundle is one STAGE qualifier, so it contributes at most one stage either way: platted when
    # every member has a platted game, 100%'d when every member has one at 100% -- the same "every
    # member" rule `_bundle_state` applies for satisfaction, rather than a looser "any member".
    #
    # A trophy group's row says "platted" only when the group holds an earned platinum, as a whole list
    # without one is never "platted" here either: these numbers count what they say, while the engine's
    # `group_state` (100% clears the stage) is what earns the badge.
    stages_platted = stages_hundred = 0
    for s in ladder:
        entries = s['obtainable_games'] + s['delisted_games']
        platted = any(_entry_platted(e) for e in entries)
        hundred = any(e['pgame'] and e['pgame'].progress == 100 for e in entries)
        for bundle in s['bundles']:
            members = bundle['members']
            if members and all(
                    any(e['pgame'] and e['pgame'].has_plat for e in m['games']) for m in members):
                platted = True
            if members and all(
                    any(e['pgame'] and e['pgame'].progress == 100 for e in m['games'])
                    for m in members):
                hundred = True
        stages_platted += 1 if platted else 0
        stages_hundred += 1 if hundred else 0

    return {
        'haul': haul, 'trophies_total': trophies_total,
        'games_total': len(game_ids) + len(group_rows), 'games_played': len(pgs) + len(played_groups),
        'games_platted': games_platted, 'games_hundred': games_hundred,
        'playtime_hours': round(playtime.total_seconds() / 3600) if playtime else 0,
        'first_played': first_played, 'last_trophy': last_trophy,
        'stages_platted': stages_platted, 'stages_hundred': stages_hundred,
    }


def _group_view(gb, result, hold, target_profile, series, catalog, games_map, profile_games,
                ratings_map, contract_map, participants, stage_studios, group_progress,
                group_ratings, excused) -> GroupView:
    is_holo = bool(hold and hold.is_holo)
    # `gb.required_stages` straight, with NO `or stage_count`. That fallback treated a correctly-computed
    # ZERO as "not computed yet" and substituted the full stage count, so an unearnable badge advertised a
    # complete chase to anonymous visitors while a signed-in viewer on the same page saw the real 0. The
    # column is a maintained denorm now (recompute_required_stages), so it is the answer, including when it
    # is zero.
    journey, retired, bonus, studio_sections, retired_studio_sections = _group_journey(
        gb, result, catalog, games_map, profile_games, ratings_map, contract_map, stage_studios, group_progress,
        group_ratings, excused,
    )
    # ANON reads the LADDER, not the `required_stages` denorm. That column is written only by
    # `evaluate_badges`, so a freshly-authored badge sits at its `default=0` until the nightly -- and with
    # the falsy-zero fallback gone, anon was being shown "This badge can no longer be earned. Every game it
    # asks for has become unobtainable" directly above two numbered, fully obtainable stages. Not merely
    # stale: an affirmative false claim, to every visitor and every crawler, after every authoring session.
    # `len(journey)` is the same number the engine gives a signed-in viewer, computed from the same units.
    gating = result.gating_count if result else len(journey)
    cleared = result.base_satisfied_count if result else 0
    holo_cnt = result.holo_satisfied_count if result else 0
    # Per-edition state via the shared helper (badge_xp.edition_display_state), so this LIVE view and the
    # Collection wall (which reads the materialized standing) can't derive different states from the same
    # numbers. Holo is layered on here (detail-only 'holo'/'none' vocabulary; the wall renders holo off
    # is_holographic), and progress_pct comes from the same helper.
    base_state, progress_pct = edition_display_state(bool(hold), cleared, gating)
    state = ('holo' if is_holo else 'earned') if hold else ('in_progress' if base_state == 'in_progress' else 'none')
    # A live earners position only exists while the viewer currently holds the badge.
    rank = lb.earners_rank(target_profile.id, gb.id) if (hold and target_profile) else None
    # Over the JOURNEY, so the headline figures describe the games actually on screen. Re-deriving a
    # platform-filtered set here left "4 games" and a difficulty average sitting above a ladder showing 7
    # cards -- the same hero-vs-panel disagreement this change fixed for My Stats, one tile to the left.
    stats = _group_stats(journey + retired + bonus, ratings_map)
    # Priced off every IN-SCOPE stage, and zero when nothing gates. "On offer" is what the badge is WORTH,
    # not what this viewer can still reach: a retired stage is counted, because a hunter who cleared it
    # while it was alive was paid for it. Deliberately more than `gating_count * XP_PER_STAGE`, which
    # under-reported, and deliberately NOT a promise that every point is still obtainable today. Bonus stages
    # pay nothing, so they are not priced, and neither are a curated badge's stages (badge_xp): only its bonus.
    per_stage = stage_points(gb.is_curated)
    xp_on_offer = 0 if gating == 0 else (len(journey) + len(retired)) * per_stage + XP_BADGE_COMPLETION_BONUS
    # Rarity is derived LIVE from the maintained earned_count over the whole COMMUNITY -- no stored
    # fields, no cron (the gb.rarity_* columns are dead scaffolding). Note this is NOT `participants`:
    # that is the series' pursuer base, which still drives series_size / the series rank's "of N".
    # See badge_rarity.
    rarity_pct, rarity_class = group_rarity(gb.earned_count, community_size())
    gv = GroupView(
        group_badge=gb, platform_group=gb.platform_group, art=gb.art_layers(),
        state=state, is_holo=is_holo, earned_at=(hold.earned_at if hold else None),
        earners_rank=rank, earned_count=gb.earned_count,
        rarity_pct=rarity_pct, rarity_class=rarity_class,
        stages_cleared=cleared, gating_count=gating, holo_satisfied_count=holo_cnt,
        progress_pct=progress_pct,
        segments=[i < cleared for i in range(gating)],
        games_count=stats['games_count'], avg_difficulty=stats['avg_difficulty'],
        avg_hours=stats['avg_hours'], xp_on_offer=xp_on_offer,
        points_per_stage=per_stage, points_for_badge=XP_BADGE_COMPLETION_BONUS,
        stages=journey,
        retired_stages=retired,
        bonus_stages=bonus,
        studio_sections=studio_sections,
        retired_studio_sections=retired_studio_sections,
        is_unearnable=(gating == 0),
        # BOTH ladders: a retired stage's games are shown on the page and its clear paid XP, so leaving
        # them out would reproduce the same "panel disagrees with the page" bug one level down.
        user_stats=_group_user_stats(profile_games, journey + retired + bonus, journey, target_profile),
        frame={},
        mastered_at=(hold.mastered_at if hold else None),
        mastery_done=result.mastery_done if result else 0,
        mastery_total=result.mastery_total if result else 0,
        mastery_offered=bool(result and result.mastery_offered),
    )
    gv.frame = _medallion_frame(gv, series, target_profile)
    return gv


def get_badge_detail(series, target_profile, *, studio_sections=False, with_rewards=False) -> BadgeDetail:
    """Build the detail context for `series` (a BadgeSeries) as seen by `target_profile` (or None for anon).

    `studio_sections`: split a developer badge's ladders by studio (see `_group_journey`). Only the badge
    page renders them, so the medallion peek and the collection modal leave it off and skip the family walk.
    `with_rewards`: each edition's current masters (count + the first few) and the series' Full Set / Series
    Master, for the badge page alone: the peeks show neither.
    """
    group_badges = list(
        series.group_badges.filter(is_live=True)
        .select_related('series', 'series__artwork_source', 'platform_group').order_by('platform_group__sort_order', 'id')
    )

    # Build the catalog even for anon -- the hero stats + stage journey need it.
    catalog = build_catalog(group_badges) if group_badges else None
    desired, holds = {}, {}
    games_map, profile_games, ratings_map, contract_map, group_progress, group_ratings = {}, {}, {}, {}, {}, {}
    stage_studios = {}
    excused = ExcusedProgress.read(None, {}, [])
    if catalog:
        if studio_sections:
            # Once per series, shared by every edition's panel: filing a stage reads its games, not its edition.
            stage_studios = _stage_studios(series, catalog['stages'])
        # Full game rows (display fields) for the stage-journey cards -- the catalog's games are .only()'d.
        games_map = {
            g.id: g for g in Game.objects.filter(id__in=catalog['game_ids'])
            .select_related('concept', 'concept__igdb_match').defer('concept__igdb_match__raw_response')
        }
        # Community ratings (cached, per concept) + the game's home contract, built once for all cards.
        concepts = {g.concept for g in games_map.values() if g.concept_id}
        ratings_map = {c.id: RatingService.get_cached_community_averages(c) for c in concepts}
        contract_map = _contract_map({c.id for c in concepts})
        # Each trophy-group member's own ratings, once per page (not per card, edition and version).
        group_ratings = {
            ctg.id: RatingService.get_cached_community_averages_for_group(ctg.concept, ctg)
            for st in catalog['stages'] for ctg in st.trophy_groups.all()
        }
        if target_profile:
            profile_games = {
                pg.game_id: pg
                for pg in ProfileGame.objects.filter(profile=target_profile, game_id__in=catalog['game_ids'])
            }
            # Excused trophies, read ONCE and shared with the evaluation below, by the engine's own rule (lists
            # started, short of 100%, with enough earned to finish), so a card reads done exactly when the engine
            # counts it. No query unless a flagged list is in play.
            excused = ExcusedProgress.read(target_profile, catalog['excused'], candidates(catalog['excused'], {
                gid: (pg.progress, pg.earned_trophies_count) for gid, pg in profile_games.items()
            }))
            desired = evaluate_with_catalog(target_profile, catalog, excused=excused)
            holds = {
                u.group_badge_id: u
                for u in UserGroupBadge.objects.filter(profile=target_profile, group_badge__in=group_badges)
            }
            if catalog['group_tg_ids']:
                # Only when a stage has a trophy-group member, so every other badge page pays nothing.
                group_progress = {
                    ptg.trophy_group_id: ptg
                    for ptg in ProfileTrophyGroup.objects.filter(
                        profile=target_profile, trophy_group_id__in=catalog['group_tg_ids'],
                    ).only('trophy_group_id', 'progress', 'earned_trophies', 'first_trophy_at', 'last_trophy_at')
                }
        else:
            # Anonymous: the catalogue's facts only (excused counts, dead bars), no standing to read.
            excused = ExcusedProgress.read(None, catalog['excused'], [])

    # The series' PURSUER base: profiles with points in the series (so "made real progress", not "synced once"). One bounded indexed count, driving
    # series_size and the series rank's "of N". No longer the rarity denominator -- that is the whole
    # community now. Computed always (cheap), including for anon.
    # THE SERVICE, not a hand-rolled count. The modal prints "Series rank #N of M" and this is the M;
    # `series_rank` below is `lb.series_board_rank`, whose population is `is_linked`-gated. A raw count
    # here counted the scraped profiles the board does not seat, so the denominator exceeded the board.
    participants = lb.series_board_count(series.series_slug)

    groups = [_group_view(gb, desired.get(gb.id), holds.get(gb.id), target_profile, series, catalog,
                          games_map, profile_games, ratings_map, contract_map, participants, stage_studios,
                          group_progress, group_ratings, excused)
              for gb in group_badges]
    viewer_state = max((g.state for g in groups), key=lambda s: _STATE_ORDER[s], default='none')
    if with_rewards and groups:
        masters = lb.badge_masters([g.group_badge.id for g in groups])
        for g in groups:
            g.masters_count, g.masters = masters[g.group_badge.id]['count'], masters[g.group_badge.id]['rows']
            g.masters_more = g.masters_count - len(g.masters)

    # Series XP + progress LIVE from this pass (matches the per-group numbers); rank is stored (relative).
    series_xp, series_progress_pct, series_rank = 0, 0, None
    if desired:
        results_by_series = {series.series_slug: [desired[gb.id] for gb in group_badges if gb.id in desired]}
        standing = compute_series_standings(results_by_series).get(series.series_slug)
        if standing:
            series_xp = standing.xp
            series_progress_pct = round(standing.progress_bp / 100)
        if target_profile and series_xp > 0:
            # The BOARD's rank, not an XP-ordered one. This modal prints "Series rank #N of M" where M is
            # the same population `series_board_count` returns, and the Ranks panel one scroll away prints
            # "You are #N" from `series_board_rank` -- so ranking on a different key set put two different
            # numbers, over the same denominator, one click apart. The per-series board is ordered by
            # progress, so that is what "rank in this series" means.
            series_rank = lb.series_board_rank(series.series_slug, target_profile.id)

    return BadgeDetail(
        series=series, groups=groups, has_multiple_groups=len(groups) > 1,
        viewer_state=viewer_state, series_xp=series_xp, series_progress_pct=series_progress_pct,
        series_rank=series_rank, series_size=participants,
        community_max_earned=max((g.earned_count for g in groups), default=0),
        target_profile=target_profile,
        rewards=(_series_rewards(series, group_badges, catalog, desired, holds, target_profile)
                 if catalog and with_rewards else None),
    )


def _finished(hold, result):
    """An edition at its top finish, read off the stored hold: mastered where it offers Mastery, holo where
    it does not (badge_engine's `finished`, which is what Series Master asks of every edition)."""
    return hold.mastered_at is not None if result.mastery_offered else hold.is_holo


def _series_rewards(series, group_badges, catalog, desired, holds, target_profile):
    """The viewer's Full Set and Series Master for this series, or None with fewer than two editions that can be
    earned. What is HELD is read from the stored holds and `SeriesAward`s, exactly as the hero's Earned / Mastered
    line reads its hold, so the page never says "Mastered" above "hold both editions" while the stores and this
    pass disagree (they agree again after the next evaluation). Which editions can be earned and whether a Series
    Master is offered at all are the same for everyone: this pass's results, or catalogue facts for a visitor."""
    static = catalog_results(catalog) if not desired else {}
    # Main editions only, as the engine counts them: a curated badge is no part of either reward.
    results = {gb.id: desired.get(gb.id) or static.get(gb.id) for gb in group_badges if not gb.is_curated}
    earnable = [gid for gid, r in results.items() if r is not None and r.gating_count > 0]
    if len(earnable) < 2:
        return None
    offered = evaluate_series_rewards([r for r in results.values() if r is not None]).master_offered
    awards = dict(SeriesAward.objects.filter(profile=target_profile, series=series).values_list('kind', 'since'))         if target_profile else {}
    return {
        'editions': len(earnable),
        'held': sum(1 for gid in earnable if gid in holds),
        'finished': sum(1 for gid in earnable if gid in holds and _finished(holds[gid], results[gid])),
        'full_set': SeriesAward.KIND_FULL_SET in awards, 'full_set_since': awards.get(SeriesAward.KIND_FULL_SET),
        'master_offered': offered, 'series_master': SeriesAward.KIND_SERIES_MASTER in awards,
        'series_master_since': awards.get(SeriesAward.KIND_SERIES_MASTER),
    }
