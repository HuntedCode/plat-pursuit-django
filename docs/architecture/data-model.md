# Data Model

Platinum Pursuit's data model is organized across five Django apps: **trophies** (the core domain: profiles, games, trophies, badges, checklists, comments, reviews), **users** (authentication and subscriptions), **notifications** (in-app and push notifications), **core** (site-wide infrastructure: analytics, email logging, settings), and **fundraiser** (donation campaigns). The central axis of the system is the **Profile > Game > Trophy** chain sourced from PSN, with **Concept** acting as the cross-stack unifier that ties together regional/platform variants of the same game. Nearly all user-facing features (badges, ratings, comments, checklists, challenges) hang off either Profile or Concept.

---

## Core Trophy Hunting Models

These models form the foundation of the platform. They represent PSN data synchronized from the PlayStation API and the relationships between players, games, and trophies.

### Profile
The PSN player identity on the platform. Links to a `CustomUser` via a OneToOne FK (nullable, since profiles can exist before a user registers). Stores denormalized trophy totals (`total_trophies`, `total_plats`, `total_completes`, `avg_progress`: the mean of each game's PSN completion %, not earned / total trophies, since 2026-10-26), sync state (`sync_status`, `sync_progress_value`, `sync_progress_target`), and display preferences (`selected_background` FK to Concept, `selected_theme`, `hide_hiddens`). Also tracks Discord integration (`discord_id`, `is_discord_verified`) and verification state. `moments_since` is when this hunter's celebration moments began (stamped at the end of their first finished sync; null = nothing recorded yet), see [moments.md](../features/moments.md).

Key relationships:
- `user` OneToOne to `CustomUser` (nullable, SET_NULL)
- `recent_plat` / `rarest_plat` FK to `EarnedTrophy`
- `selected_background` FK to `Concept`

### Game
A single PSN trophy list (one per `np_communication_id`). Different regional stacks of the same game are separate Game rows. Key fields include `title_name`, `title_platform` (JSON list of platforms), `title_image`, `region` (JSON list), `title_ids` (JSON list), `defined_trophies` (JSON dict of counts by type), and moderation flags (`shovelware_status`, `is_obtainable`, `is_delisted`, `has_online_trophies`). The `concept_lock` flag prevents sync from overwriting an admin-assigned concept. The `lock_title` flag prevents sync from overwriting an admin-cleaned title. The `trophy_groups_curated` flag marks a list staff split into curated `pp001` DLC groups and stops sync from undoing the split ([Curated Trophy Groups](../features/curated-trophy-groups.md)).

**Title cleaning:** All title/name fields are automatically cleaned on `save()` via model overrides. `clean_title_field()` strips trademark symbols and normalizes Unicode Roman numerals. Game titles additionally use `clean_game_title()`, which also strips PSN suffixes like "Trophy Set" and "Trophies". The `clean_titles` management command runs these same functions in bulk for retroactive cleanup. Both functions live in `trophies/models.py`.

Key relationships:
- `concept` FK to `Concept` (nullable, PROTECT: a Concept with Games cannot be deleted)

### Concept
The cross-stack unifier. All regional/platform variants of the same game share one Concept. Stores publisher info, release date, genres, media URLs, and a `slug` for URL routing. When its last Game moves away, a Concept is merged into the one the Game went to, with everything hunters and staff put on it. Any new model with a relationship to Concept **must** be classified in `concept_merge.REGISTRY` and, if it moves, get a branch in `Concept.absorb()` ([concept-model.md](concept-model.md)).

Key relationships:
- `family` FK to `GameFamily` (nullable)
- Reverse: `games` (Game.concept), `comments`, `checklists`, `reviews`, `user_ratings`, `concept_trophy_groups`, `featured_entries`, `stages` (M2M via Stage), `list_entries` (gamelists.GameListItem.concept)

### Trophy
An individual trophy within a Game. Identified by `trophy_id` (integer, positional within the game) and linked to its Game. Tracks both PSN-global rarity (`trophy_earn_rate`) and platform-specific rarity (`earn_rate`). `earned_count` is the denormalized count of PP users who have earned it. `is_unobtainable` is a staff flag (never written by sync): badges excuse the trophy, see [badge-system.md](badge-system.md) "Excused (unobtainable) trophies".

Key relationships:
- `game` FK to `Game`
- `earned_by` M2M to `Profile` through `EarnedTrophy`

### EarnedTrophy
The through table for Trophy-to-Profile. Tracks whether a specific trophy has been earned by a specific profile, along with earn date, progress data, and a `user_hidden` flag for deleted/hidden games.

Key relationships:
- `profile` FK to `Profile`
- `trophy` FK to `Trophy`

### TrophyGroup
Represents a DLC group within a Game (e.g., "Base Game", "DLC Pack 1"). Identified by `trophy_group_id` ("default" for base game, "001"/"002" for DLC). Stores its own `defined_trophies` count summary.

Key relationships:
- `game` FK to `Game`

### ConceptTrophyGroup
Concept-level abstraction of trophy groups. Unifies DLC groups across game stacks of the same Concept. Used as the scope for ratings and reviews (users rate the base game or a specific DLC separately).

Key relationships:
- `concept` FK to `Concept`

### TitleID
Mapping record for PSN Title IDs. Each record stores a `title_id`, its `platform`, its content-id prefix `region` (trusted only when `region_source='dataset'`), and the store walk's answer (`store_regions`, `store_checked_at`): which storefronts sell it. Used during sync to resolve game identity, and as the source of every trophy list's region (see [trophy-list-regions.md](trophy-list-regions.md)).

### ProfileGame
The join between Profile and Game. Tracks play statistics: `progress` (0-100), `earned_trophies` (JSON dict), `first_played_date_time`, `last_played_date_time`, `has_plat`, `hidden_flag`, and denormalized trophy counts.

Key relationships:
- `profile` FK to `Profile`
- `game` FK to `Game`
- Unique together on (profile, game)

### FeaturedProfile
Admin-managed featured profile display with priority and date range.

### FeaturedGame
Admin-managed featured game display with priority and date range.

### FeaturedGuide
Links a Concept to a featured period with priority for homepage display.

Key relationships:
- `concept` FK to `Concept`

---

## Badge & Gamification Models

Badges are PP's custom achievement system. Staff curate a **series** of games (stages); a hunter earns the
badge by completing them.

> **Rebuilt 2026-08.** A badge is now **series x platform edition**, not one of four tiers. The tier
> models below (`Badge`, `UserBadge`, `UserBadgeProgress`, `StageCompletionEvent`, `ProfileGamification`)
> are RETAINED for rollback and audit but have **no writer anywhere in the codebase**. See
> [badge-system.md](badge-system.md) for how the live engine works.

### The live models

#### PlatformGroup
A platform set that defines an **edition**, e.g. Ultra HD (PS4/PS5) or Legacy HD (PS3/Vita). Carries the
shared visual identity every medallion of that edition draws with (`medallion_shape`, `backing_key`,
`background_image`) plus the routing predicate `matches_platforms()`.

Key fields: `key` (unique), `name`, `platforms` (ArrayField of PSN `title_platform` values),
`exclude_delisted` (Ultra HD counts delisting; Legacy HD does not), `sort_order`, `is_active`.

One seeded row is not an edition: `curated` (`PlatformGroup.CURATED_KEY`, inactive), which gives every curated badge
its medallion look and the platforms its pages name. A platform added to an edition goes on this row too.

#### BadgeSeries
The abstract series-level definition, one row per `series_slug`. Holds the shared identity and the
DEFAULTS each edition inherits. **No `is_live` and no `tier`** -- liveness is per-edition. "Series with a
live edition" (the set the badge pages serve) is `BadgeSeries.objects.live()`; use it rather than a
`group_badges__is_live` join, which duplicates a series per live edition.

Key fields: `series_slug` (unique), `name`, `badge_type`, `completion_policy` (`all` / `min_count`),
`min_required`, `description`, `badge_image`, `holo_badge_image`. `name` is the one label everywhere
(the old `display_series` override was removed in 2026-10).

Key relationships:
- `franchise` / `collection` FK to `Franchise`, `developer` FK to `Company` (drives the coverage audit)
- `submitted_by` FK to `Profile` (credited on `user` badges; their avatar is the art fallback)
- `funded_by` FK to `Profile` (donor credited for the artwork -- what the fundraiser writes)
- `title` FK to `Title` (granted on earning ANY main edition of the series, never by a curated badge)

`former_slugs`: the slugs of deleted series this one replaced (`delete_badge --replaced-by`); their badge page links
redirect here.

#### GroupBadge
**The earnable thing**, of two kinds. A **main edition** is one row per (`BadgeSeries` x `PlatformGroup`). A
**curated badge** (`is_curated`) is hand-made over some of the series' stages: `name`, `stages` (M2M to `Stage`) and
an optional `title` of its own. See [badge-system.md](badge-system.md#curated-badges-owner-2026-12).

`key` says which badge of the series a row is (`ultra-hd`, `mainline`): unique per series, filled by `save()` and
never changed after. Read `key` and the `label` property, not the platform group's key and name, which every
curated badge of a series shares.

Key fields: `is_live` (default False -- hidden until released) and the engine-owned denorms
`earned_count`, `required_stages`, `rarity_pct`, `rarity_rank`, `rarity_class`.

Per-edition overrides, each null-means-inherit: `badge_image_override`, `holo_badge_image_override`,
`funded_by_override`. `badge_override_thumb` (and `BadgeSeries.badge_thumb`) hold the 512px WebP display copy of
the subject art, written by `save()` and never by hand (`trophies/services/badge_thumbs.py`, SW-06). Resolved by `effective_funded_by`, `effective_holo_image`, and `art_layers()` --
which is the single source of truth for medallion composition, because backdrop and shape come from the
`PlatformGroup` and a series alone cannot draw itself.

#### UserGroupBadge
A profile's CURRENT hold. **Binary**: the row exists iff the profile meets the bar, and a revoke DELETES
it. There is no `maintenance` state and no permanent rank -- rank is the live position among current
holders ordered by `earned_at`.

Key fields: `earned_at` (the hunter's COMPLETION date, resynced when a badge's iteration changes),
`created_at` (when WE awarded the row -- use this for "earned this week"), `is_holo`, `is_displayed`,
`mastered_at` (Mastery, phase 4: null = not mastered; stamped on the transition, so it is "Mastered since").

#### GroupBadgeAnnouncement
Append-only marker: one row per (profile, group_badge) ever announced to Discord. Never deleted. Exists
because holds are binary, so a revoke-then-re-earn is indistinguishable from a first earn and would
re-ping a hunter about a badge they have held for a year.

#### SeriesAward / RewardAnnouncement
`SeriesAward`: a profile's CURRENT Full Set or Series Master of a `BadgeSeries` (`kind`, `since`), binary like a
hold. Its own table because the series standing is deleted and rebuilt on every evaluation. `RewardAnnouncement`:
the append-only Discord marker for a mastery (`group_badge`) or a series reward (`series`), once ever. See
[badge-system.md](badge-system.md#mastery-full-set-series-master-phase-4).

#### ProfileBadgeStanding / SeriesBadgeStanding / SeriesEditionStanding / ProfileEditionStanding
The BADGE read-models the leaderboards sort on, all recomputed from scratch by
`badge_xp.recompute_standing` on every evaluation (so they cannot drift). Two further standing stores
land below and are NOT written by that seam -- see the note after the table:

| model | grain | holds |
|---|---|---|
| `ProfileBadgeStanding` | per profile | grand `total_xp`, `badges_held`, `country_code` |
| `SeriesBadgeStanding` | per (profile, series) | `xp`, `progress_bp`, `stages_cleared`/`total`, `advanced_at`, per-edition `group_progress` |
| `SeriesEditionStanding` | per (profile, series, STARTED edition) | that edition's `xp`, `stages_cleared`/`gating_count`, and its OWN `advanced_at` |
| `ProfileEditionStanding` | per (profile, edition) | the same totals pre-sliced, backing the boards' edition filter |

#### ProfileTrophyStanding / ProfileRarityStanding
The two TROPHY read-models, and the exception to everything above: nothing in the sync path writes them.

| model | grain | holds | writer |
|---|---|---|---|
| `ProfileTrophyStanding` | per profile | `clean_plats`, `clean_trophies` -- trophies on non-shovelware games | `recompute_clean_standings`, nightly |
| `ProfileRarityStanding` | per profile | `rarity_score`, `avg_earn_rate`, `scored_count` -- the 1,000 rarest base-game trophies scored by rarity | `recompute_rarity_standings`, nightly |

They need their own writers because their inputs are properties of the CATALOGUE rather than of the
hunter: a shovelware flag and a trophy's earn rate both change without the hunter touching anything, so
no per-profile seam has cause to recompute them. Re-flagging one game invalidates every hunter who
earned a trophy on it -- a fan-out no signal can see.

**The single most confusable fact about `ProfileRarityStanding`:** it reads
`Trophy.trophy_earn_rate` -- PSN's global figure, a PERCENTAGE -- and NOT `Trophy.earn_rate`, which is
ours and a FRACTION, nor any counter on `Profile`. The two rate fields differ by a factor of 100 and
neither errors when confused. See [leaderboard-system.md](leaderboard-system.md).

`SeriesEditionStanding` is the one with a membership rule: a row exists only for an edition the hunter has
STARTED, because it backs a board. `SeriesBadgeStanding.group_progress` deliberately keeps untouched
editions so the Collection wall has a denominator, so the two are not redundant despite overlapping. Its
`advanced_at` is the reason it is a table rather than a JSON key -- its parent's is series-wide, and
tiebreaking one edition's board on another edition's date meant advancing in one could drop a rank in the
other.

#### Stage
One "step" in a series: the Concepts a hunter must complete. `stage_number` starts at 1 (check constraint
`stage_number_from_one`). `is_bonus` marks an optional stage: never toward the badge, only toward Mastery
(it replaced stage 0 in migration 0355; see [badge-system.md](badge-system.md#bonus-stages)).

**Joined to a series by the `series_slug` STRING, not an FK** -- so nothing stops a stage existing under a
slug no series owns, and renaming a slug orphans its stages.

Key relationships:
- `concepts` M2M to `Concept`
- `concept_bundles` reverse FK to `ConceptBundle` (a concept is in EITHER `concepts` OR a bundle on that
  stage, never both)
- `trophy_groups` M2M to `ConceptTrophyGroup`: one group inside a list counts on its own (a game shipped as
  DLC in a collection)
- Any "which series is this game in" query must follow all three paths: use
  `trophies/services/stage_membership.py`

### Retained tier models (no writer)

#### Badge
A tier (Bronze/Silver/Gold/Platinum) within a series, grouped by `series_slug`, with higher tiers
inheriting from `base_badge`. Superseded by `BadgeSeries` + `GroupBadge`. No admin registration since the
2026-08 fundraiser/art_reveal repoint.

#### UserBadge / UserBadgeProgress
Earn records and in-progress tracking for the tier engine. Superseded by `UserGroupBadge` (holds) and the
standing tables (progress).

#### StageCompletionEvent
Per-(profile, badge, stage) completion events for time-series analytics. The current engine records none.

#### ProfileGamification
OneToOne on Profile holding `total_badge_xp` and a per-series JSON breakdown. **Frozen**: it counts the
retired tier economy and is NOT comparable to `ProfileBadgeStanding.total_xp`. Never show them as the
same figure.

### StatType
Defines stat categories for the gamification system. **Vestigial**: the P.L.A.T.I.N.U.M. 8-stat system it
was built for was retired in 2026-06; only the `badge_xp` record exists.

### StageStatValue
Per-stage stat configuration, per badge tier. **Vestigial** for the same reason. The discipline radar
derives from job levels (`ProfileJobXP`), not this table.

### GameFamily
Groups related Concepts across platforms and regions without merging them.
Each Concept keeps its own comments, ratings, and checklists. Keyed on
`igdb_id` (unique, nullable) — one family per IGDB game. Populated
automatically by the IGDB enrichment pipeline via `get_or_create`; the
old heuristic matcher and `GameFamilyProposal` review queue were removed
in Phase 2.6. See [Game Family System](../features/game-family.md) for
the full model and flow.

---

## Challenge Models (challenges app)

The original system was dropped in 2026-08 (`0281_drop_challenge_system`) and rebuilt as its own
`challenges` app. See **[docs/features/challenge-systems.md](../features/challenge-systems.md)** for the
full picture; the model facts that matter elsewhere:

### challenges.Challenge
One run of one type (`az`, `jobs` or `calendar`) for one hunter.

- `profile` FK to `Profile` (CASCADE, `related_name='challenges'`)
- `total_slots` is **frozen at creation** (26 for A-Z, 365 for the Calendar, the job count on the day a
  Job Coverage run started), so a catalogue change cannot move the goalposts under a run in flight
- Denormalized `filled_count` / `completed_count`, recomputed from rows by the service; check constraints
  hold `completed_count <= filled_count <= total_slots`
- `is_complete` + `completed_at`; soft delete via `is_deleted` + `deleted_at`. No privacy flag: runs are public
- One active run per type per hunter, enforced in the DB by the partial unique `challenge_one_active_per_type`
- `calendar_plats_seen`: the nightly Calendar sweep's watermark, compared against `Profile.total_plats`

### challenges.ChallengeSlot
One square of an A-Z or Job Coverage run. `key` is a letter or a `Job.slug`; `position` is stored render order.

- `challenge` FK to `Challenge` (CASCADE, `related_name='slots'`)
- `contract` FK to `Contract` (**SET_NULL**, nullable) plus the frozen snapshot `contract_slug` /
  `contract_name`. The snapshot is what the slot IS: it survives the contract being deleted, re-anchored
  or un-published, and `is_filled` reads it rather than the FK
- Completion belongs to the slot (`is_completed`, `completed_at`, `completed_via` of `live` / `import` /
  `hatch`): detected from `EarnedContract`, never read from it, and never reverts
- `xp_redeemed_at`: the Job Coverage XP guard (one grant per slot)

Slots hang off `Contract`, not `Concept`, so `Concept.absorb()` needs no branch for them.

### challenges.CalendarDay
One of the 365 day squares of a Plat Calendar run (29 February folds into 28 February). A Calendar run
has no `ChallengeSlot` rows.

- `challenge` FK to `Challenge` (CASCADE, `related_name='calendar_days'`), unique on `(challenge, month, day)`
- `in_clean` is the fill (a shovelware-free platinum landed on that day); `in_all` is the same population
  without the shovelware exclusion, kept for the comparison figure. `calendarday_clean_implies_all`
  enforces the nesting
- `earned_on` is a local DATE (not an instant), `plat_count` a live tally, `filled_at` the write time

### challenges.OptimizerAllowance
A free hunter's one optimized plan a week: which answers it was spent on, and when. One row per hunter,
overwritten on each spend; members never get one. See `services/allowance.py`.

- `profile` OneToOne to `Profile` (CASCADE, `related_name='optimizer_allowance'`)
- `used_at`, `digest` (`PlannerOptions.digest()`, the digest the pool cache keys on), `answers` (the plan door's body shape)

### challenges.OptimizerDraft
The hunter's latest optimizer plan, autosaved so Open my plan can rebuild it. Keeps the answers and the tweaks
(in slugs), never the plan itself. One row per hunter. See `services/optimizer_drafts.py`.

- `profile` OneToOne to `Profile` (CASCADE, `related_name='optimizer_draft'`)
- `answers`, `tweaks` (JSON), `updated_at`

Neither relates to `Concept` (contracts are named by slug), so `Concept.absorb()` needs no branch for them.

### ArchivedAZChallenge (trophies app)
Frozen A-Z challenge progress, preserved when the old system was retired. One row per archived A-Z
challenge, keyed on stable PSN ids (`psn_username` + per-slot `np_communication_id` inside the `slots`
JSON). **Still exists and is read by nothing**, the rebuild included. The old placeholder's "your past
runs come with you" promise is kept by the first-run A-Z history importer instead (owner decision
2026-10-09). Calendar and Genre progress were deliberately not preserved.

Key relationships:
- `profile` FK to `Profile` (nullable, SET_NULL)

---

## Community Models

User-generated content for game discussion, ratings, and reviews.

### Comment
Threaded comment system unified across game stacks via Concept. Scoped to concept-level (`trophy_id` null, `checklist_id` null), trophy-level (`trophy_id` set), or checklist-level (`checklist_id` set). Supports self-referential threading via `parent` FK. Denormalized `depth` and `upvote_count`. Supports soft delete with moderation logging.

Key relationships:
- `concept` FK to `Concept`
- `profile` FK to `Profile`
- `parent` FK to self (nullable, for threading)

### CommentVote
Upvote on a Comment. One per profile per comment.

### CommentReport
User-filed report on a Comment for moderation review. Tracks status (pending/reviewed/dismissed/action_taken).

### UserConceptRating
Numeric ratings for a game: difficulty (1-10), grindiness (1-10), hours_to_platinum, fun_ranking (1-10), overall_rating (0.5-5.0). Scoped to a ConceptTrophyGroup so base game and DLC can be rated separately.

Key relationships:
- `profile` FK to `Profile`
- `concept` FK to `Concept`
- `concept_trophy_group` FK to `ConceptTrophyGroup` (nullable: null means base game)

### Review
Text-based game review with thumbs up/down recommendation and markdown body. Scoped to a ConceptTrophyGroup. Denormalized vote counts (`helpful_count`, `funny_count`) and `reply_count`. Supports soft delete with moderation logging.

Key relationships:
- `concept` FK to `Concept`
- `concept_trophy_group` FK to `ConceptTrophyGroup`
- `profile` FK to `Profile`
- Unique together on (profile, concept, concept_trophy_group)

### ReviewVote
Helpful or Funny vote on a Review. One vote per type per profile per review.

### ReviewReply
Single-level (flat, not nested) reply to a Review. Supports soft delete.

### ReviewReport
User-filed report on a Review for moderation review.

### UserRestriction
A hunter barred from writing, by scope (`quick_takes` / `reports` / `all_ugc`), for a period or
indefinitely (`expires_at IS NULL`). Carries FKs to BOTH `CustomUser` and `Profile`, because neither
survives alone: a self-service account deletion takes the user while `Profile.user` goes SET_NULL and
the same profile can be relinked to a new account. Lifting stamps the row and writes an `AdminAction`;
lapsing happens by the clock with nobody writing anything, so `is_live` is derived. See
[Admin Hub](../features/admin-hub.md#restrictions).

### ModerationAction
The live moderation audit log (2026-09). One immutable row per moderator decision across every
queue: actor (plus `actor_label`, captured at write time so the entry survives a deleted staff
account), the required reason, the `changed` before/after diff, `evidence` for context the action did
not itself write, and a self-FK `reverses` so an undo is a NEW entry rather than an edit. Written
only by `moderation_service`, which applies the change and the log entry in one transaction. Also
carries `subject_user`/`subject_label` — the hunter an entry is EVIDENCE ABOUT, which is not always
the owner of the thing acted on (a dismissed report is evidence about the reporter). See
[Moderation Center](../features/moderation-center.md).

### ModerationLog
LEGACY, read-only with the comment system. Audit trail for comment moderation actions. Preserves original comment body, author, and context for accountability. Uses PROTECT on moderator FK to prevent history deletion. Its `related_name` (`moderation_actions`) is why `ModerationAction.actor` uses `moderation_decisions`.

### ReviewModerationLog
Audit trail for review moderation actions. Same pattern as ModerationLog.

### BannedWord
Staff-managed list of banned words for automatic comment filtering. Supports whole-word-only matching via `use_word_boundaries`.

---

## Checklist Models

User-created trophy guides with trackable progress.

### Checklist
A user-created guide for a game Concept. Supports draft/published states, soft deletion, and a `selected_game` FK for trophy item resolution. Denormalized `upvote_count` and `progress_save_count`.

Key relationships:
- `concept` FK to `Concept`
- `selected_game` FK to `Game` (nullable)
- `profile` FK to `Profile`

### ChecklistSection
A section within a Checklist. Contains a subtitle, optional description, optional thumbnail, and an `order` field for positioning.

Key relationships:
- `checklist` FK to `Checklist`

### ChecklistItem
An individual entry within a ChecklistSection. Types: item (checkable), sub_header (visual separator), image (premium, with uploaded image), text_area (long text block), trophy (linked to a specific trophy_id). Ordered within section.

Key relationships:
- `section` FK to `ChecklistSection`

### ChecklistVote
Upvote on a Checklist. One per profile per checklist.

### UserChecklistProgress
Tracks a user's progress on a checklist. Stores completed item IDs as a JSON list and denormalized progress stats. Premium users can track any checklist; free users only their own.

Key relationships:
- `profile` FK to `Profile`
- `checklist` FK to `Checklist`

### ChecklistReport
User-filed report on a Checklist for moderation review.

### ChecklistItemVote
_(Not present in the model file as a separate model; checklist voting uses ChecklistVote at the checklist level.)_

---

## Content & Display Models

### Title
A cosmetic display title that appears on a user's profile (e.g., "Platinum Hunter"). Created once, shared across all earners.

### UserTitle
Join table linking a Profile to a Title with source tracking (`source_type`: badge, badge_series, or milestone -- the last being historical one-off awards from the retired legacy engine; `source_id`), earned timestamp, and `is_displayed` flag (one active at a time per profile).

Key relationships:
- `profile` FK to `Profile`
- `title` FK to `Title`

**Milestone / UserMilestone / UserMilestoneProgress: RETIRED 2026-08.** The legacy milestone engine
was dropped in migration `0282_drop_legacy_milestone_engine`. Milestones now live in the dedicated
`milestones` app (`Milestone`, `MilestoneTier`, `EarnedMilestoneTier`, `UserMilestone` there); see
[milestones-revamp](../design/milestones-revamp.md). The titles the legacy metric ladders granted were
deleted with it; its one-off manual awards survive as `UserTitle` rows with `source_type='milestone'`
and a now-dangling `source_id` (a plain integer, not an FK).

### UserTrophySelection
Up to 10 hand-picked "showcase" trophies per profile. Enforces the 10-item limit at the model level.

Key relationships:
- `profile` FK to `Profile`
- `earned_trophy` FK to `EarnedTrophy`

### MonthlyRecap
Pre-computed monthly trophy recap for a profile. Stores trophy aggregates, platinum details, activity calendar, streak data, time analysis, quiz data, badge stats, and comparison data as JSON fields. Becomes immutable once `is_finalized` is True. Tracks email and notification send status.

Key relationships:
- `profile` FK to `Profile`
- Unique together on (profile, year, month)

### GameList / GameListItem / GameListLike (trophies) — LEGACY

> **Two systems share these three class names.** `trophies.models.GameList` is the 2019-era system;
> `gamelists.GameList` is the 2026-09 rebuild described below. The legacy tables are **retained
> deliberately** — they hold every existing list, and the rebuild offers a per-list importer that
> reads them — but nothing routes to the legacy views. Import the right one.

Legacy shape, for the importer's sake: `GameList` has a `profile` FK, `GameListItem` has a **`game`
FK to `Game`** (a trophy list), and `GameListLike` is one like per profile per list.

### gamelists.GameList — the rebuilt system

User-created collection of games. See **[docs/features/game-lists.md](../features/game-lists.md)**
for the full picture; the model facts that matter elsewhere:

- `owner` FK to `Profile` (**not** `profile` — that is the legacy field name)
- `list_type` — `collection` or `ranked`, presentation only; switching it moves no rows
- Denormalized `game_count`, `like_count`, `follower_count`, maintained only by the service
- Soft delete via `is_deleted` + `deleted_at`
- `text_hidden` — a moderator hid the name AND description. The list, its games, its likes and its
  followers are untouched; only the words go. **Never read directly** — `display_name` /
  `display_description` are the supported readers, and the view context is as much a reader as a
  template (the breadcrumb and the `og:*` tags leaked the hidden name until they used them). Browse
  also excludes hidden rows from its text search and sorts them under the placeholder, because the
  index and the sort order are both channels back to the words.
- `featured_at` — nullable timestamp; non-null means the list is eligible for the browse Spotlight
  and the most recent wins. Set only from the Django admin's feature/unfeature action.
  `GameListQuerySet.featured()` is `public()` + non-null, ordered `-featured_at, -pk`.
- `sections_restart_numbering` — sectioned RANKED lists only: restart at 1 in each section rather
  than running 1..N. A display choice that stores nothing else; see `GameListItem.position`.
- `GameListQuerySet` exposes `visible()` / `public()` / `owned_by()` / `readable_by()` / `featured()`. Only
  `owned_by()` is unconditionally index-served; `public()` is served when the caller names one of
  the two browse sorts (`Meta.ordering` matches neither), and `visible()` and `readable_by()` are
  not. See [game-lists.md](../features/game-lists.md#visibility) for the table.

**Caps: 3 lists free, 25 for members** (`max_lists_for`), and **200 games per list, flat**
(`MAX_ITEMS_PER_LIST`, enforced in `add_concept`). The size cap arrived 2026-09-14 and reversed the
"no cap on list SIZE" position this paragraph used to state — that argument was about the membership
system this one replaced. 200 because it equals `views.MAX_ITEMS_RENDERED`, so no list can outgrow
one render; flat because a size cap is abuse prevention and abuse prevention must not be purchasable.
**Anyone writing the importer**: route it through `add_concept` or it is not bound by the cap. See
[game-lists.md](../features/game-lists.md#caps).

### gamelists.GameListItem

One game on a list.

Key relationships:
- `game_list` FK to `gamelists.GameList`
- **`concept` FK to `Concept`** — NOT to `Game`, which is the single most important difference from
  the legacy model. The site's word "game" is the Concept; a `Game` is one trophy list. Keyed on
  `Game`, a backlog held Elden Ring twice, once per platform stack.

Because entries point at `Concept`, a concept merge moves them. A list holding both concepts loses the duplicate
only when nothing a hunter wrote or ordered is lost with it, and otherwise the merge is refused (the collision rules
in [concept-model.md](concept-model.md)).

`position` is **dense** and that is load-bearing beyond ordering: `gamelists.services.covers`
composes the browse tile's cover mosaic with `position__lt=4`, so a gap renders a three-cover mosaic
on a four-game list. The service re-compacts on removal, and a merge closes the gap it makes.

### gamelists.GameListSection

An author-named group of games within one list. **A membership perk to CREATE**, never to read: a
free hunter sees a sectioned list exactly as anyone else does, and a lapsed member keeps the
sections they have.

- `game_list` FK, `name`, `position` (dense, per list), capped by `MAX_SECTIONS_PER_LIST`
- `GameListItem.section` is nullable and **SET_NULL** — deleting a section keeps its games, which
  fall back into the ungrouped bucket. CASCADE here would delete somebody's games because they
  tidied a header.
- **Needs no `Concept.absorb()` branch**: it has no relation to `Concept` at all, and its items
  travel through the `GameListItem` branch that is already there.

### gamelists.GameListReport

A hunter objects to a list's name or description. Mirrors `BlurbReport` field for field.

- `game_list` FK (**CASCADE**), `reporter` FK to `Profile`, `reason` (choices), `details`, `status`,
  `reviewed_by`, `reviewed_at`
- `unique_together = ['game_list', 'reporter']` — one report per hunter per list, so the first
  objector cannot silence the second
- `trophies.ModerationAction.list_report` is the FK back (**SET_NULL**, cross-app by string label),
  alongside the `list_text_hidden` / `list_text_restored` / `list_report_dismissed` /
  `list_report_reopened` action choices. Both hide and dismiss are reversible through `_UNDO`.
- **Needs no `absorb()` branch**: it FKs the LIST, not a `Concept`, so it follows its list.

### gamelists.GameListLike / gamelists.GameListFollow

Both are `FK(list) + FK(Profile)` with a `UniqueConstraint` on the pair — the shape the four
existing vote models in `trophies` share, though those spell it as `unique_together`. **`GameListFollow` is the site's first follow relation** — there is no
follow/follower anything anywhere else — so it is a new abstraction rather than a borrowed one. Its
only delivery surface today is My Lists' "Following" scope; there is no notification for it.

### DeveloperReputation
Tracks the shovelware reputation of IGDB developers. Keyed by `Company` (OneToOne). A concept's shovelware standing keys off its **median** platinum earn rate across versions (robust to a single inflated low-population version). `is_blacklisted` is True when **more than 50%** of the company's platinum-bearing, primary-developed concepts are independently shovelware (median >= threshold, 3-concept floor); when a concept's primary developer is blacklisted, the whole concept is auto-flagged unless its median is below the shield threshold (40%). `is_whitelisted` is an admin full exemption (wins over blacklist): a whitelisted developer's primary-developed concepts are never auto-flagged. The blacklist proportion is **derived live** via `qualifying_concepts_for(company)` (numerator, median computed in Postgres with `percentile_cont`) and `primary_developed_concepts(company)` (denominator); only `is_whitelisted` is stored. Hysteresis lives in the numerator rate: enter at the 80% bar, leave when the proportion drops to <= 50% at the 70% bar. See [docs/reference/shovelware-detection.md](../reference/shovelware-detection.md).

### APIAuditLog
Logs PSN API calls for token monitoring: endpoint, status code, response time, remaining quota, and the error message on a failed call. `token_id` is the token's SHA-256, never the token.

---

## User & Account Models (users app)

### CustomUser
Extends Django's AbstractUser with email-based authentication. Key fields: `stripe_customer_id`, `paypal_subscription_id`, `subscription_provider` (stripe/paypal), `premium_tier`, `stripe_access_until` and `paypal_cancel_at` (the end of the paid time, once the provider has stopped collecting), `user_timezone`, `email_preferences` (JSON), `play_celebrations` (auto-play celebration moments, default on; see [moments.md](../features/moments.md)). (`default_region` was deleted 2026-08: zero consumers.) The `is_premium()` method checks subscription status against both Stripe and PayPal.

It still carries AbstractUser's unique `username` column, though nothing signs in with it. Leaving it empty works once, then the next empty one breaks the unique constraint. So `CustomUser.save()` fills an empty one through allauth's `populate_username` (the same call signup makes), which covers signup, the admin's "Add user" form, `UserManager.create_user` (and so `manage.py createsuperuser`), and the shell. An older row saved with an empty one is filled the next time it saves (a sign-in's `last_login` write is enough: the fill adds `username` to `update_fields`). `UserFactory` sets its own via a sequence.

Key relationships:
- Reverse: `profile` OneToOne from Profile

### Moment
A celebration recorded when it happens and played once: `welcome` (a first sync's one summary), `badge` and `mastered` (FK `GroupBadge`), `full_set` and `series_master` (FK `BadgeSeries`), `platinum` (FK `EarnedTrophy`), `milestone`. `played_at` is server-side so it never replays on another device. FKs reach Profile, GroupBadge, BadgeSeries and EarnedTrophy only (no `Concept.absorb()` branch). See [moments.md](../features/moments.md).

### SubscriptionPeriod
Tracks individual subscription periods for loyalty milestone calculations. A new period is created on activation and closed (`ended_at` set) on deactivation. Enforces one open period per user via a DB constraint.

Key relationships:
- `user` FK to `CustomUser`

### MembershipEnding
One row per ended membership: provider, subscription, tier, the date it was paid for until, the evidence, and whether the farewell email went out. Unique on provider, subscription and paid-through date. See [When a Membership Ends](payment-webhooks.md#when-a-membership-ends).

Key relationships:
- `user` FK to `CustomUser` (nullable, SET_NULL: the record outlives the account)

### PaymentEvent
One row per webhook event from Stripe or PayPal, and whether our work for it was finished. It is the duplicate check and the list of what still needs attention. It holds no payload, email or amount. See [Payment & Webhooks](payment-webhooks.md#how-an-event-is-processed).

Key relationships:
- `user` FK to `CustomUser` (nullable, SET_NULL: the record outlives the account)

---

## Notification Models (notifications app)

### NotificationTemplate
Reusable notification templates with `{variable}` placeholders for title, message, and action URL. Can be auto-triggered by events or used manually. Types include: platinum_earned, badge_awarded, milestone_achieved, monthly_recap, subscription events, payment warnings, and admin announcements.

### Notification
An individual rendered notification for a user. Stores the substituted title, message, detail (markdown), icon, action URL, optional banner image, structured sections (JSON), priority, and metadata. Tracks read status.

Key relationships:
- `recipient` FK to `CustomUser`
- `template` FK to `NotificationTemplate` (nullable)

### ScheduledNotification
Scheduled notifications for future delivery. Targeting supports: all users, premium tiers, discord verified, or individual users. Processed hourly by a management command.

Key relationships:
- `created_by` FK to `CustomUser`

### NotificationLog
Audit log for bulk notification sends. Snapshots the sent content and tracks recipient count.

---

## Core/Infrastructure Models (core app)

### SiteEvent
Internal event tracking for admin analytics. Event types include guide visits, share card downloads, recap interactions, game list actions, challenge events, easter eggs, and sync searches.

> **Removed 2026-08**: `AnalyticsSession`, `PageView` and `SiteSettings` were deleted along with the
> per-request page-view tracking system. Its background threads leaked Postgres connections under
> scraper load and its per-response cookie disabled Cloudflare edge caching site-wide. Traffic
> analytics now come from Cloudflare and Search Console. `SiteEvent` (deliberate user actions) stayed.

### EmailLog
Audit trail for all emails sent from the platform. Tracks email type (subscription lifecycle, account, content, fundraiser), status (sent/suppressed/failed), and trigger source.

Key relationships:
- `user` FK to `CustomUser` (nullable)

---

## Fundraiser Models (fundraiser app)

### Fundraiser
A fundraising campaign with dates, description, minimum donation, and banner configuration. Campaign type determines reward mechanics (currently `badge_artwork` only). Lifecycle methods: `is_upcoming()`, `is_live()`, `is_ended()`.

### Donation
A one-time donation to a Fundraiser. Tracks amount, payment provider (Stripe/PayPal), transaction ID, status, and `badge_picks_earned` (floor of amount/10 for badge artwork campaigns).

Key relationships:
- `fundraiser` FK to `Fundraiser`
- `user` FK to `CustomUser` (nullable)
- `profile` FK to `Profile` (denormalized for donor wall)

### DonationBadgeClaim
A donor's claim on a specific badge series for artwork commissioning. The `badge` field is a OneToOneField to enforce that each badge can only be claimed by one donor (DB-level constraint). Tracks status: claimed, in_progress, completed.

Key relationships:
- `donation` FK to `Donation`
- `profile` FK to `Profile`
- `badge` OneToOne to `Badge`

---

## Dashboard Models

### DashboardConfig
Per-user dashboard preferences. OneToOne extension of Profile (primary key). Stores `module_order` (JSON list of slugs), `hidden_modules` (JSON list), and `module_settings` (JSON dict for per-module overrides).

Key relationships:
- `profile` OneToOne to `Profile` (primary key)

---

## Entity Relationship Summary

The diagram below shows the major entities and their primary connections. FK arrows point from child to parent. M2M relationships are noted separately.

```
CustomUser
  |-- 1:1 --> Profile
  |-- 1:N --> SubscriptionPeriod
  |-- 1:N --> MembershipEnding
  |-- 1:N --> Notification (as recipient)
  |-- 1:N --> EmailLog
  |-- 1:N --> Donation

Profile
  |-- 1:1 --> ProfileGamification
  |-- 1:1 --> DashboardConfig
  |-- N:1 --> Concept (selected_background)
  |-- N:1 --> EarnedTrophy (recent_plat, rarest_plat)
  |-- 1:N --> ProfileGame
  |-- 1:N --> EarnedTrophy
  |-- 1:N --> UserBadge
  |-- 1:N --> UserBadgeProgress
  |-- 1:N --> UserTitle
  |-- 1:N --> UserTrophySelection
  |-- 1:N --> Comment
  |-- 1:N --> Review
  |-- 1:N --> Checklist
  |-- 1:N --> challenges.Challenge
  |-- 1:N --> MonthlyRecap
  |-- 1:N --> GameList          (legacy; the rebuild uses `owner`, see below)
  |-- 1:N --> gamelists.GameList     (as `owner`)
  |-- 1:N --> gamelists.GameListFollow
  |-- 1:N --> gamelists.GameListLike
  |-- 1:N --> UserConceptRating
  |-- 1:N --> UserChecklistProgress
  |-- 1:N --> Donation
  |-- 1:N --> DonationBadgeClaim

Concept
  |-- N:1 --> GameFamily
  |-- 1:N --> Game
  |-- 1:N --> Comment
  |-- 1:N --> Review
  |-- 1:N --> Checklist
  |-- 1:N --> UserConceptRating
  |-- 1:N --> ConceptTrophyGroup
  |-- 1:N --> FeaturedGuide
  |-- 1:N --> gamelists.GameListItem   (as `list_entries`)
  |-- M2M <-> Stage (via Stage.concepts)

Game
  |-- N:1 --> Concept
  |-- 1:N --> Trophy
  |-- 1:N --> TrophyGroup
  |-- 1:N --> ProfileGame
  |-- 1:N --> GameListItem      (LEGACY only -- the rebuilt item hangs off Concept)

Trophy
  |-- N:1 --> Game
  |-- M2M <-> Profile (through EarnedTrophy)
  |-- 1:N --> EarnedTrophy

Badge
  |-- N:1 --> Badge (base_badge, self-reference)
  |-- N:1 --> Title
  |-- N:1 --> Concept (most_recent_concept)
  |-- N:1 --> Profile (funded_by)
  |-- 1:N --> UserBadge
  |-- 1:N --> UserBadgeProgress
  |-- 1:1 <-- DonationBadgeClaim (artwork_claim)

Stage (linked to Badge via series_slug, not FK)
  |-- M2M --> Concept
  |-- 1:N --> StageStatValue

challenges.Challenge
  |-- N:1 --> Profile
  |-- 1:N --> challenges.ChallengeSlot --> N:1 --> Contract (SET_NULL; frozen slug/name snapshot)
  |-- 1:N --> challenges.CalendarDay   (keyed month + day)

Checklist
  |-- N:1 --> Concept
  |-- N:1 --> Profile
  |-- 1:N --> ChecklistSection --> 1:N --> ChecklistItem
  |-- 1:N --> ChecklistVote
  |-- 1:N --> UserChecklistProgress
  |-- 1:N --> ChecklistReport

Review
  |-- N:1 --> Concept
  |-- N:1 --> ConceptTrophyGroup
  |-- N:1 --> Profile
  |-- 1:N --> ReviewVote
  |-- 1:N --> ReviewReply
  |-- 1:N --> ReviewReport

Comment
  |-- N:1 --> Concept
  |-- N:1 --> Profile
  |-- N:1 --> Comment (parent, self-reference)
  |-- 1:N --> CommentVote
  |-- 1:N --> CommentReport

Fundraiser
  |-- 1:N --> Donation --> 1:N --> DonationBadgeClaim

Notification
  |-- N:1 --> CustomUser (recipient)
  |-- N:1 --> NotificationTemplate
```

### Key Design Patterns

- **Denormalized counters**: Most entities store pre-computed counts (`earned_count`, `upvote_count`, `like_count`) updated via signals or service methods, avoiding expensive COUNT queries at read time.
- **Soft delete**: Comments, Reviews, Checklists, GameLists (both the legacy `trophies` one and the rebuilt `gamelists` one) and Challenges use `is_deleted` + `deleted_at` fields rather than hard deletion, preserving thread structure and audit trails.
- **Concept as unifier**: Regional/platform stacks are separate Game rows, but all user-facing content (comments, ratings, reviews, checklists) is attached to the shared Concept.
- **Stage-Badge linkage**: Stages connect to a series by a bare `series_slug` string rather than a direct FK, which is what lets one stage list back several `GroupBadge` editions and lets `StageAdmin` duplicate a stage set onto a new slug. (The tier-era `Stage.required_tiers` filter that this bullet used to describe was dropped in migration `0340`; the current engine routes stages by PLATFORM, not by tier.)
- **JSON flexibility**: Fields like `defined_trophies`, `earned_trophies`, `title_platform`, `region`, `title_ids`, `metadata`, and recap data use JSONField for schema-flexible storage.
- **Concept merges**: every relationship into Concept or ConceptTrophyGroup is classified in `concept_merge.REGISTRY`, which is the full list. See [concept-model.md](concept-model.md).

---

## Related Docs

- `CLAUDE.md`: Project instructions including the rule for new relationships to Concept, responsive design standards, and quality workflow
- `docs/architecture/igdb-integration.md`: IGDB-layer models (Company, ConceptCompany, Franchise, ConceptFranchise, IGDBMatch) are documented there rather than here, since they're a supplementary enrichment layer on top of the core PSN-sourced model chain
- `docs/features/review-hub.md`: Community reviews and ratings hub design (formerly `community-hub.md`; renamed because the new `community-hub.md` describes the site-wide Community Hub destination)
- `docs/features/franchise-system.md`: Franchise and collection browse + detail pages
- `docs/dashboard.md`: Dashboard module system design
- `docs/features/`: Feature-specific design documents
- `docs/minigames/`: Mini-game system ("The Arcade") documentation
