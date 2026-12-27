"""What is public right now. Every surface asks this module: `Campaign` for the pages, `invitation` for the homepage
card, which keeps a cached copy of the opening's half of the rule.

THE CLOCK IS THE ONLY SCHEDULER. Release is `release_at <= now`, worked out on the request that asks. There is no
job to run, no deploy to time, and nothing to undo: moving a release time moves the release, in either direction.

A LOCKED TROPHY IS A NUMBER AND A DATE. `Slot.entry` is None until the trophy is public, so a template cannot leak a
name, an image or a description it was never handed. Keep it that way: a public template gets slots, never a `Campaign`,
which holds every row. Only the preview bar is given one. The one other thing said about locked trophies is
`grade_totals`, which counts the set without saying which is which.

THE FINALE IS TWO TROPHIES AND ONE RELEASE. The final chapter and the Platinum open together or not at all, once both are
finished and every earlier chapter is out: the set goes from six to eight, never to seven. `_finale_is_out` answers for
both.
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import dateformat, timezone

from core.previews import previewing

from .models import CHAPTERS, FINAL_CHAPTER, FINALE, OPENING, PLATINUM, TROPHIES, AnniversaryEntry

logger = logging.getLogger(__name__)

#: The campaign's timezone. Stored times are UTC; the admin reads and writes them in this one.
EASTERN = ZoneInfo('America/New_York')

#: The homepage card's cached settings (`invitation`). Saving any entry drops it.
INVITATION_KEY = 'anniversary:invitation'
INVITATION_TTL = 60
_NO_INVITATION = {}

#: `?preview=anniversary`, on the anniversary pages and the homepage. See `previewing_campaign`.
PREVIEW = 'anniversary'

#: One log line an hour for a trophy that is due but unfinished, however many visitors ask.
_OVERDUE_KEY = 'anniversary:overdue:{}'
_OVERDUE_TTL = 3600


@dataclass(frozen=True)
class Slot:
    """One of the eight trophy positions, as a template may see it."""
    position: int
    entry: AnniversaryEntry | None     # None: locked
    at: datetime | None                # when it opens or opened. None: locked with no date to give ("Coming soon")

    def _eastern(self, form):
        return dateformat.format(timezone.localtime(self.at, EASTERN), form)

    @property
    def day(self):
        return self._eastern('M j')

    @property
    def date(self):
        return self._eastern('M j, Y')

    @property
    def time(self):
        """"10 AM ET", or "10:30 AM ET" when there are minutes to give."""
        at = timezone.localtime(self.at, EASTERN)
        return dateformat.format(at, 'g:i A' if at.minute else 'g A') + ' ET'


@dataclass
class Campaign:
    """The campaign as it stands at `now`.

    `preview` is the superusers' view: it ignores the switch, so staged content can be read before it is on.
    """
    now: datetime
    preview: bool = False
    entries: dict[int, AnniversaryEntry] = field(default_factory=dict)

    @classmethod
    def load(cls, now=None, preview=False):
        return cls(now=now or timezone.now(), preview=preview,
                   entries={e.position: e for e in AnniversaryEntry.objects.all()})

    @property
    def opening(self):
        return self.entries.get(OPENING)

    @property
    def is_open(self):
        """Are the pages public at all? Needs the switch on, a finished opening, and its release time reached."""
        opening = self.opening
        return bool(opening and (opening.is_active or self.preview) and self._is_due(opening))

    def _is_due(self, entry):
        return bool(entry and not entry.missing() and entry.release_at <= self.now)

    def released(self, position):
        """The entry at `position` if the public may see it, else None."""
        entry = self.entries.get(position)
        if entry is None or not self.is_open:
            return None
        out = self._finale_is_out if position in FINALE else self._is_due(entry)
        return entry if out else None

    @property
    def _finale_is_out(self):
        """Every chapter finished and due, and the Platinum finished. One answer for both halves of the finale."""
        platinum = self.entries.get(PLATINUM)
        return bool(platinum and not platinum.missing() and all(self._is_due(self.entries.get(n)) for n in CHAPTERS))

    def _release_time(self, position):
        entry = self.entries.get(position)
        return entry.release_at if entry else None

    def _scheduled(self, position):
        """When `position` is due. The finale waits for every chapter, so it is due at the latest of their times."""
        if position in FINALE:
            times = [self._release_time(n) for n in CHAPTERS]
            return max(times) if all(times) else None
        return self._release_time(position)

    def _slot(self, position):
        """A locked trophy whose time has passed gives no date: visitors are told it is coming, not that it is late."""
        entry, at = self.released(position), self._scheduled(position)
        return Slot(position, entry, at if entry or (at and at > self.now) else None)

    @property
    def slots(self):
        return [self._slot(n) for n in TROPHIES]

    @property
    def unlocked(self):
        return sum(1 for slot in self.slots if slot.entry)

    @property
    def featured(self):
        """What the hub opens on: the newest chapter, or the opening before there is one. The Platinum arrives
        alongside the final chapter and is introduced from there, so it is never the one featured."""
        return next(filter(None, (self.released(n) for n in reversed(CHAPTERS))), self.opening)

    @property
    def _archive_starts(self):
        """The same time of day, Eastern, on the day after the finale is due, or None while it has no time. Moving the
        finale moves this, so the final chapter keeps its full day in front."""
        finale = self._scheduled(FINAL_CHAPTER)
        return timezone.localtime(finale, EASTERN) + timedelta(days=1) if finale else None

    @property
    def is_archive(self):
        """Has the hub changed over from the Journey to the finished Trophy List? Only once every trophy is out, so a
        chapter that is running late keeps the Journey in front."""
        return self.unlocked == len(TROPHIES) and self.now >= self._archive_starts

    @property
    def grade_totals(self):
        """[(grade, label, count)] over the whole set, locked trophies included, or [] while any grade is unwritten: a
        total that is about to change is worse than none. Also [] whenever the finale is held back, whatever the reason:
        totals that went missing only when the final chapter was the late one would say so."""
        grades = [self.entries[n].trophy_grade if n in self.entries else '' for n in CHAPTERS]
        if not all(grades) or self._slot(PLATINUM).at is None:
            return []
        order = [('platinum', 'Platinum'), *reversed(AnniversaryEntry.Grade.choices)]
        counts = {'platinum': 1, **{grade: grades.count(grade) for grade in grades}}
        return [(grade, label, counts[grade]) for grade, label in order if grade in counts]

    @property
    def moments(self):
        """The times worth previewing, as (label, the `&at=` for it)."""
        found = [('Opening' if n == OPENING else f'Trophy {n}', self._scheduled(n)) for n in (OPENING, *CHAPTERS)]
        return [(label, timezone.localtime(at, EASTERN).strftime('%Y-%m-%dT%H:%M:%S'))
                for label, at in (*found, ('Archive', self._archive_starts)) if at]

    def _is_overdue(self, position, now):
        """Has the moment `position` was needed passed? The Platinum is needed when the finale is due, and a chapter
        nobody gave a time by the final chapter's: from then on either is holding the finale back."""
        due = self._scheduled(position) if position == PLATINUM else self._release_time(position)
        due = due or self._release_time(FINAL_CHAPTER)
        return bool(due and due <= now)

    def report_overdue(self):
        """Log a trophy whose moment has come but whose content is unfinished. Visitors just see it locked."""
        for n in TROPHIES:
            entry = self.entries.get(n)
            missing = entry.missing() if entry else ['everything']
            if missing and self._is_overdue(n, self.now) and cache.add(_OVERDUE_KEY.format(n), 1, _OVERDUE_TTL):
                logger.error('Anniversary trophy %s is due but unfinished, so it is still locked. Missing: %s.',
                             n, ', '.join(missing))

    def problems(self):
        """What stands between this content and a clean run, as sentences for the admin and the preview bar."""
        found = []
        for position, label in AnniversaryEntry.POSITIONS:
            entry = self.entries.get(position)
            if entry is None:
                found.append(f'{label}: not created yet.')
            elif entry.missing():
                found.append(f'{label}: needs {", ".join(entry.missing())}.')
                if position == PLATINUM and self._is_overdue(position, timezone.now()):
                    found[-1] += (f' It is holding Trophy {FINAL_CHAPTER} back: move that release time to the moment both are '
                                  'ready, because the two open together and are featured for a day from then.')
                elif position in CHAPTERS and entry.release_at and entry.release_at <= timezone.now():
                    found[-1] += (' Its time has passed: move the release time to the moment it is ready, because that is '
                                  'the date visitors will see on it.')
        timed = [e for n, e in sorted(self.entries.items()) if e.release_at]
        for earlier, later in zip(timed, timed[1:]):
            if later.release_at <= earlier.release_at:
                found.append(f'{later} is set to release no later than {earlier}.')
        ends = self.opening.invitation_ends_at if self.opening and self.opening.invitation_title else None
        if ends and self._archive_starts and ends != self._archive_starts:
            card, hub = (dateformat.format(timezone.localtime(at, EASTERN), 'M j, Y, g:i A') for at in (ends, self._archive_starts))
            found.append(f'The homepage card ends {card}, but the hub is due to change to the Trophy List {hub}.')
        return found


