"""The guestbook in a real browser: under a chapter, at the narrowest phones, by keyboard, without JavaScript, and when a
press fails. `tests/engine/test_anniversary_browser.py` explains the harness and owns the fixtures."""
from urllib.parse import parse_qs

import pytest

from anniversary.models import OPENING, AnniversaryEntry
from guestbook import services
from guestbook.models import IdentityVersion, Signature
from tests.anniversary_campaign import release
from tests.engine.test_anniversary_browser import HUB, ORIGIN, _choose, _heading, _settled, outside_the_loop
from tests.engine.test_anniversary_browser import campaign, open_page, pytestmark, site  # noqa: F401 -- fixtures, and the browser skip
from tests.guestbook_helpers import address, approve, member, question, set_switches

#: A long question, and an answer as long as one may be, in words and without a break.
LONG_QUESTION = ('Placeholder question words that go on and on ' * 3)[:117] + '?'
LONG_ANSWER = ('Placeholder words that run on for as long as an answer may, ' * 3)[:159] + '.'
UNBROKEN = 'W' * 160


@pytest.fixture
def posting(site):
    """The harness answers GET only. Here a POST goes to the test client as well, session cookie and all."""
    real = site.answer

    def answer(route):
        request = route.request
        if request.method != 'POST' or not request.url.startswith(ORIGIN):
            return real(route)
        path = request.url.removeprefix(ORIGIN)
        site.asked.append(path)
        if path in site.broken:
            return route.abort()
        headers = {k: v for k, v in request.headers.items() if k.startswith('hx-')}
        with outside_the_loop():
            sent = {k: v[0] for k, v in parse_qs(request.post_data or '', keep_blank_values=True).items()}
            response = site.client.post(path, sent, headers=headers)
            if response.status_code == 302:
                response = site.client.get(response['Location'])
        return route.fulfill(status=response.status_code, content_type='text/html', body=response.content)
    site.answer = answer
    return site


@pytest.fixture
def book(campaign, posting):
    for n in campaign:
        AnniversaryEntry.objects.filter(position=n).update(prompt=question(n))
    set_switches()
    who = member()
    posting.client.force_login(who.user)
    posting.now = release(7)
    return who


def _approved(text, name='Placeholder-Two', n=3):
    with outside_the_loop():
        who = member(name)
        IdentityVersion.objects.create(profile=who)
        Signature.objects.create(user=who.user, profile=who, position=n, attempt=1, text=text, shown_as=name, status='approved', consent_version=1,
                                 psn_account=who.account_id, identity_version=0, question=AnniversaryEntry.objects.get(position=n).prompt, consented_at=release(7))


def _reach(page):
    page.locator('#guestbook').scroll_into_view_if_needed()
    page.locator('.gbk-title').wait_for()


def _too_wide(page):
    """What in the guestbook sticks out of the screen, or out of its own box. Not the page's scroll width: the site's signed-in
    header is itself wider than a 320 px screen, with or without a guestbook."""
    if page.locator('#anniversary-stage').count():
        _settled(page)
    return page.evaluate("""() => { const wide = document.documentElement.clientWidth;
        return [...document.querySelectorAll('.gbk, .gbk *')].filter(e => !e.closest('.sr-only')).filter(e => { const b = e.getBoundingClientRect();
            return b.width && (b.right > wide + 0.5 || b.left < -0.5 || (e.clientWidth && e.scrollWidth > e.clientWidth + 1)); })
            .map(e => e.className || e.tagName); }""")


@pytest.mark.parametrize('width', [320, 375, 768, 1280])
@pytest.mark.parametrize('answer', [LONG_ANSWER, UNBROKEN], ids=['words', 'unbroken'])
def test_the_longest_question_and_answer_fit_every_step(book, open_page, width, answer):
    assert (len(LONG_QUESTION), len(answer)) == (118, 160)
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=3).update(prompt=LONG_QUESTION)
    _approved(UNBROKEN, 'W' * 16)
    page = open_page(f'{HUB}3/', width=width, height=700)
    _reach(page)

    def check(step):
        assert _too_wide(page) == [], step
        small = page.evaluate("""() => [...document.querySelectorAll('.gbk :is(button, .pp-cta, .gbk-report, .anv-link, .pp-check)')].filter(e => e.offsetParent)
            .map(e => [e.innerText, e.getBoundingClientRect().height]).filter(([, h]) => h < 43.9)""")
        assert small == [], (step, 'too small to press')
    check('reading')
    page.locator('#guestbook-text').fill(answer)
    assert page.locator('[data-guestbook-count]').inner_text() == '160 / 160'
    check('writing')
    page.get_by_role('button', name='Preview').click()
    page.get_by_text('Check it before you sign').wait_for()
    assert page.locator('form .gbk-sig blockquote').inner_text() == answer
    check('preview')
    page.get_by_role('checkbox').check()
    page.get_by_role('button', name='Sign', exact=True).click()
    page.get_by_text('Waiting for review').wait_for()
    check('signed')
    assert page.url == f'{ORIGIN}{HUB}3/', 'the address bar belongs to the chapter'
    assert page.errors == []
    with outside_the_loop():
        assert Signature.objects.get(user=book.user).text == answer


