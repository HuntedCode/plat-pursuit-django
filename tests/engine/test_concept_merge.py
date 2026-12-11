"""The catalogue deletion guard: the relationship registry, guarded and exempt deletes, and the model-level guard.

Concurrency (a guarded delete racing a writer on another connection) is in `test_concept_merge_races.py`.
"""

import ast
import re
from pathlib import Path

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.management import call_command
from django.db.models.fields.reverse_related import ForeignObjectRel

from gamelists.models import GameList
from gamelists.services import game_list_service
from tests.factories import (
    CommentFactory, ConceptBundleFactory, ConceptFactory, ConceptTrophyGroupFactory, GameFactory,
    IGDBMatchFactory, ProfileFactory, ReviewFactory, StageFactory, UserConceptRatingFactory,
)
from trophies.catalogue_guard import UnguardedDeleteError, deletion_allowed
from trophies.models import (
    Checklist, Concept, ConceptTrophyGroup, Contract, ContractBundle, FeaturedGuide, GameFamily, IGDBMatch,
    Roadmap, RoadmapStep, UserConceptRating,
)
from trophies.services import concept_merge
from trophies.services.concept_merge import (
    REGISTRY, DeletionRefused, Exemption, concept_deletion_blockers, exempt_delete, guarded_delete,
    trophy_group_deletion_blockers,
)

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parents[2]


# --- the registry ------------------------------------------------------------------------------------------------


def _relationship_keys(model):
    """Every relationship into `model` (including hidden ones, like `related_name='+'`), plus its forward keys.
    The auto-created through rows behind a many-to-many are the many-to-many itself, so they are skipped."""
    keys = set()
    for field in model._meta.get_fields(include_hidden=True):
        if not field.is_relation:
            continue
        if isinstance(field, ForeignObjectRel):
            if not field.related_model._meta.auto_created:
                keys.add(f'{field.related_model._meta.label}.{field.field.name}')
        else:
            keys.add(f'{model._meta.label}.{field.name}')
    return keys


def test_the_registry_classifies_every_relationship_into_concept_and_its_trophy_groups():
    """A model that starts pointing at a concept or a trophy group fails here until it is classified, so what a
    deletion or a merge does with its rows is decided on purpose, not by its `on_delete`."""
    keys = [relation.key for relation in REGISTRY]
    assert len(keys) == len(set(keys)), 'a relationship is classified twice'
    assert set(keys) == _relationship_keys(Concept) | _relationship_keys(ConceptTrophyGroup)
    # 28 into Concept (27 incoming plus its `family`) and 4 into its trophy groups: the counts the plan was
    # reviewed against. Changing them is fine; it should be a decision.
    assert sum(r.target == concept_merge.CONCEPT for r in REGISTRY) == 28
    assert sum(r.target == concept_merge.TROPHY_GROUP for r in REGISTRY) == 4


def test_every_registry_entry_points_at_the_target_it_names():
    for relation in REGISTRY:
        label, name = relation.key.rsplit('.', 1)
        from django.apps import apps

        field = apps.get_model(label)._meta.get_field(name)
        expected = Concept if relation.target == concept_merge.CONCEPT else ConceptTrophyGroup
        pointed_at = field.related_model if label != 'trophies.Concept' else Concept
        assert pointed_at is expected, relation.key
        assert relation.reason, relation.key


# --- what blocks a deletion --------------------------------------------------------------------------------------


def _list_entry(concept, group):
    owner = ProfileFactory()
    game_list_service.add_concept(GameList.objects.create(owner=owner, name='Backlog'), owner, concept)


def _written_roadmap(concept, group):
    Roadmap.objects.create(concept=concept, concept_trophy_group=group, introduction='Start here.')


def _contract_bundle(concept, group):
    contract = Contract.objects.create(name=f'Contract {concept.pk}', slug=f'contract-{concept.pk}')
    ContractBundle.objects.create(contract=contract, label='Bundle').concepts.add(concept)


