"""The access rule: does what a member paid for still cover them today?

Pure decisions. Nothing here reads the database, calls a provider or changes anything, so the same answer can
be given by anything that needs it: the payment events, the membership report. The evidence is gathered elsewhere
(`stripe_evidence`, `paypal_service`).

Three answers, and the third matters most. UNKNOWN means the evidence is missing, incomplete or contradicts
itself. It must never be treated as END: whoever acts on a verdict leaves an UNKNOWN member alone and says so.

What the rule rests on is the PAID-THROUGH date, the end of the time that was actually paid for:
  - Stripe: the latest period end on the subscription's PAID invoices. Not the billing period end, which moves
    forward when a renewal is attempted, whether or not it is paid.
  - PayPal: the last successful payment plus one billing cycle of the plan. PayPal stops giving a next billing
    date once a subscription is cancelled, so there is nothing to read, only this to work out.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Iterable, Optional

from dateutil.relativedelta import relativedelta
from django.utils.dateparse import parse_datetime

from users.constants import PAYPAL_PLAN_CYCLE

KEEP, END, UNKNOWN = 'keep', 'end', 'unknown'

#: PayPal retries a failed renewal every five days, twice. One day is added because our date and PayPal's can
#: differ by a day. Counted from the PAID-THROUGH date, never from a failure, so neither a repeated event nor a
#: later failed attempt can restart it.
PAYPAL_RECOVERY_WINDOW = timedelta(days=11)

#: How far past its paid-through date an ACTIVE PayPal subscription may be before that contradicts "active".
PAYPAL_RENEWAL_MARGIN = timedelta(days=2)

#: Stripe's own retries last two weeks. Beyond this a `past_due` member keeps access but should be looked at.
STRIPE_RETRY_LONG = timedelta(days=30)

#: Memberships whose paid time was over before this are settled by staff, with their own arrangements for telling
#: the member. No payment event may end one. A member who pays again has a later date, so the rule applies to them.
SETTLED_BY_STAFF_BEFORE = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)

#: Since when unpaid time is left out of a member's tenure. Time they could already see before this stays theirs.
TENURE_RULE_FROM = datetime(2026, 12, 21, tzinfo=dt_timezone.utc)

STRIPE_LIVE = frozenset({'active', 'trialing', 'past_due'})
STRIPE_STOPPED = frozenset({'canceled', 'unpaid'})
#: A checkout whose first payment never succeeded. It was never a membership, so it is not evidence either way.
STRIPE_NEVER_STARTED = frozenset({'incomplete', 'incomplete_expired'})
PAYPAL_STOPPED = frozenset({'CANCELLED', 'SUSPENDED', 'EXPIRED'})


@dataclass(frozen=True)
class Verdict:
    answer: str
    reason: str
    until: Optional[datetime] = None   # the date the answer rests on, when there is one


def moment(value) -> Optional[datetime]:
    """A provider's timestamp (unix seconds or ISO text) as an aware datetime, or None if it is unusable."""
    if isinstance(value, bool) or not value:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=dt_timezone.utc)
        parsed = parse_datetime(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_timezone.utc)


def stripe_paid_through(paid_invoices: Optional[Iterable[dict]]) -> Optional[datetime]:
    """The latest period end on these PAID invoices, or None when it cannot be worked out.

    A negative line is a credit: time they had paid for and gave back, by changing plan. It runs from the change to
    the end of the time that was paid for, so that time ends where the credit begins. An invoice whose lines were
    cut short could be hiding the date that matters, so the whole answer becomes None.
    """
    paid, given_back = [], []
    for invoice in paid_invoices or ():
        lines = invoice.get('lines') or {}
        if lines.get('has_more'):
            return None
        for line in lines.get('data') or ():
            period = line.get('period') or {}
            start, end = moment(period.get('start')), moment(period.get('end'))
            if end:
                (paid if (line.get('amount') or 0) >= 0 else given_back).append((start, end))
    ends = []
    for start, end in paid:
        # The new plan's line can cover the same time as the credit. It starts with it, so it is not cut short.
        cuts = [cut for cut, credited_to in given_back if credited_to == end and cut and start and start < cut]
        ends.append(min([end, *cuts]))
    return max(ends, default=None)


