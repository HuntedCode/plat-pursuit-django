from django.contrib.sitemaps import Sitemap
from django.urls import reverse
from anniversary.campaign import Campaign
from challenges.models import Challenge
from gamelists.models import GameList as RebuiltGameList
from trophies.models import Game, Profile, Checklist, Roadmap


class StaticViewSitemap(Sitemap):
    priority = 0.8
    changefreq = 'weekly'

    def items(self):
        return [
            'home', 'privacy', 'terms', 'about', 'contact',
            'games_list', 'profiles_list', 'badges_list',
            'overall_badge_leaderboards',
            # The rest of the indexable, nav-linked hub set (closing audit): live pages the
            # sitemap simply never advertised.
            'companies_list', 'franchises_list', 'genres_list',
            'jobs_browse', 'recently_added', 'trophy_lists', 'badge_how_it_works',
            'milestones_list', 'support_hub', 'support_roadmap',
            # Public, indexable and linked from the footer sitewide -- exactly the shape of omission
            # the closing audit above was about.
            'whats_new',
            # Game Lists browse, added when the system came off its development gate (2026-09). The
            # DETAIL pages come from `GameListSitemap`; this is the index they hang off.
            'lists_browse',
            # The two Challenge browse pages (2026-09). Both are public read-only -- the beta gate is
            # on CREATING a run, not on reading the hub -- and both replaced a `noindex` coming-soon
            # placeholder at the same URL, which is the reason to advertise them explicitly: a crawler
            # that saw the placeholder needs a reason to come back.
            'challenges', 'challenges_hall_of_fame',
            # Only once it is public: before that the address is a 404, and advertising it would announce it.
            *(['anniversary'] if Campaign.load().is_open else []),
        ]

    def location(self, item):
        return reverse(item)


# Per-row .only() drops the field set to just what location()/lastmod() need.
# Game and Profile carry JSONFields and large text columns that the sitemap
# render never reads; full ORM objects allocated ~1-2 KB each, while the
# slim version is ~50 bytes. For tens of thousands of items that's the
# difference between a 160 MB allocation and a few MB.
#
# Sitemap.limit sets the max URLs per page when the sitemap_index view is
# in use (see plat_pursuit/urls.py). 5000 is well under the sitemap-protocol
# 50000 cap and keeps any single request bounded; crawlers fetch additional
# pages via ?p=N as needed.


# Django's default Sitemap.get_latest_lastmod() iterates the entire `items()`
# queryset just to compute max(lastmod). On whale-scale tables (50K+ Games,
# Profiles, Roadmaps) that materializes every row on every /sitemap.xml hit —
# which was the trigger for the May 2026 sitemap-index OOM/500. Each subclass
# overrides it with a single ORDER BY ... LIMIT 1 query against the lastmod
# column instead.


class GameSitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.6
    limit = 5000

    def items(self):
        # Shovelware is excluded from what we ADVERTISE (SEO Lane 0): the curated flag existed
        # and fed only a browse filter while the sitemap invited crawlers to index every
        # asset-flip stub at priority 0.6. Sites are quality-scored on their worst indexed
        # pages. (Concept-level dedupe of regional siblings is Lane 1.)
        #
        # CONCEPT-BEARING rows only, since the slim-down: this class advertises GAME PAGES and
        # nothing else -- one class, one URL kind. Conceptless games have no Game page and are
        # ListSitemap's alone (they used to ride here via a location() fallback branch, deleted).
        return (
            Game.objects
            .exclude_shovelware()
            .filter(np_communication_id__isnull=False, concept__isnull=False)
            # One URL per GAME PAGE (Games/Trophy Lists IA): the partition key mirrors
            # Concept.game_page_url exactly, so deliberately-split concepts sharing a trusted
            # igdb_id are advertised ONCE, at the URL every sibling page's rel=canonical points
            # to.
            .game_page_canonicals()
            .select_related('concept', 'concept__igdb_match')
            .defer('concept__igdb_match__raw_response')
            .only('np_communication_id', 'created_at',
                  'concept__concept_id',
                  'concept__igdb_match__igdb_id', 'concept__igdb_match__status')
            .order_by('-id')
        )

    def location(self, obj):
        return obj.concept.game_page_url()

    def lastmod(self, obj):
        return obj.created_at

    def get_latest_lastmod(self):
        # Same floor as items(): without exclude_shovelware, the advertised lastmod could be
        # the timestamp of a row the section never lists. (the election window is skipped here
        # on purpose -- a window function for a max() would cost more than it disambiguates,
        # and any elected row's created_at is bounded by this max anyway.)
        return (
            Game.objects.exclude_shovelware()
            .filter(np_communication_id__isnull=False, concept__isnull=False)
            .order_by('-created_at')
            .values_list('created_at', flat=True)
            .first()
        )


