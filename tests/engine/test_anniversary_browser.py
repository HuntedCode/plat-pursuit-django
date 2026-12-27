"""The anniversary in a real browser, Journey and Trophy List: selection, history, focus, motion, layout, and what gets downloaded.

HERMETIC: there is no server. Playwright hands every request to `Site.answer`, which asks the Django test client (in
this thread and this transaction) for pages, reads /static/ and /media/ from disk, and refuses everything else.

DJANGO WORK HAPPENS IN `outside_the_loop()`. Playwright's sync API keeps an event loop running in this thread, and while
one runs Django keeps a separate set of database connections: a page asked for in the open would not see the test's own
rows, and every one would be a 404.

The clock is `site.now`, patched into `timezone.now` alone. freezegun would also stop the clock Playwright's own event
loop runs on.
"""
import asyncio
import datetime as dt
import mimetypes
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from PIL import Image

from anniversary.models import OPENING, AnniversaryEntry
from tests.anniversary_campaign import AFTER, HANDOVER, make_campaign, release
from tests.factories import ProfileFactory

pytest.importorskip('playwright.sync_api')


def _browser_missing():
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return None
    except Exception as exc:  # noqa: BLE001 -- any launch failure means we cannot measure
        return f'playwright chromium unavailable ({type(exc).__name__}); run `playwright install chromium`'


_SKIP_REASON = _browser_missing()
pytestmark = [pytest.mark.django_db, pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or '')]

ORIGIN = 'http://testserver'
HUB = '/anniversary/2027/'
TROPHIES = f'{HUB}trophies/'
WIDTHS = [320, 375, 768, 1280, 1440]
#: 19 to 23 characters, about as long as a trophy name gets.
LONG_NAMES = {1: 'Placehold Name Alpha', 2: 'Another Sample of Nine', 3: 'Words Kept Whole Always', 4: 'Every Sample Stands',
              5: 'Together With Samples', 6: 'Second to Last Sample', 7: 'Before the Last One', 8: 'The Whole Set at Last'}


@contextmanager
def outside_the_loop():
    loop = asyncio._get_running_loop()
    asyncio._set_running_loop(None)
    try:
        yield
    finally:
        asyncio._set_running_loop(loop)


class Site:
    def __init__(self, media):
        self.client, self.media, self.now = Client(), Path(media), release(7)      # everything out, Journey in front
        self.asked, self.sent, self.broken = [], {}, set()

    def answer(self, route):
        request = route.request
        url = urlsplit(request.url)
        if f'{url.scheme}://{url.netloc}' != ORIGIN:
            return route.abort()
        self.asked.append(url.path)
        if url.path in self.broken:
            return route.fulfill(status=404)
        for prefix, find in (('/static/', finders.find), ('/media/', lambda name: self.media / name)):
            if url.path.startswith(prefix):
                found = find(url.path.removeprefix(prefix))
                if not found or not Path(found).is_file():
                    return route.fulfill(status=404)
                body = Path(found).read_bytes()
                self.sent[url.path] = len(body)
                return route.fulfill(body=body, content_type=mimetypes.guess_type(found)[0] or 'text/plain')
        if request.method != 'GET':
            return route.fulfill(status=204)
        headers = {k: v for k, v in request.headers.items() if k.startswith('hx-')}
        with outside_the_loop():
            response = self.client.get(request.url.removeprefix(ORIGIN), headers=headers)
        kept = {k: v for k, v in response.headers.items() if k.lower() != 'content-security-policy'}
        return route.fulfill(status=response.status_code, headers=kept, body=response.content)

    def images(self):
        return {path for path in self.asked if path.startswith('/media/')}


@pytest.fixture
def site(settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT, settings.MEDIA_URL = str(tmp_path), '/media/'
    settings.STORAGES = {**settings.STORAGES, 'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'}}
    site = Site(tmp_path)
    monkeypatch.setattr('django.utils.timezone.now', lambda: site.now)
    return site


