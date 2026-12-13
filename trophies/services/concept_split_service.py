"""Bundle-concept split and reverse-merge logic.

A compilation concept is a PSN-side concept that bundles multiple distinct
trophy lists (e.g. Spyro Reignited Trilogy = 3 games = 3 trophy lists under
one concept). Splitting separates those trophy lists into their own concepts
so each game enriches against its own IGDB entry.

Algorithm is deliberately narrow:

  * Keep the parent concept intact (preserves ratings, reviews, comments).
  * Pick a "kept" Game by platform priority; parent is renamed to its title.
  * Each other Game is moved onto a new child concept.
  * Re-run IGDB enrichment on the parent and each child — no bespoke IGDB
    bundle-member lookup. Each child has exactly one Game with a clean title,
    which the Phase 2 matcher resolves against its own IGDB entry.

Reverse-merge undoes a split by moving child Games back onto the parent.
Each child left empty is merged into it, so accumulated data on children
(ratings, reviews, etc. from after the split) migrates back to the parent.

Both move every Game in one transaction, all or nothing, with all the
catalogue locks taken first (`checked_merge`, `catalogue_locks`). IGDB is
only asked once that transaction is over.
"""

import logging

from django.utils import timezone

from trophies.models import Concept, ConceptSplitEvent, Game, IGDBMatch
from trophies.services.catalogue_locks import CONCEPT, GAME, lock, operation
from trophies.services.checked_merge import Plan, apply_plan
from trophies.util_modules.constants import PLATFORM_PRIORITY_ORDER


logger = logging.getLogger('psn_api')


class ConceptSplitError(Exception):
    """Raised when a split or reverse-merge cannot proceed safely."""


def _platform_rank(game):
    """Lower rank = higher priority (newer platform)."""
    platforms = game.title_platform or []
    for idx, platform in enumerate(PLATFORM_PRIORITY_ORDER):
        if platform in platforms:
            return idx
    return len(PLATFORM_PRIORITY_ORDER)


def _pick_kept_game(games):
    """Pick the Game to retain on the parent: newest platform wins.

    Ties are broken by the Game's pk (stable within a sync session).
    """
    return min(games, key=lambda g: (_platform_rank(g), g.pk))


def preview_split(concept):
    """Read-only preview used by the admin confirmation page.

    Returns a dict describing the proposed parent rename and child-concept
    creations so the admin can sanity-check before executing. Does not
    raise — surfaces validation issues via the `'issues'` key so the
    template can render them.
    """
    games = list(concept.games.all().order_by('id'))
    issues = []
    if len(games) < 2:
        issues.append('Concept has fewer than 2 Games — nothing to split.')
    locked = [g for g in games if g.concept_lock]
    if locked:
        names = ', '.join(f'{g.title_name} ({g.np_communication_id})' for g in locked)
        issues.append(
            f'Cannot split: the following Games have concept_lock=True and '
            f'would refuse the reassignment: {names}'
        )

    if games:
        kept = _pick_kept_game(games)
    else:
        kept = None

    proposed_children = []
    if kept is not None:
        for game in games:
            if game.id == kept.id:
                continue
            proposed_children.append({
                'game_id': game.id,
                'game_title': game.title_name,
                'np_communication_id': game.np_communication_id,
                'platforms': list(game.title_platform or []),
                'new_concept_title': game.title_name,
            })

    return {
        'concept': concept,
        'games': games,
        'kept_game': kept,
        'proposed_parent_title': kept.title_name if kept else None,
        'proposed_children': proposed_children,
        'issues': issues,
    }


