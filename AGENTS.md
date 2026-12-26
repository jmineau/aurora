# AGENTS.md

Guidance for AI coding agents (and humans) working in this repository.

## Keep this file current

This document and [docs/roadmap.md](docs/roadmap.md) are the project's memory.
**As you work, update them** — it is part of finishing a task, not optional:

- Changed what a user or self-hoster sees (a setting, an endpoint, alert
  text, a dashboard feature, the model)? Update the page in `docs/` that
  describes it (the published site; see **Documentation site** below).
- Landed something on the roadmap? Check it off in
  [docs/roadmap.md](docs/roadmap.md) and note the commit/PR.
- Changed the architecture, a convention, a command, or the model's structure?
  Update the relevant section here so the next agent isn't working from a stale map.
- Discovered a new issue or limitation? Add it to the roadmap before you lose it.

Prefer a small doc edit in the same change over a "docs are out of date" comment.

## What this project is

An **aurora alert server**. It alerts subscribers when the chance of *seeing*
the aurora at their location is favourable, by **Twilio SMS** (the everyday
channel), **email** (SMTP, free), or to a **Garmin inReach** satellite messenger (for wilderness trips;
delivered free through Garmin's email-reply web form). The differentiator
versus existing tools (which mostly surface raw Kp or OVATION probability) is a
**composite visibility model**: it combines the NOAA/NASA OVATION Prime aurora
forecast with the atmospheric and geographic factors that determine whether a
human on the ground can actually see the aurora — clouds, aerosols, moon, light
pollution, terrain, and elevation.

The long-term goal is to be *better calibrated than the alternatives* by folding
in real ground-truth observations (see **Calibration**, below). Treat that as the
north star when making design decisions: prefer changes that make the model
measurable, calibratable, and honest about uncertainty over changes that just add
more hand-tuned factors.

## Domain context

The maintainer is an atmospheric scientist comfortable with geospatial/NWP data
(herbie, SynopticPy, xarray, etc.). Scientific correctness matters as much as code
quality. When touching the model, state your physical reasoning and cite the
assumption you are making. Don't silently "fix" a factor's math without explaining
the physics.

Key domain facts that the code must respect:

- **Aurora is emitted at ~100–400 km altitude.** That is why it is visible from
  hundreds of km away, low on the poleward horizon. At mid-latitudes you look
  *north* (N hemisphere) toward the oval, not overhead. **This is now modelled**
  (`geometry.py`): OVATION is sampled along a poleward profile and `f_ovation` uses
  the probability that clears the observer's (poleward) horizon, not the overhead
  value. Each poleward point is scaled by clear-air extinction on a low sight
  line (relative to 10°) before the best one above the terrain horizon is
  picked. Approximations remain (centred dipole, no limb brightening, green
  line only) — see docs/roadmap.md.
- **OVATION "aurora probability"** is the probability that auroral flux exceeds a
  threshold in a grid cell — i.e. *presence of aurora*, not *probability a person
  sees it*. It is the P(aurora present) term; the other factors are
  P(visible | present). `score.py` is written that way (`p_present`,
  `p_visible`).
- **Kp and OVATION are correlated** — OVATION is driven by the same solar-wind
  input. Multiplying both double-counts the geomagnetic driver. Flagged as
  `score.REDUNDANT_FACTORS`; the hand model keeps Kp at exponent 0.5 and the
  calibration fit can down-weight or drop it (see Calibration).
- **Clouds are not equally opaque.** Low and mid decks block the aurora; cirrus
  dims it. The cloud input is an *effective opaque cover* from a per-layer
  Beer-Lambert model, not total cover.
- **Water vapour does not absorb at the auroral lines.** `f_pwv` is a humidity
  proxy (haze, thin cloud). Keep its weight small; let the fit judge it.
- The system is currently a **nowcast**, not a forecast: it scores conditions
  *now* and only alerts when it is *currently* dark at the site. Lead time is
  therefore short. Any move toward "aurora forecast for tonight" is a real feature
  change, not a bug fix. The one exception is display-only: the dashboard's
  hourly outlook for a point (`tonight.py`, `/api/public/tonight`). It has no
  OVATION forecast to use, so it drives the backfill's Kp oval model
  (`space_weather.modeled_poleward_profile`) with NOAA's 3-hourly Kp forecast;
  everything after that is the normal `assemble` path. Alerts never use it.

## Repository layout

```
src/aurora/
  main.py          FastAPI app: endpoints + APScheduler check loop
  aurora.py        AuroraChecker – check() fetches all factors, assemble() scores
                   already-fetched ones (no I/O); both return CheckResult
  openmeteo.py     shared by every Open-Meteo caller: the rate limiter (get/pace, 500
                   coordinates a minute per host), HourlyCache (per-coordinate hourly
                   forecasts kept 1 h, fetched in batches of 100), client() with connect retries
  reach.py         "worth the drive": site grid, batched cloud/AOD, best_site()
  tonight.py       dashboard "tonight, hour by hour" at a point: NOAA Kp forecast through
                   the Kp oval model + hourly cloud/AOD forecast, scored via assemble(); no DB
  nearby.py        dashboard "best spots within 3 h": the reach lattice around a clicked
                   point; each cell is scored at its best viewpoint from the rasters
                   (lowest poleward horizon, then darkest); via assemble(); no DB; one
                   cloud coordinate per cell
  score.py         compute_score() = P(present) × P(visible|present); f_* conversions,
                   transmittances(), cloud layer transmission (effective_cloud_cover)
  geometry.py      viewing geometry: poleward projection, elevation angle, visible_aurora()
                   with low-elevation attenuation
  calibration.py   fit P(saw|conditions) from Observations; metrics; aurora-calibrate CLI
  backfill.py      reconstruct past conditions for logged sightings; aurora-import CLI
  space_weather.py archived-Kp auroral-oval model (historical OVATION proxy) for backfill
  config.py        pydantic-settings Settings (env-driven; factor weights live here)
  db.py            SQLAlchemy models: Subscription, AlertLog, Observation, ReachSite,
                   InReachConversation;
                   idempotent SQLite migrations in init_db (no Alembic)
  feedback.py      Record/link ground-truth Observations; parse Y/N replies
  geocoding.py     Nominatim geocoder with on-disk pickle cache; reverse_place()
  messages.py      pure: the compact alert texts, home and reach (<=160 chars, ASCII ∩ GSM-7)
  notify_base.py   the Notifier protocol + NotifierError
  notify.py        channel registry, TwilioSmsNotifier, deliver() (ERROR log + ntfy notice)
  email_channel.py EmailNotifier: SMTP send, collect-only without SMTP_HOST
  inreach.py       InReachNotifier: reply-link tokens, Garmin reply-page scrape, JSON POST
  sms.py           Twilio wrapper, inbound-webhook signature validation, STOP/START keywords
  inbox.py         IMAP poller: token → conversation; Y/N replies → Observations; else pairing
  grid.py          coarse visibility grid + oval summary for the map: batched, paced
                   Open-Meteo fetches, cached background build; scored by compute_score
  public_api.py    public read-only JSON (/api/public/*) + the dashboard page; NO db access
  admin.py         /admin + /api/admin/overview behind HTTP Basic auth; 404 unless ADMIN_PASSWORD
  static/          index.html, app.js, admin.html, admin.js, theme.js, style.css (no build step)
  factors/         one module per factor, each exposing fetch_*() -> *Result dataclass
    ovation.py       NOAA SWPC OVATION Prime grid (cached, interpolated)
    kp.py            NOAA SWPC 1-min planetary Kp, mean of the last 15 min
    kp_outlook.py    NOAA 3-hourly observed + predicted Kp (dashboard chart only)
    weather.py       Open-Meteo cloud layers at the overhead and poleward points + real PWV
                     (forecast and ERA5 archive: same variables)
    aod.py           CAMS aerosol optical depth via Open-Meteo Air Quality
    terrain.py       Open-Meteo elevation + 8-point horizon estimate
    moon.py          astral lunar illumination (local, no I/O)
    light_pollution.py  Bortle class from a bundled VIIRS raster (data/bortle.npy)
Dockerfile, docker-compose.yml, .dockerignore   the self-hosting kit (docs/self-hosting.md):
                   one container, state in ./data (DATABASE_URL points there), runs as
                   the host user; the image installs the project editable so the
                   package-relative data/ paths resolve to the mounted folder
data/
  download_bortle.py  one-time script to build data/bortle.npy from NASA NEO
  download_elevation.py  one-time script to build data/elevation.npy (0.1°, same layout)
                      from the Mapzen/AWS terrain tiles; optional, dashboard map only
  download_horizon.py  one-time script to build data/horizon.npy: typical poleward
                      horizon per 0.1° cell of the map box, from zoom-7 terrain tiles;
                      optional; used by the Terrain layer and nearby.py scores
docs/              the documentation site (Sphinx + MyST Markdown, conf.py, index.md),
                   published to GitHub Pages by .github/workflows/docs.yml; also holds
                   roadmap.md and service-design.md, which are part of the site
tests/
  test_score.py    scoring-model properties (boundaries, monotonicity, weights), cloud
                   layer model, conditional structure, horizon not double-counted
  test_geometry.py projection, visible_aurora, low-elevation attenuation
  test_calibration.py  fit, metrics, Kp double-count handling (loose prior, >=0, --drop)
  test_backfill.py CSV parsing, reconstruct_factors (stubbed fetches), live = backfill factors
  test_factors.py  pure/local factor math (moon, terrain geometry, darkness); weather
                   parsing and PWV via httpx.MockTransport
  test_sms.py      optional-Twilio config + collect-only send_sms
  test_notify.py   registry dispatch, SMS recipient validation, deliver(), call site
  test_check_cycle.py  alert decision: threshold, cooldown, per-recipient send cap
  test_email_channel.py  address validation, SMTP send (stub), collect-only, Y/N replies
  test_inreach.py  tokens, reply-page parsing, InReachNotifier send/retry rules (fake Garmin)
  garmin_fake.py   synthetic Garmin reply pages + MockTransport handler for tests
  test_messages.py compact alert: 160 cap, GSM-7/ASCII, trimming priority
  test_inbox.py    Garmin mail → conversation (fake resolver) + IMAP polling (stub server)
  test_migration.py  old phone schema → channel/recipient; reach columns added in place
  test_reach.py    grid, drive rule, batched fetches (MockTransport), site choice,
                   reach alert text, cycle wiring, reply labels the site
  test_api_channels.py  /subscribe validation, /pairings, /health, SMS keywords
  test_tonight.py  night hours, Kp step lookup, hourly outlook follows Kp and cloud, endpoint
  test_openmeteo.py  forecast cache: batching, TTL, stale-on-error, bound; cycle prefetch
  test_dashboard.py  grid maths, public endpoints, budgets, no-leak checks, admin auth + masking
  conftest.py      stubs Twilio env vars before import; pins INREACH_BASE_URL to a
                   dead local port; memory_db + api fixtures
```

## The scoring model (`score.py`)

The score is `P(see) = P(aurora present) × P(visible | present)`, each term a
**weighted product** of per-factor values in `[0, 1]` raised to a configurable
exponent weight:

```
P(present)           = f_ovation^w · f_kp^w                     (PRESENCE_FACTORS)
P(visible | present) = f_dark · Π f_i^w_i  over cloud, aod, elev, moon, lp, pwv, horiz
score                = 100 · P(present) · P(visible | present)
                     = f_dark · Π_i (f_i ^ w_i) · 100           (same number)
```

`f_dark` is a hard gate (0 in daylight → 0 score). Weights `w_i` come from
`Settings` / `.env` (`WEIGHT_*`). `ScoreBreakdown` carries `p_present` and
`p_visible` next to the per-factor `f_*`. See the `score.py` docstring for each
factor's derivation. Things that are easy to get wrong:

- **`cloud_cover` in a `FactorBundle` is not total cloud cover.** It is the
  effective opaque cover on the line of sight, from
  `score.sightline_cloud_cover(weather.overhead_layers, weather.poleward_layers,
  aurora_elevation)`: per layer `exp(-tau·airmass)` (tau low 10, mid 4, high 0.4;
  airmass capped at 4), random overlap, capped at total cover, then the
  overhead/poleward blend by `sin(elevation)`. `f_cloud = 1 − cover/100` is then
  the mean cloud transmission. The alert text still shows overhead *total* cloud.
- **`ovation_prob` is the visible probability**, after
  `geometry.visible_aurora` applied the terrain gate and low-elevation
  extinction. The poleward horizon acts only there; `WEIGHT_HORIZ` defaults to 0
  so `f_horiz` is reported and fittable but not multiplied in.
- **Live and backfill must build the same inputs.** `AuroraChecker.check` and
  `backfill.reconstruct_factors` both call `visible_aurora` and
  `sightline_cloud_cover`; `tests/test_backfill.py::TestLiveAndBackfillAgree`
  holds them together. Change one, change the other.
  Pass the same emission height in metres to
  `sample_distances` and `visible_aurora` so the profile reaches the right horizon.
- **`AlertLog` stores the bundle.** `main._snapshot` logs `CheckResult.bundle`,
  the exact inputs the score used, because the fit trains on those columns.

**Important property for calibration:** taking the log makes this a *linear
model* in the log-transmittances:

```
log(score/100) = log(f_dark) + Σ_i w_i · log(f_i)
```

So the weights are the coefficients of a log-linear model. That is the hook for
turning the hand-tuned weights into fitted coefficients (logistic regression on
`x_i = log(f_i)`) once ground-truth labels exist. Preserve this structure.

## Conventions

- **Python ≥ 3.11**, `uv` for env/deps. Package layout is `src/`-based.
- **Tooling** (from `jmineau/python-template`, without its PyPI and docs parts):
  ruff (lint + format, NumPy docstrings; missing docstrings are allowed), pyrefly
  (no baseline: fix new errors; DB models are typed with `Mapped[...]`), import-linter
  contracts in `pyproject.toml` for the layer rules under **Extensibility**, and
  pytest with warnings as errors. `just` recipes are what CI runs
  (`.github/workflows/`: Tests on Python 3.11–3.14 plus a Docker build, Code
  Quality, a monthly `uv.lock` upgrade). The 3.11 job uploads coverage and test
  results to Codecov (`CODECOV_TOKEN` secret; `codecov.yml` makes its checks
  informational, never blocking). `zip()` takes an explicit `strict=`:
  `False` only where a length comes from an upstream API.
- Each factor module exposes a `fetch_*()` returning a small frozen-ish
  `@dataclass` `*Result`. Keep network I/O inside `fetch_*`; keep pure math
  (transmittance conversion) in `score.py` so it stays unit-testable without HTTP.
- Async: all network `fetch_*` are `async` and gathered concurrently in
  `AuroraChecker.check`. Local calcs (moon, light pollution, score) are sync.
- Module-level TTL caches guard the shared NOAA endpoints (OVATION 15 min, Kp
  5 min) so one check cycle across many subscriptions makes one HTTP call.
  A failed or truncated refresh keeps the last value (OVATION up to 1 h, asked
  again after 60 s; Kp up to 30 min) instead of failing every check.
- Static per-site factors (elevation, horizon, Bortle) are fetched once and cached
  on the `Subscription` row.
- **Open-Meteo goes through `openmeteo.py`.** Every request uses
  `openmeteo.get(client, url, params, cost)` (cost = number of coordinates), so
  alert checks, reach, the map grid, point checks and nearby searches share one
  per-minute allowance. Cloud/PWV and AOD for a location are hourly forecasts
  held in an `openmeteo.HourlyCache` (three days fetched, reused for
  `FORECAST_TTL_S` = 1 h, read at the current hour by `weather._combine` /
  `aod._parse_aod`). `check_all_subscriptions` first calls
  `checker.prefetch(all locations)`: one batched request per 50 locations for
  cloud and per 100 for AOD, only for forecasts that have expired; the
  per-subscription `check` calls are then cache reads. A failed refresh falls
  back to the older forecast if it is under 6 h old and covers the hour. A subscription
  costs ~24 Open-Meteo calls a day instead of ~288. Not on the cache yet:
  reach sites and nearby searches (their own clock-hour caches) and the grid
  (its own 6 h cache); they do use the limiter.
- Tests cannot reach the network: `conftest.py` makes the real HTTP transport
  raise and empties the limiter and forecast cache around every test. Use
  `httpx.MockTransport`.
- Settings are validated at import. Each channel is optional and
  **collect-only** when unconfigured: its notifier logs "would have sent"
  instead of sending, and snapshots still log every cycle (`AlertLog.alerted`
  then means "would have alerted"). Twilio creds are all-or-none
  (`settings.sms_enabled`); inReach sends when `INREACH_REPLY_ADDRESS` is set
  (`settings.inreach_enabled`); the IMAP mailbox needs host/user/password
  together (`settings.imap_enabled`). `/health` reports `channels`. Tests set
  stub Twilio env vars in `conftest.py` and never enable a real inReach send.
- Reach sites follow the same static/dynamic split: `ReachSite` rows cache
  elevation, horizon and Bortle; cloud and AOD are fetched in batches and kept
  for the clock hour (`reach._conditions_cache`). See **Reach** below.
- **Model types**: columns are `Mapped[T] = mapped_column(...)`. `T | None` is a
  nullable column; a plain `T` with `nullable=True` is one the database allows to
  be NULL but whose default means the code always has a value.
- **Schema changes**: there is no Alembic. `create_all` only creates missing
  tables, so a change to an existing table needs a step in `db._migrate`
  (idempotent; check the columns first). SQLite can't drop NOT NULL or columns
  in place: rebuild the table as `_migrate_subscription_channel` does; a new
  nullable column is a plain `ALTER TABLE ... ADD COLUMN` (`_migrate_reach`). Test it
  from a raw old-schema DDL (`tests/test_migration.py`). `init_db` puts SQLite
  in WAL mode (`aurora.db-wal`/`-shm` appear beside the file).
- **Never send to Garmin from development or tests.** Each delivered inReach
  message costs the owner money. Use `InReachNotifier(transport=httpx.MockTransport(...))`.

## Extensibility — design for future upgrades

A standing goal: adding a **new notification channel** (email, push, in-app) or a
**new front end** (web GUI, mobile app) should be a small, localized change, not a
rewrite. We are not building those now, but keep the seams clean so they stay cheap.
Keep the layers separated as they are today:

- **Core (no I/O, no delivery).** `score.py` and the `factors/*` conversion math are
  pure and independently testable. Never import FastAPI, Twilio, or the DB into the
  scoring core. A CLI, a web app, and a cron job should all be able to call
  `AuroraChecker.check()` / `compute_score()` the same way.

- **Delivery / notifications — the Notifier seam.** Outbound messaging goes
  through `notify.deliver(channel, recipient, subject, body)` from a single call
  site, `_send_alert` in `check_all_subscriptions` ([main.py](src/aurora/main.py)).
  Each channel is one class registered in `_REGISTRY` in
  [notify.py](src/aurora/notify.py), implementing `notify_base.Notifier`:
  `normalize(recipient)` (validation at `/subscribe`), `register_recipient(db, r)`
  (what is stored as `Subscription.recipient`), `enabled` (False = collect-only)
  and `send(recipient, subject, body) -> id | None`. The `phone` property on
  `Subscription` survives only as an API convenience for SMS rows. Today:
  - `sms` → `TwilioSmsNotifier` (wraps `sms.send_sms`); recipient = E.164 phone.
    Replies: `POST /sms/inbound`.
  - `email` → `EmailNotifier` ([email_channel.py](src/aurora/email_channel.py)):
    plain SMTP (STARTTLS, or implicit TLS on 465), recipient = lower-cased plain
    address, `Reply-To` = the aurora mailbox. Replies: `inbox._poll_email_replies`
    searches unseen mail from each active email subscriber (exact-sender check,
    since IMAP FROM is a substring match) and a leading Y/N becomes an
    `Observation` (`source="email_reply"`). Needs `IMAP_*` on the same mailbox.
  - `inreach` → `InReachNotifier` ([inreach.py](src/aurora/inreach.py)). Garmin
    mail carries `https://inreachlink.com/<token>`; the token opens the legacy
    page `{INREACH_BASE_URL}/textmessage/txtmsg?extId=<token>`, whose hidden
    inputs and `replyCommon.init('<addr>', '', '<isGSR56C>')` give the ids the
    page's script POSTs as JSON (`/TextMessage/NonExploreUserTxtMsg` for
    Messenger conversations, `/TextMessage/TxtMsg` legacy). **The token and the
    message `Guid` change per message; `ConversationId` and the account ids
    don't**, so recipient = the conversation key of an `InReachConversation`
    row, which `inbox.py` refreshes with the newest token/guid on every email.
    `send` POSTs from the stored ids (re-reading the page from the newest token
    when older than 24 h; an unreadable page = "token expired", keep stored ids).
    Only HTTP 200 + `"Success": true` counts; failures log status + first 500
    chars at WARNING. **At most one POST retry**, only when it can't have been
    delivered: a connection error, or a non-2xx answer (after re-reading the
    page). Never after an HTTP 200 or a timeout, which may have been billed.
  `deliver()` never raises: it logs at ERROR and posts a one-line notice to
  `NTFY_URL` (recipient masked to the last 4 chars). The cooldown starts on
  every attempt, failed or not, so a broken channel is not retried every cycle.
  **Who is alerted** is decided once per cycle in `main._select_alerts`, after
  every subscription is scored: threshold and per-subscription cooldown first,
  then the **per-recipient cap** (`RECIPIENT_ALERT_GAP_HOURS`, default 6). The cap is keyed by (channel, recipient) and reads the newest
  `last_alerted_at` over all of that recipient's subscriptions (inactive ones
  too): inside the gap nothing is sent; otherwise only the best-scoring
  candidate is alerted and the rest stay off cooldown. `AlertLog.alerted` is
  True only for the snapshot whose alert was sent (or would have been, in
  collect-only mode).
  **To add a channel** (e.g. plain SMTP email, replies via the existing IMAP
  poller): write one class, add it to `_REGISTRY`, accept its replies; the call
  site, model, `/subscribe` and `/health` need no change. Don't put Twilio,
  Garmin, or `phone` assumptions anywhere else. Alert *content* is separate from
  *delivery*: `CheckResult.to_dict()` → `messages.format_alert`, one compact line
  (<=160 chars, ASCII ∩ GSM-7, Y/N prompt always kept) for **every** channel —
  one SMS segment, one satellite message. Detailed factors stay in `AlertLog`.

