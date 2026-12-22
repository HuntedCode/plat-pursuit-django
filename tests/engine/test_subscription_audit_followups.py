"""The two webhook self-heals that close the account-deletion race.

The safety property under test everywhere: NOTHING here may ever touch a paying member. The Stripe self-heal
hinges on a two-lookup proof (no user row stores the customer AND djstripe links it to no subscriber). The second
lookup protects the duplicate-customer case, where a live sub sits under a customer id no user row stores while
Customer.subscriber still points at the payer.

The report that finds what these miss is covered in `test_membership_reconciliation.py`.
"""
from unittest.mock import patch

import pytest
import stripe as stripe_lib
from djstripe.models import Customer, Subscription

from tests.factories import ProfileFactory
from users.services.paypal_service import PayPalService
from users.services.subscription_service import SubscriptionService

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('on_commit_now')]


def _mk_sub(sub_id, customer_id, status, subscriber=None):
    customer = Customer.objects.create(id=customer_id, subscriber=subscriber)
    return Subscription.objects.create(
        id=sub_id, customer=customer, stripe_data={'status': status})


# ── the Stripe self-heal ──────────────────────────────────────────────────────────────────────
# The heal needs POSITIVE evidence: a local Customer row that EXISTS with subscriber NULL --
# checkout writes the row with subscriber set, account deletion SET_NULLs it, so that shape is
# the deletion race's exact fingerprint. And it all sits behind the default-off flag.

def test_an_activation_event_for_a_true_orphan_cancels_at_stripe(settings):
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    Customer.objects.create(id='cus_gone', subscriber=None)  # the deletion fingerprint

    with patch.object(stripe_lib.Subscription, 'cancel') as cancel:
        SubscriptionService.handle_webhook_event(
            'customer.subscription.created',
            {'id': 'sub_race', 'customer': 'cus_gone', 'status': 'active'})

    cancel.assert_called_once_with('sub_race')


def test_the_flag_defaults_off_and_blocks_the_heal(settings):
    settings.PAYMENT_SELF_HEAL_ENABLED = False
    Customer.objects.create(id='cus_gone_b', subscriber=None)

    with patch.object(stripe_lib.Subscription, 'cancel') as cancel:
        SubscriptionService.handle_webhook_event(
            'customer.subscription.created',
            {'id': 'sub_race_b', 'customer': 'cus_gone_b', 'status': 'active'})

    cancel.assert_not_called()


def test_a_customer_the_mirror_does_not_know_is_never_cancelled(settings):
    """Absence of knowledge is not proof of orphanhood: a dashboard-created or unmirrored
    customer fails the positive-evidence check and goes to the weekly sweep instead. This is
    the audit's A1 finding, pinned."""
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    # deliberately NO local Customer row

    with patch.object(stripe_lib.Subscription, 'cancel') as cancel:
        SubscriptionService.handle_webhook_event(
            'customer.subscription.created',
            {'id': 'sub_unknown', 'customer': 'cus_never_seen', 'status': 'active'})

    cancel.assert_not_called()


def test_a_djstripe_subscriber_blocks_the_self_heal(settings):
    """The duplicate-customer guard: the event's customer maps to no user ROW, but djstripe
    still links it to a live payer. Cancelling here would be the wrongful-cancellation bug."""
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    profile = ProfileFactory(is_linked=True)
    Customer.objects.create(id='cus_sibling2', subscriber=profile.user)

    with patch.object(stripe_lib.Subscription, 'cancel') as cancel:
        SubscriptionService.handle_webhook_event(
            'customer.subscription.created',
            {'id': 'sub_dup2', 'customer': 'cus_sibling2', 'status': 'active'})

    cancel.assert_not_called()


def test_a_found_user_never_reaches_the_self_heal(settings):
    """The headline safety property: when the customer id resolves to a living user, the
    normal update path runs and cancel is untouchable."""
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    profile = ProfileFactory(is_linked=True)
    profile.user.stripe_customer_id = 'cus_alive'
    profile.user.save(update_fields=['stripe_customer_id'])

    with patch.object(stripe_lib.Subscription, 'cancel') as cancel, \
         patch.object(SubscriptionService, 'update_user_subscription') as update:
        SubscriptionService.handle_webhook_event(
            'customer.subscription.updated',
            {'id': 'sub_alive', 'customer': 'cus_alive', 'status': 'active'})

    cancel.assert_not_called()
    update.assert_called_once()


