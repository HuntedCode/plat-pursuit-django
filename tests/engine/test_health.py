"""Liveness and readiness (plat_pursuit/health.py, docs/guides/monitoring.md).

Liveness must answer whatever is broken around it, because Render restarts an instance that fails it.
Readiness must say when PostgreSQL or Redis is down, quickly, without opening a connection per request,
and only to the monitor: Render never calls it.

Every request here goes through the real middleware stack with the Django test client.
"""
import socket
import threading
import time

import psycopg
import pytest
import redis
from django.conf import settings
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper

from plat_pursuit import health

ON_ANY_HOST = {'HTTP_HOST': '10.0.0.5:10000'}   # Render's probe need not use our host name


@pytest.fixture(autouse=True)
def fresh_result():
    """Each test starts with no remembered readiness answer."""
    health._last.update(at=None, failing=())
    yield
    health._last.update(at=None, failing=())


@pytest.fixture
def no_database_or_redis(monkeypatch):
    """Any attempt to reach PostgreSQL or Redis fails the test's request loudly."""
    def refuse(*args, **kwargs):
        raise AssertionError('liveness reached a dependency')
    monkeypatch.setattr(BaseDatabaseWrapper, 'ensure_connection', refuse)
    monkeypatch.setattr(redis.Redis, 'execute_command', refuse)
    monkeypatch.setattr(psycopg, 'connect', refuse)


# ── liveness ─────────────────────────────────────────────────────────────────────────────────────────────

def test_liveness_runs_before_every_other_middleware():
    assert settings.MIDDLEWARE[0] == 'plat_pursuit.health.HealthCheckMiddleware'


@pytest.mark.parametrize('extra', [
    {},
    {'secure': True},
    ON_ANY_HOST,
    {'HTTP_COOKIE': 'sessionid=abcdefghijklmnopqrstuvwxyz123456'},   # a session lookup is a query
])
def test_liveness_answers_without_any_dependency(client, settings, no_database_or_redis, extra):
    settings.SECURE_SSL_REDIRECT = True   # as in production: plain HTTP would otherwise get a 301
    response = client.get('/healthz/', **extra)
    assert response.status_code == 200 and response.content == b'ok'
    assert 'no-store' in response['Cache-Control']


def test_liveness_answers_on_beta(client, settings, no_database_or_redis):
    """The beta gate sends every anonymous visitor to the login page; the probe never reaches it."""
    settings.IS_BETA = True
    assert client.get('/healthz/').status_code == 200


@pytest.mark.django_db
def test_only_the_exact_path_is_answered_early(client, settings):
    """`/healthz/x` or `/healthz` is an ordinary request, with every check that comes with one."""
    settings.SECURE_SSL_REDIRECT = True
    assert client.get('/healthz/x', **ON_ANY_HOST).status_code == 400   # the host check still applies


# ── readiness ────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.django_db
def test_ready_when_postgres_and_redis_answer(client):
    """The real test database and the real test Redis, through the whole stack."""
    response = client.get('/readyz/')
    assert response.status_code == 200 and response.content == b'ok'
    assert 'no-store' in response['Cache-Control']


def test_not_ready_names_what_is_down(client, monkeypatch, settings):
    """Real connection failures (nothing listens on port 1), through the whole stack, with no database
    access allowed to the request itself: the middleware must not need the database either, even for a
    visitor with a session cookie (sessions live in the database)."""
    database = connections['default'].settings_dict
    monkeypatch.setitem(database, 'HOST', '127.0.0.1')
    monkeypatch.setitem(database, 'PORT', '1')
    settings.REDIS_URL = 'redis://127.0.0.1:1/0'
    client.cookies[settings.SESSION_COOKIE_NAME] = 'a' * 32
    started = time.monotonic()
    response = client.get('/readyz/')
    assert response.status_code == 503
    assert response.content == b'unavailable: database, redis'
    assert 'no-store' in response['Cache-Control']
    assert time.monotonic() - started < 2 * health.CHECK_TIMEOUT_SECONDS + 2


@pytest.fixture
def stalled_port():
    """A local port that accepts connections and never answers: a dependency that hangs."""
    server = socket.socket()
    server.bind(('127.0.0.1', 0))
    server.listen(16)
    held = []

    def accept():
        try:
            while True:
                held.append(server.accept()[0])
        except OSError:
            pass   # closed at teardown
    threading.Thread(target=accept, daemon=True).start()
    yield server.getsockname()[1]
    server.close()
    for conn in held:
        conn.close()


