"""
PayPal Subscription Service: handles all PayPal subscription-related business logic.

This service manages:
- OAuth2 access token acquisition (cached in Redis)
- Creating PayPal subscriptions (redirecting to PayPal checkout)
- Processing PayPal webhook events
- Verifying webhook signatures
- Looking up and cancelling subscriptions
"""
import json
import logging
import requests
from datetime import datetime, timedelta
from typing import NamedTuple, Optional
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from users.constants import PAYPAL_PLANS, PAYPAL_PLAN_TO_TIER
from users.services.access_rule import (
    END, KEEP, PAYPAL_RENEWAL_MARGIN, PAYPAL_STOPPED, STRIPE_LIVE, STRIPE_NEVER_STARTED, UNKNOWN, judge_paypal,
    moment,
)
from users.services.stripe_evidence import stripe_standing
from users.services.subscription_service import (
    Ending, Replacement, SubscriptionService, Unreadable, Unsettled, after_commit,
)

logger = logging.getLogger('psn_api')

PAYPAL_TOKEN_CACHE_KEY = f'paypal_access_token:{settings.PAYPAL_MODE}'

ACTIVATED = 'BILLING.SUBSCRIPTION.ACTIVATED'
PAID = 'PAYMENT.SALE.COMPLETED'
#: PayPal has stopped collecting. Access ends only when the time that was paid for is over too.
STOPS = frozenset({'BILLING.SUBSCRIPTION.CANCELLED', 'BILLING.SUBSCRIPTION.SUSPENDED',
                   'BILLING.SUBSCRIPTION.EXPIRED'})
#: Why staff have to look at it. PayPal does not say which time such a payment is for.
PAID_AFTER_THE_STOP = 'a payment for a subscription that PayPal has stopped'


class Facts(NamedTuple):
    """What PayPal said when it was asked about an event, before anything was locked or changed."""
    out_of_date: bool = False                    # things have moved on, so the event changes nothing
    cancel_at: Optional[datetime] = None         # the subscription has stopped, and this is the end of the paid time
    ending: Optional[Ending] = None              # stopped, and the paid time is over
    replacement: Optional[Replacement] = None    # ended, but another subscription still covers the member
    plan_id: str = ''                            # a payment that gives access: what it pays for


