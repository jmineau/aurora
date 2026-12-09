"""Recent and predicted planetary Kp, 3-hourly, from NOAA SWPC.

One product carries about a week of observed 3-hour Kp plus NOAA's three-day
forecast, which is what the dashboard's Kp chart shows.  It is display-only: the
score uses the 1-minute estimate in ``kp.py`` and stays a nowcast (see
docs/roadmap.md, "Nowcast, not forecast").

Data source:
  https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json
"""

import datetime as dt
from dataclasses import dataclass

import httpx

_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
_CACHE_TTL_SECONDS = 30 * 60

_cache: tuple[list["KpStep"], dt.datetime] | None = None  # (steps, fetched_at)


@dataclass(frozen=True)
class KpStep:
    time: dt.datetime   # start of the 3-hour interval, UTC
    kp: float
    kind: str           # "observed", "estimated" or "predicted"


def _parse_outlook(data: list) -> list[KpStep]:
    """Parse the product, in either shape SWPC has served it.

    Today each entry is a dict ``{"time_tag", "kp", "observed", "noaa_scale"}``;
    it used to be a list of lists with a header row.  Unreadable rows are skipped.
    """
    steps: list[KpStep] = []
    for entry in data:
        if isinstance(entry, dict):
            tag, kp, kind = entry.get("time_tag"), entry.get("kp"), entry.get("observed")
        elif isinstance(entry, (list, tuple)) and len(entry) >= 3:
            tag, kp, kind = entry[0], entry[1], entry[2]
        else:
            continue
        try:
            when = dt.datetime.fromisoformat(str(tag).replace(" ", "T")).replace(tzinfo=dt.timezone.utc)
            value = float(kp)
        except (TypeError, ValueError):
            continue  # header row, or a gap
        steps.append(KpStep(time=when, kp=value, kind=str(kind or "observed")))
    return sorted(steps, key=lambda s: s.time)


async def fetch_kp_outlook(client: httpx.AsyncClient) -> list[KpStep]:
    """Observed + predicted 3-hourly Kp (cached 30 min)."""
    global _cache
    now = dt.datetime.now(dt.timezone.utc)
    if _cache is not None and (now - _cache[1]).total_seconds() < _CACHE_TTL_SECONDS:
        return _cache[0]
    resp = await client.get(_URL, timeout=20.0)
    resp.raise_for_status()
    steps = _parse_outlook(resp.json())
    _cache = (steps, now)
    return steps
