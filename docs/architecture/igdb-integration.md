# IGDB Integration

Enriches PlatPursuit Concepts with data from the Internet Game Database (IGDB), owned by Twitch/Amazon. Sony's PSN API only provides publisher names. IGDB adds developer info, genre/theme classifications, time-to-beat estimates, game engine data, franchise groupings, VR platform detection, and more.

## Architecture Overview

IGDB acts as a supplementary data layer. PSN remains the source of truth for game identity (concepts, trophy lists, earn data). IGDB enrichment is best-effort: if IGDB is unavailable or a match cannot be found, the system continues normally with PSN data only.

The matching system uses a confidence-based approach with a 10-strategy pipeline. Each Concept is matched to an IGDB game entry through progressively broader searches. Each concept matches independently (no family-based inheritance). Matches above 85% confidence are auto-accepted; matches at or above the review threshold (50%) are flagged for staff review. Platform overlap with the concept's games is required: results without at least one shared PlayStation platform are skipped entirely. Staff can approve, reject, or re-match via Django admin or management commands.

Company data is fully normalized. A single Company record represents a real-world studio (e.g. Naughty Dog), linked to Concepts via a ConceptCompany through table that tracks per-game roles (developer, publisher, porting, supporting). This supports developer badges, developer-based challenges, shovelware detection, and stats.

Franchise and collection data follows the same normalization pattern. A single `Franchise` record represents either an IGDB franchise ("Resident Evil") or an IGDB collection ("Resident Evil Main Series"), distinguished by `source_type`. Links go through a `ConceptFranchise` table with an admin-curated `is_excluded` flag (rare bad-link override) and an IGDB-derived `is_spinoff` flag (collection-only). Every non-excluded link is equal — there's no "primary franchise" anymore. Franchises and collections are **separate IGDB namespaces** — franchise id 222 is "NCAA", collection id 222 is "Army of Two" — so the `Franchise` model uses a composite `(igdb_id, source_type)` unique constraint, never `igdb_id` alone. The franchise browse page at `/franchises/` surfaces franchises that have at least one non-excluded linked concept, plus collections that contain at least one game with no franchise-type link (so collection-only series like Astro Bot remain discoverable). See [Franchise System](../features/franchise-system.md) for the user-facing feature.

Rate limiting is distributed across all workers via Redis, ensuring all 24 token_keeper processes collectively stay under IGDB's 4 req/sec limit.

## File Map

| File | Purpose |
|------|---------|
| `trophies/services/igdb_service.py` | Core service: auth, search, matching, confidence scoring, enrichment, VR detection |
| `trophies/management/commands/enrich_from_igdb.py` | Management command for batch enrichment, search, manual matching, review, refresh |
| `trophies/models.py` (Company, ConceptCompany, Franchise, ConceptFranchise, IGDBMatch) | Data models for IGDB integration |
| `trophies/admin.py` (CompanyAdmin, FranchiseAdmin, ConceptFranchiseAdmin, IGDBMatchAdmin) | Django admin for match review, company browsing, and franchise curation |
| `trophies/views/franchise_views.py` | `FranchiseListView` (browse) + `FranchiseDetailView` (per-franchise page) |
| `trophies/management/commands/rebuild_franchises_from_cache.py` | Rebuild Franchise/ConceptFranchise rows from cached IGDBMatch.raw_response (no API calls) |
| `trophies/management/commands/backfill_collection_spinoffs.py` | Stamp `ConceptFranchise.is_spinoff` for collection links by querying IGDB `/collection_memberships` (the type is not in cached raw_response) |
| `trophies/management/commands/franchise_stats.py` | Read-only diagnostic: taxonomy coverage, browse surfacing counts, orphan concepts |
| `trophies/management/commands/inspect_franchise_data.py` | Read-only diagnostic: show raw IGDB response vs. stored links for a concept |
| `trophies/token_keeper.py` | Sync pipeline hook (enriches new concepts on creation) |
| `plat_pursuit/settings.py` | IGDB_CLIENT_ID, IGDB_CLIENT_SECRET, threshold settings |

## What Data We Get from IGDB

IGDB stores games as single all-encompassing entries (like our Concept model), not per-platform. One IGDB entry covers all platforms a game appears on.

### Tier 1: Parsed into Structured Fields

Data we extract from the IGDB response and store in dedicated model fields:

| Data | Stored On | Field(s) | Example |
|------|-----------|----------|---------|
| **Developer/Publisher** | Company + ConceptCompany | `name`, `is_developer`, `is_publisher`, etc. | Bethesda Game Studios (dev), Bethesda Softworks (pub) |
| **Company details** | Company | `country`, `logo_image_id`, `parent`, `company_size`, `start_date`, `description` | Country: 840 (US), Parent: ZeniMax Media |
| **Company hierarchy** | Company | `parent` (FK self), `changed_company` (FK self) | Sony > SIE > Naughty Dog; merger tracking |
| **Genres** | Concept | `igdb_genres` (JSONField) | ["Shooter", "Role-playing (RPG)"] |
| **Themes** | Concept | `igdb_themes` (JSONField) | ["Action", "Science fiction", "Open world"] |
| **Game category** | IGDBMatch | `game_category` | 0=Main Game, 1=DLC, 8=Remake, 9=Remaster, 11=Port |
| **Summary** | IGDBMatch | `igdb_summary` | Short game description |
| **Storyline** | IGDBMatch | `igdb_storyline` | Full plot synopsis |
| **Time to beat** | IGDBMatch | `time_to_beat_hastily`, `_normally`, `_completely` | Speedrun, average, 100% completion (in seconds) |
| **Release date** | IGDBMatch | `igdb_first_release_date` | Earliest IGDB release date on any PlayStation platform (PS1-PS5, PSP, Vita, PSVR, PSVR2). Falls back to global first release if no PS-specific entries. **Not** IGDB's `first_release_date`, which would give the PC release for PC-first ports. |
| **Per-platform release dates** | IGDBMatch | `igdb_ps_release_dates` | Sorted list capturing **every distinct PS-platform release_dates entry** IGDB returns, including multi-region rows and multi-stage rows (alpha, beta, full release). Format: `{platform: <int>, date: "YYYY-MM-DD", status: <int|null>, region: <int|null>}`. `status` is the IGDB release_date_status enum (1=Release, 2=Alpha, 3=Beta, 4=Early Access, 5=Offline, 6=Cancelled, 7=Rumored, 8=Delayed) and is `null` on rows enriched before the field was added to the IGDB query (run `enrich_from_igdb --refresh` to populate). Display surfaces (review tools, future user-facing pages) collapse this to one-row-per-platform via `IGDBService.collapse_ps_release_dates_for_display`, which prefers `status=Release` entries and falls back to a cross-platform-coincidence heuristic when status is missing. The matcher's any-PS-date proximity boost reads the full list directly (catches cross-gen remasters where PSN's date matches a later platform launch). Empty list when IGDB has no per-platform `release_dates` entries. |
| **Game engine (legacy)** | IGDBMatch | `game_engine_name` | Single string, kept for backwards compatibility |
| **Game engine (normalized)** | GameEngine + ConceptEngine | `name`, `slug`, `description`, `logo_image_id`, `companies` | One normalized row per engine; `companies` M2M via `EngineCompany` |
| **Cover art** | IGDBMatch | `igdb_cover_image_id` | IGDB image hash for URL construction |
| **Franchises / collections** | Franchise + ConceptFranchise | `name`, `slug`, `source_type`, `is_excluded`, `is_spinoff` | All IGDB-listed franchises + collections become equal links; `is_excluded` is an admin override for the rare bad link; `is_spinoff` marks games IGDB types as a spin-off of a series (fetched from `/collection_memberships`) |
| **Franchise names (legacy)** | IGDBMatch | `franchise_names` (JSONField) | ["Fallout"] (kept for backwards compatibility; prefer the normalized `Franchise` model) |
| **Similar games** | IGDBMatch | `similar_game_igdb_ids` (JSONField) | IGDB IDs for future recommendations |
| **External links** | IGDBMatch | `external_urls` (JSONField) | {steam: url, wikipedia: url, official: url, ...} |
| **VR platforms** | Game | `title_platform` (appended) | PSVR/PSVR2 added when IGDB identifies VR platforms |

