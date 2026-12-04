"""Badge XP + progress: the sealed, swappable standing core for the new grouping-badge subsystem.

DECIDED model (design doc §5): flat XP per gating stage cleared + a flat badge-completion bonus, NO holo XP.
XP accrues PER GROUP BADGE (Legacy HD and Ultra HD are different games) and sums into a per-series total.
Progress (for the "chasers" leaderboard) is the furthest-along fraction over the series' main editions.

A CURATED badge (owner, 2026-12) pays the completion bonus and NOTHING per stage: its stages are the series' own,
and the main editions already pay for them. Its bonus counts in the series total and the grand total. It is not a
platform edition, so it has no edition board row and no edition slice of the points.

`compute_series_standings` is PURE (no ORM) -- fed the engine's per-series GroupBadgeResults, it returns
{series_slug: SeriesStanding}. `recompute_standing` is the one write seam: it recomputes a profile's standing
from scratch off the current DesiredState and upserts SeriesBadgeStanding (per series) + ProfileBadgeStanding
(the grand total) + ProfileEditionStanding (the same totals sliced per platform edition, which is what backs
the edition filter on Badge Points). Everything is isolated from the legacy ProfileGamification.total_badge_xp.

NOTHING HERE AGGREGATES A PROFILE'S TROPHIES. It used to: `badge_trophy_tallies` counted every earned trophy
across every badge-stage game to feed a "Badge Trophies" board. That was affordable while this seam ran only
from `evaluate_badges`, and became a full-library scan on every sync the moment the engine was wired into
`sync_complete` -- precisely the inline-aggregate pattern `recalc_earn_rates` was created to undo after the
May 2026 incident. The board now reads Profile's own trophy counters, which are already maintained. Keep it
that way: everything this seam writes is derived from the DesiredState it was handed plus bounded per-profile
reads, and none of it scans a hunter's library.
"""
from dataclasses import dataclass
from collections import defaultdict

from django.db import transaction

# Calibratable constants -- keep all XP magnitudes here so the model is a one-file swap.
# Calibrated to the "1,000,000 Club": over a projected mature catalog of ~400 group badges (~5 gating stages
# each -> ~3,100 XP/badge), a completionist lands ~1.24M, so 1M is reachable but hard (~80% of the catalog),
# with headroom above for two-version + holo elites. See test_million_club_calibration. Revisit if the catalog
# trajectory changes materially.
XP_PER_STAGE = 500                # per gating stage cleared (base-satisfied), a drip as you work a group
XP_BADGE_COMPLETION_BONUS = 600   # flat, once, when the base badge is earned


def stage_points(curated: bool) -> int:
    """What clearing one stage of a badge pays. Its completion bonus is the same for both kinds."""
    return 0 if curated else XP_PER_STAGE


@dataclass(frozen=True)
class SeriesStanding:
    xp: int
    progress_bp: int          # furthest-along fraction over the series' group badges, basis points (0-10000)
    stages_cleared: int       # the best group's cleared gating stages (for "N of M" display)
    stages_total: int
    advanced_at: object = None  # date the profile reached this standing -- the board's tiebreak (see below)


def _group_badge_xp(result) -> int:
    """XP for ONE group badge from its GroupBadgeResult. Holo contributes nothing.

    `xp_stage_count`, NOT `base_satisfied_count`. The two are the same number until a stage stops gating --
    its qualifying games went unobtainable, or delisted in an exclude-delisted group -- at which point the
    stage leaves the progress fraction but keeps paying whoever cleared it. Points are for work done; a
    storefront closing years later is not the hunter's doing, and taking the drip back would mean a total
    that silently falls without them touching anything.

    The corollary: a badge with NO gating stages left is unearnable and gets revoked (the engine returns
    base_earned=False), yet still pays its stage XP. Only the COMPLETION BONUS is withheld, because that
    one is for finishing the badge and the badge can no longer be finished.
    """
    xp = result.xp_stage_count * stage_points(result.curated)
    if result.base_earned:
        xp += XP_BADGE_COMPLETION_BONUS
    return xp


def _fraction(result) -> float:
    return result.base_satisfied_count / result.gating_count if result.gating_count else 0.0