def previewing_campaign(request):
    """Whether this request may see unreleased content. SUPERUSERS ONLY, on the founder's decision: the other previews
    on the site open for staff and moderators, and this one must not. Every anniversary surface asks here."""
    return previewing(request, PREVIEW) and request.user.is_superuser


def _invitation_settings():
    """The homepage card's words and window, or {} when there is no card to show. One small query.

    Times are ISO strings because the production cache stores JSON: a datetime goes in and a string comes out.
    """
    opening = AnniversaryEntry.objects.filter(position=OPENING, is_active=True).first()
    if not opening or opening.missing() or not opening.invitation_title or not opening.invitation_ends_at:
        return _NO_INVITATION
    return {
        'title': opening.invitation_title,
        'text': opening.invitation_text,
        'label': opening.invitation_label,
        'starts': opening.release_at.isoformat(),
        'ends': opening.invitation_ends_at.isoformat(),
    }


def invitation():
    """The homepage card to show now, or None. NEVER raises: a broken campaign must not take the homepage with it.

    The settings are cached and the window is checked on every call, so the card goes at its exact end time rather
    than whenever a cache happens to expire.
    """
    try:
        settings = cache.get(INVITATION_KEY)
        if settings is None:
            settings = _invitation_settings()
            cache.set(INVITATION_KEY, settings, INVITATION_TTL)
        if settings and (datetime.fromisoformat(settings['starts']) <= timezone.now()
                         < datetime.fromisoformat(settings['ends'])):
            return settings
    except Exception:
        logger.exception('The anniversary invitation could not be worked out; the homepage is shown without it.')
    return None


@receiver([post_save, post_delete], sender=AnniversaryEntry)
def _drop_cached_invitation(**kwargs):
    """On commit, or a visitor could refill the cache from the old row in between. `robust`: the save has already
    happened, so a cache that is down must not turn it into an error page. The card then ages out by itself."""
    transaction.on_commit(lambda: cache.delete(INVITATION_KEY), robust=True)


def preview_invitation():
    """The card as staged, whatever the switch and the clock say. For the homepage preview."""
    opening = AnniversaryEntry.objects.filter(position=OPENING).first()
    if not opening or not opening.invitation_title:
        return None
    return {'title': opening.invitation_title, 'text': opening.invitation_text, 'label': opening.invitation_label,
            'preview': True}
