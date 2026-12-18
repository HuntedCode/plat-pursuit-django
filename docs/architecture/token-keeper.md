# Token Keeper & Sync Pipeline

The Token Keeper is PlatPursuit's core background engine for synchronizing PSN trophy data. It manages a pool of authenticated PSN API tokens, distributes work across a multi-priority Redis job queue, and orchestrates the full lifecycle of profile syncs: from fetching a user's trophy list to evaluating badges, contracts, and milestones. The system runs as a long-lived singleton process, spawning worker threads that continuously pull jobs from Redis queues, acquire token instances, make PSN API calls, and persist results to PostgreSQL.

## Gotchas and Pitfalls (audit, 2026-08)

- **`APIAuditLog.calls_remaining` was a constant.** The keeper records call timestamps under
  `token:{token}:{machine_id}:timestamps` and enforces its window off that same key, so throttling has
  always been correct -- but `log_api_call` read the key WITHOUT the machine component. Nothing writes
  that, so every row ever written recorded the full 300. Fixed; the read now uses `MACHINE_ID` too.
- **`APIAuditLog.error_message` went blank on 2026-08-25.** The 2026-08-25 rewrite of `log_api_call`
  (`801f7fca`) rebuilt the row's fields and left this one out, so failure rows from then until the
  2026-10 fix carry no message. Rows written before 2026-08-25 still have theirs.
- **The egress IP was a blocking third-party call per API call.** `log_api_call` did a synchronous
  `requests.get("https://api.ipify.org", timeout=5)` on every success, and it sat OUTSIDE the try that
  guards the audit write. Since `log_api_call` runs inside `_execute_api_call`'s try, an outage there
  raised, landed in that method's `except Exception`, which called `log_api_call` again, which raised
  again -- and the second raise escaped into the job worker's broad handler, whose `finally` still marks
  the job complete. An outage at an IP-echo service made every sync fail silently while reporting
  success. Now cached for an hour and fail-safe.
- **A broad `except Exception` on this path is a data-loss switch, not a safety net.** The job loop (`_run_jobs`)
  catches every job method, and its `finally` still decrements the job counter, so `sync_complete` fires
  as though the job succeeded. Anything that raises inside a job is therefore invisible AND destructive.
  Put function-level imports OUTSIDE their inner `try` so an ImportError is loud: that is exactly how
  the deleted `dashboard_service` import went unnoticed (see `tests/engine/test_no_dangling_imports.py`).

## Architecture Overview

### Design Philosophy

The Token Keeper is a **single-process, multi-threaded** worker system (not Celery-based). This design was chosen because PSN API tokens are stateful objects (they hold OAuth access/refresh tokens in memory) that must be shared across concurrent jobs without serialization overhead. Running everything in one process with thread-level concurrency avoids the complexity of distributing token state across multiple Celery workers.

### Data Flow

```
User triggers sync (web UI, cron, admin)
        |
        v
   PSNManager.initial_sync() / profile_refresh()
        |
        v
   Redis job queues (5 priority levels)
        |
        v
   TokenKeeper._job_worker_loop() threads (3 per token group)
        |
        v
   _get_instance_for_job() -> acquires idle TokenInstance
        |
        v
   _execute_api_call() -> PSN API via psnawp library
        |
        v
   PsnApiService -> Django ORM (create/update models)
        |
        v
   _complete_job() -> decrement counters, trigger sync_complete when all jobs finish
        |
        v
   _job_sync_complete() -> badges, contracts, notifications, milestones
```

### Key Decisions

- **Thread-safe rate limiting**: Uses `pyrate_limiter.InMemoryBucket` instead of the psnawp default SQLite bucket, which caused "database is locked" errors in multi-threaded environments.
- **Token release per API call**: Tokens are released in the `finally` block of `_execute_api_call()`, not after the entire job completes. This maximizes token availability since most jobs make only 1-2 API calls but spend significant time on DB writes.
- **Two-phase job assignment**: The `profile_refresh` orchestrator first counts all needed jobs, sets the progress target, then assigns jobs. This prevents the progress bar from appearing to go backwards.
- **Fingerprint-based unified sync**: Initial sync and follow-up refresh share one orchestrator. The orchestrator computes a `(earned trophies by type, visible game count)` fingerprint from PSN, compares to the DB, and skips the walk entirely when they match. See [sync-architecture.md](sync-architecture.md) for the rationale.
- **Deadlock resilience**: Deadlocked jobs are re-queued with a 2-second delay. If the DB lock error rate exceeds a configurable threshold, the entire TokenKeeper restarts itself.

## File Map

| File | Purpose |
|------|---------|
| `trophies/token_keeper.py` | Core engine: singleton, token pool, worker threads, all job implementations (~1,846 lines) |
| `trophies/psn_client.py` | `ProxiedPSNAWP` and its builder/authenticator: psnawp's client with an in-memory rate limiter and a proxy. Kept apart from `token_keeper.py`, which starts the TokenKeeper on import |
| `trophies/psn_manager.py` | Public facade for queuing jobs into Redis. All external code calls PSNManager, never TokenKeeper directly (~135 lines) |
| `trophies/services/psn_api_service.py` | Data layer: transforms PSN API responses into Django model creates/updates (~657 lines) |
| `trophies/sync_utils.py` | Thread-local context manager to suppress EarnedTrophy pre_save signals during sync (~42 lines) |
| `trophies/util_modules/cache.py` | Redis client singleton, API audit logging helper (~92 lines) |
| `trophies/management/commands/start_token_keeper.py` | Management command to launch the TokenKeeper process |
| `trophies/management/commands/token_keeper_control.py` | Management command for start/stop/restart operations |
| `trophies/management/commands/redis_admin.py` | Redis admin utilities: flush queues, move whale jobs, set bulk thresholds |

## Key Concepts

### Token Pool

The system authenticates with PSN using NPSSO cookies (long-lived session tokens from PlayStation Network). Each NPSSO cookie creates a `ProxiedPSNAWP` client that holds an OAuth access token (short-lived, ~1 hour) and a refresh token (longer-lived). These are wrapped in `TokenInstance` dataclass objects that track:

- `is_busy`: Whether a worker thread currently holds this instance
- `access_expiry`: Access token lifetime, for proactive refresh
- `npsso_first_seen`: When this NPSSO first logged in, for the dashboard's NPSSO age (see the NPSSO Lifetime gotcha)
- `user_cache`: Per-instance LRU cache of PSN user lookups (keyed by account_id, 5-minute TTL)
- `outbound_ip`: The IP address used for outbound requests (for proxy tracking)
- `job_start_time`: When the current job started (for stuck detection)

### Worker Groups

Tokens are organized into **groups** of exactly 3 tokens each, configured via the `TOKEN_GROUPS` environment variable (pipe-separated groups, comma-separated tokens within each group). Each group can optionally route through a different proxy IP via `PROXY_IPS`. The system spawns 3 worker threads per group, so with 2 groups you get 6 worker threads sharing 6 token instances.

### Machine IDs

The `MACHINE_ID` environment variable enables running multiple TokenKeeper instances on different machines without conflict. Redis keys for instance locks, running state, and rate limit windows are all namespaced by machine ID. A Redis key `token_keeper:running:{machine_id}` prevents accidental double-starts on the same machine.

### Orchestrator Pattern

Sync operations use a two-tier orchestrator pattern:

