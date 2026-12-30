"""
Cloud layers, water vapour and terrain height over a box, from NOAA's GFS.

The dashboard map needs weather at thousands of points at once.  Open-Meteo
counts every point as a call, so its free allowance ends at a few hundred cells;
NOAA's NOMADS server gives the whole box as one file of about 1 MB (0.25°,
~28 km) without counting points.  The alerts and the point check do not use
this: they read Open-Meteo's forecast for their own coordinates (``weather.py``).

The covers are GFS's low, middle and high cloud layers and its own total, the
quantities ``score.effective_cloud_cover`` takes.  Water vapour is the whole
column in mm (kg/m²).

The filter writes plain GRIB2: a regular latitude-longitude grid, simple
packing, no bitmap.  ``decode`` reads that form only and refuses any other.

Data source (free, no key): https://nomads.ncep.noaa.gov/gribfilter.php?ds=gfs_0p25
"""

import asyncio
import datetime as dt
import logging
import math
import struct
from dataclasses import dataclass

import httpx
import numpy as np

log = logging.getLogger(__name__)

_URL = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
# (parameter category, parameter number, type of level) of each field used.
_FIELDS = {
    (6, 3, 214): "low_cloud",
    (6, 4, 224): "mid_cloud",
    (6, 5, 234): "high_cloud",
    (6, 1, 10): "cloud_cover",
    (1, 3, 200): "pwv_mm",
    (3, 5, 1): "terrain_m",
}
_QUERY = dict.fromkeys(
    (
        "var_LCDC",
        "var_MCDC",
        "var_HCDC",
        "var_TCDC",
        "var_PWAT",
        "var_HGT",
        "lev_low_cloud_layer",
        "lev_middle_cloud_layer",
        "lev_high_cloud_layer",
        "lev_entire_atmosphere",
        r"lev_entire_atmosphere_\(considered_as_a_single_layer\)",
        "lev_surface",
    ),
    "on",
)
# GFS runs every 6 h; the first hours of a run are published about 4 h after its start.
_RUN_DELAY = dt.timedelta(hours=4)
_RUN_EVERY = dt.timedelta(hours=6)
# When NOAA does not answer, keep using the last file for up to this long.
_STALE_LIMIT = dt.timedelta(hours=6)


@dataclass(frozen=True)
class GfsFields:
    """One forecast hour over a box; the fields are [lat][lon]."""

    fetched_at: dt.datetime
    lats: np.ndarray  # degrees, south to north
    lons: np.ndarray  # degrees east; may run past 360
    low_cloud: np.ndarray  # %
    mid_cloud: np.ndarray  # %
    high_cloud: np.ndarray  # %
    cloud_cover: np.ndarray  # total, %
    pwv_mm: np.ndarray
    terrain_m: np.ndarray


Box = tuple[float, float, float, float]  # lat_min, lat_max, lon_min, lon_max
_cache: tuple[Box, dt.datetime, GfsFields] | None = None  # box, valid hour, fields


def _signed(raw: bytes) -> int:
    """GRIB2 integers carry their sign in the top bit, not in two's complement."""
    top = 1 << (8 * len(raw) - 1)
    value = int.from_bytes(raw, "big")
    return top - value if value >= top else value


def _sections(message: bytes) -> dict[int, bytes]:
    """Split one GRIB2 message into its numbered sections."""
    out: dict[int, bytes] = {}
    at = 16
    while message[at : at + 4] != b"7777":
        size = int.from_bytes(message[at : at + 4], "big")
        if size < 5:
            raise ValueError("GFS file is cut short")
        out[message[at + 4]] = message[at : at + size]
        at += size
    return out