@pytest.fixture
def campaign(site):
    """The whole campaign, with a real picture behind every address. Drawn here at the delivered sizes: what an upload
    becomes is `test_anniversary.py`'s business, and encoding eighteen of them per test is not."""
    rows = make_campaign()
    for entry in rows.values():
        for field, size, colour in (('environment_image', (1600, 900), (40, 90, 140)),
                                    ('environment_small', (800, 450), (40, 90, 140)),
                                    ('trophy_image', (512, 512), (200, 160, 60, 255)),
                                    ('trophy_small', (192, 192), (200, 160, 60, 255))):
            if stored := getattr(entry, field):
                path = Path(stored.path)
                path.parent.mkdir(exist_ok=True)
                Image.new('RGBA' if len(colour) == 4 else 'RGB', size, colour).save(path, method=0)
    return rows


@pytest.fixture
def open_page(site):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()

        def _open(path=HUB, width=1280, height=800, **options):
            context = browser.new_context(viewport={'width': width, 'height': height}, service_workers='block', **options)
            context.route('**/*', site.answer)
            context.set_default_timeout(10_000)
            context.set_default_navigation_timeout(45_000)      # the first page in a worker compiles every template
            page = context.new_page()
            page.errors = []
            page.on('pageerror', lambda error: page.errors.append(str(error)))
            page.goto(ORIGIN + path)
            return page
        yield _open
        browser.close()


def _heading(page):
    return page.locator('[data-anniversary-heading]').inner_text()


def _choose(page, n):
    page.locator('.anv-rail > li').nth(n - 1).locator('a').click()
    page.wait_for_function(f"document.querySelector('[data-anniversary-heading]')?.innerText === 'Placeholder heading {n}'")


def _switch_to(page, name):
    page.locator('.anv-switch').get_by_role('link', name=name).click()
    page.wait_for_function(f"document.querySelector('.anv-switch [aria-current]')?.innerText === '{name}'")


def _long_names():
    with outside_the_loop():
        for n, name in LONG_NAMES.items():
            AnniversaryEntry.objects.filter(position=n).update(trophy_name=name)


def _settled(page):
    """Past the entrance, so a measurement is of the resting layout."""
    page.evaluate("Promise.all(document.querySelector('#anniversary-stage').getAnimations({subtree: true})"
                  ".map(a => a.finished.catch(() => {})))")


def test_a_selection_swaps_the_display_without_reloading_the_page(site, campaign, open_page):
    page = open_page()
    page.evaluate('window.stillHere = true')
    _choose(page, 2)
    assert page.evaluate('window.stillHere') is True
    assert page.url == f'{ORIGIN}{HUB}2/'
    assert page.title() == 'Placeholder heading 2 - Platinum Pursuit'
    assert page.locator('#anniversary-stage').count() == 1
    assert page.locator('.anv-tile[aria-current]').count() == 1
    assert 'Placeholder trophy 2' in page.locator('.anv-tile[aria-current]').inner_text()
    assert page.locator('.anv-scene img').get_attribute('alt') == 'Placeholder scene 2'
    assert page.errors == []


def test_the_last_of_two_quick_selections_wins(site, campaign, open_page):
    """The first answer used to replace the stage the second was aimed at: address on 3, display stuck on 2."""
    page = open_page(HUB + '1/')
    page.evaluate("""() => { const links = [...document.querySelectorAll('.anv-rail a')]; links[1].click(); links[2].click(); }""")
    page.wait_for_url(f'{ORIGIN}{HUB}3/')
    page.wait_for_function("document.querySelector('[data-anniversary-heading]').innerText === 'Placeholder heading 3'")
    page.wait_for_timeout(300)
    assert _heading(page) == 'Placeholder heading 3' and page.url == f'{ORIGIN}{HUB}3/'
    assert page.evaluate("document.activeElement.innerText") == 'Placeholder heading 3'


def test_back_and_forward_walk_the_selections(site, campaign, open_page):
    page = open_page(HUB + '1/')
    _choose(page, 3)
    _choose(page, 5)
    for step, n in ((page.go_back, 3), (page.go_back, 1), (page.go_forward, 3)):
        step()
        page.wait_for_function(f"document.querySelector('[data-anniversary-heading]')?.innerText === 'Placeholder heading {n}'")
        assert page.url == f'{ORIGIN}{HUB}{n}/'
        assert page.locator('nav.pp-nav, header').count() >= 1, 'history restored the fragment without the page around it'


