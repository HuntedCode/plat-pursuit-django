"""Moderator decisions: apply the change, and record who/why/what-changed in one step.

EVERY mod action goes through here rather than through the models directly. The point is that the
change and its log entry cannot come apart: a view that writes `blurb_hidden = True` and then logs
is a view that can write and not log -- on an early return, on an exception, or because whoever adds
the third queue copies the write and misses the logging. Here the log IS the write.

Two rules the audit of the first cut made explicit, both worth stating because neither is obvious:

  THE LOG MUST SAY WHAT ACTUALLY HAPPENED. Applying the change and logging it atomically is not
  enough on its own. Without a status precondition and a row lock, two moderators acting on one
  report both succeed, and the second writes an entry claiming a change it did not make. For an
  appeal record, an entry saying "moderator B hid this" when B hid nothing is worse than no entry:
  it is affirmatively misleading evidence.

  `reason` IS ENFORCED HERE, not in a form. A form guarantees nothing about the next caller (a
  management command, a shell, the admin dashboard that does not exist yet), and a log of timestamps
  with no reasons answers "what happened" while leaving "why" -- the only question an appeal asks --
  unanswered.
"""
import logging

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from core.services import audit
from trophies.models import (BlurbReport, Game, GameFlag, ModerationAction,
                             UserConceptRating)
from trophies.services.game_flag_service import GameFlagService

logger = logging.getLogger(__name__)

#: Every `Game` field a flag approval can write, taken from the service that writes them.
#:
#: This was first DERIVED by running a regex over `approve_flag`'s source text, to stop the list
#: drifting. It drifted worse: a reformat, a quoting change, a hoisted constant or a field name with
#: a digit in it each returned FEWER fields, silently -- which is precisely the "an approval that
#: changed something logs as changed nothing" failure the derivation existed to prevent, now with six
#: extra ways to trigger it and none of them visible in a diff. The map is a class attribute on
#: `GameFlagService` now, and `test_every_flag_type_lands_in_the_log` is the real guard: it approves
#: every flag type and fails if a field the DB actually changed is missing from `changed`.
WATCHED_GAME_FIELDS = GameFlagService.WATCHED_FIELDS


class ModerationError(Exception):
    """A moderator action that cannot be applied. Carries a message fit to show the moderator."""


def _require_reason(reason):
    """Delegates to `core.services.audit`, which both logs read.

    The exception CLASS is passed through rather than caught and re-raised: `_ActionView` catches
    `ModerationError` specifically, and handing it a bare `AuditError` would let a missing reason
    escape as a 500 instead of a message the moderator can read.
    """
    return audit.require_reason(reason, error=ModerationError)


def _label(user):
    """The actor's display name, captured NOW. `actor` is SET_NULL, so this is what keeps an entry
    readable once a staff account is gone.

    `CustomUser.display_name` owns the PSN-then-email order and `core.services.audit` owns the
    freezing; this name is kept because the four call sites below read better for it.
    """
    return audit.frozen_label(user)


def _lock_report(report):
    """Re-read the report FOR UPDATE and refuse it if somebody already handled it.

    Both halves matter. The lock serialises two moderators hitting one report; the status check is
    what turns the loser into a clean "already handled" instead of a second, false log entry.

    THE RATING IS LOCKED TOO, for two reasons: hiding writes it, and the log entry names it by plain id. A catalogue
    merge that is dropping a duplicate rating locks it before checking its history, so it either sees this entry or
    makes this wait and find the rating gone.

    THE CONCEPT IS NOT, and is not joined either. A merge takes the concept first and the rating after, so locking it
    here would be how the two deadlock. And a joined row is checked again once the wait is over: a rating that has
    just moved to another concept would no longer match, and read as deleted. It is loaded afterwards instead.
    """
    try:
        fresh = (BlurbReport.objects.select_for_update(of=('self', 'rating'))
                 .select_related('rating').get(pk=report.pk))
    except ObjectDoesNotExist:
        raise ModerationError('That report no longer exists.')
    if fresh.status != 'pending':
        raise ModerationError(
            f'Already handled ({fresh.get_status_display()}). Reload the queue to see the current state.')
    return fresh


def _lock_list_report(report):
    """The same two halves as `_lock_report`: serialise two moderators, and turn the loser into a
    clean "already handled" rather than a second, false log entry."""
    from gamelists.models import GameListReport

    try:
        fresh = (GameListReport.objects.select_for_update()
                 .select_related('game_list', 'game_list__owner', 'reporter')
                 .get(pk=report.pk))
    except ObjectDoesNotExist:
        raise ModerationError('That report no longer exists.')
    if fresh.status != 'pending':
        raise ModerationError(
            f'Already handled ({fresh.get_status_display()}). Reload the queue to see the current state.')
    return fresh


