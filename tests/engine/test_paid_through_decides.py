"""What was PAID decides when a membership ends, not the event that came in, and not the billing period.

Every event goes through the real webhook. `test_access_rule.py` has the rule itself, `test_paypal_activation.py`
late and repeated PayPal events, and `test_payment_event_races.py` two changes at the same moment.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

import pytest
import requests
import stripe
from dateutil.relativedelta import relativedelta
from django.contrib.messages import get_messages
from django.core import mail
from django.db import IntegrityError, transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone
from djstripe.models import Customer, Subscription

from core.models import EmailLog
from notifications.models import Notification
from tests.factories import ProfileFactory, UserFactory
from tests.payment_providers import invoice, paypal, provider, via_stripe  # noqa: F401 - fixtures
from users.models import CustomUser, MembershipEnding, PaymentEvent, SubscriptionPeriod
from users.services import access_rule
from users.services.membership_reconciliation import Report, _report_untold_endings
from users.services.paypal_service import PayPalService
from users.services.subscription_service import Ending, SubscriptionService

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('on_commit_now', 'ending_rule_settled')]

STOPS = [('paypal', 'cancelled'), ('paypal', 'suspended'), ('paypal', 'expired'),
         ('via_stripe', 'canceled'), ('via_stripe', 'unpaid')]


@pytest.fixture(params=STOPS, ids=lambda stop: '-'.join(stop))
def stopping(request):
    """A member, and each way their provider can stop."""
    name, status = request.param
    member = request.getfixturevalue(name)
    member.start('evt-0')
    return member, status


@pytest.fixture
def ended_by(provider):
    """A member, and one way their provider can stop."""
    provider.start('evt-0')
    return provider, 'suspended' if provider.name == 'paypal' else 'canceled'


def told(user):
    """Every email after the welcome, by kind."""
    return list(EmailLog.objects.filter(user=user).exclude(email_type='subscription_welcome')
                .order_by('pk').values_list('email_type', flat=True))


def date_shown(user):
    user.refresh_from_db()
    return user.paypal_cancel_at if user.subscription_provider == 'paypal' else user.stripe_access_until


def days_left(user):
    return (date_shown(user) - timezone.now()).days


def open_reason(event_id):
    event = PaymentEvent.objects.get(event_id=event_id)
    assert event.completed_at is None
    return event.last_error


# ── stopped, with paid time left ─────────────────────────────────────────────────────────────────────────

def test_access_stays_until_the_paid_time_is_over(stopping):
    member, status = stopping

    assert member.stop(status, paid_days_ago=10) == 200

    assert member.membership() == ('backer', member.name, True)
    assert 17 <= days_left(member.user) <= 21
    page = SubscriptionService.membership_status(member.user)
    assert (page.state, page.provider, page.grace_until) == ('grace', member.name, date_shown(member.user))
    assert SubscriptionService.has_active_subscription(member.user) == (False, None), 'they may subscribe again'
    assert not MembershipEnding.objects.exists()
    assert told(member.user) == [], 'nothing is lost yet, and nobody is trying the payment again'
    assert not Notification.objects.filter(recipient=member.user).exists()
    assert SubscriptionPeriod.objects.filter(user=member.user, ended_at=None).exists()


def test_a_membership_that_goes_on_again_shows_no_end_date(stopping):
    member, status = stopping
    member.stop(status, paid_days_ago=10)
    assert date_shown(member.user)
    member.status = 'active'

    assert member.start('evt-again') == 200
    assert member.membership() == ('backer', member.name, True)
    assert date_shown(member.user) is None


# ── stopped, and the paid time is over ───────────────────────────────────────────────────────────────────

def test_access_ends_once_with_a_record_and_one_email(stopping):
    member, status = stopping

    assert member.stop(status, paid_days_ago=40) == 200

    assert member.membership() == (None, None, False)
    assert member.user.paypal_subscription_id is None and date_shown(member.user) is None
    assert member.user.paypal_cancel_at is None and member.user.stripe_access_until is None
    ending = MembershipEnding.objects.get()
    assert (ending.user, ending.provider, ending.tier, ending.farewell) == (member.user, member.name, 'backer', 'sent')
    assert ending.subscription_id == ('I-A' if member.name == 'paypal' else 'sub_a')
    assert ending.event_type == member.stopped_by[status]
    assert status.lower() in ending.evidence.lower() and ending.subscription_id not in ending.evidence
    assert timedelta(days=8) < timezone.now() - ending.paid_through < timedelta(days=13)
    assert told(member.user) == ['subscription_cancelled'], 'and no warning about a membership that is already gone'
    assert Notification.objects.get(recipient=member.user).title == 'Your subscription has ended'

    assert member.send(member.stopped_by[status], 'evt-other-id') == 200
    assert MembershipEnding.objects.count() == 1 and len(told(member.user)) == 1


def the_date_passes(member, days=1):
    field = 'paypal_cancel_at' if member.name == 'paypal' else 'stripe_access_until'
    CustomUser.objects.filter(pk=member.user.pk).update(**{field: timezone.now() - timedelta(days=days)})


def test_nobody_loses_access_before_the_date_they_were_shown(ended_by):
    """What the provider says can change afterwards, or staff saved a later date on the account page."""
    member, status = ended_by
    member.stop(status, paid_days_ago=5, event_id='evt-1')
    shown = date_shown(member.user)

    assert member.stop(status, paid_days_ago=20, event_id='evt-2') == 200
    assert date_shown(member.user) == shown, 'nor is the date brought forward'
    assert member.stop(status, paid_days_ago=40, event_id='evt-3') == 200
    assert member.membership() == ('backer', member.name, True) and date_shown(member.user) == shown
    assert not MembershipEnding.objects.exists() and told(member.user) == []


class EndedTooEarly(Exception):
    """An ending that is right in every way but one: it came too long before the date the member was shown."""


def expires_with_a_later_date_shown(paypal, now, paid_time_left, shown_in):
    """PayPal says "expired" at `now`, while the member was shown a date `shown_in` away. Whether they keep access.

    Anything but a membership that goes on untouched, or one that this event properly ended, fails here."""
    member = ('backer', 'paypal', True)
    with patch('django.utils.timezone.now', lambda: now):
        assert paypal.start('evt-0') == 200 and paypal.membership() == member, 'there is a membership to end'
        CustomUser.objects.filter(pk=paypal.user.pk).update(paypal_cancel_at=now + shown_in)
        # One calendar month back, as the rule counts. Thirty days back is the same day only after a 30-day month.
        paypal.paid = now + paid_time_left - relativedelta(months=1)
        paypal.status = 'expired'
        assert paypal.send('BILLING.SUBSCRIPTION.EXPIRED', 'evt-1') == 200
        after = paypal.membership()
    assert PaymentEvent.objects.get(event_id='evt-1').completed_at, 'the event was settled, not put off'
    endings = list(MembershipEnding.objects.values_list(
        'user', 'provider', 'subscription_id', 'event_type', 'paid_through'))
    if after == member:
        assert date_shown(paypal.user) == now + shown_in and endings == []
        return True
    assert after == (None, None, False)
    assert endings == [(paypal.user.pk, 'paypal', 'I-A', 'BILLING.SUBSCRIPTION.EXPIRED', now + paid_time_left)]
    return False


#: The month that was paid for has 30, 31 and 28 days. All are days that the month before has too.
AFTER_EACH_LENGTH_OF_MONTH = [datetime(2026, 12, 30, 23, 50, tzinfo=dt_timezone.utc),
                              datetime(2027, 1, 1, 3, 21, tzinfo=dt_timezone.utc),
                              datetime(2027, 3, 15, 12, tzinfo=dt_timezone.utc)]


@pytest.mark.parametrize('now', AFTER_EACH_LENGTH_OF_MONTH, ids=lambda now: f'{now:%Y-%m-%d}')
@pytest.mark.parametrize('shown_in, kept', [
    (timedelta(days=1), False), (timedelta(days=2), False),
    (timedelta(days=2, minutes=1), True), (timedelta(days=3), True),
], ids=['1-day', '2-days', 'just-over-2-days', '3-days'])
def test_the_provider_can_end_it_up_to_two_days_before_the_date_shown(paypal, now, shown_in, kept):
    """Our date and PayPal's can differ by that much, and then PayPal's word counts. The paid time is over now."""
    assert expires_with_a_later_date_shown(paypal, now, timedelta(0), shown_in) is kept


@pytest.mark.xfail(strict=True, raises=EndedTooEarly, reason=(
    'Known difference from docs/architecture/payment-webhooks.md: with paid time left, "expired" can end access more '
    'than two days before the date shown. The correction is a change of its own, and takes this mark away.'))
def test_expired_with_paid_time_left_also_stops_at_two_days_before_the_date_shown(paypal):
    """A day of paid time left, and a date shown in three days. The two days count from now, not from the paid time."""
    now = datetime(2027, 1, 1, 12, tzinfo=dt_timezone.utc)
    if not expires_with_a_later_date_shown(paypal, now, timedelta(days=1), timedelta(days=3)):
        raise EndedTooEarly     # the one failure that is expected: any other is an AssertionError, and is reported


def test_the_end_date_goes_with_the_membership(ended_by):
    """Left behind, it would be read as the end of whatever premium they get next."""
    member, status = ended_by
    member.stop(status, paid_days_ago=10, event_id='evt-1')
    assert date_shown(member.user)
    the_date_passes(member)
    member.stop(status, paid_days_ago=40, event_id='evt-2')
    assert member.membership() == (None, None, False)
    assert member.user.paypal_cancel_at is None and member.user.stripe_access_until is None


def test_each_ending_is_an_episode_of_its_own(ended_by):
    """Stopped, paid again, stopped again: two endings, two emails, two periods, and the gap earns no tenure."""
    member, status = ended_by
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    member.stop(status, paid_days_ago=65, event_id='evt-end-1')
    assert member.membership() == (None, None, False)

    member.status, member.paid = 'active', timezone.now()
    assert member.start('evt-again') == 200
    assert member.membership() == ('backer', member.name, True)
    SubscriptionPeriod.objects.filter(ended_at=None).update(started_at=timezone.now() - timedelta(days=33))
    member.stop(status, paid_days_ago=32, event_id='evt-end-2')

    assert member.membership() == (None, None, False)
    assert MembershipEnding.objects.filter(farewell='sent').count() == 2
    assert told(member.user) == ['subscription_cancelled'] * 2
    first, second = SubscriptionPeriod.objects.order_by('started_at')
    assert first.ended_at < timezone.now() - timedelta(days=30) and second.ended_at is not None


def test_one_episode_is_never_recorded_twice_but_staff_may_end_more_than_once():
    user = UserFactory()
    until = timezone.now()
    once = {'provider': 'stripe', 'subscription_id': 'sub_a', 'paid_through': until}
    MembershipEnding.objects.create(user=user, **once)
    with pytest.raises(IntegrityError), transaction.atomic():
        MembershipEnding.objects.create(user=user, **once)
    MembershipEnding.objects.create(user=user, **once | {'paid_through': until + timedelta(days=30)})
    for _ in range(2):
        user.premium_tier, user.subscription_provider = 'backer', 'stripe'
        user.save()
        SubscriptionService.deactivate_subscription(user, 'stripe', 'admin_manual')
    assert MembershipEnding.objects.filter(evidence='ended by staff', farewell='not_needed').count() == 2


def test_the_same_ending_again_takes_access_away_without_a_second_email(ended_by):
    """Staff gave it back by hand, and the same evidence comes in once more."""
    member, status = ended_by
    member.stop(status, paid_days_ago=40)
    ending = MembershipEnding.objects.get()
    SubscriptionService.activate_subscription(member.user, 'backer', member.name)

    SubscriptionService.deactivate_subscription(
        member.user, member.name, 'again', ending=Ending(ending.subscription_id, ending.paid_through, 'stopped'))

    assert member.membership() == (None, None, False)
    assert MembershipEnding.objects.count() == 1 and len(told(member.user)) == 1


def test_nobody_is_told_before_the_ending_is_saved(ended_by):
    """Whatever still goes wrong after the ending was worked out undoes it, so nothing may have been sent yet."""
    member, status = ended_by
    mail.outbox.clear()
    with patch('users.services.payment_events._unlinked_by', side_effect=RuntimeError):
        assert member.stop(status, paid_days_ago=40) == 503
    assert member.membership() == ('backer', member.name, True)
    assert mail.outbox == [] and not Notification.objects.exists() and not MembershipEnding.objects.exists()

    assert member.stop(status, paid_days_ago=40) == 200
    assert len(mail.outbox) == 1


def test_a_gift_remains_and_nobody_is_told_they_lost_anything(stopping):
    member, status = stopping
    CustomUser.objects.filter(pk=member.user.pk).update(gifted_tier='sponsor')

    assert member.stop(status, paid_days_ago=40) == 200

    assert member.membership() == ('sponsor', None, True)
    assert told(member.user) == [] and not Notification.objects.exists()
    assert MembershipEnding.objects.get().farewell == 'not_needed'


def test_an_ending_for_somebody_without_premium_tells_them_nothing(ended_by):
    member, status = ended_by
    CustomUser.objects.filter(pk=member.user.pk).update(premium_tier=None)
    member.user.profile.update_profile_premium(False)

    assert member.stop(status, paid_days_ago=40) == 200
    assert told(member.user) == [] and not MembershipEnding.objects.exists()


def test_nothing_ends_a_membership_without_evidence():
    user = ProfileFactory().user
    SubscriptionService.activate_subscription(user, 'backer', 'stripe')
    with pytest.raises(ValueError):
        SubscriptionService.deactivate_subscription(user, 'stripe', 'customer.subscription.deleted')
    user.refresh_from_db()
    assert user.premium_tier == 'backer'


def test_a_provider_that_cannot_be_read_ends_nothing_and_the_event_stays_visible(ended_by):
    """For Stripe, our copy was refreshed and then Stripe went away."""
    member, status = ended_by
    down = requests.ConnectionError('down')
    target = ('users.services.paypal_service.PayPalService.get_subscription_details' if member.name == 'paypal'
              else 'users.services.stripe_evidence.stripe_list')
    with patch(target, side_effect=down):
        assert member.stop(status, paid_days_ago=40) == 503
    assert member.membership() == ('backer', member.name, True)
    assert 'ConnectionError' in open_reason('evt-end')

    assert member.stop(status, paid_days_ago=40) == 200
    assert member.membership() == (None, None, False)


# ── tenure ───────────────────────────────────────────────────────────────────────────────────────────────

def test_tenure_ends_with_the_paid_time(ended_by):
    member, status = ended_by
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    member.stop(status, paid_days_ago=40)
    assert SubscriptionPeriod.objects.get().ended_at == MembershipEnding.objects.get().paid_through


def test_tenure_that_members_could_already_see_is_not_taken_back(ended_by, monkeypatch):
    member, status = ended_by
    rule_began = timezone.now() - timedelta(days=3)
    monkeypatch.setattr('users.services.subscription_service.TENURE_RULE_FROM', rule_began)
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    member.stop(status, paid_days_ago=40)
    assert SubscriptionPeriod.objects.get().ended_at == rule_began


def test_tenure_never_runs_into_the_future(ended_by, monkeypatch):
    """Until the rule begins, an ending closes the period on the day itself, as it always did."""
    member, status = ended_by
    monkeypatch.setattr('users.services.subscription_service.TENURE_RULE_FROM', timezone.now() + timedelta(days=5))
    member.stop(status, paid_days_ago=40)
    assert SubscriptionPeriod.objects.get().ended_at <= timezone.now()


def test_a_period_never_ends_before_it_began(ended_by):
    member, status = ended_by
    member.stop(status, paid_days_ago=40)
    period = SubscriptionPeriod.objects.get()
    assert period.ended_at == period.started_at


def test_a_gap_that_nobody_paid_for_earns_no_tenure(ended_by):
    """Nothing ended the membership when its date passed. Subscribing again starts a new period."""
    member, status = ended_by
    member.stop(status, paid_days_ago=10)
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    lapsed = lapse(member, days_ago=25)

    member.status = 'active'
    member.start('evt-again')

    old, new = SubscriptionPeriod.objects.order_by('started_at')
    assert old.ended_at == lapsed and new.ended_at is None
    assert timezone.now() - new.started_at < timedelta(minutes=5)


def lapse(member, days_ago):
    """The date we saved has passed, and nothing ended the membership."""
    date = timezone.now() - timedelta(days=days_ago)
    CustomUser.objects.filter(pk=member.user.pk).update(
        **{'paypal_cancel_at' if member.name == 'paypal' else 'stripe_access_until': date})
    member.user.refresh_from_db()
    return date


def test_time_after_the_saved_date_does_not_count_and_staff_end_it_there(ended_by):
    member, status = ended_by
    member.stop(status, paid_days_ago=10)
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    assert SubscriptionService.premium_tenure(member.user)['total_days'] == 100, 'the paid time is still running'

    lapsed = lapse(member, days_ago=25)
    assert SubscriptionService.premium_tenure(member.user)['total_days'] in (74, 75)

    SubscriptionService.deactivate_subscription(member.user, member.name, 'admin_manual')
    ending = MembershipEnding.objects.get()
    assert SubscriptionPeriod.objects.get().ended_at == lapsed
    assert (ending.farewell, ending.paid_through) == ('not_needed', None)
    assert ending.evidence == f'ended by staff, paid until {lapsed:%Y-%m-%d}'
    assert SubscriptionService.premium_tenure(member.user)['total_days'] in (74, 75)


def test_an_ending_by_staff_does_not_stand_in_for_another_one(paypal):
    """Neither for somebody else with the same date, nor for the real ending after staff gave the membership back."""
    paypal.start('evt-0')
    paypal.stop('cancelled', paid_days_ago=10)
    lapsed = lapse(paypal, days_ago=12)
    others = [ProfileFactory().user for _ in range(2)]
    for other in others:
        SubscriptionService.activate_subscription(other, 'backer', 'stripe', cancel_at=lapsed)
        SubscriptionService.deactivate_subscription(other, 'stripe', 'admin_manual')
    SubscriptionService.deactivate_subscription(paypal.user, 'paypal', 'admin_manual')
    assert MembershipEnding.objects.count() == 3

    SubscriptionService.activate_subscription(
        paypal.user, 'backer', 'paypal', paypal_subscription_id='I-A', cancel_at=lapsed)
    assert paypal.stop('expired', paid_days_ago=42, event_id='evt-late') == 200
    assert paypal.membership() == (None, None, False)
    assert told(paypal.user) == ['subscription_cancelled'] and MembershipEnding.objects.count() == 4


def test_staff_can_end_one_before_the_paid_time_is_over(ended_by):
    member, status = ended_by
    member.stop(status, paid_days_ago=10)
    member.user.refresh_from_db()
    SubscriptionService.deactivate_subscription(member.user, member.name, 'admin_manual')
    assert SubscriptionPeriod.objects.get().ended_at <= timezone.now()
    ending = MembershipEnding.objects.get()
    assert (ending.paid_through, ending.evidence) == (None, 'ended by staff')


def test_tenure_of_a_membership_that_staff_settle_stays_as_it_is(ended_by, monkeypatch):
    member, _ = ended_by
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    lapse(member, days_ago=25)
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    assert SubscriptionService.premium_tenure(member.user)['total_days'] == 100
    SubscriptionService.deactivate_subscription(member.user, member.name, 'admin_manual')
    assert SubscriptionService.premium_tenure(member.user)['total_days'] == 100, 'also when they do'


def test_somebody_staff_still_had_to_settle_can_subscribe_again(ended_by, monkeypatch):
    """They keep the tenure they could see, and the new membership has a period of its own."""
    member, _ = ended_by
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    lapse(member, days_ago=25)
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    assert member.start('evt-again') == 200
    assert date_shown(member.user) is None and SubscriptionPeriod.objects.count() == 2
    assert SubscriptionService.premium_tenure(member.user)['total_days'] == 100


def test_a_period_that_a_failed_payment_closed_late_ends_with_the_paid_time_too(via_stripe):
    """We can hear about a failed payment days after the paid time ran out. Only the latest period is corrected."""
    via_stripe.start('evt-0')
    now = timezone.now()
    earlier = SubscriptionPeriod.objects.create(user=via_stripe.user, provider='stripe', started_at=now - timedelta(days=200),
                                                ended_at=now - timedelta(days=2))
    SubscriptionPeriod.objects.filter(ended_at=None).update(started_at=now - timedelta(days=100))
    via_stripe.status = 'past_due'
    via_stripe.send('customer.subscription.updated', 'evt-due')

    via_stripe.stop('canceled', paid_days_ago=40)

    latest = SubscriptionPeriod.objects.exclude(pk=earlier.pk).get()
    assert latest.ended_at == MembershipEnding.objects.get().paid_through
    assert SubscriptionPeriod.objects.get(pk=earlier.pk).ended_at == earlier.ended_at


def test_a_period_that_ended_earlier_is_not_made_longer(via_stripe):
    via_stripe.start('evt-0')
    ended_at = timezone.now() - timedelta(days=20)
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100), ended_at=ended_at)
    via_stripe.stop('canceled', paid_days_ago=40)
    assert MembershipEnding.objects.get().paid_through > ended_at
    assert SubscriptionPeriod.objects.get().ended_at == ended_at


def test_an_old_stripe_subscription_says_nothing_about_tenure_elsewhere(via_stripe):
    """Their membership was at PayPal, and it is over. A late Stripe event ends nothing and changes no period."""
    user, now = via_stripe.user, timezone.now()
    period = SubscriptionPeriod.objects.create(
        user=user, provider='paypal', started_at=now - timedelta(days=100), ended_at=now - timedelta(days=5))
    assert via_stripe.stop('canceled', paid_days_ago=90) == 200
    assert SubscriptionPeriod.objects.get().ended_at == period.ended_at


def test_a_date_saved_meanwhile_is_not_overlooked(provider):
    """`lock_member` reads it again, so a change that began with an older copy of the member still sees it."""
    provider.start('evt-0')
    provider.user.refresh_from_db()
    older_copy = CustomUser.objects.get(pk=provider.user.pk)
    SubscriptionPeriod.objects.update(started_at=timezone.now() - timedelta(days=100))
    lapsed = lapse(provider, days_ago=25)
    SubscriptionService.activate_subscription(older_copy, 'backer', provider.name)
    assert SubscriptionPeriod.objects.order_by('started_at').first().ended_at == lapsed


def test_a_failed_payment_pauses_tenure_and_a_recovery_continues_it(via_stripe):
    via_stripe.start('evt-0')
    via_stripe.status = 'past_due'
    via_stripe.send('customer.subscription.updated', 'evt-due')
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert SubscriptionPeriod.objects.get().ended_at is not None
    SubscriptionPeriod.objects.update(ended_at=timezone.now() - timedelta(days=20))

    via_stripe.status = 'active'
    via_stripe.send('customer.subscription.updated', 'evt-paid')
    assert SubscriptionPeriod.objects.get().ended_at is None


# ── memberships that staff settle ────────────────────────────────────────────────────────────────────────

def test_the_dates_of_the_rule():
    """They are part of what was agreed. The second one has to be on or after the day of the release."""
    assert access_rule.SETTLED_BY_STAFF_BEFORE == datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
    assert access_rule.TENURE_RULE_FROM == datetime(2026, 12, 21, tzinfo=dt_timezone.utc)


def test_no_event_ends_a_membership_that_staff_settle_until_the_member_pays_again(stopping, monkeypatch):
    member, status = stopping
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE',
                        timezone.now() - timedelta(days=15))

    assert member.stop(status, paid_days_ago=50, event_id='evt-old') == 200

    assert member.membership() == ('backer', member.name, True)
    assert told(member.user) == [] and not Notification.objects.exists() and not MembershipEnding.objects.exists()
    assert SubscriptionPeriod.objects.get().ended_at is None

    assert member.stop(status, paid_days_ago=35, event_id='evt-new') == 200
    assert member.membership() == (None, None, False), 'a later payment puts them under the rule like anybody else'


def test_staff_can_still_end_one_themselves(ended_by, monkeypatch):
    member, _ = ended_by
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    SubscriptionService.deactivate_subscription(member.user, member.name, 'admin_manual')
    assert member.membership() == (None, None, False)
    assert told(member.user) == []
    ending = MembershipEnding.objects.get()
    assert (ending.farewell, ending.evidence, ending.paid_through) == ('not_needed', 'ended by staff', None)
    assert ending.subscription_id == ('I-A' if member.name == 'paypal' else '')


# ── the farewell ─────────────────────────────────────────────────────────────────────────────────────────

def not_told():
    report = Report()
    _report_untold_endings(report, timezone.now())
    assert {finding.kind for finding in report.findings} <= {'ending_not_told'}
    return [finding.user_id for finding in report.findings]


@pytest.fixture
def untold(ended_by):
    member, status = ended_by
    with patch('core.services.email_service.EmailService.send_html_email', side_effect=RuntimeError):
        assert member.stop(status, paid_days_ago=40) == 200
    assert MembershipEnding.objects.get().farewell == 'due'
    assert not_told() == [], 'it could still be on its way'
    MembershipEnding.objects.update(ended_at=timezone.now() - timedelta(hours=2))
    return member


@pytest.fixture
def send_again(client):
    client.force_login(UserFactory(is_staff=True, is_superuser=True))

    def send():
        return client.post(reverse('admin:users_membershipending_changelist'), {
            'action': 'send_farewell', '_selected_action': list(MembershipEnding.objects.values_list('pk', flat=True))})
    return send


def test_a_farewell_that_did_not_go_out_is_reported_and_staff_can_send_it(untold, send_again):
    assert untold.membership() == (None, None, False), 'the ending itself stands'
    assert not_told() == [untold.user.pk]
    mail.outbox.clear()

    send_again()
    send_again()

    assert len(mail.outbox) == 1 and mail.outbox[0].to == [untold.user.email]
    assert MembershipEnding.objects.get().farewell == 'sent' and not_told() == []
    assert Notification.objects.filter(recipient=untold.user).count() == 1


def test_somebody_who_is_back_is_not_told_that_it_ended(untold, send_again):
    untold.status = 'active'
    untold.start('evt-again')
    mail.outbox.clear()
    assert not_told() == []
    send_again()
    assert mail.outbox == []


def test_an_ending_of_a_deleted_account_is_kept_without_anybody_to_tell(untold, send_again):
    CustomUser.objects.get(pk=untold.user.pk).delete()
    assert MembershipEnding.objects.get().user is None
    assert not_told() == []
    assert send_again().status_code == 302


def test_a_member_who_wants_no_such_emails_is_settled_too(ended_by):
    member, status = ended_by
    with patch('users.services.email_preference_service.EmailPreferenceService.should_send_email', return_value=False):
        member.stop(status, paid_days_ago=40)
    assert MembershipEnding.objects.get().farewell == 'suppressed'


def test_endings_can_be_looked_up_but_not_changed(untold, client):
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    ending = MembershipEnding.objects.get()
    assert client.get(reverse('admin:users_membershipending_changelist')).status_code == 200
    page = client.get(reverse('admin:users_membershipending_change', args=[ending.pk])).content.decode()
    assert ending.evidence in page and 'name="_save"' not in page
    assert client.get(reverse('admin:users_membershipending_add')).status_code == 403
    assert client.post(reverse('admin:users_membershipending_delete', args=[ending.pk])).status_code == 403


# ── Stripe: what it says against what our copy says ──────────────────────────────────────────────────────

def test_a_renewal_that_failed_for_good_ends_although_the_billing_period_moved_on(via_stripe):
    via_stripe.start('evt-0')
    via_stripe.period_end = timezone.now() + timedelta(days=16)      # the month nobody paid for
    via_stripe.status = 'past_due'
    assert via_stripe.send('customer.subscription.updated', 'evt-due') == 200
    assert via_stripe.membership() == ('backer', 'stripe', True)

    assert via_stripe.stop('canceled', paid_days_ago=44) == 200
    assert via_stripe.membership() == (None, None, False)


@pytest.mark.parametrize('what, reason', [
    ('a list that was cut short', 'no_paid_date'), ('no paid invoice at all', 'no_subscription_found')])
def test_stripe_evidence_that_settles_nothing_keeps_access(via_stripe, what, reason):
    via_stripe.start('evt-0')
    via_stripe.cut_short = what == 'a list that was cut short'
    via_stripe.never_paid = what == 'no paid invoice at all'
    assert via_stripe.stop('canceled', paid_days_ago=40) == 503
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert open_reason('evt-end') == f'Stripe does not settle what was paid for ({reason})'


def behind(via_stripe, event_type, event_id, copy='incomplete'):
    """Our copy has nothing live, and stays that way. Stripe says it goes on."""
    Subscription.objects.update_or_create(id='sub_a', defaults={
        'customer_id': 'cus_a', 'livemode': False, 'stripe_data': {'id': 'sub_a', 'status': copy}})
    with patch('djstripe.models.Event.invoke_webhook_handlers'):
        return via_stripe.send(event_type, event_id)


def test_a_live_subscription_that_our_copy_does_not_show_is_never_ended(via_stripe):
    via_stripe.start('evt-0')
    for n, event in enumerate(['customer.subscription.updated', 'invoice.paid']):
        assert behind(via_stripe, event, f'evt-b{n}') == 503
        assert open_reason(f'evt-b{n}') == 'Stripe has a live subscription that our copy does not show'
    assert behind(via_stripe, 'checkout.session.completed', 'evt-c') == 200, "the subscription's own events follow"
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert date_shown(via_stripe.user) is None


def test_somebody_who_has_nothing_here_is_not_held_up_by_that(via_stripe):
    assert behind(via_stripe, 'customer.subscription.updated', 'evt-u') == 200
    assert behind(via_stripe, 'invoice.paid', 'evt-i') == 503, 'but money that came in has to be looked at'
    assert via_stripe.membership() == (None, None, False)


def test_stripe_is_asked_nothing_more_about_a_member_who_goes_on(via_stripe):
    with patch('users.services.stripe_evidence.stripe_list', side_effect=AssertionError):
        assert via_stripe.start() == 200
        via_stripe.status = 'canceled'
        assert via_stripe.send('invoice.finalized', 'evt-i') == 200, 'and nothing for an event that decides nothing'


def month(days_ago):
    return [invoice(timezone.now() - timedelta(days=days_ago))]


def test_a_subscription_under_another_customer_of_the_same_member_counts(via_stripe):
    via_stripe.start('evt-0')
    Customer.objects.create(id='cus_b', livemode=False, subscriber=via_stripe.user)
    Customer.objects.create(id='cus_live', livemode=True, subscriber=via_stripe.user)
    via_stripe.others = [({'id': 'sub_b', 'customer': 'cus_b', 'status': 'canceled'}, month(5))]

    assert via_stripe.stop('canceled', paid_days_ago=40, event_id='evt-1') == 200
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert days_left(via_stripe.user) == 24
    the_date_passes(via_stripe)

    via_stripe.others = [({'id': 'sub_b', 'customer': 'cus_b', 'status': 'active'}, [])]
    assert via_stripe.send('customer.subscription.updated', 'evt-2') == 503
    via_stripe.others = [({'id': 'sub_b', 'customer': 'cus_live', 'status': 'active'}, [])]
    assert via_stripe.send('customer.subscription.updated', 'evt-3') == 200, 'the other mode says nothing here'
    assert via_stripe.membership() == (None, None, False)


def test_an_attempt_that_was_never_paid_settles_nothing_either_way(via_stripe):
    via_stripe.start('evt-0')
    via_stripe.others = [({'id': 'sub_x', 'customer': 'cus_a', 'status': 'canceled'}, []),
                         ({'id': 'sub_y', 'customer': 'cus_a', 'status': 'incomplete_expired'}, month(1))]
    assert via_stripe.stop('canceled', paid_days_ago=40) == 200
    assert via_stripe.membership() == (None, None, False)
    assert MembershipEnding.objects.get().subscription_id == 'sub_a'


# ── Stripe: events that give ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('event', ['invoice.paid', 'checkout.session.completed', 'customer.subscription.created'])
def test_an_event_that_starts_something_never_ends_anything(via_stripe, event):
    via_stripe.start('evt-0')
    via_stripe.status = 'canceled'
    with patch.object(PayPalService, 'find_replacement') as search:
        assert via_stripe.send(event, 'evt-1') == 200
    assert not search.called
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert told(via_stripe.user) == []


@pytest.mark.parametrize('event, welcomed', [('invoice.paid', 0), ('customer.subscription.created', 1)])
def test_time_that_was_paid_for_is_given_although_the_subscription_has_stopped(via_stripe, event, welcomed):
    via_stripe.status, via_stripe.paid = 'canceled', timezone.now() - timedelta(days=2)
    assert via_stripe.send(event, 'evt-1') == 200
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert days_left(via_stripe.user) == 27
    assert EmailLog.objects.filter(user=via_stripe.user).count() == welcomed


def test_an_old_invoice_paid_late_gives_nothing(via_stripe):
    via_stripe.status = 'canceled'
    assert via_stripe.send('invoice.paid', 'evt-1') == 200
    assert via_stripe.membership() == (None, None, False)
    assert not EmailLog.objects.filter(user=via_stripe.user).exists()


@pytest.mark.parametrize('event', ['customer.subscription.updated', 'customer.subscription.deleted'])
def test_an_event_that_starts_nothing_gives_nothing(via_stripe, event):
    """Staff ended this one with time left. A late event about the same subscription must not bring it back."""
    via_stripe.status, via_stripe.paid = 'canceled', timezone.now() - timedelta(days=2)
    assert via_stripe.send(event, 'evt-1') == 200
    assert via_stripe.membership() == (None, None, False)


def test_paid_time_for_a_product_we_do_not_know_stays_visible(via_stripe):
    via_stripe.status, via_stripe.paid = 'canceled', timezone.now()
    with patch.object(SubscriptionService, 'get_tier_from_product_id', return_value=None):
        assert via_stripe.send('invoice.paid', 'evt-1') == 503
    assert open_reason('evt-1') == 'the Stripe product is not one of ours'


def test_a_renewal_that_was_paid_confirms_and_sends_nothing(via_stripe):
    via_stripe.start('evt-0')
    assert via_stripe.send('invoice.paid', 'evt-1') == 200
    assert via_stripe.membership() == ('backer', 'stripe', True)
    assert told(via_stripe.user) == []


def test_stripe_events_leave_a_paypal_member_alone(via_stripe):
    user = via_stripe.user
    user.refresh_from_db()
    SubscriptionService.activate_subscription(user, 'patron', 'paypal', paypal_subscription_id='I-A')
    with patch('users.services.stripe_evidence.stripe_list', side_effect=AssertionError):      # nor is Stripe asked
        for n, event in enumerate(['invoice.paid', 'customer.subscription.deleted']):
            via_stripe.status, via_stripe.paid = 'canceled', timezone.now()
            assert via_stripe.send(event, f'evt-{n}') == 200
    assert via_stripe.membership() == ('patron', 'paypal', True)


RETRYING, GIVEN_UP = (1, 1792500000), (4, None)


@pytest.mark.parametrize('attempt, status, now, message', [
    (RETRYING, 'past_due', {}, 'payment_failed'),
    (GIVEN_UP, 'past_due', {}, 'payment_failed_final'),
    ((1, None), 'past_due', {}, 'payment_failed'),                               # Stripe can fill in the date later
    (RETRYING, 'past_due', {'gifted_tier': 'backer'}, 'payment_failed'),
    (GIVEN_UP, 'past_due', {'gifted_tier': 'backer'}, None),                     # the gift stays, whatever happens
    (RETRYING, 'canceled', {}, None),                                            # nobody is trying again
    (GIVEN_UP, 'canceled', {}, None),                                            # the farewell follows
    (RETRYING, 'past_due', {'premium_tier': None, 'subscription_provider': None}, None),    # already over
    (RETRYING, 'past_due', {'premium_tier': None}, None),
    (RETRYING, 'past_due', {'subscription_provider': 'paypal'}, None),           # somebody else collects now
])
def test_a_failed_payment_is_only_announced_while_it_matters(via_stripe, attempt, status, now, message):
    """The emails say that access goes on and the payment is tried again, or that access is at risk."""
    via_stripe.start('evt-0')
    CustomUser.objects.filter(pk=via_stripe.user.pk).update(**now)
    via_stripe.status = status
    via_stripe.others = [({'id': 'sub_b', 'customer': 'cus_a', 'status': 'active'}, [])]     # not what this bill is for
    bill = {'id': 'in_1', 'object': 'invoice', 'customer': 'cus_a', 'attempt_count': attempt[0],
            'next_payment_attempt': attempt[1], 'parent': {'subscription_details': {'subscription': 'sub_a'}}}
    with patch('stripe.billing_portal.Session.create', side_effect=stripe.APIConnectionError('x')):
        assert via_stripe.send('invoice.payment_failed', 'evt-f', bill) == 200
    assert told(via_stripe.user) == ([message] if message else [])
    assert Notification.objects.filter(recipient=via_stripe.user).count() == bool(message)


# ── PayPal ───────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('event, answer', [('suspended', 200), ('expired', 200), ('cancelled', 503)])
def test_an_active_paypal_member_is_never_ended_however_long_the_payment_fails(paypal, event, answer):
    paypal.start('evt-0')
    details = paypal.read('I-A') | {'billing_info': {
        'failed_payments_count': 3, 'outstanding_balance': {'value': '5.00'},
        'last_payment': {'time': (timezone.now() - timedelta(days=90)).isoformat()}}}
    assert access_rule.judge_paypal(details, timezone.now()).answer == 'end', 'or this proves nothing'
    with patch.object(PayPalService, 'get_subscription_details', return_value=details):
        assert paypal.send(paypal.stopped_by[event], 'evt-1') == answer
    assert paypal.membership() == ('backer', 'paypal', True)
    assert paypal.user.paypal_cancel_at is None and told(paypal.user) == []


@pytest.mark.parametrize('status', ['cancelled', 'suspended', 'expired'])
@pytest.mark.parametrize('answer', ['gone', 'no payment date'])
def test_a_paypal_answer_that_settles_nothing_keeps_access(paypal, status, answer):
    paypal.start('evt-0')
    with patch.object(PayPalService, '_read_now',
                      return_value=None if answer == 'gone' else {'id': 'I-A', 'status': status.upper()}):
        assert paypal.send(paypal.stopped_by[status], 'evt-1') == 503
    assert paypal.membership() == ('backer', 'paypal', True)
    assert paypal.user.paypal_cancel_at is None, 'and no date is made up'
    assert open_reason('evt-1') == ('PayPal says it has no such subscription' if answer == 'gone'
                                    else f'PayPal says {status.upper()}, with no usable payment date')


@pytest.mark.parametrize('status, ends', [('cancelled', False), ('suspended', False), ('expired', True)])
def test_the_last_day_is_only_rounded_off_when_paypal_says_expired(paypal, status, ends):
    """Our date and PayPal's can differ by a day or two. That is no reason to end anybody else early."""
    paypal.start('evt-0')
    paypal.status = status
    tomorrow = access_rule.Verdict(access_rule.KEEP, 'paid_time_left', timezone.now() + timedelta(days=1))
    with patch('users.services.paypal_service.judge_paypal', return_value=tomorrow):
        assert paypal.send(paypal.stopped_by[status], 'evt-end') == 200
    assert paypal.membership() == ((None, None, False) if ends else ('backer', 'paypal', True))


