"""Reassigning a game and merging concepts: all or nothing, under the catalogue locks, and checked before it commits.

`reassign(game, concept)` is what `Game.add_concept` runs, and `merge(survivor, doomed)` what `Concept.merge_in`
runs. Nothing else may call `Concept.absorb`, which only moves rows and trusts that the steps here came first.

A merge:

1. locks, in the catalogue order (`catalogue_locks`), both concepts, the doomed concept's trophy groups, the lists
   holding it, and every row it will move or drop, together with that row's partner on the survivor;
2. judges each collision (both concepts hold a row for the same hunter, list or trophy group) and refuses the whole
   merge (`MergeConflictError`) if any duplicate holds something a person wrote;
3. drops the duplicates that hold nothing, then moves the rest (`absorb`);
4. checks that nothing is left on the doomed concept, and that every row it set out to move is on the survivor
   (`MergeInvariantError` otherwise);
5. deletes the doomed concept, and logs what moved and what was dropped once the transaction commits.

Any failure or refusal rolls back everything, the game's reassignment included. The two checks read the registry in
`concept_merge`, so a relationship classified there is covered without a change here.

WHAT THE CHECKS CANNOT SEE: content edited in place, or a row deleted and created again. `test_checked_merge.py`
compares content for that.
"""

import functools
import logging

from django.apps import apps
from django.db import transaction
from django.db.models import Count, F, OuterRef, Subquery
from django.db.models.functions import Coalesce

from trophies.catalogue_guard import deletion_allowed
from trophies.services.catalogue_locks import (
    CONCEPT as CONCEPT_LEVEL, GAME, GAME_LIST, MERGE_ROWS, TROPHY_GROUP as TROPHY_GROUP_LEVEL, lock, operation,
)
from trophies.services.concept_merge import (
    CONCEPT, DEFERRED_D2, INHERITED, MERGED_BY_KEY, MOVED, REASSIGNED_FIRST, REGISTRY,
    SET_MEMBERSHIP, TRAVELS_WITH_MATCH, TROPHY_GROUP, _empty_roadmap,
)

logger = logging.getLogger(__name__)

RATING = 'trophies.UserConceptRating'
REVIEW = 'trophies.Review'
ROADMAP = 'trophies.Roadmap'
LIST_ITEM = 'gamelists.GameListItem'
CTG = 'trophies.ConceptTrophyGroup'


class MergeError(Exception):
    """A merge that did not happen. Nothing it did was kept."""


class MergeConflictError(MergeError):
    """Both concepts hold content for the same hunter, list or trophy group, and no approved rule can choose.

    `conflicts` maps each relationship to the primary keys of the doomed concept's rows in the way.
    """

    def __init__(self, survivor, doomed, conflicts):
        self.conflicts = conflicts
        listed = ', '.join(f'{label}: {pks}' for label, pks in conflicts.items())
        super().__init__(
            f'concept {doomed.concept_id} (pk={doomed.pk}) was not merged into {survivor.concept_id} '
            f'(pk={survivor.pk}): both hold content that cannot be combined ({listed})'
        )


class MergeInvariantError(MergeError):
    """The check before the delete found a row left behind or missing. A bug in the merge; it was rolled back."""


def _after_locks(survivor, doomed):
    """Test seam: runs once a merge holds every lock it will take, before it judges anything."""


# --- the registry, as the merge reads it ---------------------------------------------------------------------------


def _split(relation):
    label, field = relation.key.rsplit('.', 1)
    return label, field, apps.get_model(label)


def _is_membership(relation):
    _, field, model = _split(relation)
    return model._meta.get_field(field).many_to_many


def _moved_row_relations():
    """The relationships into Concept whose own rows a merge moves or drops: each table once, in registry order."""
    skipped = (REASSIGNED_FIRST, INHERITED, DEFERRED_D2)
    return [r for r in REGISTRY
            if r.target == CONCEPT and r.disposition not in skipped and not _is_membership(r)]


def _membership_relations():
    return [r for r in REGISTRY if r.target == CONCEPT and r.disposition in (SET_MEMBERSHIP, MOVED)
            and _is_membership(r)]


def _pks(model, **where):
    return list(model._base_manager.filter(**where).order_by('pk').values_list('pk', flat=True))


# --- collisions ----------------------------------------------------------------------------------------------------


