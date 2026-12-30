"""What is public right now. Every surface asks this module: `Campaign` for the pages, `invitation` for the homepage
card, which needs the opening's row alone.

NOTHING HERE IS CACHED. Every answer is read from the table, so taking something down is over when the save is.

THE CLOCK IS THE ONLY SCHEDULER. Release is `release_at <= now`, worked out on the request that asks. There is no
job to run, no deploy to time, and nothing to undo: moving a release time moves the release, in either direction.

A LOCKED TROPHY IS A NUMBER, A GRADE AND A DATE. `Slot.entry` is None until the trophy is public, so a template cannot
leak a name, an image or a description it was never handed. Keep it that way: a public template gets slots, never a
`Campaign`, which holds every row. Only the preview bar is given one.

THE FINALE IS TWO TROPHIES AND ONE RELEASE. The final chapter and the Platinum open together or not at all, once both are
finished and every earlier chapter is out: the set goes from six to eight, never to seven. `_finale_is_out` answers for
both.

THE FINALE'S DAY RUNS FROM WHEN IT REALLY OPENS, which is its scheduled time only if everything was ready by then. No
visit can be relied on to notice, so each save works the moment out ahead (`settled_finale`) and keeps it on the opening's
row. Finished early, that is the schedule, and nothing needs to happen at the time.

THE PAGES CHECK A KEPT TIME BEFORE USING IT, AND SO DOES EVERY SAVE (`kept_finale`). Rows can change without it: older code
after a rollback, a row written straight to the table. A time those rows could not have led to gives way to the schedule,
so an unrelated save never starts the day again. The homepage card reads one row and cannot check: the next save of any
entry puts right the time it goes by.
"""
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.forms.utils import from_current_timezone
from django.utils import dateformat, timezone

from core.previews import previewing

from .models import CHAPTERS, FINAL_CHAPTER, FINALE, OPENING, PLATINUM, TROPHIES, AnniversaryEntry, hold_campaign

logger = logging.getLogger(__name__)

#: The campaign's timezone. Stored times are UTC; the admin reads and writes them in this one.
EASTERN = ZoneInfo('America/New_York')

#: `?preview=anniversary`, on the anniversary pages and the homepage. See `previewing_campaign`.
PREVIEW = 'anniversary'

#: One log line an hour for a trophy that is due but unfinished, however many visitors ask.
_OVERDUE_KEY = 'anniversary:overdue:{}'
_OVERDUE_TTL = 3600


def eastern(naive):
    """`naive` as an Eastern time, or None when the clocks changing makes it happen twice or not at all."""
    with timezone.override(EASTERN):
        try:
            return from_current_timezone(naive)
        except ValidationError:
            return None


def handover(finale):
    """When the hub changes to the Trophy List, given when the last two opened: the same time of day, Eastern, a day
    later. In UTC, because two times that share a timezone are compared by the clock on the wall."""
    return (timezone.localtime(finale, EASTERN) + timedelta(days=1)).astimezone(UTC)


