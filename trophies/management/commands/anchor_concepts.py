"""Migrate Concepts to IGDB-anchored identity.

Each batch is one GameFamily (its Concepts and their Games), or one Concept
without a family. All its IGDB work comes first, without locks. Then its moves,
merges and reviews are saved in one transaction, all or none
(`checked_merge.apply_plan`). A batch that fails is reported and left as it was,
the run goes on, and the command exits with an error at the end.

Per Game we run `IGDBService.match_game` to get its IGDB id (the specific
version, "raw") and its family's canonical id, group by raw id, and then for
each group either:

  - auto-move the Games to the Concept standing for that version, created at
    `concept_id = str(raw_igdb_id)` if there is none (`find_target`), with its
    IGDBMatch refreshed so media is captured, or
  - flag the Game with a `ConceptJoinReview` entry when the trophy-metric
    fingerprint diverges from the target's existing Games, the identity
    cross-check trips a soft signal, or a concept_id collision is detected
    (a Concept of another family owns `str(raw_igdb_id)`).

A Concept can be both a target and a source in one batch. Games that arrived on
it earlier in the batch are then judged again with its own, so the Games of one
version all end up on one Concept.

Source Concepts emptied by all-Games-moved-out are merged into the Concept
their last Game went to. Source Concepts left with NO_MATCH-only Games stay in place (no timestamp) and get
re-evaluated on a future run when IGDB enrichment may have improved.

If a source Concept's Games split across multiple canonical IGDB ids, the
whole Concept is escalated to the review queue (one ConceptJoinReview per
Game) and not auto-split, because the social-data routing decision is
unsafe to automate.

Resumable: `Concept.anchor_migration_completed_at` is the per-Concept skip
flag. A Family is "done" when none of its Concepts are null on that field.

Usage:
    python manage.py anchor_concepts [--family N] [--orphans] [--limit N]
                                     [--dry-run] [--api-delay 0.5]
                                     [--non-shovelware]

Note: there's no concept_id collision pre-flight pass. PSN concept_ids that
happen to be bare integers exist throughout the DB and are typically far
larger than any IGDB game id, so a "look for bare-integer concept_ids" scan
would refuse to start on legitimate state. The mid-batch collision check
inside `find_target` is the actual safety net: when a Concept already owns
`str(raw_igdb_id)`, it verifies that one's IGDBMatch resolves to the same
canonical id. If not, the Game is flagged with `concept_id_collision` and the
batch moves on.
"""
import time
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from trophies.models import (
    Concept, ConceptJoinReview, GameFamily, IGDBMatch,
)
from trophies.services.checked_merge import Plan, apply_plan
from trophies.services.concept_anchor_service import (
    TargetCollision, TargetPreparer, compare_trophy_metrics, find_target, identity_cross_check, stamp_anchored,
    trophy_fingerprint,
)
from trophies.services.igdb_service import IGDBService
from trophies.util_modules.db_errors import drop_broken_connection


