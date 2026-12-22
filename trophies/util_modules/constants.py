"""
Constants and configuration values for the trophies app.

This module centralizes all magic numbers, platform lists, region codes,
and other constants used throughout the application.
"""

# Platform definitions
MODERN_PLATFORMS = ['PS5', 'PS4']
ALL_PLATFORMS = MODERN_PLATFORMS + ['PS3', 'PSVITA', 'PSVR', 'PSVR2']
TITLE_STATS_SUPPORTED_PLATFORMS = MODERN_PLATFORMS
PREFERRED_MEDIA_PLATFORMS = ['PS5']

# Platform recency priority: newest first. Used when a Concept has multiple
# Games and we need to pick one canonical representative (e.g. for IGDB
# search input selection where we want the most recent release's title).
PLATFORM_PRIORITY_ORDER = ['PS5', 'PS4', 'PS3', 'PSVITA', 'PSP', 'PS2', 'PS1']
_PLATFORM_PRIORITY_RANK = {p: i for i, p in enumerate(PLATFORM_PRIORITY_ORDER)}
_PLATFORM_PRIORITY_FALLBACK = len(PLATFORM_PRIORITY_ORDER)


def platform_priority_rank(title_platform):
    """Return the PRIORITY rank of a game's newest platform. Lower = higher priority.

    The priority-order twin of `platform_display_rank` below, and the same contract: a multi-platform
    game (PS4+PS5 cross-buy) ranks by its NEWEST entry, and unknown platforms fall to the bottom.

    `title_platform` is a `JSONField(default=list)` -- a LIST, always, even for a single-platform
    game. That is the whole reason this lives here. Three private copies of this loop already existed
    (`concept_split_service._platform_rank`, a closure inside `igdb_service`, and the DB-side
    `_platform_priority_case` in `game_page_views`), a fourth was written for the list covers, and
    the fourth was the one that forgot and did `RANK.get(game.title_platform)` -- a dict lookup on a
    list, which is `TypeError: unhashable type: 'list'` on every real row. It 500'd four surfaces.

    Converging the other three is a separate change; this is the shared home when that happens.
    """
    if not title_platform:
        return _PLATFORM_PRIORITY_FALLBACK
    return min(
        (_PLATFORM_PRIORITY_RANK.get(p, _PLATFORM_PRIORITY_FALLBACK) for p in title_platform),
        default=_PLATFORM_PRIORITY_FALLBACK,
    )

# Platform display order for game lists (badge stages, future browse sorts).
# Newest first, with VR cohorts grouped between PS4 and PS3.
PLATFORM_DISPLAY_ORDER = ['PS5', 'PS4', 'PSVR2', 'PSVR', 'PS3', 'PSVITA']
_PLATFORM_DISPLAY_RANK = {p: i for i, p in enumerate(PLATFORM_DISPLAY_ORDER)}
_PLATFORM_DISPLAY_FALLBACK = len(PLATFORM_DISPLAY_ORDER)


def platform_display_rank(title_platform):
    """Return the display rank of a game's newest supported platform.

    Multi-platform games (e.g. PS4+PS5 cross-buy) sort by their newest entry.
    Lower rank = newer / shown first. Unknown platforms fall to the bottom.
    """
    if not title_platform:
        return _PLATFORM_DISPLAY_FALLBACK
    return min(
        (_PLATFORM_DISPLAY_RANK.get(p, _PLATFORM_DISPLAY_FALLBACK) for p in title_platform),
        default=_PLATFORM_DISPLAY_FALLBACK,
    )


def ordered_platform_union(platform_lists):
    """The de-duplicated union of several games' title_platform lists, in display order.

    DISPLAY order first (PS5, PS4, PSVR2, PSVR, PS3, PSVITA), then any PRIORITY-order
    platforms display order omits (PSP, PS2, PS1 legacy tails), then unknown stragglers
    alphabetically -- deterministic whatever PSN sends. Extracted verbatim from
    GamePageView.get_context_data when Browse Games condensed to one card per page
    identity and needed the SAME union per card (the two surfaces must never disagree
    about a game's platform set).
    """
    seen = {p for platforms in platform_lists for p in (platforms or [])}
    display_rank = list(PLATFORM_DISPLAY_ORDER) + [
        p for p in PLATFORM_PRIORITY_ORDER if p not in PLATFORM_DISPLAY_ORDER
    ]
    return [p for p in display_rank if p in seen] + sorted(p for p in seen if p not in display_rank)

# Title ID blacklist - Games with known issues or duplicates
TITLE_ID_BLACKLIST = [
    'CUSA05214_00', 'CUSA01015_00', 'CUSA00129_00', 'CUSA00131_00',
    'CUSA05365_00', 'PPSA01650_00', 'PPSA02038_00', 'PPSA01614_00',
    'PPSA01604_00', 'PPSA01665_00',
]

