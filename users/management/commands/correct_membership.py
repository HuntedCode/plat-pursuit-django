"""
Look at one member, end a membership whose paid time is over, or give back one that ended.

Usage:
    python manage.py correct_membership 123                                              # look
    python manage.py correct_membership 123 --end --reason "Jo: ..."                     # show what would happen
    python manage.py correct_membership 123 --end --reason "Jo: ..." --apply             # do it
    python manage.py correct_membership 123 --give-back --reason "Jo: ..." --apply
    python manage.py correct_membership 123 --give-back --until 2027-01-31 --reason "Jo: ..." --apply

Nothing changes without --apply. The reason goes to the staff log, which cannot know who ran a command, so start it
with your name.

  --end        The same checks as every night, for one member, and the same farewell email. It does not need the switch,
               and the limit does not apply. To end a membership WITHOUT an email, or one that this refuses, use
               "force deactivate" on the staff subscriptions page.
  --give-back  If the provider confirms that a subscription covers them, it is linked again. If not, it needs --until:
               then it is time we give, nothing automatic ends it before that date, and it earns no tenure. No email.
"""
from datetime import datetime, time, timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError

from core.services import audit
from users.models import CustomUser
from users.services import membership_expiry, membership_recovery
from users.services.membership_reconciliation import NotLiveMode, reconcile, require_live_mode


class Command(BaseCommand):
    help = 'Look at one member, end an expired membership, or give one back. Changes nothing without --apply.'

    def add_arguments(self, parser):
        parser.add_argument('user_id', type=int)
        what = parser.add_mutually_exclusive_group()
        what.add_argument('--end', action='store_true', help='End it, if the paid time is over')
        what.add_argument('--give-back', action='store_true', help='Give back what ended')
        parser.add_argument('--until', type=self._last_moment, help='YYYY-MM-DD, the last day of access (UTC)')
        parser.add_argument('--reason', default='', help='Who you are and why. For the staff log')
        parser.add_argument('--apply', action='store_true', help='Without this, nothing is changed')

    @staticmethod
    def _last_moment(value) -> datetime:
        return datetime.combine(datetime.strptime(value, '%Y-%m-%d'), time(23, 59, 59), tzinfo=dt_timezone.utc)

    def handle(self, *args, user_id, **options):
        if options['until'] and not options['give_back']:
            raise CommandError('--until only goes with --give-back.')
        if options['apply'] and not (options['end'] or options['give_back']):
            raise CommandError('--apply needs --end or --give-back.')
        try:
            require_live_mode()
            user = CustomUser.objects.get(pk=user_id)
            if options['apply']:
                audit.require_reason(options['reason'], error=CommandError)
            if options['end']:
                self._end(user, options)
            elif options['give_back']:
                self._give_back(user, options)
            else:
                self._show(user)
        except NotLiveMode as error:
            raise CommandError(f'Refused: {error}.') from None
        except CustomUser.DoesNotExist:
            raise CommandError('There is no such user.') from None
        if not options['apply']:
            self.stdout.write('Nothing was changed.')

    def _show(self, user):
        self.stdout.write(f"User {user.pk}: {user.premium_tier or 'no premium'}, "
                          f"through {user.subscription_provider or 'nobody'}")
        last = membership_recovery.last_ending(user)
        if last:
            given = f', given back until {last.given_back_until:%Y-%m-%d}' if last.given_back_until else ''
            self.stdout.write(f'Last ending: {last.pk}, {last.tier} through {last.provider}, {last.ended_at:%Y-%m-%d}, '
                              f'{last.evidence}{given}')
        if user.premium_tier and user.subscription_provider:
            self.stdout.write('By the subscriptions we have a record of (--end looks at everything first):')
            self._say(membership_expiry.look(user.pk))

    def _end(self, user, options):
        # The whole report, because only that also finds a subscription we have no link to.
        report = reconcile()
        if not report.complete:
            raise CommandError('The report is INCOMPLETE, so nobody can be ended now. Try again later.')
        members = membership_expiry.on_the_list(report)
        if user.pk not in members:
            raise CommandError('The report does not say that the paid time of this member is over.')
        if membership_expiry.unplaced(report):
            self.stdout.write(f'Check first that it is not theirs: {membership_expiry.unplaced(report)}.')

        def write_down(member, plan):
            membership_recovery.log(
                member, 'membership_ended', options['reason'].strip(), plan.ending.subscription_id,
                {'premium_tier': [user.premium_tier, member.premium_tier]},
                {'paid_through': plan.ending.paid_through, 'evidence': plan.ending.evidence,
                 'replaced_by': plan.replacement and plan.replacement.subscription_id})
        outcome = membership_expiry.look(user.pk, members[user.pk])
        if options['apply'] and outcome.result == membership_expiry.WOULD_END:
            outcome = membership_expiry.end(user.pk, membership_expiry.BY_COMMAND, write_down)
        self._say(outcome)
        if options['apply'] and outcome.result != membership_expiry.ENDED:
            raise CommandError('Nothing was changed.')

    def _give_back(self, user, options):
        try:
            if options['apply']:
                found = membership_recovery.give_back(user, options['until'], options['reason'])
            else:
                found = membership_recovery.offer(user, options['until'])
        except membership_recovery.NotPossible as reason:
            raise CommandError(f'Nothing was changed: {reason}.') from None
        self.stdout.write(f"{'Given back' if options['apply'] else 'Would give back'}: {found.describe()}.")

    def _say(self, outcome):
        self.stdout.write(f'User {outcome.user_id}: {outcome.result}. {outcome.detail}.')
