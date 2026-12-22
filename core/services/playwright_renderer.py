"""
Server-side share card PNG renderer using Playwright (headless Chromium).

Eliminates iOS Safari html2canvas bugs by rendering HTML to PNG on the server.
The same HTML/CSS templates used for preview are rendered here — only the
screenshot step moves server-side.

All images and fonts are embedded as base64 data URIs so Chromium can render
them from set_content() (which runs in about:blank origin with no file:// access).

Playwright runs in a dedicated daemon thread to avoid polluting Django's
event loop (sync_playwright starts an asyncio loop which triggers Django's
SynchronousOnlyOperation guard on subsequent ORM queries).
"""
import io
import re
import base64
import mimetypes
import logging
import concurrent.futures
from pathlib import Path

from django.conf import settings
from PIL import Image

from trophies.image_utils import ALLOWED_IMAGE_FORMATS
from trophies.themes import GRADIENT_THEMES, _clean_css

logger = logging.getLogger(__name__)

# Paths
STATIC_ROOT = Path(settings.STATIC_ROOT) if settings.STATIC_ROOT else Path(settings.BASE_DIR) / 'static'
SHARE_TEMP_DIR = Path(settings.BASE_DIR) / 'share_temp_images'
FONTS_DIR = STATIC_ROOT / 'fonts'

# Uploaded media (badge art, group backdrops) needs the same treatment as /static/. Derived from
# MEDIA_URL rather than hardcoded, and only when it is root-relative: when media is served off a
# bucket, FileField.url is already absolute and the callers cache it as a remote image instead.
MEDIA_ROOT = Path(settings.MEDIA_ROOT) if settings.MEDIA_ROOT else None
_MEDIA_URL = settings.MEDIA_URL or ''
MEDIA_URL_PREFIX = _MEDIA_URL if _MEDIA_URL.startswith('/') else None

# Uploaded art is authored at source resolution (badge art is commonly 850x850) but renders tiny --
# the plat card's medallion is 52px. Embedding at full size cost up to 647 KB of base64 per layer;
# 256 is still ~5x the largest render and cuts that to ~100 KB. Unlike /static/, which is our own
# right-sized assets, media is whatever a contributor uploaded, so it gets a ceiling.
MEDIA_MAX_PX = 256

# Card dimensions
DIMENSIONS = {
    'landscape': (1200, 630),
    'portrait': (1080, 1350),
    'signature': (728, 120),
}

# Playwright runs in a single dedicated thread to keep its asyncio loop
# isolated from Django's request threads. max_workers=1 means exactly one
# thread is created (reused for all renders) and renders are serialized.
_pw_thread_browser = None  # Only accessed from the Playwright thread
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='playwright')

# Cached font faces CSS string (built once per process, fonts never change)
_cached_font_faces = None


def _file_to_data_uri(file_path):
    """Read a local file and return a base64 data URI, or empty string on failure."""
    try:
        p = Path(file_path)
        if not p.exists():
            logger.warning(f"[PLAYWRIGHT] File not found: {file_path}")
            return ''
        data = p.read_bytes()
        mime, _ = mimetypes.guess_type(str(p))
        if not mime:
            ext = p.suffix.lower()
            mime = {
                '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                '.webp': 'image/webp', '.svg': 'image/svg+xml',
                '.ttf': 'font/ttf', '.woff': 'font/woff', '.woff2': 'font/woff2',
            }.get(ext, 'application/octet-stream')
        b64 = base64.b64encode(data).decode('ascii')
        return f'data:{mime};base64,{b64}'
    except Exception:
        logger.exception(f"[PLAYWRIGHT] Failed to read file: {file_path}")
        return ''


