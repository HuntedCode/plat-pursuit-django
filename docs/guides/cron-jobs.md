# Cron Jobs

PlatPursuit uses **Render Cron Jobs** to run scheduled management commands. Each cron job is configured through the Render dashboard (not a config file) and executes a Django management command via `python manage.py <command>`. The TokenKeeper worker process handles real-time PSN sync jobs separately as a long-running daemon; the cron jobs described here cover everything else: profile refresh queuing, cache warming, leaderboard computation, analytics cleanup, and monthly recap delivery.

> **STATUS: partly registered.** `refresh_profiles` IS registered and running in production, every
> **15 minutes**. The rest of the schedule below is still the intended state rather than the running one;
> the full list gets reviewed and created in the Render dashboard at cutover -- see the Cron / scheduling
> section of [prod-deploy-checklist.md](../design/rebuild/prod-deploy-checklist.md). Treat every other
> time in this doc as a proposal until that review happens.

---

## Schedule Overview

| Time (UTC) | Command | Frequency | Dependencies |
|------------|---------|-----------|--------------|
| Every 15 min | `refresh_profiles` | Every 15 minutes (**live**) | TokenKeeper must be running to process queued syncs |
| Top of every hour | `refresh_homepage_hourly` | Hourly | None |
| ~~Top of every hour~~ | ~~`process_scheduled_notifications`~~ | **PAUSED (2026-08)** | Notification system hidden |
| 04:00 UTC daily | `nightly` | Daily | TokenKeeper sync caught up. Runs, in dependency order: `update_shovelware` -> `recompute_clean_standings` -> `recompute_rarity_standings` -> `evaluate_badges --all` -> `detect_dlc_and_refresh` -> `process_contracts --all --incremental` -> `process_challenges` -> `recompute_milestones` -> `rebuild_regions` -> `resolve_title_regions` -> `clearsessions` -> `audit_badge_coverage`. `process_contracts`, `process_challenges` and `recompute_milestones` are DRIFT NETS: sync only evaluates what a sync touched, so anything authored after a hunter last touched the game needs a sweep to reach them. `process_challenges` MUST follow `process_contracts`: a Challenge square completes when an `EarnedContract` row exists, and that step is what creates one -- run first, it would complete nothing that this night's sweep earned. **`process_challenges` now runs TWO phases**: the square sweep, and a Plat Calendar refresh. The calendar phase does NOT depend on `process_contracts` (it reads platinums only, since the Calendar collapsed to one shovelware-free lens on 2026-10-04 and its contracts view went with it); it sits after it simply because it shares the command. **It does NOT inherit a working dependency on `update_shovelware` either, and an earlier version of this row wrongly claimed it did.** Step order does put `update_shovelware` first, but the calendar phase then refuses to look at any run whose platinum count has not moved -- and a shovelware reclassification does not move it. So a flag change written by step 1 cannot reach step 7. No day fills incorrectly (fills are monotone, so the cost is a day that fills late), though a day's live `plat_count` can sit stale on a dormant hunter's run; after a bulk reclassification run `process_challenges --all-calendars` by hand, which skips the reconciliation. **Its one SOFT dependency is not**: the calendar phase decides which runs to refresh by comparing `Profile.total_plats` against a stored watermark, and `recalc_profile_counters` (03:30, a separate entry) is that column's drift corrector. The 30-minute gap currently satisfies it by WALL CLOCK rather than by step order -- the pattern this table exists to discourage. Getting it wrong costs one day of latency on a drifted counter and nothing else, so it is recorded rather than fixed; folding `recalc_profile_counters` into `nightly` ahead of step 7 is the real answer and belongs with the open nightly-coordinator work. |
| Every 15 min (only while an event runs) | `process_art_reveals` | Every 15 minutes | None |
| 06:00 UTC daily | `announce_contracts` | Daily | After `nightly` (04:00) finishes, so a wave published by a curator during the day and one made claimable overnight land in ONE post. Silent when nothing is new, which is most days. **Run `announce_contracts --baseline` by hand once before registering this** -- REQUIRED, not optional: the ~1,000 launch contracts carry real `went_live_at` stamps, so the first run refuses the wave over `MAX_WAVE` and posts nothing. It also gates the Career new-contracts modal, which cannot fire until something is posted. |
| Tue 14:00 UTC | `djstripe_sync_models Subscription && audit_subscription_status --fix` (ONE entry, `&&`) | Weekly | MUST run as a pair in that order: the audit only reads djstripe's local mirror, and a stale mirror is how a paying subscriber reads as [NO SUB]. Repoints duplicate-customer mismatches (premium kept), revokes only rows with no live subscription anywhere; sends no USER emails. Also sweeps for ORPHANED subscriptions (live sub, no user -- the account-deletion race; report-only, cancel by hand) and mails the full run report to `AUDIT_REPORT_EMAIL` (operator email, topline counts in the subject; empty setting = no email, `--no-email` skips) |
| 02:00 UTC daily | `populate_title_ids` | Daily | None |
| ~~04:00 UTC daily~~ | ~~`update_shovelware`~~ | **Folded into `nightly` (step 1)** | Do NOT create a separate entry. It shares the 04:00 slot with `nightly`, so the order between them was undefined -- which became a real fault when `recompute_clean_standings` (step 2) started reading the flags it writes. It leads the chain so its START time is unchanged, which is what `evaluate_contract_candidates` at 04:45 still depends on. |
| 03:00 UTC daily | `recalc_earn_rates` | Daily | None |
| 03:30 UTC daily | `recalc_profile_counters` | Daily | None |
| 03:45 UTC daily | `recompute_tag_covers` | Daily | Since 2026-08-31 also fills `Franchise/Company.game_count+version_count` and `Genre/Theme.game_count+player_count+avg_rating` -- the columns the Franchises/Companies/Genres browse pages FILTER on, so a browse-visible entity's counts are at most a day stale and a brand-new entity appears after this run. (Its reads are link tables + games/players/ratings; it does NOT depend on `recalc_earn_rates` -- the slot order is historical) |
| ~~05:30 UTC daily~~ | ~~`recompute_milestones`~~ | **Folded into `nightly` (step 8)** | Do NOT create a separate entry. The old 05:30 slot existed to follow `recalc_profile_counters`, but that dependency is not real: no milestone metric reads any of the four counters that job writes. |
| 04:45 UTC daily | `evaluate_contract_candidates` | Daily | Runs AFTER `update_shovelware` (04:00 -- the shovelware exclusion reads the flags): evaluates the media-density contract rule over new/changed trusted matches, auto-STAGES Tier A contracts (`is_live=False`, jobs auto-suggested, `--max-stage 150`/run in player-demand order) and maintains the ContractCandidate review/snooze queues in admin. Idempotent; `--dry-run` to preview |
| 16:30 UTC daily | `post_community_trophy_tracker` | Daily (DST-summer) | TokenKeeper sync caught up |
| 17:30 UTC daily | `post_community_trophy_tracker` | Daily (DST-winter) | TokenKeeper sync caught up |
| Weekly (Saturday 09:00 UTC) | `enrich_from_igdb --missing-or-no-match --max-minutes 60` | Weekly | None |
| Weekly (Sunday 07:00 UTC) | `enrich_from_igdb --refresh --max-minutes 90` | Weekly | None |
| ~~Weekly (Monday 08:00 UTC)~~ | ~~`send_weekly_digest`~~ | **PAUSED (2026-08)** | Parked with the non-vital emails pending the email-system rebuild. `WEEKLY_DIGEST_SEND_ENABLED` defaults to False, so the command no-ops even if the job runs. |
| 3rd of month, 00:05 UTC | `generate_monthly_recaps --finalize` | Monthly | All profile syncs for the previous month should be complete |
| ~~3rd of month, 06:00 UTC~~ | ~~`send_monthly_recap_emails`~~ | **PAUSED (2026-08)** | Monthly recap rebuild in progress. `MONTHLY_RECAP_SEND_ENABLED` defaults to False, so the command no-ops even if the job runs. Stops the in-app notification too (dispatched from inside the email loop). |

---

## Job Details

### evaluate_contract_candidates

Nightly maintenance of the contract-candidate queue (the media-density rule; see
`trophies/services/contract_candidates.py`). Auto-stages Tier A contracts (`is_live=False`,
jobs auto-suggested) under `--max-stage 150` per run in player-demand order.
`--min-players N` (default 0, no floor) holds Tier A games under N players in review until
they reach it (the summary reports the held count). Review/snooze queues live in the ContractCandidate admin. MUST run after `update_shovelware` (04:00): the
shovelware exclusion reads the flags it writes. Shovelware-flagged games (any flagged sibling
excludes the whole IGDB game) are never queued, and their uncontracted non-dismissed rows are
deleted, so a game flagged after it queued drops out on the next run; clearing the flag
(`manually_cleared`) re-admits it the run after. Idempotent; one bad row cannot abort the batch
(per-candidate savepoints). `--dry-run` previews, prune count included. Only a LIVE contract
marks a candidate `done`; staged rows wait for publish.

