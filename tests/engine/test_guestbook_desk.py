"""The founder's desk: only what was read can be decided, the switches keep their word, and an answered question stays as it is."""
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
from tests.engine.test_guestbook import ALL_OUT, QUEUE, WEEK, _public, _signed, owner  # noqa: F401 -- `owner` is a fixture
from tests.factories import UserFactory
from tests.guestbook_helpers import decline, make_guestbook, member, on_the_list, placeholder_deadline, question, set_switches, signature_by  # noqa: F401 -- a fixture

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
    """Same words, same name, same row: but held and agreed to afresh since the founder read it."""
    make_guestbook()
    signature = _signed(approved=False)
    old_page = owner.get(QUEUE)
    GuestbookSettings.objects.update(recovered_at=ALL_OUT)
    with at(ALL_OUT + WEEK):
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


def test_taking_down_deletes_what_was_reported(owner):
    """It may quote the answer, and a take-down keeps no copy of that."""
    make_guestbook()
    signature = _signed(text='Erase this.')
    _report(signature, 'It says "Erase this."')
    assert 'Taken down: 1.' in _press(owner, 'take_down', on_the_list(owner.get(QUEUE, {'show': 'all'}), signature))
    assert not SignatureReport.objects.exists()


def test_a_take_down_takes_a_report_nobody_read_with_it(owner):
    """What it was about is gone, and keeping its words could keep the answer's."""
    make_guestbook()
    signature = _signed()
    page = owner.get(QUEUE, {'show': 'all'})
    _report(signature, 'Sent a moment later.')
    assert 'Taken down: 1.' in _press(owner, 'take_down', on_the_list(page, signature))
    assert not SignatureReport.objects.exists()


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
    GuestbookSettings.objects.update(recovered_at=ALL_OUT)
    signature_by(member('Placeholder-00'))
    cost()      # the first look also loads what the site keeps
    one = cost()
    for n in range(1, 5):
        signature_by(member(f'Placeholder-{n:02}'))
    assert cost() == one


# ── An answered question ────────────────────────────────────────────────────────────────────────────────────────

def _save_prompt(client, n, prompt, **extra):
    url = _admin_url(AnniversaryEntry.objects.get(position=n))
    return client.post(url, _form_data(client.get(url)) | {'prompt': prompt, **extra})


def _prompt(n=3):
    return AnniversaryEntry.objects.get(position=n).prompt


def test_a_question_can_be_reworded_until_somebody_answers_it(owner):
    make_guestbook()
    assert _save_prompt(owner, 3, 'Reworded?').status_code == 302 and _prompt() == 'Reworded?'
    _signed(n=4)
    assert _save_prompt(owner, 3, 'Once more?').status_code == 302 and _prompt() == 'Once more?', 'each entry has its own'


@pytest.mark.parametrize('n', [0, 3, 7, PLATINUM])
@pytest.mark.parametrize('answer', ['waiting', 'approved', 'closed'])
def test_an_answered_question_cannot_be_changed(owner, n, answer):
    """From the first answer on, one nobody has read yet and one that is erased included. There is no way around it in the form."""
    make_guestbook()
    signature = _signed(n=n, text='To these words.', approved=answer == 'approved')
    if answer == 'closed':
        decline(signature.pk)
    set_switches(accepting=False)
    for reworded in ('Reworded?', ''):
        refused = _save_prompt(owner, n, reworded, change_question='on')
        assert refused.status_code == 200 and 'so it stays as it was: ' + question(n) in refused.content.decode()
        assert _prompt(n) == question(n)
    assert ('To these words.' in _public(n)) is (answer == 'approved')


def test_an_entry_deleted_and_entered_again_takes_only_the_question_that_was_answered(owner):
    make_guestbook()
    _signed(text='To these words.')
    change(3, prompt='')
    assert _save_prompt(owner, 3, 'Another?').status_code == 200 and _prompt() == ''
    assert _save_prompt(owner, 3, question(3)).status_code == 302 and 'To these words.' in _public()


def test_a_question_waits_when_the_guestbook_cannot_be_asked_and_everything_else_saves(owner, caplog):
    make_guestbook()
    _signed(text='Placeholder words.')
    url = _admin_url(AnniversaryEntry.objects.get(position=3))
    with connection.cursor() as cursor:
        cursor.execute('ALTER TABLE guestbook_signature RENAME TO guestbook_elsewhere')
    refused = _save_prompt(owner, 3, 'Reworded?')
    assert refused.status_code == 200 and 'cannot be changed right now' in refused.content.decode() and _prompt() == question(3)
    assert 'could not say whether a question has been answered (ProgrammingError)' in caplog.text and 'Placeholder words' not in caplog.text
    assert owner.post(url, _form_data(owner.get(url)) | {'body': 'Reworded body.'}).status_code == 302
    assert AnniversaryEntry.objects.get(position=3).body == 'Reworded body.'


def test_everything_else_about_an_entry_still_saves_once_it_has_been_answered(owner):
    make_guestbook()
    _signed()
    url = _admin_url(AnniversaryEntry.objects.get(position=3))
    assert owner.post(url, _form_data(owner.get(url)) | {'body': 'Reworded body.'}).status_code == 302
    assert AnniversaryEntry.objects.get(position=3).body == 'Reworded body.'
