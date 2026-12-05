"""A series can hold more than its two editions (curated badges, 2026-12), so everything that lists a series' badges
must fit more than two on a phone, in a real browser: the badge page's switcher, "How do these badges differ?", and the
Browse tile.

Renders the real pages through the test client and lays each piece out alone against the BUILT output.css in Chromium,
after the real fonts load. Skips with a reason where Playwright's browser is not installed; CI installs it (see
test_plat_card_layout).
"""
import re
from pathlib import Path

import pytest
from django.urls import reverse

from tests.factories import CuratedBadgeFactory
from tests.engine.test_curated_badges import _play, _stages, crash  # noqa: F401 -- `crash` is a fixture

ROOT = Path(__file__).resolve().parents[2]
CSS = ROOT / 'static' / 'css' / 'output.css'
PHONE = 375
#: The names the owner's own examples use, plus the longest word a curated badge is likely to carry.
NAMES = ['Naughty Dog Trilogy', 'Spin-offs', 'Remastered collection']


def _browser_missing():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return 'playwright not installed'
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return None
    except Exception as exc:  # noqa: BLE001 -- any launch failure means we cannot test
        return f'playwright chromium unavailable ({type(exc).__name__}); run `playwright install chromium`'


_SKIP_REASON = _browser_missing()
pytestmark = [pytest.mark.django_db, pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or '')]


def _measure(tmp_path, html, viewport, script):
    from playwright.sync_api import sync_playwright
    page = tmp_path / 'piece.html'
    page.write_text(
        '<!doctype html><html data-theme="plat-pursuit-dark"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<link rel="stylesheet" href="{CSS.as_uri()}"></head><body class="bg-base-100" style="margin:0;padding:0 16px">'
        f'{html}</body></html>', encoding='utf-8')
    with sync_playwright() as p:
        b = p.chromium.launch()
        try:
            phone = viewport < 768      # a phone's scrollbar takes no width
            pg = b.new_page(viewport={'width': viewport, 'height': 750}, is_mobile=phone, has_touch=phone)
            pg.goto(page.as_uri())
            pg.evaluate("Promise.all([document.fonts.load('800 15px Inter'), document.fonts.load('800 15px \\'Bricolage Grotesque\\'')])"
                        ".then(() => document.fonts.ready)")
            return pg.evaluate(script)
        finally:
            b.close()


def _page(client, crash, count):  # noqa: F811
    """The badge page of a series with `count` live badges: two editions, "Mainline", and more curated ones."""
    for name in NAMES[:count - 3]:
        CuratedBadgeFactory(series=crash['series'], name=name, stages=_stages(crash['series'], 1, 2))
    return client.get(reverse('badge_detail', args=['crash']), headers={'cf-ray': 'test'}).content.decode()


SWITCHER = """() => {
  const top = (e) => Math.round(e.getBoundingClientRect().top);
  const b = [...document.querySelectorAll('.bd2-gbtn')], shelf = document.querySelector('.bd2-groupswitch');
  // A word broken in two: some word's own range sits on more than one line.
  const broken = (e) => { const t = e.firstChild; return [...t.data.matchAll(/[^\\s-]+/g)].filter((m) => {
      const r = document.createRange(); r.setStart(t, m.index); r.setEnd(t, m.index + m[0].length);
      return new Set([...r.getClientRects()].map((x) => Math.round(x.top))).size > 1; }).map((m) => m[0]); };
  const rows = {}; b.forEach((e) => { (rows[top(e)] = rows[top(e)] || []).push(e.getBoundingClientRect()); });
  return {rows: Object.values(rows).map((r) => r.length),
          filled: Object.values(rows).map((r) => Math.round(shelf.getBoundingClientRect().right - r.at(-1).right)),
          broken: b.flatMap((e) => broken(e.querySelector('.bd2-gbtn__name'))),
          spill: b.filter((e) => e.scrollWidth > e.clientWidth + 1).length,
          wide: document.documentElement.scrollWidth};
}"""


