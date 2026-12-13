"""A merge racing other work on a second connection, with real commits: the approved scenario matrix.

Two stagings:

- `_while_merging`: the merge has taken every lock and waits (the `_after_locks` seam). The other side starts, the
  test waits until Postgres reports it blocked, and then the merge is let go.
- `_merge_behind`: the other side has done its work and not committed. The merge starts, is seen to block, and then
  the other side commits.

What must hold everywhere: nothing saved is lost, and no two participating operations deadlock. A writer that does not
take part (`hold_concept`) may be refused by the database, visibly; the tests say so where that is the case.

These prove the interleavings written here, not every possible one.
"""

import threading

import pytest
from django.db import IntegrityError, OperationalError, connection, transaction
from django.urls import reverse
from rest_framework.test import APIClient

from gamelists.models import GameList, GameListItem
from gamelists.services import game_list_service
from tests import concurrency
from tests.factories import (
    ConceptFactory, ConceptTrophyGroupFactory, GameFactory, IGDBMatchFactory, ProfileFactory, ReviewFactory, StageFactory,
    TrophyFactory, TrophyGroupFactory, UserConceptRatingFactory, UserFactory,
)
from trophies.models import (
    BlurbReport, Concept, ConceptJoinReview, ConceptTrophyGroup, Game, ModerationAction, Review, Roadmap,
    RoadmapEditLock, Stage, UserConceptRating,
)
from trophies.services import (
    catalogue_locks, checked_merge, concept_anchor_service, concept_merge, moderation_service, review_service,
)
from trophies.services.concept_trophy_group_service import ConceptTrophyGroupService
from trophies.services.curated_group_service import Pack, apply_split
from trophies.services.roadmap_merge_service import merge_branch
from trophies.services.roadmap_service import RoadmapService
from trophies.util_modules.db_errors import lock_error

pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)


# --- staging -------------------------------------------------------------------------------------------------------


class Pause:
    """Hold one thread at a point until the test says go. Only the first to arrive is held."""

    def __init__(self):
        self._reached, self._released = threading.Event(), threading.Event()
        self._used = False

    def here(self, *_):
        if self._used:
            return
        self._used = True
        self._reached.set()
        assert self._released.wait(concurrency.JOIN_SECONDS), 'the test never let this thread go on'

    def wait(self):
        assert self._reached.wait(concurrency.JOIN_SECONDS), 'the thread never reached its pause'

    def release(self):
        self._released.set()


@pytest.fixture
def paused_merge(monkeypatch):
    """Start a merge of `doomed` into `survivor` and hold it under its locks. Returns `(worker, pause)`."""
    def start(survivor, doomed):
        pause = Pause()
        monkeypatch.setattr(checked_merge, '_after_locks', pause.here)
        merger = concurrency.start(lambda: _merge(survivor, doomed), 'merge')
        pause.wait()
        return merger, pause
    return start


def _merge(survivor, doomed):
    return survivor.merge_in(doomed, source='command')


def _while_merging(paused_merge, survivor, doomed, work):
    """Run `work` against a merge that holds its locks, and see it wait. Returns its worker, not yet collected."""
    merger, pause = paused_merge(survivor, doomed)
    other = concurrency.start(work, 'other')
    other.wait_until_blocked()
    pause.release()
    assert merger.finish() is True
    return other


def _merge_behind(work, survivor, doomed):
    """Run `work` and leave it uncommitted, start the merge, see it wait, commit. Returns the merge's worker."""
    pause = Pause()

    def uncommitted():
        with transaction.atomic():
            work()
            pause.here()

    other = concurrency.start(uncommitted, 'other')
    pause.wait()
    merger = concurrency.start(lambda: _merge(survivor, doomed), 'merge')
    merger.wait_until_blocked()
    pause.release()
    other.finish()
    return merger


def _outcomes(*workers):
    """What each worker ended with: None, or the database error it was refused with."""
    outcomes = []
    for worker in workers:
        try:
            worker.finish()
            outcomes.append(None)
        except (IntegrityError, OperationalError) as exc:
            outcomes.append(exc)
    return outcomes


def _pair():
    survivor, doomed = ConceptFactory(), ConceptFactory()
    return (survivor, ConceptTrophyGroupFactory(concept=survivor, trophy_group_id='default'),
            doomed, ConceptTrophyGroupFactory(concept=doomed, trophy_group_id='default'))


def _gone(concept):
    return not Concept.objects.filter(pk=concept.pk).exists()


# --- the foreign keys all of this depends on ------------------------------------------------------------------------


