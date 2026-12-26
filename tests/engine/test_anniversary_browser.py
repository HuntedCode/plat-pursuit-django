"""The anniversary hub in a real browser: selection, history, focus, motion, layout, and what gets downloaded.

HERMETIC: there is no server. Playwright hands every request to `Site.answer`, which asks the Django test client (in
this thread and this transaction) for pages, reads /static/ and /media/ from disk, and refuses everything else.

DJANGO WORK HAPPENS IN `outside_the_loop()`. Playwright's sync API keeps an event loop running in this thread, and while
one runs Django keeps a separate set of database connections: a page asked for in the open would not see the test's own
rows, and every one would be a 404.

The clock is `site.now`, patched into `timezone.now` alone. freezegun would also stop the clock Playwright's own event
loop runs on.
"""
import asyncio
import mimetypes
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from PIL import Image

from anniversary.models import OPENING, AnniversaryEntry
from tests.anniversary_campaign import AFTER, make_campaign, release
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
WIDTHS = [320, 375, 768, 1280, 1440]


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
        self.client, self.media, self.now = Client(), Path(media), AFTER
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
    assert page.locator('.anv-show__scene img').get_attribute('alt') == 'Placeholder scene 2'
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
    page.get_by_role('link', name='Read the introduction').click()
    assert page.url == f'{ORIGIN}{HUB}opening/' and _heading(page) == 'Placeholder heading 0'
    page.locator('.anv-rail a').nth(6).click()
    page.locator('.anv-plat').click()
    assert page.url == f'{ORIGIN}{HUB}8/' and _heading(page) == 'Placeholder heading 8'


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
    names = "['.anv-show__scene img', '.anv-show__words'].map(s => getComputedStyle(document.querySelector(s)).animationName)"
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
    page.wait_for_function("document.querySelector('.anv-show__scene .anv-missing')")
    assert page.locator('.anv-show__scene').inner_text() == 'Placeholder scene 2', 'the description went with it'
    assert page.locator('.anv-show__scene img').count() == 0
    scene = page.locator('.anv-show__scene').bounding_box()
    assert scene['height'] > 200, 'the display collapsed'
    assert _heading(page) == 'Placeholder heading 2'


# ── Layout ────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('width', WIDTHS)
def test_nothing_overflows_and_the_rail_has_its_shape(site, campaign, open_page, width):
    with outside_the_loop():
        AnniversaryEntry.objects.filter(position=2).update(
            trophy_name='Unreasonablylongplaceholdername without mercy',
            heading='Placeholderheadingwithoutanyspacesatallinit')
    page = open_page(HUB + '2/', width=width)
    _settled(page)
    found = page.evaluate("""() => {
        const box = (s) => document.querySelector(s).getBoundingClientRect();
        const tiles = [...document.querySelectorAll('.anv-rail > li')].map(li => li.getBoundingClientRect());
        const targets = [...document.querySelectorAll('.anv a')].map(a => a.getBoundingClientRect().height);
        return { page: document.documentElement.scrollWidth, rows: new Set(tiles.map(t => Math.round(t.top))).size,
                 inRow: tiles.filter(t => Math.round(t.top) === Math.round(tiles[0].top)).length,
                 right: Math.max(...tiles.map(t => t.right)), scene: box('.anv-show__scene').toJSON(),
                 words: box('.anv-show__words').toJSON(), smallest: Math.min(...targets) }; }""")
    assert found['page'] <= width and found['right'] <= width, found
    assert (found['rows'], found['inRow']) == ((2, 4) if width < 768 else (1, 8)), found
    assert found['smallest'] >= 44, f'a touch target of {found["smallest"]}px'
    scene, words = found['scene'], found['words']
    if width >= 1024:
        assert scene['width'] / (scene['width'] + words['width']) == pytest.approx(0.6, abs=0.02)
        assert words['top'] == pytest.approx(scene['top'], abs=2), 'words are not beside the picture'
    else:
        assert words['top'] >= scene['bottom'] - 1, 'the picture is not above the words'
        assert scene['width'] / scene['height'] == pytest.approx(16 / 9, rel=0.02), 'the landscape shape was lost'


def test_a_short_laptop_shows_the_picture_and_the_words_without_scrolling(site, campaign, open_page):
    page = open_page(width=1280, height=630)
    _settled(page)
    assert page.locator('[data-anniversary-heading]').bounding_box()['y'] < 630
    assert page.locator('.anv-show__scene').bounding_box()['y'] < 400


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


def test_the_picture_meets_longer_words_then_stays_with_them(site, campaign, open_page):
    """Beside a long chapter the picture used to end early and leave a dead block under it."""
    def picture(paragraphs):
        with outside_the_loop():
            AnniversaryEntry.objects.filter(position=2).update(body='\n\n'.join(['Placeholder words. ' * 8] * paragraphs))
        page = open_page(HUB + '2/', width=1280, height=800)
        _settled(page)
        return page, page.locator('.anv-show__scene img').bounding_box(), page.locator('.anv-show__words').bounding_box()

    page, image, words = picture(3)
    assert image['height'] == pytest.approx(words['height'], abs=30), 'a gap under the picture'
    assert image['x'] + image['width'] <= words['x'] + 1, 'the picture covers the words'
    page, image, words = picture(14)
    assert image['height'] <= 800 * 0.66 + 1 < words['height']
    assert image['x'] + image['width'] <= words['x'] + 1, 'the picture covers the words'
    page.evaluate('window.scrollTo({top: 500, behavior: "instant"})')
    assert page.locator('.anv-show__scene img').bounding_box()['y'] == pytest.approx(72, abs=1), 'it scrolled away'