- **Presentation / API — the GUI seam.** The FastAPI app *is* the contract a web GUI
  or mobile app would consume; there is no HTML templating anywhere. Keep
  request/response shapes as Pydantic models so the schema stays the single source of
  truth and OpenAPI stays usable by client generators. The first front end now
  exists (design and next phases: [docs/service-design.md](docs/service-design.md)):
  - **Public dashboard** (`public_api.py`, `static/index.html` + `app.js`): static
    files that read only `/api/public/*`. **That module and `grid.py` must never
    import `aurora.db`** — it is the guarantee that no recipient, token or log row
    can reach a public response, and `tests/test_dashboard.py` enforces it. Public
    endpoints are cached; the two that can cause upstream calls per request
    (`/point`, `/locate`) share server-wide `Budget`s. New public data means a new
    typed field added on purpose, never a pass-through of `to_dict()`.
  - **The map grid** (`grid.py`) scores each cell with the same
    `visible_aurora → FactorBundle → compute_score (→ apply_calibration)` path as a
    subscription; only the inputs are gathered differently (batched cloud/AOD,
    flat horizon, median Bortle — listed in the module docstring). Don't fork the
    scoring. Open-Meteo counts every coordinate as a call (600/min per IP), so grid
    fetches go through the shared limiter (`openmeteo.get`, below) and the
    build runs as a background task: a cold start answers 503
    "being prepared" for about a minute. Cell elevations persist in
    `data/grid_elevation.json`.
  - **Admin** (`admin.py`): every route hangs off one router whose dependency is
    `require_admin` (404 when `ADMIN_PASSWORD` is unset, else HTTP Basic). It is
    read-only. Recipients go through `notify.mask_recipient` and inReach tokens
    are never returned. **Before adding an admin route that changes state**, add
    the CSRF check described in the design doc (Basic credentials are sent on
    cross-site requests).
  - The pages build the DOM with `textContent` only (inReach messages and place
    names are untrusted); a test rejects `innerHTML`.
  - The legacy endpoints (`/subscribe`, `/unsubscribe/…`, `/subscriptions/…`,
    `/pairings`, `/check`, `/report`) and the OpenAPI pages (`/docs`,
    `/openapi.json`) hang off the `legacy` router in `main.py`, whose dependency
    `admin.require_admin_if_enabled` asks for admin credentials **when
    `ADMIN_PASSWORD` is set** and lets everyone in when it is not (private
    tailnet). `/health` then answers only `{"status": "ok"}` to strangers.
    A test lists the only unguarded routes (`/`, `/health`, `/sms/inbound`,
    `/api/public/*`): a new route goes on `legacy`, `admin.router` or the
    public `api` router, never on `app` itself.
  - Both pages are served with `public_api.CONTENT_SECURITY_POLICY` (no
    `'unsafe-inline'`): no inline `<script>`, `<style>`, `style=` or `on…=`
    in the HTML (tested); the theme is set by `static/theme.js`. A new
    external host (tiles, CDN) must be added to the policy.

