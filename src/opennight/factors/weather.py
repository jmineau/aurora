"""
Cloud cover and precipitable water vapour from the Open-Meteo Forecast API.

Both are fetched in a single request since they share the same endpoint.  The
low/mid/high cloud layers are needed because they are not equally opaque
(``score.effective_cloud_cover``).

Precipitable water vapour (PWV) is the integrated water vapour column in mm
(Open-Meteo ``total_column_integrated_water_vapour``, kg/m² = mm).  The field is
served by both the forecast endpoint and the ERA5 archive endpoint, so live
scoring and the backfill read the same quantity.

Water vapour itself barely absorbs at the auroral lines (557.7 / 630 nm); a moist
column matters because it comes with haze (hygroscopic aerosol growth), thin
unresolved cloud and a brighter, milkier sky.  f_pwv is therefore a humidity
proxy with a small weight, and the calibration fit decides what it is worth.

Data sources (free, no key): https://api.open-meteo.com/v1/forecast and
https://archive-api.open-meteo.com/v1/archive
"""

import datetime as dt
from dataclasses import dataclass

import httpx

from opennight import geometry, openmeteo

_URL = "https://api.open-meteo.com/v1/forecast"
_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
# The archive refuses an earlier day, so nothing before it can be reconstructed.
ARCHIVE_START = dt.datetime(1940, 1, 1, tzinfo=dt.UTC)
_PWV_VAR = "total_column_integrated_water_vapour"
_HOURLY_VARS = (
    f"cloud_cover,cloud_cover_low,cloud_cover_mid,cloud_cover_high,{_PWV_VAR}"
)
# Distance poleward (toward the geomagnetic pole) to sample the "northern horizon"
# cloud that obscures low aurora — roughly where a low sight line is at cloud height.
_CLOUD_SAMPLE_M = 60_000.0


# Used only if the PWV series is missing or null for the hour.  AlertLog rows from
# before 2026-12 all carry this constant: their pwv is not a measurement.
_DEFAULT_PWV_MM = 20.0  # typical mid-latitude column


def _extract_pwv(hourly: dict, idx: int) -> float:
    """
    PWV (mm) at hour *idx*, or a mid-latitude default if unavailable.

    Guards against a missing/short/null series rather than indexing blindly.
    """
    series = hourly.get(_PWV_VAR)
    if series and idx < len(series) and series[idx] is not None:
        return float(series[idx])
    return _DEFAULT_PWV_MM


@dataclass
class WeatherResult:
    cloud_cover: float  # total cloud cover overhead, 0–100 %
    low_cloud: float  # low-level cloud cover, 0–100 %
    mid_cloud: float  # mid-level cloud cover, 0–100 %
    high_cloud: float  # high-level cloud cover, 0–100 %
    pwv_mm: float  # precipitable water vapour, mm
    cloud_cover_poleward: float = (
        0.0  # total cloud toward the poleward horizon, 0–100 %
    )
    # Layer covers at the poleward point (None: scoring falls back to the total).
    low_cloud_poleward: float | None = None
    mid_cloud_poleward: float | None = None
    high_cloud_poleward: float | None = None

    @property
    def overhead_layers(self) -> tuple:
        """(low, mid, high, total) overhead, for score.sightline_cloud_cover."""
        return (self.low_cloud, self.mid_cloud, self.high_cloud, self.cloud_cover)

    @property
    def poleward_layers(self) -> tuple:
        """(low, mid, high, total) toward the poleward horizon."""
        return (
            self.low_cloud_poleward,
            self.mid_cloud_poleward,
            self.high_cloud_poleward,
            self.cloud_cover_poleward,
        )


def _cover(value: float | None) -> float:
    """Cloud cover in percent; a missing value is overcast, never a clear sky."""
    return 100.0 if value is None else float(value)


def _parse_weather(loc: dict, target: dt.datetime) -> WeatherResult:
    h = loc["hourly"]
    idx = openmeteo.hour_index(h["time"], target)
    return WeatherResult(
        cloud_cover=_cover(h["cloud_cover"][idx]),
        low_cloud=_cover(h["cloud_cover_low"][idx]),
        mid_cloud=_cover(h["cloud_cover_mid"][idx]),
        high_cloud=_cover(h["cloud_cover_high"][idx]),
        pwv_mm=_extract_pwv(h, idx),
    )


