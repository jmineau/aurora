"""
The solar wind of the last hours, and NOAA's geomagnetic storm watch.

Display-only, like ``kp_outlook``: OVATION is driven by this same solar wind, so
putting it in the score would count it twice.

The wind is measured about 1.5 million km toward the sun, so it reaches the Earth
half an hour to over an hour later.  NOAA marks the rows of the spacecraft it uses as
``active``; the others in the file are its backups.  Speed and density can be
missing while the field is not (the particle instruments suffer most in a storm).
The power file starts anew at 00 UTC, so the hours before are kept from the last
copy, which ``refresh_job`` renews just before midnight.

Data sources:
  https://services.swpc.noaa.gov/json/rtsw/rtsw_mag_1m.json
  https://services.swpc.noaa.gov/json/rtsw/rtsw_wind_1m.json
  https://services.swpc.noaa.gov/text/aurora-nowcast-hemi-power.txt
  https://services.swpc.noaa.gov/products/alerts.json
"""

import asyncio
import datetime as dt
import json
import logging
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, replace

import httpx

log = logging.getLogger(__name__)

_SWPC = "https://services.swpc.noaa.gov"
_WIND_URLS = (
    f"{_SWPC}/json/rtsw/rtsw_mag_1m.json",
    f"{_SWPC}/json/rtsw/rtsw_wind_1m.json",
    f"{_SWPC}/text/aurora-nowcast-hemi-power.txt",
)
_WATCH_URL = f"{_SWPC}/products/alerts.json"
_CACHE_TTL_SECONDS = 5 * 60
_HISTORY = dt.timedelta(hours=6)
_STEP_MIN = 5  # the power file's own step; the field and the wind are averaged to it
# A feed that stopped, or refreshes that keep failing: "now" must not be older.
_STALE_LIMIT_SECONDS = 30 * 60
_RETRY_AFTER_SECONDS = 60  # after a failed refresh, with a copy to go on with
_RETRY_FIRST_SECONDS = 5  # and with none: every caller fails meanwhile
# For the whole download: httpx's own limit is per read, and the lock is held.
_DOWNLOAD_SECONDS = 30
_lock = asyncio.Lock()
_watch_lock = asyncio.Lock()


@dataclass(frozen=True)
class WindStep:
    time: dt.datetime  # start of the 5 minutes, UTC
    bz: float | None  # north-south field (GSM), nT; negative is south
    speed: float | None  # km/s
    density: float | None  # protons per cm3
    power: float | None  # OVATION's northern hemispheric power, GW
    power_south: float | None  # and the southern


@dataclass(frozen=True)
class StormWatch:
    level: int  # NOAA's G scale, 1 to 5: the highest of the days left
    start: dt.datetime  # 00 UTC of the first storm day that is not over
    end: dt.datetime  # 24 UTC of the last one


_cache: tuple[list[WindStep], dt.datetime] | None = None  # (steps, ask again at)
_retry_at: dt.datetime | None = None  # after a failure with no copy to keep
# (the watch's storm days or none, ask again at)
_watch_cache: tuple[list[tuple[dt.date, int]], dt.datetime] | None = None
_watch_retry_at: dt.datetime | None = None


