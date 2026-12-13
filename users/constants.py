"""
Constants and configuration values for the users app.

This module centralizes Stripe product IDs, price IDs, and premium tier
configurations for better maintainability.
"""

# Premium tier choices (used in model field)
#
# The 'ad_free' tier was retired in 2026-08 along with AdSense itself: it sold the removal of ads,
# so it had nothing left to sell. It had already been withdrawn from the storefront and never had a
# subscriber, hence no migration of existing members. Its Stripe products/prices and PayPal plan are
# archived on those platforms rather than referenced here.
# The first three are the LEGACY tiers, grandfathered 2026-08: their billing never changes and the
# webhooks renew them forever, but the storefront no longer offers them. The six ladder slugs are
# what it sells. `premium_tier` stores a SLUG only -- monthly vs yearly is a billing detail that
# lives on the processor, never on the user.
PREMIUM_TIER_CHOICES = [
    ('premium_monthly', 'Premium Monthly'),
    ('premium_yearly', 'Premium Yearly'),
    ('supporter', 'Supporter'),
    ('backer', 'Backer'),
    ('contributor', 'Contributor'),
    ('patron', 'Patron'),
    ('sponsor', 'Sponsor'),
    ('benefactor', 'Benefactor'),
    ('cornerstone', 'Cornerstone'),
]

# Premium tier display names mapping
PREMIUM_TIER_DISPLAY = {
    'premium_monthly': 'Premium Monthly',
    'premium_yearly': 'Premium Yearly',
    'supporter': 'Supporter',
    'backer': 'Backer',
    'contributor': 'Contributor',
    'patron': 'Patron',
    'sponsor': 'Sponsor',
    'benefactor': 'Benefactor',
    'cornerstone': 'Cornerstone',
}

# ---------------------------------------------------------------------------------------------
# The supporter ladder.
# ---------------------------------------------------------------------------------------------
# Six levels, monthly or yearly, yearly priced at ten months (two free).
#
# EVERY LEVEL GETS EVERY PERK. What escalates is RECOGNITION, never capability -- that is what keeps
# this a dial and not a door (docs/design/rebuild/premium-proposal.md). Somebody paying $30 gets a
# more visible thank-you than somebody paying $4; neither gets a feature the other cannot reach, and
# nobody gets one a free hunter cannot reach. `test_every_level_gets_every_perk` fails if a level
# ever grows a key beyond price, recognition and its own look, because that is the moment this
# becomes a feature ladder and the page's central promise turns false.
#
# NAMES COME FROM THE GIVING REGISTER, NOT THE STANDING ONE. That is a hard constraint, not a
# preference. This site already spends "evocative single-noun standing word" on three separate EARNED
# systems -- the 11 `PURSUER_RANKS` (Newbie ... Warden, Marshal, Vanquisher, Paragon, Luminary,
# Ascendant), the 24 Job names (Slayer, Vanguard, Pathfinder, Cartographer, Mastermind, Champion,
# Maestro ...) and the PSN trophy grades. Any supporter name from that field either collides outright
# or simply reads as something a hunter earned, which the flair guardrail in `visual-identity.md`
# forbids: a bought marker must never read as "better hunter".
#
# Two earlier ladders proved it. Bronze/Silver/Gold/Platinum collided with the trophy grades AND the
# badge medallion metals. The replacement -- Friend/Ally/Patron/Champion/Guardian/Luminary -- looked
# safe and was not: **Luminary is the 10th Pursuer rank**, earned around 690 games, and **Champion is
# a Job** in the heart discipline. Someone paying $30 a month would have carried the name of a rank
# somebody else ground hundreds of hours for.
#
# These words describe what you DO for the project. Nobody would ever name an achievement "Backer",
# so the field is structurally safe rather than accidentally clear, and `test_no_level_name_collides
# _with_something_earned` checks it against every ladder in the codebase rather than trusting review.
#
# THE MARK IS A STAR, and only a star, at every level. It builds an outline star -> one filled ->
# two -> three -> four -> five, so a level is legible at a glance without ever introducing a second
# shape that could be mistaken for something earned. `colour` is per level and rotates through the
# hue wheel (sea green -> sky -> periwinkle -> violet -> orchid -> rose): a continuous, obviously
# synthetic ramp with no metal anywhere in it.
#
# EVERY LEVEL IS CREDITED. There was a `recognition` field once, keeping the bottom two levels off
# the supporter wall so that being listed was what the middle of the ladder bought. It is gone, and
# the reasoning is worth keeping: a wall that lists only the higher levels is thin until there ARE
# higher levels, and the obvious fix -- hide the bottom rungs once enough people are above them --
# would take somebody's credit away after they had it. Removing recognition from a person who
# already had it is worse than never giving it, so the rule is simply that everyone supporting is
# credited.
#
# If it is ever gated again, that is one field and one filter, not a redesign.
#
SUPPORT_TIERS = [
    {'slug': 'backer',      'name': 'Backer',      'monthly': 4,  'yearly': 40,
     'stars': 1, 'outline': True,  'colour': '#4fc4a3'},
    {'slug': 'contributor', 'name': 'Contributor', 'monthly': 10, 'yearly': 100,
     'stars': 1, 'outline': False, 'colour': '#47b6e6'},
    {'slug': 'patron',      'name': 'Patron',      'monthly': 15, 'yearly': 150,
     'stars': 2, 'outline': False, 'colour': '#6875ee'},
    {'slug': 'sponsor',     'name': 'Sponsor',     'monthly': 20, 'yearly': 200,
     'stars': 3, 'outline': False, 'colour': '#a666ea'},
    {'slug': 'benefactor',  'name': 'Benefactor',  'monthly': 25, 'yearly': 250,
     'stars': 4, 'outline': False, 'colour': '#e55dd9'},
    {'slug': 'cornerstone', 'name': 'Cornerstone', 'monthly': 30, 'yearly': 300,
     'stars': 5, 'outline': False, 'colour': '#f56a9e'},
]

