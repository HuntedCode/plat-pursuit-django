"""Staging the anniversary. Times are US Eastern here and nowhere else: the site stores UTC, and a release time typed
in the wrong zone is a trophy released five hours early.

THE TWO SHORTCUTS ON THE LIST (create every entry, fill in the release times) ONLY EVER FILL GAPS. Neither changes a value
somebody has typed, and neither can put anything in front of a visitor: new entries are blank and the campaign's switch
is off, and times are refused while it is on, because a time in the past would release a finished chapter there and then.

EVERY PRESS IS CHECKED AND CARRIED OUT WITH THE CAMPAIGN HELD (`_held`), so what was found when checking (that every grade
is there, that the campaign is off) is still true when the row is written or deleted. A second press waits its turn, for
as long as the first takes to store a picture.

A PAGE OPENED BEFORE SOMEBODY ELSE'S SAVE CANNOT UNDO IT. Every field on a form is written, the switch and the release
time included, so an old page would put old decisions back. Each page carries a fingerprint of the entry as it showed it
(`seen`), and a press is refused if the entry no longer matches.
"""
import datetime as dt
from contextlib import contextmanager
from hashlib import sha256

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import dateformat, timezone
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from guestbook.rules import frozen_answers

from .campaign import EASTERN, PREVIEW, Campaign, eastern
from .models import (CHAPTERS, DEFAULT_INTRO, DEFAULT_TITLE, FINAL_CHAPTER, OPENING, PLATINUM, POSITION_COUNT,
                     AnniversaryEntry, hold_campaign)

STALE = ('This entry has been saved since you opened this page: by somebody else, in another tab, or by a second press of '
         'Save. So this press saved nothing. Copy any new wording, then open the entry again.')
TOP_FIELDS = ('position', 'readiness', 'seen')
CLOSING_FIELDS = ('body', 'prompt', 'link_url', 'link_label')
CHAPTER_FIELDS = ('heading', *CLOSING_FIELDS)
SCENE_FIELDS = ('environment_image', 'environment_preview', 'environment_alt')
TROPHY_FIELDS = ('trophy_name', 'trophy_grade', 'trophy_description', 'trophy_image', 'trophy_preview', 'trophy_alt')


def _picture(image, width):
    if not image:
        return 'Nothing uploaded yet.'
    return format_html('<img src="{}" alt="" style="width:{}px;height:auto;border-radius:6px">', image.url, width)


def fingerprint(entry):
    """Everything saved in `entry` and when, so no two saves look alike even on the same tick of the clock. Not the finale's
    time: saving another entry can move that, and it is not on the form."""
    saved = [str(f.value_from_object(entry)) for f in entry._meta.concrete_fields if f.name != 'finale_opens_at']
    return sha256(repr(saved).encode()).hexdigest()


def _is_stale(pk, seen):
    """Has the entry changed since the page that sent `seen`? Locks it, for the campaign may have no opening to hold."""
    entry = AnniversaryEntry.objects.select_for_update().filter(pk=pk).first()
    return entry is None or fingerprint(entry) != seen


class EntryForm(forms.ModelForm):
    seen = forms.CharField(required=False, widget=forms.HiddenInput)
    change_question = forms.BooleanField(
        required=False, label='Change the question',
        help_text='The prompt is the question the guestbook asks, and signing has begun, so it is settled. Tick this to change it all '
                  'the same. Every answer to the old words is hidden for as long as they are not put back exactly.')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial['seen'] = fingerprint(self.instance)

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk and _is_stale(self.instance.pk, self.cleaned_data.get('seen')):
            raise ValidationError(STALE)
        if self.instance.pk and 'prompt' in cleaned and cleaned['prompt'] != self.instance.prompt and not cleaned.get('change_question'):
            if (answers := frozen_answers(self.instance)) is not None:
                self.add_error('prompt', f'Signing has begun, so this question is settled. Changing it hides the answers it has now: {answers}. '
                                         'Put the old words back, or tick "Change the question" below.')
        return cleaned


