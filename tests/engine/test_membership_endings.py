"""The nightly membership check (`end_expired_memberships`) and the staff tool for one member (`correct_membership`).

Most of it is about what they must NOT do: end anybody while it is switched off, on thin evidence, before a date the
member was promised, or more than a few at once. Two changes at the same moment are in `test_payment_event_races.py`.
"""
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
import stripe
from dateutil.relativedelta import relativedelta
from django.conf import settings as project_settings
from django.core import mail
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Subscription

from core.management.commands import nightly
from core.models import AdminAction, EmailLog
from notifications.models import Notification
from tests.engine.test_payment_events import opened_page, save_page
from tests.factories import UserFactory
from tests.membership_providers import copy_of, member, providers  # noqa: F401 - one is a fixture
from tests.payment_providers import paypal, provider, via_stripe  # noqa: F401 - fixtures
from users.models import CustomUser, MembershipEnding, PaymentEvent, SubscriptionPeriod
from users.services import membership_expiry, membership_recovery
from users.services.paypal_service import PayPalService
from users.services.subscription_service import Ending, Replacement, SubscriptionService

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('on_commit_now', 'ending_rule_settled')]

BOTH = pytest.mark.parametrize('via', ['stripe', 'paypal'])
REASON = ('--reason', 'Jo: tested')


@pytest.fixture
def switched_on(settings):
    settings.MEMBERSHIP_ENDINGS_ENABLED = True


def expired(providers, via='stripe', days=5, n=1, **fields):
    """A member whose provider has stopped, and whose paid time was over `days` ago."""
    if via == 'stripe':
        user = member('stripe', **{'stripe_customer_id': f'cus_{n}', **fields})
        copy_of(f'sub_{n}', f'cus_{n}', 'canceled')
        providers.stripe(f'sub_{n}', f'cus_{n}', 'canceled', paid_until=-days)
    else:
        user = member('paypal', **{'paypal_subscription_id': f'I-{n}', **fields})
        providers.paypal_sub(f'I-{n}', 'CANCELLED', paid=-days - 31)
    period = SubscriptionPeriod.objects.create(user=user, provider=via, started_at=timezone.now())
    SubscriptionPeriod.objects.filter(pk=period.pk).update(started_at=timezone.now() - timedelta(days=100))
    return user


def paid_event(user, sub_id='I-1', days_ago=0, **fields):
    """A payment at PayPal that we heard of."""
    event = PaymentEvent.objects.create(**{
        'provider': 'paypal', 'event_id': f'evt-{PaymentEvent.objects.count()}', 'user': user,
        'event_type': 'PAYMENT.SALE.COMPLETED', 'subscription_id': sub_id, 'result': 'handled',
        'completed_at': timezone.now(), **fields})
    PaymentEvent.objects.filter(pk=event.pk).update(received_at=timezone.now() - timedelta(days=days_ago))
    return event


def run(*args):
    """What the command printed, and the error it ended with."""
    out, error = StringIO(), None
    try:
        call_command(*args, stdout=out)
    except CommandError as raised:
        error = str(raised)
    return out.getvalue(), error


def night():
    return run('end_expired_memberships')


def correct(user, *args):
    return run('correct_membership', str(user.pk), *args)


def has_access(user, tier='backer'):
    user.refresh_from_db()
    user.profile.refresh_from_db()
    assert user.profile.user_is_premium is bool(user.premium_tier)
    return user.premium_tier == tier


def farewells():
    return EmailLog.objects.filter(email_type='subscription_cancelled').count()


def report():
    """The last mail to the operator."""
    return [message for message in mail.outbox if message.to == ['ops@example.com']][-1]


def in_days(days):
    return (timezone.now() + timedelta(days=days)).strftime('%Y-%m-%d')


def everything():
    tables = (CustomUser, SubscriptionPeriod, MembershipEnding, PaymentEvent, AdminAction, EmailLog, Notification)
    return [list(table.objects.order_by('pk').values()) for table in tables]


# ── off by default ───────────────────────────────────────────────────────────────────────────────────────

@BOTH
def test_switched_off_it_says_who_would_end_and_changes_nothing(providers, via):
    user = expired(providers, via)
    before = everything()

    out, error = night()

    assert error is None and everything() == before
    assert 'Endings: report only, nobody is ended' in out
    assert f'user {user.pk}: would end. paid until' in out
    assert len(mail.outbox) == 1 and report().body.strip() == out.strip()
    assert report().subject.endswith('1 to look at, report only')


def test_it_is_off_unless_the_environment_says_exactly_true():
    source = (Path(project_settings.BASE_DIR) / 'plat_pursuit' / 'settings.py').read_text(encoding='utf-8')
    assert "MEMBERSHIP_ENDINGS_ENABLED = os.getenv('MEMBERSHIP_ENDINGS_ENABLED', 'False') == 'True'" in source
    assert project_settings.MEMBERSHIP_ENDINGS_ENABLED is False


def test_it_is_a_step_of_the_nightly_run():
    assert ('membership check', 'end_expired_memberships', {}) in nightly.STEPS


# ── switched on ──────────────────────────────────────────────────────────────────────────────────────────

