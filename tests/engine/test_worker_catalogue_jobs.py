"""What the sync worker's own jobs do when the catalogue gets in their way: what is run again, what is counted, what
stays queued. The methods run for real, compiled from source (`tests/worker_source.py`)."""

import ast
import json
import logging
from types import SimpleNamespace

import fakeredis
import pytest
from django.db import InternalError, OperationalError

from tests.factories import ConceptFactory, ConceptTrophyGroupFactory, GameFactory, ProfileFactory, TrophyGroupFactory
from tests.worker_source import SOURCE, worker
from trophies.job_drain import JobDrain
from trophies.models import Game
from trophies.services.concept_merge import guarded_delete
from trophies.services.concept_trophy_group_service import ConceptTrophyGroupService

pytestmark = pytest.mark.django_db

LOST_LOCK = OperationalError('deadlock detected')
LOST_SESSION = OperationalError('the connection is closed')


def _raises(error):
    def fail(*args, **kwargs):
        raise error
    return fail


# --- the queue of concepts to enrich ----------------------------------------------------------------------------------


@pytest.fixture
def enricher():
    redis = fakeredis.FakeRedis()
    keeper = worker('_enrich_or_keep_queued', '_pending_igdb_enrich_key', '_drain_deferred_igdb_enrich',
                    redis_client=redis, drop_broken_connection=lambda: None)
    key = keeper._pending_igdb_enrich_key(1)
    keeper.queued = lambda: {int(pk) for pk in redis.smembers(key)}
    keeper.queue = lambda *concepts: redis.sadd(key, *[concept.pk for concept in concepts])
    return keeper


def test_a_concept_that_lost_its_lock_stays_queued_and_the_others_do_not(enricher):
    unlucky, fine, gone = ConceptFactory(), ConceptFactory(), ConceptFactory()
    enricher.queue(unlucky, fine, gone)
    guarded_delete(gone)
    enriched = []

    def enrich(concept):
        enriched.append(concept.pk)
        if concept.pk == unlucky.pk:
            raise LOST_LOCK

    enricher._try_igdb_enrich = enrich
    enricher._drain_deferred_igdb_enrich(1)
    assert sorted(enriched) == sorted([unlucky.pk, fine.pk])
    assert enricher.queued() == {unlucky.pk}


def test_a_concept_queued_while_the_queue_is_worked_through_is_kept(enricher):
    first, late = ConceptFactory(), ConceptFactory()
    enricher.queue(first)
    enricher._try_igdb_enrich = lambda concept: enricher.queue(late)
    enricher._drain_deferred_igdb_enrich(1)
    assert enricher.queued() == {late.pk}


def test_any_other_failure_is_the_callers(enricher):
    enricher._try_igdb_enrich = _raises(ValueError('a bug'))
    with pytest.raises(ValueError):
        enricher._enrich_or_keep_queued(1, ConceptFactory())
    assert enricher.queued() == set()


def test_the_workers_enrichment_raises_a_lost_lock_at_every_step():
    """Each of its handlers logs and goes on, so each must let these through first."""
    enrich = next(node for node in ast.walk(ast.parse(SOURCE.read_text(encoding='utf-8')))
                  if isinstance(node, ast.FunctionDef) and node.name == '_try_igdb_enrich')
    for call in ('match_game', 'anchor_game_to_canonical', 'enrich_concept'):
        (attempt,) = [node for node in ast.walk(enrich) if isinstance(node, ast.Try)
                      and any(isinstance(n, ast.Call) and getattr(n.func, 'attr', getattr(n.func, 'id', '')) == call
                              for statement in node.body for n in ast.walk(statement))]
        first = attempt.handlers[0].body[0]
        assert ast.unparse(first.test) == 'is_transient(e)' and isinstance(first.body[0], ast.Raise), call


# --- one title ID -----------------------------------------------------------------------------------------------------


DETAILS = {'id': 900, 'name': 'Echo Valley', 'nameEn': 'Echo Valley',
           'defaultProduct': {'releaseDate': '2024-02-02T00:00:00Z'},
           'media': {'images': [{'type': 'MASTER', 'url': 'https://image.example/icon.png'}]}}