@dataclass(frozen=True)
class Slot:
    """One of the eight trophy positions, as a template may see it."""
    position: int
    entry: AnniversaryEntry | None     # None: locked
    at: datetime | None                # when it opens or opened. None: locked with no date to give ("Coming soon")
    grade: str                         # public from the opening. '': its row holds none

    def _eastern(self, form):
        return dateformat.format(timezone.localtime(self.at, EASTERN), form)

    @property
    def grade_label(self):
        return self.grade.capitalize()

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
        """Every chapter finished and due, and the Platinum finished. One answer for both halves of the finale. If it opened
        late, not before it did: only a preview can stand at a time like that."""
        platinum = self.entries.get(PLATINUM)
        return bool(platinum and not platinum.missing() and all(self._is_due(self.entries.get(n)) for n in CHAPTERS)
                    and self._finale_opens <= self.now)

    def _release_time(self, position):
        entry = self.entries.get(position)
        return entry.release_at if entry else None

    def _scheduled(self, position):
        """When `position` is due. The finale waits for every chapter, so it is due at the latest of their times."""
        if position in FINALE:
            times = [self._release_time(n) for n in (OPENING, *CHAPTERS)]
            return max(times) if all(times) else None
        return self._release_time(position)

    @property
    def _is_finished(self):
        """All nine entries, whether or not their time has come."""
        return all(n in self.entries and not self.entries[n].missing() for n in (OPENING, *TROPHIES))

    @property
    def _is_ready(self):
        return bool(self.opening and self.opening.is_active and self._is_finished)

    def _had_its_day(self, kept):
        """Has the day that began at `kept` been and gone, with the last two out? A row that holds them back now, and was
        last saved before that day ended, was holding them back then: the day was cut short, or never began."""
        ends = handover(kept)
        return timezone.now() >= ends and not any(
            row.updated_at < ends and (row.missing() or (row.release_at and row.release_at > kept)
                                       or (row.position == OPENING and not row.is_active))
            for row in self.entries.values())

    @property
    def kept_finale(self):
        """The time on the opening's row, if these rows could have led to it, whatever moment is being previewed.

        | The last two are                 | The time that fits                                                     |
        |----------------------------------|------------------------------------------------------------------------|
        | past their day in front          | the one kept                                                           |
        | held back by anything unfinished | None                                                                   |
        | ready                            | the schedule, or a later time that has passed: they opened late        |
        """
        kept, due = self.opening and self.opening.finale_opens_at, self._scheduled(PLATINUM)
        if kept and self._had_its_day(kept):
            return kept
        if not self._is_ready:
            return None
        return kept if kept and due <= kept <= timezone.now() else due

    @property
    def _finale_opens(self):
        """When the last two really open or opened. The schedule stands in while there is no such time: before the
        campaign is on, or while something is unfinished."""
        return self.kept_finale or self._scheduled(PLATINUM)

    def settled_finale(self):
        """What `finale_opens_at` becomes, given these rows, just written, and the time now. Called on every save, and only
        there, once the time kept is known to fit the rows as they were before it (`_check_finale`).

        | The last two are                 | It becomes                                                             |
        |----------------------------------|------------------------------------------------------------------------|
        | past their day in front          | what it was, whatever happens later: the day has been had               |
        | held back by anything unfinished | None, so a return gets a fresh day                                      |
        | open                             | what it was, or the schedule if that was just moved to a later moment   |
        | ready                            | their scheduled time, or now if that has passed                         |
        """
        kept, due = self.opening.finale_opens_at, self._scheduled(PLATINUM)
        if kept and self.now >= handover(kept):
            return kept
        if not self._is_ready:
            return None
        if kept and kept <= self.now and due <= self.now:
            return max(kept, due)
        return max(due, self.now)

    def _slot(self, position):
        """A locked trophy whose time has passed gives no date: visitors are told it is coming, not that it is late."""
        entry, row = self.released(position), self.entries.get(position)
        at = self._finale_opens if entry and position in FINALE else self._scheduled(position)
        grade = 'platinum' if position == PLATINUM else row.grade if row else ''
        return Slot(position, entry, at if entry or (at and at > self.now) else None, grade)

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
        """A full day after the finale really opens, or None while it has no time."""
        return handover(self._finale_opens) if self._finale_opens else None

    @property
    def is_archive(self):
        """Has the hub changed over from the Journey to the finished Trophy List? Only once every trophy is out, so a
        chapter that is running late keeps the Journey in front."""
        return self.unlocked == len(TROPHIES) and self.now >= self._archive_starts

    @property
    def grade_totals(self):
        """[(grade, label, count)] over the whole set, locked trophies included, or [] while any grade is missing: a
        total that leaves one out is worse than none."""
        grades = [self.entries[n].grade if n in self.entries else '' for n in CHAPTERS]
        if not all(grades):
            return []
        order = [('platinum', 'Platinum'), *reversed(AnniversaryEntry.Grade.choices)]
        counts = {'platinum': 1, **{grade: grades.count(grade) for grade in grades}}
        return [(grade, label, counts[grade]) for grade, label in order if grade in counts]

    @property
    def moments(self):
        """The times worth previewing, as (label, the `&at=` for it). With its offset, or the hour that happens twice
        when the clocks go back would open on the wrong one."""
        found = [('Opening' if n == OPENING else f'Trophy {n}', self._scheduled(n)) for n in (OPENING, *CHAPTERS[:-1])]
        if finale := self._finale_opens:
            opens = max(finale, self._scheduled(PLATINUM) or finale)      # later, if they were put off after their day
            found += [(f'Trophy {FINAL_CHAPTER}', opens), ('Archive', max(opens, self._archive_starts))]
        return [(label, timezone.localtime(at, EASTERN).isoformat()) for label, at in found if at]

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
        now, kept, due = timezone.now(), self.opening and self.opening.finale_opens_at, self._scheduled(PLATINUM)
        had_day = bool(kept and self._had_its_day(kept))
        opening = 'open together' if had_day else 'open together, and get their full day in front,'
        for position, label in AnniversaryEntry.POSITIONS:
            entry = self.entries.get(position)
            if entry is None:
                found.append(f'{label}: not created yet.')
            elif entry.missing():
                found.append(f'{label}: needs {", ".join(entry.missing())}.')
                if position == PLATINUM and self._is_overdue(position, now):
                    found[-1] += f' It is holding Trophy {FINAL_CHAPTER} back: the two {opening} as soon as it is finished.'
                elif position == FINAL_CHAPTER and entry.release_at and entry.release_at <= now:
                    found[-1] += f' Its time has passed: it and the Platinum {opening} as soon as everything is finished.'
                elif position in CHAPTERS and entry.release_at and entry.release_at <= now:
                    found[-1] += (' Its time has passed: move the release time to the moment it is ready, because that is '
                                  'the date visitors will see on it.')
        timed = [e for n, e in sorted(self.entries.items()) if e.release_at]
        for earlier, later in zip(timed, timed[1:]):
            if later.release_at <= earlier.release_at:
                found.append(f'{later} is set to release no later than {earlier}.')
        stop = self.opening.invitation_ends_at if self.opening and self.opening.invitation_title else None
        if stop and self._finale_opens and stop <= self._finale_opens:
            card, finale = (dateformat.format(timezone.localtime(at, EASTERN), 'M j, Y, g:i A') for at in (stop, self._finale_opens))
            found.append(f'The homepage card ends {card}, before the last two open on {finale}. End it later to keep it up '
                         'until the hub changes to the Trophy List.')
        if had_day and (not self._is_finished or due > now):
            found.append('The last two have already had their day in front, so when they open again the hub goes straight to '
                         'the Trophy List, with no homepage card. If that was a rehearsal, delete the opening and enter it again.')
        return found