def test_a_yearly_paypal_member_who_stops_keeps_the_year(paypal):
    paypal.start('evt-0')
    paypal.interval = 'yearly'
    assert paypal.stop('cancelled', paid_days_ago=100) == 200
    assert 262 <= days_left(paypal.user) <= 266


def pay(paypal, event_id='evt-pay'):
    return paypal.send('PAYMENT.SALE.COMPLETED', event_id, {'id': 'S-1', 'billing_agreement_id': 'I-A'})


@pytest.fixture
def suspended(paypal):
    """Ended by a suspension, so no longer linked to the subscription."""
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=40)
    assert paypal.membership() == (None, None, False)
    return paypal


def test_a_payment_after_the_ending_finds_the_member_and_gives_access_if_it_goes_on(suspended):
    suspended.status, suspended.paid = 'active', timezone.now()
    before = told(suspended.user)

    assert pay(suspended) == 200

    assert suspended.membership() == ('backer', 'paypal', True)
    assert (suspended.user.paypal_subscription_id, suspended.user.paypal_cancel_at) == ('I-A', None)
    assert told(suspended.user) == before
    assert EmailLog.objects.filter(email_type='subscription_welcome').count() == 1, 'they know us already'
    assert SubscriptionPeriod.objects.count() == 2


@pytest.mark.parametrize('status', ['suspended', 'expired', 'cancelled'])
def test_a_payment_on_a_subscription_paypal_has_stopped_is_left_to_staff(suspended, status):
    PaymentEvent.objects.update(completed_at=timezone.now() - timedelta(days=40))
    suspended.status, suspended.paid = status, timezone.now()
    assert pay(suspended) == 503
    assert suspended.membership() == (None, None, False)
    assert open_reason('evt-pay') == 'a payment for a subscription that PayPal has stopped'
    assert PaymentEvent.objects.get(event_id='evt-pay').user == suspended.user