class ListSitemap(Sitemap):
    """Every non-shovelware trophy LIST at its own /games/<np>/ URL.

    New with the list-detail slim-down (owner decision 3): list pages are self-canonical again --
    "the indexable home of stack-specific intent" (the IA doc) -- so the sitemap advertises them.
    No election here: ONE row per np_communication_id, the un-deduplicated set, because every
    list page now stands for itself. Disjoint from GameSitemap by construction (that class is
    concept-bearing game pages only), so no URL is emitted by both classes -- which the invariant
    test (sitemap URL == that page's rel=canonical) would otherwise catch as a contradiction.

    The blank-np exclude is a real floor, not decoration: reverse() happily builds
    /games// from an empty string (GamePageView's list floor guards the same class of row).
    Priority sits below GameSitemap's 0.6: the list is the child of the work.
    """
    changefreq = 'weekly'
    priority = 0.5
    limit = 5000

    def items(self):
        return (
            Game.objects
            .exclude_shovelware()
            .filter(np_communication_id__isnull=False)
            .exclude(np_communication_id='')
            .only('np_communication_id', 'created_at')
            .order_by('-id')
        )

    def location(self, obj):
        return reverse('game_detail', kwargs={'np_communication_id': obj.np_communication_id})

    def lastmod(self, obj):
        return obj.created_at

    def get_latest_lastmod(self):
        return (
            Game.objects.exclude_shovelware()
            .filter(np_communication_id__isnull=False)
            .exclude(np_communication_id='')
            .order_by('-created_at')
            .values_list('created_at', flat=True)
            .first()
        )


class ProfileSitemap(Sitemap):
    changefreq = 'daily'
    priority = 0.5
    limit = 5000

    def items(self):
        # The quality floor (SEO Lane 0, strategy decision #2): profiles are an SEO asset, but
        # only the ones with something to show. Never-synced stubs, zero-trophy rows and
        # private-history profiles (which render a header-only page) are noindexed on the page
        # AND absent here -- the two must agree, or the sitemap advertises what the meta forbids.
        return (
            Profile.objects
            .filter(psn_username__isnull=False, psn_history_public=True, total_trophies__gt=0)
            .only('psn_username', 'last_synced')
            .order_by('-id')
        )

    def location(self, obj):
        return reverse('profile_detail', kwargs={'psn_username': obj.psn_username})

    def lastmod(self, obj):
        # last_synced, not created_at: a profile's page changes when its data does, and
        # created_at gave crawlers no recrawl signal for the set that changes most.
        return obj.last_synced

    def get_latest_lastmod(self):
        # last_synced is NOT NULL at the schema level (default=timezone.now), so the
        # NULLS-FIRST-on-DESC trap the closing audit worried about cannot occur here.
        return (
            Profile.objects
            .filter(psn_username__isnull=False, psn_history_public=True, total_trophies__gt=0)
            .order_by('-last_synced')
            .values_list('last_synced', flat=True)
            .first()
        )