@BOTH
def test_an_expired_membership_ends_once_with_a_record_and_one_email(providers, switched_on, via):
    user = expired(providers, via)

    out, error = night()

    assert error is None and not has_access(user, 'backer')
    assert f'user {user.pk}: ended. paid until' in out and '1 ended' in report().subject
    ending = MembershipEnding.objects.get()
    assert (ending.user, ending.event_type, ending.farewell) == (user, 'nightly check', 'sent')
    assert ending.paid_through < timezone.now() - timedelta(days=4) and ending.evidence
    assert farewells() == 1 and Notification.objects.filter(recipient=user).count() == 1
    assert SubscriptionPeriod.objects.get().ended_at == ending.paid_through, 'tenure ends with the paid time'

    out, _ = night()
    assert 'On the list: 0' in out and MembershipEnding.objects.count() == farewells() == 1


def test_a_gift_remains(providers, switched_on):
    user = expired(providers, tier='patron', gifted_tier='backer')
    night()
    assert has_access(user, 'backer') and user.subscription_provider is None
    assert farewells() == 0 and MembershipEnding.objects.get().farewell == 'not_needed'


def test_somebody_with_only_a_gift_is_never_on_the_list(providers, switched_on):
    marked, unmarked = member(gifted_tier='backer'), member()
    out, _ = night()
    assert 'On the list: 0' in out and has_access(marked) and has_access(unmarked)


def test_another_subscription_that_still_covers_them_is_linked_instead(providers, switched_on):
    """PayPal's list leaves it out, because it is cancelled. We remember it from the event that had no link."""
    user = expired(providers)
    providers.paypal_sub('I-B', 'CANCELLED', paid=-3)
    paid_event(user, 'I-B', days_ago=3, unlinked_subscription_id='I-B')
    out, _ = night()
    assert has_access(user) and user.paypal_subscription_id == 'I-B' and user.paypal_cancel_at > timezone.now()
    assert 'another one still covers them' in out and farewells() == 0


# ── the limit ────────────────────────────────────────────────────────────────────────────────────────────

def test_up_to_three_end_in_one_night(providers, switched_on):
    users = [expired(providers, n=n) for n in range(3)]
    night()
    assert not any(has_access(user) for user in users)


@pytest.mark.parametrize('held', [0, 3, 4])
def test_more_than_three_on_the_list_ends_nobody_and_held_members_count(providers, switched_on, held):
    users = [expired(providers, n=n) for n in range(4)]
    for user in users[:held]:
        PaymentEvent.objects.create(provider='stripe', event_id=f'evt-{user.pk}', event_type='x', user=user)
    out, error = night()
    assert error is None and all(has_access(user) for user in users) and not MembershipEnding.objects.exists()
    assert out.count(': held. ') == held
    assert 'Nobody was ended: 4 members are on the list, and the limit is 3' in out


def test_the_limit_counts_members_and_not_rows(providers, switched_on):
    """Each of them has more than one row in the report."""
    users = [expired(providers, n=n) for n in range(3)]
    for user in users:
        type(user.profile).objects.filter(pk=user.profile.pk).update(user_is_premium=False)
    out, _ = night()
    assert 'To look at: 6' in out and MembershipEnding.objects.count() == 3


# ── evidence ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('missing', ['Stripe', 'PayPal', 'the invoices of somebody else'])
def test_an_incomplete_run_ends_nobody_and_says_so(providers, switched_on, missing):
    user = expired(providers)
    if missing == 'Stripe':
        providers.subscriptions = stripe.APIConnectionError('no')
    elif missing == 'PayPal':
        providers.listed = requests.ConnectionError('no')
    else:
        expired(providers, n=2)
        providers.invoices['sub_2'] = stripe.APIConnectionError('no')

    out, error = night()

    assert has_access(user) and not MembershipEnding.objects.exists()
    assert error == 'This night does not count: the run is INCOMPLETE.'
    assert 'INCOMPLETE' in report().subject and 'INCOMPLETE' in out
    assert 'Nobody was ended: this run is incomplete' in out


@pytest.mark.parametrize('on', [False, True])
def test_one_that_cannot_be_read_the_second_time_makes_the_night_incomplete(providers, settings, on):
    """The report was complete. Then Stripe did not answer about one of them, so nobody ends."""
    settings.MEMBERSHIP_ENDINGS_ENABLED = on
    first, second = expired(providers, n=1), expired(providers, n=2)
    real = membership_expiry.stripe_standing

    def standing(user):
        if user.pk == second.pk:
            raise stripe.APIConnectionError('cus_2 of jo@example.com')
        return real(user)
    with patch.object(membership_expiry, 'stripe_standing', side_effect=standing):
        out, error = night()

    assert has_access(first) and has_access(second)
    assert f'user {second.pk}: could not be checked. APIConnectionError' in out and 'jo@example.com' not in out
    assert 'INCOMPLETE' in report().subject and 'does not count' in error


def test_paypal_not_answering_the_second_time_makes_the_night_incomplete(providers, switched_on):
    user = expired(providers, 'paypal')
    asked = []

    def details(sub_id):
        asked.append(sub_id)
        if len(asked) > 1:
            raise requests.ConnectionError('no')
        return providers.paypal_details(sub_id)
    with patch.object(PayPalService, 'get_subscription_details', side_effect=details):
        out, error = night()
    assert has_access(user) and 'could not be checked' in out and 'INCOMPLETE' in error


