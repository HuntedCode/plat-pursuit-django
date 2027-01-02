"""What happens to signatures when the account or the PSN profile behind them changes.

A CHANGE OF NAME, LINK OR PRIVACY HIDES A SIGNATURE UNTIL THE MEMBER AGREES AGAIN, even if it changes straight back. Reading
checks the present (`under_their_name`); only a mark made at the moment of the change can remember the past.

THE DATABASE IS ASKED, NEVER THE PROFILE IN HAND. Sync jobs save a single field from a copy they may have read before the member
linked, so the rest of that copy can be out of date, and judging by it would hide signatures nobody touched.

THE SYNC MUST NOT FAIL FOR THIS, or slow down. It marks a hunter's history public after nearly every PSN call, which can hide
nothing and so costs nothing here. A mark that cannot be made is logged and left: the read-time check still hides whatever does
not match.
"""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

from .models import Signature, SignatureReport

logger = logging.getLogger(__name__)

_IDENTITY = {'user', 'user_id', 'is_linked', 'psn_history_public', 'display_psn_username'}


@receiver(post_save, sender='trophies.Profile', dispatch_uid='guestbook_hide_after_identity_change')
def hide_after_identity_change(instance, created, raw=False, update_fields=None, **kwargs):
    if raw or created:
        return
    if update_fields is not None:
        saved = _IDENTITY & set(update_fields)
        if not saved or (saved == {'psn_history_public'} and instance.psn_history_public):
            return
    try:
        with transaction.atomic():
            Signature.objects.live().filter(profile_id=instance.pk).no_longer_theirs().update(lapsed_at=timezone.now())
    except Exception:
        logger.exception('Guestbook signatures could not be marked after profile %s changed.', instance.pk)


@receiver(post_delete, sender=settings.AUTH_USER_MODEL, dispatch_uid='guestbook_erase_with_account')
def erase_with_account(instance, **kwargs):
    """In the deletion's own transaction, and after the account's row is gone, so nothing can be signed behind it. Not
    guarded: an account deletion that cannot erase these must fail and be tried again, not finish and leave them."""
    Signature.objects.filter(user_id=instance.pk).delete()
    SignatureReport.objects.filter(reporter_id=instance.pk).update(reporter=None, details='')
