"""A finished anniversary campaign made of obvious placeholders, for the anniversary tests.

NOTHING HERE IS, OR MAY BECOME, REAL CAMPAIGN CONTENT. This repository is public and the campaign is a surprise: the
words are filler, the art is flat colour, and the dates are in 2032.

Every entry's words carry its position ("Placeholder heading 3"), which is what lets the confidentiality tests search
a page for anything belonging to a trophy that is still locked. The collection's title is public from the opening and
carries no number.
"""
import datetime as dt
from io import BytesIO
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image, ImageDraw

from anniversary.models import CHAPTERS, OPENING, PLATINUM, AnniversaryEntry

EASTERN = ZoneInfo('America/New_York')
GRADES = {1: 'silver', 2: 'bronze', 3: 'gold', 4: 'bronze', 5: 'bronze', 6: 'silver', 7: 'gold'}      # only the last is a rule


def release(position):
    """When `position` goes public: the opening on 12 March 2032 at 14:00 Eastern, then one trophy a day."""
    return dt.datetime(2032, 3, 12 + position, 14, tzinfo=EASTERN)


HANDOVER = release(7) + dt.timedelta(days=1)      # the hub changes to the Trophy List, a full day after the finale
INVITATION_ENDS = HANDOVER
AFTER = dt.datetime(2032, 6, 1, tzinfo=EASTERN)
SECOND = dt.timedelta(seconds=1)


def upload(size=(1600, 900), colour=(40, 90, 140), name='secret-working-title.png', fmt='PNG', **save):
    out = BytesIO()
    Image.new('RGB', size, colour).save(out, format=fmt, **save)
    return SimpleUploadedFile(name, out.getvalue())


def trophy_upload(size=512, colour=(200, 160, 60, 255), name='secret-trophy-title.png'):
    """A coloured disc on a transparent square."""
    img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((size // 8, size // 8, size * 7 // 8, size * 7 // 8), fill=colour)
    out = BytesIO()
    img.save(out, format='PNG')
    return SimpleUploadedFile(name, out.getvalue())


def detailed_trophy_upload(size=1024):
    """A full picture: soft light, texture and hard edges from corner to corner, with no transparency at all."""
    light = Image.merge('RGB', [Image.radial_gradient('L').rotate(turn).resize((size, size)) for turn in (0, 90, 180)])
    grain = Image.effect_noise((size // 8, size // 8), 40).resize((size, size)).convert('RGB')
    img = Image.blend(light, grain, 0.25)
    draw = ImageDraw.Draw(img)
    for n in range(24):
        left = n * size // 24
        draw.polygon([(left, size), (left + size // 40, size - size // (3 + n % 5)), (left + size // 20, size)], fill=(20 + n * 6, 60, 90))
    out = BytesIO()
    img.save(out, format='PNG')
    return SimpleUploadedFile('secret-full-picture.png', out.getvalue())


def make_entry(position, images=True, **overrides):
    """One finished entry. `images=False` names files that do not exist, which is plenty for a test that only reads
    markup and saves encoding eighteen pictures."""
    fields = {'position': position, 'heading': f'Placeholder heading {position}',
              'body': f'Placeholder body {position}.\n\nSecond paragraph {position}.'}
    if position == PLATINUM:
        del fields['heading']
    else:
        fields |= {'release_at': release(position), 'environment_alt': f'Placeholder scene {position}'}
    if position != OPENING:
        fields |= {'trophy_name': f'Placeholder trophy {position}', 'trophy_alt': f'Placeholder art {position}',
                   'trophy_description': f'Placeholder description {position}'}
    if position in CHAPTERS:
        fields['trophy_grade'] = GRADES[position]
    if position == OPENING:
        fields |= {'collection_title': 'Placeholder collection', 'collection_intro': 'Placeholder collection line.',
                   'is_active': True, 'invitation_title': 'Placeholder invitation', 'invitation_label': 'Take a look',
                   'invitation_text': 'Placeholder invitation text.', 'invitation_ends_at': INVITATION_ENDS}
    entry = AnniversaryEntry(**(fields | overrides))
    if images:
        shade = 40 + position * 20
        if position != PLATINUM and 'environment_image' not in overrides:
            entry.environment_image = upload(colour=(shade, 90, 200 - shade))
        if position != OPENING and 'trophy_image' not in overrides:
            entry.trophy_image = trophy_upload(colour=(200, shade, 80, 255))
        entry.save()
        return entry
    entry.save()
    named = {}
    if position != PLATINUM and 'environment_image' not in overrides:
        named |= {'environment_image': f'anniversary/scene-{position}.webp',
                  'environment_small': f'anniversary/scene-small-{position}.webp'}
    if position != OPENING and 'trophy_image' not in overrides:
        named |= {'trophy_image': f'anniversary/art-{position}.webp', 'trophy_small': f'anniversary/art-small-{position}.webp'}
    AnniversaryEntry.objects.filter(pk=entry.pk).update(**named)
    entry.refresh_from_db()
    return entry


def make_campaign(images=False, **opening):
    """All nine entries, keyed by position."""
    rows = {n: make_entry(n, images=images, **(opening if n == OPENING else {})) for n, _ in AnniversaryEntry.POSITIONS}
    rows[OPENING].save()      # `images=False` names its files behind the model's back, so this is the first save of a whole set
    return rows


def change(position, **fields):
    """Save one entry the way the admin does: a fresh copy, through `save()`."""
    entry = AnniversaryEntry.objects.get(position=position)
    for name, value in fields.items():
        setattr(entry, name, value)
    entry.save()
    return entry