def test_every_foreign_key_to_a_concept_or_trophy_group_is_checked_at_commit():
    """A writer that skips `hold_concept` is stopped by its foreign-key check, which must exist, and must run at
    commit: that is what makes it wait for a merge instead of passing before the merge starts."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT conrelid::regclass::text, conname, condeferrable AND condeferred AND convalidated
            FROM pg_constraint
            WHERE contype = 'f' AND confrelid IN (%s::regclass, %s::regclass)""",
                       [Concept._meta.db_table, ConceptTrophyGroup._meta.db_table])
        keys = cursor.fetchall()
    assert not [(table, name) for table, name, deferred in keys if not deferred]

    in_database = {table.strip('"') for table, *_ in keys}
    in_models = {relation.related_model._meta.db_table
                 for model in (Concept, ConceptTrophyGroup)
                 for relation in model._meta.get_fields(include_hidden=True)
                 if relation.auto_created and not relation.concrete and not relation.many_to_many}
    assert in_models, 'no relationship found: this test has stopped looking'
    assert not in_models - in_database, 'a relationship has no foreign key in the database'


# --- 1. merges that overlap -----------------------------------------------------------------------------------------


def test_a_merge_of_the_survivor_waits_and_takes_everything_along(paused_merge):
    x, y, z = ConceptFactory(), ConceptFactory(), ConceptFactory()
    on_x, on_y = UserConceptRatingFactory(concept=x), UserConceptRatingFactory(concept=y)
    assert _while_merging(paused_merge, y, x, lambda: _merge(z, y)).finish() is True
    assert set(UserConceptRating.objects.filter(concept=z)) == {on_x, on_y}
    assert _gone(x) and _gone(y)


def test_a_merge_into_a_concept_that_was_just_merged_away_is_refused(paused_merge):
    x, y, z = ConceptFactory(), ConceptFactory(), ConceptFactory()
    on_x, on_y = UserConceptRatingFactory(concept=x), UserConceptRatingFactory(concept=y)
    other = _while_merging(paused_merge, z, y, lambda: _merge(y, x))
    with pytest.raises(checked_merge.MergeError):
        other.finish()
    assert list(UserConceptRating.objects.filter(concept=x)) == [on_x]
    assert list(UserConceptRating.objects.filter(concept=z)) == [on_y]


def test_merging_two_concepts_into_each_other_keeps_one(paused_merge):
    a, b = ConceptFactory(), ConceptFactory()
    other = _while_merging(paused_merge, a, b, lambda: _merge(b, a))
    with pytest.raises(checked_merge.MergeError):
        other.finish()
    assert not _gone(a) and _gone(b)


# --- 2 and 3. a new row onto the doomed concept ---------------------------------------------------------------------


def test_a_writer_that_holds_the_concept_waits_then_learns_it_is_gone(paused_merge):
    survivor, _, doomed, _ = _pair()

    def write():
        with transaction.atomic():
            return concept_merge.hold_concept(doomed.pk)

    assert _while_merging(paused_merge, survivor, doomed, write).finish() is False


def test_syncing_the_trophy_groups_of_a_concept_being_merged_away_writes_nothing(paused_merge):
    survivor, _, doomed, _ = _pair()
    _while_merging(paused_merge, survivor, doomed,
                   lambda: ConceptTrophyGroupService.sync_for_concept(doomed)).finish()
    assert ConceptTrophyGroup.objects.get().concept_id == survivor.pk


def test_a_writer_that_does_not_is_refused_at_commit(paused_merge):
    survivor, _, doomed, _ = _pair()
    profile = ProfileFactory()

    def write():
        with transaction.atomic():
            UserConceptRatingFactory(profile=profile, concept=doomed)

    with pytest.raises(IntegrityError):
        _while_merging(paused_merge, survivor, doomed, write).finish()
    assert not UserConceptRating.objects.filter(profile=profile).exists()


def test_a_row_whose_writer_was_first_is_moved():
    survivor, _, doomed, _ = _pair()
    profile = ProfileFactory()

    def write():
        assert concept_merge.hold_concept(doomed.pk)
        UserConceptRatingFactory(profile=profile, concept=doomed)

    assert _merge_behind(write, survivor, doomed).finish() is True
    assert UserConceptRating.objects.get(profile=profile).concept_id == survivor.pk


# --- 4. the same hunter writing on the survivor ---------------------------------------------------------------------


@pytest.fixture
def anyone_may_rate(monkeypatch):
    for gate in ('can_rate_group', 'can_review_group'):
        monkeypatch.setattr(ConceptTrophyGroupService, gate, staticmethod(lambda *args: (True, None)))


def _rate(profile, concept):
    client = APIClient()
    client.force_authenticate(user=profile.user)
    return client.post(
        reverse('api:rating-group-rate', kwargs={'concept_id': concept.pk, 'group_id': 'default'}),
        {'recommendation': 'worth_it', 'difficulty': 4, 'grindiness': 4, 'hours_to_platinum': 40, 'fun_ranking': 4,
         'overall_rating': 4.0}, format='json', HTTP_CF_RAY='test')