def _parse_wind(mag: bytes, wind: bytes, power: str) -> list[WindStep]:
    """Average the last hours to 5-minute steps; a step without a value has None for it."""
    values: dict[dt.datetime, dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )

    def add(stamp: str, name: str, value: float) -> None:
        # The feeds' times are UTC without saying so.
        time = dt.datetime.fromisoformat(stamp).replace(tzinfo=dt.UTC)
        minute = time.minute - time.minute % _STEP_MIN
        values[time.replace(minute=minute, second=0)][name].append(value)

    for feed, columns in (
        (mag, {"bz_gsm": "bz"}),
        (wind, {"proton_speed": "speed", "proton_density": "density"}),
    ):
        for row in json.loads(feed):
            if row["active"]:
                for column, name in columns.items():
                    value = row[column]
                    # Missing is null; the guard is for a fill value such as -9999.9.
                    if value is not None and value > (-200 if name == "bz" else 0):
                        add(row["time_tag"], name, float(value))
    # "2026-12-31_06:10    2026-12-31_06:57      16      15": observed, valid, north, south
    for line in power.splitlines():
        if line[:1].isdigit():
            observed, _, north, south = line.split()
            for name, gw in (("power", north), ("power_south", south)):
                if gw[0].isdigit():  # "n/a" is missing data
                    add(observed.replace("_", "T"), name, float(gw))

    newest = max((t for t, v in values.items() if "bz" in v), default=None)
    if newest is None:
        raise ValueError("no magnetic field in the SWPC solar wind feed")

    def mean(time: dt.datetime, name: str) -> float | None:
        found = values[time].get(name)
        return round(statistics.fmean(found), 1) if found else None

    return [
        WindStep(
            time=t,
            bz=mean(t, "bz"),
            speed=mean(t, "speed"),
            density=mean(t, "density"),
            power=mean(t, "power"),
            power_south=mean(t, "power_south"),
        )
        for t in sorted(values)
        if newest - _HISTORY <= t <= newest
    ]


def _keep_power(steps: list[WindStep], held: list[WindStep]) -> list[WindStep]:
    """Give a step without the aurora's power the one of the copy held before."""
    before = {s.time: s for s in held}
    return [
        replace(
            s,
            power=old.power if s.power is None else s.power,
            power_south=old.power_south if s.power_south is None else s.power_south,
        )
        if (old := before.get(s.time))
        else s
        for s in steps
    ]


async def refresh_job() -> None:
    """
    Read the solar wind before NOAA's power file starts anew (the server's job, 23:53 and 23:58 UTC).

    shortcut: the copy is in memory; a restart after 00 UTC shows the power since 00 UTC only.
    """
    global _cache
    if _cache is not None:
        _cache = (_cache[0], dt.datetime.now(dt.UTC))
    try:
        async with httpx.AsyncClient() as client:
            await fetch_solar_wind(client)
    except Exception as exc:
        log.warning("The solar wind was not read before midnight UTC: %r", exc)


async def fetch_solar_wind(client: httpx.AsyncClient) -> list[WindStep]:
    """Return the solar wind of the last 6 hours (cached 5 min; an error once it ends 30 min ago)."""
    global _cache, _retry_at
    async with _lock:
        now = dt.datetime.now(dt.UTC)
        if _cache is None and _retry_at is not None and now < _retry_at:
            raise RuntimeError("No solar wind yet: NOAA did not answer.")
        if _cache is None or now >= _cache[1]:
            try:
                async with asyncio.timeout(_DOWNLOAD_SECONDS):
                    answers = []
                    for url in _WIND_URLS:
                        resp = await client.get(url, timeout=20.0)
                        resp.raise_for_status()
                        answers.append(resp)
                mag, wind, power = answers
                # 5 MB of JSON: a fifth of a second on a Raspberry Pi.
                steps = await asyncio.to_thread(
                    _parse_wind, mag.content, wind.content, power.text
                )
                if _cache is not None:
                    steps = _keep_power(steps, _cache[0])
                _cache = (steps, now + dt.timedelta(seconds=_CACHE_TTL_SECONDS))
            except (
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                LookupError,
                TypeError,
            ) as exc:
                after = dt.datetime.now(dt.UTC)
                if _cache is None:
                    _retry_at = after + dt.timedelta(seconds=_RETRY_FIRST_SECONDS)
                    raise
                _cache = (
                    _cache[0],
                    after + dt.timedelta(seconds=_RETRY_AFTER_SECONDS),
                )
                log.warning("Solar wind refresh failed: %r", exc)
    steps = _cache[0]
    if (now - steps[-1].time).total_seconds() > _STALE_LIMIT_SECONDS:
        raise RuntimeError(
            f"The solar wind ends at {steps[-1].time:%Y-%m-%d %H:%M} UTC."
        )
    return steps


# ── The storm watch ───────────────────────────────────────────────────────────

