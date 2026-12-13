"""The checked merge: what it refuses, what it drops, what its checks catch, and that a failure changes nothing.

What each relationship does in an ordinary merge is in `test_concept_absorb.py` and its neighbours. Merges racing
other connections are in `test_checked_merge_races.py`.
"""

import ast
import logging
from pathlib import Path

import pytest
from django.apps import apps
from django.core.cache import cache
from django.utils import timezone

from gamelists.models import LIST_TYPE_RANKED, GameList, GameListItem, GameListSection
from tests.factories import (
    CommentFactory, ConceptBundleFactory, ConceptFactory, ConceptTrophyGroupFactory, GameFactory,
    IGDBMatchFactory, ProfileFactory, ReviewFactory, StageFactory, UserConceptRatingFactory,
)
from trophies.models import (
    BlurbReport, Comment, Concept, ConceptTrophyGroup, Game, ModerationAction, Roadmap, RoadmapStep,
    UserConceptRating,
)
from trophies.services import checked_merge
from trophies.services.checked_merge import (
    RATING, MergeConflictError, MergeInvariantError, look_up_again_next_sync,
)
from trophies.services.concept_merge import COLLISION_RULE, CONCEPT, REGISTRY
from trophies.services.rating_service import RatingService

pytestmark = pytest.mark.django_db


def _snapshot():
    """Every row of every table a merge touches, whole, so "nothing changed" means nothing changed."""
    models = {Concept, Game, ConceptTrophyGroup, GameList, BlurbReport, RoadmapStep}
    for relation in REGISTRY:
        label, field = relation.key.rsplit('.', 1)
        model = apps.get_model(label)
        models.add(model)
        through = getattr(model._meta.get_field(field), 'remote_field', None)
        if through is not None and getattr(through, 'through', None) is not None:
            models.add(through.through)
    return {model._meta.label: sorted(model._base_manager.values_list(), key=lambda row: row[0]) for model in models}


def _pair():
    """A survivor and a doomed concept, each with its own base trophy group."""
    survivor, doomed = ConceptFactory(), ConceptFactory()
    return (survivor, ConceptTrophyGroupFactory(concept=survivor, trophy_group_id='default'),
            doomed, ConceptTrophyGroupFactory(concept=doomed, trophy_group_id='default'))


def _merge(survivor, doomed):
    return survivor.merge_in(doomed, source='command')


def test_every_collision_relationship_has_a_key_here():
    labels = {r.key.rsplit('.', 1)[0] for r in REGISTRY if r.disposition == COLLISION_RULE and r.target == CONCEPT}
    assert set(checked_merge._COLLISION_KEYS) == labels


# --- D-g1: ratings ----------------------------------------------------------------------------------------------


def _two_ratings(**doomed_fields):
    survivor, kept_group, doomed, doomed_group = _pair()
    profile = ProfileFactory()
    kept = UserConceptRatingFactory(profile=profile, concept=survivor, concept_trophy_group=kept_group, difficulty=3)
    duplicate = UserConceptRatingFactory(profile=profile, concept=doomed, concept_trophy_group=doomed_group,
                                         difficulty=9, **doomed_fields)
    return survivor, doomed, kept, duplicate


def test_a_duplicate_rating_holding_only_numbers_is_dropped_and_the_survivors_stand():
    survivor, doomed, kept, duplicate = _two_ratings()
    assert _merge(survivor, doomed)
    kept.refresh_from_db()
    assert kept.difficulty == 3
    assert not UserConceptRating.objects.filter(pk=duplicate.pk).exists()


def _report(rating):
    BlurbReport.objects.create(rating=rating, reporter=ProfileFactory(), reason='spam', status='dismissed')


def _moderated(rating):
    ModerationAction.objects.create(action='blurb_restored', reason='Fine after all.', target_id=rating.pk)


