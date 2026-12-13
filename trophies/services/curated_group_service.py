"""Curated trophy groups: staff split a list's base group into DLC groups PSN never gave it.

PSN files some DLC (mostly early PS3: BioShock's Challenge Rooms, Fallout 3's five packs) in a list's
`default` group on every endpoint, so sync cannot split it, and a hunter who platted without the DLC
never reads base-complete. `report_merged_dlc` finds these lists; this applies the split staff decide on.

The split is REAL, not a display layer: the moved trophies' `trophy_group_id` becomes a curated id
(`pp001`, see util_modules/curated_groups.py) and each curated group is a real `TrophyGroup`. So badges,
per-group standings, ratings, leaderboards, plat cards and the trophy grid treat it as DLC with no
special cases. `Game.trophy_groups_curated` then stops sync from undoing it (psn_api_service: the
trophy writer, the base group's counts, has_trophy_groups).

`apply_split` takes the WHOLE desired state of a list's curated groups. Trophies in no pack go back to
the base group, and a curated group no pack names is removed, so the same call creates, edits and
undoes a split. It refuses to remove a group whose concept group holds ratings, reviews, a written roadmap
or badge-stage membership, since the cascade would take them (such a pack can be renamed or shrunk, never
deleted). An empty roadmap shell goes with the group. The concept group itself is removed through the
catalogue's guarded delete (`concept_merge.guarded_delete`), which recounts all of that under its locks.

Each id belongs to ONE pack site-wide: concept groups, ratings, badge stages and Concept.absorb all
match groups by id string, so two different packs sharing an id could be merged by a concept merge or a
game moving concepts. A new pack reuses the id another version of the same game gives a pack of that
name (so the versions share one concept group), and otherwise takes a number no list uses. Splits are
serialized by an advisory lock so two at once cannot mint the same number.

Badges award on the nightly `evaluate_badges --all`; this does not re-evaluate them.
"""

import logging
from dataclasses import dataclass, field

from dataclasses import replace

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q

from core.models import AdminAction
from core.services import audit
from trophies.models import (
    Concept, ConceptTrophyGroup, Game, ProfileGame, ProfileTrophyGroup, Trophy, TrophyGroup, clean_title_field,
)
from trophies.services.catalogue_locks import CONCEPT, GAME, lock, lock_advisory, operation
from trophies.services.concept_merge import DeletionRefused, guarded_delete, trophy_group_deletion_blockers
from trophies.util_modules.curated_groups import (
    BASE_GROUP, CURATED_PREFIX, MAX_CURATED_GROUPS, curated_group_id, curated_q, is_curated_group_id,
)

logger = logging.getLogger(__name__)

# Owners whose per-group standings are rebuilt per update_trophy_group_stats call (one grouped
# aggregate each), so a popular list never builds one unbounded IN list.
STANDINGS_BATCH = 500
TIERS = ('bronze', 'silver', 'gold', 'platinum')
# pg_advisory_xact_lock key serializing splits site-wide: ids are allocated site-wide, so two splits at
# once must not both see a number as free. Splits are rare staff acts; waiting costs nothing.
SPLIT_LOCK_KEY = 7461_2026
NAME_MAX_LENGTH = TrophyGroup._meta.get_field('trophy_group_name').max_length


class CuratedGroupError(Exception):
    """A split that cannot be applied. Carries a message fit to show the staff member."""


@dataclass(frozen=True)
class Pack:
    """One curated group as staff want it. `group_id` names an existing curated group to keep (an edit);
    None mints the next free id."""
    name: str
    trophy_ids: tuple   # PSN trophy ids within the list, as staff see them
    group_id: str | None = None


@dataclass
class SplitResult:
    before: dict = field(default_factory=dict)      # curated group id -> name, before this call
    group_ids: dict = field(default_factory=dict)   # pack name -> its curated group id
    removed_group_ids: list = field(default_factory=list)
    returned_to_base: list = field(default_factory=list)   # trophy ids moved back to the base group
    unobtainable_moved: list = field(default_factory=list)     # left the base group: no longer excuse the platinum
    unobtainable_returned: list = field(default_factory=list)  # came back to it: excuse the platinum again
    owners_rebuilt: int = 0