def _file_to_data_uri_resized(file_path, max_size=200):
    """
    Read a local image file, resize if larger than max_size, and return
    a base64 data URI. Saves as JPEG (quality 85) for opaque images or
    PNG for images with alpha channel. Falls back to _file_to_data_uri
    on error.
    """
    try:
        p = Path(file_path)
        if not p.exists():
            logger.warning(f"[PLAYWRIGHT] File not found for resize: {file_path}")
            return ''

        # Media includes admin uploads that never passed validate_image, so open with the
        # upload allowlist: any other format (SVG, fonts, BMP, ...) raises and takes the
        # raw-embed fallback below without Pillow ever parsing it.
        img = Image.open(p, formats=ALLOWED_IMAGE_FORMATS)

        # A JPEG variant such as MPO reports its own name; embed it untouched too.
        if img.format not in ALLOWED_IMAGE_FORMATS:
            return _file_to_data_uri(file_path)

        # Resize if either dimension exceeds max_size
        if img.width > max_size or img.height > max_size:
            img.thumbnail((max_size, max_size), Image.LANCZOS)

        buf = io.BytesIO()
        has_alpha = img.mode in ('RGBA', 'LA', 'PA')

        if has_alpha:
            img.save(buf, format='PNG', optimize=True)
            mime = 'image/png'
        else:
            if img.mode not in ('RGB',):
                img = img.convert('RGB')
            img.save(buf, format='JPEG', quality=85, optimize=True)
            mime = 'image/jpeg'

        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        return f'data:{mime};base64,{b64}'

    except Exception:
        logger.warning(f"[PLAYWRIGHT] Failed to resize image: {file_path}", exc_info=True)
        return _file_to_data_uri(file_path)


def _ensure_browser():
    """Lazy-init a persistent Chromium browser. Called ONLY from the Playwright thread."""
    global _pw_thread_browser
    if _pw_thread_browser is not None and _pw_thread_browser.is_connected():
        return _pw_thread_browser

    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    _pw_thread_browser = pw.chromium.launch(
        headless=True,
        args=['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'],
    )
    logger.info("[PLAYWRIGHT] Chromium browser launched in dedicated thread")
    return _pw_thread_browser


def _render_in_thread(full_html, width, height):
    """
    Perform the actual Playwright render. Runs in the dedicated Playwright thread.
    Returns PNG bytes.
    """
    browser = _ensure_browser()
    page = browser.new_page(viewport={'width': width, 'height': height})

    try:
        page.set_content(full_html, wait_until='load')
        # `load` does NOT wait for web fonts. The faces are base64 data: URIs so they decode
        # without a network round trip and have always been ready in practice -- but 'in
        # practice' is doing the work in that sentence, and a card screenshotted mid-swap
        # renders in fallback metrics with no error anywhere. It also has to be true before a
        # card can MEASURE its own text: plat_card fits its title to one line, and measuring
        # against Arial and rendering in Bricolage is exactly the wrong answer, silently.
        #
        # RACED AGAINST A DEADLINE, IN-PAGE, and that is not belt-and-braces. `Frame.evaluate` takes
        # no timeout and `set_default_timeout` does not reach it -- unlike `set_content` above, which
        # is bounded. Every other blocking call in this function is self-limiting, so a wedged render
        # could not previously outlive its own request. This executor is `max_workers=1` and the
        # thread is reused for the process's life, so one unbounded wait here would queue every
        # later card behind it -- plat, profile, recap, grid -- each 500ing at the caller's 30s cap,
        # with no self-healing short of a restart. A wait added for one card's benefit must not be
        # able to take the other three down.
        #
        # 3s is far past any real settling (the faces are data: URIs and `load` has already fired);
        # it exists to bound the impossible case, and rendering in fallback metrics is a far better
        # failure than a permanently wedged renderer.
        page.evaluate(
            'Promise.race(['
            '  document.fonts.ready,'
            '  new Promise(function (r) { setTimeout(r, 3000); })'
            '])'
        )

        # Screenshot the card element (or full page if element not found)
        card = page.query_selector('.share-image-content')
        if card:
            png_bytes = card.screenshot(type='png')
        else:
            png_bytes = page.screenshot(type='png', full_page=False)

        return png_bytes
    finally:
        page.close()


