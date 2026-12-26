# Redis Keys Reference

Complete map of all Redis key patterns used across PlatPursuit. The system uses a single Redis instance with two access layers: raw Redis (via `redis_client`) for the sync pipeline and Django cache (via `django.core.cache`) for application caching.

## Two Redis Layers

| Layer | Access | Prefix | Purpose |
|-------|--------|--------|---------|
| Raw Redis | `redis_client` from `trophies/util_modules/cache.py` | None (bare keys) | Job queues, sync state, locks, rate limiting, deferred notifications |
| Django Cache | `django.core.cache.cache` | `{KEY_PREFIX}:1:` (from settings) | Page data, leaderboards, notifications, analytics |

Both layers share the same Redis instance but use different key naming conventions. Raw keys are unprefixed; Django cache keys are auto-prefixed by the cache backend.

---

## Raw Redis Keys

### Job Queue System (Lists)

Workers consume from all 5 queues via priority-ordered `brpop`.

| Key | Type | TTL | Purpose |
|-----|------|-----|---------|
| `orchestrator_jobs` | List | None | Profile-level orchestration jobs (highest priority) |
| `high_priority_jobs` | List | None | Health checks, urgent re-queues |
| `medium_priority_jobs` | List | None | Title stats, title IDs, trophy groups |
| `low_priority_jobs` | List | None | Default `sync_trophies` jobs |
| `bulk_priority_jobs` | List | None | Whale profiles' `sync_trophies` jobs (lowest priority) |

**Files**: `trophies/psn_manager.py`, `trophies/token_keeper.py`

### Per-Profile Job Tracking

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `profile_jobs:{profile_id}:{queue}` | String (int) | None | Count of pending jobs per profile per queue |
| `active_profiles` | Set | None | Profile IDs with at least one pending job |
| `deferred_jobs:{profile_id}` | List | 86400s (1d) | Deferred job payloads waiting for current sync to finish |

`{queue}` is one of: `low_priority`, `medium_priority`, `bulk_priority`.

**Files**: `trophies/psn_manager.py`, `trophies/token_keeper.py`

### Sync State

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `sync_started_at:{profile_id}` | String (timestamp) | 7200s (2h) | Unix timestamp when sync began; used for queue position and stuck-sync detection |
| `sync_orchestrator_pending:{profile_id}` | String (flag) | 1800s (30m) | Set before orchestrator job runs; prevents stuck-sync false positives |
| `sync_queued_games:{profile_id}` | Set | 7200s (2h) | `np_communication_id` values already queued this cycle (deduplication) |
| `pending_sync_complete:{profile_id}` | String (JSON) | 21600s (6h) | `{touched_profilegame_ids, queue_name}` waiting for jobs to drain |
| `sync_complete_in_progress:{profile_id}` | String (NX lock) | 1800s (30m) | Prevents duplicate concurrent `_job_sync_complete` runs. Also read by `ProfileSyncStatusView` to expose `is_finalizing` so the hotbar can show "Finalizing..." once the bar hits 100% |
| `finalize_phase:{profile_id}` | String | 1800s (30m) | Sub-phase string (`igdb_enrich`, `health_check`, `stats_badges`, `milestones`, `challenges`, `finishing`) written by `_job_sync_complete()` at each boundary. Read by `ProfileSyncStatusView` and surfaced as `finalize_phase` so the UI can show "Finalizing... (Badges)" instead of just "Finalizing..." |
| `region_walk:queued:{title_id}` | String (flag) | 86400s (24h) | A title ID's store walk is queued; kept after a FAILED lookup as a cooldown until the nightly retries it, deleted on success. A day because a lookup can wait hours on the bulk queue. Stops a refill or a second sync queueing it twice. See [trophy-list-regions.md](../architecture/trophy-list-regions.md) |
| `region_walk:chain` | String (flag) | 7200s (2h) | A `resolve_title_regions` refill chain is alive (taken with `nx`, refreshed by every refill and every walk job the chain queued), so a second run cannot start a second chain |
| `profile:{profile_id}:pending_igdb_enrich` | Set (concept IDs) | 21600s (6h) | Concepts created during a profile's sync that are queued for IGDB enrichment. Populated by `_job_sync_title_id` each time a new Concept is created; drained at the top of `_job_sync_complete` so matching runs after every sibling Game has been attached. Ids are removed one by one as they finish; one whose lock or connection was lost stays for the next sync. 6h TTL is a safety net for crashed/interrupted syncs — the default `enrich_from_igdb` cron picks up any remaining un-enriched concepts. |
| `sync_job_session_losses:{profile_id}:{job_type}:{hash of args}` | String (int) | 3600s (1h) | How often this exact job lost its database session. At `MAX_SESSION_LOSSES` (5) the worker gives it up instead of queuing it again. |
| `sync_error_streak:{profile_id}` | String (int) | 30d | Consecutive failed sync attempts. Incremented by `sync_backoff.record_failure` (from `Profile.set_sync_status('error')`), at most once per backoff window; cleared when `sync_complete` succeeds |
| `sync_error_backoff:{profile_id}` | String (flag) | 1h doubling per streak, max 7d | Present while an `error` profile is backing off; `refresh_profiles` skips it in every pass. Manual syncs ignore it |
| `stuck_sync_check_lock` | String (NX lock) | 90s | Ensures only one TK instance runs stuck-sync detection per cycle |

