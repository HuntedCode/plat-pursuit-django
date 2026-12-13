"""Reassigning games and merging concepts: all or nothing, under the catalogue locks, and checked before it commits.

`reassign(game, concept)` is what `Game.add_concept` runs, and `merge(survivor, doomed)` what `Concept.merge_in`
runs. `apply_plan` moves several games at once. Nothing else may call `Concept.absorb`, which only moves rows and
trusts that the steps here came first.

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
    CONCEPT, DEFERRED_D2, INHERITED, MERGED_BY_KEY, REASSIGNED_FIRST, REGISTRY, TRAVELS_WITH_MATCH, TROPHY_GROUP,
    _empty_roadmap,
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

    `conflicts` maps each relationship to the primary keys of the rows in the way: the doomed concept's, or another
    concept's on one of its trophy groups.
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


class PlanStale(MergeError):
    """The catalogue changed between making a plan and applying it. Nothing was applied; run it again."""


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


class _Membership:
    """A many-to-many relationship, as rows of its through table."""

    def __init__(self, relation):
        _, field, model = _split(relation)
        m2m = model._meta.get_field(field)
        self.through = m2m.remote_field.through
        self.parent, self.member = m2m.m2m_field_name(), m2m.m2m_reverse_field_name()
        self.of_groups = relation.target == TROPHY_GROUP

    def on(self, concepts):
        """The rows naming any of `concepts`, or one of their trophy groups."""
        member = f'{self.member}__concept' if self.of_groups else self.member
        return self.through._base_manager.filter(**{f'{member}__in': concepts})

    def pairs(self, concept):
        """`(parent pk, trophy_group_id)` for every row on the concept; the second is None for the concept itself."""
        rows = self.on([concept])
        if self.of_groups:
            return set(rows.values_list(self.parent, f'{self.member}__trophy_group_id'))
        return {(parent, None) for parent in rows.values_list(self.parent, flat=True)}


def _memberships():
    return {r.key: _Membership(r) for r in REGISTRY if _is_membership(r)}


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


def _unplaceable(survivor, doomed):
    """`{what is wrong: pks}`: rows no merge can place, whatever they hold. Two kinds of old inconsistency: another
    concept's content on a trophy group that would be dropped here, and the same thing twice on the doomed concept
    (once on its own trophy group, once on the survivor's)."""
    duplicates = _duplicate_groups(survivor, doomed)
    found = {}
    for label in (RATING, REVIEW, ROADMAP):
        rows = apps.get_model(label)._base_manager.order_by()
        strays = rows.filter(concept_trophy_group__in=duplicates).exclude(concept=doomed).values_list('pk', flat=True)
        if strays:
            found[f'{label} of another concept, on a trophy group of this one'] = sorted(strays)
        by_key = {}
        for pk, *key in rows.filter(concept=doomed, concept_trophy_group__isnull=False).values_list(
                'pk', *_COLLISION_KEYS[label]):
            by_key.setdefault(tuple(key), []).append(pk)
        twice = sorted(pk for pks in by_key.values() if len(pks) > 1 for pk in pks)
        if twice:
            found[f'{label} twice for one trophy group'] = twice
    return found


def _disposable_ratings(pairs):
    """D-g1: the duplicate holds only scores and an answer. No quick take, no hidden flag, no report of any status, and
    no moderation history, which names a rating by plain id and so would be left pointing at nothing.

    The survivor's scores stand. So does its recommendation, unless it never had one: then the duplicate's is kept.
    Returns the disposable pks and `{survivor pk: recommendation}` to copy first.
    """
    from trophies.models import BlurbReport, ModerationAction, UserConceptRating

    pks = set(pairs)
    plain = set(UserConceptRating._base_manager.filter(pk__in=pks, blurb='', blurb_hidden=False)
                .values_list('pk', flat=True))
    plain -= set(BlurbReport._base_manager.filter(rating_id__in=pks).values_list('rating_id', flat=True))
    plain -= set(ModerationAction._base_manager.filter(action__startswith='blurb_', target_id__in=pks)
                 .values_list('target_id', flat=True))
    answers = dict(UserConceptRating._base_manager.filter(pk__in=[*pairs, *pairs.values()])
                   .values_list('pk', 'recommendation'))
    return plain, {pairs[pk]: answers[pk] for pk in plain if answers[pk] and not answers[pairs[pk]]}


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
    """Decide every collision at once. Returns `(drops, keeps)`, or raises naming every row in the way.

    `keeps` is `{label: {survivor pk: {field: value}}}`: what a dropped row still had to say.
    """
    entries, notes = _disposable_list_entries(collisions[LIST_ITEM])
    ratings, answers = _disposable_ratings(collisions[RATING])
    disposable = {
        RATING: ratings,
        REVIEW: set(),      # D-g2: the review system is frozen, so no review is ever dropped
        ROADMAP: _disposable_roadmaps(collisions[ROADMAP]),
        LIST_ITEM: entries,
    }
    conflicts = {label: sorted(set(pairs) - disposable[label])
                 for label, pairs in collisions.items() if set(pairs) - disposable[label]}
    conflicts.update(_unplaceable(survivor, doomed))
    if conflicts:
        raise MergeConflictError(survivor, doomed, conflicts)
    keeps = {
        LIST_ITEM: {pk: {'note': note} for pk, note in notes.items()},
        RATING: {pk: {'recommendation': answer} for pk, answer in answers.items()},
    }
    return {label: sorted(pks) for label, pks in disposable.items() if pks}, keeps


def _drop(drops, keeps):
    """Copy what the duplicates `_judge` approved still had to say, delete them, and repair each list's order and
    count."""
    from gamelists.models import GameList, GameListItem

    for label, rows in keeps.items():
        for pk, fields in rows.items():
            apps.get_model(label)._base_manager.filter(pk=pk).update(**fields)

    # A list holds a concept once, so each of these lists loses exactly one entry: close that one gap (positions are
    # dense by contract), then recount. One statement each for all the lists: this runs inside sync, under the locks.
    going = GameListItem._base_manager.filter(pk__in=drops.get(LIST_ITEM, []))
    lists = list(going.values_list('game_list_id', flat=True))
    if lists:
        GameListItem._base_manager.filter(
            game_list__in=lists, position__gt=Subquery(going.filter(game_list=OuterRef('game_list')).values('position')),
        ).update(position=F('position') - 1)

    for label, pks in drops.items():
        apps.get_model(label)._base_manager.filter(pk__in=pks).delete()

    if lists:
        count = (GameListItem._base_manager.filter(game_list=OuterRef('pk')).order_by()
                 .values('game_list').annotate(c=Count('pk')).values('c'))
        GameList._base_manager.filter(pk__in=lists).update(game_count=Coalesce(Subquery(count), 0))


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

    for key, membership in _memberships().items():
        lost = members[key] - membership.pairs(survivor)
        if lost:
            raise MergeInvariantError(f'{key}: {sorted(lost, key=str)} lost its membership in the merge')
        if members[key]:
            moved[key] = len(members[key])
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


#: The Concept columns a merge or a move may write on the concept that stays.
_WRITTEN_COLUMNS = ('family_id', 'franchises_locked', 'anchor_migration_completed_at', 'title_ids', 'title_reviewed_at')


def _catch_up(concept):
    """Bring the caller's instance in line with the database. Only after the block that changed it has succeeded:
    everything inside works on instances of its own, so a rolled-back change never shows on the caller's."""
    from trophies.models import Concept

    saved = Concept._base_manager.filter(pk=concept.pk).values(*_WRITTEN_COLUMNS).first() or {}
    for column, value in saved.items():
        setattr(concept, column, value)
    concept._state.fields_cache.pop('igdb_match', None)


def _log_failure(exc, source, what):
    """One line for a merge that did not happen, written after its rollback. Ids only: another error's own text may
    quote a row (Postgres names the values of a unique violation), so only its class and code are given."""
    detail = exc if isinstance(exc, MergeError) else getattr(exc.__cause__, 'sqlstate', None) or 'no code'
    logger.warning('merge attempt %s (%s): %s: %s: %s', 'refused' if isinstance(exc, MergeConflictError) else 'failed',
                   source, what, type(exc).__name__, detail)


def _lock_rows(pairs, *, memberships=True):
    """Levels three to five for every `(survivor, doomed)` in `pairs`, each level for all of them before the next.

    Complete once the concepts are locked: anything inserted onto one waits at its commit for this transaction. Two
    doomed concepts may collide with each other on the way into one survivor; both sides are rows on a doomed concept,
    so both are here.

    `memberships=False` is for a merge whose plan has been through here: an earlier merge of the same plan may have
    written membership rows, which this transaction holds without the ledger knowing them.
    """
    from gamelists.models import GameList, GameListItem

    doomed = [pair[1] for pair in pairs]
    groups = apps.get_model(CTG)
    lock(groups, _pks(groups, concept__in=doomed), rank=(TROPHY_GROUP_LEVEL,))
    lists = GameListItem._base_manager.filter(concept__in=doomed).values_list('game_list_id', flat=True)
    lock(GameList, lists, rank=(GAME_LIST,))

    partners = [_collisions(*pair) for pair in pairs]
    for index, relation in enumerate(_moved_row_relations()):
        label, field, model = _split(relation)
        if label == CTG:
            continue
        kept = [pk for found in partners for pk in found.get(label, {}).values()]
        lock(model, [*_pks(model, **{f'{field}__in': doomed}), *kept], rank=(MERGE_ROWS, index))

    if not memberships:
        return
    # A stage (or bundle) that already names the survivor too is settled by that row, so it is held as well: staff
    # taking either out of the stage wait, and their change lands on what the merge leaves.
    survivors = [pair[0] for pair in pairs]
    for index, membership in enumerate(_memberships().values(), start=len(_moved_row_relations())):
        rows = membership.on(doomed)
        partners = membership.on(survivors).filter(**{f'{membership.parent}__in': rows.values(membership.parent)})
        lock(membership.through, [*rows.values_list('pk', flat=True), *partners.values_list('pk', flat=True)],
             rank=(MERGE_ROWS, index))


def _snapshot(doomed):
    """`{label: pks}` of every row on the doomed concept the merge must account for. Read once they are all locked."""
    return {label: _pks(model, **{field: doomed}) for label, field, model in map(_split, _moved_row_relations())}


def merge(survivor, doomed, *, source, planned=False):
    """Merge `doomed` into `survivor` and delete it. Returns whether it was deleted.

    False, with nothing changed, when there is nothing to merge: the same concept twice, one a concurrent merge
    already took, or one that still has (or just gained) a game. Raises `MergeConflictError` when both hold content
    no rule can combine, and `MergeInvariantError` if a check fails. `source` (`sync`, `admin`, `command`) is for
    the log. `planned` is `apply_plan`'s, which has taken this merge's locks already.
    """
    if survivor.pk == doomed.pk:
        return False
    try:
        with operation():
            merged = _merge(survivor, doomed, source, planned)
    except Exception as exc:
        _log_failure(exc, source, f'concept {doomed.concept_id} (pk={doomed.pk}) into {survivor.concept_id} '
                                  f'(pk={survivor.pk})')
        raise
    if merged:
        _catch_up(survivor)
    return merged


def _merge(survivor, doomed, source, planned):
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
    survivor, doomed = Concept.objects.get(pk=survivor.pk), Concept.objects.get(pk=doomed.pk)
    _lock_rows([(survivor, doomed)], memberships=not planned)
    snapshot = _snapshot(doomed)
    _after_locks(survivor, doomed)

    members = {key: membership.pairs(doomed) for key, membership in _memberships().items()}
    drops, keeps = _judge(survivor, doomed, _collisions(survivor, doomed))
    inherits_match = hasattr(doomed, 'igdb_match') and not hasattr(survivor, 'igdb_match')

    _drop(drops, keeps)
    survivor.absorb(doomed)

    _check_nothing_left(doomed)
    moved, dropped = _check_everything_arrived(survivor, doomed, snapshot, members, drops, inherits_match)

    doomed_pk, doomed_id = doomed.pk, doomed.concept_id
    with deletion_allowed(Concept, [doomed_pk]):
        doomed.delete()

    _after_commit(f'concept {survivor.concept_id} (pk={survivor.pk})', lambda: logger.info(
        'merge committed (%s): concept %s (pk=%s) into %s (pk=%s); moved %s; dropped %s',
        source, doomed_id, doomed_pk, survivor.concept_id, survivor.pk, moved, dropped))
    _invalidate_content_caches(survivor)
    return True


def _invalidate_content_caches(concept):
    from trophies.services.comment_service import CommentService
    from trophies.services.rating_service import RatingService

    for service in (CommentService, RatingService):
        _after_commit(f'{service.__name__} cache of concept pk={concept.pk}',
                      functools.partial(service.invalidate_cache, concept))


def _after_commit(what, callback):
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
    merged = False
    try:
        with operation():
            moved, merged = _reassign(game, concept, force, source)
    except Exception as exc:
        if merged:      # the commit itself failed; anything earlier `merge` has logged already
            _log_failure(exc, source,
                         f'the concept game pk={game.pk} left, into {concept.concept_id} (pk={concept.pk})')
        raise
    # Only now: had anything above raised, the instances would claim changes the database rolled back.
    if moved is None:
        game.refresh_from_db(fields=['concept', 'concept_stale'])
        return
    game.concept, game.concept_stale = concept, False
    if moved:
        _catch_up(concept)


def _reassign(game, concept, force, source):
    """Returns `(moved, merged)`. `moved` is None for a game its `concept_lock` keeps where it is, and False for one
    already on `concept`; `merged` is whether the concept it left was merged."""
    from trophies.models import Concept, Game

    if not lock(Game, [game.pk], rank=(GAME,)):
        raise Game.DoesNotExist(f'Game pk={game.pk} no longer exists')
    # Read under the lock: the caller's instance may have been loaded before another worker moved the game.
    current = Game._base_manager.values('concept_id', 'concept_lock', 'concept_stale').get(pk=game.pk)
    old_pk = current['concept_id']
    if current['concept_lock'] and old_pk is not None and not force:
        return None, False
    if old_pk == concept.pk:
        if current['concept_stale']:
            Game._base_manager.filter(pk=game.pk).update(concept_stale=False)
        return False, False

    found = lock(Concept, [pk for pk in (old_pk, concept.pk) if pk is not None], rank=(CONCEPT_LEVEL,))
    if concept.pk not in found:
        raise Concept.DoesNotExist(f'concept pk={concept.pk} no longer exists')
    concept = Concept.objects.get(pk=concept.pk)
    _put(game, concept)
    emptied = old_pk is not None and not Game._base_manager.filter(concept_id=old_pk).exists()
    return True, emptied and merge(concept, Concept.objects.get(pk=old_pk), source=source)


def _put(game, concept):
    """The game's side of a reassignment. Both are locked."""
    from django.core.cache import cache

    from trophies.models import Concept, Game
    from trophies.services.concept_trophy_group_service import ConceptTrophyGroupService

    Game._base_manager.filter(pk=game.pk).update(concept_id=concept.pk, concept_stale=False)
    # Trophy groups synced before the game had a concept (usual on modern platforms, where sync_title_id runs after
    # sync_trophy_groups) never reached one; give them to this concept now.
    if game.trophy_groups.exists() and not concept.concept_trophy_groups.exists():
        ConceptTrophyGroupService.sync_for_concept(concept)
    # A new sibling may bring a PSN title variant worth merging. `title_lock` is the admin's and stands.
    if Concept.objects.filter(pk=concept.pk, title_reviewed_at__isnull=False).update(title_reviewed_at=None):
        concept.title_reviewed_at = None
    _after_commit(f'game {game.np_communication_id}',
                  lambda: cache.delete(f'game:imageurls:{game.np_communication_id}'))


# --- moving several games ------------------------------------------------------------------------------------------


class Plan:
    """Where several games should go, decided without locks and applied by `apply_plan` under all of them.

    The plan remembers what it read (which games each concept held, where each game was) and is refused as stale if
    any of that has changed by the time it is applied. It also answers as if its own moves had already happened, so a
    later decision can build on an earlier one. Each game has one destination, so a concept that receives a game is
    never left empty: no concept the moves empty can be another one's survivor. (`merge_empty` takes the caller's word
    for its survivor: name one that keeps or receives a game.)
    """

    def __init__(self):
        self.details = {}           # the planner's own notes, for `record` and for its report
        self.moves = {}             # game pk -> (game, the concept it goes to), in the order decided
        self._origin = {}           # game pk -> (concept pk, concept_lock) when it was decided
        self._empties = []          # (survivor, concept that already has no games)
        self._concepts = {}         # pk -> every concept the plan touches
        self._seen = {}             # concept pk -> the game pks it held
        self._matches = {}          # concept pk -> the IGDB id it was prepared with
        self._passed_on = {}        # concept pk -> a game sent there first and then elsewhere
        self._referred = set()      # pks of games `record` will write about without moving them
        self._merged_into = {}      # concept pk -> the survivor it was merged into, once applied

    def games_of(self, concept):
        """The games `concept` holds once this plan's moves so far are made, oldest first."""
        games = list(concept.games.order_by('pk'))
        self._concepts.setdefault(concept.pk, concept)
        self._seen.setdefault(concept.pk, frozenset(g.pk for g in games))
        staying = [g for g in games if g.pk not in self.moves]
        arriving = [g for g, to in self.moves.values() if to.pk == concept.pk]
        return sorted(staying + arriving, key=lambda g: g.pk)

    def move(self, game, concept):
        """Send `game` to `concept`. The caller has decided what its `concept_lock` means; a lock changed since
        makes the plan stale."""
        if game.pk in self.moves:
            raise ValueError(f'game pk={game.pk} already has a destination in this plan')
        self._concepts.setdefault(concept.pk, concept)
        self._origin[game.pk] = (game.concept_id, game.concept_lock)
        self.moves[game.pk] = (game, concept)

    def redirect(self, game, concept):
        """Send `game`, which this plan already moves, to `concept` instead. If that leaves the first destination
        without games, it is merged away like any other, though it may never have held one."""
        self._concepts.setdefault(concept.pk, concept)
        game, first = self.moves.pop(game.pk)
        self._passed_on[first.pk] = game.pk
        self.moves[game.pk] = (game, concept)

    def refer_to(self, game, concept=None):
        """Lock these too, because `record` will write a row that points at them (a join review).

        The database locks both itself when such a row commits. Left to then, that comes after every other lock, and
        an operation holding the game and waiting for a concept of this plan would deadlock with it.
        """
        self._referred.add(game.pk)
        if concept is not None:
            self._concepts.setdefault(concept.pk, concept)

    def final(self, concept):
        """Once applied: the concept that now holds what was on `concept`, itself unless it was merged away."""
        return self._merged_into.get(concept.pk, concept)

    def merge_empty(self, concept, survivor):
        """Merge a concept that has no games at all into `survivor`."""
        self._concepts.setdefault(concept.pk, concept)
        self._concepts.setdefault(survivor.pk, survivor)
        self._empties.append((survivor, concept))

    def expect_match(self, concept, igdb_id):
        """Refuse to apply unless `concept` still carries this IGDB match."""
        self._concepts.setdefault(concept.pk, concept)
        self._matches[concept.pk] = igdb_id

    def _ready(self):
        """Read the games of every concept that may be merged away, and return every concept pk involved.

        A concept that only receives games is not read here: another game joining it meanwhile changes nothing, unless
        the planner looked at its games (`games_of`) to decide.
        """
        from trophies.models import Concept

        origins = {pk for pk, _ in self._origin.values() if pk is not None}
        self._concepts.update(Concept.objects.in_bulk(origins - set(self._concepts)))
        for pk in sorted(origins | set(self._passed_on) | {concept.pk for _, concept in self._empties}):
            if pk in self._concepts and pk not in self._seen:
                self.games_of(self._concepts[pk])
        return origins | set(self._concepts)

    def _check_current(self, locked_games, locked_concepts, concept_pks):
        """Under the locks: everything the plan read is still so. Raises `PlanStale` naming what is not."""
        from trophies.models import Game, IGDBMatch

        if (set(self.moves) | self._referred) - locked_games or concept_pks - locked_concepts:
            raise PlanStale('a game or a concept in the plan no longer exists')
        now = {pk: (concept, locked) for pk, concept, locked in
               Game._base_manager.filter(pk__in=self.moves).values_list('pk', 'concept_id', 'concept_lock')}
        moved = sorted(pk for pk, was in self._origin.items() if now[pk] != was)
        if moved:
            raise PlanStale(f'game(s) {moved} were moved or locked since the plan was made')
        holding = {pk: set() for pk in concept_pks}
        for pk, concept in Game._base_manager.filter(concept_id__in=concept_pks).values_list('pk', 'concept_id'):
            holding[concept].add(pk)
        changed = sorted(pk for pk, seen in self._seen.items() if holding[pk] != seen)
        if changed:
            raise PlanStale(f'concept(s) {changed} gained or lost a game since the plan was made')
        matches = dict(IGDBMatch.objects.filter(concept_id__in=self._matches).values_list('concept_id', 'igdb_id'))
        rematched = sorted(pk for pk, igdb_id in self._matches.items() if matches.get(pk) != igdb_id)
        if rematched:
            raise PlanStale(f'concept(s) {rematched} no longer have the IGDB match they were prepared with')

    def _merges(self):
        """`(survivor, doomed)` for every concept the moves leave empty. Its content goes where its last game went."""
        into = {pk: self.moves[game_pk][1] for pk, game_pk in self._passed_on.items()}
        for pk, (_, concept) in self.moves.items():
            origin = self._origin[pk][0]
            if origin is not None:
                into[origin] = concept
        emptied = [(survivor, self._concepts[pk]) for pk, survivor in into.items()
                   if not self.games_of(self._concepts[pk])]
        return emptied + self._empties


def _move_all(plan, source):
    from trophies.models import Concept, Game

    concept_pks = plan._ready()
    games = lock(Game, set(plan.moves) | plan._referred, rank=(GAME,))
    concepts = lock(Concept, concept_pks, rank=(CONCEPT_LEVEL,))
    plan._check_current(games, concepts, concept_pks)
    merges = plan._merges()
    _lock_rows(merges)

    current = Concept.objects.in_bulk(concept_pks)
    in_place = [pk for pk, (_, concept) in plan.moves.items() if plan._origin[pk][0] == concept.pk]
    for pk, (game, concept) in plan.moves.items():
        if pk not in in_place:
            _put(game, current[concept.pk])
    # Its concept was looked up and stands: without this, sync would go on looking it up for ever.
    Game._base_manager.filter(pk__in=in_place, concept_stale=True).update(concept_stale=False)
    for survivor, doomed in merges:
        if not merge(current[survivor.pk], current[doomed.pk], source=source, planned=True):
            raise PlanStale(f'concept pk={doomed.pk} could not be merged into pk={survivor.pk}')
        plan._merged_into[doomed.pk] = survivor
    return len(merges)


def apply_plan(make_plan, *, source, record=None):
    """Make a plan, then carry it out in one transaction: every game moved and every emptied concept merged, or none.

    `make_plan()` returns a `Plan`, or None when there is nothing to do. It runs without locks and may call IGDB. When
    the plan turns out stale it is called once more, so anything slow in it should be remembered between calls; a
    second `PlanStale` is raised. It may raise `PlanStale` itself. `record(plan)` runs inside the transaction after the
    last merge, for rows that must be saved only if the moves are (a stamp, a resolved review). Nothing under the locks
    may use the network.

    Every lock is taken at the top, level by level, for the whole plan. Returns the plan that was applied.
    """
    for last_try in (False, True):
        merged = 0
        try:
            plan = make_plan()
            if plan is None:
                return None
            with operation():
                merged = _move_all(plan, source)
                if record is not None:
                    record(plan)
        except PlanStale as exc:
            if last_try:
                raise
            logger.info('plan out of date (%s), making it again: %s', source, exc)
        except Exception as exc:
            if merged:      # every merge had gone through, and what came after undid them all
                _log_failure(exc, source, f'all {merged} merge(s) of a plan')
            raise
        else:
            for game, concept in plan.moves.values():
                game.concept, game.concept_stale = concept, False
            for concept in {concept.pk: concept for _, concept in plan.moves.values()}.values():
                _catch_up(concept)
            return plan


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
