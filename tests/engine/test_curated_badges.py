"""Curated badges: hand-picked stages inside a series, beside its main editions (Legacy HD, Ultra HD).

The rules (owner, 2026-12): one badge across every platform; required exactly where a main edition would require it;
no points per stage, only the finishing bonus; no part in Full Set or Series Master; an optional title of its own,
while the main editions always give the series'. And every surface tells a series' badges apart by `GroupBadge.key` /
`.label`, because all its curated badges share one platform group.
"""
import dataclasses
import datetime as dt
import re
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from challenges.services import planner
from core.services import completion_card_service
from core.services.profile_card_service import _badge_summary
from core.services.stats import compute_community_stats
from tests.engine._tree import source_files
from tests.factories import (
    BadgeSeriesFactory, ConceptFactory, CuratedBadgeFactory, GameFactory, GroupBadgeFactory, PlatformGroupFactory,
    ProfileFactory, StageFactory,
)
from trophies.discord_utils import discord_notifications
from trophies.models import (
    GroupBadge, Moment, PlatformGroup, ProfileBadgeStanding, ProfileEditionStanding, ProfileGame, ProfileTrophyGroup,
    SeriesAward, SeriesBadgeStanding, SeriesEditionStanding, Stage, Title, TrophyGroup, UserGroupBadge, UserTitle,
)
from trophies.services import badge_leaderboards, collection_service, moment_service
from trophies.services.badge_apply import evaluate_and_apply
from trophies.services.badge_candidate_service import active_editions
from trophies.services.badge_detail_service import BadgeDetail, _stage_name, get_badge_detail, group_medallion_layers
from trophies.services.badge_engine import (
    GameState, GroupInput, SeriesInput, StageInput, curated_group_input, evaluate_group_badge,
)
from trophies.services.badge_list_service import build_list_cards
from trophies.services.badge_orchestrator import build_catalog, evaluate_profile, recompute_required_stages
from trophies.services.badge_xp import XP_BADGE_COMPLETION_BONUS as BONUS, XP_PER_STAGE, monthly_xp
from trophies.views.badge_views import BadgeRanksPanelView
from trophies.views.game_views import GameDetailView

pytestmark = pytest.mark.django_db

LEGACY = GroupInput(frozenset({'PS3', 'PSVITA'}), exclude_delisted=False)
ULTRA = GroupInput(frozenset({'PS4', 'PS5'}), exclude_delisted=True)
CURATED = curated_group_input([LEGACY, ULTRA])


# ---------------------------------------------------------------- the rules, pure ---------------------------

def _unit(platforms, obtainable=True, delisted=False, base=False, full=False):
    return GameState(1, frozenset(platforms), obtainable, delisted, base, full)


def _curated(*units):
    return evaluate_group_badge(SeriesInput(), CURATED, [StageInput(i, (u,)) for i, u in enumerate(units, start=1)])


@pytest.mark.parametrize('unit, gates', [
    (_unit(['PS3']), True),
    (_unit(['PS5']), True),
    (_unit(['PS3'], delisted=True), True),              # Legacy HD counts delisted games
    (_unit(['PS4'], delisted=True), False),             # Ultra HD does not, and nothing else covers it
    (_unit(['PS3', 'PS4'], delisted=True), True),       # Legacy HD still asks for it
    (_unit(['PS5'], obtainable=False), False),
    (_unit(['PSVR']), False),                           # no edition covers it: out of scope
])
def test_a_stage_is_required_exactly_when_a_main_edition_would_require_it(unit, gates):
    by_an_edition = any(
        evaluate_group_badge(SeriesInput(), edition, [StageInput(1, (unit,))]).gating_count
        for edition in (LEGACY, ULTRA))
    assert bool(_curated(unit).gating_count) is gates
    assert by_an_edition is gates


def test_every_stage_to_earn_it_and_every_stage_at_100_percent_for_holo():
    ps3 = _unit(['PS3'], base=True)
    assert _curated(ps3, _unit(['PS5'])).base_earned is False
    done = _curated(ps3, _unit(['PS5'], base=True, full=True))
    assert (done.base_earned, done.holo) == (True, False)
    assert _curated(*[_unit([p], base=True, full=True) for p in ('PS3', 'PS5')]).holo is True


def test_mastery_also_takes_the_unobtainable_games():
    alive, dead = _unit(['PS5'], base=True, full=True), _unit(['PS4'], obtainable=False)
    result = _curated(alive, dead)
    assert (result.base_earned, result.holo, result.mastery_offered, result.mastered) == (True, True, True, False)
    assert _curated(alive, _unit(['PS4'], obtainable=False, base=True, full=True)).mastered is True


# ---------------------------------------------------------------- stored badges -----------------------------

def _game(series, number, platform='PS5'):
    concept = ConceptFactory()
    StageFactory(series_slug=series.series_slug, stage_number=number).concepts.add(concept)
    return GameFactory(concept=concept, title_platform=[platform])


def _stages(series, *numbers):
    stages = Stage.objects.filter(series_slug=series.series_slug)
    return list(stages.filter(stage_number__in=numbers) if numbers else stages)


