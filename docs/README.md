# PlatPursuit Documentation

Central documentation hub for the PlatPursuit platform. All system documentation lives here, organized by audience and purpose.

**When to update docs**: Any time a system is created, modified, or extended, the corresponding doc must be updated in the same PR. See [CLAUDE.md](../CLAUDE.md) for the full documentation maintenance mandate.

**Creating new docs**: Copy [TEMPLATE.md](TEMPLATE.md) and fill in the sections that apply. Not every section is required, but **Gotchas and Pitfalls** is always mandatory.

---

## Architecture

Cross-cutting engine systems. Read these to understand how the core platform works.

| Doc | Description |
|-----|-------------|
| [Token Keeper & Sync Pipeline](architecture/token-keeper.md) | PSN sync engine, job queues, workers, rate limiting, PSN API |
| [Badge System](architecture/badge-system.md) | Series x platform edition, the evaluation engine, XP, stages |
| [Leaderboard System](architecture/leaderboard-system.md) | The Postgres standing tables every board reads; rank-equals-position |
| [Notification System](architecture/notification-system.md) | HIDDEN pending rebuild: 8 services, signals, deferred queue, Discord webhooks, share images |
| [Payment & Webhooks](architecture/payment-webhooks.md) | Stripe + PayPal, subscriptions, donations, webhook routing |
| [Concept Model](architecture/concept-model.md) | Concept sync, absorb(), default concepts, concept lock |
| [Trophy-List Regions](architecture/trophy-list-regions.md) | Region chips and `is_regional`: how they are set, known problems, the regional unit, `audit_regions` |
| [Data Model](architecture/data-model.md) | Core model relationships and entity overview |
| [Event System (Deferred)](architecture/event-system-deferred.md) | DEFERRED. Polymorphic Event model and Pursuit Feed design, rolled back before reaching production. Preserved for future revival. |
| [Gamification](architecture/gamification.md) | The two sealed XP economies: badge XP and Contract/job XP |
| [IA and Sub-Nav](architecture/ia-and-subnav.md) | Hub-of-hubs IA, sub-navigation infrastructure, URL prefix matching, hub configuration |

## Design

Strategic-identity docs and long-form vision documents for systems not yet fully implemented. The product-identity and visual-identity docs are the test that every product/visual decision should pass.