#: What makes two rows the same thing on two concepts. Trophy groups are matched by PSN's group id, never by primary
#: key: each concept has its own trophy-group row for the same group.
_COLLISION_KEYS = {
    RATING: ('profile_id', 'concept_trophy_group__trophy_group_id'),
    REVIEW: ('profile_id', 'concept_trophy_group__trophy_group_id'),
    ROADMAP: ('concept_trophy_group__trophy_group_id',),
    LIST_ITEM: ('game_list_id',),
}


def _collisions(survivor, doomed):
    """`{label: {doomed pk: survivor pk}}` for every row both concepts hold under the same key."""
    found = {}
    for label, key_fields in _COLLISION_KEYS.items():
        rows = apps.get_model(label)._base_manager.order_by().values_list('pk', *key_fields)
        on_doomed = {pk: tuple(key) for pk, *key in rows.filter(concept=doomed)}
        # Narrowed to the doomed rows' own hunters, groups or lists: a popular survivor can hold thousands more.
        shared = rows.filter(concept=survivor, **{f'{key_fields[0]}__in': {key[0] for key in on_doomed.values()}})
        on_survivor = {tuple(key): pk for pk, *key in shared}
        found[label] = {pk: on_survivor[key] for pk, key in on_doomed.items() if key in on_survivor}
    return found


def _disposable_ratings(pairs):
    """D-g1: the duplicate holds only numbers. No quick take, no hidden flag, no report of any status, and no
    moderation history, which names a rating by plain id and so would be left pointing at nothing."""
    from trophies.models import BlurbReport, ModerationAction, UserConceptRating

    pks = set(pairs)
    plain = set(UserConceptRating._base_manager.filter(pk__in=pks, blurb='', blurb_hidden=False)
                .values_list('pk', flat=True))
    plain -= set(BlurbReport._base_manager.filter(rating_id__in=pks).values_list('rating_id', flat=True))
    plain -= set(ModerationAction._base_manager.filter(action__startswith='blurb_', target_id__in=pks)
                 .values_list('target_id', flat=True))
    return plain


def _disposable_roadmaps(pairs):
    """D-g3: nobody has written in it."""
    from trophies.models import Roadmap

    return set(Roadmap._base_manager.filter(pk__in=pairs).filter(_empty_roadmap()).values_list('pk', flat=True))


def _disposable_list_entries(pairs):
    """D-g4: the list is a Collection, both entries are in the same section, and no note is lost.

    Returns the disposable pks and the notes to copy onto the surviving entry first, `{survivor pk: note}`.
    """
    from gamelists.models import LIST_TYPE_COLLECTION, GameListItem

    rows = {item.pk: item for item in GameListItem._base_manager.select_related('game_list')
            .filter(pk__in=[*pairs, *pairs.values()])}
    disposable, notes = set(), {}
    for doomed_pk, survivor_pk in pairs.items():
        doomed, survivor = rows[doomed_pk], rows[survivor_pk]
        if doomed.game_list.list_type != LIST_TYPE_COLLECTION or doomed.section_id != survivor.section_id:
            continue
        if doomed.note and survivor.note and doomed.note != survivor.note:
            continue
        disposable.add(doomed_pk)
        if doomed.note and not survivor.note:
            notes[survivor_pk] = doomed.note
    return disposable, notes


def _judge(survivor, doomed, collisions):
    """Decide every collision at once. Returns `(drops, notes)`, or raises naming every row that cannot be dropped."""
    entries, notes = _disposable_list_entries(collisions[LIST_ITEM])
    disposable = {
        RATING: _disposable_ratings(collisions[RATING]),
        REVIEW: set(),      # D-g2: the review system is frozen, so no review is ever dropped
        ROADMAP: _disposable_roadmaps(collisions[ROADMAP]),
        LIST_ITEM: entries,
    }
    conflicts = {label: sorted(set(pairs) - disposable[label])
                 for label, pairs in collisions.items() if set(pairs) - disposable[label]}
    if conflicts:
        raise MergeConflictError(survivor, doomed, conflicts)
    return {label: sorted(pks) for label, pks in disposable.items() if pks}, notes


