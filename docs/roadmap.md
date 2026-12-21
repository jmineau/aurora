# Roadmap & known issues

Working list of things we want to handle, so they don't get lost. Ordered by
impact within each section. Check items off as they land and add a one-line note
(PR/commit) next to completed ones. New findings go here first.

Legend: `[ ]` todo · `[~]` in progress · `[x]` done

---

## Headline features

- [~] **Calibration loop (ground truth → fitted probabilities).** Replace
  hand-tuned weights with a fitted, calibrated `P(visible)`. See the full design
  in [AGENTS.md](https://github.com/jmineau/aurora/blob/main/AGENTS.md#calibration-the-headline-feature--design-in-progress).
  The machinery is complete end-to-end (capture → fit → load → calibrated score);
  it now just needs **real labels** to improve on the prior. Sub-tasks:
  - [x] `Observation` table: `(lat, lon, observed_at, saw_aurora, intensity?, source)`,
    joined to the nearest `AlertLog` snapshot so each label carries its factor
    vector. — `db.Observation` + `feedback.py` linking (commit on `dev`).
  - [x] Label capture: SMS **Y/N** reply (Twilio inbound webhook `POST /sms/inbound`)
    + `POST /report` endpoint for unsolicited sightings (incl. false negatives).
    Alert SMS now prompts for a Y/N reply.
  - [x] Offline fit script: MAP logistic regression on `x_i = log(f_i)` with a
    Gaussian prior centred on the current hand weights — `calibration.py` +
    `aurora-calibrate` CLI; writes `data/calibration.json`.
  - [x] Report precision/recall, ROC-AUC (rank-based), Brier score, reliability
    table + k-fold CV metrics. (Reliability is a text table, not a plot — a
    matplotlib `viz` extra could add the diagram later.)
  - [x] Wire `predict_proba` into live scoring as an opt-in — `AuroraChecker`
    loads `data/calibration.json` if present and overlays a darkness-gated
    calibrated score (`calibration.apply_calibration`); falls back to the
    weighted product otherwise. `reload_calibration()` picks up a re-fit.
  - [x] Turn the user `threshold` into a calibrated-probability decision knob:
    when calibrated, `visibility_score` becomes `100·P(saw)`, so the existing
    0–100 threshold reads directly as a percent chance (no schema change). SMS
    says "Chance you see it: X%"; `/health` reports calibration status.
  - [x] Keep the hand-tuned weighted-product as the zero-label default/prior —
    fit returns the prior exactly at zero labels; scoring still uses it.

  - [x] **Backfill importer** (`aurora-import` / `backfill.py`): CSV of sightings →
    reconstruct each row's atmospheric/static/moon factors from reanalysis
    (Open-Meteo ERA5 + CAMS archive, astral, rasters) → labelled `Observation` +
    `backfilled` `AlertLog`. Turns photos + logs into training data with no server
    running.
  - [x] **Phase 2 — historical space weather** (`space_weather.py`): OvationPyme is
    GitHub-only and its `aacgmv2` C-extension doesn't install on Python 3.14, so
    reconstruct the space-weather factor from **archived Kp** (GFZ) + a
    **geomagnetic-latitude auroral-oval model**, projected through the same
    `geometry.visible_aurora` pipeline as live. Backfilled rows now carry real
    `ovation_prob` + `kp_index` (no NULLs), so negatives are conditioned. Validated
    on the July 3 storm: Kp 7.3 → 99% modelled visibility at Utah vs 5% quiet
    (93% vs 1% since the low-elevation attenuation landed).
    **Caveats:** a proxy (no local-time/substructure detail; approximate boundary
    constants), and different in *source* from the live SWPC OVATION feature, so a
    live+backfill mix has some model skew. Removing skew entirely means one model
    for both live and historical (OvationPyme) — a larger commitment; the oval
    could also move from centred dipole to AACGM.

  _Open follow-ups from this chunk:_ enable `TWILIO_VALIDATE_SIGNATURE=true` in
  production (public webhook writes to the DB).
  - [x] **Y/N reply attribution.** A reply used to attach to the most recent
    alerted snapshot, ambiguous when several of a recipient's locations alerted
    in one cycle. With the per-recipient cap only the best-scoring location is
    alerted and flagged `alerted`, so the reply links to the snapshot of the
    alert that was sent (`feedback._replied_alert_snapshot`).
    Still open: a reply sent after a *later* alert at another location is
    attributed to the later one (replies carry no reference to an alert).

- [x] **Viewing geometry — biggest accuracy win.** OVATION was sampled overhead;
  now projected from the *poleward* oval onto the observer's sky (`geometry.py`).
  - [x] Sample OVATION *poleward* of the observer (`ovation.sample_poleward_profile`).
  - [x] Elevation angle of the ~110 km emission layer above the horizon; gate on it
    (`geometry.elevation_angle` / `visible_aurora`); `f_ovation` uses the visible
    probability. `AURORA_EMISSION_KM` sets both the sampling range and the
    elevation angles for live checks, nearby sites, backfill, the map and tonight.
  - [x] `terrain.horizon_deg` is now the *poleward* horizon and gates the geometry.
  - [x] **Geomagnetic poleward bearing** — sample OVATION (and the terrain horizon)
    toward the geomagnetic pole, not geographic north (`geometry.geomagnetic_pole_bearing`,
    centred-dipole). ~9° E of N from Utah, ~12° from Seattle, W of N from Europe.
    Could upgrade the centred dipole to AACGM later.
  - [x] **Low-elevation attenuation.** `visible_aurora` scales each poleward
    point by clear-air extinction relative to a 10° sight line
    (`geometry.low_elevation_attenuation`: Kasten-Young airmass, tau 0.12; 1.0 at
    ≥10°, 0.57 at 5°, 0.31 at 3°, 0.09 at 1°) and picks the best *scaled* point,
    so a slightly stronger arc on the very horizon no longer beats a higher one.
    Modelled Utah visibility (2° horizon): Kp 7.3 → 93% at 10° (was 99% at 3°),
    Kp 5 → 45% at 8° (was 83% at 3°), Kp 1 → 1% (was 5%).
  - [x] **`f_horiz` reconciled with the geometry gate.** The poleward horizon now
    acts only in the geometry, as the existing gate in `visible_aurora` (points
    at or below the terrain horizon are skipped). `WEIGHT_HORIZ`
    defaults to **0**, so `f_horiz` is still computed, logged and available to
    the calibration fit (prior 0) but no longer multiplies the score. **An
    existing `.env` that sets `WEIGHT_HORIZ=0.5` keeps the old double-count — set
    it to 0 or remove the line.**
  - [ ] Still open: van Rhijn limb brightening (partly offsets extinction for a
    thin layer); 630 nm red aurora at 200–400 km is visible farther and
    extinguished less than the green line assumed here; AACGM instead of the
    centred dipole.

- [~] **Reach: "worth the drive" alerts.** First version built (`reach.py`,
  branch `claude/sad-hamilton-c965df`); not yet run against live Open-Meteo.
  Many people will drive for aurora, but a subscription is one point. Cloud
  varies most across a ~3 h drive; OVATION probability and the poleward horizon
  vary with latitude (about 2.5° north in 3 h); Bortle and elevation are static;
  Kp and the moon are the same everywhere. So reach is mostly a loop over
  candidate points.
  - [x] A subscription is a home point plus `max_drive_minutes` (`/subscribe`;
    column added by `db._migrate_reach`). Each cycle the sites inside that
    radius are scored and the best one is alerted. Drive time = straight-line
    distance × 1.4 at 80 km/h (constants in `reach.py`).
  - [x] Candidate sites: a global ~25 km lattice (`reach.grid_points`), rows in
    `reach_sites` shared between subscriptions, with Bortle, elevation and
    poleward horizon cached. Only cloud and AOD are fetched per cycle, batched
    and cached for the clock hour. Scoring stays in `score.py`, reached through
    `AuroraChecker.assemble`.
  - [x] Distance penalty: worth = score − `REACH_PENALTY_PER_HOUR` (10) × hours.
    A site alerts when its worth meets `threshold` and beats the home score.
  - [x] One 160-char line naming the site, its coordinates, drive time and the
    home score (`messages.format_reach_alert`). A Y/N reply links to the site's
    snapshot (`AlertLog.site_id`) and the observation takes the site's lat/lon.
  - [x] The per-recipient send cap covers reach alerts (ranked by worth).
  - [ ] **Live check.** Confirm Open-Meteo accepts 100 coordinates per request
    on the forecast, air-quality and elevation endpoints and how such requests
    count against the free quota (10,000/day); tune `WEATHER_SITES` and
    `_STATIC_SITES_PER_REQUEST` in `reach.py` to match. First cycle of a new 3 h
    subscription fetches elevation for ~150 sites (8 requests).
  - [ ] **Sites are blind grid nodes**: no roads, water, private land or
    closures; a node can sit in a lake or on a roadless ridge. Options: a
    curated site list, snapping to the nearest road, or a land/water mask.
  - [ ] Real drive times (a free OSRM table lookup) instead of distance × 1.4.
  - [ ] Only the alerted site's snapshot is logged, so there is no record of
    "a site would have alerted" on nights nothing was sent, and unsolicited
    `/report`s never link to a site. Log the best site each cycle if the
    calibration needs it.
  - [ ] The clear-sky pre-screen (cloud, AOD and PWV all 0) is a strict upper
    bound only for the weighted product; with a fitted calibration whose
    cloud/AOD/PWV coefficients were negative it could skip a site. Revisit when a calibration is live.
  - [ ] Reverse-geocoded names (Nominatim, zoom 10) are the containing town or
    county, which may be some km from the node; the coordinates are the truth.
  - [ ] Not handled: the antimeridian and latitudes beyond 85°.
  Later: the same machinery with a denser grid renders a higher-resolution
  "where to go tonight" map (static layers plus live cloud and OVATION layers).

---

## Model / physics corrections

- [x] **`f_ovation` is a different kind of factor.** It is `P(aurora present)`;
  the rest are `P(visible | present)`. Now explicit in `score.py`:
  `score = 100 × P(present) × P(visible | present)`, with
  `PRESENCE_FACTORS = (ovation, kp)` and `VISIBILITY_FACTORS` (the other seven,
  times the darkness gate), exposed as `ScoreBreakdown.p_present` / `p_visible`.
  Same number as before (the grouping only brackets the product), so the
  log-linear form and the calibration fit are untouched. Not yet in
  `CheckResult.to_dict()` / the API (add when a front end wants it).
- [x] **Kp double-counts OVATION** (same solar-wind driver). Flagged in the
  model as `score.REDUNDANT_FACTORS = {"kp": "ovation"}`. The hand model keeps Kp
  at exponent 0.5 (`WEIGHT_KP=0` drops it). The calibration fit: Kp's prior is
  still centred on the hand weight (zero labels → hand model exactly) but 4×
  looser, so Kp gives way first when OVATION explains the sightings; β_kp is
  bounded at ≥ 0; `aurora-calibrate --drop kp` (or `calibrate(db, drop=("kp",))`)
  fixes it at 0. Decide with real labels: compare CV Brier with and without
  `--drop kp`.
- [x] **Moon factor ignores lunar altitude.** Fixed: `fetch_moon(when, lat, lon)`
  computes the moon's altitude (astral) and the scoring input is now
  `illumination × max(0, sin(altitude))` — 0 when the moon is below the horizon.
  Caught from the July 3 Utah sighting (bright moon, but set until ~midnight).
- [x] **Cloud modelling.**
  - [x] *Directional:* cloud is now sampled overhead **and** toward the poleward
    horizon and blended by the aurora's elevation (`geometry.line_of_sight_cloud`,
    `weather` two-point fetch) — so a clear north with cloudy overhead (or vice
    versa) scores correctly. Verified (e.g. Bergen: 48% overhead vs 100% poleward).
  - [x] *Layer transmission:* the scoring input `cloud_cover` is now the
    **effective opaque cover** on the sight line (`score.effective_cloud_cover` /
    `sightline_cloud_cover`): each of the low/mid/high layers transmits
    `exp(-tau * airmass)` through its cloudy fraction (tau 10 / 4 / 0.4, airmass
    `geometry.airmass(elev)` capped at 4, random overlap, never more than total cover), at
    both the overhead and the poleward point, then the same elevation blend.
    `f_cloud = 1 - cover` is unchanged, so it is now the mean cloud transmission.
    Used by live scoring and the backfill importer alike. The layer optical
    depths are climatological guesses: candidates for fitting once labels exist.
  - [ ] *Known skew:* `main.py` logs the **overhead total** cloud (and the raw,
    not altitude-gated, moon illumination) to `AlertLog`, while scoring and the
    backfill use the effective sight-line cloud and effective moon. Live
    snapshots therefore train the fit on different features than the score
    uses. Fix: log the `FactorBundle` values (two lines in
    `check_all_subscriptions`). Left alone here because the alert pipeline was
    being changed in parallel.