def _finish(profile, *games, full=False, when=None):
    when = when or timezone.now()
    for game in games:
        ProfileGame.objects.update_or_create(profile=profile, game=game, defaults={
            'progress': 100 if full else 60, 'most_recent_trophy_date': when})
        group, _ = TrophyGroup.objects.get_or_create(game=game, trophy_group_id='default',
                                                     defaults={'trophy_group_name': 'Base'})
        ProfileTrophyGroup.objects.update_or_create(profile=profile, trophy_group=group,
                                                    defaults={'progress': 100, 'last_trophy_at': when})


@pytest.fixture
def crash(production_editions):
    """Crash Bandicoot: four stages (two PS5, two PS3), both main editions live, and a live "Mainline" badge over
    stages 1 (PS5) and 3 (PS3)."""
    ultra, legacy = production_editions
    series = BadgeSeriesFactory(series_slug='crash', name='Crash Bandicoot',
                                title=Title.objects.create(name='Marsupial'))
    games = {n: _game(series, n, platform) for n, platform in ((1, 'PS5'), (2, 'PS5'), (3, 'PS3'), (4, 'PS3'))}
    return {
        'series': series, 'games': games,
        'ultra': GroupBadgeFactory(series=series, platform_group=ultra),
        'legacy': GroupBadgeFactory(series=series, platform_group=legacy),
        'mainline': CuratedBadgeFactory(series=series, name='Mainline', stages=_stages(series, 1, 3)),
    }


def _play(crash, *numbers, profile=None, full=False):
    """A hunter who finished these stages' games, evaluated."""
    profile = profile or ProfileFactory()
    _finish(profile, *(crash['games'][n] for n in numbers), full=full)
    evaluate_and_apply(profile)
    return profile


def _held(profile):
    return set(UserGroupBadge.objects.filter(profile=profile).values_list('group_badge__key', flat=True))


def test_keys_and_labels(crash):
    assert (crash['ultra'].key, crash['ultra'].label) == ('ultra-hd', 'Ultra HD')
    assert (crash['mainline'].key, crash['mainline'].label) == ('mainline', 'Mainline')
    assert str(crash['mainline']) == 'Crash Bandicoot - Mainline'


def test_renaming_a_curated_badge_keeps_its_key(crash):
    """Progress is stored and links are made under the key: moving it would blank every hunter's progress."""
    crash['mainline'].name = 'The Main Games'
    crash['mainline'].save()
    crash['mainline'].refresh_from_db()
    assert (crash['mainline'].key, crash['mainline'].label) == ('mainline', 'The Main Games')


@pytest.mark.parametrize('bad', [
    dict(is_curated=True, name='Mainline'),                  # a key already used in the series
    dict(is_curated=True, name='', key='nameless'),
    dict(is_curated=False, key='second-ultra'),              # a second badge for one platform edition
])
def test_the_database_holds_the_shape_of_both_kinds(crash, bad):
    CuratedBadgeFactory(series=crash['series'], name='Racing')      # several curated badges per series are fine
    group = crash['mainline' if bad['is_curated'] else 'ultra'].platform_group
    with pytest.raises(IntegrityError), transaction.atomic():
        GroupBadge.objects.create(series=crash['series'], platform_group=group, **bad)


def test_only_the_picked_stages_count(crash):
    assert _held(_play(crash, 1, 3)) == {'mainline'}


def test_a_megamix_series_never_softens_its_curated_badge(crash):
    """The series asks for one stage of them all; the curated badge still asks for every stage picked."""
    crash['series'].completion_policy, crash['series'].min_required = 'min_count', 1
    crash['series'].save()
    assert _held(_play(crash, 1)) == {'ultra-hd'}


def test_a_badge_with_no_stages_picked_cannot_be_earned(crash):
    """Never read as "every stage"."""
    empty = CuratedBadgeFactory(series=crash['series'], name='Empty')
    assert _held(_play(crash, 1, 2, 3, 4)) == {'ultra-hd', 'legacy-hd', 'mainline'}
    recompute_required_stages(build_catalog([empty, crash['mainline']]))
    assert (empty.required_stages, crash['mainline'].required_stages) == (0, 2)


def test_a_stage_moved_to_another_series_stops_counting(crash):
    stage, = _stages(crash['series'], 3)
    stage.series_slug = 'elsewhere'
    stage.save()
    assert 'mainline' in _held(_play(crash, 1))


def test_hunters_who_already_qualify_get_it_with_the_date_they_finished(crash):
    profile, when = ProfileFactory(), dt.datetime(2020, 5, 1, tzinfo=dt.timezone.utc)
    _finish(profile, crash['games'][1], when=when)
    evaluate_and_apply(profile)
    assert _held(profile) == set()
    crash['mainline'].stages.set(_stages(crash['series'], 1))
    evaluate_and_apply(profile)
    assert UserGroupBadge.objects.get(profile=profile, group_badge=crash['mainline']).earned_at == when