def _lock_flag(flag):
    try:
        fresh = GameFlag.objects.select_for_update().select_related('game').get(pk=flag.pk)
    except ObjectDoesNotExist:
        raise ModerationError('That flag no longer exists.')
    if fresh.status != 'pending':
        raise ModerationError(
            f'Already handled ({fresh.get_status_display()}). Reload the queue to see the current state.')
    return fresh


def _subject(profile):
    """The `subject_user` / `subject_label` pair for the hunter an entry is evidence ABOUT.

    Takes a `Profile` and returns kwargs for the `CustomUser` behind it, because every hunter-shaped
    thing in this service (a rating's author, a report's reporter) is a Profile while the log points
    at accounts. A restriction or a ban is an ACCOUNT fact, and pointing the history at profiles
    would make unlinking and relinking PSN a way to shed it.

    WHO counts as the subject is a rule with exactly one right answer per action, written down on
    the field: hiding a take is evidence about its AUTHOR, dismissing a report is evidence about the
    REPORTER. Left to each call site it would quietly become two rules.
    """
    user = getattr(profile, 'user', None)
    return {'subject_user': user, 'subject_label': audit.frozen_label(user)}


# ── quick takes ──────────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def hide_blurb(report, moderator, reason):
    """Soft-hide the reported quick take and close the report.

    The RATING survives -- its scores stay in every average, and the hunter keeps their rating. Only
    the free text goes. That is the whole reason `blurb_hidden` is a separate field from the blurb
    itself: hiding words a moderator objects to should not silently rewrite the game's numbers.
    """
    reason = _require_reason(reason)
    report = _lock_report(report)
    rating = report.rating
    was_hidden = rating.blurb_hidden

    # Only write, and only claim a diff, if the words were actually still showing. `_lock_report`
    # preconditions on the REPORT's status, which says nothing about the take -- so a second report
    # against an already-hidden take used to log `blurb_hidden: [True, True]`, an entry claiming a
    # change that did not happen. This module's own docstring calls that affirmatively misleading
    # evidence, and `_lock_rating` was written to prevent it on the proactive path while the queue
    # path kept doing it.
    if not was_hidden:
        rating.blurb_hidden = True
        rating.save(update_fields=['blurb_hidden'])
    report.status = 'action_taken'
    report.reviewed_by = moderator
    report.reviewed_at = timezone.now()
    report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    action = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='blurb_hidden', reason=reason,
        # The AUTHOR: hiding somebody's words is evidence about the person who wrote them.
        **_subject(rating.profile),
        blurb_report=report, target_id=rating.pk,
        target_label=f'Quick take on {rating.concept.unified_title}'[:255],
        changed={} if was_hidden else {'blurb_hidden': [False, True]},
        # The words are the EVIDENCE, kept beside the diff rather than inside it: `changed` means
        # "what this action wrote", and the blurb was not written. Filed under its own key so a
        # generic diff view cannot render a "blurb: unchanged" row, and so "did this action modify
        # field X" never answers yes for the blurb.
        evidence=({'blurb': rating.blurb, 'already_hidden': True} if was_hidden
                  else {'blurb': rating.blurb}),
    )
    logger.info('Moderation: blurb hidden report=%s rating=%s by=%s', report.pk, rating.pk,
                getattr(moderator, 'pk', None))
    return action


def _lock_rating(rating):
    """Re-read the rating FOR UPDATE and refuse it if the words are already gone.

    The `_lock_report` shape, for the one action that has no report to lock. The precondition is
    different because the thing being guarded is different: a report can be handled twice, a take can
    only be hidden once, and hiding an already-hidden take would write an entry claiming a change
    that did not happen.

    Nothing is joined, for the reason `_lock_report` gives.
    """
    try:
        fresh = UserConceptRating.objects.select_for_update().get(pk=rating.pk)
    except ObjectDoesNotExist:
        raise ModerationError('That quick take no longer exists.')
    if fresh.blurb_hidden:
        raise ModerationError('That quick take is already hidden.')
    if not (fresh.blurb or '').strip():
        raise ModerationError('That rating has no quick take to hide.')
    return fresh


@transaction.atomic
def hide_blurb_without_a_report(rating, moderator, reason):
    """Hide a quick take nobody reported.

    The reactive queue only ever sees what a hunter objected to, which means the worst thing on the
    site is invisible to it until somebody happens to look. This is the same write as `hide_blurb`,
    reached without waiting for a report.

    Logged under its OWN action rather than as `blurb_hidden` with a null report. Those two states
    would otherwise be indistinguishable from an entry whose report was purged -- and "nobody
    reported this, a moderator went looking" is exactly the sort of thing an appeal turns on.
    """
    reason = _require_reason(reason)
    rating = _lock_rating(rating)

    rating.blurb_hidden = True
    rating.save(update_fields=['blurb_hidden'])

    action = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='blurb_hidden_proactive',
        reason=reason, **_subject(rating.profile),
        target_id=rating.pk,
        target_label=f'Quick take on {rating.concept.unified_title}'[:255],
        changed={'blurb_hidden': [False, True]},
        evidence={'blurb': rating.blurb},
    )
    logger.info('Moderation: blurb hidden without a report rating=%s by=%s', rating.pk,
                getattr(moderator, 'pk', None))
    return action