def _resolve_urls(html, resize_images=False, image_max_size=200):
    """
    Convert relative URLs in HTML to inline base64 data URIs.

    Handles:
    - /api/v1/share-temp/<file> -> data:image/...;base64,...
    - /static/<path> -> data:image/...;base64,...
    - data: URIs left unchanged

    When resize_images=True, share-temp images (external game icons/avatars)
    are resized to image_max_size px max dimension and compressed before
    embedding. The default 200 keeps HTML small for cards with many images
    (e.g., A-Z card with 26 game icons goes from ~7MB to ~0.3MB). Cards with
    few images and a large cover slot (like the platinum card, where the
    cover renders at 432px in the PNG) should pass a larger value so the
    cover isn't downscaled below its display size and then upscaled back.
    """
    # Replace /api/v1/share-temp/<filename> with base64 data URIs
    def replace_share_temp(match):
        filename = match.group(1)
        file_path = SHARE_TEMP_DIR / filename
        if resize_images:
            data_uri = _file_to_data_uri_resized(file_path, max_size=image_max_size)
        else:
            data_uri = _file_to_data_uri(file_path)
        return data_uri if data_uri else match.group(0)

    html = re.sub(
        r'/api/v1/share-temp/([a-f0-9]+\.\w+)',
        replace_share_temp,
        html
    )

    # Replace /static/... with base64 data URIs (never resized)
    def replace_static(match):
        return _local_data_uri(STATIC_ROOT, match.group(1)) or match.group(0)

    # The negative lookbehind keeps these passes from matching a path PREFIX inside an absolute URL:
    # "https://cdn.example.com/static/x.png" contains "/static/x.png", and without the guard the
    # substitution would splice a data URI into the middle of it and corrupt the src outright. Only a
    # quote, paren, whitespace or the start of the string can precede a genuine root-relative path.
    root_relative = r'(?<![\w:/.-])'

    html = re.sub(
        root_relative + r'/static/([^\s"\'<>]+)',
        replace_static,
        html
    )

    # ...and /media/ the same way. Uploaded art (a badge's custom image, a platform group's backdrop)
    # comes through FileField.url, which is root-relative whenever media is served locally -- and
    # set_content() runs in an about:blank origin, so a root-relative src has nothing to resolve
    # against and silently renders as nothing. This is why a badge with custom art appeared complete in
    # the browser preview (a real page on the site origin) and lost its subject in the downloaded PNG.
    if MEDIA_ROOT and MEDIA_URL_PREFIX:
        def replace_media(match):
            return _local_data_uri(MEDIA_ROOT, match.group(1), max_size=MEDIA_MAX_PX) or match.group(0)

        html = re.sub(
            root_relative + re.escape(MEDIA_URL_PREFIX) + r'([^\s"\'<>]+)',
            replace_media,
            html
        )

    return html


def _local_data_uri(root, rel_path, max_size=None):
    """Embed a file under `root`, or '' if it is missing or escapes the root.

    The containment check matters because media filenames can originate from user uploads (community
    badge submissions), and this turns a URL from the rendered HTML straight into a filesystem read.

    `max_size` caps the embedded pixel dimensions. Alpha survives it -- the resizer only drops to JPEG
    for images that have none, so a medallion keeps its transparency.
    """
    from urllib.parse import unquote

    candidate = (root / unquote(rel_path)).resolve()
    try:
        candidate.relative_to(Path(root).resolve())
    except ValueError:
        logger.warning("[PLAYWRIGHT] refusing path outside %s: %s", root, rel_path)
        return ''
    if max_size:
        return _file_to_data_uri_resized(candidate, max_size=max_size)
    return _file_to_data_uri(candidate)