1. **Orchestrator job** (`profile_refresh`) runs first for both initial and follow-up syncs. It computes a fingerprint, walks PSN's `trophy_titles` if needed, creates Game/ProfileGame records, reconciles visibility, and fans out child jobs.
2. **Child jobs** (`sync_trophies`, `sync_trophy_groups`, `sync_title_stats`, `sync_title_id`) each handle one game. As each completes, `_complete_job()` decrements a per-profile counter.
3. **Completion job** (`sync_complete`) fires automatically when all child job counters reach zero. It recomputes denormalized stats, runs badge / contract / milestone evaluation, and finalizes the sync.

### Job Types

| Job Type | Queue | Description |
|----------|-------|-------------|
| `sync_profile_data` | orchestrator | Fetch PSN profile (username, avatar, trophy level, region). Updates `last_synced`. |
| `profile_refresh` | orchestrator | Unified sync orchestrator: fingerprint check, fast-path skip or full walk + per-game work fan-out |
| `sync_complete` | orchestrator | Post-sync finalization: stat refresh, badges, contracts, milestones, cache invalidation |
| `check_profile_health` | high_priority | Verify profile accessibility |
| `handle_privacy_error` | high_priority | Handle PSN privacy settings blocking access |
| `sync_trophy_groups` | medium_priority | Fetch DLC/group metadata for a single game |
| `sync_title_stats` | medium_priority | Fetch play time, play count, first/last played; resolve concept-less PS4/PS5 games to title IDs |
| `sync_title_id` | medium_priority | Resolve title ID to Concept (game metadata, media); rebuild the list's region and queue its store walk |
| `resolve_title_id_region` | bulk_priority (from sync and from the walk) | Ask six storefronts whether they sell one title ID; record it and rebuild the lists carrying it. Profile-less and uncounted (`profile_id=None`, `skip_counter=True`), so no hunter's sync waits on it. See [trophy-list-regions.md](trophy-list-regions.md) |
| `region_walk_refill` | bulk_priority | One step of `resolve_title_regions`: queue the next batch of walk jobs plus a refill behind them; stops itself when a batch walks nothing |
| `sync_trophies` | low_priority | Fetch all trophies + earned status for a single game; refresh PP earn rates for that game |
| `sync_trophies` (whale) | bulk_priority | Same as above but for profiles exceeding the bulk threshold |

## Key Flows

### Profile Sync Flow

Both initial and follow-up syncs run through the same `profile_refresh` orchestrator. The shape of the work just falls out of how badly the DB is out of sync with PSN.

1. **Trigger**: User links PSN account, cron triggers a refresh for stale profiles, or admin force-syncs.
2. **Entry point**: `PSNManager.initial_sync(profile)` and `PSNManager.profile_refresh(profile)` both queue a single `profile_refresh` orchestrator job (plus appropriate Redis flags). They differ only in their gating preconditions.
3. **profile_refresh orchestrator** (`_job_profile_refresh`):
   - Queues `sync_profile_data` (handles PSN profile fields and bumps `last_synced`)
   - Calls `trophy_summary` and the first page of `trophy_titles` to compute the **PSN fingerprint** `(bronze, silver, gold, platinum, visible_game_count)`
   - Compares against the **DB fingerprint** computed by `PsnApiService.get_db_fingerprint`
   - **Fast path** (fingerprints match, no concept-less games): skip the walk, schedule `sync_complete` directly. Total cost: 2 PSN API calls + the profile data fetch. Most follow-up syncs hit this path.
   - **Slow path** (fingerprint mismatch OR concept-less safety net trips): paginate the rest of `trophy_titles` (parallelized across up to 3 workers when more than one extra page remains, since page 1's `totalItemCount` tells us the exact offsets needed), then walk every visible title:
     - Create or update the `Game` and `ProfileGame` records
     - Detect trophy-count drift, classify games needing trophy groups, classify games needing concept resolution (modern → `sync_title_stats` pipeline; legacy → inline default concept)
     - After the walk, bulk-flip `user_hidden` on `ProfileGame` and `EarnedTrophy` based on the diff between PSN's visible-game set and the DB's
   - Two-pass job assignment: count needed jobs, set the sync progress target, then assign the per-game jobs. Stores `pending_sync_complete` in Redis with the list of touched ProfileGame IDs.
4. **sync_profile_data**: Calls `get_profile_legacy` and `get_region` PSN endpoints. Updates profile username, avatar, trophy level, region/country, and `last_synced`. Handles duplicate account_id detection and automatic profile merging.
5. **sync_trophy_groups** (per game, if needed): Fetches DLC/group structure, creates `TrophyGroup` records, syncs concept-level trophy groups for the Review Hub.
6. **sync_trophies** (per game): Fetches all trophies with earned status. Processes in batches of 50 within `transaction.atomic()` and `sync_signal_suppressor()`. Creates/updates `Trophy` and `EarnedTrophy` records. Triggers shovelware detection for platinums. Creates deferred platinum notifications. Refreshes PP-specific `Trophy.earn_rate` for the game's trophies inline (one targeted UPDATE so new games don't show 0% until the daily cron runs).
7. **sync_title_stats** (queued only when concept-less modern games were detected during the walk): Fetches play statistics (play time, play count) and maps title IDs to games. For unresolved title IDs, calls `trophy_titles_for_title` to discover the `np_communication_id` mapping, then queues `sync_title_id` jobs. **Limitation**: this path can only resolve games whose `title_ids` (PPSA/CUSA SKUs) are present in PSN's `title_stats` response. Games whose `trophy_titles` entry never returned a `title_id` are unreachable here and must rely on the inline default-concept fallback for legacy platforms.
8. **sync_title_id** (per title ID): Calls `game_title` to get concept details (publisher, genres, media, release date). Creates or updates `Concept` records. Assigns concepts to games via `Game.add_concept()`. Rebuilds the list's region and queues its store walk (`region_service.after_title_id_synced`); when PSN gives no details, falls back to the title's script for an Asian region. Falls back to `Concept.create_default_concept()` on any failure.
9. **_complete_job**: After each child job, decrements `profile_jobs:{profile_id}:{queue}`. When all counters reach zero and `pending_sync_complete` exists, queues `sync_complete`.
10. **sync_complete**: The finalization pipeline:
    - Drains deferred IGDB enrichments queued by `sync_title_id`
    - Recomputes `Profile.total_hiddens` from authoritative DB state (`EarnedTrophy.objects.filter(earned=True, user_hidden=True).count()`)
    - Trophy/TrophyGroup completeness check (games with 0 records despite having defined trophies)
    - Calls `update_plats()`, `update_profilegame_stats()`, `evaluate_for_sync()`
    - Creates consolidated badge notifications via `DeferredNotificationService`
    - Calls `update_profile_games()` and `update_profile_trophy_counts()` so denormalized totals reflect the post-sync state regardless of fast/slow path
    - Invalidates timeline, stats, and dashboard module caches
    - Sets `sync_status='synced'`

### Token Refresh Flow

1. The health monitor thread (`_health_loop`) runs every 60 seconds.
2. For each token instance, `_check_and_refresh()` checks if the access token expires within `refresh_threshold` (300 seconds / 5 minutes).
3. If refresh is needed but the instance is busy, a `pending_refresh` flag is set in Redis and the refresh is deferred.
4. If the instance is idle, it creates a new `ProxiedPSNAWP` client from the NPSSO cookie, which performs a full re-authentication flow (new access + refresh tokens).
5. A successful refresh notes the NPSSO's login (`record_npsso_login`, kept only the first time); a refresh Sony rejects records the cookie's age (`record_npsso_rejected`). See the NPSSO Lifetime gotcha.
6. Cache cleanup (`cleanup_cache(ttl_minutes=5)`) removes stale user lookups on every health check.

