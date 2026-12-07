"""Every relationship into Concept and ConceptTrophyGroup, classified, and the only routes that may delete either.

THE REGISTRY. One entry per relationship (`app_label.Model.field`), each with what a merge does with it
(`disposition`), whether its rows stop a deletion (`protected`), and why. `tests/engine/test_concept_merge.py`
derives the full set from the models' `_meta` and fails when one is missing, so a new model pointing at a concept
cannot be added without deciding what happens to its rows. When you add one, classify it here.

THE DELETION ROUTES. Both models refuse a plain `delete()` (`trophies/catalogue_guard.py`). Two functions here may
delete them:

- `guarded_delete(obj)`: for a concept or a single trophy group. Locks, counts the protected rows that would be lost,
  and refuses (`DeletionRefused`, naming them) if there are any. This is how cleanup, the admin and the curated
  group service delete.
- `exempt_delete(concept, reason)`: a closed set of exemptions, each rechecking its own precondition under the lock.
  The two merge exemptions keep today's merge behaviour until the checked merge replaces them.

Locks follow the catalogue lock order: the concept (`FOR UPDATE`), then its trophy groups in primary-key order. A
writer that commits a row pointing at either before the locks is counted; one that commits after waits on them (its
foreign-key check runs at commit), and fails once the delete commits. Nothing saved is lost either way.
"""

import logging
from dataclasses import dataclass
from enum import Enum

from django.apps import apps
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.fields.reverse_related import ManyToOneRel

from trophies.catalogue_guard import deletion_allowed
from trophies.util_modules.constants import DEMO_NP

logger = logging.getLogger(__name__)

CONCEPT = 'concept'
TROPHY_GROUP = 'trophy_group'

# What a merge does with a relationship's rows. Recorded now so each relationship's treatment is decided in one
# place; the deletion guard reads only `protected`.
REASSIGNED_FIRST = 'reassigned_first'      # moved off the concept before any merge starts
MERGED_BY_KEY = 'merged_by_key'            # one row per key on the survivor; the doomed duplicate is dropped empty
COLLISION_RULE = 'collision_rule'          # moved; a duplicate on the survivor follows a founder-approved rule
MOVED = 'moved'                            # re-pointed at the survivor, nothing to collide
SET_MEMBERSHIP = 'set_membership'          # membership is deduplicated
TRAVELS_WITH_MATCH = 'travels_with_match'  # IGDB projection: moves only when the survivor has no match
INHERITED = 'inherited'                    # forward key: the survivor takes it if it has none
DEFERRED_D2 = 'deferred_d2'                # allowed to cascade or null, by explicit decision


@dataclass(frozen=True)
class Relation:
    key: str            # 'app_label.Model.field', the field that points at the concept or trophy group
    target: str         # CONCEPT or TROPHY_GROUP
    disposition: str
    protected: bool     # its rows stop guarded_delete
    reason: str
    empty_shells_ok: bool = False  # rows matching `_empty_roadmap()` do not count (roadmaps only)


