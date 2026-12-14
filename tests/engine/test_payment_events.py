"""Every payment event is handled exactly once, and one that could not be handled is sent again and stays visible.

Both providers go through their real webhook. Faked: the two signature checks, and what Stripe and PayPal answer
when they are asked. What two deliveries do to each other at the same moment is in `test_payment_event_races.py`,
and what each PayPal event means for a membership is in `test_paypal_activation.py`.
"""
import json
from datetime import timedelta
from decimal import Decimal
from html.parser import HTMLParser
from unittest.mock import Mock, patch

import pytest
import stripe
from django.contrib import admin
from django.core.cache import cache
from django.db import OperationalError
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Event as StripeMirrorEvent, Subscription

from core.models import EmailLog
from fundraiser.models import Donation, Fundraiser
from tests.factories import ProfileFactory, UserFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.models import CustomUser, PaymentEvent
from users.services import payment_events
from users.services.membership_reconciliation import Report, _report_open_events
from users.services.paypal_service import PayPalService
from users.services.subscription_service import SubscriptionService

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('on_commit_now')]

SECRET = 'whsec_test_events'
PLAN = PAYPAL_LADDER_PLANS['live']['backer']['monthly']


class Provider:
    """One member who pays through this provider, and the events about their subscription."""

    def __init__(self, client):
        self.client = client
        self.user = ProfileFactory().user
        self.status = 'active'      # what the provider says the subscription is NOW
        self.asked = 0
        self.error = None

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

    def read(self, sub_id):
        self.answer()
        return {'id': sub_id, 'status': self.status.upper(), 'plan_id': PLAN, 'create_time': '2026-12-01T00:00:00Z'}

    def start(self, event_id='evt-1'):
        return self.send('BILLING.SUBSCRIPTION.ACTIVATED', event_id)

    def end(self, event_id='evt-end'):
        self.status = 'expired'
        return self.send('BILLING.SUBSCRIPTION.EXPIRED', event_id)

    def send(self, event_type, event_id, resource=None, **headers):
        body = {'id': event_id, 'event_type': event_type, 'resource': resource or {
            'id': 'I-A', 'custom_id': str(self.user.pk), 'plan_id': PLAN}}
        return self.client.post(reverse('paypal_webhook'), data=json.dumps(body), content_type='application/json',
                                **headers).status_code


class ViaStripe(Provider):
    name = 'stripe'

    def __init__(self, client):
        super().__init__(client)
        Customer.objects.create(id='cus_a', livemode=False)
        CustomUser.objects.filter(pk=self.user.pk).update(stripe_customer_id='cus_a')

    def refresh_the_copy(self, *args):
        """What dj-stripe does when an event comes in: read the subscription and save it."""
        self.answer()
        Subscription.objects.update_or_create(id='sub_a', defaults={
            'customer_id': 'cus_a', 'livemode': False, 'stripe_data': {'id': 'sub_a', 'status': self.status}})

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
            patch.object(SubscriptionService, 'get_tier_from_product_id', return_value='backer'), \
            patch('users.services.subscription_service.send_subscription_notification'):
        yield fake


@pytest.fixture(params=['paypal', 'via_stripe'])
def provider(request):
    return request.getfixturevalue(request.param)


def emails(user, kind='subscription_welcome'):
    return EmailLog.objects.filter(user=user, email_type=kind).count()


# ── once, and only once ──────────────────────────────────────────────────────────────────────────────────

def test_an_event_is_handled_once_however_often_it_is_sent(provider):
    assert [provider.start(), provider.start(), provider.start()] == [200, 200, 200]

    assert provider.membership() == ('backer', provider.name, True)
    event = PaymentEvent.objects.get()
    assert (event.provider, event.event_id, event.user, event.result, event.attempts, event.last_error) == (
        provider.name, 'evt-1', provider.user, 'handled', 1, '')
    assert event.completed_at is not None
    assert emails(provider.user) == 1 and provider.asked == 1


