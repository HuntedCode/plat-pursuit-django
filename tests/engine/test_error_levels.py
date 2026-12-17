"""Which conditions are logged as ERROR (C1 PR 2A, error signal cleanup).

ERROR means a person should look: a genuine failure, exhausted retries, an operation left incomplete, a security or
data-integrity concern. A condition the code expects and handles is a WARNING, and keeps its diagnostic detail
(the traceback included) so nothing is lost by the lower level.

Each test drives a real handled condition and asserts it logs WARNING and no ERROR; where the same code has a real
failure path next to it, that path is asserted to still log ERROR. The level rule is in docs/guides/monitoring.md.
"""
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile

from tests.factories import GameFactory, ProfileFactory, bot_api_client
from tests.worker_source import worker

pytestmark = pytest.mark.django_db

MISSING_PROFILE = 987654321


def _levels(caplog, text):
    """The levels of the records whose message contains `text`."""
    return [r.levelname for r in caplog.records if text in r.getMessage()]


def _no_errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


# ── the sync worker: a job whose profile was deleted while it was queued ─────────────────────────────

@pytest.mark.parametrize('method,args', [
    ('_job_sync_complete', (MISSING_PROFILE, [], 'low_priority')),
    ('_job_handle_privacy_error', (MISSING_PROFILE,)),
    ('_job_sync_profile_data', (MISSING_PROFILE,)),
    ('_job_sync_trophy_groups', (MISSING_PROFILE, 'NPWR00000_00', 'PS4')),
    ('_job_sync_title_stats', (MISSING_PROFILE, 10, 0, 10)),
    ('_job_sync_trophies', (MISSING_PROFILE, 'NPWR00000_00', 'PS4')),
    ('_job_sync_title_id', (MISSING_PROFILE, 'CUSA00000_00', 'NPWR00000_00')),
    ('_job_profile_refresh', (MISSING_PROFILE,)),
])
def test_a_job_for_a_deleted_profile_is_a_warning(caplog, method, args):
    keeper = worker(method, redis_client=MagicMock())
    with caplog.at_level(logging.INFO):
        getattr(keeper, method)(*args)
    assert _levels(caplog, f'Profile {MISSING_PROFILE} does not exist.') == ['WARNING']
    assert _no_errors(caplog)


def test_sync_complete_for_a_deleted_profile_leaves_nothing_marked_in_progress(caplog):
    """The WARNING rests on "nothing is left stuck": the guard and phase keys go with the dropped job."""
    redis = MagicMock()
    keeper = worker('_job_sync_complete', redis_client=redis)
    keeper._job_sync_complete(MISSING_PROFILE, [], 'low_priority')
    deleted = {c.args[0] for c in redis.delete.call_args_list}
    assert {f'sync_complete_in_progress:{MISSING_PROFILE}', f'finalize_phase:{MISSING_PROFILE}'} <= deleted


@pytest.mark.parametrize('method', ['_job_sync_trophy_groups', '_job_sync_trophies'])
def test_a_missing_game_for_a_real_profile_stays_an_error(caplog, method):
    keeper = worker(method, redis_client=MagicMock())
    with caplog.at_level(logging.INFO):
        getattr(keeper, method)(ProfileFactory().pk, 'NPWR99999_00', 'PS4')
    assert _levels(caplog, 'Game NPWR99999_00 does not exist.') == ['ERROR']


def test_a_deleted_profile_in_add_to_sync_target_is_a_warning(caplog):
    profile = ProfileFactory()
    type(profile).objects.filter(pk=profile.pk).delete()
    with caplog.at_level(logging.INFO):
        profile.add_to_sync_target(3)
    assert _levels(caplog, 'not found in add_to_sync_target') == ['WARNING']
    assert _no_errors(caplog)


def test_title_stats_for_a_game_not_yet_on_the_list_is_a_warning(caplog):
    """The caller treats `False` as "not found" and queues the list's sync (token_keeper `_job_sync_title_stats`)."""
    from trophies.services.psn_api_service import PsnApiService

    profile = ProfileFactory()
    GameFactory(np_communication_id='NPWR11111_00', title_ids=['CUSA00001_00'])
    stats = SimpleNamespace(title_id='CUSA00001_00', name='A game', image_url='https://psn/stats.png',
                            category=None, play_count=1, first_played_date_time=None,
                            last_played_date_time=None, play_duration=None)
    with caplog.at_level(logging.INFO):
        assert PsnApiService.update_profile_game_with_title_stats(profile, stats) is False
    assert _levels(caplog, 'Could not find ProfileGame entry') == ['WARNING']
    assert _no_errors(caplog)


# ── notifications and webhooks ───────────────────────────────────────────────────────────────────────

