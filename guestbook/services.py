"""Everything that can happen to a signature. Views and the admin call these; nothing else writes the rows.

THE PSN PROFILE IS READ TWICE AND THEN FORGOTTEN: for the preview and for the signing. Both need it linked, synced and public. The
signature copies the PSN ID and the day, and nothing ties it to the profile after that.

AN AGREEMENT IS GOOD ONCE, FOR WHAT WAS ON THE SCREEN. The sealed preview holds everything that was agreed to, and only the newest preview
of an entry counts (`OpenPreview`), until it is used. Using it up and writing the signature are one transaction. So an old press
arriving late can never undo a withdrawal, use up the second try, or sign for somebody whose name, PSN account or question changed meanwhile.

TAKING TURNS. Signing, agreeing again and reporting hold the member's account row, in the one way that makes only a deletion of the account
wait, so signing in and paying never do. The campaign's own lock is never taken: a busy guestbook must not make the founder wait
to change an entry.

A DECISION IS ABOUT WHAT THE FOUNDER READ. Each one names the version it was made on, and does nothing to any other.

A PRESS IS ABOUT WHAT WAS ON ITS PAGE. Withdrawing and reporting send back a code of the signature they showed (`as_shown`). A number is not enough:
a restored database gives the same numbers out again.

CLOSED MEANS ERASED. Declining, taking down and withdrawing all wipe the answer, the PSN ID and when it was signed in the same write, and delete
what was reported about it. What stays is the entry, its question, the outcome, when that was and the account, which is what "one more try" has to count.
"""
import json
from dataclasses import dataclass, fields, replace
from datetime import date
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import connection, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from anniversary.campaign import EASTERN
from anniversary.models import AnniversaryEntry
from trophies.models import Profile
from users.services import restriction_service

from . import rules
from .models import ATTEMPTS, GuestbookSettings, OpenPreview, Signature, SignatureReport
from .text import TextRefused, clean

#: Raise this when the wording in `_preview.html` changes what somebody is agreeing to.
CONSENT_VERSION = 3

CLOSED = 'Signing is closed.'
_SALT = 'guestbook.preview'
_PREVIEW_LASTS = 6 * 60 * 60


class Refused(Exception):
    """This cannot be done. Carries a sentence fit to show the member."""


class LookAgain(Exception):
    """What the member agreed to is no longer what would be published, so they have to see it again first."""


@dataclass(frozen=True)
class Preview:
    """Exactly what would be published, and where, with the sealed copy that comes back with the agreement."""
    position: int
    text: str
    shown_as: str
    question: str
    signed_on: str                # the day, as 2027-01-04
    attempt: int
    who: str                      # the PSN account behind the name, as a code that only tells whether it is still the same one
    recovery: str                 # the mark of the last recovery, when this was made
    again: int | None             # the signature being agreed to again, when that is what this is
    serial: str                   # no two previews share one
    token: str = ''

    @property
    def day(self):
        return date.fromisoformat(self.signed_on)


# ── Who may sign ──────────────────────────────────────────────────────────────────────────────────────────────

def public_name(profile):
    return profile.display_psn_username or ''


RESTRICTED = 'Your account is currently restricted from posting.'


def why_not(profile):
    """Why this member cannot put their PSN ID on a signature now, as (code, sentence), or None."""
    if profile is None or not profile.is_linked:
        return 'unlinked', 'Link your PSN account to sign.'
    if not profile.psn_history_public:
        return 'private', 'Your PSN trophy history is private. To sign, make it public, sync, then come back.'
    if not (public_name(profile) and profile.account_id):
        return 'unsynced', 'Your PSN profile has not finished syncing. Try again when it has.'
    if restriction_service.is_restricted_from(profile, 'all_ugc'):
        return 'restricted', RESTRICTED
    return None


def _may_post(user):
    if restriction_service.live_for(user=user).filter(scope='all_ugc').exists():
        raise Refused(RESTRICTED)


def _check(profile):
    if reason := why_not(profile):
        raise Refused(reason[1])


def _who(profile):
    return salted_hmac('guestbook.who', f'{profile.pk}/{profile.account_id}').hexdigest()


