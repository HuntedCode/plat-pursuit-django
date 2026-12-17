# Design System Reference

The canonical styling and design reference for PlatPursuit. The **Career page (`/career/`) is the reference implementation and the design baseline for the entire site**; the site-wide rebuild that brought every page to it completed in 2026-09, and new work is held to the same language.

(The dashboard was the original baseline. It was **deleted in 2026-08** -- `/dashboard/` 301s to `/` -- so wherever a doc still poses the old test, "would this look at home inside a dashboard module?" (for example [chrome-audit.md](../design/rebuild/chrome-audit.md), which quotes it as this doc's core test), read it as "would this look at home on Career?". The tokens and patterns the dashboard established are the ones documented here; the page itself is gone and cannot be opened as a reference.)

This doc covers **site-wide building blocks** (cards, grids, spacing, colors, component patterns). Page-level layout decisions (content width, sidebars, tab systems) are page-specific and not covered here.

## Working on a page

The rebuild's three-part process (backend audit, frontend rebuild, polish) is no longer maintained as a
process doc: its **backend-audit** half now lives in CLAUDE.md's Phase 1 additions (including the
restraint rule -- only change the backend where there is a clear win), and its **polish** half is
CLAUDE.md's Phase 3 audit checklist. What belongs here is the design half, which applies to any page:

- **Build from the tokens and patterns in this doc**, not from whatever the page next to it happens to do.
- **The bar is Career.** Would this component look at home on `/career/`? If no, it is not done. See
  [career-reference-standard.md](../design/rebuild/career-reference-standard.md) for the dimensions that
  define "done" and the "what would Google/Apple do here?" lens.
- **Every piece of data gets a clear visual hierarchy**: labels, grouping, contrast.
- **Flavor text, personality and contextual messaging are part of the Platinum Pursuit Standard**, not
  decoration to be trimmed.
- **Mobile-first**: design for 375px, then expand at `md:` and `lg:`. Three layouts, every page.
- **Reworking an existing page is not a re-style.** Read its row in the playbook first: its rebuild
  settled decisions that should not be re-litigated, and the from-scratch rule there explains why "the
  old page did it this way" is not a reason.

---

## Responsive Philosophy

We build **three layouts** per page: mobile, tablet, and desktop. Tailwind classes use mobile-first breakpoints.

| Breakpoint | Width | Prefix | Role |
|------------|-------|--------|------|
| Base (no prefix) | 0-767px | none | Mobile: the smallest designed layout |
| `md:` | 768px+ | `md:` | Tablet: more breathing room, multi-column where appropriate |
| `lg:` | 1024px+ | `lg:` | Desktop: primary design target, full experience |
| `xl:`, `2xl:` | 1280px+, 1536px+ | `xl:`, `2xl:` | Large desktop refinements (optional) |

**Key rules:**
- Base styles must look correct at **375px** (iPhone SE), the narrowest target
- `md:` values should match what previously was the "tablet baseline"
- `lg:` values are the desktop experience
- `sm:` (640px) is available but rarely needed; most layouts jump from mobile to `md:`

**Phone-only refinements (`@media (max-width: 640px)`):** Component CSS (`static/css/components/*.css`)
occasionally needs a tweak that should apply on phones **but not** tablets/desktop, where the mobile-first
`min-width` ladder can't express it (a `min-width` rule adds complexity going up; this removes it going
down). For those, a hand-written `@media (max-width: 640px)` block is the sanctioned escape hatch. It is
desktop-first by nature (overrides the base rule below the phone cutoff), so keep it to genuinely
phone-scoped polish: swipe-to-close modal chrome, the mobile peek scroll cap, collapsing toolbars, and the
badge-detail stage ladder (slimmer gutter/node + stacked meta). Prefer the mobile-first `md:`/`lg:` ladder
for layout; reach for `max-width: 640px` only for these phone-only overrides.

### Legacy Migration Pattern (historical -- no subjects remain)

ZoomScaler is gone and no page is transform-scaled any more, so this conversion has nothing left to
convert. Kept because the spacing shift is the clearest illustration of the base-is-mobile rule, and
because it explains why older `p-5 lg:p-7` pairs appear in git history. When a page is scaled
tablet-first, the fix is:

```
Before: p-5 lg:p-7          (base = tablet, lg = desktop)
After:  p-3 md:p-5 lg:p-7   (base = mobile, md = tablet, lg = desktop)
```

The current base value moves to `md:`, a tighter mobile value becomes the new base, and `lg:` stays unchanged.

---

## Card Anatomy

Every content module uses this card structure:

```html
<div class="card bg-base-200/90 border-2 border-base-300 shadow-lg shadow-neutral">
    <div class="card-body p-3 md:p-5 lg:p-7">
        <!-- Header -->
        <div class="flex items-center justify-between mb-3">
            <h2 class="card-title text-base lg:text-lg font-bold flex items-center gap-2">
                <!-- Icon + Title -->
            </h2>
            <!-- Optional: action link, badge, or count -->
        </div>

        <!-- Content -->
        ...
    </div>
</div>
```

### Card Tokens

| Element | Classes | Notes |
|---------|---------|-------|
| Card container | `card bg-base-200/90 border-2 border-base-300 shadow-lg shadow-neutral` | 90% opacity for definition against page background |
| Card body padding | `p-3 md:p-5 lg:p-7` | Tighter on mobile, generous on desktop |
| Card title | `card-title text-base lg:text-lg font-bold` | No size change at `md:` |
| Title icon | `w-5 h-5` with theme color (e.g., `text-primary`) | Consistent 20px across all sizes |

### Card Variants

**Page structure = STACKED chrome + FREE content (site-wide rule, 2026-07).** The chrome is carded -- an accented page-header card, then optional stat/education/toolbar cards, each `mb-3`/`mb-4` apart. The main content (grids, lists, tab panels) is NOT wrapped in an outer card; it flows free below the chrome, like the Collection (header card -> free Gallery wall). Never one bordered box swallowing the header + sections, and never an outer card around the content grid -- both trap long / paginated (infinite-scroll) pages in an ever-growing border. Item-level cards *inside* the content (game/badge cards, tiles, the empty state) are fine; it's the outer content wrapper that must not be a card.

**Content module cards** (dashboard modules, detail page sections): Full card tokens with `p-3 md:p-5 lg:p-7` padding.

**Compact utility cards** (toolbars, filter bars, page headers): Tighter padding `p-3 md:p-4`. These are control surfaces, not content display, so they should not feel bloated.

**Page header cards**: Add a left accent border for visual identity: `border-l-4 border-l-primary`. Include an icon, title, contextual subtitle, and any page-level controls.

**Browse/item cards** (game cards, badge cards in grids): Minimal padding `p-1 md:p-1.5`. Shadow starts at `shadow-md`, with colored glow on hover: `hover:shadow-lg hover:shadow-{color}/30 hover:border-{color}`.

**Cards over game artwork backgrounds** (game detail, badge detail, any page where game art shows behind cards): Use `bg-base-200/80` for outer cards and `bg-base-300/35` for inner stat cells (`hover:bg-base-300/50`). The artwork varies dramatically between games (bright vs dark, busy vs simple), so these opacities balance readability against letting the art show through. Do NOT use the standard `/90` or `/70` tokens on these pages as they are either too opaque (hiding the art) or too transparent (poor contrast on bright artwork).

---

## Inner Elements

### Section Headers

Dashboard-style labels for groups within a card:

```html
<h4 class="text-xs font-semibold text-base-content/60 uppercase tracking-wider mb-2 flex items-center gap-1.5">
    <svg class="w-3.5 h-3.5">...</svg>
    Section Label
</h4>
```

### Stat Cells (number + label)

Used for trophy counts, stats grids, tier breakdowns. Uses the **theme-safe contrast** pattern so cells remain visible on both light and dark themes.

```html
<div class="bg-white/[0.03] border border-base-content/5 rounded-lg p-1.5 md:p-3 text-center">
    <div class="text-lg md:text-xl lg:text-2xl font-black text-primary">42</div>
    <div class="text-xs text-base-content/50 font-medium">Label</div>
</div>
```

For smaller stat cells (summary rows):

```html
<div class="flex flex-col items-center gap-0.5 p-1 md:p-2 rounded-lg bg-white/[0.03] border border-base-content/5">
    <span class="font-bold text-sm lg:text-base">99</span>
    <span class="text-xs text-base-content/50">Label</span>
</div>
```

### Inner Panels (grouped stats, analytics sections)

Used in premium analytics modules where multiple stat groups sit side by side.

