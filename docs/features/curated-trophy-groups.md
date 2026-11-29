# Curated Trophy Groups

Some trophy lists, almost all early PS3, have DLC that PSN files in the base group (`default`) on every
endpoint, title-level and per-player. BioShock PS3 (NPWR00352_00) is the case that started this: its
Challenge Rooms trophies (IDs 54 to 65) sit in the base group, so a hunter who earned the platinum
without the DLC never reads as base-complete, and badges, plat cards and leaderboards all treat them as
unfinished. Sync cannot fix it, because PSN does not send the split. Staff split these lists by hand
into **curated groups** of our own. `report_merged_dlc` finds them (46 PS3 lists in Nov 2026, none on
PS4 or Vita).

## Architecture Overview

**The split is real, not a display layer.** Each moved trophy's `Trophy.trophy_group_id` becomes a
curated id, and each curated group is a real `TrophyGroup` row. Every downstream system then treats it
as DLC with no special cases: badges (the base bar reads the base group's `ProfileTrophyGroup`),
per-group standings and leaderboards, ratings and reviews (per `ConceptTrophyGroup`), plat cards, the
trophy grid and its DLC toggle. A display-only overlay was rejected because the page would say "base
game 100%" while badges still counted the DLC as base (page-principles: numbers count what they say).

**Ids are namespaced `ppNN`** (`trophies/util_modules/curated_groups.py`). PSN only issues `default`
and three-digit `001`-style ids, so a curated id can never collide with a real PSN group, even one PSN
adds to the same list later. This matters beyond sync: concept groups, ratings, reviews and
`Concept.absorb` all match groups by the id STRING, so a curated `001` beside a sibling version's PSN
`001` would be merged as the same DLC. Zero-padded so string order is numeric order; every reader that
orders groups puts `default` first and sorts the rest by id, so curated groups follow PSN's own DLC.

**Ids are allocated across the whole concept, not per list.** Concept groups, ratings, badge stages
and `Concept.absorb` match groups by id across every version of a game, so `pp01` must mean the same
pack on every version. A new pack reuses the id a sibling version already gives a pack of the same name
(case-insensitive), and otherwise takes a number no version of the game uses.

**A lock keeps sync from undoing it.** `Game.trophy_groups_curated` is set only by the split service.
Three sync writers respect it:

| Writer (psn_api_service) | Without the lock | With it | Race with a split committing |
|---|---|---|---|
| `create_or_update_trophy_from_trophy_data` | writes PSN's `default` back onto every moved trophy | PSN's `default` is never written onto a locked list; a move into one of PSN's real DLC groups is still taken (PSN split it itself) | safe: a row read before the split still says `default`, so no write is attempted, and the lock is in the UPDATE for one read after |
| `create_or_update_trophy_groups_from_summary` | resets the base group's `defined_trophies` to PSN's count, which still includes the moved trophies (the base header could never reach 100%) | name, detail and icon follow PSN; the base count is counted from its Trophy rows (`recount_curated_list`) | a tiny window (a write planned before the split committed) can land PSN's count; the next recount heals it |
| `create_or_update_game` | turns `has_trophy_groups` off (PSN calls these lists group-less), hiding the group nav, DLC toggle and DLC chip | stays on | a walk that loaded the Game during the split writes PSN's False once; the next walk restores it |

**On a curated list, group counts follow the Trophy rows.** `recount_curated_list` runs after the split
(and again after its commit), after every trophy sync of a curated list, and when a group sync touches
its base group. So a trophy PSN adds later (it lands in the base group) is counted, and the one race
above repairs itself.

## File Map

| File | Purpose |
|------|---------|
| `trophies/util_modules/curated_groups.py` | The `ppNN` namespace: `is_curated_group_id`, `curated_group_id`, `curated_q`. No dependencies, so sync and the service both import it |
| `trophies/services/curated_group_service.py` | `apply_split` / `preview_split` / `rebuild_group_standings` |
| `trophies/management/commands/curate_trophy_groups.py` | Staff apply, edit or undo a split from the shell |
| `trophies/services/merged_dlc_service.py` + `report_merged_dlc` | Finds lists that need a split |
| `trophies/services/psn_api_service.py` | The three lock-respecting sync writers |

## Data Model

- `Game.trophy_groups_curated` (bool): the lock.
- `TrophyGroup` rows with `trophy_group_id` `ppNN`: name and detail from staff, `trophy_group_icon_url`
  null (the page draws the PP emblem; never a PSN icon), `defined_trophies` counted from the Trophy rows,
  `created_at` BACKDATED to the base group's.
- `core.AdminAction` (`action='trophy_groups_curated'`, `target_type='game'`): one entry per apply, with
  the reason, `changed = {'curated_groups': [before, after]}` and the packs as evidence.
- No mapping table: the split lives in `Trophy.trophy_group_id`, and Trophy rows persist with PSN's
  stable `trophy_id`. Nothing new FKs Concept, so `Concept.absorb` needs no new branch.

## Key Flows

### Applying, editing or undoing a split

`apply_split(game, packs, actor=, reason=)` takes the list's WHOLE curated state:

1. Validate (platinum stays in the base game, trophies must be base or curated (never PSN's own DLC),
   no trophy in two packs, names unique, at least one base trophy left, reason required).
2. In one transaction: create or update each pack's `TrophyGroup` (a kept pack keeps its id; a new pack takes
   the id a sibling version gives a pack of that name, else a number no version uses), move the trophies, return trophies in no pack to `default`, delete curated
   groups no pack names, recount `defined_trophies`, set the lock, write the `AdminAction`. Rows and groups
   in ONE transaction: a Trophy pointing at a group with no row trips the orphan health check, which
   re-queues a group sync every 6 hours that can never create a curated group.
3. After the commit: `ConceptTrophyGroupService.sync_for_concept` (the curated group becomes a concept
   group, so it gets rating slots), then `rebuild_group_standings`: delete the list's
   `ProfileTrophyGroup` rows and rebuild them for every owner, 500 at a time. Sync only refreshes the
   hunter who syncs, and `update_trophy_group_stats` only upserts, so without the delete a hunter whose
   only earned trophies moved out keeps a stale base row.
4. Badges award on the nightly `evaluate_badges --all` (owner's call). Rarity score drops for moved
   trophies on the nightly recompute, by design: only base trophies score.

`packs=[]` undoes a split. Removing a pack whose concept group holds ratings, reviews or badge-stage
membership is refused (the cascade would delete them, and stage membership would vanish silently), unless
another version of the game still has the group. A removed pack's roadmap cascades with it (owner's call).

## Integration Points

- [Sync Architecture](../architecture/sync-architecture.md): the lock in the sync writers.
- [Badge System](../architecture/badge-system.md): the base bar reads the base group's standing.
- `detect_dlc_and_refresh`, Recently Added "New DLC" and the concept fingerprint
  (`concept_anchor_service`) all ignore curated groups: they are a staff correction, not new PSN DLC.

## Gotchas and Pitfalls

- **A curated group is not new DLC.** Counted as one, `detect_dlc_and_refresh` would overwrite every
  owner's PSN-weighted `ProfileGame.progress` with a count-based value (contracts read it next), and
  Recently Added would list it as freshly found DLC. Both exclude `curated_q()`, and `created_at` is
  backdated as well.
- **Splitting one version must not change its fingerprint.** `concept_anchor_service` counts groups;
  counting curated ones would make every other version of the game look different and send its joins
  to review.
- **Give every version that shares the list the same packs** (BioShock's two PS3 lists). Concept groups
  are the union of the versions' ids, and several readers use `concept.games.first()`.
- **A moved unobtainable trophy stops excusing the platinum.** In the base group, a staff-flagged
  unobtainable trophy excuses the platinum for badges (`excused_trophies`); the split reports any it moves.
- **A trophy PSN adds later lands where PSN puts it.** The lock stops sync moving existing trophies; a
  new one on a locked list arrives in PSN's group. Re-check the list after a version bump.
- **Roadmaps are not handled.** A base-game roadmap with guides on moved trophies loses them (owner's
  call, 2026-11).
- **Not shown yet:** the curated emblem and "Split by Platinum Pursuit" mark arrive with the page half.
  Until then a curated group's header has no icon, so do not split lists in prod before it ships.

## Management Commands

| Command | Purpose | Typical Usage |
|---------|---------|---------------|
| `curate_trophy_groups` | Apply, edit (packs matched by name keep their id) or undo (`--clear`) a split on one or more lists | `python manage.py curate_trophy_groups NPWR00352_00 NPWR00607_00 --pack "Challenge Rooms=54-65" --reason "..." --dry-run` |
| `report_merged_dlc` | Find lists whose platinum did not need some base trophies | `python manage.py report_merged_dlc --platform PS3` |

## Related Docs

- [Management Commands](../guides/management-commands.md)
- [Data Model](../architecture/data-model.md)
