"""One member who pays through PayPal or Stripe, and the events about their subscription, sent to the real webhooks.

Faked: the two signature checks, and what Stripe and PayPal answer when they are asked. Import the fixtures you use.
"""
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
import stripe
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Event as StripeMirrorEvent, Subscription

from tests.factories import ProfileFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.models import CustomUser
from users.services.paypal_service import PayPalService
from users.services.subscription_service import SubscriptionService

SECRET = 'whsec_test_events'
PLANS = PAYPAL_LADDER_PLANS['live']['backer']


def invoice(paid_at, cut_short=False):
    """A paid Stripe invoice for one month."""
    return {'lines': {'has_more': cut_short, 'data': [{'amount': 500, 'period': {
        'start': paid_at.timestamp(), 'end': (paid_at + timedelta(days=30)).timestamp()}}]}}


class Provider:
    """One member who pays through this provider, and the events about their subscription."""

    def __init__(self, client):
        self.client = client
        self.user = ProfileFactory().user
        self.status = 'active'      # what the provider says the subscription is NOW
        self.paid = timezone.now() - timedelta(days=50)      # the last payment, for one month
        self.asked = 0
        self.error = None

    def stop(self, status, paid_days_ago, event_id='evt-end'):
        """The provider stops, `paid_days_ago` days after the last payment."""
        self.paid = timezone.now() - timedelta(days=paid_days_ago)
        self.status = status
        return self.send(self.stopped_by[status], event_id)

    def answer(self):
        self.asked += 1
        if self.error:
            raise self.error

    def membership(self):
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        return self.user.premium_tier, self.user.subscription_provider, self.user.profile.user_is_premium


class ViaPayPal(Provider):
    name = 'paypal'
    stopped_by = {status: f'BILLING.SUBSCRIPTION.{status.upper()}' for status in ('cancelled', 'suspended', 'expired')}
    interval = 'monthly'

    def read(self, sub_id):
        self.answer()
        return {'id': sub_id, 'status': self.status.upper(), 'plan_id': PLANS.get(self.interval), 'create_time': '2026-12-01T00:00:00Z',
                'billing_info': {'last_payment': {'time': self.paid.isoformat()}}}

    def start(self, event_id='evt-1'):
        return self.send('BILLING.SUBSCRIPTION.ACTIVATED', event_id)

    def end(self, event_id='evt-end'):
        self.status = 'expired'
        return self.send('BILLING.SUBSCRIPTION.EXPIRED', event_id)

    def send(self, event_type, event_id, resource=None, **headers):
        body = {'id': event_id, 'event_type': event_type, 'resource': resource or {
            'id': 'I-A', 'custom_id': str(self.user.pk), 'plan_id': PLANS['monthly']}}
        return self.client.post(reverse('paypal_webhook'), data=json.dumps(body), content_type='application/json',
                                **headers).status_code


class ViaStripe(Provider):
    name = 'stripe'
    stopped_by = {'canceled': 'customer.subscription.deleted', 'unpaid': 'customer.subscription.updated'}

    def __init__(self, client):
        super().__init__(client)
        Customer.objects.create(id='cus_a', livemode=False)
        self.others = []            # more subscriptions of theirs: ({id, customer, status}, paid invoices)
        self.cut_short = self.never_paid = False
        self.period_end = None      # the BILLING period, which says nothing about what was paid
        CustomUser.objects.filter(pk=self.user.pk).update(stripe_customer_id='cus_a')

    def refresh_the_copy(self, *args):
        """What dj-stripe does when an event comes in: read the subscription and save it."""
        self.answer()
        Subscription.objects.update_or_create(id='sub_a', defaults={
            'customer_id': 'cus_a', 'livemode': False, 'stripe_data': {
                'id': 'sub_a', 'status': self.status, 'current_period_end': self.period_end and self.period_end.timestamp()}})

    def read(self, resource, **params):
        """What Stripe answers when it is asked, as opposed to what our copy says."""
        paid = [] if self.never_paid else [invoice(self.paid, self.cut_short)]
        theirs = [({'id': 'sub_a', 'customer': 'cus_a', 'status': self.status}, paid), *self.others]
        if resource is stripe.Invoice:
            assert params['status'] == 'paid'
            return next(paid for subscription, paid in theirs if subscription['id'] == params['subscription'])
        assert params['status'] == 'all'
        return [subscription for subscription, _ in theirs if subscription['customer'] == params['customer']]

    def start(self, event_id='evt-1'):
        return self.send('customer.subscription.created', event_id)

    def end(self, event_id='evt-end'):
        self.status = 'canceled'
        return self.send('customer.subscription.deleted', event_id)

    def send(self, event_type, event_id, resource=None):
        body = json.dumps({
            'id': event_id, 'object': 'event', 'api_version': '2025-12-15.clover', 'created': 1792112577,
            'livemode': False, 'pending_webhooks': 1, 'request': None, 'type': event_type,
            'data': {'object': resource or {'id': 'sub_a', 'object': 'subscription', 'customer': 'cus_a',
                                            'status': self.status}}})
        signature = stripe.WebhookSignature.generate_signature_header(body, SECRET)
        return self.client.post(reverse('stripe_webhook'), data=body, content_type='application/json',
                                HTTP_STRIPE_SIGNATURE=signature).status_code


@pytest.fixture
def paypal(client):
    fake = ViaPayPal(client)
    with patch.object(PayPalService, 'get_subscription_details', side_effect=fake.read), \
            patch.object(PayPalService, 'verify_webhook_signature', return_value=True), \
            patch('users.services.subscription_service.send_subscription_notification'):
        yield fake


@pytest.fixture
def via_stripe(client, settings):
    settings.DJSTRIPE_WEBHOOK_SECRET = SECRET
    fake = ViaStripe(client)
    with patch('djstripe.models.Account.get_or_retrieve_for_api_key', return_value=None), \
            patch.object(StripeMirrorEvent, 'invoke_webhook_handlers', side_effect=fake.refresh_the_copy), \
            patch('users.services.stripe_evidence.stripe_list', side_effect=fake.read), \
            patch.object(SubscriptionService, 'get_tier_from_product_id', return_value='backer'), \
            patch('users.services.subscription_service.send_subscription_notification'):
        yield fake


@pytest.fixture(params=['paypal', 'via_stripe'])
def provider(request):
    return request.getfixturevalue(request.param)