### Job Queue System

**Queue Architecture**: Five Redis lists serve as FIFO queues, polled via `BRPOP` in priority order:

```
orchestrator_jobs    (highest priority)
high_priority_jobs
medium_priority_jobs
low_priority_jobs
bulk_priority_jobs   (lowest priority)
```

`BRPOP` pops from the first non-empty list in the provided order, giving natural priority scheduling.

**Deduplication**: `PSNManager.assign_sync_trophies()` uses a Redis set `sync_queued_games:{profile_id}` to prevent the same game from being queued twice within a sync cycle (2-hour TTL). Additionally, `_job_sync_trophies()` acquires a per-game Redis lock `sync_trophies_lock:{np_communication_id}` to prevent concurrent execution.

**Per-Profile Job Counting**: Only "counted" queues (`low_priority`, `medium_priority`, `bulk_priority`) increment/decrement per-profile counters (`profile_jobs:{profile_id}:{queue}`). Orchestrator and high-priority jobs are excluded from counting because they are structural/control-flow jobs, not unit-of-work jobs.

**Bulk Priority**: Profiles with more than `sync:bulk_threshold` (default: 5000) total jobs are automatically routed to `bulk_priority` to prevent "whale" accounts from starving normal users. The `redis_admin --move-whale-jobs` command can retroactively move jobs from low to bulk priority.

**Sync Completion Detection**: When all per-profile counters reach zero and a `pending_sync_complete:{profile_id}` key exists, `_complete_job()` triggers the `sync_complete` job. An atomic guard (`sync_complete_in_progress:{profile_id}`) ensures only one sync_complete runs per profile at a time.

### Graceful Shutdown (SIGTERM drain)

Job threads are daemons, so whatever is still running when the worker process exits is cut off mid-way. Until 2026-12 the SIGTERM handler cleaned up Redis and exited at once, killing every in-flight job on every deploy, including a concept merge half-way through. Now (`trophies/job_drain.py`, wired in `start_token_keeper`, `_job_worker_loop` and `_run_jobs`):

| Step | What happens |
|---|---|
| SIGTERM | The handler calls `token_keeper.drain()`, then `_cleanup()`, then exits at once with `os._exit(0)`. Not `sys.exit()`: that lets daemon job threads keep running through interpreter shutdown, which first waits for every thread pool (the orchestrator fetches pages on one), so an overrun's old thread ran on beside its re-queued copy for as long as a PSN call took. A second signal is ignored (handling it would interrupt the first handler on the same thread); the platform's SIGKILL is the hard stop |
| No new jobs | Draining turns on (under the lock-error lock, so a pending lock-error restart is abandoned rather than undoing it). Workers poll with `BRPOP ... timeout=JOB_POLL_SECONDS` (2 s), so idle ones stop within one poll. Starting a job and checking for the drain are one step (`JobDrain.start`): a worker that pops a job once draining has begun gets False and pushes it back, untouched and uncounted, to the end the queue is served from |
| In-flight jobs | Each worker's whole loop runs inside `JobDrain.worker_loop()`, and the drain waits until every loop has exited, up to `TOKEN_KEEPER_DRAIN_SECONDS` (default 20, read defensively and clamped to 0 to 290). It counts loops rather than joining `_job_workers`, because a lock-error restart leaves the thread that ran it, and old workers slower than its join, outside that list |
| Overruns | A job still running at the deadline is logged (`OVERRAN the drain`, with type, profile, queue, args) and re-queued to be served next with `skip_counter`, so its per-profile count stays owed by exactly one copy. A worker counts its job only after claiming it back (`JobDrain.claim()`), which returns False once the drain has re-queued it, so its thread, if it finishes before the exit, does not count it again. The dying thread never reaches the `finally` that releases its Redis guard, so the re-queue releases it: `sync_complete_in_progress` for `sync_complete` (or the copy parks itself as pending for 30 minutes) and the per-game lock for `sync_trophies` if this profile still holds it (`job_drain.sync_trophies_lock_key`; otherwise the copy skips the game as a duplicate for 2 minutes). The lock-error retry claims its job back before re-queuing it, so a job the drain already re-queued is not queued twice |
| Edge of the deadline | A job that claimed itself just before the deadline is not an overrun; the drain gives it `COMPLETING_GRACE_SECONDS` (2 s, part of the cleanup margin) to finish counting before the exit. A re-queue that fails (logged `could not be re-queued`) leaves the job with its thread, which still counts it if it finishes before the exit |

**Platform setting (founder).** Render stops a service by sending SIGTERM, then SIGKILL after the service's shutdown delay (default 30 s, up to 300 s). The drain must finish, and cleanup run, inside that delay:

`shutdown delay = TOKEN_KEEPER_DRAIN_SECONDS + cleanup margin`, with `TOKEN_KEEPER_DRAIN_SECONDS` at least the duration most jobs finish within.

- The code default (20 s) fits Render's default 30 s with a 10 s margin, so nothing breaks if the setting is never changed. Keep the margin at 10 s or more.
- Recommended: measure job durations from the worker logs first (`DONE dur=` on every job, `SLOW` above 300 s). Then set the worker's shutdown delay to cover the 99th percentile plus a margin. As a starting point, a 120 s shutdown delay with `TOKEN_KEEPER_DRAIN_SECONDS=105` leaves 15 s for cleanup (a few Redis deletes and re-queues, well under a second) and for the platform. The longest jobs (a whale's slow-path `profile_refresh`) can still overrun; they are re-queued, not lost.

**What the drain cannot do.**

- The deploy that first ships it is still stopped by the old handler, so in-flight jobs on that deploy die as before.
- Exactly-once counting is not exactly-once running. Queues are shared by every TokenKeeper, so a re-queued overrun can be popped by another machine's worker while its old thread is still alive, and its guard was released for the copy. The old thread lives until the exit: the rest of the re-queues, the completion grace (only while some other job is mid-count, usually milliseconds, at most `COMPLETING_GRACE_SECONDS`, 2 s) and `_cleanup()` (a few Redis deletes). The copy is very unlikely to change the catalogue that early: `sync_title_id`, `sync_trophy_groups`, `sync_trophies` and `profile_refresh` each make a PSN call first (`sync_title_id` only gets-or-creates its keyed TitleID row before it), and `sync_complete` pauses 1 s before its first database write. Only a grace that runs long can outlast those. The handler exits with `os._exit` even when the drain or cleanup raises, so an error cannot fall back to the slow exit. An open transaction of the old thread rolls back when the process dies; what it already committed stays, as when any job is cut off. A job that overruns repeatedly is worth investigating from its `OVERRAN` lines rather than raising the deadline blindly.
- A job whose re-queue fails (Redis refusing writes) and whose thread does not finish before the exit is lost, as every in-flight job was before the drain. Its `could not be re-queued` line ends with the whole job as JSON. A counted job (`low_priority`, `medium_priority`, `bulk_priority`) leaves its profile an owed count, so the stuck-sync check never finishes that sync and it needs a hand; `high_priority` and `orchestrator` jobs are not counted, and the stuck-sync check recovers their profiles. To re-queue one by hand:
  1. Wait 30 minutes after the stop. Every guard the dead thread held has expired by then (game lock 2 minutes, `sync_complete` guard 30), and the stuck-sync check has recovered any uncounted job's profile.
  2. If the profile is no longer `syncing`, stop: the next sync redoes the work.
  3. From a worker shell, once per logged line, with the JSON from the line in single quotes: `JOB='<JSON>' python manage.py shell -c "import json, os; from trophies.psn_manager import PSNManager; j = json.loads(os.environ['JOB']); PSNManager.assign_job(j['job_type'], args=j['args'], profile_id=j['profile_id'], priority_override=j['queue_name'], skip_counter=True)"`. `skip_counter`, because the count is still owed; the job settles it when it finishes.
