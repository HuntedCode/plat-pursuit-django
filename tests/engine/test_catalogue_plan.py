"""Moving several games in one operation: every IGDB call first, then one transaction under all the locks.

The fake IGDB below answers at the HTTP layer, so `IGDBService._request` runs for real. Under the test settings it
raises when a catalogue lock is held, which makes every test here also a test that its path makes no request then.
"""

import ast
import logging
import re
from io import StringIO
from pathlib import Path

import fakeredis
import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError

from tests.factories import (
    ConceptFactory, ConceptTrophyGroupFactory, GameFactory, IGDBMatchFactory, ProfileFactory, TrophyGroupFactory,
    UserConceptRatingFactory, UserFactory,
)
from trophies.models import (
    Concept, ConceptGenre, ConceptJoinReview, ConceptSplitEvent, Game, IGDBMatch, UserConceptRating,
)
from trophies.services import checked_merge, concept_anchor_service, join_review_service
from trophies.services.catalogue_locks import GAME, LockOrderError, lock, operation
from trophies.services.checked_merge import MergeConflictError, Plan, PlanStale, apply_plan
from trophies.services.concept_anchor_service import (
    TargetCollision, TargetPreparer, anchor_concept_to_canonical, anchor_game_to_canonical, find_target,
    place_concept_less_game, try_anchor_new_game,
)
from trophies.services.concept_merge import guarded_delete
from trophies.services.concept_split_service import ConceptSplitError, reverse_split, split_compilation
from trophies.services.igdb_service import IGDBService
from trophies.util_modules.db_errors import is_transient

pytestmark = pytest.mark.django_db

PS4, PS5 = 48, 167


class FakeIGDB:
    """IGDB's HTTP endpoint: `/games` by id from `games`, and nothing from any other endpoint."""

    def __init__(self):
        self.games = {}
        self.matches = {}       # game pk -> raw igdb id, for match_game
        self.requests = []

    def add(self, igdb_id, name, **fields):
        self.games[igdb_id] = {
            'id': igdb_id, 'name': name, 'slug': f'game-{igdb_id}', 'platforms': [{'id': PS4}, {'id': PS5}],
            'genres': [{'id': 12, 'name': 'Adventure', 'slug': 'adventure'}], **fields,
        }

    def post(self, url, data='', **kwargs):
        self.requests.append((url.rsplit('/', 1)[-1], data))
        found = re.search(r'where id = (\d+);', data)
        rows = [self.games[int(found[1])]] if url.endswith('/games') and found and int(found[1]) in self.games else []
        return _Response([dict(row) for row in rows])

    def match_game(self, game):
        raw_id = self.matches.get(game.pk)
        if raw_id is None:
            return None
        data = IGDBService.fetch_full_game_data(raw_id)
        return {
            'igdb_data': data, 'raw_igdb_id': raw_id, 'confidence': 1.0, 'match_method': 'exact_name',
            'canonical_igdb_id': IGDBService._resolve_canonical_igdb_id(data, raw_id),
            'trophy_group_title': IGDBService._extract_trophy_group_title(game),
        }


class _Response:
    ok, status_code = True, 200

    def __init__(self, rows):
        self._rows = rows

    def raise_for_status(self):
        pass

    def json(self):
        return self._rows


@pytest.fixture
def igdb(monkeypatch):
    import fakeredis

    fake = FakeIGDB()
    monkeypatch.setattr('trophies.services.igdb_service.requests.post', fake.post)
    monkeypatch.setattr(IGDBService, '_rate_limit', classmethod(lambda cls: None))
    monkeypatch.setattr(IGDBService, '_get_access_token', classmethod(lambda cls: 'token'))
    monkeypatch.setattr(IGDBService, 'match_game', staticmethod(fake.match_game))
    monkeypatch.setattr('trophies.util_modules.cache.redis_client', fakeredis.FakeStrictRedis())
    return fake


def _game(concept, name='Echo Valley', **kwargs):
    game = GameFactory(concept=concept, title_name=name, title_platform=kwargs.pop('title_platform', ['PS4']),
                       defined_trophies=kwargs.pop('defined_trophies', {'platinum': 1, 'bronze': 10}), **kwargs)
    TrophyGroupFactory(game=game, trophy_group_name=name)
    return game


def _rated(concept):
    return UserConceptRatingFactory(concept=concept, profile=ProfileFactory(), blurb='Loved it')


def _conflict(survivor, doomed):
    """One hunter with a quick take on both: no rule may choose, so the merge must refuse."""
    profile = ProfileFactory()
    for concept in (survivor, doomed):
        UserConceptRatingFactory(concept=concept, profile=profile, blurb=f'On {concept.pk}')


def _concept_of(*games):
    return [Game.objects.get(pk=game.pk).concept_id for game in games]


def _gone(concept):
    return not Concept.objects.filter(pk=concept.pk).exists()


# --- the engine ----------------------------------------------------------------------------------------------------


def _moving(*moves):
    """A planner that sends each `(game, concept)` there, reading the games afresh every time."""
    def make_plan():
        plan = Plan()
        for game, concept in moves:
            plan.move(Game.objects.get(pk=game.pk), concept)
        return plan
    return make_plan