**Files**: `trophies/psn_manager.py`, `trophies/token_keeper.py`, `trophies/views/sync_views.py`, `trophies/services/sync_backoff.py`

### Sync Completeness Cooldowns

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `trophy_completeness_check:{profile_id}` | String | 21600s (6h) | Prevents repeated re-queuing when games have 0 Trophy records |
| `group_completeness_check:{profile_id}` | String | 21600s (6h) | Prevents repeated re-queuing when games have 0 TrophyGroup records |
| `orphan_group_check:{profile_id}` | String | 21600s (6h) | Prevents repeated re-queuing when a game's trophies reference a `trophy_group_id` with no matching TrophyGroup row (orphaned/missing DLC groups) |
| `list_refetch:{game_id}` | String (NX) | 86400s (24h) | Per GAME, not per profile: the library walk re-fetches a list PSN says is longer than our Trophy rows at most once a day (`PsnApiService.needs_list_refetch`), so a list one fetch cannot complete never re-fetches on every walk |

**Files**: `trophies/token_keeper.py`, `trophies/services/psn_api_service.py`

### Locks

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `sync_trophies_lock:{np_communication_id}` | String (NX) | 120s | Per-game mutex preventing concurrent `sync_trophies` for same game |
| `shovelware_concept_lock:{concept_id}` | String (NX) | 10s | Short mutex for bulk concept-level shovelware status updates |
| `instance_lock:{machine_id}:{group_id}:{instance_id}` | String (NX) | 300s | Atomic per-instance acquisition lock for token assignment |

**Files**: `trophies/token_keeper.py`, `trophies/services/shovelware_detection_service.py`

### Token Keeper Lifecycle

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `token_keeper:running:{machine_id}` | String | 3600s (refreshed every 60s) | Heartbeat proving this machine's TokenKeeper is alive |
| `token_keeper:instance:{machine_id}:{group_id}:{instance_id}:token` | String | None | Raw NPSSO token for each instance slot |
| `token_keeper:pending_refresh:{machine_id}:{group_id}:{instance_id}` | String | 3600s | Flag indicating instance needs token refresh but was busy |
| `token_keeper_latest_stats:{machine_id}` | String (JSON) | 60s | Latest stats snapshot for admin monitoring page |
| `token_keeper_stats:{machine_id}` | Pub/Sub channel | N/A | Real-time stats broadcasting channel |

**Files**: `trophies/token_keeper.py`