- A hang is not caught: a re-queue blocked on an unresponsive Redis waits until the platform's SIGKILL.
- A worker sleeping through a lock-error restart's cooldown (`DB_LOCK_COOLDOWN`, 30 s) or waiting for the database (`_wait_for_db`) does not wake for the drain, so a shutdown then uses the whole deadline and its job is re-queued as an overrun. Nothing is lost.
- **Deploy overlap.** Render's documented zero-downtime sequence, which covers background workers, starts the new instance first and sends the old one SIGTERM 60 s later ([render.com/docs/deploys](https://render.com/docs/deploys#zero-downtime-deploys)), so a replacement's first start meets the old worker's running key whatever the drain length. A new TokenKeeper checks `token_keeper:running:{MACHINE_ID}` while the module is imported (`token_keeper = TokenKeeper()` at the bottom of `token_keeper.py`), before it signs in to PSN. If the key exists it raises `RuntimeError: TokenKeeper already running for machine ...` and the process exits with status 1. Nothing in the code retries or waits; only the platform starting it again does. The running worker refreshes the key every 60 s (1 hour expiry) and deletes it in `_cleanup()`, after the drain, so a longer drain lengthens the time the new worker cannot start. A worker killed before its cleanup leaves the key for up to an hour. This predates the drain; what Render does with the refused start is checked from the deploy logs before the shutdown delay is raised.

## PSN API Service

`PsnApiService` is a stateless service class that translates between PSN API data structures (from the `psnawp_api` library) and Django models. It is called exclusively by TokenKeeper job methods.

### Endpoints Called

| Endpoint | PSN API Method | Used By |
|----------|---------------|---------|
| `get_profile_legacy` | `user.get_profile_legacy()` | `sync_profile_data` |
| `get_region` | `user.get_region()` | `sync_profile_data` |
| `trophy_titles` | `user.trophy_titles()` | `sync_trophy_titles`, `profile_refresh`, `sync_complete` (health check) |
| `title_stats` | `user.title_stats()` | `sync_title_stats`, `profile_refresh` |
| `trophies` | `user.trophies()` | `sync_trophies` |
| `trophy_groups_summary` | `user.trophy_groups_summary()` | `sync_trophy_groups` |
| `trophy_titles_for_title` | `user.trophy_titles_for_title()` | `sync_title_stats` (title ID resolution) |
| `trophy_summary` | `user.trophy_summary()` | `sync_complete` (health check) |
| `game_title` | `client.game_title()` | `sync_title_id` (concept resolution) |

### Rate Limiting

Rate limiting operates at two levels:

1. **Per-request**: `pyrate_limiter` with `InMemoryBucket` enforces a 1-request-per-3-seconds rate at the HTTP session level (configured in `ProxiedPSNAWP`, `trophies/psn_client.py`).
2. **Per-token rolling window**: A Redis sorted set `token:{token}:{machine_id}:timestamps` tracks API call timestamps. `_get_calls_in_window()` counts calls within the configurable window (default: 300 calls per 900 seconds). Instance selection prioritizes tokens with fewer recent calls.
3. **Rollback on error**: When an API call fails with `HTTPError` or `PSNAWPForbiddenError`, `_rollback_call()` removes the most recent timestamp entry so the failed call does not count against the rate limit budget.
4. **429 handling**: `_handle_rate_limit()` parks the affected instance for 60 seconds by setting `last_health = 0` (making it ineligible for selection) and then restoring it.

### Error Handling

- **Network errors** (`ConnectionError`, `Timeout`): Retried up to 10 times with exponential backoff (4s to 30s) via `@retry` decorator on `_execute_api_call()`.
- **PSN privacy errors** (`PSNAWPForbiddenError`): Sets `psn_history_public = False` and queues a `handle_privacy_error` job that waits 3 seconds then checks if the flag persisted.
- **HTTP errors** (`HTTPError`): Logged to `APIAuditLog`, rate limit counter rolled back, exception re-raised.
- **PSN server errors** (`PSNAWPServerError`): psnawp raises its own exception for 5xx responses (not `requests.HTTPError`). Caught alongside `HTTPError` and converted to `PSNOutageError` to feed the circuit breaker.
- **Database deadlocks**: Re-queued with a 2-second delay. Accumulated via `_record_db_lock_error()`. If the threshold is exceeded within the time window, `_initiate_restart()` gracefully shuts down all threads, waits for DB recovery, and reinitializes.

### Proxy Support

Each token group can route through a different proxy via the `PROXY_IPS` environment variable (pipe-separated, matching the group order). The proxy URL is passed to `ProxiedRequestBuilder` which sets `session.proxies`. On initialization and refresh, `_update_outbound_ip()` asks `api.ipify.org` for each instance's IP **through the PSN client's own session** (`ProxiedPSNAWP.session`), so the dashboard shows the address PSN actually sees.

Until 2026-10 the token refresh rebuilt each client with the proxy passed positionally into psnawp's `headers` slot, so every client went out from the server's own IP about 55 minutes after each worker start (one access-token lifetime minus the 5-minute refresh threshold). The dashboard hid it because its IP check built a separate session from `inst.proxy_url`. `proxy_url` is now keyword-only, and `tests/engine/test_psn_client_init.py` checks every client build in `token_keeper.py` passes it.

### Duplicate Profile Detection

`PsnApiService.update_profile_from_legacy()` includes automatic duplicate detection. If a profile's PSN `account_id` matches an existing profile in the database, the system:
1. Transfers user and Discord linkages from the duplicate to the existing profile
2. Continues the sync on the existing profile
3. Attempts safe deletion of the duplicate (only if it has no trophy data or linked accounts)

This handles PSN username changes where a user might have been tracked under their old username.

## Integration Points

### Badge Evaluation

After sync completion, `evaluate_for_sync(profile, touched_profilegame_ids)` evaluates the grouping-badge
subsystem. It resolves the touched games to their concepts, those concepts to the badge SERIES they appear
in (via `Stage.concepts`, `Stage.concept_bundles` **or** `Stage.trophy_groups`, `stage_has_concept_q`), and
evaluates every live edition of those series.
Badge XP is recomputed from scratch into the standing tables by the same call.

Scoping is by series rather than by badge deliberately: `recompute_standing` REPLACES a series' standing
from only the editions it is handed, so a badge-scoped call would silently zero the editions it omitted.
That invariant now protects TWO stores -- `SeriesEditionStanding` (2026-08) is written as a full replace
per (profile, series) off the same batch, so a badge-scoped call would DELETE the omitted edition's board
row rather than merely zero a JSON key. It never raises -- see `evaluate_for_sync` -- so a badge failure
cannot fail a sync.

