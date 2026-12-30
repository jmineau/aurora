"""
The sky chart: the moon, the planets and the faintest visible star through one night.

    GET /api/public/sky    the night at a point, in 15-minute steps

The page (static/sky.html) draws the stars itself from static/sky_stars.json
and each step's sidereal time; everything else is worked out here, where it
is tested.  Nothing is fetched: no upstream call, no database.

What is assumed, and how good it is:

* **Planets**: JPL's approximate Keplerian elements for 1800 to 2050
  (https://ssd.jpl.nasa.gov/planets/approx_pos.html, Table 1).  JPL gives the
  error in heliocentric longitude as up to 40 arcsec for Mars, 400 for Jupiter
  and 600 for Saturn.  No light-time, aberration or nutation, and the Earth is
  the Earth-Moon barycentre.  Within 0.15 degrees of JPL Horizons on the
  dates in the tests.
* **Moon and sun**: astral's series, of date.  The moon is moved down by its
  parallax.  Within 0.03 degrees of JPL Horizons on the same dates.
* **Precession**: the stars (by the page) and the planets are turned from
  J2000 to the date about the ecliptic pole.  No nutation, no proper motion.
* **No refraction**: a body on the horizon is drawn about 0.6 degrees too low.
* **Time** is UTC used as if it were dynamical time (69 s apart in 2026).
* **Planet magnitudes**: Mallama & Hilton (2018) as given at
  https://en.wikipedia.org/wiki/Absolute_magnitude, Saturn without its rings
  (up to about 1 magnitude too faint when they are open).
* **Faintest star**: see ``limiting_magnitude`` and ``sky_brightness``.
"""

from __future__ import annotations

import datetime as dt
import functools
import math
import threading
from typing import NamedTuple
from zoneinfo import ZoneInfo

import numpy as np
from astral import julian
from astral import moon as astral_moon
from astral import sun as astral_sun
from astral.sidereal import lmst
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from opennight import geometry
from opennight.factors import light_pollution
from opennight.messages import site_timezone
from opennight.public.common import Budget, too_many

STEP_MINUTES = 15
_STEPS = 24 * 60 // STEP_MINUTES + 1  # noon to noon, both ends

# ── Planets ───────────────────────────────────────────────────────────────────
# JPL, "Approximate Positions of the Planets", Table 1 (valid 1800 to 2050):
# a (au), e, I, L, longitude of perihelion, longitude of the node (degrees), each
# with its change per Julian century, on the mean ecliptic and equinox of J2000.
_ELEMENTS = {
    "Mercury": (
        (0.38709927, 0.20563593, 7.00497902, 252.25032350, 77.45779628, 48.33076593),
        (0.00000037, 0.00001906, -0.00594749, 149472.67411175, 0.16047689, -0.12534081),
    ),
    "Venus": (
        (0.72333566, 0.00677672, 3.39467605, 181.97909950, 131.60246718, 76.67984255),
        (0.00000390, -0.00004107, -0.00078890, 58517.81538729, 0.00268329, -0.27769418),
    ),
    "Earth": (  # the Earth-Moon barycentre
        (1.00000261, 0.01671123, -0.00001531, 100.46457166, 102.93768193, 0.0),
        (0.00000562, -0.00004392, -0.01294668, 35999.37244981, 0.32327364, 0.0),
    ),
    "Mars": (
        (1.52371034, 0.09339410, 1.84969142, -4.55343205, -23.94362959, 49.55953891),
        (0.00001847, 0.00007882, -0.00813131, 19140.30268499, 0.44441088, -0.29257343),
    ),
    "Jupiter": (
        (5.20288700, 0.04838624, 1.30439695, 34.39644051, 14.72847983, 100.47390909),
        (-0.00011607, -0.00013253, -0.00183714, 3034.74612775, 0.21252668, 0.20469106),
    ),
    "Saturn": (
        (9.53667594, 0.05386179, 2.48599187, 49.95424423, 92.59887831, 113.66242448),
        (-0.00125060, -0.00050991, 0.00193609, 1222.49362201, -0.41897216, -0.28867794),
    ),
}
PLANETS = ("Mercury", "Venus", "Mars", "Jupiter", "Saturn")
BODIES = ("Moon", *PLANETS)
_OBLIQUITY = math.radians(23.43928)  # at J2000, from the same JPL page
FIRST_YEAR, LAST_YEAR = 1800, 2050  # what the elements were fitted to


