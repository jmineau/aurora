"""
Recent and predicted planetary Kp, 3-hourly, from NOAA SWPC.

One product carries about a week of observed 3-hour Kp plus NOAA's three-day
forecast, which is what the dashboard's Kp chart shows.  It is display-only: the
score uses the 1-minute estimate in ``kp.py`` and stays a nowcast (see
docs/roadmap.md, "Nowcast, not forecast").

Data source:
  https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json
"""

import datetime as dt
import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
_CACHE_TTL_SECONDS = 30 * 60
# When a refresh fails, keep using a copy up to this old: the forecast is
# 3-hourly and reaches three days ahead.
_STALE_LIMIT_SECONDS = 6 * 3600

_cache: tuple[list["KpStep"], dt.datetime] | None = None  # (steps, fetched_at)


@dataclass(frozen=True)
class KpStep:
    time: dt.datetime  # start of the 3-hour interval, UTC
    kp: float
    kind: str  # "observed", "estimated" or "predicted"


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
    global _cache
    now = dt.datetime.now(dt.UTC)
    if _cache is not None and (now - _cache[1]).total_seconds() < _CACHE_TTL_SECONDS:
        return _cache[0]
    try:
        resp = await client.get(_URL, timeout=20.0)
        resp.raise_for_status()
        steps = _parse_outlook(resp.json())
        if not steps:
            raise ValueError("no Kp value in the SWPC outlook")
    except (httpx.HTTPError, TypeError, ValueError) as exc:
        # TypeError: JSON that is no list, such as null.
        if _cache is None or (now - _cache[1]).total_seconds() > _STALE_LIMIT_SECONDS:
            raise
        log.warning(
            "Kp outlook refresh failed (%r); using the one from %.0f min ago.",
            exc,
            (now - _cache[1]).total_seconds() / 60,
        )
        return _cache[0]
    _cache = (steps, now)
    return steps