```html
<div class="bg-white/[0.03] border border-base-content/5 rounded-lg p-2 md:p-3 lg:p-4">
    <!-- Panel content -->
</div>
```

### Recessed Case (a surface artwork sits *in*)

The complement to Inner Panels. Inner Panels lighten to come *up* off the card; a case darkens to go
*down* into it. Reach for it when a container holds **artwork or media in a grid** rather than text, where
the point is to make the content pop off a plane instead of grouping some stats.

```css
border-radius: 11px;
border: 1px solid var(--pp-border);
background: var(--pp-bg-1);               /* ONE STEP BELOW ITS HOST -- see the gotcha */
box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.45);
```

**The background token is relative to what the case sits on, not fixed.** The two instances differ for
that reason, and copying either blindly is the mistake:

| Instance | Background | Why that one |
|---|---|---|
| Challenge run frame (`challenges.css`, `.pp-chero__frame`) | `--pp-bg-1`, untinted | Sits on a `--pp-bg-2` card. One step down separates; two reads as a hole. |
| Game Lists arranging surface (`gamelists.css`) | `--pp-bg-0` + 5% `--pp-primary` | A transient *mode*, not a permanent container — it wants maximum separation, and the accent tint is what says "you are in a mode" rather than "this is a case". |

Pair it with content that visibly lifts. The Game Lists comment is right that the darker plane and the
raised cards are **one signal**; a case under flat content just looks like a hole.

**Gotchas and Pitfalls**

| Trap | Why |
|---|---|
| Copying a token instead of the step | On a `--pp-bg-2` card, `--pp-bg-0` is rgb(5,8,12) against rgb(43,49,56) and reads as a hole punched through it; `--pp-bg-1` (rgb(24,29,35)) separates cleanly. On the page substrate the same two tokens trade places. Pick by the host surface. |
| A border with no surface change | Only half the fix. The container still shares the card's colour, so it still blends — the surface is the separation, the border is just the edge. |
| Nesting cases inside cases | A case inside a case inside a card is the frame-in-a-frame the challenge board shipped and had removed. One case beside one plate, not five nested. |
| **Putting it on the wrong element** | The case belongs on whichever element owns the radius and the clip, not on its child. The challenge board got the surface and border first; since it is the frame's only child and the frame has no padding, `border-box` made the two boxes coincident, so the child's opaque background painted over the frame's surface **and all three of its inset shadows** (an inset shadow paints under children). It looked right and silently buried a tuned effect. Give the container the paint and leave the child as layout. |
| Forgetting the text on it | Any label sitting directly on the case moved surfaces. Re-measure: darker helps light text, but "it was fine before" is not an argument. See the contrast note under Color and Contrast Tokens. |

### List Item Rows (icon + text + metadata)

Used for game lists, badge lists, activity feeds, leaderboard entries.

```html
<div class="flex items-center gap-2 md:gap-3 p-2 rounded-lg bg-white/[0.03] border border-base-content/5 hover:bg-white/[0.06] transition-colors">
    <!-- Icon (shrink-0) -->
    <div class="flex-1 min-w-0">
        <!-- Text content with line-clamp-1 pr-1 -->
    </div>
    <!-- Trailing metadata (shrink-0) -->
</div>
```

---

## DaisyUI: What Stays, What Is Retired

DaisyUI is the site's foundation, not something being removed: its card shell and theme colours sit
under almost every page. What the rebuild replaces is its **components**, one family at a time, with
house primitives drawn in the `--pp-*` tokens. Decided 2026-10 (SW-01 in
[docs/design/reviews/README.md](../design/reviews/README.md)).

| Status | DaisyUI | Use instead | Notes |
|---|---|---|---|
| **Foundation** | `card`, `card-body` | (keep) | The card recipe below. Career, the reference page, is built on it |
| **Foundation** | theme colours (`bg-base-*`, `text-success`, ...) | (keep) | Since 2026-10 the theme's semantic colours READ the `--pp-*` tokens, so `text-success` and `var(--pp-success)` are the same colour. Change a status colour in `input.css`'s `:root` block, never in the DaisyUI theme |
| **Foundation** | `loading` (spinner), `table` and `stat` on staff pages | (keep) | No house version, and none needed yet |
| **Retired** | `btn` and every `btn-*` modifier | `pp-cta` family (see Buttons) | Guarded: `tests/engine/test_retired_daisyui.py` |
| **Retired** | `badge` and `badge-*` | `.bd-chip` + a tone modifier | Guarded |
| **Retired** | `tabs`, `tab` | `.pp-switch` (Tab Group, below) | Guarded |
| **Retired** | `alert`, `toast` | `.pp-notice` (+ tone), `ToastManager` for toasts, `partials/_messages.html` for Django messages (see Notices and Toasts) | Guarded since 2026-10 |
| **Retired** | `input`, `select`, `textarea`, `checkbox`, `progress` | `partials/forms/_field.html` (`.pp-field` + `.pp-input`), `.pp-check`, `.pp-progress` (see Form Fields) | Guarded since 2026-10 (onboarding rebuild) |
| **Pending** | `toggle`, `radio`, `range` | no house version yet | Build it when a page needs one (YAGNI). Filter chips already have a house version (Toggle-Button Checkboxes, below) |
| **Pending** | `modal`, `dropdown`, `tooltip`, `collapse`, `divider` | no decision yet | Prefer `PlatPursuit.DetailModal` (`.pp-detail-modal`) for new modals |

**Retired means:** new code may not use it, and the guard test fails if a file gains a use. Existing
uses sit on an allowlist that may only shrink, so a page converts when it is next worked on rather
than in one sweep. Converting a file means lowering (or deleting) its allowlist entry in the same
commit.

## Component Patterns

### Buttons (`pp-cta`, the house button)

One primitive with modifiers, defined in `static/css/components/cta.css`. The recipe is a tinted wash
and a 45% border in the accent, a glow on hover, and never a solid fill. Set the accent with `--cta-c`
(default `--pp-primary`).

| Job | House | Was (DaisyUI, retired) |
|---|---|---|
| Main action | `pp-cta` | `btn btn-primary` |
| Secondary, outlined | `pp-cta pp-cta--ghost` | `btn btn-outline` |
| Quiet (close, "Start over", copy) | `pp-cta pp-cta--bare` | `btn btn-ghost` |
| Destructive | `pp-cta pp-cta--danger` | `btn btn-error` |
| Another tone | `pp-cta` + `[--cta-c:var(--pp-success)]` (or `style="--cta-c: var(--pp-success)"`) | `btn btn-success` / `info` / `warning` / `secondary` |
| Smaller | `pp-cta--sm` (28px) / `pp-cta--xs` (22px) | `btn-sm` / `btn-xs` |
| Icon only | `pp-cta--icon` (square), `+ pp-cta--round` (circle). Needs an `aria-label` | `btn-square` / `btn-circle` |
| Full width | `w-full` | `btn-block` / `btn-wide` |
| Inert | `disabled`, or `aria-disabled="true"` to keep hover and focus | `btn-disabled` |
| Stars on a big yes | `pp-cta--rise` | (none) |

```html
<button class="pp-cta">Verify now</button>
<button class="pp-cta pp-cta--sm pp-cta--bare">Cancel</button>
<button class="pp-cta pp-cta--icon pp-cta--sm pp-cta--bare" aria-label="Copy code"><svg>...</svg></button>
```

- The default is about 36px tall; `--sm` and `--xs` are a fixed height so a text and an icon button of
  the same size line up. They are for dense rows and toolbars: a page's main action stays the default.
- The size modifiers are not responsive. Pick one size per button; do not swap modifiers per breakpoint.
- Page-local families that predate `pp-cta` (`.gd-btn`, `.fnd-cta`, `.supm-*`, `.pc-btn`) migrate when
  their pages are next touched. Do not start a new one.

### Notices and Toasts (`pp-notice`, the house notice)

One recipe, in `static/css/components/notice.css`: a border in the tone, a light wash of the tone, the
tone on the icon, and the text left in `--pp-text`, so a notice never trades readability for colour.
It replaced DaisyUI `alert`, whose solid fills painted the whole block in the status colour.

```html
<div class="pp-notice pp-notice--warning" role="status">
    {% include 'partials/_notice_icon.html' with tone='warning' %}
    <div class="pp-notice__body">Your PSN Gaming History must be public.</div>
</div>
```

- Tones: `--info` (default), `--success`, `--warning`, `--error`, `--primary`; or set `--nc` for anything else.
- `role="alert"` for errors, `role="status"` for everything else.
- **Django messages** render through `partials/_messages.html` only (the breadcrumb includes it). Include
  it once per page.
