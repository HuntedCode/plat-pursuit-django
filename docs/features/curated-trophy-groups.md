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

**Ids are namespaced `pp001`** (`trophies/util_modules/curated_groups.py`). PSN only issues `default`
and three-digit `001`-style ids, so a curated id can never collide with a real PSN group, even one PSN
adds to the same list later. This matters beyond sync: concept groups, ratings, reviews and
`Concept.absorb` all match groups by the id STRING, so a curated `001` beside a sibling version's PSN
`001` would be merged as the same DLC. Zero-padded so string order is numeric order. Letters sort after
digits, so in every group ordering (whether or not it pulls `default` to the front, and not all do:
`TrophyGroup.Meta.ordering` and the leaderboard menu sort by id alone) curated groups follow PSN's DLC.

**Each id is one pack, site-wide.** For the same reason, two DIFFERENT packs must never share an id
anywhere: a concept merge or a game moving to another concept would fuse them, ratings and all. So a new
pack reuses the id another version of the same game already gives a pack of the same name (so the
versions share one concept group), and otherwise takes a number no list uses. Splits take a Postgres
advisory lock (`SPLIT_LOCK_KEY`) so two at once cannot both pick the same free number.

**A lock keeps sync from undoing it.** `Game.trophy_groups_curated` is set only by the split service.
Three sync writers respect it:

| Writer (psn_api_service) | Without the lock | With it | Race with a split committing |
|---|---|---|---|
| `create_or_update_trophy_from_trophy_data` | writes PSN's `default` back onto every moved trophy | PSN's `default` is never written onto a locked list; a move into one of PSN's real DLC groups is still taken (PSN split it itself) | safe: a row read before the split still says `default`, so no write is attempted, and the lock is in the UPDATE for one read after |
| `create_or_update_trophy_groups_from_summary` | resets the base group's `defined_trophies` to PSN's count, which still includes the moved trophies (the base header could never reach 100%) | name, detail and icon follow PSN; the base count is counted from its Trophy rows (`recount_curated_list`) | a tiny window (a write planned before the split committed) can land PSN's count; the next recount heals it |
| `create_or_update_game` | turns `has_trophy_groups` off (PSN calls these lists group-less), hiding the group nav, DLC toggle and DLC chip | stays on | a walk that loaded the Game during the split writes PSN's False once; the next walk restores it |

**On a curated list, group counts follow the Trophy rows.** The split recounts inside its transaction,
and `recount_curated_list` runs after every trophy sync of a curated list and whenever a group sync
touches its base group. So a trophy PSN adds later (it lands in the base group) is counted, and the one race
above repairs itself.

**On the page, a curated group says so.** In the trophy grid (both hosts: the trophy list and the Game
page), a curated group's header, nav chip and jump-menu row carry the **PP emblem** (the badge medallion's
metal plate in the brand cyan with the maker's mark, never PSN art; the owner's pick of three options),
and its header carries the **Split mark**: a small chip ("Split by Platinum Pursuit", "Split by PP" on
phones) that opens, on tap, to the owner's copy: "PSN lists these trophies in the base game. We split into
their respective DLCs so each trophy counts as it should." A native `<details>` like the jump menu, so it
needs no JS to open and survives htmx swaps; `trophy-grid.js` gives both the same light-dismiss. A group
PSN sent no icon for now gets a quiet trophy tile instead of a broken image.

**There is no staff page, on purpose.** The worklist is about 30 PS3 lists and does not grow, so staff
use `curate_trophy_groups` (dry run, reason, audit log) rather than a page built for a one-off job. The
Game admin shows the lock read-only.

## File Map

| File | Purpose |
|------|---------|
| `trophies/util_modules/curated_groups.py` | The `pp001` namespace: `is_curated_group_id`, `curated_group_id`, `curated_q`. No dependencies, so sync and the service both import it |
| `trophies/services/curated_group_service.py` | `apply_split` / `preview_split` / `rebuild_group_standings` |
| `trophies/management/commands/curate_trophy_groups.py` | Staff apply, edit or undo a split from the shell; other versions with the same list follow by default |
| `templates/trophies/partials/trophy_grid/_group_icon.html` | A group's art: the PP emblem (curated), PSN's icon, or the no-icon tile |
| `templates/trophies/partials/trophy_grid/group_card.html` | The group header, with the Split mark on a curated group |
| `static/css/components/game-detail.css` | `.gd-emblem`, `.gd-split*`, `.gd-gicon-none` |
| `trophies/services/merged_dlc_service.py` + `report_merged_dlc` | Finds lists that need a split |
| `trophies/services/psn_api_service.py` | The three lock-respecting sync writers |

