"""A guarded delete racing a writer on another connection, with real commits.

The staging, the same in every test: the delete takes its locks and pauses (the `_after_locks` seam). A writer on a
second connection then writes a row pointing at the concept or trophy group and commits. Its foreign-key check runs
at commit and needs a key-share lock on the parent, so it waits behind the delete; the test waits until Postgres
reports it blocked, then lets the delete count and finish. The delete did not see the uncommitted row, so it goes
ahead, and the writer's commit then fails. Nothing that was saved is lost: the writer is told, and its row is not
left behind pointing at nothing.

The opposite order (the writer commits first) is a plain refusal, covered in `test_concept_merge.py`.
"""

import threading

import pytest
from django.db import IntegrityError, transaction

from tests import concurrency
from tests.factories import (
    ConceptFactory, ConceptTrophyGroupFactory, GameFactory, ProfileFactory, StageFactory, UserConceptRatingFactory,
)
from trophies.models import Concept, ConceptTrophyGroup, Game, Stage, UserConceptRating
from trophies.services import concept_merge

pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)


@pytest.fixture
def paused_delete(monkeypatch):
    """Start `guarded_delete(obj)` on its own connection and hold it once its locks are taken."""
    locked, release = threading.Event(), threading.Event()

    def hold(obj):
        locked.set()
        assert release.wait(concurrency.JOIN_SECONDS), 'the test never released the delete'

    monkeypatch.setattr(concept_merge, '_after_locks', hold)

    def start(obj):
        deleter = concurrency.start(lambda: concept_merge.guarded_delete(obj), 'deleter')
        assert locked.wait(concurrency.JOIN_SECONDS), 'the delete never took its locks'
        return deleter, release

    return start


def _race(paused_delete, target, write):
    deleter, release = paused_delete(target)

    def committed_write():
        with transaction.atomic():
            write()

    writer = concurrency.start(committed_write, 'writer')
    writer.wait_until_blocked()
    release.set()

    deleter.finish()
    with pytest.raises(IntegrityError):
        writer.finish()


def test_a_rating_committed_against_a_concept_being_deleted_fails_instead_of_vanishing(paused_delete):
    concept = ConceptFactory()
    profile = ProfileFactory()

    _race(paused_delete, concept, lambda: UserConceptRatingFactory(profile=profile, concept=concept))

    assert not Concept.objects.filter(pk=concept.pk).exists()
    assert not UserConceptRating.objects.filter(profile=profile).exists()


def test_a_game_attached_to_a_concept_being_deleted_keeps_its_old_concept(paused_delete):
    concept, home = ConceptFactory(), ConceptFactory()
    game = GameFactory(concept=home)

    _race(paused_delete, concept, lambda: Game.objects.filter(pk=game.pk).update(concept_id=concept.pk))

    game.refresh_from_db()
    assert game.concept_id == home.pk
    assert not Concept.objects.filter(pk=concept.pk).exists()


def test_a_trophy_group_added_to_a_concept_being_deleted_fails(paused_delete):
    concept = ConceptFactory()

    _race(paused_delete, concept, lambda: ConceptTrophyGroup.objects.create(
        concept_id=concept.pk, trophy_group_id='001', display_name='DLC'))

    assert not ConceptTrophyGroup.objects.filter(trophy_group_id='001', display_name='DLC').exists()


def test_a_badge_stage_given_a_trophy_group_being_deleted_fails(paused_delete):
    group = ConceptTrophyGroupFactory(trophy_group_id='001', display_name='DLC')
    stage = StageFactory()

    _race(paused_delete, group, lambda: Stage.objects.get(pk=stage.pk).trophy_groups.add(group.pk))

    assert not ConceptTrophyGroup.objects.filter(pk=group.pk).exists()
    assert Concept.objects.filter(pk=group.concept_id).exists(), 'only the group was being deleted'
    assert not Stage.trophy_groups.through.objects.filter(stage_id=stage.pk).exists()


def test_a_rating_of_a_trophy_group_being_deleted_fails(paused_delete):
    group = ConceptTrophyGroupFactory(trophy_group_id='001', display_name='DLC')
    profile = ProfileFactory()

    _race(paused_delete, group, lambda: UserConceptRatingFactory(
        profile=profile, concept=group.concept, concept_trophy_group=group))

    assert not UserConceptRating.objects.filter(profile=profile).exists()


def test_a_badge_stage_given_a_trophy_group_of_a_concept_being_deleted_fails(paused_delete):
    """The writer points only at the trophy group, not the concept, so the concept's lock alone would not stop
    it: this is what the delete's trophy-group locks are for. Without them the stage row would commit after the
    count and the cascade would remove it silently."""
    group = ConceptTrophyGroupFactory()
    stage = StageFactory()

    _race(paused_delete, group.concept, lambda: Stage.objects.get(pk=stage.pk).trophy_groups.add(group.pk))

    assert not Concept.objects.filter(pk=group.concept_id).exists()
    assert not Stage.trophy_groups.through.objects.filter(stage_id=stage.pk).exists()
