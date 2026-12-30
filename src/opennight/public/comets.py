"""
Comets: which one is bright now, and whether it can be seen from a place.

The comets' orbits come from JPL once a day (``factors/comets.py``); where a
comet is and how bright it should be are worked out here from them.  The page
(static/comets.html) and its link in the header show only while a comet is
expected to be brighter than ``BRIGHT_MAGNITUDE``.

What is assumed, and how good it is:

* **Position**: the comet moves on the conic its elements describe, around the
  sun alone.  No planet pulls on it and no light-time is counted.  Within 0.02
  degrees of JPL Horizons for C/2023 A3 five months after its elements'
  epoch; for a periodic comet whose elements are some years old the time of
  perihelion can be off by a day.  The Earth is the sky chart's (``sky.py``):
  the centre of the Earth and Moon together, not the observer.  JPL's time of
  perihelion is on the TDB scale and is read here as UTC, 69 seconds off.
* **Brightness**: JPL's total magnitude, ``M1 + 5 log10(delta) + K1 log10(r)``.
  It is the light of the whole coma added up, and a forecast: comets often
  differ from it by a magnitude or more, either way.
* **By eye**: a star of the comet's total magnitude would show when it is no
  fainter than the faintest star the sky shows
  (``limiting_magnitude.limiting_magnitudes``, the meteors' and the sky
  chart's model, at the zenith), less the extra air on the way to it.  A comet's light is spread
  over its coma, so it needs to be brighter than such a star:
  ``COMA_MAGNITUDES`` is assumed for that, with no measurement behind it.
* **Binoculars**: a 50 mm lens gathers 51 times the light of a 7 mm pupil,
  2.5 log10(51) = 4.3 magnitudes.  That is the most they can add.
* **Twilight**: nothing is counted with the sun higher than 6 degrees below
  the horizon, or the comet lower than 5 degrees above it.  The sky's
  brightness is one number for the whole sky, the zenith's; toward the glow of
  the set sun it is brighter, so a comet low in the dusk is harder than this
  says.  Most comets are judged there, so this moves the answer more than
  ``COMA_MAGNITUDES`` does.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
from collections.abc import Callable
from typing import Literal, NamedTuple

import httpx
from astral import julian
from astral.sidereal import lmst
from pydantic import BaseModel

from opennight.factors.comets import Comet, fetch_comets
from opennight.public import limiting_magnitude, sky

log = logging.getLogger(__name__)

BRIGHT_MAGNITUDE = 7.0  # the page shows for a comet expected to be this bright
COMA_MAGNITUDES = 1.0  # assumed: how much brighter than a star a comet must be to show
BINOCULAR_MAGNITUDES = 2.5 * math.log10((50.0 / 7.0) ** 2)
DARK_SUN_ALT = -6.0  # degrees: as for the meteors
MIN_ALT = 5.0  # degrees: lower than this a comet is in the haze, or behind a hill
# Closer to the sun than this a comet is nowhere MIN_ALT up with the sun DARK_SUN_ALT down.
MIN_ELONGATION = MIN_ALT - DARK_SUN_ALT
NIGHTS = 5
_SHORTLIST = 30
_STEP = dt.timedelta(minutes=sky.STEP_MINUTES)
_J2000 = 2451545.0
_GAUSS = 0.01720209895  # Gaussian gravitational constant (IAU 1976): au^1.5 a day
# Elements of a returning comet are fitted to one passage.  Older than this they
# say little about where it is now (JPL refits the comets still followed).
_ELEMENTS_LAST_DAYS = 20 * 365.25


# ── Where a comet is ──────────────────────────────────────────────────────────


def _in_plane(c: Comet, days: float) -> tuple[float, float]:
    """Position in the orbit's plane (au), x toward the perihelion, *days* after it."""
    if abs(c.e - 1.0) < 1e-8:
        # A parabola.  Barker's equation s³ + 3s = w, s the tangent of half the
        # true anomaly, has one real root.
        w = 3.0 * _GAUSS / math.sqrt(2.0) * days / c.q**1.5
        y = math.cbrt(w / 2.0 + math.sqrt(w * w / 4.0 + 1.0))
        s = y - 1.0 / y
        return c.q * (1.0 - s * s), 2.0 * c.q * s
    a = c.q / abs(1.0 - c.e)
    m = _GAUSS / a**1.5 * days
    if c.e < 1.0:
        m = (m + math.pi) % (2.0 * math.pi) - math.pi
        # Kepler's equation.  From ±π Newton's steps cannot overshoot, however
        # long the ellipse.
        ecc = math.copysign(math.pi, m) if c.e > 0.8 else m
        for _ in range(60):
            step = (ecc - c.e * math.sin(ecc) - m) / (1.0 - c.e * math.cos(ecc))
            ecc -= step
            if abs(step) < 1e-12:
                break
        return a * (math.cos(ecc) - c.e), a * math.sqrt(1.0 - c.e**2) * math.sin(ecc)
    # Both starts are past the root (e·sinh h - h is at least h³/6 and at least
    # (e - 1)·sinh h), and from there Newton's steps come down without overshooting.
    h = math.copysign(min(math.cbrt(6.0 * abs(m)), math.asinh(abs(m) / (c.e - 1.0))), m)
    for _ in range(60):
        step = (c.e * math.sinh(h) - h - m) / (c.e * math.cosh(h) - 1.0)
        h -= step
        if abs(step) < 1e-12:
            break
    return a * (c.e - math.cosh(h)), a * math.sqrt(c.e**2 - 1.0) * math.sinh(h)


