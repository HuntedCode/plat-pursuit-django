"""Staging the anniversary. Times are US Eastern here and nowhere else: the site stores UTC, and a release time typed
in the wrong zone is a trophy released five hours early.

THE TWO SHORTCUTS ON THE LIST (create every entry, fill in the release times) ONLY EVER FILL GAPS. Neither changes a value
somebody has typed, and neither can put anything in front of a visitor: new entries are blank and the campaign's switch
is off, and times are refused while it is on, because a time in the past would release a finished chapter there and then.
"""
import datetime as dt

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from .campaign import EASTERN, PREVIEW, Campaign
from .models import (CHAPTERS, DEFAULT_INTRO, DEFAULT_TITLE, FINAL_CHAPTER, OPENING, PLATINUM, POSITION_COUNT,
                     AnniversaryEntry)

CLOSING_FIELDS = ('body', 'prompt', 'link_url', 'link_label')
CHAPTER_FIELDS = ('heading', *CLOSING_FIELDS)
SCENE_FIELDS = ('environment_image', 'environment_preview', 'environment_alt')
TROPHY_FIELDS = ('trophy_name', 'trophy_grade', 'trophy_description', 'trophy_image', 'trophy_preview', 'trophy_alt')


def _picture(image, width):
    if not image:
        return 'Nothing uploaded yet.'
    return format_html('<img src="{}" alt="" style="width:{}px;height:auto;border-radius:6px">', image.url, width)