@pytest.mark.parametrize('fields, after', [
    ({'blurb': 'Brutal last boss.'}, None),
    ({'blurb_hidden': True}, None),
    ({}, _report),
    ({}, _moderated),
], ids=['quick take', 'hidden flag', 'handled report', 'moderation history'])
def test_a_duplicate_rating_with_anything_attached_refuses_the_merge(fields, after):
    survivor, doomed, kept, duplicate = _two_ratings(**fields)
    if after:
        after(duplicate)
    before = _snapshot()

    with pytest.raises(MergeConflictError) as refused:
        _merge(survivor, doomed)

    assert refused.value.conflicts == {'trophies.UserConceptRating': [duplicate.pk]}
    assert _snapshot() == before


def test_moderation_of_something_else_with_the_same_id_does_not_count():
    """`target_id` is a plain number shared by ratings, games and lists; only the action says which."""
    survivor, doomed, _, duplicate = _two_ratings()
    ModerationAction.objects.create(action='game_flag_dismissed', reason='No.', target_id=duplicate.pk)
    assert _merge(survivor, doomed)


def test_an_identical_quick_take_still_refuses():
    survivor, doomed, kept, _ = _two_ratings(blurb='Loved it.')
    UserConceptRating.objects.filter(pk=kept.pk).update(blurb='Loved it.')
    with pytest.raises(MergeConflictError):
        _merge(survivor, doomed)


def test_the_same_hunters_ratings_of_different_groups_do_not_collide():
    survivor, kept_group, doomed, _ = _pair()
    dlc = ConceptTrophyGroupFactory(concept=doomed, trophy_group_id='001')
    profile = ProfileFactory()
    UserConceptRatingFactory(profile=profile, concept=survivor, concept_trophy_group=kept_group, blurb='Base.')
    moved = UserConceptRatingFactory(profile=profile, concept=doomed, concept_trophy_group=dlc, blurb='DLC.')
    assert _merge(survivor, doomed)
    moved.refresh_from_db()
    assert (moved.concept_id, moved.blurb) == (survivor.pk, 'DLC.')


# --- D-g2: reviews are frozen -------------------------------------------------------------------------------------


def test_any_review_collision_refuses_even_a_deleted_one():
    survivor, kept_group, doomed, doomed_group = _pair()
    profile = ProfileFactory()
    ReviewFactory(profile=profile, concept=survivor, concept_trophy_group=kept_group)
    duplicate = ReviewFactory(profile=profile, concept=doomed, concept_trophy_group=doomed_group, is_deleted=True)
    with pytest.raises(MergeConflictError) as refused:
        _merge(survivor, doomed)
    assert refused.value.conflicts == {'trophies.Review': [duplicate.pk]}


# --- D-g3: roadmaps -----------------------------------------------------------------------------------------------


def _two_roadmaps():
    survivor, kept_group, doomed, doomed_group = _pair()
    return (survivor, doomed,
            Roadmap.objects.create(concept=survivor, concept_trophy_group=kept_group, introduction='Start here.'),
            Roadmap.objects.create(concept=doomed, concept_trophy_group=doomed_group))


def test_an_empty_roadmap_shell_is_dropped():
    survivor, doomed, kept, shell = _two_roadmaps()
    assert _merge(survivor, doomed)
    assert list(Roadmap.objects.values_list('pk', flat=True)) == [kept.pk]


@pytest.mark.parametrize('write', [
    lambda roadmap: Roadmap.objects.filter(pk=roadmap.pk).update(general_tips='Save often.'),
    lambda roadmap: RoadmapStep.objects.create(roadmap=roadmap, title='First', order=0),
], ids=['a written field', 'a step'])
def test_a_second_written_roadmap_refuses(write):
    survivor, doomed, _, second = _two_roadmaps()
    write(second)
    with pytest.raises(MergeConflictError) as refused:
        _merge(survivor, doomed)
    assert refused.value.conflicts == {'trophies.Roadmap': [second.pk]}


# --- D-g4: list entries -------------------------------------------------------------------------------------------


def _list_with_both(survivor, doomed, kept_note='', doomed_note='', **list_fields):
    game_list = GameList.objects.create(owner=ProfileFactory(), name='Backlog', game_count=3, **list_fields)
    kept = GameListItem.objects.create(game_list=game_list, concept=survivor, position=0, note=kept_note)
    duplicate = GameListItem.objects.create(game_list=game_list, concept=doomed, position=1, note=doomed_note)
    GameListItem.objects.create(game_list=game_list, concept=ConceptFactory(), position=2)
    return game_list, kept, duplicate


