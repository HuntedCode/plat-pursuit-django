"""Liveness and readiness: two different questions, so two endpoints.

LIVENESS (`/healthz/`) asks "can this process answer?". It is Render's health check path, and Render
stops routing to an instance that fails it for 15 seconds and restarts it after 60. So it must not
depend on anything a restart cannot fix: no database, no Redis, no session, no template. It is answered
by `HealthCheckMiddleware`, FIRST in settings.MIDDLEWARE, because everything after it can fail without
the process being unwell: the host check (Render's probe may not use our host name), the HTTPS
redirect (the probe may be plain HTTP), and the session lookup (a database query).

READINESS (`/readyz/`) asks "can the site serve right now?": it checks PostgreSQL and Redis. Only the
outside uptime monitor calls it, and a monitor alerts; it never restarts anything. Pointing Render at
it would turn a database outage into every healthy instance being restarted, over and over.

docs/guides/monitoring.md has the setup, the rollback, and the gotchas.
"""
import threading
from time import monotonic

import psycopg
import redis
from django.conf import settings
from django.db import connections
from django.http import HttpResponse
from django.utils.cache import add_never_cache_headers
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from redis.backoff import NoBackoff
from redis.retry import Retry

LIVENESS_PATH = '/healthz/'
READINESS_PATH = '/readyz/'

#: The limit on each step of a check: connecting, and waiting for the answer. Django's own settings would
#: wait 10 s for the database, and the cache hides a Redis outage entirely (IGNORE_EXCEPTIONS), which is
#: why readiness opens its own connections. Looking up the host name has no limit of its own (neither
#: library offers one), so a slow lookup can stretch a check past it.
CHECK_TIMEOUT_SECONDS = 2

#: Bounds connection use: each process checks at most once per this many seconds, one check at a time,
#: and callers in between get the last answer. /readyz/ is public, so without it every request would
#: open a database connection.
RESULT_TTL_SECONDS = 5


class HealthCheckMiddleware:
    """The early part of both health checks. Must stay first in settings.MIDDLEWARE.

    Liveness is answered here, before anything that could fail. Readiness goes on through the whole stack,
    but without the visitor's cookies: a session cookie would make the session and user lookups query the
    database before the check runs, and during an outage those wait on Django's own limits (10 s for each
    attempt), not on readiness's. The check needs no visitor, so it never sees one.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path_info == LIVENESS_PATH:
            response = HttpResponse('ok', content_type='text/plain')
            add_never_cache_headers(response)
            return response
        if request.path_info == READINESS_PATH:
            request.COOKIES = {}
        return self.get_response(request)


def _database_answers():
    """A fresh connection with Django's own parameters (host, SSL, credentials), but short limits."""
    params = connections['default'].get_connection_params()
    params['connect_timeout'] = CHECK_TIMEOUT_SECONDS
    params['options'] = f'-c statement_timeout={CHECK_TIMEOUT_SECONDS * 1000}'
    params['tcp_user_timeout'] = CHECK_TIMEOUT_SECONDS * 1000   # a stalled network, which the server cannot time
    with psycopg.connect(**params) as conn:
        conn.execute('SELECT 1')


def _redis_answers():
    """The site's Redis, asked directly. No retries: redis-py would otherwise try three times."""
    client = redis.Redis.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=CHECK_TIMEOUT_SECONDS,
        socket_timeout=CHECK_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),
    )
    try:
        client.ping()
    finally:
        client.close()


CHECKS = (('database', _database_answers), ('redis', _redis_answers))

_lock = threading.Lock()
_last = {'at': None, 'failing': ()}


def failing_dependencies():
    """The names of the dependencies that do not answer, at most RESULT_TTL_SECONDS old."""
    with _lock:
        now = monotonic()
        if _last['at'] is None or now - _last['at'] >= RESULT_TTL_SECONDS:
            failing = []
            for name, check in CHECKS:
                try:
                    check()
                except Exception:   # noqa: BLE001 -- any failure means "not ready"; the reason is not shown
                    failing.append(name)
            _last.update(at=monotonic(), failing=tuple(failing))
        return _last['failing']


@require_safe
@never_cache
def readiness(request):
    """200 when PostgreSQL and Redis both answer, 503 naming the ones that do not. Nothing else is said."""
    failing = failing_dependencies()
    if failing:
        return HttpResponse(f"unavailable: {', '.join(failing)}", status=503, content_type='text/plain')
    return HttpResponse('ok', content_type='text/plain')