@pytest.mark.parametrize('count, phone, desktop', [
    (3, [2, 1], [3]), (5, [2, 2, 1], [5]), (6, [2, 2, 2], [3, 3]),
])
def test_the_switcher_fits_every_badge(client, crash, tmp_path, count, phone, desktop):  # noqa: F811
    switcher = re.search(r'<div class="bd2-groupswitch" role="tablist".*?</div>\s*(?=\{|<div class="pp-edhint-row")',
                         _page(client, crash, count), re.S).group(0)
    tablet = [2, 2] if count == 4 else [3] * (count // 3) + ([count % 3] if count % 3 else [])
    for viewport, rows in ((PHONE, phone), (768, tablet), (1024, tablet), (1280, desktop)):
        got = _measure(tmp_path, switcher, viewport, SWITCHER)
        assert got['rows'] == rows, (viewport, got)
        assert not got['broken'] and not got['spill'] and got['wide'] <= viewport, (viewport, got)
        assert max(got['filled']) <= 8, f'a short row leaves a hole at the end of the shelf: {got}'


def test_my_stats_switcher_fits_them_too(client, crash, tmp_path):  # noqa: F811
    """Its dialog leaves about 290px on a phone."""
    for name in NAMES:
        CuratedBadgeFactory(series=crash['series'], name=name, stages=_stages(crash['series'], 1, 2))
    client.force_login(_play(crash, 1, 3).user)
    html = client.get(reverse('badge_detail', args=['crash']), headers={'cf-ray': 'test'}).content.decode()
    switcher = html[html.index('<div class="bd2-groupswitch bd2ms-switch"'):]
    switcher = switcher[:switcher.index('</button>', switcher.rindex('id="bd2ms-tab-')) + 9] + '</div>'
    got = _measure(tmp_path, f'<div style="width:291px">{switcher}</div>', PHONE, SWITCHER)
    assert got['rows'] == [2, 2, 2] and not got['broken'] and not got['spill'], got


@pytest.mark.parametrize('viewport', [PHONE, 768, 1280])
def test_the_comparison_fits_six_badges_and_scrolls_inside_its_dialog(client, crash, tmp_path, viewport):  # noqa: F811
    html = _page(client, crash, 6)
    modal = html[html.index('<div class="pp-detail-modal pp-howto" id="badge-compare"'):]
    modal = modal[:modal.index('<script>')].replace('id="badge-compare" hidden', 'id="badge-compare"')
    got = _measure(tmp_path, modal, viewport, """() => {
      const d = document.querySelector('.bd-cmp__dialog').getBoundingClientRect(), s = document.querySelector('.bd-cmp__scroll');
      s.style.maxHeight = '180px'; s.scrollTop = 9999;         // four stages would fit; a real series scrolls
      const dialog = document.querySelector('.bd-cmp__dialog');
      return {scrolled: s.scrollTop, escaped: dialog.scrollHeight - dialog.clientHeight,
              corner: getComputedStyle(document.querySelector('.bd-cmp__corner')).display, wide: document.documentElement.scrollWidth, bottom: d.bottom, sideways: s.scrollWidth - s.clientWidth,
              marks: new Set([...document.querySelectorAll('tbody tr:first-child td')].map((e) => Math.round(e.getBoundingClientRect().top))).size,
              head: document.querySelector('.bd-cmp thead').getBoundingClientRect().top - s.getBoundingClientRect().top};
    }""")
    assert got['wide'] <= viewport and got['bottom'] <= 750 and got['sideways'] <= 0 and got['marks'] == 1, got
    # The marks' screen-reader words must scroll with the list: hung off the dialog, they let a screen reader's cursor
    # scroll the whole dialog away. And the Stage head stays in the table, or every mark is read under the next badge.
    assert got['escaped'] <= 0 and got['corner'] != 'none', got
    assert got['scrolled'] > 40 and 0 <= got['head'] <= 2, f'the badge names left with the first row: {got}'


def _browse_tile(client, crash, tmp_path, count, viewport, width):  # noqa: F811
    """The Browse tile of a series with `count` badges, `width` across: badges in each row, broken or touching words."""
    _page(client, crash, count)
    html = client.get(reverse('badges_list')).content.decode()
    groups = html[html.index('<div class="pp-scard__groups">'):]
    groups = groups[:groups.index('</a>', groups.rindex('class="pp-scard__group"')) + 4]
    more = re.search(r'<a class="pp-scard__more".*?</a>', html, re.S)
    more = more.group(0) if more else ''
    return _measure(tmp_path, f'<div class="pp-scard" style="width:{width}px;opacity:1">{groups}</div>{more}</div>', viewport, """() => {
      const box = (e) => { const r = document.createRange(); r.selectNodeContents(e); return r.getBoundingClientRect(); };
      const rows = {}, cells = [...document.querySelectorAll('.pp-scard__group')];
      cells.forEach((e) => { const t = Math.round(e.getBoundingClientRect().top); rows[t] = (rows[t] || 0) + 1; });
      const tile = document.querySelector('.pp-scard').getBoundingClientRect(), gaps = [], broken = [];
      for (const sel of ['.pp-scard__pg', '.pp-scard__grade']) {
        const words = cells.map((c) => c.querySelector(sel));
        words.forEach((e, i) => { if (i && box(e).top < box(words[i - 1]).bottom && box(e).left > box(words[i - 1]).left)
          gaps.push(box(e).left - box(words[i - 1]).right); });
        words.forEach((e) => { const t = e.firstChild; for (const m of t.data.matchAll(/[^\\s-]+/g)) {
          const r = document.createRange(); r.setStart(t, m.index); r.setEnd(t, m.index + m[0].length);
          if (new Set([...r.getClientRects()].map((x) => Math.round(x.top))).size > 1) broken.push(m[0]); } });
      }
      const line = document.querySelector('.pp-scard__more'), more = line && box(line);
      const foot = Math.max(...cells.map((c) => box(c.querySelector('.pp-scard__grade')).bottom));
      const feet = {}; cells.forEach((c) => { const t = Math.round(c.getBoundingClientRect().top);
        (feet[t] = feet[t] || new Set()).add(Math.round(box(c.querySelector('.pp-scard__grade')).top)); });
      return {rows: Object.values(rows), broken, level: Object.values(feet).every((s) => s.size === 1), gap: Math.min(...gaps), height: tile.height, more: more && more.top >= foot - 1 && more.bottom <= tile.bottom,
              sizes: [...new Set(cells.map((c) => [c.querySelector('.pp-med').offsetWidth,
                ...['.pp-scard__pg', '.pp-scard__grade'].map((s) => getComputedStyle(c.querySelector(s)).fontSize)].join()))].join(' | '),
              spill: cells.filter((c) => { const r = c.getBoundingClientRect(); return r.left < tile.left || r.right > tile.right; }).length};
    }""")


def test_a_long_name_does_not_take_a_row_of_the_browse_tile(client, crash, tmp_path):  # noqa: F811
    """Uncapped, one long name was a row by itself on a phone and left every badge around it alone too."""
    assert _browse_tile(client, crash, tmp_path, 4, PHONE, 166)['rows'] == [2, 2]


@pytest.mark.parametrize('viewport, width', [(768, 232), (768, 237), (1024, 239), (1280, 303), (1440, 240), (1610, 291)])
def test_every_browse_tile_is_built_alike(client, crash, tmp_path, monkeypatch, viewport, width):  # noqa: F811
    """Owner, 2026-12-04: a fourth badge wrapped alone and stretched the row, then shrinking the badges to fit made the
    tiles disagree. One row, one badge size, one text size and one height, however many badges and however long their
    names. `width` is the tile's at that screen."""
    tiles = [_browse_tile(client, crash, tmp_path, 3, viewport, width)]             # one-line names only
    crash['series'].group_badges.filter(is_curated=True).update(name='Remastered')   # two long words side by side
    monkeypatch.setitem(globals(), 'NAMES', ['FF VII Compilation'])
    tiles.append(_browse_tile(client, crash, tmp_path, 4, viewport, width))
    monkeypatch.setitem(globals(), 'NAMES', ['Remakes and remasters', 'Handhelds'])  # two more on the same series: six
    tiles.append(_browse_tile(client, crash, tmp_path, 5, viewport, width))
    assert [t['rows'] for t in tiles] == [[3], [4], [4]], tiles
    assert len({(t['height'], t['sizes']) for t in tiles}) == 1, tiles
    for t in tiles:
        assert t['level'] and not t['broken'] and not t['spill'] and t['gap'] >= 1, t
    assert [t['more'] for t in tiles] == [None, None, True], 'the "+2 more" line is inside the tile, clear of the rarities'


def test_rarity_and_community_is_one_short_row_a_badge_on_a_phone(client, crash, tmp_path):  # noqa: F811
    """As cards, a series with five badges put its switcher three screens down."""
    html = _page(client, crash, 6)
    band = html[html.index('<div class="bd2-comm__grid"'):]
    band = band[:band.index('<div class="bd2-groupswitch"')]
    got = _measure(tmp_path, f'<section class="bd2-comm">{band}', PHONE, """() => ({
      heights: [...document.querySelectorAll('.bd2-comm__group')].map((e) => Math.round(e.getBoundingClientRect().height)),
      wide: document.documentElement.scrollWidth})""")
    assert len(got['heights']) == 6 and max(got['heights']) <= 75 and got['wide'] <= PHONE, got
