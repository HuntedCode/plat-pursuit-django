# Testing Guide

> How we test PlatPursuit. The test suite is the gate between a bug and production. This guide covers the harness, how to run tests, our conventions, and the priority order for growing coverage.

## Why this exists

Until June 2026 there was no automated testing: code reached production with only a human reading the diff as a safety check. As part of the gamification rebuild we are introducing **end-to-end testing as a standing part of the workflow** — write tests as we build, and never let a change reach `main` (and therefore Render/prod) without the suite passing.

We are growing coverage **spine-first**: the highest-coupling, highest-risk engine code (where a regression silently corrupts real user data) gets tested before the leaves.

## The stack

| Tool | Role |
|---|---|
| `pytest` + `pytest-django` | Test runner + Django integration |
| `factory-boy` | One-line valid model fixtures (`tests/factories.py`) |
| `fakeredis` | In-memory Redis for the raw redis client |
| `responses` | Mock outbound HTTP (PSN / IGDB / Discord) at the boundary |
| `freezegun` | Freeze time for date-sensitive logic |

Config lives in `pyproject.toml` under `[tool.pytest.ini_options]`. Test-only
deps live in `requirements-dev.txt` (kept **out** of the prod Docker image).

## Setup

```bash
# one-time: install test deps into your venv
pip install -r requirements-dev.txt

# start the disposable test Postgres (5544, separate from dev):
docker compose -f docker-compose.test.yml up -d
# a local redis on 6379 (required by any test that uses the database; a run
# without it stops at once with a message saying so)
docker compose up -d redis

# run the suite (zero config: settings_test defaults to localhost:5544)
pytest
```

Tests run against **Postgres, not SQLite** — the engine relies on Postgres-specific
behavior (DB-side aggregation for whale profiles, JSON fields, statement timeouts),
so SQLite would give false confidence. Django creates and tears down a throwaway
`test_plat_pursuit_dev` database inside the `db-test` container automatically.

**Why a separate `db-test` service (not the dev `db`)?** Tests must never touch
your dev data or a remote DB. `settings_test.py` ignores `.env`'s `DATABASE_URL`
(which points at host `db`, only resolvable inside Docker) and instead targets a
dedicated Postgres on port **5544** whose data lives in tmpfs (RAM) and is wiped
on stop. Override any of `TEST_DB_{NAME,USER,PASSWORD,HOST,PORT}` to point
elsewhere (CI sets these for its own Postgres service).

## Running

```bash
pytest -n 12                # whole suite, in parallel (~2 min locally; ~12 min serial)
pytest                      # whole suite, one process
pytest tests/               # just the cross-cutting harness/spine tests
pytest trophies/            # one app
pytest -k absorb            # tests matching a keyword
pytest path/to/test_x.py::test_name   # a single test
pytest --create-db          # force a fresh test DB (default reuses it for speed)
```

**If you ever run the whole suite, run it in parallel** (`pytest-xdist`, in `requirements-dev.txt`). Day to
day you should not need to: CI runs it (see "Run what you changed" below). The suite is ~7,500 tests at
~0.1s each, nearly all database setup, so it is bound by running one at a time, not by any slow test. Each worker
gets its own test database (pytest-django names them per worker) and the Django cache is in-memory per process,
so workers share nothing. 12 workers is the local sweet spot: past that the Postgres container is the bottleneck,
and a worker number with no reused database pays to build one. Leave `-n` off for a single file or test, where
starting workers costs more than it saves.

**CI builds the test database once and copies it per worker** (the "Build the test database once" step, then
`pytest -n 4`). On a fresh runner each worker otherwise ran every migration itself, all at once on four cores: the
first parallel run spent 4m05s building databases and only 3m40s testing. `createdb -T` copies the migrated
database in seconds, and `--reuse-db` makes the workers use the copies. Keep the copy count and `-n` equal.

### Run what you changed, not everything

The full suite is around **seven minutes**. Running it after every edit is the single easiest way to
spend an afternoon re-proving code nobody touched, and it buys no confidence that the targeted run
did not already give.

