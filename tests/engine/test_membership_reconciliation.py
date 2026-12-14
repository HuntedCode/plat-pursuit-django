"""The membership report (`audit_subscription_status`): who has premium against who is paying.

Both providers are faked at the edge we call them through, with payloads in the shape they send. What is under
test is mostly what the report must NOT do: write anything, reveal anyone, or make an incomplete answer look
like a clean one.
"""
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
import stripe
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from djstripe.models import Customer, Subscription

from core.models import EmailLog
from notifications.models import Notification
from tests.factories import ProfileFactory, UserFactory
from users.constants import PAYPAL_LADDER_PLANS
from users.models import CustomUser, MembershipEnding, PaymentEvent, SubscriptionPeriod
from users.services import membership_reconciliation as reconciliation
from users.services.paypal_service import PayPalService

pytestmark = pytest.mark.django_db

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
                      side_effect=lambda **p: fake.list_stripe(fake.subscriptions, **p)), \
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


def report():
    result = reconciliation.reconcile()
    # Whatever else a test is about, nobody with premium may silently drop out of the report.
    decided = sum(result.counts[k] for k in ('paying', 'payment_retrying', 'retrying_for_long', 'paid_time_left',
                                             'gifts', 'not_checked'))
    undecided = sum(f.kind in ('no_longer_paid', 'unknown', 'unclassified') for f in result.findings
                    if CustomUser.objects.filter(pk=f.user_id, premium_tier__gt='').exists())
    assert decided + undecided == result.counts['premium']
    return result


def kinds(result, user=None):
    return sorted(f.kind for f in result.findings if user is None or f.user_id == user.pk)


# ── premium, and is it paid for? ─────────────────────────────────────────────────────────────────────────

def test_members_who_are_paying_need_no_attention(providers):
    member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')
    member('paypal', paypal_subscription_id='I-A')
    providers.paypal_sub('I-A')

    result = report()

    assert result.complete and result.findings == []
    assert result.counts['paying'] == result.counts['premium'] == 2
    assert providers.invoice_requests == [], 'a paying member costs no extra request'


def test_a_payment_event_that_was_never_handled_is_in_the_report(providers):
    event = PaymentEvent.objects.create(provider='paypal', event_id='evt-1', event_type='BILLING.SUBSCRIPTION.EXPIRED')
    PaymentEvent.objects.update(received_at=timezone.now() - timedelta(days=4))
    (finding,) = report().findings
    assert finding.kind == 'event_not_handled' and f'event {event.pk},' in finding.detail


def test_a_farewell_that_did_not_go_out_is_in_the_report(providers):
    """Until it is sent, or the member has premium again. A minute after the ending it is not late yet."""
    gone, just_now = UserFactory(), UserFactory()
    back = member('paypal', paypal_subscription_id='I-BACK')
    providers.paypal_sub('I-BACK')
    late, *_ = [MembershipEnding.objects.create(user=user, provider='paypal', subscription_id=f'I-{user.pk}',
                                                farewell=MembershipEnding.DUE) for user in (gone, back, just_now)]
    MembershipEnding.objects.exclude(user=just_now).update(ended_at=timezone.now() - timedelta(hours=2))

    (finding,) = report().findings
    assert (finding.kind, finding.user_id) == ('ending_not_told', gone.pk) and f'ending {late.pk},' in finding.detail

    MembershipEnding.objects.filter(pk=late.pk).update(farewell=MembershipEnding.SENT)
    assert report().findings == []

def test_a_failed_renewal_is_reported_by_the_date_that_was_paid_for(providers):
    user = member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', period_end=16, paid_until=-14)

    result = report()

    assert kinds(result) == ['no_longer_paid']
    assert result.findings[0].user_id == user.pk
    assert f'{timezone.now() - timedelta(days=14):%Y-%m-%d}' in result.findings[0].detail


def test_a_member_who_cancelled_is_fine_until_the_paid_time_runs_out(providers):
    member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=9)

    result = report()

    assert result.findings == [] and result.counts['paid_time_left'] == 1


def test_our_own_copy_is_never_taken_as_evidence(providers):
    """The copy says active. Stripe says it ended. The copy being wrong is worth a line of its own, because
    the webhook handlers read it."""
    user = member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'active')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=-3)

    assert kinds(report(), user) == ['copy_is_behind', 'no_longer_paid']


