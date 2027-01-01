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
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from PIL import Image

from anniversary.models import OPENING, AnniversaryEntry
from tests.anniversary_campaign import AFTER, GRADES, HANDOVER, change, make_campaign, release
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
WIDTHS = [320, 375, 700, 768, 1280, 1440]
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
        if response.status_code == 302:      # Playwright does not bring the second half of a redirect back here
            return route.fulfill(content_type='text/html', body=f'<script>location.replace("{response["Location"]}")</script>')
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
    page.locator('.anv-rail:visible > li').nth(n - 1).locator('a').click()
    page.wait_for_function(f"document.querySelector('[data-anniversary-heading]')?.innerText === 'Placeholder heading {n}'")


def _switch_to(page, name):
    page.locator('.anv-switch').get_by_role('link', name=name).click()
    page.wait_for_function(f"document.querySelector('.anv-switch [aria-current]')?.innerText === '{name}'")


def _long_names():
    with outside_the_loop():
        for n, name in LONG_NAMES.items():
            AnniversaryEntry.objects.filter(position=n).update(trophy_name=name)
        AnniversaryEntry.objects.filter(position__in=(0, 2)).update(prompt='A placeholder question?', link_url='/badges/', link_label='See the badges')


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
    assert page.locator('.anv-tile[aria-current]:visible').count() == 1
    assert 'Placeholder trophy 2' in page.locator('.anv-tile[aria-current]:visible').inner_text()
    assert page.locator('.anv-scene img').get_attribute('alt') == 'Placeholder scene 2'
    assert page.errors == []


def test_the_last_of_two_quick_selections_wins(site, campaign, open_page):
    """The first answer used to replace the stage the second was aimed at: address on 3, display stuck on 2."""
    page = open_page(HUB + '1/')
    page.evaluate("""() => { const links = [...document.querySelectorAll('.anv-rail a')].filter(a => a.offsetParent); links[1].click(); links[2].click(); }""")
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
    page.locator('.anv-rail:visible a').nth(1).click()
    assert page.url == f'{ORIGIN}{HUB}2/' and _heading(page) == 'Placeholder heading 2'
    page.locator('.anv-head:visible a').click()
    assert page.url == f'{ORIGIN}{HUB}opening/' and _heading(page) == 'Placeholder heading 0'
    page.locator('.anv-rail:visible a').nth(6).click()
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
    page.locator('.anv-rail:visible a').first.focus()
    names = []
    for _ in range(3):
        names.append(page.evaluate('document.activeElement.querySelector(".anv-tile__name").innerText'))
        assert page.evaluate("getComputedStyle(document.activeElement).outlineStyle") == 'solid', 'no visible focus'
        page.keyboard.press('Tab')
    assert names == [f'Placeholder trophy {n}' for n in (1, 2, 3)]
    assert page.evaluate("!document.activeElement.closest('.anv-rail')"), 'a locked trophy took focus'
    page.locator('.anv-rail:visible a').nth(1).focus()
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
    scrolling = 'getComputedStyle(document.documentElement).scrollBehavior'
    assert (still.evaluate(scrolling), moving.evaluate(scrolling)) == ('auto', 'smooth')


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
    page.locator('.anv-rail:visible a').nth(n - 1).click()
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
    assert _heading(page) == 'Placeholder heading 6' and page.locator('.anv-rail:visible a').count() == 6
    site.now = release(7)
    _choose(page, 5)
    assert page.locator('.anv-rail:visible a').count() == 8


