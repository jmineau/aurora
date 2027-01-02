# Run your own OpenNight server

Everything needed to run an instance for yourself or your friends: the
dashboard, alerts by email, SMS or inReach, and the calibration data it
collects. It runs on anything that runs Docker, including a Raspberry Pi 4 or 5
(64-bit OS). It needs about 1 GB of disk and very little CPU.

Without Docker, follow [the Raspberry Pi guide](deploy-raspberry-pi.md) instead
(`uv` and a systemd service). Both end up with the same server.

The code is MIT licensed (`LICENSE`); the font of the name in the header is
Outfit, under the SIL Open Font License. The data it downloads has its own terms:
see [Know the limits](#6-know-the-limits).

## 1. Start it

```bash
git clone https://github.com/opennight/opennight
cd opennight
cp .env.example .env
docker compose up -d --build
```

The first build takes a few minutes (longer on a Pi). Then open
`http://<this machine>:8000/`. To use another port, put `AURORA_PORT=8002` in
`.env`.

With an unedited `.env` the server is **collect-only**: it serves the dashboard
and logs conditions, and sends nothing. Each channel switches on when you fill
in its lines in `.env` (see [Configuration](configuration.md)),
then `docker compose up -d` again.

Everything the server keeps is in the `data/` folder next to
`docker-compose.yml`: the database (`aurora.db` plus its `-wal` and `-shm`
files), the rasters, the fitted calibration, two small caches and the map the
server keeps for its next start (`grid_kept.json`, under 1 MB). The container
runs as user 1000. If `id -u` prints something else for you, add `AURORA_UID`
and `AURORA_GID` to `.env` so the container can write there.

## 2. Build the three rasters (once)

The server starts without them, but light pollution is then a constant and the
map has no fine layers. Run each once; they write into `data/`.

```bash
docker compose run --rm opennight python data/download_bortle.py
```

Light pollution (Bortle class) from NASA's night-lights image, spread into
sky glow. One 0.4 MB download, under a minute of computing (about 400 MB of
memory), 25 MB on disk. **Build this one at least.** A raster built before
sky glow was modelled reads fields beside a city as dark: run the script again
and restart.

```bash
docker compose run --rm opennight python data/download_elevation.py
```

Ground elevation for the map's Elevation layer and for "Best spots within 3 h".
About 250 small downloads, 13 MB on disk.

```bash
docker compose run --rm opennight python data/download_horizon.py
```

How much the terrain blocks the view toward the pole, for the Terrain layer and
for choosing viewpoints. About 1100 downloads for the default map box, a few
minutes, 150 MB of memory while it runs. It covers only the map box
(`GRID_LAT_*`, `GRID_LON_*` in `.env`): run it again if you change the box.

Then restart so the server loads them:

```bash
docker compose restart
```

## 3. Set your map area

The dashboard's grid covers North America by default. For another
region set the box in `.env` (at most 6000 cells), for example northern Europe:

```ini
GRID_LAT_MIN=50
GRID_LAT_MAX=72
GRID_LAT_STEP=1
GRID_LON_MIN=-12
GRID_LON_MAX=34
GRID_LON_STEP=1
```

The oval summary in the bottom bar is for the northern hemisphere only.

## 4. Set the admin password

Put one in `.env`, then run `docker compose up -d` (`docker compose restart` does
not read `.env` again):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
```

```ini
ADMIN_PASSWORD=<what that printed>
```

This turns on the admin page at `/admin` (user name `admin`), the JSON API that
creates and lists subscriptions, and `/docs`. Without a password they are off.
The dashboard (`/`, `/sky`, `/gallery`, `/meteors`, `/comets`, `/static/`, `/api/public/`) and the
Twilio webhook (`/sms/inbound`) are always open.

Subscribe someone:

```bash
curl -u admin:PASSWORD -X POST http://localhost:8000/subscribe \
  -H 'Content-Type: application/json' \
  -d '{"channel": "email", "recipient": "you@example.com", "locations": ["Logan, Utah"], "threshold": 30}'
```

## 5. Let people in

The server speaks plain HTTP on one port. The ways to reach it, compared in [Service design](service-design.md#exposing-the-pi):

| | What you get | Notes |
|---|---|---|
| **Tailscale only** | Private: you and devices on your tailnet | Nothing to set up beyond Tailscale. Enough for a personal instance. |
| **Tailscale Funnel** | A public `https://<machine>.<tailnet>.ts.net` address | Free, no custom domain. It publishes the whole port, or single paths: see the [Pi guide, step 6](deploy-raspberry-pi.md). |
| **Cloudflare Tunnel** | Your own domain, with a path allowlist and edge caching | Recommended for a public site. The domain's DNS must be on Cloudflare. |
| **A small VPS as reverse proxy** | Your own domain without Cloudflare | About $5 a month; the Pi dials out to it. |

Whichever you choose:

- Publish only `/`, `/sky`, `/gallery`, `/meteors`, `/comets`, `/static/`, `/api/public/` and `/sms/inbound`. Reach
  `/admin` over your private network, or publish it too if it opens with your
  own sign-in ([Admin](admin.md#putting-it-on-the-internet)).
- The admin password is the first lock, and the proxy's path rules are the
  second: use a generated password (step 4).
- With a tunnel or proxy on the same machine, put `AURORA_BIND=127.0.0.1` in
  `.env` so the port is not also open on the local network.
- Twilio signs its webhook requests for the public `https://` address, so the
  server must know that a proxied request came in over HTTPS. The container
  sees the proxy as the Docker gateway, which it does not trust by default: put
  `FORWARDED_ALLOW_IPS=127.0.0.1,172.16.0.0/12,192.168.0.0/16` (the ranges
  Docker takes its networks from) in `.env`, together with `AURORA_BIND=127.0.0.1`
  so that only the proxy can connect. Without it every SMS reply gets a 403, and the
  daily limits per visitor are off, because all visitors have the gateway's address.
  Do not use `*`: a visitor could then make up the address they come from, and use
  up someone else's part of those limits.

Cloudflare Tunnel ingress rule for the public paths:

```yaml
ingress:
  - hostname: aurora.example.org
    path: ^/($|sky$|gallery$|meteors$|comets$|static/|api/public/|sms/inbound$)
    service: http://localhost:8000
  - service: http_status:404
```

## 6. Know the limits

- **Weather data** comes from [Open-Meteo](https://open-meteo.com/)'s free API:
  10,000 calls a day per IP address, for non-commercial use. A subscription
  uses about 72 a day, the default map about 1,600 (for haze) while people are
  looking at it, each new point someone clicks 8, and each "Best
  spots within 3 h" search about 150 (twice that in a new area without the
  elevation raster). Visitors together get at most 500 point checks and 30
  searches a day, and none once the server has made 7,000 calls in 24 hours or
  3,500 in an hour, so that they cannot use up what the alerts need.
  With a busy dashboard about 40 subscribers fit; with a quiet one, about 115.
  A subscription with a drive limit uses about 150 an hour more on a night when
  the aurora could be seen from its area.
- **The map's cloud** comes from NOAA's
  [GFS](https://nomads.ncep.noaa.gov/), one file of about 1 MB an hour while
  people are looking at the map. It needs no key.
- **Drive times and the road check** for subscriptions with a drive limit come
  from the [OSRM](https://project-osrm.org/) project's public demo server: for
  non-commercial use, at most one request a second, with no promise that it is
  up. It is sent the subscribed location's coordinates and its sites', once
  each time the server starts. This is on by default, also after an upgrade:
  set `OSRM_URL=` (blank) to turn it off, or point it at your own OSRM server.
- **Map tiles** come from OpenStreetMap's public servers, which are for light
  use. A busy public site should use a tile provider with fitting terms.
- **The Cloud layer** comes from Environment and Climate Change Canada's GeoMet,
  free for any use with the credit the map shows. It asks sites that make more
  than 86,400 requests a day to get in touch first
  ([usage policy](https://eccc-msc.github.io/open-data/en/usage-policy/)).
- **SMS costs money** per text and needs Twilio's A2P 10DLC registration in the
  US. Email and notifications from the site are free. inReach messages count
  against the device owner's plan.
- **The score is uncalibrated** until you collect at least ten sightings and ten
  reports of nothing seen, run
  `docker compose run --rm opennight opennight calibrate` and restart the server. See
  [Collecting observations](collecting-observations.md).

## 7. Look after it

```bash
docker compose logs -f                 # what it is doing
git pull && docker compose up -d --build   # update
```

**Updating from before 2027-01-02.** The JSON API and `/docs` used to be open
without a password. Now they are off until you set one (step 4), and your own
commands need `-u admin:PASSWORD`. Members are asked for a sign-in code once. Images built then may hold a copy of what
was in `data/`, the database and photos with it. If you put one in a registry or
gave it to someone, delete it there. Here, `docker image prune` and
`docker builder prune --all` remove what the new build replaced, and
`docker image rm aurora` the image from before the rename, if there is one.

**What the log keeps.** A line for each request, with the visitor's internet
address, the time and the page, but not what they searched for. A place is named
by its number (`sub=3`, "#" on the [admin page](admin.md)), and an email address, phone number or inReach conversation is shortened.
Two lines can hold more: a channel without credentials logs the text of each
alert it would have sent, which can name the place, and an answer of Garmin's
that the server does not understand is logged with its first 500 characters. A
proxy in front of the server keeps a log of its own.

**Updating from before the rename.** The compose service was called `aurora`.
Stop it, or its container keeps the port and the new one cannot start. Stay in
the folder you have, since a new clone has an empty `data/`:

```bash
docker compose down --remove-orphans   # also stops it if you pulled first
git pull && docker compose up -d --build
```

Nothing in `.env` or `data/` changes: the database is still `aurora.db` and the
variables for compose still start with `AURORA_`. In your own scripts, `aurora`
becomes `opennight` after `docker compose exec` or `run` and in a
`docker-compose.override.yml`, and the commands are
`opennight calibrate`, `opennight import` and `opennight photos`.

Back up the `data/` folder. Copy the database with SQLite's own backup so a
write in progress cannot spoil the copy:

```bash
docker compose exec opennight python -c "import sqlite3; s = sqlite3.connect('/app/data/aurora.db'); d = sqlite3.connect('/app/data/backup.db'); s.backup(d)"
```

Then keep `data/backup.db` somewhere else. The rasters can always be rebuilt
(step 2).

If you set `PHOTO_DIR`, leave that folder out of the copy. A backup keeps a
photo after its member removed or replaced it. What you lose with the folder is
the pictures; the reports, and which of them had a photo, are in the database.
After a loss, make the folder again (the server never does). Each member can
then put a new photo in the place of a lost one. A photo that was shared keeps
its patch on the map, with no picture, until its member replaces or removes it
or you run `opennight photos remove NAME`.
