"""Find base-game trophies a platinum did not need: DLC that PSN files in the base list.

A platinum requires every base-game trophy, so a base trophy that platinum holders got their
platinum WITHOUT (never earned, or earned after the platinum popped) is not really base game. On
some lists, mostly PS3, PSN puts a DLC pack's trophies in the `default` group on every endpoint
(BioShock PS3's Challenge Rooms, IDs 54 to 65), so sync cannot split them. This finds those lists
for staff to split by hand. It only reads.

Two blind spots: a list with no platinum, and a list with fewer independent, dated platinums on the
site than `min_holders`. And a list PSN grew after people platted (Flamecraft's 3 added base
trophies, found Nov 2026) looks the same as merged DLC, which is why the result goes to staff rather
than straight into the data.
"""

from collections import Counter
from dataclasses import dataclass

from django.db.models import Count, F, Q

from trophies.models import EarnedTrophy, Game, Trophy

BASE_GROUP = 'default'
# The most recent platinum holders checked per game. Enough to tell DLC most hunters skipped from a
# trophy one hunter's broken sync is missing. It also bounds the rows read: the counting query only
# probes (holder, base trophy) pairs on the unique (profile, trophy) index.
DEFAULT_SAMPLE_SIZE = 25
# A trophy is flagged only when at least this many holders platted without it. One holder is not
# evidence: a partly synced library (rows missing) looks exactly like a skipped DLC pack.
DEFAULT_MIN_HOLDERS = 2


@dataclass(frozen=True)
class SuspectTrophy:
    trophy_id: int        # PSN's trophy id within the list, as staff see it
    name: str
    trophy_type: str
    holders_without: int  # sampled holders whose platinum came without this trophy


@dataclass(frozen=True)
class MergedDlcFinding:
    game: Game
    holders_checked: int
    trophies: list[SuspectTrophy]


def find_merged_dlc(game, *, sample_size=DEFAULT_SAMPLE_SIZE, min_holders=DEFAULT_MIN_HOLDERS):
    """The base-game trophies `game`'s platinum did not need, or None when there is nothing to report
    (no platinum, too few dated holders to judge, or every base trophy was needed)."""
    platinum = Trophy.objects.filter(game=game, trophy_type='platinum').values_list('id', flat=True).first()
    if platinum is None:
        return None

    # Undated platinums are skipped: without the moment it popped, "earned after" means nothing.
    # DESC NULLS LAST on purpose (same result, nulls are filtered out): it cannot be served by walking
    # the earned_date_time index backwards, which for an old PS3 list would scan every trophy earned
    # site-wide since its 25th most recent platinum. The planner takes the trophy index instead.
    holders = list(
        EarnedTrophy.objects.filter(trophy_id=platinum, earned=True, earned_date_time__isnull=False)
        .order_by(F('earned_date_time').desc(nulls_last=True))
        .values_list('profile_id', 'earned_date_time')[:sample_size]
    )
    # Holders whose platinum shares its exact timestamp with another sampled holder are not
    # independent witnesses: two hunters do not platinum the same list in the same second. Copied or
    # edited trophy data does exactly that, dated before nearly every trophy the platinum required,
    # and two copies cleared min_holders on their own: Tales of Symphonia, Dyad and Dungeon Siege III
    # were flagged whole that way (Nov 2026, the same accounts across all three).
    stamps = Counter(platinum_at for _, platinum_at in holders)
    holders = [(profile_id, platinum_at) for profile_id, platinum_at in holders if stamps[platinum_at] == 1]
    if len(holders) < min_holders:
        return None

    base_trophies = list(
        Trophy.objects.filter(game=game, trophy_group_id=BASE_GROUP)
        .exclude(id=platinum)
        .order_by('trophy_id')
        .values_list('id', 'trophy_id', 'trophy_name', 'trophy_type')
    )
    # Per holder: a base trophy earned at or before THEIR OWN platinum, or with no date (no evidence
    # either way, so it counts as needed). `earned=True` matters: sync stores a row for every trophy,
    # so "never earned" is usually an unearned, undated row, which must not count as needed. The
    # top-level holder and trophy lists keep this to index probes of (holder, base trophy) pairs;
    # without them the per-holder OR read each sampled hunter's whole library.
    needed = Q()
    for profile_id, platinum_at in holders:
        needed |= Q(profile_id=profile_id) & (
            Q(earned_date_time__lte=platinum_at) | Q(earned_date_time__isnull=True)
        )
    needed_by = dict(
        EarnedTrophy.objects.filter(
            needed,
            profile_id__in=[profile_id for profile_id, _ in holders],
            trophy_id__in=[pk for pk, *_ in base_trophies],
            earned=True,
        )
        .values('trophy_id')
        .annotate(n=Count('id'))
        .values_list('trophy_id', 'n')
    )

    suspects = []
    for pk, trophy_id, name, trophy_type in base_trophies:
        without = len(holders) - needed_by.get(pk, 0)
        if without >= min_holders:
            suspects.append(SuspectTrophy(trophy_id, name, trophy_type, without))
    if not suspects:
        return None
    return MergedDlcFinding(game=game, holders_checked=len(holders), trophies=suspects)
