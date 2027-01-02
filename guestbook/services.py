"""Everything that can happen to a signature. Views and the admin call these; nothing else writes the rows.

TAKING TURNS. Signing and agreeing again hold the member's PSN profile row, which is also what a sync, an unlink and an
account deletion write to. So a second press waits for the first, and an identity that changes at the same moment is either
seen before the signature is written or finds it already there and hides it (`signals.py`). The campaign's own lock is never
taken: a busy guestbook must not make the founder wait to change an entry.

CLOSED MEANS ERASED. Declining, taking down and withdrawing all wipe the answer and the PSN ID in the same write. What stays
is the entry, the outcome, the times and the account, which is what "one more try" has to count.
"""
from dataclasses import dataclass

from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone

from anniversary.models import AnniversaryEntry
from trophies.models import Profile
from users.services import restriction_service

from . import rules
from .models import ATTEMPTS, Signature, SignatureReport
from .text import TextRefused, clean  # noqa: F401 -- raised through `preview`, and caught by the view

#: Raise this when the wording in `_preview.html` changes what somebody is agreeing to.
CONSENT_VERSION = 1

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
    token: str
    again: int | None = None      # the signature being shown again, when that is what this is


# ── Who may sign ──────────────────────────────────────────────────────────────────────────────────────────────

def public_name(profile):
    return profile.display_psn_username or ''


def why_not(profile):
    """Why this member cannot put their PSN ID on a signature now, as (code, sentence), or None."""
    if profile is None or not profile.is_linked:
        return 'unlinked', 'Link your PSN account to sign.'
    if not profile.psn_history_public:
        return 'private', 'Your PSN trophy history is private, so your PSN ID is not shown here. Make it public, sync, then sign.'
    if not public_name(profile):
        return 'unsynced', 'Your PSN profile has not finished syncing. Try again when it has.'
    if restriction_service.is_restricted_from(profile, 'all_ugc'):
        return 'restricted', 'Your account is currently restricted from posting.'
    return None


def _check(profile):
    if reason := why_not(profile):
        raise Refused(reason[1])


# ── Where a member stands ─────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Standing:
    """A member's own signature on one entry, and what they can do about it."""
    signature: Signature | None      # the live one, or the last one that closed
    hidden: str                      # '', 'name' (agree again) or 'question' (withdraw and answer the new one)
    may_sign: bool                   # as far as their own history goes; the guestbook may still be closed

    @property
    def is_live(self):
        return bool(self.signature and self.signature.is_live)


def _tries(user, position):
    return list(Signature.objects.filter(user=user, position=position).order_by('attempt'))


def _may_sign(tries):
    """Once, and once more after a decline or a withdrawal. Never after a take-down."""
    return (len(tries) < ATTEMPTS and not any(s.is_live or s.status == Signature.Status.REMOVED for s in tries))


def why_hidden(signature, question):
    """Why a live signature would not show, other than waiting for review or a switch."""
    if signature.question != question:
        return 'question'
    return '' if Signature.objects.filter(pk=signature.pk).under_their_name().exists() else 'name'


def standing(user, entry):
    tries = _tries(user, entry.position)
    latest = next((s for s in tries if s.is_live), tries[-1] if tries else None)
    return Standing(signature=latest, may_sign=_may_sign(tries),
                    hidden=why_hidden(latest, entry.prompt) if latest and latest.is_live else '')


# ── Preview, then agree ───────────────────────────────────────────────────────────────────────────────────────

def _seal(user, position, text, name, question, again):
    return Preview(position=position, text=text, shown_as=name, question=question, again=again,
                   token=signing.dumps([user.pk, position, text, name, question, again, CONSENT_VERSION], salt=_SALT))


def preview(user, book, raw):
    """What `raw` would look like in public. Nothing is stored."""
    profile = Profile.objects.filter(user=user).first()
    _check(profile)
    if not book.is_open:
        raise Refused('Signing is closed.')
    if not _may_sign(_tries(user, book.position)):
        raise Refused('You have already signed this one.')
    return _seal(user, book.position, clean(raw), public_name(profile), book.entry.prompt, None)


def preview_again(user, book):
    """The same answer under the PSN ID the member has now. Needs no open guestbook: no new words come with it."""
    profile = Profile.objects.filter(user=user).first()
    _check(profile)
    now = standing(user, book.entry)
    if now.hidden != 'name':
        raise Refused('There is nothing to show again.')
    return _seal(user, book.position, now.signature.text, public_name(profile), now.signature.question, now.signature.pk)


def reopen(user, position, token):
    """The preview behind `token`, or None: another member's, another entry's, altered, old, or the wording has moved on."""
    try:
        owner, where, text, name, question, again, version = signing.loads(token or '', salt=_SALT, max_age=_PREVIEW_LASTS)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    if (owner, where, version) != (user.pk, position, CONSENT_VERSION):
        return None
    return Preview(position=position, text=text, shown_as=name, question=question, token=token, again=again)