# THE PALETTE IS A MEASURED RAMP, not six hand-picked colours. Hue steps ~35 degrees from teal to
# rose, and lightness climbs toward the top so the last two levels differ on TWO axes.
#
# That last part is why: an earlier ramp put Benefactor at hue 314 and Cornerstone at 338 -- 23
# degrees apart, both mid-lightness, both plainly "pink". At 11px on a star, or in a name on a
# leaderboard row, they were not tellable apart. `test_no_two_levels_look_alike` measures the gaps
# rather than trusting the hexes to look distinct in a list.
#
# Deliberately no warm metal anywhere in it: bronze, silver, gold and platinum are the trophy grades
# AND the badge medallion metals here, so a warm level would put a bought mark in the same visual
# family as an earned grade.

# The ladder above is DESIGN ONLY until its twelve Stripe prices and twelve PayPal plans exist.
#
# While this is True the storefront renders the ladder with inert buttons, so the page can be designed
# without being blocked on billing configuration. The checkout POST handler, `success_url`,
# `subscribe_success` and the webhooks underneath are all untouched -- switching this off is wiring a
# button to a contract that already works, not building one.
#
# The view forces it False whenever `STRIPE_MODE == 'live'`, so production can never render a row of
# dead buy buttons; it falls back to the unavailable state instead. That is a runtime guard rather
# than a checklist item on purpose, because checklists get skipped.
SUPPORT_TIERS_ARE_PLACEHOLDERS = False


