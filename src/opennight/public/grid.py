"""
Coarse visibility grid and auroral-oval summary for the public map.

The dashboard needs a score at a few hundred points at once.  Running the full
``AuroraChecker.check`` per cell would cost four upstream calls per cell, so the
grid is built differently but **scored by the same code**: every cell goes
through ``geometry.best_visible_aurora`` → ``FactorBundle`` → ``compute_score`` (and
``apply_calibration`` when a fit is loaded), exactly like a subscription.

What differs is where the inputs come from:

* OVATION and Kp: the shared NOAA caches (one download serves every cell).
* Cloud, water vapour and ground height: one NOAA GFS file an hour for the whole
  box (``factors/gfs.py``), averaged over each cell.  Subscriptions and the
  point check read Open-Meteo instead, so a cell and a point in it can differ.
* AOD: Open-Meteo at coarse points (``_AOD_STEP``), interpolated to the cells
  and reused for six hours (``AOD_REFRESH_S``), or for a day while Open-Meteo
  does not answer (``AOD_STALE_LIMIT_S``).  Open-Meteo counts each point as
  a call, and haze varies over much longer distances than cloud.
* Bortle: the local raster.  Moon and darkness: local ephemeris.

On top of the cells, ``score_fine`` scores every GFS node (0.25°, 28 km) with the
node's own cloud, water vapour, ground height and light pollution.  The page draws
that score and cloud; the other layers and the cell values come from the cells.

Approximations, stated so they can be improved (a map cell is ~100 km wide):

* The horizon is taken as flat (0°).  Terrain is a property of a site,
  not of a cell.
* A cell's mean cloud stands for both the overhead and the horizon line of
  sight.  The fine score samples a second point 60 km poleward, or falls back to
  overhead cloud when the aurora lies toward the equator, as an alert does.
* The fine score interpolates the aurora in view, the darkness and the moonlight
  between the cell centres.
* Bortle is the median of five points in the cell, so one city under the cell
  centre does not blacken the whole cell.

The click-for-score readout does not use this grid: it runs a real point check.

Nothing here imports FastAPI or the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import functools
import json
import logging
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, cast

import httpx
import numpy as np
from scipy.interpolate import RegularGridInterpolator
from scipy.ndimage import map_coordinates

from opennight import geometry, openmeteo
from opennight.calibration import model as cal_module
from opennight.calibration.model import Calibration
from opennight.config import DATA_DIR, Settings, settings
from opennight.factors import aod as aod_module
from opennight.factors import gfs, light_pollution
from opennight.factors import ovation as ovation_module
from opennight.factors import terrain as terrain_module
from opennight.factors.gfs import GfsFields
from opennight.factors.kp import fetch_kp
from opennight.factors.light_pollution import fetch_light_pollution
from opennight.factors.moon import fetch_moon
from opennight.factors.weather import _CLOUD_SAMPLE_M, WeatherResult
from opennight.score import FactorBundle, compute_score, sightline_cloud_cover

log = logging.getLogger(__name__)

Axis = Sequence[float] | np.ndarray  # latitudes or longitudes, ascending

_OVAL_STEP_DEG = 2
_OVAL_MIN_PROB = 10.0  # percent; also the "oval reaches down to" threshold
GRID_TTL_S = 15 * 60  # how long a computed grid is served before a rebuild
AOD_REFRESH_S = 6 * 3600  # how long the hourly AOD forecast is reused
# The oldest AOD forecast a build uses when Open-Meteo does not answer.  It must be
# more than AOD_REFRESH_S, or no forecast is ever young enough to stand in.  A day:
# the forecast still holds this hour (three days are fetched).  Assumed: haze at
# points 2.5 by 5 degrees apart changes little enough in a day that a map with
# yesterday's forecast of it and this hour's aurora and cloud is nearer the truth
# than the last map.  Smoke from a new fire is where that fails.
AOD_STALE_LIMIT_S = 24 * 3600
_GFS_STEP = 0.25  # degrees between the nodes of the GFS file
_AOD_MAX_POINTS = 400  # about; each one costs a call of the allowance alerts share
# Spacing (lat, lon, degrees) of the points AOD is fetched at, unless the cells
# are coarser or the box needs more than ``_AOD_MAX_POINTS`` of them.  The model
# behind it (CAMS) resolves about 0.4°.
_AOD_STEP = (2.5, 5.0)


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
    def from_settings(cls, cfg: Settings = settings) -> GridSpec:
        return cls(
            cfg.grid_lat_min,
            cfg.grid_lat_max,
            cfg.grid_lat_step,
            cfg.grid_lon_min,
            cfg.grid_lon_max,
            cfg.grid_lon_step,
        )

    def lats(self) -> list[float]:
        """Cell-centre latitudes, south to north."""
        return [
            float(v)
            for v in np.arange(
                self.lat_min + self.lat_step / 2, self.lat_max, self.lat_step
            )
        ]

    def lons(self) -> list[float]:
        """Cell-centre longitudes, west to east."""
        return [
            float(v)
            for v in np.arange(
                self.lon_min + self.lon_step / 2, self.lon_max, self.lon_step
            )
        ]

    def points(self) -> list[tuple[float, float]]:
        """(lat, lon) of every cell centre, row-major (lat outer, lon inner)."""
        return [(la, lo) for la in self.lats() for lo in self.lons()]


# ── Space weather (shared NOAA caches) ────────────────────────────────────────


@dataclass
class SpaceWeather:
    interp: RegularGridInterpolator  # over (lon 0–360, lat −90–90); 360 repeats 0
    observation_time: dt.datetime
    forecast_time: dt.datetime
    kp: float


async def space_weather(client: httpx.AsyncClient) -> SpaceWeather:
    """Return the current OVATION grid and Kp, through the factor modules' TTL caches."""
    # fetch_ovation refreshes the module cache when it is older than 15 min; the
    # fitted interpolator is then read from that cache rather than re-downloaded.
    # shortcut: reads ovation's private cache; give ovation.py a public accessor when it is next touched.
    await ovation_module.fetch_ovation(client, 0.0, 0.0)
    interp, obs_time, fcast_time, _ = ovation_module._cache  # type: ignore[misc]
    kp = await fetch_kp(client)
    return SpaceWeather(
        interp=interp,
        observation_time=obs_time,
        forecast_time=fcast_time,
        kp=kp.kp_index,
    )