def test_trouble_with_one_member_leaves_the_others_alone(providers, switched_on):
    users = [expired(providers, n=n) for n in range(3)]
    real = SubscriptionService.deactivate_subscription

    def deactivate(user, *args):
        real(user, *args)
        if user.pk == users[1].pk:
            raise RuntimeError('halfway')
    with patch.object(SubscriptionService, 'deactivate_subscription', side_effect=deactivate):
        out, error = night()
    assert [has_access(user) for user in users] == [False, True, False], 'and what was half done is undone'
    assert MembershipEnding.objects.count() == farewells() == 2
    assert f'user {users[1].pk}: could not be checked. RuntimeError' in out and 'INCOMPLETE' in error


def test_the_provider_is_asked_again_just_before_the_ending(providers, switched_on):
    """They subscribe again after the list was made."""
    user = expired(providers)
    real = membership_expiry.end

    def back_again(*args):
        providers.stripe('sub_new', 'cus_1', 'active')
        return real(*args)
    with patch.object(membership_expiry, 'end', side_effect=back_again):
        out, _ = night()
    assert has_access(user) and not MembershipEnding.objects.exists()
    assert f'user {user.pk}: held. Stripe does not say that it is over (paying)' in out


@pytest.mark.parametrize('changes, result', [(1, 'ended'), (99, 'held')])
def test_a_membership_that_changes_meanwhile_is_looked_at_again(providers, changes, result):
    user = expired(providers)
    real, asked = membership_expiry.stripe_standing, []

    def standing(member):
        found = real(member)
        asked.append(1)
        if len(asked) <= changes:
            paid_event(user, 'I-other', event_type='x')
        return found
    with patch.object(membership_expiry, 'stripe_standing', side_effect=standing):
        outcome = membership_expiry.end(user.pk, 'nightly check')
    assert outcome.result == result and has_access(user) is (result == 'held') and len(asked) > 1
    assert result == 'ended' or 'kept changing' in outcome.detail


def test_a_reason_to_hold_that_appears_meanwhile_is_seen_under_the_lock(providers):
    """The account page was saved with a later date while Stripe was being asked."""
    user = expired(providers)
    real = membership_expiry._examine

    def examine(member):
        plan = real(member)
        CustomUser.objects.filter(pk=user.pk).update(stripe_access_until=timezone.now() + timedelta(days=3))
        return plan
    with patch.object(membership_expiry, '_examine', side_effect=examine), \
            patch.object(membership_expiry, 'membership_state', return_value='as if nothing had changed'):
        assert membership_expiry.end(user.pk, 'nightly check').result == 'held'
    assert has_access(user)


# ── who is held ──────────────────────────────────────────────────────────────────────────────────────────

def held(user):
    """The reason it gives. Use it with the switch on, so that nothing else keeps them."""
    out, error = night()
    assert error is None and has_access(user) and not MembershipEnding.objects.exists() and farewells() == 0
    assert 'On the list: 1' in out, 'held members stay on the list'
    (line,) = [line for line in out.splitlines() if line.startswith(f'    user {user.pk}: held. ')]
    return line.split('held. ')[1]


@BOTH
def test_members_that_staff_settle_are_held(providers, switched_on, via, monkeypatch):
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    assert held(expired(providers, via)).startswith('staff settle this one')


@pytest.mark.parametrize('overdue', [12, 60])
def test_an_active_paypal_subscription_is_held_however_long_the_payment_fails(providers, switched_on, overdue):
    user = member('paypal', paypal_subscription_id='I-1')
    providers.paypal_sub('I-1', 'ACTIVE', paid=-31 - overdue, failed_payments_count=3)
    assert held(user) == 'PayPal still calls a subscription of theirs active'
    again = membership_expiry.end(user.pk, 'nightly check')
    assert (again.result, again.detail) == ('held', 'PayPal still calls the subscription active'), 'nor the second look'


@BOTH
def test_an_active_paypal_subscription_we_have_no_link_to_holds_them(providers, switched_on, via):
    """Its payment has failed for longer than the window. Only the report knows of it, through PayPal's list."""
    user = expired(providers, via)
    providers.paypal_sub('I-X', 'ACTIVE', paid=-60, failed_payments_count=3, custom_id=str(user.pk))
    assert held(user) == 'PayPal still calls a subscription of theirs active'
    assert 'Nothing was changed' in correct(user, '--end', '--apply', *REASON)[1] and has_access(user)


@BOTH
@pytest.mark.parametrize('status, blocks', [('live', True), ('stopped', False)])
def test_a_live_subscription_that_belongs_to_nobody_blocks_the_night(providers, switched_on, via, status, blocks):
    """It could be theirs, under a customer or an account that we do not know. Staff can still decide."""
    user = expired(providers)
    if via == 'stripe':
        providers.stripe('sub_x', 'cus_x', 'active' if status == 'live' else 'unpaid')
    else:
        providers.paypal_sub('I-X', 'ACTIVE' if status == 'live' else 'SUSPENDED')
    out, error = night()
    assert error is None and has_access(user) is blocks
    assert ('Nobody was ended: somebody is paying for a subscription' in out) is blocks
    if blocks:
        out, error = correct(user, '--end', '--apply', *REASON)
        assert error is None and 'Check first that it is not theirs' in out and not has_access(user)


def test_one_that_staff_settle_moves_to_the_subscription_that_covers_them(providers, switched_on, monkeypatch):
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    user = expired(providers)
    providers.paypal_sub('I-B', 'CANCELLED', paid=-3)
    paid_event(user, 'I-B', days_ago=3, unlinked_subscription_id='I-B')
    night()
    assert has_access(user) and user.paypal_subscription_id == 'I-B' and not MembershipEnding.objects.exists()