def _centuries(when: dt.datetime) -> float:
    """Julian centuries since J2000."""
    return julian.julianday_2000(when) / 36525.0


def to_ecliptic(
    x: float, y: float, w: float, node: float, inc: float
) -> tuple[float, float, float]:
    """
    Turn a position in an orbit's plane into the ecliptic the elements are on.

    *x* points to the perihelion; the argument of perihelion, the node and the
    inclination are in radians.
    """
    cw, sw = math.cos(w), math.sin(w)
    co, so = math.cos(node), math.sin(node)
    ci, si = math.cos(inc), math.sin(inc)
    return (
        (cw * co - sw * so * ci) * x + (-sw * co - cw * so * ci) * y,
        (cw * so + sw * co * ci) * x + (-sw * so + cw * co * ci) * y,
        sw * si * x + cw * si * y,
    )


def equatorial(gx: float, gy: float, gz: float) -> tuple[float, float]:
    """Right ascension and declination (degrees, J2000) of a direction in the J2000 ecliptic."""
    y = math.cos(_OBLIQUITY) * gy - math.sin(_OBLIQUITY) * gz
    z = math.sin(_OBLIQUITY) * gy + math.cos(_OBLIQUITY) * gz
    return (
        math.degrees(math.atan2(y, gx)) % 360.0,
        math.degrees(math.asin(z / math.hypot(gx, gy, gz))),
    )


def earth(when: dt.datetime) -> tuple[float, float, float]:
    """Position of the Earth-Moon barycentre in the J2000 ecliptic (au)."""
    return _heliocentric("Earth", _centuries(when))


def _heliocentric(name: str, t: float) -> tuple[float, float, float]:
    """Position in the J2000 ecliptic (au), by the steps of the JPL page."""
    a, e, inc, mean_lon, peri, node = (
        x0 + rate * t for x0, rate in zip(*_ELEMENTS[name], strict=True)
    )
    w = math.radians(peri - node)
    m = math.radians((mean_lon - peri + 180.0) % 360.0 - 180.0)
    ecc = m + e * math.sin(m)
    for _ in range(10):  # Kepler's equation; converges in three or four
        ecc += (m - (ecc - e * math.sin(ecc))) / (1.0 - e * math.cos(ecc))
    x = a * (math.cos(ecc) - e)
    y = a * math.sqrt(1.0 - e * e) * math.sin(ecc)
    return to_ecliptic(x, y, w, math.radians(node), math.radians(inc))


def _planet_magnitude(name: str, r: float, delta: float, phase: float) -> float:
    """Apparent V magnitude from the sun and Earth distances (au) and the phase angle (degrees)."""
    a = phase
    if name == "Mercury":
        h = -0.613 + (
            6.328e-2 * a
            - 1.6336e-3 * a**2
            + 3.3644e-5 * a**3
            - 3.4265e-7 * a**4
            + 1.6893e-9 * a**5
            - 3.0334e-12 * a**6
        )
    elif name == "Venus":
        h = (
            -4.384 - 1.044e-3 * a + 3.687e-4 * a**2 - 2.814e-6 * a**3 + 8.938e-9 * a**4
            if a <= 163.7
            # Near inferior conjunction; this line of the table is the whole
            # magnitude, not an addition to -4.384 (the two meet at 163.7).
            else 236.05828 - 2.81914 * a + 8.39034e-3 * a**2
        )
    elif name == "Mars":  # the phase angle stays under 50 degrees from Earth
        h = -1.601 + 2.267e-2 * a - 1.302e-4 * a**2
    elif name == "Jupiter":  # under 12 degrees from Earth
        h = -9.395 - 3.7e-4 * a + 6.16e-4 * a**2
    else:  # Saturn's globe alone, under 6.5 degrees from Earth
        h = -8.914 - 0.036 - 3.7e-4 * a + 6.16e-4 * a**2
    return h + 5.0 * math.log10(r * delta)


def planet(name: str, when: dt.datetime) -> tuple[float, float, float]:
    """Geocentric right ascension and declination (degrees, J2000) and V magnitude."""
    t = _centuries(when)
    p = _heliocentric(name, t)
    earth = _heliocentric("Earth", t)
    gx, gy, gz = (pi - ei for pi, ei in zip(p, earth, strict=True))
    r, delta = math.hypot(*p), math.hypot(gx, gy, gz)
    cos_phase = (p[0] * gx + p[1] * gy + p[2] * gz) / (r * delta)
    phase = math.degrees(math.acos(max(-1.0, min(1.0, cos_phase))))
    return (*equatorial(gx, gy, gz), _planet_magnitude(name, r, delta, phase))