def ovation_summary(interp) -> tuple[float, float | None]:
    """
    (peak probability %, most equatorward latitude reaching 10 %) in the north (pure).

    shortcut: northern hemisphere only, like the default map box; add the south when someone hosts there.
    """
    north = np.asarray(interp.values)[:, 91:]  # (lon 0…360, lat 1…90)
    lit = np.where((north >= _OVAL_MIN_PROB).any(axis=0))[0]
    return float(north.max()), (float(lit[0] + 1) if lit.size else None)


# Slow (a quarter second on a Raspberry Pi) and asked for on every request, so the
# last answer is kept.  OVATION builds a new interpolator with each download, and
# one is only ever equal to itself.
@functools.lru_cache(maxsize=1)
def oval_cells(
    interp, step: int = _OVAL_STEP_DEG, min_prob: float = _OVAL_MIN_PROB
) -> list[tuple[float, float, int]]:
    """
    Return the OVATION grid thinned to *step*° cells with probability ≥ *min_prob*.

    Returns ``(lat, lon, probability)`` with lon in [−180, 180).  Each value is
    the maximum over its step×step block, so thinning never hides a peak.
    """
    values = np.asarray(interp.values)
    out: list[tuple[float, float, int]] = []
    for lo in range(0, 360, step):
        for la_i in range(0, 181, step):
            p = float(values[lo : lo + step, la_i : la_i + step].max())
            if p >= min_prob:
                lon = lo if lo < 180 else lo - 360
                out.append((float(la_i - 90), float(lon), int(round(p))))
    return out


# ── Batched per-cell inputs ───────────────────────────────────────────────────


