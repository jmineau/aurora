"""
Reach: "worth the drive" alerts.

A subscription is one point, but many people will drive for aurora.  With
``Subscription.max_drive_minutes`` set, each check cycle also scores candidate
sites around the home point and alerts on the best one when it is worth the
drive.  Physical reasoning for what is fetched:

* Kp and the moon's phase are the same everywhere within a ~3 h drive.
* OVATION probability and the poleward horizon change with latitude; both are
  sampled per site from the one cached OVATION grid (no extra HTTP).
* Elevation and the poleward terrain horizon are static: fetched once per site
  and cached on ``ReachSite`` (as on ``Subscription``).  Bortle is read from
  the raster every cycle (no HTTP).
* Cloud and AOD vary most.  They are the only per-cycle fetches, batched (many
  coordinates per Open-Meteo request) and served from the same forecast cache
  as the subscriptions.

Candidate sites are the nodes of a global ~25 km lattice (``grid_points``), so
subscriptions with overlapping radii share ``ReachSite`` rows.  The grid knows
nothing about land ownership or closures: the alert names the site and its
coordinates and the user judges.  Roads come from ``roads.py``: a site farther
than ``MAX_OFF_ROAD_KM`` from a drivable road, with no route, or beyond the
drive limit by road is not suggested, and the drive time is the routed one.
The alert gives the road point, but the site is scored at the node: cloud,
aerosol and sky glow hold over those 2 km, elevation and the poleward horizon
may not (a ridge node can snap to a canyon road).
Without road data (``OSRM_URL`` blank, or the lookup failed) drive time is
straight-line distance x 1.4 at an average 80 km/h and every node counts.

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

import logging
import math
from dataclasses import dataclass

import httpx
from sqlalchemy.orm import Session

from aurora import geocoding, geometry, openmeteo, roads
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
# The estimate used to size the grid, and for drive time when there is no road data.
DRIVE_FACTOR = 1.4
SPEED_KMH = 80.0
MAX_OFF_ROAD_KM = 2.0  # a site farther than this from a drivable road is not suggested
MAX_DRIVE_MINUTES = (
    240  # largest max_drive_minutes /subscribe accepts (bounds the grid)
)
# Most sites per subscription per cycle to fetch cloud/AOD for, after the
# clear-sky pre-screen: one forecast request (2 points per site) and one AOD request.
WEATHER_SITES = 50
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

    Every row gets its Bortle class from the raster (a local read), so stored
    sites follow a rebuilt raster.  Elevation and horizon are filled by fill_static.
    """
    if not points:
        return []
    keys = [p.key for p in points]
    rows = db.query(ReachSite).filter(ReachSite.grid_key.in_(keys)).all()
    existing = {r.grid_key: r for r in rows}
    for p in points:
        bortle = fetch_light_pollution(p.lat, p.lon).bortle
        if p.key not in existing:
            site = ReachSite(grid_key=p.key, lat=p.lat, lon=p.lon, bortle=bortle)
            db.add(site)
            existing[p.key] = site
        else:
            existing[p.key].bortle = bortle
    db.flush()
    return [existing[k] for k in keys]


async def fill_static(client: httpx.AsyncClient, sites: list[ReachSite]) -> None:
    """
    Fetch elevation and the poleward horizon for sites that lack them.

    A failed batch is logged and left for the next cycle.
    """
    todo = [s for s in sites if s.elevation_m is None or s.horizon_deg is None]
    step = terrain_module.SITES_PER_REQUEST
    for i in range(0, len(todo), step):
        batch = todo[i : i + step]
        try:
            terrains = await terrain_module.fetch_terrains(
                client, [(s.lat, s.lon) for s in batch]
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.warning(
                "Reach: elevation fetch failed for %d site(s): %s", len(batch), exc
            )
            continue
        for site, t in zip(batch, terrains, strict=True):
            site.elevation_m, site.horizon_deg = t.elevation_m, t.horizon_deg


async def fetch_conditions(
    client: httpx.AsyncClient, sites: list[ReachSite]
) -> dict[int, tuple[WeatherResult, AODResult]]:
    """
    Cloud and AOD for *sites* (by site id), from the shared forecast cache.

    When a fetch fails, sites whose forecast is already held are still returned
    and the others are left out.
    """
    points = [(s.lat, s.lon) for s in sites]
    try:
        await weather_module.prefetch(client, points)
        await aod_module.prefetch(client, points)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Reach: cloud/AOD fetch failed: %s", exc)
    out = {}
    for site in sites:
        weather = weather_module.cached_weather(site.lat, site.lon)
        aod = aod_module.cached_aod(site.lat, site.lon)
        if weather and aod:
            out[site.id] = (weather, aod)
    return out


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
    road: tuple[float, float] | None = None  # nearest drivable (lat, lon), if known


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

    road_of = await roads.lookup(
        client, (sub.lat, sub.lon), {s.grid_key: (s.lat, s.lon) for s in sites}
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
        road = road_of.get(site.grid_key)
        if road is None:
            minutes = drive_minutes(distance)
        elif (
            road.drive_minutes is None
            or road.drive_minutes > sub.max_drive_minutes
            or road.off_road_km > MAX_OFF_ROAD_KM
        ):
            continue  # the grid is sized by the estimate; the road decides
        else:
            minutes = road.drive_minutes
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

    conditions = await fetch_conditions(client, [c[1] for c in shortlist])

    best: ReachPick | None = None
    for _, site, distance, minutes, ovation in shortlist:
        if site.id not in conditions:
            continue
        result = _score(site, conditions[site.id], ovation)
        worth = result.score.visibility_score - drive_penalty(minutes)
        if worth < sub.threshold or worth <= home_score:
            continue
        if best is None or worth > best.worth:
            road = road_of.get(site.grid_key)
            best = ReachPick(
                site=site,
                result=result,
                distance_km=distance,
                bearing_deg=geometry.initial_bearing(
                    sub.lat, sub.lon, site.lat, site.lon
                ),
                drive_minutes=minutes,
                worth=worth,
                road=(road.lat, road.lon) if road else None,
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