## Data Model

- `Game.trophy_groups_curated` (bool): the lock.
- `TrophyGroup` rows with `trophy_group_id` `pp001`: name from staff (stored cleaned, like every group
  name, and compared that way), no detail, `trophy_group_icon_url`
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
   the id another version of the game gives a pack of that name, else a number no list uses), move the trophies, return trophies in no pack to `default`, delete curated
   groups no pack names, recount `defined_trophies`, set the lock, write the `AdminAction`. Rows and groups
   in ONE transaction: a Trophy pointing at a group with no row trips the orphan health check, which
   re-queues a group sync every 6 hours that can never create a curated group.
3. After the commit: `ConceptTrophyGroupService.sync_for_concept` (the curated group becomes a concept
   group, so it gets rating slots), then `rebuild_group_standings`: delete and rebuild the list's
   `ProfileTrophyGroup` rows owner batch by owner batch (500), then drop rows of profiles that no longer
   own it. Sync only refreshes the
   hunter who syncs, and `update_trophy_group_stats` only upserts, so without the delete a hunter whose
   only earned trophies moved out keeps a stale base row.
4. Badges award on the nightly `evaluate_badges --all` (owner's call). Rarity score drops for moved
   trophies on the nightly recompute, by design: only base trophies score.

`packs=[]` undoes a split (refused on a list that was never split). Removing a pack whose concept group
holds ratings, reviews or badge-stage membership is refused (the cascade would delete them, and stage
membership would vanish silently), unless another version of the game still has the group. Such a pack
can be renamed or given fewer trophies (never none), but not removed, so a list whose packs hunters have
rated cannot be fully undone. A removed pack's roadmap cascades with it (owner's call).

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
- **Every version that shares the list takes the same packs** (BioShock's two PS3 lists). Concept groups
  are the union of the versions' ids, and several readers use `concept.games.first()`. The command does
  this by default: versions of the game with the same trophy ids, grades and PSN grouping follow the list
  named (names are not compared, since a regional list is often translated); `--no-siblings` turns it off,
  and `--clear` passes over a version that was never split.
- **A moved unobtainable trophy stops excusing the platinum.** In the base group, a staff-flagged
  unobtainable trophy excuses the platinum for badges (`excused_trophies`); the split reports any it moves.
- **A trophy PSN adds later lands where PSN puts it.** The lock only stops sync writing PSN's `default`
  back; a new trophy on a locked list arrives in PSN's group (usually the base game). Re-check the list
  after a version bump.
- **If PSN later splits a curated pack itself**, sync takes the move (the trophies join PSN's real DLC
  group) and the curated pack is left emptier, or empty. Re-run the split without those trophies; it
  rebuilds the standings and removes an empty pack (unless it is rated).
- **Roadmaps are not handled.** A base-game roadmap with guides on moved trophies loses them (owner's
  call, 2026-11).
- **The Split mark wraps under the pack name** when both do not fit (in practice on phones), and its
  popover is anchored to the name row at every width: anchored at the chip, a 20rem box ran past the screen
  whenever a long name pushed the chip right, which widens the whole layout. Never anchored to the header,
  which must stay `position: static` (`test_pinned_chrome_browser` guards that it never pins).

## Management Commands

| Command | Purpose | Typical Usage |
|---------|---------|---------------|
| `curate_trophy_groups` | Apply, edit (packs matched by name keep their id) or undo (`--clear`) a split; same-list versions follow unless `--no-siblings` | `python manage.py curate_trophy_groups NPWR00352_00 --pack "Challenge Rooms=54-65" --reason "..." --dry-run` |
| `report_merged_dlc` | Find lists whose platinum did not need some base trophies | `python manage.py report_merged_dlc --platform PS3` |

## Related Docs

- [Management Commands](../guides/management-commands.md)
- [Data Model](../architecture/data-model.md)
