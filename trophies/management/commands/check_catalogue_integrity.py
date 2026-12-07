"""Read-only check: concepts with no games that still hold hunters' content.

A merge empties a concept of games, moves its content to the survivor and deletes it. One cut off part-way (a
worker killed mid-merge on a deploy, before the TokenKeeper drained) leaves exactly this behind: a gameless
concept with ratings, reviews, roadmaps, list entries or badge stages still on it. So the founder runs this
before and after a deploy and compares the two lists; a concept that appears only afterwards is worth a look.

It changes nothing, and Postgres enforces that: everything runs in one transaction opened with
`SET TRANSACTION READ ONLY`, where any write fails. Safe on production.

Usage:
    python manage.py check_catalogue_integrity
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef

from trophies.models import Concept, Game
from trophies.services.concept_merge import concept_deletion_blockers, concepts_holding_content


class Command(BaseCommand):
    help = "Read-only: list concepts with no games that still hold hunters' content. Writes nothing."

    def handle(self, *args, **options):
        if connection.in_atomic_block:
            raise CommandError('Run outside a transaction: it opens its own read-only one.')
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION READ ONLY')
            found = self._concepts_holding_content()

        for concept_id, pk, blockers in found:
            self.stdout.write(f'{concept_id} (pk={pk}): {blockers}')
        self.stdout.write(f'{len(found)} gameless concept(s) holding content.')

    def _concepts_holding_content(self):
        # Narrowed in a fixed number of queries first; the per-concept detail runs only on what it finds, which
        # after a clean deploy is nothing.
        gameless = Concept.objects.filter(~Exists(Game.objects.filter(concept=OuterRef('pk'))))
        holding = Concept.objects.filter(pk__in=concepts_holding_content(gameless)).order_by('concept_id')
        found = []
        for concept in holding.only('pk', 'concept_id'):
            blockers = concept_deletion_blockers(concept)
            if blockers:
                found.append((concept.concept_id, concept.pk, blockers))
        return found