@pytest.mark.parametrize('kept_note, doomed_note, result', [
    ('', '', ''), ('Mine', '', 'Mine'), ('Same', 'Same', 'Same'), ('', 'Buy on sale', 'Buy on sale'),
])
def test_a_collection_entry_is_dropped_without_losing_a_note(kept_note, doomed_note, result):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    game_list, kept, duplicate = _list_with_both(survivor, doomed, kept_note, doomed_note)
    assert _merge(survivor, doomed)
    kept.refresh_from_db()
    game_list.refresh_from_db()
    assert (kept.note, kept.position, game_list.game_count) == (result, 0, 2)
    assert not GameListItem.objects.filter(pk=duplicate.pk).exists()
    assert sorted(game_list.items.values_list('position', flat=True)) == [0, 1]


def test_two_different_notes_refuse():
    survivor, doomed = ConceptFactory(), ConceptFactory()
    _, _, duplicate = _list_with_both(survivor, doomed, 'Mine', 'Other')
    with pytest.raises(MergeConflictError) as refused:
        _merge(survivor, doomed)
    assert refused.value.conflicts == {'gamelists.GameListItem': [duplicate.pk]}


def test_two_ranks_in_a_ranked_list_refuse():
    survivor, doomed = ConceptFactory(), ConceptFactory()
    _list_with_both(survivor, doomed, list_type=LIST_TYPE_RANKED)
    with pytest.raises(MergeConflictError):
        _merge(survivor, doomed)


def test_two_sections_refuse():
    survivor, doomed = ConceptFactory(), ConceptFactory()
    game_list, _, duplicate = _list_with_both(survivor, doomed)
    section = GameListSection.objects.create(game_list=game_list, name='To play', position=0)
    GameListItem.objects.filter(pk=duplicate.pk).update(section=section)
    with pytest.raises(MergeConflictError):
        _merge(survivor, doomed)


def test_a_refusal_names_every_conflict_at_once():
    survivor, doomed, _, rating = _two_ratings(blurb='Wild.')
    _, _, entry = _list_with_both(survivor, doomed, 'Mine', 'Other')
    with pytest.raises(MergeConflictError) as refused:
        _merge(survivor, doomed)
    assert refused.value.conflicts == {
        'trophies.UserConceptRating': [rating.pk], 'gamelists.GameListItem': [entry.pk]}
    assert 'Wild' not in str(refused.value)


# --- nothing to merge ---------------------------------------------------------------------------------------------


def test_nothing_happens_to_a_concept_with_games_a_merged_one_or_itself():
    survivor, doomed = ConceptFactory(), ConceptFactory()
    GameFactory(concept=doomed)
    comment = CommentFactory(concept=doomed)
    assert _merge(survivor, doomed) is False
    comment.refresh_from_db()
    assert comment.concept_id == doomed.pk

    assert _merge(survivor, survivor) is False

    gone = ConceptFactory()
    stale = Concept.objects.get(pk=gone.pk)
    assert _merge(survivor, gone) is True
    assert _merge(survivor, stale) is False


def test_merging_into_a_concept_that_is_gone_raises_and_keeps_the_other():
    survivor, doomed, other = ConceptFactory(), ConceptFactory(), ConceptFactory()
    stale = Concept.objects.get(pk=survivor.pk)
    assert _merge(other, survivor)
    with pytest.raises(checked_merge.MergeError):
        _merge(stale, doomed)
    assert Concept.objects.filter(pk=doomed.pk).exists()


def test_the_callers_older_copy_of_the_survivor_does_not_overwrite_newer_values():
    survivor, doomed = ConceptFactory(title_ids=['A']), ConceptFactory(title_ids=['C'])
    stale = Concept.objects.get(pk=survivor.pk)
    Concept.objects.filter(pk=survivor.pk).update(title_ids=['A', 'B'])
    assert _merge(stale, doomed)
    survivor.refresh_from_db()
    assert sorted(survivor.title_ids) == ['A', 'B', 'C']
    assert sorted(stale.title_ids) == ['A', 'B', 'C']


