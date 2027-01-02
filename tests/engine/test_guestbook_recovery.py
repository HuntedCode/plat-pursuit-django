"""After the database was restored from a backup. What it brought back is shown to nobody until its writer agrees again and the founder approves
it again, whatever its dates say. And a press made on a page from before never lands on something else that now has the same number.

Everything goes through the pages, the way members and the founder do it."""
import datetime as dt
import re

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client

from anniversary.models import AnniversaryEntry
from guestbook import rules, services
from guestbook.models import GuestbookSettings, OpenPreview, Signature, SignatureReport
from tests.anniversary_campaign import EASTERN, change
from tests.engine.test_anniversary import at, chapter
from tests.engine.test_guestbook import ALL_OUT, MINE, WEEK, _client, _public, _report_url, _signed, _withdraw_url, owner  # noqa: F401 -- a fixture
from tests.factories import UserFactory
from tests.guestbook_helpers import (CLOSES, address, approve, make_guestbook, member, on_the_list, placeholder_deadline, press, question,  # noqa: F401 -- a fixture
                                     set_switches, take_down)

pytestmark = pytest.mark.django_db

QUEUE = '/admin/guestbook/signature/'
RECOVERED = ALL_OUT + WEEK
LATER = RECOVERED + WEEK
SECOND = dt.timedelta(seconds=1)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


def _recover(now=RECOVERED, switch_on=True, **options):
    with at(now):
        call_command('recover_guestbook', **options)
        if switch_on:
            set_switches()


def _sign_in(owner):  # noqa: F811
    """The founder again, at the time it is. A recovery signs everybody out, and signed out every page of the desk is an empty redirect."""
    owner.force_login(UserFactory(is_staff=True, is_superuser=True))
    assert owner.get(QUEUE).status_code == 200


def _dated(signature, when):
    Signature.objects.filter(pk=signature.pk).update(consented_at=when)
    signature.refresh_from_db()
    return signature


def _form(page):
    """What the form on this page sends when its button is pressed."""
    html = page.content.decode()
    html = html[html.index('<form class="gbk'):]
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', html[:html.index('</form>')]))


def _nowhere(signature, words, owner, now):  # noqa: F811
    """Not on the entry, not on the page that reports it, not as "public now", and not one press of Approve away."""
    with at(now):
        _sign_in(owner)
        pages = [Client().get(url).content.decode() for url in (address(signature.position), chapter(signature.position),
                                                               f'{address(signature.position)}?before={signature.pk + 1}')]
        pages.append(Client().get(f'{address(signature.position)}?before={signature.pk + 1}', headers={'hx-request': 'true'}).content.decode())
        pages.append(owner.get(f'{QUEUE}?show=public').content.decode())
        assert not [page for page in pages if words in page]
        assert Client().get(_report_url(signature)).status_code == 404 and services.find_public(signature.pk) is None
        assert approve(signature.pk) is False
        hidden = owner.get(f'{QUEUE}?show=hidden').content.decode()
        assert words in hidden and 'the member has to agree again' in hidden
        writer = _client(signature.user.profile)
        assert 'please agree to this one again' in writer.get(address(signature.position)).content.decode()
        assert 'It stays hidden until you agree to it again.' in writer.get(MINE).content.decode()
    return True


# ── CR-334-11. What a backup brought back ─────────────────────────────────────────────────────────────────────

DATES = {'long before': -WEEK, 'just before': -dt.timedelta(microseconds=1), 'the same instant': WEEK * 0, 'just after': dt.timedelta(microseconds=1),
         'a year ahead': WEEK * 52}


@pytest.mark.parametrize('approved', [True, False], ids=['approved', 'waiting'])
@pytest.mark.parametrize('dated', DATES)
def test_whatever_its_date_says_it_is_hidden_everywhere(owner, dated, approved):  # noqa: F811
    """A server's clock can be wrong, and a date is not what decides."""
    make_guestbook()
    signature = _dated(_signed(text='From the backup.', approved=approved), RECOVERED + DATES[dated])
    _recover()
    for now in (RECOVERED, RECOVERED + dt.timedelta(hours=1), LATER):
        assert _nowhere(signature, 'From the backup.', owner, now)


