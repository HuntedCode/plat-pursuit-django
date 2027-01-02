"""The founder's desk: only what was read can be decided, the switches keep their word, and a settled question stays as it is."""
import datetime as dt

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from anniversary.models import PLATINUM, AnniversaryEntry
from guestbook import rules, services
from guestbook.admin import REPORTS_SHOWN, SignatureAdmin
from guestbook.models import GuestbookSettings, Signature, SignatureReport
from tests.anniversary_campaign import change, release
from tests.engine.test_anniversary import _admin_url, _form_data, at
from tests.engine.test_guestbook import ALL_OUT, QUEUE, WEEK, _private, _public, _signed, owner  # noqa: F401 -- `owner` is a fixture
from tests.factories import UserFactory
from tests.guestbook_helpers import make_guestbook, member, on_the_list, question, set_switches

pytestmark = pytest.mark.django_db


def _press(client, action, sent, show='all', **extra):
    return client.post(f'{QUEUE}?show={show}', {'action': action, 'confirmed': 'yes', **sent, **extra}, follow=True).content.decode()


def _report(signature, details='', **fields):
    return SignatureReport.objects.create(signature=signature, reporter=UserFactory(), reason='spam', details=details, **fields)


# ── Only what was read ────────────────────────────────────────────────────────────────────────────────────────

def test_every_page_at_once_is_refused(owner, monkeypatch):
    make_guestbook()
    monkeypatch.setattr(SignatureAdmin, 'list_per_page', 1)
    first, second = _signed(approved=False), _signed(member('Placeholder-Two'), approved=False)
    page = owner.get(QUEUE)
    assert 'select_across' in page.content.decode() and 'Select all 2' not in page.content.decode()
    for action in ('approve', 'decline', 'take_down', 'dismiss_reports'):
        for across in ('1', 'yes'):
            assert 'Nothing was done.' in _press(owner, action, on_the_list(page, first), show='', select_across=across)
    assert set(Signature.objects.values_list('status', flat=True)) == {'pending'}


def test_one_that_was_not_on_the_page_cannot_be_slipped_in(owner, monkeypatch):
    make_guestbook()
    monkeypatch.setattr(SignatureAdmin, 'list_per_page', 1)
    read, unread = _signed(approved=False), _signed(member('Placeholder-Two'), approved=False)
    sent = on_the_list(owner.get(QUEUE), read)
    sent['_selected_action'].append(unread.pk)
    said = _press(owner, 'approve', sent)
    assert 'Approved: 1.' in said and 'Left alone: 1.' in said
    assert list(Signature.objects.order_by('pk').values_list('status', flat=True)) == ['approved', 'pending']


def test_each_one_is_ticked_by_hand(owner):
    make_guestbook()
    _signed(approved=False)
    page = owner.get(QUEUE).content.decode()
    assert '#action-toggle { display: none; }' in page and 'class="action-select"' in page


@pytest.mark.parametrize('action', ['approve', 'decline'])
def test_a_page_from_before_it_was_agreed_to_again_decides_nothing(owner, action):
    """Same words, same name, same row: but hidden and agreed to afresh since the founder read it."""
    make_guestbook()
    signature = _signed(approved=False)
    old_page = owner.get(QUEUE)
    _private(signature.profile)
    _private(signature.profile, False)
    with at(ALL_OUT):
        services.agree(signature.user, services.preview_again(signature.user, rules.find(3)))
    assert 'Left alone: 1.' in _press(owner, action, on_the_list(old_page, signature))
    assert Signature.objects.get().status == 'pending'
    assert ': 1.' in _press(owner, action, on_the_list(owner.get(QUEUE), signature))


