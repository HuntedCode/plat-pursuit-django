"""
The nightly membership check: the membership report, and who loses access because their paid time is over.

Usage:
    python manage.py end_expired_memberships      # a step of `nightly`. Mails the report to AUDIT_REPORT_EMAIL

REPORT ONLY unless MEMBERSHIP_ENDINGS_ENABLED is 'True' in the environment of the service it runs on. Switched on, it
ends the members it lists as "would end", and even then nobody if the run is incomplete or the list is longer than
the limit. The rules are in `users/services/membership_expiry.py`.

It exits with an error when the run is incomplete or the report could not be mailed, so `nightly` shows as failed. A
night like that does not count as observed.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from users.services import membership_expiry, membership_report
from users.services.membership_reconciliation import NotLiveMode, reconcile


class Command(BaseCommand):
    help = 'The membership report, and who loses access because their paid time is over. Report only by default.'

    def handle(self, *args, **options):
        try:
            report = reconcile()
        except NotLiveMode as error:
            raise CommandError(f'Refused: {error}. Nothing was read.') from None
        night = membership_expiry.run(report)

        text = '\n\n'.join([f'Nightly membership check, {membership_report.stamp()}.',
                            membership_report.render_night(night), membership_report.render(report)])
        self.stdout.write(text)
        mailed = bool(settings.AUDIT_REPORT_EMAIL) and membership_report.mail(self._topline(report, night), text)

        problems = []
        if not report.complete or not night.complete:
            problems.append('the run is INCOMPLETE')
        if not mailed:
            problems.append('the report was not mailed')
        if problems:
            raise CommandError(f"This night does not count: {' and '.join(problems)}.")

    @staticmethod
    def _topline(report, night) -> str:
        ended = sum(outcome.result == membership_expiry.ENDED for outcome in night.outcomes)
        parts = [f'{len(report.findings)} to look at', f'{ended} ended' if night.switched_on else 'report only']
        if not report.complete or not night.complete:
            parts.insert(0, 'INCOMPLETE')
        # Somebody who paid and has nothing cannot wait until it is read by chance.
        without = sum(finding.kind == 'paid_without_premium' for finding in report.findings)
        if without:
            parts.insert(0, f'ACT TODAY, {without} paid without access')
        return ', '.join(parts)
