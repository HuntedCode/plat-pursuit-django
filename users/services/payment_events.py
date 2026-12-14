"""Handles each event a payment provider sends us exactly once, and keeps the ones that could not be handled.

Both webhook views check the signature and hand the event to `process`. What it does, in this order:

  1. Saves a `PaymentEvent` row, before anything else and on its own, so no later failure can take it away.
  2. Asks the provider what it needs to know. Nothing is locked while that happens.
  3. Locks the event and the member, makes the change and marks the event as completed, in ONE transaction. So
     the membership and the event always agree, whatever goes wrong in between.

Only then does the provider hear that the event arrived. Any failure before that is answered with an error, and
the provider sends the event again (Stripe and PayPal both do so for about three days). After that the event
stays in the table and the membership report lists it. Nothing here retries by itself.
"""
import logging
from typing import NamedTuple, Optional

from django.db import transaction
from django.db.models import Exists, F, OuterRef
from django.utils import timezone
from djstripe.models import Event as StripeMirrorEvent, Subscription

from users.models import CustomUser, PaymentEvent
from users.services.access_rule import END, STRIPE_LIVE
from users.services.paypal_service import ACTIVATED, PAID, Facts, PayPalService
from users.services.stripe_evidence import StripeStanding, still_collecting, stripe_standing
from users.services.subscription_service import (
    MEMBERSHIP_FIELDS, STRIPE_STARTS, Replacement, SubscriptionService, Unsettled, decides_membership,
)

logger = logging.getLogger('psn_api')

#: How often to start over when the membership changed between asking the provider and taking the lock.
ROUNDS = 3


class MembershipChanged(Exception):
    """Things changed while the provider was being asked, so the answer may no longer fit."""


class StripeFacts(NamedTuple):
    """What was found out before anything was locked."""
    goes_on: bool                               # our copy has a live subscription for this customer
    standing: Optional[StripeStanding] = None   # asked for only when it has none: what was paid for
    replacement: Optional[Replacement] = None   # looked for only when the paid time is over
    collecting: bool = False                    # asked for only when a member's payment failed


class StripeEvent:
    """A verified Stripe event, as parsed JSON (dj-stripe cannot read the SDK's own object)."""
    provider = 'stripe'

    def __init__(self, payload: dict):
        self.payload = payload
        self.id = payload['id']
        self.type = payload['type']
        self.resource = payload['data']['object']
        self.is_donation = (self.type == 'checkout.session.completed'
                            and (self.resource.get('metadata') or {}).get('type') == 'fundraiser_donation')

    @property
    def subscription_id(self) -> str:
        if self.type.startswith('customer.subscription.'):
            return self.resource['id']
        details = (self.resource.get('parent') or {}).get('subscription_details') or {}
        return self.resource.get('subscription') or details.get('subscription') or ''

    def member(self) -> Optional[CustomUser]:
        customer_id = self.resource.get('customer')
        if self.is_donation or not customer_id:
            return None
        return CustomUser.objects.filter(stripe_customer_id=customer_id).first()

    def refresh(self) -> None:
        """Bring our copy of Stripe's data up to date, which is what the change is worked out from."""
        seen_before = StripeMirrorEvent.objects.filter(id=self.id).exists()
        stored = StripeMirrorEvent.process(self.payload)
        if seen_before:
            # dj-stripe only refreshes the copy the first time it sees an event, and this is a later attempt.
            stored.invoke_webhook_handlers()

    def _goes_on(self) -> bool:
        return Subscription.objects.filter(customer__id=self.resource.get('customer') or '',
                                           stripe_data__status__in=STRIPE_LIVE).exists()

    def prepare(self, member: Optional[CustomUser]) -> StripeFacts:
        self.refresh()
        goes_on = self._goes_on()
        if self.type == 'invoice.payment_failed':
            return StripeFacts(goes_on, collecting=bool(
                member is not None and member.premium_tier and member.subscription_provider == 'stripe'
                and still_collecting(self.resource['customer'], self.subscription_id)))
        if goes_on or member is None or member.subscription_provider == 'paypal' or not decides_membership(self.type):
            return StripeFacts(goes_on)
        standing = stripe_standing(member)
        ends = (standing.verdict.answer == END and member.subscription_provider == 'stripe'
                and self.type not in STRIPE_STARTS)
        return StripeFacts(goes_on, standing, PayPalService.find_replacement(member) if ends else None)

    def apply(self, facts: StripeFacts) -> bool:
        if self.is_donation:
            from fundraiser.services.donation_service import DonationService
            return DonationService.handle_stripe_payment_completed(self.resource)
        handled = SubscriptionService.handle_webhook_event(
            self.type, self.resource, facts.standing, facts.replacement, facts.collecting)
        if self._goes_on() != facts.goes_on:
            # Another event refreshed the copy, and the change may already rest on that. If the membership ended by
            # it, nobody has looked for a replacement. Compared last, and raising undoes the change.
            raise MembershipChanged("our copy of Stripe's data kept changing at the same moment")
        return handled


