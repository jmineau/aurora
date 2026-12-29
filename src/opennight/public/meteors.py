"""
Meteor showers at one point: how many meteors a person can expect to see.

A shower's headline number is its ZHR, the zenithal hourly rate: what an ideal
observer counts in a perfectly clear sky of limiting magnitude 6.5 with the
radiant overhead (IMO Meteor Shower Calendar).  What a person sees is less::

    rate = ZHR(t) · sin(radiant altitude) · r^(LM - 6.5) · clear-sky fraction

* ``ZHR(t)`` falls away from the peak as 10^(-B·|λ - λmax|), with λ the Sun's
  longitude (Jenniskens 1994, A&A 287, 990).  The peak is at a fixed λ, so its
  date is computed for each year and not stored.
* ``sin(radiant altitude)``: a radiant low in the sky sends most of its meteors
  below the horizon.  The radiant is taken at its position on the peak night.
* ``r^(LM - 6.5)``: r is the shower's population index, the ratio of meteor
  counts from one magnitude to the next, and LM the faintest star visible at
  the zenith.  LM comes from the brightness of the sky: the light pollution
  under the place, moonlight and twilight, added as light and turned into a
  magnitude (``limiting_magnitudes``).
* The clear-sky fraction is 1 - effective opaque cloud cover, where a forecast
  exists (``score.effective_cloud_cover``): thin cirrus only dims.

Not in the model: sporadic meteors, the radiant's daily drift, the zenith
attraction of slow meteors, haze, terrain, and the observer.  ZHR assumes an
experienced observer who watches the whole time.

Everything here is calculation: no network, no FastAPI, no database.  The
results are Pydantic models because the public API returns them as they are.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from astral import Observer
from astral.sun import elevation as solar_elevation
from astral.sun import sun_true_long
from pydantic import BaseModel

from opennight.factors.moon import fetch_moon
from opennight.public.tonight import night_hours


@dataclass(frozen=True)
class Shower:
    code: str
    name: str
    start: tuple[int, int]  # first day of activity (month, day)
    end: tuple[int, int]
    peak_lon: float  # solar longitude of the maximum, degrees, equinox J2000.0
    ra: float  # radiant at the maximum, degrees
    dec: float
    speed: int  # km/s
    r: float  # population index
    zhr: int
    parent: str
    # The activity profile as parts of the peak: (share, B rising, B falling) per
    # degree of solar longitude.  Two parts are a narrow peak on a broad background.
    profile: tuple[tuple[float, float, float], ...]
    note: str = ""
    peak_to_hour: bool = True  # False: the calendar gives the longitude to 1°, a day


# Shower facts: IMO 2026 Meteor Shower Calendar (ed. J. Rendtel), Table 5, "Working
# List of Visual Meteor Showers", https://www.imo.net/files/meteor-shower/cal2026.pdf,
# checked against Wikipedia's "List of meteor showers" (same values) and the American
# Meteor Society's calendar (same dates, but it ends the Geminids on Dec 17).  The notes
# are from the calendar's text.  Parents: Wikipedia's list (after Kronk and Jenniskens);
# the Taurids' from the calendar.
# Profiles: the B slopes of Jenniskens (1994), A&A 287, 990, as listed in the Dutch
# Meteor Society's "Datalist of Meteor Streams", scaled to the IMO peak.  That list has
# no slope for two showers: the Lyrids' is from the IMO's 32 h above half the peak, the
# Leonids' from an effective duration of 4.4 days I only saw quoted (weak).
SHOWERS = (
    Shower(
        "QUA", "Quadrantids", (12, 28), (1, 12), 283.15, 230, 49, 41, 2.1, 80,
        "(196256) 2003 EH1 (uncertain)", ((0.85, 2.5, 2.5), (0.15, 0.37, 0.45)),
        "The peak lasts only a few hours, so most places miss it.",
    ),
    Shower(
        "LYR", "Lyrids", (4, 14), (4, 30), 32.32, 271, 34, 49, 2.1, 18,
        "C/1861 G1 (Thatcher)", ((1.0, 0.46, 0.46),),
        "The time of the peak varies by a few hours from year to year. Rare outbursts reach 90.",
    ),
    Shower(
        "ETA", "Eta Aquariids", (4, 19), (5, 28), 45.5, 338, -1, 66, 2.4, 50,
        "1P/Halley", ((1.0, 0.08, 0.08),),
    ),
    Shower(
        "SDA", "Southern Delta Aquariids", (7, 12), (8, 23), 128.0, 340, -16, 41, 2.5, 25,
        "P/2008 Y12 (SOHO)", ((1.0, 0.091, 0.091),), peak_to_hour=False,
    ),
    Shower(
        "PER", "Perseids", (7, 17), (8, 24), 140.0, 48, 58, 59, 2.2, 100,
        "109P/Swift-Tuttle", ((0.75, 0.35, 0.35), (0.25, 0.05, 0.092)),
    ),
    Shower(
        "ORI", "Orionids", (10, 2), (11, 7), 208.0, 95, 16, 66, 2.5, 20,
        "1P/Halley", ((1.0, 0.12, 0.12),),
        "Some years are stronger.", peak_to_hour=False,
    ),
    Shower(
        "STA", "Southern Taurids", (9, 20), (11, 20), 223.0, 52, 15, 27, 2.3, 7,
        "2P/Encke", ((1.0, 0.026, 0.026),),
        "Few meteors, but slow, and some are very bright.", peak_to_hour=False,
    ),
    Shower(
        "NTA", "Northern Taurids", (10, 20), (12, 10), 230.0, 58, 22, 29, 2.3, 5,
        "2P/Encke", ((1.0, 0.026, 0.026),),
        "Few meteors, but slow, and some are very bright.", peak_to_hour=False,
    ),
    Shower(
        "LEO", "Leonids", (11, 6), (11, 30), 235.27, 152, 22, 71, 2.5, 15,
        "55P/Tempel-Tuttle", ((1.0, 0.2, 0.2),),
        "How fast the rate falls away from the peak is a guess here.",
    ),
    Shower(
        "GEM", "Geminids", (12, 4), (12, 20), 262.2, 112, 33, 35, 2.6, 150,
        "(3200) Phaethon", ((0.8, 0.59, 0.81), (0.2, 0.09, 0.31)),
    ),
    Shower(
        "URS", "Ursids", (12, 17), (12, 26), 270.7, 217, 76, 33, 2.8, 10,
        "8P/Tuttle", ((0.83, 0.9, 0.9), (0.17, 0.08, 0.2)),
    ),
)  # fmt: skip

DARK_SUN_ALT = -6.0  # degrees: no meteors are counted with the sun higher than this
_J2000 = 2451545.0  # Julian date of 2000-01-01 12:00
_DEG_PER_DAY = 360.0 / 365.2422  # the Sun's mean motion in longitude
_HOUR = dt.timedelta(hours=1)


def _julian_date(when: dt.datetime) -> float:
    return when.timestamp() / 86400.0 + 2440587.5


def solar_longitude(when: dt.datetime) -> float:
    """
    Return the Sun's ecliptic longitude in degrees, equinox J2000.0, as the IMO gives it.

    astral's value is for the equinox of the date; the equinox has moved 1.397°
    a century since 2000 (general precession, Meeus, Astronomical Algorithms).
    Good to about 0.01°, a quarter of an hour.
    """
    century = (_julian_date(when) - _J2000) / 36525.0
    return (sun_true_long(century) - 1.396971 * century) % 360.0


def _lon_diff(a: float, b: float) -> float:
    """Return a - b in degrees, between -180 and 180."""
    return (a - b + 180.0) % 360.0 - 180.0


def peak_time(shower: Shower, year: int) -> dt.datetime:
    """Return the moment in calendar year *year* when the Sun is at the shower's peak longitude."""
    equinox = dt.datetime(year, 3, 20, 12, tzinfo=dt.UTC)  # longitude 0, within a day
    days = shower.peak_lon / _DEG_PER_DAY
    if days > 286:  # after 31 December: this year's passage was before the equinox
        days -= 365.2422
    when = equinox + dt.timedelta(days=days)
    for _ in range(4):
        when += dt.timedelta(
            days=_lon_diff(shower.peak_lon, solar_longitude(when)) / _DEG_PER_DAY
        )
    return when