def test_adding_a_stage_takes_it_back(crash):
    profile = _play(crash, 1, 3)
    crash['mainline'].stages.add(*_stages(crash['series'], 2))
    evaluate_and_apply(profile)
    assert _held(profile) == set()


def test_the_query_count_does_not_grow_with_curated_badges(crash):
    """Two reads for the picks and the rules, however many curated badges there are, and none without one."""
    def queries(badges):
        with CaptureQueriesContext(connection) as captured:
            build_catalog(badges)
        return len(captured)

    main = [crash['ultra'], crash['legacy']]
    one = [*main, crash['mainline']]
    many = [*one, *(CuratedBadgeFactory(series=crash['series'], stages=_stages(crash['series'])) for _ in range(4))]
    assert queries(one) == queries(main) + 2 == queries(many)


# ---------------------------------------------------------------- points and boards --------------------------

def test_points_are_the_finishing_bonus_and_nothing_per_stage(crash):
    profile = _play(crash, 1)
    standing = SeriesBadgeStanding.objects.get(profile=profile)
    assert standing.xp == XP_PER_STAGE                                  # Ultra HD's stage, once
    assert standing.group_progress == {'ultra-hd': [1, 2], 'legacy-hd': [0, 2], 'mainline': [1, 2]}

    _play(crash, 3, profile=profile)
    standing.refresh_from_db()
    assert standing.xp == 2 * XP_PER_STAGE + BONUS
    total = ProfileBadgeStanding.objects.get(profile=profile)
    assert (total.total_xp, total.badges_held) == (standing.xp, 1)


def test_it_never_speaks_for_the_series_progress(crash):
    """Finishing a two-stage badge is not the series at 100%."""
    standing = SeriesBadgeStanding.objects.get(profile=_play(crash, 1, 3))
    assert (standing.progress_bp, standing.stages_cleared, standing.stages_total) == (5000, 1, 2)


def test_it_has_no_edition_board_and_no_edition_slice_of_the_points(crash):
    profile = _play(crash, 1, 3)
    editions = {'ultra-hd', 'legacy-hd'}
    assert set(SeriesBadgeStanding.objects.get(profile=profile).group_xp) == editions
    assert set(SeriesEditionStanding.objects.values_list('platform_group_key', flat=True)) == editions
    assert set(ProfileEditionStanding.objects.values_list('platform_group_key', flat=True)) == editions
    assert not ProfileEditionStanding.objects.filter(badges_held__gt=0).exists()


def test_progress_no_live_main_edition_covers_still_shows(crash):
    """Legacy HD is not live, so its PS3 stage pays nothing anywhere: the hunter is 1 of 2 on Mainline with no points.
    Every progress reader works from the stored row, and a board of points must not seat them."""
    GroupBadge.objects.filter(pk=crash['legacy'].pk).update(is_live=False)
    profile = _play(crash, 3)
    standing = SeriesBadgeStanding.objects.get(profile=profile)
    assert (standing.xp, standing.progress_bp, standing.group_progress['mainline']) == (0, 0, [1, 2])
    assert not ProfileBadgeStanding.objects.filter(profile=profile).exists()
    assert crash['mainline'].id in planner.started_edition_ids(profile)
    wall = {f['group_name']: f['state'] for f in collection_service.build_collection_context(profile)['list_badges']}
    assert wall['Mainline'] == 'in_progress'

    SeriesBadgeStanding.objects.update(is_linked=True)
    assert badge_leaderboards.series_board_count('crash') == 0
    assert badge_leaderboards.series_board_rank('crash', profile.id) is None

    ProfileTrophyGroup.objects.filter(profile=profile).delete()
    ProfileGame.objects.filter(profile=profile).delete()
    evaluate_and_apply(profile)
    assert not SeriesBadgeStanding.objects.filter(profile=profile).exists()


def test_points_from_curated_badges_alone_are_dated(crash):
    """The series board breaks ties by date. With no main edition started, the date is the bonus's."""
    GroupBadge.objects.filter(pk=crash['legacy'].pk).update(is_live=False)
    CuratedBadgeFactory(series=crash['series'], name='Handheld', stages=_stages(crash['series'], 3))
    profile, when = ProfileFactory(), dt.datetime(2020, 5, 1, tzinfo=dt.timezone.utc)
    _finish(profile, crash['games'][3], when=when)
    evaluate_and_apply(profile)
    standing = SeriesBadgeStanding.objects.get(profile=profile)
    assert (standing.xp, standing.advanced_at) == (BONUS, when.date())


def test_the_monthly_buckets_still_add_up_to_the_standing(crash):
    profile = _play(crash, 1, 3)
    buckets = monthly_xp(evaluate_profile(profile).values())
    assert sum(buckets.values()) == SeriesBadgeStanding.objects.get(profile=profile).xp


def test_the_sites_points_on_offer_count_only_its_bonus(crash):
    with_it = compute_community_stats()['badge_earnable_xp']['total']
    GroupBadge.objects.filter(pk=crash['mainline'].pk).update(is_live=False)
    assert with_it - compute_community_stats()['badge_earnable_xp']['total'] == BONUS


# ---------------------------------------------------------------- series rewards -----------------------------