def test_several_games_and_their_emptied_concepts_move_together():
    sources = [ConceptFactory() for _ in range(3)]
    target = ConceptFactory()
    games = [_game(source) for source in sources]
    ratings = [_rated(source) for source in sources]

    apply_plan(_moving(*[(game, target) for game in reversed(games)]), source='admin')

    assert _concept_of(*games) == [target.pk] * 3
    assert all(_gone(source) for source in sources)
    assert set(UserConceptRating.objects.filter(concept=target)) == set(ratings)


def test_a_refused_merge_undoes_the_whole_plan():
    clean, clashing, target = ConceptFactory(), ConceptFactory(), ConceptFactory()
    games = [_game(clean), _game(clashing)]
    rating = _rated(clean)
    _conflict(target, clashing)

    with pytest.raises(MergeConflictError):
        apply_plan(_moving((games[0], target), (games[1], target)), source='admin')

    assert _concept_of(*games) == [clean.pk, clashing.pk]
    assert UserConceptRating.objects.get(pk=rating.pk).concept_id == clean.pk


def test_two_emptied_concepts_that_collide_with_each_other_are_judged():
    # Neither collides with the target: the clash only exists once the first has been merged in.
    first, second, target = ConceptFactory(), ConceptFactory(), ConceptFactory()
    games = [_game(first), _game(second)]
    _conflict(first, second)

    with pytest.raises(MergeConflictError):
        apply_plan(_moving((games[0], target), (games[1], target)), source='admin')

    assert _concept_of(*games) == [first.pk, second.pk]


def test_two_concepts_can_swap_their_games_without_either_being_merged_away():
    one, two = ConceptFactory(), ConceptFactory()
    in_one, in_two = _game(one), _game(two)
    ratings = {one.pk: _rated(one), two.pk: _rated(two)}

    apply_plan(_moving((in_one, two), (in_two, one)), source='admin')

    assert _concept_of(in_one, in_two) == [two.pk, one.pk]
    assert {pk: UserConceptRating.objects.get(concept=pk) for pk in ratings} == ratings


def test_a_concept_that_hands_over_its_games_and_receives_others_survives():
    # One at a time, the middle concept would be empty for a moment and merged away under the incoming game.
    start, middle, end = ConceptFactory(), ConceptFactory(), ConceptFactory()
    incoming, outgoing = _game(start), _game(middle)
    kept = _rated(middle)

    apply_plan(_moving((outgoing, end), (incoming, middle)), source='admin')

    assert _concept_of(incoming, outgoing) == [middle.pk, end.pk]
    assert _gone(start)
    assert UserConceptRating.objects.get(pk=kept.pk).concept_id == middle.pk


def test_a_plan_sees_its_own_moves():
    source, target = ConceptFactory(), ConceptFactory()
    moving, staying, there = _game(source), _game(source), _game(target)
    plan = Plan()

    assert plan.games_of(source) == [moving, staying]
    plan.move(moving, target)

    assert plan.games_of(source) == [staying]
    assert plan.games_of(target) == sorted([moving, there], key=lambda game: game.pk)
    with pytest.raises(ValueError):
        plan.move(moving, source)


def _change_after_planning(moves, change, times):
    """Plans like `_moving`, with `change()` happening right after each of the first `times` plans."""
    made = []

    def make_plan():
        plan = _moving(*moves)()
        plan._ready()               # what the plan rests on is read before the change
        made.append(plan)
        if len(made) <= times:
            change()
        return plan
    return make_plan, made


def test_a_game_that_joined_the_source_meanwhile_makes_the_plan_again_and_keeps_the_concept():
    source, target = ConceptFactory(), ConceptFactory()
    game = _game(source)
    make_plan, made = _change_after_planning([(game, target)], lambda: _game(source), times=1)

    apply_plan(make_plan, source='admin')

    assert len(made) == 2
    assert _concept_of(game) == [target.pk]
    assert not _gone(source), 'a concept with a game on it was merged away'


@pytest.mark.parametrize('change', [
    lambda game: Game.objects.filter(pk=game.pk).update(concept=ConceptFactory()),
    lambda game: Game.objects.filter(pk=game.pk).update(concept_lock=not Game.objects.get(pk=game.pk).concept_lock),
], ids=['moved', 'locked'])
def test_a_game_that_changed_twice_is_left_alone(change):
    source, target = ConceptFactory(), ConceptFactory()
    game = _game(source)
    make_plan, made = _change_after_planning([(game, target)], lambda: change(game), times=2)

    with pytest.raises(PlanStale):
        apply_plan(make_plan, source='admin')

    assert len(made) == 2
    assert _concept_of(game) != [target.pk]


def test_a_target_rematched_since_it_was_prepared_is_stale():
    source, target = ConceptFactory(), ConceptFactory()
    IGDBMatchFactory(concept=target, igdb_id=7)
    game = _game(source)

    def make_plan():
        plan = _moving((game, target))()
        plan.expect_match(target, 8)
        return plan

    with pytest.raises(PlanStale):
        apply_plan(make_plan, source='admin')
    assert _concept_of(game) == [source.pk]


def test_a_game_joining_a_target_nobody_looked_at_does_not_make_the_plan_stale():
    source, target = ConceptFactory(), ConceptFactory()
    game = _game(source)
    make_plan, made = _change_after_planning([(game, target)], lambda: _game(target), times=1)

    apply_plan(make_plan, source='admin')

    assert len(made) == 1 and _concept_of(game) == [target.pk]