@transaction.atomic
def dismiss_blurb_report(report, moderator, reason):
    """Close the report and leave the quick take alone -- the report was wrong, or the take is fine."""
    reason = _require_reason(reason)
    report = _lock_report(report)
    was = report.status

    report.status = 'dismissed'
    report.reviewed_by = moderator
    report.reviewed_at = timezone.now()
    report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    action = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='blurb_report_dismissed',
        reason=reason,
        # The REPORTER, not the author. A dismissal says the report was wrong, which is evidence
        # about the person who filed it and none at all about the person they filed it against.
        **_subject(report.reporter),
        blurb_report=report, target_id=report.rating_id,
        target_label=f'Quick take on {report.rating.concept.unified_title}'[:255],
        changed={'status': [was, 'dismissed']},   # READ, never assumed to have been 'pending'
    )
    logger.info('Moderation: blurb report dismissed report=%s by=%s', report.pk,
                getattr(moderator, 'pk', None))
    return action


# ── game flags ───────────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def approve_game_flag(flag, moderator, reason):
    """Uphold the flag and let it change the game.

    Delegates the mutation to `GameFlagService.approve_flag`, which owns the per-type rules
    (shovelware sets a LOCK that overrides the automated classifier; delisted/obtainable set their
    own fields; missing_vr and region_incorrect change nothing automatically). Reimplementing that
    map here would be a second definition of what a flag MEANS, and the two would drift.

    The before/after is captured around the call, so the log records what the service actually did
    rather than what this function expected it to do.
    """
    reason = _require_reason(reason)
    flag = _lock_flag(flag)
    game = flag.game
    before = {f: getattr(game, f) for f in WATCHED_GAME_FIELDS}

    GameFlagService.approve_flag(flag, moderator)

    game.refresh_from_db()
    after = {f: getattr(game, f) for f in WATCHED_GAME_FIELDS}
    changed = {f: [before[f], after[f]] for f in before if before[f] != after[f]}

    action = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='game_flag_approved', reason=reason,
        # The reporter. A game has no hunter behind it, so the only person this is evidence about is
        # the one who raised it -- and "who reports well" is exactly what this history is for.
        **_subject(flag.reporter),
        game_flag=flag, target_id=game.pk,
        target_label=f'{flag.get_flag_type_display()} on {game.title_name}'[:255],
        # An approval that changed NOTHING is a real outcome, not a bug: missing_vr and
        # region_incorrect are upheld for a human to act on. An empty dict says exactly that.
        changed=changed,
    )
    logger.info('Moderation: flag approved flag=%s type=%s game=%s by=%s changed=%s',
                flag.pk, flag.flag_type, game.pk, getattr(moderator, 'pk', None), list(changed))
    return action


@transaction.atomic
def dismiss_game_flag(flag, moderator, reason):
    """Reject the flag. The game is untouched."""
    reason = _require_reason(reason)
    flag = _lock_flag(flag)
    was = flag.status

    GameFlagService.dismiss_flag(flag, moderator)

    action = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='game_flag_dismissed', reason=reason,
        **_subject(flag.reporter),
        game_flag=flag, target_id=flag.game_id,
        target_label=f'{flag.get_flag_type_display()} on {flag.game.title_name}'[:255],
        changed={'status': [was, 'dismissed']},
    )
    logger.info('Moderation: flag dismissed flag=%s by=%s', flag.pk, getattr(moderator, 'pk', None))
    return action


# ── reversal ─────────────────────────────────────────────────────────────────────────────────────

def _report_behind(action):
    """The BlurbReport an entry was about, LOCKED with its rating, or a message saying why it cannot be undone.

    The rating for the reason `_lock_report` gives: the reversal is one more log entry naming it by plain id.
    """
    try:
        return (BlurbReport.objects.select_for_update(of=('self', 'rating'))
                .select_related('rating').get(pk=action.blurb_report_id))
    except ObjectDoesNotExist:
        raise ModerationError(
            'The report behind this decision has been deleted, so it cannot be undone here.')