def test_the_same_id_from_the_other_provider_is_another_event(paypal, via_stripe):
    assert paypal.start('evt-1') == via_stripe.start('evt-1') == 200
    assert PaymentEvent.objects.filter(event_id='evt-1', result='handled').count() == 2


def test_a_late_copy_of_the_start_does_not_bring_back_what_has_ended(provider):
    provider.start()
    provider.end()
    assert provider.start('evt-other-id') == 200
    assert provider.membership() == (None, None, False)


def test_an_event_about_nobody_is_recorded_and_not_sent_again(paypal):
    assert paypal.send('PAYMENT.SALE.COMPLETED', 'evt-x', {'id': 'S-1', 'billing_agreement_id': 'I-UNKNOWN'}) == 200
    event = PaymentEvent.objects.get()
    assert (event.result, event.user, event.subscription_id) == ('ignored', None, 'I-UNKNOWN')


@pytest.mark.parametrize('invoice', [
    {'subscription': 'sub_a'},                                                       # older API versions
    {'parent': {'subscription_details': {'subscription': 'sub_a'}}},                 # today's
])
def test_an_invoice_event_is_filed_under_its_subscription(via_stripe, invoice):
    via_stripe.send('invoice.finalized', 'evt-i', {'id': 'in_1', 'object': 'invoice', 'customer': 'cus_a', **invoice})
    assert PaymentEvent.objects.get().subscription_id == 'sub_a'


def test_a_paypal_event_without_an_id_goes_by_its_delivery_id(paypal):
    assert paypal.send('BILLING.SUBSCRIPTION.ACTIVATED', None, HTTP_PAYPAL_TRANSMISSION_ID='tx-9') == 200
    assert PaymentEvent.objects.get().event_id == 'transmission:tx-9'
    assert paypal.send('BILLING.SUBSCRIPTION.ACTIVATED', None) == 400, 'with neither it could not be told apart'


def test_the_duplicate_check_does_not_need_redis(paypal):
    """The production cache pointed at a closed port, so this is django-redis's own failure and not a guess at it."""
    from django_redis.cache import RedisCache
    away = RedisCache('redis://127.0.0.1:1/0', {'OPTIONS': {
        'CLIENT_CLASS': 'django_redis.client.DefaultClient', 'IGNORE_EXCEPTIONS': True,
        'SOCKET_CONNECT_TIMEOUT': 1}})
    with patch('users.services.paypal_service.cache', away):
        assert paypal.start() == paypal.start() == 200
    cache.clear()
    assert paypal.start() == 200
    assert paypal.membership() == ('backer', 'paypal', True)
    assert emails(paypal.user) == 1


# ── failures ─────────────────────────────────────────────────────────────────────────────────────────────

def failing_halfway(error):
    """Fails after the member's row was already written, so only an undone transaction leaves it untouched."""
    return patch.object(SubscriptionService, 'reconcile_premium', side_effect=error)


@pytest.mark.parametrize('moment', ['start', 'end'])
def test_a_failure_changes_nothing_stays_visible_and_is_handled_when_sent_again(provider, moment):
    if moment == 'end':
        provider.start('evt-0')
    before = provider.membership()
    sent = EmailLog.objects.count()

    with failing_halfway(RuntimeError('somebody@example.com')):
        assert getattr(provider, moment)('evt-f') == 503

    assert provider.membership() == before
    assert EmailLog.objects.count() == sent, 'they were told about a change that was undone'
    event = PaymentEvent.objects.get(event_id='evt-f')
    assert (event.completed_at, event.result, event.attempts, event.user) == (None, '', 1, provider.user)
    assert event.last_error == 'RuntimeError', 'the text of an unknown error can hold personal details'

    assert getattr(provider, moment)('evt-f') == 200
    assert provider.membership() == (('backer', provider.name, True) if moment == 'start' else (None, None, False))
    event.refresh_from_db()
    assert (event.result, event.attempts, event.last_error) == ('handled', 2, '')
    assert EmailLog.objects.count() == sent + 1