# The map keeps its own forecast: a coarse point can use an older one than an
# alert, which is what keeps the grid's share of the Open-Meteo allowance small.
_aod_forecasts = openmeteo.HourlyCache(
    aod_module._URL,
    aod_module._HOURLY_VARS,
    ttl_s=AOD_REFRESH_S,
    stale_limit_s=AOD_STALE_LIMIT_S,
)


@dataclass
class CellWeather:
    """Current-hour inputs of every cell (row-major), and its ground height."""

    fetched_at: dt.datetime  # of the cloud forecast
    weather: list[WeatherResult]
    aod: list[float]
    elevation_m: list[float]
    gfs: GfsFields | None = None  # what the cells were averaged from, for the fine grid


def _interpolate(
    field: np.ndarray, at: tuple[Axis, Axis], to: tuple[Axis, Axis]
) -> np.ndarray:
    """Move a [lat][lon] field to other latitudes and longitudes, linearly (pure)."""
    # Past the outermost point its value is kept.
    rows = np.array([np.interp(to[1], at[1], row) for row in field])
    return np.array([np.interp(to[0], at[0], col) for col in rows.T]).T


def _cell_mean_weights(cells: np.ndarray, step: float, nodes: np.ndarray) -> np.ndarray:
    """[cell][node] weights that average the forecast nodes inside each cell (pure)."""
    # The difference is taken around the circle: the file counts longitude 0-360.
    apart = np.abs((nodes[None, :] - cells[:, None] + 180.0) % 360.0 - 180.0)
    # Half a node spacing at least, so that a cell finer than GFS still has a node.
    inside = apart <= max(step, _GFS_STEP) / 2 + 1e-6
    return inside / inside.sum(axis=1, keepdims=True)


async def _cell_aod(client: httpx.AsyncClient, spec: GridSpec) -> list[float]:
    """AOD at every cell centre, interpolated between the coarse points."""
    height, width = spec.lat_max - spec.lat_min, spec.lon_max - spec.lon_min
    wanted = height * width / (_AOD_STEP[0] * _AOD_STEP[1])
    widen = max(1.0, math.sqrt(wanted / _AOD_MAX_POINTS))
    # Never wider than the box, or a small box would have no point in it.
    coarse = replace(
        spec,
        lat_step=max(spec.lat_step, min(_AOD_STEP[0] * widen, height)),
        lon_step=max(spec.lon_step, min(_AOD_STEP[1] * widen, width)),
    )
    now = dt.datetime.now(dt.UTC)
    forecasts = await _aod_forecasts.get(client, coarse.points())
    field = np.array([aod_module._parse_aod(loc, now).aod for loc in forecasts])
    field = field.reshape(len(coarse.lats()), len(coarse.lons()))
    return (
        _interpolate(field, (coarse.lats(), coarse.lons()), (spec.lats(), spec.lons()))
        .ravel()
        .tolist()
    )


async def fetch_cell_weather(client: httpx.AsyncClient, spec: GridSpec) -> CellWeather:
    """Current-hour inputs of every cell; downloads only what the caches lack."""
    f = await gfs.fetch_gfs(
        client, (spec.lat_min, spec.lat_max, spec.lon_min, spec.lon_max)
    )
    rows = _cell_mean_weights(np.array(spec.lats()), spec.lat_step, f.lats)
    cols = _cell_mean_weights(np.array(spec.lons()), spec.lon_step, f.lons)

    def cells(field: np.ndarray) -> list[float]:
        return (rows @ field @ cols.T).ravel().tolist()

    return CellWeather(
        fetched_at=f.fetched_at,
        weather=[
            WeatherResult(*cell)
            for cell in zip(
                cells(f.cloud_cover),
                cells(f.low_cloud),
                cells(f.mid_cloud),
                cells(f.high_cloud),
                cells(f.pwv_mm),
                strict=True,
            )
        ],
        aod=await _cell_aod(client, spec),
        elevation_m=[max(z, 0.0) for z in cells(f.terrain_m)],
        gfs=f,
    )


