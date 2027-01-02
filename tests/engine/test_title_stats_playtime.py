"""Play stats from PSN `title_stats` land on every trophy list of a title that the hunter owns.

A title can carry several trophy lists. Until December 2026 `update_profile_game_with_title_stats`
returned at the first list the hunter did not own, so an owned list later in the loop never got its play
time. The return value is kept as it was: False whenever a list is unowned, because that False is what
sends the title through PSN and links owned lists that do not carry the title id yet.
"""
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from psnawp_api.models.title_stats import PlatformCategory

from tests.factories import ConceptFactory, GameFactory, ProfileFactory, ProfileGameFactory
from trophies.models import Game, ProfileGame, PSNTitleObservation
from trophies.services.psn_api_service import PsnApiService

pytestmark = pytest.mark.django_db

TITLE = 'CUSA00001_00'
PLAYED = timedelta(hours=7)
ART = 'https://psn/stats.png'


def _stats():
    return SimpleNamespace(title_id=TITLE, name='A game', image_url=ART, category=PlatformCategory.PS4,
                           play_count=4, first_played_date_time=None, last_played_date_time=None,
                           play_duration=PLAYED)


def _lists(n=3):
    """`n` trophy lists of one title, on one healthy concept (so no list asks for a refresh)."""
    concept = ConceptFactory(title_ids=[TITLE])
    return [GameFactory(title_ids=[TITLE], concept=concept, title_image='') for _ in range(n)]


def _update(profile):
    return PsnApiService.update_profile_game_with_title_stats(profile, _stats())


def _messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


@pytest.mark.parametrize('position', [0, 1, 2])
def test_play_time_lands_on_the_owned_list_wherever_it_falls(caplog, position):
    """Owning each position in turn: whatever order Postgres returns the lists in, at least two of the three
    runs put an unowned list ahead of the owned one."""
    lists = _lists()
    profile = ProfileFactory()
    owned = ProfileGameFactory(profile=profile, game=lists[position])

    with caplog.at_level(logging.INFO):
        assert _update(profile) is False, 'an unowned list must still send the title through PSN'

    owned.refresh_from_db()
    assert (owned.play_count, owned.play_duration) == (4, PLAYED)
    assert ProfileGame.objects.filter(profile=profile).count() == 1, 'an unowned list gained a ProfileGame'
    images = dict(Game.objects.filter(pk__in=[g.pk for g in lists]).values_list('pk', 'title_image'))
    assert images == {g.pk: (ART if g.pk == lists[position].pk else '') for g in lists}
    assert _messages(caplog, logging.INFO).count(
        f'Profile {profile.id} owns 1 of 3 lists of {TITLE}; resolving the title through PSN.') == 1
    assert not _messages(caplog, logging.ERROR)
    assert not _messages(caplog, logging.WARNING)


def test_every_owned_list_gets_play_time():
    lists = _lists()
    profile = ProfileFactory()
    owned = [ProfileGameFactory(profile=profile, game=g) for g in (lists[0], lists[2])]

    assert _update(profile) is False

    for pg in owned:
        pg.refresh_from_db()
        assert pg.play_duration == PLAYED


def test_owning_every_healthy_list_returns_true(caplog):
    lists = _lists()
    profile = ProfileFactory()
    owned = [ProfileGameFactory(profile=profile, game=g) for g in lists]

    with caplog.at_level(logging.INFO):
        assert _update(profile) is True

    for pg in owned:
        pg.refresh_from_db()
        assert pg.play_duration == PLAYED
    assert not [m for m in _messages(caplog, logging.INFO) if 'resolving the title' in m]


def test_no_owned_list_returns_false_with_one_warning(caplog):
    """The callers read False as "not found" and resolve the title through PSN."""
    lists = _lists()
    profile = ProfileFactory()

    with caplog.at_level(logging.INFO):
        assert _update(profile) is False

    warnings = [m for m in _messages(caplog, logging.WARNING) if 'Could not find ProfileGame entry' in m]
    assert warnings == [f'Could not find ProfileGame entry for profile {profile.id} on any list of {TITLE}']
    assert profile.psn_username not in warnings[0]
    assert not _messages(caplog, logging.ERROR)
    assert not ProfileGame.objects.filter(profile=profile).exists()
    assert set(Game.objects.filter(pk__in=[g.pk for g in lists]).values_list('title_image', flat=True)) == {''}


def test_every_list_records_the_title_observation():
    lists = _lists()
    profile = ProfileFactory()
    ProfileGameFactory(profile=profile, game=lists[2])

    _update(profile)

    observed = set(PSNTitleObservation.objects.filter(source='title_stats').values_list('game_id', flat=True))
    assert observed == {g.pk for g in lists}


@pytest.mark.parametrize('make_unhealthy', [
    lambda game: Game.objects.filter(pk=game.pk).update(concept_stale=True),
    lambda game: Game.objects.filter(pk=game.pk).update(concept=ConceptFactory(concept_id='PP_1')),
    lambda game: Game.objects.filter(pk=game.pk).update(concept=None),
], ids=['stale', 'stub', 'no-concept'])
def test_an_owned_list_whose_concept_needs_a_refresh_returns_false(make_unhealthy):
    lists = _lists(2)
    make_unhealthy(lists[1])
    profile = ProfileFactory()
    owned = [ProfileGameFactory(profile=profile, game=g) for g in lists]

    assert _update(profile) is False

    for pg in owned:
        pg.refresh_from_db()
        assert pg.play_duration == PLAYED


def _walk(profile):
    """`_walk_title_stats` with PSN answering one title_stats entry; returns the PSN calls it made."""
    from tests.worker_source import worker

    keeper = worker('_walk_title_stats', PSNManager=MagicMock())
    calls = []

    def api(instance, who, kind, **kwargs):
        calls.append(kind)
        return [_stats()] if kind == 'title_stats' else []

    keeper._execute_api_call = api
    keeper._get_instance_for_job = lambda job_type: None
    keeper._walk_title_stats(profile, profile.id, None, True)
    return calls


def test_the_walk_stores_play_time_and_still_resolves_a_title_with_an_unowned_list():
    lists = _lists()
    profile = ProfileFactory()
    owned = ProfileGameFactory(profile=profile, game=lists[2])

    assert _walk(profile) == ['title_stats', 'trophy_titles_for_title']

    owned.refresh_from_db()
    assert owned.play_duration == PLAYED


def test_the_walk_does_not_resolve_a_title_whose_lists_are_all_owned_and_healthy():
    lists = _lists(2)
    profile = ProfileFactory()
    for g in lists:
        ProfileGameFactory(profile=profile, game=g)

    assert _walk(profile) == ['title_stats']