### API Rate Limiting (Sorted Sets)

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `token:{token}:{machine_id}:timestamps` | Sorted Set | Sliding window (900s default) | Unix timestamps of API calls in rolling window; enforces `MAX_CALLS_PER_WINDOW` (300) |
| `token:{token}:timestamps` | Sorted Set | None | Simplified version without `machine_id`; used by `log_api_call()` for `calls_remaining` |

**Files**: `trophies/token_keeper.py`, `trophies/util_modules/cache.py`

### Deferred Notifications

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `pending_platinum:{profile_id}:{game_id}` | String (JSON) | 7200s (2h) | Queued platinum notification; created at sync completion |
| `pending_badges:{profile_id}` | List (JSON items) | 3600s (1h) | Badge context dicts queued for consolidation |
| `pending_discord_plats:{profile_id}` | Set (EarnedTrophy ids) | 86400s (24h) | Platinums earned this sync awaiting the ONE Discord ping. Added per game by `queue_platinum_announcement`; read and deleted in one MULTI by `flush_platinum_announcements` in `sync_complete` |

**Files**: `notifications/services/deferred_notification_service.py`, `trophies/discord_utils/discord_notifications.py`

### Site-Wide Flags

| Key Pattern | Type | TTL | Purpose |
|-------------|------|-----|---------|
| `site:high_sync_volume` | String (JSON) | 300s (refreshed while active) | `{activated_at, heavy_count}` for high sync volume banner |
| `site:psn_outage` | String (JSON) | 600s (refreshed while active) | `{activated_at, machine_id}` circuit breaker flag for PSN outages |
| `psn:5xx_timestamps` | Sorted Set | 120s | Rolling window of PSN 5xx gateway error timestamps for circuit breaker detection |
| `sync:bulk_threshold` | String (int) | None (persistent) | Threshold for moving whale profiles to `bulk_priority`; default 5000 |

**Files**: `trophies/token_keeper.py`, `plat_pursuit/context_processors.py`, `trophies/management/commands/redis_admin.py`

### Leaderboard Sorted Sets

Incrementally updated via signals, fully rebuilt by `update_leaderboards` cron every 6 hours.

| Key Pattern | Type | Purpose |
|-------------|------|---------|

> **Deleted 2026-08:** EVERY `lb:*` key. The Redis leaderboards were replaced wholesale by Postgres
> standing tables in badge cutover 5b.4 (see [leaderboard-system.md](../architecture/leaderboard-system.md)).
> Nothing reads or writes them; the keys will simply expire or can be dropped by hand. The note below is
> the earlier, partial removal that preceded it -- the four `lb:progress:*` keys moved to
> indexed Postgres columns on `ProfileBadgeStanding` / `SeriesBadgeStanding`, joined later in the same
> migration by `ProfileCareerStanding` (Career XP) and `ProfileEditionStanding` (the per-edition slices of
> the two badge boards). None of the four has a Redis equivalent, and none ever will -- a store per
> (board x country x edition) is the multiplication that design avoids. See
> [leaderboards-rebuild](../design/rebuild/leaderboards-rebuild.md).

**Files**: none -- all three (`redis_leaderboard_service.py`, `xp_service.py`, and the gamification signals) were deleted in badge cutover 5b.4.

### Challenge Optimizer build line

A fair first-come line for whole-catalogue badge builds ("All badges", a whole type), at most `build_line.SLOTS`
at once across the site. Raw Redis because the Django cache API has no sorted sets. Nothing here needs a TTL to
stay correct: every member is cleared by AGE on the next look (`_prune`), so a crashed build or a hunter who
closed the tab cannot hold anything for long however busy the line is.

| Key Pattern | Type | Purpose |
|-------------|------|---------|
| `planner:catalogue-holders` | Sorted set | The builds running now, one lease each, scored by start time. A lease older than `LEASE_SECONDS` (120s) is cleared on the next look, freeing the slot of a build that died mid-run |
| `planner:catalogue-line` | Sorted set | Waiting tickets scored by ARRIVAL, so rank is place in line |
| `planner:catalogue-seen` | Sorted set | The same tickets scored by LAST RE-ASK. One not seen for `HEARTBEAT` (20s) drops out of line (the page re-asks every 2s) |
| `planner:catalogue-owners` | Hash | ticket -> user id, so a ticket only speaks for the hunter it was issued to |
| `planner:catalogue-build-seconds` | String, 1d TTL | Moving average of recent SUCCESSFUL build times, for the "ready in about N seconds" estimate |