def apply_split(game, packs, *, actor, reason):
    """Make `packs` the curated groups of `game`'s list, then rebuild its owners' per-group standings.

    `actor` is the staff user (None from a management command run without one). The reason is required.
    A trophy flagged unobtainable that changes sides is reported: in the base group it excuses the
    platinum for badges (excused_trophies), so moving it out stops excusing it and moving it back
    starts again.
    """
    reason = audit.require_reason(reason, CuratedGroupError)
    packs = _cleaned(packs)
    with operation():
        game = _lock_for_split(game)
        result = _apply(game, packs)
        _record(game, packs, result, actor, reason)
    # After the commit: a failure here leaves the split in place with stale standings, and re-running
    # the same split rebuilds them.
    if game.concept_id:
        from trophies.services.concept_trophy_group_service import ConceptTrophyGroupService
        ConceptTrophyGroupService.sync_for_concept(game.concept)
    result.owners_rebuilt = rebuild_group_standings(game)
    logger.info('Curated groups applied to %s: %s (removed %s)', game.np_communication_id,
                result.group_ids, result.removed_group_ids)
    return result


def same_list_versions(game):
    """Other versions of this game (same concept) whose trophy list is the same list: the same trophy ids,
    grades and PSN grouping (which trophies PSN files in its own DLC groups). Names are left out on purpose,
    since a regional list is often translated (BioShock's Japanese PS3 list). These take the same split, so
    the concept group stays one group; a version PSN groups differently would refuse it half-way through."""
    if not game.concept_id:
        return []
    shape = _list_shape(game)
    return [other for other in Game.objects.filter(concept_id=game.concept_id).exclude(pk=game.pk).order_by('id')
            if other.trophies.count() == len(shape) and _list_shape(other) == shape]


def _list_shape(game):
    """(trophy id, grade, PSN group) per trophy, where a curated group counts as the base group it was
    split from: two versions with the same shape can take the same split whatever either's state now."""
    return {(trophy_id, trophy_type, BASE_GROUP if is_curated_group_id(gid) else gid)
            for trophy_id, trophy_type, gid in
            Trophy.objects.filter(game=game).values_list('trophy_id', 'trophy_type', 'trophy_group_id')}


def preview_split(game, packs):
    """What apply_split would do, without keeping any of it: the same validation and the same moves inside
    a transaction that is rolled back. No audit entry, no standings rebuild."""
    with operation():
        game = _lock_for_split(game)
        result = _apply(game, _cleaned(packs))
        transaction.set_rollback(True)
    return result


def _cleaned(packs):
    """Pack names as TrophyGroup.save will store them (clean_title_field strips trademark symbols and
    normalizes numerals), so every name comparison (duplicates, keeping a pack, a sibling's id) compares
    what is actually stored. Comparing the raw input re-minted a pack typed with a stray symbol."""
    return [replace(p, name=clean_title_field(p.name.strip())) for p in packs]


def _lock_for_split(game):
    """Everything a split locks, in the catalogue order: other splits, the list, its concept. Returns the list as it
    now is. The concept is held so that no merge moves it, and no rating or roadmap reaches one of its groups, between
    this split's checks and its commit. A badge stage still can: it names the group, not the concept. Removing a group
    therefore goes through the guarded delete, which looks again under the group's own lock."""
    lock_advisory(SPLIT_LOCK_KEY)
    if not lock(Game, [game.pk], rank=(GAME,)):
        raise CuratedGroupError('This list no longer exists.')
    game = Game.objects.get(pk=game.pk)
    if game.concept_id:
        lock(Concept, [game.concept_id], rank=(CONCEPT,))
    return game