@pytest.fixture
def titles(monkeypatch):
    """A worker that can sync one title ID. PSN's answer is `titles.psn`; `titles.counted` is the hunter's progress and
    `titles.enrich` what was queued for IGDB."""
    monkeypatch.setattr('trophies.models.Profile.increment_sync_progress', lambda self: keeper.counted.append(self.pk))
    keeper = worker(
        '_job_sync_title_id', '_details_is_populated', '_extract_media',
        try_anchor_new_game=lambda game: None, capture_psn_concept_data=lambda *args, **kwargs: None,
        region_service=SimpleNamespace(after_title_id_synced=lambda *args: None, apply_script_region=lambda *args: None),
    )
    keeper.counted, keeper.enrich, keeper.psn, keeper.region_fallback = [], [], DETAILS, False
    keeper._get_details_with_region_fallback = lambda **kwargs: (keeper.psn, keeper.region_fallback, ('US', 'en'))
    keeper._defer_igdb_enrich = lambda profile_id, concept: keeper.enrich.append(concept.concept_id)
    profile = ProfileFactory()
    keeper.run = lambda game: keeper._job_sync_title_id(profile.pk, 'CUSA00001_00', game.np_communication_id)
    return keeper


@pytest.mark.parametrize('region_fallback', [False, True], ids=['US store', 'Asian store'])
def test_a_title_sync_that_lost_a_lock_finishes_everything_the_second_time(titles, monkeypatch, region_fallback):
    """The first run had created the concept, so the second one finds it: that must not read as "nothing to do"."""
    titles.region_fallback = region_fallback
    game = GameFactory(concept=None)
    with monkeypatch.context() as busy:
        busy.setattr('trophies.models.Concept.update_release_date', _raises(LOST_LOCK))
        with pytest.raises(OperationalError):
            titles.run(game)
    assert titles.counted == []

    titles.run(game)

    concept = Game.objects.get(pk=game.pk).concept
    assert concept.concept_id == 'PSN_900'
    assert 'PSN_900' in titles.enrich
    assert concept.release_date is not None and concept.concept_icon_url
    assert len(titles.counted) == 1


def test_an_asian_store_does_not_overwrite_a_concept_that_has_its_data(titles):
    concept = ConceptFactory(concept_id='PSN_900', media=[{'type': 'MASTER', 'url': 'x'}], concept_icon_url='x')
    titles.region_fallback = True
    titles.run(GameFactory(concept=None))
    concept.refresh_from_db()
    assert concept.concept_icon_url == 'x' and concept.release_date is None


def test_a_title_without_usable_details_is_counted_once_however_it_ends(titles, monkeypatch):
    titles.psn = None
    games = [GameFactory(concept=None), GameFactory(concept=ConceptFactory())]
    for game in games:
        titles.run(game)
    assert len(titles.counted) == 2
    assert Game.objects.get(pk=games[0].pk).concept is not None


def test_a_title_whose_placement_lost_a_lock_is_left_for_the_retry_to_count(titles):
    run = worker('_job_sync_title_id', '_details_is_populated', place_concept_less_game=_raises(LOST_LOCK))
    run._get_details_with_region_fallback = titles._get_details_with_region_fallback
    titles.psn = None
    with pytest.raises(OperationalError):
        run._job_sync_title_id(ProfileFactory().pk, 'CUSA00001_00', GameFactory(concept=None).np_communication_id)
    assert titles.counted == []


# --- trophy groups ----------------------------------------------------------------------------------------------------


def test_trophy_groups_reach_the_concept_the_game_is_on_after_psn_answered():
    """PSN is asked in between, and a merge may have taken the game's concept away meanwhile."""
    old, new = ConceptFactory(), ConceptFactory()
    game = GameFactory(concept=old)
    loaded = Game.objects.get(pk=game.pk)
    game.add_concept(new)
    TrophyGroupFactory(game=game, trophy_group_id='001')

    assert ConceptTrophyGroupService.sync_for_game(loaded) is True
    assert new.concept_trophy_groups.filter(trophy_group_id='001').exists()


