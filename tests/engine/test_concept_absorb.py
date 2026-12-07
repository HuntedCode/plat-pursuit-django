"""Spine tests for Concept.absorb().

absorb() migrates all related data from a doomed concept onto a survivor before
the doomed one is deleted (called by Game.add_concept on reassignment). It is the
highest-blast-radius method in the engine: a mistake here silently corrupts or
destroys user data, and it has done so historically.

The most important cases here are the CASCADE-survival regressions: ratings and
reviews FK ConceptTrophyGroup with on_delete=CASCADE, so absorb() must re-point
their concept_trophy_group onto the SURVIVOR's equivalent CTG (matched by
trophy_group_id), not merely change `concept`. If it doesn't, the row keeps
pointing at the doomed concept's duplicate CTG and rides its cascade-delete into
oblivion when the doomed concept is removed. That was the historical review/rating
loss bug (see CLAUDE.md "absorb() CTG-Cascade Trap").

Each test ends by actually deleting the doomed concept, so the cascade really
fires — a test that only checks the re-point without deleting would pass even if
the bug regressed.
"""

import pytest

from trophies.models import Concept, UserConceptRating
from trophies.services.concept_merge import Exemption, exempt_delete
from tests.factories import (
    CommentFactory,
    ConceptFactory,
    ConceptTrophyGroupFactory,
    ProfileFactory,
    ReviewFactory,
    UserConceptRatingFactory,
)

pytestmark = pytest.mark.django_db


# --- basic migration behavior -------------------------------------------------


def test_absorb_into_self_is_noop():
    concept = ConceptFactory(title_ids=["CUSA00001_00"])
    concept.absorb(concept)
    concept.refresh_from_db()
    assert concept.title_ids == ["CUSA00001_00"]


def test_absorb_migrates_comments():
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    comment = CommentFactory(concept=doomed)

    survivor.absorb(doomed)

    comment.refresh_from_db()
    assert comment.concept_id == survivor.id


def test_absorb_merges_and_dedups_title_ids():
    survivor = ConceptFactory(title_ids=["A", "B"])
    doomed = ConceptFactory(title_ids=["B", "C"])

    survivor.absorb(doomed)

    survivor.refresh_from_db()
    assert survivor.title_ids == ["A", "B", "C"]


def test_absorb_repoints_a_unique_ctg():
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    ctg = ConceptTrophyGroupFactory(
        concept=doomed, trophy_group_id="001", display_name="DLC 1"
    )

    survivor.absorb(doomed)

    ctg.refresh_from_db()
    assert ctg.concept_id == survivor.id


def test_absorb_leaves_duplicate_ctg_on_doomed_concept():
    # Both concepts have a 'default' CTG. The doomed one is a duplicate
    # (survivor already has that trophy_group_id), so it is left on the doomed
    # concept to cascade-delete; the survivor keeps exactly one.
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    ConceptTrophyGroupFactory(concept=survivor, trophy_group_id="default")
    doomed_ctg = ConceptTrophyGroupFactory(concept=doomed, trophy_group_id="default")

    survivor.absorb(doomed)

    doomed_ctg.refresh_from_db()
    assert doomed_ctg.concept_id == doomed.id  # not moved
    assert survivor.concept_trophy_groups.filter(trophy_group_id="default").count() == 1


# --- CTG-cascade regressions (the crown jewel) --------------------------------


def test_rating_on_duplicate_ctg_survives_cascade():
    """A DLC rating on the doomed concept's duplicate CTG must be re-pointed onto
    the survivor's equivalent CTG and survive the doomed concept's deletion."""
    profile = ProfileFactory()
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    survivor_ctg = ConceptTrophyGroupFactory(
        concept=survivor, trophy_group_id="001", display_name="DLC"
    )
    doomed_ctg = ConceptTrophyGroupFactory(
        concept=doomed, trophy_group_id="001", display_name="DLC"
    )
    rating = UserConceptRatingFactory(
        profile=profile, concept=doomed, concept_trophy_group=doomed_ctg
    )

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)  # fires the CASCADE that would kill a mis-pointed rating

    rating.refresh_from_db()
    assert rating.concept_id == survivor.id
    assert rating.concept_trophy_group_id == survivor_ctg.id


def test_review_on_duplicate_ctg_survives_cascade():
    """Same guard for Reviews (non-null, on_delete=CASCADE concept_trophy_group)."""
    profile = ProfileFactory()
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    survivor_ctg = ConceptTrophyGroupFactory(
        concept=survivor, trophy_group_id="default"
    )
    doomed_ctg = ConceptTrophyGroupFactory(concept=doomed, trophy_group_id="default")
    review = ReviewFactory(
        profile=profile, concept=doomed, concept_trophy_group=doomed_ctg
    )

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    review.refresh_from_db()
    assert review.concept_id == survivor.id
    assert review.concept_trophy_group_id == survivor_ctg.id


