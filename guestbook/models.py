"""The anniversary guestbook: one short answer per member per released entry, screened by the founder before it is public.

WHAT WAS AGREED TO NEVER CHANGES IN PLACE. A row holds the exact text, PSN ID and question the member saw in the preview.
There is no editing, and a new PSN ID makes a new row (`services.agree`), so approving a row by its id can only ever
approve what the founder was looking at.

NO DATABASE LINK TO ACCOUNTS OR PROFILES. The links below are Django's alone (`db_constraint=False`), for two reasons:
creating the table takes no lock on two of the busiest tables on the site, and if this code is ever rolled back, older code
that has not heard of these rows can still delete an account. `signals.py` does the erasing instead.

THE ENTRY IS A POSITION, NOT A LINK. An opening deleted and entered again must not take its signatures with it.
"""
from django.conf import settings
from django.core.validators import MaxValueValidator
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from anniversary.models import PLATINUM, AnniversaryEntry

TEXT_MAX = 160
#: The first try, and one more after a decline or a withdrawal.
ATTEMPTS = 2


class GuestbookSettings(models.Model):
    """The two switches. One row at most; none means both are off."""
    accepting = models.BooleanField(
        'accepting signatures', default=False,
        help_text='Members can sign released entries. Off: nobody can sign. Withdrawing and reporting still work.')
    showing = models.BooleanField(
        'showing signatures', default=False,
        help_text='Approved signatures are public on their entries. Off: none are, whatever was approved.')
    first_accepted_at = models.DateTimeField(
        'signing first opened', null=True, blank=True, editable=False,
        help_text='Kept by the site, and not moved by switching off and on again. Signing closes seven full days after this '
                  'or after the last two trophies opened, whichever is later.')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = 'guestbook switches'
        constraints = [models.CheckConstraint(condition=Q(pk=1), name='guestbook_one_row_of_switches')]

    def __str__(self):
        return 'Guestbook switches'

    @classmethod
    def load(cls):
        return cls.objects.first() or cls()

    def save(self, *args, **kwargs):
        self.pk = 1
        if self.accepting and not self.first_accepted_at:
            self.first_accepted_at = timezone.now()
        super().save(*args, **kwargs)


class SignatureQuerySet(models.QuerySet):
    def live(self):
        """Waiting or approved: the one a member currently has on an entry."""
        return self.filter(status__in=Signature.LIVE)

    @staticmethod
    def _as_agreed():
        """The same account, PSN profile and PSN ID that was agreed to, with a public history."""
        from trophies.models import Profile
        return Exists(Profile.objects.filter(
            pk=OuterRef('profile_id'), user_id=OuterRef('user_id'), is_linked=True, psn_history_public=True,
            display_psn_username=OuterRef('shown_as')))

    def under_their_name(self):
        """As agreed to, and no change in between. Asked on every read, so a change the signal never saw hides the signature
        all the same."""
        return self.filter(self._as_agreed(), lapsed_at=None)

    def no_longer_theirs(self):
        """Not as agreed to, and not marked yet."""
        return self.filter(~self._as_agreed(), lapsed_at=None)

    def answering(self, entry):
        """Written for the question `entry` asks now. An answer is never shown under a question it did not answer."""
        return self.filter(position=entry.position, question=entry.prompt).exclude(question='')

    def public_on(self, entry):
        return self.filter(status=Signature.Status.APPROVED).answering(entry).under_their_name()


class Signature(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for review'
        APPROVED = 'approved', 'Approved'
        DECLINED = 'declined', 'Declined'
        WITHDRAWN = 'withdrawn', 'Withdrawn by the member'
        REMOVED = 'removed', 'Taken down'

    LIVE = (Status.PENDING, Status.APPROVED)

    position = models.PositiveSmallIntegerField('entry', choices=AnniversaryEntry.POSITIONS)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False, related_name='+')
    profile = models.ForeignKey('trophies.Profile', on_delete=models.DO_NOTHING, db_constraint=False, related_name='+')
    attempt = models.PositiveSmallIntegerField(validators=[MaxValueValidator(ATTEMPTS)])

    text = models.CharField('answer', max_length=TEXT_MAX, blank=True, help_text='Erased when declined, taken down or withdrawn.')
    shown_as = models.CharField('PSN ID', max_length=16, blank=True, help_text='As agreed to. Erased with the answer.')
    question = models.CharField(max_length=240, help_text='As it was when answered.')

    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    consent_version = models.PositiveSmallIntegerField(help_text='Which wording of the agreement was accepted.')
    consented_at = models.DateTimeField('agreed')
    lapsed_at = models.DateTimeField(
        'hidden since', null=True, blank=True,
        help_text='The PSN ID, link or privacy changed. Hidden until the member agrees again.')
    created_at = models.DateTimeField('signed', default=timezone.now)
    decided_at = models.DateTimeField('closed or approved', null=True, blank=True)

    objects = SignatureQuerySet.as_manager()

    class Meta:
        ordering = ['-pk']
        constraints = [
            models.UniqueConstraint(fields=['user', 'position'], condition=Q(status__in=['pending', 'approved']),
                                    name='guestbook_one_live_signature'),
            models.UniqueConstraint(fields=['user', 'position', 'attempt'], name='guestbook_each_attempt_once'),
            models.CheckConstraint(condition=Q(attempt__gte=1, attempt__lte=ATTEMPTS), name='guestbook_attempts_in_range'),
            models.CheckConstraint(condition=Q(position__lte=PLATINUM), name='guestbook_position_in_range'),
            # The promise that closed text is gone, kept by the database rather than by every caller remembering.
            models.CheckConstraint(condition=Q(status__in=['pending', 'approved']) & ~Q(text='') & ~Q(shown_as='')
                                   | ~Q(status__in=['pending', 'approved']) & Q(text='', shown_as=''),
                                   name='guestbook_closed_text_is_erased'),
        ]
        indexes = [models.Index(fields=['position', 'status', '-id'], name='guestbook_by_entry')]

    def __str__(self):
        """Goes into the admin's permanent log, so it never holds the answer or the PSN ID."""
        return f'Signature {self.pk} on {self.get_position_display()}'

    @property
    def is_live(self):
        return self.status in self.LIVE


class SignatureReport(models.Model):
    """One member asking the founder to look at one public signature."""
    class Reason(models.TextChoices):
        ABUSE = 'abuse', 'Abusive or hateful'
        PRIVATE = 'private', 'Gives away private information'
        SPOILER = 'spoiler', 'Spoils a game'
        SPAM = 'spam', 'Spam or a scam'
        OTHER = 'other', 'Something else'

    signature = models.ForeignKey(Signature, on_delete=models.CASCADE, related_name='reports')
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False, null=True,
                                 blank=True, related_name='+')
    reason = models.CharField(max_length=8, choices=Reason.choices)
    details = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField('sent', default=timezone.now)
    handled_at = models.DateTimeField('dealt with', null=True, blank=True)

    class Meta:
        ordering = ['-pk']
        constraints = [models.UniqueConstraint(fields=['signature', 'reporter'], name='guestbook_one_report_each')]

    def __str__(self):
        return f'Report {self.pk} on signature {self.signature_id}'