class BadgeSitemap(Sitemap):
    """BadgeSeries with a live edition -- the set BadgeDetailView actually serves (it 404s a
    series with no live GroupBadge). The previous version read the RETIRED legacy Badge model
    (`tier=1` is vocabulary from the tier-ladder system): it emitted URLs that 404'd for dormant
    legacy rows and missed live series entirely (SEO Lane 0). NOTE the prod/main split: until
    the badge cutover, prod's sitemap keeps the legacy read."""
    changefreq = 'weekly'
    priority = 0.6
    limit = 5000

    def items(self):
        from trophies.models import BadgeSeries
        return (
            BadgeSeries.objects.live()
            .exclude(series_slug='')   # a '' slug can be written past the SlugField; it would NoReverseMatch the map
            .only('series_slug', 'created_at')
            .order_by('-id')
        )

    def location(self, obj):
        return reverse('badge_detail', kwargs={'series_slug': obj.series_slug})

    def lastmod(self, obj):
        return obj.created_at

    def get_latest_lastmod(self):
        from trophies.models import BadgeSeries
        return (
            BadgeSeries.objects.live()
            .order_by('-created_at')
            .values_list('created_at', flat=True)
            .first()
        )


class GuideSitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.5
    limit = 5000

    def items(self):
        return (
            Checklist.objects
            .filter(status='published')
            .only('id', 'updated_at')
            .order_by('-id')
        )

    def location(self, obj):
        return reverse('guide_detail', kwargs={'guide_id': obj.id})

    def lastmod(self, obj):
        return obj.updated_at

    def get_latest_lastmod(self):
        return (
            Checklist.objects.filter(status='published')
            .order_by('-updated_at')
            .values_list('updated_at', flat=True)
            .first()
        )


class RoadmapSitemap(Sitemap):
    """Published trophy roadmaps — the per-CTG guide pages.

    Each Roadmap is scoped to a single ConceptTrophyGroup (base game or
    a specific DLC), so each row maps to one detail URL. Only published
    roadmaps are surfaced; drafts stay out of the index (and they'd be
    noindexed even if a crawler reached them directly).

    Priority 0.7 — these are high-value destination pages (long-form
    trophy guides) and we want crawlers to revisit weekly to pick up
    author edits.
    """
    changefreq = 'weekly'
    priority = 0.7
    limit = 5000

    def items(self):
        return (
            Roadmap.objects
            .filter(status='published')
            .select_related('concept_trophy_group__concept')
            # `.only()` would be ideal here but the URL builder needs to
            # walk concept_trophy_group -> concept -> game (reverse FK)
            # to resolve np_communication_id; leaving the row fields in
            # so the FK navigation works without extra queries.
            .order_by('-id')
        )

    def location(self, obj):
        # Reverse FK: a concept can have multiple games (platforms). For
        # the URL we need any one — `.first()` is stable and matches the
        # `game_detail` URL the reader hits from the game page.
        concept = obj.concept_trophy_group.concept
        game = concept.games.first() if concept else None
        if game is None or not game.np_communication_id:
            return None
        group_id = obj.concept_trophy_group.trophy_group_id
        if group_id == 'default':
            return reverse('roadmap_detail', kwargs={
                'np_communication_id': game.np_communication_id,
            })
        return reverse('roadmap_detail_dlc', kwargs={
            'np_communication_id': game.np_communication_id,
            'trophy_group_id': group_id,
        })

    def lastmod(self, obj):
        return obj.updated_at

    def get_latest_lastmod(self):
        return (
            Roadmap.objects.filter(status='published')
            .order_by('-updated_at')
            .values_list('updated_at', flat=True)
            .first()
        )