| Doc | Description |
|-----|-------------|
| [Product Identity](design/product-identity.md) | Strategic identity, 2-minute pitch, IA, hub model, naming, supporting pillars. The strategic frame every other doc serves. |
| [Rebuild Playbook & Record](design/rebuild/rebuild-playbook.md) | **Start here for any page.** The site-wide rebuild is COMPLETE (2026-09); this is the per-page record (read the table, never a count above it) and it carries the shared decisions every rebuilt page inherits: stacked structure, header card, segmented tabs, the depth-pass surface ladder, toolbars, premium motion, HTMX swaps, modals. Indexes the authoritative docs. |
| [Career: Reference Standard](design/rebuild/career-reference-standard.md) | **The finished-quality bar for the site.** Every page is measured against Career's polish + coherence: design tokens, mobile-first fit, premium motion, performance, interaction, URL/state — plus the "what would Google/Apple do here?" polishing lens. |
| [Leaderboards: Section Rebuild](design/rebuild/leaderboards-rebuild.md) | **SECTION CLOSED (2026-08-19), and PARTLY REVERSED.** What shipped: boards live ON their entity, and all four surfaces converged onto one shared board. What did NOT: the hub was to become a discovery layer of thin directories (Global / Game / Badge / Job) -- those three directories were built and then REMOVED, so `/leaderboards/` is one destination with no rail. Country is a FILTER not a board; badge XP is renamed Badge Points to separate it from Career XP; `/jobs/` + job detail land in Browse. Includes the backend audit's findings and the Lane B cutover sequencing. |
| [Games and Trophy Lists IA](design/games-and-trophy-lists-ia.md) | **Vocabulary + IA decision (2026-08).** Game = the IGDB-anchored Concept; Trophy List = one platform list (the `Game` model, NOT renamed). Four canonical pages, the Game-detail wrapper pattern (URL-addressable list switcher among concept tabs), the shared trophy-grid partial rendered on both detail pages, the `display_list_name` helper chain over PSNTitleObservation, and the neutral-URL naming insurance for Xbox/Steam. Every rebuilt game surface inherits this. |
| [Fresh-Eyes Design Reviews](design/reviews/README.md) | **IN PROGRESS (2026-10).** Frontend reviews done from a visitor's point of view instead of from the style guide, one user journey (slice) at a time. Holds the method (prod for cron-cached sections, real device emulation, preview doors, no minted sessions), the slice list, and one findings record per slice whose status rows fix branches update. Recurring lessons get promoted into design-system.md or a test, never a separate "don'ts" doc. First record: [First Visit](design/reviews/first-visit.md). |
| [Page Principles](design/page-principles.md) | Seven rules for what a page shows and in what order: the signed-in hunter first, one job per page, show what is there (never what is missing), depth on demand (extras stay, behind the job), numbers count what they say, defaults are visible, adding means replacing. Plus the checklist every page change and review runs. |
| [Visual Identity](design/visual-identity.md) | Visual constitution: brief, six adjectives, four signature primitives (Frame, Pursuer Card, Horizon, Tally), Surfaces category (Binder first, more to come), anti-references. The test every visual decision must pass. |
| [Orphaned primitives](design/pursuer-card-orphaned.md) | **OPEN QUESTION (2026-10).** Two of the four signature primitives render nowhere in production. The **Frame**'s production partial is rendered by **nothing** — not even its own design preview, which is a self-contained prototype (superseded by the Badge Medallion, live in 19 templates; `static/js/frame.js` is loaded by nothing at all) and it still hosts the canonical Earn Moment reference. The Pursuer Card is a complete, audited component that renders nowhere in production — mounted as the home hero `d739bf2b` (2026-06-29), dropped by `4a730fd9` (2026-08-13, "make / the lobby"), never re-homed. Records the inert inventory (service, two partials, two stylesheets, two JS files, an API endpoint, a staff preview, a green test file), the rework it already cost by misleading a reuse check on the Hall of Fame plaque, the dormant five-full-bars defect it still carries, and three options with a recommendation. |
| [Visual Identity References](design/visual-identity-references.md) | Curated real-world references for each primitive (trading-card chrome, identity-card design, progress UIs, number-as-reward) plus PSN-era and explorer's-office moods. Working doc for sketching/mood-boarding. |
| [Binder Surface](design/binder-surface.md) | **SUPERSEDED** by the [Badge Medallion Case](reference/badge-medallion.md) on `/collection/` (2026-07). The `/design/binder/` lab itself was removed in the 2026-08 design-lab strip; the doc records the six views, 3D page-flip, and technical learnings. |
| [Gamification Plan](design/gamification-plan.md) | Layered Phase 1 to 4+ rollout for the Pursuer + Job system. Phase 1 ships the core loop; later phases earn their place through engagement data. |
| [Dashboard Module Catalog](design/dashboard-module-catalog.md) | 28-module roadmap with priority tiers, data sources, and implementation status |
| [Data Intelligence](design/data-intelligence.md) | The flagship premium *value* arc: one per-profile insight engine, three interfaces (insight engine → My Stats drill-down → conversational companion). Whale-safe via materialized pre-compute. |
| [Premium = Membership](design/rebuild/premium-proposal.md) | Premium direction: support-led membership (not a paywall), four buckets, v1 = positioning/storefront/flair, value flagships on a published roadmap. |
| [Platinum Journey](design/platinum-journey.md) | Premium "patient companion": **Phase C of the Data Intelligence arc** — the insight engine spoken rather than charted; knows the user, helps plan their next pursuits |
| [Stats Page](design/stats-page.md) | The `/stats/` stats screen (100+ stats). **HIDDEN since 2026-08 and out of scope for the site-wide rebuild** -- `/stats/` 302s to Home, the legacy `/my-stats/` 301s into that; returns later as its own tool. |
| [The Frontier: Game Layer](design/frontier/README.md) | **BRAINSTORM CAPTURE (2026-09).** A browser menu/idle/builder game layered on the Pursuer. **Trophies buy WIDTH, the base buys DEPTH, gear buys VIABILITY**, so a Pursuer-0 account can reach endgame and hunting decides what KIND of content opens. Seven docs: vision, systems, the base + Shift system, content model, gear, the decision log (63 decisions, 21 rejected paths), and open questions. Nothing built. |
| [Pursuer Avatar](design/pursuer-avatar/README.md) | **DESIGN CAPTURE (2026-10-17).** A code-drawn chibi robot explorer that becomes each hunter's identity on the site and their Frontier character (Frontier D63). Records the owner's decisions (the expressive-eyes head is the anchor, full body, all art authored in code, the ranger costume is the quality bar), what is only proposed (opt-in, identity parts never lock, rule-based unlocks, earned never rolled), the Astro Bot love-letter guardrails, and the open questions (first mount point, server rendering, storage). Mockups, the drawing code and the screenshot loop live in `mockups/`. Nothing built. |

## Features

Self-contained feature documentation. Read the relevant doc when working on that feature.

