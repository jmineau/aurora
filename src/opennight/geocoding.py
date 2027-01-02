"""
Geocoding helper with on-disk pickle cache.

``suggest`` finds places for a name that is still being typed.  It asks Photon,
because Nominatim's usage policy forbids that use.  ``us_addresses`` finds US
street addresses at the US Census Bureau, for a person to pick from.

Accepts plain addresses, "lat,lon" strings and plus codes.
``reverse_place`` names a coordinate (for reach alerts; cached by the caller).
Nominatim results are cached to disk so repeated lookups across restarts
don't hit the API.
"""

import logging
import pickle
import re
import threading
from pathlib import Path
from typing import cast

import httpx
from geopy.extra.rate_limiter import RateLimiter
from geopy.geocoders import Nominatim
from geopy.location import Location

log = logging.getLogger(__name__)

_CACHE_FILE = Path("geocode_cache.pkl")
_cache: dict[str, tuple[float, float]] = {}
_geolocator = Nominatim(user_agent="opennight/1.0")
# Nominatim's usage policy allows one request a second, searches and reverse
# lookups together.  Every call goes through this: _nominatim(method, *args).
_nominatim = RateLimiter(
    lambda method, *args, **kwargs: method(*args, **kwargs),
    min_delay_seconds=1,
    max_retries=0,
    swallow_exceptions=False,
)
# One search at a time, so two never write the cache file together.
_search_lock = threading.Lock()


def init_cache() -> None:
    """
    Load the geocode cache from disk (call once at server startup).

    An unreadable file (a power cut during a save) is ignored: its places are
    looked up again, and the next save replaces it.
    """
    global _cache
    if _CACHE_FILE.exists():
        try:
            with _CACHE_FILE.open("rb") as fh:
                _cache = pickle.load(fh)
        except Exception as exc:  # pickle raises almost anything on a damaged file
            log.warning("Ignoring the unreadable %s: %s", _CACHE_FILE, exc)


def _save_cache() -> None:
    with _CACHE_FILE.open("wb") as fh:
        pickle.dump(_cache, fh)


def parse_latlon(text: str) -> tuple[float, float] | None:
    """Return the coordinates of a bare "lat,lon" string; None for anything else."""
    match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", text)
    return (float(match.group(1)), float(match.group(2))) if match else None


# A plus code (Open Location Code), which Google Maps shows for any spot: the
# digits, and how a short one is completed from a place nearby, are from
# https://github.com/google/open-location-code (docs/specification.md).
_PLUS_DIGITS = "23456789CFGHJMPQRVWX"
_PLUS_CODE = re.compile(
    rf"\s*((?:[{_PLUS_DIGITS}]{{2}}){{1,4}})\+([{_PLUS_DIGITS}]{{2,5}})(?:[\s,]+(\S.*?))?\s*",
    re.IGNORECASE,
)


class PlusCodeError(ValueError):
    """A plus code that cannot be read.  Its text is for the person who typed it."""


def needs_search(text: str) -> bool:
    """Whether `geocode` may ask Nominatim for *text*: not for coordinates or a full plus code."""
    plus = _PLUS_CODE.fullmatch(text)
    return parse_latlon(text) is None and not (plus and len(plus[1]) == 8)


def _plus_code_centre(digits: str) -> tuple[float, float]:
    """Return the middle of a full plus code's cell; *digits* is the code without its "+"."""
    lat, lon, size = -90.0, -180.0, 400.0
    for i in range(0, 10, 2):  # five pairs: 20 degrees, 1, 0.05, 0.0025, 0.000125
        size /= 20
        lat += _PLUS_DIGITS.index(digits[i]) * size
        lon += _PLUS_DIGITS.index(digits[i + 1]) * size
    high = wide = size
    for digit in digits[10:]:  # then each digit is one cell of 5 rows by 4 columns
        high, wide = high / 5, wide / 4
        row, column = divmod(_PLUS_DIGITS.index(digit), 4)
        lat, lon = lat + row * high, lon + column * wide
    return lat + high / 2, lon + wide / 2


