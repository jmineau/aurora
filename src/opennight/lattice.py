"""
The ~25 km lattice of candidate sites, with distances and drive times on it.

Pure: no I/O and no database, so the public pages can use it (``nearby.py``) as
well as the reach alerts (``reach.py``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from opennight import geometry

LATTICE_KM = 25.0  # spacing of candidate sites
# The estimate used to size the grid, and for drive time when there is no road data.
DRIVE_FACTOR = 1.4
SPEED_KMH = 80.0
MAX_DRIVE_MINUTES = (
    240  # largest max_drive_minutes /subscribe accepts (bounds the grid)
)
KM_PER_DEG_LAT = 111.195
_MAX_GRID_LAT = 85.0  # the lattice's longitude step blows up at the poles


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * geometry.R_EARTH_M / 1000.0 * math.asin(min(1.0, math.sqrt(a)))


def drive_minutes(distance_km: float) -> float:
    """Estimated drive time: straight-line distance x detour factor at an average speed."""
    return distance_km * DRIVE_FACTOR / SPEED_KMH * 60.0


def radius_km(max_drive_minutes: float) -> float:
    """Straight-line distance reachable in *max_drive_minutes* (inverse of drive_minutes)."""
    return max_drive_minutes / 60.0 * SPEED_KMH / DRIVE_FACTOR


def compass(bearing_deg: float) -> str:
    """16-point compass name of a bearing."""
    names = (
        "N",
        "NNE",
        "NE",
        "ENE",
        "E",
        "ESE",
        "SE",
        "SSE",
        "S",
        "SSW",
        "SW",
        "WSW",
        "W",
        "WNW",
        "NW",
        "NNW",
    )
    return names[int((bearing_deg % 360.0) / 22.5 + 0.5) % 16]


@dataclass(frozen=True)
class LatticePoint:
    key: str  # "<spacing km>:<row>:<col>" on the global lattice
    lat: float
    lon: float


def lattice_points(
    lat: float, lon: float, radius: float, spacing_km: float
) -> list[LatticePoint]:
    """
    Nodes of the global lattice within *radius* km of (lat, lon).

    Rows are *spacing_km* apart in latitude (row r at r·dlat); within a row the
    columns are spaced dlat / cos(row latitude) in longitude, i.e. about
    *spacing_km* on the ground.  The lattice is anchored at (0, 0), not at the
    home point, so nearby subscriptions get the same nodes.  Not handled: the
    antimeridian and latitudes beyond 85 degrees.
    """
    if radius <= 0 or spacing_km <= 0:
        return []
    dlat = spacing_km / KM_PER_DEG_LAT
    reach_deg = radius / KM_PER_DEG_LAT
    points: list[LatticePoint] = []
    for row in range(
        math.floor((lat - reach_deg) / dlat), math.ceil((lat + reach_deg) / dlat) + 1
    ):
        row_lat = row * dlat
        if abs(row_lat) > _MAX_GRID_LAT:
            continue
        dlon = dlat / math.cos(math.radians(row_lat))
        span = reach_deg / math.cos(math.radians(row_lat))
        for col in range(
            math.floor((lon - span) / dlon), math.ceil((lon + span) / dlon) + 1
        ):
            col_lon = col * dlon
            if haversine_km(lat, lon, row_lat, col_lon) <= radius:
                points.append(
                    LatticePoint(
                        f"{spacing_km:g}:{row}:{col}",
                        round(row_lat, 5),
                        round(col_lon, 5),
                    )
                )
    return points
