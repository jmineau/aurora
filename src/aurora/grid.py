"""Coarse visibility grid and auroral-oval summary for the public map.

The dashboard needs a score at a few hundred points at once.  Running the full
``AuroraChecker.check`` per cell would cost four upstream calls per cell, so the
grid is built differently but **scored by the same code**: every cell goes
through ``geometry.visible_aurora`` → ``FactorBundle`` → ``compute_score`` (and
``apply_calibration`` when a fit is loaded), exactly like a subscription.

What differs is where the inputs come from:

* OVATION and Kp: the shared NOAA caches (one download serves every cell).
* Cloud and AOD: one batched Open-Meteo request per 100 cells, holding two days
  of hourly values, reused for six hours (``WEATHER_REFRESH_S``).  Each build just
  indexes the current hour.  Requests are paced to stay well inside Open-Meteo's
  per-minute limit, which the alert checks share.
* Elevation: fetched once ever and kept in ``data/grid_elevation.json``.
* Bortle: the local raster.  Moon and darkness: local ephemeris.

Approximations, stated so they can be improved (a map cell is ~250 km wide, so
none of these is the limiting error):

* The poleward horizon is taken as flat (0°).  Terrain is a property of a site,
  not of a cell.
* Cloud is the cell-centre overhead value for both the overhead and the
  poleward line of sight (a subscription samples a second point 60 km poleward).
* Bortle is the median of five points in the cell, so one city under the cell
  centre does not blacken the whole cell.
* PWV uses the same mid-latitude default the live checker falls back to.

The click-for-score readout does not use this grid: it runs a real point check.

Nothing here imports FastAPI or the database.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import statistics
import time
from dataclasses import astuple, dataclass
from pathlib import Path

import httpx
import numpy as np

from aurora import calibration as cal_module
from aurora import geometry
from aurora.calibration import Calibration
from aurora.config import Settings, settings
from aurora.factors import ovation as ovation_module
from aurora.factors.kp import fetch_kp
from aurora.factors import light_pollution
from aurora.factors.light_pollution import fetch_light_pollution
from aurora.factors.moon import fetch_moon
from aurora.score import FactorBundle, compute_score

log = logging.getLogger(__name__)

_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
_ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
_CHUNK = 100                # coordinates per Open-Meteo request
_DEFAULT_PWV_MM = 20.0      # same fallback as factors/weather.py
_DEFAULT_AOD = 0.1          # same fallback as factors/aod.py
_OVAL_STEP_DEG = 2
_OVAL_MIN_PROB = 10.0       # percent; also the "oval reaches down to" threshold
GRID_TTL_S = 15 * 60                # how long a computed grid is served before a rebuild
WEATHER_REFRESH_S = 6 * 3600        # how long the hourly cloud/AOD forecast is reused

class GridUnavailable(RuntimeError):
    """No grid can be served: an upstream fetch failed and nothing is cached."""


# ── Grid definition ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GridSpec:
    lat_min: float
    lat_max: float
    lat_step: float
    lon_min: float
    lon_max: float
    lon_step: float

    @classmethod
    def from_settings(cls, cfg: Settings = settings) -> "GridSpec":
        return cls(cfg.grid_lat_min, cfg.grid_lat_max, cfg.grid_lat_step,
                   cfg.grid_lon_min, cfg.grid_lon_max, cfg.grid_lon_step)

    def lats(self) -> list[float]:
        """Cell-centre latitudes, south to north."""
        return [float(v) for v in np.arange(self.lat_min + self.lat_step / 2, self.lat_max, self.lat_step)]

    def lons(self) -> list[float]:
        """Cell-centre longitudes, west to east."""
        return [float(v) for v in np.arange(self.lon_min + self.lon_step / 2, self.lon_max, self.lon_step)]

    def points(self) -> list[tuple[float, float]]:
        """(lat, lon) of every cell centre, row-major (lat outer, lon inner)."""
        return [(la, lo) for la in self.lats() for lo in self.lons()]


# ── Space weather (shared NOAA caches) ────────────────────────────────────────

@dataclass
class SpaceWeather:
    interp: object                    # RegularGridInterpolator over (lon 0–359, lat −90–90)
    observation_time: dt.datetime
    forecast_time: dt.datetime
    kp: float


async def space_weather(client: httpx.AsyncClient) -> SpaceWeather:
    """Current OVATION grid and Kp, through the factor modules' TTL caches."""
    # fetch_ovation refreshes the module cache when it is older than 15 min; the
    # fitted interpolator is then read from that cache rather than re-downloaded.
    # shortcut: reads ovation's private cache; give ovation.py a public accessor when it is next touched.
    await ovation_module.fetch_ovation(client, 0.0, 0.0)
    interp, obs_time, fcast_time, _ = ovation_module._cache  # type: ignore[misc]
    kp = await fetch_kp(client)
    return SpaceWeather(interp=interp, observation_time=obs_time, forecast_time=fcast_time, kp=kp.kp_index)