- **Data sources / factors — the pattern to copy.** Each factor is a self-contained
  module exposing `async fetch_*(client, lat, lon) -> *Result`, with its [0,1]
  conversion in `score.py`. A new input (a different aurora model, a satellite cloud
  product) is one new module in the same shape — no change to the orchestrator's
  structure.

Rule of thumb: **a new channel or front end should touch delivery/presentation code
only.** If a proposed change reaches into `score.py`, `AuroraChecker`, or the factor
fetchers to support a channel/UI, reconsider the boundary.

## Settings

All in `config.Settings` (env / `.env`; full table in docs/configuration.md, commented in
`.env.example`). Groups: `TWILIO_*` (SMS, all-or-none) and
`TWILIO_VALIDATE_SIGNATURE`; `INREACH_REPLY_ADDRESS`, `INREACH_BASE_URL`,
`INREACH_TIMEOUT_SECONDS`; `SMTP_HOST`/`SMTP_USER`/`SMTP_PASSWORD` (together),
`SMTP_PORT`, `SMTP_FROM`; `IMAP_HOST`/`IMAP_USER`/`IMAP_PASSWORD` (together),
`IMAP_PORT`, `IMAP_FOLDER`, `IMAP_POLL_SECONDS`; `NTFY_URL`;
`CHECK_INTERVAL_MINUTES`, `ALERT_COOLDOWN_HOURS`, `RECIPIENT_ALERT_GAP_HOURS`; `HOST`, `PORT`,
`DATABASE_URL`; `AURORA_EMISSION_KM`; `WEIGHT_*`; `REACH_PENALTY_PER_HOUR`
(the other reach numbers are constants at the top of `reach.py`); `ADMIN_PASSWORD`
(admin page, off when blank; ≥ 12 chars), `GRID_LAT_*`/`GRID_LON_*` (map box and
steps; ≤ 1000 cells). Grid TTLs and the public budgets are module constants in
`grid.py` / `public_api.py`, not settings: promote one when a host needs to change it. With none of the optional
groups set the server runs collect-only.