def test_rating_the_survivor_during_a_merge_updates_the_rating_that_moved(paused_merge, anyone_may_rate):
    """Without `hold_concept` the hunter ends with two ratings of one game."""
    survivor, _, doomed, _ = _pair()
    profile = ProfileFactory()
    moved = UserConceptRatingFactory(profile=profile, concept=doomed, blurb='Worth every hour.', difficulty=9)

    response = _while_merging(paused_merge, survivor, doomed, lambda: _rate(profile, survivor)).finish()

    assert response.status_code == 200, response.data
    rating = UserConceptRating.objects.get(profile=profile)
    assert (rating.pk, rating.concept_id, rating.difficulty) == (moved.pk, survivor.pk, 4)
    assert rating.blurb == 'Worth every hour.', 'a rating that does not mention the quick take must not erase it'


def test_rating_a_concept_that_was_just_merged_away_says_not_found(paused_merge, anyone_may_rate):
    survivor, _, doomed, _ = _pair()
    profile = ProfileFactory()
    response = _while_merging(paused_merge, survivor, doomed, lambda: _rate(profile, doomed)).finish()
    assert response.status_code == 404
    assert not UserConceptRating.objects.filter(profile=profile).exists()


def test_the_base_group_made_for_a_first_rating_waits_for_a_merge(paused_merge):
    """The concept has no groups yet, and the merge is bringing one."""
    survivor, doomed = ConceptFactory(), ConceptFactory()
    arriving = ConceptTrophyGroupFactory(concept=doomed, trophy_group_id='default')
    other = _while_merging(paused_merge, survivor, doomed,
                           lambda: ConceptTrophyGroupService.ensure_base_group(survivor))
    assert other.finish() == arriving
    assert _gone(doomed)


def test_reviewing_the_survivor_during_a_merge_finds_the_review_that_moved(paused_merge, anyone_may_rate):
    survivor, kept_group, doomed, doomed_group = _pair()
    profile = ProfileFactory()
    moved = ReviewFactory(profile=profile, concept=doomed, concept_trophy_group=doomed_group)

    review, error = _while_merging(paused_merge, survivor, doomed, lambda: review_service.ReviewService.create_review(
        profile, survivor, kept_group, 'A fine game. ' * 10, True)).finish()

    assert review is None and 'already reviewed' in error
    assert Review.objects.get(profile=profile).pk == moved.pk


def test_opening_the_survivors_roadmap_during_a_merge_opens_the_one_that_moved(paused_merge):
    survivor, _, doomed, doomed_group = _pair()
    moved = Roadmap.objects.create(concept=doomed, concept_trophy_group=doomed_group, introduction='Start here.')
    opened = _while_merging(paused_merge, survivor, doomed,
                            lambda: RoadmapService.get_roadmap_for_editor(survivor)).finish()
    assert opened.pk == moved.pk
    assert Roadmap.objects.count() == 1


def _editing(roadmap):
    author = ProfileFactory(roadmap_role='editor')
    return author, RoadmapEditLock.objects.create(roadmap=roadmap, holder=author)


def test_saving_a_roadmap_during_a_merge_saves_the_one_that_moved(paused_merge):
    """Its trophy group is a duplicate, so the roadmap is on another group by the time the save gets its lock."""
    survivor, kept_group, doomed, doomed_group = _pair()
    roadmap = Roadmap.objects.create(concept=doomed, concept_trophy_group=doomed_group, introduction='Start here.')
    author, edit = _editing(roadmap)
    _while_merging(paused_merge, survivor, doomed, lambda: merge_branch(edit, author)).finish()
    roadmap.refresh_from_db()
    assert (roadmap.concept_id, roadmap.concept_trophy_group_id) == (survivor.pk, kept_group.pk)


def test_saving_a_roadmap_takes_no_lock_on_its_trophy_group():
    """The merge takes the group first and the roadmap after it. A save holding the roadmap and wanting the group is
    the other half of a deadlock."""
    _, _, concept, group = _pair()
    author, edit = _editing(Roadmap.objects.create(concept=concept, concept_trophy_group=group))
    with transaction.atomic():
        ConceptTrophyGroup.objects.select_for_update().get(pk=group.pk)
        concurrency.start(lambda: merge_branch(edit, author), 'save').finish()


def test_a_writer_that_skips_the_hold_can_deadlock_and_still_loses_nothing_saved(paused_merge):
    """The merge is about to move a hunter's review onto the survivor, where code that does not hold the concept has
    just inserted one for the same hunter. Each then waits for the other, and Postgres ends one of them."""
    survivor, kept_group, doomed, doomed_group = _pair()
    profile = ProfileFactory()
    saved = ReviewFactory(profile=profile, concept=doomed, concept_trophy_group=doomed_group)
    merger, merge_pause = paused_merge(survivor, doomed)
    insert_pause = Pause()

    def write():
        with transaction.atomic():
            ReviewFactory(profile=profile, concept=survivor, concept_trophy_group=kept_group)
            insert_pause.here()

    writer = concurrency.start(write, 'writer')
    insert_pause.wait()
    merge_pause.release()           # the merge moves its review onto the writer's uncommitted key, and waits for it
    merger.wait_until_blocked()
    insert_pause.release()          # the writer's foreign-key check waits for the merge

    outcomes = _outcomes(merger, writer)
    assert outcomes.count(None) == 1, f'exactly one side gives way: {outcomes}'
    assert Review.objects.filter(pk=saved.pk).exists(), 'the review that was already saved is never the one lost'


