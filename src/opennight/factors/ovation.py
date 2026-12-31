"""
NOAA SWPC OVATION Prime aurora probability model.

OVATION ingests real-time solar wind data from DSCOVR and produces a 1°×1°
global grid of aurora probability (0–100) updated every ~30 minutes.

Rather than sampling the probability directly overhead the observer (which
under-predicts what mid-latitude viewers see), we sample *poleward* and
*equatorward* profiles — the probability at ground points marching toward and
away from the geomagnetic pole — and let opennight.geometry decide which point
is best above the observer's horizon given the emission altitude.  See
opennight.geometry for the reasoning.

The fitted interpolator (not just the raw JSON) is cached for CACHE_TTL_SECONDS,
so repeated location checks in a cycle reuse one download *and* one grid build.

Data source: https://services.swpc.noaa.gov/json/ovation_aurora_latest.json
"""

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass, field

import httpx
import numpy as np
from scipy.interpolate import RegularGridInterpolator

from opennight import geometry
from opennight.config import settings

log = logging.getLogger(__name__)

_URL = "https://services.swpc.noaa.gov/json/ovation_aurora_latest.json"
_CACHE_TTL_SECONDS = 15 * 60  # re-fetch after 15 minutes
# When a refresh fails, keep using a grid up to this old (the feed updates about
# every 30 min, so this is two missed updates), and wait this long before asking
# NOAA again: reach scores ~100 sites per cycle through fetch_ovation.
# The same limit holds for how far the grid's own Forecast Time may lie behind the
# clock, for when NOAA keeps serving an old file.  A healthy grid is made for about
# an hour ahead (59 min on 2026-12-28), so it never comes near the limit.
_STALE_LIMIT_SECONDS = 60 * 60
_RETRY_AFTER_SECONDS = 60
# With no grid to fall back on the wait is short: every caller fails meanwhile.
_RETRY_FIRST_SECONDS = 5
# For the whole download: httpx's own limit is per read, and the lock is held.
_DOWNLOAD_SECONDS = 30
_retry_at: dt.datetime | None = None
# One download for all who find the grid expired together; the rest wait for it.
_lock = asyncio.Lock()

# Cached fitted model: (interpolator, observation_time, forecast_time, fetched_at).
_cache: tuple[RegularGridInterpolator, dt.datetime, dt.datetime, dt.datetime] | None = (
    None
)


Profile = list[tuple[float, float]]


@dataclass
class OVATIONResult:
    probability: float  # OVATION probability directly overhead, 0–100
    observation_time: dt.datetime
    forecast_time: dt.datetime
    # Poleward and equatorward samples: lists of (ground_distance_m, probability).
    poleward_profile: Profile = field(default_factory=list)
    equatorward_profile: Profile = field(default_factory=list)
    # Geometry-aware fields, filled in by the checker once terrain is known.
    visible_probability: float | None = None  # best prob above the horizon, 0–100
    visible_elevation_deg: float | None = None  # elevation it appears at
    visible_equatorward: bool = False  # it is on the equatorward side of the sky


def _build_interpolator(data: dict) -> RegularGridInterpolator:
    """
    Build a bilinear interpolator over the OVATION probability grid.

    The coordinate list is [[lon (0–359), lat (−90–90), probability], ...].
    The 0° column is repeated at 360° so that a query between 359° and 360°
    (1°W to Greenwich) interpolates across the meridian instead of falling off
    the grid.
    """
    coords = np.asarray(data["coordinates"], dtype=np.float64)  # (N, 3)
    grid_lons = np.arange(0, 361, dtype=np.float64)  # 361 values, 360 == 0
    grid_lats = np.arange(-90, 91, dtype=np.float64)  # 181 values
    prob_grid = np.zeros((360, 181), dtype=np.float64)

    lo_idx = np.mod(np.round(coords[:, 0]).astype(int), 360)
    la_idx = np.round(coords[:, 1]).astype(int) + 90
    prob_grid[lo_idx, la_idx] = coords[:, 2]
    prob_grid = np.vstack([prob_grid, prob_grid[:1]])  # wrap 0° onto 360°

    return RegularGridInterpolator(
        (grid_lons, grid_lats),
        prob_grid,
        method="linear",
        bounds_error=False,
        fill_value=0.0,
    )