def test_a_worker_killed_halfway_leaves_the_event_open(provider):
    with failing_halfway(SystemExit), pytest.raises(SystemExit):
        provider.start()

    assert provider.membership() == (None, None, False)
    event = PaymentEvent.objects.get()
    assert (event.completed_at, event.attempts, event.last_error) == (None, 1, ''), 'empty means interrupted'

    with failing_halfway(RuntimeError()):
        provider.start()
    with failing_halfway(SystemExit), pytest.raises(SystemExit):
        provider.start()
    event.refresh_from_db()
    assert (event.attempts, event.last_error) == (3, ''), 'the reason belonged to the attempt before'
    assert provider.start() == 200
    assert provider.membership() == ('backer', provider.name, True)


def test_a_provider_that_cannot_be_read_is_asked_again_later(provider):
    provider.error = stripe.APIConnectionError('down') if provider.name == 'stripe' else ValueError('not JSON')
    assert provider.start() == 503
    assert provider.membership() == (None, None, False)
    assert PaymentEvent.objects.get().last_error

    provider.error = None
    assert provider.start() == 200
    assert provider.membership() == ('backer', provider.name, True)


def test_the_stripe_copy_is_refreshed_again_on_a_later_attempt(via_stripe):
    """dj-stripe refreshes only the first time it sees an event. By the second attempt things can have changed."""
    with failing_halfway(RuntimeError()):
        assert via_stripe.start() == 503
    via_stripe.status = 'canceled'

    assert via_stripe.start() == 200
    assert via_stripe.asked == 2
    assert via_stripe.membership() == (None, None, False), 'it went by the copy from the first attempt'


def test_an_older_read_of_stripe_that_is_saved_last_does_not_decide(via_stripe):
    """Two events about one subscription overlap. The ending saves "canceled" in our copy, and then the other one,
    which had read Stripe earlier, saves "active" over it. So the ending sees a membership that goes on, changes
    nothing and is done. The other one has to notice that an event was handled meanwhile, and look again."""
    via_stripe.start()
    save = via_stripe.refresh_the_copy
    reads = []

    def overlapping(*args):
        reads.append(via_stripe.status)
        if len(reads) == 1:                              # the update: it has read "active", and is slow to save it
            via_stripe.status = 'canceled'
            assert via_stripe.send('customer.subscription.deleted', 'evt-end') == 200
        elif len(reads) == 2:                            # the ending: its "canceled" is overwritten at once
            via_stripe.status = 'active'
            save()
            via_stripe.status = 'canceled'
        else:
            save()

    with patch.object(StripeMirrorEvent, 'invoke_webhook_handlers', side_effect=overlapping):
        assert via_stripe.send('customer.subscription.updated', 'evt-update') == 200

    assert reads == ['active', 'canceled', 'canceled']
    assert via_stripe.membership() == (None, None, False)


def test_two_deliveries_of_one_event_do_not_leave_an_old_copy_behind(via_stripe):
    """One has read Stripe and is slow. Meanwhile the membership ends and the other delivery finishes. The slow one
    then saves what it read long ago. Left like that, the copy would say they still have a subscription."""
    via_stripe.start()
    save = via_stripe.refresh_the_copy
    slow = [True]

    def overlapping(*args):
        if slow:
            slow.clear()
            via_stripe.end()
            assert via_stripe.send('customer.subscription.updated', 'evt-update') == 200
            via_stripe.status = 'active'
            save()
            via_stripe.status = 'canceled'
        else:
            save()

    with patch.object(StripeMirrorEvent, 'invoke_webhook_handlers', side_effect=overlapping):
        assert via_stripe.send('customer.subscription.updated', 'evt-update') == 200

    assert via_stripe.membership() == (None, None, False)
    assert Subscription.objects.get(id='sub_a').stripe_data['status'] == 'canceled'


@pytest.mark.parametrize('kind', ['paused', 'resumed', 'trial_will_end', 'pending_update_applied'])
def test_every_kind_of_subscription_event_brings_the_membership_in_line(via_stripe, kind):
    """Each of them refreshes our copy. One that did not look at the membership could leave the two different."""
    via_stripe.start()
    via_stripe.status = 'canceled'
    assert via_stripe.send(f'customer.subscription.{kind}', 'evt-other') == 200
    assert via_stripe.membership() == (None, None, False)