- **Toasts** come from `PlatPursuit.ToastManager.show(message, tone)`, never hand-built: it adds the
  floating `.pp-toast` surface, the entrance and exit, and the screen-reader announcement, inside an open
  dialog too. The icons live twice, in `_notice_icon.html` and `ToastManager._ICONS`; change them together.

### Form Fields (`pp-field`, the house fields)

`static/css/components/field.css`, built with the onboarding rebuild (2026-10). The box is the landing
search's: a `--pp-bg-1` well with a hairline border that warms toward primary on focus, 44px tall, 16px
text (below 16px iOS zooms the page on focus).

| Piece | Use |
|---|---|
| `partials/forms/_field.html` | One bound Django field: label, `.pp-input`, optional hint, its errors. Params: `field`, `label`, `type`, `autocomplete`, `hint`, `maxlength`, `plain_entry` (a name, not prose), `strength` / `strength_email` (password meter) |
| `partials/forms/_form_errors.html` | A form's non-field errors as one error `.pp-notice` |
| `.pp-input` | `<input>`, `<select>` (drawn chevron) and `<textarea>` share it |
| `.pp-input-wrap` + `.pp-input-wrap__btn` | A control inside the box; the password reveal (`auth-forms.js`, `[data-password-toggle]`) |
| `.pp-check` | A `<label>` wrapping a checkbox and its words: one 44px target |
| `.pp-progress` | A native `<progress>`; tone with `--pc` (default primary) |

- **The error state is `aria-invalid="true"`**, which is what draws the red border, and the error text is
  tied to the control with `aria-describedby`. What a screen reader hears and what is drawn cannot
  disagree. One `.pp-field__error` line per error.
- **Never echo a password.** The partial echoes every other value, so a failed submit costs only the
  retype that has to happen.
- **No placeholder that looks like a value** (`cool.guy@platpursuit.com` read as filled in, FV-07). A
  label plus an empty box reads as empty.

### Auth Shell (`account/base_auth.html`)

Every sign in, sign up, reset, confirm and link PSN page extends it (`static/css/components/auth.css`):
eyebrow, display `h1`, dim lede, house fields, a full-width `pp-cta.auth-submit`, and an `.auth-alt`
line ("Already have an account? Sign in"). It drops the site footer and the phone tab bar (owner,
2026-10-21) through `base.html`'s `site_footer` and `mobile_tabbar` blocks, and keeps Privacy, Terms
and Contact under the card. `input.css` resets the bottom padding and toast offset for any page without
the tab bar (`body:not(:has(.mobile-tabbar))`).

The card itself lives in `account/base_card.html` (2026-10-26, AC-05 / AC-11): an account page a signed-in
hunter reaches from the site (Email addresses, the beta gate) extends it directly, gets the same card and
keeps the footer and the tab bar. `base_auth.html` is that card plus the focused chrome.

### Info Pages (`.pg`) and Long-Form Text (`.pp-doc`)

About, Contact, Privacy and Terms share one reading column (`static/css/components/pages.css`, 2026-10-27,
[Odds and ends review](../design/reviews/odds-and-ends.md)): an accented header card (`.pg__eyebrow`, display
`.pg__h1`, `.pg__lede` or `.pg__meta`), then section cards. Link lists are `.pg-rows` of `.pg-row` (icon tile,
name, one line, optional `.pg-row__value` that wraps instead of overflowing), one per row on a phone and two
across from `md`; set a row's accent with `--pg-c`. The community channels are one partial,
`partials/_social_rows.html` (About and Contact), and the Discord logo is `partials/icons/discord.html`.

Policy text is plain semantic HTML inside `.pp-doc`, which sizes and spaces `h2` / `h3` / lists / links itself.
Keep classes off the policy's own markup.

### Error Pages (`errors/base_error.html`)

Every error page wears the joke share card ("404: The Lost Page, Sought by <hunter>"),
`static/css/components/errors.css`. A page fills the card's blocks (tone, banner, title, four `.err-stat`
cells, pills, tag, lede, actions, random flavour lines). Two shells: the views in `core/error_views.py` pass
`err_shell='base.html'` so 404 / 403 / the expired-form page keep the site chrome; Django's own 400 and 500
renders pass nothing and fall to `errors/standalone.html`, which loads only the stylesheet (a 500 may be the
database). The 429 is standalone on purpose: a rate limit sheds load, so a refusal must not run the context
processors. On a phone the art tiles are left out so the lede and the way out stay on the first screen.

### Back to Top

`templates/partials/back_to_top.html` (`.pp-totop` on the house icon button, behaviour in
`wireBackToTop` in `static/js/main.js`). It is offered only while the reader scrolls back UP past about
600px and withdrawn while they scroll down, so it never sits over what they are reading or tapping, and
it is inert (unfocusable, hidden from screen readers, no pointer events) whenever it is hidden. A page with
its own sticky controls in that corner lifts it clear rather than hiding it (see `challenge-optimizer.css`).
Toasts share the corner at every width and paint over it, so while one is up the button steps aside
(`chrome.css`, keyed on `.pp-toasts > .pp-toast`) and returns once the toast leaves. A keyboard user
focused on it keeps it (`:not(:focus-visible)`), so a toast never drops their focus to `<body>`.

### Claim Banner

`templates/partials/components/_claim_banner.html`: contracts ready to claim, and what claiming them makes
the hunter ("Claim them to reach Level 103 · Hunter V", the jobs it raises most, the XP waiting). One
component on two hosts, Career's pending-rewards rail (`in_page=True`, so a click jumps to the board in
place) and the lobby's claim prompt, so the promise reads the same in both. The projection comes from
`contract_service.claim_projection` and is said only when it moves the level. The jobs list is dropped on
phones, where the narrow column stacks it; the job tiles say the same.

### Page Header Card

Every rebuilt page should have a header card that establishes context and houses page-level controls.

```html
<div class="card bg-base-200/90 border-2 border-base-300 border-l-4 border-l-primary shadow-lg shadow-neutral mb-3">
    <div class="card-body p-3 md:p-4 lg:p-5">
        <div class="flex items-center justify-between gap-3">
            <div class="min-w-0">
                <div class="flex items-center gap-2 flex-wrap">
                    <svg class="w-5 h-5 md:w-6 md:h-6 text-primary shrink-0">...</svg>
                    <h1 class="text-lg md:text-xl lg:text-2xl font-bold">Page Title</h1>
                    <span class="bd-chip bd-chip--ghost">Context Badge</span>
                </div>
                <p class="text-xs md:text-sm text-base-content/50 mt-0.5 italic pr-1">
                    Dynamic, contextual subtitle with personality.
                </p>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
                <!-- Page-level toggle buttons -->
            </div>
        </div>
    </div>
</div>
```

**A page's main destination link** (My Challenges, My lists) goes in the LEFT column under the subtitle, as a
default `.pp-cta min-h-11` with its label at every width, never in the right column beside a headline number: a
control in the tally's slot reads at the same level as the number and the two compete (owner, 2026-10-18; it used
to sit at the end of the filter toolbar, icon-only on a phone, and was easy to miss).

**Subtitle guidelines**: The subtitle should be dynamic and contextual, not generic. Change based on active filters, current sort, result count, or user state. Add personality (flavor text, playful phrasing) per the Platinum Pursuit Standard.

**A browse header carries one number: what its grid shows** (the browse pass, 2026-10-22, DS-04 in the
[Discovery review](../design/reviews/discovery.md)). The headline Tally counts the grid's own unit ("357 games
shown"), and nothing else sits beside it. The four-tile `.scard` grids the browse list pages used to carry are
gone: they counted a different unit from the grid ("Total games 40,125", which were trophy lists, over "15,824
games shown"), and on a phone they pushed every result below the first screen (DS-02). Site-wide numbers belong
on the landing. This holds on the six Discovery list pages (Games, Trophy Lists, Recently Added, Franchises,
Companies, Genres & Themes) and, since the [Progression review](../design/reviews/progression.md) (2026-10-24,
PR-02), on Jobs and Badges, and since the [Identity review](../design/reviews/identity.md) (2026-10-26, ID-03,
ID-05, ID-10) on Hunters, a profile's header and Plat Cards. Milestones still carries one (an Odds-and-ends
slice question).