def _drop(drops, notes):
    """Delete the duplicates `_judge` approved, keeping a copied note and each list's order and count."""
    from gamelists.models import GameList, GameListItem

    for pk, note in notes.items():
        GameListItem._base_manager.filter(pk=pk).update(note=note)

    entries = drops.get(LIST_ITEM, [])
    gaps = list(GameListItem._base_manager.filter(pk__in=entries).values_list('game_list_id', 'position'))
    for label, pks in drops.items():
        apps.get_model(label)._base_manager.filter(pk__in=pks).delete()

    # A list holds a concept once, so each of these lists lost exactly one entry: close that one gap (positions are
    # dense by contract), then recount them all in one statement. Never row by row: this runs inside sync.
    for game_list_id, gap in gaps:
        GameListItem._base_manager.filter(game_list_id=game_list_id, position__gt=gap).update(
            position=F('position') - 1)
    if gaps:
        count = (GameListItem._base_manager.filter(game_list=OuterRef('pk')).order_by()
                 .values('game_list').annotate(c=Count('pk')).values('c'))
        GameList._base_manager.filter(pk__in=[game_list_id for game_list_id, _ in gaps]).update(
            game_count=Coalesce(Subquery(count), 0))


# --- the checks ----------------------------------------------------------------------------------------------------


def _check_nothing_left(doomed):
    """Only what may go with the doomed concept is still on it: IGDB rows describing a different game, empty
    duplicate trophy groups, and the pointers explicitly left to D2."""
    allowed = (TRAVELS_WITH_MATCH, MERGED_BY_KEY, DEFERRED_D2, INHERITED)
    groups = _pks(apps.get_model(CTG), concept=doomed)
    left = {}
    for relation in REGISTRY:
        if relation.disposition in allowed:
            continue
        _, field, model = _split(relation)
        targets = [doomed.pk] if relation.target == CONCEPT else groups
        pks = _pks(model, **{f'{field}__in': targets})
        if pks:
            left[relation.key] = pks
    if left:
        raise MergeInvariantError(f'concept pk={doomed.pk} still holds {left} after its merge')


def _check_everything_arrived(survivor, doomed, snapshot, members, drops, inherits_match):
    """Every row recorded before the move is on the survivor, or was an approved drop and is gone.

    Compared by primary key, never by count: a hunter deleting a rating on the survivor while this runs is not a
    loss, and a lost row plus an unrelated new one must not cancel out. Returns `({label: moved}, {label: dropped})`.
    """
    moved, dropped = {}, {}
    for relation in _moved_row_relations():
        label, field, model = _split(relation)
        before = set(snapshot[label])
        if not before:
            continue
        arrived = set(_pks(model, pk__in=before, **{field: survivor}))
        missing = before - arrived
        if relation.disposition == MERGED_BY_KEY:
            approved = _duplicate_groups(survivor, doomed)
        elif relation.disposition == TRAVELS_WITH_MATCH:
            approved = _redundant_igdb_rows(model, survivor, doomed) if inherits_match else before
        else:
            approved = set(drops.get(label, ()))
            if approved & set(_pks(model, pk__in=approved)):
                raise MergeInvariantError(f'{label} {sorted(approved)} should have been dropped, and still exists')
        if missing - approved:
            raise MergeInvariantError(
                f'{relation.key}: {sorted(missing - approved)} did not arrive on concept pk={survivor.pk}')
        if arrived:
            moved[label] = len(arrived)
        if missing:
            dropped[label] = sorted(missing)

    for relation in REGISTRY:
        if relation.target != TROPHY_GROUP or _is_membership(relation):
            continue
        label, field, model = _split(relation)
        astray = _pks(model, pk__in=snapshot[label], **{f'{field}__concept': doomed})
        if astray:
            raise MergeInvariantError(f'{relation.key}: {astray} still points at a trophy group of pk={doomed.pk}')

    for key, parents in members.items():
        label, field = key.rsplit('.', 1)
        # Only parents that still exist: staff deleting one meanwhile is their decision, not a loss.
        model = apps.get_model(label)
        lost = set(_pks(model, pk__in=parents)) - set(_pks(model, pk__in=parents, **{field: survivor}))
        if lost:
            raise MergeInvariantError(f'{key}: {sorted(lost)} lost its membership in the merge')
        if parents:
            moved[key] = len(parents)
    return moved, dropped


def _duplicate_groups(survivor, doomed):
    model = apps.get_model(CTG)
    kept = model._base_manager.filter(concept=survivor).values('trophy_group_id')
    return set(_pks(model, concept=doomed, trophy_group_id__in=kept))