REGISTRY = (
    # --- into Concept ---
    Relation('trophies.Game.concept', CONCEPT, REASSIGNED_FIRST, True,
             'Hunters\' progress hangs off the game. PROTECT in the database as well.'),
    Relation('trophies.ConceptTrophyGroup.concept', CONCEPT, MERGED_BY_KEY, False,
             'A projection of the games\' trophy groups, rebuilt by sync. Hunters\' content on a group is counted '
             'through the trophy-group relationships below.'),
    Relation('trophies.UserConceptRating.concept', CONCEPT, COLLISION_RULE, True,
             'A hunter\'s rating and quick take (D-g1).'),
    Relation('trophies.Review.concept', CONCEPT, COLLISION_RULE, True,
             'Legacy review text, with other hunters\' votes and replies. Frozen: every collision refuses (D-g2).'),
    Relation('trophies.Roadmap.concept', CONCEPT, COLLISION_RULE, True,
             'Staff-written guide. Only a genuinely empty shell is disposable (D-g3).', empty_shells_ok=True),
    Relation('gamelists.GameListItem.concept', CONCEPT, COLLISION_RULE, True,
             'A hunter\'s list entry, with its note and place (D-g4).'),
    Relation('trophies.Comment.concept', CONCEPT, MOVED, True, 'Hunters\' comments.'),
    Relation('trophies.Checklist.concept', CONCEPT, MOVED, True, 'Hunter-written checklists.'),
    Relation('trophies.FeaturedGuide.concept', CONCEPT, MOVED, True, 'Staff curation of the featured guide.'),
    Relation('trophies.Stage.concepts', CONCEPT, SET_MEMBERSHIP, True,
             'Badge stage membership. Losing it silently changes what a badge asks for.'),
    Relation('trophies.ConceptBundle.concepts', CONCEPT, SET_MEMBERSHIP, True, 'Curated bundle membership.'),
    Relation('trophies.ContractBundle.concepts', CONCEPT, SET_MEMBERSHIP, True,
             'Which contracts this game counts towards.'),
    Relation('trophies.Badge.most_recent_concept', CONCEPT, MOVED, False,
             'A display pointer, nulled (SET_NULL); the badge stays.'),
    Relation('trophies.StageCompletionEvent.concept', CONCEPT, MOVED, False,
             'Pointer on a completion event, nulled (SET_NULL); the event stays.'),
    Relation('trophies.ConceptJoinReview.proposed_concept', CONCEPT, MOVED, False,
             'Staff review pointer, nulled (SET_NULL); the review falls back to its proposed IGDB id.'),
    Relation('trophies.ConceptSplitEvent.parent_concept', CONCEPT, MOVED, False,
             'Audit pointer, nulled (SET_NULL); the split record stays.'),
    Relation('trophies.ConceptSplitEvent.child_concepts', CONCEPT, MOVED, False,
             'Audit membership; the split record stays.'),
    Relation('trophies.IGDBMatch.concept', CONCEPT, TRAVELS_WITH_MATCH, False,
             'Regenerable from IGDB, not hunters\' content.'),
    Relation('trophies.ConceptCompany.concept', CONCEPT, TRAVELS_WITH_MATCH, False, 'IGDB projection.'),
    Relation('trophies.ConceptGenre.concept', CONCEPT, TRAVELS_WITH_MATCH, False, 'IGDB projection.'),
    Relation('trophies.ConceptTheme.concept', CONCEPT, TRAVELS_WITH_MATCH, False, 'IGDB projection.'),
    Relation('trophies.ConceptEngine.concept', CONCEPT, TRAVELS_WITH_MATCH, False, 'IGDB projection.'),
    Relation('trophies.ConceptFranchise.concept', CONCEPT, TRAVELS_WITH_MATCH, False,
             'IGDB projection, with staff overrides that describe this concept only.'),
    Relation('trophies.PSNConceptData.concept', CONCEPT, MOVED, False,
             'Storefront capture rows, nulled (SET_NULL); nothing reads them yet.'),
    Relation('trophies.RematchSuggestion.concept', CONCEPT, DEFERRED_D2, False, 'Regenerable suggestion.'),
    Relation('trophies.ModerationLog.concept', CONCEPT, DEFERRED_D2, False,
             'Log pointer, nulled (SET_NULL); the log row stays.'),
    Relation('trophies.ReviewModerationLog.concept', CONCEPT, DEFERRED_D2, False,
             'Log pointer, nulled (SET_NULL); the log row stays.'),
    Relation('trophies.Concept.family', CONCEPT, INHERITED, False,
             'Forward key: deleting the concept leaves the family alone.'),
    # --- into ConceptTrophyGroup ---
    Relation('trophies.UserConceptRating.concept_trophy_group', TROPHY_GROUP, COLLISION_RULE, True,
             'A hunter\'s rating of this trophy group (D-g1).'),
    Relation('trophies.Review.concept_trophy_group', TROPHY_GROUP, COLLISION_RULE, True,
             'Legacy review of this trophy group (D-g2).'),
    Relation('trophies.Roadmap.concept_trophy_group', TROPHY_GROUP, COLLISION_RULE, True,
             'Staff-written guide for this trophy group (D-g3).', empty_shells_ok=True),
    Relation('trophies.Stage.trophy_groups', TROPHY_GROUP, SET_MEMBERSHIP, True,
             'Badge stage requirement on this trophy group.'),
)

