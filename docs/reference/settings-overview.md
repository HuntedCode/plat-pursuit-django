# Settings Overview

Key Django settings, third-party integrations, and constants files used across PlatPursuit. For environment variable setup, see [Local Setup](../guides/local-setup.md).

## Django Settings (`plat_pursuit/settings.py`)

### Key Configuration

| Setting | Value | Notes |
|---------|-------|-------|
| `DJANGO_SETTINGS_MODULE` | `plat_pursuit.settings` | Single settings file (no dev/prod split) |
| `DEBUG` | Env var | Controls email backend, error display, payment completion flow |
| `DATABASES` | PostgreSQL 15 | `DATABASE_URL` takes priority over individual `DB_*` vars |
| `DB_STATEMENT_TIMEOUT_MS` | `60000` default | **Per-service.** Must sit BELOW the gunicorn worker timeout on the web service (set `15000` there). See [Per-process DB timeouts](#per-process-db-timeouts) |
| `DB_LOCK_TIMEOUT_MS` | `30000` default | Postgres `lock_timeout`, same per-service mechanism |
| `CACHES` | `django-redis` | Single cache backend at `REDIS_URL` |
| `REDIS_URL` | Env var, default `redis://localhost:6379/1` | Also a setting, so `/readyz/` pings the same Redis the cache uses (`settings_test.py` points it at test db 15). See [Monitoring](../guides/monitoring.md) |
| `EMAIL_BACKEND` | SendGrid (prod) / Console (debug) | `django-sendgrid-v5` in production |
| `LOGGING` | Root handler at WARNING, our apps at INFO | One `console` handler (stdout) on the root. Our top-level logger names opt into INFO and propagate to it; third-party libraries inherit WARNING. Its formatter, `RedactingFormatter`, hides email addresses in every finished line (see [Security: Log Privacy](../guides/security.md#log-privacy)). See the logging gotcha below |
| `STATIC_FILES_STORAGE` | WhiteNoise | S3 via `django-storages` optional |
| `CHALLENGES_BETA_MEMBERS_ONLY` | Env var, default `False` (since the public release) | While on, only members can START a Challenge run; the hub, every run and the Hall of Fame stay public. See the beta switch under [Key Settings Gotchas](#key-settings-gotchas) |

### Third-Party Integrations

| Service | Config Vars | Package |
|---------|-------------|---------|
| Stripe | `STRIPE_MODE`, `STRIPE_*_PUBLISHABLE_KEY`, `STRIPE_*_SECRET_KEY`, `STRIPE_*_WEBHOOK_SECRET` | `stripe`, `dj-stripe` |
| PayPal | `PAYPAL_MODE`, `PAYPAL_*_CLIENT_ID`, `PAYPAL_*_CLIENT_SECRET`, `PAYPAL_*_WEBHOOK_ID` | Custom service |
| SendGrid | `SENDGRID_API_KEY` | `django-sendgrid-v5` |
| AWS S3 | `AWS_STORAGE_BUCKET_NAME`, `AWS_S3_ACCESS_KEY_ID`, `AWS_S3_SECRET_ACCESS_KEY` | `django-storages`, `boto3` |
| Discord | `BOT_API_URL`, `BOT_API_KEY`, `DISCORD_*_WEBHOOK_URL` (incl. `DISCORD_CONTRACTS_WEBHOOK_URL`, which falls back to `DISCORD_PLATINUM_WEBHOOK_URL`), `DISCORD_*_ROLE` | Custom service |
| CORS | `CORS_ALLOWED_ORIGINS` | `django-cors-headers` (no current consumer; see mobile-app.md) |

### Payment Mode Switching

Stripe and PayPal each have test/live modes controlled by `STRIPE_MODE` and `PAYPAL_MODE` env vars. Each mode has its own set of keys, secrets, and webhook IDs. The settings file selects the correct set based on the mode value.

### Nightly Membership Check

`AUDIT_REPORT_EMAIL` is who gets the membership report. `MEMBERSHIP_ENDINGS_ENABLED` (default off) lets the check end memberships whose paid time is over, see [Payment & Webhooks](../architecture/payment-webhooks.md#the-nightly-check). Both are read by the service that runs `nightly`.

### Per-process DB timeouts

`DB_STATEMENT_TIMEOUT_MS` / `DB_LOCK_TIMEOUT_MS` feed Postgres `statement_timeout` / `lock_timeout` through the connection `OPTIONS`. They are env vars rather than constants because the correct ceiling genuinely differs per process:

| Service | `DB_STATEMENT_TIMEOUT_MS` | Why |
|---------|--------------------------|-----|
| **web** | `15000` | Must abort BELOW the gunicorn worker timeout |
| **worker** | unset (60000 default) | Sync jobs legitimately run for minutes |
| **migrate / one-off commands** | unset (60000 default) | A large `CREATE INDEX` or a `recalc_earn_rates` chunk will exceed any web-appropriate ceiling |

**Why the web value must be lower than the gunicorn timeout.** It used to be a flat 60s against a 30s gunicorn timeout, so a slow query always killed the worker first. That failure mode is actively misleading: gunicorn `SIGABRT`s mid-render, so the traceback points at `sock.sendall` in the WSGI writer instead of at the query; the worker holds its full allocation until it dies (which under fan-out is what pushes the container into the OOM killer); and Postgres keeps executing a statement whose result nobody will ever read. Timing out in Postgres first converts all of that into a clean `QueryCanceled` naming the actual SQL. This was a contributing factor in the 2026-08-09 outage.

**Gotcha:** the default deliberately stays at the old 60000 so that only the service which explicitly sets the var changes behavior. If you add a new service, think about which column above it belongs in — inheriting the default is the safe choice for anything that is not serving web requests.

## Constants Files

### trophies/util_modules/constants.py

The primary constants file (~235 lines). Contains:

**Platform & Region**

| Constant | Value | Purpose |
|----------|-------|---------|
| `MODERN_PLATFORMS` | `['PS5', 'PS4']` | Platforms with title stats support |
| `ALL_PLATFORMS` | `['PS5', 'PS4', 'PS3', 'PSVITA', 'PSVR', 'PSVR2']` | Full platform list (PSVR2 added with the IGDB integration's VR-platform detection) |
| `REGIONS` | `['NA', 'EU', 'JP', 'AS', 'KR', 'CN']` | Region codes, in the display order `Game.region` is stored in |
| `PREFIX_REGIONS` | `{'UP': 'NA', 'EP': 'EU', 'JP': 'JP', 'HP': 'AS', 'KP': 'KR', 'CN': 'CN', ...}` | Content-id prefix to region. Only the fallback for a title ID no store sells: a prefix names the publishing account, not where it is sold. `KP` is Korea; `IP` names no region |
| `STOREFRONTS` | `[('US', 'en-US', 'NA'), ('GB', 'en-GB', 'EU'), ('JP', ...), ('HK', ...), ('KR', ...), ('CN', ...)]` | The stores the region walk asks, and the region each stands for |

**Badge XP**

| Constant | Value | Purpose |
|----------|-------|---------|
| `BRONZE_STAGE_XP` | 250 | XP per concept at Bronze tier |
| `SILVER_STAGE_XP` | 75 | XP per concept at Silver tier |
| `GOLD_STAGE_XP` | 250 | XP per concept at Gold tier |
| `PLAT_STAGE_XP` | 75 | XP per concept at Platinum tier |
| `BADGE_TIER_XP` | 3000 | XP for completing a full badge |

**Genre Challenge**

- `GENRE_CHALLENGE_GENRES`: 16 curated genres from PSN API data
- `GENRE_DISPLAY_NAMES`: Human-readable names for each genre
- `GENRE_MERGE_MAP`: Maps PSN API genres to curated keys (e.g., `SIMULATOR` to `SIMULATION`)
- `GENRE_CHALLENGE_SUBGENRES`: 32 curated subgenres for bonus tracker
- `SUBGENRE_MERGE_MAP`: Maps PSN API subgenres to curated keys

**Other**

- `TITLE_ID_BLACKLIST`: Games with known issues (excluded from sync)
- `SEARCH_ACCOUNT_IDS`: Special PSN accounts used for search/development
- `COMMUNITY_GUIDELINES`: 9-item list of community rules shown to users
- `BANNED_WORDS`: Managed through Django admin (database), template list only

### Key Settings Gotchas

- **Test/live mode isolation**: Stripe and PayPal keys are completely separate per mode. Mixing test keys with live webhook secrets will silently fail webhook verification.
- **DATABASE_URL priority**: If `DATABASE_URL` is set, individual `DB_*` vars are ignored. Cannot mix them.
- **Redis single instance**: Both Django cache and raw Redis (Token Keeper) use the same Redis instance but different databases/key prefixes.
- **Launch-welcome switches ship OFF**: `PP_LAUNCH_DATE` (ISO 8601; `2026-09-01T00:00:00+00:00`,
  or date-only `2026-09-01` meaning midnight UTC) unset means the
  1.0 greeting modal never renders and `send_launch_announcement` refuses to run; it defines
  "existing user" for both, so they can never disagree. A malformed value fails boot on purpose.
  `LAUNCH_ANNOUNCEMENT_SEND_ENABLED` (default False) gates the actual send: there is no
  service-level gate inside `EmailService`, so that flag IS the gate for the only user-facing
  blast the site sends. Both are deploy-checklist items. `PP_LAUNCH_DATE` parses at
  settings-import time, so a malformed value fails boot on EVERY service, not just the
  greeting: validate the string before pasting it into the environment.
- **Challenges beta switch**: `CHALLENGES_BETA_MEMBERS_ONLY` defaults off since the public release (the
  deploy that flipped the default WAS the release, so it landed with its What's New entry). Only exactly
  `True` turns the members-first gate on; the parse is `== 'True'`, so any other value (`true`, `1`, `yes`)
  leaves creation open to everyone. The flag also picks the Challenges system intro's version (`beta` or
  `live`); turning the beta off shows the live intro once to everyone who saw the beta one.
- **A logger missing from `LOGGING` drops its INFO lines**: a name not under one of the listed
  top-level names (`core`, `trophies`, `psn_api`, ...) inherits the root's WARNING, so its `logger.info`
  never reaches the server logs. Until 2026-10 the root had no handler at all, and `core.*`,
  `trophies.*` and `notifications.*` INFO (including EmailService's "Email sent successfully") were
  silently lost. When adding an app or a new `getLogger('name')`, add its top-level name to the tuple
  in `LOGGING['loggers']`; `tests/test_logging_config.py` scans the source and fails if you forget.
  For whether an email actually went out, the `EmailLog` table (Django admin) and the SendGrid
  Activity Feed are still the authoritative records, not the logs.
- **CORS has no current consumer**: it existed for the React Native Expo dev server, and the mobile API was removed in 2026-08 (see [Mobile App](../guides/mobile-app.md)). The web app is same-origin. Left configured because it is inert without `CORS_ALLOWED_ORIGINS` set, and a mobile rebuild will want it back.

## Related Docs

- [Local Setup](../guides/local-setup.md): Full environment variable reference
- [Payment Webhooks](../architecture/payment-webhooks.md): Stripe/PayPal mode configuration
- [Gamification](../architecture/gamification.md): Badge XP constants usage
- [Challenge Systems](../features/challenge-systems.md): Genre/subgenre constants usage
