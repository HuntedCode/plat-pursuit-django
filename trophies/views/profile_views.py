import logging

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db.models import Q, F, Count, Subquery, OuterRef
from django.db.models.functions import Lower
from django.http import Http404, HttpResponsePermanentRedirect, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render, get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.generic import ListView, DetailView, View, TemplateView
from django_ratelimit.decorators import ratelimit
from urllib.parse import urlencode

from trophies.util_modules.cache import redis_client
from ..forms import (
    ProfileSearchForm,
    ProfileGamesForm,
    LinkPSNForm,
)
from ..models import (
    Profile,
    ProfileGame,
    TrophyGroup,
    UserTitle,
)
from trophies.services.activity_service import DAYS_PER_PAGE
from trophies.mixins import HtmxListMixin
from trophies.psn_manager import PSNManager
from trophies.services.sync_service import SyncService
from trophies.services.verification_service import PRIVATE_HISTORY_MESSAGE, VerificationService
from users.services import claimed_psn

logger = logging.getLogger("psn_api")

#: A search box on a public page: bounded so one visitor cannot hand the database an enormous ILIKE.
_TROPHY_QUERY_MAX = 80


class ProfilesListView(HtmxListMixin, ListView):
    """Browse hunters at `/hunters/` -- a DISCOVERY surface, not a ranking one.

    Rebuilt 2026-08. The framing is the load-bearing decision: `/leaderboards/` owns ranking (it already
    boards hunters by badges), so this page is a directory of PEOPLE -- who is here, who is active, who
    just arrived -- and everything that made it a second scoreboard was removed rather than restyled.

    What that cost the sort list, and why each one went:

    - `badges_earned` / `badge_xp` -> Leaderboards. Duplicating that hub's job here is what made the two
      surfaces read as the same page twice.
    - `rarest_avg_plat` -> dropped. A connoisseur ranking, and the only sort with no index behind it: a
      correlated AVG over every EarnedTrophy row per profile, sitewide.
    - `games` / `completes` / `avg_progress` -> dropped. Three more "who is biggest" orderings on a page
      that is no longer about biggest.

    The five that remain (alphabetical, recently active, recently joined, trophies, platinums) are each
    served by an index on Profile, so ordering never costs a scan.

    Card data is deliberately thin -- identity plus two proof stats. `recent_platinum` used to be
    prefetched for every row and is gone: the card is meant to scan, not to brief.
    """
    model = Profile
    template_name = 'trophies/profile_list.html'
    partial_template_name = 'trophies/partials/profile_list/browse_results.html'
    paginate_by = 30

    #: Ordering per sort value. Every one is index-backed; `Lower('psn_username')` is the stable
    #: tie-breaker so equal stats never shuffle between pages of the same result set.
    SORTS = {
        'alpha': [Lower('psn_username')],
        'recently_active': [F('last_synced').desc(nulls_last=True), Lower('psn_username')],
        'recently_joined': ['-created_at', Lower('psn_username')],
        'trophies': ['-total_trophies', Lower('psn_username')],
        'plats': ['-total_plats', Lower('psn_username')],
    }
    #: Recently active, not alphabetical (review ID-05, owner 2026-10-26): A-to-Z opened the page on whoever's
    #: name starts with "a", which is no reason to look at anyone; the hunters syncing now are.
    DEFAULT_SORT = 'recently_active'

    def dispatch(self, request, *args, **kwargs):
        if not request.GET and request.user.is_authenticated:
            defaults = (request.user.browse_defaults or {}).get('profiles', {})
            if defaults:
                return HttpResponseRedirect(
                    reverse('profiles_list') + '?' + urlencode(defaults, doseq=True)
                )
        return super().dispatch(request, *args, **kwargs)

    def get_filter_form(self):
        if not hasattr(self, '_filter_form'):
            self._filter_form = ProfileSearchForm(self.request.GET)
        return self._filter_form

    def get_queryset(self):
        qs = super().get_queryset()
        form = self.get_filter_form()

        # The displayed title, folded into the ROW rather than fetched per card. `Profile.displayed_title`
        # is a method that runs `user_titles.filter(...).first()` and then hops the `title` FK -- two
        # queries per profile, so ~60 on a 30-card page purely to print a word under each name. The
        # subquery is served by `usertitle_display_idx` (profile, is_displayed) and costs no extra round
        # trip. Templates read `display_title`; the method stays for callers rendering ONE profile.
        qs = qs.annotate(
            display_title=Subquery(
                UserTitle.objects
                .filter(profile_id=OuterRef('pk'), is_displayed=True)
                .values('title__name')[:1]
            ),
        )
        # Only what a card draws. Profile is a wide row (sync bookkeeping, JSON summaries, PSN payloads)
        # and none of it is on this page; without this the page pays to haul all of it 30 times.
        qs = qs.only(
            # `country_code` is deliberately absent: the card shows `flag` (which holds the code) and the
            # only other reader was a `title` attribute dropped when the code stopped being aria-hidden.
            # Anything added here must be READ by the card, and anything the card reads must be here --
            # a miss is a per-row deferred fetch, i.e. an N+1 wearing a different hat.
            'psn_username', 'display_psn_username', 'avatar_url', 'flag',
            'trophy_level', 'total_trophies', 'total_plats', 'total_games', 'user_is_premium',
            'display_mark',   # the name-mark partial reads it per card; a miss here is the
                              # exact per-row deferred fetch the comment above warns about
            'last_synced', 'created_at',
        )

        # ONE bad field must not take the others down with it. `is_valid()` is all-or-nothing, and both
        # things a stale `browse_defaults` can carry -- a retired sort, or a country that no longer has any
        # hunters in the choice list -- invalidate the whole form. Gating the filters on it meant a hunter
        # whose saved default named a since-removed sort also silently lost their SEARCH, which is a much
        # stranger failure than landing on the default order. So the filters fall back to the raw params;
        # both are parameterised by the ORM, and an unknown country simply matches nothing.
        if form.is_valid():
            query = form.cleaned_data.get('query') or ''
            country = form.cleaned_data.get('country') or ''
        else:
            query = self.request.GET.get('query', '').strip()
            country = self.request.GET.get('country', '').strip()

        if query:
            qs = qs.filter(Q(psn_username__icontains=query))
        if country:
            qs = qs.filter(country_code=country)

        # Read from the raw param against our own map rather than from `cleaned_data`, for the same
        # reason: an unrecognised sort resolves to the default instead of invalidating anything.
        order = self.SORTS.get(self.request.GET.get('sort'), self.SORTS[self.DEFAULT_SORT])
        return qs.order_by(*order)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Breadcrumb
        context['breadcrumb'] = [
            {'text': 'Home', 'url': reverse_lazy('home')},
            {'text': 'Hunters'},
        ]

        context['form'] = self.get_filter_form()
        context['selected_country'] = self.request.GET.get('country', '')

        # The active sort, resolved the SAME way the queryset resolves it (raw param against the map, with
        # an unknown value falling back rather than invalidating). The card's third stat follows this, so
        # the wall always shows the axis it is ordered by -- the page defaults to Recently Active, and
        # without this it sorts by something no card displays. Set in `get_context_data` so the HTMX
        # partial gets it too; the grid is what re-renders on a sort change.
        sort = self.request.GET.get('sort')
        context['active_sort'] = sort if sort in self.SORTS else self.DEFAULT_SORT

        # No longer mentions leaderboards: ranking moved to /leaderboards/, and describing this page as a
        # board would set the wrong expectation in a result snippet for what is now a directory.
        context['seo_description'] = (
            "Browse PlayStation trophy hunters on Platinum Pursuit. Find hunters by name or country, "
            "and see who is active."
        )

        return context


def _is_own(request, profile):
    return request.user.is_authenticated and getattr(request.user, 'profile', None) == profile


#: Your own profile (and its day pages) sits under My Pursuit, with no sub-nav item of its own.
OWN_PROFILE_HUB = ('my_pursuit', None)


