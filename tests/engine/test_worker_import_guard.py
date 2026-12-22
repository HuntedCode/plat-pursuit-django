"""The test run refuses to import the live sync worker (`tests/worker_import_guard.py`)."""

import importlib
import sys
from types import ModuleType

import pytest

from tests.worker_import_guard import FORBIDDEN, LiveWorkerImport, fail_on_attempt


def _attempt(module):
    with pytest.raises(LiveWorkerImport, match='start a live worker'):
        importlib.import_module(module)


@pytest.mark.parametrize('module', [
    FORBIDDEN, 'trophies.management.commands.start_token_keeper', 'trophies.management.commands.token_keeper_control',
])
def test_the_worker_cannot_be_imported_directly_or_through_its_commands(module):
    _attempt(module)
    assert FORBIDDEN not in sys.modules
    with pytest.raises(LiveWorkerImport, match='test_worker_import_guard|commands'):
        fail_on_attempt()


def test_a_swallowed_attempt_still_fails_its_test_and_only_that_one():
    try:
        importlib.import_module(FORBIDDEN)
    except Exception:
        pass
    with pytest.raises(LiveWorkerImport):
        fail_on_attempt()
    fail_on_attempt()


def test_a_worker_module_that_got_in_another_way_is_noticed(monkeypatch):
    with monkeypatch.context() as planted:
        planted.setitem(sys.modules, FORBIDDEN, ModuleType(FORBIDDEN))
        with pytest.raises(LiveWorkerImport, match='a way round the guard'):
            fail_on_attempt()


def test_every_test_is_checked(request):
    assert '_live_worker_is_never_imported' in request.fixturenames