# Special accounts for search/development
SEARCH_ACCOUNT_IDS = ['7532533859249281768']

# All recognized regions, in display order (a list's `Game.region` is stored in this order).
REGIONS = ['NA', 'EU', 'JP', 'AS', 'KR', 'CN']

# 2-letter PSN content-id prefix -> region. A prefix names the account a product is PUBLISHED under,
# not where it is sold (a worldwide `HP` product is in the US store too), so this is only the fallback
# when no storefront sells a title ID. `KP` is Korea; `IP` (Sony worldwide/system titles, and the old
# "unknown" placeholder) names no region. See docs/architecture/trophy-list-regions.md.
PREFIX_REGIONS = {
    'UP': 'NA', 'UB': 'NA', 'US': 'NA', 'UT': 'NA',
    'EP': 'EU', 'EB': 'EU',
    'JP': 'JP', 'JA': 'JP', 'JB': 'JP',
    'HP': 'AS', 'HA': 'AS', 'HB': 'AS', 'HT': 'AS',
    'KP': 'KR', 'KR': 'KR',
    'CN': 'CN',
}

# The storefronts asked whether they sell a title ID: (country, language, region it stands for). TW
# and SG answer exactly like HK (probed 2026-10-23), so HK speaks for AS. CN sells its own title IDs.
STOREFRONTS = [
    ('US', 'en-US', 'NA'),
    ('GB', 'en-GB', 'EU'),
    ('JP', 'ja-JP', 'JP'),
    ('HK', 'en-HK', 'AS'),
    ('KR', 'ko-KR', 'KR'),
    ('CN', 'zh-Hans-CN', 'CN'),
]

# Badge XP values
BRONZE_STAGE_XP = 250  # XP per concept completed at Bronze tier
SILVER_STAGE_XP = 75   # XP per concept completed at Silver tier
GOLD_STAGE_XP = 250    # XP per concept completed at Gold tier
PLAT_STAGE_XP = 75     # XP per concept completed at Platinum tier
BADGE_TIER_XP = 3000   # XP awarded for completing a full badge tier

# Contract (job/element) XP -- starter values; calibrate on real data (open thread).
# Every Contract pays the same global total T, split evenly among its jobs, across two
# tiers: Platinum (the bulk) then 100% (the bonus). No-platinum games pay the FULL T at 100%.
CONTRACT_XP_TOTAL = 6000        # global base T per Contract (override via Contract.xp_total_override); 6000 splits into clean integer shares across 1-6 jobs
#: How long a Contract counts as NEW after it first goes live -- one definition behind the board's
#: Latest chip, its facet count and the card's New marker, so those three cannot disagree. Keyed on
#: Contract.went_live_at (NOT created_at: the candidate pipeline stages a contract long before staff
#: publish it).
#:
#: The Discord announcement is NOT one of them, despite an earlier comment here claiming so. It asks
#: a different question -- "have we told anyone yet" (`Contract.announced_at`) rather than "is this
#: still recent" -- and the two have no shared floor. If the webhook is misconfigured for a fortnight,
#: or a large backlog is trickled out with `--limit`, a post can legitimately announce contracts that
#: have already fallen out of this window, and its link would land on a board that excludes them.
#: `announce_contracts` therefore widens the window for its own link rather than relying on this one.
NEW_CONTRACT_WINDOW_DAYS = 14

MAX_CONTRACT_JOBS = 6          # hard cap on jobs per Contract (keeps per-job XP >= T/6 meaningful); enforced in auto-suggestion + the admin form
CONTRACT_PLATINUM_FRAC = 0.70  # share of T paid at the Platinum tier
CONTRACT_FULL_FRAC = 0.30      # share of T paid at the 100% (full-completion) tier
JOB_XP_PER_LEVEL = 3000        # FLAT, CAP-LESS curve: every job level costs this much XP (level = total_xp // K + 1). See docs/design/rebuild/xp-economy.md

