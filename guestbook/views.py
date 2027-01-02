"""The guestbook's pages. Each works by itself as a full page; the Journey loads `GuestbookView` into the chapter with htmx.

What is allowed is `rules.py`'s answer, and what happens is `services.py`'s. Nothing here decides either.
"""
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.decorators import method_decorator
from django.views import View
from django_ratelimit.decorators import ratelimit

from anniversary.campaign import Campaign
from anniversary.models import AnniversaryEntry
from core.error_views import not_found
from trophies.models import Profile

from . import rules, services
from .models import TEXT_MAX, GuestbookSettings, Signature, SignatureReport

PAGE_SIZE = 12
DETAILS_MAX = SignatureReport._meta.get_field('details').max_length


class _Page(View):
    """Never stored by a browser or the edge: a copy would outlive a withdrawal. The "not here" answer and the way
    to signing in included. Nor listed by a search engine, which the header says for the parts htmx loads too: they have no head to say it in."""

    def turned_away(self, request):
        """The answer to give instead of this page, if any."""

    def dispatch(self, request, *args, **kwargs):
        try:
            response = self.turned_away(request) or super().dispatch(request, *args, **kwargs)
        except Http404 as missing:
            response = not_found(request, missing)
        patch_cache_control(response, private=True, no_store=True)
        response['X-Robots-Tag'] = 'noindex'
        patch_vary_headers(response, ['HX-Request'])
        return response


@method_decorator(ratelimit(group='guestbook', key='user_or_ip', rate='20/m', method='POST', block=True), name='post')
class GuestbookView(_Page):
    """One entry's guestbook: the approved signatures, and the member's own.

    | Press              | `step`    | Answer                                                     |
    |--------------------|-----------|------------------------------------------------------------|
    | Preview            | `preview` | The signature exactly as it would show                      |
    | Change it          | `edit`    | The form, with the words back in it                         |
    | Show it again      | `again`   | A held signature, to agree to once more                     |
    | Sign               | `agree`   | Stored, waiting for review                                  |
    """

    def get(self, request, position):
        book = self._find(position)
        before = request.GET.get('before', '')
        older_than = int(before) if before.isascii() and before.isdigit() and len(before) < 19 else None
        if older_than and request.htmx:
            return render(request, 'guestbook/_rows.html', {'book': book, 'older_than': older_than, **self._rows(book, older_than)})
        return self._show(book, older_than=older_than)

    def post(self, request, position):
        book = self._find(position)
        if not request.user.is_authenticated:
            return self._show(book)
        step, seen = request.POST.get('step'), None
        try:
            if step == 'preview':
                return self._show(book, preview=services.preview(request.user, book, request.POST.get('text')))
            if step == 'again':
                return self._show(book, preview=services.preview_again(request.user, book))
            seen = services.reopen(request.user, position, request.POST.get('token'))
            if step == 'edit':
                services.put_back(request.user, position)
                return self._show(book, typed=seen.text if seen else '', editing=True)
            if step == 'agree':
                return self._agree(book, seen)
        except services.TextRefused as refused:
            return self._show(book, typed=seen.text if seen else request.POST.get('text', ''), error=str(refused), editing=True)
        except services.Refused as refused:
            return self._show(book, notice=str(refused))
        raise Http404

    def _agree(self, book, seen):
        user = self.request.user
        if seen is None:
            return self._show(book, notice='That preview has expired. Please preview it again.')
        if self.request.POST.get('agreed') != 'yes':
            return self._show(book, preview=seen, error='Tick the box first, if you are happy for this to be shown.')
        try:
            services.agree(user, seen)
        except services.LookAgain:
            book = self._find(book.position)      # the question may be what changed
            fresh = services.preview_again(user, book) if seen.again else services.preview(user, book, seen.text)
            return self._show(book, preview=fresh, error='Something changed since your preview. Please check it again.')
        if self.request.htmx:
            return self._show(book, done=True)
        return redirect(book.address)      # so that a reload does not send it twice

    def _find(self, position):
        book = rules.find(position)
        if book is None:
            raise Http404
        return book

    @staticmethod
    def _rows(book, older_than=None):
        found = book.signatures
        if older_than:
            found = found.filter(pk__lt=older_than)
        found = list(found.only('pk', 'text', 'shown_as', 'signed_on')[:PAGE_SIZE + 1])
        return {'rows': found[:PAGE_SIZE], 'more': len(found) > PAGE_SIZE}

    def _show(self, book, older_than=None, **extra):
        user = self.request.user
        context = {'book': book, 'limit': TEXT_MAX, 'older_than': older_than, **self._rows(book, older_than), **extra}
        if user.is_authenticated:
            profile = Profile.objects.filter(user=user).first()
            context |= {'standing': services.standing(user, book), 'why_not': services.why_not(profile)}
        template = 'guestbook/_guestbook.html' if self.request.htmx else 'guestbook/page.html'
        return render(self.request, template, context)