def test_the_planners_concepts_show_what_they_received():
    source, target = ConceptFactory(title_ids=['C']), ConceptFactory(title_ids=['A'])
    game = _game(source)
    apply_plan(_moving((game, target)), source='admin')
    assert target.title_ids == ['A', 'C']


def test_what_is_recorded_is_undone_with_the_moves(caplog):
    source, target = ConceptFactory(title_ids=['C']), ConceptFactory(title_ids=['A'])
    game = _game(source)

    def record(plan):
        Concept.objects.filter(pk=target.pk).update(unified_title='Recorded')
        raise RuntimeError('after the merge')

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        apply_plan(_moving((game, target)), source='admin', record=record)

    # The merge itself had gone through, so nothing else would say that it was undone.
    assert 'merge attempt failed (admin): all 1 merge(s) of a plan: RuntimeError' in caplog.text
    assert target.title_ids == ['A'], 'the instance claims what was rolled back'

    assert _concept_of(game) == [source.pk] and not _gone(source)
    assert Concept.objects.get(pk=target.pk).unified_title != 'Recorded'


def test_igdb_refuses_a_request_while_locks_are_held(igdb):
    game = _game(ConceptFactory())
    with operation():
        lock(Game, [game.pk], rank=(GAME,))
        with pytest.raises(LockOrderError):
            IGDBService.get_game_details(1)
    assert igdb.requests == []
    IGDBService.get_game_details(1)
    assert len(igdb.requests) == 1


def test_production_only_logs_such_a_request(igdb, settings, caplog):
    settings.CATALOGUE_REFUSE_NETWORK_UNDER_LOCKS = False
    game = _game(ConceptFactory())
    with caplog.at_level('ERROR'), operation():
        lock(Game, [game.pk], rank=(GAME,))
        IGDBService.get_game_details(1)
    assert len(igdb.requests) == 1
    assert 'while holding catalogue locks' in caplog.text


# --- finding and preparing a target --------------------------------------------------------------------------------


def _anchored(igdb_id, concept_id=None, raw_response=None):
    concept = ConceptFactory(concept_id=concept_id or str(igdb_id), unified_title=f'Version {igdb_id}')
    IGDBMatchFactory(concept=concept, igdb_id=igdb_id, raw_response=raw_response or {'id': igdb_id})
    return concept


def test_the_target_is_the_concept_already_standing_for_that_version(igdb):
    existing = _anchored(50)
    assert find_target(50, 50) == (existing, '50')


def test_a_free_slot_is_named_after_the_version(igdb):
    assert find_target(51, 50) == (None, '51')


def test_a_slot_without_a_match_is_reused(igdb):
    legacy = ConceptFactory(concept_id='52')
    assert find_target(52, 52) == (legacy, '52')


def test_a_slot_taken_by_another_family_is_a_collision(igdb):
    _anchored(99, concept_id='53')
    with pytest.raises(TargetCollision):
        find_target(53, 53)


def test_a_slot_taken_by_another_version_of_the_family_moves_to_a_sibling_and_finds_it_again(igdb):
    # The concept at '54' stands for version 60, whose family is also 54.
    igdb.add(54, 'Echo Valley')
    _anchored(60, concept_id='54', raw_response={'id': 60, 'version_parent': {'id': 54}})
    assert find_target(54, 54) == (None, '54-2')
    sibling = _anchored(54, concept_id='54-2')
    assert find_target(54, 54) == (sibling, '54-2'), 'every run would have made another sibling'


def test_a_preparer_refreshes_each_concept_once(igdb):
    igdb.add(55, 'Echo Valley')
    data = IGDBService.fetch_full_game_data(55)
    preparer = TargetPreparer()
    target = preparer.target(55, 55, data)
    asked = len(igdb.requests)

    assert preparer.target(55, 55, data) == target
    assert len(igdb.requests) == asked
    assert target.igdb_match.igdb_id == 55 and ConceptGenre.objects.filter(concept=target).count() == 1
    assert target.pk in preparer.created


# --- live sync -----------------------------------------------------------------------------------------------------


def _new_game(igdb, igdb_id=70):
    igdb.add(igdb_id, 'Echo Valley')
    game = _game(None)
    igdb.matches[game.pk] = igdb_id
    return game


def test_a_new_game_is_anchored_and_the_stamp_is_saved_with_the_move(igdb):
    game = _new_game(igdb)
    target = try_anchor_new_game(game)
    target.refresh_from_db()
    assert _concept_of(game) == [target.pk] and game.concept == target
    assert target.concept_id == '70' and target.anchor_migration_completed_at is not None


def test_a_game_placed_while_igdb_was_asked_keeps_its_concept(igdb, monkeypatch):
    game, winner = _new_game(igdb), ConceptFactory()
    real = IGDBService.process_match

    def placed_meanwhile(concept, *args, **kwargs):
        Game.objects.filter(pk=game.pk).update(concept=winner)
        return real(concept, *args, **kwargs)

    monkeypatch.setattr(IGDBService, 'process_match', staticmethod(placed_meanwhile))

    assert try_anchor_new_game(game) is None
    assert _concept_of(game) == [winner.pk]
    unused = Concept.objects.get(concept_id='70')
    assert unused.anchor_migration_completed_at is None, 'stamped as anchored with no game on it'


