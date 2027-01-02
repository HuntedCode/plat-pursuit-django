"""The anniversary guestbook: who may sign what and when, what is public, and what is erased."""
import datetime as dt
import re
from unittest.mock import patch

import pytest
from django.core import signing
from django.core.cache import cache
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from anniversary.models import OPENING, PLATINUM, AnniversaryEntry
from guestbook import rules, services
from guestbook.models import GuestbookSettings, Signature, SignatureReport
from guestbook.text import TextRefused, clean
from tests.anniversary_campaign import AFTER, EASTERN, SECOND, change, release
from tests.engine.test_anniversary import at, chapter
from tests.factories import UserFactory
from tests.guestbook_helpers import address, hand_in, make_guestbook, member, press, question, set_switches
from trophies.models import BannedWord, Profile

pytestmark = pytest.mark.django_db

MINE = '/anniversary/2027/guestbook/mine/'
WEEK = dt.timedelta(days=7)
ALL_OUT = release(7)


def _signed_in(user):
    """Signed in on the campaign's own clock: a session made today has run out by then."""
    client = Client()
    with at(AFTER):
        client.force_login(user)
    return client


def _client(profile):
    return _signed_in(profile.user)


def _signed(profile=None, n=3, text='Placeholder answer.', approved=True, now=ALL_OUT):
    """A signature made the way members make them, and approved the way the founder does."""
    profile = profile or member()
    with at(now):
        assert hand_in(_client(profile), n, text).status_code == 302
        signature = Signature.objects.live().get(user=profile.user, position=n)
        if approved:
            assert services.approve(signature.pk)
    signature.refresh_from_db()
    return signature


def _report_url(signature):
    return f'/anniversary/2027/guestbook/report/{signature.pk}/'


def _withdraw_url(signature):
    return f'{MINE}{signature.pk}/withdraw/'


def _same(response):
    """A page without its security token, which is new for every request."""
    return re.sub(r'\b[A-Za-z0-9]{64}\b', '', response.content.decode())


def _public(n=3, now=ALL_OUT, client=None):
    with at(now):
        return (client or Client()).get(address(n)).content.decode()


# ── Off ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_everything_starts_switched_off():
    assert (GuestbookSettings().accepting, GuestbookSettings().showing) == (False, False)
    assert (GuestbookSettings.load().accepting, GuestbookSettings.load().showing) == (False, False)


@pytest.mark.parametrize('saved', [False, True], ids=['no row', 'both off'])
def test_switched_off_leaves_the_journey_as_it_was_for_one_small_query(client, saved):
    make_guestbook(accepting=False, showing=False)
    if not saved:
        GuestbookSettings.objects.all().delete()
    with at(ALL_OUT):
        with CaptureQueriesContext(connection) as queries:
            page = _same(client.get(chapter(3)))
        asked = [q['sql'] for q in queries]      # the next request empties the log
        with patch('guestbook.rules.beside', return_value=None):
            assert page == _same(client.get(chapter(3)))
        assert 'guestbook' not in page.lower()
        assert sum('guestbook' in sql for sql in asked) == 1
        for url in (address(3), MINE, f'{MINE}1/withdraw/', '/anniversary/2027/guestbook/report/1/'):
            expected = 404 if url != MINE and 'withdraw' not in url else 302      # the campaign is public, so signing in is offered
            assert client.get(url).status_code == expected, url


def test_an_unused_guestbook_says_nothing_while_the_campaign_is_off(client):
    make_guestbook(accepting=False, showing=False)
    change(OPENING, is_active=False)
    with at(AFTER):
        for url in (address(3), MINE, f'{MINE}1/withdraw/', '/anniversary/2027/guestbook/report/1/'):
            assert client.get(url).status_code == 404, url


def test_a_guestbook_that_cannot_be_read_does_not_take_the_chapter_with_it(client, caplog):
    make_guestbook()
    with at(ALL_OUT), patch.object(GuestbookSettings, 'load', side_effect=DatabaseError('gone')):
        page = client.get(chapter(3))
    assert page.status_code == 200 and 'id="guestbook"' not in page.content.decode()
    assert 'The guestbook could not be worked out' in caplog.text


@pytest.mark.parametrize('accepting,showing', [(True, False), (False, True)])
def test_the_switches_are_separate(accepting, showing):
    signature = _signed_with_both_on()
    set_switches(accepting=accepting, showing=showing)
    page = _public(client=_client(member('Placeholder-Two')))
    assert ('name="text"' in page) is accepting
    assert (signature.text in page) is showing


def _signed_with_both_on():
    make_guestbook()
    return _signed(text='An answer with both switches on.')


# ── Which entries, and from when ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('n', range(OPENING, PLATINUM + 1))
def test_every_entry_can_be_signed_from_the_second_it_opens(n):
    make_guestbook()
    client, opens = _client(member()), release(min(n, 7))
    with at(opens - SECOND):
        assert client.get(address(n)).status_code == 404
        assert press(client, n, 'preview', text='Early.').status_code == 404
    with at(opens):
        assert f'hx-get="{address(n)}"' in client.get(f'/anniversary/2027/{n or "opening"}/').content.decode()
        assert question(n) in client.get(address(n)).content.decode()
        assert hand_in(client, n).status_code == 302
    assert Signature.objects.get().position == n


def test_the_last_two_open_together_and_are_signed_apart():
    make_guestbook()
    change(PLATINUM, body='')
    client = _client(member())
    with at(ALL_OUT):
        assert [client.get(address(n)).status_code for n in (7, 8)] == [404, 404]
        change(PLATINUM, body='Written at last.')
        assert [client.get(address(n)).status_code for n in (7, 8)] == [200, 200]
        hand_in(client, 7, 'For the seventh.')
        assert 'For the seventh.' not in client.get(address(8)).content.decode()
        hand_in(client, 8, 'For the last.')
    assert set(Signature.objects.values_list('position', 'text')) == {(7, 'For the seventh.'), (8, 'For the last.')}


def test_everything_unavailable_gives_the_same_answer():
    """Locked, unfinished, without a question, or never real: nothing tells them apart."""
    make_guestbook()
    change(2, body='')
    change(1, prompt='')
    with at(release(3)):
        pages = {_same(Client().get(address(n))).replace(address(n), '') for n in (1, 2, 5, 8, 9, 400)}
    assert len(pages) == 1