async def fetch_elevation(
    client: httpx.AsyncClient, points: list[tuple[float, float]]
) -> list[float]:
    """Ground elevation (m) at each point, from Open-Meteo."""
    out: list[float] = []
    for start in range(0, len(points), openmeteo.CHUNK):
        chunk = points[start : start + openmeteo.CHUNK]
        params = {
            "latitude": ",".join(f"{la:.3f}" for la, _ in chunk),
            "longitude": ",".join(f"{lo:.3f}" for _, lo in chunk),
        }
        resp = await openmeteo.get(client, terrain_module._URL, params, len(chunk))
        out.extend(max(float(e or 0.0), 0.0) for e in resp.json()["elevation"])
    if len(out) != len(points):
        raise ValueError("Open-Meteo elevation count does not match the points")
    return out


# The raster does not change while the server runs, so the last answer is kept.
@functools.lru_cache(maxsize=2)  # the cells and the fine grid
def cell_bortle(spec: GridSpec) -> list[float]:
    """Median Bortle class of five points in each cell (centre + four offsets)."""
    if not light_pollution._RASTER_PATH.exists():
        # No raster built yet: one default for every cell (and one warning, not 2000).
        return [fetch_light_pollution(0.0, 0.0).bortle] * len(spec.points())
    dlat, dlon = spec.lat_step / 4, spec.lon_step / 4
    offsets = [(0.0, 0.0), (dlat, dlon), (dlat, -dlon), (-dlat, dlon), (-dlat, -dlon)]
    lat, lon = np.array(spec.points()).T
    bortle = np.median(
        [fetch_light_pollution(lat + a, lon + b).bortle for a, b in offsets], axis=0
    )
    return np.broadcast_to(bortle, lat.shape).tolist()  # one value without a raster


# ── Scoring the grid (pure) ───────────────────────────────────────────────────


@dataclass
class FineScore:
    """The score and total cloud at every GFS node of the box, [lat][lon]."""

    lats: list[float]
    lons: list[float]
    score: list[list[int]]
    cloud: list[list[int]]


@dataclass
class GridSnapshot:
    spec: GridSpec
    lats: list[float]
    lons: list[float]
    score: list[list[int]]  # 0–100, [lat][lon]
    aurora: list[list[int]]  # OVATION probability visible above the horizon, percent
    cloud: list[list[int]]  # total cover, percent (the score uses the layers)
    dark: list[list[float]]  # darkness gate, 0 (day) – 1 (night)
    bortle: list[list[float]]  # light pollution, Bortle 1 (dark) – 9 (city)
    moon: list[list[int]]  # altitude-gated moonlight, percent
    aod: list[list[float]]  # aerosol optical depth
    elevation: list[list[int]]  # metres
    computed_at: dt.datetime
    weather_at: dt.datetime
    forecast_time: dt.datetime
    calibrated: bool
    fine: FineScore | None = None  # None for a box too large for it
    stale: bool = False  # made without some live data, or older than it should be
    updating: bool = False  # a newer one is being built


# shortcut: a box with more nodes than this (the default has 78,000) keeps the
# coarse cells; send every second node when someone hosts a larger area.
_FINE_MAX_CELLS = 100_000


@functools.lru_cache(maxsize=1)
def _fine_static(
    lats: tuple[float, ...], lons: tuple[float, ...]
) -> tuple[np.ndarray, np.ndarray]:
    """Bortle class of every node, and how far (Δlat, Δlon) its poleward cloud is."""
    half = _GFS_STEP / 2
    bortle = cell_bortle(
        GridSpec(
            lats[0] - half, lats[-1] + half, _GFS_STEP,
            lons[0] - half, lons[-1] + half, _GFS_STEP,
        )
    )  # fmt: skip
    shift = []
    for la in lats:
        for lo in lons:
            bearing = geometry.geomagnetic_pole_bearing(la, lo)
            plat, plon = geometry.destination_point(la, lo, bearing, _CLOUD_SAMPLE_M)
            shift.append((plat - la, (plon - lo + 180.0) % 360.0 - 180.0))
    return np.array(bortle), np.array(shift).T


