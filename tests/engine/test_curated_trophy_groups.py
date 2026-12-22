"""Curated trophy groups: staff splitting a list's base group into DLC groups PSN never gave it.

The engine half (trophies/services/curated_group_service.py, the sync guards in psn_api_service, and the
readers that must not mistake a curated group for new PSN DLC). The case it exists for is BioShock PS3,
whose Challenge Rooms DLC PSN files in the base group on every endpoint.
"""

from datetime import timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.models import AdminAction
from tests.factories import (
    ConceptFactory, EarnedTrophyFactory, GameFactory, ProfileFactory,
    ProfileGameFactory, ProfileTrophyGroupFactory, ReviewFactory, StageFactory, TrophyFactory,
    TrophyGroupFactory, UserConceptRatingFactory,
)
from trophies.management.commands.curate_trophy_groups import parse_ids, parse_pack
from trophies.models import ConceptTrophyGroup, Game, ProfileTrophyGroup, Trophy, TrophyGroup
from trophies.services.concept_anchor_service import compare_trophy_metrics, trophy_fingerprint
from trophies.services.curated_group_service import (
    CuratedGroupError, Pack, apply_split, preview_split, rebuild_group_standings, recount_curated_list,
)
from trophies.services.psn_api_service import PsnApiService
from trophies.util_modules.curated_groups import curated_group_id, is_curated_group_id

pytestmark = pytest.mark.django_db

REASON = 'PSN lists the Challenge Rooms DLC in the base game'
LONG_AGO = timezone.now() - timedelta(days=900)


def _bioshock(np='NPWR00352_00', concept=None, base=4, dlc=(5, 6, 7)):
    """A list shaped like BioShock PS3: platinum 0, base trophies 1..base, and the `dlc` trophies PSN
    also files in `default`. The base group is old, as it is on every real split candidate."""
    game = GameFactory(np_communication_id=np, title_name='BioShock', title_platform=['PS3'],
                       concept=concept or ConceptFactory(), has_trophy_groups=False)
    TrophyGroupFactory(game=game, trophy_group_id='default', trophy_group_name='BioShock',
                       created_at=LONG_AGO,
                       defined_trophies={'platinum': 1, 'gold': 0, 'silver': 0, 'bronze': base + len(dlc)})
    trophies = {0: TrophyFactory(game=game, trophy_id=0, trophy_type='platinum')}
    for i in (*range(1, base + 1), *dlc):
        trophies[i] = TrophyFactory(game=game, trophy_id=i, trophy_type='bronze', trophy_name=f'T{i}')
    return game, trophies


def _split(game, packs=None, **kw):
    packs = packs if packs is not None else [Pack(name='Challenge Rooms', trophy_ids=(5, 6, 7))]
    return apply_split(game, packs, actor=None, reason=kw.get('reason', REASON))


def _groups(game):
    return dict(Trophy.objects.filter(game=game).values_list('trophy_id', 'trophy_group_id'))


# --- Ids -------------------------------------------------------------------------------------------------


def test_curated_ids_are_namespaced_and_ordered():
    assert curated_group_id(1) == 'pp001' and curated_group_id(12) == 'pp012'
    assert curated_group_id(2) < curated_group_id(10) < curated_group_id(100)  # zero-padded: numeric order
    assert is_curated_group_id('pp001')
    assert not any(is_curated_group_id(g) for g in ('default', '001', '', None))
    with pytest.raises(ValueError):
        curated_group_id(1000)


# --- Applying a split ------------------------------------------------------------------------------------


def test_a_split_moves_the_trophies_into_a_real_backdated_group():
    game, _ = _bioshock()

    result = _split(game)

    assert result.group_ids == {'Challenge Rooms': 'pp001'}
    assert _groups(game) == {0: 'default', 1: 'default', 2: 'default', 3: 'default', 4: 'default',
                             5: 'pp001', 6: 'pp001', 7: 'pp001'}
    group = TrophyGroup.objects.get(game=game, trophy_group_id='pp001')
    assert group.trophy_group_name == 'Challenge Rooms'
    assert group.trophy_group_icon_url is None  # the page draws the PP emblem; never a PSN icon
    # Backdated to the base group: the trophies were always on the list, so it is not "new DLC".
    assert group.created_at == TrophyGroup.objects.get(game=game, trophy_group_id='default').created_at


def test_a_split_recounts_the_base_group_and_locks_the_list():
    game, _ = _bioshock()

    _split(game)

    game.refresh_from_db()
    assert game.trophy_groups_curated is True and game.has_trophy_groups is True
    counts = dict(TrophyGroup.objects.filter(game=game).values_list('trophy_group_id', 'defined_trophies'))
    assert counts['default'] == {'platinum': 1, 'gold': 0, 'silver': 0, 'bronze': 4}  # was PSN's 7
    assert counts['pp001'] == {'platinum': 0, 'gold': 0, 'silver': 0, 'bronze': 3}


def test_a_split_is_audited_with_its_reason():
    game, _ = _bioshock()

    _split(game)

    entry = AdminAction.objects.get(action='trophy_groups_curated')
    assert (entry.target_type, entry.target_id, entry.reason) == ('game', 'NPWR00352_00', REASON)
    assert entry.changed == {'curated_groups': [{}, {'pp001': 'Challenge Rooms'}]}
    assert entry.evidence['packs'] == [{'name': 'Challenge Rooms', 'trophy_ids': [5, 6, 7]}]