def test_a_lost_lock_is_raised_to_the_worker_and_an_igdb_failure_is_not(igdb, monkeypatch):
    game = _new_game(igdb)

    def fail(exc):
        def raiser(*args, **kwargs):
            raise exc
        return raiser

    monkeypatch.setattr(concept_anchor_service, 'apply_plan',
                        fail(OperationalError('canceling statement due to lock timeout')))
    with pytest.raises(OperationalError):
        try_anchor_new_game(game)

    monkeypatch.setattr(concept_anchor_service, 'apply_plan', fail(RuntimeError('IGDB is down')))
    assert try_anchor_new_game(game) is None


def test_a_collision_goes_to_staff_and_the_game_gets_a_stub(igdb):
    game = _new_game(igdb, 71)
    _anchored(99, concept_id='71')

    outcome, stub = place_concept_less_game(game)

    assert outcome == 'stubbed' and _concept_of(game) == [stub.pk]
    assert ConceptJoinReview.objects.get(game=game).flag_reasons == ['concept_id_collision']


# --- staff anchoring -----------------------------------------------------------------------------------------------


def test_anchoring_a_concept_moves_its_clean_games_and_everything_on_it(igdb):
    igdb.add(80, 'Echo Valley')
    source = ConceptFactory()
    games = [_game(source), _game(source, title_platform=['PS5'], concept_lock=True)]
    rating = _rated(source)

    result = anchor_concept_to_canonical(source, '80')

    target = result['target_concept']
    assert result['ok'] and result['moved_count'] == 2 and target.concept_id == '80'
    assert _concept_of(*games) == [target.pk] * 2 and _gone(source)
    assert UserConceptRating.objects.get(pk=rating.pk).concept_id == target.pk
    assert Concept.objects.get(pk=target.pk).anchor_migration_completed_at is not None


def test_anchoring_a_concept_leaves_a_different_trophy_list_behind_for_review(igdb):
    igdb.add(81, 'Echo Valley')
    source = ConceptFactory()
    clean = _game(source)
    other = _game(source, defined_trophies={'platinum': 0, 'bronze': 3})

    result = anchor_concept_to_canonical(source, 81)

    assert result['moved_count'] == 1 and result['flagged_games'] == [(other, ['platinum_status_diverged'])]
    assert _concept_of(clean, other) == [result['target_concept'].pk, source.pk]
    review = ConceptJoinReview.objects.get(game=other)
    assert review.proposed_concept == result['target_concept'] and review.status == 'pending'


def test_anchoring_an_empty_concept_merges_what_is_on_it(igdb):
    igdb.add(82, 'Echo Valley')
    source = ConceptFactory()
    rating = _rated(source)
    result = anchor_concept_to_canonical(source, 82)
    assert _gone(source) and UserConceptRating.objects.get(pk=rating.pk).concept == result['target_concept']


def test_a_refused_anchor_moves_nothing_and_the_next_try_reuses_the_target(igdb):
    igdb.add(83, 'Echo Valley')
    target = _anchored(83)
    source = ConceptFactory()
    games = [_game(source), _game(source)]
    _conflict(target, source)

    for _ in range(2):
        with pytest.raises(MergeConflictError):
            anchor_concept_to_canonical(source, 83)

    assert _concept_of(*games) == [source.pk] * 2
    assert Concept.objects.filter(concept_id__startswith='83').count() == 1
    assert Concept.objects.get(pk=target.pk).anchor_migration_completed_at is None


def test_a_staff_collision_is_reported_and_writes_nothing(igdb):
    igdb.add(84, 'Echo Valley')
    _anchored(99, concept_id='84')
    source = ConceptFactory()
    game = _game(source)
    result = anchor_concept_to_canonical(source, 84)
    assert not result['ok'] and result['collision'] and '84' in result['error']
    assert _concept_of(game) == [source.pk]


@pytest.mark.parametrize('bad, error', [('abc', 'Invalid IGDB id'), (404, 'IGDB returned no data')])
def test_an_unusable_id_is_an_error_not_a_crash(igdb, bad, error):
    game = _game(ConceptFactory())
    for result in (anchor_concept_to_canonical(game.concept, bad), anchor_game_to_canonical(game, bad)):
        assert not result['ok'] and error in result['error']


def test_anchoring_one_game_leaves_the_others_and_their_concept(igdb):
    igdb.add(85, 'Echo Valley')
    source = ConceptFactory()
    moving, staying = _game(source), _game(source)
    result = anchor_game_to_canonical(moving, 85)
    assert result['moved'] and not result['flagged']
    assert _concept_of(moving, staying) == [result['target_concept'].pk, source.pk]


def test_anchoring_the_last_game_merges_the_concept_it_left(igdb):
    igdb.add(86, 'Echo Valley')
    source = ConceptFactory()
    game, rating = _game(source), _rated(source)
    result = anchor_game_to_canonical(game, 86, source='sync')
    assert _gone(source) and UserConceptRating.objects.get(pk=rating.pk).concept == result['target_concept']


