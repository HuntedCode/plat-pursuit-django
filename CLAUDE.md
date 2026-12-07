# PlatPursuit — Project CLAUDE.md

> This file contains project-specific standards. See `~/.claude/CLAUDE.md` for universal collaboration, workflow, and quality standards that apply across all projects.

## Design Standard: Platinum Pursuit

All pages should be designed with the "Platinum Pursuit Standard" in mind: Professional, Sleek, Modern but never losing the charm that comes with our indie development team and our passion for trophy hunting. Flavor text, easter eggs, and nods to the community are welcomed within reason! Fun should always be a priority.

The full visual constitution lives in **[docs/design/visual-identity.md](docs/design/visual-identity.md)**: brief, six adjectives (prestigious, exploratory, rewarding, modern, charming, earnest), four signature primitives (Frame, Pursuer Card, Horizon, Tally), and explicit anti-references. Consult it before any non-trivial visual work. The companion **[docs/design/product-identity.md](docs/design/product-identity.md)** is the strategic frame that visual-identity.md serves.

What a page shows, and in what order, is governed by **[docs/design/page-principles.md](docs/design/page-principles.md)** (2026-10): the signed-in hunter is the focal point, one job per page leads, absence is never shown as content, extras stay but sit behind the job (depth on demand), numbers count what they say, defaults are visible, and adding means replacing. Run its checklist on every new page and every page change.

---

## Page Design Standards

### Overview

Every page in PlatPursuit was rebuilt into one coherent, polished product: a full redesign, not a re-style. **That work is complete (2026-09).** The **Career page (`/career/`) is the finished-quality standard** every page is measured against (see Reference Implementation below).

The standard did not close with the initiative. New pages, and changes to existing ones, are held to the same bar, because the goal it served is permanent: every page should feel like it belongs to the same app, at the same level of polish. All pages build mobile-first; the legacy ZoomScaler scaling system has been removed (see below).

The rebuild's own history lives in **[docs/design/rebuild/rebuild-playbook.md](docs/design/rebuild/rebuild-playbook.md)**: the per-page record, the shared decisions every page inherited, and the from-scratch rule. Read it before reworking an existing page, so its decisions are not re-litigated one page at a time.

### Responsive Philosophy: Three Layouts, Mobile-First

We build **three** layouts per page: **mobile (375px+)**, **tablet (768px+)**, and **desktop (1024px+)**. Tailwind's mobile-first breakpoints mean base styles target phones, with `md:` and `lg:` adding complexity for larger screens.

### Design Targets

- **Mobile (375px+, base)**: Tightest layout. Must be functional and readable at 375px.
- **Tablet (768px-1023px, `md:`)**: More breathing room, multi-column where appropriate.
- **Desktop/4K (1024px+, `lg:`)**: Primary target. Best, most polished experience.

### Breakpoint Strategy

- Base styles (no prefix): Must look correct at **375px** (iPhone SE)
- `md:` (768px+): Tablet, where layouts can expand to multi-column
- `lg:` (1024px+): Desktop, primary design target
- `xl:` (1280px+), `2xl:` (1536px+): Large desktop refinements (optional)
- `sm:` (640px): Available but rarely needed; most layouts jump from mobile to `md:`

### Design System Reference

All styling tokens, patterns, component blueprints, and rules are documented in **[docs/reference/design-system.md](docs/reference/design-system.md)**. This includes:

- Card anatomy and variants (content, utility, browse, page header)
- Component patterns (page headers, filter toolbars, toggle buttons, pagination, browse cards, empty states)
- Responsive spacing progressions (`p-3 md:p-5 lg:p-7`)
- Grid collapse rules (which grids go 1-col on mobile vs. stay multi-col)
- Color/contrast tokens (backgrounds, borders, dividers, hover glow)
- Mobile-specific patterns (icon-only buttons, short dates, hidden timestamps)
- Typography scale

**Consult the design system doc before any non-trivial visual work**, on a new page or an existing one. It is the single source of truth for how components should look and behave.

### Reference Implementation