### Tier 2: Stored in Raw JSON for Future Parsing

The full IGDB API response is stored in `IGDBMatch.raw_response`. This includes data we don't parse yet but can extract later without re-querying:

| Data | Raw JSON Key | Example |
|------|-------------|---------|
| **Keywords** | `keywords` | ["post-apocalyptic", "crafting", "open world", "roguelike"] |
| **Game modes** | `game_modes` | ["Single player", "Multiplayer", "Co-operative"] |
| **Player perspectives** | `player_perspectives` | ["First person", "Third person"] |
| **Age ratings** | (not in current query) | ESRB/PEGI ratings |
| **Per-platform release dates** | `release_dates` | Date + platform + region per entry |
| **Alternative names** | `alternative_names` | Regional titles (JP, KR, EU variants) |
| **Websites** | `websites` | Full list of official, social, store links |
| **Community/critic ratings** | `rating`, `aggregated_rating` | IGDB user + critic average scores |
| **Platform IDs** | `platforms` | Which platforms the game is on |
| **External game IDs** | `external_games` | PSN Store IDs, Steam IDs, etc. |

### What We Query

Up to three API calls per game:

1. **Game details** (`/games` endpoint): All fields listed above via Apicalypse query with field expansion
2. **Time to beat** (`/game_time_to_beats` endpoint): Separate endpoint, queried by game ID
3. **Collection memberships** (`/collection_memberships` endpoint): Only when the game has collections — fetches the per-(game, collection) membership `type` (Member vs Spin-off), which is not present on the `/games` payload

Platform filter covers the full PlayStation family: PS1 (7), PS2 (8), PS3 (9), PSP (38), Vita (46), PS4 (48), PSVR (165), PS5 (167), PSVR2 (390).

## Data Model

### Company
Normalized game company from IGDB. Fields: `igdb_id` (unique), `name`, `slug`, `description`, `country` (ISO 3166-1 numeric), `logo_image_id`, `parent` (FK self for corporate hierarchy), `company_size` (1-9 scale), `start_date`, `changed_company` (FK self for mergers/renames), `change_date`.

Country rendering: use `Company.country_display` (string like "🇺🇸 United States") or `Company.country_info` (`(flag_emoji, name)` tuple). Both delegate to `trophies/util_modules/countries.py`, which maps the ISO 3166-1 numeric code to a name and derives the flag emoji from the alpha-2 code at call time via Unicode regional indicators. Unknown codes return empty / None so templates must tolerate that gracefully.

### ConceptCompany
M2M through table. Links Concept to Company with role flags: `is_developer`, `is_publisher`, `is_porting`, `is_supporting`. Multiple roles can be true simultaneously. Unique on (concept, company).

### Franchise
Normalized IGDB franchise or collection. Fields: `igdb_id` (indexed, NOT globally unique), `name`, `slug` (unique), `source_type` (choice: `'franchise'` or `'collection'`). The composite unique constraint `(igdb_id, source_type)` allows the same numeric ID to exist in both IGDB namespaces without collision — franchise id 222 ("NCAA") and collection id 222 ("Army of Two") get two distinct rows.

### ConceptFranchise
M2M through table. Links Concept to Franchise. All IGDB-listed franchises a game belongs to are equal links — there's no "primary franchise" anymore. Two admin-curated flags:

- `is_excluded` (default False): admin override that hides a specific link from every consumer (browse list, franchise detail, game detail, franchise-tier badge coverage). Use for the rare case where IGDB lists a game under a franchise it shouldn't (cameo, cross-reference). The IGDB writer NEVER touches this field, so it's safe from enrichment refresh — but the row itself gets wiped+recreated on every refresh unless `concept.franchises_locked=True`, so the lock is what makes an exclusion sticky.
- `is_spinoff` (default False): IGDB-derived for COLLECTION links only. True when IGDB types this game's membership in a collection as a "Spin-off" (membership type 2) rather than a normal "Member" — collection links only, always False for franchise links. The flag is per-(game, collection), so it lives on the link, not the Concept or Franchise (a game can be a Member of one series and a Spin-off of another). Admins can manually flip it via the inline; survives enrichment refresh under the lock.

Unique on (concept, franchise); partial index on `is_excluded=True` (the rare case); composite index on `(franchise, is_spinoff)` for the spin-off suppression queries. Both flags travel intact through `Concept.absorb()` — on duplicate-franchise merges, EITHER side's `True` wins (deliberate curation should never be silently lost).

### GameEngine
Normalized IGDB game engine (Unreal, Unity, Decima, RE Engine, etc). Fields: `igdb_id` (unique), `name`, `slug`, `description`, `logo_image_id`, `companies` (M2M through `EngineCompany`). `logo_url(size='logo_med')` method mirrors `Company.logo_url`. Admin-editable via Django admin with `filter_horizontal` on companies.

### ConceptEngine
M2M through table linking Concept to GameEngine. Unique on (concept, engine). IGDB's `game_engines` array conflates real engines with dev tools (Photoshop, Blender, Audacity alongside Unity), so ingestion only creates ONE `ConceptEngine` per concept — the first entry in IGDB's array, which in practice is the real engine. Admin can manually adjust for edge cases where IGDB's ordering is wrong.