# A roadmap shell records who opened it; every other field must still be at its default.
_ROADMAP_SHELL_IDENTITY = {'concept', 'concept_trophy_group', 'created_by', 'created_at', 'updated_at'}


class DeletionRefused(Exception):
    """A guarded or exempt delete found something it must not lose. `blockers` maps each reason to a count or note."""

    def __init__(self, obj, blockers):
        self.obj = obj
        self.blockers = blockers
        listed = ', '.join(f'{key}: {value}' for key, value in blockers.items())
        super().__init__(f'{obj._meta.label} pk={obj.pk} kept ({listed})')


class Exemption(str, Enum):
    MERGE_IN = 'merge_in'            # Concept.merge_in, after absorb. Until the checked merge replaces it
    CLEANUP_MERGE = 'cleanup_merge'  # cleanup_empty_concepts, absorbing into a canonical target. Same
    DEMO = 'demo'                    # seed_career_demo's own concepts. Permanent, narrow


def _empty_roadmap():
    """A roadmap nobody has written in: every content field at its default and no child rows of any kind.

    Derived from the model, so a field or child relation added later counts as content until classified otherwise.
    An edit lock is a child row: someone editing now means it is not empty.
    """
    from trophies.models import Roadmap

    q = Q()
    for field in Roadmap._meta.concrete_fields:
        if field.primary_key or field.name in _ROADMAP_SHELL_IDENTITY:
            continue
        default = field.get_default()
        q &= Q(**{f'{field.attname}__isnull': True}) if default is None else Q(**{field.attname: default})
    for rel in Roadmap._meta.get_fields(include_hidden=True):
        # Reverse foreign keys and one-to-ones, including the hidden ones behind the many-to-many fields.
        if isinstance(rel, ManyToOneRel):
            q &= ~Exists(rel.related_model._base_manager.filter(**{rel.field.name: OuterRef('pk')}))
    return q


def _rows(relation, pks):
    """The rows of `relation` pointing at any of `pks`, through the base manager so nothing is filtered out."""
    label, field = relation.key.rsplit('.', 1)
    rows = apps.get_model(label)._base_manager.filter(**{f'{field}__in': pks})
    if relation.empty_shells_ok:
        rows = rows.exclude(_empty_roadmap())
    return rows


def _blockers(target, pks):
    return {
        relation.key: count
        for relation in REGISTRY
        if relation.target == target and relation.protected
        and (count := _rows(relation, pks).distinct().count())
    }


def trophy_group_deletion_blockers(trophy_group):
    """Protected rows on this one trophy group. Its concept's other content does not count: a group can go while
    its concept stays."""
    return _blockers(TROPHY_GROUP, [trophy_group.pk])


def concept_deletion_blockers(concept):
    """Protected rows on the concept itself, plus those on every one of its trophy groups, which it takes with it."""
    from trophies.models import ConceptTrophyGroup

    blockers = _blockers(CONCEPT, [concept.pk])
    group_pks = list(ConceptTrophyGroup._base_manager.filter(concept=concept).values_list('pk', flat=True))
    if group_pks:
        blockers.update(_blockers(TROPHY_GROUP, group_pks))
    return blockers


def concepts_holding_content(concepts):
    """The pks of the concepts in the queryset `concepts` that `concept_deletion_blockers` would find content on.

    One query per protected relation however many concepts there are, where calling `concept_deletion_blockers` on
    each costs a dozen or so per concept. A many-to-many row (a badge stage) can name concepts outside the set too;
    the values come through the same join the filter made, so only those inside it are returned.
    """
    from trophies.models import ConceptTrophyGroup

    concept_pks = concepts.values('pk')
    group_pks = ConceptTrophyGroup._base_manager.filter(concept__in=concept_pks).values('pk')
    holding = set()
    for relation in REGISTRY:
        if not relation.protected:
            continue
        field = relation.key.rsplit('.', 1)[1]
        rows, column = ((_rows(relation, concept_pks), field) if relation.target == CONCEPT
                        else (_rows(relation, group_pks), f'{field}__concept'))
        # order_by(): a model's default ordering would join the DISTINCT and return a row per row.
        holding.update(rows.order_by().values_list(column, flat=True).distinct())
    return holding