def test_the_owners_preview_opens_no_guestbook():
    make_guestbook()
    owner = member(user=UserFactory(is_staff=True, is_superuser=True))
    client = _client(owner)
    with at(release(3)):
        for n in (3, 5):
            assert 'id="guestbook"' not in client.get(f'{chapter(n)}?preview=anniversary').content.decode()
        assert client.get(f'{address(5)}?preview=anniversary').status_code == 404
        assert client.post(f'{address(5)}?preview=anniversary', {'step': 'preview', 'text': 'Early.'}).status_code == 404


@pytest.mark.parametrize('take_away', [lambda: change(3, release_at=AFTER), lambda: change(OPENING, is_active=False), lambda: change(3, prompt='')],
                         ids=['put off', 'campaign off', 'question removed'])
def test_taking_an_entry_away_takes_its_guestbook_at_once(take_away):
    make_guestbook()
    signature, client = _signed(), _client(member('Placeholder-Two'))
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Too late.').context['preview']
        take_away()
        assert client.get(address(3)).status_code == 404
        assert press(client, 3, 'agree', token=seen.token, agreed='yes').status_code == 404
        assert client.get(_report_url(signature)).status_code == 404
        with pytest.raises(services.Refused):
            services.agree(client_user(client), seen)
    assert Signature.objects.count() == 1


def client_user(client):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.get(pk=client.session['_auth_user_id'])


def test_signing_changes_nothing_about_the_trophies():
    make_guestbook()
    before = list(AnniversaryEntry.objects.order_by('position').values())
    _signed()
    assert list(AnniversaryEntry.objects.order_by('position').values()) == before


# ── Who ───────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('profile,words', [
    ({'is_linked': False}, 'Link your PSN account'), ({'psn_history_public': False}, 'trophy history is private'),
    ({'display_psn_username': None}, 'has not finished syncing'),
])
def test_only_a_linked_public_psn_id_can_sign(profile, words):
    make_guestbook()
    who = member()
    Profile.objects.filter(pk=who.pk).update(**profile)
    client = _client(who)
    with at(ALL_OUT):
        page = client.get(address(3)).content.decode()
        assert words in page and 'name="text"' not in page
        assert words in press(client, 3, 'preview', text='Hello.').content.decode()
    assert not Signature.objects.exists()


def test_visitors_and_accounts_without_a_profile_are_told_how():
    make_guestbook()
    with at(ALL_OUT):
        page = Client().get(address(3)).content.decode()
        assert f'/accounts/login/?next={chapter(3)}' in page and 'name="text"' not in page
        assert 'Sign in' in press(Client(), 3, 'preview', text='Hello.').content.decode()
        assert 'Link PSN account' in _signed_in(UserFactory()).get(address(3)).content.decode()
    assert not Signature.objects.exists()


def test_a_restricted_member_cannot_sign_but_can_withdraw():
    from users.services.restriction_service import apply_restriction
    make_guestbook()
    signature = _signed()
    user = signature.user
    apply_restriction(user, 'all_ugc', UserFactory(is_staff=True), 'Placeholder reason')
    with at(ALL_OUT):
        client = _client(user.profile)
        assert 'currently restricted' in client.get(address(4)).content.decode()
        assert 'currently restricted' in press(client, 4, 'preview', text='Hello.').content.decode()
        assert client.post(_withdraw_url(signature)).status_code == 302
    assert not Signature.objects.live().exists()


# ── The words ─────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('one', ['a', '\u00e9', '\u5b57', '\U0001f3c6', '\u0633'], ids=['letter', 'accent', 'han', 'emoji', 'arabic'])
def test_a_hundred_and_sixty_characters_fit_and_one_more_is_refused_whole(one):
    for length in (159, 160):
        assert clean(one * length) == one * length
    with pytest.raises(TextRefused, match='That is 161 characters. The most is 160.'):
        clean(one * 161)


@pytest.mark.parametrize('one', ['a', '\U0001f3c6'])
def test_the_longest_answer_survives_from_the_box_to_the_page(one):
    make_guestbook()
    text = one * 160
    assert _signed(text=text).text == text
    assert text in _public()


def test_too_long_keeps_every_word_in_the_box_and_stores_nothing():
    make_guestbook()
    text = 'word ' * 32 + 'z'      # 161
    with at(ALL_OUT):
        page = press(_client(member()), 3, 'preview', text=text)
    assert page.context['typed'] == text and f'>{text}</textarea>' in page.content.decode()
    assert 'That is 161 characters' in page.content.decode() and not Signature.objects.exists()


@pytest.mark.parametrize('typed,stored', [
    ('  two\r\n\r\nlines \t here ', 'two lines here'), ('cafe\u0301', 'caf\u00e9'), ('I <3 this', 'I <3 this'),
    ('<b>bold</b> & "quoted"', '<b>bold</b> & "quoted"'),
    ('\U0001f468\u200d\U0001f469\u200d\U0001f467 \U0001f3f4\U000e0067\U000e0062\U000e007f', '\U0001f468\u200d\U0001f469\u200d\U0001f467 \U0001f3f4\U000e0067\U000e0062\U000e007f'),
    ('100%', '100%'), ('\U0001f3c6', '\U0001f3c6'),
])
def test_only_what_a_reader_could_not_see_is_tidied(typed, stored):
    assert clean(typed) == stored


@pytest.mark.parametrize('typed', ['', '   \n ', None, '\u200b\u200d', '\ufe0f'])
def test_an_answer_with_nothing_to_read_is_refused(typed):
    with pytest.raises(TextRefused, match='Write an answer first'):
        clean(typed)


@pytest.mark.parametrize('hidden', ['\x00', '\x07', '\x1b', '\u202e', '\u2066', '\ue000', '\u200b', '\u00ad', '\u2060', '\ufeff', '\U000e0061',
                                    '\U0001f3f4\U000e0061'])
def test_hidden_characters_are_refused(hidden):
    with pytest.raises(TextRefused, match='hidden characters'):
        clean(f'Fine{hidden}words')


@pytest.mark.parametrize('typed', ['\u0645\u06cc\u200c\u0631\u0648\u0645', '\u0645\u0631\u062d\u0628\u0627\u200f!', '\u05e9\u05dc\u05d5\u05dd\u200e.'])
def test_marks_that_real_writing_needs_are_kept(typed):
    assert clean(typed) == typed