def test_a_debt_paid_after_the_stop_gives_nothing_when_they_cancel_next(suspended):
    """PayPal sends the payment again, and by then the subscription is cancelled. That proves no more than before."""
    PaymentEvent.objects.update(completed_at=timezone.now() - timedelta(days=40))
    suspended.paid = timezone.now()
    assert pay(suspended) == 503
    suspended.status = 'cancelled'
    assert pay(suspended) == 503
    assert suspended.membership() == (None, None, False) and told(suspended.user) == ['subscription_cancelled']


def test_cancelling_does_not_settle_a_payment_that_staff_have_to_look_at(paypal):
    """The date they were promised stays, until staff have decided what the payment after it was for."""
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=10)
    shown = date_shown(paypal.user)
    paypal.paid = timezone.now()
    assert pay(paypal) == 503

    paypal.status = 'cancelled'
    assert paypal.send('BILLING.SUBSCRIPTION.CANCELLED', 'evt-cancelled') == 503

    assert paypal.membership() == ('backer', 'paypal', True) and date_shown(paypal.user) == shown
    assert open_reason('evt-cancelled') == open_reason('evt-pay') == 'a payment for a subscription that PayPal has stopped'


def test_a_stop_that_was_never_settled_does_not_take_a_later_payment_for_paid_time(paypal):
    """PayPal could not be read when the stop came in, so there is no date yet to compare that payment with."""
    paypal.start('evt-0')
    paypal.error = requests.ConnectionError()
    assert paypal.stop('suspended', paid_days_ago=10) == 503
    paypal.error, paypal.paid = None, timezone.now()

    paypal.status = 'cancelled'
    assert paypal.send('BILLING.SUBSCRIPTION.CANCELLED', 'evt-cancelled') == 503

    assert paypal.membership() == ('backer', 'paypal', True) and date_shown(paypal.user) is None
    assert open_reason('evt-cancelled') == 'a payment for a subscription that PayPal has stopped'


