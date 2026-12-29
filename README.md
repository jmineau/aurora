# OpenNight

[![Tests](https://github.com/jmineau/aurora/actions/workflows/tests.yml/badge.svg)](https://github.com/jmineau/aurora/actions/workflows/tests.yml)
[![Code Quality](https://github.com/jmineau/aurora/actions/workflows/quality.yml/badge.svg)](https://github.com/jmineau/aurora/actions/workflows/quality.yml)
[![Docs](https://github.com/jmineau/aurora/actions/workflows/docs.yml/badge.svg)](https://jmineau.github.io/aurora/)
[![codecov](https://codecov.io/gh/jmineau/aurora/branch/main/graph/badge.svg)](https://codecov.io/gh/jmineau/aurora)
[![Python 3.11–3.14](https://img.shields.io/badge/python-3.11%E2%80%933.14-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Pyrefly](https://img.shields.io/badge/types-pyrefly-blue.svg)](https://pyrefly.org)

OpenNight is a Python server that alerts you when there's a good chance of
seeing the aurora borealis at one or more locations.  Conditions are evaluated
on a configurable schedule using a physics-motivated composite visibility model
that goes well beyond simple geomagnetic indices.  (The repository, the Python
package and the commands are called `aurora`.)

Alerts go out by **SMS** (Twilio, the everyday channel), by **email** (SMTP,
free), or to a **Garmin inReach** satellite messenger (for trips out of cell
range).  Every alert is one short line that fits a single SMS segment and a
single inReach message:

```
OpenNight aurora alert, N Utah: 72% chance. Kp 6.3, cloud 30%, moon 42% down. 01:10-01:40 MST. Saw it? Reply Y or N
```

Y/N replies on any channel are stored as ground truth to calibrate the model.

The server also serves a **public dashboard** at `/` (a map of where the aurora
can be seen right now) and an optional **admin page** at `/admin`.

**Documentation: <https://jmineau.github.io/aurora/>** (the dashboard, alerts,
running your own, configuration, the model and the HTTP API).

## How the scoring model works

The score is the chance of *seeing* the aurora, split into whether it is there
and whether the sky lets you see it:

```
P(see) = P(aurora present) × P(visible | present)
       = f_ovation^w · f_kp^w  ×  f_dark · f_cloud^w · f_aod^w · f_pwv^w
                                         · f_elev^w · f_moon^w · f_lp^w · f_horiz^w
```

Each factor is a transmittance-like value in [0, 1] from NOAA (OVATION, Kp),
Open-Meteo (layered cloud, water vapour, CAMS aerosol, elevation and the
poleward horizon), the sun and moon, and a bundled VIIRS light-pollution
raster. OVATION is sampled along the sight line toward the pole, not overhead,
because the aurora at 100–400 km is seen from hundreds of kilometres away. Y/N
replies to alerts fit the weights by logistic regression, so the score becomes
a calibrated percent chance. Details:
[The visibility model](https://jmineau.github.io/aurora/scoring-model.html) and
[Calibration](https://jmineau.github.io/aurora/calibration.html).

## Quick start

**With Docker** (any machine, including a Raspberry Pi):

```bash
git clone https://github.com/jmineau/aurora
cd aurora
cp .env.example .env
docker compose up -d --build
docker compose run --rm aurora python data/download_bortle.py   # light-pollution raster, once
```

Then open `http://<this machine>:8000/`. With an unedited `.env` it is
collect-only: it serves the dashboard and logs conditions but sends nothing.
The full guide, with the other two rasters, locking the API and the ways to
expose it, is [Run your own](https://jmineau.github.io/aurora/self-hosting.html)
([docs/self-hosting.md](docs/self-hosting.md)).

**From source** (Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/)):

```bash
uv sync
cp .env.example .env
uv run python data/download_bortle.py      # once
uv run python data/download_elevation.py   # once, optional: the map's elevation layer
uv run python data/download_horizon.py     # once, optional: the terrain layer and best spots
uv run aurora-server
```

To run it as a service, see the
[Raspberry Pi guide](https://jmineau.github.io/aurora/deploy-raspberry-pi.html).
Each channel (email, SMS, inReach) switches on when its lines in `.env` are
filled in: see [Channels](https://jmineau.github.io/aurora/channels.html) and
[Configuration](https://jmineau.github.io/aurora/configuration.html).

Elevation data: Mapzen terrain tiles on the AWS Open Data registry (SRTM,
GMTED2010, ETOPO1 and others; see <https://github.com/tilezen/joerd/blob/master/docs/attribution.md>).
Light pollution: NASA Earth Observatory, Earth at Night 2016 (VIIRS night lights).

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
https://github.com/jmineau/aurora.
