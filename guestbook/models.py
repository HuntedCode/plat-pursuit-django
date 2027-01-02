"""The anniversary guestbook: one short answer per member per released entry, screened by the founder before it is public.

A TIME CAPSULE. A signature is what the member saw and agreed to on the day: the answer, the question, their PSN ID and the date. It is a
copy, not a link. Renaming, going private, unlinking or linking another PSN account changes nothing about it, and nothing
here is read or written when they do. There is no editing.

IT BELONGS TO THE WEBSITE ACCOUNT, which can withdraw it at any time, with or without a PSN account.

THE DATABASE ERASES WITH THE ACCOUNT. The links to accounts are the database's own `ON DELETE CASCADE` (migration 0001), which is why the
fields below say `DO_NOTHING` and `db_constraint=False`: Django is to leave it alone. So any way of deleting an account
erases its signatures, previews and reports with it or fails whole, older code after a rollback included.

AN AGREEMENT HOLDS UNTIL THE NEXT RECOVERY. A restored backup can bring back what was withdrawn since, and nobody can tell which. So every
recovery has a mark of its own (`GuestbookSettings.recovery`), an agreement carries the mark it was made under, and with any other mark it is
hidden until its writer agrees again. A mark and not a time: clocks can be wrong, and a second restore can bring back an earlier recovery.

THE ENTRY IS A POSITION, NOT A LINK. An opening deleted and entered again must not take its signatures with it.
"""
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator
from django.db import connection, models, transaction
from django.db.models import Q
from django.utils import timezone

from anniversary.models import PLATINUM, AnniversaryEntry

TEXT_MAX = 160
#: The first try, and one more after a decline or a withdrawal.
ATTEMPTS = 2


class GuestbookSettings(models.Model):
    """The two switches. One row at most; none means both are off."""
    accepting = models.BooleanField(
        'accepting signatures', default=False,
        help_text='Members can sign released entries, until the day signing closes. Off: nobody can sign. Withdrawing and reporting still work.')
    showing = models.BooleanField(
        'showing signatures', default=False,
        help_text='Approved signatures are public on their entries. Off: none are, whatever was approved.')
    recovery = models.CharField(
        max_length=32, default='', blank=True, editable=False,
        help_text='A random mark, new with every run of recover_guestbook. Signatures agreed to under any other are hidden.')
    recovered_at = models.DateTimeField(
        'last recovered', null=True, blank=True, editable=False,
        help_text='When recover_guestbook last ran, after the database was restored. What was there is hidden until its writers '
                  'agree again. Nothing depends on this time.')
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
        """Saves the switches. The last recovery stays as it is in the row, whatever this copy says: only `recover` changes it."""
        self.hold()
        self.pk = 1
        for name, kept in (type(self).objects.filter(pk=1).values('recovery', 'recovered_at').first() or {}).items():
            setattr(self, name, kept)
        super().save(*args, **kwargs)

    @classmethod
    @transaction.atomic
    def recover(cls):
        """Both switches off, and every agreement up to now no longer counts."""
        cls.hold()
        cls(accepting=False, showing=False).save()
        cls.objects.update(recovery=uuid.uuid4().hex, recovered_at=timezone.now())


def _of_account(**options):
    """A link the database itself follows when the account is deleted (migration 0001)."""
    return models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False, related_name='+', **options)


class OpenPreview(models.Model):
    """Which preview of an entry is a member's newest: the only one they can agree to, and only once. Never holds the words. Here and not in
    the cache, which can lose things or fail without saying so."""
    user = _of_account()
    position = models.PositiveSmallIntegerField('entry', choices=AnniversaryEntry.POSITIONS)
    serial = models.UUIDField(default=uuid.uuid4)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'position'], name='guestbook_one_open_preview')]

    def __str__(self):
        return f'Open preview {self.pk}'


class SignatureQuerySet(models.QuerySet):
    def live(self):
        """Waiting or approved: the one a member currently has on an entry."""
        return self.filter(status__in=Signature.LIVE)

    def answering(self, entry):
        """Written for the question `entry` asks now. An answer is never shown under a question it did not answer."""
        return self.filter(position=entry.position, question=entry.prompt).exclude(question='')

    def agreed_since(self, recovery):
        """Agreed to after the recovery with this mark, or ever, if there was none."""
        return self.filter(recovery=recovery)

    def public_on(self, entry, recovery):
        return self.filter(status=Signature.Status.APPROVED).answering(entry).agreed_since(recovery)


class Signature(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for review'
        APPROVED = 'approved', 'Approved'
        DECLINED = 'declined', 'Declined'
        WITHDRAWN = 'withdrawn', 'Withdrawn by the member'
        REMOVED = 'removed', 'Taken down'

    LIVE = (Status.PENDING, Status.APPROVED)

    position = models.PositiveSmallIntegerField('entry', choices=AnniversaryEntry.POSITIONS)
    user = _of_account()
    attempt = models.PositiveSmallIntegerField(validators=[MaxValueValidator(ATTEMPTS)])

    text = models.CharField('answer', max_length=TEXT_MAX, blank=True, help_text='Erased when declined, taken down or withdrawn.')
    shown_as = models.CharField('PSN ID', max_length=16, blank=True, help_text='As it was on the day. Erased with the answer.')
    signed_on = models.DateField('signed', null=True, blank=True, help_text='The day in US Eastern, as agreed to. Erased with the answer.')
    question = models.CharField(max_length=240, help_text='As it was when answered.')

    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    consent_version = models.PositiveSmallIntegerField(help_text='Which wording of the agreement was accepted.')
    consented_at = models.DateTimeField('agreed', null=True, blank=True, help_text='The last time. Later than the day signed only after a recovery. '
                                                                                   'Erased with the answer.')
    recovery = models.CharField(max_length=32, default='', blank=True, editable=False, help_text='The mark of the last recovery when it was agreed to.')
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
            models.CheckConstraint(condition=Q(status__in=['pending', 'approved'], signed_on__isnull=False, consented_at__isnull=False) & ~Q(text='') & ~Q(shown_as='')
                                   | ~Q(status__in=['pending', 'approved']) & Q(text='', shown_as='', signed_on=None, consented_at=None),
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
        """Changes with every decision and every new agreement. What the founder's decision was made on (`services.approve` and the rest)."""
        return f'{self.status}/{self.consented_at.timestamp() if self.consented_at else ""}/{self.recovery}'


class SignatureReport(models.Model):
    """One member asking the founder to look at one public signature. What they wrote goes once it is dealt with. The rest stops a second one
    from the same member, and goes when the signature is closed or either account is deleted."""
    class Reason(models.TextChoices):
        ABUSE = 'abuse', 'Abusive or hateful'
        PRIVATE = 'private', 'Gives away private information'
        SPOILER = 'spoiler', 'Spoils a game'
        SPAM = 'spam', 'Spam or a scam'
        OTHER = 'other', 'Something else'

    signature = models.ForeignKey(Signature, on_delete=models.DO_NOTHING, db_constraint=False, related_name='reports')
    reporter = _of_account()
    reason = models.CharField(max_length=8, choices=Reason.choices)
    details = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField('sent', default=timezone.now)
    handled_at = models.DateTimeField('dealt with', null=True, blank=True)

    class Meta:
        ordering = ['-pk']
        constraints = [models.UniqueConstraint(fields=['signature', 'reporter'], name='guestbook_one_report_each')]

    def __str__(self):
        return f'Report {self.pk} on signature {self.signature_id}'
