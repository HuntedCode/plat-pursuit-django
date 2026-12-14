"""Premium we gave somebody survives anything a payment provider does.

A gift has no `subscription_provider`. `gifted_tier` marks it, but an unmarked one has to be just as safe: marking
is a job somebody does by hand, after the fact.
"""
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Subscription

from core.models import EmailLog
from notifications.models import Notification
from tests.factories import ProfileFactory, UserFactory
from users.models import CustomUser, SubscriptionPeriod
from users.services.paypal_service import PayPalService
from users.services.access_rule import END, Verdict
from users.services.stripe_evidence import StripeStanding
from users.services.subscription_service import Ending, SubscriptionService

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('on_commit_now', 'ending_rule_settled')]

OVER = timezone.now() - timedelta(days=1)
ENDING = Ending('sub_old', OVER, 'stopped')
ENDINGS = ['customer.subscription.deleted', 'customer.subscription.updated', 'checkout.session.completed',
           'invoice.paid']


def gift(marked, tier='backer', **fields):
    profile = ProfileFactory()
    user = profile.user
    user.premium_tier = tier
    user.gifted_tier = tier if marked else None
    for name, value in fields.items():
        setattr(user, name, value)
    user.save()
    profile.update_profile_premium(True)
    return user


def still_has(user, tier='backer'):
    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert (user.premium_tier, user.subscription_provider) == (tier, None)
    assert user.profile.user_is_premium is True and user.profile.sync_tier == 'preferred'
    assert not EmailLog.objects.filter(user=user).exists(), 'they were told their membership ended'
    assert not Notification.objects.filter(recipient=user).exists()


# ── a gift that a provider has some old link to ──────────────────────────────────────────────────────────

@pytest.mark.parametrize('marked', [True, False])
@pytest.mark.parametrize('event', ENDINGS)
@pytest.mark.parametrize('status', ['canceled', 'unpaid', 'past_due', 'paused', None])
def test_no_stripe_event_can_end_a_gift(marked, event, status):
    """Somebody who once paid through Stripe keeps their customer id forever, so late events still find them."""
    user = gift(marked, stripe_customer_id='cus_old')
    if status:
        Subscription.objects.create(id='sub_old', customer=Customer.objects.create(id='cus_old'),
                                    stripe_data={'status': status})

    SubscriptionService.handle_webhook_event(
        event, {'customer': 'cus_old', 'id': 'sub_old'},
        StripeStanding(Verdict(END, 'paid_time_over', OVER), {'id': 'sub_old', 'status': 'canceled'}))

    still_has(user)


@pytest.mark.parametrize('marked', [True, False])
@pytest.mark.parametrize('event', ['CANCELLED', 'SUSPENDED', 'EXPIRED'])
def test_no_paypal_event_can_end_a_gift(marked, event):
    user = gift(marked, paypal_subscription_id='I-OLD')
    PayPalService.handle_webhook_event(f'BILLING.SUBSCRIPTION.{event}', {'id': 'I-OLD'})
    still_has(user)


@pytest.mark.parametrize('marked', [True, False])
@pytest.mark.parametrize('provider', ['stripe', 'paypal'])
def test_the_ending_itself_refuses_a_gift_whoever_calls_it(marked, provider):
    """The guard sits where every ending passes, not only in today's callers."""
    user = gift(marked)
    SubscriptionService.deactivate_subscription(user, provider, 'some_new_job', ending=ENDING)
    still_has(user)


# ── a gift whose owner also pays ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('marked', [True, False])
@pytest.mark.parametrize('provider,event', [('stripe', 'customer.subscription.deleted'),
                                            ('paypal', 'BILLING.SUBSCRIPTION.EXPIRED')])
def test_paying_and_then_stopping_returns_to_the_gift(marked, provider, event):
    """An unmarked gift is remembered at the moment the paid tier would have overwritten it."""
    user = gift(marked)
    SubscriptionService.activate_subscription(user, 'patron', provider)
    user.refresh_from_db()
    assert (user.premium_tier, user.subscription_provider, user.gifted_tier) == ('patron', provider, 'backer')

    SubscriptionService.deactivate_subscription(user, provider, event, ending=ENDING)

    still_has(user)


def test_a_gift_earns_no_tenure_before_or_after_the_paid_time():
    user = gift(marked=True)
    assert not SubscriptionPeriod.objects.filter(user=user).exists()
    SubscriptionService.activate_subscription(user, 'patron', 'stripe')
    SubscriptionPeriod.objects.filter(user=user).update(started_at=timezone.now() - timedelta(days=90))

    SubscriptionService.deactivate_subscription(user, 'stripe', 'customer.subscription.deleted', ending=ENDING)

    period = SubscriptionPeriod.objects.get(user=user)
    assert period.ended_at is not None, 'the gift would have gone on earning tenure'
    assert period.ended_at == OVER
    assert SubscriptionService.premium_tenure(user)['total_days'] in (88, 89)


def test_the_tenure_backfill_opens_no_period_for_a_gift():
    gift(marked=True)
    gift(marked=False)
    call_command('backfill_subscription_periods', '--start', '2026-01-20', stdout=StringIO())
    assert not SubscriptionPeriod.objects.exists()