def test_base_game_rating_with_null_ctg_repoints_concept_only():
    """A base-game rating (concept_trophy_group=None) re-points concept only and
    survives — no CTG cascade touches a null-CTG row."""
    profile = ProfileFactory()
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    rating = UserConceptRatingFactory(
        profile=profile, concept=doomed, concept_trophy_group=None
    )

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    rating.refresh_from_db()
    assert rating.concept_id == survivor.id
    assert rating.concept_trophy_group_id is None


def test_rating_dedups_by_profile_and_group_keeping_survivors():
    """When both concepts hold the same profile's rating for the same
    trophy_group_id, the survivor's wins and the doomed duplicate is dropped
    (deduped by (profile, trophy_group_id), not CTG primary key)."""
    profile = ProfileFactory()
    survivor = ConceptFactory()
    doomed = ConceptFactory()
    survivor_ctg = ConceptTrophyGroupFactory(
        concept=survivor, trophy_group_id="default"
    )
    doomed_ctg = ConceptTrophyGroupFactory(concept=doomed, trophy_group_id="default")
    survivor_rating = UserConceptRatingFactory(
        profile=profile, concept=survivor, concept_trophy_group=survivor_ctg, difficulty=3
    )
    doomed_rating = UserConceptRatingFactory(
        profile=profile, concept=doomed, concept_trophy_group=doomed_ctg, difficulty=9
    )

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    survivor_rating.refresh_from_db()
    assert survivor_rating.difficulty == 3  # survivor's rating untouched
    assert UserConceptRating.objects.filter(profile=profile, concept=survivor).count() == 1
    # the doomed duplicate was not migrated and died with the cascade
    assert not UserConceptRating.objects.filter(pk=doomed_rating.pk).exists()


# -- game list entries (gamelists.GameListItem, 2026-09) ------------------------------------------
#
# The rebuilt lists moved from Game keying to Concept keying, which put them inside absorb()'s
# contract. CLAUDE.md is blunt about what happens to a new Concept FK that does not get a branch
# here, and lists are a case where the loss would be invisible AND personal: a hunter curated a
# backlog by hand, an admin merged two catalogue rows months later, and the entry is gone with
# nothing anywhere saying why.


def test_absorb_moves_list_entries_to_the_survivor():
    from gamelists.models import GameList, GameListItem

    survivor, doomed = ConceptFactory(), ConceptFactory()
    profile = ProfileFactory(is_linked=True, psn_username='curator')
    backlog = GameList.objects.create(owner=profile, name='Backlog', game_count=1)
    entry = GameListItem.objects.create(game_list=backlog, concept=doomed, position=0)

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    entry.refresh_from_db()
    assert entry.concept_id == survivor.pk, 'the merge took a curated entry with it'


def test_absorb_drops_a_list_entry_that_would_collide_rather_than_raising():
    """A list already holding the survivor is the case a bare `.update()` cannot survive.

    `unique(game_list, concept)` would raise mid-merge on the first such list, and absorb() is not
    transactional -- so the exception lands after several branches have already committed, skips
    every branch below it, and stops the caller's `other.delete()`. One hunter having both sides of
    a merge on one list would break an admin's reassignment entirely.
    """
    from gamelists.models import GameList, GameListItem

    survivor, doomed = ConceptFactory(), ConceptFactory()
    profile = ProfileFactory(is_linked=True, psn_username='hadboth')
    backlog = GameList.objects.create(owner=profile, name='Backlog', game_count=2)
    kept = GameListItem.objects.create(game_list=backlog, concept=survivor, position=0)
    doomed_entry = GameListItem.objects.create(game_list=backlog, concept=doomed, position=1)

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    assert GameListItem.objects.filter(pk=kept.pk).exists(), 'the survivor entry was dropped'
    assert not GameListItem.objects.filter(pk=doomed_entry.pk).exists()
    assert GameListItem.objects.filter(game_list=backlog).count() == 1


def test_absorb_only_drops_the_collision_and_moves_everybody_elses_entry():
    """The dedup must be per LIST, not global. Somebody else's list that holds only the doomed
    concept has no collision and must be re-pointed, not swept up with the ones that do."""
    from gamelists.models import GameList, GameListItem

    survivor, doomed = ConceptFactory(), ConceptFactory()
    collider = ProfileFactory(is_linked=True, psn_username='hadboth')
    innocent = ProfileFactory(is_linked=True, psn_username='hadone')

    collided = GameList.objects.create(owner=collider, name='Both', game_count=2)
    GameListItem.objects.create(game_list=collided, concept=survivor, position=0)
    GameListItem.objects.create(game_list=collided, concept=doomed, position=1)

    untouched = GameList.objects.create(owner=innocent, name='Only the doomed one', game_count=1)
    moved = GameListItem.objects.create(game_list=untouched, concept=doomed, position=0)

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    moved.refresh_from_db()
    assert moved.concept_id == survivor.pk
    assert GameListItem.objects.filter(game_list=collided).count() == 1