def occurrence(
    shower: Shower, now: dt.datetime
) -> tuple[dt.datetime, dt.datetime, dt.datetime]:
    """(start, peak, end) of the shower's return under way at *now*, or else the next one."""
    for year in (now.year - 1, now.year, now.year + 1):
        peak = peak_time(shower, year)
        # The activity dates are calendar days around the peak; a shower may span New Year.
        start = dt.datetime(peak.year, *shower.start, tzinfo=dt.UTC)
        if start > peak:
            start = start.replace(year=peak.year - 1)
        end = dt.datetime(peak.year, *shower.end, tzinfo=dt.UTC)
        if end < peak:
            end = end.replace(year=peak.year + 1)
        end += dt.timedelta(days=1)  # through the last day
        if end > now:
            return start, peak, end
    raise AssertionError("a shower returns every year")


def zhr_at(shower: Shower, sun_lon: float) -> float:
    """Return the shower's ZHR when the Sun is at *sun_lon* (no cut at the activity dates)."""
    d = _lon_diff(sun_lon, shower.peak_lon)
    return shower.zhr * sum(
        share * 10.0 ** (-(rise if d < 0 else fall) * abs(d))
        for share, rise, fall in shower.profile
    )


def radiant_position(
    shower: Shower, lat: float, lon: float, when: dt.datetime
) -> tuple[float, float]:
    """
    (altitude, azimuth) of the radiant in degrees; azimuth from north through east.

    Sidereal time from Meeus, Astronomical Algorithms, eq. 12.4 without its small
    terms.  No refraction and no precession since 2000: under half a degree.
    """
    gmst = 280.46061837 + 360.98564736629 * (_julian_date(when) - _J2000)
    hour_angle = math.radians(gmst + lon - shower.ra)
    phi, dec = math.radians(lat), math.radians(shower.dec)
    sin_alt = math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(
        hour_angle
    )
    azimuth = math.atan2(
        -math.cos(dec) * math.sin(hour_angle),
        math.sin(dec) * math.cos(phi)
        - math.cos(dec) * math.sin(phi) * math.cos(hour_angle),
    )
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_alt)))), math.degrees(
        azimuth
    ) % 360.0


