# Payment & Webhooks

PlatPursuit accepts payments through two providers (Stripe and PayPal) for two distinct payment types: recurring subscriptions that unlock premium features, and one-time donations that fund badge artwork commissions. Both providers share a single webhook endpoint per provider, with routing logic that intercepts donation events before falling through to subscription handling. The system is built around a provider-agnostic core (`activate_subscription` / `deactivate_subscription`) that both Stripe and PayPal webhook handlers delegate to, keeping premium status management centralized.

## Architecture Overview

The payment architecture has four key design decisions:

1. **Two providers, one lifecycle.** Stripe and PayPal each have their own checkout and webhook flows, but both converge on `SubscriptionService.activate_subscription()` and `deactivate_subscription()` for state changes. This means premium tier assignment, Discord role management, email notifications, and `SubscriptionPeriod` tracking all live in exactly one place.

2. **Two payment types sharing webhook endpoints.** Rather than separate webhook URLs for subscriptions vs. donations, each provider has a single endpoint (`/stripe/webhook/` and `/paypal/webhook/`). Donation events are identified by metadata and intercepted first; everything else falls through to subscription logic.

3. **Double-subscribe guard.** A user can only have one active subscription across all providers. `has_active_subscription()` checks both Stripe (via djstripe `Subscription` records) and PayPal (via stored `paypal_subscription_id` + `premium_tier` on `CustomUser`) before allowing checkout.

4. **Test vs. live mode.** Stripe uses `settings.STRIPE_MODE` and PayPal uses `settings.PAYPAL_MODE` to select between sandbox/test and live product/price/plan IDs. All IDs are centralized in `users/constants.py` with separate dictionaries per mode.

## File Map

| File | Purpose |
|------|---------|
| `users/constants.py` | All Stripe product/price IDs, PayPal plan IDs, tier definitions, and reverse-lookup maps |
| `users/services/subscription_service.py` | Provider-agnostic subscription lifecycle, Stripe checkout creation, Stripe webhook event routing, payment failure/success email and notification logic |
| `users/services/paypal_service.py` | PayPal OAuth2 token management (Redis-cached), subscription creation, cancellation, webhook signature verification, PayPal-specific webhook event routing |
| `users/services/payment_events.py` | `process()`: every webhook event once, all or nothing, and kept when it could not be handled |
| `users/services/access_rule.py` | The access rule: does what a member paid for still cover them? Pure decisions, no database or network |
| `users/services/stripe_evidence.py` | `stripe_standing()`: asks Stripe what a member has paid for, over all their subscriptions |
| `users/services/membership_reconciliation.py` | Compares premium with payments by asking both providers. Read only. Behind `audit_subscription_status` |
| `users/services/membership_expiry.py` | Who loses access because their paid time is over, when no event said so. Behind `end_expired_memberships`, off by default |
| `users/services/membership_recovery.py` | Gives back a membership that ended. Behind `correct_membership` |
| `users/services/membership_report.py` | The report as text and as a mail |
| `users/views.py` | `stripe_webhook()` and `paypal_webhook()` HTTP handlers, `subscribe()` checkout view, `subscribe_success()` return handler, `SubscriptionManagementView`, `paypal_cancel_subscription()` |
| `fundraiser/services/donation_service.py` | One-time payment checkout creation (Stripe `mode='payment'`, PayPal Orders API v2), donation completion, badge claiming, receipt/notification emails |
| `fundraiser/models.py` | `Fundraiser`, `Donation`, and `DonationBadgeClaim` models |
| `users/models.py` | `CustomUser` (payment fields), `SubscriptionPeriod`, `MembershipEnding` and `PaymentEvent` models |
| `core/models.py` | `EmailLog` model for email audit trail |
| `users/services/email_preference_service.py` | Email opt-out checks (consulted before every transactional email) |
| `core/services/email_service.py` | Shared `send_html_email()` with optional `EmailLog` recording |

## Data Model

### CustomUser (users/models.py)

Payment-related fields on the user model:

