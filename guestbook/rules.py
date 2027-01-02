"""What the guestbook allows right now. Every page and every action asks here, so none has a rule of its own.

RELEASE IS THE ANNIVERSARY'S ANSWER, NOT A COPY OF IT. `Campaign.released` decides, the same call the Journey makes, so an
entry can be signed from the moment it opens, the last two open together, and taking an entry down closes its guestbook at
once. The team preview is never asked for: what only the owner can see cannot be signed.

A QUESTION IS WHAT IS ANSWERED. An entry without one has no guestbook, whatever the switches say.

NOTHING IS CACHED, so a switch takes effect with the save.
"""
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.urls import reverse
from django.utils import dateformat, timezone

from anniversary.campaign import EASTERN, Campaign
from anniversary.models import AnniversaryEntry

from .models import GuestbookSettings, Signature

logger = logging.getLogger(__name__)

SIGNING_DAYS = 7


def closing_time(campaign, switches):
    """Seven full days, by the clock on the wall in US Eastern, after the later of the last two trophies really opening and
    signing first being available. None while the last two have no time to open.

    `kept_finale` is the anniversary's own record of when they opened. It survives an entry being taken down once their day
    is over, so closing cannot be undone by that.
    """
    finale = campaign.kept_finale
    if not finale or not switches.first_accepted_at:
        return None
    last = timezone.localtime(max(finale, switches.first_accepted_at), EASTERN)
    return (last + timedelta(days=SIGNING_DAYS)).astimezone(UTC)


@dataclass(frozen=True)
class Guestbook:
    """One released entry's guestbook, as it stands on this request."""
    entry: AnniversaryEntry
    is_open: bool                  # can be signed
    showing: bool                  # approved signatures are public
    closes_at: datetime | None     # only once the last two are out: before that it is a plan, and could give them away

    @property
    def position(self):
        return self.entry.position

    @property
    def closes(self):
        at = timezone.localtime(self.closes_at, EASTERN)
        return dateformat.format(at, 'M j, g:i A' if at.minute else 'M j, g A') + ' ET'

    @property
    def address(self):
        return reverse('guestbook', args=[self.entry.position])

    @property
    def signatures(self):
        return Signature.objects.public_on(self.entry) if self.showing else Signature.objects.none()


def _guestbook(campaign, switches, entry):
    closes = closing_time(campaign, switches)
    return Guestbook(entry=entry, showing=switches.showing,
                     is_open=switches.accepting and (closes is None or campaign.now < closes),
                     closes_at=closes if campaign.unlocked == len(campaign.slots) else None)


def every():
    """Every guestbook there is now, by position."""
    switches = GuestbookSettings.load()
    if not (switches.accepting or switches.showing):
        return {}
    campaign = Campaign.load()
    return {n: _guestbook(campaign, switches, entry) for n in campaign.entries if (entry := campaign.released(n)) and entry.prompt}


def find(position):
    """The guestbook for `position`, or None: locked, unwritten, no question, campaign off and both switches off are all the
    same answer."""
    return every().get(position)


def frozen_answers(entry):
    """How many live answers the question `entry` asks has, or None while signing has never opened. Once it has, the questions are
    settled: changing one hides every answer to it (`anniversary/admin.py` asks first)."""
    if not GuestbookSettings.load().first_accepted_at:
        return None
    return Signature.objects.live().answering(entry).count()


def beside(campaign, entry):
    """The guestbook to offer under `entry` on the Journey, or None. NEVER raises: the chapter must not go down with it.

    One small query on each chapter, and nothing else until the reader gets there: the guestbook loads by itself. Never in
    the team preview, where nothing has been released.
    """
    if campaign.preview or not entry.prompt:
        return None
    try:
        switches = GuestbookSettings.load()
        return _guestbook(campaign, switches, entry) if switches.accepting or switches.showing else None
    except Exception:
        logger.exception('The guestbook could not be worked out; the chapter is shown without it.')
        return None