## Reach ("worth the drive") — `reach.py`

A subscription's `lat`/`lon` is its home point; with `max_drive_minutes` set
(`/subscribe`, NULL = off) the cycle also scores candidate sites and may alert
on one instead of home. How it fits together:

- **Sites** are nodes of a global lattice (`grid_points`, `reach.GRID_KM` = 25),
  anchored at (0, 0) so overlapping subscriptions share `ReachSite` rows
  (`grid_key` = `"<spacing>:<row>:<col>"`). Static factors are fetched once:
  Bortle from the raster, elevation + poleward horizon from Open-Meteo in
  batches of 20 sites (`fill_static`, same samples as `terrain.fetch_terrain`).
- **Drive time** = straight-line km × 1.4 at 80 km/h (`reach.DRIVE_FACTOR`,
  `reach.SPEED_KMH`). No road network yet.
- **Decision.** A site's *worth* = its score − `REACH_PENALTY_PER_HOUR` (10) ×
  hours of driving. A site is picked when its worth ≥ the subscription
  `threshold` (i.e. the threshold rises per hour of driving) **and** > the home
  score; the best worth wins. Sites closer than half a grid step count as home.
  No pick → the ordinary home alert rule.
- **Scoring is not duplicated**: each site goes through
  `AuroraChecker.assemble` (geometry → `compute_score` → calibration), with the
  cycle's Kp, its own OVATION poleward profile (cached grid, no HTTP), moon and
  darkness. `score.py` is untouched.
