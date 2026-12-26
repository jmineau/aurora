"""
Roads for reach sites: where the nearest drivable point is, and the drive from home.

Both come from the ``table`` service of an OSRM server (``OSRM_URL``; the
default is the project's public demo server, which asks for at most one request
a second and promises no uptime).  One request answers for
``SITES_PER_REQUEST`` sites.  Roads don't move between check cycles, so the
answers are kept for the life of the process, per home point.

A failed lookup is retried after an hour.  Until then, and with ``OSRM_URL``
blank, the caller gets no road data for those sites and falls back to its
straight-line estimate.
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

_known: dict[tuple[float, float], dict[str, "Road"]] = {}  # home -> site key -> Road
_retry_at = 0.0  # time.monotonic() before which a failed lookup is not repeated


@dataclass(frozen=True)
class Road:
    lat: float  # the nearest drivable point to the site
    lon: float
    off_road_km: float  # from the site to that point
    drive_minutes: float | None  # from home; None when no route exists


def reset() -> None:
    """Forget every answer and the retry time (tests)."""
    global _retry_at
    _known.clear()
    _retry_at = 0.0


async def fetch_roads(
    client: httpx.AsyncClient,
    home: tuple[float, float],
    points: list[tuple[float, float]],
) -> list[Road]:
    """Return the road data of each (lat, lon) in *points*, driving from *home*."""
    found: list[Road] = []
    for i in range(0, len(points), SITES_PER_REQUEST):
        if i:
            await asyncio.sleep(_PAUSE_S)
        chunk = points[i : i + SITES_PER_REQUEST]
        coords = ";".join(f"{lon:.5f},{lat:.5f}" for lat, lon in [home, *chunk])
        resp = await client.get(
            f"{settings.osrm_url.rstrip('/')}/table/v1/driving/{coords}",
            params={"sources": "0", "annotations": "duration"},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        # Entry 0 of each list is home itself.
        for waypoint, seconds in zip(
            data["destinations"][1:], data["durations"][0][1:], strict=True
        ):
            lon, lat = waypoint["location"]
            found.append(
                Road(
                    lat=lat,
                    lon=lon,
                    off_road_km=waypoint["distance"] / 1000.0,
                    drive_minutes=None if seconds is None else seconds / 60.0,
                )
            )
    if len(found) != len(points):
        raise ValueError(f"{len(found)} answers for {len(points)} sites")
    return found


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
    global _retry_at
    if not settings.osrm_url:
        return {}
    known = _known.setdefault(home, {})
    todo = [key for key in sites if key not in known]
    if todo and time.monotonic() >= _retry_at:
        try:
            found = await fetch_roads(client, home, [sites[key] for key in todo])
        except (httpx.HTTPError, LookupError, ValueError, TypeError) as exc:
            _retry_at = time.monotonic() + _RETRY_S
            log.warning(
                "Road lookup failed for %d site(s) (%s); drive times are "
                "straight-line estimates until it is tried again in an hour.",
                len(todo),
                exc,
            )
        else:
            known.update(zip(todo, found, strict=True))
            log.info("Road data fetched for %d site(s).", len(todo))
    return {key: known[key] for key in sites if key in known}