class Position(NamedTuple):
    ra: float  # degrees, J2000, from the Earth's centre
    dec: float
    r: float  # from the sun, au
    delta: float  # from the Earth, au
    elongation: float  # angle from the sun, degrees
    magnitude: float  # expected total magnitude


def position(c: Comet, when: dt.datetime) -> Position:
    days = julian.julianday_2000(when) + _J2000 - c.tp
    p = sky.to_ecliptic(
        *_in_plane(c, days),
        math.radians(c.peri),
        math.radians(c.node),
        math.radians(c.inc),
    )
    earth = sky.earth(when)
    g = [pi - ei for pi, ei in zip(p, earth, strict=True)]
    r, delta, sun = math.hypot(*p), math.hypot(*g), math.hypot(*earth)
    to_sun = -sum(gi * ei for gi, ei in zip(g, earth, strict=True)) / (delta * sun)
    return Position(
        *sky.equatorial(*g),
        r,
        delta,
        math.degrees(math.acos(max(-1.0, min(1.0, to_sun)))),
        c.m1 + 5.0 * math.log10(delta) + c.k1 * math.log10(r),
    )


def is_bright(p: Position) -> bool:
    """Whether a comet there is worth the page: bright, and far enough from the sun to be seen at all."""
    return p.magnitude <= BRIGHT_MAGNITUDE and p.elongation >= MIN_ELONGATION


# ── The comets worth a look, kept between requests ────────────────────────────


def shortlist(comets: list[Comet], now: dt.datetime) -> tuple[Comet, ...]:
    """
    Return the comets expected to be brightest at some time in the next 30 days, brightest first.

    30 days is how long a copy is used when JPL cannot be reached.
    """
    jd = julian.julianday_2000(now) + _J2000
    days = [now + dt.timedelta(days=d) for d in (0, 10, 20, 30)]
    best = []
    for c in comets:
        if c.e < 0.99 and abs(jd - c.epoch) > _ELEMENTS_LAST_DAYS:
            continue
        try:
            brightest = min(position(c, when).magnitude for when in days)
        except (ArithmeticError, ValueError) as exc:
            log.warning("Comet %s left out: %s", c.designation, exc)
            continue
        best.append((brightest, c.designation, c))
    return tuple(c for _, _, c in sorted(best)[:_SHORTLIST])


class _Kept(NamedTuple):
    comets: tuple[Comet, ...]
    fetched_at: dt.datetime


_REFRESH = dt.timedelta(hours=24)
_KEEP = dt.timedelta(days=30)
_kept: _Kept | None = None


def reset_caches() -> None:
    """Forget the comets (tests)."""
    global _kept, _bright
    _kept = _bright = None


def kept(now: dt.datetime) -> _Kept | None:
    """Return the shortlist, or None when JPL has not answered in the last 30 days."""
    return _kept if _kept and now - _kept.fetched_at <= _KEEP else None


