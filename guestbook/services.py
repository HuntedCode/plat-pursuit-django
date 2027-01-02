"""Everything that can happen to a signature. Views and the admin call these; nothing else writes the rows.

TAKING TURNS. Signing and agreeing again hold the member's PSN profile row, which is also what a sync, an unlink and an
account deletion write to. So a second press waits for the first, and an identity that changes at the same moment is either
seen before the signature is written or counted after it, which hides it (`models.IdentityVersion`). The campaign's own lock is never
taken: a busy guestbook must not make the founder wait to change an entry.

AN AGREEMENT IS GOOD ONCE, FOR WHAT WAS ON THE SCREEN. The sealed preview names the try, the identity and its version, and only the newest
preview of an entry counts. So an old press arriving late can never undo a withdrawal, use up the second try, or sign for
somebody whose name, link or privacy changed meanwhile, even if it changed back.

A DECISION IS ABOUT WHAT THE FOUNDER READ. Each one names the version it was made on, and does nothing to any other.

CLOSED MEANS ERASED. Declining, taking down and withdrawing all wipe the answer, the PSN ID, the PSN account number and the link to the profile
in the same write, and what reporters wrote about it. What stays is the entry, the outcome, the times and the account,
which is what "one more try" has to count.
"""
from dataclasses import dataclass
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from anniversary.models import AnniversaryEntry
from trophies.models import Profile
from users.services import restriction_service

from . import rules
from .models import ATTEMPTS, IdentityVersion, Signature, SignatureReport
from .text import TextRefused, clean

#: Raise this when the wording in `_preview.html` changes what somebody is agreeing to.
CONSENT_VERSION = 2

_SALT = 'guestbook.preview'
_PREVIEW_LASTS = 6 * 60 * 60
#: Which preview of an entry is a member's newest. Lost early, they are asked to look again; never the other way round.
_NEWEST = 'guestbook:preview:{}:{}'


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
    attempt: int
    identity: list[int]           # the PSN profile, and its version
    again: int | None             # the signature being shown again, when that is what this is
    serial: str                   # no two previews share one
    token: str = ''


# ── Who may sign ──────────────────────────────────────────────────────────────────────────────────────────────

def public_name(profile):
    return profile.display_psn_username or ''


def why_not(profile):
    """Why this member cannot put their PSN ID on a signature now, as (code, sentence), or None."""
    if profile is None or not profile.is_linked:
        return 'unlinked', 'Link your PSN account to sign.'
    if not profile.psn_history_public:
        return 'private', 'Your PSN trophy history is private, so your PSN ID is not shown here. Make it public, sync, then sign.'
    if not (public_name(profile) and profile.account_id):
        return 'unsynced', 'Your PSN profile has not finished syncing. Try again when it has.'
    if restriction_service.is_restricted_from(profile, 'all_ugc'):
        return 'restricted', 'Your account is currently restricted from posting.'
    return None


def _check(profile):
    if reason := why_not(profile):
        raise Refused(reason[1])


def _identity(profile):
    return [profile.pk, IdentityVersion.of(profile)]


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

    @property
    def may_agree_again(self):
        return self.hidden in AGREE_AGAIN


#: The reasons that agreeing again puts right.
AGREE_AGAIN = ('name', 'held')


def _tries(user, position):
    return list(Signature.objects.filter(user=user, position=position).with_theirs().order_by('attempt'))


def _may_sign(tries):
    """Once, and once more after a decline or a withdrawal. Never after a take-down."""
    return (len(tries) < ATTEMPTS and not any(s.is_live or s.status == Signature.Status.REMOVED for s in tries))


def why_hidden(signature, question, profile):
    """Why a live signature (from `with_theirs`) would not show, other than waiting for review or a switch. `profile` is what its
    writer has linked now.

    | Answer     | Meaning                                             | What they can do                           |
    |------------|-----------------------------------------------------|--------------------------------------------|
    | `question` | The question is another one now                     | Withdraw, and answer that                  |
    | `account`  | Their PSN account is not the one it was signed with | Link that one again, or withdraw           |
    | `held`     | The site recovered from a fault (`recover_guestbook`) | Agree again                              |
    | `name`     | The PSN ID, link or privacy changed                 | Agree again, once linked and public        |
    """
    if signature.question != question:
        return 'question'
    if signature.is_theirs:
        return ''
    if profile and profile.account_id != signature.psn_account:
        return 'account'
    return 'held' if signature.identity_version is None else 'name'