def precession(when: dt.datetime) -> np.ndarray:
    """
    Return the rotation that takes a J2000 direction to the equator and equinox of date.

    A turn about the J2000 ecliptic pole by the general precession in
    longitude (Capitaine et al. 2003, as given at
    https://en.wikipedia.org/wiki/Axial_precession).  The ecliptic's own slow
    motion (47 arcsec a century) is left out.
    """
    t = _centuries(when)
    p = math.radians((5028.796195 * t + 1.1054348 * t * t) / 3600.0)
    ce, se = math.cos(_OBLIQUITY), math.sin(_OBLIQUITY)
    to_ecliptic = np.array([[1.0, 0.0, 0.0], [0.0, ce, se], [0.0, -se, ce]])
    turn = np.array(
        [[math.cos(p), -math.sin(p), 0.0], [math.sin(p), math.cos(p), 0.0], [0, 0, 1.0]]
    )
    return to_ecliptic.T @ turn @ to_ecliptic


def of_date(ra: float, dec: float, rotation: np.ndarray) -> tuple[float, float]:
    """Turn a direction (degrees) by *rotation*.  The page's sky.js does the same to the stars."""
    a, d = math.radians(ra), math.radians(dec)
    x, y, z = rotation @ (
        math.cos(d) * math.cos(a),
        math.cos(d) * math.sin(a),
        math.sin(d),
    )
    return math.degrees(math.atan2(y, x)) % 360.0, math.degrees(
        math.asin(max(-1.0, min(1.0, z)))
    )


# ── Moon and sun ──────────────────────────────────────────────────────────────


def sun(when: dt.datetime) -> tuple[float, float]:
    """Right ascension and declination of the sun (degrees, of date)."""
    jc = julian.julianday_to_juliancentury(julian.julianday(when))
    return astral_sun.sun_rt_ascension(jc) % 360.0, astral_sun.sun_declination(jc)


def moon(when: dt.datetime) -> tuple[float, float, float]:
    """Geocentric right ascension and declination (degrees, of date) and distance (Earth radii)."""
    p = astral_moon.moon_position(julian.julianday_2000(when))
    return (
        math.degrees(p.right_ascension) % 360.0,
        math.degrees(p.declination),
        p.distance,
    )


def separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Angle between two directions (degrees)."""
    d1, d2 = math.radians(dec1), math.radians(dec2)
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(
        math.radians(ra1 - ra2)
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def moon_magnitude(phase: float) -> float:
    """V magnitude of the moon at a phase angle in degrees (0 = full): Krisciunas & Schaefer (1991), eq. 9."""
    return -12.73 + 0.026 * abs(phase) + 4e-9 * phase**4


# ── From the sky to the horizon ───────────────────────────────────────────────


def altaz(ra: float, dec: float, lat: float, lst: float) -> tuple[float, float]:
    """
    Altitude and azimuth (degrees; azimuth from north through east).

    *lst* is the local sidereal time in degrees.  No refraction.  The page's
    sky.js has the same formula for the stars: change both.
    """
    h, d, phi = math.radians(lst - ra), math.radians(dec), math.radians(lat)
    sin_alt = math.sin(phi) * math.sin(d) + math.cos(phi) * math.cos(d) * math.cos(h)
    az = math.atan2(
        -math.cos(d) * math.sin(h),
        math.sin(d) * math.cos(phi) - math.cos(d) * math.cos(h) * math.sin(phi),
    )
    return (
        math.degrees(math.asin(max(-1.0, min(1.0, sin_alt)))),
        math.degrees(az) % 360.0,
    )


# ── How faint a star the sky shows ────────────────────────────────────────────

# Zenith brightness at which each Bortle class begins (mag/arcsec²): the table
# data/download_bortle.py made the raster with, read the other way.
_SQM = (22.0, 21.76, 21.6, 21.3, 20.8, 20.3, 19.25, 18.5, 18.0, 17.5)
_BORTLE = (1.0, 2.0, 3.0, 4.0, 4.5, 5.0, 6.0, 7.0, 8.0, 9.0)
DARK_SKY = 22.0  # a natural moonless sky, as in that script
# V-band extinction per air mass.  An assumption: a clear sky near sea level.
# Krisciunas & Schaefer measured 0.172 on Mauna Kea.
_EXTINCTION = 0.2
# Crumey's "field factor" for a typical observer (the value of the table at
# https://en.wikipedia.org/wiki/Limiting_magnitude).
_FIELD_FACTOR = 2.0
# Stars in the Bright Star Catalogue (VizieR V/50) brighter than each V
# magnitude, whole sky, counted from the catalogue in December 2026.
_COUNT_MAG = (-1.0, 0.0, 1.0, 2.0, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 6.5)
_COUNT = (1, 5, 15, 53, 184, 303, 546, 953, 1711, 3018, 5292, 8577)


def _nanolamberts(mag: float) -> float:
    """Surface brightness in nL from V mag/arcsec²: Garstang (1986), eq. 19."""
    return 34.08 * math.exp(20.7233 - 0.92104 * mag)


def _mag_arcsec2(nl: float) -> float:
    return (20.7233 - math.log(nl / 34.08)) / 0.92104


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


def sky_brightness(bortle: float, moon_alt: float, phase: float) -> float:
    """
    Zenith sky brightness (V mag/arcsec²) at a Bortle class, with the moon.

    One number for the whole sky: near the moon and near the horizon the sky
    is brighter than this.
    """
    dark = _nanolamberts(float(np.interp(bortle, _BORTLE, _SQM)))
    if moon_alt > 0.0:
        dark += moonlight(0.0, 90.0 - moon_alt, 90.0 - moon_alt, phase)
    return _mag_arcsec2(dark)


def limiting_magnitude(sky: float, sun_alt: float) -> float:
    """
    Return the faintest star the naked eye sees, from the zenith sky brightness.

    At night: Crumey's approximations (MNRAS 442, 2600, 2014; the two straight
    lines of his 2015 talk as given at
    https://en.wikipedia.org/wiki/Limiting_magnitude), fitted to 18 to 22
    mag/arcsec² and used beyond both ends here.

    In twilight there is no model: a rule of thumb, straight lines through
    magnitude -2.5 at sunset, 1.5 at the end of civil twilight (the brightest
    stars), 4.5 at the end of nautical twilight, and the night's value at -18°.
    """
    a, b = (0.27, 0.8) if sky < 20.0 else (0.383, -1.44)
    night = a * sky + b - 2.5 * math.log10(_FIELD_FACTOR)
    if sun_alt <= -18.0:
        return night
    twilight = np.interp(
        sun_alt, (-18.0, -12.0, -6.0, 0.0, 12.0), (night, 4.5, 1.5, -2.5, -10.5)
    )
    return min(night, float(twilight))


def stars_in_reach(limit: float) -> int:
    """
    About how many stars that bright are above the horizon: half the whole sky's.

    Rounded to two figures.  The catalogue ends near magnitude 6.5, so a
    fainter limit counts no more.
    """
    if limit < _COUNT_MAG[0]:
        return 0
    n = 10.0 ** float(np.interp(limit, _COUNT_MAG, np.log10(_COUNT))) / 2.0
    return int(float(f"{n:.2g}"))


# ── The night at a point ──────────────────────────────────────────────────────


class Ephemeris(NamedTuple):
    """Where things are at one moment, wherever on Earth it is seen from."""

    sun: tuple[float, float]
    moon: tuple[float, float, float]
    planets: tuple[tuple[float, float, float], ...]
    """Right ascension and declination of date, and magnitude."""
    phase: float
    """The moon's phase angle, degrees: 0 full, 180 new."""


def ephemeris(when: dt.datetime) -> Ephemeris:
    s, m = sun(when), moon(when)
    rotation = precession(when)
    planets = []
    for name in PLANETS:
        ra, dec, mag = planet(name, when)
        planets.append((*of_date(ra, dec, rotation), mag))
    return Ephemeris(
        sun=s,
        moon=m,
        planets=tuple(planets),
        # The sun is 400 times farther than the moon, so the phase angle is
        # 180° less their separation to within 0.15°.
        phase=180.0 - separation(s[0], s[1], m[0], m[1]),
    )


def local_date(lon: float, start: dt.datetime, zone: str | None = None) -> dt.date:
    """Return the date at a night's start: by the zone's clock, or by the sun where there is no zone."""
    if zone is None:
        return (start + dt.timedelta(hours=round(lon / 15.0))).date()
    return start.astimezone(ZoneInfo(zone)).date()


