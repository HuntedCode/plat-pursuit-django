# Prod Deploy Checklist — Gamification Rebuild

> **Purpose.** The rebuild lives on the long-running `rebuild` branch and does not touch production until launch. Along the way, individual changes accumulate **deploy-time obligations** that can't be captured in code alone: data backfills, one-off command runs, cron registrations, manual dashboard config, and prod-bound PR merges. This doc is the single running list so none of it is lost between now and the cutover.
>
> **How to maintain this.** Whenever a change defers work to deploy (a migration that needs a follow-up backfill, a new command that must be run once, a new cron, a manual config step), **add a row here in the same commit**. Check items off as they're done. When the rebuild ships, this doc is the runbook.

## How to read this

| Field | Meaning |
|---|---|
| **When** | `Now` = a prod task outstanding today (already on `main`/prod path) · `Launch` = run at/after the rebuild cutover · `Post` = after launch, once data settles |
| **Idempotent?** | Safe to re-run? (re-runs that double-count or clobber are flagged) |
| **Blocks** | What stays broken / empty until this runs |

---

## Challenges beta release, 10 Oct 2026 -- the runbook

The branch `feature/challenges/rebuild` carries `trophies/0341`, `challenges/0001`-`0009` and the What's New
entry. Every challenge table is created empty, so nothing needs a backfill. The rows referenced below (N-T, 14)
carry the reasoning; this is the order. No notification template to load: see row M.

**Before deploying (prod shell, all read-only)**

1. **0340 is applied** (row S): `python manage.py showmigrations trophies | tail -4` lists `0340` as `[X]`.
2. **The nine title names are free** (rows N and Q): in `manage.py shell`,
   `Title.objects.filter(name__in=['A-Z Champion', 'A-Z Legend', 'Job Challenge Champion', 'Job Challenge Legend', 'Calendar Marker', 'Calendar Keeper', 'Calendar Chronicler', 'Calendar Champion', 'Calendar Legend'])`
   returns nothing. If one is taken, stop: rename OURS in `challenges/services/rewards.py` first.
3. **The beta flag is unset** (row R): `CHALLENGES_BETA_MEMBERS_ONLY` is absent from the Render env (it defaults on).

**Deploying**

4. Merge `feature/challenges/rebuild` into `main` and deploy. `migrate` applies `trophies/0341` (millisecond-scale
   on ~138k rows, row 14) and the nine challenge migrations (empty tables, rows O and P).
**After deploying**

5. `python manage.py nightly --dry-run` lists challenge detection between contracts and milestones, and
   `python manage.py process_challenges --dry-run` exits clean (row T).
6. In a browser:
   - `/community/challenges/` and the Hall of Fame show their empty states with "Start a challenge" and no toolbar.
   - As a member, `/my-challenges/` opens the "How Challenges work" intro once. Start a Plat Calendar: it opens
     already filled, with the opening ceremony.
   - As a free hunter, `/my-challenges/` shows the beta card, and Start is refused with the beta message.
   - The avatar's What's New dot lights for the beta entry.
   - On `/career/`, tapping the rank bar under the hero opens "Pursuer ranks" with your rank marked. (Rides
     the same deploy; nothing to migrate.)
7. Tonight's nightly runs `process_challenges` after `process_contracts`; nothing to schedule.

**Ending the beta: the public release** (branch `feature/challenges/public-release`). The branch flips the
setting's DEFAULT to off, so merging and deploying IS the release, and the What's New entry
(`2026-10-challenges-open`) lands in the same deploy. No migrations, no commands.

1. Before deploying: `CHALLENGES_BETA_MEMBERS_ONLY` is still ABSENT from the Render env (row R). If somebody set it
   to `True`, delete it, or the beta carries on under the new default.
2. If the release day is not 18 Oct, change the entry's `published` date in `core/whats_new.py` first (the modal
   shows it).
3. After deploying, as a free hunter: Start works on `/my-challenges/` with no beta card, the "How Challenges
   work" intro opens once in its live version, the What's New dot lights for "Challenges are open to everyone",
   and `/support/` shows six perk tiles including "Unlimited optimizer plans".

## Launch tasks (rebuild cutover)

### Data backfills & one-off commands

| # | Task | Command | When | Idempotent? | Blocks | Done |
|---|------|---------|------|-------------|--------|------|
| ~~1~~ | ~~Compute badge rarity~~ — **DROPPED.** `recalc_badge_rarity` was deleted in cutover 5b; rarity is derived live by `badge_rarity.py` and needs no backfill | — | — | — | — | n/a |
| ~~2~~ | ~~Backfill earn ranks~~ — **DROPPED.** `backfill_earn_ranks` was deleted in cutover 5b. There is no permanent `earn_rank` in the current model: rank is the hunter's LIVE position among current holders, ordered by `earned_at` | — | — | — | — | n/a |
| 3 | **Backfill per-edition `group_progress`** — populates the new `SeriesBadgeStanding.group_progress` read-model (per-edition `[cleared, gating]`) on every existing standing. `recompute_standing` writes it on each sync, but pre-existing standings hold `{}` until re-evaluated. | `python manage.py evaluate_badges --all` | Launch (after migrations) | Yes (full recompute from scratch) | Collection wall + badge-detail per-edition progress read empty/stale for pre-existing standings until their owner next syncs | ☐ |
| 3a | **Migration `0286_alter_seriesbadgestanding_group_progress`** — help_text only, no data change and no column change. Applies on deploy with the rest; listed so it is not mistaken for a schema change needing a backfill. | (auto, on `migrate`) | With the collection work | Yes | nothing | ☐ |
| 3b | **Re-run after the read-model widened (2026-08)** — `recompute_standing` now stores an entry for every EARNABLE edition, not only ones with cleared > 0, so an untouched edition carries its real `[0, gating]`. Until this runs, the Collection caption still shows no chase count on an edition the hunter has not started (it degrades to blank, never to a wrong number). Same command as #3; idempotent. | `python manage.py evaluate_badges --all` | With the rarity/collection work | Yes (full recompute) | "0 / N stages" missing on unstarted editions | ☐ |
| 4 | **Backfill grouping read-models** — materializes `Genre/Theme/Franchise/Company.representative_game` (the tile + detail-hero cover) AND `Genre/Theme.related_tags` (the detail-page related rail) for the rebuilt `/genres/` list, `/genres\|themes/<slug>/` detail, `/franchises/` list + detail, AND `/companies/` list pages. The franchise cover pick honors `is_excluded`/`is_spinoff` link flags. Until it runs, tiles render the neutral placeholder and tag detail pages show no related rail. Then keep fresh via the daily cron below. | `python manage.py recompute_tag_covers` | Launch (after migrations) | Yes (recomputes from scratch; stable pick) | `/genres/` + `/franchises/` + `/companies/` tiles show the glyph placeholder; tag detail pages omit the related-tags rail | ☐ |
| 5 | **Migration `0294_userconceptrating_recommendation`** — a single nullable-by-default column add, applies with the rest; listed so it is not mistaken for something needing a backfill. **There is no backfill and cannot be one:** a declared recommendation cannot be inferred from scores. Every pre-existing rating therefore re-enters the Rate My Games queue exactly once, which IS the mechanism (it also gives each old rating its one chance at a quick take). Expect prolific raters to see their "games waiting" figure jump on deploy — the header splits it ("3 new · 12 need a rec") so that reads as a prompt rather than lost data. | (auto, on `migrate`) | With the ratings work | Yes | nothing | ☐ |
| 6 | **Migration `0295_alter_userconceptrating_recommendation`** — narrows the choices from four to three and carries a **data migration** with it, mapping any `bad_game_good_plat` row to `worth_it`. Narrowing `choices` does not touch the column, so a row left holding the retired value would survive and render its raw slug through `get_recommendation_display`. In practice this touches nothing outside a dev database (the fourth option existed only between 0294 and 0295, neither of which has reached prod), but it must run AFTER 0294 — which it does, by dependency. | (auto, on `migrate`) | With the ratings work | Yes (no-op once run) | nothing | ☐ |
| 7 | **Migration `0296_alter_userconceptrating_recommendation`** — a LABEL-only reword of the middle option ("Great game, rough platinum" -> "Good game, tough plat", and its no-platinum twin "Great game, rough trophies" -> "Good game, tough trophies" -- the twin lives in `RECOMMENDATIONS_NO_PLAT`, which by design appears in no migration at all, since the VALUES are identical and Django validates values rather than labels). The value `good_game_bad_plat` is untouched, so no row changes and nothing needs to run in order; Django only wants a migration because `choices` differs from the last recorded state. Listed so it is not mistaken for a second data migration alongside `0295`. | (auto, on `migrate`) | With the ratings work | Yes | nothing | ☐ |
| 8 | **Seed the contract-candidate queue** — first run of the media-density contract pipeline (the rule calibrated on prod 2026-08-31: Tier A 0% flagged shovelware, 100% recall against the curated contracts). Populates `ContractCandidate` for every uncontracted trusted-matched IGDB game and auto-stages the first Tier A batch as `is_live=False`. Preview with `--dry-run` first. **LAUNCH SET IS THE ~1,000 CONTRACTS THAT ALREADY EXIST** from the badge stages (owner call 2026-09-01): that is the number to launch on, so do **not** raise `--max-stage` to bulk-stage the backlog. Leave the nightly cap at its default and let the queue accumulate for review; publishing rate after launch is a deliberate trickle, not a one-time flood. Nothing here is user-visible until staff flip `is_live` in the Contract admin. | `python manage.py evaluate_contract_candidates --dry-run`, then without the flag | Now (after the 2026-09-01 prod deploy) | Yes (idempotent; safe to repeat) | No candidate queue exists, so no game — new releases included — ever surfaces for a contract | ☐ |
| 9 | **Make published contracts claimable retroactively** — `process_contracts --all` re-runs reach-detection against every profile's CURRENT completion state. Without it a hunter who platinumed a game before its Contract existed NEVER gets credit: the sync hook only marks contracts for concepts touched on that sync, so a two-year-old platinum is invisible to a contract published today. Detection only — it stamps `*_reached_at` (claimable) and grants no XP; banking stays the hunter's action. **Run it once at launch for the ~1,000 badge-derived contracts, then again after each publishing wave.** Because the rest trickle out, hunters get a steady drip of claimables rather than one pile, and each run is far smaller than a full catalogue sweep would have been. Still a LONG job at this size: use a one-off Render job, not an interactive shell. **Use the plain `--all` ONCE, at launch: it is a FULL sweep of every live contract every time, so re-running it after a wave re-detects all 1,000+ again. For every wave after the first use `--all --incremental`,** which sweeps only contracts whose `updated_at` moved since its watermark (publishing flips `is_live`, which bumps it) and still forces a full pass weekly. That weekly pass is not optional padding: a contract's `updated_at` does NOT move when its MEMBERSHIP changes, because members are derived from IGDB matches, so a concept anchored today can join an untouched contract and only a full pass sees it. `--incremental` is built to be the nightly cron mode, so consider scheduling it rather than running waves by hand. | `python manage.py process_contracts --all` at launch, then `--all --incremental` (preview with `--dry-run`) | At launch, then after each publishing wave | Yes (idempotent; re-detects from current state) | Every pre-existing platinum stays unrecognised — hunters only earn contracts for games they finish from that day forward | ☐ |
| 10 | **Backfill the Shovelware Free board** — `ProfileTrophyStanding` (migration `0332`) is created EMPTY, and the board that reads it is now the DEFAULT tab at `/leaderboards/`. Until this runs, a bare `/leaderboards/` renders an empty wall to every visitor, signed in or not — this is not a degraded corner of a page, it is the landing state of the section. **Run it in the same maintenance window as the migration, before the deploy is announced.** `update_shovelware` must have run at least once first (it is now `nightly` step 1), or every game reads as clean and the board is a copy of Trophies. Long job: use a one-off Render job, not an interactive shell. `--dry-run` reports the row count without writing. After this, the nightly keeps it fresh and no further runs are needed. | `python manage.py update_shovelware`, then `python manage.py recompute_clean_standings` (preview with `--dry-run`) | Launch (after migrations, BEFORE announcing) | Yes (recompute from scratch; skips unchanged rows) | `/leaderboards/` — the DEFAULT board — is an empty wall for every visitor | ☐ |
| 11 | **Migrations `0333_total_trophies_raw` + `0334_profile_board_indexes_on_raw`** — 0333 adds `Profile.total_trophies_raw` (unfiltered trophy total) and fills it; 0334 moves the Trophies board's two partial indexes onto it. They are SPLIT deliberately: 0334 needs `atomic = False` for CONCURRENTLY, and under that Django replays from operation 0 after a partial failure — bundled, the replay would hit `AddField` and die on "column already exists" with the operator mid-deploy. **Needs no backfill task**: every earned trophy is one of the four type counters, which are already unfiltered, so the fill is one arithmetic UPDATE inside 0333, narrowed to profiles that hold a trophy (the other ~250k rows are already correct at 0 and writing them would row-lock the table against live sync). Old code is what protects the gap between the two migrations — the board keeps reading `total_trophies` until the deploy swaps it. Listed here so it is not mistaken for something needing a follow-up run. **It DOES rebuild two indexes on `Profile` CONCURRENTLY** (~300k rows), so expect it to take minutes; `atomic = False`, and a build that fails partway leaves an INVALID index that must be dropped by hand before re-running — the migration docstring has the exact SQL. | (auto, on `migrate`) | Launch (with the leaderboard work) | Yes | Nothing; but if the index build fails and is not cleaned up, `trophy_rank` seq-scans a 48-column table on every authenticated page view | ☐ |
| 12 | **Backfill the Rarity Score board** — `ProfileRarityStanding` (migration `0335`) is created EMPTY, so the Rarity Score tab renders an empty wall until this runs. LESS urgent than #10 because Rarity Score is not the default tab: the landing still opens on Shovelware Free, so an empty Rarity Score board is one quiet tab rather than the section's front door. Needs NO prior step — it reads `Trophy.trophy_earn_rate`, PSN's own figure written during sync, so nothing in `nightly` has to precede it. Long job (it aggregates every linked hunter's earned trophies): use a one-off Render job, not an interactive shell. `--dry-run` reports the row count without writing; a budget-capped run resumes from a cursor rather than restarting, so it is safe to bound. After this the nightly keeps it fresh. | `python manage.py recompute_rarity_standings` (preview with `--dry-run`) | Launch (after migrations) | Yes (recompute from scratch; skips unchanged rows) | The Rarity Score tab is an empty wall | ☐ |
| 13 | **Repair `ProfileGame.progress` rows outside 0-100, then re-award what they blocked** — PSN can hand us a self-contradictory payload during a trophy-list restructure (The Long Dark NPWR13317_00: earned=88 against defined=76, grade-weighted to `progress=111`). The sync now refuses such a value, but rows poisoned before the fix only self-heal on a sync that WALKS, and a hunter who finished the game and earns nothing on it again may never trigger one. This is not cosmetic: `progress == 100` is an equality test for badge `full_complete`, contract completion, the plat-card gate, `Profile.total_completes` and `Game.full_completion_count`, so each poisoned row is a hunter silently denied credit for a game they completed. 3 rows at the time of writing (2 on The Long Dark at 111, 1 on Neverwinter at 101). Clamping to 100 matches the fix's own rule for a payload whose earned count covers the defined set; spot-check each row against its EarnedTrophy rows first, since a row with unearned trophies should take the floored count-based value instead. Then re-evaluate those profiles so the credit actually lands. | `ProfileGame.objects.filter(progress__gt=100)` in a shell to review, then `.update(progress=100)`, then `evaluate_badges` + `process_contracts` scoped to the affected profiles | Now (with the `fix/psn-progress-correction-gate` deploy) | Yes (the filter is empty on a re-run) | Affected hunters keep a completion that counts for no badge, contract or plat card, and shows an impossible percentage on the game page | ☐ |
| 14 | **`trophies/0341`'s lock strategy — RESOLVED 2026-09-27, ships as generated. No action.** (Challenges rebuild, branch `feature/challenges/rebuild`.) It adds two rules to `trophies_contractxpgrant`: a partial `UNIQUE INDEX ... WHERE source = 'challenge'` and a `CHECK` that a challenge-source grant names its slot. Both are non-concurrent, and the check takes **ACCESS EXCLUSIVE** — which blocks READS, not just writes, and this table is read on every Career render (`job_render.build_profile_jobs` aggregates over it). So the question was lock DURATION, never correctness: every existing row has `source != 'challenge'`, so the check validates cleanly and the index lands empty. **Measured on prod: 138,176 rows.** At that size both scans are millisecond-scale and the lock is a non-event, so the migration is left alone. Recorded because the reasoning is the reusable part: if this table ever passes a few million rows, a future constraint on it must SPLIT into three migrations — the `AlterField`s (state-only), then `CREATE UNIQUE INDEX CONCURRENTLY` via `SeparateDatabaseAndState` with `atomic = False`, then the check added `NOT VALID` and validated separately. The split is mandatory in that case, not stylistic: under `atomic = False` Django replays from operation 0 after a partial failure, so a bundled retry dies on "already exists" with the operator mid-deploy (same trap as 0333/0334 above). There is no precedent for `SeparateDatabaseAndState` or `NOT VALID` in this repo — only `AddIndexConcurrently`, which covers neither unique constraints nor checks. | None — decided | n/a | n/a | Nothing | ☑ |

> **#10 depends on migrations 0332-0334 AND on at least one `update_shovelware` run** (now `nightly`
> step 1). It is also the one with a user-visible failure mode if it is skipped or run out of order — it backs the
> DEFAULT leaderboard tab, so getting it wrong is a blank landing page rather than a stale figure.
>
> **Ordering:** #1 and #2 depend on the STEP 2 schema migrations (`UserBadge.status`/`earn_rank`, `Badge` rarity fields); #3 depends on the `SeriesBadgeStanding.group_progress` migration (`0276`); #4 depends on the `Genre/Theme.representative_game` + `.related_tags` migrations (`0277`, `0278`), the `Franchise.representative_game` migration (`0279`), AND the `Company.representative_game` migration (`0280`). All run after migrations; run order between them doesn't matter. **Note:** #3 was verified on beta (evaluate_badges backfills group_progress as expected) — it still needs a run on prod at cutover.

### Cron / scheduling

> **SEQUENCING (2026-09-02): every cron change happens AFTER the deploy, never before.** An
> earlier draft called this a pre-deploy prerequisite. It is not, and doing it early breaks things
> in both directions:
>
> - **Removing an entry early degrades the LIVE site.** Until the deploy lands, prod is running
>   pre-rebuild code where `update_leaderboards` still exists and still does its job. Delete its
>   entry the day before and leaderboards simply stop updating for that gap.
> - **Adding an entry early fails.** `nightly` is a rebuild command. Scheduled before the deploy,
>   it fires against old code and dies with `Unknown command`.
>
> The order that works, once the deploy is verified:
>
> 1. **ADD `nightly` (04:00 UTC) FIRST.** It runs SEVEN steps in dependency order: `update_shovelware`
>    -> `recompute_clean_standings` -> `evaluate_badges --all` -> `detect_dlc_and_refresh` ->
>    `process_contracts --all --incremental` -> `recompute_milestones` -> `audit_badge_coverage`.
> 2. **THEN delete the five standalone entries** for the commands it now owns -- including the 04:00
>    `update_shovelware` entry, which is the one most easily missed because `nightly` shares its slot.
>    Leaving it runs the detector twice, concurrently, and reinstates exactly the undefined-order race
>    with `recompute_clean_standings` that folding it in removed. Add-before-delete, so there is never a
>    window with neither. Deleting them first would stop every job at once, silently -- a cron that does
>    not exist raises nothing.
> 3. **THEN delete `update_leaderboards`**, whose command no longer exists.
>
> Prefer PAUSE over DELETE while the deploy is still settling: pausing is one click to undo.


