"""
Aerosol Optical Depth (AOD) at 550 nm from CAMS via Open-Meteo Air Quality.

AOD quantifies the integrated extinction of light by aerosols through the
full atmospheric column.  High AOD events (dust storms, wildfire smoke, haze)
can significantly reduce the visibility of faint aurora.

Beer-Lambert transmittance: T = exp(-AOD × airmass).  With typical aurora
near 30° elevation the effective airmass is ~2.

Data source: https://air-quality-api.open-meteo.com/v1/air-quality
             (CAMS European Centre for Medium-Range Weather Forecasts)
             Free, no API key required.
"""

import datetime as dt
from dataclasses import dataclass

import httpx

from aurora import openmeteo

_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"


@dataclass
class AODResult:
    aod: float  # aerosol optical depth at 550 nm (dimensionless)


_HOURLY_VARS = "aerosol_optical_depth"
_forecasts = openmeteo.HourlyCache(_URL, _HOURLY_VARS)


async def fetch_aod_forecast(client: httpx.AsyncClient, lat: float, lon: float) -> dict:
    """
    Hourly AOD for the next days at (lat, lon): the raw Open-Meteo location.

    The input of ``_parse_aod``.  Served from the shared cache for a few hours.
    """
    return (await _forecasts.get(client, [(lat, lon)]))[0]


async def prefetch(
    client: httpx.AsyncClient, points: list[tuple[float, float]]
) -> None:
    """Fetch the AOD forecasts of many (lat, lon) in one batch (see weather.prefetch)."""
    await _forecasts.get(client, points)


async def fetch_aod(client: httpx.AsyncClient, lat: float, lon: float) -> AODResult:
    """Fetch the current-hour AOD at (lat, lon)."""
    return _parse_aod(
        await fetch_aod_forecast(client, lat, lon), dt.datetime.now(dt.UTC)
    )


def cached_aod(lat: float, lon: float) -> AODResult | None:
    """Return what ``fetch_aod`` would from the cache alone, or None."""
    loc = _forecasts.cached((lat, lon))
    return _parse_aod(loc, dt.datetime.now(dt.UTC)) if loc else None


_DEFAULT_AOD = 0.1  # low background value when CAMS has no data for this cell/time


def _parse_aod(data: dict, target: dt.datetime) -> AODResult:
    idx = openmeteo.hour_index(data["hourly"]["time"], target)
    raw = data["hourly"]["aerosol_optical_depth"][idx]
    return AODResult(aod=float(raw) if raw is not None else _DEFAULT_AOD)


async def fetch_aod_archive(
    client: httpx.AsyncClient, lat: float, lon: float, when: dt.datetime
) -> AODResult:
    """
    Reconstruct AOD at (lat, lon) for a past *when* (UTC) from CAMS history.

    Falls back to a low background value if the archive has no coverage.
    """
    date = when.strftime("%Y-%m-%d")
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": _HOURLY_VARS,
        "start_date": date,
        "end_date": date,
        "timezone": "UTC",
    }
    try:
        resp = await client.get(_URL, params=params, timeout=30.0)
        resp.raise_for_status()
        return _parse_aod(resp.json(), when)
    except (httpx.HTTPError, KeyError, IndexError):
        return AODResult(aod=_DEFAULT_AOD)