#: One way to give a concept (and its base trophy group) a row of each PROTECTED relationship. The test below
#: requires an entry for every protected registry row, so a newly protected relationship gets a test with it.
MAKERS = {
    'trophies.Game.concept': lambda c, g: GameFactory(concept=c),
    'trophies.UserConceptRating.concept': lambda c, g: UserConceptRatingFactory(concept=c),
    'trophies.Review.concept': lambda c, g: ReviewFactory(concept_trophy_group=g),
    'trophies.Roadmap.concept': _written_roadmap,
    'gamelists.GameListItem.concept': _list_entry,
    'trophies.Comment.concept': lambda c, g: CommentFactory(concept=c),
    'trophies.Checklist.concept': lambda c, g: Checklist.objects.create(concept=c, profile=ProfileFactory(),
                                                                        title='Collectibles'),
    'trophies.FeaturedGuide.concept': lambda c, g: FeaturedGuide.objects.create(concept=c),
    'trophies.Stage.concepts': lambda c, g: StageFactory().concepts.add(c),
    'trophies.ConceptBundle.concepts': lambda c, g: ConceptBundleFactory().concepts.add(c),
    'trophies.ContractBundle.concepts': _contract_bundle,
    'trophies.UserConceptRating.concept_trophy_group':
        lambda c, g: UserConceptRatingFactory(concept=c, concept_trophy_group=g),
    'trophies.Review.concept_trophy_group': lambda c, g: ReviewFactory(concept_trophy_group=g),
    'trophies.Roadmap.concept_trophy_group': _written_roadmap,
    'trophies.Stage.trophy_groups': lambda c, g: StageFactory().trophy_groups.add(g),
}


def test_every_protected_relationship_has_a_maker_here():
    assert {r.key for r in REGISTRY if r.protected} == set(MAKERS)


@pytest.mark.parametrize('key', sorted(MAKERS))
def test_a_guarded_concept_delete_refuses_while_any_protected_row_exists(key):
    concept = ConceptFactory()
    group = ConceptTrophyGroupFactory(concept=concept)
    MAKERS[key](concept, group)

    with pytest.raises(DeletionRefused) as refused:
        guarded_delete(concept)

    assert key in refused.value.blockers
    assert Concept.objects.filter(pk=concept.pk).exists()
    assert ConceptTrophyGroup.objects.filter(pk=group.pk).exists()


@pytest.mark.parametrize('key', sorted(k for k in MAKERS if next(
    r for r in REGISTRY if r.key == k).target == concept_merge.TROPHY_GROUP))
def test_a_guarded_trophy_group_delete_refuses_while_its_own_content_exists(key):
    concept = ConceptFactory()
    group = ConceptTrophyGroupFactory(concept=concept, trophy_group_id='001', display_name='DLC')
    MAKERS[key](concept, group)

    with pytest.raises(DeletionRefused) as refused:
        guarded_delete(group)

    assert key in refused.value.blockers
    assert ConceptTrophyGroup.objects.filter(pk=group.pk).exists()


def test_a_trophy_group_can_go_while_its_concept_keeps_its_own_content():
    """WD condition 1: a single group's eligibility is its own. The concept's games, and content on its other
    groups, keep the concept alive but do not stop one empty group from going."""
    concept = ConceptFactory()
    GameFactory(concept=concept)
    base = ConceptTrophyGroupFactory(concept=concept)
    dlc = ConceptTrophyGroupFactory(concept=concept, trophy_group_id='001', display_name='DLC')
    UserConceptRatingFactory(concept=concept, concept_trophy_group=base)

    assert trophy_group_deletion_blockers(dlc) == {}
    guarded_delete(dlc)

    assert not ConceptTrophyGroup.objects.filter(pk=dlc.pk).exists()
    assert ConceptTrophyGroup.objects.filter(pk=base.pk).exists()
    assert concept_deletion_blockers(concept)['trophies.Game.concept'] == 1


