"""A Discord webhook URL is a credential: the token in it lets whoever holds the URL post as the webhook.
The queued sender used to write the full URL to the log on every message queued and sent, on every 429
and dropped payload, and inside every failure (a `requests` exception's text embeds the URL it called),
so the platinum webhook's token sat in Render's logs many times a day. The community trophy tracker's
direct sender did the same on transport failures. These tests feed synthetic credentials through every
path and assert the token appears in no log record, traceback or raised message.
"""
import logging
import traceback

import pytest
import requests
from django.conf import settings
from django.core.management.base import CommandError

from trophies.discord_utils import discord_notifications as dn

PLATINUM = 'https://discord.com/api/webhooks/111111111111/SYNTHETIC-PLATINUM-TOKEN'
TEST = 'https://discord.com/api/webhooks/222222222222/SYNTHETIC-TEST-TOKEN'
TOKENS = ('SYNTHETIC-PLATINUM-TOKEN', 'SYNTHETIC-TEST-TOKEN')
WEBHOOKS = [
    pytest.param(PLATINUM, 'platinum webhook 111111111111', id='platinum'),
    pytest.param(TEST, 'test webhook 222222222222', id='test'),
]


@pytest.fixture(autouse=True)
def _synthetic_webhooks(monkeypatch, caplog):
    monkeypatch.setattr(settings, 'DISCORD_PLATINUM_WEBHOOK_URL', PLATINUM)
    monkeypatch.setattr(settings, 'DISCORD_TEST_WEBHOOK_URL', TEST)
    # Retries sleep between attempts; the tests do not need to wait for them.
    monkeypatch.setattr(dn.time, 'sleep', lambda seconds: None)
    caplog.set_level(logging.DEBUG)


def _assert_no_token(*texts):
    for text in texts:
        for token in TOKENS:
            assert token not in text, f'webhook token leaked into: {text[:200]}'


def _response(status, url, headers=None):
    """A real `requests.Response`, so `raise_for_status()` builds its real message, URL and all."""
    response = requests.Response()
    response.status_code = status
    response.url = url
    response.reason = {200: 'OK', 404: 'Not Found', 429: 'Too Many Requests'}.get(status, 'Error')
    response.headers.update(headers or {})
    return response


class _FakeQueue:
    """Stands in for the module queue, which the live sender thread (started by TrophiesConfig.ready
    in every process, this test run included) would otherwise pick up and post for real."""

    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


@pytest.mark.parametrize('url, label', WEBHOOKS)
def test_queueing_logs_which_webhook_not_its_url(monkeypatch, caplog, url, label):
    fake = _FakeQueue()
    monkeypatch.setattr(dn, 'webhook_queue', fake)

    dn.queue_webhook_send({'content': 'hi'}, webhook_url=url)

    assert fake.items == [({'content': 'hi'}, url)], 'the sender still needs the real URL'
    assert f'Queued webhook to send to {label}' in caplog.text
    _assert_no_token(caplog.text)


@pytest.mark.parametrize('url, label', WEBHOOKS)
def test_a_successful_send_logs_the_label(monkeypatch, caplog, url, label):
    sent = []
    monkeypatch.setattr(dn.requests, 'post', lambda u, **k: sent.append(u) or _response(200, u))

    dn._send_with_retries({'content': 'hi'}, url)

    assert sent == [url]
    assert f'Sent webhook payload to {label}' in caplog.text
    _assert_no_token(caplog.text)


@pytest.mark.parametrize('url, label', WEBHOOKS)
def test_an_http_error_logs_the_status_not_the_url(monkeypatch, caplog, url, label):
    """`raise_for_status()` says "404 Client Error: Not Found for url: <the whole URL>"."""
    attempts = []
    monkeypatch.setattr(dn.requests, 'post', lambda u, **k: attempts.append(u) or _response(404, u))

    dn._send_with_retries({'content': 'hi'}, url)

    assert len(attempts) == 1, 'a non-429 HTTP error is not retried'
    assert f'Webhook send to {label} failed: HTTP 404' in caplog.text
    _assert_no_token(caplog.text)