def _profile_crumbs(profile, is_own, day=None):
    """A profile's trail: Home / Hunters / name for a visitor, Home / name for its owner (review ID-13).
    `day` adds a day page's date, linking the name back."""
    name = profile.display_psn_username or profile.psn_username
    crumbs = [{'text': 'Home', 'url': reverse_lazy('home')}]
    if not is_own:
        crumbs.append({'text': 'Hunters', 'url': reverse_lazy('profiles_list')})
    if day is None:
        crumbs.append({'text': name})
    else:
        crumbs += [{'text': name, 'url': reverse('profile_detail', args=[profile.psn_username])},
                   {'text': day.strftime('%b %d, %Y')}]
    return crumbs


class ProfileDetailView(DetailView):
    """
    Display profile detail page with tabbed interface for games, trophies, and badges.

    Shows header stats, trophy case selections, and tab-specific content with
    filtering, sorting, and pagination.
    """
    model = Profile
    template_name = 'trophies/profile_detail.html'
    slug_field = 'psn_username'
    slug_url_kwarg = 'psn_username'
    context_object_name = 'profile'

    def dispatch(self, request, *args, **kwargs):
        # One casing, one URL (SEO Lane 1): /hunters/Foo/, /hunters/foo/ and /hunters/FOO/ all
        # returned 200 with three different self-canonicals. The stored form is lowercase, so
        # any other casing 301s to it, querystring intact.
        name = kwargs.get(self.slug_url_kwarg, '')
        if name != name.lower():
            target = reverse('profile_detail', kwargs={'psn_username': name.lower()})
            qs = request.META.get('QUERY_STRING', '')
            return HttpResponsePermanentRedirect(target + ('?' + qs if qs else ''))
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        psn_username = self.kwargs[self.slug_url_kwarg].lower()
        queryset = queryset or self.get_queryset()
        return get_object_or_404(queryset, **{self.slug_field: psn_username})

    def _build_header_stats(self, profile):
        """The hero's figures. Five denormalized columns off the Profile row -- no queries at all.

        It used to also build four NOTABLE PLATINUMS (recent / rarest / fastest / milestone) for tiles the
        hero rebuild had already retired. Nothing rendered them for weeks while they went on costing three
        queries per profile render -- one of them `[milestone_number - 1]` on an ordered queryset, i.e. an
        OFFSET over the profile's entire earned-platinum set -- plus the select_related chain that fed
        them. Same shape as the timeline that was deleted beside them: a provider outliving its surface,
        invisible precisely because nothing renders it.
        """
        return {
            'total_games': profile.total_games,
            'total_earned_trophies': profile.total_trophies,
            'total_unearned_trophies': profile.total_unearned,
            'total_completions': profile.total_completes,
            'average_completion': profile.avg_progress,
        }


    def _build_games_tab_context(self, profile, per_page, page_number):
        """
        Build context for games tab with filtering and pagination.

        Args:
            profile: Profile instance
            per_page: Items per page
            page_number: Current page number

        Returns:
            dict: Context with profile_games and form
        """
        form = ProfileGamesForm(self.request.GET)
        context = {'trophy_log': []}

        if not form.is_valid():
            context['profile_games'] = []
            context['form'] = form
            return context

        # Get form data
        query = form.cleaned_data.get('query')
        platforms = form.cleaned_data.get('platform')
        status = form.cleaned_data.get('status')
        sort_val = form.cleaned_data.get('sort')

        # Build queryset
        # `game.display_image_url` resolves a trusted IGDB cover FIRST, so rendering a grid of games walks
        # Game -> Concept -> IGDBMatch for every row. With only `game` selected that was two extra queries
        # per card -- measured at 52 Concept + 52 IGDBMatch fetches on a 26-game page, ~104 of the tab's
        # ~115 queries.
        #
        # The `defer` is not optional (project CLAUDE.md): `raw_response` is the ~30 KB IGDB API blob that
        # no cover-art template reads, and hauling it per row is what triggered the May 2026 web-server
        # OOM. Widening the join without deferring it trades a query storm for a memory one.
        games_qs = profile.played_games.all().select_related(
            'game', 'game__concept', 'game__concept__igdb_match',
        ).defer('game__concept__igdb_match__raw_response')

        # Apply profile settings
        if profile.hide_hiddens:
            games_qs = games_qs.exclude(user_hidden=True)
        if profile.hide_zeros:
            games_qs = games_qs.exclude(earned_trophies_count=0)

        # Apply filters
        if query:
            games_qs = games_qs.filter(Q(game__title_name__icontains=query))
        if platforms:
            platform_filter = Q()
            for plat in platforms:
                platform_filter |= Q(game__title_platform__contains=plat)
            games_qs = games_qs.filter(platform_filter)
            context['selected_platforms'] = platforms

        # Status -- ONE control replacing what used to be three plat/100% selects plus a completion
        # range. Those were four fields asking a single question (how far did they get), and the card
        # already answers it with a five-state completion bar; these options ARE those states, so the
        # filter and the card read as one vocabulary.
        if status == 'plat':
            games_qs = games_qs.filter(has_plat=True)
        elif status == 'full':
            games_qs = games_qs.filter(progress=100)
        elif status == 'chase':
            games_qs = games_qs.filter(game__defined_trophies__platinum__gt=0, has_plat=False)
        elif status == 'unfinished':
            games_qs = games_qs.filter(progress__lt=100)

        # The genre/theme pickers, community rating/difficulty/fun ranges, time-to-beat range,
        # shovelware exclude and eight unrendered show_*/hide_* community flags were removed in
        # 2026-08 along with eleven sorts. They were DISCOVERY controls inherited wholesale from
        # Browse Games -- they answer "what should I play next", which is a question about a
        # catalogue, not about somebody's history. Removing them also drops this tab's
        # `annotate_community_ratings()` correlated subqueries and its time-to-beat Case.

        # --- Sort ---
        order = ['-last_updated_datetime']
        if sort_val == 'oldest':
            order = ['last_updated_datetime']
        elif sort_val == 'alpha':
            order = [Lower('game__title_name')]
        elif sort_val == 'completion':
            order = ['-progress', Lower('game__title_name')]
        elif sort_val == 'completion_inv':
            order = ['progress', Lower('game__title_name')]
        elif sort_val == 'earned':
            order = ['-earned_trophies_count', Lower('game__title_name')]

        games_qs = games_qs.order_by(*order)

        # Paginate
        games_paginator = Paginator(games_qs, per_page)
        if int(page_number) > games_paginator.num_pages:
            game_page_obj = []
        else:
            game_page_obj = games_paginator.get_page(page_number)

        context['profile_games'] = game_page_obj
        # DLC pack count per game -- ONE grouped query, bounded to the games actually on this page (not
        # the whole library), mirroring how Browse Games builds the same chip. Trophy groups beyond the
        # base 'default' group are the DLC packs.
        page_game_ids = [pg.game_id for pg in game_page_obj]
        context['dlc_map'] = {
            d['game_id']: d['n']
            for d in (
                TrophyGroup.objects.filter(game_id__in=page_game_ids)
                .exclude(trophy_group_id='default')
                .values('game_id').annotate(n=Count('id'))
            )
        } if page_game_ids else {}
        context['form'] = form
        # Options come from the form's constants rather than a bound field's `.choices`, because both
        # controls are CharFields (see ProfileGamesForm.clean_sort). This also matches how the Badges
        # and Ratings tabs already feed their toolbars.
        context['sort_options'] = ProfileGamesForm.SORT_CHOICES
        context['status_options'] = ProfileGamesForm.STATUS_CHOICES
        context['selected_status'] = status
        context['selected_sort'] = sort_val
        # The scroller gates its first fetch on the grid holding a FULL page. This tab never set the size,
        # so the template's default (30) was measured against a server page of 50 -- the two only agreed by
        # accident, and the resume arithmetic after a history restore did not.
        context['scroll_per_page'] = per_page
        return context

    def _build_trophies_tab_context(self, profile, per_page, page_number):
        """The Trophies tab: ONE surface whose shape follows intent.

        No Activity/Log switcher. A search field sits above the day wall; with nothing in it you get the
        wall, and searching swaps it for the matching trophies. That replaced two views because they were
        never two ways of browsing -- Activity is how you browse a history, and the Log was an INDEX
        dressed as a wall. A single trophy has no natural shape (an icon, a name, a percentage), which is
        why no layout for it read well; as search results it does not need one.

        What went with the Log: its sorts (Activity answers recency far better) and its platform and
        rarity-range filters (a power-user cross-section of someone ELSE's history). What stayed is the
        one thing Activity genuinely cannot do -- answer "did they ever get this".
        """
        query, tiers = self._trophy_search_params()

        context = {'trophy_query': query, 'trophy_selected': tiers, 'trophy_tiers': self._TROPHY_TIERS,
                   'is_searching': bool(query or tiers),
                   # The scroller gates its first fetch on the grid being a FULL page, so it needs the size
                   # of whichever shape is rendered -- days or trophies, which page differently.
                   'scroll_per_page': per_page if (query or tiers) else DAYS_PER_PAGE}
        if context['is_searching']:
            context.update(self._build_trophy_search_context(profile, per_page, page_number, query, tiers))
        else:
            context.update(self._build_activity_context(profile))
        return context

    def _trophy_search_params(self):
        """The validated (query, tiers) pair -- the ONE definition of "is this a search".

        `get_template_names` and the context builder used to decide that separately, and the template
        chooser read `?tier=` RAW: a bogus tier built the day wall and then rendered it with the search
        template, which reads a `trophy_log` that does not exist.

        Tiers are a LIST: "their golds and platinums" is one question, and asking it as two searches is
        the kind of thing a filter exists to avoid. Unknown values are dropped rather than rejected, so a
        stale or hand-edited link still answers with whatever of it made sense.
        """
        query = (self.request.GET.get('q') or '').strip()[:_TROPHY_QUERY_MAX]
        known = dict(self._TROPHY_TIERS)
        tiers = [t for t in self.request.GET.getlist('tier') if t in known]
        return query, tiers

    #: Quick cross-sections worth keeping beside the search box. Tier is the one axis of a trophy that is
    #: both obvious to ask for and free to filter -- it is a column on Trophy, not a computed grade.
    _TROPHY_TIERS = [
        ('platinum', 'Platinums'),
        ('gold', 'Gold'),
        ('silver', 'Silver'),
        ('bronze', 'Bronze'),
    ]

    def _build_activity_context(self, profile):
        """The day wall. See `activity_service` for why each tier is fetched only when it is asked for."""
        from trophies.services.activity_service import DAYS_PER_PAGE, build_activity_page

        try:
            page = max(int(self.request.GET.get('page', 1)), 1)
        except (TypeError, ValueError):
            page = 1        # public, crawled URL: a hand-edited ?page= must not 500

        return build_activity_page(profile, page=page)

    def _build_trophy_search_context(self, profile, per_page, page_number, query, tiers):
        """Matching trophies, newest first.

        Sliced rather than paginated: `Paginator` runs `COUNT(*)` over the whole match set on every page,
        and a whale's history is 250,000 rows. The scroller stops when a page comes back short, so the
        count buys nothing. Ordered by recency because that is the only ordering a search result wants --
        "when did they get it" is the follow-up question to "did they".
        """
        try:
            page = max(int(page_number or 1), 1)
        except (TypeError, ValueError):
            page = 1
        offset = (page - 1) * per_page

        # The cards show COVER ART, and `display_image_url` resolves a trusted IGDB cover first -- so the
        # chain is joined and its ~30 KB `raw_response` blob deferred, which must always travel together.
        qs = (
            # Dated only, so the ordering below can come straight off the index. The partial index is
            # ASC NULLS LAST; a reverse scan gives DESC NULLS FIRST, so `nulls_last` matches neither
            # direction and Postgres sorts the entire match set before the LIMIT. Undated trophies have no
            # place in a recency ordering anyway.
            profile.earned_trophy_entries.filter(earned=True, earned_date_time__isnull=False)
            .select_related('trophy', 'trophy__game', 'trophy__game__concept',
                            'trophy__game__concept__igdb_match')
            .defer('trophy__game__concept__igdb_match__raw_response')
        )
        if query:
            qs = qs.filter(
                Q(trophy__trophy_name__icontains=query) | Q(trophy__game__title_name__icontains=query)
            )
        if tiers:
            qs = qs.filter(trophy__trophy_type__in=tiers)

        return {'trophy_log': list(qs.order_by('-earned_date_time')[offset:offset + per_page])}

    # How a visitor can reorder someone's badges. Deliberately SHORTER than the Collection gallery's six:
    # `edition` is an organisational sort that helps an owner audit their own wall, and this
    # is a stranger's read-only view. These four are the four questions a visitor actually asks.
    _BADGE_SORTS = [
        ('earned', 'Recently earned'),
        ('progress', 'Closest to earning'),
        ('rarity', 'Rarest first'),
        ('series', 'Series (A-Z)'),
    ]

    @staticmethod
    def _sort_badges(frames, sort):
        """Order the badge wall.

        Sorted HERE rather than by passing `sort` down to the service: `build_collection_context` does not
        sort at all. Its `sort` argument only picks the gallery dropdown's initial value, because the gallery
        reorders itself client-side in JS -- so handing it a sort would have reordered nothing, and this tab
        has no such JS (importing the gallery's would drag in its whole toolbar).

        Sorting the materialized list is free: it is already built and bounded by engaged series, not by
        library size, so there is no query and nothing here scales with a big account.
        """
        keys = {
            # Unearned badges carry earned_ts 0, so they land together at the end rather than interleaving.
            'earned': lambda f: (-f.get('earned_ts', 0), f.get('series_name', '').lower()),
            # In-progress first, nearest completion at the top -- an earned badge has nothing left to chase
            # and an untouched one has no progress to rank by, so neither belongs in the middle of this.
            'progress': lambda f: (f.get('state') != 'in_progress', -f.get('progress_pct', 0),
                                   f.get('series_name', '').lower()),
            # Rarity is "% of the community holding it", so low is rare. 0 is NOT the rarest -- it is the
            # no-data value (an edition nobody holds yet), so it sorts last instead of leading the wall.
            'rarity': lambda f: (not f.get('rarity_pct'), f.get('rarity_pct', 0),
                                 f.get('series_name', '').lower()),
            'series': lambda f: f.get('series_name', '').lower(),
        }
        return sorted(frames, key=keys[sort])

    def _build_badges_tab_context(self, profile):
        """Badges this hunter holds and is chasing -- the PUBLIC view of their collection.

        Reads the same service the owner's Collection gallery does. That matters for more than tidiness:
        `build_collection_context` resolves per-edition progress from the standings' materialized
        `group_progress` read-model, so it is a handful of bulk reads with no live evaluation and no
        per-badge queries. Live-evaluating badge state is O(engaged) and times out for a heavy account,
        which is why the Collection was built that way in the first place.

        It replaces a reader of the LEGACY badge tables (UserBadge / Badge / UserBadgeProgress), which
        nothing writes any more -- so this tab had been showing a frozen set to everybody.

        In-progress badges are kept rather than filtered out: what someone is chasing is as interesting to a
        visitor as what they already hold, and the medallion's own state treatment already tells the two
        apart without needing a filter to separate them.
        """
        from trophies.services.collection_service import build_collection_context

        context = build_collection_context(profile)

        sort = self.request.GET.get('sort', '')
        if sort not in dict(self._BADGE_SORTS):
            sort = self._BADGE_SORTS[0][0]
        context.update({
            'list_badges': self._sort_badges(context['list_badges'], sort),
            'sort': sort,
            'sort_options': self._BADGE_SORTS,
        })
        return context

    def _build_card_tab_context(self, profile):
        """The owner's Profile Card -- the share-card family's whole-career sibling, previewed inline.

        The preview is the REAL card: the same template the PNG endpoint renders, server-side, with
        live data -- so what the owner sees is what downloads (the family rule, from the share
        modal). No ShareImageCache here: this is a real page on the site origin, where every image
        URL resolves itself, so caching costs land only on the download.
        """
        from django.template.loader import render_to_string

        from core.services import profile_card_service

        try:
            data = profile_card_service.get_card_data(profile)
            # The inline render needs the same keys the PNG context carries, uncached.
            data['avatar_image'] = data['user_avatar_url']
            for m in data['badges']['medallions']:
                m['layers_cached'] = m['layers']
            for key in ('rarest_plat', 'latest_plat'):
                if data.get(key):
                    data[key]['cover_cached'] = data[key]['cover_url']
            card_html = render_to_string('shareables/profile_card.html', data)
        except Exception:
            logger.exception("Profile Card build failed for profile %s", profile.id)
            card_html = ''
        # The family's curated grounds, game-art backings excluded upstream (they need a game,
        # and a career is not one) -- recap's exact filter, so the three cards share one palette.
        from trophies.themes import get_ground_themes
        card_themes = get_ground_themes()
        return {
            'card_html': card_html,
            'card_themes': card_themes,
            'card_png_url': reverse('api:profile-card-png'),
            'card_filename': f"{profile.display_psn_username or profile.psn_username}-profile-card.png",
        }

    def _public_lists_for(self, profile):
        """This hunter's PUBLISHED lists, newest-liked first. The queryset both readers share.

        `.public()` rather than a hand-written `is_public=True, is_deleted=False`: it is the one
        supported read path for somebody else's list, it matches the partial index predicate exactly,
        and it is what keeps a soft-deleted or moderator-removed list off the wall. Browse reads it
        the same way and for the same reason.

        PUBLIC EVEN WHEN YOU ARE LOOKING AT YOURSELF. `/my-lists/` owns private lists and the whole
        management surface; this tab answers what a hunter has put out, which is the same question
        for the owner as for a visitor. Two surfaces managing one thing is the failure being avoided.

        The ordering matches the browse page's default sort (`popular`), so a list does not change
        rank depending on which grid you meet it in.

        NO `select_related('owner')`, deliberately, where the browse page has one. Every row here
        belongs to the profile being viewed, so the owner is already in memory; joining it would
        materialize a fresh copy of a wide row (`about_me`, two JSONFields) once per list to render
        a name this page already knows. `_build_lists_tab_context` assigns it instead.

        The `-pk` tiebreak the rest of the app carries is deliberately absent: `created_at` is
        `auto_now_add` at microsecond resolution and both columns here belong to ONE owner, so there
        is no realistic tie. Add it if this ever sorts across owners.
        """
        from gamelists.models import GameList

        return (GameList.objects.public()
                .filter(owner=profile)
                .order_by('-like_count', '-created_at'))

    def _build_lists_tab_context(self, profile):
        """The lists this hunter has published.

        NOT PAGINATED, because `gamelists.MEMBER_MAX_LISTS` caps an account at 25 lists and the free
        tier at 3 -- so this wall is bounded by a small constant rather than by the profile's size,
        which is the one thing that makes a profile tab dangerous. There is no scroll append and no
        results template; the panel deliberately renders no sentinel, which is how profile_detail.html
        knows not to build a scroller. Raising that cap turns this into a real paginated tab.

        `attach_cover_games` is TWO queries for the whole wall regardless of how many lists it holds,
        and it is where the cover-art discipline lives: `select_related` for the two hops
        `display_image_url` walks, and `raw_response` deferred (the ~30 KB IGDB blob behind the May
        2026 OOM). Building the mosaic here instead would N+1 on every tile.
        """
        from gamelists.models import MEMBER_MAX_LISTS
        from gamelists.services.covers import attach_cover_games

        # THE RENDER CARRIES ITS OWN BOUND, which is the rule `gamelists/models.py` states for this
        # exact shape: the caps live in the service, so a row that arrived another way (a shell
        # write, a data migration, the legacy importer that model comment anticipates, or simply a
        # raised cap) must not be able to turn a public page into an unbounded render. Without this
        # the docstring's "bounded by a small constant" was a claim about a DIFFERENT module.
        lists = self._public_lists_for(profile)[:MEMBER_MAX_LISTS]
        # The owner is the profile being viewed, so hand it over rather than joining it per row.
        # `attach_cover_games` materializes the slice, so this assigns onto the rows the template
        # actually renders.
        rows = attach_cover_games(lists)
        for game_list in rows:
            game_list.owner = profile
        # THE READER'S progress on each list (review ID-12), as the My Lists cards show it: one grouped
        # query for the whole wall, counted in the database. Signed-out readers have no progress to show.
        viewer = getattr(self.request.user, 'profile', None) if self.request.user.is_authenticated else None
        if viewer is not None:
            from gamelists.services import viewer_progress
            viewer_progress.platinumed_by_list(viewer, rows)
        return {'profile_lists': rows}

    #: Finished runs shown on the Challenges tab, newest first. A guard rather than a feature: runs are
    #: sequential and a Calendar run happens once, so reaching this takes years of finishing A-Z and Job
    #: Coverage runs. The run page and the Hall of Fame are where a full history lives.
    CHALLENGES_TAB_FINISHED_LIMIT = 24

    def _visible_runs_for(self, profile):
        """This hunter's runs anybody can see: `visible()`, the one public read path, so a hidden run never
        appears here (hiding means "off my profile"), on your own profile included."""
        from challenges.models import Challenge

        return Challenge.objects.visible().filter(profile=profile)

    def _build_challenges_tab_context(self, profile):
        """This hunter's challenge runs: in progress first, then finished, as the Challenges page's cards.

        TWO QUERIES, and bounded: at most one run in progress per type (`challenge_one_active_per_type`), and
        the finished list sliced. Nothing joins a cover, a slot or the profile -- the card draws type, count
        and progress, all columns on the row, and its hunter line (the one reader of `run.profile`) is
        dropped here with `hide_hunter`.

        In progress follows the types' own order (A-Z, Job Coverage, Calendar), the order My Challenges
        offers them in. Sorted in Python because there are at most three rows.
        """
        from challenges.models import CHALLENGE_TYPE_CHOICES, Challenge

        order = [value for value, _ in CHALLENGE_TYPE_CHOICES]
        in_progress = sorted(Challenge.objects.active().filter(profile=profile),
                             key=lambda run: order.index(run.challenge_type))
        finished = list(Challenge.objects.completed().filter(profile=profile)
                        [:self.CHALLENGES_TAB_FINISHED_LIMIT])
        return {'challenge_runs_in_progress': in_progress, 'challenge_runs_finished': finished}

    def _build_ratings_tab_context(self, profile):
        """What this hunter thinks of what they have played.

        The one tab that is about TASTE rather than totals. Games, Trophies and Badges all answer "how
        much"; this answers "and were they any good", which is the only thing on the profile that a second
        hunter with identical numbers would answer differently.

        Two layers, and the top one is why this is not just a list: a summary of everything they have rated
        (their average score, the hours they have signed off on, and the same synthesized sentence the game
        pages use, pointed at a person instead of a game), then the wall. A rating with no aggregate above
        it is a number without a scale -- 6/10 difficulty means one thing from someone whose average is 3
        and another from someone whose average is 8.

        Both halves are built in `rating_service`, next to the community-average code they must agree with.
        """
        from trophies.services.rating_service import (
            PROFILE_RATING_SORTS, RATINGS_PER_PAGE, build_profile_ratings_page, profile_rating_summary,
        )

        sort = self.request.GET.get('sort', '')
        if sort not in dict(PROFILE_RATING_SORTS):
            sort = PROFILE_RATING_SORTS[0][0]

        try:
            page = max(int(self.request.GET.get('page', 1)), 1)
        except (TypeError, ValueError):
            page = 1        # public, crawled URL: a hand-edited ?page= must not 500

        # Base games and DLC are separate walls. A DLC pack is rated separately from the game it belongs
        # to, so a mixed wall shows the same title twice with two different scores and leaves the reader
        # to work out why. Anything but 'dlc' is games -- a hand-edited `?set=` should land somewhere, not
        # 404.
        rating_set = 'dlc' if self.request.GET.get('set') == 'dlc' else 'games'
        # Not computed for a scroll append: that response is cards only, and the summary describes the
        # whole set, so it would be an extra aggregate per appended page that nothing renders.
        summary = None if self._is_scroll_append() else profile_rating_summary(profile)
        # A hunter who has rated only DLC opens on the DLC wall when no set is asked for: the Games wall
        # would be the empty "No ratings yet" a visitor's chip promised was not there (review ID-11).
        if ('set' not in self.request.GET and summary
                and not summary.get('base_count') and summary.get('dlc_count')):
            rating_set = 'dlc'

        return {
            'rating_summary_stats': summary,
            'profile_ratings': build_profile_ratings_page(
                profile, sort=sort, page=page, dlc=rating_set == 'dlc',
            ),
            'rating_set': rating_set,
            #: The switcher's two chips, in order. A list rather than two hardcoded anchors so the chip
            #: markup is written once -- the same reason the recommendation options are looped.
            'ratings_sets': (('games', 'Games'), ('dlc', 'DLC')),
            'sort': sort,
            'sort_options': PROFILE_RATING_SORTS,
            'scroll_per_page': RATINGS_PER_PAGE,
        }

    def get_context_data(self, **kwargs):
        """Build context for profile detail page with tab-specific content.

        This method delegates to tab-specific helper methods to keep the code
        organized and maintainable. Each tab (games, trophies, badges) has its
        own focused handler method.

        Args:
            **kwargs: Standard Django context keyword arguments

        Returns:
            dict: Context dictionary with profile data, tab content, and metadata
        """
        context = super().get_context_data(**kwargs)
        profile: Profile = self.object
        tab = self.request.GET.get('tab', 'games')
        # Ownership, resolved early because the Card tab depends on it (edit controls read it too).
        is_own_profile = (
            self.request.user.is_authenticated and
            hasattr(self.request.user, 'profile') and
            self.request.user.profile == profile
        )
        # The Card tab is the owner's own share surface. For anyone else the slug is not a tab at
        # all, so it normalizes to the default BEFORE the dispatch / template map / chip loop read
        # it -- half-normalizing is exactly how a visitor would get the card TEMPLATE over the games
        # CONTEXT. `_resolved_tab` carries the decision to get_template_names, which otherwise
        # re-reads the raw query string on the HTMX path.
        if tab == 'card' and not is_own_profile:
            tab = 'games'
        # LISTS normalizes away when there is nothing behind it, for exactly the reason `card` does
        # above: its chip is conditional, so without this a hand-typed `?tab=lists` on a hunter with
        # no public lists selected a tab that HAS no chip -- every chip rendering
        # `aria-selected="false"`, nothing wearing `is-active`, and `slideViewIn`'s order array
        # missing the slug it was handed. A switcher with nothing selected reads as broken.
        #
        # Reachable two ways: the typed URL, and a chip that went stale because the list was
        # unpublished, deleted or moderated between the render that drew it and the click.
        #
        # Computed ONCE and reused by the chip loop below, which is why it is stored rather than
        # called twice -- the first cut ran this `.exists()` and then evaluated the same queryset
        # again a few lines later.
        self._has_public_lists = (profile.psn_history_public
                                  and self._public_lists_for(profile).exists())
        if tab == 'lists' and not self._has_public_lists:
            tab = 'games'
        # CHALLENGES, the same conditional-chip rule as Lists (owner, 2026-10-09): offered only when the
        # hunter has a visible run, so most profiles at launch do not grow an empty tab. Computed once and
        # reused by the chip loop below.
        self._has_visible_runs = (profile.psn_history_public
                                  and self._visible_runs_for(profile).exists())
        if tab == 'challenges' and not self._has_visible_runs:
            tab = 'games'
        # RATINGS, the same rule for a visitor (review ID-11, 2026-10-26): a tab that opens on "No ratings
        # yet" is a door to an absence. The owner keeps it either way, because for them the empty tab is
        # where Rate My Games starts. An indexed `.exists()`, like the two above.
        from trophies.models import UserConceptRating
        self._shows_ratings = is_own_profile or (profile.psn_history_public
                                                 and UserConceptRating.objects.filter(profile=profile).exists())
        if tab == 'ratings' and not self._shows_ratings:
            tab = 'games'
        # And the same normalization for anything that is not a tab at all. The dispatch below
        # already defaults an unknown slug to games, but `_resolved_tab` kept the raw string, and
        # `get_template_names` has no default of its own -- so `?tab=anything` over HTMX fell past
        # both template maps and answered with the WHOLE PAGE, which htmx then swapped into the tab
        # panel: a complete document nested inside a card grid. The InfiniteScroller path reached it
        # too, since it rebuilds the query string from the address bar, so a stale bookmark plus a
        # scroll appended a second copy of the site to the results.
        #
        # The example here used to be `?tab=lists`, from the window when the legacy tab had been
        # pulled. It is a real tab again as of 2026-09, so the example was changed rather than left
        # to read as though the slug were still invalid.
        if tab not in self._TAB_TEMPLATES:
            tab = 'games'
        self._resolved_tab = tab
        per_page = 50
        page_number = self.request.GET.get('page', 1)

        # Two providers used to run here and neither does any more (2026-08).
        #
        # SHOWCASES are hidden pending a ground-up rebuild of profile customization -- the doors are
        # closed but every row is intact, so restoring them is putting this call and the include back.
        # They were deliberately ungated (a shared profile link is mostly opened logged-out, which is
        # the audience the customization existed for), so hiding them is a product decision, not a
        # cost one; the page simply got cheaper on the way.
        #
        # The TIMELINE is gone outright. It had rendered nowhere since the header rebuild dropped its
        # include, while still being built and discarded on every authenticated render of every tab.
        # Its content had rotted too: a third of its events read the dead legacy UserBadge tables.
        #
        # The four Platinum Highlight cards below are deliberately NOT gated and stay: they render a
        # "None" empty state when absent, so skipping them would misreport the profile to logged-out
        # visitors rather than hiding a section, and they are cheap (two denormed FKs plus two lookups
        # bounded by the profile's ProfileGame rows).
        context['header_stats'] = self._build_header_stats(profile)

        # Gaming history is opt-out, and until now the ONLY thing enforcing that was
        # `{% if profile.psn_history_public %}` in profile_detail.html. An HTMX request is answered with
        # the tab template DIRECTLY (get_template_names), which never renders that parent -- so
        # `?tab=games` + `HX-Request: true` returned a private hunter's library to anyone who asked.
        #
        # The hole was dormant for badges, whose tab read legacy tables nothing writes, and live for the
        # rest. Enforced here instead, where both render paths pass: no tab context is built at all, so a
        # private profile costs nothing to render rather than building a wall that gets thrown away.
        self._history_visible = profile.psn_history_public

        # Delegate to tab-specific handler methods
        if not self._history_visible:
            tab_context = {}
        elif tab == 'games':
            tab_context = self._build_games_tab_context(profile, per_page, page_number)
        elif tab == 'trophies':
            tab_context = self._build_trophies_tab_context(profile, per_page, page_number)
        elif tab == 'badges':
            tab_context = self._build_badges_tab_context(profile)
        elif tab == 'ratings':
            tab_context = self._build_ratings_tab_context(profile)
        elif tab == 'lists':
            tab_context = self._build_lists_tab_context(profile)
        elif tab == 'challenges':
            tab_context = self._build_challenges_tab_context(profile)
        elif tab == 'card':
            tab_context = self._build_card_tab_context(profile)
        else:
            # Default to games tab if invalid tab specified
            tab_context = self._build_games_tab_context(profile, per_page, page_number)

        context.update(tab_context)

        # Add shared metadata. YOUR OWN PROFILE IS MY PURSUIT'S, a visitor's view of anyone is Community's
        # (review ID-13, 2026-10-26): opening it from the avatar used to drop the owner into Community /
        # Hunters, the same hand-off a game list's page fixed for its owner (`hub_subnav_override`).
        context['breadcrumb'] = _profile_crumbs(profile, is_own_profile)
        if is_own_profile:
            self.request.hub_subnav_override = OWN_PROFILE_HUB
        context['current_tab'] = tab
        # The tabs the switcher renders, in order.
        profile_tabs = [
            ('games', 'Games'),
            ('trophies', 'Trophies'),
            ('badges', 'Badges'),
        ]
        if self._shows_ratings:
            profile_tabs.append(('ratings', 'Ratings'))
        # LISTS, rebuilt against `gamelists` in 2026-09. The legacy tab was removed when the old
        # system was parked, and the note left here asked the revamp to bring its own rather than
        # inherit it; this is that. Before it existed there was no author-scoped view of lists
        # ANYWHERE -- browse filters on text, game count and a follow scope, never on a person -- so
        # meeting a list and asking who made it dead-ended on a profile that never mentioned lists.
        #
        # CONDITIONAL, on the same principle as the Card chip below: a door is only offered when
        # there is something behind it. At launch almost no profile has a public list, and a chip
        # that is empty for everybody is chrome on every profile render plus crowding on a switcher
        # that has to survive 375px.
        #
        # `.exists()`, NOT a count, and resolved once up with the tab normalization. The removed
        # tab's actual sin was a `COUNT(*)` against the parked system on every profile render, into
        # a context key no template read; an indexed existence check that decides whether to draw a
        # chip is not that (`glst_owner_idx` serves it).
        #
        # The `psn_history_public` half of `_has_public_lists` is a SAVED QUERY, not the privacy
        # guard -- worth being exact about, because the comment that used to sit here read as though
        # it were the guard. What actually hides this chip on a private profile is the template's
        # `{% if profile.psn_history_public %}` around the whole switcher; dropping that half changes
        # no rendered byte, which is mutation-checked in test_profile_lists_tab.py. It stays because
        # the strip is not rendered for that profile at all, so it is a question nothing can read the
        # answer to.
        if self._has_public_lists:
            profile_tabs.append(('lists', 'Lists'))
        if self._has_visible_runs:
            profile_tabs.append(('challenges', 'Challenges'))
        # The Card tab is owner-only: the share-card family only ever serves your OWN card (same
        # rule as the plat card endpoints), so a visitor is not offered a chip that would 403.
        if is_own_profile:
            profile_tabs.append(('card', 'Card'))
        context['profile_tabs'] = tuple(profile_tabs)

        context['tab_template'] = self._TAB_TEMPLATES.get(tab, self._TAB_TEMPLATES['games'])

        # Own profile check (for edit controls; computed with the tab normalization above)
        context['is_own_profile'] = is_own_profile

        # The hero's refresh control. Signed-in only, on the rule "open to ADD a hunter nobody tracks
        # yet, signed-in to REFRESH one we already have" -- adding is the anonymous landing pitch and
        # stays open, refreshing a tracked profile is not part of it. Shown on your own profile too:
        # the navbar panel also offers it, but hiding it here is a special case that costs more than it
        # saves.
        #
        # NO NEW QUERIES: `last_synced` and `sync_tier` are already on `profile`, and the outage flag is
        # a Redis read. This page's query counts are pinned in test_profile_detail_queries.py.
        context['can_request_refresh'] = self.request.user.is_authenticated
        context['refresh_seconds'] = SyncService.get_seconds_to_next_sync(profile)
        context['psn_outage'] = PSNManager.is_psn_outage_active()

        # The hero's headline Trophies figure cannot move on its own while a sync runs: `total_trophies`
        # waits for finalize, while the four tier denorms climb live through the walk. Derived from those
        # tiers it keeps up. TWO SEPARATE QUESTIONS decide that, and conflating them into one condition
        # broke the feature's main path -- the hook was absent on a settled profile, so pressing Refresh
        # left the headline frozen at its pre-sync value for the life of the page, which is exactly the
        # contradiction this exists to remove.
        #
        # (1) WOULD a derived total be honest for this hunter? Only with no display filter on.
        #     `total_trophies` is FILTER-RESPECTING (`hide_hiddens` + `hide_zeros`, see
        #     profile_stats_service.update_profile_trophy_counts); the four tier counters are NOT -- the
        #     model calls them out as unfiltered and their sum is by definition `total_trophies_raw`. So
        #     for a hunter who hides games the derived figure is HIGHER than the one finalize will write,
        #     and it would climb all sync and then DROP on reload. A number going backwards reads as data
        #     loss, which is worse than one that honestly does not move.
        #
        #     Gated on both filters rather than on an argument about which of them can actually shift an
        #     earned-trophy count. One condition is cheaper than an argument that has to stay true.
        #
        #     This answer drives the `data-live-total` HOOK, so the controller can keep the figure in
        #     step through a sync it starts after page load.
        #
        # (2) Is the rendered value stale RIGHT NOW? Any state but a settled one. 'error' counts: a failed
        #     sync leaves the tier denorms already advanced by the partial walk while `total_trophies` was
        #     never rewritten, and it stays that way until the next SUCCESSFUL finalize. The derived sum is
        #     the more current figure there, not the less.
        #
        # NOT `profile.total_trophies_raw`, though the model documents that column as by definition this
        # same sum. Summing the four counters the template is about to render cannot disagree with the
        # figures on screen; a separate column can drift from them. (It is signal-maintained and
        # nightly-reconciled, so drift is unlikely -- but "unlikely to disagree" is a weaker property than
        # "cannot", for a figure whose entire job is not contradicting its neighbours.)
        #
        # No new queries either way: every column here is already loaded, and none of them is nullable.
        context['can_derive_trophy_total'] = not profile.hide_hiddens and not profile.hide_zeros
        context['live_trophy_total'] = (
            profile.total_plats + profile.total_golds + profile.total_silvers + profile.total_bronzes
        ) if context['can_derive_trophy_total'] and profile.sync_status != 'synced' else None

        if profile.psn_history_public:
            context['seo_description'] = (
                f"{profile.display_psn_username}'s PlayStation trophy profile. "
                f"Level {profile.trophy_level}, {profile.total_trophies} trophies, "
                f"{profile.total_games} games."
            )
        else:
            # The page refuses to show this hunter's stats; the meta must not leak them either.
            context['seo_description'] = (
                f"{profile.display_psn_username} on Platinum Pursuit."
            )


        return context

    # Template maps for HTMX partial responses. Also the map `get_context_data` picks `tab_template` from,
    # so the full-page render and the HTMX swap cannot answer with different templates for the same tab.
    _TAB_TEMPLATES = {
        'games': 'trophies/partials/profile_detail/tabs/games_tab.html',
        'trophies': 'trophies/partials/profile_detail/tabs/trophies_tab.html',
        'badges': 'trophies/partials/profile_detail/tabs/badges_tab.html',
        'ratings': 'trophies/partials/profile_detail/tabs/ratings_tab.html',
        # No `_RESULTS_TEMPLATES` or `_INFINITE_SCROLL_TEMPLATES` entry, and that is the design: the
        # wall is capped at `gamelists.MEMBER_MAX_LISTS` so it never has a second page.
        'lists': 'trophies/partials/profile_detail/tabs/lists_tab.html',
        # No results or infinite-scroll entry: the tab is bounded (one run in progress per type, and the
        # finished list capped at `CHALLENGES_TAB_FINISHED_LIMIT`), so it never has a second page.
        'challenges': 'trophies/partials/profile_detail/tabs/challenges_tab.html',
        'card': 'trophies/partials/profile_detail/tabs/card_tab.html',
    }
    _RESULTS_TEMPLATES = {
        'games': 'trophies/partials/profile_detail/tabs/games_results.html',
        'trophies': 'trophies/partials/profile_detail/tabs/trophies_results.html',
        'ratings': 'trophies/partials/profile_detail/tabs/ratings_results.html',
    }
    _INFINITE_SCROLL_TEMPLATES = {
        'games': 'trophies/partials/profile_detail/game_list_items.html',
        'trophies': 'trophies/partials/profile_detail/trophy_list_items.html',
        'ratings': 'trophies/partials/profile_detail/rating_list_items.html',
    }
    #: The trophies tab has two views, and only one of them scrolls tiles -- Activity appends day tiles,
    #: while the Log appends trophy rows. Keyed by view so the scroller cannot be handed the wrong half.
    _INFINITE_SCROLL_VIEWS = {
        ('trophies', 'activity'): 'trophies/partials/profile_detail/activity_tiles.html',
        ('trophies', 'search'): 'trophies/partials/profile_detail/trophy_list_items.html',
    }

    def _is_scroll_append(self):
        """True when `InfiniteScroller` is asking for the next page of cards.

        One definition, read by both the context builders (which skip work the append never renders) and
        `get_template_names` (which answers with the items partial). Two copies of a condition that picks
        the TEMPLATE and the condition that picks the CONTEXT is exactly how the trophies tab ended up
        rendering the search template over the day wall's context.
        """
        return self.request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        # A STALE CHIP LANDS ON GAMES, AND THE ADDRESS BAR MUST SAY SO. The chip pushes its own
        # `?tab=` into history, so a Lists or Challenges chip that went stale (the last list
        # unpublished, the last run hidden) between render and click would leave the URL naming a tab
        # the panel is not showing -- and the page script reads the tab from the URL, so it would wire
        # the Games grid with another tab's card selectors. htmx lets the response's HX-Push-Url
        # override the pushed URL. The full-page path is fixed by the page script, which replaces the
        # URL with `current_tab` on load.
        requested = self.request.GET.get('tab')
        resolved = getattr(self, '_resolved_tab', None)
        if (getattr(self.request, 'htmx', False) and requested and resolved
                and requested != resolved):
            response['HX-Push-Url'] = f'{self.request.path}?tab={resolved}'
        return response

    def get_template_names(self):
        # The normalized tab from get_context_data (which always runs first on a real request);
        # falling back to the raw query string keeps the map's own games default as the backstop.
        tab = getattr(self, '_resolved_tab', self.request.GET.get('tab', 'games'))

        # A private profile never answers with a tab body, on ANY path. Returning the full page instead
        # means the request renders profile_detail.html, whose `{% if profile.psn_history_public %}` drops
        # the tabs -- so the two render paths agree instead of one having its own back door. Defaults to
        # hidden if the flag was never set: this runs after get_context_data on every real request, and an
        # unset attribute should fail closed.
        if not getattr(self, '_history_visible', False):
            return super().get_template_names()

        # HTMX partial swap (tab switch or filter change)
        if getattr(self.request, 'htmx', False):
            target = self.request.htmx.target
            if target == 'tab-results' and tab in self._RESULTS_TEMPLATES:
                return [self._RESULTS_TEMPLATES[tab]]
            if tab in self._TAB_TEMPLATES:
                return [self._TAB_TEMPLATES[tab]]

        # Infinite scroll (XMLHttpRequest from InfiniteScroller)
        if self._is_scroll_append():
            # The trophies tab appends day TILES while browsing and trophy CARDS while searching, so the
            # scroller's template follows the same intent the page does.
            searching = tab == 'trophies' and any(self._trophy_search_params())
            keyed = self._INFINITE_SCROLL_VIEWS.get((tab, 'search' if searching else 'activity'))
            if keyed:
                return [keyed]
            if tab in self._INFINITE_SCROLL_TEMPLATES:
                return [self._INFINITE_SCROLL_TEMPLATES[tab]]

        return super().get_template_names()


