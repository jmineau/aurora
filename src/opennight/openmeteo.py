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
  fetched in one request.  A subscription costs 3 coordinates an hour, 72 a day,
  however often it is checked.

No FastAPI, no database.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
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
# A cache of something slower than cloud passes its own limit.
STALE_LIMIT_S = 6 * 3600
# How long the older forecasts stand in before the next try: every check of a cycle
# asks for its own, and an upstream that hangs would cost each of them a timeout.
RETRY_AFTER_S = 60
_FORECAST_DAYS = 3  # so a cached forecast still covers the whole coming night
_CACHE_MAX = 2000  # coordinates kept per cache (public point checks add to it)

_spent: dict[str, list[tuple[float, int]]] = {}  # host -> [(monotonic time, cost)]
# (monotonic time, cost) of the last 24 hours, all hosts together: the terms do not
# say that each has an allowance of its own.
# shortcut: in memory, so a restart forgets it; keep it in the database if restarts become frequent.
_day: collections.deque[tuple[float, int]] = collections.deque()
_caches: list[HourlyCache] = []


def client() -> httpx.AsyncClient:
    """
    Return an HTTP client that retries failed connects (never a read).

    A connect timeout is common enough on a home connection to cost whole checks.
    """
    return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=2))


async def pace(host: str, cost: int) -> tuple[float, int]:
    """
    Wait until *cost* more calls to *host* fit in the last minute's allowance.

    Returns what it added to the day's count, for ``get`` to take back.
    """
    while True:
        now = time.monotonic()
        window = [(t, c) for t, c in _spent.get(host, []) if now - t < 60.0]
        _spent[host] = window
        if not window or sum(c for _, c in window) + cost <= COST_PER_MINUTE:
            window.append((now, cost))
            _day.append((now, cost))
            return now, cost
        await asyncio.sleep(60.0 - (now - window[0][0]) + 0.05)


def wait_below(limit: int, window_s: float) -> int | None:
    """
    Seconds until the last *window_s* (a day at most) hold fewer than *limit* calls.

    None if that is so now.
    """
    now = time.monotonic()
    while _day and now - _day[0][0] >= 86_400:
        _day.popleft()
    recent = [(t, c) for t, c in _day if now - t < window_s]
    spent = sum(c for _, c in recent)
    if spent < limit:
        return None
    for t, c in recent:
        spent -= c
        if spent < limit:
            return int(window_s - (now - t)) + 1
    return int(window_s)


async def get(
    client: httpx.AsyncClient, url: str, params: dict, cost: int
) -> httpx.Response:
    """Send a paced GET; *cost* is the number of coordinates in the request."""
    counted = await pace(httpx.URL(url).host, cost)
    try:
        resp = await client.get(url, params=params, timeout=30.0)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # Nothing was sent, so Open-Meteo did not count it, and the day's count
        # here gives it back: hours without a connection must not use up the
        # day.  Assumed: whatever was sent may have been counted there (an
        # error answer, an answer that never came), so that stays.  The
        # minute's count keeps it either way, which paces the next tries.
        with contextlib.suppress(ValueError):
            _day.remove(counted)
        raise
    resp.raise_for_status()
    return resp


def locations(data) -> list[dict]:
    """Open-Meteo answers one coordinate with an object, several with a list."""
    return data if isinstance(data, list) else [data]


def _hour_key(when: dt.datetime) -> str:
    if when.tzinfo is not None:
        when = when.astimezone(dt.UTC)
    return when.strftime("%Y-%m-%dT%H:00")


def hour_index(times: list[str], when: dt.datetime) -> int:
    """Index of the hourly UTC step at or just before *when* (naive means UTC)."""
    key = _hour_key(when)
    return max((i for i, t in enumerate(times) if t <= key), default=0)


def _key(coord: tuple[float, float]) -> tuple[float, float]:
    return round(coord[0], 4), round(coord[1], 4)


class HourlyCache:
    """
    Hourly forecasts of one endpoint, per coordinate, fetched in batches.

    An answer missing one of the *hourly* variables is refused rather than kept
    for the whole TTL, unless the variable is in *optional*.  *stale_limit_s* is
    the oldest forecast that stands in for a failed refresh: more than *ttl_s*,
    or none ever does.
    """

    def __init__(
        self,
        url: str,
        hourly: str,
        ttl_s: float = FORECAST_TTL_S,
        optional: tuple[str, ...] = (),
        stale_limit_s: float = STALE_LIMIT_S,
    ) -> None:
        self.url, self.hourly, self.ttl_s = url, hourly, ttl_s
        self.stale_limit_s = stale_limit_s
        self._required = [v for v in hourly.split(",") if v not in optional]
        self._data: dict[
            tuple[float, float], tuple[float, dict]
        ] = {}  # coord -> (fetched, location)
        self._retry_at = 0.0  # monotonic
        _caches.append(self)

    def _complete(self, loc: dict) -> bool:
        """Return whether *loc* has hours, and a value slot for each in every variable."""
        hourly = loc.get("hourly") or {}
        n = len(hourly.get("time") or ())
        return n > 0 and all(len(hourly.get(v) or ()) == n for v in self._required)

    def _usable(self, key: tuple[float, float], now: float) -> bool:
        """Return whether a forecast past its TTL can stand in for a failed refresh."""
        if key not in self._data:
            return False
        fetched, loc = self._data[key]
        covers_now = loc["hourly"]["time"][-1] >= _hour_key(dt.datetime.now(dt.UTC))
        return now - fetched < self.stale_limit_s and covers_now

    def cached(self, coord: tuple[float, float]) -> dict | None:
        """Return the location already held for *coord*, if still usable.  No request."""
        key = _key(coord)
        return self._data[key][1] if self._usable(key, time.monotonic()) else None

    async def get(
        self, client: httpx.AsyncClient, coords: list[tuple[float, float]]
    ) -> list[dict]:
        """
        Return the raw Open-Meteo location for each coordinate, in order.

        Only coordinates with no forecast, or one older than the cache's TTL, are
        requested (CHUNK per request).  If that request fails, a forecast less
        than the cache's stale limit old that still covers the current hour is used
        instead: a network blip then costs some freshness, not the check.  For
        the next RETRY_AFTER_S such forecasts are used without a new request.
        """
        now = time.monotonic()
        keys = [_key(c) for c in coords]
        stale = [
            k
            for k in dict.fromkeys(keys)
            if k not in self._data
            or (
                now - self._data[k][0] > self.ttl_s
                and not (now < self._retry_at and self._usable(k, now))
            )
        ]
        failed = False
        for start in range(0, len(stale), CHUNK):
            chunk = stale[start : start + CHUNK]
            # One failure is enough for this call: the rest of what an older
            # forecast covers is not asked for (a timeout each, when it hangs).
            if failed and all(self._usable(k, now) for k in chunk):
                continue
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
                if not all(map(self._complete, locs)):
                    raise ValueError("Open-Meteo returned an incomplete forecast")
            except (httpx.HTTPError, ValueError) as exc:
                if not all(self._usable(k, now) for k in chunk):
                    raise
                failed = True
                # Counted from the failure, which may have taken a long timeout.
                self._retry_at = time.monotonic() + RETRY_AFTER_S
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
    _day.clear()
    for cache in _caches:
        cache._data.clear()
        cache._retry_at = 0.0