def test_a_banned_word_is_refused_without_saying_which():
    BannedWord.objects.create(word='blockedword', is_active=True)
    for typed in ('A BlockedWord here', 'A blocked\u200dword here'):
        with pytest.raises(TextRefused, match='a word we do not allow') as refused:
            clean(typed)
        assert 'blockedword' not in str(refused.value).lower()


def test_a_word_banned_since_the_preview_is_refused_with_the_words_still_in_the_box():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Mostly a fineword answer.').context['preview']
        BannedWord.objects.create(word='fineword', is_active=True)
        cache.delete('banned_words:active')      # as saving it in the admin does
        page = press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert 'a word we do not allow' in page.content.decode() and page.context['typed'] == 'Mostly a fineword answer.'
    assert not Signature.objects.exists()


def test_markup_is_only_ever_words():
    make_guestbook()
    _signed(text='<script>alert(1)</script>')
    page = _public()
    assert '<script>alert(1)' not in page and '&lt;script&gt;alert(1)&lt;/script&gt;' in page


# ── Preview, then agree ───────────────────────────────────────────────────────────────────────────────────────

def test_the_preview_shows_exactly_what_will_be_public_and_stores_nothing():
    make_guestbook()
    who = member('Mixed_Case-ID')
    client = _client(who)
    with at(ALL_OUT):
        page = press(client, 3, 'preview', text='  Exactly   this. ')
        body = page.content.decode()
        drawn = body[body.index('<figure'):body.index('</figure>')]
        assert 'Exactly this.' in drawn and '<bdi>Mixed_Case-ID</bdi>' in drawn
        assert 'archive' in body and 'anyone can read it' in body and question(3) in body
        assert not Signature.objects.exists()
        press(client, 3, 'agree', token=page.context['preview'].token, agreed='yes')
        services.approve(Signature.objects.get().pk)
    assert drawn in _public()


def test_signing_needs_the_box_ticked():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']
        for agreed in ({}, {'agreed': ''}, {'agreed': 'no'}):
            page = press(client, 3, 'agree', token=seen.token, **agreed)
            assert 'Tick the box first' in page.content.decode() and page.context['preview'].text == 'Hello.'
    assert not Signature.objects.exists()


def test_change_it_puts_the_words_back_in_the_box():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Almost right.').context['preview']
        assert '>Almost right.</textarea>' in press(client, 3, 'edit', token=seen.token).content.decode()


def test_a_preview_belongs_to_one_member_one_entry_and_one_wording(monkeypatch):
    make_guestbook()
    client, other = _client(member()), _client(member('Placeholder-Two'))
    with at(ALL_OUT):
        token = press(client, 3, 'preview', text='Hello.').context['preview'].token
        made_up = signing.dumps([1, 3, 'Hello.', 'Somebody', question(3), None, 1])
        for who, n, sent in ((other, 3, token), (client, 4, token), (client, 3, token[:-2] + 'xx'), (client, 3, made_up), (client, 3, '')):
            assert 'That preview has expired' in press(who, n, 'agree', token=sent, agreed='yes').content.decode()
        monkeypatch.setattr(services, 'CONSENT_VERSION', 2)
        assert 'That preview has expired' in press(client, 3, 'agree', token=token, agreed='yes').content.decode()
        monkeypatch.undo()
    with at(ALL_OUT):
        monkeypatch.setattr(services, '_PREVIEW_LASTS', -1)
        assert 'That preview has expired' in press(client, 3, 'agree', token=token, agreed='yes').content.decode()
    assert not Signature.objects.exists()


@pytest.mark.parametrize('happens,now_shown', [
    (lambda who: _rename(who, 'Placeholder-New'), 'Placeholder-New'), (lambda who: change(3, prompt='Another question?'), 'Another question?'),
])
def test_what_changed_since_the_preview_is_shown_before_it_can_be_signed(happens, now_shown):
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']
        happens(who)
        page = press(client, 3, 'agree', token=seen.token, agreed='yes')
        assert 'Something changed since your preview' in page.content.decode() and now_shown in page.content.decode()
        assert not Signature.objects.exists()
        assert press(client, 3, 'agree', token=page.context['preview'].token, agreed='yes').status_code == 302
    signature = Signature.objects.get()
    assert now_shown in (signature.shown_as, signature.question)


def test_an_unknown_press_is_refused():
    make_guestbook()
    with at(ALL_OUT):
        assert press(_client(member()), 3, 'approve').status_code == 404


def test_a_question_replaced_during_the_press_is_shown_as_it_is_now():
    make_guestbook()
    client, before = _client(member()), rules.find
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']

        def replaced_after_the_first_look(position):
            book = before(position)
            change(3, prompt='Another question?')
            return book
        with patch('guestbook.rules.find', side_effect=replaced_after_the_first_look):
            page = press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert page.context['preview'].question == 'Another question?' and question(3) not in page.content.decode()
    assert not Signature.objects.exists()


def test_an_htmx_press_answers_with_the_guestbook_alone():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = client.post(address(3), {'step': 'preview', 'text': 'Hello.'}, headers={'hx-request': 'true'})
        assert '<html' not in seen.content.decode()
        done = client.post(address(3), {'step': 'agree', 'token': seen.context['preview'].token, 'agreed': 'yes'}, headers={'hx-request': 'true'})
    assert done.status_code == 200 and 'Waiting for review' in done.content.decode() and '<html' not in done.content.decode()


# ── Waiting, and who can see it ───────────────────────────────────────────────────────────────────────────────

def test_a_signature_waiting_for_review_is_for_its_writer_and_the_founder():
    make_guestbook()
    signature = _signed(text='Not public yet.', approved=False)
    for client in (Client(), _client(member('Placeholder-Two')), _signed_in(UserFactory(is_staff=True))):
        assert 'Not public yet.' not in _public(client=client)
    own = _public(client=_client(signature.user.profile))
    assert 'Not public yet.' in own and 'Waiting for review. Only you and the site owner can see it.' in own
    with at(ALL_OUT):
        assert Client().get(_report_url(signature)).status_code == 404


@pytest.mark.parametrize('url', [address(3), MINE])
def test_no_copy_is_kept_anywhere(url):
    make_guestbook()
    signature = _signed()
    with at(ALL_OUT):
        client = _client(signature.user.profile)
        for response in (client.get(url), client.get(address(99)), client.get(_report_url(signature)), client.get(_withdraw_url(signature)),
                         Client().get(url), Client().get(_withdraw_url(signature))):
            assert 'no-store' in response['Cache-Control'] and 'private' in response['Cache-Control']


