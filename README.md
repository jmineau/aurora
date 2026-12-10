# Aurora Alert Server

[![Tests](https://github.com/jmineau/aurora/actions/workflows/tests.yml/badge.svg)](https://github.com/jmineau/aurora/actions/workflows/tests.yml)
[![Code Quality](https://github.com/jmineau/aurora/actions/workflows/quality.yml/badge.svg)](https://github.com/jmineau/aurora/actions/workflows/quality.yml)
[![codecov](https://codecov.io/gh/jmineau/aurora/branch/main/graph/badge.svg)](https://codecov.io/gh/jmineau/aurora)
[![Python 3.11–3.14](https://img.shields.io/badge/python-3.11%E2%80%933.14-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Pyrefly](https://img.shields.io/badge/types-pyrefly-blue.svg)](https://pyrefly.org)

A Python server that alerts you when there's a good chance of seeing the aurora
borealis at one or more locations.  Conditions are evaluated on a configurable
schedule using a physics-motivated composite visibility model that goes well
beyond simple geomagnetic indices.

Alerts go out by **SMS** (Twilio, the everyday channel), by **email** (SMTP,
free), or to a **Garmin inReach** satellite messenger (for trips out of cell
range).  Every alert is one short line that fits a single SMS segment and a
single inReach message:

```
Aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. Saw it? Reply Y or N
```

Y/N replies on any channel are stored as ground truth to calibrate the model.

The server also serves a **public dashboard** at `/` (a map of where the aurora
can be seen right now) and an optional **admin page** at `/admin`. See
[Dashboard and admin page](#dashboard-and-admin-page). The plan for running it
as a public service is in [docs/service-design.md](docs/service-design.md).

## How the scoring model works

The visibility score (0–100) is a **weighted product** of nine independent
atmospheric and geophysical factors.  Each factor is converted to a
transmittance value in [0, 1], then raised to a configurable weight exponent:

```
score = f_dark
      × f_ovation^w  × f_kp^w
      × f_cloud^w    × f_aod^w   × f_pwv^w
      × f_elev^w     × f_horiz^w
      × f_moon^w     × f_lp^w
      × 100
```

| Factor | Source | Physical meaning |
|---|---|---|
| `f_dark` | `astral` (local) | Hard gate – 0 in daylight, linear through twilight, 1 at night |
| `f_ovation` | NOAA SWPC OVATION Prime | Interpolated aurora probability at site (0–100 %) |
| `f_kp` | NOAA SWPC Kp 1-min | Geomagnetic activity; higher Kp → brighter, more equatorward aurora |
| `f_cloud` | Open-Meteo Forecast | Cloud transmittance; Beer-Lambert on total cover |
| `f_aod` | CAMS via Open-Meteo Air Quality | Aerosol extinction at 550 nm; airmass ≈ 2 at 30° look angle |
| `f_pwv` | Open-Meteo Forecast (`total_column_integrated_water_vapour`) | Precipitable water vapour; humidity proxy for haze and thin cloud |
| `f_elev` | Open-Meteo Elevation API | Elevation benefit; higher sites are above more of the aerosol/cloud deck |
| `f_horiz` | Open-Meteo Elevation API | Topographic horizon obstruction (8-point sampling at 20 km) |
| `f_moon` | `astral` (local) | Sky background brightness from lunar illumination |
| `f_lp` | NASA Black Marble (VIIRS, bundled) | Light pollution; Bortle class 1–9 |

Static factors (elevation, horizon, Bortle) are fetched once per subscription
and cached in the database.  Dynamic factors are re-fetched every check cycle.

## Setup

**With Docker** (any machine, including a Raspberry Pi): `cp .env.example .env`
and `docker compose up -d --build`, then build the rasters. The full "run your
own" guide, with the three raster scripts, locking the API and the ways to
expose it, is [docs/self-hosting.md](docs/self-hosting.md). The steps below are
for running from source.

### 1. Prerequisites

- Python ≥ 3.11
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- A [Twilio](https://console.twilio.com) account with a phone number, to send SMS
  alerts (optional — without it the server runs collect-only)
- For email alerts: any mailbox with SMTP and IMAP access, e.g. a dedicated Gmail
  account with an app password (optional; see [Email alerts](#email-alerts))
- For inReach alerts: an email mailbox for aurora, ideally with IMAP access
  (optional; see [Pairing an inReach](#pairing-an-inreach))

### 2. Install

```bash
git clone https://github.com/jmineau/aurora
cd aurora
uv sync                    # installs all deps + the dev tools (pytest, ruff, ...)
```

### 3. Configure

```bash
cp .env.example .env
# Edit .env – fill in the three Twilio variables to send SMS, or leave all
# three blank to run collect-only (logs a snapshot every cycle, no texts).
# Likewise INREACH_REPLY_ADDRESS (+ IMAP_*) for inReach; every channel left
# unconfigured just logs its alerts.
```

### 4. Build the Bortle light-pollution raster (one-time)

```bash
uv run python data/download_bortle.py
```

Optional, for the dashboard's fine elevation layer (about 250 small downloads,
13 MB on disk; without it that layer shows coarse cells):

```bash
uv run python data/download_elevation.py
```

And for the Terrain layer and terrain-aware "best spots" (about 1100 downloads for
the default map box, a few minutes; rerun it if you change `GRID_LAT_*`/`GRID_LON_*`):

```bash
uv run python data/download_horizon.py
```

Elevation data: Mapzen terrain tiles on the AWS Open Data registry (SRTM,
GMTED2010, ETOPO1 and others; see <https://github.com/tilezen/joerd/blob/master/docs/attribution.md>).

This downloads a ~4 MB nighttime-lights PNG from NASA NEO and writes
`data/bortle.npy` (~25 MB).  The server will start without this file but
will log a warning and use a default Bortle 4 (rural/suburban) value.

### 5. Run the server

```bash
uv run aurora-server
# or:
uv run uvicorn aurora.main:app --reload
```

The server starts on `http://localhost:8000` (set `HOST` / `PORT` in `.env` to
change it).  Interactive API docs are at `http://localhost:8000/docs`.

To run it continuously (e.g. on a Raspberry Pi over Tailscale), see
[docs/deploy-raspberry-pi.md](docs/deploy-raspberry-pi.md).

### 6. Run tests

```bash
uv run just test           # the test suite (offline), in parallel
uv run just quality-check  # lint, type check, import contracts and tests, as CI runs them
uv run pre-commit install  # once: lint and format on every commit
```

`uv run just` lists the other tasks.

## API

### Subscribe

```http
POST /subscribe
Content-Type: application/json

{
  "phone": "+12125551234",
  "locations": ["Fairbanks, AK", "Tromsø, Norway"],
  "threshold": 35
}
```

That is the SMS shorthand.  The general form names a `channel` (`"sms"`, the
default, `"email"` or `"inreach"`) and its `recipient`:

```http
POST /subscribe
Content-Type: application/json

{
  "channel": "inreach",
  "recipient": "https://inreachlink.com/Zx9_kQ2-ab7LmN4pR8sT1uV",
  "locations": ["Algonquin Provincial Park, Ontario"],
  "threshold": 35
}
```

SMS recipients must be E.164 phone numbers; email recipients are plain
addresses (`{"channel": "email", "recipient": "friend@example.com", ...}`).  For inReach, give the reply-link
token from a Garmin email (or the whole `inreachlink.com` link); aurora reads
Garmin's reply page once to find the conversation and stores the stable
conversation id as the recipient (see [Pairing an inReach](#pairing-an-inreach)).

`threshold` is the minimum visibility score (0–100) required to trigger an
alert.  Sensible starting points: 25 for high-latitude sites, 40 for
mid-latitudes.  Once a calibration has been fitted (see below) the score becomes
a calibrated **percent chance of seeing the aurora**, so the threshold reads
directly as "don't text me unless I'm at least this % likely to see it".

Add `"max_drive_minutes": 120` to also consider places within that drive of each
location; see [Worth-the-drive alerts](#worth-the-drive-alerts).

### Unsubscribe

```http
DELETE /unsubscribe/+12125551234
DELETE /unsubscribe/<inReach token or conversation id>
```

SMS subscribers can also text **STOP** (or STOPALL, UNSUBSCRIBE, CANCEL, END,
QUIT) to pause all their subscriptions, **START** to resume, and **HELP** for a
one-line description.  Subscriptions are deactivated, never deleted.

### List subscriptions

```http
GET /subscriptions/+12125551234
```

### Pending inReach pairings

```http
GET /pairings
```

inReach conversations with the aurora mailbox that no active subscription uses
yet, each with its `conversation_key`, newest `token`, sender and last message.

### Ad-hoc condition check

```http
GET /check?lat=64.2&lon=-21.9
```

Returns the current score and all factor values for the coordinate.

### Health

```http
GET /health
```

Reports the scheduler, calibration, and which channels really send:
`"channels": {"sms": true, "inreach": false, "email": false}` (false means collect-only: alerts
for that channel are logged, not sent), plus `mailbox_enabled` and
`ntfy_enabled`.

## Worth-the-drive alerts

A subscription is one point, but cloud often breaks an hour up the road.
Subscribe with `max_drive_minutes` (up to 240) and each
location becomes a home point: every cycle the server also scores sites on a
~25 km grid within that drive and, when one is worth it, alerts on that site
instead of home:

```
Aurora: Logan UT 41.92,-111.81 (1h20) 62%. SLC 15%. Kp 6.3, 01:10-01:40 MST. Saw it? Reply Y or N
```

That is the site (nearest town, or e.g. `85km NNE` if it has no name), its
coordinates, the estimated drive, the chance there, then the chance at home.
A Y/N reply is recorded for the site.

- Drive time is an estimate: straight-line distance × 1.4 at 80 km/h. The grid
  knows nothing about roads, water or land access; check the coordinates.
- A farther site must score higher: the threshold rises by
  `REACH_PENALTY_PER_HOUR` points (default 10) per hour of driving, and the
  site must beat the home score by the same margin.
- Still one alert per recipient per `RECIPIENT_ALERT_GAP_HOURS`.
- Cloud and aerosol for the sites come from Open-Meteo in batched requests,
  only at night and only when the aurora forecast could make a site qualify.

## Dashboard and admin page

Open `http://<host>:<port>/` for the dashboard. It needs no configuration:

- a map of the **visibility score** on a coarse grid, with the **auroral oval**
  (NOAA OVATION) drawn over it, and switchable layers for each input: the aurora in view,
  cloud, darkness, light pollution, moonlight, haze and elevation;
- current **Kp**, how far toward the equator the oval reaches, and whether the
  model is calibrated;
- **click the map**, search for a place, or use your location for a full check
  at that point, with a bar per factor showing what limits the score;
- **"Best spots within 3 h"** on a checked point: a fine grid (about 25 km) of the
  area within a three-hour drive, coloured by any layer. Each cell is scored at
  the place in it with the lowest horizon toward the pole and then the darkest
  sky (from the rasters), and the best ones are listed with their coordinates,
  score and estimated drive time. The choice knows nothing about roads, lakes
  or access;
- the light-pollution, elevation and terrain-horizon layers drawn from rasters (about 10 km per pixel);
- the best cells on the map right now, and a chart of Kp over the last three
  days with NOAA's three-day forecast;
- light and dark themes; works on a phone.

It is plain HTML, CSS and JavaScript in `src/aurora/static/` (Leaflet from a
CDN, no build step) and reads only these endpoints, which never touch the
database and so cannot return subscriber data:

| Endpoint | Returns |
|---|---|
| `GET /api/public/conditions` | Kp, OVATION summary, calibration status |
| `GET /api/public/grid` | The visibility grid (score, aurora in view, cloud, darkness, light pollution, moonlight, haze, elevation per cell) |
| `GET /api/public/oval` | The OVATION oval thinned to 2° cells |
| `GET /api/public/point?lat=&lon=` | A full check at one point, rounded to 0.1° |
| `GET /api/public/nearby?lat=&lon=` | Sites on a ~25 km grid within a 3 h drive of a point, scored with local cloud (about 150 Open-Meteo calls when nothing is cached; 40 searches a day) |
| `GET /api/public/lightpollution.png?theme=` | The Bortle raster (~10 km) as a map overlay |
| `GET /api/public/elevation.png?theme=` | The elevation raster (~10 km) as a map overlay, if built |
| `GET /api/public/horizon.png?theme=` | Terrain height toward the pole (~10 km cells, map box only), if built |
| `GET /api/public/kp-outlook` | Observed and predicted 3-hourly Kp |
| `GET /api/public/locate?q=` | Coordinates of a place name |

The grid is built on demand and cached for 15 minutes; with nobody
looking at the map the server does no grid work. Its cloud and aerosol forecast
is fetched from Open-Meteo in batches, paced to stay inside the free tier's
per-minute limit, and reused for six hours. **The first
request after a restart answers "the map is being prepared" for about a
minute** while that happens (the page retries by itself). A checked point also shows **tonight, hour by hour**: an outlook for the coming
night from NOAA's 3-hourly Kp forecast and the hourly cloud forecast, with the
best hour named. It is rougher than the live score (there is no forecast of the
OVATION map, so a Kp-driven oval model stands in) and alerts do not use it.
Point checks and
place searches are cached and have a per-minute and per-day budget for the
whole server (constants in `public_api.py`).

The **admin page** is off unless `ADMIN_PASSWORD` is set (every admin URL then
answers 404). With it set, `/admin` asks for the user name `admin` and that
password (HTTP Basic auth, so use it only over HTTPS or your tailnet) and shows
service health, channel status, subscriptions with recipients masked, pending
inReach pairings and recent alerts. It is read-only for now.

```bash
# .env: at least 12 characters; generate one with
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
ADMIN_PASSWORD=...
```

**Setting `ADMIN_PASSWORD` also locks the JSON API below.** `/subscribe`,
`/unsubscribe/…`, `/subscriptions/…`, `/pairings`, `/check`, `/report`, `/docs`
and `/openapi.json` then need the same admin credentials
(`curl -u admin:... `), and `/health` answers only `{"status": "ok"}` without
them. Without a password they are open to anyone who can reach the port, which
is only acceptable on a private network. `/`, `/static/`, `/api/public/` and
the Twilio webhook `/sms/inbound` are always open. **Set `ADMIN_PASSWORD`
before putting a public address in front of the server**, and read
[docs/service-design.md](docs/service-design.md).

The two pages send a Content-Security-Policy (own files, Leaflet from unpkg,
OpenStreetMap tiles; no inline script). The database runs in SQLite WAL mode,
so `aurora.db-wal` and `aurora.db-shm` sit next to `aurora.db`: back up with
`sqlite3 aurora.db ".backup copy.db"` or copy all three files.

## Email alerts

A free alternative to SMS while that is being sorted out.  Alerts go out over
SMTP from a mailbox you own; replies come back to it.

1. Use a dedicated mailbox.  For Gmail: turn on 2-step verification, then create
   an app password (Google Account → Security → App passwords).
2. Set `SMTP_HOST=smtp.gmail.com`, `SMTP_USER` and `SMTP_PASSWORD` (the app
   password).  To read replies, set `IMAP_HOST=imap.gmail.com`, `IMAP_USER` and
   `IMAP_PASSWORD` to the same account.  Restart the server.
3. Subscribe with `{"channel": "email", "recipient": "friend@example.com", ...}`.

Each alert is a one-line email titled "Aurora alert".  If the recipient replies
starting with Y or N, the mailbox poller records it as an observation
(`source="email_reply"`) linked to their latest alert; mail from anyone else is
left alone.  With no `SMTP_HOST`, email alerts are logged instead of sent.

## Pairing an inReach

Garmin gives an inReach no phone number or email address.  But every email
from the device or the Garmin Messenger app carries a reply link,
`https://inreachlink.com/<token>`, and aurora replies through Garmin's legacy
reply page for that link.  The token changes with every message; the
conversation behind it (device ↔ aurora mailbox) does not, so aurora stores the
conversation and keeps its newest token up to date.  Setup, once:

1. Create a mailbox for aurora (any IMAP account; a dedicated one is best) and
   set `INREACH_REPLY_ADDRESS` to its address and the `IMAP_*` variables to its
   login.  Restart the server.
2. From the inReach or the Garmin Messenger app, send any message (e.g.
   "pair") to that address.
3. Within `IMAP_POLL_SECONDS` aurora extracts the token from the
   `inreachlink.com` link, reads Garmin's reply page, logs
   `inReach pairing request: conversation ..., token ...` and lists it at
   `GET /pairings`.  (Without IMAP, open the email yourself and copy the
   `inreachlink.com` link.)
4. Subscribe with `{"channel": "inreach", "recipient": "<that token or link>", ...}`.

Keep the mailbox polled while you travel: every message you send from the
device refreshes the conversation's newest token, and alerts reply to the most
recent message.

Each message an inReach receives counts against its Garmin plan, so aurora sends
at most one alert per subscription per `ALERT_COOLDOWN_HOURS`, at most one per
recipient per `RECIPIENT_ALERT_GAP_HOURS` (the best-scoring location when
several qualify), and never sends confirmations back.  Reply **Y** or **N** from the device after an alert to log
whether you saw it.  Garmin's reply page is undocumented and scraped, and may
change: a failed send is logged with Garmin's response, and if `NTFY_URL` is set
a one-line notice is posted there.  Send a test alert with the real device
before each trip.

## .env configuration reference

| Variable | Default | Description |
|---|---|---|
| `TWILIO_ACCOUNT_SID` | _(blank)_ | From the Twilio Console. Set all three Twilio vars or none |
| `TWILIO_AUTH_TOKEN` | _(blank)_ | From the Twilio Console |
| `TWILIO_FROM_NUMBER` | _(blank)_ | Your Twilio number in E.164 format |
| `TWILIO_VALIDATE_SIGNATURE` | `false` | Check `X-Twilio-Signature` on `/sms/inbound`; set `true` in production |
| `INREACH_REPLY_ADDRESS` | _(blank)_ | The aurora mailbox inReach devices message. Blank = inReach alerts are logged, not sent. Garmin's page normally names the reply address; this is the fallback |
| `INREACH_BASE_URL` | `https://explore.garmin.com` | Host of Garmin's legacy reply page (point at a test server in development) |
| `INREACH_TIMEOUT_SECONDS` | `20` | HTTP timeout for Garmin page reads and sends |
| `SMTP_HOST` | _(blank)_ | Outgoing mail server for email alerts. Set host, user and password together, or none (email is then logged, not sent) |
| `SMTP_PORT` | `587` | STARTTLS port; `465` uses implicit TLS |
| `SMTP_USER` | _(blank)_ | SMTP login |
| `SMTP_PASSWORD` | _(blank)_ | SMTP password (an app password for Gmail) |
| `SMTP_FROM` | _(blank)_ | From and Reply-To address; defaults to `SMTP_USER` |
| `IMAP_HOST` | _(blank)_ | Aurora mailbox server. Set host, user and password together, or none |
| `IMAP_PORT` | `993` | IMAP over TLS port |
| `IMAP_USER` | _(blank)_ | Mailbox login |
| `IMAP_PASSWORD` | _(blank)_ | Mailbox password (an app password for Gmail/Fastmail) |
| `IMAP_FOLDER` | `INBOX` | Folder to read Garmin mail and email-subscriber replies from |
| `IMAP_POLL_SECONDS` | `120` | How often the mailbox is checked |
| `NTFY_URL` | _(blank)_ | ntfy topic URL; a failed alert posts a one-line notice here |
| `ADMIN_PASSWORD` | _(blank)_ | Turns on the admin page at `/admin` (HTTP Basic auth) and puts the JSON API and `/docs` behind the same credentials. At least 12 characters. Blank = admin URLs answer 404 and the JSON API is open |
| `GRID_LAT_MIN` / `GRID_LAT_MAX` / `GRID_LAT_STEP` | `27.5` / `70` / `2.5` | Latitude range and cell height of the map grid |
| `GRID_LON_MIN` / `GRID_LON_MAX` / `GRID_LON_STEP` | `-167.5` / `-52.5` / `5` | Longitude range and cell width. The grid is capped at 1,000 cells; each cell costs Open-Meteo calls |
| `HOST` | `0.0.0.0` | Server bind address |
| `PORT` | `8000` | Server port |
| `CHECK_INTERVAL_MINUTES` | `30` | How often the scheduler runs |
| `ALERT_COOLDOWN_HOURS` | `6` | Minimum gap between alerts per subscription |
| `RECIPIENT_ALERT_GAP_HOURS` | `6` | Minimum gap between alerts to one recipient across all its subscriptions; when several locations qualify, only the best-scoring one is sent |
| `REACH_PENALTY_PER_HOUR` | `10` | Worth-the-drive alerts: score points a site must gain per hour of driving |
| `DATABASE_URL` | `sqlite:///aurora.db` | SQLAlchemy database URL |
| `OPENTOPOGRAPHY_API_KEY` | _(optional)_ | Reserved for future SRTM horizon refinement |
| `WEIGHT_OVATION` | `1.0` | Factor weight exponent – OVATION probability |
| `WEIGHT_KP` | `0.5` | Factor weight exponent – Kp index |
| `WEIGHT_CLOUD` | `1.5` | Factor weight exponent – cloud cover |
| `WEIGHT_AOD` | `1.0` | Factor weight exponent – aerosol optical depth |
| `WEIGHT_ELEV` | `0.3` | Factor weight exponent – site elevation |
| `WEIGHT_MOON` | `0.5` | Factor weight exponent – lunar illumination |
| `WEIGHT_LP` | `0.5` | Factor weight exponent – light pollution |
| `WEIGHT_PWV` | `0.3` | Factor weight exponent – precipitable water |
| `WEIGHT_HORIZ` | `0.0` | Factor weight exponent – poleward horizon. 0 because the horizon is already applied in the viewing geometry |

## Getting credentials

**Twilio**
1. Sign up at https://twilio.com
2. Get a phone number (trial accounts can text verified numbers for free)
3. Copy Account SID, Auth Token, and your Twilio number into `.env`

**Garmin inReach**: no account or key; see [Pairing an inReach](#pairing-an-inreach).

**OpenTopography** _(optional – reserved for a future higher-resolution horizon calculation)_
1. Register at https://portal.opentopography.org/requestApiKey
2. Add `OPENTOPOGRAPHY_API_KEY=<your key>` to `.env`

## License

MIT, see [LICENSE](LICENSE). You are welcome to run your own copy. If you
host it publicly, please credit the project with a link back to
https://github.com/jmineau/aurora.