# --- the checks, and that a failure anywhere changes nothing ------------------------------------------------------


def _busy_game():
    """A game about to leave a concept that holds one of most things, for another that overlaps it."""
    survivor, kept_group, doomed, doomed_group = _pair()
    game = GameFactory(concept=doomed)
    profile = ProfileFactory()
    UserConceptRatingFactory(profile=profile, concept=survivor, concept_trophy_group=kept_group)
    UserConceptRatingFactory(profile=profile, concept=doomed, concept_trophy_group=doomed_group)
    UserConceptRatingFactory(concept=doomed, concept_trophy_group=doomed_group, blurb='Great.')
    ReviewFactory(concept=doomed, concept_trophy_group=doomed_group)
    Roadmap.objects.create(concept=doomed, concept_trophy_group=doomed_group, introduction='Start here.')
    CommentFactory(concept=doomed)
    IGDBMatchFactory(concept=doomed)
    StageFactory().concepts.add(doomed)
    StageFactory().trophy_groups.add(doomed_group)
    ConceptBundleFactory().concepts.add(doomed)
    _list_with_both(survivor, doomed, doomed_note='Buy on sale')
    return game, survivor, doomed


def test_the_busy_game_moves_cleanly_when_nothing_goes_wrong():
    """The failure tests below prove nothing unless this setup would otherwise merge."""
    game, survivor, doomed = _busy_game()
    game.add_concept(survivor)
    game.refresh_from_db()
    assert game.concept_id == survivor.pk
    assert not Concept.objects.filter(pk=doomed.pk).exists()


class Boom(Exception):
    pass


def _raise(*args, **kwargs):
    raise Boom


@pytest.mark.parametrize('target, name', [
    (checked_merge, '_lock_rows'),
    (checked_merge, '_judge'),
    (checked_merge, '_drop'),
    (Concept, 'absorb'),
    (checked_merge, '_check_nothing_left'),
    (checked_merge, '_check_everything_arrived'),
    (Concept, 'delete'),
    (checked_merge, '_invalidate_content_caches'),
], ids=lambda value: value if isinstance(value, str) else '')
def test_a_failure_at_any_step_leaves_everything_as_it_was(
        monkeypatch, django_capture_on_commit_callbacks, target, name):
    game, survivor, doomed = _busy_game()
    before = _snapshot()
    monkeypatch.setattr(target, name, _raise)

    with django_capture_on_commit_callbacks() as callbacks, pytest.raises(Boom):
        game.add_concept(survivor)

    assert _snapshot() == before
    assert callbacks == []
    assert game.concept_id == doomed.pk, 'the instance claims a move that was rolled back'


def test_a_failure_part_way_through_the_move_leaves_everything_as_it_was(monkeypatch):
    game, survivor, doomed = _busy_game()
    before = _snapshot()
    real_absorb = Concept.absorb

    def absorb_then_fail(self, other):
        real_absorb(self, other)
        raise Boom

    monkeypatch.setattr(Concept, 'absorb', absorb_then_fail)
    with pytest.raises(Boom):
        game.add_concept(survivor)
    assert _snapshot() == before


def _sabotage(monkeypatch, after_absorb):
    real_absorb = Concept.absorb

    def absorb(self, other):
        real_absorb(self, other)
        after_absorb(self, other)

    monkeypatch.setattr(Concept, 'absorb', absorb)


def test_a_row_the_move_forgot_stops_the_merge(monkeypatch):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    comment = CommentFactory(concept=doomed)
    _sabotage(monkeypatch, lambda kept, gone: Comment.objects.filter(pk=comment.pk).update(concept=gone))
    with pytest.raises(MergeInvariantError, match='still holds'):
        _merge(survivor, doomed)
    assert Concept.objects.filter(pk=doomed.pk).exists()