# What a membership actually gets you.
#
# ONE source of truth, because the two hand-written copies (13 feature cards on the storefront, 11
# checklist rows on the management page) had already drifted apart -- and worse, SEVEN of the
# storefront's thirteen advertised perks no longer existed at all: Dashboard Customization and the
# 9 Premium Modules (dashboard retired), 105+ Site Themes (no premium_theme code remains), Profile
# Showcases and Profile Customization (/profile-editor/ redirects to /), Unlimited Game Lists
# (/lists/ redirects to /), and Full Recap History (the gate was deleted from five places -- it is
# free for everyone now). People were paying against a list that was mostly fiction.
#
# THE SHAPE IS THE POINT. Every entry states what EVERYONE gets and what a MEMBER gets, because
# premium is a dial, not a door (docs/design/rebuild/premium-proposal.md, amended 2026-08-19):
# nothing is ever gated, members just get more of the same thing. A perk that cannot fill in
# `everyone` is a wall, and does not belong here.
#
# Nothing goes on this list that cannot be pointed at in running code. Current anchors:
#   sync       -> SyncService.PREFERRED_COOLDOWN (5m) vs STANDARD_COOLDOWN (1h)
#   discord    -> trophies/services/discord_roles.py, granted off premium_tier
#   mark       -> `.pp-supname`/`.pp-supstar` (the successor pair; site-wide wiring pending the
#                 Profile tier denorm) -- `.legendary-title` is LEGACY and being removed
#   beta       -> challenge_service.creation_is_open_to / CHALLENGES_BETA_MEMBERS_ONLY (members-first starts;
#                 off since the Challenges public release, kept for the next members-first feature)
#   optimizer  -> challenges/services/allowance.py: FREE_PLAN_WINDOW (one plan a week) vs members unlimited
#   polls      -> Discord-side, like the channel: run as native Discord polls in #supporter-chat
#                 (NOT built ballots -- premium-proposal.md's no-ballot-features decision stands;
#                 a rename of the channel in Discord must rename the example here too)
# Each perk's icon tint is a stop from the SUPPORT_TIERS ramp above -- the perks ARE the giving
# register, so they wear the giving register's own palette rather than inventing hues.
# The 'everyone' side is DATA-ONLY since 2026-08-22 (the modal stopped rendering it) but it is
# NOT dead weight: the dial-invariant test reads it, and a perk whose everyone side is empty is
# a gate wearing a perk's clothes. Fill it honestly or the suite says no.
PREMIUM_PERKS = [
    {'slug': 'sync', 'colour': '#4fc4a3',
     'name': 'Faster syncing',
     'everyone': 'Manual syncs every hour',
     'member': 'Manual syncs every five minutes instead of every hour.',
     'example': "Tonight's 2am platinum, on your profile by 2:05."},
    {'slug': 'discord', 'colour': '#47b6e6',
     'name': 'Discord role and channel',
     'everyone': 'The server is open to anyone',
     'member': 'The server is open to anyone, and supporters get a role and a channel of their own.',
     'example': 'See you in #supporter-chat.'},
    {'slug': 'mark', 'colour': '#6875ee',
     'name': 'Site-wide marker',
     'everyone': 'Your name, as you earned it',
     'member': 'A supporter mark beside your name, everywhere your name appears.'},
    # asterisk -> the modal renders a * on the name and explains it once in the footer
    # ("Must be in Discord to participate").
    {'slug': 'polls', 'colour': '#a666ea', 'asterisk': True,
     'footnote': 'Must be in Discord to participate.',
     'name': 'Vote in polls',
     'everyone': 'A voice in the Discord, any day',
     'member': 'Everyone has a voice in the Discord. Yours becomes a counted vote in what gets built next, including the badge polls.',
     'example': 'Which badge series gets artwork next.'},
    {'slug': 'beta', 'colour': '#e55dd9',
     'name': 'Beta access',
     'everyone': 'Everything, when it ships',
     'member': 'Try upcoming features while they are still taking shape, before anyone else.',
     'example': 'Members started Challenges before anyone else.'},
    {'slug': 'optimizer', 'colour': '#f56a9e',
     'name': 'Unlimited optimizer plans',
     'everyone': 'One Challenge Optimizer plan a week',
     'member': 'Plan your A-Z and Job Coverage runs as often as you like, instead of once a week.',
     'example': 'A fresh plan every time a new game catches your eye.'},
]