### refresh_profiles

- **Schedule**: Every 15 minutes (registered and live in production)
- **Command**: `python manage.py refresh_profiles`
- **What it does**: Scans all profiles and queues those whose data is stale for a PSN sync via TokenKeeper. Processes scouts first (per-scout configurable cadence, default 2h, capped at `--max-scouts` per run), then tier-based profiles: premium (6h), basic (12h), Discord-verified (12h), unregistered (7d). The command only *queues* profiles; the actual sync work happens asynchronously in the TokenKeeper worker.
- **Failing profiles**: every pass skips an `error` profile still inside its retry backoff (1h doubling to 7d, `trophies/services/sync_backoff.py`), so an account that fails on its first PSN call is no longer re-queued every 15 minutes. A last pass retries up to `ERROR_RECOVERY_PER_RUN` (10) `error` profiles **not known to be private** (`psn_history_public` still True) as soon as their backoff allows, ahead of their tier cadence: their failure was not privacy, so it is worth retrying soon. Each queued profile is queued at most once per run. See the sync-architecture Gotchas for the full reasoning.
- **Dependencies**: TokenKeeper must be running to process the queued jobs. If TokenKeeper is down, profiles will queue up but not sync.
- **Idempotency**: Fully safe to re-run. Profiles already queued or recently synced are skipped by the threshold check. Double-running causes no harm because `PSNManager.profile_refresh()` deduplicates.
- **Failure impact**: Profiles stop getting updated. Scout discovery and premium users are affected first. The site continues to serve cached data but it becomes increasingly stale.
- **Why the manual refresh control exists**: the bottom tier here is **7 days** (unlinked, not
  Discord-verified), and that is most of the hunters anyone browses. For those profiles a human asking
  is the only thing that makes them current inside a week, which is what
  `POST /api/hunters/<name>/refresh/` is for. That path passes `jump_queue=True` so it is served ahead
  of this sweep's backlog; this command must **never** pass it, or the sweep front-runs itself and the
  flag stops meaning anything (guarded by `test_the_scheduled_sweep_does_not_ask_to_jump`).

### refresh_homepage_hourly

- **Schedule**: Every hour (top of the hour)
- **Command**: `python manage.py refresh_homepage_hourly`
- **What it does**: Computes and caches the site heartbeat (the "PlatPursuit at a Glance" / "Built for Hunters" ribbon shown across all four home shells and the dashboard). Single cache key per hour: `site_heartbeat_{YYYY-MM-DD}_{HH}`. See [Homepage Services](../reference/homepage-services.md) for the data shape.
- **Dependencies**: None. Reads directly from the database.
- **Idempotency**: Fully safe to re-run. Overwrites the same cache key with fresh data.
- **Failure impact**: The ribbon falls back to the previous hour's cached data. If two consecutive hours fail, the entire ribbon silently hides itself across every home shell. This is the only homepage data source left that is invisible to dashboard module caching, so monitor it explicitly.

> **Removed: `refresh_homepage_daily`.** This command was retired when the homepage redesign collapsed onto the dashboard. There are no daily-cached "featured games / featured badges / featured checklists" sources anymore; the dashboard's Recent Platinums, Recent Badges, and Top Studios modules took their place. Disable any legacy Render Cron entry pointing at it.

> ### FOLLOW-UP: fold the remaining nightly commands into `nightly`
>
> **The badge chain is folded into `nightly`; the rest of the nightly work is not, yet.** These five still
> sit on their own Render entries, with ordering expressed as wall-clock spacing (`update_shovelware`
> left this list in 2026-09 -- it is `nightly` step 1). `evaluate_contract_candidates` (04:45) belongs on
> it too: it reads step 1's flags and is still ordered by the clock.
>
> | time (UTC) | command |
> |---|---|
> | 02:00 | `populate_title_ids` |
> | 03:00 | `recalc_earn_rates` |
> | 03:30 | `recalc_profile_counters` |
> | 03:45 | `recompute_tag_covers` |
> | 04:00 | ~~`update_shovelware`~~ (now `nightly` step 1) |
> | 05:30 | `recompute_milestones` |
>
> RESOLVED 2026-08: the example this block used -- `recompute_milestones` needing `recalc_profile_counters` -- was never a real dependency. `recalc_profile_counters` writes only `total_bronzes/silvers/golds/plats`, and no milestone metric reads any of them; the metrics read `total_trophies` and `total_completes`, whose only writers are `sync_complete` and the profile settings POST. No cron ordering can influence those. `recompute_milestones` is now step 8 of `nightly`, where its REAL dependencies (badge standings, ProfileJobXP) are written earlier in the same run and enforced by the step order rather than by wall-clock spacing.

### nightly

**This is the only nightly cron entry for the badge chain** (see the follow-up above for the six that are
still separate). It runs the badge maintenance steps in DEPENDENCY order and
replaces five separate entries (`evaluate_badges --all`, `detect_dlc_and_refresh`,
`audit_badge_coverage`).

- **Command**: `python manage.py nightly`
- **Order** (dependency, not preference):
  1. `update_shovelware` -- re-evaluates which games are flagged. FIRST so its start time matches the
     standalone 04:00 entry it replaced, which `evaluate_contract_candidates` (04:45) still assumes
  2. `recompute_clean_standings` -- rebuilds the Shovelware Free board's store from those flags, so it
     MUST follow step 1. SKIPPED entirely if step 1 failed: a half-applied catalogue would materialize a
     board from a flag set that never existed
  3. `recompute_rarity_standings` -- rebuilds the Rarity Score board's store. NO dependency on anything
     above it: it reads `Trophy.trophy_earn_rate`, PSN's own figure written during SYNC, not our
     `Trophy.earn_rate`. It sits beside the other board rebuild because they are the same kind of work,
     not because it follows one
  4. `evaluate_badges --all` -- writes the standing tables
  5. `detect_dlc_and_refresh` -- re-evaluates series whose games gained DLC (writes the same tables) AND
     rewrites `ProfileGame.progress`, dropping owners back below 100%
  6. `process_contracts --all --incremental` -- reads that progress, so it MUST follow step 5
  7. `process_challenges` -- completes Challenge squares whose contract their owner has finished, then
     refreshes Plat Calendar runs. A square completes when an `EarnedContract` row exists and step 6 is
     what creates one, so it MUST follow it
  8. `recompute_milestones` -- reads badge standings and ProfileJobXP, so it is last among the writers
  9. `rebuild_regions` -- the region drift net: rewrites trophy-list region labels and regional flags.
     Independent of the steps above. Sync and the store walk rebuild only the units they touch; concept merges,
     re-anchors and IGDB match changes move lists between units without either
     (see [trophy-list-regions.md](../architecture/trophy-list-regions.md))
  10. `resolve_title_regions` -- resumes the store walk: retries title IDs whose walk failed and walks ones
     sync never queued. Only queues bulk-queue jobs, so it costs the chain nothing; a no-op once all is walked
  11. `clearsessions` -- deletes expired sessions (see below)
  12. `audit_badge_coverage` -- read-only curator email, least urgent

  (There was a fourth, `recalc_board_entrants`, which counted the standings the first two write. It went
  with the board directories in 2026-08 -- the `BadgeSeries.entrants` / `Job.entrants` columns it
  maintained existed only so those directories could gate and sort across the catalogue, and the
  per-entity Ranks panels each do one scoped, indexed count instead.)
- **Why one entry**: the ordering used to be wall-clock spacing (04:00 and 04:30). Thirty minutes is a
  guess, and `evaluate_badges --all` walks every linked profile -- when it outgrows the gap the two
  overlap, and two processes call `recompute_standing` for the same profiles. That now takes a
  per-profile lock, so a race serializes rather than corrupting -- but two full passes over ~300,000
  profiles serializing is not a thing to leave scheduled.
- **Failure behaviour**: each step is isolated, so one failure does not cancel the rest -- with ONE exception: `clean standings` declares a dependency on `shovelware detection` (`nightly.DEPENDS_ON`) and is SKIPPED if that step failed, because rebuilding the board from a half-applied catalogue is worse than leaving last night's standing. A skip counts toward the non-zero exit -- "the DLC sweep
  failed" should not also cost you the coverage email. The command still exits NON-ZERO if any step
  failed, so the run goes red rather than green-with-an-error-in-the-logs.
- **Operator flags**: `--dry-run` lists the order, `--only '<label>'` re-runs one step after a failure
  without repeating the expensive evaluation, `--skip '<label>'` is repeatable.
- **The three drift nets (steps 6, 7 and 8)**: sync only evaluates what a sync TOUCHED, so anything
  authored after a hunter last touched the relevant game is invisible to them forever without a sweep.
  `evaluate_badges --all` has always been that net for badges; contracts, challenges and milestones had
  none. A Contract published for a game 10,000 hunters had already platinumed reached exactly zero of them
  until
  `process_contracts --all` was added here in 2026-08.