def test_full_set_and_series_master_never_need_a_curated_badge(crash):
    """Staff adding one must not take either away from the hunters who hold it."""
    kinds = {SeriesAward.KIND_FULL_SET, SeriesAward.KIND_SERIES_MASTER}

    def awards():
        return set(SeriesAward.objects.filter(profile=profile).values_list('kind', flat=True))

    profile = _play(crash, 1, 2, 3, 4, full=True)
    assert awards() == kinds
    # A curated badge this hunter has not earned, asking for a game the live main editions do not: one on a platform
    # only a third edition covers, which this series has no badge for.
    PlatformGroupFactory(key='handheld', name='Handheld', platforms=['PSP'])
    _game(crash['series'], 9, 'PSP')
    unearned = CuratedBadgeFactory(series=crash['series'], name='Unearned', stages=_stages(crash['series'], 1, 9))
    evaluate_and_apply(profile)
    assert unearned.key not in _held(profile) and {'ultra-hd', 'legacy-hd'} <= _held(profile)
    assert awards() == kinds
    assert get_badge_detail(crash['series'], profile, with_rewards=True).rewards['editions'] == 2


def test_an_unfinished_curated_badge_never_costs_a_full_set(crash):
    """The direct form: every main edition held, the curated badge not."""
    from trophies.services.badge_engine import evaluate_series_rewards
    done = _unit(['PS5'], base=True, full=True), _unit(['PS3'], base=True, full=True)
    editions = [evaluate_group_badge(SeriesInput(), rule, [StageInput(i, (u,)) for i, u in enumerate(done)])
                for rule in (ULTRA, LEGACY)]
    curated = _curated(_unit(['PS5']))
    assert (curated.gating_count, curated.base_earned) == (1, False)
    rewards = evaluate_series_rewards([*editions, curated])
    assert (rewards.full_set, rewards.series_master) == (True, True)
    assert evaluate_series_rewards([editions[0], _curated(*done)]).full_set is False      # one edition is no set


def test_a_set_moment_draws_only_the_main_editions(crash):
    profile = _play(crash, 1, 2, 3, 4)
    moment = Moment.objects.create(profile=profile, kind=Moment.KIND_FULL_SET, series=crash['series'],
                                   occurred_at=timezone.now())
    item, = moment_service.build_view(profile, [moment])['auto']
    assert item['editions_label'] == 'Ultra HD and Legacy HD'


# ---------------------------------------------------------------- titles -------------------------------------

def _titles(profile):
    return set(UserTitle.objects.filter(profile=profile).values_list('title__name', flat=True))


@pytest.fixture
def titled(crash):
    """The same series, with Mainline giving a title of its own."""
    crash['mainline'].title = Title.objects.create(name='N. Sane')
    crash['mainline'].save()
    return crash


@pytest.fixture
def shared(crash):
    """The owner's merge: the series' title also sits on its curated badge, so its holders keep it when the bar for
    the main editions rises."""
    crash['mainline'].title = crash['series'].title
    crash['mainline'].save()
    return crash


def test_a_title_stays_worn_when_one_run_swaps_the_badge_that_gives_it(shared):
    """Ultra HD lost and Mainline earned in the same evaluation, both giving one title. Taken back and granted again,
    it would be no longer worn, and earned today."""
    GroupBadge.objects.filter(pk=shared['mainline'].pk).update(is_live=False)
    profile = _play(shared, 1, 2, 3)
    before = UserTitle.objects.get(profile=profile)
    UserTitle.objects.filter(pk=before.pk).update(is_displayed=True)
    shared['games'][5] = _game(shared['series'], 5)
    GroupBadge.objects.filter(pk=shared['mainline'].pk).update(is_live=True)
    evaluate_and_apply(profile)
    assert _held(profile) == {'mainline'}
    after = UserTitle.objects.get(profile=profile)
    assert (after.pk, after.is_displayed, after.earned_at) == (before.pk, True, before.earned_at)


def test_a_curated_badge_never_gives_the_series_title(crash):
    assert _titles(_play(crash, 1, 3)) == set()


def test_it_gives_its_own_title_and_takes_it_back(titled):
    profile = _play(titled, 1, 3)
    assert _titles(profile) == {'N. Sane'}
    titled['mainline'].stages.add(*_stages(titled['series'], 2))
    evaluate_and_apply(profile)
    assert _titles(profile) == set()


def test_a_main_edition_gives_only_the_series_title(titled):
    profile = _play(titled, 1, 2)
    assert (_held(profile), _titles(profile)) == ({'ultra-hd'}, {'Marsupial'})


def test_one_title_on_both_stays_while_either_badge_gives_it(shared):
    profile = _play(shared, 1, 2, 3, 4)
    _game(shared['series'], 10, 'PS5')
    _game(shared['series'], 11, 'PS3')                                  # new games: both main editions are lost
    evaluate_and_apply(profile)
    assert (_held(profile), _titles(profile)) == ({'mainline'}, {'Marsupial'})
    shared['mainline'].stages.add(*_stages(shared['series'], 10))
    evaluate_and_apply(profile)
    assert (_held(profile), _titles(profile)) == (set(), set())


