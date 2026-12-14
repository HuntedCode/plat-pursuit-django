"""PayPal events that are late, repeated or out of order, against how things stand now.

They must not bring back a membership that ended, end one that goes on, or push out a newer one. Real sign-ups, returns and moves between
providers must still work, and an event that cannot be judged yet must be sent again, never dropped.

Everything goes through the webhook, with PayPal faked at the request that reads a subscription.
"""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from django.core import mail
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Subscription

from core.models import EmailLog
from tests.factories import ProfileFactory, UserFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.models import PaymentEvent, SubscriptionPeriod
from users.services.paypal_service import Facts, PayPalService
from users.services.subscription_service import Replacement, SubscriptionService, Unsettled

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('on_commit_now', 'ending_rule_settled')]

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
        if status in ('SUSPENDED', 'EXPIRED'):      # and the last month they paid for is over
            self.subscriptions[sub_id] |= {
                'plan_id': PAYPAL_LADDER_PLANS['live']['backer']['monthly'],
                'billing_info': {'last_payment': {'time': iso(-50)}}}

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


def deliver(client, settings, user, sub_id, event=ACTIVATED, event_id='evt-1', tier='backer'):
    mode = 'live' if settings.PAYPAL_MODE == 'live' else 'sandbox'
    resource = {'id': sub_id, 'custom_id': str(user.pk), 'plan_id': PAYPAL_LADDER_PLANS[mode][tier]['monthly']}
    return client.post(reverse('paypal_webhook'), content_type='application/json',
                       data=json.dumps({'id': event_id, 'event_type': event, 'resource': resource})).status_code


def renewed(client, sub_id):
    """The event about a payment, while the subscription goes on."""
    return client.post(reverse('paypal_webhook'), content_type='application/json', data=json.dumps({
        'id': f'evt-paid-{sub_id}', 'event_type': 'PAYMENT.SALE.COMPLETED',
        'resource': {'id': 'S-1', 'billing_agreement_id': sub_id}})).status_code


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

    assert deliver(client, settings, user, 'I-A', event_id='evt-2') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert paypal.asked == ['I-A'], 'it is not compared with itself'


def test_a_member_whose_payment_recovered_is_activated_again(client, settings, paypal):
    """PayPal sends the same event for the same subscription when a suspension is lifted."""
    user = ProfileFactory().user
    paypal.has('I-A', began=-60)
    deliver(client, settings, user, 'I-A')
    paypal.has('I-A', 'SUSPENDED', began=-60)
    deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.SUSPENDED', 'evt-2')
    assert membership(user) == (None, None, None)

    paypal.has('I-A', began=-60)
    assert deliver(client, settings, user, 'I-A', event_id='evt-3') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


@pytest.mark.parametrize('old', ['CANCELLED', None])
def test_a_cancelled_member_can_subscribe_again_before_the_paid_time_ends(client, settings, paypal, old):
    """The old one is cancelled, or (None) something PayPal has no record of, which cannot be displaced."""
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-40)
    deliver(client, settings, user, 'I-OLD')
    paypal.subscriptions['I-OLD'] = old and {'status': old, 'create_time': iso(-40)}
    paypal.has('I-NEW', began=0)

    assert deliver(client, settings, user, 'I-NEW', event_id='evt-2', tier='patron') == 200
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

    assert deliver(client, settings, user, 'I-OLD', event_id='evt-2') == 200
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
        SubscriptionService.keep_until(user, 'paypal', timezone.now() + timedelta(days=3))
    paypal.has('I-OLD', began=-60)

    assert deliver(client, settings, user, 'I-OLD', event_id='evt-2') == 200
    assert membership(user) == ('patron', 'paypal', 'I-NEW')