def edition_display_state(held: bool, cleared: int, gating: int) -> tuple:
    """Map a viewer's hold + THIS edition's (cleared, gating) gating-stage counts to a per-edition display
    state + percent. The ONE source both the Collection wall (reading the materialized
    SeriesBadgeStanding.group_progress) and the badge-detail live view (badge_detail_service._group_view) share,
    so the wall and the modal can't derive different states from the same numbers. Returns (state, progress_pct)
    with state in {'earned', 'in_progress', 'unearned'}; holo is a separate flag the caller layers on."""
    if held:
        return 'earned', 100
    if cleared > 0:
        return 'in_progress', (round(100 * cleared / gating) if gating else 0)
    return 'unearned', 0


def compute_series_standings(results_by_series: dict) -> dict:
    """Pure. results_by_series: {series_slug: [GroupBadgeResult, ...]}. Returns {series_slug: SeriesStanding}.
    Series XP sums the group badges' XP; progress is the single best main edition's cleared/gating fraction. Not a
    curated badge's: one covers part of the series, so finishing a small one would read as the series at 100%. It
    speaks for the series only when nothing else is live."""
    out = {}
    for slug, results in results_by_series.items():
        xp = sum(_group_badge_xp(r) for r in results)
        best = max([r for r in results if not r.curated] or results, key=_fraction, default=None)
        advanced_at = None
        if best is not None and best.gating_count:
            cleared, total = best.base_satisfied_count, best.gating_count
            progress_bp = round(10000 * cleared / total)
            advanced_at = _advanced_at(best)
        else:
            cleared = total = progress_bp = 0
        if advanced_at is None:
            # The main editions have no date to give (usually because none is started, and the points are curated
            # badges' bonuses): the last curated badge earned dates the row.
            advanced_at = max((r.earned_date for r in results if r.curated and r.base_earned and r.earned_date),
                              default=None)
        out[slug] = SeriesStanding(xp, progress_bp, cleared, total, advanced_at)
    return out


def _advanced_at(result) -> object:
    """The moment a profile reached its CURRENT standing -- the leaderboard's tiebreak.

    A 3-stage badge puts everyone at 1/3 or 2/3 on the same rung, so without this the board sorts ties by
    profile id, which is arbitrary and reads as unranked. Date breaks them the same way the earners board
    already does: whoever got there first is higher.

    Earned vs chasing are DIFFERENT dates, deliberately:

    - Earned -> the group's own `earned_date`, i.e. the moment the badge was completed.
    - Chasing -> the latest gating stage the profile has cleared.

    Using the latest cleared stage for BOTH would be wrong under the `min_count` (megamix) policy, where
    `earned_date` is the date the need-th stage fell: a hunter who kept clearing optional extra stages
    afterwards would have their completion date pushed later and lose rank for doing MORE. Under 'all' the
    two coincide, which is why this only shows up on megamix series.

    No new engine work -- StageResult already carries `base_date`, and it was already being collected for
    the earn ordering.
    """
    if result.base_earned:
        return result.earned_date
    # Every cleared IN-SCOPE stage, not just the gating ones. This is the tiebreak on a points ordering
    # (SERIES_BOARD_KEYS is xp DESC, advanced_at ASC), and points have counted non-gating stages since
    # 2026-09 -- so a gating-only date is measuring something the board does not rank on. It produced two
    # wrong answers: a hunter tied on XP could rank ahead on a date from years before they reached that
    # total, and a hunter whose points are ENTIRELY non-gating got no date at all and lost every tiebreak
    # permanently under NULLS LAST. Reads `base_satisfied` alone, exactly as `xp_stage_count` does.
    dates = [s.base_date for s in result.stages
             if s.base_satisfied and s.base_date is not None]
    return max(dates) if dates else None


def compute_badge_xp(results_by_series: dict) -> tuple:
    """Pure convenience: (total_xp, {series_slug: xp}) derived from the standings."""
    per_series = {slug: s.xp for slug, s in compute_series_standings(results_by_series).items()}
    return sum(per_series.values()), per_series