def test_the_unused_guestbook_answer_is_not_kept_either(client):
    make_guestbook(accepting=False, showing=False)
    change(OPENING, is_active=False)
    with at(AFTER):
        assert 'no-store' in client.get(MINE)['Cache-Control']


def test_older_signatures_come_a_page_at_a_time(client):
    make_guestbook()
    who = member()
    with at(ALL_OUT):
        for n in range(14):
            other = member(f'Placeholder-{n:02}')
            Signature.objects.create(user=other.user, profile=other, position=3, attempt=1, text=f'Answer number {n:02}.', shown_as=other.display_psn_username,
                                     question=question(3), status='approved', consent_version=1, consented_at=ALL_OUT)
        first = client.get(address(3))
        assert [s.text for s in first.context['rows']] == [f'Answer number {n:02}.' for n in range(13, 1, -1)]
        last = first.context['rows'][-1].pk
        assert f'?before={last}"' in first.content.decode()
        rest = client.get(f'{address(3)}?before={last}', headers={'hx-request': 'true'}).content.decode()
        assert 'Answer number 01.' in rest and 'Answer number 00.' in rest and 'Show more' not in rest and '<h2' not in rest
        assert 'Answer number 01.' in client.get(f'{address(3)}?before={last}').content.decode()
        for nonsense in ('x', '-1', '9' * 40, '\u0661'):
            assert client.get(address(3), {'before': nonsense}).status_code == 200
        with CaptureQueriesContext(connection) as queries:
            _client(who).get(address(3))
    assert len([q for q in queries if 'guestbook_signature' in q['sql']]) <= 3, 'the list must not ask once per signature'


# ── Once, and once more ───────────────────────────────────────────────────────────────────────────────────────

def _close(signature, how):
    if how == 'withdrawn':
        assert services.withdraw(signature.user, signature.pk)
    else:
        assert {'declined': services.decline, 'removed': services.take_down}[how](signature.pk)


@pytest.mark.parametrize('how', ['declined', 'withdrawn'])
def test_one_more_try_after_a_decline_or_a_withdrawal_and_no_third(how):
    make_guestbook()
    who = member()
    client = _client(who)
    with at(ALL_OUT):
        for attempt in (1, 2):
            page = client.get(address(3)).content.decode()
            assert 'name="text"' in page and ('You can write one more.' in page) is (attempt == 2)
            assert hand_in(client, 3, f'Try {attempt}.').status_code == 302
            signature = Signature.objects.live().get()
            assert signature.attempt == attempt
            assert 'already signed' in press(client, 3, 'preview', text='Another.').content.decode()
            _close(signature, how)
        assert 'name="text"' not in client.get(address(3)).content.decode()
        assert 'already signed' in press(client, 3, 'preview', text='A third.').content.decode()
        assert hand_in(client, 4).status_code == 302, 'every entry has its own'
    assert Signature.objects.filter(position=3).count() == 2


def test_no_second_try_after_a_take_down():
    make_guestbook()
    signature = _signed()
    services.take_down(signature.pk)
    client = _client(signature.user.profile)
    page = _public(client=client)
    assert 'Your answer was taken down' in page and 'name="text"' not in page
    with at(ALL_OUT):
        assert 'already signed' in press(client, 3, 'preview', text='Again.').content.decode()


def test_sending_the_same_agreement_twice_signs_once():
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT):
        seen = press(client, 3, 'preview', text='Hello.').context['preview']
        for _ in range(2):
            press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert Signature.objects.count() == 1


@pytest.mark.parametrize('how', ['declined', 'withdrawn', 'removed'])
def test_closing_erases_the_words_and_the_name(how):
    make_guestbook()
    signature = _signed(text='Erase me.', approved=how == 'removed')
    _close(signature, how)
    signature.refresh_from_db()
    assert (signature.text, signature.shown_as, signature.status) == ('', '', how) and signature.decided_at
    with at(ALL_OUT):
        client = _client(signature.user.profile)
        assert 'Erase me.' not in client.get(address(3)).content.decode() + client.get(MINE).content.decode()


@pytest.mark.parametrize('wrong', [{'status': 'declined'}, {'status': 'pending', 'text': ''}, {'attempt': 3}, {'attempt': 0}, {'position': 9}, {'attempt': 2}],
                         ids=['closed with words', 'open without', 'third try', 'no try', 'no such entry', 'two at once'])
def test_the_database_keeps_the_promises_too(wrong):
    make_guestbook()
    made = _signed()
    fields = {'user': made.user, 'profile': made.profile, 'position': 3 if wrong == {'attempt': 2} else 5, 'attempt': 1, 'text': 'Words.', 'shown_as': 'Name',
              'question': 'Q?', 'consent_version': 1, 'consented_at': ALL_OUT}
    with pytest.raises(IntegrityError), transaction.atomic():
        Signature.objects.create(**(fields | wrong))


# ── Closing after a week ──────────────────────────────────────────────────────────────────────────────────────

def test_signing_closes_seven_full_days_after_the_last_two_open():
    with at(release(0)):
        make_guestbook()
    signature = _signed()
    client, closes = _client(member('Placeholder-Two')), ALL_OUT + WEEK
    with at(closes - SECOND):
        assert 'Open until Mar 26, 2 PM ET' in client.get(address(3)).content.decode()
        seen = press(client, 3, 'preview', text='Just in time?').context['preview']
    with at(closes):
        page = client.get(address(3)).content.decode()
        assert 'Signing has closed.' in page and 'name="text"' not in page and signature.text in page
        assert 'Signing is closed.' in press(client, 3, 'agree', token=seen.token, agreed='yes').content.decode()
        assert 'Signing is closed.' in press(client, 3, 'preview', text='Late.').content.decode()
    assert Signature.objects.count() == 1


def test_signing_that_opens_late_still_gets_its_week():
    opened = ALL_OUT + dt.timedelta(days=5)
    with at(release(0)):
        make_guestbook(accepting=False)
    with at(opened):
        set_switches(accepting=True)
    for now, is_open in ((opened + WEEK - SECOND, True), (opened + WEEK, False)):
        with at(now):
            assert rules.find(3).is_open is is_open