def _today():
    """The day in US Eastern, which is the campaign's clock."""
    return timezone.localdate(timezone=EASTERN).isoformat()


# ── Where a member stands ─────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Standing:
    """A member's own signature on one entry, and what they can do about it."""
    signature: Signature | None      # the live one, or the last one that closed
    hidden: str                      # `why_hidden`
    may_sign: bool                   # as far as their own history goes; the guestbook may still be closed

    @property
    def is_live(self):
        return bool(self.signature and self.signature.is_live)


def _tries(user, position):
    return list(Signature.objects.filter(user=user, position=position).order_by('attempt'))


def _may_sign(tries):
    """Once, and once more after a decline or a withdrawal. Never after a take-down."""
    return (len(tries) < ATTEMPTS and not any(s.is_live or s.status == Signature.Status.REMOVED for s in tries))


def why_hidden(signature, question, recovery):
    """Why a live signature would not show, other than waiting for review or a switch.

    | Answer     | Meaning                                                    | What they can do      |
    |------------|------------------------------------------------------------|-----------------------|
    | `question` | The entry or its question is not there now                 | Wait, or withdraw     |
    | `held`     | The site was restored from a backup (`recover_guestbook`)  | Agree again, or withdraw |
    """
    if signature.question != question:
        return 'question'
    return 'held' if signature.recovery != recovery else ''


def standing(user, book):
    tries = _tries(user, book.position)
    latest = next((s for s in tries if s.is_live), tries[-1] if tries else None)
    return Standing(signature=latest, may_sign=_may_sign(tries),
                    hidden=why_hidden(latest, book.entry.prompt, book.recovery) if latest and latest.is_live else '')


# ── Preview, then agree ───────────────────────────────────────────────────────────────────────────────────────

def _seal(user, book, **seen):
    """The preview, and from here on the only one of this entry that can be agreed to."""
    serial = uuid4()
    OpenPreview.objects.bulk_create([OpenPreview(user=user, position=book.position, serial=serial)], update_conflicts=True,
                                    unique_fields=['user', 'position'], update_fields=['serial'])
    seen = Preview(position=book.position, question=book.entry.prompt, recovery=book.recovery, serial=serial.hex, **seen)
    sealed = [getattr(seen, name) for name in _SEALED]
    return replace(seen, token=signing.dumps([user.pk, *sealed, CONSENT_VERSION], salt=_SALT))


_SEALED = [field.name for field in fields(Preview) if field.name != 'token']


def preview(user, book, raw):
    """What `raw` would look like in public. The words are not stored."""
    profile = Profile.objects.filter(user=user).first()
    _check(profile)
    _check_open(book)
    tries = _tries(user, book.position)
    if not _may_sign(tries):
        raise Refused('You cannot sign this one again.')
    return _seal(user, book, text=clean(raw), shown_as=public_name(profile), signed_on=_today(), who=_who(profile),
                 attempt=len(tries) + 1, again=None)


def preview_again(user, book):
    """A held signature, just as it was. Needs no PSN account and no open guestbook: nothing about it is new."""
    _may_post(user)
    now = standing(user, book)
    if now.hidden != 'held':
        raise Refused('There is nothing to show again.')
    was = now.signature
    return _seal(user, book, text=was.text, shown_as=was.shown_as, signed_on=was.signed_on.isoformat(), who='', attempt=was.attempt, again=was.pk)


def reopen(user, position, token):
    """The preview behind `token`, or None: another member's, another entry's, altered, old, or the wording has moved on."""
    try:
        owner, *seen, version = signing.loads(token or '', salt=_SALT, max_age=_PREVIEW_LASTS)
        seen = Preview(*seen, token=token)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    return seen if (owner, seen.position, version) == (user.pk, position, CONSENT_VERSION) else None


def put_back(user, position):
    """The member went back to change the words, so the preview they left is not to be signed."""
    OpenPreview.objects.filter(user=user, position=position).delete()