def test_a_game_already_there_costs_no_refresh(igdb):
    igdb.add(87, 'Echo Valley')
    target = ConceptFactory(concept_id='87')
    game = _game(target)
    result = anchor_game_to_canonical(game, 87)
    assert result['already_anchored'] and not result['moved']
    assert not IGDBMatch.objects.filter(concept=target).exists()


def test_a_game_with_another_trophy_list_is_queued_not_moved(igdb):
    igdb.add(88, 'Echo Valley')
    _game(_anchored(88))
    game = _game(ConceptFactory(), defined_trophies={'platinum': 1, 'bronze': 40})
    result = anchor_game_to_canonical(game, 88)
    assert result['flagged'] and result['flag_reasons'] == ['trophy_count_mismatch'] and not result['moved']


# --- join reviews --------------------------------------------------------------------------------------------------


def _review(game, canonical, raw=None, target=None, flags=('trophy_count_mismatch',), **fields):
    return ConceptJoinReview.objects.create(
        game=game, proposed_canonical_igdb_id=canonical, proposed_raw_igdb_id=raw, proposed_concept=target,
        flag_reasons=list(flags), trophy_fingerprint=fields.pop('fingerprint', 'same'), **fields)


def test_approving_joins_the_game_and_resolves_the_review(igdb):
    igdb.add(100, 'Echo Valley')
    target = _anchored(100)
    source = ConceptFactory()
    game, staff = _game(source), UserFactory()
    review = _review(game, 100, 100, target)

    join_review_service.approve(review, staff)

    review.refresh_from_db()
    assert _concept_of(game) == [target.pk] and _gone(source)
    assert (review.status, review.resolved_by, review.proposed_concept) == ('approved', staff, target)
    assert Concept.objects.get(pk=target.pk).anchor_migration_completed_at is not None


def test_approving_creates_the_target_when_there_is_none(igdb):
    igdb.add(101, 'Echo Valley')
    game = _game(ConceptFactory())
    join_review_service.approve(_review(game, 101), UserFactory())
    assert Concept.objects.get(pk=_concept_of(game)[0]).concept_id == '101'


def test_a_different_trophy_list_is_refused_before_the_target_is_touched(igdb):
    # The review proposes version 103, and the concept stands for 102: refreshing it first would have re-described it.
    igdb.add(102, 'Echo Valley')
    igdb.add(103, 'Echo Valley Remastered', version_parent={'id': 102})
    target = _anchored(102)
    _game(target)
    game = _game(ConceptFactory(), defined_trophies={'platinum': 1, 'bronze': 40})
    review = _review(game, 102, 103, target)

    with pytest.raises(join_review_service.TrophyMismatch) as refused:
        join_review_service.approve(review, UserFactory())

    assert refused.value.flags == ['trophy_count_mismatch']
    assert IGDBMatch.objects.get(concept=target).igdb_id == 102
    review.refresh_from_db()
    assert review.status == 'pending'


def test_a_proposed_concept_that_changed_family_is_refused(igdb):
    game = _game(ConceptFactory())
    review = _review(game, 104, 104, _anchored(99))
    with pytest.raises(ValueError, match='Resolve manually'):
        join_review_service.approve(review, UserFactory())


def test_a_review_someone_else_resolved_moves_nothing(igdb):
    igdb.add(105, 'Echo Valley')
    source = ConceptFactory()
    game = _game(source)
    review = _review(game, 105, 105, _anchored(105))
    ConceptJoinReview.objects.filter(pk=review.pk).update(status='rejected')     # the page is older than this
    for approve in (join_review_service.approve, join_review_service.approve_as_separate):
        with pytest.raises(join_review_service.ReviewResolved):
            approve(review, UserFactory())
    assert _concept_of(game) == [source.pk]


def test_a_review_resolved_while_the_games_moved_undoes_the_move(igdb, monkeypatch):
    igdb.add(106, 'Echo Valley')
    source = ConceptFactory()
    game = _game(source)
    review = _review(game, 106, 106, _anchored(106))
    real = join_review_service.stamp_anchored

    def rejected_meanwhile(concept):
        real(concept)
        ConceptJoinReview.objects.filter(pk=review.pk).update(status='rejected')

    monkeypatch.setattr(join_review_service, 'stamp_anchored', rejected_meanwhile)
    with pytest.raises(join_review_service.ReviewResolved):
        join_review_service.approve(review, UserFactory())
    assert _concept_of(game) == [source.pk]


def test_a_separate_concept_takes_every_review_of_the_same_list(igdb):
    igdb.add(110, 'Echo Valley')
    primary = _anchored(110)
    there = _game(primary)
    games = [_game(ConceptFactory(), defined_trophies={'bronze': 5}) for _ in range(5)]
    chosen = _review(games[0], 110, 110, primary, fingerprint='vita')
    same = _review(games[1], 110, 110, primary, fingerprint='vita', notes='Seen')
    other_list = _review(games[2], 110, 110, primary, fingerprint='ps3')
    weak = _review(games[3], 110, 110, primary, fingerprint='vita', flags=['low_match_confidence'])
    done = _review(games[4], 110, 110, primary, fingerprint='vita', status='rejected')

    assert join_review_service.approve_as_separate(chosen, UserFactory()) == {same.pk}

    sibling = Concept.objects.get(concept_id='110-2')
    assert _concept_of(games[0], games[1]) == [sibling.pk] * 2
    assert _concept_of(there) == [primary.pk]
    for review, status in [(chosen, 'approved'), (same, 'approved'), (other_list, 'pending'), (weak, 'pending'),
                           (done, 'rejected')]:
        review.refresh_from_db()
        assert review.status == status
    assert same.notes.startswith('Seen\n[auto-merged')