def _after_locks(obj):
    """Test seam: runs once the locks are held, before anything is counted."""


def _lock_concept(pk):
    """Lock the concept, then its trophy groups in primary-key order. Returns the locked concept."""
    from trophies.models import Concept, ConceptTrophyGroup

    concept = Concept.objects.select_for_update().get(pk=pk)
    list(ConceptTrophyGroup.objects.select_for_update().filter(concept=concept).order_by('pk').values_list('pk'))
    return concept


def guarded_delete(obj):
    """Delete a Concept or a ConceptTrophyGroup only if nothing protected would go with it.

    Raises `DeletionRefused` naming what is in the way, and `DoesNotExist` if the row is already gone. A concept's
    empty trophy groups and roadmap shells, and its IGDB rows, go with it.
    """
    from trophies.models import Concept, ConceptTrophyGroup

    with transaction.atomic():
        if isinstance(obj, Concept):
            concept = _lock_concept(obj.pk)
            _after_locks(concept)
            blockers = concept_deletion_blockers(concept)
            if blockers:
                raise DeletionRefused(concept, blockers)
            pk = concept.pk
            with deletion_allowed(Concept, [pk]):
                concept.delete()
            logger.info('guarded_delete: concept %s (pk=%s) deleted', concept.concept_id, pk)
            return

        if isinstance(obj, ConceptTrophyGroup):
            Concept.objects.select_for_update().get(pk=obj.concept_id)
            group = ConceptTrophyGroup.objects.select_for_update().get(pk=obj.pk)
            if group.concept_id != obj.concept_id:
                raise DeletionRefused(group, {'moved to another concept': group.concept_id})
            _after_locks(group)
            blockers = trophy_group_deletion_blockers(group)
            if blockers:
                raise DeletionRefused(group, blockers)
            with deletion_allowed(ConceptTrophyGroup, [group.pk]):
                group.delete()
            logger.info('guarded_delete: trophy group %r of concept pk=%s deleted', group.trophy_group_id,
                        group.concept_id)
            return

    raise TypeError(f'guarded_delete takes a Concept or a ConceptTrophyGroup, not {type(obj).__name__}')


def exempt_delete(concept, reason, *, survivor=None):
    """Delete `concept` under one of the closed exemptions, after rechecking that exemption's precondition.

    - MERGE_IN and CLEANUP_MERGE: `survivor` is the concept it was absorbed into, which must still exist and be a
      different concept, and `concept` must have no games.
    - DEMO: `concept_id` must carry `seed_career_demo`'s prefix.

    Raises `DeletionRefused` when the precondition does not hold.
    """
    from trophies.models import Concept, Game

    reason = Exemption(reason)
    with transaction.atomic():
        locked = _lock_concept(concept.pk)
        problems = {}
        if reason in (Exemption.MERGE_IN, Exemption.CLEANUP_MERGE):
            games = Game.objects.filter(concept=locked).count()
            if games:
                problems['trophies.Game.concept'] = games
            if survivor is None or survivor.pk == locked.pk or not Concept.objects.filter(pk=survivor.pk).exists():
                problems['survivor'] = 'missing'
        elif reason is Exemption.DEMO and not locked.concept_id.startswith(DEMO_NP):
            problems['demo prefix'] = f'{locked.concept_id!r} does not start with {DEMO_NP!r}'
        if problems:
            raise DeletionRefused(locked, problems)
        pk = locked.pk
        with deletion_allowed(Concept, [pk]):
            locked.delete()
    logger.info('exempt_delete (%s): concept %s (pk=%s) deleted', reason.value, locked.concept_id, pk)