- **Open-Meteo budget.** Sites are pre-screened with clear skies (cloud 0, AOD
  0, PWV 0: an upper bound for the weighted product; an approximation under a fitted
  calibration). Cloud/AOD are fetched only for sites that could still win, at
  most `reach.WEATHER_SITES` (50) per subscription, batched (50 sites = 100
  coordinates per forecast request, overhead + poleward) and cached for the
  clock hour. Nothing is fetched in daylight, on cooldown, inside the recipient
  gap, or on a quiet night.
- **Cycle wiring** (`main.py`): `_reach_pick` → `_Scored.pick`; the
  per-recipient cap ranks by worth; a reach alert logs the home snapshot
  (`alerted=False`) plus the site's (`site_id`, `alerted=True`), so a Y/N reply links to the site's factors and the
  `Observation` takes the site's lat/lon. `/report` "nearest" linking ignores
  site snapshots. A reach failure is logged and the home check carries on.
- **Text**: `messages.format_reach_alert`, e.g. `Aurora: Logan UT 41.92,-111.81
  (1h20) 62%. SLC 15%. Kp 6.3, 01:10-01:40 MST. Saw it? Reply Y or N`. The site
  name is reverse-geocoded once (`geocoding.reverse_place`, cached in
  `ReachSite.name`), falling back to e.g. `85km NNE`.