| Doc | Description |
|-----|-------------|
| [Marks & Roles](features/marks-and-roles.md) | Site-wide name marks (staff/mod/supporter), precedence, the display_mark denorm, the role split |
| [Support Roadmap](features/support-roadmap.md) | The public roadmap: certainty tiers, content constants, no-dates rules, the storefront band |
| [Anniversary Hub](features/anniversary.md) | The commemorative hub at `/anniversary/2027/`: its Journey and Trophy List views, clock-driven chapter releases, content entry in the admin, artwork preparation, the team preview, activation and rollback |
| [Anniversary Guestbook](features/anniversary-guestbook.md) | One short, founder-screened answer per member under each released chapter: the time capsule rules, consent, withdrawal, closing, the two switches, rollback and restoring a backup |
| [Badge Art Reveal](features/badge-art-reveal.md) | Community platinum-driven badge-artwork reveal event: site-wide progress banner + event page (carousel + grid), art auto-released as the community earns badge platinums |
| [Challenge Systems](features/challenge-systems.md) | **Rebuilt from scratch, live and open to everyone (beta ended 2026-10).** Three types: A-Z and Job Coverage atomised on `Contract`, plus the Plat Calendar atomised on a DATE. The catch-up rules (scarcity hatch + first-run history import), detection, the Calendar's one lens (shovelware-free platinums) and completion model, the Challenge Optimizer (plan both boards at once), and what is not built yet |
| [Comment System (Legacy)](features/comment-system.md) | Read-only legacy: surviving moderation/vote endpoints, why no new comments are accepted |
| [Game Lists](features/game-lists.md) | **Rebuilt 2026-09, staff-gated.** Hunter-curated lists of games: three surfaces, a service that owns every write, entries keyed on `Concept`, follow/like, and the un-hide checklist |
| [Curated Trophy Groups](features/curated-trophy-groups.md) | Staff splitting a list's base group into DLC groups PSN files as base game (early PS3): the `pp001` ids, the sync lock, the standings rebuild, what ignores curated groups |
| [Community Flags](features/community-flags.md) | User-submitted game data quality flags (delisted, shovelware, VR, buggy trophies) |
| [Community Hub](features/community-hub.md) | Retired 2026-08: what the hub was and where each piece went |
| [Community Trophy Tracker](features/community-trophy-tracker.md) | Daily Discord post summarizing prev-day community trophy stats from Discord-linked profiles, with all-time records and a weighted PP Score |
| [Company System](features/company-system.md) | Developer / publisher browse + detail pages, IGDB-grouped games, user progress summary |
| [Dashboard](features/dashboard.md) | Deleted 2026-08: what it was, why it went, what survived |
| [Easter Eggs](features/easter-eggs.md) | Hidden finds + the server-side roll API (the title award retired with the legacy milestone engine) |
| [Engine System](features/engine-system.md) | Game engine browse + detail pages (shared `tag_detail.html` with Genre/Theme), game-detail engine link-out |
| [Franchise System](features/franchise-system.md) | Franchise / collection browse + detail pages, main vs. tie-in partitioning, user progress summary |
| [Fundraiser](features/fundraiser.md) | Campaign system, donations, badge claims |
| [Game Family](features/game-family.md) | Cross-generation game matching and unification |
| [Game Leaderboards](features/game-leaderboards.md) | Per-game Ranks tab: completion ranking with first-to-finish tie-break, keyset pagination, jump-to-my-rank; why it is DB-only and lazy-loaded |
| [Game Ratings Tab](features/game-ratings.md) | Per-game Ratings tab: aggregate conditions card, per-quality tiles, Your take, quick-take blurbs + moderation/guidelines; the deferred "blurbs at scale" cluster |
| [Home Page Router](features/home-page.md) | Smart `/` router: anonymous, no-PSN, syncing, and synced shells |
| [Celebration Moments](features/moments.md) | Badge, platinum, milestone and first-sync welcome moments: recorded at the earn, played once on My Pursuit pages (badges auto-play, platinums wait behind the strip's pill) |
| [Onboarding](features/onboarding.md) | The syncing hero, the enter moment, and the Career first-visit explainer |
| [Monthly Recap](features/monthly-recap.md) | Recap generation, slides, email, share cards |
| [Admin Hub](features/admin-hub.md) | Admin tools at `/staff/`: the landing, per-person history, restrictions, the decision log with reversal, and the `AdminAction` audit log |
| [Moderation Center](features/moderation-center.md) | Moderator tools at `/mod/`: the quick-take and game-flag queues, the `ModerationAction` audit log, the gate, and the avatar-menu entry |
| [My Pursuit Hub](features/my-pursuit-hub.md) | Personal-progression hub at `/my-pursuit/`: badges, milestones, titles (forward-compatible with gamification) |
| [Navigation & Site Organization](features/navigation.md) | Navbar, footer, sub-nav, cross-links, profile tabs |
| [Profile Cards](features/profile-cards.md) | Shareable profile cards, forum signatures, badge showcase |
| [Profile Showcases](features/profile-showcases.md) | Steam-style customization: pick showcase types to feature on your profile |
| [Review Hub](features/review-hub.md) | Reviews, ratings, concept trophy groups (formerly "Community Hub") |
| [Roadmap System](features/roadmap-system.md) | Staff-authored platinum guides on game detail (replaces the legacy checklist system) |
| [Roadmap Roles, Locks & Revisions](features/roadmap-roles-and-revisions.md) | Role-based authoring (writer/editor/publisher), guide-level edit lock, branch-and-merge save flow, permanent revision history |
| [Share Images](features/share-images.md) | Playwright renderer, caching, card types |
| [Subscription Lifecycle](features/subscription-lifecycle.md) | Activation, cancellation, renewal, admin dashboard |
| [What's New](features/whats-new.md) | The lobby announcement modal + the public `/whats-new/` archive: code-defined entries, the per-entry seen marker, precedence against the 1.0 greeting |

## Guides

How-to and operational documentation.

| Doc | Description |
|-----|-------------|
| [Local Setup](guides/local-setup.md) | Docker, environment variables, development workflow |
| [Management Commands](guides/management-commands.md) | All 55+ commands across 4 apps |
| [Cron Jobs](guides/cron-jobs.md) | Scheduled tasks: what runs when, dependencies |
| [Supporter Ladder SKUs](guides/support-skus.md) | Bootstrapping the 12 Stripe/PayPal SKUs, the paste step, and the live-mode gate |
| [Email Setup](guides/email-setup.md) | SendGrid configuration, Cloudflare email routing |
| [Mobile App](guides/mobile-app.md) | Why the mobile API was removed, and what to know when rebuilding it |
| [Social Media Strategy](guides/social-media-strategy.md) | Platform strategy, content pillars, calendar, growth tactics |
| [Security](guides/security.md) | Security headers, CSP, rate limiting, CORS, log privacy (email redaction), dependency advisory triage |
| [Monitoring](guides/monitoring.md) | `/healthz/` (liveness) and `/readyz/` (readiness): what each proves, Render and uptime monitor setup, rollback |
| [Staging / Beta](guides/staging.md) | Team-only (staff + mods) `beta.platpursuit.com`: Render + DNS + env setup, the `BETA` gate |

## Reference

Quick-lookup tables for mid-task reference.

| Doc | Description |
|-----|-------------|
| [API Endpoints](reference/api-endpoints.md) | All routes, authentication, request/response shapes |
| [Design System](reference/design-system.md) | Site-wide styling tokens, responsive patterns, grid rules, color/contrast reference |
| [Premium Motion Patterns](reference/motion-patterns.md) | How premium motion reads premium: principles (traveling light, restraint) + CSS recipes/gotchas (fade-don't-pop, glow-above-image, no-FOUC reveals, clip breathing room, count-ups) |
| [Frame Component](reference/frame-component.md) | Badge chrome primitive: partial, CSS, JS controller, Earn Moment, sizes / states / tiers, reduced-motion |
| [Badge Medallion + Case](reference/badge-medallion.md) | The shipped `/collection/` presentation: badge as a precious medallion OBJECT (4 states, segmented ring), the series-grouped Case, and the fetch-on-tap detail. Supersedes the Frame + binder on the collection. |
| [JS Utilities](reference/js-utilities.md) | utils.js shared library (API, ToastManager, InfiniteScroller, etc.) |
| [Template Architecture](reference/template-architecture.md) | base.html, zoom wrapper, templatetags, context processors, mixins, themes |
| [Settings Overview](reference/settings-overview.md) | Key Django settings, environment variables, constants files |
| [Rarity](reference/rarity.md) | The one rarity model: grading, the ratchet, and the shared tint+material component |
| [Redis Keys](reference/redis-keys.md) | Complete key map for raw Redis and Django cache |
| [Shovelware Detection](reference/shovelware-detection.md) | Detection algorithm, thresholds, management commands |
| [Homepage Services](reference/homepage-services.md) | Featured content, What's New, community stats |
| [SEO & Meta Tags](reference/seo-meta-tags.md) | Meta tags, JSON-LD structured data, sitemaps, robots directives |
| [Stats Page Inventory](reference/stats-page-inventory.md) | Quick reference of every stat the hidden stats page displayed (12 sections, 120+ stats). Inventory of a parked surface, not a live one. |

## Mini-Games

Game design documents for The Arcade system.

| Doc | Description |
|-----|-------------|
| [Development Guide](minigames/DEVELOPMENT_GUIDE.md) | Collaboration principles and working agreement |
| [Implementation Roadmap](minigames/implementation-roadmap.md) | Roadmap for all 25 planned mini-games |
| [Stellar Circuit](minigames/stellar-circuit.md) | Design doc for the Driver mini-game |