class ProfileDayView(View):
    """One day of a hunter's activity: the sessions inside it.

    A REAL URL, not just a modal payload. The profile is public and crawled, and content reachable only by
    clicking is invisible to a crawler and impossible to link to -- so a day is addressable, the browser's
    back button works on it, and someone without JS gets a page instead of a dead tile. HTMX asks for the
    same URL and drops the partial into the modal; the only difference is which template answers.

    Gated on `psn_history_public` in its own right. The tab's guard lives in the profile view, and an
    endpoint on its own URL would otherwise be a side door around it -- the exact shape of the HTMX bypass
    that made the tabs leak.
    """

    def get(self, request, psn_username, day):
        # Same casing rule as the profile page (SEO Lane 1): one casing, one URL.
        if psn_username != psn_username.lower():
            query = request.META.get('QUERY_STRING')
            return HttpResponsePermanentRedirect(
                reverse('profile_day', kwargs={'psn_username': psn_username.lower(), 'day': day})
                + (f'?{query}' if query else '')
            )
        from datetime import date
        from trophies.services.activity_service import day_sessions

        # `.lower()` + exact, as ProfileDetailView does: `iexact` compiles to UPPER(col) = UPPER(%s),
        # which cannot use the unique index and seq-scans every Profile on each modal open.
        profile = get_object_or_404(Profile, psn_username=psn_username.lower())
        if not profile.psn_history_public:
            raise Http404

        try:
            when = date.fromisoformat(day)
        except ValueError:
            raise Http404       # client-supplied; a malformed date is not a 500

        sessions = day_sessions(profile, when)
        if not sessions:
            raise Http404       # a day with nothing in it is not a page

        # Paged by whole games: a heavy hunter's day holds 10,000+ trophies, and drawing them all ran past the
        # worker's time limit. The modal shows the first page and links to the rest.
        from trophies.services.activity_service import adjacent_days, attach_day_trophies, day_page
        try:
            page = day_page(sessions, int(request.GET.get('page', '1')))
        except ValueError:
            raise Http404       # client-supplied, like the date
        if page is None:
            raise Http404

        # Both templates render every game OPEN, so both need the trophies in the HTML: one grouped query
        # for the page's games rather than one per session.
        attach_day_trophies(profile, when, page['sessions'])

        own = _is_own(request, profile)
        if own:
            request.hub_subnav_override = OWN_PROFILE_HUB
        # The neighbours are the PAGE's (`activity_day.html`); the modal partial draws no nav.
        htmx = getattr(request, 'htmx', False)
        prev_day, next_day = (None, None) if htmx else adjacent_days(profile, when)

        context = {
            'profile': profile,
            'day': when,
            'sessions': page['sessions'],
            'day_page': page,
            # The day's totals, not the page's: the header describes the whole day on every page.
            'day_trophies': sum(s['trophies'] for s in sessions),
            'day_platinums': sum(1 for s in sessions if s['has_platinum']),
            'breadcrumb': _profile_crumbs(profile, own, day=when),
            'prev_day': prev_day,
            'next_day': next_day,
        }
        template = ('trophies/partials/profile_detail/activity_day_modal.html'
                    if htmx else 'trophies/activity_day.html')
        return render(request, template, context)