### Challenge Progress

Two calls in the **`stats_badges`** phase of `_job_sync_complete()`, each wrapped so a failure is logged and never breaks the sync:

- `challenges.services.challenge_service.detect_for_profile(profile)` completes every A-Z / Job Coverage square whose contract the hunter has now finished (an `EarnedContract` row exists). It **must follow** `check_profile_contracts`, which is what writes that row, or squares finished on this very sync would wait for the nightly sweep.
- `challenges.services.calendar_fill.refresh_for_profile(profile)` refreshes the hunter's Plat Calendar runs from the platinums this sync wrote: the fill set is computed once and each run is contained.

The nightly `process_challenges` is the drift net for both (see [Cron Jobs](../guides/cron-jobs.md#process_challenges)).

### Milestones

`recompute_on_sync(profile)` (the `milestones` app) runs in the **`finishing`** phase, deliberately *after*
`update_profile_trophy_counts()` — several ladders read the denormalized `total_trophies` /
`total_completes` those updaters refresh, so running earlier would evaluate a sync stale. It recomputes
every ladder and reconciles Discord roles **only** when a role-bearing tier was newly crossed, so a routine
sync never re-asserts roles against the bot. Community members only (site account OR verified Discord);
scouts and unregistered synced profiles are skipped. Wrapped so a failure never breaks the sync.

Right after it, still in `finishing`: the newly crossed platinum-count tiers become celebration moments, and
a hunter's FIRST finished sync records its one welcome moment and stamps `Profile.moments_since`
(`moment_service.record_milestones` / `start_moments`, wrapped the same way). Last, so nothing a first sync
awarded is also recorded one by one. See [Celebration Moments](../features/moments.md).

### Deferred Notifications

Platinum and badge notifications are not sent immediately during sync. Instead:

1. During `sync_trophies`, platinum notifications are queued to Redis via `DeferredNotificationService.queue_platinum_notification()` (only for plats earned within the last 2 days).
2. After each game's trophies are synced, `create_platinum_notification_for_game()` creates the actual notification from the queued data.
3. Badge notifications are accumulated during badge evaluation and consolidated in `sync_complete` via `create_badge_notifications()` (highest tier only per series).

### Signal Suppression

The `sync_signal_suppressor()` context manager in `sync_utils.py` uses a thread-local flag to disable the `EarnedTrophy` pre_save signal during sync. This signal normally fires a SELECT query per save to track the previous `earned` value for notification detection. During sync, this is redundant because:
- Platinum notifications are handled by `DeferredNotificationService`
- Earned-flip detection is handled directly in `create_or_update_earned_trophy_from_trophy_data()`

The signal handler checks `is_sync_signal_suppressed()` and skips the expensive query when suppression is active.

### Shovelware Detection

When a platinum trophy is created or updated, `ShovelwareDetectionService.evaluate_game(game)` is called to classify the game. The game object is then refreshed from DB (`game.refresh_from_db()`) because the service uses queryset `.update()` which does not modify the in-memory instance. Downstream in-app notification logic checks `game.is_shovelware` to suppress notifications for shovelware titles. (Discord platinum pings include shovelware; see below.)

### Discord Notifications

Platinum pings are **one consolidated embed per sync**, not one per platinum (a hunter clearing a stack of short games used to ping the channel a dozen times in one sync).

1. During `sync_trophies`, `create_or_update_earned_trophy_from_trophy_data()` calls `queue_platinum_announcement(profile_id, earned_trophy_id)` for each newly earned platinum on a profile with a `discord_id`, earned within the last 2 days. It adds the id to the `pending_discord_plats:{profile_id}` Redis Set.
2. In `sync_complete` (`stats_badges` phase, after the completeness re-queue and before `evaluate_for_sync`), `flush_platinum_announcements(profile)` reads and deletes the Set in one MULTI, re-checks each id against the DB (still earned, owned by this profile, earned within the last 2 days) and sends ONE embed via `send_platinums_earned_notification()`. A single platinum keeps the classic message. Several become one list:

   - **Order**: rarest first by PSN earn rate.
   - **Stacks**: one line per concept; regional/platform stacks of one game collapse to a single line marked "(×N)" showing the stack's rarest rate.
   - **Cap**: 10 lines, and Discord's 4096-character description limit (measured in UTF-16 units), plus "…and N more". The title and the "N more" both count platinums, not lines.
   - **Art** (single or batched): the rarest platinum is the headliner. Its trophy icon is the thumbnail; its game's landscape art from the shared chain, `Concept.get_landscape_url()` (trusted IGDB screenshots, then artworks, then PSN `bg_url`), falling back to the cover chain, is the large image.

**Gotchas**: shovelware platinums are INCLUDED (they used to be dropped when every platinum was its own ping); rarest-first ordering sinks them, since shovelware runs common, into the "…and N more" tail. An earn rate of `0.0` is the model default for "PSN has not reported one yet", so those sort after every known rate. A completeness re-queue returns before the flush, so the follow-up `sync_complete` sends the whole batch together. A sync that dies before flushing leaves the Set behind; the flush re-applies the 2-day window (`PLATINUM_NEWS_WINDOW`), so a later sync never pings stale platinums, and the Set expires after 24h with no new platinums.

### ConceptTrophyGroup Sync

During `sync_trophy_groups`, after creating TrophyGroup records for a game, `ConceptTrophyGroupService.sync_for_game()` creates or updates the concept-level trophy groups that ratings use. It reads the game's concept again first: PSN was asked in between, and a merge may have moved the game.

### High Sync Volume Banner

The health loop calls `_check_high_sync_volume()` which uses hysteresis logic to set/clear a `site:high_sync_volume` Redis key. This drives a site-wide banner informing users that sync times may be longer than usual. Activation threshold: 10+ profiles with 200+ pending jobs. Deactivation threshold: fewer than 5 such profiles.

### Health Check Mismatch Circuit Breaker

Prevents infinite retry loops for games whose earned trophy counts persistently disagree with PSN's `trophy_summary` response.

**Detection**: During `sync_complete`, the health check compares per-platform earned counts against PSN's authoritative numbers. When a mismatch is found, the affected games are re-queued for sync and a follow-up `sync_complete` is scheduled. Each re-queue increments a per-profile retry counter in Redis (`health_mismatch_retries:{profile_id}`).

**Behavior when limit reached**: After `MAX_MISMATCH_RETRIES` (3) attempts on the same mismatch, the games are skipped with a `skipping unresolvable mismatch` log entry rather than re-queued again. The sync still finalizes (badges, contracts, notifications, milestones) so the rest of the user's data stays current; only the games causing the loop are deferred.

**Recovery**: The retry counter expires after 24 hours, so the next routine `refresh_profiles` cron run will get a fresh attempt. Most unresolvable mismatches turn out to be PSN-side data quality issues (deleted/private games, region edge cases) that resolve on their own.

### PSN Outage Circuit Breaker

Detects PSN infrastructure outages (502/503/504 errors) and prevents profiles from being incorrectly marked as errored for systemic problems.

**Detection**: Each 5xx gateway error from `_execute_api_call()` records a timestamp to the `psn:5xx_timestamps` Redis sorted set. When 5 or more errors accumulate within 60 seconds, the circuit breaker trips: `site:psn_outage` is set in Redis and `_psn_outage_active` is set in memory.

**Behavior when open**:
- `_execute_api_call()` short-circuits immediately with `PSNOutageError` (no API call made)
- Job handlers catch `PSNOutageError` and apply outage recovery instead of setting error status
- Outage recovery flips `sync_status` back to `synced` and clears progress fields but does NOT touch `last_synced`, so the user-visible "last synced" value stays truthful. Profiles are picked up by the cron on their normal tier cadence (premium 6h, basic 12h, etc.) once they cross the threshold
- `PSNManager.initial_sync()` and `profile_refresh()` skip queueing during outage
- `refresh_profiles` cron exits early
- Manual sync triggers return 503 with a friendly message
- Verification flows return 503 with PSN-down messages
- A site-wide error banner is displayed via the `psn_outage` context processor

**Recovery (half-open debounce)**: The health loop calls `_check_psn_outage()` every 60 seconds. While the outage flag is active, it probes PSN by hitting two endpoints back-to-back: a lightweight `trophy_summary` AND a `trophy_titles(limit=1)` call against a known synced profile. Both must succeed for the probe to count. Recovery requires **3 consecutive successful probes** (~3 minutes of sustained recovery) before the breaker resets: Redis flags are cleared, the in-memory flag is set to False, the probe-success counter is reset to 0, and the banner disappears. A single failed probe resets the counter to 0 and we stay fully open. Profiles with backdated `last_synced` are picked up by the `refresh_profiles` cron on its next run after recovery.

**Why two endpoints + debounce**: The original single-probe implementation cleared the banner the instant one `trophy_summary` call succeeded, which during partial PSN outages produced a flapping banner: the probe would win the coin flip within 60 seconds while user-facing syncs continued to fail. Probing the heavier `trophy_titles` service in addition catches degraded title-list endpoints that healthy `trophy_summary` calls would have hidden. Requiring 3 consecutive successes (with the counter resetting on any failure) ensures we only declare recovery when PSN is sustainably back, not just briefly available.

**Manual override**: `python manage.py redis_admin --clear-psn-outage` clears the flag immediately.

## Gotchas and Pitfalls

### SQLite Bucket in psnawp

`ProxiedRequestBuilder` and `ProxiedAuthenticator` intentionally **do NOT call `super().__init__()`**. The base classes create an SQLite-backed rate limiter bucket which spawns a daemon Leaker thread. In a multi-threaded environment, this causes "database is locked" errors. The proxied subclasses replicate the parent initialization manually with `InMemoryBucket` instead.

Because they copy psnawp's `__init__`s instead of calling them, **every psnawp or pyrate-limiter upgrade must re-check them** against psnawp's own `RequestBuilder`, `Authenticator` and `PSNAWP`. A mismatch fails silently until a client is built: psnawp 3.0.1 moved to pyrate-limiter 4, whose `Limiter` rejects the old `raise_when_fail`/`max_delay` arguments, so every client build would have raised `TypeError` and stopped all syncs while CI stayed green. `tests/engine/test_psn_client_init.py` now builds real clients (no network), compares their attributes with psnawp's classes and checks the limiter still paces calls across threads. Still run a real local sync after any upgrade.

### psnawp Exception Hierarchy vs requests

psnawp does NOT raise `requests.HTTPError` for HTTP errors. It has its own exception tree rooted in `PSNAWPError`: `PSNAWPForbiddenError` for 403, `PSNAWPServerError` for 5xx, `PSNAWPTooManyRequestsError` for 429, etc. Any code in `_execute_api_call()` that handles HTTP status codes must catch BOTH `requests.HTTPError` (for direct requests calls) and the corresponding `PSNAWP*Error` (for psnawp-wrapped calls). Missing one will cause errors to fall through to the generic `except Exception` handler.

### NPSSO Lifetime (the dashboard's NPSSO Age)

The NPSSO cookie is the credential that actually expires, and **nothing renews it**: every login sends it to Sony and gets back a fresh access token (about 1 hour) and refresh token (10 days), but never a new cookie (checked 2026-10: the login response sets only Akamai's `_abck`/`bm_*` cookies). The only fix for an expired cookie is signing in to that PSN account again and copying a new NPSSO into `TOKEN_GROUPS`.

The dashboard used to show the refresh token's expiry, which reset on every login and every worker start, so it always looked nearly full and said nothing about the cookie. It now shows **NPSSO Age**, from `trophies/services/npsso_age.py`:

- The age counts from the cookie's first successful login, stored in Redis under the token's fingerprint with no TTL, so it survives restarts. A new cookie gets a new fingerprint and starts at 0.
- It turns amber at `NPSSO_WARN_DAYS` (75) and red at `NPSSO_DANGER_DAYS` (85). Sony's real lifetime is not published (psnawp says about 2 months; ours have lasted longer), so these are a starting point.
- When Sony rejects a cookie (psnawp's "npsso code has expired or is incorrect" error, Sony's code 4165), its age is stored under `token_keeper:npsso:rejected:*` and logged as `NPSSO <fingerprint> rejected by Sony at N days`. Those records are the evidence for moving the warning points, with one caveat: Sony uses the same error for a cookie that was revoked (signed out everywhere, password changed) or mistyped, so an early rejection is not necessarily the natural lifetime.
- If Redis cannot answer, the age shows as Unknown (never as a brand-new 0 days), and logins carry on.
- Ages for cookies already in use when this shipped (2026-10) start from that deploy, so they read young for their first cycle.
- Rotate a couple of tokens at a time on different weeks so they can never all expire together.

### Never Log a Token

A logged NPSSO is a working PSN login for anyone who can read the logs. Identify tokens with `token_fingerprint()` (`trophies/util_modules/cache.py`, SHA-256; the first 12 characters in log lines), which is also `APIAuditLog.token_id`. `tests/engine/test_npsso_age.py` fails if a `logger` call in `token_keeper.py` or `npsso_age.py` uses a `token`, `npsso` or `npsso_cookie` value anywhere in its arguments without wrapping it in `token_fingerprint()`. It cannot see a message built in a variable first, so keep log messages inline.

### One Title, Several Trophy Lists

A `title_stats` entry is matched to Games through `Game.title_ids`, and one title can carry several trophy lists (regional lists, for one). `PsnApiService.update_profile_game_with_title_stats` stores the play stats on every list the hunter owns and skips the rest: it never creates a ProfileGame and never saves an unowned list's Game. It returns True only when the hunter owns every list of the title and none of their concepts needs a refresh. An unowned list keeps the answer False on purpose: False sends the title through `trophy_titles_for_title`, and that is also what links an owned list whose `title_ids` lack the title id (a newly synced list, say). Until December 2026 the function returned at the first unowned list, so an owned list later in the loop never got its play time. Stats lost that way are not backfilled: a list gets them the next time a sync walks its title (a full walk, or a follow-up walk after the hunter plays it again). `tests/engine/test_title_stats_playtime.py` pins this.

### PSPC Platform Handling

Several jobs contain the pattern: `game.title_platform[0] if not game.title_platform[0] == 'PSPC' else game.title_platform[1]`. PSPC (PlayStation PC) is not a valid platform for PSN API calls. When a game's first platform is PSPC, the code falls back to the second platform entry (typically PS4 or PS5).

### sync_complete Atomic Guard

Only one `sync_complete` can run per profile at a time, enforced by the `sync_complete_in_progress:{profile_id}` Redis key with `nx=True`. If a second sync_complete is triggered while one is running, the pending data is stored and the duplicate is skipped. The follow-up sync_complete will be triggered by `_complete_job()` when it detects the pending key after the first one finishes.

This same key doubles as a UI-facing "finalizing" signal: `ProfileSyncStatusView` reads it (only when `sync_status == 'syncing'`) and surfaces `is_finalizing: true` in the JSON response. The hotbar uses this to swap "Syncing..." for "Finalizing..." once the bar hits 100% and the post-sync pipeline (health check, badges, contracts, milestones, dashboard cache) is running. The signal also correctly toggles back off if the health check finds a trophy count mismatch and re-queues child jobs, since the `finally` block at the end of `_job_sync_complete()` always clears the key before re-queueing.

### Finalize Sub-Phase Tracking

`_job_sync_complete()` writes a machine-readable phase string to `finalize_phase:{profile_id}` at each meaningful boundary so the UI can show the user what's actually happening instead of an opaque "Finalizing...". The phases (in order) are:

| Phase | Triggered before | Hotbar badge | Home page copy |
|-------|------------------|--------------|----------------|
| `health_check` | The `trophy_summary` health check call | `Verifying...` | "Verifying your trophy data with PSN..." |
| `stats_badges` | `update_plats()`, `update_profilegame_stats()`, `evaluate_for_sync()` | `Badges...` | "Updating stats and awarding badges..." |
| `finishing` | `update_profile_trophy_counts()`, `recompute_on_sync()` (milestones), status flip, cache invalidation, sig render | `Wrapping up...` | "Wrapping things up..." |

The key is set with the same 1800s TTL as `sync_complete_in_progress` and is cleared in the same `finally` block so they always travel together. `ProfileSyncStatusView` exposes the current phase as `finalize_phase` in the JSON response (only populated when `is_finalizing` is true). The hotbar shows the phase verb directly in the badge (no "Finalizing..." prefix, since the phase label already implies finalization and the badge is too narrow on mobile to fit the longer string); the home page progress card shows the friendlier copy in its phase text element.

If the health check finds a mismatch and re-queues, the early-return path passes through the same `finally`, so the key is cleared and the phase indicator naturally goes away while the bar drops back below 100%. When the second `sync_complete` runs, the phases tick through again from the top.

### Deadlock Recovery Behavior

When a deadlock occurs in `sync_complete`, the profile is NOT marked as `error`. Instead, `last_synced` is backdated by 10 days and `sync_status` is set to `synced`. This causes the cron job to pick the profile up for a normal `profile_refresh` on its next run, avoiding the need for manual intervention.

### Progress Bar Race Condition Prevention

The two-phase job assignment pattern (count first, set target, then assign) prevents a race condition where `_complete_job()` could detect zero remaining jobs and trigger `sync_complete` before all jobs have been assigned. The `sync_orchestrator_pending` flag provides additional protection during the gap between the orchestrator job being queued and actually executing.

### Concept Assignment Fallback Chain

Every game must end up with a Concept by the end of sync, even when PSN can't tell us anything useful about it. There are five layered fallbacks, applied in order:

**Entry-gate classification (during the slow-path walk in `_profile_refresh_slow_path`):**

- **Legacy-only platform** (PS3/PSVITA/PSVR/PSVR2): a `PP_N` default concept is minted inline via `Concept.create_default_concept()` and best-effort IGDB-enriched. These games never enter `sync_title_stats` because there is no PSN endpoint that can map them back to a real concept.
- **Modern platform** (PS4/PS5): the game is queued for `sync_title_stats` → `trophy_titles_for_title` → `sync_title_id`. The walk does NOT mint a stub inline, because `title_ids` gets populated downstream by that pipeline.

**`_job_sync_title_id()` multi-layered fallback:**

1. Normal path: resolve via PSN `game_title` API, create Concept from details
2. Error code returned: detect Asian language from title, create default concept (`PP_N` format)
3. `game_title` returns None / sparse: same language detection + default concept
4. Exception thrown: exception recovery block checks `game.concept is None` and creates default concept

**Final safety net (`_job_sync_complete` orphan reconciliation):**

5. Before the IGDB drain runs, `sync_complete` queries for any `Game` on this profile with `concept IS NULL`. For each, it mints a `PP_N` stub and defers IGDB enrich. This catches the one path the above layers can leak: a modern game that appears in `trophy_titles` but is NOT returned by PSN's `title_stats` (never-played or hidden modern title), so `sync_title_id` was never queued and none of the in-flow fallbacks fired. Without this step the fingerprint-level concept-less recovery would force slow path on every sync without making progress.

This defensive chain ensures no game is left without a concept, which would break downstream features (badges, Review Hub, dashboard rendering, etc.). The `manage.py backfill_default_concepts` command remains as a manual backstop for one-off cleanup, though in steady state it should find zero rows.

### Token Instance Selection and Locking

`_get_instance_for_job()` uses a Redis SET NX lock (`instance_lock:{machine_id}:{group_id}:{inst_id}`) with a 5-minute expiry as a safety net. After acquiring the Redis lock, it double-checks `inst.is_busy` in memory. If the in-memory flag was already set by another thread, the Redis lock is released immediately. This two-layer locking prevents both cross-machine and cross-thread conflicts.

### Database Errors: what is run again

Judged by the server's error code, in `trophies/util_modules/db_errors.py`. The class alone misleads: a session ended in the middle of a statement arrives as an `InternalError`.

| Error | What the worker does |
|---|---|
| Deadlock, lock timeout | Queue the job again after 2 s, uncounted. No limit: somebody else got through, so the next try can too |
| Lost session (connection dropped, server restart, `transaction_timeout`) | Wait for the database, queue the job again. The fifth loss of the same job (`MAX_SESSION_LOSSES`), each within an hour of the one before, gives it up: logged as an error with its arguments, and taken off the hunter's pending count so the rest of the sync can finish. It gets no `DONE` line and no progress |
| Anything else | Logged, counted, not run again |

**A job method that catches everything must raise these first** (`if is_transient(e): raise`), before it counts progress: the second run does the counting. And it must be safe to run twice. `_job_sync_title_id` queues IGDB enrichment as soon as it has created a concept, because the second run finds that concept already there.

A failed move marks the game `concept_stale`, so the next sync looks its concept up again. A move refused because both concepts hold content does not: it would be refused every time until staff resolve it.

A title sync saves as it goes, so one that was given up may have saved part of its work. The move itself is all or nothing. What is left depends on how far it got:

| Last try stopped | Left | Picked up by |
|---|---|---|
| Before or during the move, game without a concept | No concept | The same sync's `sync_complete`, which places it |
| Before or during the move, game on a concept | The game where it was, perhaps a new PSN concept with no games | `sync_title_id`, queued again: the game is still on a `PP_` stub, still `concept_stale`, or its title ID is still not on its concept |
| After the move | The game in its new place, perhaps without its title ID on the concept or its regions rebuilt | `sync_title_id` as above if the title ID is missing; the nightly region jobs for the rest |

It is queued again when a hunter's sync next reads that title's play stats. For a hunter already synced, that means after they play it again. To find one, search the logs for `given up`, which names the title ID and the game. If the session was lost in a merge, the `merge attempt failed` lines before it name the two concepts.

### DB Connection Management

Worker threads rely on Django's `CONN_MAX_AGE=600` for connection lifecycle management. Django automatically closes and reopens connections older than 600 seconds via `ensure_connection()`. With N worker threads, this means N persistent DB connections recycled every 10 minutes.

**History**: Previously, every job worker iteration called `connection.close()` in the `finally` block to prevent pool exhaustion. This was removed because it forced a new TCP+TLS handshake per job, causing significant CPU overhead on the database at scale (24 workers = dozens of TLS handshakes/second).

### Stuck Syncing Detection (Single-Instance)

The `_check_stuck_syncing_profiles()` health loop check uses a Redis lock (`stuck_sync_check_lock`, 90s TTL, NX) to ensure only one TokenKeeper instance runs the check per cycle, preventing duplicate `sync_complete` job assignments when multiple TK instances are active.

### API Audit Log IP Lookup

`log_api_call()` in `cache.py` makes a synchronous HTTP call to `api.ipify.org` on every successful API call to record the outbound IP. This adds latency to every API call and could cause issues if the ipify service is slow or down. The call is skipped for error cases.

### Trophy Sync Per-Game Lock

`_job_sync_trophies()` acquires a Redis lock `sync_trophies_lock:{np_communication_id}` before executing. This prevents concurrent sync_trophies for the same game (which can happen when health-check re-queuing dispatches multiple jobs for games sharing a concept), avoiding AB/BA deadlocks in `ShovelwareDetectionService`'s concept-sibling updates.

## Management Commands

### `start_token_keeper`

```bash
python manage.py start_token_keeper
```

Launches the TokenKeeper singleton process. Blocks forever with a sleep loop, printing stats every 60 seconds. Registers SIGINT/SIGTERM handlers for graceful shutdown (cleans up Redis state). This is the primary way to run TokenKeeper in production.

### `token_keeper_control`

```bash
python manage.py token_keeper_control --start
python manage.py token_keeper_control --stop
python manage.py token_keeper_control --restart
```

Alternative control mechanism for the singleton. Mutually exclusive flags. Note: since TokenKeeper is a singleton, `--start` on an already-running instance will error.

### `redis_admin`

Key TokenKeeper-related operations:

```bash
# Flush all queues, profile jobs, locks, deferred jobs, active profiles
python manage.py redis_admin --flush-token-keeper

# Flush locks and pending state for a specific profile
python manage.py redis_admin --flush-complete-lock <profile_id>

# Get/set the bulk priority threshold
python manage.py redis_admin --get-bulk-threshold
python manage.py redis_admin --set-bulk-threshold 3000

# Move whale profile jobs from low_priority to bulk_priority
python manage.py redis_admin --move-whale-jobs
```

## Cache Keys / Redis Keys

### Token & Instance State

| Key Pattern | Type | TTL | Description |
|-------------|------|-----|-------------|
| `token_keeper:running:{machine_id}` | string | 3600s | Singleton guard, refreshed every health loop (never once a shutdown has begun: cleanup deletes it, and a late refresh would refuse replacements for the hour) |
| `token_keeper:instance:{machine_id}:{group_id}:{inst_id}:token` | string | none | Stores raw NPSSO token for each instance |
| `token_keeper:pending_refresh:{machine_id}:{group_id}:{inst_id}` | string | 3600s | Flag: instance needs refresh but was busy |
| `token_keeper_stats:{machine_id}` | pub/sub channel | n/a | Real-time stats broadcast |
| `token_keeper_latest_stats:{machine_id}` | string (JSON) | 60s | Latest stats snapshot for dashboard polling |
| `instance_lock:{machine_id}:{group_id}:{inst_id}` | string | 300s | Atomic token acquisition lock |
| `token_keeper:npsso:first_seen:{fingerprint}` | string (epoch) | none | When this NPSSO first logged in; the dashboard's NPSSO age |
| `token_keeper:npsso:rejected:{fingerprint}` | string (JSON) | none | `rejected_at` and `age_days` when Sony first rejected this NPSSO |

### Rate Limiting

| Key Pattern | Type | TTL | Description |
|-------------|------|-----|-------------|
| `token:{token}:{machine_id}:timestamps` | sorted set | auto-pruned | Rolling window of API call timestamps |

### Job Queues

| Key Pattern | Type | Description |
|-------------|------|-------------|
| `orchestrator_jobs` | list | Highest priority queue |
| `high_priority_jobs` | list | Health checks, privacy errors |
| `medium_priority_jobs` | list | Trophy groups, title stats, title IDs |
| `low_priority_jobs` | list | Normal sync_trophies |
| `bulk_priority_jobs` | list | Whale account sync_trophies |

### Per-Profile Sync State

| Key Pattern | Type | TTL | Description |
|-------------|------|-----|-------------|
| `profile_jobs:{profile_id}:{queue}` | string (int) | none | Count of pending jobs per queue per profile |
| `active_profiles` | set | none | Set of profile IDs with pending jobs |
| `pending_sync_complete:{profile_id}` | string (JSON) | 21600s (6h) | Stores `touched_profilegame_ids` and `queue_name` for deferred sync_complete |
| `sync_started_at:{profile_id}` | string (timestamp) | 7200s (2h) | When the sync began (for grace period in stuck detection) |
| `sync_orchestrator_pending:{profile_id}` | string | 1800s (30m) | Flag: orchestrator job queued but not yet executed |
| `sync_complete_in_progress:{profile_id}` | string | 1800s (30m) | Atomic guard: prevents concurrent sync_complete. Also surfaced via the sync status API as `is_finalizing` so the hotbar can show "Finalizing..." while the post-sync pipeline runs. |
| `finalize_phase:{profile_id}` | string | 1800s (30m) | Sub-phase string written by `_job_sync_complete()` at each boundary (`health_check`, `stats_badges`, `finishing`). Surfaced via the sync status API as `finalize_phase`; cleared in the same `finally` block as `sync_complete_in_progress`. |
| `sync_queued_games:{profile_id}` | set | 7200s (2h) | Dedup set of np_communication_ids already queued |
| `sync_trophies_lock:{np_communication_id}` | string | 120s | Per-game lock to prevent concurrent sync_trophies |
| `deferred_jobs:{profile_id}` | list | 86400s (1d) | Deferred jobs for later execution |

### Sync Health & Completeness

| Key Pattern | Type | TTL | Description |
|-------------|------|-----|-------------|
| `trophy_completeness_check:{profile_id}` | string | 21600s (6h) | Cooldown: prevents repeated trophy completeness checks |
| `group_completeness_check:{profile_id}` | string | 21600s (6h) | Cooldown: prevents repeated group completeness checks |

### Site State

| Key Pattern | Type | TTL | Description |
|-------------|------|-----|-------------|
| `site:high_sync_volume` | string (JSON) | 300s | Banner flag: high sync volume detected |
| `sync:bulk_threshold` | string (int) | none | Configurable threshold for bulk_priority routing (default: 5000) |

### Deferred Notifications (used by sync pipeline)

| Key Pattern | Type | Description |
|-------------|------|-------------|
| `pending_platinum:{profile_id}:{game_id}` | string (JSON) | Queued platinum notification for a specific game |
| `pending_badges:{profile_id}` | list (JSON) | Accumulated badge notifications for consolidation |

## Related Docs

- [Dashboard System](../features/dashboard.md)
- [Review Hub](../features/review-hub.md)
- [Community Hub](../features/community-hub.md)
- [IGDB Integration](igdb-integration.md): the enrichment hook that runs after new concepts are created