**Default:** the test files covering what changed, plus `python manage.py check`. That is enough to
commit on, and enough to push and open a PR on.

**The full suite is CI's job, not a local step (owner, 2026-11-06).** The [CI gate](#the-ci-gate) runs
the whole suite on every push and blocks the merge while it is red, so that is the "full suite passes
before merge" check. Do not run `pytest` over everything locally while building, and not as a
pre-PR step either: it ties up the machine for minutes and proves nothing CI will not prove anyway.
If CI goes red, run the failing files locally to fix them.

**What changes with BREADTH is how wide the targeted run is, not whether it becomes the full suite.**
A change to shared infrastructure (`static/js/utils.js`, a service many pages read, `urls.py`,
`settings.py`, a model, a migration) needs the test files for every area that reads it, found with
`grep -rl "<symbol>" tests/`. Risk is not the trigger: a change that *feels* dangerous but touches one
file still only needs its own tests.

Targeted also means **the files covering what changed, not just the file you wrote**. File-wide
guards (a stylesheet's type floor, every template class reaching the bundle, a subnav's exact
membership) live in other test files and read what you touched; `grep -rl "<the file you changed>"
tests/` finds them in seconds.

The same applies to subagents: an audit agent should be told to run targeted files, never the
whole suite.

## Conventions

- **Location.** Cross-cutting / engine tests go in the top-level `tests/` package.
  App-specific tests go in that app's `tests/` package (e.g. `trophies/tests/`).
  CI runs a bare `pytest`, which collects only the `testpaths` in `pyproject.toml`, so **a new app
  must be added there**. `tests/engine/test_test_discovery.py` fails, naming the file, on any test
  module those paths do not reach (an unlisted folder, or one under `norecursedirs`).
- **Settings.** `plat_pursuit/settings_test.py` inherits prod settings, then
  neutralizes external I/O (locmem cache + email, dummy Stripe key, no HTTPS
  redirect, fast password hasher). Add new neutralizations there, not in tests.
- **DB access.** Mark any test that touches the DB with `@pytest.mark.django_db`.
- **Fixtures.** Prefer the factories (`tests/factories.py`) over hand-built rows.
  Shared fixtures live in the root `conftest.py` (`user`, `profile`, `fake_redis`).
- **External boundaries — never hit the network.** Mock PSN/IGDB/Discord HTTP with
  `responses`, Redis with the `fake_redis` fixture, time with `freezegun`. A test
  that makes a real outbound call is a bug in the test.
- **One behavior per test.** Name it after the behavior (`test_absorb_repoints_ctg_not_just_concept`).

## Coverage priority (spine-first)

Grow the suite outward from the coupling spine identified in the
[system inventory](../design/rebuild/system-inventory.md):

1. `Concept.absorb()` — data migration on concept reassignment (highest blast radius)
2. Sync pipeline (`token_keeper` / `psn_api_service`) — completion detection
3. Badge evaluation (`badge_engine` / `badge_apply`) — gating vs satisfaction, bundles, per-edition scope
4. Badge XP + standings (`badge_xp`) — `recompute_standing` replaces a series' standing wholesale
5. IGDB matching (`igdb_service`) — the 10-strategy pipeline + enrichment
6. Leaderboards (`badge_leaderboards`) — rank must equal position on every board

### Regression tests from hard-won bugs

Each documented past bug becomes a permanent "this must never come back" test.
Seed targets (from the project memory + CLAUDE.md):

- ✅ `absorb()` CTG-cascade trap — Review/UserConceptRating must re-point
  `concept_trophy_group` (not just `concept`) and dedup on `trophy_group_id`.
  *(Covered: `tests/engine/test_concept_absorb.py`.)*
- Re-anchor enrichment merge — enrichment must drop (not stack) when the target
  keeps its own IGDBMatch.
- Anchored-concept undo on sync — `add_concept` must respect
  `anchor_migration_completed_at`.