_LINKED_ELSEWHERE = 'This PSN account is already linked to another user.'


def _claimed_by_someone_else(profile, user):
    return bool(profile.user_id) and profile.user_id != user.pk


def _code_is_live(profile):
    return bool(profile.verification_code and profile.verification_expires_at
                and profile.verification_expires_at >= timezone.now())


def _ensure_fresh_code(profile):
    """Give the profile a live verification code. Returns True when it had to issue a new one."""
    if _code_is_live(profile):
        return False
    profile.generate_verification_code()
    return True


class LinkPSNView(LoginRequiredMixin, View):
    """
    Multi-step view for linking PSN account to web account.

    Steps:
    1. User enters PSN username
    2. System generates verification code and syncs profile
    3. User adds code to PSN "About Me" section
    4. System verifies code presence via PSN API
    5. Profile is linked to authenticated user account

    Handles profile creation, sync, verification code generation, and final verification.
    """
    template_name = 'account/link_psn.html'
    # 'account_login', NOT 'login' -- no URL carries that name, so the old value turned every
    # anonymous hit into a NoReverseMatch 500 instead of a login redirect (audit-caught).
    login_url = reverse_lazy('account_login')
    form_class = LinkPSNForm

    def get(self, request):
        if hasattr(request.user, 'profile') and request.user.profile.is_linked:
            messages.info(request, 'This PSN account is already linked to a web account.')
            # Home, NOT 'link_psn' -- redirecting back to this same URL was an infinite loop
            # for every already-linked visitor (audit-caught).
            return redirect('home')

        # The landing's "That's you? Sign up free to claim it" carries the name it found: as `?psn=` (allauth's `next`,
        # when the email is confirmed promptly) or from the session (`claimed_psn`, which outlives allauth's 15-minute
        # pending login and "Fix it", and is shown only to the account that claimed it). Only a name the field
        # itself accepts is used; anything else is dropped silently, never shown as an error they did not cause.
        initial = {}
        psn = (request.GET.get('psn') or claimed_psn.claimed_name(request) or '').strip()
        if psn:
            probe = self.form_class({'psn_username': psn})
            if probe.is_valid():
                initial['psn_username'] = probe.cleaned_data['psn_username']
        form = self.form_class(initial=initial)
        context = {'form': form, 'step': 1}
        return render(request, self.template_name, context)

    def post(self, request):
        action = request.POST.get('action')
        psn_outage = bool(redis_client.get('site:psn_outage'))

        if action == 'submit_username':
            claimed_psn.forget(request)   # the prefill has done its job, whatever name they submit
            form = self.form_class(request.POST)
            if form.is_valid():
                psn_username = form.cleaned_data['psn_username'].lower().strip()
                try:
                    profile, created = Profile.objects.get_or_create(psn_username=psn_username)
                    if _claimed_by_someone_else(profile, request.user):
                        raise ValueError(_LINKED_ELSEWHERE)

                    time_since_last_sync = profile.get_time_since_last_sync()
                    if created:
                        PSNManager.initial_sync(profile)
                    else:
                        profile.attempt_sync()

                    _ensure_fresh_code(profile)

                    if psn_outage:
                        messages.warning(
                            request,
                            'PlayStation Network is currently unavailable. '
                            'Verification will not work until PSN recovers. '
                            'Your code has been generated and will be ready when service returns.'
                        )

                    context = {
                        'form': form,
                        'step': 2,
                        'verification_code': profile.verification_code,
                        'profile': profile,
                    }
                    return render(request, self.template_name, context)
                except ValueError as e:
                    messages.error(request, str(e))
                except Exception:
                    logger.exception("Link PSN: starting the sync failed for %s", psn_username)
                    messages.error(request, 'An error occurred during sync. Please try again later.')
            return render(request, self.template_name, {'form': form, 'step': 1})
        elif action == 'verify':
            if psn_outage:
                form = self.form_class(request.POST)
                psn_username = form.data.get('psn_username', '')
                messages.error(
                    request,
                    'PlayStation Network is currently unavailable. '
                    'Please try verifying again once service recovers.'
                )
                return self._back_to_step_two(request, psn_username)

            form = self.form_class(request.POST)
            if form.is_valid():
                psn_username = form.cleaned_data['psn_username'].lower()
                try:
                    start_time = timezone.now().timestamp()
                    profile = Profile.objects.get(psn_username=psn_username.lower())
                    # The same two checks every return to step 2 makes (FV-20). Without them a hunter who
                    # came back after the hour sat through a whole verification sync with a code that could
                    # never pass, and was then told PSN "may still be updating".
                    if _claimed_by_someone_else(profile, request.user) or not _code_is_live(profile):
                        return self._back_to_step_two(request, psn_username)
                    VerificationService.start_verification_sync(profile)

                    messages.info(request, "Verification in progress...")
                    context = {
                        'form': self.form_class(initial={'psn_username': psn_username}),
                        'step': 3,
                        'verification_code': profile.verification_code,
                        'profile': profile,
                        'start_time': str(start_time),
                    }
                    return render(request, self.template_name, context)
                except Profile.DoesNotExist:
                    messages.error(request, "Profile not found. Please start over.")
                    return redirect('link_psn')
                except Exception:
                    logger.exception("Link PSN: starting verification failed for %s", psn_username)
                    messages.error(request, "An error occurred during verification. Please try again.")
                    return self._back_to_step_two(request, psn_username)

        return redirect('link_psn')

    def _back_to_step_two(self, request, psn_username):
        """Re-render the verify step for a hunter who already holds a code, or start over when the
        profile is gone. Every return to step 2 must carry the code and the profile: the generic
        error path once rendered step 2 without them, and the hunter got an empty code box (FV-19).

        It also re-runs step 1's two checks (FV-20): the code is regenerated if its hour ran out while
        the hunter was away (it used to be shown as-is, so they pasted a code that could never pass),
        and a profile someone else linked in the meantime sends them back to the start."""
        profile = Profile.objects.filter(psn_username=psn_username.lower()).first()
        if profile is None:
            return redirect('link_psn')
        if _claimed_by_someone_else(profile, request.user):
            messages.error(request, _LINKED_ELSEWHERE)
            return redirect('link_psn')
        if _ensure_fresh_code(profile):
            messages.info(request, 'Your code ran out, so here is a new one. Swap it into About, then verify.')
        return render(request, self.template_name, {
            'form': self.form_class(initial={'psn_username': psn_username}),
            'step': 2,
            'verification_code': profile.verification_code,
            'profile': profile,
        })


