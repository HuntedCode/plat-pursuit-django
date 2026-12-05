"""The 'franchise' badge type folded into 'series' (owner, 2026-12): what the two data migrations leave behind.

Their functions run against the current models: both only touch columns that still exist.
"""
import importlib

import pytest
from django.apps import apps
from django.utils import timezone

from challenges.models import OptimizerAllowance, OptimizerDraft
from challenges.services import allowance
from challenges.services.planner import PlannerOptions
from tests.factories import BadgeSeriesFactory, GroupBadgeFactory, ProfileFactory
from trophies.models import BadgeSeries

pytestmark = pytest.mark.django_db

BADGES = importlib.import_module('trophies.migrations.0360_one_series_badge_type')
OPTIMIZER = importlib.import_module('challenges.migrations.0012_optimizer_series_badge_type')


def _answers(*badge_types):
    return {'types': [], 'platforms': ['PS5'], 'source': 'both', 'badge_started': False, 'badge_all': False,
            'badge_types': list(badge_types), 'badge_picks': [], 'badge_weight': 'bonus', 'picks': 'keep'}


def test_a_series_still_typed_franchise_becomes_a_series():
    old, dev = BadgeSeriesFactory(badge_type='franchise'), BadgeSeriesFactory(badge_type='developer')
    BADGES.franchise_to_series(apps, None)
    assert BadgeSeries.objects.get(pk=old.pk).get_badge_type_display() == 'Series'
    assert BadgeSeries.objects.get(pk=dev.pk).badge_type == 'developer'


@pytest.mark.parametrize('saved, after', [
    (['franchise'], ['series']),
    (['franchise', 'series'], ['series']),            # both were ticked: one type now, not it twice
    (['developer', 'franchise'], ['developer', 'series']),
    (['developer'], ['developer']),
    ([], []),
])
def test_saved_optimizer_answers_move_to_series(saved, after):
    profile = ProfileFactory()
    draft = OptimizerDraft.objects.create(profile=profile, answers=_answers(*saved), tweaks={'locks': {}})
    spent = OptimizerAllowance.objects.create(profile=profile, used_at=timezone.now(), digest='x', answers=_answers(*saved))
    OPTIMIZER.franchise_to_series(apps, None)
    for row in (OptimizerDraft.objects.get(pk=draft.pk), OptimizerAllowance.objects.get(pk=spent.pk)):
        assert row.answers == _answers(*after)
    assert OptimizerDraft.objects.get(pk=draft.pk).updated_at == draft.updated_at     # the hunter's "saved on" date


def test_rows_with_no_badge_answers_are_left_alone():
    draft = OptimizerDraft.objects.create(profile=ProfileFactory(), answers={})
    OPTIMIZER.franchise_to_series(apps, None)
    assert OptimizerDraft.objects.get(pk=draft.pk).answers == {}


def test_a_free_hunters_week_reopens_as_the_same_plan():
    """Dropped instead of moved, the plan would reopen with nothing ticked and ticking Series would be a new plan."""
    GroupBadgeFactory(series=BadgeSeriesFactory(badge_type='series'), is_live=True)
    spent = OptimizerAllowance.objects.create(
        profile=ProfileFactory(), used_at=timezone.now(), digest='x', answers=_answers('franchise'))
    OPTIMIZER.franchise_to_series(apps, None)
    spent.refresh_from_db()
    ticked = PlannerOptions(types=(), platforms=('PS5',), source='both', badge_started=False, badge_types=('series',))
    assert allowance.same_plan(spent.answers, allowance.answers_of(ticked), ())