def test_a_finale_with_half_missing_stays_shut_on_a_page_left_open(site, campaign, open_page):
    """Six, still six at the finale's time, then eight. And the hub changes view on the handover's second."""
    with outside_the_loop():
        change(8, body='')
    site.now = release(7)
    page = open_page()
    assert _heading(page) == 'Placeholder heading 6' and page.locator('.anv-rail:visible a').count() == 6
    page.goto(f'{ORIGIN}{TROPHIES}?chapter=7')
    assert page.locator('a.anv-row').count() == 6 and page.locator('div.anv-row').count() == 2
    page.goto(ORIGIN + HUB)
    with outside_the_loop():
        change(8, body='Written at last.')
    _choose(page, 5)
    assert page.locator('.anv-rail:visible a').count() == 8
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
    for link in ('.anv-tile[aria-current]:visible', '.anv-switch [aria-current]'):
        with page.expect_response(lambda response: response.url.endswith('/3/')):
            page.locator(link).click()
        page.wait_for_function("document.activeElement.matches('[data-anniversary-heading]')")
    assert page.evaluate('history.length') == before and page.url == f'{ORIGIN}{HUB}3/'


# ── The enlarged picture ──────────────────────────────────────────────────────────────────────────────────────

def _enlarge(page):
    page.locator('[data-anniversary-enlarge]').click()
    page.wait_for_function("document.querySelector('.anv-light img')?.naturalWidth > 0")
    return page.locator('dialog.anv-light')


def _view(page):
    """[left, top, how far it can go across, and down]"""
    return page.evaluate("""() => { const v = document.querySelector('.anv-light__view');
        return [v.scrollLeft, v.scrollTop, v.scrollWidth - v.clientWidth, v.scrollHeight - v.clientHeight]; }""")


@pytest.mark.parametrize('leave', ['Escape', 'button', 'beside it'])
def test_the_picture_enlarges_over_the_page_and_gives_focus_back(site, campaign, open_page, leave):
    height = 630 if leave == 'beside it' else 900      # at 900 the picture runs from side to side, with nothing beside it
    page = open_page(HUB + '2/', width=1440, height=height)
    page.wait_for_load_state('networkidle')
    visible = page.evaluate('document.body.getBoundingClientRect().right')      # short of the space kept for a scrollbar
    page.locator('[data-anniversary-enlarge]').focus()
    page.keyboard.press('Enter')
    light = page.locator('dialog.anv-light')
    light.locator('img').wait_for()
    assert page.url == f'{ORIGIN}{HUB}2/'
    assert page.evaluate("document.activeElement.textContent") == 'Zoom in'
    picture, screen = light.locator('img').bounding_box(), light.bounding_box()
    assert (screen['width'], screen['height']) == pytest.approx((visible, height), abs=1)
    assert picture['width'] > page.locator('.anv-scene img').bounding_box()['width'], 'not an enlargement'
    assert light.locator('img').get_attribute('alt') == 'Placeholder scene 2'
    if leave == 'button':
        light.get_by_role('button', name='Close').click()
    elif leave == 'beside it':
        page.mouse.click(40, 300)
    else:
        page.keyboard.press('Escape')
    page.wait_for_function("!document.querySelector('dialog.anv-light')")
    assert page.evaluate("document.activeElement.matches('[data-anniversary-enlarge]')"), 'focus was lost'


@pytest.mark.parametrize('width,height', [(320, 640), (375, 812), (812, 375), (768, 1024), (1280, 630), (1440, 900)])
def test_it_opens_whole_and_zooms_on_request(site, campaign, open_page, width, height):
    page = open_page(HUB + '2/', width=width, height=height)
    light = _enlarge(page)
    whole = light.locator('img').bounding_box()
    assert whole['width'] / whole['height'] == pytest.approx(16 / 9, rel=0.01)
    assert whole['x'] >= 0 and whole['x'] + whole['width'] <= width and whole['y'] + whole['height'] <= height
    assert max(_view(page)[2:]) <= 1, 'part of the picture is out of sight'
    light.get_by_role('button', name='Zoom in').click()
    zoomed = light.locator('img').bounding_box()
    assert zoomed['width'] >= whole['width'] * 1.45 and zoomed['width'] / zoomed['height'] == pytest.approx(16 / 9, rel=0.01)
    left, top, across, down = _view(page)
    assert across > 0 and (left, top) == pytest.approx((across / 2, down / 2), abs=2), 'it does not open on the middle'
    assert min(b.bounding_box()['height'] for b in light.get_by_role('button').all()) >= 44
    light.get_by_role('button', name='Whole picture').click()
    assert light.locator('img').bounding_box() == pytest.approx(whole, abs=1)
    assert page.errors == []