def test_premium_with_nothing_behind_it_is_unknown_not_over(providers):
    """A missing link is a gap in our records, not proof that somebody stopped paying."""
    no_customer = member('stripe')
    nothing_there = member('stripe', stripe_customer_id='cus_empty')
    no_paypal_id = member('paypal')
    gone_from_paypal = member('paypal', paypal_subscription_id='I-GONE')

    result = report()

    assert result.complete, 'a 404 is an answer, not a failure'
    for user in (no_customer, nothing_there, no_paypal_id, gone_from_paypal):
        assert kinds(result, user) == ['unknown']


def test_a_checkout_that_never_completed_is_not_evidence(providers):
    user = member('stripe', stripe_customer_id='cus_a')
    providers.stripe('sub_a', 'cus_a', 'incomplete_expired')

    assert kinds(report(), user) == ['unknown']


def test_paid_time_left_on_one_subscription_outweighs_another_that_ran_out(providers):
    user = member('paypal', paypal_subscription_id='I-A', stripe_customer_id='cus_a')
    providers.paypal_sub('I-A', paid=-60, failed_payments_count=1)
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=9)

    result = report()

    assert kinds(result, user) == [] and result.counts['paid_time_left'] == 1


def test_a_retry_that_has_gone_on_for_long_is_pointed_out(providers):
    user = member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'past_due')
    providers.stripe('sub_a', 'cus_a', 'past_due', period_end=20, paid_until=-40)

    assert kinds(report(), user) == ['retrying_for_long'], 'the billing period alone looks only ten days old'


# ── paid for, and does it give premium? ──────────────────────────────────────────────────────────────────