# Stripe Product ID Mappings
# Maps subscription tiers to their Stripe product IDs for both test and live modes
# ONE product per ladder level with TWO prices hanging off it. That shape is load-bearing: webhook
# tier recovery is a PRODUCT-id reverse lookup (`get_tier_from_product_id` scans this map), so a
# product-per-level keeps recovery interval-free -- six new entries here and zero code change there.
# Ladder ids are EMPTY until `bootstrap_support_skus` creates them and prints the block to paste.
#
# ⚠ LIVE ladder ids must not exist before the rebuild cutover: webhooks fan out to every registered
# endpoint, and prod's `main` build treats an unknown product as deactivate-worthy. See the plan's
# prod-safety note and docs/guides/support-skus.md.
STRIPE_PRODUCTS = {
    'test': {
        'premium_monthly': 'prod_ThqljWr4cvnFFF',
        'premium_yearly': 'prod_ThqpPjDyERnoaF',
        'supporter': 'prod_ThquYbJOcBn65m',
        'backer': 'prod_V735ZqzcE781QL',
        'contributor': 'prod_V735eFgQ8FlRRp',
        'patron': 'prod_V735dER1GhMN4k',
        'sponsor': 'prod_V735yGDzlgyevW',
        'benefactor': 'prod_V735rQrsUjmWux',
        'cornerstone': 'prod_V735Ci5LGofsJY',
    },
    'live': {
        'premium_monthly': 'prod_ThsI3EuCssYlTT',
        'premium_yearly': 'prod_ThsIi3Xd8fY2Hk',
        'supporter': 'prod_ThtYQAPoY5pSCN',
        # Ladder products, filled at cutover (2026-09-02). These are what webhook tier recovery
        # resolves a ladder purchase through -- missing them DEACTIVATES the buyer, which is why
        # the products block is pasted alongside the prices rather than treated as optional.
        'backer': 'prod_VBXPWkb3Jskd2F',
        'contributor': 'prod_VBXPFeg5C4v2TG',
        'patron': 'prod_VBXPpiOcSMFvxJ',
        'sponsor': 'prod_VBXPWQ9PVmpRpN',
        'benefactor': 'prod_VBXPUM3D2h0Vp9',
        'cornerstone': 'prod_VBXPD7KWDyF4j9',
    }
}

# Stripe Price ID Mappings -- LEGACY TIERS ONLY, deliberately.
# `get_prices_from_stripe` raises on ONE missing id and `_prices()` then returns {} for everything,
# which would blank the legacy support band the moment a ladder price was unsynced. Ladder prices
# live in STRIPE_LADDER_PRICES below and resolve through their own helper.
STRIPE_PRICES = {
    'test': {
        'premium_monthly': 'price_1SkSXpR5jhcbjB32BA08Bv0o',
        'premium_yearly': 'price_1SkSY0R5jhcbjB327fYUtaJN',
        'supporter': 'price_1SkTlHR5jhcbjB32zjcM2I4P',
    },
    'live': {
        'premium_monthly': 'price_1SkR3wR5jhcbjB32vEaltpEJ',
        'premium_yearly': 'price_1SkR7jR5jhcbjB32BmKo4iQQ',
        'supporter': 'price_1SkRCuR5jhcbjB32yBFBm1h3',
    }
}