**The hunter's own shelves follow it too** (Collection, Titles, a job page's header; PR-03 to PR-05): what is
there goes in one `.pp-factline`, and a figure that would read 0 is left out rather than shown (rule 3 of the
[Page Principles](../design/page-principles.md)). Two sightings now: the tiles came off the Discovery list pages
by page list, the Progression pages kept theirs because they were not on it. When a header grows a tile, the
question is which line of the facts it replaces.

**A detail page's totals are one line of facts, `.pp-factline`** (franchise, company, genre/theme detail):

```html
<p class="pp-factline">
    <span><b>12</b> games</span>
    <span><b>18</b> trophy lists</span>
    <span><b class="pp-factline__plat">12</b> platinums</span>
</p>
```

The dots between items are drawn by CSS, so a wrapped line never starts with one. Leave out an item that would
read zero or repeat its neighbour (no "0 platinums", no "12 trophy lists" beside "12 games"): Page Principles
rule 3. Franchise and company share `trophies/partials/_catalog_factline.html`.

### Tab Group / View Switcher (site-wide standard, 2026-07)

**The one sanctioned tab treatment.** Any in-page tab group or view switcher -- 2-way (Series/Gallery) or multi-tab (Jobs/Radar/Contracts) -- uses the shared **`.pp-switch`** component (`static/css/components/switcher.css`): one bordered container holding transparent chips, active chip tinted, an icon per chip. Right-aligned in its own `flex items-center justify-end mt-5` row -- `mt-5` is the standard top gap above the switcher (it sits below the page-header card / whatever chrome precedes it). A row may carry one quiet link at its LEFT end (Career's "How does my Career work?", 2026-10): then it is `justify-between` and the switcher takes `ml-auto`, so it sits right. Below 640px Career's row (`.career-viewbar`, `mt-3.5`) puts the switcher FIRST and full width, chips sharing it equally, with the link under it: that is what keeps the switcher above the tab bar on a phone (review DL-11). A sub-switch alone in its row under it (Career's Dossier / Sheet) right-aligns to match. Used site-wide: Career, Badges (Series/Gallery). (Collection was a Case/Gallery switcher but is now a single Gallery, so it no longer carries one.) Unified 2026-07 from three near-identical class systems (`.lab-view-tab` / `.pp-collection__view-chip` / `.pp-vtoggle`, all retired). **`.pp-switch--many`** is for a strip with more chips than a phone row holds (a profile's seven tabs): below 640px its chips drop their icons and tighten, which brings seven labels onto two rows instead of three (review ID-03). The label is what a chip says; the icon only repeats it.

```html
<div class="flex items-center justify-end mt-5">
  <div class="pp-switch" role="tablist" aria-label="...">    <!-- segmented container -->
    <button class="pp-switch__chip is-active" role="tab" aria-selected="true">
      <svg>...</svg>Tab A                                    <!-- ~15px Lucide icon + label -->
    </button>
    <button class="pp-switch__chip" role="tab" aria-selected="false"><svg>...</svg>Tab B</button>
  </div>
</div>
```

- **Container `.pp-switch`**: `inline-flex; flex-wrap:wrap; gap:6px; padding:4px; border-radius:8px; border:1px solid var(--pp-border); background:color-mix(in oklab, var(--pp-bg-1) 60%, transparent)`.
- **Chip `.pp-switch__chip`**: transparent at rest (`color:var(--pp-text-mute); border:1px solid transparent; border-radius:5px; padding:6px 14px`, `7px 18px` at `md:`); `text-decoration:none` (works for `<a>` chips); hover -> `color:var(--pp-text)`; `:active` presses `translateY(1px)`.
- **Active chip `.is-active`**: `color:var(--pp-text); font-weight:700; background:color-mix(in oklab, var(--pp-primary) 16%, transparent); border-color:color-mix(in oklab, var(--pp-primary) 50%, var(--pp-border))`. Settles FLAT -- no resting glow. The one-time activation bloom (`.pp-tab-ignite` via `PlatPursuit.igniteTab`) fades to flat.
- **Icon**: a ~15px Lucide stroke glyph before the label. A trailing count badge (e.g. Career's claimable count) sits after the label.
- **Mini-bar copies**: wrap each chip's label in `<span class="pp-switch__lbl">` so it collapses to icon-only on mobile (`.pp-minibar__controls .pp-switch__lbl { display:none }`).
- **Behavior**: wire with `PlatPursuit.wireTablist(chips, {onSelect})` (roving tabindex + Arrow/Home/End; `{manual:true}` for HTMX `<a>` chips). Directional panel slide via `PlatPursuit.slideViewIn`. → [js-utilities](js-utilities.md), [motion-patterns](motion-patterns.md).
- **A11y**: `role="tablist"` on the container, `role="tab"` + `aria-selected` on chips, `aria-controls` -> the panel; `:focus-visible` ring in `--pp-primary`.
- **Distinct siblings (NOT `.pp-switch`)**: Career's `.jlayout__btn` (rounded-pill Dossier/Sheet toggle) is its own component.

### Progression ladder (.pgl)

Shared primitive for ANY tier/rank progression (`static/css/components/elements.css`). A row of rungs: reached rungs fill the accent, the current rung fills partway + widens + glows, upcoming rungs stay dim. Accent-parameterized — set `--pgl-accent` on the ladder (or per-rung `--rung-c`) so it takes on the feature's colour. Rung fill is driven by `--f` (0–100%), state by `.is-on` (reached) / `.is-current`.

```html
<div class="pgl pgl--static">           <!-- --static = resting fill only, no mount choreography -->
  <div class="pgl__track">
    <span class="pgl__rung is-on" style="--rung-c: #cf9160; --f: 100%;"></span>
    <span class="pgl__rung" style="--rung-c: #b9c6d6; --f: 0%;"></span>
  </div>
</div>
```

- **Consumers**: Pursuer rank ladder (Career hero, `.pgl--rank`, wrapped in the `.pgl-open` button that opens the full rank table; a `.pgl` inside a button must be built from spans), job prestige ladder (job detail), claim ceremony rank-up (`.is-charging`), badge tier ascent rail (`.pgl--static`). Reuse it — don't re-roll a ladder.
- **`.pgl--static`**: disables the entrance choreography (rung draw cascade, current-rung bloom, division ticks) for a resting filled rail — use inside HTMX swap islands or wherever you just want the meter.
- **Reduced motion**: the mount animations are gated; the resting filled state is the reduced-motion fallback.

### Filter/Search Toolbar Card

Compact card for search, sort, and filter controls. Collapsible drawer for secondary filters.

```html
<div class="card bg-base-200/90 border-2 border-base-300 shadow-lg shadow-neutral mb-3">
    <div class="card-body p-3 md:p-4">
        <!-- Row: search input (with icon) + sort dropdown + submit button -->
        <div class="flex flex-col md:flex-row gap-2 md:gap-3">
            <div class="relative flex-1">
                <svg class="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 text-base-content/40 pointer-events-none">...</svg>
                <input class="input input-bordered input-sm md:input-md w-full pl-9 md:pl-10" />
            </div>
            <select class="select select-bordered select-sm md:select-md w-full md:w-48 lg:w-56">...</select>
            <button class="pp-cta w-full md:w-auto">...</button>
        </div>

        <!-- Collapsible filters -->
        <details class="collapse collapse-arrow bg-white/[0.03] rounded-lg mt-2 border border-base-content/10">
            <summary class="collapse-title min-h-0 py-2 px-3 text-sm font-semibold text-base-content/60">
                Filters
            </summary>
            <div class="collapse-content px-3 pb-3 pt-0">
                <!-- Filter sections separated by border-t border-base-content/10 -->
            </div>
        </details>
    </div>
</div>
```

> The snippet above is the **legacy DaisyUI** shape. The rebuilt house toolbar uses `.pp-bgal__*` / `.pp-gbrowse__*` (see `game_list.html`, `components/{browse-gallery,game-browse}.css`). Follow that on rebuilt pages, plus the shared premium features below.

**A results row, not a card, above a single list's items** (2026-10-22): the trophy grid's control row
(`partials/trophy_grid/_controls.html`, shared by the trophy list page and the Game page) is the light version for
a page whose job is the list below it. No card: the count on the left, then the primary filter as a radio-backed
`.pp-switch` ("All / Unearned"), Sort, and "More filters" opening the rest in a `filterPanel` drawer with its count
badge. The three controls share one 40px height; on a phone the count takes a line, Sort takes the slack, and More
filters drops to its icon (its label visually hidden, never `display: none`).

### Search toolbar — shared premium features (2026-07)

Two shared helpers (in `static/js/utils.js`) give **any** search toolbar — browse or bespoke — the same premium behavior. The `.pp-search-*` visuals live in shared CSS (`components/browse-gallery.css`) keyed on `[data-search-wrap]` + `.has-value`/`.is-searching`, so they work on any positioned wrapper. **Live on: Browse Games, Badge list (Series + Gallery), Collection Gallery, Career Contracts.** (`browse-filters.js` calls the same helper internally; bespoke controllers call it directly.)

**Automatic — `/` + ⌘K/Ctrl+K focus:**
- A single global handler (utils.js) focuses the first *visible* `[data-page-search]` input (hidden inactive-tab inputs are skipped), falling back to a `[data-browse-form]` text/search input — so all ~18 `browse-filters.js` pages get it for free. On bespoke/tabbed pages, add `data-page-search` to the primary search input. `/` is skipped while typing in an input/textarea/select/contenteditable; ⌘K always fires.

**Opt-in affordances — `PlatPursuit.wireSearchField(input, {onClear})`:**
- Call it once per search input. It wires the `.has-value` toggle, the `[data-search-clear]` clear button, and Escape-to-clear (both call `onClear`), and returns `{ setBusy(bool) }` for the in-flight spinner. `onClear` should re-run/re-submit your filter.
- Markup (inside a `[data-search-wrap]` wrapper): `<span class="pp-search-spin">`, `<button class="pp-search-clear" data-search-clear tabindex="-1">`, `<kbd class="pp-search-kbd">/`. Visibility is state-driven — only one of {hint, clear, spinner} shows at a time.
- Call `setBusy(true/false)` around your request for the spinner (skip it for client-side/instant filters — Collection Gallery does).

**Live search — auto-apply as you type (opt-in):**
- The search re-filters on a debounced keystroke instead of requiring Enter. **Opt-in, not default** — most browse forms carry `hx-push-url`, so auto-submitting per keystroke burst spams browser history *and* multiplies queries on every list endpoint. Enter stays the universal path; turn live search on only where it's wanted.
- **Browse forms (`browse-filters.js`)**: add `data-live-search` to the `[data-browse-form]`. The controller then debounces the input (~400ms) → submit. (Live on Browse Games; off on the heavier list endpoints.)
- **Native-HTMX forms (form-level `hx-trigger`)**: for forms that submit via HTMX's own trigger (no `browse-filters.js`), add a keystroke trigger scoped to the search input alongside the existing `change`/`submit`: `hx-trigger="change delay:250ms, submit, keyup changed delay:400ms from:find input[type='search']"`. `from:find` scopes it to the form's own search box (not selects/checkboxes), and `changed` skips arrow/modifier keys. Badge list (Series + Gallery) uses this. The spinner reuses the page's `htmx:beforeRequest`/`afterRequest` `.is-searching` toggle gated on `document.activeElement === input` (true while typing).
- **Bespoke controllers**: wrap the input handler in `PlatPursuit.debounce(fn, ms)` yourself — Collection Gallery (client-side, ~320ms, instant/no history cost) and Career Contracts (server fetch, ~250ms) both do this. Debounce ~250–400ms; longer for server round-trips, shorter for client-side.

**Active-filter chips** (per-page, not auto — each page's filters + labels differ). Dismissable pills of every applied filter, platform and regions included (search, sort and view are excluded: their own controls show them), each with a remove-URL, plus a **Clear all** that keeps search, sort and view. A filter that shapes the results is never invisible (Page Principles rule 6). Reference impl on Browse Games:
- View builds them with `browse_helpers.get_active_filter_chips(request, form, drawer_skip=())` → `{filter_chips: [{label, remove_url}], filter_clear_url, filter_open_count}` (urlencoded querystrings, page reset). `filter_open_count` decides whether the drawer renders open (`drawer_precollapse.html`); `drawer_skip` must name the same keys as the page's `filterPanel({skip})`, or the server and the script disagree and the drawer jumps after paint. Browse Games skips `platform` and `regions` (saved browse defaults usually carry them).
- Rendered by `partials/browse/active_filters.html` (a `#gbrowse-active-filters` container) included in the toolbar **and** OOB-swapped (`with oob=True`) from the results partial so it stays in sync when filters change via the panel.
- **Chip removal is a full nav** (plain `href`), not HTMX — so the collapsed panel's form controls reset in lockstep with the chips. The container is kept truly `:empty` when no filters are active so its margin collapses.

### Toggle-Button Checkboxes

For filter options (platforms, regions, categories). Replaces traditional checkboxes. The house chip
lives in `static/css/components/browse-gallery.css`; its checked look keys on `:has(input:checked)`.

```html
<label class="pp-bgal__chip">
    <input type="checkbox" name="field" value="val">
    Label
</label>
```

**Critical**: never hide the input with `hidden` (`display: none` keeps it out of the form submission).
The chip already hides it visually while keeping it focusable and submitted.

### Toggle Buttons (page-level controls)

For binary toggles (show/hide, grid/list, filter on/off).

```html
<!-- Active state -->
<button class="pp-cta pp-cta--sm" aria-pressed="true">
    <svg class="w-3.5 h-3.5">...</svg>
    <span class="hidden md:inline">Label</span>
</button>

<!-- Inactive state -->
<button class="pp-cta pp-cta--sm pp-cta--ghost" aria-pressed="false">
    <svg class="w-3.5 h-3.5">...</svg>
    <span class="hidden md:inline">Label</span>
</button>
```

Active states use the accent for selection filters and `[--cta-c:var(--pp-warning)]` for exclusion
filters. A group of mutually exclusive views is a Tab Group, not a row of toggles.

### Pagination

Browse pages use infinite scroll (`PlatPursuit.InfiniteScroller`); the numbered pagination partials
were deleted with their last pages in 2026-10. If a page genuinely needs numbered pages, build them from
`pp-cta pp-cta--sm pp-cta--ghost` buttons with the current page as `pp-cta pp-cta--sm` plus
`aria-current="page"`. A page that only steps through (the heavy profile day page) uses the same ghost buttons as
Previous / Next around a range label ("Games 16-30 of 40", `.pp-actday__pager`), with the button words shortened
below `md:` so the row fits at 375px.

### Active Filter Summary

Shows current filter state below the toolbar.

```html
<div class="flex flex-wrap items-center gap-1.5 mb-3 text-xs text-base-content/50">
    <span class="font-semibold">Showing:</span>
    <span class="bd-chip bd-chip--ghost">Filter Value</span>
    <span class="text-base-content/30">·</span>
    <span class="bd-chip bd-chip--primary">Special Filter</span>
    <a href="{% url 'reset_url' %}" class="link link-primary text-xs ml-1">Reset</a>
</div>
```

### Browse Cards (grid items)

For game cards, badge cards, and similar grid items. Miniature versions of dashboard modules.

```html
<div class="card bg-base-200/90 border-2 border-base-300 shadow-md shadow-neutral
            transition-all duration-300 hover:shadow-lg hover:shadow-{color}/30 hover:border-{color}
            group p-1 md:p-1.5">
    <!-- Image (game covers use 3:4 portrait; non-game content can use aspect-square) -->
    <figure class="relative aspect-[3/4] bg-white/[0.03] border border-base-content/5 rounded-lg overflow-hidden">
        <img class="w-full h-full object-cover object-top" />
    </figure>

    <!-- Content -->
    <div class="card-body m-0 px-1.5 md:px-2 py-1.5 md:py-2 gap-1">
        <h3 class="text-xs font-bold line-clamp-2">Title</h3>
        <!-- Badges, tags -->

        <!-- Stats panel (pushed to bottom) -->
        <div class="bg-white/[0.03] border border-base-content/5 rounded-lg p-1 md:p-1.5 mt-auto">
            <!-- Stat rows separated by border-t border-base-content/10 -->
        </div>
    </div>
</div>
```

**Hover**: Use colored shadow glow (`hover:shadow-lg hover:shadow-{color}/30`) instead of scale transforms. Scale can cause layout shifts and feels heavy.

### Layout must line up (owner rule, 2026-10-22)

Two rules for any desktop layout, from the owner's review of the Discovery mock-ups:

1. **Repeated cards share one anatomy.** Every card in a grid puts the same thing at the same height, whatever
   its data. Reserve the title's lines (`min-height` in `em` with a `line-clamp`) and give optional rows a
   FIXED height that holds when they are empty; the footer then FOLLOWS them and its top lines up. Do not pin
   a footer that can grow (wrapping chips) to the bottom with `margin-top: auto`: it grows upward and its
   rule leaves the row's line.
   Never fill an empty slot with a placeholder that says what is missing ("No badges", "No contract"): that is
   absence shown as content (Page Principles rule 3). Hold the height instead.
2. **Panels side by side share a width, a height and their neighbours' edges.** Two panels in a side column
   are one width and split the column's height equally (`grid-template-rows: 1fr 1fr`); a column beside them
   starts and ends on the same lines.

The game card (`.pp-gcard`, `templates/trophies/partials/game_list/game_cards.html`) is the reference: title
(two lines reserved), the trophy breakdown on one-list cards only, the hooks row (badge series, contract,
"No Plat", 26px whether full or empty), the footer (platforms | rating, players) right under it. The hunter's mark
("Platinum" or their %) sits on the cover, where the eye lands.

### Browse Rows (list items)

For list view variants of browse pages.

```html
<div class="card bg-base-200/90 border-2 border-base-300 shadow-md shadow-neutral
            transition-all duration-300 hover:shadow-lg hover:shadow-{color}/30 hover:border-{color} group">
    <div class="card-body m-0 px-2 py-2 md:px-3 md:py-3">
        <div class="flex flex-col md:flex-row md:items-center gap-2 md:gap-4">
            <!-- Image + Title (always horizontal, flex-1 min-w-0) -->
            <!-- Stats section (stacks below on mobile, inline on tablet+) -->
            <!--   Mobile: bg-white/[0.03] border border-base-content/5 rounded-lg p-1.5 -->
            <!--   Tablet+: md:bg-transparent md:border-0 md:rounded-none md:p-0 -->
        </div>
    </div>
</div>
```

### Premium CTA Cards

Used when a feature is limited for free users (game lists, badge showcase, custom themes). Responsive column-to-row layout with star icon, feature checklist, and upgrade button.

```html
<div class="card bg-base-200/90 border-2 border-primary/20 shadow-lg shadow-neutral">
    <div class="card-body p-3 md:p-5">
        <div class="flex flex-col md:flex-row items-center gap-3 md:gap-4">
            <div class="text-primary shrink-0">
                <svg class="w-8 h-8 md:w-10 md:h-10"><!-- star icon --></svg>
            </div>
            <div class="flex-1 text-center md:text-left">
                <h3 class="font-bold text-base md:text-lg">Headline</h3>
                <p class="text-xs text-base-content/50 mb-2">Supporting text.</p>
                <div class="flex flex-wrap justify-center md:justify-start gap-x-4 gap-y-1 text-xs md:text-sm text-base-content/60">
                    <span class="flex items-center gap-1">
                        <svg class="w-3.5 h-3.5 text-success shrink-0"><!-- checkmark --></svg>
                        Feature
                    </span>
                    <!-- More features... -->
                </div>
            </div>
            <a href="..." class="pp-cta shrink-0">Upgrade to Premium</a>
        </div>
    </div>
</div>
```

Key details: `border-primary/20` (not `border-base-300`) for the accent. Content centers on mobile, left-aligns on tablet+. The button keeps the default `pp-cta` size at every width.

### Navbar/Footer Theme Seam

The navbar and footer use a `border-primary/30` border to create a visual connection between the themed page content and the neutral navigation frame. Without this, there is a jarring disconnect when using gradient or colored themes.

- **Navbar**: `border-b-2 border-primary/30` on the bottom edge
- **Footer**: `border-t-2 border-primary/30` on the top edge

This is applied globally and requires no per-page configuration.

### Empty States

Wrap in a card for consistency with surrounding content.

```html
<div class="card bg-base-200/90 border-2 border-base-300 shadow-lg shadow-neutral">
    <div class="card-body items-center text-center py-12 md:py-16">
        <svg class="h-12 w-12 md:h-16 md:w-16 text-base-content/30">...</svg>
        <p class="text-base-content/60 mt-3 mb-1 text-base md:text-lg font-semibold">Primary message</p>
        <p class="text-base-content/40 text-xs md:text-sm">Helpful suggestion</p>
    </div>
</div>
```

---

## Color and Contrast Tokens

### Theme-Safe Inner Elements

All inner elements (stat cells, panels, list rows, image containers) use the **theme-safe contrast** pattern. This ensures visibility across both light and dark themes, including gradient-background themes where `bg-base-300/*` backgrounds became invisible.

| Purpose | Class | Notes |
|---------|-------|-------|
| Stat cell / inner panel | `bg-white/[0.03] border border-base-content/5` | Theme-safe: visible on all themes |
| Interactive row hover | `hover:bg-white/[0.06]` | Subtle hover lift for clickable inner rows |
| Table header | `bg-white/[0.03] border-b border-base-content/5` | Bottom-border-only variant for table headers |

**Why not `bg-base-300/*`?** On dark gradient themes (e.g., deep navy, charcoal), `bg-base-300/30|40|50` blends directly into the background and becomes invisible. `bg-white/[0.03]` creates a consistent, subtle lift regardless of theme. The `border-base-content/5` border adds definition without being heavy.

> **Exception: artwork overlay pages** (game detail, badge detail) still use `bg-base-300/35` and `hover:bg-base-300/50` for inner cells. These pages have variable game art backgrounds, and the white overlay pattern looks wrong against bright artwork. See the "Cards over game artwork backgrounds" variant in Card Anatomy above.

### Card and Page-Level Tokens

| Purpose | Class | Notes |
|---------|-------|-------|
| Card background | `bg-base-200/90` | Slightly transparent, defined against page bg |
| Card outer border | `border-2 border-base-300` | Thicker, uses background scale (intentional) |
| Card shadow (default) | `shadow-md shadow-neutral` | Browse cards, list items |
| Card shadow (emphasis) | `shadow-lg shadow-neutral` | Content modules, page headers |
| Card stacking gap | `mb-3` | Between sequential cards on a page |
| Hover glow | `hover:shadow-lg hover:shadow-{color}/30` | Colored glow on browse cards |
| Premium CTA border | `border-2 border-primary/20` | Accent border for premium upsell cards |
| Navbar/footer seam | `border-primary/30` | `border-b-2` on navbar, `border-t-2` on footer |

### Text and Divider Tokens

| Purpose | Class | Notes |
|---------|-------|-------|
| Internal dividers | `border-base-content/10` | Visible in dark themes (content-based, not bg-based) |
| Muted text | `text-base-content/50` | Labels, secondary info |
| Very muted text | `text-base-content/40` | Timestamps, hints |
| Ghost text | `text-base-content/30` | Tertiary info, placeholders |
| Dot separator | `text-base-content/15` or `text-base-content/20` | Between inline stat groups |
| Pipe separator | `text-base-content/15` | Vertical bar between metadata items |

### Divider Pattern

Use `border-base-content/10` for all internal separators. This is more visible than `border-base-300` in dark themes because it derives from the text color rather than the background scale.

```html
<!-- Section separator -->
<div class="border-t border-base-content/10 pt-3 mt-3">

<!-- Between repeated items -->
<div class="divide-y divide-base-content/10">

<!-- Vertical divider between inline groups -->
<div class="w-px h-6 bg-base-content/10 shrink-0"></div>
```

Do NOT use `border-base-content/10` for card outer borders (keep `border-base-300` there) or decorative chart gridlines (keep `border-base-300/30`).

---

## Grid Collapse Rules

### Grids that GO single-column on mobile (`grid-cols-1 md:grid-cols-2`)

Use this when each cell contains an **icon + text + metadata** that needs horizontal space:

- Game lists with icons + names + progress bars
- Badge lists with icons + names + tier info
- Milestone/progress cards
- Trophy rarity cards
- Chart pairs (two Canvas charts side by side)
- Stat-list panels (label: value rows that need ~130px+ for labels)

### Grids that STAY multi-column on mobile

Use this when cells contain **compact, self-contained data** (numbers, icons, short labels):

| Pattern | Mobile | Tablet | Desktop | Example |
|---------|--------|--------|---------|---------|
| Stat numbers | `grid-cols-4 gap-1.5` | `md:gap-3` | `lg:gap-4` | Trophy type counts (P/G/S/B) |
| Summary row | `grid-cols-3` | same | `lg:grid-cols-6` | Earned/Unearned/Games/etc. |
| Badge tier grid | `grid-cols-4 gap-1.5` | `md:gap-2` | same | Bronze/Silver/Gold/Platinum |
| Browse cards | `grid-cols-2 gap-1.5` | `md:grid-cols-3 md:gap-2` | `lg:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6` | Game/badge grids |
| Calendar months | `grid-cols-3 gap-1.5` | `md:gap-3` | `lg:gap-4` | 3-month paginated calendar |
| Badge icon grid | `grid-cols-4` | same | `lg:grid-cols-5` | Badge showcase selection |
| Theme swatches | `grid-cols-6` | same | `lg:grid-cols-8` | Color picker dots |
| Genre slots | `grid-cols-2` | same | `lg:grid-cols-3` | Genre challenge (short names) |

### Gap Progressions

| Context | Classes |
|---------|---------|
| Stat grids (compact) | `gap-1.5 md:gap-2 lg:gap-3` or `gap-1.5 md:gap-3 lg:gap-4` |
| Content grids (list items) | `gap-2 md:gap-3 lg:gap-4` or `gap-2 lg:gap-3` |
| Browse card grids | `gap-1.5 md:gap-2` |
| Tab panel modules | `gap-3 md:gap-4 lg:gap-6` |

---

## Spacing Progressions

| Element | Mobile | Tablet | Desktop |
|---------|--------|--------|---------|
| Card body (content) | `p-3` | `md:p-5` | `lg:p-7` |
| Card body (utility) | `p-3` | `md:p-4` | same |
| Inner panel | `p-2` | `md:p-3` | `lg:p-4` |
| Stat cell (large) | `p-1.5` | `md:p-3` | same |
| Stat cell (small) | `p-1` | `md:p-2` | same |
| Browse card padding | `p-1` | `md:p-1.5` | same |
| Module gap | `gap-3` | `md:gap-4` | `lg:gap-6` |

---

## Mobile-Specific Patterns

### Breadcrumbs (hidden on phones; wider, only when they name a parent)

`partials/breadcrumb.html` renders `hidden md:flex` (owner call, 2026-10-22): on a phone the sub-nav already
says where you are, and the trail cost a line above every page's first content. Search engines are unaffected,
since `BreadcrumbList` JSON-LD is generated from the same `breadcrumb` context by `core/templatetags/seo_tags.py`.

From `md:` up the trail shows only when it has **more than two crumbs** (owner call, 2026-10-28). A two-crumb
trail is Home plus the page ("Home / Games", "Home / Admin", your own "Home / name"), which the page header and
any lit sub-nav pill already say; a detail page's "Home / Games / Jak 3 / PS4 trophy list" names parents the
sub-nav cannot. The row is slim: `py-0` on the `breadcrumbs` nav (DaisyUI pads it 8px above and below) and
`md:mb-2`, so a trail costs 28px and a page without one starts where every trail-less page does (on
`<main>`'s `py-2`, or on its own shell's padding, as the staff and mod shells have).

### Icon-Only Buttons

On mobile, hide text labels and show only icons for toolbar/header buttons. Use `hidden md:inline` on the label text.

```html
<button class="pp-cta pp-cta--sm pp-cta--ghost" aria-label="Customize">
    <svg class="w-3.5 h-3.5">...</svg>
    <span class="hidden md:inline">Customize</span>
</button>
```

### Short Date Formats

When a relative timestamp ("3 days ago") takes too much space on mobile, render both formats and swap with responsive classes:

```html
<span class="text-xs text-base-content/40 md:hidden">{{ date|date:"n/j/y" }}</span>
<span class="text-xs text-base-content/40 hidden md:inline" data-time-format="relative" data-time="{{ date|date:'c' }}">{{ date|iso_naturaltime }}</span>
```

### Hidden Timestamps

For list items where timestamps are nice-to-have but not critical, hide them on mobile entirely:

```html
<span class="text-xs text-base-content/40 hidden lg:inline" data-time-format="relative" ...>
```

### Chart Centering

When a chart (e.g., radar) stacks to full width on mobile, constrain and center it:

```html
<div style="max-height: 240px;" class="max-w-xs mx-auto md:max-w-none">
    <canvas ...></canvas>
</div>
```

---

## Typography Scale

| Usage | Classes | Notes |
|-------|---------|-------|
| Page heading | `text-lg md:text-xl lg:text-2xl font-bold` | In page header cards |
| Card title | `text-base lg:text-lg font-bold` | No `md:` step |
| Section header | `text-xs font-semibold text-base-content/60 uppercase tracking-wider` | With `w-3.5 h-3.5` icon |
| Large stat numbers | `text-lg md:text-xl lg:text-2xl` | In stat cells |
| Small stat numbers | `text-sm lg:text-base` | In summary rows |
| Body text | `text-sm` | List item names, descriptions |
| Browse card title | `text-xs font-bold` | With `line-clamp-2` |
| Labels | `text-xs` | Stat labels, timestamps, metadata |
| Micro text | `text-[0.6rem]` or `text-[0.55rem]` | Calendar day numbers, chart legends |

**Minimum text size**: Do not go below `text-xs` (12px) for readable content. Reserve arbitrary small sizes (`text-[0.55rem]`) only for decorative/supplementary elements like calendar grids and chart legends.

---

## Iconography

**The rebuild uses [Lucide](https://lucide.dev) (MIT) as its single icon set.** Every UI glyph is a Lucide
stroke icon, hand-inlined as an `<svg>` (never a runtime icon font/library — inline keeps it CSP-safe and
lets `currentColor`/token colours flow). The Lucide signature to match:

```html
<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
     stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"> … </svg>
```

**Rules:**
- **New glyphs**: copy the SVG inner markup from lucide.dev verbatim (names match, so a glyph can be
  re-copied/updated later). Size with Tailwind `w-*`/`h-*`; colour via `stroke` (a token, not a hex).
- **Shared includes** live in `templates/partials/icons/` (`check`, `percent`, `user`, `octagon-alert`
  via `privacy_warning.html`, `globe`, etc.) — reuse these rather than re-inlining. Each takes `color` +
  `size` params. Job icons are the Lucide sprite behind the `{% job_icon %}` templatetag. **A challenge
  type's glyph** is `partials/icons/challenge_type.html` (`type`, `size`, optional `extra_class`): `case-sensitive` for A-Z,
  `briefcase` for Job Coverage, `calendar-days` for the Plat Calendar, the generic flag for anything else.
  Every surface that names a type uses it, so a type looks the same on My Challenges, the hub and its run
  page.
- **Game flag glyphs** are a sprite (`partials/icons/_game_flag_sprite.html`, mounted once in `base.html`) drawn
  with `<use>` by `{% flag_badges %}` and `PlatPursuit.flagBadges`: Lucide `wifi`, `bug` and `shovel` verbatim, and
  `store` / `trophy` under Lucide's own `-off` slash (Lucide has no store-off or trophy-off). See
  [community flags](../features/community-flags.md#where-flags-show-badges) for which card shows which.
- **Brand-mark exceptions** (NOT Lucide, deliberately): `partials/icons/ps_logo.html` (the PlayStation
  wordmark) and `partials/icons/pp_logo.html` (the PlatPursuit logo image). Use these for their brands;
  Lucide has no equivalent and shouldn't.
- **Filled rating star** is an accepted exception: the site-wide `<polygon>` star rendered `fill`ed (the
  Lucide star geometry, filled) for community ratings — a rating convention, not drift. Everywhere else,
  icons are stroke.
- **Do NOT** introduce FontAwesome / Heroicons / Feather / Bootstrap glyphs. Tells: a `viewBox` other than
  `0 0 24 24` (FontAwesome is `0 0 512 512`), or a filled UI glyph that Lucide would stroke.

---

## Badge type display priority

Wherever the **badges a game belongs to** are listed (browse cards, game detail, the plat card's spine),
order them by the **attribution the series carries** and **count distinct series** (one per
`series_slug`), never tiers (a four-tier series is **one** badge, not four):

> has a **collection** › else has a **franchise** › else has a **developer** › else fallback

Codified as `badge_attribution_rank()` in `trophies/constants.py` — sort by it, then by name. Don't
re-hardcode the order per surface.

**This is not `badge_type`.** `collection`, `franchise` and `developer` are independent nullable FKs, and
a `series`-type badge can carry a franchise. Ranking by the type label sorts that badge *below* one with
no attribution at all — which is what shipped first and had to be corrected.

---

## Image Styling

These conventions apply site-wide and are not affected by the redesign:

- Game cover art / title images: `aspect-[3/4]` (portrait) with `object-cover object-top`. IGDB's native cover ratio is portrait; the `object-top` anchor preserves game logos at the top of the cover when wider PSN fallback art crops inside the portrait container.
- Trophy icons: `object-cover` with square aspect ratio (these are square by nature).
- Badge images: `object-contain` (transparent backgrounds, custom shapes, stay square).
- Never use `object-fill`.
- See CLAUDE.md "Image Styling Conventions" for full rules.

### Game Image Fallback Chain

Use `{{ game.display_image_url }}` — this is the single source of truth for the IGDB-first fallback chain. Pair it with `{% if game.has_cover_art %}` when the template needs to differentiate styling (real cover art gets `object-cover object-top`; the generic `title_icon_url` fallback gets `object-contain p-3`).

**Three variants share that chain and differ only in the IGDB size they request** — `display_image_url` (`cover_big`), `display_image_url_small` (`cover_small_2x`, for surfaces drawing many covers at thumbnail size) and `display_image_url_large` (`cover_big_2x`, for share cards). Choose by **device** pixels, not CSS pixels: multiply the rendered CSS width by 3 before picking, because a phone is the high-DPI case and that is where a too-small source looks worst. [igdb-integration.md](../architecture/igdb-integration.md) has the sizes, the reasoning and a worked example.

The chain `Game.display_image_url` implements:

- **Normal path** (not `force_title_icon`): **trusted IGDB cover → `concept.concept_icon_url` (PSN MASTER, skipped for `PP_*` stubs) → `game.title_image` → `game.title_icon_url`**.
- **force_title_icon**: admin flag for games with bad PSN store art. Skips PSN intermediate sources entirely: **trusted IGDB cover → `game.title_icon_url`**.

For concept-only contexts (badges, reviews, showcases that don't go through a Game), use `{{ concept.cover_url }}` — same IGDB-first ordering: **trusted IGDB cover → `concept.concept_icon_url` (non-stub only)**. Returns `None` if neither source is available, so gate with `{% if concept.cover_url %}`.

`bg_url` is **deliberately excluded** from both chains — it's landscape (`GAMEHUB_COVER_ART`) and crops badly in portrait containers. Use `concept.bg_url` directly if you actually want the landscape image (e.g., share-card backdrops).

IGDB cover URLs are constructed on the fly from `IGDBMatch.igdb_cover_image_id`. **Always** include `select_related('concept', 'concept__igdb_match')` (or `most_recent_concept__igdb_match` for badges) on querysets that render covers — IGDB is the first lookup on every render now, so a missing prefetch becomes a guaranteed N+1.

**And always pair the `select_related` with `.defer('concept__igdb_match__raw_response')`** (or the equivalent path: `game__concept__igdb_match__raw_response`, `trophy__game__concept__igdb_match__raw_response`, etc.). `IGDBMatch.raw_response` is the ~30 KB JSON blob of the full IGDB API response per game — it's never accessed by cover-art rendering or any user-facing template, but it gets dragged into the join by `select_related` for free. Across high-volume querysets (browse pages with 30 games, badge detail with 200 games across stages, profile trophy case with 500+ games), the unused payload added up to enough memory pressure to OOM the web container in May 2026. The fix is one chain method per call site; the only place that genuinely needs `raw_response` populated is `stats_service._compute_game_library` for Tier-2 IGDB stats, which opts in via an explicit `.only('raw_response')` on a targeted queryset.

For franchise/company browse cards (aggregated cover art across many games), use the four `representative_*` Subquery annotations from `trophies/services/game_grouping_service.py`: `representative_igdb_cover_id_subquery`, `representative_concept_icon_subquery`, `representative_title_image_subquery`, `representative_title_icon_subquery` — checked in that IGDB-first order in the template.

---

## What This Doc Does NOT Cover

These are **page-specific** decisions, not site-wide tokens:

- **Content width**: pages use full `container` width, sidebars, or custom layouts. (The deleted dashboard used `max-w-4xl mx-auto`; that narrow well is not the house default.)
- **Page layout structure**: Single-column vs. multi-column, sidebar presence
- **Tab/navigation systems**: the site-wide treatment is the `.pp-switch` segmented switcher; a page-specific tab bar is a one-off, not a pattern to copy
- **Module lazy loading**: was dashboard-specific architecture (module registry, skeleton states) and went with it; there is no module orchestrator in the codebase now

---

## Gotchas and Pitfalls

- **Theme-safe contrast is mandatory**: Never use `bg-base-300/30|40|50` for inner elements on normal pages. These become invisible on dark gradient themes. Always use `bg-white/[0.03] border border-base-content/5`. The only exception is artwork overlay pages (game detail, badge detail) which use `bg-base-300/35` because the white pattern looks wrong against bright game art.
- **Legacy `bg-base-300/*` remnants**: Some older pages (recap slides, platinum grid, checklist editor) still use `bg-base-300/50`. These should be migrated to the theme-safe pattern when those pages are redesigned. Do not copy the old pattern into new work.
- **Italic text clipping**: Always add `pr-1` when combining `line-clamp-*` with `italic`. The italic glyph slant gets clipped by line-clamp's overflow hidden.
- **`sr-only` vs `hidden` for form inputs**: Toggle-button checkboxes must use `sr-only` (invisible but still submits). `hidden` applies `display: none` which prevents form submission entirely.
- **ZoomScaler removed**: The legacy sub-768px transform-scale system was removed (no callers remained); every page builds mobile-first. The `#zoom-container` / `#zoom-wrapper` divs in `base.html` remain only as the host for the modal/ceremony recede (`.pp-receded` -> `#page-recede`).
- **Tailwind rebuild required**: After adding new responsive class variants (e.g., `md:p-5`), run `npm run build` to regenerate `output.css`. The output is minified to a single line.
- **`md:hidden` for mobile-only elements**: This class is visible below 768px and hidden at 768px+. Useful for short date formats shown only on mobile.
- **Touch targets**: Interactive elements should be at least 44px on all sizes. `pp-cta--sm` / `pp-cta--xs` and DaisyUI `toggle-sm` are smaller but acceptable for secondary controls.
- **Hover glow vs scale**: Prefer colored shadow glow (`hover:shadow-lg hover:shadow-{color}/30`) over `hover:scale-105`. Scale causes layout shifts and feels heavy at tight grid gaps.
- **Container class at 640px**: Tailwind's `.container` snaps to `max-width: 640px` at the `sm` breakpoint, which can cause a visual jump. The effect is minimal since content is typically narrower than 640px on phones.
- **Horizontal scroll strips widen the phone page**: A `nowrap` + `overflow-x: auto` row (chip row, tab strip, coin row) clips and scrolls fine, but its full content width still pushes up to the page, and a phone browser answers by widening the layout viewport: iOS Safari zooms the whole page out or lets it pan sideways into empty space. Either let the row wrap, or put `contain: layout size` plus a `contain-intrinsic-height` (the height of one item) on the scroll container itself, scoped to the breakpoints where it scrolls (`contain: none` where it wraps). Both keywords are needed; `min-width: 0`, `max-width`, and `overflow-x: clip` on ancestors do not fix it. Items inside should be `flex-shrink: 0` so their labels never wrap past the fixed height. **A desktop browser at a narrow width cannot reproduce it**: test with real device emulation (Playwright `p.devices['iPhone 12']`) and compare `window.innerWidth` to `document.documentElement.clientWidth`. Two shipped instances: the Plat Calendar crest row and the browse drawer's "Filter by Letter" row (`.pp-gbrowse__fchips--letters`).
- **`prose` does nothing here**: the Tailwind typography plugin is not installed, so `.prose` is only three
  DaisyUI colour variables and every `h2` / `h3` inside it renders as a paragraph. This is how About, Privacy and
  Terms shipped with no visible headings ([OE-03](../design/reviews/odds-and-ends.md)). Long-form text uses
  `.pp-doc` (Info Pages, above).
- **Card stacking**: Use `mb-3` between sequential cards on a page. Do not use `mt-6` or larger margins from the old `<section>` wrapper pattern.
- **One name per action: Sign in / Sign up / Sign out**, sentence case, on every button, link, heading, title and toast. Never "Log in", "Register", "Create a free account" or title-case "Sign In". The 2026-10 fresh-eyes review found sign-up called four things across the journey ([FV-04](../design/reviews/first-visit.md)). `tests/engine/test_action_names.py` reads every template's visible text and every JS string literal, so a retired name fails the suite rather than waiting for the next review.

## Related Docs

- [Template Architecture](template-architecture.md): base.html structure, zoom wrapper, blocks
- [JS Utilities](js-utilities.md): ZoomAwareObserver and the shared helpers (ZoomScaler itself is gone)
- [Career: Reference Standard](../design/rebuild/career-reference-standard.md): the reference implementation and the bar every page is held to
- [Dashboard](../features/dashboard.md): historical record of the deleted dashboard (module registry, customization) -- it was the ORIGINAL baseline, not the current one