class _Mine(_Page):
    """Asks for the website account and nothing else. Outside the Journey, so that withdrawing still works when signing has closed, when both switches are off, and when the
    whole campaign is."""

    def turned_away(self, request):
        if _never_used():
            raise Http404
        return None if request.user.is_authenticated else redirect_to_login(request.get_full_path())


class MySignaturesView(_Mine):
    """A member's own signatures, and the way to withdraw each."""

    def get(self, request):
        questions = dict(AnniversaryEntry.objects.values_list('position', 'prompt'))
        books = rules.every()
        recovery = GuestbookSettings.load().recovery

        def row(signature):
            hidden = services.why_hidden(signature, questions.get(signature.position), recovery) if signature.is_live else ''
            book = books.get(signature.position) if hidden == 'held' else None
            return {'signature': signature, 'hidden': hidden, 'address': book.address if book else ''}
        return render(request, 'guestbook/mine.html', {'rows': [row(signature) for signature in _newest_of_each(request.user)]})


class WithdrawView(_Mine):
    def _signature(self, pk):
        signature = Signature.objects.live().filter(pk=pk, user=self.request.user).first()
        if signature is None:
            raise Http404
        return signature

    def get(self, request, pk):
        signature = self._signature(pk)
        return render(request, 'guestbook/withdraw.html', {
            'signature': signature, 'seen': services.to_withdraw(signature), 'has_closed': rules.has_closed(), 'last_day': rules.last_day()})

    def post(self, request, pk):
        try:
            done = services.withdraw(request.user, pk, request.POST.get('seen', ''))
        except services.LookAgain:
            messages.warning(request, 'This page was out of date, so nothing was withdrawn. This is what is there now.')
            return redirect('guestbook_withdraw', pk)
        if done:
            messages.success(request, 'Withdrawn. Your answer has been erased.')
        else:
            messages.info(request, 'There is nothing there to withdraw any more. Your signatures are as shown here.')
        return redirect('guestbook_mine')


class ReportView(_Page):
    """Anybody can read this page; sending a report needs an account. Works for as long as the signature is public, signing
    closed or not."""

    def _find(self, pk):
        if (found := services.find_public(pk)) is None:
            raise Http404
        return found

    def _page(self, request, book, signature, **extra):
        return render(request, 'guestbook/report.html', {
            'book': book, 'signature': signature, 'reasons': SignatureReport.Reason.choices, 'limit': DETAILS_MAX,
            'seen': services.to_report(signature), **extra})

    def get(self, request, pk):
        return self._page(request, *self._find(pk))

    @method_decorator(ratelimit(group='guestbook_report', key='user_or_ip', rate='10/h', method='POST', block=True))
    def post(self, request, pk):
        book, signature = self._find(pk)
        if not request.user.is_authenticated:
            return self._page(request, book, signature)
        reason, details = request.POST.get('reason'), request.POST.get('details', '').replace('\x00', '').strip()
        seen = request.POST.get('seen', '')      # goes back as it came: a slip in the form must not make an old page a current one
        if reason not in SignatureReport.Reason.values:
            return self._page(request, book, signature, seen=seen, error='Choose a reason.', details=details)
        if len(details) > DETAILS_MAX:
            return self._page(request, book, signature, seen=seen, details=details, chosen=reason,
                              error=f'That is {len(details)} characters. The most is {DETAILS_MAX}.')
        try:
            is_new = services.report(request.user, pk, seen, reason, details)
        except services.Refused as refused:
            return self._page(request, book, signature, error=str(refused))
        except services.LookAgain:
            return self._page(request, *self._find(pk), details=details, chosen=reason,
                              error='This page was out of date, so nothing was sent. Check that this is the one you mean, then send it.')
        return self._page(request, book, signature, sent='Thank you. We will look at it.' if is_new
                          else 'You have already reported this one. If there is more to say, write to support@platpursuit.com.')


def _never_used():
    """No signature was ever made and the campaign is not public: there is nothing here, and no page may hint otherwise."""
    return not Signature.objects.exists() and not Campaign.load().is_open


def _newest_of_each(user):
    return list(Signature.objects.filter(user=user).order_by('position', '-attempt').distinct('position'))
