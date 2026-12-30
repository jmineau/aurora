"""
Viewing geometry for the aurora — where it actually appears in your sky.

Existing aurora tools sample the OVATION aurora probability *directly overhead*
the observer.  That badly under-predicts what
mid-latitude viewers see, because the aurora emits at ~100–400 km altitude and is
therefore visible from hundreds of km away, low on the *poleward* horizon.  A
viewer in Washington State during a storm sees an oval that is physically over
northern BC, not over their head.

This module supplies the pure geometry to do it right:

1. Walk *poleward* and *equatorward* (180° opposite) from the observer in steps
   (`destination_point`), so an observer poleward of the oval still sees it on
   the equatorward horizon.
2. At each step, the aurora emitting at height ``h`` over that ground point appears
   at some elevation angle above the observer's horizon (`elevation_angle`).
3. The aurora the observer can actually see is the best OVATION probability above
   the horizon after atmospheric extinction on a very low sight line
   (`visible_aurora`, `best_visible_aurora`, `low_elevation_attenuation`).  The
   poleward terrain horizon acts *only* here, as a gate on the poleward profile;
   the separate `f_horiz` score factor has weight 0 by default so the same ridge
   is not charged twice.

Everything here is pure math (no I/O, no numpy) so it is fully unit-tested.  The
OVATION sampler and the scorer consume it.

Approximations (documented so they can be improved — see docs/roadmap.md):
* "Poleward" is the bearing to the centred-dipole geomagnetic pole, not AACGM.
* Low-elevation loss is clear-air (Rayleigh + ozone) extinction only, relative to
  a 10° sight line; aerosol is left to `f_aod`, and van Rhijn limb brightening
  of a thin layer (which partly offsets extinction) is ignored.
* Observer is treated as at sea level; the emission height dominates the geometry.
* Spherical Earth.
"""

from __future__ import annotations

import functools
import math

import numpy as np

R_EARTH_M = 6_371_000.0
# Green-line (557.7 nm) emission peaks near 110 km and dominates visual aurora.
# Red (630 nm) reaches 200–400 km and is visible farther, but is fainter to the eye.
DEFAULT_EMISSION_M = 110_000.0

# Centred-dipole geomagnetic poles (IGRF, ~2020 epoch). The auroral oval is
# organised around these, not the geographic poles — which is why western-US
# longitudes see aurora at lower *geographic* latitudes than Europe. A centred
# dipole is an approximation; corrected geomagnetic (AACGM) would be more exact.
NORTH_GEOMAGNETIC_POLE = (80.65, -72.68)  # lat, lon
SOUTH_GEOMAGNETIC_POLE = (-80.65, 107.32)


def scalar(value):
    """
    Return a float for one number, and an array as it is.

    The map scores its cells as arrays, through the functions that score one place.
    """
    return float(value) if np.ndim(value) == 0 else value


def elevation_angle(
    ground_distance_m: float,
    height_m: float = DEFAULT_EMISSION_M,
    radius_m: float = R_EARTH_M,
) -> float:
    """
    Elevation angle (degrees) of an emission layer above the observer's horizon.

    *ground_distance_m* is the great-circle surface distance from the observer to
    the point beneath the emission; *height_m* is the emission altitude.  Returns
    90° directly overhead (distance 0), decreasing to 0° at the geometric horizon
    and negative beyond it (below the horizon — not visible).
    """
    gamma = ground_distance_m / radius_m  # earth-centre angle, radians
    r = radius_m + height_m
    # Observer at (radius, 0); emission point at (r cos gamma, r sin gamma).
    up = r * math.cos(gamma) - radius_m  # component along local vertical
    along = r * math.sin(gamma)  # component along local horizontal
    return math.degrees(math.atan2(up, along))


def max_visible_distance(
    height_m: float = DEFAULT_EMISSION_M, radius_m: float = R_EARTH_M
) -> float:
    """
    Ground distance at which the emission layer sits exactly on the horizon.

    Beyond this the aurora is geometrically below the horizon.  ~1180 km for a
    110 km emission height.
    """
    gamma = math.acos(radius_m / (radius_m + height_m))
    return radius_m * gamma