- Whale-OOM — per-profile aggregates must run in the DB, not Python iteration.
- Franchise namespace collapse — `(igdb_id, source_type)` uniqueness.

## Clean slate (legacy tests removed)

The handful of tests that existed before this harness had **rotted** — never run,
so the models/constants they referenced had moved on (removed `TIER_XP_MAP`,
removed `MonthlyRecap` fields, comment-create paths deleted). Rather than rehab
tests of unknown vintage, they were **deleted** (2026-06-07) so the trustworthy
suite is exclusively what we author going forward. That rot is exactly the decay
the gate now prevents.

## The CI gate

Once the spine suite is green, a GitHub Actions workflow (`.github/workflows/tests.yml`)
runs the suite on every push / pull request against a Postgres + Redis service.
A branch-protection rule then blocks merging into `main` while the check is red.
Because Render deploys from `main`, a failing test cannot reach production. *(This
gate is wired after the first spine tests exist — a gate over zero tests is moot.)*

## Gotchas and Pitfalls

- **Every test starts with an empty Django cache** (`_cache_starts_empty`, root `conftest.py`). The test cache is
  in-memory per process and used to leak between tests: site-wide values a render caches (the live group badges,
  the current art-reveal event, the milestone rarity denominator) were filled by whichever test ran first, so
  query-count tests and cache-reading tests passed or failed depending on order. Parallel and shuffled runs exposed
  four (2026-10-10). If a test needs a cached value, it sets it itself.
- **Comparing two renders' query counts? Use `cold_capture()`** (`tests/query_counting.py`) instead of
  `CaptureQueriesContext`. It empties the cache before counting, so both renders start cold. Plain capture compares
  a cold first render (which pays to fill the caches) with a warm second one and reports a difference that has
  nothing to do with what the test measures.
- **Order independence is checkable.** `pip install pytest-randomly`, then
  `pytest -n 12 -p randomly --randomly-seed=<N>` with a few seeds. It is not a project dependency (installed, it
  shuffles every run), so uninstall it afterwards.

- **The rate limiter's clock is pinned for every test** (`_ratelimit_clock_is_fixed`, root `conftest.py`).
  `django_ratelimit` counts in fixed windows on `int(time.time())`, so a test that spent a minute's budget used
  to flake when its requests straddled a boundary. Only the limiter's own `time` reference is swapped, so every
  other clock still runs. No per-test fixture is needed for a new rate-limit test.

- **Postgres required.** A connection error on first run usually means
  `docker compose -f docker-compose.test.yml up -d` wasn't run. A "password authentication failed"
  against the dev `db` (5432) means that container's persisted volume drifted
  from the compose default — another reason tests use the disposable `db-test`.
- **`--reuse-db` staleness.** The test DB is reused for speed. After a new
  migration, run `pytest --create-db` once so the schema rebuilds.