def test_cancelling_after_a_renewed_subscription_shows_the_paid_time(paypal):
    """Suspended once, and going on since. That old stop says nothing about the payments after it."""
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=10)
    paypal.status, paypal.paid = 'active', timezone.now()
    assert pay(paypal) == 200 and date_shown(paypal.user) is None
    paypal.status = 'cancelled'
    assert paypal.send('BILLING.SUBSCRIPTION.CANCELLED', 'evt-cancelled') == 200
    assert days_left(paypal.user) >= 27


CANCELLED = 'BILLING.SUBSCRIPTION.CANCELLED'


def age(days):
    """Every event so far came in this much earlier."""
    PaymentEvent.objects.update(received_at=F('received_at') - timedelta(days=days),
                                completed_at=F('completed_at') - timedelta(days=days))


@pytest.mark.parametrize('overlap', [False, True], ids=['the stop failed once', 'both at once'])
def test_paying_and_cancelling_at_once_shows_the_paid_time(paypal, overlap):
    """The payment came before the stop, so neither event may keep the other one open."""
    paypal.start('evt-0')
    age(30)
    paypal.status, paypal.paid = 'cancelled', timezone.now() - timedelta(minutes=2)
    if overlap:
        read, answers = paypal.read, []

        def paid_meanwhile(sub_id):
            if not answers:
                answers.append(None)
                answers[0] = pay(paypal)
            return read(sub_id)
        with patch.object(PayPalService, 'get_subscription_details', side_effect=paid_meanwhile):
            paypal.send(CANCELLED, 'evt-cancelled')
        assert answers == [200]
    else:
        paypal.error = requests.ConnectionError()
        assert paypal.send(CANCELLED, 'evt-cancelled') == 503
        paypal.error = None
        assert pay(paypal) == 200

    assert paypal.send(CANCELLED, 'evt-cancelled') == 200
    assert paypal.membership() == ('backer', 'paypal', True) and days_left(paypal.user) >= 27
    assert told(paypal.user) == [] and not PaymentEvent.objects.filter(completed_at=None).exists()