@transaction.atomic
def agree(user, seen):
    """Hand in what the preview `seen` showed, for the founder to approve. Everything is asked again, because time has passed."""
    # `no_key`, or a sync adding this hunter's trophies would wait for it as well.
    profile = Profile.objects.select_for_update(no_key=True, of=('self',)).filter(user=user).first()
    _check(profile)
    book = rules.find(seen.position)
    if book is None:
        raise Refused('This is not available right now.')
    if (seen.shown_as, seen.question) != (public_name(profile), book.entry.prompt):
        raise LookAgain
    if seen.again:
        return _show_again(user, profile, book, seen)
    if not book.is_open:
        raise Refused('Signing is closed.')
    clean(seen.text)      # the word list may have changed since
    tries = _tries(user, book.position)
    if not _may_sign(tries):
        raise Refused('You have already signed this one.')
    return _write(user, profile, book.position, seen, attempt=len(tries) + 1)


def _write(user, profile, position, preview, attempt, **fields):
    return Signature.objects.create(
        user=user, profile=profile, position=position, attempt=attempt, text=preview.text, shown_as=preview.shown_as,
        question=preview.question, consent_version=CONSENT_VERSION, consented_at=timezone.now(), **fields)


def _show_again(user, profile, book, preview):
    """Same PSN ID and profile: carry on as it was. A different one has never been screened, so it is a new row waiting for
    review, and a page the founder opened earlier cannot approve it unseen."""
    old = Signature.objects.select_for_update().live().filter(pk=preview.again, user=user, position=book.position).first()
    if old is None or old.text != preview.text or old.question != preview.question:
        raise LookAgain
    if (old.shown_as, old.profile_id) == (preview.shown_as, profile.pk):
        old.lapsed_at, old.consented_at, old.consent_version = None, timezone.now(), CONSENT_VERSION
        old.save(update_fields=['lapsed_at', 'consented_at', 'consent_version'])
        return old
    reports = list(old.reports.all())
    old.delete()
    new = _write(user, profile, old.position, preview, old.attempt, created_at=old.created_at)
    for report in reports:      # what was said about the words still stands
        report.signature = new
    SignatureReport.objects.bulk_create(reports)
    return new


# ── Closing one ───────────────────────────────────────────────────────────────────────────────────────────────

def _close(signature, status):
    now = timezone.now()
    signature.status, signature.decided_at, signature.text, signature.shown_as, signature.lapsed_at = status, now, '', '', None
    signature.save(update_fields=['status', 'decided_at', 'text', 'shown_as', 'lapsed_at'])
    signature.reports.filter(handled_at=None).update(handled_at=now)


def _held(pk, *statuses, **owner):
    return Signature.objects.select_for_update().filter(pk=pk, status__in=statuses, **owner).first()


@transaction.atomic
def withdraw(user, pk):
    """Always allowed: after closing, while switched off, and with the campaign down. True if there was something to erase."""
    signature = _held(pk, *Signature.LIVE, user=user)
    if signature:
        _close(signature, Signature.Status.WITHDRAWN)
    return bool(signature)


# ── The founder's decisions. Each says whether it did anything, so a second press or an old page does no harm. ─────

@transaction.atomic
def approve(pk):
    """Only what is still waiting, under a name still agreed to, answering a question still asked."""
    signature = _held(pk, Signature.Status.PENDING)
    entry = signature and AnniversaryEntry.objects.filter(position=signature.position).first()
    if not entry or why_hidden(signature, entry.prompt):
        return False
    signature.status, signature.decided_at = Signature.Status.APPROVED, timezone.now()
    signature.save(update_fields=['status', 'decided_at'])
    return True


@transaction.atomic
def decline(pk):
    signature = _held(pk, Signature.Status.PENDING)
    if signature:
        _close(signature, Signature.Status.DECLINED)
    return bool(signature)


@transaction.atomic
def take_down(pk):
    signature = _held(pk, Signature.Status.APPROVED)
    if signature:
        _close(signature, Signature.Status.REMOVED)
    return bool(signature)


def dismiss_reports(pk):
    return bool(SignatureReport.objects.filter(signature_id=pk, handled_at=None).update(handled_at=timezone.now()))


# ── Reports ───────────────────────────────────────────────────────────────────────────────────────────────────

def find_public(pk):
    """(guestbook, signature) for one that is public at this moment, or None."""
    position = Signature.objects.filter(pk=pk).values_list('position', flat=True).first()
    book = rules.find(position) if position is not None else None
    signature = book and book.signatures.filter(pk=pk).first()
    return (book, signature) if signature else None


def report(user, signature, reason, details):
    """False if this member has already reported it."""
    if restriction_service.live_for(user=user).filter(scope__in=restriction_service.SCOPE_COVERS['reports']).exists():
        raise Refused('Your account is currently restricted from sending reports.')
    try:
        with transaction.atomic():
            # Held, so that a take-down at the same moment either deals with this report or is seen here.
            if _held(signature.pk, Signature.Status.APPROVED) is None:
                raise Refused('That answer is not public any more.')
            SignatureReport.objects.create(signature=signature, reporter=user, reason=reason, details=details)
    except IntegrityError:
        return False
    return True
