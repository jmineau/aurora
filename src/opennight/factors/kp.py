"""
Planetary Kp geomagnetic index from NOAA SWPC.

Kp is a global index (0–9) of geomagnetic disturbance driven by solar wind.
High Kp extends the auroral oval equatorward and increases aurora brightness.
OVATION already incorporates geomagnetic conditions but Kp provides an
independent, real-time sanity check: if Kp is very low (< 1) the aurora
may be confined to polar latitudes regardless of the OVATION forecast.

Kp belongs to a 3-hour block of UTC (00-03, 03-06, ...): it measures the
largest disturbance within the block.  The feed's 1-minute value is the
estimate for the block under way, so it starts near zero at every block change
and mostly rises until the next.  Early in a block it is a lower bound, not a
calm sky.  The value used is therefore the higher of the last finished block's
final estimate and the current block's (the mean of its last ``_WINDOW_MIN``
values, which smooths the feed's jumps without hiding the onset of a storm for
long).  The cost: a block's Kp is kept for three hours after the block, so a
disturbance early in one counts for nearly six hours, while OVATION, which has
no such blocks, still follows the aurora.

Data source:
  https://services.swpc.noaa.gov/json/planetary_k_index_1m.json
"""

import asyncio
import datetime as dt
import logging
import statistics
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

_URL = "https://services.swpc.noaa.gov/json/planetary_k_index_1m.json"
_CACHE_TTL_SECONDS = 5 * 60  # re-fetch at most every 5 minutes
_WINDOW_MIN = 15  # estimates averaged (one a minute)
_BLOCK = dt.timedelta(hours=3)  # what one Kp value covers
# When a refresh fails (on 2026-12-18 the feed came back as truncated JSON), keep
# using a value up to this old instead of failing every check in the cycle.  The age
# is that of the newest estimate in it, so a feed that stops updating ends too: in
# a healthy one that is a few minutes (4 on 2026-12-28).
_STALE_LIMIT_SECONDS = 30 * 60
_RETRY_AFTER_SECONDS = 60  # after a failed refresh: every check of a cycle asks
# With no value to fall back on the wait is short: every caller fails meanwhile.
_RETRY_FIRST_SECONDS = 5
# For the whole download: httpx's own limit is per read, and the lock is held.
_DOWNLOAD_SECONDS = 30
_retry_at: dt.datetime | None = None
# One download for all who find the value expired together; the rest wait for it.
_lock = asyncio.Lock()

# (kp_value, time of its newest estimate, fetched_at)
_cache: tuple[float, dt.datetime, dt.datetime] | None = None


@dataclass
class KpResult:
    kp_index: float  # current planetary Kp, 0–9


def _parse_latest_kp(data: list[dict]) -> tuple[float, dt.datetime]:
    """
    Kp now, and the time of the newest estimate.

    Kp now is the higher of the last finished 3-hour block's final estimate and
    the mean of the newest ``_WINDOW_MIN`` estimates of the block under way.

    Each entry is a dict: {"time_tag", "kp_index", "estimated_kp", "kp"}.  Prefer
    the real-time estimated Kp; fall back to the integer kp_index; skip entries
    with neither.  No value at all is a ValueError: it does not mean a quiet sky.
    """
    values: list[tuple[dt.datetime, float]] = []
    for entry in data:
        kp = entry.get("estimated_kp")
        if kp is None:
            kp = entry.get("kp_index")
        if kp is not None:
            # The feed's times are UTC without saying so.
            time = dt.datetime.fromisoformat(entry["time_tag"]).replace(tzinfo=dt.UTC)
            values.append((time, float(kp)))
    if not values:
        raise ValueError("no Kp value in the SWPC feed")
    newest = values[-1][0]
    start = newest.replace(
        hour=newest.hour - newest.hour % 3, minute=0, second=0, microsecond=0
    )
    current = [kp for time, kp in values if time >= start]
    before = [kp for time, kp in values if start - _BLOCK <= time < start]
    kp = statistics.fmean(current[-_WINDOW_MIN:])
    return max(kp, before[-1]) if before else kp, newest


