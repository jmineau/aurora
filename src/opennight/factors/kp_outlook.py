"""
Recent and predicted planetary Kp, 3-hourly, from NOAA SWPC.

One product carries about a week of observed 3-hour Kp plus NOAA's three-day
forecast, which is what the dashboard's Kp chart shows.  It is display-only: the
score uses the 1-minute estimate in ``kp.py`` and stays a nowcast (see
docs/roadmap.md, "Nowcast, not forecast").

NOAA's 27-day outlook (``fetch_kp_days``) gives one Kp a day, once a week.  It
rests on the sun's 27-day rotation, so it knows nothing of eruptions: for trip
dates only.

Data sources:
  https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json
  https://services.swpc.noaa.gov/text/27-day-outlook.txt
"""

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
_CACHE_TTL_SECONDS = 30 * 60
# When a refresh fails, keep using a copy up to this old: the forecast is
# 3-hourly and reaches three days ahead.  Wait this long before asking NOAA
# again, or every visitor of the dashboard would wait for its timeout.
_STALE_LIMIT_SECONDS = 6 * 3600
_RETRY_AFTER_SECONDS = 60
# With no copy to fall back on the wait is short: every caller fails meanwhile.
_RETRY_FIRST_SECONDS = 5
# For the whole download: httpx's own limit is per read, and the lock is held.
_DOWNLOAD_SECONDS = 30
_retry_at: dt.datetime | None = None
# One download for all who find a copy expired together; the rest wait for it.
_lock = asyncio.Lock()
_days_lock = asyncio.Lock()

_cache: tuple[list["KpStep"], dt.datetime] | None = None  # (steps, fetched_at)


@dataclass(frozen=True)
class KpStep:
    time: dt.datetime  # start of the 3-hour interval, UTC
    kp: float
    # "observed", "estimated" (all of the current UTC day, its hours to come too) or "predicted"
    kind: str


def _parse_outlook(data: list) -> list[KpStep]:
    """Entries are ``{"time_tag", "kp", "observed", "noaa_scale"}``; gaps are skipped."""
    steps: list[KpStep] = []
    for entry in data:
        try:
            when = dt.datetime.fromisoformat(entry["time_tag"]).replace(tzinfo=dt.UTC)
            steps.append(
                KpStep(time=when, kp=float(entry["kp"]), kind=entry["observed"])
            )
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(steps, key=lambda s: s.time)


async def fetch_kp_outlook(client: httpx.AsyncClient) -> list[KpStep]:
    """Observed + predicted 3-hourly Kp (cached 30 min; an older copy if NOAA fails)."""
    global _cache, _retry_at
    async with _lock:
        now = dt.datetime.now(dt.UTC)
        expired = (
            _cache is None or (now - _cache[1]).total_seconds() >= _CACHE_TTL_SECONDS
        )
        if expired and (_retry_at is None or now >= _retry_at):
            try:
                async with asyncio.timeout(_DOWNLOAD_SECONDS):
                    resp = await client.get(_URL, timeout=20.0)
                resp.raise_for_status()
                steps = _parse_outlook(resp.json())
                if not steps:
                    raise ValueError("no Kp value in the SWPC outlook")
                _cache, _retry_at = (steps, now), None
            except (httpx.HTTPError, TimeoutError, TypeError, ValueError) as exc:
                # TypeError: JSON that is no list, such as null.
                _retry_at = dt.datetime.now(dt.UTC) + dt.timedelta(
                    seconds=_RETRY_AFTER_SECONDS if _cache else _RETRY_FIRST_SECONDS
                )
                if _cache is None:
                    raise
                log.warning(
                    "Kp outlook refresh failed (%r); the last one is from %.0f min ago.",
                    exc,
                    (now - _cache[1]).total_seconds() / 60,
                )
    if _cache is None or (now - _cache[1]).total_seconds() > _STALE_LIMIT_SECONDS:
        raise RuntimeError(
            "No Kp outlook younger than "
            f"{_STALE_LIMIT_SECONDS // 3600} h: NOAA refreshes keep failing."
        )
    return _cache[0]


# ── The 27-day outlook ────────────────────────────────────────────────────────

_DAYS_URL = "https://services.swpc.noaa.gov/text/27-day-outlook.txt"
_DAYS_TTL_SECONDS = 6 * 3600  # a new one comes once a week


@dataclass(frozen=True)
class KpDays:
    issued: dt.datetime
    days: list[tuple[dt.date, int]]  # UTC date, the largest Kp expected that day


_days_cache: tuple[KpDays, dt.datetime] | None = None  # (outlook, ask again at)
_days_retry_at: dt.datetime | None = None  # after a failure with no copy to keep


def _parse_days(text: str) -> KpDays:
    """Rows are ``2026 Dec 28     105           5          2``: flux, A index, Kp."""
    issued = None
    days = []
    for line in text.splitlines():
        if line.startswith(":Issued:"):
            stamp = " ".join(line.split()[1:5])
            issued = dt.datetime.strptime(stamp, "%Y %b %d %H%M").replace(tzinfo=dt.UTC)
        elif line[:1].isdigit():
            year, month, day, _, _, kp = line.split()
            date = dt.datetime.strptime(f"{year} {month} {day}", "%Y %b %d").date()
            days.append((date, int(kp)))
    if issued is None or not days:
        raise ValueError("no Kp value in the SWPC 27-day outlook")
    return KpDays(issued, days)


async def fetch_kp_days(client: httpx.AsyncClient) -> KpDays:
    """NOAA's 27-day outlook (cached 6 h; the last copy if NOAA fails)."""
    global _days_cache, _days_retry_at
    async with _days_lock:
        now = dt.datetime.now(dt.UTC)
        if _days_cache is None and _days_retry_at is not None and now < _days_retry_at:
            raise RuntimeError("No 27-day Kp outlook yet: NOAA did not answer.")
        if _days_cache is None or now >= _days_cache[1]:
            try:
                async with asyncio.timeout(_DOWNLOAD_SECONDS):
                    resp = await client.get(_DAYS_URL, timeout=20.0)
                resp.raise_for_status()
                _days_cache = (
                    _parse_days(resp.text),
                    now + dt.timedelta(seconds=_DAYS_TTL_SECONDS),
                )
            except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                after = dt.datetime.now(dt.UTC)
                if _days_cache is None:
                    _days_retry_at = after + dt.timedelta(seconds=_RETRY_FIRST_SECONDS)
                    raise
                _days_cache = (
                    _days_cache[0],
                    after + dt.timedelta(seconds=_RETRY_AFTER_SECONDS),
                )
                log.warning("27-day Kp outlook refresh failed: %r", exc)
        return _days_cache[0]
