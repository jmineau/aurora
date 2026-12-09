"""Public, read-only JSON for the dashboard, plus the page itself.

    GET /                         the dashboard (static HTML)
    GET /api/public/conditions    Kp, OVATION summary, calibration status
    GET /api/public/grid          coarse visibility grid for the map
    GET /api/public/oval          the OVATION auroral oval, thinned
    GET /api/public/point         full score at one point (click readout)
    GET /api/public/kp-outlook    observed + predicted 3-hourly Kp (chart)
    GET /api/public/locate        place name → coordinates (search box)

Rules for this module, because it is the part of the server meant for the open
internet (see docs/service-design.md):

* **No database access.**  Nothing here can return a subscriber, recipient,
  token or log row, because nothing here opens a session.
* Every response is a Pydantic model; add fields deliberately.
* Every endpoint is cached, and the two that can trigger upstream calls per
  request (``/point``, ``/locate``) each have a server-wide budget.
"""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import logging
import re
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from aurora import grid as grid_module
from aurora.config import settings
from aurora.factors.kp_outlook import fetch_kp_outlook
from aurora.geocoding import geocode
from aurora.score import FACTOR_NAMES

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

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
    south_max_pct: float
    north_edge_lat: float | None
    """Most equatorward latitude where the probability reaches 10 % (north)."""
    south_edge_lat: float | None


class CalibrationOut(BaseModel):
    active: bool
    """True when scores are fitted probabilities; False = hand-tuned heuristic."""
    n_samples: int | None = None
    n_positive: int | None = None
    trained_at: str | None = None


class ConditionsOut(BaseModel):
    instance_name: str
    updated_at: dt.datetime
    stale: bool
    """True when NOAA could not be reached and these are the last good values."""
    kp: KpOut
    ovation: OvationOut
    calibration: CalibrationOut


class GridOut(BaseModel):
    computed_at: dt.datetime
    weather_at: dt.datetime
    forecast_time: dt.datetime
    stale: bool
    calibrated: bool
    kp: float
    lat_step: float
    lon_step: float
    lats: list[float]
    """Cell-centre latitudes, south to north."""
    lons: list[float]
    """Cell-centre longitudes, west to east."""
    score: list[list[int]]
    """Visibility score 0–100, indexed [lat][lon]."""
    aurora: list[list[int]]
    """OVATION probability visible above the poleward horizon, percent."""
    cloud: list[list[int]]
    dark: list[list[float]]
    """Darkness gate: 0 in daylight, 1 at night."""
    notes: str


class OvalOut(BaseModel):
    forecast_time: dt.datetime
    step_deg: int
    min_probability: float
    cells: list[tuple[float, float, int]]
    """(lat, lon, probability %): the south-west OVATION node of each step×step block.
    The block spans lat−0.5 … lat+step−0.5 (same in lon); the value is its maximum."""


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


class KpStepOut(BaseModel):
    time: dt.datetime
    """Start of the 3-hour interval (UTC)."""
    kp: float
    kind: str
    """"observed", "estimated" or "predicted"."""


class KpOutlookOut(BaseModel):
    now: dt.datetime
    steps: list[KpStepOut]


class LocateOut(BaseModel):
    query: str
    lat: float
    lon: float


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


def _calibration_out(request: Request) -> CalibrationOut:
    cal = request.app.state.checker.calibration
    if cal is None:
        return CalibrationOut(active=False)
    return CalibrationOut(
        active=True, n_samples=cal.n_samples, n_positive=cal.n_positive, trained_at=cal.trained_at,
    )


def limiting_factor(factors: dict[str, float]) -> str:
    """The factor whose weighted transmittance f^w is lowest ("daylight" if the sun is up)."""
    if factors.get("dark", 1.0) <= 0.0:
        return "daylight"
    weighted = {
        name: factors[name] ** getattr(settings, f"weight_{name}")
        for name in FACTOR_NAMES if name in factors
    }
    return min(weighted, key=weighted.get) if weighted else "unknown"


def _cache(response: Response, seconds: int) -> None:
    response.headers["Cache-Control"] = f"public, max-age={seconds}"


# ── Conditions ────────────────────────────────────────────────────────────────

_last_conditions: ConditionsOut | None = None


