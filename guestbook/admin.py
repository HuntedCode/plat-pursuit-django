"""The founder's desk: the two switches, and the queue. The whole Django admin belongs to the site owner, so this does too.

NOTHING CAN BE TYPED OVER. A signature is approved, declined or taken down; its words and its PSN ID are the member's. Each
decision goes through `services`, which checks that the row is still what the list showed, so an old page, a second press or
a member who withdrew meanwhile changes nothing and says so. The admin's own log keeps who decided and when, never the words.

DECLINING AND TAKING DOWN ERASE, so both ask first.
"""
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.template.response import TemplateResponse
from django.utils import dateformat, timezone

from anniversary.campaign import EASTERN, Campaign
from anniversary.models import AnniversaryEntry

from . import services
from .models import GuestbookSettings, Signature, SignatureReport
from .rules import closing_time

STALE = 'The switches have been saved since you opened this page, so this press saved nothing. Open it again and look first.'


class SwitchesForm(forms.ModelForm):
    """An old tab must not turn back on what was switched off in a hurry."""
    seen = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['seen'] = self._saved(GuestbookSettings.objects)

    @staticmethod
    def _saved(rows):
        saved = rows.first()
        return saved.updated_at.isoformat() if saved else ''

    def clean(self):
        cleaned = super().clean()
        # Held until this save is done. Only here: opening the page has no transaction to hold anything in.
        if cleaned.get('seen', '') != self._saved(GuestbookSettings.objects.select_for_update()):
            raise ValidationError(STALE)
        return cleaned


@admin.register(GuestbookSettings)
class GuestbookSettingsAdmin(admin.ModelAdmin):
    form = SwitchesForm
    fields = ['accepting', 'showing', 'first_accepted_at', 'closes', 'seen']
    readonly_fields = ['first_accepted_at', 'closes']
    list_display = ['__str__', 'accepting', 'showing', 'closes']

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not GuestbookSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False      # it would forget when signing first opened, and give everyone another week

    @admin.display(description='Signing closes')
    def closes(self, switches):
        at = closing_time(Campaign.load(), switches)
        if at is None:
            return 'Seven full days after the last two trophies open, or after signing first opens if that is later.'
        return dateformat.format(timezone.localtime(at, EASTERN), 'M j, Y, g:i A') + ' Eastern, unless the last two open later than planned.'


class Queue(admin.SimpleListFilter):
    """What needs doing, first. The list opens on what is waiting."""
    title = 'show'
    parameter_name = 'show'
    WAITING = 'waiting'

    def lookups(self, request, model_admin):
        return [('reported', 'Reported'), ('public', 'Public now'), ('hidden', 'Hidden'), ('closed', 'Closed'), ('all', 'Everything')]

    def choices(self, changelist):
        for value, label in [(None, 'Waiting for review'), *self.lookup_choices]:
            yield {'selected': self.value() == value, 'display': label,
                   'query_string': changelist.get_query_string({self.parameter_name: value})}

    def queryset(self, request, queryset):
        live = Q(status__in=Signature.LIVE)
        return {
            None: lambda: queryset.filter(status=Signature.Status.PENDING, is_current=True),
            'reported': lambda: queryset.filter(live, open_reports__gt=0),
            'public': lambda: queryset.filter(status=Signature.Status.APPROVED, is_current=True),
            'hidden': lambda: queryset.filter(live, is_current=False),
            'closed': lambda: queryset.exclude(live),
        }.get(self.value(), lambda: queryset)()