def _keep_finale(at, opening, instance):
    if opening and at != opening.finale_opens_at:
        AnniversaryEntry.objects.filter(position=OPENING).update(finale_opens_at=at)
    if instance.position == OPENING:      # this copy may have been read before another save moved it
        instance.finale_opens_at = at


@receiver([pre_save, pre_delete], sender=AnniversaryEntry)
def _check_finale(instance, raw=False, **kwargs):
    """Hold the campaign, so changes take turns, and put right a time that does not fit the rows as they stand. Only
    then can what this change does to it be told apart from what happened before."""
    if raw:
        return
    hold_campaign()
    campaign = Campaign.load()
    _keep_finale(campaign.kept_finale, campaign.opening, instance)


@receiver([post_save, post_delete], sender=AnniversaryEntry)
def _settle_finale(instance, raw=False, **kwargs):
    """In the same transaction as the change, so no visitor sees one without the other. Not while `loaddata` puts a backup
    back (`raw`): the time comes with it, and a set that is half loaded would look unfinished."""
    if raw:
        return
    campaign = Campaign.load()
    if campaign.opening:
        _keep_finale(campaign.settled_finale(), campaign.opening, instance)


def previewing_campaign(request):
    """Whether this request may see unreleased content. SUPERUSERS ONLY, on the founder's decision: the other previews
    on the site open for staff and moderators, and this one must not. Every anniversary surface asks here."""
    return previewing(request, PREVIEW) and request.user.is_superuser


def _card(opening):
    return {'title': opening.invitation_title, 'text': opening.invitation_text, 'label': opening.invitation_label}


def _card_ends(opening):
    """With the hub's change to the Trophy List once the last two have opened, or at the end somebody typed if that comes
    before they do. An end that has passed stays passed: a finale that opens later does not bring the card back."""
    finale, stop = opening.finale_opens_at, opening.invitation_ends_at
    return handover(finale) if finale and finale < stop else stop


def _opening_if_on():
    return AnniversaryEntry.objects.filter(position=OPENING, is_active=True).first()


def invitation():
    """The homepage card to show now, or None. NEVER raises: a broken campaign must not take the homepage with it.

    ONE SMALL QUERY ON EVERY HOMEPAGE, on purpose. A cached copy can be put back by a request that read the row before a
    withdrawal and finished after it, or left behind by a save that could not reach the cache.
    """
    try:
        opening = _opening_if_on()
        if (opening and not opening.missing() and opening.invitation_title and opening.invitation_ends_at
                and opening.release_at <= timezone.now() < _card_ends(opening)):
            return _card(opening)
    except Exception:
        logger.exception('The anniversary invitation could not be worked out; the homepage is shown without it.')
    return None


def preview_invitation():
    """The card as staged, whatever the switch and the clock say. For the homepage preview."""
    opening = AnniversaryEntry.objects.filter(position=OPENING).first()
    return {**_card(opening), 'preview': True} if opening and opening.invitation_title else None