def test_a_split_needs_a_reason():
    game, _ = _bioshock()

    with pytest.raises(CuratedGroupError, match='reason'):
        _split(game, reason='  ')
    assert _groups(game)[5] == 'default'


def test_several_packs_take_ids_in_order():
    # Borderlands-style: one merged block is several packs.
    game, _ = _bioshock(dlc=(5, 6, 7, 8))

    result = _split(game, [Pack(name='Zombie Island', trophy_ids=(5, 6)), Pack(name='Moxxi', trophy_ids=(7, 8))])

    assert result.group_ids == {'Zombie Island': 'pp001', 'Moxxi': 'pp002'}


def test_the_same_packs_give_every_version_the_same_ids():
    # Concept groups, ratings and Concept.absorb all match groups by id string: one pack, one id.
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)

    _split(us)
    _split(jp)

    assert TrophyGroup.objects.filter(trophy_group_id='pp001').count() == 2
    assert list(ConceptTrophyGroup.objects.filter(concept=concept).values_list('trophy_group_id', flat=True)
                .order_by('trophy_group_id')) == ['default', 'pp001']


def test_a_moved_unobtainable_trophy_is_reported():
    # In the base group a flagged trophy excuses the platinum for badges; moved out, it no longer does.
    game, trophies = _bioshock()
    Trophy.objects.filter(pk=trophies[6].pk).update(is_unobtainable=True)

    assert _split(game).unobtainable_moved == [6]


def test_preview_keeps_nothing():
    game, _ = _bioshock()

    result = preview_split(game, [Pack(name='Challenge Rooms', trophy_ids=(5, 6, 7))])

    assert result.group_ids == {'Challenge Rooms': 'pp001'}
    assert _groups(game)[5] == 'default'
    assert not TrophyGroup.objects.filter(game=game, trophy_group_id='pp001').exists()
    assert not Game.objects.get(pk=game.pk).trophy_groups_curated
    assert not AdminAction.objects.exists()


# --- Editing and undoing ---------------------------------------------------------------------------------


def test_editing_keeps_a_packs_id_and_moves_trophies_between_packs():
    game, _ = _bioshock(dlc=(5, 6, 7, 8))
    _split(game, [Pack(name='Zombie Island', trophy_ids=(5, 6, 7, 8))])

    result = _split(game, [Pack(name='Zombie Island', trophy_ids=(5, 6), group_id='pp001'),
                           Pack(name='Moxxi', trophy_ids=(7, 8))])

    assert result.group_ids == {'Zombie Island': 'pp001', 'Moxxi': 'pp002'}
    assert [_groups(game)[t] for t in (5, 6, 7, 8)] == ['pp001', 'pp001', 'pp002', 'pp002']


def test_a_trophy_left_out_goes_back_to_the_base_game():
    game, _ = _bioshock()
    _split(game)

    result = _split(game, [Pack(name='Challenge Rooms', trophy_ids=(5, 6), group_id='pp001')])

    assert result.returned_to_base == [7]
    assert _groups(game)[7] == 'default'
    assert TrophyGroup.objects.get(game=game, trophy_group_id='default').defined_trophies['bronze'] == 5


def test_undoing_a_split_restores_the_list():
    game, _ = _bioshock()
    _split(game)

    result = _split(game, [])

    assert result.removed_group_ids == ['pp001']
    assert set(_groups(game).values()) == {'default'}
    assert not TrophyGroup.objects.filter(game=game, trophy_group_id='pp001').exists()
    assert not ConceptTrophyGroup.objects.filter(concept=game.concept, trophy_group_id='pp001').exists()
    game.refresh_from_db()
    assert game.trophy_groups_curated is False and game.has_trophy_groups is False


def test_a_pack_with_ratings_cannot_be_removed():
    game, _ = _bioshock()
    _split(game)
    ctg = ConceptTrophyGroup.objects.get(concept=game.concept, trophy_group_id='pp001')
    UserConceptRatingFactory(concept=game.concept, concept_trophy_group=ctg)

    with pytest.raises(CuratedGroupError, match='ratings or reviews'):
        _split(game, [])
    assert _groups(game)[5] == 'pp001'  # nothing half-applied


def test_a_pack_another_version_still_has_can_be_removed_from_one_list():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    _split(us)
    _split(jp)
    UserConceptRatingFactory(concept=concept,
                             concept_trophy_group=ConceptTrophyGroup.objects.get(concept=concept, trophy_group_id='pp001'))

    _split(jp, [])

    assert set(_groups(jp).values()) == {'default'}
    assert not TrophyGroup.objects.filter(game=jp, trophy_group_id='pp001').exists()
    assert ConceptTrophyGroup.objects.filter(concept=concept, trophy_group_id='pp001').exists()  # US still has it


def _ctg(game, gid='pp001'):
    return ConceptTrophyGroup.objects.get(concept=game.concept, trophy_group_id=gid)


def test_a_pack_with_reviews_cannot_be_removed():
    game, _ = _bioshock()
    _split(game)
    ReviewFactory(concept_trophy_group=_ctg(game))

    with pytest.raises(CuratedGroupError, match='ratings or reviews'):
        _split(game, [])


