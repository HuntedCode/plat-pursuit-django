"""Payment events that arrive at the same moment, on separate PostgreSQL connections with real commits.

The staging: one delivery has made its change and is held just before it is saved. A second one starts, and the
test waits until PostgreSQL itself reports it blocked. Then the first is let go and both run to the end.
"""
import threading
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from core.models import EmailLog
from fundraiser.models import Donation, Fundraiser
from fundraiser.services.donation_service import DonationService
from tests import concurrency
from tests.factories import ProfileFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.models import MembershipEnding, PaymentEvent, SubscriptionPeriod
from users.services import membership_expiry, membership_recovery
from users.services.payment_events import PayPalEvent, process
from users.services.paypal_service import PayPalService
from users.services.subscription_service import SubscriptionService

pytestmark = [pytest.mark.django_db(transaction=True, serialized_rollback=True),
              pytest.mark.usefixtures('ending_rule_settled')]

PLANS = PAYPAL_LADDER_PLANS['live']


@pytest.fixture
def paypal():
    """What PayPal answers, by subscription: (status, the day of this month it began)."""
    now = {}

    def read(sub_id):
        assert not connection.in_atomic_block, 'PayPal was asked while a transaction was open'
        status, day = now[sub_id]
        return {'id': sub_id, 'status': status, 'create_time': f'2026-12-{day:02}T00:00:00Z',
                'plan_id': PLANS['backer']['monthly'], 'billing_info': {'last_payment': {'time': '2026-10-05T00:00:00Z'}}}

    with patch.object(PayPalService, 'get_subscription_details', side_effect=read), \
            patch('users.services.subscription_service.send_subscription_notification'):
        yield now


@pytest.fixture
def hold(monkeypatch):
    """Start a delivery and hold it once its change is made and not yet saved."""
    reached, release = threading.Event(), threading.Event()
    real = PayPalService.handle_webhook_event

    def handle(*args):
        result = real(*args)
        if threading.current_thread().name == 'held':
            reached.set()
            assert release.wait(concurrency.JOIN_SECONDS), 'the test never let it go'
        return result

    monkeypatch.setattr(PayPalService, 'handle_webhook_event', staticmethod(handle))

    def start(event):
        worker = concurrency.start(lambda: process(event), 'held')
        assert reached.wait(concurrency.JOIN_SECONDS), 'it never got as far as its change'
        return worker, release

    return start


def event(user, kind, sub_id, event_id, tier='backer'):
    return PayPalEvent({'event_type': f'BILLING.SUBSCRIPTION.{kind}', 'resource': {
        'id': sub_id, 'custom_id': str(user.pk), 'plan_id': PLANS[tier]['monthly']}}, event_id)


def at_once(hold, first, second):
    held, release = hold(first)
    other = concurrency.start(lambda: process(second), 'other')
    other.wait_until_blocked()
    release.set()
    return held.finish(), other.finish()


def membership(user):
    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert user.profile.user_is_premium is bool(user.premium_tier)
    return user.premium_tier, user.paypal_subscription_id


def test_the_same_event_twice_at_once_is_handled_once(paypal, hold):
    user = ProfileFactory().user
    paypal['I-A'] = ('ACTIVE', 1)

    both = at_once(hold, event(user, 'ACTIVATED', 'I-A', 'evt-1'), event(user, 'ACTIVATED', 'I-A', 'evt-1'))

    assert both == (True, True), 'the second may say it is done, because by then it is'
    assert membership(user) == ('backer', 'I-A')
    assert PaymentEvent.objects.get().result == 'handled'
    assert EmailLog.objects.filter(user=user, email_type='subscription_welcome').count() == 1