def test_the_whole_story_can_be_read_without_javascript(site, campaign, open_page):
    page = open_page(java_script_enabled=False)
    assert _heading(page) == 'Placeholder heading 7'
    page.locator('.anv-rail a').nth(1).click()
    assert page.url == f'{ORIGIN}{HUB}2/' and _heading(page) == 'Placeholder heading 2'
    page.locator('.anv-timeline__head a').click()
    assert page.url == f'{ORIGIN}{HUB}opening/' and _heading(page) == 'Placeholder heading 0'
    page.locator('.anv-rail a').nth(6).click()
    page.locator('.anv-plat').click()
    assert page.url == f'{ORIGIN}{HUB}8/' and _heading(page) == 'Placeholder trophy 8'
    page.locator('.anv-switch').get_by_role('link', name='Trophy List').click()
    assert page.url == f'{ORIGIN}{TROPHIES}?chapter=8' and _heading(page) == 'Placeholder collection'
    page.locator('.anv-row').nth(4).click()
    assert page.url == f'{ORIGIN}{HUB}4/'
    page.get_by_role('link', name='Next').click()
    assert page.url == f'{ORIGIN}{HUB}5/'
    page.locator('[data-anniversary-enlarge]').click()
    assert page.url == ORIGIN + campaign[5].environment_image.url, 'the picture itself is the way to see it larger'


def test_the_keyboard_reaches_every_open_trophy_and_lands_on_the_chapter(site, campaign, open_page):
    site.now = release(3)
    page = open_page(HUB + 'opening/')
    page.locator('.anv-rail a').first.focus()
    names = []
    for _ in range(3):
        names.append(page.evaluate('document.activeElement.innerText.trim().split("\\n").pop()'))
        assert page.evaluate("getComputedStyle(document.activeElement).outlineStyle") == 'solid', 'no visible focus'
        page.keyboard.press('Tab')
    assert names == [f'Placeholder trophy {n}' for n in (1, 2, 3)]
    assert page.evaluate("!document.activeElement.closest('.anv-rail')"), 'a locked trophy took focus'
    page.locator('.anv-rail a').nth(1).focus()
    page.keyboard.press('Enter')
    page.wait_for_function("document.activeElement.matches('[data-anniversary-heading]')")
    assert page.evaluate('document.activeElement.innerText') == 'Placeholder heading 2'


def test_loading_the_page_does_not_move_focus(site, campaign, open_page):
    page = open_page()
    page.wait_for_timeout(200)
    assert page.evaluate("document.activeElement === document.body")


def test_reduced_motion_removes_the_transition(site, campaign, open_page):
    still = open_page(reduced_motion='reduce')
    moving = open_page(reduced_motion='no-preference')
    names = "['.anv-scene img', '.anv-story'].map(s => getComputedStyle(document.querySelector(s)).animationName)"
    assert still.evaluate(names) == ['none', 'none']
    assert moving.evaluate(names) == ['anvScene', 'anvWords']


def test_only_what_is_on_the_page_is_downloaded(site, campaign, open_page):
    """No unreleased art, and nothing fetched ahead: the page costs the open scene and the tiles it shows."""
    site.now = release(3)
    page = open_page()
    page.wait_for_load_state('networkidle')
    allowed = {campaign[3].environment_image.url, campaign[3].environment_small.url, campaign[3].trophy_image.url,
               *(campaign[n].trophy_small.url for n in (1, 2, 3))}
    assert site.images() and site.images() <= allowed
    assert not {campaign[3].environment_image.url, campaign[3].environment_small.url} <= site.images(), 'the scene, twice'
    site.asked.clear()
    page.goto(ORIGIN + TROPHIES)
    page.locator('.anv-row').last.scroll_into_view_if_needed()
    page.wait_for_load_state('networkidle')
    assert site.images() <= {campaign[0].environment_small.url, campaign[3].environment_small.url,
                             *(campaign[n].trophy_small.url for n in (1, 2, 3))}