def test_an_empty_concept_goes_with_its_empty_groups_roadmap_shells_and_igdb_rows():
    concept = ConceptFactory()
    group = ConceptTrophyGroupFactory(concept=concept)
    shell = Roadmap.objects.create(concept=concept, concept_trophy_group=group, created_by=ProfileFactory())
    match = IGDBMatchFactory(concept=concept)

    guarded_delete(concept)

    assert not Concept.objects.filter(pk=concept.pk).exists()
    assert not ConceptTrophyGroup.objects.filter(pk=group.pk).exists()
    assert not Roadmap.objects.filter(pk=shell.pk).exists()
    assert not IGDBMatch.objects.filter(pk=match.pk).exists()


@pytest.mark.parametrize('key', sorted(MAKERS))
def test_the_bulk_content_check_finds_each_protected_relationship_like_the_per_concept_one(key):
    """`concepts_holding_content` is the post-deploy check's fast path; it must find exactly what
    `concept_deletion_blockers` would, relationship by relationship."""
    holder, empty = ConceptFactory(), ConceptFactory()
    MAKERS[key](holder, ConceptTrophyGroupFactory(concept=holder))
    group = ConceptTrophyGroupFactory(concept=empty)
    Roadmap.objects.create(concept=empty, concept_trophy_group=group, created_by=ProfileFactory())   # a shell

    found = concept_merge.concepts_holding_content(Concept.objects.filter(pk__in=[holder.pk, empty.pk]))

    assert found == {holder.pk}
    assert concept_deletion_blockers(holder) and not concept_deletion_blockers(empty)


def test_the_bulk_content_check_stays_inside_the_concepts_it_was_given():
    """A badge stage can hold concepts outside the set; they are not reported. This relies on Django reading the
    many-to-many values through the join its filter made, which this test pins."""
    inside, outside = ConceptFactory(), ConceptFactory()
    StageFactory().concepts.add(inside, outside)
    UserConceptRatingFactory(concept=outside)

    assert concept_merge.concepts_holding_content(Concept.objects.filter(pk=inside.pk)) == {inside.pk}


def test_a_guarded_delete_of_a_concept_that_is_already_gone_says_so():
    concept = ConceptFactory()
    guarded_delete(concept)
    with pytest.raises(Concept.DoesNotExist):
        guarded_delete(concept)


def test_guarded_delete_takes_only_catalogue_rows():
    with pytest.raises(TypeError):
        guarded_delete(ProfileFactory())


# --- roadmap shells ----------------------------------------------------------------------------------------------


def _content_value(field):
    """A value for one roadmap content field that is not its default."""
    if field.is_relation:
        return ProfileFactory()
    if field.choices:
        return next(value for value, _ in field.choices if value != field.get_default())
    if field.get_internal_type() == 'URLField':
        return 'https://example.com/guide'
    if field.get_internal_type() in ('CharField', 'TextField'):
        return 'Written.'
    return (field.get_default() or 0) + 2


ROADMAP_CONTENT_FIELDS = sorted(
    f.name for f in Roadmap._meta.concrete_fields
    if not f.primary_key and f.name not in concept_merge._ROADMAP_SHELL_IDENTITY
)


def test_the_roadmap_content_fields_are_the_ones_the_plan_names():
    assert set(ROADMAP_CONTENT_FIELDS) >= {
        'introduction', 'general_tips', 'youtube_url', 'youtube_channel_name', 'youtube_channel_url',
        'difficulty', 'estimated_hours', 'min_playthroughs', 'last_edited_by', 'status',
    }


@pytest.mark.parametrize('name', ROADMAP_CONTENT_FIELDS)
def test_any_written_roadmap_field_makes_it_content(name):
    group = ConceptTrophyGroupFactory()
    field = Roadmap._meta.get_field(name)
    Roadmap.objects.create(concept=group.concept, concept_trophy_group=group, **{name: _content_value(field)})

    assert 'trophies.Roadmap.concept_trophy_group' in trophy_group_deletion_blockers(group)


def test_any_child_row_makes_a_roadmap_content():
    group = ConceptTrophyGroupFactory()
    roadmap = Roadmap.objects.create(concept=group.concept, concept_trophy_group=group)
    assert trophy_group_deletion_blockers(group) == {}, 'a bare roadmap is a shell'

    RoadmapStep.objects.create(roadmap=roadmap, title='Story')
    assert 'trophies.Roadmap.concept_trophy_group' in trophy_group_deletion_blockers(group)

    RoadmapStep.objects.filter(roadmap=roadmap).delete()
    roadmap.hidden_authors.add(ProfileFactory())   # a many-to-many child counts too
    assert 'trophies.Roadmap.concept_trophy_group' in trophy_group_deletion_blockers(group)