def test_a_pause_does_not_add_time():
    with at(release(0)):
        make_guestbook()
    with at(ALL_OUT + dt.timedelta(days=3)):
        set_switches(accepting=False)
        assert not rules.find(3).is_open
    with at(ALL_OUT + dt.timedelta(days=6)):
        set_switches(accepting=True)
        assert rules.find(3).is_open
    with at(ALL_OUT + WEEK):
        assert not rules.find(3).is_open


def test_the_week_counts_from_when_the_last_two_really_opened():
    with at(release(0)):
        make_guestbook()
        change(PLATINUM, body='')
    late = ALL_OUT + dt.timedelta(days=4, hours=3)
    with at(late - SECOND):
        assert rules.find(3).is_open and rules.find(3).closes_at is None
    with at(late):
        change(PLATINUM, body='Written at last.')
    with at(late + WEEK - SECOND):
        assert rules.find(3).is_open
    with at(late + WEEK):
        assert not rules.find(3).is_open


@pytest.mark.parametrize('later', [lambda: change(3, body=''), lambda: change(5, release_at=AFTER), lambda: change(PLATINUM, body='')])
def test_closed_stays_closed_when_an_entry_is_taken_down_afterwards(later):
    with at(release(0)):
        make_guestbook()
    with at(ALL_OUT + WEEK + SECOND):
        later()
    with at(ALL_OUT + WEEK * 2):
        assert not rules.find(1).is_open


def test_the_week_keeps_its_time_of_day_when_the_clocks_change():
    """Placeholder dates around the US change on 14 March 2032."""
    switches = GuestbookSettings(first_accepted_at=dt.datetime(2032, 3, 10, 14, tzinfo=EASTERN))

    class Out:
        kept_finale = dt.datetime(2032, 3, 9, 14, tzinfo=EASTERN)
    assert rules.closing_time(Out, switches) == dt.datetime(2032, 3, 17, 14, tzinfo=EASTERN).astimezone(dt.UTC)


def test_no_closing_date_is_given_before_the_last_two_are_out():
    with at(release(0)):
        make_guestbook()
    with at(release(3)):
        assert rules.find(3).closes_at is None and 'Open until' not in _client(member()).get(address(3)).content.decode()


# ── A question that changes ───────────────────────────────────────────────────────────────────────────────────

def test_an_answer_never_appears_under_another_question():
    make_guestbook()
    signature = _signed(text='The old answer.')
    change(3, prompt='A different question?')
    assert 'The old answer.' not in _public()
    own = _public(client=_client(signature.user.profile))
    assert 'Hidden: the question changed after you signed.' in own and 'Withdraw this one to answer the new question' in own
    with at(ALL_OUT):
        assert Client().get(_report_url(signature)).status_code == 404
        client = _client(signature.user.profile)
        assert 'nothing to show again' in press(client, 3, 'again').content.decode()
        client.post(_withdraw_url(signature))
        hand_in(client, 3, 'The new answer.')
        services.approve(Signature.objects.live().get().pk)
    assert 'The new answer.' in _public()
    change(3, prompt=question(3))
    assert 'The new answer.' not in _public() and 'The old answer.' not in _public()


def test_a_waiting_answer_to_an_old_question_cannot_be_approved():
    make_guestbook()
    signature = _signed(approved=False)
    change(3, prompt='A different question?')
    assert services.approve(signature.pk) is False
    signature.refresh_from_db()
    assert signature.status == 'pending'


# ── Name, link and privacy ────────────────────────────────────────────────────────────────────────────────────

def _rename(profile, name):
    """As a sync saves it."""
    profile = Profile.objects.get(pk=profile.pk)
    profile.display_psn_username, profile.psn_username = name, name.lower()
    profile.save(update_fields=['psn_username', 'display_psn_username', 'psn_history_public', 'last_synced', 'user', 'is_linked'])


def _private(profile, private=True):
    Profile.objects.get(pk=profile.pk).set_history_public_flag(not private)


def _unlink(profile):
    Profile.objects.get(pk=profile.pk).unlink_user()


def _relink(profile, user):
    Profile.objects.get(pk=profile.pk).link_to_user(user)


CHANGES = {'name': (lambda p, u: _rename(p, 'Placeholder-New'), lambda p, u: _rename(p, 'Placeholder-One')),
           'privacy': (lambda p, u: _private(p), lambda p, u: _private(p, False)),
           'link': (lambda p, u: _unlink(p), lambda p, u: _relink(p, u))}


@pytest.mark.parametrize('what', CHANGES)
def test_a_change_hides_a_signature_until_it_is_agreed_to_again_even_if_it_changes_back(what):
    make_guestbook()
    signature = _signed(text='Still mine?')
    user, profile = signature.user, signature.profile
    there, back = CHANGES[what]
    there(profile, user)
    assert 'Still mine?' not in _public()
    back(profile, user)
    assert 'Still mine?' not in _public(), 'it came back by itself'
    client = _client(Profile.objects.get(pk=profile.pk))
    with at(ALL_OUT):
        assert 'Hidden: your PSN ID, link or privacy changed' in client.get(address(3)).content.decode()
        assert services.find_public(signature.pk) is None
        seen = press(client, 3, 'again')
        assert 'Still mine?' in seen.content.decode() and not Signature.objects.public_on(AnniversaryEntry.objects.get(position=3)).exists()
        press(client, 3, 'agree', token=seen.context['preview'].token, agreed='yes')
    assert 'Still mine?' in _public(), 'same words, same name: already approved'
    assert Signature.objects.get().pk == signature.pk


def test_a_new_name_is_never_put_on_an_old_signature():
    make_guestbook()
    signature = _signed(text='Who said this?')
    reporter = member('Placeholder-Two')
    SignatureReport.objects.create(signature=signature, reporter=reporter.user, reason='other', details='Look at this.')
    _rename(signature.profile, 'Placeholder-New')
    page = _public()
    assert 'Who said this?' not in page and 'Placeholder-New' not in page
    client = _client(signature.user.profile)
    with at(ALL_OUT):
        seen = press(client, 3, 'again').context['preview']
        assert seen.shown_as == 'Placeholder-New'
        press(client, 3, 'agree', token=seen.token, agreed='yes')
    new = Signature.objects.get()
    assert (new.shown_as, new.status, new.text, new.attempt) == ('Placeholder-New', 'pending', 'Who said this?', 1)
    assert new.pk != signature.pk and services.approve(signature.pk) is False, 'a page opened before the change could approve it unseen'
    assert new.reports.get().details == 'Look at this.'
    assert 'Who said this?' not in _public()
    services.approve(new.pk)
    assert 'Who said this?' in _public() and 'Placeholder-New' in _public()