def test_hanging_dependencies_are_bounded(client, monkeypatch, settings, stalled_port):
    """Both accept the connection and then say nothing: the limits on waiting for an answer end it."""
    database = connections['default'].settings_dict
    monkeypatch.setitem(database, 'HOST', '127.0.0.1')
    monkeypatch.setitem(database, 'PORT', str(stalled_port))
    settings.REDIS_URL = f'redis://127.0.0.1:{stalled_port}/0'
    client.cookies[settings.SESSION_COOKIE_NAME] = 'a' * 32
    started = time.monotonic()
    response = client.get('/readyz/')
    assert response.status_code == 503 and response.content == b'unavailable: database, redis'
    assert time.monotonic() - started < 2 * health.CHECK_TIMEOUT_SECONDS + 2


def test_readiness_never_looks_up_the_visitor(client, settings, no_database_or_redis):
    """A session cookie would mean a database query before the check, on Django's own (long) limits."""
    client.cookies[settings.SESSION_COOKIE_NAME] = 'a' * 32
    response = client.get('/readyz/')
    assert response.status_code == 503
    assert settings.SESSION_COOKIE_NAME not in response.cookies


def test_concurrent_probes_share_one_check(monkeypatch):
    """Probes that arrive together wait for the one running check and share its answer."""
    calls = []

    def slow_database():
        calls.append(1)
        time.sleep(0.3)
        raise OSError('down')
    monkeypatch.setattr(health, 'CHECKS', (('database', slow_database),))
    answers = []
    probes = [threading.Thread(target=lambda: answers.append(health.failing_dependencies())) for _ in range(10)]
    for probe in probes:
        probe.start()
    for probe in probes:
        probe.join(timeout=10)
    assert len(calls) == 1
    assert answers == [('database',)] * 10


@pytest.mark.django_db
@pytest.mark.parametrize('down, body', [('database', b'unavailable: database'), ('redis', b'unavailable: redis')])
def test_one_dependency_down(client, monkeypatch, down, body):
    def fail():
        raise OSError('down')
    monkeypatch.setattr(health, 'CHECKS', tuple((name, fail if name == down else check)
                                                for name, check in health.CHECKS))
    response = client.get('/readyz/')
    assert response.status_code == 503 and response.content == body


def test_each_dependency_gets_a_short_limit(monkeypatch, settings):
    """Django's own settings would wait 10 s for the database. Readiness passes its own limits."""
    seen = {}

    def fake_connect(**params):
        seen['database'] = params
        raise psycopg.OperationalError('down')

    class FakeRedis:
        def __init__(self, **params):
            seen['redis'] = params

        def ping(self):
            raise redis.ConnectionError('down')

        def close(self):
            seen['closed'] = True

    monkeypatch.setattr(psycopg, 'connect', fake_connect)
    monkeypatch.setattr(redis.Redis, 'from_url', classmethod(lambda cls, url, **params: FakeRedis(**params)))
    assert health.failing_dependencies() == ('database', 'redis')
    assert seen['database']['connect_timeout'] == health.CHECK_TIMEOUT_SECONDS
    assert f'statement_timeout={health.CHECK_TIMEOUT_SECONDS * 1000}' in seen['database']['options']
    assert seen['database']['tcp_user_timeout'] == health.CHECK_TIMEOUT_SECONDS * 1000
    assert seen['redis']['socket_connect_timeout'] == health.CHECK_TIMEOUT_SECONDS
    assert seen['redis']['socket_timeout'] == health.CHECK_TIMEOUT_SECONDS
    assert seen['redis']['retry'].get_retries() == 0, 'redis-py would otherwise try three times'
    assert seen['closed'], 'the Redis connection is closed after the check'


def test_checks_run_at_most_once_per_interval(monkeypatch):
    """/readyz/ is public: without this, every request would open a database connection."""
    calls = []
    monkeypatch.setattr(health, 'CHECKS', (('database', lambda: calls.append(1)),))
    clock = [1000.0]
    monkeypatch.setattr(health, 'monotonic', lambda: clock[0])
    for _ in range(5):
        health.failing_dependencies()
    assert len(calls) == 1
    clock[0] += health.RESULT_TTL_SECONDS
    health.failing_dependencies()
    assert len(calls) == 2


def test_a_remembered_failure_is_reported_until_rechecked(monkeypatch):
    state = {'up': False}

    def database():
        if not state['up']:
            raise OSError('down')
    monkeypatch.setattr(health, 'CHECKS', (('database', database),))
    clock = [1000.0]
    monkeypatch.setattr(health, 'monotonic', lambda: clock[0])
    assert health.failing_dependencies() == ('database',)
    state['up'] = True
    assert health.failing_dependencies() == ('database',)
    clock[0] += health.RESULT_TTL_SECONDS
    assert health.failing_dependencies() == ()


def test_readiness_only_reads(client):
    assert client.post('/readyz/').status_code == 405


def test_readiness_is_not_opened_on_beta(client, settings):
    """No weakening of the beta gate: readiness is for production's monitor only."""
    settings.IS_BETA = True
    response = client.get('/readyz/')
    assert response.status_code == 302 and '/accounts/login/' in response['Location']
