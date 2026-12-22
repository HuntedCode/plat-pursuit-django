import itertools
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone as dt_timezone
from difflib import SequenceMatcher

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.utils.text import slugify

from trophies.models import Company, ConceptCompany, IGDBMatch
from trophies.services.catalogue_locks import LockOrderError, locks_held
from trophies.util_modules.cache import redis_client

logger = logging.getLogger('psn_api')

# PlayStation platform IDs in IGDB
PS_PLATFORM_IDS = (7, 8, 9, 38, 46, 48, 165, 167, 390)
PS_PLATFORM_FILTER = ','.join(str(p) for p in PS_PLATFORM_IDS)

# IGDB platform ID -> human-readable name (PlayStation + common others)
IGDB_PLATFORM_NAMES = {
    7: 'PS1', 8: 'PS2', 9: 'PS3', 38: 'PSP', 46: 'Vita',
    48: 'PS4', 165: 'PSVR', 167: 'PS5', 390: 'PSVR2',
    6: 'PC', 14: 'Mac', 3: 'Linux',
    49: 'Xbox One', 169: 'Xbox Series',
    130: 'Switch', 41: 'Wii U',
    34: 'Android', 39: 'iOS',
}

# PlatPursuit platform string -> IGDB platform ID (reverse of IGDB_PLATFORM_NAMES)
PLAT_TO_IGDB_ID = {
    'PS1': 7, 'PS2': 8, 'PS3': 9, 'PSP': 38, 'PSVITA': 46,
    'PS4': 48, 'PSVR': 165, 'PS5': 167, 'PSVR2': 390,
}

# IGDB VR platform -> host PlayStation platform it runs on.
# PSN never reports PSVR/PSVR2 (Sony only exposes the host platform), but
# IGDB regularly lists VR titles as PSVR/PSVR2 only. Used during platform
# overlap to treat an IGDB VR platform as implying its host hardware so
# fresh PS4/PS5 concepts can still match VR-only IGDB entries.
VR_HOST_PLATFORM = {
    165: 48,   # PSVR  -> PS4
    390: 167,  # PSVR2 -> PS5
}

# IGDB external game category for PlayStation Store
PLAYSTATION_STORE_CATEGORY = 36

# IGDB release_date_status enum. Tracks the stage a release_dates entry
# represents. We persist the id (small int) rather than the name so the
# semantic stays stable even if IGDB renames a status.
IGDB_RELEASE_STATUS_RELEASE = 1
IGDB_RELEASE_STATUS_NAMES = {
    1: 'Release',
    2: 'Alpha',
    3: 'Beta',
    4: 'Early Access',
    5: 'Offline',
    6: 'Cancelled',
    7: 'Rumored',
    8: 'Delayed',
}

# IGDB region enum used on release_dates entries. 8=Worldwide is the
# common case; the named regions appear when a publisher explicitly
# tracks regional launches (Atlus JP titles, e.g.).
IGDB_REGION_NAMES = {
    1: 'Europe',
    2: 'North America',
    3: 'Australia',
    4: 'New Zealand',
    5: 'Japan',
    6: 'China',
    7: 'Asia',
    8: 'Worldwide',
}

# Website category mapping for external_urls
WEBSITE_CATEGORIES = {
    1: 'official',
    2: 'wikia',
    3: 'wikipedia',
    4: 'facebook',
    5: 'twitter',
    6: 'twitch',
    8: 'instagram',
    9: 'youtube',
    13: 'steam',
    14: 'reddit',
    15: 'itch',
    16: 'epicgames',
    17: 'gog',
    18: 'discord',
}

# Fields we request from IGDB for each game.
#
# Deprecated-but-retained for transition (IGDB still returns them on older
# entries, omits them on newer): `category`, `status`, `external_games.category`.
# Their replacements (`game_type`, `game_status`, `external_games.game_release_format`)
# are reference types, so we expand with .* to get the full {id, name} object.
GAME_FIELDS = (
    'name, slug, summary, storyline, url, '
    'category, game_type.*, status, game_status.*, '
    'first_release_date, rating, aggregated_rating, '
    'cover.image_id, '
    'genres.name, genres.slug, '
    'themes.name, themes.slug, '
    'keywords.name, keywords.slug, '
    'game_modes.name, player_perspectives.name, '
    'game_engines.name, game_engines.slug, '
    'game_engines.description, '
    'game_engines.logo.image_id, '
    'game_engines.companies, '
    'involved_companies.company.name, '
    'involved_companies.company.slug, '
    'involved_companies.company.description, '
    'involved_companies.company.country, '
    'involved_companies.company.logo.image_id, '
    'involved_companies.company.parent.id, '
    'involved_companies.company.parent.name, '
    'involved_companies.company.parent.slug, '
    'involved_companies.company.company_size, '
    'involved_companies.company.start_date, '
    'involved_companies.company.change_date, '
    'involved_companies.company.changed_company_id, '
    'involved_companies.developer, '
    'involved_companies.publisher, '
    'involved_companies.porting, '
    'involved_companies.supporting, '
    'franchise.id, franchise.name, '
    'franchises.id, franchises.name, collections.id, collections.name, '
    'alternative_names.name, alternative_names.comment, '
    'game_localizations.name, game_localizations.region, '
    'external_games.uid, external_games.category, '
    'external_games.external_game_source.*, external_games.game_release_format.*, '
    'websites.url, websites.category, '
    'platforms, '
    'release_dates.date, release_dates.platform, release_dates.region, '
    'release_dates.status.id, release_dates.status.name, '
    'similar_games, '
    'bundles, '
    'parent_game.id, parent_game.name, parent_game.slug, '
    'version_parent.id, version_parent.name, version_parent.slug, '
    'version_title, '
    'screenshots.image_id, artworks.image_id, videos.video_id'
)


# IGDB game_type/category IDs that represent "not a full standalone game":
# DLC (1), Expansion (2), Mod (5), Season (7), Update (14). Used by
# _calculate_confidence to apply a scoring penalty. Remaster (9), Remake (8),
# Port (11), Standalone Expansion (4), Episode (6), Expanded Game (10), and
# Fork (12) are intentionally NOT in this set — they're full standalone games
# with their own trophy lists. Bundle (3) and Pack (13) are handled via the
# is_likely_compilation flag, not this penalty.
_ADDON_CATEGORY_IDS = frozenset({1, 2, 5, 7, 14})


# Japanese rendaku (sequential voicing): when two morphemes compound, the
# initial consonant of the second morpheme often voices. "kami" → "gami"
# in "hayari+kami" → "hayarigami". Applied in Strategy 8 to generate a
# compact-voiced variant alongside the unvoiced compact, since IGDB's
# search keyword doesn't tolerate single-char edits (verified: "hayarikami"
# returns 0 but "hayarigami" returns Hayarigami series entries). Rendaku
# doesn't always apply in real Japanese, but we're generating candidates —
# IGDB's 0-result response tells us when a guess is wrong and the spaced
# variant or a different strategy picks up the slack.
_RENDAKU_MAP = {'k': 'g', 's': 'z', 't': 'd', 'h': 'b'}


# Characters in any of these Unicode blocks flag a title as "CJK-family" so
# we can route it through NFKC instead of NFKD during normalization. NFKD
# plus combining-mark strip is fine for Latin accents (é → e) but DESTROYS
# Japanese katakana with dakuten/handakuten (パ becomes ハ — "pa" → "ha"),
# which changes the word's meaning and ruins IGDB search recall.
_CJK_PATTERN = re.compile(
    '['
    '\u3040-\u309F'   # Hiragana
    '\u30A0-\u30FF'   # Katakana
    '\u3400-\u4DBF'   # CJK Unified Ideographs Extension A
    '\u4E00-\u9FFF'   # CJK Unified Ideographs
    '\uAC00-\uD7AF'   # Hangul Syllables
    '\u1100-\u11FF'   # Hangul Jamo
    '\u3130-\u318F'   # Hangul Compatibility Jamo
    '\uFF00-\uFFEF'   # Halfwidth and Fullwidth Forms
    ']'
)


# Pattern to detect likely DLC/addon entries by name
_DLC_NAME_RE = re.compile(
    r' - .+(?:'
    r'Skins?\b|Skins?\s+Pack|'
    r'Pack\b|'
    r'DLC\b|'
    r'Season\s+Pass|'
    r'Steelbook|'
    r'Costumes?\b|Outfits?\b|'
    r'Weapons?\b|Items?\b|'
    r'Maps?\b|Levels?\b|'
    r'Bonus\b|Pre-Order\b'
    r')',
    re.IGNORECASE,
)

# PSN trophy-group titles often append noise to the actual game name. The
# default group's `trophy_group_name` is the canonical IGDB search signal
# (PSN-immutable, region-stable), but PSN's naming conventions add
# patterns that DON'T appear on IGDB:
#   "<Game> Trophies"         -> "<Game>"   (most common — verified live
#                                            on Assassin's Creed Chronicles:
#                                            Trilogy Pack 2026-05)
#   "<Game> Trophy"           -> "<Game>"
#   "<Game> Trophy List"      -> "<Game>"
#   "<Game> Trophy Set"       -> "<Game>"
#   "<Game> Trophy Collection"-> "<Game>"
#   "Trophies for <Game>"     -> "<Game>"
#   "Trophy for <Game>"       -> "<Game>"
# Applied AFTER lowercase in `_clean_title_for_search` so the regexes
# don't need re.IGNORECASE. The more-specific "trophy list/set/collection"
# alternative is listed first so the leftmost-first regex engine doesn't
# match just "trophy" and leave " list" dangling. The suffix and prefix
# are mutually exclusive in practice but applied independently for safety.
_TROPHY_GROUP_NOISE_SUFFIX_RE = re.compile(
    r'\s+(?:trophy\s+(?:list|set|collection)|trophies|trophy)\s*$'
)
_TROPHY_GROUP_NOISE_PREFIX_RE = re.compile(
    r'^(?:trophies|trophy)\s+for\s+'
)

# Confidence floor for the platform-blind last-resort match strategy
# (Strategy 10). Since that strategy abandons the platform-overlap gate,
# the name is our ONLY signal, so we demand a strong match: 0.70 roughly
# corresponds to a fuzzy-name title ratio >= 0.90 (base 0.70 before
# modifiers). Lower this if too many real shovelware matches are slipping
# through to NO_MATCH; raise it if the review queue fills with
# same-name-different-game noise.
_PLATFORM_BLIND_NAME_FLOOR = 0.70


