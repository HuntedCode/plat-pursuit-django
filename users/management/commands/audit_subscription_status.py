"""
Report where premium and payment disagree. It only reads: it changes no account, record or subscription, and it
messages no member.

Usage:
    python manage.py audit_subscription_status              # report, and mail it to AUDIT_REPORT_EMAIL
    python manage.py audit_subscription_status --no-email   # report only

It asks Stripe and PayPal directly (see `users/services/membership_reconciliation.py`), so nothing has to be
synced first. It refuses to run unless both are in live mode.

There is no option that changes anything, on purpose. Finding a problem and changing somebody's access are
separate steps, and the second one needs a person to look at that member first.

If a provider could not be read, the report says INCOMPLETE and names what is missing, the mail's subject says so
too, and the command exits with an error so that a scheduled run shows as failed.
"""
import logging
from itertools import groupby

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from users.services.membership_reconciliation import FINDINGS, NotLiveMode, reconcile

logger = logging.getLogger('users.management.audit')

COUNTS = [
    ('paying', 'Paying'),
    ('payment_retrying', 'Payment failing, provider still retrying'),
    ('retrying_for_long', 'Payment failing for over 30 days'),
    ('paid_time_left', 'Cancelled, with paid time left'),
    ('gifts', 'Gifts'),
    ('not_checked', 'Not checked'),
]


class Command(BaseCommand):
    help = 'Report where premium access and Stripe/PayPal payments disagree. Read only.'

    def add_arguments(self, parser):
        parser.add_argument('--no-email', action='store_true',
                            help='Do not mail the report to settings.AUDIT_REPORT_EMAIL')

    def handle(self, *args, **options):
        try:
            report = reconcile()
        except NotLiveMode as error:
            raise CommandError(f'Refused: {error}. Nothing was read.') from None

        text = self._render(report)
        self.stdout.write(text)
        if not options['no_email']:
            self._mail(report, text)
        if not report.complete:
            raise CommandError('The report is INCOMPLETE. Do not act on it.')

    @staticmethod
    def _render(report) -> str:
        lines = [f'Membership report, {timezone.now():%Y-%m-%d %H:%M} UTC. Nothing was changed.', '']
        if not report.complete:
            lines += ['INCOMPLETE. Do not act on this report. Could not read:',
                      *(f'  {problem}' for problem in report.problems), '']
        lines.append(f"Premium accounts: {report.counts['premium']}")
        lines += [f'  {label}: {report.counts[key]}' for key, label in COUNTS]

        headings = dict(FINDINGS)
        lines += ['', f'To look at: {len(report.findings)}']
        for kind, findings in groupby(report.findings, key=lambda f: f.kind):
            findings = list(findings)
            lines.append(f'  {headings[kind]}: {len(findings)}')
            for finding in findings:
                who = f'user {finding.user_id}' if finding.user_id else 'no user'
                lines.append(f'    {who}' + (f': {finding.detail}' if finding.detail else ''))
        return '\n'.join(lines)

    def _mail(self, report, text):
        """A mail failure is logged and never hides the report, which has already been printed."""
        recipient = settings.AUDIT_REPORT_EMAIL
        if not recipient:
            return
        topline = f'{len(report.findings)} to look at' if report.complete else 'INCOMPLETE'
        try:
            send_mail(f'PlatPursuit membership report: {topline}', text, None, [recipient], fail_silently=False)
            self.stdout.write('Report mailed.')
        except Exception as error:   # noqa: BLE001 - the text of a mail error quotes the address
            logger.error('Failed to mail the membership report: %s', type(error).__name__)
            self.stdout.write(self.style.ERROR('The report could not be mailed (see logs).'))