def test_a_failed_separate_approval_undoes_the_cluster_and_its_concept_is_used_next_time(igdb):
    igdb.add(111, 'Echo Valley')
    primary = _anchored(111)
    _game(primary)
    sources = [ConceptFactory(), ConceptFactory()]
    games = [_game(source) for source in sources]
    _conflict(*sources)         # they cannot be merged into one concept
    reviews = [_review(game, 111, 111, primary) for game in games]

    with pytest.raises(MergeConflictError):
        join_review_service.approve_as_separate(reviews[0], UserFactory())
    assert _concept_of(*games) == [source.pk for source in sources]
    assert ConceptJoinReview.objects.filter(status='pending').count() == 2

    UserConceptRating.objects.filter(concept=sources[1]).delete()
    join_review_service.approve_as_separate(reviews[0], UserFactory())
    assert sorted(Concept.objects.filter(concept_id__startswith='111').values_list('concept_id', flat=True)) == [
        '111', '111-2']


def test_a_separate_concept_is_never_one_with_content_on_it(igdb):
    igdb.add(112, 'Echo Valley')
    _game(_anchored(112))
    leftover = _anchored(112, concept_id='112-2')
    _rated(leftover)
    game = _game(ConceptFactory())
    join_review_service.approve_as_separate(_review(game, 112, 112), UserFactory())
    assert Concept.objects.get(pk=_concept_of(game)[0]).concept_id == '112-3'


# --- compilations --------------------------------------------------------------------------------------------------


def test_a_split_and_its_reverse_round_trip(igdb):
    parent = ConceptFactory(unified_title='Echo Trilogy')
    IGDBMatchFactory(concept=parent, igdb_id=120, igdb_name='Echo Trilogy')
    games = [_game(parent, f'Echo {n}', title_platform=[platform])
             for n, platform in enumerate(['PS3', 'PS5', 'PS4'])]

    event = split_compilation(concept=parent, user=UserFactory())

    concepts = _concept_of(*games)
    assert concepts[1] == parent.pk and len(set(concepts)) == 3
    assert event.child_concepts.count() == 2 and event.parent_original_title == 'Echo Trilogy'
    assert Concept.objects.get(pk=parent.pk).unified_title == 'Echo 1'
    ratings = [_rated(child) for child in event.child_concepts.all()]

    staff = UserFactory()
    reverse_split(event=ConceptSplitEvent.objects.get(pk=event.pk), user=staff)

    assert _concept_of(*games) == [parent.pk] * 3
    assert Concept.objects.get(pk=parent.pk).unified_title == 'Echo Trilogy'
    assert UserConceptRating.objects.filter(pk__in=[r.pk for r in ratings], concept=parent).count() == 2
    event.refresh_from_db()
    assert event.is_reversed and event.reversed_by == staff


def test_a_split_that_fails_part_way_leaves_the_compilation(igdb, monkeypatch):
    parent = ConceptFactory(unified_title='Echo Trilogy')
    games = [_game(parent, f'Echo {n}') for n in range(3)]
    real, calls = checked_merge._put, []

    def put(game, concept):
        calls.append(game)
        if len(calls) == 2:
            raise RuntimeError('second child')
        real(game, concept)

    monkeypatch.setattr(checked_merge, '_put', put)
    before = Concept.objects.count()
    with pytest.raises(RuntimeError):
        split_compilation(concept=parent)
    assert _concept_of(*games) == [parent.pk] * 3 and Concept.objects.count() == before
    assert Concept.objects.get(pk=parent.pk).unified_title == 'Echo Trilogy'


def test_a_locked_game_blocks_a_split_and_a_reverse(igdb):
    parent = ConceptFactory()
    games = [_game(parent), _game(parent)]
    Game.objects.filter(pk=games[0].pk).update(concept_lock=True)
    with pytest.raises(ConceptSplitError, match='locked'):
        split_compilation(concept=parent)
    Game.objects.update(concept_lock=False)
    event = split_compilation(concept=parent)
    Game.objects.update(concept_lock=True)
    with pytest.raises(ConceptSplitError, match='locked'):
        reverse_split(event=event)
    event.refresh_from_db()
    assert not event.is_reversed and len(set(_concept_of(*games))) == 2


def test_a_split_reversed_by_two_staff_is_reversed_once(igdb):
    parent = ConceptFactory()
    for _ in range(2):
        _game(parent)
    event = split_compilation(concept=parent)
    older_page = ConceptSplitEvent.objects.get(pk=event.pk)
    reverse_split(event=event)
    with pytest.raises(ConceptSplitError):
        reverse_split(event=older_page)


# --- the manual commands -------------------------------------------------------------------------------------------


def _run(name, *args):
    out, err = StringIO(), StringIO()
    failed = None
    try:
        call_command(name, *args, stdout=out, stderr=err)
    except CommandError as exc:
        failed = str(exc)
    return out.getvalue() + err.getvalue(), failed


