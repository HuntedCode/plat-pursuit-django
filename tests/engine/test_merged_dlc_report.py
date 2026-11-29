"""Merged-DLC detection: base-game trophies a platinum did not need (trophies/services/merged_dlc_service.py)
and the read-only staff report over it (report_merged_dlc).

The case it exists for is BioShock PS3: PSN lists the Challenge Rooms DLC (IDs 54 to 65) in the base
group on every endpoint, so its hunters got the platinum first and the Challenge Rooms after, or never.
"""

import itertools
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tests.factories import EarnedTrophyFactory, GameFactory, ProfileFactory, TrophyFactory
from trophies.management.commands.report_merged_dlc import id_ranges
from trophies.services.merged_dlc_service import find_merged_dlc

pytestmark = pytest.mark.django_db

PLAT_AT = timezone.now() - timedelta(days=30)
BEFORE = PLAT_AT - timedelta(days=1)
AFTER = PLAT_AT + timedelta(days=1)
# Stands in for "the same moment as this holder's own platinum" in an `earned` map.
SAME_AS_PLATINUM = object()
# Each holder's platinum is a second apart by default: holders sharing an exact platinum timestamp
# are treated as copies of one another and set aside (see the copied-data tests).
_STAGGER = itertools.count()


def _list(np='NPWR00352_00', base=3, extra_groups=(), plats=0):
    """A list with a platinum (trophy 0) and `base` base-game trophies (1..base), plus any trophies
    named in `extra_groups` as (trophy_id, group_id)."""
    game = GameFactory(np_communication_id=np, title_name='BioShock', title_platform=['PS3'], plats_earned_count=plats)
    trophies = {0: TrophyFactory(game=game, trophy_id=0, trophy_type='platinum', trophy_name='Platinum')}
    for i in range(1, base + 1):
        trophies[i] = TrophyFactory(game=game, trophy_id=i, trophy_name=f'Base {i}')
    for trophy_id, group in extra_groups:
        trophies[trophy_id] = TrophyFactory(game=game, trophy_id=trophy_id, trophy_group_id=group, trophy_name=f'T{trophy_id}')
    return game, trophies


def _holder(trophies, earned, platinum_at=None):
    """A profile with the platinum at `platinum_at` (default: a second-staggered moment near PLAT_AT,
    unique per holder) and each trophy id in `earned` at the given time."""
    if platinum_at is None:
        platinum_at = PLAT_AT - timedelta(seconds=next(_STAGGER))
    profile = ProfileFactory()
    EarnedTrophyFactory(profile=profile, trophy=trophies[0], earned_date_time=platinum_at)
    for trophy_id, at in earned.items():
        at = platinum_at if at is SAME_AS_PLATINUM else at
        EarnedTrophyFactory(profile=profile, trophy=trophies[trophy_id], earned_date_time=at)
    return profile


def _all_base(trophies, at=BEFORE, skip=()):
    return {i: at for i, t in trophies.items() if i and t.trophy_group_id == 'default' and i not in skip}


def _flagged(finding):
    return [t.trophy_id for t in finding.trophies] if finding else []


# --- The service's judgement --------------------------------------------------


def test_a_trophy_two_holders_platted_without_is_flagged_and_needed_ones_are_not():
    game, trophies = _list(base=3)
    _holder(trophies, _all_base(trophies, skip={3}))
    _holder(trophies, _all_base(trophies, skip={3}))
    _holder(trophies, _all_base(trophies))  # this one bought the DLC

    finding = find_merged_dlc(game)

    assert _flagged(finding) == [3]
    assert finding.holders_checked == 3
    assert finding.trophies[0].holders_without == 2


def test_earned_after_the_platinum_counts_as_not_needed():
    # BioShock: xSkiLL93's platinum came on 2008-12-25, every Challenge Room after it.
    game, trophies = _list(base=3)
    for _ in range(2):
        _holder(trophies, {**_all_base(trophies), 3: AFTER})

    assert _flagged(find_merged_dlc(game)) == [3]


def test_one_holder_is_not_evidence():
    # A partly synced library is missing rows in exactly the way a skipped DLC pack is.
    game, trophies = _list(base=3)
    _holder(trophies, _all_base(trophies, skip={3}))
    _holder(trophies, _all_base(trophies))

    assert find_merged_dlc(game) is None


def test_earned_at_the_same_moment_as_the_platinum_was_needed():
    # The last base trophy and the platinum pop together.
    game, trophies = _list(base=3)
    for _ in range(2):
        _holder(trophies, {**_all_base(trophies), 3: SAME_AS_PLATINUM})

    assert find_merged_dlc(game) is None


def test_an_undated_trophy_is_no_evidence_either_way():
    game, trophies = _list(base=3)
    for _ in range(2):
        _holder(trophies, {**_all_base(trophies), 3: None})

    assert find_merged_dlc(game) is None


