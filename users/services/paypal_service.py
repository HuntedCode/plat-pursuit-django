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
from typing import Optional
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from users.constants import PAYPAL_PLANS, PAYPAL_PLAN_TO_TIER
from users.services.access_rule import END, PAYPAL_STOPPED, STRIPE_LIVE, STRIPE_NEVER_STARTED, judge_paypal, moment

logger = logging.getLogger('psn_api')

PAYPAL_TOKEN_CACHE_KEY = f'paypal_access_token:{settings.PAYPAL_MODE}'


class ActivationUnconfirmed(Exception):
    """Whether an "activated" event may give access cannot be settled right now. Nothing has been changed, so
    PayPal should send it again."""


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
    def confirm_activation(resource: dict) -> bool:
        """May this "activated" event give access? READS ONLY.

        The event describes a moment that can be days old: PayPal resends for up to three days, and a repeat can
        slip past the duplicate check. So it is compared with how things stand now.
          - PayPal has to say the subscription is active NOW. If it was cancelled, suspended or has expired,
            the membership is over or ending, and this event must not bring it back.
          - It may not displace another membership that is still valid, unless it is the newer of the two. Its
            own status cannot answer that, because an old PayPal subscription can still be active after a move
            to Stripe.

        Raises ActivationUnconfirmed when the evidence is missing. Never guess: "yes" could overwrite a valid
        membership, and "no" would drop an event somebody has paid for.
        """
        from users.models import CustomUser

        subscription_id = resource.get('id')
        if not subscription_id:
            return True   # `handle_webhook_event` has its own answer to this, and to a member who is gone
        user = CustomUser.objects.filter(paypal_subscription_id=subscription_id).first()
        if user is None:
            try:
                user = CustomUser.objects.filter(pk=int(resource.get('custom_id') or '')).first()
            except (TypeError, ValueError):
                pass
        if user is None:
            return True

        def membership():
            return user.premium_tier, user.subscription_provider, user.paypal_subscription_id, user.paypal_cancel_at

        before = membership()
        answer = PayPalService._activation_is_current(user, subscription_id)
        user.refresh_from_db()
        if membership() != before:
            raise ActivationUnconfirmed('the membership changed while PayPal was being asked')
        return answer

    @staticmethod
    def _activation_is_current(user, subscription_id: str) -> bool:
        subscription = PayPalService._read_for_activation(subscription_id)
        status = (subscription or {}).get('status')
        if status in PAYPAL_STOPPED:
            logger.error(f"PayPal activation ignored for user {user.pk}: the subscription is {status} now")
            return False
        if status != 'ACTIVE':
            raise ActivationUnconfirmed(f'PayPal says {status or "it has no such subscription"}')

        if not user.premium_tier or not user.subscription_provider:
            return True
        if user.subscription_provider == 'paypal':
            if not user.paypal_subscription_id or user.paypal_subscription_id == subscription_id:
                return True
            current = PayPalService._read_for_activation(user.paypal_subscription_id)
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
            from users.services.subscription_service import SubscriptionService
            mirrored = [data or {} for data in Subscription.objects.filter(
                customer__id=user.stripe_customer_id).values_list('stripe_data', flat=True)]
            if any(data.get('status') in STRIPE_LIVE for data in mirrored):
                # Our checkout refuses PayPal while Stripe is live, so this is never a real switch.
                logger.error(f"PayPal activation ignored for user {user.pk}: their Stripe membership is live, "
                             f"and PayPal is still charging too")
                return False
            mirrored = [data for data in mirrored if data.get('status') not in STRIPE_NEVER_STARTED]
            ends = [moment(SubscriptionService.subscription_period_end(data)) for data in mirrored]
            if mirrored and all(end and end <= timezone.now() for end in ends):
                return True   # every one of them is over, so there is no longer a membership
            began = [moment(data.get('created')) for data in mirrored]
            current_began = max(filter(None, began), default=None)

        this_began = moment(subscription.get('create_time'))
        if this_began is None or current_began is None:
            raise ActivationUnconfirmed('there is no date to tell which membership is newer')
        if this_began <= current_began:
            logger.error(f"PayPal activation ignored for user {user.pk}: their {user.subscription_provider} "
                         f"membership is newer, and PayPal is still charging for the older one")
            return False
        return True

    @staticmethod
    def _read_for_activation(subscription_id: str) -> Optional[dict]:
        """The subscription as PayPal has it now, never our cached copy. None when PayPal has no such one."""
        try:
            return PayPalService.get_subscription_details(subscription_id)
        except (requests.RequestException, ValueError, KeyError) as error:
            if getattr(getattr(error, 'response', None), 'status_code', None) == 404:
                return None
            raise ActivationUnconfirmed(f'PayPal could not be read ({type(error).__name__})') from error

    @staticmethod
    def handle_webhook_event(event_type: str, resource: dict, activation_confirmed: Optional[bool] = None) -> None:
        """
        Process PayPal webhook events related to subscriptions.

        Lifecycle differences vs Stripe:
        - ACTIVATED: subscription became active (equivalent to Stripe subscription.created)
        - CANCELLED: user cancelled, but still has paid time remaining. Do NOT remove premium.
        - SUSPENDED: payment failed. Remove premium immediately.
        - EXPIRED: subscription period ended. Remove premium.
        - PAYMENT.SALE.COMPLETED: recurring payment succeeded. Log only.

        `activation_confirmed` is `confirm_activation`'s answer. The webhook asks before it marks the event as
        handled, so that an event PayPal has to resend is not a duplicate. Anyone else can leave it out.
        """
        from users.models import CustomUser
        from users.services.subscription_service import SubscriptionService

        if event_type == 'BILLING.SUBSCRIPTION.ACTIVATED':
            if activation_confirmed is None:
                activation_confirmed = PayPalService.confirm_activation(resource)
            if not activation_confirmed:
                return

        subscription_id = resource.get('id')

        # For PAYMENT.SALE.COMPLETED, the subscription ID is in billing_agreement_id
        if event_type == 'PAYMENT.SALE.COMPLETED':
            subscription_id = resource.get('billing_agreement_id')

        if not subscription_id:
            logger.warning(f"No subscription_id in PayPal webhook event {event_type}")
            return

        # Every subscription event outdates the membership page's cached snapshot.
        PayPalService.bust_subscription_snapshot(subscription_id)

        # Look up user by paypal_subscription_id
        try:
            user = CustomUser.objects.get(paypal_subscription_id=subscription_id)
        except CustomUser.DoesNotExist:
            # For ACTIVATED events, look up by custom_id (user.id set during creation)
            if event_type == 'BILLING.SUBSCRIPTION.ACTIVATED':
                custom_id = resource.get('custom_id')
                if custom_id:
                    try:
                        user = CustomUser.objects.get(id=int(custom_id))
                        # Set PayPal fields on the user object without saving yet.
                        # activate_subscription() will save all fields atomically.
                        user.paypal_subscription_id = subscription_id
                    except ValueError:
                        # An unparseable custom_id is a malformed/foreign event, NOT a proof the
                        # subscription is ours-but-orphaned -- never cancel on it.
                        logger.warning(f"Unparseable custom_id {custom_id!r} for PayPal sub {subscription_id}")
                        return
                    except CustomUser.DoesNotExist:
                        # SELF-HEAL: custom_id is OUR user-id stamp, written at plan creation --
                        # a valid id with no row means the account died between checkout approval
                        # and this webhook (the deletion race). Left alone the subscription bills
                        # forever with no site-side cancel path, so cancel it at PayPal now.
                        # Behind the same default-off flag as the Stripe heal, and NEVER silent:
                        # cancel_subscription returns False on a non-204 and requests can raise.
                        from django.conf import settings as dj_settings
                        if not getattr(dj_settings, 'PAYMENT_SELF_HEAL_ENABLED', False):
                            logger.error(
                                f"Self-heal disabled: PayPal sub {subscription_id} activated for "
                                f"deleted user {custom_id}; cancel it BY HAND (the "
                                f"membership report lists it until then)")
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
                        return
                else:
                    logger.warning(f"No user found for PayPal subscription {subscription_id}")
                    return
            else:
                logger.warning(f"No user found with paypal_subscription_id {subscription_id}")
                return

        # THE PROVIDER GUARD, mirror of the Stripe handler's ("a Stripe event must never end a
        # PAYPAL subscriber's premium"): a member in PayPal grace can now re-subscribe (the
        # double-subscribe guard reports False for a cancelled sub), and if they switch to
        # Stripe, the OLD PayPal sub's later CANCELLED/SUSPENDED/EXPIRED must not strip the
        # premium their live Stripe subscription is paying for. ACTIVATED and SALE.COMPLETED
        # stay unguarded: activation is how a provider BECOMES current.
        if event_type in ('BILLING.SUBSCRIPTION.CANCELLED', 'BILLING.SUBSCRIPTION.SUSPENDED',
                          'BILLING.SUBSCRIPTION.EXPIRED'):
            if user.subscription_provider != 'paypal' or user.paypal_subscription_id != subscription_id:
                logger.info(
                    f"Ignoring stale PayPal {event_type} for {user.email}: "
                    f"current provider={user.subscription_provider}, event sub={subscription_id}"
                )
                return

        if event_type == 'BILLING.SUBSCRIPTION.ACTIVATED':
            plan_id = resource.get('plan_id')
            tier = PayPalService.get_tier_from_plan_id(plan_id)
            if tier:
                SubscriptionService.activate_subscription(user, tier, 'paypal', event_type)
                logger.info(f"PayPal subscription activated for user {user.email}, tier={tier}")
            else:
                logger.warning(f"Unknown PayPal plan_id {plan_id}")

        elif event_type == 'BILLING.SUBSCRIPTION.CANCELLED':
            # User cancelled but still has paid time. Mark as cancelling, keep premium.
            billing_info = resource.get('billing_info', {})
            next_billing = billing_info.get('next_billing_time')
            cancel_at = None
            if next_billing:
                try:
                    cancel_at = datetime.fromisoformat(next_billing.replace('Z', '+00:00'))
                except (ValueError, AttributeError):
                    logger.warning(f"Failed to parse next_billing_time '{next_billing}' for user {user.email}")
            else:
                # No expiry date from PayPal: use a 30-day safety fallback so the user
                # doesn't stay premium forever if the EXPIRED webhook is never received.
                cancel_at = timezone.now() + timedelta(days=30)
                logger.warning(
                    f"PayPal CANCELLED event for user {user.email} has no next_billing_time, "
                    f"using 30-day fallback expiry: {cancel_at}"
                )
            SubscriptionService.mark_subscription_cancelling(user, cancel_at)
            logger.info(f"PayPal subscription cancelling for user {user.email}, expires at {cancel_at}")

        elif event_type == 'BILLING.SUBSCRIPTION.SUSPENDED':
            # Payment failed: send notification before deactivating (no retry cycle for PayPal).
            # Always uses is_final_warning=True so the email shows the urgent/final tone,
            # not the first-warning copy that mentions Stripe-specific retry behavior.
            SubscriptionService._send_payment_failed_email(user, is_final_warning=True)
            SubscriptionService._send_payment_failed_notification(user, attempt_count=1, is_final=True)
            SubscriptionService.deactivate_subscription(user, 'paypal', event_type)
            logger.info(f"PayPal subscription suspended (payment failed) for user {user.email}")

        elif event_type == 'BILLING.SUBSCRIPTION.EXPIRED':
            SubscriptionService.deactivate_subscription(user, 'paypal', event_type)
            logger.info(f"PayPal subscription expired for user {user.email}")

        elif event_type == 'PAYMENT.SALE.COMPLETED':
            # Send payment succeeded email for renewals (skip if just activated).
            # PayPal fires ACTIVATED then SALE.COMPLETED in quick succession on
            # first payment, so check if a welcome email was logged in the last
            # 5 minutes to avoid double-emailing.
            from core.models import EmailLog
            recent_welcome = EmailLog.objects.filter(
                user=user,
                email_type='subscription_welcome',
                created_at__gte=timezone.now() - timedelta(minutes=5),
            ).exists()
            if not recent_welcome:
                tier_name = SubscriptionService.get_tier_display_name(user.premium_tier) if user.premium_tier else 'Premium'
                SubscriptionService._send_payment_succeeded_email(user, tier_name)
            logger.info(f"PayPal renewal payment for user {user.email}")
