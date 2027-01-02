# Deploying on a Raspberry Pi (with Tailscale)

A Pi is a good home for this: it runs the scheduler + API continuously, keeps a
local SQLite database, and costs nothing to leave on. This guide gets it running
as a `systemd` service that survives reboots, reachable over your tailnet, with an
optional public URL for the Twilio reply webhook.

Assumes a 64-bit Raspberry Pi OS (Bookworm or later) on a Pi 4/5, with Tailscale
already installed and logged in. Replace `pi` / `/home/pi` below if your user or
path differs.

## 1. Install

```bash
# uv (installs to ~/.local/bin)
curl -LsSf https://astral.sh/uv/install.sh | sh

git clone https://github.com/opennight/opennight
cd opennight
uv sync --no-dev             # numpy/scipy/pillow have ARM wheels — no compiling
```

## 2. Configure

```bash
cp .env.example .env
nano .env
```

Fill in the three Twilio variables to send SMS alerts, or leave all three blank
to run **collect-only**: the server still logs a conditions snapshot every cycle
(the calibration training data) and logs alerts instead of texting them. Setting
only some of them is an error. Recommended settings for a long-running Pi service:

```ini
DATABASE_URL=sqlite:////home/pi/opennight/aurora.db   # absolute path (note 4 slashes)
CHECK_INTERVAL_MINUTES=15                            # OVATION updates ~every 30 min
TWILIO_VALIDATE_SIGNATURE=true                       # the default: refuse unsigned webhook calls
PORT=8000                                            # change if taken (Pi-hole's web UI often uses 8000)
```

Set an admin password too. The admin page and the JSON API of step 5 are off
without one. This adds a random one to `.env` and shows it:

```bash
sed -i '/^ADMIN_PASSWORD=/d' .env
python3 -c "import secrets; print('ADMIN_PASSWORD=' + secrets.token_urlsafe(24))" | tee -a .env
```

## 3. Build the light-pollution raster

```bash
uv run python data/download_bortle.py
```

~25 MB written to `data/bortle.npy`, in under a minute and about 400 MB of
memory. The server runs without it (defaults to Bortle 4) but light pollution
is then a constant, so build it. The server reads the file when it starts: a
raster built before sky glow was modelled reads fields beside a city as dark,
so run the script again and restart the service.

## 4. Run as a systemd service

Create `/etc/systemd/system/opennight.service`:

```ini
[Unit]
Description=OpenNight aurora alert server
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/opennight
ExecStart=/home/pi/.local/bin/uv run --no-dev opennight serve
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

`WorkingDirectory` matters: the `.env`, the SQLite DB, and `geocode_cache.pkl` are
all resolved relative to it. Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now opennight
journalctl -u opennight -f          # watch it start and run check cycles
```

You should see "OpenNight started" and, each cycle, one log line per
active subscription with its number and score. The log
[leaves out places and addresses](self-hosting.md#7-look-after-it).

## 5. Access it over Tailscale

The server listens on `HOST:PORT` from `.env` (default `0.0.0.0:8000`; the examples
below assume 8000 — substitute your `PORT`), so it's reachable at your Pi's tailnet
name from any device on your tailnet — no ports opened to the internet:

```bash
curl http://<pi-name>.<tailnet>.ts.net:8000/health
```

Subscribe your dark-sky spot (the July 3 site):

```bash
curl -u admin:PASSWORD -X POST http://<pi-name>.<tailnet>.ts.net:8000/subscribe \
  -H 'Content-Type: application/json' \
  -d '{"phone":"+1XXXXXXXXXX","locations":["41.680567,-112.707793"],"threshold":30}'
```

From now on it logs a conditions snapshot for that location every cycle — the
feature store the calibration trains on — and texts you when the score clears your
threshold.

## 6. (Optional) Public webhook for one-tap Y/N replies

Twilio's servers are on the public internet and can't reach a tailnet address, so
the inbound-SMS webhook (`/sms/inbound`) needs a public URL. **Tailscale Funnel**
publishes that one path over HTTPS, with TLS handled for you:

```bash
sudo tailscale funnel --bg --set-path=/sms/inbound http://127.0.0.1:8000/sms/inbound
tailscale funnel status
```

The status must list `/sms/inbound` and nothing else. Funnel makes everything public
that Tailscale serves on port 443, so a `tailscale serve 8000` from earlier, or the
`tailscale funnel 8000` this guide used to say, publishes the whole server. Turn
those off first with `sudo tailscale funnel --https=443 off`, then run the command
above again.

Then in the Twilio console, set the phone number's **A MESSAGE COMES IN** webhook
to `https://<pi>.<tailnet>.ts.net/sms/inbound` (POST). Only
requests signed by Twilio are accepted (`TWILIO_VALIDATE_SIGNATURE=true`).

Don't want any public exposure yet? Skip this. You can still log sightings by
POSTing to `/report` over the tailnet (with the password), or by adding rows to
`data/observations.csv` (see [Collecting observations](collecting-observations.md)).

## 7. Operating it

```bash
sudo systemctl restart opennight     # after editing .env
sudo systemctl status opennight
journalctl -u opennight --since "1 hour ago"

# update to latest code
cd /home/pi/opennight && git pull && uv sync --no-dev && sudo systemctl restart opennight

# fit a calibration and restart to load it; without ten sightings and ten blank
# nights nothing is written and the server is not restarted
uv run opennight calibrate && sudo systemctl restart opennight
```

### Updating from before the rename

The commands were `aurora-server`, `aurora-calibrate`, `aurora-import` and
`aurora-photos`, and the service in this guide was `aurora.service`. An install
from then needs one change, or the service does not start after the update: in
its unit file, `/etc/systemd/system/aurora.service`, replace the `ExecStart`
line by

```ini
ExecStart=/home/pi/.local/bin/uv run --no-dev opennight serve
```

Then update and restart, in the folder you already have (`/home/pi/aurora` in the
older guide). Don't clone again: a new folder has no `.env` and starts an empty
database, and your alerts stop.

```bash
sudo systemctl daemon-reload      # the running server is not touched yet
cd /home/pi/aurora && git pull && uv sync --no-dev && sudo systemctl restart aurora
```

- Your scripts and cron jobs that call the old commands need the new ones:
  `opennight calibrate`, `opennight import`, `opennight photos`.
- Keep the unit's name, and its `WorkingDirectory` as it is: use `aurora` where
  this guide says `opennight` in a `systemctl` or `journalctl` command. Don't add
  an `opennight.service` beside it, or two servers use one database.
- `.env`, the database (still `aurora.db`) and everything in `data/` stay as they
  are. Members are asked for a sign-in code once.

### Backups

The SQLite DB, `geocode_cache.pkl`, and `data/observations.csv` are your data —
back them up (e.g. periodic copy to another tailnet machine). They're gitignored,
so `git pull` never touches them. The database runs in SQLite WAL mode, so
`aurora.db-wal` and `aurora.db-shm` sit next to it: copy it with
`sqlite3 aurora.db ".backup copy.db"`, or copy all three files together.