def test_a_platinum_notification_for_a_deleted_subject_is_a_warning(caplog, monkeypatch):
    import json

    from notifications.services import deferred_notification_service as dns

    redis = MagicMock()
    redis.get.return_value = json.dumps({'profile_id': MISSING_PROFILE, 'game_id': 1, 'trophy_id': 1})
    monkeypatch.setattr(dns, 'redis_client', redis)
    with caplog.at_level(logging.INFO):
        dns.DeferredNotificationService.create_platinum_notification_for_game(MISSING_PROFILE, 1)
    assert _levels(caplog, 'Failed to fetch objects for platinum notification') == ['WARNING']
    redis.delete.assert_called_once()
    assert _no_errors(caplog)


def _boom(url, **kwargs):
    raise requests.ConnectionError('refused')


def test_a_webhook_retry_is_a_warning_and_giving_up_is_an_error(caplog, monkeypatch):
    from trophies.discord_utils import discord_notifications as dn

    monkeypatch.setattr(dn.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(dn.requests, 'post', _boom)
    with caplog.at_level(logging.INFO):
        dn._send_with_retries({'content': 'hi'}, 'https://discord.invalid/api/webhooks/1/x')
    assert set(_levels(caplog, 'failed: ConnectionError')) == {'WARNING'}
    assert _levels(caplog, 'Max retries exceeded') == ['ERROR'], 'exhausted retries stay an ERROR'


# ── images and rendering ─────────────────────────────────────────────────────────────────────────────

def test_an_unreadable_upload_is_a_warning(caplog, monkeypatch):
    from trophies import image_utils

    def _truncated(image_file):
        raise OSError('image file is truncated')

    monkeypatch.setattr(image_utils, 'open_upload', _truncated)
    upload = SimpleUploadedFile('upload.png', b'\x89PNG\r\n\x1a\n' + b'0' * 32)
    with caplog.at_level(logging.INFO), pytest.raises(ValidationError):
        image_utils.validate_image(upload)
    assert _levels(caplog, 'Image validation failed') == ['WARNING']
    assert _no_errors(caplog)


def test_a_thumbnail_that_cannot_render_is_a_warning_with_its_traceback(caplog):
    from trophies.services.badge_thumbs import render_thumb

    source = SimpleUploadedFile('bad.png', b'not a png')
    with caplog.at_level(logging.INFO):
        assert render_thumb(source) is None
    [record] = [r for r in caplog.records if 'Badge thumbnail render failed' in r.getMessage()]
    assert record.levelname == 'WARNING' and record.exc_info
    assert _no_errors(caplog)


def test_a_badge_image_missing_from_storage_stays_an_error(caplog):
    """Storage, not the picture: the badge art itself is broken on the site, so a person should look."""
    from trophies.services.badge_thumbs import render_thumb

    source = MagicMock()
    source.name = 'badges/series/gone.png'
    source.open.side_effect = FileNotFoundError('no such object')
    with caplog.at_level(logging.INFO):
        assert render_thumb(source) is None
    assert _levels(caplog, 'could not be opened for its thumbnail') == ['ERROR']


def test_a_card_image_that_cannot_resize_is_embedded_as_is(caplog, monkeypatch, tmp_path):
    from core.services import playwright_renderer as pr

    path = tmp_path / 'art.png'
    path.write_bytes(b'not a png')
    with caplog.at_level(logging.INFO):
        uri = pr._file_to_data_uri_resized(str(path))
    assert uri.startswith('data:'), 'fell back to the raw embed'
    [record] = [r for r in caplog.records if 'Failed to resize image' in r.getMessage()]
    assert record.levelname == 'WARNING' and record.exc_info
    assert _no_errors(caplog)


# ── outside services and callers ─────────────────────────────────────────────────────────────────────

def test_igdb_still_rate_limited_logs_one_error_not_two(caplog, monkeypatch):
    from trophies.services import igdb_service as igdb

    replies = iter([SimpleNamespace(status_code=429, ok=False, text='Too Many Requests',
                                    raise_for_status=MagicMock(side_effect=requests.HTTPError('429')))] * 2)
    monkeypatch.setattr(igdb.IGDBService, '_get_access_token', classmethod(lambda cls: 'token'))
    monkeypatch.setattr(igdb.IGDBService, '_rate_limit', classmethod(lambda cls: None))
    monkeypatch.setattr(igdb.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(igdb.requests, 'post', lambda *a, **k: next(replies))
    with caplog.at_level(logging.INFO), pytest.raises(requests.HTTPError):
        igdb.IGDBService._request('games', 'fields id;')
    assert _levels(caplog, 'still rate limited') == ['WARNING']
    assert [r.levelname for r in caplog.records if r.levelno >= logging.ERROR] == ['ERROR'], \
        'the failure itself is still one ERROR'


def test_invalid_bot_input_is_a_warning(caplog):
    client = bot_api_client()
    with caplog.at_level(logging.INFO):
        response = client.post('/api/v1/generate-code/', {'psn_username': 'x'}, format='json')
    assert response.status_code == 400
    assert _levels(caplog, 'Serializer errors') == ['WARNING']
    assert _no_errors(caplog)
