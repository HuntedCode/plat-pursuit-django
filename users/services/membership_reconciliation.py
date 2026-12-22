"""Compare who has premium with who is paying, by asking Stripe and PayPal. READ ONLY.

It looks in both directions: premium nobody pays for, and payments that give nobody premium. It writes nothing,
messages no member and cancels nothing. What to do about a finding is a person's decision.

It also lists the payment events that were never handled, because nothing else asks for those again once the
provider has stopped sending them (`payment_events`), and the members who were never told their membership ended.

Two rules shape it:
  - AN INCOMPLETE ANSWER IS NEVER A CLEAN ONE. Whatever could not be read is named in `Report.problems`. If a
    list or a subscription is missing, nobody is called unpaid: it could be the very payment that covers them,
    through a link we have no record of. Anyone not shown to be paying is counted as not checked. One member's
    unreadable invoices say nothing about anybody else, so then it is only that member.
  - NOTHING PERSONAL COMES OUT. Findings carry our internal user id, a status and dates. Never an email, a name
    or a provider's id, because this output is mailed and logged.

The local dj-stripe copy is not trusted as evidence. Every decision rests on what Stripe says now, and the copy
is only compared with it, because that copy is what the webhook handlers read.
"""
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

import stripe
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from djstripe.models import Customer, Subscription

from users.models import CustomUser, MembershipEnding
from users.services.access_rule import (
    END, KEEP, PAYPAL_STOPPED, STRIPE_LIVE, STRIPE_NEVER_STARTED, STRIPE_STOPPED, UNKNOWN, Verdict,
    best_verdict, judge_paypal, judge_stripe, moment, paypal_paid_through,
)
from users.services.payment_events import unfinished_events
from users.services.paypal_service import PayPalService
from users.services.stripe_evidence import stripe_list
from users.services.subscription_service import SubscriptionService

logger = logging.getLogger('users.services.reconciliation')

#: The longest anybody can pay for at once. An older payment covers nothing, whatever plan it was for.
LONGEST_CYCLE = timedelta(days=366)

#: An event younger than this may still be handled any moment, so it says nothing yet. The same goes for an email.
EVENT_SETTLING_TIME = timedelta(hours=1)

#: A live subscription that we cannot place may be the payment of somebody whose paid time seems to be over.
SOMEBODY_PAYS = 'somebody is paying for a subscription that belongs to no member we know'
#: Stripe and PayPal both stop sending an event again about three days after the first time.
PROVIDER_RETRIES = timedelta(days=3)

#: Findings a person should look at, in the order they are reported: (kind, heading).
FINDINGS = [
    ('event_not_handled', 'A payment event we could not handle'),
    ('ending_not_told', 'A membership ended and the email about it did not go out'),
    ('no_longer_paid', 'Premium, but the paid time is over'),
    ('paid_without_premium', 'Paid for, but no premium'),
    ('gift_without_premium', 'Marked as a gift, but no premium'),
    ('no_member', 'A live subscription with no member'),
    ('unknown', 'Cannot be decided, so leave access alone'),
    ('unclassified', 'Premium with no provider and no gift mark'),
    ('several_live', 'More than one live subscription'),
    ('shared_link', 'One payment record linked to several members'),
    ('wrong_provider', 'Paying through a different provider than we recorded'),
    ('wrong_customer', 'Paying under a different Stripe customer than we recorded'),
    ('not_linked', 'A PayPal subscription we had no link to'),
    ('retrying_for_long', 'Stripe has been retrying a payment for over 30 days'),
    ('flag_differs', 'The profile premium flag disagrees with the account'),
    ('copy_is_behind', 'Our copy of a Stripe subscription is out of date'),
]


class NotLiveMode(Exception):
    """The site is not pointed at both providers' live accounts, so there is nothing true to compare."""


@dataclass(frozen=True)
class Finding:
    kind: str
    user_id: Optional[int]
    detail: str
    #: Why nothing may end on the strength of this report: for this member, or for anybody if it names no member.
    hold: str = ''


@dataclass
class Report:
    counts: Counter = field(default_factory=Counter)
    findings: list = field(default_factory=list)
    problems: list = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.problems

    def add(self, kind, user_id, detail='', hold=''):
        self.findings.append(Finding(kind, user_id, detail, hold))


@dataclass
class _Member:
    id: int
    premium: bool
    provider: str
    customer_id: str
    paypal_id: str
    gifted: bool
    stripe: list = field(default_factory=list)      # Stripe subscriptions, as dicts
    paypal: list = field(default_factory=list)      # PayPal subscriptions, as dicts
    shared_link: bool = False                       # the same provider record points at somebody else too
    unreachable: bool = False                       # something that could concern them could not be read


