"""The access rule (`users/services/access_rule.py`): what a member paid for, and whether it still covers them.

Pure decisions, so no database and no providers. Payloads are in the shape the providers send, at the versions
we use. The cases that matter most are the ones that must answer UNKNOWN, because whoever acts on a verdict
leaves those members alone.
"""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from users.constants import LEGACY_PLAN_ADOPTION, PAYPAL_LADDER_PLANS, PAYPAL_PLAN_CYCLE, PAYPAL_PLAN_TO_TIER
from users.services.access_rule import (
    END, KEEP, PAYPAL_RECOVERY_WINDOW, UNKNOWN, Verdict, best_verdict, judge_paypal, judge_stripe, moment,
    paypal_paid_through, stripe_paid_through,
)

NOW = datetime(2026, 12, 13, 12, tzinfo=dt_timezone.utc)
MONTHLY = PAYPAL_LADDER_PLANS['live']['backer']['monthly']
YEARLY = PAYPAL_LADDER_PLANS['live']['backer']['yearly']


def days(n):
    return NOW + timedelta(days=n)


def iso(when):
    return when.strftime('%Y-%m-%dT%H:%M:%SZ')


def line(end, amount=400, start=None):
    period = {'end': int(end.timestamp())}
    return {'amount': amount, 'period': period | ({'start': int(start.timestamp())} if start else {})}


def invoice(*lines, has_more=False):
    return {'lines': {'data': list(lines), 'has_more': has_more}}


def paypal(status='ACTIVE', paid=-10, plan=MONTHLY, start_time=None, **info):
    if paid is not None:
        when = paid if isinstance(paid, datetime) else days(paid)
        info['last_payment'] = {'time': iso(when)}
    return {'status': status, 'plan_id': plan, 'start_time': start_time, 'billing_info': info}


# ── timestamps ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('value', [None, '', 0, True, 'soon', '2026-13-45T00:00:00Z', 1e20, [], {}])
def test_an_unusable_timestamp_is_none_and_never_an_error(value):
    assert moment(value) is None


def test_both_providers_timestamps_are_read():
    assert moment(int(NOW.timestamp())) == NOW
    assert moment(iso(NOW)) == NOW
    assert moment('2026-12-13T12:00:00') == NOW, 'a time with no zone is UTC'


# ── Stripe: the paid-through date ────────────────────────────────────────────────────────────────────────

def test_the_latest_paid_period_wins_whatever_the_order():
    assert stripe_paid_through([invoice(line(days(5))), invoice(line(days(-25)))]) == days(5)


def test_a_credit_for_time_given_back_covers_nothing():
    """A plan change puts a negative line on the invoice for the unused rest of the old plan."""
    assert stripe_paid_through([invoice(line(days(300), amount=-3000), line(days(20)))]) == days(20)


@pytest.mark.parametrize('lines, expected', [
    # a year, changed to monthly after 60 days: the rest of the year was given back
    ([line(days(305), start=days(-60)), line(days(305), -3000, days(0)), line(days(30), start=days(0))], 30),
    # the same, and then the monthly plan is not paid any more
    ([line(days(305), start=days(-60)), line(days(305), -3000, days(-5))], -5),
    # a higher tier halfway through the month: the new line covers the very time that was given back
    ([line(days(15), start=days(-15)), line(days(15), -200, days(0)), line(days(15), 400, days(0))], 15),
    # a credit for another period says nothing about this one
    ([line(days(20), start=days(-10)), line(days(5), -200, days(-5))], 20),
    # without its start a credit cannot be placed, and access is kept
    ([line(days(20), start=days(-10)), line(days(20), -200)], 20),
])
def test_paid_time_ends_where_a_credit_for_it_begins(lines, expected):
    assert stripe_paid_through([invoice(one) for one in lines]) == days(expected)
    assert stripe_paid_through([invoice(*reversed(lines))]) == days(expected)


def test_a_line_list_that_was_cut_short_gives_no_date():
    assert stripe_paid_through([invoice(line(days(5)), has_more=True)]) is None


@pytest.mark.parametrize('invoices', [None, [], [{}], [{'lines': None}], [invoice({'amount': 4, 'period': None})]])
def test_no_usable_invoice_gives_no_date(invoices):
    assert stripe_paid_through(invoices) is None


# ── Stripe: the verdict ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('status', ['active', 'trialing'])
def test_a_subscription_stripe_is_collecting_keeps_access(status):
    assert judge_stripe({'status': status}, None, NOW) == Verdict(KEEP, 'paying')


@pytest.mark.parametrize('status', ['canceled', 'unpaid'])
def test_once_stripe_stops_access_lasts_exactly_as_long_as_the_paid_time(status):
    assert judge_stripe({'status': status}, [invoice(line(days(3)))], NOW) == Verdict(KEEP, 'paid_time_left', days(3))
    assert judge_stripe({'status': status}, [invoice(line(days(-3)))], NOW) == Verdict(END, 'paid_time_over', days(-3))