def test_a_row_the_move_lost_stops_the_merge_even_if_the_count_matches(monkeypatch):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    comment = CommentFactory(concept=doomed)

    def swap(kept, gone):
        Comment.objects.filter(pk=comment.pk).delete()
        CommentFactory(concept=kept)

    _sabotage(monkeypatch, swap)
    with pytest.raises(MergeInvariantError, match='did not arrive'):
        _merge(survivor, doomed)
    assert Comment.objects.filter(pk=comment.pk).exists()


def test_a_lost_badge_stage_stops_the_merge(monkeypatch):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    stage = StageFactory()
    stage.concepts.add(doomed)
    _sabotage(monkeypatch, lambda kept, gone: stage.concepts.remove(kept))
    with pytest.raises(MergeInvariantError, match='lost its membership'):
        _merge(survivor, doomed)


def test_an_igdb_match_the_survivor_needs_must_arrive(monkeypatch):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    match = IGDBMatchFactory(concept=doomed)
    _sabotage(monkeypatch, lambda kept, gone: type(match).objects.filter(pk=match.pk).update(concept=gone))
    with pytest.raises(MergeInvariantError, match='IGDBMatch'):
        _merge(survivor, doomed)


# --- reassigning a game -------------------------------------------------------------------------------------------


def test_a_refused_merge_leaves_the_game_on_its_old_concept():
    survivor, doomed, _, _ = _two_ratings(blurb='Brutal.')
    game = GameFactory(concept=doomed, concept_stale=True)
    with pytest.raises(MergeConflictError):
        game.add_concept(survivor)
    game.refresh_from_db()
    assert (game.concept_id, game.concept_stale) == (doomed.pk, True)


def test_a_stale_game_instance_moves_from_where_the_game_really_is():
    """Another worker moved the game after this instance was loaded. The concept it is on now is the one that may
    be left empty, not the one the instance remembers."""
    first, second, third = ConceptFactory(), ConceptFactory(), ConceptFactory()
    game = GameFactory(concept=first)
    stale = Game.objects.get(pk=game.pk)
    Game.objects.filter(pk=game.pk).update(concept=second)
    comment = CommentFactory(concept=second)

    stale.add_concept(third)

    comment.refresh_from_db()
    assert comment.concept_id == third.pk
    assert not Concept.objects.filter(pk=second.pk).exists()
    assert Concept.objects.filter(pk=first.pk).exists()


def test_a_concept_locked_since_the_instance_was_loaded_is_respected():
    home, target = ConceptFactory(), ConceptFactory()
    game = GameFactory(concept=home)
    stale = Game.objects.get(pk=game.pk)
    Game.objects.filter(pk=game.pk).update(concept_lock=True)

    stale.add_concept(target)
    game.refresh_from_db()
    assert game.concept_id == home.pk

    stale.add_concept(target, force=True)
    game.refresh_from_db()
    assert game.concept_id == target.pk


def test_caches_are_cleared_only_once_the_move_is_saved(django_capture_on_commit_callbacks):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    game = GameFactory(concept=doomed)
    keys = [f'game:imageurls:{game.np_communication_id}', f'concept:averages:{survivor.id}',
            f'comments:concept:{survivor.id}']
    for key in keys:
        cache.set(key, 'old')

    with django_capture_on_commit_callbacks() as callbacks:
        game.add_concept(survivor)
    assert [cache.get(key) for key in keys] == ['old'] * 3
    for callback in callbacks:
        callback()
    assert [cache.get(key) for key in keys] == [None] * 3


def test_a_failing_cache_clear_does_not_reach_the_caller(monkeypatch, caplog, django_capture_on_commit_callbacks):
    survivor, doomed = ConceptFactory(), ConceptFactory()
    game = GameFactory(concept=doomed)
    monkeypatch.setattr(RatingService, 'invalidate_cache', staticmethod(_raise))
    with caplog.at_level(logging.ERROR), django_capture_on_commit_callbacks(execute=True):
        game.add_concept(survivor)
    assert 'after-commit step failed' in caplog.text


# --- the log ------------------------------------------------------------------------------------------------------