class Command(BaseCommand):
    help = (
        "Migrate Concepts to IGDB-anchored identity. Batched by GameFamily; "
        "resumable via Concept.anchor_migration_completed_at. Flags ambiguous "
        "placements to ConceptJoinReview for staff resolution."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--family', type=int, default=None,
            help='Process just this GameFamily id (skips orphan-Concept pass).',
        )
        parser.add_argument(
            '--concept', type=str, default=None,
            help=(
                'Process just this single Concept by concept_id (e.g. '
                '"215266" or "152231-1"). Runs the per-game matcher on every '
                'Game in the Concept and routes them to their IGDB-anchored '
                'destination(s). Use for targeted re-runs after admin '
                'cleanup or to retry a single stuck Concept without '
                'reprocessing its entire family.'
            ),
        )
        parser.add_argument(
            '--orphans', action='store_true',
            help='Process only Family-less Concepts (one mini-batch per Concept).',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Stop after N families processed (orphan pass is unbounded).',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Run matching + decision logic but do not write to the database.',
        )
        parser.add_argument(
            '--api-delay', type=float, default=0.5,
            help='Seconds to sleep after each IGDB canonical-data fetch.',
        )
        parser.add_argument(
            '--non-shovelware', action='store_true',
            help=(
                'Skip Families and orphan Concepts whose every Game is '
                'flagged as shovelware (auto_flagged or manually_flagged). '
                'Use to focus a run on legitimate games and skip junk the '
                'shovelware detector has already caught. Implemented by '
                'restricting the iterated queryset to records with at least '
                'one Game whose shovelware_status is clean or '
                'manually_cleared. Has NO effect when --family or --concept '
                'is set — those are explicit single-target overrides.'
            ),
        )

    def handle(self, *args, **options):
        self.dry_run = options['dry_run']
        self.api_delay = options['api_delay']
        self.non_shovelware = options['non_shovelware']
        # Django's --verbosity (0..3). 1 is the default, 2 unlocks per-game
        # match tracing via self._vlog, 3 also flips IGDBService._debug_scoring
        # which dumps full per-candidate scoring breakdowns (platform skips,
        # title ratios, modifiers) directly to stdout from inside the matcher.
        self.verbosity = int(options.get('verbosity', 1))
        if self.verbosity >= 3:
            IGDBService._debug_scoring = True

        self.totals = Counter()
        self.failed = 0
        self.start_time = time.time()

        if options['concept'] is not None:
            # Explicit single-target override; --non-shovelware does not apply.
            self._process_single_concept(options['concept'])
        elif options['family'] is not None:
            # Explicit single-target override; --non-shovelware does not apply.
            families = GameFamily.objects.filter(pk=options['family'])
            self._process_families(families, limit=None)
        elif options['orphans']:
            self._process_orphans(limit=options['limit'])
        else:
            families = GameFamily.objects.order_by('pk')
            if self.non_shovelware:
                families = self._exclude_all_shovelware_families(families)
            self._process_families(families, limit=options['limit'])
            if options['limit'] is None:
                self._process_orphans(limit=None)

        self._print_summary()
        if self.failed:
            raise CommandError(f'{self.failed} batch(es) failed and were left as they were. See above, then run again.')

    # ------------------------------------------------------------------
    # Top-level iteration
    # ------------------------------------------------------------------

    def _process_families(self, families_qs, limit):
        # Keys first: a failed batch may cost the connection, and an open cursor with it.
        count = 0
        for pk in list(families_qs.values_list('pk', flat=True)):
            if limit is not None and count >= limit:
                break
            family = GameFamily.objects.filter(pk=pk).first()
            if family is None or self._family_is_done(family):
                continue
            self._process_family_batch(family)
            count += 1

    def _family_is_done(self, family):
        return not family.concepts.filter(
            anchor_migration_completed_at__isnull=True
        ).exists()

    def _process_family_batch(self, family):
        self.stdout.write(self.style.HTTP_INFO(
            f'\n=== Family #{family.pk} "{family.canonical_name}" '
            f'(igdb_id={family.igdb_id}) ==='
        ))
        # Busiest Concepts first: their Games are the reference the others are compared with.
        concepts = list(family.concepts.filter(anchor_migration_completed_at__isnull=True))
        concepts.sort(key=lambda c: -c.games.count())
        self._run_batch(concepts)

    def _process_single_concept(self, concept_id):
        """Run the per-game matcher on every Game in one Concept.

        One batch, like a family: the Concept's Games either all migrate or
        none do.

        Resolves the input by `concept_id` (string), not by pk — that's
        what staff see in admin output and verbose traces.
        """
        try:
            concept = Concept.objects.get(concept_id=concept_id)
        except Concept.DoesNotExist:
            raise CommandError(
                f'No Concept exists with concept_id={concept_id!r}'
            )

        family_label = (
            f'Family #{concept.family_id} "{concept.family.canonical_name}"'
            if concept.family_id else 'no family (orphan)'
        )
        self.stdout.write(self.style.HTTP_INFO(
            f'\n=== Concept {concept.concept_id!r} '
            f'"{concept.unified_title}" ({family_label}) ==='
        ))
        self._run_batch([concept])

    def _exclude_all_shovelware_families(self, families_qs):
        """Restrict a GameFamily queryset to families with at least one Game
        whose shovelware_status is clean or manually_cleared.

        Families whose every Game is auto- or manually-flagged drop out — the
        shovelware detector has already triaged them and there's no value in
        re-running the anchor pipeline against them. manually_cleared counts
        as clean (staff explicitly OK'd the auto flag). distinct() guards
        against the family->concept->game join multiplying rows.
        """
        return families_qs.filter(
            concepts__games__shovelware_status__in=('clean', 'manually_cleared'),
        ).distinct()

    def _exclude_all_shovelware_concepts(self, concepts_qs):
        """Mirror of `_exclude_all_shovelware_families` for direct Concept
        querysets (used by the orphan pass). Keep concepts with at least one
        non-shovelware Game."""
        return concepts_qs.filter(
            games__shovelware_status__in=('clean', 'manually_cleared'),
        ).distinct()

    def _process_orphans(self, limit):
        qs = Concept.objects.filter(
            family__isnull=True,
            anchor_migration_completed_at__isnull=True,
        ).order_by('pk')
        if self.non_shovelware:
            qs = self._exclude_all_shovelware_concepts(qs)
        self.stdout.write(self.style.HTTP_INFO(
            f'\n=== Orphan Concepts (no Family) ==='
        ))
        count = 0
        for pk in list(qs.values_list('pk', flat=True)):
            if limit is not None and count >= limit:
                break
            source_concept = Concept.objects.filter(pk=pk).first()
            if source_concept is None:
                continue    # merged into another Concept since the list was read
            self._run_batch([source_concept])
            count += 1

    # ------------------------------------------------------------------
    # One batch: match, plan, apply, report
    # ------------------------------------------------------------------

    def _run_batch(self, concepts):
        try:
            matched = [(concept, self._match_games(concept)) for concept in concepts]
            preparer = TargetPreparer()
            if self.dry_run:
                plan = self._make_plan(matched, preparer)
            else:
                plan = apply_plan(
                    lambda: self._make_plan(matched, preparer), source='command', record=self._record,
                )
        except Exception as exc:
            self.failed += 1
            names = ', '.join(repr(concept.concept_id) for concept in concepts)
            self.stderr.write(self.style.ERROR(f'  {names}: failed, nothing moved: {exc}'))
            drop_broken_connection()
            return
        # Only now: a plan that went stale and was made again must not be counted or shown twice.
        self.totals.update(plan.details['counts'])
        self.totals['batches_processed'] += 1
        for line in plan.details['lines']:
            self.stdout.write(line)

    def _make_plan(self, matched, preparer):
        plan = Plan()
        plan.details = {'counts': Counter(), 'lines': [], 'empty': [], 'reviews': [], 'moved': set(), 'targets': {},
                        'settled': {}}
        by_game = {p['game'].pk: p for _, proposals in matched for p in proposals}
        for source_concept, _ in matched:
            self._plan_concept(plan, preparer, source_concept, by_game)
        counts, created = plan.details['counts'], list(plan.details['targets'].values())
        counts.update(targets_created=sum(created), targets_reused=len(created) - sum(created),
                      games_moved=len(plan.details['moved']))
        return plan

    def _record(self, plan):
        settled = {concept.pk: concept for _, concept in plan.moves.values()}
        for concept in [*settled.values(), *plan.details['empty']]:
            stamp_anchored(concept)
        for review in plan.details['reviews']:
            # Its target may have been merged away by this same batch: the review follows the games that were there,
            # unless they belong to another version. Then it names none, and approving finds or creates the right one.
            target = review['target'] and plan.final(review['target'])
            if target != review['target'] and not IGDBMatch.objects.filter(
                    concept=target, igdb_id=review['proposal']['match']['raw_igdb_id']).exists():
                target = None
            self._write_review(review['proposal'], target, review['flags'])

    # ------------------------------------------------------------------
    # Per-Concept logic
    # ------------------------------------------------------------------

    def _vlog(self, message, level=2):
        """Write a verbose-only line, gated on --verbosity.

        level=2 is the standard "diagnostic" tier. level=3 reserved for
        chatty per-row data we don't want on by default at -v 2.
        """
        if self.verbosity >= level:
            self.stdout.write(message)

    def _match_games(self, source_concept):
        """Ask IGDB about every Game of the Concept. No lock is held and nothing is decided yet.

        Strictly per Game: the Concept's existing IGDBMatch is NOT an input, it was the old
        PSN-concept-as-a-unit model.
        """
        # Mark the source Concept as touched by the migration, regardless of
        # outcome. Used by the admin's "Attempted but not anchored" filter to
        # distinguish concepts the migration actually tried (and deferred for
        # NO_MATCH / SPLIT / COLLISION / fingerprint-mismatch reasons) from
        # ones it hasn't reached yet.
        if not self.dry_run:
            Concept.objects.filter(pk=source_concept.pk).update(
                anchor_migration_last_attempt_at=timezone.now()
            )
        proposals = []
        for game in source_concept.games.order_by('pk'):
            match_result = self._safe_match_game(game)
            if match_result:
                cross = identity_cross_check(
                    game,
                    match_result['igdb_data'],
                    confidence=match_result['confidence'],
                    trophy_group_title=match_result['trophy_group_title'],
                )
                igdb_name = match_result.get('igdb_data', {}).get('name', '')
                trophy_group_title = match_result.get('trophy_group_title') or ''
                self._vlog(
                    f'    pk={game.pk} "{game.title_name}" '
                    f'(trophy_group="{trophy_group_title}") -> '
                    f'IGDB {match_result["raw_igdb_id"]} "{igdb_name}" '
                    f'(canonical={match_result["canonical_igdb_id"]}, '
                    f'conf={match_result["confidence"]:.2f})'
                )
                if cross['flag_reasons']:
                    self._vlog(
                        f'      cross-check flags: {", ".join(cross["flag_reasons"])}'
                    )
            else:
                cross = None
                # For NO_MATCH, surface the trophy-group title that match_game
                # would have used so we can see whether the search input is
                # the real-game name (matcher problem) or some stylized
                # PSN-only title that doesn't exist on IGDB (data problem).
                trophy_group_title = IGDBService._extract_trophy_group_title(game)
                self._vlog(
                    f'    pk={game.pk} "{game.title_name}" '
                    f'(trophy_group="{trophy_group_title}") -> NO_MATCH'
                )
            proposals.append({'game': game, 'match': match_result, 'cross_check': cross})
        return proposals

    def _plan_concept(self, plan, preparer, source_concept, by_game):
        """Decide where each of this Concept's Games goes, and write it on `plan`.

        "Its Games" are those on it now, as the plan so far leaves it: its own, less any that left since they were
        matched, plus any an earlier Concept of the batch sent here. A Game that joined meanwhile and nobody asked
        IGDB about stays, and the Concept with it. `by_game`: game pk -> its proposal, for the whole batch.
        """
        counts, lines = plan.details['counts'], plan.details['lines']
        counts['concepts_processed'] += 1
        here = {game.pk: game for game in plan.games_of(source_concept)}
        if not here:
            lines.append(f'  {source_concept.concept_id!r}: empty, marking done')
            plan.details['empty'].append(source_concept)
            return
        proposals = [{**by_game[pk], 'game': game} for pk, game in here.items() if pk in by_game]
        ctx = f'{source_concept.concept_id!r} ({len(proposals)} game(s))'

        # Group proposals by canonical_igdb_id (None == NO_MATCH).
        matched_groups = defaultdict(list)
        for p in proposals:
            if p['match']:
                matched_groups[p['match']['canonical_igdb_id']].append(p)

        # Case 1: source's Games split across multiple canonical ids → review.
        if len(matched_groups) > 1:
            lines.append(
                f'  {ctx}: SPLIT across {len(matched_groups)} canonical ids '
                f'— escalating to review'
            )
            extra = ['region_split_suspected_japan'] if self._looks_like_japan_split(matched_groups) else []
            for p in proposals:
                if p['match']:
                    self._plan_review(plan, p, target=None, extra_flags=extra)
            counts['concepts_deferred_split'] += 1
            return

        # Case 2: no Game matched IGDB at all → leave source as-is.
        if not matched_groups:
            lines.append(f'  {ctx}: NO_MATCH for all games, deferred')
            counts['concepts_deferred_no_match'] += 1
            return

        # Case 3: single canonical family. Subdivide by raw_igdb_id (specific
        # IGDB version) so each version gets its own Concept with version-
        # specific metadata. A single source Concept can rarely contain Games
        # from multiple versions (e.g., PSN merged PS3 original + Remastered
        # into one concept_id).
        canonical_id, group = next(iter(matched_groups.items()))
        by_raw = defaultdict(list)
        for p in group:
            by_raw[p['match']['raw_igdb_id']].append(p)

        summary_at = len(lines)     # the summary goes above the per-Game lines
        moved = Counter()           # destination -> Games
        reviews = Counter()
        collision = False
        destination = ''
        for raw_igdb_id, subgroup in by_raw.items():
            raw_data = subgroup[0]['match']['igdb_data']
            try:
                target = self._target_for(plan, preparer, raw_igdb_id, canonical_id, raw_data, source_concept)
            except TargetCollision as exc:
                collision = True
                lines.append(self.style.WARNING(
                    f'  {ctx}: COLLISION on concept_id slot for raw IGDB '
                    f'{raw_igdb_id} — escalating to review'
                ))
                for p in subgroup:
                    self._plan_review(plan, p, target=exc.concept, extra_flags=['concept_id_collision'])
                continue

            # None: a dry run that would have created it.
            name = (target.unified_title if target else '') or raw_data.get('name', '')
            destination = f'{target.concept_id if target else str(raw_igdb_id)!r}' + (f' "{name}"' if name else '')

            # Reference Game = a Game in target that isn't part of this
            # source's subgroup. Used for trophy-fingerprint vetting.
            own = {p['game'].pk for p in subgroup}
            reference = next((g for g in plan.games_of(target) if g.pk not in own), None) if target else None
            for p in subgroup:
                game = p['game']
                fingerprint_flags = compare_trophy_metrics(game, reference)['flag_reasons'] if reference else []
                if p['cross_check']['flag_reasons'] or fingerprint_flags:
                    is_new = self._plan_review(plan, p, target=target, extra_flags=fingerprint_flags)
                    reviews['new' if is_new else 'preserved'] += 1
                    continue
                # Whatever its concept_lock: the migration is a deliberate
                # staff-initiated move, not automated sync.
                if target is not None:
                    (plan.redirect if game.pk in plan.moves else plan.move)(game, target)
                moved[destination] += 1
                plan.details['moved'].add(game.pk)
                reference = reference or game

        if collision:
            counts['concepts_deferred_collision'] += 1
        elif moved:
            counts['concepts_anchored'] += 1

        parts = []
        if moved:
            breakdown = ', '.join(f'{where} ({n})' for where, n in sorted(moved.items()))
            parts.append(f'{sum(moved.values())} moved' + (f' [{breakdown}]' if len(moved) > 1 else ''))
        if reviews['new']:
            parts.append(f'{reviews["new"]} new review(s)')
        if reviews['preserved']:
            parts.append(f'{reviews["preserved"]} preserved review(s)')
        summary = ', '.join(parts)
        if moved:
            prefix = '[DRY] Would anchor' if self.dry_run else 'Anchored'
            lines.insert(summary_at, f'  {prefix} {ctx} → {destination}: {summary}')
        elif reviews:
            lines.insert(summary_at, f'  {ctx}: no clean anchor; {summary} (target {destination} not anchored)')

    def _target_for(self, plan, preparer, raw_igdb_id, canonical_id, raw_data, source_concept):
        """The Concept for this IGDB version, created and refreshed unless this is a dry run (None when a dry run
        would have created it). Raises `TargetCollision`: a Concept of another family has the slot.

        The whole batch uses the Concept the version was last given. Looking it up again would read the catalogue as
        it was before this plan, and could find a Concept the plan has already emptied. Only that Concept's own turn
        may look again, when it doesn't have the version's natural id: its Games, arrivals included, then move on.
        """
        settled = plan.details['settled']
        if raw_igdb_id in settled:
            target = settled[raw_igdb_id]
            if target is None or target.pk != source_concept.pk or target.concept_id == str(raw_igdb_id):
                return target
        if self.dry_run:
            target, _ = find_target(raw_igdb_id, canonical_id, exclude_pk=source_concept.pk)
            created = target is None
        else:
            target = preparer.target(raw_igdb_id, canonical_id, raw_data, exclude_pk=source_concept.pk)
            plan.expect_match(target, raw_igdb_id)
            created = target.pk in preparer.created
        # By version where there is nothing yet. Several Concepts of a batch may share a target, which counts once.
        plan.details['targets'][target.pk if target else f'version {raw_igdb_id}'] = created
        settled[raw_igdb_id] = target
        return target

    # ------------------------------------------------------------------
    # Review queue
    # ------------------------------------------------------------------

    def _plan_review(self, plan, proposal, target, extra_flags):
        """Put a Game in the review queue when the plan is applied. Returns False if staff already resolved one.

        Staff decisions stand: a resolved review (approved/rejected/deferred) is never set back to pending.
        """
        game = proposal['game']
        flags = list(proposal['cross_check']['flag_reasons'])
        flags += [flag for flag in extra_flags if flag not in flags]
        if ConceptJoinReview.objects.filter(game=game).exclude(status='pending').exists():
            plan.details['lines'].append(f'    pk={game.pk}: review preserved (already resolved)')
            return False
        plan.details['counts']['games_flagged_for_review'] += 1
        plan.details['lines'].append(f'    pk={game.pk}: review created ({", ".join(flags) or "no flags"})')
        plan.details['reviews'].append({'proposal': proposal, 'target': target, 'flags': flags})
        plan.refer_to(game, target)
        return True

    def _write_review(self, proposal, target, flags):
        game, match = proposal['game'], proposal['match']
        if ConceptJoinReview.objects.filter(game=game).exclude(status='pending').exists():
            return
        # flag_reasons has a column of its own.
        identity = {k: v for k, v in proposal['cross_check'].items() if k != 'flag_reasons'}
        identity.update({key: match[key] for key in ('match_method', 'raw_igdb_id', 'trophy_group_title')})
        identity['match_confidence'] = match['confidence']
        ConceptJoinReview.objects.update_or_create(
            game=game,
            defaults={
                'proposed_canonical_igdb_id': match['canonical_igdb_id'] or 0,
                'proposed_raw_igdb_id': match['raw_igdb_id'],
                'proposed_concept': target,     # None for a split: approving finds or creates the right one
                # Validated against the model's list so a typo here can't write garbage.
                'flag_reasons': [flag for flag in flags if flag in ConceptJoinReview.FLAG_REASON_CHOICES],
                'trophy_fingerprint': trophy_fingerprint(game),
                'identity_check_data': identity,
                'status': 'pending',
            },
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _safe_match_game(self, game):
        try:
            return IGDBService.match_game(game)
        except Exception:
            self.stderr.write(self.style.WARNING(
                f'  match_game failed for game pk={game.pk} '
                f'"{game.title_name}"; treating as NO_MATCH'
            ))
            return None

    def _looks_like_japan_split(self, matched_groups):
        """Heuristic: if any group is exclusively JP/AS-region games, hint at the
        Japan/Asia trophy-list quirk in the flag reasons."""
        for group in matched_groups.values():
            regions = set()
            for p in group:
                for r in (p['game'].region or []):
                    regions.add(r)
            if regions and regions.issubset({'JP', 'AS', 'KR', 'CN'}):
                return True
        return False

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def _print_summary(self):
        elapsed = time.time() - self.start_time
        self.stdout.write('')
        self.stdout.write(self.style.SUCCESS('=== Migration summary ==='))
        self.stdout.write(f'  Elapsed:                       {elapsed:.1f}s')
        self.stdout.write(f'  Batches processed:             {self.totals["batches_processed"]}')
        self.stdout.write(f'  Concepts processed:            {self.totals["concepts_processed"]}')
        self.stdout.write(f'  Concepts anchored (target):    {self.totals["concepts_anchored"]}')
        self.stdout.write(f'  Concepts deferred (no match):  {self.totals["concepts_deferred_no_match"]}')
        self.stdout.write(f'  Concepts deferred (split):     {self.totals["concepts_deferred_split"]}')
        self.stdout.write(f'  Concepts deferred (collision): {self.totals["concepts_deferred_collision"]}')
        self.stdout.write(f'  Targets created:               {self.totals["targets_created"]}')
        self.stdout.write(f'  Targets reused:                {self.totals["targets_reused"]}')
        self.stdout.write(f'  Games moved:                   {self.totals["games_moved"]}')
        self.stdout.write(f'  Games flagged for review:      {self.totals["games_flagged_for_review"]}')
        if self.dry_run:
            self.stdout.write(self.style.WARNING(
                '\n[DRY RUN] No writes were made. Re-run without --dry-run to apply.'
            ))
        else:
            self.stdout.write(self.style.SUCCESS('\nDone.'))