def test_sync_series_titles_grants_a_curated_title_to_hunters_who_already_hold_the_badge(crash):
    holder, bystander = _play(crash, 1, 3), _play(crash, 1, 2)          # the second holds Ultra HD, not Mainline
    crash['mainline'].title = Title.objects.create(name='N. Sane')
    crash['mainline'].save()
    call_command('sync_series_titles', '--series', 'crash')
    assert (_titles(holder), _titles(bystander)) == ({'N. Sane'}, {'Marsupial'})


def test_sync_series_titles_never_prunes_a_title_the_curated_badge_gives(shared):
    profile = _play(shared, 1, 3)
    call_command('sync_series_titles', '--prune')
    assert _titles(profile) == {'Marsupial'}


def test_the_moment_names_the_badge_and_its_own_title(titled):
    for badge, expected in ((titled['mainline'], ('Mainline', 'N. Sane')), (titled['ultra'], ('Ultra HD', 'Marsupial'))):
        moment = Moment(id=1, kind=Moment.KIND_BADGE, group_badge=badge, occurred_at=timezone.now())
        card = moment_service._badge_card(moment, False, False, 100)
        assert (card['edition'], card['title']) == expected


def _titles_page(client, profile):
    client.force_login(profile.user)
    return {e['name']: e for e in client.get('/titles/').context['all_titles']}


def test_the_titles_page_lists_it_with_its_own_progress_and_link(client, titled):
    entries = _titles_page(client, _play(titled, 1))
    assert set(entries) == {'Marsupial', 'N. Sane'}
    curated = entries['N. Sane']
    assert (curated['stages_cleared'], curated['stages_total'], curated['progress_pct']) == (1, 2, 50)
    assert curated['series_name'] == 'Crash Bandicoot: Mainline' and curated['url'].endswith('/crash/?group=mainline')


def test_a_title_on_both_is_one_entry_shown_by_the_closest_badge(client, shared):
    shared['mainline'].stages.set(_stages(shared['series'], 1, 2, 3))
    entries = _titles_page(client, _play(shared, 1, 3))                 # main editions 1 of 2, Mainline 2 of 3
    assert list(entries) == ['Marsupial']
    assert entries['Marsupial']['url'].endswith('?group=mainline') and entries['Marsupial']['stages_cleared'] == 2


# ---------------------------------------------------------------- the pages ----------------------------------

def test_the_badge_page_shows_its_own_stages_and_its_bonus(client, crash):
    response = client.get(reverse('badge_detail', args=['crash']), {'group': 'mainline'})
    assert response.status_code == 200 and response.context['active_group_key'] == 'mainline'
    views = {g.group_badge.key: g for g in response.context['detail'].groups}
    assert list(views) == ['ultra-hd', 'legacy-hd', 'mainline']
    assert [s['stage'].stage_number for s in views['mainline'].stages] == [1, 3]
    assert views['mainline'].xp_on_offer == BONUS
    assert views['ultra-hd'].xp_on_offer == 2 * XP_PER_STAGE + BONUS
    assert 'id="bd2-tab-mainline"' in response.content.decode()


def test_each_badge_page_says_how_its_points_add_up(client, crash):
    """The header gives the total, so the card gives the sum. A curated badge's stages pay nothing (the main editions
    pay for them), so its line must not promise points for each."""
    html = client.get(reverse('badge_detail', args=['crash'])).content.decode()
    views = client.get(reverse('badge_detail', args=['crash'])).context['detail'].groups
    lines = [' '.join(re.sub(r'<[^>]+>', '', line).split())
             for line in re.findall(r'<span class="bd-req__pts">(.*?)</span>', html, re.S)]
    assert dict(zip([g.group_badge.key for g in views], lines, strict=True)) == {
        'ultra-hd': f'{XP_PER_STAGE} points each, plus {BONUS} for the badge',
        'legacy-hd': f'{XP_PER_STAGE} points each, plus {BONUS} for the badge',
        'mainline': f'{BONUS} points for the badge',
    }
    for g in views:
        paid = len(g.stages) + len(g.retired_stages)
        assert paid * g.points_per_stage + g.points_for_badge == g.xp_on_offer


def test_a_badge_of_one_stage_does_not_say_each(client, crash):
    crash['mainline'].delete()
    Stage.objects.filter(series_slug='crash').exclude(stage_number=1).delete()
    html = client.get(reverse('badge_detail', args=['crash'])).content.decode()
    assert 'class="bd-req__pts"' in html and 'points each' not in html


def test_a_delisted_game_is_filed_by_the_editions_rules(crash):
    """The grid and the gating read one rule: a delisted PS3 game still counts (Legacy HD asks for it), a delisted
    PS5 one does not."""
    for n in (1, 3):
        crash['games'][n].is_delisted = True
        crash['games'][n].save()
    mainline = next(g for g in get_badge_detail(crash['series'], None).groups if g.group_badge.is_curated)
    assert [s['stage'].stage_number for s in mainline.stages] == [3]
    assert mainline.stages[0]['obtainable_games'] and not mainline.stages[0]['delisted_games']
    assert [s['stage'].stage_number for s in mainline.retired_stages] == [1]
    assert mainline.retired_stages[0]['delisted_games']