def test_no_change_of_the_switches_brings_it_back(owner):  # noqa: F811
    """One made with a copy of the switches from before the recovery included."""
    make_guestbook()
    signature = _dated(_signed(text='From the backup.'), RECOVERED + WEEK * 52)
    old_copy = GuestbookSettings.load()
    _recover()
    for turn in range(2):
        old_copy.accepting = old_copy.showing = bool(turn)
        old_copy.recovered_at = None
        old_copy.save()
        set_switches(accepting=not turn, showing=True)
        assert _nowhere(signature, 'From the backup.', owner, LATER)


def test_it_takes_a_new_agreement_and_a_new_approval(owner):  # noqa: F811
    make_guestbook()
    signature = _dated(_signed(text='From the backup.'), LATER + WEEK * 52)
    with at(LATER):
        before = on_the_list(owner.get(f'{QUEUE}?show=all'), signature)
    _recover()
    writer = _client(signature.user.profile)
    with at(LATER):
        _sign_in(owner)
        seen = press(writer, 3, 'again').context['preview']
        press(writer, 3, 'agree', token=seen.token, agreed='yes')
        again = Signature.objects.get()
        assert (again.pk, again.status, again.decided_at) == (signature.pk, 'pending', None)
        for show in ('', '?show=all'):
            owner.post(f'{QUEUE}{show}', {'action': 'approve', **before})
        assert Signature.objects.get().status == 'pending', 'the list from before the recovery decides nothing'
        assert 'From the backup.' not in _public(now=LATER)
        owner.post(QUEUE, {'action': 'approve', **on_the_list(owner.get(QUEUE), signature)})
        assert 'From the backup.' in _public(now=LATER)


@pytest.mark.parametrize('action', ['approve', 'decline', 'take_down'])
def test_a_list_from_before_decides_nothing_even_if_every_clock_stood_still(owner, action):  # noqa: F811
    """Same row, same outcome, same instant: only the recovery tells the two apart."""
    make_guestbook()
    signature = _signed(text='From the backup.', approved=action == 'take_down')
    with at(ALL_OUT):
        before = on_the_list(owner.get(f'{QUEUE}?show=all'), signature)
    _recover(now=ALL_OUT)
    writer = _client(signature.user.profile)
    with at(ALL_OUT):
        _sign_in(owner)
        seen = press(writer, 3, 'again').context['preview']
        press(writer, 3, 'agree', token=seen.token, agreed='yes')
        if action == 'take_down':
            assert approve(signature.pk)
        was = Signature.objects.values().get()
        owner.post(f'{QUEUE}?show=all', {'action': action, 'confirmed': 'yes', **before})
    assert Signature.objects.values().get() == was


def test_every_recovery_starts_over_even_in_the_same_instant(owner):  # noqa: F811
    make_guestbook()
    signature = _signed(text='From the backup.')
    for _ in range(3):
        _recover(now=ALL_OUT)
        writer = _client(signature.user.profile)
        assert _nowhere(signature, 'From the backup.', owner, ALL_OUT)
        with at(ALL_OUT):
            left_open = press(writer, 3, 'again').context['preview']
            kept = OpenPreview.objects.values().get()
        _recover(now=ALL_OUT)
        writer = _client(signature.user.profile)
        OpenPreview.objects.create(**kept)      # as if the next backup held it
        with at(ALL_OUT):
            assert 'Something changed since your preview' in press(writer, 3, 'agree', token=left_open.token, agreed='yes').content.decode()
            assert _nowhere(signature, 'From the backup.', owner, ALL_OUT)
            seen = press(writer, 3, 'again').context['preview']
            press(writer, 3, 'agree', token=seen.token, agreed='yes')
            assert approve(signature.pk) and 'From the backup.' in _public(now=ALL_OUT)


def test_a_restricted_member_cannot_bring_theirs_back(owner):  # noqa: F811
    """Asked at the last press again, not only when it was shown."""
    from users.services.restriction_service import apply_restriction
    make_guestbook()
    signature = _signed(text='From the backup.')
    _recover()
    writer = _client(signature.user.profile)
    with at(LATER):
        seen = press(writer, 3, 'again').context['preview']
        apply_restriction(signature.user, 'all_ugc', UserFactory(is_staff=True), 'Placeholder reason')
        assert 'currently restricted' in press(writer, 3, 'agree', token=seen.token, agreed='yes').content.decode()
    assert _nowhere(signature, 'From the backup.', owner, LATER)