def test_a_family_is_anchored_in_one_go(igdb):
    from trophies.models import GameFamily

    igdb.add(200, 'Echo Valley')
    igdb.add(201, 'Echo Valley Deluxe', version_parent={'id': 200})
    family = GameFamily.objects.create(igdb_id=200, canonical_name='Echo Valley')
    one, two = ConceptFactory(family=family), ConceptFactory(family=family)
    original = [_game(one), _game(one, title_platform=['PS5'])]
    deluxe, unmatched = _game(two, 'Echo Valley Deluxe'), _game(two, 'Unknown')
    for game in original:
        igdb.matches[game.pk] = 200
    igdb.matches[deluxe.pk] = 201
    rating = _rated(one)

    out, failed = _run('anchor_concepts', '--family', str(family.pk))

    assert failed is None, out
    first, second = Concept.objects.get(concept_id='200'), Concept.objects.get(concept_id='201')
    assert _concept_of(*original, deluxe, unmatched) == [first.pk, first.pk, second.pk, two.pk]
    assert _gone(one) and UserConceptRating.objects.get(pk=rating.pk).concept == first
    assert first.anchor_migration_completed_at and second.anchor_migration_completed_at
    assert Concept.objects.get(pk=two.pk).anchor_migration_completed_at is None
    assert Concept.objects.get(pk=two.pk).anchor_migration_last_attempt_at is not None
    assert 'Games moved:                   3' in out and 'Targets created:               2' in out


def test_a_refused_family_is_reported_and_the_next_one_still_runs(igdb):
    from trophies.models import GameFamily

    igdb.add(210, 'Echo Valley')
    igdb.add(211, 'Moss Harbor')
    blocked, fine = [GameFamily.objects.create(igdb_id=n, canonical_name=str(n)) for n in (210, 211)]
    target = _anchored(210)
    clean, clashing = ConceptFactory(family=blocked), ConceptFactory(family=blocked)
    games = [_game(clean), _game(clashing)]
    _conflict(target, clashing)
    good = _game(ConceptFactory(family=fine), 'Moss Harbor')
    igdb.matches.update({games[0].pk: 210, games[1].pk: 210, good.pk: 211})

    out, failed = _run('anchor_concepts', '--limit', '5')

    assert failed and '1 batch(es) failed' in failed
    assert _concept_of(*games) == [clean.pk, clashing.pk], 'part of a family moved'
    assert Concept.objects.get(pk=_concept_of(good)[0]).concept_id == '211'
    assert 'Games moved:                   1' in out


def test_games_of_two_families_on_one_concept_go_to_staff(igdb):
    igdb.add(220, 'Echo Valley')
    igdb.add(221, 'Echo Valley')
    source = ConceptFactory()
    games = [_game(source), _game(source)]
    igdb.matches.update({games[0].pk: 220, games[1].pk: 221})
    out, failed = _run('anchor_concepts', '--concept', source.concept_id)
    assert failed is None and 'SPLIT across 2' in out
    assert _concept_of(*games) == [source.pk] * 2
    assert ConceptJoinReview.objects.filter(status='pending').count() == 2


def test_a_dry_run_writes_nothing(igdb):
    igdb.add(230, 'Echo Valley')
    source = ConceptFactory()
    game = _game(source)
    igdb.matches[game.pk] = 230
    before = Concept.objects.count()
    out, failed = _run('anchor_concepts', '--concept', source.concept_id, '--dry-run')
    assert failed is None and '[DRY] Would anchor' in out and "'230'" in out
    assert Concept.objects.count() == before and _concept_of(game) == [source.pk]
    assert Concept.objects.get(pk=source.pk).anchor_migration_last_attempt_at is None


def test_a_resolved_review_is_not_reopened_by_a_rerun(igdb):
    igdb.add(240, 'Echo Valley')
    _game(_anchored(240))
    source = ConceptFactory()
    game = _game(source, defined_trophies={'bronze': 2})
    igdb.matches[game.pk] = 240
    review = _review(game, 240, status='rejected')
    out, _ = _run('anchor_concepts', '--concept', source.concept_id)
    review.refresh_from_db()
    assert review.status == 'rejected' and 'review preserved' in out


def _anchored_with_games(igdb, concept_id, matched_to, *names):
    from django.utils import timezone

    concept = _anchored(matched_to, concept_id=concept_id)
    Concept.objects.filter(pk=concept.pk).update(anchor_migration_completed_at=timezone.now())
    return concept, [_game(concept, name) for name in names]


def test_a_concept_under_the_wrong_version_id_is_renamed_by_a_merge(igdb):
    igdb.add(300, 'Echo Valley')
    igdb.add(301, 'Echo Valley Remastered', version_parent={'id': 300})
    concept, games = _anchored_with_games(igdb, '300', 300, 'Echo Valley Remastered', 'Unknown')
    igdb.matches[games[0].pk] = 301
    rating = _rated(concept)

    out, failed = _run('refresh_anchored_concept_versions', '--concept-id', '300', '--api-delay', '0')

    assert failed is None, out
    renamed = Concept.objects.get(concept_id='301')
    assert _concept_of(*games) == [renamed.pk] * 2 and _gone(concept)
    assert UserConceptRating.objects.get(pk=rating.pk).concept == renamed