def _flag_behind(action):
    """The flag an entry was about, LOCKED, or a message saying why it cannot be undone.

    `select_for_update` for the same reason the forward actions take it. Without it the undo reads
    the game, compares, and blind-writes -- so a sync or another moderator writing between the read
    and the save has their change silently overwritten AND no `not_restored` warning raised, which
    is the exact failure the stale-value guard was built to prevent. A guard that is not serialised
    is a guard with a window in it.

    The GAME is locked too, not just the flag: the game is the thing being compared and written, and
    locking only the flag would leave that window exactly as wide.
    """
    if action.game_flag_id is None:
        raise ModerationError(
            'The flag behind this decision has been deleted, so it cannot be undone here.')
    try:
        return (GameFlag.objects.select_for_update()
                .select_related('game').get(pk=action.game_flag_id))
    except ObjectDoesNotExist:
        raise ModerationError(
            'The flag behind this decision has been deleted, so it cannot be undone here.')


def _has_duplicate_pending(flag):
    """Whether an identical flag from the same hunter is already waiting in the queue.

    `GameFlagService.submit_flag` dedups on `status='pending'` and deliberately lets a reporter file
    again once a prior flag is decided -- so reopening an old one can put two identical pending rows
    in the queue. A moderator then sees the same complaint twice, and `submit_flag`'s own dedup
    starts picking between them non-deterministically. There is no DB constraint to catch it.

    Refusing beats merging: the newer flag carries the reporter's newer words, and silently folding
    two reports into one loses that.
    """
    return (GameFlag.objects
            .filter(game_id=flag.game_id, reporter_id=flag.reporter_id,
                    flag_type=flag.flag_type, status='pending')
            .exclude(pk=flag.pk).exists())


def _refuse_duplicate_reopen(flag):
    """For the undo whose ONLY job is reopening. Refusing is right there and wrong for an approval,
    whose job is putting the game back."""
    if _has_duplicate_pending(flag):
        raise ModerationError(
            'The same hunter has already filed this flag again, and it is waiting in the queue. '
            'Decide that one instead.')


def _rating_behind(action, report=None):
    """The rating an entry acted on: through the report if it survives, else through `target_id`.

    The FALLBACK is the point. `blurb_report` is SET_NULL, so a purged report used to make a queue
    hide permanently unreversible -- the take stayed hidden with no way back through the log, which
    is the same "traceable to nobody" failure `subject_user` was added to fix, left in place on the
    reversal path. `_undo_blurb_hidden_proactive` already proved `target_id` resolves a rating
    perfectly well; there was never a reason for the two paths to differ.

    LOCKED ON BOTH PATHS. The first version took the lock only on the fallback, so the ORDINARY
    reversal -- the frequent one -- did its compare-and-write against an unlocked row: exactly the
    window this was meant to close for games, left open for takes. It is also what makes the
    standing-decision check below safe, since two admins reversing the two hides on one take now
    serialise on this row instead of each seeing the other as standing and both refusing, which
    stranded the take hidden with no entry left that could unhide it.
    """
    LOCKED = UserConceptRating.objects.select_for_update()
    if report is not None and report.rating_id:
        try:
            return LOCKED.get(pk=report.rating_id)
        except ObjectDoesNotExist:
            pass
    try:
        return LOCKED.get(pk=action.target_id)
    except (UserConceptRating.DoesNotExist, ValueError, TypeError):
        raise ModerationError('The quick take behind this decision no longer exists.')


def _restore_hidden(action, rating):
    """Put `blurb_hidden` back to what the entry recorded, unless it has moved on since.

    The same current-value rule the flag undo uses, and for the same reason: `changed` records the
    state at DECISION time, and a second decision may have landed on this take since. Reversing only
    your own entry must not quietly undo somebody else's standing one.
    """
    before, after = action.changed.get('blurb_hidden', [False, True])
    if rating.blurb_hidden != after:
        return {}, {'not_restored': {'blurb_hidden': {
            'expected': after, 'found': rating.blurb_hidden, 'would_have_written': before}}}

    # And the check the current-value comparison CANNOT make. Two decisions can hide one take -- a
    # moderator acting on a report and an admin who went looking -- and the second writes no diff,
    # because the words were already gone. So reversing either one finds exactly what it left and
    # happily unhides, putting the take back up against a decision that still stands and was never
    # disputed. Comparing values cannot see this; only asking whether anybody else's call is still
    # standing can.
    if not before:
        standing = (ModerationAction.objects
                    .filter(target_id=rating.pk,
                            action__in=('blurb_hidden', 'blurb_hidden_proactive'),
                            reversed_by_action__isnull=True)
                    .exclude(pk=action.pk).exists())
        if standing:
            return {}, {'not_restored': {'blurb_hidden': {
                'expected': after, 'found': rating.blurb_hidden,
                'would_have_written': before,
                'why': 'another decision to hide this take has not been reversed'}}}

    rating.blurb_hidden = bool(before)
    rating.save(update_fields=['blurb_hidden'])
    return {'blurb_hidden': [after, bool(before)]}, {}


