# Badge System

Badges reward hunters for completing curated sets of PlayStation games. A **series** (e.g. Soulsborne,
Capcom) defines the theme and the stages; a **group badge** is the separately earnable badge for one
platform edition of that series. Earning one grants XP, a title, and a Discord announcement.

> **Rewritten 2026-08.** This replaced the tier-based engine (`Badge` tiers 1-4, `UserBadge`,
> `UserBadgeProgress`, `badge_service`, `xp_service`, Redis leaderboards), removed in badge cutover 5b.
> Design and cutover history: [badge-backend-rebuild.md](../design/rebuild/badge-backend-rebuild.md).
> The legacy `Badge` / `UserBadge` tables are RETAINED for rollback and audit. No BADGE-ENGINE code writes
> them, but two live features still do and were never repointed: the **artwork fundraiser**
> (`donation_service` writes `Badge.funded_by` when a donation completes) and **art_reveal**
> (`ArtRevealItem.release()` writes `Badge.badge_image`). `BadgeAdmin` also permits manual writes and is
> deliberately retained. See Gotchas below.

## Architecture Overview

### Series x edition, not tiers

The old model gave each series four tiers of escalating difficulty over one game list. The current model
splits a series by **platform group** instead: Ultra HD (PS4/PS5) and Legacy HD (PS3/Vita) are different
badges over the same stages, because they are genuinely different games to hunt.

| Concept | Model | What it is |
|---|---|---|
| Series | `BadgeSeries` | Theme, art, title, completion policy. One row per `series_slug` |
| Edition | `PlatformGroup` | A platform set (`key`, `platforms`, `exclude_delisted`) |
| The badge | `GroupBadge` | The earnable thing: an edition of a series (`BadgeSeries` x `PlatformGroup`), or a **curated badge** (below) |
| A hold | `UserGroupBadge` | Binary: the row exists iff the hunter currently meets the bar |
| Stages | `Stage` (+ `ConceptBundle`, `Stage.trophy_groups`) | Series-level. Every edition works the same stage list; a curated badge works the ones staff picked |

**Holds are binary.** There is no `maintenance` state: a revoke DELETES the row. Rank is derived live
from `earned_at` among current holders, so if a series grows, whoever first clears the harder iteration
takes #1.

**`is_holo`** is a live cosmetic flag (100% including DLC on every gating stage). It flips both ways and
is worth no XP.

### One series per subject (owner, 2026-12)

`BadgeSeries.badge_type` has no "Franchise". A subject used to get two badges, a Series one inside a Franchise one, and
they read as duplicates. The pairs were merged by hand on prod, and trophies 0360 turned the type into Series. The
`franchise` FIELD stays: it says which games the series should cover. A smaller set inside a series (the old Series
badge of a pair) is a curated badge. Old `?badge_type=franchise` links show every badge (`known_badge_types`), and saved
Optimizer plans were moved to Series (challenges 0012). The legacy `Badge` table keeps its old types.

### Curated badges (owner, 2026-12)

A **curated badge** is a hand-made badge inside a series, over some of its stages: Crash Bandicoot's "Mainline"
beside its Ultra HD and Legacy HD. Staff make it on the series' admin page (a name, the stages it asks for).
Nothing creates, fills or extends one automatically: a stage added to the series later is not on it until picked.

It is a `GroupBadge` with `is_curated`, so holds, holo, Mastery, moments, announcements and the nightly reconcile
are the ones every badge uses. What differs:

| | Ultra HD / Legacy HD (a **main edition**) | Curated badge |
|---|---|---|
| Stages | every stage of the series its platforms cover | the picked ones (`GroupBadge.stages`). None picked means it cannot be earned |
| Platforms | its own | all of them, as one badge. A platform split is made by hand, through the games picked |
| A stage is required when | its own rule says so | a main edition's rule says so (below) |
| How many stages | the series' policy (`all` / `min_count`) | always every one |
| Points | 500 a stage and the flat 600 | **the flat 600 only**: the main editions already pay for those stages |
| Title | the series' title | its own (`GroupBadge.title`), or none. Never the series' |
| Full Set, Series Master | counts | never counts: adding one must not take a Full Set from the hunters who hold it |
| Name and link | the platform group's | its own (`name`), with a `key` made from it |

**It borrows the main editions' gating rules.** A delisted game gates Legacy HD and not Ultra HD, so "every
platform" has no single answer of its own. `curated_group_input` carries each ACTIVE platform group's rule, and a
game gates the curated badge when it would gate any of them (`delisting_blocks`). So a stage is asked for there
exactly when Ultra HD or Legacy HD would ask for it, whether or not this series has that edition live.

**Its `platform_group` is only a look.** Every curated badge points at one seeded, INACTIVE `PlatformGroup` row
(`PlatformGroup.CURATED_KEY`) that supplies the medallion's shape and backing. It is inactive on purpose: everything that offers
or creates editions reads `is_active=True` and so passes over it, and `clean()` refuses to activate it. Its
`platforms` are what the pages print and the Game page checks (the engine uses the active editions' own), so a
platform added to an edition has to be added to it too.

**Read `GroupBadge.key` and `.label`, never `platform_group.key` / `.name`,** to tell a series' badges apart:
all the curated badges of a series share one platform group. `key` is stored and set once, because
`SeriesBadgeStanding.group_progress` and `?group=` links are keyed on it: renaming a badge keeps its link.

**Where it does not show.** `group_progress` carries it (that is the "3 of 5" on every surface), but it has no
`SeriesEditionStanding` row and no slice in `ProfileEditionStanding`: those are per platform edition. Its 600 is in the
series total and the grand total. Its stages pay nothing, so a hunter can have progress in one and no points in the series
(a stage no live main edition covers): the standing row is kept for that progress, and the series board, which ranks
points, reads only rows with some. The chaser's progress fraction is the best MAIN edition's, so finishing a small
curated badge never reads as a series at 100%, and Home keeps pointing a hunter who holds only that at the rest of
the series (`closest_badge`).

**How the pages show it** (owner picks, 2026-12).

- **Bronze, the one round plate** (`_GROUP_BACKING` in `badge_detail_service.py`; `PlatformGroup.backing_key` still
  overrides it). All of a series' curated badges wear it and are told apart by name, unless one is given art of its own.
- **A Browse tile shows a series' first four badges, then "+2 more"** (`SERIES_TILE_BADGES`; main editions first, then
  curated badges in the order they were made). From 768px every tile is built alike: one row, one badge and text size,
  room for a two-line name (a longer one is cut, full on hover). A tile never changes size with what it holds. The
  Gallery still shows every badge.
