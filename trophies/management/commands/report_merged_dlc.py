"""Report trophy lists whose platinum did not need some base-game trophies: DLC PSN files as base game.

Read-only. The report is for staff, who check each list and split it by hand. See
trophies/services/merged_dlc_service.py for how a trophy is judged.

Examples:
    python manage.py report_merged_dlc
    python manage.py report_merged_dlc --platform PS3 --limit 500
    python manage.py report_merged_dlc --game NPWR00352_00
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError

from trophies.models import Game
from trophies.services.merged_dlc_service import DEFAULT_MIN_HOLDERS, DEFAULT_SAMPLE_SIZE, find_merged_dlc

PROGRESS_EVERY = 1000
# The only Game fields the report reads: skips loading the large JSON columns per row.
REPORT_FIELDS = ('id', 'np_communication_id', 'title_name', 'title_platform')


def id_ranges(ids):
    """[54, 55, 56, 60] -> '54-56, 60': the IDs staff will select, readable at a glance."""
    ranges = []
    for i in sorted(ids):
        if ranges and i == ranges[-1][1] + 1:
            ranges[-1][1] = i
        else:
            ranges.append([i, i])
    return ', '.join(str(a) if a == b else f'{a}-{b}' for a, b in ranges)


class Command(BaseCommand):
    help = (
        "Report trophy lists whose platinum holders platted without some base-game trophies (never "
        "earned, or earned after the platinum): DLC that PSN files in the base list. Read-only. "
        "Lists are picked by Game.plats_earned_count, which recalc_earn_rates refreshes nightly."
    )

    def add_arguments(self, parser):
        parser.add_argument('--game', help='Check one list by np_communication_id (e.g. NPWR00352_00).')
        parser.add_argument('--platform', help='Only lists on this platform (e.g. PS3).')
        parser.add_argument('--limit', type=int, help='Check at most this many lists, most platted first.')
        parser.add_argument(
            '--sample', type=int, default=DEFAULT_SAMPLE_SIZE,
            help=f'Most recent platinum holders checked per list (default {DEFAULT_SAMPLE_SIZE}).',
        )
        parser.add_argument(
            '--min-holders', type=int, default=DEFAULT_MIN_HOLDERS,
            help=f'Holders who must have platted without a trophy to flag it (default {DEFAULT_MIN_HOLDERS}).',
        )

    def handle(self, *args, **options):
        sample, min_holders = options['sample'], options['min_holders']
        if sample < 1 or min_holders < 1:
            raise CommandError('--sample and --min-holders must be at least 1.')
        if min_holders > sample:
            raise CommandError('--min-holders cannot be more than --sample: nothing could ever be flagged.')

        if options['limit'] is not None and options['limit'] < 1:
            raise CommandError('--limit must be at least 1.')
        if options['game'] and (options['platform'] or options['limit']):
            raise CommandError('--game checks one list; it cannot be combined with --platform or --limit.')

        games = self._games(options, min_holders)
        checked = flagged = 0
        failed = []
        for game in games.iterator():
            checked += 1
            if checked % PROGRESS_EVERY == 0:
                self.stderr.write(f'  checked {checked} lists...')
            try:
                finding = find_merged_dlc(game, sample_size=sample, min_holders=min_holders)
            except OperationalError as exc:
                # One list hitting the statement timeout must not end a run over thousands.
                failed.append(game.np_communication_id)
                self.stderr.write(f'  {game.np_communication_id} failed ({exc.__class__.__name__}); skipped.')
                continue
            if finding is None:
                continue
            flagged += 1
            self._write_finding(finding)

        if failed:
            self.stdout.write(self.style.WARNING(
                f"\n{len(failed)} list(s) failed and were skipped; retry each with --game: {', '.join(failed)}"
            ))
        self.stdout.write(self.style.SUCCESS(
            f'Checked {checked} list(s); {flagged} have base-game trophies their platinum did not need.'
        ))

    def _games(self, options, min_holders):
        if options['game']:
            games = Game.objects.filter(np_communication_id=options['game'].strip()).only(*REPORT_FIELDS)
            if not games.exists():
                raise CommandError(f"No game with np_communication_id {options['game']!r}.")
            return games
        games = (
            Game.objects.filter(plats_earned_count__gte=min_holders)
            .order_by('-plats_earned_count', 'id')
            .only(*REPORT_FIELDS)
        )
        if options['platform']:
            games = games.filter(title_platform__contains=[options['platform'].strip().upper()])
        if options['limit']:
            games = games[:options['limit']]
        return games

    def _write_finding(self, finding):
        game, trophies = finding.game, finding.trophies
        platforms = '/'.join(game.title_platform or []) or '?'
        self.stdout.write(
            f"\n{game.title_name} ({platforms}) {game.np_communication_id}: "
            f"{len(trophies)} trophies not needed for the platinum, IDs {id_ranges(t.trophy_id for t in trophies)}"
        )
        for t in trophies:
            self.stdout.write(
                f"  {t.trophy_id:>4}  {t.trophy_type:<8} {t.name}  "
                f"({t.holders_without} of {finding.holders_checked} holders platted without it)"
            )