**Files**: `challenges/services/build_line.py`

---

## Django Cache Keys

Django auto-prefixes all keys with `{KEY_PREFIX}:1:` from settings. The patterns below show application-level names before prefixing.

### Rarity

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `rarity:community_size` | 3600s | PSN-linked account count — the denominator every rarity grade divides by |

Viewer-independent and slow-moving, so an hour of staleness cannot change a grade noticeably. It
replaced a grouped per-series `COUNT` on every page that grades badges, so this is a query *saved*, not
added. **Tests must delete this key between cases** (`conftest` does, autouse) — otherwise the first
test to grade anything fixes the denominator for the whole session.

### Homepage (Cron-Managed)

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `community_stats_{YYYY-MM-DD}_{HH}` | 7200s | Community stats dict; hourly rotation |
| `featured_games_{YYYY-MM-DD}` | 172800s (2d) | Featured games list; daily rotation |
| `latest_badges_{YYYY-MM-DD}_{HH}` | 7200s | Latest badge awards; hourly rotation |
| `playing_now_{YYYY-MM-DD}` | 172800s (2d) | Currently playing profiles list |
| `featured_badges_{YYYY-MM-DD}` | 172800s (2d) | Featured badges list; daily rotation |
| `featured_checklists_{YYYY-MM-DD}` | 172800s (2d) | Featured checklists list; daily rotation |
| `whats_new_{YYYY-MM-DD}_{HH}` | 7200s | What's New sidebar content; hourly rotation |
| `site_heartbeat_{YYYY-MM-DD}_{HH}` | 7200s | Site Heartbeat stats (incl. ratings totals); hourly rotation; reader falls back one hour |
| `landing_badge_showcase_v2` | 3600s (300s on failure) | Anon landing's medallion shelf: top-earned live SERIES-type badges with custom art, one edition per series. Lazily filled on the request path (bounded) |
| `landing_showcase_card_v1` | 21600s | Anon landing's showcase Profile Card HTML, rendered hourly by `refresh_homepage_hourly` from `LANDING_SHOWCASE_PSN`; landing falls back to a literal fixture |

**Files**: `core/views.py`, `core/management/commands/refresh_homepage_daily.py`, `core/management/commands/refresh_homepage_hourly.py`

All homepage keys use 2x TTL as safety margin (cron refreshes before expiry). Date/hour keying ensures seamless rotation without stale data windows. (`landing_badge_showcase_v2` is the exception: lazily filled, no cron behind it.)

The `site_heartbeat_*` payload also carries every browse-header substance stat (Browse Games,
Trophy Lists, Genres & Themes index, Badges) -- the 2026-08 consolidation; see
[homepage-services.md](homepage-services.md). The short-lived lazy key
`trophy_lists:header_stats` was folded into it and no longer exists.

### Cron Watermarks / Cursors

Position markers, not caches: they carry no payload and losing one costs coverage or a re-scan, never correctness.

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `recalc_earn_rates:cursor` | None | Highest `Game.id` fully processed by the last budget-capped `recalc_earn_rates` run. The next run resumes just past it and wraps, so a job that always hits `--max-minutes` still sweeps the whole catalogue round-robin instead of restarting at id 0 and never reaching the tail. Cleared on a completed pass. Deliberately left alone by `--game-ids` and `--dry-run`. |
| `dlc_detection:last_run` | None | Timestamp watermark for `detect_dlc_and_refresh`; falls back to a 3-day lookback when missing. |
| `contract_detection:last_run` | None | Where the next `process_contracts --all --incremental` pass STARTS: it narrows to `Contract.updated_at > this - CURSOR_GRACE` (1 minute). The stored value is the run's **start** instant, not its end. Advanced on every incremental-mode run -- including a quiet one that finds nothing *changed*, and including a forced FULL pass, which advances **both** keys. **Not** advanced by `--dry-run`, `--contract`, `--user`, or a run that finds no live Contracts at all. |
| `contract_detection:last_full_run` | None | When the last FULL `process_contracts` pass ran (again, its start instant). It is what the 7-day `FULL_SWEEP_INTERVAL` is measured against, and the only key whose *age* can force a full pass. Advanced only by a run that actually was full. (A full pass is also forced whenever *either* key is missing or unreadable, so this is not the sole input to that decision.) |