@BOTH
def test_paid_time_that_is_left_is_kept(providers, via):
    """The report does not list them. The second look finds the same by itself."""
    outcome = membership_expiry.end(expired(providers, via, days=-3).pk, 'nightly check')
    assert outcome.result == 'held' and outcome.detail.startswith('there is paid time left, until ')
    assert not MembershipEnding.objects.exists()


@BOTH
def test_a_date_on_their_page_that_is_still_to_come_is_kept(providers, switched_on, via):
    field = 'stripe_access_until' if via == 'stripe' else 'paypal_cancel_at'
    user = expired(providers, via, **{field: timezone.now() + timedelta(days=3)})
    assert held(user) == f'their page says that they have access until {in_days(3)}'


@pytest.mark.parametrize('traced_by', ['the member', 'the subscription'])
def test_an_open_payment_event_holds_them_until_staff_close_it(providers, switched_on, traced_by):
    user = expired(providers, 'paypal')
    event = PaymentEvent.objects.create(
        provider='paypal', event_id='evt-1', event_type='PAYMENT.SALE.COMPLETED',
        **({'user': user} if traced_by == 'the member' else {'subscription_id': 'I-1'}))
    assert held(user) == f'payment event {event.pk} is still open'

    PaymentEvent.objects.update(completed_at=timezone.now(), result=PaymentEvent.CLOSED)
    night()
    assert not has_access(user)


def test_the_open_event_of_somebody_else_holds_nobody(providers, switched_on):
    """Some events carry no subscription, and a Stripe member has no PayPal one. Nothing must not match nothing."""
    user = expired(providers, paypal_subscription_id='')
    PaymentEvent.objects.create(provider='stripe', event_id='evt-1', event_type='x', user=UserFactory())
    PaymentEvent.objects.create(provider='stripe', event_id='evt-2', event_type='x')
    night()
    assert not has_access(user)


@BOTH
def test_a_copy_that_still_says_live_holds_them(providers, switched_on, via):
    """The checkout believes the copy, so they would have nothing and could not subscribe again."""
    user = expired(providers, via, stripe_customer_id='cus_1')
    if via == 'paypal':
        copy_of('sub_1', 'cus_1', 'past_due')
    else:
        Subscription.objects.update(stripe_data={'status': 'past_due'})
    assert SubscriptionService.has_active_subscription(user)[0], 'the checkout turns them away'
    assert held(user).startswith('our copy says that Stripe still collects')


def test_a_payment_that_paypal_does_not_show_holds_them(providers, switched_on):
    """We handled a renewal, and PayPal's answer is from before it. One of the two is wrong."""
    user = expired(providers, 'paypal')
    paid_event(user, days_ago=36)
    event = paid_event(user, days_ago=6)     # a day before the paid time ended
    assert held(user) == 'we heard of a later payment than PayPal shows'

    event.delete()
    night()
    assert not has_access(user), 'the payment that the paid time rests on contradicts nothing'


@pytest.mark.parametrize('status', ['active', 'trialing', 'past_due'])
def test_the_one_that_goes_on_decides_among_four_subscriptions(providers, switched_on, status):
    """Recorded is a PayPal one that ran out. They have another at PayPal and one at Stripe that stopped with paid
    time, and one at Stripe that goes on. The report names the mix-up, and the night leaves it to staff."""
    user = expired(providers, 'paypal', stripe_customer_id='cus_1')
    providers.paypal_sub('I-B', 'CANCELLED', paid=-1)
    paid_event(user, 'I-B', days_ago=1, unlinked_subscription_id='I-B')
    providers.stripe('sub_old', 'cus_1', 'canceled', paid_until=300)
    providers.stripe('sub_now', 'cus_1', status, paid_until=10)

    out, error = night()
    assert error is None and 'On the list: 0' in out and has_access(user)
    assert f'user {user.pk}' in out.split('Paying through a different provider than we recorded')[1]

    with patch.object(SubscriptionService, 'tier_of', side_effect=lambda sub: {'sub_now': 'backer'}[sub['id']]):
        assert membership_expiry.end(user.pk, 'nightly check').result == 'ended'
    assert has_access(user) and user.subscription_provider == 'stripe' and user.stripe_access_until is None


# ── the mail ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('trouble', ['no address', 'an error', 'nothing sent'])
def test_a_report_that_did_not_go_out_fails_the_night(providers, settings, switched_on, trouble, caplog):
    user = expired(providers)
    if trouble == 'no address':
        settings.AUDIT_REPORT_EMAIL = ''
        out, error = night()
        assert has_access(user) and 'Nobody was ended: nobody would get the report' in out
    else:
        effect = {'side_effect': OSError('ops@example.com')} if trouble == 'an error' else {'return_value': 0}
        with patch('users.services.membership_report.send_mail', **effect):
            out, error = night()
        assert f'user {user.pk}: ended' in out and 'ops@example.com' not in caplog.text
    assert error == 'This night does not count: the report was not mailed.'


def test_somebody_who_paid_and_has_nothing_is_in_the_subject(providers):
    user = member(tier=None, stripe_customer_id='cus_1')
    copy_of('sub_1', 'cus_1')
    providers.stripe('sub_1', 'cus_1')
    night()
    assert 'ACT TODAY, 1 paid without access' in report().subject and has_access(user, None)