@api.get("/conditions", response_model=ConditionsOut, summary="Current space weather and model status.")
async def conditions(request: Request, response: Response):
    global _last_conditions
    try:
        async with httpx.AsyncClient() as client:
            sw = await grid_module.space_weather(client)  # NOAA, behind 15 min / 5 min caches
    except Exception as exc:
        if _last_conditions is None:
            raise HTTPException(status_code=503, detail="Space-weather data is unavailable right now.") from exc
        log.warning("Conditions refresh failed (%s); serving the last good values.", exc)
        return _last_conditions.model_copy(update={"stale": True})
    summary = grid_module.ovation_summary(sw.interp)
    out = ConditionsOut(
        instance_name=settings.instance_name,
        updated_at=dt.datetime.now(dt.timezone.utc),
        stale=False,
        kp=KpOut(value=round(sw.kp, 2), level=kp_level(sw.kp)),
        ovation=OvationOut(
            observation_time=sw.observation_time,
            forecast_time=sw.forecast_time,
            north_max_pct=round(summary.north_max_pct, 1),
            south_max_pct=round(summary.south_max_pct, 1),
            north_edge_lat=summary.north_edge_lat,
            south_edge_lat=summary.south_edge_lat,
        ),
        calibration=_calibration_out(request),
    )
    _last_conditions = out
    _cache(response, 60)
    return out


# ── Grid and oval ─────────────────────────────────────────────────────────────

@api.get("/grid", response_model=GridOut, summary="Coarse visibility grid for the map.")
async def visibility_grid(request: Request, response: Response):
    try:
        g = await grid_module.get_grid(request.app.state.checker.calibration)
    except grid_module.GridUnavailable as exc:
        warming = str(exc) == "warming up"
        if not warming:
            log.warning("Grid unavailable: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=("The map is being prepared. It will appear in about a minute."
                    if warming else "The visibility grid is unavailable right now."),
            headers={"Retry-After": "30" if warming else "120"},
        ) from exc
    _cache(response, 60)
    return GridOut(
        computed_at=g.computed_at, weather_at=g.weather_at, forecast_time=g.forecast_time,
        stale=g.stale, calibrated=g.calibrated, kp=round(g.kp, 2),
        lat_step=g.spec.lat_step, lon_step=g.spec.lon_step, lats=g.lats, lons=g.lons,
        score=g.score, aurora=g.aurora, cloud=g.cloud, dark=g.dark, notes=g.notes,
    )


@api.get("/oval", response_model=OvalOut, summary="The OVATION auroral oval, thinned to 2° cells.")
async def oval(response: Response):
    try:
        async with httpx.AsyncClient() as client:
            sw = await grid_module.space_weather(client)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="OVATION data is unavailable right now.") from exc
    _cache(response, 300)
    return OvalOut(
        forecast_time=sw.forecast_time,
        step_deg=grid_module._OVAL_STEP_DEG,
        min_probability=grid_module._OVAL_MIN_PROB,
        cells=grid_module.oval_cells(sw.interp),
    )


# ── Point check (click readout) ───────────────────────────────────────────────
# The one public endpoint that can cause upstream calls per request, so it is
# rounded to 0.1° (~10 km), cached, and budgeted for the whole server.

_POINT_TTL_S = 600.0
_POINT_CACHE_MAX = 500
_point_cache: collections.OrderedDict[tuple[float, float], tuple[float, PointOut]] = collections.OrderedDict()

class Budget:
    """A server-wide cap on upstream work: at most N per minute and M per day.

    Shared by every visitor on purpose.  The thing being protected is this
    server's allowance with the upstream APIs, which a per-visitor limit would
    not bound (visitors are cheap to fake).  Per-visitor limits belong at the
    edge proxy.
    """

    def __init__(self, per_minute, per_day) -> None:
        self._per_minute, self._per_day = per_minute, per_day  # callables: settings may change
        self._calls: collections.deque[float] = collections.deque()

    def take(self, now: float | None = None) -> int | None:
        """Reserve one call.  None if allowed, else the seconds to wait."""
        now = time.monotonic() if now is None else now
        while self._calls and now - self._calls[0] > 86_400:
            self._calls.popleft()
        if len(self._calls) >= self._per_day():
            return int(86_400 - (now - self._calls[0])) + 1
        recent = [t for t in self._calls if now - t < 60.0]
        if len(recent) >= self._per_minute():
            return int(60.0 - (now - recent[0])) + 1
        self._calls.append(now)
        return None

    def clear(self) -> None:
        self._calls.clear()


_point_budget = Budget(lambda: settings.public_point_checks_per_minute,
                       lambda: settings.public_point_checks_per_day)
_locate_budget = Budget(lambda: settings.public_geocodes_per_minute,
                        lambda: settings.public_geocodes_per_day)


def reset_caches() -> None:
    """Forget cached responses and the budgets (tests)."""
    global _last_conditions
    _last_conditions = None
    _point_cache.clear()
    _locate_cache.clear()
    _point_budget.clear()
    _locate_budget.clear()