def test_a_product_we_do_not_know_keeps_access_and_stays_visible(via_stripe):
    """They are paying for something. It used to end their membership."""
    via_stripe.start()
    with patch.object(SubscriptionService, 'get_tier_from_product_id', return_value=None):
        assert via_stripe.send('customer.subscription.updated', 'evt-update') == 503
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert PaymentEvent.objects.get(event_id='evt-update').last_error == 'the Stripe product is not one of ours'


def test_nothing_is_confirmed_while_our_database_is_away(provider):
    with patch.object(PaymentEvent.objects, 'get_or_create', side_effect=OperationalError('away')):
        assert provider.start() == 503
    assert not PaymentEvent.objects.exists()
    assert provider.start() == 200


def test_a_database_that_goes_away_halfway_still_gets_an_error_answer(provider, monkeypatch):
    """Then not even the reason can be saved. An empty one on an open event says as much."""
    away = OperationalError('away')

    def lose_the_database(*args):
        monkeypatch.setattr(PaymentEvent.objects, 'filter', Mock(side_effect=away))
        raise away

    monkeypatch.setattr(payment_events, '_handle', lose_the_database)
    assert provider.start() == 503
    monkeypatch.undo()
    assert PaymentEvent.objects.get().last_error == ''


def test_a_membership_that_never_holds_still_is_left_for_later(paypal):
    def somebody_else_writes(sub_id):
        CustomUser.objects.filter(pk=paypal.user.pk).update(stripe_customer_id=f'cus_{paypal.asked}')
        return paypal.read(sub_id)

    with patch.object(PayPalService, 'get_subscription_details', side_effect=somebody_else_writes):
        assert paypal.start() == 503
    assert paypal.asked == payment_events.ROUNDS
    assert PaymentEvent.objects.get().last_error == 'the membership kept changing at the same moment'
    assert paypal.start() == 200


# ── moving between providers ─────────────────────────────────────────────────────────────────────────────

def test_a_paypal_subscription_left_behind_takes_over_when_stripe_ends(paypal, via_stripe):
    """They paid through PayPal, then also took out a Stripe membership. PayPal was never cancelled."""
    CustomUser.objects.filter(pk=via_stripe.user.pk).update(stripe_customer_id=None)
    CustomUser.objects.filter(pk=paypal.user.pk).update(stripe_customer_id='cus_a')
    paypal.start('evt-p')
    via_stripe.start('evt-s')
    assert paypal.membership() == ('backer', 'stripe', True)
    assert PaymentEvent.objects.get(event_id='evt-s').unlinked_subscription_id == 'I-A'
    asked = paypal.asked

    via_stripe.status = 'past_due'
    via_stripe.send('customer.subscription.updated', 'evt-u')
    assert paypal.asked == asked, 'nothing ends, so there is nothing to ask'

    assert via_stripe.end() == 200
    assert paypal.membership() == ('backer', 'paypal', True)
    assert paypal.user.paypal_subscription_id == 'I-A'
    assert emails(paypal.user, 'subscription_cancelled') == 0


@pytest.mark.parametrize('owner, step, when', [
    (payment_events.StripeEvent, 'prepare', 'after'),                   # just before the lock
    (SubscriptionService, 'update_user_subscription', 'before'),        # and at the last moment, under the lock
])
def test_an_ending_seen_by_another_event_still_looks_for_the_other_subscription(
        paypal, via_stripe, owner, step, when):
    """An ordinary update reads "active", so it does not ask PayPal about anything. Before it changes anything, the
    ending has refreshed our copy. It must not end the membership on that, with nobody having asked PayPal."""
    CustomUser.objects.filter(pk=via_stripe.user.pk).update(stripe_customer_id=None)
    CustomUser.objects.filter(pk=paypal.user.pk).update(stripe_customer_id='cus_a')
    paypal.start('evt-p')
    via_stripe.start('evt-s')
    real = getattr(owner, step)

    def refresh():
        via_stripe.status = 'canceled'
        via_stripe.refresh_the_copy()

    def the_ending_refreshes_meanwhile(*args):
        if when == 'before':
            refresh()
        answer = real(*args)
        if when == 'after':
            refresh()
        return answer

    with patch.object(owner, step, the_ending_refreshes_meanwhile):
        assert via_stripe.send('customer.subscription.updated', 'evt-u') == 200
    assert paypal.membership() == ('backer', 'paypal', True)
    assert paypal.user.paypal_subscription_id == 'I-A'


