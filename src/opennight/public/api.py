"""
Public, read-only JSON for the dashboard, plus the page itself.

    GET /                         the dashboard (static HTML)
    GET /api/public/conditions    Kp, OVATION summary, calibration status, member page here
    GET /api/public/grid          coarse visibility grid for the map
    GET /api/public/oval.png      the OVATION auroral oval as a map overlay
    GET /api/public/point         full score at one point (click readout)
    GET /api/public/tonight       hourly outlook for the coming night at one point
    GET /api/public/nearby        ~25 km grid within a 3 h drive of a point
    GET /meteors                  the meteor shower page (static HTML)
    GET /api/public/meteors       meteor showers at one point: tonight and each next peak
    GET /api/public/lightpollution.png   the Bortle raster as a map overlay
    GET /api/public/elevation.png        the elevation raster as a map overlay
    GET /api/public/horizon.png          the poleward-horizon raster as a map overlay
    GET /api/public/kp-outlook    observed + predicted 3-hourly Kp (chart)
    GET /api/public/solar-wind    the solar wind of the last 6 hours (chart)
    GET /api/public/storm-watch   NOAA's geomagnetic storm watch, if one is out
    GET /api/public/locate        place name → coordinates (search box)
    GET /api/public/places        places for a name still being typed (search box)
    GET /sky, /api/public/sky     the sky chart (sky.py)

Rules for this module, because it is the part of the server meant for the open
internet (see docs/service-design.md):

* **No database access.**  Nothing here can return a subscriber, recipient,
  token or log row, because nothing here opens a session.
* Every response is a Pydantic model; add fields deliberately.
* Every endpoint is cached, and those that can trigger upstream calls per request
  (``/point``, ``/tonight``, ``/meteors``, ``/comets``, ``/nearby``, ``/locate``, ``/places``)
  take from server-wide budgets.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import gzip
import io
import json
import logging
import os.path
import time
from collections.abc import Callable
from typing import Generic, TypeVar
from urllib.parse import urlsplit

import httpx
import numpy as np
from fastapi import APIRouter, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from opennight import lattice, openmeteo
from opennight.config import settings
from opennight.factors import aod, light_pollution, terrain, weather
from opennight.factors.kp_outlook import fetch_kp_days, fetch_kp_outlook
from opennight.factors.solar_wind import fetch_solar_wind, fetch_storm_watch
from opennight.geocoding import PlusCodeError, geocode, suggest, us_addresses
from opennight.messages import site_timezone
from opennight.public import comets as comets_module
from opennight.public import grid as grid_module
from opennight.public import meteors as meteors_module
from opennight.public import nearby as nearby_module
from opennight.public import sky as sky_module
from opennight.public import tonight as tonight_module
from opennight.public.cameras import dark_cameras
from opennight.public.common import (
    CONTENT_SECURITY_POLICY,
    STATIC_DIR,
    Budget,
    CalibrationOut,
    calibration_out,
    too_many,
    visitor,
)
from opennight.score import FACTOR_NAMES, effective_cloud_cover

log = logging.getLogger(__name__)

# Reading the certificate store takes 30 ms on a Raspberry Pi, and most requests
# that open a client never use it: their answer is in a cache.  Read it once.
_TLS = httpx.create_ssl_context()

router = APIRouter()
api = APIRouter(prefix="/api/public", tags=["public"])


# ── Schemas ───────────────────────────────────────────────────────────────────


class KpOut(BaseModel):
    value: float
    level: str
    """Plain-language activity level: quiet, unsettled, active, or a NOAA G-scale storm."""


class OvationOut(BaseModel):
    observation_time: dt.datetime
    forecast_time: dt.datetime
    north_max_pct: float
    north_edge_lat: float | None
    """Most equatorward latitude where the probability reaches 10 % (north)."""


class ConditionsOut(BaseModel):
    updated_at: dt.datetime
    kp: KpOut
    ovation: OvationOut
    calibration: CalibrationOut


class PagesOut(BaseModel):
    gallery: bool
    """Whether this server keeps photos."""
    comets: bool
    """Whether a comet is expected to be bright enough now for the comets page."""
    member: bool
    """True at the address the member page is opened at."""


class FineOut(BaseModel):
    """The score, the aurora in view and the total cloud at 0.25° (28 km), indexed [lat][lon]."""

    lat_step: float
    lon_step: float
    lats: list[float]
    lons: list[float]
    score: list[list[int]]
    aurora: list[list[int]]
    """Interpolated from the 1° cells; OVATION itself is no finer."""
    cloud: list[list[int]]


class GridOut(BaseModel):
    computed_at: dt.datetime
    weather_at: dt.datetime
    forecast_time: dt.datetime
    stale: bool
    updating: bool
    """A newer grid is being built: ask again in some seconds."""
    calibrated: bool
    lat_step: float
    lon_step: float
    lats: list[float]
    """Cell-centre latitudes, south to north."""
    lons: list[float]
    """Cell-centre longitudes, west to east."""
    score: list[list[int]]
    """Visibility score 0–100, indexed [lat][lon]."""
    aurora: list[list[int]]
    """OVATION probability visible above the horizon, percent."""
    cloud: list[list[int]]
    dark: list[list[float]]
    """Darkness gate: 0 in daylight, 1 at night."""
    bortle: list[list[float]]
    """Light pollution typical of the cell, Bortle 1 (dark sky) to 9 (inner city)."""
    moon: list[list[int]]
    """Moonlight, percent: illuminated fraction, 0 while the moon is down."""
    aod: list[list[float]]
    """Aerosol optical depth (haze, smoke)."""
    elevation: list[list[int]]
    """Ground elevation, metres."""
    fine: FineOut | None
    """Null when the map's box is too large for it."""


class CameraOut(BaseModel):
    name: str
    url: str
    """Someone else's page."""
    km: int