def test_outside_live_mode_the_nightly_step_fails(providers, settings, switched_on):
    user = expired(providers)
    settings.PAYPAL_MODE = 'sandbox'
    _, error = night()
    assert error.startswith('Refused') and has_access(user) and not mail.outbox


@pytest.mark.parametrize('trouble', ['the email fails', 'they want no such email', 'the notification fails'])
def test_no_address_is_logged_when_the_farewell_does_not_go_out(providers, switched_on, trouble, caplog):
    user = expired(providers)
    caplog.set_level('INFO')
    broken = OSError(f'550 {user.email}')
    path = {'the email fails': 'core.services.email_service.EmailService.send_html_email',
            'they want no such email':
                'users.services.email_preference_service.EmailPreferenceService.should_send_email',
            'the notification fails':
                'notifications.services.notification_service.NotificationService.create_notification'}[trouble]
    with patch(path, **({'return_value': False} if 'want' in trouble else
                        {'side_effect': broken if 'email' in trouble else RuntimeError('no')})):
        night()
    said = 'Skipping cancellation email for' if 'want' in trouble else 'Failed to'
    assert not has_access(user) and said in caplog.text
    ours = ' '.join(r.getMessage() for r in caplog.records if r.name != 'core.services.email_service')
    assert user.email not in ours and (trouble == 'the notification fails' or user.email not in caplog.text)


@pytest.mark.parametrize('trouble', [False, True])
def test_nothing_personal_is_printed_mailed_or_logged(providers, switched_on, trouble, caplog):
    users = [expired(providers, 'stripe', n=1), expired(providers, 'paypal', n=2)]
    caplog.set_level('INFO')
    error = stripe.APIConnectionError(f'cus_1 of {users[0].email}') if trouble else None
    with patch.object(membership_expiry, 'stripe_standing', side_effect=error, wraps=membership_expiry.stripe_standing):
        out, _ = night()
    assert MembershipEnding.objects.count() == (0 if trouble else 2)
    # The one line per email that the whole site writes about every email is not ours to judge here.
    logged = ' '.join(r.getMessage() for r in caplog.records if r.name != 'core.services.email_service')
    assert not trouble or f'user {users[0].pk} could not be checked: APIConnectionError' in logged
    for private in [*(u.email for u in users), *(u.profile.psn_username for u in users), 'cus_', 'sub_']:
        assert private not in out + report().subject + report().body + logged


# ── staff: look, and end one ─────────────────────────────────────────────────────────────────────────────

def night_ended(user):
    assert membership_expiry.end(user.pk, 'nightly check').result == 'ended'
    assert not has_access(user)


def test_staff_can_just_look(providers):
    user = expired(providers)
    before = everything()
    out, error = correct(user)
    assert error is None and 'would end' in out and everything() == before
    night_ended(user)
    out, error = correct(user)
    assert error is None and 'no premium, through nobody' in out and 'Last ending' in out


@BOTH
def test_staff_see_first_and_then_end_one(providers, via):
    user = expired(providers, via)
    before = everything()
    out, error = correct(user, '--end')
    assert error is None and 'would end' in out and 'Nothing was changed.' in out and everything() == before

    out, error = correct(user, '--end', '--apply', *REASON)

    assert error is None and 'ended. paid until' in out and not has_access(user)
    ending, entry = MembershipEnding.objects.get(), AdminAction.objects.get()
    assert ending.event_type == 'staff command' and farewells() == 1
    assert (entry.action, entry.reason, entry.subject_user) == ('membership_ended', 'Jo: tested', user)
    assert entry.changed == {'premium_tier': ['backer', None]} and entry.target_id == ending.subscription_id
    assert entry.evidence['evidence'] == ending.evidence and entry.evidence['paid_through']


def test_staff_can_end_one_when_the_list_is_too_long(providers):
    users = [expired(providers, n=n) for n in range(4)]
    assert correct(users[0], '--end', '--apply', *REASON)[1] is None
    assert [has_access(user) for user in users] == [False, True, True, True]


@pytest.mark.parametrize('why, message', [
    ('paying', 'does not say that the paid time'), ('incomplete', 'INCOMPLETE'), ('held', 'Nothing was changed'),
    ('no reason', 'reason')])
def test_staff_cannot_end_what_the_night_would_not(providers, why, message):
    user = expired(providers)
    reason = REASON
    if why == 'paying':
        providers.stripe('sub_2', 'cus_1', 'active')
    elif why == 'incomplete':
        providers.listed = requests.ConnectionError()
    elif why == 'held':
        PaymentEvent.objects.create(provider='stripe', event_id='evt-1', event_type='x', user=user)
    else:
        reason = ('--reason', ' ')
    _, error = correct(user, '--end', '--apply', *reason)
    assert message in error and has_access(user) and not AdminAction.objects.exists()


def test_an_ending_that_cannot_be_written_down_does_not_happen(providers):
    user = expired(providers)
    with patch.object(membership_recovery, 'log', side_effect=RuntimeError):
        assert correct(user, '--end', '--apply', *REASON)[1]
    assert has_access(user) and not MembershipEnding.objects.exists() and farewells() == 0


@pytest.mark.parametrize('args', [['--apply'], ['--until', '2030-01-01'], ['--end', '--until', '2030-01-01'],
                                  ['--end', '--give-back', '--apply'], ['--give-back', '--until', 'soon']])