class GameListSitemap(Sitemap):
    """Public game lists.

    RE-POINTED AT THE REBUILT MODEL (2026-09), and this was a live landmine rather than a tidy-up.
    It read `trophies.GameList` -- the 2019-era system, whose rows still exist -- while
    `reverse('list_detail')` resolves to the REBUILT view in the `gamelists` app. The two tables
    share nothing but a class name, so every URL it emitted was a legacy id pointed at a new-app
    route: a sitemap of 404s, several thousand of them, handed to Google on the day lists turned on.

    It was commented out of the index in `plat_pursuit/urls.py` while lists were hidden, which is
    the only reason this never shipped. Uncommenting without re-pointing was the trap.

    `.public()`, AND NEVER `.visible()`. This paragraph used to argue the reverse, describing the
    hand-written `filter(is_public=True, is_deleted=False)` that preceded it and recommending the
    model's floor instead -- which is wrong in the one way that matters here: `.visible()` is
    `is_deleted=False` ALONE, so it admits every private list on the site. Swapping it in would
    publish their ids and their count to Google, which is the enumerable oracle the uniform 404 on
    every endpoint exists to prevent. `test_lists_live.py` now pins the filter, not just the model.
    """

    changefreq = 'weekly'
    priority = 0.4
    limit = 5000

    def items(self):
        return (
            RebuiltGameList.objects
            .public()
            .only('id', 'updated_at')
            .order_by('-id')
        )

    def location(self, obj):
        return reverse('list_detail', kwargs={'list_id': obj.id})

    def lastmod(self, obj):
        return obj.updated_at

    def get_latest_lastmod(self):
        # Index-backed by `glst_public_upd_idx`, whose predicate mirrors `.public()` exactly. Without
        # it this is a filtered scan plus a sort on every `/sitemap.xml` hit -- anonymous, uncached
        # and crawler-driven, which is the shape this file's header blames for the May 2026
        # sitemap-index OOM.
        return (
            RebuiltGameList.objects.public()
            .order_by('-updated_at')
            .values_list('updated_at', flat=True)
            .first()
        )


class ChallengeSitemap(Sitemap):
    """FINISHED challenge runs -- the Hall of Fame's detail pages.

    FINISHED ONLY, though every non-hidden run is publicly readable. An in-flight run's page changes every
    time a square lands, so its `lastmod` would be stale within days, and there is little stable content to
    rank on: the board is mostly empty. A finished run is the opposite -- 25 or 26 named games, permanently --
    which is a page worth indexing. The browse page itself is in `StaticViewSitemap` and links the started
    ones; a run with nothing done yet (off the browse since 2026-10-24) is linked from its owner's profile.

    HIDDEN RUNS ARE EXCLUDED, and this is the trap `GameListSitemap` carries a paragraph about, arriving with
    the opposite answer. There, `.visible()` was wrong because it is the `is_deleted=False` floor ALONE and
    would have published every private list. Here that floor is the whole privacy model: a challenge is either
    hidden or public, with no `is_public` third state, so `is_deleted=False` is exactly the public predicate.
    `.completed()` carries both terms AND the Hall of Fame's own ordering, which is why nothing here
    re-orders it. It does NOT mean the sitemap and the browse page "agree by construction", which is what an
    earlier version of this claimed: `HallOfFameView.base_queryset` deliberately refuses `completed()` (its
    own comment explains that the helper's ordering would only be overwritten by the chosen sort), so there
    really are two hand-written predicates -- `visible().filter(is_complete=True)` in both places, agreeing
    today by coincidence. Worth knowing, because a change to one is not a change to the other.

    `completed_at` IS THE LASTMOD, not `updated_at`, deliberately on both counts:

    - It is the honest answer. A finished run's page cannot change again -- completed squares lock forever and
      a finished run gains none -- so the completion is its last meaningful edit. `updated_at` is `auto_now`,
      so an XP redeem bumps it while changing nothing a crawler can see (the Claim controls are owner-only),
      reporting a fresh `lastmod` for an identical page.
    - It is index-backed. `Challenge.Meta` already carries `chal_completed_idx` on `-completed_at` with the
      condition `is_deleted=False, is_complete=True` -- exactly this predicate -- so `get_latest_lastmod` is
      an index read rather than the filtered scan plus sort this file's header blames for the May 2026
      sitemap-index OOM. Ordering on `updated_at` would have needed a second partial index for no gain.
    """

    changefreq = 'monthly'
    priority = 0.4
    limit = 5000

    def items(self):
        # `.only(...)` INCLUDES the lastmod field: without `completed_at` every row would pay a deferred
        # single-row SELECT the moment `lastmod` reads it, which is the N+1 shape `.only()` was added to stop.
        return Challenge.objects.completed().only('id', 'completed_at')

    def location(self, obj):
        return reverse('challenge_detail', kwargs={'challenge_id': obj.id})

    def lastmod(self, obj):
        return obj.completed_at

    def get_latest_lastmod(self):
        return (
            Challenge.objects.completed()
            .values_list('completed_at', flat=True)
            .first()
        )
