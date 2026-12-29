"""
Hourly outlook for the coming night at one point (dashboard only).

Everything else in the server is a nowcast.  This answers "will it be worth
going out tonight, and when?" with the same scoring path as an alert
(``AuroraChecker.assemble``: geometry, ``compute_score``, calibration), fed
with forecasts instead of current values:

* Aurora: NOAA's 3-hourly Kp forecast (``kp_outlook``) through the Kp oval
  model the backfill uses (``kp_oval.modeled_poleward_profile``).  There
  is no forecast of the OVATION grid, so this is the weakest input: a Kp
  forecast is good to about one unit, and the oval model has no local-time
  structure.  The first hour can therefore differ from the live score.
* Cloud, PWV and AOD: the hourly Open-Meteo forecast for each hour.
* Moon and darkness: ephemeris for each hour.  Terrain and Bortle: static.

Alerts do not use this.  No database, no FastAPI.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from opennight import geometry, kp_oval
from opennight.checker import AuroraChecker
from opennight.config import settings
from opennight.factors import aod as aod_module
from opennight.factors import weather as weather_module
from opennight.factors.kp import KpResult
from opennight.factors.kp_outlook import KpStep
from opennight.factors.light_pollution import LightPollutionResult
from opennight.factors.ovation import OVATIONResult
from opennight.factors.terrain import TerrainResult
from opennight.score import _darkness

_HOURS_AHEAD = 24


@dataclass
class Hour:
    time: dt.datetime  # start of the hour, UTC
    score: int
    kp: float
    aurora: int  # modelled probability visible above the horizon, percent
    cloud: int  # total cover overhead, percent
    moon: int  # altitude-gated moonlight, percent
    dark: float


def night_hours(lat: float, lon: float, now: dt.datetime) -> list[dt.datetime]:
    """
    Whole hours of the coming night, until the sun is up again.

    From now if it is dark, else from dusk.  Empty when the sun does not set in 24 h.
    """
    start = now.replace(minute=0, second=0, microsecond=0)
    hours: list[dt.datetime] = []
    for k in range(_HOURS_AHEAD + 1):
        t = start + dt.timedelta(hours=k)
        # The hour under way counts only if it is still dark: after sunrise it is
        # the end of last night.
        if _darkness(lat, lon, t) > 0.0 and (k or _darkness(lat, lon, now) > 0.0):
            hours.append(t)
        elif hours:
            break
    return hours


def kp_at(steps: list[KpStep], when: dt.datetime) -> float | None:
    """Kp of the 3-hour step containing *when* (the last one before it, past the forecast's end)."""
    past = [s for s in steps if s.time <= when]
    return past[-1].kp if past else None


def outlook(
    checker: AuroraChecker,
    lat: float,
    lon: float,
    now: dt.datetime,
    kp_steps: list[KpStep],
    weather_locs: list[dict],
    aod_loc: dict,
    terrain: TerrainResult,
    bortle: float,
) -> list[Hour]:
    """Score each hour of the coming night.  No I/O."""
    distances = geometry.sample_distances(settings.aurora_emission_km * 1000.0)
    hours: list[Hour] = []
    for t in night_hours(lat, lon, now):
        kp = kp_at(kp_steps, t)
        if kp is None:
            continue
        ovation = OVATIONResult(
            probability=0.0,
            observation_time=now,
            forecast_time=t,
            poleward_profile=kp_oval.modeled_poleward_profile(lat, lon, kp, distances),
        )
        weather = weather_module._combine(weather_locs, t)
        r = checker.assemble(
            lat,
            lon,
            t,
            ovation,
            KpResult(kp_index=kp),
            weather,
            aod_module._parse_aod(aod_loc, t),
            terrain,
            LightPollutionResult(bortle=bortle),
        )
        hours.append(
            Hour(
                time=t,
                score=int(round(r.score.visibility_score)),
                kp=round(kp, 1),
                aurora=int(round(r.ovation.visible_probability or 0.0)),
                cloud=int(round(weather.cloud_cover)),
                moon=int(round(r.moon.effective_illumination * 100)),
                dark=round(r.score.f_dark, 2),
            )
        )
    return hours
