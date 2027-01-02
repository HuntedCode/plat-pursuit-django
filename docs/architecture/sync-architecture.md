# PSN Sync Architecture: Fingerprint-Based Unified Sync

This document describes how the PSN sync pipeline reconciles a profile's local DB state against PlayStation Network on every sync, using a cheap "fingerprint" check to skip expensive work when nothing has changed and falling through to a full reconciliation walk when it has. It also captures the design rationale: why this shape was chosen over the older split (separate initial-sync, follow-up-refresh, and gated health-check flows).

For the operational view of the worker / queue / token system that runs the sync, see [token-keeper.md](token-keeper.md).

---

## Background: What This Replaced

Before this redesign the sync pipeline had three structurally separate flows:

1. **Initial sync** (`PSNManager.initial_sync` → `_job_sync_trophy_titles`): full walk of `trophy_titles`, queue everything.
2. **Follow-up refresh** (`PSNManager.profile_refresh` → `_job_profile_refresh`): paginate `trophy_titles` with an early-exit on `last_updated_datetime > last_synced`.
3. **Health check** (inside `_job_sync_complete`): gated on `summary_total != tracked_trophies + total_hiddens`. When the gate tripped, walked `trophy_titles` AGAIN to identify drift and queue re-syncs.

Three problems fell out of that shape:

**Problem 1: Visibility-only toggles were invisible to the gate.** PSN's `trophy_summary` endpoint reports total earned trophies *including hidden ones*. So when a user hid or unhid a game on PSN, `summary_total` did not change. The old health-check gate compared `summary_total` to `tracked_trophies + total_hiddens` and never tripped on a pure visibility flip. Hide/unhide changes were reconciled only as a side effect of the gate tripping for some other reason (typically: the user earned a new trophy). A user who toggled visibility without earning anything afterward saw stale state on their profile until their next trophy.

**Problem 2: When the gate did trip, the system paginated twice.** The follow-up refresh paginated `trophy_titles` once with an early exit. Then `sync_complete` paginated again with no early exit. Same endpoint, overlapping data, two round-trips.

**Problem 3: `last_synced` was load-bearing for sync internals.** Drift in `last_synced`, manual admin adjustments, or an interrupted sync that never updated `last_synced` all degraded correctness in subtle ways. The system had no self-healing path; it trusted that the timestamp was correct.

Those three problems shared a root cause: the system used `last_synced` and trophy-count totals as proxies for "does the DB match PSN?" but neither proxy was fully reliable. The fix was to replace the proxy with a direct check on every sync.

---

## The Fingerprint

The PSN side of the wall exposes two cheap signals that, together, characterize the state of a user's library:

| Signal | Source | Cost | Captures |
|---|---|---|---|
| Total earned trophies (by type) | `trophy_summary` endpoint | 1 API call | All trophy earnings, regardless of hidden status |
| Visible game count | `trophy_titles` endpoint, `totalItemCount` field on any page response | 1 API call (page 1, any size) | The size of the user's non-hidden game set |

We define the **PSN fingerprint** as `(earned_bronze, earned_silver, earned_gold, earned_platinum, visible_game_count)`.

The corresponding **DB fingerprint**:

```python
psn_fingerprint = (
    summary.earned_trophies.bronze,
    summary.earned_trophies.silver,
    summary.earned_trophies.gold,
    summary.earned_trophies.platinum,
    trophy_titles_iterator._total_item_count,  # set after first fetch
)

db_fingerprint = (
    profile.total_bronzes,
    profile.total_silvers,
    profile.total_golds,
    profile.total_plats,
    ProfileGame.objects.filter(profile=profile, user_hidden=False).count(),
)
```

If they match, the DB and PSN agree on every dimension we can cheaply observe. The user has not earned trophies, has not toggled visibility, and the game count is consistent. We can skip the full pagination walk.

If they differ, something has changed. We walk to figure out what.

### What the fingerprint cannot catch

A **symmetric swap**: user hides game A (with N trophies of types T) and unhides game B (with the same N trophies of the same types T) in the same window, with no other activity. Trophy totals stay the same, visible game count stays the same, fingerprints match, drift goes undetected.

This is rare in practice. Two games with identical trophy breakdowns being toggled in the same sync window is a narrow case. We accept the gap. Any normal trophy earning afterward heals it automatically because the fingerprint will mismatch on the next sync. A weekly safety-net cron was originally planned for this but dropped as not worth the cron clutter for an edge case this narrow.

---

## Unified Flow

