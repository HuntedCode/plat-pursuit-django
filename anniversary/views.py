import datetime as dt

from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.dateparse import parse_datetime
from django.views.generic import TemplateView
from django_htmx.http import HttpResponseClientRedirect

from core.previews import previewing

from .campaign import EASTERN, Campaign
from .models import FINAL_CHAPTER, OPENING, PLATINUM, TROPHIES

#: `?preview=anniversary` (staff and moderators). `&at=2030-01-05T10:00` stands at that Eastern time instead of the end.
PREVIEW = 'anniversary'
THE_END = dt.datetime(9999, 1, 1, tzinfo=dt.timezone.utc)


class AnniversaryView(TemplateView):
    """The hub, the opening, and one page per trophy: the same page with a different thing on display.

    | Address            | Shows                                                       |
    |--------------------|-------------------------------------------------------------|
    | the hub            | the newest chapter (the opening until there is one)         |
    | `opening/`         | the opening, always                                         |
    | `1/` to `8/`       | that trophy, or a redirect to the hub while it is locked    |

    An htmx request gets the display alone (`_stage.html`); everything else gets the page around it. A locked trophy's
    redirect is the same whether the trophy is unwritten, unfinished or merely early, so it says nothing about which.
    """
    template_name = 'anniversary/hub.html'
    position = None        # None: the hub picks

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        # The page changes at an exact second, and one address answers in two shapes. No copy may outlive either.
        patch_cache_control(response, private=True, no_store=True)
        patch_vary_headers(response, ['HX-Request'])
        return response

    def get(self, request, *args, **kwargs):
        preview = previewing(request, PREVIEW)
        campaign = Campaign.load(now=self._preview_time() if preview else None, preview=preview)
        if not campaign.is_open:
            if preview:
                return self.render_to_response({'campaign': campaign, 'preview': True, **self._links()})
            raise Http404
        if not preview:      # its clock is not the real one, so nothing it finds overdue is
            campaign.report_overdue()

        if 'position' in kwargs and kwargs['position'] not in TROPHIES:
            raise Http404
        position = kwargs.get('position', self.position)
        entry = campaign.featured if position is None else campaign.released(position)
        if entry is None:
            hub = reverse('anniversary') + self._links()['suffix']
            return HttpResponseClientRedirect(hub) if request.htmx else HttpResponseRedirect(hub)
        return self.render_to_response(self.get_context_data(campaign=campaign, entry=entry, preview=preview))

    def get_template_names(self):
        return ['anniversary/_stage.html' if self.request.htmx else self.template_name]

    def _preview_time(self):
        try:
            at = parse_datetime(self.request.GET.get('at', ''))
        except ValueError:      # well formed but impossible, like the 31st of February
            at = None
        if at is None:
            return THE_END
        return at if at.tzinfo else at.replace(tzinfo=EASTERN)

    def _links(self):
        """What every link on the page carries, so a preview stays a preview as you click around it."""
        kept = self.request.GET.copy() if previewing(self.request, PREVIEW) else None
        return {'suffix': f'?{kept.urlencode()}' if kept else ''}

    def get_context_data(self, *, campaign, entry, preview, **kwargs):
        final = campaign.released(FINAL_CHAPTER)
        # The Platinum may have no picture of its own: it is the final chapter's ending.
        scene = entry if entry.environment_image or entry.position != PLATINUM else final
        social = campaign.opening.social_image
        return super().get_context_data(
            campaign=campaign if preview else None,      # it holds the unreleased rows: the preview bar's alone
            slots=campaign.slots,
            unlocked=campaign.unlocked,
            total=len(TROPHIES),
            progress=round(campaign.unlocked / len(TROPHIES) * 100),
            entry=entry,
            scene=scene,
            is_opening=entry.position == OPENING,
            platinum=campaign.released(PLATINUM) if entry.position == FINAL_CHAPTER else None,
            preview=preview,
            seo_title=entry.heading,
            seo_description=entry.trophy_description or campaign.opening.heading,
            social_url=self.request.build_absolute_uri(social.url) if social else '',
            **self._links(),
            **kwargs,
        )