def test_a_pack_a_badge_stage_counts_cannot_be_removed():
    # Stage.trophy_groups is an M2M to the concept group: the delete would drop it from the stage silently.
    game, _ = _bioshock()
    _split(game)
    StageFactory().trophy_groups.add(_ctg(game))

    with pytest.raises(CuratedGroupError, match='badge stage'):
        _split(game, [])
    assert _groups(game)[5] == 'pp001'


def test_a_pack_with_a_written_roadmap_cannot_be_removed():
    # Reverses the 2026-11 call to let a roadmap cascade (D1, founder decision D-g3): staff writing is content.
    from trophies.models import Roadmap

    game, _ = _bioshock()
    _split(game)
    Roadmap.objects.create(concept=game.concept, concept_trophy_group=_ctg(game), introduction='Start here.')

    with pytest.raises(CuratedGroupError, match='written roadmap'):
        _split(game, [])
    assert _groups(game)[5] == 'pp001'


def test_an_empty_roadmap_shell_goes_with_its_pack():
    from trophies.models import Roadmap

    game, _ = _bioshock()
    _split(game)
    shell = Roadmap.objects.create(concept=game.concept, concept_trophy_group=_ctg(game))

    _split(game, [])

    assert not ConceptTrophyGroup.objects.filter(concept=game.concept, trophy_group_id='pp001').exists()
    assert not Roadmap.objects.filter(pk=shell.pk).exists()


def test_content_that_arrives_after_the_early_check_still_refuses_the_whole_split(monkeypatch):
    # The early check reads without locks; the guarded delete recounts under them and its refusal rolls the
    # split back.
    from trophies.services import curated_group_service

    game, _ = _bioshock()
    _split(game)
    monkeypatch.setattr(curated_group_service, '_refuse_if_in_use', lambda game, group_id: None)
    UserConceptRatingFactory(concept=game.concept, concept_trophy_group=_ctg(game))

    with pytest.raises(CuratedGroupError, match='gained content'):
        _split(game, [])
    assert _groups(game)[5] == 'pp001'
    assert _ctg(game)


def test_undoing_keeps_a_list_with_psns_own_dlc_grouped():
    game, _ = _bioshock()
    TrophyGroupFactory(game=game, trophy_group_id='001', created_at=LONG_AGO)
    _split(game)

    _split(game, [])

    assert Game.objects.get(pk=game.pk).has_trophy_groups is True


def test_a_new_pack_never_reuses_an_id_being_removed():
    game, _ = _bioshock()
    _split(game, [Pack(name='Old', trophy_ids=(5, 6, 7))])

    result = _split(game, [Pack(name='New', trophy_ids=(5, 6, 7))])

    assert result.group_ids == {'New': 'pp002'} and result.removed_group_ids == ['pp001']


def test_renaming_a_pack_renames_its_concept_group():
    game, _ = _bioshock()
    _split(game)

    _split(game, [Pack(name='The Challenge Rooms', trophy_ids=(5, 6, 7), group_id='pp001')])

    assert _ctg(game).display_name == 'The Challenge Rooms'


def test_an_edit_is_audited_with_its_before_state():
    game, _ = _bioshock()
    _split(game)

    _split(game, [Pack(name='Rooms', trophy_ids=(5, 6, 7), group_id='pp001')])

    latest = AdminAction.objects.filter(action='trophy_groups_curated').order_by('-id').first()
    assert latest.changed == {'curated_groups': [{'pp001': 'Challenge Rooms'}, {'pp001': 'Rooms'}]}


def test_an_unobtainable_trophy_returned_to_the_base_game_is_reported():
    game, trophies = _bioshock()
    _split(game)
    Trophy.objects.filter(pk=trophies[7].pk).update(is_unobtainable=True)

    result = _split(game, [Pack(name='Challenge Rooms', trophy_ids=(5, 6), group_id='pp001')])

    assert result.unobtainable_returned == [7]


# --- Ids across the versions of a game -------------------------------------------------------------------


def test_a_pack_takes_the_id_another_version_gives_it():
    # US split [Zombie Island, Moxxi]; JP split [Moxxi] alone. Numbered per list, JP's Moxxi would be pp001
    # and merge with US's Zombie Island in the concept group (ratings, stages, absorb all match by id).
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept, dlc=(5, 6, 7, 8))
    jp, _ = _bioshock('NPWR00607_00', concept=concept, dlc=(5, 6, 7, 8))
    _split(us, [Pack(name='Zombie Island', trophy_ids=(5, 6)), Pack(name='Moxxi', trophy_ids=(7, 8))])

    result = _split(jp, [Pack(name='moxxi', trophy_ids=(7, 8))])

    assert result.group_ids == {'moxxi': 'pp002'}


def test_a_new_pack_skips_ids_other_versions_use():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    _split(us, [Pack(name='Challenge Rooms', trophy_ids=(5, 6, 7))])

    result = _split(jp, [Pack(name='Something Else', trophy_ids=(5, 6, 7))])

    assert result.group_ids == {'Something Else': 'pp002'}


def test_each_id_is_one_pack_site_wide():
    # A concept merge or a game moving concepts matches groups by id: two packs must never share one.
    first, _ = _bioshock('NPWR00352_00')
    other, _ = _bioshock('NPWR00745_00')  # an unrelated game

    _split(first)
    result = _split(other, [Pack(name='Trials of St. Lucia', trophy_ids=(5, 6, 7))])

    assert result.group_ids == {'Trials of St. Lucia': 'pp002'}