def night_start(lon: float, date: dt.date, zone: str | None = None) -> dt.datetime:
    """
    Noon by the sun at a longitude, to the hour (UTC), on the local *date*.

    The charts run from it for a day.  Beside the date line the clocks are a
    day ahead of the sun (Apia, Kiritimati) or behind it, so with a zone the
    start moves by whole days until the zone's date there is *date*.
    """
    noon = dt.datetime(date.year, date.month, date.day, 12, tzinfo=dt.UTC)
    start = noon - dt.timedelta(hours=round(lon / 15.0))
    return start + (date - local_date(lon, start, zone))


def solar_date(lon: float, now: dt.datetime) -> dt.date:
    """Return the date whose night is under way or coming at a longitude: it changes at noon by the sun."""
    return (now + dt.timedelta(hours=round(lon / 15.0) - 12)).date()


class Step(NamedTuple):
    lst: float
    sun_alt: float
    sun_az: float
    limit: float
    limit_dark: float
    alt: list[float]
    az: list[float]


def step(
    lat: float, lon: float, when: dt.datetime, bortle: float, eph: Ephemeris
) -> Step:
    """Work out the sky at a point at one moment.  No I/O."""
    lst = lmst(when, lon) % 360.0
    sun_alt, sun_az = altaz(*eph.sun, lat, lst)
    moon_alt, moon_az = altaz(eph.moon[0], eph.moon[1], lat, lst)
    # Seen from the surface the moon is lower than from the Earth's centre.
    moon_alt -= math.degrees(math.asin(math.cos(math.radians(moon_alt)) / eph.moon[2]))
    planets = [altaz(ra, dec, lat, lst) for ra, dec, _ in eph.planets]
    return Step(
        lst=lst,
        sun_alt=sun_alt,
        sun_az=sun_az,
        limit=limiting_magnitude(sky_brightness(bortle, moon_alt, eph.phase), sun_alt),
        limit_dark=limiting_magnitude(
            sky_brightness(_BORTLE[0], moon_alt, eph.phase), sun_alt
        ),
        alt=[moon_alt, *(alt for alt, _ in planets)],
        az=[moon_az, *(az for _, az in planets)],
    )


# ── The endpoint ──────────────────────────────────────────────────────────────


class StepOut(BaseModel):
    lst: float
    """Local mean sidereal time, degrees."""
    sun_alt: float
    sun_az: float
    limit: float
    """Faintest star the naked eye sees here, V magnitude."""
    limit_dark: float
    """The same without light pollution: the moon and twilight still count."""
    stars: int
    stars_dark: int
    """About how many stars that bright are above the horizon."""
    alt: list[float]
    az: list[float]
    """Altitude and azimuth (from north through east) of each of `bodies`, degrees."""


class SkyOut(BaseModel):
    lat: float
    lon: float
    date: dt.date
    """The local date the night begins on."""
    start: dt.datetime
    """Time of the first step (UTC): noon by the sun, to the hour."""
    step_minutes: int
    timezone: str | None
    bortle: float
    bortle_mapped: bool
    """False when this server has no light pollution map and assumes a rural sky."""
    sky: float
    """Zenith sky brightness without the moon, V mag/arcsec²."""
    aurora_az: float | None
    """Direction of the nearer geomagnetic pole, where aurora shows first; null at high magnetic latitudes, where it can be anywhere."""
    precession: list[list[float]]
    """Rotation matrix that takes a J2000 direction to the equator of date, for the stars."""
    bodies: list[str]
    magnitudes: list[float]
    """V magnitude of each body in the middle of the night."""
    moon_lit: float
    """Lit fraction of the moon in the middle of the night."""
    steps: list[StepOut]


# Working out a night takes about 0.2 s of processor time on a small server,
# so the nights are kept (a night is the same for every place that shares its
# noon hour).  The nights under way or about to begin somewhere, at most 48,
# are what the page opens with: they take no turn here and are never dropped.
# Any other night is limited by the minute for the whole server, with no cap
# by the day.  (A chart of any night has its own limit, below.)
_NIGHTS_MAX = 100
_nights: dict[dt.datetime, list[Ephemeris]] = {}
_night_budget = Budget(per_minute=30, per_day=10**9)
# Requests run in threads: one works out a night at a time.
_lock = threading.Lock()

api = APIRouter()