# --- the model-level guard ---------------------------------------------------------------------------------------


def test_a_plain_concept_delete_is_refused_on_every_route():
    family = GameFamily.objects.create(canonical_name='Family')
    concept = ConceptFactory(family=family)

    for route in (concept.delete,
                  Concept.objects.filter(pk=concept.pk).delete,
                  family.concepts.all().delete):
        with pytest.raises(UnguardedDeleteError):
            route()
    assert Concept.objects.filter(pk=concept.pk).exists()


def test_a_plain_trophy_group_delete_is_refused_on_every_route():
    group = ConceptTrophyGroupFactory()
    concept = group.concept

    for route in (group.delete,
                  ConceptTrophyGroup.objects.filter(pk=group.pk).delete,
                  concept.concept_trophy_groups.all().delete):
        with pytest.raises(UnguardedDeleteError):
            route()
    assert ConceptTrophyGroup.objects.filter(pk=group.pk).exists()


def test_the_delete_token_names_exact_rows_and_ends_with_its_block():
    allowed, other = ConceptFactory(), ConceptFactory()

    with deletion_allowed(Concept, [allowed.pk]):
        with pytest.raises(UnguardedDeleteError):
            Concept.objects.filter(pk__in=[allowed.pk, other.pk]).delete()
        with pytest.raises(UnguardedDeleteError):
            other.delete()
    with pytest.raises(UnguardedDeleteError):
        allowed.delete()
    assert Concept.objects.filter(pk__in=[allowed.pk, other.pk]).count() == 2


def test_a_delete_that_matches_nothing_is_not_an_error():
    assert Concept.objects.filter(pk=-1).delete() == (0, {})


# --- exemptions --------------------------------------------------------------------------------------------------


def test_the_merge_exemption_deletes_an_absorbed_concept():
    survivor, doomed = ConceptFactory(), ConceptFactory()
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)
    assert not Concept.objects.filter(pk=doomed.pk).exists()


@pytest.mark.parametrize('reason', [Exemption.MERGE_IN, Exemption.CLEANUP_MERGE])
def test_the_merge_exemptions_refuse_a_concept_with_games(reason):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    GameFactory(concept=doomed)

    with pytest.raises(DeletionRefused) as refused:
        exempt_delete(doomed, reason, survivor=survivor)
    assert refused.value.blockers == {'trophies.Game.concept': 1}
    assert Concept.objects.filter(pk=doomed.pk).exists()


@pytest.mark.parametrize('reason', [Exemption.MERGE_IN, Exemption.CLEANUP_MERGE])
def test_the_merge_exemptions_refuse_without_a_real_survivor(reason):
    doomed = ConceptFactory()
    gone = ConceptFactory()
    guarded_delete(gone)

    for survivor in (None, doomed, gone):
        with pytest.raises(DeletionRefused):
            exempt_delete(doomed, reason, survivor=survivor)
    assert Concept.objects.filter(pk=doomed.pk).exists()


def test_the_demo_exemption_takes_only_demo_concepts():
    demo, real = ConceptFactory(concept_id='DEMO_0001'), ConceptFactory()

    with pytest.raises(DeletionRefused):
        exempt_delete(real, Exemption.DEMO)
    exempt_delete(demo, Exemption.DEMO)

    assert Concept.objects.filter(pk=real.pk).exists()
    assert not Concept.objects.filter(pk=demo.pk).exists()


def test_an_unknown_exemption_is_refused():
    with pytest.raises(ValueError):
        exempt_delete(ConceptFactory(), 'because')