def ovation_summary(interp) -> tuple[float, float | None]:
    """(peak probability %, most equatorward latitude reaching 10 %) in the north (pure).

    shortcut: northern hemisphere only, like the default map box; add the south when someone hosts there.
    """
    north = np.asarray(interp.values)[:, 91:]   # (360 lon, lat 1…90)
    lit = np.where((north >= _OVAL_MIN_PROB).any(axis=0))[0]
    return float(north.max()), (float(lit[0] + 1) if lit.size else None)


def oval_cells(interp, step: int = _OVAL_STEP_DEG, min_prob: float = _OVAL_MIN_PROB) -> list[tuple[float, float, int]]:
    """The OVATION grid thinned to *step*° cells with probability ≥ *min_prob*.

    Returns ``(lat, lon, probability)`` with lon in [−180, 180).  Each value is
    the maximum over its step×step block, so thinning never hides a peak.
    """
    values = np.asarray(interp.values)
    out: list[tuple[float, float, int]] = []
    for lo in range(0, 360, step):
        for la_i in range(0, 181, step):
            p = float(values[lo:lo + step, la_i:la_i + step].max())
            if p >= min_prob:
                lon = lo if lo < 180 else lo - 360
                out.append((float(la_i - 90), float(lon), int(round(p))))
    return out


# ── Batched per-cell inputs ───────────────────────────────────────────────────

@dataclass
class CellWeather:
    """Two days of hourly cloud and AOD for every cell (row-major)."""

    fetched_at: dt.datetime
    times: list[str]                 # "YYYY-MM-DDTHH:00", UTC
    cloud: list[list[float | None]]  # [cell][hour], percent
    aod_times: list[str]
    aod: list[list[float | None]]    # [cell][hour]

    def covers(self, when: dt.datetime) -> bool:
        return bool(self.times) and self.times[0] <= _hour_key(when) <= self.times[-1]