**Gotcha — the two `contract_detection` keys are not interchangeable.** They answer different questions
and swapping them is silent. The scoping filter used to read `last_full_run`, so every incremental run
re-swept the whole window since the last FULL pass instead of since the last run, while `last_run` was
written by every run and read by nobody. Publishing in waves of 150 and sweeping after each reported
`incremental (150 changed)`, then 300, then 450, then 600 -- each run redoing its predecessor's work.
Nothing was lost (detection only ADDS stamps) and it self-corrected weekly when the forced full pass
moved the stamp, which is why it read as a busy catalogue rather than a bug. Neither key existing is
safe in the same direction: a missing watermark forces a full sweep, never a skipped one.

**Files**: `core/management/commands/recalc_earn_rates.py`, `trophies/management/commands/detect_dlc_and_refresh.py`, `trophies/management/commands/process_contracts.py`

### Game Detail Page

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `game:imageurls:{np_communication_id}` | `CACHE_TIMEOUT_IMAGES` | Image URLs (background, screenshots, content rating) |

**Files**: `trophies/views/game_views.py`, `trophies/models.py`

### Review Hub / Ratings

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `concept:averages:{concept_id}` | 3600s | Aggregated rating averages across all dimensions |
| `concept:averages:{concept_id}:group:{group_id}` | 3600s | Rating averages scoped to a DLC/trophy group |
| `review:recommend:{concept_id}:{group_id}` | 1800s | Recommendation stats `{recommended, not_recommended, total, percent}` |

**Files**: `trophies/services/rating_service.py`, `trophies/services/review_service.py`

### Comments and Checklists

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `comments:concept:{concept_id}` | Invalidate-on-write | Concept-level comment list |
| `comments:concept:{concept_id}:trophy:{trophy_id}` | Invalidate-on-write | Trophy-level comment list |
| `comments:concept:{concept_id}:checklist:{checklist_id}` | Invalidate-on-write | Checklist-level comment list |
| `checklists:concept:{concept_id}` | Invalidate-on-write | Checklists for a concept |
| `banned_words:active` | 300s (5m) | Active banned word list `[{word, use_word_boundaries}]` |

**Files**: `trophies/services/comment_service.py`, `trophies/services/checklist_service.py`

### Game Adder (Typeahead)

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `adder:search:2:{lowercased query}` | 60s | The catalogue half of a typeahead answer: `[{concept_id, title, cover, page_key}]`, capped at `LIMIT` (20) rows |

Keyed on the query and **nothing else** -- not the caller, not the container, not the viewer. That is
what makes the expensive half shareable across every adder on the site, and it is why the
"already in this list" flag is applied to the cached rows AFTER the lookup rather than being baked
into them. A viewer-keyed variant would be a cache that is permanently cold for the whole long tail.

The prefix is `adder:` rather than the `gamelists:search:` it shipped as, because the cached value is
a catalogue answer that was never about lists; a second adder elsewhere should share it. The rename
costs one minute of cold cache and needs no deploy step.

**The `:2:` is a row-shape version, and it moves whenever the row shape does.** `page_key` was added
in 2026-09 so callers could run their membership check against game-page identity rather than concept
pk; a reader holding a pre-deploy entry would `KeyError` on it. Bumping the prefix trades one minute
of cold cache for that, and is preferred to defensive `.get()` reads, which would turn the same
mistake into a silently wrong "already on this list" flag rather than a loud failure.

