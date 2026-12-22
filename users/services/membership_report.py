"""The membership report as text, and as a mail to the operator. Two commands print it and send it."""
import logging
from itertools import groupby

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from users.services.membership_expiry import MAX_ENDINGS, Night
from users.services.membership_reconciliation import FINDINGS, Report

logger = logging.getLogger('users.management.audit')

COUNTS = [
    ('paying', 'Paying'),
    ('payment_retrying', 'Payment failing, provider still retrying'),
    ('retrying_for_long', 'Payment failing for over 30 days'),
    ('paid_time_left', 'Cancelled, with paid time left'),
    ('gifts', 'Gifts'),
    ('not_checked', 'Not checked'),
]


def render(report: Report) -> str:
    lines = []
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


def render_night(night: Night) -> str:
    lines = [f"Endings: {'SWITCHED ON' if night.switched_on else 'report only, nobody is ended'}"]
    if night.blocked:
        lines.append(f"  Nobody {'was' if night.switched_on else 'would be'} ended: {night.blocked}.")
    lines.append(f'  On the list: {len(night.outcomes)} (limit {MAX_ENDINGS})')
    lines += [f'    user {o.user_id}: {o.result}. {o.detail}' for o in night.outcomes]
    return '\n'.join(lines)


def stamp() -> str:
    return f'{timezone.now():%Y-%m-%d %H:%M} UTC'


def mail(topline: str, text: str) -> bool:
    """Whether it went out. A failure is logged and never raised, because the report has already been printed."""
    try:
        return bool(send_mail(f'PlatPursuit membership report: {topline}', text, None, [settings.AUDIT_REPORT_EMAIL],
                              fail_silently=False))
    except Exception as error:   # noqa: BLE001 - the text of a mail error quotes the address
        logger.error('Failed to mail the membership report: %s', type(error).__name__)
        return False