def test_the_chapter_waits_for_nothing_and_asks_only_when_reached(book, open_page):
    page = open_page(f'{HUB}3/', width=375, height=600)
    page.wait_for_timeout(300)
    assert address(3) not in book_asked(page, book) and _heading(page) == 'Placeholder heading 3'
    _reach(page)
    assert question(3) in page.locator('#guestbook').inner_text()


def book_asked(page, _):
    return page.evaluate("performance.getEntriesByType('resource').map(e => new URL(e.name).pathname)")


def test_the_whole_way_by_keyboard(book, open_page):
    page = open_page(f'{HUB}3/', width=1280)
    _reach(page)
    page.locator('#guestbook-text').focus()
    page.keyboard.type('Typed by hand.')
    page.keyboard.press('Tab')
    page.keyboard.press('Enter')
    page.get_by_text('Check it before you sign').wait_for()
    _focused(page, 'Check it before you sign')
    page.keyboard.press('Tab')
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.value') == 'agree'
    page.keyboard.press('Enter')      # without the box ticked
    page.get_by_text('Tick the box first').wait_for()
    page.wait_for_function("document.activeElement.name === 'agreed'")
    page.keyboard.press('Space')
    page.keyboard.press('Tab')
    assert page.evaluate('getComputedStyle(document.activeElement).outlineStyle') == 'solid'
    page.keyboard.press('Enter')
    page.get_by_text('Waiting for review').wait_for()
    _focused(page, 'Your signature')
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.innerText') == 'Withdraw'


def _focused(page, words):
    page.wait_for_function('words => document.activeElement.innerText === words', arg=words)


def test_a_paste_that_is_too_long_is_counted_kept_and_refused(book, open_page):
    page = open_page(f'{HUB}3/', width=375)
    _reach(page)
    page.locator('#guestbook-text').fill('\U0001f3c6' * 161)
    assert page.locator('[data-guestbook-count]').inner_text() == '161 / 160'
    assert page.locator('[data-guestbook-over]').inner_text() == 'Too long'
    page.get_by_role('button', name='Preview').click()
    page.get_by_text('That is 161 characters. The most is 160.').wait_for()
    page.wait_for_function("document.activeElement.id === 'guestbook-text'")
    assert page.locator('#guestbook-text').input_value() == '\U0001f3c6' * 161
    page.locator('#guestbook-text').fill('  a  \n b ')
    assert page.locator('[data-guestbook-count]').inner_text() == '3 / 160', 'counted as it will be stored'


def test_it_works_without_javascript(book, open_page):
    page = open_page(f'{HUB}3/', width=375, java_script_enabled=False)
    page.get_by_role('link', name='Open the guestbook').click()
    assert page.url == ORIGIN + address(3)
    page.locator('#guestbook-text').fill('No script at all.')
    page.get_by_role('button', name='Preview').click()
    page.get_by_role('button', name='Change it').click()
    assert page.locator('#guestbook-text').input_value() == 'No script at all.'
    page.get_by_role('button', name='Preview').click()
    page.get_by_role('checkbox').check()
    page.get_by_role('button', name='Sign', exact=True).click()
    assert 'Waiting for review' in page.locator('.gbk').inner_text()
    page.get_by_role('link', name='Withdraw').click()
    page.get_by_role('button', name='Withdraw').click()
    assert 'Your answer has been erased.' in page.locator('body').inner_text()


def test_choosing_a_chapter_still_lands_on_its_heading(book, open_page):
    """The guestbook loads inside the same stage, and its arrival is not the chapter's."""
    page = open_page(f'{HUB}3/', width=1280)
    _reach(page)
    _choose(page, 5)
    page.wait_for_function("document.activeElement.innerText === 'Placeholder heading 5'")
    assert page.url == f'{ORIGIN}{HUB}5/'
    _reach(page)
    assert question(5) in page.locator('#guestbook').inner_text()
    page.wait_for_timeout(200)
    assert page.evaluate("document.activeElement.innerText") == 'Placeholder heading 5', 'a first load moved the focus'
    page.go_back()
    page.wait_for_function("document.querySelector('[data-anniversary-heading]')?.innerText === 'Placeholder heading 3'")
    assert page.errors == []


