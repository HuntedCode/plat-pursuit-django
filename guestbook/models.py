"""The anniversary guestbook: one short answer per member per released entry, screened by the founder before it is public.

THE WORDS NEVER CHANGE. A row holds the exact text, PSN ID and question the member saw in the preview, and there is no editing. Only
agreeing again under a new PSN ID changes the name on it, which sends it back to review and gives it another `version`, so a
decision can only ever be about what the founder was looking at.

WHO SAID IT IS DECIDED BY PSN'S OWN ACCOUNT NUMBER, which a member cannot change, and not by the name or our profile row: a
name can be given up and taken by somebody else. If the number differs the signature is hidden, whatever else matches.

THE DATABASE KEEPS WATCH, NOT THIS CODE. Two triggers (migrations 0002 and 0003) count every change to who a profile is, and
erase with the account. So the count is saved with the change or neither is, and older code after a rollback, a bulk update
and a hand-written query are all seen. `watch.py` checks that they are there.

NO DATABASE LINK TO ACCOUNTS OR PROFILES. The links below are Django's alone (`db_constraint=False`), so older code that has
not heard of these rows can still delete an account.

THE ENTRY IS A POSITION, NOT A LINK. An opening deleted and entered again must not take its signatures with it.
"""
from django.conf import settings
from django.core.validators import MaxValueValidator
from django.db import connection, models, transaction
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

    @classmethod
    def hold(cls):
        """Nobody else can save the switches until this transaction ends. The table and not the row: the first save has no row
        to lock yet. Readers never wait."""
        with connection.cursor() as cursor:
            cursor.execute(f'LOCK TABLE {connection.ops.quote_name(cls._meta.db_table)} IN SHARE ROW EXCLUSIVE MODE')

    @transaction.atomic
    def save(self, *args, **kwargs):
        """The first time signing opened is kept from the saved row, never from this copy, which may be older."""
        self.hold()
        self.pk = 1
        kept = type(self).objects.filter(pk=1).values_list('first_accepted_at', flat=True).first()
        self.first_accepted_at = kept or self.first_accepted_at or (timezone.now() if self.accepting else None)
        super().save(*args, **kwargs)


class IdentityVersion(models.Model):
    """How many times who a PSN profile is has changed: its PSN account, PSN ID, link or privacy. Counted by the database itself
    (migration 0002), so a change that is undone is remembered too. A profile with no row has not changed since the
    guestbook was added."""
    profile = models.OneToOneField('trophies.Profile', on_delete=models.DO_NOTHING, db_constraint=False, primary_key=True,
                                   related_name='+')
    number = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f'Profile {self.pk}, version {self.number}'

    @classmethod
    def of(cls, profile):
        return cls.objects.filter(pk=profile.pk).values_list('number', flat=True).first() or 0


class SignatureQuerySet(models.QuerySet):
    def live(self):
        """Waiting or approved: the one a member currently has on an entry."""
        return self.filter(status__in=Signature.LIVE)

    @staticmethod
    def _theirs():
        """The same PSN account, PSN ID and account here that were agreed to, with a public history, and no change in between."""
        from trophies.models import Profile
        return Exists(Profile.objects.filter(
            pk=OuterRef('profile_id'), user_id=OuterRef('user_id'), is_linked=True, psn_history_public=True,
            display_psn_username=OuterRef('shown_as'), account_id=OuterRef('psn_account')
        )) & Exists(IdentityVersion.objects.filter(pk=OuterRef('profile_id'), number=OuterRef('identity_version')))

    def under_their_name(self):
        return self.filter(self._theirs())

    def with_theirs(self):
        """Each with `is_theirs`: would `under_their_name` keep it?"""
        return self.annotate(is_theirs=self._theirs())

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
    profile = models.ForeignKey('trophies.Profile', on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True,
                                related_name='+')
    attempt = models.PositiveSmallIntegerField(validators=[MaxValueValidator(ATTEMPTS)])

    text = models.CharField('answer', max_length=TEXT_MAX, blank=True, help_text='Erased when declined, taken down or withdrawn.')
    shown_as = models.CharField('PSN ID', max_length=16, blank=True, help_text='As agreed to. Erased with the answer.')
    psn_account = models.CharField('PSN account', max_length=20, blank=True, help_text="PSN's own number for the account. Never shown. "
                                                                                       'Erased with the answer.')
    question = models.CharField(max_length=240, help_text='As it was when answered.')

    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    consent_version = models.PositiveSmallIntegerField(help_text='Which wording of the agreement was accepted.')
    consented_at = models.DateTimeField('agreed')
    identity_version = models.PositiveIntegerField(
        null=True, blank=True, help_text='The identity agreed to (`IdentityVersion`). Empty: held until the member agrees again.')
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
            models.CheckConstraint(condition=Q(status__in=['pending', 'approved'], profile__isnull=False) & ~Q(text='') & ~Q(shown_as='')
                                   & ~Q(psn_account='')
                                   | ~Q(status__in=['pending', 'approved']) & Q(text='', shown_as='', psn_account='', profile=None),
                                   name='guestbook_closed_text_is_erased'),
        ]
        indexes = [models.Index(fields=['position', 'status', '-id'], name='guestbook_by_entry')]

    def __str__(self):
        """Goes into the admin's permanent log, so it never holds the answer or the PSN ID."""
        return f'Signature {self.pk} on {self.get_position_display()}'

    @property
    def is_live(self):
        return self.status in self.LIVE

    @property
    def version(self):
        """Changes whenever there is something new to look at. What a decision was made on (`services.approve` and the rest)."""
        return f'{self.status}/{self.identity_version}/{self.consented_at.timestamp()}'


class SignatureReport(models.Model):
    """One member asking the founder to look at one public signature. `details` goes once it is dealt with, and `reporter`,
    which stops a second one from the same member, once the signature is closed."""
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
