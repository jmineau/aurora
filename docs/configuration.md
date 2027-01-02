# Configuration

Every setting is an environment variable, normally kept in `.env` next to
`docker-compose.yml` (or in the checkout, when running from source).
`.env.example` lists them all with comments; copy it to start:

```bash
cp .env.example .env
```

With nothing filled in, the server is **collect-only**: it serves the
dashboard, logs a conditions snapshot every cycle, and logs each alert it would
have sent instead of sending it. Each channel switches on when its group of
variables is complete; setting only part of a group is an error at start-up.
`GET /health` reports which channels really send.

Restart the server after changing `.env`.

## Channels

| Variable | Default | Description |
|---|---|---|
| `TWILIO_ACCOUNT_SID` | _(blank)_ | From the Twilio Console. Set all three Twilio variables or none |
| `TWILIO_AUTH_TOKEN` | _(blank)_ | From the Twilio Console |
| `TWILIO_FROM_NUMBER` | _(blank)_ | Your Twilio number in E.164 format, e.g. `+12125551234`. With anything else here (a placeholder such as `+1XXXXXXXXXX`) SMS stays collect-only, and the server says so when it starts |
| `TWILIO_VALIDATE_SIGNATURE` | `true` | Refuse `/sms/inbound` requests that Twilio did not sign (all of them when Twilio is not configured). `false` is for local testing only |
| `SMTP_HOST` | _(blank)_ | Outgoing mail server for email alerts. Set host, user and password together, or none |
| `SMTP_PORT` | `587` | STARTTLS port; `465` uses implicit TLS. The server's certificate is checked either way |
| `SMTP_USER` | _(blank)_ | SMTP login |
| `SMTP_PASSWORD` | _(blank)_ | SMTP password (an app password for Gmail) |
| `SMTP_FROM` | _(blank)_ | From and Reply-To: an address, or a name and an address (`OpenNight <aurora@example.net>`) for mail apps to show the name; defaults to `SMTP_USER` |
| `SMTP_TIMEOUT_SECONDS` | `20` | SMTP connection timeout |
| `IMAP_HOST` | _(blank)_ | The aurora mailbox, read for email replies and inReach messages. Set host, user and password together, or none |
| `IMAP_PORT` | `993` | IMAP over TLS; the server's certificate is checked |
| `IMAP_USER` | _(blank)_ | Mailbox login |
| `IMAP_PASSWORD` | _(blank)_ | Mailbox password (an app password for Gmail or Fastmail) |
| `IMAP_FOLDER` | `INBOX` | Folder to read |
| `IMAP_POLL_SECONDS` | `120` | How often the mailbox is checked |
| `INREACH_REPLY_ADDRESS` | _(blank)_ | The aurora mailbox that inReach devices message. Blank = inReach alerts are logged, not sent |
| `INREACH_BASE_URL` | `https://explore.garmin.com` | Host of Garmin's reply page (point it at a test server in development) |
| `INREACH_TIMEOUT_SECONDS` | `20` | HTTP timeout for Garmin page reads and sends |
| `VAPID_PRIVATE_KEY` | _(blank)_ | The private half of this server's key pair for [notifications from the site](channels.md#notifications-from-the-site); `opennight push-keys` prints a new pair. Set the three `VAPID_` variables together, or none: without them the member page offers no notifications |
| `VAPID_PUBLIC_KEY` | _(blank)_ | The public half, which a member's browser gets when it turns notifications on |
| `VAPID_SUBJECT` | _(blank)_ | How a push service reaches the host about them: `mailto:you@example.net`, or an `https://` address |
| `NTFY_URL` | _(blank)_ | An [ntfy](https://ntfy.sh) topic URL; each failed alert posts a one-line notice there, and so does a run of three checks that could score no place |

## Alerting

| Variable | Default | Description |
|---|---|---|
| `CHECK_INTERVAL_MINUTES` | `30` | How often every subscription is scored, starting at start-up. OVATION updates about every 30 minutes, so 15 is the useful minimum |
| `ALERT_COOLDOWN_HOURS` | `6` | Minimum gap between alerts for one subscription |
| `RECIPIENT_ALERT_GAP_HOURS` | `6` | Minimum gap between alerts to one recipient across all their subscriptions |
| `REACH_PENALTY_PER_HOUR` | `10` | [Worth the drive](alerts.md#worth-the-drive): score points a site must gain per hour of driving |
| `OSRM_URL` | `https://router.project-osrm.org` | [OSRM](https://project-osrm.org/) server asked for the road nearest each drive site and the drive time from home. It is sent the subscription's coordinates and its sites'. The default is the public demo server: non-commercial use, at most one request a second, no uptime promise. Blank turns the road check off and drive times become straight-line estimates |

## Server

| Variable | Default | Description |
|---|---|---|
| `HOST` | `0.0.0.0` | Bind address when running from source |
| `PORT` | `8000` | Port when running from source |
| `DATABASE_URL` | `sqlite:///aurora.db` | SQLAlchemy database URL. Use an absolute path for a long-running service (`sqlite:////home/pi/opennight/aurora.db`, four slashes) |
| `ADMIN_PASSWORD` | _(blank)_ | Turns on the [admin page](admin.md) and puts the private JSON API behind the same password. At least 12 characters |
| `ADMIN_EMAIL` | _(blank)_ | The email address of the member who hosts this instance. With `PUBLIC_BASE_URL` set, that member's sign-in [opens the admin page](admin.md#opening-it-with-your-own-sign-in) too, and only that member can set a place's [threshold](alerts.md) below 1. It does not open the private JSON API |
| `PUBLIC_BASE_URL` | _(blank)_ | The address people open this server at, e.g. `https://aurora.example.net`, with no path. Turns on the [member page](alerts.md#changing-your-alerts) at `/account`; the links it mails start with this, and the dashboard opened at this address links to the page. Alert emails then get a link and headers that [stop them](alerts.md#stopping); a mail program's own "unsubscribe" button needs this address to be `https://` and reachable from the internet. Blank = `/account` and `/api/member/` answer 404 |
| `PHOTO_DIR` | _(blank)_ | A folder for the photos members attach to their reports: one JPEG per report, at most 3 MB each and 200 per member (600 MB a member at the most). Blank = no photos. The folder must exist and be writable by the server, which never creates it: if it is on a drive that is not mounted, uploads are refused. For that, name a folder below the mount point, not the mount point itself. In Docker, use a folder inside the mounted `data/` (`/app/data/photos`). The photo folder is better left out of a backup, which keeps a photo after its member removed or replaced it; [Self-hosting](self-hosting.md) says what a lost folder costs. Members can share a photo, which lists it in `public.json` in this folder and shows it on the dashboard's map and in the gallery with its place blurred to about 50 km; `opennight photos` (`list`, `remove NAME`, `bar ADDRESS`, `allow ADDRESS`) is the host's way to take one down, and `bar ADDRESS` closes the account of someone who broke the photo rules |
| `GRID_LAT_MIN` / `GRID_LAT_MAX` / `GRID_LAT_STEP` | `27.5` / `70` / `1` | Latitude range and cell height of the dashboard grid |
| `GRID_LON_MIN` / `GRID_LON_MAX` / `GRID_LON_STEP` | `-167.5` / `-52.5` / `1` | Longitude range and cell width. At most 6000 cells; each costs the server a few milliseconds every 15 minutes while someone looks at the map |

With Docker, three more variables in `.env` are read by `docker-compose.yml`,
not by the server:

| Variable | Default | Description |
|---|---|---|
| `AURORA_PORT` | `8000` | Port on the host |
| `AURORA_BIND` | `0.0.0.0` | Host address to publish on; `127.0.0.1` when a tunnel or proxy on the same machine is the only way in |
| `AURORA_UID` / `AURORA_GID` | `1000` | The host user that owns `./data` |

Behind a proxy or tunnel, also set
`FORWARDED_ALLOW_IPS=127.0.0.1,172.16.0.0/12,192.168.0.0/16`, together with
`AURORA_BIND=127.0.0.1`, or signed Twilio requests are refused
([why](self-hosting.md#5-let-people-in)). Docker only: in a source install's
`.env` the server rejects it as an unknown setting.

## Model

These change the score. Leave them alone until you have a reason; once a
[calibration](calibration.md) is fitted, it replaces the weights.

| Variable | Default | Description |
|---|---|---|
| `AURORA_EMISSION_KM` | `110` | Emission height used to project the oval onto the sky. 110 km is the green line; raise toward 200–400 km to weight red aurora |
| `WEIGHT_OVATION` | `1.0` | Exponent on OVATION probability |
| `WEIGHT_KP` | `0.5` | Exponent on Kp. Kp and OVATION share a driver, so this one is kept low |
| `WEIGHT_CLOUD` | `1.5` | Exponent on cloud transmission |
| `WEIGHT_AOD` | `1.0` | Exponent on aerosol transmission |
| `WEIGHT_ELEV` | `0.3` | Exponent on the site-elevation factor |
| `WEIGHT_MOON` | `0.5` | Exponent on moonlight |
| `WEIGHT_LP` | `0.5` | Exponent on light pollution |
| `WEIGHT_PWV` | `0.3` | Exponent on precipitable water |
| `WEIGHT_HORIZ` | `0.0` | Exponent on the poleward horizon. 0 because the horizon is already applied in the viewing geometry |

See [The visibility model](scoring-model.md) for what each factor is.