class IGDBService:
    """Service for matching PlatPursuit Concepts to IGDB game entries
    and enriching them with developer, genre, theme, and metadata."""

    REDIS_TOKEN_KEY = 'igdb_access_token'
    REDIS_RATE_KEY = 'igdb_rate_limit'
    TOKEN_URL = 'https://id.twitch.tv/oauth2/token'
    API_BASE = 'https://api.igdb.com/v4'

    # IGDB collection_membership_types (probed 2026-06-17; only two exist, both for
    # the "Series" collection type): 1 = "Member" (normal), 2 = "Spin-off". The
    # spin-off signal is NOT on the game payload's `collections` array -- it lives only
    # on the per-(game, collection) row in the /collection_memberships endpoint.
    COLLECTION_MEMBERSHIP_SPINOFF_TYPE = 2

    # Max requests per second across all workers
    MAX_REQUESTS_PER_SECOND = 3  # Conservative (IGDB allows 4)

    # Troubleshooting flag: when True, _calculate_confidence and _pick_best_match
    # emit a step-by-step breakdown of every candidate's scoring directly to
    # stdout. Set via enrich_from_igdb --debug-scoring. Uses print() (not
    # logger) so the output is visible through `docker compose exec` regardless
    # of the container's Django logging config.
    _debug_scoring = False

    # -----------------------------------------------------------------------
    # Auth
    # -----------------------------------------------------------------------

    @classmethod
    def _get_access_token(cls):
        """Get IGDB access token, using cached version if available."""
        token = cache.get(cls.REDIS_TOKEN_KEY)
        if token:
            return token

        client_id = settings.IGDB_CLIENT_ID
        client_secret = settings.IGDB_CLIENT_SECRET
        if not client_id or not client_secret:
            raise ValueError('IGDB_CLIENT_ID and IGDB_CLIENT_SECRET must be set in environment')

        response = requests.post(cls.TOKEN_URL, params={
            'client_id': client_id,
            'client_secret': client_secret,
            'grant_type': 'client_credentials',
        }, timeout=15)
        response.raise_for_status()
        data = response.json()

        token = data['access_token']
        expires_in = data.get('expires_in', 5000000)
        # Cache with a 1-hour buffer before actual expiry
        cache.set(cls.REDIS_TOKEN_KEY, token, timeout=max(expires_in - 3600, 3600))
        return token

    # -----------------------------------------------------------------------
    # Low-level API
    # -----------------------------------------------------------------------

    @classmethod
    def _rate_limit(cls):
        """Distributed rate limiter using Redis sliding window.

        Ensures all workers collectively stay under the IGDB rate limit.
        Uses a Redis sorted set with timestamps to track requests across
        all 24 token_keeper workers.
        """
        max_wait = 5.0  # seconds
        waited = 0.0

        while waited < max_wait:
            now = time.time()
            window_start = now - 1.0  # 1-second sliding window

            pipe = redis_client.pipeline()
            # Remove expired entries
            pipe.zremrangebyscore(cls.REDIS_RATE_KEY, 0, window_start)
            # Count requests in current window
            pipe.zcard(cls.REDIS_RATE_KEY)
            results = pipe.execute()
            count = results[1]

            if count < cls.MAX_REQUESTS_PER_SECOND:
                # Slot available, record this request
                redis_client.zadd(cls.REDIS_RATE_KEY, {f'{now}:{id(cls)}': now})
                redis_client.expire(cls.REDIS_RATE_KEY, 5)
                return

            # No slot available, wait and retry
            time.sleep(0.1)
            waited += 0.1

        # Timed out waiting, proceed anyway (better than blocking forever)
        logger.warning('IGDB rate limiter timed out after %.1fs, proceeding', max_wait)

    @classmethod
    def _request(cls, endpoint, query):
        """Make an authenticated request to the IGDB API.

        Args:
            endpoint: API endpoint (e.g. 'games', 'external_games')
            query: Apicalypse query string

        Returns:
            list: Parsed JSON response (list of results)
        """
        if locks_held():
            # Other workers are waiting on this transaction, and one request can take over a minute.
            logger.error('IGDB /%s requested while holding catalogue locks', endpoint, stack_info=True)
            if getattr(settings, 'CATALOGUE_REFUSE_NETWORK_UNDER_LOCKS', False):
                raise LockOrderError(f'IGDB /{endpoint} requested while holding catalogue locks')
        if cls._debug_scoring:
            # Print the outgoing Apicalypse query so users can paste it into
            # IGDB's API explorer or curl to reproduce against the vendor.
            print(f'  IGDB REQUEST /{endpoint}: {query!r}')
        cls._rate_limit()
        token = cls._get_access_token()
        url = f'{cls.API_BASE}/{endpoint}'
        headers = {
            'Client-ID': settings.IGDB_CLIENT_ID,
            'Authorization': f'Bearer {token}',
        }
        response = requests.post(url, data=query, headers=headers, timeout=30)

        # Stale token: clear cache and retry once with a fresh token
        if response.status_code == 401:
            logger.warning('IGDB 401 for %s, refreshing access token and retrying', endpoint)
            cache.delete(cls.REDIS_TOKEN_KEY)
            token = cls._get_access_token()
            headers['Authorization'] = f'Bearer {token}'
            cls._rate_limit()
            response = requests.post(url, data=query, headers=headers, timeout=30)

        if response.status_code == 429:
            logger.warning('IGDB rate limit hit, waiting 1 second...')
            time.sleep(1)
            cls._rate_limit()
            response = requests.post(url, data=query, headers=headers, timeout=30)
            if response.status_code == 429:
                logger.warning('IGDB still rate limited after retry')

        if not response.ok:
            logger.error(
                'IGDB API error %s for %s: %s',
                response.status_code, endpoint, response.text[:500],
            )
            if cls._debug_scoring:
                print(f'  IGDB RESPONSE /{endpoint}: HTTP {response.status_code} — {response.text[:200]}')
        response.raise_for_status()
        data = response.json()
        if cls._debug_scoring:
            count = len(data) if isinstance(data, list) else 1
            print(f'  IGDB RESPONSE /{endpoint}: {count} row(s)')
        return data

    @classmethod
    def fetch_collection_memberships(cls, game_igdb_ids):
        """Fetch IGDB collection-membership types for the given game IGDB ids.

        The main /games payload's `collections` array is flat -- it does NOT say how a
        game relates to each series. That `type` (1=Member, 2=Spin-off) lives only on
        the per-(game, collection) row in /collection_memberships. Returns
        ``{game_igdb_id: {collection_igdb_id: is_spinoff_bool}}``. Chunked + offset-paged
        so a large id set never silently truncates at IGDB's 500-row cap. On error the
        affected chunk is skipped (logged); callers default is_spinoff to False.
        """
        ids = [int(i) for i in game_igdb_ids if i]
        if not ids:
            return {}
        out = {}
        CHUNK = 150  # a game can have several memberships; keep the response well under 500
        for start in range(0, len(ids), CHUNK):
            id_list = ','.join(str(i) for i in ids[start:start + CHUNK])
            offset = 0
            while True:
                query = (
                    f'fields game, collection, type; '
                    f'where game = ({id_list}); limit 500; offset {offset};'
                )
                try:
                    rows = cls._request('collection_memberships', query)
                except Exception:
                    logger.exception('IGDB collection_memberships fetch failed (offset %d)', offset)
                    break
                for row in rows or []:
                    game_id, coll_id = row.get('game'), row.get('collection')
                    if not game_id or not coll_id:
                        continue
                    out.setdefault(game_id, {})[coll_id] = (
                        row.get('type') == cls.COLLECTION_MEMBERSHIP_SPINOFF_TYPE
                    )
                if not rows or len(rows) < 500:
                    break
                offset += 500
        return out

    # -----------------------------------------------------------------------
    # Search
    # -----------------------------------------------------------------------

    @classmethod
    def search_game(cls, title, limit=25, platform_filter=True):
        """Search IGDB for a game by title.

        Args:
            title: Game title to search for
            limit: Max results
            platform_filter: If True, restrict to PlayStation platforms

        Returns:
            list: IGDB game objects with full Tier 1 field expansion
        """
        cleaned = cls._clean_title_for_search(title)
        where = f'where platforms = ({PS_PLATFORM_FILTER}); ' if platform_filter else ''
        query = (
            f'search "{cleaned}"; '
            f'fields {GAME_FIELDS}; '
            f'{where}'
            f'limit {limit};'
        )
        return cls._request('games', query)

    @classmethod
    def search_by_exact_name(cls, title, limit=20):
        """Query IGDB games by exact name match using where clauses.

        Unlike the search endpoint (which uses relevance ranking and buries
        base games under DLC), this tries a strict equality match first,
        then falls back to a wildcard sorted by name length.

        Returns:
            list: IGDB game objects, deduplicated, shortest names first
        """
        seen_ids = set()
        combined = []

        # Prepare a lightly escaped version that preserves colons (unlike
        # _clean_title_for_search), since IGDB's where clause needs the actual
        # name characters. Still run unicode normalization so CJK dakuten are
        # preserved and fullwidth digits get normalized to halfwidth (IGDB
        # indexes "1・2・3", not "１・２・３").
        lightly_cleaned = cls._unicode_normalize_for_matching(title.strip())
        for ch in ('"', '\\'):
            lightly_cleaned = lightly_cleaned.replace(ch, '')
        lightly_cleaned = lightly_cleaned.lower()

        # First: strict case-insensitive equality with PS platform filter
        query_exact = (
            f'fields {GAME_FIELDS}; '
            f'where name ~ "{lightly_cleaned}" & platforms = ({PS_PLATFORM_FILTER}); '
            f'limit 5;'
        )
        try:
            exact = cls._request('games', query_exact)
            for r in exact:
                if r['id'] not in seen_ids:
                    seen_ids.add(r['id'])
                    combined.append(r)
        except Exception:
            pass

        # Second: wildcard match with PS platform filter, shortest names first
        query_wild = (
            f'fields {GAME_FIELDS}; '
            f'where name ~ *"{lightly_cleaned}"* & platforms = ({PS_PLATFORM_FILTER}); '
            f'sort name asc; '
            f'limit {limit};'
        )
        try:
            wild = cls._request('games', query_wild)
            wild.sort(key=lambda r: len(r.get('name', '')))
            for r in wild:
                if r['id'] not in seen_ids:
                    seen_ids.add(r['id'])
                    combined.append(r)
        except Exception:
            pass

        return combined[:limit]

    @classmethod
    def search_by_external_id(cls, psn_ids):
        """Search IGDB external_games for PlayStation Store IDs.

        Args:
            psn_ids: List of PSN IDs (concept_id, title_ids) to search for

        Returns:
            list: IGDB game IDs that matched, or empty list
        """
        if not psn_ids:
            return []

        uid_filter = ','.join(f'"{uid}"' for uid in psn_ids)
        # v4 rename: external_games.category -> external_games.external_game_source.
        # The enum id is preserved (36 still means PlayStation Store), only the
        # field path changed. IGDB retains `category` in responses for backward
        # compatibility but new records populate only external_game_source.
        query = (
            f'fields game; '
            f'where external_game_source = {PLAYSTATION_STORE_CATEGORY} & uid = ({uid_filter}); '
            f'limit 10;'
        )
        results = cls._request('external_games', query)
        game_ids = list({r['game'] for r in results if 'game' in r})
        if not game_ids:
            return []

        # Fetch full game details for matched IDs
        id_filter = ','.join(str(gid) for gid in game_ids)
        detail_query = (
            f'fields {GAME_FIELDS}; '
            f'where id = ({id_filter}); '
            f'limit {len(game_ids)};'
        )
        return cls._request('games', detail_query)

    @classmethod
    def search_by_alternative_name(cls, title, limit=15):
        """Search IGDB alternative_names for regional/alternate titles.

        Catches games like "Kurushi" (EU) -> "Intelligent Qube" (US/IGDB),
        or "Sly Raccoon" (EU) -> "Sly Cooper and the Thievius Raccoonus".

        Returns:
            list: IGDB game objects with full Tier 1 field expansion
        """
        cleaned = cls._clean_title_for_search(title)
        # Query alternative_names where the name matches, get the game IDs
        query = (
            f'fields game; '
            f'where name ~ *"{cleaned}"*; '
            f'limit {limit};'
        )
        results = cls._request('alternative_names', query)
        game_ids = list({r['game'] for r in results if 'game' in r})
        if not game_ids:
            return []

        # Fetch full game details
        id_filter = ','.join(str(gid) for gid in game_ids)
        detail_query = (
            f'fields {GAME_FIELDS}; '
            f'where id = ({id_filter}); '
            f'limit {len(game_ids)};'
        )
        return cls._request('games', detail_query)

    @classmethod
    def search_by_localized_name(cls, title, limit=15):
        """Search IGDB `/game_localizations` for per-region localized titles.

        Distinct from `/alternative_names`: alt-names carries Western-region
        marketing variants ("Sly Raccoon" vs "Sly Cooper and the Thievius
        Raccoonus"), while localizations carries the per-region localized
        title (Japan/Korea/China releases under their native-language name).
        Verified empirically: searching /game_localizations for "流行り神"
        returns 5 Hayarigami-series matches that no other strategy surfaces,
        while /alternative_names for the same string returns 0.

        Doesn't need romanization — the native characters ARE what's indexed
        in this endpoint, unlike /games name/search which only has the
        canonical Western release name.

        Two-stage query: first try the full cleaned title, then fall back to
        just the first whitespace-separated token if zero results. PSN
        native titles often carry platform/edition/numbering suffixes that
        IGDB stores with subtly different spacing (e.g. PSN's
        "流行り神 １・２・３パック" vs IGDB's localization name
        "流行り神 1・2・3 パック" — note the space before パック). The
        substring `name ~ *"..."*` pattern fails on those single-character
        differences, but the franchise/series prefix ("流行り神") is almost
        always indexed as-is and matches cleanly. Our scoring function then
        picks the right sibling among the returned franchise entries.

        Returns:
            list: IGDB game objects with full Tier 1 field expansion
        """
        cleaned = cls._clean_title_for_search(title)
        if not cleaned:
            return []

        def _search_raw(q):
            query_str = f'fields game; where name ~ *"{q}"*; limit {limit};'
            try:
                return cls._request('game_localizations', query_str)
            except Exception:
                logger.exception(f'IGDB localized-name query failed for "{q}"')
                return []

        results = _search_raw(cleaned)

        # Fallback: if the full title returned 0 results and the title has
        # multiple whitespace-separated tokens, retry with just the first
        # token. PSN native titles often carry suffixes IGDB stores with
        # slightly different spacing — matching only the franchise prefix
        # typically hits the whole series, which scoring narrows down.
        if not results and ' ' in cleaned:
            first_token = cleaned.split(maxsplit=1)[0]
            if first_token and len(first_token) >= 2:
                results = _search_raw(first_token)

        game_ids = list({r['game'] for r in results if 'game' in r})
        if not game_ids:
            return []

        id_filter = ','.join(str(gid) for gid in game_ids)
        detail_query = (
            f'fields {GAME_FIELDS}; '
            f'where id = ({id_filter}); '
            f'limit {len(game_ids)};'
        )
        return cls._request('games', detail_query)

    @classmethod
    def search_by_generic_search(cls, title, limit=25):
        """Search IGDB via the `/search` endpoint that powers the website search bar.

        Different index than `/games`; ranks across games, alt names, franchises,
        and companies together. Sometimes catches titles our other strategies
        miss — particularly fuzzy / partial matches and entries buried by name
        tokenization differences on `/games`.

        `/search` returns mixed-entity rows; we filter to rows where `game` is a
        populated dict, unwrap to the game payload, and dedupe by game id. Then
        re-fetch the full game details with our GAME_FIELDS since the embedded
        `game.*` expansion from `/search` may not include every field we need
        for confidence scoring.

        Returns:
            list: IGDB game objects with full Tier 1 field expansion
        """
        cleaned = cls._clean_title_for_search(title)
        if not cleaned:
            return []
        query = (
            f'search "{cleaned}"; '
            f'fields *, game.*; '
            f'limit {limit};'
        )
        results = cls._request('search', query)
        game_ids = []
        seen = set()
        for row in results:
            game_payload = row.get('game') if isinstance(row, dict) else None
            gid = None
            if isinstance(game_payload, dict):
                gid = game_payload.get('id')
            elif isinstance(game_payload, int):
                gid = game_payload
            if gid and gid not in seen:
                seen.add(gid)
                game_ids.append(gid)
        if not game_ids:
            return []

        id_filter = ','.join(str(gid) for gid in game_ids)
        detail_query = (
            f'fields {GAME_FIELDS}; '
            f'where id = ({id_filter}); '
            f'limit {len(game_ids)};'
        )
        return cls._request('games', detail_query)

    @classmethod
    def get_game_details(cls, igdb_id):
        """Fetch full game details by IGDB ID.

        Returns:
            dict or None: Full IGDB game object, or None if not found
        """
        query = (
            f'fields {GAME_FIELDS}; '
            f'where id = {igdb_id}; '
            f'limit 1;'
        )
        results = cls._request('games', query)
        return results[0] if results else None

    @classmethod
    def _fetch_time_to_beat(cls, igdb_id):
        """Fetch time-to-beat data from the separate IGDB endpoint.

        Returns:
            dict: {hastily, normally, completely} in seconds, or empty dict
        """
        try:
            query = (
                f'fields hastily, normally, completely; '
                f'where game_id = {igdb_id}; '
                f'limit 1;'
            )
            results = cls._request('game_time_to_beats', query)
            return results[0] if results else {}
        except Exception:
            logger.debug(f'No time-to-beat data for IGDB game {igdb_id}')
            return {}

    # -----------------------------------------------------------------------
    # Matching
    # -----------------------------------------------------------------------

    @classmethod
    def match_concept(cls, concept, search_title_override=None,
                      skip_external_id=False, platforms_for_filter=None):
        """Try to match a Concept to an IGDB game entry.

        Accumulates candidates across all strategies and returns the
        highest-scored match. Short-circuits only when a strategy produces a
        candidate at or above the auto-accept threshold — otherwise every
        strategy runs so a later one can beat an earlier pending-review hit.

        `search_title_override`: bypass `_pick_search_title` and use this
        string instead. Used by `match_game` to feed trophy-group titles
        into the matcher without changing concept-level matching.

        `skip_external_id`: skip Strategy 1 (PSN SKU -> IGDB external_games).
        Used by Game-level matching because SKUs tie to packaging, not
        trophy lists, so an SKU hit can land on a packaging-variant IGDB id
        that resolves differently per game.

        `platforms_for_filter`: optional list of PSN platform strings to
        constrain the platform-overlap filter. Forwarded to scoring helpers.
        When None, the concept-wide platform union is used.

        Returns:
            tuple: (igdb_data, confidence, method) or None if no match found
        """
        auto_accept = settings.IGDB_AUTO_ACCEPT_THRESHOLD
        best = None  # (igdb_data, confidence, method) so far

        def consider(candidate):
            """Update `best` if candidate scores higher. Return True to short-circuit."""
            nonlocal best
            if not candidate:
                return False
            if best is None or candidate[1] > best[1]:
                best = candidate
            return best[1] >= auto_accept

        # Compute the search input once, up front, so every strategy — including
        # the external-ID match's confidence scoring — compares against the
        # same cleaned title. Previously the external-ID strategy ran before
        # the title was picked, and scoring elsewhere used concept.unified_title
        # directly, which produced misleading confidence values on PP_ stub
        # concepts whose unified_title has a platform suffix appended.
        title = search_title_override or cls._pick_search_title(concept)
        if title:
            if search_title_override:
                # Game-level matching path (used by match_game and the anchor
                # migration). At migration scale this fires once per Game and
                # would dominate the log output, so it's DEBUG-level rather
                # than INFO. The Concept-level path stays INFO because it's
                # rare and useful for diagnosing one-off enrichment runs.
                logger.debug(
                    f'IGDB matching concept {concept.concept_id} "{concept.unified_title}" '
                    f'using override (trophy-group title): "{title}"'
                )
            else:
                source = 'concept title' if title == concept.unified_title else 'game title'
                logger.info(
                    f'IGDB matching concept {concept.concept_id} "{concept.unified_title}" '
                    f'using {source}: "{title}"'
                )

        # Build list of PSN IDs to try for external matching. IGDB's
        # external_games table stores bare PSN SKUs, so the prefixed concept
        # slots are not direct matches: strip 'PSN_' to recover the PSN id,
        # skip 'PP_' stubs entirely (no PSN identity). Bare-int ids may be
        # either legacy PSN concepts or str(igdb_raw_id) anchored concepts;
        # include them and let the IGDB query reject false positives by
        # returning no match (cheap).
        psn_ids = []
        cid = concept.concept_id
        if cid and not str(cid).startswith('PP_'):
            if str(cid).startswith('PSN_'):
                psn_ids.append(str(cid)[len('PSN_'):])
            else:
                psn_ids.append(cid)
        psn_ids.extend(concept.title_ids or [])

        # Strategy 1: External ID match (skipped for Game-level matching)
        if psn_ids and not skip_external_id:
            try:
                results = cls.search_by_external_id(psn_ids)
                if results:
                    candidate = cls._pick_best_match(
                        concept, results, 'external_id',
                        search_title=title,
                        platforms_for_filter=platforms_for_filter,
                    )
                    if consider(candidate):
                        return best
            except Exception:
                logger.exception(f'IGDB external ID search failed for concept {concept.concept_id}')

        if not title:
            # Strategies 2-7 all need a search title. External ID already ran.
            return best

        # Strategy 2: Fuzzy search (PlayStation-filtered) - handles 90%+ of games
        try:
            results = cls.search_game(title)
            if results:
                cls._log_search_results(title, 'PS-filtered', concept, results)
                candidate = cls._pick_best_non_dlc(
                    concept, results, search_title=title,
                    platforms_for_filter=platforms_for_filter,
                )
                if consider(candidate):
                    return best
        except Exception:
            logger.exception(f'IGDB name search failed for "{title}"')

        # Strategy 3: Exact name query (catches base games buried under DLC in fuzzy search)
        try:
            results = cls.search_by_exact_name(title)
            if results:
                cls._log_search_results(title, 'exact-name-query', concept, results)
                candidate = cls._pick_best_non_dlc(
                    concept, results, search_title=title,
                    platforms_for_filter=platforms_for_filter,
                )
                if consider(candidate):
                    return best
            else:
                logger.debug(f'IGDB exact name query for "{title}": 0 results')
        except Exception:
            logger.exception(f'IGDB exact name query failed for "{title}"')

        # Strategy 4: Fuzzy search unfiltered (catches PC-first games that came to PS later).
        # -5% confidence to reflect the looser platform filter, floored at review threshold.
        try:
            results = cls.search_game(title, platform_filter=False)
            if results:
                cls._log_search_results(title, 'unfiltered', concept, results)
                raw_candidate = cls._pick_best_non_dlc(
                    concept, results, search_title=title,
                    platforms_for_filter=platforms_for_filter,
                )
                if raw_candidate:
                    igdb_data, confidence, method = raw_candidate
                    adjusted_conf = max(confidence - 0.05, settings.IGDB_REVIEW_THRESHOLD)
                    if consider((igdb_data, adjusted_conf, method)):
                        return best
            else:
                logger.debug(f'IGDB unfiltered search for "{title}": 0 results')
        except Exception:
            logger.exception(f'IGDB unfiltered search failed for "{title}"')

        # Strategy 5: Search alternative names (catches regional title differences, e.g. "Sly Raccoon")
        try:
            results = cls.search_by_alternative_name(title)
            if results:
                cls._log_search_results(title, 'alt-name', concept, results)
                candidate = cls._pick_best_non_dlc(
                    concept, results, search_title=title,
                    platforms_for_filter=platforms_for_filter,
                )
                if consider(candidate):
                    return best
            else:
                logger.debug(f'IGDB alt-name search for "{title}": 0 results')
        except Exception:
            logger.exception(f'IGDB alt-name search failed for "{title}"')

        # Strategy 6: /game_localizations search — IGDB's per-region localized
        # title index. Critical for matching Japanese / Korean / Chinese
        # concepts where the native title isn't in /games.name or
        # /alternative_names but IS in /game_localizations.name. Verified
        # live: "流行り神" (Hayarigami) is missing from all other search
        # paths but returns 5 series matches from this endpoint.
        try:
            results = cls.search_by_localized_name(title)
            if results:
                cls._log_search_results(title, 'localized-name', concept, results)
                candidate = cls._pick_best_non_dlc(
                    concept, results, search_title=title,
                    platforms_for_filter=platforms_for_filter,
                )
                if consider(candidate):
                    return best
            else:
                logger.debug(f'IGDB localized-name search for "{title}": 0 results')
        except Exception:
            logger.exception(f'IGDB localized-name search failed for "{title}"')

        # Strategy 7: Truncated title search (series name before colon/dash).
        # Capped below auto-accept since this is a loose match. Uses a
        # tighter limit than the other search_game strategies because the
        # truncated query is inherently broader — a long tail of matches
        # just adds noise without surfacing the real winner.
        truncated = cls._extract_series_prefix(title)
        if truncated and truncated != cls._clean_title_for_search(title):
            try:
                results = cls.search_game(truncated, limit=15)
                if results:
                    cls._log_search_results(title, f'truncated ("{truncated}")', concept, results)
                    # Use the truncated string for scoring: scoring against the
                    # full title would under-rate matches where the truncation
                    # was the meaningful part (e.g. "Sly 3").
                    raw_candidate = cls._pick_best_non_dlc(
                        concept, results, search_title=truncated,
                        platforms_for_filter=platforms_for_filter,
                    )
                    if raw_candidate:
                        igdb_data, confidence, method = raw_candidate
                        capped = min(confidence, auto_accept - 0.01)
                        if consider((igdb_data, capped, method)):
                            return best
                else:
                    logger.debug(f'IGDB truncated search for "{truncated}": 0 results')
            except Exception:
                logger.exception(f'IGDB truncated search failed for "{truncated}"')

        # Strategy 8: Generic /search endpoint (the website's search bar index).
        # Looser fuzziness, better alt-name recall. Capped below auto-accept:
        # results always land in pending_review for staff verification.
        try:
            results = cls.search_by_generic_search(title)
            if results:
                cls._log_search_results(title, 'generic-search', concept, results)
                raw_candidate = cls._pick_best_non_dlc(
                    concept, results, search_title=title,
                    platforms_for_filter=platforms_for_filter,
                )
                if raw_candidate:
                    igdb_data, confidence, method = raw_candidate
                    capped = min(confidence, auto_accept - 0.01)
                    if consider((igdb_data, capped, method)):
                        return best
            else:
                logger.debug(f'IGDB generic-search for "{title}": 0 results')
        except Exception:
            logger.exception(f'IGDB generic-search failed for "{title}"')

        # Strategy 9: CJK romanization fallback. For titles where even the
        # /game_localizations index doesn't have the native characters (IGDB
        # data gaps), try romanizing with pykakasi / pypinyin /
        # hangul-romanize and re-run the high-signal strategies with the
        # romanized string. Capped below auto-accept because romanization is
        # a lossy approximation — the resulting match always needs staff
        # verification.
        romanized, script = cls._try_romanize(title)
        if romanized and romanized.lower() != title.lower():
            # Generate multiple variants for Japanese. pykakasi splits at
            # morpheme boundaries ("流行り神" -> "hayari kami") but IGDB
            # stores the compound form with rendaku voicing ("Hayarigami" —
            # kami→gami) AND their search keyword doesn't tolerate single-
            # char edits (verified: searching "hayarikami" returns 0 results
            # while "hayarigami" returns the series entries). So we try:
            #
            #   1. Morpheme-spaced (as pykakasi produces): "hayari kami 1 2 3 pakku"
            #   2. Compact no-rendaku (morphemes joined as-is): "hayarikami 1 2 3 pakku"
            #   3. Compact with rendaku (first consonant of 2nd+ morpheme voiced
            #      per _RENDAKU_MAP): "hayarigami 1 2 3 pakku" — the winner
            #
            # Only do variants 2 and 3 when the ORIGINAL title is pure CJK
            # (no Latin letters). For mixed titles like "ゼルダの伝説 Breath
            # of the Wild", the English portion is a strong signal we don't
            # want to mangle by joining romaji tokens with English words.
            variants = [romanized]
            has_latin = bool(re.search(r'[A-Za-z]', title))
            if script == 'japanese' and not has_latin:
                parts = romanized.split()
                compact_chunks = []
                rendaku_chunks = []
                buf_compact = []
                buf_rendaku = []
                for p in parts:
                    if p.isalpha():
                        # Alphabetic morpheme: add to current compound buffer.
                        buf_compact.append(p)
                        if not buf_rendaku:
                            buf_rendaku.append(p)  # first morpheme — no voicing
                        else:
                            voiced = _RENDAKU_MAP.get(p[0].lower())
                            buf_rendaku.append(voiced + p[1:] if voiced else p)
                    else:
                        # Non-alpha (digit, punctuation): flush compound buffers.
                        if buf_compact:
                            compact_chunks.append(''.join(buf_compact))
                            rendaku_chunks.append(''.join(buf_rendaku))
                            buf_compact = []
                            buf_rendaku = []
                        compact_chunks.append(p)
                        rendaku_chunks.append(p)
                if buf_compact:
                    compact_chunks.append(''.join(buf_compact))
                    rendaku_chunks.append(''.join(buf_rendaku))
                compact = ' '.join(compact_chunks)
                rendaku = ' '.join(rendaku_chunks)
                if compact and compact != romanized:
                    variants.append(compact)
                if rendaku and rendaku != compact and rendaku != romanized:
                    variants.append(rendaku)

            if cls._debug_scoring:
                print(
                    f'  Strategy 9: romanized {script} title "{title}" -> '
                    f'{variants}'
                )

            for variant in variants:
                for search_fn, label in (
                    (cls.search_game, 'romanized PS-filtered'),
                    (cls.search_by_exact_name, 'romanized exact-name'),
                    (cls.search_by_generic_search, 'romanized generic-search'),
                ):
                    try:
                        r_results = search_fn(variant)
                    except Exception:
                        logger.exception(f'{label} failed for romanized "{variant}"')
                        continue
                    if not r_results:
                        logger.debug(f'IGDB {label} for romanized "{variant}": 0 results')
                        continue
                    cls._log_search_results(variant, label, concept, r_results)
                    raw_candidate = cls._pick_best_non_dlc(
                        concept, r_results, search_title=variant,
                        platforms_for_filter=platforms_for_filter,
                    )
                    if raw_candidate:
                        igdb_data, confidence, method = raw_candidate
                        capped = min(confidence, auto_accept - 0.01)
                        if consider((igdb_data, capped, method)):
                            return best

        # Strategy 10: platform-blind last resort. Only fires when EVERY
        # platform-aware strategy above produced nothing. IGDB's metadata for
        # shovelware / obscure titles is frequently missing the PlayStation
        # platform entirely, so the hard platform-overlap gate in
        # _pick_best_match drops an otherwise-correct name match and the
        # concept lands in NO_MATCH (forcing a manual anchor). Here we re-run
        # the unfiltered /games search with the scoring-side platform gate
        # DISABLED (platforms_for_filter=[]), but require a strong name match
        # (_PLATFORM_BLIND_NAME_FLOOR) since name is now the only signal, and
        # cap the confidence below auto-accept so the result ALWAYS lands in
        # pending_review for a human to confirm the platform gap is just an
        # IGDB data hole, not a wrong same-named game. The distinct
        # 'name_no_platform' method makes these identifiable in the admin
        # review queue.
        if best is None:
            try:
                results = cls.search_game(title, platform_filter=False)
                if results:
                    cls._log_search_results(title, 'platform-blind', concept, results)
                    raw_candidate = cls._pick_best_non_dlc(
                        concept, results, search_title=title,
                        platforms_for_filter=[],  # disable platform gate
                    )
                    if raw_candidate:
                        igdb_data, confidence, _method = raw_candidate
                        if confidence >= _PLATFORM_BLIND_NAME_FLOOR:
                            # Store at the review threshold (not the real
                            # name-match confidence) so the result ALWAYS
                            # lands in pending_review (live path, < 0.85) AND
                            # trips low_match_confidence in anchor_concepts'
                            # cross-check (< 0.60). Platform was bypassed, so
                            # a human must confirm. The name strength that
                            # cleared the floor is implicit in the
                            # 'name_no_platform' method label.
                            consider((
                                igdb_data,
                                settings.IGDB_REVIEW_THRESHOLD,
                                'name_no_platform',
                            ))
                else:
                    logger.debug(f'IGDB platform-blind search for "{title}": 0 results')
            except Exception:
                logger.exception(f'IGDB platform-blind search failed for "{title}"')

        return best

    @classmethod
    def match_game(cls, game):
        """Match a single Game to an IGDB game using Game-level signals.

        Uses the Game's trophy-group title (PSN-immutable, region-stable,
        untouched by title cleanup workflows) as the title signal. Skips
        Strategy 1 (PSN SKU -> IGDB external_games) because SKUs tie to
        packaging variants, not trophy lists, so an SKU hit can land on a
        packaging-variant IGDB id rather than the canonical entry. Strategies
        2-9 are run in the usual order.

        Platform overlap is constrained to the Game's own `title_platform`,
        not the concept-wide union — siblings under a (possibly miscategorised)
        Concept don't influence the match.

        Returns:
            dict or None: When matched, a dict with keys:
                - igdb_data: full IGDB game response
                - raw_igdb_id: the IGDB id the matcher returned
                - canonical_igdb_id: id after `_resolve_canonical_igdb_id`
                  (collapses Director's Cut / remaster / port variants up
                  to their base game's id; a Standalone Expansion is its own)
                - confidence: float 0..1
                - match_method: string ('exact_name', 'fuzzy_name', etc.)
                - trophy_group_title: the title we matched against
            None when no match found, the Game has no Concept, or the trophy
            group title is empty.
        """
        if not game.concept_id:
            return None
        trophy_group_title = cls._extract_trophy_group_title(game)
        if not trophy_group_title:
            logger.debug(
                f'match_game: game {game.pk} has no trophy-group title; skipping'
            )
            return None

        result = cls.match_concept(
            game.concept,
            search_title_override=trophy_group_title,
            skip_external_id=True,
            platforms_for_filter=list(game.title_platform or []),
        )

        used_title_name_fallback = False
        if not result:
            # Last resort: re-run the whole pipeline against the Game's own
            # title_name. title_name is NOT a trusted signal (older
            # title-cleanup workflows poisoned some values so they don't
            # roundtrip to real game identity), so this only fires when the
            # trophy-group title found nothing even platform-blind
            # (Strategy 10). ANY hit here is force-capped to the review
            # threshold and labeled 'title_name_fallback' so it ALWAYS lands
            # in pending_review for a human to confirm. It never auto-accepts,
            # which contains the poisoned-title risk to a queue entry.
            fallback_title = (game.title_name or '').strip()
            if fallback_title:
                cleaned_tg = cls._clean_title_for_search(trophy_group_title)
                cleaned_tn = cls._clean_title_for_search(fallback_title)
                if cleaned_tn and cleaned_tn != cleaned_tg:
                    result = cls.match_concept(
                        game.concept,
                        search_title_override=fallback_title,
                        skip_external_id=True,
                        platforms_for_filter=list(game.title_platform or []),
                    )
                    if result:
                        used_title_name_fallback = True
                        logger.info(
                            'match_game: game %s matched via title_name fallback '
                            '("%s") after trophy-group title "%s" found nothing; '
                            'flagged for review',
                            game.pk, fallback_title, trophy_group_title,
                        )

        if not result:
            return None

        igdb_data, confidence, method = result
        if used_title_name_fallback:
            # Untrusted signal: force into the review queue regardless of the
            # raw name-match strength (mirrors Strategy 10's safety contract).
            confidence = settings.IGDB_REVIEW_THRESHOLD
            method = 'title_name_fallback'
        raw_id = igdb_data.get('id')
        canonical_id = cls._resolve_canonical_igdb_id(igdb_data, raw_id)
        return {
            'igdb_data': igdb_data,
            'raw_igdb_id': raw_id,
            'canonical_igdb_id': canonical_id,
            'confidence': confidence,
            'match_method': method,
            'trophy_group_title': trophy_group_title,
        }

    @classmethod
    def _log_search_results(cls, title, search_type, concept, results):
        """Log all IGDB search results with their confidence scores.

        DEBUG-level: per-search detail is useful only when troubleshooting
        matching outcomes. The "matching concept" and "Linked concept"
        bookends remain INFO so normal sync logs still show what got matched.
        """
        lines = [f'IGDB {search_type} search for "{title}": {len(results)} result(s)']
        for r in results:
            score = cls._calculate_confidence(concept, r, 'fuzzy_name', search_title=title)
            cat = cls._extract_game_category(r)
            cat_display = '?' if cat is None else cat
            lines.append(f'  - "{r.get("name")}" (cat={cat_display}, score={score:.0%})')
        logger.debug('\n'.join(lines))

    @classmethod
    def _pick_best_non_dlc(cls, concept, results, search_title=None, platforms_for_filter=None):
        """Try to pick the best match, preferring non-DLC results.

        Scoring pools, in preference order:
          1. Non-DLC results, evaluated under BOTH exact_name and fuzzy_name
             methods. Absolute best across the two wins — we don't stop at
             the first method that produces any match. Previous behavior
             returned the first exact_name hit even if fuzzy_name would
             have scored a different result in the pool higher.
          2. All results (DLC included) as a fallback if non-DLC scored
             nothing. Same across-both-methods logic.

        `search_title` is forwarded through to scoring so title similarity
        is computed against the string we searched with. `platforms_for_filter`
        is forwarded to `_pick_best_match` so Game-level callers can override
        the concept-wide platform overlap derivation.
        """
        non_dlc = [r for r in results if not _DLC_NAME_RE.search(r.get('name', ''))]

        def score_pool(pool):
            """Return best (igdb_data, confidence, method) across both methods."""
            best = None
            for method in ('exact_name', 'fuzzy_name'):
                candidate = cls._pick_best_match(
                    concept, pool, method,
                    search_title=search_title,
                    platforms_for_filter=platforms_for_filter,
                )
                if candidate and (best is None or candidate[1] > best[1]):
                    best = candidate
            return best

        if non_dlc:
            picked = score_pool(non_dlc)
            if picked:
                return picked

        # Fall back to all results (DLC included) if non-DLC scored nothing
        return score_pool(results)

    @classmethod
    def _pick_best_match(cls, concept, results, method, search_title=None, platforms_for_filter=None):
        """Score all results and return the best match with platform overlap.

        Requires at least one PlayStation platform in common between the
        concept's games and the IGDB result. IGDB VR platforms are treated
        as implying their host hardware (PSVR -> PS4, PSVR2 -> PS5) so
        VR-only IGDB entries can still match concepts whose PSN data only
        reports the host platform. No confidence floor: any match with
        platform overlap is surfaced for review.

        `search_title` is forwarded to _calculate_confidence so title
        similarity is scored against the same string used for the IGDB
        search, not raw concept.unified_title.

        `platforms_for_filter`: optional list of PSN platform strings (e.g.
        ['PS4', 'PS5']). When provided, overrides the concept-wide platform
        derivation. Used by Game-level matching during anchor migration so
        the filter respects only the Game being matched, not unrelated
        siblings that share its (possibly miscategorised) Concept.

        Returns:
            tuple: (igdb_data, confidence, method) or None
        """
        # Get the platform IDs we require IGDB to overlap with. Game-level
        # callers pass `platforms_for_filter` to constrain the set to a
        # single Game's platforms; otherwise we union across the concept's
        # games (the historical behaviour).
        concept_plat_ids = set()
        if platforms_for_filter is not None:
            for plat_str in platforms_for_filter:
                igdb_id_for_plat = PLAT_TO_IGDB_ID.get(plat_str)
                if igdb_id_for_plat:
                    concept_plat_ids.add(igdb_id_for_plat)
        else:
            try:
                for game in concept.games.all():
                    for plat_str in (game.title_platform or []):
                        igdb_id_for_plat = PLAT_TO_IGDB_ID.get(plat_str)
                        if igdb_id_for_plat:
                            concept_plat_ids.add(igdb_id_for_plat)
            except Exception:
                pass

        scored = []
        skipped_platform = 0
        for game in results:
            # Require platform overlap. IGDB VR platforms (PSVR/PSVR2) are
            # expanded to include their host hardware (PS4/PS5) because
            # IGDB lists VR titles as VR-only while PSN only ever reports
            # the host platform — without expansion these never overlap.
            if concept_plat_ids:
                igdb_plat_ids = set()
                for p in game.get('platforms', []):
                    pid = p if isinstance(p, int) else p.get('id') if isinstance(p, dict) else None
                    if pid:
                        igdb_plat_ids.add(pid)
                        host = VR_HOST_PLATFORM.get(pid)
                        if host:
                            igdb_plat_ids.add(host)
                if not (concept_plat_ids & igdb_plat_ids):
                    skipped_platform += 1
                    if cls._debug_scoring:
                        print(f'    [{game.get("name", "?")}] SKIPPED (no platform overlap)')
                    continue

            confidence = cls._calculate_confidence(concept, game, method, search_title=search_title)
            if confidence > 0:
                scored.append((game, confidence))

        if cls._debug_scoring:
            print(f'  -> {len(scored)} candidate(s) scored > 0 (skipped {skipped_platform} on platform filter), method={method}')

        if not scored:
            return None

        scored.sort(key=lambda x: x[1], reverse=True)

        if cls._debug_scoring:
            print(f'  -> sorted by confidence (top {min(5, len(scored))}):')
            for g, c in scored[:5]:
                print(f'       {c:.2f}  {g.get("name")}')

        # Ambiguity penalty: if top two are within 0.10, reduce confidence
        best_game, best_confidence = scored[0]
        if len(scored) > 1 and (best_confidence - scored[1][1]) < 0.10:
            if cls._debug_scoring:
                print(f'  -> AMBIGUITY PENALTY: top two within 0.10 '
                      f'({best_confidence:.2f} vs {scored[1][1]:.2f}), winner -0.10')
            best_confidence -= 0.10

        final_confidence = max(best_confidence, 0.01)
        if cls._debug_scoring:
            print(f'  -> WINNER: "{best_game.get("name")}" at {final_confidence:.2f}')

        return (best_game, final_confidence, method)

    @classmethod
    def _calculate_confidence(cls, concept, igdb_game, method, search_title=None):
        """Calculate match confidence between a Concept and an IGDB game.

        `search_title` is the string we used to search IGDB (as picked by
        _pick_search_title) — scoring compares IGDB results against this,
        not raw concept.unified_title, so the comparison stays consistent
        with what the search actually looked for. Falls back to
        concept.unified_title if no search_title is provided.

        Returns:
            float: Confidence score between 0.0 and 1.0
        """
        igdb_name = igdb_game.get('name', '')
        debug = cls._debug_scoring
        steps = [] if debug else None

        # Title used for similarity comparison. Prefer the string we searched
        # with so scoring is consistent with what was actually queried.
        compare_title = search_title or concept.unified_title

        # Normalize titles for comparison
        psn_norm = cls._normalize_title(compare_title)
        igdb_norm = cls._normalize_title(igdb_name)

        # Check against primary name AND all alternative names AND all
        # per-region localized names. `alternative_names` tends to carry
        # Western marketing variants ("Sly Raccoon"); `game_localizations`
        # carries non-Latin per-region titles ("流行り神 1・2・3 パック" for
        # Japan). A Japanese concept title will never score against the
        # English primary name but often scores perfectly against the
        # Japanese game_localizations entry — that's the bridge.
        best_ratio = cls._fuzzy_title_match(compare_title, igdb_name)
        best_name = igdb_name
        best_source = 'primary'
        for alt in igdb_game.get('alternative_names', []):
            alt_name = alt.get('name', '')
            if not alt_name:
                continue
            alt_ratio = cls._fuzzy_title_match(compare_title, alt_name)
            if alt_ratio > best_ratio:
                best_ratio = alt_ratio
                best_name = alt_name
                best_source = 'alt'
        for loc in igdb_game.get('game_localizations', []):
            loc_name = loc.get('name', '')
            if not loc_name:
                continue
            loc_ratio = cls._fuzzy_title_match(compare_title, loc_name)
            if loc_ratio > best_ratio:
                best_ratio = loc_ratio
                best_name = loc_name
                best_source = 'loc'

        if debug:
            if best_source == 'alt':
                src_note = f' (from alt "{best_name}")'
            elif best_source == 'loc':
                src_note = f' (from localization "{best_name}")'
            else:
                src_note = ''
            steps.append(f'title_ratio={best_ratio:.2f}{src_note}')

        # Containment check using the best-matching name
        best_norm = cls._normalize_title(best_name)
        is_contained = (
            len(psn_norm) > 5
            and (psn_norm in best_norm or best_norm in psn_norm)
        )
        # Also check against primary IGDB name for containment
        if not is_contained:
            is_contained = (
                len(psn_norm) > 5
                and (psn_norm in igdb_norm or igdb_norm in psn_norm)
            )

        if debug:
            steps.append(f'contained={is_contained}')

        # Base score by method
        if method == 'external_id':
            base = 0.95
            if debug:
                steps.append(f'base=0.95 external_id')
        elif method == 'manual':
            if debug:
                print(f'    [{igdb_name}] manual -> 1.00')
            return 1.0
        else:
            ratio = best_ratio

            if method == 'exact_name':
                if ratio >= 0.98 or (is_contained and (igdb_norm == psn_norm or best_norm == psn_norm)):
                    base = 0.85
                    if debug:
                        steps.append(f'base=0.85 exact_name (ratio>=0.98 or normalized match)')
                else:
                    if debug:
                        print(f'    [{igdb_name}] {" | ".join(steps)} | REJECTED exact_name (ratio<0.98, not contained-equal)')
                    return 0.0
            else:  # fuzzy_name
                if ratio >= 0.90:
                    base = 0.70
                    if debug:
                        steps.append(f'base=0.70 fuzzy_name (ratio>=0.90)')
                elif ratio >= 0.80:
                    base = 0.55
                    if debug:
                        steps.append(f'base=0.55 fuzzy_name (ratio>=0.80)')
                elif is_contained:
                    base = 0.55
                    if debug:
                        steps.append(f'base=0.55 fuzzy_name (contained, ratio<0.80)')
                else:
                    if debug:
                        print(f'    [{igdb_name}] {" | ".join(steps)} | REJECTED fuzzy_name (ratio<0.80, not contained)')
                    return 0.0

            # NOTE: a +0.10 main-game boost (category=0 AND is_contained) used
            # to live here. Removed 2026-05 because per-game anchoring legitimately
            # needs to land on Ports (11), Remakes (8), Remasters (9), Bundles
            # (3), Packs (13), Standalone Expansions (4), and Expanded Games
            # (10) — the boost biased every "Tomb Raider Anniversary PS5 Port"
            # vs "Tomb Raider I" race toward the original main game when the
            # caller actually wanted the port. DLC / addons (1,2,5,7,14) stay
            # penalized via the addon penalty below, so DLC -vs- main races
            # still resolve in favour of the main game.

        # Modifier: release year proximity. Boost when PSN's console
        # release year is within ±1 of ANY IGDB PS-platform release year.
        # Matching against any PS date (not just the earliest) catches
        # cross-gen remasters where PSN's date corresponds to a later
        # platform launch (e.g. PS3 2010 + PS5 remaster 2022). Falls
        # back to global `first_release_date` only when IGDB has no
        # per-platform release_dates entries at all.
        ps_release_years = []
        for _, ts in cls._ps_release_pairs(igdb_game):
            try:
                ps_release_years.append(
                    datetime.fromtimestamp(ts, tz=dt_timezone.utc).year
                )
            except (ValueError, OSError):
                pass
        if not ps_release_years and igdb_game.get('first_release_date'):
            try:
                ps_release_years.append(
                    datetime.fromtimestamp(
                        igdb_game['first_release_date'], tz=dt_timezone.utc
                    ).year
                )
            except (ValueError, OSError):
                pass

        if concept.release_date and ps_release_years:
            concept_year = concept.release_date.year
            closest_year = min(ps_release_years, key=lambda y: abs(y - concept_year))
            if abs(closest_year - concept_year) <= 1:
                base += 0.05
                if debug:
                    steps.append(f'+0.05 year proximity ({concept_year} vs {closest_year})')
            elif debug:
                years_str = ','.join(str(y) for y in sorted(set(ps_release_years)))
                steps.append(f'skip year proximity ({concept_year} vs PS [{years_str}])')
        elif debug:
            missing = []
            if not concept.release_date:
                missing.append('concept.release_date')
            if not ps_release_years:
                missing.append('igdb release_dates / first_release_date')
            steps.append(f'skip year proximity (missing: {",".join(missing)})')

        # Modifier: publisher name match
        pub_matched = False
        if concept.publisher_name and igdb_game.get('involved_companies'):
            for ic in igdb_game['involved_companies']:
                company = ic.get('company', {})
                if ic.get('publisher') and company.get('name'):
                    pub_ratio = cls._fuzzy_title_match(
                        concept.publisher_name.lower(),
                        company['name'].lower()
                    )
                    if pub_ratio >= 0.80:
                        base += 0.05
                        pub_matched = True
                        if debug:
                            steps.append(f'+0.05 publisher match ({concept.publisher_name} ~ {company["name"]})')
                        break
        if debug and not pub_matched:
            if not concept.publisher_name:
                steps.append(f'skip publisher match (concept has no publisher_name)')
            else:
                steps.append(f'skip publisher match (no >=80% publisher match)')

        # Platform overlap is enforced by _pick_best_match (hard requirement).
        # No additional modifier needed here.

        # Modifier: addon penalty. IGDB category values that represent "not a
        # full standalone game you'd match against a PSN concept":
        #   1  DLC / Addon      - content attached to a base game
        #   2  Expansion        - content attached to a base game
        #   5  Mod              - community modification, not a game
        #   7  Season           - seasonal pass / subscription content
        #   14 Update           - patch / update
        # Remaster (9), Remake (8), Port (11), Standalone Expansion (4),
        # Episode (6), Expanded Game (10), and Fork (12) are all FULL games
        # with their own trophy lists and should not be penalized. Bundle (3)
        # and Pack (13) are compilations surfaced via is_likely_compilation.
        category = cls._extract_game_category(igdb_game) or 0
        if category in _ADDON_CATEGORY_IDS:
            base -= 0.15
            if debug:
                steps.append(f'-0.15 addon penalty (category={category})')

        final = max(0.0, min(1.0, base))
        if debug:
            print(f'    [{igdb_name}] {" | ".join(steps)} -> {final:.2f}')
        return final

    @classmethod
    def _fuzzy_title_match(cls, title1, title2):
        """Calculate string similarity between two titles.

        Normalizes both titles before comparison to handle case differences,
        platform suffixes, and unicode characters.
        """
        if not title1 or not title2:
            return 0.0
        t1 = cls._normalize_title(title1)
        t2 = cls._normalize_title(title2)
        if t1 == t2:
            return 1.0
        return SequenceMatcher(None, t1, t2).ratio()

    # Regex to strip platform suffixes from PSN titles. Handles both single
    # platforms ("Foo PS4", "Foo (PS4)") and multi-platform lists as PP_ stub
    # concepts get: "Foo (PS3, PS4, PSVITA)".
    _PLATFORM_SUFFIX_RE = re.compile(
        r'\s*[\-–—]?\s*\(?\s*'
        r'(?:PS[12345]|PS4\s*&\s*PS5|PlayStation\s*[12345V]|PSVR2?|PS\s*Vita|PSP)'
        r'(?:\s*,\s*(?:PS[12345]|PS4\s*&\s*PS5|PlayStation\s*[12345V]|PSVR2?|PS\s*Vita|PSP))*'
        r'\s*\)?\s*$',
        re.IGNORECASE,
    )

    # Note: previously had _EDITION_SUFFIX_RE here that stripped "Deluxe
    # Edition / Digital Edition / GOTY Edition / Remastered / Director's Cut
    # / ..." from search titles. Removed: PSN trophy-group titles are literal,
    # if the trophy group is named "Foo Deluxe Edition" PSN means it. Stripping
    # risked matching the wrong IGDB entry (especially for Remastered and
    # Director's Cut, which IGDB models as separate entries — id 5328 for The
    # Last of Us Remastered is NOT the same entry as id 1009 for the original).
    # IGDB's fuzzy search + our containment-based scoring handles edition-name
    # searches that need to match a non-edition IGDB entry just fine.

    # Regex to strip trailing year in parentheses: "Alone in the Dark 2 (1996)"
    _YEAR_SUFFIX_RE = re.compile(r'\s*\(\d{4}\)\s*$')

    # Brand prefixes that IGDB typically doesn't include
    _BRAND_PREFIX_RE = re.compile(
        r'^(?:Disney[•·]?Pixar\s+|Disney\s+|Marvel.s\s+|LEGO\s+)',
        re.IGNORECASE,
    )

    @classmethod
    def _extract_series_prefix(cls, title):
        """Extract the series name before the first colon or dash separator.

        "Sly 3: Honour Among Thieves" -> "sly 3"
        "Assassin's Creed - Discovery Tour" -> "assassin's creed"
        "The Last of Us Part II" -> None (no separator)

        Returns cleaned prefix suitable for IGDB search, or None if no separator found.
        """
        # Split on separators BEFORE stripping special chars
        for sep in (':', ' - ', ' – ', ' — '):
            if sep in title:
                prefix = title.split(sep)[0].strip()
                if len(prefix) >= 3:
                    return cls._clean_title_for_search(prefix)
        return None

    @classmethod
    def _normalize_title(cls, text):
        """Normalize a game title for comparison (not for search queries).

        Lowercases, strips platform/edition/year suffixes, normalizes unicode.
        Used for confidence scoring, not for IGDB API queries.
        """
        # Strip trademark/copyright glyphs BEFORE unicode normalization —
        # NFKD on Latin text compatibility-decomposes them into letters
        # (™ → "TM", ® → "R", © → "C"), which corrupts similarity scoring
        # because the IGDB-side names won't contain those letters.
        for ch in ('™', '®', '©'):
            text = text.replace(ch, '')
        # Normalize unicode (CJK-safe — see _unicode_normalize_for_matching).
        text = cls._unicode_normalize_for_matching(text)
        text = text.lower().strip()
        # Strip suffixes
        text = cls._PLATFORM_SUFFIX_RE.sub('', text)
        text = cls._YEAR_SUFFIX_RE.sub('', text)
        # Strip brand prefixes
        text = cls._BRAND_PREFIX_RE.sub('', text)
        # Collapse whitespace
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    @classmethod
    def _pick_search_title(cls, concept):
        """Choose the IGDB search input for a concept.

        Rule:
        - If the concept has multiple Games with distinct cleaned title_names,
          use `concept.unified_title`. Distinct titles are a strong signal that
          PSN grouped multiple games into one concept (compilation candidate),
          and the concept-level name is usually the compilation's umbrella
          title that IGDB indexes as a Bundle entry.
        - Otherwise use the most-recently-released Game's `title_name`, picked
          by platform priority (PS5 > PS4 > PS3 > ...). Game title_name is
          typically richer than concept.unified_title, which PSN sometimes
          returns sparsely (especially for Asian-region titles).
        - Fall back to `concept.unified_title` if no games are attached or
          the picked game has an empty title.
        """
        from trophies.util_modules.constants import PLATFORM_PRIORITY_ORDER

        games = list(concept.games.all())
        if not games:
            return concept.unified_title

        # Compilation-candidate check: distinct cleaned title_names on
        # multiple Games points at a compilation concept.
        distinct_cleaned = {
            cls._clean_title_for_search(g.title_name)
            for g in games
            if g.title_name
        }
        distinct_cleaned.discard('')
        if len(distinct_cleaned) >= 2:
            return concept.unified_title or games[0].title_name or ''

        # Single-game concept (or regional/platform variants with the same
        # cleaned title): pick the Game from the newest platform and use its
        # raw title_name.
        def platform_rank(game):
            for idx, platform in enumerate(PLATFORM_PRIORITY_ORDER):
                if game.title_platform and platform in game.title_platform:
                    return idx
            return len(PLATFORM_PRIORITY_ORDER)

        picked = min(games, key=platform_rank)
        return picked.title_name or concept.unified_title or ''

    @classmethod
    def _extract_trophy_group_title(cls, game):
        """Return the trophy-group title for a Game's base trophy group.

        The base group's `trophy_group_id` is 'default' in PSN's trophy
        endpoint. Falls back to the lowest trophy_group_id (sorted
        lexicographically) when 'default' isn't present, and finally to
        any group with a non-empty name.

        This is the canonical Game name signal: it comes from PSN's trophy
        endpoint, is not touched by our title cleanup workflows, and is
        region-stable in a way `Game.title_name` and `Concept.unified_title`
        are not. Used by `match_game` for IGDB matching during anchor
        migration.

        Returns:
            str: The trophy-group name, or '' if no usable name exists.
        """
        if not game.pk:
            return ''
        default_group = game.trophy_groups.filter(
            trophy_group_id='default'
        ).first()
        if default_group and default_group.trophy_group_name:
            return default_group.trophy_group_name
        fallback = (
            game.trophy_groups.exclude(trophy_group_name='')
            .order_by('trophy_group_id')
            .first()
        )
        if fallback:
            return fallback.trophy_group_name
        return ''

    @staticmethod
    def _detect_cjk_script(text):
        """Return 'japanese', 'korean', 'chinese', or None based on script.

        Priority: hangul (unambiguously Korean) > kana (unambiguously Japanese
        since kanji alone is ambiguous between the two) > pure hanzi (probably
        Chinese, since Japanese titles almost always include at least some kana).
        """
        if not text:
            return None
        if re.search(r'[\uAC00-\uD7AF\u1100-\u11FF\u3130-\u318F]', text):
            return 'korean'
        if re.search(r'[\u3040-\u309F\u30A0-\u30FF]', text):
            return 'japanese'
        if re.search(r'[\u4E00-\u9FFF\u3400-\u4DBF]', text):
            return 'chinese'
        return None

    @classmethod
    def _try_romanize(cls, text):
        """Romanize a CJK-containing string using an offline library.

        IGDB's public API indexes most non-Latin titles under their romanized
        Western-release name (verified: "流行り神 １・２・３パック" has name
        "Hayarigami 1, 2, 3 Pack" in IGDB's `/games` payload with NO alt-name
        back to the Japanese form). Searching with the native characters
        returns zero matches no matter how we clean the query — the bridge
        has to happen on our side.

        Uses pykakasi for Japanese (high hit rate — many JP games release
        under romanized titles), pypinyin for Chinese (lower hit rate — most
        CN entries are translations not romanizations, but non-zero), and
        hangul-romanize for Korean (medium hit rate).

        Returns (romanized_str, script) or (None, None) when no CJK content
        is detected or the romanizer fails.
        """
        script = cls._detect_cjk_script(text)
        if not script:
            return None, None
        try:
            if script == 'japanese':
                import pykakasi
                kks = pykakasi.kakasi()
                parts = kks.convert(text)
                romanized = ' '.join(
                    item['hepburn'] for item in parts if item.get('hepburn')
                )
            elif script == 'chinese':
                from pypinyin import pinyin, Style
                parts = pinyin(text, style=Style.NORMAL, errors='default')
                romanized = ' '.join(p[0] for p in parts if p and p[0])
            elif script == 'korean':
                from hangul_romanize import Transliter
                from hangul_romanize.rule import academic
                romanized = Transliter(academic).translit(text)
            else:
                return None, None
        except Exception:
            logger.exception(f'Romanization failed for {script!r} text: {text!r}')
            return None, None

        # Clean up: strip non-Latin punctuation that leaked through (middle
        # dots from Japanese titles, stray spaces around them), collapse
        # whitespace, trim. IGDB search won't know what to do with ・ either.
        romanized = romanized.replace('\u30FB', ' ')  # Japanese middle dot
        romanized = romanized.replace('\u00B7', ' ')  # General middle dot
        romanized = ' '.join(romanized.split())
        return (romanized or None), script

    @staticmethod
    def _unicode_normalize_for_matching(text):
        """Normalize unicode for title matching with CJK-safe behavior.

        NFKD + combining-mark strip is great for Latin accents (é → e) but
        destroys Japanese katakana: パ (U+30D1 "pa") decomposes to ハ
        (U+30CF "ha") + ゚ (U+309A combining handakuten), and stripping the
        mark leaves "ha" — a semantically different syllable. Same applies
        to hiragana dakuten, Hangul Jamo, etc.

        When the text contains CJK characters, use NFKC instead. NFKC still
        does the compatibility conversions we want (fullwidth １ → 1) but
        preserves precomposed characters, so パ stays パ. For pure Latin
        text we keep the accent-stripping behavior unchanged.
        """
        if _CJK_PATTERN.search(text):
            return unicodedata.normalize('NFKC', text)
        text = unicodedata.normalize('NFKD', text)
        return ''.join(c for c in text if not unicodedata.combining(c))

    @classmethod
    def _clean_title_for_search(cls, text):
        """Clean a title for use in IGDB Apicalypse search queries.

        Strips platform suffixes, Apicalypse-breaking characters, and
        unicode noise. IGDB search is fuzzy so this improves match rates.
        """
        # IMPORTANT: trademark/copyright glyphs (™ ® ©) MUST be stripped
        # BEFORE unicode normalization. _unicode_normalize_for_matching uses
        # NFKD on Latin text, which compatibility-decomposes ™ → "TM",
        # ® → "R", © → "C". If we stripped ™ after that, the letters would
        # remain and corrupt the search ("South Park™" → "south parktm",
        # which IGDB has no record of). Apicalypse-breaking chars like
        # `:` `(` `)` etc. also go in the same pre-normalize pass for
        # consistency.
        for ch in (':', ';', '"', '\\', '(', ')', '{', '}', '[', ']', '•', '™', '®', '©'):
            text = text.replace(ch, '')
        # Normalize unicode (CJK-safe — see _unicode_normalize_for_matching).
        text = cls._unicode_normalize_for_matching(text)
        # Strip suffixes
        text = cls._PLATFORM_SUFFIX_RE.sub('', text)
        text = cls._YEAR_SUFFIX_RE.sub('', text)
        # Strip brand prefixes
        text = cls._BRAND_PREFIX_RE.sub('', text)
        # Lowercase: IGDB search handles all-caps poorly
        text = text.lower()
        # Split compound brand names that PSN smushes together but IGDB
        # writes as two words. SNK's "NEOGEO" / "Neogeo" is the verified
        # case; IGDB consistently uses "Neo Geo" (two words). The fuzzy-
        # match ratio between "neogeo" and "neo geo" is borderline and
        # tanks recall when the smushed variant is searched.
        text = re.sub(r'\bneogeo\b', 'neo geo', text)
        # Strip PSN trophy-group-title noise patterns that aren't part of
        # the actual game name (e.g. PSN names the default group
        # "<Game> Trophies" or "Trophies for <Game>" — neither variant
        # appears on IGDB, so leaving them in tanks the search recall).
        # Applied after lowercase so the regexes don't need IGNORECASE.
        # Guarded against producing an empty string: if stripping would
        # leave nothing useful, skip the strip (the original cleaned
        # title is a better search input than empty).
        stripped = _TROPHY_GROUP_NOISE_SUFFIX_RE.sub('', text)
        stripped = _TROPHY_GROUP_NOISE_PREFIX_RE.sub('', stripped)
        if stripped.strip():
            text = stripped
        # Collapse whitespace
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    # -----------------------------------------------------------------------
    # Processing
    # -----------------------------------------------------------------------

    @classmethod
    def process_match(cls, concept, igdb_data, confidence, method):
        """Create or update an IGDBMatch record and apply enrichment if auto-accepted.

        Returns:
            IGDBMatch: The created/updated match record
        """
        if confidence >= settings.IGDB_AUTO_ACCEPT_THRESHOLD:
            status = 'auto_accepted'
        else:
            status = 'pending_review'

        igdb_id = igdb_data['id']

        # NOTE: sibling-concept detection used to create a GameFamilyProposal
        # here. Post Phase 2.6, GameFamily is keyed on IGDB id and linking
        # happens deterministically in _link_concept_to_family during
        # _apply_enrichment. No proposals, no fuzzy matching — same IGDB id
        # unambiguously means same family.

        # Fetch time-to-beat from separate endpoint
        ttb = cls._fetch_time_to_beat(igdb_id)
        igdb_data['_time_to_beat'] = ttb

        parsed = cls._parse_game_data(igdb_data)

        igdb_match, created = IGDBMatch.objects.update_or_create(
            concept=concept,
            defaults={
                'igdb_id': igdb_data['id'],
                'igdb_name': igdb_data.get('name', ''),
                'igdb_slug': igdb_data.get('slug', ''),
                'match_confidence': confidence,
                'match_method': method,
                'status': status,
                'raw_response': igdb_data,
                'game_category': parsed['game_category'],
                'igdb_summary': parsed['summary'],
                'igdb_storyline': parsed['storyline'],
                'time_to_beat_hastily': parsed['time_to_beat_hastily'],
                'time_to_beat_normally': parsed['time_to_beat_normally'],
                'time_to_beat_completely': parsed['time_to_beat_completely'],
                'igdb_first_release_date': parsed['first_release_date'],
                'igdb_ps_release_dates': parsed['ps_release_dates'],
                'game_engine_name': parsed['game_engine_name'],
                'igdb_cover_image_id': parsed['cover_image_id'],
                'franchise_names': parsed['franchise_names'],
                'similar_game_igdb_ids': parsed['similar_game_igdb_ids'],
                'external_urls': parsed['external_urls'],
                'igdb_screenshot_image_ids': parsed['igdb_screenshot_image_ids'],
                'igdb_artwork_image_ids': parsed['igdb_artwork_image_ids'],
                'igdb_video_youtube_ids': parsed['igdb_video_youtube_ids'],
                'is_likely_compilation': cls._is_compilation_response(igdb_data),
                'last_synced_at': datetime.now(dt_timezone.utc),
            },
        )

        if status in ('auto_accepted', 'accepted'):
            cls._apply_enrichment(igdb_match, igdb_data)
            # Re-evaluate shovelware now that the concept has a trusted
            # primary developer. Covers the case where rule 1 flagged the
            # concept before this match existed (e.g. earn rate >= 80% at
            # platinum sync, match arriving later in the pipeline).
            from trophies.services.shovelware_detection_service import ShovelwareDetectionService
            ShovelwareDetectionService.on_igdb_match_trusted(concept)

            # Sync Concept.release_date from IGDB when the concept has none.
            # PSN-storefront concepts get release_date set by live sync, but
            # IGDB-anchored concepts (created via anchor_concepts ->
            # `Concept.objects.create(concept_id=...)`) start with no
            # release_date. Without this, Badge.update_most_recent_concept
            # picks None for any badge whose stages are populated entirely
            # by anchored concepts (Max(release_date) across all-None is
            # None), and the badge list cover art disappears. Only fills
            # when currently None so we don't overwrite a deliberately-set
            # value on PSN-anchored concepts.
            if concept.release_date is None and igdb_match.igdb_first_release_date:
                concept.release_date = igdb_match.igdb_first_release_date
                concept.save(update_fields=['release_date'])

            # NOTE: bg_url is NO LONGER backfilled from IGDB. It holds genuine PSN GAMEHUB art
            # only (or stays empty). Landscape imagery is assembled live by `Concept.landscape_urls`
            # / `get_landscape_url` (IGDB screenshots -> artworks -> bg_url fallback), so eagerly
            # caching an IGDB artwork here just poisoned bg_url (IGDB artworks can be transparent
            # title logos) and stole the front slot of the landscape chain. Consumers read the
            # assembler, not bg_url directly.

        return igdb_match

    # IGDB platform ID -> PlatPursuit title_platform string
    IGDB_VR_PLATFORMS = {
        165: 'PSVR',
        390: 'PSVR2',
    }

    @classmethod
    def _wipe_concept_enrichment(cls, concept):
        """Reset a concept's IGDB-derived enrichment to an empty baseline.

        Deletes the concept-scoped through-rows (ConceptCompany,
        ConceptGenre, ConceptTheme, ConceptEngine, ConceptFranchise) AND
        clears the Concept.igdb_genres / igdb_themes JSON denorms so the two
        representations stay consistent. The underlying Company / Genre /
        Theme / GameEngine / Franchise records are shared site-wide and stay
        put — we only remove this concept's links.

        Used in two situations: as the pre-wipe inside `_apply_enrichment`
        (so a rebuild can't duplicate a prior match's rows), and when a
        concept transitions to unmatched (so it doesn't keep displaying the
        developers/genres/etc. of a match it no longer has).

        Returns a dict of {model_name: deleted_count} for reporting (the JSON
        denorm reset is not counted).
        """
        from trophies.models import (
            ConceptCompany, ConceptGenre, ConceptTheme,
            ConceptEngine, ConceptFranchise,
        )
        deleted = {}
        for model, key in [
            (ConceptCompany, 'companies'),
            (ConceptGenre, 'genres'),
            (ConceptTheme, 'themes'),
            (ConceptEngine, 'engines'),
            (ConceptFranchise, 'franchises'),
        ]:
            # A franchises-locked concept keeps its hand-curated franchise/
            # collection links + is_excluded / is_spinoff overrides; the rest
            # of enrichment still refreshes.
            if model is ConceptFranchise and concept.franchises_locked:
                deleted[key] = 0
                continue
            count, _ = model.objects.filter(concept=concept).delete()
            deleted[key] = count

        # Clear the JSON denorms to match the now-empty normalized tables.
        # Only write when there's something to clear (avoids a needless
        # UPDATE on concepts that never populated them). On the
        # `_apply_enrichment` rebuild path `_update_concept_fields` re-sets
        # these from the new match immediately after.
        update_fields = []
        if concept.igdb_genres:
            concept.igdb_genres = []
            update_fields.append('igdb_genres')
        if concept.igdb_themes:
            concept.igdb_themes = []
            update_fields.append('igdb_themes')
        if update_fields:
            concept.save(update_fields=update_fields)

        return deleted

    @classmethod
    def _apply_enrichment(cls, igdb_match, igdb_data=None, skip_wipe=False,
                          fetch_memberships=True):
        """Apply IGDB enrichment data to the Concept and create Company/ConceptCompany records.

        Called on auto_accepted matches and when admin approves pending matches.

        `skip_wipe=True` is intended for bulk callers (e.g. the
        `rebuild_concept_enrichment` command) that have already issued a
        catalog-wide wipe before the rebuild loop and don't need the
        per-concept safety net. Default False preserves the live-path
        guarantee that `_apply_enrichment` leaves the concept's enrichment
        identical to the IGDB response, regardless of prior state.

        `fetch_memberships=False` (the cache-based rebuild commands) skips the
        per-collection spin-off IGDB lookup so a "no API" rebuild stays offline;
        re-run `backfill_collection_spinoffs` afterward to repopulate is_spinoff.
        """
        if igdb_data is None:
            igdb_data = igdb_match.raw_response

        concept = igdb_match.concept

        # Clear stale through-rows from any prior match. The underlying
        # Company/Genre/Theme/Engine/Franchise records are shared global
        # data — we only drop the concept's links. Without this, a concept
        # that moves from IGDB #A to #B would carry A's developers, genres
        # and franchises forward alongside B's, doubling everything up.
        if not skip_wipe:
            cls._wipe_concept_enrichment(concept)

        # Create/update Company records and ConceptCompany entries
        cls._create_concept_companies(concept, igdb_data.get('involved_companies', []))

        # Update Concept fields (JSON fields for backward compatibility)
        cls._update_concept_fields(concept, igdb_data)

        # Create normalized Genre/Theme/Engine records
        cls._create_normalized_tags(concept, igdb_data)

        # Create normalized Franchise records (skipped entirely when the concept's
        # franchise/collection links are locked for manual curation).
        if not concept.franchises_locked:
            cls._create_concept_franchises(concept, igdb_data, fetch_memberships=fetch_memberships)

        # Add VR platforms to Games that are missing them
        cls._apply_vr_platforms(concept, igdb_data)

        # Promote CJK concept + game titles to the IGDB English name so
        # discovery, search, and admin views show the Western release name
        # instead of the native-language form.
        cls._promote_cjk_titles_to_english(igdb_match, igdb_data)

        # Auto-link this concept into its IGDB-id-keyed GameFamily. New
        # family created if this is the first concept; existing family
        # joined otherwise. IGDB id is the single source of truth for
        # family grouping post Phase 2.6.
        cls._link_concept_to_family(igdb_match, igdb_data)

    @classmethod
    def _promote_cjk_titles_to_english(cls, igdb_match, igdb_data):
        """Rewrite Concept.unified_title and associated Game.title_name(s)
        to the IGDB English name when the concept title contains CJK
        characters. Games get lock_title=True so future PSN syncs don't
        clobber the promotion back to the native title.

        The native-language title is never lost — it's preserved in
        IGDBMatch.raw_response.game_localizations, which is the Tier 2
        source the enrichment pass populates on every match.
        """
        concept = igdb_match.concept
        igdb_name = igdb_data.get('name') or igdb_match.igdb_name
        if not igdb_name:
            return
        if not concept.unified_title or not _CJK_PATTERN.search(concept.unified_title):
            # Only promote CJK titles — Latin titles don't need a rewrite.
            return

        # Rewrite the concept.
        old_concept_title = concept.unified_title
        concept.unified_title = igdb_name
        concept.save(update_fields=['unified_title'])
        logger.info(
            f'Promoted concept {concept.concept_id} title: '
            f'"{old_concept_title}" -> "{igdb_name}"'
        )

        # Rewrite associated games whose title is still CJK. Skip games
        # already locked (admin override) or non-CJK.
        for game in concept.games.all():
            if game.lock_title:
                continue
            if not game.title_name or not _CJK_PATTERN.search(game.title_name):
                continue
            old_game_title = game.title_name
            game.title_name = igdb_name
            game.lock_title = True
            game.save(update_fields=['title_name', 'lock_title'])
            logger.info(
                f'Promoted game {game.np_communication_id} title: '
                f'"{old_game_title}" -> "{igdb_name}" (lock_title=True)'
            )

    @classmethod
    def _link_concept_to_family(cls, igdb_match, igdb_data):
        """Link the concept to its IGDB-id-keyed GameFamily.

        Post Phase 2.6, GameFamily is keyed on IGDB id — one family per IGDB
        game, holding all concepts (regional variants, platform variants,
        stubs) that matched to that game. Creation is deterministic:
        get_or_create by igdb_id.

        The family key resolves through `_resolve_canonical_igdb_id` so
        ports/remakes/remasters and version editions collapse into the same
        family as their original entry. Each derivative release keeps its
        own IGDBMatch row (with its own platforms, release date, companies)
        but shares a family with the base game.

        Also handles the ID-migration case: if this concept's prior family
        is different from the target and no other concepts remain in it,
        the old family is deleted as an orphan. Covers both the rare case
        where IGDB merges two entries (12345 → 67890) and the common case
        where a concept was family-linked under its own id before this
        canonical-id resolution existed.
        """
        concept = igdb_match.concept
        if not igdb_match.igdb_id:
            return  # No match → no family

        igdb_id, canonical_data = cls._resolve_canonical_igdb_data(
            igdb_data, igdb_match.igdb_id
        )

        from trophies.models import GameFamily
        # When the canonical resolves upward, name the family after the
        # TOPMOST ancestor's data (returned by the recursive walk). Falling
        # back to the immediate parent_game / version_parent dict embedded
        # in the derivative's payload only names the first hop, not the
        # topmost — that bug previously gave 3-tier chains like
        # PS5 Port -> PS3 Remake -> Original the Remake's name.
        canonical_name = None
        if canonical_data:
            canonical_name = canonical_data.get('name')
        if not canonical_name and igdb_id != igdb_match.igdb_id:
            # Parent fetch failed mid-walk or hit a depth/cycle guard.
            # Best effort: try the immediate parent dict on the derivative.
            parent_obj = igdb_data.get('version_parent') or igdb_data.get('parent_game')
            if isinstance(parent_obj, dict):
                canonical_name = parent_obj.get('name')
        if not canonical_name:
            canonical_name = igdb_data.get('name') or igdb_match.igdb_name or f'IGDB #{igdb_id}'

        # Extract denormalized origin_* snapshot from the canonical payload.
        # When canonical_data is None (depth/cycle guard tripped, or a parent
        # fetch failed mid-walk), origin_fields is empty and we DON'T touch
        # any pre-existing origin_* values on the family.
        origin_fields = cls._origin_fields_from_canonical(canonical_data)

        family_defaults = {
            'canonical_name': canonical_name,
            'is_verified': True,
            **origin_fields,
        }
        family, created = GameFamily.objects.get_or_create(
            igdb_id=igdb_id,
            defaults=family_defaults,
        )
        # Keep canonical_name + origin_* fields in sync with IGDB if the
        # family pre-dates our first sight of the data (e.g. backfill
        # ordering). Don't touch admin-edited canonical_name.
        if not created:
            update_fields = []
            if not family.admin_notes and family.canonical_name != canonical_name:
                family.canonical_name = canonical_name
                update_fields.append('canonical_name')
            for field_name, value in origin_fields.items():
                if getattr(family, field_name) != value:
                    setattr(family, field_name, value)
                    update_fields.append(field_name)
            if update_fields:
                family.save(update_fields=update_fields)

        old_family = None
        if concept.family_id and concept.family_id != family.pk:
            old_family = concept.family

        if concept.family_id != family.pk:
            concept.family = family
            concept.save(update_fields=['family'])
            logger.info(
                f'Linked concept {concept.concept_id} to GameFamily '
                f'#{family.pk} ("{family.canonical_name}", igdb_id={igdb_id})'
            )

        # Clean up orphan family if this was its last member.
        if old_family is not None and old_family.concepts.count() == 0:
            logger.info(
                f'Deleting orphan GameFamily #{old_family.pk} '
                f'("{old_family.canonical_name}") — last member migrated.'
            )
            old_family.delete()

    @classmethod
    def _create_concept_companies(cls, concept, involved_companies):
        """Create Company and ConceptCompany records from IGDB involved_companies data.

        IGDB sometimes splits a single company's roles across multiple
        involved_companies rows (e.g. one row with developer=True, a second
        row with publisher=True, both for the same studio). The naive
        per-row update_or_create overwrites earlier flags with later ones
        and silently loses roles. We OR-merge all four role flags per
        IGDB company id before writing, so a studio that both develops
        and publishes ends up with both flags True.
        """
        if not involved_companies:
            return

        merged: dict[int, dict] = {}
        for ic in involved_companies:
            company_data = ic.get('company')
            if not company_data or not isinstance(company_data, dict) or 'name' not in company_data:
                continue
            igdb_company_id = company_data.get('id')
            if igdb_company_id is None:
                continue

            entry = merged.setdefault(igdb_company_id, {
                'company_data': company_data,
                'is_developer': False,
                'is_publisher': False,
                'is_porting': False,
                'is_supporting': False,
            })
            entry['is_developer'] = entry['is_developer'] or bool(ic.get('developer'))
            entry['is_publisher'] = entry['is_publisher'] or bool(ic.get('publisher'))
            entry['is_porting'] = entry['is_porting'] or bool(ic.get('porting'))
            entry['is_supporting'] = entry['is_supporting'] or bool(ic.get('supporting'))

        for entry in merged.values():
            company = cls._get_or_create_company(entry['company_data'])
            if not company:
                continue

            try:
                ConceptCompany.objects.update_or_create(
                    concept=concept,
                    company=company,
                    defaults={
                        'is_developer': entry['is_developer'],
                        'is_publisher': entry['is_publisher'],
                        'is_porting': entry['is_porting'],
                        'is_supporting': entry['is_supporting'],
                    },
                )
            except IntegrityError:
                logger.warning(f'Duplicate ConceptCompany for concept={concept.pk}, company={company.pk}')

    @classmethod
    def _company_slug(cls, raw_slug, name, igdb_id):
        """A URL-safe, unique slug for the Company with `igdb_id`.

        Some IGDB slugs carry characters the `<slug:>` URL converter rejects, which raised NoReverseMatch
        wherever that company page was linked. So the IGDB slug goes through slugify() (idempotent for clean
        ones), falling back to the name, then to `company-<id>`. `Company.slug` is unique: the first
        candidate no OTHER company holds wins (the slug, `-<igdb id>` appended, `company-<igdb id>`: the same
        first three as migration 0343), so a refresh keeps the slug the migration gave it. The company's own
        row never counts as a clash. One query on the normal path.
        """
        from trophies.models import Company
        max_length = Company._meta.get_field('slug').max_length

        def fit(slug, suffix=''):
            # A cut can leave a trailing separator, which slugify would not produce.
            return slug[:max_length - len(suffix)].rstrip('-_') + suffix

        base = fit(slugify(raw_slug or '') or slugify(name or '') or f'company-{igdb_id}')
        candidates = [base, fit(base, f'-{igdb_id}'), f'company-{igdb_id}']
        taken = set(
            Company.objects.filter(slug__in=candidates).exclude(igdb_id=igdb_id).values_list('slug', flat=True)
        )
        free = next((slug for slug in candidates if slug not in taken), None)
        if free is not None:
            return free
        # Practically unreachable: another company holds all three. Keep this company's own `company-<id>-N`
        # (0343 may have given it `company-<igdb id>-<pk>`) rather than move its URL on every refresh.
        prefix = f'company-{igdb_id}-'
        own = Company.objects.filter(igdb_id=igdb_id, slug__startswith=prefix).values_list('slug', flat=True).first()
        if own:
            return own
        taken = set(
            Company.objects.filter(slug__startswith=prefix).exclude(igdb_id=igdb_id).values_list('slug', flat=True)
        )
        return next(f'{prefix}{n}' for n in itertools.count(2) if f'{prefix}{n}' not in taken)

    @classmethod
    def _upsert_company(cls, igdb_id, raw_slug, name, defaults, *, update):
        """`update_or_create` (or `get_or_create`) a Company with a unique slug, retrying once.

        The slug is checked, then written, so two enrichments creating clashing companies at once (or two
        creating the SAME company) can both pass the check and one hits the unique constraint. Django's
        get_or_create / update_or_create already write inside their own savepoint, so the failure does not
        poison a surrounding transaction; the retry re-reads, then finds the company the other run made or
        picks the next free slug. Without it the IntegrityError escaped the live enrichment path after the
        concept's old enrichment was already wiped.

        The slug is passed as a callable: Django resolves it only when it writes the row, so a get_or_create
        that finds the company (the common parent case) never pays for the slug query."""
        from trophies.models import Company
        method = Company.objects.update_or_create if update else Company.objects.get_or_create
        for attempt in range(2):
            try:
                company, _ = method(
                    igdb_id=igdb_id,
                    defaults={**defaults, 'slug': lambda: cls._company_slug(raw_slug, name, igdb_id)},
                )
                return company
            except IntegrityError:
                if attempt:
                    raise

    @classmethod
    def _get_or_create_company(cls, company_data):
        """Get or create a Company record from IGDB company data.

        Handles the parent company relationship and merger chain.

        Returns:
            Company or None
        """
        igdb_id = company_data.get('id')
        if not igdb_id:
            return None

        # Handle parent company first (if expanded in response)
        parent = None
        parent_data = company_data.get('parent')
        if isinstance(parent_data, dict) and parent_data.get('id'):
            parent = cls._upsert_company(
                parent_data['id'], parent_data.get('slug'), parent_data.get('name'),
                {'name': parent_data.get('name', f'Company {parent_data["id"]}')}, update=False,
            )

        # Parse start_date from IGDB timestamp
        start_date = None
        raw_start = company_data.get('start_date')
        if raw_start is not None:
            try:
                start_date = datetime.fromtimestamp(raw_start, tz=dt_timezone.utc).date()
            except (ValueError, OSError):
                pass

        # Parse change_date
        change_date = None
        raw_change = company_data.get('change_date')
        if raw_change is not None:
            try:
                change_date = datetime.fromtimestamp(raw_change, tz=dt_timezone.utc).date()
            except (ValueError, OSError):
                pass

        # Logo image ID
        logo_image_id = ''
        logo_data = company_data.get('logo')
        if isinstance(logo_data, dict):
            logo_image_id = logo_data.get('image_id', '')

        defaults = {
            'name': company_data.get('name', f'Company {igdb_id}'),
            'description': company_data.get('description', ''),
            'country': company_data.get('country'),
            'logo_image_id': logo_image_id,
            'company_size': company_data.get('company_size'),
            'start_date': start_date,
            'change_date': change_date,
        }

        if parent:
            defaults['parent'] = parent

        # Handle changed_company_id (merger/rename pointer)
        changed_id = company_data.get('changed_company_id')
        if changed_id:
            changed_company = Company.objects.filter(igdb_id=changed_id).first()
            if changed_company:
                defaults['changed_company'] = changed_company

        return cls._upsert_company(
            igdb_id, company_data.get('slug'), company_data.get('name'), defaults, update=True,
        )

    @classmethod
    def _update_concept_fields(cls, concept, igdb_data):
        """Update Concept's IGDB genre and theme JSON denorms from parsed data.

        Unconditional overwrite: if the new match has no genres/themes we
        write an empty list rather than leaving stale data from a prior
        match. Runs right after `_wipe_concept_enrichment` in
        `_apply_enrichment` (which also zeroes these denorms), repopulating
        them so the JSON stays consistent with the normalized tables.
        """
        genres = [g.get('name', '') for g in igdb_data.get('genres', []) if g.get('name')]
        themes = [t.get('name', '') for t in igdb_data.get('themes', []) if t.get('name')]

        update_fields = []
        if genres != (concept.igdb_genres or []):
            concept.igdb_genres = genres
            update_fields.append('igdb_genres')
        if themes != (concept.igdb_themes or []):
            concept.igdb_themes = themes
            update_fields.append('igdb_themes')

        if update_fields:
            concept.save(update_fields=update_fields)

    @classmethod
    def _create_normalized_tags(cls, concept, igdb_data):
        """Create normalized Genre, Theme, and GameEngine records from IGDB data.

        Parses the genres, themes, and game_engines arrays from igdb_data
        (which contain id, name, slug objects) and creates the corresponding
        model records plus through-model links to the Concept.
        """
        from trophies.models import (
            Genre, Theme, GameEngine, Company,
            ConceptGenre, ConceptTheme, ConceptEngine, EngineCompany,
        )

        # IGDB slugs occasionally contain URL-unsafe characters (e.g. the
        # engine "CTG (Core Technology Group)" yields slug
        # "ctg-(core-technology-group)" which breaks Django's slug URL
        # converter). We always run the IGDB slug through slugify() to
        # normalize — idempotent for already-clean slugs.
        for genre_data in igdb_data.get('genres', []):
            igdb_id = genre_data.get('id')
            name = genre_data.get('name', '')
            slug = slugify(genre_data.get('slug') or name)
            if not igdb_id or not name or not slug:
                continue
            try:
                genre, _ = Genre.objects.get_or_create(
                    igdb_id=igdb_id,
                    defaults={'name': name, 'slug': slug},
                )
            except IntegrityError:
                genre = Genre.objects.filter(slug=slug).first()
                if not genre:
                    continue
            ConceptGenre.objects.get_or_create(concept=concept, genre=genre)

        for theme_data in igdb_data.get('themes', []):
            igdb_id = theme_data.get('id')
            name = theme_data.get('name', '')
            slug = slugify(theme_data.get('slug') or name)
            if not igdb_id or not name or not slug:
                continue
            try:
                theme, _ = Theme.objects.get_or_create(
                    igdb_id=igdb_id,
                    defaults={'name': name, 'slug': slug},
                )
            except IntegrityError:
                theme = Theme.objects.filter(slug=slug).first()
                if not theme:
                    continue
            ConceptTheme.objects.get_or_create(concept=concept, theme=theme)

        # Engines: IGDB conflates runtime engines with dev tools (Sagebrush
        # lists Unity AND Photoshop AND Blender). Only take the first entry —
        # IGDB's ordering puts the real engine first in practice. Admin can
        # override manually for the rare edge cases.
        engines_list = igdb_data.get('game_engines', [])
        engine_data = engines_list[0] if engines_list else None
        if engine_data:
            igdb_id = engine_data.get('id')
            name = engine_data.get('name', '')
            slug = slugify(engine_data.get('slug') or name)
            description = engine_data.get('description') or ''
            logo_data = engine_data.get('logo') or {}
            logo_image_id = logo_data.get('image_id') or ''
            company_ids = engine_data.get('companies') or []

            if igdb_id and name and slug:
                try:
                    engine, created = GameEngine.objects.get_or_create(
                        igdb_id=igdb_id,
                        defaults={
                            'name': name,
                            'slug': slug,
                            'description': description,
                            'logo_image_id': logo_image_id,
                        },
                    )
                except IntegrityError:
                    engine = GameEngine.objects.filter(slug=slug).first()

                if engine:
                    # Backfill description/logo only when empty so we never
                    # clobber admin-curated values.
                    updates = {}
                    if description and not engine.description:
                        updates['description'] = description
                    if logo_image_id and not engine.logo_image_id:
                        updates['logo_image_id'] = logo_image_id
                    if updates:
                        for k, v in updates.items():
                            setattr(engine, k, v)
                        engine.save(update_fields=list(updates.keys()))

                    ConceptEngine.objects.get_or_create(concept=concept, engine=engine)

                    # Engine maker companies (Epic -> Unreal, Unity Tech -> Unity).
                    # IGDB gives us company IDs; we only link companies that
                    # already exist in our DB (enriched via involved_companies
                    # on some game — the usual case for major engines).
                    if company_ids:
                        for company in Company.objects.filter(igdb_id__in=company_ids):
                            EngineCompany.objects.get_or_create(
                                engine=engine, company=company,
                            )

    @classmethod
    def _create_concept_franchises(cls, concept, igdb_data, fetch_memberships=True):
        """Create Franchise and ConceptFranchise records from IGDB franchise/collection data.

        IGDB exposes ``franchise`` (singular) AND ``franchises`` (plural). Both
        arrays are walked equally — the writer no longer flags a "primary"
        franchise. Every IGDB-listed link becomes a ConceptFranchise row with
        ``is_excluded=False``. Admins can flip ``is_excluded=True`` on individual
        rows to hide bad links; combined with ``concept.franchises_locked=True``
        the override survives future enrichment refreshes. This writer NEVER
        touches ``is_excluded`` on existing rows — admin territory.

        ``fetch_memberships`` controls the per-collection spin-off lookup. The live
        enrichment path leaves it True (one extra /collection_memberships call when the
        game has collections). The CACHE-based rebuild commands pass False -- they are
        "no IGDB API" by contract, and the membership type isn't in raw_response anyway,
        so they reset is_spinoff to False and rely on ``backfill_collection_spinoffs`` to
        repopulate it from IGDB afterward.
        """
        from trophies.models import Franchise, ConceptFranchise

        # Build the source list. The singular `franchise` is included as its
        # own source (when present) so a Franchise record gets created for it
        # even when it isn't in the plural array.
        #
        # Dedup key is (igdb_id, source_type) — NOT igdb_id alone — because
        # IGDB franchises and collections live in separate ID namespaces.
        # Franchise id 222 is "NCAA"; collection id 222 is "Army of Two".
        # A bare-id dedup conflates them and corrupts links across the DB.
        singular_obj = igdb_data.get('franchise') or {}
        seen_keys = set()
        sources = []
        if singular_obj:
            sources.append(([singular_obj], 'franchise'))
        sources.append((igdb_data.get('franchises', []), 'franchise'))
        sources.append((igdb_data.get('collections', []), 'collection'))

        # Per-(game, collection) spin-off flags. The `collections` array is flat, so we
        # pull the membership types from the dedicated endpoint -- only on the live path
        # (fetch_memberships) and only when this game actually has collections (skip the
        # call otherwise). Keyed by collection igdb_id.
        spinoff_by_collection = {}
        game_igdb_id = igdb_data.get('id')
        if fetch_memberships and game_igdb_id and igdb_data.get('collections'):
            spinoff_by_collection = cls.fetch_collection_memberships(
                [game_igdb_id]
            ).get(game_igdb_id, {})

        for items, source_type in sources:
            for item in items:
                igdb_id = item.get('id')
                name = item.get('name', '')
                key = (igdb_id, source_type)
                if not igdb_id or not name or key in seen_keys:
                    continue
                seen_keys.add(key)
                slug = slugify(name) or f'{source_type}-{igdb_id}'
                try:
                    # The unique constraint on (igdb_id, source_type) makes
                    # this lookup correct — same numeric ID in the franchise
                    # namespace vs. collection namespace gets two distinct rows.
                    franchise, _ = Franchise.objects.get_or_create(
                        igdb_id=igdb_id,
                        source_type=source_type,
                        defaults={'name': name, 'slug': slug},
                    )
                except IntegrityError:
                    # Most likely a slug collision (different IGDB entity with
                    # the same slugified name, e.g. "South Park" exists as
                    # both a franchise and a collection). Could also be a race
                    # condition on the (igdb_id, source_type) constraint.
                    franchise = Franchise.objects.filter(
                        igdb_id=igdb_id, source_type=source_type,
                    ).first()
                    if not franchise:
                        # The (igdb_id, source_type) row doesn't exist yet —
                        # the IntegrityError was a slug collision. Retry with
                        # a disambiguated slug. Do NOT fall through to a bare
                        # slug lookup: that returns the WRONG Franchise row
                        # (e.g. the franchise-type "South Park" when we're
                        # trying to create the collection-type "South Park"),
                        # which would then mis-link this concept to the wrong
                        # source-type franchise via the get_or_create below.
                        dedup_slug = f'{slug}-{igdb_id}'
                        try:
                            franchise, _ = Franchise.objects.get_or_create(
                                igdb_id=igdb_id,
                                source_type=source_type,
                                defaults={'name': name, 'slug': dedup_slug},
                            )
                        except IntegrityError:
                            franchise = Franchise.objects.filter(
                                igdb_id=igdb_id, source_type=source_type,
                            ).first()
                            if not franchise:
                                continue
                # Spin-off applies only to collection memberships (franchises have no
                # membership type). Default False when this collection isn't in the map.
                desired_is_spinoff = (
                    source_type == 'collection'
                    and spinoff_by_collection.get(igdb_id, False)
                )
                cf, created = ConceptFranchise.objects.get_or_create(
                    concept=concept,
                    franchise=franchise,
                    defaults={'is_spinoff': desired_is_spinoff},
                )
                # If the row already existed with a stale spinoff flag, fix it.
                # NEVER touch `is_excluded` here — that's admin territory and
                # would otherwise be clobbered on every enrichment refresh.
                if not created and cf.is_spinoff != desired_is_spinoff:
                    cf.is_spinoff = desired_is_spinoff
                    cf.save(update_fields=['is_spinoff'])

    @classmethod
    def _apply_vr_platforms(cls, concept, igdb_data):
        """Add PSVR/PSVR2 to Game.title_platform for games IGDB identifies as VR.

        Sony does not provide VR platform info, so we fill the gap from IGDB.
        Only adds platforms, never removes.
        """
        igdb_platforms = igdb_data.get('platforms', [])
        if not igdb_platforms:
            return

        # Determine which VR platform strings to add
        vr_platforms_to_add = []
        for pid in igdb_platforms:
            # platforms can be ints (IDs) or dicts with 'id' key
            platform_id = pid if isinstance(pid, int) else pid.get('id') if isinstance(pid, dict) else None
            if platform_id in cls.IGDB_VR_PLATFORMS:
                vr_platforms_to_add.append(cls.IGDB_VR_PLATFORMS[platform_id])

        if not vr_platforms_to_add:
            return

        from trophies.models import Game
        for game in concept.games.all():
            added = False
            for vr_platform in vr_platforms_to_add:
                if vr_platform not in (game.title_platform or []):
                    if game.title_platform is None:
                        game.title_platform = []
                    game.title_platform.append(vr_platform)
                    added = True
            if added:
                game.save(update_fields=['title_platform'])
                logger.info(
                    f'Added VR platform(s) {vr_platforms_to_add} to game '
                    f'{game.np_communication_id} "{game.title_name}"'
                )

    @classmethod
    def _extract_game_category(cls, igdb_data):
        """Return the IGDB category integer ID from a game response, or None.

        IGDB v4 deprecated the flat `category` field in favor of `game_type`,
        which is a reference type returning `{id, type, ...}`. Prefer the new
        field, fall back to the legacy one for any old cached response that
        still has it. Same enum values in both paths (0=Main Game, 3=Bundle,
        8=Remake, etc.), so downstream consumers don't need to care which
        source populated it.
        """
        if not igdb_data:
            return None
        game_type = igdb_data.get('game_type')
        if isinstance(game_type, dict) and game_type.get('id') is not None:
            return game_type['id']
        return igdb_data.get('category')

    @classmethod
    def _is_compilation_response(cls, igdb_data):
        """Return True if an IGDB game response looks like a bundle/compilation.

        IGDB's game_type taxonomy has two values that indicate a multi-game
        compilation: 3 (Bundle) and 13 (Pack). We intentionally do not use the
        `bundles` field as a signal here because its direction is ambiguous
        (outbound "bundles containing me" vs inbound "members I contain") and
        that will be verified separately before Phase 5's splitting work.
        """
        return cls._extract_game_category(igdb_data) in (3, 13)

    @classmethod
    def _ps_release_records(cls, igdb_data):
        """Yield a full record dict for each PS-platform release_dates entry.

        Format:
          {"platform": <int>, "timestamp": <unix_int>,
           "status": <int|None>, "region": <int|None>}

        Captures EVERY PS-platform release_dates entry IGDB returns,
        including multi-region and multi-stage records (alpha, beta,
        full release, etc.). Single source of truth for storage,
        matcher, and display helpers. No per-platform deduplication
        happens here — that's a display concern, not a storage one.

        IGDB does NOT redundantly list PS4/PS5 alongside PSVR/PSVR2;
        VR games carry only the VR platform. Both VR ids are members
        of PS_PLATFORM_IDS, so VR-only games are included.

        `status` is the release_date_status enum id (1=Release,
        2=Alpha, etc., see IGDB_RELEASE_STATUS_NAMES). Will be None on
        rows enriched before `release_dates.status` was added to the
        IGDB query — they need an `enrich_from_igdb --refresh` to
        populate it.
        """
        for rd in igdb_data.get('release_dates') or []:
            plat = rd.get('platform')
            date = rd.get('date')
            if plat not in PS_PLATFORM_IDS or date is None:
                continue
            status_obj = rd.get('status') or {}
            status_id = status_obj.get('id') if isinstance(status_obj, dict) else None
            yield {
                'platform': plat,
                'timestamp': date,
                'status': status_id,
                'region': rd.get('region'),
            }

    @classmethod
    def _ps_release_pairs(cls, igdb_data):
        """Yield (platform_id, unix_timestamp) for each distinct PS release entry.

        Lightweight wrapper around `_ps_release_records` for callers
        that only need platform+date (the matcher, the earliest helper).
        Deduplicates exact (platform, timestamp) repeats — IGDB's data
        sometimes carries duplicate rows differing only by metadata we
        don't care about for matching.
        """
        seen = set()
        for record in cls._ps_release_records(igdb_data):
            key = (record['platform'], record['timestamp'])
            if key in seen:
                continue
            seen.add(key)
            yield key

    @classmethod
    def _earliest_ps_release_timestamp(cls, igdb_data):
        """Earliest IGDB release-date unix timestamp on any PlayStation platform.

        Returns the minimum across all PS release_dates entries. Falls
        back to the global `first_release_date` when IGDB has no
        per-platform PS data.

        Used for the canonical single-value `igdb_first_release_date`
        column. Note this can anchor to a beta/alpha date for stage-
        banded releases — that's by design for "first time PSN saw
        this game on any platform." If you want the actual launch
        date, read the per-platform display list instead.
        """
        timestamps = [ts for _, ts in cls._ps_release_pairs(igdb_data)]
        if timestamps:
            return min(timestamps)
        return igdb_data.get('first_release_date')

    @classmethod
    def _ps_release_dates_for_storage(cls, igdb_data):
        """Build the IGDBMatch.igdb_ps_release_dates payload.

        Captures EVERY distinct PS release_dates entry as
          {"platform": <int>, "date": "YYYY-MM-DD",
           "status": <int|None>, "region": <int|None>}
        sorted ascending by (date, platform, status, region).

        No per-platform dedup — full multi-region / multi-stage
        fidelity is preserved so future consumers (user-facing pages,
        analytics, etc.) have the raw data without re-fetching from
        IGDB. Display helpers collapse this list to one-row-per-
        platform at render time.
        """
        seen = set()
        entries = []
        for record in cls._ps_release_records(igdb_data):
            key = (
                record['platform'],
                record['timestamp'],
                record['status'],
                record['region'],
            )
            if key in seen:
                continue
            seen.add(key)
            try:
                iso = datetime.fromtimestamp(
                    record['timestamp'], tz=dt_timezone.utc
                ).date().isoformat()
            except (ValueError, OSError):
                continue
            entries.append({
                'platform': record['platform'],
                'date': iso,
                'status': record['status'],
                'region': record['region'],
            })
        entries.sort(key=lambda e: (
            e['date'], e['platform'], e['status'] or 0, e['region'] or 0,
        ))
        return entries

    @staticmethod
    def collapse_ps_release_dates_for_display(ps_release_dates):
        """Collapse the storage list to one entry per PS platform for display.

        The storage list captures every IGDB record (multi-region,
        multi-stage, etc.); display surfaces want a single "release
        date" per platform. Strategy per platform, in priority order:

          1. If any entry has status==Release (id=1), pick the earliest
             of those. The proper-data branch.

          2. Else, the cross-platform-coincidence heuristic: prefer the
             date that appears across the most other PS platforms.
             "Synchronized multi-platform launch" is overwhelmingly
             the true release; preceding single-platform dates are
             usually alphas/betas. Tiebreak earliest.

          3. Else (single-platform game with no status info), pick
             earliest. Best we can do without metadata.

        Returns a list sorted ascending by (date, platform).

        Going forward, status-aware enrichment makes branch #1 the
        common path. Branch #2 is the fallback for legacy rows whose
        raw_response was captured before `release_dates.status` was
        added to the query.
        """
        if not ps_release_dates:
            return []

        # Cross-platform coincidence counts: how many PS platforms
        # share each date.
        date_platforms = {}
        for entry in ps_release_dates:
            date_platforms.setdefault(entry['date'], set()).add(entry['platform'])

        by_platform = {}
        for entry in ps_release_dates:
            by_platform.setdefault(entry['platform'], []).append(entry)

        chosen = []
        for plat, plat_entries in by_platform.items():
            release_only = [
                e for e in plat_entries
                if e.get('status') == IGDB_RELEASE_STATUS_RELEASE
            ]
            if release_only:
                release_only.sort(key=lambda e: e['date'])
                chosen.append(release_only[0])
                continue

            plat_entries.sort(key=lambda e: (
                -len(date_platforms.get(e['date'], set())),
                e['date'],
            ))
            chosen.append(plat_entries[0])

        chosen.sort(key=lambda e: (e['date'], e['platform']))
        return chosen

    # game_type ids that indicate a derivative release pointing at a canonical
    # original via parent_game: 8=Remake, 9=Remaster, 10=Expanded Game
    # (Director's Cut / GOTY-style extended editions), 11=Port. DLC (1) and
    # Expansion (2) also populate parent_game but we don't want to collapse
    # those into the base game's family — the matcher's main-game filter
    # should already prevent DLC from reaching family linking, but we gate on
    # this set anyway for belt-and-suspenders.
    #
    # 4=Standalone Expansion is deliberately NOT here (owner's call, 2026-10):
    # it is a separate game sold on its own (Dishonored: Death of the
    # Outsider, Marvel's Spider-Man: Miles Morales), not another release of
    # its parent, so it is the canonical entry of its OWN family. The walk
    # stops there, which also means a remaster or port OF a standalone
    # expansion resolves to the expansion, never past it to the parent.
    _CANONICAL_PARENT_GAME_TYPES = frozenset({8, 9, 10, 11})

    # Cap on recursive parent walks. IGDB ancestry chains observed in the
    # wild rarely exceed 3 (e.g. PS5 Port -> PS3 Remake -> original), so
    # 10 is comfortable headroom while still preventing pathological loops
    # if the data is malformed.
    _CANONICAL_RESOLUTION_MAX_DEPTH = 10

    @classmethod
    def _resolve_canonical_igdb_id(cls, igdb_data, fallback_id):
        """Resolve the topmost canonical IGDB id for GameFamily keying.

        Thin wrapper around `_resolve_canonical_igdb_data` for callers that
        only need the id. See that method for the full algorithm.
        """
        canonical_id, _ = cls._resolve_canonical_igdb_data(igdb_data, fallback_id)
        return canonical_id

    @classmethod
    def _resolve_canonical_igdb_data(cls, igdb_data, fallback_id, _depth=0, _seen=None):
        """Recursively resolve the topmost canonical IGDB entry.

        Returns `(canonical_id, canonical_data)` where `canonical_data` is
        the topmost ancestor's full IGDB payload (with `_time_to_beat`
        injected by `fetch_full_game_data`), or None when the topmost id
        was reached without expansion (e.g. the input itself is canonical,
        or a parent fetch failed and we returned its id alone).

        IGDB models "same game, different release" via two fields:

          * `parent_game` — followed on Remakes (8), Remasters (9),
            Expanded Games / Director's Cuts (10), and Ports (11), pointing
            at the original entry. IGDB also sets it on Standalone
            Expansions (4), but those are their own game, so the walk stops
            at one (see `_CANONICAL_PARENT_GAME_TYPES`).
          * `version_parent` — set on editions (Deluxe, GOTY, Anniversary
            etc.) that aren't a distinct release but a repackaging of
            another entry. Note: Director's Cuts use `parent_game` +
            game_type=10, not `version_parent`.

        Ancestry chains can be multi-tier. Example: Tomb Raider Anniversary
        PS4/PS5 (Port, game_type 11) -> Tomb Raider Anniversary PS3 (Remake,
        game_type 8) -> Tomb Raider I (original). To collapse the full
        chain into one family, we walk parents recursively until we hit a
        node with no qualifying parent. The terminal node's data is what
        callers want when naming the family — the immediate
        `parent_game.name` embedded in a derivative's payload only names
        the FIRST hop, not the topmost ancestor.

        `version_parent` takes priority over `parent_game` at each step —
        editions of a port still resolve up to the port's parent (and
        onwards through the chain).

        Depth-capped at `_CANONICAL_RESOLUTION_MAX_DEPTH` and cycle-guarded
        via a `_seen` set; either guard falls back to the current id with
        `None` for the data (signalling "use what you already have").
        """
        if _seen is None:
            _seen = set()
        if _depth >= cls._CANONICAL_RESOLUTION_MAX_DEPTH:
            return fallback_id, None
        if fallback_id in _seen:
            return fallback_id, None
        _seen.add(fallback_id)

        # version_parent takes priority — editions wrap a specific release
        # but still belong in that release's chain.
        version_parent = igdb_data.get('version_parent')
        vp_id = None
        if isinstance(version_parent, dict):
            vp_id = version_parent.get('id')
        elif isinstance(version_parent, int):
            vp_id = version_parent
        if vp_id:
            parent_data = cls.fetch_full_game_data(vp_id)
            if parent_data:
                return cls._resolve_canonical_igdb_data(
                    parent_data, vp_id, _depth + 1, _seen
                )
            return vp_id, None

        # parent_game when game_type confirms a derivative release. Walk
        # the chain so Port -> Remake -> Original all resolve to Original.
        game_type_id = cls._extract_game_category(igdb_data)
        if game_type_id in cls._CANONICAL_PARENT_GAME_TYPES:
            parent = igdb_data.get('parent_game')
            parent_id = None
            if isinstance(parent, dict):
                parent_id = parent.get('id')
            elif isinstance(parent, int):
                parent_id = parent
            if parent_id:
                parent_data = cls.fetch_full_game_data(parent_id)
                if parent_data:
                    return cls._resolve_canonical_igdb_data(
                        parent_data, parent_id, _depth + 1, _seen
                    )
                return parent_id, None

        # Terminal: this node IS the canonical. Return its data so callers
        # can name the family after it.
        return fallback_id, igdb_data

    @classmethod
    def _origin_fields_from_canonical(cls, canonical_data):
        """Extract denormalized origin_* fields for GameFamily from an IGDB payload.

        `canonical_data` is the topmost canonical entry's IGDB game dict,
        as returned by `_resolve_canonical_igdb_data`. Returns a dict of
        field-name -> value suitable for splatting into a GameFamily
        get_or_create defaults / update. Returns `{}` when canonical_data
        is None so callers can no-op the field sync (preserving any
        pre-existing origin_* values on the family).

        Uses IGDB's global `first_release_date` (not PS-platform-filtered)
        because the origin entry's release date is meaningful regardless
        of platform — sorting by "when did Tomb Raider first exist" should
        use 1996 even if PlayStation got it later than other platforms.
        """
        if not canonical_data:
            return {}

        fields = {
            'origin_name': canonical_data.get('name') or '',
            'origin_summary': canonical_data.get('summary') or '',
        }

        cover = canonical_data.get('cover') or {}
        if isinstance(cover, dict):
            fields['origin_cover_image_id'] = cover.get('image_id') or ''
        else:
            fields['origin_cover_image_id'] = ''

        first_release_ts = canonical_data.get('first_release_date')
        origin_date = None
        if first_release_ts:
            try:
                origin_date = datetime.fromtimestamp(first_release_ts, tz=dt_timezone.utc)
            except (ValueError, OSError, TypeError):
                origin_date = None
        fields['origin_first_release_date'] = origin_date

        return fields

    @classmethod
    def _parse_game_data(cls, igdb_data):
        """Extract Tier 1 structured data from a raw IGDB game response.

        Returns:
            dict: Parsed fields ready for IGDBMatch creation
        """
        # Time to beat (fetched separately, injected as _time_to_beat)
        ttb_data = igdb_data.get('_time_to_beat', {})

        # Earliest PlayStation release date (single canonical value for
        # the persisted column). PS-platform-filtered with a fallback to
        # global `first_release_date`.
        first_release = None
        raw_date = cls._earliest_ps_release_timestamp(igdb_data)
        if raw_date:
            try:
                first_release = datetime.fromtimestamp(raw_date, tz=dt_timezone.utc)
            except (ValueError, OSError):
                pass

        # Per-platform PS release dates for the new denormalized column.
        # Empty list when IGDB has no per-platform release_dates for any
        # PlayStation hardware (data quality varies).
        ps_release_dates = cls._ps_release_dates_for_storage(igdb_data)

        # Game engine
        engines = igdb_data.get('game_engines', [])
        engine_name = engines[0].get('name', '') if engines else ''

        # Cover image
        cover = igdb_data.get('cover', {}) or {}
        cover_image_id = cover.get('image_id', '')

        # Franchise names (from both franchises and collections)
        franchise_names = []
        franchise_data = []
        for f in igdb_data.get('franchises', []):
            fid = f.get('id')
            name = f.get('name', '')
            if name:
                franchise_names.append(name)
            if fid and name:
                franchise_data.append({'igdb_id': fid, 'name': name, 'source_type': 'franchise'})
        for c in igdb_data.get('collections', []):
            cid = c.get('id')
            name = c.get('name', '')
            if name and name not in franchise_names:
                franchise_names.append(name)
            if cid and name:
                franchise_data.append({'igdb_id': cid, 'name': name, 'source_type': 'collection'})

        # Similar game IDs
        similar_ids = []
        for sg in igdb_data.get('similar_games', []):
            if isinstance(sg, int):
                similar_ids.append(sg)
            elif isinstance(sg, dict) and sg.get('id'):
                similar_ids.append(sg['id'])

        # External URLs from websites
        external_urls = {}
        for w in igdb_data.get('websites', []):
            cat = w.get('category') or w.get('type')
            url = w.get('url', '')
            if cat and url:
                key = WEBSITE_CATEGORIES.get(cat)
                if key:
                    external_urls[key] = url

        # Media: screenshots, artworks, videos. Stored as lists of opaque IDs;
        # URLs are constructed on demand via IGDBMatch.screenshot_urls() etc.
        screenshot_ids = [
            s.get('image_id') for s in igdb_data.get('screenshots', [])
            if isinstance(s, dict) and s.get('image_id')
        ]
        artwork_ids = [
            a.get('image_id') for a in igdb_data.get('artworks', [])
            if isinstance(a, dict) and a.get('image_id')
        ]
        video_ids = [
            v.get('video_id') for v in igdb_data.get('videos', [])
            if isinstance(v, dict) and v.get('video_id')
        ]

        return {
            'game_category': cls._extract_game_category(igdb_data),
            'summary': igdb_data.get('summary', ''),
            'storyline': igdb_data.get('storyline', ''),
            'time_to_beat_hastily': ttb_data.get('hastily'),
            'time_to_beat_normally': ttb_data.get('normally'),
            'time_to_beat_completely': ttb_data.get('completely'),
            'first_release_date': first_release,
            'ps_release_dates': ps_release_dates,
            'game_engine_name': engine_name,
            'cover_image_id': cover_image_id,
            'franchise_names': franchise_names,
            'franchise_data': franchise_data,
            'similar_game_igdb_ids': similar_ids,
            'external_urls': external_urls,
            'igdb_screenshot_image_ids': screenshot_ids,
            'igdb_artwork_image_ids': artwork_ids,
            'igdb_video_youtube_ids': video_ids,
        }

    # -----------------------------------------------------------------------
    # Batch operations
    # -----------------------------------------------------------------------

    @classmethod
    def enrich_concept(cls, concept):
        """Match and enrich a single Concept from IGDB.

        Returns:
            IGDBMatch or None: The match record if successful
        """
        result = cls.match_concept(concept)
        if not result:
            return None

        igdb_data, confidence, method = result
        return cls.process_match(concept, igdb_data, confidence, method)

    @classmethod
    def record_no_match(cls, concept):
        """Persist a 'no_match' IGDBMatch row for a concept where matching found nothing.

        Lets the enrich command skip these on subsequent runs while still allowing
        explicit retries via --retry-no-match. Refuses to overwrite an existing
        accepted/pending/rejected match (those carry real data and should not be
        clobbered by a re-check that happens to fail).

        Returns:
            IGDBMatch: The created or updated no_match record, or None if the
            concept already has a non-no_match record (no overwrite performed).
        """
        existing = IGDBMatch.objects.filter(concept=concept).first()
        if existing and existing.status != 'no_match':
            logger.debug(
                f'record_no_match skipped for concept {concept.concept_id}: '
                f'existing match has status={existing.status}'
            )
            return None

        igdb_match, _ = IGDBMatch.objects.update_or_create(
            concept=concept,
            defaults={
                'igdb_id': None,
                'igdb_name': '',
                'igdb_slug': '',
                'match_confidence': None,
                'match_method': '',
                'status': 'no_match',
                'raw_response': {},
                'game_category': None,
                'igdb_summary': '',
                'igdb_storyline': '',
                'time_to_beat_hastily': None,
                'time_to_beat_normally': None,
                'time_to_beat_completely': None,
                'igdb_first_release_date': None,
                'igdb_ps_release_dates': [],
                'game_engine_name': '',
                'igdb_cover_image_id': '',
                'franchise_names': [],
                'similar_game_igdb_ids': [],
                'external_urls': {},
                'igdb_screenshot_image_ids': [],
                'igdb_artwork_image_ids': [],
                'igdb_video_youtube_ids': [],
                'is_likely_compilation': False,
                'last_synced_at': datetime.now(dt_timezone.utc),
            },
        )
        return igdb_match

    @classmethod
    def fetch_full_game_data(cls, igdb_id):
        """Fetch IGDB game data + time-to-beat as a single payload.

        Returns the IGDB game dict with `_time_to_beat` injected (the
        format `_parse_game_data` and `refresh_match` expect), or None
        if the game doesn't exist on IGDB.

        Use this when applying the same IGDB response to multiple rows
        (e.g., refreshing a group of IGDBMatch rows that share an
        igdb_id) — fetch once, pass to `refresh_match(igdb_data=...)`
        for each row to avoid repeated API calls.
        """
        igdb_data = cls.get_game_details(igdb_id)
        if not igdb_data:
            return None
        ttb = cls._fetch_time_to_beat(igdb_id)
        igdb_data['_time_to_beat'] = ttb
        return igdb_data

    @classmethod
    def refresh_match(cls, igdb_match, igdb_data=None):
        """Re-fetch IGDB data for an existing match and update all parsed fields.

        Skips the search/matching step entirely since we already have the igdb_id.
        Updates raw_response, all Tier 1 fields, Company records, and Concept fields.

        `igdb_data`: pre-fetched payload (assembled via
        `fetch_full_game_data`, with `_time_to_beat` injected). When
        provided, skips the IGDB API fetch — used by the refresh cron
        to dedupe API calls across IGDBMatch rows that share an
        igdb_id. When None (the default), this method fetches its own
        data, preserving the original behavior for solo callers.

        Returns:
            IGDBMatch: The updated match record, or None if fetch failed
        """
        if igdb_data is None:
            igdb_data = cls.fetch_full_game_data(igdb_match.igdb_id)
        if not igdb_data:
            logger.warning(f'IGDB refresh: game {igdb_match.igdb_id} no longer found')
            return None

        parsed = cls._parse_game_data(igdb_data)

        igdb_match.raw_response = igdb_data
        igdb_match.igdb_name = igdb_data.get('name', igdb_match.igdb_name)
        igdb_match.igdb_slug = igdb_data.get('slug', igdb_match.igdb_slug)
        igdb_match.game_category = parsed['game_category']
        igdb_match.igdb_summary = parsed['summary']
        igdb_match.igdb_storyline = parsed['storyline']
        igdb_match.time_to_beat_hastily = parsed['time_to_beat_hastily']
        igdb_match.time_to_beat_normally = parsed['time_to_beat_normally']
        igdb_match.time_to_beat_completely = parsed['time_to_beat_completely']
        igdb_match.igdb_first_release_date = parsed['first_release_date']
        igdb_match.igdb_ps_release_dates = parsed['ps_release_dates']
        igdb_match.game_engine_name = parsed['game_engine_name']
        igdb_match.igdb_cover_image_id = parsed['cover_image_id']
        igdb_match.franchise_names = parsed['franchise_names']
        igdb_match.similar_game_igdb_ids = parsed['similar_game_igdb_ids']
        igdb_match.external_urls = parsed['external_urls']
        igdb_match.igdb_screenshot_image_ids = parsed['igdb_screenshot_image_ids']
        igdb_match.igdb_artwork_image_ids = parsed['igdb_artwork_image_ids']
        igdb_match.igdb_video_youtube_ids = parsed['igdb_video_youtube_ids']
        igdb_match.is_likely_compilation = cls._is_compilation_response(igdb_data)
        igdb_match.last_synced_at = datetime.now(dt_timezone.utc)
        igdb_match.save()

        # Re-apply enrichment (updates companies + concept fields)
        cls._apply_enrichment(igdb_match, igdb_data)

        return igdb_match

    @classmethod
    def approve_match(cls, igdb_match):
        """Approve a pending IGDBMatch and apply enrichment.

        Called from admin actions when reviewing pending matches.
        """
        if igdb_match.status == 'pending_review':
            igdb_match.status = 'accepted'
            igdb_match.save(update_fields=['status'])
            cls._apply_enrichment(igdb_match)
            from trophies.services.shovelware_detection_service import ShovelwareDetectionService
            ShovelwareDetectionService.on_igdb_match_trusted(igdb_match.concept)

    @classmethod
    def reject_match(cls, igdb_match):
        """Reject an IGDBMatch by deleting it.

        The concept becomes unmatched and eligible for the next default
        enrich_from_igdb run.
        """
        igdb_match.delete()

    @classmethod
    def rematch_concept(cls, concept):
        """Delete the existing match and re-run matching for a concept.

        On a successful re-match, `process_match` -> `_apply_enrichment`
        wipes the concept's stale through-rows (companies, genres, themes,
        engines, franchises) + JSON denorms and rebuilds them from the new
        IGDB response. When the re-match finds nothing, no enrichment runs,
        so we wipe here too — otherwise the now-unmatched concept would keep
        displaying the developers/genres/etc. of its deleted prior match.

        Returns:
            IGDBMatch or None
        """
        IGDBMatch.objects.filter(concept=concept).delete()
        match = cls.enrich_concept(concept)
        if match is None:
            cls._wipe_concept_enrichment(concept)
        return match