The new flow has one orchestrator path. `profile_refresh` keeps its name. `sync_trophy_titles` (the initial-sync orchestrator) is retired; the unified `profile_refresh` handles both first-time and follow-up syncs. Whether the DB starts empty or partially populated is no longer a code-branch decision. It just shows up as a larger fingerprint mismatch.

### Sequence

```
PSNManager.profile_refresh(profile)         # cron or admin trigger
  └─ assign_job('sync_profile_data')        # fetches level/avatar/region (unchanged)
  └─ assign_job('profile_refresh')          # the unified orchestrator

_job_profile_refresh(profile_id):
  1. Fetch trophy_summary                   # 1 API call
  2. Compute psn_fingerprint and db_fingerprint
  3. If matched:
        - Bypass walk
        - Set sync_progress_target to 0
        - Schedule sync_complete via pending_sync_complete
  4. If mismatched:
        - Walk trophy_titles fully (pagination)
        - Build psn_visible_set (np_communication_ids)
        - For each title:
            - Create/update Game and ProfileGame (existing helpers)
            - Compare PSN earned count vs DB; if drift, mark for sync_trophies
            - If PSN's defined total is bigger than the Trophy rows we hold
              (PsnApiService.needs_list_refetch, once a day per game), mark
              for both sync_trophy_groups and sync_trophies
            - Track concept resolution needs (sync_title_id) inline
        - After walk:
            - Bulk-update ProfileGame.user_hidden and EarnedTrophy.user_hidden
              based on psn_visible_set vs db_visible_set diff
            - Set sync_progress_target accurately
            - Queue sync_trophy_groups, sync_trophies, sync_title_id as needed
            - Decide bulk_priority routing based on total job count
  5. Set sync_orchestrator_pending and pending_sync_complete (existing mechanism)
  6. Return; per-game jobs run on their queues; sync_complete fires when they finish

_job_sync_complete(profile_id, ...):
  Pure finalization (the health check is now upstream, in profile_refresh):
  1. Orphan-concept reconciliation: mint stub Concepts for any Game on this
     profile with concept=NULL (catches modern games omitted from PSN
     title_stats, where sync_title_id never queued). Pure DB work, no PSN
     calls. Runs before the IGDB drain so the new stubs ride along.
  2. Drain deferred IGDB enrichments
  3. Recompute total_hiddens from authoritative DB state
  3b. TrophyGroup/Trophy completeness + orphan self-heal (each gated by its own
      6h Redis cooldown): re-queue per-game sync jobs for games that are
      missing all Trophy records, missing all TrophyGroup records, OR whose
      Trophy rows reference a trophy_group_id with no matching TrophyGroup row
      (orphaned/missing DLC groups while the trophies survive). When a group
      gap is found, the sync_trophy_groups re-queue is expanded to ALL games
      sharing the detected game's concept (stacked/regional siblings tend to
      gain the same DLC, and an unpopular sibling may have no active syncer to
      catch it). Finding work resets the profile to 'syncing' and re-enters
      per-game jobs via pending_sync_complete. For a catalog-wide refresh
      outside the sync path, see the `resync_trophy_groups` command.
  4. update_profile_games (with hide_hiddens fix)
  5. update_profile_trophy_counts
  6. Badge eval, contracts, milestones (unchanged)
  7. Deferred notifications (unchanged)
  8. Cache invalidation (unchanged)
  9. set_sync_status('synced'), update last_synced
```

Note: `sync_complete` retains its mismatch-retry capability for individual games. If `sync_trophies` for a game fails to converge, the existing `MAX_MISMATCH_RETRIES = 3` budget per game per 24h still applies. This is preserved by re-queueing through the same `pending_sync_complete` mechanism.

---

## Fast-Path vs Slow-Path

| Path | When | Cost | What runs |
|---|---|---|---|
| Fast | Fingerprints match | 2 PSN API calls (`trophy_summary` + page 1 of `trophy_titles`) | Skip the walk. Skip per-game queueing. Sync_complete still runs (drains IGDB, recomputes stats, runs badges, invalidates caches). |
| Slow | Fingerprints mismatch | Full pagination of `trophy_titles` (~25 calls for 10k-game whales) plus per-game work as detected | Full reconciliation: trophy drift, new games, hide/unhide flips, concept resolution. |

The fast path is the common case for users syncing more often than they earn trophies. For a typical user who syncs every 12 hours and earns trophies a few times a week, most syncs are fast-path. For whales who earn frequently, every sync mismatches and walks; this is the same cost they pay today, just consolidated into one walk instead of potentially two.