def test_a_list_with_no_concept_can_be_split():
    game, _ = _bioshock()
    Game.objects.filter(pk=game.pk).update(concept=None)
    game.refresh_from_db()

    assert _split(game).group_ids == {'Challenge Rooms': 'pp001'}
    assert _groups(game)[5] == 'pp001'


def test_a_siblings_id_this_list_gives_another_pack_is_not_reused():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    _split(us, [Pack(name='Rooms', trophy_ids=(5, 6, 7))])             # pp001 = Rooms on US
    TrophyGroup.objects.create(game=jp, trophy_group_id='pp001', trophy_group_name='Other', created_at=LONG_AGO)
    Trophy.objects.filter(game=jp, trophy_id=7).update(trophy_group_id='pp001')   # JP's pp001 is another pack

    result = _split(jp, [Pack(name='Other', trophy_ids=(7,), group_id='pp001'), Pack(name='Rooms', trophy_ids=(5, 6))])

    assert result.group_ids == {'Other': 'pp001', 'Rooms': 'pp002'}


def test_running_out_of_ids_is_a_clean_refusal(monkeypatch):
    from trophies.services import curated_group_service
    monkeypatch.setattr(curated_group_service, 'MAX_CURATED_GROUPS', 2)
    first, _ = _bioshock('NPWR00352_00')
    other, _ = _bioshock('NPWR00745_00')
    _split(first)   # pp001

    with pytest.raises(CuratedGroupError, match='ids are in use'):
        _split(other, [Pack(name='A', trophy_ids=(5,)), Pack(name='B', trophy_ids=(6,))])


def test_a_name_is_compared_as_it_is_stored():
    # TrophyGroup.save cleans names (trademark symbols out): re-typed with one, the pack is the same pack.
    game, _ = _bioshock()
    _split(game, [Pack(name='Rooms', trophy_ids=(5, 6, 7))])

    out = _run('NPWR00352_00', '--pack', 'Rooms™=5-7', '--reason', REASON)

    assert 'pp001  Rooms' in out
    assert set(TrophyGroup.objects.filter(game=game).values_list('trophy_group_id', flat=True)) == {'default', 'pp001'}
    with pytest.raises(CuratedGroupError, match='named'):
        _split(game, [Pack(name='Rooms', trophy_ids=(5,)), Pack(name='Rooms™', trophy_ids=(6,))])


def test_a_name_too_long_to_store_is_refused():
    game, _ = _bioshock()

    with pytest.raises(CuratedGroupError, match='characters'):
        _split(game, [Pack(name='x' * 256, trophy_ids=(5,))])


def test_undoing_a_list_that_was_never_split_is_refused():
    game, _ = _bioshock()

    with pytest.raises(CuratedGroupError, match='no curated groups'):
        _split(game, [])
    assert not AdminAction.objects.exists()


# --- What a split refuses --------------------------------------------------------------------------------


@pytest.mark.parametrize('packs, message', [
    ([Pack(name='Rooms', trophy_ids=(0, 5))], 'platinum'),
    ([Pack(name='Rooms', trophy_ids=(99,))], 'not on this list'),
    ([Pack(name='Rooms', trophy_ids=(5,)), Pack(name='More', trophy_ids=(5,))], 'in both'),
    ([Pack(name='Rooms', trophy_ids=(5, 6, 5))], 'twice in "Rooms"'),
    ([Pack(name='  ', trophy_ids=(5,))], 'needs a name'),
    ([Pack(name='Rooms', trophy_ids=())], 'no trophies'),
    ([Pack(name='Rooms', trophy_ids=(5,)), Pack(name='rooms', trophy_ids=(6,))], 'named'),
    ([Pack(name='Rooms', trophy_ids=(5,), group_id='pp007')], 'not a curated group'),
    ([Pack(name='Rooms', trophy_ids=(1, 2, 3, 4, 5, 6, 7))], 'Every base-game trophy'),
])
def test_bad_splits_are_refused_before_anything_moves(packs, message):
    game, _ = _bioshock()

    with pytest.raises(CuratedGroupError, match=message):
        _split(game, packs)
    assert set(_groups(game).values()) == {'default'}
    assert not AdminAction.objects.exists()


def test_psns_own_dlc_cannot_be_split():
    game, trophies = _bioshock()
    TrophyGroupFactory(game=game, trophy_group_id='001', created_at=LONG_AGO)
    Trophy.objects.filter(pk=trophies[7].pk).update(trophy_group_id='001')

    with pytest.raises(CuratedGroupError, match="PSN's own DLC"):
        _split(game)


def test_a_list_without_a_base_group_is_refused():
    game, _ = _bioshock()
    TrophyGroup.objects.filter(game=game).delete()

    with pytest.raises(CuratedGroupError, match='no base group'):
        _split(game)


# --- Per-group standings ---------------------------------------------------------------------------------


def _owner(game, trophies, earned_ids):
    profile = ProfileFactory()
    ProfileGameFactory(profile=profile, game=game)
    for i in earned_ids:
        EarnedTrophyFactory(profile=profile, trophy=trophies[i])
    return profile


def _progress(profile, game):
    return dict(ProfileTrophyGroup.objects.filter(profile=profile, trophy_group__game=game)
                .values_list('trophy_group__trophy_group_id', 'progress'))


