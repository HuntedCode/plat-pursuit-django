"""Ends the memberships whose paid time is over, and that no event has ended. Once a night, and one by one for staff.

The membership report says who they are. This looks at each of them again, and has two answers: "would end", or held,
with the reason. Only then does it end anybody, and only if all of this is true:

  - It is switched on (`MEMBERSHIP_ENDINGS_ENABLED`). Off by default.
  - The report is complete, and so is the second look at every member on the list.
  - There are no more than `MAX_ENDINGS` members on the list. Held ones count too. A long list means that something
    is wrong with the evidence, or that staff have work to do first.
  - Nobody pays for a live subscription that we cannot place, because it could be theirs.

The ending itself goes the way an event's does: ask the provider again, lock the member, check that nothing changed
since, end (`SubscriptionService.deactivate_subscription`).

A PayPal member whose subscription is still active is never ended here, however long the payment has been failing.
"""
import logging
import traceback
from dataclasses import dataclass, field
from typing import Callable, NamedTuple, Optional

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from djstripe.models import Subscription

from users.models import CustomUser
from users.services.access_rule import END, STRIPE_LIVE
from users.services.payment_events import ROUNDS, membership_state, unfinished_events
from users.services.paypal_service import PayPalService
from users.services.stripe_evidence import stripe_standing
from users.services.subscription_service import (
    Ending, Replacement, SubscriptionService, Unreadable, Unsettled, settled_by_staff, stripe_ending,
)

logger = logging.getLogger('users.services.expiry')

#: The most members one night may end. With more on the list, nobody is ended.
MAX_ENDINGS = 3

#: Stored with the ending, where an event would put its type.
BY_NIGHT, BY_COMMAND = 'nightly check', 'staff command'


class Held(Exception):
    """This member keeps their access for now. The message says why, for staff, and names nobody."""


class Plan(NamedTuple):
    ending: Ending
    replacement: Optional[Replacement]


class Outcome(NamedTuple):
    """What happens, or happened, to one member on the list."""
    user_id: int
    result: str      # one of the four below
    detail: str

    @property
    def unread(self) -> bool:
        return self.result == UNREAD


WOULD_END, ENDED, HELD, UNREAD = 'would end', 'ended', 'held', 'could not be checked'


@dataclass
class Night:
    """One run over the list."""
    switched_on: bool
    outcomes: list = field(default_factory=list)
    blocked: str = ''       # why this run may end nobody, whether or not it is switched on

    @property
    def complete(self) -> bool:
        return not any(outcome.unread for outcome in self.outcomes)


def on_the_list(report) -> dict:
    """The members whose paid time is over, each once, with the reason to hold them if the report has one. An
    incomplete report names nobody."""
    return {f.user_id: f.hold for f in report.findings if f.kind == 'no_longer_paid'} if report.complete else {}


def unplaced(report) -> str:
    """Whether a payment in the report could be anybody's, in words."""
    return next((f.hold for f in report.findings if f.hold and not f.user_id), '')


def run(report) -> Night:
    """Look at everybody on the list, and end who can be ended if that is switched on and nothing stands in the way."""
    members = on_the_list(report)
    night = Night(switched_on=settings.MEMBERSHIP_ENDINGS_ENABLED, outcomes=[look(pk, hold) for pk, hold in members.items()])
    if not report.complete or not night.complete:
        night.blocked = 'this run is incomplete'
    elif len(members) > MAX_ENDINGS:
        night.blocked = f'{len(members)} members are on the list, and the limit is {MAX_ENDINGS}'
    elif unplaced(report):
        night.blocked = unplaced(report)
    elif not settings.AUDIT_REPORT_EMAIL:
        night.blocked = 'nobody would get the report, because AUDIT_REPORT_EMAIL is not set'
    if night.switched_on and not night.blocked:
        night.outcomes = [end(o.user_id, BY_NIGHT) if o.result == WOULD_END else o for o in night.outcomes]
    return night


def look(user_id: int, hold: Optional[str] = None) -> Outcome:
    """What would happen to this member now. Changes nothing. `hold` is the report's reason to leave them alone, ''
    when it has none, and None without a report. Only the report knows every subscription of theirs, while the second
    look asks about those we have a record of."""
    if hold:
        return Outcome(user_id, HELD, hold)
    in_report = hold is not None
    return _outcome(user_id, lambda: (WOULD_END, _describe(_examine(CustomUser.objects.get(pk=user_id), in_report))))