@pytest.mark.parametrize('n', [1, 2, 4, 6, 7, 8])
def test_a_link_held_open_past_a_withdrawal_ends_somewhere_real(site, campaign, open_page, n):
    """The page was open when the founder switched the campaign off. The next press must not do nothing."""
    page = open_page(HUB + '3/')
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=OPENING).update(is_active=False)
    page.locator('.anv-rail a').nth(n - 1).click()
    page.wait_for_url(f'{ORIGIN}{HUB}{n}/')
    page.wait_for_function("!document.querySelector('#anniversary-stage')")


def test_a_picture_that_will_not_load_steps_aside(site, campaign, open_page):
    site.broken = {campaign[2].environment_image.url, campaign[2].environment_small.url}
    page = open_page(HUB + '2/')
    page.wait_for_function("document.querySelector('.anv-scene .anv-missing')")
    assert page.locator('.anv-scene').inner_text() == 'Placeholder scene 2', 'the description went with it'
    assert page.locator('.anv-scene img, .anv-scene a').count() == 0, 'an offer to enlarge a picture that is not there'
    scene = page.locator('.anv-scene').bounding_box()
    assert scene['height'] > 200, 'the display collapsed'
    assert _heading(page) == 'Placeholder heading 2'


@pytest.mark.parametrize('with_cover', [False, True])
def test_a_cover_that_will_not_load_leaves_its_shape_and_its_description(site, campaign, open_page, with_cover):
    if with_cover:
        with outside_the_loop():
            AnniversaryEntry.objects.filter(position=OPENING).update(
                cover_image='anniversary/no.webp', cover_small='anniversary/no-small.webp', cover_alt='Placeholder cover')
    else:
        site.broken = {campaign[0].environment_small.url}
    page = open_page(TROPHIES)
    page.wait_for_function("!document.querySelector('.anv-cover img')")
    assert page.locator('.anv-cover').inner_text() == ('Placeholder cover' if with_cover else 'Placeholder scene 0')
    box = page.locator('.anv-cover').bounding_box()
    assert box['width'] / box['height'] == pytest.approx(3 / 4, rel=0.02)


# ── The two views ─────────────────────────────────────────────────────────────────────────────────────────────

def test_switching_view_keeps_the_chapter_and_back_returns(site, campaign, open_page):
    page = open_page(HUB + '3/')
    page.evaluate('window.stillHere = true')
    _switch_to(page, 'Trophy List')
    assert page.url == f'{ORIGIN}{TROPHIES}?chapter=3' and page.title() == 'Placeholder collection - Platinum Pursuit'
    assert 'Placeholder trophy 3' in page.locator('.anv-row[aria-current]').inner_text()
    assert page.evaluate('document.activeElement.innerText') == 'Placeholder collection'
    _switch_to(page, 'Journey')
    assert page.url == f'{ORIGIN}{HUB}3/' and _heading(page) == 'Placeholder heading 3'
    assert page.evaluate('window.stillHere') is True, 'the page was reloaded'
    page.go_back()
    page.wait_for_function("document.querySelector('.anv-rows')")
    assert page.url == f'{ORIGIN}{TROPHIES}?chapter=3'
    page.go_back()
    page.wait_for_function("document.querySelector('[data-anniversary-heading]')?.innerText === 'Placeholder heading 3'")
    assert page.errors == []


def test_a_row_opens_its_chapter(site, campaign, open_page):
    page = open_page(TROPHIES)
    page.locator('.anv-row').nth(2).focus()
    page.keyboard.press('Enter')
    page.wait_for_function("document.activeElement.innerText === 'Placeholder heading 2'")
    assert page.url == f'{ORIGIN}{HUB}2/'
    assert page.locator('[data-anniversary-heading]').bounding_box()['y'] >= 58, 'the heading is under the site bar'