def test_options_that_do_not_fit_together_are_refused(providers, args):
    user = expired(providers)
    assert correct(user, *args, *REASON)[1] and has_access(user)


def test_there_has_to_be_such_a_member(providers):
    assert 'no such user' in run('correct_membership', '999999')[1]


# ── staff: give back ─────────────────────────────────────────────────────────────────────────────────────

def give_back(user, days=20):
    return correct(user, '--give-back', *(['--until', in_days(days)] if days else []), '--apply', *REASON)


@BOTH
def test_access_given_back_until_a_date_is_ours_and_not_paid_for(providers, via):
    user = expired(providers, via)
    night_ended(user)
    tenure, before = SubscriptionService.premium_tenure(user), everything()

    out, error = correct(user, '--give-back', '--until', in_days(20))
    assert error is None and 'Would give back' in out and 'earns no tenure' in out and everything() == before
    out, error = give_back(user)

    assert error is None and 'GIVEN' in out and has_access(user) and user.subscription_provider == via
    ending, entry = MembershipEnding.objects.get(), AdminAction.objects.get()
    assert f'{ending.given_back_until:%Y-%m-%d %H:%M}' == f'{in_days(20)} 23:59'
    assert entry.action == 'membership_given_back' and entry.evidence['paid_for'] is False
    assert entry.evidence['ending'] == ending.pk and entry.changed == {'premium_tier': [None, 'backer']}
    assert farewells() == 1, 'and nobody is told anything more'

    status = SubscriptionService.membership_status(user)
    assert (status.state, status.given, status.grace_until) == ('grace', True, ending.given_back_until)
    assert SubscriptionService.premium_tenure(user)['total_days'] == tenure['total_days']
    assert not SubscriptionPeriod.objects.filter(ended_at=None).exists()


@BOTH
def test_given_access_survives_the_night_and_ends_after_its_date_without_a_second_farewell(
        providers, switched_on, via):
    user = expired(providers, via)
    night_ended(user)
    give_back(user)

    out, error = night()
    assert error is None and has_access(user)
    assert f'user {user.pk}: held. staff gave them access until {in_days(20)}' in out

    MembershipEnding.objects.update(given_back_until=timezone.now() - timedelta(minutes=1))
    night()
    assert not has_access(user) and farewells() == 1 and MembershipEnding.objects.count() == 1


def test_given_time_that_nothing_may_end_says_what_to_do(providers, switched_on, monkeypatch):
    """Staff settle this one, so the night does not end it after the date either."""
    user = expired(providers)
    night_ended(user)
    give_back(user)
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    over = timezone.now() - timedelta(days=1)
    MembershipEnding.objects.update(given_back_until=over)
    out, _ = night()
    says = f'the access that staff gave them was until {over:%Y-%m-%d}, so end it with force deactivate'
    assert f'user {user.pk}: held. {says}' in out and has_access(user)
    assert says in correct(user, '--end')[0] and says not in correct(user)[0], 'only with every subscription in view'

    providers.subscriptions.clear()     # and one whose provider shows nothing at all
    out, _ = night()
    assert f'user {user.pk}: no subscription; no subscription found; {says}' in out

    providers.paypal_sub('I-X', 'ACTIVE', paid=-60, custom_id=str(user.pk))      # nor one whom PayPal still bills
    out, _ = night()
    assert 'PayPal ACTIVE; active but paid time over' in out and says not in out
    providers.paypal.clear()

    SubscriptionPeriod.objects.create(user=user, provider='stripe', started_at=timezone.now())
    assert says not in night()[0], 'they have paid again since'


def test_a_mark_left_behind_does_not_turn_given_time_into_a_gift(providers, switched_on):
    user = expired(providers)
    night_ended(user)
    CustomUser.objects.filter(pk=user.pk).update(gifted_tier='backer')
    give_back(user)
    MembershipEnding.objects.update(given_back_until=timezone.now() - timedelta(days=1))
    night()
    assert not has_access(user) and user.gifted_tier is None


def given_after_an_ending(member, paid_days_ago, days):
    """A membership that an event ended, and that staff gave back. Returns how it ends."""
    member.start('evt-0')
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    stop = 'suspended' if member.name == 'paypal' else 'canceled'
    assert member.stop(stop, paid_days_ago) == 200 and member.membership() == (None, None, False)
    until = timezone.now() + timedelta(days=days)
    SubscriptionService.give_access(member.user, MembershipEnding.objects.get(), until)
    assert member.membership() == ('backer', member.name, True)
    return stop, until


def test_given_access_survives_the_events_of_the_old_subscription(provider):
    """The evidence that ended it comes in again, in every way there is."""
    _, until = given_after_an_ending(provider, 40, 60)
    for status in provider.stopped_by:
        assert provider.stop(status, 40, event_id=f'evt-again-{status}') == 200
        assert provider.membership() == ('backer', provider.name, True)
    assert SubscriptionService.membership_status(provider.user).grace_until == until
    assert MembershipEnding.objects.count() == farewells() == 1


