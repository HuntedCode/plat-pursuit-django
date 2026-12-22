"""Gives a member back a membership that ended. For staff, one member at a time.

There are two kinds, and the provider decides which:

  - PAID. The provider confirms that a subscription still covers them, so the ending was wrong. It is linked again as
    if it had never been gone, and it earns tenure from now on.
  - GIVEN. Nothing confirms it, so it is our decision, and it needs an end date. Nothing automatic ends it before that
    date (`MembershipEnding.given_back_until`), and it earns no tenure.

Nobody gets an email. Every time is written to the staff log (`AdminAction`) in the same transaction.
"""
from datetime import datetime, timedelta
from typing import NamedTuple, Optional

import requests
import stripe
from django.db import transaction
from django.utils import timezone

from core.models import AdminAction
from core.services import audit
from users.models import CustomUser, MembershipEnding
from users.services.access_rule import KEEP, STRIPE_LIVE
from users.services.payment_events import membership_state
from users.services.paypal_service import PayPalService
from users.services.stripe_evidence import stripe_standing
from users.services.subscription_service import Replacement, SubscriptionService, Unsettled

#: The longest that staff can give at once, which is also the longest plan.
LONGEST = timedelta(days=366)


class NotPossible(Exception):
    """Nothing was changed. The message says why, and names nobody."""


class Offer(NamedTuple):
    """What a member would get back."""
    ending: MembershipEnding
    paid: Optional[Replacement]     # the subscription that covers them, if the provider confirms one
    until: Optional[datetime]       # the date staff chose, if it does not

    def describe(self) -> str:
        if self.paid:
            end = f'until {self.paid.cancel_at:%Y-%m-%d}' if self.paid.cancel_at else 'and it goes on'
            return (f'{self.paid.tier} through {self.paid.provider}, {end}. PAID: the provider confirms it, and it '
                    f'earns tenure from today')
        return (f'{self.ending.tier} until {self.until:%Y-%m-%d}. GIVEN: the provider does not confirm that it was '
                f'paid for, so it earns no tenure')


def last_ending(user) -> Optional[MembershipEnding]:
    return MembershipEnding.objects.filter(user=user).exclude(tier='').order_by('-ended_at', '-pk').first()


def offer(user, until: Optional[datetime]) -> Offer:
    """What can be given back now. Asks the provider, and changes nothing."""
    ending = last_ending(user)
    if ending is None:
        raise NotPossible('no ending is recorded for this member. Use their account page in the admin')
    if user.premium_tier and user.subscription_provider:
        raise NotPossible('they have a membership')
    try:
        paid = _paid_for(user, ending)
    except (Unsettled, stripe.StripeError, requests.RequestException) as error:
        reason = str(error) if isinstance(error, Unsettled) else type(error).__name__
        raise NotPossible(f'the provider does not settle what was paid for ({reason})') from error
    if paid:
        if until:
            raise NotPossible('the provider confirms that a subscription covers them, so leave the date out')
        return Offer(ending, paid, None)
    if user.premium_tier:
        raise NotPossible('they have premium as a gift')
    if until is None:
        raise NotPossible('the provider does not confirm that anything covers them now, so a date is needed')
    if not timezone.now() < until <= timezone.now() + LONGEST:
        raise NotPossible(f'the date has to be in the next {LONGEST.days} days')
    return Offer(ending, None, until)


def give_back(user, until: Optional[datetime], reason: str) -> Offer:
    """Give it back, and write down why."""
    reason = audit.require_reason(reason, error=NotPossible)
    before = membership_state(user)
    found = offer(user, until)
    with transaction.atomic():
        SubscriptionService.lock_member(user)
        if membership_state(user) != before:
            raise NotPossible('the membership changed at the same moment. Look again')
        if found.paid:
            SubscriptionService.activate_subscription(
                user, found.paid.tier, found.paid.provider, 'given back', cancel_at=found.paid.cancel_at,
                paypal_subscription_id=found.paid.subscription_id if found.paid.provider == 'paypal' else None)
        else:
            SubscriptionService.give_access(user, found.ending, found.until)
        log(user, 'membership_given_back', reason, found.ending.subscription_id,
            {'premium_tier': [before[1], user.premium_tier]},
            {'ending': found.ending.pk, 'paid_for': bool(found.paid), 'provider': user.subscription_provider,
             'until': found.until or found.paid.cancel_at})
    return found


def log(user, action: str, reason: str, subscription_id: str, changed: dict, evidence: dict) -> None:
    """One entry in the staff log. A command cannot know who runs it, so the reason has to say it."""
    AdminAction.objects.create(
        actor=None, actor_label='management command', action=action, reason=reason,
        subject_user=user, subject_label=audit.frozen_label(user), target_type='subscription',
        target_id=subscription_id, target_label=f'Membership of user {user.pk}', changed=changed, evidence=evidence)


def _paid_for(user, ending) -> Optional[Replacement]:
    """The subscription behind this ending, if its provider says that it covers the member now."""
    if ending.provider == 'paypal':
        return PayPalService.covering(ending.subscription_id)
    verdict, subscription = stripe_standing(user)
    if verdict.answer != KEEP:
        return None
    tier = SubscriptionService.tier_of(subscription)
    if not tier or subscription.get('customer') != user.stripe_customer_id:
        raise Unsettled('it is for a customer or a product that we cannot link')
    return Replacement(subscription['id'], tier, None if subscription['status'] in STRIPE_LIVE else verdict.until,
                       provider='stripe')