def _build_font_faces():
    """Build @font-face CSS rules with base64-embedded fonts. Cached after first call."""
    global _cached_font_faces
    if _cached_font_faces is not None:
        return _cached_font_faces

    font_faces = []
    # A card can only use a typeface listed here -- set_content() runs in an about:blank origin, so
    # nothing loads from disk or the network at render time. Adding a weight means dropping the TTF in
    # static/fonts/ AND adding it to this map. See static/fonts/README.md.
    #
    # The declared family name wins over the file's internal name, which matters for the SemiBold
    # instances: Google Fonts names that file "Bricolage Grotesque SemiBold", and without this mapping
    # it would register as a separate family that no template asks for.
    font_map = {
        # Display -- the --pp-font-display voice, so cards speak in the site's own typeface.
        'BricolageGrotesque-Regular.ttf': ('Bricolage Grotesque', 'normal', '400'),
        'BricolageGrotesque-SemiBold.ttf': ('Bricolage Grotesque', 'normal', '600'),
        'BricolageGrotesque-Bold.ttf': ('Bricolage Grotesque', 'normal', '700'),
        # Body
        'Inter-Regular.ttf': ('Inter', 'normal', '400'),
        'Inter-SemiBold.ttf': ('Inter', 'normal', '600'),
        'Inter-Bold.ttf': ('Inter', 'normal', '700'),
        # Legacy -- the recap card still asks for Poppins.
        'Poppins-Regular.ttf': ('Poppins', 'normal', '400'),
        'Poppins-SemiBold.ttf': ('Poppins', 'normal', '600'),
        'Poppins-Bold.ttf': ('Poppins', 'normal', '700'),
    }

    for filename, (family, style, weight) in font_map.items():
        font_path = FONTS_DIR / filename
        if font_path.exists():
            font_data_uri = _file_to_data_uri(font_path)
            if font_data_uri:
                font_faces.append(f"""
                    @font-face {{
                        font-family: '{family}';
                        src: url('{font_data_uri}') format('truetype');
                        font-style: {style};
                        font-weight: {weight};
                    }}
                """)

    _cached_font_faces = '\n'.join(font_faces)
    return _cached_font_faces


def _get_background_css(theme_key, game_image_path=None, concept_bg_path=None,
                        format_type='landscape'):
    """
    Build CSS background properties for a theme.

    For game art themes, embeds the image as a base64 data URI.
    Returns a CSS string ready to inject into a style block.
    """
    theme = GRADIENT_THEMES.get(theme_key)
    if not theme:
        theme = GRADIENT_THEMES.get('default', {})

    requires_game_image = theme.get('requires_game_image', False)
    game_image_source = theme.get('game_image_source', 'game_image')

    # Portrait cards use top-center positioning so wide game art images
    # show their upper portion (where logos/characters usually are)
    bg_position = 'center top' if format_type == 'portrait' else 'center'

    # All properties need !important to override the template's inline styles
    # (the .share-image-content div has a default background in its style="" attribute)

    # Game art themes need special handling
    if requires_game_image:
        image_path = None
        if game_image_source == 'game_image' and game_image_path:
            image_path = game_image_path
        elif game_image_source == 'concept_bg_url' and concept_bg_path:
            image_path = concept_bg_path

        if image_path:
            data_uri = _file_to_data_uri(image_path)
            if data_uri:
                if game_image_source == 'game_image':
                    # gameArtBlur: blurred, scaled-up game cover
                    css = f"""
                        background: linear-gradient(rgba(0, 0, 0, 0.55), rgba(0, 0, 0, 0.55)), url("{data_uri}") !important;
                        background-size: cover !important;
                        background-position: {bg_position} !important;
                        filter: none;
                    """
                else:
                    # gameArtConceptBg: wide concept art
                    css = f"""
                        background: linear-gradient(rgba(0, 0, 0, 0.45), rgba(0, 0, 0, 0.45)), url("{data_uri}") !important;
                        background-size: cover !important;
                        background-position: {bg_position} !important;
                    """
                return css

    # Standard gradient theme
    styles = [f"background: {_clean_css(theme['background'])} !important"]

    if 'background_size' in theme:
        styles.append(f"background-size: {theme['background_size']} !important")
    if 'background_position' in theme:
        styles.append(f"background-position: {theme['background_position']} !important")
    if 'background_repeat' in theme:
        styles.append(f"background-repeat: {theme['background_repeat']} !important")

    return '; '.join(styles)