@pytest.mark.parametrize('hours', [1, 47])
def test_the_date_staff_gave_is_exact(provider, hours):
    """Our paid-until date and the provider's can differ by two days. The date that staff gave is our own, so that
    never applies to it, however close the two are."""
    now = timezone.now()
    month = timedelta(days=30) if provider.name == 'stripe' else now - (now - relativedelta(months=1))
    paid_days_ago = (month + timedelta(minutes=10)) / timedelta(days=1)     # so the paid time ended minutes ago
    _, until = given_after_an_ending(provider, paid_days_ago, hours / 24)
    for status in provider.stopped_by:
        assert provider.stop(status, paid_days_ago, event_id=f'evt-again-{status}') == 200
        assert provider.membership() == ('backer', provider.name, True)
    ending = MembershipEnding.objects.get()
    sooner = Replacement('I-B', 'patron', until - timedelta(minutes=30))
    SubscriptionService.deactivate_subscription(
        provider.user, provider.name, 'an event', sooner, Ending('x', ending.paid_through, 'e'))
    assert provider.membership() == ('backer', provider.name, True)
    assert SubscriptionService.given_until(provider.user) == until

    MembershipEnding.objects.update(given_back_until=timezone.now() - timedelta(seconds=1))
    assert provider.stop(status, paid_days_ago, event_id='evt-after') == 200
    assert provider.membership() == (None, None, False)


def test_given_access_outlasts_a_new_subscription_that_ends_sooner(provider):
    """They pay for a month meanwhile and stop. That month earns tenure, and the promise still counts."""
    stop, until = given_after_an_ending(provider, 65, 60)

    provider.status, provider.paid = 'active', timezone.now() - timedelta(days=33)
    assert provider.start('evt-new') == 200
    SubscriptionPeriod.objects.filter(ended_at=None).update(started_at=timezone.now() - timedelta(days=33))
    provider.user.refresh_from_db()
    assert SubscriptionService.membership_status(provider.user).state in ('active', 'none')   # no copy at Stripe
    assert provider.stop(stop, 33, event_id='evt-new-end') == 200

    assert provider.membership() == ('backer', provider.name, True) and MembershipEnding.objects.count() == 1
    status = SubscriptionService.membership_status(provider.user)
    assert (status.given, status.grace_until) == (True, until)
    first = SubscriptionPeriod.objects.order_by('started_at').first()
    second = SubscriptionService.premium_tenure(provider.user)['total_days'] - first.duration_days
    assert 28 <= second <= 31, 'what was paid for, and not the days that were given'


@pytest.mark.parametrize('days, moves', [(None, True), (90, True), (30, False)])
def test_another_subscription_takes_over_given_access_unless_it_ends_sooner(provider, days, moves):
    """One that goes on, or that ends after the date we gave, is as good. A shorter one would cost them days."""
    _, until = given_after_an_ending(provider, 40, 60)
    ending = MembershipEnding.objects.get()
    other = Replacement('I-B', 'patron', timezone.now() + timedelta(days=days) if days else None)
    SubscriptionService.deactivate_subscription(
        provider.user, provider.name, 'an event', other, Ending('x', ending.paid_through, 'e'))
    assert provider.membership()[0] == ('patron' if moves else 'backer')
    if not moves:
        assert SubscriptionService.membership_status(provider.user).grace_until == until


def test_what_staff_gave_staff_can_take_away(provider):
    given_after_an_ending(provider, 40, 60)
    SubscriptionService.deactivate_subscription(provider.user, provider.name, 'admin_manual')
    assert provider.membership() == (None, None, False)
    assert SubscriptionService.given_until(provider.user) is None, 'it must not protect a later membership'


def test_clearing_the_tier_on_the_account_page_takes_given_time_away_too(provider, client):
    given_after_an_ending(provider, 40, 60)
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    save_page(client, provider.user, opened_page(client, provider.user), premium_tier=[''])
    assert provider.membership()[0] is None and SubscriptionService.given_until(provider.user) is None


def test_it_can_be_given_back_when_the_account_page_left_the_provider_behind(providers):
    user = expired(providers)
    night_ended(user)
    CustomUser.objects.filter(pk=user.pk).update(subscription_provider='stripe')
    assert give_back(user)[1] is None and has_access(user)


@pytest.mark.parametrize('via, status', [('stripe', 'active'), ('stripe', 'canceled'),
                                         ('paypal', 'ACTIVE'), ('paypal', 'CANCELLED')])
def test_a_membership_the_provider_confirms_is_linked_again_and_earns_tenure(providers, via, status):
    """The ending was wrong."""
    user = expired(providers, via)
    night_ended(user)
    if via == 'stripe':
        providers.stripe('sub_2', 'cus_1', status, paid_until=20)
    else:
        providers.paypal_sub('I-1', status, paid=-10)
        paid_event(user, days_ago=10)
    with patch.object(SubscriptionService, 'tier_of', return_value='patron'), \
            patch.object(PayPalService, 'get_tier_from_plan_id', return_value='patron'):
        assert 'leave the date out' in give_back(user)[1], 'it is not ours to limit'
        out, error = give_back(user, None)

    assert error is None and 'PAID' in out and has_access(user, 'patron') and user.subscription_provider == via
    shown = SubscriptionService.shown_until(user)
    assert shown is None if status.lower() == 'active' else shown > timezone.now()
    assert SubscriptionPeriod.objects.filter(user=user, ended_at=None).count() == 1
    assert MembershipEnding.objects.get().given_back_until is None and farewells() == 1
    assert AdminAction.objects.get().evidence['paid_for'] is True