def score_fine(
    spec: GridSpec,
    f: GfsFields,
    smooth: np.ndarray,
    kp: float,
    when: dt.datetime,
    calibration: Calibration | None = None,
    cfg: Settings = settings,
) -> FineScore | None:
    """
    Score every GFS node of the box (0.25°, 28 km) in one step.  No I/O.

    Cloud, water vapour, ground height and light pollution are the node's own.
    *smooth* holds what changes little within a map cell, as [quantity][lat][lon] at
    the cell centres: visible aurora (%), its elevation (°), whether the aurora
    is equatorward (0 or 1), the darkness gate, moonlight and AOD.  They are
    interpolated.  OVATION's own grid is 1°.
    """
    in_lat = np.flatnonzero((f.lats >= spec.lat_min) & (f.lats <= spec.lat_max))
    all_lons = spec.lon_min + (f.lons - spec.lon_min) % 360.0  # the file counts 0-360
    in_lon = np.flatnonzero(all_lons <= spec.lon_max)
    if not 0 < in_lat.size * in_lon.size <= _FINE_MAX_CELLS:
        return None
    lats, lons = f.lats[in_lat], all_lons[in_lon]
    bortle, shift = _fine_static(tuple(lats.tolist()), tuple(lons.tolist()))
    aurora, elev, equatorward, dark, moon, aod = (
        _interpolate(q, (spec.lats(), spec.lons()), (lats, lons)).ravel()
        for q in smooth
    )
    row, col = (a.ravel() for a in np.meshgrid(in_lat, in_lon, indexing="ij"))
    # Where the sight line meets the cloud, in rows and columns of the file;
    # overhead stands in when the aurora is toward the equator, as in checker.py.
    horizon = np.array([row, col]) + np.where(equatorward > 0.5, 0.0, shift / _GFS_STEP)
    layers = (f.low_cloud, f.mid_cloud, f.high_cloud, f.cloud_cover)
    # The bundle and the functions it goes through take arrays; their annotations
    # name the usual case, one place.
    bundle = FactorBundle(
        **cast(
            dict[str, Any],
            {
                "ovation_prob": aurora,
                "kp_index": np.full(row.size, kp),
                "cloud_cover": sightline_cloud_cover(
                    tuple(x[row, col] for x in layers),
                    tuple(
                        map_coordinates(x, horizon, order=1, mode="nearest")
                        for x in layers
                    ),
                    cast(Any, elev),
                ),
                "aod": aod,
                "elevation_m": f.terrain_m[row, col],
                "moon_illumination": moon,
                "bortle": bortle,
                "pwv_mm": f.pwv_mm[row, col],
                "horizon_deg": np.zeros(row.size),
                "lat": lats[row - in_lat[0]],
                "lon": lons[col - in_lon[0]],
                "when": when,
            },
        )
    )
    s = compute_score(bundle, cfg, f_dark=cast(Any, dark))
    if calibration is not None:
        cal_module.apply_calibration(s, bundle, calibration)

    def rows(values: Any) -> list[list[int]]:
        return np.rint(values).astype(int).reshape(lats.size, lons.size).tolist()

    return FineScore(
        lats=lats.tolist(),
        lons=lons.tolist(),
        score=rows(s.visibility_score),
        cloud=rows(np.clip(f.cloud_cover[row, col], 0.0, 100.0)),
    )