def test_a_committed_merge_logs_what_moved_and_what_was_dropped(caplog, django_capture_on_commit_callbacks):
    survivor, doomed, _, duplicate = _two_ratings()
    CommentFactory(concept=doomed)
    with caplog.at_level(logging.INFO), django_capture_on_commit_callbacks() as callbacks:
        _merge(survivor, doomed)
    assert 'merge committed' not in caplog.text, 'logged before it was true'
    with caplog.at_level(logging.INFO):
        for callback in callbacks:
            callback()
    line = next(r.getMessage() for r in caplog.records if 'merge committed' in r.getMessage())
    assert 'command' in line and doomed.concept_id in line and survivor.concept_id in line
    assert "'trophies.Comment': 1" in line
    assert f"'trophies.UserConceptRating': [{duplicate.pk}]" in line


def test_a_refused_merge_logs_ids_and_no_words(caplog):
    survivor, doomed, _, duplicate = _two_ratings(blurb='Secretly terrible.')
    with caplog.at_level(logging.WARNING), pytest.raises(MergeConflictError):
        _merge(survivor, doomed)
    line = next(r.getMessage() for r in caplog.records if 'merge attempt refused' in r.getMessage())
    assert str(duplicate.pk) in line
    assert 'terrible' not in line and duplicate.profile.psn_username not in line


# --- what sync does about a failed move ------------------------------------------------------------------------------


def test_a_failed_move_is_looked_up_again_by_the_next_sync():
    game = GameFactory(concept=ConceptFactory())
    look_up_again_next_sync(game, MergeInvariantError('a bug'))
    game.refresh_from_db()
    assert game.concept_stale is True


def test_a_refused_move_is_not_until_staff_resolve_it():
    """It would only be refused again, every sync."""
    game = GameFactory(concept=ConceptFactory())
    survivor, doomed = ConceptFactory(), ConceptFactory()
    look_up_again_next_sync(game, MergeConflictError(survivor, doomed, {RATING: [1]}))
    game.refresh_from_db()
    assert game.concept_stale is False


def test_a_game_on_an_anchored_concept_is_not_marked():
    """Sync never moves it, so nothing would ever take the mark off again."""
    game = GameFactory(concept=ConceptFactory(anchor_migration_completed_at=timezone.now()))
    look_up_again_next_sync(game, RuntimeError('anything'))
    game.refresh_from_db()
    assert game.concept_stale is False


def _handlers(function, caught):
    """Source of the handlers for `caught` in the sync job. Read, not run: importing the worker module starts it."""
    tree = ast.parse(Path('trophies/token_keeper.py').read_text(encoding='utf-8'))
    job = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function)
    return [handler for node in ast.walk(job) if isinstance(node, ast.Try) for handler in node.handlers
            if handler.type is not None and ast.unparse(handler.type) == caught]


def test_the_title_sync_job_leaves_lost_locks_and_connections_to_the_worker_loop():
    """First thing in the job's own handler, before it counts progress: the loop queues the job again and the second
    run counts it, so counting here too would finish the hunter's sync early."""
    outer = max(_handlers('_job_sync_title_id', 'Exception'), key=lambda handler: handler.lineno
                if 'look_up_again_next_sync' in ast.unparse(handler) else 0)
    first = outer.body[0]
    assert ast.unparse(first.test) == 'is_transient(e)' and isinstance(first.body[-1], ast.Raise)
    assert 'increment_sync_progress' in ast.unparse(outer.body[1])
    assert 'look_up_again_next_sync(game, e)' in ast.unparse(outer)


def test_the_placement_inside_that_job_does_not_swallow_them_either():
    placement = next(handler for handler in _handlers('_job_sync_title_id', 'Exception')
                     if 'Failed to place concept-less Game' in ast.unparse(handler))
    first = placement.body[0]
    assert ast.unparse(first.test) == 'is_transient(e)' and isinstance(first.body[-1], ast.Raise)


def test_the_worker_loop_catches_every_class_a_lost_connection_can_arrive_as():
    (handler,) = _handlers('_run_jobs', 'RETRYABLE_CLASSES')
    source = ast.unparse(handler)
    assert 'lock_error(db_err)' in source and 'is_connection_error(db_err)' in source
    assert 'skip_counter=True' in source