def monthly_xp(results, tz=None) -> dict:
    """Pure. XP bucketed by the LOCAL month it was earned in: {(year, month): xp}.

    There is no badge-XP ledger and there does not need to be one -- the engine already carries the dates.
    Each cleared stage knows WHEN (`StageResult.base_date`, the earliest date any of its games met the base
    bar) and each earned badge knows when its bar fell
    (`GroupBadgeResult.earned_date`). So the same two components `_group_badge_xp` SUMS are simply bucketed
    here instead. That coupling is deliberate and load-bearing: any change to how XP is scored has to move
    both, and `test_badge_monthly_xp` pins that these buckets reconcile against the standing total.

    `results` is any iterable of GroupBadgeResult (the engine's DesiredState values).

    Attribution is by COMPLETION date, not by when the badge was created. A hunter who platted Bloodborne
    in 2016 has that stage credited to 2016, even if the Soulsborne series was authored in 2025. That is
    the same rule the badge's own `earned_at` follows, so the earned count and the XP on a recap slide
    always agree with each other. The legacy StageCompletionEvent clamped retroactive credit to
    `badge.created_at` instead; the subsystem does not, and matching it would put XP in a month the
    hunter's earned badges do not appear in.

    Stages and badges with no date contribute nothing -- they cannot be placed in a month. Those are
    exactly the rows that make the reconciliation a `<=` rather than an `==`.
    """
    buckets = defaultdict(int)

    def _key(value):
        if value is None:
            return None
        localized = value.astimezone(tz) if (tz is not None and hasattr(value, 'astimezone')) else value
        return localized.year, localized.month

    for res in results:
        # NO `gating_count == 0` skip. An unearnable edition still pays for the stages that were cleared
        # (see _group_badge_xp), and skipping it here would put the buckets below the standing total --
        # breaking the reconciliation this module's docstring promises.
        for stage in res.stages:
            # `base_satisfied` alone, not `gates and base_satisfied`: a stage that stopped gating still
            # pays. Out-of-scope stages already report base_satisfied=False, so this needs no scope test.
            if stage.base_satisfied and not res.curated:      # a curated badge's stages pay nothing
                key = _key(stage.base_date)
                if key:
                    buckets[key] += XP_PER_STAGE
        if res.base_earned:
            key = _key(res.earned_date)
            if key:
                buckets[key] += XP_BADGE_COMPLETION_BONUS

    return dict(buckets)


def _results_by_series(desired: dict, group_badges) -> dict:
    """Group the engine's desired {group_badge_id: GroupBadgeResult} by series_slug using the GroupBadge rows."""
    by_series = defaultdict(list)
    for gb in group_badges:
        result = desired.get(gb.id)
        if result is not None:
            by_series[gb.series.series_slug].append(result)
    return by_series


#: Namespace for `recompute_standing`'s per-profile advisory lock. Arbitrary but STABLE -- changing it
#: would let an old and a new deploy recompute the same profile concurrently during a rolling restart.
_RECOMPUTE_LOCK_NS = 4267


def _upsert(model, lookup: dict, defaults: dict) -> None:
    """Cheap upsert (UPDATE, else INSERT) -- avoids update_or_create's savepoint + SELECT FOR UPDATE, which is
    heavy in the per-profile recompute.

    Safe ONLY because `recompute_standing` holds a per-profile lock, which is what actually makes "a
    profile's recompute is never concurrent with itself" true. It was asserted as a fact before the lock
    existed and it was not one: the nightly `evaluate_badges --all` and a hunter's own `sync_complete` are
    separate processes with no interlock, so a hunter syncing while the batch reached them ran two
    recomputes at once. Both would find no row to UPDATE and both would INSERT -- an IntegrityError on the
    unique constraint, aborting the whole recompute.
    """
    if not model.objects.filter(**lookup).update(**defaults):
        model.objects.create(**lookup, **defaults)