class PayPalEvent:
    """A verified PayPal event. `event_id` is the event's own id, or the delivery's when it has none."""
    provider = 'paypal'

    def __init__(self, payload: dict, event_id: str):
        self.id = event_id
        self.type = payload.get('event_type') or ''
        self.resource = payload.get('resource') or {}

    @property
    def subscription_id(self) -> str:
        return PayPalService.subscription_of(self.type, self.resource)

    def member(self) -> Optional[CustomUser]:
        return PayPalService.member_for(self.type, self.resource)

    def refresh(self) -> None:
        """Nothing to do: we keep no copy of PayPal's data."""

    def prepare(self, member: Optional[CustomUser]) -> Facts:
        return PayPalService.gather_facts(self.type, self.resource)

    def apply(self, facts: Facts) -> bool:
        if self.type == 'CHECKOUT.ORDER.APPROVED':
            logger.info(f"PayPal order approved (capture pending): {self.resource.get('id')}")
            return True
        if self.type == 'PAYMENT.CAPTURE.COMPLETED':
            from fundraiser.services.donation_service import DonationService
            return DonationService.handle_paypal_capture_completed(self.resource)
        return PayPalService.handle_webhook_event(self.type, self.resource, facts)


def process(event) -> bool:
    """Handle an event. True when it is done, now or earlier. False when the provider has to send it again."""
    record = None
    try:
        record, _ = PaymentEvent.objects.get_or_create(
            provider=event.provider, event_id=event.id,
            defaults={'event_type': event.type, 'subscription_id': event.subscription_id})
        if record.completed_at:
            logger.info(f"{event.provider} event {event.id} was already handled")
            return True
        # Cleared until this attempt fails too, so an empty reason on an open event means it was interrupted.
        PaymentEvent.objects.filter(pk=record.pk).update(attempts=F('attempts') + 1, last_error='')
        for attempt in range(1, ROUNDS + 1):
            try:
                if not _handle(event, record.pk):
                    # Our refresh may have saved an older state than the delivery that finished had read.
                    event.refresh()
                return True
            except MembershipChanged:
                if attempt == ROUNDS:
                    raise
    except Exception as error:
        logger.exception(f"{event.provider} event {event.id} ({event.type}) was not handled, "
                         f"so it has to be sent again")
        return record is not None and _completed_after_all(record.pk, error)


def unfinished_events():
    """Events that are still open, unless a later one of the same kind for that subscription was finished. One that
    staff closed says nothing about the others."""
    finished_later = PaymentEvent.objects.filter(
        provider=OuterRef('provider'), event_type=OuterRef('event_type'),
        subscription_id=OuterRef('subscription_id'), received_at__gt=OuterRef('received_at'),
        completed_at__isnull=False).exclude(subscription_id='').exclude(result=PaymentEvent.CLOSED)
    return PaymentEvent.objects.filter(~Exists(finished_later), completed_at__isnull=True)


def _handle(event, record_id: int) -> bool:
    """One attempt. False when another delivery of the same event has finished it."""
    member = event.member()
    before = membership_state(member)
    if member is not None:
        PaymentEvent.objects.filter(pk=record_id).update(user=member)   # so a failure can be traced to them
    prepared = event.prepare(member)
    with transaction.atomic():
        record = PaymentEvent.objects.select_for_update().get(pk=record_id)
        if record.completed_at:
            return False
        member = event.member()
        if member is not None:
            SubscriptionService.lock_member(member)
        if membership_state(member) != before:
            raise MembershipChanged('the membership kept changing at the same moment')
        linked = member.paypal_subscription_id if member else None
        handled = event.apply(prepared)

        record.user = member
        record.result = PaymentEvent.HANDLED if handled else PaymentEvent.IGNORED
        record.unlinked_subscription_id = _unlinked_by(event, member, linked, handled)
        record.completed_at = timezone.now()
        record.save()
    return True


def membership_state(member: Optional[CustomUser]) -> Optional[tuple]:
    """Everything a decision about this member rests on. The count notices an event that changed no field."""
    if member is None:
        return None
    return (member.pk, *(getattr(member, name) for name in MEMBERSHIP_FIELDS),
            PaymentEvent.objects.filter(user=member, completed_at__isnull=False).count())


def _unlinked_by(event, member: Optional[CustomUser], linked: Optional[str], handled: bool) -> str:
    """A PayPal subscription this event leaves without a link to its member, though PayPal may still charge."""
    if member is None:
        return ''
    now_linked = CustomUser.objects.values_list('paypal_subscription_id', flat=True).get(pk=member.pk)
    if event.type in (ACTIVATED, PAID) and not handled and event.subscription_id != now_linked:
        return event.subscription_id
    if linked and linked not in (now_linked, event.subscription_id):
        return linked
    return ''


def _completed_after_all(record_id: int, error: Exception) -> bool:
    """Save why an event failed, outside the change that was undone. True if another delivery finished it.

    Only our own messages are stored as written. Any other could hold a member's details, so it goes by name.
    """
    reason = str(error) if isinstance(error, (Unsettled, MembershipChanged)) else type(error).__name__
    try:
        noted = PaymentEvent.objects.filter(pk=record_id, completed_at__isnull=True).update(last_error=reason[:200])
        return not noted and PaymentEvent.objects.filter(pk=record_id, completed_at__isnull=False).exists()
    except Exception:
        logger.exception(f"Could not save why payment event {record_id} failed")
        return False