def test_turning_the_phone_fits_the_picture_again(site, campaign, open_page):
    page = open_page(HUB + '2/', width=375, height=812)
    light = _enlarge(page)
    page.set_viewport_size({'width': 812, 'height': 375})
    turned = light.locator('img').bounding_box()
    page.set_viewport_size({'width': 375, 'height': 812})
    assert turned['width'] > 460 and light.locator('img').bounding_box()['width'] <= 375


def test_the_keyboard_can_zoom_and_look_around(site, campaign, open_page):
    page = open_page(HUB + '2/', width=1280, height=630)
    page.locator('[data-anniversary-enlarge]').focus()
    page.keyboard.press('Enter')
    page.wait_for_function("document.querySelector('.anv-light img')?.naturalWidth > 0")
    page.keyboard.press('Enter')
    left, top, *_ = _view(page)
    assert 'arrow keys' in page.locator('.anv-light [role=status]').inner_text()
    for key in ('ArrowRight', 'ArrowDown'):
        page.keyboard.press(key)
    page.wait_for_function(f"(() => {{ const v = document.querySelector('.anv-light__view'); return v.scrollLeft > {left} && v.scrollTop > {top}; }})()")
    page.keyboard.press('Shift+Tab')
    page.keyboard.press('Shift+Tab')
    assert page.evaluate("document.activeElement.textContent") == 'Whole picture'
    page.keyboard.press('Enter')
    assert max(_view(page)[2:]) <= 1


def test_pressing_the_picture_zooms_where_it_was_pressed(site, campaign, open_page):
    page = open_page(HUB + '2/', width=1280, height=630)
    box = _enlarge(page).locator('img').bounding_box()
    page.mouse.click(box['x'] + box['width'] * 0.9, box['y'] + box['height'] * 0.9)
    left, top, across, down = _view(page)
    assert left > across * 0.7 and top > down * 0.7
    page.mouse.click(640, 300)
    assert max(_view(page)[2:]) <= 1


