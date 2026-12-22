"""Concept anchor service: gate primitives for the IGDB-anchored Concept model.

Provides the building blocks used by the `anchor_concepts` management command
(and the steady-state sync pipeline) to decide whether a Game can auto-join a
canonical-IGDB-id-anchored Concept, or whether the placement needs staff review.

Three primitives:

- `trophy_fingerprint(game)`: a short hash of a Game's trophy metrics. Used to
  detect divergence when comparing trophy lists that IGDB-resolve to the same
  canonical id (e.g., Death Stranding base vs Director's Cut — same family,
  different fingerprints → separate Concepts).

- `compare_trophy_metrics(game_a, game_b)`: detailed comparison of two Games'
  trophy metrics with named flag reasons when divergence is found. Used at
  concept-join time to decide whether the candidate Game's metrics match the
  target Concept's existing Games.

- `identity_cross_check(game, igdb_data, confidence)`: soft-signal checks on an
  IGDB match result itself (title similarity, platform overlap, release-date
  proximity). Returns sub-scores plus a list of flag reasons.

The downstream migration command composes these into a final anchor verdict;
this module deliberately does not encode the orchestration so the same
primitives can be reused by live sync and admin review tooling.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Optional

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from trophies.services.catalogue_locks import GAME, lock, operation
from trophies.services.checked_merge import Plan, apply_plan
from trophies.services.igdb_service import IGDBService
from trophies.util_modules.curated_groups import curated_q
from trophies.util_modules.db_errors import drop_broken_connection, is_transient

logger = logging.getLogger(__name__)


# VR-host platform mapping. IGDB lists VR titles only on PSVR/PSVR2 platforms
# while PSN reports the host hardware (PS4/PS5). Identity cross-check must
# treat overlap symmetrically: an IGDB PSVR match implies PS4 overlap, and an
# IGDB PSVR2 match implies PS5 overlap.
IGDB_PSVR_PLATFORM_ID = 165
IGDB_PSVR2_PLATFORM_ID = 390

# Platform string -> IGDB platform id mapping (PSN-side strings to IGDB ids).
# Mirrors the source-of-truth mapping in `IGDBService.PLAT_TO_IGDB_ID` but kept
# local to avoid a circular dependency surface.
_PSN_PLATFORM_TO_IGDB = {
    'PS1': 7, 'PS2': 8, 'PS3': 9, 'PS4': 48, 'PS5': 167,
    'PSP': 38, 'PSVITA': 46,
    'PSVR': IGDB_PSVR_PLATFORM_ID, 'PSVR2': IGDB_PSVR2_PLATFORM_ID,
}

# Modern-first priority for picking the Game's "representative" platform when
# the title is on multiple. Used by the platform-aware release-date check so
# we compare against IGDB's date for the actual platform PSN is reporting,
# not IGDB's global earliest (which can be a 12-years-prior original release
# on a different platform — Red Dead Revolver PS2 vs. PS4 re-release).
_PLATFORM_PRIORITY = ('PS5', 'PS4', 'PS3', 'PSVITA', 'PSP', 'PS2', 'PS1')

# Reverse map: IGDB id -> its VR-host implication when present.
_VR_TO_HOST = {
    IGDB_PSVR_PLATFORM_ID: 48,    # PSVR implies PS4
    IGDB_PSVR2_PLATFORM_ID: 167,  # PSVR2 implies PS5
}


# Thresholds for the soft-signal checks. Tunable from a single place so we can
# adjust review-queue volume after seeing live data.
TITLE_SIMILARITY_FLAG_THRESHOLD = 0.50
MATCH_CONFIDENCE_FLAG_THRESHOLD = 0.60
RELEASE_DATE_PROXIMITY_FLAG_YEARS = 5


def _psn_group_count(game):
    """The trophy groups PSN gives this list. Curated groups (a staff split, pp001) are left out: they
    describe our correction, not the list, so splitting one version must not make every other version of
    the game look different and send its joins to review."""
    return game.trophy_groups.exclude(curated_q()).count() if game.pk else 0


def trophy_fingerprint(game) -> str:
    """Short stable hash of a Game's trophy metrics.

    Captures the metrics that distinguish whether two trophy lists are the
    same Pursuer-facing game: per-tier counts and trophy group count.

    Two Games with identical trophy structure produce the same fingerprint —
    that's the signal for "these can safely share a Concept." Different
    fingerprints flag the join for review.

    Returns:
        str: 16-char hex digest. Stable across runs (no random salt).
    """
    counts = game.defined_trophies or {}
    parts = [
        int(counts.get('platinum') or 0),
        int(counts.get('gold') or 0),
        int(counts.get('silver') or 0),
        int(counts.get('bronze') or 0),
        int(_psn_group_count(game)),
    ]
    payload = json.dumps(parts, separators=(',', ':')).encode('utf-8')
    return hashlib.sha1(payload).hexdigest()[:16]


def compare_trophy_metrics(game_a, game_b) -> dict:
    """Compare two Games' trophy metrics and report any divergence.

    Used at concept-join time: when a candidate Game wants to join an existing
    Concept anchored at the same canonical IGDB id, compare its metrics against
    one of the Concept's existing Games. Divergence flags the join for review.

    Returns:
        dict with keys:
            - fingerprint_a, fingerprint_b: the two fingerprints
            - matches: bool, True iff fingerprints are equal
            - flag_reasons: list of flag-reason strings (subset of
              ConceptJoinReview.FLAG_REASON_CHOICES) describing divergences;
              empty when matches=True.
            - diff: dict mapping metric name to (a_value, b_value) for any
              metric that differs.
    """
    counts_a = game_a.defined_trophies or {}
    counts_b = game_b.defined_trophies or {}
    groups_a = _psn_group_count(game_a)
    groups_b = _psn_group_count(game_b)

    diff = {}
    flag_reasons = []

    plat_a = int(counts_a.get('platinum') or 0)
    plat_b = int(counts_b.get('platinum') or 0)
    if plat_a != plat_b:
        diff['platinum'] = (plat_a, plat_b)
        flag_reasons.append('platinum_status_diverged')

    total_a = sum(int(counts_a.get(k) or 0) for k in ('platinum', 'gold', 'silver', 'bronze'))
    total_b = sum(int(counts_b.get(k) or 0) for k in ('platinum', 'gold', 'silver', 'bronze'))
    if total_a != total_b:
        diff['total'] = (total_a, total_b)
        if 'platinum_status_diverged' not in flag_reasons:
            flag_reasons.append('trophy_count_mismatch')

    if groups_a != groups_b:
        diff['trophy_groups'] = (groups_a, groups_b)
        flag_reasons.append('trophy_group_count_diff')

    fp_a = trophy_fingerprint(game_a)
    fp_b = trophy_fingerprint(game_b)
    return {
        'fingerprint_a': fp_a,
        'fingerprint_b': fp_b,
        'matches': fp_a == fp_b,
        'flag_reasons': flag_reasons,
        'diff': diff,
    }


def _extract_igdb_platform_ids(igdb_data: dict) -> set:
    """Pull the set of IGDB platform ids from an IGDB game payload, with VR host expansion."""
    result = set()
    for entry in igdb_data.get('platforms', []) or []:
        if isinstance(entry, int):
            pid = entry
        elif isinstance(entry, dict):
            pid = entry.get('id')
        else:
            pid = None
        if not pid:
            continue
        result.add(pid)
        host = _VR_TO_HOST.get(pid)
        if host:
            result.add(host)
    return result


def _psn_platforms_to_igdb(psn_platforms) -> set:
    return {
        _PSN_PLATFORM_TO_IGDB[p]
        for p in (psn_platforms or [])
        if p in _PSN_PLATFORM_TO_IGDB
    }


def _igdb_year_for_game_platforms(game, igdb_data) -> Optional[int]:
    """Pick the IGDB release year that best represents the Game's PSN platform.

    Walks the Game's `title_platform` list in modern-first priority order and
    returns the IGDB release year for the first platform that has both:
      * a PSN→IGDB mapping
      * a matching `release_dates` entry in the IGDB payload

    Returns None when there's no overlap — caller should treat that as "no
    date signal" rather than flagging. This prevents false-positive
    release_date_gap_excessive flags for re-releases on newer platforms
    where IGDB has multi-platform release_dates and PSN reports the newer.

    Multiple region/status entries for the same platform are collapsed to
    the earliest date for that platform (release_dates can carry alpha,
    beta, region-specific stages — we want the platform's "earliest known
    actual release").
    """
    from datetime import datetime, timezone as dt_tz

    game_platforms = set(game.title_platform or [])
    if not game_platforms:
        return None

    # Build IGDB platform_id -> earliest_date_ts map from release_dates.
    by_plat: dict = {}
    for entry in igdb_data.get('release_dates', []) or []:
        if not isinstance(entry, dict):
            continue
        plat = entry.get('platform')
        date = entry.get('date')
        if not plat or not date:
            continue
        if plat not in by_plat or date < by_plat[plat]:
            by_plat[plat] = date

    if not by_plat:
        return None

    for psn_p in _PLATFORM_PRIORITY:
        if psn_p not in game_platforms:
            continue
        igdb_plat_id = _PSN_PLATFORM_TO_IGDB.get(psn_p)
        if not igdb_plat_id:
            continue
        ts = by_plat.get(igdb_plat_id)
        if ts:
            try:
                return datetime.fromtimestamp(ts, tz=dt_tz.utc).year
            except (ValueError, OSError):
                pass
    return None


def identity_cross_check(
    game,
    igdb_data: dict,
    confidence: Optional[float] = None,
    trophy_group_title: Optional[str] = None,
) -> dict:
    """Soft-signal checks on a Game's proposed IGDB match.

    Independent of the IGDB match's own confidence score: validates that the
    Game's PSN-side identity is consistent with the IGDB game we'd be linking
    it to. Each check populates a sub-score; together they decide whether the
    proposal is clean or needs review.

    Args:
        game: the candidate Game.
        igdb_data: the IGDB game payload that was matched.
        confidence: the matcher's confidence score (0..1) if available.
        trophy_group_title: the title we matched against; falls back to
            extracting from `game` when not provided.

    Returns:
        dict with keys:
            - title_similarity: float 0..1
            - title_compared_against: the IGDB name (or alt/loc name)
              that produced the highest similarity
            - platform_overlap: bool
            - platform_overlap_count: int
            - release_year_gap: int or None (years between concept release
              and IGDB first release; None if either is unknown)
            - flag_reasons: list of strings from FLAG_REASON_CHOICES
    """
    flag_reasons = []
    trophy_title = trophy_group_title or IGDBService._extract_trophy_group_title(game)

    # Title similarity vs IGDB's best matching name (primary, alt, or
    # localization). Reuses the same fuzzy match the scorer uses so the
    # value is comparable across the codebase.
    igdb_name = igdb_data.get('name', '') or ''
    best_ratio = IGDBService._fuzzy_title_match(trophy_title or '', igdb_name) if trophy_title else 0.0
    best_name = igdb_name
    for alt in igdb_data.get('alternative_names', []) or []:
        alt_name = alt.get('name', '') if isinstance(alt, dict) else ''
        if not alt_name:
            continue
        ratio = IGDBService._fuzzy_title_match(trophy_title or '', alt_name)
        if ratio > best_ratio:
            best_ratio = ratio
            best_name = alt_name
    for loc in igdb_data.get('game_localizations', []) or []:
        loc_name = loc.get('name', '') if isinstance(loc, dict) else ''
        if not loc_name:
            continue
        ratio = IGDBService._fuzzy_title_match(trophy_title or '', loc_name)
        if ratio > best_ratio:
            best_ratio = ratio
            best_name = loc_name

    if best_ratio < TITLE_SIMILARITY_FLAG_THRESHOLD:
        flag_reasons.append('identity_title_dissimilar')

    # Platform overlap: compare game.title_platform against IGDB platforms
    # with VR-host expansion. A VR-only IGDB entry overlaps with the
    # PS4/PS5-only Game it implies.
    #
    # Two distinct failure modes, two distinct flags:
    #   * IGDB lists platforms but none overlap PSN's → the match is
    #     probably the wrong game (or a wrong-platform sibling).
    #   * IGDB lists NO platforms at all → we couldn't verify overlap.
    #     Common for shovelware / obscure titles whose IGDB pages are
    #     thin. The platform-blind match strategy (`name_no_platform`)
    #     surfaces these on name alone, so staff need to know the platform
    #     was never confirmed — distinct from a contradiction.
    game_plat_ids = _psn_platforms_to_igdb(game.title_platform or [])
    igdb_plat_ids = _extract_igdb_platform_ids(igdb_data)
    overlap = game_plat_ids & igdb_plat_ids
    if game_plat_ids and igdb_plat_ids and not overlap:
        flag_reasons.append('platform_overlap_insufficient')
    elif game_plat_ids and not igdb_plat_ids:
        flag_reasons.append('platform_overlap_unverified')

    # Release-year proximity. Concept-level signal because Game itself
    # doesn't carry a release date. The Concept may be wrong here (that's
    # why we're migrating) so this is a soft check, not a hard filter.
    #
    # Platform-aware: we look up IGDB's release date for the Game's most
    # modern PSN platform, not IGDB's global earliest. Without this, a
    # PS4 re-release of an old game (Red Dead Revolver: PS2 2004 / PS4
    # 2016) flags excessively against IGDB's 2004 PS2 date when PSN's
    # date is 2016.
    release_year_gap = None
    try:
        concept_year = (
            game.concept.release_date.year
            if game.concept_id and game.concept and game.concept.release_date
            else None
        )
    except AttributeError:
        concept_year = None
    igdb_year = _igdb_year_for_game_platforms(game, igdb_data)
    if concept_year and igdb_year:
        release_year_gap = abs(concept_year - igdb_year)
        if release_year_gap > RELEASE_DATE_PROXIMITY_FLAG_YEARS:
            flag_reasons.append('release_date_gap_excessive')

    # Confidence floor: separate signal because the matcher's confidence
    # already gates auto-accept upstream, but for migration we want a
    # stricter belt-and-suspenders threshold so weak matches still flag
    # for human review even when auto_accept_threshold would let them by.
    if confidence is not None and confidence < MATCH_CONFIDENCE_FLAG_THRESHOLD:
        flag_reasons.append('low_match_confidence')

    return {
        'title_similarity': round(best_ratio, 3),
        'title_compared_against': best_name,
        'platform_overlap': bool(overlap),
        'platform_overlap_count': len(overlap),
        'release_year_gap': release_year_gap,
        'flag_reasons': flag_reasons,
    }


class TargetCollision(Exception):
    """The concept id an IGDB version belongs at is taken by a concept of another family. Staff must sort it out."""

    def __init__(self, concept, resolves_to, wanted):
        self.concept = concept
        super().__init__(
            f'Concept_id {concept.concept_id!r} already exists and resolves to canonical {resolves_to}, not '
            f'{wanted}. Resolve manually.'
        )


def find_target(raw_igdb_id, canonical_id, *, exclude_pk=None):
    """The Concept that represents this one IGDB version, and the concept id it has or should be created at.

    Returns `(concept or None, concept_id)`. A version's natural id is `str(raw_igdb_id)`; when a concept of the same
    family but another version sits there, it goes to the next free `"{raw_igdb_id}-N"`. Raises `TargetCollision` when
    a concept of another family does. May call IGDB (to resolve that concept's family), so never call it under locks.
    """
    from trophies.models import Concept

    found = build_family_raw_igdb_map(canonical_id, exclude_concept_pk=exclude_pk).get(raw_igdb_id)
    if found is not None:
        return found, found.concept_id
    slot = str(raw_igdb_id)
    existing = Concept.objects.filter(concept_id=slot).select_related('igdb_match').first()
    if existing is None:
        return None, slot
    match = getattr(existing, 'igdb_match', None)
    if match is None or not match.igdb_id or match.igdb_id == raw_igdb_id:
        return existing, slot
    resolves_to = IGDBService._resolve_canonical_igdb_id(match.raw_response or {}, match.igdb_id)
    if resolves_to != canonical_id:
        raise TargetCollision(existing, resolves_to, canonical_id)
    sibling = build_family_raw_igdb_map(raw_igdb_id, exclude_concept_pk=exclude_pk).get(raw_igdb_id)
    if sibling is not None:
        return sibling, sibling.concept_id
    return None, allocate_sibling_concept_id(raw_igdb_id)


class TargetPreparer:
    """Gets target concepts ready before any catalogue lock is taken: found or created, with fresh IGDB data.

    Every step is saved as it happens. If the moves then never take place, a new target is an empty concept the next
    run finds and reuses, and a refreshed one only got what the weekly enrichment would have given it.

    One preparer serves one operation, and remembers which concepts it refreshed: making a plan again after it went
    stale costs no new IGDB request unless the target itself changed.
    """

    _CREATE_ATTEMPTS = 3

    def __init__(self):
        self._refreshed = set()
        self.created = set()        # pks

    def find_or_create(self, raw_igdb_id, canonical_id, raw_data, *, exclude_pk=None):
        """The concept for this IGDB version, not yet refreshed. Raises `TargetCollision`."""
        def look():
            return find_target(raw_igdb_id, canonical_id, exclude_pk=exclude_pk)

        return self.first_or_create(look, raw_data)

    def empty_sibling(self, raw_igdb_id, raw_data):
        """A concept of its own for a second trophy list of an IGDB version that already has a concept.

        Always a concept nothing is on: a new one, or one an earlier attempt created, matched and never used. (One
        whose matching failed is not recognised; `cleanup_empty_concepts` removes it.)
        """
        from trophies.models import Concept
        from trophies.services.concept_merge import concept_deletion_blockers

        def look():
            unused = Concept.objects.filter(
                _family_q(raw_igdb_id), games__isnull=True, anchor_migration_completed_at__isnull=True,
                igdb_match__igdb_id=raw_igdb_id,
            ).order_by('pk')
            for concept in unused:
                if not concept_deletion_blockers(concept):
                    return concept, concept.concept_id
            slot = str(raw_igdb_id)
            taken = Concept.objects.filter(concept_id=slot).exists()
            return None, allocate_sibling_concept_id(raw_igdb_id) if taken else slot

        return self.first_or_create(look, raw_data)

    def first_or_create(self, look, raw_data):
        """The concept `look()` finds, or a new one at the concept id it names. `look` returns `(concept, id)`."""
        from trophies.models import Concept

        for attempt in range(self._CREATE_ATTEMPTS):
            concept, concept_id = look()
            if concept is not None:
                return concept
            try:
                with transaction.atomic():
                    concept = Concept.objects.create(
                        concept_id=concept_id, unified_title=(raw_data or {}).get('name', ''),
                    )
            except IntegrityError:
                # Someone else created it first. Look again: theirs is usually the one wanted.
                if attempt == self._CREATE_ATTEMPTS - 1:
                    raise
            else:
                self.created.add(concept.pk)
                return concept

    def refresh(self, concept, raw_data):
        """Give `concept` this version's IGDB match, media and enrichment, once per preparer."""
        if concept.pk in self._refreshed:
            return
        IGDBService.process_match(concept, raw_data, confidence=1.0, method='manual')
        self._refreshed.add(concept.pk)

    def target(self, raw_igdb_id, canonical_id, raw_data, *, exclude_pk=None):
        """The concept for this IGDB version, refreshed. Raises `TargetCollision`."""
        concept = self.find_or_create(raw_igdb_id, canonical_id, raw_data, exclude_pk=exclude_pk)
        self.refresh(concept, raw_data)
        return concept


def stamp_anchored(concept):
    """Record that `concept` is the settled home of its games. Only where the move is saved: call from `record`."""
    from trophies.models import Concept

    Concept.objects.filter(pk=concept.pk).update(anchor_migration_completed_at=timezone.now())


def vet_join(game, raw_data, reference_game):
    """Should `game` join the concept for this IGDB version? Returns `(flag reasons, identity data for the review)`.

    Checks the game against the IGDB entry, and its trophy list against a game already there (None: nothing yet).
    """
    title = IGDBService._extract_trophy_group_title(game)
    cross = identity_cross_check(game, raw_data, confidence=None, trophy_group_title=title)
    flags = list(cross['flag_reasons'])
    if reference_game is not None:
        metric = compare_trophy_metrics(game, reference_game)
        flags += [reason for reason in metric['flag_reasons'] if reason not in flags]
    identity = {key: value for key, value in cross.items() if key != 'flag_reasons'}
    identity['trophy_group_title'] = title
    return flags, identity


class _AlreadyPlaced(Exception):
    """Another worker gave the game a concept first."""


def try_anchor_new_game(game):
    """Live-sync entry point: try to anchor a brand-new Game at its per-version
    IGDB Concept.

    Mirrors the manual-anchor path (`anchor_concept_to_canonical` /
    `anchor_game_to_canonical`): each Concept represents ONE specific IGDB
    version (raw id), and the family link is via canonical resolution
    inside `process_match`. So the slot is `concept_id = str(raw_igdb_id)`,
    NOT canonical — otherwise a family like N. Sane Trilogy lumps all three
    remastered Crash games into the trilogy's canonical concept because each
    remaster's `version_parent` chain resolves up to the trilogy.

    Three outcomes:

      1. Clean match: the target concept is found or created and refreshed
         from IGDB (`TargetPreparer`), then the Game is attached in a short
         transaction of its own. Returns the target.

      2. Match found but identity cross-check flagged it (low confidence,
         title mismatch, platform overlap missing, release-year drift, or a
         `concept_id_collision` where the str(raw_id) slot is already taken
         by an unrelated family) — writes a `ConceptJoinReview` so staff can
         resolve, then returns None for the caller to fall back to its
         existing PSN/stub placement.

      3. No IGDB match at all, or another worker placed the Game first:
         returns None silently.

    An IGDB failure is logged and returns None, so the caller's fallback
    runs. A lost lock or connection is raised instead: the same attempt can
    succeed a moment later, and falling back would settle the Game on the
    wrong Concept for good. The sync worker queues such a job again.

    Args:
        game: a Game instance that has no Concept FK assigned yet. (Already-
            placed Games short-circuit immediately to None — the bulk
            `anchor_concepts` command is the right tool for re-evaluating
            those, not live sync.)

    Returns:
        Concept on clean anchor; None on any non-clean-anchor outcome.
    """
    if not game.pk or game.concept_id:
        return None

    try:
        return _anchor_new_game(game)
    except _AlreadyPlaced:
        return None
    except Exception as exc:
        if is_transient(exc):
            raise
        logger.exception(f'try_anchor_new_game: anchoring failed for game pk={game.pk}')
        return None


def _anchor_new_game(game):
    match = IGDBService.match_game(game)
    if not match:
        return None
    cross = identity_cross_check(
        game, match['igdb_data'],
        confidence=match['confidence'],
        trophy_group_title=match['trophy_group_title'],
    )
    if cross['flag_reasons']:
        # Match found but identity check flagged it. Surface to staff via
        # the review queue, then fall back so caller can place the Game
        # the legacy way for now.
        _write_sync_review(game, match, cross, extra_flags=())
        return None

    raw_id = match['raw_igdb_id']
    preparer = TargetPreparer()
    raw_data = None

    def make_plan():
        nonlocal raw_data
        game.refresh_from_db(fields=['concept', 'concept_lock'])
        if game.concept_id is not None:
            raise _AlreadyPlaced
        if raw_data is None:
            raw_data = IGDBService.fetch_full_game_data(raw_id)
        plan = Plan()
        if raw_data:
            target = preparer.target(raw_id, match['canonical_igdb_id'], raw_data)
            plan.expect_match(target, raw_id)
        else:
            # IGDB has no entry to create or refresh a concept from. One already standing for it will do as it is.
            target, _ = find_target(raw_id, match['canonical_igdb_id'])
            if target is None:
                return None
        plan.move(game, target)
        return plan

    try:
        plan = apply_plan(make_plan, source='sync', record=lambda plan: stamp_anchored(plan.moves[game.pk][1]))
    except TargetCollision:
        _write_sync_review(game, match, cross, extra_flags=('concept_id_collision',))
        return None
    return plan.moves[game.pk][1] if plan else None


#: place_concept_less_game outcomes.
PLACED_ANCHORED = 'anchored'
PLACED_STUBBED = 'stubbed'
PLACED_ELSEWHERE = 'placed_elsewhere'


def place_concept_less_game(game):
    """Give a concept-less Game a Concept: its IGDB anchor when the match is clean, else a PP_ stub.

    Anchor-or-stub recovery shared by sync_complete's orphan reconcile, the slow path's abort
    handler, the sync_title_id no-details fallback, the walk's legacy-platform placement and
    `trigger_concept_health_checks`. (sync_title_id's exception recovery deliberately mints a bare
    stub instead: the exception it recovers from may BE an IGDB failure.)

    The stub attaches under a row lock, re-checking the FK: the abort handler can run while
    sync_title_id jobs the walk already queued are placing these same Games, and an unlocked
    attach would overwrite the PSN concept a job had just set. A stub that loses that race is
    deleted rather than left behind empty. It is minted BEFORE the lock, so a Redis wait is never
    spent holding it.

    Returns `(outcome, concept)`, outcome one of PLACED_ANCHORED / PLACED_STUBBED /
    PLACED_ELSEWHERE. Raises on a failure; callers isolate per game. The losing stub goes through the
    catalogue's guarded delete like any other concept (the Game lock above it keeps the lock order).
    """
    from trophies.models import Concept, Game
    from trophies.services.concept_merge import guarded_delete

    anchored = try_anchor_new_game(game)
    if anchored is not None:
        return PLACED_ANCHORED, anchored
    game.refresh_from_db(fields=['concept'])
    if game.concept_id is not None:
        return PLACED_ELSEWHERE, game.concept
    stub = Concept.create_default_concept(game)
    with operation():
        lock(Game, [game.pk], rank=(GAME,))
        current = Game.objects.get(pk=game.pk)
        if current.concept_id is not None:
            guarded_delete(stub)
            game.refresh_from_db(fields=['concept'])
            return PLACED_ELSEWHERE, game.concept
        current.add_concept(stub)
    game.refresh_from_db(fields=['concept'])
    return PLACED_STUBBED, stub


def place_profile_orphan_games(profile, on_stub=None, limit=None):
    """Place the concept-less Games `profile` plays, oldest first, at most `limit` of them.
    Never raises; returns how many were placed.

    `on_stub(concept)` runs for each minted stub (the sync paths defer its IGDB enrichment).
    Per-game isolation: one Game that fails to place is logged and skipped, never the batch.
    """
    from trophies.models import Game

    placed = 0
    try:
        orphans = Game.objects.filter(
            played_by__profile=profile, concept__isnull=True,
        ).distinct().order_by('pk')
        orphans = list(orphans[:limit] if limit else orphans)
    except Exception:
        logger.exception(f'orphan placement could not list games for profile={profile.pk}')
        return 0
    for game in orphans:
        try:
            outcome, concept = place_concept_less_game(game)
            if outcome == PLACED_STUBBED and on_stub is not None:
                on_stub(concept)
            placed += 1
        except Exception:
            logger.exception(
                f'orphan placement failed profile={profile.pk} game={game.np_communication_id}'
            )
            drop_broken_connection()
    return placed


def _upsert_or_reopen_join_review(game, fresh_flags, defaults) -> bool:
    """Create/update a ConceptJoinReview for `game`, re-opening a staff-resolved
    review ONLY when a genuinely new flag appears.

    Steady state: a resolved review (approved/rejected/deferred) whose fresh
    evaluation surfaces no flag it doesn't already carry is left untouched, so
    routine re-syncs don't re-litigate staff decisions. When a NEW divergence
    appears, the review is re-opened (status -> pending, resolved_* cleared)
    with the new flags merged into the existing ones, so it resurfaces in the
    queue instead of staying silently approved.

    `defaults` is the update_or_create payload for the create / pending path;
    this fn always forces status='pending', clears resolved_*, and sets the
    (possibly merged) flag_reasons. Returns True if a pending review now exists
    (created or re-opened), False if a resolved review was preserved.
    """
    from trophies.models import ConceptJoinReview

    valid = [
        fr for fr in fresh_flags
        if fr in ConceptJoinReview.FLAG_REASON_CHOICES
    ]
    existing = ConceptJoinReview.objects.filter(game=game).first()
    if existing and existing.status != 'pending':
        new_flags = [fr for fr in valid if fr not in (existing.flag_reasons or [])]
        if not new_flags:
            return False
        valid = sorted(set(existing.flag_reasons or []) | set(valid))

    payload = dict(defaults)
    payload['flag_reasons'] = valid
    payload['status'] = 'pending'
    payload['resolved_at'] = None
    payload['resolved_by'] = None
    ConceptJoinReview.objects.update_or_create(game=game, defaults=payload)
    return True


def _write_sync_review(game, match, cross, extra_flags=()):
    """Write a ConceptJoinReview entry from live sync's match-but-flagged path.

    Preserves staff-resolved reviews unless a genuinely new divergence appears,
    in which case it re-opens them (see `_upsert_or_reopen_join_review`).
    Internal helper used only by `try_anchor_new_game`.
    """
    flag_reasons = list(cross.get('flag_reasons', []))
    for fr in extra_flags:
        if fr not in flag_reasons:
            flag_reasons.append(fr)

    identity_data = {k: v for k, v in cross.items() if k != 'flag_reasons'}
    identity_data.update({
        'match_confidence': match['confidence'],
        'match_method': match['match_method'],
        'raw_igdb_id': match['raw_igdb_id'],
        'trophy_group_title': match['trophy_group_title'],
        'source': 'live_sync',
    })

    try:
        _upsert_or_reopen_join_review(
            game,
            flag_reasons,
            {
                'proposed_canonical_igdb_id': match['canonical_igdb_id'] or 0,
                'proposed_raw_igdb_id': match['raw_igdb_id'],
                'trophy_fingerprint': trophy_fingerprint(game),
                'identity_check_data': identity_data,
            },
        )
    except Exception as exc:
        if is_transient(exc):
            raise       # the job runs again; once the game has its fallback concept, nothing would write this review
        logger.exception(
            f'_write_sync_review: failed to write review for game pk={game.pk}'
        )


def _staff_target_data(canonical_igdb_id, raw_data=None):
    """`(igdb id, its full IGDB record, its family's canonical id, error)` for an id staff typed in."""
    try:
        igdb_id = int(canonical_igdb_id)
    except (TypeError, ValueError):
        return None, None, None, f'Invalid IGDB id: {canonical_igdb_id!r}'
    raw_data = raw_data or IGDBService.fetch_full_game_data(igdb_id)
    if not raw_data:
        return igdb_id, None, None, f'IGDB returned no data for id {igdb_id}'
    return igdb_id, raw_data, IGDBService._resolve_canonical_igdb_id(raw_data, igdb_id), None


def _flag(plan, game, flags, identity):
    """Leave `game` where it is, for `_record_flagged` to queue."""
    plan.refer_to(game, plan.details['target'])
    plan.details['flagged'].append((game, flags, identity))


def _record_flagged(plan, *, canonical_id, raw_igdb_id, label):
    """Queue a review for every game the plan left behind. A staff-resolved one is kept unless something new shows."""
    for game, flags, identity in plan.details['flagged']:
        _upsert_or_reopen_join_review(game, flags, {
            'proposed_canonical_igdb_id': canonical_id,
            'proposed_raw_igdb_id': raw_igdb_id,    # in a manual anchor, the id staff gave IS the raw one
            'proposed_concept': plan.details['target'],
            'trophy_fingerprint': trophy_fingerprint(game),
            'identity_check_data': {**identity, 'source': label},
        })


def anchor_concept_to_canonical(source_concept, canonical_igdb_id, *, user=None) -> dict:
    """Manually anchor a deferred source Concept's Games to a staff-provided IGDB id.

    Bypasses `match_game` (the matcher found no hit on its own, which is why this Concept is deferred).
    Everything downstream of matching runs as normal: the target Concept is found or created and refreshed from IGDB
    first, then every Game is vetted (`vet_join`). Clean Games move together in one transaction, whatever their
    `concept_lock`; flagged Games get a `ConceptJoinReview` entry. A source left without games is merged into the
    target. If that merge is refused nothing moves and the error is raised.

    Args:
        source_concept: the deferred Concept whose Games should be anchored.
        canonical_igdb_id: the IGDB id staff believes is correct. It names one specific version; a Director's Cut /
            remaster / port id collapses to its parent for the family link only.
        user: the staff user driving the action.

    Returns:
        dict with keys:
            * ok (bool): True if the work succeeded structurally
            * error (str | None): error message if ok=False
            * target_concept (Concept | None): the anchored target
            * resolved_canonical_id (int | None): the family's canonical id
            * moved_count (int)
            * flagged_count (int)
            * flagged_games (list[(game, flag_reasons)]): for summary messaging
            * collision (bool): True if a Concept of another family sits at the target's concept id
    """
    from trophies.models import Concept

    result = {
        'ok': False,
        'error': None,
        'target_concept': None,
        'resolved_canonical_id': None,
        'moved_count': 0,
        'flagged_count': 0,
        'flagged_games': [],
        'collision': False,
    }
    if not source_concept or not source_concept.pk:
        result['error'] = 'Source Concept missing or unsaved'
        return result
    igdb_id, raw_data, canonical_id, result['error'] = _staff_target_data(canonical_igdb_id)
    if result['error']:
        return result
    result['resolved_canonical_id'] = canonical_id

    # So the admin's "Attempted but not anchored" filter reflects this manual run, whatever comes of it.
    Concept.objects.filter(pk=source_concept.pk).update(anchor_migration_last_attempt_at=timezone.now())
    preparer = TargetPreparer()

    def make_plan():
        plan = Plan()
        target = preparer.target(igdb_id, canonical_id, raw_data, exclude_pk=source_concept.pk)
        plan.expect_match(target, igdb_id)
        plan.details = {'target': target, 'flagged': []}
        games = plan.games_of(source_concept)
        own = {game.pk for game in games}
        reference = next((game for game in plan.games_of(target) if game.pk not in own), None)
        for game in games:
            flags, identity = vet_join(game, raw_data, reference)
            if flags:
                _flag(plan, game, flags, identity)
            else:
                plan.move(game, target)
                reference = reference or game
        if not games and source_concept.pk != target.pk:
            plan.merge_empty(source_concept, target)
        return plan

    def record(plan):
        _record_flagged(plan, canonical_id=canonical_id, raw_igdb_id=igdb_id, label='manual_anchor')
        if plan.moves:
            stamp_anchored(plan.details['target'])

    try:
        plan = apply_plan(make_plan, source='admin', record=record)
    except TargetCollision as exc:
        result['collision'] = True
        result['error'] = str(exc)
        return result
    result['target_concept'] = plan.details['target']
    result['moved_count'] = len(plan.moves)
    result['flagged_games'] = [(game, flags) for game, flags, _ in plan.details['flagged']]
    result['flagged_count'] = len(result['flagged_games'])
    result['ok'] = True
    return result


def anchor_game_to_canonical(game, canonical_igdb_id, *, user=None, raw_data=None, source='admin') -> dict:
    """Manually anchor a single Game to a staff-provided IGDB id.

    Per-game analogue of `anchor_concept_to_canonical`. Use when one Game inside
    a Concept actually belongs to a different IGDB version than the Concept is
    anchored at (e.g. the Concept lumped a Remaster in with the original, and
    that one Game should split out). The same vetting runs; a clean Game moves
    whatever its `concept_lock`, a flagged Game gets a `ConceptJoinReview`.

    Args:
        game: the Game to re-anchor.
        canonical_igdb_id: the IGDB id staff believes is correct for THIS Game.
        user: the staff user driving the action.
        raw_data: optional preloaded IGDB game record for `canonical_igdb_id`.
            Pass this from callers that already have the data in hand (e.g.
            sync_complete auto-anchor's `match_game` result) to skip an
            otherwise-redundant IGDB fetch.
        source: who is moving it (`sync`, `admin`, `command`), for the log.

    Returns:
        dict with keys:
            * ok (bool)
            * error (str | None)
            * target_concept (Concept | None): the anchored target
            * resolved_canonical_id (int | None)
            * moved (bool): True iff the Game was anchored cleanly into target
            * flagged (bool): True iff a ConceptJoinReview was written/re-opened
            * flag_reasons (list[str]): present when flagged
            * collision (bool): True if a Concept of another family sits at the
              target's concept id
            * already_anchored (bool): True if Game was already on target
    """
    result = {
        'ok': False,
        'error': None,
        'target_concept': None,
        'resolved_canonical_id': None,
        'moved': False,
        'flagged': False,
        'flag_reasons': [],
        'collision': False,
        'already_anchored': False,
    }
    if not game or not game.pk:
        result['error'] = 'Game missing or unsaved'
        return result
    igdb_id, raw_data, canonical_id, result['error'] = _staff_target_data(canonical_igdb_id, raw_data)
    if result['error']:
        return result
    result['resolved_canonical_id'] = canonical_id
    preparer = TargetPreparer()

    def make_plan():
        plan = Plan()
        game.refresh_from_db(fields=['concept', 'concept_lock'])
        target = preparer.find_or_create(igdb_id, canonical_id, raw_data, exclude_pk=game.concept_id)
        plan.details = {'target': target, 'flagged': [], 'already': game.concept_id == target.pk}
        if plan.details['already']:
            return plan
        preparer.refresh(target, raw_data)
        plan.expect_match(target, igdb_id)
        reference = next(iter(plan.games_of(target)), None)
        flags, identity = vet_join(game, raw_data, reference)
        if flags:
            _flag(plan, game, flags, identity)
        else:
            plan.move(game, target)
        return plan

    def record(plan):
        _record_flagged(plan, canonical_id=canonical_id, raw_igdb_id=igdb_id, label='manual_anchor_game')
        if plan.moves:
            stamp_anchored(plan.details['target'])

    try:
        plan = apply_plan(make_plan, source=source, record=record)
    except TargetCollision as exc:
        result['collision'] = True
        result['error'] = str(exc)
        return result
    result['target_concept'] = plan.details['target']
    result['already_anchored'] = plan.details['already']
    result['moved'] = bool(plan.moves)
    if plan.details['flagged']:
        result['flagged'] = True
        result['flag_reasons'] = plan.details['flagged'][0][1]
    result['ok'] = True
    return result


def _family_q(igdb_id):
    """Concepts at `"{igdb_id}"` and its siblings `"{igdb_id}-N"`."""
    base = re.escape(str(igdb_id))
    return Q(concept_id=str(igdb_id)) | Q(concept_id__regex=rf'^{base}-\d+$')


def build_family_raw_igdb_map(canonical_id, exclude_concept_pk=None) -> dict:
    """Map `raw_igdb_id (IGDBMatch.igdb_id) → Concept` for the canonical family.

    Each Concept in the canonical IGDB family represents ONE specific IGDB
    version (PS3 original = id 1009, Remastered = id 5328, Part I = id 220104,
    all in family for canonical 1009). The Concept's `IGDBMatch.igdb_id`
    holds the raw IGDB id of the version it represents. This map is the
    primary routing key for migrating Games into the right per-version
    Concept.

    Args:
        canonical_id: the canonical IGDB id of the family.
        exclude_concept_pk: optional Concept pk to skip when building the map.

    Returns:
        dict[int, Concept]: maps each raw IGDB id present in the family to
            the Concept that anchors that version. First-seen-by-pk-order
            wins on conflicts (legacy data may have multiple Concepts with
            the same IGDBMatch.igdb_id from before the per-version split).
    """
    from trophies.models import Concept

    family_concepts = Concept.objects.filter(_family_q(canonical_id))
    if exclude_concept_pk is not None:
        family_concepts = family_concepts.exclude(pk=exclude_concept_pk)
    family_concepts = family_concepts.order_by('pk').select_related('igdb_match')

    raw_map = {}
    for concept in family_concepts:
        match = getattr(concept, 'igdb_match', None)
        if match and match.igdb_id and match.igdb_id not in raw_map:
            raw_map[match.igdb_id] = concept
    return raw_map


def build_family_fingerprint_map(canonical_id, exclude_concept_pk=None) -> dict:
    """Map `trophy_fingerprint(game) → Concept` for all Games in the canonical
    IGDB family (primary `str(canonical_id)` + siblings `str(canonical_id)-N`).

    Used by the migration and manual-anchor paths to route incoming Games to
    the right sibling within the family instead of always landing them at the
    primary and creating redundant siblings during review approval.

    Example: a Family with primary 'X' (PS4, fingerprint A) and sibling 'X-2'
    (Vita-A, fingerprint B). An incoming Vita-B game with fingerprint B gets
    routed to 'X-2' (joining its trophy-equivalent sibling) instead of
    landing at 'X' and getting flagged for a third sibling.

    Args:
        canonical_id: the canonical IGDB id of the family.
        exclude_concept_pk: optional Concept pk to skip when building the map.
            Used by manual-anchor when the source Concept itself is already in
            the family (edge case where staff manually anchors an already-
            anchored sibling to a different canonical) — without exclusion,
            the source's Games would map to themselves and the routing would
            silently no-op.

    Returns:
        dict[str, Concept]: first-seen-by-pk-order Concept wins per fingerprint.
            Empty when the family has no Concepts or no Games yet.
    """
    from trophies.models import Concept

    family_concepts = Concept.objects.filter(_family_q(canonical_id))
    if exclude_concept_pk is not None:
        family_concepts = family_concepts.exclude(pk=exclude_concept_pk)
    # Deterministic order so first-seen-wins per fingerprint is stable across
    # runs. Primary (concept_id=base) generally has lower pk than siblings
    # created later, so this also tends to prefer primary over sibling when
    # both happen to share a Game-fingerprint.
    family_concepts = family_concepts.order_by('pk').prefetch_related('games')

    fp_map = {}
    for concept in family_concepts:
        for game in concept.games.all():
            fp = trophy_fingerprint(game)
            if fp not in fp_map:
                fp_map[fp] = concept
    return fp_map


def allocate_sibling_concept_id(canonical_id) -> str:
    """Return the next free `"{canonical_id}-N"` slot for a sibling Concept.

    Sibling Concepts share a canonical IGDB id (and therefore a GameFamily)
    but have materially different trophy contents — the case where two
    trophy lists exist for what IGDB considers one game, and we've decided
    to keep them in separate Concepts under the same Family.

    Allocation rule:
      * The primary Concept owns the bare-integer slot `"{canonical_id}"`.
      * Siblings get `"{canonical_id}-2"`, `"{canonical_id}-3"`, etc.
      * The lowest unused suffix (starting at 2) is returned.

    Race window: between this query and the caller's `Concept.objects.create`,
    another process could grab the same slot. The caller should wrap creation
    in a retry loop that re-allocates on `IntegrityError`.

    Args:
        canonical_id: the canonical IGDB id this Family is anchored on.

    Returns:
        str: a concept_id string free at the time of this call.
    """
    from trophies.models import Concept

    base = str(canonical_id)
    pattern = rf'^{re.escape(base)}-\d+$'
    used = set()
    for cid in Concept.objects.filter(
        concept_id__regex=pattern
    ).values_list('concept_id', flat=True):
        try:
            n = int(cid.rsplit('-', 1)[-1])
            used.add(n)
        except (ValueError, IndexError):
            pass
    n = 2
    while n in used:
        n += 1
    return f'{base}-{n}'