def paypal_paid_through(subscription: dict) -> Optional[datetime]:
    """The last successful payment plus one billing cycle, or None when it cannot be worked out."""
    info = subscription.get('billing_info') or {}
    paid_at = moment((info.get('last_payment') or {}).get('time'))
    cycle = PAYPAL_PLAN_CYCLE.get(subscription.get('plan_id'))
    if paid_at is None or cycle is None:
        return None
    end = paid_at + (relativedelta(years=1) if cycle == 'year' else relativedelta(months=1))
    # A subscription begun on the 31st is paid on the 28th in February. Counting on from the 28th would end the
    # next month three days short, so a payment on the last day of a month keeps the day it began on.
    started = moment(subscription.get('start_time'))
    last_day_of_month = (paid_at + timedelta(days=1)).month != paid_at.month
    if started and last_day_of_month and started.day > end.day:
        end += relativedelta(day=started.day)   # relativedelta stops at the end of a shorter month
    return end


def _covered_until(paid_through: Optional[datetime], now: datetime) -> Verdict:
    """The provider has stopped collecting, so access lasts exactly as long as the paid time."""
    if paid_through is None:
        return Verdict(UNKNOWN, 'no_paid_date')
    if paid_through > now:
        return Verdict(KEEP, 'paid_time_left', paid_through)
    return Verdict(END, 'paid_time_over', paid_through)


def judge_stripe(subscription: dict, paid_invoices: Optional[Iterable[dict]], now: datetime) -> Verdict:
    """`paid_invoices` is not needed for a member who is paying. None means they were not read."""
    status = subscription.get('status')
    if status in ('active', 'trialing'):
        if subscription.get('pause_collection'):
            return Verdict(UNKNOWN, 'collection_paused')
        return Verdict(KEEP, 'paying')
    if status == 'past_due':
        # Dated by what was paid. The billing period has already moved on to the one that is not paid for.
        since = stripe_paid_through(paid_invoices)
        long = since is not None and now - since > STRIPE_RETRY_LONG
        return Verdict(KEEP, 'retrying_for_long' if long else 'payment_retrying', since)
    if status in STRIPE_STOPPED:
        return _covered_until(stripe_paid_through(paid_invoices), now)
    return Verdict(UNKNOWN, 'unexpected_status')


def judge_paypal(subscription: dict, now: datetime) -> Verdict:
    status = subscription.get('status')
    paid_through = paypal_paid_through(subscription)
    if status in PAYPAL_STOPPED:
        return _covered_until(paid_through, now)
    if status != 'ACTIVE':
        return Verdict(UNKNOWN, 'unexpected_status')
    if paid_through is None:
        return Verdict(UNKNOWN, 'no_paid_date')

    if not _paypal_is_failing(subscription):
        if now > paid_through + PAYPAL_RENEWAL_MARGIN:
            return Verdict(UNKNOWN, 'active_but_paid_time_over', paid_through)
        return Verdict(KEEP, 'paying', paid_through)

    deadline = paid_through + PAYPAL_RECOVERY_WINDOW
    if now <= deadline:
        return Verdict(KEEP, 'payment_retrying', deadline)
    failure = (subscription.get('billing_info') or {}).get('last_failed_payment') or {}
    next_retry = moment(failure.get('next_payment_retry_time'))
    if next_retry and next_retry > now:
        return Verdict(UNKNOWN, 'retrying_past_the_window', deadline)
    return Verdict(END, 'recovery_window_over', deadline)


def _paypal_is_failing(subscription: dict) -> bool:
    info = subscription.get('billing_info') or {}
    if info.get('failed_payments_count'):
        return True
    try:
        if float((info.get('outstanding_balance') or {}).get('value') or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass   # An amount we cannot read is no proof of a failure, and only a proven failure can lead to END.
    # PayPal may keep showing an old failure after a later success, so only a newer one counts.
    failed_at = moment((info.get('last_failed_payment') or {}).get('time'))
    paid_at = moment((info.get('last_payment') or {}).get('time'))
    return failed_at is not None and (paid_at is None or failed_at > paid_at)


def best_verdict(verdicts: Iterable[Verdict]) -> Verdict:
    """The answer for a member with several subscriptions: END only when every one of them says END.

    One that goes on comes before one that has stopped with paid time left, because only the first has no end. After
    that the furthest date counts.
    """
    verdicts = list(verdicts)
    if not verdicts:
        return Verdict(UNKNOWN, 'no_subscription_found')
    for answer in (KEEP, UNKNOWN, END):
        matching = [v for v in verdicts if v.answer == answer]
        if matching:
            return max(matching, key=lambda v: (v.reason != 'paid_time_left', v.until.timestamp() if v.until else 0))
    raise ValueError(f'Unexpected verdicts: {verdicts}')