| Field | Type | Purpose |
|-------|------|---------|
| `stripe_customer_id` | CharField | Stripe Customer ID, set on first checkout |
| `paypal_subscription_id` | CharField | Active PayPal subscription ID, set by ACTIVATED webhook |
| `subscription_provider` | CharField | `'stripe'` or `'paypal'`, tracks which provider is active |
| `premium_tier` | CharField | Current tier: `premium_monthly`, `premium_yearly`, or `supporter` |
| `gifted_tier` | CharField | The tier this account was GIVEN, if any. See [Gifted Premium](#gifted-premium) |
| `paypal_cancel_at` | DateTimeField | The end of the paid time, once PayPal has stopped collecting (NULL = it goes on) |
| `stripe_access_until` | DateTimeField | The same for Stripe |

### SubscriptionPeriod (users/models.py)

Tracks continuous subscription windows, which feed the milestones app's `premium_months` ladder. A new period is created on activation; `ended_at` is set on deactivation, to the end of the time that was paid for. During payment recovery (past_due to active), the period that was paused is reopened if it was closed within the last 30 days.

### PaymentEvent (users/models.py)

One row per webhook event, unique on provider and event id. `completed_at` is empty until our work for it is saved. `result` is `handled`, `ignored` (nothing to do) or `closed` (by staff). See [How an Event Is Processed](#how-an-event-is-processed).

### MembershipEnding (users/models.py)

One row per ending: what the member had, what was paid for, what the provider said, and whether the farewell email went out. Unique on provider, subscription and paid-through date, so one episode is recorded and announced once, and somebody who pays again and stops again gets a second one. It is kept when the account is deleted. `given_back_until` is set when staff gave the access back without a payment behind it, see [Put One Member Right](#put-one-member-right). Read only in the admin, except for sending a farewell that did not go out.

### Donation (fundraiser/models.py)

One-time payments tied to a `Fundraiser` campaign. Key fields: `provider` (stripe/paypal), `provider_transaction_id` (Stripe Session ID or PayPal Order ID, unique), `status` (pending/completed/failed/refunded), `badge_picks_earned` (calculated as `floor(amount / 10)` on completion), `badge_picks_used`.

### DonationBadgeClaim (fundraiser/models.py)

Links a `Donation` to a specific `Badge` (tier 1) via a `OneToOneField`, enforcing at the database level that each badge series can only be claimed by one donor. Tracks claim status through `claimed` -> `in_progress` -> `completed`.

### EmailLog (core/models.py)

General-purpose audit trail for all platform emails. Every email sent or suppressed (due to user preferences) is recorded with `email_type`, `user`, `subject`, `triggered_by`, and optional `metadata`. Used by the subscription admin dashboard. It is a record, not a duplicate check.

## Key Flows

### Subscription Checkout Flow (Stripe)

1. User visits `/support/` (`SupportStorefrontView`, which serves the checkout form and answers its POST; the old `/users/subscribe/` 302s there).
2. `has_active_subscription()` checks for existing active subscriptions across both providers. If active, user is redirected to the membership page.
3. User selects a tier and clicks subscribe. POST handler calls `SubscriptionService.create_checkout_session()`.
4. Checkout session is created with `mode='subscription'`, accepted payment methods (`card`, `us_bank_account`, `amazon_pay`, `cashapp`, `link`), and tier metadata.
5. If user has no Stripe customer, one is created via `Customer.get_or_create()` (djstripe). The `stripe_customer_id` is saved on the user.
6. User is redirected (303) to the Stripe-hosted checkout page.
7. On success, Stripe redirects to `/users/subscribe/success/?session_id={id}` (FROZEN URL). The view renders the membership WELCOME page: from the real denorm when the webhook already landed, else optimistically from the session's tier metadata with a settling note (ownership-guarded; in DEBUG it inline-activates with no event type so dev sees the real state without announcing).
8. Stripe fires `checkout.session.completed` and `customer.subscription.created` webhooks. The webhook handler calls `update_user_subscription()`, which maps the product ID to a tier and delegates to `activate_subscription()`.

### Subscription Checkout Flow (PayPal)

1. Same subscribe page, but user selects PayPal as provider.
2. POST handler calls `PayPalService.create_subscription()`, which creates a subscription via `/v1/billing/subscriptions` with the user's `custom_id` set to their user ID.
3. User is redirected to PayPal's approval URL.
4. After approval, PayPal redirects to `/users/subscribe/success/?provider=paypal&subscription_id=...`. The view renders the welcome page, recovering the tier display-only from the subscription details (custom_id ownership check); activation stays asynchronous via webhook.
5. PayPal fires `BILLING.SUBSCRIPTION.ACTIVATED`. The webhook first [asks PayPal how things stand now](#late-repeated-and-overlapping-paypal-events). Then the handler looks up the user by `custom_id` (since `paypal_subscription_id` is not yet stored), maps `plan_id` to tier, and delegates to `activate_subscription()`, which links the subscription.

### Donation Checkout Flow (Stripe)

1. User visits the fundraiser page and fills in the donation form.
2. `DonationService.create_stripe_checkout()` creates a `Donation` record (status=`pending`) and a Stripe Checkout Session with `mode='payment'` (not subscription). Metadata includes `type: 'fundraiser_donation'` and the `donation_id`.
3. User completes payment on Stripe's hosted page.
4. Stripe fires `checkout.session.completed`. `StripeEvent` checks the metadata for `type == 'fundraiser_donation'` BEFORE passing to subscription handling.
5. `DonationService.handle_stripe_payment_completed()` looks up the pending Donation by ID and calls `complete_donation()`.
6. Completion: status set to `completed`, badge picks calculated, receipt email sent, Discord notification posted.

### Donation Checkout Flow (PayPal)

1. `DonationService.create_paypal_order()` creates a `Donation` record and a PayPal Order via `/v2/checkout/orders` (Orders API v2, not the Subscriptions API).
2. User approves on PayPal, is redirected back.
3. On the success page, `capture_paypal_order()` is called immediately for fast UX (captures the authorized payment).
4. PayPal fires `PAYMENT.CAPTURE.COMPLETED` as a backup webhook. `PayPalEvent` hands it to `DonationService.handle_paypal_capture_completed()`.
5. The handler extracts `custom_id` (the donation ID) from the nested capture data, finds the pending Donation, and calls `complete_donation()`.

### Webhook Routing

This is the most critical architectural detail. Both webhook endpoints use a "donation-first" routing pattern:

Both views check the signature and hand the event to `payment_events.process()`. They answer **200 once our work for
the event is saved, and 503 when it is not**, which makes the provider send it again. See
[How an Event Is Processed](#how-an-event-is-processed).

A delivery whose signature cannot be confirmed gets 400 and is **not stored**, because anybody could have sent it. That
includes a wrong `PAYPAL_WEBHOOK_ID` and PayPal's own check being unreachable. The provider sends it again, but our
report cannot list it: a lasting 400 shows only in the provider's dashboard and our log.

**Stripe (`StripeEvent`):**
```
1. Refresh dj-stripe's copy of the subscription (DJStripe Event.process, with the verified JSON payload).
   Nothing in it is live: ask Stripe what was paid for (see "When a Membership Ends")
2. IF checkout.session.completed AND metadata.type == 'fundraiser_donation':
     -> DonationService.handle_stripe_payment_completed()
3. ELSE:
     -> SubscriptionService.handle_webhook_event() handles all of:
        - checkout.session.completed (subscription)
        - customer.subscription.* (every kind refreshes our copy, so every kind updates the membership)
        - invoice.paid (gives or confirms access, never ends it)
        - invoice.payment_failed
        - invoice.payment_action_required
```

**PayPal (`PayPalEvent`):**
```
1. Ask PayPal what the event means now (see "Late, Repeated and Overlapping PayPal Events")
2. IF CHECKOUT.ORDER.APPROVED:
     -> Log only (capture happens on redirect, not webhook)
3. IF PAYMENT.CAPTURE.COMPLETED:
     -> DonationService.handle_paypal_capture_completed()
4. ELSE PayPalService.handle_webhook_event() handles:
   - BILLING.SUBSCRIPTION.ACTIVATED
   - BILLING.SUBSCRIPTION.CANCELLED
   - BILLING.SUBSCRIPTION.SUSPENDED
   - BILLING.SUBSCRIPTION.EXPIRED
   - PAYMENT.SALE.COMPLETED (subscription renewal)
```

### How an Event Is Processed

`users/services/payment_events.py` is the one path for both providers.

| Step | What happens | If it fails here |
|---|---|---|
| 1. Receive | A `PaymentEvent` row is saved on its own. Already completed: answer 200 and stop | Nothing is stored, 503 |
| 2. Ask | The provider is asked what is true now. **Nothing is locked** | The reason is saved on the row, 503 |
| 3. Change | In ONE transaction: lock the event, lock the member, change the membership, complete the event | Everything in step 3 is undone, the reason is saved on the row, 503 |
| 4. Tell | Emails, notifications and Discord, after the commit | Logged only. The event is done |

- **A resend of a completed event does nothing.** The row is the only duplicate check. Redis is not involved.
- **Two deliveries at once:** the second waits for the first, then finds the event completed.
- **If the membership, or our copy of the Stripe subscription, changed between step 2 and step 3**, what the provider said may no longer fit, so it starts
  over (three times, then 503).
- **Killed halfway:** the row stays open with an empty reason, which the report calls "interrupted". Killed after the
  commit but before the answer: the provider sends it again and nothing happens twice. The email can be lost.
- **No payload is stored**, only ids, the type, dates and the result. The provider keeps the rest.
- The stored reason is our own text, or only the name of any other error, because its text could hold personal details.

**Limits worth knowing:**

- A PayPal request may take 30 seconds, and so may a web worker. A very slow PayPal can therefore show up as
  "interrupted" instead of with a reason.
- An event that was handled before `PaymentEvent` existed has no row. If it is sent again it is handled again: the
  membership stays right, but an email can repeat.
- A Stripe customer id that two members share fails every event for that customer, until one of them is corrected.
- Deleting an account does not look at `unlinked_subscription_id`. If PayPal still charges for such a subscription, the
  membership report lists it as one without a member.
- If cancelling a deleted account's subscription fails (`PAYMENT_SELF_HEAL_ENABLED`, off by default), the event counts
  as done. The membership report lists that subscription too.

**Everyone who changes a membership calls `SubscriptionService.lock_member(user)` first**, inside their transaction.
Activation, ending and cancelling already do. Without it two changes at the same moment both start from the old state,
and the last one to save wins. For the same reason:

- **Never call `user.save()` without `update_fields` on an account that could have been read earlier.** It writes the
  old membership back. The password forms save only the password, for this reason.
- The admin's account page saves only the membership fields somebody changed on it.

#### When an event was never handled

Both providers send an event again for about three days. After that nothing retries, and **nothing here retries by
itself**. The [membership report](#the-membership-report) lists the event by our own number:

1. Find it in the admin under **Payment events** (filter: *completed at* is empty). It shows the provider's event id and
   the reason.
2. Fix the cause first.
3. Send it again from the provider's own dashboard. Stripe can do that for **15 days** after the event, PayPal for **30
   days**. Our endpoint then handles it like any other delivery. Nothing is applied blindly: it is compared with how
   things stand now.
4. If it is too late for that, or it no longer matters, put the member right by hand, then use the admin action
   **Close the selected events**. It changes no membership.

A failed event leaves the report on its own once a later event of the same type for the same subscription was completed.
Closing that later one by hand does not count.

### Subscription Renewal

**Stripe:** `customer.subscription.updated` refreshes the membership. `invoice.paid` does the same if the endpoint is subscribed to it, and it sends no email.

**PayPal:** The `PAYMENT.SALE.COMPLETED` event fires on renewal. The handler sends a payment succeeded email, but not when the activation was handled in the last 5 minutes, to avoid double-emailing on initial subscription. See Gotchas section for details. For a payment by somebody who is not paying as usual, see [Late, Repeated and Overlapping PayPal Events](#late-repeated-and-overlapping-paypal-events).

### Subscription Cancellation

**Stripe:** User cancels via the Stripe billing portal (linked from the subscription management page). With "cancel at period end" the subscription stays active until then, and `customer.subscription.deleted` comes when it is over. Cancelled at once, it comes while there can be paid time left.

**PayPal:** User cancels via the in-app cancel button (`paypal_cancel_subscription` view) or through PayPal directly. PayPal fires `BILLING.SUBSCRIPTION.CANCELLED`, normally with paid time left. PayPal's documentation does not promise an `EXPIRED` event after that.

What either of them does to access is in [When a Membership Ends](#when-a-membership-ends).

### Payment Failure & Retry

**Stripe:** `invoice.payment_failed` fires on each failed attempt. Stripe is asked first whether it still tries to collect for that subscription. If not, or if the member's access does not come from Stripe, they get no message: the texts say that the payment is tried again, or can still be put right. Otherwise `handle_payment_failed()` sends an in-app notification on every attempt (with `next_payment_attempt` timestamp stored in metadata for the admin dashboard), and an email on the first failure and the final warning (no next attempt is planned, but never on the first failure, where Stripe can leave the date out). Somebody with a gift gets no final warning.

During `past_due` status, premium features remain active but the `SubscriptionPeriod` is closed to stop milestone time accumulation. When Stripe gives up (`unpaid` or `canceled`), what was paid for decides. After a failed renewal that time is already over, so the membership ends.

**PayPal:** PayPal retries by itself, and the subscription stays `ACTIVE` while it does. Access stays. When PayPal gives up it fires `BILLING.SUBSCRIPTION.SUSPENDED`. No warning is sent then, because the warning promises that the payment can still be put right: access either ends, with the farewell email, or stays until the paid time is over.

**3D Secure / SCA:** `invoice.payment_action_required` fires when a payment needs customer authentication. A notification and email are sent with the Stripe hosted invoice URL where the user can complete verification. Premium stays active during this window.

### When a Membership Ends

**What was paid for decides**, not the event that came in, and not the billing period. Whatever the event, it goes like this:

1. Before anything is locked, the provider is asked: Stripe for the member's subscriptions and, for stopped ones, the
   paid invoices. PayPal for the subscription as it is now. A Stripe member who is paying costs no extra request.
2. [The access rule](#the-access-rule) answers. With several Stripe subscriptions, the best answer wins. One that goes
   on always comes before one that has stopped with paid time left, whatever the dates are.
3. Under the lock:

| Answer | What happens |
|---|---|
| Keep, and it goes on | As usual. Any end date is taken away |
| Keep, but the provider has stopped | Access stays. The end date is saved (`stripe_access_until`, `paypal_cancel_at`) and the membership page shows it |
| End | Another subscription that still covers them is linked. Otherwise `deactivate_subscription()` |
| Unknown, or the provider cannot be read | Nothing changes, 503, and the event stays visible. Somebody without a Stripe membership has nothing to lose, so for them only `invoice.paid` is kept open |

- **`deactivate_subscription()` refuses to work without evidence** (`Ending`), unless staff end the membership.
- **Nobody loses access before the date they were shown**, or the date staff gave them, unless staff end it. A saved date
  that is still to come is never brought forward either. One exception: our date and the provider's can differ by a day or two,
  so when the provider's own answer says that the paid time is over, up to two days before our date, it ends. That never
  applies to the date staff gave with `--give-back`, which is exact. A date typed on the account page is a saved date.
- **No date ends anybody by itself.** Somebody who is kept until a date keeps premium after it until an event or
  [the nightly check](#the-nightly-check) ends it. The nightly check is report only for now, so it lists them.
- **`invoice.paid`, `checkout.session.completed` and `customer.subscription.created` never end a membership.** They can give one:
  a stopped subscription with paid time left gives access until that time is over. An old invoice paid late gives nothing.
- **Memberships whose paid time was over before 2026-12-01 are settled by staff.** No event ends one
  (`SETTLED_BY_STAFF_BEFORE`). When such a member pays again, their date is later and the rule applies.
- **Tenure** ends with the paid time, not with the day we heard about it, and never before `TENURE_RULE_FROM`. That also goes
  for a period that a failed payment had closed, for an ending by staff after the saved date, and for a membership whose
  saved date has passed while nothing has ended it yet (`premium_tenure()` stops counting there). Existing periods were not
  changed, and neither is the tenure of a membership that staff settle.
- **A farewell can go out twice** only if the process dies between sending it and saving that it was sent. It then still
  reads "Not sent yet". Look at the member's email log before sending it again.

**Who is told what:**

| Situation | Message |
|---|---|
| Access ends | The farewell email and one notification, once per ending |
| The provider has stopped, and there is paid time left | None. The membership page shows the date |
| A gift remains | None |
| Staff end it | None |
| A Stripe payment fails | As described under [Payment Failure & Retry](#payment-failure--retry), only while Stripe still tries to collect it |
| A PayPal payment comes in | The confirmation email. Not while an end date is shown, because the email announces the next payment |

### activate_subscription() Side Effects

When a subscription becomes active (any provider, any event), `activate_subscription()` runs a defined sequence:

1. Set `premium_tier` and `subscription_provider` on user
2. Update `profile.user_is_premium`
3. Open a `SubscriptionPeriod`, or reopen the one a failed payment paused. If an end date had passed, the old one is closed at that date first
4. Send Discord embed notification (new subscriptions only, not renewals)
5. Assign Discord role via `notify_bot_role_earned()`
6. Send welcome email (new subscriptions only)

Steps 1 to 3 are one transaction with the member locked. Steps 4 to 6 run after it commits (`after_commit`).

### deactivate_subscription() Side Effects

1. Clear `premium_tier` and `subscription_provider` (plus PayPal-specific fields)
2. Set `profile.user_is_premium = False`
3. Close the open `SubscriptionPeriod` at the paid-through date
4. Write the `MembershipEnding`
5. Remove Discord role via `notify_bot_role_removed()`
6. Send the farewell email and the in-app notification, if this ending is new and nothing remains

Steps 5 and 6 run after the commit. With a `replacement` (another subscription that still covers the member) none of this happens: they are moved to that one.

## Integration Points

| System | Integration |
|--------|-------------|
| **Discord** | New subscription embed via `send_subscription_notification()`. Role assignment/removal via `notify_bot_role_earned/removed()`. Donation embeds via `queue_webhook_send()`. All run after the commit. |
| **Email** | All emails routed through `EmailService.send_html_email()` with `EmailLog` recording. Email preference checks (`EmailPreferenceService.should_send_email()`) gate every email. Suppressed emails are logged via `EmailService.log_suppressed()`. |
| **Notifications** | In-app notifications for: payment failures, payment action required, subscription cancellation, donation receipts, badge claims, artwork completion. All via `NotificationService.create_notification()`. |
| **Milestones** | Premium tenure is recognized by the `milestones` app's `premium_months` ladder, recomputed by its nightly sweep off `SubscriptionPeriod` -- the webhooks no longer trigger milestone checks. |
| **Admin Dashboard** | `/staff/subscriptions/` reads `SubscriptionPeriod`, payment failure notifications (with `next_payment_attempt` metadata), and `EmailLog` records. Admin actions include resend email/notification and force deactivate. |
| **Fundraiser** | `/staff/fundraiser/` manages donation/claim tables. Claim status transitions trigger `send_artwork_complete_email()` and `send_artwork_complete_notification()`. |
| **djstripe** | Stripe events are processed through `DJStripeEvent.process()` for record-keeping. `Subscription`, `Customer`, and `Price` models from djstripe are used for querying Stripe state. |

## Gotchas and Pitfalls

### Stripe SDK Objects Are Not Dicts (stripe-python 15+)

Since stripe-python 15.0.0, `StripeObject` no longer inherits from `dict`. Three consequences, all
found during the dj-stripe 2.11 / stripe 15.6.1 upgrade (2026-10):

- **dj-stripe must get JSON, not the SDK's Event.** `DJStripeEvent.process()` reads `request` with an
  `isinstance(dict)` check. Handed the SDK object, it wrote the whole request object as text into the
  50-character `request_id` and the webhook 500'd: 14 of 16 events in a test-mode checkout failed,
  including `customer.subscription.created` and the cancellation's `customer.subscription.updated`.
  `stripe_webhook` now passes `json.loads(payload)` (the payload `construct_event` just verified), as
  dj-stripe's own webhook view does. Our own handlers get that same plain JSON.
- **Our `.get()` calls on live SDK objects depend on dj-stripe.** stripe 15 removed `.get`, `.items`,
  `.keys` and friends; dj-stripe 2.11 patches them back onto `StripeObject` when Django starts
  (`djstripe/_stripe_compat.py`). Two management commands rely on that (`migrate_legacy_tiers`,
  `bootstrap_support_skus`), and so does the welcome page. The webhook handlers do not: they read plain JSON.
- **`isinstance(x, dict)` is False for SDK objects.** Code that branches on it (the helpers in
  `SubscriptionService` that read subscription items) only ever receives dj-stripe's `stripe_data`,
  which is a plain dict loaded from the database. Do not pass them a live SDK object.

Tests that patch `construct_event` and dj-stripe's `Event` cannot see any of this.
`test_stripe_webhook_real_event.py` signs a real payload and runs verification, dj-stripe creating
its Event row, our processing, the real `invoice.payment_failed` handler and the donation
hand-off. It stubs only what calls Stripe's API: dj-stripe's account lookup and
its per-type handlers, which re-fetch the object (a test-mode checkout through the Stripe CLI is the
check for those).

**API versions:** our own requests use the version stripe-python pins (`2026-08-26.dahlia` at 15.6.1;
nothing overrides it). Webhook payloads come at the version set on the Stripe account and endpoint
(`2025-12-15.clover` as of 2026-10), so the two can differ. Read fields through the
`SubscriptionService` helpers, which accept both shapes.

### PayPal Double-Email Guard

PayPal fires `BILLING.SUBSCRIPTION.ACTIVATED` and `PAYMENT.SALE.COMPLETED` in rapid succession on initial subscription. The ACTIVATED handler sends a welcome email; the SALE.COMPLETED handler sends a payment-succeeded email. Without a guard, the user would receive both within seconds. The fix: `PAYMENT.SALE.COMPLETED` skips its email when a `PaymentEvent` shows that this subscription's activation was handled within the last 5 minutes and the member has a profile (only they get the welcome email). It does not look at `EmailLog`, because the welcome email is sent after the commit and may not be recorded yet.

### Webhook Routing Order Is Load-Bearing

Donation events MUST be intercepted before subscription events in both webhook handlers. For Stripe, a donation's `checkout.session.completed` would otherwise be passed to `SubscriptionService.handle_webhook_event()`, which would try to look up a subscription for the customer and fail or misfire. For PayPal the two never share an event type: `PAYMENT.CAPTURE.COMPLETED` is only used for donations, and a renewal is `PAYMENT.SALE.COMPLETED`.

### PayPal CANCELLED vs. EXPIRED vs. SUSPENDED

All three mean that PayPal has stopped collecting, and none of them says whether the paid time is over. So they are handled alike, by the date of the last payment. See [When a Membership Ends](#when-a-membership-ends).

### Test vs. Live IDs Must Stay Separate

`users/constants.py` has completely separate product/price/plan ID dictionaries for test and live modes. The mode is determined by `settings.STRIPE_MODE` and `settings.PAYPAL_MODE`. If IDs are mixed (e.g., a live price ID in the test dictionary), webhook events will fail to map to tiers. The event is then answered with 503, the member keeps what they have, and the membership report lists the event. PayPal sandbox plan IDs are currently empty strings (unconfigured), which means PayPal is only testable in live mode.

### ACTIVE_PREMIUM_TIERS Is Not PREMIUM_TIER_CHOICES

Every live tier currently grants premium features, so the two lists happen to hold the same values, and that makes it tempting to collapse them or to test `bool(profile.premium_tier)` instead. Don't. They answer different questions: what can be *bought* versus what *unlocks features*. The retired `ad_free` tier (removed 2026-08 with AdSense itself) was exactly the case that separated them — a real paid tier, with real Stripe/PayPal products, that granted no premium features and no Discord role. A future non-feature tier would separate them again. `tests/engine/test_ads_removed.py` asserts `ACTIVE_PREMIUM_TIERS` stays a subset of the valid choices, since removing a tier from one list and not the other is a live possibility.

### SubscriptionPeriod Pause During past_due

When a Stripe subscription enters `past_due` (payment failing, Stripe still retrying), `update_user_subscription()` closes the `SubscriptionPeriod` but keeps premium features active. This prevents premium-tenure time from accumulating during an unpaid window. When payment succeeds (back to `active`), `activate_subscription()` reopens that period (within 30 days) rather than creating a new one, because the membership never ended. Somebody whose membership DID end gets a new period, so the time in between earns no tenure.

### Donation provider_transaction_id Lifecycle

`Donation.provider_transaction_id` starts as `pending_{uuid}` on creation, then is overwritten with the real Stripe Session ID or PayPal Order ID once the checkout session/order is created. The field has a `unique` constraint, so the temporary UUID prevents collisions during the brief window before the real ID is assigned.

### PayPal Token Caching

PayPal OAuth2 tokens are cached in Redis for 8 hours (tokens are valid for ~9 hours). The cache key includes the PayPal mode (`sandbox`/`live`) to prevent cross-mode token contamination. If Redis is flushed, the next API call will re-acquire a token transparently.

### Late, Repeated and Overlapping PayPal Events

An event describes a moment that can be days old, so it is only the reason to look.
`PayPalService.gather_facts()` asks PayPal how things stand now, before anything is locked or changed.

**An activation (`ACTIVATED`):**

| What it finds | Result |
|---|---|
| Stopped (cancelled, suspended or expired), and the paid time is over | Ignored. It cannot bring an ended membership back |
| Stopped, and an earlier activation already gave what the last payment paid for | Ignored, for the same reason |
| Stopped, with paid time left that we never gave (cancelled at once, or paid again after a failure) | Gives access, and shows the date it ends |
| The same, but it is a second start and the event about that last payment was already waiting for staff | 503, and all of it stays in the report |
| The member has a live Stripe membership | Ignored. Checkout refuses PayPal while Stripe is live, so it is never a real switch |
| The member has another membership that is still valid and began later | Ignored |
| The other one began earlier, or has stopped and its paid time is over, or there is none | Gives access |
| The plan is not one of ours | 503, and it stays visible. Somebody paid for something we do not know |
| PayPal cannot be read, the state is an unexpected one, or there is no date to compare | 503, and nothing changes |

**A stop (`CANCELLED`, `SUSPENDED`, `EXPIRED`):**

| What PayPal says now | Result |
|---|---|
| Stopped, with paid time left | Access stays, and the date is saved. For `EXPIRED`, up to 2 days left still counts as over, because our date and PayPal's can differ by that much |
| Stopped, but the last payment gives a later date than the one we show. Or no date is shown, and that payment came after an earlier stop or its event is still open | 503. See the payments below. Access and the shown date stay as they are |
| Stopped, and the paid time is over | The membership ends |
| Active | Ignored, the event is out of date. **An active subscription never ends here**, however long its payment has been failing. After a `CANCELLED` it contradicts the event: 503 |
| Anything else, no such subscription, no payment date, or no answer | 503, and access is kept |

**A payment (`PAYMENT.SALE.COMPLETED`):**

| Whose payment | Result |
|---|---|
| A member who goes on as usual | The confirmation email. PayPal is only asked if it ever told us that it had stopped |
| A member whose end date is shown, and it is the payment that this date rests on | Nothing |
| A member whose end date is shown, and PayPal says active | The date is taken away |
| A member whose subscription was stopped after this payment, and that stop is not settled yet | Nothing. The stop's own event saves the date |
| Somebody whose membership ended (found through the subscription's earlier events), and PayPal says active | Gives access again |
| A subscription PayPal has stopped, in whichever way | 503, and it stays in the report for staff. PayPal does not say which time a late payment is for. Access stays as it is |

**Two subscriptions at once.** A member can only be linked to one, and the other may still be charging. When an event
leaves a PayPal subscription without a link, the event's row remembers it (`unlinked_subscription_id`). Before a
membership ends, on either provider, `find_replacement()` asks PayPal about the remembered ones. One that still covers
the member is linked instead, and they are not told that anything ended.

- When a PayPal membership ends, Stripe is asked as well. A live or still paid Stripe subscription under the customer id we
  have is linked. One we cannot link by ourselves gives a 503, and access stays until somebody has looked.
- Only subscriptions that lost their link since `PaymentEvent` exists are known this way.
- A stopped PayPal one is only linked if the event about its last payment was settled by itself, which happens only while
  the subscription goes on. Any other payment may be for an old debt: one that came after the stop, one that staff closed,
  or one whose event we never had (also every payment before `PaymentEvent` existed). If no other PayPal subscription
  covers the member, the ending gets a 503 and waits for staff. Access stays, and what is open stays in the report.
- When a PayPal membership ends, a live Stripe subscription comes before any other.

**How we know that a payment for the linked subscription came after the stop** (`_paid_after_a_stop`): a stop had come in before that payment, and no
new start was handled since. If PayPal tells us about the stop late or never, we cannot know it, and the payment counts as
an ordinary one.
- An ignored activation is logged as an error, because PayPal may be charging twice. Nothing is cancelled for them.

### People Are Told After the Commit

Emails, notifications and Discord calls go through `after_commit()`, which is `transaction.on_commit()` with `robust=True`. So nobody is told about a change that was undone, and a failed email cannot undo a change or fail the event. **An ordinary test never commits, so there they never run:** use the `on_commit_now` fixture, or a test that nothing was sent passes whatever the code does. The lambdas capture variables by value (`lambda p=profile, r=role_id:`) to avoid late-binding issues.

### Gifted Premium

Premium with no `subscription_provider` was given by us. **No provider event can end it**, because
`deactivate_subscription()` refuses, whoever calls it.

- **To give premium:** in the admin, set *Premium tier* and *Gifted tier* to the same tier, and leave the provider
  empty. Saving updates the profile flag that the pages read.
- **When repairing a paying member by hand, set the provider too.** Premium without a provider counts as a gift, so
  the next payment event would record it as one and they would keep premium after they stop paying.
- **If that member also pays**, the paid tier is used while they pay. When it ends they return to the gifted tier
  and are not told that their membership ended.
- **An unmarked gift is just as safe.** If its owner starts paying, the gift is recorded at that moment.
- **A gift that was taken back stays gone.** A mark left on an account without premium is dropped when they next
  subscribe, and clearing *Premium tier* in the admin clears the mark too.
- **To end a gift:** clear *Gifted tier* in the admin, then use the staff "force deactivate" action, which refuses
  while the mark is set. Do not clear *Premium tier* by hand: that leaves the member's Discord role in place.
- **A gift earns no tenure.** It opens no `SubscriptionPeriod`.

### The Access Rule

`users/services/access_rule.py` answers **keep**, **end** or **unknown**. The payment events and the membership report both use it.

- Access follows the **paid-through date**: the end of the time that was really paid for. On Stripe that is the
  latest period end on the *paid* invoices, cut off where a credit for that time begins (a yearly member who changes to
  monthly gives the rest of the year back). On PayPal it is the last payment plus one billing cycle.
- **Never use the billing period end for this.** Stripe moves it forward when a renewal is attempted, paid or not.
- **Unknown is never "end".** It means the evidence is missing, incomplete or contradicts itself, and the member
  must be left alone.

### The Membership Report

`audit_subscription_status` compares premium with payments in both directions, and it only reads.

- It asks Stripe and PayPal directly. The local dj-stripe copy is compared with Stripe, never believed.
- It names members by internal user id only. No emails, names or provider ids, because it is mailed and logged.
- **INCOMPLETE** means something could not be read, and the command exits with an error. Do not act on it. If a
  list or a subscription is missing, nobody is called unpaid, because it could be the payment that covers them:
  anyone not shown to be paying is counted as not checked. If one member's invoices are missing, only that member is.
- **Gifts** counts members we gave premium, including gifts recorded automatically. If it is higher than the number
  you gave, look at who is marked in the admin.
- It also lists payment events that were not handled within an hour, see
  [When an event was never handled](#when-an-event-was-never-handled).
- It lists endings whose farewell email did not go out within an hour. Send it from the admin, under **Membership
  endings**. Nothing sends it by itself. Somebody who has premium again is not listed and gets no email.
- PayPal does not document how its subscription list is filtered. The report checks the list against the
  subscriptions we know, and calls itself incomplete if any are missing.
- A member who joins or cancels during the run can appear as a mismatch. Run it again before acting.

### The Nightly Check

`end_expired_memberships` is a step of `nightly`. It mails the membership report with a section about endings on top: who
would lose access because their paid time is over, and who is held, with the reason.

**It is report only.** It ends somebody only with `MEMBERSHIP_ENDINGS_ENABLED=True` in the environment of the service it
runs on. Leave that unset unless the founder has decided otherwise.

When it is switched on, **nobody at all** is ended if:
- the run is incomplete, for the report or for the second look at any member on the list;
- more than three members are on the list. Held members count too. Each member counts once;
- somebody pays for a live subscription that belongs to no member we know, because it could be theirs. The
  report lists it. Put the customer on the right account, or cancel the subscription at the provider;
- `AUDIT_REPORT_EMAIL` is not set, because then nobody would hear of it.

**A member on the list is held if:**

| Reason | Why |
|---|---|
| A payment event of theirs is open | It may be the payment that covers them |
| Their page shows a date that is still to come, or staff gave them one | We promised it |
| PayPal still calls a subscription of theirs active, also one we had no link to | PayPal is still trying to collect. However long that takes, this check ends nobody for it |
| We heard of a later payment than PayPal shows | One of the two is wrong |
| Our copy says that Stripe still collects | The checkout believes the copy, so they could not subscribe again. Renew the copy: in the admin, under dj-stripe *Subscriptions*, select that one subscription and use "Re-Sync Selected Instances" (never "Sync All") |
| The paid time was over before 2026-12-01 | Staff settle those, also when a date that staff gave them has passed |

The ending goes the same way as one by an event: ask the provider again, lock the member, check that nothing changed
since, end. One member's trouble is undone for that member alone, and makes the night incomplete.

**A night that does not count:** the command exits with an error if the run was incomplete or the report was not mailed,
so `nightly` goes red. The mail's subject starts with **ACT TODAY** if somebody is paying and has no access. Put that
member right the same day.

### Put One Member Right

`correct_membership <user id>` shows how things stand. With `--end` or `--give-back` it shows what would happen, and only
`--apply` does it. `--reason` is required then, and goes to the staff log together with what was changed. Start it with
your name, because the log cannot know who ran a command.

| To do this | Use |
|---|---|
| End a membership whose paid time is over | `--end`. The same checks as every night and the same farewell email. Works while the nightly check is report only |
| End one without telling the member, or one that `--end` refuses | "Force deactivate" on the staff subscriptions page |
| Give back one that ended by mistake | `--give-back`. The provider is asked. If it confirms that a subscription covers them, that one is linked again, and it earns tenure from then on |
| Give access that was not paid for | `--give-back --until 2027-01-31`. At most 366 days. It earns no tenure |
| Change which Stripe customer an account belongs to | The account page in the admin. The next event for that customer reaches them |

**Access that staff give until a date is not paid time**, and the two dates are kept apart. The account page goes on
showing the end of the paid time. The given date is on the `MembershipEnding`, and the member sees the later of the two.
No event and no nightly check ends it sooner, not even when a new subscription starts and stops in between. After that
date it ends like any other, without a second farewell email. Two kinds do not end by themselves, not even with the
nightly check switched on: members whose paid time was over before 2026-12-01, and members for whom the provider shows
nothing at all. The report then names the date and says to use "force deactivate".

**To change the date**, use "force deactivate" and then `--give-back` with the new one.

No email goes out when something is given back.

## Subscription Tier Reference

All nine tiers grant premium (`ACTIVE_PREMIUM_TIERS`). Discord roles: every ladder level and both
legacy premium tiers grant the **Premium** role (`PREMIUM_DISCORD_ROLE_TIERS`); the legacy
`supporter` tier alone grants **Premium+** (`SUPPORTER_DISCORD_ROLE_TIERS`).

The six ladder levels (`backer` ... `cornerstone`) are what the storefront sells; their ids live in
`STRIPE_PRODUCTS` / `STRIPE_LADDER_PRICES` / `PAYPAL_LADDER_PLANS`. The three tiers below are the
LEGACY ones, withdrawn from sale in 2026-08. `migrate_legacy_tiers` moves their holders onto the
ladder; the deploy checklist tracks whether it has run against production.

| Legacy tier | Migrates to | Discord role | Stripe Product (live) | PayPal Plan (live) |
|------|---------------|------|----------------------|-------------------|
| `premium_monthly` ($3.99/mo) | `backer` | Premium | `prod_ThsI3EuCssYlTT` | `P-6FE79903U4175840ENGLBP2A` |
| `premium_yearly` ($39.99/yr) | `backer` | Premium | `prod_ThsIi3Xd8fY2Hk` | `P-3SY42188DC612830VNGLBQMY` |
| `supporter` ($20/mo) | `sponsor` | Premium+ | `prod_ThtYQAPoY5pSCN` | `P-5PM309711C131563TNGLBQ3Q` |

⚠ A migrated `supporter` keeps the **Premium+** role permanently: `activate_subscription` only ever
adds roles, and `deactivate_subscription` picks the role to remove from `original_tier`, which is
`sponsor` by then. Known and accepted.

**The two providers migrate differently, and the asymmetry is permanent.** Stripe subscribers are
swapped onto the real ladder price (`migrate_legacy_tiers`, `proration_behavior='none'`, billing
anchor untouched). Subscriptions the command deliberately skips (`past_due`, `canceled`, or a
scheduled cancellation) stay on their legacy product, which is why the legacy `STRIPE_PRODUCTS`
entries must outlive the migration by a release. PayPal cannot be done that way: its revise endpoint requires the SUBSCRIBER to log in and re-approve whenever the billing
amount changes, and cancel-and-resubscribe would fire the farewell email and risk losing a paying
member over a one-cent difference. So the legacy PayPal holders keep their plan and their price, and
`LEGACY_PLAN_ADOPTION` in `users/constants.py` makes those two plan ids resolve to `backer`.

That map is a **drift guard**: the PayPal path re-derives a tier when a membership starts or comes back
(`BILLING.SUBSCRIPTION.ACTIVATED`, or a payment after it had stopped), and that would otherwise hand
those members their legacy slug straight back. An ordinary renewal does not touch the tier.

⚠ Do not deactivate the two legacy PayPal plans and do not clean their entries out of
`PAYPAL_PLANS`. They bill live subscriptions.

## Related Docs

- `../features/review-hub.md` : Review Hub features that premium unlocks
- `../features/dashboard.md` : Dashboard system (premium modules)
- `../../CLAUDE.md` : Project conventions including `Concept.absorb()` requirements