@pytest.mark.parametrize('paid_days_ago', [10, 40], ids=['with a date shown', 'after the ending'])
def test_an_old_unclear_payment_does_not_hold_up_a_later_cancellation(paypal, paid_days_ago):
    """Restarted at PayPal, and paid for since. Staff never closed the old event."""
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=paid_days_ago)
    paypal.paid = timezone.now()
    assert pay(paypal) == 503
    age(5)
    paypal.status = 'active'
    assert paypal.start('evt-again') == 200
    age(60)
    paypal.paid = timezone.now()
    assert pay(paypal, 'evt-renewal') == 200

    paypal.status = 'cancelled'
    assert paypal.send(CANCELLED, 'evt-cancelled') == 200
    assert days_left(paypal.user) >= 27


@pytest.mark.parametrize('closed', [True, False], ids=['event closed', 'event left open'])
def test_a_payment_that_staff_accepted_does_not_hold_up_the_next_cancellation(paypal, closed):
    """They set the date themselves and closed the event, as the guide for open events says."""
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=10)
    age(5)
    paypal.paid = timezone.now()
    assert pay(paypal) == 503
    accepted = timezone.now() + timedelta(days=31)
    CustomUser.objects.filter(pk=paypal.user.pk).update(paypal_cancel_at=accepted)
    if closed:
        PaymentEvent.objects.filter(event_id='evt-pay').update(completed_at=timezone.now(), result=PaymentEvent.CLOSED)
    else:
        assert pay(paypal) == 200, 'the next try settles it'

    paypal.status = 'cancelled'
    assert paypal.send(CANCELLED, 'evt-cancelled') == 200
    assert paypal.membership() == ('backer', 'paypal', True) and days_left(paypal.user) >= 27