def test_absorb_repairs_the_count_and_the_order_it_disturbs():
    """The collision drop is a DELETE out of the middle of a list, and it broke both denormalized
    invariants the lists module calls load-bearing.

    `game_count` is what the browse grid shows and sorts on, and nothing recomputes it -- an
    inflated counter cannot even come back down, because `PositiveIntegerField` is a DB CHECK and
    the service's decrements floor at zero. Positions are consumed as dense by the cover prefetch
    (`position__lt=4`), so the hole shows three covers on a four-game list.

    Neither was asserted by the first three absorb tests: they seeded `game_count` by hand and then
    never looked at it again.
    """
    from gamelists.models import GameList, GameListItem

    survivor, doomed = ConceptFactory(), ConceptFactory()
    profile = ProfileFactory(is_linked=True, psn_username='hadboth')
    other = ConceptFactory()

    backlog = GameList.objects.create(owner=profile, name='Backlog', game_count=3)
    GameListItem.objects.create(game_list=backlog, concept=survivor, position=0)
    GameListItem.objects.create(game_list=backlog, concept=doomed, position=1)
    tail = GameListItem.objects.create(game_list=backlog, concept=other, position=2)

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    backlog.refresh_from_db()
    assert backlog.game_count == 2, 'the counter is stranded high and nothing can bring it back'

    tail.refresh_from_db()
    assert tail.position == 1, 'the merge left a hole in the dense-position contract'
    assert list(
        GameListItem.objects.filter(game_list=backlog).order_by('position')
        .values_list('position', flat=True)
    ) == [0, 1]


def test_absorb_fixes_the_count_on_a_list_that_only_had_the_doomed_concept():
    """Re-pointing alone changes no counts, but the repair pass must not BREAK the lists it did not
    have to dedup."""
    from gamelists.models import GameList, GameListItem

    survivor, doomed = ConceptFactory(), ConceptFactory()
    profile = ProfileFactory(is_linked=True, psn_username='hadone')
    game_list = GameList.objects.create(owner=profile, name='Only doomed', game_count=1)
    entry = GameListItem.objects.create(game_list=game_list, concept=doomed, position=0)

    survivor.absorb(doomed)
    exempt_delete(doomed, Exemption.MERGE_IN, survivor=survivor)

    entry.refresh_from_db()
    game_list.refresh_from_db()
    assert entry.concept_id == survivor.pk
    assert entry.position == 0
    assert game_list.game_count == 1



def test_the_list_repair_does_not_scale_with_list_length():
    """`absorb()` runs inside `Game.add_concept()` and therefore inside SYNC, and list size is
    uncapped and attacker-controlled -- so the repair must not walk the rows.

    The first version materialized every row of every touched list and issued one `save()` per
    shifted item. Removing position 0 of a 50,000-item list was ~50,000 UPDATEs in the sync path.
    Every existing test here passed, because they all use three-item lists where 3 statements and
    30,000 look the same.

    Query COUNT, not wall time: the point is that the number of statements is flat in list length.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from gamelists.services import game_list_service as svc

    def merge_with_a_list_of(size):
        owner = ProfileFactory(is_linked=True, psn_username=f'curator-{size}')
        keeper = ConceptFactory(unified_title=f'Keeper {size}')
        doomed = ConceptFactory(unified_title=f'Doomed {size}')
        game_list = svc.create_list(owner, name=f'List of {size}')
        # Both concepts on one list -- the collision the repair exists for -- plus padding after
        # them, so a re-walk has something to walk.
        svc.add_concept(game_list, owner, keeper)
        svc.add_concept(game_list, owner, doomed)
        for n in range(size):
            svc.add_concept(game_list, owner, ConceptFactory(unified_title=f'Pad {size}-{n}'))

        with CaptureQueriesContext(connection) as captured:
            keeper.absorb(doomed)
        return len(captured.captured_queries), game_list

    small, small_list = merge_with_a_list_of(3)
    large, large_list = merge_with_a_list_of(40)

    assert small == large, (
        f'the merge cost grew from {small} to {large} queries between a 5-item and a 42-item list'
    )

    # And it is still CORRECT -- flatness is worthless if the repair stopped repairing.
    for game_list in (small_list, large_list):
        game_list.refresh_from_db()
        positions = list(game_list.items.order_by('position').values_list('position', flat=True))
        assert positions == list(range(len(positions))), f'positions are not dense: {positions}'
        assert game_list.game_count == len(positions), 'game_count drifted from the rows'