def test_the_ranks_tab_slices_by_main_edition_only(crash):
    assert set(BadgeRanksPanelView._editions(crash['series'])) == {'ultra-hd', 'legacy-hd'}


def test_every_progress_reader_finds_a_curated_badge_under_its_own_key(crash):
    """The standing stores each badge under its own key. A reader still keyed on the platform group finds nothing,
    and two curated badges of a series would share one."""
    CuratedBadgeFactory(series=crash['series'], name='Finished', stages=_stages(crash['series'], 1))
    profile = _play(crash, 1)
    badges = list(GroupBadge.objects.filter(is_curated=True).select_related('series', 'platform_group'))

    cards = {c['group_badge'].label: c['frame'] for c in build_list_cards(badges, profile)}
    assert (cards['Mainline']['stages_done'], cards['Mainline']['stages_total']) == (1, 2)
    wall = {f['group_name']: f for f in collection_service.build_collection_context(profile)['list_badges']}
    assert (wall['Mainline']['state'], wall['Mainline']['progress_pct']) == ('in_progress', 50)
    assert (wall['Finished']['state'], wall['Mainline']['group_key']) == ('earned', 'mainline')
    assert crash['mainline'].id in planner.started_edition_ids(profile)


def test_home_still_points_at_a_series_whose_curated_badge_is_held(crash):
    profile = _play(crash, 1, 3)
    assert collection_service.closest_badge(profile)['series_slug'] == 'crash'
    card = _badge_summary(profile)                       # the Profile Card says the same beside its own count
    assert (card['chasing'], card['closest']['series_slug']) == (1, 'crash')


def _only_mainline(client, crash, *dead, profile=None):
    """The badge page when Mainline is the series' one live badge, with these stages' games unobtainable."""
    for n in dead:
        crash['games'][n].is_obtainable = False
        crash['games'][n].save()
    GroupBadge.objects.filter(is_curated=False).update(is_live=False)
    if profile:
        client.force_login(profile.user)
    response = client.get(reverse('badge_detail', args=['crash']), headers={'cf-ray': 'test'})
    assert response.status_code == 200 and response.context['target_profile'] == profile
    return ' '.join(response.content.decode().split())


@pytest.mark.parametrize('signed_in', [False, True])
def test_a_dead_curated_badge_never_reads_as_a_platform_or_promises_points(client, crash, signed_in):
    profile = _play(crash, 1) if signed_in else None
    page = _only_mainline(client, crash, 1, 3, profile=profile)
    assert 'This badge can no longer be earned</h2>' in page
    assert 'Points already earned' not in page and 'Any points you earned' not in page


def test_a_curated_badge_is_worded_as_a_set_of_games_not_a_platform(client, crash):
    page = _only_mainline(client, crash, 3)
    assert 'Platinum every stage of <b>Mainline</b>' in page
    assert 'There&rsquo;s no way left to get them.' in page and 'it kept its points' not in page


def test_the_share_card_draws_no_bar_for_a_series_not_started(crash):
    """A standing row can hold a curated badge's progress alone."""
    GroupBadge.objects.filter(pk=crash['legacy'].pk).update(is_live=False)
    profile = _play(crash, 3)
    game = crash['games'][3]
    assert SeriesBadgeStanding.objects.get(profile=profile).stages_total == 2
    line = completion_card_service._badge_lines(profile, game.concept, game)[0]
    assert (line['stages_cleared'], line['stages_total']) == (0, 0)


# ---------------------------------------------------------------- how the pages show it --------------------

def _page(client, crash, profile=None, **params):
    if profile:
        client.force_login(profile.user)
    response = client.get(reverse('badge_detail', args=['crash']), params, headers={'cf-ray': 'test'})
    assert response.status_code == 200
    return ' '.join(response.content.decode().split())


def _tab(page, key):
    """One segment of the page's badge switcher."""
    return re.search(rf'<button[^>]*id="bd2-tab-{key}".*?</button>', page).group(0)


def test_it_is_drawn_on_the_bronze_plate_unless_staff_pick_another(crash):
    mainline = crash['mainline']
    tier, layers, _ = group_medallion_layers(mainline)
    assert tier == 'bronze' and '1_backdrop' in layers[0]
    assert [group_medallion_layers(crash[k])[0] for k in ('ultra', 'legacy')] == ['platinum', 'gold']
    mainline.platform_group.backing_key = 'silver'
    tier, layers, _ = group_medallion_layers(mainline)
    assert tier == 'silver' and '2_backdrop' in layers[0]


def test_the_switcher_gives_its_size_where_an_edition_gives_its_platforms(client, crash):
    page = _page(client, crash)
    assert 'Curated &middot; </span>2 stages' in _tab(page, 'mainline') and 'PS5' not in _tab(page, 'mainline')
    assert 'class="bd2-gbtn__plats">PS4 · PS5</span>' in _tab(page, 'ultra-hd')


