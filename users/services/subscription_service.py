"""
Subscription service: handles subscription lifecycle for all payment providers.

This service manages:
- Provider-agnostic subscription activation and deactivation
- Stripe-specific product/price mapping and checkout sessions
- Processing Stripe webhook events
- Discord role assignments for premium users
- Double-subscribe guard (only one active sub across providers)
"""
import logging
import stripe
from typing import NamedTuple, Optional, Dict, Tuple
from datetime import datetime, timezone as dt_timezone
from django.urls import reverse
from django.utils import timezone
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Q, Value
from django.db.models.functions import Greatest
from djstripe.models import Subscription, Customer, Price
from users.constants import (
    STRIPE_PRODUCTS,
    STRIPE_PRICES,
    PREMIUM_TIER_DISPLAY,
    PREMIUM_DISCORD_ROLE_TIERS,
    SUPPORTER_DISCORD_ROLE_TIERS,
    ACTIVE_PREMIUM_TIERS,
    PREMIUM_PERKS,
)
from users.services.access_rule import (
    END, KEEP, PAYPAL_RENEWAL_MARGIN, SETTLED_BY_STAFF_BEFORE, STRIPE_LIVE, STRIPE_RETRY_LONG, STRIPE_STOPPED,
    TENURE_RULE_FROM, UNKNOWN,
)
from trophies.discord_utils.discord_notifications import send_subscription_notification
from trophies.services.discord_roles import notify_bot_role_earned

logger = logging.getLogger('users.services.subscription')

class MembershipStatus(NamedTuple):
    """The membership page's read of a user's standing -- richer than the boolean
    `has_active_subscription` (which deliberately says (False, None) during Stripe grace so the
    double-subscribe guard lets a cancelled member re-subscribe).

    state: 'active' | 'past_due' | 'grace' | 'none'
    """
    state: str
    provider: Optional[str] = None
    grace_until: Optional[datetime] = None   # set when state == 'grace'
    cancels_at: Optional[datetime] = None    # set when active but a cancel is scheduled
    given: bool = False                      # state == 'grace', and staff gave that time: it was not paid for
    stripe_sub: Optional[Subscription] = None  # the djstripe row the state was read from


#: Who pays, how, and what it gives them. They change together, so whoever changes a membership locks the row first.
MEMBERSHIP_FIELDS = ('premium_tier', 'gifted_tier', 'subscription_provider', 'stripe_customer_id',
                     'paypal_subscription_id', 'paypal_cancel_at', 'stripe_access_until')

#: Stripe events that can give access to somebody without a membership. They never end one.
STRIPE_STARTS = frozenset({'checkout.session.completed', 'customer.subscription.created', 'invoice.paid'})


class Replacement(NamedTuple):
    """Another subscription that still covers a member, to link when the one they are on ends."""
    subscription_id: str
    tier: str
    cancel_at: Optional[datetime] = None
    provider: str = 'paypal'


class Ending(NamedTuple):
    """Why a membership ends: the subscription, the time that was paid for, and what the provider said."""
    subscription_id: str
    paid_through: datetime
    evidence: str


class Unsettled(Exception):
    """What an event should do cannot be settled right now. Nothing has been changed, so it should be sent again.

    The message is stored with the event for staff to read, so it never names a person or a provider's id.
    """


class Unreadable(Unsettled):
    """The provider did not answer, so nothing is known. Not a reason that staff can look into."""


def stripe_ending(standing) -> Ending:
    """The evidence for an ending, from a `StripeStanding` that says END."""
    verdict, subscription = standing
    return Ending(subscription['id'], verdict.until,
                  f"Stripe says {subscription['status']}, and no paid invoice goes further")


def settled_by_staff(paid_through: datetime) -> bool:
    """Whether this membership was over before the rule began. Nothing automatic ends one of those."""
    return paid_through < SETTLED_BY_STAFF_BEFORE


def decides_membership(event_type: str) -> bool:
    """Whether a Stripe event can change who has access. Every kind of subscription event can, because every kind
    refreshes our copy."""
    return event_type in STRIPE_STARTS or event_type.startswith('customer.subscription.')


def after_commit(fn) -> None:
    """Tell people about a change only once it is saved, and never let that fail the change."""
    transaction.on_commit(fn, robust=True)