def test_a_concept_merged_away_just_before_its_groups_are_written_is_looked_up_again(monkeypatch):
    old, new = ConceptFactory(), ConceptFactory()
    ConceptTrophyGroupFactory(concept=new, trophy_group_id='default')     # so the move itself does not add any
    game = GameFactory(concept=old)
    TrophyGroupFactory(game=game, trophy_group_id='001')
    sync = ConceptTrophyGroupService.sync_for_concept

    def merged_first(concept):
        if concept.pk == old.pk:
            Game.objects.get(pk=game.pk).add_concept(new)
        return sync(concept)

    monkeypatch.setattr(ConceptTrophyGroupService, 'sync_for_concept', staticmethod(merged_first))
    assert ConceptTrophyGroupService.sync_for_game(Game.objects.get(pk=game.pk)) is True
    assert new.concept_trophy_groups.filter(trophy_group_id='001').exists()


def test_a_game_without_a_concept_has_nowhere_to_put_them():
    assert ConceptTrophyGroupService.sync_for_game(GameFactory(concept=None)) is False


# --- a job that loses its database session ----------------------------------------------------------------------------


class _Loop:
    """`_run_jobs` over a fake Redis: every job raises `error`, and a job queued again is served again."""

    def __init__(self, error):
        self.redis = fakeredis.FakeRedis()
        self.completed, self.runs = [], 0
        self.keeper = worker(
            '_run_jobs', '_keeps_losing_its_session', redis_client=self, time=SimpleNamespace(
                time=lambda: 0, sleep=lambda seconds: None),
            PSNManager=SimpleNamespace(assign_job=self.assign_job))
        self.keeper._drain = JobDrain(10)
        self.keeper._shutdown_requested = False
        self.keeper._record_db_lock_error = self.keeper._wait_for_db = self.keeper._check_stuck_instances = lambda: None
        self.keeper._complete_job = lambda profile_id, queue: self.completed.append(profile_id)
        self.keeper._job_sync_title_id = self.run_job
        self.error = error

    def run_job(self, *args):
        self.runs += 1
        raise self.error

    def assign_job(self, job_type, args, profile_id, priority_override, skip_counter):
        assert skip_counter is True
        self.redis.lpush(f'{priority_override}_jobs', json.dumps(
            {'job_type': job_type, 'args': args, 'profile_id': profile_id}))

    def brpop(self, queues, timeout):
        popped = None if self.runs >= 20 else self.redis.rpop('low_priority_jobs')
        if popped is None:
            self.keeper._shutdown_requested = True
            return None
        return b'low_priority_jobs', popped

    def __getattr__(self, name):
        return getattr(self.redis, name)


def _run_until_idle(error):
    loop = _Loop(error)
    loop.assign_job('sync_title_id', ['CUSA00001_00', 'NPWR00001_00'], 7, 'low_priority', True)
    loop.keeper._run_jobs()
    return loop


@pytest.mark.parametrize('error', [LOST_SESSION, InternalError('terminating connection due to transaction timeout')])
def test_a_job_that_loses_its_session_every_time_is_given_up_and_counted_once(error, caplog):
    with caplog.at_level(logging.ERROR):
        loop = _run_until_idle(error)
    assert loop.runs == 5
    assert loop.completed == [7], "the hunter's sync must be able to finish"
    assert 'given up' in caplog.text and 'CUSA00001_00' in caplog.text


def test_a_job_that_loses_a_lock_is_always_run_again():
    """Somebody else got through each time, so the next try can too."""
    loop = _run_until_idle(LOST_LOCK)
    assert loop.runs == 20 and loop.completed == []


def test_another_job_has_its_own_tries():
    keeper = worker('_keeps_losing_its_session', redis_client=fakeredis.FakeRedis())
    assert [keeper._keeps_losing_its_session('sync_title_id', ['A'], 7) for _ in range(5)] == [False] * 4 + [True]
    assert keeper._keeps_losing_its_session('sync_title_id', ['B'], 7) is False
    assert keeper._keeps_losing_its_session('sync_title_id', ['A'], 8) is False


def test_a_job_with_long_arguments_is_counted_under_a_short_key():
    redis = fakeredis.FakeRedis()
    keeper = worker('_keeps_losing_its_session', redis_client=redis)
    keeper._keeps_losing_its_session('sync_title_stats', [['CUSA00001_00'] * 500], 7)
    (key,) = redis.keys()
    assert len(key) < 100


def test_a_job_is_run_again_when_its_losses_cannot_be_counted():
    keeper = worker('_keeps_losing_its_session', redis_client=SimpleNamespace(incr=_raises(ConnectionError())))
    assert keeper._keeps_losing_its_session('sync_title_id', ['A'], 7) is False