class PointOut(BaseModel):
    lat: float
    lon: float
    visibility_score: float
    calibrated: bool
    limiting_factor: str
    """What holds the score down most: "daylight" or a factor name."""
    kp_index: float
    ovation_probability: float
    aurora_elevation_deg: float | None
    aurora_equatorward: bool
    """The best aurora in view is on the equatorward side of the sky, not toward the pole."""
    cloud_cover_pct: float
    cloud_poleward_pct: float
    aod_550nm: float
    moon_effective: float
    bortle: float
    elevation_m: float
    horizon_deg: float
    factors: dict[str, float]
    forecast_time: dt.datetime
    checked_at: dt.datetime
    timezone: str | None
    """IANA zone of (lat, lon), for showing checked_at there."""
    cameras: list[CameraOut]
    """Live sky cameras where it is night now, the nearest first; at most three."""


class TonightHourOut(BaseModel):
    time: dt.datetime
    """Start of the hour (UTC)."""
    score: int
    kp: float
    """NOAA's forecast Kp for the 3-hour step containing this hour."""
    aurora: int
    """Modelled aurora visible above the horizon at that Kp, percent."""
    cloud: int
    moon: int
    dark: float


class TonightOut(BaseModel):
    lat: float
    lon: float
    computed_at: dt.datetime
    calibrated: bool
    timezone: str | None
    """IANA zone at the point, for showing local hours."""
    hours: list[TonightHourOut]
    """The coming night, hour by hour; empty when the sun does not set."""
    best: dt.datetime | None
    """The hour with the highest score; null when no hour scores at least 1."""


class NearbySiteOut(BaseModel):
    lat: float
    lon: float
    """Centre of the ~spacing_km cell (for drawing)."""
    spot_lat: float
    spot_lon: float
    """The viewpoint chosen inside the cell (lowest poleward horizon, then darkest sky); every value is for it."""
    score: int
    aurora: int
    cloud: int
    dark: float
    bortle: float
    moon: int
    aod: float
    elevation: int
    horizon: float
    """Typical terrain horizon toward the geomagnetic pole, degrees (0 without the raster)."""
    distance_km: int
    drive_minutes: int
    """Estimate: straight-line distance × 1.4 at 80 km/h."""
    bearing: str


class NearbyOut(BaseModel):
    lat: float
    lon: float
    computed_at: dt.datetime
    timezone: str | None
    """IANA zone of (lat, lon), for showing computed_at there."""
    calibrated: bool
    spacing_km: float
    drive_minutes: int
    sites: list[NearbySiteOut]
    """One site per ~spacing_km cell within drive_minutes of (lat, lon); same fields as the grid layers."""


class KpStepOut(BaseModel):
    time: dt.datetime
    """Start of the 3-hour interval (UTC)."""
    kp: float
    kind: str
    """"observed", "estimated" (the current UTC day, its hours to come too) or "predicted"."""


class KpOutlookOut(BaseModel):
    now: dt.datetime
    steps: list[KpStepOut]


class KpDayOut(BaseModel):
    date: dt.date
    """UTC."""
    kp: int
    """The largest 3-hourly Kp expected that day."""


class KpDaysOut(BaseModel):
    issued: dt.datetime
    days: list[KpDayOut]


class WindStepOut(BaseModel):
    time: dt.datetime
    """Start of the 5 minutes (UTC), as measured: it reaches the Earth later."""
    bz: float | None
    """North-south field (GSM), nT; negative points south and feeds the aurora."""
    speed: float | None
    """km/s."""
    density: float | None
    """Protons per cm3."""
    power: float | None
    """OVATION's hemispheric power in the north, GW."""
    power_south: float | None
    """The same in the south, GW."""


class SolarWindOut(BaseModel):
    steps: list[WindStepOut]


class StormWatchOut(BaseModel):
    level: int
    """NOAA's G scale, 1 (minor) to 5 (extreme): the highest of the days left."""
    start: dt.datetime
    """00 UTC of the first storm day that is not over: may be past or to come."""
    end: dt.datetime
    """The end of the last storm day (24 UTC)."""


class StormWatchesOut(BaseModel):
    watch: StormWatchOut | None


class LocateOut(BaseModel):
    lat: float
    lon: float


class PlaceOut(BaseModel):
    label: str
    lat: float
    lon: float


class PlacesOut(BaseModel):
    places: list[PlaceOut]


# ── Helpers ───────────────────────────────────────────────────────────────────


def kp_level(kp: float) -> str:
    """NOAA's wording for a Kp value (G-scale from Kp 5)."""
    if kp >= 9:
        return "G5 extreme storm"
    if kp >= 8:
        return "G4 severe storm"
    if kp >= 7:
        return "G3 strong storm"
    if kp >= 6:
        return "G2 moderate storm"
    if kp >= 5:
        return "G1 minor storm"
    if kp >= 4:
        return "active"
    if kp >= 3:
        return "unsettled"
    return "quiet"


def limiting_factor(factors: dict[str, float]) -> str:
    """Return the factor whose weighted transmittance f^w is lowest ("daylight" if the sun is up)."""
    if factors.get("dark", 1.0) <= 0.0:
        return "daylight"
    weighted = {
        name: factors[name] ** getattr(settings, f"weight_{name}")
        for name in FACTOR_NAMES
        if name in factors
    }
    return min(weighted, key=weighted.__getitem__) if weighted else "unknown"


def _cache(response: Response, seconds: int) -> None:
    response.headers["Cache-Control"] = f"public, max-age={seconds}"


# ── Conditions ────────────────────────────────────────────────────────────────


@api.get(
    "/conditions",
    response_model=ConditionsOut,
    summary="Current space weather and model status.",
)
async def conditions(request: Request, response: Response):
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            sw = await grid_module.space_weather(
                client
            )  # NOAA, behind 15 min / 5 min caches
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="Space-weather data is unavailable right now."
        ) from exc
    north_max, north_edge = grid_module.ovation_summary(sw.interp)
    _cache(response, 60)
    return ConditionsOut(
        updated_at=dt.datetime.now(dt.UTC),
        kp=KpOut(value=round(sw.kp, 2), level=kp_level(sw.kp)),
        ovation=OvationOut(
            observation_time=sw.observation_time,
            forecast_time=sw.forecast_time,
            north_max_pct=round(north_max, 1),
            north_edge_lat=north_edge,
        ),
        calibration=calibration_out(request),
    )