def test_a_phone_fetches_the_larger_picture_only_to_zoom_and_can_do_without_it(site, campaign, open_page):
    large, small = campaign[2].environment_image.url, campaign[2].environment_small.url
    page = open_page(HUB + '2/', width=375, height=812)
    page.wait_for_load_state('networkidle')
    light = _enlarge(page)
    assert small in site.images() and large not in site.images()
    site.broken = {large}
    light.get_by_role('button', name='Zoom in').click()
    page.wait_for_function("(() => { const i = document.querySelector('.anv-light img'); return i && !i.srcset && i.complete && i.naturalWidth > 0; })()")
    assert large in site.images() and light.locator('img').bounding_box()['width'] >= 1200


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
             target: Math.min(...[...stage.querySelectorAll('a')].filter(a => a.offsetParent).map(a => a.getBoundingClientRect().height)),
             right: Math.max(...[...stage.querySelectorAll('*')].map(e => e.getBoundingClientRect().right)) }; }"""


@pytest.mark.parametrize('path', [HUB + 'opening/', HUB + '2/', HUB + '7/', HUB + '8/', TROPHIES])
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


#: The parts of a chapter, from the top, as each kind of screen shows them.
PHONE = ['.anv-mast', '.anv-scene', '.anv-award', '.anv-body', '.anv-prompt', '.anv-plat', '.anv-timeline', '.anv-steps']
WIDE = ['.anv-mast', '.anv-scene', '.anv-timeline', '.anv-award', '.anv-body', '.anv-prompt', '.anv-plat', '.anv-steps']


@pytest.mark.parametrize('width,order', [(320, PHONE), (375, PHONE), (767, PHONE), (768, WIDE), (1280, WIDE)])
@pytest.mark.parametrize('n', [2, 7])
def test_a_chapter_is_seen_read_and_tabbed_in_one_order(site, campaign, open_page, width, order, n):
    """On the screen, to the keyboard and to a screen reader alike. A chapter holds two timelines and only one may exist for any of them."""
    with outside_the_loop():
        change(n, prompt='A placeholder question?', link_url='/badges/', link_label='See the badges')
    page = open_page(f'{HUB}{n}/', width=width)
    _settled(page)
    order = [part for part in order if n == 7 or part != '.anv-plat']
    seen = page.evaluate("""parts => parts.map(part => { const shown = [...document.querySelectorAll('#anniversary-stage ' + part)].filter(e => e.offsetParent);
        const box = shown[0].getBoundingClientRect(); return [shown.length, box.top, box.bottom]; })""", order)
    assert all(count == 1 for count, _, _ in seen), seen
    assert all(above[2] <= below[1] + 1 for above, below in zip(seen, seen[1:])), seen
    page.locator('[data-anniversary-heading]').focus()
    stops = []
    for _ in range(20):
        page.keyboard.press('Tab')
        part = page.evaluate("parts => parts.find(part => document.activeElement.closest('#anniversary-stage ' + part)) || ''", order)
        if not part:
            break
        stops += [part] if part not in stops[-1:] else []
    assert stops == [part for part in order if part not in ('.anv-award', '.anv-body', '.anv-mast')] or stops == [
        part for part in order if part not in ('.anv-award', '.anv-body')], stops
    tree = page.locator('#anniversary-stage').aria_snapshot()
    assert tree.count('navigation "Anniversary trophies"') == 1
    said = [tree.index(words) for words in ('unlocked together' if order[2] == '.anv-timeline' else 'Placeholder body', f'Placeholder body {n}', 'Previous and next')]
    assert said == sorted(said)


def test_choosing_from_the_timeline_on_a_phone_starts_at_the_top_of_the_chapter(site, campaign, open_page):
    """It is below the words there, so the next chapter must not open half read."""
    page = open_page(HUB + '2/', width=375, height=812, reduced_motion='reduce')
    _choose(page, 5)
    page.wait_for_function("document.activeElement.matches('[data-anniversary-heading]')")
    box = page.locator('[data-anniversary-heading]').bounding_box()
    assert 0 <= box['y'] < 400, box
    page.go_back()
    page.wait_for_function("document.querySelector('[data-anniversary-heading]')?.innerText === 'Placeholder heading 2'")


def _luminance(colour):
    parts = [c / 255 / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in colour[:3]]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]


@pytest.mark.parametrize('path', [HUB + 'opening/', HUB + '2/', HUB + '7/', TROPHIES])
@pytest.mark.parametrize('width', [320, 375, 768, 1280])
def test_every_word_stands_out_from_the_light_behind_it(site, campaign, open_page, width, path):
    """4.5 to 1, against the brightest point behind each line as it is really painted: the light is a gradient, so a colour
    that passes at the foot of the page can fail in the middle of it."""
    site.now = release(2) if path != HUB + '7/' else release(7)
    page = open_page(path, width=width)
    _settled(page)
    lines = page.evaluate("""() => { const ink = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
        return [...document.querySelectorAll('#anniversary-stage *')].filter(e => e.offsetParent && !e.closest('.anv-scene, .sr-only, .anv-switch, .pp-cta')
            && [...e.childNodes].some(n => n.nodeType === 3 && n.data.trim())).map(e => { const b = e.getBoundingClientRect();
            ink.clearRect(0, 0, 1, 1); ink.fillStyle = getComputedStyle(e).color; ink.fillRect(0, 0, 1, 1);
            return { words: e.textContent.trim().slice(0, 40), colour: [...ink.getImageData(0, 0, 1, 1).data], box: [b.left, b.top + scrollY, b.right, b.bottom + scrollY] }; })
            .filter(line => line.box[2] - line.box[0] > 2); }""")
    page.add_style_tag(content='#anniversary-stage * { color: transparent !important; text-decoration: none !important; } #anniversary-stage svg { visibility: hidden; }')
    page.evaluate("document.querySelectorAll('body *').forEach(e => { if (['fixed', 'sticky'].includes(getComputedStyle(e).position)) { e.style.visibility = 'hidden'; } })")
    page.wait_for_timeout(300)      # the colours that fade
    ground = Image.open(BytesIO(page.screenshot(full_page=True))).convert('RGB')
    faint = {}
    for line in lines:
        left, top, right, bottom = (round(edge) for edge in line['box'])
        behind = ground.crop((max(left, 0), top, min(right, ground.width), bottom))
        brightest = max(_luminance(colour) for _, colour in behind.getcolors(maxcolors=behind.width * behind.height))
        ratio = (_luminance(line['colour']) + 0.05) / (brightest + 0.05)
        if ratio < 4.5:
            faint[line['words']] = round(ratio, 2)
    assert lines and not faint, faint


@pytest.mark.parametrize('path', [HUB, TROPHIES])
@pytest.mark.parametrize('width', WIDTHS)
def test_a_locked_page_fits_too(site, campaign, open_page, width, path):
    """Its grades included: on one line, inside their own tile or row, and clear of the words around them."""
    site.now = release(0)
    page = open_page(path, width=width)
    _settled(page)
    found = page.evaluate(MEASURE)
    assert found['page'] <= width and found['right'] <= width and found['type'] >= 12 and found['target'] >= 44, found
    assert found['cut'] == [] and found['broken'] == []
    grades = page.evaluate("""() => [...document.querySelectorAll('.anv-tile--locked, .anv-row--locked')].map(slot => {
        const g = slot.querySelector('.anv-grade'), b = g.getBoundingClientRect(), s = slot.getBoundingClientRect();
        const others = [...slot.querySelectorAll('.anv-art, .anv-tile__name, .anv-row__name, .anv-row__desc, .anv-row__when')].map(e => e.getBoundingClientRect());
        return { said: g.innerText.trim(), colour: getComputedStyle(g).color, line: b.height, inside: b.left >= s.left - 0.5 && b.right <= s.right + 0.5 && b.bottom <= s.bottom + 0.5,
                 clear: others.every(o => b.right <= o.left || b.left >= o.right || b.bottom <= o.top + 0.5 || b.top >= o.bottom - 0.5) }; })""")
    said = [g['said'] for g in grades]
    order = [GRADES[n].capitalize() for n in range(1, 8)]
    assert said == ([*order, 'Platinum'] if path == HUB else ['Platinum', *order])
    assert all(g['inside'] and g['clear'] and g['line'] < 24 for g in grades), grades
    assert len({g['colour'] for g in grades}) == 4, 'a grade is not in its own metal'


@pytest.mark.parametrize('width', [375, 1280])
@pytest.mark.parametrize('path', [HUB, TROPHIES])
def test_a_locked_trophy_is_read_out_and_never_a_stop(site, campaign, open_page, width, path):
    """Its number or chapter, that it is locked, when it opens and its grade are there to read. The keyboard passes it by."""
    site.now = release(2)
    page = open_page(path, width=width)
    tree = page.locator('.anv-rail:visible' if path == HUB else '.anv-rows').aria_snapshot()
    said = ' '.join(tree.split())
    assert ('Trophy 4 of 8, locked: opens Mar 16 2 PM ET Bronze' if path == HUB else 'Hidden trophy Bronze Chapter 4 Opens Mar 16, 2 PM ET') in said, tree
    assert page.locator('#anniversary-stage :is(.anv-tile--locked, .anv-row--locked) :is(a, button, [tabindex])').count() == 0
    page.locator('.anv-rail:visible a, a.anv-row').last.focus()
    page.keyboard.press('Tab')
    assert page.evaluate("!document.activeElement.closest('.anv-tile--locked, .anv-row--locked')")


@pytest.mark.parametrize('n', [4, 7, 8])
@pytest.mark.parametrize('width', [375, 1280])
def test_a_direct_link_to_a_locked_trophy_lands_on_the_hub(site, campaign, open_page, width, n):
    site.now = release(3)
    page = open_page(f'{HUB}{n}/', width=width)
    page.wait_for_url(ORIGIN + HUB)
    assert _heading(page) == 'Placeholder heading 3'


def test_a_page_left_open_through_a_withdrawal_and_the_archive(site, campaign, open_page):
    """The finale is put off while somebody is reading it: the next press finds six. It returns, has a full day from
    then, and the hub changes over on that day's last second."""
    page = open_page()
    assert page.locator('.anv-rail:visible a').count() == 8
    site.now = release(7) + dt.timedelta(hours=20)
    with outside_the_loop():
        change(7, body='')
    _choose(page, 5)
    assert page.locator('.anv-rail:visible a').count() == 6 and page.locator('.anv-tile--locked:visible .anv-grade').count() == 2
    back = site.now = release(7) + dt.timedelta(hours=23)
    with outside_the_loop():
        change(7, body='Back.')
    _choose(page, 6)
    _choose(page, 7)
    assert page.locator('.anv-rail:visible a').count() == 8
    for now, rows in ((HANDOVER, 0), (back + dt.timedelta(hours=24, seconds=-1), 0), (back + dt.timedelta(hours=24), 8)):
        site.now = now
        page.goto(ORIGIN + HUB)
        assert page.locator('.anv-row').count() == rows, now
    _switch_to(page, 'Journey')
    assert _heading(page) == 'Placeholder heading 7'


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
    tops = page.evaluate("[...document.querySelectorAll('.anv-rail > li')].filter(li => li.offsetParent).map(li => Math.round(li.getBoundingClientRect().top))")
    assert (len(set(tops)), tops.count(tops[0])) == ((2, 4) if width < 768 else (1, 8))