# ── CR-334-12. Withdrawing what was on the page, and nothing else ─────────────────────────────────────────────

def _came_back_as(signature, text, prompt=None, who=None, attempt=1):
    """A restored database gives the same numbers out again: here `signature`'s is given to another one."""
    Signature.objects.filter(pk=signature.pk).delete()
    _recover()
    if prompt:
        change(signature.position, prompt=prompt)
    who = who or signature.user.profile
    with at(RECOVERED):
        made = services.agree(who.user, services.preview(who.user, rules.find(signature.position), text))
    Signature.objects.filter(pk=made.pk).update(id=signature.pk, attempt=attempt)
    return Signature.objects.get(pk=signature.pk)


@pytest.mark.parametrize('prompt', [None, 'Another placeholder question?'], ids=['the same question', 'another question'])
def test_an_old_confirmation_does_not_withdraw_a_new_signature_with_the_same_number(prompt):
    make_guestbook()
    old = _signed(text='Signed after the backup was made.')
    client = _client(old.user.profile)
    with at(ALL_OUT):
        form = _form(client.get(_withdraw_url(old)))
    new = _came_back_as(old, 'Signed after the recovery.', prompt)
    client = _client(old.user.profile)
    with at(LATER):
        page = client.post(_withdraw_url(old), form, follow=True)
        assert Signature.objects.get().status == 'pending', 'still there'
        assert 'nothing was withdrawn' in page.content.decode() and 'Signed after the recovery.' in page.content.decode(), 'and shown, to decide again'
        client.post(_withdraw_url(new), _form(page))
    assert Signature.objects.get().status == 'withdrawn'


def test_a_confirmation_from_before_the_recovery_is_void_for_the_same_signature_too():
    make_guestbook()
    signature = _signed(text='From the backup.')
    client = _client(signature.user.profile)
    with at(ALL_OUT):
        form = _form(client.get(_withdraw_url(signature)))
    _recover()
    client = _client(signature.user.profile)
    with at(LATER):
        page = client.post(_withdraw_url(signature), form, follow=True)
        assert Signature.objects.get().is_live and 'nothing was withdrawn' in page.content.decode()
        client.post(_withdraw_url(signature), _form(page))
    assert Signature.objects.get().status == 'withdrawn', 'held ones can be withdrawn without agreeing again first'


def test_a_number_that_is_now_somebody_elses_is_not_theirs_to_withdraw():
    make_guestbook()
    old = _signed(text='Signed after the backup was made.')
    client, other = _client(old.user.profile), member('Placeholder-Two')
    with at(ALL_OUT):
        form = _form(client.get(_withdraw_url(old)))
    _came_back_as(old, 'By somebody else.', who=other)
    client = _client(old.user.profile)
    with at(LATER):
        page = client.post(_withdraw_url(old), form, follow=True).content.decode()
    assert Signature.objects.get().is_live and 'By somebody else.' not in page and 'Withdrawn.' not in page


@pytest.mark.parametrize('sent', [
    lambda form, other: {}, lambda form, other: {name: 'x' for name in form}, lambda form, other: other,
    lambda form, other: {name: value[::-1] for name, value in form.items()}], ids=['nothing', 'nonsense', "another of mine", 'altered'])
def test_only_the_confirmation_of_this_very_signature_will_do(sent):
    make_guestbook()
    signature = _signed(text='Keep this one.')
    other = _signed(signature.user.profile, n=4, text='Another entry.')
    client = _client(signature.user.profile)
    with at(ALL_OUT):
        forms = [{k: v for k, v in _form(client.get(_withdraw_url(s))).items() if k != 'csrfmiddlewaretoken'} for s in (signature, other)]
        page = client.post(_withdraw_url(signature), sent(*forms), follow=True)
    assert Signature.objects.get(pk=signature.pk).is_live and 'nothing was withdrawn' in page.content.decode()