def test_a_platinum_without_the_dlc_becomes_base_complete():
    # THE point of the feature: badges read the base group's standing.
    game, trophies = _bioshock()
    hunter = _owner(game, trophies, earned_ids=(0, 1, 2, 3, 4))
    PsnApiService.update_trophy_group_stats([hunter.id], [game.id])
    assert _progress(hunter, game)['default'] < 100

    result = _split(game)

    assert result.owners_rebuilt == 1
    assert _progress(hunter, game) == {'default': 100}


def test_the_rebuild_clears_standings_the_split_made_stale():
    # Upsert alone would keep this: the hunter's only earned trophies moved out of the base group.
    game, trophies = _bioshock()
    hunter = _owner(game, trophies, earned_ids=(5,))
    PsnApiService.update_trophy_group_stats([hunter.id], [game.id])

    _split(game)

    assert set(_progress(hunter, game)) == {'pp001'}


def test_the_rebuild_covers_every_owner_not_just_one_who_syncs(monkeypatch):
    game, trophies = _bioshock()
    hunters = [_owner(game, trophies, earned_ids=(0, 1, 2, 3, 4)) for _ in range(3)]
    stray = ProfileTrophyGroupFactory(trophy_group=TrophyGroup.objects.get(game=game, trophy_group_id='default'),
                                      progress=40)  # a non-owner's leftover row for this list

    from trophies.services import curated_group_service
    monkeypatch.setattr(curated_group_service, 'STANDINGS_BATCH', 1)   # every owner its own batch

    assert rebuild_group_standings(game) == 3
    assert all(set(_progress(h, game)) == {'default'} for h in hunters)  # each owner rebuilt, none synced
    assert not ProfileTrophyGroup.objects.filter(pk=stray.pk).exists()


# --- Sync cannot undo a split ----------------------------------------------------------------------------


def _psn_trophy(trophy_id, group_id='default', **over):
    data = dict(trophy_id=trophy_id, trophy_set_version='01.01', trophy_type=SimpleNamespace(value='bronze'),
                trophy_name=f'T{trophy_id}', trophy_detail='', trophy_icon_url='https://example.com/t.png',
                trophy_group_id=group_id, trophy_progress_target_value=None, trophy_reward_name=None,
                trophy_reward_img_url=None, trophy_rarity=None, trophy_earn_rate=1.0)
    data.update(over)
    return SimpleNamespace(**data)


def test_sync_never_moves_a_curated_lists_trophies_back():
    game, _ = _bioshock()
    stale = Game.objects.get(pk=game.pk)  # read before the split, as a sync job holding it would have
    _split(game)

    trophy, _ = PsnApiService.create_or_update_trophy_from_trophy_data(stale, _psn_trophy(5, trophy_name='Renamed'))

    trophy.refresh_from_db()
    assert trophy.trophy_group_id == 'pp001'
    assert trophy.trophy_name == 'Renamed'  # everything else still follows PSN


def test_sync_takes_psns_own_split_on_a_curated_list():
    # The lock blocks PSN's `default`, not PSN finally giving the trophy a real DLC group of its own.
    game, _ = _bioshock()
    _split(game)

    trophy, _ = PsnApiService.create_or_update_trophy_from_trophy_data(game, _psn_trophy(5, group_id='001'))

    trophy.refresh_from_db()
    assert trophy.trophy_group_id == '001'


def test_sync_never_moves_a_trophy_back_to_the_base_group_of_a_curated_list():
    game, trophies = _bioshock()
    TrophyGroupFactory(game=game, trophy_group_id='001', created_at=LONG_AGO)
    Trophy.objects.filter(pk=trophies[4].pk).update(trophy_group_id='001')
    _split(game)

    trophy, _ = PsnApiService.create_or_update_trophy_from_trophy_data(game, _psn_trophy(4, group_id='default'))

    trophy.refresh_from_db()
    assert trophy.trophy_group_id == '001'


def test_sync_still_moves_trophies_on_a_list_nobody_split():
    game, _ = _bioshock()

    trophy, _ = PsnApiService.create_or_update_trophy_from_trophy_data(game, _psn_trophy(5, group_id='001'))

    trophy.refresh_from_db()
    assert trophy.trophy_group_id == '001'


def _summary(group_id, bronze, name='BioShock'):
    return SimpleNamespace(trophy_group_id=group_id, trophy_group_name=name, trophy_group_detail=None,
                           trophy_group_icon_url='https://example.com/g.png',
                           defined_trophies=SimpleNamespace(bronze=bronze, silver=0, gold=0, platinum=1))


def test_group_sync_never_resets_a_curated_lists_base_counts():
    game, _ = _bioshock()
    stale = Game.objects.get(pk=game.pk)
    _split(game)

    returned, _ = PsnApiService.create_or_update_trophy_groups_from_summary(
        stale, _summary('default', bronze=7, name='BioShock (PSN)'))

    assert returned.defined_trophies['bronze'] == 4  # the lock itself, not the recount after it
    base = TrophyGroup.objects.get(game=game, trophy_group_id='default')
    assert base.defined_trophies['bronze'] == 4  # not PSN's 7, which still counts the Challenge Rooms
    assert base.trophy_group_name == 'BioShock (PSN)'  # name and icon still follow PSN