def _apply(game, packs):
    trophies = {t.trophy_id: t for t in Trophy.objects.filter(game=game)}
    groups = {g.trophy_group_id: g for g in TrophyGroup.objects.filter(game=game)}
    base = groups.get(BASE_GROUP)
    if base is None:
        raise CuratedGroupError('This list has no base group to split. Sync its trophy groups first.')
    current = {gid: g for gid, g in groups.items() if is_curated_group_id(gid)}
    if not packs and not current:
        raise CuratedGroupError('This list has no curated groups to undo.')
    _validate(packs, trophies, current)

    result = SplitResult(before={gid: g.trophy_group_name for gid, g in current.items()})
    kept = {p.group_id for p in packs if p.group_id}
    for gid in sorted(set(current) - kept):
        _refuse_if_in_use(game, gid)

    sibling_ids = _sibling_curated_ids(game)   # casefolded name -> id, on other versions of the game
    taken = _numbers_in_use()
    for pack in packs:
        name = pack.name
        gid = pack.group_id or _id_for_new_pack(name, sibling_ids, current, kept, taken)
        kept.add(gid)
        group = current.get(gid) or TrophyGroup(game=game, trophy_group_id=gid, created_at=base.created_at)
        # Backdated to the base group's: these trophies were always on the list, so the new-DLC
        # detector and Recently Added must not read the group as freshly found DLC.
        group.trophy_group_name = name
        group.trophy_group_icon_url = None   # drawn by the page (the PP emblem), never a PSN icon
        group.save()
        Trophy.objects.filter(game=game, trophy_id__in=pack.trophy_ids).update(trophy_group_id=gid)
        result.group_ids[name] = gid
        result.unobtainable_moved += [t for t in pack.trophy_ids if trophies[t].is_unobtainable
                                      and trophies[t].trophy_group_id == BASE_GROUP]

    placed = {t for p in packs for t in p.trophy_ids}
    result.returned_to_base = sorted(
        t.trophy_id for t in trophies.values() if is_curated_group_id(t.trophy_group_id) and t.trophy_id not in placed
    )
    result.unobtainable_returned = [t for t in result.returned_to_base if trophies[t].is_unobtainable]
    Trophy.objects.filter(game=game, trophy_id__in=result.returned_to_base).update(trophy_group_id=BASE_GROUP)

    result.removed_group_ids = sorted(set(current) - kept)
    TrophyGroup.objects.filter(game=game, trophy_group_id__in=result.removed_group_ids).delete()
    _drop_orphaned_concept_groups(game, result.removed_group_ids)

    _recount(game)
    game.trophy_groups_curated = bool(packs)
    # Unsplit: groups only if PSN gave the list any of its own (the next walk restores PSN's value).
    game.has_trophy_groups = True if packs else game.trophy_groups.exclude(trophy_group_id=BASE_GROUP).exists()
    game.save(update_fields=['trophy_groups_curated', 'has_trophy_groups'])
    return result


def _validate(packs, trophies, current):
    if len(packs) > MAX_CURATED_GROUPS:
        raise CuratedGroupError(f'A list can hold at most {MAX_CURATED_GROUPS} curated groups.')
    seen, names = {}, set()
    for pack in packs:
        name = pack.name
        if not name:
            raise CuratedGroupError('Every pack needs a name.')
        if len(name) > NAME_MAX_LENGTH:
            raise CuratedGroupError(f'Pack names run to {NAME_MAX_LENGTH} characters at most.')
        if name.casefold() in names:
            raise CuratedGroupError(f'Two packs are named "{name}".')
        names.add(name.casefold())
        if pack.group_id is not None and pack.group_id not in current:
            raise CuratedGroupError(f'"{pack.group_id}" is not a curated group on this list.')
        if not pack.trophy_ids:
            raise CuratedGroupError(f'"{name}" has no trophies.')
        for trophy_id in pack.trophy_ids:
            trophy = trophies.get(trophy_id)
            if trophy is None:
                raise CuratedGroupError(f'Trophy {trophy_id} is not on this list.')
            if trophy.trophy_type == 'platinum':
                raise CuratedGroupError('The platinum belongs to the base game.')
            if trophy.trophy_group_id != BASE_GROUP and not is_curated_group_id(trophy.trophy_group_id):
                raise CuratedGroupError(f'Trophy {trophy_id} is already in PSN\'s own DLC group '
                                        f'"{trophy.trophy_group_id}"; only base-game trophies can be split out.')
            if trophy_id in seen:
                where = f'twice in "{name}"' if seen[trophy_id] == name else f'in both "{seen[trophy_id]}" and "{name}"'
                raise CuratedGroupError(f'Trophy {trophy_id} is {where}.')
            seen[trophy_id] = name
    group_ids = [p.group_id for p in packs if p.group_id]
    if len(group_ids) != len(set(group_ids)):
        raise CuratedGroupError('Two packs claim the same curated group.')
    base_left = [t for t in trophies.values() if t.trophy_type != 'platinum'
                 and t.trophy_group_id in (BASE_GROUP, *current) and t.trophy_id not in seen]
    if packs and not base_left:
        raise CuratedGroupError('Every base-game trophy would leave the base game. Something is off.')


