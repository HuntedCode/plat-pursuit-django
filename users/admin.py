from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from allauth.account.models import EmailAddress
from allauth.account.admin import EmailAddressAdmin as BaseEmailAddressAdmin
from .models import CustomUser, SubscriptionPeriod
from .forms import AdminAddUserForm

class PSNLinkedFilter(admin.SimpleListFilter):
    title = "PSN linked"
    parameter_name = "psn_linked"

    def lookups(self, request, model_admin):
        return [("yes", "Yes"), ("no", "No")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(profile__is_linked=True)
        if self.value() == "no":
            return queryset.exclude(profile__is_linked=True)


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    add_form = AdminAddUserForm

    # Fields for list view (efficient, searchable)
    list_display = ('email', 'is_linked_to_profile', 'premium_tier', 'subscription_provider', 'email_prefs_summary', 'user_timezone', 'timezone_confirmed', 'is_staff', 'is_active', 'date_joined')
    list_select_related = ('profile',)
    list_filter = (
        'role',
        'is_staff',
        'is_active',
        'is_superuser',
        'premium_tier',
        'subscription_provider',
        'user_timezone',
        ('timezone_confirmed_at', admin.EmptyFieldListFilter),
        PSNLinkedFilter,
        'role',
    )
    search_fields = ('email', 'profile__psn_username', 'profile__display_psn_username')
    ordering = ('email',)
    date_hierarchy = 'date_joined'

    fieldsets = (
        (None, {'fields': ('email', 'password')}),
        ('Personal Info', {
            'fields': ('user_timezone', 'timezone_confirmed_at', 'premium_tier', 'browse_defaults'),
            'description': 'Clearing "timezone confirmed at" re-arms the recap’s first-run timezone '
                           'prompt. A device that dismissed the prompt stays quiet for 30 days from that '
                           'dismissal, so it may not reappear instantly on the browser it was closed on. '
                           'The zone itself is what months are bucketed by.',
        }),
        ('Subscription', {'fields': ('gifted_tier', 'subscription_provider', 'stripe_customer_id', 'paypal_subscription_id', 'paypal_cancel_at')}),
        ('Email Preferences', {'fields': ('email_preferences',)}),
        ('Permissions', {
            'fields': ('role', 'is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions'),
            'description': 'Role drives the service mark and the admin flag: Administrator keeps '
                           '"staff status" on, Moderator turns it off (moderators get the mod toolset, '
                           'not this admin). Un-ticking "staff status" on an Administrator demotes the '
                           'role too -- the two never disagree.',
        }),
        ('Important Dates', {'fields': ('last_login', 'date_joined')}),
    )

    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('email', 'user_timezone', 'usable_password', 'password1', 'password2'),
        }),
    )

    @admin.display(boolean=True, ordering='timezone_confirmed_at', description='TZ confirmed')
    def timezone_confirmed(self, obj):
        """Whether the hunter has ever answered, which is the question the stamp exists to answer.

        `user_timezone` is non-null with a UTC default, so its VALUE cannot distinguish a London user who
        never touched it from one who deliberately chose UTC. Showing the raw datetime in the list would
        be noise; showing the boolean makes the never-answered population visible at a glance, and the
        filter beside it makes them selectable.
        """
        return obj.timezone_confirmed_at is not None

    class Meta:
        model = CustomUser

    def save_model(self, request, obj, form, change):
        """The site reads premium from the profile, so a tier set or cleared here has to reach it too."""
        super().save_model(request, obj, form, change)
        if 'premium_tier' in form.changed_data:
            from users.services.subscription_service import SubscriptionService
            SubscriptionService.reconcile_premium(obj)

    def is_linked_to_profile(self, obj):
        return hasattr(obj, "profile") and obj.profile.is_linked

    is_linked_to_profile.boolean = True
    is_linked_to_profile.short_description = "PSN Linked"

    def email_prefs_summary(self, obj):
        """Display email preferences summary in list view."""
        from users.services.email_preference_service import EmailPreferenceService
        prefs = EmailPreferenceService.get_user_preferences(obj)

        # Check if globally unsubscribed
        if prefs.get('global_unsubscribe', False):
            return "❌ Unsubscribed (All)"

        # Count enabled preferences
        enabled = sum([
            prefs.get('monthly_recap', True),
            prefs.get('badge_notifications', True),
            prefs.get('subscription_notifications', True),
            prefs.get('admin_announcements', True),
            prefs.get('weekly_digest', True),
        ])

        if enabled == 5:
            return "✅ All Enabled"
        elif enabled == 0:
            return "⊘ None Enabled"
        else:
            return f"◐ {enabled}/5 Enabled"

    email_prefs_summary.short_description = "Email Preferences"


@admin.register(SubscriptionPeriod)
class SubscriptionPeriodAdmin(admin.ModelAdmin):
    list_display = ('user', 'started_at', 'ended_at', 'provider', 'duration_days_display', 'notes')
    list_select_related = ('user',)
    list_filter = ('provider', 'ended_at')
    search_fields = ('user__email', 'notes')
    raw_id_fields = ('user',)
    readonly_fields = ('duration_days_display',)
    ordering = ('-started_at',)
    date_hierarchy = 'started_at'

    def duration_days_display(self, obj):
        return f"{obj.duration_days} days"
    duration_days_display.short_description = "Duration"


# Override allauth's default EmailAddress admin to add resend action
admin.site.unregister(EmailAddress)

@admin.register(EmailAddress)
class CustomEmailAddressAdmin(BaseEmailAddressAdmin):
    actions = ['make_verified', 'resend_confirmation_email']

    @admin.action(description="Resend confirmation email to selected addresses")
    def resend_confirmation_email(self, request, queryset):
        unverified = queryset.filter(verified=False)
        skipped = queryset.filter(verified=True).count()

        sent = 0
        failed = 0
        for email_address in unverified:
            try:
                email_address.send_confirmation(request=request, signup=False)
                sent += 1
            except Exception as e:
                failed += 1
                self.message_user(
                    request,
                    f"Failed to send to {email_address.email}: {e}",
                    level=messages.ERROR,
                )

        if sent:
            self.message_user(request, f"Sent {sent} confirmation email(s).", level=messages.SUCCESS)
        if skipped:
            self.message_user(request, f"Skipped {skipped} already verified email(s).", level=messages.WARNING)
        if not sent and not skipped and not failed:
            self.message_user(request, "No email addresses selected.", level=messages.WARNING)