class ProfileVerifyView(LoginRequiredMixin, View):
    """
    AJAX endpoint for polling PSN verification status during link flow.

    Checks if profile has been synced since verification started and
    if verification code appears in PSN "About Me" section.
    Links profile to user account upon successful verification.

    Rate limited to 60 requests per minute per user.
    """
    @method_decorator(ratelimit(key='user', rate='60/m', method='GET'))
    def get(self, request):
        if redis_client.get('site:psn_outage'):
            return JsonResponse({
                'psn_outage': True,
                'error': 'PlayStation Network is currently unavailable. '
                         'Verification will resume when PSN recovers.',
            }, status=503)

        user = request.user
        profile_id = request.GET.get('profile_id')
        start_time = request.GET.get('start_time')
        if not profile_id:
            return JsonResponse({'error': 'Profile id required'}, status=400)
        if not start_time:
            return JsonResponse({'error': 'start_time required'}, status=400)

        try:
            start_time_float = float(start_time)
        except ValueError:
            return JsonResponse({'error': 'Invalid start_time format'}, status=400)

        try:
            profile = Profile.objects.get(id=profile_id)
        except Profile.DoesNotExist:
            return JsonResponse({'error': 'Profile not found'}, status=404)

        verified = False
        synced = False
        if profile.last_synced.timestamp() > start_time_float:
            # This attempt's sync has finished, and it decides: the save that bumps last_synced also
            # records whether Gaming History is private, and a private profile must not link (it
            # would never sync a trophy). Without this the poll linked it, because the privacy error
            # status arrives seconds later.
            if not profile.psn_history_public:
                return JsonResponse({'error': PRIVATE_HISTORY_MESSAGE}, status=400)
            synced = True
            verified = profile.verify_code(profile.about_me)
            if verified:
                profile.link_to_user(user)
        elif profile.sync_status == 'error':
            # Only before this attempt's sync finishes, so a finished sync always decides. Step 2
            # cleared any error an earlier attempt left (VerificationService.start_verification_sync),
            # so this is almost always this attempt's own failure.
            if not profile.psn_history_public:
                return JsonResponse({'error': PRIVATE_HISTORY_MESSAGE}, status=400)
            return JsonResponse({'error': 'PSN sync failed. Please try again in a few minutes.'}, status=400)

        return JsonResponse({
            'synced': synced,
            'verified': verified,
        })