- **Adding nightly work**: add a step to `STEPS` in `core/management/commands/nightly.py`, NOT a new cron
  entry. Tests assert every step names a real command, that both drift nets are present, and that the
  order respects its two real dependencies (the DLC sweep after the evaluation whose tables it rewrites;
  contract detection after the DLC sweep, which rewrites the `ProfileGame.progress` it reads).

### evaluate_badges --all

- **Schedule**: Runs as step 4 of `nightly` (04:00 UTC). **No standalone Render entry** -- a second one would run this a second time, concurrently, over every profile.
- **Command**: `python manage.py evaluate_badges --all`
- **What it does**: Re-evaluates every live group badge for every profile and rewrites the standings from
  scratch (`UserGroupBadge`, `SeriesBadgeStanding`, `SeriesEditionStanding`, `ProfileBadgeStanding`,
  `ProfileEditionStanding`).
- **What it costs**: unchanged by the 2026-08 addition of `SeriesEditionStanding` on the CPU side (the
  per-edition figures were already computed in the loop that writes `group_progress`), but it is more
  rows WRITTEN -- one per started edition per engaged series, on top of the one per series. Bounded by
  storing only STARTED editions rather than every earnable one, which is roughly half the map on a
  two-edition series and the difference between a table that tracks engagement and one that tracks the
  catalogue.
- **Why it exists**: sync evaluates only the series a hunter TOUCHED, which is what keeps `sync_complete`
  cheap. That leaves three gaps this pass closes: a badge authored after a hunter's last sync, a stage or
  `PlatformGroup` edited by a curator, and any evaluation that failed and was swallowed by the non-fatal
  wrapper in `_job_sync_complete`. Same shape as `recalc_earn_rates`: incremental in steady state, a
  nightly recompute-from-scratch as the drift-correction net.
- **Dependencies**: TokenKeeper sync caught up, so the completion signals it reads are current.
- **Idempotency**: Fully safe to re-run — the engine is pure and the standings are a full replace.
- **Failure impact**: newly authored badges and curator edits do not reach hunters who did not touch those
  series; already-evaluated standings stay correct. Announcements are NOT sent by this path -- `evaluate_and_apply_batch`
  has no `notify` parameter at all, so silence is structural rather than a default -- and a re-run cannot
  spam Discord.

> **Removed: `update_leaderboards`.** It rebuilt the LEGACY Redis badge leaderboards (per-series earners +
> progress, total progress, total XP, community series XP) every 6 hours. Every board it fed now reads
> indexed Postgres columns written by the badge write seam -- see
> [leaderboard-system](../architecture/leaderboard-system.md). **DELETE the Render Cron entry when the rebuild
> branch deploys.** Not merely disable, and not harmless: the command FILE is deleted, so the entry now
> fails with `Unknown command: update_leaderboards` every 6 hours and will alert.

### detect_dlc_and_refresh