# The ladder's twelve Stripe prices: {mode: {slug: {interval: price_id}}}. Filled by
# `bootstrap_support_skus` (which also syncs them into djstripe -- checkout does
# `Price.objects.get`, so an unsynced id 500s the moment the placeholder flag flips).
STRIPE_LADDER_PRICES = {
    'test': {
        'backer': {'monthly': 'price_1U6ozjR5jhcbjB32vStaZGFu', 'yearly': 'price_1U6ozjR5jhcbjB32OrSMYweY'},
        'contributor': {'monthly': 'price_1U6ozjR5jhcbjB32pGR5QfTE', 'yearly': 'price_1U6ozjR5jhcbjB32Sl7gZ63E'},
        'patron': {'monthly': 'price_1U6ozkR5jhcbjB32SG0QxrP5', 'yearly': 'price_1U6ozkR5jhcbjB32rstksVZ5'},
        'sponsor': {'monthly': 'price_1U6ozkR5jhcbjB32ifOJlGei', 'yearly': 'price_1U6ozkR5jhcbjB3205hXP412'},
        'benefactor': {'monthly': 'price_1U6ozlR5jhcbjB320zizoLjt', 'yearly': 'price_1U6ozlR5jhcbjB32b9FE2O1Q'},
        'cornerstone': {'monthly': 'price_1U6ozlR5jhcbjB32MBfED7X1', 'yearly': 'price_1U6ozlR5jhcbjB32RimP8LHD'},
    },
    # FILLED AT CUTOVER (2026-09-02) by `bootstrap_support_skus --live-ok`, which is the only thing
    # that should ever write these. Hand-editing an id here points real money at the wrong object.
    'live': {
        'backer': {'monthly': 'price_1UBAL0R5jhcbjB32tKqJIp8w', 'yearly': 'price_1UBAL1R5jhcbjB32ammgbNyH'},
        'contributor': {'monthly': 'price_1UBAL1R5jhcbjB32s8Rbs5wl', 'yearly': 'price_1UBAL1R5jhcbjB326SnCPZOe'},
        'patron': {'monthly': 'price_1UBAL2R5jhcbjB32BADg5nCR', 'yearly': 'price_1UBAL2R5jhcbjB32SYcdjZWN'},
        'sponsor': {'monthly': 'price_1UBAL2R5jhcbjB328euUrX4G', 'yearly': 'price_1UBAL2R5jhcbjB32MoTNGPtu'},
        'benefactor': {'monthly': 'price_1UBAL3R5jhcbjB32eRguoNfp', 'yearly': 'price_1UBAL3R5jhcbjB327XHYJ18h'},
        'cornerstone': {'monthly': 'price_1UBAL3R5jhcbjB32ykZ2MAqf', 'yearly': 'price_1UBAL3R5jhcbjB32NgUdYsN0'},
    },
}

# The ladder's twelve PayPal plans, same shape (PayPal plans are per-interval, so twelve of them;
# the flat reverse map below collapses the interval back out, which is fine -- the tier IS the slug).
PAYPAL_LADDER_PLANS = {
    'sandbox': {
        'backer': {'monthly': 'P-23W906671W757821JNKEB34Y', 'yearly': 'P-76U879239G148313LNKEB34Y'},
        'contributor': {'monthly': 'P-4PN39583R75130028NKEB35I', 'yearly': 'P-1PB32711DL985164FNKEB35I'},
        'patron': {'monthly': 'P-20E18527BJ007815VNKEB35Y', 'yearly': 'P-08S10938GY144830XNKEB35Y'},
        'sponsor': {'monthly': 'P-59391312V9169962DNKEB36I', 'yearly': 'P-0J052628DY755845BNKEB36I'},
        'benefactor': {'monthly': 'P-7AF02996PT9535847NKEB36Q', 'yearly': 'P-28D98899V0798471PNKEB36Y'},
        'cornerstone': {'monthly': 'P-6MD3335322577564ANKEB37I', 'yearly': 'P-3KL63947BR196261BNKEB37I'},
    },
    # Filled at cutover (2026-09-02) by `bootstrap_support_skus --live-ok`; see the Stripe note above.
    'live': {
        'backer': {'monthly': 'P-8H849335AC587393SNKL6UTQ', 'yearly': 'P-0N192164730908354NKL6UTY'},
        'contributor': {'monthly': 'P-79793714JS1782452NKL6UTY', 'yearly': 'P-7BW44869YY853705ANKL6UTY'},
        'patron': {'monthly': 'P-9TT507136J929662XNKL6UUA', 'yearly': 'P-8Y801341YS687403DNKL6UUA'},
        'sponsor': {'monthly': 'P-5FC21940S9486525BNKL6UUI', 'yearly': 'P-492507783T101823PNKL6UUI'},
        'benefactor': {'monthly': 'P-9CC069124F889550YNKL6UUQ', 'yearly': 'P-5UB067845F649605KNKL6UUQ'},
        'cornerstone': {'monthly': 'P-4DA13021Y8446910KNKL6UUY', 'yearly': 'P-8N393792NR614104PNKL6UUY'},
    },
}