@transaction.atomic
def recompute_standing(profile_id, desired: dict, group_badges) -> None:
    """Write seam: recompute the EVALUATED series' standings from the current DesiredState and upsert them.
    Only touches series present in `group_badges` (a scoped --series run leaves other series intact); a series
    with no points and no badge started is removed. The grand total is re-summed from ALL the profile's series rows, so scoped
    runs keep it correct. Recompute-from-scratch, so it can't drift.

    INVARIANT (load-bearing -- scope by SERIES, never by individual edition): `group_badges` MUST contain EVERY
    live edition of any series it touches. Each series' standing is a full REPLACE computed only from the passed
    badges -- xp is SUMMED over them, progress_bp is the MAX over the main ones, and group_progress is keyed per badge -- so a
    partial-series call (e.g. a future incremental sync scoped to one changed edition) would undercount xp and
    drop the sibling editions' group_progress. All current callers (evaluate_badges --all / --series / a
    username) resolve full series, which honors this.

    The invariant got LOAD-BEARING in a second place when `SeriesEditionStanding` arrived: its rows for
    every touched series are deleted and re-inserted from `group_badges` alone, so a partial-series call
    would not merely undercount -- it would DELETE the omitted edition's board row. `test_badge_sync_wiring`
    pins the scoping decision at `evaluate_for_sync`, where it is made.

    ATOMIC, and serialized per profile by the lock below. This seam writes across FIVE tables and deletes
    from four of them, and its own comments already reason about pairs of rows that must agree -- "one of
    them holding a hunter the other has dropped is the kind of disagreement nobody would think to check".
    Without a transaction, any failure partway (a timeout is the likely one) left exactly that
    disagreement durably on disk. It stays SEPARATE from `apply_changes`'s transaction rather than being
    folded into it, because the announcement between them is deliberately sent while the badges are
    already committed -- see the comment in `evaluate_and_apply`."""
    from django.db import connection
    from django.db.models import Sum
    from trophies.models import (ProfileBadgeStanding, ProfileEditionStanding, SeriesBadgeStanding,
                                 SeriesEditionStanding)

    # Serializes this profile's recomputes against each other, which is the precondition `_upsert` relies
    # on. Two writers reach the same profile in normal operation: the nightly `evaluate_badges --all` and
    # that hunter's own `sync_complete`.
    #
    # An ADVISORY lock, not `select_for_update` on the Profile row, and that choice is load-bearing. The
    # row lock was tried and it collides with the sync path: `Profile.add_to_sync_target` locks the same
    # row with `nowait=True` behind a 5-attempt / 0.2s tenacity retry, so a recompute holding it for more
    # than ~0.8s turns into a `RetryError` inside the sync job -- and `nightly.py`'s own docstring says
    # that overlap is expected. `increment_sync_progress`'s per-tick `save()` would block on it too.
    # An advisory lock takes no row, so every Profile writer is unaffected; it is scoped to the badge
    # recompute and nothing else contends for it.
    #
    # `_xact_` releases at COMMIT or ROLLBACK, so it cannot leak on the error path. Keyed on a constant
    # namespace + the profile id, so two different profiles never wait on each other.
    with connection.cursor() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(%s, %s)', [_RECOMPUTE_LOCK_NS, profile_id])

    results = _results_by_series(desired, group_badges)
    standings = compute_series_standings(results)
    # Kept on points OR progress. They part only on a curated badge, whose stages pay nothing: a hunter one stage into
    # one, in a series whose live main editions do not cover that stage, has progress to show and no points. The
    # boards leave such a row out (`badge_leaderboards._series_board_qs`).
    kept = {slug: s for slug, s in standings.items()
            if s.xp > 0 or any(r.base_satisfied_count for r in results[slug])}
    dropped = [slug for slug in standings if slug not in kept]

    # Per-BADGE read-model {slug: {GroupBadge.key: [cleared, gating]}} for every EARNABLE badge, curated included.
    # The engine already computed these per-group results; materializing them lets the Collection wall read each
    # edition's OWN progress without re-evaluating. Same recompute-from-scratch seam as the rest of the standing.
    #
    # Gated on `gating_count > 0`, NOT on `base_satisfied_count > 0`. Storing only STARTED editions left the
    # wall with no denominator for one you had not touched, so "0 / 5 stages" -- the most motivating number on
    # the card -- had nothing to render and went blank. Deriving that total from the series' Stage count instead
    # was tried and is wrong: gating is PER EDITION (a stage only gates if some game in it runs on that
    # platform group), so a series with 8 stages, 3 of them PS5-only, would tell a Legacy HD hunter "0 / 8" and
    # then drop to "1 / 5" the moment they cleared one -- a denominator that shrinks as you progress.
    #
    # `gating_count == 0` means the badge is not offered in that group at all (every stage's games delisted or
    # unobtainable there), so it is deliberately still skipped: an unearnable edition must advertise no chase.
    group_prog = defaultdict(dict)
    # Per-edition XP for each series, same pass, main editions only (it is summed per PLATFORM edition, which a
    # curated badge is not; its bonus is in the series' own `xp`). Only positive entries are stored: a zero contributes
    # nothing to the sum it exists for, and keeping them would grow the blob with every seeded edition.
    group_xp = defaultdict(dict)
    # The per-edition BOARD rows, from the same pass. Only STARTED editions get one
    # (`base_satisfied_count > 0`), which is the board's own membership rule -- `group_prog` above
    # deliberately keeps untouched editions because the Collection needs their denominator, and a board
    # does not. Storing them would roughly double a table the nightly chain writes for every profile.
    #
    # `advanced_at` here is the EDITION's own date. `_advanced_at` has always taken a per-edition
    # `GroupBadgeResult`; `compute_series_standings` computes it for the furthest-along edition and drops
    # the rest, which is what made the per-edition board tiebreak on a date from a different edition.
    # Read ONCE for the whole recompute: this seam writes one row per kept series, one per started
    # edition, and the grand total, and both mirrored values are the same for every one of them. Hoisted
    # above the build loop so the edition rows are complete when constructed rather than stamped in a
    # second pass.
    country, is_linked = _mirrored_profile_fields(profile_id)

    # FLAT, not keyed by series: they are written in ONE delete + ONE insert for the whole recompute (see
    # below), so there is nothing to look up per series. Assumes `group_badges` is DISTINCT -- true for
    # every caller (a main edition is unique per (series, platform_group), a curated badge gets no row here, and they
    # all pass a plain FK-filtered queryset), and the one statement in this seam that would raise rather than shrug if a
    # join ever made it otherwise.
    edition_rows = []
    for gb in group_badges:
        r = desired.get(gb.id)
        if r is not None and r.gating_count > 0:
            group_prog[gb.series.series_slug][gb.key] = [r.base_satisfied_count, r.gating_count]
        if r is not None and not gb.is_curated:
            xp = _group_badge_xp(r)
            if xp:
                group_xp[gb.series.series_slug][gb.key] = xp
            # STARTED **or** PAID. `base_satisfied_count` counts gating stages cleared; `xp_stage_count`
            # counts every in-scope stage cleared. Those coincided until 2026-09 -- the comment that used
            # to sit here said so, and used it to justify gating on membership alone -- and rule 2 broke
            # it: a stage that stopped gating still pays, so a hunter can hold points in an edition with
            # no gating stage cleared (guaranteed, in fact, for every edition that goes fully unearnable).
            #
            # Gating on membership alone then put that hunter on the Badge Points edition board (which
            # reads ProfileEditionStanding, summed from the xp>0-gated `group_xp` blob) while
            # `series_edition_rank` said they were not chasing it at all. Two boards, one click apart,
            # opposite answers about the same person. Both conditions, so the two agree by inclusion --
            # and `sum(SeriesEditionStanding.xp)` matches `SeriesBadgeStanding.xp` again, less curated bonuses.
            #
            # Still not gated on `xp` itself: a stage worth 0 points must not erase a visibly chasing
            # hunter, which is the failure this board was rebuilt to fix.
            if r.base_satisfied_count > 0 or r.xp_stage_count > 0:
                edition_rows.append(SeriesEditionStanding(
                    profile_id=profile_id, series_slug=gb.series.series_slug,
                    platform_group_key=gb.key,
                    xp=xp, stages_cleared=r.base_satisfied_count, gating_count=r.gating_count,
                    advanced_at=_advanced_at(r), country_code=country, is_linked=is_linked,
                ))

    for slug, s in kept.items():
        _upsert(SeriesBadgeStanding, {'profile_id': profile_id, 'series_slug': slug},
                {'xp': s.xp, 'progress_bp': s.progress_bp,
                 'stages_cleared': s.stages_cleared, 'stages_total': s.stages_total,
                 'group_progress': dict(group_prog.get(slug, {})),
                 'group_xp': dict(group_xp.get(slug, {})),
                 'advanced_at': s.advanced_at,
                 'country_code': country, 'is_linked': is_linked})
    if dropped:
        SeriesBadgeStanding.objects.filter(profile_id=profile_id, series_slug__in=dropped).delete()

    # THE PER-EDITION BOARD ROWS: one DELETE + one INSERT for the whole recompute, replacing every touched
    # series' rows wholesale.
    #
    # Not an upsert-and-prune per series, which is what this was first written as: that is
    # `series x (editions + 1)` round trips on a seam that runs on EVERY sync, so a hunter engaged with 40
    # series paid ~120 queries where two will do. The parent loop above still upserts per series because
    # its rows are wide and mostly unchanged; these are five narrow columns, so rewriting them all is
    # cheaper than finding out which ones moved.
    #
    # SAFE because this function is `@transaction.atomic` and holds the per-profile advisory lock: no
    # reader can observe the gap between the delete and the insert, and no second recompute can interleave
    # with it. Both are preconditions -- without the lock this would be a torn board rather than an
    # IntegrityError, which is the quieter failure.
    #
    # SCOPED to the series this call evaluated (`kept` + `dropped` is exactly `standings`), never the
    # whole profile, for the same reason everything else here is: a `--series` run must leave the other
    # series alone. The delete IS the prune -- an edition that stopped being started simply is not in
    # `edition_rows`, and a series that zeroed out contributes none. That is also what keeps this store in
    # step with its parent: a zeroed series' rows go in the same statement that drops the series' own row,
    # rather than in a branch somebody has to remember to write.
    touched = list(standings)
    if touched:
        SeriesEditionStanding.objects.filter(profile_id=profile_id, series_slug__in=touched).delete()
    if edition_rows:
        SeriesEditionStanding.objects.bulk_create(edition_rows)

    total = _live_standings(profile_id).aggregate(t=Sum('xp'))['t'] or 0
    if total > 0:
        badges_total, badges_by_edition = badges_held_counts(profile_id)
        _upsert(ProfileBadgeStanding, {'profile_id': profile_id},
                {'total_xp': total, 'country_code': country, 'badges_held': badges_total,
                 'is_linked': is_linked})
        _write_edition_standings(profile_id, country, is_linked, badges_by_edition)
    else:
        # No badge XP at all means no standing anywhere, editions included -- the boards read
        # ProfileBadgeStanding for the all-editions view and these rows for a slice, and one of them
        # holding a hunter the other has dropped is the kind of disagreement nobody would think to check.
        #
        # BOTH of these are profile-wide STORES, which is what earns them a profile-wide delete.
        # `SeriesEditionStanding` is not, and briefly had one here: it is per SERIES, so the scoped delete
        # above already covers every series this call evaluated, and reaching past them broke the rule
        # stated 20 lines up. The path was real rather than theoretical -- `total` comes from
        # `_live_standings`, which deliberately EXCLUDES a series whose editions have all been un-lived so
        # a curator can re-author it. Un-live a hunter's only series and `total` is 0 while their rows are
        # deliberately preserved, so the nightly would delete the edition rows of a series it had not even
        # looked at. Re-live the badge and the series board ranks them while its own edition board says
        # they are not chasing it.
        ProfileBadgeStanding.objects.filter(profile_id=profile_id).delete()
        ProfileEditionStanding.objects.filter(profile_id=profile_id).delete()