def require_live_mode():
    key = settings.STRIPE_SECRET_KEY or ''
    if settings.STRIPE_MODE != 'live' or not key.startswith(('sk_live_', 'rk_live_')):
        raise NotLiveMode('Stripe is not in live mode')
    if settings.PAYPAL_MODE != 'live':
        raise NotLiveMode('PayPal is not in live mode')


def reconcile() -> Report:
    require_live_mode()
    report = Report()
    now = timezone.now()
    members = _read_members()
    _report_flag_differences(report)
    _report_open_events(report, now)
    _report_untold_endings(report, now)
    _attach_stripe(members, report)
    _attach_paypal(members, report)
    read_everything = report.complete
    for member in members.values():
        member.unreachable = not read_everything
        _judge(member, report, now)
    order = {kind: n for n, (kind, _) in enumerate(FINDINGS)}
    report.findings.sort(key=lambda f: (order[f.kind], f.user_id or 0))
    return report


# ── What the site believes ───────────────────────────────────────────────────────────────────────────────

def _read_members() -> dict:
    """Everyone with premium, a gift mark or any link to a provider."""
    rows = CustomUser.objects.filter(
        Q(premium_tier__gt='') | Q(gifted_tier__gt='') | Q(stripe_customer_id__gt='')
        | Q(paypal_subscription_id__gt='') | Q(djstripe_customers__isnull=False)
    ).distinct().values_list('id', 'premium_tier', 'subscription_provider', 'stripe_customer_id',
                             'paypal_subscription_id', 'gifted_tier')
    return {
        pk: _Member(id=pk, premium=SubscriptionService.is_tier_premium(tier), provider=provider or '',
                    customer_id=customer or '', paypal_id=paypal or '', gifted=bool(gifted))
        for pk, tier, provider, customer, paypal, gifted in rows
    }


def _report_flag_differences(report):
    """`Profile.user_is_premium` is what the site's pages read, so it has to agree with the account."""
    from users.constants import ACTIVE_PREMIUM_TIERS
    has_tier = Q(premium_tier__in=ACTIVE_PREMIUM_TIERS)
    for pk, flag in CustomUser.objects.filter(
        (has_tier & Q(profile__user_is_premium=False))
        | (Q(profile__user_is_premium=True) & (~has_tier | Q(premium_tier__isnull=True)))
    ).values_list('id', 'profile__user_is_premium'):
        report.add('flag_differs', pk, 'profile says premium' if flag else 'profile says not premium')


# ── What the providers say ───────────────────────────────────────────────────────────────────────────────

def _report_open_events(report, now):
    for event in unfinished_events().filter(received_at__lt=now - EVENT_SETTLING_TIME).order_by('received_at'):
        resent = 'may still be sent again' if event.received_at > now - PROVIDER_RETRIES else 'not sent again'
        report.add('event_not_handled', event.user_id, (
            f'event {event.pk}, {event.provider} {event.event_type}, received {event.received_at:%Y-%m-%d}, '
            f'attempts {event.attempts}, {resent}: {event.last_error or "interrupted"}'))


def _report_untold_endings(report, now):
    """Somebody who has premium again has nothing left to be told."""
    for ending in MembershipEnding.objects.filter(
            farewell=MembershipEnding.DUE, ended_at__lt=now - EVENT_SETTLING_TIME, user__isnull=False,
            user__premium_tier__isnull=True).order_by('ended_at'):
        report.add('ending_not_told', ending.user_id, f'ending {ending.pk}, {ending.ended_at:%Y-%m-%d}')


def _failed(report, what, error):
    """Name the failure without its message: provider errors quote ids, keys and addresses."""
    code = getattr(getattr(error, 'response', None), 'status_code', None) or getattr(error, 'http_status', None)
    reason = f"{type(error).__name__}{f' {code}' if code else ''}"
    logger.error('Membership reconciliation could not read %s: %s', what, reason)
    report.problems.append(f'{what} ({reason})')


