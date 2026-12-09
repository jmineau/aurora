# AGENTS.md

Guidance for AI coding agents (and humans) working in this repository.

## Keep this file current

This document and [docs/roadmap.md](docs/roadmap.md) are the project's memory.
**As you work, update them** — it is part of finishing a task, not optional:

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
  line (relative to 10°) and by a soft terrain edge before the best one is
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
  change, not a bug fix.

## Repository layout

```
src/aurora/
  main.py          FastAPI app: endpoints + APScheduler check loop
  aurora.py        AuroraChecker – orchestrates all factor fetches, returns CheckResult
  score.py         compute_score() = P(present) × P(visible|present); f_* conversions,
                   transmittances(), cloud layer transmission (effective_cloud_cover)
  geometry.py      viewing geometry: poleward projection, elevation angle, visible_aurora()
                   with low-elevation attenuation and terrain clearance
  calibration.py   fit P(saw|conditions) from Observations; metrics; aurora-calibrate CLI
  backfill.py      reconstruct past conditions for logged sightings; aurora-import CLI
  space_weather.py archived-Kp auroral-oval model (historical OVATION proxy) for backfill
  config.py        pydantic-settings Settings (env-driven; factor weights live here)
  db.py            SQLAlchemy models: Subscription, AlertLog, Observation, InReachConversation;
                   idempotent SQLite migrations in init_db (no Alembic)
  feedback.py      Record/link ground-truth Observations; parse Y/N replies
  geocoding.py     Nominatim geocoder with on-disk pickle cache
  messages.py      pure: the compact alert text (<=160 chars, ASCII ∩ GSM-7)
  notify_base.py   the Notifier protocol + NotifierError
  notify.py        channel registry, TwilioSmsNotifier, deliver() (ERROR log + ntfy notice)
  email_channel.py EmailNotifier: SMTP send, collect-only without SMTP_HOST
  inreach.py       InReachNotifier: reply-link tokens, Garmin reply-page scrape, JSON POST
  sms.py           Twilio wrapper, inbound-webhook signature validation, STOP/START keywords
  inbox.py         IMAP poller: token → conversation; Y/N replies → Observations; else pairing
  factors/         one module per factor, each exposing fetch_*() -> *Result dataclass
    ovation.py       NOAA SWPC OVATION Prime grid (cached, interpolated)
    kp.py            NOAA SWPC 1-min planetary Kp
    weather.py       Open-Meteo cloud layers at the overhead and poleward points + real PWV
                     (forecast and ERA5 archive: same variables)
    aod.py           CAMS aerosol optical depth via Open-Meteo Air Quality
    terrain.py       Open-Meteo elevation + 8-point horizon estimate
    moon.py          astral lunar illumination (local, no I/O)
    light_pollution.py  Bortle class from a bundled VIIRS raster (data/bortle.npy)
data/
  download_bortle.py  one-time script to build data/bortle.npy from NASA NEO
tests/
  test_score.py    scoring-model properties (boundaries, monotonicity, weights), cloud
                   layer model, conditional structure, horizon not double-counted
  test_geometry.py projection, visible_aurora, low-elevation attenuation, terrain clearance
  test_calibration.py  fit, metrics, Kp double-count handling (loose prior, >=0, --drop)
  test_backfill.py CSV parsing, reconstruct_factors (stubbed fetches), live = backfill factors
  test_factors.py  pure/local factor math (moon, terrain geometry, darkness); weather
                   parsing and PWV via httpx.MockTransport
  test_sms.py      optional-Twilio config + collect-only send_sms
  test_notify.py   registry dispatch, SMS recipient validation, deliver(), call site
  test_email_channel.py  address validation, SMTP send (stub), collect-only, Y/N replies
  test_inreach.py  tokens, reply-page parsing, InReachNotifier send/retry rules (fake Garmin)
  garmin_fake.py   synthetic Garmin reply pages + MockTransport handler for tests
  test_messages.py compact alert: 160 cap, GSM-7/ASCII, trimming priority
  test_inbox.py    Garmin mail → conversation (fake resolver) + IMAP polling (stub server)
  test_migration.py  old phone schema → channel/recipient
  test_api_channels.py  /subscribe validation, /pairings, /health, SMS keywords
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
  `geometry.visible_aurora` applied low-elevation extinction and terrain
  clearance. The poleward horizon acts only there; `WEIGHT_HORIZ` defaults to 0
  so `f_horiz` is reported and fittable but not multiplied in.
- **Live and backfill must build the same inputs.** `AuroraChecker.check` and
  `backfill.reconstruct_factors` both call `visible_aurora` and
  `sightline_cloud_cover`; `tests/test_backfill.py::TestLiveAndBackfillAgree`
  holds them together. Change one, change the other.
- **Known gap:** `main.py` logs overhead total cloud and raw moon illumination
  to `AlertLog`, not the bundle values the score used (roadmap, Cloud modelling).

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
- Each factor module exposes a `fetch_*()` returning a small frozen-ish
  `@dataclass` `*Result`. Keep network I/O inside `fetch_*`; keep pure math
  (transmittance conversion) in `score.py` so it stays unit-testable without HTTP.
- Async: all network `fetch_*` are `async` and gathered concurrently in
  `AuroraChecker.check`. Local calcs (moon, light pollution, score) are sync.
- Module-level TTL caches guard the shared NOAA endpoints (OVATION 15 min, Kp
  5 min) so one check cycle across many subscriptions makes one HTTP call.
- Static per-site factors (elevation, horizon, Bortle) are fetched once and cached
  on the `Subscription` row; dynamic factors are re-fetched every cycle.
- Settings are validated at import. Each channel is optional and
  **collect-only** when unconfigured: its notifier logs "would have sent"
  instead of sending, and snapshots still log every cycle (`AlertLog.alerted`
  then means "would have alerted"). Twilio creds are all-or-none
  (`settings.sms_enabled`); inReach sends when `INREACH_REPLY_ADDRESS` is set
  (`settings.inreach_enabled`); the IMAP mailbox needs host/user/password
  together (`settings.imap_enabled`). `/health` reports `channels`. Tests set
  stub Twilio env vars in `conftest.py` and never enable a real inReach send.
- **Schema changes**: there is no Alembic. `create_all` only creates missing
  tables, so a change to an existing table needs a step in `db._migrate`
  (idempotent; check the columns first). SQLite can't drop NOT NULL or columns
  in place: rebuild the table as `_migrate_subscription_channel` does. Test it
  from a raw old-schema DDL (`tests/test_migration.py`).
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
  **To add a channel** (e.g. plain SMTP email, replies via the existing IMAP
  poller): write one class, add it to `_REGISTRY`, accept its replies; the call
  site, model, `/subscribe` and `/health` need no change. Don't put Twilio,
  Garmin, or `phone` assumptions anywhere else. Alert *content* is separate from
  *delivery*: `CheckResult.to_dict()` → `messages.format_alert`, one compact line
  (<=160 chars, ASCII ∩ GSM-7, Y/N prompt always kept) for **every** channel —
  one SMS segment, one satellite message. Detailed factors stay in `AlertLog`.

- **Presentation / API — the GUI seam.** The FastAPI app *is* the contract a web GUI
  or mobile app would consume; there is no HTML/templating in the core. A front end
  should talk to the same JSON endpoints (`/check`, `/subscribe`, `/report`, …). Keep
  request/response shapes as Pydantic models so the schema stays the single source of
  truth and OpenAPI stays usable by client generators.

- **Data sources / factors — the pattern to copy.** Each factor is a self-contained
  module exposing `async fetch_*(client, lat, lon) -> *Result`, with its [0,1]
  conversion in `score.py`. A new input (a different aurora model, a satellite cloud
  product) is one new module in the same shape — no change to the orchestrator's
  structure.

Rule of thumb: **a new channel or front end should touch delivery/presentation code
only.** If a proposed change reaches into `score.py`, `AuroraChecker`, or the factor
fetchers to support a channel/UI, reconsider the boundary.

## Settings

All in `config.Settings` (env / `.env`; full table in README, commented in
`.env.example`). Groups: `TWILIO_*` (SMS, all-or-none) and
`TWILIO_VALIDATE_SIGNATURE`; `INREACH_REPLY_ADDRESS`, `INREACH_BASE_URL`,
`INREACH_TIMEOUT_SECONDS`; `SMTP_HOST`/`SMTP_USER`/`SMTP_PASSWORD` (together),
`SMTP_PORT`, `SMTP_FROM`; `IMAP_HOST`/`IMAP_USER`/`IMAP_PASSWORD` (together),
`IMAP_PORT`, `IMAP_FOLDER`, `IMAP_POLL_SECONDS`; `NTFY_URL`;
`CHECK_INTERVAL_MINUTES`, `ALERT_COOLDOWN_HOURS`; `HOST`, `PORT`,
`DATABASE_URL`; `AURORA_EMISSION_KM`; `WEIGHT_*`. With none of the optional
groups set the server runs collect-only.

## Commands

```bash
uv sync --extra dev                 # install deps + pytest
uv run pytest -q                    # run tests (no network; all pure/local)
uv run aurora-server                # start the server (needs a real .env)
uv run aurora-calibrate             # fit the model from logged observations, print a report
uv run aurora-calibrate --drop kp   # same, with Kp left out (it repeats OVATION)
uv run python data/download_bortle.py   # one-time: build the Bortle raster
```

Tests must stay **offline** — do not add tests that hit the live NOAA/Open-Meteo
APIs. Mock or test the pure conversion functions instead.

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
  the geomagnetic bearing, low-elevation attenuation and terrain clearance;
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
  `Observation.recipient` (phone or inReach conversation key). Confusion-matrix class (TP/FP/FN/TN) is derived at fit time from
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
  `aurora-calibrate --drop kp` / `calibrate(db, drop=("kp",))`. The report prints
  corr(log f_kp, log f_ovation). **Invariant: with zero labels and nothing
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