def test_the_page_that_asks_first_passes_on_what_was_read(owner):
    make_guestbook()
    signature, moved = _signed(approved=False), _signed(member('Placeholder-Two'), text='Moved on.', approved=False)
    sent = on_the_list(owner.get(QUEUE), signature, moved)
    services.withdraw(moved.user, moved.pk)
    asked = owner.post(QUEUE, {'action': 'decline', **sent})
    assert signature.text in asked.content.decode() and 'Moved on.' not in asked.content.decode()
    assert 'Not on this page: 1.' in asked.content.decode()
    again = on_the_list(asked, signature)
    assert again == {k: v for k, v in sent.items() if k != f'reviewed-{moved.pk}'} | {'_selected_action': [signature.pk]}
    Signature.objects.filter(pk=signature.pk).update(consented_at=ALL_OUT + WEEK)
    assert 'Left alone: 1.' in _press(owner, 'decline', again)
    assert 'Left alone: 1.' in _press(owner, 'decline', {'_selected_action': [signature.pk]}), 'and nothing at all without it'


def test_the_page_that_asks_first_leaves_out_one_that_changed_and_still_waits(owner):
    make_guestbook()
    signature, changed = _signed(approved=False), _signed(member('Placeholder-Two'), text='Agreed to again.', approved=False)
    sent = on_the_list(owner.get(QUEUE), signature, changed)
    Signature.objects.filter(pk=changed.pk).update(consented_at=ALL_OUT + WEEK)
    asked = owner.post(QUEUE, {'action': 'decline', **sent}).content.decode()
    assert signature.text in asked and 'Agreed to again.' not in asked and 'Not on this page: 1.' in asked


def test_a_report_that_came_in_since_stays_open(owner):
    make_guestbook()
    signature = _signed()
    _report(signature, 'Read this one.')
    page = owner.get(QUEUE, {'show': 'reported'})
    assert 'Spam or a scam: Read this one.' in page.content.decode()
    later = _report(signature, 'Not read yet.')
    assert 'Reports dealt with: 1.' in _press(owner, 'dismiss_reports', on_the_list(page, signature))
    assert list(SignatureReport.objects.filter(handled_at=None)) == [later]
    assert set(SignatureReport.objects.values_list('details', flat=True)) == {'', 'Not read yet.'}, 'what was read is erased'
    assert 'Not read yet.' in owner.get(QUEUE, {'show': 'reported'}).content.decode()


def test_reports_the_list_has_no_room_for_wait_their_turn(owner):
    make_guestbook()
    signature = _signed()
    for n in range(REPORTS_SHOWN + 2):
        _report(signature, f'Report number {n:02}.')
    for left in (2, 0):
        page = owner.get(QUEUE, {'show': 'reported'})
        assert ('And 2 more' in page.content.decode(), 'Report number 11.' in page.content.decode()) == (bool(left), not left)
        _press(owner, 'dismiss_reports', on_the_list(page, signature))
        assert SignatureReport.objects.filter(handled_at=None).count() == left


def test_taking_down_keeps_nothing_a_reporter_wrote(owner):
    """They may have quoted the answer, and a take-down keeps no copy of it."""
    make_guestbook()
    signature = _signed(text='Erase this.')
    _report(signature, 'It says "Erase this."')
    assert 'Taken down: 1.' in _press(owner, 'take_down', on_the_list(owner.get(QUEUE, {'show': 'all'}), signature))
    report = SignatureReport.objects.get()
    assert (report.details, report.reporter, report.reason) == ('', None, 'spam') and report.handled_at


def test_a_take_down_takes_a_report_nobody_read_with_it(owner):
    """What it was about is gone, and keeping its words could keep the answer's."""
    make_guestbook()
    signature = _signed()
    page = owner.get(QUEUE, {'show': 'all'})
    _report(signature, 'Sent a moment later.')
    assert 'Taken down: 1.' in _press(owner, 'take_down', on_the_list(page, signature))
    assert SignatureReport.objects.values_list('details', 'handled_at__year').get()[0] == ''


# ── What the list says ────────────────────────────────────────────────────────────────────────────────────────

def _listed(client, show, now=ALL_OUT):
    with at(now):
        return {s.position for s in client.get(QUEUE, {'show': show}).context['cl'].queryset}