## Commands

```bash
uv sync                             # install deps + the dev tools (dependency group `dev`)
uv run just test                    # run tests in parallel (no network; all pure/local)
uv run just quality-check           # lint + type check + import contracts + tests, as CI
uv run just format                  # ruff: fix lint and format
uv run aurora-server                # start the server (needs a real .env)
uv run aurora-calibrate             # fit the model from logged observations, print a report
uv run aurora-calibrate --drop kp   # same, with Kp left out (it repeats OVATION)
uv run python data/download_bortle.py   # one-time: build the Bortle raster
uv run python data/download_elevation.py  # one-time, optional: elevation raster for the map
uv run python data/download_horizon.py    # one-time, optional: poleward-horizon raster (map box)
docker compose up -d --build        # the same server in a container (docs/self-hosting.md)
uv run just docs                    # build the documentation site (docs/_build/html)
uv run just docs-serve              # serve it on :8001, rebuilding on save
```

To look at the dashboard from a worktree without touching the live service, run
a second copy on a spare local port with a throwaway database (it has no `.env`,
so it is collect-only):

```bash
HOST=127.0.0.1 PORT=8765 DATABASE_URL=sqlite:////tmp/aurora-dev.db uv run aurora-server
```

Stop it by the PID you started (never `pkill` by name: the live service matches).
Each cold start costs ~800 Open-Meteo calls from the Pi's IP for the map grid.