@pytest.mark.parametrize('width,size', [(320, 56), (375, 56), (768, 56), (1280, 72)])
def test_trophy_art_is_a_rounded_square_of_the_right_size(site, campaign, open_page, width, size):
    """Whatever was uploaded: a full picture is clipped to the corner, and an object stands on the same square."""
    with outside_the_loop():
        Image.new('RGB', (192, 192), (90, 120, 60)).save(campaign[1].trophy_small.path)
        Image.new('RGBA', (192, 192), (200, 160, 60, 90)).save(campaign[2].trophy_small.path)
        paths = [campaign[n].trophy_small.path for n in (1, 2)]
        assert [Image.open(p).mode for p in paths] == ['RGB', 'RGBA']
    site.now = release(3)
    page = open_page(HUB + '2/', width=width)
    _settled(page)      # on a phone the tiles slide in with the story, and a size read on the way is rounded
    found = page.evaluate("""() => [...document.querySelectorAll('.anv-tile .anv-art')].filter(e => e.offsetParent).map(e => { const s = getComputedStyle(e), b = e.getBoundingClientRect(),
        i = e.querySelector('img')?.getBoundingClientRect(); return [b.width, b.height, parseFloat(s.borderTopLeftRadius), s.overflow, i ? i.width : null]; })""")
    assert len(found) == 8
    for w, h, radius, overflow, image in found:
        assert (w, h) == (size, size) and 4 <= radius <= 9 and overflow == 'hidden' and image in (size, None)