def _calls(name):
    """`path:function` of every call to `name` in our app code (tests and migrations excluded)."""
    from tests.engine._tree import source_files

    found = set()
    for path, rel in source_files('*.py', skip_dirs=('tests', 'migrations')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', None)
                if callee == name:
                    found.add(rel)
    return found


def test_only_the_named_sites_use_the_exemptions():
    """The exemptions are a closed set, each used by one caller. A new caller is a new decision. (Matched on the
    called name, so an aliased import would get past it; review catches that, this catches the ordinary case.)"""
    assert _calls('exempt_delete') == {
        'trophies/models.py',                                          # merge_in (MERGE_IN)
        'trophies/management/commands/cleanup_empty_concepts.py',     # CLEANUP_MERGE
        'trophies/management/commands/seed_career_demo.py',           # DEMO
    }


def test_only_concept_merge_issues_delete_tokens():
    assert _calls('deletion_allowed') == {'trophies/services/concept_merge.py'}


# --- the admin -------------------------------------------------------------------------------------------------


class _Request:
    """Enough of a request for `messages` (a list) and permission checks."""

    def __init__(self):
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        from tests.factories import UserFactory

        self._real = RequestFactory().post('/')
        self._real.user = UserFactory(is_staff=True, is_superuser=True)
        self._real.session = {}
        self._real._messages = FallbackStorage(self._real)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_the_admin_offers_no_plain_delete_for_either_model():
    from trophies.admin import ConceptAdmin, ConceptTrophyGroupAdmin

    request = _Request()._real
    concept_admin = ConceptAdmin(Concept, AdminSite())
    group_admin = ConceptTrophyGroupAdmin(ConceptTrophyGroup, AdminSite())
    group = ConceptTrophyGroupFactory()

    assert not concept_admin.has_delete_permission(request)
    assert 'delete_selected' not in concept_admin.get_actions(request)
    assert 'delete_if_empty' in concept_admin.get_actions(request)
    assert not group_admin.has_delete_permission(request)
    assert 'delete_selected' not in group_admin.get_actions(request)
    assert 'concept' in group_admin.get_readonly_fields(request, group)
    assert 'concept' not in group_admin.get_readonly_fields(request, None)


def test_the_admin_deletes_only_the_empty_concepts():
    from django.contrib.messages import get_messages

    from trophies.admin import ConceptAdmin

    empty, rated = ConceptFactory(), ConceptFactory()
    UserConceptRatingFactory(concept=rated)
    request = _Request()._real

    ConceptAdmin(Concept, AdminSite()).delete_if_empty(request, Concept.objects.filter(pk__in=[empty.pk, rated.pk]))

    assert not Concept.objects.filter(pk=empty.pk).exists()
    assert Concept.objects.filter(pk=rated.pk).exists()
    text = ' '.join(str(m) for m in get_messages(request))
    assert 'Deleted 1' in text and rated.concept_id in text


# --- cleanup_empty_concepts ------------------------------------------------------------------------------------


def test_cleanup_skips_and_reports_an_empty_concept_that_holds_content(capsys):
    empty, rated = ConceptFactory(concept_id='PP_1'), ConceptFactory(concept_id='PP_2')
    UserConceptRatingFactory(concept=rated)

    call_command('cleanup_empty_concepts', '--dry-run', '--pp-only')
    dry = capsys.readouterr().out
    assert Concept.objects.filter(pk__in=[empty.pk, rated.pk]).count() == 2
    assert 'would SKIP' in dry and 'trophies.UserConceptRating.concept' in dry

    call_command('cleanup_empty_concepts', '--pp-only')
    out = capsys.readouterr().out

    assert not Concept.objects.filter(pk=empty.pk).exists()
    assert Concept.objects.filter(pk=rated.pk).exists()
    assert UserConceptRating.objects.filter(concept=rated).count() == 1
    assert 'Deleted 1' in out and 'kept 1' in out


def _cleanup_target(monkeypatch, doomed, target):
    """Make cleanup resolve `doomed`'s IGDB match to `target` without asking IGDB."""
    from trophies.services.igdb_service import IGDBService

    IGDBMatchFactory(concept=doomed)
    monkeypatch.setattr(IGDBService, '_resolve_canonical_igdb_id',
                        classmethod(lambda cls, data, fallback: target.concept_id))


def test_cleanup_with_a_canonical_target_moves_the_content_then_deletes(monkeypatch, capsys):
    target, doomed = ConceptFactory(concept_id='1001'), ConceptFactory(concept_id='PP_9')
    rating = UserConceptRatingFactory(concept=doomed)
    _cleanup_target(monkeypatch, doomed, target)

    call_command('cleanup_empty_concepts', '--concept-id', 'PP_9')

    assert not Concept.objects.filter(pk=doomed.pk).exists()
    rating.refresh_from_db()
    assert rating.concept_id == target.pk
    assert 'absorbed-into-target 1' in capsys.readouterr().out


def test_cleanup_keeps_a_concept_that_gained_a_game_since_the_scan(monkeypatch, capsys):
    """The scan and the absorb are separate moments: a game attaching in between makes the concept no longer
    empty, so it is kept, and its content is NOT moved off it."""
    from trophies.management.commands import cleanup_empty_concepts

    target, doomed = ConceptFactory(concept_id='1002'), ConceptFactory(concept_id='PP_10')
    rating = UserConceptRatingFactory(concept=doomed)
    _cleanup_target(monkeypatch, doomed, target)
    real_select = Concept.objects.select_for_update

    def attach_then_lock(*args, **kwargs):
        GameFactory(concept=doomed)
        return real_select(*args, **kwargs)

    monkeypatch.setattr(cleanup_empty_concepts.Concept.objects, 'select_for_update', attach_then_lock)
    call_command('cleanup_empty_concepts', '--concept-id', 'PP_10')

    assert Concept.objects.filter(pk=doomed.pk).exists()
    rating.refresh_from_db()
    assert rating.concept_id == doomed.pk
    out = capsys.readouterr().out
    assert 'kept 1' in out and 'errors 0' in out


def test_merge_in_of_a_concept_a_concurrent_merge_already_deleted_does_not_raise(monkeypatch):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    real_absorb = Concept.absorb

    def absorb_then_lose_the_race(self, other):
        real_absorb(self, other)
        guarded_delete(Concept.objects.get(pk=other.pk))

    monkeypatch.setattr(Concept, 'absorb', absorb_then_lose_the_race)

    assert survivor.merge_in(doomed) is False


def test_a_guarded_queryset_refuses_what_django_refuses():
    with pytest.raises(TypeError):
        Concept.objects.values('pk').delete()
    with pytest.raises(TypeError):
        Concept.objects.all()[:1].delete()


def _exemption_uses():
    """`(file, Exemption member)` for every `exempt_delete(..., Exemption.X, ...)` call in app code."""
    from tests.engine._tree import source_files

    found = set()
    for path, rel in source_files('*.py', skip_dirs=('tests', 'migrations')):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', getattr(node.func, 'attr', None)) \
                    == 'exempt_delete' and len(node.args) >= 2:
                found.add((rel, ast.unparse(node.args[1])))
    return found


def test_each_exemption_is_used_by_its_own_caller_only():
    assert _exemption_uses() == {
        ('trophies/models.py', 'Exemption.MERGE_IN'),
        ('trophies/management/commands/cleanup_empty_concepts.py', 'Exemption.CLEANUP_MERGE'),
        ('trophies/management/commands/seed_career_demo.py', 'Exemption.DEMO'),
    }


def test_nothing_deletes_around_the_guarded_queryset():
    """`QuerySet.delete(qs)` called unbound, or a delete through Concept's or ConceptTrophyGroup's `_base_manager`,
    would skip the guard. Only the guard itself does the first (on the rows it checked); nothing does the second.
    Other models' base managers are theirs to use."""
    from tests.engine._tree import source_files

    offenders = []
    for path, rel in source_files('*.py', skip_dirs=('tests', 'migrations')):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'delete'):
                continue
            receiver = ast.unparse(node.func.value)
            if receiver.endswith('QuerySet') and rel != 'trophies/catalogue_guard.py':
                offenders.append(f'{rel}:{node.lineno}')
            if re.search(r'\b(Concept|ConceptTrophyGroup)\._base_manager\b', receiver):
                offenders.append(f'{rel}:{node.lineno}')
    assert offenders == []