**The Career page (`/career/`) is the finished-quality standard for the site.** Hold every page to its bar for polish and design coherence. See **[docs/design/rebuild/career-reference-standard.md](docs/design/rebuild/career-reference-standard.md)** for the dimensions that define "done" (design coherence, mobile-first fit, premium motion, performance, interaction, URL/state) and the **"what would Google/Apple do here?" polishing lens** that got it there. Exemplar files: `templates/trophies/career.html` (with its script in `static/js/career.js`), `static/js/claim-ceremony.js`, `static/css/components/claim-ceremony.css`.

The dashboard seeded the design language, but it was **deleted in 2026-08** (`/dashboard/` now 301s to `/`), so it is no longer available as a reference: Career is the bar, and the tokens and patterns live in the design system doc.

### ZoomScaler (removed)

The legacy ZoomScaler transform-scale system (a `.zoom-active` class that scaled a 768px layout down
to fit smaller screens) has been **removed** -- it had no remaining callers. All pages now build
mobile-first (`base(375) -> md(768) -> lg(1024)`), so `grid-cols-1 md:grid-cols-2`-style patterns are
correct everywhere.

The `#zoom-container` / `#zoom-wrapper` divs in `base.html` **remain**, but only as the host for the
modal/ceremony **recede** effect: JS toggles `.pp-receded` on `#zoom-container` and CSS steps back
`#page-recede` (the wrapper around block content) so the page sits behind a ceremony/modal. The chrome
(nav, sub-nav, footer) are siblings of `#page-recede` and hold still. Fixed-position elements (toasts,
modals, mobile tabbar) live OUTSIDE the wrapper divs and are unaffected.

---

## Concept Model: Critical `absorb()` Method

The `Concept.absorb(other)` method in `trophies/models.py` migrates ALL related data from one Concept to another before the old one is deleted. This is called automatically by `Game.add_concept()` when a concept reassignment orphans the old Concept.

**IMPORTANT: When adding any new model with a ForeignKey, M2M, or other relationship to `Concept`, you MUST update `Concept.absorb()` to handle that relationship.** Failing to do so will cause data loss when concepts are reassigned during sync.

**Also classify it in `trophies/services/concept_merge.REGISTRY`** (the same goes for relationships to `ConceptTrophyGroup`): a test derives every relationship from the models and fails until the new one has a disposition and a `protected` flag. And never delete a Concept or trophy group directly: `delete()` refuses outside `concept_merge`; use `guarded_delete()` (see [concept-model.md](docs/architecture/concept-model.md), "Deleting a Concept or a trophy group").

