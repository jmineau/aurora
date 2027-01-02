# OpenNight

[![Tests](https://github.com/opennight/opennight/actions/workflows/tests.yml/badge.svg)](https://github.com/opennight/opennight/actions/workflows/tests.yml)
[![Code Quality](https://github.com/opennight/opennight/actions/workflows/quality.yml/badge.svg)](https://github.com/opennight/opennight/actions/workflows/quality.yml)
[![Docs](https://github.com/opennight/opennight/actions/workflows/docs.yml/badge.svg)](https://docs.opennight.app/)
[![codecov](https://codecov.io/gh/opennight/opennight/branch/main/graph/badge.svg)](https://codecov.io/gh/opennight/opennight)
[![Python 3.11–3.14](https://img.shields.io/badge/python-3.11%E2%80%933.14-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Pyrefly](https://img.shields.io/badge/types-pyrefly-blue.svg)](https://pyrefly.org)

OpenNight is an open-source server for the night sky that you can host
yourself. It shows what you can *see* in the sky from where you are. Depending
on the page, it takes into account clouds, moonlight, light pollution and how
dark it is:

- **Aurora**: a live map of where it can be seen right now (North America unless
  you change it), a check of any point, the best spots within a three-hour
  drive, and alerts when your chance is good.
- **Meteor showers**: how many meteors to expect from your place, hour by hour
  tonight and at the peak of each of the year's main showers.
- **Sky chart**: the stars, constellations, planets and moon over any place and
  night, and how many of the stars its sky lets you see.
- **Comets**: while one is bright, when and where to look from your place, and
  whether it takes binoculars.

See it running at **<https://opennight.app>**. The documentation is at
**<https://docs.opennight.app/>**.

It runs on a Raspberry Pi or any machine with Docker, and email alerts cost
nothing. The weather comes from Open-Meteo's free API, which is for
non-commercial use. The host can also turn on an admin page, a page where people
who get email alerts manage them, and a gallery of the photos they share.

## Alerts

Alerts are for the aurora; there are none for meteor showers yet. There is no
public sign-up yet either: the host adds each person. Alerts go out by
**email** (SMTP), by **SMS** (Twilio) or to a **Garmin inReach** satellite
messenger, for trips out of cell range. Someone who gets the email can also
turn on notifications from the site on their phone. With a drive limit set, an alert can
name a clearer place within that drive when home is cloudy. Every alert is one
short line that fits a single SMS or inReach message:

```
OpenNight aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. Saw it? Reply Y or N
```

The replies, and the sightings people log themselves, are stored. Once there are
enough of them, the host can fit the model to what people really saw. Until then
the alert says `score 72/100` instead of `72% chance`.

## How the aurora score works

The score estimates the chance of *seeing* the aurora, split into whether it is there
and whether the sky lets you see it:

```
P(see) = P(aurora present) × P(visible | present)
       = f_ovation^w · f_kp^w  ×  f_dark · f_cloud^w · f_aod^w · f_pwv^w
                                         · f_elev^w · f_moon^w · f_lp^w · f_horiz^w
```

Each factor is a transmittance-like value in [0, 1] from NOAA (OVATION, Kp),
Open-Meteo (layered cloud, water vapour, CAMS aerosol, elevation and the
poleward horizon), the sun and moon, and a light-pollution raster
built from NASA's VIIRS image. OVATION is sampled along the sight line toward the pole, not overhead,
because the aurora at 100–400 km is seen from hundreds of kilometres away. Once
the weights are fitted to Y/N replies by logistic regression, the score is a
calibrated percent chance; before that it is a relative index. Details:
[The visibility model](https://docs.opennight.app/scoring-model.html) and
[Calibration](https://docs.opennight.app/calibration.html).

How the other pages get their numbers, and how far to trust them:
[Meteor showers](https://docs.opennight.app/meteors.html),
[The sky chart](https://docs.opennight.app/sky-chart.html) and
[Comets](https://docs.opennight.app/comets.html).

## Quick start

**With Docker** (any machine, including a Raspberry Pi):

```bash
git clone https://github.com/opennight/opennight
cd opennight
cp .env.example .env
docker compose up -d --build
docker compose run --rm opennight python data/download_bortle.py   # light-pollution raster, once
```

Then open `http://<this machine>:8000/`. With an unedited `.env` it is
collect-only: it serves the pages and logs conditions but sends nothing.
The full guide, with the other two rasters, the admin password and the ways to
expose it, is [Run your own](https://docs.opennight.app/self-hosting.html)
([docs/self-hosting.md](docs/self-hosting.md)).

**From source** (Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/)):

```bash
uv sync
cp .env.example .env
uv run python data/download_bortle.py      # once
uv run python data/download_elevation.py   # once, optional: the map's elevation layer
uv run python data/download_horizon.py     # once, optional: the terrain layer and best spots
uv run opennight serve
```

To run it as a service, see the
[Raspberry Pi guide](https://docs.opennight.app/deploy-raspberry-pi.html).
Each channel (email, SMS, inReach, notifications) switches on when its lines in `.env` are
filled in: see [Channels](https://docs.opennight.app/channels.html) and
[Configuration](https://docs.opennight.app/configuration.html).

Elevation data: Mapzen terrain tiles on the AWS Open Data registry (SRTM,
GMTED2010, ETOPO1 and others; see <https://github.com/tilezen/joerd/blob/master/docs/attribution.md>).
Weather: Open-Meteo (CC BY 4.0) and NOAA NCEP (GFS). Aurora and Kp: NOAA SWPC. Maps and place search:
OpenStreetMap. Light pollution: NASA Earth Observatory, Earth at Night 2016 (VIIRS night lights).
Meteor showers: the International Meteor Organization's 2026 calendar. Stars: the
Bright Star Catalogue, 5th edition, with names from the IAU (CC BY).
Planets: JPL Solar System Dynamics.

## Development

```bash
uv run just test           # the test suite (offline), in parallel
uv run just quality-check  # lint, type check, import contracts and tests, as CI runs them
uv run just docs           # build the documentation site into docs/_build/html
```

[AGENTS.md](AGENTS.md) is the map of the code. The roadmap is
[docs/roadmap.md](docs/roadmap.md).

## License

MIT, see [LICENSE](LICENSE). You are welcome to run your own copy. If you
host it publicly, please credit the project with a link back to
https://github.com/opennight/opennight.
