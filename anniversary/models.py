"""The anniversary campaign's content: one table, one row per position.

    0      the opening: the introduction, plus the campaign's own settings (the switch, the collection's title and
           cover, the homepage invitation, the link-preview image). One row holds both because the campaign cannot be
           open without an opening.
    1-7    the editorial trophies, each with its chapter and its own release time.
    8      the Platinum. NO release time, by constraint: it and the final chapter are one release (`campaign.py`). It has
           no chapter either: a closing message, shown with the final chapter's picture.

Content only. Nothing here records a visitor, an account or an award.

ROWS MAY BE SAVED UNFINISHED, because content is staged a piece at a time. `missing()` names what a row still
lacks, and an unfinished row is never released, whatever its release time says. What `clean()`
refuses is a contradiction: switching on without a finished opening, half a link, half a homepage card, a card that
ends before it starts, a cover nobody has described, a Platinum with a release time, or a picture of the wrong shape.
"""
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import MaxValueValidator, URLValidator
from django.db import models
from django.db.models import Q
from django.urls import reverse

from core.whats_new import safe_site_path

from . import images

OPENING = 0
FINAL_CHAPTER = 7
PLATINUM = 8
FINALE = (FINAL_CHAPTER, PLATINUM)      # released together or not at all
CHAPTERS = range(1, FINAL_CHAPTER + 1)
TROPHIES = range(1, PLATINUM + 1)
POSITION_COUNT = PLATINUM + 1

#: What the Trophy List is called until the opening gives it a title and an introduction of its own.
DEFAULT_TITLE = 'Platinum Pursuit Anniversary'
DEFAULT_INTRO = 'Eight community trophies. When one unlocks, it unlocks for everyone.'

#: Each upload field, and what it becomes: (render function, the fields its sizes are written to).
_UPLOADS = {
    'environment_image': (images.environment_sizes, ('environment_image', 'environment_small')),
    'trophy_image': (images.trophy_sizes, ('trophy_image', 'trophy_small')),
    'social_image': (images.social_card, ('social_image',)),
    'cover_image': (images.cover_sizes, ('cover_image', 'cover_small')),
}


def _media_path(instance, filename):
    """A random name that says nothing. A media URL can be opened by anyone who has it, so the name must not be
    guessable, and must not carry the working file's name into public view."""
    extension = 'jpg' if filename.endswith('.jpg') else 'webp'
    return f'anniversary/{uuid4().hex}.{extension}'


def validate_destination(value):
    """A path on this site, or an https address. The same shape check What's New links get, plus the outside world:
    a chapter may point at a discussion elsewhere."""
    if value.startswith('/'):
        if not safe_site_path(value):
            raise ValidationError('That is not a path on this site.')
        return
    URLValidator(schemes=['https'], message='Use a path on this site (/badges/) or a full https:// address.')(value)