def _undo_blurb_hidden(action, moderator):
    """Put a hidden quick take back, using what the ORIGINAL entry recorded rather than assuming."""
    report = action.blurb_report
    rating = _rating_behind(action, report)

    # The previous value comes out of the log rather than being hardcoded to False: for a take that
    # was already hidden when it was actioned, hardcoding would UNhide it and call that a
    # restoration.
    changed, evidence = _restore_hidden(action, rating)

    # Only when the take actually came back. Flipping the report to `reviewed` after a REFUSED
    # restore put a still-hidden take into the queue's dismissed bucket and credited the standing
    # decision to whoever tried to reverse it -- a call they did not make. Before the restore could
    # refuse, this was always accurate; it stopped being so the moment it could.
    if report is not None and changed:
        report.status = 'reviewed'
        report.reviewed_by = moderator      # the standing decision is now this person's
        report.reviewed_at = timezone.now()
        report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
    return {'blurb_report': report} if report is not None else {}, changed, evidence


def _undo_blurb_hidden_proactive(action, moderator):
    """Put back a take that was hidden without a report.

    Finds the rating through `target_id` rather than a report FK, because there is no report -- which
    is the whole difference between this and `_undo_blurb_hidden`. `target_id` was stored for exactly
    this: the log documents it as "PK of the object acted on, captured at the time", and this is the
    first thing to actually need it.
    """
    rating = _rating_behind(action)
    changed, evidence = _restore_hidden(action, rating)
    return {}, changed, evidence


def _undo_blurb_report_dismissed(action, moderator):
    """Reopen a dismissed report: it goes back into the queue for somebody to decide again.

    `reviewed_by` and `reviewed_at` are CLEARED rather than reassigned. The report is genuinely
    pending again, and a row saying "dismissed by X" while sitting in the pending queue is a
    contradiction on the page. Who dismissed it is not lost -- it is in the entry being reversed,
    which is the whole reason that entry is not edited or deleted.
    """
    report = _report_behind(action)
    was = report.status
    report.status = 'pending'
    report.reviewed_by = None
    report.reviewed_at = None
    report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
    return {'blurb_report': report}, {'status': [was, 'pending']}, {}


def _undo_game_flag_approved(action, moderator):
    """Put back what the approval wrote, and be honest about what it will not put back.

    THE TRAP THIS AVOIDS. `changed` records values as they were at DECISION time. Months can pass
    before a reversal, and `is_delisted` may have been changed since by a sync, another flag, or a
    person -- so blindly writing the old value back would silently discard a legitimate later edit
    and call it a restoration.

    So each field is restored ONLY if the game still holds exactly what this approval left there.
    Anything else is skipped and recorded under the reversal's `evidence` as `not_restored`, because
    a reversal that quietly did three quarters of its job is worse than one that says so.
    """
    flag = _flag_behind(action)
    # `flag.game` is already the locked row: `_flag_behind`'s `select_for_update` joins Game with no
    # `OF` clause, so Postgres locks both and returns the post-lock version.
    game = flag.game
    restored, skipped = {}, {}

    for field, (before, after) in (action.changed or {}).items():
        current = getattr(game, field, None)
        if current != after:
            skipped[field] = {'expected': after, 'found': current, 'would_have_written': before}
            continue
        setattr(game, field, before)
        restored[field] = [after, before]

    if restored:
        game.save(update_fields=list(restored))

    changed, evidence = dict(restored), {}
    if skipped:
        evidence['not_restored'] = skipped

    # The REOPEN is refused when an identical flag is already waiting; the RESTORE above is not.
    # Refusing the whole reversal was the first cut and it was wrong: putting the game field back is
    # this undo's primary job, and a re-filed flag -- which `submit_flag` deliberately allows once
    # the original is decided -- left `is_delisted` set with a message telling the admin to go and
    # decide an unrelated flag, which would not have restored it either.
    if _has_duplicate_pending(flag):
        evidence['not_reopened'] = {
            'why': 'the same hunter has already filed this flag again, and it is waiting'}
    else:
        was = flag.status
        flag.status = 'pending'
        flag.reviewed_by = None
        flag.reviewed_at = None
        flag.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
        changed['status'] = [was, 'pending']

    return {'game_flag': flag}, changed, evidence


def _undo_game_flag_dismissed(action, moderator):
    """Reopen a dismissed flag. The game was never touched, so there is nothing to put back."""
    flag = _flag_behind(action)
    _refuse_duplicate_reopen(flag)
    was = flag.status
    flag.status = 'pending'
    flag.reviewed_by = None
    flag.reviewed_at = None
    flag.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
    return {'game_flag': flag}, {'status': [was, 'pending']}, {}