def reset_caches() -> None:
    """Forget the nights, the answers and the budgets (tests)."""
    _nights.clear()
    _night_budget._calls.clear()
    _answer.cache_clear()
    _answer_budget._calls.clear()


def _current(start: dt.datetime, now: dt.datetime) -> bool:
    """Whether a night is under way or begins within a day."""
    return abs(start - now) <= dt.timedelta(days=1)


def _night(start: dt.datetime, now: dt.datetime) -> list[Ephemeris]:
    with _lock:
        night = _nights.get(start)
        if night is None:
            if not _current(start, now):
                wait = _night_budget.take()
                if wait is not None:
                    raise too_many(wait, "sky charts")
            night = [
                ephemeris(start + dt.timedelta(minutes=STEP_MINUTES * i))
                for i in range(_STEPS)
            ]
            _nights[start] = night
            # Drop the oldest of the other nights; the current ones stay.
            for old in [s for s in _nights if not _current(s, now)]:
                if len(_nights) <= _NIGHTS_MAX:
                    break
                del _nights[old]
        return night


@api.get(
    "/sky",
    response_model=SkyOut,
    summary="The moon, the planets and the faintest visible star through one night (rounded to 0.1°).",
)
def sky(
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    date: dt.date | None = Query(
        None, description="The local date the night begins on; today's if left out."
    ),
):
    lat, lon = round(lat, 1), round(lon, 1)
    now = dt.datetime.now(dt.UTC)
    zone = site_timezone(lat, lon)
    if date is None:
        # The night under way or coming by the sun, named by the local date.
        date = local_date(lon, night_start(lon, solar_date(lon, now)), zone)
    if not FIRST_YEAR <= date.year <= LAST_YEAR:
        raise HTTPException(
            status_code=422,
            detail=f"The planet positions are good from {FIRST_YEAR} to {LAST_YEAR} only.",
        )
    return Response(
        _answer(lat, lon, date),
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# A chart takes 30 ms of this server's processor and is the same whenever it is
# asked for, so the last ones are kept (as JSON, 18 kB each), and new ones are
# limited by the minute for the whole server: about a tenth of one processor
# core at most.  That limit is for tonight's charts too: only their night,
# which every place shares, costs nothing.
_answer_budget = Budget(per_minute=120, per_day=10**9)


@functools.lru_cache(maxsize=500)
def _answer(lat: float, lon: float, date: dt.date) -> bytes:
    wait = _answer_budget.take()
    if wait is not None:
        raise too_many(wait, "sky charts")
    zone = site_timezone(lat, lon)
    start = night_start(lon, date, zone)
    night = _night(start, dt.datetime.now(dt.UTC))
    bortle = light_pollution.fetch_light_pollution(lat, lon).bortle
    steps = [
        step(lat, lon, start + dt.timedelta(minutes=STEP_MINUTES * i), bortle, eph)
        for i, eph in enumerate(night)
    ]
    middle = night[_STEPS // 2]
    # Under the oval the aurora can be anywhere in the sky, not toward the pole.
    below_oval = abs(geometry.geomagnetic_latitude(lat, lon)) < 60.0
    chart = SkyOut(
        lat=lat,
        lon=lon,
        date=date,
        start=start,
        step_minutes=STEP_MINUTES,
        timezone=zone,
        bortle=bortle,
        bortle_mapped=light_pollution._load_grid() is not None,
        sky=round(float(np.interp(bortle, _BORTLE, _SQM)), 2),
        aurora_az=round(geometry.geomagnetic_pole_bearing(lat, lon), 1)
        if below_oval
        else None,
        precession=precession(start).round(7).tolist(),
        bodies=list(BODIES),
        magnitudes=[
            round(moon_magnitude(middle.phase), 1),
            *(round(mag, 1) for _, _, mag in middle.planets),
        ],
        moon_lit=round((1.0 + math.cos(math.radians(middle.phase))) / 2.0, 2),
        steps=[
            StepOut(
                lst=round(s.lst, 2),
                sun_alt=round(s.sun_alt, 1),
                sun_az=round(s.sun_az, 1),
                limit=round(s.limit, 1),
                limit_dark=round(s.limit_dark, 1),
                stars=stars_in_reach(s.limit),
                stars_dark=stars_in_reach(s.limit_dark),
                alt=[round(a, 1) for a in s.alt],
                az=[round(a, 1) for a in s.az],
            )
            for s in steps
        ],
    )
    return chart.model_dump_json().encode()
