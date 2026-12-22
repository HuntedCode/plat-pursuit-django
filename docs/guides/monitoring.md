# Monitoring: Liveness and Readiness

Two plain endpoints tell machines whether the site is healthy. They answer different questions, so they are watched by different things: Render asks `/healthz/` whether a process is alive (and restarts it if not), and an outside uptime monitor asks `/readyz/` whether the site can actually serve (and alerts a person if not).

## Architecture Overview

| | `/healthz/` (liveness) | `/readyz/` (readiness) |
|---|---|---|
| Question | Can this process answer? | Can the site serve right now? |
| Checks | Nothing: if Python answers, it is alive | PostgreSQL (`SELECT 1`) and Redis (`PING`) |
| Answered by | `HealthCheckMiddleware`, first in `MIDDLEWARE` | The `readiness` view, through the full middleware stack, without the visitor's cookies |
| Watched by | Render's health check | The uptime monitor |
| On failure | Render stops routing to the instance after 15 s and restarts it after 60 s | Someone is alerted. Nothing restarts |
| Answers | `200 ok` | `200 ok`, or `503 unavailable: database, redis` (only the names) |

**Why liveness skips the middleware.** Everything after `HealthCheckMiddleware` can fail while the process is fine: the host check (Render's probe may not use our host name, which gives a 400 and a logged error), the HTTPS redirect (the probe may come over plain HTTP, which gives a 301), and the session lookup (a database query). A health check that failed for any of those would have Render restart healthy instances.

**Why readiness opens its own connections.** Django's database settings wait up to 10 s to connect, and the cache is set to ignore Redis errors (`IGNORE_EXCEPTIONS`), so asking through them either takes too long or hides the outage. Readiness connects directly with a 2 s limit on each step (`CHECK_TIMEOUT_SECONDS`: connecting, and waiting for the answer, including on a stalled network), no retries, and closes the connections straight away. Looking up the host name has no limit of its own, so a slow DNS answer can stretch a check.

**Why readiness drops the visitor's cookies.** Sessions live in the database, so a request with a session cookie makes the session and user lookups query it before the view runs. During an outage those wait on Django's own limits (10 s for each attempt, several attempts per request), not readiness's, and the request ends in a 500 instead of a 503. `HealthCheckMiddleware` clears the cookies on `/readyz/`, so the check never depends on who asked. The monitor sends none anyway; this keeps a probe from anyone else bounded too.

**Why the answer is remembered for 5 s.** `/readyz/` is public. Each process checks at most once per `RESULT_TTL_SECONDS`, one check at a time, and requests in between get the last answer, so the endpoint cannot be used to open many database connections.

Neither endpoint is cached by browsers or Cloudflare (`Cache-Control: no-store`). `/readyz/` accepts GET and HEAD only; `/healthz/` answers any method, since it does no work.

## File Map

| File | Purpose |
|------|---------|
| `plat_pursuit/health.py` | `HealthCheckMiddleware` (answers liveness, clears readiness's cookies), the two checks, the remembered result, the `readiness` view |
| `plat_pursuit/settings.py` | `HealthCheckMiddleware` first in `MIDDLEWARE`; `REDIS_URL` setting (what readiness pings) |
| `plat_pursuit/urls.py` | `readyz/` route |
| `tests/engine/test_health.py` | Liveness under every middleware hazard; readiness with real, unreachable, hanging and failing dependencies (with a session cookie), its limits, the remembered result, concurrent probes, the beta gate |

## Key Flows

### Setting up (after the change is deployed)

Each step is a production change for the founder; nothing here happens on deploy.

1. **Record the current health check path** of each Render service (web and beta) before changing anything. This is the rollback value.
2. **Render web service**: set Health Check Path to `/healthz/`. Beta already uses `/healthz/`.
3. **Uptime monitor**: one monitor on `https://platpursuit.com/` (the page people see) and one on `https://platpursuit.com/readyz/` (the dependencies), alerting by email and in the private technical Discord channel.
4. **Send a test alert** and confirm both routes receive it.
5. **Check Cloudflare** does not challenge the monitor (Bot Fight Mode can answer a monitor with a challenge page, which looks like an outage).

### Rolling back

| What | How |
|------|-----|
| Render health check misbehaves | Set the path back to the value recorded in step 1 (or clear it). Saving the path starts a redeploy |
| Monitor is noisy | Pause the monitor in the monitor's dashboard |
| The code itself | Revert the PR. `/healthz/` then exists only on beta again (the beta gate used to answer it), so set the web service's path back first |

## Log Levels

An ERROR line means a person should look. Error tracking (planned) turns each one into an alert-worthy event, so a level is a claim about significance, never a way to save quota.

| Level | Use for | Examples |
|---|---|---|
| ERROR / `logger.exception` | A genuine failure, exhausted retries, an operation left incomplete, a security or data-integrity concern | A webhook dropped after five tries; a payment event that could not be applied; a sync step that failed |
| WARNING | A condition the code expects and handles, with nothing left for a person to do | A job for a profile deleted while it was queued; one retry of several; a fallback that still did the work; invalid input answered with a 400 |
| INFO | Normal progress | A sync finished; a fallback region tried |

When a handled condition carries a traceback worth keeping, log it with `logger.warning(..., exc_info=True)` rather than `logger.exception`. A fallback that leaves the work undone or degraded (for example IGDB matching run before the trophy groups it relies on) is still an ERROR. `tests/engine/test_error_levels.py` pins the conditions moved to WARNING in C1 PR 2A, and several of the real failures beside them that stay ERROR.

## Gotchas and Pitfalls

- **Never point Render's health check at `/readyz/`.** A database outage would fail it on every instance, and Render would restart all of them over and over, which fixes nothing and makes recovery slower.
- **`HealthCheckMiddleware` must stay first in `MIDDLEWARE`.** `test_health.py` checks it. Anything placed before it (host check, SSL redirect, a middleware that queries the database) brings back the restarts described above.
- **Liveness proves very little on purpose.** It checks no dependency, so a database outage alone does not fail it, and that is correct: a restart would not help. The outage shows on `/readyz/`.
- **But liveness needs a free worker.** The web service runs sync gunicorn workers, one request each. During a database outage every page request holds its worker for up to Django's 10 s connection wait, so the probe can queue behind them and miss Render's limit, and Render may restart instances that are only waiting. If restarts follow outages, the fix is a shorter database connect timeout for the web service or threaded workers, not a change to the probe.
- **Each gunicorn worker remembers its own result.** Two requests a second apart can reach different workers and get different answers during a change. The monitor checks every few minutes, so this does not matter.
- **On beta, `/readyz/` is behind the staff gate** (it redirects to sign-in). Monitor production only.
- **The 503 body names the failing dependency and nothing more.** Do not add error text: it could carry a host name or credentials from a connection string.
- **A Redis outage is otherwise quiet.** The cache ignores Redis errors, so pages still load (slowly, each cache call waiting for its timeout). `/readyz/` is what reports it.

## Related Docs

- [Staging / Beta](staging.md): the beta service and its gate
- [Settings Overview](../reference/settings-overview.md): `REDIS_URL`, `CACHES`, `LOGGING`
- [Security](security.md): log privacy, which the monitoring work also covers