def test_the_same_donation_twice_at_once_is_completed_once(monkeypatch):
    """No member is locked for a donation, so only the event itself keeps the second delivery waiting."""
    fundraiser = Fundraiser.objects.create(name='Art', slug='art', description='x', start_date=timezone.now())
    donation = Donation.objects.create(fundraiser=fundraiser, amount=10, provider='paypal', status='pending',
                                       provider_transaction_id='pending_1')
    reached, release = threading.Event(), threading.Event()
    real = DonationService.handle_paypal_capture_completed

    def held(resource):
        result = real(resource)
        if threading.current_thread().name == 'held':
            reached.set()
            assert release.wait(concurrency.JOIN_SECONDS)
        return result

    monkeypatch.setattr(DonationService, 'handle_paypal_capture_completed', staticmethod(held))
    receipts = []
    monkeypatch.setattr(DonationService, '_send_donation_receipt_email', staticmethod(receipts.append))
    monkeypatch.setattr(DonationService, '_send_donation_notification', staticmethod(lambda d: None))
    monkeypatch.setattr(DonationService, '_send_discord_notification', staticmethod(lambda d: None))

    def paid():
        return process(PayPalEvent({'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'id': 'CAP-1', 'custom_id': str(donation.pk)}}, 'evt-d'))

    first = concurrency.start(paid, 'held')
    assert reached.wait(concurrency.JOIN_SECONDS)
    second = concurrency.start(paid, 'other')
    second.wait_until_blocked()
    release.set()

    assert (first.finish(), second.finish()) == (True, True)
    assert len(receipts) == 1


@pytest.mark.parametrize('first', ['the ending', 'the new membership'])
def test_an_ending_and_a_new_membership_at_once_leave_the_new_membership(paypal, hold, first):
    """The old subscription has run out, and they have just taken out a new one."""
    user = ProfileFactory().user
    paypal['I-OLD'] = ('ACTIVE', 1)
    assert process(event(user, 'ACTIVATED', 'I-OLD', 'evt-old'))
    paypal['I-OLD'], paypal['I-NEW'] = ('EXPIRED', 1), ('ACTIVE', 10)
    pair = [event(user, 'EXPIRED', 'I-OLD', 'evt-end'), event(user, 'ACTIVATED', 'I-NEW', 'evt-new', 'patron')]
    if first == 'the new membership':
        pair.reverse()

    assert at_once(hold, *pair) == (True, True)

    assert membership(user) == ('patron', 'I-NEW')
    assert SubscriptionPeriod.objects.filter(user=user, ended_at=None).count() == 1
    assert not PaymentEvent.objects.filter(completed_at=None).exists()


def test_two_endings_at_once_are_one_ending_with_one_email(paypal, hold):
    user = ProfileFactory().user
    paypal['I-A'] = ('ACTIVE', 1)
    assert process(event(user, 'ACTIVATED', 'I-A', 'evt-1'))
    paypal['I-A'] = ('SUSPENDED', 1)

    assert at_once(hold, event(user, 'SUSPENDED', 'I-A', 'evt-2'), event(user, 'EXPIRED', 'I-A', 'evt-3')) == (True, True)

    assert membership(user) == (None, None)
    assert MembershipEnding.objects.get().farewell == 'sent'
    assert EmailLog.objects.filter(user=user, email_type='subscription_cancelled').count() == 1
    assert SubscriptionPeriod.objects.get(user=user).ended_at


@pytest.mark.parametrize('first', ['the ending', 'the payment'])
def test_an_ending_and_a_payment_at_once_leave_the_payer_with_access(paypal, hold, first):
    """The failure comes in while they are paying. Whichever is handled first, what PayPal says in the end counts."""
    user = ProfileFactory().user
    paypal['I-A'] = ('ACTIVE', 1)
    assert process(event(user, 'ACTIVATED', 'I-A', 'evt-1'))
    ending = event(user, 'SUSPENDED', 'I-A', 'evt-end')
    payment = PayPalEvent({'event_type': 'PAYMENT.SALE.COMPLETED', 'resource': {'billing_agreement_id': 'I-A'}}, 'evt-pay')

    if first == 'the ending':
        paypal['I-A'] = ('SUSPENDED', 1)
        held, release = hold(ending)
        paypal['I-A'] = ('ACTIVE', 1)
        other = concurrency.start(lambda: process(payment), 'other')
    else:
        held, release = hold(payment)
        other = concurrency.start(lambda: process(ending), 'other')
    other.wait_until_blocked()
    release.set()

    assert (held.finish(), other.finish()) == (True, True)
    assert membership(user) == ('backer', 'I-A')
    assert SubscriptionPeriod.objects.filter(user=user, ended_at=None).count() == 1


def test_an_older_subscription_does_not_replace_one_that_starts_at_the_same_moment(paypal, hold):
    """PayPal was asked about the older one while they had no membership yet, and by that it may give access."""
    user = ProfileFactory().user
    paypal['I-OLD'], paypal['I-NEW'] = ('ACTIVE', 1), ('ACTIVE', 10)

    assert at_once(hold, event(user, 'ACTIVATED', 'I-NEW', 'evt-new', 'patron'),
                   event(user, 'ACTIVATED', 'I-OLD', 'evt-old')) == (True, True)

    assert membership(user) == ('patron', 'I-NEW')
    assert PaymentEvent.objects.get(event_id='evt-old').unlinked_subscription_id == 'I-OLD'


def test_a_change_by_staff_waits_for_an_event_and_does_not_work_from_the_old_state(paypal, hold, monkeypatch):
    """From the old state they had no tier, so nobody would take the Discord role away again."""
    taken_away = []
    monkeypatch.setattr('users.services.subscription_service.notify_bot_role_earned', lambda profile, role: None)
    monkeypatch.setattr('trophies.services.discord_roles.notify_bot_role_removed',
                        lambda profile, role: taken_away.append(role))
    monkeypatch.setattr(SubscriptionService, '_discord_role_for_tier', staticmethod(lambda tier: tier))
    user = ProfileFactory(is_discord_verified=True, discord_id=1).user
    paypal['I-A'] = ('ACTIVE', 1)
    as_read_before = type(user).objects.get(pk=user.pk)
    held, release = hold(event(user, 'ACTIVATED', 'I-A', 'evt-1'))

    staff = concurrency.start(
        lambda: SubscriptionService.deactivate_subscription(as_read_before, 'paypal', 'admin_manual'), 'staff')
    staff.wait_until_blocked()
    release.set()
    assert held.finish() is True
    staff.finish()

    assert membership(user) == (None, None)
    assert not SubscriptionPeriod.objects.filter(user=user, ended_at=None).exists()
    assert taken_away == ['backer']


def test_a_worker_killed_after_saving_but_before_answering_has_lost_nothing(paypal):
    """PayPal never hears back and sends it again. The membership stands, and nobody is written to twice."""
    user = ProfileFactory().user
    paypal['I-A'] = ('ACTIVE', 1)
    activated = event(user, 'ACTIVATED', 'I-A', 'evt-1')
    with patch.object(SubscriptionService, '_send_subscription_welcome_email', side_effect=SystemExit) as welcome, \
            pytest.raises(SystemExit):
        process(activated)
    assert welcome.call_count == 1
    assert membership(user) == ('backer', 'I-A')
    assert PaymentEvent.objects.get().result == 'handled'

    with patch.object(SubscriptionService, '_send_subscription_welcome_email') as again:
        assert process(activated) is True
    assert not again.called
    assert PaymentEvent.objects.get().attempts == 1


def test_an_email_that_fails_after_saving_does_not_fail_the_event(paypal):
    user = ProfileFactory().user
    paypal['I-A'] = ('ACTIVE', 1)
    with patch.object(SubscriptionService, '_send_subscription_welcome_email', side_effect=RuntimeError):
        assert process(event(user, 'ACTIVATED', 'I-A', 'evt-1')) is True
    assert membership(user) == ('backer', 'I-A')


def test_one_message_that_fails_does_not_stop_the_next(paypal):
    user = ProfileFactory().user
    paypal['I-A'] = ('ACTIVE', 1)
    with patch('users.services.subscription_service.send_subscription_notification', side_effect=RuntimeError):
        assert process(event(user, 'ACTIVATED', 'I-A', 'evt-1')) is True
    assert EmailLog.objects.filter(user=user, email_type='subscription_welcome').exists()


# ── the nightly check ────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def expired(paypal, hold_ending):
    """A member whose PayPal subscription was cancelled without our hearing of it, and has run out."""
    user = ProfileFactory().user
    paypal['I-OLD'] = ('ACTIVE', 1)
    assert process(event(user, 'ACTIVATED', 'I-OLD', 'evt-old'))
    paypal['I-OLD'] = ('CANCELLED', 1)
    return user


@pytest.fixture
def hold_ending(monkeypatch):
    """Start an ending by the nightly check, and hold it once its change is made and not yet saved."""
    reached, release = threading.Event(), threading.Event()
    real = SubscriptionService.deactivate_subscription

    def deactivate(*args, **kwargs):
        real(*args, **kwargs)
        if threading.current_thread().name == 'held night':
            reached.set()
            assert release.wait(concurrency.JOIN_SECONDS), 'the test never let it go'

    monkeypatch.setattr(SubscriptionService, 'deactivate_subscription', staticmethod(deactivate))

    def start(user):
        worker = concurrency.start(lambda: membership_expiry.end(user.pk, 'nightly check'), 'held night')
        assert reached.wait(concurrency.JOIN_SECONDS), 'it never got as far as its change'
        return worker, release

    return start


def test_two_nights_at_once_end_a_membership_once(expired, hold_ending):
    """Render starts a second run, or staff run the command by hand while the night is at it."""
    held, release = hold_ending(expired)
    other = concurrency.start(lambda: membership_expiry.end(expired.pk, 'staff command'), 'other')
    other.wait_until_blocked()
    release.set()

    assert held.finish().result == 'ended'
    second = other.finish()
    assert (second.result, second.detail) == ('held', 'the membership is already over')
    assert membership(expired) == (None, None) and MembershipEnding.objects.get().event_type == 'nightly check'
    assert EmailLog.objects.filter(user=expired, email_type='subscription_cancelled').count() == 1


def test_a_new_membership_waits_for_the_night_and_then_stands(paypal, expired, hold_ending):
    paypal['I-NEW'] = ('ACTIVE', 10)
    held, release = hold_ending(expired)
    other = concurrency.start(lambda: process(event(expired, 'ACTIVATED', 'I-NEW', 'evt-new', 'patron')), 'other')
    other.wait_until_blocked()
    release.set()

    assert (held.finish().result, other.finish()) == ('ended', True)
    assert membership(expired) == ('patron', 'I-NEW')
    assert SubscriptionPeriod.objects.filter(user=expired, ended_at=None).count() == 1


def test_the_night_ends_nobody_whose_new_membership_is_just_starting(paypal, expired, hold):
    """It does not even wait: the event is already written down, and is not finished."""
    paypal['I-NEW'] = ('ACTIVE', 10)
    held, release = hold(event(expired, 'ACTIVATED', 'I-NEW', 'evt-new', 'patron'))
    outcome = membership_expiry.end(expired.pk, 'nightly check')
    release.set()

    assert outcome.result == 'held' and outcome.detail.endswith('is still open') and held.finish() is True
    assert membership(expired) == ('patron', 'I-NEW') and not MembershipEnding.objects.exists()


def test_giving_back_during_an_event_is_refused_and_works_after_it(paypal, expired, hold):
    """The old subscription sends another event at that moment."""
    assert membership_expiry.end(expired.pk, 'nightly check').result == 'ended'
    until = timezone.now() + timedelta(days=30)
    held, release = hold(event(expired, 'CANCELLED', 'I-OLD', 'evt-late'))
    staff = concurrency.start(
        lambda: membership_recovery.give_back(type(expired).objects.get(pk=expired.pk), until, 'Jo: tested'), 'staff')
    staff.wait_until_blocked()
    release.set()
    assert held.finish() is True
    with pytest.raises(membership_recovery.NotPossible, match='changed at the same moment'):
        staff.finish()
    assert membership(expired) == (None, None), 'they look again and do it once more'
    membership_recovery.give_back(type(expired).objects.get(pk=expired.pk), until, 'Jo: tested')
    assert membership(expired) == ('backer', 'I-OLD') and SubscriptionService.given_until(expired) == until