# ── donations ────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def donation():
    fundraiser = Fundraiser.objects.create(name='Art', slug='art', description='x', campaign_type='badge_artwork',
                                           start_date=timezone.now() - timedelta(days=1))
    profile = ProfileFactory()
    return Donation.objects.create(fundraiser=fundraiser, user=profile.user, profile=profile, amount=Decimal('10'),
                                   provider='paypal', provider_transaction_id='pending_1', status='pending')


def donate(provider, donation):
    if provider.name == 'paypal':
        return provider.send('PAYMENT.CAPTURE.COMPLETED', 'evt-d', {'id': 'CAP-1', 'custom_id': str(donation.pk)})
    return provider.send('checkout.session.completed', 'evt-d', {
        'id': 'cs_1', 'object': 'checkout.session', 'customer': None,
        'metadata': {'type': 'fundraiser_donation', 'donation_id': str(donation.pk)}})


def test_a_donation_is_completed_once_and_kept_when_it_fails(provider, donation):
    with patch('fundraiser.services.donation_service.DonationService._send_donation_receipt_email') as receipt, \
            patch('fundraiser.services.donation_service.DonationService._send_donation_notification'), \
            patch('fundraiser.services.donation_service.DonationService._send_discord_notification'):
        with patch.object(Donation, 'save', side_effect=RuntimeError):
            assert donate(provider, donation) == 503
        assert not receipt.called
        assert PaymentEvent.objects.get().last_error == 'RuntimeError'

        assert [donate(provider, donation), donate(provider, donation)] == [200, 200]
    donation.refresh_from_db()
    assert donation.status == 'completed' and donation.badge_picks_earned == 1
    assert receipt.call_count == 1
    assert PaymentEvent.objects.get().result == 'handled'


def test_a_donation_that_was_completed_already_is_nothing_to_do(provider, donation):
    Donation.objects.update(status='completed')
    with patch('fundraiser.services.donation_service.logger') as log:
        assert donate(provider, donation) == 200
    assert PaymentEvent.objects.get().result == 'ignored'
    assert not log.error.called


@pytest.mark.parametrize('donation_id', ['999999', 'abc'])
def test_money_for_a_donation_we_do_not_have_is_logged(paypal, donation_id):
    with patch('fundraiser.services.donation_service.logger') as log:
        assert paypal.send('PAYMENT.CAPTURE.COMPLETED', 'evt-d', {'id': 'CAP-1', 'custom_id': donation_id}) == 200
    assert log.error.called


# ── the report ───────────────────────────────────────────────────────────────────────────────────────────

def stored(event_id, hours_ago, done=False, **fields):
    event = PaymentEvent.objects.create(**{
        'provider': 'paypal', 'event_id': event_id, 'event_type': 'BILLING.SUBSCRIPTION.EXPIRED',
        'subscription_id': 'I-A', 'attempts': 2, 'completed_at': timezone.now() if done else None, **fields})
    PaymentEvent.objects.filter(pk=event.pk).update(received_at=timezone.now() - timedelta(hours=hours_ago))
    return event


def reported():
    report = Report()
    _report_open_events(report, timezone.now())
    assert {finding.kind for finding in report.findings} <= {'event_not_handled'}
    return report.findings