_WATCH_TEXT = re.compile(r"^(CANCEL )?WATCH: Geomagnetic Storm", re.MULTILINE)
_WATCH_DAY = re.compile(r"\b([A-Z][a-z]{2} \d{2})\s*:\s+(?:None|G(\d))")


def _parse_watch(data: list) -> list[tuple[dt.date, int]]:
    """
    Return the storm days (UTC date, G level) of the watches in force; none without one.

    A watch lists the days after the one it is issued on, and replaces what earlier
    watches said of those days.  Today's storm, which only an earlier one lists, stays.
    A cancellation names the serial number of the watch whose days it ends.
    """

    def field(message: str, name: str) -> str:
        found = re.search(rf"^{name}: (\S+)", message, re.MULTILINE)
        if found is None:
            raise ValueError(f"no {name!r} in a SWPC storm watch")
        return found[1]

    storms: dict[dt.date, tuple[int, tuple[str, str]]] = {}  # day: level, its watch
    entries = [(dt.datetime.fromisoformat(e["issue_datetime"]), e) for e in data]
    newest = max((issued for issued, _ in entries), default=dt.datetime.min)
    for issued, entry in sorted(entries, key=lambda pair: pair[0]):
        message = entry["message"].replace("\r", "")
        kind = _WATCH_TEXT.search(message)
        # The file goes back a month; the days of a watch a week old are over.
        if kind is None or newest - issued > dt.timedelta(days=7):
            continue
        code = field(message, "Space Weather Message Code")
        if kind[1]:
            ended = (code, field(message, "Cancel Serial Number"))
            storms = {day: storm for day, storm in storms.items() if storm[1] != ended}
            continue
        listed = {}
        for day, level in _WATCH_DAY.findall(message):
            date = dt.datetime.strptime(f"{issued.year} {day}", "%Y %b %d").date()
            if date < issued.date() - dt.timedelta(days=180):  # January, from December
                date = date.replace(year=issued.year + 1)
            listed[date] = int(level or 0)
        if not listed:
            raise ValueError("no days in a SWPC storm watch")
        watch = (code, field(message, "Serial Number"))
        storms = {day: storm for day, storm in storms.items() if day < min(listed)}
        storms |= {day: (level, watch) for day, level in listed.items() if level}
    return [(day, level) for day, (level, _) in sorted(storms.items())]


async def fetch_storm_watch(client: httpx.AsyncClient) -> StormWatch | None:
    """Return NOAA's storm watch in force (cached 5 min; the last copy if NOAA fails)."""
    global _watch_cache, _watch_retry_at
    async with _watch_lock:
        now = dt.datetime.now(dt.UTC)
        if (
            _watch_cache is None
            and _watch_retry_at is not None
            and now < _watch_retry_at
        ):
            raise RuntimeError("No storm watches yet: NOAA did not answer.")
        if _watch_cache is None or now >= _watch_cache[1]:
            try:
                async with asyncio.timeout(_DOWNLOAD_SECONDS):
                    resp = await client.get(_WATCH_URL, timeout=20.0)
                resp.raise_for_status()
                _watch_cache = (
                    _parse_watch(resp.json()),
                    now + dt.timedelta(seconds=_CACHE_TTL_SECONDS),
                )
            except (
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                LookupError,
                TypeError,
            ) as exc:
                after = dt.datetime.now(dt.UTC)
                if _watch_cache is None:
                    _watch_retry_at = after + dt.timedelta(seconds=_RETRY_FIRST_SECONDS)
                    raise
                _watch_cache = (
                    _watch_cache[0],
                    after + dt.timedelta(seconds=_RETRY_AFTER_SECONDS),
                )
                log.warning("Storm watch refresh failed: %r", exc)
    left = [(day, level) for day, level in _watch_cache[0] if day >= now.date()]
    if not left:
        return None
    midnight = dt.time(tzinfo=dt.UTC)
    return StormWatch(
        level=max(level for _, level in left),
        start=dt.datetime.combine(left[0][0], midnight),
        end=dt.datetime.combine(left[-1][0], midnight) + dt.timedelta(days=1),
    )