def _live_standings(profile_id):
    """The profile's SeriesBadgeStanding rows for series that still have a LIVE edition.

    Both profile-wide sums go through here, and that liveness gate is the point. `recompute_standing`
    only ever DELETES standings for the series it was handed, and every caller hands it live badges --
    so when a whole series goes dormant, or its `BadgeSeries` is deleted (`series_slug` is a bare
    SlugField, not an FK, so nothing cascades), its row survives forever. Summing it left XP from badges
    nobody can see in every holder's Badge Points total, permanently, with no self-heal: the nightly
    `evaluate_badges --all` is also live-scoped, so it never revisits the orphan either.

    The dormant rows are left in place rather than deleted. Deleting them here would be wrong -- this
    function is called on a scoped recompute that has no business ruling on series it did not evaluate --
    and a dormant series is often dormant temporarily. Made inert instead: the row keeps its history and
    contributes nothing while its badges are unreleased, then counts again the moment one goes live.

    One extra subquery, bounded by catalogue size.
    """
    from trophies.models import BadgeSeries, SeriesBadgeStanding

    live_slugs = BadgeSeries.objects.live().values_list('series_slug', flat=True)
    return SeriesBadgeStanding.objects.filter(profile_id=profile_id, series_slug__in=live_slugs)


def _write_edition_standings(profile_id, country, is_linked, badges_by_edition):
    """Upsert the profile's per-edition standings, and drop the editions they no longer stand in.

    Per-edition XP is re-summed from EVERY one of the profile's SeriesBadgeStanding rows rather than from
    the results of the call that got us here. That is the same rule the grand total follows and it is what
    makes a scoped `--series` recompute safe: the call only knows about the series it evaluated, but this
    row is profile-wide.

    The edition set comes from what the profile actually HAS -- xp keys union badge keys -- rather than
    from the live PlatformGroup table. That dropped a query per recompute and, more importantly, removed
    the last reason this seam needed to know which editions exist: a hunter's row set is a fact about the
    hunter. An edition they hold nothing in has no row, and a deactivated edition's rows fall out on the
    next recompute because neither source names it any more.
    """
    from trophies.models import ProfileEditionStanding, SeriesBadgeStanding

    xp_by_edition = defaultdict(int)
    for blob in _live_standings(profile_id).values_list('group_xp', flat=True):
        for key, xp in (blob or {}).items():
            xp_by_edition[key] += xp

    keep = []
    for key in set(xp_by_edition) | set(badges_by_edition):
        xp = xp_by_edition.get(key, 0)
        badges = badges_by_edition.get(key, 0)
        if not xp and not badges:
            continue
        keep.append(key)
        _upsert(ProfileEditionStanding, {'profile_id': profile_id, 'platform_group_key': key},
                {'total_xp': xp, 'country_code': country, 'badges_held': badges,
                 'is_linked': is_linked})
    ProfileEditionStanding.objects.filter(profile_id=profile_id).exclude(platform_group_key__in=keep).delete()