def test_going_back_keeps_an_answer_that_was_being_written(book, open_page):
    """Following a link inside the page would add a step to the history, and Back from it loads the chapter again."""
    page = open_page(f'{HUB}3/', width=1280)
    _choose(page, 5)
    page.wait_for_function("document.activeElement.innerText === 'Placeholder heading 5'")
    page.evaluate('window.steps = history.length')
    page.get_by_role('link', name='Answer in the guestbook').click()
    page.wait_for_function("document.querySelector('.gbk-title')?.getBoundingClientRect().top < innerHeight / 2")
    page.locator('#guestbook-text').fill('Half an answer')
    assert page.evaluate('history.length === steps'), 'a step was added'
    assert page.url == f'{ORIGIN}{HUB}5/' and page.locator('#guestbook-text').input_value() == 'Half an answer'


def test_a_guestbook_arriving_during_a_selection_leaves_its_focus_alone(book, open_page):
    page = open_page(f'{HUB}3/', width=1280)
    _reach(page)
    page.evaluate("""() => { document.body.dispatchEvent(new CustomEvent('htmx:beforeRequest', {detail: {target: document.getElementById('anniversary-stage')}}));
        document.querySelector('#guestbook').dispatchEvent(new CustomEvent('htmx:afterSettle', {bubbles: true})); }""")
    assert page.evaluate("document.activeElement.matches('[data-anniversary-heading]')") is False


def test_a_press_that_fails_says_so_and_keeps_the_words(book, open_page, posting):
    page = open_page(f'{HUB}3/', width=375)
    _reach(page)
    page.locator('#guestbook-text').fill('Keep these words.')
    posting.broken.add(address(3))
    for _ in range(2):
        page.get_by_role('button', name='Preview').click()
        page.get_by_text('That did not go through').wait_for()
    assert page.locator('[data-guestbook-failed]').count() == 1
    assert page.locator('#guestbook-text').input_value() == 'Keep these words.' and page.url == f'{ORIGIN}{HUB}3/'


def test_show_more_adds_to_the_list_and_moves_on_to_it(book, open_page):
    for n in range(14):
        _approved(f'Answer number {n:02}.', f'Placeholder-{n:02}')
    page = open_page(f'{HUB}3/', width=375)
    _reach(page)
    assert page.locator('.gbk-row').count() == 12
    page.get_by_role('link', name='Show more').click()
    page.wait_for_function("document.querySelectorAll('.gbk-row').length === 14")
    page.wait_for_function("document.activeElement.innerText.startsWith('Answer number 01.')")
    assert page.get_by_role('link', name='Show more').count() == 0


def test_right_to_left_words_and_the_name_keep_to_themselves(book, open_page):
    _approved('\u0645\u0631\u062d\u0628\u0627 123')
    page = open_page(f'{HUB}3/', width=375)
    _reach(page)
    quote, name = page.locator('.gbk-row blockquote'), page.locator('.gbk-row figcaption')
    assert quote.evaluate('e => getComputedStyle(e).direction') == 'rtl' and name.evaluate('e => getComputedStyle(e).direction') == 'ltr'
    assert name.inner_text() == 'Placeholder-Two'


@pytest.mark.parametrize('n', [OPENING, 7, 8])
def test_every_kind_of_page_has_room_for_it(book, open_page, n):
    _approved(LONG_ANSWER, n=n)
    for width in (320, 1280):
        page = open_page(f'{HUB}{n or "opening"}/', width=width)
        _reach(page)
        assert _too_wide(page) == []


def test_hidden_signatures_can_be_shown_again(book, open_page):
    with outside_the_loop():
        made = services.agree(book.user, services.preview(book.user, services.rules.find(3), 'Mine.'))
        approve(made.pk)
        book.refresh_from_db()
        book.display_psn_username = 'Placeholder-New'
        book.save(update_fields=['display_psn_username'])
    page = open_page(f'{HUB}3/', width=375)
    _reach(page)
    page.get_by_role('button', name='Show it again').click()
    page.get_by_text('Check it before you sign').wait_for()
    assert page.locator('form figcaption').inner_text() == 'Placeholder-New'
    page.get_by_role('checkbox').check()
    page.get_by_role('button', name='Show it again').click()
    page.get_by_text('Waiting for review').wait_for()