def _attach_stripe(members, report):
    try:
        subscriptions = stripe_list(stripe.Subscription, status='all')
    except Exception as error:   # noqa: BLE001 - any failure means the same thing: not read
        _failed(report, 'Stripe subscriptions', error)
        return

    test_mode = [s for s in subscriptions if s.get('livemode') is not True]
    if test_mode:
        report.problems.append(f'Stripe returned {len(test_mode)} subscriptions that are not live')
        subscriptions = [s for s in subscriptions if s.get('livemode') is True]

    owners = defaultdict(set)
    for member in members.values():
        if member.customer_id:
            owners[member.customer_id].add(member.id)
    for customer_id, user_id in Customer.objects.filter(
            livemode=True, subscriber__isnull=False).values_list('id', 'subscriber_id'):
        owners[customer_id].add(user_id)
    copies = {pk: (data or {}).get('status')
              for pk, data in Subscription.objects.values_list('id', 'stripe_data')}

    for subscription in subscriptions:
        status = subscription.get('status')
        if status in STRIPE_NEVER_STARTED:
            continue
        customer = subscription.get('customer')
        customer_id = customer.get('id') if isinstance(customer, dict) else customer
        owning = [members[pk] for pk in owners.get(customer_id, ()) if pk in members]
        if not owning:
            if status != 'canceled':
                report.add('no_member', None, f"Stripe, {status}, started {_day(subscription.get('created'))}",
                           SOMEBODY_PAYS if status in STRIPE_LIVE else '')
            continue
        for member in owning:
            member.stripe.append(subscription)
            member.shared_link = member.shared_link or len(owning) > 1
            copy = copies.get(subscription['id'])
            if copy != status:
                report.add('copy_is_behind', member.id, f"ours says {copy or 'nothing'}, Stripe says {status}")


def _attach_paypal(members, report):
    by_subscription = defaultdict(list)
    for member in members.values():
        if member.paypal_id:
            by_subscription[member.paypal_id].append(member)
    stored = {}
    for subscription_id, owning in by_subscription.items():
        try:
            stored[subscription_id] = PayPalService.get_subscription_details(subscription_id)
        except Exception as error:   # noqa: BLE001
            if getattr(getattr(error, 'response', None), 'status_code', None) == 404:
                continue   # an answer, not a failure: PayPal has no such subscription
            _failed(report, 'a PayPal subscription', error)
            continue
        for member in owning:
            member.paypal.append(stored[subscription_id])
            member.shared_link = member.shared_link or len(owning) > 1

    try:
        listed = {s['id']: s for s in PayPalService.list_subscriptions('ACTIVE', 'SUSPENDED')}
    except Exception as error:   # noqa: BLE001
        _failed(report, "PayPal's list of subscriptions", error)
        return

    # PayPal does not document how its list is filtered by default, so it is tested against what we know.
    absent = sum(1 for pk, sub in stored.items() if sub.get('status') in ('ACTIVE', 'SUSPENDED') and pk not in listed)
    if absent:
        report.problems.append(f"PayPal's list leaves out {absent} subscriptions we know of")

    for subscription_id in listed.keys() - by_subscription.keys():
        try:
            subscription = PayPalService.get_subscription_details(subscription_id)
        except Exception as error:   # noqa: BLE001
            _failed(report, 'a PayPal subscription', error)
            continue
        status = subscription.get('status')
        member = _member_named_by(subscription, members)
        detail = f"PayPal, {status}, started {_day(subscription.get('start_time'))}"
        if member is None:
            report.add('no_member', None, detail, SOMEBODY_PAYS if status == 'ACTIVE' else '')
            continue
        member.paypal.append(subscription)
        report.add('not_linked', member.id, detail)


def _member_named_by(subscription, members) -> Optional[_Member]:
    """The member whose id we stamped on this subscription when it was created (`custom_id`)."""
    try:
        pk = int(subscription.get('custom_id') or '')
    except ValueError:
        return None
    if pk not in members and CustomUser.objects.filter(pk=pk).exists():
        members[pk] = _Member(id=pk, premium=False, provider='', customer_id='', paypal_id='', gifted=False)
    return members.get(pk)


# ── The comparison ───────────────────────────────────────────────────────────────────────────────────────

def _paid_invoices(member, subscription, report, now):
    """This subscription's paid invoices, or None when they were not needed or could not be read."""
    status = subscription.get('status')
    if status != 'past_due' and status not in STRIPE_STOPPED:
        return None
    if not member.premium and not _stripe_could_cover(subscription, now):
        return None
    try:
        return stripe_list(stripe.Invoice, subscription=subscription['id'], status='paid')
    except Exception as error:   # noqa: BLE001
        member.unreachable = True
        _failed(report, "a member's paid invoices", error)
        return None