def split_compilation(*, concept, user=None):
    """Split a multi-game compilation concept into parent + N-1 children.

    Raises `ConceptSplitError` on validation failure; writes a
    `ConceptSplitEvent` audit row on success.

    Returns:
        ConceptSplitEvent
    """
    planned = set(concept.games.values_list('pk', flat=True))
    child_ids = [Concept.next_stub_id() for _ in planned][1:]      # one game stays. Before the locks: Redis may be slow
    children = []
    with operation():
        lock(Game, planned, rank=(GAME,))
        if not lock(Concept, [concept.pk], rank=(CONCEPT,)):
            raise ConceptSplitError(f'Concept {concept.concept_id} no longer exists.')
        # Judged under the locks: no game can join or leave the concept from here on.
        concept.refresh_from_db()
        games = list(concept.games.all().order_by('id'))
        if {g.pk for g in games} != planned:
            raise ConceptSplitError(
                f'The Games of {concept.concept_id} changed while the split was starting. Run it again.'
            )
        if len(games) < 2:
            raise ConceptSplitError(
                f'Concept {concept.concept_id} has {len(games)} Game(s); need 2+ to split.'
            )
        locked = [g for g in games if g.concept_lock]
        if locked:
            names = ', '.join(f'{g.title_name} ({g.np_communication_id})' for g in locked)
            raise ConceptSplitError(
                f'Cannot split {concept.concept_id}: the following Games are locked '
                f'(concept_lock=True) and would refuse reassignment: {names}'
            )

        match = getattr(concept, 'igdb_match', None)
        original_title = concept.unified_title or ''
        original_igdb_id = match.igdb_id if match else None
        original_igdb_name = match.igdb_name if match else ''

        kept_game = _pick_kept_game(games)
        other_games = [g for g in games if g.id != kept_game.id]

        logger.info(
            f'Splitting compilation {concept.concept_id} "{original_title}": '
            f'keeping game {kept_game.id} "{kept_game.title_name}", '
            f'spinning off {len(other_games)} child concept(s)'
        )

        # Delete the compilation-era match so the parent can re-match against
        # the kept Game's IGDB entry cleanly.
        if match:
            match.delete()

        concept.unified_title = kept_game.title_name or original_title
        concept.save(update_fields=['unified_title'])

        for game, child_id in zip(other_games, child_ids, strict=True):
            # The stub's "Title (Platforms)" default gives way to the raw game
            # title: the new child is a real concept, not a stub.
            child = Concept.create_default_concept(game, concept_id=child_id)
            child.unified_title = game.title_name or child.unified_title
            child.save(update_fields=['unified_title'])
            game.add_concept(child, source='admin')  # moves game FK off parent onto child
            children.append(child)

        event = ConceptSplitEvent.objects.create(
            parent_concept=concept,
            parent_original_title=original_title,
            parent_original_igdb_id=original_igdb_id,
            parent_original_igdb_name=original_igdb_name,
            kept_game_id=kept_game.id,
            created_by=user,
        )
        event.child_concepts.set(children)

    # Enrichment runs outside the atomic block — it hits IGDB and shouldn't
    # hold an open DB transaction through HTTP latency.
    from trophies.services.igdb_service import IGDBService
    try:
        IGDBService.enrich_concept(concept)
    except Exception:
        logger.exception(f'Enrichment failed for parent concept {concept.concept_id} after split')
    for child in children:
        try:
            IGDBService.enrich_concept(child)
        except Exception:
            logger.exception(f'Enrichment failed for child concept {child.concept_id} after split')

    return event


def reverse_split(*, event, user=None):
    """Undo a previous split: move child Games back to the parent and absorb children.

    Parent's pre-split title and IGDB match are restored from the snapshot.
    Any social data accumulated on child concepts after the split migrates to
    the parent through `Concept.absorb()` when each child becomes empty.

    Raises `ConceptSplitError` on validation failure.
    """
    if event.is_reversed:
        raise ConceptSplitError('This split has already been reversed.')
    parent = event.parent_concept
    if parent is None:
        raise ConceptSplitError(
            'Parent concept is gone (likely deleted). Cannot reverse this split.'
        )

    if not event.child_concepts.exists():
        raise ConceptSplitError('No child concepts remain to merge back.')

    def make_plan():
        plan = Plan()
        children = [(child, plan.games_of(child)) for child in event.child_concepts.order_by('pk')]
        # A locked Game blocks a reverse-merge for the same reason it blocks a forward split: undoing
        # only the others would leave half a compilation.
        locked = [g for _, games in children for g in games if g.concept_lock]
        if locked:
            names = ', '.join(f'{g.title_name} ({g.np_communication_id})' for g in locked)
            raise ConceptSplitError(
                f'Cannot reverse: the following child Games are locked '
                f'(concept_lock=True): {names}'
            )
        for _, games in children:
            for game in games:
                plan.move(game, parent)
        return plan

    def record(plan):
        # The original title, so the enrichment below searches for the bundle and not for the kept
        # Game whose name the split left behind.
        if event.parent_original_title:
            parent.unified_title = event.parent_original_title
            parent.save(update_fields=['unified_title'])
        # The parent may have inherited a child's IGDBMatch. It points at a single game, not the
        # bundle: delete it, and enrich again from the restored title.
        IGDBMatch.objects.filter(concept=parent).delete()
        parent.refresh_from_db()

        # Conditional, so of two staff reversing the same split only one succeeds.
        if not ConceptSplitEvent.objects.filter(pk=event.pk, is_reversed=False).update(
                is_reversed=True, reversed_at=timezone.now(), reversed_by=user):
            raise ConceptSplitError('This split has already been reversed.')

    logger.info(f'Reversing split {event.pk}: merging its child concepts back into parent {parent.concept_id}')
    apply_plan(make_plan, source='admin', record=record)
    event.refresh_from_db()

    from trophies.services.igdb_service import IGDBService
    try:
        IGDBService.enrich_concept(parent)
    except Exception:
        logger.exception(f'Enrichment failed for parent concept {parent.concept_id} after reverse')

    return event