def end(user_id: int, by: str, record: Optional[Callable] = None) -> Outcome:
    """End this membership, if it can still be ended. One that fails says so and leaves every other alone.

    `record(user, plan)` runs in the same transaction as the change, for an audit entry.
    """
    return _outcome(user_id, lambda: _end(user_id, by, record))


def _outcome(user_id: int, work: Callable) -> Outcome:
    try:
        return Outcome(user_id, *work())
    except Unreadable as reason:
        return Outcome(user_id, UNREAD, str(reason))
    except (Held, Unsettled) as reason:
        return Outcome(user_id, HELD, str(reason))
    except Exception as error:   # noqa: BLE001 - one member's trouble must not decide about another
        # By name and place only: the text of a provider's error can quote ids and addresses.
        place = traceback.extract_tb(error.__traceback__)[-1]
        logger.error('The membership of user %s could not be checked: %s in %s, line %s',
                     user_id, type(error).__name__, place.name, place.lineno)
        return Outcome(user_id, UNREAD, type(error).__name__)


def _end(user_id: int, by: str, record: Optional[Callable]) -> tuple:
    for _ in range(ROUNDS):
        user = CustomUser.objects.get(pk=user_id)
        before = membership_state(user)
        plan = _examine(user)   # asks the provider, so before anything is locked
        with transaction.atomic():
            SubscriptionService.lock_member(user)
            if membership_state(user) != before:
                continue
            _hold_by_what_we_know(user)
            SubscriptionService.deactivate_subscription(
                user, user.subscription_provider, by, plan.replacement, plan.ending)
            if record:
                record(user, plan)
        return ENDED, _describe(plan)
    raise Held('the membership kept changing at the same moment')


def _describe(plan: Plan) -> str:
    if plan.replacement:
        return 'only this subscription: another one still covers them and is linked, so access goes on'
    return f'paid until {plan.ending.paid_through:%Y-%m-%d}. {plan.ending.evidence}'


def _examine(user, in_report: bool = False) -> Plan:
    """The evidence for ending this membership now. Raises Held or Unsettled if it must not end. Asks the provider.
    Without the report, a provider could still bill them, so nobody is told to end it by hand."""
    _hold_by_what_we_know(user)
    if user.subscription_provider == 'paypal':
        facts = PayPalService.look_for_ending(user)
        if facts.out_of_date:
            raise Held('PayPal still calls the subscription active')
        plan, until = Plan(facts.ending, facts.replacement), facts.cancel_at
    else:
        standing = stripe_standing(user)
        verdict = standing.verdict
        if verdict.answer == END:
            plan, until = Plan(stripe_ending(standing), PayPalService.find_replacement(user)), None
        else:
            plan, until = Plan(None, None), verdict.until
            if until is None:
                raise Held(f"Stripe does not say that it is over ({verdict.reason.replace('_', ' ')})")
    if plan.ending is None:
        raise Held(f'there is paid time left, until {until:%Y-%m-%d}')
    if not plan.replacement and settled_by_staff(plan.ending.paid_through):
        raise Held(in_report and SubscriptionService.given_time_over(user.pk)
                   or 'staff settle this one, with its own arrangements for telling the member')
    return plan


def _hold_by_what_we_know(user) -> None:
    """The reasons to leave a member alone that need no provider. Checked again under the lock."""
    if not user.premium_tier or not user.subscription_provider:
        raise Held('the membership is already over')
    theirs = Q(user=user) | Q(subscription_id=user.paypal_subscription_id or None)
    open_event = unfinished_events().filter(theirs).order_by('pk').first()
    if open_event:
        raise Held(f'payment event {open_event.pk} is still open')
    given, shown = SubscriptionService.given_until(user), SubscriptionService.shown_until(user)
    if given:
        raise Held(f'staff gave them access until {given:%Y-%m-%d}')
    if shown and shown > timezone.now():
        raise Held(f'their page says that they have access until {shown:%Y-%m-%d}')
    if Subscription.objects.filter(
            customer__id=user.stripe_customer_id or '', stripe_data__status__in=STRIPE_LIVE).exists():
        raise Held('our copy says that Stripe still collects, so they could not subscribe again')