def _numbers_in_use():
    """Every curated number any list uses: a new pack never takes one, so each number is one pack."""
    taken = set()
    for gid in TrophyGroup.objects.filter(curated_q()).values_list('trophy_group_id', flat=True).distinct():
        suffix = gid[len(CURATED_PREFIX):]
        if suffix.isdigit():
            taken.add(int(suffix))
    return taken


def _sibling_curated_ids(game):
    """Curated ids other versions of this game already use, by casefolded pack name."""
    if not game.concept_id:
        return {}
    return {name.casefold(): gid for gid, name in (
        TrophyGroup.objects.filter(game__concept_id=game.concept_id).filter(curated_q()).exclude(game=game)
        .order_by('trophy_group_id').values_list('trophy_group_id', 'trophy_group_name'))}


def _id_for_new_pack(name, sibling_ids, current, kept, taken):
    """The id a sibling version gives a pack of this name (so the versions share one concept group),
    else the lowest number no list uses."""
    gid = sibling_ids.get(name.casefold())
    if gid and gid not in kept and gid not in current:
        return gid
    number = next((n for n in range(1, MAX_CURATED_GROUPS + 1) if n not in taken), None)
    if number is None:
        raise CuratedGroupError(f'All {MAX_CURATED_GROUPS} curated group ids are in use.')
    taken.add(number)
    return curated_group_id(number)


def _refuse_if_in_use(game, group_id):
    """A removed curated group's concept group may hold hunters' ratings and reviews and a written roadmap,
    and badge stages may count it; deleting it cascades all of that. If another version of the game still
    has the group, the concept group survives and nothing is lost. This is the early, readable refusal; the
    guarded delete in `_drop_orphaned_concept_groups` makes the binding check under its locks."""
    if not game.concept_id or _siblings_with_group(game, group_id):
        return
    ctg = ConceptTrophyGroup.objects.filter(concept_id=game.concept_id, trophy_group_id=group_id).first()
    if ctg is None:
        return
    blockers = trophy_group_deletion_blockers(ctg)
    if {'trophies.UserConceptRating.concept_trophy_group', 'trophies.Review.concept_trophy_group'} & blockers.keys():
        raise CuratedGroupError(
            f'"{ctg.display_name}" has hunters\' ratings or reviews, which deleting it would delete too. '
            f'Keep it: it can be renamed or given fewer trophies, but not removed.')
    if 'trophies.Roadmap.concept_trophy_group' in blockers:
        raise CuratedGroupError(
            f'"{ctg.display_name}" has a written roadmap, which deleting it would delete too. '
            f'Keep it: it can be renamed or given fewer trophies, but not removed.')
    if 'trophies.Stage.trophy_groups' in blockers:
        raise CuratedGroupError(
            f'"{ctg.display_name}" counts toward a badge stage. Take it off the stage first, or keep it.')
    if blockers:
        raise CuratedGroupError(f'"{ctg.display_name}" still holds content ({blockers}). Keep it.')


def _siblings_with_group(game, group_id):
    return TrophyGroup.objects.filter(game__concept_id=game.concept_id, trophy_group_id=group_id).exclude(game=game).exists()


def _drop_orphaned_concept_groups(game, group_ids):
    """sync_for_concept never deletes, so a concept group for a removed curated group would linger as an
    empty DLC entry. Dropped only when no version of the game has it any more, through the guarded delete:
    content that arrived after `_refuse_if_in_use` looked refuses the whole split, which rolls back."""
    if not game.concept_id:
        return
    for group_id in group_ids:
        if _siblings_with_group(game, group_id):
            continue
        ctg = ConceptTrophyGroup.objects.filter(concept_id=game.concept_id, trophy_group_id=group_id).first()
        if ctg is None:
            continue
        try:
            guarded_delete(ctg)
        except DeletionRefused as refused:
            raise CuratedGroupError(
                f'"{ctg.display_name}" gained content while the split ran ({refused.blockers}). '
                f'Nothing was changed. Try again.') from refused


