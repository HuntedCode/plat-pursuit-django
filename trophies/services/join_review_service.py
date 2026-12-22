"""Approving a `ConceptJoinReview`: putting a game the anchoring would not place by itself where staff say it goes.

Two answers. `approve` joins the game to the proposed concept. `approve_as_separate` gives its trophy list a concept
of its own in the same family. Both get the target ready first, over the network, and then move the games, merge what
that empties and resolve the reviews in one transaction (`checked_merge.apply_plan`): all of it happens, or none.
"""

from django.utils import timezone

from trophies.models import Concept, ConceptJoinReview
from trophies.services.checked_merge import Plan, PlanStale, apply_plan
from trophies.services.concept_anchor_service import (
    TargetPreparer, compare_trophy_metrics, find_target, stamp_anchored,
)
from trophies.services.igdb_service import IGDBService

#: The flags `approve_as_separate` answers: the trophy lists differ. The others (a weak match, a dissimilar title, a
#: concept-id collision) doubt the IGDB match itself, and a sibling concept would only repeat a wrong one.
TROPHY_FLAGS = frozenset({
    'trophy_count_mismatch',
    'platinum_status_diverged',
    'trophy_group_count_diff',
    'region_split_suspected_japan',
})


class TrophyMismatch(Exception):
    """The game's trophy list differs from the one already on the target, so it is probably not the same game."""

    def __init__(self, flags):
        self.flags = list(flags)
        super().__init__('trophy structure mismatch: ' + ', '.join(self.flags))


class ReviewResolved(Exception):
    """Someone else resolved the review first."""


def _pending(review):
    """The review as it is now, with its canonical id. The caller's copy may be older than another staff member's
    decision, or than a merge that re-pointed the proposed concept."""
    current = ConceptJoinReview.objects.select_related('game', 'proposed_concept').filter(
        pk=review.pk, status='pending').first()
    if current is None:
        raise ReviewResolved('This review was already resolved.')
    if not current.proposed_canonical_igdb_id:
        raise ValueError('Review has no proposed canonical IGDB id')
    return current


def _resolve(review, user, target, notes=None):
    """Mark it approved. Inside the transaction that moved its game."""
    fields = {'status': 'approved', 'resolved_at': timezone.now(), 'resolved_by': user, 'proposed_concept': target}
    if notes is not None:
        fields['notes'] = notes
    if not ConceptJoinReview.objects.filter(pk=review.pk, status='pending').update(**fields):
        raise ReviewResolved('This review was resolved by someone else meanwhile.')


def _no_data(igdb_id):
    return ValueError(f'IGDB returned no data for id {igdb_id}; cannot anchor this Game.')


def _check_family(concept, canonical_id):
    """The proposed concept must still belong to the family the review was written about."""
    match = getattr(concept, 'igdb_match', None)
    if match is None or not match.igdb_id:
        return
    resolves_to = IGDBService._resolve_canonical_igdb_id(match.raw_response or {}, match.igdb_id)
    if resolves_to != canonical_id:
        raise ValueError(
            f'Concept {concept.concept_id!r} resolves to canonical {resolves_to}, not {canonical_id}. '
            f'Resolve manually.')


