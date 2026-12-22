from django.core.management.base import BaseCommand, CommandError

from trophies.models import Concept, Game
from trophies.services.catalogue_locks import GAME, lock, operation
from trophies.util_modules.db_errors import drop_broken_connection


class Command(BaseCommand):
    help = "Create stub Concepts for games that don't have one"

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Preview how many games would be affected without making changes')

    def handle(self, *args, **options):
        pks = list(Game.objects.filter(concept__isnull=True).order_by('pk').values_list('pk', flat=True))
        total = len(pks)

        if total == 0:
            self.stdout.write("All games already have concepts. Nothing to do.")
            return

        if options['dry_run']:
            self.stdout.write(f"[DRY RUN] {total} game(s) without concepts found. No changes made.")
            return

        created = failed = 0
        for pk in pks:
            try:
                game = self._stub(pk)
            except Exception as exc:
                failed += 1
                self.stderr.write(self.style.ERROR(f"  game pk={pk} failed: {exc}"))
                drop_broken_connection()
                continue
            if game is not None:
                created += 1
                self.stdout.write(f"  [{created}/{total}] Created concept {game.concept.concept_id} for {game.title_name}")

        summary = f"{created} stub concept(s) created, {total - created - failed} game(s) placed by sync meanwhile"
        if failed:
            raise CommandError(f"{failed} game(s) failed. {summary}. Run it again to retry them.")
        self.stdout.write(self.style.SUCCESS(f"Backfill complete. {summary}."))

    def _stub(self, pk):
        """The game on its new stub, or None if it found a concept (or was deleted) since the list was read."""
        stub_id = Concept.next_stub_id()    # waits on Redis, so before the lock
        with operation():
            lock(Game, [pk], rank=(GAME,))
            game = Game.objects.filter(pk=pk, concept__isnull=True).first()
            if game is not None:
                game.add_concept(Concept.create_default_concept(game, concept_id=stub_id), source='command')
            return game
