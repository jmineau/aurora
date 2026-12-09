# Roadmap & known issues

Working list of things we want to handle, so they don't get lost. Ordered by
impact within each section. Check items off as they land and add a one-line note
(PR/commit) next to completed ones. New findings go here first.

Legend: `[ ]` todo · `[~]` in progress · `[x]` done

---

## Headline features

- [~] **Calibration loop (ground truth → fitted probabilities).** Replace
  hand-tuned weights with a fitted, calibrated `P(visible)`. See the full design
  in [AGENTS.md](../AGENTS.md#calibration-the-headline-feature--design-in-progress).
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
  production (public webhook writes to the DB); a Y/N reply currently attributes
  to the most recent *alerted* snapshot for the recipient (phone or inReach conversation)
  — ambiguous when it has several locations alerted in the same window (refine
  later).

- [x] **Viewing geometry — biggest accuracy win.** OVATION was sampled overhead;
  now projected from the *poleward* oval onto the observer's sky (`geometry.py`).
  - [x] Sample OVATION *poleward* of the observer (`ovation.sample_poleward_profile`).
  - [x] Elevation angle of the ~110 km emission layer above the horizon; gate on it
    (`geometry.elevation_angle` / `visible_aurora`); `f_ovation` uses the visible
    probability. Emission height is configurable (`AURORA_EMISSION_KM`).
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
    acts only in the geometry, as a soft edge (`geometry.terrain_clearance`: 0 at
    the ridge line, 1 once the 110 km layer clears it by 2°). `WEIGHT_HORIZ`
    defaults to **0**, so `f_horiz` is still computed, logged and available to
    the calibration fit (prior 0) but no longer multiplies the score. **An
    existing `.env` that sets `WEIGHT_HORIZ=0.5` keeps the old double-count — set
    it to 0 or remove the line.**
  - [ ] Still open: van Rhijn limb brightening (partly offsets extinction for a
    thin layer); 630 nm red aurora at 200–400 km is visible farther and
    extinguished less than the green line assumed here; AACGM instead of the
    centred dipole.

- [ ] **Reach: "worth the drive" alerts** (design only, nothing built). Many
  people will drive for aurora, but a subscription is one point. Cloud varies
  most across a ~3 h drive; OVATION probability and the poleward horizon vary
  with latitude (about 2.5° north in 3 h); Bortle and elevation are static;
  Kp and the moon are the same everywhere. So reach is mostly a loop over
  candidate points. Plan, in order:
  1. A subscription gets a home point plus `max_drive_minutes`. Each cycle the
     server scores candidate sites inside that radius and alerts on the best.
     Drive time starts as straight-line distance × ~1.4; real drive times (a
     free OSRM table lookup) come later.
  2. Candidate sites: a coarse grid (~25 km) or a curated list. Compute Bortle,
     elevation and horizon once and cache them (like the per-subscription static
     factors). Only cloud and AOD are fetched each cycle, batched (Open-Meteo
     accepts many coordinates per request). Scoring stays in `score.py`.
  3. Distance penalty: a farther site must score higher, e.g. the threshold
     rises by some points per hour of driving. This is the "worth the drive"
     decision; `threshold` keeps meaning percent chance at the site.
  4. Alert text stays one 160-char line naming the best site, drive time and
     the home score, e.g. `Aurora: Logan UT (1h20) 62%. SLC 15%. Kp 6.3,
     01:10-01:40 MST. Saw it? Reply Y or N`. A Y/N reply labels the site
     visited, which also widens the calibration data beyond one point.
  Open questions: how to attribute a reply to a site when several were
  suggested (link to the best-scoring snapshot of the latest alert); the
  per-recipient send cap (see Extensibility) matters more with many sites.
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
  fixes it at 0. The report prints corr(log f_kp, log f_ovation) and says when
  Kp has effectively been dropped. Decide with real labels: compare CV Brier
  with and without `--drop kp`.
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
    `1/sin(elev)` capped at 4, random overlap, never more than total cover), at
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
- [ ] **Nowcast, not forecast.** Alerts only fire during *current* darkness → little
  lead time. Decide whether "will it be good tonight?" is a target product.

---

## Extensibility (deferred — do when the need arrives, not before)

Design principle and the clean seams are documented in
[AGENTS.md](../AGENTS.md#extensibility--design-for-future-upgrades). Keep the code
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
- [ ] **Per-recipient send cap.** The cooldown is per *subscription*: an inReach
  subscribed at several locations can get one alert per location in the same
  night, each billed. Add a per-recipient minimum gap if that happens.
- [ ] **Front-end contract.** The FastAPI JSON API is already the GUI/app seam; keep
  endpoints Pydantic-typed. Trigger: when a web GUI or mobile app is started.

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

- **SWPC Kp feed parsing bug.** `kp.py` assumed list-of-lists (`entry[1]`); the
  feed returns dicts (`estimated_kp`). This crashed every live check. Fixed +
  regression-tested (`_parse_latest_kp`).
- **Weather PWV IndexError.** Missing PWV series was indexed out of range, also
  crashing live checks. Guarded (`_extract_pwv`) + tested.