def _list_behind(action):
    """The GameList an entry was about, LOCKED, or a message saying why it cannot be undone.

    Resolved through the report where there is one and by `target_id` where there is not, because
    `GameListReport.game_list` is CASCADE while `ModerationAction.list_report` is SET_NULL -- so a
    hard-deleted list leaves an entry whose report is gone. That entry should say so plainly rather
    than raise.
    """
    from gamelists.models import GameList

    report = action.list_report
    pk = report.game_list_id if report is not None else action.target_id
    try:
        return GameList.objects.select_for_update().select_related('owner').get(pk=pk)
    except ObjectDoesNotExist:
        raise ModerationError(
            'The list behind this decision has been deleted, so it cannot be undone here.')


def _undo_list_text_hidden(action, moderator):
    """Put a hidden list's words back, and reopen the report that hid them.

    The previous value comes out of the log rather than being hardcoded: `hide_list_text` records
    `changed={}` when the list was ALREADY hidden, and un-hiding on the strength of that would
    reverse a decision the entry never made.
    """
    game_list = _list_behind(action)
    if not action.changed.get('text_hidden'):
        raise ModerationError(
            'That decision did not hide anything, so there is nothing to put back.')
    if not game_list.text_hidden:
        raise ModerationError("That list's words are already showing.")

    # AND THE CHECK THE VALUE COMPARISON CANNOT MAKE, which `_restore_hidden` spells out for the
    # blurb path and this was missing. Two decisions can hide one list: the second finds the words
    # already gone and writes `changed={}`, which makes it deliberately irreversible. So reversing
    # the FIRST one finds exactly what it left, happily un-hides -- and puts the words back over a
    # standing decision nobody disputed, with no entry left that could take them down again.
    # Comparing values cannot see this; only asking whether somebody else's call still stands can.
    standing = (ModerationAction.objects
                .filter(target_id=game_list.pk, action='list_text_hidden',
                        reversed_by_action__isnull=True)
                .exclude(pk=action.pk).exists())
    if standing:
        raise ModerationError(
            'Another decision to hide this list has not been reversed. Reverse that one first.')

    game_list.text_hidden = False
    game_list.save(update_fields=['text_hidden'])

    links = {}
    report = action.list_report
    if report is not None:
        # The standing decision is now this person's, exactly as the blurb undo argues.
        report.status = 'reviewed'
        report.reviewed_by = moderator
        report.reviewed_at = timezone.now()
        report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
        links['list_report'] = report
    return links, {'text_hidden': [True, False]}, {}


def _undo_list_report_dismissed(action, moderator):
    """Reopen a dismissed list report: it goes back into the queue for somebody to decide again.

    `reviewed_by` / `reviewed_at` are CLEARED rather than reassigned, for the reason the blurb
    version writes down -- a row reading "dismissed by X" while sitting in the pending queue is a
    contradiction on the page, and who dismissed it survives in the entry being reversed.
    """
    report = action.list_report
    if report is None:
        raise ModerationError(
            'The report behind this decision has been deleted, so it cannot be undone here.')
    was = report.status
    report.status = 'pending'
    report.reviewed_by = None
    report.reviewed_at = None
    report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
    return {'list_report': report}, {'status': [was, 'pending']}, {}


#: action -> (the callable that undoes it, what the resulting REVERSAL is called).
#:
#: A DICT, not a set of names: the first cut gated on a set while the body was hardcoded to the blurb
#: path, so adding a key would have told a moderator "the report behind this decision is gone" for a
#: report that was never involved -- reporting data loss when the real cause was unimplemented code.
#:
#: The pair, not just the callable: the reversal's own `action` used to be hardcoded to
#: `blurb_restored`, so the moment a second undo existed, reopening a game flag would have been
#: logged as a quick take being restored. The name of the result belongs beside the thing producing
#: it. A key with no handler is a KeyError at edit time; a handler with no name is impossible.
_UNDO = {
    # LIST DECISIONS ARE REVERSIBLE TOO, and until this entry existed they were not reversible at
    # all. `restore_list_text` was written with `hide_list_text` and then had no caller anywhere:
    # no view, no URL, no admin action, and no `_UNDO` key -- so the Reverse button never rendered
    # for a hidden list, and `reverse_action` refused it by name if it was ever reached. The only
    # remaining route was a shell write, which bypasses the audit log this whole module exists to
    # guarantee. Hiding somebody's words was a one-way door.
    'list_text_hidden': (_undo_list_text_hidden, 'list_text_restored'),
    'list_report_dismissed': (_undo_list_report_dismissed, 'list_report_reopened'),
    'blurb_hidden': (_undo_blurb_hidden, 'blurb_restored'),
    # Its OWN reversal name. Both hides reversing to `blurb_restored` re-created exactly the
    # ambiguity `blurb_hidden_proactive` exists to remove: a `blurb_restored` row with a null report
    # would be indistinguishable between "undid a proactive hide" and "undid a queue hide whose
    # report was purged".
    'blurb_hidden_proactive': (_undo_blurb_hidden_proactive, 'blurb_restored_proactive'),
    'blurb_report_dismissed': (_undo_blurb_report_dismissed, 'blurb_report_reopened'),
    'game_flag_approved': (_undo_game_flag_approved, 'game_flag_reversed'),
    'game_flag_dismissed': (_undo_game_flag_dismissed, 'game_flag_reopened'),
}