@admin.register(AnniversaryEntry)
class AnniversaryEntryAdmin(admin.ModelAdmin):
    form = EntryForm
    actions = None      # the only one is deleting a selection, which cannot say what each entry looked like
    list_display = ['label', 'title', 'release_at', 'status']
    list_display_links = ['label']
    readonly_fields = ['readiness', 'finale_opens_at', 'environment_preview', 'trophy_preview', 'cover_preview']
    change_list_template = 'admin/anniversary/anniversaryentry/change_list.html'

    # ── Which fields a position has ──

    def get_fieldsets(self, request, obj=None):
        """With the box for changing a settled question under the question, once it is settled."""
        sets = self._fieldsets(obj)
        if obj is None or frozen_answers(obj) is None:
            return sets
        return [(name, {**options, 'fields': [f for field in options['fields'] for f in (
            [field, 'change_question'] if field == 'prompt' else [field])]}) for name, options in sets]

    @staticmethod
    def _fieldsets(obj):
        if obj is None:
            return [(None, {'fields': ['position'], 'description': 'Pick a position and save. Its fields come next.'})]
        chapter = ('Chapter', {'fields': CHAPTER_FIELDS})
        if obj.position == OPENING:
            return [
                ('Campaign', {'fields': [*TOP_FIELDS, 'is_active', 'release_at', 'finale_opens_at', 'social_image']}),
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
                (None, {'fields': TOP_FIELDS,
                        'description': f'Opens together with Trophy {FINAL_CHAPTER}, so it has no release time. Neither opens until both are '
                                       'finished and every earlier trophy is out.'}),
                ('Trophy', {'fields': [f for f in TROPHY_FIELDS if f != 'trophy_grade']}),
                ('Closing message', {'fields': CLOSING_FIELDS,
                                     'description': 'Shown with the seventh chapter\'s picture, under the trophy\'s name.'}),
            ]
        together = ('Opens together with the Platinum. Neither opens until both are finished and every earlier trophy is out. '
                    'Its grade is Gold.')
        return [
            (None, {'fields': [*TOP_FIELDS, 'release_at'],
                    'description': together if obj.position == FINAL_CHAPTER else ''}),
            ('Trophy', {'fields': TROPHY_FIELDS}),
            chapter,
            ('Picture', {'fields': SCENE_FIELDS, 'description': 'Shown whole, edges included.'}),
        ]

    def get_readonly_fields(self, request, obj=None):
        return [*self.readonly_fields, *(['position'] if obj else [])]

    def has_add_permission(self, request):
        return super().has_add_permission(request) and AnniversaryEntry.objects.count() < POSITION_COUNT

    def has_delete_permission(self, request, obj=None):
        """Not a trophy while the campaign is on: its grade is public. To take one down, move its release time later."""
        if obj and obj.position != OPENING and AnniversaryEntry.objects.filter(position=OPENING, is_active=True).exists():
            return False
        return super().has_delete_permission(request, obj)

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
        opening = hold_campaign()
        if opening is None or opening.release_at is None:
            return self._back(request, messages.ERROR, 'Give the opening its release time first. Nothing was changed.')
        if opening.is_active:
            return self._back(request, messages.ERROR,
                              'The campaign is on, and a time in the past would release a chapter at once. Set the time on '
                              'the chapter itself, or switch the campaign off first. Nothing was changed.')
        starts = timezone.localtime(opening.release_at, EASTERN).replace(tzinfo=None, fold=0, second=0, microsecond=0)
        # The clock on the wall, not 24 hours later: a clock change must not move a release. All of them are worked out
        # before any is written, so a time that cannot be used leaves no half-filled schedule behind.
        times = []
        for entry in AnniversaryEntry.objects.filter(position__in=CHAPTERS, release_at=None):
            wall = starts + dt.timedelta(days=entry.position)
            if (at := eastern(wall)) is None:
                return self._back(request, messages.ERROR,
                                  f'{entry} would open at {dateformat.format(wall, "g:i A, F j, Y")}. The clocks change then, so that '
                                  'time happens twice or not at all. Nothing was changed. Move the opening to another time of '
                                  f'day, or give {entry} its time by hand.')
            times.append((entry, at))
        filled = []
        for entry, at in times:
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
        with self._held(request):
            return self._in_eastern(super().changeform_view, request, *args, **kwargs)

    def delete_view(self, request, object_id, extra_context=None):
        with self._held(request):
            entry = self.get_object(request, unquote(object_id))
            if entry and request.method == 'POST' and _is_stale(entry.pk, request.POST.get('seen')):
                return self._back(request, messages.ERROR,
                                  f'{entry} was saved after you opened that page, so it was not deleted. Look at it again first.')
            seen = fingerprint(entry) if entry else ''
            return super().delete_view(request, object_id, {**(extra_context or {}), 'seen': seen})

    def changelist_view(self, request, extra_context=None):
        campaign = Campaign.load(preview=True)
        if request.method == 'GET':
            for problem in campaign.problems():
                messages.warning(request, problem)
        extra_context = {**(extra_context or {}), 'campaign': campaign}
        return self._in_eastern(super().changelist_view, request, extra_context)

    @staticmethod
    @contextmanager
    def _held(request):
        with transaction.atomic():
            if request.method == 'POST':
                hold_campaign()
            yield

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