def recount_curated_list(game):
    """On a curated list, the base and curated groups' `defined_trophies` counted from their Trophy rows.

    Sync never copies PSN's base count onto a curated list (it still includes the moved trophies), so the
    rows are the truth, and this keeps the counts on them: the split calls it, and so does every trophy
    sync of a curated list (a trophy PSN adds later lands in the base group). Also heals the one race left,
    a group sync that read the list as unlocked writing PSN's count just as a split committed."""
    if Game.objects.filter(pk=game.pk, trophy_groups_curated=True).exists():
        _recount(game)


def _recount(game):
    """Each touched group's `defined_trophies` from its Trophy rows: the base group's PSN count still
    includes the moved trophies, and the group header and plat cards read these counts."""
    counts = {}
    for gid, tier, n in (Trophy.objects.filter(game=game).values('trophy_group_id', 'trophy_type')
                         .annotate(n=Count('id')).values_list('trophy_group_id', 'trophy_type', 'n')):
        counts.setdefault(gid, dict.fromkeys(TIERS, 0))[tier] = n
    groups = TrophyGroup.objects.filter(game=game).filter(curated_q() | Q(trophy_group_id=BASE_GROUP))
    for pk, gid in groups.values_list('pk', 'trophy_group_id'):
        # A plain UPDATE, not save(update_fields): a group a concurrent split just deleted updates no
        # rows instead of raising "did not affect any rows" and failing the sync job that called this.
        TrophyGroup.objects.filter(pk=pk).update(defined_trophies=counts.get(gid, dict.fromkeys(TIERS, 0)))


def rebuild_group_standings(game):
    """Rebuild every owner's ProfileTrophyGroup rows for this list from their EarnedTrophy rows.

    Sync only refreshes standings for the hunter syncing, so without this an inactive hunter keeps their
    pre-split standing forever. Each batch's rows are deleted before it is rebuilt: update_trophy_group_stats
    only upserts, which would leave a stale base row for a hunter who now has nothing earned in the base
    group. Batch by batch, not one game-wide delete first, so the list's boards and plat-card eligibility
    are never empty for the whole rebuild. Rows of profiles that no longer own the list go at the end.
    Returns the number of owners rebuilt."""
    from trophies.services.psn_api_service import PsnApiService
    owner_ids = list(ProfileGame.objects.filter(game=game).values_list('profile_id', flat=True))
    for i in range(0, len(owner_ids), STANDINGS_BATCH):
        batch = owner_ids[i:i + STANDINGS_BATCH]
        with transaction.atomic():
            ProfileTrophyGroup.objects.filter(trophy_group__game=game, profile_id__in=batch).delete()
            PsnApiService.update_trophy_group_stats(batch, [game.id])
    # As a correlated NOT EXISTS, not NOT IN of every owner: a popular list's id list would be huge, and a
    # hunter who started the list during the rebuild (not in owner_ids) keeps the rows their sync just wrote.
    ProfileTrophyGroup.objects.filter(trophy_group__game=game).exclude(
        Exists(ProfileGame.objects.filter(game=game, profile_id=OuterRef('profile_id')))
    ).delete()
    return len(owner_ids)


def _record(game, packs, result, actor, reason):
    AdminAction.objects.create(
        actor=actor, actor_label=audit.frozen_label(actor) if actor else 'management command',
        action='trophy_groups_curated', reason=reason,
        target_type='game', target_id=game.np_communication_id,
        target_label=f'{game.title_name} ({game.np_communication_id})'[:255],
        changed={'curated_groups': [result.before, {gid: name for name, gid in result.group_ids.items()}]},
        evidence={
            'packs': [{'name': p.name.strip(), 'trophy_ids': sorted(p.trophy_ids)} for p in packs],
            'returned_to_base': result.returned_to_base,
        },
    )