def _get_banner_css(theme_key):
    """Build CSS for the platinum banner / recap header element."""
    theme = GRADIENT_THEMES.get(theme_key)
    if not theme:
        theme = GRADIENT_THEMES.get('default', {})

    banner_bg = theme.get('banner_background', '')
    border_color = theme.get('banner_border_color', '#67d1f8')

    return f"background: {banner_bg} !important; border-color: {border_color} !important;"


def _build_full_html(inner_html, width, height, theme_key='default',
                     game_image_path=None, concept_bg_path=None,
                     format_type='landscape', image_max_size=200):
    """
    Wrap card HTML in a full HTML document with embedded fonts, reset, and theme CSS.
    All external resources are inlined as base64 data URIs.
    """
    font_faces = _build_font_faces()
    background_css = _get_background_css(
        theme_key, game_image_path, concept_bg_path, format_type=format_type,
    )
    banner_css = _get_banner_css(theme_key)

    # Convert all relative URLs in the card HTML to base64 data URIs.
    # Resize share-temp images (external game icons) to reduce HTML size.
    resolved_html = _resolve_urls(
        inner_html, resize_images=True, image_max_size=image_max_size,
    )

    # Also resolve any URLs in background CSS (logoBackdrop theme uses /static/images/logo.png)
    # No resize here: background images need full resolution for cover display.
    background_css = _resolve_urls(background_css)

    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        {font_faces}
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            margin: 0;
            padding: 0;
            width: {width}px;
            height: {height}px;
            overflow: hidden;
            font-family: 'Inter', 'Poppins', -apple-system, BlinkMacSystemFont, sans-serif;
        }}
        img {{ display: inline-block; }}

        /* Theme background applied to the card container */
        .share-image-content {{
            {background_css};
            width: {width}px;
            height: {height}px;
        }}

        /* Theme banner styling */
        [data-element="platinum-banner"],
        [data-element="challenge-banner"],
        [data-element="recap-header"] {{
            {banner_css}
        }}
    </style>
</head>
<body>
    {resolved_html}
</body>
</html>"""


def render_png(html, format_type='landscape', theme_key='default',
               game_image_path=None, concept_bg_path=None,
               grid_width=None, grid_height=None, image_max_size=200):
    """
    Render share card HTML to PNG bytes using Playwright.

    All HTML preparation (base64 embedding, theme CSS) runs in the calling thread.
    Only the Playwright browser interaction runs in a dedicated thread to keep
    its asyncio event loop isolated from Django.

    Args:
        html: The inner card HTML (from render_to_string)
        format_type: 'landscape', 'portrait', or 'grid'
        theme_key: Theme key from GRADIENT_THEMES
        game_image_path: Absolute path to game image file (for game art themes)
        concept_bg_path: Absolute path to concept bg file (for game art themes)
        grid_width: Explicit width override (for dynamic grid images)
        grid_height: Explicit height override (for dynamic grid images)
        image_max_size: Max dimension (px) for share-temp images embedded in
            the HTML. Default 200 is sized for cards with many small icons
            (e.g., A-Z challenge with 26 game icons). Cards with a large
            cover slot (e.g., platinum card, cover at 432px) should pass a
            larger value so the cover isn't downscaled and then upscaled
            back during PNG render.

    Returns:
        bytes: PNG image data
    """
    if grid_width and grid_height:
        width, height = int(grid_width), int(grid_height)
    else:
        width, height = DIMENSIONS.get(format_type, DIMENSIONS['landscape'])

    # Build the full HTML document (base64 embedding etc.) in the current thread
    full_html = _build_full_html(
        html, width, height,
        theme_key=theme_key,
        game_image_path=game_image_path,
        concept_bg_path=concept_bg_path,
        format_type=format_type,
        image_max_size=image_max_size,
    )

    # Submit the Playwright render to the dedicated thread and wait for result.
    # This keeps Playwright's asyncio event loop out of Django's request thread.
    future = _executor.submit(_render_in_thread, full_html, width, height)
    png_bytes = future.result(timeout=30)

    logger.info(f"[PLAYWRIGHT] Rendered {format_type} PNG ({len(png_bytes)} bytes)")
    return png_bytes