def sample_distances(
    height_m: float,
    step_m: float = 100_000.0,
    radius_m: float = R_EARTH_M,
) -> list[float]:
    """Sight-line sampling distances from 0 out to the geometric horizon."""
    d_max = max_visible_distance(height_m, radius_m)
    n = int(d_max // step_m)
    return [step_m * i for i in range(n + 1)] + [d_max]


def initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle initial bearing (degrees, 0–360) from point 1 to point 2."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    y = math.sin(dlam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(
        dlam
    )
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def geomagnetic_latitude(lat: float, lon: float) -> float:
    """
    Centred-dipole geomagnetic latitude (degrees) of a geographic point.

    The auroral oval is organised in this coordinate, so it is what the oval model
    keys on.  Positive north.  Same centred-dipole approximation as the bearing.
    """
    pole = NORTH_GEOMAGNETIC_POLE
    phi, phi_p = math.radians(lat), math.radians(pole[0])
    dlam = math.radians(lon - pole[1])
    sin_mlat = math.sin(phi) * math.sin(phi_p) + math.cos(phi) * math.cos(
        phi_p
    ) * math.cos(dlam)
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_mlat))))


def geomagnetic_pole_bearing(lat: float, lon: float) -> float:
    """
    Bearing toward the nearer geomagnetic pole — the direction the oval lies in.

    The auroral oval is centred on the geomagnetic pole, so this (not geographic
    north) is the direction to walk when sampling OVATION poleward.  At western-US
    longitudes it points markedly east of true north.
    """
    pole = NORTH_GEOMAGNETIC_POLE if lat >= 0.0 else SOUTH_GEOMAGNETIC_POLE
    return initial_bearing(lat, lon, pole[0], pole[1])


def destination_point(
    lat: float,
    lon: float,
    bearing_deg: float,
    distance_m: float,
    radius_m: float = R_EARTH_M,
) -> tuple[float, float]:
    """
    Great-circle destination from (lat, lon) travelling *distance_m* on *bearing*.

    Spherical model — valid over the ~1000 km poleward reach where a flat-Earth
    offset would drift badly.  Returns (lat, lon) in degrees, lon in [-180, 180].
    """
    delta = distance_m / radius_m
    brg = math.radians(bearing_deg)
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)

    sin_phi2 = math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(
        delta
    ) * math.cos(brg)
    sin_phi2 = max(-1.0, min(1.0, sin_phi2))
    phi2 = math.asin(sin_phi2)
    lam2 = lam1 + math.atan2(
        math.sin(brg) * math.sin(delta) * math.cos(phi1),
        math.cos(delta) - math.sin(phi1) * sin_phi2,
    )
    lon2 = (math.degrees(lam2) + 540.0) % 360.0 - 180.0  # normalise to [-180, 180]
    return math.degrees(phi2), lon2


# Assumed aurora elevation when the true value is unknown (e.g. backfill has no
# OVATION geometry). Mid-latitude aurora sits low on the horizon, so lean poleward.
DEFAULT_AURORA_ELEVATION_DEG = 8.0


def line_of_sight_cloud(
    overhead_cover: float, poleward_cover: float, elevation_deg: float | None = None
) -> float:
    """
    Blend overhead and poleward cloud cover by where the aurora appears.

    Aurora high in the sky is seen through the overhead cloud; aurora low on the
    poleward horizon is seen through the cloud in *that* direction.  Weighting the
    two by ``sin(elevation)`` transitions smoothly between them (overhead at the
    zenith, fully poleward at the horizon).  Uses a low default elevation when the
    aurora's elevation is unknown.
    """
    theta = DEFAULT_AURORA_ELEVATION_DEG if elevation_deg is None else elevation_deg
    w_overhead = np.clip(np.sin(np.radians(theta)), 0.0, 1.0)
    return scalar(w_overhead * overhead_cover + (1.0 - w_overhead) * poleward_cover)