def test_a_failed_renewal_ends_at_the_paid_date_not_the_billing_period_end():
    """Stripe moves the billing period forward when it ATTEMPTS a renewal. Sixteen days of it remain here, and
    none of them were paid for."""
    subscription = {'status': 'canceled', 'items': {'data': [{'current_period_end': int(days(16).timestamp())}]}}
    assert judge_stripe(subscription, [invoice(line(days(-14)))], NOW).answer == END


def test_invoices_that_were_not_read_never_end_access():
    assert judge_stripe({'status': 'canceled'}, None, NOW) == Verdict(UNKNOWN, 'no_paid_date')


@pytest.mark.parametrize('paid,reason', [(-5, 'payment_retrying'), (-31, 'retrying_for_long')])
def test_a_retrying_payment_keeps_access_and_a_long_one_is_pointed_out(paid, reason):
    """The billing period says nothing here: it moves on with every renewal that fails."""
    subscription = {'status': 'past_due', 'items': {'data': [{'current_period_start': int(days(-1).timestamp())}]}}
    assert judge_stripe(subscription, [invoice(line(days(paid)))], NOW) == Verdict(KEEP, reason, days(paid))


def test_a_retrying_payment_keeps_access_when_the_invoices_were_not_read():
    assert judge_stripe({'status': 'past_due'}, None, NOW) == Verdict(KEEP, 'payment_retrying')


@pytest.mark.parametrize('subscription', [
    {'status': 'paused'}, {'status': 'something_new'}, {}, {'status': 'active', 'pause_collection': {'behavior': 'void'}},
])
def test_a_stripe_state_we_have_no_policy_for_is_unknown(subscription):
    assert judge_stripe(subscription, [invoice(line(days(-90)))], NOW).answer == UNKNOWN


# ── PayPal: the paid-through date ────────────────────────────────────────────────────────────────────────

def utc(year, month, day):
    return datetime(year, month, day, 10, tzinfo=dt_timezone.utc)


@pytest.mark.parametrize('plan,paid,expected', [
    (MONTHLY, utc(2026, 11, 15), utc(2026, 12, 15)),
    (YEARLY, utc(2026, 11, 15), utc(2027, 11, 15)),
    (MONTHLY, utc(2027, 1, 31), utc(2027, 2, 28)),
    (YEARLY, utc(2028, 2, 29), utc(2029, 2, 28)),
])
def test_one_payment_covers_one_billing_cycle(plan, paid, expected):
    assert paypal_paid_through(paypal(paid=paid, plan=plan)) == expected


def test_a_short_month_does_not_cost_the_next_month_its_last_days():
    """Begun on the 31st, so paid on 28 February. One month on from that is 28 March, three days short."""
    subscription = paypal(paid=utc(2027, 2, 28), start_time='2026-12-31T10:00:00Z')
    assert paypal_paid_through(subscription) == utc(2027, 3, 31)


def test_the_start_day_only_matters_for_a_payment_on_the_last_day_of_a_month():
    subscription = paypal(paid=utc(2027, 2, 10), start_time='2026-12-31T10:00:00Z')
    assert paypal_paid_through(subscription) == utc(2027, 3, 10)


@pytest.mark.parametrize('subscription', [
    {}, {'plan_id': MONTHLY, 'billing_info': None}, paypal(paid=None), paypal(plan='P-SOMETHING-ELSE'),
    {'plan_id': MONTHLY, 'billing_info': {'last_payment': {'time': 'garbage'}}},
])
def test_no_payment_or_an_unknown_plan_gives_no_date(subscription):
    assert paypal_paid_through(subscription) is None


def test_every_paypal_plan_we_sell_has_a_cycle():
    assert PAYPAL_PLAN_CYCLE.keys() == PAYPAL_PLAN_TO_TIER.keys()
    for plan, (_tier, interval) in LEGACY_PLAN_ADOPTION.items():
        assert PAYPAL_PLAN_CYCLE[plan] == {'monthly': 'month', 'yearly': 'year'}[interval]


# ── PayPal: the verdict ──────────────────────────────────────────────────────────────────────────────────

def test_a_paying_paypal_member_keeps_access():
    assert judge_paypal(paypal(paid=-10), NOW).reason == 'paying'


@pytest.mark.parametrize('status', ['CANCELLED', 'SUSPENDED', 'EXPIRED'])
def test_once_paypal_stops_access_lasts_exactly_as_long_as_the_paid_time(status):
    assert judge_paypal(paypal(status, paid=-20), NOW).reason == 'paid_time_left'
    assert judge_paypal(paypal(status, paid=-40), NOW).reason == 'paid_time_over'


def test_a_cancelled_yearly_member_keeps_the_whole_year():
    """PayPal gives no next billing date here. Forty days into a paid year, eleven months are still owed."""
    verdict = judge_paypal(paypal('CANCELLED', paid=-40, plan=YEARLY), NOW)
    assert verdict.answer == KEEP and verdict.until > days(320)


