"""
Fine grid around one point: "where within a 3 h drive is best right now?"

The dashboard's continental grid (grid.py) has cells hundreds of km wide, which
says whether anything is happening but not where to drive.  This scores the
~25 km reach lattice (reach.grid_points) within a 3 h drive of a clicked point,
through the same ``AuroraChecker.assemble`` path as alerts and reach sites.

Each lattice cell is represented by its best *viewpoint*, not its node
(``viewpoint``): of the 0.1° raster cells inside the lattice cell, the one with
the lowest poleward horizon, then the darkest sky.  The rasters are local, so
this costs no API call; cloud is fetched at the viewpoint instead of the node.

No database: sites are plain lattice points, and what is static or hourly is
kept in memory (public_api's rule is that nothing public opens a session).

Open-Meteo cost, the reason for the approximations (every coordinate is one
"call" of the free 10,000/day; a 3 h radius is ~150 sites):

* Cloud: one coordinate per site.  The poleward cloud sample (60 km toward the
  geomagnetic pole) is read from the nearest lattice site instead of fetched.
* AOD: one coordinate, the centre (CAMS is ~40 km and smooth over the area).
* Elevation: read from the elevation raster when it is built; else one
  coordinate per site, once per process.  The poleward terrain
  horizon is the cell's typical value from the horizon raster when it is built
  (data/download_horizon.py), else flat (a full point check has the real one).
* Cloud and AOD are kept for the clock hour, per site, so overlapping lookups
  mostly reuse them.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from dataclasses import dataclass
from typing import cast

import httpx

from aurora import geometry, grid, openmeteo, reach
from aurora.aurora import AuroraChecker
from aurora.config import settings
from aurora.factors import aod as aod_module
from aurora.factors import light_pollution
from aurora.factors import ovation as ovation_module
from aurora.factors import terrain as terrain_module
from aurora.factors import weather as weather_module
from aurora.factors.aod import AODResult
from aurora.factors.kp import KpResult
from aurora.factors.light_pollution import LightPollutionResult, fetch_light_pollution
from aurora.factors.ovation import OVATIONResult
from aurora.factors.terrain import TerrainResult
from aurora.factors.weather import WeatherResult

DRIVE_MINUTES = 180

_spot: dict[str, tuple[float, float]] = {}  # lattice key -> viewpoint (lat, lon)
_elevation: dict[str, float] = {}  # lattice key -> metres at the viewpoint
_weather: dict[
    str, tuple[str, WeatherResult]
] = {}  # lattice key -> (hour, overhead weather)
_aod: dict[tuple[float, float], tuple[str, AODResult]] = {}  # centre -> (hour, AOD)


def reset_caches() -> None:
    _spot.clear()
    _elevation.clear()
    _weather.clear()
    _aod.clear()


@dataclass
class Site:
    """One lattice site, with every map layer's value."""

    lat: float  # centre of the lattice cell (what the map draws)
    lon: float
    spot_lat: float  # the viewpoint inside the cell that every value below is for
    spot_lon: float
    score: int
    aurora: int  # percent visible above the horizon
    cloud: int  # total cover overhead, percent
    dark: float
    bortle: float
    moon: int  # percent
    aod: float
    elevation: int  # metres
    horizon: float  # degrees, toward the geomagnetic pole
    distance_km: int
    drive_minutes: int
    bearing: str  # compass direction from the centre


# Terrain under this angle costs a low aurora almost nothing: clear-air
# extinction already takes 70 % at 3° (geometry.low_elevation_attenuation).
# Below it, horizons count as equal and the darker sky decides.
_CLEAR_HORIZON_DEG = 2.0
_RASTER_STEP = 0.1