@pytest.mark.parametrize('case, message', [
    ('no date', 'a date is needed'), ('in the past', 'next 366 days'), ('too far', 'next 366 days'),
    ('still a member', 'they have a membership'), ('never ended', 'no ending is recorded'),
    ('a gift', 'premium as a gift'), ('unclear payment', 'a date is needed'), ('no answer', 'does not settle'),
    ('unknown plan', 'does not settle'), ('no reason', 'reason')])
def test_when_nothing_can_be_given_back(providers, case, message):
    user = expired(providers, 'paypal')
    if case == 'still a member':
        MembershipEnding.objects.create(user=user, provider='paypal', tier='backer')
    elif case != 'never ended':
        night_ended(user)
    if case == 'a gift':
        CustomUser.objects.filter(pk=user.pk).update(premium_tier='backer', gifted_tier='backer')
    elif case == 'unclear payment':
        providers.paypal_sub('I-1', 'CANCELLED', paid=-1)     # and we never heard of it, so it may be for a debt
    elif case == 'no answer':
        providers.paypal['I-1'] = requests.ConnectionError()
    elif case == 'unknown plan':
        providers.paypal_sub('I-1', 'ACTIVE', paid=-1)
    before = everything()
    days = {'no date': None, 'unclear payment': None, 'unknown plan': None, 'in the past': -1, 'too far': 400}.get(case, 5)
    args = ['--give-back', *(['--until', in_days(days)] if days else []), '--apply']
    with patch.object(PayPalService, 'get_tier_from_plan_id', return_value=None if case == 'unknown plan' else 'backer'):
        _, error = correct(user, *args, *(() if case == 'no reason' else REASON))
    assert message in error and everything() == before


def test_a_payment_under_another_customer_is_not_linked_by_itself(providers):
    """Events find the member by the customer on the account, so that has to be put right first."""
    user = expired(providers)
    night_ended(user)
    Customer.objects.create(id='cus_2', livemode=True, subscriber=user)
    providers.stripe('sub_2', 'cus_2', 'active')
    with patch.object(SubscriptionService, 'tier_of', return_value='backer'):
        assert 'customer or a product that we cannot link' in give_back(user, None)[1]
    assert not has_access(user)


def test_giving_back_stops_when_the_membership_changes_meanwhile(providers):
    user = expired(providers)
    night_ended(user)
    real = membership_recovery.stripe_standing

    def subscribes_meanwhile(member):
        CustomUser.objects.filter(pk=user.pk).update(
            premium_tier='patron', subscription_provider='paypal', paypal_subscription_id='I-NEW')
        return real(member)
    with patch.object(membership_recovery, 'stripe_standing', side_effect=subscribes_meanwhile):
        assert 'changed at the same moment' in give_back(user)[1]
    user.refresh_from_db()
    assert (user.premium_tier, user.paypal_subscription_id) == ('patron', 'I-NEW')
    assert not AdminAction.objects.exists() and SubscriptionService.given_until(user) is None


def test_giving_back_that_cannot_be_written_down_does_not_happen(providers):
    user = expired(providers)
    night_ended(user)
    with patch.object(membership_recovery, 'log', side_effect=RuntimeError), pytest.raises(RuntimeError):
        give_back(user)
    assert not has_access(user) and SubscriptionService.given_until(user) is None


def test_the_page_does_not_call_given_time_paid(providers, client):
    user = expired(providers, 'paypal')
    night_ended(user)
    give_back(user)
    client.force_login(user)
    page = client.get(reverse('subscription_management')).content.decode()
    assert 'stay with you until then' in page and 'time you paid for' not in page


def test_the_discord_role_comes_back_too(providers):
    user = expired(providers)
    night_ended(user)
    type(user.profile).objects.filter(pk=user.profile.pk).update(is_discord_verified=True, discord_id=7)
    with patch.object(SubscriptionService, '_discord_role_for_tier', side_effect=lambda tier: {'backer': 42}[tier]), \
            patch('users.services.subscription_service.notify_bot_role_earned') as earned:
        give_back(user)
    assert earned.call_count == 1 and earned.call_args.args[1] == 42


# ── what the admin already had ───────────────────────────────────────────────────────────────────────────

@BOTH
def test_force_deactivate_is_the_quiet_way_to_end_one(providers, client, via, monkeypatch):
    """No message to the member, and the tenure of one that staff settle stays as it was."""
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    user = expired(providers, via)
    client.force_login(UserFactory(is_staff=True))
    response = client.post(reverse('api:subscription-admin-action'),
                           {'user_id': user.pk, 'action': 'force_deactivate'}, content_type='application/json')
    assert response.status_code == 200 and not has_access(user)
    assert not mail.outbox and not Notification.objects.filter(recipient=user).exists()
    assert MembershipEnding.objects.get().farewell == 'not_needed'
    assert SubscriptionPeriod.objects.get().duration_days == 100


def test_a_stripe_customer_changed_on_the_account_page_is_the_one_that_counts(via_stripe, client):
    """They pay under another customer of theirs. Staff point the account at it, and its events reach them."""
    user = via_stripe.user
    CustomUser.objects.filter(pk=user.pk).update(stripe_customer_id='cus_old')
    via_stripe.start('evt-1')
    assert via_stripe.membership() == (None, None, False), 'nobody has this customer'

    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    save_page(client, user, opened_page(client, user), stripe_customer_id=['cus_a'])
    assert via_stripe.send('customer.subscription.updated', 'evt-2') == 200
    assert via_stripe.membership() == ('backer', 'stripe', True)
