import datetime as dt
from urllib.parse import urlencode

from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.dateparse import parse_datetime
from django.views.generic import TemplateView
from django_htmx.http import HttpResponseClientRedirect

from core.error_views import not_found
from guestbook import rules as guestbook

from .campaign import Campaign, eastern, previewing_campaign
from .models import CHAPTERS, DEFAULT_INTRO, DEFAULT_TITLE, FINAL_CHAPTER, OPENING, PLATINUM, TROPHIES

#: With `?preview=anniversary`, `&at=2032-03-15T14:00` stands at that Eastern time. Without it, the preview stands here.
THE_END = dt.datetime(9999, 1, 1, tzinfo=dt.timezone.utc)

JOURNEY = 'anniversary/_journey.html'
TROPHY_LIST = 'anniversary/_trophy_list.html'


class AnniversaryView(TemplateView):
    """The hub, the opening, and one page per trophy: the Journey, with a different thing on display.

    | Address            | Shows                                                                                  |
    |--------------------|----------------------------------------------------------------------------------------|
    | the hub            | the newest chapter (the opening until there is one), then the Trophy List once archived |
    | `opening/`         | the opening, always                                                                    |
    | `1/` to `8/`       | that trophy, or a redirect to the hub while it is locked                               |
    | `trophies/`        | the Trophy List (`TrophyListView`)                                                     |

    An htmx request gets the display alone (`_stage.html`); everything else gets the page around it. A locked trophy's
    redirect is the same whether the trophy is unwritten, unfinished or merely early, so it says nothing about which.
    """
    template_name = 'anniversary/hub.html'
    position = None        # None: the hub picks

    def dispatch(self, request, *args, **kwargs):
        try:
            response = super().dispatch(request, *args, **kwargs)
        except Http404 as missing:      # answered here, or it would leave without the headers below
            response = not_found(request, missing)
        # The page changes at an exact second, and one address answers in two shapes. No copy may outlive either, the
        # "not here yet" included.
        patch_cache_control(response, private=True, no_store=True)
        patch_vary_headers(response, ['HX-Request'])
        return response

    def get(self, request, *args, **kwargs):
        preview = previewing_campaign(request)
        campaign = Campaign.load(now=self._preview_time() if preview else None, preview=preview)
        self.kept = {k: request.GET[k] for k in ('preview', 'at') if k in request.GET} if preview else {}
        if not campaign.is_open:
            if preview:
                return self.render_to_response({'campaign': campaign, 'preview': True})
            raise Http404
        if not preview:      # its clock is not the real one, so nothing it finds overdue is
            campaign.report_overdue()
        return self.show(campaign, **kwargs)

    def show(self, campaign, position=None):
        if position is not None and position not in TROPHIES:
            raise Http404
        if position is None:
            position = self.position
        if position is None:
            return self._trophy_list(campaign) if campaign.is_archive else self._journey(campaign, campaign.featured)
        entry = campaign.released(position)
        if entry is None:
            hub = reverse('anniversary') + self._query()
            return HttpResponseClientRedirect(hub) if self.request.htmx else HttpResponseRedirect(hub)
        return self._journey(campaign, entry)

    def get_template_names(self):
        return ['anniversary/_stage.html' if self.request.htmx else self.template_name]

    def _preview_time(self):
        try:
            at = parse_datetime(self.request.GET.get('at', ''))
        except ValueError:      # well formed but impossible, like the 31st of February
            at = None
        if at and not at.tzinfo:
            at = eastern(at)      # None for a time the clocks skip or repeat. The links offered carry their offset
        return at or THE_END

    def _query(self, **extra):
        """A querystring that keeps a preview a preview as you click around it. '' for a visitor with nothing to add."""
        query = urlencode(extra | self.kept)
        return f'?{query}' if query else ''

    # ── The two views ──

    def _journey(self, campaign, entry):
        """One chapter: its picture, the timeline, its words, and the way to the ones either side."""
        slots = campaign.slots
        shown = [campaign.opening, *(slot.entry for slot in slots if slot.entry)]
        here = shown.index(entry)
        following = shown[here + 1] if here + 1 < len(shown) else None
        locked = [slot for slot in slots if not slot.entry]
        dated = [slot for slot in locked if slot.at]
        final = campaign.released(FINAL_CHAPTER)
        return self._page(
            campaign, entry, JOURNEY, slots=slots,
            scene=final if entry.position == PLATINUM else entry,      # it has no picture: it is that chapter's ending
            slot=next((slot for slot in slots if slot.entry == entry), None),
            previous=shown[here - 1] if here else None,
            following=following,
            # At the end of what is out: the next to open, or a late one when nothing left has a date.
            upcoming=None if following else min(dated, key=lambda slot: slot.at, default=locked[0] if locked else None),
            platinum=campaign.released(PLATINUM) if entry.position == FINAL_CHAPTER else None,
            guestbook=guestbook.beside(campaign, entry),
            two_places=entry.position in CHAPTERS,      # for the timeline: under the words on a phone, over them elsewhere
            seo_title=entry.title,
            seo_description=entry.trophy_description or campaign.opening.heading,
        )

    def _trophy_list(self, campaign):
        """Every trophy, the Platinum first. `?chapter=` keeps the chapter the reader came from selected. One that is
        locked, or was never real, is ignored without comment: the page is the same as with no choice at all."""
        choices = {str(n): campaign.released(n) for n in (OPENING, *TROPHIES)}
        entry = choices.get(self.request.GET.get('chapter')) or campaign.featured
        *chapters, platinum = campaign.slots
        opening = campaign.opening
        return self._page(
            campaign, entry, TROPHY_LIST, slots=[platinum, *chapters],
            latest=campaign.featured, is_archive=campaign.is_archive,
            grade_totals=campaign.grade_totals,
            intro=opening.collection_intro or DEFAULT_INTRO,
            seo_title=opening.collection_title or DEFAULT_TITLE,
            seo_description=opening.collection_intro or DEFAULT_INTRO,
        )

    def _page(self, campaign, entry, body, **context):
        """What both views need. `entry` is the chapter selected in either."""
        opening = campaign.opening
        return self.render_to_response(self.get_context_data(
            campaign=campaign if campaign.preview else None,      # it holds the unreleased rows: the preview bar's alone
            preview=campaign.preview,
            body=body,
            on_list=body == TROPHY_LIST,
            entry=entry,
            is_opening=entry.position == OPENING,
            opening=opening,
            collection=opening.collection_title or DEFAULT_TITLE,
            unlocked=campaign.unlocked,
            total=len(TROPHIES),
            progress=campaign.unlocked / len(TROPHIES) * 100,
            social_url=self.request.build_absolute_uri(opening.social_image.url) if opening.social_image else '',
            suffix=self._query(),
            trophies_url=reverse('anniversary_trophies') + self._query(chapter=entry.position),
            **context,
        ))


class TrophyListView(AnniversaryView):
    """The Trophy List at its own address, whatever the hub is showing."""

    def show(self, campaign):
        return self._trophy_list(campaign)
