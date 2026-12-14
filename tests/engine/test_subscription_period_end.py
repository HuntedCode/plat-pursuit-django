"""`SubscriptionService.subscription_period_end`, and the dates and tiers read off a subscription's items.

THE BUG THIS PINS, found 2026-09-06 and verified against a live production row: Stripe moved
`current_period_end` off the subscription and onto its ITEMS (the 2025-03-31 "basil" API version).
`stripe==14.1.0` was pinned on 2025-12-26, defaulting to `2025-12-15.clover`; the grace-period code
was written on 2026-01-14, three weeks later, reading a top-level key that production payloads no
longer carry.

It failed silently and it failed CLOSED. `.get()` returned None, the `if period_end_ts and ...` guard
short-circuited, and every caller took its not-in-grace branch. Back then that revoked premium from
members who had paid for time they had not used. Since 2026-12 no ending rests on this field: what
was PAID decides (`test_paid_through_decides.py`), and this only dates the next bill.

Every test here uses CLOVER-shaped payloads (period on the item, absent at the top level) because
that is what production actually stores. The old shape is covered too, since the mirror still holds
rows written at the older version and a webhook may deliver either.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from djstripe.models import Customer, Subscription

from users.services.subscription_service import SubscriptionService
from tests.factories import ProfileFactory

pytestmark = pytest.mark.django_db

#: Test-mode product for the tier every fixture here uses, so the payload and the tier agree.
PATRON_PRODUCT = 'prod_V735dER1GhMN4k'


def _ts(**delta):
    return int((timezone.now() + timedelta(**delta)).timestamp())


def _clover(status='canceled', period_end=None, product=PATRON_PRODUCT, **extra):
    """The post-basil shape: period AND product on the item, neither at the top level.

    Deliberately carries NO top-level `plan`. An earlier version of this fixture invented one, which
    was inert but false, and inventing the exact field production code depends on is precisely how
    the previous generation of these tests hid a live bug. Anything that needs the product must now
    read it off the item, which is what production code has to do anyway.
    """
    return {
        'status': status,
        'items': {'data': [{'id': 'si_1', 'current_period_end': period_end,
                            'price': {'id': 'price_patron', 'product': product}}]},
        **extra,
    }


def _legacy_shape(status='canceled', period_end=None, product=PATRON_PRODUCT, **extra):
    """The pre-basil payload: period and `plan` at the top level, no item period.

    Both shapes must keep working: the mirror still holds rows written before the change, and a
    webhook delivers whatever version the account's endpoint is pinned to.
    """
    return {
        'status': status,
        'plan': {'product': product, 'id': 'price_patron'},
        'current_period_end': period_end,
        'items': {'data': [{'id': 'si_1', 'price': {'id': 'price_patron', 'product': product}}]},
        **extra,
    }


def _subscriber(stripe_data, tier='patron', customer_id='cus_grace', sub_id='sub_grace'):
    profile = ProfileFactory()
    user = profile.user
    SubscriptionService.activate_subscription(user, tier, 'stripe')
    user.stripe_customer_id = customer_id
    user.save(update_fields=['stripe_customer_id'])
    customer = Customer.objects.create(id=customer_id, subscriber=user)
    Subscription.objects.create(id=sub_id, customer=customer, stripe_data=stripe_data)
    return user, profile


# ── The reader ───────────────────────────────────────────────────────────


def test_it_reads_the_period_off_the_item():
    """The shape production actually stores, confirmed on a live row."""
    assert SubscriptionService.subscription_period_end(_clover(period_end=1798940526)) == 1798940526


def test_it_still_reads_the_old_top_level_shape():
    """Rows written before the API moved are still in the mirror, and a webhook may deliver either
    shape depending on the account's configured version. Both must resolve."""
    assert SubscriptionService.subscription_period_end(
        _legacy_shape(period_end=1798940526)) == 1798940526


def test_it_prefers_the_item_when_both_are_present():
    data = _clover(period_end=2000000000)
    data['current_period_end'] = 1000000000
    assert SubscriptionService.subscription_period_end(data) == 2000000000


def test_it_takes_the_latest_end_across_items():
    """With more than one item the member is paid up until the LAST lapses, and the safe direction
    for a grace check is to keep access rather than end it early."""
    data = _clover(period_end=1000000000)
    data['items']['data'].append({'id': 'si_2', 'current_period_end': 2000000000})
    assert SubscriptionService.subscription_period_end(data) == 2000000000


@pytest.mark.parametrize('payload', [None, {}, {'items': None}, {'items': {'data': []}},
                                     {'items': {'data': [{'id': 'si_1'}]}}])
def test_it_returns_none_rather_than_raising_on_anything_missing(payload):
    """Callers guard on falsiness; a raise here would take down the membership page."""
    assert SubscriptionService.subscription_period_end(payload) is None


def test_membership_status_dates_a_scheduled_cancel_from_the_item():
    """`cancels_at` on an ACTIVE subscription. This one survived the bug only because Stripe happens
    to set `cancel_at` alongside `cancel_at_period_end`; with only the flag set it read as no date."""
    end = _ts(days=12)
    user, _ = _subscriber(_clover(status='active', period_end=end, cancel_at_period_end=True))

    ms = SubscriptionService.membership_status(user)

    assert ms.state == 'active'
    assert ms.cancels_at is not None and int(ms.cancels_at.timestamp()) == end