Tests must stay **offline** — do not add tests that hit the live NOAA/Open-Meteo
APIs. Mock or test the pure conversion functions instead.

## Documentation site

`docs/` is the user-facing site at https://jmineau.github.io/aurora/: Markdown
pages (MyST) built by Sphinx with the PyData theme, one version (main), no
Python API pages (a service, not a library). The theme puts every entry of
the root toctree in the top bar, so `docs/index.md` lists only five section
pages (`use-it.md`, `run-your-own.md`, `how-it-works.md`, `http-api.md`,
`development.md`) and each section page's toctree lists its pages by absolute
name (`/dashboard`), which stay flat in `docs/`. A new page goes in a section's
toctree, never the root one.
The README is a short summary that links there; detailed user docs belong in
`docs/`, not the README. Build with `uv run just docs` (warnings are errors,
as in CI). The Documentation workflow builds every PR and deploys `main` to
Pages (Settings → Pages → Source: GitHub Actions). Link to another page as
`[text](page.md#heading)`; link to files outside `docs/` by their GitHub URL,
since Sphinx cannot resolve them.

## Known limitations / roadmap

The **single source of truth is [docs/roadmap.md](docs/roadmap.md)** — a tracked,
checkboxed list of headline features, physics corrections, engineering cleanup, and
done items. Read it before "fixing" something that may be a known trade-off, and
update it (check items off, add new findings) as part of any change.