def _combine(data, target: dt.datetime) -> WeatherResult:
    """Overhead WeatherResult (data[0]) plus poleward cloud (data[1])."""
    locs = openmeteo.locations(data)
    result = _parse_weather(locs[0], target)
    pole = _parse_weather(locs[-1], target)  # single-point response: overhead stands in
    result.cloud_cover_poleward = pole.cloud_cover
    result.low_cloud_poleward = pole.low_cloud
    result.mid_cloud_poleward = pole.mid_cloud
    result.high_cloud_poleward = pole.high_cloud
    return result


# _extract_pwv has a default, so a missing PWV must not cost the cloud forecast.
_OPTIONAL_VARS = (_PWV_VAR,)
_forecasts = openmeteo.HourlyCache(_URL, _HOURLY_VARS, optional=_OPTIONAL_VARS)


def _two_points(lat: float, lon: float) -> list[tuple[float, float]]:
    """Return the overhead point and the point poleward of it."""
    bearing = geometry.geomagnetic_pole_bearing(lat, lon)
    return [(lat, lon), geometry.destination_point(lat, lon, bearing, _CLOUD_SAMPLE_M)]


async def fetch_forecast(
    client: httpx.AsyncClient, lat: float, lon: float
) -> list[dict]:
    """
    Hourly cloud and PWV for the next days at the overhead and the poleward point.

    Raw Open-Meteo locations ``[overhead, poleward]``; ``_combine(locs, when)``
    reads any hour from them (the current one, or tonight's: tonight.py).
    Served from the shared cache (``openmeteo.HourlyCache``) for an hour.
    """
    return await _forecasts.get(client, _two_points(lat, lon))


async def prefetch(
    client: httpx.AsyncClient, points: list[tuple[float, float]]
) -> None:
    """
    Fetch the forecasts of many (lat, lon) in one batch.

    The per-point ``fetch_weather`` calls that follow are then cache reads.
    """
    await _forecasts.get(
        client, [c for lat, lon in points for c in _two_points(lat, lon)]
    )


async def fetch_weather(
    client: httpx.AsyncClient, lat: float, lon: float
) -> WeatherResult:
    """Fetch overhead + poleward cloud and PWV for the current hour at (lat, lon)."""
    return _combine(await fetch_forecast(client, lat, lon), dt.datetime.now(dt.UTC))


async def fetch_overhead(
    client: httpx.AsyncClient, points: list[tuple[float, float]]
) -> list[WeatherResult]:
    """Overhead cloud and PWV for the current hour: one coordinate per point, not two."""
    locs = await _forecasts.get(client, points)
    now = dt.datetime.now(dt.UTC)
    return [_parse_weather(loc, now) for loc in locs]


def cached_weather(lat: float, lon: float) -> WeatherResult | None:
    """Return what ``fetch_weather`` would from the cache alone, or None."""
    locs = [_forecasts.cached(c) for c in _two_points(lat, lon)]
    return _combine(locs, dt.datetime.now(dt.UTC)) if all(locs) else None


async def fetch_weather_archive(
    client: httpx.AsyncClient, lat: float, lon: float, when: dt.datetime
) -> WeatherResult:
    """
    Reconstruct overhead + poleward cloud / PWV at (lat, lon) for a past *when*.

    Uses the Open-Meteo ERA5 archive.  For backfilling ground-truth observations,
    so an hour without cloud data raises ValueError: the fit must not train on
    a stand-in value.
    """
    date = when.strftime("%Y-%m-%d")
    points = _two_points(lat, lon)
    params = {
        "latitude": ",".join(str(p[0]) for p in points),
        "longitude": ",".join(str(p[1]) for p in points),
        "hourly": _HOURLY_VARS,
        "start_date": date,
        "end_date": date,
        "timezone": "UTC",
    }
    resp = await client.get(_ARCHIVE_URL, params=params, timeout=30.0)
    resp.raise_for_status()
    locs = openmeteo.locations(resp.json())
    for h in (loc["hourly"] for loc in locs):
        idx = openmeteo.hour_index(h["time"], when)
        if any(h[v][idx] is None for v in _HOURLY_VARS.split(",") if v != _PWV_VAR):
            raise ValueError(f"no archived cloud cover for {when:%Y-%m-%d %H:%M} UTC")
    return _combine(locs, when)