class SubscriptionService:
    """Handles subscription lifecycle for all payment providers."""

    @staticmethod
    def lock_member(user) -> None:
        """Lock the member's row and bring this copy of their membership up to date. Needs a transaction.

        Whoever changes a membership starts here. Without it, two changes at the same moment both work from the
        old state and the last one to save wins, so an ending can erase a renewal.
        """
        from users.models import CustomUser
        fresh = CustomUser.objects.select_for_update(no_key=True).get(pk=user.pk)
        for name in MEMBERSHIP_FIELDS:
            setattr(user, name, getattr(fresh, name))

    @staticmethod
    def get_tier_from_product_id(product_id: str, is_live: bool = None) -> Optional[str]:
        """
        Map a Stripe product ID to a premium tier.

        Args:
            product_id: Stripe product ID from subscription
            is_live: Whether to check live or test products. If None, checks both.

        Returns:
            str: Premium tier name ('premium_monthly', 'supporter', etc.) or None if not found
        """
        if is_live is None:
            # Check both modes if not specified
            for mode in ['test', 'live']:
                tier = SubscriptionService._find_tier_in_mode(product_id, mode)
                if tier:
                    return tier
            return None

        mode = 'live' if is_live else 'test'
        return SubscriptionService._find_tier_in_mode(product_id, mode)

    @staticmethod
    def _find_tier_in_mode(product_id: str, mode: str) -> Optional[str]:
        """Helper to find tier in a specific mode."""
        products = STRIPE_PRODUCTS.get(mode, {})
        for tier, pid in products.items():
            if pid and pid == product_id:
                return tier
        return None

    @staticmethod
    def tier_of(stripe_data) -> Optional[str]:
        """The tier a Stripe subscription is for, or None when it is not one of ours.

        By its product, and by its price when the product map has a gap: a bootstrap paste missed that block once,
        and somebody who is paying must not lose their tier over it.
        """
        return (SubscriptionService.get_tier_from_product_id(SubscriptionService.subscription_product_id(stripe_data))
                or SubscriptionService.resolve_tier_from_ladder_price(
                    SubscriptionService.subscription_price_id(stripe_data)))

    @staticmethod
    def subscription_period_end(stripe_data) -> Optional[int]:
        """When the BILLING period ends, as a unix timestamp, or None. THE one reader of that field.

        Not the end of the time that was paid for: the period moves on when a renewal is attempted, paid or not.
        So it dates the next bill, and never ends a membership (`access_rule`).

        Stripe moved `current_period_end` off the subscription and onto its ITEMS (the 2025-03-31
        "basil" API version; stripe-python 14 pins 2025-12-15.clover, and nothing here overrides it).
        The move landed three weeks before the grace-period code was written, so that code has been
        reading a key production payloads no longer carry -- verified on a live row 2026-09-06:
        top-level `current_period_end` is None, `items.data[0].current_period_end` is the real value.

        THE FAILURE IS SILENT AND FAILS CLOSED, which is why it survived. `.get()` returns None, the
        `if period_end_ts and ...` guard short-circuits, and the next-billing date goes blank.

        (dj-stripe's own `Subscription.current_period_end` property has the same stale assumption,
        and its `is_period_current()` would raise TypeError comparing None to a datetime. We never
        call those, but it is why this cannot simply delegate to the library.)

        Reads item-first, top-level as fallback, so a row written at EITHER API version resolves --
        old rows in the mirror keep working, and this does not break again if a webhook delivers the
        older shape. Takes the LATEST end across items: with more than one, the member is still paid
        up until the last of them lapses, and the safe direction here is to keep access.
        """
        ends = [
            value for value in
            (item.get('current_period_end') for item in SubscriptionService._sub_items(stripe_data))
            # Numbers only. A string timestamp would `max()` LEXICALLY -- '900000000' beats
            # '1798940526' -- handing back the EARLIER date, and a wrong date here revokes premium.
            # Every caller then does `datetime.fromtimestamp(...)`, which a str would raise on.
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value
        ]
        if ends:
            return max(ends)
        top = (stripe_data or {}).get('current_period_end')
        return top if isinstance(top, (int, float)) and not isinstance(top, bool) else None

    @staticmethod
    def _sub_items(stripe_data) -> list:
        """The subscription's line items, defensively. Always a list of dicts, never raises.

        `items` is a Stripe ListObject (`{'data': [...]}`), but this reads mirror rows written by
        several paths across two API versions, and the callers sit on the membership page and inside
        the weekly cron -- neither of which should 500 or die on a shape surprise.
        """
        items = (stripe_data or {}).get('items')
        data = items.get('data') if isinstance(items, dict) else items
        return [item for item in (data or []) if isinstance(item, dict)]

    @staticmethod
    def subscription_product_id(stripe_data) -> Optional[str]:
        """The Stripe product this subscription bills, or None. Item-first, `plan` as fallback.

        Same migration as `subscription_period_end`: Stripe's top-level `plan` is long deprecated
        (it is only ever populated for SINGLE-item subscriptions) and stripe-python 14 no longer
        models it on `Subscription` at all. A production row inspected 2026-09-06 still carried it,
        so this is not firing today -- but `update_user_subscription` resolves the tier through this,
        so the day `plan` stops arriving, no member's subscription event could be handled any more.

        Reading the item first makes that unreachable and costs nothing: the item's `price.product`
        is the same value, present in both shapes, and populated for multi-item subscriptions where
        `plan` never was.
        """
        for item in SubscriptionService._sub_items(stripe_data):
            product = (item.get('price') or {}).get('product') or (item.get('plan') or {}).get('product')
            if product:
                return product
        return ((stripe_data or {}).get('plan') or {}).get('product')

    @staticmethod
    def subscription_price_id(stripe_data) -> Optional[str]:
        """The Stripe price id, item-first. Companion to `subscription_product_id`; feeds the
        ladder-price belt that rescues a subscriber when the product map has a gap."""
        for item in SubscriptionService._sub_items(stripe_data):
            price = (item.get('price') or {}).get('id') or (item.get('plan') or {}).get('id')
            if price:
                return price
        return ((stripe_data or {}).get('plan') or {}).get('id')

    @staticmethod
    def subscription_charge(stripe_data) -> Tuple[Optional[int], Optional[str]]:
        """(amount in minor units, Stripe interval word) for DISPLAY only. Item-first.

        The third reader of the deprecated top-level `plan`, after product and price. This one is
        cosmetic rather than dangerous -- its miss blanks the membership page's billing row instead
        of revoking anything -- but it reads the same disappearing field, so it resolves the same
        way rather than being left as the one that gets found later.
        """
        for item in SubscriptionService._sub_items(stripe_data):
            price = item.get('price') or {}
            amount = price.get('unit_amount')
            interval = (price.get('recurring') or {}).get('interval')
            if amount is not None or interval:
                return amount, interval
        plan = (stripe_data or {}).get('plan') or {}
        return plan.get('amount'), plan.get('interval')

    @staticmethod
    def get_tier_display_name(tier: str) -> str:
        """
        Get the display name for a premium tier.

        Args:
            tier: Internal tier name (e.g., 'premium_monthly')

        Returns:
            str: Human-readable tier name (e.g., 'Premium Monthly')
        """
        return PREMIUM_TIER_DISPLAY.get(tier, 'Unknown')

    @staticmethod
    def is_tier_premium(tier: str) -> bool:
        """
        Check if a tier grants premium features.

        Every live tier currently does, but this stays a distinct check rather than a truthiness
        test on ``premium_tier``: the retired 'ad_free' tier was a paid tier that granted none, and
        a future non-feature tier would be too.

        Args:
            tier: Premium tier name

        Returns:
            bool: True if tier grants premium features
        """
        return tier in ACTIVE_PREMIUM_TIERS

    # ── Provider-agnostic subscription lifecycle ──────────────────────────

    @staticmethod
    def reconcile_premium(user, *, provider_hint: str = None, resume: bool = False,
                          ended_at: datetime = None) -> bool:
        """THE one premium truth-writer. Activation and deactivation both converge here instead
        of each carrying its own copy of "what makes this user premium" -- so a second premium
        source, if one ever exists again, gets added to the truth expression below and nowhere
        else. (Gift grants briefly were that second source; they were cut in Aug 2026 because a
        giftable supporter mark dilutes what every paying supporter's mark means.)

        Truth: a feature-granting `premium_tier`.

        Periods: with a `provider_hint`, a source just activated for that provider -- ensure an open
        period exists. `resume` says their membership never ended, so a missing one was paused by a failed
        payment (see the note below) and is reopened. Otherwise it is a new period, so a gap nobody paid
        for never counts. With no hint and no premium, close everything open, at `ended_at` if given. With
        no hint and premium still true, TOUCH NOTHING -- that is what protects the surviving source's period.

        Must run inside the caller's transaction. Returns the computed truth.

        NOTE the one deliberate exception: the `past_due` path in `update_user_subscription` keeps
        premium while closing the period (tenure pauses during failed payment). Reconcile would
        refuse to close a premium user's period, so that path stays direct -- see the comment there.
        """
        is_premium = (
            user.premium_tier is not None and SubscriptionService.is_tier_premium(user.premium_tier)
        )

        if hasattr(user, 'profile'):
            user.profile.update_profile_premium(is_premium)
            # update_profile_premium refreshes the worn mark itself (users/services/marks.py);
            # nothing further to write here -- the denorm has exactly two writers, this path
            # (through the profile) and CustomUser.save on role changes.

        from users.models import SubscriptionPeriod
        if provider_hint is not None and is_premium:
            open_period = SubscriptionPeriod.objects.filter(
                user=user, ended_at__isnull=True
            ).exists()
            if not open_period:
                recent_closed = resume and SubscriptionPeriod.objects.filter(
                    user=user, provider=provider_hint, ended_at__isnull=False,
                    ended_at__gte=timezone.now() - STRIPE_RETRY_LONG,
                ).order_by('-ended_at').first()
                if recent_closed:
                    recent_closed.ended_at = None
                    recent_closed.save(update_fields=['ended_at'])
                else:
                    try:
                        with transaction.atomic():   # or losing the race below would undo the whole change
                            SubscriptionPeriod.objects.create(
                                user=user,
                                started_at=timezone.now(),
                                provider=provider_hint,
                            )
                    except IntegrityError:
                        # Concurrent webhook won the race against `one_open_period_per_user`
                        # between our exists() and this insert. A period is open, which is all
                        # this branch wanted -- not worth a 500 and a provider retry.
                        logger.info(f"Open period already created concurrently for user {user.pk}")
        elif provider_hint is None and not is_premium:
            SubscriptionService._close_periods(user, ended_at)
        # provider_hint None + still premium: deliberately nothing.

        return is_premium

    @staticmethod
    def _tenure_end(paid_through: Optional[datetime]) -> datetime:
        """Tenure ends with the time that was paid for, not with the day we heard about it. Never before the rule
        itself began, because what a member could already see stays theirs. With no date to go by, it ends now."""
        return min(timezone.now(), max(paid_through, TENURE_RULE_FROM)) if paid_through else timezone.now()

    @staticmethod
    def shown_until(user) -> Optional[datetime]:
        """The end of the paid time that we saved when the provider stopped, or None while it goes on."""
        return user.paypal_cancel_at if user.subscription_provider == 'paypal' else user.stripe_access_until

    @staticmethod
    def given_until(user) -> Optional[datetime]:
        """Until when staff gave this member access that was not paid for, or None when that is over."""
        from users.models import MembershipEnding
        return MembershipEnding.objects.filter(
            user=user, given_back_until__gt=timezone.now()).aggregate(last=Max('given_back_until'))['last']

    @staticmethod
    def given_time_over(user_id: int) -> str:
        """What staff have to know about a member who still has only the access that was given to them, when that time
        is over and nothing automatic may end it. Empty for everybody else."""
        from users.models import MembershipEnding, SubscriptionPeriod
        last = MembershipEnding.objects.filter(user_id=user_id).aggregate(last=Max('given_back_until'))['last']
        if last is None or last > timezone.now() or SubscriptionPeriod.objects.filter(
                user_id=user_id, ended_at=None).exists():
            return ''
        return f'the access that staff gave them was until {last:%Y-%m-%d}, so end it with force deactivate'

    @staticmethod
    def take_back_given_time(user) -> None:
        """Staff have ended it, so the date must not protect a later membership."""
        from users.models import MembershipEnding
        MembershipEnding.objects.filter(user=user, given_back_until__gt=timezone.now()).update(
            given_back_until=timezone.now())

    @staticmethod
    def _unpaid_since(user) -> Optional[datetime]:
        """The saved date, once it has passed without anything ending the membership. What comes after it was not paid
        for. None for a membership that staff settle, because its tenure stays as it is."""
        saved_end = SubscriptionService.shown_until(user)
        return saved_end if saved_end and SETTLED_BY_STAFF_BEFORE <= saved_end < timezone.now() else None

    @staticmethod
    def _close_periods(user, ended_at: datetime = None) -> None:
        """Close what is open. A failed payment can have closed the latest one already, on the day we heard of it.
        That is later than the end of the paid time, so it is brought back to it."""
        from users.models import SubscriptionPeriod
        ended_at = ended_at or timezone.now()
        theirs = SubscriptionPeriod.objects.filter(user=user)
        latest = theirs.order_by('-started_at', '-pk').values_list('pk', flat=True).first()
        theirs.filter(Q(ended_at__isnull=True) | Q(pk=latest, ended_at__gt=ended_at)).update(
            ended_at=Greatest(F('started_at'), Value(ended_at)))

    @staticmethod
    @transaction.atomic
    def activate_subscription(user, tier: str, provider: str, event_type: str = None, *,
                              paypal_subscription_id: str = None, cancel_at: datetime = None) -> bool:
        """
        Activate a subscription for a user, regardless of payment provider.

        Called by both Stripe and PayPal webhook handlers when a subscription
        becomes active. Sets premium_tier, subscription_provider, updates
        profile premium status, and handles Discord notifications/roles.

        Args:
            user: CustomUser instance
            tier: Subscription tier name ('premium_monthly', 'supporter', etc.)
            provider: 'stripe' or 'paypal'
            event_type: Original webhook event type (for Discord notification logic)
            paypal_subscription_id: The PayPal subscription to link. Left out, the linked one stays.
            cancel_at: When access ends, if the subscription has already stopped

        Returns:
            bool: True if tier grants premium features
        """
        SubscriptionService.lock_member(user)
        update_fields = ['premium_tier', 'subscription_provider']
        if user.gifted_tier and not user.premium_tier:
            # A gift always comes with premium. Without it the gift was ended and its mark was left behind, and
            # keeping the mark would bring the gift back when the membership starting now ends.
            user.gifted_tier = None
            update_fields.append('gifted_tier')
            logger.warning(f"User {user.pk} had a gift mark without premium; dropped it before activating")
        if user.premium_tier and not user.subscription_provider and not user.gifted_tier:
            # Premium that no provider pays for is a gift, marked or not. The paid tier is about to overwrite
            # it, so this is the last moment it can be remembered.
            user.gifted_tier = user.premium_tier
            update_fields.append('gifted_tier')
            logger.warning(f"User {user.pk} held premium with no provider; kept it as a gift before activating")

        never_ended = bool(user.premium_tier) and user.subscription_provider == provider
        saved_end = SubscriptionService.shown_until(user)
        if saved_end and saved_end < timezone.now():
            # Nothing ended it when the paid time ran out. What starts now is a new membership, and the time in
            # between was not paid for.
            never_ended = False
            SubscriptionService._close_periods(
                user, SubscriptionService._tenure_end(SubscriptionService._unpaid_since(user)))
        user.premium_tier = tier
        user.subscription_provider = provider
        user.stripe_access_until = cancel_at if provider == 'stripe' else None
        update_fields.append('stripe_access_until')
        is_premium = SubscriptionService.is_tier_premium(tier)

        if provider == 'paypal':
            user.paypal_subscription_id = paypal_subscription_id or user.paypal_subscription_id
            user.paypal_cancel_at = cancel_at   # Normally None, which clears any previous cancellation
            update_fields += ['paypal_cancel_at', 'paypal_subscription_id']
        elif user.paypal_subscription_id or user.paypal_cancel_at:
            # Switching TO another provider: drop the stale PayPal identifiers, so the dead
            # sub's later webhooks cannot even find this user (the handler's provider guard is
            # the belt; this is the braces).
            user.paypal_subscription_id = None
            user.paypal_cancel_at = None
            update_fields += ['paypal_subscription_id', 'paypal_cancel_at']

        user.save(update_fields=update_fields)
        # Denorm + period management converge on the one truth-writer. The hint is only passed
        # when this tier actually grants features -- a non-feature tier activating must not
        # open a period, and reconcile's no-hint path handles the denorm either way.
        SubscriptionService.reconcile_premium(
            user, provider_hint=provider if is_premium else None, resume=never_ended
        )

        # Discord notification embed for new subscriptions only
        activation_events = [
            'customer.subscription.created',       # Stripe
            'BILLING.SUBSCRIPTION.ACTIVATED',       # PayPal
        ]
        if hasattr(user, 'profile') and event_type in activation_events and is_premium:
            after_commit(lambda: send_subscription_notification(user))

        if is_premium:
            SubscriptionService._give_discord_role(user)

        # Welcome email for new subscriptions (not upgrades/recoveries)
        if hasattr(user, 'profile') and event_type in activation_events and is_premium:
            tier_name = SubscriptionService.get_tier_display_name(tier)
            after_commit(lambda: SubscriptionService._send_subscription_welcome_email(user, tier_name))

        # (Premium tenure recognition now lives in the milestones app's premium_months ladder,
        # recomputed by its nightly sweep -- the legacy is_premium/subscription_months milestones
        # retired with the legacy engine.)

        return is_premium

    @staticmethod
    def _give_discord_role(user) -> None:
        """Re-applied on every activation (including renewals), so roles self-heal if the user rejoined the server
        or the bot had an outage."""
        if hasattr(user, 'profile') and user.profile.is_discord_verified and user.profile.discord_id:
            role_id = SubscriptionService._discord_role_for_tier(user.premium_tier)
            if role_id:
                after_commit(lambda p=user.profile, r=role_id: notify_bot_role_earned(p, r))

    @staticmethod
    @transaction.atomic
    def give_access(user, ending, until: datetime) -> None:
        """Give a member back what ended, until a date, although it was not paid for (`MembershipEnding`).

        The date is kept apart from the paid-until date, which stays where the payments put it. So this time earns no
        tenure and opens no period, and a subscription that starts meanwhile is a new one. The caller has locked the
        member and checked that they have no premium.
        """
        user.premium_tier = ending.tier
        user.subscription_provider = ending.provider
        user.gifted_tier = None     # a mark left without premium grants nothing, and would turn this into a gift later
        paid_until = ending.paid_through or ending.ended_at
        fields = ['premium_tier', 'subscription_provider', 'gifted_tier']
        if ending.provider == 'paypal':
            user.paypal_subscription_id, user.paypal_cancel_at = ending.subscription_id or None, paid_until
            fields += ['paypal_subscription_id', 'paypal_cancel_at']
        else:
            user.stripe_access_until = paid_until
            fields.append('stripe_access_until')
        user.save(update_fields=fields)
        ending.given_back_until = until
        ending.save(update_fields=['given_back_until'])
        SubscriptionService.reconcile_premium(user)
        SubscriptionService._give_discord_role(user)

    @staticmethod
    def _discord_role_for_tier(tier: Optional[str]) -> Optional[int]:
        """The Discord role this tier grants, or None when it grants none or the role is not configured."""
        if tier in PREMIUM_DISCORD_ROLE_TIERS:
            return settings.DISCORD_PREMIUM_ROLE or None
        if tier in SUPPORTER_DISCORD_ROLE_TIERS:
            return settings.DISCORD_PREMIUM_PLUS_ROLE or None
        return None

    @staticmethod
    @transaction.atomic
    def deactivate_subscription(user, provider: str, event_type: str = None,
                                replacement: Optional[Replacement] = None, ending: Optional[Ending] = None) -> None:
        """
        End a member's access. Called when the provider has stopped AND the paid time is over, or by staff.

        GIFTS SURVIVE THIS. A provider can only end what a provider pays for:
        - Premium with no `subscription_provider` came from us, so nothing happens, whether or not it has been
          marked with `gifted_tier`. Only staff can end it ('admin_manual').
        - A member who was given premium and then also paid goes back to the gifted tier. They still have
          access, so no "your subscription has ended" message is sent.

        SO DOES A MEMBER WHO IS STILL PAYING. With a `replacement` they move to that subscription instead.

        AND NOBODY LOSES ACCESS BEFORE THE DATE THEY WERE SHOWN, or were given by staff. Only staff can do that, and
        the provider by up to `PAYPAL_RENEWAL_MARGIN`.

        Args:
            user: CustomUser instance
            provider: 'stripe' or 'paypal'
            event_type: Original webhook event type, or 'admin_manual' for staff
            replacement: Another subscription that still covers them, if the caller found one
            ending: What the decision rests on. Required, unless staff end it
        """
        from users.models import MembershipEnding
        by_staff = event_type == 'admin_manual'
        if ending is None and not by_staff:
            raise ValueError('a membership can only end on evidence')
        SubscriptionService.lock_member(user)
        # Capture tier before clearing for cancellation email
        original_tier = user.premium_tier
        if original_tier and not user.subscription_provider and not by_staff:
            logger.warning(f"{provider} event {event_type} ignored for user {user.pk}: their premium was a gift")
            return
        if original_tier and not by_staff and SubscriptionService._kept_past(user, ending, replacement):
            logger.warning(f"{provider} event {event_type} ended nothing for user {user.pk}: they have access until "
                           f"a later date")
            return
        if replacement:
            logger.error(f"User {user.pk}'s {provider} membership ended, but another subscription still "
                         f"covers them, so that one is linked now")
            SubscriptionService.activate_subscription(
                user, replacement.tier, replacement.provider, cancel_at=replacement.cancel_at,
                paypal_subscription_id=replacement.subscription_id if replacement.provider == 'paypal' else None)
            return
        if not by_staff and settled_by_staff(ending.paid_through):
            logger.warning(f"{provider} event {event_type} ended nothing for user {user.pk}: staff settle that one")
            return
        # Only somebody who HAS premium can return to a gift. With none, a mark left behind grants nothing.
        gifted_tier = (original_tier and user.gifted_tier) or None
        ended_subscription = ending.subscription_id if ending else user.paypal_subscription_id or ''
        unpaid_since = ending.paid_through if ending else SubscriptionService._unpaid_since(user)

        user.premium_tier = gifted_tier
        user.subscription_provider = None
        user.stripe_access_until = None
        update_fields = ['premium_tier', 'subscription_provider', 'stripe_access_until']
        if provider == 'paypal':
            user.paypal_subscription_id = None
            user.paypal_cancel_at = None
            update_fields += ['paypal_subscription_id', 'paypal_cancel_at']

        user.save(update_fields=update_fields)
        tenure_until = SubscriptionService._tenure_end(unpaid_since)
        # The truth-writer, not an unconditional flip. (A post_save signal on Profile handles
        # cascading side effects of a real premium transition, e.g. deactivating premium-only
        # showcases.)
        SubscriptionService.reconcile_premium(user, ended_at=tenure_until)
        if gifted_tier:
            # Reconcile leaves periods alone while premium stays true, but a gift earns no tenure.
            SubscriptionService._close_periods(user, tenure_until)

        logger.info(f"Deactivated {provider} subscription for user {user.pk} ({event_type})")

        # Discord role removal (only the role matching the user's tier)
        if hasattr(user, 'profile') and user.profile.is_discord_verified and user.profile.discord_id:
            from trophies.services.discord_roles import notify_bot_role_removed
            profile = user.profile
            old_role = SubscriptionService._discord_role_for_tier(original_tier)
            gift_role = SubscriptionService._discord_role_for_tier(gifted_tier)
            if old_role and old_role != gift_role:
                after_commit(lambda p=profile, r=old_role: notify_bot_role_removed(p, r))
            if gift_role and old_role != gift_role:
                after_commit(lambda p=profile, r=gift_role: notify_bot_role_earned(p, r))

        if not original_tier:
            return
        if by_staff:
            SubscriptionService.take_back_given_time(user)
        farewell = MembershipEnding.NOT_NEEDED if by_staff or gifted_tier else MembershipEnding.DUE
        details = dict(user=user, tier=original_tier, event_type=event_type or '', farewell=farewell)
        if ending is None:
            # Always a record of its own, without a date: the same episode can still end by an event, if staff give
            # the membership back.
            since = f', paid until {unpaid_since:%Y-%m-%d}' if unpaid_since else ''
            MembershipEnding.objects.create(provider=provider, subscription_id=ended_subscription,
                                            evidence=f'ended by staff{since}', **details)
            return
        record, is_new = MembershipEnding.objects.get_or_create(
            provider=provider, subscription_id=ended_subscription, paid_through=ending.paid_through,
            defaults=dict(evidence=ending.evidence[:200], **details))
        if is_new and farewell == MembershipEnding.DUE:
            after_commit(lambda: SubscriptionService.say_farewell(record))
            after_commit(lambda: SubscriptionService._send_ended_notification(user, original_tier))

    @staticmethod
    def _kept_past(user, ending: Ending, replacement: Optional[Replacement]) -> bool:
        """Whether this member has access until a date that is later than what was paid for. If staff gave it, the end
        of the paid time is saved, so that what follows earns no tenure."""
        now = timezone.now()
        given, shown = SubscriptionService.given_until(user), SubscriptionService.shown_until(user)
        # Our date and PayPal's can differ by a day or two, and that little is no promise of more.
        if shown and shown <= max(now, ending.paid_through + PAYPAL_RENEWAL_MARGIN):
            shown = None
        until = max(filter(None, (given, shown)), default=None)
        if until is None or replacement and not (replacement.cancel_at and replacement.cancel_at < until):
            return False
        if given and not SubscriptionService.shown_until(user):
            SubscriptionService.keep_until(user, user.subscription_provider, ending.paid_through)
        return True

    @staticmethod
    def say_farewell(ending) -> bool:
        """Email a member that their membership has ended, and write down that it went out. One that stays DUE is
        in the membership report, and staff can send it from the admin."""
        from users.models import MembershipEnding
        from users.services.email_preference_service import EmailPreferenceService
        user = ending.user
        tier_name = SubscriptionService.get_tier_display_name(ending.tier)
        if SubscriptionService._send_subscription_cancelled_email(user, tier_name):
            ending.farewell = MembershipEnding.SENT
        elif not EmailPreferenceService.should_send_email(user, 'subscription_notifications'):
            ending.farewell = MembershipEnding.SUPPRESSED
        ending.save(update_fields=['farewell'])
        return ending.farewell != MembershipEnding.DUE

    @staticmethod
    def _send_ended_notification(user, tier: str) -> None:
        try:
            from notifications.services.notification_service import NotificationService
            NotificationService.create_notification(
                recipient=user,
                notification_type='subscription_updated',
                title="Your subscription has ended",
                message="Your premium subscription has expired. Thank you for your support! You can resubscribe anytime.",
                action_url='/support/',
                action_text='Resubscribe',
                priority='normal',
                metadata={'previous_tier': tier},
            )
        except Exception:
            logger.exception(f"Failed to create cancellation notification for user {user.pk}")

    @staticmethod
    def keep_until(user, provider: str, until: datetime) -> None:
        """The subscription has stopped, and there is paid time left. Access stays, and the page shows the date.

        A date that is still to come is never brought forward, because the member has seen it. Nothing here ends the
        membership on that date. The caller has locked the member.
        """
        field = 'paypal_cancel_at' if provider == 'paypal' else 'stripe_access_until'
        shown = getattr(user, field)
        setattr(user, field, max(until, shown) if shown and shown > timezone.now() else until)
        user.save(update_fields=[field])

    @staticmethod
    def has_active_subscription(user) -> Tuple[bool, Optional[str]]:
        """
        Check if user has an active subscription from ANY provider.

        Used as a double-subscribe guard to prevent users from subscribing
        through multiple providers simultaneously.

        Returns:
            tuple: (has_active, provider_name) e.g. (True, 'stripe') or (False, None)
        """
        # Check Stripe (include past_due to prevent double-subscribe during retry)
        if user.stripe_customer_id:
            active_stripe = Subscription.objects.filter(
                customer__id=user.stripe_customer_id,
                stripe_data__status__in=['active', 'trialing', 'past_due']
            ).exists()
            if active_stripe:
                return (True, 'stripe')

        # Check PayPal (trust our stored state, set by webhooks).
        # A CANCELLED sub -- even one with paid time left -- reports False here, mirroring how a
        # canceled Stripe row falls through the status list above: this helper answers "is there
        # a subscription that will renew", and its False during grace is what lets a cancelled
        # member re-subscribe (the storefront and checkout guard both read it). The page's grace
        # display comes from membership_status, which reads the cancel date itself.
        if user.paypal_subscription_id and user.premium_tier and user.subscription_provider == 'paypal':
            if user.paypal_cancel_at:
                return (False, None)
            return (True, 'paypal')

        return (False, None)

    @staticmethod
    def membership_status(user) -> MembershipStatus:
        """The membership page's state read: active / past_due / grace / none, read-only.

        Mirrors `update_user_subscription`'s truth without writing anything. The crucial extra
        over `has_active_subscription` is GRACE: a subscription that has stopped with paid time left
        keeps premium until the date we saved, but the boolean helper reports (False, None) --
        correct for the double-subscribe guard, wrong for a page that would tell a paying member
        they have "no active subscription". Without a saved date there is none to show.
        """
        if user.stripe_customer_id:
            sub = Subscription.objects.filter(
                customer__id=user.stripe_customer_id,
                stripe_data__status__in=['active', 'trialing'],
            ).first()
            if sub:
                data = sub.stripe_data or {}
                cancels_at = None
                if data.get('cancel_at_period_end') or data.get('cancel_at'):
                    # Portal cancels leave the sub 'active' with cancel_at_period_end; a cancel
                    # scheduled for a specific date sets cancel_at ALONE. Either way the end date
                    # is real information. `dt_timezone.utc`, never django.utils.timezone.utc
                    # (removed in Django 5.0).
                    end_ts = (data.get('cancel_at')
                              or SubscriptionService.subscription_period_end(data))
                    if end_ts:
                        cancels_at = datetime.fromtimestamp(end_ts, tz=dt_timezone.utc)
                return MembershipStatus('active', 'stripe', cancels_at=cancels_at, stripe_sub=sub)

        # The PayPal-subscriber guard, same reasoning as update_user_subscription's: for a
        # provider='paypal' user, STALE Stripe rows (the past_due/canceled sub they left behind
        # before re-subscribing via PayPal) must never claim the page. Only an ACTIVE Stripe sub
        # (checked above) outranks the PayPal read.
        if user.paypal_subscription_id and user.premium_tier and user.subscription_provider == 'paypal':
            if user.paypal_cancel_at:
                return SubscriptionService._grace(user) or MembershipStatus('none')
            return MembershipStatus('active', 'paypal')

        if user.stripe_customer_id:
            past_due = Subscription.objects.filter(
                customer__id=user.stripe_customer_id, stripe_data__status='past_due'
            ).first()
            if past_due:
                return MembershipStatus('past_due', 'stripe', stripe_sub=past_due)

            if user.premium_tier and user.subscription_provider == 'stripe' and user.stripe_access_until:
                grace = SubscriptionService._grace(user)
                if grace:
                    return grace._replace(stripe_sub=Subscription.objects.filter(
                        customer__id=user.stripe_customer_id, stripe_data__status__in=STRIPE_STOPPED
                    ).order_by(F('created').desc(nulls_last=True), '-id').first())

        return MembershipStatus('none')

    @staticmethod
    def _grace(user) -> Optional[MembershipStatus]:
        """The state of a member whose subscription has stopped: until when they keep what they have, or None when
        that is over. Time that staff gave comes on top of the time that was paid for."""
        shown, given = SubscriptionService.shown_until(user), SubscriptionService.given_until(user)
        until = max(shown, given or shown)
        if until <= timezone.now():
            return None
        return MembershipStatus('grace', user.subscription_provider, grace_until=until, given=until > shown)

    @staticmethod
    def premium_tenure(user) -> Dict:
        """Member-since and total supported time, from SubscriptionPeriod (the only tenure data on
        the site). One values_list pass; bounded per user (a handful of periods). The milestones
        metric `premium_months` delegates here -- one implementation, pinned by a parity test."""
        from users.models import SubscriptionPeriod

        now = timezone.now()
        open_until = SubscriptionService._tenure_end(SubscriptionService._unpaid_since(user))
        member_since = None
        current_started = None
        total_days = 0
        for started, ended in SubscriptionPeriod.objects.filter(user=user).values_list(
                'started_at', 'ended_at'):
            if not started:
                continue
            total_days += max(((ended or open_until) - started).days, 0)
            if member_since is None or started < member_since:
                member_since = started
            if ended is None:
                current_started = started
        return {
            'member_since': member_since,
            'current_started': current_started,
            'total_days': total_days,
            'total_months': int(total_days // 30),
        }

    @staticmethod
    def describe_billing(user, membership: MembershipStatus) -> Dict:
        """What the member pays and how often: {'amount': int|None dollars, 'cycle':
        'month'|'year'|None}. Best-effort display data -- never guessed, omitted when unknown.
        """
        amount = None
        cycle = None

        if membership.provider == 'stripe' and membership.stripe_sub is not None:
            cents, cycle = SubscriptionService.subscription_charge(membership.stripe_sub.stripe_data)
            if cents:
                # Legacy Stripe prices are not whole-dollar-guaranteed; never floor a member's
                # real price ($4.99 must not read as $4).
                amount = cents // 100 if cents % 100 == 0 else f"{cents / 100:.2f}"
            cycle = cycle or None

        elif membership.provider == 'paypal':
            from users.services.paypal_service import PayPalService
            from users.constants import (INTERVAL_TO_STRIPE, LEGACY_PLAN_ADOPTION,
                                         PAYPAL_LADDER_PLANS, SUPPORT_TIERS)

            snapshot = PayPalService.get_cached_subscription_snapshot(user.paypal_subscription_id)
            plan_id = (snapshot or {}).get('plan_id')
            if plan_id:
                mode = 'live' if settings.PAYPAL_MODE == 'live' else 'sandbox'
                for slug, intervals in PAYPAL_LADDER_PLANS.get(mode, {}).items():
                    for interval, pid in intervals.items():
                        if pid == plan_id:
                            cycle = 'month' if interval == 'monthly' else 'year'
                            tier = next((t for t in SUPPORT_TIERS if t['slug'] == slug), None)
                            if tier:
                                amount = tier['monthly'] if cycle == 'month' else tier['yearly']
                            break
                    if cycle:
                        break
            if cycle is None and plan_id:
                # ADOPTED legacy PayPal plans, keyed on the PLAN. The tier cannot answer this for
                # a migrated member: they hold `backer`, which does not say monthly or yearly.
                adopted = LEGACY_PLAN_ADOPTION.get(plan_id)
                if adopted:
                    cycle = INTERVAL_TO_STRIPE[adopted[1]]
            if cycle is None:
                # Un-migrated legacy holders, and any legacy plan absent from the adoption map.
                # Kept rather than replaced by the branch above: this also covers a snapshot miss
                # (PayPal outage, or the 60s failure marker), where dropping it would make the
                # membership page's whole Billing row VANISH for someone it used to serve.
                #
                # A MIGRATED member still falls through to omission here, because `backer` genuinely
                # cannot say which cycle they are on. That is the honest answer, and the dollar
                # figure remains something we never guess.
                cycle = {'premium_monthly': 'month', 'premium_yearly': 'year',
                         'supporter': 'month'}.get(user.premium_tier)

        return {'amount': amount, 'cycle': cycle}

    # ── Stripe-specific methods ──────────────────────────────────────────

    @staticmethod
    @transaction.atomic
    def update_user_subscription(user, event_type: str = '', standing=None,
                                 replacement: Optional[Replacement] = None) -> None:
        """
        Bring a member in line with what Stripe says.

        Our dj-stripe copy says whether they are paying now. When nothing in it is live, `standing` decides: what
        Stripe itself says was paid for (`stripe_evidence`). It is asked for before anything is locked, and
        without it nothing ends.

        Raises Unsettled when Stripe's answer settles nothing. Access stays, and the event stays visible.

        Args:
            user: CustomUser instance to update
            event_type: The Stripe event that is the reason to look
            standing: The `StripeStanding`, left out when our copy has a live subscription
            replacement: A PayPal subscription that takes over if the Stripe one has ended
        """
        SubscriptionService.lock_member(user)
        # A Stripe event must never end a PAYPAL subscriber's premium. `stripe_customer_id` is
        # kept forever, so somebody who once paid via Stripe and now pays via PayPal still routes
        # here on a late event for the long-dead Stripe subscription. Only proceed for such a user
        # when an ACTIVE Stripe sub exists (a genuine provider switch); otherwise the event is
        # stale by definition.
        mirrored = Subscription.objects.filter(customer__id=user.stripe_customer_id or '')
        if user.subscription_provider == 'paypal' and user.paypal_subscription_id:
            if not mirrored.filter(stripe_data__status='active').exists():
                logger.info(f"Stripe event {event_type} ignored for PayPal subscriber, user {user.pk}")
                return

        # `trialing` counts: Stripe grants access during a trial.
        active_sub = mirrored.filter(stripe_data__status__in=['active', 'trialing']).first()
        if active_sub:
            tier = SubscriptionService.tier_of(active_sub.stripe_data)
            if not tier:
                # They are paying for something, so neither end what they have nor call the event handled.
                logger.error(f"Stripe subscription {active_sub.id} of user {user.pk} is for a product we do not know")
                raise Unsettled('the Stripe product is not one of ours')
            SubscriptionService.activate_subscription(user, tier, 'stripe', event_type)
            return

        if mirrored.filter(stripe_data__status='past_due').exists():
            # The payment is failing and Stripe is still retrying. Keep premium, but close the
            # SubscriptionPeriod to stop milestone time accumulating during the unpaid window.
            # DELIBERATELY DIRECT, not through reconcile_premium: this is the one state where
            # premium stays TRUE while the period closes (tenure pauses during failed payment),
            # and reconcile refuses to close a premium user's period by design.
            from users.models import SubscriptionPeriod
            SubscriptionPeriod.objects.filter(
                user=user, ended_at__isnull=True
            ).update(ended_at=timezone.now())
            logger.info(f"Subscription past_due for user {user.pk}: period paused, premium retained")
            return

        if standing is not None:
            SubscriptionService._settle_stopped(user, event_type, standing, replacement)

    @staticmethod
    def _settle_stopped(user, event_type: str, standing, replacement: Optional[Replacement]) -> None:
        """Nothing in our copy is live. Keep, give or end access by what was paid for."""
        verdict, subscription = standing
        has_membership = bool(user.premium_tier and user.subscription_provider)
        pays_here = has_membership and user.subscription_provider == 'stripe'
        status = (subscription or {}).get('status')

        if verdict.answer == UNKNOWN or status in STRIPE_LIVE:
            # A checkout that our copy has not caught up with is followed by the subscription's own events.
            if event_type == 'invoice.paid' or (pays_here and event_type != 'checkout.session.completed'):
                raise Unsettled('Stripe has a live subscription that our copy does not show' if status in STRIPE_LIVE
                                else f'Stripe does not settle what was paid for ({verdict.reason})')
        elif verdict.answer == KEEP:
            if pays_here:
                SubscriptionService.keep_until(user, 'stripe', verdict.until)
            elif event_type in STRIPE_STARTS and not has_membership:
                tier = SubscriptionService.tier_of(subscription)
                if not tier:
                    raise Unsettled('the Stripe product is not one of ours')
                SubscriptionService.activate_subscription(user, tier, 'stripe', event_type, cancel_at=verdict.until)
        elif verdict.answer == END and pays_here and event_type not in STRIPE_STARTS:
            SubscriptionService.deactivate_subscription(
                user, 'stripe', event_type, replacement, stripe_ending(standing))

    @staticmethod
    def resolve_tier_from_ladder_price(price_id):
        """Reverse of `resolve_ladder_price_id`: a Stripe PRICE id back to its ladder slug, both
        modes. The webhook fallback when product-id recovery misses -- an active subscription on a
        ladder price is a paying supporter regardless of what the product map knows."""
        if not price_id:
            return None
        from users.constants import STRIPE_LADDER_PRICES
        for mode_map in STRIPE_LADDER_PRICES.values():
            for slug, intervals in mode_map.items():
                if price_id in (intervals.get('monthly'), intervals.get('yearly')):
                    return slug
        return None

    @staticmethod
    def resolve_ladder_price_id(tier: str, interval: str, is_live: bool):
        """Ladder (slug, interval) -> Stripe price id, or None when unconfigured.

        Deliberately SEPARATE from `get_price_ids`/`get_prices_from_stripe`: those raise on one
        missing id and their caller degrades EVERYTHING on a miss, which is the right shape for the
        three legacy tiers that must all exist together and the wrong shape for a ladder that fills
        in one bootstrap run at a time.
        """
        from users.constants import STRIPE_LADDER_PRICES
        mode = 'live' if is_live else 'test'
        return (STRIPE_LADDER_PRICES.get(mode, {}).get(tier) or {}).get(interval) or None

    @staticmethod
    def get_price_ids(is_live: bool) -> Dict[str, str]:
        """
        Get Stripe price IDs for the current mode.

        Args:
            is_live: True for live mode, False for test mode

        Returns:
            dict: Mapping of tier names to price IDs
        """
        mode = 'live' if is_live else 'test'
        return STRIPE_PRICES.get(mode, {})

    @staticmethod
    def get_prices_from_stripe(is_live: bool) -> Dict[str, Price]:
        """
        Fetch Price objects from djstripe for all tiers.

        Args:
            is_live: True for live mode, False for test mode

        Returns:
            dict: Mapping of tier names to djstripe Price objects

        Raises:
            Price.DoesNotExist: If any price is not found
        """
        price_ids = SubscriptionService.get_price_ids(is_live)
        prices = {}

        for tier, price_id in price_ids.items():
            prices[tier] = Price.objects.get(id=price_id)

        return prices

    @staticmethod
    def create_checkout_session(user, tier: str, success_url: str, cancel_url: str,
                                interval: str = 'monthly') -> str:
        """
        Create a Stripe checkout session for a subscription.

        Args:
            user: CustomUser instance
            tier: Subscription tier ('premium_monthly', 'supporter', etc.)
            success_url: URL to redirect to after successful payment
            cancel_url: URL to redirect to if payment is canceled

        Returns:
            str: Stripe checkout session URL

        Raises:
            ValueError: If tier is invalid or price not found
            stripe.error.StripeError: If Stripe API call fails
        """
        is_live = settings.STRIPE_MODE == 'live'

        from users.constants import LADDER_SLUGS
        if tier in LADDER_SLUGS:
            # Ladder branch: (slug, interval) -> its own price. The legacy branch below is untouched
            # so the three grandfathered tiers keep renewing forever; they simply are not offered.
            price_id = SubscriptionService.resolve_ladder_price_id(tier, interval, is_live)
            if not price_id:
                raise ValueError(f"Ladder tier not configured: {tier}/{interval}")
            price = Price.objects.get(id=price_id)
        else:
            prices = SubscriptionService.get_prices_from_stripe(is_live)
            if tier not in prices:
                raise ValueError(f"Invalid tier: {tier}")
            price = prices[tier]

        # Get or create Stripe customer
        customer, created = Customer.get_or_create(subscriber=user)
        if created:
            customer.email = user.email
            customer.save()

        # Update user's stored customer ID
        user.stripe_customer_id = customer.id
        user.save(update_fields=['stripe_customer_id'])

        # Create checkout session
        session = stripe.checkout.Session.create(
            customer=customer.id,
            payment_method_types=['card', 'us_bank_account', 'amazon_pay', 'cashapp', 'link'],
            line_items=[{'price': price.id, 'quantity': 1}],
            mode='subscription',
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={'tier': tier, 'interval': interval},
        )

        return session.url

    # ── Payment failure and cancellation notifications ───────────────────

    @staticmethod
    def _send_payment_failed_email(user, is_final_warning: bool, triggered_by: str = 'webhook',
                                   tier: str = None) -> bool:
        """
        Send payment failure email via EmailService.

        Args:
            user: CustomUser instance
            is_final_warning: True for final attempt (premium at risk), False for first warning
            triggered_by: Origin of the email ('webhook', 'admin_manual', etc.)
            tier: The tier it is about, when the member has already lost it

        Returns:
            bool: True if email was sent successfully
        """
        from users.services.email_preference_service import EmailPreferenceService
        from core.services.email_service import EmailService

        tier = tier or user.premium_tier
        email_type = 'payment_failed_final' if is_final_warning else 'payment_failed'
        subject = (
            "Action Required: Your PlatPursuit subscription is at risk"
            if is_final_warning
            else "Heads up: We couldn't process your payment"
        )

        if not EmailPreferenceService.should_send_email(user, 'subscription_notifications'):
            logger.info(f"Skipping payment failed email for user {user.pk}: preference disabled")
            EmailService.log_suppressed(email_type, user, subject, triggered_by)
            return False

        # Generate billing portal URL for Stripe users, fallback to management page
        portal_url = f"{settings.SITE_URL}{reverse('subscription_management')}"
        if user.stripe_customer_id:
            try:
                portal_session = stripe.billing_portal.Session.create(
                    customer=user.stripe_customer_id,
                    return_url=f"{settings.SITE_URL}{reverse('subscription_management')}",
                )
                portal_url = portal_session.url
            except stripe.error.StripeError:
                logger.exception("Failed to create billing portal session for payment failed email")

        tier_name = SubscriptionService.get_tier_display_name(tier) if tier else 'Premium'
        username = user.profile.psn_username if hasattr(user, 'profile') else user.email.split('@')[0]

        context = {
            'username': username,
            'is_final_warning': is_final_warning,
            'portal_url': portal_url,
            'tier_name': tier_name,
            'site_url': settings.SITE_URL,
            # From the shared constant: the hand-written what-you-lose list threatened retired
            # perks (themes, premium checklists) on a dunning email.
            'premium_perks': PREMIUM_PERKS,
        }

        try:
            sent = EmailService.send_html_email(
                subject=subject,
                to_emails=[user.email],
                template_name='emails/payment_failed.html',
                context=context,
                log_email_type=email_type,
                log_user=user,
                log_triggered_by=triggered_by,
                log_metadata={'is_final_warning': is_final_warning},
            )
            if sent:
                logger.info(f"Sent payment failed email to user {user.pk} (final={is_final_warning})")
            return sent > 0
        except Exception:
            logger.exception(f"Failed to send payment failed email to user {user.pk}")
            return False

    @staticmethod
    def _send_payment_failed_notification(
        user, attempt_count: int, is_final: bool,
        next_retry_at=None, triggered_by: str = 'webhook',
    ) -> None:
        """
        Send in-app notification for payment failure.

        Args:
            user: CustomUser instance
            attempt_count: Which payment attempt failed
            is_final: True if Stripe has given up retrying
            next_retry_at: Unix timestamp of next Stripe retry (or None)
            triggered_by: Origin ('webhook', 'admin_manual', etc.)
        """
        from notifications.services.notification_service import NotificationService

        if is_final:
            title = "Payment failed: subscription at risk"
            message = (
                "We were unable to process your payment after multiple attempts. "
                "Please update your payment method to keep your premium features."
            )
            priority = 'urgent'
        else:
            title = "Payment issue with your subscription"
            message = (
                f"We couldn't process your latest payment (attempt {attempt_count}). "
                "We'll retry automatically, but you may want to check your payment method."
            )
            priority = 'high'

        try:
            NotificationService.create_notification(
                recipient=user,
                notification_type='payment_failed',
                title=title,
                message=message,
                action_url=reverse('subscription_management'),
                action_text='Manage Subscription',
                icon='💳',
                priority=priority,
                metadata={
                    'attempt_count': attempt_count,
                    'is_final': is_final,
                    'next_retry_at': next_retry_at,
                    'triggered_by': triggered_by,
                },
            )
        except Exception:
            logger.exception(f"Failed to create payment failed notification for user {user.pk}")

    @staticmethod
    def _send_subscription_cancelled_email(user, tier_name: str, triggered_by: str = 'webhook') -> bool:
        """
        Send farewell email when a subscription ends.

        Args:
            user: CustomUser instance
            tier_name: Display name of the tier that just ended
            triggered_by: Origin of the email ('webhook', 'admin_manual', etc.)

        Returns:
            bool: True if email was sent successfully
        """
        from users.services.email_preference_service import EmailPreferenceService
        from core.services.email_service import EmailService

        subject = "We're sorry to see you go"

        if not EmailPreferenceService.should_send_email(user, 'subscription_notifications'):
            logger.info(f"Skipping cancellation email for user {user.pk}: preference disabled")
            EmailService.log_suppressed('subscription_cancelled', user, subject, triggered_by)
            return False

        username = user.profile.psn_username if hasattr(user, 'profile') else user.email.split('@')[0]

        context = {
            'username': username,
            'tier_name': tier_name,
            'subscribe_url': f"{settings.SITE_URL}{reverse('support_hub')}",
            'site_url': settings.SITE_URL,
            'premium_perks': PREMIUM_PERKS,
        }

        try:
            sent = EmailService.send_html_email(
                subject=subject,
                to_emails=[user.email],
                template_name='emails/subscription_cancelled.html',
                context=context,
                log_email_type='subscription_cancelled',
                log_user=user,
                log_triggered_by=triggered_by,
            )
            if sent:
                logger.info(f"Sent subscription cancelled email to user {user.pk}")
            return sent > 0
        except Exception as error:
            # By name only: the text of a mail error quotes the address.
            logger.error(f"Failed to send cancellation email to user {user.pk}: {type(error).__name__}")
            return False

    @staticmethod
    def handle_payment_failed(user, invoice_data: dict) -> None:
        """
        Handle a Stripe invoice.payment_failed event.

        Sends in-app notifications on every attempt and emails on first
        failure and final warning only. Stores Stripe's next retry timestamp
        in notification metadata for the admin dashboard.

        Args:
            user: CustomUser instance
            invoice_data: Stripe Invoice object data
        """
        attempt_count = invoice_data.get('attempt_count', 1)
        next_attempt = invoice_data.get('next_payment_attempt')
        is_first = (attempt_count == 1)
        is_final = (next_attempt is None and attempt_count > 1)   # Stripe can leave the date out of the first one

        logger.info(
            f"Payment failed for user {user.pk}: attempt {attempt_count}, "
            f"next_attempt={'none' if next_attempt is None else 'scheduled'}"
        )
        if is_final and user.gifted_tier:
            logger.info(f"No final warning for user {user.pk}: they keep the premium they were given")
            return

        # In-app notification on every attempt (includes next retry timestamp for dashboard)
        SubscriptionService._send_payment_failed_notification(
            user, attempt_count, is_final, next_retry_at=next_attempt,
        )

        # Email only on first failure or final warning
        if is_first or is_final:
            SubscriptionService._send_payment_failed_email(user, is_final)

    # ── Payment action required (3D Secure / SCA) ───────────────────────

    @staticmethod
    def handle_payment_action_required(user, invoice_data: dict) -> None:
        """
        Handle a Stripe invoice.payment_action_required event.

        Fires when a payment needs customer authentication (3D Secure / SCA).
        Sends a single notification and email directing the user to complete
        verification. No subscription status change: premium stays active.

        Args:
            user: CustomUser instance
            invoice_data: Stripe Invoice object data
        """
        invoice_url = invoice_data.get('hosted_invoice_url', '')
        if not invoice_url:
            logger.warning(f"No hosted_invoice_url in payment_action_required event for user {user.pk}")
            invoice_url = f"{settings.SITE_URL}{reverse('subscription_management')}"

        logger.info(f"Payment action required for user {user.pk}")   # never the URL: it opens the invoice

        SubscriptionService._send_payment_action_required_notification(user, invoice_url)
        SubscriptionService._send_payment_action_required_email(user, invoice_url)

    @staticmethod
    def _send_payment_action_required_notification(
        user, invoice_url: str, triggered_by: str = 'webhook',
    ) -> None:
        """
        Send in-app notification when a payment requires customer authentication.

        Args:
            user: CustomUser instance
            invoice_url: Stripe hosted invoice URL for completing 3D Secure
            triggered_by: Origin ('webhook', 'admin_manual', etc.)
        """
        from notifications.services.notification_service import NotificationService

        try:
            NotificationService.create_notification(
                recipient=user,
                notification_type='payment_action_required',
                title="Payment verification needed",
                message=(
                    "Your bank requires an extra verification step to process "
                    "your latest subscription payment. This usually takes less "
                    "than a minute."
                ),
                action_url=reverse('subscription_management'),
                action_text='Manage Subscription',
                icon='\U0001f510',
                priority='normal',
                metadata={
                    'invoice_url': invoice_url,
                    'triggered_by': triggered_by,
                },
            )
        except Exception:
            logger.exception(f"Failed to create payment action required notification for user {user.pk}")

    @staticmethod
    def _send_payment_action_required_email(
        user, invoice_url: str, triggered_by: str = 'webhook',
    ) -> bool:
        """
        Send email when a payment requires customer authentication (3D Secure / SCA).

        Args:
            user: CustomUser instance
            invoice_url: Stripe hosted invoice URL where the customer completes authentication
            triggered_by: Origin of the email ('webhook', 'admin_manual', etc.)

        Returns:
            bool: True if email was sent successfully
        """
        from users.services.email_preference_service import EmailPreferenceService
        from core.services.email_service import EmailService

        subject = "Quick step needed to complete your payment"

        if not EmailPreferenceService.should_send_email(user, 'subscription_notifications'):
            logger.info(f"Skipping payment action required email for user {user.pk}: preference disabled")
            EmailService.log_suppressed('payment_action_required', user, subject, triggered_by)
            return False

        tier_name = SubscriptionService.get_tier_display_name(user.premium_tier) if user.premium_tier else 'Premium'
        username = user.profile.psn_username if hasattr(user, 'profile') else user.email.split('@')[0]

        context = {
            'username': username,
            'invoice_url': invoice_url,
            'tier_name': tier_name,
            'site_url': settings.SITE_URL,
        }

        try:
            sent = EmailService.send_html_email(
                subject=subject,
                to_emails=[user.email],
                template_name='emails/payment_action_required.html',
                context=context,
                log_email_type='payment_action_required',
                log_user=user,
                log_triggered_by=triggered_by,
                log_metadata={'invoice_url': invoice_url},
            )
            if sent:
                logger.info(f"Sent payment action required email to user {user.pk}")
            return sent > 0
        except Exception:
            logger.exception(f"Failed to send payment action required email to user {user.pk}")
            return False

    # ── Positive lifecycle emails ─────────────────────────────────────────

    @staticmethod
    def _welcome_supporter_mark(user):
        """The supporter mark to SHOW in the welcome email, or None to skip the panel.

        Two decisions, each made where the site already makes it:

        GATE on the `display_mark` denorm, so the panel appears only when the site will really
        draw stars beside this name. Service marks outrank the ladder in `resolve_display_mark`,
        so a staff or mod subscriber keeps wearing the wrench or the shield, and showing them
        stars would promise a mark no page will ever draw.

        Ordering, and it is NOT universal: `activate_subscription` runs `reconcile_premium` (which
        refreshes the denorm) inside its transaction and sends this email after, so both webhook
        paths are correct. The admin resend in `api/subscription_admin_views.py` runs no reconcile,
        so if a tier was set by hand without the premium flag following, `display_mark` is still ''
        and the panel is skipped. That errs the right way -- the site draws no mark for that member
        either, so a missing panel is the truth -- but do not read this as "the denorm is always
        fresh".

        DISPLAY from `worn_level_dict`, the shape every other level-tinted surface consumes, so
        the legacy naming rule comes along for free: a grandfathered tier wears the price-nearest
        level's colour and stars but keeps the name it BOUGHT. Deriving the name from the worn
        slug instead would tell a `supporter` subscriber they are a "Sponsor", a tier they never
        bought and whose price they never paid.
        """
        from users.services.marks import mark_style, worn_level_dict

        profile = getattr(user, 'profile', None)
        if profile is None:
            return None
        mark = mark_style(profile.display_mark)
        if not mark or mark.get('kind') != 'supporter':
            return None
        return worn_level_dict(user.premium_tier)

    @staticmethod
    def _send_subscription_welcome_email(user, tier_name: str, triggered_by: str = 'webhook') -> bool:
        """
        Send welcome email when a user first subscribes.

        Args:
            user: CustomUser instance
            tier_name: Display name of the tier they subscribed to
            triggered_by: Origin of the send (webhook, admin_manual, etc.)

        Returns:
            bool: True if email was sent successfully
        """
        from users.services.email_preference_service import EmailPreferenceService
        from core.services.email_service import EmailService

        subject = "Welcome to PlatPursuit Premium!"

        if not EmailPreferenceService.should_send_email(user, 'subscription_notifications'):
            logger.info(f"Skipping welcome email for user {user.pk}: preference disabled")
            EmailService.log_suppressed('subscription_welcome', user, subject, triggered_by)
            return False

        profile = getattr(user, 'profile', None)
        # Display casing, not the lowercased column: this email now SHOWS the name wearing its
        # mark, and a mark is the name as you earned it plus a glyph.
        username = (
            (profile.display_psn_username or profile.psn_username) if profile
            else user.email.split('@')[0]
        )

        context = {
            'username': username,
            'tier_name': tier_name,
            'site_url': settings.SITE_URL,
            'profile_url': f"{settings.SITE_URL}{reverse('profile_detail', args=[user.profile.psn_username])}" if profile else settings.SITE_URL,
            # The perk list renders from the shared constant (the hand-written copy sold four
            # retired perks on the first email a member ever read).
            'premium_perks': PREMIUM_PERKS,
            # The email sold the Discord perk with no way to get there.
            'discord_url': getattr(settings, 'DISCORD_INVITE_URL', ''),
            # The "Site-wide marker" perk, shown rather than described. None for a staff or mod
            # subscriber: service marks take precedence over the ladder, so what they WEAR is
            # still the wrench or the shield, and showing them stars would be a lie.
            'mark': SubscriptionService._welcome_supporter_mark(user),
        }

        try:
            sent = EmailService.send_html_email(
                subject=subject,
                to_emails=[user.email],
                template_name='emails/subscription_welcome.html',
                context=context,
                log_email_type='subscription_welcome',
                log_user=user,
                log_triggered_by=triggered_by,
            )
            if sent:
                logger.info(f"Sent welcome email to user {user.pk}")
            return sent > 0
        except Exception:
            logger.exception(f"Failed to send welcome email to user {user.pk}")
            return False

    @staticmethod
    def _send_payment_succeeded_email(user, tier_name: str, triggered_by: str = 'webhook') -> bool:
        """
        Send payment confirmation email on a successful PayPal renewal, or when staff resend it.

        Args:
            user: CustomUser instance
            tier_name: Display name of the subscription tier
            triggered_by: Origin of the send (webhook, admin_manual, etc.)

        Returns:
            bool: True if email was sent successfully
        """
        from users.services.email_preference_service import EmailPreferenceService
        from core.services.email_service import EmailService

        subject = "Payment confirmed for your PlatPursuit subscription"

        if not EmailPreferenceService.should_send_email(user, 'subscription_notifications'):
            logger.info(f"Skipping payment succeeded email for user {user.pk}: preference disabled")
            EmailService.log_suppressed('payment_succeeded', user, subject, triggered_by)
            return False

        username = user.profile.psn_username if hasattr(user, 'profile') else user.email.split('@')[0]

        context = {
            'username': username,
            'tier_name': tier_name,
            'manage_url': f"{settings.SITE_URL}{reverse('subscription_management')}",
            'site_url': settings.SITE_URL,
        }

        try:
            sent = EmailService.send_html_email(
                subject=subject,
                to_emails=[user.email],
                template_name='emails/payment_succeeded.html',
                context=context,
                log_email_type='payment_succeeded',
                log_user=user,
                log_triggered_by=triggered_by,
            )
            if sent:
                logger.info(f"Sent payment succeeded email to user {user.pk}")
            return sent > 0
        except Exception:
            logger.exception(f"Failed to send payment succeeded email to user {user.pk}")
            return False

    # ── Stripe webhook handling ───────────────────────────────────────────

    @staticmethod
    def handle_webhook_event(event_type: str, event_data: dict, standing=None,
                             replacement: Optional[Replacement] = None, collecting: bool = False) -> bool:
        """
        Process Stripe webhook events.

        Handles:
        - checkout.session.completed
        - customer.subscription.* (every kind)
        - invoice.paid (gives or confirms access, never ends it, and sends nothing)
        - invoice.payment_failed (says so, if the member's access depends on it and Stripe has not given up)
        - invoice.payment_action_required

        Errors are the caller's: the webhook has to know that an event was not handled. Nothing here calls Stripe
        or sends anything before the change is saved.

        Args:
            event_type: Stripe event type
            event_data: Event data from Stripe
            standing: What Stripe says was paid for, if nothing in our copy is live
            replacement: A PayPal subscription that takes over if this event ends the membership
            collecting: Whether Stripe still tries to collect the payment that failed, for a member of ours

        Returns:
            bool: False when there was nothing to do, because it is another kind of event or names no member
        """
        notices = {
            'invoice.payment_failed': SubscriptionService.handle_payment_failed,
            # 3D Secure / SCA authentication needed
            'invoice.payment_action_required': SubscriptionService.handle_payment_action_required,
        }
        if not decides_membership(event_type) and event_type not in notices:
            return False

        customer_id = event_data.get('customer')
        if not customer_id:
            logger.warning(f"No customer_id in webhook event {event_type}")
            return False

        from users.models import CustomUser
        try:
            user = CustomUser.objects.get(stripe_customer_id=customer_id)
        except CustomUser.DoesNotExist:
            logger.warning(f"No user found with stripe_customer_id {customer_id}")
            if event_type.startswith('customer.subscription.'):
                after_commit(lambda: SubscriptionService._self_heal_orphaned_stripe_sub(
                    event_type, event_data, customer_id))
            return False

        if decides_membership(event_type):
            SubscriptionService.update_user_subscription(user, event_type, standing, replacement)
            logger.info(f"Updated subscription for user {user.pk} from webhook {event_type}")
        if event_type == 'invoice.payment_failed' and not collecting:
            logger.info(f"No message to user {user.pk} about a failed payment: nobody is collecting it any more")
        elif event_type in notices:
            after_commit(lambda: notices[event_type](user, event_data))
        return True

    @staticmethod
    def _self_heal_orphaned_stripe_sub(event_type: str, event_data: dict, customer_id: str) -> None:
        """Cancel a LIVE subscription whose user no longer exists (the account-deletion race:
        checkout approved seconds before deletion, activation webhook landed after). Left alone
        it would bill forever with no site-side cancel path.

        Deliberately narrow -- every guard here is protecting a PAYING member from a wrongful
        cancellation, and the whole thing sits behind a default-off flag (house pattern for
        side-effecting background behaviour; a staging clone receiving real webhooks against an
        incomplete users table must not cancel real subscriptions):
        - Only subscription lifecycle events, whose payload IS the subscription (id + status).
          checkout.session.completed is skipped: its subscription.created follows and heals.
        - Only when the event's own status is non-terminal (nothing to cancel otherwise, and
          cancelling a canceled sub raises). `incomplete` is deliberately absent: that is the
          status a brand-new checkout occupies during SCA, it self-expires in 23 hours, and
          cancelling it buys nothing.
        - POSITIVE evidence only: the local Customer row must EXIST with subscriber NULL. Our
          checkout creates the row synchronously with subscriber set, and account deletion
          SET_NULLs it -- so exists-with-null is the deletion race's exact fingerprint. A row
          with a subscriber is the duplicate-customer case the membership report lists (a PAYING
          member), and a MISSING row is a customer we know nothing about (dashboard-created,
          imported, a mirror gap) -- absence of knowledge is not proof of orphanhood, so both
          cases log and leave it to the membership report.
        The initial invoice is already paid in this race, so the log line carries
        latest_invoice for a by-hand refund. `audit_subscription_status` lists a live
        subscription with no member, so a failure here still comes to light.
        """
        if not getattr(settings, 'PAYMENT_SELF_HEAL_ENABLED', False):
            logger.warning(
                f"Self-heal disabled: sub {event_data.get('id')} under unknown customer "
                f"{customer_id} left for the membership report to list")
            return
        if event_type not in ('customer.subscription.created', 'customer.subscription.updated'):
            return
        sub_id = event_data.get('id')
        status = event_data.get('status')
        if not sub_id or status not in ('active', 'trialing', 'past_due', 'unpaid'):
            return
        known = Customer.objects.filter(id=customer_id).values_list('subscriber_id', flat=True).first()
        if known is None and not Customer.objects.filter(id=customer_id).exists():
            logger.error(
                f"Sub {sub_id} under customer {customer_id} which the mirror does not know at "
                f"all; NOT cancelling (no positive orphan evidence) -- the membership report will list it")
            return
        if known is not None:
            logger.warning(
                f"Sub {sub_id} under unknown customer {customer_id} has a djstripe subscriber; "
                f"leaving it for the membership report (duplicate-customer case, NOT an orphan)")
            return
        try:
            stripe.Subscription.cancel(sub_id)
            logger.error(
                f"SELF-HEAL: cancelled orphaned Stripe sub {sub_id} (customer {customer_id}, "
                f"status {status}, latest_invoice {event_data.get('latest_invoice')}) -- its "
                f"user no longer exists (account-deletion race); refund the invoice by hand")
        except Exception:
            logger.exception(
                f"SELF-HEAL FAILED for orphaned Stripe sub {sub_id}; the membership "
                f"report will list it for a hand-cancel")