def test_a_change_while_waiting_stops_the_approval():
    make_guestbook()
    signature = _signed(approved=False)
    _private(signature.profile)
    _private(signature.profile, False)
    assert services.approve(signature.pk) is False


def test_a_change_nobody_was_told_about_hides_it_all_the_same():
    """`QuerySet.update()` sends no signal, so only the check on reading stands here."""
    make_guestbook()
    signature = _signed(text='Checked on reading.')
    for fields in ({'display_psn_username': 'Other'}, {'psn_history_public': False}, {'is_linked': False}, {'user': None}):
        before = Profile.objects.filter(pk=signature.profile_id).values(*fields).get()
        Profile.objects.filter(pk=signature.profile_id).update(**fields)
        assert 'Checked on reading.' not in _public(), fields
        Profile.objects.filter(pk=signature.profile_id).update(**before)
    assert 'Checked on reading.' in _public()


def test_whoever_links_the_psn_id_next_gets_neither_the_words_nor_the_blame():
    make_guestbook()
    signature = _signed(text='From before.')
    _unlink(signature.profile)
    newcomer = UserFactory()
    _relink(signature.profile, newcomer)
    client = _signed_in(newcomer)
    assert 'From before.' not in _public(client=client) and 'name="text"' in _public(client=client)
    with at(ALL_OUT):
        assert client.get(_withdraw_url(signature)).status_code == 404
        assert 'From before.' not in client.get(MINE).content.decode()
        assert hand_in(client, 3, 'From after.').status_code == 302


def test_an_ordinary_profile_save_costs_nothing_and_a_sync_costs_one_update():
    make_guestbook()
    profile = _signed().profile
    profile.refresh_from_db()
    with CaptureQueriesContext(connection) as queries:
        profile.save(update_fields=['total_trophies'])
        profile.set_history_public_flag(True)      # after nearly every PSN call
    assert not [q for q in queries if 'guestbook' in q['sql']]
    with CaptureQueriesContext(connection) as queries:
        _rename(profile, 'Placeholder-One')      # a sync that changed nothing
    assert len([q for q in queries if 'guestbook' in q['sql']]) == 1
    assert Signature.objects.get().lapsed_at is None


@pytest.mark.parametrize('save', [
    lambda p: p.set_history_public_flag(True), lambda p: p.save(update_fields=['psn_history_public', 'last_synced', 'psn_username']),
    lambda p: p.save(update_fields=['is_linked'])], ids=['history', 'history and more', 'link flag'])
def test_a_sync_that_read_the_profile_before_the_member_linked_hides_nothing(save):
    """A first sync keeps one copy of the profile for its whole walk, and the member can link and sign meanwhile."""
    make_guestbook()
    who = member()
    user = who.user
    _unlink(who)
    old_copy = Profile.objects.get(pk=who.pk)
    _relink(who, user)
    old_copy.is_linked = True      # the one field a copy saving `is_linked` would be right about
    signature = _signed(Profile.objects.get(pk=who.pk), text='Signed during the first sync.')
    save(old_copy)
    signature.refresh_from_db()
    assert signature.lapsed_at is None and 'Signed during the first sync.' in _public()


def test_a_mark_that_cannot_be_made_does_not_break_the_sync(caplog):
    make_guestbook()
    signature = _signed(text='Sync first.')
    with patch('guestbook.signals.Signature.objects.live', side_effect=DatabaseError('gone')):
        _rename(signature.profile, 'Placeholder-New')
    assert Profile.objects.get(pk=signature.profile_id).display_psn_username == 'Placeholder-New'
    assert 'could not be marked' in caplog.text and 'Sync first.' not in _public()


def test_agreeing_again_works_after_signing_has_closed_and_brings_no_new_words():
    with at(release(0)):
        make_guestbook()
    signature = _signed()
    _private(signature.profile)
    _private(signature.profile, False)
    client = _client(Profile.objects.get(pk=signature.profile_id))
    with at(ALL_OUT + WEEK * 2):
        seen = press(client, 3, 'again', text='Different words.').context['preview']
        assert seen.text == signature.text
        press(client, 3, 'agree', token=seen.token, agreed='yes')
    assert signature.text in _public(now=ALL_OUT + WEEK * 2)


# ── Withdrawing ───────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('meanwhile', [
    lambda: None, lambda: set_switches(accepting=False, showing=False), lambda: change(OPENING, is_active=False),
    lambda: AnniversaryEntry.objects.all().delete(), lambda: GuestbookSettings.objects.all().delete(),
], ids=['on', 'both off', 'campaign off', 'campaign gone', 'no switches'])
@pytest.mark.parametrize('approved', [True, False])
def test_withdrawing_always_works(meanwhile, approved):
    make_guestbook()
    signature = _signed(text='Take it back.', approved=approved)
    meanwhile()
    client = _client(signature.user.profile)
    with at(AFTER):
        assert _withdraw_url(signature) in client.get(MINE).content.decode()
        assert 'Take it back.' in client.get(_withdraw_url(signature)).content.decode()
        page = client.post(_withdraw_url(signature), follow=True).content.decode()
        assert 'Your answer has been erased.' in page and 'Take it back.' not in page
        assert client.get(_withdraw_url(signature)).status_code == 404
        assert 'already closed' in client.post(_withdraw_url(signature), follow=True).content.decode()
    assert Signature.objects.get().status == 'withdrawn'


def test_nobody_else_can_withdraw_or_see_it_there():
    make_guestbook()
    signature = _signed()
    other = _client(member('Placeholder-Two'))
    with at(ALL_OUT):
        assert other.get(_withdraw_url(signature)).status_code == 404
        other.post(_withdraw_url(signature))
        assert signature.text not in other.get(MINE).content.decode()
        assert Client().post(_withdraw_url(signature)).status_code == 302
    assert Signature.objects.get().is_live


# ── Deleting the account ──────────────────────────────────────────────────────────────────────────────────────