@pytest.mark.parametrize('event_type, payload', [
    # Terminal status: nothing live to cancel.
    ('customer.subscription.updated', {'id': 'sub_x', 'customer': 'cus_x', 'status': 'canceled'}),
    # incomplete = a brand-new checkout mid-SCA; self-expires, never healed.
    ('customer.subscription.updated', {'id': 'sub_x', 'customer': 'cus_x', 'status': 'incomplete'}),
    # Deletion events never heal (the sub is already ending).
    ('customer.subscription.deleted', {'id': 'sub_x', 'customer': 'cus_x', 'status': 'active'}),
    # checkout.session.completed has no status payload; its subscription.created follows and heals.
    ('checkout.session.completed', {'id': 'cs_x', 'customer': 'cus_x'}),
    # Invoice events are not the self-heal's business.
    ('invoice.payment_failed', {'customer': 'cus_x'}),
])
def test_the_self_heal_stays_narrow(settings, event_type, payload):
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    Customer.objects.create(id='cus_x', subscriber=None)  # even WITH the fingerprint present

    with patch.object(stripe_lib.Subscription, 'cancel') as cancel:
        SubscriptionService.handle_webhook_event(event_type, payload)

    cancel.assert_not_called()


def test_a_failed_cancel_never_raises_out_of_the_webhook(settings):
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    Customer.objects.create(id='cus_gone2', subscriber=None)

    with patch.object(stripe_lib.Subscription, 'cancel', side_effect=RuntimeError('api down')):
        SubscriptionService.handle_webhook_event(
            'customer.subscription.created',
            {'id': 'sub_race2', 'customer': 'cus_gone2', 'status': 'active'})
    # Reaching here without an exception IS the assertion; the audit sweep backstops it.


# ── the PayPal self-heal ──────────────────────────────────────────────────────────────────────

def _paypal_event(event_type, resource):
    return PayPalService.handle_webhook_event(event_type, resource)


def test_an_activated_event_for_a_deleted_user_cancels_at_paypal(settings):
    settings.PAYMENT_SELF_HEAL_ENABLED = True

    with patch.object(PayPalService, 'cancel_subscription') as cancel, \
         patch.object(PayPalService, 'bust_subscription_snapshot'):
        _paypal_event('BILLING.SUBSCRIPTION.ACTIVATED',
                      {'id': 'I-RACE123', 'custom_id': '999999'})

    cancel.assert_called_once()
    assert cancel.call_args.args[0] == 'I-RACE123'


def test_the_flag_blocks_the_paypal_heal_too(settings):
    settings.PAYMENT_SELF_HEAL_ENABLED = False

    with patch.object(PayPalService, 'cancel_subscription') as cancel, \
         patch.object(PayPalService, 'bust_subscription_snapshot'):
        _paypal_event('BILLING.SUBSCRIPTION.ACTIVATED',
                      {'id': 'I-RACE124', 'custom_id': '999998'})

    cancel.assert_not_called()


def test_an_unparseable_custom_id_never_cancels(settings):
    """A malformed/foreign event is not proof the subscription is ours-but-orphaned."""
    settings.PAYMENT_SELF_HEAL_ENABLED = True

    with patch.object(PayPalService, 'cancel_subscription') as cancel, \
         patch.object(PayPalService, 'bust_subscription_snapshot'):
        _paypal_event('BILLING.SUBSCRIPTION.ACTIVATED',
                      {'id': 'I-WEIRD456', 'custom_id': 'not-a-user-id'})

    cancel.assert_not_called()


def test_an_activated_event_for_a_living_user_activates_and_heals_nothing(settings):
    """The happy path proves itself: the custom_id lookup finds the user, activation runs,
    and cancel is untouchable."""
    settings.PAYMENT_SELF_HEAL_ENABLED = True
    profile = ProfileFactory(is_linked=True)

    with patch.object(PayPalService, 'cancel_subscription') as cancel, \
         patch.object(PayPalService, 'bust_subscription_snapshot'), \
         patch.object(PayPalService, 'get_tier_from_plan_id', return_value='backer'), \
         patch.object(PayPalService, 'get_subscription_details', return_value={'status': 'ACTIVE'}), \
         patch.object(SubscriptionService, 'activate_subscription') as activate:
        _paypal_event('BILLING.SUBSCRIPTION.ACTIVATED',
                      {'id': 'I-ALIVE789', 'custom_id': str(profile.user.id),
                       'plan_id': 'P-LADDER-BACKER'})

    cancel.assert_not_called()
    assert activate.called, 'the living-user path must actually activate, not silently bail'
