"""
Report where premium and payment disagree. It only reads: it changes no account, record or subscription, and it
messages no member.

Usage:
    python manage.py audit_subscription_status              # report, and mail it to AUDIT_REPORT_EMAIL
    python manage.py audit_subscription_status --no-email   # report only

It asks Stripe and PayPal directly (see `users/services/membership_reconciliation.py`), so nothing has to be
synced first. It refuses to run unless both are in live mode.

There is no option that changes anything, on purpose. `end_expired_memberships` runs the same report every night and
says who would lose access. `correct_membership` changes one member.

If a provider could not be read, the report says INCOMPLETE and names what is missing, the mail's subject says so
too, and the command exits with an error so that a scheduled run shows as failed.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from users.services import membership_report
from users.services.membership_reconciliation import NotLiveMode, reconcile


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

        text = (f'Membership report, {membership_report.stamp()}. Nothing was changed.\n\n'
                + membership_report.render(report))
        self.stdout.write(text)
        if settings.AUDIT_REPORT_EMAIL and not options['no_email']:
            topline = f'{len(report.findings)} to look at' if report.complete else 'INCOMPLETE'
            self.stdout.write('Report mailed.' if membership_report.mail(topline, text)
                              else self.style.ERROR('The report could not be mailed (see logs).'))
        if not report.complete:
            raise CommandError('The report is INCOMPLETE. Do not act on it.')
