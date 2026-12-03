"""Delete a badge series, or one badge of it, with everything that hangs off it (`badge_delete_service`).

Shows what would go and stops there. Add --confirm to do it.

    python manage.py delete_badge crash-bandicoot-fr                                      # show what would go
    python manage.py delete_badge crash-bandicoot-fr --replaced-by crash-bandicoot --confirm
    python manage.py delete_badge crash-bandicoot --badge mainline --confirm              # one badge of a series

--replaced-by sends the deleted series' old links to the series that took its place, and shows how many of its
holders would be left without a badge there.
Points follow at the next evaluation: nightly, or `evaluate_badges --series <slug>` after deleting one badge of it.
"""
from django.core.management.base import BaseCommand, CommandError

from trophies.models import BadgeSeries
from trophies.services.badge_delete_service import BadgeDeleteError, execute_delete, plan_delete


def _series(slug):
    try:
        return BadgeSeries.objects.select_related('title').get(series_slug=slug)
    except BadgeSeries.DoesNotExist:
        raise CommandError(f'No badge series "{slug}".')


class Command(BaseCommand):
    help = "Delete a badge series (or one badge of it) safely. Previews unless --confirm."

    def add_arguments(self, parser):
        parser.add_argument('series_slug')
        parser.add_argument('--badge', help="Delete only this badge of the series, by its key (as in ?group=<key>).")
        parser.add_argument('--replaced-by', metavar='SLUG', help="Send the old links to this series.")
        parser.add_argument('--confirm', action='store_true', help="Actually delete. Without it, nothing is written.")

    def handle(self, *args, **opts):
        series = _series(opts['series_slug'])
        replaced_by = _series(opts['replaced_by']) if opts['replaced_by'] else None
        try:
            plan = plan_delete(series, badge_key=opts['badge'], replaced_by=replaced_by)
        except BadgeDeleteError as e:
            raise CommandError(str(e))
        self._show(plan)
        if plan.blockers:
            raise CommandError('Not deleted. ' + ' '.join(plan.blockers))
        if not opts['confirm']:
            self.stdout.write(self.style.WARNING('\nNothing deleted. Run it again with --confirm to delete.'))
            return
        execute_delete(plan)
        sooner = '' if plan.whole_series else f', or now with: evaluate_badges --series {series.series_slug}'
        self.stdout.write(self.style.SUCCESS(f'\nDeleted. Points follow at the nightly evaluation{sooner}.'))

    def _show(self, plan):
        out, series = self.stdout.write, plan.series
        names = ', '.join(gb.label for gb in plan.badges) or 'none'
        out(f'{series.name} ({series.series_slug}): '
            + ('the whole series' if plan.whole_series else 'one badge of it'))
        out(f'  Badges: {names}')
        out(f'  Hunters holding one: {plan.holders:,}')
        if plan.whole_series:
            out(f'  Stages: {plan.stages}')
        for row in plan.left_out:
            out(f'  {row.badge.label}: {row.holders:,} hold it. In {plan.replaced_by.series_slug}, '
                f'{row.without_same:,} of them lack {row.badge.label} and {row.without_any:,} hold no badge at all')
        for title, lost, kept in plan.titles:
            out(f'  Title "{title.name}": {lost:,} lose it, {kept:,} keep it through another badge')
        if plan.whole_series:
            old = ', '.join([series.series_slug, *series.former_slugs])
            out(f'  Old links ({old}): ' + (f'go to {plan.replaced_by.series_slug}' if plan.replaced_by
                                            else 'stop working (use --replaced-by to keep them)'))