def decode(data: bytes, fetched_at: dt.datetime) -> GfsFields:
    """Read the fields of one filtered GFS file (pure).  ValueError if one is missing."""
    fields: dict[str, np.ndarray] = {}
    lats = lons = np.empty(0)
    at = 0
    while data[at : at + 4] == b"GRIB":
        size = int.from_bytes(data[at + 8 : at + 16], "big")
        if size < 16 or at + size > len(data):
            raise ValueError("GFS file is cut short")
        s = _sections(data[at : at + size])
        at += size
        grid, product, packing = s[3], s[4], s[5]
        name = _FIELDS.get((product[9], product[10], product[22]))
        if name is None or int.from_bytes(product[7:9], "big") != 0:
            continue  # template 0 is the value at the hour; the others are averages
        if (
            int.from_bytes(grid[12:14], "big") != 0  # regular latitude-longitude
            or grid[71] != 0x40  # rows from south to north
            or int.from_bytes(packing[9:11], "big") != 0  # simple packing
            or s[6][5] != 255  # no bitmap
        ):
            raise ValueError("GFS file is packed in a way this reader does not know")
        n_lon, n_lat = (int.from_bytes(grid[k : k + 4], "big") for k in (30, 34))
        lat0, lon0, d_lon, d_lat = (
            _signed(grid[k : k + 4]) / 1e6 for k in (46, 50, 63, 67)
        )
        lats = lat0 + d_lat * np.arange(n_lat)
        lons = lon0 + d_lon * np.arange(n_lon)
        # value = (reference + packed · 2^binary) / 10^decimal
        reference = struct.unpack(">f", packing[11:15])[0]
        binary, decimal = _signed(packing[15:17]), _signed(packing[17:19])
        width = packing[19]
        bits = np.unpackbits(np.frombuffer(s[7], np.uint8, offset=5))
        packed = bits[: n_lat * n_lon * width].reshape(n_lat * n_lon, width) @ (
            1 << np.arange(width)[::-1]
        )
        fields[name] = ((reference + packed * 2.0**binary) / 10.0**decimal).reshape(
            n_lat, n_lon
        )
    missing = set(_FIELDS.values()) - set(fields)
    if missing:
        raise ValueError(f"GFS file has no {', '.join(sorted(missing))}")
    return GfsFields(fetched_at=fetched_at, lats=lats, lons=lons, **fields)


async def fetch_gfs(client: httpx.AsyncClient, box: Box) -> GfsFields:
    """
    Return the current hour's forecast over *box* (one download an hour, then cached).

    Asks for the newest run that should be out, then for the one before it.
    When neither can be read, the last file is used until it is 6 h old.
    """
    global _cache
    now = dt.datetime.now(dt.UTC)
    hour = now.replace(minute=0, second=0, microsecond=0)
    if _cache and _cache[:2] == (box, hour):
        return _cache[2]
    newest = now - _RUN_DELAY
    newest = newest.replace(
        hour=newest.hour // 6 * 6, minute=0, second=0, microsecond=0
    )
    error: Exception | None = None
    for run in (newest, newest - _RUN_EVERY):
        ahead = int((hour - run).total_seconds() // 3600)
        params = _QUERY | {
            "dir": f"/gfs.{run:%Y%m%d}/{run:%H}/atmos",
            "file": f"gfs.t{run:%H}z.pgrb2.0p25.f{ahead:03d}",
            "subregion": "",
            "bottomlat": str(math.floor(box[0])),
            "toplat": str(math.ceil(box[1])),
            "leftlon": str(math.floor(box[2])),
            "rightlon": str(math.ceil(box[3])),
        }
        try:
            resp = await client.get(_URL, params=params, timeout=30.0)
            resp.raise_for_status()
            fields = await asyncio.to_thread(decode, resp.content, now)
        except (httpx.HTTPError, ValueError, LookupError, struct.error) as exc:
            error = exc
            continue
        _cache = (box, hour, fields)
        return fields
    if _cache and _cache[0] == box and now - _cache[2].fetched_at < _STALE_LIMIT:
        log.warning("GFS forecast refresh failed (%s); using the last one.", error)
        return _cache[2]
    raise error or RuntimeError("no GFS run to ask for")