def test_locked_rows_are_not_links(site, campaign, open_page):
    site.now = release(2)
    page = open_page(TROPHIES)
    assert page.locator('a.anv-row').count() == 2 and page.locator('div.anv-row').count() == 6


def test_the_archive_opens_on_the_list_and_leads_back_to_the_journey(site, campaign, open_page):
    site.now = AFTER
    page = open_page()
    assert page.locator('.anv-row').count() == 8
    _switch_to(page, 'Journey')
    assert page.url == f'{ORIGIN}{HUB}7/' and _heading(page) == 'Placeholder heading 7'


def test_the_finale_arrives_on_a_page_left_open(site, campaign, open_page):
    """Open since the sixth trophy, pressed after the last release: both new trophies are there, together."""
    site.now = release(7) - dt.timedelta(seconds=1)
    page = open_page()
    assert _heading(page) == 'Placeholder heading 6' and page.locator('.anv-rail a').count() == 6
    site.now = release(7)
    _choose(page, 5)
    assert page.locator('.anv-rail a').count() == 8


def test_a_finale_with_half_missing_stays_shut_on_a_page_left_open(site, campaign, open_page):
    """Six, still six at the finale's time, then eight. And the hub changes view on the handover's second."""
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=8).update(body='')
    site.now = release(7)
    page = open_page()
    assert _heading(page) == 'Placeholder heading 6' and page.locator('.anv-rail a').count() == 6
    page.goto(f'{ORIGIN}{TROPHIES}?chapter=7')
    assert page.locator('a.anv-row').count() == 6 and page.locator('div.anv-row').count() == 2
    page.goto(ORIGIN + HUB)
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=8).update(body='Written at last.')
    _choose(page, 5)
    assert page.locator('.anv-rail a').count() == 8
    for now, rows in ((HANDOVER - dt.timedelta(seconds=1), 0), (HANDOVER, 8)):
        site.now = now
        page.goto(ORIGIN + HUB)
        assert page.locator('.anv-row').count() == rows


def test_a_modified_press_is_left_to_the_browser(site, campaign, open_page):
    """htmx takes Ctrl+click on a plain `hx-get` link for itself: the page changed and no tab opened."""
    page = open_page(TROPHIES)
    with page.context.expect_page() as opened:
        page.locator('.anv-row').nth(3).click(modifiers=['ControlOrMeta'])
    opened.value.wait_for_url(f'{ORIGIN}{HUB}3/')
    assert page.url == ORIGIN + TROPHIES and page.locator('.anv-row').count() == 8


def test_pressing_what_is_already_selected_adds_no_history(site, campaign, open_page):
    page = open_page(HUB + '2/')
    _choose(page, 3)
    before = page.evaluate('history.length')
    for link in ('.anv-tile[aria-current]', '.anv-switch [aria-current]'):
        with page.expect_response(lambda response: response.url.endswith('/3/')):
            page.locator(link).click()
        page.wait_for_function("document.activeElement.matches('[data-anniversary-heading]')")
    assert page.evaluate('history.length') == before and page.url == f'{ORIGIN}{HUB}3/'


# ── The enlarged picture ──────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('leave', ['Escape', 'button', 'press'])
def test_the_picture_enlarges_over_the_page_and_gives_focus_back(site, campaign, open_page, leave):
    page = open_page(HUB + '2/', width=1440, height=900)
    page.wait_for_load_state('networkidle')
    site.asked.clear()
    visible = page.evaluate('document.body.getBoundingClientRect().right')      # short of the space kept for a scrollbar
    page.locator('[data-anniversary-enlarge]').focus()
    page.keyboard.press('Enter')
    light = page.locator('dialog.anv-light')
    light.locator('img').wait_for()
    assert page.url == f'{ORIGIN}{HUB}2/'
    assert page.evaluate("document.activeElement.textContent") == 'Close'
    picture, screen = light.locator('img').bounding_box(), light.bounding_box()
    assert (screen['width'], screen['height']) == pytest.approx((visible, 900), abs=1)
    assert picture['x'] >= 0 and picture['x'] + picture['width'] <= visible, 'an edge of the picture is out of sight'
    assert picture['width'] / picture['height'] == pytest.approx(16 / 9, rel=0.01)
    assert picture['width'] > page.locator('.anv-scene img').bounding_box()['width'], 'not an enlargement'
    assert light.locator('img').get_attribute('alt') == 'Placeholder scene 2'
    if leave == 'button':
        light.get_by_role('button', name='Close').click()
    elif leave == 'press':
        page.mouse.click(720, 450)
    else:
        page.keyboard.press('Escape')
    page.wait_for_function("!document.querySelector('dialog.anv-light')")
    assert page.evaluate("document.activeElement.matches('[data-anniversary-enlarge]')"), 'focus was lost'