- [x] **PWV is a constant.** It was a constant because the request never asked
  for it. Open-Meteo serves `total_column_integrated_water_vapour` (kg/m² = mm)
  on both the forecast and the ERA5 archive endpoint (checked 2026-12-09), so
  `weather.py` now requests it for live checks and backfill; 20 mm remains only
  as the fallback for a missing/null hour. Kept rather than dropped because the
  data exists for both paths. Caveats: water vapour hardly absorbs at 557.7 nm,
  so `f_pwv` is a humidity/haze proxy (weight 0.3) whose worth the fit should
  decide; every `AlertLog` row before this change holds the constant 20.
- [~] **Nowcast, not forecast.** Alerts only fire during *current* darkness → little
  lead time. Decide whether "will it be good tonight?" is a target product.
  - [x] **Dashboard outlook** (2026-12-09): a checked point shows the coming
    night hour by hour with the best hour named (`tonight.py`,
    `/api/public/tonight`): NOAA's 3-hourly Kp forecast through the backfill's
    Kp oval model, the hourly cloud/PWV/AOD forecast, moon and darkness per
    hour, then the usual `assemble` path. Costs 3 Open-Meteo coordinates per
    uncached point (30 min cache, point budget).
  - [ ] Its limits: Kp forecasts are good to about one unit and 3 hours; the
    oval model has no local-time structure and its boundary constants are
    approximate, so the first hour can disagree with the live OVATION score.
    Nothing verifies the outlook yet: log outlook vs. the later nowcast to
    measure it before any "tonight" *alert* is built on it.
  - [ ] Alerts are still nowcast-only.