@api.get(
    "/pages",
    response_model=PagesOut,
    summary="Which other pages this server has, for the links in the header.",
)
def pages(request: Request, response: Response):
    # Apart from /conditions, which fails while NOAA is down.
    _cache(response, 60)
    return PagesOut(
        gallery=bool(settings.photo_dir),
        comets=comets_module.any_bright(dt.datetime.now(dt.UTC)),
        # Only at the PUBLIC_BASE_URL address: a host may publish the
        # dashboard under another name and keep /account off it.
        member=settings.member_enabled
        and request.headers.get("host", "").lower()
        == urlsplit(settings.public_base_url).netloc.lower(),
    )


# ── Grid and oval ─────────────────────────────────────────────────────────────


@api.get("/grid", response_model=GridOut, summary="Visibility grid for the map.")
async def visibility_grid(request: Request):
    try:
        g = await grid_module.get_grid(request.app.state.checker.calibration)
    except grid_module.GridUnavailable as exc:
        warming = str(exc) == "warming up"
        if not warming:
            log.warning("Grid unavailable: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=(
                "The map is being prepared. It will appear in a moment."
                if warming
                else "The visibility grid is unavailable right now."
            ),
            headers={"Retry-After": "15" if warming else "120"},
        ) from exc
    global _grid_body
    # Read once: another request may change them while the answer is written.
    stale, updating = g.stale, g.updating
    async with _grid_body_lock:
        hit = _grid_body
        if hit is None or hit[0] is not g or hit[1:3] != (stale, updating):
            hit = _grid_body = (
                g,
                stale,
                updating,
                *await asyncio.to_thread(_grid_bodies, g, stale, updating),
            )
    body, zipped = hit[3:]
    headers = {"Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        body = zipped
        headers["Content-Encoding"] = "gzip"
    response = Response(body, media_type="application/json", headers=headers)
    if updating:
        response.headers["Cache-Control"] = "no-store"
    else:
        _cache(response, 60)
    return response


# The answer for a grid as it was last sent: 240,000 numbers are slow to write
# and compress on a Raspberry Pi, and the grid changes every few minutes.
_grid_body: tuple[grid_module.GridSnapshot, bool, bool, bytes, bytes] | None = None
_grid_body_lock = asyncio.Lock()


def _grid_bodies(
    g: grid_module.GridSnapshot, stale: bool, updating: bool
) -> tuple[bytes, bytes]:
    """Write the grid as JSON, plain and compressed."""
    grid = GridOut(
        computed_at=g.computed_at,
        weather_at=g.weather_at,
        forecast_time=g.forecast_time,
        stale=stale,
        updating=updating,
        calibrated=g.calibrated,
        lat_step=g.spec.lat_step,
        lon_step=g.spec.lon_step,
        lats=g.lats,
        lons=g.lons,
        score=g.score,
        aurora=g.aurora,
        cloud=g.cloud,
        dark=g.dark,
        bortle=g.bortle,
        moon=g.moon,
        aod=g.aod,
        elevation=g.elevation,
        fine=None
        if g.fine is None
        else FineOut(
            lat_step=grid_module._GFS_STEP,
            lon_step=grid_module._GFS_STEP,
            lats=g.fine.lats,
            lons=g.fine.lons,
            score=g.fine.score,
            aurora=g.fine.aurora,
            cloud=g.fine.cloud,
        ),
    )
    body = grid.model_dump_json().encode()
    # 0.7 MB as text, 100 kB compressed: a host's upload line is often slow.
    return body, gzip.compress(body, compresslevel=1)


# ── Point check (click readout) ───────────────────────────────────────────────
# The one public endpoint that can cause upstream calls per request, so it is
# rounded to 0.1° (~10 km), cached, and budgeted for the whole server.

_POINT_TTL_S = 600.0
_POINT_CACHE_MAX = 500


_V = TypeVar("_V")


class PointCache(Generic[_V]):
    """Answers by rounded (lat, lon), kept *ttl_s* seconds; the oldest go past *size*."""

    def __init__(self, ttl_s: float, size: int) -> None:
        self.ttl_s, self.size = ttl_s, size
        self._data: dict[tuple[float, float], tuple[float, _V]] = {}

    def get(self, key: tuple[float, float]) -> _V | None:
        hit = self._data.get(key)
        fresh = hit is not None and time.monotonic() - hit[0] < self.ttl_s
        return hit[1] if hit is not None and fresh else None

    def put(self, key: tuple[float, float], value: _V) -> None:
        self._data.pop(key, None)  # so that the first entry is always the oldest
        self._data[key] = (time.monotonic(), value)
        if len(self._data) > self.size:
            del self._data[next(iter(self._data))]

    def clear(self) -> None:
        self._data.clear()


_point_cache: PointCache[PointOut] = PointCache(_POINT_TTL_S, _POINT_CACHE_MAX)
# The ground does not change with the forecast. Keep the unrounded values for
# the last 500 sites, shared by point checks and the hourly outlook.
_terrain_cache: PointCache[terrain.TerrainResult] = PointCache(
    float("inf"), _POINT_CACHE_MAX
)


# Open-Meteo's free tier allows 10,000 coordinates a day and 5,000 an hour.  Point
# checks and nearby searches stop once the whole server has used this many; the rest
# is for the alerts and the map, which go on. A new point costs 8 (cloud 2, AOD 1, terrain
# 5), a nearby search about 150 (twice that in new areas without data/elevation.npy),
# the map about 400 every 6 h (grid.py), and a subscription with a drive limit about
# 150 an hour while its area could win (reach.WEATHER_SITES x 3).  Raise with a paid plan.
_SEARCH_CEILING = 7000
_SEARCH_CEILING_HOUR = 3500
# Either day cap alone fits under the ceiling beside the map; both together do not.
# One visitor gets a fifth of a day's budget, and a third of the nearby searches.
_point_budget = Budget(per_minute=10, per_day=500, per_visitor=100)
_nearby_budget = Budget(per_minute=2, per_day=30, per_visitor=10)
# A place costs 2 coordinates and half a second of processor time.
_meteors_budget = Budget(per_minute=10, per_day=500, per_visitor=100)
# The same 2 coordinates, and 0.1 s of processor time a comet.
_comets_budget = Budget(per_minute=10, per_day=500, per_visitor=100)
# Nominatim allows one request a second.
_locate_budget = Budget(per_minute=10, per_day=500, per_visitor=100)
# Photon asks for fair use and names no number.  A typed name takes one to three.
# The US Census address search, which names none either, is asked out of it too.
_places_budget = Budget(per_minute=60, per_day=3000, per_visitor=600)


def _allowance_wait() -> int | None:
    """Seconds until the server's weather allowance has room for a search; None if it has."""
    return openmeteo.wait_below(_SEARCH_CEILING, 86_400) or openmeteo.wait_below(
        _SEARCH_CEILING_HOUR, 3600
    )


def reset_caches() -> None:
    """Forget cached responses and the budgets (tests)."""
    global _grid_body
    _grid_body = None
    _point_cache.clear()
    _terrain_cache.clear()
    _tonight_cache.clear()
    _meteors_cache.clear()
    _meteors_clear_cache.clear()
    _comets_cache.clear()
    _comets_clear_cache.clear()
    comets_module.reset_caches()
    _locate_cache.clear()
    _places_cache.clear()
    _nearby_cache.clear()
    _nearby_paid.clear()
    nearby_module.reset_caches()
    sky_module.reset_caches()
    for budget in (
        _point_budget,
        _meteors_budget,
        _comets_budget,
        _locate_budget,
        _places_budget,
        _nearby_budget,
    ):
        budget._calls.clear()


@api.get(
    "/point",
    response_model=PointOut,
    summary="Visibility score at one point (rounded to 0.1°).",
)
async def point(
    request: Request,
    response: Response,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
):
    key = (round(lat, 1), round(lon, 1))
    hit = _point_cache.get(key)
    if hit is not None:
        _cache(response, 300)
        return hit

    wait = _allowance_wait() or _point_budget.take(who=visitor(request))
    if wait is not None:
        raise too_many(wait, "point checks")
    try:
        site = _terrain_cache.get(key)
        result = await request.app.state.checker.check(
            *key,
            elevation_m=site.elevation_m if site is not None else None,
            horizon_deg=site.horizon_deg if site is not None else None,
        )
    except Exception as exc:
        log.warning("Public point check failed at %s: %s", key, exc)
        raise HTTPException(
            status_code=502, detail="Upstream data is unavailable for this point."
        ) from exc

    d = result.to_dict()
    out = PointOut(
        lat=key[0],
        lon=key[1],
        visibility_score=d["visibility_score"],
        calibrated=d["calibrated"],
        limiting_factor=limiting_factor(d["factors"]),
        kp_index=d["kp_index"],
        ovation_probability=d["ovation_probability"],
        aurora_elevation_deg=d["aurora_elevation_deg"],
        aurora_equatorward=d["aurora_equatorward"],
        cloud_cover_pct=d["cloud_cover_pct"],
        cloud_poleward_pct=d["cloud_poleward_pct"],
        aod_550nm=d["aod_550nm"],
        moon_effective=d["moon_effective"],
        bortle=d["bortle"],
        elevation_m=d["elevation_m"],
        horizon_deg=d["horizon_deg"],
        factors=d["factors"],
        forecast_time=d["forecast_time"],
        checked_at=d["checked_at"],
        timezone=site_timezone(*key),
        cameras=[
            CameraOut(name=c.name, url=c.url, km=km)
            for c, km in dark_cameras(*key, dt.datetime.now(dt.UTC))
        ],
    )
    _terrain_cache.put(key, result.terrain)
    _point_cache.put(key, out)
    _cache(response, 300)
    return out


# ── Tonight: hourly outlook at one point ──────────────────────────────────────
# The page asks for this right after a point check, whose forecasts and terrain
# it reuses: next to nothing upstream, so no budget.  Asked on its own it costs what a
# point check does and draws on the point budget.

_TONIGHT_TTL_S = 1800.0
_tonight_cache: PointCache[TonightOut] = PointCache(_TONIGHT_TTL_S, _POINT_CACHE_MAX)


@api.get(
    "/tonight",
    response_model=TonightOut,
    summary="Hourly outlook for the coming night (rounded to 0.1°).",
)
async def tonight(
    request: Request,
    response: Response,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
):
    key = (round(lat, 1), round(lon, 1))
    hit = _tonight_cache.get(key)
    if hit is not None:
        _cache(response, 600)
        return hit

    checked = _point_cache.get(key)
    if checked is None:
        wait = _allowance_wait() or _point_budget.take(who=visitor(request))
        if wait is not None:
            raise too_many(wait, "point checks")
    checker = request.app.state.checker
    now = dt.datetime.now(dt.UTC)
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:

            async def site():
                cached = _terrain_cache.get(key)
                if cached is not None:
                    return cached
                # The point may still be fresh after other outlooks evicted its terrain.
                if checked is not None:
                    return terrain.TerrainResult(
                        elevation_m=checked.elevation_m,
                        horizon_deg=checked.horizon_deg,
                    )
                return await terrain.fetch_terrain(client, *key)

            kp_steps, weather_locs, aod_loc, site_terrain = await asyncio.gather(
                fetch_kp_outlook(client),
                weather.fetch_forecast(client, *key),
                aod.fetch_aod_forecast(client, *key),
                site(),
            )
            hours = tonight_module.outlook(
                checker,
                *key,
                now,
                kp_steps,
                weather_locs,
                aod_loc,
                site_terrain,
                light_pollution.fetch_light_pollution(*key).bortle,
            )
    except Exception as exc:
        log.warning("Public tonight outlook failed at %s: %s", key, exc)
        raise HTTPException(
            status_code=502, detail="Upstream data is unavailable for this point."
        ) from exc

    top = max(hours, key=lambda h: h.score, default=None)
    out = TonightOut(
        lat=key[0],
        lon=key[1],
        computed_at=now,
        calibrated=checker.calibration is not None,
        timezone=site_timezone(*key),
        hours=[TonightHourOut(**vars(h)) for h in hours],
        best=top.time if top is not None and top.score >= 1 else None,
    )
    # Never put the rounded fields from a PointOut back into the terrain cache.
    if checked is None:
        _terrain_cache.put(key, site_terrain)
    _tonight_cache.put(key, out)
    _cache(response, 600)
    return out


# ── Meteors: the showers at one point ─────────────────────────────────────────
# Sun, moon and radiant are computed here, about half a second on a small
# server, so an answer not in the cache draws on a budget of its own.  The cloud
# forecast is the point check's (two coordinates, shared cache); without it
# the page still works, and says that its rates assume a clear sky.


class MeteorsOut(meteors_module.Report):
    lat: float
    lon: float
    computed_at: dt.datetime
    timezone: str | None
    bortle: float
    cloud_forecast: bool
    """False when no cloud forecast could be had: every rate then assumes a clear sky."""


_meteors_cache: PointCache[MeteorsOut] = PointCache(_TONIGHT_TTL_S, _POINT_CACHE_MAX)
# Answers made without a cloud forecast, kept only until it is tried again.
_NO_FORECAST_TTL_S = 60
_meteors_clear_cache: PointCache[MeteorsOut] = PointCache(
    _NO_FORECAST_TTL_S, _POINT_CACHE_MAX
)
# One report at a time: each more thread would keep the event loop waiting longer.
_meteors_lock = asyncio.Lock()


def _cloud_by_hour(hourly: dict) -> dict[str, float]:
    """
    Effective opaque cover (percent) by Open-Meteo's hour; an hour without data is left out.

    Straight up, where the limiting magnitude is taken: overcast cirrus then takes
    a third of the light, and about a third of the meteors (r is near 2.5).
    """
    return {
        t: effective_cloud_cover(*covers, total=total, elevation_deg=90.0)
        for t, (total, *covers) in _layers_by_hour(hourly).items()
    }


def _layers_by_hour(hourly: dict) -> dict[str, tuple[float, float, float, float]]:
    """Total cover and the low, mid and high layers' (percent) by Open-Meteo's hour; an hour without data is left out."""
    layers = (hourly[f"cloud_cover_{name}"] for name in ("low", "mid", "high"))
    return {
        t: (total, weather._cover(low), weather._cover(mid), weather._cover(high))
        for t, total, low, mid, high in zip(
            hourly["time"], hourly["cloud_cover"], *layers, strict=False
        )
        if total is not None
    }


async def _cloud_at(
    key: tuple[float, float], read: Callable[[dict], dict[str, _V]]
) -> dict[str, _V]:
    """Return the cloud forecast at a point by hour, as *read* makes it; empty when it could not be had."""
    if _allowance_wait() is not None:
        return {}
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            hourly = (await weather.fetch_forecast(client, *key))[0]["hourly"]
        return read(hourly)
    except Exception as exc:
        log.warning("No cloud forecast at %s: %s", key, exc)
        return {}


@api.get(
    "/meteors",
    response_model=MeteorsOut,
    summary="Meteor showers at one point (rounded to 0.1°): tonight's hours and each shower's next peak.",
)
async def meteors(
    request: Request,
    response: Response,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
):
    key = (round(lat, 1), round(lon, 1))
    hit = _meteors_cache.get(key) or _meteors_clear_cache.get(key)
    if hit is not None:
        _cache(response, 600 if hit.cloud_forecast else _NO_FORECAST_TTL_S)
        return hit
    wait = _meteors_budget.take(who=visitor(request))
    if wait is not None:
        raise too_many(wait, "meteor lookups")

    cloud = await _cloud_at(key, _cloud_by_hour)
    now = dt.datetime.now(dt.UTC)
    bortle = light_pollution.fetch_light_pollution(*key).bortle
    async with _meteors_lock:
        # Another request may have just made it: nothing awaits between the report and the cache.
        hit = _meteors_cache.get(key) or _meteors_clear_cache.get(key)
        if hit is not None:
            _cache(response, 600 if hit.cloud_forecast else _NO_FORECAST_TTL_S)
            return hit
        report = await asyncio.to_thread(
            meteors_module.report,
            *key,
            now,
            bortle,
            lambda when: cloud.get(when.strftime("%Y-%m-%dT%H:00")),
        )
    out = MeteorsOut(
        **report.model_dump(),
        lat=key[0],
        lon=key[1],
        computed_at=now,
        timezone=site_timezone(*key),
        bortle=round(bortle, 1),
        cloud_forecast=bool(cloud),
    )
    if out.cloud_forecast:
        _meteors_cache.put(key, out)
        _cache(response, 600)
    else:
        _meteors_clear_cache.put(key, out)
        _cache(response, _NO_FORECAST_TTL_S)
    return out


# ── Comets ────────────────────────────────────────────────────────────────────


class CometsOut(BaseModel):
    lat: float
    lon: float
    computed_at: dt.datetime
    timezone: str | None
    bortle: float
    cloud_forecast: bool
    """False when no cloud forecast could be had."""
    elements_at: dt.datetime
    """When the orbits were last read from JPL."""
    bright_magnitude: float
    """A comet expected to be brighter than this puts the page in the header."""
    comets: list[comets_module.CometReport]
    """The bright comets, at most three; with none bright, the one that comes closest."""


_comets_cache: PointCache[CometsOut] = PointCache(_TONIGHT_TTL_S, _POINT_CACHE_MAX)
_comets_clear_cache: PointCache[CometsOut] = PointCache(
    _NO_FORECAST_TTL_S, _POINT_CACHE_MAX
)


@api.get(
    "/comets",
    response_model=CometsOut,
    summary="The bright comets at one point (rounded to 0.1°): the coming nights and where to look.",
)
async def comets(
    request: Request,
    response: Response,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
):
    key = (round(lat, 1), round(lon, 1))
    hit = _comets_cache.get(key) or _comets_clear_cache.get(key)
    if hit is not None:
        _cache(response, 600 if hit.cloud_forecast else _NO_FORECAST_TTL_S)
        return hit
    now = dt.datetime.now(dt.UTC)
    kept = comets_module.kept(now)
    if kept is None:
        raise HTTPException(
            status_code=503,
            detail="The comets' orbits have not been read yet. Try again later.",
            headers={"Retry-After": "600"},
        )
    wait = _comets_budget.take(who=visitor(request))
    if wait is not None:
        raise too_many(wait, "comet lookups")

    layers = await _cloud_at(key, _layers_by_hour)

    def cloud(when: dt.datetime, alt: float) -> float | None:
        # On the way to the comet: thin high cloud hides more of what is low.
        row = layers.get(when.strftime("%Y-%m-%dT%H:00"))
        if row is None:
            return None
        return effective_cloud_cover(*row[1:], total=row[0], elevation_deg=alt)

    bortle = light_pollution.fetch_light_pollution(*key).bortle
    zone = site_timezone(*key)
    reports = await asyncio.to_thread(
        comets_module.report,
        await asyncio.to_thread(comets_module.pick, now),
        *key,
        now,
        bortle,
        zone,
        cloud,
    )
    out = CometsOut(
        lat=key[0],
        lon=key[1],
        computed_at=now,
        timezone=zone,
        bortle=round(bortle, 1),
        cloud_forecast=bool(layers),
        elements_at=kept.fetched_at,
        bright_magnitude=comets_module.BRIGHT_MAGNITUDE,
        comets=reports,
    )
    if out.cloud_forecast:
        _comets_cache.put(key, out)
        _cache(response, 600)
    else:
        _comets_clear_cache.put(key, out)
        _cache(response, _NO_FORECAST_TTL_S)
    return out


# ── Nearby: fine grid within a 3 h drive ──────────────────────────────────────

_NEARBY_TTL_S = 600.0
_NEARBY_CACHE_MAX = 50
_nearby_cache: PointCache[NearbyOut] = PointCache(_NEARBY_TTL_S, _NEARBY_CACHE_MAX)
# Areas paid for recently: searching one again mostly reads cached forecasts, so it
# is free.  A forecast lasts longer than this, so while an area is paid for each of
# its sites is fetched at most once, provided that searches run one at a time.
# Ten areas are about 1,500 of the 2,000 forecasts that are kept: with more, one
# area's would push out another's, and the alerts' too.
_nearby_paid: PointCache[bool] = PointCache(
    openmeteo.FORECAST_TTL_S - _NEARBY_TTL_S, 10
)
_nearby_lock = asyncio.Lock()


@api.get(
    "/nearby",
    response_model=NearbyOut,
    summary="A ~25 km grid within a 3 h drive of a point (rounded to 0.1°).",
)
async def nearby(
    request: Request,
    response: Response,
    lat: float = Query(ge=-85, le=85),
    lon: float = Query(ge=-180, le=180),
):
    key = (round(lat, 1), round(lon, 1))
    hit = _nearby_cache.get(key)
    if hit is not None:
        _cache(response, 300)
        return hit

    async with _nearby_lock:
        hit = _nearby_cache.get(key)  # another request may have just made it
        if hit is not None:
            _cache(response, 300)
            return hit
        paid = _nearby_paid.get(key)
        wait = _allowance_wait()  # also for a paid area: its forecasts may be gone
        if not paid:
            wait = wait or _nearby_budget.take(who=visitor(request))
        if wait is not None:
            raise too_many(wait, "nearby searches")
        checker = request.app.state.checker
        try:
            async with httpx.AsyncClient(verify=_TLS) as client:
                sites = await nearby_module.sites_near(client, checker, *key)
        except Exception as exc:
            log.warning("Public nearby search failed at %s: %s", key, exc)
            raise HTTPException(
                status_code=502, detail="Upstream data is unavailable for this area."
            ) from exc

        out = NearbyOut(
            lat=key[0],
            lon=key[1],
            computed_at=dt.datetime.now(dt.UTC),
            timezone=site_timezone(*key),
            calibrated=checker.calibration is not None,
            spacing_km=lattice.LATTICE_KM,
            drive_minutes=nearby_module.DRIVE_MINUTES,
            sites=[NearbySiteOut(**vars(s)) for s in sites],
        )
        _nearby_cache.put(key, out)
        if not paid:
            _nearby_paid.put(key, True)
    _cache(response, 300)
    return out


# ── Raster overlays (light pollution, elevation) ──────────────────────────────
# The 0.1° (~10 km) rasters themselves, drawn in Web Mercator rows so Leaflet
# can stretch each over the map as one image.  No upstream calls.

_RASTER_MAX_LAT = 75.0
# Bins and colours of the page's layers: keep in step with LAYERS in dashboard.js.
# Last, the row a latitude is in: a light-pollution cell begins at a multiple of
# 0.1°, an elevation or horizon cell is centred on one.
_RASTERS = {
    "bortle": (
        light_pollution._load_grid,
        (3, 4, 5, 6, 7),
        ("#5a2a08", "#84400f", "#b35c18", "#e08a3c", "#fbc98f"),
        np.floor,
    ),
    "elevation": (
        terrain.load_raster,
        (250, 500, 1000, 1500, 2500),
        ("#40341f", "#665433", "#92794e", "#c0a77c", "#f0e4c8"),
        np.round,
    ),
    "horizon": (
        terrain.load_horizon_raster,
        (0.5, 1, 2, 4, 7),
        ("#4a1a3c", "#6e2a5a", "#96447e", "#c275a8", "#e8b5d6"),
        np.round,
    ),
}


def _mercator_rows(width: int, max_lat: float) -> np.ndarray:
    """Latitude of each row of a Mercator picture of the world, *width* pixels wide, north first."""
    y_max = float(np.arcsinh(np.tan(np.radians(max_lat))))  # Mercator y of the top edge
    rows = int(round(width * y_max / np.pi))  # square Mercator pixels
    # The middle of each row of pixels: the page stretches the picture from
    # edge to edge, so its first row is not on the edge but half a row in.
    y = y_max - (np.arange(rows) + 0.5) * (2 * y_max / rows)
    return np.degrees(np.arctan(np.sinh(y)))


@functools.cache
def _raster_png(name: str) -> bytes | None:
    from PIL import Image

    load, bins, colours, row = _RASTERS[name]
    raster = load()
    if raster is None:
        return None
    height, width = raster.shape
    lat = _mercator_rows(width, _RASTER_MAX_LAT)
    idx = np.clip(row((90.0 - lat) / 180.0 * height).astype(int), 0, height - 1)
    steps = np.digitize(raster[idx, :], bins).astype(
        np.uint8
    )  # 0 = under the first bin
    img = Image.fromarray(steps, mode="P")
    palette = [0, 0, 0]
    for colour in colours:
        palette += [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
    img.putpalette(palette)
    buf = io.BytesIO()
    img.save(buf, format="PNG", transparency=0, optimize=True)
    return buf.getvalue()


# Drawing one takes seconds and 170 MB: one at a time, and once for all who ask together.
_raster_lock = asyncio.Lock()


async def _raster_response(name: str) -> Response:
    async with _raster_lock:
        png = await asyncio.to_thread(_raster_png, name)
    if png is None:
        raise HTTPException(status_code=404, detail="This server has no such raster.")
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@api.get(
    "/lightpollution.png",
    summary="The Bortle raster as a Web Mercator overlay (±75° latitude).",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def light_pollution_png():
    return await _raster_response("bortle")


@api.get(
    "/horizon.png",
    summary="The poleward-horizon raster as a Web Mercator overlay (map box only).",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def horizon_png():
    return await _raster_response("horizon")


@api.get(
    "/elevation.png",
    summary="The elevation raster as a Web Mercator overlay (±75° latitude).",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def elevation_png():
    return await _raster_response("elevation")


# ── The oval ──────────────────────────────────────────────────────────────────

_OVAL_MAX_LAT = 85.0  # keep in step with drawOval in dashboard.js
_OVAL_WIDTH = 720  # pixels: half a degree each, and OVATION's grid is 1°
_OVAL_RGB = (0x4A, 0xDE, 0x80)  # --oval in style.css


# OVATION builds a new interpolator with each download, and one is only ever equal
# to itself, so the last picture is kept until the next download.
@functools.lru_cache(maxsize=1)
def _oval_png(interp) -> bytes:
    """Draw the OVATION probability as a green glow, clear under 1 % and denser as it rises."""
    from PIL import Image

    lon = (np.arange(_OVAL_WIDTH) + 0.5) * 360 / _OVAL_WIDTH - 180
    lats, lons = np.meshgrid(
        _mercator_rows(_OVAL_WIDTH, _OVAL_MAX_LAT), lon, indexing="ij"
    )
    prob = interp((lons % 360, lats))
    # Chosen by eye: a quiet oval (10-30 %) shows, and a storm's 50 and 75 % still differ.
    # The legend has the same colours: LAYERS.overhead in dashboard.js.
    opacity = 0.85 * (1 - np.exp(-np.maximum(prob - 1, 0) / 30))
    img = Image.fromarray(np.rint(opacity * 255).astype(np.uint8), mode="P")
    img.putpalette(_OVAL_RGB * 256)  # one colour; the pixel's value is its opacity
    buf = io.BytesIO()
    img.save(buf, format="PNG", transparency=bytes(range(256)))
    return buf.getvalue()


@api.get(
    "/oval.png",
    summary="The OVATION auroral oval as a Web Mercator overlay (±85° latitude).",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def oval_png():
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            sw = await grid_module.space_weather(client)
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="OVATION data is unavailable right now."
        ) from exc
    async with _raster_lock:
        png = await asyncio.to_thread(_oval_png, sw.interp)
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )


# ── Kp history and forecast ───────────────────────────────────────────────────

_OUTLOOK_PAST = dt.timedelta(days=3)


@api.get(
    "/kp-outlook",
    response_model=KpOutlookOut,
    summary="Observed and predicted 3-hourly Kp (NOAA).",
)
async def kp_outlook(response: Response):
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            steps = await fetch_kp_outlook(client)  # cached 30 min
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="The Kp forecast is unavailable right now."
        ) from exc
    now = dt.datetime.now(dt.UTC)
    _cache(response, 600)
    return KpOutlookOut(
        now=now,
        steps=[
            KpStepOut(time=s.time, kp=s.kp, kind=s.kind)
            for s in steps
            if s.time >= now - _OUTLOOK_PAST
        ],
    )


@api.get(
    "/kp-27-day",
    response_model=KpDaysOut,
    summary="NOAA's 27-day outlook: the largest Kp of each day from today.",
)
async def kp_27_day(response: Response):
    today = dt.datetime.now(dt.UTC).date()
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            outlook = await fetch_kp_days(client)  # cached 6 h
        days = [KpDayOut(date=d, kp=kp) for d, kp in outlook.days if d >= today]
        if not days:
            raise ValueError("every day of the outlook has passed")
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="The 27-day outlook is unavailable right now."
        ) from exc
    _cache(response, 3600)
    return KpDaysOut(issued=outlook.issued, days=days)


@api.get(
    "/solar-wind",
    response_model=SolarWindOut,
    summary="The solar wind of the last 6 hours, in 5-minute means (NOAA).",
)
async def solar_wind(response: Response):
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            steps = await fetch_solar_wind(client)  # cached 5 min
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="The solar wind is unavailable right now."
        ) from exc
    _cache(response, 60)
    return SolarWindOut(steps=[WindStepOut(**vars(s)) for s in steps])


@api.get(
    "/storm-watch",
    response_model=StormWatchesOut,
    summary="NOAA's geomagnetic storm watch, null when none is out.",
)
async def storm_watch(response: Response):
    try:
        async with httpx.AsyncClient(verify=_TLS) as client:
            watch = await fetch_storm_watch(client)  # cached 5 min
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="NOAA's storm watches are unavailable right now."
        ) from exc
    _cache(response, 300)
    return StormWatchesOut(watch=StormWatchOut(**vars(watch)) if watch else None)