def _hold_account(user):
    """Until this transaction ends the account cannot be deleted. `KEY SHARE`, which Django cannot ask for, makes nothing else wait."""
    account = get_user_model()
    name = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT 1 FROM {name(account._meta.db_table)} WHERE {name(account._meta.pk.column)} = %s FOR KEY SHARE', [user.pk])
        if cursor.fetchone() is None:
            raise Refused('That account has been deleted.')


@transaction.atomic
def agree(user, seen):
    """Hand in what the preview `seen` showed, for the founder to approve. Everything is asked again, because time has passed."""
    _hold_account(user)
    # First, so that a second press waits here for the first one. A recovery waits for it too.
    is_newest = OpenPreview.objects.filter(user=user, position=seen.position, serial=seen.serial).delete()[0] == 1
    book = rules.find(seen.position)
    if book is None:
        raise Refused('This is not available right now.')
    signature = (_agree_again if seen.again else _sign)(user, book, seen, is_newest)
    # Once more now that it is written: writing may have waited, past midnight on the last day or any other.
    if not seen.again and rules.has_closed():
        raise Refused(CLOSED)
    if not seen.again and seen.signed_on != _today():
        raise LookAgain
    # Read again now that the signature is written: a question is changed either before this, or after looking for answers
    # (`rules.settled_question`) and finding this one.
    if not AnniversaryEntry.objects.filter(position=seen.position, prompt=seen.question).exists():
        raise LookAgain
    return signature


def _check_open(book):
    """Nor where other words were answered before these, which only older code lets happen: one entry never collects answers to two questions."""
    if not book.is_open:
        raise Refused(CLOSED)
    if Signature.objects.filter(position=book.position).exclude(question=book.entry.prompt).exists():
        raise Refused('This one cannot be signed right now.')


def _sign(user, book, seen, is_newest):
    profile = Profile.objects.filter(user=user).first()
    _check(profile)
    _check_open(book)
    tries = _tries(user, book.position)
    if not _may_sign(tries):
        raise Refused('You cannot sign this one again.')
    if seen.attempt != len(tries) + 1:
        raise Refused('That preview belongs to an earlier answer. You can write a new one.')
    if not is_newest:
        raise TextRefused('That preview is out of date. Preview your answer again to sign it.')
    if ((seen.shown_as, seen.who, seen.question, seen.signed_on, seen.recovery)
            != (public_name(profile), _who(profile), book.entry.prompt, _today(), book.recovery)):
        raise LookAgain
    clean(seen.text)      # the word list may have changed since
    return Signature.objects.create(user=user, position=seen.position, attempt=seen.attempt, text=seen.text, shown_as=seen.shown_as,
                                    question=seen.question, signed_on=seen.day, consent_version=CONSENT_VERSION, consented_at=timezone.now(), recovery=seen.recovery)


def _agree_again(user, book, seen, is_newest):
    """It waits for review again: the backup may be older than the founder's last word on it."""
    _may_post(user)
    signature = _held(seen.again, *Signature.LIVE, user=user, position=book.position)
    if signature is None or why_hidden(signature, book.entry.prompt, book.recovery) != 'held':
        raise Refused('There is nothing to show again.')
    if not is_newest or seen.recovery != book.recovery:
        raise LookAgain
    signature.status, signature.decided_at = Signature.Status.PENDING, None
    signature.consent_version, signature.consented_at, signature.recovery = CONSENT_VERSION, timezone.now(), seen.recovery
    signature.save(update_fields=['status', 'decided_at', 'consent_version', 'consented_at', 'recovery'])
    return signature


# ── Closing one ───────────────────────────────────────────────────────────────────────────────────────────────

def close(signature, status):
    signature.status, signature.decided_at = status, timezone.now()
    signature.text, signature.shown_as, signature.signed_on, signature.consented_at = '', '', None, None
    signature.save(update_fields=['status', 'decided_at', 'text', 'shown_as', 'signed_on', 'consented_at'])
    signature.reports.all().delete()


def _held(pk, *statuses, **owner):
    return Signature.objects.select_for_update().filter(pk=pk, status__in=statuses, **owner).first()