def test_public_now_is_what_anyone_can_read_now(owner):
    make_guestbook()
    who = member()
    for n in (3, 4, 5):
        _signed(who, n=n)
    _signed(who, n=6, approved=False)
    assert _listed(owner, 'public') == {3, 4, 5}
    change(4, release_at=ALL_OUT + WEEK)
    assert _listed(owner, 'public') == {n for n in (3, 4, 5) if f'by {who.display_psn_username}' in _public(n)}
    change(4, release_at=release(4))
    change(5, prompt='Another?')
    assert _listed(owner, 'public') == {3, 4}
    set_switches(showing=False)
    assert _listed(owner, 'public') == set()


def test_hidden_rows_do_not_cost_a_query_each(owner):
    make_guestbook()

    def cost():
        with at(ALL_OUT), CaptureQueriesContext(connection) as queries:
            assert owner.get(QUEUE, {'show': 'hidden'}).content.decode().count('Hidden: ') >= 1
        return len(queries)
    _private(_signed(member('Placeholder-00')).profile)
    one = cost()
    for n in range(1, 5):
        _private(_signed(member(f'Placeholder-{n:02}')).profile)
    assert cost() == one


# ── The switches and the week ─────────────────────────────────────────────────────────────────────────────────

def test_switching_off_and_on_again_never_moves_the_last_day():
    with at(release(2)):
        make_guestbook()
    for day, accepting in ((3, False), (5, True), (8, False), (9, True)):
        with at(release(day)):
            set_switches(accepting=accepting)
    assert GuestbookSettings.load().first_accepted_at == release(2)
    ends = release(7) + WEEK
    for now, is_open in ((ends - dt.timedelta(seconds=1), True), (ends, False)):
        with at(now):
            assert rules.find(3).is_open is is_open


def test_showing_alone_does_not_start_the_week():
    with at(release(2)):
        make_guestbook(accepting=False)
    assert GuestbookSettings.load().first_accepted_at is None


# ── A settled question ────────────────────────────────────────────────────────────────────────────────────────

def _save_prompt(client, n, prompt, **extra):
    url = _admin_url(AnniversaryEntry.objects.get(position=n))
    return client.post(url, _form_data(client.get(url)) | {'prompt': prompt, **extra})


def test_a_question_can_be_reworded_freely_until_signing_has_opened(owner):
    make_guestbook(accepting=False, showing=False)
    page = owner.get(_admin_url(AnniversaryEntry.objects.get(position=3))).content.decode()
    assert 'change_question' not in page
    assert _save_prompt(owner, 3, 'Reworded?').status_code == 302
    assert AnniversaryEntry.objects.get(position=3).prompt == 'Reworded?'


@pytest.mark.parametrize('n', [0, 3, 7, PLATINUM])
def test_once_signing_has_opened_changing_a_question_warns_first(owner, n):
    make_guestbook()
    signature = _signed(n=n, text='To the old words.')
    set_switches(accepting=False)
    refused = _save_prompt(owner, n, 'Reworded?')
    said = refused.content.decode()
    assert refused.status_code == 200 and 'hides the answers it has now: 1.' in said and 'name="change_question"' in said and 'Reworded?' in said
    assert AnniversaryEntry.objects.get(position=n).prompt == question(n) and 'To the old words.' in _public(n)
    assert _save_prompt(owner, n, 'Reworded?', change_question='on').status_code == 302
    assert 'To the old words.' not in _public(n)
    assert _save_prompt(owner, n, question(n), change_question='on').status_code == 302
    assert 'To the old words.' in _public(n) and Signature.objects.get().pk == signature.pk


def test_everything_else_about_an_entry_still_saves_once_signing_has_opened(owner):
    make_guestbook()
    url = _admin_url(AnniversaryEntry.objects.get(position=3))
    assert owner.post(url, _form_data(owner.get(url)) | {'body': 'Reworded body.'}).status_code == 302
    assert AnniversaryEntry.objects.get(position=3).body == 'Reworded body.'
