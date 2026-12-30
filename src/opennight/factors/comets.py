"""
Orbital elements of the comets, from JPL's Small-Body Database.

One request returns every comet the database holds (about 4,100): its
osculating elements and the two numbers of its total magnitude.  The elements
are heliocentric, on the ecliptic and equinox of J2000 (IAU76/80), good at the
``epoch`` they were fitted for.  JPL Horizons gives the total magnitude as

    T-mag = M1 + 5 log10(delta) + K1 log10(r)

with the distances from the Earth (delta) and the sun (r) in au.  M1 and K1 are
fitted to observations of that comet, so they hold over the distances it was
watched at and not far beyond.

Data source:
  https://ssd-api.jpl.nasa.gov/sbdb_query.api
  (fields: https://ssd-api.jpl.nasa.gov/doc/sbdb_query.html)
"""

import asyncio
from dataclasses import dataclass

import httpx

_URL = "https://ssd-api.jpl.nasa.gov/sbdb_query.api"
_FIELDS = (
    "pdes",
    "name",
    "prefix",
    "e",
    "q",
    "i",
    "om",
    "w",
    "tp",
    "epoch",
    "M1",
    "K1",
)
_PARAMS = {"fields": ",".join(_FIELDS), "sb-kind": "c", "full-prec": "true"}
_DOWNLOAD_SECONDS = 60


@dataclass(frozen=True)
class Comet:
    designation: str  # "12P", "C/2023 A3"
    name: str | None
    e: float
    q: float  # perihelion distance, au
    inc: float  # degrees, as are the next two
    node: float
    peri: float  # argument of perihelion
    tp: float  # perihelion passage, Julian day (TDB)
    epoch: float  # Julian day the elements are good at
    m1: float
    k1: float


def _parse(payload: dict) -> list[Comet]:
    """
    Read the query's answer.  A comet without M1 or K1 is left out: its brightness cannot be told.

    So are the comets JPL marks as lost or gone (prefix D).
    """
    if tuple(payload["fields"]) != _FIELDS:
        raise ValueError(f"unexpected fields: {payload['fields']}")
    comets = []
    for pdes, name, prefix, *numbers in payload["data"]:
        if prefix == "D" or any(n is None for n in numbers):
            continue
        # A numbered comet's designation is whole ("12P"); the others need the prefix.
        whole = prefix is None or " " not in pdes
        comets.append(
            Comet(
                pdes if whole else f"{prefix}/{pdes}",
                name or None,
                *map(float, numbers),
            )
        )
    if not comets:
        # An empty list would replace a good copy and hide a bright comet for a day.
        raise ValueError("no comets in the answer")
    return comets


async def fetch_comets(client: httpx.AsyncClient) -> list[Comet]:
    """Download every comet's elements.  Raises when JPL does not answer in a minute, or not as expected."""
    async with asyncio.timeout(_DOWNLOAD_SECONDS):
        resp = await client.get(_URL, params=_PARAMS, timeout=_DOWNLOAD_SECONDS)
    resp.raise_for_status()
    return _parse(resp.json())