def as_shown(signature, *said):
    """A code of everything a page about `signature` showed, of what else it `said`, and of the last recovery. Any other signature gives
    another one, with the same number or not, and so does this one after a recovery. Being approved meanwhile changes nothing."""
    return salted_hmac('guestbook.as_shown', json.dumps([
        signature.pk, signature.user_id, signature.position, signature.attempt, signature.question, signature.text, signature.shown_as,
        str(signature.signed_on), str(signature.consented_at), signature.recovery, GuestbookSettings.load().recovery, *said,
    ]), algorithm='sha256').hexdigest()


def to_withdraw(signature):
    """What the page that asks sends back. It says whether the member can sign again, so the deadline passing makes it an old one."""
    return as_shown(signature, 'withdraw', rules.has_closed())


def to_report(signature):
    return as_shown(signature, 'report')


@transaction.atomic
def withdraw(user, pk, seen):
    """Always allowed: after closing, while switched off, and with the campaign down. True if there was something to erase. Raises `LookAgain`,
    with nothing erased, if `seen` is not the `to_withdraw` of this very signature as it is now that nobody else can touch it."""
    signature = _held(pk, *Signature.LIVE, user=user)
    if signature is None:
        return False
    if not constant_time_compare(seen, to_withdraw(signature)):
        raise LookAgain
    close(signature, Signature.Status.WITHDRAWN)
    return True


# ── The founder's decisions. `version` is the `Signature.version` of what they read. Each says whether it did anything, so a
# second press or an old page does no harm. ─────

def _as_read(pk, version, *statuses):
    signature = _held(pk, *statuses)
    return signature if signature and signature.version == version else None


@transaction.atomic
def approve(pk, version):
    """Only what is still waiting, agreed to since the last recovery, answering a question still asked."""
    signature = _as_read(pk, version, Signature.Status.PENDING)
    entry = signature and AnniversaryEntry.objects.filter(position=signature.position).first()
    if not entry or why_hidden(signature, entry.prompt, GuestbookSettings.load().recovery):
        return False
    signature.status, signature.decided_at = Signature.Status.APPROVED, timezone.now()
    signature.save(update_fields=['status', 'decided_at'])
    return True


@transaction.atomic
def decline(pk, version):
    signature = _as_read(pk, version, Signature.Status.PENDING)
    if signature:
        close(signature, Signature.Status.DECLINED)
    return bool(signature)


@transaction.atomic
def take_down(pk, version):
    signature = _as_read(pk, version, Signature.Status.APPROVED)
    if signature:
        close(signature, Signature.Status.REMOVED)
    return bool(signature)


@transaction.atomic
def dismiss_reports(pk, version, last_read):
    """Those up to `last_read`, the newest one the founder saw. One that came in since stays open: a report takes its number
    while it holds the signature, so they are numbered in the order they arrive."""
    signature = _as_read(pk, version, *Signature.LIVE)
    return bool(signature and signature.reports.filter(handled_at=None, pk__lte=last_read).update(handled_at=timezone.now(), details=''))


# ── Reports ───────────────────────────────────────────────────────────────────────────────────────────────────

def find_public(pk):
    """(guestbook, signature) for one that is public at this moment, or None."""
    position = Signature.objects.filter(pk=pk).values_list('position', flat=True).first()
    book = rules.find(position) if position is not None else None
    signature = book and book.signatures.filter(pk=pk).first()
    return (book, signature) if signature else None


def report(user, pk, seen, reason, details):
    """False if this member has already reported it. Raises `LookAgain` if `seen` is not the `to_report` of what has this number now."""
    if restriction_service.live_for(user=user).filter(scope__in=restriction_service.SCOPE_COVERS['reports']).exists():
        raise Refused('Your account is currently restricted from sending reports.')
    with transaction.atomic():
        _hold_account(user)
        signature = _held(pk, Signature.Status.APPROVED)
        if signature is None:
            raise Refused('That answer is not public any more.')
        if not constant_time_compare(seen, to_report(signature)):
            raise LookAgain
        # While the signature is held, so a take-down or a dismissal at the same moment either deals with this report or is seen here.
        return SignatureReport.objects.get_or_create(signature=signature, reporter=user, defaults={'reason': reason, 'details': details})[1]