def test_a_cancellation_waits_for_an_open_payment_when_no_date_is_shown(paypal):
    paypal.start('evt-0')
    age(30)
    paypal.status, paypal.paid = 'cancelled', timezone.now()
    PaymentEvent.objects.create(provider='paypal', event_id='evt-pay', event_type='PAYMENT.SALE.COMPLETED',
                                subscription_id='I-A', user=paypal.user)
    assert paypal.send(CANCELLED, 'evt-cancelled') == 503
    assert date_shown(paypal.user) is None
    assert pay(paypal) == paypal.send(CANCELLED, 'evt-cancelled') == 200
    assert days_left(paypal.user) >= 27


def test_a_payment_before_the_activation_waits_for_it_when_already_cancelled(paypal):
    """The payment gives nothing by itself, and while it is open it does not hold up the first start."""
    paypal.status, paypal.paid = 'cancelled', timezone.now()
    assert paypal.send(CANCELLED, 'evt-cancelled') == 200
    assert pay(paypal) == 503
    assert paypal.membership() == (None, None, False)

    assert paypal.start('evt-0') == pay(paypal) == 200
    assert paypal.membership() == ('backer', 'paypal', True) and days_left(paypal.user) >= 27


@pytest.mark.parametrize('answer', [
    {'status': 'APPROVAL_PENDING'}, {'status': 'SUSPENDED', 'billing_info': {}}], ids=['odd status', 'no payment date'])
def test_a_payment_stays_open_when_paypals_answer_does_not_explain_it(paypal, answer):
    """We heard of a stop before, so PayPal is asked about this payment."""
    paypal.start('evt-0')
    assert paypal.send('BILLING.SUBSCRIPTION.SUSPENDED', 'evt-late') == 200
    paypal.paid, read = timezone.now(), paypal.read
    with patch.object(PayPalService, 'get_subscription_details', side_effect=lambda sub_id: read(sub_id) | answer):
        assert pay(paypal) == 503
    assert open_reason('evt-pay') == 'a payment for a subscription that PayPal has stopped'
    assert paypal.membership() == ('backer', 'paypal', True)


def test_cancelling_before_the_first_payment_and_the_activation_are_handled(paypal):
    paypal.status = 'cancelled'
    assert paypal.send(CANCELLED, 'evt-cancelled') == 200
    paypal.paid = timezone.now()
    assert paypal.start('evt-0') == pay(paypal) == paypal.send(CANCELLED, 'evt-again') == 200
    assert paypal.membership() == ('backer', 'paypal', True) and days_left(paypal.user) >= 27


def test_a_stop_that_was_out_of_date_is_not_held_against_a_later_payment(paypal):
    """It came in after the restart, so it was ignored. Later they pay and cancel at once."""
    paypal.start('evt-0')
    assert paypal.send('BILLING.SUBSCRIPTION.SUSPENDED', 'evt-late') == 200
    assert PaymentEvent.objects.get(event_id='evt-late').result == 'ignored'
    age(20)
    paypal.status, paypal.paid = 'cancelled', timezone.now() - timedelta(minutes=2)
    paypal.error = requests.ConnectionError()
    assert paypal.send(CANCELLED, 'evt-cancelled') == 503
    paypal.error = None
    assert pay(paypal) == paypal.send(CANCELLED, 'evt-cancelled') == 200
    assert days_left(paypal.user) >= 27


@pytest.mark.parametrize('order', ['stop first', 'payment first'])
def test_a_debt_gives_no_date_to_a_membership_that_staff_settle(paypal, monkeypatch, order):
    """Their stop was handled without saving a date, so there is none to compare the payment with."""
    paypal.start('evt-0')
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    paypal.stop('suspended', paid_days_ago=40)
    age(10)
    paypal.paid = timezone.now()
    if order == 'payment first':
        assert pay(paypal) == 503
    paypal.status = 'cancelled'
    assert paypal.send(CANCELLED, 'evt-cancelled') == 503
    assert pay(paypal) == 503
    assert paypal.membership() == ('backer', 'paypal', True) and date_shown(paypal.user) is None