`page_key` is internal — `ListGameSearchView` strips it before serializing.

**Files**: `gamelists/services/game_search.py`

### Challenge Optimizer

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `planner:pool:v{POOL_SCHEMA}:{profile_id}:{options digest}` | 900s (15m) | One hunter's candidate pool for one set of wizard answers: `{candidates: [[id, progress, fits]], stages: [[id, [[stage key, part, editions]]]], stage_names: {stage key: [series, series name, number, title, type label]}, unobtainable: [id]}` (`unobtainable`: the ids that passed the filters but were dropped, so a must-have among them is not called "outside your filters") |
| `challenges:unobtainable-contracts:v1` | 3600s (1h) | Site-wide JSON list of live contract ids no obtainable game can finish (`picker.unobtainable_contract_ids()`). The optimizer never suggests one. Never invalidated: a staff `is_obtainable` edit shows within about 75 minutes (the set's hour plus a cached pool's 15m) |

Per hunter AND per answers, because the pool is the hunter's uncompleted contracts on their platforms with
their progress and their uncleared badge stages. It does not depend on the runs' state, so filling a square
never invalidates it. **Stored as lists of pairs** because the production cache serializes to JSON (int dict
keys would come back as strings); `planner._hydrate` rebuilds it. Bump `POOL_SCHEMA` when the shape changes.

