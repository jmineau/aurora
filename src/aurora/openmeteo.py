"""
Everything that is shared between callers of the Open-Meteo APIs.

Open-Meteo's free tier allows 600 "calls" a minute, 5,000 an hour and 10,000 a
day per IP, and counts every coordinate in a request as one call (its
``X-RateLimit-*`` headers say so).  The alert checks, the reach sites, the
dashboard grid, point checks and nearby searches all leave from the same IP, so
they share:

* one **rate limiter** (``get``): every request waits its turn under
  ``COST_PER_MINUTE`` per host instead of bursting into a 429;
* one **hourly-forecast cache** type (``HourlyCache``): a location's forecast is
  hourly data, so it is fetched for three days at once, kept for
  ``FORECAST_TTL_S`` and indexed by the hour each cycle, and many locations are
  fetched in one request.  A subscription then costs 3 coordinates an hour
  (72 a day) instead of 3 every cycle (288 a day).

No FastAPI, no database.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

import httpx

log = logging.getLogger(__name__)

COST_PER_MINUTE = 500  # of Open-Meteo's 600, per host
CHUNK = 100  # coordinates per request
# How long a fetched hourly forecast is reused.  One hour: the US models behind
# Open-Meteo (HRRR) update hourly, and cloud is the factor that matters most, so an
# alert should not read the current hour from a run several hours old.
FORECAST_TTL_S = 3600
# When a refresh fails, the oldest forecast still used.  Beyond a few hours an
# old cloud forecast says little more than climatology, so the check fails instead.
STALE_LIMIT_S = 6 * 3600
_FORECAST_DAYS = 3  # so a cached forecast still covers the whole coming night
_CACHE_MAX = 2000  # coordinates kept per cache (public point checks add to it)

_spent: dict[str, list[tuple[float, int]]] = {}  # host -> [(monotonic time, cost)]
_caches: list[HourlyCache] = []


def client() -> httpx.AsyncClient:
    """
    Return an HTTP client that retries failed connects (never a read).

    On the Pi about one check in thirty was lost to a connect timeout.
    """
    return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=2))


async def pace(host: str, cost: int) -> None:
    """Wait until *cost* more calls to *host* fit in the last minute's allowance."""
    while True:
        now = time.monotonic()
        window = [(t, c) for t, c in _spent.get(host, []) if now - t < 60.0]
        _spent[host] = window
        if not window or sum(c for _, c in window) + cost <= COST_PER_MINUTE:
            window.append((now, cost))
            return
        await asyncio.sleep(60.0 - (now - window[0][0]) + 0.05)


async def get(
    client: httpx.AsyncClient, url: str, params: dict, cost: int
) -> httpx.Response:
    """Send a paced GET; *cost* is the number of coordinates in the request."""
    await pace(httpx.URL(url).host, cost)
    resp = await client.get(url, params=params, timeout=30.0)
    resp.raise_for_status()
    return resp


def locations(data) -> list[dict]:
    """Open-Meteo answers one coordinate with an object, several with a list."""
    return data if isinstance(data, list) else [data]


def _hour_key(when: dt.datetime) -> str:
    if when.tzinfo is not None:
        when = when.astimezone(dt.UTC)
    return when.strftime("%Y-%m-%dT%H:00")


class HourlyCache:
    """Hourly forecasts of one endpoint, per coordinate, fetched in batches."""

    def __init__(self, url: str, hourly: str) -> None:
        self.url, self.hourly = url, hourly
        self._data: dict[
            tuple[float, float], tuple[float, dict]
        ] = {}  # coord -> (fetched, location)
        _caches.append(self)

    def _usable(self, key: tuple[float, float], now: float) -> bool:
        """Return whether a forecast past its TTL can stand in for a failed refresh."""
        if key not in self._data:
            return False
        fetched, loc = self._data[key]
        times = loc["hourly"]["time"]
        return (
            now - fetched < STALE_LIMIT_S
            and bool(times)
            and times[-1] >= _hour_key(dt.datetime.now(dt.UTC))
        )

    async def get(
        self, client: httpx.AsyncClient, coords: list[tuple[float, float]]
    ) -> list[dict]:
        """
        Return the raw Open-Meteo location for each coordinate, in order.

        Only coordinates with no forecast, or one older than FORECAST_TTL_S, are
        requested (CHUNK per request).  If that request fails, a forecast less
        than STALE_LIMIT_S old that still covers the current hour is used
        instead: a network blip then costs some freshness, not the check.
        """
        now = time.monotonic()
        keys = [(round(lat, 4), round(lon, 4)) for lat, lon in coords]
        stale = [
            k
            for k in dict.fromkeys(keys)
            if k not in self._data or now - self._data[k][0] > FORECAST_TTL_S
        ]
        for start in range(0, len(stale), CHUNK):
            chunk = stale[start : start + CHUNK]
            params = {
                "latitude": ",".join(str(k[0]) for k in chunk),
                "longitude": ",".join(str(k[1]) for k in chunk),
                "hourly": self.hourly,
                "forecast_days": _FORECAST_DAYS,
                "timezone": "UTC",
            }
            try:
                locs = locations(
                    (await get(client, self.url, params, len(chunk))).json()
                )
                if len(locs) != len(chunk):
                    raise ValueError(
                        f"Open-Meteo returned {len(locs)} locations for {len(chunk)} points"
                    )
            except (httpx.HTTPError, ValueError) as exc:
                if not all(self._usable(k, now) for k in chunk):
                    raise
                log.warning(
                    "Open-Meteo refresh failed (%s); using the forecast fetched earlier.",
                    exc,
                )
                continue
            self._data.update(
                (k, (now, loc)) for k, loc in zip(chunk, locs, strict=False)
            )
        out = [self._data[k][1] for k in keys]
        if (
            len(self._data) > _CACHE_MAX
        ):  # drop the oldest; subscriptions are re-fetched every TTL anyway
            for k in sorted(self._data, key=lambda k: self._data[k][0])[
                : len(self._data) - _CACHE_MAX
            ]:
                del self._data[k]
        return out


def reset() -> None:
    """Forget the limiter's history and every cached forecast (tests)."""
    _spent.clear()
    for cache in _caches:
        cache._data.clear()