@pytest.mark.parametrize('width', [320, 1280])
def test_grade_selection_and_focus_do_not_look_alike(site, campaign, open_page, width):
    page = open_page(HUB + '3/', width=width)
    page.locator('.anv-rail:visible a').nth(1).focus()
    page.keyboard.press('Tab')      # by keyboard, onto the selected one: it must show both at once
    _settled(page)
    look = page.evaluate("""() => { const a = document.activeElement, s = e => getComputedStyle(e);
        return { on: a.getAttribute('aria-current'), focus: [s(a).outlineStyle, s(a).outlineColor], ring: [s(a.querySelector('.anv-art')).outlineStyle, s(a.querySelector('.anv-art')).outlineColor],
                 grade: s(a.querySelector('.anv-grade')).color, rule: s(a.querySelector('.anv-tile__name')).textDecorationLine,
                 other: s(document.querySelector('.anv-tile:not([aria-current]) .anv-art')).outlineColor }; }""")
    assert look['on'] == 'step' and look['focus'] == ['solid', 'rgb(255, 255, 255)'] and look['ring'][0] == 'solid'
    assert len({look['focus'][1], look['ring'][1], look['grade'], look['other']}) == 4, look
    assert look['rule'] == 'underline', 'selection rests on colour alone'
    gaps = page.evaluate("""() => [...document.querySelectorAll('a.anv-tile')].filter(a => a.offsetParent).map(a => a.querySelector('.anv-grade').getBoundingClientRect().top
        - a.querySelector('.anv-tile__name').getBoundingClientRect().bottom)""")
    assert min(gaps) >= 6, 'a name runs into its grade'


