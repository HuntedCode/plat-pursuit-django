"""One-off janitor for orphan Concepts with zero Games.

Concepts are normally absorb-and-deleted by `Game.add_concept` when the last
Game leaves. Edge cases observed during the anchor migration produced orphan
empty Concepts — `232911` after a manual_anchor_selected run, the `PP_5232`
stub spotted during a batch — where the cascade didn't fire and a Concept
sits in the DB with no Games linked.

This command finds those, optionally previews them, and deletes them. Social
data on these empty Concepts is migrated to a target Concept if one exists
at the same canonical IGDB id. Without a target, the catalogue's guarded
delete decides (`trophies.services.concept_merge`): a concept still holding
hunters' content (ratings, reviews, roadmaps, list entries, badge stages, ...)
is SKIPPED and reported, never dropped. The dry run shows the same verdict.

Usage:
    python manage.py cleanup_empty_concepts --dry-run        # report only
    python manage.py cleanup_empty_concepts                  # actually delete

Filters:
    --concept-id <id>   only act on this specific concept_id
    --pp-only           only delete PP_* stubs (skips legacy PSN-style ids)
    --limit N           process at most N
"""
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from trophies.models import Concept
from trophies.services.checked_merge import MergeConflictError
from trophies.services.concept_merge import DeletionRefused, concept_deletion_blockers, guarded_delete
from trophies.services.igdb_service import IGDBService
from trophies.util_modules.db_errors import drop_broken_connection


class Command(BaseCommand):
    help = (
        'Delete Concepts with zero Games. Migrates social data to a '
        'canonical-IGDB-anchored target Concept when one exists; otherwise '
        "deletes it only if it holds no hunters' content, and reports the rest."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be deleted without writing.',
        )
        parser.add_argument(
            '--concept-id', type=str, default=None,
            help='Only act on this specific concept_id (e.g. "232911").',
        )
        parser.add_argument(
            '--pp-only', action='store_true',
            help='Only delete PP_* stubs; skip legacy PSN-style ids.',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Process at most N empty Concepts.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']

        # EMPTY OF GAMES **AND** UNREFERENCED BY ANY LIST.
        #
        # `GameListItem.concept` is CASCADE, so deleting a concept a hunter has in a list silently
        # takes the row with it -- outside the service, which means `game_count` is never recounted
        # and `position` is never re-compacted. Both failures are quiet and permanent:
        # `PositiveIntegerField` means the service can never walk an inflated count back down, and
        # the browse grid SORTS and FILTERS on it; a `position` gap breaks
        # `attach_cover_games`'s `position__lt=N` bound, so a four-game list renders three covers.
        #
        # Reachable, not theoretical: the adder searches concepts by title alone, and a concept
        # with no trophy list is a perfectly ordinary list entry (`covers.py` says so). The guarded
        # delete below would refuse such a concept anyway; filtering here keeps it out of the report.
        #
        # Excluded rather than repaired with a `post_delete` receiver: a concept somebody has
        # curated into a list is not "empty" in the sense this command means, and a signal on a
        # hot model to undo a delete that should not happen is the weaker of the two fixes.
        qs = Concept.objects.annotate(
            game_count=Count('games')
        ).filter(game_count=0).filter(list_entries__isnull=True)

        if options['concept_id']:
            qs = qs.filter(concept_id=options['concept_id'])
        if options['pp_only']:
            qs = qs.filter(concept_id__startswith='PP_')
        if options['limit']:
            qs = qs[:options['limit']]

        empties = list(qs.select_related('igdb_match'))
        if not empties:
            self.stdout.write(self.style.SUCCESS('No empty Concepts found.'))
            return

        self.stdout.write(
            f'Found {len(empties)} empty Concept(s):'
        )

        deleted = 0
        absorbed_into = 0
        skipped = 0
        errors = 0
        for c in empties:
            match = getattr(c, 'igdb_match', None)
            target = None
            target_id_label = '(none)'
            if match and match.igdb_id:
                canonical = IGDBService._resolve_canonical_igdb_id(
                    match.raw_response or {}, match.igdb_id
                )
                target = Concept.objects.filter(
                    concept_id=str(canonical)
                ).first()
                if target and target.pk != c.pk:
                    target_id_label = repr(target.concept_id)
                else:
                    target = None  # don't absorb into self
            self.stdout.write(
                f'  {c.concept_id!r} (pk={c.pk}, title={c.unified_title!r}) '
                f'→ absorb into: {target_id_label}'
            )
            if dry_run:
                if target is None:
                    blockers = concept_deletion_blockers(c)
                    if blockers:
                        self.stdout.write(f'    would SKIP, holds content: {blockers}')
                continue
            try:
                if target is None:
                    guarded_delete(c)
                elif target.merge_in(c, source='command'):
                    absorbed_into += 1
                else:
                    skipped += 1
                    self.stdout.write(self.style.WARNING(
                        f'    kept {c.concept_id!r}: it gained a game, or is already gone'
                    ))
                    continue
                deleted += 1
            except DeletionRefused as refused:
                skipped += 1
                self.stdout.write(self.style.WARNING(
                    f'    kept {c.concept_id!r}: {refused.blockers}'
                ))
            except MergeConflictError as refused:
                skipped += 1
                self.stdout.write(self.style.WARNING(
                    f'    kept {c.concept_id!r}, both concepts hold content: {refused.conflicts}'
                ))
            except Exception as exc:
                errors += 1
                self.stderr.write(self.style.ERROR(
                    f'    failed for {c.concept_id!r}: {exc}'
                ))
                drop_broken_connection()

        self.stdout.write('')
        if dry_run:
            self.stdout.write(self.style.WARNING(
                f'[DRY RUN] Would delete {len(empties)} empty Concept(s). '
                f'Re-run without --dry-run to apply.'
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f'Done. Deleted {deleted}, absorbed-into-target {absorbed_into}, '
                f'kept {skipped}, errors {errors}.'
            ))
            if errors:
                raise CommandError(f'{errors} concept(s) failed and were left as they were. Run it again to retry them.')