async def refresh_job() -> None:
    """Ask JPL for the comets when the copy is a day old (the server's job, every few hours)."""
    global _kept
    now = dt.datetime.now(dt.UTC)
    if _kept and now - _kept.fetched_at < _REFRESH:
        return
    try:
        async with httpx.AsyncClient() as client:
            comets = await fetch_comets(client)
        short = await asyncio.to_thread(shortlist, comets, now)
    except Exception as exc:
        log.warning("The comets were not refreshed: %s", exc)
        return
    _kept = _Kept(short, now)
    log.info(
        "Comets refreshed: %d from JPL, the brightest %s.",
        len(comets),
        short[0].designation if short else "none",
    )


def pick(now: dt.datetime) -> list[Comet]:
    """Return the bright comets, at most three; with none bright, the one that comes closest."""
    k = kept(now)
    if k is None:
        return []
    ranked = sorted(
        ((position(c, now), c) for c in k.comets), key=lambda pc: pc[0].magnitude
    )
    return [c for p, c in ranked if is_bright(p)][:3] or [c for _, c in ranked[:1]]


_bright: tuple[_Kept | None, dt.datetime, bool] | None = None


def any_bright(now: dt.datetime) -> bool:
    """Whether a comet is bright now.  Worked out once a minute: every page asks for its header."""
    global _bright
    minute = now.replace(second=0, microsecond=0)
    if _bright is None or _bright[0] is not _kept or _bright[1] != minute:
        found = any(is_bright(position(c, now)) for c in pick(now))
        _bright = (_kept, minute, found)
    return _bright[2]


# ── A comet from a place ──────────────────────────────────────────────────────

Verdict = Literal["eye", "binoculars", "telescope", "down"]


class Point(BaseModel):
    time: dt.datetime
    alt: float
    az: float


class Night(BaseModel):
    date: dt.date
    """The local date the night begins on."""
    verdict: Verdict
    """`down`: never 5° up while the sun is 6° down, in what is left of the night."""
    best: dt.datetime | None
    """When it stands out most against the sky; null when it is down."""
    alt: float | None
    az: float | None
    sun_alt: float | None
    sun_az: float | None
    magnitude: float
    """Expected total magnitude, at `best` or else in the middle of the night."""
    needed: float | None
    """How bright a comet must be there and then to show by eye from this place."""
    needed_dark: float | None
    """The same without light pollution."""
    moon: int | None
    """Lit part of the moon at `best`, percent."""
    moon_up: bool | None
    cloud: int | None
    """Effective opaque cloud on the way to the comet at `best`, percent; null beyond the forecast."""


class CurvePoint(BaseModel):
    date: dt.date
    magnitude: float


class CometReport(BaseModel):
    designation: str
    name: str | None
    bright: bool
    """Whether this comet is why the page shows."""
    magnitude: float
    """Expected total magnitude now."""
    sun_distance: float
    earth_distance: float
    """Both in au."""
    elongation: float
    perihelion: dt.date
    perihelion_distance: float
    nights: list[Night]
    path: list[Point]
    """Where it is through the dark part of the first night it can be seen on, in 15-minute steps."""
    curve: list[CurvePoint]
    """Expected magnitude from 30 days ago to 60 days ahead."""


def _perihelion(c: Comet, now: dt.datetime) -> dt.date:
    """Return the perihelion passage nearest to now: a returning comet's elements may give an earlier one."""
    tp = c.tp
    if c.e < 1.0 - 1e-8:
        period = 2.0 * math.pi * (c.q / (1.0 - c.e)) ** 1.5 / _GAUSS
        tp += period * round((julian.julianday_2000(now) + _J2000 - tp) / period)
    return (
        dt.datetime(2000, 1, 1, 12, tzinfo=dt.UTC) + dt.timedelta(days=tp - _J2000)
    ).date()


def _airmass(alt: float) -> float:
    """Air on the way to an altitude, in zenith thicknesses: the formula ``limiting_magnitude.moonlight`` uses."""
    return (1.0 - 0.96 * math.cos(math.radians(alt)) ** 2) ** -0.5


