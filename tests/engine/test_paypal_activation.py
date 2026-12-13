"""A PayPal "activated" event that is late, or repeated, against how things stand now.

It must not bring back a membership that ended, nor push out a newer one. Real sign-ups, returns and moves between
providers must still work, and an event that cannot be judged yet must be sent again, never dropped.

Everything goes through the webhook, with PayPal faked at the request that reads a subscription.
"""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Subscription

from tests.factories import ProfileFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.models import SubscriptionPeriod
from users.services.paypal_service import ActivationUnconfirmed, PayPalService
from users.services.subscription_service import SubscriptionService

pytestmark = pytest.mark.django_db

ACTIVATED = 'BILLING.SUBSCRIPTION.ACTIVATED'


def iso(days):
    return (timezone.now() + timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')


class PayPal:
    """What PayPal would answer about each subscription today. An exception is raised."""

    def __init__(self):
        self.subscriptions = {}
        self.asked = []

    def has(self, sub_id, status='ACTIVE', began=-1):
        self.subscriptions[sub_id] = {'id': sub_id, 'status': status, 'create_time': iso(began)}

    def read(self, sub_id):
        self.asked.append(sub_id)
        answer = self.subscriptions.get(sub_id)
        if answer is None:
            raise requests.HTTPError('not found', response=SimpleNamespace(status_code=404))
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def paypal():
    cache.clear()
    fake = PayPal()
    with patch.object(PayPalService, 'get_subscription_details', side_effect=fake.read), \
            patch.object(PayPalService, 'verify_webhook_signature', return_value=True), \
            patch('users.services.subscription_service.send_subscription_notification'):
        yield fake


def deliver(client, settings, user, sub_id, event=ACTIVATED, transmission='tx-1', tier='backer'):
    mode = 'live' if settings.PAYPAL_MODE == 'live' else 'sandbox'
    resource = {'id': sub_id, 'custom_id': str(user.pk), 'plan_id': PAYPAL_LADDER_PLANS[mode][tier]['monthly']}
    return client.post(reverse('paypal_webhook'), data=json.dumps({'event_type': event, 'resource': resource}),
                       content_type='application/json', HTTP_PAYPAL_TRANSMISSION_ID=transmission).status_code


def on_stripe(user, status='active', began=-1, tier='patron', period_end=20):
    """A Stripe membership as the webhooks leave it: our copy of the subscription, then the activation."""
    customer, _ = Customer.objects.get_or_create(id=f'cus_{user.pk}', defaults={'livemode': False})
    Subscription.objects.create(id=f'sub_{user.pk}_{status}', customer=customer, livemode=False,
                                stripe_data=stripe_data(status, began, period_end))
    user.stripe_customer_id = customer.id
    user.save()
    SubscriptionService.activate_subscription(user, tier, 'stripe')


def stripe_data(status, began, period_end):
    def ts(days):
        return int((timezone.now() + timedelta(days=days)).timestamp())
    return {'status': status, 'created': ts(began),
            'items': {'object': 'list', 'data': [{'id': 'si_1', 'current_period_end': ts(period_end)}]}}


def membership(user):
    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert user.profile.user_is_premium is bool(user.premium_tier)
    return user.premium_tier, user.subscription_provider, user.paypal_subscription_id


# ── what must still work ─────────────────────────────────────────────────────────────────────────────────

def test_a_new_member_is_activated(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')

    assert deliver(client, settings, user, 'I-A') == 200

    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert paypal.asked == ['I-A'], 'one question is enough for a new member'


def test_a_gifted_member_can_also_subscribe(client, settings, paypal):
    user = ProfileFactory().user
    user.premium_tier = user.gifted_tier = 'backer'
    user.save()
    paypal.has('I-A')

    assert deliver(client, settings, user, 'I-A', tier='patron') == 200
    assert membership(user) == ('patron', 'paypal', 'I-A')


def test_a_repeat_for_the_membership_they_already_have_is_not_a_rival(client, settings, paypal):
    """It is applied again, which also repairs a profile flag that was lost."""
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    user.profile.update_profile_premium(False)
    paypal.asked.clear()

    assert deliver(client, settings, user, 'I-A', transmission='tx-2') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert paypal.asked == ['I-A'], 'it is not compared with itself'


def test_a_member_whose_payment_recovered_is_activated_again(client, settings, paypal):
    """PayPal sends the same event for the same subscription when a suspension is lifted."""
    user = ProfileFactory().user
    paypal.has('I-A', began=-60)
    deliver(client, settings, user, 'I-A')
    deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.SUSPENDED', 'tx-2')
    assert membership(user) == (None, None, None)

    assert deliver(client, settings, user, 'I-A', transmission='tx-3') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


@pytest.mark.parametrize('old', ['CANCELLED', None])
def test_a_cancelled_member_can_subscribe_again_before_the_paid_time_ends(client, settings, paypal, old):
    """The old one is cancelled, or (None) something PayPal has no record of, which cannot be displaced."""
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-40)
    deliver(client, settings, user, 'I-OLD')
    paypal.subscriptions['I-OLD'] = old and {'status': old, 'create_time': iso(-40)}
    paypal.has('I-NEW', began=0)

    assert deliver(client, settings, user, 'I-NEW', transmission='tx-2', tier='patron') == 200
    assert membership(user) == ('patron', 'paypal', 'I-NEW')


def test_a_member_whose_stripe_membership_was_cancelled_can_move_to_paypal(client, settings, paypal):
    user = ProfileFactory().user
    on_stripe(user, 'canceled', began=-40)
    paypal.has('I-A', began=0)

    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


def test_a_checkout_that_never_completed_is_not_a_newer_membership(client, settings, paypal):
    user = ProfileFactory().user
    on_stripe(user, 'canceled', began=-40)
    Subscription.objects.create(
        id='sub_abandoned', customer_id=user.stripe_customer_id, livemode=False,
        stripe_data={'status': 'incomplete_expired', 'created': int(timezone.now().timestamp()) + 3600})
    paypal.has('I-A', began=0)

    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


def test_a_stripe_membership_that_is_over_blocks_nothing(client, settings, paypal):
    """Premium was never taken away, but the time is over. The PayPal one is older, and it is being paid for."""
    user = ProfileFactory().user
    on_stripe(user, 'canceled', began=-40, period_end=-3)
    paypal.has('I-A', began=-60)

    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


def test_a_paypal_membership_that_is_over_blocks_nothing(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-NEW', began=-50)
    deliver(client, settings, user, 'I-NEW', tier='patron')
    paypal.subscriptions['I-NEW'].update(
        status='CANCELLED', plan_id=PAYPAL_LADDER_PLANS['live']['patron']['monthly'],
        billing_info={'last_payment': {'time': iso(-50)}})
    paypal.has('I-OLD', began=-60)

    assert deliver(client, settings, user, 'I-OLD', transmission='tx-2') == 200
    assert membership(user) == ('backer', 'paypal', 'I-OLD')


@pytest.mark.parametrize('why', ['it is still active and failing', 'the end date we showed is still to come'])
def test_a_paypal_membership_is_not_called_over_too_early(client, settings, paypal, why):
    user = ProfileFactory().user
    paypal.has('I-NEW', began=-50)
    deliver(client, settings, user, 'I-NEW', tier='patron')
    paypal.subscriptions['I-NEW'].update(
        status='ACTIVE', plan_id=PAYPAL_LADDER_PLANS['live']['patron']['monthly'],
        billing_info={'last_payment': {'time': iso(-50)}, 'failed_payments_count': 3})
    if why.startswith('the end date'):
        paypal.subscriptions['I-NEW']['status'] = 'CANCELLED'
        user.refresh_from_db()
        SubscriptionService.mark_subscription_cancelling(user, timezone.now() + timedelta(days=3))
    paypal.has('I-OLD', began=-60)

    assert deliver(client, settings, user, 'I-OLD', transmission='tx-2') == 200
    assert membership(user) == ('patron', 'paypal', 'I-NEW')


# ── an ended membership stays ended ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('status', ['CANCELLED', 'SUSPENDED', 'EXPIRED'])
def test_a_late_activation_does_not_bring_back_an_ended_membership(client, settings, paypal, status):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.EXPIRED', 'tx-2')
    paypal.has('I-A', status)
    cache.clear()                                          # so the duplicate check cannot be what saves us

    assert deliver(client, settings, user, 'I-A') == 200

    assert membership(user) == (None, None, None)
    assert not SubscriptionPeriod.objects.filter(user=user, ended_at=None).exists()


def test_a_late_activation_does_not_undo_a_cancellation(client, settings, paypal):
    """Still in paid time and still linked. The end date the member was shown has to stay."""
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    user.refresh_from_db()
    ends = timezone.now() + timedelta(days=20)
    SubscriptionService.mark_subscription_cancelling(user, ends)
    paypal.has('I-A', 'CANCELLED')
    cache.clear()

    assert deliver(client, settings, user, 'I-A') == 200

    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert user.paypal_cancel_at == ends


# ── a newer membership is not pushed out ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('stripe_status', ['active', 'trialing', 'past_due', 'canceled'])
def test_an_old_paypal_subscription_never_replaces_a_stripe_membership(client, settings, paypal, stripe_status):
    """The old one is STILL ACTIVE at PayPal, so its own status gives no warning."""
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-40)
    on_stripe(user, stripe_status, began=-2)

    assert deliver(client, settings, user, 'I-OLD') == 200
    assert membership(user) == ('patron', 'stripe', None)


@pytest.mark.parametrize('stripe_status', ['active', 'trialing', 'past_due'])
def test_a_live_stripe_membership_is_kept_even_when_it_began_first(client, settings, paypal, stripe_status):
    """Cancelled, moved to PayPal, then resumed on Stripe: the live membership has the older start date."""
    user = ProfileFactory().user
    on_stripe(user, stripe_status, began=-400)
    paypal.has('I-A', began=-5)

    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('patron', 'stripe', None)


@pytest.mark.parametrize('others', [
    [('canceled', -400, -370)],                  # an older one that is over
    [('canceled', -400, None)],                  # an older one with no end date
])
def test_the_newest_stripe_membership_is_the_one_compared(client, settings, paypal, others):
    user = ProfileFactory().user
    on_stripe(user, 'canceled', began=-2)
    for n, (status, began, end) in enumerate(others):
        data = stripe_data(status, began, end or 0)
        if end is None:
            del data['items']
        Subscription.objects.create(id=f'sub_other_{n}', customer_id=user.stripe_customer_id, livemode=False,
                                    stripe_data=data)
    paypal.has('I-A', began=-40)

    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('patron', 'stripe', None)


@pytest.mark.parametrize('current_status', ['ACTIVE', 'CANCELLED'])
def test_an_older_paypal_subscription_never_replaces_a_newer_one(client, settings, paypal, current_status):
    user = ProfileFactory().user
    paypal.has('I-NEW', began=-2)
    deliver(client, settings, user, 'I-NEW', tier='patron')
    paypal.has('I-NEW', current_status, began=-2)
    paypal.has('I-OLD', began=-40)

    assert deliver(client, settings, user, 'I-OLD', transmission='tx-2') == 200
    assert membership(user) == ('patron', 'paypal', 'I-NEW')


# ── when it cannot be settled ────────────────────────────────────────────────────────────────────────────

UNREADABLE = [
    requests.ConnectionError('down'),
    requests.HTTPError('busy', response=SimpleNamespace(status_code=500)),
    ValueError('not JSON'),
    None,                                                  # PayPal has no such subscription
    {'status': 'APPROVED', 'create_time': iso(-1)},        # its own answer has not caught up with its event
    {},
]


@pytest.mark.parametrize('answer', UNREADABLE)
def test_an_activation_that_cannot_be_checked_is_sent_again_and_not_lost(client, settings, paypal, answer):
    user = ProfileFactory().user
    paypal.subscriptions['I-A'] = answer

    assert deliver(client, settings, user, 'I-A') == 503
    assert membership(user) == (None, None, None)

    paypal.has('I-A')
    cache.delete('paypal_webhook:tx-1')                    # the claim lasts a minute, see the next test
    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


def test_an_event_that_was_refused_is_never_marked_as_handled(client, settings, paypal):
    """Marked, it would be a duplicate for seven days, and PayPal stops trying after three."""
    user = ProfileFactory().user
    paypal.subscriptions['I-A'] = requests.ConnectionError('down')
    assert deliver(client, settings, user, 'I-A') == 503
    assert cache.get('paypal_webhook:tx-1') is not True

    paypal.has('I-A')
    cache.delete('paypal_webhook:tx-1')
    assert deliver(client, settings, user, 'I-A') == 200
    assert cache.get('paypal_webhook:tx-1') is True
    assert deliver(client, settings, user, 'I-A') == 200, 'and from then on it is a duplicate'
    assert paypal.asked == ['I-A', 'I-A']


def test_access_is_kept_when_the_current_paypal_membership_cannot_be_read(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-NOW', began=-2)
    deliver(client, settings, user, 'I-NOW', tier='patron')
    paypal.has('I-OTHER', began=-1)
    paypal.subscriptions['I-NOW'] = requests.ConnectionError('down')

    assert deliver(client, settings, user, 'I-OTHER', transmission='tx-2') == 503
    assert membership(user) == ('patron', 'paypal', 'I-NOW')


@pytest.mark.parametrize('undated', ['this one', 'the current one', 'no record of the current one'])
def test_access_is_kept_when_there_is_no_date_to_compare(client, settings, paypal, undated):
    user = ProfileFactory().user
    on_stripe(user, 'canceled', began=-40)
    paypal.has('I-A', began=0)
    if undated == 'this one':
        paypal.subscriptions['I-A']['create_time'] = None
    elif undated == 'the current one':
        Subscription.objects.update(stripe_data={'status': 'canceled'})
    else:
        Subscription.objects.all().delete()

    assert deliver(client, settings, user, 'I-A') == 503
    assert membership(user) == ('patron', 'stripe', None)


def test_a_stripe_membership_that_starts_while_paypal_is_asked_is_kept(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A', began=-40)

    def stripe_gets_there_first(sub_id):
        on_stripe(type(user).objects.get(pk=user.pk))
        return paypal.subscriptions[sub_id]

    with patch.object(PayPalService, 'get_subscription_details', side_effect=stripe_gets_there_first):
        assert deliver(client, settings, user, 'I-A') == 503
    assert membership(user) == ('patron', 'stripe', None)

    cache.clear()
    assert deliver(client, settings, user, 'I-A') == 200, 'and the resend is judged with the new membership'
    assert membership(user) == ('patron', 'stripe', None)


def test_a_cancellation_that_lands_while_paypal_is_asked_is_kept(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    ends = timezone.now() + timedelta(days=20)

    def cancelled_meanwhile(sub_id):
        type(user).objects.filter(pk=user.pk).update(paypal_cancel_at=ends)
        return paypal.subscriptions[sub_id]

    with patch.object(PayPalService, 'get_subscription_details', side_effect=cancelled_meanwhile):
        assert deliver(client, settings, user, 'I-A', transmission='tx-2') == 503
    user.refresh_from_db()
    assert user.paypal_cancel_at == ends


@pytest.mark.parametrize('custom_id', [None, '', 'not a number', [], {}])
def test_an_activation_that_names_nobody_asks_nothing_and_changes_nothing(paypal, custom_id):
    assert PayPalService.confirm_activation({'id': 'I-A', 'custom_id': custom_id}) is True
    assert PayPalService.confirm_activation({}) is True
    assert paypal.asked == []


def test_the_handler_checks_for_itself_when_nobody_did(paypal):
    """A caller other than the webhook gets the same protection, not a silent activation."""
    user = ProfileFactory().user
    resource = {'id': 'I-A', 'custom_id': str(user.pk), 'plan_id': 'P-X'}
    with patch.object(PayPalService, 'get_tier_from_plan_id', return_value='backer'):
        paypal.has('I-A', 'EXPIRED')
        PayPalService.handle_webhook_event(ACTIVATED, resource)
        assert membership(user) == (None, None, None)

        paypal.subscriptions['I-A'] = requests.ConnectionError('down')
        with pytest.raises(ActivationUnconfirmed):
            PayPalService.handle_webhook_event(ACTIVATED, resource)


def test_other_events_ask_paypal_nothing(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.asked.clear()

    for n, event in enumerate(['PAYMENT.SALE.COMPLETED', 'BILLING.SUBSCRIPTION.CANCELLED',
                               'BILLING.SUBSCRIPTION.EXPIRED']):
        assert deliver(client, settings, user, 'I-A', event, f'tx-other-{n}') == 200
    assert paypal.asked == []
