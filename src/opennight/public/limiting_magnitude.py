"""
The faintest star the naked eye sees at the zenith: one model for the meteor page and the sky chart.

The brightness of the sky overhead is three lights added together, the sky
glow of the place, moonlight and twilight, and Crumey's lines turn the sum
into a magnitude (``limiting_magnitudes``).  Both pages call it, each with
the sun and the moon where its own code puts them (the meteor page: astral,
with refraction for the sun and no parallax for the moon).  So their numbers
agree to about 0.1 magnitudes, and less well with the moon within a degree of
the horizon (up to about 0.8: it counts in full on the page that has it up)
or the sun within 5° of it (about 0.3).

What is assumed:

* **The observer** reaches magnitude 6.5 under a natural sky of 22.0
  mag/arcsec².  That is the sky a meteor shower's ZHR is defined for, so the
  meteor rate needs it: with any other observer a natural sky would not give
  the ZHR.  In Crumey's terms the field factor F is 1.56; he gives 1.4 to 2.4
  for people, and F = 2 (0.27 magnitudes less) for a typical one.
* **The lights add** as luminance at the zenith.  It is one number for the
  whole sky: near the moon and near the horizon the sky is brighter.
* **Twilight** was measured for the sun 5° to 15° below the horizon, at a site
  2,600 m up (Patat et al. 2006).  With the sun higher the fit is used beyond
  its measurements: a rough guide.  No meteors are counted there
  (``meteors.DARK_SUN_ALT``).  The fit is a parabola, so with the sun up the
  number means nothing (-6 with the sun 10° up, -174 at the zenith).
* **Crumey's lines** were fitted to 18 to 22 mag/arcsec².  Under a city sky or
  a bright moon they are an extrapolation, and in twilight from the sun 10°
  down, where twilight alone is brighter than 18.

Everything here is calculation: no network, no FastAPI, no database.
"""

from __future__ import annotations

import functools
import math

import numpy as np

# Zenith brightness (mag/arcsec²) of each Bortle class: the table that
# data/download_bortle.py built the raster with, read the other way.
_BORTLE = (1.0, 2.0, 3.0, 4.0, 4.5, 5.0, 6.0, 7.0, 8.0, 9.0)
_SQM = (22.0, 21.76, 21.6, 21.3, 20.8, 20.3, 19.25, 18.5, 18.0, 17.5)
_NATURAL_SQM = 22.0
# V magnitudes per airmass: a clear sky at low elevation (assumed).  Krisciunas
# & Schaefer measured 0.172 on Mauna Kea.
_EXTINCTION = 0.2
# Crumey's field factor F, as 2.5·log10(F), set so that a natural sky reaches the
# magnitude 6.5 that ZHR is defined for.  F is then 1.56; he gives 1.4 to 2.4 for people.
_FIELD = 0.383 * _NATURAL_SQM - 1.44 - 6.5


# Cached, because a report asks for its one place hundreds of times, and np.interp gives up
# Python's lock for a moment each time, which keeps the event loop from ever getting it.
@functools.lru_cache(maxsize=128)
def sky_glow(bortle: float) -> float:
    """Zenith brightness (V mag/arcsec²) of a moonless night sky of a Bortle class."""
    return float(np.interp(bortle, _BORTLE, _SQM))


def _nanolamberts(sqm: float) -> float:
    """Surface brightness in nL from V mag/arcsec²: Garstang (1986), eq. 19, as used by Krisciunas & Schaefer."""
    return 34.08 * math.exp(20.7233 - 0.92104 * sqm)


def _sqm(nanolamberts: float) -> float:
    return (20.7233 - math.log(nanolamberts / 34.08)) / 0.92104


def moon_magnitude(phase: float) -> float:
    """V magnitude of the moon at a phase angle in degrees (0 = full): Krisciunas & Schaefer (1991), eq. 9."""
    return -12.73 + 0.026 * abs(phase) + 4e-9 * phase**4


def moonlight(
    sky_zenith: float,
    moon_zenith: float,
    apart: float,
    phase: float,
    extinction: float = _EXTINCTION,
) -> float:
    """
    Brightness the moon adds to a patch of sky, in nanoLamberts (V band).

    Krisciunas & Schaefer (1991), "A model of the brightness of moonlight",
    PASP 103, 1033, as coded in desihub/specsim (BSD).  The angles are the
    zenith distances of the patch and of the moon, the angle between them, and
    the moon's phase angle (0 = full), in degrees.  The authors give 8 to 23 %.
    """
    illuminance = 10.0 ** (-0.4 * (moon_magnitude(phase) + 16.57))
    scatter = 10.0**5.36 * (1.06 + math.cos(math.radians(apart)) ** 2) + 10.0 ** (
        6.15 - apart / 40.0
    )

    def airmass(zenith: float) -> float:
        return (1.0 - 0.96 * math.sin(math.radians(zenith)) ** 2) ** -0.5

    return (
        scatter
        * illuminance
        * 10.0 ** (-0.4 * extinction * airmass(moon_zenith))
        * (1.0 - 10.0 ** (-0.4 * extinction * airmass(sky_zenith)))
    )


def _twilight_sqm(sun_alt: float) -> float:
    """Zenith V brightness in twilight (Patat et al. 2006, A&A 455, 385, table 1: sun 5° to 15° down)."""
    z = 90.0 - sun_alt - 95.0
    return 11.84 + 1.518 * z - 0.057 * z * z


_TWILIGHT_END = -16.0  # the fit meets the night sky at 105° to 106° from the zenith


def _twilight(sun_alt: float) -> float:
    """Brightness twilight adds at the zenith, in nL: the fit less its own night level."""
    if sun_alt <= _TWILIGHT_END:
        return 0.0
    return _nanolamberts(_twilight_sqm(sun_alt)) - _nanolamberts(
        _twilight_sqm(_TWILIGHT_END)
    )


def _limiting_magnitude(nanolamberts: float) -> float:
    """
    Faintest star seen at the zenith under a sky this bright.

    Crumey (2014), MNRAS 442, 2600, eq. 91 (19.5 to 22 mag/arcsec²) and eq. 90
    (18 to 20), which is also used for brighter skies, where it is an
    extrapolation.  A sky darker than natural counts as natural.
    """
    sqm = min(_sqm(nanolamberts), _NATURAL_SQM)
    return (0.383 * sqm - 1.44 if sqm >= 20.0 else 0.27 * sqm + 0.8) - _FIELD


def limiting_magnitudes(
    bortle: float, sun_alt: float, moon_alt: float, phase_angle: float
) -> tuple[float, float, float]:
    """
    Limiting magnitude with the place's sky glow alone, with the moon added, and with twilight too.

    The altitudes and the moon's phase angle (0 = full, 180 = new) are in
    degrees.  A moon below the horizon adds nothing, and one above it counts
    in full from the moment it rises.
    """
    site = _nanolamberts(sky_glow(bortle))
    moon = site
    if moon_alt > 0.0:
        moon += moonlight(0.0, 90.0 - moon_alt, 90.0 - moon_alt, phase_angle)
    return (
        _limiting_magnitude(site),
        _limiting_magnitude(moon),
        _limiting_magnitude(moon + _twilight(sun_alt)),
    )
