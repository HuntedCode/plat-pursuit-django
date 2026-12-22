"""What Stripe itself says a member has paid for. Reads only, and has to be called before anything is locked.

Our dj-stripe copy says who is paying now. It cannot say what was PAID once a subscription has stopped, because
the billing period moves on when a renewal is attempted, paid or not. So before a membership ends, Stripe is asked.

A request that fails raises. Nobody may read that as "nothing was paid".
"""
from typing import NamedTuple, Optional

import stripe
from django.conf import settings
from django.utils import timezone
from djstripe.models import Customer

from users.services.access_rule import STRIPE_LIVE, STRIPE_NEVER_STARTED, STRIPE_STOPPED, Verdict, best_verdict, judge_stripe


class StripeStanding(NamedTuple):
    verdict: Verdict
    subscription: Optional[dict] = None   # the one the verdict rests on


def stripe_list(resource, **params) -> list:
    """A whole Stripe list as plain dicts. The key is passed explicitly so no stored key can be used."""
    pages = resource.list(limit=100, api_key=settings.STRIPE_SECRET_KEY, **params)
    return [row.to_dict() for row in pages.auto_paging_iter()]


def still_collecting(customer_id: str, subscription_id: str) -> bool:
    """Whether Stripe goes on trying to collect for this subscription. When it has stopped, a payment that failed is
    nothing a member can still put right."""
    return any(subscription['id'] == subscription_id and subscription.get('status') in STRIPE_LIVE
               for subscription in stripe_list(stripe.Subscription, customer=customer_id, status='all'))


def stripe_standing(user) -> StripeStanding:
    """The best answer over every subscription of this member, so one that ended cannot outweigh one that has not."""
    now = timezone.now()
    customers = set(Customer.objects.filter(
        subscriber=user, livemode=settings.STRIPE_MODE == 'live').values_list('id', flat=True))
    if user.stripe_customer_id:
        customers.add(user.stripe_customer_id)

    judged = []
    for customer_id in sorted(customers):
        for subscription in stripe_list(stripe.Subscription, customer=customer_id, status='all'):
            status = subscription.get('status')
            if status in STRIPE_NEVER_STARTED:
                continue
            paid = None
            if status in STRIPE_STOPPED:
                paid = stripe_list(stripe.Invoice, subscription=subscription['id'], status='paid')
                if not paid:
                    continue   # nothing was ever paid, so like the ones above it was never a membership
            judged.append((judge_stripe(subscription, paid, now), subscription))
    best = best_verdict(verdict for verdict, _ in judged)
    return StripeStanding(best, next((subscription for verdict, subscription in judged if verdict is best), None))