The two headline efforts, at a glance:
- **Calibration loop** (labels → fitted probabilities): fully wired end-to-end
  (capture → fit → load → calibrated score); needs real labels to beat the prior.
  See below.
- **Viewing geometry** (poleward projection): built in `geometry.py`, including
  the geomagnetic bearing and low-elevation attenuation;
  remaining refinements are tracked in the roadmap.

## Calibration (the headline feature — design in progress)

Goal: use real observations — true positives, false positives, false negatives,
true negatives — to replace hand-tuned weights with fitted, *calibrated
probabilities*.

Data we already have: `AlertLog` logs every factor value + score + whether an
alert was sent, for **every** check cycle (not just alerts). That is the feature
store. What is missing is **labels** and a **fit step**:

- **Labels** *(built)*: users report whether aurora was actually visible via an
  `Observation` record `(lat, lon, observed_at, saw_aurora, intensity?, source)`,
  linked in `feedback.py` to the nearest `AlertLog` snapshot so each label carries
  its factor vector. Capture paths: SMS **Y/N** reply (`POST /sms/inbound` Twilio
  webhook), inReach **Y/N** reply (email to the aurora mailbox, read by
  `inbox.py`, `source="inreach_reply"`), email **Y/N** reply
  (`source="email_reply"`), and `POST /report` for unsolicited
  sightings. Every alert prompts for the reply. Replies link by
  `Observation.recipient` (phone, email address or inReach conversation key) to
  the snapshot of the alert that was sent: the newest `alerted` snapshot over
  all the recipient's subscriptions within 24 h, which the per-recipient cap
  makes unique per cycle (`feedback._replied_alert_snapshot`). Confusion-matrix class (TP/FP/FN/TN) is derived at fit time from
  (`alert_log.alerted`, `saw_aurora`), not stored.
- **Model** *(built)*: `calibration.py` fits **MAP logistic regression on the
  log-transmittances** `x_i = log(f_i)` → `P(saw)`, with a Gaussian prior centred
  on the current hand weights (`fit()` uses scipy L-BFGS with an analytic
  gradient; the `f_*` conversions come from `score.py` so features match scoring
  exactly). At zero labels the fit returns the hand weights; each fitted `β_i`
  stays directly comparable to the hand weight `w_i`. No sklearn dependency.
- **Kp double-count** *(built)*: factors in `score.REDUNDANT_FACTORS` (Kp) get a
  prior centred on the hand weight but 4× looser (`prior_strength`), a
  coefficient bounded at ≥ 0 (`coefficient_bounds`), and can be fixed at 0 with
  `aurora-calibrate --drop kp` / `calibrate(db, drop=("kp",))`. **Invariant: with zero labels and nothing
  dropped, the fit returns the hand weights exactly** — any new prior or bound
  must keep that (tested).
- **Metrics** *(built)*: `evaluate()` reports Brier, rank-based ROC-AUC,
  precision/recall/confusion at a threshold, and a reliability table;
  `cross_val_metrics()` adds k-fold out-of-sample Brier/AUC when n≥10. Expect
  heavy class imbalance (visible nights are rare mid-latitude) — the prior does
  the regularising. `aurora-calibrate` prints the report and writes
  `data/calibration.json`.
- **Decision threshold** *(built)*: `AuroraChecker` loads `data/calibration.json`
  if present and `calibration.apply_calibration()` overlays a **darkness-gated
  calibrated score** — `visibility_score` becomes `100·P(saw)`, so the existing
  0–100 subscription `threshold` reads directly as a percent chance (no schema
  change), and the weighted product is retained as `heuristic_score`. Falls back
  to the weighted product when there is no calibration; `reload_calibration()`
  picks up a re-fit; `/health` reports calibration status. Features come from the
  same geometry-aware transmittances the scorer uses, so they match what was logged.

The hand-tuned weighted-product remains the zero-label default and prior. The full
loop (capture → fit → load → calibrated score) is wired; it now just needs **real
labels** to beat the prior.