@pytest.mark.parametrize('width,height', [(1280, 630), (812, 375)])
def test_the_enlarged_picture_keeps_its_shape_on_a_short_screen(site, campaign, open_page, width, height):
    page = open_page(HUB + '2/', width=width, height=height)
    page.locator('[data-anniversary-enlarge]').click()
    page.wait_for_function("document.querySelector('.anv-light img').naturalWidth > 0")
    box = page.locator('.anv-light img').bounding_box()
    assert box['width'] / box['height'] == pytest.approx(16 / 9, rel=0.01) and box['y'] + box['height'] <= height


def test_an_upright_phone_gets_a_taller_picture_to_pan(site, campaign, open_page):
    page = open_page(HUB + '2/', width=375, height=812)
    small = page.locator('.anv-scene img').bounding_box()
    page.locator('[data-anniversary-enlarge]').click()
    page.wait_for_function("document.querySelector('.anv-light img').getBoundingClientRect().height > 100")
    large = page.locator('.anv-light img').bounding_box()
    assert large['height'] > small['height'] * 2.5
    view = page.evaluate("(() => { const v = document.querySelector('.anv-light__view'); return [v.scrollLeft, v.scrollWidth, v.clientWidth]; })()")
    assert view[1] > view[2] and view[0] == pytest.approx((view[1] - view[2]) / 2, abs=2), 'it does not open on the middle'


# ── Layout ────────────────────────────────────────────────────────────────────────────────────────────────────

#: What both views are held to: nothing off the side, nothing too small to read or to press, no word broken in two.
MEASURE = """() => {
    const stage = document.querySelector('#anniversary-stage');
    const words = [...stage.querySelectorAll('*')].filter(e => [...e.childNodes].some(n => n.nodeType === 3 && n.data.trim())
        && e.getBoundingClientRect().width > 1);
    const names = [...stage.querySelectorAll('.anv-tile__name, .anv-row__name')];
    const broken = [], cut = [];
    for (const name of names) {
        if (name.scrollHeight > name.clientHeight + 1 && getComputedStyle(name).overflow !== 'visible') { cut.push(name.innerText); }
        for (const text of [...name.childNodes].filter(n => n.nodeType === 3)) {
            for (const word of text.data.matchAll(/\\S+/g)) {
                const range = document.createRange();
                range.setStart(text, word.index); range.setEnd(text, word.index + word[0].length);
                if (range.getClientRects().length > 1) { broken.push(word[0]); }
            }
        }
    }
    return { page: document.documentElement.scrollWidth, broken, cut, names: names.map(n => n.textContent.trim()),
             type: Math.min(...words.map(e => parseFloat(getComputedStyle(e).fontSize))),
             target: Math.min(...[...stage.querySelectorAll('a')].map(a => a.getBoundingClientRect().height)),
             right: Math.max(...[...stage.querySelectorAll('*')].map(e => e.getBoundingClientRect().right)) }; }"""


@pytest.mark.parametrize('path', [HUB + '2/', HUB + '8/', TROPHIES])
@pytest.mark.parametrize('width', WIDTHS)
def test_everything_fits_and_every_name_is_whole(site, campaign, open_page, width, path):
    _long_names()
    page = open_page(path, width=width)
    _settled(page)
    found = page.evaluate(MEASURE)
    assert found['page'] <= width and found['right'] <= width, found
    assert found['type'] >= 12, f'{found["type"]}px type'
    assert found['target'] >= 44, f'a touch target of {found["target"]}px'
    assert found['broken'] == [] and found['cut'] == [], found
    assert set(found['names']) == set(LONG_NAMES.values())