Currently handled by `absorb()`:
- Comments (all types, including historical concept/trophy-level) + votes + reports
- ConceptTrophyGroups (merged FIRST, by trophy_group_id; orphans cascade-delete). This ordering is load-bearing: ratings/reviews below re-point onto the surviving CTG, so the merge must precede them.
- UserConceptRating (re-point concept AND concept_trophy_group to the surviving CTG; dedup by profile + trophy_group_id, NOT the CTG primary key. Both FKs are CASCADE, so leaving concept_trophy_group on `other`'s doomed duplicate CTG silently cascade-deletes the rating — the historical loss bug. Null-CTG base-game ratings re-point concept only)
- Reviews (same as UserConceptRating: re-point concept AND concept_trophy_group to the surviving CTG, dedup by profile + trophy_group_id; concept_trophy_group is non-null + CASCADE so it MUST move off the doomed CTG)
- Checklists + sections, items, votes, reports, user progress
- FeaturedGuide entries
- Profile.selected_background
- Badge.most_recent_concept
- Stage.concepts (M2M)
- Stage.trophy_groups (M2M to ConceptTrophyGroup). A CTG that moves to the survivor carries its stage rows; a doomed DUPLICATE CTG's stage rows are moved onto the survivor's CTG for the same trophy_group_id first (right after the CTG merge), or the cascade silently drops the group from its badge stage
- ConceptBundle.concepts (M2M, per-bundle membership; skips duplicates so target's existing bundle membership isn't disturbed)
- ContractBundle.concepts (M2M episodic-satisfier membership, same dedup pattern as ConceptBundle). NOTE: Contract HOME membership needs NO absorb handling — Contracts are keyed on the raw IGDB id, so a concept's contract is DERIVED from its IGDBMatch (which migrates gated on `inherit_match`); ContractMembership was removed in the igdb-keyed rework.
- StageCompletionEvent.concept (FK, SET_NULL)
- ConceptJoinReview.proposed_concept (FK, SET_NULL — re-pointed to the survivor. The `game` OneToOne needs no branch: games move out before absorb runs and each `join_review` travels with its Game)
- ConceptSplitEvent.parent_concept (FK) + .child_concepts (M2M)
- GameFamily (inherit if target has none)
- Concept.franchises_locked (inherit when `other` was locked, so the curated franchise/collection links the survivor just received stay protected from the next IGDB refresh)
- IGDB enrichment through-rows (ConceptCompany, ConceptGenre, ConceptTheme, ConceptEngine, ConceptFranchise) + IGDBMatch itself travel TOGETHER, gated on `inherit_match` (target has no IGDBMatch of its own). IGDB enrichment is a deterministic projection of the IGDBMatch, so when the target keeps its OWN match (the re-anchor / reassignment case) the source's enrichment describes a DIFFERENT IGDB game and is DROPPED (cascade-deletes with the source), not merged. Only when the target lacks a match does it inherit the source's match AND its enrichment rows (companies merge roles via OR-of-flags; genres/themes/engines/franchises dedup by their respective id). Merging enrichment unconditionally was the re-anchor data bug: re-pointing an erroneously-matched concept left the survivor showing both matches' developers/genres/themes/franchises stacked together.
- Concept.title_ids (merged/deduplicated)
- PSNConceptData (bulk re-point, no dedup: rows are keyed on (psn_concept_id, country) and `concept` is not part of that key, so re-pointing cannot collide. Deliberately unlike the IGDB enrichment branch, which drops the source's rows when the survivor has its own match: IGDB enrichment is a projection of ONE match, whereas PSN rows are independent storefront records and one concept legitimately has several. `PSNRawPayload` follows its row via the OneToOne and needs no branch. This is also the ONLY branch wrapped in its own try/except, because it was added after the branches above it and absorb() is not transactional: a raise here would leave everything above already committed, skip everything below, and stop the caller's `other.delete()`. A capture table nothing reads must not be able to half-migrate a merge)
- `gamelists.GameListItem.concept` (added 2026-09 when the rebuilt Game Lists moved from `Game` keying to `Concept` keying, per the Games/Trophy Lists IA). Re-pointed, never left to cascade: a cascade deletes a hunter's hand-curated backlog entry because of a catalogue merge they never saw. **The dedup is load-bearing and cannot be a bare `.update()`**: a list may already hold the survivor, and `unique(game_list, concept)` then raises mid-merge — which, since `absorb()` is not transactional, commits everything above it, skips everything below, and stops the caller's `other.delete()`. Colliding entries are DROPPED (that list already has the game); the rest move. Dedup is scoped per-list, so somebody else's list holding only the doomed concept is still re-pointed.
- Roadmaps (per-CTG: each Concept may have N Roadmaps, one per ConceptTrophyGroup. Each source roadmap is matched to a surviving CTG by `trophy_group_id` and re-pointed; if the target concept already has a roadmap for that CTG the source's roadmap cascade-deletes with the source concept)

Note: `RoadmapEditLock`, `RoadmapRevision`, `RoadmapNote`, `RoadmapNoteRead`, and the `created_by`/`last_edited_by` FKs on `RoadmapStep`/`TrophyGuide` all FK to `Roadmap` or `Profile`, not `Concept` directly, so they don't need their own absorb branches. They follow `Roadmap` automatically. Likewise `BlurbReport` FKs `UserConceptRating` (the rating's `blurb` field IS the migrated row, and ratings are already handled above), so it follows the rating through absorb (cascades when a rating is deduped, stays attached when re-pointed) and needs no branch of its own.

---

## Image Styling Conventions

### Game Cover Art and Title Images
- **Aspect ratio**: game-cover containers use `aspect-[3/4]` (portrait), matching IGDB's native cover ratio. PSN fallback images (square/4:3) center-crop with `object-top` so game logos at the top of the cover survive.
- **Always** use `object-cover object-top` for game art (IGDB cover, PSN cover art). The `object-top` anchors to the top of the image, preserving game logos/titles when wider PSN fallback art crops in a portrait container.
- **Never** use `object-fill`, it stretches/distorts images.
- In inline-style contexts (share cards rendered by Playwright), use `object-fit: cover; object-position: top`.
- **Image fallback chain (IGDB-first)**: Use `{{ game.display_image_url }}` (with `{% if game.has_cover_art %}` for styling). This is the single source of truth, defined on the `Game` model. Normal path: **trusted IGDB cover → `concept.concept_icon_url` (PSN MASTER, skipped for `PP_*` stub concepts) → `game.title_image` → `game.title_icon_url`**. When `force_title_icon` is set (admin flag), PSN intermediate sources are skipped: trusted IGDB cover → `title_icon_url`. Never reimplement the chain inline, use the helper.
- `concept.bg_url` is deliberately **not** in the cover chain (it's landscape and crops badly in portrait containers). Callers that specifically want the landscape image (e.g. share-card backdrops) should reference `concept.bg_url` directly.
- IGDB cover art is constructed on the fly from `IGDBMatch.igdb_cover_image_id` via `Concept.get_cover_url(size)` / `Concept.cover_url` property. Only used for trusted matches (`is_trusted`). Querysets that render many games **must** `select_related('concept', 'concept__igdb_match')` to keep `display_image_url` from N+1'ing (IGDB is now the first lookup on every render, not the fallback). **Pair every such `select_related` with `.defer('concept__igdb_match__raw_response')`** (or the equivalent path through Trophy / EarnedTrophy / ProfileGame): `raw_response` is the ~30 KB IGDB API blob that is never read by cover-art templates and was the trigger for the May 2026 web-server OOM when concurrent renders piled up the join payload. Pages that genuinely need Tier-2 fields parsed out of `raw_response` opt back in with an explicit `.only('raw_response')` on a targeted queryset. (The one former example, `stats_service._compute_game_library`, was deleted with My Stats in the 2026-08 cutover, so there is currently NO live opt-in. Treat a new one as a decision worth justifying, not a pattern to copy.)

### Trophy Icons
- Use `object-cover` with square aspect ratio (`w-N h-N` pairs or `w-full aspect-square`)

### Badge Images
- Use `object-contain`, badges have transparent backgrounds and custom shapes

### Exceptions
- Generic PS placeholder icons (no `title_image`, no IGDB cover): `object-contain p-3`
- Content rating icons: `object-contain`
- Banner/hero images: `object-cover` but not necessarily square
- User-uploaded content images (guide screenshots): `object-contain h-auto`

---

## Text Clipping Prevention

### Italic Text in Line-Clamped Containers
- **Always** add `pr-1` when combining `line-clamp-*` with `italic` (or when a line-clamped parent contains italic children)
- Italic glyphs slant beyond the text box boundary, and `line-clamp` clips overflow, causing the rightmost characters to be visually cut off
- `pr-1` (4px) provides enough breathing room to prevent clipping

---

## Performance: Per-User Querysets Must DB-Aggregate

PlatPursuit users range from 0 to 250,000+ earned trophies. Code that handles 100 rows fine in code review will OOM the gunicorn worker (or hit the 30-second timeout and 502) for power users. We hit this exact pattern at least eight times across `dashboard_service.py` and `stats_service.py` during the May 2026 whale OOM saga; each instance felt small in isolation but together cost a multi-day firefight.

**Rule:** When a queryset filters by `profile=...` and produces aggregate output (counts, sums, averages, distributions, min/max, group-by tallies), the aggregation must happen in the database. Never iterate the queryset in Python and build Counters/dicts/lists from it.

**Bad:**
```python
counts = defaultdict(int)
for et in EarnedTrophy.objects.filter(profile=profile, earned=True):
    for cg in et.trophy.game.concept.concept_genres.all():
        counts[cg.genre.name] += 1
```

**Good:**
```python
counts = dict(
    EarnedTrophy.objects.filter(profile=profile, earned=True)
    .values('trophy__game__concept__concept_genres__genre__name')
    .annotate(c=Count('id'))
    .values_list('trophy__game__concept__concept_genres__genre__name', 'c')
)
```

Postgres handles the aggregation in bounded memory (`work_mem`) and returns ~10-100 summary rows. Python iteration over 250K+ rows materializes hundreds of MB of ORM objects + JSONFields and takes 30+ seconds.

**Common anti-patterns to flag in review:**
- `for X in queryset:` building counts, sums, or sets — replace with `.values().annotate(Count('id'))` / `.aggregate()`
- `Counter(x.field for x in qs)` — replace with `.values('field').annotate(c=Count('id'))`
- `list(qs.values_list('field', flat=True))` followed by Python aggregation — replace with the above
- `defaultdict(int)` followed by per-row iteration

**Acceptable:** iteration over a profile-scoped queryset bounded by an explicit `[:N]` slice (e.g. `[:8]` for a preview grid). ProfileGame iteration (~hundreds-thousands for whales) is borderline OK for cheap per-row work, but prefer aggregation when possible.

**Diagnostic tool:** `python manage.py profile_render <url> --user <whale_username> --no-warmup` (run via Render Shell against prod) surfaces these issues in 30 seconds, listing the top allocation sites by file:line. If the top entry is a `for X in qs:` loop in our code, it needs fixing.

---

## Premium Preview Pattern: Never Run Heavy Code Against Real User Data

When a feature shows a "locked" or "preview" UI for users who don't have access (premium previews, gated content), the data-fetching code path must NOT execute against the actual user's data. We tripped this twice:

1. The original premium preview rendering ran each premium module's provider against a "showcase profile" inline during the dashboard render, allocating 200-2400 MB per cold-cache hit (the May 2026 homepage OOM class).
2. Phase 0 emptied the `preview_html` template variable but left `is_preview` modules with `load_strategy='server'`, so `get_server_module_data` still executed every premium provider against the real user's data — for free-tier whale users this fanned out to 10+ providers running sequentially against their 250K-trophy dataset, taking 91 seconds and 153 MB per render → 502s on `/`.

**Rule:** Any preview/locked UI's data layer must explicitly check the gate flag and skip work BEFORE invoking the underlying provider. The visual placeholder must come from one of:
1. A static gradient/skeleton (cheapest, currently in use for dashboard premium previews)
2. A hand-crafted sample fixture stored as constants
3. Cached output from a single canonical demo profile, refreshed via cron (NOT on the request path)

**Never** derive the placeholder from the actual viewing user's data on the request path, no matter how visually you hide it (blur, gradient overlay, etc.). The visual lock is harmless; the data fetching isn't.

**Concrete enforcement points:**
- There is currently NO module orchestrator in the codebase. The one that existed, `dashboard_service.get_server_module_data`, skipped `mod.get('is_preview')` items and was deleted with the dashboard in the 2026-08 cutover. The rule outlived it: **if a similar orchestrator gets added anywhere** (a stats-page preview loop, a hub preview loop, a premium-teaser grid), the same skip must be built in from the start, because the incident happened the one time it wasn't.
- When adding a new preview/locked feature, the code review checklist is: "what does this look like for a free-tier user with a maxed-out library?" If the data layer runs at all in that scenario, the design is wrong.

---

## Quality Workflow: Project-Specific Extensions

The global CLAUDE.md defines the three-phase workflow (Plan, Build, Polish). Below are PlatPursuit-specific additions to each phase.

### Phase 1 Additions: Reuse Targets

Before exiting plan mode, specifically search:
- `static/js/utils.js` for utilities (API, ToastManager, HTMLUtils, debounce, InfiniteScroller, ZoomAwareObserver)
- Existing JS files for similar UI patterns (modals, tabs, infinite scroll, form handling)
- Existing templates for component patterns that can be reused or extended
- Existing Django views/services for logic that can be shared rather than duplicated

**When the work touches a page, also audit its backend before designing the frontend.** Read the view, queryset and services and look for three things:

- **Performance issues**: N+1 queries, expensive subqueries, missing annotations, unnecessary prefetches
- **Missing data opportunities**: user-specific context (played status, completion %) and personalized data the new design could surface. This is the one prompt that asks what the page could *gain*, not just what can be reused
- **Cleanup candidates**: duplicate logic, organic growth needing refactoring, context data the new design no longer needs

**Only change the backend where there is a clear win. Don't touch views that are already clean and performant.** This restraint is the counterweight to the from-scratch rule in [rebuild-playbook.md](docs/design/rebuild/rebuild-playbook.md): rebuilding a page's *visuals* from scratch is the default, rewriting its working *view* is not.

### Phase 2 Additions: Security Focus

In addition to the standard inline audit, check for Django-specific security pitfalls (CSRF, SQL injection, XSS in templates, unsafe querystring handling).

### Phase 3 Additions: Style Audit Criteria

The final audit should review every new/modified template and JS file against:

1. **Platinum Pursuit Standard**: Does it feel professional, sleek, and modern while retaining the indie charm? Or does it feel generic/sterile?
2. **Google/Apple polish lens**: For each interactive moment, ask "what would a top-tier Google/Apple product do here?" — real physics (spring settle, not a flat ease), anticipation + follow-through, exits choreographed as carefully as entrances, and deliberate restraint (not motion everywhere). This lens is what got the Career page to its bar; see [career-reference-standard.md](docs/design/rebuild/career-reference-standard.md).
3. **Design cohesion (Career standard)**: Would this page hold up next to the Career page? Uses the correct `--pp-*`/`--disc-*` tokens and the visual-identity primitives, not one-offs?
4. **Responsive design compliance**: Three-layout mobile-first system, base styles correct at 375px, proper `md:`/`lg:` progression. Do the real mobile fit pass (compact airiness, restore at `md:`, omit expendable blocks rather than scroll)
5. **Component pattern compliance**: Page header cards, filter toolbars, browse cards, pagination, empty states all follow the design system patterns
6. **Interactive polish**: Hover glow (not scale), transitions, focus indicators, loading states
7. **Performance discipline**: Per-user querysets DB-aggregate (whale-safe); no `filter` transitions on page-sized elements; isolate animations over a `backdrop-filter`. See [motion-patterns](docs/reference/motion-patterns.md) Gotchas
8. **Image styling**: `object-cover` for game/trophy icons, `object-contain` for badges, no `object-fill`
9. **Text handling**: `pr-1` on italic + line-clamped text, proper truncation
10. **Tailwind consistency**: Using project-standard classes rather than one-off values

---

## Testing: Targeted Locally, Full Suite in CI

**Never run the full test suite locally while building, including before opening a PR.** The GitHub Actions CI gate runs the whole suite on every push and blocks the merge while it is red. That is what satisfies the global "full suite must pass before a PR/merge" rule. Locally, run the test files covering what changed (widened with `grep -rl` for shared infrastructure) plus `python manage.py check`. If CI goes red, fix it by running the failing files locally. Details: [docs/guides/testing.md](docs/guides/testing.md).

---

## Git Commit Scopes

Scopes for this project: `models`, `views`, `templates`, `static`, `sync`, `badges`, `payments`, `notifications`, `admin`, `api`, `commands`

---

## Documentation Structure

All system documentation lives in `docs/`. See [docs/README.md](docs/README.md) for the full index.

**What counts as a doc-worthy change:**
- New models, services, views, or management commands
- New API endpoints or changed endpoint behavior
- New Redis keys or cache patterns
- New JS utilities or significant changes to existing ones
- New template patterns, context processors, or templatetags
- Changes to the sync pipeline, badge evaluation, or payment flows
- New cron jobs or changes to scheduling

**Doc categories:**
- `docs/architecture/` : Cross-cutting engine systems (sync, badges, payments, notifications, data model)
- `docs/features/` : Self-contained feature docs (checklists, challenges, dashboard, etc.)
- `docs/guides/` : How-to and operational docs (setup, commands, cron, email)
- `docs/reference/` : Quick-lookup tables (API endpoints, JS utils, Redis keys, settings)
- `docs/design/` : Long-form vision docs for unimplemented systems

New docs should use [docs/TEMPLATE.md](docs/TEMPLATE.md) as a starting point.