def test_an_unearned_row_is_not_needed():
    # What prod actually holds: sync writes a row for EVERY trophy, so "never earned" is usually an
    # earned=False, undated row, not a missing one. It must not pass for "undated, so needed".
    game, trophies = _list(base=3)
    for _ in range(2):
        profile = _holder(trophies, _all_base(trophies, skip={3}))
        EarnedTrophyFactory(profile=profile, trophy=trophies[3], earned=False, earned_date_time=None)

    assert _flagged(find_merged_dlc(game)) == [3]


def test_each_holder_is_judged_against_their_own_platinum():
    # A platted early, B later; both earned trophy 3 in between. Only A platted without it.
    game, trophies = _list(base=3)
    early, late = PLAT_AT - timedelta(days=10), PLAT_AT
    between = PLAT_AT - timedelta(days=5)
    _holder(trophies, {**_all_base(trophies, at=early - timedelta(days=1)), 3: between}, platinum_at=early)
    _holder(trophies, {**_all_base(trophies, at=early - timedelta(days=1)), 3: between}, platinum_at=late)

    assert find_merged_dlc(game) is None
    finding = find_merged_dlc(game, min_holders=1)
    assert [(t.trophy_id, t.holders_without) for t in finding.trophies] == [(3, 1)]


def test_holders_sharing_a_platinum_timestamp_are_not_witnesses():
    # Nov 2026: copied or edited trophy data put the same platinum second on several accounts, dated
    # before nearly every trophy it required, and flagged Tales of Symphonia, Dyad and Dungeon Siege
    # III whole. Two copies are one witness at most, and here not even that.
    game, trophies = _list(base=3)
    copied_at = PLAT_AT - timedelta(days=3000)
    for _ in range(3):
        _holder(trophies, {1: AFTER, 2: AFTER, 3: AFTER}, platinum_at=copied_at)
    _holder(trophies, _all_base(trophies))

    assert find_merged_dlc(game, min_holders=1) is None


def test_independent_holders_still_count_beside_copies():
    game, trophies = _list(base=3)
    copied_at = PLAT_AT - timedelta(days=3000)
    for _ in range(2):
        _holder(trophies, {1: AFTER, 2: AFTER, 3: AFTER}, platinum_at=copied_at)
    for _ in range(2):
        _holder(trophies, _all_base(trophies, skip={3}))

    finding = find_merged_dlc(game)

    assert _flagged(finding) == [3]
    assert finding.holders_checked == 2  # the copies are set aside, not counted


def test_trophies_psn_already_puts_in_a_dlc_group_are_ignored():
    game, trophies = _list(base=2, extra_groups=[(3, '001')])
    for _ in range(2):
        _holder(trophies, _all_base(trophies))  # nobody bought pack 001

    assert find_merged_dlc(game) is None


def test_undated_platinums_are_not_sampled():
    game, trophies = _list(base=2)
    for _ in range(2):
        profile = ProfileFactory()
        EarnedTrophyFactory(profile=profile, trophy=trophies[0], earned_date_time=None)

    assert find_merged_dlc(game) is None  # "after the platinum" means nothing without its date


def test_a_list_with_no_platinum_cannot_be_judged():
    game = GameFactory()
    TrophyFactory(game=game, trophy_id=1)

    assert find_merged_dlc(game) is None


def test_the_sample_takes_the_most_recent_holders():
    game, trophies = _list(base=3)
    long_ago = PLAT_AT - timedelta(days=400)
    for i in range(2):  # older holders, who skipped trophy 3
        _holder(trophies, _all_base(trophies, at=long_ago - timedelta(days=1), skip={3}),
                platinum_at=long_ago - timedelta(seconds=i))
    for _ in range(2):  # recent holders, who have everything
        _holder(trophies, _all_base(trophies))

    assert find_merged_dlc(game, sample_size=2) is None
    assert _flagged(find_merged_dlc(game, sample_size=4)) == [3]


def test_min_holders_is_respected():
    game, trophies = _list(base=3)
    for _ in range(3):
        _holder(trophies, _all_base(trophies, skip={3}))

    assert _flagged(find_merged_dlc(game, min_holders=3)) == [3]
    assert find_merged_dlc(game, min_holders=4) is None


# --- The report command -------------------------------------------------------


def _report(*args):
    out, err = StringIO(), StringIO()
    call_command('report_merged_dlc', *args, stdout=out, stderr=err)
    return out.getvalue()