# ── The sky: how faint a star, and so a meteor, can be seen ───────────────────

# Zenith brightness (mag/arcsec²) of each Bortle class: the table that
# data/download_bortle.py built the raster with, read the other way.
_BORTLE = (1.0, 2.0, 3.0, 4.0, 4.5, 5.0, 6.0, 7.0, 8.0, 9.0)
_SQM = (22.0, 21.76, 21.6, 21.3, 20.8, 20.3, 19.25, 18.5, 18.0, 17.5)
_NATURAL_SQM = 22.0
_EXTINCTION = 0.2  # V magnitudes per airmass: a clear sky at low elevation (assumed)
# Crumey's field factor F, as 2.5·log10(F), set so that a natural sky reaches the
# magnitude 6.5 that ZHR is defined for.  F is then 1.56; he gives 1.4 to 2.4 for people.
_FIELD = 0.383 * _NATURAL_SQM - 1.44 - 6.5


def _nanolamberts(sqm: float) -> float:
    """Surface brightness in nL from V mag/arcsec² (Garstang 1986, as used by Krisciunas & Schaefer)."""
    return 34.08 * math.exp(20.7233 - 0.92104 * sqm)


def _sqm(nanolamberts: float) -> float:
    return (20.7233 - math.log(nanolamberts / 34.08)) / 0.92104