def compute_grid(
    spec: GridSpec,
    sw: SpaceWeather,
    weather: CellWeather,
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
    smooth = []
    profiles = ovation_module.sample_profiles(sw.interp, spec.points(), distances)
    i = 0
    for la in lats:
        row_s, row_a, row_c, row_d, row_m, row_h = [], [], [], [], [], []
        for lo in lons:
            visible_prob, visible_elev, equatorward = geometry.best_visible_aurora(
                *profiles[i], horizon_deg=0.0, height_m=height_m
            )
            w = weather.weather[i]
            bundle = FactorBundle(
                ovation_prob=visible_prob,
                kp_index=sw.kp,
                # One point stands in for both the overhead and the horizon sample.
                cloud_cover=sightline_cloud_cover(
                    w.overhead_layers, w.overhead_layers, visible_elev
                ),
                aod=weather.aod[i],
                elevation_m=weather.elevation_m[i],
                moon_illumination=fetch_moon(when, la, lo).effective_illumination,
                bortle=bortle[i],
                pwv_mm=w.pwv_mm,
                horizon_deg=0.0,
                lat=la,
                lon=lo,
                when=when,
            )
            s = compute_score(bundle, cfg)
            if calibration is not None:
                cal_module.apply_calibration(s, bundle, calibration)
            smooth.append(
                (
                    visible_prob,
                    # Nothing in view scores 0 whatever the elevation.
                    geometry.DEFAULT_AURORA_ELEVATION_DEG
                    if visible_elev is None
                    else visible_elev,
                    float(equatorward),
                    s.f_dark,
                    bundle.moon_illumination,
                    bundle.aod,
                )
            )
            row_s.append(int(round(s.visibility_score)))
            row_a.append(int(round(visible_prob)))
            row_c.append(int(round(w.cloud_cover)))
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
    fine = None
    if weather.gfs is not None:
        by_quantity = np.array(smooth).T.reshape(-1, len(lats), len(lons))
        fine = score_fine(spec, weather.gfs, by_quantity, sw.kp, when, calibration, cfg)
    return GridSnapshot(
        spec=spec,
        lats=lats,
        lons=lons,
        score=score,
        aurora=aurora,
        cloud=cloud,
        dark=dark,
        moon=moon,
        aod=aod,
        bortle=[
            [round(b, 1) for b in bortle[r * len(lons) : (r + 1) * len(lons)]]
            for r in range(len(lats))
        ],
        elevation=[
            [
                int(round(e))
                for e in weather.elevation_m[r * len(lons) : (r + 1) * len(lons)]
            ]
            for r in range(len(lats))
        ],
        computed_at=when,
        weather_at=weather.fetched_at,
        forecast_time=sw.forecast_time,
        calibrated=calibration is not None,
        fine=fine,
    )


# ── Cached build ──────────────────────────────────────────────────────────────
# Nothing runs on a timer: with nobody looking at the map the Pi does no grid
# work.  A request that finds the grid older than GRID_TTL_S starts one
# background build and waits a moment for it.  If the build is slow (a cold
# start downloads every input) the request gets the
# previous grid, or GridUnavailable ("warming up") when there is none yet.

_grid_cache: GridSnapshot | None = None
_build_task: asyncio.Task | None = None
# After a failed build, wait this long before trying upstream again, so an
# outage is not retried on every page load.
_RETRY_AFTER_FAILURE_S = 120.0
_last_failure: tuple[dt.datetime, str] | None = None
_WAIT_COLD_S = 10.0  # how long a request waits for the first grid
_WAIT_REFRESH_S = 2.0  # ...and for a refresh, when an older grid can be served
# The grid a server had when it stopped stands in after the next start, so the
# map is not "warming up" for the minutes the first build takes.  It is one
# write per stop, not one per build: the folder may be on an SD card.
_KEPT_PATH = DATA_DIR / "grid_kept.json"
_KEPT_MAX_AGE_S = 3600.0  # the cloud in it is of an hour; older is not shown
_restored = False  # the grid in memory is the kept one: build a new one at once


def reset_caches() -> None:
    """Forget everything cached in memory (tests; also after changing the grid settings)."""
    global _grid_cache, _build_task, _last_failure, _restored
    if _build_task is not None and not _build_task.done():
        with contextlib.suppress(RuntimeError):  # its event loop is already closed
            _build_task.cancel()
    _grid_cache = _build_task = None
    _restored = False
    cell_bortle.cache_clear()
    _fine_static.cache_clear()
    _last_failure = None


def _age_s(then: dt.datetime, now: dt.datetime) -> float:
    return (now - then).total_seconds()


def keep() -> None:
    """Write the grid in memory to disk, for ``restore``.  For when the server stops."""
    if _grid_cache is None:
        return
    try:
        _KEPT_PATH.write_text(
            json.dumps(asdict(_grid_cache), default=dt.datetime.isoformat)
        )
        log.info("The map of %s is kept for the next start.", _grid_cache.computed_at)
    except (OSError, TypeError, ValueError) as exc:
        log.warning("The map was not kept for the next start: %s", exc)


def restore() -> None:
    """
    Take the grid that ``keep`` wrote as the one to show until the first build.

    Not one of another box or of another version of the server (its fields
    differ), and not one over an hour old.  For when the server starts, which
    a file it cannot read must never stop.
    """
    global _grid_cache, _restored
    try:
        text = _KEPT_PATH.read_text()
    except OSError:
        return  # none was kept
    try:
        d = json.loads(text)
        for key in ("computed_at", "weather_at", "forecast_time"):
            d[key] = dt.datetime.fromisoformat(d[key])
        d["spec"] = GridSpec(**d["spec"])
        d["fine"] = d["fine"] and FineScore(**d["fine"])
        g = GridSnapshot(**d)
        age = _age_s(g.computed_at, dt.datetime.now(dt.UTC))
    except Exception as exc:
        log.info("The kept map is not one this version reads: %r", exc)
        return
    if g.spec != GridSpec.from_settings():
        log.info("The kept map is of another area.")
    elif age >= _KEPT_MAX_AGE_S:
        log.info("The kept map of %s is too old to show.", g.computed_at)
    else:
        _grid_cache, _restored = g, True
        log.info("Showing the map of %s until the first build.", g.computed_at)


async def _build(spec: GridSpec, calibration: Calibration | None) -> None:
    """Build one grid and publish it.  Never raises: a failure is recorded."""
    global _grid_cache, _last_failure, _restored
    now = dt.datetime.now(dt.UTC)
    try:
        async with httpx.AsyncClient() as client:
            sw = await space_weather(client)
            weather = await fetch_cell_weather(client, spec)
        bortle = await asyncio.to_thread(cell_bortle, spec)
        when = dt.datetime.now(dt.UTC)  # pacing may have taken a while
        # Pure CPU (ephemeris + interpolation per cell): keep it off the event loop.
        _grid_cache = await asyncio.to_thread(
            compute_grid, spec, sw, weather, bortle, when, calibration
        )
        _last_failure = None
        _restored = False
    except Exception as exc:
        log.warning("Grid build failed: %s", exc)
        _last_failure = (now, str(exc))


async def get_grid(calibration: Calibration | None = None) -> GridSnapshot:
    """
    Return the current grid, or the last one while a newer one is built.

    Starts a background build when the cached grid has expired and waits briefly
    for it.  Scoring alone takes longer than that on a Raspberry Pi, so the older
    grid is what a request usually gets then, marked ``updating``.  ``stale`` means
    that the last build failed, or that it had to use the cloud of an earlier hour
    because NOAA did not answer.  After a start the grid of the last run stands
    in the same way until the first build is done (``restore``).  Raises ``GridUnavailable`` when there is no grid at all:
    the first build is still running, or upstream is down.
    """
    global _build_task
    spec = GridSpec.from_settings()
    now = dt.datetime.now(dt.UTC)

    def current() -> GridSnapshot | None:
        return (
            _grid_cache
            if _grid_cache is not None and _grid_cache.spec == spec
            else None
        )

    g = current()
    if (
        g is not None
        and not _restored
        and _last_failure is None
        and _age_s(g.computed_at, now) < GRID_TTL_S
    ):
        return g

    building = _build_task is not None and not _build_task.done()
    backing_off = (
        _last_failure is not None
        and _age_s(_last_failure[0], now) < _RETRY_AFTER_FAILURE_S
    )
    if not building and not backing_off:
        _build_task = asyncio.create_task(_build(spec, calibration))
        building = True
    if building and _build_task is not None:
        # shield: a client that gives up must not cancel the build for everyone else.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.shield(_build_task), _WAIT_REFRESH_S if g else _WAIT_COLD_S
            )

    g = current()
    if g is None:
        if _last_failure is not None:
            raise GridUnavailable(_last_failure[1])
        raise GridUnavailable("warming up")
    # The cloud file is of the hour it was fetched in, and is fetched every hour.
    g.stale = _last_failure is not None or _age_s(g.weather_at, g.computed_at) > 3600
    g.updating = _build_task is not None and not _build_task.done()
    return g