def test_cancelling_after_a_suspension_changes_nothing(paypal):
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=10)
    shown = date_shown(paypal.user)
    paypal.status = 'cancelled'
    assert paypal.send('BILLING.SUBSCRIPTION.CANCELLED', 'evt-cancelled') == 200
    assert paypal.membership() == ('backer', 'paypal', True) and date_shown(paypal.user) == shown


def test_a_payment_for_a_plan_we_do_not_know_stays_visible(suspended):
    suspended.status, suspended.interval = 'active', None
    assert pay(suspended) == 503
    assert open_reason('evt-pay') == 'the plan is not one of ours'


def test_paid_time_is_given_when_the_subscription_stopped_before_its_start_was_handled(paypal):
    paypal.status, paypal.paid = 'suspended', timezone.now() - timedelta(days=2)
    assert paypal.start() == 200
    assert paypal.membership() == ('backer', 'paypal', True)
    assert 24 <= days_left(paypal.user) <= 29


def test_a_payment_while_the_end_date_is_still_to_come(paypal):
    paypal.start('evt-0')
    paypal.stop('cancelled', paid_days_ago=10)
    shown = date_shown(paypal.user)
    assert shown

    PaymentEvent.objects.update(completed_at=timezone.now() - timedelta(days=10))
    assert pay(paypal, 'evt-late') == 200, 'the payment that this date rests on'
    assert date_shown(paypal.user) == shown
    assert told(paypal.user) == [], 'the email about a payment announces the next one, and there is none'

    paypal.paid = timezone.now()
    assert pay(paypal, 'evt-new') == 503, 'a new one, and PayPal does not say what for'
    assert paypal.membership() == ('backer', 'paypal', True)
    assert date_shown(paypal.user) == shown

    paypal.status = 'active'
    assert pay(paypal, 'evt-new') == 200
    assert paypal.membership() == ('backer', 'paypal', True)
    assert date_shown(paypal.user) is None, 'it goes on'


def test_a_payment_is_looked_at_when_a_date_is_shown_without_an_event_about_the_stop(paypal):
    """Cancelled before the activation was handled, or before we kept these events."""
    paypal.status, paypal.paid = 'cancelled', timezone.now() - timedelta(days=10)
    paypal.start('evt-0')
    assert date_shown(paypal.user)

    paypal.status, paypal.paid = 'active', timezone.now()
    assert pay(paypal) == 200
    assert paypal.membership() == ('backer', 'paypal', True) and date_shown(paypal.user) is None


def test_a_payment_is_looked_at_when_paypal_stopped_before_and_we_have_no_date(paypal, monkeypatch):
    """For one that staff settle, no date is saved. Neither is one while the event about the stop is still open."""
    paypal.start('evt-0')
    monkeypatch.setattr('users.services.subscription_service.SETTLED_BY_STAFF_BEFORE', timezone.now())
    paypal.stop('suspended', paid_days_ago=40)
    PaymentEvent.objects.update(completed_at=timezone.now() - timedelta(days=10))
    assert paypal.membership() == ('backer', 'paypal', True) and date_shown(paypal.user) is None

    paypal.paid = timezone.now()
    assert pay(paypal) == 503
    assert open_reason('evt-pay') == 'a payment for a subscription that PayPal has stopped'
    assert told(paypal.user) == []

    paypal.status = 'active'
    assert pay(paypal) == 200
    assert paypal.membership() == ('backer', 'paypal', True) and told(paypal.user) == ['payment_succeeded']


def test_a_payment_does_not_replace_a_stripe_membership_and_is_remembered(paypal, via_stripe):
    """PayPal goes on charging for a subscription they left behind."""
    both_of_one_member(paypal, via_stripe)
    PaymentEvent.objects.update(unlinked_subscription_id='')
    paypal.paid = timezone.now()

    assert pay(paypal) == 200

    assert paypal.membership() == ('backer', 'stripe', True)
    event = PaymentEvent.objects.get(event_id='evt-pay')
    assert (event.result, event.unlinked_subscription_id) == ('ignored', 'I-A')


def test_a_payment_for_nobody_we_know_changes_nothing(paypal):
    assert pay(paypal) == 200
    assert PaymentEvent.objects.get().result == 'ignored' and paypal.asked == 0


# ── one ends, the other still covers them ────────────────────────────────────────────────────────────────

def both_of_one_member(paypal, via_stripe):
    """PayPal first, then Stripe. Both belong to the PayPal member."""
    CustomUser.objects.filter(pk=via_stripe.user.pk).update(stripe_customer_id=None)
    CustomUser.objects.filter(pk=paypal.user.pk).update(stripe_customer_id='cus_a')
    paypal.start('evt-p')
    via_stripe.start('evt-s')


@pytest.mark.parametrize('status', ['cancelled', 'suspended'])
def test_paid_time_at_paypal_takes_over_when_stripe_ends(paypal, via_stripe, status):
    both_of_one_member(paypal, via_stripe)
    paypal.paid = timezone.now() - timedelta(days=5)
    assert pay(paypal) == 200
    paypal.status = status

    assert via_stripe.stop('canceled', paid_days_ago=40) == 200

    assert paypal.membership() == ('backer', 'paypal', True)
    assert paypal.user.paypal_subscription_id == 'I-A' and paypal.user.paypal_cancel_at
    assert told(paypal.user) == [] and not MembershipEnding.objects.exists()


@pytest.mark.parametrize('heard', ['both', 'only the stop', 'only the payment', 'nothing'])
def test_a_debt_paid_at_paypal_does_not_take_over_when_stripe_ends(paypal, via_stripe, heard):
    """It came after the stop, so nobody knows what it was for. The ending waits, and staff see why."""
    both_of_one_member(paypal, via_stripe)
    if heard in ('both', 'only the stop'):
        assert paypal.stop('suspended', paid_days_ago=40, event_id='evt-stop') == 200
    paypal.status, paypal.paid = 'suspended', timezone.now()
    if heard in ('both', 'only the payment'):
        assert pay(paypal) == 503
        paypal.error = requests.ConnectionError()
        assert pay(paypal) == 503, 'and the reason we noted for it changes'
        paypal.error = None

    assert via_stripe.stop('canceled', paid_days_ago=40) == 503
    assert pay(paypal) == 503, 'PayPal sends it again'

    assert paypal.membership() == ('backer', 'stripe', True)
    assert paypal.user.paypal_subscription_id is None
    assert open_reason('evt-end') == open_reason('evt-pay') == 'a payment for a subscription that PayPal has stopped'
    assert told(paypal.user) == [] and not MembershipEnding.objects.exists()


@pytest.mark.parametrize('waiting', [False, True], ids=['after an ending', 'while a Stripe ending waits'])
def test_a_second_start_that_has_stopped_again_does_not_settle_an_unclear_payment(paypal, via_stripe, waiting):
    if waiting:
        both_of_one_member(paypal, via_stripe)
    else:
        paypal.start('evt-0')
        paypal.stop('suspended', paid_days_ago=40, event_id='evt-stop')
    age(40)
    paypal.status, paypal.paid = 'suspended', timezone.now()
    assert pay(paypal) == 503
    if waiting:
        assert via_stripe.stop('canceled', paid_days_ago=40) == 503
    before = paypal.membership()

    paypal.status = 'cancelled'
    assert paypal.start('evt-again') == 503
    assert pay(paypal) == 503

    assert paypal.membership() == before == (('backer', 'stripe', True) if waiting else (None, None, False))
    assert open_reason('evt-again') == 'a payment for a subscription that PayPal has stopped'


def test_a_payment_that_staff_closed_does_not_take_over_by_itself(paypal, via_stripe):
    both_of_one_member(paypal, via_stripe)
    paypal.status, paypal.paid = 'suspended', timezone.now()
    assert pay(paypal) == 503
    PaymentEvent.objects.filter(event_id='evt-pay').update(completed_at=timezone.now(), result=PaymentEvent.CLOSED)
    assert via_stripe.stop('canceled', paid_days_ago=40) == 503
    assert paypal.membership() == ('backer', 'stripe', True)


def test_a_payment_we_could_not_trace_to_anybody_does_not_take_over(paypal, via_stripe):
    """No event of that subscription names the member, so nobody looked at what PayPal said about it."""
    both_of_one_member(paypal, via_stripe)
    PaymentEvent.objects.filter(provider='paypal').delete()
    paypal.status, paypal.paid = 'suspended', timezone.now()
    assert pay(paypal) == 200 and PaymentEvent.objects.get(event_id='evt-pay').user is None
    assert via_stripe.stop('canceled', paid_days_ago=40) == 503
    assert paypal.membership() == ('backer', 'stripe', True)