def _too_many(wait: int, what: str) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=f"Too many {what} right now. Try again shortly.",
        headers={"Retry-After": str(wait)},
    )


@api.get("/point", response_model=PointOut, summary="Visibility score at one point (rounded to 0.1°).")
async def point(
    request: Request,
    response: Response,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
):
    key = (round(lat, 1), round(lon, 1))
    now = time.monotonic()
    hit = _point_cache.get(key)
    if hit is not None and now - hit[0] < _POINT_TTL_S:
        _cache(response, 300)
        return hit[1]

    wait = _point_budget.take(now)
    if wait is not None:
        raise _too_many(wait, "point checks")
    try:
        result = await request.app.state.checker.check(*key)
    except Exception as exc:
        log.warning("Public point check failed at %s: %s", key, exc)
        raise HTTPException(status_code=502, detail="Upstream data is unavailable for this point.") from exc

    d = result.to_dict()
    out = PointOut(
        lat=key[0], lon=key[1],
        visibility_score=d["visibility_score"], calibrated=d["calibrated"],
        limiting_factor=limiting_factor(d["factors"]),
        kp_index=d["kp_index"], ovation_probability=d["ovation_probability"],
        aurora_elevation_deg=d["aurora_elevation_deg"],
        cloud_cover_pct=d["cloud_cover_pct"], cloud_poleward_pct=d["cloud_poleward_pct"],
        aod_550nm=d["aod_550nm"], moon_effective=d["moon_effective"], bortle=d["bortle"],
        elevation_m=d["elevation_m"], horizon_deg=d["horizon_deg"], factors=d["factors"],
        forecast_time=d["forecast_time"], checked_at=d["checked_at"],
    )
    _point_cache[key] = (now, out)
    while len(_point_cache) > _POINT_CACHE_MAX:
        _point_cache.popitem(last=False)
    _cache(response, 300)
    return out


# ── Kp history and forecast ───────────────────────────────────────────────────

_OUTLOOK_PAST = dt.timedelta(days=3)


@api.get("/kp-outlook", response_model=KpOutlookOut, summary="Observed and predicted 3-hourly Kp (NOAA).")
async def kp_outlook(response: Response):
    try:
        async with httpx.AsyncClient() as client:
            steps = await fetch_kp_outlook(client)  # cached 30 min
    except Exception as exc:
        raise HTTPException(status_code=503, detail="The Kp forecast is unavailable right now.") from exc
    now = dt.datetime.now(dt.timezone.utc)
    _cache(response, 600)
    return KpOutlookOut(
        now=now,
        steps=[KpStepOut(time=s.time, kp=s.kp, kind=s.kind) for s in steps if s.time >= now - _OUTLOOK_PAST],
    )


# ── Place search ──────────────────────────────────────────────────────────────
# Nominatim allows one request a second and no autocomplete, so the page only
# calls this on submit, answers are cached, and lookups have their own budget.

_LOCATE_CACHE_MAX = 500
_locate_cache: collections.OrderedDict[str, LocateOut] = collections.OrderedDict()
_LATLON = re.compile(r"\s*(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)\s*")


@api.get("/locate", response_model=LocateOut, summary="Coordinates of a place name or a \"lat, lon\" string.")
async def locate(response: Response, q: str = Query(min_length=2, max_length=80)):
    query = " ".join(q.split()).lower()
    m = _LATLON.fullmatch(query)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise HTTPException(status_code=422, detail="Latitude must be within ±90 and longitude within ±180.")
        return LocateOut(query=query, lat=lat, lon=lon)
    hit = _locate_cache.get(query)
    if hit is None:
        wait = _locate_budget.take()
        if wait is not None:
            raise _too_many(wait, "place searches")
        try:
            lat, lon = await asyncio.to_thread(geocode, query)  # blocking HTTP + disk cache
        except ValueError:
            raise HTTPException(status_code=404, detail="No place found by that name.") from None
        except Exception as exc:
            log.warning("Public geocode failed: %s", exc)
            raise HTTPException(status_code=502, detail="The place search is unavailable right now.") from exc
        hit = LocateOut(query=query, lat=lat, lon=lon)
        _locate_cache[query] = hit
        while len(_locate_cache) > _LOCATE_CACHE_MAX:
            _locate_cache.popitem(last=False)
    _cache(response, 3600)
    return hit


router.include_router(api)


# ── The page ──────────────────────────────────────────────────────────────────

@router.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


def mount_static(app: FastAPI) -> None:
    """Serve src/aurora/static at /static (CSS and JS for both pages; no secrets)."""
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