### EngineCompany
M2M through table linking GameEngine to Company (Epic Games → Unreal, Unity Technologies → Unity). Populated during `_create_normalized_tags` from IGDB's `game_engines.companies` field. Only creates links for companies that already exist in the DB — missing maker companies are silently skipped and will fill in on subsequent enrichment of any of their games.

### IGDBMatch
OneToOne to Concept. Stores matching metadata (`match_confidence`, `match_method`, `status`), parsed Tier 1 data, and the full raw IGDB response (`raw_response`) for future Tier 2 parsing.

**`cover_url(size='cover_big')`** method: Constructs an IGDB Cloudinary image URL from `igdb_cover_image_id`. Returns `f'https://images.igdb.com/igdb/image/upload/t_{size}/{igdb_cover_image_id}.png'`, or `None` if no image ID is stored. Same pattern as `Company.logo_url()`. Available sizes include `cover_small` (90x128), `cover_big` (264x374), `720p` (1280x720), `1080p` (1920x1080).

**Every cover size also has a `_2x` variant** — `cover_small_2x` (180x256), `cover_big_2x` (528x748) — and they are the ones you usually want. **There is no whitelist**: the size is interpolated straight into the URL, so an invalid token yields a silent 404 and a broken image rather than an error. Verify a new token against a real URL before shipping it.

**Pick the size against DEVICE pixels, not CSS pixels.** This is the trap: a 60px-wide square looks like it wants `cover_small` (90x128), but a phone is the high-DPI case — 60 CSS px on a 3x screen needs 180 device px, so `cover_small` is visibly soft on nearly every phone, i.e. worst on the device class a smaller source is meant to help. **Multiply the CSS width by 3 before choosing.**

The three `Game` properties that wrap this:

| Property | IGDB size | For |
|---|---|---|
| `display_image_url` | `cover_big` (264x374) | **The default, at every size the others do not name.** Covers CSS widths up to ~88px at 3x and ~132px at 2x. |
| `display_image_url_small` | `cover_small_2x` (180x256) | Surfaces drawing MANY covers at thumbnail size, where bandwidth beats sharpness. Its one caller is the challenge Hall of Fame board (25-26 covers per row, 8 rows a page). |
| `display_image_url_large` | `cover_big_2x` (528x748) | Share cards and other large single renders. |

**The size bands are not a rule you can apply from this table alone** — measure the surface. `display_image_url` is used by ~30 templates at everything from quarter-tiles in a 4-up mosaic to a game-page hero, so "the default" means exactly that and not a size band. The Hall of Fame board is instructive about how wide one surface's range can be: A-Z draws **nine** squares across and Job Coverage **five** per shelf, so cells run 32px to 112px on the same page, demanding ~97 to ~225 device px. `cover_small_2x` is ~20% short at that top end, accepted there to keep a 53% byte saving on phones. Another surface may make the opposite trade.