def test_group_sync_counts_a_curated_lists_base_from_its_rows():
    # A trophy PSN adds later lands in the base group; the base count follows the rows, not PSN's number.
    game, _ = _bioshock()
    _split(game)
    TrophyFactory(game=game, trophy_id=8, trophy_type='bronze')

    PsnApiService.create_or_update_trophy_groups_from_summary(game, _summary('default', bronze=30))

    assert TrophyGroup.objects.get(game=game, trophy_group_id='default').defined_trophies['bronze'] == 5


def test_recount_heals_a_psn_count_written_over_a_curated_base():
    # The race the in-UPDATE lock cannot close: a group sync wrote PSN's count as a split committed.
    game, _ = _bioshock()
    _split(game)
    TrophyGroup.objects.filter(game=game, trophy_group_id='default').update(defined_trophies={'bronze': 7})

    recount_curated_list(game)

    assert TrophyGroup.objects.get(game=game, trophy_group_id='default').defined_trophies['bronze'] == 4


def test_recount_leaves_a_list_nobody_split_alone():
    game, _ = _bioshock()

    recount_curated_list(game)

    assert TrophyGroup.objects.get(game=game, trophy_group_id='default').defined_trophies['bronze'] == 7


def test_every_trophy_sync_recounts_a_curated_list():
    """`_do_sync_trophies` must call recount_curated_list after writing the trophies, so a trophy PSN adds
    to a curated list is counted. Read as an AST, never imported: importing token_keeper builds a live
    TokenKeeper at module level (tokens, worker threads, Redis)."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / 'trophies' / 'token_keeper.py').read_text(encoding='utf-8')
    fns = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == '_do_sync_trophies']
    assert len(fns) == 1, '_do_sync_trophies is gone or duplicated: repoint this test'
    body = fns[0].body
    writes = next(i for i, stmt in enumerate(body) if any(
        isinstance(n, ast.Attribute) and n.attr == 'create_or_update_trophy_from_trophy_data' for n in ast.walk(stmt)))
    recount = [i for i, stmt in enumerate(body) if any(
        isinstance(n, ast.Call) and getattr(n.func, 'id', None) == 'recount_curated_list' for n in ast.walk(stmt))]
    assert recount and recount[0] > writes, 'the trophy sync no longer recounts a curated list after writing'


def test_group_sync_still_updates_psns_own_groups_on_a_curated_list():
    game, _ = _bioshock()
    TrophyGroupFactory(game=game, trophy_group_id='001', created_at=LONG_AGO, defined_trophies={'bronze': 1})
    _split(game)

    PsnApiService.create_or_update_trophy_groups_from_summary(game, _summary('001', bronze=5, name='Real DLC'))

    assert TrophyGroup.objects.get(game=game, trophy_group_id='001').defined_trophies['bronze'] == 5


def test_group_sync_still_updates_base_counts_on_a_list_nobody_split():
    game, _ = _bioshock()

    PsnApiService.create_or_update_trophy_groups_from_summary(game, _summary('default', bronze=9))

    assert TrophyGroup.objects.get(game=game, trophy_group_id='default').defined_trophies['bronze'] == 9


def _title(game, has_trophy_groups):
    counts = SimpleNamespace(bronze=7, silver=0, gold=0, platinum=1)
    return SimpleNamespace(np_communication_id=game.np_communication_id, np_service_name='trophy',
                           trophy_set_version='01.01', title_name='BioShock', title_detail='', title_icon_url='',
                           title_platform=[SimpleNamespace(value='PS3')], has_trophy_groups=has_trophy_groups,
                           defined_trophies=counts)


def test_the_library_walk_keeps_a_curated_list_grouped():
    # PSN calls these lists group-less; False would hide the group nav, the DLC toggle and the DLC chip.
    game, _ = _bioshock()
    _split(game)

    PsnApiService.create_or_update_game(_title(game, has_trophy_groups=False))

    assert Game.objects.get(pk=game.pk).has_trophy_groups is True


def test_the_library_walk_still_follows_psn_for_other_lists():
    game, _ = _bioshock()
    Game.objects.filter(pk=game.pk).update(has_trophy_groups=True)

    PsnApiService.create_or_update_game(_title(game, has_trophy_groups=False))

    assert Game.objects.get(pk=game.pk).has_trophy_groups is False


# --- Readers that must not read a curated group as new PSN DLC -------------------------------------------


def test_the_dlc_detector_ignores_curated_groups():
    # Counted as DLC, the detector rewrites every owner's PSN-weighted progress count-based.
    game, _ = _bioshock()
    _split(game)
    TrophyGroup.objects.filter(game=game, trophy_group_id='pp001').update(created_at=timezone.now())  # not backdated
    out = StringIO()

    call_command('detect_dlc_and_refresh', '--since', (timezone.now() - timedelta(days=1)).isoformat(),
                 '--dry-run', stdout=out)

    assert 'Scanned 0 new trophy group(s)' in out.getvalue()


def _recently_added_dlc():
    from trophies.views.game_views import RecentlyAddedView
    request = RequestFactory().get(reverse('recently_added'), {'category': 'dlc'})
    request.user = AnonymousUser()
    view = RecentlyAddedView()
    view.request, view.kwargs = request, {}
    return list(view.get_queryset().values_list('trophy_group_id', flat=True))


def test_recently_added_does_not_list_curated_groups_as_new_dlc():
    game, _ = _bioshock()
    _split(game)
    TrophyGroup.objects.filter(game=game, trophy_group_id='pp001').update(created_at=timezone.now())
    TrophyGroupFactory(game=game, trophy_group_id='001', created_at=timezone.now())

    assert _recently_added_dlc() == ['001']


def test_a_split_does_not_change_the_lists_fingerprint():
    # Otherwise every other version of the game would look different and send its joins to review.
    game, _ = _bioshock()
    other, _ = _bioshock('NPWR00607_00')
    before = trophy_fingerprint(game)

    _split(game)

    assert trophy_fingerprint(game) == before
    assert 'trophy_group_count_diff' not in compare_trophy_metrics(game, other)['flag_reasons']


# --- The command -----------------------------------------------------------------------------------------


@pytest.mark.parametrize('spec, ids', [('54-56', (54, 55, 56)), ('54, 56-57', (54, 56, 57)), ('7', (7,))])
def test_parse_ids(spec, ids):
    assert parse_ids(spec) == ids


@pytest.mark.parametrize('spec', ['56-54', 'x', '', ' , '])
def test_parse_ids_refuses_nonsense(spec):
    with pytest.raises(CommandError):
        parse_ids(spec)


def test_parse_pack_keeps_an_equals_sign_in_the_name():
    assert parse_pack('Mad Moxxi = Underdome=56-60') == ('Mad Moxxi = Underdome', (56, 57, 58, 59, 60))
    with pytest.raises(CommandError):
        parse_pack('54-65')


def _run(*args):
    out, err = StringIO(), StringIO()
    call_command('curate_trophy_groups', *args, stdout=out, stderr=err)
    return out.getvalue()


def test_the_command_splits_every_version_named():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)

    out = _run('NPWR00352_00', 'NPWR00607_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON)

    assert _groups(us)[5] == _groups(jp)[5] == 'pp001'
    assert out.count('Applied: BioShock') == 2
    assert AdminAction.objects.filter(action='trophy_groups_curated').count() == 2


def test_the_command_dry_run_saves_nothing():
    game, _ = _bioshock()

    out = _run('NPWR00352_00', '--pack', 'Challenge Rooms=5-7', '--dry-run')

    assert 'Would apply: BioShock' in out and 'pp001' in out
    assert _groups(game)[5] == 'default'


def test_the_command_keeps_a_packs_id_by_name_when_editing():
    game, _ = _bioshock(dlc=(5, 6, 7, 8))
    _run('NPWR00352_00', '--pack', 'Zombie Island=5-8', '--reason', REASON)

    _run('NPWR00352_00', '--pack', 'Moxxi=7-8', '--pack', 'zombie island=5-6', '--reason', REASON)

    assert [_groups(game)[t] for t in (5, 6, 7, 8)] == ['pp001', 'pp001', 'pp002', 'pp002']


def test_the_command_clear_undoes_a_split():
    game, _ = _bioshock()
    _run('NPWR00352_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON)

    _run('NPWR00352_00', '--clear', '--reason', 'undo')

    assert set(_groups(game).values()) == {'default'}


def test_the_command_reports_lists_it_could_not_split():
    _bioshock()

    with pytest.raises(CommandError, match='NPWR99999_00'):
        _run('NPWR00352_00', 'NPWR99999_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON)


@pytest.mark.parametrize('args', [('NPWR00352_00',), ('NPWR00352_00', '--clear', '--pack', 'X=5')])
def test_the_command_needs_packs_or_clear_not_both(args):
    with pytest.raises(CommandError, match='--pack'):
        _run(*args)


# --- The trophy grid (page half) -------------------------------------------------------------------------

SPLIT_COPY = ('PSN lists these trophies in the base game. We split into their respective DLCs so each '
              'trophy counts as it should.')


def _grid(groups, **over):
    from django.template.loader import render_to_string
    trophy = {'trophy_id': 1, 'trophy_type': 'bronze', 'trophy_name': 'T1', 'trophy_detail': '',
              'trophy_icon_url': 'https://psn/t1.png', 'earn_rate': 0.5, 'trophy_earn_rate': '50.0',
              'progress_target_value': None}
    ctx = {'trophies': {gid: [dict(trophy)] for gid in groups}, 'groups': groups, 'earned': {},
           'group_pct': {}, 'group_totals': {}, 'profile': None, 'show_group_nav': True, 'id_prefix': ''}
    ctx.update(over)
    return render_to_string('trophies/partials/trophy_grid/grid.html', ctx)


def _group(name, icon='', curated=False):
    return {'trophy_group_name': name, 'trophy_group_icon_url': icon, 'is_curated': curated,
            'defined_trophies': {'bronze': 1, 'silver': 0, 'gold': 0, 'platinum': 0}}


def _section(html, gid):
    """One group's <section>, so an assertion cannot match another group's markup."""
    start = html.index(f'id="trophy-group-{gid}"')
    end = html.find('<section', start)
    return html[start:end if end != -1 else len(html)]


def test_a_curated_group_wears_the_pp_emblem_and_the_split_mark():
    html = _grid({'default': _group('BioShock', icon='https://psn/base.png'),
                  'pp001': _group('Challenge Rooms', curated=True)})

    pack = _section(html, 'pp001')
    assert 'gd-emblem' in pack and 'images/logo.png' in pack
    assert 'data-gd-split' in pack and SPLIT_COPY in pack
    assert 'Split by Platinum Pursuit' in pack and 'Split by PP' in pack
    base = _section(html, 'default')
    assert 'https://psn/base.png' in base and 'gd-emblem' not in base and 'data-gd-split' not in base


def test_the_nav_chips_wear_the_emblem_too():
    html = _grid({'default': _group('BioShock', icon='https://psn/base.png'),
                  'pp001': _group('Challenge Rooms', curated=True)})

    nav = html[html.index('gd-groupnav'):html.index('<section')]
    chip = nav[nav.index('#trophy-group-pp001'):]
    assert 'gd-groupnav__icon gd-emblem' in chip[:chip.index('</a>')]


def test_the_jump_menu_wears_the_emblem_too():
    groups = {'default': _group('Base', icon='https://psn/base.png')}
    groups.update({f'00{i}': _group(f'Pack {i}', icon=f'https://psn/{i}.png') for i in range(1, 9)})
    groups['pp001'] = _group('Curated', curated=True)

    html = _grid(groups)

    menu = html[html.index('data-gd-jumpmenu'):html.index('<section')]
    row = menu[menu.index('#trophy-group-pp001'):]
    assert 'gd-emblem' in row[:row.index('</a>')]


def test_a_group_psn_sent_no_icon_for_is_never_a_broken_image():
    html = _grid({'default': _group('BioShock', icon='')})

    assert '<img src=""' not in html
    assert 'gd-gicon-none' in _section(html, 'default')


def test_the_page_marks_curated_groups_for_the_grid():
    from trophies.views.game_views import build_trophy_groups
    game, _ = _bioshock()
    _split(game)

    groups = build_trophy_groups(game)

    assert groups['pp001']['is_curated'] is True and groups['default']['is_curated'] is False


def test_the_split_mark_closes_like_the_jump_menu():
    """No JS test runner: a source pin that trophy-grid.js light-dismisses the Split mark's <details>
    (outside click, Escape) through the same selector as the jump menu."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / 'static' / 'js' / 'trophy-grid.js').read_text(encoding='utf-8')
    body = js[js.index('function openMenus()'):]
    body = body[:body.index('}')]
    assert '[data-gd-split][open]' in body and '[data-gd-jumpmenu][open]' in body