#: What ONE completed Job Coverage challenge slot pays, to that slot's single job.
#:
#: It lives HERE rather than in the `challenges` app on purpose: this file is where the economy is
#: legible in one place, so that `report_xp_economy` CAN read it. An XP value hidden inside a feature
#: app is an XP value the economy audit cannot see. That command now imports this one and reports the
#: bonus separately from the contract supply (`--runs`, `--slot-xp`), because this source is bounded by
#: runs completed rather than by the catalogue -- folding it into the supply column would imply a ceiling
#: that does not exist.
#:
#: NOTE WHAT THIS NUMBER IS, because it equals `CONTRACT_XP_TOTAL` and that invites the wrong reading.
#: T is a whole contract's payout SPLIT EVENLY across its 1-6 jobs; this is the same figure aimed at
#: ONE job. So relative to what that job would normally earn from the same game it is 1x on a
#: single-job contract and up to 6x on a six-job one, and it stacks ON TOP of the contract's own
#: payout, which the hunter claims separately. Under the flat curve it is exactly two job levels every
#: time, which is the property that makes it legible to a hunter ("two levels a slot").
#:
#: A full 25-slot run therefore pays 150,000 bonus XP, i.e. 50 job levels, and Pursuer Level counts
#: every job level gained, so +50 Pursuer Levels. That is a deliberate, owner-approved amount, not an oversight -- but it is
#: the reason to model a change here with `report_xp_economy` before shipping one.
CHALLENGE_SLOT_JOB_XP = 6000

# Community Guidelines
COMMUNITY_GUIDELINES = [
    {
        "title": "Be Respectful",
        "description": "Treat all members with respect. No harassment, hate speech, personal attacks, or discriminatory language of any kind."
    },
    {
        "title": "Keep It Family-Friendly",
        "description": "Avoid NSFW content, explicit language, and mature themes. We want to maintain a welcoming environment for gamers of all ages."
    },
    {
        "title": "Stay On Topic",
        "description": "Keep discussions relevant to PlayStation gaming, trophies, and the game being discussed. Avoid off-topic conversations."
    },
    {
        "title": "No Spam or Self-Promotion",
        "description": "Don't post repetitive content, advertisements, or excessive self-promotion. Share helpful content, not spam."
    },
    {
        "title": "Use Spoiler Tags",
        "description": "Use spoiler tags ||like this|| when discussing plot points, endings, or major game revelations. Respect others' gaming experiences."
    },
    {
        "title": "Be Helpful and Constructive",
        "description": "Share tips, strategies, and advice that helps the community. Constructive criticism is welcome, but keep it respectful."
    },
    {
        "title": "Follow Platform Rules",
        "description": "Adhere to all applicable laws and PlayStation's Terms of Service. Don't share exploits, hacks, or methods to circumvent game systems."
    },
    {
        "title": "Report Don't Retaliate",
        "description": "If you see rule-breaking content, report it to moderators. Don't engage in arguments or retaliate with similar behavior."
    },
    {
        "title": "Protect Privacy",
        "description": "Don't share personal information about yourself or others. Keep PSN usernames public but respect privacy otherwise."
    }
]

# Banned Words - Comments containing these words will be automatically rejected
# Words are matched case-insensitively with word boundaries to avoid false positives
# Add variations and common misspellings as needed
BANNED_WORDS = [
    # Add your banned words here - this is just a template
    # Keep this list updated through the Django admin or database
]

# ── Genre Challenge Constants ──────────────────────────────────────────────────
# Keys are exact PSN API genre strings stored in Concept.genres (JSONField list).
# Dropped: ADULT (inappropriate), FITNESS (14 concepts), QUIZ (22), EDUCATIONAL (55), BRAIN_TRAINING (81)
# Merged: SIMULATOR -> SIMULATION, MUSIC/RHYTHM -> MUSIC_RHYTHM, PARTY -> FAMILY via GENRE_MERGE_MAP
GENRE_CHALLENGE_GENRES = (
    'ACTION',
    'ADVENTURE',
    'ARCADE',
    'CASUAL',
    'FAMILY',
    'FIGHTING',
    'HORROR',
    'MUSIC_RHYTHM',
    'PUZZLE',
    'RACING',
    'ROLE_PLAYING_GAMES',
    'SHOOTER',
    'SIMULATION',
    'SPORTS',
    'STRATEGY',
    'UNIQUE',
)

GENRE_DISPLAY_NAMES = {
    'ACTION': 'Action',
    'ADVENTURE': 'Adventure',
    'ARCADE': 'Arcade',
    'CASUAL': 'Casual',
    'FAMILY': 'Family',
    'FIGHTING': 'Fighting',
    'HORROR': 'Horror',
    'MUSIC_RHYTHM': 'Music / Rhythm',
    'PUZZLE': 'Puzzle',
    'RACING': 'Racing',
    'ROLE_PLAYING_GAMES': 'RPG',
    'SHOOTER': 'Shooter',
    'SIMULATION': 'Simulation',
    'SPORTS': 'Sports',
    'STRATEGY': 'Strategy',
    'UNIQUE': 'Unique',
}

# Maps raw PSN genre tags to curated genre keys (e.g. SIMULATOR -> SIMULATION)
GENRE_MERGE_MAP = {
    'SIMULATOR': 'SIMULATION',
    'MUSIC/RHYTHM': 'MUSIC_RHYTHM',
    'PARTY': 'FAMILY',
}