def _redundant_igdb_rows(model, survivor, doomed):
    """The rows still on the doomed concept that say what one on the survivor already says (the same genre, the same
    company). The match itself has no such partner, so it must arrive."""
    other = [f for f in model._meta.concrete_fields if f.is_relation and f.name != 'concept']
    if len(other) != 1:
        return set()
    name = other[0].name
    return set(_pks(model, concept=doomed, **{f'{name}__in': model._base_manager.filter(concept=survivor)
                                              .values(name)}))


# --- the merge -----------------------------------------------------------------------------------------------------


#: Concept columns `absorb` may write on the survivor. Copied back to the caller's instance, which may be older.
_INHERITED_COLUMNS = ('family_id', 'franchises_locked', 'anchor_migration_completed_at', 'title_ids')


def _lock_rows(survivor, doomed):
    """Levels three to five. Returns the snapshot: `{label: pks}` of every row on the doomed concept to account for.

    Complete once both concepts are locked: anything inserted onto either waits at its commit for this merge.
    """
    from gamelists.models import GameList, GameListItem

    snapshot = {}
    groups = apps.get_model(CTG)
    snapshot[CTG] = sorted(lock(groups, _pks(groups, concept=doomed), rank=(TROPHY_GROUP_LEVEL,)))
    lists = GameListItem._base_manager.filter(concept=doomed).values_list('game_list_id', flat=True)
    lock(GameList, lists, rank=(GAME_LIST,))

    partners = _collisions(survivor, doomed)
    for index, relation in enumerate(_moved_row_relations()):
        label, field, model = _split(relation)
        if label == CTG:
            continue
        on_doomed = _pks(model, **{field: doomed})
        held = lock(model, [*on_doomed, *partners.get(label, {}).values()], rank=(MERGE_ROWS, index))
        snapshot[label] = sorted(held & set(on_doomed))
    return snapshot


def merge(survivor, doomed, *, source):
    """Merge `doomed` into `survivor` and delete it. Returns whether it was deleted.

    False, with nothing changed, when there is nothing to merge: the same concept twice, one a concurrent merge
    already took, or one that still has (or just gained) a game. Raises `MergeConflictError` when both hold content
    no rule can combine, and `MergeInvariantError` if a check fails. `source` (`sync`, `admin`, `command`) is for
    the log.
    """
    if survivor.pk == doomed.pk:
        return False
    try:
        with operation():
            return _merge(survivor, doomed, source)
    except Exception as exc:
        # Logged here, once this merge's own block has rolled back. Primary keys only: no hunter's text or name.
        logger.warning('merge attempt %s (%s): concept %s (pk=%s) into %s (pk=%s): %s: %s',
                       'refused' if isinstance(exc, MergeConflictError) else 'failed', source, doomed.concept_id,
                       doomed.pk, survivor.concept_id, survivor.pk, type(exc).__name__, exc)
        raise


def _merge(survivor, doomed, source):
    from trophies.models import Concept, Game

    found = lock(Concept, [survivor.pk, doomed.pk], rank=(CONCEPT_LEVEL,))
    if survivor.pk not in found:
        raise MergeError(f'concept pk={survivor.pk} no longer exists, so nothing can be merged into it')
    if doomed.pk not in found:
        logger.info('concept %s (pk=%s) was already merged by someone else', doomed.concept_id, doomed.pk)
        return False
    games = Game._base_manager.filter(concept_id=doomed.pk).count()
    if games:
        logger.warning('concept %s (pk=%s) was not merged into %s: it has %s game(s)', doomed.concept_id, doomed.pk,
                       survivor.concept_id, games)
        return False

    # The caller's instances may be older than the locks. Everything below works on what is in the database now.
    caller, survivor = survivor, Concept.objects.get(pk=survivor.pk)
    doomed = Concept.objects.get(pk=doomed.pk)
    snapshot = _lock_rows(survivor, doomed)
    _after_locks(survivor, doomed)

    members = {r.key: _pks(_split(r)[2], **{_split(r)[1]: doomed}) for r in _membership_relations()}
    drops, notes = _judge(survivor, doomed, _collisions(survivor, doomed))
    inherits_match = hasattr(doomed, 'igdb_match') and not hasattr(survivor, 'igdb_match')

    _drop(drops, notes)
    survivor.absorb(doomed)

    _check_nothing_left(doomed)
    moved, dropped = _check_everything_arrived(survivor, doomed, snapshot, members, drops, inherits_match)

    doomed_pk, doomed_id = doomed.pk, doomed.concept_id
    with deletion_allowed(Concept, [doomed_pk]):
        doomed.delete()

    for column in _INHERITED_COLUMNS:
        setattr(caller, column, getattr(survivor, column))
    if inherits_match:
        caller._state.fields_cache.pop('igdb_match', None)

    _after_commit(survivor, f'concept {survivor.concept_id} (pk={survivor.pk})', lambda: logger.info(
        'merge committed (%s): concept %s (pk=%s) into %s (pk=%s); moved %s; dropped %s',
        source, doomed_id, doomed_pk, survivor.concept_id, survivor.pk, moved, dropped))
    _invalidate_content_caches(survivor)
    return True