class AnniversaryEntry(models.Model):
    class Grade(models.TextChoices):
        BRONZE = 'bronze', 'Bronze'
        SILVER = 'silver', 'Silver'
        GOLD = 'gold', 'Gold'

    POSITIONS = [(OPENING, 'Opening and campaign settings'),
                 *((n, f'Trophy {n}') for n in CHAPTERS),
                 (PLATINUM, 'Platinum')]

    position = models.PositiveSmallIntegerField(
        choices=POSITIONS, unique=True, help_text='Where this sits in the collection. Cannot change once saved.')
    release_at = models.DateTimeField(
        'release time', null=True, blank=True,
        help_text='US Eastern time. Nothing here is public before this moment.')

    # ── The trophy (1 to 8) ──
    trophy_name = models.CharField(max_length=80, blank=True)
    trophy_grade = models.CharField(max_length=6, choices=Grade.choices, blank=True)
    trophy_description = models.CharField(
        max_length=200, blank=True, help_text='One line, the way a trophy describes itself.')
    trophy_image = models.ImageField(
        'trophy artwork', upload_to=_media_path, blank=True,
        help_text='Square, sRGB, 1024 x 1024 and at least 512. A full picture, or an object on a transparent background. '
                  'Shown with softly rounded corners. Stored as 512 and 192 px copies.')
    trophy_small = models.ImageField(upload_to=_media_path, blank=True, editable=False)
    trophy_alt = models.CharField(
        'trophy image description', max_length=200, blank=True,
        help_text='What the artwork shows, for people who cannot see it.')

    # ── The chapter ──
    environment_image = models.ImageField(
        upload_to=_media_path, blank=True,
        help_text='16:9, sRGB, ideally 1920 x 1080 or larger and at least 1600 px wide. Stored as 1600 and 800 px copies.')
    environment_small = models.ImageField(upload_to=_media_path, blank=True, editable=False)
    environment_alt = models.CharField(
        'environment image description', max_length=250, blank=True,
        help_text='What the picture shows, for people who cannot see it.')
    focal_x = models.PositiveSmallIntegerField(
        'focal point, across', default=50, validators=[MaxValueValidator(100)],
        help_text='0 is the left edge, 100 the right. The part of the picture that survives a crop.')
    focal_y = models.PositiveSmallIntegerField(
        'focal point, down', default=50, validators=[MaxValueValidator(100)],
        help_text='0 is the top edge, 100 the bottom.')
    heading = models.CharField(max_length=120, blank=True)
    body = models.TextField(
        'text', blank=True, help_text='Plain text. A blank line starts a new paragraph. HTML is shown as typed.')
    prompt = models.CharField(
        'discussion prompt', max_length=240, blank=True, help_text='Optional. A question to leave readers with.')
    link_url = models.CharField(
        'link', max_length=300, blank=True, validators=[validate_destination],
        help_text='Optional. A path on this site (/badges/) or a full https:// address.')
    link_label = models.CharField(max_length=60, blank=True, help_text='The words on the button.')

    # ── The campaign's own settings (the opening only) ──
    is_active = models.BooleanField(
        'campaign is on', default=False,
        help_text='Off: the pages are unavailable and the homepage shows nothing, whatever the release times say.')
    collection_title = models.CharField(
        max_length=80, blank=True,
        help_text=f'The name of the whole set, public from the opening. Blank: "{DEFAULT_TITLE}".')
    collection_intro = models.CharField(
        'collection introduction', max_length=200, blank=True,
        help_text=f'One line under the title. Blank: "{DEFAULT_INTRO}"')
    cover_image = models.ImageField(
        'cover artwork', upload_to=_media_path, blank=True,
        help_text='Optional. 3:4 portrait, sRGB, ideally 1200 x 1600 and at least 900 px wide. Public from the opening, so '
                  'keep it free of spoilers. Without one, the opening\'s picture is cropped around its focal point.')
    cover_small = models.ImageField(upload_to=_media_path, blank=True, editable=False)
    cover_alt = models.CharField(
        'cover description', max_length=250, blank=True,
        help_text='What the cover shows, for people who cannot see it.')
    invitation_title = models.CharField(
        max_length=80, blank=True, help_text='Homepage card. Leave blank for no homepage card.')
    invitation_text = models.CharField(max_length=200, blank=True)
    invitation_label = models.CharField(
        'invitation button', max_length=40, blank=True, help_text='The words on the button.')
    invitation_ends_at = models.DateTimeField(
        'invitation ends', null=True, blank=True,
        help_text='US Eastern time. The homepage card shows from the opening until this moment.')
    social_image = models.ImageField(
        'link preview image', upload_to=_media_path, blank=True,
        help_text='16:9, at least 1200 px wide. Used for every anniversary link, so keep it free of spoilers.')

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position']
        verbose_name = 'anniversary entry'
        verbose_name_plural = 'anniversary entries'
        constraints = [
            models.CheckConstraint(condition=Q(position__lte=PLATINUM), name='anniversary_position_in_range'),
            models.CheckConstraint(condition=~Q(position=PLATINUM) | Q(release_at__isnull=True),
                                   name='anniversary_platinum_has_no_release'),
        ]

    def __str__(self):
        return self.get_position_display()

    def get_absolute_url(self):
        if self.position == OPENING:
            return reverse('anniversary_opening')
        return reverse('anniversary_chapter', args=[self.position])

    @property
    def grade(self):
        return 'platinum' if self.position == PLATINUM else self.trophy_grade

    @property
    def grade_label(self):
        return self.grade.capitalize()

    @property
    def title(self):
        """What the page about this entry is called. The Platinum has no chapter, so it goes by its trophy's name."""
        return self.trophy_name if self.position == PLATINUM else self.heading

    def missing(self):
        """What this entry still needs before it can be public, in the words the admin uses. [] when finished.

        The collection's title, introduction and cover are not here: each has a fallback, so none can hold up a release.
        """
        needs = {'body': 'text'}
        if self.position != PLATINUM:      # it has no chapter of its own
            needs = {'heading': 'heading', **needs, 'release_at': 'release time',
                     'environment_image': 'environment image'}
        if self.position != OPENING:
            needs |= {'trophy_name': 'trophy name', 'trophy_description': 'trophy description',
                      'trophy_image': 'trophy artwork'}
        if self.position in CHAPTERS:
            needs['trophy_grade'] = 'trophy grade'
        if self.environment_image:
            needs['environment_alt'] = 'environment image description'
        if self.trophy_image:
            needs['trophy_alt'] = 'trophy artwork description'
        return [label for field, label in needs.items() if not getattr(self, field)]

    # ── Validation and images ──

    def clean(self):
        errors = {}
        if self.position == PLATINUM and self.release_at:
            errors['release_at'] = 'The Platinum unlocks with the seventh trophy, so it has no release time.'
        if bool(self.link_url) != bool(self.link_label):
            errors['link_label'] = 'A link needs both an address and a label.'
        if self.position == OPENING:
            if self.is_active and self.missing():
                errors['is_active'] = f'The opening is not finished. Still needed: {", ".join(self.missing())}.'
            if self.invitation_title and not (self.invitation_label and self.invitation_ends_at):
                errors['invitation_title'] = 'A homepage card needs a button label and an end time.'
            if self.cover_image and not self.cover_alt:
                errors['cover_alt'] = 'Describe the cover, for people who cannot see it.'
            if self.release_at and self.invitation_ends_at and self.invitation_ends_at <= self.release_at:
                errors['invitation_ends_at'] = 'The homepage card would end before the opening releases, so never show.'
        self._rendered = {}
        for field in self._new_uploads():
            try:
                self._rendered[field] = self._render(field)
            except ValidationError as exc:
                errors[field] = exc.messages
        if errors:
            raise ValidationError(errors)

    def _new_uploads(self):
        """The upload fields holding a file that is not in storage yet."""
        return [name for name in _UPLOADS if getattr(self, name) and not getattr(self, name)._committed]

    def _render(self, field):
        render, _ = _UPLOADS[field]
        rendered = render(getattr(self, field).file)
        return rendered if isinstance(rendered, tuple) else (rendered,)

    def save(self, *args, **kwargs):
        """Swap each new upload for its re-encoded sizes, so the upload itself never reaches storage."""
        rendered = getattr(self, '_rendered', {})
        self._rendered = {}
        for field in self._new_uploads():
            sizes = rendered.get(field) or self._render(field)
            for target, data in zip(_UPLOADS[field][1], sizes):
                setattr(self, target, ContentFile(data, name='.jpg' if field == 'social_image' else '.webp'))
        for field, (_, targets) in _UPLOADS.items():
            if not getattr(self, field):
                for target in targets:
                    setattr(self, target, '')
        super().save(*args, **kwargs)