def test_the_report_lists_what_was_never_handled():
    user = UserFactory()
    stopped = stored('evt-old', 24 * 4, user=user, last_error='PayPal could not be read (Timeout)')
    retrying = stored('evt-new', 5, subscription_id='I-B')
    stored('evt-done', 24 * 4, done=True, subscription_id='I-C')
    stored('evt-fresh', 0.5, subscription_id='I-D')

    first, second = reported()
    assert first.user_id == user.pk and second.user_id is None
    assert f'event {stopped.pk}, paypal BILLING.SUBSCRIPTION.EXPIRED' in first.detail
    assert first.detail.endswith('attempts 2, not sent again: PayPal could not be read (Timeout)')
    assert f'event {retrying.pk},' in second.detail
    assert second.detail.endswith('may still be sent again: interrupted')
    assert 'evt-' not in first.detail and 'I-A' not in first.detail, 'the report names no provider ids'


@pytest.mark.parametrize('later, still_listed', [
    ({}, False),
    ({'subscription_id': 'I-OTHER'}, True),
    ({'event_type': 'BILLING.SUBSCRIPTION.ACTIVATED'}, True),
    ({'provider': 'stripe'}, True),
    ({'done': False}, True),
    ({'hours_ago': 200}, True),                  # an earlier one says nothing about this one
    ({'result': 'closed'}, True),                # staff dealt with that one, not with this one
])
def test_a_failure_is_dropped_once_a_later_one_like_it_was_handled(later, still_listed):
    failed = stored('evt-failed', 100)
    stored('evt-later', **{'hours_ago': 90, 'done': True, **later})
    assert any(f'event {failed.pk},' in finding.detail for finding in reported()) is still_listed


def test_two_events_about_no_subscription_are_never_the_same_thing():
    stored('evt-a', 100, subscription_id='', event_type='PAYMENT.CAPTURE.COMPLETED')
    stored('evt-b', 90, done=True, subscription_id='', event_type='PAYMENT.CAPTURE.COMPLETED')
    assert len(reported()) == 1


# ── the admin ────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def staff(client):
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    return client


def test_an_event_can_be_looked_up_and_closed_but_never_edited(staff):
    failed, done = stored('evt-failed', 100), stored('evt-done', 100, done=True, result='handled')
    assert staff.get(reverse('admin:users_paymentevent_changelist')).status_code == 200
    detail = staff.get(reverse('admin:users_paymentevent_change', args=[failed.pk])).content.decode()
    assert 'evt-failed' in detail, 'their dashboard needs this id to send it again'
    assert 'name="event_id"' not in detail and 'name="_save"' not in detail
    assert staff.get(reverse('admin:users_paymentevent_add')).status_code == 403
    assert staff.post(reverse('admin:users_paymentevent_delete', args=[failed.pk])).status_code == 403

    staff.post(reverse('admin:users_paymentevent_changelist'),
               {'action': 'close_events', '_selected_action': [failed.pk, done.pk]})
    failed.refresh_from_db()
    done.refresh_from_db()
    assert (failed.result, done.result) == ('closed', 'handled') and failed.completed_at
    assert reported() == []


class _FormValues(HTMLParser):
    """What a browser would send back from this page: each field by name, the hidden ones included."""

    def __init__(self):
        super().__init__()
        self.values, self.select, self.textarea = {}, None, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'select':
            self.select = attrs.get('name')
        elif tag == 'textarea':
            self.textarea = attrs['name']
            self.values[self.textarea] = ['']
        elif tag == 'option' and self.select and 'selected' in attrs:
            self.values.setdefault(self.select, []).append(attrs.get('value', ''))
        elif tag == 'input' and attrs.get('name') and attrs.get('type') not in ('submit', 'button'):
            tick = attrs.get('type') in ('checkbox', 'radio')
            if not tick or 'checked' in attrs:
                self.values.setdefault(attrs['name'], []).append(attrs.get('value', 'on' if tick else ''))

    def handle_data(self, data):
        if self.textarea:
            self.values[self.textarea][0] += data

    def handle_endtag(self, tag):
        if tag == 'select':
            self.select = None
        elif tag == 'textarea':
            self.textarea = None


