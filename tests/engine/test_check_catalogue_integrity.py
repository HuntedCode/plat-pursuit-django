"""`check_catalogue_integrity`: the read-only post-deploy check for gameless concepts still holding content.

Committed tests: the read-only transaction is a real one, and only a real one shows that Postgres refuses writes
inside it.
"""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import DatabaseError

from tests.factories import ConceptFactory, GameFactory, UserConceptRatingFactory
from trophies.management.commands import check_catalogue_integrity
from trophies.models import Concept

COMMITTED = pytest.mark.django_db(transaction=True, serialized_rollback=True)


def _run():
    out = StringIO()
    call_command('check_catalogue_integrity', stdout=out)
    return out.getvalue()


@COMMITTED
def test_it_lists_only_gameless_concepts_that_hold_content():
    stranded = ConceptFactory(concept_id='PP_STRANDED')
    UserConceptRatingFactory(concept=stranded)
    ConceptFactory(concept_id='PP_EMPTY')
    played = ConceptFactory(concept_id='PP_PLAYED')
    GameFactory(concept=played)
    UserConceptRatingFactory(concept=played)

    out = _run()

    assert 'PP_STRANDED' in out and 'trophies.UserConceptRating.concept' in out
    assert 'PP_EMPTY' not in out and 'PP_PLAYED' not in out
    assert '1 gameless concept(s) holding content.' in out


@COMMITTED
def test_postgres_refuses_any_write_inside_it(monkeypatch):
    """The check's queries run where a write cannot happen. A write slipped into them fails, and nothing lands."""
    ConceptFactory(concept_id='PP_ANY')

    def tries_to_write(concepts):
        Concept.objects.create(concept_id='PP_WRITTEN')
        return set()

    # The bulk step runs on every check, whatever the data.
    monkeypatch.setattr(check_catalogue_integrity, 'concepts_holding_content', tries_to_write)

    with pytest.raises(DatabaseError, match='read-only transaction'):
        _run()
    assert not Concept.objects.filter(concept_id='PP_WRITTEN').exists()


@pytest.mark.django_db
def test_it_will_not_run_inside_someone_elses_transaction():
    with pytest.raises(CommandError, match='outside a transaction'):
        _run()