@pytest.mark.parametrize('url, label', WEBHOOKS)
def test_a_rate_limit_retries_without_logging_the_url(monkeypatch, caplog, url, label):
    replies = iter([_response(429, url, {'Retry-After': '0'}), _response(200, url)])
    monkeypatch.setattr(dn.requests, 'post', lambda u, **k: next(replies))

    dn._send_with_retries({'content': 'hi'}, url)

    assert f'Rate limited (429) on {label}' in caplog.text
    assert f'Sent webhook payload to {label}' in caplog.text, 'the retry must still go through'
    _assert_no_token(caplog.text)


@pytest.mark.parametrize('url, label', WEBHOOKS)
def test_transport_failures_log_the_error_type_and_drop_after_five(monkeypatch, caplog, url, label):
    """A connection error's own text is "Max retries exceeded with url: <the URL>"."""
    attempts = []

    def _boom(u, **k):
        attempts.append(u)
        raise requests.ConnectionError(f'Max retries exceeded with url: {u}')

    monkeypatch.setattr(dn.requests, 'post', _boom)

    dn._send_with_retries({'content': 'hi'}, url)

    assert len(attempts) == 5, 'the retry budget is unchanged'
    assert f'Webhook send to {label} failed: ConnectionError' in caplog.text
    assert f'Max retries exceeded for {label}. Dropping payload.' in caplog.text
    _assert_no_token(caplog.text)


def test_an_unrecognised_webhook_is_still_named_by_id_only(monkeypatch, caplog):
    other = 'https://discord.com/api/webhooks/333333333333/SYNTHETIC-OTHER-TOKEN'
    monkeypatch.setattr(dn.requests, 'post', lambda u, **k: _response(200, u))

    dn._send_with_retries({'content': 'hi'}, other)

    assert 'Sent webhook payload to webhook 333333333333' in caplog.text
    assert 'SYNTHETIC-OTHER-TOKEN' not in caplog.text


def test_the_direct_sender_does_not_chain_the_url_into_tracebacks(monkeypatch, caplog):
    """`post_webhook_sync` already kept the URL out of its message, but raised inside the except
    block, so the requests exception rode along as context and any traceback printed the URL."""
    def _boom(u, **k):
        raise requests.ConnectionError(f'Max retries exceeded with url: {u}')

    monkeypatch.setattr(dn.requests, 'post', _boom)

    with pytest.raises(dn.WebhookError) as exc:
        dn.post_webhook_sync({'content': 'hi'}, PLATINUM, label='Platinum')

    assert 'ConnectionError' in str(exc.value)
    _assert_no_token(str(exc.value), ''.join(traceback.format_exception(exc.value)), caplog.text)


@pytest.mark.parametrize('url', [PLATINUM, TEST], ids=['platinum', 'test'])
def test_the_community_tracker_post_keeps_the_url_out_of_logs_and_errors(monkeypatch, caplog, url):
    """The tracker posts with its own direct sender, which used to `logger.exception` the failure
    and interpolate the exception into the cron's CommandError."""
    from core.management.commands.post_community_trophy_tracker import Command

    def _boom(u, **k):
        raise requests.ConnectionError(f'Max retries exceeded with url: {u}')

    monkeypatch.setattr(dn.requests, 'post', _boom)

    with pytest.raises(CommandError) as exc:
        Command()._post_webhook_direct({'content': 'hi'}, url, error_label='Community tracker')

    assert 'Community tracker POST failed: ConnectionError' in str(exc.value)
    _assert_no_token(str(exc.value), ''.join(traceback.format_exception(exc.value)), caplog.text)


def test_the_community_tracker_still_fails_loudly_on_an_http_error(monkeypatch):
    """A 4xx/5xx must still raise, so the cron reports it and `posted_at` stays unset."""
    def _rejected(u, **k):
        response = _response(400, u)
        response._content = b'{"message": "Invalid Form Body"}'
        return response

    monkeypatch.setattr(dn.requests, 'post', _rejected)
    from core.management.commands.post_community_trophy_tracker import Command

    with pytest.raises(CommandError) as exc:
        Command()._post_webhook_direct({'content': 'hi'}, PLATINUM, error_label='Community tracker')

    assert 'Community tracker returned HTTP 400' in str(exc.value)
    _assert_no_token(str(exc.value))