The build line that guards a whole-catalogue pool build lives in raw Redis: see
[Challenge Optimizer build line](#challenge-optimizer-build-line).

**Files**: `challenges/services/planner.py`, `challenges/services/picker.py`

### Notifications

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `notification:unread_count:{user_id}` | 300s (5m) | Unread notification count |
| `notification:recent:{user_id}` | 60s (1m) | Recent notification dicts for dropdown |

**Files**: `notifications/services/notification_cache_service.py`

### Dashboard Modules

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `dashboard:mod:{module_slug}:{profile_id}:{settings_hash}` | Per-module `cache_ttl` (default 600s) | Lazy-loaded module data; `settings_hash` is MD5 of effective settings. Two invalidation paths: `invalidate_dashboard_cache()` (fast, tracker + default-hash keys, used by hot paths) and `force_flush_dashboard_cache()` (thorough, per-module pattern scan, used by redis_admin command). |
| `dashboard:preview:{module_slug}` | 24 hours | Pre-rendered premium module preview HTML from showcase profile. Flushed by `redis_admin --flush-dashboard`. |
| `dashboard:active_keys:{profile_id}` | ~1 hour | Tracker set of active cache keys for fast O(1) invalidation. |

**Files**: `trophies/services/dashboard_service.py`

### Moderation (Context Processors)

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
**Nothing here any more.** Both keys are gone, and the current moderation count is deliberately
UNCACHED.

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| ~~`mod:pending_reports_count`~~ | — | Gone with the 2026-08 staff strip-down (its navbar link went first). |
| ~~`mod:pending_proposals_count`~~ | — | Removed in Phase 2.6 alongside the `GameFamilyProposal` model. |
| ~~`moderation:open_total`~~ | — | Added and removed in 2026-09, before it ever shipped. |

The navbar's attention count (`moderation_service.open_report_count()`) is two index-served
aggregates on every moderator page render, and it stays that way on purpose: three separate paths
could make the cached version disagree with the Mod Center page it points at, including Django-admin
bulk actions that bypass the service entirely and fire no signal. The audience is about ten accounts.
See the Cache Keys section of [Moderation Center](../features/moderation-center.md) before re-adding
one.

**Files**: `plat_pursuit/context_processors.py`, `trophies/services/moderation_service.py`

### My Pursuit nav markers (Context Processor)

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `career:claimable:<profile_id>` | 300s | How many contracts this hunter can claim -- the nav's count badge. |
| `contracts:latest_announced` | 900s | The newest `announced_at` on the board, SITE-WIDE. One value for every visitor. |
| `career:chalxp:<profile_id>` | 300s | Whether any Job Coverage Challenge square is finished and unclaimed -- the nav's `XP` pill. A bool, read with `is not None`. (It shipped as `1`/`0` on the belief that `cache.get` cannot tell a stored `False` from a miss. It can: `False` round-trips and only `None` is the miss sentinel. The int would not have helped anyway, since `0` is falsy too -- the real hazard is a truthiness read, and no stored type survives that.) |

All three render on every page of the site, which is why they are cached at all -- and why
`contracts:latest_announced` is deliberately not per-user: "is anything new to you" is a comparison between a marker already on
`request.user` and that global maximum, so the per-hunter half costs nothing.

Unlike the moderation count above, these ARE cached, and the difference is the audience: every
signed-in hunter on every page, against about ten moderator accounts.

**Invalidated at every writer**, so the TTLs only bound a MISSED invalidation:

| Key | Cleared by |
|---|---|
| `career:claimable:<id>` | `contract_service.claim` (spends a reward, **on commit** -- clearing inside the transaction lets a concurrent render re-cache the pre-claim count) and `mark_contract_reached` (creates one) |
| `contracts:latest_announced` | `contract_announcer.mark_announced` |
| `career:chalxp:<id>` | `challenges.services.rewards._grant` (spends it, **on commit**) and `challenge_service._recount` (arms it, when a recount finds the completed count has RISEN -- not on every recount, which would spend a DELETE on each of 25 assignments). Also `seed_challenge_demo`'s `--reset`/`--wipe`, which delete runs without going through either writer. |

The challenge pill's query is one `EXISTS`. `chalslot_unclaimed_xp_idx` (`is_completed=True,
xp_redeemed_at IS NULL`, keyed on `challenge`) is the partial index built for it, carrying only the squares in
flight -- so the rows that can answer are a handful however long a hunter's claimed history is. Whether the
planner picks it up has NOT been confirmed with `EXPLAIN` against prod-shaped data; the predicate is
`challenge__profile`, so it has to reach the hunter's runs first. It asks **exactly** `rewards.redeemable_slots`' predicate (they share one `_owed()`),
deliberately: a pill that lit for a square the payout door would skip sends somebody to a page with nothing
to press. One residual staleness window: deleting a `Job` un-owes its squares without going through either
writer, so the pill can be up to a TTL out of date after a staff deletion. Bounded and not wired to a signal. It also has its own
`try/except` returning `False`, because it is the only marker that reads another app's models and the context
processor's blanket handler would otherwise drop all three.

**Precedence**, when more than one is live: the claimable count, then the `XP` pill, then `New`. At `<=1279px`
only one renders (`chrome.css` suppresses the others), because three lozenges on the My Pursuit item
overflow the nav.

`mark_contract_reached` was missing at first, and it is the worse half to lose: the hunter is on the site
WHILE the sync runs, so every page render re-arms the key with a fresh 300s at a zero count moments
before the reward lands. The badge would then be empty for close to the full TTL at exactly the
moment it had something to say -- while `/career/`'s own rail, uncached, already showed the reward. An empty board is cached as an empty string, because `cache.get` cannot tell a
stored `None` from a miss and would re-query on every render.

**Files**: `plat_pursuit/context_processors.py`, `trophies/services/career_attention.py`

### Anniversary

See [anniversary.md](../features/anniversary.md).

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `anniversary:invitation` | 60s | The homepage card's words and window, or `{}` for no card. Dropped when any entry is saved |
| `anniversary:overdue:{position}` | 1h | Limits the "due but unfinished" error to one an hour |

### Fundraiser

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `fundraiser:active_banner` | 60s | Active fundraiser PK (or 0 sentinel) for banner |

**Files**: `plat_pursuit/context_processors.py`

### PayPal Integration

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `paypal_access_token:{PAYPAL_MODE}` | ~8h (`min(expires_in - 300, 28800)`) | PayPal OAuth access token |
| `paypal:sub:{PAYPAL_MODE}:{subscription_id}` | 8h (60s failure marker) | Membership-page subscription snapshot (status / next billing / plan id); busted by every PayPal subscription webhook and by the user's own cancel |

**Files**: `users/services/paypal_service.py`

---

## Redis Admin Flush Commands

The `redis_admin.py` management command provides targeted flush operations for operational debugging.

| Flag | Keys Flushed |
|------|-------------|
| `--flush-index` | All homepage keys: `featured_games_*`, `playing_now_*`, `featured_badges_*`, `featured_checklists_*`, `whats_new_*`, `latest_badges_*` |
| `--flush-game-page {np_id}` | `game:imageurls:{np_id}` |
| `--flush-token-keeper` | All 5 job queues + `profile_jobs:*`, `deferred_jobs:*`, `pending_sync_complete:*`, `sync_started_at:*`, `sync_trophies_lock:*`, `shovelware_concept_lock:*`, `sync_orchestrator_pending:*`, `sync_queued_games:*`, `sync_complete_in_progress:*`, `finalize_phase:*`, `region_walk:*`, `active_profiles`, `site:high_sync_volume`, `site:psn_outage`, `psn:5xx_timestamps` |
| `--clear-psn-outage` | `site:psn_outage`, `psn:5xx_timestamps` |
| `--flush-complete-lock {profile_id}` | `pending_sync_complete:{id}`, `sync_started_at:{id}`, `sync_orchestrator_pending:{id}`, `sync_queued_games:{id}`, `sync_complete_in_progress:{id}`, `finalize_phase:{id}` |
| `--flush-dashboard {profile_id}` | `dashboard:mod:{slug}:{id}` for each registered module |
| `--flush-concept {concept_id}` | Game page keys for all games under the concept |
| `--flush-community` | `review:recommend:*`, `concept:averages:*:group:*` |

**File**: `trophies/management/commands/redis_admin.py`

## Gotchas and Pitfalls

- **Two key namespaces**: Raw Redis keys and Django cache keys live on the same Redis instance but are NOT interchangeable. Use `redis_client` for raw keys and `cache.get/set` for Django cache keys. Using the wrong client will silently miss keys.
- **Django cache prefix**: Django auto-prefixes keys with `{KEY_PREFIX}:1:`. When debugging with `redis-cli`, you'll see something like `:1:community_stats_2024-01-15_14`, not the bare application key.
- **NX locks are not reentrant**: `sync_trophies_lock` and `sync_complete_in_progress` use Redis `SET NX` (set-if-not-exists). If a process crashes without releasing, the TTL is the only recovery mechanism.
- **Sliding window rate limits**: The `token:*:timestamps` sorted sets use `zremrangebyscore` to remove old entries, not TTL-based expiry. They grow unbounded if `zremrangebyscore` stops being called.
- **Pub/Sub is fire-and-forget**: `token_keeper_stats:{machine_id}` is a Pub/Sub channel, not a stored key. Messages are lost if no subscriber is listening.
- **Date-keyed cache rotation**: Homepage keys like `community_stats_{date}_{hour}` use 2x TTL as a safety margin. The cron job writes the new key before the old one expires, ensuring seamless transitions.
- **Invalidate-on-write keys**: Comment and checklist caches have no TTL. They persist until explicitly deleted by the service layer when data changes. If the deletion call is missed, stale data persists indefinitely.
- **redis_admin flush is destructive**: `--flush-token-keeper` kills all active sync jobs. Only use when workers are stopped or you intend to reset the entire sync pipeline.

## Related Docs

- [Token Keeper](../architecture/token-keeper.md): Job queue system, sync state machine, rate limiting
- [Notification System](../architecture/notification-system.md): Deferred notification Redis keys
- [Badge System](../architecture/badge-system.md): Leaderboard cache keys
- [Homepage Services](homepage-services.md): Featured content cache patterns
- [Management Commands](../guides/management-commands.md): `redis_admin` command usage
- [Settings Overview](settings-overview.md): Redis connection configuration