def approve(review, user):
    """Move the review's game to its proposed concept, created if there is none yet.

    The concept is refreshed from IGDB as the specific version it stands for: the review's raw id, else the version
    the concept already has, else the canonical one (older reviews have no raw id). With no proposed concept the target
    is the one standing for the raw id (`find_target`), never another version of the family.

    Raises `TrophyMismatch` when the target already holds a game with a different trophy list, so a bulk approve
    cannot group different games. The first game into an empty target becomes the reference for the rest.

    Refused (`ValueError`) when the proposed concept stands for another version than the review. A merge re-points a
    review at the surviving concept, which need not be the same version, and refreshing that one as the review's
    version would describe the games on it as something they are not.
    """
    preparer = TargetPreparer()
    family_checked, raw_by_id = set(), {}

    def raw(igdb_id):
        if igdb_id not in raw_by_id:
            raw_by_id[igdb_id] = IGDBService.fetch_full_game_data(igdb_id)
        return raw_by_id[igdb_id]

    def make_plan():
        current = _pending(review)
        canonical_id = current.proposed_canonical_igdb_id

        def look():
            if current.proposed_concept is not None:
                return current.proposed_concept, current.proposed_concept.concept_id
            if current.proposed_raw_igdb_id:
                return find_target(current.proposed_raw_igdb_id, canonical_id)
            slot = str(canonical_id)
            return Concept.objects.filter(concept_id=slot).first(), slot

        target = look()[0]
        if target is None:
            first_id = current.proposed_raw_igdb_id or canonical_id
            if not raw(first_id):
                raise _no_data(first_id)
            target = preparer.first_or_create(look, raw(first_id))
        if target.pk not in family_checked:
            _check_family(target, canonical_id)
            family_checked.add(target.pk)

        match = getattr(target, 'igdb_match', None)
        stands_for = match.igdb_id if match else None
        raw_id = current.proposed_raw_igdb_id or stands_for or canonical_id
        if stands_for and stands_for != raw_id:
            # Before the trophy lists: that refusal suggests a separate concept, which is not the way out of this one.
            raise ValueError(
                f'Concept {target.concept_id!r} stands for IGDB {stands_for}, and this review is about {raw_id}. '
                f'Clear its proposed concept and approve again to use the right one, or move the game by hand.')

        plan = Plan()
        plan.details = {'review': current, 'target': target}
        reference = next((game for game in plan.games_of(target) if game.pk != current.game_id), None)
        if reference is not None:
            flags = compare_trophy_metrics(current.game, reference)['flag_reasons']
            if flags:
                raise TrophyMismatch(flags)
        # Only now: a join refused above must not leave the target described as this review's version.
        if raw(raw_id):     # an entry IGDB has since removed: join the concept as it is
            preparer.refresh(target, raw(raw_id))
            plan.expect_match(target, raw_id)
        plan.move(current.game, target)
        return plan

    def record(plan):
        stamp_anchored(plan.details['target'])
        _resolve(plan.details['review'], user, plan.details['target'])

    apply_plan(make_plan, source='admin', record=record)


def approve_as_separate(review, user):
    """Give the review's game a concept of its own, in the same family as the one it did not fit.

    For two trophy lists of what IGDB calls one game (Vita and PS4 versions with different counts): their ratings,
    comments and badges stay apart. Always a concept with nothing on it, never one that already stands for this
    version, whose trophy list is the one that differs.

    Other pending reviews about the same IGDB version with the same trophy fingerprint are the same list, so their
    games join it too. Returns the pks of those reviews.
    """
    preparer = TargetPreparer()
    first = _pending(review)
    raw_id = first.proposed_raw_igdb_id or first.proposed_canonical_igdb_id
    raw_data = IGDBService.fetch_full_game_data(raw_id)
    if not raw_data:
        raise _no_data(raw_id)

    def make_plan():
        current = _pending(review)
        target = preparer.empty_sibling(raw_id, raw_data)
        preparer.refresh(target, raw_data)
        plan = Plan()
        if plan.games_of(target):
            raise PlanStale(f'concept {target.concept_id} was taken by another game')
        plan.expect_match(target, raw_id)
        plan.details = {'review': current, 'target': target, 'cluster': _same_list(current)}
        for member in [current, *plan.details['cluster']]:
            plan.move(member.game, target)
        return plan

    def record(plan):
        target = plan.details['target']
        stamp_anchored(target)
        _resolve(plan.details['review'], user, target)
        for member in plan.details['cluster']:
            _resolve(member, user, target, notes=(
                f'{member.notes or ""}\n[auto-merged into sibling via fingerprint cluster when review '
                f'pk={review.pk} was approved]').strip())

    plan = apply_plan(make_plan, source='admin', record=record)
    return {member.pk for member in plan.details['cluster']}


def _same_list(review):
    """The fingerprint is only trophy counts, which an original and its remaster often share, so the version must match
    too. An older review without one (no raw id) goes only with others without one."""
    if not review.trophy_fingerprint:
        return []
    others = ConceptJoinReview.objects.filter(
        status='pending', proposed_canonical_igdb_id=review.proposed_canonical_igdb_id,
        proposed_raw_igdb_id=review.proposed_raw_igdb_id, trophy_fingerprint=review.trophy_fingerprint,
    ).exclude(pk=review.pk).select_related('game').order_by('pk')
    return [other for other in others if TROPHY_FLAGS & set(other.flag_reasons or [])]