# ── members who were never given anything ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('provider,event', [('stripe', 'customer.subscription.deleted'),
                                            ('paypal', 'BILLING.SUBSCRIPTION.EXPIRED')])
def test_an_ordinary_membership_still_ends_and_is_never_taken_for_a_gift(provider, event):
    profile = ProfileFactory()
    user = profile.user
    SubscriptionService.activate_subscription(user, 'patron', provider)
    SubscriptionService.activate_subscription(user, 'sponsor', provider)          # a plan change
    SubscriptionService.deactivate_subscription(user, provider, event, ending=ENDING)

    user.refresh_from_db()
    profile.refresh_from_db()
    assert (user.premium_tier, user.gifted_tier, profile.user_is_premium) == (None, None, False)
    assert EmailLog.objects.filter(user=user, email_type='subscription_cancelled').count() == 1


# ── Discord roles ────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('paid,given,added,removed', [
    ('patron', 'backer', [], []),                # both grant the same role, so it is left alone
    ('supporter', 'backer', [111], [222]),
    ('supporter', None, [], [222]),
    ('patron', None, [], [111]),
])
def test_the_roles_follow_the_tier_they_end_up_on(settings, django_capture_on_commit_callbacks,
                                                  paid, given, added, removed):
    settings.DISCORD_PREMIUM_ROLE, settings.DISCORD_PREMIUM_PLUS_ROLE = 111, 222
    profile = ProfileFactory(is_discord_verified=True, discord_id=42)
    user = profile.user
    user.premium_tier, user.subscription_provider, user.gifted_tier = paid, 'stripe', given
    user.save()

    with patch('users.services.subscription_service.notify_bot_role_earned') as earned, \
            patch('trophies.services.discord_roles.notify_bot_role_removed') as lost, \
            django_capture_on_commit_callbacks(execute=True):
        SubscriptionService.deactivate_subscription(user, 'stripe', ending=ENDING)

    assert [c.args[1] for c in earned.call_args_list] == added
    assert [c.args[1] for c in lost.call_args_list] == removed


# ── staff can still end one, on purpose ──────────────────────────────────────────────────────────────────

def test_a_mark_left_behind_gives_no_premium_back():
    """Staff cleared the tier and forgot the mark. A late ending of an old subscription must not undo that."""
    user = gift(marked=True, stripe_customer_id='cus_a')
    user.premium_tier = None
    user.save()
    user.profile.update_profile_premium(False)

    SubscriptionService.deactivate_subscription(user, 'stripe', 'customer.subscription.deleted', ending=ENDING)

    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert user.premium_tier is None and user.profile.user_is_premium is False


def save_in_admin(user, **changes):
    """Through the real admin form class, so `changed_data` is Django's own. The `initial-` values are the hidden
    ones the page carries: what each field held when it was opened."""
    changes |= {f'initial-{name}': getattr(user, name) or '' for name in changes}
    model_admin = admin.site._registry[CustomUser]
    request = RequestFactory().post('/')
    request.user = UserFactory(is_staff=True, is_superuser=True)
    form_class = model_admin.get_form(request, user, fields=[n for n in changes if not n.startswith('initial-')])
    form = form_class(changes, instance=user)
    assert form.is_valid(), form.errors
    model_admin.save_model(request, form.save(commit=False), form, True)


def test_premium_given_in_the_admin_reaches_the_pages_and_so_does_taking_it_away():
    user = ProfileFactory().user
    save_in_admin(user, premium_tier='backer', gifted_tier='backer')
    still_has(user)
    assert not SubscriptionPeriod.objects.filter(user=user).exists()

    save_in_admin(user, premium_tier='', gifted_tier='')
    user.profile.refresh_from_db()
    assert user.profile.user_is_premium is False and user.profile.sync_tier == 'basic'


def test_marking_an_existing_gift_in_the_admin_changes_nothing_else():
    user = gift(marked=False)
    with patch.object(SubscriptionService, 'reconcile_premium') as reconcile:
        save_in_admin(user, premium_tier='backer', gifted_tier='backer')
    assert not reconcile.called
    still_has(user)


def force_deactivate(client, user):
    client.force_login(UserFactory(is_staff=True))
    return client.post(reverse('api:subscription-admin-action'),
                       {'user_id': user.pk, 'action': 'force_deactivate'}, content_type='application/json')


def test_staff_must_clear_the_mark_before_ending_a_marked_gift(client):
    user = gift(marked=True)
    response = force_deactivate(client, user)
    assert response.status_code == 400 and 'gift' in response.json()['error']
    still_has(user)


def test_staff_can_end_premium_nobody_marked(client):
    user = gift(marked=False)
    assert force_deactivate(client, user).status_code == 200
    user.refresh_from_db()
    assert user.premium_tier is None


def test_staff_ending_a_paid_membership_are_told_the_gift_remains(client):
    user = gift(marked=True, subscription_provider='stripe')
    response = force_deactivate(client, user)
    assert response.status_code == 200 and 'given' in response.json()['message']
    user.refresh_from_db()
    assert (user.premium_tier, user.subscription_provider) == ('backer', None)