# --- 5. a row that points only at a doomed trophy group -------------------------------------------------------------


def test_a_badge_stage_given_a_trophy_group_that_is_being_merged_away_fails(paused_merge):
    """The concept's lock does not stop this writer. The locks on the doomed concept's trophy groups do."""
    survivor, _, doomed, doomed_group = _pair()
    stage = StageFactory()

    def write():
        with transaction.atomic():
            Stage.objects.get(pk=stage.pk).trophy_groups.add(doomed_group.pk)

    with pytest.raises(IntegrityError):
        _while_merging(paused_merge, survivor, doomed, write).finish()
    assert not Stage.trophy_groups.through.objects.filter(stage_id=stage.pk).exists()


def test_a_badge_stage_given_that_group_but_not_saved_in_time_is_refused_too():
    """Its foreign key locks nothing until it commits, so the merge neither sees the row nor waits for it."""
    survivor, _, doomed, doomed_group = _pair()
    stage, pause = StageFactory(), Pause()

    def write():
        with transaction.atomic():
            Stage.objects.get(pk=stage.pk).trophy_groups.add(doomed_group.pk)
            pause.here()

    writer = concurrency.start(write, 'writer')
    pause.wait()
    assert _merge(survivor, doomed) is True
    pause.release()
    with pytest.raises(IntegrityError):
        writer.finish()
    assert not Stage.trophy_groups.through.objects.filter(stage_id=stage.pk).exists()


# --- 6. an edit to a row being moved or dropped ---------------------------------------------------------------------


def _edit(rating, **fields):
    return lambda: UserConceptRating.objects.filter(pk=rating.pk).update(**fields)


@pytest.mark.parametrize('order', ['merge first', 'edit first'])
def test_an_edit_to_a_moved_rating_is_kept(paused_merge, order):
    survivor, _, doomed, _ = _pair()
    rating = UserConceptRatingFactory(concept=doomed, difficulty=3)
    if order == 'merge first':
        assert _while_merging(paused_merge, survivor, doomed, _edit(rating, difficulty=8)).finish() == 1
    else:
        assert _merge_behind(_edit(rating, difficulty=8), survivor, doomed).finish() is True
    rating.refresh_from_db()
    assert (rating.concept_id, rating.difficulty) == (survivor.pk, 8)


def _duplicate_ratings():
    survivor, _, doomed, _ = _pair()
    profile = ProfileFactory()
    return (survivor, doomed, UserConceptRatingFactory(profile=profile, concept=survivor),
            UserConceptRatingFactory(profile=profile, concept=doomed))


def test_words_written_on_a_duplicate_just_before_it_is_judged_refuse_the_merge():
    survivor, doomed, _, duplicate = _duplicate_ratings()
    merger = _merge_behind(_edit(duplicate, blurb='Changed my mind.'), survivor, doomed)
    with pytest.raises(checked_merge.MergeConflictError):
        merger.finish()
    duplicate.refresh_from_db()
    assert (duplicate.blurb, duplicate.concept_id) == ('Changed my mind.', doomed.pk)


def test_a_late_edit_to_a_dropped_duplicate_finds_no_row(paused_merge):
    survivor, doomed, kept, duplicate = _duplicate_ratings()
    assert _while_merging(paused_merge, survivor, doomed, _edit(duplicate, blurb='Too late.')).finish() == 0
    assert list(UserConceptRating.objects.all()) == [kept]


# --- 7. a row deleted by its owner ----------------------------------------------------------------------------------


@pytest.mark.parametrize('order', ['merge first', 'delete first'])
def test_a_rating_its_owner_deletes_stays_deleted(paused_merge, order):
    survivor, _, doomed, _ = _pair()
    rating = UserConceptRatingFactory(concept=doomed)

    def delete():
        return UserConceptRating.objects.filter(pk=rating.pk).delete()

    if order == 'merge first':
        _while_merging(paused_merge, survivor, doomed, delete).finish()
    else:
        assert _merge_behind(delete, survivor, doomed).finish() is True
    assert _gone(doomed)
    assert not UserConceptRating.objects.exists()


# --- 8. the other side of a membership deleted ----------------------------------------------------------------------