def test_the_report_names_the_list_and_its_trophy_ids():
    game, trophies = _list(base=4, plats=2)
    for _ in range(2):
        _holder(trophies, _all_base(trophies, skip={3, 4}))

    lines = _report().splitlines()

    header = next(line for line in lines if 'NPWR00352_00' in line)
    assert header == 'BioShock (PS3) NPWR00352_00: 2 trophies not needed for the platinum, IDs 3-4'
    assert any(line.split()[:2] == ['3', 'bronze'] and '(2 of 2 holders platted without it)' in line for line in lines)
    assert lines[-1] == "Checked 1 list(s); 1 have base-game trophies their platinum did not need."


def test_lists_with_too_few_platinums_are_not_checked():
    # plats_earned_count below --min-holders: nothing could be flagged, so the list is not even read.
    game, trophies = _list(base=3, plats=1)
    for _ in range(2):
        _holder(trophies, _all_base(trophies, skip={3}))

    assert _report().splitlines()[-1] == "Checked 0 list(s); 0 have base-game trophies their platinum did not need."


def test_the_platform_filter():
    game, trophies = _list(base=3, plats=2)
    for _ in range(2):
        _holder(trophies, _all_base(trophies, skip={3}))

    assert 'Checked 0 list(s)' in _report('--platform', 'PS4').splitlines()[-1]
    assert 'Checked 1 list(s); 1 have' in _report('--platform', 'PS3').splitlines()[-1]


def test_one_list_by_id_even_below_the_platinum_threshold():
    game, trophies = _list(base=3, plats=0)  # a stale denorm must not hide a list staff asked for
    for _ in range(2):
        _holder(trophies, _all_base(trophies, skip={3}))

    assert 'Checked 1 list(s); 1 have' in _report('--game', 'NPWR00352_00').splitlines()[-1]


def test_an_unknown_list_is_a_clean_error():
    with pytest.raises(CommandError, match='NPWR99999_00'):
        _report('--game', 'NPWR99999_00')


@pytest.mark.parametrize('args', [
    ('--sample', '0'), ('--min-holders', '0'), ('--sample', '2', '--min-holders', '3'),
    ('--limit', '0'), ('--limit', '-5'),
    ('--game', 'NPWR00352_00', '--platform', 'PS3'), ('--game', 'NPWR00352_00', '--limit', '5'),
])
def test_impossible_settings_are_refused(args):
    with pytest.raises(CommandError):
        _report(*args)


def test_the_report_writes_nothing():
    game, trophies = _list(base=3, plats=2)
    for _ in range(2):
        _holder(trophies, _all_base(trophies, skip={3}))

    with CaptureQueriesContext(connection) as queries:
        _report()

    writes = [q['sql'] for q in queries if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
    assert writes == []


def _flagged_lists(np_ids_and_plats):
    for np, plats in np_ids_and_plats:
        game, trophies = _list(np=np, base=3, plats=plats)
        for _ in range(2):
            _holder(trophies, _all_base(trophies, skip={3}))


def test_limit_takes_the_most_platted_lists_first():
    _flagged_lists([('NPWR00001_00', 5), ('NPWR00002_00', 50)])

    out = _report('--limit', '1')

    assert 'NPWR00002_00' in out and 'NPWR00001_00' not in out


def test_the_platform_is_matched_whatever_its_case():
    _flagged_lists([('NPWR00001_00', 2)])

    assert 'Checked 1 list(s); 1 have' in _report('--platform', 'ps3').splitlines()[-1]


def test_sample_and_min_holders_reach_the_service():
    _flagged_lists([('NPWR00001_00', 5)])  # 2 dated holders skipped trophy 3

    assert 'Checked 1 list(s); 0 have' in _report('--min-holders', '3').splitlines()[-1]
    assert '(1 of 1 holders platted without it)' in _report('--sample', '1', '--min-holders', '1')


def test_one_failing_list_is_skipped_and_named_not_fatal(monkeypatch):
    _flagged_lists([('NPWR00001_00', 5), ('NPWR00002_00', 50)])
    from trophies.management.commands import report_merged_dlc
    real = report_merged_dlc.find_merged_dlc

    def timing_out_on_one(game, **kwargs):
        if game.np_communication_id == 'NPWR00002_00':
            raise OperationalError('canceling statement due to statement timeout')
        return real(game, **kwargs)
    monkeypatch.setattr(report_merged_dlc, 'find_merged_dlc', timing_out_on_one)

    lines = _report().splitlines()

    assert any('1 list(s) failed and were skipped' in line and 'NPWR00002_00' in line for line in lines)
    assert any(line.startswith('BioShock (PS3) NPWR00001_00:') for line in lines)  # the run carried on
    assert lines[-1] == "Checked 2 list(s); 1 have base-game trophies their platinum did not need."


@pytest.mark.parametrize('ids, expected', [
    ([54, 55, 56, 57], '54-57'),
    ([60, 54, 55], '54-55, 60'),
    ([7], '7'),
])
def test_id_ranges(ids, expected):
    assert id_ranges(ids) == expected
