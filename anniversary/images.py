"""Turning an upload into the only files the campaign ever stores.

THE UPLOAD ITSELF IS NEVER STORED. Media is served from guessable-by-nobody but readable-by-anybody URLs, so an
original sitting beside its display copies would carry the artist's metadata and the working file's name into a
public place. Each upload is decoded, checked, and re-encoded into two WebP sizes (or one JPEG for the social
card), which drops EXIF, XMP and comments, and `models._media_path` gives every file a random name.

Nothing here touches storage: bytes in, bytes out, and a `ValidationError` the admin can show.
"""
from io import BytesIO

from django.core.exceptions import ValidationError
from PIL import Image, ImageOps

from trophies.image_utils import ALLOWED_FORMATS_TEXT, PROCESSING_FAILED_MESSAGE, open_upload

#: Refused before decoding. A 3840 x 2160 PNG master fits; a layered export does not belong here.
MAX_UPLOAD_MB = 25

#: 16:9, with room for an export that is a pixel or two out.
LANDSCAPE = 16 / 9
#: 3:4, the shape of every game cover on the site.
PORTRAIT = 3 / 4
RATIO_TOLERANCE = 0.02

ENVIRONMENT_WIDTHS = (1600, 800)
TROPHY_WIDTHS = (512, 192)
SOCIAL_WIDTH = 1200
COVER_WIDTHS = (600, 300)
#: Above the larger copy, so a cover is always scaled down to it and never up.
COVER_MIN_WIDTH = 900

#: Bytes each delivered size aims for. A target, not a promise: see `_encode`.
BUDGETS = {1600: 250_000, 800: 90_000, 512: 50_000, 192: 15_000, SOCIAL_WIDTH: 300_000, 600: 110_000, 300: 40_000}

#: Tried in order until one meets the budget. The last is the floor: very busy art goes over budget rather than
#: below the quality where a painted sky starts to band.
QUALITY_LADDER = (84, 78, 72, 66)

#: WebP effort, 0 to 6. At 6 a detailed transparent trophy takes seconds per attempt, long enough for a save to hit the
#: web server's request timeout; 4 takes a fraction of a second and costs about 4% more bytes.
WEBP_METHOD = 4


def _open(upload):
    """The upload, decoded, upright and with its real transparency. ValidationError if it is not an image we take."""
    if upload.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValidationError(f'That file is over {MAX_UPLOAD_MB} MB. Export a smaller one.')
    try:
        upload.seek(0)
        img = ImageOps.exif_transpose(open_upload(upload))
        img.load()
        return img.convert('RGBA')
    except Exception as exc:
        raise ValidationError(f'{PROCESSING_FAILED_MESSAGE} Accepted: {ALLOWED_FORMATS_TEXT}.') from exc


def _encode(img, width, fmt='WEBP'):
    """`img` at `width`, at the best quality on the ladder that meets the size's budget."""
    sized = img.resize((width, round(img.height * width / img.width)), Image.Resampling.LANCZOS)
    sized.info = {}  # Pillow would otherwise carry some of the source's metadata into the copy
    for quality in QUALITY_LADDER:
        out = BytesIO()
        sized.save(out, format=fmt, quality=quality, **({'method': WEBP_METHOD} if fmt == 'WEBP' else {'optimize': True}))
        if out.tell() <= BUDGETS[width]:
            break
    return out.getvalue()


def _require(img, min_width, ratio, like):
    if img.width < min_width:
        raise ValidationError(f'That image is {img.width} px wide. It needs at least {min_width} px.')
    if abs(img.width / img.height - ratio) > ratio * RATIO_TOLERANCE:
        raise ValidationError(f'That image is {img.width} x {img.height}. It needs to be {like}.')


def _require_landscape(img, min_width):
    _require(img, min_width, LANDSCAPE, '16:9, like 1920 x 1080')


def environment_sizes(upload):
    """(large, small) WebP bytes of a 16:9 environment image."""
    img = _open(upload)
    _require_landscape(img, ENVIRONMENT_WIDTHS[0])
    return tuple(_encode(img.convert('RGB'), width) for width in ENVIRONMENT_WIDTHS)


def trophy_sizes(upload):
    """(large, small) WebP bytes of a square trophy, transparency kept."""
    img = _open(upload)
    if img.width != img.height:
        raise ValidationError(f'That image is {img.width} x {img.height}. Trophy artwork needs to be square.')
    if img.width < TROPHY_WIDTHS[0]:
        raise ValidationError(f'That image is {img.width} px wide. It needs at least {TROPHY_WIDTHS[0]} px.')
    if img.getchannel('A').getextrema()[0] == 255:
        raise ValidationError('That image has no transparency. Export the trophy as a PNG on a transparent background.')
    return tuple(_encode(img, width) for width in TROPHY_WIDTHS)


def cover_sizes(upload):
    """(large, small) WebP bytes of a 3:4 cover."""
    img = _open(upload)
    _require(img, COVER_MIN_WIDTH, PORTRAIT, '3:4, like 1200 x 1600')
    return tuple(_encode(img.convert('RGB'), width) for width in COVER_WIDTHS)


def social_card(upload):
    """JPEG bytes for link previews. JPEG, not WebP: some of the sites that unfurl a link still cannot draw WebP."""
    img = _open(upload)
    _require_landscape(img, SOCIAL_WIDTH)
    return _encode(img.convert('RGB'), SOCIAL_WIDTH, fmt='JPEG')