#: The actions a page may offer a Reverse button for, derived from the map that implements them.
#:
#: Public, and derived rather than listed, because the alternative is a page that offers a button the
#: service then refuses -- the worst of both, since the admin has already typed a reason by then. Any
#: undo added to `_UNDO` becomes offerable the same moment it becomes possible.
UNDOABLE_ACTIONS = tuple(_UNDO)


@transaction.atomic
def reverse_action(action, moderator, reason):
    """Undo an earlier decision, as a NEW logged entry.

    Never by editing or deleting the original. An audit trail that can be rewritten is not one, and
    the question asked when a decision is disputed is "who reversed this, and why" -- which only has
    an answer if the reversal is itself an event.
    """
    reason = _require_reason(reason)
    # FOR UPDATE on the original: `is_reversed` is otherwise a plain read, so two admins reversing
    # the same entry would both see False and both insert. The DB constraint on `reverses` is the
    # backstop; this is what turns the loser into a clean message instead of an IntegrityError.
    locked = ModerationAction.objects.select_for_update().get(pk=action.pk)
    # BEFORE the handler lookup, not after. A reversal's own action has no `_UNDO` key, so the
    # generic "cannot be reversed automatically" would win the race and describe a missing feature
    # rather than the deliberate rule. Undoing an undo is re-deciding: do it as a decision, on the
    # record, with its own reason.
    if locked.reverses_id:
        raise ModerationError(
            'That entry is itself a reversal. To change the outcome again, act on the report.')
    handler = _UNDO.get(locked.action)
    if handler is None:
        raise ModerationError(f'{locked.get_action_display()} cannot be reversed automatically.')
    if locked.is_reversed:
        raise ModerationError('That decision has already been reversed.')

    undo, reversal_action = handler
    links, changed, evidence = undo(locked, moderator)

    reversal = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action=reversal_action, reason=reason,
        reverses=locked, **links,
        # Copied from the entry being undone rather than re-derived: a reversal is evidence about the
        # same hunter, and re-deriving it could disagree with the original if the report has since
        # been purged.
        subject_user=locked.subject_user, subject_label=locked.subject_label,
        target_id=locked.target_id, target_label=locked.target_label,
        changed=changed, evidence=evidence,
    )
    logger.info('Moderation: action %s reversed by=%s', locked.pk, getattr(moderator, 'pk', None))
    return reversal


# ── list reports ─────────────────────────────────────────────────────────────────────────────────
#
# THESE THREE WERE APPENDED UNDER THE "how much is waiting" HEADING and read as part of the counting
# section rather than as decisions. They are decisions, and they were missing the one decorator
# every other decision in this file carries -- see below.


@transaction.atomic
def hide_list_text(report, moderator, reason):
    """Hide the reported list's name and description, and close the report.

    THE LIST SURVIVES -- its games, its likes, its followers, the owner's curation. Only the words
    go. That is the whole reason `text_hidden` is a field rather than a delete: removing a title a
    moderator objects to should not destroy a two-hundred-game backlog somebody spent months on,
    exactly as `hide_blurb` refuses to let hidden words rewrite a game's rating averages.

    The stored name is KEPT, not blanked, so the decision is reversible and an appeal can still see
    what was reported.
    """
    reason = _require_reason(reason)
    report = _lock_list_report(report)
    game_list = report.game_list
    was_hidden = game_list.text_hidden

    # Only write, and only claim a diff, if the words were actually still showing. A second report
    # against an already-hidden list would otherwise log `text_hidden: [True, True]` -- an entry
    # claiming a change that did not happen, which this module's docstring calls affirmatively
    # misleading evidence. `hide_blurb` carries the identical guard for the identical reason.
    if not was_hidden:
        game_list.text_hidden = True
        game_list.save(update_fields=['text_hidden'])
    report.status = 'action_taken'
    report.reviewed_by = moderator
    report.reviewed_at = timezone.now()
    report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    action = ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='list_text_hidden', reason=reason,
        # The list's OWNER. Hiding a list's words is evidence about whoever wrote them.
        **_subject(game_list.owner),
        list_report=report, target_id=game_list.pk,
        target_label=f'List "{game_list.name}"'[:255],
        changed={'text_hidden': [was_hidden, True]} if not was_hidden else {},
        # THE WORDS THEMSELVES, which this recorded nowhere. `hide_blurb` captures the hidden text
        # for the reason the field's own help_text gives -- "an appeal needs the words" -- and here
        # they lived only on the `GameList` row. `GameListReport.game_list` is CASCADE while
        # `ModerationAction.list_report` is SET_NULL, so a hard-deleted list left an orphan entry
        # whose only trace of what was moderated was a 255-character label. `already_hidden` marks
        # the no-op case, so an entry with an empty `changed` still says why.
        evidence=({'name': game_list.name, 'description': game_list.description,
                   'already_hidden': True} if was_hidden
                  else {'name': game_list.name, 'description': game_list.description}),
    )
    return action