---

## Extensibility (deferred — do when the need arrives, not before)

Design principle and the clean seams are documented in
[AGENTS.md](https://github.com/jmineau/aurora/blob/main/AGENTS.md#extensibility--design-for-future-upgrades). Keep the code
robust to these without building them yet:

- [x] **Channel-agnostic notifications.** `notify.py`: `Notifier` interface
  (`send(recipient, subject, body)`) + registry, `TwilioSmsNotifier` and
  `InReachNotifier`; `Subscription` has `channel` + `recipient` (migrated from
  `phone`). Branch `claude/inreach-notifier-94d8dc`.
- [x] **Garmin inReach channel** (for canoe trips out of cell range, no cost
  beyond the Garmin plan). Delivery by scraping Garmin's legacy reply page for
  the `inreachlink.com` token and POSTing JSON as the page does; subscriptions
  keyed by the stable `ConversationId` (tokens change per message); pairing and
  Y/N replies through an IMAP-polled aurora mailbox (`inbox.py`, `GET /pairings`);
  failure notices to `NTFY_URL`. Same branch.
- [ ] **Unknowns in Garmin's reply flow** (from two live messages, Nov 2026):
  whether an old token keeps resolving once newer messages exist (treated as
  "expired" → stored ids are used); whether the POST needs the page's cookies
  (a send from cached ids may have none); whether legacy (non-Messenger) pages
  have a stable id (they're keyed `legacy:<Guid>`, which may be per message, so a
  legacy device may need re-pairing after each message).
- [x] **Plain email channel** (SMTP out, replies via the existing IMAP poller):
  `EmailNotifier` in `email_channel.py`, free with any mailbox (Gmail app
  password). Y/N replies from subscribers become observations
  (`source="email_reply"`). Not yet exercised against a real mailbox.
- [x] **Per-recipient send cap.** The cooldown is per *subscription*: an inReach
  subscribed at several locations could get one alert per location in the same
  night, each billed. Now `RECIPIENT_ALERT_GAP_HOURS` (default 6) is a
  minimum gap per (channel, recipient) across all its subscriptions; of several
  qualifying locations only the best-scoring is alerted (`main._select_alerts`).
  The gap is read from the subscriptions' `last_alerted_at`, so no schema
  change. Branch `claude/sad-hamilton-c965df`.
- [x] **Front-end contract.** The FastAPI JSON API is the GUI/app seam; the first
  front end (below) is built on typed `/api/public/*` and `/api/admin/*` endpoints.

## Web service (aurora.mineau.net)

Design, recommendations and the owner's open decisions:
[service-design.md](service-design.md). Phases as numbered there.

- [x] **Phase 0: public dashboard + admin skeleton** (branch
  `claude/frosty-williams-2cb76e`). Dashboard at `/`: Leaflet map of the
  visibility grid and the OVATION oval with switchable layers, Kp and its 3-day
  history/forecast, best cells, click/search/my-location point check, shareable
  links, light/dark, phone layout. Typed read-only JSON under `/api/public/`
  (`public_api.py`, `grid.py`; no database access). Admin page at `/admin`
  (`admin.py`): HTTP Basic auth, 404 unless `ADMIN_PASSWORD` is set, read-only,
  recipients masked. Not exposed publicly.
- [ ] **Not yet seen in a browser.** The page was checked from the Pi with curl
  (pages, assets and every endpoint against live NOAA/Open-Meteo data) and its
  scripts pass a syntax check, but nobody has looked at the rendered map, the
  layout on a phone or the dark theme. Do that first; expect small CSS fixes.
- [x] **Phase 1 blocker: lock the legacy endpoints** (2026-12-09). With
  `ADMIN_PASSWORD` set, `POST /subscribe`, `DELETE /unsubscribe/{recipient}`,
  `GET /subscriptions/{recipient}`, `GET /pairings`, `GET /check`,
  `POST /report`, `/docs` and `/openapi.json` need admin credentials
  (`admin.require_admin_if_enabled` on the `legacy` router) and `/health`
  shrinks to `{"status": "ok"}`. Without a password nothing changes. The
  switch is `ADMIN_PASSWORD`, not the `PUBLIC_BASE_URL` the design doc
  suggested: one setting fewer. `/redoc` is gone.
- [~] **Phase 1: go public read-only.** Done in the app (2026-12-09): the
  Content-Security-Policy on both pages (**not yet checked in a browser**: a
  blocked resource shows in the console), SQLite WAL. Still to do, needs the
  owner (DNS, sudo): Cloudflare Tunnel with a path allowlist, edge cache rule
  for `/api/public/*`, `--proxy-headers`, `TWILIO_VALIDATE_SIGNATURE=true`,
  and `ADMIN_PASSWORD` in the live `.env`.
- [ ] **Phase 2: admin actions** (create/deactivate subscriptions, finish inReach
  pairing by row id, test send, reload calibration) with a CSRF header check and
  an audit log; `AlertLog` gets `delivery_status`/`delivery_error` so the admin
  page can show failed sends (today only "decided to alert" is stored).
- [ ] **Phase 3: public email sign-up** — `Recipient` table, double opt-in,
  hashed manage/unsubscribe tokens, caps, privacy page. Needs a sending domain
  with SPF/DKIM.
- [x] **Phase 4: scale the checker** (2026-12-09). `openmeteo.py`: one rate
  limiter for every Open-Meteo caller (500 coordinates a minute per host; the
  grid's own 400/min limiter is gone) and `HourlyCache`, a per-coordinate
  hourly forecast kept for 1 h. Each cycle fetches the expired forecasts of all
  subscriptions in one batch (`AuroraChecker.prefetch`), then every check
  reads the cache. A subscription costs 3 coordinates an hour (72 a day)
  instead of every cycle (288 a day): about 100 subscriptions on the free
  10,000 a day, less what the dashboard uses. A failed refresh reuses the
  older forecast. Checked once against live Open-Meteo (72 hourly steps, 3
  calls for one location). 1 h (was 3 h in the first version, review 2026-12-10): HRRR updates hourly
  and a 3 h old run could miss a clearing for up to 3 h. Raise
  `openmeteo.FORECAST_TTL_S` if the day's allowance gets tight.
  - [ ] Nothing counts the **daily** 10,000 or hourly 5,000 allowance; only
    the per-minute rate is limited. Add a day counter (and show it on the
    admin page) before raising the subscription count.
  - [ ] Reach sites and nearby searches still use their own clock-hour caches
    and one-day requests; moving them onto `HourlyCache` would delete code and
    let a reach site reuse a forecast for 3 h.
- [~] **Phase 5: self-hosting kit** (2026-12-09). `Dockerfile`,
  `docker-compose.yml` and [self-hosting.md](self-hosting.md): one container,
  state in `./data`, the three raster scripts run with
  `docker compose run --rm aurora python data/download_*.py`, the admin
  password, the exposure options, limits and backups. `.env.example` now has
  blank Twilio lines, so an unedited copy is collect-only (the placeholders
  used to count as "configured"). Still open:
  - [x] Licence: MIT, added on `main` on 2026-12-09 (`fa89ac4`, after this
    branch was cut; the branch gets the file when it is merged).
  - [ ] Instance settings from the design doc (`INSTANCE_NAME`, contact
    address on the page) are not built; the map box is already a setting.
  - [ ] No published image: self-hosters build locally (a few minutes on a Pi).
  - [ ] **The image has never been built to the end.** A test build on the Pi
    was stopped during dependency install because it loaded the machine
    (SD-card I/O); it had pulled the base image and resolved the lock, and
    was building `timezonefinder` from source, which may need a C compiler
    the slim image lacks. Build it once on a machine that can take the load
    and fix the Dockerfile if that step fails.
- [x] **Fine map for people on the ground** (2026-12-09). The coarse cells could
  not answer "where within 3 h should I go". Now: every factor is a map layer;
  the light-pollution layer is the raster itself (`/api/public/lightpollution.png`,
  ~10 km); and "Best spots within 3 h" on a checked point scores the ~25 km reach
  lattice around it (`nearby.py`, `/api/public/nearby`) with local cloud.
  Approximations: flat poleward horizon, poleward cloud from the neighbouring
  site, one AOD value for the area, straight-line drive times.
- [ ] **Nearby search budget.** ~150 Open-Meteo calls per uncached search, capped
  at 40 searches a day for the whole server. Fine for a tailnet; a public site
  needs a paid Open-Meteo plan, a coarser lattice, or a shared tile cache.
- [x] **Fine elevation layer** (2026-12-09). `data/download_elevation.py` builds a
  0.1° raster from the Mapzen/AWS terrain tiles; the map draws it
  (`/api/public/elevation.png`) and nearby searches read site elevations from it
  instead of the API. Alert checks still use the Open-Meteo point value.
- [x] **Poleward horizon raster** (2026-12-09). `data/download_horizon.py` computes
  each 0.1° cell's typical poleward horizon (median over an 8 × 8 lattice, the
  point check's 2–20 km samples) from zoom-7 terrain tiles, for the map box. The
  Terrain layer draws it (`/api/public/horizon.png`) and nearby sites are scored
  with it instead of a flat horizon. The coarse grid still assumes flat.
- [x] **Best viewpoint per cell** (2026-12-09). "Best spots within 3 h" no longer
  scores the 25 km lattice node: `nearby.viewpoint` picks, among the 0.1° raster
  cells inside each lattice cell, the lowest poleward horizon (anything under 2°
  counts as clear, since extinction dominates there), then the lowest Bortle,
  and the page lists its coordinates. Same Open-Meteo budget (one cloud
  coordinate per cell, now at the viewpoint). Around Salt Lake City: 29 of 148
  nodes had a horizon over 2°, 3 viewpoints do; mean Bortle 0.8 class darker.
- [ ] **Viewpoint limits.** The choice sees only the three rasters: it has no
  lakes, roads, land ownership or closures, and a dark flat lake wins (it puts
  spots on the Great Salt Lake; only cells at or below sea level are skipped).
  It also favours summits. Needs a land/water mask and a road-distance layer,
  or a curated site list. Reach *alerts* (`reach.py`) still use the bare node.
- [ ] **Horizon raster limits.** ~1 km tile pixels smooth narrow ridges (angles
  read low) and a cell median hides the valley-floor/summit difference, at
  0.1° (~10 km) per value. A finer DEM is the next step if it matters.
- [ ] **Map approximations** (`grid.py` docstring): flat poleward horizon,
  cell-centre cloud for both lines of sight, median-of-five Bortle, default PWV.
  Fine at 2.5° × 5°; revisit if the grid gets finer ("where to go tonight").
- [ ] **Map tiles**: the prototype uses OpenStreetMap's public tile servers
  (light use only) and darkens them with a CSS filter in the dark theme. Pick a
  provider with fitting terms before the site is public.
- [ ] **Place search writes to `geocode_cache.pkl`** on every new name (bounded
  by the 500/day budget, but it is a pickle rewritten whole each time). Move the
  geocode cache to SQLite before public sign-up.
- [ ] **Dashboard colour ramps were chosen by hand** (one hue per layer, light
  and dark variants); not run through a colour-vision check.

## Risks

- **The inReach channel scrapes an undocumented legacy page.** Garmin's emails
  now link to `inreachlink.com` → `messenger.garmin.com` (a Next.js app we can't
  script); we use the legacy `explore.garmin.com/textmessage/txtmsg` page for the
  same token and its JSON endpoints (`NonExploreUserTxtMsg` / `TxtMsg`). **If
  Garmin retires that page, or changes its hidden inputs or `replyCommon.init`,
  the channel breaks.** Mitigations: a page without the expected pieces raises
  "page format changed" (logged with the start of the page); anything but HTTP
  200 + `"Success": true` is a failure, logged with the first 500 chars;
  `NTFY_URL` gets a notice; the cooldown stops repeat attempts. Test with a real
  device before each trip. Reply-link tokens and conversation ids are
  capabilities (anyone holding one can message the device), so ntfy notices mask
  them.

## Engineering / cleanup

- [x] **OVATION interpolator rebuilt per call.** Now the fitted interpolator is
  cached (not just the JSON) and the grid fill is vectorized (`ovation.py`).
- [x] **Datetime hygiene.** All DB timestamps standardized on a naive-UTC helper
  (`db.utcnow`); deprecated `datetime.utcnow()` removed (matters on Python 3.14).
- [x] **Checks lost to connect timeouts** (2026-12-09). The Pi's journal showed
  84 failed cycles from 20 Nov to 9 Dec, 78 of them a connect timeout or DNS
  failure reaching Open-Meteo; a failed check logs no snapshot. The checker's
  HTTP client now retries connection set-up twice (`aurora.py`). Still open:
  a truncated NOAA JSON body (6 cycles) fails the cycle rather than reusing the
  previous Kp/OVATION.
- [x] **Lint, type check and CI** (2026-12-10). ruff, pyrefly, import-linter
  contracts for the layer rules, strict pytest and GitHub Actions (tests on
  3.11–3.14, a Docker build, code quality, a monthly lock upgrade), ported from
  `jmineau/python-template`. Test fixtures now dispose their SQLite engines.
- [ ] Pin the clock in `test_hours_best_timezone_and_cache` to an evening in
  Utah. Near dawn the outlook correctly returns fewer than the eight hours
  the test expects.
- [x] **Remove the pyrefly baseline** (2026-12-10). All 129 baselined type errors
  fixed, most by declaring the `db.py` models with SQLAlchemy 2.0 `Mapped[...]` /
  `mapped_column` (same schema); `just type-check` now runs without a baseline.
- [ ] **Releases for self-hosters.** No version tags or changelog yet: a
  self-hoster tracks `main`. Tag releases (and publish the image) once others run it.
- [x] **Documentation site** (2026-12-10). Sphinx + MyST pages in `docs/`,
  published to GitHub Pages (https://jmineau.github.io/aurora/) by the
  Documentation workflow; the README's detailed sections moved there.
- [x] **Configurable bind address.** `HOST` / `PORT` settings (default
  `0.0.0.0:8000`) instead of a hardcoded port — 8000 collides with Pi-hole's web UI.

## Deployment / running it

- [x] **Raspberry Pi + Tailscale deploy guide** — systemd service, tailnet access,
  optional Tailscale Funnel for the public webhook. See
  [deploy-raspberry-pi.md](deploy-raspberry-pi.md).
- [ ] **Run it for real (this season).** Deploy to the Pi, subscribe the N-Utah
  site, start accumulating snapshots + labels. Mid-latitude + solar max = events
  can happen any night now, so this is live, not off-season.
- [x] **Optional: run collect-only without Twilio.** Twilio creds are now
  all-or-none; with none, snapshots log every cycle and alerts are logged, not
  texted (`settings.sms_enabled`, `/health` reports it). Partial config fails at
  startup. Free alternative to SMS: the email channel (above); ntfy/Pushover
  would be one more `Notifier`.
- [x] **SMS cost and opt-out.** The alert is one GSM-7 line (<=160 chars, one
  segment; a degree sign or em-dash used to force UCS-2 and double the cost), and
  `/sms/inbound` honours STOP/START/HELP keywords (deactivate, never delete).

---

## Done

- **Lost cycles (issues #24, #25, #26; 2026-12-21).** The check job ran with
  APScheduler's 1 s misfire grace, so a late run was skipped (twice in the live
  log); it now runs late, coalesced, and once at start-up. A failed or
  truncated NOAA download (Kp on 2026-12-18) failed every check of the cycle;
  OVATION and Kp now keep their last value for a while. The reach clear-sky
  screen assumed 20 mm PWV, so sites in drier air scored above their "best
  case" and were dropped; it now assumes 0.
- **SWPC Kp feed parsing bug.** `kp.py` assumed list-of-lists (`entry[1]`); the
  feed returns dicts (`estimated_kp`). This crashed every live check. Fixed +
  regression-tested (`_parse_latest_kp`).
- **Weather PWV IndexError.** Missing PWV series was indexed out of range, also
  crashing live checks. Guarded (`_extract_pwv`) + tested.
