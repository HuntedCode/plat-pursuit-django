"""Split a trophy list's base group into curated DLC groups (or edit / undo a split).

For lists where PSN files DLC in the base group (find them with report_merged_dlc). Each --pack is
NAME=IDS, IDS being PSN trophy ids and ranges. The packs given are the list's WHOLE curated state:
trophies in no pack go back to the base game, and an existing curated pack left out is removed. A pack
named like an existing curated pack keeps its group (and its ratings). Other versions of the game with
the same list (same trophy ids and grades: BioShock's two PS3 lists) take the same packs automatically;
--no-siblings turns that off.

Examples:
    python manage.py curate_trophy_groups NPWR00352_00 \\
        --pack "Challenge Rooms=54-65" --reason "PSN lists the Challenge Rooms DLC in the base game" --dry-run
    python manage.py curate_trophy_groups NPWR00352_00 --clear --reason "undo"
"""

from django.core.management.base import BaseCommand, CommandError

from trophies.models import Game, Trophy, TrophyGroup, clean_title_field
from trophies.services.curated_group_service import (
    CuratedGroupError, Pack, apply_split, preview_split, same_list_versions,
)
from trophies.util_modules.curated_groups import curated_q


def parse_ids(spec):
    """'54-56, 60' -> (54, 55, 56, 60)."""
    ids = []
    for part in spec.split(','):
        part = part.strip()
        if not part:
            continue
        lo, sep, hi = part.partition('-')
        try:
            lo = int(lo)
            hi = int(hi) if sep else lo
        except ValueError:
            raise CommandError(f'"{part}" is not a trophy id or range.')
        if hi < lo:
            raise CommandError(f'"{part}" runs backwards.')
        ids.extend(range(lo, hi + 1))
    if not ids:
        raise CommandError(f'"{spec}" names no trophies.')
    return tuple(ids)


def parse_pack(spec):
    name, sep, ids = spec.rpartition('=')
    if not sep or not name.strip():
        raise CommandError(f'--pack "{spec}" must be NAME=IDS, e.g. "Challenge Rooms=54-65".')
    return name.strip(), parse_ids(ids)


class Command(BaseCommand):
    help = ("Split trophy lists' base group into curated DLC groups, edit a split, or undo one. The packs "
            "given are the list's whole curated state. Badges follow on the nightly evaluate_badges.")

    def add_arguments(self, parser):
        parser.add_argument('games', nargs='+', help='np_communication_ids of lists sharing these packs.')
        parser.add_argument('--pack', action='append', default=[], help='NAME=IDS, repeatable.')
        parser.add_argument('--clear', action='store_true', help='Undo the split: every trophy back to the base game.')
        parser.add_argument('--reason', default='', help='Required (the staff audit log keeps it).')
        parser.add_argument('--dry-run', action='store_true', help='Validate and show the result without saving.')
        parser.add_argument('--no-siblings', action='store_true',
                            help='Only the lists named, not other versions of the game with the same list.')

    def handle(self, *args, **options):
        specs = [parse_pack(p) for p in options['pack']]
        if bool(specs) == options['clear']:
            raise CommandError('Give the packs with --pack, or --clear to undo a split (not both).')
        failed = []
        for game in self._games(options['games'], failed, with_siblings=not options['no_siblings'],
                                clearing=options['clear']):
            np_id = game.np_communication_id
            packs = self._packs(game, specs)
            try:
                if options['dry_run']:
                    result = preview_split(game, packs)
                else:
                    result = apply_split(game, packs, actor=None, reason=options['reason'])
            except CuratedGroupError as exc:
                failed.append(np_id)
                self.stderr.write(self.style.ERROR(f'{np_id}: {exc}'))
                continue
            self._report(game, packs, result, dry_run=options['dry_run'])
        if failed:
            raise CommandError(f"Not applied: {', '.join(failed)}")

    def _games(self, np_ids, failed, *, with_siblings, clearing):
        """The lists named, each followed by the other versions of its game with the same list (unless
        told not to), each once. Undoing, a version with nothing to undo is passed over, not failed."""
        seen = set()
        for np_id in np_ids:
            game = Game.objects.filter(np_communication_id=np_id.strip()).first()
            if game is None:
                failed.append(np_id)
                self.stderr.write(self.style.ERROR(f'{np_id}: no such list.'))
                continue
            for target in [game, *(same_list_versions(game) if with_siblings else [])]:
                if target.pk in seen:
                    continue
                seen.add(target.pk)
                if target.pk != game.pk:
                    if clearing and not target.trophy_groups_curated:
                        self.stdout.write(f'{target.np_communication_id} has the same list but was never split: skipped.')
                        continue
                    does = 'is undone too' if clearing else 'takes the same packs'
                    self.stdout.write(f'{target.np_communication_id} has the same list as {game.np_communication_id}: '
                                      f'it {does} (--no-siblings to skip).')
                yield target

    @staticmethod
    def _packs(game, specs):
        """Keep an existing curated group for a pack of the same name, so editing a split keeps its id
        (and the concept group's ratings) rather than minting a new one."""
        existing = {g.trophy_group_name.casefold(): g.trophy_group_id
                    for g in TrophyGroup.objects.filter(game=game).filter(curated_q())}
        return [Pack(name=name, trophy_ids=ids, group_id=existing.get(clean_title_field(name).casefold()))
                for name, ids in specs]

    def _report(self, game, packs, result, *, dry_run):
        names = dict(Trophy.objects.filter(game=game).values_list('trophy_id', 'trophy_name'))
        verb = 'Would apply' if dry_run else 'Applied'
        self.stdout.write(self.style.SUCCESS(f'\n{verb}: {game.title_name} ({game.np_communication_id})'))
        for pack in packs:
            gid = result.group_ids[clean_title_field(pack.name.strip())]
            self.stdout.write(f'  {gid}  {clean_title_field(pack.name.strip())}: {len(pack.trophy_ids)} trophies')
            for trophy_id in pack.trophy_ids:
                self.stdout.write(f'        {trophy_id:>4}  {names.get(trophy_id, "?")}')
        if result.returned_to_base:
            self.stdout.write(f'  Back to the base game: {", ".join(map(str, result.returned_to_base))}')
        if result.removed_group_ids:
            self.stdout.write(f'  Removed: {", ".join(result.removed_group_ids)}')
        if result.unobtainable_moved:
            self.stdout.write(self.style.WARNING(
                f'  Flagged unobtainable and moved out of the base game (it no longer excuses the platinum): '
                f'{", ".join(map(str, result.unobtainable_moved))}'))
        if result.unobtainable_returned:
            self.stdout.write(self.style.WARNING(
                f'  Flagged unobtainable and back in the base game (it excuses the platinum again): '
                f'{", ".join(map(str, result.unobtainable_returned))}'))
        if not dry_run:
            self.stdout.write(f'  Rebuilt per-group standings for {result.owners_rebuilt} owner(s). '
                              f'Badges follow on the nightly evaluate_badges.')