def opened_page(staff, user):
    page = _FormValues()
    page.feed(staff.get(reverse('admin:users_customuser_change', args=[user.pk])).content.decode())
    return page.values


def save_page(staff, user, page, **changes):
    response = staff.post(reverse('admin:users_customuser_change', args=[user.pk]), page | changes)
    assert response.status_code == 302, response.context['adminform'].form.errors


def test_saving_an_account_page_opened_before_the_membership_ended_does_not_bring_it_back(staff, paypal):
    paypal.start()
    page = opened_page(staff, paypal.user)
    assert page['premium_tier'] == ['backer'], 'or this test proves nothing'
    paypal.end()

    save_page(staff, paypal.user, page, user_timezone='Europe/London')

    assert paypal.membership() == (None, None, False)
    assert paypal.user.paypal_subscription_id is None
    assert paypal.user.user_timezone == 'Europe/London', 'what staff did change is saved'


def test_saving_an_account_page_opened_before_the_membership_started_does_not_end_it(staff, paypal):
    page = opened_page(staff, paypal.user)
    paypal.start()
    save_page(staff, paypal.user, page, user_timezone='Europe/London')
    assert paypal.membership() == ('backer', 'paypal', True)
    assert paypal.user.paypal_subscription_id == 'I-A'


def test_staff_can_still_change_a_tier_and_clearing_it_clears_the_gift_mark(staff):
    user = ProfileFactory().user
    save_page(staff, user, opened_page(staff, user), premium_tier='backer', gifted_tier='backer')
    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert (user.premium_tier, user.gifted_tier, user.profile.user_is_premium) == ('backer', 'backer', True)

    save_page(staff, user, opened_page(staff, user), premium_tier='')
    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert (user.premium_tier or None, user.gifted_tier, user.profile.user_is_premium) == (None, None, False)


def test_a_date_staff_changed_is_still_saved_after_the_page_came_back_with_an_error(staff, paypal):
    paypal.start()
    page = opened_page(staff, paypal.user) | {'paypal_cancel_at': '2027-05-01 12:00:00'}
    again = staff.post(reverse('admin:users_customuser_change', args=[paypal.user.pk]), page | {'email': 'no'})
    assert again.status_code == 200
    form = _FormValues()
    form.feed(again.content.decode())

    save_page(staff, paypal.user, form.values, email='right@example.com')

    paypal.user.refresh_from_db()
    assert paypal.user.paypal_cancel_at and paypal.user.paypal_cancel_at.date().isoformat() == '2027-05-01'


# ── saving a password ────────────────────────────────────────────────────────────────────────────────────

def change_password(how, user):
    """`user` was read before the membership ended, like the account in a request that is still running."""
    from users.adapters import CustomAccountAdapter
    from users.forms import CustomPasswordChangeForm, StaffPasswordChangeForm
    new = 'a-Long-enough-1'
    if how == 'reset':
        CustomAccountAdapter().set_password(user, new)
        return
    form = (CustomPasswordChangeForm(user, {'old_password': 'old', 'new_password1': new, 'new_password2': new})
            if how == 'settings' else
            StaffPasswordChangeForm(user, {'password1': new, 'password2': new, 'usable_password': 'true'}))
    assert form.is_valid(), form.errors
    form.save()


@pytest.mark.parametrize('how', ['settings', 'reset', 'staff'])
def test_saving_a_password_does_not_put_back_a_membership_that_ended(paypal, how):
    paypal.user.set_password('old')
    paypal.user.save()
    paypal.start()
    as_read_before = CustomUser.objects.get(pk=paypal.user.pk)
    paypal.end()

    change_password(how, as_read_before)

    assert paypal.membership() == (None, None, False)
    assert paypal.user.check_password('a-Long-enough-1')


def test_the_admin_uses_the_password_form_that_saves_only_the_password():
    from users.forms import StaffPasswordChangeForm
    assert admin.site._registry[CustomUser].change_password_form is StaffPasswordChangeForm