# ── Place search ──────────────────────────────────────────────────────────────
# Nominatim allows one request a second and no autocomplete, so the page only
# calls this on submit ("lat, lon" input never reaches the server), answers are
# remembered, and lookups have their own budget.

_locate_cache: dict[
    str, LocateOut
] = {}  # grows by at most the daily budget, like geocode's own cache


# ── Photos members share ──────────────────────────────────────────────────────

# How many photos one answer lists, the newest.
_MAX_PHOTOS = 500


class PhotoOut(BaseModel):
    name: str
    """Of the picture: /api/public/photos/<name>.jpg, and <name>_s.jpg for a small one."""
    observed_at: dt.datetime
    lat: float
    lon: float
    """The centre of a square of about 50 km that the place is in, not the place."""
    timezone: str | None = None
    """IANA zone of that centre, to show the time in."""
    saw_aurora: bool
    intensity: int | None
    kp: float | None


def _shared_photos() -> list[dict]:
    """
    Read the list of shared photos that the member pages keep.

    A file, not the database: the public pages never read that.
    shortcut: read on every request, a few kB; cache it by mtime if it grows.
    """
    if not settings.photo_dir:
        raise HTTPException(status_code=404, detail="This server shows no photos.")
    try:
        return json.loads(settings.public_photos.read_text())
    except (OSError, ValueError):  # nothing shared yet, the folder away, a cut-off file
        return []


