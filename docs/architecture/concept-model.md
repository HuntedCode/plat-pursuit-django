# Concept Model System

The Concept model is the central abstraction that unifies PlayStation games sharing the same trophy list. When Sony publishes a game on multiple platforms (e.g., PS4 and PS5), each platform version is a separate `Game` record in PlatPursuit, but they all share the same "concept" in the PSN API. The `Concept` model captures this grouping so that ratings, reviews, roadmaps, badges, IGDB enrichment, and other user-facing content are scoped to the logical game rather than a specific platform stack. This means a user's review of "God of War Ragnarok" applies whether they played the PS4 or PS5 version.

## Architecture Overview

The system has four core models and several supporting relationships:

1. **Concept**: The logical game entity. Identified by `concept_id` (from the PSN API, or a `PP_` prefix for stub concepts). Groups one or more `Game` records. All user-facing content (ratings, reviews, roadmaps, IGDB enrichment) is scoped to Concept, not Game.
2. **Game**: A specific platform release. Has a FK to `Concept` (nullable, PROTECT since 2026-11: deleting a Concept that still has Games raises). `add_concept()` moves a Game to another Concept and, when that empties the old one, merges it into the new one. The move and the merge are one transaction: both happen or neither does.
3. **TitleID**: Links PSN title IDs (per-platform identifiers) to the system. Used during sync to look up concept details from the PSN API and for deduplication.
4. **GameFamily**: A lightweight cross-generation grouping layer. Unlike Concept (which merges content), GameFamily groups related Concepts WITHOUT merging them. Each Concept in a family retains its own comments, ratings, and checklists.

