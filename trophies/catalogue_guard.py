"""The model-level delete guard on Concept and ConceptTrophyGroup.

A concept or trophy group carries hunters' content (ratings, reviews, roadmaps, list entries, badge stages), and a
plain `.delete()` cascades all of it away. So both models refuse `delete()`, on an instance, a queryset or a
related manager, unless the caller holds a token naming exactly the rows being deleted. Two modules issue tokens:
`trophies.services.concept_merge` (`guarded_delete` after counting what would be lost, `exempt_delete` for its closed
set of exemptions) and `trophies.services.checked_merge`, for a concept it has emptied and checked. A test pins that
nothing else calls `deletion_allowed`.

What the guard does not see: Django's cascade collector deletes related rows with raw SQL, not through these
methods. That is how a guarded concept delete removes its own trophy groups. Nothing cascades INTO Concept (its
only forward key, `family`, is SET_NULL), so no other delete can reach one. Raw SQL stays an operational rule.

No model imports here, so `trophies.models` can import it.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from django.db import models

_allowed = ContextVar('catalogue_delete_allowed', default=frozenset())


class UnguardedDeleteError(RuntimeError):
    """A Concept or trophy group was deleted without a token. A bug in the caller, not a user error."""


def require_delete_token(model, pks):
    """Raise `UnguardedDeleteError` unless every one of `pks` of `model` is covered by the current token."""
    label = model._meta.label
    missing = sorted({pk for pk in pks if (label, pk) not in _allowed.get()}, key=str)
    if missing:
        raise UnguardedDeleteError(
            f'{label} {missing} cannot be deleted directly: it may hold hunters\' content. '
            f'Use trophies.services.concept_merge.guarded_delete().'
        )


@contextmanager
def deletion_allowed(model, pks):
    """Allow deleting exactly these rows of `model` inside the block. For `concept_merge` and `checked_merge` only (pinned by test)."""
    label = model._meta.label
    token = _allowed.set(_allowed.get() | {(label, pk) for pk in pks})
    try:
        yield
    finally:
        _allowed.reset(token)


class GuardedDeleteQuerySet(models.QuerySet):
    """`delete()` refuses unless the token covers every row it would delete (see the module docstring)."""

    def delete(self):
        # Django's own refusals first, so a guarded queryset fails exactly where a plain one would.
        self._not_support_combined_queries('delete')
        if self.query.is_sliced:
            raise TypeError("Cannot use 'limit' or 'offset' with delete().")
        if self.query.distinct_fields or self._fields is not None:
            raise TypeError('Cannot call delete() after .distinct(*fields) or .values().')
        pks = list(self.values_list('pk', flat=True))
        require_delete_token(self.model, pks)
        # Delete exactly the rows that were checked, not whatever the filter matches a moment later.
        return models.QuerySet.delete(self.model._base_manager.filter(pk__in=pks))

    delete.alters_data = True
    delete.queryset_only = True