def _judge(member, report, now):
    live_stripe = [s for s in member.stripe if s.get('status') in STRIPE_LIVE]
    live_paypal = [s for s in member.paypal if s.get('status') == 'ACTIVE']
    _report_links(member, live_stripe, live_paypal, report)

    if member.shared_link:
        verdict = Verdict(UNKNOWN, 'shared_link')
    else:
        verdict = best_verdict([judge_paypal(s, now) for s in member.paypal]
                               + [judge_stripe(s, _paid_invoices(member, s, report, now), now) for s in live_stripe])
        if verdict.answer != KEEP:
            # Only now is an ended subscription worth a request: somebody who is paying is already answered.
            verdict = best_verdict([judge_paypal(s, now) for s in member.paypal]
                                   + [judge_stripe(s, _paid_invoices(member, s, report, now), now)
                                      for s in member.stripe])
    statuses = sorted({f"Stripe {s.get('status')}" for s in member.stripe}
                      | {f"PayPal {s.get('status')}" for s in member.paypal})
    detail = f"{', '.join(statuses) or 'no subscription'}; {_why(verdict)}"

    if verdict.reason == 'retrying_for_long':
        report.add('retrying_for_long', member.id, detail)
    if member.gifted and not member.premium:
        report.add('gift_without_premium', member.id, detail)

    if not member.premium:
        _judge_without_premium(member, verdict, detail, report, now)
        return
    report.counts['premium'] += 1
    if member.gifted and not member.provider:
        report.counts['gifts'] += 1
    elif verdict.answer == KEEP:
        report.counts[verdict.reason] += 1
    elif not member.provider:
        report.add('unclassified', member.id, detail)
    elif member.unreachable:
        report.counts['not_checked'] += 1
    elif verdict.answer == END:
        # The rule says END for an active PayPal subscription whose payment has failed for long. That is for a person
        # to judge. Only here is every subscription of theirs known, also one that we have no link to.
        report.add('no_longer_paid', member.id, detail,
                   'PayPal still calls a subscription of theirs active' if live_paypal else '')
    else:
        # Nobody should end a member whom a provider still bills, however unclear the rest is.
        given = '' if live_stripe or live_paypal else SubscriptionService.given_time_over(member.id)
        report.add('unknown', member.id, detail + (f'; {given}' if given else ''))


def _judge_without_premium(member, verdict, detail, report, now):
    """`not_checked` counts premium members only, so here a failed read is just the report being INCOMPLETE."""
    if verdict.answer == KEEP:
        report.add('paid_without_premium', member.id, detail)
    elif verdict.answer == UNKNOWN and not member.unreachable and not _all_over(member, now):
        report.add('unknown', member.id, detail)


def _all_over(member, now) -> bool:
    """Nothing is still collecting and no paid time can be left, so without premium there is nothing to ask."""
    return (all(s.get('status') in STRIPE_STOPPED and not _stripe_could_cover(s, now) for s in member.stripe)
            and all(s.get('status') in PAYPAL_STOPPED and not _paypal_could_cover(s, now) for s in member.paypal))


def _stripe_could_cover(subscription, now) -> bool:
    """The billing period never ends before the paid time does, so once it is over there is no need to ask."""
    end = moment(SubscriptionService.subscription_period_end(subscription))
    return end is None or end > now


def _paypal_could_cover(subscription, now) -> bool:
    paid_through = paypal_paid_through(subscription)
    if paid_through is not None:
        return paid_through > now
    last_payment = (subscription.get('billing_info') or {}).get('last_payment')
    if not last_payment:
        return False
    paid_at = moment(last_payment.get('time'))
    return paid_at is None or now - paid_at <= LONGEST_CYCLE


def _report_links(member, live_stripe, live_paypal, report):
    """The record of HOW someone pays, which decides whose events can reach them."""
    live = len(live_stripe) + len(live_paypal)
    if live > 1:
        report.add('several_live', member.id, f'{len(live_stripe)} Stripe, {len(live_paypal)} PayPal')
    if member.shared_link:
        report.add('shared_link', member.id)
    if member.premium and live:
        paying_through = {name for name, subs in (('stripe', live_stripe), ('paypal', live_paypal)) if subs}
        if member.provider not in paying_through:
            report.add('wrong_provider', member.id,
                       f"recorded {member.provider or 'none'}, paying through {' and '.join(sorted(paying_through))}")
    customers = {s['customer'].get('id') if isinstance(s.get('customer'), dict) else s.get('customer')
                 for s in live_stripe}
    if customers and member.customer_id not in customers:
        report.add('wrong_customer', member.id)


def _why(verdict) -> str:
    reason = verdict.reason.replace('_', ' ')
    return f'{reason} ({verdict.until:%Y-%m-%d})' if verdict.until else reason


def _day(value) -> str:
    when = moment(value)
    return f'{when:%Y-%m-%d}' if when else 'on an unknown date'