def test_a_stage_deleted_while_the_merge_is_moving_its_membership(paused_merge, monkeypatch):
    """The merge has given the stage the survivor, and the stage is deleted before the merge commits. Whichever side
    Postgres lets through, the other is undone whole."""
    survivor, _, doomed, _ = _pair()
    stage, rating = StageFactory(), UserConceptRatingFactory(concept=doomed)
    stage.concepts.add(doomed)
    moved = Pause()
    check = checked_merge._check_nothing_left

    def pause_then_check(concept):
        moved.here()
        check(concept)

    monkeypatch.setattr(checked_merge, '_check_nothing_left', pause_then_check)

    merger = concurrency.start(lambda: _merge(survivor, doomed), 'merge')
    moved.wait()
    deleter = concurrency.start(lambda: Stage.objects.filter(pk=stage.pk).delete(), 'deleter')
    deleter.wait_until_blocked()
    moved.release()

    merged, deleted = _outcomes(merger, deleter)
    assert merged is None or deleted is None, (merged, deleted)
    rating.refresh_from_db()
    assert _gone(doomed) is (merged is None)
    assert rating.concept_id == (survivor.pk if merged is None else doomed.pk)
    assert Stage.objects.filter(pk=stage.pk).exists() is (deleted is not None)


@pytest.mark.parametrize('taken_out', ['survivor', 'doomed'])
def test_a_concept_taken_out_of_a_stage_that_names_both_waits_for_the_merge(paused_merge, taken_out):
    """The stage keeps its place through the survivor's row, so that row is held too. Were it not, staff removing it
    mid-merge would leave the stage asking for nothing, with neither of them told."""
    survivor, _, doomed, _ = _pair()
    stage = StageFactory()
    stage.concepts.add(survivor, doomed)
    out = survivor if taken_out == 'survivor' else doomed
    _while_merging(paused_merge, survivor, doomed, lambda: stage.concepts.remove(out)).finish()
    assert _gone(doomed)
    assert list(stage.concepts.all()) == ([] if taken_out == 'survivor' else [survivor])


def test_a_trophy_group_taken_out_of_a_stage_waits_for_the_merge(paused_merge):
    survivor, kept_group, doomed, doomed_group = _pair()
    stage = StageFactory()
    stage.trophy_groups.add(kept_group, doomed_group)
    _while_merging(paused_merge, survivor, doomed, lambda: stage.trophy_groups.remove(kept_group)).finish()
    assert _gone(doomed)
    assert not stage.trophy_groups.exists()


def test_a_plan_of_several_moves_races_the_sync_of_one_of_its_games(monkeypatch):
    """Staff fold two concepts into one while sync moves one of those games elsewhere. Whichever is first, no game is
    lost, no concept keeps content without a game, and neither side deadlocks."""
    target, elsewhere, left, right = (ConceptFactory() for _ in range(4))
    first, second = GameFactory(concept=left), GameFactory(concept=right)
    ratings = [UserConceptRatingFactory(concept=left), UserConceptRatingFactory(concept=right)]
    pause = Pause()
    monkeypatch.setattr(checked_merge, '_after_locks', pause.here)
    plans = []

    def fold():
        def make_plan():
            plan = checked_merge.Plan()
            for game in Game.objects.filter(pk__in=[first.pk, second.pk]).exclude(concept=elsewhere).order_by('pk'):
                plan.move(game, target)
            plans.append(plan)
            return plan
        checked_merge.apply_plan(make_plan, source='admin')

    def sync():
        Game.objects.get(pk=second.pk).add_concept(Concept.objects.get(pk=elsewhere.pk))

    staff = concurrency.start(fold, 'staff')
    pause.wait()
    syncing = concurrency.start(sync, 'sync')
    syncing.wait_until_blocked()
    pause.release()
    staff.finish()
    syncing.finish()

    first.refresh_from_db()
    second.refresh_from_db()
    for rating in ratings:
        rating.refresh_from_db()
    assert (first.concept_id, second.concept_id) == (target.pk, elsewhere.pk)
    assert [rating.concept_id for rating in ratings] == [target.pk, target.pk]
    assert _gone(left) and _gone(right)
    assert len(plans) == 1


def test_a_game_left_behind_for_review_is_locked_before_the_concepts(monkeypatch):
    """Staff anchor a concept and one of its games goes to review instead, while sync moves that same game. The review
    points at the game, so the database locks it at commit: too late in the order unless the plan did it first."""
    source, target, elsewhere = (ConceptFactory() for _ in range(3))
    IGDBMatchFactory(concept=target, igdb_id=900)
    game = GameFactory(concept=source)
    pause = Pause()
    data = {'id': 900, 'name': 'Echo Valley'}
    monkeypatch.setattr(concept_anchor_service, '_staff_target_data', lambda *_: (900, data, 900, None))
    monkeypatch.setattr(concept_anchor_service.TargetPreparer, 'target', lambda *args, **kwargs: target)
    monkeypatch.setattr(concept_anchor_service, 'vet_join', lambda *_: (['trophy_count_mismatch'], {}))
    real = concept_anchor_service._record_flagged
    monkeypatch.setattr(concept_anchor_service, '_record_flagged',
                        lambda *args, **kwargs: (pause.here(), real(*args, **kwargs)))

    staff = concurrency.start(
        lambda: concept_anchor_service.anchor_concept_to_canonical(Concept.objects.get(pk=source.pk), 900), 'staff')
    pause.wait()
    sync = concurrency.start(
        lambda: Game.objects.get(pk=game.pk).add_concept(Concept.objects.get(pk=elsewhere.pk)), 'sync')
    sync.wait_until_blocked()
    pause.release()
    assert staff.finish()['flagged_count'] == 1
    sync.finish()

    game.refresh_from_db()
    assert game.concept_id == elsewhere.pk and _gone(source)
    assert ConceptJoinReview.objects.get(game=game).proposed_concept_id == target.pk