class PayPalService:
    """Handles all PayPal subscription-related business logic."""

    @staticmethod
    def _get_access_token() -> str:
        """
        Get PayPal OAuth2 access token, cached in Redis.

        PayPal tokens are valid for ~9 hours. We cache for 8 hours
        to avoid edge cases near expiration.
        """
        cached = cache.get(PAYPAL_TOKEN_CACHE_KEY)
        if cached:
            return cached

        response = requests.post(
            f"{settings.PAYPAL_API_BASE}/v1/oauth2/token",
            auth=(settings.PAYPAL_CLIENT_ID, settings.PAYPAL_CLIENT_SECRET),
            data={'grant_type': 'client_credentials'},
            headers={'Accept': 'application/json'},
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()

        token = data['access_token']
        expires_in = data.get('expires_in', 32400)  # Default ~9 hours
        cache.set(PAYPAL_TOKEN_CACHE_KEY, token, timeout=min(expires_in - 300, 28800))
        return token

    @staticmethod
    def _api_headers() -> dict:
        """Build headers for PayPal API calls."""
        return {
            'Authorization': f'Bearer {PayPalService._get_access_token()}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }

    @staticmethod
    def get_tier_from_plan_id(plan_id: str) -> Optional[str]:
        """Map a PayPal plan ID to a premium tier name."""
        return PAYPAL_PLAN_TO_TIER.get(plan_id)

    @staticmethod
    def create_subscription(user, tier: str, return_url: str, cancel_url: str,
                            interval: str = 'monthly') -> str:
        """
        Create a PayPal subscription and return the approval URL.

        The user is redirected to this URL to complete payment on PayPal.

        Args:
            user: CustomUser instance
            tier: Subscription tier ('premium_monthly', 'supporter', etc.)
            return_url: URL PayPal redirects to after approval
            cancel_url: URL PayPal redirects to if user cancels

        Returns:
            str: PayPal approval URL for redirect

        Raises:
            ValueError: If tier is invalid or no approval URL returned
            requests.HTTPError: If PayPal API call fails
        """
        mode = 'live' if settings.PAYPAL_MODE == 'live' else 'sandbox'
        from users.constants import LADDER_SLUGS, PAYPAL_LADDER_PLANS
        if tier in LADDER_SLUGS:
            # Ladder branch: PayPal plans are per-interval, so the (slug, interval) pair picks one
            # of twelve. The legacy flat map below keeps the grandfathered tiers renewable.
            plan_id = (PAYPAL_LADDER_PLANS.get(mode, {}).get(tier) or {}).get(interval)
        else:
            plans = PAYPAL_PLANS.get(mode, {})
            plan_id = plans.get(tier) or None
        if not plan_id:
            raise ValueError(f"Invalid or unconfigured PayPal tier: {tier} ({interval})")

        payload = {
            'plan_id': plan_id,
            'subscriber': {
                'email_address': user.email,
            },
            'application_context': {
                'brand_name': 'PlatPursuit',
                'locale': 'en-US',
                'shipping_preference': 'NO_SHIPPING',
                'user_action': 'SUBSCRIBE_NOW',
                'return_url': return_url,
                'cancel_url': cancel_url,
            },
            'custom_id': str(user.id),
        }

        response = requests.post(
            f"{settings.PAYPAL_API_BASE}/v1/billing/subscriptions",
            json=payload,
            headers=PayPalService._api_headers(),
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()

        for link in data.get('links', []):
            if link['rel'] == 'approve':
                return link['href']

        raise ValueError("No approval URL in PayPal subscription response")

    @staticmethod
    def get_subscription_details(subscription_id: str) -> dict:
        """
        Fetch current subscription details from PayPal.

        Returns the full subscription object including status, billing_info,
        plan_id, and next billing time.
        """
        response = requests.get(
            f"{settings.PAYPAL_API_BASE}/v1/billing/subscriptions/{subscription_id}",
            headers=PayPalService._api_headers(),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    @staticmethod
    def list_subscriptions(*statuses: str) -> list:
        """Every subscription on our PayPal account with one of these statuses, read to the end.

        Raises rather than return part of the answer. PayPal gives no total, so a short page proves nothing:
        only an empty one ends the list. A page that repeats the one before would loop forever, so it raises.
        """
        found = {}
        page = 1
        while True:
            response = requests.get(
                f"{settings.PAYPAL_API_BASE}/v1/billing/subscriptions",
                params={'statuses': ','.join(statuses), 'page': page, 'page_size': 20},
                headers=PayPalService._api_headers(),
                timeout=30,
            )
            response.raise_for_status()
            batch = {sub['id']: sub for sub in response.json().get('subscriptions') or []}
            if not batch:
                return list(found.values())
            if batch.keys() <= found.keys():
                raise RuntimeError('PayPal repeated a page of its subscription list')
            found.update(batch)
            page += 1

    #: The membership page reads status/next-billing through this snapshot instead of a live
    #: PayPal call per GET. 8h TTL; busted by every subscription webhook and by the user's own
    #: cancel action, so state changes show immediately while a quiet subscription costs one
    #: API call per 8 hours.
    SUB_CACHE_KEY = 'paypal:sub:' + settings.PAYPAL_MODE + ':{id}'
    SUB_CACHE_TTL = 60 * 60 * 8
    #: Failure marker: cached for 60s so a PayPal outage costs one timeout per minute, not one
    #: 30s hang per page GET (the exact thing the snapshot exists to prevent).
    SUB_CACHE_MISS = '__paypal_unavailable__'
    SUB_CACHE_MISS_TTL = 60

    @staticmethod
    def get_cached_subscription_snapshot(subscription_id: str) -> Optional[dict]:
        """The three display primitives ({'status', 'next_billing_time', 'plan_id'}), cached.

        Failures cache nothing and return None -- the page renders without the date rather than
        hanging on PayPal, and the next request retries instead of pinning a miss for 8h.
        """
        if not subscription_id:
            return None
        key = PayPalService.SUB_CACHE_KEY.format(id=subscription_id)
        snapshot = cache.get(key)
        if snapshot == PayPalService.SUB_CACHE_MISS:
            return None
        if snapshot is not None:
            return snapshot
        try:
            details = PayPalService.get_subscription_details(subscription_id)
        except Exception:
            logger.exception("PayPal subscription snapshot fetch failed for %s", subscription_id)
            cache.set(key, PayPalService.SUB_CACHE_MISS, PayPalService.SUB_CACHE_MISS_TTL)
            return None
        snapshot = {
            'status': details.get('status'),
            'next_billing_time': (details.get('billing_info') or {}).get('next_billing_time'),
            'plan_id': details.get('plan_id'),
            # The welcome page's ownership check reads through this cache too (an uncached
            # 30s provider call driven by a query param was the audit find).
            'custom_id': details.get('custom_id'),
        }
        if not snapshot['status']:
            # A 200 with no status is not a snapshot worth pinning for 8 hours.
            return None
        cache.set(key, snapshot, PayPalService.SUB_CACHE_TTL)
        return snapshot

    @staticmethod
    def bust_subscription_snapshot(subscription_id: str) -> None:
        if subscription_id:
            cache.delete(PayPalService.SUB_CACHE_KEY.format(id=subscription_id))

    @staticmethod
    def cancel_subscription(subscription_id: str, reason: str = "User requested cancellation") -> bool:
        """
        Cancel a PayPal subscription.

        Returns True if cancellation succeeded (204 No Content).
        """
        response = requests.post(
            f"{settings.PAYPAL_API_BASE}/v1/billing/subscriptions/{subscription_id}/cancel",
            json={'reason': reason},
            headers=PayPalService._api_headers(),
            timeout=30,
        )
        return response.status_code == 204

    @staticmethod
    def verify_webhook_signature(meta: dict, raw_body: bytes) -> bool:
        """
        Verify PayPal webhook signature by posting back to PayPal's verification endpoint.

        Args:
            meta: request.META dict containing PayPal signature headers
            raw_body: the raw request body bytes (parsed from original, not re-serialized)
        """
        verify_payload = {
            'auth_algo': meta.get('HTTP_PAYPAL_AUTH_ALGO', ''),
            'cert_url': meta.get('HTTP_PAYPAL_CERT_URL', ''),
            'transmission_id': meta.get('HTTP_PAYPAL_TRANSMISSION_ID', ''),
            'transmission_sig': meta.get('HTTP_PAYPAL_TRANSMISSION_SIG', ''),
            'transmission_time': meta.get('HTTP_PAYPAL_TRANSMISSION_TIME', ''),
            'webhook_id': settings.PAYPAL_WEBHOOK_ID,
            'webhook_event': json.loads(raw_body),
        }

        try:
            response = requests.post(
                f"{settings.PAYPAL_API_BASE}/v1/notifications/verify-webhook-signature",
                json=verify_payload,
                headers=PayPalService._api_headers(),
                timeout=30,
            )
            if response.status_code == 200:
                return response.json().get('verification_status') == 'SUCCESS'
        except Exception:
            logger.exception("PayPal webhook signature verification failed")
        return False

    @staticmethod
    def subscription_of(event_type: str, resource: dict) -> str:
        """The subscription an event is about, or '' when it is about something else."""
        if event_type == PAID:
            return resource.get('billing_agreement_id') or ''
        return (resource.get('id') or '') if event_type.startswith('BILLING.SUBSCRIPTION.') else ''

    @staticmethod
    def member_for(event_type: str, resource: dict):
        """The member this event is about, or None. Until an activation is handled, only the id we stamped on the
        subscription (`custom_id`) links the two. The other events use it too: one that comes in while the
        activation is being worked on has to be noticed there (`payment_events.membership_state`).

        A payment carries no such id. When its subscription is no longer linked, because the membership ended or
        moved on, its earlier events say whose it is."""
        from users.models import CustomUser, PaymentEvent
        subscription_id = PayPalService.subscription_of(event_type, resource)
        if not subscription_id:
            return None
        user = CustomUser.objects.filter(paypal_subscription_id=subscription_id).first()
        if user is None and event_type.startswith('BILLING.SUBSCRIPTION.'):
            try:
                user = CustomUser.objects.filter(pk=int(resource.get('custom_id') or '')).first()
            except (TypeError, ValueError):
                pass
        if user is None and event_type == PAID:
            earlier = PaymentEvent.objects.filter(
                provider='paypal', subscription_id=subscription_id, user__isnull=False).order_by('-received_at').first()
            user = earlier and earlier.user
        return user

    @staticmethod
    def gather_facts(event_type: str, resource: dict) -> Facts:
        """Ask PayPal what an event means NOW. Reads only, and has to be called before anything is locked.

        An event describes a moment that can be days old, and it can arrive twice or out of order. So the event
        is only the reason to look, and what happens next rests on the answer.

        Raises Unsettled when the evidence is missing. Never guess: that could end or overwrite a valid
        membership, or drop an event somebody has paid for.
        """
        user = PayPalService.member_for(event_type, resource)
        if user is None:
            return Facts()
        if event_type == ACTIVATED:
            return PayPalService._facts_for_activation(user, resource['id'])
        if event_type in STOPS and PayPalService._is_current(user, resource['id']):
            return PayPalService._facts_for_stop(user, event_type, resource['id'])
        if event_type == PAID:
            return PayPalService._facts_for_payment(user, resource['billing_agreement_id'])
        return Facts()

    @staticmethod
    def _facts_for_stop(user, event_type: str, subscription_id: str) -> Facts:
        """PayPal says it has stopped. Does access end now, or when the paid time is over?

        An active subscription never ends here, however long a payment has been failing.
        """
        subscription = PayPalService._read_now(subscription_id)
        status = (subscription or {}).get('status')
        if status == 'ACTIVE' and event_type != 'BILLING.SUBSCRIPTION.CANCELLED':
            logger.error(f"PayPal {event_type} ignored for user {user.pk}: the subscription goes on")
            return Facts(out_of_date=True)
        if status not in PAYPAL_STOPPED:
            raise Unsettled(f'PayPal says {status or "it has no such subscription"}')
        now = timezone.now()
        verdict = judge_paypal(subscription, now)
        if verdict.answer == UNKNOWN:
            raise Unsettled(f'PayPal says {status}, with no usable payment date')
        # Our date and PayPal's can differ by a day or two, so when PayPal itself says the time has expired, so
        # little is no contradiction.
        expired = event_type == 'BILLING.SUBSCRIPTION.EXPIRED' and verdict.until <= now + PAYPAL_RENEWAL_MARGIN
        if verdict.answer == KEEP and not expired:
            # Stopping again does not make clear what a payment was for. With a date shown, only a later one matters.
            shown = user.paypal_cancel_at
            if (verdict.until > shown + PAYPAL_RENEWAL_MARGIN if shown else
                    PayPalService._paid_after_a_stop(subscription_id, subscription)
                    or PayPalService._payment_events(subscription_id, subscription).filter(completed_at=None).exists()):
                raise Unsettled(PAID_AFTER_THE_STOP)
            return Facts(cancel_at=verdict.until)
        paid_at = moment(subscription['billing_info']['last_payment']['time'])
        return Facts(
            ending=Ending(subscription_id, verdict.until, f'PayPal says {status}, last payment {paid_at:%Y-%m-%d}'),
            replacement=PayPalService._any_replacement(user, besides=subscription_id))

    @staticmethod
    def look_for_ending(user) -> Facts:
        """What `_facts_for_stop` would say about the linked subscription if PayPal told us now that it has stopped.
        For a check that no event asked for."""
        from users.models import PaymentEvent
        subscription_id = user.paypal_subscription_id
        if not subscription_id:
            raise Unsettled('no PayPal subscription is linked')
        facts = PayPalService._facts_for_stop(user, 'check', subscription_id)
        if facts.ending and PaymentEvent.objects.filter(
                provider='paypal', event_type=PAID, subscription_id=subscription_id,
                received_at__gte=facts.ending.paid_through - PAYPAL_RENEWAL_MARGIN,
        ).exclude(result=PaymentEvent.CLOSED).exists():
            raise Unsettled('we heard of a later payment than PayPal shows')
        return facts

    @staticmethod
    def _any_replacement(user, besides: str) -> Optional[Replacement]:
        """A live Stripe subscription comes first. Otherwise whatever lasts longest, at either provider."""
        through_stripe = PayPalService._stripe_replacement(user)
        if through_stripe and through_stripe.cancel_at is None:
            return through_stripe
        return PayPalService._longest([through_stripe, PayPalService.find_replacement(user, besides)])

    @staticmethod
    def _stripe_replacement(user) -> Optional[Replacement]:
        """A Stripe subscription that still covers a member whose PayPal one has ended."""
        if not user.stripe_customer_id:
            return None
        verdict, subscription = stripe_standing(user)
        if verdict.answer == END or subscription is None:
            return None
        tier = SubscriptionService.tier_of(subscription)
        if verdict.answer == UNKNOWN or not tier or subscription.get('customer') != user.stripe_customer_id:
            raise Unsettled('this member also has a Stripe subscription that we cannot link by ourselves')
        goes_on = subscription['status'] in STRIPE_LIVE
        return Replacement(subscription['id'], tier, None if goes_on else verdict.until, provider='stripe')

    @staticmethod
    def _is_current(user, subscription_id: str) -> bool:
        return user.subscription_provider == 'paypal' and user.paypal_subscription_id == subscription_id

    @staticmethod
    def _facts_for_payment(user, subscription_id: str) -> Facts:
        """What a payment changes. For somebody who is paying as usual, nothing, and PayPal is not even asked.

        Somebody whose membership had ended gets it back when PayPal says the subscription goes on. When PayPal
        has stopped it, PayPal does not say which time a late payment is for, so staff decide.
        """
        if not PayPalService._is_current(user, subscription_id):
            return PayPalService._facts_for_activation(user, subscription_id, by_payment=True)
        from users.models import PaymentEvent
        shown = user.paypal_cancel_at
        if not shown and not PaymentEvent.objects.filter(
                provider='paypal', event_type__in=STOPS, subscription_id=subscription_id).exists():
            return Facts()
        subscription = PayPalService._read_now(subscription_id) or {}
        if subscription.get('status') == 'ACTIVE':
            return Facts(plan_id=subscription.get('plan_id') or 'missing') if shown else Facts()
        if shown:
            until = judge_paypal(subscription, timezone.now()).until
            if until and until <= shown + PAYPAL_RENEWAL_MARGIN:
                return Facts()   # the payment that the date we already show rests on
        elif (subscription.get('status') in PAYPAL_STOPPED
                and not PayPalService._paid_after_a_stop(subscription_id, subscription)):
            return Facts(out_of_date=True)   # paid before the stop, whose own event says until when
        raise Unsettled(PAID_AFTER_THE_STOP)

    @staticmethod
    def _facts_for_activation(user, subscription_id: str, by_payment: bool = False) -> Facts:
        """May this "activated" event, or this payment, give access?
          - PayPal has to say the subscription is active NOW, or stopped with paid time left that we never
            gave. Otherwise the membership is over or ending, and this event must not bring it back.
          - A payment for a stopped one can settle an old debt, also if it was cancelled since. So it proves no
            time that is still to come, and staff decide.
          - It may not displace another membership that is still valid, unless it is the newer of the two. Its
            own status cannot answer that, because an old PayPal subscription can still be active after a move
            to Stripe.
        """
        subscription = PayPalService._read_now(subscription_id)
        status = (subscription or {}).get('status')
        if by_payment and status in PAYPAL_STOPPED:
            raise Unsettled(PAID_AFTER_THE_STOP)
        cancel_at = None
        if status in PAYPAL_STOPPED and not PayPalService._was_given(user, subscription_id, subscription):
            cancel_at = PayPalService._paid_time_left(subscription)
            if cancel_at and PayPalService._restarts_on_an_open_payment(subscription_id, subscription):
                raise Unsettled(PAID_AFTER_THE_STOP)
        if status in PAYPAL_STOPPED and not cancel_at:
            logger.error(f"PayPal activation ignored for user {user.pk}: the subscription is {status} now")
            return Facts(out_of_date=True)
        if status != 'ACTIVE' and not cancel_at:
            raise Unsettled(f'PayPal says {status or "it has no such subscription"}')
        newest = PayPalService._is_newest(user, subscription_id, subscription)
        return Facts(out_of_date=not newest, cancel_at=cancel_at,
                     plan_id=subscription.get('plan_id') or 'missing' if by_payment else '')

    @staticmethod
    def _was_given(user, subscription_id: str, subscription: dict) -> bool:
        """Whether an activation has already given the member what the last payment paid for.

        A payment well after the last one we handled is a new one: the membership failed, and they paid again.
        The payment that belongs to an activation can be dated slightly after it, hence the day in between.
        """
        if PayPalService._is_current(user, subscription_id):
            return True
        from users.models import PaymentEvent
        given = PaymentEvent.objects.filter(
            provider='paypal', event_type=ACTIVATED, subscription_id=subscription_id,
            result=PaymentEvent.HANDLED).aggregate(last=Max('completed_at'))['last']
        paid = PayPalService._last_paid(subscription)
        return given is not None and (paid is None or paid <= given + timedelta(days=1))

    @staticmethod
    def _restarts_on_an_open_payment(subscription_id: str, subscription: dict) -> bool:
        """Whether this is a second start, and the last payment came in before it and is still open. It may have
        settled an old debt, and the new start has stopped again without another one."""
        from users.models import PaymentEvent
        return (PaymentEvent.objects.filter(provider='paypal', event_type=ACTIVATED, subscription_id=subscription_id,
                                            result=PaymentEvent.HANDLED).exists()
                and PayPalService._payment_events(subscription_id, subscription).filter(completed_at=None).exists())

    @staticmethod
    def _paid_after_a_stop(subscription_id: str, subscription: dict) -> bool:
        """Whether PayPal had already stopped the linked subscription when the last payment was made. It can be an old
        debt then. Shown by a stop that came in before that payment, without a new start after it. A stop that was
        ignored is none: the subscription went on, or it was not the linked one yet."""
        from users.models import PaymentEvent
        paid = PayPalService._last_paid(subscription)
        if paid is None:
            return True
        events = PaymentEvent.objects.filter(provider='paypal', subscription_id=subscription_id)
        heard = events.filter(event_type__in=STOPS, received_at__lt=paid).exclude(
            result=PaymentEvent.IGNORED).aggregate(last=Max('received_at'))['last']
        return heard is not None and not events.filter(
            event_type__in=(ACTIVATED, PAID), result=PaymentEvent.HANDLED, received_at__gt=heard).exists()

    @staticmethod
    def _payment_events(subscription_id: str, subscription: dict):
        """The events that can be about the last payment. One from before it says nothing about it."""
        from users.models import PaymentEvent
        return PaymentEvent.objects.filter(provider='paypal', event_type=PAID, subscription_id=subscription_id,
                                           received_at__gte=PayPalService._last_paid(subscription))

    @staticmethod
    def _was_paid_while_it_went_on(subscription_id: str, subscription: dict) -> bool:
        """For a subscription that is not linked: whether an event about its last payment was settled by itself. For a
        member we know, that only happens while PayPal says the subscription goes on, or while it is linked. One that
        staff closed, that never came in, or that we could not trace to anybody, proves nothing."""
        from users.models import PaymentEvent
        events = PayPalService._payment_events(subscription_id, subscription)
        return (events.filter(result__in=(PaymentEvent.HANDLED, PaymentEvent.IGNORED), user__isnull=False).exists()
                and not events.filter(completed_at=None).exists())

    @staticmethod
    def _last_paid(subscription: dict) -> Optional[datetime]:
        return moment(((subscription.get('billing_info') or {}).get('last_payment') or {}).get('time'))

    @staticmethod
    def _paid_time_left(subscription: dict) -> Optional[datetime]:
        """When the paid time of a stopped subscription ends, or None when it is already over."""
        verdict = judge_paypal(subscription, timezone.now())
        if verdict.answer == UNKNOWN:
            raise Unsettled('a stopped subscription has no usable payment date')
        return verdict.until if verdict.answer == KEEP else None

    @staticmethod
    def _is_newest(user, subscription_id: str, subscription: dict) -> bool:
        """Whether this subscription may take over from the membership the member has."""
        if not user.premium_tier or not user.subscription_provider:
            return True
        if user.subscription_provider == 'paypal':
            if not user.paypal_subscription_id or user.paypal_subscription_id == subscription_id:
                return True
            current = PayPalService._read_now(user.paypal_subscription_id)
            if current is None:
                return True   # PayPal has no such subscription, so there is nothing to displace
            # Over means PayPal has STOPPED it and the paid time has run out. One that is active but failing is
            # not judged here, and neither is one whose promised end date (the one we show) is still to come.
            promised = user.paypal_cancel_at and user.paypal_cancel_at > timezone.now()
            if (current.get('status') in PAYPAL_STOPPED and not promised
                    and judge_paypal(current, timezone.now()).answer == END):
                return True
            current_began = moment(current.get('create_time'))
        else:
            from djstripe.models import Subscription
            mirrored = [data or {} for data in Subscription.objects.filter(
                customer__id=user.stripe_customer_id).values_list('stripe_data', flat=True)]
            if any(data.get('status') in STRIPE_LIVE for data in mirrored):
                # Our checkout refuses PayPal while Stripe is live, so this is never a real switch.
                logger.error(f"PayPal activation ignored for user {user.pk}: their Stripe membership is live, "
                             f"and PayPal may be charging too")
                return False
            mirrored = [data for data in mirrored if data.get('status') not in STRIPE_NEVER_STARTED]
            ends = [moment(SubscriptionService.subscription_period_end(data)) for data in mirrored]
            if mirrored and all(end and end <= timezone.now() for end in ends):
                return True   # every one of them is over, so there is no longer a membership
            began = [moment(data.get('created')) for data in mirrored]
            current_began = max(filter(None, began), default=None)

        this_began = moment(subscription.get('create_time'))
        if this_began is None or current_began is None:
            raise Unsettled('there is no date to tell which membership is newer')
        if this_began <= current_began:
            logger.error(f"PayPal activation ignored for user {user.pk}: their {user.subscription_provider} "
                         f"membership is newer, and PayPal may still be charging for the older one")
            return False
        return True

    @staticmethod
    def covering(subscription_id: str) -> Optional[Replacement]:
        """This subscription, if PayPal says that it covers the member now. For giving back what ended."""
        subscription = PayPalService._read_now(subscription_id) if subscription_id else None
        verdict = judge_paypal(subscription or {}, timezone.now())
        if verdict.answer != KEEP:
            return None
        stopped = subscription['status'] in PAYPAL_STOPPED
        if stopped and not PayPalService._was_paid_while_it_went_on(subscription_id, subscription):
            return None   # the payment may be for an old debt, so it confirms nothing
        tier = PayPalService.get_tier_from_plan_id(subscription.get('plan_id'))
        if not tier:
            raise Unsettled('the plan is not one of ours')
        return Replacement(subscription_id, tier, verdict.until if stopped else None)

    @staticmethod
    def find_replacement(user, besides: str = '') -> Optional[Replacement]:
        """A PayPal subscription this member has lost the link to and that still covers them.

        Asked just before a membership ends. Somebody can hold two subscriptions, and only one can be linked.
        Reads PayPal, so it has to be called before anything is locked.

        A stopped one only counts if we saw its last payment while it went on. Any other payment can be an old debt,
        and linking it would close the payment's event, so nobody would look at it any more. The ending waits for staff
        instead, and access stays.
        """
        from users.models import PaymentEvent
        unlinked = PaymentEvent.objects.filter(user=user).exclude(
            unlinked_subscription_id__in=['', besides]).values_list('unlinked_subscription_id', flat=True)
        found, unclear = [], ''
        for subscription_id in set(unlinked):
            subscription = PayPalService._read_now(subscription_id) or {}
            status = subscription.get('status')
            cancel_at = None
            if status in PAYPAL_STOPPED and (subscription.get('billing_info') or {}).get('last_payment'):
                cancel_at = PayPalService._paid_time_left(subscription)
            if status != 'ACTIVE' and not cancel_at:
                continue
            if cancel_at and not PayPalService._was_paid_while_it_went_on(subscription_id, subscription):
                unclear = PAID_AFTER_THE_STOP
                continue
            tier = PayPalService.get_tier_from_plan_id(subscription.get('plan_id'))
            if not tier:
                unclear = 'another subscription of this member has a plan we do not know'
                continue
            found.append(Replacement(subscription_id, tier, cancel_at))
        if unclear and not found:
            raise Unsettled(unclear)
        return PayPalService._longest(found)

    @staticmethod
    def _longest(found: list) -> Optional[Replacement]:
        """One that goes on (no end date) before one that was cancelled, and then the one that lasts longest."""
        return max(filter(None, found), default=None,
                   key=lambda one: (one.cancel_at is None, one.cancel_at or timezone.now()))

    @staticmethod
    def _read_now(subscription_id: str) -> Optional[dict]:
        """The subscription as PayPal has it now, never our cached copy. None when PayPal has no such one."""
        try:
            return PayPalService.get_subscription_details(subscription_id)
        except (requests.RequestException, ValueError, KeyError) as error:
            if getattr(getattr(error, 'response', None), 'status_code', None) == 404:
                return None
            raise Unreadable(f'PayPal could not be read ({type(error).__name__})') from error

    @staticmethod
    @transaction.atomic
    def handle_webhook_event(event_type: str, resource: dict, facts: Optional[Facts] = None) -> bool:
        """
        Process PayPal webhook events related to subscriptions.

        Lifecycle differences vs Stripe:
        - ACTIVATED: subscription became active (equivalent to Stripe subscription.created)
        - CANCELLED, SUSPENDED, EXPIRED: PayPal has stopped collecting. What was paid for decides: access stays
          until that time is over, and ends when it is.
        - PAYMENT.SALE.COMPLETED: recurring payment succeeded. Gives access back if the membership had ended.

        `facts` is `gather_facts`'s answer. The webhook asks before it locks anything; anyone else can leave it
        out. Errors are the caller's: the webhook has to know that an event was not handled.

        Returns:
            bool: False when there was nothing to do, because the event is out of date or names no member
        """
        if facts is None:
            facts = PayPalService.gather_facts(event_type, resource)

        subscription_id = PayPalService.subscription_of(event_type, resource)
        if not subscription_id:
            logger.warning(f"No subscription_id in PayPal webhook event {event_type}")
            return False

        # Every subscription event outdates the membership page's cached snapshot.
        after_commit(lambda: PayPalService.bust_subscription_snapshot(subscription_id))

        user = PayPalService.member_for(event_type, resource)
        if user is None:
            PayPalService._report_no_member(event_type, resource, subscription_id)
            return False
        SubscriptionService.lock_member(user)
        if facts.out_of_date:
            return False   # already logged, with the reason

        # THE PROVIDER GUARD, mirror of the Stripe handler's ("a Stripe event must never end a
        # PAYPAL subscriber's premium"): a member in PayPal grace can now re-subscribe (the
        # double-subscribe guard reports False for a cancelled sub), and if they switch to
        # Stripe, the OLD PayPal sub's later CANCELLED/SUSPENDED/EXPIRED must not strip the
        # premium their live Stripe subscription is paying for. ACTIVATED and SALE.COMPLETED
        # stay unguarded: activation is how a provider BECOMES current.
        if event_type in STOPS and not PayPalService._is_current(user, subscription_id):
            logger.info(
                f"Ignoring stale PayPal {event_type} for {user.email}: "
                f"current provider={user.subscription_provider}, event sub={subscription_id}"
            )
            return False

        if event_type == ACTIVATED or facts.plan_id:
            plan_id = facts.plan_id or resource.get('plan_id')
            tier = PayPalService.get_tier_from_plan_id(plan_id)
            if not tier:
                # Somebody paid for this, so it has to stay visible until a person has looked at it.
                logger.error(f"PayPal sub {subscription_id} is on plan {plan_id}, which we do not know")
                raise Unsettled('the plan is not one of ours')
            SubscriptionService.activate_subscription(
                user, tier, 'paypal', event_type,
                paypal_subscription_id=subscription_id, cancel_at=facts.cancel_at)
            logger.info(f"PayPal subscription activated for user {user.email}, tier={tier}")

        elif event_type in STOPS:
            if facts.ending:
                SubscriptionService.deactivate_subscription(
                    user, 'paypal', event_type, facts.replacement, facts.ending)
            else:
                SubscriptionService.keep_until(user, 'paypal', facts.cancel_at)
            logger.info(f"PayPal subscription of user {user.email} has stopped ({event_type}), "
                        f"paid until {facts.ending.paid_through if facts.ending else facts.cancel_at}")

        elif event_type == PAID:
            # Send payment succeeded email for renewals (skip if just activated).
            # PayPal fires ACTIVATED then SALE.COMPLETED in quick succession on the first payment, and the
            # activation sends a welcome email, but only to a member with a profile.
            from users.models import PaymentEvent
            just_welcomed = hasattr(user, 'profile') and PaymentEvent.objects.filter(
                provider='paypal', event_type=ACTIVATED, subscription_id=subscription_id,
                result=PaymentEvent.HANDLED, completed_at__gte=timezone.now() - timedelta(minutes=5),
            ).exists()
            if not just_welcomed and not user.paypal_cancel_at:   # it announces the next payment
                tier_name = SubscriptionService.get_tier_display_name(user.premium_tier) if user.premium_tier else 'Premium'
                after_commit(lambda: SubscriptionService._send_payment_succeeded_email(user, tier_name))
            logger.info(f"PayPal renewal payment for user {user.email}")

        else:
            return False   # another kind of event, and nothing to do for it
        return True

    @staticmethod
    def _report_no_member(event_type: str, resource: dict, subscription_id: str) -> None:
        """An event for nobody we know. For an activation that can mean somebody pays for an account that is gone."""
        custom_id = resource.get('custom_id')
        if event_type != ACTIVATED or not custom_id:
            logger.warning(f"No user found for PayPal subscription {subscription_id} ({event_type})")
            return
        try:
            int(custom_id)
        except (TypeError, ValueError):
            # An unparseable custom_id is a malformed/foreign event, NOT a proof the
            # subscription is ours-but-orphaned -- never cancel on it.
            logger.warning(f"Unparseable custom_id {custom_id!r} for PayPal sub {subscription_id}")
            return
        after_commit(lambda: PayPalService._self_heal_orphan(subscription_id, custom_id))

    @staticmethod
    def _self_heal_orphan(subscription_id: str, custom_id: str) -> None:
        """custom_id is OUR user-id stamp, written at plan creation, so a valid id with no row means the account
        died between checkout approval and this webhook (the deletion race). Left alone the subscription bills
        forever with no site-side cancel path, so cancel it at PayPal now. Behind the same default-off flag as
        the Stripe heal, and NEVER silent: cancel_subscription returns False on a non-204 and requests can raise.
        """
        if not getattr(settings, 'PAYMENT_SELF_HEAL_ENABLED', False):
            logger.error(
                f"Self-heal disabled: PayPal sub {subscription_id} activated for deleted user {custom_id}; "
                f"cancel it BY HAND (the membership report lists it until then)")
            return
        logger.error(
            f"SELF-HEAL: PayPal sub {subscription_id} activated for deleted user "
            f"{custom_id}; cancelling at the processor")
        try:
            cancelled = PayPalService.cancel_subscription(
                subscription_id,
                reason='Account deleted before activation webhook landed',
            )
        except Exception:
            logger.exception(
                f"SELF-HEAL FAILED (exception) for PayPal sub {subscription_id}; "
                f"cancel it BY HAND in the PayPal dashboard")
            return
        if not cancelled:
            logger.error(
                f"SELF-HEAL FAILED (non-204) for PayPal sub {subscription_id}; "
                f"cancel it BY HAND in the PayPal dashboard")
