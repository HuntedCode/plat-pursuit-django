"""The founder's desk: the two switches, and the queue. The whole Django admin belongs to the site owner, so this does too.

NOTHING CAN BE TYPED OVER. A signature is approved, declined or taken down; its words and its PSN ID are the member's. The
admin's own log keeps who decided and when, never the words.

ONLY WHAT WAS READ CAN BE DECIDED. Each row sends back the version it showed (`reviewed`) and the newest report it showed, and `services`
does nothing to any other version and leaves later reports open. So an old page, a second press or a member who withdrew
meanwhile changes nothing and says so. Each one is ticked by hand: there is no "select all", and a request for every page at
once is refused.

DECLINING AND TAKING DOWN ERASE, so both ask first.
"""
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Exists, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.utils import dateformat
from django.utils.html import format_html, format_html_join

from anniversary.models import AnniversaryEntry

from . import preflight, rules, services
from .models import GuestbookSettings, Signature, SignatureReport

STALE = 'The switches have been saved since you opened this page, so this press saved nothing. Open it again and look first.'
NOT_READY = ('This press saved nothing. The guestbook\'s tables are not as they should be, so nothing can be switched on. Switching off alone '
             'still works. Run check_guestbook.')
#: How many of a signature's open reports the list shows. Any others take their place once these are dealt with.
REPORTS_SHOWN = 10


class SwitchesForm(forms.ModelForm):
    """An old tab must not turn back on what was switched off in a hurry."""
    seen = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['seen'] = self._saved(GuestbookSettings.objects)

    @staticmethod
    def _saved(rows):
        saved = rows.first()
        return f'{saved.updated_at.isoformat()}/{saved.recovery}' if saved else ''

    def clean(self):
        cleaned = super().clean()
        # Held until this save is done. Only here: opening the page has no transaction to hold anything in.
        GuestbookSettings.hold()
        if cleaned.get('seen', '') != self._saved(GuestbookSettings.objects):
            raise ValidationError(STALE)
        saved = GuestbookSettings.load()
        # Only for a switch that goes on. One that is on already must never be in the way of switching the other off.
        switched_on = any(cleaned.get(name) and not getattr(saved, name) for name in ('accepting', 'showing'))
        if switched_on and (problems := preflight.after()):
            raise ValidationError(f'{NOT_READY} {" ".join(problems)}')
        return cleaned


@admin.register(GuestbookSettings)
class GuestbookSettingsAdmin(admin.ModelAdmin):
    form = SwitchesForm
    fields = ['accepting', 'showing', 'closes', 'recovered_at', 'seen']
    readonly_fields = ['closes', 'recovered_at']
    list_display = ['__str__', 'accepting', 'showing', 'closes']

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not GuestbookSettings.objects.exists()

    def get_model_perms(self, request):
        """For the admin's menu, which is on every one of its pages: none of them may need this table. So no "Add" there, only on the list."""
        return {'add': False, 'change': True, 'delete': False, 'view': True} if request.user.is_superuser else {}

    def has_delete_permission(self, request, obj=None):
        return False      # it would forget the last recovery, and show what is held since

    @admin.display(description='Signing closes')
    def closes(self, switches):
        return dateformat.format(rules.CLOSES_AT, 'M j, Y, g:i A') + ' Eastern, whatever happens before.'