def test_a_plan_overtaken_by_the_sync_of_one_of_its_games_is_made_again():
    target, elsewhere, left, right = (ConceptFactory() for _ in range(4))
    first, second = GameFactory(concept=left), GameFactory(concept=right)
    ratings = [UserConceptRatingFactory(concept=left), UserConceptRatingFactory(concept=right)]
    plans, pause = [], Pause()

    def sync():
        with transaction.atomic():
            Game.objects.get(pk=second.pk).add_concept(Concept.objects.get(pk=elsewhere.pk))
            pause.here()

    def fold():
        def make_plan():
            plan = checked_merge.Plan()
            for game in Game.objects.filter(pk__in=[first.pk, second.pk]).exclude(concept=elsewhere).order_by('pk'):
                plan.move(game, target)
            plans.append(plan)
            return plan
        checked_merge.apply_plan(make_plan, source='admin')

    syncing = concurrency.start(sync, 'sync')
    pause.wait()
    staff = concurrency.start(fold, 'staff')
    staff.wait_until_blocked()
    pause.release()
    syncing.finish()
    staff.finish()

    first.refresh_from_db()
    second.refresh_from_db()
    for rating in ratings:
        rating.refresh_from_db()
    assert (first.concept_id, second.concept_id) == (target.pk, elsewhere.pk)
    assert [rating.concept_id for rating in ratings] == [target.pk, elsewhere.pk]
    assert [len(plan.moves) for plan in plans] == [2, 1]
    assert _gone(left) and _gone(right)


# --- 9. game lists --------------------------------------------------------------------------------------------------


def _list(owner, *concepts):
    game_list = game_list_service.create_list(owner, name='Backlog')
    for concept in concepts:
        game_list_service.add_concept(game_list, owner, concept)
    return game_list


def _positions(game_list):
    return list(GameListItem.objects.filter(game_list=game_list).order_by('position')
                .values_list('concept_id', 'position'))


def test_adding_to_a_list_during_a_merge_in_it_keeps_its_order_and_count(paused_merge):
    survivor, doomed, extra, owner = ConceptFactory(), ConceptFactory(), ConceptFactory(), ProfileFactory()
    game_list = _list(owner, survivor, doomed)
    _while_merging(paused_merge, survivor, doomed,
                   lambda: game_list_service.add_concept(game_list, owner, extra)).finish()
    game_list.refresh_from_db()
    assert _positions(game_list) == [(survivor.pk, 0), (extra.pk, 1)]
    assert game_list.game_count == 2


def test_adding_the_survivor_to_a_list_holding_the_doomed_concept_never_deadlocks(monkeypatch):
    """The pair that used to: the add held the list and wanted the concept, the merge the reverse. So the merge is
    held where it has the concepts and not yet the lists."""
    survivor, doomed, owner = ConceptFactory(), ConceptFactory(), ProfileFactory()
    game_list = _list(owner, doomed)
    pause, lock_rows = Pause(), checked_merge._lock_rows

    def pause_then_lock(*args, **kwargs):
        pause.here()
        lock_rows(*args, **kwargs)

    monkeypatch.setattr(checked_merge, '_lock_rows', pause_then_lock)
    merger = concurrency.start(lambda: _merge(survivor, doomed), 'merge')
    pause.wait()
    other = concurrency.start(lambda: game_list_service.add_concept(game_list, owner, survivor), 'add')
    other.wait_until_blocked()
    pause.release()
    assert merger.finish() is True
    with pytest.raises(game_list_service.ListError, match='already on this list'):
        other.finish()
    assert _positions(game_list) == [(survivor.pk, 0)]


def test_adding_the_doomed_concept_during_the_merge_is_turned_away(paused_merge):
    survivor, doomed, owner = ConceptFactory(), ConceptFactory(), ProfileFactory()
    game_list = _list(owner, survivor)
    other = _while_merging(paused_merge, survivor, doomed,
                           lambda: game_list_service.add_concept(game_list, owner, doomed))
    with pytest.raises(game_list_service.ListError, match='could not be found'):
        other.finish()
    assert _positions(game_list) == [(survivor.pk, 0)]


def test_a_merge_behind_an_uncommitted_add_waits_and_folds_it_in():
    survivor, doomed, owner = ConceptFactory(), ConceptFactory(), ProfileFactory()
    game_list = _list(owner, survivor)
    merger = _merge_behind(lambda: game_list_service.add_concept(game_list, owner, doomed), survivor, doomed)
    assert merger.finish() is True
    assert _positions(game_list) == [(survivor.pk, 0)]
    assert GameList.objects.get(pk=game_list.pk).game_count == 1