async def fetch_kp(client: httpx.AsyncClient) -> KpResult:
    """Return the current planetary Kp index."""
    global _cache, _retry_at

    async with _lock:
        now = dt.datetime.now(dt.UTC)
        expired = (
            _cache is None or (now - _cache[2]).total_seconds() >= _CACHE_TTL_SECONDS
        )
        if expired and (_retry_at is None or now >= _retry_at):
            try:
                async with asyncio.timeout(_DOWNLOAD_SECONDS):
                    resp = await client.get(_URL, timeout=20.0)
                resp.raise_for_status()
                kp, newest = _parse_latest_kp(resp.json())
                if (now - newest).total_seconds() > _STALE_LIMIT_SECONDS:
                    raise ValueError(
                        f"the Kp feed stopped: its newest value is from {newest:%Y-%m-%d %H:%M} UTC"
                    )
                _cache, _retry_at = (kp, newest, now), None
            except (
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                LookupError,
                TypeError,
                AttributeError,
            ) as exc:
                # TypeError, AttributeError: JSON that is no list of entries.
                # Counted from the failure, which may have taken a long timeout.
                _retry_at = dt.datetime.now(dt.UTC) + dt.timedelta(
                    seconds=_RETRY_AFTER_SECONDS if _cache else _RETRY_FIRST_SECONDS
                )
                if _cache is None:
                    raise
                log.warning(
                    "Kp refresh failed (%r); the last one is Kp %.2f from %.0f min ago.",
                    exc,
                    _cache[0],
                    (now - _cache[1]).total_seconds() / 60,
                )
    if _cache is None or (now - _cache[1]).total_seconds() > _STALE_LIMIT_SECONDS:
        raise RuntimeError(
            f"No Kp younger than {_STALE_LIMIT_SECONDS // 60} min: "
            "NOAA refreshes keep failing."
        )
    return KpResult(kp_index=_cache[0])


# The definitive 3-hourly Kp of past days, from GFZ Potsdam: what the backfill uses.
_ARCHIVE_URL = "https://kp.gfz-potsdam.de/app/json/"


def _select_kp(payload: dict, when: dt.datetime) -> float | None:
    """
    Return the Kp of the 3-hour block of UTC that contains *when* in a GFZ answer.

    None when the answer has no such block.  Kp is an index of one block: in a
    storm it moves by several units from one to the next, so the value of
    another block says nothing about this one, and the caller waits for the
    archive instead (``backfill.link_pending``).
    """
    for t, v in zip(payload.get("datetime", []), payload.get("Kp", []), strict=False):
        start = dt.datetime.fromisoformat(t).replace(tzinfo=None)
        if start <= when < start + dt.timedelta(hours=3):
            return float(v) if v is not None else None
    return None


async def fetch_kp_archive(
    client: httpx.AsyncClient, when: dt.datetime
) -> float | None:
    """
    Definitive Kp for the 3-hour window containing *when* (UTC), from GFZ.

    Returns None if the archive is unreachable, has no data for the date, or
    its answer lacks that window or cannot be read.
    What a live check would have logged also looks at the window before
    (``backfill.reconstruct_factors``).
    """
    when = when if when.tzinfo is None else when.astimezone(dt.UTC).replace(tzinfo=None)
    day = when.date()
    params = {
        "start": f"{day}T00:00:00Z",
        "end": f"{day}T23:59:59Z",
        "index": "Kp",
    }
    try:
        resp = await client.get(
            _ARCHIVE_URL, params=params, timeout=25.0, follow_redirects=True
        )
        resp.raise_for_status()
        return _select_kp(resp.json(), when)
    except (httpx.HTTPError, ValueError, KeyError):
        return None