# ── an ended membership stays ended ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('status', ['CANCELLED', 'SUSPENDED', 'EXPIRED'])
def test_a_late_activation_does_not_bring_back_an_ended_membership(client, settings, paypal, status):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.has('I-A', 'EXPIRED')
    deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-2')
    paypal.has('I-A', status)

    assert deliver(client, settings, user, 'I-A', event_id='evt-late') == 200

    assert membership(user) == (None, None, None)
    assert not SubscriptionPeriod.objects.filter(user=user, ended_at=None).exists()


def test_a_late_activation_does_not_undo_a_cancellation(client, settings, paypal):
    """Still in paid time and still linked. The end date the member was shown has to stay."""
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    user.refresh_from_db()
    ends = timezone.now() + timedelta(days=20)
    SubscriptionService.keep_until(user, 'paypal', ends)
    paypal.has('I-A', 'CANCELLED')

    assert deliver(client, settings, user, 'I-A', event_id='evt-late') == 200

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

    assert deliver(client, settings, user, 'I-OLD', event_id='evt-2') == 200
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
    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')


def test_access_is_kept_when_the_current_paypal_membership_cannot_be_read(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-NOW', began=-2)
    deliver(client, settings, user, 'I-NOW', tier='patron')
    paypal.has('I-OTHER', began=-1)
    paypal.subscriptions['I-NOW'] = requests.ConnectionError('down')

    assert deliver(client, settings, user, 'I-OTHER', event_id='evt-2') == 503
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
    """What was found out before the change no longer counts, so the event is judged again."""
    user = ProfileFactory().user
    paypal.has('I-A', began=-40)

    def stripe_gets_there_first(sub_id):
        if not Subscription.objects.exists():
            on_stripe(type(user).objects.get(pk=user.pk))
        return paypal.read(sub_id)

    with patch.object(PayPalService, 'get_subscription_details', side_effect=stripe_gets_there_first):
        assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('patron', 'stripe', None)
    assert paypal.asked == ['I-A', 'I-A']


def test_a_cancellation_that_lands_while_paypal_is_asked_is_kept(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    ends = timezone.now() + timedelta(days=20)

    def cancelled_meanwhile(sub_id):
        answer = dict(paypal.read(sub_id))
        paypal.has('I-A', 'CANCELLED')
        type(user).objects.filter(pk=user.pk).update(paypal_cancel_at=ends)
        return answer

    with patch.object(PayPalService, 'get_subscription_details', side_effect=cancelled_meanwhile):
        assert deliver(client, settings, user, 'I-A', event_id='evt-2') == 200
    user.refresh_from_db()
    assert user.paypal_cancel_at == ends


@pytest.mark.parametrize('custom_id', [None, '', 'not a number', [], {}])
def test_an_activation_that_names_nobody_asks_nothing_and_changes_nothing(paypal, custom_id):
    assert PayPalService.gather_facts(ACTIVATED, {'id': 'I-A', 'custom_id': custom_id}) == Facts()
    assert PayPalService.gather_facts(ACTIVATED, {}) == Facts()
    assert paypal.asked == []


def test_the_handler_asks_for_itself_when_nobody_did(paypal):
    """A caller other than the webhook gets the same protection, not a silent activation."""
    user = ProfileFactory().user
    resource = {'id': 'I-A', 'custom_id': str(user.pk), 'plan_id': 'P-X'}
    with patch.object(PayPalService, 'get_tier_from_plan_id', return_value='backer'):
        paypal.has('I-A', 'EXPIRED')
        assert PayPalService.handle_webhook_event(ACTIVATED, resource) is False
        assert membership(user) == (None, None, None)

        paypal.subscriptions['I-A'] = requests.ConnectionError('down')
        with pytest.raises(Unsettled):
            PayPalService.handle_webhook_event(ACTIVATED, resource)


def test_an_ordinary_renewal_asks_paypal_nothing(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.asked.clear()

    assert client.post(reverse('paypal_webhook'), content_type='application/json', data=json.dumps({
        'id': 'evt-s', 'event_type': 'PAYMENT.SALE.COMPLETED',
        'resource': {'billing_agreement_id': 'I-A'}})).status_code == 200
    assert PaymentEvent.objects.get(event_id='evt-s').result == 'handled'
    assert paypal.asked == []


def test_a_plan_we_do_not_know_is_kept_for_somebody_to_look_at(client, settings, paypal):
    """They have paid, so saying "handled" would hide it."""
    user = ProfileFactory().user
    paypal.has('I-A')
    with patch.object(PayPalService, 'get_tier_from_plan_id', return_value=None):
        assert deliver(client, settings, user, 'I-A') == 503
    assert membership(user) == (None, None, None)
    assert PaymentEvent.objects.get().last_error == 'the plan is not one of ours'


# ── paid, then cancelled before we heard about either ────────────────────────────────────────────────────

def cancelled(paypal, sub_id, paid, began=None):
    """Cancelled at PayPal, with the last payment `paid` days ago (None: PayPal gives no date)."""
    paypal.has(sub_id, 'CANCELLED', began=began if began is not None else paid or -1)
    paypal.subscriptions[sub_id].update(
        plan_id=PAYPAL_LADDER_PLANS['live']['backer']['monthly'],
        billing_info={'last_payment': {'time': iso(paid)}} if paid is not None else {})


def test_paid_time_is_given_although_it_was_cancelled_before_the_activation_arrived(client, settings, paypal):
    user = ProfileFactory().user
    cancelled(paypal, 'I-A', paid=-3)

    assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.CANCELLED', 'evt-c') == 200
    assert membership(user) == (None, None, None), 'the cancellation alone names nobody we know'
    assert deliver(client, settings, user, 'I-A') == 200

    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert 25 <= (user.paypal_cancel_at - timezone.now()).days <= 28, 'and it shows when that time ends'


def test_no_time_is_given_once_it_has_run_out(client, settings, paypal):
    user = ProfileFactory().user
    cancelled(paypal, 'I-A', paid=-50)
    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == (None, None, None)


def test_a_cancelled_subscription_with_no_payment_date_is_not_guessed_at(client, settings, paypal):
    user = ProfileFactory().user
    cancelled(paypal, 'I-A', paid=None)
    assert deliver(client, settings, user, 'I-A') == 503
    assert membership(user) == (None, None, None)


def test_paid_time_is_not_given_twice(client, settings, paypal):
    """It gave access before and that ended, so a late copy of its activation must not bring it back."""
    user = ProfileFactory().user
    suspended_member(client, settings, paypal, user)
    cancelled(paypal, 'I-A', paid=-3)

    assert deliver(client, settings, user, 'I-A', event_id='evt-late') == 200
    assert membership(user) == (None, None, None)


def test_a_payment_after_the_membership_failed_gives_its_time_even_when_cancelled_at_once(client, settings, paypal):
    """Suspended, paid again, and cancelled before the second activation was handled. They paid for a month."""
    user = ProfileFactory().user
    suspended_member(client, settings, paypal, user)
    PaymentEvent.objects.update(completed_at=timezone.now() - timedelta(days=40))
    cancelled(paypal, 'I-A', paid=-3, began=-40)

    assert deliver(client, settings, user, 'I-A', event_id='evt-again') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert user.paypal_cancel_at > timezone.now() + timedelta(days=20)


def suspended_member(client, settings, paypal, user):
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.has('I-A', 'SUSPENDED')
    deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.SUSPENDED', 'evt-2')
    assert membership(user) == (None, None, None)


def test_a_cancellation_that_comes_in_while_the_activation_is_worked_on_is_not_lost(client, settings, paypal):
    """It changes nothing itself, because nothing is linked yet. The activation has to notice it and ask again."""
    user = ProfileFactory().user
    paypal.has('I-A')

    def cancelled_meanwhile(sub_id):
        answer = dict(paypal.read(sub_id))
        if len(paypal.asked) == 1:
            cancelled(paypal, 'I-A', paid=-1)
            assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.CANCELLED', 'evt-c') == 200
        return answer

    with patch.object(PayPalService, 'get_subscription_details', side_effect=cancelled_meanwhile):
        assert deliver(client, settings, user, 'I-A') == 200

    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert user.paypal_cancel_at, 'it looks like a membership that goes on'


def test_a_cancellation_is_dated_by_the_last_payment_and_not_by_the_event(client, settings, paypal):
    """PayPal leaves the next billing date out after a cancellation, and a guess of 30 days was shown instead."""
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    cancelled(paypal, 'I-A', paid=-10)

    assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.CANCELLED', 'evt-c') == 200

    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert 17 <= (user.paypal_cancel_at - timezone.now()).days <= 21


def test_a_paid_then_cancelled_subscription_does_not_replace_a_live_one(client, settings, paypal):
    user = ProfileFactory().user
    on_stripe(user)
    cancelled(paypal, 'I-A', paid=-3)
    assert deliver(client, settings, user, 'I-A') == 200
    assert membership(user) == ('patron', 'stripe', None)


# ── late endings ─────────────────────────────────────────────────────────────────────────────────────────

ENDINGS = ['BILLING.SUBSCRIPTION.SUSPENDED', 'BILLING.SUBSCRIPTION.EXPIRED']


@pytest.mark.parametrize('ending', ENDINGS)
def test_a_late_ending_does_not_end_a_membership_that_is_active_again(client, settings, paypal, ending):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    sent = EmailLog.objects.count()

    assert deliver(client, settings, user, 'I-A', ending, 'evt-2') == 200

    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert EmailLog.objects.count() == sent, 'and nobody is told that a payment failed'


@pytest.mark.parametrize('ending', ENDINGS)
def test_an_ending_that_cannot_be_checked_is_sent_again_and_access_is_kept(client, settings, paypal, ending):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.subscriptions['I-A'] = requests.ConnectionError('down')

    assert deliver(client, settings, user, 'I-A', ending, 'evt-2') == 503
    assert membership(user) == ('backer', 'paypal', 'I-A')

    paypal.has('I-A', 'EXPIRED')
    assert deliver(client, settings, user, 'I-A', ending, 'evt-2') == 200
    assert membership(user) == (None, None, None)


def test_a_late_failure_does_not_take_the_time_they_paid_for_since(client, settings, paypal):
    """The payment failed, they paid again and then cancelled. Only then does the failure come in."""
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    cancelled(paypal, 'I-A', paid=-3)
    sent = EmailLog.objects.count()

    assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.SUSPENDED', 'evt-2') == 200
    assert membership(user) == ('backer', 'paypal', 'I-A')
    assert EmailLog.objects.count() == sent


@pytest.mark.parametrize('ending, paid, ends', [
    ('BILLING.SUBSCRIPTION.EXPIRED', -29.5, True),       # about a day left by our count: PayPal says it is over
    ('BILLING.SUBSCRIPTION.EXPIRED', -10, False),        # weeks left: one of the two is wrong, so keep access
    ('BILLING.SUBSCRIPTION.SUSPENDED', -50, True),
])
def test_an_ending_of_a_cancelled_subscription_goes_by_the_paid_time(client, settings, paypal, ending, paid, ends):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    cancelled(paypal, 'I-A', paid=paid)

    assert deliver(client, settings, user, 'I-A', ending, 'evt-2') == 200
    assert membership(user) == ((None, None, None) if ends else ('backer', 'paypal', 'I-A'))


@pytest.mark.parametrize('answer', [{}, {'status': 'APPROVAL_PENDING'}, {'status': 'CANCELLED'}])
def test_an_ending_that_paypal_does_not_bear_out_keeps_access(client, settings, paypal, answer):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.subscriptions['I-A'] = answer

    assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-2') == 503
    assert membership(user) == ('backer', 'paypal', 'I-A')


def test_the_email_about_an_ending_names_the_plan_it_was_for_and_is_the_only_one(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A', tier='patron')
    paypal.has('I-A', 'SUSPENDED')
    mail.outbox.clear()

    deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.SUSPENDED', 'evt-2')

    (sent,) = mail.outbox
    assert 'Patron' in sent.body + ''.join(str(part) for part, _ in sent.alternatives)


def test_the_first_payment_sends_no_second_email_and_a_renewal_does(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    EmailLog.objects.all().delete()                       # the welcome email can still be on its way

    def pay(event_id):
        client.post(reverse('paypal_webhook'), content_type='application/json', data=json.dumps({
            'id': event_id, 'event_type': 'PAYMENT.SALE.COMPLETED', 'resource': {'billing_agreement_id': 'I-A'}}))
        return EmailLog.objects.filter(user=user, email_type='payment_succeeded').count()

    assert pay('evt-sale-1') == 0
    PaymentEvent.objects.update(completed_at=timezone.now() - timedelta(days=30))
    assert pay('evt-sale-2') == 1


def test_a_member_without_a_profile_is_told_about_the_first_payment(client, settings, paypal):
    """They get no welcome email, so this is the only one."""
    user = UserFactory()
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    client.post(reverse('paypal_webhook'), content_type='application/json', data=json.dumps({
        'id': 'evt-sale', 'event_type': 'PAYMENT.SALE.COMPLETED', 'resource': {'billing_agreement_id': 'I-A'}}))
    assert list(EmailLog.objects.filter(user=user).values_list('email_type', flat=True)) == ['payment_succeeded']


def test_another_kind_of_event_is_not_called_handled(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.UPDATED', 'evt-2') == 200
    assert PaymentEvent.objects.get(event_id='evt-2').result == 'ignored'


# ── two subscriptions at once ────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('ending', ENDINGS)
def test_the_older_subscription_takes_over_when_the_newer_one_ends(client, settings, paypal, ending):
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-40)
    deliver(client, settings, user, 'I-OLD')
    paypal.has('I-NEW', began=-2)
    deliver(client, settings, user, 'I-NEW', event_id='evt-2', tier='patron')
    assert membership(user) == ('patron', 'paypal', 'I-NEW')
    sent = EmailLog.objects.count()

    paypal.subscriptions['I-OLD']['plan_id'] = PAYPAL_LADDER_PLANS['live']['backer']['monthly']
    paypal.has('I-NEW', 'EXPIRED', began=-2)
    assert deliver(client, settings, user, 'I-NEW', ending, 'evt-3') == 200

    assert membership(user) == ('backer', 'paypal', 'I-OLD')
    assert EmailLog.objects.count() == sent, 'they are still a member, so nobody says it ended or failed'


def test_a_subscription_that_was_refused_takes_over_when_the_current_one_ends(client, settings, paypal):
    """The old one's activation arrives late and loses to the newer one. PayPal goes on charging for both."""
    user = ProfileFactory().user
    paypal.has('I-NEW', began=-2)
    deliver(client, settings, user, 'I-NEW', tier='patron')
    paypal.has('I-OLD', began=-40)
    deliver(client, settings, user, 'I-OLD', event_id='evt-2')
    assert membership(user) == ('patron', 'paypal', 'I-NEW')
    assert renewed(client, 'I-OLD') == 200

    cancelled(paypal, 'I-OLD', paid=-3, began=-40)
    paypal.has('I-NEW', 'EXPIRED', began=-2)
    assert deliver(client, settings, user, 'I-NEW', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-3') == 200

    assert membership(user) == ('backer', 'paypal', 'I-OLD')
    assert user.paypal_cancel_at > timezone.now()


def test_the_subscription_that_goes_on_is_chosen_over_one_that_was_cancelled(client, settings, paypal):
    user = ProfileFactory().user
    for n, sub_id in enumerate(['I-1', 'I-2', 'I-3', 'I-4']):
        paypal.has(sub_id, began=-40 + n)
        deliver(client, settings, user, sub_id, event_id=f'evt-{sub_id}')
        assert renewed(client, sub_id) == 200
    cancelled(paypal, 'I-1', paid=-3)
    cancelled(paypal, 'I-2', paid=-20)
    paypal.subscriptions['I-3']['plan_id'] = PAYPAL_LADDER_PLANS['live']['patron']['monthly']
    assert PayPalService.find_replacement(user, besides='I-4') == Replacement('I-3', 'patron')

    paypal.has('I-3', 'EXPIRED')
    assert PayPalService.find_replacement(user, besides='I-4').subscription_id == 'I-1', 'the one that lasts longest'

    paypal.has('I-3')
    paypal.subscriptions['I-3']['plan_id'] = 'P-UNKNOWN'
    assert PayPalService.find_replacement(user, besides='I-4').subscription_id == 'I-1', 'one we do know is there'


def test_another_subscription_on_a_plan_we_do_not_know_keeps_access_until_somebody_looks(client, settings, paypal):
    """They still pay for something, so the membership is not ended as if nothing were left."""
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-60)
    deliver(client, settings, user, 'I-OLD')
    paypal.has('I-NEW', began=-2)
    deliver(client, settings, user, 'I-NEW', event_id='evt-2')
    paypal.subscriptions['I-OLD']['plan_id'] = 'P-UNKNOWN'
    paypal.has('I-NEW', 'EXPIRED', began=-2)

    assert deliver(client, settings, user, 'I-NEW', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-3') == 503
    assert membership(user) == ('backer', 'paypal', 'I-NEW')


@pytest.mark.parametrize('other', ['EXPIRED', 'SUSPENDED', 'gone', 'cancelled and over'])
def test_a_subscription_that_covers_nothing_takes_over_nothing(client, settings, paypal, other):
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-60)
    deliver(client, settings, user, 'I-OLD')
    paypal.has('I-NEW', began=-2)
    deliver(client, settings, user, 'I-NEW', event_id='evt-2')
    if other == 'gone':
        del paypal.subscriptions['I-OLD']
    elif other == 'cancelled and over':
        cancelled(paypal, 'I-OLD', paid=-50)
    else:
        paypal.has('I-OLD', other)
    paypal.has('I-NEW', 'EXPIRED', began=-2)

    assert deliver(client, settings, user, 'I-NEW', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-3') == 200
    assert membership(user) == (None, None, None)


def test_access_is_kept_when_the_other_subscription_cannot_be_read(client, settings, paypal):
    user = ProfileFactory().user
    paypal.has('I-OLD', began=-60)
    deliver(client, settings, user, 'I-OLD')
    paypal.has('I-NEW', began=-2)
    deliver(client, settings, user, 'I-NEW', event_id='evt-2')
    paypal.has('I-NEW', 'EXPIRED', began=-2)
    paypal.subscriptions['I-OLD'] = requests.ConnectionError('down')

    assert deliver(client, settings, user, 'I-NEW', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-3') == 503
    assert membership(user) == ('backer', 'paypal', 'I-NEW')


# ── a gift that was taken back ───────────────────────────────────────────────────────────────────────────

def test_a_gift_that_was_taken_back_does_not_return_after_a_paid_membership(client, settings, paypal):
    """Premium was cleared and the mark was left. Subscribing, then stopping, must not bring the gift back."""
    user = ProfileFactory().user
    user.gifted_tier = 'sponsor'
    user.save()
    paypal.has('I-A')
    deliver(client, settings, user, 'I-A')
    paypal.has('I-A', 'EXPIRED')

    assert deliver(client, settings, user, 'I-A', 'BILLING.SUBSCRIPTION.EXPIRED', 'evt-2') == 200
    assert membership(user) == (None, None, None)
    assert user.gifted_tier is None