def test_an_approval_meanwhile_does_not_stop_a_withdrawal():
    """It is the same signature, and withdrawing is always allowed."""
    make_guestbook()
    signature = _signed(approved=False)
    client = _client(signature.user.profile)
    with at(ALL_OUT):
        form = _form(client.get(_withdraw_url(signature)))
        assert approve(signature.pk)
        assert 'Withdrawn.' in client.post(_withdraw_url(signature), form, follow=True).content.decode()
        again = client.post(_withdraw_url(signature), form, follow=True).content.decode()
    assert Signature.objects.get().status == 'withdrawn'
    assert 'Your signatures are as shown here' in again and 'Withdrawn by the member' in again


def test_a_page_that_promised_another_try_asks_again_once_signing_has_closed():
    make_guestbook()
    signature = _signed()
    client = _client(signature.user.profile)
    with at(CLOSES - SECOND):
        page = client.get(_withdraw_url(signature))
        assert 'You can sign this one once more' in page.content.decode()
    with at(CLOSES):
        page = client.post(_withdraw_url(signature), _form(page), follow=True)
        assert 'you cannot sign this one again' in page.content.decode() and Signature.objects.get().is_live
        client.post(_withdraw_url(signature), _form(page))
    assert Signature.objects.get().status == 'withdrawn'


def test_a_browser_that_kept_everything_from_before_cannot_withdraw_or_report_with_it():
    """Its cookies, its security token and its open pages, with the site checking security tokens as it really does. A recovery signs everybody
    out, so the press leads to signing in, and from there to what is there now."""
    make_guestbook()
    signature = _signed(text='From the backup.')
    browser = Client(enforce_csrf_checks=True)
    with at(ALL_OUT):
        browser.force_login(signature.user)
        form = _form(browser.get(_withdraw_url(signature)))
        assert form['csrfmiddlewaretoken'] and browser.post(_withdraw_url(signature), {}).status_code == 403, 'the check is on'
    cookies = {name: morsel.value for name, morsel in browser.cookies.items()}
    _recover()
    with at(LATER):
        answer = browser.post(_withdraw_url(signature), form)
        assert answer.status_code == 302 and 'login' in answer.url and Signature.objects.get().is_live
        browser.force_login(signature.user)
        assert browser.post(_withdraw_url(signature), form).status_code in (302, 403) and Signature.objects.get().is_live
        for name in ('csrftoken', 'csrf_token'):      # signing in gave it a new one: put the old one back
            if name in cookies:
                browser.cookies[name] = cookies[name]
        page = browser.post(_withdraw_url(signature), form, follow=True)
        assert page.status_code == 200 and 'nothing was withdrawn' in page.content.decode() and Signature.objects.get().is_live
        assert browser.post(_withdraw_url(signature), _form(page)).status_code == 302
    assert Signature.objects.get().status == 'withdrawn'


def test_a_report_about_one_signature_is_not_filed_against_another_with_its_number():
    make_guestbook()
    old, reader = _signed(text='Signed after the backup was made.'), member('Placeholder-Two')
    client = _client(reader)
    with at(ALL_OUT):
        form = _form(client.get(_report_url(old)))
    new = _came_back_as(old, 'Signed after the recovery.')
    assert approve(new.pk)
    client = _client(reader)
    with at(LATER):
        for slip, words in (({'reason': ''}, 'About the old one.'), ({'reason': 'abuse'}, 'x' * 301)):      # asked for a correction first
            form = {**_form(client.post(_report_url(old), {**form, **slip, 'details': words})), 'reason': 'abuse'}
        page = client.post(_report_url(old), {**form, 'details': 'About the old one.'})
        assert not SignatureReport.objects.exists() and 'About the old one.' in page.content.decode(), 'the words are kept in the box'
        assert 'Signed after the recovery.' in page.content.decode() and 'This page was out of date' in page.content.decode()
        assert 'We will look at it' in client.post(_report_url(old), {**_form(page), 'reason': 'abuse'}).content.decode()
    assert SignatureReport.objects.get().signature_id == new.pk


def test_a_recovery_signs_everybody_out():
    """A backup brings back sessions that were ended since: a browser that was signed out, an account that changed its password."""
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        assert client.get(MINE).status_code == 200
    _recover()
    with at(RECOVERED):
        assert client.get(MINE).status_code == 302


def test_the_command_says_what_would_show(capsys):
    make_guestbook()
    _dated(_signed(text='From the backup.'), LATER + WEEK * 52)
    _recover()
    assert 'Would be public with Showing on: 0.' in capsys.readouterr().out