def viewpoint(p: reach.GridPoint) -> tuple[float, float]:
    """
    Return the best place to stand inside lattice cell *p*, from the rasters (no I/O).

    Candidates are the 0.1° raster cells within half a lattice step of the node.
    Lowest poleward horizon wins (all horizons under 2° count as clear), then
    the lowest Bortle class, then the cell nearest the node.  A cell with no
    horizon data (outside the raster's box) ranks after every cell with one.  Cells at or below
    sea level in the elevation raster are taken as open water and skipped.
    Without the Bortle and horizon rasters the node itself is returned.
    shortcut: knows nothing of lakes, roads or access (a dark flat lake wins); add a land/road mask when it misleads.
    """
    if p.key in _spot:
        return _spot[p.key]
    best = (p.lat, p.lon)
    if (
        light_pollution._load_grid() is not None
        or terrain_module.load_horizon_raster() is not None
    ):
        half_lat = reach.GRID_KM / 2 / reach._KM_PER_DEG_LAT
        half_lon = half_lat / math.cos(math.radians(p.lat))
        lat0, lon0 = round(p.lat, 1), round(p.lon, 1)
        n, m = int(half_lat / _RASTER_STEP) + 1, int(half_lon / _RASTER_STEP) + 1
        ranked = []
        for i in range(-n, n + 1):
            for j in range(-m, m + 1):
                lat, lon = (
                    round(lat0 + i * _RASTER_STEP, 1),
                    round(lon0 + j * _RASTER_STEP, 1),
                )
                if abs(lat - p.lat) > half_lat or abs(lon - p.lon) > half_lon:
                    continue
                metres = terrain_module.raster_elevation(lat, lon)
                if metres is not None and metres <= 0.0:
                    continue
                horizon = terrain_module.raster_horizon(lat, lon)
                if (
                    horizon is None
                ):  # outside the raster's box: unknown ranks after any known horizon
                    horizon = 90.0
                ranked.append(
                    (
                        max(horizon, _CLEAR_HORIZON_DEG),
                        light_pollution.fetch_light_pollution(lat, lon).bortle,
                        reach.haversine_km(p.lat, p.lon, lat, lon),
                        (lat, lon),
                    )
                )
        if ranked:
            best = min(ranked)[3]
    _spot[p.key] = best
    return best


async def fetch_weather(
    client: httpx.AsyncClient, points: list[reach.GridPoint], now: dt.datetime
) -> list[WeatherResult]:
    """Overhead cloud layers for *points*: one coordinate each, paced with the grid's."""
    out: list[WeatherResult] = []
    for start in range(0, len(points), openmeteo.CHUNK):
        chunk = points[start : start + openmeteo.CHUNK]
        params = {
            "latitude": ",".join(f"{p.lat:.3f}" for p in chunk),
            "longitude": ",".join(f"{p.lon:.3f}" for p in chunk),
            "hourly": weather_module._HOURLY_VARS,
            "forecast_days": 1,
            "timezone": "UTC",
        }
        locs = openmeteo.locations(
            (
                await openmeteo.get(client, weather_module._URL, params, len(chunk))
            ).json()
        )
        if len(locs) != len(chunk):
            raise ValueError(
                f"Open-Meteo returned {len(locs)} locations for {len(chunk)} points"
            )
        out.extend(weather_module._parse_weather(loc, now) for loc in locs)
    return out


async def fetch_aod(
    client: httpx.AsyncClient, lat: float, lon: float, now: dt.datetime
) -> AODResult:
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "aerosol_optical_depth",
        "forecast_days": 1,
        "timezone": "UTC",
    }
    return aod_module._parse_aod(
        (await openmeteo.get(client, aod_module._URL, params, 1)).json(), now
    )


def _with_poleward(
    points: list[reach.GridPoint], overhead: list[WeatherResult]
) -> list[WeatherResult]:
    """
    Each site's weather, with the poleward sample taken from the nearest site poleward.

    That site is the nearest one to the point 60 km toward the geomagnetic pole
    (the site itself, at the edge).
    """
    out = []
    for p, w in zip(points, overhead, strict=True):
        bearing = geometry.geomagnetic_pole_bearing(p.lat, p.lon)
        plat, plon = geometry.destination_point(
            p.lat, p.lon, bearing, weather_module._CLOUD_SAMPLE_M
        )
        j = min(
            range(len(points)),
            key=lambda k: reach.haversine_km(plat, plon, points[k].lat, points[k].lon),
        )
        pole = overhead[j]
        out.append(
            dataclasses.replace(
                w,
                cloud_cover_poleward=pole.cloud_cover,
                low_cloud_poleward=pole.low_cloud,
                mid_cloud_poleward=pole.mid_cloud,
                high_cloud_poleward=pole.high_cloud,
            )
        )
    return out