class Queue(admin.SimpleListFilter):
    """What needs doing, first. The list opens on what is waiting."""
    title = 'show'
    parameter_name = 'show'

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
            'public': lambda: queryset.filter(status=Signature.Status.APPROVED, is_current=True,
                                              position__in=[n for n, book in rules.every().items() if book.showing]),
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
    list_display = ['entry', 'text', 'shown_as', 'question', 'state', 'reported', 'signed_on']
    list_display_links = ['entry']
    list_filter = [Queue, 'position']
    search_fields = ['shown_as', 'text']
    ordering = ['pk']      # longest wait first
    list_per_page = 50
    actions = ['approve', 'decline', 'take_down', 'dismiss_reports']
    inlines = [ReportInline]
    fields = ['position', 'question', 'text', 'shown_as', 'state', 'attempt', 'signed_on', 'consented_at', 'consent_version', 'decided_at']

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
        """`is_current`: would it show, once approved? Answering today's question, and agreed to since the last recovery."""
        asked = AnniversaryEntry.objects.filter(position=OuterRef('position'), prompt=OuterRef('question')).exclude(prompt='')
        agreed = Signature.objects.filter(pk=OuterRef('pk')).agreed_since(GuestbookSettings.load().recovery)
        # Counted by itself: joined in, it would have the two checks above run again for every report.
        reports = SignatureReport.objects.filter(signature=OuterRef('pk'), handled_at=None).order_by().values(
            'signature').annotate(n=Count('pk')).values('n')
        return super().get_queryset(request).annotate(
            is_asked=Exists(asked), is_current=Exists(asked) & Exists(agreed), open_reports=Coalesce(Subquery(reports), 0)
        ).prefetch_related(Prefetch(
            'reports', SignatureReport.objects.filter(handled_at=None).order_by('pk')[:REPORTS_SHOWN], to_attr='reports_shown'))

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
            why = 'the member has to agree again' if signature.is_asked else 'its question is not on the entry'
            return f'{signature.get_status_display()}. Hidden: {why}'
        return signature.get_status_display()

    @admin.display(description='Reports', ordering='open_reports')
    def reported(self, signature):
        """What was said, because marking a report as dealt with erases it, and nobody should do that unread."""
        more = signature.open_reports - len(signature.reports_shown)
        return format_html('{}{}', format_html_join('', '<p>{}{}</p>', (
            (report.get_reason_display(), f': {report.details}' if report.details else '') for report in signature.reports_shown)),
            f'And {more} more, shown once these are dealt with.' if more > 0 else '')

    def action_checkbox(self, signature):
        return format_html('{}<input type="hidden" name="{}" value="{}">', super().action_checkbox(signature),
                           self._reviewed(signature), self._as_shown(signature))

    # ── Decisions ──

    @staticmethod
    def _reviewed(signature):
        return f'reviewed-{signature.pk}'

    @staticmethod
    def _as_shown(signature):
        """What the founder is looking at: the signature's version, and the newest of its reports on the page."""
        return f'{signature.version}|{max((report.pk for report in signature.reports_shown), default=0)}'

    def _ticked(self, request, queryset):
        """Each ticked signature that is still on the list, with the version and the newest report its row showed. Everything sent is
        checked again by `services`."""
        ticked = {value for value in request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME) if value.isdecimal()}
        for signature in queryset.filter(pk__in=ticked):
            version, _, last_report = request.POST.get(self._reviewed(signature), '').rpartition('|')
            yield signature, version, int(last_report) if last_report.isdecimal() else 0

    def _decide(self, request, queryset, decide, done, why_not):
        """Each on its own, so one that has moved on does not stop the rest. One that moved on far enough to leave the list
        never reaches `queryset`, so what was ticked is counted too."""
        did = 0
        for signature, version, last_report in self._ticked(request, queryset):
            if decide(signature.pk, version, last_report):
                did += 1
                self.log_change(request, signature, f'{done}.')
        if did:
            self.message_user(request, f'{done}: {did}.', messages.SUCCESS)
        if left := len(set(request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME))) - did:
            self.message_user(request, f'Left alone: {left}. They changed after you opened the page, or {why_not}', messages.WARNING)

    def _ask_first(self, request, queryset, action, title, warning):
        """The page that lists what is about to be erased, each as it was on the list, and says if any is not. None once it has been
        confirmed, or if none of them is still as it was."""
        same = [signature for signature, version, _ in self._ticked(request, queryset) if signature.version == version]
        if request.POST.get('confirmed') or not same:
            return None
        if left := len(set(request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME))) - len(same):
            self.message_user(request, f'Not on this page: {left}. They changed after you opened the list.', messages.WARNING)
        return TemplateResponse(request, 'admin/guestbook/signature/confirm.html', {
            **self.admin_site.each_context(request), 'title': title, 'warning': warning, 'action': action,
            'rows': [(signature, self._reviewed(signature), request.POST[self._reviewed(signature)]) for signature in same],
            'checkbox': admin.helpers.ACTION_CHECKBOX_NAME, 'opts': self.model._meta})

    def response_action(self, request, queryset):
        if request.POST.get('select_across', '0') != '0':
            self.message_user(request, 'Nothing was done. Decide only on signatures you have read: tick each one.', messages.ERROR)
            return HttpResponseRedirect(request.get_full_path())
        return super().response_action(request, queryset)

    @admin.action(description='Approve', permissions=['view'])
    def approve(self, request, queryset):
        self._decide(request, queryset, lambda pk, version, _: services.approve(pk, version), 'Approved',
                     'the member has to agree again, or the question is not there.')

    @admin.action(description='Decline and erase', permissions=['view'])
    def decline(self, request, queryset):
        return self._ask_first(request, queryset, 'decline', 'Decline and erase?',
                               'Only those still waiting are declined. Their words are erased and cannot be brought back. The '
                               'member can write one more if this was their first.') or self._decide(
            request, queryset, lambda pk, version, _: services.decline(pk, version), 'Declined', 'were not waiting for review.')

    @admin.action(description='Take down and erase', permissions=['view'])
    def take_down(self, request, queryset):
        return self._ask_first(request, queryset, 'take_down', 'Take down and erase?',
                               'Only approved ones are taken down. Their words and all reports about them are erased and cannot be '
                               'brought back. The member cannot sign that entry again.') or self._decide(
            request, queryset, lambda pk, version, _: services.take_down(pk, version), 'Taken down', 'were not approved.')

    @admin.action(description='Keep, and mark reports as dealt with', permissions=['view'])
    def dismiss_reports(self, request, queryset):
        self._decide(request, queryset, services.dismiss_reports, 'Reports dealt with', 'had no open reports.')
