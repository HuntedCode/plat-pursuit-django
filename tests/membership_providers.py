"""Stripe and PayPal as the membership report and the nightly check see them. Import the fixture you use."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
import stripe
from django.utils import timezone
from djstripe.models import Customer, Subscription

from tests.factories import ProfileFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.services.paypal_service import PayPalService

MONTHLY = PAYPAL_LADDER_PLANS['live']['backer']['monthly']


def ts(days):
    return int((timezone.now() + timedelta(days=days)).timestamp())


def iso(days):
    return (timezone.now() + timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')


class Providers:
    """Stripe and PayPal, as far as the report can see them. A value that is an exception is raised."""

    def __init__(self):
        self.subscriptions, self.invoices, self.paypal = [], {}, {}
        self.listed = None          # what PayPal's list returns; None means everything ACTIVE or SUSPENDED
        self.invoice_requests = []

    def stripe(self, sub_id, customer, status='active', period_end=20, paid_until=None, **extra):
        self.subscriptions.append({
            'id': sub_id, 'object': 'subscription', 'livemode': True, 'customer': customer, 'status': status,
            'created': ts(-100), 'items': {'object': 'list', 'data': [
                {'id': 'si_1', 'current_period_start': ts(period_end - 30), 'current_period_end': ts(period_end)}]},
            **extra})
        if paid_until is not None:
            self.invoices[sub_id] = [{'id': 'in_1', 'object': 'invoice', 'lines': {
                'object': 'list', 'has_more': False, 'data': [{'amount': 400, 'period': {'end': ts(paid_until)}}]}}]

    def paypal_sub(self, sub_id, status='ACTIVE', paid=-10, custom_id=None, **info):
        self.paypal[sub_id] = {
            'id': sub_id, 'status': status, 'plan_id': MONTHLY, 'custom_id': custom_id, 'start_time': iso(-100),
            'subscriber': {'email_address': 'payer@example.com', 'name': {'given_name': 'Secretname'}},
            'billing_info': {'last_payment': {'time': iso(paid)}, **info}}

    def list_stripe(self, rows, **params):
        assert params['api_key'] == 'sk_live_test', 'the key must be named, or a stored one could be used'
        if isinstance(rows, Exception):
            raise rows
        return stripe.ListObject.construct_from(
            {'object': 'list', 'data': rows, 'has_more': False, 'url': '/v1/x'}, 'key')

    def list_subscriptions(self, customer=None, **params):
        rows = self.subscriptions
        if customer and not isinstance(rows, Exception):
            rows = [row for row in rows if row['customer'] == customer]
        return self.list_stripe(rows, **params)

    def list_invoices(self, **params):
        assert params['status'] == 'paid'
        self.invoice_requests.append(params['subscription'])
        return self.list_stripe(self.invoices.get(params['subscription'], []), **params)

    def paypal_details(self, sub_id):
        if sub_id not in self.paypal:
            raise requests.HTTPError('payer@example.com', response=SimpleNamespace(status_code=404))
        if isinstance(self.paypal[sub_id], Exception):
            raise self.paypal[sub_id]
        return self.paypal[sub_id]

    def paypal_list(self, *statuses):
        if isinstance(self.listed, Exception):
            raise self.listed
        if self.listed is not None:
            return self.listed
        return [{'id': pk, 'status': sub['status']} for pk, sub in self.paypal.items()
                if not isinstance(sub, Exception) and sub['status'] in statuses]


@pytest.fixture
def providers(settings):
    settings.STRIPE_MODE = settings.PAYPAL_MODE = 'live'
    settings.STRIPE_SECRET_KEY = 'sk_live_test'
    settings.AUDIT_REPORT_EMAIL = 'ops@example.com'
    fake = Providers()
    with patch.object(stripe.Subscription, 'list',
                      side_effect=fake.list_subscriptions), \
            patch.object(stripe.Invoice, 'list', side_effect=fake.list_invoices), \
            patch.object(PayPalService, 'get_subscription_details', side_effect=fake.paypal_details), \
            patch.object(PayPalService, 'list_subscriptions', side_effect=fake.paypal_list):
        yield fake


def member(provider='', tier='backer', **fields):
    profile = ProfileFactory()
    user = profile.user
    user.premium_tier, user.subscription_provider = tier, provider or None
    for name, value in fields.items():
        setattr(user, name, value)
    user.save()
    if tier:
        profile.update_profile_premium(True)
    return user


def copy_of(sub_id, customer_id, status='active', subscriber=None):
    """Our local dj-stripe copy, which the report compares but never believes."""
    customer, _ = Customer.objects.get_or_create(id=customer_id, defaults={'subscriber': subscriber, 'livemode': True})
    return Subscription.objects.create(id=sub_id, customer=customer, livemode=True, stripe_data={'status': status})
