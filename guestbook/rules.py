"""What the guestbook allows right now. Every page and every action asks here, so none has a rule of its own.

RELEASE IS THE ANNIVERSARY'S ANSWER, NOT A COPY OF IT. `Campaign.released` decides, the same call the Journey makes, so an
entry can be signed from the moment it opens, the last two open together, and taking an entry down closes its guestbook at
once. The team preview is never asked for: what only the owner can see cannot be signed.

A QUESTION IS WHAT IS ANSWERED. An entry without one has no guestbook, whatever the switches say.

ONE DATE CLOSES ALL OF THEM (`CLOSES_AT`), for signing and nothing else. Reading, reviewing, reporting, withdrawing and agreeing again after
a recovery never ask for it.

NOTHING IS CACHED, so a switch takes effect with the save.
"""
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import dateformat, timezone

from anniversary.campaign import EASTERN, Campaign
from anniversary.models import AnniversaryEntry

from .models import GuestbookSettings, Signature

logger = logging.getLogger(__name__)

#: The first moment nobody can sign any more, 05:00 UTC: January 31, 2027 is the last day. Nothing moves it: not a late start, a pause, a
#: last trophy that is late or never comes, or the archive.
CLOSES_AT = datetime(2027, 2, 1, tzinfo=EASTERN)
#: How long a page that is not the guestbook's waits for a lock on the guestbook's tables before it goes on without them.
PATIENCE = '500ms'
#: For a changed question, which is rare. Longer than the second the database itself takes to move its own clean-up out of the way.
_LONGER = '3s'


@contextmanager
def briefly(patience=PATIENCE):
    """For the pages the guestbook is a guest on (the Journey, Settings, the campaign's admin). If its tables are missing, locked or failing,
    what is inside raises `DatabaseError` soon, and the page's own work goes on, in the same transaction too."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('lock_timeout')")
        before = cursor.fetchone()[0]
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [patience])
        yield
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [before])      # an error puts it back by itself


def has_closed():
    return timezone.now() >= CLOSES_AT


def last_day():
    """January 31."""
    return dateformat.format(CLOSES_AT - timedelta(days=1), 'F j')


@dataclass(frozen=True)
class Guestbook:
    """One released entry's guestbook, as it stands on this request."""
    entry: AnniversaryEntry
    is_open: bool                  # can be signed
    showing: bool                  # approved signatures are public
    recovery: str                  # the mark of the last one. What was agreed to under any other is hidden

    @property
    def position(self):
        return self.entry.position

    @property
    def has_closed(self):
        return has_closed()

    @property
    def last_day(self):
        return last_day()

    @property
    def address(self):
        return reverse('guestbook', args=[self.entry.position])

    @property
    def signatures(self):
        return Signature.objects.public_on(self.entry, self.recovery) if self.showing else Signature.objects.none()


def _guestbook(switches, entry):
    return Guestbook(entry=entry, showing=switches.showing, recovery=switches.recovery, is_open=switches.accepting and not has_closed())


def every():
    """Every guestbook there is now, by position."""
    switches = GuestbookSettings.load()
    if not (switches.accepting or switches.showing):
        return {}
    campaign = Campaign.load()
    return {n: _guestbook(switches, entry) for n in campaign.entries if (entry := campaign.released(n)) and entry.prompt}


def find(position):
    """The guestbook for `position`, or None: locked, unwritten, no question, campaign off and both switches off are all the
    same answer."""
    return every().get(position)


def publishable():
    """How many signatures would be public with Showing on, once their entries are out. By the rule that shows them, not by what the last
    recovery meant to do. After one it is 0 until the first is approved again."""
    recovery = GuestbookSettings.load().recovery
    return sum(Signature.objects.public_on(entry, recovery).count() for entry in AnniversaryEntry.objects.exclude(prompt=''))


class Unsure(Exception):
    """The guestbook could not be asked."""


def settled_question(position):
    """The question that has been answered on `position`, or None. From the first answer on, waiting and closed ones included, the entry
    keeps it (`anniversary/admin.py`).

    Nobody can sign until the caller's transaction ends, or an answer could arrive between this look and the save that changes the question.
    The other way round, `services.agree` looks at the question once more after writing. Once there is an answer nobody has to wait.
    Raises `Unsure` rather than guess.
    """
    answered = Signature.objects.filter(position=position).order_by('pk').values_list('question', flat=True)
    try:
        with briefly(_LONGER), connection.cursor() as cursor:
            if (question := answered.first()) is None:
                cursor.execute(f'LOCK TABLE {connection.ops.quote_name(Signature._meta.db_table)} IN SHARE MODE')
                question = answered.first()
            return question
    except DatabaseError as error:
        logger.error('The guestbook could not say whether a question has been answered (%s).', type(error).__name__)
        raise Unsure from error


def has_signatures(user):
    """For Settings. NEVER raises: False if the guestbook cannot be asked, when it could not be withdrawn from either."""
    try:
        with briefly():
            return Signature.objects.live().filter(user=user).exists()
    except DatabaseError as error:
        logger.error('The guestbook could not be asked for Settings (%s).', type(error).__name__)
        return False


def beside(campaign, entry):
    """The guestbook to offer under `entry` on the Journey, or None. NEVER raises: the chapter must not go down with it.

    One small lookup on each chapter, and nothing else until the reader gets there: the guestbook loads by itself. Never in
    the team preview, where nothing has been released.
    """
    if campaign.preview or not entry.prompt:
        return None
    try:
        with briefly():
            switches = GuestbookSettings.load()
        return _guestbook(switches, entry) if switches.accepting or switches.showing else None
    except Exception:
        logger.exception('The guestbook could not be worked out; the chapter is shown without it.')
        return None