# Premium tiers that grant Discord roles. All six ladder levels grant the PREMIUM role (decided
# 2026-08-20); the PLUS role belongs to the legacy `supporter` tier only.
#
# KNOWN INCONSISTENCY, accepted 2026-09-06 rather than fixed: `migrate_legacy_tiers` moves a
# `supporter` to `sponsor`, which grants PREMIUM -- and nothing takes PLUS away, because
# `activate_subscription` only ever ADDS roles and `deactivate_subscription` picks what to remove
# from `original_tier`, which is `sponsor` by then. So a migrated supporter holds both roles while
# subscribed and keeps PLUS after they churn. Sweeping Discord by hand is the remedy; the deploy
# checklist carries it.
PREMIUM_DISCORD_ROLE_TIERS = ['premium_monthly', 'premium_yearly',
                              'backer', 'contributor', 'patron',
                              'sponsor', 'benefactor', 'cornerstone']
SUPPORTER_DISCORD_ROLE_TIERS = ['supporter']

# Premium tiers that actually grant premium features. Every live tier does; the list is kept separate
# from PREMIUM_TIER_CHOICES because the two answer different questions (what can be bought vs. what
# unlocks features), and a future non-feature tier would diverge them again.
ACTIVE_PREMIUM_TIERS = ['premium_monthly', 'premium_yearly', 'supporter',
                        'backer', 'contributor', 'patron',
                        'sponsor', 'benefactor', 'cornerstone']

# PayPal Plan ID Mappings
# Maps subscription tiers to their PayPal plan IDs for both sandbox and live modes.
# Create Products and Plans in the PayPal Developer Dashboard, then paste IDs here.
PAYPAL_PLANS = {
    'sandbox': {
        'premium_monthly': '',
        'premium_yearly': '',
        'supporter': '',
    },
    'live': {
        'premium_monthly': 'P-6FE79903U4175840ENGLBP2A',
        'premium_yearly': 'P-3SY42188DC612830VNGLBQMY',
        'supporter': 'P-5PM309711C131563TNGLBQ3Q',
    }
}

# Reverse lookup: PayPal plan ID -> tier name (built at import time for O(1) webhooks).
# Walks the legacy flat map AND the nested ladder map; the ladder's two intervals collapse to one
# slug, which is exactly right -- `premium_tier` stores the slug and the interval stays a billing
# detail on the processor.
PAYPAL_PLAN_TO_TIER = {}
for _mode_plans in PAYPAL_PLANS.values():
    for _tier, _plan_id in _mode_plans.items():
        if _plan_id:
            PAYPAL_PLAN_TO_TIER[_plan_id] = _tier
for _mode_plans in PAYPAL_LADDER_PLANS.values():
    for _tier, _intervals in _mode_plans.items():
        for _plan_id in _intervals.values():
            if _plan_id:
                PAYPAL_PLAN_TO_TIER[_plan_id] = _tier