# --- 10. moderation -------------------------------------------------------------------------------------------------


def _reported(rating):
    return BlurbReport.objects.create(rating=rating, reporter=ProfileFactory(), reason='spam')


@pytest.mark.parametrize('order', ['merge first', 'hide first'])
@pytest.mark.parametrize('route', ['report', 'proactive'])
def test_a_quick_take_hidden_during_a_merge_is_moved_and_hidden(paused_merge, order, route):
    survivor, _, doomed, _ = _pair()
    rating, moderator = UserConceptRatingFactory(concept=doomed, blurb='Rude words.'), UserFactory()
    report = _reported(rating)

    def hide():
        if route == 'report':
            moderation_service.hide_blurb(report, moderator, 'Against the rules.')
        else:
            moderation_service.hide_blurb_without_a_report(rating, moderator, 'Against the rules.')

    if order == 'merge first':
        _while_merging(paused_merge, survivor, doomed, hide).finish()
    else:
        assert _merge_behind(hide, survivor, doomed).finish() is True
    rating.refresh_from_db()
    assert (rating.concept_id, rating.blurb_hidden) == (survivor.pk, True)
    assert ModerationAction.objects.get().target_id == rating.pk


def test_moderation_never_waits_for_a_concept():
    """It used to lock the concept after the rating, against the merge's order. Here another connection holds the
    concept throughout, and every decision goes through without waiting."""
    rating, moderator = UserConceptRatingFactory(blurb='Rude words.'), UserFactory()
    report = _reported(rating)
    pause = Pause()

    def hold():
        with transaction.atomic():
            Concept.objects.select_for_update().get(pk=rating.concept_id)
            pause.here()

    def undo():
        moderation_service.reverse_action(ModerationAction.objects.latest('pk'), moderator, 'Fine after all.')

    def hide_again():
        moderation_service.hide_blurb_without_a_report(rating, moderator, 'On reflection, no.')

    holder = concurrency.start(hold, 'holder')
    pause.wait()
    for decide in (lambda: moderation_service.hide_blurb(report, moderator, 'Against the rules.'), undo, hide_again):
        concurrency.start(decide, 'moderator').finish()
    pause.release()
    holder.finish()
    assert ModerationAction.objects.count() == 3


def test_history_cannot_be_written_for_a_rating_that_is_being_dropped(paused_merge, monkeypatch):
    """The log names a rating by plain id, so no foreign key would catch an entry about a rating that is gone: the
    moderator waits for the merge on the rating itself, and is told it no longer exists."""
    survivor, doomed, _, duplicate = _duplicate_ratings()
    moderator = UserFactory()
    other = _while_merging(paused_merge, survivor, doomed, lambda: moderation_service.hide_blurb_without_a_report(
        duplicate, moderator, 'Against the rules.'))
    with pytest.raises(moderation_service.ModerationError, match='no longer exists'):
        other.finish()
    assert not ModerationAction.objects.exists()


def test_the_rating_that_stays_is_held_until_its_duplicate_is_settled(paused_merge):
    """The merge reads the survivor's rating to judge the pair and may copy an answer onto it. Moderation does not hold
    the concept, so the lock on that row is all that keeps it still meanwhile."""
    survivor, doomed, kept, duplicate = _duplicate_ratings()
    UserConceptRating.objects.filter(pk=kept.pk).update(blurb='Mine')
    other = _while_merging(paused_merge, survivor, doomed, lambda: moderation_service.hide_blurb_without_a_report(
        kept, UserFactory(), 'Against the rules.'))
    other.finish()
    kept.refresh_from_db()
    assert kept.blurb_hidden and not UserConceptRating.objects.filter(pk=duplicate.pk).exists()


@pytest.mark.parametrize('decision', ['dismiss', 'reopen'])
def test_history_being_written_protects_the_duplicate(decision):
    """The other order: the moderator holds the rating, so the merge waits, sees the decision, and is refused."""
    survivor, doomed, _, duplicate = _duplicate_ratings()
    report, moderator = _reported(duplicate), UserFactory()
    if decision == 'reopen':
        dismissed = moderation_service.dismiss_blurb_report(report, moderator, 'Nothing wrong with it.')

    def decide():
        if decision == 'dismiss':
            moderation_service.dismiss_blurb_report(report, moderator, 'Nothing wrong with it.')
        else:
            moderation_service.reverse_action(dismissed, moderator, 'Look again.')

    with pytest.raises(checked_merge.MergeConflictError):
        _merge_behind(decide, survivor, doomed).finish()
    assert UserConceptRating.objects.filter(pk=duplicate.pk).exists()


# --- 11. deletions --------------------------------------------------------------------------------------------------


def test_a_guarded_delete_of_a_concept_being_merged_away_finds_it_gone(paused_merge):
    survivor, _, doomed, _ = _pair()
    other = _while_merging(paused_merge, survivor, doomed, lambda: concept_merge.guarded_delete(doomed))
    with pytest.raises(Concept.DoesNotExist):
        other.finish()