| # | Task | When | Done |
|---|------|------|------|
| 1 | **Register `recompute_tag_covers` cron** — new daily Render Cron Job (`python manage.py recompute_tag_covers`, 03:45 UTC) keeping the genre/theme tile covers fresh as games sync. Documented in [cron-jobs.md](../../guides/cron-jobs.md). The one-time backfill is task #4 above; this is the ongoing schedule. | Launch (Render dashboard) | ☐ |
| 0 | **Review the WHOLE cron list against [cron-jobs.md](../../guides/cron-jobs.md) before creating anything.** The rebuild changed which commands exist and which are folded into `nightly`, and Render crons live in the dashboard rather than in config, so nothing in the repo can reconcile them for you. Two specific traps: (a) `evaluate_badges --all`, `detect_dlc_and_refresh`, `audit_badge_coverage`, `recompute_milestones` and (since 2026-09) `update_shovelware` are now STEPS OF `nightly` -- a standalone entry for any of them runs it a second time, concurrently, over every profile; (b) `update_leaderboards` was deleted in the rebuild, so any surviving entry fails with `Unknown command` on every fire. Confirm each entry names a command that still exists. | Launch (Render dashboard), FIRST | ☐ |
| 3 | **Register `evaluate_contract_candidates` cron** — new daily Render Cron Job (`python manage.py evaluate_contract_candidates`, **04:45 UTC**). The slot is LOAD-BEARING: it must follow `update_shovelware`, which since 2026-09 is `nightly` STEP 1 (so it still starts at 04:00 -- that is why it leads the chain), because the shovelware override reads the flags that job writes — fire it earlier and a freshly-flagged game can auto-stage. Each run re-evaluates the catalogue, keeps the review/snooze queues current (snoozed rows are re-checked as IGDB pages gain media), and auto-stages up to 150 Tier A contracts per night in player-demand order, always `is_live=False`. Leave the cap at 150: with the ~1,000 badge-derived contracts as the launch set, this queue is the TRICKLE that feeds post-launch publishing waves, not a backlog to clear. Documented in [cron-jobs.md](../../guides/cron-jobs.md); the one-time seed is task #8 above. **Not gated on the rebuild cutover** (pipeline shipped to prod 2026-09-01). | Now (Render dashboard) | ☐ |
| 3c | **Migration `0336_contract_announcement_posted`** ships with the deploy and needs NO backfill — listed here only so it is not mistaken for a schema change that does. It adds `announcement_posted` (BooleanField, default False, indexed). Every row already carrying `announced_at` predates the column, and what happened to it (posted, or recorded by `--baseline`) is not recoverable from the data, so they all read as never-posted. That is the safe direction: the cost is a contract missing from one Career modal, where the other direction announces a catalogue nobody was told about. Running `--baseline` BEFORE the migration is deployed is also safe — old code writes only `announced_at`, and the column then lands at its False default for the same end state. | Deploy | ☐ |
| 3d | **Set `DISCORD_CONTRACTS_WEBHOOK_URL`** — create the Job Board channel in Discord, add a webhook, put the URL in Render env. Do this BEFORE registering the cron in task #4, or the first wave lands in the platinum channel: unset falls back there by design (a cron should keep working through a half-finished deploy) and the run's success line will say `(DISCORD_CONTRACTS_WEBHOOK_URL is unset)`. Verify with `announce_contracts --test-webhook` first, which posts to `DISCORD_TEST_WEBHOOK_URL` and stamps nothing. | Launch (Render env) | ☐ |
| 4 | **Register `announce_contracts` cron** — new daily Render Cron Job (`python manage.py announce_contracts`, **06:00 UTC**), after `nightly` (04:00) has finished, so a wave published by a curator during the day and one made claimable overnight land in one post. **Silent when nothing is new**, which is most days. **Run `announce_contracts --baseline` BY HAND, once, before registering this — it is REQUIRED, not insurance.** The ~1,000 launch contracts DO carry `went_live_at` (checked on prod 2026-09-10; this checklist said otherwise for months), so `pending_contracts()` sees every one of them and the first real run refuses the wave over `MAX_WAVE`. Baselining records them as known, posts nothing, and — because it leaves `announcement_posted` False — keeps them out of the Career modal too. Documented in [cron-jobs.md](../../guides/cron-jobs.md). **The Career new-contracts modal depends on this cron**: it is gated on a POSTED announcement, so with no cron registered nothing is ever posted and the modal never fires for anyone. | Launch (Render dashboard), AFTER the baseline run | ☐ |
| 2 | **PAUSE the `process_scheduled_notifications` cron** — the notification system is [hidden pending rebuild](rebuild-playbook.md), and this hourly job is the only outbound delivery path still live. With the staff compose UI unrouted nothing new can be scheduled, but the job would keep delivering rows already queued, sending people to a page that redirects home. Un-pausing is the same toggle when the rebuild ships. | Launch (Render dashboard) | ☐ |

### Manual config (dashboards, env, third-party)

| # | Task | When | Done |
|---|------|------|------|
| M1 | **Pause the `send_monthly_recap_emails` Render cron** (3rd of month, 06:00 UTC). The monthly recap is being rebuilt and nothing should go out carrying the old design. `settings.MONTHLY_RECAP_SEND_ENABLED` now defaults to **False**, so the command fails safe even if the cron fires — pausing it is belt-and-braces, and stops a pointless monthly run. **Note this stops the in-app notification too**: it is dispatched from inside the email loop, so the two cannot be separated without lifting it out. Re-enable by setting `MONTHLY_RECAP_SEND_ENABLED=True` in the environment when the rebuilt email ships. | With the recap rebuild | ☐ |
| M2 | **Run `collectstatic`.** `staticfiles/` is badly stale in this working copy (`monthly-recap.js` dated April, `output.css` two days behind), which is invisible in dev — runserver serves from `static/` — and fatal in prod, where WhiteNoise serves `STATIC_ROOT`. Shipping without it serves an April recap controller against the rebuilt templates. | Every deploy, but verify this one | ☐ |
| M3 | **Apply migrations `0287` and `0288`.** 0287 is a `help_text` change on `MonthlyRecap.badge_xp_earned`; 0288 adds the three JSON fields the new context beats persist (`taste_data`, `community_comparison_data`, `month_in_history_data`). Both are additive — no backfill, and recaps generated before them simply omit the new beats. | With the recap rebuild | ☐ |
| M4 | **Apply migrations `users.0019` and `trophies.0289`.** 0019 adds `CustomUser.timezone_confirmed_at` (nullable, no backfill -- null correctly means "never asked", which is true of everyone before this ships). 0289 is a data migration setting `has_been_viewed = False` on every MonthlyRecap, so the rebuilt ceremony reads as unwatched for everybody. **Note the blast radius**: the dashboard's recap module gates its share-card preview on that same flag, so it reverts to offering the recap rather than showing a stale card. That is intended. Non-destructive (a display signal only) and safe to unapply -- the reverse is a documented no-op, because which months each hunter had watched exists nowhere else once it runs. | With the recap landing page | ☐ |


---

### Contract rollout: launch on what exists, trickle the rest (owner call, 2026-09-01)

The badge stages already give prod roughly **1,000 live contracts**, and that is the number the
Job Board launches on. The media-density pipeline keeps running nightly, but its output is a
REVIEW QUEUE, not an auto-publish: it stages Tier A candidates at `is_live=False` (150/night, in
player-demand order) and staff publish in waves afterwards.

What that means in practice:

- **Do not bulk-stage.** Leave `--max-stage` at its default. The earlier plan of raising it to
  clear a ~6,300 backlog is superseded.
- **Publishing rate is the real trickle**, not the stage cap. The cap only governs how fast the
  staged queue fills for review.
- **`process_contracts --all` follows each wave**, so newly published contracts become claimable
  against hunters' existing back catalogues. Because waves are small, each run is far cheaper than
  a single full-catalogue sweep, and hunters get a steady drip of claimables instead of one pile.
- The batched claim path (`grant_job_xp_bulk`, 2026-09-01) makes a large claim safe regardless, so
  it is now belt-and-braces here rather than the thing holding the rollout up.

### Telling the community: `announce_contracts`

Each wave gets a Discord post (grouped by job, linking to the board with Latest applied), and the
Career board + job detail both grow a **Latest** chip over a 14-day `went_live_at` window.

**The launch set needs `--baseline`, and this section was wrong about that twice.** It first claimed
the seed would create them live and `save()` would stamp each one; then it claimed the opposite —
that they carry NULL because they predate migration `0320`. Checked against prod on 2026-09-10:
**they carry real `went_live_at` stamps.** So `pending_contracts()` sees all ~1,000, and the first
real run refuses the wave over `MAX_WAVE` rather than posting a wall. That refusal is the guard
working; `--baseline` is the answer to it, and running it is a REQUIRED cutover step.

The Latest chip is unaffected either way, because those stamps sit at launch and fall outside its
14-day window. Worth an eyeball on the board after the deploy all the same — a wrong assumption
about these rows is what this paragraph keeps correcting.

**`--baseline` leaves `announcement_posted` False**, which is what keeps the launch catalogue out of
the Career new-contracts modal. Recording a backlog as known and announcing it to every hunter would
otherwise be the same act.

**ORDER MATTERS, and getting it wrong cannot be undone.** `--baseline` stamps EVERY pending contract
when `--limit` is absent, and `announced_at` is never cleared. A real wave published between the
deploy and the baseline run is therefore posted nowhere and shown to nobody, permanently, short of
clearing `announced_at` by hand. **Baseline first, publish second.**

**Answer the `MAX_WAVE` refusal with `--baseline` and nothing else.** The error message offers
`--limit N` and `--force` as peers; for the launch set they are not. Both go through
`mark_announced`, so both set `announcement_posted`: `--limit 40` puts 40 launch-era games into every
hunter's Career modal, and `--force` puts all ~1,000 there on top of posting them to Discord.

**The code rule that still holds**: `Contract.save()` only stamps `went_live_at` on the TRANSITION to
live, so a curator opening a launch-era contract to fix a typo does not republish it. Without that,
the set would leak into "new" one edit at a time, which no cutover step could prevent.

The `MAX_WAVE` (40) guard stays, for the case it actually protects: a staff sweep publishing
hundreds of staged candidates in one changelist action. The command refuses rather than posting a
wall, and `--dry-run` / `--test-webhook` can both inspect an oversized wave without `--force`.


## Outstanding prod tasks (independent of rebuild launch)

These are already on the `main`/production path and can/should happen before cutover.