def _mirrored_profile_fields(profile_id):
    """The Profile columns every standing row carries a copy of: `(country_code, is_linked)`.

    Both are denormalized for the same reason -- they are board PREDICATES, and a predicate on another
    table cannot go in this table's indexes. Read together in ONE query because this seam writes several
    rows per recompute and both values are the same for all of them.
    """
    from trophies.models import Profile
    row = (Profile.objects.filter(pk=profile_id)
           .values_list('country_code', 'is_linked').first()) or ('', False)
    return (row[0] or ''), bool(row[1])


def badges_held_counts(profile_id):
    """Group badges the profile HOLDS: (total, {platform_group_key: n}).

    ONE grouped query for both halves -- the group is the edition key, so the per-edition split and the
    total come out of the same aggregate. Bounded by the number of editions, not by how many badges the
    hunter holds. Curated badges count in the TOTAL and in no edition, exactly as their points do.

    HELD, not "earned in the legacy sense": this reads `UserGroupBadge`, the new subsystem's surface, which
    is what the Collection and the milestones metric already count. `ProfileGamification.total_badges_earned`
    is the retired tier count and a different number; the two must never be shown as the same figure.

    LIVE badges only, matching what XP counts. Without that filter the two figures disagreed: XP is summed
    over the badges the evaluation was scoped to (`is_live=True`), while this counted every held row -- so a
    curator smoke-testing an unreleased badge against a real profile left that hunter permanently reading
    "4,200 points, 7 badges" where only 6 of them produced any points. The whole reason this column exists
    is to make the points figure legible, which it cannot do if it is counting something else.

    Editions do NOT overlap: a main edition belongs to exactly one platform group, so these plus the curated
    badges sum to the total.
    """
    from django.db.models import Count
    from trophies.models import UserGroupBadge

    rows = (
        UserGroupBadge.objects.filter(profile_id=profile_id, group_badge__is_live=True)
        .values('group_badge__platform_group__key', 'group_badge__is_curated')
        .annotate(n=Count('id'))
        .values_list('group_badge__platform_group__key', 'group_badge__is_curated', 'n')
    )
    by_edition = {key: n for key, curated, n in rows if key and not curated}
    return sum(n for _, _, n in rows), by_edition