# ── Losses on a low sight line ────────────────────────────────────────────────
# Clear-air vertical optical depth at the green line (557.7 nm): Rayleigh ~0.095
# plus ozone Chappuis ~0.03.  Aerosol is deliberately excluded (f_aod has it).
CLEAR_AIR_TAU = 0.12
# Sight-line elevation at or above which no low-elevation loss is applied.  The
# hand weights were tuned on mid-latitude displays seen ~10° up, so extinction is
# counted relative to that, not relative to the zenith.
ATTENUATION_REFERENCE_DEG = 10.0


def airmass(elevation_deg: float) -> float:
    """
    Relative optical airmass at *elevation_deg* (Kasten & Young 1989).

    1.0 at the zenith, ~5.6 at 10°, ~10.3 at 5°, ~38 on the horizon.
    """
    h = np.clip(elevation_deg, 0.0, 90.0)
    return scalar(1.0 / (np.sin(np.radians(h)) + 0.50572 * (h + 6.07995) ** -1.6364))


# Every point asks for the same few elevations, one per sampling distance.
@functools.lru_cache(maxsize=256)
def low_elevation_attenuation(elevation_deg: float) -> float:
    """
    Fraction of auroral light left after clear-air extinction on a low sight line.

    Beer-Lambert through the extra airmass below the reference elevation:
    ``exp(-CLEAR_AIR_TAU * (X(elev) - X(10°)))``, capped at 1.  So 1.0 at ≥10°,
    ~0.57 at 5°, ~0.31 at 3°, ~0.09 at 1°: an arc on the very horizon is there
    but too dim to count for much.
    """
    extra = airmass(elevation_deg) - airmass(ATTENUATION_REFERENCE_DEG)
    return min(1.0, math.exp(-CLEAR_AIR_TAU * extra))


def visible_aurora(
    profile: list[tuple[float, float]],
    horizon_deg: float = 0.0,
    height_m: float = DEFAULT_EMISSION_M,
    radius_m: float = R_EARTH_M,
) -> tuple[float, float | None]:
    """
    Reduce an OVATION profile along one bearing to what the observer can see.

    *profile* is a list of ``(ground_distance_m, ovation_probability)`` sampled
    away from the observer.  *horizon_deg* is the local obstruction in that
    direction.  Points at or below the horizon are skipped; the rest are scaled
    by ``low_elevation_attenuation`` and the best one wins.  Returns ``(visible_probability, elevation_deg)``: that scaled
    probability and the elevation angle at which the aurora appears.
    ``(0.0, None)`` if nothing clears the horizon.
    """
    gate = max(horizon_deg, 0.0)
    best_prob = 0.0
    best_elev: float | None = None
    for distance_m, prob in profile:
        elev = elevation_angle(distance_m, height_m, radius_m)
        if elev <= 0.0 or elev < gate:
            continue
        seen = prob * low_elevation_attenuation(elev)
        if seen > best_prob:
            best_prob = seen
            best_elev = elev
    return best_prob, best_elev


def best_visible_aurora(
    poleward: list[tuple[float, float]],
    equatorward: list[tuple[float, float]],
    horizon_deg: float = 0.0,
    height_m: float = DEFAULT_EMISSION_M,
    radius_m: float = R_EARTH_M,
) -> tuple[float, float | None, bool]:
    """
    Pick the better visible aurora from a poleward and an equatorward profile.

    *horizon_deg* gates *poleward* only (terrain is measured toward the pole;
    the equatorward sight line takes a flat 0° horizon).  Ties go to *poleward*.
    Return ``(visible_probability, elevation_deg, equatorward_won)``.
    """
    prob, elev = visible_aurora(poleward, horizon_deg, height_m, radius_m)
    if equatorward:
        eq_prob, eq_elev = visible_aurora(equatorward, 0.0, height_m, radius_m)
        if eq_prob > prob:
            return eq_prob, eq_elev, True
    return prob, elev, False