def test_deleting_the_account_erases_its_signatures_and_unsigns_its_reports():
    make_guestbook()
    signature, kept = _signed(), _signed(member('Placeholder-Two'), text='Somebody else.')
    user = signature.user
    SignatureReport.objects.create(signature=kept, reporter=user, reason='spam', details='My own words.')
    user.set_password('placeholder')
    user.save()
    client = _client(user.profile)
    response = client.post(reverse('settings'), {'action': 'delete_account', 'password': 'placeholder'})
    assert response.status_code == 302 and not type(user).objects.filter(pk=user.pk).exists()
    assert list(Signature.objects.all()) == [kept]
    assert SignatureReport.objects.values_list('reporter', 'details', 'reason').get() == (None, '', 'spam')


def test_signatures_left_by_older_code_are_never_shown_and_can_be_erased(capsys):
    """After a rollback, the older code deletes accounts without knowing about these rows."""
    make_guestbook()
    signature, kept = _signed(text='Left behind.'), _signed(member('Placeholder-Two'), text='Still here.')
    with connection.cursor() as cursor:
        cursor.execute('UPDATE trophies_profile SET user_id = NULL WHERE user_id = %s', [signature.user_id])
    Signature.objects.filter(pk=signature.pk).update(user_id=10 ** 9)
    assert 'Left behind.' not in _public() and 'Still here.' in _public()
    call_command('erase_orphaned_signatures')
    assert 'Erased 1 signature left' in capsys.readouterr().out and list(Signature.objects.all()) == [kept]