def _invalidate_content_caches(concept):
    from trophies.services.comment_service import CommentService
    from trophies.services.rating_service import RatingService

    for service in (CommentService, RatingService):
        _after_commit(concept, f'{service.__name__} cache of concept pk={concept.pk}',
                      functools.partial(service.invalidate_cache, concept))


def _after_commit(subject, what, callback):
    """Run `callback` once the transaction commits. Its failure is logged and goes no further: the change it follows
    is already saved, so raising into the caller would report a success as a failure."""
    def run():
        try:
            callback()
        except Exception:
            logger.exception('after-commit step failed for %s; the change itself is saved', what)

    transaction.on_commit(run, robust=True)


# --- reassigning a game --------------------------------------------------------------------------------------------


def reassign(game, concept, *, force, source):
    """Put `game` on `concept`, and merge the concept it leaves into it if that one is now empty.

    One transaction: if the merge is refused or fails, the game stays where it was and the error reaches the caller.
    See `Game.add_concept` for what `force` overrides.
    """
    from django.core.cache import cache

    from trophies.models import Concept, Game
    from trophies.services.concept_trophy_group_service import ConceptTrophyGroupService

    with operation():
        if not lock(Game, [game.pk], rank=(GAME,)):
            raise Game.DoesNotExist(f'Game pk={game.pk} no longer exists')
        # Read under the lock: the caller's instance may have been loaded before another worker moved the game.
        current = Game._base_manager.values('concept_id', 'concept_lock', 'concept_stale').get(pk=game.pk)
        old_pk = current['concept_id']
        if current['concept_lock'] and old_pk is not None and not force:
            game.concept_id = old_pk
            return
        if old_pk == concept.pk:
            if current['concept_stale']:
                Game._base_manager.filter(pk=game.pk).update(concept_stale=False)
            game.concept, game.concept_stale = concept, False
            return

        found = lock(Concept, [pk for pk in (old_pk, concept.pk) if pk is not None], rank=(CONCEPT_LEVEL,))
        if concept.pk not in found:
            raise Concept.DoesNotExist(f'concept pk={concept.pk} no longer exists')
        Game._base_manager.filter(pk=game.pk).update(concept_id=concept.pk, concept_stale=False)

        # Trophy groups synced before the game had a concept (usual on modern platforms, where sync_title_id runs
        # after sync_trophy_groups) never reached one; give them to this concept now.
        if game.trophy_groups.exists() and not concept.concept_trophy_groups.exists():
            ConceptTrophyGroupService.sync_for_concept(concept)
        # A new sibling may bring a PSN title variant worth merging. `title_lock` is the admin's and stands.
        if Concept.objects.filter(pk=concept.pk, title_reviewed_at__isnull=False).update(title_reviewed_at=None):
            concept.title_reviewed_at = None

        if old_pk is not None and not Game._base_manager.filter(concept_id=old_pk).exists():
            merge(concept, Concept.objects.get(pk=old_pk), source=source)

        _after_commit(game, f'game {game.np_communication_id}',
                      lambda: cache.delete(f'game:imageurls:{game.np_communication_id}'))
    # Only now: had anything above raised, the instance would claim a move the database rolled back.
    game.concept, game.concept_stale = concept, False


def look_up_again_next_sync(game, failure):
    """After `failure` left `game` where it was: have the next sync that meets it look its concept up again.

    Not for a refusal, which would only be refused again until staff resolve the conflict. Nor for a game on an
    anchored concept, which sync never moves and so would never unmark.
    """
    from trophies.models import Game

    if not isinstance(failure, MergeConflictError):
        Game._base_manager.filter(
            pk=game.pk, concept__isnull=False, concept__anchor_migration_completed_at__isnull=True,
        ).update(concept_stale=True)