# --- Versions with the same list (page half) -------------------------------------------------------------


def test_versions_with_the_same_list_are_found_whatever_the_names():
    from trophies.services.curated_group_service import same_list_versions
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    Trophy.objects.filter(game=jp).update(trophy_name='Translated')   # a regional list's names differ
    other, _ = _bioshock('NPWR09999_00', concept=concept, dlc=(5, 6))  # a different list

    assert same_list_versions(us) == [jp]
    assert same_list_versions(GameFactory(concept=None)) == []


def test_the_command_splits_same_list_versions_by_default():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)

    out = _run('NPWR00352_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON)

    assert _groups(jp)[5] == 'pp001'
    assert 'NPWR00607_00 has the same list as NPWR00352_00' in out


def test_the_command_can_skip_same_list_versions():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)

    _run('NPWR00352_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON, '--no-siblings')

    assert _groups(us)[5] == 'pp001' and _groups(jp)[5] == 'default'


def test_naming_both_versions_splits_each_once():
    concept = ConceptFactory()
    _bioshock('NPWR00352_00', concept=concept)
    _bioshock('NPWR00607_00', concept=concept)

    out = _run('NPWR00352_00', 'NPWR00607_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON)

    assert out.count('Applied: BioShock') == 2
    assert AdminAction.objects.filter(action='trophy_groups_curated').count() == 2


def test_the_admin_shows_the_lock_but_cannot_set_it():
    from django.contrib import admin
    from trophies.models import Game as GameModel
    model_admin = admin.site._registry[GameModel]

    assert 'trophy_groups_curated' in model_admin.get_readonly_fields(None)
    assert any('trophy_groups_curated' in opts['fields'] for _, opts in model_admin.fieldsets)


def test_a_version_psn_groups_differently_is_not_the_same_list():
    # Taking the split, it would be refused half-way: PSN already files trophy 7 in its own DLC there.
    from trophies.services.curated_group_service import same_list_versions
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    TrophyGroupFactory(game=jp, trophy_group_id='001', created_at=LONG_AGO)
    Trophy.objects.filter(game=jp, trophy_id=7).update(trophy_group_id='001')

    assert same_list_versions(us) == []


def test_a_split_version_still_matches_one_not_yet_split():
    from trophies.services.curated_group_service import same_list_versions
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    _split(us)

    assert same_list_versions(us) == [jp]


def test_clearing_passes_over_a_version_that_was_never_split():
    concept = ConceptFactory()
    us, _ = _bioshock('NPWR00352_00', concept=concept)
    _bioshock('NPWR00607_00', concept=concept)
    _run('NPWR00352_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON, '--no-siblings')

    out = _run('NPWR00352_00', '--clear', '--reason', 'undo')   # no CommandError

    assert 'NPWR00607_00 has the same list but was never split: skipped.' in out
    assert set(_groups(us).values()) == {'default'}


def test_clearing_undoes_a_same_list_version_too():
    concept = ConceptFactory()
    _bioshock('NPWR00352_00', concept=concept)
    jp, _ = _bioshock('NPWR00607_00', concept=concept)
    _run('NPWR00352_00', '--pack', 'Challenge Rooms=5-7', '--reason', REASON)

    out = _run('NPWR00352_00', '--clear', '--reason', 'undo')

    assert 'it is undone too' in out
    assert set(_groups(jp).values()) == {'default'}
