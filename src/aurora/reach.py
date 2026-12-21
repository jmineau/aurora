"""
Reach: "worth the drive" alerts.

A subscription is one point, but many people will drive for aurora.  With
``Subscription.max_drive_minutes`` set, each check cycle also scores candidate
sites around the home point and alerts on the best one when it is worth the
drive.  Physical reasoning for what is fetched (docs/roadmap.md, "Reach"):

* Kp and the moon's phase are the same everywhere within a ~3 h drive.
* OVATION probability and the poleward horizon change with latitude; both are
  sampled per site from the one cached OVATION grid (no extra HTTP).
* Bortle, elevation and the poleward terrain horizon are static: fetched once
  per site and cached on ``ReachSite`` (as on ``Subscription``).
* Cloud and AOD vary most.  They are the only per-cycle fetches, batched (many
  coordinates per Open-Meteo request) and cached for the clock hour, since the
  data are hourly.

Candidate sites are the nodes of a global ~25 km lattice (``grid_points``), so
subscriptions with overlapping radii share ``ReachSite`` rows.  The grid knows
nothing about roads, land ownership or water: the alert names the site and its
coordinates and the user judges (shortcut: blind grid nodes; use a curated
site list or a road/water mask when bad suggestions show up).  Drive time is straight-line distance x 1.4 at
an average 80 km/h.

The decision ("worth the drive"): a site's *worth* is its score minus
``REACH_PENALTY_PER_HOUR`` points per hour of driving.  A site is suggested when
its worth meets the subscription threshold and exceeds the home score; the
subscription's ``threshold`` keeps meaning percent chance at the place you are.

To keep Open-Meteo usage low, sites are pre-screened with a clear-sky score
(cloud 0, AOD 0, water vapour 0: an upper bound for the weighted product,
since those transmittances are <= 1 with positive weights; an approximation for
a fitted calibration).  Weather is fetched only for sites whose clear-sky worth could
win, so quiet nights cost no weather requests at all.

Scoring itself is not here: every site goes through ``AuroraChecker.assemble``,
the same geometry + ``score.compute_score`` + calibration path as a
subscription's home point.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass

import httpx
from sqlalchemy.orm import Session

from aurora import geocoding, geometry, openmeteo
from aurora.aurora import AuroraChecker, CheckResult
from aurora.config import settings
from aurora.db import ReachSite, Subscription
from aurora.factors import aod as aod_module
from aurora.factors import terrain as terrain_module
from aurora.factors import weather as weather_module
from aurora.factors.aod import AODResult
from aurora.factors.light_pollution import LightPollutionResult, fetch_light_pollution
from aurora.factors.ovation import fetch_ovation
from aurora.factors.terrain import TerrainResult
from aurora.factors.weather import WeatherResult

log = logging.getLogger(__name__)

GRID_KM = 25.0  # spacing of candidate sites
# shortcut: straight-line distance x 1.4 at 80 km/h, no road network; use an OSRM table lookup when drive times mislead.
DRIVE_FACTOR = 1.4
SPEED_KMH = 80.0
MAX_DRIVE_MINUTES = (
    240  # largest max_drive_minutes /subscribe accepts (bounds the grid)
)
# Most sites per subscription per cycle to fetch cloud/AOD for, after the
# clear-sky pre-screen: one forecast request (2 points per site) and one AOD request.
WEATHER_SITES = 50
_STATIC_SITES_PER_REQUEST = 20  # x5 points (site + 4 poleward samples)
_KM_PER_DEG_LAT = 111.195
_MAX_GRID_LAT = 85.0  # the lattice's longitude step blows up at the poles


# ── Pure: distance, drive time, the worth-the-drive rule, the grid ────────────


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * geometry.R_EARTH_M / 1000.0 * math.asin(min(1.0, math.sqrt(a)))


def drive_minutes(distance_km: float) -> float:
    """Estimated drive time: straight-line distance x detour factor at an average speed."""
    return distance_km * DRIVE_FACTOR / SPEED_KMH * 60.0


def radius_km(max_drive_minutes: float) -> float:
    """Straight-line distance reachable in *max_drive_minutes* (inverse of drive_minutes)."""
    return max_drive_minutes / 60.0 * SPEED_KMH / DRIVE_FACTOR


def drive_penalty(minutes: float) -> float:
    """
    Score points a site must gain to justify *minutes* of driving.

    The threshold at a site rises by REACH_PENALTY_PER_HOUR per hour of driving.
    """
    return settings.reach_penalty_per_hour * minutes / 60.0


def compass(bearing_deg: float) -> str:
    """16-point compass name of a bearing."""
    names = (
        "N",
        "NNE",
        "NE",
        "ENE",
        "E",
        "ESE",
        "SE",
        "SSE",
        "S",
        "SSW",
        "SW",
        "WSW",
        "W",
        "WNW",
        "NW",
        "NNW",
    )
    return names[int((bearing_deg % 360.0) / 22.5 + 0.5) % 16]


@dataclass(frozen=True)
class GridPoint:
    key: str  # "<spacing km>:<row>:<col>" on the global lattice
    lat: float
    lon: float


def grid_points(
    lat: float, lon: float, radius: float, spacing_km: float
) -> list[GridPoint]:
    """
    Nodes of the global lattice within *radius* km of (lat, lon).

    Rows are *spacing_km* apart in latitude (row r at r·dlat); within a row the
    columns are spaced dlat / cos(row latitude) in longitude, i.e. about
    *spacing_km* on the ground.  The lattice is anchored at (0, 0), not at the
    home point, so nearby subscriptions get the same nodes.  Not handled: the
    antimeridian and latitudes beyond 85 degrees.
    """
    if radius <= 0 or spacing_km <= 0:
        return []
    dlat = spacing_km / _KM_PER_DEG_LAT
    reach_deg = radius / _KM_PER_DEG_LAT
    points: list[GridPoint] = []
    for row in range(
        math.floor((lat - reach_deg) / dlat), math.ceil((lat + reach_deg) / dlat) + 1
    ):
        row_lat = row * dlat
        if abs(row_lat) > _MAX_GRID_LAT:
            continue
        dlon = dlat / math.cos(math.radians(row_lat))
        span = reach_deg / math.cos(math.radians(row_lat))
        for col in range(
            math.floor((lon - span) / dlon), math.ceil((lon + span) / dlon) + 1
        ):
            col_lon = col * dlon
            if haversine_km(lat, lon, row_lat, col_lon) <= radius:
                points.append(
                    GridPoint(
                        f"{spacing_km:g}:{row}:{col}",
                        round(row_lat, 5),
                        round(col_lon, 5),
                    )
                )
    return points


# ── Sites: DB rows with cached static factors ─────────────────────────────────


def ensure_sites(db: Session, points: list[GridPoint]) -> list[ReachSite]:
    """
    Return the ReachSite rows for *points*, creating the missing ones.

    New rows get their Bortle class (a local raster read).  Elevation and horizon
    are filled by fill_static.
    """
    if not points:
        return []
    keys = [p.key for p in points]
    rows = db.query(ReachSite).filter(ReachSite.grid_key.in_(keys)).all()
    existing = {r.grid_key: r for r in rows}
    for p in points:
        if p.key not in existing:
            site = ReachSite(
                grid_key=p.key,
                lat=p.lat,
                lon=p.lon,
                bortle=fetch_light_pollution(p.lat, p.lon).bortle,
            )
            db.add(site)
            existing[p.key] = site
    db.flush()
    return [existing[k] for k in keys]


async def fill_static(client: httpx.AsyncClient, sites: list[ReachSite]) -> None:
    """
    Fetch elevation and the poleward horizon for sites that lack them.

    Same samples and angle as ``terrain.fetch_terrain`` (the site plus points
    marching toward the geomagnetic pole), for many sites per request.  A failed
    batch is logged and left for the next cycle.
    """
    todo = [s for s in sites if s.elevation_m is None or s.horizon_deg is None]
    distances = terrain_module._SAMPLE_DISTANCES_M
    per_site = 1 + len(distances)
    for i in range(0, len(todo), _STATIC_SITES_PER_REQUEST):
        batch = todo[i : i + _STATIC_SITES_PER_REQUEST]
        lats: list[float] = []
        lons: list[float] = []
        for site in batch:
            bearing = geometry.geomagnetic_pole_bearing(site.lat, site.lon)
            pts = [(site.lat, site.lon)] + [
                geometry.destination_point(site.lat, site.lon, bearing, d)
                for d in distances
            ]
            lats += [p[0] for p in pts]
            lons += [p[1] for p in pts]
        try:
            resp = await openmeteo.get(
                client,
                terrain_module._URL,
                {
                    "latitude": ",".join(f"{v:.5f}" for v in lats),
                    "longitude": ",".join(f"{v:.5f}" for v in lons),
                },
                len(lats),
            )
            elevations = [float(e or 0.0) for e in resp.json()["elevation"]]
            if len(elevations) != per_site * len(batch):
                raise ValueError(
                    f"expected {per_site * len(batch)} elevations, got {len(elevations)}"
                )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.warning(
                "Reach: elevation fetch failed for %d site(s): %s", len(batch), exc
            )
            continue
        for j, site in enumerate(batch):
            site_elev, *samples = elevations[j * per_site : (j + 1) * per_site]
            horizon = max(
                (
                    math.degrees(math.atan2(e - site_elev, d))
                    for e, d in zip(samples, distances, strict=False)
                ),
                default=0.0,
            )
            site.elevation_m = max(site_elev, 0.0)
            site.horizon_deg = max(horizon, 0.0)


# ── Per-cycle conditions: batched cloud + AOD, cached for the clock hour ──────

# site id -> (hour bucket, weather, aod).  The Open-Meteo series are hourly and
# the value "at or before now" is used, so a fetch is good until the hour turns.
_conditions_cache: dict[int, tuple[str, WeatherResult, AODResult]] = {}


async def _fetch_weather_batch(
    client: httpx.AsyncClient, sites: list[ReachSite], now: dt.datetime
) -> list[WeatherResult]:
    """Overhead + poleward cloud for each site, in one request."""
    lats: list[str] = []
    lons: list[str] = []
    for site in sites:
        pair = weather_module._two_point_params(site.lat, site.lon)
        lats.append(pair["latitude"])
        lons.append(pair["longitude"])
    resp = await openmeteo.get(
        client,
        weather_module._URL,
        {
            "latitude": ",".join(lats),
            "longitude": ",".join(lons),
            "hourly": weather_module._HOURLY_VARS,
            "forecast_days": 1,
            "timezone": "UTC",
        },
        2 * len(sites),
    )
    locs = openmeteo.locations(resp.json())
    if len(locs) != 2 * len(sites):
        raise ValueError(
            f"expected {2 * len(sites)} weather locations, got {len(locs)}"
        )
    # The same parse as the single-site path: (overhead, poleward) per site.
    return [
        weather_module._combine(locs[2 * i : 2 * i + 2], now) for i in range(len(sites))
    ]


async def _fetch_aod_batch(
    client: httpx.AsyncClient, sites: list[ReachSite], now: dt.datetime
) -> list[AODResult]:
    resp = await openmeteo.get(
        client,
        aod_module._URL,
        {
            "latitude": ",".join(f"{s.lat:.5f}" for s in sites),
            "longitude": ",".join(f"{s.lon:.5f}" for s in sites),
            "hourly": "aerosol_optical_depth",
            "forecast_days": 1,
            "timezone": "UTC",
        },
        len(sites),
    )
    locs = openmeteo.locations(resp.json())
    if len(locs) != len(sites):
        raise ValueError(f"expected {len(sites)} AOD locations, got {len(locs)}")
    return [aod_module._parse_aod(loc, now) for loc in locs]


async def fetch_conditions(
    client: httpx.AsyncClient, sites: list[ReachSite], now: dt.datetime
) -> dict[int, tuple[WeatherResult, AODResult]]:
    """
    Cloud and AOD for *sites* (by site id), fetching only what the hour's cache lacks.

    Sites whose batch failed are missing from the result.
    """
    bucket = now.strftime("%Y-%m-%dT%H")
    for site_id in [k for k, v in _conditions_cache.items() if v[0] != bucket]:
        del _conditions_cache[site_id]

    todo = [s for s in sites if s.id not in _conditions_cache]
    for i in range(0, len(todo), WEATHER_SITES):
        batch = todo[i : i + WEATHER_SITES]
        try:
            weather = await _fetch_weather_batch(client, batch, now)
            aod = await _fetch_aod_batch(client, batch, now)
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            log.warning(
                "Reach: cloud/AOD fetch failed for %d site(s): %s", len(batch), exc
            )
            continue
        for site, w, a in zip(batch, weather, aod, strict=False):
            _conditions_cache[site.id] = (bucket, w, a)

    return {
        s.id: _conditions_cache[s.id][1:] for s in sites if s.id in _conditions_cache
    }


# ── The decision: best site worth the drive ───────────────────────────────────


@dataclass
class ReachPick:
    """The site a reach alert suggests, with its scored result."""

    site: ReachSite
    result: CheckResult
    distance_km: float
    bearing_deg: float  # from the home point
    drive_minutes: float
    worth: float  # site score minus the drive penalty


def _clear_sky() -> tuple[WeatherResult, AODResult]:
    """Return the best conditions a site could have: no cloud, aerosol or water vapour."""
    return (
        WeatherResult(
            cloud_cover=0.0,
            low_cloud=0.0,
            mid_cloud=0.0,
            high_cloud=0.0,
            # 0, not the 20 mm default: drier air than that scores higher, so
            # the default would not be a bound and dry sites would be dropped.
            pwv_mm=0.0,
            cloud_cover_poleward=0.0,
        ),
        AODResult(aod=0.0),
    )


async def best_site(
    db: Session,
    checker: AuroraChecker,
    sub: Subscription,
    home: CheckResult,
    *,
    client: httpx.AsyncClient | None = None,
) -> ReachPick | None:
    """
    Return the site most worth driving to for *sub* right now, or None.

    None means "alert on the home point as usual (if it qualifies)": reach is
    off, it is daylight at home, or no site's worth (score minus the drive
    penalty) both meets ``sub.threshold`` and beats the home score.
    """
    if not sub.max_drive_minutes or home.score.f_dark <= 0.0:
        return None
    if client is None:
        async with openmeteo.client() as own:
            return await best_site(db, checker, sub, home, client=own)

    points = grid_points(sub.lat, sub.lon, radius_km(sub.max_drive_minutes), GRID_KM)
    sites = ensure_sites(db, points)
    await fill_static(client, sites)
    db.commit()  # keep the cached static factors whatever happens next

    # A site's worth has to meet the threshold and beat staying home.
    home_score = home.score.visibility_score

    def _score(
        site: ReachSite, conditions: tuple[WeatherResult, AODResult], ovation
    ) -> CheckResult:
        weather, aod = conditions
        # The loop below skips sites that are missing any static factor.
        assert site.elevation_m is not None and site.horizon_deg is not None
        assert site.bortle is not None
        return checker.assemble(
            site.lat,
            site.lon,
            home.when,
            ovation,
            home.kp,
            weather,
            aod,
            TerrainResult(elevation_m=site.elevation_m, horizon_deg=site.horizon_deg),
            LightPollutionResult(bortle=site.bortle),
        )

    # Pre-screen with clear skies: no weather request for a site that could not
    # win even without cloud or aerosol.
    shortlist: list[tuple[float, ReachSite, float, float, object]] = []
    for site in sites:
        if site.elevation_m is None or site.horizon_deg is None or site.bortle is None:
            continue
        distance = haversine_km(sub.lat, sub.lon, site.lat, site.lon)
        if distance < GRID_KM / 2:
            continue  # effectively the home point, which is scored already
        minutes = drive_minutes(distance)
        ovation = await fetch_ovation(
            client, site.lat, site.lon
        )  # cached grid: no HTTP
        best_case = _score(site, _clear_sky(), ovation).score.visibility_score
        best_worth = best_case - drive_penalty(minutes)
        if best_worth >= sub.threshold and best_worth > home_score:
            shortlist.append((best_worth, site, distance, minutes, ovation))
    if not shortlist:
        return None
    shortlist.sort(key=lambda c: c[0], reverse=True)
    shortlist = shortlist[:WEATHER_SITES]

    conditions = await fetch_conditions(
        client, [c[1] for c in shortlist], dt.datetime.now(dt.UTC)
    )

    best: ReachPick | None = None
    for _, site, distance, minutes, ovation in shortlist:
        if site.id not in conditions:
            continue
        result = _score(site, conditions[site.id], ovation)
        worth = result.score.visibility_score - drive_penalty(minutes)
        if worth < sub.threshold or worth <= home_score:
            continue
        if best is None or worth > best.worth:
            best = ReachPick(
                site=site,
                result=result,
                distance_km=distance,
                bearing_deg=geometry.initial_bearing(
                    sub.lat, sub.lon, site.lat, site.lon
                ),
                drive_minutes=minutes,
                worth=worth,
            )
    log.info(
        "Reach sub=%d: %d site(s) in range, %d passed the clear-sky screen, best=%s",
        sub.id,
        len(sites),
        len(shortlist),
        f"{best.site.grid_key} worth {best.worth:.1f} ({best.drive_minutes:.0f} min)"
        if best
        else None,
    )
    return best


def site_label(pick: ReachPick) -> str:
    """
    Return a short name for the picked site.

    It is the reverse-geocoded place (looked up once, then cached on the row when
    the caller commits), else distance and direction from home ("85km NNE").
    Blocking (Nominatim): call it off the event loop.
    """
    site = pick.site
    if site.name is None:
        try:
            site.name = geocoding.reverse_place(site.lat, site.lon) or ""
        except Exception as exc:  # the alert must go out whatever the geocoder does
            log.warning(
                "Reach: reverse geocoding failed for site %s: %s", site.grid_key, exc
            )
    return site.name or f"{pick.distance_km:.0f}km {compass(pick.bearing_deg)}"