def test_an_unclear_payment_after_one_that_was_settled_does_not_take_over(paypal, via_stripe):
    both_of_one_member(paypal, via_stripe)
    paypal.paid = timezone.now() - timedelta(days=5)
    assert pay(paypal) == 200
    paypal.status = 'suspended'
    assert pay(paypal, 'evt-debt') == 503
    assert via_stripe.stop('canceled', paid_days_ago=40) == 503


def test_stripe_ends_while_an_unclear_payment_is_tried_again(paypal, via_stripe):
    both_of_one_member(paypal, via_stripe)
    paypal.status, paypal.paid = 'suspended', timezone.now()
    assert pay(paypal) == 503
    read, answers = paypal.read, []

    def ended_meanwhile(sub_id):
        if not answers:
            answers.append(None)
            answers[0] = via_stripe.stop('canceled', paid_days_ago=40)
        return read(sub_id)
    with patch.object(PayPalService, 'get_subscription_details', side_effect=ended_meanwhile):
        assert pay(paypal) == 503
    assert answers == [503] and paypal.membership() == ('backer', 'stripe', True)


def test_a_subscription_that_was_restarted_takes_over_with_its_paid_time(paypal, via_stripe):
    """Suspended long ago, going on since, and cancelled when they moved to Stripe."""
    CustomUser.objects.filter(pk=via_stripe.user.pk).update(stripe_customer_id=None)
    CustomUser.objects.filter(pk=paypal.user.pk).update(stripe_customer_id='cus_a')
    paypal.start('evt-0')
    paypal.stop('suspended', paid_days_ago=10)
    age(100)
    paypal.status, paypal.paid = 'active', timezone.now() - timedelta(days=5)
    assert paypal.start('evt-again') == pay(paypal) == 200
    paypal.status = 'cancelled'
    assert paypal.send(CANCELLED, 'evt-cancelled') == 200
    via_stripe.start('evt-s')

    assert via_stripe.stop('canceled', paid_days_ago=40) == 200
    assert paypal.membership() == ('backer', 'paypal', True) and days_left(paypal.user) >= 22


@pytest.mark.parametrize('paid_days_ago, outcome', [(5, ('backer', 'paypal', True)), (40, (None, None, False))])
def test_paid_time_from_before_the_stop_takes_over_and_nothing_older(paypal, via_stripe, paid_days_ago, outcome):
    both_of_one_member(paypal, via_stripe)
    paypal.paid = timezone.now() - timedelta(days=paid_days_ago)
    assert pay(paypal) == 200
    assert paypal.stop('suspended', paid_days_ago=paid_days_ago, event_id='evt-stop') == 200
    assert via_stripe.stop('canceled', paid_days_ago=40) == 200
    assert paypal.membership() == outcome


@pytest.mark.parametrize('settled', [True, False], ids=['paid time left', 'unclear'])
def test_a_live_stripe_subscription_comes_before_a_stopped_one_at_paypal(paypal, via_stripe, settled):
    """One PayPal subscription ends and another has stopped, but they are paying through Stripe."""
    both_of_one_member(paypal, via_stripe)
    paypal.paid = timezone.now() - timedelta(days=5)
    if settled:
        assert pay(paypal) == 200
    CustomUser.objects.filter(pk=paypal.user.pk).update(subscription_provider='paypal', paypal_subscription_id='I-B')
    other = {'id': 'I-B', 'custom_id': str(paypal.user.pk)}
    read = paypal.read

    def answers(sub_id):
        paid = timezone.now() - timedelta(days=40)
        return read(sub_id) | ({'billing_info': {'last_payment': {'time': paid.isoformat()}}} if sub_id == 'I-B' else {})
    paypal.status = 'suspended'
    with patch.object(PayPalService, 'get_subscription_details', side_effect=answers):
        assert paypal.send('BILLING.SUBSCRIPTION.SUSPENDED', 'evt-b', other) == 200
    assert paypal.membership() == ('backer', 'stripe', True) and paypal.user.stripe_access_until is None


@pytest.mark.parametrize('status', ['active', 'trialing', 'past_due'])
def test_an_event_about_a_cancelled_subscription_does_not_hide_the_one_that_goes_on(via_stripe, status):
    """The cancelled one has the later date. It must not become the end of their access. While our copy does not
    know the other one, the event stays open."""
    via_stripe.start('evt-0')
    via_stripe.others = [({'id': 'sub_b', 'customer': 'cus_a', 'status': status}, month(20))]
    assert via_stripe.stop('canceled', paid_days_ago=1, event_id='evt-1') == 503
    assert via_stripe.membership() == ('backer', 'stripe', True) and date_shown(via_stripe.user) is None

    Subscription.objects.create(id='sub_b', customer_id='cus_a', livemode=False, stripe_data={'status': status})
    assert via_stripe.stop('canceled', paid_days_ago=1, event_id='evt-1') == 200
    assert via_stripe.membership() == ('backer', 'stripe', True) and date_shown(via_stripe.user) is None


@pytest.mark.parametrize('status', ['active', 'trialing', 'past_due'])
def test_with_two_subscriptions_at_each_provider_the_live_one_takes_over(paypal, via_stripe, status):
    """Their PayPal one ends. Left are another at PayPal that stopped with paid time, one like that at Stripe, and
    one at Stripe that goes on."""
    both_of_one_member(paypal, via_stripe)
    via_stripe.status, via_stripe.paid = 'canceled', timezone.now() - timedelta(days=1)
    via_stripe.others = [({'id': 'sub_b', 'customer': 'cus_a', 'status': status}, month(20))]
    paypal.paid = timezone.now()
    assert pay(paypal) == 200
    CustomUser.objects.filter(pk=paypal.user.pk).update(subscription_provider='paypal', paypal_subscription_id='I-B')
    read = paypal.read

    def answers(sub_id):
        paid = timezone.now() - timedelta(days=40)
        return read(sub_id) | ({'billing_info': {'last_payment': {'time': paid.isoformat()}}} if sub_id == 'I-B' else {})
    paypal.status = 'suspended'
    with patch.object(PayPalService, 'get_subscription_details', side_effect=answers):
        assert paypal.send('BILLING.SUBSCRIPTION.SUSPENDED', 'evt-b',
                           {'id': 'I-B', 'custom_id': str(paypal.user.pk)}) == 200
    assert paypal.membership() == ('backer', 'stripe', True)
    assert paypal.user.stripe_access_until is None and not MembershipEnding.objects.exists()


@pytest.mark.parametrize('stripe_status, customer, paid, outcome', [
    ('active', 'cus_a', 5, 'goes on'),
    ('canceled', 'cus_a', 5, 'until a date'),
    ('canceled', 'cus_a', 50, 'ends'),
    ('active', 'cus_b', 5, 'staff'),            # not the customer we can follow
    ('paused', 'cus_a', 5, 'staff'),            # no policy for that
    ('incomplete', 'cus_a', 5, 'ends'),         # never a membership
])
def test_stripe_takes_over_when_paypal_ends(paypal, via_stripe, stripe_status, customer, paid, outcome):
    user = paypal.user
    CustomUser.objects.filter(pk=via_stripe.user.pk).update(stripe_customer_id=None)
    CustomUser.objects.filter(pk=user.pk).update(stripe_customer_id='cus_a')
    Customer.objects.create(id='cus_b', livemode=False, subscriber=user)
    paypal.start('evt-p')
    via_stripe.status = 'incomplete'
    via_stripe.others = [({'id': 'sub_z', 'customer': customer, 'status': stripe_status}, month(paid))]

    answer = paypal.stop('suspended', paid_days_ago=40)

    assert answer == (503 if outcome == 'staff' else 200)
    assert paypal.membership() == {'ends': (None, None, False), 'staff': ('backer', 'paypal', True)}.get(
        outcome, ('backer', 'stripe', True))
    assert bool(paypal.user.stripe_access_until) is (outcome == 'until a date')
    assert MembershipEnding.objects.exists() is (outcome == 'ends')


# ── what the page says when they cancel ──────────────────────────────────────────────────────────────────

def test_cancelling_promises_the_time_that_was_paid_for(paypal, client):
    paypal.start('evt-0')
    client.force_login(CustomUser.objects.get(pk=paypal.user.pk))
    with patch.object(PayPalService, 'cancel_subscription', return_value=True):
        response = client.post(reverse('paypal_cancel_subscription'))
    (message,) = get_messages(response.wsgi_request)
    assert 'the time you have already paid for' in str(message)