- **`GroupView.scope`** is what a badge covers, printed beside its name: an edition's platforms, or "Curated" (it covers
  them all, so listing them says nothing). The switcher adds its stage count.
- **The switcher is built for more than two.** Two to a row on a phone; wider, as many as fill the rows evenly
  (`BadgeDetail.switcher_columns`: six are 3 + 3, not 5 + 1). The page's and My Stats' share `bd2_gbtn_body.html`.
- **"How do these badges differ?"** under the switcher opens the full list of stages with a column per badge
  (`bd2_compare_modal.html`). It reads `BadgeDetail.comparison`, which is built from the journeys already on the page,
  so it cannot disagree with them and costs no query. The trigger is a link to How badges work, which is what it does
  without JavaScript.
- **Where curated badges are one group.** The Collection's Edition filter, Browse's and the Optimizer's each have one
  "Curated" choice for all of them. How badges work explains them only once one is live.

### Mastery, Full Set, Series Master (phase 4)

Three rewards on top of the badge (owner, 2026-10-25). All are **binary and live** like a hold: you have
one or you do not, they come and go as stages are added or cleared, and the ceremony plays every time one is
earned. **No points, no titles.** Their reward is that they show.

| Reward | Rule | Stored |
|---|---|---|
| **Mastery** (per badge) | every stage IN SCOPE for the edition, **bonus stages and stages that no longer gate included**, at the full bar (100% with DLC, flagged trophies excused) on any one version. Needs the hold, so it always implies holo. **Offered only when it asks more than holo** (see below) | `UserGroupBadge.mastered_at` (null = not mastered) |
| **Full Set** (per series) | every live edition **that can be earned** (`gating_count > 0`) held; needs 2+ of them. A dead edition never blocks it, as an unobtainable game never makes a badge harder | `SeriesAward` (`full_set`) |
| **Series Master** (per series) | every such edition FINISHED: mastered, or holo where the edition offers no Mastery. **Offered only when no single edition's stage scope covers every stage**: when one does, finishing it finishes the others too (satisfaction is cross-platform), so it would say nothing | `SeriesAward` (`series_master`) |

**Mastery is above and beyond** (owner, 2026-10-25). On most badges every stage gates, so "every stage at
100%" is exactly holo, and a crown there would be holo under another name. So an edition OFFERS Mastery
(`GroupBadgeResult.mastery_offered`) only when it has one of:

- a **bonus stage** (`Stage.is_bonus`, see below; in practice a region-locked release, e.g. Japan-only)
- a stage that **no longer gates** it: its qualifying games are unobtainable, delisted on an edition that
  excludes delisted games (Ultra HD), or every trophy on its bar is flagged unobtainable
- a **megamix**'s stages past its threshold (`min_required` below the gating count)

An edition with nothing left to gate offers nothing (there is no hold to master). Elsewhere holo is the
badge's top finish. Either way the edition is **finished** (`finished` /
`finished_date`) when every in-scope stage is at the full bar, and `mastered` is finished on an edition that
offers Mastery. Series Master reads `finished`, so an edition without Mastery counts at holo.

The rules are pure, in `badge_engine` beside holo (`GroupBadgeResult.mastered` / `mastery_offered` /
`finished` / `mastery_done` / `mastery_total` / `mastered_date` / `scope`, and `evaluate_series_rewards`). They read no more than holo
does, so the engine sends no new per-profile query. `badge_apply` writes them: mastery in `diff` /
`apply_changes`, series rewards in `apply_series_rewards` after the badges.

**Celebrated only when recent.** A mastery or series reward gets its moment and its Discord line only when it
was finished within `moment_service.REWARD_RECENCY` (14 days). That is the deploy backfill (owner: silent): the
first evaluation after deploy marks every existing master, dated by when they finished (the evaluation's own time
when PSN gave no date), and celebrates only the ones finished in the last 14 days. A badge EARNED already
mastered plays one moment, its badge moment, crowned ("Badge earned and mastered").

**Discord, once ever** per hunter and reward (`RewardAnnouncement`, like `GroupBadgeAnnouncement`), and in the
SAME embed as the run's badge earns, so finishing a series is one ping.