The most critical operation in the system is the **merge**: when the last Game leaves a Concept, everything hunters and staff put on it moves to the Concept the Game went to, and the empty one is deleted. It runs under row locks, refuses when both hold content no rule can combine, and checks itself before it deletes anything ([Merging two Concepts](#merging-two-concepts-checked_merge)).

## File Map

| File | Purpose |
|------|---------|
| `trophies/models.py` (`Concept`) | `Concept` model: fields, `absorb()`, `create_default_concept()`, `add_title_id()`, slug generation |
| `trophies/models.py` (`Game`) | `Game` model: fields, `add_concept()` |
| `trophies/models.py` (`TitleID`) | `TitleID` model |
| `trophies/models.py` (GameFamily) | `GameFamily` model (keyed on `igdb_id`, populated via IGDB enrichment) |
| `trophies/services/psn_api_service.py` | `create_concept_from_details()`: creates or retrieves a Concept from PSN API response data; `update_profile_game_with_title_stats()`: checks for stale concepts during sync |
| `trophies/token_keeper.py` | `_job_sync_title_id()`: the sync pipeline entry point that calls `create_concept_from_details()`, `game.add_concept()`, and `Concept.create_default_concept()` |
| `trophies/management/commands/backfill_default_concepts.py` | One-time backfill command for games missing concepts |
| `trophies/services/igdb_service.py` (`_link_concept_to_family`) | GameFamily linking — runs on every IGDB match acceptance, keyed on `igdb_id` |
| `trophies/services/checked_merge.py` | Moving Games and merging Concepts: `reassign` (behind `Game.add_concept`), `merge` (behind `Concept.merge_in`), `Plan` and `apply_plan` for several Games at once |
| `trophies/services/catalogue_locks.py` | The lock order every one of those follows, as a checked rule |
| `trophies/services/concept_anchor_service.py`, `join_review_service.py`, `concept_split_service.py` | The callers that move several Games: anchoring, staff decisions on join reviews, compilation splits |
| `trophies/util_modules/db_errors.py` | Which database errors are worth running the same work again for |
| `trophies/services/concept_merge.py` | The relationship `REGISTRY` (every relationship into Concept and ConceptTrophyGroup, classified) and the only deletion routes: `guarded_delete`, `exempt_delete` |
| `trophies/catalogue_guard.py` | The model-level delete guard: `Concept`/`ConceptTrophyGroup` refuse a plain `delete()` without a token from `concept_merge` or `checked_merge` |

## Data Model

### Concept

| Field | Type | Notes |
|-------|------|-------|
| `concept_id` | CharField(50), unique | PSN concept ID (e.g., `"234783"`) or stub ID (e.g., `"PP_42"`) |
| `unified_title` | CharField(255) | Display name. Cleaned by `clean_title_field()` on save |
| `title_ids` | JSONField (list) | Accumulated PSN title IDs associated with this concept. Merged during `absorb()` |
| `family` | FK to GameFamily (nullable, SET_NULL) | Cross-generation grouping. Inherited during `absorb()` if the target has none |
| `publisher_name` | CharField(255) | Publisher from PSN API |
| `release_date` | DateTimeField (nullable) | Used for badge `most_recent_concept` tracking |
| `genres` | JSONField (list) | Genre tags from PSN API |
| `subgenres` | JSONField (list) | Subgenre tags from PSN API |
| `descriptions` | JSONField (dict) | `{"short": "...", "long": "..."}` from PSN API |
| `content_rating` | JSONField (dict) | ESRB/PEGI rating data |
| `media` | JSONField (dict) | Screenshots and video URLs from PSN API |
| `bg_url` | URLField (nullable) | PSN landscape background URL (`GAMEHUB_COVER_ART` or `BACKGROUND_LAYER_ART`). Used as share-card backdrops. Only available for modern titles (PS4/PS5) that go through the `sync_title_stats` pipeline |
| `concept_icon_url` | URLField (nullable) | PSN portrait cover art (`MASTER` media). Primary source for game cover images shown in browse cards, game detail headers, and all other portrait/square containers |
| `guide_slug` | CharField(50, nullable) | Link to external guide |
| `guide_created_at` | DateTimeField (nullable) | Guide creation timestamp |
| `slug` | SlugField(300), unique, nullable | URL-friendly slug for Review Hub pages. Auto-generated from `unified_title` on first save, with collision handling via counter suffix |

**Indexes**: `concept_id`, `unified_title`, `publisher_name`, `release_date`, `slug`

### Game (Concept-related fields only)

| Field | Type | Notes |
|-------|------|-------|
| `concept` | FK to Concept (nullable, PROTECT) | The concept this game belongs to. Assigned via `add_concept()` |
| `concept_lock` | BooleanField (default False) | Admin lock on an existing assignment. When True, `add_concept()` leaves the game where it is unless called with `force=True` (staff actions) |
| `concept_stale` | BooleanField (default False) | Flag for concept re-lookup on next sync. Checked in `update_profile_game_with_title_stats()` |
| `title_ids` | JSONField (list) | PSN title IDs for this specific game (separate from Concept.title_ids) |

### TitleID

| Field | Type | Notes |
|-------|------|-------|
| `title_id` | CharField(50), unique | PSN title ID string (e.g., `"PPSA01501_00"`) |
| `platform` | CharField(10) | Platform code (`"PS4"`, `"PS5"`, etc.). Can be corrected during sync if it mismatches the Game's platform |
| `region` | CharField(10) | Content-id prefix (`"EP"`, `"UP"`, ...), blank when unknown. Trusted only when `region_source` is `"dataset"`; a fallback for title IDs no store sells. See [trophy-list-regions.md](trophy-list-regions.md) |
| `region_source` | CharField(10) | `"dataset"` when `populate_title_ids` wrote `region`; blank otherwise (auto-created, or written by the old sync) |
| `store_regions` | JSONField (list) | Regions of the storefronts that sell this exact title ID, from the store walk |
| `store_checked_at` | DateTimeField (null) | When every storefront last answered. Null: not walked yet |

**Indexes**: `title_id`, `region`

### GameFamily

| Field | Type | Notes |
|-------|------|-------|
| `canonical_name` | CharField(255), indexed | Display name for the family grouping |
| `admin_notes` | TextField | Internal notes for staff |
| `is_verified` | BooleanField | Whether the grouping has been staff-verified |
| `created_at` | DateTimeField (auto) | Creation timestamp |
| `updated_at` | DateTimeField (auto) | Last modification timestamp |

### ~~GameFamilyProposal~~ (removed in Phase 2.6)

The proposal model was deleted when GameFamily switched to a deterministic
IGDB-id-keyed creation model. No proposal / review queue exists anymore —
families are created inline during IGDB enrichment via `get_or_create`. See
[Game Family System](../features/game-family.md) for the full flow.

## Key Flows

### Concept Assignment During Sync (`_job_sync_title_id`)

1. Token Keeper resolves the `Game` and `TitleID` for the sync job
2. Platform mismatch check: if `TitleID.platform` does not match `Game.title_platform`, the Game's platform is trusted and the API call uses the corrected platform. If successful, `TitleID.platform` is updated at source
3. PSN API is called to get concept details via `game_title` endpoint
4. If the API returns valid details (no `errorCode`):
   - `PsnApiService.create_concept_from_details()` does `get_or_create` on `Concept` using `concept_id = f'PSN_{psn_id}'` (prefixed so PSN ids never collide with IGDB raw ids that share the integer space). Distinct from `'PP_'` (stub concepts via `Concept.create_default_concept`).
   - `concept.update_release_date()` and `concept.update_media()` populate metadata
   - `game.add_concept(concept)` assigns the concept (and merges the one it leaves empty)
   - `concept.add_title_id()` records the title ID association
   - `region_service.after_title_id_synced()` rebuilds the list's region label and regional flag (and its unit's), and queues the store walk for a title ID never walked. See [trophy-list-regions.md](trophy-list-regions.md)
   - At sync_complete, `_try_igdb_enrich` runs per-game anchoring: each Game in the PSN concept gets `match_game` -> `anchor_game_to_canonical(game, raw_id)`, moving the Game to its per-version `str(raw_igdb_id)` slot. The PSN concept is merged away once empty. A concept whose lock or connection was lost stays queued for the next sync. Compilations whose individual games don't IGDB-match fall back to concept-level `enrich_concept` so the PSN concept still gets an IGDBMatch.
5. If the API returns an error or fails:
   - `Concept.create_default_concept(game)` creates a stub concept (`PP_N`)
   - `game.add_concept(default_concept)` assigns it
6. Exception recovery: if anything fails and the game still has no concept, a default concept is created as a last resort

### Moving a Game: `Game.add_concept(concept)`

1. No `concept`: nothing happens. A Game with `concept_lock` and a concept stays put unless `force=True`
2. Already there: `concept_stale` is cleared
3. Otherwise, in one transaction: lock the Game and both Concepts, move the Game (clearing `concept_stale`), give the new Concept the Game's trophy groups if it has none, reopen its title review, and merge the old Concept if it is now empty
4. Caches are cleared, and the merge is logged, only after the commit

It raises when the merge is refused or fails, and then the Game is where it was. Decisions read the database under the locks, never the caller's possibly older instance. The caller's instances are updated only on success.

### Merging two Concepts (`checked_merge`)

| Step | What happens |
|---|---|
| Lock | Both Concepts, the doomed one's trophy groups, the lists holding it, and every row that will move or be dropped, with that row's partner on the survivor |
| Judge | Every **collision** (both hold a row for the same hunter, list or trophy group) is decided at once. Any that no rule can settle refuses the whole merge, naming the rows (`MergeConflictError`) |
| Drop | Duplicates that hold nothing a person wrote are deleted |
| Move | `Concept.absorb(other)` re-points the rest. It only moves rows; nothing but `checked_merge` may call it |
| Check | Nothing may be left on the doomed Concept, and every row recorded before the move must be on the survivor or be an approved drop. Compared by primary key, never by count (`MergeInvariantError`) |
| Delete | The doomed Concept goes, with only empty duplicate trophy groups and IGDB rows describing another game |

**Collision rules.** When both Concepts hold:

| Both hold | Outcome |
|---|---|
| A rating of the same trophy group by one hunter | The survivor's stands if the other holds only scores: no quick take, hidden flag, report or moderation history. Its recommendation is copied if the survivor's is blank. Otherwise refused |
| A review of the same group by one hunter | Always refused (the review system is frozen) |
| A roadmap for the same group | An empty shell (below) is dropped. Two written ones refuse |
| An entry in the same list | Dropped in a Collection when both are in the same section and no note is lost (a lone note is copied). Ranked lists, different sections and two different notes refuse |

Also refused: another concept's content sitting on a trophy group that would be dropped, and one hunter's two rows for the same group. A refusal is not retried by sync. Staff resolve the conflict and move the Game again.

**IGDB rows travel with the match.** Companies, genres, themes, engines and franchises are a projection of one `IGDBMatch`. They move only when the survivor has no match of its own; otherwise they describe a different game and go with the doomed Concept.

### Locks and who takes part (`catalogue_locks`)

Every catalogue operation locks downwards through one order and never goes back up, so two of them cannot deadlock:

`SPLIT` (advisory) → `GAME` → `CONCEPT` → `TROPHY_GROUP` (the doomed one's) → `GAME_LIST` → `MERGE_ROWS` (tables in registry order), and by primary key within a level.

The module keeps a ledger per transaction and raises `LockOrderError` for a lock out of order, an upgrade, or one taken inside a nested savepoint. Those are bugs in the caller, not conditions to handle.

**A writer that puts a hunter's or staff content on a Concept calls `hold_concept(concept_id)` first**, inside its transaction and before it reads anything. It takes a light lock (`FOR KEY SHARE`) that writers share and a merge waits for, and returns False if the Concept is gone. Ratings, reviews, roadmaps, list entries and trophy-group syncs do. Without it nothing saved is lost (Postgres checks the foreign key at commit), but the hunter sees an error or the two can deadlock. Moderation never waits for a Concept: it locks the report and its rating.

An operation's transaction may stay open `CATALOGUE_TRANSACTION_TIMEOUT_SECONDS` (120 s, PostgreSQL 17 and later). Past that the server ends the whole **session**; the work is rolled back, and Django opens a new connection for the next query.

### Moving several Games (`Plan`, `apply_plan`)

Anchoring a Concept, approving a join review, splitting a compilation and both anchoring commands move several Games. They run in two parts:

1. **Plan**, without locks: every IGDB call, and where each Game should go. The plan remembers what it read
2. **Apply**, in one transaction: take every lock, check that what the plan read is still true, move all Games, then merge every Concept that ended up empty. All of it, or nothing

If something changed in between, the plan is `PlanStale`: it is made once more, then the error is raised. Rows that must only exist if the moves do (a stamp, a resolved review) are written by the `record` callback, inside the transaction.

A planner has two things to declare besides its moves:

- `expect_match(target, igdb_id)`: the plan is only good while the target still has that IGDB match
- `refer_to(game, concept)`: `record` will write a row pointing at these (a join review). Postgres locks both when such a row commits, so they must be locked with the rest or two operations can deadlock

A merge re-points a join review at the surviving Concept, which may stand for another IGDB version. Approving such a review is refused, because it would describe that Concept as the review's version. Clear the review's proposed concept and approve again: the right Concept is then found or created.

Nothing may call IGDB or wait on Redis while catalogue locks are held. The IGDB client raises in tests and logs an error in production. A stub made under locks takes its id from `Concept.next_stub_id()` beforehand.

### Deleting a Concept or a trophy group (`concept_merge`)

A concept and its trophy groups carry hunters' content, and a plain delete cascades all of it away. So both models refuse `delete()` on an instance, a queryset or a related manager (`UnguardedDeleteError`) unless the caller holds a token naming exactly those rows, and only `concept_merge` and `checked_merge` issue tokens.

| Route | When | What it checks |
|---|---|---|
| `guarded_delete(concept)` | Cleanup with no canonical target, the admin's "Delete if empty", the anchor service's losing stub | Locks the concept, then its trophy groups (pk order). Counts games and every **protected** relationship in the registry, on the concept and on each of its groups. Any count refuses (`DeletionRefused`, naming them). Empty groups, empty roadmap shells and IGDB rows go with it |
| `guarded_delete(trophy_group)` | The curated group service removing a pack | Locks the concept, then the group. Counts only that group's own rows (ratings, reviews, written roadmaps, stage membership): a group can go while its concept keeps content elsewhere |
| `exempt_delete(concept, reason)` | `DEMO` (`seed_career_demo`) | A closed set of one: the concept id must carry the demo prefix |
| `checked_merge.merge` | The last Game left | The merge's own checks, above |

To delete several Concepts in one transaction, call `lock_concepts(pks)` with all of them first.

A writer that commits a row pointing at the concept or group before the locks is counted. One that commits after waits on them (Postgres checks the foreign key at commit, and needs a key-share lock on the parent), then fails once the delete commits. Nothing saved is lost either way.

**An empty roadmap shell** is one nobody has written in: every content field at its default, `last_edited_by` null, and no child rows of any kind (steps, guides, collectibles, revisions, notes, note reads, edit locks, hidden authors, trial writers). It is derived from the model, so a field added later counts as content until classified otherwise.

### Default Concept Creation (`Concept.create_default_concept`)

`Concept.next_stub_id()` does the first two steps and returns the next ID; `create_default_concept()` does the rest, or takes a `concept_id` the caller already got.

1. Uses a Redis atomic counter (`pp_concept_counter`) for thread-safe unique ID generation
2. If the counter key does not exist in Redis, initializes it from the database by finding the max numeric suffix among existing `PP_*` concept IDs (`SET NX` to avoid race conditions)
3. Increments the counter and attempts `Concept.objects.create()` with ID `PP_{next_id}`
4. If `IntegrityError` (collision), retries up to 5 times with the next incremented ID
5. The stub concept gets `unified_title` set to `"{game.title_name} ({platforms})"` and `concept_icon_url` from the game's icon

### Slug Generation (on `Concept.save`)

1. Only runs if `self.slug` is empty and `self.unified_title` is set
2. Slugifies the title, truncated to 280 characters
3. Falls back to `"concept-{concept_id}"` if slugification produces an empty string (e.g., for Asian-character-only titles)
4. Appends `-1`, `-2`, etc. if the slug collides with an existing Concept

### TitleID Addition (`Concept.add_title_id`)

1. Locks the row and retries once after a lost lock or connection (two attempts, 0.5 s apart), so concurrent sync workers add to the list in turn
2. Appends the title ID to the list only if not already present
3. Updates `self.title_ids` in-memory after the atomic save

## Integration Points

- **Token Keeper** (`trophies/token_keeper.py`): The sync pipeline calls `_job_sync_title_id()` for each game during profile sync. This is where concepts are created, assigned, and reassigned. Health check at sync completion ensures every game has a concept.
- **PSN API Service** (`trophies/services/psn_api_service.py`): `create_concept_from_details()` does `get_or_create` on Concept from PSN API data using `concept_id = f'PSN_{psn_id}'` (prefixed to avoid colliding with IGDB raw-id slots). `update_profile_game_with_title_stats()` detects stale concepts and triggers re-sync.
- **Rating System** (`trophies/services/rating_service.py`): `UserConceptRating` is scoped to Concept + ConceptTrophyGroup. Its cache is cleared once a merge commits.
- **Review System**: archived and frozen. `Review` rows still move in a merge, and any collision refuses it.
- **Roadmap System**: one `Roadmap` per Concept and trophy group (staff-authored platinum guides). Moved in a merge; two written ones for the same group refuse it.
- **IGDB Integration**: `IGDBMatch` is 1:1 with Concept and is transferred in a merge if the surviving concept lacks one, with the company, genre, theme, engine and franchise rows that come from it. `Concept.get_cover_url(size)` / `Concept.cover_url` property returns the PSN MASTER icon (`concept_icon_url`) for non-stub concepts, else constructs an IGDB cover URL from the matched game's `igdb_cover_image_id` (trusted matches only). Note: this per-concept helper is NOT the primary cover-art entry point at render time. `Game.display_image_url` is the single source of truth for templates and prefers **trusted IGDB cover first**, then falls back to `concept.concept_icon_url` → `game.title_image` → `game.title_icon_url`.
- **Badge System**: `Stage.concepts` (M2M) defines which concepts count toward badge completion. `Badge.most_recent_concept` tracks the newest game in a badge series. Both move in a merge, as does `Stage.trophy_groups`.
- **GameFamily**: Families are now keyed deterministically by `GameFamily.igdb_id`. On IGDB match acceptance, `IGDBService._link_concept_to_family()` creates (or joins) the family by `igdb_id` and reassigns the concept. Orphaned families are cleaned up in the same step. Backfill via `python manage.py backfill_game_families_from_igdb`. No cron or heuristic matcher runs; the old `core/services/game_family_service.py` was removed.
- **Review Hub**: Uses `Concept.slug` for URL routing to game pages (ratings, reviews, discussions).

## Gotchas and Pitfalls

- **A new relationship to Concept or ConceptTrophyGroup needs three things**: an entry in `concept_merge.REGISTRY` (what a merge does with it, whether its rows stop a deletion, and why), a branch in `Concept.absorb()` if it moves, and a row maker in the two tests that go through the registry one entry at a time (`test_concept_merge.py`, `test_checked_merge.py`). Tests fail until all are there. Forget the branch and the merge refuses instead of losing the rows.

- **What the merge's checks cannot see**: content edited in place, or a row deleted and created again, inside `absorb()`. Tests compare content for that.

- **Never call `absorb()` yourself, and never set `game.concept` directly.** Neither takes the locks, resolves collisions or checks anything. Use `game.add_concept`, or a `Plan` for several.

- **A lost lock or connection is the caller's to retry.** `add_concept` raises it. In code that catches everything, let `db_errors.is_transient(exc)` through first: sync runs the whole job again ([token-keeper.md](token-keeper.md), Database Errors).

- **Never delete a Concept or trophy group directly.** `delete()` raises `UnguardedDeleteError` outside `concept_merge`, in code, the shell and the admin alike. Use `guarded_delete`. A new exemption is a design decision, not a convenience: a test pins which file uses which one. Raw SQL and `_base_manager` deletes get round the guard and stay an operational rule (a test pins that no app code does either).

- **`concept_lock` keeps automation out, not staff.** `add_concept()` leaves a locked Game where it is unless called with `force=True`, which the admin form and the staff actions do. A locked Game with no concept still accepts one.

- **`concept_stale` is a re-sync trigger, not a data quality flag.** It signals that the game's concept should be re-looked-up on the next sync pass. It is checked in `update_profile_game_with_title_stats()` and cleared by `add_concept()`. Setting it does not invalidate any caches or user data.

- **Stub concepts (`PP_*`) are intended to be temporary.** Games that fail PSN API lookup get a default concept so the system can function. These should be re-resolved on subsequent syncs. `update_profile_game_with_title_stats()` returns False for `PP_` concepts so they get queued for concept refresh.

- **Trophy groups merge first, by `trophy_group_id`.** A duplicate group goes with the doomed Concept, and everything hanging off it cascades. So `absorb()` moves ratings, reviews, roadmaps and badge-stage membership onto the survivor's own group before that.

- **Redis counter for default concept IDs can drift.** If Redis is flushed or restarted, the `pp_concept_counter` key disappears. On next use, `next_stub_id()` re-initializes from the database max. The `SET NX` ensures only one worker initializes it, but there is a brief window where multiple workers could race on initialization.

- **Slug collisions for Asian-character titles.** If `slugify()` produces an empty string (common for CJK titles), the fallback `"concept-{concept_id}"` is used. This means the URL is less human-readable but still functional and unique.

- **`cover_url` vs `bg_url` are not interchangeable.** `Concept.get_cover_url()` (exposed as the `cover_url` property) returns a portrait image for display in square/portrait containers. Priority: `concept_icon_url` (PSN MASTER) > trusted IGDB cover. `bg_url` is deliberately **excluded** from this chain because it's landscape art (GAMEHUB_COVER_ART) and crops badly in portrait containers. If you want the landscape background specifically (e.g. share-card backdrops), use `concept.bg_url` directly.

- **A rolled-back savepoint leaves `transaction_timeout` running.** Postgres restores the setting but not the timer, and the timer survives into the connection's next transaction. `catalogue_locks` switches it off before setting it; do the same anywhere else that sets it.

- **A joined row in `select_for_update()` is locked too, and checked again after a wait.** Joining a Concept or a trophy group there can deadlock with a merge, or find nothing because the row moved. Lock the row alone, or name it with `of=`.

## Management Commands

| Command | Purpose | Usage |
|---------|---------|-------|
| `backfill_default_concepts` | Create stub concepts for games that have no concept assigned | `python manage.py backfill_default_concepts [--dry-run]` |
| `backfill_game_families_from_igdb` | One-shot historical pass: populate `GameFamily` records from existing accepted IGDB matches. Live path (`_apply_enrichment`) handles new matches automatically. | `python manage.py backfill_game_families_from_igdb [--dry-run]` |
| `cleanup_empty_concepts` | Delete gameless concepts. With a canonical target it locks, rechecks and merges; without one the guarded delete decides, and a concept still holding content is kept and reported (the dry run shows the same verdict) | `python manage.py cleanup_empty_concepts [--dry-run] [--pp-only] [--concept-id ID] [--limit N]` |
| `anchor_concepts` | Anchor PSN concepts to their IGDB versions, batch by batch. A failed batch moves nothing and the run goes on | `python manage.py anchor_concepts [--dry-run] ...` |
| `refresh_anchored_concept_versions` | Re-match anchored concepts and move Games that belong to another version, to a new `<id>-N` if another family has the slot. A whole concept whose slot is taken is reported as an error. Deliberately separate trophy lists of one version (`<id>-2`) stay separate | `python manage.py refresh_anchored_concept_versions [--dry-run] [--concept-id ID] [--limit N]` |
| `check_catalogue_integrity` | Read-only (Postgres enforces it): lists gameless concepts that still hold hunters' content, which a merge cut off part-way used to leave. Run before and after a deploy and compare | `python manage.py check_catalogue_integrity` |

`backfill_default_concepts`, `cleanup_empty_concepts` and both anchoring commands exit non-zero when any unit failed, so an `&&` chain stops. Run them from the worker's shell: a long run in the web service shares its memory with page requests.

## Related Docs

- [Gamification](gamification.md): Badge stages reference Concepts via `Stage.concepts` M2M
- [Review Hub](../features/review-hub.md): Uses `Concept.slug` for game-scoped ratings, reviews, and discussions
- [IGDB Integration](igdb-integration.md): Per-concept enrichment via `IGDBMatch`, `ConceptCompany`, `ConceptGenre`, `ConceptTheme`, and `ConceptEngine`
- [Roadmap System](../features/roadmap-system.md): one per trophy group; replaced the legacy checklist system on game detail pages