def test_the_tables_hold_no_database_link_to_accounts_or_profiles():
    """One would take a lock on a busy table when created, and stop older code from deleting an account."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT confrelid::regclass::text FROM pg_constraint WHERE contype = 'f' AND conrelid::regclass::text LIKE 'guestbook%'")
        assert cursor.fetchall() == [('guestbook_signature',)]


# ── Reports ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_report_reaches_the_queue_once_per_member():
    make_guestbook()
    signature = _signed()
    client = _client(member('Placeholder-Two'))
    with at(ALL_OUT):
        assert signature.text in client.get(_report_url(signature)).content.decode()
        assert 'Choose a reason' in client.post(_report_url(signature), {'details': 'Kept.'}).content.decode()
        assert 'That is 301 characters' in client.post(_report_url(signature), {'reason': 'spam', 'details': 'x' * 301}).content.decode()
        assert 'We will look at it' in client.post(_report_url(signature), {'reason': 'abuse', 'details': ' Look. '}).content.decode()
        assert 'already reported' in client.post(_report_url(signature), {'reason': 'spam'}).content.decode()
    assert SignatureReport.objects.values_list('reason', 'details', 'handled_at').get() == ('abuse', 'Look.', None)
    assert signature.text in _public(), 'the founder decides, not the number of reports'


def test_a_report_needs_an_account_and_says_what_to_do_without_one():
    make_guestbook()
    signature = _signed()
    with at(ALL_OUT):
        for page in (Client().get(_report_url(signature)), Client().post(_report_url(signature), {'reason': 'spam'})):
            assert 'support@platpursuit.com' in page.content.decode()
    assert not SignatureReport.objects.exists()


def test_reporting_still_works_after_signing_has_closed():
    with at(release(0)):
        make_guestbook()
    signature = _signed()
    with at(ALL_OUT + WEEK * 3):
        _client(member('Placeholder-Two')).post(_report_url(signature), {'reason': 'spam'})
    assert SignatureReport.objects.count() == 1
    services.take_down(signature.pk)
    assert signature.text not in _public(now=ALL_OUT + WEEK * 3) and SignatureReport.objects.get().handled_at


def test_a_member_barred_from_reporting_is_told_so():
    from users.services.restriction_service import apply_restriction
    make_guestbook()
    signature, who = _signed(), member('Placeholder-Two')
    apply_restriction(who.user, 'reports', UserFactory(is_staff=True), 'Placeholder reason')
    with at(ALL_OUT):
        assert 'restricted from sending reports' in _client(who).post(_report_url(signature), {'reason': 'spam'}).content.decode()
    assert not SignatureReport.objects.exists()


def test_presses_are_limited(settings):
    make_guestbook()
    client = _client(member())
    with at(ALL_OUT), patch('django_ratelimit.core.time.time', lambda: 2_000_000_000):
        codes = [press(client, 3, 'preview', text='Hello.').status_code for _ in range(21)]
    assert codes == [200] * 20 + [429]


def test_a_report_that_loses_to_a_take_down_is_refused():
    make_guestbook()
    signature, who = _signed(), member('Placeholder-Two')
    services.take_down(signature.pk)
    with pytest.raises(services.Refused, match='not public any more'):
        services.report(who.user, signature, 'spam', '')
    assert not SignatureReport.objects.exists()


@pytest.mark.parametrize('there,words,link', [
    (lambda s: _rename(s.profile, 'Placeholder-New'), 'your PSN ID, link or privacy changed', True),
    (lambda s: Profile.objects.filter(pk=s.profile_id).update(display_psn_username='Placeholder-New'), 'your PSN ID, link or privacy changed', True),
    (lambda s: change(3, prompt='Another?'), 'the question has changed or gone', False),
    (lambda s: None, 'Approved.', False),
], ids=['renamed', 'renamed unseen', 'question changed', 'nothing'])
def test_your_signatures_says_what_is_hidden_and_why(there, words, link):
    make_guestbook()
    signature = _signed()
    there(signature)
    with at(ALL_OUT):
        page = _client(signature.user.profile).get(MINE).content.decode()
    assert words in page and ('Hidden' in page) is (words != 'Approved.') and (f'href="{address(3)}"' in page) is link


# ── The founder's desk ────────────────────────────────────────────────────────────────────────────────────────

QUEUE = '/admin/guestbook/signature/'


@pytest.fixture
def owner():
    return _signed_in(UserFactory(is_staff=True, is_superuser=True))


def _decide(client, action, *signatures, **extra):
    return client.post(f'{QUEUE}?show=all', {'action': action, '_selected_action': [s.pk for s in signatures], **extra}, follow=True)


def test_the_queue_opens_on_what_is_waiting(owner):
    make_guestbook()
    waiting, done = _signed(text='Waiting here.', approved=False), _signed(member('Placeholder-Two'), text='Done already.')
    page = owner.get(QUEUE).content.decode()
    assert 'Waiting here.' in page and question(3) in page and 'Placeholder-One' in page and 'Done already.' not in page
    for show, text in (('public', 'Done already.'), ('all', 'Waiting here.')):
        assert text in owner.get(QUEUE, {'show': show}).content.decode()
    _private(waiting.profile)
    assert 'Waiting here.' not in owner.get(QUEUE).content.decode()
    hidden = owner.get(QUEUE, {'show': 'hidden'}).content.decode()
    assert 'Waiting here.' in hidden and 'the member has to agree again' in hidden
    change(3, prompt='Another?')
    assert 'the question changed' in owner.get(QUEUE, {'show': 'hidden'}).content.decode()
    SignatureReport.objects.create(signature=done, reason='spam')
    assert '1 signature reported' in owner.get(QUEUE).content.decode()
    SignatureReport.objects.create(signature=done, reporter=waiting.user, reason='abuse')
    SignatureReport.objects.create(signature=done, reporter=UserFactory(), reason='spam', handled_at=AFTER)
    reported = owner.get(QUEUE, {'show': 'reported'})
    assert [(s.text, s.open_reports) for s in reported.context['cl'].queryset] == [('Done already.', 2)]
    assert owner.get(f'{QUEUE}{done.pk}/change/').status_code == 200


def test_the_founders_decisions(owner):
    from django.contrib.admin.models import LogEntry
    make_guestbook()
    first, second = _signed(text='The first words.', approved=False), _signed(member('Placeholder-Two'), text='The second words.', approved=False)
    _decide(owner, 'approve', first)
    assert 'The first words.' in _public() and 'The second words.' not in _public()
    asked = _decide(owner, 'decline', second).content.decode()
    assert 'The second words.' in asked and Signature.objects.get(pk=second.pk).status == 'pending', 'it asks first'
    _decide(owner, 'decline', second, confirmed='yes')
    assert Signature.objects.get(pk=second.pk).status == 'declined'
    assert 'The first words.' in _decide(owner, 'take_down', first).content.decode() and 'The first words.' in _public()
    SignatureReport.objects.create(signature=first, reason='spam')
    _decide(owner, 'dismiss_reports', first)
    assert SignatureReport.objects.get().handled_at and 'The first words.' in _public()
    _decide(owner, 'take_down', first, confirmed='yes')
    assert Signature.objects.get(pk=first.pk).status == 'removed' and 'The first words.' not in _public()
    log = ' '.join(f'{e.object_repr} {e.get_change_message()}' for e in LogEntry.objects.all())
    assert LogEntry.objects.count() == 4 and 'words' not in log and 'Placeholder-' not in log


@pytest.mark.parametrize('show', ['', '?show=all'], ids=['waiting', 'everything'])
@pytest.mark.parametrize('action', ['approve', 'decline', 'take_down', 'dismiss_reports'])
def test_an_old_page_or_a_second_press_changes_nothing_and_says_so(owner, action, show):
    """The list the founder usually decides from no longer has the signature on it, so the admin never passes it on."""
    make_guestbook()
    gone, waiting = _signed(approved=False), _signed(member('Placeholder-Two'), approved=False)
    services.withdraw(gone.user, gone.pk)
    both = {'action': action, '_selected_action': [gone.pk, waiting.pk], 'confirmed': 'yes'}
    assert f'Left alone: {1 if action in ("approve", "decline") else 2}.' in owner.post(QUEUE + show, both, follow=True).content.decode()
    gone.refresh_from_db()
    assert gone.status == 'withdrawn'


def test_nothing_is_asked_about_when_nothing_is_left_to_erase(owner):
    make_guestbook()
    signature = _signed(approved=False)
    services.withdraw(signature.user, signature.pk)
    page = owner.post(QUEUE, {'action': 'decline', '_selected_action': [signature.pk]}, follow=True).content.decode()
    assert 'Left alone: 1.' in page and 'Yes, erase them' not in page


def test_a_signature_cannot_be_added_changed_or_deleted_by_hand(owner):
    make_guestbook()
    signature = _signed()
    assert owner.get(f'{QUEUE}add/').status_code == 403
    assert owner.post(f'{QUEUE}{signature.pk}/change/', {'text': 'Put in their mouth.'}).status_code == 403
    assert owner.post(f'{QUEUE}{signature.pk}/delete/', {'post': 'yes'}).status_code == 403
    _decide(owner, 'delete_selected', signature, post='yes')
    assert Signature.objects.get().text == signature.text


def test_staff_who_are_not_the_owner_cannot_reach_the_queue():
    make_guestbook()
    signature = _signed(approved=False)
    client = _signed_in(UserFactory(is_staff=True))
    _decide(client, 'approve', signature)
    assert signature.text not in client.get(QUEUE, follow=True).content.decode()
    assert Signature.objects.get().status == 'pending'


def test_the_switches_page_and_an_old_copy_of_it(owner):
    page = owner.get('/admin/guestbook/guestbooksettings/add/')
    assert page.status_code == 200
    with at(release(0)):
        assert owner.post('/admin/guestbook/guestbooksettings/add/', {'accepting': 'on', 'seen': ''}).status_code == 302
    switches = GuestbookSettings.objects.get()
    assert switches.accepting and not switches.showing and switches.first_accepted_at == release(0)
    assert owner.get('/admin/guestbook/guestbooksettings/add/').status_code == 403
    url = '/admin/guestbook/guestbooksettings/1/change/'
    seen = owner.get(url).context['adminform'].form.initial['seen']
    assert owner.post(url, {'seen': seen}).status_code == 302
    assert 'this press saved nothing' in owner.post(url, {'accepting': 'on', 'showing': 'on', 'seen': seen}).content.decode()
    switches.refresh_from_db()
    assert (switches.accepting, switches.showing, switches.first_accepted_at) == (False, False, release(0))
    assert owner.post('/admin/guestbook/guestbooksettings/1/delete/', {'post': 'yes'}).status_code == 403


def test_the_switches_page_says_when_signing_closes(owner):
    with at(release(0)):
        make_guestbook()
        assert 'Mar 26, 2032, 2:00 PM Eastern' in owner.get('/admin/guestbook/guestbooksettings/1/change/').content.decode()


# ── What members are told ─────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('name', ['privacy', 'terms'])
def test_the_policies_cover_signatures(client, name):
    assert 'guestbook' in client.get(reverse(name)).content.decode().lower()


def test_settings_offers_the_way_to_withdraw_only_to_those_who_signed():
    make_guestbook()
    signature = _signed()
    set_switches(accepting=False, showing=False)
    assert MINE in _client(signature.user.profile).get(reverse('settings')).content.decode()
    assert 'guestbook' not in _client(member('Placeholder-Two')).get(reverse('settings')).content.decode()