@transaction.atomic
def dismiss_list_report(report, moderator, reason):
    """Close the report and leave the list alone -- the report was wrong, or the name is fine."""
    reason = _require_reason(reason)
    report = _lock_list_report(report)

    report.status = 'dismissed'
    report.reviewed_by = moderator
    report.reviewed_at = timezone.now()
    report.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    return ModerationAction.objects.create(
        actor=moderator, actor_label=_label(moderator), action='list_report_dismissed',
        reason=reason,
        # The REPORTER, not the owner. A dismissal is evidence about the person who filed it and
        # none at all about the person they filed it against.
        **_subject(report.reporter),
        list_report=report, target_id=report.game_list_id,
        target_label=f'List "{report.game_list.name}"'[:255],
    )


# DELETED: `restore_list_text`.
#
# It shipped alongside `hide_list_text` and never gained a caller -- no view, no URL, no admin
# action -- which is what made hiding a one-way door in the first place. Putting a list's words
# back now goes through `reverse_action` and `_undo_list_text_hidden`, like every other decision
# in this module, so the Reverse button on the decisions page is the route.
#
# Removed rather than left sitting there, and the reason is not tidiness. It wrote
# `list_text_restored` with no `reverses` link and none of the standing-decision guard the undo
# path carries, so a future caller reaching for the obvious-looking name would have re-created
# exactly the bug the verification audit found: un-hiding a list over a second moderator's hide
# that nobody disputed. Two writers of one outcome, one of them unguarded, is how that returns.


# ── how much is waiting ──────────────────────────────────────────────────────────────────────────

def queue_counts():
    """Per queue: how much is waiting, and how much there has ever been.

    Here rather than in the view because the navbar marker and the Mod Center have to agree on what
    "waiting" means -- a marker that counts differently from the page it points at is worse than no
    marker. Two grouped aggregates, not one query per status per queue: this must not grow a query
    per queue as queues are added.
    """
    blurbs = BlurbReport.objects.aggregate(
        open=Count('id', filter=Q(status='pending')), total=Count('id'))
    flags = GameFlag.objects.aggregate(
        open=Count('id', filter=Q(status='pending')), total=Count('id'))
    # One more grouped aggregate, not one query per status -- see the docstring. Imported here
    # rather than at module scope to keep the app dependency pointing one way.
    from gamelists.models import GameListReport
    lists = GameListReport.objects.aggregate(
        open=Count('id', filter=Q(status='pending')), total=Count('id'))
    return {
        'quick-takes': {'open': blurbs['open'] or 0, 'total': blurbs['total'] or 0},
        'game-flags': {'open': flags['open'] or 0, 'total': flags['total'] or 0},
        'list-reports': {'open': lists['open'] or 0, 'total': lists['total'] or 0},
    }


def open_report_count():
    """Total waiting across every queue. What the navbar marker reads. LIVE, deliberately.

    This was cached for five minutes, with a story about the staleness being acceptable in one
    direction and busted in the other. The audit took that story apart three ways:

      - the Django-admin bulk actions move these rows out of `pending` without going through this
        module at all, and `queryset.update()` fires no signal, so nothing could have caught them;
      - the Mod Center computed the true number on the very same render and threw it away;
      - the get / compute / set was racy: a read straddling a bust could reinstate the number the
        bust had just removed, for a full TTL.

    All three end in the same place -- a marker claiming work against a page saying "nothing
    waiting", one click apart, which is the failure the shared definition exists to prevent.

    So it is not cached. Both tables index `status`, so this is two index-served counts, and it runs
    only for moderators and admins: an audience of about ten accounts, not the whole internet. The
    cache was protecting a per-request path that almost nobody takes, and it bought three ways for
    the marker and the page to disagree. A live count cannot disagree with itself.

    If this ever does need caching, cache it where the truth is known (in `queue_counts()`, written
    on every Mod Center render), not here.
    """
    return sum(counts['open'] for counts in queue_counts().values())