def _moonlight(moon_alt: float, phase_angle: float) -> float:
    """
    Brightness the moon adds at the zenith, in nL.

    Krisciunas & Schaefer (1991), PASP 103, 1033, eqs. 3, 8, 9 and 21, for a
    sky position at the zenith: its distance from the moon is the moon's zenith
    distance.  *phase_angle* is 0° at full moon and 180° at new.
    """
    if moon_alt <= 0.0:
        return 0.0
    magnitude = -12.73 + 0.026 * abs(phase_angle) + 4e-9 * phase_angle**4
    illuminance = 10.0 ** (-0.4 * (magnitude + 16.57))
    rho = 90.0 - moon_alt
    scatter = 10.0**5.36 * (1.06 + math.cos(math.radians(rho)) ** 2) + 10.0 ** (
        6.15 - rho / 40.0
    )
    airmass_moon = (1.0 - 0.96 * math.sin(math.radians(rho)) ** 2) ** -0.5
    return (
        scatter
        * illuminance
        * 10.0 ** (-0.4 * _EXTINCTION * airmass_moon)
        * (1.0 - 10.0 ** (-0.4 * _EXTINCTION))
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
    """Limiting magnitude with the place's sky glow alone, with the moon added, and with twilight too."""
    site = _nanolamberts(float(np.interp(bortle, _BORTLE, _SQM)))
    moon = site + _moonlight(moon_alt, phase_angle)
    return (
        _limiting_magnitude(site),
        _limiting_magnitude(moon),
        _limiting_magnitude(moon + _twilight(sun_alt)),
    )


# ── A place ───────────────────────────────────────────────────────────────────


@dataclass
class Sky:
    """The sky over a place at one moment, whatever the shower."""

    time: dt.datetime
    sun_alt: float
    moon_alt: float
    moon_lit: float  # illuminated fraction, 0 to 1
    cloud: float | None  # effective opaque cover, percent; None without a forecast
    sun_lon: float
    lm_site: float
    lm_moon: float
    lm: float

    @property
    def dark(self) -> bool:
        return self.sun_alt <= DARK_SUN_ALT


class Look(BaseModel):
    """One shower in one hour at a place."""

    time: dt.datetime
    rate: float
    """Meteors an hour."""
    radiant_alt: float
    radiant_az: float
    """Degrees from north through east."""
    moon: int
    """Illuminated part of the moon, percent."""
    moon_up: bool
    cloud: int | None
    """Effective opaque cover, percent; None without a forecast (the rate then assumes a clear sky)."""
    factors: dict[str, float]
    """Each 0 to 1; their product times the shower's peak ZHR is the rate."""
    limit: str
    """The smallest factor."""


class ShowerReport(BaseModel):
    code: str
    name: str
    parent: str
    speed: int
    zhr: int
    r: float
    note: str
    start: dt.date
    peak: dt.datetime
    peak_to_hour: bool
    """False: the peak is known only to about a day."""
    end: dt.date
    active: bool
    peak_night: Look | None
    """The best hour within a day of the peak, from now on."""
    peak_reason: str | None
    """Why there is none: "radiant" (never rises), "daylight" (never dark enough) or "past"."""
    tonight: Look | None
    """The best hour of the coming night, while the shower is active."""


class NightHour(BaseModel):
    time: dt.datetime
    rate: float
    """All active showers together."""
    sun_alt: float
    moon_alt: float
    moon: int
    cloud: int | None
    limiting_magnitude: float
    radiant_alt: float | None
    """Of tonight's main shower."""


class Report(BaseModel):
    limiting_magnitude: float
    """With no moon and no twilight: what the light pollution here allows."""
    main: str | None
    """Code of the shower with the most meteors in tonight's best hour."""
    main_share: float
    """Its part of that hour's meteors, 0 to 1."""
    hours: list[NightHour]
    showers: list[ShowerReport]


def sky_at(
    lat: float,
    lon: float,
    when: dt.datetime,
    bortle: float,
    cloud: Callable[[dt.datetime], float | None],
) -> Sky:
    sun_alt = solar_elevation(Observer(latitude=lat, longitude=lon), dateandtime=when)
    moon = fetch_moon(when, lat, lon)
    moon_alt = moon.altitude_deg or 0.0
    # astral counts the moon's age in 28 steps: 14 is full.
    lms = limiting_magnitudes(
        bortle, sun_alt, moon_alt, abs(180.0 - moon.phase_days / 28.0 * 360.0)
    )
    return Sky(
        when, sun_alt, moon_alt, moon.illumination, cloud(when), solar_longitude(when), *lms
    )  # fmt: skip


def _percent(value: float | None) -> int | None:
    return None if value is None else int(round(value))


def look(shower: Shower, lat: float, lon: float, sky: Sky) -> Look:
    """Return what the shower gives under *sky*: the rate and what holds it down."""
    alt, az = radiant_position(shower, lat, lon, sky.time)
    factors = {
        "activity": zhr_at(shower, sky.sun_lon) / shower.zhr,
        "radiant": max(0.0, math.sin(math.radians(alt))),
        "lp": shower.r ** (sky.lm_site - 6.5),
        "moon": shower.r ** (sky.lm_moon - sky.lm_site),
        "twilight": shower.r ** (sky.lm - sky.lm_moon),
        "cloud": 1.0 - (sky.cloud or 0.0) / 100.0,
    }
    return Look(
        time=sky.time,
        rate=round(shower.zhr * math.prod(factors.values()), 1),
        radiant_alt=round(alt, 1),
        radiant_az=round(az, 1),
        moon=int(round(sky.moon_lit * 100)),
        moon_up=sky.moon_alt > 0.0,
        cloud=_percent(sky.cloud),
        factors={name: round(f, 3) for name, f in factors.items()},
        limit=min(factors, key=factors.__getitem__),
    )


def _best(looks: list[Look]) -> Look | None:
    """
    Return the hour with the highest rate; with no meteors at all, the radiant's highest.

    To rank them, hours past the end of the forecast get the average cloud of the
    hours it covers: an unknown sky must not beat a cloudy one by counting as clear.
    """
    known = [x.factors["cloud"] for x in looks if x.cloud is not None]
    assumed = sum(known) / len(known) if known else 1.0
    return max(
        looks,
        key=lambda x: (
            x.rate * (assumed if x.cloud is None else 1.0),
            x.radiant_alt,
        ),
        default=None,
    )


def report(
    lat: float,
    lon: float,
    now: dt.datetime,
    bortle: float,
    cloud: Callable[[dt.datetime], float | None] = lambda when: None,
) -> Report:
    """
    Tonight's hours and every shower's next return at a place.  No I/O.

    *cloud* gives the effective opaque cloud cover in percent at a time, or None
    where there is no forecast.
    """
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    skies: dict[dt.datetime, Sky] = {}

    def sky(when: dt.datetime) -> Sky:
        if when not in skies:
            skies[when] = sky_at(lat, lon, when, bortle, cloud)
        return skies[when]

    night = [sky(t) for t in night_hours(lat, lon, now)]
    showers: list[ShowerReport] = []
    tonight_looks: dict[str, list[Look]] = {}
    for shower in SHOWERS:
        start, peak, end = occurrence(shower, now)
        radiant_max = 90.0 - abs(lat - shower.dec)
        active = start <= now  # occurrence() never returns one that has ended
        tonight = [look(shower, lat, lon, s) for s in night if s.dark] if active else []
        tonight_looks[shower.code] = tonight

        peak_hour = peak.replace(minute=0, second=0, microsecond=0)
        around = [peak_hour + k * _HOUR for k in range(-24, 25)]
        dark = [sky(t) for t in around if t >= this_hour and sky(t).dark]
        reason = None
        if radiant_max <= 0.0:
            reason = "radiant"
        elif not dark:
            was_dark = any(sky(t).dark for t in around if t < this_hour)
            reason = "past" if was_dark else "daylight"
        showers.append(
            ShowerReport(
                code=shower.code,
                name=shower.name,
                parent=shower.parent,
                speed=shower.speed,
                zhr=shower.zhr,
                r=shower.r,
                note=shower.note,
                start=start.date(),
                peak=peak,
                peak_to_hour=shower.peak_to_hour,
                end=(end - _HOUR).date(),
                active=active,
                peak_night=None
                if reason
                else _best([look(shower, lat, lon, s) for s in dark]),
                peak_reason=reason,
                tonight=_best(tonight) if radiant_max > 0.0 else None,
            )
        )
    showers.sort(key=lambda s: s.peak)

    by_time = {
        t: round(
            sum(
                x.rate for looks in tonight_looks.values() for x in looks if x.time == t
            ),
            1,
        )
        for t in (s.time for s in night)
    }
    best_time = max(by_time, key=by_time.__getitem__, default=None)
    in_best = {
        code: sum(x.rate for x in looks if x.time == best_time)
        for code, looks in tonight_looks.items()
    }
    main = max(in_best, key=in_best.__getitem__)
    main_shower = next(s for s in SHOWERS if s.code == main)
    return Report(
        limiting_magnitude=round(
            limiting_magnitudes(bortle, -90.0, -90.0, 180.0)[0], 1
        ),
        main=main if in_best[main] > 0.0 else None,
        main_share=round(in_best[main] / (sum(in_best.values()) or 1.0), 2),
        hours=[
            NightHour(
                time=s.time,
                rate=by_time[s.time],
                sun_alt=round(s.sun_alt, 1),
                moon_alt=round(s.moon_alt, 1),
                moon=int(round(s.moon_lit * 100)),
                cloud=_percent(s.cloud),
                limiting_magnitude=round(s.lm, 1),
                radiant_alt=round(radiant_position(main_shower, lat, lon, s.time)[0], 1)
                if in_best[main] > 0.0
                else None,
            )
            for s in night
        ],
        showers=showers,
    )