@api.get(
    "/photos",
    response_model=list[PhotoOut],
    summary="The photos members chose to show, newest first, with blurred places.",
)
def shared_photos(
    response: Response,
    days: int = Query(1, ge=0, le=36500, description="How far back; 0 for all."),
):
    listed = _shared_photos()
    if days:
        since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()
        # Both are ISO times in UTC, so they compare as text.
        listed = [p for p in listed if p["observed_at"] >= since[:19]]
    _cache(response, 60)
    return listed[:_MAX_PHOTOS]


@api.get(
    "/photos/{file}",
    summary="A shared photo (<name>.jpg) or its small picture (<name>_s.jpg).",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
def shared_photo(file: str = Path(pattern="^[0-9a-f]{32}(_s)?\\.jpg$")):
    # Only what is on the list: a private photo's file is in the same folder.
    name = file[:32]
    if not any(p["name"] == name for p in _shared_photos()):
        raise HTTPException(status_code=404, detail="No such photo.")
    try:
        data = (settings.public_photos.parent / file).read_bytes()
    except OSError:
        raise HTTPException(status_code=404, detail="No such photo.") from None
    return Response(
        data,
        media_type="image/jpeg",
        # Short: a photo its member stops sharing must stop showing.
        headers={
            "Cache-Control": "public, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


@api.get("/locate", response_model=LocateOut, summary="Coordinates of a place name.")
async def locate(
    request: Request,
    response: Response,
    q: str = Query(min_length=2, max_length=80),
):
    query = " ".join(q.split()).lower()
    hit = _locate_cache.get(query)
    if hit is None:
        wait = _locate_budget.take(who=visitor(request))
        if wait is not None:
            raise too_many(wait, "place searches")
        try:
            lat, lon = await asyncio.to_thread(
                geocode, query
            )  # blocking HTTP + disk cache
        except ValueError as exc:
            # A plus code's error says what is wrong with the code.
            known = isinstance(exc, PlusCodeError)
            raise HTTPException(
                status_code=404,
                detail=str(exc) if known else "No place found by that name.",
            ) from None
        except Exception as exc:
            log.warning("Public geocode failed: %s", exc)
            raise HTTPException(
                status_code=502, detail="The place search is unavailable right now."
            ) from exc
        hit = _locate_cache[query] = LocateOut(lat=lat, lon=lon)
    _cache(response, 3600)
    return hit


_places_cache: dict[tuple[str, bool], PlacesOut] = {}
_PLACES_CACHE_MAX = 2000


@api.get(
    "/places",
    response_model=PlacesOut,
    summary="Places whose name starts like the text typed so far, or US addresses like it.",
)
async def places(
    request: Request,
    response: Response,
    q: str = Query(min_length=3, max_length=200),
    address: bool = Query(
        False, description="US street addresses, for a text /locate did not find."
    ),
):
    query = " ".join(q.split()).lower()
    hit = _places_cache.get((query, address))
    if hit is None:
        wait = _places_budget.take(who=visitor(request))
        if wait is not None:
            raise too_many(wait, "place searches")
        try:
            found = await (us_addresses if address else suggest)(query)
        except (httpx.HTTPError, ValueError, LookupError, TypeError) as exc:
            log.warning("Place suggestions failed: %s", type(exc).__name__)
            raise HTTPException(
                status_code=502, detail="No suggestions right now."
            ) from exc
        hit = PlacesOut(
            places=[
                PlaceOut(label=label, lat=lat, lon=lon) for label, lat, lon in found
            ]
        )
        if len(_places_cache) >= _PLACES_CACHE_MAX:
            del _places_cache[next(iter(_places_cache))]
        _places_cache[query, address] = hit
    _cache(response, 3600)
    return hit


api.include_router(sky_module.api)
router.include_router(api)


# ── The page ──────────────────────────────────────────────────────────────────


def _page(name: str) -> FileResponse:
    return FileResponse(
        STATIC_DIR / name,
        headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": CONTENT_SECURITY_POLICY,
        },
    )


@router.get("/", include_in_schema=False)
def dashboard():
    return _page("index.html")


@router.get("/gallery", include_in_schema=False)
def gallery():
    return _page("gallery.html")


@router.get("/meteors", include_in_schema=False)
def meteors_page():
    return _page("meteors.html")


@router.get("/sky", include_in_schema=False)
def sky_chart():
    return _page("sky.html")


@router.get("/comets", include_in_schema=False)
def comets_page():
    return _page("comets.html")


class _RecheckedStaticFiles(StaticFiles):
    """
    Static files a browser asks about before it reuses its copy.

    Without a ``Cache-Control`` a browser may keep a file for a tenth of its
    age, so after an update a page ran its new HTML with the old stylesheet.
    The pages are in this folder too, so they carry their policy here as well.
    The service worker (``sw.js``) is allowed the whole site from here.
    """

    def file_response(self, full_path, *args, **kwargs) -> Response:
        response = super().file_response(full_path, *args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        if os.path.basename(full_path) == "sw.js":
            # A worker may serve only the folder it is in unless its file says
            # more, and the pages it shows notifications for are at /.
            response.headers["Service-Worker-Allowed"] = "/"
        return response


def mount_static(app: FastAPI) -> None:
    """Serve src/opennight/public/static at /static (CSS and JS for the pages; no secrets)."""
    app.mount("/static", _RecheckedStaticFiles(directory=STATIC_DIR), name="static")