class ReportInline(admin.TabularInline):
    model = SignatureReport
    fields = readonly_fields = ['reason', 'details', 'created_at', 'handled_at']
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Signature)
class SignatureAdmin(admin.ModelAdmin):
    list_display = ['entry', 'text', 'shown_as', 'question', 'state', 'reported', 'created_at']
    list_display_links = ['entry']
    list_filter = [Queue, 'position']
    search_fields = ['shown_as', 'text']
    ordering = ['pk']      # longest wait first
    list_per_page = 50
    actions = ['approve', 'decline', 'take_down', 'dismiss_reports']
    inlines = [ReportInline]
    fields = ['position', 'question', 'text', 'shown_as', 'state', 'attempt', 'consented_at', 'consent_version', 'created_at',
              'decided_at']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False      # it would give the member their tries back. Taking down erases the words

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def get_queryset(self, request):
        """`is_current`: would it show, once approved? Answering today's question, under a name still agreed to."""
        asked = AnniversaryEntry.objects.filter(position=OuterRef('position'), prompt=OuterRef('question')).exclude(prompt='')
        named = Signature.objects.filter(pk=OuterRef('pk')).under_their_name()
        # Counted by itself: joined in, it would have the two checks above run again for every report.
        reports = SignatureReport.objects.filter(signature=OuterRef('pk'), handled_at=None).order_by().values(
            'signature').annotate(n=Count('pk')).values('n')
        return super().get_queryset(request).annotate(
            is_current=Exists(asked) & Exists(named),
            open_reports=Coalesce(Subquery(reports), 0))

    def changelist_view(self, request, extra_context=None):
        if request.method == 'GET':
            live = Signature.objects.live().filter(reports__handled_at=None, reports__isnull=False).distinct().count()
            if live:
                self.message_user(request, f'{live} signature{"" if live == 1 else "s"} reported and not dealt with. '
                                           'Choose "Reported" in the filter.', messages.WARNING)
        return super().changelist_view(request, extra_context)

    # ── Columns ──

    @admin.display(description='Entry', ordering='position')
    def entry(self, signature):
        return signature.get_position_display()

    @admin.display(description='State')
    def state(self, signature):
        if signature.is_live and not signature.is_current:
            why = 'the question changed' if not AnniversaryEntry.objects.filter(
                position=signature.position, prompt=signature.question).exists() else 'the member has to agree again'
            return f'{signature.get_status_display()}. Hidden: {why}'
        return signature.get_status_display()

    @admin.display(description='Reports', ordering='open_reports')
    def reported(self, signature):
        return signature.open_reports or ''

    # ── Decisions ──

    def _decide(self, request, queryset, decide, done, why_not):
        """Each on its own, so one that has moved on does not stop the rest. One that moved on far enough to leave the list
        never reaches `queryset`, so what was ticked is counted too."""
        rows, did = list(queryset), 0
        for signature in rows:
            if decide(signature.pk):
                did += 1
                self.log_change(request, signature, f'{done}.')
        if did:
            self.message_user(request, f'{done}: {did}.', messages.SUCCESS)
        if left := max(len(rows), len(set(request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME)))) - did:
            self.message_user(request, f'Left alone: {left}. {why_not}', messages.WARNING)

    def _ask_first(self, request, queryset, action, title, warning):
        """The page that lists what is about to be erased. None once it has been confirmed, or if none of
        them is on the list any more."""
        if request.POST.get('confirmed') or not queryset.exists():
            return None
        return TemplateResponse(request, 'admin/guestbook/signature/confirm.html', {
            **self.admin_site.each_context(request), 'title': title, 'warning': warning, 'action': action,
            'signatures': queryset, 'checkbox': admin.helpers.ACTION_CHECKBOX_NAME, 'opts': self.model._meta})

    @admin.action(description='Approve', permissions=['view'])
    def approve(self, request, queryset):
        self._decide(request, queryset, services.approve, 'Approved',
                     'They were not waiting any more, or something they depend on changed: the PSN ID, its privacy, or the question.')

    @admin.action(description='Decline and erase', permissions=['view'])
    def decline(self, request, queryset):
        return self._ask_first(request, queryset, 'decline', 'Decline and erase?',
                               'Only those still waiting are declined. Their words are erased and cannot be brought back. The '
                               'member can write one more if this was their first.') or self._decide(
            request, queryset, services.decline, 'Declined', 'They were not waiting any more.')

    @admin.action(description='Take down and erase', permissions=['view'])
    def take_down(self, request, queryset):
        return self._ask_first(request, queryset, 'take_down', 'Take down and erase?',
                               'Only approved ones are taken down. Their words are erased and cannot be brought back, so keep a '
                               'private copy first if you need one. The member cannot sign that entry again.') or self._decide(
            request, queryset, services.take_down, 'Taken down', 'They were not approved, or were already closed.')

    @admin.action(description='Keep, and mark reports as dealt with', permissions=['view'])
    def dismiss_reports(self, request, queryset):
        self._decide(request, queryset, services.dismiss_reports, 'Reports dealt with', 'They had no open reports.')