def standing(user, entry, profile):
    tries = _tries(user, entry.position)
    latest = next((s for s in tries if s.is_live), tries[-1] if tries else None)
    return Standing(signature=latest, may_sign=_may_sign(tries),
                    hidden=why_hidden(latest, entry.prompt, profile) if latest and latest.is_live else '')


# ── Preview, then agree ───────────────────────────────────────────────────────────────────────────────────────

def _newest(user, position):
    return _NEWEST.format(user.pk, position)


def _seal(user, profile, book, text, attempt, again=None):
    """The preview, and from here on the only one of this entry that can be agreed to."""
    serial = uuid4().hex
    sealed = [user.pk, book.position, text, public_name(profile), book.entry.prompt, attempt, _identity(profile), again, serial]
    cache.set(_newest(user, book.position), serial, _PREVIEW_LASTS)
    return Preview(*sealed[1:], token=signing.dumps([*sealed, CONSENT_VERSION], salt=_SALT))


def preview(user, book, raw):
    """What `raw` would look like in public. Nothing is stored."""
    profile = Profile.objects.filter(user=user).first()
    _check(profile)
    if not book.is_open:
        raise Refused('Signing is closed.')
    tries = _tries(user, book.position)
    if not _may_sign(tries):
        raise Refused('You have already signed this one.')
    return _seal(user, profile, book, clean(raw), len(tries) + 1)


def preview_again(user, book):
    """The same answer under the PSN ID the member has now. Needs no open guestbook: no new words come with it."""
    profile = Profile.objects.filter(user=user).first()
    _check(profile)
    now = standing(user, book.entry, profile)
    if not now.may_agree_again:
        raise Refused('There is nothing to show again.')
    return _seal(user, profile, book, now.signature.text, now.signature.attempt, now.signature.pk)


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
    cache.delete(_newest(user, position))


@transaction.atomic
def agree(user, seen):
    """Hand in what the preview `seen` showed, for the founder to approve. Everything is asked again, because time has passed."""
    # `no_key`, or a sync adding this hunter's trophies would wait for it as well.
    profile = Profile.objects.select_for_update(no_key=True, of=('self',)).filter(user=user).first()
    _check(profile)
    book = rules.find(seen.position)
    if book is None:
        raise Refused('This is not available right now.')
    if seen.again:
        signature = _show_again(user, profile, book, seen)
    else:
        signature = _sign(user, profile, book, seen)
    cache.delete(_newest(user, seen.position))
    return signature


def _sign(user, profile, book, seen):
    if not book.is_open:
        raise Refused('Signing is closed.')
    tries = _tries(user, book.position)
    if not _may_sign(tries):
        raise Refused('You have already signed this one.')
    if seen.attempt != len(tries) + 1:
        raise Refused('That preview was for an answer that is closed now. You can write a new one.')
    _must_be_newest(user, seen)
    _must_be_as_shown(profile, book, seen)
    clean(seen.text)      # the word list may have changed since
    return Signature.objects.create(user=user, profile=profile, position=seen.position, attempt=seen.attempt, text=seen.text,
                                    shown_as=seen.shown_as, question=seen.question, **_agreed(profile, seen))


def _must_be_newest(user, seen):
    if cache.get(_newest(user, seen.position)) != seen.serial:
        raise TextRefused('That preview is out of date. Preview your answer again to sign it.')


def _must_be_as_shown(profile, book, seen):
    if (seen.identity, seen.shown_as, seen.question) != (_identity(profile), public_name(profile), book.entry.prompt):
        raise LookAgain


def _agreed(profile, seen):
    """The fields that record an agreement made now."""
    IdentityVersion.objects.get_or_create(profile=profile)      # so that there is always a count to compare with
    return {'psn_account': profile.account_id, 'identity_version': seen.identity[1], 'consent_version': CONSENT_VERSION,
            'consented_at': timezone.now()}


