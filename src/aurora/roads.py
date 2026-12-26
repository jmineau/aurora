"""
Roads for reach sites: where the nearest drivable point is, and the drive from home.

Both come from the ``table`` service of an OSRM server (``OSRM_URL``; the
default is the project's public demo server, which asks for at most one request
a second and promises no uptime).  One request answers for
``SITES_PER_REQUEST`` sites.  Roads don't move between check cycles, so the
answers are kept for the life of the process, per home point.

A failed request stops the lookup, which is tried again after an hour.  Until
then, and with ``OSRM_URL`` blank, the caller gets no road data for the sites
not yet answered and falls back to its straight-line estimate.
"""

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx

from aurora.config import settings

log = logging.getLogger(__name__)

SITES_PER_REQUEST = 75  # the demo server's limit is not documented; 75 works
_PAUSE_S = 1.1  # between requests: the demo server's limit is one a second
_RETRY_S = 3600.0
_USER_AGENT = "aurora-alert-server/1.0"

_known: dict[tuple[float, float], dict[str, "Road"]] = {}  # home -> site key -> Road
# time.monotonic() before which no request is sent (pacing), and before which a
# failed lookup is not repeated.
_next_at = 0.0
_retry_at = 0.0


@dataclass(frozen=True)
class Road:
    lat: float  # the nearest drivable point to the site
    lon: float
    off_road_km: float  # from the site to that point
    drive_minutes: float | None  # from home; None when no route exists


def reset() -> None:
    """Forget every answer, the pacing and the retry time (tests)."""
    global _next_at, _retry_at
    _known.clear()
    _next_at = _retry_at = 0.0


async def fetch_roads(
    client: httpx.AsyncClient,
    home: tuple[float, float],
    points: list[tuple[float, float]],
) -> list[Road]:
    """
    Return the road data of each (lat, lon) in *points*, driving from *home*.

    One request: at most ``SITES_PER_REQUEST`` points.
    """
    coords = ";".join(f"{lon:.5f},{lat:.5f}" for lat, lon in [home, *points])
    resp = await client.get(
        f"{settings.osrm_url.rstrip('/')}/table/v1/driving/{coords}",
        params={"sources": "0", "annotations": "duration"},
        headers={"User-Agent": _USER_AGENT},
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()
    # Entry 0 of each list is home itself.  strict: an answer for every point.
    return [
        Road(
            lat=waypoint["location"][1],
            lon=waypoint["location"][0],
            off_road_km=waypoint["distance"] / 1000.0,
            drive_minutes=None if seconds is None else seconds / 60.0,
        )
        for _, waypoint, seconds in zip(
            points, data["destinations"][1:], data["durations"][0][1:], strict=True
        )
    ]


async def lookup(
    client: httpx.AsyncClient,
    home: tuple[float, float],
    sites: dict[str, tuple[float, float]],
) -> dict[str, Road]:
    """
    Return the road data known for *sites* (key -> (lat, lon)), driving from *home*.

    Sites not asked about before are looked up now.  A site is missing from the
    answer when the lookup is off or has failed.
    """
    global _next_at, _retry_at
    if not settings.osrm_url:
        return {}
    known = _known.setdefault(home, {})
    todo = [key for key in sites if key not in known]
    for i in range(0, len(todo), SITES_PER_REQUEST):
        if time.monotonic() < _retry_at:
            break
        chunk = todo[i : i + SITES_PER_REQUEST]
        await asyncio.sleep(max(0.0, _next_at - time.monotonic()))
        _next_at = time.monotonic() + _PAUSE_S
        try:
            found = await fetch_roads(client, home, [sites[key] for key in chunk])
        except (httpx.HTTPError, LookupError, ValueError, TypeError) as exc:
            _retry_at = time.monotonic() + _RETRY_S
            # Not the exception's own text: it carries the URL, every coordinate.
            why = (
                f"HTTP {exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError)
                else type(exc).__name__
            )
            log.warning(
                "Road lookup failed (%s); %d site(s) keep straight-line drive "
                "estimates until it is tried again in an hour.",
                why,
                len(todo) - i,
            )
            break
        known.update(zip(chunk, found, strict=True))
        log.info("Road data fetched for %d site(s).", len(chunk))
    return {key: known[key] for key in sites if key in known}