| # | Task | Action | When | Done |
|---|------|--------|------|------|
| A | **Art Reveal self-heal** — auto-completes already-revealed funder claims (attribution + email) via an event-wide sweep | Merge the self-heal PR to `main`, redeploy | Now | ☐ |
| B | ~~**Retire deprecated milestones**~~ — **OBSOLETE (2026-08).** Superseded by the Lane 2 teardown: the entire legacy milestone engine (and the `retire_milestones` command itself) was deleted. Migrations `0282` + `0283` remove the ladder-granted `UserTitle` rows and drop the tables on deploy — nothing to run by hand. **One follow-up:** after `migrate`, run `python manage.py populate_user_titles` (idempotent) to re-create any badge-granted title that happened to carry `source_type='milestone'` and was swept up. | `python manage.py populate_user_titles` (after migrate) | With the teardown deploy | ☐ |
| C | **Recompute job XP under the flat curve** — the XP-economy engine PR switches per-job leveling from the old escalating capped curve to flat cap-less (K=3,000) + T=6,000. Ledger amounts (`ContractXPGrant`) are immutable; only the level *derivation* changes, so every `ProfileJobXP.level` must be re-derived. Idempotent (rebuilds from the ledger). Run AFTER migration `0255_*` is applied. | `python manage.py recompute_job_xp --all` | Now (with the economy PR deploy) | ☐ |
| D | **Backfill community completion stats** — populates the new `Game.plats_earned_count` / `full_completion_count` / `avg_completion` columns immediately (they'd otherwise fill within the nightly `recalc_earn_rates` budget). Idempotent (recomputes from ground truth). Run AFTER migration `0256_game_avg_completion...` is applied; use a low-traffic window (full pass over ProfileGame). | `python manage.py recalc_earn_rates --max-minutes 600` | Now (with the community-stats PR deploy) | ☐ |
| E | **Universal-search trigram indexes** — migration `0257_universal_search_trgm_indexes` runs `CREATE EXTENSION pg_trgm` then builds three GIN trigram indexes with `AddIndexConcurrently` (`atomic = False`). Auto-applies on deploy; **no command, no backfill**. The only prerequisites: the DB role can create the `pg_trgm` extension (Render Postgres allows it), and the deploy tolerates a non-atomic migration. Verify it applied (`\di *_trgm` shows the three indexes). Dormant until the rebuilt navbar (`site_suggest`) ships. | Watch the deploy migrate step | Now (main PR already merged) | ☐ |
| F | **Drop the dead `GroupBadge.rarity_*` columns** — badge rarity is now derived LIVE (`badge_rarity.group_rarity`, pursuer-relative over the maintained `earned_count`), so `rarity_pct` / `rarity_class` / `rarity_rank` on `GroupBadge` are unused scaffolding. Remove the three columns in a `main` migration (they were part of the dormant schema PR). No data migration / backfill — nothing reads them. | Add a `RemoveField` migration on `main`, redeploy | With badge cutover | ☐ |
| H | **Verify the first real sync end to end**, before trusting any of the nightly work. `python manage.py verify_profile_sync <psn_username>` reconciles one profile's whole derived state against ground truth: the trophy counters against EarnedTrophy, the library totals against ProfileGame, that every held badge has a standing row, and that no contract is complete-but-unclaimable. Read-only and exits non-zero on drift, so it can gate the cutover. Run it on a scout account right after that account's first sync. **Nothing in the rebuild has met a real sync yet** -- every guarantee about the sync path is currently from static analysis and tests. | Launch, right after the first sync | ☐ |
| I | **Record the live catalogue size once**, so the nightly filter shape can be sanity-checked: `len(build_catalog(resolve_group_badges(None))['game_ids'])`. Not a blocker -- the caller declares its own regime and nothing is tuned against this number -- but it tells you whether the `--all` sweep is operating on hundreds of games or tens of thousands, which is worth knowing before reading its first runtime. | Launch (informational) | ☐ |
| G | **Add the `recompute_milestones` nightly cron** — the milestones page's daily freshness sweep. It's the ONLY refresh of the rarity denominator (`total_hunters`) + the earned_count drift-correction + the safety-net for the per-sync recompute. Whale-safe (streamed, bounded aggregates). Run WITHOUT `--reconcile-discord` (per-sync + on-link handle roles). Also do a one-time launch backfill (`python manage.py recompute_milestones`) after seeding so existing hunters get their earned tiers before the first cron. | **No Render entry needed any more** -- `recompute_milestones` is now step 8 of `nightly` (2026-08), so the daily sweep is covered by that single entry. The 05:30 slot existed to follow `recalc_profile_counters`, a dependency that turned out not to exist: no milestone metric reads any of the four counters that job writes. **Still required at launch:** the one-time backfill `python manage.py recompute_milestones` after seeding, so existing hunters have their earned tiers before the first nightly run. See [cron-jobs](../../guides/cron-jobs.md). | With milestones launch | ☐ |
| H | **Share-card fonts need `collectstatic`** — the plat card rebuild adds Bricolage Grotesque (3 weights) to `static/fonts/`, and the Playwright renderer reads fonts from **STATIC_ROOT**, not `static/`. `_build_font_faces()` *silently skips* any TTF it can't find, so a deploy that misses collectstatic doesn't error — every share card just renders in a fallback face that looks almost right. No command beyond the normal build step; this row exists because the failure mode is invisible. Verify after deploy: the card's game title should be Bricolage, not Inter. | Normal `collectstatic` on deploy | With the plat card rebuild | ☐ |
| I | **Backfill the game-detail stats denorms + set the web statement timeout** — branch `fix/anon-profile-render-cost` (off `main`) moves the game-detail community stats row onto denormed columns and adds `Game.total_earns_count` / `monthly_players_count` (migration `0274_game_community_stats_denorm`). Both land at **0**, so the header's "Total Earns" and "Monthly Players" read 0 until `recalc_earn_rates` fills them — run it immediately after migrate rather than waiting for the 03:00 UTC cron. Idempotent (recomputes from ground truth); use a low-traffic window (full pass over ProfileGame + EarnedTrophy). **Separately**, set `DB_STATEMENT_TIMEOUT_MS=15000` on the **web service only** in the Render dashboard — the default stays 60000 so the worker and one-off commands are unaffected, and a value above the gunicorn worker timeout re-creates the failure mode this branch fixed. **Also in that PR, no command needed but user-visible:** migration `0275` retires the Rarest Trophies showcase and deletes existing `ProfileShowcase` rows of that type (it ranked the profile's entire earned set on a joined column — the most expensive thing an anonymous visitor could trigger). Premium users who had it will find the slot empty and free to re-fill, so it is worth a line in release notes / Discord. | `python manage.py recalc_earn_rates --max-minutes 600`, then set the env var on web | Now (with the anon-render-cost PR deploy) | ☐ |
| J | **Backfill `Game.monthly_earners_count`** — migration `0285_game_monthly_earners_count` adds the column (+ its index) for the Browse Games **Trending** sort, which now ORDERS BY it instead of aggregating ProfileGame per game on every request. It lands at **0** for every game, so until a full `recalc_earn_rates` pass completes, Trending falls through to its secondary key and reads as "most popular" rather than "trending". That degradation is deliberate (the secondary key is `-played_count`, so the order stays sensible rather than arbitrary), but it IS wrong until backfilled — and the nightly run is budget-capped with a resume cursor, so it can take several nights to reach the whole catalogue on its own. Run it immediately after migrate. Idempotent. | `python manage.py recalc_earn_rates --max-minutes 600` | With the trending-denorm deploy | ☐ |
| K | **Reconcile series titles** — `UserTitle` under-records the new badge system two ways, and both understate a title's holder count, which is now the rarity numerator on `/titles/`. (1) `grant_series_title` only runs on the `award` branch, and `diff` only awards a badge that isn't already held — so a badge earned *before* its series had a title never gets one, and re-running `evaluate_badges` cannot fix it. (2) `UserTitle` is unique on `(profile, title)` without `source_type`, so a series reusing a legacy Badge's Title got the legacy row back from `get_or_create` and recorded nothing — the hunter holds and can equip a title that reads **"Be the first"**. Symptom on beta: a title whose easiest edition ~78% of the community holds graded Mythic at 0.7%. `grant_series_title` now adopts an existing row going forward; this backfills the history. Idempotent, set-based. Run `--dry-run` first: it reports badge-holders vs countable per title. | `python manage.py sync_series_titles --dry-run` then `python manage.py sync_series_titles` | With the rarity work | ☐ |
| L | **Migration `0340_remove_stage_tier_fields`** — drops `Stage.required_tiers` and `Stage.has_online_trophies`, dead since the tier engine was replaced (nothing reads them; the two `Badge` methods that did are deleted in the same branch). **No backfill, no command** — listed because a column DROP has a deploy-order hazard that an ADD does not. Django builds its SELECT list from the MODEL, so any instance still running the PRE-0340 code emits `SELECT ... stage.required_tiers ...` and raises `ProgrammingError` the moment the column is gone. Migrate runs before the new image is serving, so the exposed window is migrate → old-instance drain, and the blast radius is every surface that loads Stages: badge detail, the badge evaluation on sync, and `evaluate_badges`. The window is short (a DROP COLUMN in Postgres is a catalogue update, not a rewrite) and the safe direction is free — extra columns the model does not declare are harmless, so NEW code against the OLD schema is fine, only the reverse breaks. **Deploy in a low-traffic window**, or split it across two deploys (code first, migration second) if a few minutes of 500s on badge surfaces is not acceptable. Nothing to verify afterwards beyond the migrate step succeeding. | (auto, on `migrate`) | With the Stage dead-field branch | ☐ |
| M | **NOT AT THIS DEPLOY (owner, 2026-10-09): the `challenge_completed` notification template waits for the notifications rebuild.** The notification system is parked (`/notifications/` redirects home, nothing reads a row), so loading the template would only make `rewards._notify_completion` write rows nobody sees. Without it, each completion logs one warning (`challenge_completed template missing`) and the run finishes normally. The write stays in the code on purpose, so the rebuild inherits a working producer. Skipping `loaddata` also avoids its side effect: it reloads the whole `initial_templates.json` and overwrites any of the other nine templates edited by hand in the admin. | When the notifications rebuild lands: check `NotificationTemplate.objects.filter(Q(pk=10) \| Q(name='challenge_completed'))` is empty, then load the row (pk 10 in `notifications/fixtures/initial_templates.json`) | With the notifications rebuild | ☐ |
| N | **Check the four challenge title names are free, BEFORE the first completion lands** — `UserTitle` is unique on `(profile, title)` with **no** `source_type`, so if any of *A-Z Champion*, *A-Z Legend*, *Job Challenge Champion* or *Job Challenge Legend* already exists as a Title owned by another system, `Title.objects.get_or_create(name=...)` hands that row back and the challenge grant silently attaches a hunter to a title they did not earn. This is the same failure `badge_adapters.grant_series_title` carries the scar from (row K above is its backfill). The grant now logs an ERROR naming the collision rather than reporting success, so the damage is visible — but the cheap move is to check first: read-only, two seconds, and the answer decides whether a name has to change before anybody finishes a run. If a name IS taken, rename OURS (`rewards.TITLE_NAMES`) rather than touching the other system's row. **ANSWERED (owner, 2026-09-30): all four names are free in prod.** `rewards.TITLE_NAMES` ships as written. The row stays rather than being struck through, because the hazard applies to any title this system adds LATER — run the same check before adding a fifth name. | `Title.objects.filter(name__in=['A-Z Champion', 'A-Z Legend', 'Job Challenge Champion', 'Job Challenge Legend'])` in `manage.py shell` | Done for the current four | ☑ |
| O | **Migration `challenges/0003_the_unclaimed_xp_index`** — adds one PARTIAL index to `challenges_challengeslot` for the My Pursuit "XP" nav pill, whose question is "does this hunter have Job XP waiting to be claimed?" (completed square, `xp_redeemed_at IS NULL`). **No backfill, no command** — listed because an index build is a lock event and row 14 is the precedent for recording one rather than discovering it. Django does NOT emit `CONCURRENTLY`, so the build takes a SHARE lock and blocks writes to the table for its duration. That duration is nil here: `challenges_challengeslot` was created by `0001_initial` on this same branch, so it is EMPTY in prod on first deploy and the partial index carries only rows in flight thereafter. Ships as generated, no action. | (auto, on `migrate`) | With the Challenges rewards deploy | ☐ |
| P | **Migrations `challenges/0004`-`0009` (Plat Calendar)** -- `0004` creates `challenges_calendarday` (unique `(challenge, month, day)` plus three checks) and drops/re-adds `challenge_type_valid` to admit `calendar`; `0006` adds `calendarday_day_within_month`, which forbids 29 February by design (`calendar_fill._fold` folds it into the 28th). `0005`/`0007`/`0008`/`0009` are development churn that nets out to three columns: `calendar_plats_seen`, `plat_count` and `opening_seen_at`. Every table involved is created by `0001` in the same deploy, so they are EMPTY: no lock duration and no backfill. **No Calendar sweep is needed:** prod has no runs, a new run fills from history at creation, and the nightly picks up any run whose watermark is unset. | (auto, on `migrate`) | With the Challenges deploy | ☐ |
| Q | **Check the five Calendar title names are free, BEFORE deploy** -- the same hazard as row N, and sharper: a Calendar run fills at creation and grants its day-marker titles in that same request, so a veteran member's first Start claims up to five titles at once (all five for a hunter whose history fills every day). Read-only. If a name is taken, rename OURS (`rewards.CALENDAR_DAY_TITLES`), never the other system's row. | `Title.objects.filter(name__in=['Calendar Marker', 'Calendar Keeper', 'Calendar Chronicler', 'Calendar Champion', 'Calendar Legend'])` in `manage.py shell` -- must be empty | Before the Challenges deploy | ☐ |
| R | **`CHALLENGES_BETA_MEMBERS_ONLY` -- leave it unset at deploy.** It defaulted on for the beta; the public release flips the default to off, so the release is a deploy, not an env change. Setting it to exactly `True` brings the members-first gate back. The parse is `== 'True'`, so ANY other value (`true`, `1`, `yes`) also opens creation to everybody. Ending the beta also moves the Challenges intro from its `beta` version to `live`, which shows the intro once more to everyone who saw the beta one (intended). | Render env (no action at deploy) | With the Challenges deploy; again at the public release (still unset) | ☐ |
| S | **Confirm `trophies/0340` (row L) is already applied in prod** -- `0341` (row 14) depends on it, so if prod has not taken `0340` this deploy carries its column-drop hazard too. | `python manage.py showmigrations trophies \| tail -4` on prod | Before the Challenges deploy | ☐ |
| T | **Post-deploy smoke test** -- `nightly --dry-run` should list challenge detection between contracts and milestones, and `process_challenges --dry-run` should exit clean against the empty tables. | the two commands | After the Challenges deploy | ☐ |
| U | **Migration `trophies/0342_remove_stage_stage_icon`** -- drops `Stage.stage_icon`. The badge page now derives each stage's icon from its newest obtainable version at render time (`badge_detail_service._stage_icon_url`), and the two m2m signals that maintained the column are deleted. **No backfill, no command.** Same deploy-order hazard as row L: any instance still on the PRE-0342 code SELECTs `stage.stage_icon` and raises `ProgrammingError` once the column is gone, so badge detail, sync-time badge evaluation and `evaluate_badges` 500 for the migrate -> old-instance drain window. New code against the old schema is fine. **Deploy in a low-traffic window**, or split it (code first, migration in a later deploy). Hand-set icons are discarded by design. | (auto, on `migrate`) | With the derived-stage-icon branch | ☐ |
| V | **Re-home standalone expansions into their own families.** The family resolver no longer folds a Standalone Expansion (IGDB game_type 4) into its parent, but families linked before the change still do (Death of the Outsider in Dishonored 2's, Miles Morales in Marvel's Spider-Man's), so badge stages and franchise/company pages keep grouping them until this runs. Preview first, then apply. Idempotent, no migration. Run BEFORE generating any new franchise/series/developer badge stages. The command also re-points open join reviews, and **lists existing badge stages the move splits (an expansion staged with its parent): split those by hand** (it never edits stages). **Pre-check (before deploy):** an expansion concept still at an old parent-based concept id (`<parent id>-N`, from the original anchoring migration) is invisible to anchoring's family lookup after this change and would get a duplicate concept on its next anchor. In a prod shell, run `from trophies.models import IGDBMatch` then `[(m.igdb_name, m.concept.concept_id) for m in IGDBMatch.objects.filter(game_category=4, status__in=IGDBMatch.TRUSTED_STATUSES).select_related('concept').defer('raw_response') if m.concept.concept_id.split('-')[0].isdigit() and m.concept.concept_id.split('-')[0] != str(m.igdb_id)]` and expect `[]` (ids that do not start with a number, the PSN-style ones, are skipped: anchoring only looks up numeric ones; a legacy bare-number id would show up as a harmless false positive). It checks the expansions themselves, not a remaster of one filed at a parent-based id, which is rarer still. | `python manage.py relink_standalone_expansion_families --dry-run`, then without | Pre-check before deploy; relink after the standalone-expansion branch deploys | ☐ |
| W | **Migrations `trophies/0343_clean_company_slugs` + `0344_company_slug_unique`** -- 0343 rewrites only company slugs that are not URL-safe or are duplicated (clean ones keep their URL; among duplicates the oldest row keeps it, others get `-<igdb id>`), then 0344 makes `Company.slug` unique. Small table, quick. **Low hazard:** an instance still on the pre-0344 code that enriches a company whose raw IGDB slug clashes with an existing one hits an IntegrityError on that one enrichment during the migrate -> drain window (the next refresh retries it with the new code). No command. Optional preview in a prod shell: `from django.db.models import Count; from django.utils.text import slugify; from trophies.models import Company; Company.objects.values('slug').annotate(c=Count('id')).filter(c__gt=1).count(), sum(1 for s in Company.objects.values_list('slug', flat=True) if slugify(s) != s)` gives (duplicated slugs, slugs that will change). **If 0344 fails** on a duplicate (an old instance wrote one between the two migrations), re-running `migrate` will not re-run 0343: clean the rows in a shell with 0343's `planned_slugs`, then migrate again. | (auto, on `migrate`) | With the company follow-ups branch | ☐ |

> **`--prune` is deliberately not part of the above.** It deletes `badge_series` titles no held badge backs, which includes anything whose GroupBadge rows were dropped during re-authoring — that would silently strip earned titles. Run it only after eyeballing the orphan counts in a dry run.

---

## Post-deploy verification (milestone teardown)

| # | Task | When | Done |
|---|------|------|------|
| V0 | **Full cron review, once the deploy has settled** (owner request, 2026-09-02). The cutover only touches the entries it must; this is the pass that reconciles the WHOLE Render list against [cron-jobs.md](../../guides/cron-jobs.md) with the site actually running. Check three things per entry: (a) the command still exists (the rebuild deleted several), (b) it is not also a step of `nightly` (a standalone duplicate runs it a second time, concurrently, over every profile), (c) the schedule still makes sense against its stated dependencies -- several slots are load-bearing, e.g. `evaluate_contract_candidates` at 04:45 MUST follow `update_shovelware` at 04:00, because the shovelware override reads the flags that job writes. Also confirm anything paused for the window is either un-paused or deliberately left off. | A few days after deploy, once nothing is on fire | ☐ |


`0282` deleted ladder titles by `source_id`, which misses rows with a NULL or already-dangling `source_id`
(they'd linger as bogus "Special" titles — this actually happened on dev). `0283` cleans those up by title
name. To confirm, only the three genuine one-off awards should remain:

```sql
SELECT DISTINCT t.name FROM trophies_usertitle ut
JOIN trophies_title t ON t.id = ut.title_id
WHERE ut.source_type = 'milestone';
```

Expected: nothing outside `Patron of the Arts`, `Fastest Plat in the West`, `Case Hardened`.

---

## Completed

_(Move rows here as they're done, with the deploy date, so the runbook keeps its history.)_

## IA: Community retired -> Leaderboards hub (2026-08)

Every item here is deploy-side; the code change is complete and tested.

- [ ] **Resubmit the sitemap.** Every profile URL changed (`/community/profiles/<u>/` -> `/profiles/<u>/`),
      and profiles are the largest indexed set on the site. The sitemap already emits the new locations
      (it reverses by name), but Search Console should be re-pinged so the 301s are crawled promptly
      rather than at the crawler's leisure.
- [ ] **Watch 404s for a week**, specifically anything under `/community/`. Every known path redirects
      (hub, profiles x3, leaderboards x2, rate-my-games), but hand-built links in the wild -- Discord
      posts, PlatBot messages, old emails -- are the ones that surface here.
- [ ] **Check PlatBot** for hardcoded web URLs. It consumes `/api/v1/*` (unaffected), but any message
      template that links a hunter to their profile or to Rate My Games needs the new path. Redirects
      cover it either way; this is about avoiding a needless hop in a bot people use constantly.
- [ ] **Grep PlatBot for `/api/v1/notifications`** before the withdrawn notification routes reach prod.
      Nine of them now 404, and unlike the redirected pages an unrouted API path has no soft landing.
      Nothing in this repo suggests PlatBot polls them (the Discord side is push, via
      `discord_notifications.py` webhooks, and the documented consumption is `/api/community-stats/*`),
      but the Game Lists retirement proved its equivalent claim by grepping the bot's tree rather than
      reasoning about it -- and "notification" will be far noisier there than "lists" was, since
      discord.py uses the word itself. Grep for the PATH, not the word.
- [ ] **Cloudflare cache purge** for `/community/*` so cached 200s aren't served over the new 301s.
- [ ] **Confirm the origin guard covers the new profile paths in prod.** The guard is skipped when
      `DEBUG`/`IS_BETA`, so its behaviour is only real on prod: a direct-origin GET of
      `/profiles/<user>/` without a `CF-Ray` header must bounce to the public host.

## IA: Profiles renamed to Hunters, `/profiles/` -> `/hunters/` (2026-08)

The section's SECOND move this month (it came out from under `/community/` a few weeks earlier), and it
covers the largest indexed set on the site: browse + every profile detail + every trophy case. The code
change is complete and tested; everything here is deploy-side.

Redirect shape, so nobody re-derives it: every legacy route targets a `pattern_name`, which resolves at
REQUEST time. That is what re-aimed the `/community/profiles/*` wave at `/hunters/*` automatically, so
**both** old spellings reach the canonical in a single hop rather than chaining. Pinned by
`test_the_oldest_paths_reach_the_canonical_in_ONE_hop`.

- [ ] **Resubmit the sitemap.** Every profile URL changed again. The sitemap emits the new locations (it
      reverses by name), but Search Console should be re-pinged so the 301s are crawled promptly. This is
      the second resubmit in a month for the same URLs — expect the recrawl to take a while.
- [ ] **Watch 404s for a week**, specifically `/profiles/*`. Every known path redirects; hand-built links
      in the wild (Discord, PlatBot, old emails) are what surface here.
- [ ] **Check PlatBot** for hardcoded profile URLs. It consumes `/api/v1/*` (unaffected — the mobile API's
      own `/api/v1/mobile/profiles/...` routes are a separate namespace and did NOT move), but any message
      template linking a hunter to their profile wants the new path. Redirects cover it either way.
- [ ] **Cloudflare cache purge** for `/profiles/*` so cached 200s aren't served over the new 301s.
- [ ] **Confirm the origin guard covers `/hunters/<user>/` in prod.** The guard is skipped when
      `DEBUG`/`IS_BETA`, so its behaviour is only real on prod: a direct-origin GET of `/hunters/<user>/`
      without a `CF-Ray` header must bounce to the public host. The regex now carries all three spellings;
      losing the new one silently un-guards the most scraped page type on the site.
- [ ] **`collectstatic`** — `robots.txt` is a static file and now carries all three `Disallow` lines.

## Advertising removed: the site is ad-free (2026-08)

Code-side is complete: loader, CMP, both desktop rails, the mobile banner, `ad_unit.html` and all 19
in-content slots, the `ads` context processor, the three `ADSENSE_*` settings, the `.has-mobile-ad` CSS
variants, and the `ad_free` tier are gone, and ~20 Google ad origins plus `'wasm-unsafe-eval'` came out of
the CSP. Everything below is deploy-side or platform-side.

The one shape worth not re-deriving: there is **no kill switch**. Ads were removed rather than gated,
deliberately, because an env flag is exactly how this creeps back. Turning ads on again is a code change
and a PR, not a dashboard toggle. `tests/engine/test_ads_removed.py` will fail the build if the layer
returns.

- [ ] **Apply the `premium_tier` choices migration.** Generated by dropping `ad_free` from
      `PREMIUM_TIER_CHOICES`. It is a **no-op at the database level** (CharField `choices` is not a DB
      constraint) and touches zero rows — but it still has to be applied so the migration state matches
      the model, or the next `makemigrations` re-emits it.
- [ ] **Remove `ADSENSE_PUB_ID`, `ADSENSE_ENABLED` and `ADSENSE_TEST_MODE` from the Render environment.**
      Harmless if left (nothing reads them), but leaving them implies a switch that no longer exists.
- [ ] **Archive the AdSense ad units** (all 19 slots + the 2 rails + the mobile banner).
- [ ] **Do NOT close the AdSense account.** Leave it dormant. Re-approval is slow and there is no upside
      to burning it; the decision being reversed is unlikely, not impossible.
- [ ] **Archive the `ad_free` Stripe product/price** (`prod_ThtXPwe3AD46Au` / `price_1SkR4XR5jhcbjB325xchFZm5`)
      **and the PayPal plan** (`P-51097223GD3632526NGLBPBA`). Zero subscribers, so there is nobody to
      migrate — but an active plan can still be subscribed to from a stale link, and the webhook would then
      arrive naming a tier the code no longer knows.
- [ ] **Retire the Funding Choices GDPR message** in the AdSense dashboard. Optional, cosmetic: the CMP
      script no longer loads, so the message cannot render either way.
- [ ] **Verify no cookie consent prompt appears** on a fresh incognito load of prod. This is the
      user-visible half of the change and the easiest to assume rather than check. There is no Google
      Analytics, so the whole Consent Mode v2 + Funding Choices layer was ads-only and went with them.
- [ ] **Cloudflare cache purge (full).** Cached HTML still carries the ad markup, the rails and the CMP
      loader — including the narrower content column, so the width change will not appear until the purge.
- [ ] **Watch the CSP report/console for a week.** This deploy REMOVED origins, so the failure mode is the
      opposite of the usual one: something legitimate that quietly rode on an ad origin now gets blocked.
      One entry was kept on purpose and is pinned by tests (`images.igdb.com` on `img-src`;
      `fonts.gstatic.com` was kept then but has since been removed by the SEO Lane 3 font
      self-hosting, pinned by `test_csp_fonts_are_self_only`); another, `'wasm-unsafe-eval'`, is gone and would break any future
      WebAssembly dependency loudly.
- [ ] **Re-check `/privacy/` in prod.** It now states as fact that the site serves no advertising and sets
      no advertising cookies. That has to be true the moment it is published, which it is only after the
      deploy and the cache purge above.

---

## Leaderboards rebuild (steps 1-3, 2026-08)

Spec: [leaderboards-rebuild.md](leaderboards-rebuild.md). Migrations `0297`, `0298`, `0299`.

- [ ] **Run `evaluate_badges --all` AFTER migrating, and before anyone sees a board.** This is the real
      backfill and it is easy to miss because nothing errors without it. The migrations add
      `trophies_*`, `advanced_at` and `country_code` with defaults, so every existing standing starts at
      **a NULL advance date and no country**. Until a full evaluation rewrites them: the per-series board
      loses its tiebreak entirely, so each rung of chasers falls back to profile id, and every country
      slice returns nothing. The pages render perfectly throughout — they are simply wrong.
      (The `trophies_*` columns this used to also warn about were removed in 2026-08; the Trophies board
      reads `Profile`'s own counters, which no badge backfill touches.)
- [ ] **Run `recompute_job_xp --all`** for the same reason on `ProfileCareerStanding`: without it the
      Career XP board is empty rather than absent.
- [ ] **Sanity-check one known hunter on each board** after the backfills — a name you can verify by
      hand. The boards are correct-looking under every failure mode above, so "it rendered" proves
      nothing.
- [x] ~~**Confirm `update_leaderboards` still succeeds.**~~ **SUPERSEDED by cutover 5b: the command is
      DELETED.** Its Render entry must be removed, not verified -- left in place it fails with
      `Unknown command` every 6 hours and alerts. See the 5b section below.
- [x] ~~**Do NOT flush the `lb:*` Redis keys.**~~ **SUPERSEDED by cutover 5b: every named consumer
      (`frame_service`, `profile_card_service`, the dashboard modules) is deleted.** All `lb:*` keys are
      now garbage and safe to drop or leave to expire. See the 5b section below.

---

## Badge cutover 5a: the new engine goes live on sync (2026-08)

Spec: [badge-backend-rebuild.md](badge-backend-rebuild.md) §6 step 5a. No migration.

- [ ] **Run `evaluate_badges --all` BEFORE the first sync lands.** From now on sync evaluates only the
      series a hunter TOUCHED, so without a full pass first, a hunter's untouched series stay at whatever
      state they were in — badges they already qualify for will not appear until they happen to play
      something in that series again. The backfill is what makes the incremental path correct.
- [ ] **Expect Discord traffic on the first synced hunters.** They will be awarded every badge the new
      engine agrees with at once, and that is announced. Not a bug, but it will look like one if it is a
      surprise. `evaluate_badges --all` itself stays silent (`notify` defaults off), so the backfill will
      not fire webhooks — only the syncs after it.
- [ ] **Watch for `sync_complete group-badge evaluation failed` in the logs.** The call is wrapped so it
      can never fail a sync, which also means a broken evaluation is invisible except here.
- [ ] **Titles change hands, one way.** Once the new system grants a series title it OWNS it, and if the
      group badge later lapses the title goes — even where the hunter's legacy `UserBadge` still stands.
      Documented in `badge_adapters.grant_series_title` and covered by `test_badge_apply`; expected, but
      it is a real behaviour change for legacy holders.
- [ ] **On-site badge notifications are NOT ported** and will be absent from the inbox when the
      notifications rebuild ships. `emit_badge_earned` is the seam it should consume. Tracked in
      badge-backend-rebuild.md §6.
- [ ] **DELETE the `update_leaderboards` Render Cron entry.** It rebuilt the legacy Redis badge boards
      every 6 hours; every board it fed now reads indexed Postgres columns. Harmless if left, but it is a
      full-population pass four times a day writing sorted sets nothing reads.
- [ ] **ADD a nightly `evaluate_badges --all` Render Cron entry, 04:00 UTC.** Sync only evaluates the
      series a hunter touched, so this is what closes the gaps: badges authored after someone's last sync,
      curator edits to stages or platform groups, and any evaluation swallowed by the non-fatal wrapper in
      `_job_sync_complete`. Without it there is no drift correction for the badge subsystem at all.
      Documented in [cron-jobs.md](../../guides/cron-jobs.md).

---

## Leaderboards: the edition filter + the Progress rename (2026-08)

Spec: [leaderboards-rebuild.md](leaderboards-rebuild.md). Migration `0300`.

- [ ] **`evaluate_badges --all` again, AFTER migrating.** `ProfileEditionStanding` is created empty and
      `SeriesBadgeStanding.group_xp` defaults to `{}`, so until a full evaluation runs, **every edition
      board is empty and reads as "nobody is on Legacy HD yet"**. Same failure shape as the backfill
      above: the page is perfect, the answer is wrong. If the earlier `--all` has not run yet, one run
      covers both.
- [ ] **Check the picker actually offers both editions.** `active_editions()` requires BOTH `is_active` and
      at least one live group badge, so an edition missing from the dropdown means one of those is off.
      Both directions matter and only one is benign:
      - `is_active=True, is_live=False` (seeded, unlaunched) -> absent. Deliberate: it could only ever
        offer an empty board.
      - `is_active=False, is_live=True` (deactivated, badges still live) -> also absent, and this is the
        one that used to be a silent defect. The picker gated on `is_live` alone while the WRITE seam gates
        on `is_active`, so the edition stayed selectable while its rows stopped being maintained and were
        deleted on each re-sync: the board drained over days and finished at "Nobody is on Legacy HD yet",
        a sentence about a config flag presented as a fact about hunters.
- [ ] **Spot-check one hunter's edition figures against their all-editions row.** They will NOT sum, by
      design — a cross-gen game counts in both editions. What to verify is that each edition is
      *no larger than* the all-editions total.
- [ ] **`?tab=progress` must still land on Badge Trophies.** The board key changed and the old one is
      aliased; the links in the wild are bookmarks and Discord posts, which nobody will report as broken —
      they will just quietly land on the default board.
- [ ] **`badges_held` (migration `0301`) is covered by the same `evaluate_badges --all`.** It defaults to
      0, so until that runs the Badge Points board shows every hunter as holding **0 badges** beside a
      correct points total — a wrong number rather than a missing one, which is the harder kind to notice.
      If you are running the backfill for the edition standings anyway, this rides along with it.

## Badge cutover 5b: deletions (2026-08)

Migrations `0303` / `0304` (profile showcases, dashboard config) and `notifications.0017_drop_device_token`.

- [ ] **`notifications.0017_drop_device_token` drops a table with rows in it.** `DeviceToken` collected
      Expo/FCM push tokens from the mobile logout view. Nothing ever read them and the
      `PushNotificationService` its docstring named was never written, so the data has no consumer — but it
      is real user data being dropped, not an empty scaffold. Take the pre-migrate snapshot you would take
      for any destructive migration.
- [ ] **Delete the `update_leaderboards` cron entry in the Render dashboard.** Already removed from the
      docs; the schedule itself lives in Render and outlives the deploy. It will keep firing against a
      command that no longer exists.
- [ ] **Add the nightly `evaluate_badges --all` cron entry in Render.** This is the reconcile that keeps
      every badge figure honest, and it is the ONLY thing that keeps the sync-path evaluation from drifting.
      Without it the boards are as stale as the last manual run — the exact condition the cutover set out
      to fix.
- [ ] **15 mobile endpoints are gone (`/api/v1/auth/*`, `/api/v1/mobile/*`, `/api/v1/device-tokens/*`).**
      Verified unconsumed: PlatBot calls only the bot endpoints. If anything external was quietly polling
      them it will start seeing 404s, which is the intended outcome but worth knowing before it is reported
      as an outage. See [../../guides/mobile-app.md](../../guides/mobile-app.md).
- [ ] **DRF token auth was deliberately KEPT.** `rest_framework.authtoken` and `TokenAuthentication` read
      as mobile scaffolding, but `IsDiscordBot` authorises by matching the token key against `BOT_API_KEY`.
      If a later cleanup pass removes them "with the mobile stack", every bot endpoint rejects the bot.
      Pinned by `tests/engine/test_mobile_api_removed.py`.

## Badge cutover 5b.4 + 5b.5: the engine comes out (2026-08)

Migration `trophies.0305_group_badge_announcement`.

- [x] **`GroupBadgeAnnouncement` backfill: handled by migration 0305, no action needed.**

      The table records who has already been told about which badge, so a revoke -> re-earn cannot
      re-announce. `0305` seeds one marker per currently held badge in the same migration that creates the
      table, so hunters whose badges predate the column are covered from the first flux onward.

      **Correction to an earlier draft of this checklist:** it claimed the backfill prevented a first-sync
      announcement storm at deploy. That was wrong. `diff()` only emits an `award` when the hunter does
      not already hold the badge, and announcements fire only on awards, so held badges are silent either
      way. The deploy is quiet regardless; the backfill is about flux, not launch day.
- [ ] **Sync now announces badges** (`evaluate_for_sync` flipped to `notify=True`). This is intended --
      the legacy engine was the only reason it was silent -- but it is the first deploy where the new
      engine can post to Discord. Watch the webhook after the first few syncs.
- [ ] **`/staff/badge-create/` is gone.** Anyone authoring badges now does it through Django admin on
      `BadgeSeries` -> `GroupBadge` (plus `PlatformGroup`). Tell whoever authors badges before they go
      looking for the form.
- [ ] **`art_reveal` still FKs the legacy `Badge`**, so `BadgeAdmin` is deliberately retained. Do not
      "finish the cleanup" by deleting it -- `admin.E039` fails the entire admin site, not just
      art_reveal. Repointing art_reveal is a tracked follow-up.
- [ ] **Every `lb:*` Redis key is now garbage.** Nothing reads or writes them. They can be left to expire
      or dropped by hand; no action is required for correctness.

## Badge cutover: post-audit additions (2026-08)

Migration `trophies.0306_user_group_badge_created_at` (adds the award timestamp + backfills it).

- [ ] **Purge orphaned DRF auth tokens.** `MobileLoginView` minted a `Token` on every login and
      `MobileSignupView` was publicly reachable with `AllowAny`; both are deleted, and so is the logout
      endpoint that invalidated them. Surviving non-bot tokens are permanent, non-expiring credentials
      that still authenticate against ~60 session/token endpoints and bypass CSRF by design. They cannot
      reach bot endpoints (`IsDiscordBot` matches the key against `BOT_API_KEY`). Check
      `SELECT count(*) FROM authtoken_token` and delete every row whose key is not `BOT_API_KEY`.
      Probably zero -- no mobile client was ever built -- but the count is unknown and nothing else covers
      it.
- [ ] **Clear the `CORS_ALLOWED_ORIGINS` env var.** `django-cors-headers` existed only for the Expo dev
      server. Not currently permissive (`CORS_ALLOW_ALL_ORIGINS` and `CORS_ALLOW_CREDENTIALS` are both
      unset, and `CORS_URLS_REGEX` confines it to `^/api/v1/.*$`), but any origin still listed keeps
      cross-origin read access to public API responses for no reason. The app and middleware are staying;
      a mobile rebuild will want them.
- [ ] **Expect "Unique badges: +N" to show the whole catalogue for 7 days.** The ribbon's weekly delta
      counts `BadgeSeries.created_at`, and every series row is created by the cutover backfill. Cosmetic
      and self-correcting, but it will look like a bug and someone will report it.
- [ ] **The nightly `evaluate_badges --all` Render entry does not exist yet.** It is documented in
      cron-jobs.md but has to be created by hand. Without it, badge figures are only as fresh as whatever
      each hunter's own sync last touched, and a newly authored series reaches nobody who does not happen
      to play one of its games.

### Known-stale, tracked separately

- **The artwork fundraiser and art_reveal still write the legacy `Badge` table.** `donation_service`
  credits a donor via `Badge.funded_by` on donation completion, but the medallion renders
  `GroupBadge.effective_funded_by` (`funded_by_override or series.funded_by`) -- so **donor artwork credit
  currently lands where nothing displays it**. This is pre-existing (it broke silently when the new badge
  display went live, not in this cutover) and is a live payment-flow correctness issue. Repointing both
  apps onto `BadgeSeries` is what actually retires the tier model and lets `BadgeAdmin` go. Pinned by
  `KNOWN_LEGACY_WRITERS` in `tests/engine/test_legacy_badge_engine_removed.py`.

## Fundraiser + art_reveal repoint (2026-08)

Migrations `fundraiser.0006_claim_series_fk` and `art_reveal.0004_item_series_fk`.

- [ ] **RUN `python manage.py convert_series_to_groups --all` FIRST.** This is a hard prerequisite, not
      advice. Both migrations map their rows to a `BadgeSeries` by slug and **refuse to run** if any row
      cannot be mapped -- they raise with the offending slugs named rather than nulling the FK, because
      every `DonationBadgeClaim` row is a payment somebody made. A failed migration is recoverable; a
      detached donation record is not.
- [ ] **Snapshot `fundraiser_donationbadgeclaim` and `art_reveal_artrevealitem` before migrating.** Real
      donation records and commissioned artwork, and the old FK is dropped at the end.
- [ ] **Verify donor credit renders after the first completed claim.** The whole point: complete a claim
      in staff admin, then open that badge's detail page and confirm the donor is named ON THE MEDALLION.
      Before this change the credit was written to `Badge.funded_by`, which nothing displays -- so
      "the claim completed successfully" was never evidence that it worked.
- [ ] **`BadgeAdmin` is gone.** The legacy `Badge` / `UserBadge` tables now have NO writer anywhere, which
      is what makes the soak-then-decommission step meaningful. If you need to inspect them, use dbshell.
- [ ] **The claim API accepts `series_id` and still tolerates the old `badge_id` key**, so a browser
      holding the fundraiser page open across the deploy does not get a confusing 400 on a payment
      action. The tolerance can be dropped a release later.

## Staff badge-creation tool (2026-08)

- [ ] **`/staff/badge-create/` is back**, rebuilt for `BadgeSeries` + editions. Tell whoever authors
      badges: it creates the series and one `GroupBadge` per checked edition, hidden by default. Stages
      are still added in Django admin afterwards.
- [ ] No migration, no data change. Route name is unchanged (`badge_creation`), so old bookmarks work.

### Pre-flight for the repoint migrations (run BEFORE taking the window)

> **SUPERSEDED (2026-09-02): the interleave is no longer necessary.** The correction below was
> written when `convert_series_to_groups` was rebuild-only, so the command and the migrations
> needing its output would have arrived in the same deploy. **PR #68 put the command on `main`**
> precisely to break that circle, so the conversion can now run on prod BEFORE the rebuild ships.
>
> The sequence is now:
>
> 1. **Confirm prod is running a `main` that includes #68** (merged 2026-09-01). If not, deploy
>    `main` first -- it is a small, self-contained change and carries no rebuild migrations.
> 2. **Run the three queries below on prod.** All zero rows -> nothing to convert, deploy is clean.
> 3. **If any row comes back:** run `convert_series_to_groups --all` on prod NOW, hand-create
>    anything it skips via `/staff/badge-create/`, and re-run the queries until they are empty.
>    Do this on a normal day, not in the deploy window.
> 4. **Then the rebuild deploy is a plain deploy + migrate.** No held-back migrate, no shelling in
>    mid-window, no interleave.
>
> **`convert_series_to_groups --all --dry-run` answers step 3 in advance** and is already on prod
> (#68). It writes nothing and prints, per slug, whether it would create or reuse a BadgeSeries,
> which platform groups it spans, and -- the line that matters -- why it would SKIP one:
> `skip (no legacy Badge and no BadgeSeries)` or `skip (no games map to any platform group)`.
> Every skipped slug that the queries above also list is one you must hand-create at
> `/staff/badge-create/` before the deploy, because the migrations refuse to map it.
>
> **The old interleave, kept only as the fallback** if step 1-3 are skipped: deploy with `migrate`
> HELD BACK, convert from a shell on the new code, then `migrate`. If `migrate` runs automatically
> and trips, the failure is CLEAN -- `fundraiser.0006` builds its mapping and raises before
> writing, so earlier migrations stay applied and nothing is corrupted. Recover by shelling in,
> converting, and re-running `migrate`.
>
> Note also that the legacy `Badge` table is NOT dropped by the rebuild, and must not be: the
> `art_reveal.0004` mapping READS it (item -> legacy badge -> slug -> BadgeSeries).

Both migrations refuse to run against an unmappable row. Find out in advance rather than mid-deploy:

```sql
-- Claims whose series_slug has no BadgeSeries. Any row here blocks fundraiser.0006.
SELECT c.id, c.series_slug, c.series_name
FROM fundraiser_donationbadgeclaim c
LEFT JOIN trophies_badgeseries s ON s.series_slug = c.series_slug
WHERE s.id IS NULL;

-- Same for art_reveal.0004, which maps through the legacy badge's slug.
SELECT i.id, i.event_id, b.series_slug
FROM art_reveal_artrevealitem i
JOIN trophies_badge b ON b.id = i.badge_id
LEFT JOIN trophies_badgeseries s ON s.series_slug = b.series_slug
WHERE s.id IS NULL;

-- Two claims that would collide on one series (the OneToOne cannot hold both).
SELECT series_slug, count(*) FROM fundraiser_donationbadgeclaim
GROUP BY series_slug HAVING count(*) > 1;
```

- [ ] **`convert_series_to_groups --all` does NOT fix every case, despite what the migration error says.**
      It only sweeps `Badge.objects.filter(is_live=True)`, and it SKIPS any slug whose games match no
      active `PlatformGroup` -- printing a skip line and still exiting green. Two reachable cases it
      cannot resolve: a claim on a series later set `is_live=False` (the old claim path never checked
      liveness), and a series whose games map to no active platform group. For those, hand-create the
      `BadgeSeries` (the new `/staff/badge-create/` page does it in one form) and re-run migrate.
- [ ] **These migrations are IRREVERSIBLE on a non-empty table.** `RemoveField` destroys `badge_id`, so
      `migrate fundraiser 0005` fails with a NOT NULL violation and rolls back atomically. That is safe
      (no half-reverted schema, no data loss) but it means the rollback plan is restore-from-snapshot,
      not `migrate` backwards. Take the snapshot.
- [ ] **Brief window on a payment action.** `ADD COLUMN` takes ACCESS EXCLUSIVE on
      `fundraiser_donationbadgeclaim`. Milliseconds at this table size, but an in-flight `claim_badge`
      from an old worker can block and then fail after commit. Deploying outside a fundraiser push, or
      accepting a single possible 500, is the trade.
- [ ] **`fundraiser.0007` makes the claim FK PROTECT.** Deleting a `BadgeSeries` that has a claim now
      raises `ProtectedError` in the admin instead of silently deleting the payment record. If a series
      genuinely must go, delete or re-point its claim first, deliberately.

## Leaderboard performance (2026-08)

Migration `trophies.0307_partial_board_indexes`.

> `0308_board_entrants` was written, applied on dev, and then **deleted** when the three board
> directories were removed -- `BadgeSeries.entrants` / `Job.entrants` existed only so those pages could
> gate and sort across the whole catalogue before pagination, and nothing else read them. It never
> reached prod, so there is nothing to undo here and no drop migration to run. `Game.played_count` is a
> different, older column and is unaffected.

- [ ] **`0307` rebuilds two indexes on `Profile` CONCURRENTLY.** It makes them partial on the Trophies
      board's population (`is_linked AND total_trophies > 0`), which takes `trophy_rank` off a seq scan of
      a 48-column table on every authenticated page view. `atomic = False`, so it does NOT write-lock
      Profile -- but that also means it is NOT transactional: **if a `CONCURRENTLY` build fails partway,
      Postgres leaves an INVALID index behind that must be dropped by hand before re-running**:

      ```sql
      DROP INDEX CONCURRENTLY IF EXISTS profile_board_idx;
      DROP INDEX CONCURRENTLY IF EXISTS profile_board_cc_idx;
      ```

      Verify afterwards that both exist and are valid:

      ```sql
      SELECT indexrelid::regclass, indisvalid FROM pg_index
      WHERE indexrelid::regclass::text IN ('profile_board_idx','profile_board_cc_idx');
      ```

- [ ] **Replace the FIVE nightly Render entries with ONE `nightly` entry at 04:00 UTC.** Delete
      `evaluate_badges --all` (04:00), `detect_dlc_and_refresh` (04:30), `audit_badge_coverage` (05:00),
      `recompute_milestones` (05:30) and -- since 2026-09 -- `update_shovelware` (04:00); `nightly` runs
      all of them in dependency order. `update_shovelware` is the one most easily missed, because it
      SHARES the 04:00 slot with `nightly`: leaving it also reinstates the undefined-order race with
      `recompute_clean_standings` (step 2), which reads the flags it writes. Leaving the old entries in place is not
      harmless: they would run the same work a second time, concurrently with the orchestrator.
      (`recompute_standing` now takes a per-profile `select_for_update` lock, so a concurrent pair
      serializes instead of both INSERTing -- but serializing two full passes over ~300,000 profiles is
      not a thing to leave scheduled.)
- [ ] **`ProfileEditionStanding` rows are written only for editions a hunter HOLDS something in**, so a
      newly seeded edition has no rows until each hunter's next evaluation. Its board is genuinely empty
      on day one rather than broken; the first `nightly` after seeding fills it. Nothing to run -- noted
      because "the new edition's board is empty" reads like a bug for the first 24 hours.

### Board population now gates on `is_linked` (behaviour change, no migration)

Every board in `badge_leaderboards` filters `profile__is_linked=True`, which only the Trophies board did
before. **Badge Points, Career XP, the per-series boards, the per-job boards and the earners lists will
all lose rows on deploy** -- specifically the scraped, unverified profiles that `evaluate_badges --all`
has been writing standings for all along, scout accounts included. That is the intended correction, but
it means published ranks move, so it is worth saying so rather than letting hunters discover it.

Nothing to run. The gate is at READ, so verifying an account puts a hunter on the boards immediately with
no re-evaluation.

> **Game boards WERE exempt and no longer are** (2026-08, see below). This paragraph used to say they
> were "deliberately exempt (they record who played a game, not who competes)" and had their own
> `members_only` toggle. Both halves are now false, and the population change on those boards is the
> largest in this whole section -- read the game-board entry further down before deploying.

### `is_linked` is mirrored onto the standing stores (2026-08)

Migrations `trophies.0308_profile_mirrors_is_linked` and `trophies.0309_partial_board_indexes_on_standings`.

- [ ] **`0308` backfills in the migration, and it is not optional.** The column defaults to False and
      `badge_leaderboards._linked()` reads it directly, so between the AddField and the backfill EVERY
      BOARD ON THE SITE IS EMPTY. Set-based `UPDATE ... FROM`, one statement per table. No action needed;
      recorded so it is not mistaken for something to run afterwards.
- [ ] **`0308` also repairs a pre-existing `country_code` bug on `ProfileJobXP`.** Rows were created with
      `country_code = ''` at both creation sites, and the propagation signal fires only on CHANGE -- so a
      hunter whose country never moved after their first XP grant has been invisible to the
      country-sliced job board since that column landed. The write sites now stamp it; the migration
      repairs the existing rows. **Expect the country-sliced job board to gain hunters on deploy.**
- [ ] **`0309` rebuilds six indexes CONCURRENTLY** (`atomic = False`). Same failure mode as `0307`: a
      build that fails partway leaves an INVALID index that must be dropped by hand before re-running.
      The migration's docstring carries the exact `DROP INDEX CONCURRENTLY` and validity-check SQL.
- [ ] **Run the migrations in order and do NOT skip 0308.** 0309's partial indexes have `is_linked=True`
      in their condition, so building them against an unbackfilled column produces six empty indexes.

### Board containers + per-entity indexes (2026-08)

Migration `trophies.0311_partial_indexes_for_scrolled_boards`.

- [ ] **`0311` rebuilds six indexes CONCURRENTLY and DROPS two** (`atomic = False`). Same failure mode as
      0307/0309/0310: a build that fails partway leaves an INVALID index to drop by hand. The migration's
      docstring carries the exact SQL and the validity check.
- [ ] **The two dropped indexes are not replaced.** `sbs_series_xp_idx` / `sbs_series_cc_xp_idx` served
      `series_xp_rows`, deleted in the 2026-08 audit for having no caller; they were pure write cost on a
      table every badge evaluation writes. Expect badge evaluation to get slightly cheaper.
- [ ] **Nothing to run afterwards.** Index-only change; no backfill, no data movement.
- [ ] **Badge detail and job detail now load their board on TAB ACTIVATION**, not with the page. If board
      traffic looks like it dropped after deploy, that is the change: previously every reader who scrolled
      badge detail to the bottom fetched the board whether or not they wanted it.


### The four boards converge, and two populations change (2026-08)

Migration `trophies.0312_series_board_ranks_on_points`. Spec:
[leaderboards-rebuild.md](leaderboards-rebuild.md) §8, steps 9-12.

**Two of these move published ranks and one of them empties most of a board. Read before deploying.**

- [ ] **GAME BOARDS ARE NOW `is_linked`-GATED.** This is the biggest user-visible change in the section.
      They ranked EVERY scraped PSN profile; they now rank verified hunters only, the same rule the other
      five boards apply. Roughly 300,000 profiles become roughly 50,000 -- so every game board on the
      site gets dramatically shorter, and a hunter who was #40 among owners may now be #6 among members.
      **Nothing to run** (the gate is at READ), but it is worth announcing rather than letting people
      discover it. The paragraph above about game boards being exempt is superseded by this one.
- [ ] **The per-series badge board ranks on POINTS, not progress.** It ordered on `progress_bp` -- the
      furthest-along EDITION's fraction -- so its default "All editions" view ranked people by their best
      single edition and ignored the rest. `xp` is already summed across editions before it reaches the
      standing, so **no data changes and nothing needs recomputing**; the ORDER changes, which means
      published per-series ranks move.
- [ ] **`0312` rebuilds two indexes CONCURRENTLY** (`atomic = False`), repointing them from
      `-progress_bp` to `-xp`. Same failure mode as 0307/0309/0310/0311: a build that fails partway
      leaves an INVALID index behind that must be dropped by hand before re-running. The migration's
      docstring carries the exact `DROP INDEX CONCURRENTLY` statements and the verification query.
- [ ] **No data migration is needed for any of the above.** `xp` has always been populated; only the
      ordering reads a different column.

**Dropped query params.** `?invert=` and `?registered=` on the game leaderboard endpoint are gone and are
now silently ignored rather than redirected -- they only ever existed inside controls that no longer
ship, so nothing in the wild carries them. Recorded so an old bookmark producing an unfiltered board is
not mistaken for a bug.

**New, no action:** a per-EDITION badge board (`?edition=` on badge detail's Ranks tab), a country filter
on the game and job boards, a hunter search on all four, and a sticky minibar on `/leaderboards/`. All
read-side; nothing to run.

> ~~**KNOWN LIMITATION, shipped deliberately.** The per-edition board tiebreaks on `advanced_at`, which
> is SERIES-wide.~~ **FIXED before deploy** -- see the next section. Left here because the reasoning that
> made it acceptable ("only the ORDER WITHIN a points tie on a filtered board") is exactly the reasoning
> that would have shipped it, and the fix turned out to be one table and no new engine work.

### The per-edition badge board gets a store (2026-08)

Migration `trophies.0313_series_edition_standing`. Spec:
[leaderboards-rebuild.md](leaderboards-rebuild.md) §8, step 12.

**Deploys with the section above. Nothing new to run** -- the `evaluate_badges --all` this checklist
already requires in four places covers it.

- [ ] **`0313` creates `SeriesEditionStanding`** -- one row per (profile, series, STARTED edition),
      carrying that edition's points and its own `advanced_at`. Plain `CreateModel`, indexes inline, no
      `CONCURRENTLY` needed: the table is new and empty, so unlike 0307 / 0309 / 0310 / 0311 there is
      nothing live to lock. Fast, and it takes no data with it.
- [ ] **The `evaluate_badges --all` above fills it.** Same shape as the `ProfileEditionStanding` entry
      further up: created empty, so until a full evaluation runs **every per-edition badge board reads as
      "nobody is chasing this edition"** -- the page is perfect and the answer is wrong. One `--all` run
      covers this, `group_progress`, `group_xp`, `badges_held` and `ProfileEditionStanding` together.
      There is deliberately NO bespoke backfill command: one was written and deleted, because the only
      `advanced_at` it could derive is `SeriesBadgeStanding`'s series-wide value -- which is the exact
      tiebreak this table exists to remove, on a board that has never shipped and so has no published
      ranks to preserve. Seeding it would have meant a deploy that looks finished and silently is not.
- [ ] **Nightly cost goes up slightly.** `evaluate_badges --all` now writes one extra row per started
      edition per engaged series. No extra evaluation (the loop already held each edition's result), two
      queries per profile however many series they are engaged with, and storing only STARTED editions
      keeps it roughly half of what `group_progress` carries. Worth a glance at the nightly's runtime the
      first morning after, not worth pre-emptive action.

### The three board directories are gone (no deploy step)

`/leaderboards/{games,badges,jobs}/` were removed without redirects -- they never left a dev machine, and
nothing linked to them but the hub rail, which existed because they did. The Leaderboards hub is back to
`items=()`, so it is one destination reached from the navbar, like Support. `/leaderboards/badges/` keeps
its pre-directory 301 to the landing, because the per-series redirect below it is still live and that
path is its parent.

### Still on wall-clock ordering (not part of this change)

`populate_title_ids` (02:00), `recalc_earn_rates` (03:00), `recalc_profile_counters` (03:30) and
`recompute_tag_covers` (03:45) remain separate entries whose ordering is implied by their times.

**UPDATED 2026-09:** `update_shovelware` (04:00) has LEFT this list -- it is `nightly` step 1, and
`recompute_clean_standings` (step 2) reads the flags it writes. It was folded in precisely because
wall-clock ordering could not express that: both sat at 04:00, so the order between them was undefined.
It leads the chain so its start time is unchanged, which `evaluate_contract_candidates` (04:45) still
depends on. **Folding them in is a tracked follow-up** (see the FOLLOW-UP block in
[cron-jobs.md](../../guides/cron-jobs.md)); it was left out here to keep the change to one subsystem.

**UPDATED 2026-08:** `recompute_milestones` is no longer in this list -- it is step 8 of `nightly`. Its
documented dependency on `recalc_profile_counters` turned out not to exist in either direction (no
milestone metric reads any of the four counters that job writes), so there was nothing holding it at
05:30. `process_contracts --all --incremental` joined at the same time, and now runs immediately before
`process_challenges`.

---

## Storefront moved to `/support/` (2026-08-19)

No migration, no data change. Two things to be aware of on the deploy that ships this, both because
it is a **live payment page** rather than a display surface.

### Watch the first real checkout, both providers

`/users/subscribe/` no longer serves the form -- it 302s to `/support/`, which now owns both the form
and its POST handler. That move was mandatory: the form carries no `action` and self-POSTs, so leaving
the handler behind would have downgraded every checkout to a GET with the body dropped. It is covered
by tests (`tests/engine/test_support_storefront.py`) but those mock the provider, so **the first live
Stripe and PayPal checkout after deploy are worth watching**. There had been no automated coverage of
this path at all before this change, so there is no historical signal to compare against.

`/users/subscribe/success/` deliberately did **not** move: it is baked into the `success_url` /
`return_url` of every checkout ever created, including subscriptions bought months ago that may still
redirect through it.

The redirect is **302 on purpose**. Do not "tidy" it into a 301 -- a permanent redirect on a payment
URL is cached by the browser and cannot be withdrawn if the assumption behind it turns out wrong.

### Nothing else to run

The `support:stats` cache key (5 min TTL; supporter counts, monthly total, the wall) populates on first request. (An earlier draft of this note named `support:proof`, a key that never shipped — wrong cache keys in a runbook get flushed at 3am.)
Perk copy is a Python constant, so it ships with the code.

### The ladder is ARMED in test mode; live ids are the last remaining step (2026-08-21)

`SUPPORT_TIERS_ARE_PLACEHOLDERS` is now **False**: the 24 test/sandbox SKUs exist (bootstrapped
2026-08-21), their ids live in `STRIPE_LADDER_PRICES['test']` / `PAYPAL_LADDER_PLANS['sandbox']`,
and the full purchase loop passed e2e on beta (both providers, both cycles, cancellation webhook).

**The only thing still empty is the LIVE half of both maps**, and that is deliberate (the fan-out
hazard below) and test-pinned by `test_live_ids_stay_empty_until_cutover` -- a test whose FAILING
on cutover day is the intended signal to update it. Until the live paste lands, prod renders the
"memberships briefly unavailable" state: the runtime guard filters the ladder to the levels that
actually have live prices, which is currently none. No dead buttons, ever
(`test_placeholders_can_never_reach_live_stripe`).

Existing subscribers need NO migration: legacy tiers stay renewable through the untouched webhook
paths and are simply no longer purchasable. On the Credits wall they wear the price-nearest ladder
level via `LEGACY_TIER_LEVEL_MAP` (premium tiers -> Backer; legacy Supporter, $20/mo -> Sponsor)
-- presentation only, nothing reads that map for billing or roles, no deploy action attached.

### The revenue-off window (re-scoped 2026-08-21) — now just the cutover gap

The window has shrunk to exactly this: **from the cutover deploy until the live-ids deploy (steps
1-5 below), no NEW membership is purchasable from the UI.** Existing subscriptions renew fine
throughout (webhooks untouched); `/support/` shows the "memberships briefly unavailable" box;
`/users/subscribe/` 302s there. Deliberate and test-pinned. Shortening it means running the
cutover sequence promptly in one sitting -- it is five steps and none of them are long.

### Cutover-day sequence for the ladder (do these IN ORDER, same day)

1. **Deploy `rebuild` to prod** (migrations 0314 + users/0021 ride along; both are safe-any-order
   DB no-ops/additive). Prod is now ladder-aware: it can RECOGNISE ladder product ids, which is
   what makes step 2 safe.
2. **Prod shell**: `python manage.py bootstrap_support_skus --live-ok` (both providers; prod env
   already has live keys for both, nothing new to configure). Creates the 24 live objects and
   syncs the 12 Stripe prices into prod's djstripe -- the sync is what keeps checkout from 500ing
   in step 5. Idempotent; re-run on any partial failure.
3. **Paste all THREE printed blocks** -- `STRIPE_LADDER_PRICES['live']`,
   `PAYPAL_LADDER_PLANS['live']`, and the `STRIPE_PRODUCTS['live']` merge block (the products
   paste is what lets webhook tier recovery resolve a ladder purchase; missing it deactivates the
   buyer) -- into `users/constants.py`, and **update `test_live_ids_stay_empty_until_cutover`** --
   it now fails by design; flip it to assert the live ids are PRESENT. Commit together.
4. **Deploy again.** Buy buttons go live.
5. **Watch the first real checkout on each provider** (the storefront POST handler had zero live
   traffic history before this page). Then verify: supporter mark + Discord role on the buyer,
   an open `SubscriptionPeriod`, the support band ticking, webhook deliveries showing 200s in
   both provider dashboards.

**Post-cutover verifications (same day):**
- The weekly audit cron pair survived the service changes (see the cron note below).
- A legacy subscriber's page still shows premium, and the Credits wall shows them wearing their
  mapped level.
- No new webhook events or endpoints are needed on either provider -- everything the ladder emits
  is already subscribed for the legacy tiers.

At go-live, the checkout markup is already real -- a `<form method="post">` with CSRF wrapping the
tier radios and both provider buttons, pinned by `test_the_checkout_is_a_real_form` (an audit found
the buttons had shipped formless, which would have made them inert exactly at go-live).

### Migration 0314: supporter wall consent (2026-08-20)

`Profile.show_on_supporter_wall`, a boolean defaulting **True**.

The default is the decision, not an accident. It **auto-opts-in everyone already supporting** when
the wall shipped, because they never saw a checkout step to be asked at. New supporters are asked
explicitly during checkout (lane 2), and anyone can switch it off from `/users/subscription-management/`.

It is inert for non-supporters: the wall query filters on an active premium tier first, so a `True`
on a profile with no tier means nothing. Pinned by `test_a_non_supporter_is_never_on_the_wall`, which
exists because if that tier filter were ever dropped, the default would put the entire user base on a
public page.

No backfill needed; the column default does the work. Safe to run on a live DB (one nullable-free
boolean with a default, no table rewrite on Postgres 11+).

### The supporter-ladder lane (2026-08-20) — migration users/0021

One migration: the ladder slugs join `premium_tier`'s choices (a DB no-op on Postgres). Safe on a
live DB in any order relative to the code deploy.

(Gifting and comps were built in this lane and then deliberately cut — a giftable supporter mark
dilutes what every paying supporter's mark means, and contest rewards belong in the earned register:
badges, not bought flair. The `PremiumGrant` machinery lives in git history at `b71fec59`/`f65438a9`
if a real case ever materialises.)

**⚠ SKU bootstrap remains gated by the prod-safety rule recorded in the payments plan: test-mode
anytime, LIVE only at rebuild cutover** — prod's `main` build deactivates subscribers whose product
id it does not recognise, and webhooks fan out to every registered endpoint. `bootstrap_support_skus`
refuses live mode without `--live-ok` for exactly this reason.

> **Superseded 2026-12-13.** Do not recreate this cron. `--fix` is gone and the report asks Stripe itself.
> See [cron-jobs.md](../../guides/cron-jobs.md).

**Cron: the weekly subscription-audit pair must exist after cutover.** Created on prod 2026-08-21
(PR #58): `djstripe_sync_models Subscription` then `audit_subscription_status --fix`, in that order
(the audit reads only djstripe's local mirror; a stale mirror is how a paying subscriber reads as
`[NO SUB]`). Render crons live in the dashboard, not config, so at rebuild cutover VERIFY the entry
survived the service changes and recreate it if it did not. Row + rationale:
[cron-jobs.md](../../guides/cron-jobs.md).

> ✅ **STRIPE GRACE PERIODS WERE BROKEN IN PRODUCTION; FIXED 2026-09-06** on branch
> `feat/payments/legacy-tier-migration` (folded in rather than split out because the second half of
> the fix was un-masked by the first). Kept here because the deploy is what makes it true on prod,
> and because the shape of it is worth not re-learning.
>
> Stripe moved `current_period_end` off the subscription and onto its ITEMS (the 2025-03-31 "basil"
> API version). `stripe==14.1.0` was pinned 2025-12-26, defaulting to `2025-12-15.clover`; the
> grace-period code was written 2026-01-14, three weeks later, against a top-level key production
> payloads no longer carry. Verified on a live row: top-level `current_period_end` is `None`,
> `items.data[0].current_period_end` holds the real value.
>
> It failed silently and it failed CLOSED, which is why nobody saw it. TWO of the five readers
> revoked premium from members who had paid for time they had not used; the other three only misled:
>
> | Site | Effect before the fix |
> |---|---|
> | `update_user_subscription` | A member cancelling with paid time left lost premium immediately instead of at period end. |
> | `audit_subscription_status` (**weekly `--fix` cron**) | Same miss, so the sweep revoked grace members' premium early, every week. |
> | `membership_status` | Never returned `grace`, so a paying member was told they had no membership. |
> | `users/views.py` next-billing | No date shown. |
>
> All five readers (including the one that survived only because `cancel_at` happened to be set) now
> go through `SubscriptionService.subscription_period_end`, which reads item-first with the
> top-level as fallback, so rows written at either API version resolve.
>
> **Two Django 5 landmines came with it.** `django.utils.timezone.utc` was removed in Django 5.0,
> and `AttributeError` sits outside the `except` clauses that surround these calls:
> - `audit_subscription_status:248` was UNREACHABLE while `period_end_ts` was always `None`. Fixing
>   the key is what made it run, so the key fix alone would have turned a silent wrong answer into a
>   crashing weekly cron. The two had to ship together.
> - `_send_payment_succeeded_email` raised on every renewal, so the webhook logged it and returned
>   200 while **renewal receipts silently stopped sending**. Members were charged with no receipt.
>   The existing template tests could not catch it: they pass `next_billing_date` in ready-made.
>
> `tests/engine/test_subscription_period_end.py` pins all of it against clover-shaped payloads.
> A repo-wide sweep found no remaining `django.utils.timezone.utc` uses.
>
> **Still worth its own branch:** pin `STRIPE_API_VERSION` in settings so the wire shape stops moving
> underneath us. dj-stripe 2.10.3 carries the same stale assumption in its own
> `Subscription.current_period_end` property (and `is_period_current()` would raise comparing `None`
> to a datetime); we never call those, but that is why the fix could not simply delegate to it.

### Marks & Roles (2026-08-22) — migrations users/0022, users/0023, trophies/0315

Additive fields (`CustomUser.role`, `Profile.display_mark`) plus a data backfill: every
`is_staff` user becomes role `admin`, and every profile's worn mark is computed once. Safe on a
live DB. **After deploy: demote the moderators by hand in the Django admin** (they were all
backfilled as admin, the pre-split meaning); each demotion syncs `is_staff` off and flips their
mark to the green shield automatically. The supporter marks appear site-wide in the same deploy
-- the intended splash.

### Email parking + settings rebuild (2026-08-22)

Non-vital emails are OFF pending the email-system rebuild: only auth (verification, password
reset, welcome), billing/subscription lifecycle, fundraiser (receipt, claim, artwork), and the
membership welcome still send. At deploy:

- **Suspend the Render cron for `send_weekly_digest`** (Monday 08:00 UTC). The command now
  fails safe behind `WEEKLY_DIGEST_SEND_ENABLED` (default False), same pattern as the recap
  sender, but a paused cron beats a weekly no-op log. Do NOT delete the job definition; the
  email rebuild will want the slot back.
- `send_monthly_recap_emails` was already paused (2026-08); no change.
- `/users/email-preferences/` now 302s to Settings (tokened links in old email footers land
  there); no action needed, listed so nobody hunts for the missing page.

### Account deletion webhook follow-up (2026-08-22) -- SUPERSEDED, see the self-heal entry below

Deletion's cancel-first guard blocks every site-visible payment state (membership_status,
has_active_subscription, a PayPal id with no scheduled end, any non-terminal Stripe sub in the
djstripe mirror). The residual race it cannot see: a checkout approved seconds before deletion
whose activation webhook has not landed (both processors write our identifiers only from the
webhook). The complete fix is a payments-lane follow-up for the email/notifications rebuild
era: when an activation webhook resolves to no user (CustomUser.DoesNotExist), CANCEL the
subscription at the processor instead of only logging. Until then the orphan keeps billing
with no site-side cancel path; the webhook handlers already no-op safely (test-pinned).

### Subscription-audit report email + webhook self-heal (2026-08-22) -- CLOSES the deletion race

The "account deletion webhook follow-up" above is now BUILT, plus the weekly report email:

- **Set `AUDIT_REPORT_EMAIL` on the CRON SERVICE's environment** (his address) -- on Render a
  cron job is its own service, so the web service's env does not reach it; use the cron's env
  or a shared env group. **Set `PAYMENT_SELF_HEAL_ENABLED=True` there AND on the web service**
  (the webhooks run on web) -- it is default-off so staging clones can never cancel real subs. The weekly audit cron
  then mails its full run report after every run, topline counts in the subject -- no more
  remembering to check the logs. Empty/unset = no email (dev default).
- The audit also sweeps for ORPHANED subscriptions (live Stripe sub, no user row, no djstripe
  subscriber) and lists them loudly; report-only, cancel by hand in the dashboard.
- The activation webhooks now SELF-HEAL the deletion race: a Stripe subscription event for a
  customer with no user AND no djstripe subscriber (the subscriber check protects the
  duplicate-customer [MISMATCH] case from wrongful cancellation) cancels the sub at Stripe;
  a PayPal ACTIVATED whose valid custom_id resolves to no user cancels at PayPal. Both log
  loudly as SELF-HEAL; the audit sweep backstops any failure.

### Migration trophies/0316: badge set numbers dropped (2026-08-23)

Two RemoveFields plus a help_text-only AlterField (no DDL), safe on a live DB. Note for the rollback-audit ledger: this also drops the
LEGACY Badge.set_number column, which held real assigned numbers from the pre-cutover system --
the numbering concept is abandoned (his call), so a rollback would come back without them.

## Anon landing rebuild (2026-08-23)
- [ ] Set `LANDING_SHOWCASE_PSN` on the CRON service env (the only reader: `refresh_homepage_hourly` renders the card + ratings into the shared cache; the web server only reads the cache and needs nothing). The hunter whose real Profile Card fronts the landing; unset = the fixture card renders with its "sample" caption.
- [ ] Confirm `refresh_homepage_hourly` cron logs "Landing showcase card cached" after the first run.

## SEO Lane 0 (2026-08-23)
- [ ] **Jeffrey: set up Google Search Console** (first time; every SEO lane's success is measured
      there). Step by step:
      1. Go to search.google.com/search-console and sign in with the Google account that should
         own the property (this is hard to change later; use the real project account).
      2. Choose **Domain** property (NOT "URL prefix") and enter `platpursuit.com`. Domain
         covers www/non-www and http/https in one property.
      3. GSC shows a TXT record (looks like `google-site-verification=...`). Add it in
         **Cloudflare -> DNS -> Records**: type TXT, name `@`, content = the string GSC gave
         you. Proxy status doesn't apply to TXT; just save.
      4. Back in GSC hit **Verify**. DNS can take a few minutes to propagate; if it fails,
         wait five minutes and retry rather than re-adding the record.
      5. Once verified: **Sitemaps** (left rail) -> enter `sitemap.xml` -> Submit. Status
         should read Success within a day; the sections (static/games/profiles/badges) appear
         under it.
      6. Add a **monthly look** to the routine: Pages (indexed vs not, and WHY not),
         Performance (impressions/clicks trend), and after any deploy the items in the
         "SEO closing audit -- post-cutover verification" section below.
      Doing steps 1-5 BEFORE the cutover is fine and useful: it starts collecting baseline
      data on the old site, so the cutover's effect is visible as a step change.
- [ ] SEO Lane 0 ships WITH the cutover (his call 2026-08-23: no early cherry-pick). Known cost accepted: prod's robots.txt keeps blocking canonical game/badge/jobs pages until then, so expect index recovery to START at cutover, not before. After cutover, verify in GSC that /games/<np>/ pages report Allowed under the robots tester.
- [ ] `collectstatic` after the robots.txt change (WhiteNoise serves staticfiles/).
- [ ] After cutover: resubmit /sitemap.xml in GSC (the badge section changes model; roadmaps section is withdrawn).


## SEO Lane 3 (2026-08-23)
- [x] DONE 2026-08-24: the four quantized badge backdrops were compared against their originals
  (real render size + 3x zoom on the gradients) and approved by Jeffrey. 1.47 MB -> 172 KB stands;
  no banding visible, and the badge artwork sits over them anyway. Originals remain in git history
  before a6123873 if that judgement ever changes.
- [ ] Post-cutover: re-baseline Lighthouse against PROD (the table in docs/design/seo-strategy.md is
  dev-lab only) and note the numbers next to it. Fonts now self-host, so also confirm the woff2s serve
  with long-cache headers from WhiteNoise (immutable far-future, same as other static).

## SEO closing audit (2026-08-24) -- post-cutover verification

The four lanes + closing fixes are all on `rebuild`. After the cutover deploy:

- [ ] **GSC robots tester on the fragment shapes, not just `/games/<np>/`.** Paste
      `/badge-ranks/x/`, `/leaderboards/rows/`, `/group-badge-peek/1/`,
      `/group-badge-progress-peek/someone/1/`, `/jobs/x/ranks/`,
      `/career/contracts/x/preview/`, and `/games/NPWR00001_00/leaderboard/` -- every one must
      report Blocked. (The last three joined robots.txt in the closing audit.)
- [ ] **Sitemap fetch status per section, not just the index.** In GSC open each section
      (static, games, profiles, badges) and record Discovered vs Indexed + fetch status. A
      section whose <lastmod> vanished or whose URLs 301 fails silently at the index level.
- [ ] **Spot-check 10 sitemap URLs by hand**: five games, five profiles, straight from the live
      XML: `curl -sI <url>` must return 200, not 301/302. (Pinned in CI by
      test_seo_closing.py for the static section; this is the live-data double-check.)
- [ ] **Rich Results test on a game detail URL with 3+ community ratings** (an unrated game
      proves nothing: AggregateRating only emits from real data). VideoGame + AggregateRating +
      BreadcrumbList must validate, and the ratingValue must equal the number shown on the page.
- [ ] **Rich Results test on one profile URL and `/games/`** (ProfilePage, ItemList).
- [ ] **Cache headers, with the expected values written down**:
      `curl -sI https://platpursuit.com/static/css/output.<hash>.css | grep -i cache-control`
      must read `max-age=315360000, immutable` (or similar far-future) -- the manifest storage
      switch is what earns this; the UNhashed twin (`/static/css/output.css`) correctly stays
      short-cache. Same check on a hashed woff2.
- [ ] **Cloudflare: purge `/static/*` after every deploy that changes assets.** Hashed names
      make stale-CSS impossible for hashed references, but the unhashed originals (robots.txt,
      literal /static/ paths in JS, DB-stored badge layer paths) reuse their URLs across
      deploys and CAN be served stale from the edge.
- [ ] **CrUX / Core Web Vitals read at 28 days, not on cutover day** (CrUX is a trailing
      28-day window; a cutover-day look reports the old site). Record LCP/CLS/INP for `/`,
      `/games/` (the 0.465 -> 0 CLS fix), and one game detail page.
- [ ] **Watch 404s + redirect hops under `/profiles/*/trophy-case/` for a week** -- the
      closing audit collapsed this two-hop chain; fold into the existing 404-watch line.

## PlatPursuit 1.0 launch welcome (2026-08)

Everything in this lane ships DORMANT and wakes on environment variables, so it can ride to
prod with the cutover and be switched on deliberately. ONE exception, below.

- [ ] **The one change that is NOT dormant: the rebuilt welcome email is live the moment this
      deploys.** It sends on every PSN link with no flag (`verification_service.py`), and it is
      the first `base_email_v2` child to meet a real inbox. Before cutover, send yourself
      `python manage.py test_email_system <you@example.com> --free-welcome-preview` from a
      service with real mail credentials and read it in Gmail AND Outlook.
- [ ] Apply the `core` migration `0023_alter_emaillog_email_type` (choices-only, no DDL; listed
      so it is not mistaken for a schema change).
- [ ] **Preview BEFORE arming.** `/?preview=launch-welcome` (staff/moderators) works while
      `PP_LAUNCH_DATE` is unset, so verify the greeting on prod first. Arming first means real
      users can meet it before you have.
- [ ] **Then set `PP_LAUNCH_DATE`** to the cutover instant.
      - Format: `2026-09-01T00:00:00+00:00`. Date-only (`2026-09-01`) is accepted and means
        midnight UTC. `TIME_ZONE` is UTC and `USE_TZ` is on, so the instant means what it says
        on both the modal and the email side.
      - **Set it on EVERY service** (web, worker, crons) via a shared Render Environment Group.
        It parses at settings-import time, so a service without it cannot compute the audience,
        and a service with a MALFORMED value fails to boot entirely. Validate first:
        `python -c "from datetime import datetime as d; print(d.fromisoformat('<value>'))"`.
      - It is the single instant the greeting and the announcement both compare `date_joined`
        against. (They cover different populations by design: the greeting needs a synced
        profile, the email reaches every account.)
- [ ] **A few days AFTER launch** (deliberately, once the dust settles), send the announcement
      from a service shell that has both env vars:
      1. `python manage.py send_launch_announcement` (dry run; prints would-send, already-sent
         and opted-out counts plus a sample of addresses, sends nothing). Eyeball the counts.
      2. Set `LAUNCH_ANNOUNCEMENT_SEND_ENABLED=True`. Without it, `--send` raises a
         CommandError rather than exiting quietly.
      3. Optional canary: `send_launch_announcement --send --limit 5`, check the inboxes.
         (The cap applies to unsent accounts, so a repeat canary advances to the next five.)
      4. `python manage.py send_launch_announcement --send` for the rest.
      5. **If the run dies mid-flight, re-run the identical command.** It re-derives the pending
         set from EmailLog, so nobody is mailed twice and failures are retried.
      6. **Unset `LAUNCH_ANNOUNCEMENT_SEND_ENABLED`** afterwards.
- [ ] Before that send, confirm `support@platpursuit.com` actually receives (the Cloudflare
      catch-all): the announcement carries a `List-Unsubscribe` mailto pointing there. The
      announcement honours `global_unsubscribe`, but the preferences PAGE is parked and
      unrouted, so that mailbox is the only self-service opt-out during the send window.
      Assign someone to watch it and set the flag by hand for anyone who asks.

---

## PSN metadata capture (shipped to prod ahead of the rebuild, 2026-08)

Capture and its two sweeps went to `main` and deployed before this branch merged, so most of this
is already DONE on prod. What remains is only what the rebuild deploy re-touches.

- [x] `migrate` is a Render **pre-deploy** command on prod and beta. This is load-bearing for
      `Concept.absorb()`: the PSN branch is the one branch there wrapped in its own try/except
      precisely because `absorb()` is not transactional, and a worker booting new code against a
      table that does not exist yet would otherwise leave a merge half-committed. Pre-deploy
      closes that window; do not move `migrate` to a container start step.
- [ ] `PSN_METADATA_CAPTURE_ENABLED` — **leave it unset**. It defaults to on, and adding it only
      creates a way to get it wrong: the compare is strict `== 'True'`, so `true`, `1` and `yes`
      all read as `False` and silently disable capture. If you ever DO set it, set it on **every
      service**. It is read per-service, and capture runs in the WORKER while
      `backfill_psn_concept_data`'s guard runs wherever you open a shell — so setting it on web
      alone lets the sweep pass its own check and then capture nothing.
- [ ] After the rebuild deploy, re-run `python manage.py audit_psn_capture` as a smoke check.
      Any parsed field empty on 100% of rows means a key is being read wrong.

### Where the catalogue stands (2026-08-29, post-sweep)

Do not re-run a full sweep expecting the gap to close; it will not, and the remainder is the
most expensive set in the catalogue.

| | Concepts | |
|---|---:|---|
| Total | 18,002 | |
| Captured | 14,193 | **93.5% of what is actually reachable** |
| No `title_id` | 3,147 | PS3 1,771 + PSVITA 1,026 dominate — structural, see below |
| Reachable, refused | 642 | asked; PSN answers sparsely |
| No games | 20 | orphan concepts |

- **The PS3/Vita bucket is not winnable.** `title_ids` are only populated by the `title_stats`
  walk, which is playtime data covering modern titles. A game that only ever arrived via the
  trophy list never gets one, and there is nothing to ask the storefront about. Both storefronts
  are retired anyway.
- **The 642 were asked.** A full `--missing-only` sweep drained ~1,300 jobs and captured **4**.
  Worse, a sparse US response walks every entry in `ASIAN_REGION_FALLBACKS` before giving up, so
  each of those ~1,296 failures spent the maximum calls available to it.
- **`--missing-only` shrinks on SUCCESS only.** We record captures, not attempts, so every future
  sweep re-pays that same several-thousand-call bill. If repeated sweeps are ever planned, add a
  `psn_capture_attempted_at` stamp on Game first and filter on it.
- ~611 PS4/PS5 concepts sit in the no-`title_id` bucket. Unlike PS3/Vita that is a genuine
  collection gap rather than a platform limit, but it is 3.4% of the catalogue and needs a
  different way to source title_ids. Noted, not scheduled.

### Game-level title observations (shipped to prod 2026-08-29, PR #64)

`PSNTitleObservation` records every distinct title-level tuple PSN sends (raw uncleaned name,
detail, icon, platforms, trophy structure), append-on-change, from three channels that all ride
payloads already in hand. Nothing on any page reads it yet.

- [x] Deployed to prod; capture confirmed on a real sync.
- [ ] **Backfill order is load-bearing**: `backfill_psn_game_observations` queues FORCED-WALK
      refreshes, and an old worker drains a forced-walk job into a plain fingerprint check --
      silently, with the command reporting success. Always: deploy the worker, THEN run the
      command. `--top N` sorts by the indexed `Profile.total_games`; queue tens per session, not
      hundreds (orchestrator lane).
- [ ] `audit_psn_capture` now reports observation coverage (rows, titles covered, renames,
      by-source) ABOVE the concept section, so it prints even while PSNConceptData is empty.
- [ ] Known shape, not a bug: `np_title_id` is empty on `trophy_titles` rows BY DESIGN (psnawp's
      paginator hardcodes it to None); the real id arrives on `title_stats` rows and lives in
      `Game.title_ids`. Do not "fix" it back into the hash -- it stored '' on 100% of rows.
- [ ] The `last_seen_at` bump is damped to 24h and the table is fillfactor=85. Undamped, the
      fast path UPDATEd up to 400 rows per sync (300-500k dead tuples/day); if anyone adds a
      reader that needs finer freshness than a day, revisit the damper deliberately.
- [ ] Browse condensing (IA phase 3): EXPLAIN ANALYZE the default /games/ queryset against PROD
      data once deployed -- the window election is a full scan + sort of the filtered population
      per request (twice, with paginator.count). Shape verified on test data (filter INSIDE the
      window, one WindowAgg pass); at ~35k rows this should be tens of ms, but if prod says
      otherwise the recorded fallback is a materialized elected-id flag maintained by the
      denorm cron -- swap the window for an indexed filter, no view changes.

## 2026-08-31 — Browse denorm counts + countless scroll (perf lane)

- [ ] **DEPLOY-CRITICAL ORDER**: migration `0319_browse_denorm_counts` ships columns defaulting
      to 0, and `/franchises/`, `/companies/`, `/genres/` filter on them (`version_count>0` /
      `game_count>0`) -- the three pages render EMPTY until the counts fill. Run
      `python manage.py recompute_tag_covers` immediately after migrating (it now fills the
      counts alongside the covers; the existing 03:45 UTC cron keeps them fresh). Same
      one-command remedy as the original cover backfill, same task, higher stakes.
- [ ] New-entity latency is BY DESIGN: a brand-new tag/franchise/company (and its counts) waits
      for the nightly recompute before appearing in browse -- the same wait-for-the-cron
      contract as the materialized covers. Don't page-hotfix it; run the command.
- [ ] The countless-scroll change (HtmxListMixin) needs no deploy step, but spot-check on prod:
      a /games/ page-2 XHR fetch should show NO `SELECT COUNT` in the slow-query log and carry
      `X-Has-Next`.
- [ ] Company detail now paginates its grouped list (24 groups/fetch, infinite scroll): verify
      a Sony-sized publisher page loads light and scrolls, and that role/sort swaps reset to
      page 1.

## 2026-09-04 — Myst split: reconcile the orphaned Contract credit

The 2020 remake and the 2025 port of the original shared one Concept, so hunters who completed the
ORIGINAL were credited (and in some cases paid) the REMAKE's Contract. The Concepts and the badge are
already fixed; this is the credit half. New: `reconcile_contracts` (see
[job-board-contracts.md](job-board-contracts.md#reconciliation--when-membership-changes-under-a-hunter)).

- [ ] **ORDER MATTERS — reconcile BEFORE publishing the original's Contract.** Create it with
      `is_live=False` first. Publishing it live while the stale remake credit still stands is the
      double-pay this whole lane exists to prevent.
- [ ] Run the preview and READ IT before writing:
      `python manage.py reconcile_contracts --contract <myst-remake-slug>`. It lists every affected
      hunter, which tiers they hold, whether the XP was accepted, and the total at stake. Expect a
      small number; a large one means the split did not land the way we think it did — stop and look.
- [ ] Spot-check ONE hunter first: `... --contract <myst-remake-slug> --user <psn> --apply`, then
      look at their Career page before doing the rest.
- [ ] Apply: `... --contract <myst-remake-slug> --apply`. Hunters who completed BOTH versions are
      left untouched automatically (the same detector the sync uses decides).
- [ ] **If it refuses with "resolves to ZERO members", do NOT reach for `--force-empty`.** That is
      the guard working: the remake's concept should still key the contract after the split. A zero
      resolve means the anchor stamp or the IGDBMatch is not where we think (`pending_review`
      mid-rematch is the usual cause). Fix the concept, re-run the preview.
- [ ] Publish the original's Contract (`is_live=True`). `went_live_at` stamps on the transition, so
      it gets the New badge and the Discord announce — which is the behaviour we want here.
- [ ] `python manage.py process_contracts --contract <myst-original-slug> --user <psn>` for a
      spot-check, then `--contract <myst-original-slug>` to sweep every candidate immediately.
      **Do not leave this to the nightly**: the reconcile above deliberately removed these hunters'
      XP, and waiting leaves them dipped for up to a day. Revoked hunters become claimable again
      through the CORRECT Contract and re-earn with the claim ceremony.
- [ ] Their XP dips between the revoke and their next claim. Accepted and expected — no
      announcement planned; revisit only if the affected count comes back larger than expected.
- [ ] `ProgressionMilestone` rows are deliberately NOT rewound, so a revoked hunter can briefly show
      a journey rung above their current XP. Decided 2026-09-04: a deleted rung can never be
      re-logged (unique constraints), so un-earning one is the bigger wrong. Not a bug report.
- [ ] Generalises past Myst: any future Concept split / re-anchor / lost trusted match leaves the
      same orphaned credit. `verify_profile_sync` now reports it as *"contracts credited but no
      longer qualifying"*, and the fix is this command against the named Contract. It is deliberately
      NOT on the nightly chain — a catalogue-wide sweep would destroy real XP during PSN flux or a
      mid-rematch `pending_review`.

## 2026-09-04 - Pursuer Level: one definition for the board and the page

Found while auditing the Myst reconcile lane. `recompute_career_standing` stored
`Sum(ProfileJobXP.level)` over the rows that existed, while `job_render.build_profile_jobs` (the
Career page, home, both share cards) floors every untouched job at level 1 across the whole
~25-job catalogue. Same hunter, two numbers, and the Career XP board labels its second column
**"level"** -- so a hunter with three jobs at 5/3/2 read **32** on their own page and **10** beside
their name on the leaderboard. `PURSUER_RANKS` is calibrated on the floored scale
("Pursuer Level ~= 25 floor + 2 per game"), so the stored figure was the wrong one.

- [ ] **BACKFILL REQUIRED, and the board is wrong until it runs**: `python manage.py
      recompute_job_xp --all`. `ProfileCareerStanding.pursuer_level` is materialized, so every row
      written before this deploy carries the old definition. Nothing errors; the numbers are just
      quietly too low.
- [ ] `--all` was widened in the same commit to sweep profiles with grants **OR** a standing row.
      A grants-only sweep skipped hunters whose grants had been revoked (they keep a zeroed
      standing with no ledger behind it) -- i.e. exactly the population a repair run is chasing.
- [ ] Ordering vs the Myst lane: **either order works, neither is load-bearing.** Both go through
      `recompute_profile_job_xp`, both are recompute-from-scratch. Running the reconcile last just
      saves re-touching those hunters.
- [ ] **Board ORDER does not change** -- the Career board sorts on `total_xp` and only displays
      `pursuer_level`, so this moves a displayed figure, not anyone's rank. Nobody overtakes anyone.
- [ ] Expect every displayed level to RISE by (25 - jobs the hunter has touched). A brand-new
      hunter's standing now reads 25, not 0; that is correct (level 1 in all 25 jobs) and is why
      the board's membership rule keys on `total_xp > 0`, never on the level.

### Follow-ups found by the second audit pass (same deploy)

- [ ] **The Pursuer Ascent milestone was measuring the OLD (unfloored) rule** and is fixed in the
      same commit. `milestones/metrics.py` now delegates to `contract_service._pursuer_level`, so
      `/milestones/` finally agrees with `/career/` and the leaderboard. Existing
      `UserMilestone.current_value` rows are stale until the next `recompute_milestones` (nightly
      step, or `recompute_on_sync` for anyone who syncs) -- no manual backfill needed, but the
      numbers move UP for everyone on first recompute.
- [ ] **RUNG CALIBRATION IS NOW AN OPEN QUESTION, and it is Jeffrey's call.** The Ascent tiers
      (first rung 40) were authored against the floored scale on purpose -- `seed_milestones` says
      "a fresh linked account already sits at ~25 ... the first rung MUST clear the baseline". With
      the metric corrected, that is exactly what happens: a brand-new linked hunter reads 25/40, so
      Pursuer Ascent becomes the "nearest milestone" spotlight for accounts that have done nothing.
      The rung is not auto-earned (which is what the comment was guarding), but 62% of it is free.
      **DECIDED 2026-09-04 (Jeffrey): accept it, leave the rungs as they are.** Not a bug report;
      revisit only alongside the wider PLACEHOLDER calibration against the real level distribution.
- [ ] `recompute_job_xp --all` remains an UNLOCKED read-then-write per profile. `revoke_contract`
      takes the engine's locks; this command does not, and the pursuer-level backfill runs it across
      the whole population. A hunter claiming at the exact moment their row is rebuilt can have that
      claim's XP overwritten. Prefer a quiet window. The complete fix is a per-profile advisory lock
      on BOTH `recompute_profile_job_xp` and `grant_job_xp_bulk` (the pattern
      `badge_xp.recompute_standing` already uses) -- deliberately NOT done here, because it touches
      the accept hot path and that wants its own branch and a differential test.

## Admin Hub / Django-admin lockdown (2026-09, branch `feat/admin/admin-hub`)

- [ ] **BEFORE merging: confirm a production superuser exists.** `/admin/` now requires
      `is_active AND is_staff AND is_superuser` (`core/admin_site.py`). An account provisioned as
      `role='admin'` has `is_staff` and NOT `is_superuser`, and would be locked out the moment this
      deploys -- recoverable only from a Render shell. Check with:
      `python manage.py shell -c "from users.models import CustomUser; print(list(CustomUser.objects.filter(is_superuser=True).values_list('id','email','is_staff','is_active')))"`
- [ ] **Confirm the admin-team roster.** Every non-superuser Administrator loses `/admin/` on
      deploy, and there is no `/staff/` equivalent yet for Contract `is_live` flipping or BadgeSeries
      artwork work -- both of which this checklist's own tasks #3 and #8 describe doing there. Grant
      `is_superuser` to whoever needs it, or expect to be asked.
- [ ] **Prefer a low-sync window, or set `lock_timeout` on the migrate step.** Five FK-constraint
      adds take `SHARE ROW EXCLUSIVE` on `users_customuser` and `trophies_profile`. The work is
      milliseconds, but the ALTER waits behind any in-flight long transaction on those tables, and
      every subsequent write queues behind it. `trophies_profile` is written constantly by sync.
- [ ] **Sanity-check the backfill's input size** before migrating:
      `SELECT count(*) FROM trophies_moderationaction;` -- expect well under 100 (the table was
      created 2026-09-04). `0328` loads the whole table into memory; that is fine at this size and
      would not be at 50k.
- [ ] **Rollback is CODE-ONLY.** Redeploy `main`'s commit and LEAVE all nine migrations applied:
      `main` never references the new tables or columns, and its own `_require_reason` cannot violate
      the new CheckConstraint. Do NOT `migrate` backwards -- reversing `users/0027` restores
      `user_id NOT NULL`, which fails if any restriction has outlived its account (the exact case
      that migration exists for) and leaves the rollback half-applied.


## Legacy tier migration (2026-09, branch `feat/payments/legacy-tier-migration`)

Moves the last grandfathered subscribers (`premium_monthly` $3.99/mo, `premium_yearly` $39.99/yr,
`supporter` $20/mo) onto the supporter ladder, so the legacy layer can be deleted rather than
maintained forever. Two arms, deliberately different: Stripe is a real price swap, PayPal is an
adoption that makes no billing change. Full reasoning in the `migrate_legacy_tiers` docstring and
`users/constants.py` -> `LEGACY_PLAN_ADOPTION`.

**No migration, no backfill.** Everything below is a command run against prod.

- [ ] **Note what the DEPLOY alone changes, before any command runs.** `LEGACY_PLAN_ADOPTION` merges
      into `PAYPAL_PLAN_TO_TIER` at import, so from the moment this ships, a legacy PayPal holder
      whose `BILLING.SUBSCRIPTION.ACTIVATED` fires (re-activation after a suspension) is written to
      `backer` whether or not step 3 has run. That is intended, and it is the first irreversible-ish
      moment, not step 3.
- [ ] **`djstripe_sync_models Subscription` is optional here, and it is SAFE.** An earlier draft of
      this checklist called it unsafe, reasoning that dj-stripe syncs at stripe-python's pinned
      `2025-12-15.clover` while existing rows came from webhooks at the account's version, so a sync
      would rewrite every row into a shape the codebase was not written against. **The prod row
      inspected 2026-09-06 disproves the alarming half of that**: it carries `plan` and lacks
      `current_period_end`, which is what the sync itself produces, and nothing is broken by it.
      What was broken was the code READING that payload, which this branch fixes by resolving the
      period, product, price and charge item-first with the top-level as fallback. Either shape now
      resolves, so the sync is harmless either way.

      This migration does not need it regardless: the Stripe arm reads the mirror only to find the
      subscription id, then asks Stripe directly for the authoritative status, item and price, and
      writes the tier itself rather than re-deriving it. Run it if you want the audit fresh; skip it
      if you would rather change nothing on the day.

- [ ] **Report run, and read the Population block.** `python manage.py migrate_legacy_tiers` reports
      counts by tier and provider and touches nothing (it does make read-only calls to both
      processors, which is what makes the preview worth reading). This is where the Stripe-side
      counts finally surface; the PayPal side was confirmed by hand on 2026-09-06 as 4 monthly +
      4 yearly with no `supporter`, and this run is the chance to re-confirm that before `--fix`.
      **Save this output.** It is the only record of which legacy tier each PayPal member held:
      `premium_monthly` and `premium_yearly` both collapse to `backer`, and afterwards the
      distinction survives only on the PayPal plan id.
- [ ] **Run the PayPal arm first**: `python manage.py migrate_legacy_tiers --fix --provider paypal`.
      No billing change is made, so this is the reversible half: it rewrites `premium_tier` to
      `backer` and nothing else. Their $3.99/$39.99 plan stays exactly as it is. Rows PayPal cannot
      confirm the plan for are refused (`[UNVERIFIED]`) rather than migrated on trust; re-run when
      PayPal answers.
- [ ] **Then the Stripe arm**: `python manage.py migrate_legacy_tiers --fix --provider stripe
      --live-ok`. The `--live-ok` flag is mandatory in live mode, matching `bootstrap_support_skus`.
      This modifies live subscriptions onto the real ladder prices ($3.99 -> $4.00,
      $39.99 -> $40.00, $20 -> $20 for `supporter` -> `sponsor`) with `proration_behavior='none'`,
      so nothing is charged or credited now and no renewal date moves. The billing interval is read
      from each subscriber's live price, never assumed from their tier.
- [ ] **Expect `past_due` / `canceled` / cancelling members under `errors` or `skipped`, not
      migrated.** They are deliberately left alone. A `[NO SUB]` line means no subscription exists
      under that customer at all, most likely the duplicate-customer case: run
      `audit_subscription_status` to confirm it, correct their customer id, then re-run this command.
- [ ] **Verify by re-running `python manage.py migrate_legacy_tiers`** (no flags). It should report
      no legacy holders. Do NOT use `audit_subscription_status` for this: it branches on
      subscription STATUS and never compares the tier to the product, so it cannot see a member left
      on a legacy slug. Run it too, as the separate "nobody moved sideways" check.
- [ ] **Rollback (Stripe arm), time-boxed.** There is no `--revert` flag; this is per-subscription
      and manual, which is fine at this population. `STRIPE_PRICES['live']` and `STRIPE_PRODUCTS`
      still hold the legacy ids, so
      `stripe.Subscription.modify(sub_id, items=[{'id': <item id>, 'price': <legacy price>}], proration_behavior='none')`
      followed by `djstripe_sync_models Subscription` restores both the price and, through
      `get_tier_from_product_id`, the legacy tier. **This only undoes anything before the member's
      next renewal invoice generates.** Once they have actually been billed $4.00, reverting the
      price does not refund the difference.
- [ ] **DO NOT deactivate the two legacy PayPal plans** (`P-6FE79903U4175840ENGLBP2A`,
      `P-3SY42188DC612830VNGLBQMY`). They bill live subscriptions and `LEGACY_PLAN_ADOPTION` is what
      names them. The legacy Stripe prices and products may be archived once the swap is verified,
      but leave their `STRIPE_PRODUCTS` entries in place for one release: late or replayed webhooks
      still resolve through them, and so does any subscription the command deliberately skipped.
- [ ] **Known and accepted: migrated `supporter` holders keep the Discord Premium+ role forever.**
      `activate_subscription` only adds roles, and `deactivate_subscription` picks the role to
      remove from `original_tier`, which is `sponsor` by then. So they hold both roles while
      subscribed and keep Premium+ after they churn. Sweep it by hand in Discord if that matters;
      `users/constants.py`'s comment that Premium+ "stays with the legacy `supporter` tier only,
      until it dies out" stops being true on migration day.
- [ ] **User-visible changes worth a line in release notes.** The level name stops saying "Premium
      Yearly" and starts saying "Backer" on the membership page, the settings page, the welcome page
      and in renewal/cancellation emails. Migrated members also lose the "a founding tier"
      recognition line. Adopted PayPal members read as ordinary Backers while still paying $3.99
      against Backer's advertised $4. `Profile.display_mark` does NOT change, so the supporter wall,
      the leaderboards and every name on the site are unaffected.
- [ ] **Follow-up PR, once the verify re-run reports zero legacy holders**: delete
      `LEGACY_TIER_LEVEL_MAP`, `worn_level_dict`'s `is_legacy` branch, the membership page's
      `legacy` preview state, `STRIPE_PRICES` (and with it the all-or-nothing
      `get_prices_from_stripe` shape that exists only to serve those three tiers), the three legacy
      `PREMIUM_TIER_CHOICES` entries (choices-only migration, zero rows touched), and
      `migrate_legacy_tiers` itself. `LEGACY_PLAN_ADOPTION` and the legacy `PAYPAL_PLANS` entries
      are the exception and stay until the last PayPal holder churns.
- [ ] **Decide, do not just delete, the three notification `target_type` options** (`premium_monthly`,
      `premium_yearly`, `premium_supporter` in `notifications/models.py`). They select nobody after
      the migration, but there is no ladder-slug replacement, so removing them loses per-tier
      announcement targeting outright rather than migrating it.

## 2026-09-15 — Cross-platform stage satisfaction (branch `feature/badges/cross-platform-stages`)

Badge evaluation changed in three ways: stage satisfaction now crosses platforms (gating still does not),
a stage that stopped gating still pays XP, and a badge with nothing left to gate is revoked but keeps
paying. See [badge-system.md](../architecture/badge-system.md) for the rules.

- [ ] **`evaluate_badges --all` is MANDATORY immediately after deploy, not a follow-up.** Badge detail
      computes series XP LIVE from the engine while every board reads the stored standings, so between
      deploy and the end of the sweep the same hunter's points differ depending on which page they open.
      `SeriesEditionStanding` rows are only rewritten for series a recompute actually evaluates, so nothing
      self-heals until the sweep reaches them.
- [ ] **Expect a large mass-AWARD and a one-time `earners_rank` reshuffle.** Satisfaction only ever widens
      (the new set is a superset of the old), so nothing is revoked by the satisfaction change itself. But
      `base_date` is now the earliest date across ALL of a stage's games, so any held badge whose stages
      were cleared earlier on the other platform gets `earned_at` rewritten BACKWARDS, moving it up the
      earners board. One run, then stable. Tell people before it happens: a catalogue-wide rank shuffle with
      no announcement reads as an incident.
- [ ] **Badges revoked by the rule-3 path lose their series TITLE but keep their points.** A hunter whose
      badge went fully unobtainable is no longer a holder (`revoke_series_title_if_orphaned` runs) while
      their XP and their seat on the series board survive. Deliberate, and worth a release-notes line —
      "you keep what you earned" is the whole point and nobody will infer it from a vanished medallion.
- [ ] **Re-derive the "1,000,000 Club" target before quoting it anywhere.** `test_million_club_calibration`
      still passes because it models 400 independent badges, and that arithmetic did not change. The EFFORT
      did: one playthrough now earns both editions' stages, so for a catalogue that is mostly two-edition
      series, 1M is closer to ~40% of the work than the ~80% the constant's comment claims. Not a code fix
      — a number to decide on.
- [ ] **`required_stages` must be current before anyone trusts an anonymous badge page.** The falsy-zero
      fallback (`gb.required_stages or stage_count`) is gone, so an anonymous visitor now sees the stored
      denorm verbatim, including a legitimate 0. A badge whose `recompute_required_stages` has not run
      since its stages were authored will read as having no requirements. The nightly covers it; a
      same-day authoring session does not.

---

## Game Lists: reports + the Spotlight (2026-09)

Two migrations ship with the public launch of Game Lists. Neither needs a backfill command, and
neither is destructive.

- [ ] **Migrate BEFORE any worker picks up the new code.** This is the one ordering constraint in the
      section, and it is not the usual web-tier one: `gamelists` is an entirely new app on prod, and
      two paths that run *outside* a web request now query its tables unconditionally. A worker on
      new code against a pre-migrate database raises `ProgrammingError: relation
      "gamelists_gamelistitem" does not exist`, at the point of the query, not at import.
      - `Concept.absorb()` (`trophies/models.py`) — reached from the sync path whenever a concept
        reassignment orphans the old Concept. `absorb()` is **not transactional**, so a raise commits
        every branch above it, skips everything below, and stops the caller's `other.delete()`,
        leaving a half-migrated orphan Concept. The list branch is deliberately positioned LAST to
        cap that blast radius at the list re-point, but "last" is damage control, not immunity.
      - `cleanup_empty_concepts` (cron) — its queryset filters `list_entries__isnull=True`, so the
        command does not start rather than deleting the wrong thing. The safe failure of the two.
      If the deploy platform cannot order it, taking the sync worker down for the migrate window is
      cheaper than an orphaned Concept nobody is watching for.
- [ ] **Run `gamelists/0007_list_reports` and `trophies/0338_list_report_moderation`.** The report
      table and the three `ModerationAction` kinds that record what a moderator did about one. The
      report button 500s without them, and the `list-reports` queue count reads as an unknown key.
- [ ] **Run `gamelists/0008_spotlight` and `gamelists/0009_spotlight_index`, in that order.** The
      column and its partial index, deliberately **split into two migrations**. They shipped as one
      at first, and an audit caught that pairing them is worse than either alone: `AddField` takes
      `ACCESS EXCLUSIVE` and an atomic migration holds it until commit, so a plain `CREATE INDEX` in
      the same transaction builds while *reads* are still locked out. Apart, 0008 is a metadata-only
      nullable column (no row rewrite on PG 11+) and 0009 is `atomic = False` +
      `AddIndexConcurrently`, the same pattern as 0257 / 0260 / 0262 / 0307.
- [ ] **If 0009 fails partway, drop the INVALID index before re-running.** A failed `CONCURRENTLY`
      build leaves one behind: `DROP INDEX CONCURRENTLY IF EXISTS glst_featured_idx;`
- [ ] **0338 stays as one atomic migration, and that is a decision, not an oversight.** It adds a
      nullable FK to `trophies_moderationaction`, which IS populated on prod — the same shape the
      0008/0009 split was made to avoid. It does not get the same treatment because the argument
      there was about table size, and this table has none: it is the moderator audit log, written
      only by an explicit moderator action from a team of about ten. The implicit FK index builds in
      milliseconds, so the `ACCESS EXCLUSIVE` the `AddField` holds until commit is held for
      milliseconds. `blurb_report` and `game_flag` were added to this same table the same way. Split
      it if the log ever reaches a scale where that stops being true; it is nowhere near.
- [ ] **Run `trophies/0339_list_report_reopened`.** One new `ModerationAction.ACTIONS` choice, added
      when the list decisions were wired into the reversal machinery. A `choices` change is a
      no-op at the database level (Django does not constrain them in Postgres), so this is
      metadata only and safe in any order relative to the `gamelists` three.
- [ ] **Nothing is featured until somebody features it, and that is not a bug.** The Spotlight band
      simply does not render while `featured_at` is null everywhere, so the browse page deploys
      looking exactly as it does today. Expect this — an empty band is not a broken one.
### Getting the first pick live

The `gamelists` app is **entirely new to prod** — there is no table before this deploy, so the launch
pick cannot be pre-authored, and a list authored on dev stays on dev. `BrowseListsView` carries no
gate and `lists` is already in the Community rail, so browse is public the moment it deploys.

Author it **on prod, as a private draft**. A list is private until published and the Spotlight reads
through `public()`, so prod is its own staging area and nothing half-built is ever visible.

- [ ] **Create the list on prod at `/my-lists/`, left PRIVATE.** The owner must be PSN-linked
      (`create_list` calls `_refuse_if_unlinked`) and it spends one of their list slots — 3 free,
      25 for members — alongside their own personal lists.
- [ ] **Write the description before publishing.** The band's blurb IS the list's own `description`;
      there is no separate editorial field, so a pick without one renders a title and no pitch.
- [ ] **Publish, then feature, back to back.** `/admin/gamelists/gamelist/` → select exactly one row
      → *Feature in the browse Spotlight*. The action refuses a multi-row selection and refuses
      anything private, deleted or moderated. Django admin is superuser-only, so this is the owner's
      job. Doing the two within a few seconds means the tile and the band appear together.
- [ ] **Accept (or close) the empty-browse window.** Between the migrations and the publish, browse
      is live, linked in the rail, and empty. That is the cold-start problem the pick exists to
      solve and it cannot solve it before it exists. Shrink it by deploying and authoring in one
      sitting; close it entirely only if it is worth a seeding command.

## Game Lists: one entry per game page (2026-09, branch `chore/gamelists/raise-section-cap`)

The adder and `add_concept` now treat concepts sharing a trusted `igdb_id` as **one game** — see
[game-lists.md](../../features/game-lists.md#one-row-per-game-page). Nothing here blocks the deploy;
both items are about knowing the blast radius before hunters find it.

- [ ] **Count the split games before this is live.** How many trusted `igdb_id`s are held by more than
      one Concept decides whether this change is invisible or noticeable:

      ```python
      from django.db.models import Count
      from trophies.models import IGDBMatch
      (IGDBMatch.objects
          .filter(status__in=IGDBMatch.TRUSTED_STATUSES, igdb_id__isnull=False)
          .values('igdb_id')
          .annotate(n=Count('concept_id', distinct=True))
          .filter(n__gt=1)
          .count())
      ```

      Splits do not create this state (`concept_split_service.split_compilation` deletes the parent's
      match and re-enriches each child), so the population should be deliberate splits only. A number
      in the low hundreds is expected; a number in the thousands means something is mis-matching and
      is worth understanding before the adder starts hiding rows.
- [ ] **Know the one-way door.** Two genuinely DIFFERENT games erroneously sharing a trusted
      `igdb_id` were already routed to one `/games/<igdb_id>/` page, so this is consistent — but it
      converts a cosmetic catalogue-quality issue into a user-facing "I cannot add this game." The
      remedy is to fix the bad match, not to loosen the rule. The census above is how to find them.
- [ ] **Expect one minute of cold typeahead.** `_CACHE_PREFIX` moved to `adder:search:2:` because the
      cached row shape gained `page_key`. Old entries are simply never read and expire on their own
      60-second TTL. No flush needed; no action if the graph shows a brief bump in catalogue scans.
- [ ] **Count the LISTS holding both siblings, not just the split games.** The census above sizes the
      catalogue; this one sizes the user-visible fallout, because only these lists behave oddly (one
      `remove_url` for a game that is on the list twice):

      ```python
      from django.db.models import Count
      from gamelists.models import GameListItem
      from trophies.models import IGDBMatch
      (GameListItem.objects
          .filter(concept__igdb_match__status__in=IGDBMatch.TRUSTED_STATUSES,
                  concept__igdb_match__igdb_id__isnull=False)
          .values('game_list_id', 'concept__igdb_match__igdb_id')
          .annotate(n=Count('id'))
          .filter(n__gt=1)
          .count())
      ```

      Expected: zero or near it. If it is non-trivial, decide whether to leave it self-correcting
      through the UI (the current call) or write a one-off cleanup. Do NOT add an automatic migration
      that deletes entries: silently removing a hunter's hand-curated row is the worse failure, which
      is the same reasoning that made `absorb()`'s `GameListItem` branch re-point rather than cascade.

## 2026-10-22 - Players counted once per game page (branch `feature/models/concept-player-count`)

DS-08 ([discovery.md](../reviews/discovery.md)): a game's card and its page disagreed (60 vs 229 for one
game), and the page's number summed every list's players, so a hunter with the PS4 and PS5 versions
counted twice. Migration `trophies/0345` adds `Concept.page_player_count`, the distinct players on the
concept's game page, filled by the existing 03:45 UTC `recompute_tag_covers`.

- [ ] **Run `python manage.py recompute_tag_covers` once after migrating** (`--dry-run` first shows how
      many concepts change). Not deploy-critical: until it runs, cards and game pages read the column as 0
      and fall back to a live list count (`Game.page_players`): the card its own list's, the game page its
      biggest list's. Numbers dip rather than vanish. The command now widens its own statement timeout
      to 10 minutes, so it is safe to run from the web shell. Idempotent.
- [ ] Expect most game pages' player count to DROP slightly (the double-counting goes) and Browse Games
      cards to RISE to match their page (a card used to show one list's count). **Most Played** on Browse
      Games and genre pages now orders by that same page count, so the order can shift for games sold on
      several platforms.
- [ ] Spot-check the run time in the cron log: the step is two grouped `COUNT(DISTINCT profile)`
      aggregates over ProfileGame. Nightly, off the request path; if it ever crowds the 03:45 slot, it
      can move to its own command.

## 2026-10-21 - Pursuer Level counts levels gained (branch `feature/gamification/pursuer-level-from-one`)

Owner's decision on DL-04 ([daily-loop.md](../reviews/daily-loop.md)): a hunter with 0 XP read
**"Level 25"**, because Pursuer Level summed every job's held level and every job starts at 1. It now
counts levels GAINED, `1 + Σ(level - 1)`: a newcomer is **1**, and adding a job to the catalogue no
longer raises everyone's level. Supersedes the definition in the 2026-09-04 entry above. The owner chose
**no announcement**.

- [ ] **Run the backfill right after the deploy**: `python manage.py rescale_pursuer_levels` (add
      `--dry-run` first to see the counts). It recomputes every `ProfileCareerStanding.pursuer_level`
      from ProfileJobXP with the same SQL the live reads use, and sets each Pursuer rank milestone's
      `level_at` to its new threshold. Chunked (2,000 rows per UPDATE) for the web shell's 15s statement
      timeout; safe to re-run, and safe beside live claims (a claim writes the same value). Until it
      runs, the Career XP board's "level" column shows old-scale numbers (about 24 higher) while every
      page shows the new ones.
- [ ] **Then** `python manage.py seed_milestones` (moves the Pursuer Ascent rungs down 25, in place by
      index, keeping every earned tier and Discord role id) **and** `python manage.py recompute_milestones`
      (current values onto the new scale; otherwise `/milestones/` shows old-scale progress until the
      nightly run). Gains only: no rung is lost, and a hunter exactly at a new threshold may earn one.
- [ ] **Expect every displayed Pursuer Level to DROP by 24.** Ranks and rungs moved down 25, one level
      more generous than the exact 24 for round numbers (Recruit 10, Seeker 40, Hunter 90 ... Ascendant
      2000; Ascent 15, 50, 125 ... 1975), so **nobody loses a rank, division or rung**. A hunter exactly
      one level below an old threshold crosses it. That crossing is not logged as a rank milestone (the
      log is forward-only), so their ladder shows the rank reached without a date, as it already does for
      ranks reached before logging existed.
- [ ] **Board ORDER does not change**: the Career board sorts on `total_xp`.
- [ ] Optional: `python manage.py refresh_homepage_hourly` to re-render the landing's showcase Profile
      Card now. It is cached, so `/` can show the old-scale level until the next hourly run.
- [ ] Not needed: `recompute_job_xp --all`. Job XP and job levels did not change, only how they add up.

## 2026-10-23 - Trophy-list regions from where title IDs are sold (branch `feature/sync/region-rebuild`)

Ships `trophies/0347` (three TitleID fields), the store walk, `rebuild_regions` (also a new `nightly` step)
and the sync change. Read [trophy-list-regions.md](../../architecture/trophy-list-regions.md) first. Order
matters for step 2: until it runs, no TitleID prefix is trusted (`region_source` is blank on every row), so
rebuilds in that window keep labels as they are rather than improving them. That is safe, just not useful.

- [ ] **1. Deploy** (runs the migration). From here, every `sync_title_id` rebuilds its list's unit and queues
      a bulk-queue store walk, so chips start changing as hunters sync. Until step 2 runs, a list only changes
      once its title IDs are walked; nothing is wiped. The nightly also starts the full walk on its own
      (step 6) if it has not been started by hand.
- [ ] **2. `python manage.py populate_title_ids`** right after. Marks every dataset row `region_source='dataset'`
      and blanks the old `IP` placeholder. Idempotent. Without it, labels only improve as the walk reaches them.
- [ ] **3. `python manage.py audit_regions`** and keep the output: the before picture.
- [ ] **4. `python manage.py rebuild_regions --dry-run`**, then **`rebuild_regions`**. Fixes labels from the
      dataset prefix now (the bogus NA on EU lists, Korea read as JP). Flags do not move yet: they only act on
      walked title IDs. Idempotent; the nightly runs it from here on.
- [ ] **5. `python manage.py resolve_title_regions --limit 50`** as a trial (bulk queue, no chain). Watch the
      worker logs for `resolve_title_id_region ... sold in ...`, then `audit_regions` to see 50 walked.
- [ ] **6. `python manage.py resolve_title_regions`** for the whole walk (six catalog calls per title ID, on
      the bulk queue below every sync). Check with `--status`. If it stops (PSN outage, or everything left
      cooling down after a failed lookup), the log says so: re-run the command. One chain at a time.
- [ ] **7. `python manage.py audit_regions`** once `--status` reads 0: the after picture. Expect chips and
      flags to change a second time per list as the walk reaches it (label from the prefix first, then the stores).
- [ ] Not needed: re-running `populate_title_ids` later never touches the walk's results.

## 2026-10-25 - Badge rewards phase 4: Mastery, Full Set, Series Master (branch `feature/badges/mastery`)

- [ ] **1. `migrate`**: `trophies.0353` (UserGroupBadge.mastered_at, SeriesAward, RewardAnnouncement, the new
      Moment kinds and constraints; a nullable column and new tables, cheap) and `trophies.0354` (the masters
      index, built CONCURRENTLY; if it fails, `DROP INDEX CONCURRENTLY IF EXISTS ugb_badge_mastered_idx;` and
      re-run).
- [ ] **2. `python manage.py evaluate_badges --all`** after the deploy, rather than waiting for the nightly. It
      marks every existing master and Full Set (silent for anything finished more than 14 days ago: the owner's
      "silent backfill"). Until it runs, a master's page reads Holographic, not Mastered. Its summary line now
      reports "N newly mastered, N series rewards gained".

## 2026-10-25 - Bonus stages replace stage 0 (branch `feature/badges/bonus-stages`)

- [ ] **1. `migrate`**: `trophies.0355` adds `Stage.is_bonus`, moves each stage 0 to the end of its series as a
      bonus stage (games and all), then adds the `stage_number_from_one` check. A handful of rows (6 series),
      cheap. Until step 2, a series' bonus games still sit together in one stage, exactly as they did in stage 0.
- [ ] **2. Split the bonus stages by hand** (owner): admin, Stages, filter "is bonus". One title per bonus
      stage; a stage with two Japan-only titles is cleared by either one, which makes Mastery too easy.
- [ ] **3. `python manage.py evaluate_badges --series <slug>`** for each of those 6 series after splitting (or
      wait for the nightly). Nothing about the badges themselves changes: a bonus stage counts exactly as
      stage 0 did, except that each title is now its own stage for Mastery.

## 2026-10-26 - Average completion is per game (branch `review/identity`, PR #271)

- [ ] **1. `python manage.py recalculate_profile_counts`** after the deploy. `Profile.avg_progress` is now the
      mean of each game's PSN % (the figure PSN and PSNProfiles show), not earned / total trophies. A profile
      only picks it up at its next sync otherwise, so until this runs some hunters read the old figure and some
      the new. One aggregate per profile; it walks every profile once. No migration.

## 2026-10-26 - Badge art display copies + the Account review (branch `review/account`)

- [ ] **1. `migrate`** (trophies 0356: `BadgeSeries.badge_thumb`, `GroupBadge.badge_override_thumb`, two empty
      columns on small tables).
- [ ] **2. `python manage.py make_badge_thumbs`** after the deploy. It writes a 512px WebP copy of every piece of
      badge art to S3 (`badges/thumbs/`). Until it runs, medallions keep drawing the 1000px uploads, which is the old
      behaviour, so the order is safe; it is a speed-up (17 MB of art on the fundraiser page to about 2 MB). Rerun
      it any time: rows whose copy is current are skipped. `--dry-run` counts first.
- [ ] **3. Edit the Badge Artwork Fund's description in the admin** (Fundraiser > `badge-artwork-fund`). It says
      "Every $10 donated is another badge funded! Donations of ANY size receive a special Milestone, Title and
      Discord role!". Both halves are wrong now: every series has a patron (the page leads with that, right above
      it, AC-02), and donations stopped granting the milestone, the title and the role when the legacy milestone
      engine retired in 2026-08 (AC-13). Something like: "Every $10 earns a badge pick, saved for the next wave of
      series, and every donor is thanked on the donor wall." Data, not code, so no deploy carries it.

## 2026-10-27 - The Odds and ends review (branch `review/odds-and-ends`)

- [ ] **1. `migrate`** (art_reveal 0005: `ArtRevealItem.artwork_thumb`, one empty column on a 40-row table).
- [ ] **2. `python manage.py make_badge_thumbs`** after the deploy, for the reveal page's 40 artworks (the badge
      rows were copied by the 2026-10-26 run and are skipped). Until it runs, the reveal page draws the full
      uploads lazily, so the order is safe.
- [ ] **3. Read the new What's New entry before deploying** (`core/whats_new.py`, `2026-10-badge-rewards`,
      "Badges go further"). Every signed-in hunter sees it as a modal on their next visit, so the wording is yours
      to settle in the PR; the deploy is what publishes it.
- [ ] **4. Check the error pages on prod once** (`DEBUG` is on in dev, so dev shows Django's debug pages): any
      unknown URL for the 404, and the expired-form page by opening the sign-in page, clearing the site's cookies
      and submitting it. The 500 and 400 pages are pinned by tests only.

## 2026-11-29 - Trophy lists that change without a version bump (branch `fix/sync-error-backoff-and-concept-protect`)

- [ ] **1. Nothing to run at deploy.** The three lists that went short before the fix (Grime II NPWR58182_00,
      Flamecraft NPWR56969_00, Frutz NPWR62742_00) re-fetch on the next full walk by an owner whose copy of the list carries
      the larger total, because the check compares PSN's total with the rows we hold.
- [ ] **2. A few days later, re-run the row-count check** (every game whose `Trophy` row count differs from its
      `defined_trophies` total). Expect those three gone, and the six games whose totals PSN had wiped to zero
      restored by their next walk with real numbers. Anything still listed with FEWER rows than its total has had
      no owner walk since the deploy, or a fetch that cannot complete it; look at it by hand.

## 2026-11-29 - Curated trophy groups, engine (branch `feature/trophies/curated-trophy-groups`)

- [ ] **1. `migrate`** (trophies 0358: `Game.trophy_groups_curated`, a boolean defaulting False; core 0025: two
      AdminAction choices, no schema change in Postgres).
- [ ] **2. Do NOT split lists in prod yet.** Until the page half ships, a curated group's header has no icon. When it
      does, `curate_trophy_groups` with `--dry-run` first, then for real, per list (BioShock: both NPWR00352_00 and
      NPWR00607_00, `--pack "Challenge Rooms=54-65"`). The worklist is `report_merged_dlc --platform PS3`; rerun it
      after this deploy (copied-timestamp holders are now set aside, so the nine whole-list results should go).

## 2026-11-29 - Curated trophy groups, page half (branch `feature/templates/curated-trophy-groups-page`)

- [ ] **1. Nothing to migrate.** The grid now draws curated groups (PP emblem, Split mark), so lists can be split.
- [ ] **2. Split the worklist** (`report_merged_dlc --platform PS3`, the clear DLC blocks), one list at a time:
      `curate_trophy_groups <np_id> --pack "NAME=IDS" [--pack ...] --reason "..." --dry-run`, check the names and the
      versions it says follow, then run it without `--dry-run`. Pack boundaries and names come from the game's real
      DLC (the report's "holders without" counts step up at each pack's edge). BioShock first:
      `curate_trophy_groups NPWR00352_00 --pack "Challenge Rooms=54-65" --reason "..."` (its Japanese list follows).
      Badges award on the next nightly `evaluate_badges --all`.

## 2026-12-03 - Curated badges, engine and admin (branch `feature/badges/curated-badges`)

- [ ] **1. `migrate`** (trophies 0359: the curated fields on `GroupBadge`, `BadgeSeries.former_slugs`, the inactive
      `curated` platform group, and a `key` for every badge). Deploy the Render workers too: they evaluate badges.
      Make no new badges until every service has restarted: the old code cannot create one once this has run.
- [ ] **2. Do NOT make a curated badge live until the page half is deployed** (the entry after this one). It
      is earned and counted correctly, but its look and the badge switcher come with the page half. Hidden ones can be
      made now.
- [ ] **3. Folding the Series / Franchise pairs waits for the page half.** Then one pair at a time, all its steps in
      one sitting: the nightly run evaluates whatever it finds half done. For a pair kept on the Series row
      (`<slug>`, deleting `<slug>-fr`):
      1. **The curated badge.** On the series' admin page: every current stage picked, the series' CURRENT title on it,
         live. Then `evaluate_badges --series <slug>`. It asks for every stage on every platform, so a hunter who holds
         only Ultra HD or only Legacy HD gets it only if they cleared the other one's stages too. Compare its "earned
         count" with the two editions'. Much lower: they ask for different stages, and the hunters between the two
         lose their badge and title below. To keep them, make one curated badge per edition's stages instead, each
         giving the title, and evaluate again. **Settle this here.** From step 2 on, any hunter who syncs is judged by
         the new stages, and a title given back later comes back not worn and dated that day.
      2. **The stages.** Set the franchise on the series, `generate_badge_stages <slug> --append --dry-run`, then for
         real. The generator copies nothing from the `-fr` badge, so compare the two stage lists by eye and set by
         hand what it cannot know: bonus stages, trophy groups (DLC) and episodic bundles.
      3. **The editions.** `convert_series_to_groups <slug>` adds a hidden edition for a platform the new stages reach
         (an `-fr` Legacy HD the series never had). Make it live.
      4. **Check the stages.** `evaluate_badges --series <slug> --dry-run` lists who would gain and lose each edition. A
         `revoke` is a hunter who has not done the new stages. Far more than expected usually means a stage that should
         be a bonus one is required: fix it and look again.
      5. `evaluate_badges --series <slug>`.
      6. **The title for Ultra HD and Legacy HD,** if they are to give a new one: change it on the series now, then
         `sync_series_titles --series <slug>`, which gives it to the hunters who already hold an edition. They keep the
         old title too. Those still without the curated badge show as "orphaned" in that command from then on: that is
         expected, so never run it with `--prune` unless the old title is meant to be taken from them.
      7. `delete_badge <slug>-fr --replaced-by <slug>`. It shows, per edition, how many holders would lack it on the
         kept series: near 0 means the stages match. Then again with `--confirm`.

      **For a pair kept on the Franchise row** (`spider-man` over `marvels-spider-man`, `red-dead` over
      `red-dead-redemption`, and `final-fantasy-vii` into `final-fantasy`, after Final Fantasy's own pair):
      1. Compare the two stage lists first. A stage that is a bonus stage, a bundle or a trophy group on the Series badge
         must be the same on the kept one, or the curated badge is harder than the badge it replaces.
      2. On the kept series, make the curated badge from the stages the Series badge had, with that badge's title, live.
         `evaluate_badges --series <kept>`. The same warning as above: one badge asks for both editions' stages, so
         compare its earned count with the Series badge's, and make one per edition's stages if it is much lower.
      3. `delete_badge <series badge> --replaced-by <kept>`. Here "lack Ultra HD" is high by design, since the kept Ultra
         HD asks for the whole franchise. Read "hold no badge at all" and the title's "lose it": those are the hunters
         left with nothing. Then again with `--confirm`.

      If a delete is refused because the kept series shows the other one's artwork, put the image, the holo image and
      "funded by" on the kept series itself, clear its "Shared artwork", and run it again.

      After the last pair: `evaluate_badges --all`, then `sync_series_titles --dry-run` to see what is left (not
      `--prune`, see step 6).

## 2026-12-03 - Curated badges, page half (branch `feature/badges/curated-badges-pages`)

- [ ] **1. Nothing to migrate.** Once this is deployed, curated badges can go live and the Series / Franchise pairs above
      can be folded.
- [ ] **2. Look at the first live one** on a phone: its badge page (bronze plate, switcher, "How do these badges
      differ?") and the Collection of a hunter who holds it.

## 2026-12-04 - One series badge type (branch `feature/badges/one-series-type`)

- [ ] **1. `migrate`** (trophies 0360: any series still typed "Franchise" becomes "Series"; challenges 0012: the same in
      saved Optimizer answers). Both are small updates. Nothing else to run: no badge, hold, point or title changes.

## 2026-12-06 - Catalogue deletion guards and the worker drain (branch `feature/catalogue/deletion-guards`)

No migration. The founder holds every step; the full procedure is kept in the private operations notes.

- [ ] **1. Before deploying:** a quiet hour; the `refresh_profiles` cron suspended about 30 minutes ahead; no staff
      concept actions or manual commands in the window; the staff token monitor (`/monitoring/tokens/`) shows the
      queues empty and no instance busy. The deploy that ships the drain is still stopped by the old handler, so the
      old workers should be idle when it lands.
- [ ] **2. Baseline:** `python manage.py check_catalogue_integrity` from the worker shell (read-only); keep the output.
- [ ] **3. After deploying:** the worker runs the merge commit; its logs show whether the new worker hit
      `TokenKeeper already running` while the old one shut down (Render overlaps them; note how long it lasted);
      `check_catalogue_integrity` again, and nothing new compared with the baseline; re-enable `refresh_profiles`.
- [ ] **4. Platform setting (any time after):** raise the worker's shutdown delay and set
      `TOKEN_KEEPER_DRAIN_SECONDS` to match (shutdown delay = drain seconds + at least 10 s). Starting point
      until job durations are measured from the logs: 120 s and 105 s. Untouched, the defaults (30 s and 20 s) still
      fit. Check step 3's overlap first: a longer drain lengthens it. See [token-keeper.md](../../architecture/token-keeper.md), Graceful Shutdown.

## 2026-12-13 - Checked concept merges (branch `feature/catalogue/checked-merge`)

No migration and no new environment variable. The founder holds every step.

- [ ] **1. Before deploying:** a quiet hour; `refresh_profiles` suspended about 30 minutes ahead; no staff concept
      actions or manual commands in the window, because the web service and the workers change over at different
      moments and the old code does not take the new locks; queues empty on the token monitor. Keep the output of
      `python manage.py check_catalogue_integrity` as the baseline.
- [ ] **2. After deploying, sweep still paused:** the web service and both workers run the merge commit, and no old
      instance is left; both workers are healthy; `check_catalogue_integrity` compared with the baseline line by line
      (new, changed and disappeared entries all need an explanation).
- [ ] **3. Then** re-enable `refresh_profiles` and staff concept work, and check that syncs finish.
- [ ] **4. For the first three days, in the worker and web logs:** `merge committed` is the normal line. Look into
      `merge attempt refused` (staff must resolve the two concepts it names), `merge attempt failed` (above all with
      `MergeInvariantError`), `LockOrderError`, `while holding catalogue locks`, `lock error recorded`, and `given up`.