def test_its_panels_never_list_every_platform(client, crash):
    """It covers them all, so the list says nothing: the hero says Curated, the requirements card only counts."""
    page = _page(client, crash)
    assert re.search(r'>Mainline</span> <span>&middot; Curated</span>', page)
    assert page.count('class="bd-req__plats"') == 2         # Ultra HD and Legacy HD only
    modal = client.get(reverse('group_badge_quick_peek', args=[crash['mainline'].pk])).content.decode()
    assert '&middot; Curated' in modal and 'PSVITA' not in modal


@pytest.mark.parametrize('count, tablet, desktop', [
    (0, 1, 1), (2, 2, 2), (3, 3, 3), (4, 2, 4), (5, 3, 5), (6, 3, 3), (7, 3, 4), (11, 3, 4),
])
def test_the_switcher_fills_its_rows_evenly(count, tablet, desktop):
    detail = BadgeDetail(**{f.name: None for f in dataclasses.fields(BadgeDetail)} | {'groups': [None] * count})
    assert (detail.switcher_columns_tablet, detail.switcher_columns_desktop) == (tablet, desktop)


def _comparison(crash, profile=None):
    cmp = get_badge_detail(crash['series'], profile).comparison
    return cmp, {r['number']: [(c['kind'], c['done']) for c in r['cells']] for r in cmp['rows']}


def test_the_comparison_says_what_every_stage_is_to_every_badge(crash):
    """Columns in the switcher's order (Ultra HD, Legacy HD, Mainline), rows in stage order."""
    cmp, cells = _comparison(crash)
    none, counts = (None, False), ('required', False)
    assert [b['label'] for b in cmp['badges']] == ['Ultra HD', 'Legacy HD', 'Mainline']
    assert list(cells) == [1, 2, 3, 4]
    assert cells == {1: [counts, none, counts], 2: [counts, none, none],
                     3: [none, counts, counts], 4: [none, counts, none]}
    assert cmp['kinds'] == {'required'} and cmp['any_done'] is False


def test_the_comparison_marks_bonus_and_retired_stages_apart(crash):
    Stage.objects.filter(series_slug='crash', stage_number=2).update(is_bonus=True)
    crash['games'][3].is_obtainable = False
    crash['games'][3].save()
    cmp, cells = _comparison(crash)
    assert cells[2][0] == ('bonus', False) and cells[3] == [(None, False), ('retired', False), ('retired', False)]
    assert cmp['kinds'] == {'required', 'bonus', 'retired'}


def test_the_comparison_ticks_what_the_hunter_cleared_and_agrees_with_the_page(crash):
    profile = _play(crash, 1, 4)
    cmp, cells = _comparison(crash, profile)
    assert cells[1] == [('required', True), (None, False), ('required', True)] and cells[4][1] == ('required', True)
    assert cells[2][0] == ('required', False) and cmp['any_done'] is True
    for column, g in enumerate(get_badge_detail(crash['series'], profile).groups):
        marks = [row[column] for row in cells.values()]
        assert sum(kind == 'required' for kind, _ in marks) == g.gating_count
        assert sum(done for kind, done in marks if kind == 'required') == g.stages_cleared


def test_the_comparison_costs_no_queries_and_its_heads_never_look_locked(crash):
    """A visitor's medallions are all the same dark mount, and here they name the columns."""
    detail = get_badge_detail(crash['series'], None)
    before = [g.frame['state'] for g in detail.groups]
    with CaptureQueriesContext(connection) as queries:
        heads = detail.comparison['badges']
    assert not queries.captured_queries
    assert {b['frame']['state'] for b in heads} == {'earned'}
    assert [g.frame['state'] for g in detail.groups] == before != ['earned'] * 3      # the page's own are untouched


def test_the_page_opens_the_comparison_from_the_question_beside_the_switcher(client, crash):
    page = _page(client, crash)
    trigger = re.search(r'<a class="pp-edhint"[^>]*>', page).group(0)
    assert 'data-compare-open' in trigger and 'aria-haspopup="dialog"' in trigger
    assert f'href="{reverse("badge_how_it_works")}"' in trigger         # what it does with no JavaScript
    modal = page[page.index('id="badge-compare"'):]
    modal = modal[:modal.index('</table>')]
    assert modal.count('role="columnheader"') == 4 and modal.count('role="rowheader"') == 4
    assert modal.count('Not in this badge') == 6 and 'Curated badges are smaller sets our team picked by hand.' in page


def test_a_series_with_one_badge_asks_no_question(client, crash):
    GroupBadge.objects.exclude(pk=crash['ultra'].pk).update(is_live=False)
    page = _page(client, crash)
    assert 'id="badge-compare"' not in page and 'How do these badges differ?' not in page
    assert 'class="bd2-groupswitch"' not in page