- **Committed (transactional) tests must ask for the restore, and the suite enforces it.** A test that commits for
  real (`django_db(transaction=True)`, `transactional_db`, `live_server`, or a `TransactionTestCase` class) is
  cleaned up by FLUSHING every table. Data migrations only run when the test DB is created, so on its own that
  flush left catalog rows they seeded (the 25 Jobs from `0247_seed_jobs`, notification templates, ...) gone for
  every later test and, with `--reuse-db`, every later RUN. That gutted the Job catalog in 2026-08: every
  contract-claim test silently banked 0 XP. Now:
  - mark a committing test `@pytest.mark.django_db(transaction=True, serialized_rollback=True)`. The root conftest
    refuses to collect one without `serialized_rollback` (`tests/committed_db.py`);
  - with it, the migrated snapshot is restored right AFTER the flush (a conftest patch; Django alone restores it
    only at the start of the next committing test), so the database ends each one as it began.
    `tests/engine/test_committed_db.py` proves it by running a committing test inside another and comparing the
    whole serialized database. The snapshot holds datetimes to the millisecond (Django's serializer), so restored
    seeded timestamps lose their sub-millisecond digits, and a value like `04.000Z` comes back spelled `04Z`: compare
    serialized databases through that test's `_as_restored`, never as raw strings;
  - `conftest.py`'s `django_db_setup` wrapper still re-seeds an empty Job catalog (and retakes the snapshot) for a
    DB damaged before this; `pytest --create-db` is the general repair.
- **Concurrency tests use `tests/concurrency.py`.** Two connections only see each other's work, and wait on each
  other's locks, outside the per-test transaction, so these are committed tests. `concurrency.start(fn, name)` runs
  `fn` on its own thread and connection with `lock_timeout` 5s and `statement_timeout` 10s; `wait_until_blocked()`
  waits on what Postgres reports (`pg_blocking_pids`), never a sleep; `finish()` joins with a deadline and
  terminates a hung backend. `tests/engine/test_concept_merge_races.py` is the pattern: pause the code under test at
  a seam once it holds its locks, start the writer, wait until it is blocked, release.
- **Never import `trophies.token_keeper` in a test.** Importing it starts a live worker in the test process, with
  whatever PSN credentials the environment holds. Two management commands import it at the top, so a test can reach it
  by accident. `tests/worker_import_guard.py`, installed by the root `conftest.py`, refuses the import and fails the
  test that tried, even if the code swallowed the error. To test a worker method, compile it from source with
  `tests/worker_source.py`: it runs for real, with fakes for what it reaches.
- **PostgreSQL 18, matching production.** CI's service image and `docker-compose.test.yml` are both `postgres:18`
  (a test pins the major version), because lock, timeout and deferred-constraint behaviour is what the committed
  tests check. From 18 the image keeps its data under `/var/lib/postgresql/18/docker`, so the compose tmpfs is
  mounted on `/var/lib/postgresql`. After pulling this change, recreate the container
  (`docker compose -f docker-compose.test.yml up -d --force-recreate`) and run once with `--create-db`. The dev
  database (`docker-compose.yml`) is separate and unchanged.
- **Timing tests assert what the code guarantees, stamped where it happens.** The PSN limiter test
  (`test_the_limiter_paces_calls_as_psnawp_uses_it`) once stamped each call after `try_acquire`
  returned, so a thread descheduled between its grant and its stamp failed a correctly paced run
  about 1 time in 200. It now records each grant inside the bucket's successful `put` (under the
  limiter's lock) and checks the limiter's own slots plus "never granted before its slot", with no
  tolerance. Widening a threshold or adding a sleep would have hidden the cause and weakened the check.
- **Management commands named `test_*`.** Several Django commands are literally
  named `test_*.py` (e.g. `test_email_system`). They are NOT pytest tests; the
  `norecursedirs = [..., "*/management"]` rule keeps pytest from collecting them.
- **Raw Redis vs Django cache.** The Django cache is locmem in tests. The raw
  redis client (token_keeper / leaderboards) is pointed at `localhost` (DB index
  15) via a `REDIS_URL` override in `settings_test.py` — `.env` uses the
  Docker-internal `redis` host, which would hang on DNS timeouts locally. Run
  `docker compose up -d redis` so those writes succeed.
- **Redis is required for database tests, and a missing one is stopped up front.**
  Leaderboard writes are best-effort, so a down Redis does not fail them, it slows
  them: on Windows a connect to a closed local port retries for about two seconds
  per address instead of being refused, so every signal-driven write stalls. A
  2026-10 parallel run on a fresh Windows laptop crawled for over half an hour with
  idle workers and no error, and 28 Redis-dependent tests failed anyway. The
  `_redis_preflight` fixture in `conftest.py` (`tests/redis_preflight.py`) now PINGs
  the test Redis before the test DB is created or migrated, with no connect retries,
  and stops the session within a couple of seconds with a message naming the URL
  (password masked) and `docker compose up -d redis`. Only the `django_db_setup`
  wrapper requests it, so the DB-free suites still run with no services at all.