A density `srcset` would serve all of these properly, but the project has no precedent for one (`landing.html`'s `srcset` is webp/png format switching, not resolution), so named sizes remain the cheaper answer. PSN fallback URLs have no size knob, so a concept without a trusted match always serves full-size art whichever property is used.

`status` values:
- `auto_accepted`: Matched at >= 85% confidence and enrichment applied automatically.
- `pending_review`: Matched at 50-84% confidence, awaiting staff approval.
- `accepted`: Match approved manually after pending review.
- `rejected`: Match rejected manually (rare; usually rematched instead).
- `no_match`: Matching ran but no IGDB result was found. The row exists as a marker so subsequent default enrichment passes skip the concept and so the unmatched review queue can surface it for manual intervention. `igdb_id`, `igdb_name`, `match_confidence`, and `match_method` are all blank/null on these rows.

### RematchSuggestion
FK to Concept (many per concept). Triage queue entry for `rematch_auto_accepted` proposals that didn't clear the auto-apply bar. Snapshots the old and proposed IGDB id/name/confidence/method plus the full proposed IGDB payload (`proposed_raw_response`) so approval can swap the IGDBMatch without re-querying IGDB. `status` is `pending`, `approved`, or `dismissed`; admin actions on `RematchSuggestionAdmin` drive the state transitions. See [Phase 3: Rematch Sweep](#phase-3-rematch-sweep) for the apply rules.

### Concept Additions
- `igdb_genres` (JSONField): Genre names from IGDB, separate from PSN's `genres` field
- `igdb_themes` (JSONField): Theme names from IGDB (no PSN equivalent)

## Key Flows

### 10-Strategy Matching Pipeline

When `IGDBService.match_concept(concept)` is called, strategies run in order, **accumulating candidates**. Each strategy's best result is compared against the best-so-far; the pipeline short-circuits only when a strategy produces a candidate at or above the auto-accept threshold. Otherwise every strategy runs so a later one can beat an earlier pending-review hit. `match_game(game)` runs the same pipeline against a Game's trophy-group title, skipping Strategy 1.

| # | Strategy | API Calls | What It Catches |
|---|----------|-----------|-----------------|
| 1 | **External PSN ID** | 1-2 | Games with PlayStation Store IDs in IGDB. Skipped by `match_game` (SKUs tie to packaging, not trophy lists) |
| 2 | **Fuzzy search** (PS-filtered) | 1 | Standard title matching, handles 90%+ of games |
| 3 | **Exact name query** (PS-filtered) | 1-2 | Base games buried under DLC in fuzzy search (e.g. Batman: Arkham Knight) |
| 4 | **Fuzzy search** (unfiltered) | 1 | PC-first games that came to PlayStation later (e.g. The Finals); confidence is reduced by 5% (floored at the review threshold) to reflect the looser filter |
| 5 | **Alternative name search** (`/alternative_names`) | 1-2 | Regional/marketing title variants (e.g. "Sly Raccoon" -> "Sly Cooper and the Thievius Raccoonus"). Latin-script variants |
| 6 | **Localized name search** (`/game_localizations`) | 1-2 | Per-region **native** titles (Japanese/Korean/Chinese) that live only in IGDB's localization index, not in `/games.name` or `/alternative_names` (verified: "流行り神" / Hayarigami) |
| 7 | **Truncated title search** | 1 | Series prefix before a colon/dash (e.g. "Sly 3: Honour Among Thieves" -> search "Sly 3"), capped below auto-accept |
| 8 | **Generic `/search` endpoint** | 1 | The website search-bar index; looser fuzziness, better alt-name recall. Capped below auto-accept (always pending review) |
| 9 | **CJK romanization fallback** | up to 9 | Native CJK titles absent from every IGDB index. Romanizes via pykakasi / pypinyin / hangul-romanize, generates spaced + compact + rendaku-voiced variants, and re-runs the high-signal searches. Capped below auto-accept |
| 10 | **Platform-blind last resort** | 1 | Fires ONLY when every platform-aware strategy returned nothing. Re-runs the unfiltered search with the platform-overlap gate disabled, requires a strong name match (`_PLATFORM_BLIND_NAME_FLOOR = 0.70`), and always lands in pending review with method `name_no_platform` (IGDB simply missing the PS platform, not a wrong same-named game) |

All strategies (except external ID) filter out likely DLC results before scoring, using a name-pattern heuristic (entries with " - Skin", " - Pack", " - DLC", " - Season Pass", etc.).

Strategies 5, 6, and 9 exist specifically to bridge foreign-language titles. See the **Foreign-title matching** gotcha below for the one class they can't handle.

### Title Cleaning

Before searching IGDB, titles are cleaned by `_clean_title_for_search` to improve match rates:

- **Apicalypse/trademark glyphs stripped FIRST**: `:` `;` `"` `\` `()` `{}` `[]` `•` `™` `®` `©` are removed *before* unicode normalization. Order is load-bearing: NFKD compatibility-decomposes ™ -> "TM", ® -> "R", © -> "C", so stripping them afterward would leave "south parktm" and corrupt the search.
- **Unicode normalized (CJK-safe)**: routed through `_unicode_normalize_for_matching` (see below).
- **Platform suffixes stripped**: "It Takes Two PS4 & PS5" -> "It Takes Two"
- **Edition / year suffixes stripped**: "Croc Legend of the Gobbos Platinum Edition" -> "Croc..."; "Alone in the Dark 2 (1996)" -> "Alone in the Dark 2"
- **Brand prefixes stripped**: "Disney Pixar Toy Story 3" -> "Toy Story 3"
- **Lowercased**: IGDB search handles ALL CAPS poorly
- **Targeted fixups**: "neogeo" -> "neo geo" (IGDB writes it as two words); PSN trophy-group noise ("&lt;Game&gt; Trophies", "Trophies for &lt;Game&gt;") stripped, but only when stripping leaves a non-empty title.

#### CJK-safe normalization

`_unicode_normalize_for_matching` branches on whether the title contains any CJK-family character (`_CJK_PATTERN`: hiragana, katakana, CJK ideographs, Hangul, **and the Halfwidth/Fullwidth Forms block U+FF00-FFEF**):

- **Contains CJK -> NFKC.** NFKD + combining-mark strip is correct for Latin accents (é -> e) but *destroys* Japanese: パ (U+30D1 "pa") decomposes to ハ + combining handakuten, and stripping the mark leaves "ha", a different syllable. NFKC preserves precomposed characters while still doing the compatibility conversions we want (fullwidth １ -> 1, fullwidth tilde ～ U+FF5E -> ASCII ~). CJK characters otherwise pass through **unchanged** — cleaning never transliterates.
- **Pure Latin -> NFKD + combining-mark strip** (the accent-folding behavior).

Worked example — `マクロス30～銀河を繋ぐ歌声～` (Macross 30): the fullwidth `～` puts it in the CJK branch -> NFKC -> `～` becomes `~` (not in the strip list, so it survives), `30` stays `30`, kanji/katakana preserved. The result still shares no characters with IGDB's English "Macross 30: Voices across the Galaxy" name, which is why only Strategies 5/6/9 can bridge it.

#### CJK romanization (Strategy 9)

When a native CJK title is absent from `/games`, `/alternative_names`, AND `/game_localizations`, `_try_romanize` transliterates it (pykakasi for Japanese, pypinyin for Chinese, hangul-romanize for Korean) and re-runs the high-signal searches with the romanized string. For pure-Japanese titles it generates three variants — morpheme-spaced ("hayari kami"), compact ("hayarikami"), and rendaku-voiced ("hayarigami", via `_RENDAKU_MAP`) — because IGDB's search keyword doesn't tolerate single-character edits. Romanization never mutates the stored title; it only produces alternate *search* strings, and every resulting match is capped below auto-accept for staff verification.

### Confidence Scoring

Each IGDB result is first filtered by **platform overlap** (a hard requirement, not a confidence modifier): the IGDB result must list at least one PlayStation platform that the concept's games also have. Results with no overlap are skipped before scoring runs.

IGDB VR platforms are treated as implying their host hardware during this check: PSVR (165) implies PS4 (48), and PSVR2 (390) implies PS5 (167). This is necessary because PSN does not surface PSVR/PSVR2 (Sony only reports the host platform), while IGDB regularly lists VR titles as VR-only. Without the expansion a fresh PS5 concept would never overlap a PSVR2-only IGDB entry, and the game would silently fail to enrich. The expansion is one-directional: a concept whose only platform is PS4 is NOT treated as if it were also on PSVR (that would auto-bridge every PS4 game to every PSVR-only IGDB entry).

For results that survive the platform filter, the score considers:

- **Title similarity**: SequenceMatcher ratio against the primary name AND every `alternative_names[].name` AND every `game_localizations[].name`, keeping the best ratio (so a native-language localized title scores as well as the English name)
- **Containment**: PSN title is a substring of IGDB name (or vice versa)
- **Main game boost**: +10% for category 0 entries with name containment
- **DLC penalty**: -15% for non-main-game categories
- **Release year proximity**: +5% if within 1 year
- **Publisher match**: +5% if publisher names match

Thresholds: >= 85% auto-accepted, >= 50% pending review. There is no hard discard floor for results that pass platform overlap; the lowest-scored survivor is still surfaced for staff review (so no signal is lost).

### Enrichment Pipeline

1. Match found with confidence >= 0.85: auto-accepted, enrichment applied immediately
2. Match found with confidence 0.50-0.84: IGDBMatch created with `pending_review` status, enrichment deferred
3. No match found by any of the 10 strategies: IGDBMatch created with `no_match` status (via `IGDBService.record_no_match`). Default enrichment runs skip these on subsequent passes; use `--retry-no-match` to re-attempt them or `--unmatched` to assign manually. `record_no_match` refuses to overwrite an existing accepted/pending/rejected row.
4. Staff approves pending match via admin action or `--manual`: enrichment applied
5. Enrichment creates Company records, ConceptCompany entries, Franchise + ConceptFranchise rows (see below), updates Concept's `igdb_genres`/`igdb_themes`, and adds VR platforms to Games

Each Concept matches independently. Family-based propagation was removed because it caused regional/platform variants to inherit incorrect data when one sibling matched poorly. PS4 and PS5 versions of the same game now each get their own full IGDBMatch record, as do regional siblings, and each is matched and reviewed on its own merits.

### Franchise Enrichment

`IGDBService._create_concept_franchises` walks the IGDB response's `franchise` (singular), `franchises` (plural), and `collections` fields and creates one normalized link per entry. All non-excluded links are equal — the writer does NOT designate a primary franchise. Dedup key is `(igdb_id, source_type)` because IGDB franchises and collections live in separate ID namespaces.

The writer:
- Creates `Franchise` rows via `get_or_create(igdb_id, source_type)` with the IGDB name + a slug. Handles slug collisions across namespaces by retrying with a disambiguated `{slug}-{igdb_id}`.
- Creates `ConceptFranchise` rows via `get_or_create(concept, franchise)` with `is_spinoff` derived from the `/collection_memberships` endpoint (live path only).
- NEVER touches `is_excluded` on existing rows — that's admin territory; clobbering on every refresh would defeat the point of the override.
- Skips entirely when `concept.franchises_locked=True` so manual curation is sticky.

**Spin-off memberships.** The game payload's `collections` array is flat — it does not say *how* a game relates to each series. That distinction lives only on IGDB's `/collection_memberships` endpoint, where each (game, collection) row carries a `type`: **1 = "Member"** (normal) or **2 = "Spin-off"** (e.g. Agents of Mayhem is a Member of the Agents of Mayhem series but a *Spin-off* of Saints Row). When a matched game has collections, `_create_concept_franchises` makes one extra `IGDBService.fetch_collection_memberships([game_id])` call and stamps `ConceptFranchise.is_spinoff` per collection link (franchise links are never spin-offs). The call is skipped entirely when the game has no collections, and it runs once per match enrichment (not per sync). Spin-off links are suppressed from the Series' game list/counts ([franchise_views.py](../../trophies/views/franchise_views.py)) and from collection badge stage coverage ([badge_coverage_service.py](../../trophies/services/badge_coverage_service.py)); a future "spin-offs only" view is a trivial filter flip since the data is retained. Because the type was never stored in `raw_response`, the one-time/repair backfill (`backfill_collection_spinoffs`) re-queries IGDB rather than reading the cache.

Deduplication and identity lookups use the composite `(igdb_id, source_type)` key throughout. An earlier implementation dedup'd by `igdb_id` alone, which silently collapsed franchise id 222 ("NCAA") into collection id 222 ("Army of Two") and corrupted thousands of `ConceptFranchise` links across the database. The recovery was a schema migration (dropping the old global-unique constraint), an enrichment-code fix, and a full rebuild via `rebuild_franchises_from_cache --wipe`. If franchise data ever looks suspicious again, run `inspect_franchise_data` to check for drift between the raw IGDB response and the stored links.

### VR Platform Detection

Sony does not provide VR platform information. During enrichment, if IGDB reports PSVR (platform 165) or PSVR2 (platform 390), the system appends `'PSVR'` or `'PSVR2'` to `Game.title_platform` for all games under that Concept. Only adds, never removes.

### Canonical Id Resolution for GameFamily

GameFamily is keyed on IGDB id (Phase 2.6), but IGDB assigns distinct ids to each *release* of a game — a remaster, a port, or an edition is a separate entry from the original. Using `IGDBMatch.igdb_id` verbatim as the family key would scatter the same underlying game across multiple one-version families.

`IGDBService._resolve_canonical_igdb_id(raw_response, fallback_id)` resolves derivative releases up to their canonical entry before the family lookup:

- **`version_parent`** always takes priority when set (editions like Deluxe, GOTY, Anniversary). Note: Director's Cuts and other Expanded Editions are *not* in this category — IGDB models those as game_type 10 with `parent_game` instead.
- **`parent_game`** is honoured only when `game_type.id ∈ {8=Remake, 9=Remaster, 10=Expanded Game, 11=Port}`. DLC (1) and Expansion (2) also populate `parent_game` but must NOT collapse into the base game's family — the game_type gate prevents that. Neither does a **Standalone Expansion (4)** since 2026-10: it is its own game, so the walk stops at it (a remaster or port OF one resolves to the expansion). See [Game Family](../features/game-family.md#gotchas-and-pitfalls).
- Both absent → use the match's own `igdb_id` (the game is its own canonical entry).

Example: Jak and Daxter: The Precursor Legacy has three IGDB entries — #1528 (PS2 original), #302690 (PS3 HD remaster with `parent_game=1528`, `game_type=Remaster`), and #325261 (PS4 port with `parent_game=1528`, `game_type=Port`). With canonical resolution they all key on family `igdb_id=1528`, but each keeps its own `IGDBMatch` row so platform/release-date/company data stays release-specific.

Example: Death Stranding has two IGDB entries — #19564 (PS4 original) and #152063 (Director's Cut, with `parent_game=19564`, `game_type=Expanded Game`). With canonical resolution both key on family `igdb_id=19564`.

Used by both the live path (`_link_concept_to_family` during `_apply_enrichment`) and the `backfill_game_families_from_igdb` command.

### Compilation Detection and Splitting (Phase 1 + Phase 5)

`IGDBMatch.is_likely_compilation` is a Tier 1 flag set True when IGDB's `game_type.id` is 3 (Bundle) or 13 (Pack). It's IGDB-side informational: the signal that IGDB thinks this is multi-game product packaging. It does NOT check PSN-side state, so single-SKU bundles that ship on PSN as one unified trophy list also get the flag.

The **splittable** subset is the intersection `is_likely_compilation=True AND concept.games.count() >= 2`. Those concepts have multiple PSN-side trophy lists bundled together and are the ones that benefit from splitting. The `IGDBMatchAdmin` exposes a dedicated "splittable compilation" filter for one-click triage.

The split flow lives in `trophies/services/concept_split_service.py`:

1. **`preview_split(concept)`** — read-only; returns the proposed parent rename + child-concept plan + any validation issues (locked games, insufficient game count). Used by the admin confirmation page.
2. **`split_compilation(concept=..., user=...)`**: pick a "kept" Game by platform priority (PS5 > PS4 > PS3 > PSVita > PSP > PS2 > PS1). In one transaction, under the catalogue locks, the parent keeps that Game and takes its title, its compilation-era IGDBMatch is deleted, and each other Game moves to a brand-new child Concept (one Game per child). Enrichment of all of them runs after the commit. A `ConceptSplitEvent` row records the parent's pre-split snapshot for reversal.
3. **`reverse_split(event=..., user=...)`**: moves the child Games back in one plan ([concept-model.md](concept-model.md), Moving several Games). Each emptied child merges into the parent with everything hunters added to it since. If any of those merges is refused, nothing is reversed. The parent's title is restored and enrichment re-runs against the bundle name.

Both flows are reached via Django admin actions:
- **`IGDBMatchAdmin` → "Split compilation concept(s)"** — select splittable rows, confirmation page renders `preview_split` output per row, execute performs the splits with per-row error handling.
- **`ConceptSplitEventAdmin` → "Reverse split"** — select events, confirmation page lists parent + children, execute performs the merge back.

Note: the split algorithm intentionally does NOT consult IGDB's `bundles` or `collection.games` fields for member discovery. Each child has one PSN-side Game with a clean title; the Phase 2 matcher (`_pick_search_title` → game-title input) resolves each child to its own IGDB entry independently. No bespoke IGDB member-mapping logic needed.

### Phase 3: Rematch Sweep

`rematch_auto_accepted` replays the current matching pipeline against every `IGDBMatch` with `status='auto_accepted'`. The goal is to re-evaluate matches made under earlier (inferior) pipeline behaviour now that Phase 2 inputs (search-title selection, best-so-far accumulation, Strategy 6 localized-name, Strategy 8 `/search`, Strategy 9 romanization) are in place. Human-approved matches (`status='accepted'`) are intentionally excluded: the admin already signed off on those outcomes.

For each match the command compares the new pipeline's top candidate against the stored match and applies one of four rules:

| Case | Action |
|---|---|
| Same IGDB id | Skip silently, no record |
| Different id, new confidence >= auto-accept threshold AND > old confidence | Apply new match via `process_match` (clear upgrade) |
| Different id, below threshold OR <= old confidence | Keep old, write a `RematchSuggestion` row for admin review |
| Pipeline returns no match | Keep old, log anomaly |

`RematchSuggestion` rows snapshot the full proposed IGDB payload (`proposed_raw_response`) so the admin action can apply the swap without re-querying. The `RematchSuggestionAdmin` provides per-row context (old vs. proposed id/name/confidence, delta), plus `Apply` and `Dismiss` bulk actions. Apply routes through `process_match`, which overwrites the existing IGDBMatch and re-runs `_apply_enrichment` (family relinking, CJK title promotion, companies, franchises).

Idempotence: re-running the command against the same auto-accepted pool refreshes any existing pending suggestion for the same `(concept, proposed_igdb_id)` pair rather than duplicating rows.

### Sync Pipeline Hook

In `token_keeper.py`, when `_job_sync_title_id` creates a NEW concept (either via `PsnApiService.create_concept_from_details()` or as a stub default concept), enrichment is **deferred** to the end of the sync rather than fired inline.

1. `_defer_igdb_enrich(profile_id, concept)` adds `concept.id` to a per-profile Redis set: `profile:{profile_id}:pending_igdb_enrich` (TTL 6h as a crash safety net).
2. `_job_sync_complete` drains the set at its `igdb_enrich` phase (runs before the health check) and calls `_try_igdb_enrich(concept)` for each queued concept. This step is **per-game anchoring**, not concept-level enrichment: for each Game in the PSN concept, it runs `match_game(game)` (the canonical trophy-group-title signal) and routes the Game to its per-version IGDB-anchored Concept via `anchor_game_to_canonical(game, raw_id, raw_data=...)`. The IGDB game record from `match_game` is threaded through so `anchor_game_to_canonical` doesn't re-fetch the same id. The PSN concept is merged away once empty. A concept whose lock or database connection was lost stays in the set for this profile's next sync; only finished ones are removed.
3. When no Game in the concept matches per-game, `_try_igdb_enrich` falls back to concept-level `IGDBService.enrich_concept(concept)` (uses `match_concept` against `unified_title`) so true compilations whose individual game titles miss but whose collection title hits IGDB still get an IGDBMatch. If that also misses, it records `no_match` so the weekly retry cron (`enrich_from_igdb --missing-or-no-match`) picks the concept up later.

The deferral matters because the early `try_anchor_new_game` call in `_job_sync_title_id` runs before `sync_trophies` populates trophy groups — `_extract_trophy_group_title` returns empty, `match_game` returns None, and every new Game falls through to a PSN concept. The actual anchoring has to wait until trophy data is in place, which is why it's drained at sync_complete and not inline.

Properties:
- Only fires for newly created concepts (not existing ones).
- Fires for all concepts including `PP_` stubs. Stubs benefit the most from IGDB enrichment because they lack PSN-side metadata.
- If Redis is unreachable, `_defer_igdb_enrich` falls back to inline `_try_igdb_enrich` so enrichment still happens.
- If `_job_sync_complete` never fires (sync crashed), the weekly `enrich_from_igdb --missing-or-no-match` cron picks up any concepts left without an IGDBMatch row.

## Integration Points

- **Cover Art (IGDB-first)**: `Game.display_image_url` resolves in this order: **trusted IGDB cover → `concept.concept_icon_url` (PSN MASTER, skipped for `PP_*` stub concepts) → `game.title_image` → `game.title_icon_url`**. IGDB is the primary source, not a fallback: enrichment coverage is ~16k of ~18k concepts and IGDB provides consistent portrait aspect ratios where PSN art varies (PS4 ≈ 4:3, PS5 ≈ square). `Concept.get_cover_url(size)` returns the PSN MASTER icon for non-stub concepts, else constructs an IGDB cover URL from `igdb_cover_image_id` for trusted matches. `Concept.cover_url` property provides no-arg access. All game-cover containers across the site use `aspect-[3/4]` with `object-cover object-top`. **All querysets that render covers must `select_related('concept', 'concept__igdb_match')` — this is load-bearing since IGDB is the first lookup on every render — and must pair it with `.defer('concept__igdb_match__raw_response')`.** The defer is not optional: `raw_response` is the ~30KB IGDB API blob no cover template reads, and pulling it into the join payload across concurrent renders was the trigger for the May 2026 web-server OOM. CLAUDE.md states the pairing as a hard rule; this doc omitted the second half of it for some time.
- **Shovelware Detection** (`trophies/services/shovelware_detection_service.py`): Company `company_size` and `game_engine_name` can be used as additional shovelware signals
- **Stats Service** (`trophies/services/stats_service.py`): DELETED 2026-08 with My Stats. It aggregated top developers / unique developer counts via a bulk ConceptCompany query; whatever replaces My Stats will want the same shape.
- **SEO Tags** (`core/templatetags/seo_tags.py`): Developer as `author` Organization, `timeRequired` ISO 8601 duration, IGDB genres with PSN fallback
- **Game Detail Template**: Developer display, estimated completion time
- **Badge System**: Developer badge type already exists; Stages can group Concepts by developer via ConceptCompany queries
- **Game Grouping Service** (`trophies/services/game_grouping_service.py`): The Franchise and Company detail pages both group games by IGDB id so multi-platform releases stack as "versions" of one card. `build_igdb_groups()`, `sort_groups()`, `pick_hero_cover()`, `compute_user_progress_stats()`, and parameterised cover-art Subquery factories live here. Both features' detail pages use the shared `templates/trophies/partials/franchise_detail/game_groups_list.html` partial to render per-group cards with identical per-version UI (progress rings, trophy counts, flag badges, etc.). See [Franchise System](../features/franchise-system.md) and [Company System](../features/company-system.md).

## Gotchas and Pitfalls

- **Concept.absorb() ties IGDB enrichment to the IGDBMatch**: IGDB-derived through-rows (ConceptCompany, ConceptGenre, ConceptTheme, ConceptEngine, ConceptFranchise) are a deterministic projection of the concept's IGDBMatch, so they migrate ONLY when the target inherits the source's match (i.e. the target had no match of its own — `inherit_match`). When the target keeps its own match, the source's enrichment belongs to a different IGDB game and is dropped (cascade-deletes with the source), not merged. On the inherit path companies merge roles (OR of flags) and genres/themes/engines/franchises dedup by their respective id. Merging these unconditionally was the re-anchor bug: re-pointing an erroneously-matched concept stacked both matches' developers/genres/franchises onto the survivor. Any NEW model with an FK to Concept needs a registry entry too ([concept-model.md](concept-model.md)); an IGDB-derived one is `TRAVELS_WITH_MATCH`, and its `absorb()` branch is gated on `inherit_match`.

- **No IGDB call while catalogue locks are held**: other workers wait on those rows for as long as IGDB takes. `IGDBService._request` raises in tests (`CATALOGUE_REFUSE_NETWORK_UNDER_LOCKS`) and logs an error in production. Ask first, then apply ([concept-model.md](concept-model.md), Moving several Games).

- **Franchises and collections are separate IGDB namespaces**: The `Franchise` table stores both, distinguished by `source_type`. The composite `(igdb_id, source_type)` unique constraint is load-bearing — do NOT reinstate global unique on `igdb_id` alone or cross-namespace ID collisions (franchise id 222 vs. collection id 222) will silently corrupt links across the DB. An earlier version shipped with that bug; recovery required a full rebuild. Any code that does `Franchise.objects.get(igdb_id=x)` without also passing `source_type` is at risk.

- **`is_excluded` survives only under the lock**: `ConceptFranchise.is_excluded=True` is an admin override that hides a specific link from browse / detail / badge coverage. The IGDB writer doesn't touch the column, but the row itself is wiped+recreated on every enrichment refresh of an unlocked concept (`_wipe_concept_enrichment` deletes all ConceptFranchise rows, then `_create_concept_franchises` recreates them with `is_excluded=False`). The exclusion is sticky ONLY when `concept.franchises_locked=True`. Document this when staff sets an exclusion; otherwise it'll vanish on the next refresh.
- **VR platform overlap is asymmetric**: `VR_HOST_PLATFORM` (in `igdb_service.py`) expands the IGDB-side platform set so PSVR implies PS4 and PSVR2 implies PS5, allowing fresh PS4/PS5 concepts to match VR-only IGDB entries. The reverse direction is intentionally NOT applied — concepts on PS4 are not treated as if they were also on PSVR, since that would auto-bridge every flatscreen PS4 game to every PSVR-only IGDB entry. If you ever need to expand the concept side too, scope it tightly (e.g. only when a sibling Game on the same Concept already carries the VR tag).
- **Distributed rate limiting**: All workers share a Redis sorted set (`igdb_rate_limit`) as a sliding window counter. Set conservatively to 3 req/sec (IGDB allows 4). Do not bypass.
- **IGDB tokens expire**: Access tokens last ~60 days. Cached in Redis (`igdb_access_token`). Auto-refreshes on expiry.
- **IGDB v4 field migration (category, status, external_games.category)**: IGDB v4 renamed the game-level enums `category` -> `game_type` and `status` -> `game_status`, and the external-id enum `external_games.category` -> `external_games.external_game_source`. The numeric IDs are preserved across the rename (36 still means PlayStation Store, 0 still means Main Game, 3/13 still means Bundle/Pack). `GAME_FIELDS` requests both old and new variants for the transition window; reader code should prefer the new variants and fall back to the old fields only when the new ones are absent. As of Phase 6, `search_by_external_id` filters on the new `external_games.external_game_source = 36`. The deprecated fields can be dropped from `GAME_FIELDS` once backfill confirms the new fields are universally populated.
- **Foreign-title matching has one unfixable class: the translated subtitle.** Strategies 5 (alt-names), 6 (`/game_localizations`), and 9 (romanization) bridge most non-English titles, but they all rely on either IGDB storing the native/romanized string OR the two titles sharing characters after transliteration. When IGDB has NO localization/alt-name row and its canonical subtitle is *translated* rather than *transliterated*, nothing bridges it. Example: PSN "マクロス30～銀河を繋ぐ歌声～" (romanizes to "...ginga o tsunagu utagoe") vs IGDB "Macross 30: **Voices across the Galaxy**" — the subtitle is a translation, so romanization yields no overlapping characters and the only shared token is the "Macross 30" numeric anchor, far below threshold. These land in `no_match` **by design** and require a manual anchor (`enrich_from_igdb --manual <igdb_id> --concept-id X`, or `anchor_game_to_canonical`). This is an IGDB data gap (missing native-language row), not a matcher weakness; adding one wouldn't help because there is no romanization-independent signal to match on. Before assuming manual is required, confirm IGDB genuinely lacks a `game_localizations` / `alternative_names` entry for the title (check the game's IGDB page or the live payload) — if one exists, Strategy 6/5 should already catch it and the gap is elsewhere.
- **IGDB search buries base games under DLC**: For games with many DLC entries (Batman: Arkham Knight has 30+), the fuzzy search returns only DLC. The exact name query (strategy 3) bypasses this.
- **ALL CAPS titles**: IGDB search handles all-caps poorly. Title cleaning lowercases before searching.
- **Colon in titles**: Colons break IGDB's Apicalypse query parser. Stripped from fuzzy search queries, preserved for exact name `where` clauses.
- **Time-to-beat is community-sourced**: Not all games have it. Newer/niche games often have empty time-to-beat data. Fields are nullable.
- **`Concept.release_date` vs. `Game.platform_release_date`**: `Concept.release_date` is sourced from `IGDBMatch.igdb_first_release_date`, which is the earliest PS release across ALL versions of the concept. On a per-Game detail page that's misleading: a PS5-only re-release with a PS3 sibling shows the PS3 date. Use `Game.platform_release_date` (property on `Game`) instead — it filters `igdb_ps_release_dates` by `Game.title_platform`, prefers `status=Release` entries, and falls back to `Concept.release_date` when no platform-specific data is available. Requires `concept__igdb_match` to be prefetched on the caller's queryset.
- **Multiple Concepts can share an IGDB ID**: PS4, PS5, PS3, and regional siblings of the same game can each have their own IGDBMatch row pointing at the same `igdb_id`. The unique constraint was dropped (only `db_index=True` remains) so each concept owns its own enrichment lifecycle. As of Phase 2.6, shared-IGDB-id concepts are deterministically grouped into the same `GameFamily` by `_link_concept_to_family` — no external diagnostic command is needed any more.
- **Company mergers**: IGDB tracks renames/mergers via `changed_company_id`. `Company.rename_chain()` returns every identity from this one to the current one (cycle-guarded), and the `Company.current_company` property is its last entry. When displaying company names, prefer `current_company` for accuracy. A merger is two predecessors pointing at ONE successor, so never treat "walk down from the successor" as "this studio's history": that sweeps in the merger partner (see the badge coverage audit in [cron-jobs](../guides/cron-jobs.md#audit_badge_coverage)).
- **`involved_companies` can list the same company twice**: IGDB sometimes splits a single studio's roles across multiple rows (e.g. one row with `developer=True`, a second row with `publisher=True`, both pointing at the same company id). `_create_concept_companies` pre-aggregates by IGDB company id and OR-merges the four role flags before writing, so a studio that both develops and publishes ends up with both flags True on its single ConceptCompany row. Walking through the rows naively with `update_or_create` would silently lose whichever role appeared first; that bug shipped briefly in 2026 and required a `rebuild_concept_enrichment` pass to repair.
- **Raw response storage**: The `raw_response` JSONField stores the full IGDB API response (5-20KB per game). Tier 2 data can be parsed later without re-querying.
- **no_match never overwrites real matches**: `IGDBService.record_no_match()` checks for an existing IGDBMatch first and bails if its status is anything other than `no_match`. This means if `--all` is run and a previously-accepted concept temporarily fails to match (transient IGDB hiccup), the accepted row is preserved. The summary still counts it as `no_match` since the matcher returned nothing, but the DB is left untouched.

- **Sync-side enrichment writes `no_match` markers too**: `_try_igdb_enrich` in `token_keeper.py` calls `record_no_match()` whenever `enrich_concept()` returns None. Before this was added, sync-time miss-matches left concepts with no IGDBMatch row at all, which caused them to be picked up repeatedly by the default `enrich_from_igdb` queryset on every manual run. Now they get a `no_match` marker on first attempt and are only re-tried by the weekly `--missing-or-no-match` cron (or an explicit `--retry-no-match`).

## Management Commands

| Command | Purpose | Typical Usage |
|---------|---------|---------------|
| `enrich_from_igdb` (default) | Enrich concepts without any IGDBMatch row (skips `no_match` markers) | `python manage.py enrich_from_igdb` |
| `enrich_from_igdb --concept-id X` | Enrich a single concept | `python manage.py enrich_from_igdb --concept-id 12345` |
| `enrich_from_igdb --refresh` | Re-fetch IGDB data for all accepted matches | `python manage.py enrich_from_igdb --refresh` |
| `enrich_from_igdb --retry-no-match` | Re-run matching against concepts previously recorded as `no_match`, oldest first by `last_synced_at` | `python manage.py enrich_from_igdb --retry-no-match` |
| `enrich_from_igdb --missing-or-no-match` | Re-run matching against the union of concepts with no IGDBMatch row plus concepts marked `no_match`, oldest first (NULLS FIRST). Used by the weekly retry cron. | `python manage.py enrich_from_igdb --missing-or-no-match --max-minutes 60` |
| `enrich_from_igdb --max-minutes N` | Hard runtime cap. Loop exits cleanly with a partial summary once N minutes have elapsed. Pairs with `--missing-or-no-match` for predictable Render cron billing. | `python manage.py enrich_from_igdb --missing-or-no-match --max-minutes 60` |
| `enrich_from_igdb --search "query"` | Search IGDB and display results | `python manage.py enrich_from_igdb --search "Batman Arkham Knight"` |
| `enrich_from_igdb --manual ID --concept-id X` | Manually assign an IGDB game | `python manage.py enrich_from_igdb --concept-id 200472 --manual 5503` |
| `enrich_from_igdb --review` | Show pending matches with alternatives | `python manage.py enrich_from_igdb --review` |
| `enrich_from_igdb --unmatched` | Interactive queue of `no_match` concepts for manual assignment | `python manage.py enrich_from_igdb --unmatched` |
| `enrich_from_igdb --force` | Re-match all concepts (overwrites) | `python manage.py enrich_from_igdb --all --force` |
| `enrich_from_igdb --verbose` | Enable detailed search/scoring logs | `python manage.py enrich_from_igdb --verbose` |
| `enrich_from_igdb --dry-run` | Preview without saving | `python manage.py enrich_from_igdb --dry-run` |
| `rematch_auto_accepted` | Re-run the matching pipeline against every `auto_accepted` match. See [Phase 3: rematch sweep](#phase-3-rematch-sweep). | `python manage.py rematch_auto_accepted --dry-run` |
| `rebuild_concept_enrichment` | Wipe ConceptCompany/Genre/Theme/Engine/Franchise rows for every accepted match and re-apply enrichment from stored raw_response. No IGDB API calls. Use after concept-match reassignments to clear stale enrichment. | `python manage.py rebuild_concept_enrichment --dry-run` |
| `rebuild_franchises_from_cache` | Rebuild Franchise + ConceptFranchise rows from cached `IGDBMatch.raw_response`. No IGDB API calls. `--wipe` deletes existing rows first (locked concepts preserved by default). `--force` bypasses the lock when curated data is also corrupted. | `python manage.py rebuild_franchises_from_cache --wipe` |
| `franchise_stats` | Read-only diagnostic: franchise/collection totals, per-concept coverage, browse-page surfacing counts, sample names. Useful for auditing enrichment coverage. | `python manage.py franchise_stats --samples 20` |
| `inspect_franchise_data` | Read-only diagnostic: compare raw IGDB response to stored links for a concept or franchise. First stop when mis-linked games appear. | `python manage.py inspect_franchise_data --search "College Football"` |

## Cache Keys

| Key Pattern | TTL | Purpose |
|-------------|-----|---------|
| `igdb_access_token` | ~60 days (from Twitch) | IGDB API bearer token |
| `igdb_rate_limit` | 5s (auto-expire) | Distributed rate limiter sliding window (Redis sorted set) |

## Related Docs

- [Data Model](data-model.md): Concept, Game, and related models that IGDB enriches
- [Franchise System](../features/franchise-system.md): user-facing franchise/collection browse + detail pages; how main / also-featured / collections surface to users
- [Company System](../features/company-system.md): user-facing developer/publisher browse + detail pages; shares the game-grouping service with franchise pages
- [Token Keeper](token-keeper.md): Where IGDB enrichment hooks into the PSN sync flow (after `create_concept_from_details()` and during the health-check default-concept fallback path)