# ── Subgenre Bonus Tracker Constants ───────────────────────────────────────────
# Curated subgenres collected automatically from assigned concepts.
# Dropped: N/A (meaningless), MMORPG (26 concepts)
# Merged: see SUBGENRE_MERGE_MAP below
GENRE_CHALLENGE_SUBGENRES = (
    'ART/EXPERIMENTAL',
    'BEAT_EM_UP',
    'BOARD_GAME',
    'CARD_GAME',
    "CHILDREN'S",
    'COMBAT',
    'DEVELOPMENT',
    'DUNGEON_CRAWLER',
    'EPIC',
    'FANTASY',
    'FIGHTING',
    'FIRST_PERSON_SHOOTER',
    'FLIGHT',
    'GRAPHIC_ADVENTURE',
    'HACK_AND_SLASH',
    'MAZE',
    'MYSTERY',
    'PHYSICS_GAME',
    'PINBALL',
    'PLATFORMER',
    'REAL_TIME_STRATEGY',
    'RUN_AND_GUN',
    'SHOOT_EM_UP',
    'SHOWTIME',
    'STEALTH',
    'STRATEGY_RPG',
    'TACTICAL',
    'TEAM_SPORTS',
    'TEXT_ADVENTURE',
    'THIRD_PERSON_SHOOTER',
    'TOWER_DEFENSE',
    'TURN_BASED_STRATEGY',
    'VEHICULAR_COMBAT',
)

SUBGENRE_DISPLAY_NAMES = {
    'ART/EXPERIMENTAL': 'Art / Experimental',
    'BEAT_EM_UP': "Beat 'Em Up",
    'BOARD_GAME': 'Board Game',
    'CARD_GAME': 'Card Game',
    "CHILDREN'S": "Children's",
    'COMBAT': 'Combat',
    'DEVELOPMENT': 'Development',
    'DUNGEON_CRAWLER': 'Dungeon Crawler',
    'EPIC': 'Epic',
    'FANTASY': 'Fantasy',
    'FIGHTING': 'Fighting',
    'FIRST_PERSON_SHOOTER': 'FPS',
    'FLIGHT': 'Flight',
    'GRAPHIC_ADVENTURE': 'Graphic Adventure',
    'HACK_AND_SLASH': 'Hack & Slash',
    'MAZE': 'Maze',
    'MYSTERY': 'Mystery',
    'PHYSICS_GAME': 'Physics',
    'PINBALL': 'Pinball',
    'PLATFORMER': 'Platformer',
    'REAL_TIME_STRATEGY': 'RTS',
    'RUN_AND_GUN': 'Run & Gun',
    'SHOOT_EM_UP': "Shoot 'Em Up",
    'SHOWTIME': 'Showtime',
    'STEALTH': 'Stealth',
    'STRATEGY_RPG': 'Strategy RPG',
    'TACTICAL': 'Tactical',
    'TEAM_SPORTS': 'Team Sports',
    'TEXT_ADVENTURE': 'Text Adventure',
    'THIRD_PERSON_SHOOTER': 'Third Person Shooter',
    'TOWER_DEFENSE': 'Tower Defense',
    'TURN_BASED_STRATEGY': 'Turn-Based Strategy',
    'VEHICULAR_COMBAT': 'Vehicular Combat',
}

# Maps raw PSN subgenre strings to curated subgenre keys
SUBGENRE_MERGE_MAP = {
    '2D_FIGHTING': 'FIGHTING',
    '3D_FIGHTING': 'FIGHTING',
    'TEAM_FIGHTING': 'FIGHTING',
    'FLIGHT_COMBAT': 'FLIGHT',
    'FLIGHT_SIMULATION': 'FLIGHT',
    'DANCE': 'SHOWTIME',
    'GAME_SHOW': 'SHOWTIME',
    'TRIVIA/QUIZ': 'SHOWTIME',
    'SOCCER': 'TEAM_SPORTS',
    'FOOTBALL': 'TEAM_SPORTS',
    'BASKETBALL': 'TEAM_SPORTS',
    'BASEBALL': 'TEAM_SPORTS',
    'HOCKEY': 'TEAM_SPORTS',
    'STRATEGY_ROLE_PLAYING_GAME': 'STRATEGY_RPG',
}

# Precomputed set for fast lookup during subgenre resolution
_GENRE_CHALLENGE_SUBGENRES_SET = frozenset(GENRE_CHALLENGE_SUBGENRES)

#: Concept and game id prefix of the career demo data (`seed_career_demo`). The catalogue delete guard's DEMO
#: exemption deletes only concepts carrying it (trophies/services/concept_merge.py).
DEMO_NP = 'DEMO'