@admin.register(AnniversaryEntry)
class AnniversaryEntryAdmin(admin.ModelAdmin):
    list_display = ['label', 'title', 'release_at', 'status']
    list_display_links = ['label']
    readonly_fields = ['readiness', 'environment_preview', 'trophy_preview', 'cover_preview']
    change_list_template = 'admin/anniversary/anniversaryentry/change_list.html'

    # ── Which fields a position has ──

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return [(None, {'fields': ['position'], 'description': 'Pick a position and save. Its fields come next.'})]
        chapter = ('Chapter', {'fields': CHAPTER_FIELDS})
        if obj.position == OPENING:
            return [
                ('Campaign', {'fields': ['position', 'readiness', 'is_active', 'release_at', 'social_image']}),
                ('Trophy List', {'fields': ['collection_title', 'collection_intro', 'cover_image', 'cover_preview', 'cover_alt'],
                                 'description': 'All optional, and all public from the opening.'}),
                chapter,
                ('Picture', {'fields': [*SCENE_FIELDS, ('focal_x', 'focal_y')],
                             'description': 'Shown whole. The focal point is used only when there is no cover, to choose '
                                            'which part of this picture becomes one.'}),
                ('Homepage card', {'fields': ['invitation_title', 'invitation_text', 'invitation_label',
                                              'invitation_ends_at']}),
            ]
        if obj.position == PLATINUM:
            return [
                (None, {'fields': ['position', 'readiness'],
                        'description': f'Opens together with Trophy {FINAL_CHAPTER}, so it has no release time. Neither opens until both are '
                                       'finished and every earlier trophy is out.'}),
                ('Trophy', {'fields': [f for f in TROPHY_FIELDS if f != 'trophy_grade']}),
                ('Closing message', {'fields': CLOSING_FIELDS,
                                     'description': 'Shown with the seventh chapter\'s picture, under the trophy\'s name.'}),
            ]
        together = 'Opens together with the Platinum. Neither opens until both are finished and every earlier trophy is out.'
        return [
            (None, {'fields': ['position', 'readiness', 'release_at'],
                    'description': together if obj.position == FINAL_CHAPTER else ''}),
            ('Trophy', {'fields': TROPHY_FIELDS}),
            chapter,
            ('Picture', {'fields': SCENE_FIELDS, 'description': 'Shown whole, edges included.'}),
        ]

    def get_readonly_fields(self, request, obj=None):
        return [*self.readonly_fields, *(['position'] if obj else [])]

    def has_add_permission(self, request):
        return super().has_add_permission(request) and AnniversaryEntry.objects.count() < POSITION_COUNT

    # ── The list's shortcuts ──

    def get_urls(self):
        def page(route, view, name):
            return path(route, self.admin_site.admin_view(view), name=f'anniversary_{name}')
        return [page('create-all/', require_POST(self.create_all), 'create_all'),
                page('fill-times/', require_POST(self.fill_times), 'fill_times'),
                page('proof/', self.proof_sheet, 'proof'),
                *super().get_urls()]

    def _back(self, request, level, message):
        self.message_user(request, message, level)
        return HttpResponseRedirect(reverse('admin:anniversary_anniversaryentry_changelist'))

    def create_all(self, request):
        """A blank row for every position that has none."""
        if not super().has_add_permission(request):
            raise PermissionDenied
        made = []
        for position, _ in AnniversaryEntry.POSITIONS:
            entry, created = AnniversaryEntry.objects.get_or_create(position=position)
            if created:
                made.append(str(entry))
                self.log_addition(request, entry, 'Created blank.')
        if not made:
            return self._back(request, messages.INFO, 'Every entry already exists. Nothing was changed.')
        return self._back(request, messages.SUCCESS,
                          f'Created blank: {", ".join(made)}. Entries that already existed were not touched.')

    def fill_times(self, request):
        """One chapter a day after the opening, at the opening's time of day, wherever a chapter has no time yet."""
        if not self.has_change_permission(request):
            raise PermissionDenied
        with transaction.atomic():
            return self._fill_times(request)

    def _fill_times(self, request):
        # Locked, so nobody can switch the campaign on between the check below and the last time written.
        opening = AnniversaryEntry.objects.select_for_update().filter(position=OPENING).first()
        if opening is None or opening.release_at is None:
            return self._back(request, messages.ERROR, 'Give the opening its release time first. Nothing was changed.')
        if opening.is_active:
            return self._back(request, messages.ERROR,
                              'The campaign is on, and a time in the past would release a chapter at once. Set the time on '
                              'the chapter itself, or switch the campaign off first. Nothing was changed.')
        starts = timezone.localtime(opening.release_at, EASTERN)
        filled = []
        for entry in AnniversaryEntry.objects.filter(position__in=CHAPTERS, release_at=None):
            # The clock on the wall, not 24 hours later: a clock change must not move a release.
            at = dt.datetime.combine(starts.date() + dt.timedelta(days=entry.position), starts.time(), EASTERN)
            # Still empty at the moment of writing, or a time typed in another tab would be lost.
            if AnniversaryEntry.objects.filter(pk=entry.pk, release_at=None).update(release_at=at, updated_at=timezone.now()):
                filled.append(f'{entry} on {at:%B} {at.day}')
                self.log_change(request, entry, 'Release time filled in from the opening.')
        if not filled:
            return self._back(request, messages.INFO, 'No chapter was waiting for a time. Nothing was changed.')
        return self._back(request, messages.SUCCESS,
                          f'Filled in: {", ".join(filled)}. Times that were already set were not touched.')

    def proof_sheet(self, request):
        """Every word and picture on one page, for reading through before the campaign is switched on."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        campaign = Campaign.load(preview=True)
        return self._in_eastern(
            TemplateResponse, request, 'admin/anniversary/anniversaryentry/proof.html',
            {**self.admin_site.each_context(request), 'title': 'Anniversary proof sheet', 'campaign': campaign,
             'entries': [entry for _, entry in sorted(campaign.entries.items())],
             'default_title': DEFAULT_TITLE, 'default_intro': DEFAULT_INTRO})

    # ── Eastern time, and the readiness report ──

    def changeform_view(self, request, *args, **kwargs):
        return self._in_eastern(super().changeform_view, request, *args, **kwargs)

    def changelist_view(self, request, extra_context=None):
        campaign = Campaign.load(preview=True)
        if request.method == 'GET':
            for problem in campaign.problems():
                messages.warning(request, problem)
        extra_context = {**(extra_context or {}), 'campaign': campaign}
        return self._in_eastern(super().changelist_view, request, extra_context)

    @staticmethod
    def _in_eastern(view, *args, **kwargs):
        """Run an admin view with Eastern as the current timezone, rendering included: an admin response renders
        lazily, after this returns, so it has to be rendered here for the times on it to be Eastern."""
        with timezone.override(EASTERN):
            response = view(*args, **kwargs)
            if hasattr(response, 'render'):
                response.render()
            return response

    # ── Columns and previews ──

    @admin.display(description='Position', ordering='position')
    def label(self, obj):
        return str(obj)

    @admin.display(description='Title')
    def title(self, obj):
        return obj.trophy_name or obj.title or '(blank)'

    @admin.display(description='Status')
    def readiness(self, obj):
        missing = obj.missing()
        return f'Needs {", ".join(missing)}' if missing else 'Ready'

    @admin.display(description='Status')
    def status(self, obj):
        """The list's version: the opening's row also says whether the campaign is on."""
        if obj.position != OPENING:
            return self.readiness(obj)
        return f'{self.readiness(obj)}. Campaign is {"on" if obj.is_active else "off"}'

    @admin.display(description='Current picture')
    def environment_preview(self, obj):
        return _picture(obj.environment_small, 400)

    @admin.display(description='Current artwork')
    def trophy_preview(self, obj):
        return _picture(obj.trophy_small, 96)

    @admin.display(description='Current cover')
    def cover_preview(self, obj):
        return _picture(obj.cover_small, 150)

    def view_on_site(self, obj):
        return f'{obj.get_absolute_url()}?preview={PREVIEW}'