@pytest.mark.parametrize('width,height', [(320, 640), (1280, 630)])
def test_the_welcome_follows_the_picture_and_can_be_skipped(site, campaign, open_page, width, height):
    site.now = release(2)
    page = open_page(HUB + 'opening/', width=width, height=height)
    _settled(page)
    scene, welcome, rail = (page.locator(s).bounding_box() for s in ('.anv-scene', '.anv-welcome', '.anv-timeline'))
    assert scene['y'] + scene['height'] <= welcome['y'] and welcome['y'] + welcome['height'] <= rail['y']
    assert scene['y'] + scene['height'] <= height, 'the way past the welcome pushed the picture off the first screen'
    page.get_by_role('link', name='Skip to the trophies').click()
    page.wait_for_function("(() => { const y = document.querySelector('.anv-timeline').getBoundingClientRect().top; return y >= 58 && y < 110; })()")
    page.keyboard.press('Tab')
    assert page.evaluate("document.activeElement.innerText.startsWith('All trophies')"), 'the skip did not take the keyboard with it'


def test_a_selected_row_keeps_its_bar_under_focus(site, campaign, open_page):
    page = open_page(f'{TROPHIES}?chapter=3')
    page.locator('.anv-row').nth(2).focus()
    page.keyboard.press('Tab')
    offset, shadow = page.evaluate("(() => { const s = getComputedStyle(document.activeElement); return [parseFloat(s.outlineOffset), s.boxShadow]; })()")
    assert page.evaluate("document.activeElement.matches('.anv-row[aria-current]')")
    assert offset >= 0 and 'inset' in shadow and '3px 0px 0px 0px' in shadow, 'the focus outline covers the selected bar'


@pytest.mark.parametrize('path', [HUB + 'opening/', HUB + '2/', TROPHIES])
def test_a_view_is_one_surface(site, campaign, open_page, path):
    """Not a stack of cards: one background from its heading to its last line."""
    page = open_page(path)
    assert page.evaluate("[...document.querySelector('#anniversary-stage').children].map(e => e.className)") == ['anv-surface']
    boxed = page.evaluate("""() => [...document.querySelectorAll('.anv-surface > *, .anv-story > .anv-body, .anv-award, .anv-rows > li, .anv-row:not([aria-current])')]
        .filter(e => { const s = getComputedStyle(e); return s.backgroundColor !== 'rgba(0, 0, 0, 0)' || s.backgroundImage !== 'none' || s.boxShadow !== 'none' || s.borderLeftWidth !== '0px'; })
        .map(e => e.className)""")
    assert boxed == []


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
    if width in (320, 375, 768):      # 768 also gives up the page's own margins and the surface's
        assert image['width'] >= width - (60 if width < 768 else 90), 'narrower than it needs to be'
    if width == 1280:
        assert image['height'] >= 440, 'a short laptop shrank the picture to a stamp'


@pytest.mark.parametrize('width,height', [(320, 640), (375, 812), (1280, 630), (1440, 900)])
def test_a_long_heading_does_not_push_the_picture_off_the_first_screen(site, campaign, open_page, width, height):
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=2).update(heading='A Longer Placeholder Heading Written For Chapter Two')
    page = open_page(HUB + '2/', width=width, height=height)
    _settled(page)
    image = page.locator('.anv-scene img').bounding_box()
    assert image['y'] + image['height'] <= height and (width < 1280 or image['height'] >= 440)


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