# LEGACY PAYPAL ADOPTION (2026-09-06): the two legacy PayPal plans now READ AS `backer`.
#
# Legacy STRIPE subscribers were migrated properly, by swapping the subscription onto the real
# ladder price ($3.99 -> $4.00 monthly, $39.99 -> $40.00 yearly, a penny either way). PayPal cannot
# be migrated that way: its revise endpoint requires the SUBSCRIBER to log in and re-approve
# whenever the billing amount changes, so it is not something we can do on their behalf, and
# cancel-and-resubscribe would fire the farewell email, drop the Discord role and risk losing a
# paying member outright -- over one cent. So the legacy PayPal holders keep their plan and their
# price, and the plan is simply read as Backer from here on.
#
# THIS MAP IS A DRIFT GUARD and that is the whole reason it exists. Nothing in the PayPal path
# re-derives a tier on its own: PAYMENT.SALE.COMPLETED only sends an email, and the audit command's
# PayPal arm checks presence and expiry but never the plan. The one exception is
# BILLING.SUBSCRIPTION.ACTIVATED, which fires on re-activation after a suspension and would
# otherwise hand these users their legacy slug back.
#
# The INTERVAL rides along because `describe_billing` needs it: after adoption the slug is `backer`,
# which cannot tell monthly from yearly, and keying that lookup on `premium_tier` (as it used to)
# silently drops the billing line off the membership page.
#
# WARNING: do NOT clean these two entries up with the rest of the legacy layer, and do not
# deactivate the plans on PayPal. Unlike the legacy Stripe products (archivable once the swap is
# verified), these name LIVE subscriptions. They go when the last holder churns, not before.
# Ids are DERIVED from PAYPAL_PLANS above rather than restated: a live billing identifier written
# twice is a live billing identifier that can drift, and the warning above tells you never to tidy
# either copy. Same reasoning as PAYPAL_PLAN_TO_TIER itself, which walks the existing maps.
#
# The legacy `supporter` plan is deliberately ABSENT: confirmed by hand on 2026-09-06 that every
# `supporter` holder is on Stripe, so they migrate through the price swap. That is an operator
# observation with no code behind it, so `migrate_legacy_tiers` REFUSES to adopt any PayPal row
# whose plan it cannot read back from PayPal, rather than trusting the headcount -- an unadopted
# plan would drift back to `supporter` on its next re-activation.
LEGACY_PLAN_ADOPTION = {
    PAYPAL_PLANS['live']['premium_monthly']: ('backer', 'monthly'),   # $3.99/mo
    PAYPAL_PLANS['live']['premium_yearly']: ('backer', 'yearly'),     # $39.99/yr
}
# ORDER MATTERS: this deliberately OVERRIDES the PAYPAL_PLANS-derived entries written by the loops
# above, so those two ids no longer round-trip PAYPAL_PLANS. That override IS the drift guard.
PAYPAL_PLAN_TO_TIER.update({_pid: _slug for _pid, (_slug, _iv) in LEGACY_PLAN_ADOPTION.items()})

# PayPal plan ID -> how long one payment lasts ('month' | 'year'). The tier cannot answer this, because the
# two intervals share a slug. The legacy `supporter` plan was only ever sold monthly.
PAYPAL_PLAN_CYCLE = {
    _pid: 'year' if _interval == 'yearly' else 'month'
    for _mode_plans in PAYPAL_LADDER_PLANS.values()
    for _intervals in _mode_plans.values()
    for _interval, _pid in _intervals.items() if _pid
}
PAYPAL_PLAN_CYCLE.update({
    _pid: 'year' if _tier == 'premium_yearly' else 'month'
    for _mode_plans in PAYPAL_PLANS.values()
    for _tier, _pid in _mode_plans.items() if _pid
})

# Our interval key -> the word Stripe and the display layer use.
# `bootstrap_support_skus.INTERVALS` is the fuller table that adds PayPal's spelling.
INTERVAL_TO_STRIPE = {'monthly': 'month', 'yearly': 'year'}

# Derived conveniences for the checkout path.
LADDER_SLUGS = [t['slug'] for t in SUPPORT_TIERS]

# THE SERVICE MARKS (decided 2026-08-22): staff and moderators carry a mark in exactly the way
# supporters do -- name in the mark's colour plus a glyph -- but from a THIRD register. Giving is
# stars on the cool ramp; earning is the trophy metals; SERVICE is these two: the wrench for the
# people who build the site (crimson -- no other surface uses a red) and the shield for the
# people who guard it (amber (2026-08-23: was a spring green that sat beside backer teal at glyph size) so it can never blur with Backer's teal
# at 11px). PRECEDENCE: staff > mod > supporter level -- one mark per name, the highest wins.
# The colour-distance test covers these against the whole giving ramp.
SERVICE_MARKS = {
    'staff': {'label': 'Staff', 'colour': '#e0564f'},
    'mod': {'label': 'Moderator', 'colour': '#ff9d45'},   # amber: off the supporter ramp (teal->pink) AND off staff crimson; was a green that sat next to backer teal
}