def test_somebody_paying_without_premium_is_reported(providers):
    on_stripe = member(tier=None, stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')
    on_paypal = member(tier=None, paypal_subscription_id='I-A')
    providers.paypal_sub('I-A')

    result = report()

    assert kinds(result, on_stripe) == kinds(result, on_paypal) == ['paid_without_premium']
    assert result.counts['premium'] == 0


def test_somebody_who_cancelled_and_lost_paid_time_is_reported(providers):
    user = member(tier=None, stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', period_end=9, paid_until=9)

    assert kinds(report(), user) == ['paid_without_premium']


def test_former_members_are_no_news_and_cost_nothing(providers):
    member(tier=None, stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', period_end=-9, paid_until=-9)
    member(tier=None, paypal_subscription_id='I-A')
    providers.paypal_sub('I-A', 'CANCELLED', paid=-90)

    result = report()

    assert result.findings == [] and providers.invoice_requests == []


@pytest.mark.parametrize('status,paid,expected', [
    ('ACTIVE', -10, ['unknown']), ('SUSPENDED', -10, ['unknown']), ('CANCELLED', -300, ['unknown']),
    ('CANCELLED', -400, []),
])
def test_a_payment_we_cannot_date_is_reported_even_without_premium(providers, status, paid, expected):
    """An unknown plan could be yearly, so a payment stops mattering only when no plan could still cover it."""
    user = member(tier=None, paypal_subscription_id='I-A')
    providers.paypal_sub('I-A', status, paid=paid)
    providers.paypal['I-A']['plan_id'] = 'P-UNHEARD-OF'

    assert kinds(report(), user) == expected


def test_an_invoice_that_was_cut_short_is_reported_even_without_premium(providers):
    user = member(tier=None, stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', period_end=9, paid_until=9)
    providers.invoices['sub_a'][0]['lines']['has_more'] = True

    assert kinds(report(), user) == ['unknown']


def test_a_missing_date_is_never_read_as_over(providers):
    on_stripe = member(tier=None, stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=9, items={'object': 'list', 'data': [{'id': 'si_1'}]})
    on_paypal = member(tier=None, paypal_subscription_id='I-A')
    providers.paypal_sub('I-A', 'CANCELLED')
    providers.paypal['I-A']['billing_info'] = {'last_payment': {'time': 'unreadable'}}

    result = report()

    assert kinds(result, on_stripe) == ['paid_without_premium'] and kinds(result, on_paypal) == ['unknown']


def test_a_live_subscription_with_no_member_is_reported(providers):
    providers.stripe('sub_a', 'cus_nobody')
    providers.stripe('sub_b', 'cus_nobody', 'canceled')
    providers.paypal_sub('I-A', custom_id='999999')
    providers.paypal_sub('I-B', custom_id='not a number')

    result = report()

    assert kinds(result) == ['no_member'] * 3
    assert all(f.user_id is None for f in result.findings)


def test_a_paypal_subscription_we_forgot_is_found_through_paypals_list(providers):
    """Suspension clears our link, so a later payment finds nobody. PayPal still knows whose it is."""
    user = member(tier=None)
    providers.paypal_sub('I-A', custom_id=str(user.pk))
    premium = member('paypal')
    providers.paypal_sub('I-B', custom_id=str(premium.pk))

    result = report()

    assert kinds(result, user) == ['not_linked', 'paid_without_premium']
    assert kinds(result, premium) == ['not_linked'] and result.counts['paying'] == 1


# ── links that point the wrong way ───────────────────────────────────────────────────────────────────────

def test_a_member_paying_under_another_customer_of_theirs_is_paying(providers):
    """Stripe makes duplicate customers freely. This member pays, under one we did not record."""
    user = member('stripe', stripe_customer_id='cus_old')
    copy_of('sub_old', 'cus_old', 'canceled')
    providers.stripe('sub_old', 'cus_old', 'canceled', paid_until=-40)
    copy_of('sub_new', 'cus_new', subscriber=user)
    providers.stripe('sub_new', 'cus_new')

    result = report()

    assert kinds(result, user) == ['wrong_customer'] and result.counts['paying'] == 1


def test_a_test_mode_customer_link_is_ignored(providers):
    user = member(tier=None)
    Customer.objects.create(id='cus_test', subscriber=user, livemode=False)
    providers.stripe('sub_a', 'cus_test')

    assert kinds(report()) == ['no_member']


def test_paying_twice_and_through_the_wrong_provider_are_reported(providers):
    user = member('paypal', paypal_subscription_id='I-A', stripe_customer_id='cus_a')
    providers.paypal_sub('I-A', 'CANCELLED', paid=-5)
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')
    copy_of('sub_b', 'cus_a')
    providers.stripe('sub_b', 'cus_a')

    assert kinds(report(), user) == ['several_live', 'wrong_provider']


def test_a_record_shared_by_two_members_decides_nothing(providers):
    stripe_pair = [member('stripe', stripe_customer_id='cus_a') for _ in range(2)]
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')
    paypal_pair = [member('paypal', paypal_subscription_id='I-A') for _ in range(2)]
    providers.paypal_sub('I-A')

    result = report()

    for user in stripe_pair + paypal_pair:
        assert kinds(result, user) == ['shared_link', 'unknown']


def test_a_shared_stripe_record_is_not_forgotten_because_the_paypal_one_is_their_own(providers):
    user, _other = [member('stripe', stripe_customer_id='cus_a') for _ in range(2)]
    CustomUser.objects.filter(pk=user.pk).update(paypal_subscription_id='I-A')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=-14)
    providers.paypal_sub('I-A', 'CANCELLED', paid=-90)

    assert kinds(report(), user) == ['shared_link', 'unknown']


def test_the_flag_the_pages_read_is_checked_against_the_account(providers):
    hidden, leftover = member('stripe', stripe_customer_id='cus_a'), member(tier=None)
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')
    type(hidden.profile).objects.filter(pk=hidden.profile.pk).update(user_is_premium=False)
    type(leftover.profile).objects.filter(pk=leftover.profile.pk).update(user_is_premium=True)

    result = report()

    assert kinds(result, hidden) == kinds(result, leftover) == ['flag_differs']


# ── gifts ────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_marked_gift_is_counted_and_never_questioned(providers):
    member(gifted_tier='backer')
    member(gifted_tier='backer', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=-200)

    result = report()

    assert result.findings == [] and result.counts['gifts'] == 2


def test_a_gifted_member_whose_higher_paid_tier_ran_out_is_reported(providers):
    user = member('stripe', tier='patron', gifted_tier='backer', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=-14)

    result = report()

    assert kinds(result, user) == ['no_longer_paid'] and result.counts['gifts'] == 0


def test_a_gifted_member_who_also_pays_without_our_knowing_is_reported(providers):
    user = member(gifted_tier='backer', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')

    assert kinds(report(), user) == ['wrong_provider']


def test_an_unmarked_gift_is_unclassified_even_with_an_old_ended_subscription(providers):
    plain = member()
    once_paid = member(stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled', paid_until=-200)

    result = report()

    assert kinds(result, plain) == kinds(result, once_paid) == ['unclassified']


def test_a_gift_that_lost_its_premium_is_reported(providers):
    user = member(tier=None, gifted_tier='backer')
    assert 'gift_without_premium' in kinds(report(), user)


# ── an incomplete answer is never a clean one ────────────────────────────────────────────────────────────

def run(*args):
    out = StringIO()
    error = None
    try:
        call_command('audit_subscription_status', *args, stdout=out)
    except CommandError as raised:
        error = str(raised)
    return out.getvalue(), error


def stripe_and_paypal_members(providers):
    member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a')
    providers.stripe('sub_a', 'cus_a')
    member('paypal', paypal_subscription_id='I-A')
    providers.paypal_sub('I-A')


def test_stripe_being_away_is_incomplete_and_accuses_nobody(providers, mailoutbox):
    stripe_and_paypal_members(providers)
    providers.subscriptions = stripe.APIConnectionError('sk_live_test could not connect')

    result = report()
    out, error = run()

    assert result.findings == [] and result.counts['not_checked'] == 1 and result.counts['paying'] == 1
    assert 'INCOMPLETE' in error and 'INCOMPLETE' in out and 'INCOMPLETE' in mailoutbox[0].subject
    assert 'sk_live' not in out


def test_paypal_being_away_is_incomplete_and_accuses_nobody(providers):
    stripe_and_paypal_members(providers)
    providers.paypal['I-A'] = requests.ConnectionError('payer@example.com')
    providers.listed = requests.ConnectionError('payer@example.com')

    result = report()

    assert len(result.problems) == 2 and result.findings == [] and result.counts['not_checked'] == 1


def test_unreadable_invoices_are_incomplete_and_accuse_nobody(providers):
    member('stripe', stripe_customer_id='cus_a')
    copy_of('sub_a', 'cus_a', 'canceled')
    providers.stripe('sub_a', 'cus_a', 'canceled')
    providers.invoices['sub_a'] = stripe.APIError('boom')

    result = report()

    assert not result.complete and result.findings == [] and result.counts['not_checked'] == 1


AWAY = requests.ConnectionError('payer@example.com')


def paypal_list_is_away(providers):
    providers.listed = AWAY


def paypal_list_is_partial(providers):
    providers.listed = [{'id': 'I-OTHER', 'status': 'ACTIVE'}]


def the_unlinked_one_times_out(providers):
    providers.paypal_sub('I-NEW', custom_id='1')
    providers.listed = [{'id': pk, 'status': 'ACTIVE'} for pk in ('I-OTHER', 'I-NEW')]
    providers.paypal['I-NEW'] = AWAY


def stripe_is_away(providers):
    providers.subscriptions = stripe.APIConnectionError('no')


@pytest.mark.parametrize('trouble', [paypal_list_is_away, paypal_list_is_partial, the_unlinked_one_times_out,
                                     stripe_is_away])
def test_with_any_part_missing_nobody_is_called_unpaid(providers, trouble):
    """What could be read says this member's paid time is over. What could not be read may be the payment that
    covers them, through a link we do not have."""
    member('paypal', paypal_subscription_id='I-OLD')
    providers.paypal_sub('I-OLD', 'CANCELLED', paid=-90)
    member('paypal', paypal_subscription_id='I-OTHER')
    providers.paypal_sub('I-OTHER')
    assert kinds(report()) == ['no_longer_paid'], 'with everything read, it is said plainly'
    if trouble is paypal_list_is_partial:
        member('paypal', paypal_subscription_id='I-LEFT-OUT')
        providers.paypal_sub('I-LEFT-OUT')

    trouble(providers)
    result = report()

    assert not result.complete and result.findings == []
    assert result.counts['not_checked'] == 1


def test_a_paypal_list_that_leaves_out_somebody_we_know_is_incomplete(providers):
    """PayPal does not say how its list is filtered. Missing a known subscription means it could be missing
    unknown ones too, which is the only thing the list is for."""
    stripe_and_paypal_members(providers)
    providers.listed = []

    result = report()

    assert not result.complete and result.counts['paying'] == 2


def test_a_test_mode_subscription_is_refused(providers):
    providers.stripe('sub_a', 'cus_a', livemode=False)

    result = report()

    assert not result.complete and result.findings == []


@pytest.mark.parametrize('name,value', [
    ('STRIPE_MODE', 'test'), ('PAYPAL_MODE', 'sandbox'), ('STRIPE_SECRET_KEY', 'sk_test_x'),
    ('STRIPE_SECRET_KEY', None),
])
def test_it_refuses_outside_live_mode(providers, settings, mailoutbox, name, value):
    setattr(settings, name, value)
    out, error = run()
    assert error.startswith('Refused') and out == '' and mailoutbox == []


# ── it only reads, and names nobody ──────────────────────────────────────────────────────────────────────

def every_kind_of_trouble(providers):
    over = member('stripe', stripe_customer_id='cus_over')
    copy_of('sub_over', 'cus_over')
    providers.stripe('sub_over', 'cus_over', 'canceled', paid_until=-30)
    unpaid_gift = member()
    paying = member(tier=None, paypal_subscription_id='I-PAYING')
    providers.paypal_sub('I-PAYING')
    forgotten = member('paypal')
    providers.paypal_sub('I-FORGOTTEN', custom_id=str(forgotten.pk))
    providers.stripe('sub_nobody', 'cus_nobody')
    return [over, unpaid_gift, paying, forgotten]


def test_it_changes_nothing_and_messages_no_member(providers, mailoutbox):
    every_kind_of_trouble(providers)
    tables = (CustomUser, SubscriptionPeriod, Subscription, Customer, EmailLog, Notification)
    before = [list(t.objects.order_by('pk').values()) for t in tables]

    with CaptureQueriesContext(connection) as queries:
        _, error = run()

    assert error is None and len(queries) > 0
    written = [q['sql'] for q in queries if not q['sql'].lstrip('( ').upper().startswith('SELECT')]
    assert written == []
    assert before == [list(t.objects.order_by('pk').values()) for t in tables]
    assert [m.to for m in mailoutbox] == [['ops@example.com']]


def test_it_reveals_no_email_name_or_provider_id(providers, mailoutbox, caplog):
    users = every_kind_of_trouble(providers)
    providers.paypal['I-PAYING'] = requests.HTTPError(
        'payer@example.com', response=SimpleNamespace(status_code=500))

    out, _ = run()

    everything = out + mailoutbox[0].subject + mailoutbox[0].body + caplog.text
    for user in users:
        for private in (user.email, user.profile.psn_username):
            assert private and private not in everything
    for private in ('@', 'Secretname', 'cus_', 'sub_', 'in_1', 'I-PAYING', 'I-FORGOTTEN', 'sk_live'):
        assert private not in everything, private
    assert f'user {users[0].pk}' in out, 'the operator still has to be able to find the account'


# ── the command ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('flag', ['--fix', '--dry-run'])
def test_the_options_that_changed_access_are_gone_and_fail_loudly(providers, flag):
    over = member('stripe', stripe_customer_id='cus_a')
    with pytest.raises(CommandError, match='unrecognized arguments'):
        call_command('audit_subscription_status', flag)
    over.refresh_from_db()
    assert over.premium_tier == 'backer'


def test_the_mail_subject_says_whether_anything_needs_attention(providers, mailoutbox):
    stripe_and_paypal_members(providers)
    run()
    member()
    run()
    assert [m.subject.rsplit(': ')[-1] for m in mailoutbox] == ['0 to look at', '1 to look at']


def test_no_mail_when_asked_or_when_there_is_nobody_to_send_it_to(providers, settings, mailoutbox):
    run('--no-email')
    settings.AUDIT_REPORT_EMAIL = ''
    run()
    assert mailoutbox == []


def test_a_mail_failure_never_hides_the_report(providers, caplog):
    with patch('users.management.commands.audit_subscription_status.send_mail',
               side_effect=OSError('refused: ops@example.com')):
        out, error = run()
    assert 'ops@example.com' not in caplog.text
    assert error is None and 'Premium accounts: 0' in out and 'could not be mailed' in out


# ── PayPal's list ────────────────────────────────────────────────────────────────────────────────────────

def paypal_pages(*pages):
    """PayPal's list endpoint. It gives no total, so it is read until a page comes back empty."""
    asked = []

    def get(url, params=None, **kwargs):
        asked.append(params)
        rows = pages[min(params['page'], len(pages)) - 1]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'subscriptions': [{'id': i} for i in rows]})

    with patch.object(PayPalService, '_api_headers', return_value={}), \
            patch('users.services.paypal_service.requests.get', side_effect=get):
        return [s['id'] for s in PayPalService.list_subscriptions('ACTIVE', 'SUSPENDED')], asked


def test_the_paypal_list_is_read_until_an_empty_page():
    found, asked = paypal_pages(['a', 'b'], ['c'], ['d'], [])
    assert found == ['a', 'b', 'c', 'd'], 'a short page is not the last one'
    assert [p['page'] for p in asked] == [1, 2, 3, 4] and asked[0]['statuses'] == 'ACTIVE,SUSPENDED'


def test_a_paypal_list_that_repeats_itself_raises_instead_of_looping():
    with pytest.raises(RuntimeError):
        paypal_pages(['a', 'b'])