def test_the_membership_page_shows_a_next_billing_date():
    """The display path. Cosmetic next to the revocations, but it is the same missing key: an active
    member simply saw no next-billing date."""
    end = _ts(days=25)
    user, _ = _subscriber(_clover(status='active', period_end=end))

    from django.test import Client
    client = Client()
    client.force_login(user)
    response = client.get('/support/membership/')

    assert response.status_code == 200
    next_billing = response.context.get('next_billing')
    assert next_billing is not None, 'no next billing date was resolved'
    assert int(next_billing.timestamp()) == end


# ── The Django 5 `timezone.utc` removal, same bug class ──────────────────


def test_an_offset_less_iso_string_does_not_crash_the_template_filters():
    """The latent twin of the same removal. Only reachable for an ISO string with no offset (the
    `Z` form is normalised first), which is why it never fired -- but AttributeError is outside the
    filters' except clause, so it would have been a 500 on the page rather than a passthrough."""
    from core.templatetags.custom_filters import iso_datetime, iso_naturaltime

    naive = '2026-09-06T12:00:00'
    assert iso_datetime(naive).tzinfo is not None, 'the naive string was not made aware'
    assert isinstance(iso_naturaltime(naive), str)


# ── The tier ─────────────────────────────────────────────────────────────


def test_an_active_subscription_resolves_its_tier_without_a_top_level_plan():
    """`update_user_subscription` resolved the tier through the deprecated top-level `plan`, whose
    miss arm was a deactivation. Stripe only ever populates `plan` for SINGLE-item
    subscriptions and stripe-python 14 no longer models it, so the day it stops arriving every
    ACTIVE member's next webhook would revoke premium they are paying for. Reading the item's
    `price.product` first makes that unreachable.

    A live prod row still carried `plan` on 2026-09-06, so this is defensive rather than a fix for
    something currently firing -- which is exactly why it needs a test rather than a comment.
    """
    no_plan = {
        'status': 'active',
        'items': {'data': [{'id': 'si_1', 'current_period_end': _ts(days=25),
                            'price': {'id': 'price_x', 'product': 'prod_ThqpPjDyERnoaF'}}]},
    }
    user, profile = _subscriber(no_plan, tier='premium_yearly')

    SubscriptionService.update_user_subscription(user)

    user.refresh_from_db()
    profile.refresh_from_db()
    assert user.premium_tier == 'premium_yearly', 'an active paying member was revoked'
    assert profile.user_is_premium is True


def test_a_ladder_price_still_rescues_a_tier_when_the_product_map_misses():
    """The existing belt: an active subscription on a known ladder PRICE is a paying supporter even
    if the product map has a gap. It read `plan['id']`, so it needed the same item-first treatment."""
    unknown_product = {
        'status': 'active',
        'items': {'data': [{'id': 'si_1', 'current_period_end': _ts(days=25),
                            'price': {'id': 'price_1U6ozjR5jhcbjB32vStaZGFu',
                                      'product': 'prod_NOT_IN_THE_MAP'}}]},
    }
    user, _ = _subscriber(unknown_product, tier='backer')

    SubscriptionService.update_user_subscription(user)
    user.refresh_from_db()
    assert user.premium_tier == 'backer'


@pytest.mark.parametrize('payload,expected', [
    ({'items': [{'current_period_end': 111}], 'current_period_end': 222}, 111),
    ({'items': {'data': [None, {'current_period_end': 333}]}}, 333),
    ({'items': {'data': [{'current_period_end': '900000000'},
                         {'current_period_end': '1798940526'}]}}, None),
    ({'items': {'data': [{'current_period_end': True}]}, 'current_period_end': 444}, 444),
])
def test_malformed_payloads_never_raise_and_never_return_a_wrong_value(payload, expected):
    """None of these are shapes Stripe emits, but this reader sits on the membership page and inside
    the weekly cron, so a raise is a 500 or a dead run with no report email. The string case is the
    sharp one: `max()` over strings compares LEXICALLY, so '900000000' beats '1798940526' and the
    helper would hand back the EARLIER date -- a wrong answer, which revokes premium."""
    assert SubscriptionService.subscription_period_end(payload) == expected


def test_an_unmigrated_paypal_holder_keeps_their_cycle_when_paypal_is_unreachable():
    """The `describe_billing` legacy fallback, which had no positive test after the adoption path
    was added: replacing the whole branch with `cycle = None` was caught by nothing.

    Its whole purpose is that the membership page's Billing row must not VANISH for an un-migrated
    legacy holder during a PayPal snapshot miss (an outage, or the 60s failure marker). A migrated
    member correctly still falls through to omission, because `backer` cannot say which cycle.
    """
    from users.services.subscription_service import MembershipStatus

    profile = ProfileFactory()
    user = profile.user
    SubscriptionService.activate_subscription(user, 'premium_yearly', 'paypal')
    user.paypal_subscription_id = 'I-UNMIGRATED'
    user.save(update_fields=['paypal_subscription_id'])

    with patch('users.services.paypal_service.PayPalService.get_cached_subscription_snapshot',
               return_value=None):
        billing = SubscriptionService.describe_billing(user, MembershipStatus('active', 'paypal'))

    assert billing == {'amount': None, 'cycle': 'year'}