def _night(
    c: Comet,
    lat: float,
    lon: float,
    start: dt.datetime,
    now: dt.datetime,
    bortle: float,
    cloud: Callable[[dt.datetime, float], float | None],
    zone: str | None,
) -> tuple[Night, list[Point]]:
    """One night from *start* (noon by the sun), and the comet's way across its dark part."""
    rotation = sky.precession(start)
    path: list[Point] = []
    best: tuple[float, dict] | None = None
    for i in range(24 * 60 // sky.STEP_MINUTES + 1):
        when = start + i * _STEP
        if when < now - _STEP:
            continue
        lst = lmst(when, lon) % 360.0
        sun = sky.sun(when)
        sun_alt, sun_az = sky.altaz(*sun, lat, lst)
        if sun_alt > DARK_SUN_ALT:
            continue
        p = position(c, when)
        alt, az = sky.altaz(*sky.of_date(p.ra, p.dec, rotation), lat, lst)
        if alt < 0.0:
            continue
        path.append(Point(time=when, alt=round(alt, 1), az=round(az, 1)))
        if alt < MIN_ALT:
            continue
        moon = sky.moon(when)
        moon_alt, _ = sky.altaz(moon[0], moon[1], lat, lst)
        phase = 180.0 - sky.separation(*sun, moon[0], moon[1])
        # The limit is for the zenith, through one thickness of air.
        air = limiting_magnitude._EXTINCTION * (_airmass(alt) - 1.0) + COMA_MAGNITUDES
        needed, needed_dark = (
            limiting_magnitude.limiting_magnitudes(b, sun_alt, moon_alt, phase)[2] - air
            for b in (bortle, 1.0)  # 1: no light pollution
        )
        if best is None or needed - p.magnitude > best[0]:
            covered = cloud(when, alt)
            best = (
                needed - p.magnitude,
                {
                    "best": when,
                    "alt": round(alt, 1),
                    "az": round(az, 1),
                    "sun_alt": round(sun_alt, 1),
                    "sun_az": round(sun_az, 1),
                    "magnitude": round(p.magnitude, 1),
                    "needed": round(needed, 1),
                    "needed_dark": round(needed_dark, 1),
                    "moon": round(50.0 * (1.0 + math.cos(math.radians(phase)))),
                    "moon_up": moon_alt > 0.0,
                    "cloud": None if covered is None else round(covered),
                },
            )
    date = sky.local_date(lon, start, zone)
    if best is None:
        middle = position(c, start + dt.timedelta(hours=12)).magnitude
        nothing = dict.fromkeys(
            ("best", "alt", "az", "sun_alt", "sun_az", "needed", "needed_dark")
        )
        return Night(
            date=date,
            verdict="down",
            magnitude=round(middle, 1),
            moon=None,
            moon_up=None,
            cloud=None,
            **nothing,
        ), path
    at = best[1]
    # From the numbers the page shows, so that the two never disagree.
    margin = at["needed"] - at["magnitude"]
    verdict: Verdict = (
        "eye"
        if margin >= 0.0
        else "binoculars"
        if margin >= -BINOCULAR_MAGNITUDES
        else "telescope"
    )
    return Night(date=date, verdict=verdict, **at), path


def report(
    comets: list[Comet],
    lat: float,
    lon: float,
    now: dt.datetime,
    bortle: float,
    zone: str | None,
    cloud: Callable[[dt.datetime, float], float | None] = lambda when, alt: None,
) -> list[CometReport]:
    """
    Return what each comet does at a place over the coming nights.  No I/O.

    *cloud* gives the opaque cover (percent) at a time on the way to an
    altitude (degrees), or None beyond the forecast.
    """
    first = sky.night_start(lon, sky.solar_date(lon, now))
    sun_alt = sky.altaz(*sky.sun(now), lat, lmst(now, lon) % 360.0)[0]
    if sun_alt > DARK_SUN_ALT and now - first > dt.timedelta(hours=12):
        first += dt.timedelta(days=1)  # the morning after: that night is over
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    out = []
    for c in comets:
        nights, path = [], []
        for n in range(NIGHTS):
            night, way = _night(
                c, lat, lon, first + dt.timedelta(days=n), now, bortle, cloud, zone
            )
            nights.append(night)
            if not path and night.best is not None:
                path = way
        p = position(c, now)
        out.append(
            CometReport(
                designation=c.designation,
                name=c.name,
                bright=is_bright(p),
                magnitude=round(p.magnitude, 1),
                sun_distance=round(p.r, 2),
                earth_distance=round(p.delta, 2),
                elongation=round(p.elongation),
                perihelion=_perihelion(c, now),
                perihelion_distance=round(c.q, 2),
                nights=nights,
                path=path,
                curve=[
                    CurvePoint(
                        date=(noon + dt.timedelta(days=d)).date(),
                        magnitude=round(
                            position(c, noon + dt.timedelta(days=d)).magnitude, 1
                        ),
                    )
                    for d in range(-30, 61, 3)
                ],
            )
        )
    return out