# GRANDFATHERED PRESENTATION (decided 2026-08-21): legacy subscribers keep their tier slugs
# untouched but WEAR the ladder level nearest their price -- colour, stars, level name -- on the
# Credits wall and anywhere else supporter identity renders. The mapping is by price proximity, so
# if a legacy price ever changes on the processor side, revisit the target here.
#
# NO LONGER PRESENTATION ONLY (2026-09-06). This started as a display map that nothing read for
# billing. `migrate_legacy_tiers` now reads it to decide which live Stripe price a paying member is
# repriced onto, which makes it a BILLING map, pinned by `test_the_legacy_targets_are_exactly_these`.
# Changing an entry here now moves real money.
LEGACY_TIER_LEVEL_MAP = {
    'premium_monthly': 'backer',
    'premium_yearly': 'backer',
    'supporter': 'sponsor',   # legacy Supporter was $20/mo, an exact match on Sponsor
}

# THE MIGRATION TARGET is this map, unchanged: `migrate_legacy_tiers` reads the target slug straight
# from it, because the migration is precisely "become the level you already wear".
#
# There is deliberately NO companion map of billing intervals. One existed briefly and was wrong in
# principle: it hardcoded `supporter -> monthly`, so a legacy row whose real Stripe price recurred
# yearly would have been swapped onto a MONTHLY Sponsor price -- and Stripe resets the billing anchor
# on an interval change and invoices immediately, which `proration_behavior='none'` does not prevent.
# The command reads each subscriber's interval off their live price instead.
#
# A pleasant consequence of the "become what you wear" identity: `Profile.display_mark` does not
# change for a single migrated user. `worn_supporter_level` already collapses `premium_monthly` onto
# `backer`, so the supporter wall, the leaderboards and every name on the site render identically
# before and after. The user-visible change is the level NAME (see `worn_level_dict`: legacy holders
# showed "Premium Yearly" in Backer colours and are now plain Backers).

# The certainty tiers themselves: (key, display name, subline). ONE source -- the page's
# sections, the storefront band's teaser and the tests all derive from this, so adding a tier is
# one edit here plus its features below (a tier missing from this list simply cannot render,
# and the well-formed test fails on any feature pointing at an unknown tier).
ROADMAP_TIERS = [
    ('works', 'In the works', 'Actively being built, right now.'),
    ('next', 'Up next', 'Committed. We would rather do these properly than quickly.'),
    ('wishlist', 'The wishlist', 'Dreams. No promises here, just direction.'),
]

# THE FORWARD LIST for /support/roadmap/: individual upcoming features, tiered by CERTAINTY,
# not time -- 'works' is actively being built, 'next' is committed direction, 'wishlist' is
# openly-labelled dreams (the no-promises rule turned into UX: dreams get to be on the page
# BECAUSE they are marked as dreams). Content rules: no dates, no counts, ever. The storefront
# band compresses this same list (tier name + first few feature names), so both surfaces tell
# one story from one constant.
ROADMAP_FEATURES = [
    {'key': 'quests', 'tier': 'works',
     'name': 'Quests and streaks',
     'blurb': 'New reasons to hunt today, and tomorrow, and the day after.'},
    {'key': 'badges', 'tier': 'works',
     'name': 'A much bigger badge library',
     'blurb': 'More series, more art, more things genuinely worth collecting.'},
    {'key': 'economy', 'tier': 'works',
     'name': 'Somewhere to spend it',
     'blurb': 'Things worth earning, and a place where earning them pays off.'},
    {'key': 'stats', 'tier': 'next',
     'name': 'My Stats, as an engine',
     'blurb': 'A proper insight engine rather than a page full of numbers.'},
    {'key': 'notifications', 'tier': 'next',
     'name': 'Notifications return',
     'blurb': 'Quieter, smarter, and actually worth opening.'},
    {'key': 'showcases', 'tier': 'next',
     'name': 'Profile showcases',
     'blurb': 'Your profile, arranged your way, showing off what you choose.'},
    {'key': 'mobile', 'tier': 'wishlist',
     'name': 'Platinum Pursuit in your pocket',
     'blurb': 'The hunt should not stop when you stand up.'},
    {'key': 'platforms', 'tier': 'wishlist',
     'name': 'Beyond PlayStation',
     'blurb': 'Xbox, Steam, RetroAchievements: the whole landscape, one pursuit.'},
    {'key': 'customization', 'tier': 'wishlist',
     'name': 'Deeper customization',
     'blurb': 'More ways to make your corner of the site feel like yours.'},
]

