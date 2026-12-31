"""
Live sky cameras near a place, to see whether the aurora is out right now.

Links only: the cameras belong to others, and none of them states terms for showing
its picture elsewhere.  The list is short on purpose.  Each camera is meant for
the aurora and was opened by hand on 2026-12-31; look again when one goes away.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from opennight.lattice import haversine_km
from opennight.score import _darkness

_NEAREST = 3
# Farther than this a camera says little about the sky someone could see.
_MAX_KM = 3000.0
_NIGHT = 12 / 18  # _darkness with the sun 12° down


@dataclass(frozen=True)
class Camera:
    name: str
    lat: float
    lon: float
    url: str


CAMERAS = (
    # AuroraMAX: University of Calgary and the Canadian Space Agency.
    Camera("Yellowknife, Canada", 62.45, -114.37, "https://auroramax.com/"),
    # explore.org, at the Churchill Northern Studies Centre.
    Camera(
        "Churchill, Canada",
        58.74,
        -93.82,
        "https://www.youtube.com/watch?v=a0i1Kg6fROg",
    ),
    # University of Alaska, Poker Flat.
    Camera("Fairbanks, Alaska", 65.12, -147.43, "https://allsky.gi.alaska.edu/"),
    # New England Outdoor Center.
    Camera("Millinocket, Maine", 45.72, -68.82, "https://www.neoc.com/webcam3/"),
)


def dark_cameras(lat: float, lon: float, now: dt.datetime) -> list[tuple[Camera, int]]:
    """Return the nearest cameras where it is night, each with its distance in km."""
    near = [(haversine_km(lat, lon, c.lat, c.lon), c) for c in CAMERAS]
    near = [(km, c) for km, c in near if km <= _MAX_KM]
    near.sort(key=lambda pair: pair[0])
    return [(c, round(km)) for km, c in near if _darkness(c.lat, c.lon, now) >= _NIGHT][
        :_NEAREST
    ]
