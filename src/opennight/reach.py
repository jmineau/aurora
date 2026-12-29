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

Candidate sites are the nodes of a global ~25 km lattice (``lattice.lattice_points``), so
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
from dataclasses import dataclass

import httpx
from sqlalchemy.orm import Session

from opennight import geocoding, geometry, lattice, openmeteo, roads
from opennight.checker import AuroraChecker, CheckResult
from opennight.config import settings
from opennight.db import ReachSite, Subscription
from opennight.factors import aod as aod_module
from opennight.factors import terrain as terrain_module
from opennight.factors import weather as weather_module
from opennight.factors.aod import AODResult
from opennight.factors.light_pollution import (
    LightPollutionResult,
    fetch_light_pollution,
)
from opennight.factors.ovation import fetch_ovation
from opennight.factors.terrain import TerrainResult
from opennight.factors.weather import WeatherResult

log = logging.getLogger(__name__)

MAX_OFF_ROAD_KM = 2.0  # a site farther than this from a drivable road is not suggested
# Most sites per subscription per cycle to fetch cloud/AOD for, after the
# clear-sky pre-screen: one forecast request (2 points per site) and one AOD request.
WEATHER_SITES = 50


# ── The worth-the-drive rule ──────────────────────────────────────────────────


def drive_penalty(minutes: float) -> float:
    """
    Score points a site must gain to justify *minutes* of driving.

    The threshold at a site rises by REACH_PENALTY_PER_HOUR per hour of driving.
    """
    return settings.reach_penalty_per_hour * minutes / 60.0


# ── Sites: DB rows with cached static factors ─────────────────────────────────


def ensure_sites(db: Session, points: list[lattice.LatticePoint]) -> list[ReachSite]:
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

    points = lattice.lattice_points(
        sub.lat, sub.lon, lattice.radius_km(sub.max_drive_minutes), lattice.LATTICE_KM
    )
    sites = ensure_sites(db, points)
    db.commit()  # new rows hold SQLite's write lock, and the fetch can take minutes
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
        distance = lattice.haversine_km(sub.lat, sub.lon, site.lat, site.lon)
        if distance < lattice.LATTICE_KM / 2:
            continue  # effectively the home point, which is scored already
        road = road_of.get(site.grid_key)
        if road is None:
            minutes = lattice.drive_minutes(distance)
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
    return site.name or f"{pick.distance_km:.0f}km {lattice.compass(pick.bearing_deg)}"
