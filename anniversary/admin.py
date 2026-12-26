"""Staging the anniversary. Times are US Eastern here and nowhere else: the site stores UTC, and a release time typed
in the wrong zone is a trophy released five hours early.
"""
from django.contrib import admin, messages
from django.utils import timezone
from django.utils.html import format_html

from .campaign import EASTERN, Campaign
from .models import OPENING, PLATINUM, POSITION_COUNT, AnniversaryEntry
from .views import PREVIEW

CHAPTER_FIELDS = ('heading', 'body', 'prompt', 'link_url', 'link_label')
SCENE_FIELDS = ('environment_image', 'environment_preview', 'environment_alt', ('focal_x', 'focal_y'))
TROPHY_FIELDS = ('trophy_name', 'trophy_grade', 'trophy_description', 'trophy_image', 'trophy_preview', 'trophy_alt')


def _picture(image, width):
    if not image:
        return 'Nothing uploaded yet.'
    return format_html('<img src="{}" alt="" style="width:{}px;height:auto;border-radius:6px">', image.url, width)


@admin.register(AnniversaryEntry)
class AnniversaryEntryAdmin(admin.ModelAdmin):
    list_display = ['label', 'title', 'release_at', 'status']
    list_display_links = ['label']
    readonly_fields = ['readiness', 'environment_preview', 'trophy_preview']

    # ── Which fields a position has ──

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return [(None, {'fields': ['position'], 'description': 'Pick a position and save. Its fields come next.'})]
        chapter = ('Chapter', {'fields': CHAPTER_FIELDS})
        if obj.position == OPENING:
            return [
                ('Campaign', {'fields': ['position', 'readiness', 'is_active', 'release_at', 'social_image']}),
                chapter,
                ('Picture', {'fields': SCENE_FIELDS}),
                ('Homepage card', {'fields': ['invitation_title', 'invitation_text', 'invitation_label',
                                              'invitation_ends_at']}),
            ]
        if obj.position == PLATINUM:
            return [
                (None, {'fields': ['position', 'readiness'],
                        'description': 'Unlocks with the seventh trophy, once all seven are out. No release time.'}),
                ('Trophy', {'fields': [f for f in TROPHY_FIELDS if f != 'trophy_grade']}),
                chapter,
                ('Picture', {'fields': SCENE_FIELDS,
                             'description': 'Optional. Without one, the seventh chapter\'s picture is shown.'}),
            ]
        return [
            (None, {'fields': ['position', 'readiness', 'release_at']}),
            ('Trophy', {'fields': TROPHY_FIELDS}),
            chapter,
            ('Picture', {'fields': SCENE_FIELDS}),
        ]

    def get_readonly_fields(self, request, obj=None):
        return [*self.readonly_fields, *(['position'] if obj else [])]

    def has_add_permission(self, request):
        return super().has_add_permission(request) and AnniversaryEntry.objects.count() < POSITION_COUNT

    # ── Eastern time, and the readiness report ──

    def changeform_view(self, request, *args, **kwargs):
        return self._in_eastern(super().changeform_view, request, *args, **kwargs)

    def changelist_view(self, request, extra_context=None):
        if request.method == 'GET':
            for problem in Campaign.load(preview=True).problems():
                messages.warning(request, problem)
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
        return obj.trophy_name or obj.heading or '(blank)'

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

    def view_on_site(self, obj):
        return f'{obj.get_absolute_url()}?preview={PREVIEW}'