def _parse(
    resp: httpx.Response,
) -> tuple[RegularGridInterpolator, dt.datetime, dt.datetime]:
    """Return the fitted grid, its observation time and the time it is for."""
    data = resp.json()
    return (
        _build_interpolator(data),
        dt.datetime.fromisoformat(data["Observation Time"].replace("Z", "+00:00")),
        dt.datetime.fromisoformat(data["Forecast Time"].replace("Z", "+00:00")),
    )


def sample_poleward_profile(
    interp: RegularGridInterpolator,
    lat: float,
    lon: float,
    distances: list[float],
) -> Profile:
    """OVATION probability at each poleward ground point (pure; no I/O)."""
    return sample_profiles(interp, [(lat, lon)], distances)[0][0]


def sample_profiles(
    interp: RegularGridInterpolator,
    points: list[tuple[float, float]],
    distances: list[float],
) -> list[tuple[Profile, Profile]]:
    """Poleward and equatorward profiles of many points; one interpolation serves them all."""
    if not points or not distances:
        return [([], []) for _ in points]
    query = []
    for lat, lon in points:
        bearing = geometry.geomagnetic_pole_bearing(lat, lon)
        for offset in (0.0, 180.0):
            for d in distances:
                plat, plon = geometry.destination_point(
                    lat, lon, (bearing + offset) % 360.0, d
                )
                query.append((plon % 360.0, plat))
    probs = np.clip(interp(np.array(query)), 0.0, 100.0).reshape(
        len(points), 2, len(distances)
    )
    return [
        (
            list(zip(distances, map(float, pole), strict=True)),
            list(zip(distances, map(float, eq), strict=True)),
        )
        for pole, eq in probs
    ]


async def fetch_ovation(
    client: httpx.AsyncClient, lat: float, lon: float
) -> OVATIONResult:
    """Fetch the latest OVATION grid and sample it overhead, poleward and equatorward."""
    global _cache, _retry_at

    async with _lock:
        now = dt.datetime.now(dt.UTC)
        expired = (
            _cache is None or (now - _cache[3]).total_seconds() > _CACHE_TTL_SECONDS
        )
        if expired and (_retry_at is None or now >= _retry_at):
            try:
                async with asyncio.timeout(_DOWNLOAD_SECONDS):
                    resp = await client.get(_URL, timeout=20.0)
                resp.raise_for_status()
                # A megabyte of JSON and 65,000 grid points: off the event loop.
                interp, obs_time, fcast_time = await asyncio.to_thread(_parse, resp)
                if (now - fcast_time).total_seconds() > _STALE_LIMIT_SECONDS:
                    raise ValueError(
                        f"the OVATION feed stopped: its grid is for {fcast_time:%Y-%m-%d %H:%M} UTC"
                    )
                _cache, _retry_at = (interp, obs_time, fcast_time, now), None
            except (
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                LookupError,
                TypeError,
                AttributeError,
            ) as exc:
                # A truncated, empty, misshapen or failed download: fall back to
                # the last grid.  TypeError, AttributeError: JSON of another
                # shape, such as null for the object or for one of its times.
                _retry_at = dt.datetime.now(dt.UTC) + dt.timedelta(
                    seconds=_RETRY_AFTER_SECONDS if _cache else _RETRY_FIRST_SECONDS
                )
                if _cache is None:
                    raise
                log.warning(
                    "OVATION refresh failed (%r); using the grid fetched %.0f min ago.",
                    exc,
                    (now - _cache[3]).total_seconds() / 60,
                )
    # Too old by its fetch or by its forecast time, whichever is earlier.
    if _cache is None or (now - min(_cache[2:])).total_seconds() > _STALE_LIMIT_SECONDS:
        raise RuntimeError(
            "No OVATION grid younger than "
            f"{_STALE_LIMIT_SECONDS // 60} min: NOAA refreshes keep failing."
        )

    interp, obs_time, fcast_time, _ = _cache

    lon_norm = lon % 360.0
    overhead = float(np.clip(interp([[lon_norm, lat]])[0], 0.0, 100.0))
    distances = geometry.sample_distances(settings.aurora_emission_km * 1000.0)
    poleward, equatorward = sample_profiles(interp, [(lat, lon)], distances)[0]

    return OVATIONResult(
        probability=overhead,
        observation_time=obs_time,
        forecast_time=fcast_time,
        poleward_profile=poleward,
        equatorward_profile=equatorward,
    )