def _show_again(user, profile, book, seen):
    """Same PSN ID and profile: carry on as it was. Otherwise it waits for review: the founder has never read it under the new name.
    So does one that was held, which may come from a backup older than the founder's last word on it. A page the founder opened earlier shows
    another version, so it can approve neither."""
    signature = Signature.objects.select_for_update().live().filter(pk=seen.again, user=user, position=book.position).first()
    now = signature and standing(user, book.entry, profile)
    if not now or not now.may_agree_again:      # withdrawn, decided, shown already, or another PSN account
        raise Refused('There is nothing to show again.')
    if cache.get(_newest(user, seen.position)) != seen.serial:
        raise LookAgain
    _must_be_as_shown(profile, book, seen)
    if now.hidden == 'held' or (signature.shown_as, signature.profile_id) != (seen.shown_as, profile.pk):
        signature.status, signature.decided_at = Signature.Status.PENDING, None
    signature.shown_as, signature.profile = seen.shown_as, profile
    for name, value in _agreed(profile, seen).items():
        setattr(signature, name, value)
    signature.save()
    return signature


# ── Closing one ───────────────────────────────────────────────────────────────────────────────────────────────

def _close(signature, status):
    now = timezone.now()
    signature.status, signature.decided_at = status, now
    signature.text = signature.shown_as = signature.psn_account = ''
    signature.profile = signature.identity_version = None
    signature.save(update_fields=['status', 'decided_at', 'text', 'shown_as', 'psn_account', 'profile', 'identity_version'])
    signature.reports.filter(handled_at=None).update(handled_at=now)
    signature.reports.update(reporter=None, details='')      # what they wrote may quote the answer


def _held(pk, *statuses, **owner):
    return Signature.objects.select_for_update().filter(pk=pk, status__in=statuses, **owner).first()


@transaction.atomic
def withdraw(user, pk):
    """Always allowed: after closing, while switched off, and with the campaign down. True if there was something to erase."""
    signature = _held(pk, *Signature.LIVE, user=user)
    if signature:
        _close(signature, Signature.Status.WITHDRAWN)
    return bool(signature)


# ── The founder's decisions. `version` is the `Signature.version` of what they read. Each says whether it did anything, so a
# second press or an old page does no harm. ─────

def _as_read(pk, version, *statuses):
    signature = _held(pk, *statuses)
    return signature if signature and signature.version == version else None


@transaction.atomic
def approve(pk, version):
    """Only what is still waiting, under a name still agreed to, answering a question still asked."""
    signature = _as_read(pk, version, Signature.Status.PENDING)
    entry = signature and AnniversaryEntry.objects.filter(position=signature.position).first()
    if not entry or not Signature.objects.filter(pk=pk).answering(entry).under_their_name().exists():
        return False
    signature.status, signature.decided_at = Signature.Status.APPROVED, timezone.now()
    signature.save(update_fields=['status', 'decided_at'])
    return True


@transaction.atomic
def decline(pk, version):
    signature = _as_read(pk, version, Signature.Status.PENDING)
    if signature:
        _close(signature, Signature.Status.DECLINED)
    return bool(signature)


@transaction.atomic
def take_down(pk, version):
    signature = _as_read(pk, version, Signature.Status.APPROVED)
    if signature:
        _close(signature, Signature.Status.REMOVED)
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


def report(user, signature, reason, details):
    """False if this member has already reported it."""
    if restriction_service.live_for(user=user).filter(scope__in=restriction_service.SCOPE_COVERS['reports']).exists():
        raise Refused('Your account is currently restricted from sending reports.')
    try:
        with transaction.atomic():
            # Both held, the account first, as a deletion of it does (it then erases the member's own signatures). A take-down or
            # a deletion at the same moment either deals with this report or is seen here.
            if not get_user_model().objects.select_for_update(no_key=True).filter(pk=user.pk).values_list('pk').first():
                raise Refused('That account has been deleted.')
            if _held(signature.pk, Signature.Status.APPROVED) is None:
                raise Refused('That answer is not public any more.')
            SignatureReport.objects.create(signature=signature, reporter=user, reason=reason, details=details)
    except IntegrityError:
        return False
    return True