- **Schedule**: Runs as step 5 of `nightly`. **No standalone Render entry.**
- **Command**: `python manage.py detect_dlc_and_refresh`
- **What it does**: Detects games that gained **new DLC** since the last run -- a new `TrophyGroup` on a game that already existed before the scan window (a brand-new game's groups are all created together with none predating it, so it is ignored). New DLC can drop earners below 100%, so for each affected concept the command re-evaluates the **whole badge series** it belongs to, across every live edition, via `badge_apply.evaluate_and_apply_batch` over every profile that has played a game in the series. Awards and revokes both fall out of that: DLC can newly qualify a hunter as easily as it lapses one. The batch entry point takes no `notify` parameter, so an automated sweep is silent by construction. It **also recomputes every owner's completion %** for the affected games: DLC grows the trophy total, leaving each owner's stored `ProfileGame.progress` (a PSN-reported, grade-weighted value) overstated until they re-sync. The recompute is a bounded DB-side `progress = round(earned_trophies_count / new_total * 100)` UPDATE per game (whale-safe; no per-row iteration). It is a count-based approximation of PSN's grade-weighted %, but **exact at the 100%->below boundary** (the visible "falsely completed" bug) since new DLC trophies are unearned by all -- only the denominator moved; PSN restores the exact value on each owner's next sync. Uses a Redis watermark (`dlc_detection:last_run`); `--since <iso>` overrides it, `--dry-run` reports affected series + games without writing or advancing the watermark.
- **Dependencies**: TokenKeeper sync should be reasonably current (a game's new DLC TrophyGroup is created during sync, which is what this detects).
- **Idempotency**: Safe to re-run. Re-refreshing a series is idempotent (it re-evaluates from current state). If the watermark is lost (Redis flush), it falls back to a 3-day lookback and re-scans -- harmless.
- **Failure impact**: Badge series with new DLC stay un-refreshed until the next run, so a few earners may show a stale (still-earned) badge tier they've technically lapsed. Per-series failures are caught and logged without blocking the others.
- **Lapse behavior**: holds are binary in the current engine -- a revoke DELETES the `UserGroupBadge` row. There is no maintenance state.

### process_contracts --all --incremental

- **Schedule**: Runs as step 6 of `nightly`. **No standalone Render entry.**
- **Command**: `python manage.py process_contracts --all --incremental` (see `core/management/commands/nightly.py` STEPS -- it passes `incremental`, which sweeps only Contracts changed since the last run plus a forced FULL pass weekly)
- **What it does**: Re-runs Contract reach-detection against every eligible profile's CURRENT
  `ProfileGame` / `EarnedTrophy` state and stamps `EarnedContract.*_reached_at`, making the reward
  claimable. Detection only: it grants NO XP, because banking a reward stays a deliberate user action.
- **Why it must be scheduled**: `sync_complete` only detects contracts for the games that CHANGED on that
  sync, and the fingerprint fast path touches nothing at all. So a Contract published after a hunter
  already completed its game is never detected by any automatic path. This is that path.
- **Ordering**: after `detect_dlc_and_refresh`, which rewrites `ProfileGame.progress` for games that
  gained DLC. Running it first would stamp reaches the DLC sweep immediately invalidates.
- **Not the only way in**: `process_contracts --contract <slug>` sweeps ONE live Contract across every
  candidate immediately, for the moment a Contract is published or a re-key has just revoked credit.
  It deliberately IGNORES the incremental filter (a Contract's `updated_at` does not move when its
  igdb-derived membership changes, so that filter would hide exactly the case you ran it for) and
  never writes the watermark. Staff-run; do NOT add it to the nightly -- `--all` already covers it.
- **Whale-safety**: for each live Contract it first narrows to the profiles that actually completed a
  member game (a couple of bounded queries), then runs detection for just those candidates. It never
  scans the whole userbase per Contract.
- **Ad hoc**: `--user <psn_username>` for one account, `--dry-run` to preview. Worth running by hand
  right after publishing a Contract if you do not want to wait for the nightly.
- **Two watermarks, two questions** (Redis, both written by `_set_watermark`):

  | Key | Answers | Advances |
  |-----|---------|----------|
  | `contract_detection:last_run` | *Where does this incremental pass start?* (`updated_at__gt`, less `CURSOR_GRACE`) | every incremental run, including a quiet one |
  | `contract_detection:last_full_run` | *Has 7 days passed, so a FULL pass is due?* (`FULL_SWEEP_INTERVAL`) | only on a run that actually was full (which advances the cursor too) |

  A full pass is also forced when **either** key is missing or unreadable, which is the safe direction:
  a watermark nobody can read must mean "sweep everything", never "nothing has changed".

  Neither advances on `--dry-run` (which promises to write nothing, and a watermark is a write), on
  `--contract <slug>` or `--user` (neither has covered the catalogue, so neither may claim to have),
  or on a run that finds no live Contracts at all and returns early.

  **Gotcha — these are not interchangeable, and conflating them is silent.** The scoping filter used
  to read `last_full_run`, so every incremental run re-swept the whole window since the last FULL
  pass rather than since the last run, while `last_run` was written by every run and read by nobody.
  Publishing in waves of 150 and sweeping after each one reported `incremental (150 changed)`, then
  300, then 450, then 600 -- each run redoing its predecessor's work and reporting the redo as
  change. Nothing was lost (the mode only ever ADDS stamps) and it self-corrected every 7 days when
  the forced full pass moved the stamp, which is exactly why it read as a busy catalogue for a month.
  A growing "changed" count with no publishing behind it is the symptom to watch for.
- **The watermark is stamped with the run's START time**, not its end, so a Contract published by a
  curator while the sweep is mid-flight falls after the cursor and is picked up next run instead of
  being recorded as already swept. The cursor is then read back with a 1-minute lookback
  (`CURSOR_GRACE`) to cover the remaining sliver: `updated_at` is stamped in Python, so it always
  predates the instant the row's transaction commits and becomes visible to the sweep, and a publish
  that commits just after the cursor would otherwise be skipped until the weekly pass.

### process_challenges

- **Schedule**: Runs in `nightly`, immediately after `process_contracts`. **No standalone Render entry.**
- **Command**: `python manage.py process_challenges`
- **What it does**: two phases, squares then the Calendar. A phase that finds nothing never skips the other, and one bad square or Calendar run is logged and skipped; an error outside those per-item loops still ends the command.
  1. **Square sweep**: completes A-Z / Job Coverage squares whose contract their owner has now finished.
     It stamps the SLOT (`is_completed`, `completed_at`, `completed_via='live'`) and never the Contract, and
     grants no XP. Each square is contained, so one bad row does not end the sweep.
  2. **Plat Calendar phase**: refreshes unfinished Calendar runs whose owner's `Profile.total_plats`
     differs from the run's `calendar_plats_seen` watermark, filling newly covered days and finishing a
     run at 365 shovelware-free days. Each run is contained.
- **Why it must be scheduled**: the sync hook only sees what a sync touched, so a square goes unfinished
  forever whenever the `EarnedContract` row was written off the sync path -- by the nightly sweep above, by
  a staff `process_contracts --contract`, or by a re-earn after a reconcile. Most commonly: the contract was
  published after the hunter finished the game and they have not synced since.
- **Ordering**: it MUST follow `process_contracts`. A square completes when an `EarnedContract` row exists,
  and that step is what creates one -- run first, this would sweep yesterday's rows and report nothing to do
  on precisely the night a contract went live. (The Calendar phase reads platinums only; it sits there
  because it shares the command.)
- **The square sweep has no watermark**, unlike `process_contracts`, and deliberately: a square NAMES its own contract, so the
  question is one query over filled unfinished squares (26 rows for a letter run, one per job for a jobs
  run). It scales with runs in flight, not with the userbase, so there is nothing to ration and a cursor
  would only create a way to miss something.
- **Ad hoc**: `--user <psn_username>` for one account (both phases; in the Calendar phase it refreshes all
  of that hunter's Calendar runs, ignoring the watermark), `--dry-run` to preview both phases,
  `--only slots` / `--only calendar` to run one phase, and `--all-calendars` to refresh every Calendar run
  ignoring the watermark.
- **A shovelware reclassification moves no watermark**, so the nightly Calendar phase cannot see it: an
  un-flagged game's day fills only on that hunter's next platinum. After a bulk reclassification run
  `process_challenges --all-calendars` by hand.
- **Un-publishing a contract does NOT strand a square that already holds it.** Neither detector reads
  `Contract.is_live` -- both ask only whether an `EarnedContract` row exists -- and un-publishing does not
  take a reached stamp back, so a square assigned while its contract was live still completes afterwards
  (pinned by `test_a_draft_contract_still_completes_a_square_it_already_occupies`). The narrow case neither
  detector covers is the other order: a contract un-published *before* the hunter's completion was ever
  detected, where no stamp was ever written and there is nothing to find. Completion is sticky in the far
  direction too -- a revoke cannot un-complete a finished square.

### announce_contracts

- **Schedule**: Daily, after `nightly` has finished (so a wave published by a curator during the day
  and a wave made claimable overnight both land in one post). **Silent when there is nothing new**,
  which is most days -- publishing happens in bursts.
- **Command**: `python manage.py announce_contracts`
- **What it does**: Posts newly published Contracts to Discord (`DISCORD_PLATINUM_WEBHOOK_URL`),
  grouped by JOB rather than listed flat, with a link to the board with the Latest filter applied.
- **What counts as "new"**: `is_live=True` AND `went_live_at` stamped AND `announced_at` null. That
  triple answers the admin-review question structurally: a staged or review-queued candidate is
  `is_live=False`, so it has no `went_live_at` and can never reach the announcer. **Publishing is
  the only act that makes a contract announceable**, which puts the editorial gate where it belongs.
- **The launch set is NOT excluded for free.** This said the ~1,000 badge-derived contracts carry a
  NULL `went_live_at` because they predate the column; checked against prod on 2026-09-10, they do
  not -- they carry real stamps. So the first run after cutover meets all of them and refuses the
  wave over `MAX_WAVE`, and **`announce_contracts --baseline` is a required cutover step**, not the
  optional insurance the deploy notes called it. What keeps the set quiet afterwards is
  `Contract.save()` stamping only on the TRANSITION to live -- under the older "live and unstamped"
  rule, a curator editing a launch-era contract republished it.
- **Channel**: `DISCORD_CONTRACTS_WEBHOOK_URL`, falling back to `DISCORD_PLATINUM_WEBHOOK_URL`
  when unset (the success line says which it used). `--test-webhook` still overrides both.
- **Idempotency**: a COLUMN (`Contract.announced_at`), stamped by a confirmed 2xx **and by
  `--baseline`** -- it records that the row was settled, not that anyone was told. A failed
  post leaves the whole wave pending for the next run; a second run in the same window is silent. A
  column rather than a Redis watermark deliberately: a lost watermark re-announces everything behind
  it, and one that runs ahead silently swallows a wave.
- **Settled is not posted**: `--baseline` stamps `announced_at` as well, because it settles the row
  for that idempotency -- it just settles it by deciding not to post. `announcement_posted` is set
  only by a real post, and the Career new-contracts modal reads it, so a baselined backlog is never
  announced to a reader who was never told about it.
- **The wave-size guard**: refuses a wave over `MAX_WAVE` (40) without `--force`. A legitimate wave
  is 10-30; far past that means a bulk publish (a staff sweep over hundreds of staged candidates in
  one changelist action), and the post would be a wall. The operator's answer is `--baseline`
  (record the backlog as already known, posting nothing) or `--limit N` to trickle. `--dry-run` and
  `--test-webhook` are exempt: inspecting an oversized wave is how you decide between those two.
- **The post's link widens when the wave has aged out.** `announced_at` and the 14-day Latest
  window answer different questions and share no floor, so a long webhook outage or a `--limit`
  trickle can produce a legitimate post about contracts already outside the window. The link only
  filters the board to Latest when the WHOLE wave is still inside it.
- **Embed size is enforced against the assembled string**, not approximated by the line caps: over
  Discord's 4096 limit the POST 400s, the wave is never stamped, and the identical wave then fails
  identically every night until someone runs `--limit` by hand.
- **Ad hoc**: `--dry-run` prints the payload and writes nothing; `--test-webhook` posts to
  `DISCORD_TEST_WEBHOOK_URL` and deliberately does NOT stamp, so a preview cannot consume a wave.
- **Failure impact**: the community is not told about a wave, **and no hunter sees the Career
  new-contracts modal** -- it is gated on a POSTED announcement, so a red or unregistered cron
  means that modal never fires for anybody. The board is unaffected: its Latest chip and New
  marker read `went_live_at`.

### process_art_reveals

- **Schedule**: Every 15 minutes, but only needs to run while a Badge Art Reveal event is live. Safe to leave registered year-round (it no-ops when nothing is active).
- **Command**: `python manage.py process_art_reveals`
- **What it does**: For each live `ArtRevealEvent`, recounts community badge-platinums (since the event's `started_at`, on non-shovelware badge-covered games) via `reconcile_event`, stores the count on `last_platinum_count`, and releases any items whose threshold has been crossed (copying their artwork onto the badge so it goes live). See [Badge Art Reveal](../features/badge-art-reveal.md).
- **Dependencies**: None. Reads directly from the database. Sync being caught up makes the count fresher but isn't required.
- **Idempotency**: Fully safe to re-run. It reconciles the released set to the current count each run (forward-only), and the event row is locked so overlapping runs can't double-release. A missed run self-heals on the next.
- **Failure impact**: Artwork reveals lag behind the true community count until the next successful run; the banner/page show the last stored count. No data loss.

### process_scheduled_notifications — PAUSED (2026-08)

> Paused on Render while the notification system is [hidden pending rebuild](../architecture/notification-system.md). This was the only outbound delivery path still live, and with the staff compose UI unrouted nothing new can be scheduled anyway — but the job would keep delivering rows already queued. The command and its schedule are otherwise unchanged; un-pausing is a dashboard toggle.

- **Schedule**: Every hour
- **Command**: `python manage.py process_scheduled_notifications`
- **What it does**: Finds all `ScheduledNotification` records with status `pending` and `scheduled_at <= now`, then delivers them to their target audience (all users, premium tiers, Discord-verified, or individual users). Uses `select_for_update(skip_locked=True)` to prevent double-processing.
- **Dependencies**: None. Staff schedule notifications through the admin UI; this command just delivers them when they are due.
- **Idempotency**: Safe to re-run. The `skip_locked` and status transition (`pending` to `processing` to `sent`) prevent double delivery. Already-sent notifications are ignored.
- **Failure impact**: Scheduled announcements are delayed until the next successful run. Failed individual notifications are marked with `failed` status for admin visibility.

### clearsessions

- **Schedule**: Runs as step 11 of `nightly`. **No standalone Render entry.**
- **Command**: `python manage.py clearsessions` (Django's own, not ours)
- **What it does**: Deletes the `django_session` rows whose `expire_date` has passed. Django never removes them by itself, so without this the table only grows. It signs nobody out: an expired session already counts as signed out. How long a session lasts: [security.md](security.md).
- **Dependencies**: None.
- **Idempotency**: Fully safe to re-run.
- **Failure impact**: Old rows stay until the next night. Nothing a visitor can see.
- **First run**: it is one `DELETE`, so it has to finish inside `DB_STATEMENT_TIMEOUT_MS` (60 seconds by default). Nothing cleared this table before 2026-12, so run it once by hand after the deploy with a longer limit: `DB_STATEMENT_TIMEOUT_MS=600000 python manage.py clearsessions`. If the limit is ever hit, nothing is deleted and the step fails every night until that is done.

### populate_title_ids

- **Schedule**: Daily (recommended)
- **Command**: `python manage.py populate_title_ids`
- **What it does**: Downloads PS4 and PS5 title ID lists from the [PlayStation Titles GitHub repository](https://github.com/andshrew/PlayStation-Titles) and upserts them into the `TitleID` table. This data is used for region detection, concept matching, and platform identification.
- **Dependencies**: Requires network access to GitHub. No internal dependencies.
- **Idempotency**: Fully safe to re-run. Uses `update_or_create` for each record, so duplicate runs produce no side effects.
- **Failure impact**: New games released since the last successful run won't have TitleID entries. This can affect region detection for newly synced games but does not break core functionality.

### ~~match_game_families~~ (removed in Phase 2.6)

**Removed**: the heuristic name/trophy-based family matcher was deleted in
Phase 2.6. `GameFamily` records are now populated automatically by the IGDB
enrichment pipeline keyed on `igdb_id` — see
[Game Family System](../features/game-family.md) for the new flow. No cron
job replaces it; linking happens inline on every match acceptance. A
one-shot backfill (`backfill_game_families_from_igdb`) exists for the
historical pass after Phase 3's rematch run.
- **Failure impact**: New cross-generation game relationships are not automatically discovered. Existing families remain intact.

### recalc_earn_rates

- **Schedule**: Daily, 03:00 UTC
- **Command**: `python manage.py recalc_earn_rates`
- **What it does**: Recomputes `Game.played_count`, the game's denormalized community stats (`plats_earned_count`, `full_completion_count`, `avg_completion`, `monthly_players_count`, `monthly_earners_count` — all from the same single ProfileGame `GROUP BY`, so they share one population/denominator with `played_count`; the last two look alike but are NOT interchangeable, `monthly_players_count` counting owners who LAUNCHED the game in 30 days and `monthly_earners_count` those who EARNED A TROPHY in it, which is the signal the Browse Games Trending sort orders by), `Game.total_earns_count` (summed from the per-trophy earned counts already in memory, so it costs no extra query), and `Trophy.earned_count` / `Trophy.earn_rate` site-wide using bulk `GROUP BY` aggregates. Processes games in chunks (default 200/chunk); Trophy rows are `bulk_update`d only when a value changed, while Game rows are refreshed every run (the seven Game stats are rewritten each pass). Hard caps wall time via `--max-minutes` (default 30) so the cron can't run away.
- **Why it exists**: These global aggregates used to be recomputed inline on every per-profile `sync_complete` job (in `psn_api_service.update_profilegame_stats`). Under concurrent sync completions that pattern fanned out into many simultaneous full-table aggregation queries, pegging DB CPU and starving the web service of capacity until containers OOM'd (May 2026 incident). Decoupling this into a single daily reconcile run was the structural fix.
- **Dependencies**: None. Read-heavy; ideally runs in a low-traffic window.
- **Idempotency**: Fully safe to re-run. Computes deltas and skips rows whose values already match. `--dry-run` reports counts without writing.
- **Failure impact**: `Trophy.earn_rate` and `Game.played_count` get up to 24 hours stale from the daily run alone. With the incremental signal updates layered on top (see [signal-driven counter updates](../architecture/data-model.md)), values stay live in steady state and the cron acts purely as a drift-correction safety net. Rerun manually if a one-day gap is unacceptable.
- **Resume cursor**: a run that exhausts `--max-minutes` stores the last fully-processed `Game.id` in `recalc_earn_rates:cursor` (see [redis-keys](../reference/redis-keys.md)); the next run resumes just past it and wraps around. Without this, a job that always hits its budget would restart at id 0 every night and never reach the tail of the catalogue. A completed pass clears the cursor; `--game-ids` and `--dry-run` leave it untouched.
- **Statement timeout**: the command raises `statement_timeout` on its own connection, so it behaves identically whichever service's shell launches it — the web service deliberately runs a 15s ceiling (`DB_STATEMENT_TIMEOUT_MS`), which would kill these chunk aggregates.
- **Gotcha — this cron is now on the render path.** The game-detail community stats row reads these six columns directly (zero queries, no cache). If this job stops running, that row silently freezes rather than erroring; if the columns were never backfilled after the migration that added them, it reads `0`. Any newly added stat on that row must be denormalized here rather than computed in the view: they used to be live per-request aggregates, and `total_earns` in particular counted EarnedTrophy across every trophy in the game, which could outlast the gunicorn worker timeout on a popular title. This is also why the resume cursor matters: an unreached game now serves `0` rather than merely stale data.

### recompute_tag_covers

- **Schedule**: Daily, 03:45 UTC
- **Command**: `python manage.py recompute_tag_covers`
- **What it does**: Materializes browse read-models across four grouping models — `Genre`, `Theme`, `Franchise`, and `Company`. (1) **`representative_game`** (all four) — the grouping's browse-tile + detail-hero cover: a CONTRACT game (curated Job-Board entry, so tiles favour recognizable titles) with a STABLE per-grouping variety shuffle (a hash of grouping+game id, so adjacent tiles differ but a tile never reshuffles between page loads), bounded to the most-recent `POOL_CAP` (50) contract members; falls back to the most-recent member with real cover art, then any most-recent member. The **franchise** cover pick additionally honors the `ConceptFranchise.is_excluded` / `is_spinoff` link flags (curated exclusions + spin-offs never provide the art), and ranks the franchise's own games first: only the members with art that sit in the fewest visible franchises of the same type are eligible, so a crossover covers a franchise only when nothing more its own has art (DS-11); companies have no such flags. (2) **`related_tags`** (Genre/Theme only) — the detail-page rail: the top-`RELATED_N` (6) OTHER same-type tags ranked by game co-occurrence (genres/themes whose games overlap this one's the most), stored as an ordered slug list. (3) **`Concept.page_player_count`** (since 2026-10-22) — distinct players across every list on the concept's game page (its trusted IGDB id's lists, trust-ungated as the page shows them, else its own), read by Browse Games cards and the Game page through `Game.page_players`, which floors it with the live list counts. `bulk_update`s only the rows whose picks changed. All four models are driven off a shared `CONFIGS` list (one config entry per model).
- **Why it exists**: All were originally per-request queries whose cost grows with the catalogue / contract-catalogue size (a correlated cover subquery per tile; a co-occurrence GROUP BY over a tag's games per detail load). Materializing them off the request path makes the pages read them O(1), so they scale regardless of how large contracts or franchises get. Slow-changing derived data → a textbook denorm/read-model (same pattern as `recalc_earn_rates`' community stats).
- **Dependencies**: None. Uses an indexed `EXISTS` on `Contract.igdb_id`; the covers are read-heavy over a bounded taxonomy (~20 genres / ~40 themes) plus the franchise/collection + company sets, but the player counts (Genre/Theme `player_count`, `Concept.page_player_count`) are full-table `COUNT(DISTINCT profile)` aggregates over ProfileGame, so the command widens its own connection's `statement_timeout` to 10 minutes (as `recalc_earn_rates` does). Watch its run time as ProfileGame grows; if it crowds the slot, the page counts can move to their own command.
- **Idempotency**: Fully safe to re-run — recomputes from scratch and the pick is stable (a re-run does not reshuffle). `--dry-run` reports how many covers would change without writing.
- **Failure impact**: Tile covers get up to 24 hours stale (they shift only as new games sync into a grouping). A brand-new genre/theme/franchise with no materialized pick yet renders the neutral glyph placeholder until the next run — never an error. Page player counts freeze at the last run; reads floor them with the live list counts (`Game.page_players`), so a new game page reads its biggest list's players rather than 0, and a concept split shortly before shows the old (higher) number until the next run.

### recalc_profile_counters

- **Schedule**: Daily, 03:30 UTC (after `recalc_earn_rates`)
- **Command**: `python manage.py recalc_profile_counters`
- **What it does**: Reconciles the four denormalized per-profile type counters (`Profile.total_bronzes`, `total_silvers`, `total_golds`, `total_plats`) against EarnedTrophy ground truth. Uses bulk `GROUP BY` aggregates with chunked processing (default 200 profiles/chunk) and a wall-clock budget (default 30 min).
- **Why it exists**: Those four counters are now maintained incrementally via `EarnedTrophy` post-save / post-delete signals (see `trophies/signals.py`). The signal path catches the common case but does not catch updates that bypass it: `bulk_create` / `bulk_update` / `queryset.update()` on `EarnedTrophy`, or signal handler exceptions. This cron is the drift-correction safety net so users never see counters drifted up or down for long.
- **Note**: `Profile.total_trophies`, `total_unearned`, and `avg_progress` are NOT recomputed here — they're filter-respecting (hide_hiddens / hide_zeros) and are recomputed on demand via `update_profile_trophy_counts()` from sync_complete and the profile settings POST.
- **Dependencies**: None. Read-heavy; off-peak window.
- **Idempotency**: Fully safe to re-run. Computes deltas and skips rows whose values already match. `--dry-run` reports counts without writing.
- **Failure impact**: The FIVE counters it reconciles drift up to 24h if signals miss something. Four are display figures (slightly off bronze/silver/gold/plat tallies). The fifth, `total_trophies_raw`, is the Trophies board's membership rule AND its tiebreak, so drift there misorders a public board and a value stuck at zero removes the hunter from it entirely. Diagnose a single profile with `verify_profile_sync`, repair with `recalc_profile_counters --profile-ids`.

### audit_badge_coverage

- **Schedule**: Runs as step 12 of `nightly`, the last one. **No standalone Render entry.**
- **Command**: `python manage.py audit_badge_coverage` (add `--always` for a daily heartbeat email even when there is nothing to report)
- **What it does**: For each badge series that tracks a franchise, collection and/or developer, checks that every non-excluded franchise-linked concept / non-spin-off collection member / developed game is covered by one of the series' stages, and lists developer series pinned to a renamed company. Emails any findings to `badge-alerts@platpursuit.com`. A gap usually means a new game shipped and needs adding to the badge (or a data error); `generate_badge_stages <series_slug> --append` adds it (or lists it for a hand edit when its origin sits in a bundle stage). See [Management Commands](management-commands.md). Logic lives in `trophies/services/badge_coverage_service.py`.
- **Developer = the studio family**: a developer series covers the tracked company plus every subsidiary below it (any depth, via `Company.parent`) and every former identity of any of them (via `Company.changed_company`). It never walks up to the parent or across to siblings. The tracked company's own NEWER identities count too, for their own credits only, so a badge pinned to an old name still works; their trees are not walked, because IGDB models a merger as both predecessors pointing at the merged company and walking down from it would sweep in the merger partner. Point the badge at the current company to cover its current family. Only `ConceptCompany.is_developer=True` credits count; publish/port/support-only credits are ignored. Each developer-side gap in the email ends with `[developed by: <family studio(s)>]` so a curator can see which subsidiary got the credit.
- **Stale developer pins are reported on their own** (`stale_developer_pins()`): any developer series whose company IGDB has since renamed or merged (`changed_company` set) is listed at the top of the email as "repoint developer from X to Y", even with zero gaps. A stale pin is what HIDES gaps: once IGDB re-parents the studios onto the new name they leave the old name's tree, their new games stop being candidates, and the audit would otherwise go quiet. A rename chain that loops in IGDB data is reported as a loop instead of a target.
  - **Lag**: the alert fires only once the rename link is written, which happens when a game crediting the OLD company is enriched or refreshed (mostly the weekly `enrich_from_igdb --refresh`) AND the new company's row already exists locally (see the [company-system](../features/company-system.md) gotcha). Expect roughly one to two weeks after a real-world rename, not the next night.
  - **It repeats nightly until the badge is repointed.** There is no acknowledge/snooze, and clearing `Company.changed_company` in admin does not stick (the next enrichment writes it back). An intentionally historical pin (e.g. a pre-merger "Square" badge you do not want widened to Square Enix + Enix) therefore alerts every night; a per-series "rename acknowledged" flag would be the fix if that case ever comes up.
- **Dependencies**: None. Read-only. More accurate after IGDB enrichment (franchise/developer + concept links) is current.
- **Idempotency**: Fully safe to re-run; pure read + email. By default sends mail only when there is a gap or a stale developer pin.
- **Failure impact**: Staff miss a day of "new game not in its badge" alerts; no data effect. Re-running catches up.

### recompute_milestones

- **Schedule**: Runs as step 8 of `nightly`. **No standalone Render entry.**
- **Command**: `python manage.py recompute_milestones`
- **What it does**: Sweeps every community-member profile (a site account OR a verified Discord link — `milestones.services.member_q`; scouts / unregistered syncs excluded), recomputing each active milestone ladder (platinums, trophies, completions, badges, Pursuer level, playtime, tenure, premium), awarding any newly-crossed tiers and writing the materialized progress read-model. Then drift-corrects every tier's `earned_count` and refreshes the cached rarity denominator (`total_hunters`). Milestones are also recomputed per-profile at the end of each PSN sync (`token_keeper` `sync_complete`); this daily sweep is the safety-net + the **only** refresh of the rarity denominator. Logic in `milestones/services.py`; see [milestones-revamp](../design/milestones-revamp.md).
- **Dependencies**: none from cron. Its real inputs (badge standings, ProfileJobXP) are written earlier in the same `nightly` run, and the profile counters it reads are written by `sync_complete`, which no cron ordering can influence. The old "schedule after `recalc_profile_counters`" line was never a real dependency.
- **Discord**: Runs WITHOUT `--reconcile-discord` (roles are kept current by the per-sync + on-link reconcile). Add `--reconcile-discord` for a periodic role safety-net (heavier — one bot call per linked profile with a role delta). **After (re)configuring a milestone's Discord `discord_role_id` on an already-earned tier, or retiring a milestone, run a one-off `python manage.py recompute_milestones --reconcile-discord`** — the per-sync path only reconciles on a *newly crossed* rung, so a config change to existing holders won't propagate on its own.
- **Idempotency**: Fully safe to re-run; already-earned rungs are never re-awarded. `--reset` (optionally `--milestone <slug>`) wipes + re-derives a ladder against changed thresholds.
- **Failure impact**: Milestone pages show yesterday's progress + a stale/absent rarity denominator until the next run; per-sync recompute still updates any actively-syncing hunter. Re-running catches up.

### recompute_clean_standings

- **Schedule**: Runs as **step 2 of `nightly`**, immediately after `update_shovelware`. **No standalone
  Render entry.** SKIPPED automatically when step 1 fails -- rebuilding the board from a half-applied
  catalogue is worse than leaving last night's board standing.
- **Command**: `python manage.py recompute_clean_standings` (`--dry-run`, `--chunk-size`,
  `--max-minutes`, `--profile-ids` for ad-hoc repair)
- **What it does**: Rebuilds `ProfileTrophyStanding` -- the store behind the **Shovelware Free** board,
  which is the DEFAULT tab at `/leaderboards/` -- by summing each linked hunter's per-game counters
  (`ProfileGame.earned_trophies_count` / `has_plat`) over games not flagged as shovelware.
  Recompute-from-scratch, so a re-flag cannot leave it behind; it skips rows whose figures are unchanged,
  so a normal night rewrites a small fraction of the table.
- **Why ProfileGame, not EarnedTrophy** (2026-11): counting trophy rows ran past the 60s
  `statement_timeout` on chunks holding whales, and since the cursor only advances on success the step
  failed on the same chunk every night. The per-game counters are the same counts at one row per game.
  If this step ever times out again, `recompute_clean_standings --dry-run` in a Render shell reproduces
  it with a full traceback, without writing or moving the cursor.
- **Why it is a batch job and must stay one**: shovelware status is a property of the GAME, so one
  re-flagged game invalidates every hunter who earned a trophy on it -- a fan-out no per-row signal can
  see. The equivalent aggregate inside a sync seam is what got `ProfileBadgeStanding`'s trophy counts
  deleted in 2026-08.
- **Dependencies**: `update_shovelware` (step 1) must have written current flags.
- **Failure impact**: The Shovelware Free board goes stale -- it keeps serving the previous run's
  figures, so hunters' standings lag rather than vanishing. A budget-capped run resumes from a cursor on
  the next run rather than restarting, so the tail is not stranded.

### recompute_rarity_standings

- **Schedule**: Runs as **step 3 of `nightly`**. **No standalone Render entry.**
- **Command**: `python manage.py recompute_rarity_standings` (`--dry-run`, `--chunk-size`,
  `--max-minutes`, `--profile-ids` for ad-hoc repair)
- **What it does**: Rebuilds `ProfileRarityStanding` -- the store behind the **Rarity Score** board --
  by summing `100 / trophy_earn_rate` over each linked hunter's 1,000 rarest BASE-GAME trophies.
  Recompute-from-scratch, so it cannot drift; it skips rows whose figures are unchanged, and a
  budget-capped run resumes from a cursor rather than restarting.
- **Why it is a batch job and must stay one**: a hunter's score depends on WHICH of their trophies are
  the rarest thousand, so one new trophy can displace another out of the scoring set and move the total
  by more than its own worth. No per-row signal can compute that without redoing the whole selection.
- **Dependencies**: **NONE** -- unlike `recompute_clean_standings` (step 2), which depends on step 1. It
  reads `Trophy.trophy_earn_rate`, PSN's figure written during SYNC, not our `Trophy.earn_rate` that
  `recalc_earn_rates` writes.
- **Note on `--chunk-size`**: it means something different here than in its sibling. That command emits
  one row per profile; this one groups by (profile, rate), and a large library spans ~1,000 distinct
  rates -- so the default is deliberately smaller.
- **Failure impact**: The Rarity Score board goes stale, serving the previous run's figures. Hunters'
  standings lag rather than vanishing.

### update_shovelware

- **Schedule**: Runs as **step 1 of `nightly`** (04:00 UTC). **No standalone Render entry** -- it had one
  in the same 04:00 slot as `nightly`, so the order between them was undefined, which became a real fault
  once `recompute_clean_standings` (step 2) started reading the flags it writes. It LEADS the chain so its
  start time is unchanged, which `evaluate_contract_candidates` (04:45) depends on.
- **Command**: `python manage.py update_shovelware`
- **What it does**: Reconciles the shovelware detection list. Builds a candidate set (currently-flagged
  concepts, concepts at or above the earn-rate threshold, concepts by blacklisted developers) and
  re-evaluates each; then releases developers who have fallen below the blacklist threshold. INCREMENTAL
  and idempotent -- it is `backfill_shovelware` that resets every auto-flagged status and rebuilds from
  scratch. Respects manual locks and flags.
- **Dependencies**: none upstream, but current earn-rate data (from recent syncs) improves accuracy. DOWNSTREAM there are two: `recompute_clean_standings` (`nightly` step 2) rebuilds the Shovelware Free board from these flags and is SKIPPED if this step fails, and `evaluate_contract_candidates` (04:45) reads them to keep flagged games out of the contract-candidate queue.
- **Idempotency**: Fully safe to re-run. The command reconciles incrementally (it is `backfill_shovelware` that resets and rebuilds from scratch). Locked and manually flagged games are preserved.
- **Failure impact**: The shovelware list becomes stale. New shovelware games are not excluded from challenge eligibility until the next successful run.

### post_community_trophy_tracker

- **Schedule**: Twice daily at **16:30 UTC** and **17:30 UTC** (both entries by design)
- **Command**: `python manage.py post_community_trophy_tracker`
- **What it does**: Computes the previous ET calendar day's community trophy stats (total trophies, platinums, ultra rares, and a weighted PP Score) for profiles with Discord linked, stores them as a `CommunityTrophyDay` row, and posts a Discord embed via `DISCORD_PLATINUM_WEBHOOK_URL`. Detects new all-time records per stat and tags the embed accordingly. See [Community Trophy Tracker](../features/community-trophy-tracker.md) for the full data flow.
- **Why two crons?**: Render schedules in UTC. 16:30 UTC = 12:30 PM EDT (summer), 17:30 UTC = 12:30 PM EST (winter). Whichever fires first at the right ET time succeeds; the other becomes a no-op via the `posted_at` idempotency gate. **This is intentional, not a duplicate config bug.**
- **Dependencies**: `refresh_profiles` should have completed at least one cycle for each tier after midnight ET so trophies earned in the final hour of the target day are synced. With the 12h Discord-verified cadence and the ~30 min sync buffer before noon ET, all eligible profiles will have synced at least once before this job runs.
- **Idempotency**: Fully safe to re-run. The `CommunityTrophyDay.posted_at` field gates against double-posts. Use `--force-repost` to override (e.g., after editing a row in the admin to fix a bad post). Use `--dry-run` to preview the embed JSON without writing to the DB or posting.
- **Failure impact**: That day's tracker post is skipped. The data is reconstructable any time later by running `python manage.py post_community_trophy_tracker --date=YYYY-MM-DD`. Records are not lost (they're computed from stored rows on every post).

### djstripe_sync_models + audit_subscription_status (the weekly pair)

- **Schedule**: Tue 14:00 UTC, as **ONE** cron entry.
- **Command**: `python manage.py djstripe_sync_models Subscription && python manage.py audit_subscription_status --fix`
> **Payload shape, worth knowing (2026-09-06).** This sync writes whatever the API returns,
> verbatim, at stripe-python's pinned version. That shape has moved: `current_period_end` now lives
> on the subscription's ITEMS, not at the top level (`plan` is still present, though deprecated and
> single-item only). Five call sites read those fields directly and failed closed when they went
> missing, revoking premium from members in a paid grace period. They now resolve through
> `SubscriptionService.subscription_period_end` / `subscription_product_id` /
> `subscription_price_id` / `subscription_charge`, which read item-first with the top-level as
> fallback, so either shape works. **Never add a sixth direct read of those keys.** If a new Stripe
> field is needed, check where it lives at the current API version first.

- **Why one entry joined by `&&`, not two entries spaced apart.** The ordering is not a preference:
  the audit reads djstripe's LOCAL MIRROR, so against a stale mirror a paying subscriber reads as
  `[NO SUB]` and `--fix` revokes them. Two entries thirty minutes apart merely HOPE the sync
  finished; `&&` guarantees the audit runs only if the sync exited 0. If the sync fails, the audit
  does not run at all, which is the correct outcome -- a skipped audit costs a week, a wrong one
  costs a subscriber.
- **Since dj-stripe 2.11 (2026-10) the sync exits non-zero if ANY object fails to sync.** Before, it
  logged the failure and exited 0. So a partial sync failure now skips that week's audit too. That is
  deliberate and the `&&` stays: a partly refreshed mirror is exactly the stale mirror described
  above. If the audit email does not arrive on a Tuesday, check this job's log first.
- **Why that slot**: clear of the entire 02:00-06:00 daily block, and clear of both weekend
  `enrich_from_igdb` runs (Sat 09:00 for up to 60 min, Sun 07:00 for up to 90 min), which are the
  only other long jobs. 14:00 UTC is mid-morning US Eastern, so the run report lands on a working
  day rather than sitting unread over a weekend.
- **It emails, and the email needs reading.** The report goes to `AUDIT_REPORT_EMAIL` with topline
  counts in the subject. ORPHANED subscriptions (a live subscription with no user -- the
  account-deletion race) are REPORT-ONLY and must be cancelled by hand, so the email is the only
  place that work surfaces.
- **Sends no USER email**, so a surprising run cannot spam subscribers.
- **First run**: consider dropping `--fix` once to read the report before anything is written.

### enrich_from_igdb (weekly retry)

- **Schedule**: Weekly, Saturday 09:00 UTC
- **Command**: `python manage.py enrich_from_igdb --missing-or-no-match --max-minutes 60`
- **What it does**: Re-runs the IGDB matching pipeline against the union of (a) concepts that have no IGDBMatch row at all and (b) concepts whose IGDBMatch row is `status='no_match'`. Oldest first by `IGDBMatch.last_synced_at` (NULLS FIRST), so concepts that were never attempted process before stale `no_match` rows. The `--max-minutes 60` cap exits the loop cleanly after 60 minutes regardless of remaining backlog, keeping Render billing predictable. New games not yet in IGDB on first sync get re-attempted on every weekly run until they appear and match. See [IGDB Integration](../architecture/igdb-integration.md#management-commands) for the full flag inventory.
- **Dependencies**: None. Pure IGDB work, no PSN dependency. Shares the distributed Redis rate limiter (3 req/sec) with any inline sync-time enrichment running concurrently.
- **Idempotency**: Fully safe to re-run. Successful matches are written via `process_match`; failed matches go through `record_no_match`, which refuses to overwrite any non-`no_match` status. Re-running mid-week (e.g., manually via web shell) only refreshes `last_synced_at` on already-tried concepts.
- **Failure impact**: The `no_match` backlog grows. No user-facing impact until the backlog gets stale enough that recently-released games take longer to enrich after their IGDB entry appears. A skipped week can be recovered by manually running the same command (no `--max-minutes` if you want to drain the full queue).

### enrich_from_igdb (weekly refresh)

- **Schedule**: Weekly, Sunday 07:00 UTC
- **Command**: `python manage.py enrich_from_igdb --refresh --max-minutes 90`
- **What it does**: Re-fetches IGDB data for already-accepted matches by `igdb_id` (no re-matching, just data refresh). Picks up new IGDB additions to existing rows: filled-in release-date status info, summary edits, new franchise/collection members, fresh time-to-beat aggregates, etc. Groups matches by `igdb_id` and fetches IGDB data once per group, then applies it to every IGDBMatch row sharing that id. PSN regional variants and PS3/PS4 separate-concept entries that point to the same IGDB game stay in lockstep (same data, same `last_synced_at`). Groups are ordered by the group's oldest match's `last_synced_at` ASC NULLS FIRST, so the staleest groups refresh first. The `--max-minutes 90` cap means a single run hits roughly 7,000-10,000 matches (IGDB rate limit allows ~120 group fetches/min); consecutive weekly runs naturally roll through the entire catalog. After this finishes, the per-platform release-date field, time-to-beat numbers, and external URLs all reflect IGDB's current state. Summary line reports "API calls saved" — the number of matches refreshed beyond the count of unique IGDB ids fetched.
- **Dependencies**: None. Pure IGDB work, no PSN dependency. Shares the distributed Redis rate limiter (3 req/sec) with the Saturday retry job — running them on different days avoids contention.
- **Idempotency**: Fully safe to re-run. `IGDBService.refresh_match` writes the same fields the original enrichment wrote; calling it twice in a row produces the same data. The oldest-group-first ordering means a manually-triggered mid-week run pushes the next week's automatic run forward by however many groups it processed (no double work).
- **Failure impact**: IGDB-side data slowly ages. No user-facing impact for several weeks (IGDB metadata changes slowly), but eventually new franchise relationships, time-to-beat updates, and release-date status data won't surface in PlatPursuit. A skipped week is recovered automatically on the next run since the queue rolls forward.
- **One-time backfill**: After deploying changes that broaden the IGDB query (new fields requested), run `enrich_from_igdb --refresh` **without** `--max-minutes` from the web shell to drain the entire catalog in one pass (1-2 hours typical). The weekly cron then keeps things fresh from there.

### generate_monthly_recaps

- **Schedule**: 3rd of month at 00:05 UTC
- **Command**: `python manage.py generate_monthly_recaps --finalize`
- **What it does**: Generates monthly recap data for all profiles that had trophy activity in the previous month. The `--finalize` flag marks recaps as immutable after generation, which is a prerequisite for the email command. Defaults to the previous month automatically (so a run on March 3rd generates February recaps).
- **Dependencies**: Profile syncs for the previous month should be complete. Running on the 3rd gives two days of buffer for end-of-month syncs to finish.
- **Idempotency**: Safe to re-run. Uses `get_or_generate_recap()` which returns existing recaps if already generated. The finalize step is also idempotent (already-finalized recaps are skipped).
- **Failure impact**: Recap emails cannot be sent (they require finalized recaps). Users cannot view their monthly recap page until recaps are generated.

### send_weekly_digest — PAUSED (2026-08)

Parked with the rest of the non-vital emails pending the email-system rebuild (only auth,
billing, fundraiser, and the membership welcome emails still send). `WEEKLY_DIGEST_SEND_ENABLED`
defaults to False so the command fails safe if the cron fires; suspend the Render cron itself
at the next deploy (see the prod deploy checklist).

- **Schedule**: Monday at 08:00 UTC
- **Command**: `python manage.py send_weekly_digest`
- **What it does**: Sends the "This Week in PlatPursuit" community newsletter to all linked profiles. Community-focused content: site-wide stats (trophies, platinums, active hunters, reviews, new signups), top 5 most-platted games, review of the week. Condensed personal section: trophy contribution with percentage, challenge progress with weekly deltas, badge updates. Community data is pre-fetched once per batch to avoid redundant queries.
- **Dependencies**: None. Reads trophy, challenge, badge, and review data directly from the database.
- **Idempotency**: Safe to re-run. Uses `EmailLog` deduplication with a 6-day window. Profiles that already received a digest within the past 6 days are skipped. Use `--force` to bypass the dedup check.
- **Failure impact**: Users don't receive their weekly digest. No data loss. Can be retried on Tuesday by re-running the command.
- **Smart suppression**: Only suppressed if the community itself had zero activity (e.g., site downtime). The newsletter is community-focused, so it has value even when an individual user had a quiet week.

### send_monthly_recap_emails

- **Schedule**: 3rd of month at 06:00 UTC
- **Command**: `python manage.py send_monthly_recap_emails`
- **What it does**: Finds all finalized recaps for the previous month that haven't had emails sent yet, and sends personalized HTML emails plus in-app notifications. Respects email opt-out preferences (in-app notifications are sent regardless). Processes in batches of 100 by default.
- **Dependencies**: `generate_monthly_recaps --finalize` **must** have completed successfully. The 6-hour gap between recap generation (00:05) and email sending (06:00) provides ample buffer.
- **Idempotency**: Safe to re-run. Each recap tracks `email_sent` and `notification_sent` booleans, so already-sent recaps are skipped. Use `--force` to intentionally resend.
- **Failure impact**: Users don't receive their monthly recap email or notification. They can still access recaps directly through the website. Failed sends can be retried by re-running the command.

---

## Long-Running Processes

These are not cron jobs but continuously running worker processes that cron jobs depend on.

### TokenKeeper

- **Command**: `python manage.py start_token_keeper`
- **Deployment**: Runs as a separate Render worker service (see `docker-compose.yml` for the local equivalent)
- **What it does**: Manages PSN API tokens and processes the sync job queue. When `refresh_profiles` queues a profile for sync, TokenKeeper picks it up, authenticates with PSN, and syncs trophies, badges, challenges, and gamification data.
- **Failure impact**: All profile syncing stops. The site continues to serve existing data but nothing updates. The `refresh_profiles` cron will keep queuing profiles, which will be processed once TokenKeeper recovers.

---

## Timing Dependencies

The following diagram shows ordering constraints between jobs. Jobs on the same line have no ordering dependency on each other.

```
                    CONTINUOUS
                    ----------
                    TokenKeeper (always running)
                        ^
                        |  (queues jobs for)
                        |
    EVERY 30 MIN ──── refresh_profiles


    HOURLY ─────────── refresh_homepage_hourly
                        process_scheduled_notifications




    DAILY ──────────── populate_title_ids
                            |
                            v
                        update_shovelware
                        post_community_trophy_tracker (16:30 + 17:30 UTC, DST safety net)


    WEEKLY ─────────── enrich_from_igdb --missing-or-no-match --max-minutes 60  [Saturday 09:00 UTC]
                        enrich_from_igdb --refresh --max-minutes 90   [Sunday 07:00 UTC]
                        send_weekly_digest                  [Monday 08:00 UTC]


    MONTHLY (3rd) ──── generate_monthly_recaps --finalize   [00:05 UTC]
                            |
                            v  (requires finalized recaps)
                        send_monthly_recap_emails            [06:00 UTC]
```

Key ordering rules:

1. `refresh_profiles` depends on TokenKeeper being alive to process queued syncs.
2. `send_monthly_recap_emails` **must** run after `generate_monthly_recaps --finalize`. The 6-hour gap (00:05 to 06:00) on the 3rd of each month ensures this.
3. `send_weekly_digest` runs Monday morning, covering the previous ISO week (Monday to Sunday).
4. `evaluate_contract_candidates` (04:45) must follow `update_shovelware` (04:00) -- the shovelware exclusion reads the flags it writes.
5. All other jobs are independent and can run in any order relative to each other.

---

## Monitoring

### Checking if a job ran

There is no centralized cron job monitoring dashboard. Use these approaches to verify job execution:

- **Render dashboard**: Each cron job shows its last run time and exit status in the Render Cron Jobs panel. Check the job's log output for success/error messages.
- **Redis cache keys**: For cache-warming jobs (`refresh_homepage_hourly`), you can verify freshness by checking the cache key timestamps:
  - `python manage.py redis_admin --flush-index` lists current index cache keys (use with caution, this flushes them)
  - Leaderboard keys include a `_refresh_time` companion key (e.g., `lb_total_progress_refresh_time`) storing an ISO timestamp
- **Database records**: For monthly recap jobs, check `MonthlyRecap.email_sent`, `email_sent_at`, `notification_sent`, `notification_sent_at` fields.
- **Django admin**: `ScheduledNotification` records show `status` (`sent`/`failed`/`pending`) and `processed_at` timestamps.

### Detecting failures

- **Missing site heartbeat ribbon**: If the "PlatPursuit at a Glance" ribbon disappears from every home shell, `refresh_homepage_hourly` has been failing for at least two consecutive hours (the partial silently hides when both the current and fallback buckets are empty). Check the Render cron logs.
- **Leaderboard staleness**: Each leaderboard page shows a "Last updated" timestamp sourced from the `_refresh_time` cache key.
- **Sync queue backlog**: If profiles are not updating, check the TokenKeeper stats via `redis_admin` or the token monitoring admin page (`/monitoring/tokens/`).
- **Missing recap emails**: On the 3rd-4th of each month, spot-check that recap emails were sent by querying `MonthlyRecap.objects.filter(email_sent=False, is_finalized=True)`.
- **Premium tenure milestones**: Now the `premium_months` ladder in the milestones app — if a subscriber reports a missing tier, run `recompute_milestones --profile <psn_username>`.

### Manual re-runs

Every cron job can be re-run manually at any time. All jobs are idempotent (safe to double-run). For jobs with `--dry-run` support, always preview first:

```bash
python manage.py <command> --dry-run    # preview
python manage.py <command>              # execute
```

---

## Related Docs

- [Management Commands](management-commands.md): Full reference for all 65+ management commands
- [Token Keeper](../architecture/token-keeper.md): Architecture of the PSN sync worker
- [Monthly Recap](../features/monthly-recap.md): Recap generation and delivery pipeline
- [Notification System](../architecture/notification-system.md): Scheduled notification delivery
- [Badge System](../architecture/badge-system.md): Badge evaluation and leaderboard computation