def _hour_key(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:00")


def _at_hour(times: list[str], series: list[float | None], when: dt.datetime, default: float) -> float:
    """Value at the hourly step at or just before *when*; *default* if missing."""
    key = _hour_key(when)
    idx = max((i for i, t in enumerate(times) if t <= key), default=0)
    if idx < len(series) and series[idx] is not None:
        return float(series[idx])
    return default


# Open-Meteo's free API allows 600 "calls" a minute per IP and counts every
# coordinate in a request as one call (its X-RateLimit-* headers say so).  The
# alert checks run from the same IP, so the grid keeps to 400 a minute per host
# and waits rather than bursting: a 429 here would also fail a subscriber's check.
# shortcut: counts only the grid's own calls; share one limiter with the checker in phase 4.
_COST_PER_MINUTE = 400
_spent: dict[str, list[tuple[float, int]]] = {}   # host -> [(monotonic time, cost)]


async def _pace(host: str, cost: int) -> None:
    """Wait until *cost* more calls to *host* fit in the last minute's allowance."""
    while True:
        now = time.monotonic()
        window = [(t, c) for t, c in _spent.get(host, []) if now - t < 60.0]
        _spent[host] = window
        if not window or sum(c for _, c in window) + cost <= _COST_PER_MINUTE:
            window.append((now, cost))
            return
        await asyncio.sleep(60.0 - (now - window[0][0]) + 0.05)


async def _get(client: httpx.AsyncClient, url: str, params: dict, cost: int) -> httpx.Response:
    await _pace(httpx.URL(url).host, cost)
    resp = await client.get(url, params=params, timeout=30.0)
    resp.raise_for_status()
    return resp


async def _fetch_hourly(
    client: httpx.AsyncClient, url: str, variable: str, points: list[tuple[float, float]]
) -> tuple[list[str], list[list[float | None]]]:
    """One hourly variable for many points, in requests of ``_CHUNK`` coordinates."""
    times: list[str] = []
    series: list[list[float | None]] = []
    for start in range(0, len(points), _CHUNK):
        chunk = points[start:start + _CHUNK]
        params = {
            "latitude": ",".join(f"{la:.3f}" for la, _ in chunk),
            "longitude": ",".join(f"{lo:.3f}" for _, lo in chunk),
            "hourly": variable,
            "forecast_days": 2,
            "timezone": "UTC",
        }
        data = (await _get(client, url, params, len(chunk))).json()
        locs = data if isinstance(data, list) else [data]
        if len(locs) != len(chunk):
            raise ValueError(f"Open-Meteo returned {len(locs)} locations for {len(chunk)} points")
        for loc in locs:
            times = times or list(loc["hourly"]["time"])
            series.append(list(loc["hourly"][variable]))
    return times, series


async def fetch_cell_weather(client: httpx.AsyncClient, points: list[tuple[float, float]]) -> CellWeather:
    """Cloud cover and AOD for every cell: 2 × ceil(n/100) Open-Meteo requests, paced."""
    times, cloud = await _fetch_hourly(client, _FORECAST_URL, "cloud_cover", points)
    aod_times, aod = await _fetch_hourly(client, _AIR_QUALITY_URL, "aerosol_optical_depth", points)
    return CellWeather(
        fetched_at=dt.datetime.now(dt.timezone.utc), times=times, cloud=cloud, aod_times=aod_times, aod=aod,
    )


async def fetch_cell_elevation(client: httpx.AsyncClient, points: list[tuple[float, float]]) -> list[float]:
    """Elevation (m) of every cell centre.  Static: fetched once, then kept on disk."""
    out: list[float] = []
    for start in range(0, len(points), _CHUNK):
        chunk = points[start:start + _CHUNK]
        params = {
            "latitude": ",".join(f"{la:.3f}" for la, _ in chunk),
            "longitude": ",".join(f"{lo:.3f}" for _, lo in chunk),
        }
        resp = await _get(client, _ELEVATION_URL, params, len(chunk))
        out.extend(max(float(e or 0.0), 0.0) for e in resp.json()["elevation"])
    if len(out) != len(points):
        raise ValueError("Open-Meteo elevation count does not match the grid")
    return out


def cell_bortle(spec: GridSpec) -> list[float]:
    """Median Bortle class of five points in each cell (centre + four offsets)."""
    if not light_pollution._RASTER_PATH.exists():
        # No raster built yet: one default for every cell (and one warning, not 2000).
        return [fetch_light_pollution(0.0, 0.0).bortle] * len(spec.points())
    dlat, dlon = spec.lat_step / 4, spec.lon_step / 4
    offsets = [(0.0, 0.0), (dlat, dlon), (dlat, -dlon), (-dlat, dlon), (-dlat, -dlon)]
    return [
        statistics.median(fetch_light_pollution(la + a, lo + b).bortle for a, b in offsets)
        for la, lo in spec.points()
    ]


# ── Scoring the grid (pure) ───────────────────────────────────────────────────

@dataclass
class GridSnapshot:
    spec: GridSpec
    lats: list[float]
    lons: list[float]
    score: list[list[int]]     # 0–100, [lat][lon]
    aurora: list[list[int]]    # OVATION probability visible above the horizon, percent
    cloud: list[list[int]]     # percent
    dark: list[list[float]]    # darkness gate, 0 (day) – 1 (night)
    bortle: list[list[float]]  # light pollution, Bortle 1 (dark) – 9 (city)
    moon: list[list[int]]      # altitude-gated moonlight, percent
    aod: list[list[float]]     # aerosol optical depth
    elevation: list[list[int]] # metres
    computed_at: dt.datetime
    weather_at: dt.datetime
    forecast_time: dt.datetime
    calibrated: bool
    stale: bool = False


def compute_grid(
    spec: GridSpec,
    sw: SpaceWeather,
    weather: CellWeather,
    elevation_m: list[float],
    bortle: list[float],
    when: dt.datetime,
    calibration: Calibration | None = None,
    cfg: Settings = settings,
) -> GridSnapshot:
    """Score every cell with the alert model.  No I/O."""
    lats, lons = spec.lats(), spec.lons()
    distances = geometry.sample_distances(cfg.aurora_emission_km * 1000.0)
    height_m = cfg.aurora_emission_km * 1000.0
    score, aurora, cloud, dark, moon, aod = [], [], [], [], [], []
    i = 0
    for la in lats:
        row_s, row_a, row_c, row_d, row_m, row_h = [], [], [], [], [], []
        for lo in lons:
            profile = ovation_module.sample_poleward_profile(sw.interp, la, lo, distances)
            visible_prob, _ = geometry.visible_aurora(profile, horizon_deg=0.0, height_m=height_m)
            cover = _at_hour(weather.times, weather.cloud[i], when, 0.0)
            bundle = FactorBundle(
                ovation_prob=visible_prob,
                kp_index=sw.kp,
                cloud_cover=cover,
                aod=_at_hour(weather.aod_times, weather.aod[i], when, _DEFAULT_AOD),
                elevation_m=elevation_m[i],
                moon_illumination=fetch_moon(when, la, lo).effective_illumination,
                bortle=bortle[i],
                pwv_mm=_DEFAULT_PWV_MM,
                horizon_deg=0.0,
                lat=la,
                lon=lo,
                when=when,
            )
            s = compute_score(bundle, cfg)
            if calibration is not None:
                cal_module.apply_calibration(s, bundle, calibration)
            row_s.append(int(round(s.visibility_score)))
            row_a.append(int(round(visible_prob)))
            row_c.append(int(round(cover)))
            row_d.append(round(s.f_dark, 2))
            row_m.append(int(round(bundle.moon_illumination * 100)))
            row_h.append(round(bundle.aod, 2))
            i += 1
        score.append(row_s)
        aurora.append(row_a)
        cloud.append(row_c)
        dark.append(row_d)
        moon.append(row_m)
        aod.append(row_h)
    return GridSnapshot(
        spec=spec, lats=lats, lons=lons, score=score, aurora=aurora, cloud=cloud, dark=dark,
        moon=moon, aod=aod,
        bortle=[[round(b, 1) for b in bortle[r * len(lons):(r + 1) * len(lons)]] for r in range(len(lats))],
        elevation=[[int(round(e)) for e in elevation_m[r * len(lons):(r + 1) * len(lons)]] for r in range(len(lats))],
        computed_at=when, weather_at=weather.fetched_at, forecast_time=sw.forecast_time,
        calibrated=calibration is not None,
    )


# ── Cached build ──────────────────────────────────────────────────────────────
# Nothing runs on a timer: with nobody looking at the map the Pi does no grid
# work.  A request that finds the grid older than GRID_TTL_S starts one
# background build and waits a moment for it.  If the build is slow (a cold
# start has to pace ~800 Open-Meteo calls, about a minute) the request gets the
# previous grid, or GridUnavailable ("warming up") when there is none yet.

_grid_cache: GridSnapshot | None = None
_weather_cache: tuple[GridSpec, CellWeather] | None = None
_static_cache: tuple[GridSpec, list[float], list[float]] | None = None  # spec, elevation, bortle
_build_task: asyncio.Task | None = None
# After a failed build, wait this long before trying upstream again, so an
# outage is not retried on every page load.
_RETRY_AFTER_FAILURE_S = 120.0
_last_failure: tuple[dt.datetime, str] | None = None
_WAIT_COLD_S = 10.0     # how long a request waits for the first grid
_WAIT_REFRESH_S = 2.0   # ...and for a refresh, when an older grid can be served
# Cell elevations never change: keep them next to the Bortle raster so a
# restart does not spend ~400 Open-Meteo calls fetching them again.
_ELEVATION_CACHE = Path(__file__).parent.parent.parent / "data" / "grid_elevation.json"


def reset_caches() -> None:
    """Forget everything cached in memory (tests; also after changing the grid settings)."""
    global _grid_cache, _weather_cache, _static_cache, _build_task, _last_failure
    if _build_task is not None and not _build_task.done():
        try:
            _build_task.cancel()
        except RuntimeError:   # its event loop is already closed
            pass
    _grid_cache = _weather_cache = _static_cache = _build_task = None
    _last_failure = None
    _spent.clear()


def _age_s(then: dt.datetime, now: dt.datetime) -> float:
    return (now - then).total_seconds()


async def _cell_weather(client: httpx.AsyncClient, spec: GridSpec, now: dt.datetime) -> CellWeather:
    global _weather_cache
    cached = _weather_cache[1] if _weather_cache and _weather_cache[0] == spec else None
    if cached is not None and _age_s(cached.fetched_at, now) < WEATHER_REFRESH_S and cached.covers(now):
        return cached
    weather = await fetch_cell_weather(client, spec.points())
    _weather_cache = (spec, weather)
    return weather


def _load_elevation(spec: GridSpec) -> list[float] | None:
    try:
        saved = json.loads(_ELEVATION_CACHE.read_text())
        if saved["spec"] == list(astuple(spec)) and len(saved["elevation"]) == len(spec.points()):
            return [float(v) for v in saved["elevation"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


async def _cell_static(client: httpx.AsyncClient, spec: GridSpec) -> tuple[list[float], list[float]]:
    global _static_cache
    if _static_cache and _static_cache[0] == spec:
        return _static_cache[1], _static_cache[2]
    bortle = cell_bortle(spec)
    elevation = _load_elevation(spec)
    if elevation is None:
        elevation = await fetch_cell_elevation(client, spec.points())
        try:  # a half-written file fails to load and is simply fetched again
            _ELEVATION_CACHE.write_text(json.dumps({"spec": list(astuple(spec)), "elevation": elevation}))
        except OSError:
            log.warning("Could not save %s; elevations will be fetched again after a restart.", _ELEVATION_CACHE)
    _static_cache = (spec, elevation, bortle)
    return elevation, bortle


async def _build(spec: GridSpec, calibration: Calibration | None) -> None:
    """Build one grid and publish it.  Never raises: a failure is recorded."""
    global _grid_cache, _last_failure
    now = dt.datetime.now(dt.timezone.utc)
    try:
        async with httpx.AsyncClient() as client:
            sw = await space_weather(client)
            weather = await _cell_weather(client, spec, now)
            elevation, bortle = await _cell_static(client, spec)
        when = dt.datetime.now(dt.timezone.utc)   # pacing may have taken a while
        # Pure CPU (ephemeris + interpolation per cell): keep it off the event loop.
        _grid_cache = await asyncio.to_thread(
            compute_grid, spec, sw, weather, elevation, bortle, when, calibration
        )
        _last_failure = None
    except Exception as exc:  # noqa: BLE001 - any upstream or parsing failure is handled the same way
        log.warning("Grid build failed: %s", exc)
        _last_failure = (now, str(exc))


async def get_grid(calibration: Calibration | None = None) -> GridSnapshot:
    """The current grid, at most GRID_TTL_S old when upstream is healthy.

    Starts a background build when the cached grid has expired and waits briefly
    for it.  An older grid is returned in the meantime, marked ``stale`` if the
    last build failed.  Raises ``GridUnavailable`` when there is no grid at all:
    the first build is still running, or upstream is down.
    """
    global _build_task
    spec = GridSpec.from_settings()
    now = dt.datetime.now(dt.timezone.utc)

    def current() -> GridSnapshot | None:
        return _grid_cache if _grid_cache is not None and _grid_cache.spec == spec else None

    g = current()
    if g is not None and _last_failure is None and _age_s(g.computed_at, now) < GRID_TTL_S:
        return g

    building = _build_task is not None and not _build_task.done()
    backing_off = _last_failure is not None and _age_s(_last_failure[0], now) < _RETRY_AFTER_FAILURE_S
    if not building and not backing_off:
        _build_task = asyncio.create_task(_build(spec, calibration))
        building = True
    if building:
        try:
            # shield: a client that gives up must not cancel the build for everyone else.
            await asyncio.wait_for(asyncio.shield(_build_task), _WAIT_REFRESH_S if g else _WAIT_COLD_S)
        except asyncio.TimeoutError:
            pass

    g = current()
    if g is None:
        if _last_failure is not None:
            raise GridUnavailable(_last_failure[1])
        raise GridUnavailable("warming up")
    g.stale = _last_failure is not None
    return g