def test_a_second_trophy_list_of_a_version_is_not_merged_into_the_first(igdb):
    igdb.add(310, 'Echo Valley')
    first, _ = _anchored_with_games(igdb, '310', 310, 'Echo Valley')
    second, games = _anchored_with_games(igdb, '310-2', 310, 'Echo Valley')
    igdb.matches[games[0].pk] = 310
    _, failed = _run('refresh_anchored_concept_versions', '--concept-id', '310-2', '--api-delay', '0')
    assert failed is None and _concept_of(*games) == [second.pk] and not _gone(second)


def test_a_concept_holding_two_versions_is_split(igdb):
    igdb.add(320, 'Echo Valley')
    igdb.add(321, 'Echo Valley Remastered', version_parent={'id': 320})
    concept, games = _anchored_with_games(igdb, '320', 320, 'Echo Valley', 'Echo Valley Remastered')
    igdb.matches.update({games[0].pk: 320, games[1].pk: 321})
    _, failed = _run('refresh_anchored_concept_versions', '--concept-id', '320', '--api-delay', '0')
    assert failed is None
    assert _concept_of(*games) == [concept.pk, Concept.objects.get(concept_id='321').pk]


def test_a_failed_concept_makes_the_command_fail_and_stays_as_it_was(igdb):
    igdb.add(330, 'Echo Valley')
    igdb.add(331, 'Echo Valley Remastered', version_parent={'id': 330})
    concept, games = _anchored_with_games(igdb, '330', 330, 'Echo Valley Remastered')
    igdb.matches[games[0].pk] = 331
    _conflict(_anchored(331), concept)
    _, failed = _run('refresh_anchored_concept_versions', '--concept-id', '330', '--api-delay', '0')
    assert failed and _concept_of(*games) == [concept.pk]


# --- the worker's queue of concepts to enrich ------------------------------------------------------------------------


@pytest.fixture
def worker():
    """The worker's three queue methods, run for real on their own. Importing its module would start a worker, so they
    are compiled from its source, with a fake Redis and an enrichment each test supplies."""
    source = ast.parse(Path('trophies/token_keeper.py').read_text(encoding='utf-8'))
    keeper = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == 'TokenKeeper')
    names = {'_enrich_or_keep_queued', '_pending_igdb_enrich_key', '_drain_deferred_igdb_enrich'}
    keeper.body = [node for node in keeper.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in keeper.body} == names
    redis = fakeredis.FakeRedis()
    scope = {'Concept': Concept, 'redis_client': redis, 'logger': logging.getLogger('worker'),
             'is_transient': is_transient, 'drop_broken_connection': lambda: None}
    exec(compile(ast.Module([keeper], []), 'token_keeper', 'exec'), scope)
    instance = scope['TokenKeeper']()
    instance.queued = lambda: {int(pk) for pk in redis.smembers(instance._pending_igdb_enrich_key(1))}
    instance.queue = lambda *concepts: redis.sadd(instance._pending_igdb_enrich_key(1), *[c.pk for c in concepts])
    return instance


def test_a_concept_that_lost_its_lock_stays_queued_and_the_others_do_not(worker):
    unlucky, fine, gone = ConceptFactory(), ConceptFactory(), ConceptFactory()
    worker.queue(unlucky, fine, gone)
    guarded_delete(gone)
    enriched = []

    def enrich(concept):
        enriched.append(concept.pk)
        if concept.pk == unlucky.pk:
            raise OperationalError('the connection is closed')

    worker._try_igdb_enrich = enrich
    worker._drain_deferred_igdb_enrich(1)
    assert sorted(enriched) == sorted([unlucky.pk, fine.pk])
    assert worker.queued() == {unlucky.pk}


def test_a_concept_queued_while_the_queue_is_worked_through_is_kept(worker):
    first, late = ConceptFactory(), ConceptFactory()
    worker.queue(first)
    worker._try_igdb_enrich = lambda concept: worker.queue(late)
    worker._drain_deferred_igdb_enrich(1)
    assert worker.queued() == {late.pk}


def test_any_other_failure_is_the_callers(worker):
    def enrich(concept):
        raise ValueError('a bug')

    worker._try_igdb_enrich = enrich
    with pytest.raises(ValueError):
        worker._enrich_or_keep_queued(1, ConceptFactory())
    assert worker.queued() == set()


def test_the_workers_enrichment_raises_a_lost_lock_at_every_step():
    """Each of its handlers logs and goes on, so each must let these through first."""
    source = ast.parse(Path('trophies/token_keeper.py').read_text(encoding='utf-8'))
    enrich = next(node for node in ast.walk(source)
                  if isinstance(node, ast.FunctionDef) and node.name == '_try_igdb_enrich')
    for call in ('match_game', 'anchor_game_to_canonical', 'enrich_concept'):
        (attempt,) = [node for node in ast.walk(enrich) if isinstance(node, ast.Try)
                      and any(isinstance(n, ast.Call) and getattr(n.func, 'attr', getattr(n.func, 'id', '')) == call
                              for statement in node.body for n in ast.walk(statement))]
        first = attempt.handlers[0].body[0]
        assert ast.unparse(first.test) == 'is_transient(e)' and isinstance(first.body[0], ast.Raise), call