**On the page.** The badge hero says "Mastered · since <date>" in place of the holo line (or, on a held badge
short of it, on an edition that offers Mastery, "Mastery: N of M stages at 100%") and tallies the edition's
masters beside its earners; the
Rarity & Community band lists the first few masters (`badge_leaderboards.badge_masters`, verified hunters, no
rank number: "Master #3" breaks the day a game is added) and carries the series' Full Set / Series Master
line ("Take both to 100% for Series Master", counting each edition's own finish). The "No longer obtainable"
section says those stages count toward Mastery. How It Works describes the extras in hunter terms (a game
released in only one region, one you can't buy any more) and never says "stage 0".

### Bonus stages

A **bonus stage** (`Stage.is_bonus`, owner 2026-10-25) is an ordinary numbered stage that never counts toward
the badge: it never gates the badge or its holo and pays no XP. It is in scope for Mastery, and having one
is what makes an edition offer Mastery. Region-locked releases are the usual case.

It replaced **stage 0**, one optional stage per series. A stage is cleared by ANY one of its games, so a
stage 0 holding two different Japan-only titles was cleared, for Mastery, by finishing either one. It also
never showed on the badge page, so "Mastery: 1 of 2 stages" pointed at a stage nobody could see. Migration
0355 moved each stage 0 to the end of its series (last number + 1) as a bonus stage, games and all, and a
check constraint (`stage_number_from_one`) now refuses a stage 0. **One title per bonus stage**: a curator
splits a multi-title one by hand in admin (Stages, filter "is bonus").

On the badge page bonus stages get their own fenced section (`bd2_stage_fence.html`, shared with "No
longer obtainable"), between the ladder and the retired stages: "Bonus · N stages", unnumbered with a star
node. A bonus stage whose game went unobtainable stays a bonus (it was never required). The engine keys
on the FLAG, never the number: a stage numbered 0 would be an ordinary stage to it.

### Scope, gating, satisfaction

Three different questions, three different answers — this is the part of the engine most often misread.

| Question | Reads | Rule |
|---|---|---|
| Is the stage **in scope** for this edition? | platforms | it holds at least one game on the edition's platforms |
| Does it **gate** (become required)? | the edition's own games | one of THOSE is obtainable, and not delisted-in-an-excluding-group |
| Is it **satisfied**? | **every game in the stage** | the hunter completed any of them, on any platform |

**Satisfaction is cross-platform; gating is not.** Clear a stage on PS5 and it counts for Legacy HD too —
one stage is one *work*, and a cross-gen hunter should not have to buy and replay the same game once per
edition. But an alive PS3 list can never make a stage *required* of Ultra HD, because a badge must not
demand work that cannot be done on its own platforms.

A stage with nothing on the edition's platforms is **out of scope**: not gating, not satisfiable, and
paying no XP there. That is the one limit on cross-platform credit.

### What "completed" means: the two bars

The table above says a stage is satisfied when the hunter "completed" a game. There are exactly two
completion bars, supplied per game by the orchestrator, and **neither branches on whether the game has a
platinum** — the engine never asks.

| Bar | Source | Meaning |
|---|---|---|
| `base_complete` | `ProfileTrophyGroup.progress == 100` on the game's **`default`** trophy group, **or** `full_complete` (see the invariant below), **or** every non-excused base trophy earned | The **platinum** on a plat game; the **base trophy list at 100%** on a game without one. **DLC-independent** |
| `full_complete` | `ProfileGame.progress == 100`, **or** every non-excused trophy earned | The whole game at 100%, **DLC included** |

"Excused" is a staff-flagged unobtainable trophy (and the platinum a flagged base trophy takes with it): see
[Excused (unobtainable) trophies](#excused-unobtainable-trophies).

`base_complete` is what earns the badge. The only thing `full_complete` earns is `is_holo`, which is
cosmetic, flips both ways and pays no XP. It is not inert otherwise, though: it also back-fills
`base_complete` (the invariant below) and dates the earn in the same case.

The date rule reads its branch off **progress, not off date presence**, and the difference is worth
stating because it is easy to describe backwards:

```python
if base_prog == 100:   completion_date = base_date
elif full_prog == 100: completion_date = full_date
elif base_excused:     completion_date = base_excused_date or full_date   # see "Excused trophies" below
else:                  completion_date = None
```

(It lives in the `game_state` closure in `evaluate_with_catalog`. Before excused trophies it was the one-liner
`base_date if base_prog == 100 else (full_date if full_complete else None)`, which selects the same dates.)

So `full_date` is used only when the default group is SHORT of 100% **and** the game is fully complete —
the same case in which `full_complete` is what made `base_complete` true. When the default group IS at
100%, its own date wins **even when that date is null**: a stale `ProfileTrophyGroup` with no
`last_trophy_at` yields a game that is complete and undated, and `full_complete` does not rescue it.

An undated game drops out of its stage's `base_dates`, and `_earned_date` can then return None for the
whole badge. Under `completion_policy='all'` it always does, because the threshold is the satisfied
count; under `min_count` it need not, because the threshold is `min_required` and other dated stages can
still meet it.

**A None earn date is not a one-off cosmetic loss, and this is the part worth knowing.** `diff()`
compares `cur.earned_at` against `res.earned_date`, so a stored date against a live None mismatches,
emits an `update`, and `apply_changes` writes `earned_at = ch.earned_date or timezone.now()`. The next
evaluation compares the same pair and mismatches again. The badge is re-stamped to sync time **on every
run, forever**, which churns its position on the earners board. `tests/engine/test_badge_engine.py`
records this as the failure mode behind the cross-platform `base_date` widening.

**A game with no platinum still has to be finished** — its base list must reach 100%, not merely be
played. What it does *not* have to do is clear DLC, because `default` is PSN's base group and the DLC
groups (`001`, `002`, …) sit outside it. So the no-plat requirement is exactly as demanding as the
platinum requirement, measured on the list that actually exists. This is also what the hunter is told, in
`templates/trophies/badge_how_it_works.html`: *"A game with no platinum counts the moment its base trophy
list hits 100%, so nothing in a set is unwinnable."*

One invariant is enforced in the orchestrator rather than the engine (shown without the excused terms):
`base_complete = base_prog == 100 or
full_complete`. A missing or stale default `ProfileTrophyGroup` row must never be able to produce "holo
without base".

A `ConceptBundle` collapses to a single synthetic game and is held to the same two bars, but **every**
member must meet them — see the `ConceptBundle` docstring in `trophies/models.py`.

### Trophy groups as stage members

Some lists carry whole games as DLC trophy groups (the Kingdom Hearts PS5 collections ship Re:Chain of
Memories, KH II and others as groups of one list, none of them needed for its platinum). Finishing one of
those never shows up as a finished list, so `Stage.trophy_groups` (M2M to `ConceptTrophyGroup`) lets a stage
count ONE group on its own. The owner's rules (2026-10-24):

| Rule | How |
|---|---|
| The group at 100% clears the stage **and** counts for holo | `group_state` in `evaluate_with_catalog`: both bars read the group's own `ProfileTrophyGroup`, because the group is the whole game it stands for |
| The list at 100% counts too | the same invariant as `game_state`: `ProfileGame.progress == 100` means every group in it is done, so a stale group row cannot deny credit |
| No cross-credit, either way | the list's platinum (its `default` group) never clears a group's stage, and a group never clears a stage that lists the whole list |
| Gating is the list's | each version carrying the group is a unit with that version's platforms, obtainable and delisted status, like any game (a group whose every trophy is excused counts as unobtainable, see below) |
| A version without the group cannot clear it | a CTG is concept-level; `group_members` pairs it with each version's own `TrophyGroup`, and a version lacking it is not a unit |

One unit per version, built in ONE place, `badge_orchestrator.stage_units`, which the required-stage count,
every evaluation and the badge page's scope check all call.

**The read.** A group's progress comes from its own small `ProfileTrophyGroup` read over
`catalog['group_tg_ids']`, an explicit id list in both regimes, and no query at all when no stage has a group.
It never rides the `whole_catalogue` subquery: that statement runs once per profile on the nightly sweep, and
routing groups through it joined every concept's trophy groups into all ~300,000 of them. Only whole-list
games feed the default-group (base) read, so a list that is on a stage just for one of its groups never reads
its own base bar.

**Authoring.** Pick the group in the stage's "Trophy groups" box in admin. A list may not also be on the
same stage as a whole list or a bundle member (`StageAdminForm.clean`): the two would set different bars for
one list. To count the game in a collection's MAIN group on its own (so holo means that game at 100%, not the
whole collection), add the list's `default` group here instead of the list itself. Its card is then named with
PSN's own name for that group (the `default` CTG is always called "Base Game"), else the list's title. The
bundle inline refuses a list whose group is on the stage too (`ConceptBundleInlineFormSet`). Both checks read
the stage's SAVED members, as the bundle-vs-standalone check always has, so a change to both in one save is
checked against the other's previous state. `generate_badge_stages --append` never writes onto a stage that
holds a list through a group; it reports the addition for a hand edit, as it does for bundles.

**On the badge page** trophy groups sit on their own row UNDER the stage's full lists (owner, 2026-10-25), so
a group card never sits among full lists looking like one. The row leads with a banner, one sentence per group
scoped to its list ("In Y, only the trophies in X count here"), so groups from two different lists each name
theirs, and the stage's full lists still read as counting in full. A stage held only by groups opens straight
onto the row, and its collapsed header counts "N trophy groups" (one per card, as it counts versions of games). The card's
art also carries a "Trophy group" label, which stays in view on a phone after the panel's head scrolls away.
A group whose list is unobtainable on the edition goes in the stage's unobtainable list like any version,
named "X · in Y".
A group card is named for the group, tagged "(Base Game)" for a list's `default` group and "(DLC)" for any
other (owner, 2026-10-25): PSN usually names the main group after the list itself, and untagged the banner
read "In Y, only the trophies in Y count here". The tag rides on the name everywhere it shows (card, banner,
unobtainable row, the stage-title fallback). The card shows the group's icon, says
which list it ships in ("Part of Y"), and
reads the viewer's progress on the group (its `pgame` is the `ProfileTrophyGroup` row). It carries no contract
band and no platinum chip, since both are the whole list's. Its ratings are the group's own. My Stats counts
the group as a game of its own (as the hero's "N games" does) with the group's trophies, never the list's;
it skips the trophies only when the list is also on screen whole, which already counted them. The list's
play time cannot be split, so a group adds none, and a group is "platted" only when it holds an earned
platinum, as a whole list without one never is.

**Questions about the list itself do NOT follow the group path** (`lists_only=True` on the helpers): the
art-reveal community platinum count, job-board coverage, contract job tags, the taxonomy report, the
completion card, and the Challenge Optimizer. There the concept is a whole collection, a different game, so
its platinum is not badge work and its contract does not cover the stage. Everything that asks which badges a
game counts toward DOES follow it: the engine, sync, the DLC sweep, `evaluate_badges --series`, the coverage
audit, the Game page's "Counts toward", the browse badge pills and "In a badge" filter, and the company
filter.

> **Changed 2026-09** (owner's call). Satisfaction used to be scoped to qualifying games the way gating
> still is, so each edition had to be cleared on its own platform. The per-edition *independence* that
> created is gone: two editions are separate chases now only when their stages don't overlap platforms.

`completion_policy` is `all` (every gating stage) or `min_count` (megamix: `min_required` of them).

### Excused (unobtainable) trophies

Staff flag a single trophy that can no longer be earned (`Trophy.is_unobtainable`, in the Trophy admin). For
**badges only** (owner, 2026-10-25), earning every trophy that is NOT excused counts as finishing the list:
it meets the bars above, so it clears stages, counts for holo and pays stage XP. Contracts, challenges,
leaderboards and profile stats keep PSN's own percentages. Everything lives in
`trophies/services/excused_trophies.py`.

| Rule | Detail |
|---|---|
| What is excused | every flagged trophy, plus the **platinum** when any trophy in the base (`default`) group is flagged, since it needs every base trophy. One helper, `excused_trophy_ids`, so the engine and the Game page cannot disagree |
| Per list version | the flag is on `Trophy`, so a trophy dead on the PS3 list stays required on the PS4 one |
| The bars | base = every required `default` trophy earned; full = every required trophy in every group; a trophy-group member = every required trophy in its group |
| Nothing left to earn | a bar whose every trophy is excused is never met by excusal (nobody did anything, and an undated clear re-stamps the badge every run). The unit is **unobtainable** for gating instead (`unit_obtainable`), so it never makes a badge harder. A hunter who earned it before it died still clears it on PSN's 100% |
| Dates | the last required trophy earned. Fallbacks: the list's own latest trophy for the base and full bars; the group's own row, then the list's, for a trophy-group member. A dead base group cleared through the DLC is dated by the full bar |
| Unflagging | takes back what the flag gave on the next evaluation: holds are binary and live |

**The reads.** `build_catalog` adds `catalog['excused']` (`excused_lists`): a seek on the partial index
`trophy_unobtainable_idx`, then the trophies of just the flagged lists, once per catalogue. Per hunter,
`candidates()` keeps only flagged lists they have started, not finished on PSN, and earned at least as many
trophies as the smallest bar needs; only then does `ExcusedProgress.read` send ONE aggregate over EarnedTrophy
(grouped by list and group in the database). With nothing flagged, or no candidate, it sends nothing.

**On the page.** Lists with excused trophies get their own row under the stage's full lists, as trophy groups
do (owner, 2026-10-25), led by a banner per list (`_excused_note.html`, deduped across versions) saying where
the excused trophies are and whether the platinum went with them: "In Warhawk (PS5), 1 base-game and 1 DLC
trophies can no longer be earned, so they aren't needed here. The platinum needs them, so it isn't needed
either." A trophy-group card with excused trophies stays in the group row and adds the same sentence there,
naming its group. Order: full lists, excused lists, trophy groups. A card on a list with excused trophies says
"N excused" for every viewer (a group card counts only its group's). When the viewer has earned every other trophy, the card reads done at PSN's own %. A card
whose platinum is excused says "Plat unobtainable" instead of "Has plat". The Game page's trophy list marks the
excused trophies "Unobtainable", platinum included. My Stats keeps PSN's literal "platted" / "100%'d" counts.
The How It Works page says it in one sentence.

**Applying a change.** The admin actions do not re-run badges (a series can have thousands of hunters, past an
admin request's time limit); their message names `evaluate_badges --series <slug>` for each series the trophy's
game is in, or the nightly run picks it up. The roadmap editor's own "Unobtainable" tick is guide text, per
game and set by writers: the Trophy admin shows it as a hint ("Roadmap says unobtainable" filter and column),
never as the flag.

## File Map

| File | Responsibility |
|---|---|
| `trophies/services/badge_engine.py` | PURE evaluation. No ORM. Stage/group inputs -> `GroupBadgeResult` |
| `trophies/services/badge_apply.py` | The ORM seam: plan, diff, apply, announce, recompute. Owns `earned_count` |
| `trophies/services/badge_xp.py` | XP + progress model. Writes the three standing tables |
| `trophies/services/excused_trophies.py` | Staff-flagged unobtainable trophies: what is excused, and whether a hunter has earned everything else |
| `trophies/services/badge_adapters.py` | Side effects: titles (`badge_gives_title_q` is THE rule for which badges give a title), events, the Discord announcement |
| `trophies/services/badge_delete_service.py` | `plan_delete` / `execute_delete`: what goes with a series or one badge, and what refuses it. Behind `delete_badge` |
| `trophies/services/badge_leaderboards.py` | All board reads ("Lane B") |
| `trophies/services/collection_service.py` | The hunter's Collection wall + `closest_badge` |
| `trophies/services/badge_coverage_service.py` | Curator audit: games missing from a series' stages. `series_candidates()` is THE definition of a series' games (audit + stage generator) |
| `trophies/services/badge_stage_service.py` | `generate_badge_stages`: plans/writes one stage per origin game |
| `trophies/services/badge_candidate_service.py` | `badge_candidates`: franchises/series with 2+ live-contracted games GATING on one edition, ranked by average game-page players. Counts in the unit of a stage: origin games (`origin_key`; a bundle-only contract is one game), gating by `evaluate_stage`, membership as `series_candidates()`. Also owns the "subject already has a badge" rule, in two shapes kept in step: `existing_badge` (one subject, `build_badge` refuses on it) and `_subjects_with_badges` (the catalogue, `badge_candidates` hides on it) |
| `trophies/services/developer_family_service.py` | A developer badge's studio family (`developer_family_ids`), its developer credits, and which studio a game or stage is filed under (`filing_studio`, `concepts_filing_studio`). Shared by the audit, the stage generator and the badge page's studio sections |
| `trophies/management/commands/evaluate_badges.py` | The only runner: one hunter, `--all`, `--series`, `--dry-run` |

## Entry points

| Caller | Function | Notify? |
|---|---|---|
| Sync (`_job_sync_complete`) | `evaluate_for_sync(profile, pg_ids)` | Yes |
| Discord link / PSN verify | `evaluate_and_apply(profile, notify=True)` | Yes |
| Bot `/recheck-badges` | `evaluate_and_apply(..., notify=False)` | No (the bot replies with the deltas) |
| Nightly cron | `evaluate_badges --all` -> `evaluate_and_apply_batch` | No |
| Admin action | `evaluate_and_apply` per selected profile | No |
| DLC detection | `evaluate_and_apply_batch` | No |

## XP

Flat and deliberately simple, all constants in `badge_xp.py`:

- `XP_PER_STAGE = 500` per **in-scope** stage cleared — gating or not (see below)
- `XP_BADGE_COMPLETION_BONUS = 600` once, when the base badge is earned
- Readers are told both rates on each badge's requirements card and in "How points work" on How badges work. Both read
  the constants, so a recalibration rewords them. The badge header keeps the total, which also counts retired stages
  (their section says so).
- Holo is worth nothing
- A bonus stage (it replaced stage 0) pays nothing, ever. It is tangential by definition, and paying for
  it would make optional work feel mandatory. `xp_on_offer` leaves it out.

**XP and requirements came apart in 2026-09.** A stage that stopped gating — its qualifying games went
unobtainable, or delisted in an excluding group — still pays whoever cleared it while it was alive. Points
are for work done, and clawing them back because a storefront closed punishes the hunter for someone
else's decision. The engine carries two counts for this reason, and they must not be confused:

| Field | Counts | Feeds |
|---|---|---|
| `base_satisfied_count` | **gating** stages cleared | the progress fraction ("3 of 5"), which must never exceed its denominator |
| `xp_stage_count` | every **in-scope** stage cleared | XP |

The corollary: a badge with no gating stages left is **revoked** (unearnable, so the hold is deleted) and
still pays its stage XP. Only the completion bonus is withheld — that one is for finishing a badge that
can no longer be finished.

XP accrues **per main edition**, so a two-edition series is worth twice a one-edition series. A curated badge adds
its completion bonus and nothing per stage. It all sums into
`SeriesBadgeStanding` (per series) and `ProfileBadgeStanding` (grand total), with `ProfileEditionStanding`
holding the main editions' points sliced per edition to back the boards' edition filter (so the slices sum to the
total less any curated bonuses).

`recompute_standing` writes a fourth store in the same pass: `SeriesEditionStanding`, one row per (profile,
series, STARTED edition), carrying that edition's points AND its own `advanced_at`. It costs no extra
EVALUATION -- the loop already holds each edition's `GroupBadgeResult`, and `_advanced_at` is a pure
function of one of those, so the per-edition date was always derivable; `compute_series_standings` simply
only ever asked for the furthest-along edition's. It backs badge detail's per-edition board; see
[leaderboard-system.md](leaderboard-system.md).

Calibrated to the "1,000,000 Club": over a projected mature catalog (~400 group badges, ~5 gating stages
each) a completionist lands ~1.24M. See `test_million_club_calibration`.

## Shared artwork between sister series

Two series can be about one subject (a studio badge and a megamix, say). `BadgeSeries.artwork_source` (self-FK,
`SET_NULL`) says *display that series' art instead of holding your own*. It was built for the Franchise / Series pairs,
which are one badge now (above).

| | |
|---|---|
| Resolution | per-edition override -> the series' own art -> `artwork_source`'s art -> user-badge avatar -> static default |
| Funder credit | **travels with the image.** `GroupBadge._artwork_origin()` decides once which series the art comes from, and `art_layers()`, `effective_holo_image` and `effective_funded_by` all read it |
| Claiming | refused in BOTH places: excluded from `series_needing_artwork()` (the picker) AND rejected by `claim_badge()` (the thing that takes the money, which reads `series_id` straight from the POST). A donor who wants that subject drawn claims the SOURCE, and both light up |
| Other write paths | `ArtRevealItem.release()` skips a borrowing series -- writing there would end the borrow silently and credit the art to nobody. `clean()` refuses a link while an OPEN claim exists, which would otherwise strand the donor and push the fundraiser bar past 100% |
| Partial art | resolution keys on the MAIN image at both levels, never `main OR holo`. Partial art is the norm (`ArtRevealItem.release()` writes `badge_image` alone), so an OR let a holo-only edition override wipe a borrowed main image back to the placeholder |
| Depth | ONE hop, enforced in `clean()`: no self-reference, the source may not itself borrow, and a series others borrow from may not start borrowing |

**Why not derive it from the shared `franchise` FK**, which looks free:

1. Several series can name one franchise, so derivation has no deterministic answer for whose art wins -- it would silently pick one and
   change its mind when rows are added.
2. `BadgeSeries.franchise` already means something load-bearing and different. `audit_badge_coverage`
   reads it as *"this series is expected to cover every non-excluded game in that franchise"*, so
   setting it on a series badge to express sisterhood would flag every other franchise game as a
   coverage gap -- by email, daily. **Two facts, two fields.**

The claim guard keys on the LINK, not on the lender having art yet. Keying on "the lender has an
image" would leave the borrower claimable in precisely the window a donor would claim it: before the
art lands.

## Gotchas and Pitfalls

**The two art write paths have been repointed; `BadgeAdmin` is gone with them.** The fundraiser
(`donation_service.complete_badge_claim`) and `art_reveal.ArtRevealItem.release()` both used to write the
legacy `Badge` table -- `funded_by` and `badge_image` on a row nothing renders, so a donor who funded
artwork was credited invisibly. Both now write `BadgeSeries`, which is what `GroupBadge.art_layers()` and
`effective_funded_by` actually resolve through. `BadgeAdmin` was retained only because `art_reveal`'s
inline autocompleted against `Badge` and dropping the registration fails the ENTIRE admin site's system
check with `admin.E039`, not just art_reveal; that inline points at `BadgeSeries` now, so the registration
went too. Legacy `Badge` / `UserBadge` rows are still READ in several places (titles, job-board coverage,
company pages) and are retained for rollback and audit.

**A sync must never write `Trophy.is_unobtainable`.** It is staff data. `create_or_update_trophy_from_trophy_data`
saves PSN's fields by name (`update_fields`); a full `save()` there writes back the flag as it was read, which
undoes a staff flag set while the sync ran.

**Never delete a `BadgeSeries` or `GroupBadge` row directly; run `delete_badge`.** `Stage`, `SeriesBadgeStanding`
and `SeriesEditionStanding` join a series by its slug, and a hunter's title is a row of its own, so nothing
cascades to them: a bare delete leaves stages counted in the site's totals, points rows, and titles no badge gives
(which `sync_series_titles` cannot see either, since it works from the badges that exist). The admin's delete is
switched off for this reason. Holds and their dates ARE cascade-deleted: a badge made again later is earned again,
with the original completion dates.

**Make the curated badge BEFORE adding stages to its series.** When a series badge is turned into a curated one
and its series then grows, the order matters: grow it first and the next evaluation revokes the old badge (and its
title) from everyone who has not done the new stages, before there is a curated badge to hold. The curated badge does
not catch everyone: it asks for every picked stage on every platform, so a hunter holding one edition only, or a
megamix at N of M, may not qualify. `evaluate_badges --series <slug> --dry-run` lists who would lose what.

**A title goes when the last badge giving it goes, and only after the run's awards.** Several badges can give one
title (a main edition through its series, a curated badge through its own field). `revoke_badge_title_if_orphaned` asks
whether ANY badge the hunter still holds gives it, across series, and `apply_changes` asks once every hold is written:
a run that swaps one giver for another must leave the title worn and its date alone.

**Scope by SERIES, never by badge.** `recompute_standing` REPLACES a series' standing from only the
editions it is handed. Evaluate one edition of a two-edition series and the other's XP silently becomes
zero. Every entry point resolves to series, then to all live editions of them.

**`base_satisfied_count` is NOT the XP numerator.** It counts gating stages, so it is the progress
fraction's numerator and is structurally `<= gating_count`. XP reads `xp_stage_count`, which counts every
in-scope stage cleared. Wiring XP to `base_satisfied_count` silently stops paying for stages that went
unobtainable; wiring progress to `xp_stage_count` produces bars over 100%.

**Cross-platform satisfaction means an edition can be 'started' by work on another platform.** Any test or
fixture that needs two INDEPENDENT editions must give them stages that do not overlap platforms — the
shared-stage shape no longer produces an untouched edition. See `_split_edition_series` in
`tests/engine/test_badge_xp.py`.

**A stage reaches its games three ways, and every membership query must follow all three.** Direct
(`Stage.concepts`), bundled (`concept_bundles -> concepts`) and trophy group (`trophy_groups -> concept`).
Use `trophies/services/stage_membership.py` (`in_series_q`, `stage_has_concept_q`, or
`concept_series_paths()` / `stage_concept_paths()` to read through each path), with `lists_only=True` for a
question about the list itself (see the trophy-group section). Matching only the first path misses every
bundled game, which was a real bug in both engines; retyping the paths at a call site is how the next one
would happen. Not yet moved over, and still reading `Stage.concepts` alone: the site-wide unique-badge-games
stat (`core/services/stats.py`).

**Editions overlap for trophies but not for badges.** A cross-gen game counts toward both editions'
trophy figures, but a `GroupBadge` belongs to exactly one `PlatformGroup`. So per-edition badge counts sum
to the total and per-edition trophy counts do not.

**Announcements are at-most-once, and need to be.** Because a hold is binary, a revoke-then-re-earn is
indistinguishable from a first earn. `GroupBadgeAnnouncement` records every (hunter, badge) ever
announced and is never deleted. A Redis cooldown is not a substitute: any TTL short enough to be a
cooldown has expired by the time year-later PSN flux re-triggers the earn.

**Mastery's date never re-stamps while it holds.** `diff` changes mastery on the TRANSITION only. Comparing
the date as `earned_at` is compared would re-stamp every master whose stage dates are missing on every run
(the undated-earn churn above).

**Whether Mastery is offered is a catalogue fact, and it moves.** Marking a game unobtainable (or a delisting
on Ultra HD) can turn a stage into an extra, and the next evaluation masters everyone who already cleared it,
silently when the clear is older than `REWARD_RECENCY`. Undoing the flag takes those crowns back, as a new
stage takes a hold back. Never read `finished` as "mastered": on most badges it is holo.

**Series rewards are scoped by series too.** `apply_series_rewards` reads every live edition's result from
`desired`, as `recompute_standing` does: hand it one edition of a two-edition series and the Full Set reads as
lost. It never raises (a reward must not cost a badge its announcement or the XP recompute) and creates with
`get_or_create`, so a sync and the nightly racing one hunter cannot abort each other. The nightly batch reads
the catalogue's awards once, not once per profile.

**A `SeriesAward` outlives a series that goes dormant.** A series whose every edition leaves the catalogue is
never evaluated again, so its awards stay, as its dormant holds do. Readers go through live editions.

**Every award records a celebration moment** (`moment_service.record_badge`, inside `apply_changes`), on
every path including the nightly run: a badge earned is news however it was noticed. It never raises, so a
failed moment cannot roll back the awards. See [Celebration Moments](../features/moments.md).

**Announce BEFORE `recompute_standing`.** `apply_changes` is atomic and has committed; the recompute is
not and can time out. Announcing after it meant a timeout swallowed the announcement permanently, since
`awarded` is a transition that never fires again.

**`earned_count` is a manual denorm owned by `apply_changes`** (no signals). The revoke decrement is
clamped with `Greatest(..., 0)`: the column has a `>= 0` check constraint and the apply is one
transaction, so unclamped drift aborted the whole evaluation, not just the counter.

**A `Profile` delete bypasses `apply_changes`.** The cascade drops holds without decrementing, so
`reconcile_group_badge_earned_counts_on_profile_delete` (a `pre_delete` signal) handles it.

**`is_live` gates evaluation AND every figure.** A dormant edition is invisible to XP, to `badges_held`,
to the digest and to the community stats. Counting held rows without that filter made a curator's
smoke-test badge show up in a real hunter's totals.

**The showcase peek has no finish of its own.** `group_badge_quick_peek` renders a badge with no hunter
behind it, so it is plain: no holo, no Mastery rim or crown. How badges work shows its hero and its holo
and Mastery beats on REAL badges in those finishes, and picking one up used to drop the very finish the
beat teaches (owner, 2026-10-26). Each of those medallions now sends its finish (`?finish=holo|mastered`,
`SHOWCASE_FINISHES` in `badge_views.py`). Only the showcase honours it: a hunter's own peek
(`group_badge_progress_peek`) always shows the state they really hold, whatever the query says. Those
tappable medallions also draw the badge's OWN edition (`group_medallion_layers`, as the peek does): they
used to sit on the platinum plate, so a Legacy HD badge turned gold when picked up. Only the page's
editions legend, which is not tappable, still puts a subject on each edition's plate to teach the metals.

## Curator authoring in admin

These affordances exist on the admin side because the models are shaped for the engine, not for the person
filling them in.

**The subject pickers are scoped by field.** `Franchise` holds IGDB franchises AND IGDB collections in
one table (separate ID namespaces, one model), so an unscoped autocomplete offers "Resident Evil" twice
with nothing to tell the rows apart, and `BadgeSeries.franchise` / `.collection` get filled in
interchangeably. The scope is `limit_choices_to` on the model fields, NOT an admin hook: Django applies it
in `AutocompleteJsonView` *and* in form validation, so it covers what the picker offers and what a posted
id is allowed to be. The previous admin-side version keyed on the request's `model_name == 'badge'` and
silently stopped filtering the moment the rebuild renamed the model to `badgeseries` -- a filter that
fails open, with no error, is the reason this lives on the field now. Other `Franchise` autocompletes
(e.g. `ConceptFranchise.franchise`) still see both types deliberately; IGDB lists both kinds of link.

**Stages duplicate onto a new slug.** `Stage` joins to a series by a bare `series_slug` string, so a
series that shares stages with another means re-entering the same concept picks stage by stage.
`StageAdmin`'s "Duplicate selected stages under a new series slug" action copies a selection wholesale:
number, title, the standalone concepts, the trophy groups, and each `ConceptBundle`
with its own members. The originals are untouched, the whole run is one transaction (a committed stage
with no concepts reads to the engine as instantly satisfied, not as broken), and a stage number already
present on the target slug is SKIPPED and named in the message rather than renumbered -- renumbering would
quietly produce a stage list that is not the one the curator copied. The slug is re-slugified on the way
in, because `SlugField` accepts uppercase and `FromSoft` would save fine and then join to nothing.

**Stages make room for an insert.** To add a stage between two others, select the stage at the number you
want in the Stages list and run "Make room: move this stage and every later one down one": that number is
free, and the new stage is added there as normal (`badge_stage_service.open_stage_slot`). One stage per
series per run. Rows move one at a time from the top down, because `unique_together(series_slug,
stage_number)` is checked per row. Renumbering changes no badge, hold or XP: the page renumbers 1..N and the
engine keys stages live. The one place a raw number shows is the Challenge Optimizer ("Stage 3"), from its
15-minute pool cache.

**A series' badges are two lists on its page.** "Main editions" holds one row per platform group (the group locks once
saved). "Curated badges" holds the hand-made ones: name, stages, optional art, optional title, live or not.

- Save a NEW series and its stages first: the stage picker offers only the stages of the series being edited, by
  number and name, bonus stages marked ("3. Crash Bandicoot: Warped").
- A curated badge can be saved hidden with no stages, but not made live (here, in the badge list or by its action)
  without one that is not a bonus stage: nobody could earn it.
- Two names too alike to have different links ("Mainline", "mainline!") are refused, and so is a main edition's name.
- Making one live shows it at once, unearned. `evaluate_badges --series <slug>` gives it to everyone who already
  qualifies, dated by when they finished (the nightly run would too).

**Stages can be generated.** For series and developer badges the stage list follows a formula
(one stage per origin game, oldest first or by studio; a standalone expansion such as Death of the
Outsider is its own origin game, so its own stage), so `generate_badge_stages <series_slug>` builds it
from the series' franchise/collection/developer and the curator tweaks from there. It reads the same
`series_candidates()` the nightly audit checks, so a generated badge audits clean, and `--append` closes an
audit gap, except one whose origin sits in a bundle stage, which it lists for a hand edit instead. Bundles
are never generated. See
[management-commands](../guides/management-commands.md) and `trophies/services/badge_stage_service.py`.

**Stage icons are derived, not stored.** The badge page draws each stage's icon from one of its versions
(`badge_detail_service._stage_icon_url`), ranked in this order (owner's call):

1. **Real cover art** (`Game.has_cover_art`). The icon is a picture of the game, so a delisted version's
   real cover beats the generic PlayStation title icon. If NO version has real art, the stage shows no
   icon at all, rather than a placeholder cropped into the small square.
2. **Still obtainable on that edition**, by the same `_display_playable` rule as the stage's grid (bundle
   members included), so the icon can differ between edition tabs.
3. **Most recently released**: that version's trusted IGDB first PlayStation release, else its PSN date,
   undated last. Ties go to the highest game id.

Every game it reads is already loaded for the stage's cards, so it costs no queries. It replaced a stored
`Stage.stage_icon` that two m2m signals kept as a copy of whichever concept came first, which made the icon
arbitrary and made every stage edit (a duplicate, an append) fight the signal to keep a hand-set one. There
is no way to hand-set an icon now: to change it, change the stage's games.

**Developer badge pages split by studio.** On a developer badge (`is_developer_badge`), an edition whose
stages span 2+ studios shows one ladder per filing studio: the developer first, then its studios A-Z, then
"Other studios" for stages no family studio developed. A stage is filed as one unit over all its games,
bundle members included, by `concepts_filing_studio`, the same rule `generate_badge_stages` orders by.

- **Numbers run on across the sections**, in the order shown, and "Up next" follows that order. The
  requirements tile grid stays one flat grid in the same order. Within a studio, the authored order holds.
- **Retired stages keep their one fenced section**, labelled by studio inside it (owner's call: a fence per
  studio would break up the live ladders and, on a dead edition, leave nothing but fences). The 2+ studio
  test counts retired stages, so a studio whose only stages are retired is still named.
- **Only the badge page pays for it**: `get_badge_detail(studio_sections=True)`. The medallion peek and the
  collection modal leave it off. On a non-developer badge it costs nothing; on a developer badge, a few
  small queries bounded by the studio family's depth and the badge's own games, never the family's
  catalogue (`_stage_studios`).
- **Each studio header shows its IGDB logo** (on the company page's light plate, else a building glyph) and
  links to its company page; "Other studios" links nowhere. Company slugs are stored as IGDB sends them,
  never slugified, so the link is built in the service (`_company_url`) and dropped when the slug makes no
  URL, rather than raising `NoReverseMatch` and taking the whole badge page down.
- **Two studios with the same name** (`Company.name` is not unique) get two adjacent sections with the same
  header: they are filed by company, not by name.
- **An `--append`ed stage moves into its studio on the page** even though its stage number is after the
  last one, so on an appended badge the display order and the authored numbers differ.

## Management Commands

| Command | Usage | Purpose |
|---|---|---|
| `evaluate_badges` | `<username>`, `--all`, `--series <slug>`, `--dry-run`, `--compare-legacy` | The runner. Nightly `--all` is the reconcile that keeps every figure honest |
| `delete_badge` | `<series_slug>`, `--badge KEY`, `--replaced-by SLUG`, `--confirm` | Deletes a series or one badge of it with its stages, points rows and titles. Shows what would go unless `--confirm` (see [management-commands](../guides/management-commands.md)) |
| `audit_badge_coverage` | `--dry-run`, `--always` | Emails franchise/collection/developer series that are missing games (developer = studio + subsidiaries + former identities, developed credits only), plus developer series pinned to a renamed company |
| `generate_badge_stages` | `<series_slug>`, `--append`, `--dry-run` | Builds a series' stages, one per origin game (see [management-commands](../guides/management-commands.md)) |
| `convert_series_to_groups` | see `--help` | Cutover seeding: builds `BadgeSeries` + `GroupBadge` from the legacy rows |
| `badge_candidates` | `--limit`, `--include-existing` | Read-only: which franchises/series would make a good badge (2+ live-contracted games on one edition), best attended first |
| `build_badge` | `--franchise`, `--series`, `--developer`, `--slug`, `--dry-run` | One-shot authoring: creates the `BadgeSeries`, runs `generate_badge_stages`, then `convert_series_to_groups` (hidden editions), in one transaction |

## Related Docs

- [badge-backend-rebuild.md](../design/rebuild/badge-backend-rebuild.md): design + cutover record
- [leaderboard-system.md](leaderboard-system.md): the board reads
- [gamification.md](gamification.md): the other XP economy (jobs / Pursuer Level)