async def sites_near(
    client: httpx.AsyncClient,
    checker: AuroraChecker,
    lat: float,
    lon: float,
    now: dt.datetime | None = None,
) -> list[Site]:
    """Return the best viewpoint of every lattice cell within DRIVE_MINUTES of (lat, lon), scored for *now*."""
    now = now or dt.datetime.now(dt.UTC)
    hour = now.strftime("%Y-%m-%dT%H")
    nodes = reach.grid_points(lat, lon, reach.radius_km(DRIVE_MINUTES), reach.GRID_KM)
    if not nodes:
        return []
    # From here on each cell is its viewpoint: same key, the viewpoint's coordinates.
    points = [
        dataclasses.replace(n, lat=v[0], lon=v[1])
        for n, v in zip(nodes, map(viewpoint, nodes), strict=True)
    ]
    sw = await grid.space_weather(client)

    missing = [p for p in points if p.key not in _elevation]
    if (
        missing and terrain_module.load_raster() is not None
    ):  # local raster: no API calls
        _elevation.update(
            (p.key, cast(float, terrain_module.raster_elevation(p.lat, p.lon)))
            for p in missing
        )
    elif missing:
        metres = await grid.fetch_cell_elevation(
            client, [(p.lat, p.lon) for p in missing]
        )
        _elevation.update((p.key, m) for p, m in zip(missing, metres, strict=False))

    for key in [k for k, v in _weather.items() if v[0] != hour]:
        del _weather[key]
    missing = [p for p in points if p.key not in _weather]
    if missing:
        fetched = await fetch_weather(client, missing, now)
        _weather.update(
            (p.key, (hour, w)) for p, w in zip(missing, fetched, strict=False)
        )
    weather = _with_poleward(points, [_weather[p.key][1] for p in points])

    for key in [k for k, v in _aod.items() if v[0] != hour]:
        del _aod[key]
    if (lat, lon) not in _aod:
        _aod[(lat, lon)] = (hour, await fetch_aod(client, lat, lon, now))
    aod = _aod[(lat, lon)][1]

    distances = geometry.sample_distances(settings.aurora_emission_km * 1000.0)
    sites = []
    for node, p, w in zip(nodes, points, weather, strict=True):
        ovation = OVATIONResult(
            probability=0.0,
            observation_time=sw.observation_time,
            forecast_time=sw.forecast_time,
            poleward_profile=ovation_module.sample_poleward_profile(
                sw.interp, p.lat, p.lon, distances
            ),
        )
        horizon = terrain_module.raster_horizon(p.lat, p.lon) or 0.0
        r = checker.assemble(
            p.lat,
            p.lon,
            now,
            ovation,
            KpResult(kp_index=sw.kp),
            w,
            aod,
            TerrainResult(elevation_m=_elevation[p.key], horizon_deg=horizon),
            LightPollutionResult(bortle=fetch_light_pollution(p.lat, p.lon).bortle),
        )
        km = reach.haversine_km(lat, lon, p.lat, p.lon)
        sites.append(
            Site(
                lat=node.lat,
                lon=node.lon,
                spot_lat=p.lat,
                spot_lon=p.lon,
                score=int(round(r.score.visibility_score)),
                aurora=int(round(r.ovation.visible_probability or 0.0)),
                cloud=int(round(w.cloud_cover)),
                dark=round(r.score.f_dark, 2),
                bortle=round(r.light_pollution.bortle, 1),
                moon=int(round(r.moon.effective_illumination * 100)),
                aod=round(aod.aod, 2),
                elevation=int(round(_elevation[p.key])),
                horizon=round(horizon, 1),
                distance_km=int(round(km)),
                drive_minutes=int(round(reach.drive_minutes(km))),
                bearing=reach.compass(geometry.initial_bearing(lat, lon, p.lat, p.lon)),
            )
        )
    return sites