def test_a_guarded_delete_of_the_survivor_sees_what_it_just_received(paused_merge):
    survivor, _, doomed, _ = _pair()
    UserConceptRatingFactory(concept=doomed)
    other = _while_merging(paused_merge, survivor, doomed, lambda: concept_merge.guarded_delete(survivor))
    with pytest.raises(concept_merge.DeletionRefused):
        other.finish()


def test_a_trophy_group_that_moved_in_a_merge_is_not_deleted_as_its_old_concepts(paused_merge):
    survivor, _, doomed, _ = _pair()
    group = ConceptTrophyGroupFactory(concept=doomed, trophy_group_id='pp001', display_name='Pack')
    other = _while_merging(paused_merge, survivor, doomed, lambda: concept_merge.guarded_delete(group))
    with pytest.raises(concept_merge.DeletionRefused):
        other.finish()
    group.refresh_from_db()
    assert group.concept_id == survivor.pk


def test_a_curated_split_waits_for_a_merge_into_its_concept(paused_merge):
    survivor, _, doomed, _ = _pair()
    game = GameFactory(concept=survivor)
    TrophyGroupFactory(game=game, trophy_group_id='default')
    for trophy_id in range(3):
        TrophyFactory(game=game, trophy_id=trophy_id, trophy_type='bronze', trophy_group_id='default')

    result = _while_merging(paused_merge, survivor, doomed, lambda: apply_split(
        game, [Pack(name='Extra pack', trophy_ids=(2,))], actor=None, reason='A pack of its own.')).finish()

    assert survivor.concept_trophy_groups.filter(trophy_group_id=result.group_ids['Extra pack']).exists()


def test_a_split_holds_its_concept_until_it_commits():
    concept = ConceptFactory()
    game = GameFactory(concept=concept)
    TrophyGroupFactory(game=game, trophy_group_id='default')
    for trophy_id in range(3):
        TrophyFactory(game=game, trophy_id=trophy_id, trophy_type='bronze', trophy_group_id='default')
    with transaction.atomic():
        apply_split(game, [Pack(name='Extra pack', trophy_ids=(2,))], actor=None, reason='A pack of its own.')
        held = {key for key, (_, mode) in catalogue_locks._ledger().held.items() if mode == catalogue_locks.UPDATE}
        assert ('trophies.Concept', concept.pk) in held


# --- a game changing concept ----------------------------------------------------------------------------------------


def test_two_workers_moving_one_game_lose_nothing(monkeypatch):
    """The second worker's copy of the game still names the old concept. It has to read it again under the lock."""
    old, first, second = ConceptFactory(), ConceptFactory(), ConceptFactory()
    game, rating = GameFactory(concept=old), UserConceptRatingFactory(concept=old)
    one_copy, two_copy = Game.objects.get(pk=game.pk), Game.objects.get(pk=game.pk)
    pause = Pause()
    monkeypatch.setattr(checked_merge, '_after_locks', pause.here)

    one = concurrency.start(lambda: one_copy.add_concept(first), 'one')
    pause.wait()
    two = concurrency.start(lambda: two_copy.add_concept(second), 'two')
    two.wait_until_blocked()
    pause.release()
    one.finish()
    two.finish()

    game.refresh_from_db()
    rating.refresh_from_db()
    assert (game.concept_id, rating.concept_id) == (second.pk, second.pk)
    assert _gone(old) and _gone(first)


def test_a_game_arriving_on_the_doomed_concept_stops_its_merge():
    survivor, _, doomed, _ = _pair()
    shared = ConceptFactory()
    game, _ = GameFactory(concept=shared), GameFactory(concept=shared)      # two, so moving one merges nothing itself
    merger = _merge_behind(lambda: Game.objects.get(pk=game.pk).add_concept(doomed), survivor, doomed)
    assert merger.finish() is False
    assert not _gone(doomed)


def test_a_title_id_added_during_a_merge_waits_for_it(paused_merge):
    """It used to give up after a second and a half."""
    survivor, _, doomed, _ = _pair()
    _while_merging(paused_merge, survivor, doomed, lambda: survivor.add_title_id('CUSA00001_00')).finish()
    survivor.refresh_from_db()
    assert 'CUSA00001_00' in survivor.title_ids


def test_a_title_id_that_cannot_get_its_lock_reports_a_lock_timeout(paused_merge):
    """As that, not as the retry library's own error, so the sync worker knows to queue the job again."""
    survivor, _, doomed, _ = _pair()
    merger, pause = paused_merge(survivor, doomed)

    def add():
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '200ms'")
        survivor.add_title_id('CUSA00001_00')

    with pytest.raises(OperationalError) as caught:
        concurrency.start(add, 'title id').finish()
    assert lock_error(caught.value) == 'Lock timeout'
    pause.release()
    merger.finish()