def test_the_comparison_closes_through_both_shared_rules():
    """`badge-inspect.css` fades any closing modal as a picked-up card. A dialog on this mold opts out by ID, in the
    rule and again in the one for reduced motion, or it stays up until a timeout."""
    css = (settings.BASE_DIR / 'static/css/components/series-list.css').read_text(encoding='utf-8')
    assert len(re.findall(r'#badge-compare\.is-closing', css)) == len(re.findall(r'#rank-ladder\.is-closing', css)) > 0


def test_collection_filters_by_curated_and_sorts_it_after_the_editions(client, crash):
    profile = _play(crash, 1, 3)
    client.force_login(profile.user)
    page = client.get('/collection/').content.decode()
    chips = re.findall(r'data-filter-edition="([^"]+)">([^<]+)<', page)
    assert chips == [('all', 'All'), ('ultra-hd', 'Ultra HD'), ('legacy-hd', 'Legacy HD'), ('curated', 'Curated')]
    order = dict(re.findall(r'data-edition="([^"]+)"\s+data-edition-order="(\d+)"', page))
    assert int(order['ultra-hd']) < int(order['legacy-hd']) < int(order['curated'])
    js = (settings.BASE_DIR / 'static/js/collection.js').read_text(encoding='utf-8')
    assert "parseInt(el.getAttribute('data-edition-order'), 10)" in js and "'legacy-hd': 'Legacy HD'" not in js


def test_collection_offers_no_filter_that_would_empty_the_wall(client, crash):
    """Stage 2 is on Ultra HD alone. The series' other badges are untouched, so the wall leaves them out."""
    client.force_login(_play(crash, 2).user)
    page = client.get('/collection/').content.decode()
    assert re.findall(r'data-filter-edition="([^"]+)"', page) == ['all', 'ultra-hd']


@pytest.mark.parametrize('title, obtainable, delisted, bundles, name', [
    ('Warped', ['game'], [], [], 'Warped'),
    ('', ['group', 'game'], [], [], 'The DLC'),
    ('', [], ['game'], ['bundle'], 'The game'),
    ('', [], [], ['bundle'], 'The bundle'),
    ('', [], [], [], 'Untitled stage'),
])
def test_a_stage_with_no_title_is_named_after_what_it_holds(title, obtainable, delisted, bundles, name):
    entry = {'game': {'group': None, 'game': GameFactory.build(title_name='The game', concept=None)},
             'group': {'group': object(), 'group_name': 'The DLC'}}
    assert _stage_name(Stage(title=title), [entry[k] for k in obtainable], [entry[k] for k in delisted],
                       [{'label': 'The bundle'} for _ in bundles]) == name


def test_discord_names_it(crash):
    profile = ProfileFactory(is_discord_verified=True, discord_id=1234)
    crash['mainline'].name = '*Mainline*'
    with patch.object(discord_notifications, 'queue_webhook_send') as sent:
        discord_notifications.send_group_badges_earned_notification(profile, [crash['mainline']])
    assert r'(\*Mainline\*)' in sent.call_args.args[0]['embeds'][0]['description']


def test_the_game_page_lists_it_only_for_a_picked_game(crash):
    def listed(n):
        return {b['group_key'] for b in GameDetailView()._build_badges_context(crash['games'][n])['badges']}
    assert listed(1) == {'ultra-hd', 'mainline'}
    assert listed(2) == {'ultra-hd'}
    assert listed(3) == {'legacy-hd', 'mainline'}


@pytest.mark.parametrize('query', ['', '?view=gallery'])
def test_browse_badges_links_to_it(client, crash, query):
    page = client.get(reverse('badges_list') + query)
    assert page.status_code == 200 and '?group=mainline' in page.content.decode()


def test_the_series_is_drawn_by_a_main_edition(crash):
    """Search and the fundraiser want one badge to stand for a series. A curated one may carry art of its own."""
    assert crash['series'].representative_group_badge == crash['ultra']
    GroupBadge.objects.filter(is_curated=False).update(is_live=False)
    crash['series'].refresh_from_db()
    assert crash['series'].representative_group_badge == crash['mainline']


@pytest.mark.parametrize('pattern, allowed', [
    (r'platform_group\.(name|key)\b', {                # read off a badge
        'trophies/models.py',                          # where `label` and `key` are made
        'trophies/services/collection_service.py',     # its per-edition tallies
    }),
    (r'platform_group__(name|key)', {                  # in a query: filters, tallies and order by platform group
        'trophies/services/badge_list_service.py', 'trophies/services/badge_xp.py', 'trophies/views/badge_views.py',
    }),
])
def test_no_surface_names_a_badge_by_its_platform_group(pattern, allowed):
    """Every curated badge would read "Curated". A badge is told apart by `GroupBadge.label` and `.key`."""
    found = {rel for path, rel in source_files(suffixes={'.py', '.html'}, skip_dirs=('migrations', 'tests'))
             if re.search(pattern, path.read_text(encoding='utf-8'))}
    assert found == allowed


def test_the_curated_row_is_never_an_edition(crash):
    row = PlatformGroup.objects.get(key=PlatformGroup.CURATED_KEY)
    assert not row.is_active and row not in active_editions()
    row.is_active = True
    with pytest.raises(ValidationError):
        row.full_clean()