def _from_plus_code(start: str, end: str, near: str | None) -> tuple[float, float]:
    """Coordinates of the plus code *start*+*end*; a short one is the one nearest the place *near*."""
    missing = 8 - len(start)
    if missing and not near:
        raise PlusCodeError(
            "A short plus code needs its town after it, as in W7CR+22 Snowville, Utah."
        )
    if not missing:
        lat, lon = _plus_code_centre(start + end)
    else:
        assert near is not None
        town_lat, town_lon = geocode(near)
        # The digits left out are the town's own; the area they choose among
        # is this many degrees on a side.
        area = 20.0 ** (2 - missing // 2)
        first, south, west, size = (
            "",
            min(town_lat, 89.9999) + 90,
            town_lon + 180,
            400.0,
        )
        for _ in range(missing // 2):
            size /= 20
            first += _PLUS_DIGITS[int(south // size)] + _PLUS_DIGITS[int(west // size)]
            south, west = south % size, west % size
        lat, lon = _plus_code_centre(first + start + end)
        # The town may be just across the edge of its area: then the code of
        # that name in the next area is the nearer one, and the one meant.
        if lat - town_lat > area / 2 and lat - area >= -90:
            lat -= area
        elif town_lat - lat > area / 2 and lat + area <= 90:
            lat += area
        if lon - town_lon > area / 2:
            lon -= area
        elif town_lon - lon > area / 2:
            lon += area
        # A town across the 180 degree line from its spot.
        lon = lon - 360 if lon >= 180 else lon + 360 if lon < -180 else lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise PlusCodeError("That plus code is not a spot on the globe.")
    return lat, lon


def geocode(address: str) -> tuple[float, float]:
    """
    Resolve *address* to (lat, lon).

    Accepts:
      - "lat,lon" strings          e.g. "64.2,-21.9"
      - Plus codes                 e.g. "93PJR7QM+4C", or a short one with its
        town, "R7QM+4C Fairbanks, AK": the middle of the code's cell
      - Plain addresses            e.g. "Fairbanks, AK"

    Raises ValueError if the address cannot be geocoded or is off the globe.
    """
    # Bare "lat,lon" string – no API call needed.
    bare = parse_latlon(address)
    if bare:
        lat, lon = bare
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(
                f"Not a latitude (-90 to 90) and a longitude (-180 to 180): {address!r}"
            )
        return bare

    plus = _PLUS_CODE.fullmatch(address)
    if plus:
        return _from_plus_code(plus[1].upper(), plus[2].upper(), plus[3])

    if address in _cache:
        return _cache[address]

    with _search_lock:
        if address in _cache:  # found while this call waited
            return _cache[address]
        location = cast("Location | None", _nominatim(_geolocator.geocode, address))
        if location is None:
            raise ValueError(f"Could not geocode address: {address!r}")

        coords: tuple[float, float] = (location.latitude, location.longitude)
        _cache[address] = coords
        _save_cache()
        return coords


# komoot's free search-as-you-type service on OpenStreetMap data: "please be
# fair", no promise that it is up.  Only the kinds of place someone watches the
# sky from; a county's name is mostly also a town's.
_PHOTON_URL = "https://photon.komoot.io/api/"
_PHOTON_TAGS = [
    "place",
    "!place:county",
    "natural",
    "boundary:national_park",
    "boundary:protected_area",
    "leisure:nature_reserve",
    "leisure:park",
    "tourism:camp_site",
]


async def suggest(text: str) -> list[tuple[str, float, float]]:
    """Up to 5 places whose name starts like *text*: (label, lat, lon).  Raises httpx.HTTPError."""
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get(
            _PHOTON_URL,
            params={"q": text, "limit": 10, "lang": "en", "osm_tag": _PHOTON_TAGS},
            headers={"User-Agent": "opennight/1.0"},
        )
        r.raise_for_status()
    found: dict[str, tuple[float, float]] = {}
    counties: dict[str, str | None] = {}
    for feature in r.json()["features"]:
        about = feature["properties"]
        name, county = about.get("name"), about.get("county")
        region = [about.get("state"), about.get("country")]
        lon, lat = feature["geometry"]["coordinates"]
        if not name:
            continue
        label = ", ".join(dict.fromkeys(p for p in (name, *region) if p))
        first = counties.setdefault(label, county)
        # The same name twice in a state: another county's is another town, else the first stands.
        if first and county and county != first:
            label = ", ".join(p for p in (name, county, *region) if p)
        found.setdefault(label, (lat, lon))
    return [(label, *at) for label, at in found.items()][:5]


# The US Census Bureau's address search: free, no key, and it has house numbers on
# US roads that OpenStreetMap has without any.
_CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
# Rural numbers can begin with a letter, as in N5000 or W204N11912.
_HOUSE_NUMBER = re.compile(r"[NSEW]?\d[\w-]*\s+\S", re.IGNORECASE)


async def us_addresses(text: str) -> list[tuple[str, float, float]]:
    """
    Up to 5 US street addresses like *text*: (label, lat, lon).  Raises httpx.HTTPError.

    The search guesses (for a street in London, Ontario it gives one in London,
    Kentucky), so a person has to pick: never take the first.  A spot is
    estimated from the range of house numbers along its stretch of road.
    """
    if not _HOUSE_NUMBER.match(text):
        return []
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get(
            _CENSUS_URL,
            params={
                "address": text,
                "benchmark": "Public_AR_Current",
                "format": "json",
            },
        )
        r.raise_for_status()
    found: dict[str, tuple[float, float]] = {}
    for match in r.json()["result"]["addressMatches"]:
        # It answers in capitals: "N5000 CO RD M, WEST SALEM, WI, 54669".
        label = re.sub(
            "[A-Z]{3,}", lambda m: m[0].capitalize(), match["matchedAddress"]
        )
        at = match["coordinates"]
        found.setdefault(label, (float(at["y"]), float(at["x"])))
    return [(label, *at) for label, at in found.items()][:5]


_PLACE_KEYS = ("city", "town", "village", "hamlet", "municipality", "county")


def reverse_place(lat: float, lon: float) -> str | None:
    """
    Return a short place name for a coordinate, e.g. "Logan UT"; None if unknown.

    The town-level place containing the point (Nominatim zoom 10) plus the
    region code where OpenStreetMap has one ("US-UT" -> "UT").  One network
    call; not cached here (reach.py stores it on the ReachSite row).
    """
    location = cast(
        "Location | None",
        _nominatim(
            _geolocator.reverse,
            (lat, lon),
            zoom=10,
            language="en",
            addressdetails=True,
        ),
    )
    if location is None:
        return None
    address = location.raw.get("address", {})
    place = next((address[k] for k in _PLACE_KEYS if address.get(k)), None)
    if not place:
        return None
    region = (address.get("ISO3166-2-lvl4") or "").rpartition("-")[2]
    return f"{place} {region}".strip()