@pytest.mark.parametrize('path', [HUB, TROPHIES])
@pytest.mark.parametrize('width', [320, 1280])
def test_a_locked_page_fits_too(site, campaign, open_page, width, path):
    site.now = release(0)
    page = open_page(path, width=width)
    _settled(page)
    found = page.evaluate(MEASURE)
    assert found['page'] <= width and found['right'] <= width and found['type'] >= 12 and found['target'] >= 44, found
    assert found['cut'] == []


def test_a_word_with_no_end_never_pushes_the_page_wide(site, campaign, open_page):
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=2).update(trophy_name='Unreasonablylongplaceholdernamewithoutmercy',
                                                           heading='Placeholderheadingwithoutanyspacesatallinit')
        AnniversaryEntry.objects.filter(position=0).update(collection_title='Placeholdercollectionwithoutanyspaces')
    for path in (HUB + '2/', TROPHIES):
        page = open_page(path, width=320)
        assert page.evaluate(MEASURE)['page'] <= 320


@pytest.mark.parametrize('width', WIDTHS)
def test_the_timeline_has_its_shape(site, campaign, open_page, width):
    page = open_page(HUB + '2/', width=width)
    tops = page.evaluate("[...document.querySelectorAll('.anv-rail > li')].map(li => Math.round(li.getBoundingClientRect().top))")
    assert (len(set(tops)), tops.count(tops[0])) == ((2, 4) if width < 768 else (1, 8))


@pytest.mark.parametrize('width,height', [(320, 640), (375, 812), (812, 375), (768, 1024), (1280, 630), (1440, 900), (1920, 1080)])
def test_the_picture_is_whole_and_fits_the_screen(site, campaign, open_page, width, height):
    """Its own shape at every size, and nothing in front of it but the one small mark."""
    page = open_page(HUB + '2/', width=width, height=height)
    _settled(page)
    frame, image = page.locator('.anv-scene__frame').bounding_box(), page.locator('.anv-scene img').bounding_box()
    assert image['width'] / image['height'] == pytest.approx(16 / 9, rel=0.01), 'cropped or letterboxed'
    assert image == pytest.approx(frame, abs=1)
    if height >= 600:
        assert image['y'] + image['height'] <= height, 'the bottom of the picture is off the first screen'
    if width in (320, 375, 768):
        assert image['width'] >= width - 60, 'narrower than it needs to be'
    if width == 1280:
        assert image['height'] >= 440, 'a short laptop shrank the picture to a stamp'


@pytest.mark.parametrize('width,chosen', [(1440, 'environment_image'), (375, 'environment_small')])
def test_the_browser_takes_the_size_it_needs(site, campaign, open_page, width, chosen):
    page = open_page(HUB + '1/', width=width)
    page.wait_for_load_state('networkidle')
    other = {'environment_image': 'environment_small', 'environment_small': 'environment_image'}[chosen]
    assert getattr(campaign[1], chosen).url in site.images()
    assert getattr(campaign[1], other).url not in site.images()


@pytest.mark.parametrize('state', ['anonymous', 'no_psn', 'syncing', 'synced'])
@pytest.mark.parametrize('width', [320, 1280])
def test_the_homepage_card_fits_every_state(site, campaign, open_page, state, width):
    site.now = release(2)
    if state != 'anonymous':
        with outside_the_loop():
            site.client.force_login(ProfileFactory(**{
                'no_psn': {'is_linked': False}, 'syncing': {'is_linked': True, 'sync_status': 'syncing'},
                'synced': {'is_linked': True, 'sync_status': 'synced'}}[state]).user)
    page = open_page('/', width=width)
    card = page.locator('.anv-invite').bounding_box()
    assert card['x'] >= 0 and card['x'] + card['width'] <= width
    button = page.locator('.anv-invite a')
    assert button.bounding_box()['height'] >= 44
    assert button.get_attribute('href') == HUB