def test_a_stopped_subscription_with_no_date_is_unknown():
    assert judge_paypal(paypal('CANCELLED', paid=None), NOW) == Verdict(UNKNOWN, 'no_paid_date')


FAILING = [
    {'failed_payments_count': 1},
    {'outstanding_balance': {'value': '3.99'}},
    {'last_failed_payment': {'time': iso(days(-1))}},
]


@pytest.mark.parametrize('failure', FAILING)
def test_a_failing_payment_keeps_access_until_the_window_closes(failure):
    paid = NOW - timedelta(days=37)                   # covers 6 November to 6 December
    verdict = judge_paypal(paypal(paid=paid, **failure), NOW)
    assert (verdict.answer, verdict.reason) == (KEEP, 'payment_retrying')
    assert verdict.until == paypal_paid_through(paypal(paid=paid)) + PAYPAL_RECOVERY_WINDOW

    assert judge_paypal(paypal(paid=NOW - timedelta(days=50), **failure), NOW).reason == 'recovery_window_over'


@pytest.mark.parametrize('value', ['not a number', [], {}])
def test_an_amount_that_cannot_be_read_is_no_proof_of_a_failure(value):
    verdict = judge_paypal(paypal(paid=-50, outstanding_balance={'value': value}), NOW)
    assert (verdict.answer, verdict.reason) == (UNKNOWN, 'active_but_paid_time_over')


def test_another_failure_does_not_restart_the_window():
    """The deadline is counted from what was paid for, so the same member gets the same deadline however many
    times PayPal tries and however recently."""
    paid = NOW - timedelta(days=37)
    first = judge_paypal(paypal(paid=paid, failed_payments_count=1,
                                last_failed_payment={'time': iso(days(-6))}), NOW)
    later = judge_paypal(paypal(paid=paid, failed_payments_count=2,
                                last_failed_payment={'time': iso(days(-1))}), NOW)
    assert first == later


def test_a_retry_still_to_come_after_the_window_is_unknown_not_over():
    verdict = judge_paypal(paypal(paid=-50, failed_payments_count=1, last_failed_payment={
        'time': iso(days(-1)), 'next_payment_retry_time': iso(days(2))}), NOW)
    assert (verdict.answer, verdict.reason) == (UNKNOWN, 'retrying_past_the_window')


def test_an_old_failure_before_a_later_payment_is_not_failing():
    subscription = paypal(paid=-10, failed_payments_count=0, outstanding_balance={'value': '0.0'},
                          last_failed_payment={'time': iso(days(-15))})
    assert judge_paypal(subscription, NOW).reason == 'paying'


def test_active_with_no_failure_but_long_unpaid_contradicts_itself():
    assert judge_paypal(paypal(paid=-31), NOW).reason == 'paying', 'a renewal may be a day or two late'
    assert judge_paypal(paypal(paid=-40), NOW) == Verdict(
        UNKNOWN, 'active_but_paid_time_over', paypal_paid_through(paypal(paid=-40)))


@pytest.mark.parametrize('status', [None, 'APPROVAL_PENDING', 'APPROVED', 'SOMETHING_NEW'])
def test_a_paypal_state_we_have_no_policy_for_is_unknown(status):
    assert judge_paypal(paypal(status, paid=-90), NOW).answer == UNKNOWN


def test_active_with_no_payment_is_unknown():
    assert judge_paypal(paypal(paid=None), NOW).answer == UNKNOWN


# ── several subscriptions ────────────────────────────────────────────────────────────────────────────────

def test_access_ends_only_when_every_subscription_says_so():
    over, unsure, paying = Verdict(END, 'a', days(-1)), Verdict(UNKNOWN, 'b'), Verdict(KEEP, 'c')
    assert best_verdict([over, over]).answer == END
    assert best_verdict([over, unsure]).answer == UNKNOWN
    assert best_verdict([over, unsure, paying]).answer == KEEP


def test_the_furthest_date_is_the_one_reported():
    near, far = Verdict(KEEP, 'paid_time_left', days(1)), Verdict(KEEP, 'paid_time_left', days(9))
    assert best_verdict([near, far]) == far == best_verdict([far, near])


@pytest.mark.parametrize('reason', ['paying', 'payment_retrying', 'retrying_for_long'])
def test_one_that_goes_on_comes_before_one_that_has_stopped(reason):
    """Whatever the dates say, the one that stopped is not what their access rests on."""
    goes_on, stopped = Verdict(KEEP, reason, days(1)), Verdict(KEEP, 'paid_time_left', days(300))
    assert best_verdict([stopped, goes_on]) is goes_on is best_verdict([goes_on, stopped])


def test_no_subscription_at_all_is_unknown_not_over():
    assert best_verdict([]) == Verdict(UNKNOWN, 'no_subscription_found')