**Stat consistency on fast path.** The fingerprint can match while the user has toggled a profile setting like `hide_hiddens`, which changes the filter that `update_profile_games` and `update_profile_trophy_counts` apply. To handle this without extra logic on the fast path, both stat updaters are called from `sync_complete` (which runs after both paths) rather than from the orchestrator job. This makes stat refresh canonical at the end of every sync, regardless of which path got us there.

---

## Walk Semantics

The walk paginates `trophy_titles` newest-to-oldest (PSN's natural order, sorted by `last_updated_datetime` descending). We always walk the full list when the fingerprint mismatches; the early-exit on `last_updated_datetime > last_synced` is removed because:

- Trophy-count drift on an old game is detectable per-title regardless of timestamp ordering.
- Visibility flips don't bump `last_updated_datetime`, so the early-exit can miss them.
- The new fingerprint check at the top of the flow is the cheap path; once we've decided to walk, walking fully is structurally simpler and not measurably more expensive than walking with a mid-loop early-exit.

During the walk, we collect three things:

1. **Per-title state for ProfileGame upsert** (existing logic).
2. **The set of np_communication_ids returned** (the PSN-visible-game set).
3. **Games whose PSN earned count differs from DB earned count** (for sync_trophies queueing).

After the walk completes, we bulk-update visibility:

```python
psn_visible_ids = {t.np_communication_id for t in walked_titles}
db_visible_ids = set(ProfileGame.objects.filter(
    profile=profile, user_hidden=False
).values_list('game__np_communication_id', flat=True))

newly_hidden = db_visible_ids - psn_visible_ids
newly_unhidden = psn_visible_ids - db_visible_ids
```

Then bulk-flip `ProfileGame.user_hidden` and `EarnedTrophy.user_hidden` for each set. This replaces the existing gated logic at `token_keeper.py:1390-1421` and removes the dependency on `current_tracked_games` shrinking-set bookkeeping inside the walk.

---

## Field Changes

| Field | Before | After |
|---|---|---|
| `Profile.last_synced` | Used for sync internal gating (cooldown, refresh threshold, early-exit) | Used only for cooldowns, refresh-tier thresholds, sort/index. Sync internals no longer read it for gating logic. PSN outage recovery still backdates it `-10 days` so the next refresh cron picks the profile up regardless of tier. |
| `Profile.last_profile_health_check` | Write-only (no readers gating logic) | **Removed.** Migration drops the column. |
| `Profile.total_hiddens` | Computed via subtraction trick (`summary_total - tracked_trophies['total']`) using a stale snapshot, gated on mismatch | Computed authoritatively in `sync_complete` from `EarnedTrophy.objects.filter(earned=True, user_hidden=True).count()`. Always runs. |
| `Profile.total_games`, `Profile.total_completes` | Counts all ProfileGames regardless of `hide_hiddens` setting | Honors `profile.hide_hiddens` (matching `update_profile_trophy_counts`). |
| `ProfileGame.last_updated_datetime` | Drives early-exit walk | No longer drives walk termination. Still used for ordering display and PSN's natural sort. |
| `ProfileGame.user_hidden` / `EarnedTrophy.user_hidden` | Bulk-flipped only when health check gate trips | Bulk-flipped on every sync where the visible set differs from PSN. |
| `ProfileGame.hidden_flag` (PSN-side metadata) | Updated on per-title path | Unchanged. |

Migration plan: a single migration drops `last_profile_health_check` and updates `update_profile_games` in the same release. `total_hiddens` math change is a code-only change (no schema migration).

---

## Adjacent Systems

The refactor preserves every existing integration point in `sync_complete`. What changes is the timing of upstream work, not the downstream hooks.

| System | Hook | Change |
|---|---|---|
| Badge evaluation | `evaluate_for_sync()` in `sync_complete` | Scoped to the SERIES of the touched games (all editions). Replaced the legacy `check_profile_badges` in cutover 5b; retroactive credit principle preserved. |
| Milestones | `milestones.services.recompute_on_sync()` (in the `finishing` phase, after the trophy-count refresh) | Unchanged. |
| Challenges (A-Z, Calendar, Genre) | Three check functions in `sync_complete` | Unchanged. |
| Deferred notifications | Platinum during `sync_trophies`, badge consolidation in `sync_complete` | Unchanged. |
| IGDB enrichment | `_drain_deferred_igdb_enrich()` at top of `sync_complete` | Unchanged. New concepts created during the walk still defer their enrichment to the same Redis queue. |
| Scout `games_discovered` | Increment during the walk when a new ProfileGame is created | Unchanged. |
| Cache invalidation | none | REMOVED in cutover 5b: `dashboard_service` and `stats_service` were both deleted, so `_job_sync_complete` invalidates nothing. (`invalidate_timeline_cache` went earlier, with the profile timeline.) |
| Site Heartbeat, Community Trophy Tracker | Read sync-derived state on their own crons | Unaffected by the refactor; they read from `EarnedTrophy` and `Profile`. |
| Discord-verified 12h cadence | Configured in `refresh_profiles` cron | Unchanged. |
| Badge XP recompute | `recompute_standing`, inside the evaluation | REPLACED in cutover 5b. `bulk_gamification_update()` is deleted; standings are recomputed from scratch per evaluation, so there is nothing to batch. As of 2026-08 the same seam also writes `SeriesEditionStanding` (one row per started edition, backing badge detail's per-edition board) -- no extra evaluation, since the loop already holds each edition's result. |
| Signal suppression patterns | `sync_signal_suppressor()` and `_sync_previous_earned` stamps | Preserved. The walk still uses the same per-game `sync_trophies` job for trophy data, which already wraps signal suppression correctly. |

The frontend surfaces (hotbar polling, home syncing page, finalize_phase UI, mobile API) are unchanged. `ProfileSyncStatusView` response schema stays stable.

---

## State Machine

Externally identical: `synced`, `syncing`, `error`, `no_psn`. Transitions and triggers are unchanged.

Internally simpler: there's no longer a meaningful difference between "is this an initial sync or a follow-up?" The Profile model's existing `sync_status`, `sync_progress_value`, and `sync_progress_target` all still represent the same things to consumers.

`_check_stuck_syncing_profiles` ([token_keeper.py:721-758](../../trophies/token_keeper.py#L721-L758)) needs review during implementation. Its 90-second grace period and pending-data semantics are tied to the existing orchestrator handoff. They likely keep working as-is because the unified `profile_refresh` still uses `sync_orchestrator_pending` and `pending_sync_complete` keys, but this should be verified explicitly.

---

## Symmetric-Swap Edge Case

Acknowledged limitation, see "What the fingerprint cannot catch" earlier. We accept the gap rather than running a periodic full-sweep cron just to backstop an edge case this rare. If it ever becomes a real source of user-visible bugs, the recovery path is straightforward: a `reconcile_visibility` management command that paginates `trophy_titles` for one profile and runs the bulk visibility update without queueing per-game work, scheduled on whatever cadence makes sense at the time.

---

## Migration Approach (historical)

The refactor shipped as a single rollout to all profiles, no per-profile flags, no progressive rollout. The reasoning was that per-profile flagging adds complexity that's hard to retire later, the old and new code paths could not both run for the same profile (they'd write the same fields with different logic), and the fingerprint check is conservative by design (falls through to the slow path when in doubt).

The Phase A rollout shipped behind a `SYNC_V2_ENABLED` env-var kill-switch so production issues could revert to the legacy path with a config flip and worker restart. Phase C deleted the kill-switch alongside the legacy paths once v2 had been live and stable.

The daily reconciliation crons `recalc_profile_counters` and `recalc_earn_rates` continue to run as drift safety nets independent of the sync flow.

## Implementation History

The work shipped across three phases. The two safety-net phases originally planned (D and E perf optimization) were dropped: Phase D's symmetric-swap weekly cron was judged too much cron clutter for too rare an edge case, and the whale-pagination parallelization remains an open optional perf win without an architectural impact.

| Phase | Scope | Status |
|---|---|---|
| **A** | Build unified `profile_refresh` orchestrator alongside the old paths, gated by `SYNC_V2_ENABLED`. Fingerprint compute + comparison, full-walk pagination, visibility set diff + bulk-update, `sync_complete` health check moved out, `update_profile_games` honors `hide_hiddens`, `total_hiddens` from authoritative DB state, structured logging. Old code path remained reachable via kill-switch. | Shipped |
| **B** | Migration `0227_drop_profile_last_profile_health_check` removes the field. All write sites and the admin fieldset entry are dropped. PSN outage recovery's `-10 days` backdate is preserved as the cron's net-catch mechanism. | Shipped |
| **C** | Legacy paths deleted: `_job_sync_trophy_titles`, the legacy `_job_profile_refresh`, the gated health-check block in `_job_sync_complete`, the dispatcher branches, the kill-switch setting and its `from django.conf import settings` import in `token_keeper`. `PSNManager.initial_sync` collapsed to queue `profile_refresh` directly. Method renames: `_job_sync_v2` → `_job_profile_refresh`, helpers similarly. Codebase is single-path. | Shipped |
| **D** | Weekly `reconcile_visibility` cron for symmetric-swap edge case. | Dropped (insufficient value for the cron clutter) |
| **E (perf)** | Parallelize `trophy_titles` pagination in the slow path for whale profiles. After page 1 returns `totalItemCount`, remaining pages fan out via a `ThreadPoolExecutor` capped at 3 workers (matches typical instance pool size, doesn't starve other concurrent jobs). Same API-call count, ~3x faster wall-clock for 10k-game accounts. Sequential fallback when only 0-1 extra pages remain. | Shipped |

---

## Gotchas and Pitfalls

- **A sync never writes the website or Discord link from its own copy** (fixed 2027-01). `sync_profile_data` reads the profile, waits for PSN, then saves, and a member can link or unlink in between. `PSN_PROFILE_FIELDS` in `psn_api_service.py` is everything that save may write. Add PSN facts to it, never a member's decision. The same goes for the boards: a `Profile` save passes `is_linked` and `country_code` on to the standings only if it wrote them (`trophies/signals.py`), and the "Discord verified" notice goes out only for a save that wrote the field (`notifications/signals.py`). One path is not covered: the row for a NEW badge at the end of a sync still copies `is_linked` from that job's own copy (`badge_apply.py`).
- **Two rows for one PSN account are never joined automatically.** When a renamed hunter's new name already has a row nobody synced, the sync saves PSN's facts on the row that has the account and takes nothing from the other: no link, no content, no perk. `delete_duplicate_profile` then deletes the duplicate only if it is just a name: every field a person decided or was given is at its default, no table points at it, and the kept row still has the account and that name. A new field or relationship on `Profile` counts as soon as it exists (`_SAYS_NOTHING` lists the fields that do not). Otherwise both rows stay, the log says "Manual review required" with the names of what the duplicate holds (never values), and only its `last_synced` is set, so that the cron does not queue it on every run (not while a verification code is live, because the verify pages read a newer `last_synced` as "About Me was checked"). Until somebody reconciles them, the kept row shows the new name but keeps its old `psn_username`, because that is unique.
- **`Profile.set_sync_status('error')` makes none of those checks.** It deletes any profile without an `account_id` after a failed sync, with what hangs on it. A duplicate that was left for review has no `account_id` either.
- **PSN's `trophy_summary` includes hidden trophies in its earned counts.** This is the reason the old gate is blind to visibility flips. Any future logic that compares `summary_total` to a DB count must account for this asymmetry.
- **`totalItemCount` from `trophy_titles` excludes hidden games.** PSN's hidden-game machinery removes them from the response entirely; they don't appear with a flag, they just aren't there. The visible-game-count signal works because of this exclusion, but it also means we can never enumerate hidden games by walking `trophy_titles` alone.
- **Walking newest-to-oldest does not terminate cheaply when the only drift is a hidden flip on an old game.** Fingerprint mismatch tells us something is off; we walk the full list to find it. This is the cost we accept by design. It only fires when something has actually changed.
- **`bulk_update` on `ProfileGame.user_hidden` and `EarnedTrophy.user_hidden` bypasses signals.** The downstream stats (`update_profile_trophy_counts`) are recomputed explicitly in `sync_complete` to catch this. Don't add per-flip logic to signals; recompute in `sync_complete`.
- **`_check_stuck_syncing_profiles` has implicit dependencies on the orchestrator handoff timing.** The unified `profile_refresh` job uses the same `sync_orchestrator_pending` and `pending_sync_complete` Redis keys the legacy paths used, which is why this kept working through the migration. Anyone changing those Redis-key semantics needs to think about the stuck-detector at the same time.
- **Symmetric swap is a known blind spot.** Hide A and unhide B in the same window where both have identical trophy counts and types: trophy totals stay equal, visible-game count stays equal, fingerprint matches, drift goes undetected. Rare in practice; the weekly cron originally planned to backstop this was dropped as not worth the cron clutter. Any normal trophy earning afterward heals it because the fingerprint will mismatch on the next sync.
- **The `-10 days` outage backdate is intentional.** It exists so the next `refresh_profiles` cron picks the profile up regardless of its tier, even though `last_synced` is no longer load-bearing for sync internals.
- **The concept-less safety net forces slow path when any of the profile's games has `concept IS NULL`.** This catches matching pipeline failures, IGDB outages, and manual concept cleanup. One indexed `EXISTS` query per sync; trips slow path only when actually needed.
- **Orphan-concept reconciliation in `sync_complete` closes the safety-net loop.** The slow-path's walk-time fallbacks (legacy-platform placement, sync_title_id's no-details fallback) only fire for games that actually reach them. A modern game in `trophy_titles` but missing from PSN's `title_stats` response (never-played or hidden modern title) never gets a sync_title_id queued, so without this reconciliation the fingerprint-level concept-less recovery would re-force slow path on every sync without progress. The reconciliation step at the top of `sync_complete` mints a stub for any such orphan, so the next sync's fingerprint check passes cleanly. Pure DB work plus a deferred IGDB enrich; bounded by the (typically tiny) orphan count per profile.
- **A walk that aborts after saving new Games must still place them** (fixed 2026-11). The slow-path first pass saves every new `Game` with no concept; placing it is `sync_complete`'s job (reconcile above, or `sync_title_id`). A walk that raised after that pass (inside `_walk_title_stats`, say: a private profile, a PSN `NotFound`, an outage) never queued `sync_complete`, and neither recovery path runs it: `_check_stuck_syncing_profiles` only looks at `sync_status='syncing'`, and the parallel `sync_profile_data` had already set `error`; outage recovery resets the status to `synced` without it. 722 Games across two profiles sat concept-less until those hunters next synced cleanly. `_job_profile_refresh` now wraps the slow path: on ANY exception it runs `_place_stranded_games` (the same `place_profile_orphan_games` as the reconcile, DB + IGDB only, so it works mid-outage, and it never touches `sync_status`), then re-raises. Three details matter. It is **capped** (`STRANDED_PLACEMENT_LIMIT`, oldest first), because an initial sync that dies strands its whole library and each placement costs IGDB calls on a worker still holding the error; the rest wait for the next sync's concept-less safety net or `trigger_concept_health_checks --profile-id`. It may run **while `sync_title_id` jobs the walk already queued are placing the same Games**, so `place_concept_less_game` attaches its stub under a row lock and drops the stub if a job got there first. And it **drains deferred IGDB enrichment only when the profile has no jobs in flight**, since that set also holds those jobs' concepts, which must wait for their sibling Games. The anchor-or-stub step lives in `concept_anchor_service.place_concept_less_game`, shared with the `sync_title_id` no-details fallback, the walk's legacy-platform placement and `trigger_concept_health_checks`. Only `sync_title_id`'s exception recovery still mints a bare stub, on purpose: the exception it recovers from may be an IGDB failure.
- **`concept_lock` guards an existing assignment, not an empty slot.** `Game.concept` was `SET_NULL` until 2026-11 (now `PROTECT`, see below), so a locked Game could lose its concept to a delete. `add_concept` used to no-op on any locked Game, so every placement path skipped it forever (and the reconcile leaked an unattached PP_ stub each sync). The lock now applies only when the Game already has a concept.
- **Deleting a Concept that still has Games raises `ProtectedError`** (`Game.concept` is `on_delete=PROTECT` since 2026-11). Under `SET_NULL`, an admin delete skipped `absorb()` and silently orphaned the Games, and a Game attached between `add_concept`'s empty-check and its delete was nulled. Every legitimate path moves the Games off first, so a `ProtectedError` means a caller is about to orphan Games: move them, never catch and ignore it.
- **`error` profiles back off before the cron retries them** (added 2026-11). `refresh_profiles` picks profiles by `last_synced` age, and a sync that fails on its FIRST PSN call (a deleted or banned account answering NotFound) never stamps `last_synced`, so those profiles looked overdue on every 15-minute run and failed forever. `Profile.set_sync_status('error')` now records the failure (`trophies/services/sync_backoff.py`: 1h, 2h, 4h, ... capped at a week, counted once per window because one failed sync can set `error` from several jobs), a successful `sync_complete` clears it, and every cron pass skips an `error` profile inside its window. The flip side: an `error` profile NOT KNOWN TO BE PRIVATE (`psn_history_public` defaults to True; only a PSN 403 or a level-0 profile lookup sets it False) failed for some other reason (a timeout, a PSN wobble), so a separate pass retries those as soon as their backoff allows instead of waiting out a tier cadence of up to a week, capped at `ERROR_RECOVERY_PER_RUN` so a burst of failures is retried in a trickle. Still-private profiles back off too, so a hunter who has been private for over a week is probed weekly; their own refresh button (and staff actions) bypass the backoff. The whole cron already skips while `site:psn_outage` is set.
- **PSN intermittently sends a blank `trophyTitleName` for a title it names on other syncs.** Copying it wiped good titles (86 Games in Nov 2026, every one with both a blank and a real name in `PSNTitleObservation`), and a stub minted from a blank title is named just `(PS4)`, with nothing for IGDB to match on. `create_or_update_game` never replaces a title with a blank; a blank only lands on a brand-new Game and the first walk that sees a real name fills it. `repair_blank_titles` fixes what is already blank.
- **PSN adds trophies to a list without bumping its `trophySetVersion`** (fixed 2026-11). Grime II gained a 1-trophy DLC pack, Frutz two packs and Flamecraft 3 base-game trophies, all still at version 01.00. The walk's group check compared PSN's defined total against ours AFTER `create_or_update_game` had already overwritten ours with PSN's, so it never fired for a game we already had, and `create_or_update_game`'s version flag was discarded by its only caller. New trophies then arrived only by accident, when a hunter earned one (earned-count drift forces a re-fetch), so a trophy nobody had earned never got a row. The walk now asks `PsnApiService.needs_list_refetch`: PSN's total against the `Trophy` ROWS we hold (one grouped count per walk), and a short list queues both `sync_trophy_groups` and `sync_trophies`. It compares rows, not the stored total, on purpose. The stored total is overwritten during the walk, so a walk that aborts or a job that fails after it would leave no trace; rows only grow when trophies really arrive, so the list stays flagged until it is complete. And each walk reports that hunter's own copy of the total, so comparing against the last copy stored would re-fetch on every alternating walk when two copies differ, while a smaller total never flags a row count. The rows are counted over the walk's titles, not the profile's ProfileGames: a game we already have that is new to the hunter has no ProfileGame yet, and a profile-scoped count read 0 and flagged every such game on an initial sync. A per-game cooldown (`list_refetch:{game_id}`, 24h) stops a list one fetch cannot complete from re-fetching on every walk. The walk claims it in its first pass and queues jobs at its end, so a walk that aborts in between delays that list by up to a day (never loses it: the rows stay short). Limits: it fires on the next full WALK by an owner whose own copy of the list carries the larger total (the fingerprint counts only earned trophies, so a new unearned trophy does not force a walk by itself), only that hunter gets `EarnedTrophy` rows for the new trophies (others get theirs when they earn one), and a list that SHRANK is still not pruned (see the retraction gotcha below).
- **A list staff split into curated groups is locked against sync** (`Game.trophy_groups_curated`, 2026-11). PSN files some early-PS3 DLC in the base group on every endpoint, so staff move those trophies into curated `pp001` groups. Three writers would undo that on routine syncs and each now respects the lock: the trophy writer never writes PSN's `default` onto a locked list's trophies (a move into PSN's own DLC group is still taken), the group summary never copies PSN's BASE count onto a locked list (its counts follow its Trophy rows via `recount_curated_list`, which every trophy sync of a curated list also runs), and the library walk keeps `has_trophy_groups` on. Only the trophy writer is fully race-safe against a split committing mid-sync; the other two have a small window that the next recount or walk repairs. See [Curated Trophy Groups](../features/curated-trophy-groups.md).
- **An all-zero defined total from PSN is a blank payload, never a real list.** Copying it wiped six games' totals (Nov 2026), the same flake as blank titles above. `create_or_update_game` keeps the stored total when PSN sends zeros (the stored total also feeds concept joins, contract candidates and the completeness checks, so a wipe is not cosmetic), and a wiped total is restored by the next walk that carries real numbers. A zero payload cannot trigger a re-fetch either: the short-list check reads PSN's total for the walk, never the stored one, and zero is never above our row count.
- **Orphaned TrophyGroup rows are a blind spot for both fingerprint and zero-group checks.** A game can keep every `Trophy` row but lose one or more `TrophyGroup` rows (typically DLC groups), from old data-cleanup or migration issues. The slow-path drift check can't see it (the game-level `defined_trophies` total still matches PSN), and the zero-group completeness check can't either (`group_count > 0` because the base group survives). `Trophy.trophy_group_id` is a plain CharField, not an FK to `TrophyGroup`, so the corruption is detectable as a `(game, trophy_group_id)` pair present on `Trophy` rows but absent from `TrophyGroup`. The `orphan_group_check` step in `sync_complete` finds these via a DB-side `Exists`/`distinct` query (bounded for whales) and re-queues `sync_trophy_groups`, which idempotently `get_or_create`s the missing rows. For backfilling the existing catalog outside the sync path, use `backfill_concept_trophy_groups --audit-orphaned-groups [--fix]`.
- **`has_drift` compares PSN against our EarnedTrophy ROWS, so it cannot see stale COUNTERS** (fixed 2026-11). `ProfileGame.earned_trophies_count` / `has_plat` are recomputed from the rows only at `sync_complete`, and only for games on `touched_profilegame_ids`. A sync that wrote every row and died before `sync_complete` left rows that match PSN beside counters that do not, so later syncs saw no drift and the counters stayed wrong until THAT game next earned a trophy. Those counters feed `Profile.total_trophies`, the profile pages and the Shovelware Free board (`recompute_clean_standings`). The walk now has an `elif` after the drift check: a game whose `earned_trophies_count` differs from its earned row count joins the touched list. No re-fetch is needed, because `sync_complete` recomputes the counters from the rows already stored. It costs no query (the row is already in hand). **It heals on the next WALK, not the next sync**: the fingerprint is built from the same rows, so right after such a failure it matches and the fast path skips the walk. The repair lands the next time the hunter earns any trophy on any game (or on a `force_walk`). Making the fast path notice too would mean comparing `Sum(ProfileGame.earned_trophies_count)` against the fingerprint total, and is deliberately NOT done: any EarnedTrophy row without a ProfileGame row would make those disagree forever and force a full walk on every sync. Staff edits to `EarnedTrophy` in the admin that keep the row count are still not caught; `populate_profilegame_stats` is the manual repair.
- **Every drift gate asks "is there MORE than before?", which makes a PSN *retraction* invisible to all of them.** `has_drift` compares earned counts, `needs_groups` compared defined totals (only after overwriting ours, so in practice never; it now asks whether PSN lists MORE trophies than we hold rows for, see the `trophySetVersion` gotcha above), and the per-title `ProfileGame` upsert used to compare `last_updated_datetime`. When Sony revises a title's numbers DOWNWARD in place, all three read "nothing changed" and the stale row survives indefinitely. The Long Dark (NPWR13317_00) reported earned=88 against defined=76 during an April 2026 list restructure, which grade-weighted to `progress=111`. Sony later corrected the payload to 76/76 at progress 100 without touching `last_updated_datetime`, so for five months every sync fetched the correction and threw it away. Three things now hold this down, and each exists for its own reason:
  - `create_or_update_profile_game` compares the PSN-owned VALUES rather than the timestamp, and returns the list of fields it wrote.
  - When the payload fails its own arithmetic (`earned_total > defined_total`, or a percentage outside 0-100), our own `EarnedTrophy` denorms outrank it: the stored value becomes the FLOORED `earned / (earned + unearned)`, which reads 100 only when nothing is unearned. Clamping straight to 100 would have been wrong, and was the first version of this fix: an earned COUNT that outnumbers the defined count does not establish set containment, since trophies from a group PSN dropped can outnumber base-game trophies the hunter is still missing, so clamping would invent a completion.
  - The walk adds a row whose `progress` changed to `touched_profilegame_ids` even when no trophy drift sent it for a re-sync, because badge eval and contract detection are scoped to that list. Without it the number gets corrected and the credit it gates does not.
  The stakes are why all three matter: `progress == 100` is an EQUALITY test for badge `full_complete` (which can also be met by excused trophies, see badge-system.md), contract completion, the plat-card gate, `Profile.total_completes` and `Game.full_completion_count`, so an out-of-range row silently denies a hunter credit for a game they finished. **Two halves remain open.** No sync path prunes `Trophy` / `TrophyGroup` rows for a group PSN has dropped, so our per-group view of such a title keeps showing content PSN no longer serves. And `ProfileGame.earned_trophies` still stores PSN's per-tier counts verbatim, so a corrected row can read 100% while its own blob sums above the game's defined total; that blob feeds the badge-detail trophy haul and the game leaderboard's secondary metric.

---

## Related Docs

- [token-keeper.md](token-keeper.md): the operational reference for the worker / queue / token system that runs the sync.
- [sync-optimization.md](../guides/management-commands.md): historical optimizations preserved by this design (signal suppression, batched updates, deadlock handling).
- [Cron Jobs](../guides/cron-jobs.md): scheduling reference for the daily reconciliation crons (`recalc_profile_counters`, `recalc_earn_rates`).
- [Product Identity](../design/product-identity.md): Pursuer-centric product spine. The reliability of sync (and the hidden-game handling specifically) underpins user trust in their badge progression numbers.
