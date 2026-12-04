"""The sign-in form sends once (`data-submit-once` in static/js/auth-forms.js), in a real browser.

WHY A BROWSER: the repo has no JS runner, and a source read cannot prove that a second press is refused or that the
button comes back. This loads the REAL auth-forms.js. The server's half of the same fix is in
test_odds_and_ends_review.py.

Skips with a reason where Playwright's browser is not installed; CI installs it (see test_plat_card_layout).
"""
from pathlib import Path

import pytest

pytest.importorskip('playwright.sync_api')

ROOT = Path(__file__).resolve().parents[2]


def _browser_missing():
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return None
    except Exception as exc:  # noqa: BLE001 -- any launch failure means we cannot measure
        return f'playwright chromium unavailable ({type(exc).__name__}); run `playwright install chromium`'


_SKIP_REASON = _browser_missing()
pytestmark = pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or '')

AUTH_FORMS = (ROOT / 'static/js/auth-forms.js').read_text(encoding='utf-8')
FORM = ('<form method="post" data-submit-once="Signing in..."><input name="login" required>'
        '<button type="submit">Sign in</button></form>')
# Counts the submits the form let through, and stops each one here so the page stays to be looked at.
COUNT = """window.sent = 0;
window.addEventListener('submit', e => { if (!e.defaultPrevented) window.sent += 1; e.preventDefault(); });"""


@pytest.fixture
def page(tmp_path):
    from playwright.sync_api import sync_playwright
    path = tmp_path / 'sign-in.html'
    path.write_text(f'<!doctype html><body>{FORM}<script>{AUTH_FORMS}\n{COUNT}</script></body>', encoding='utf-8')
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.clock.install()
        page.goto(path.as_uri())
        yield page
        browser.close()


def _press(page):
    page.evaluate("document.querySelector('button').click()")


def _state(page):
    return page.evaluate("""() => { const b = document.querySelector('button');
        return [window.sent, b.textContent, b.getAttribute('aria-disabled')]; }""")


def test_a_second_press_is_not_sent(page):
    page.fill('input', 'hunter@example.com')
    _press(page)
    _press(page)

    assert _state(page) == [1, 'Signing in...', 'true']


def test_a_form_the_browser_refuses_does_not_lock_the_button(page):
    _press(page)  # the required field is empty

    assert _state(page) == [0, 'Sign in', None]


def test_the_button_comes_back_when_the_load_never_finishes(page):
    page.fill('input', 'hunter@example.com')
    _press(page)
    page.clock.run_for(10_100)
    assert _state(page) == [1, 'Sign in', None]

    _press(page)
    assert _state(page)[0] == 2, 'a released button must send again'


def test_the_button_comes_back_when_back_restores_the_page(page):
    page.fill('input', 'hunter@example.com')
    _press(page)
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")

    assert _state(page) == [1, 'Sign in', None]
