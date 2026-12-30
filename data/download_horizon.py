"""
One-time script to build the poleward-horizon raster (data/horizon.npy).

The horizon that matters for aurora is the terrain toward the geomagnetic pole
(factors/terrain.py): a ridge to the north hides a low display.  A full point
check asks Open-Meteo for it; the dashboard map and "best spots within 3 h"
cannot afford that per cell, so this precomputes it from a finer elevation
model, for the map box only (GRID_LAT_* / GRID_LON_* in the settings).

Source: Mapzen "terrarium" terrain tiles on the AWS Open Data registry, zoom 7
(about 1 km per pixel at mid-latitudes; ~1100 tiles, ~150 MB of RAM, a few
minutes).  Attribution in README.md.

Method, per 0.1° cell: at an 8 x 8 lattice of points in the cell, take the same
samples as terrain.fetch_terrain (2, 5, 10 and 20 km toward the geomagnetic
pole), the largest elevation angle among them, and keep the cell's median.

Output: data/horizon.npy
  dtype  : int16, tenths of a degree; -1 = outside the map box (no data)
  shape  : (1800, 3600)  – as data/elevation.npy: a cell is centred on a multiple of 0.1°

Limits: tile pixels are ~1 km means, so narrow ridges and anything closer than
~2 km are smoothed away (angles read low), and a cell's median says what is
typical there, not what one valley floor or summit sees.

Usage:  uv run python data/download_horizon.py
"""

from __future__ import annotations

import io
import math
import sys
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from opennight import geometry
from opennight.config import settings
from opennight.factors.terrain import _SAMPLE_DISTANCES_M

_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
_OUTPUT = Path(__file__).parent / "horizon.npy"
_ZOOM = 7
_TILE = 256
_ROWS, _COLS = 1800, 3600
_MARGIN_DEG = 0.5  # beyond the map box, so the 20 km sample stays inside the mosaic
_LATTICE = 8  # points per cell side
_EARTH_CIRCUMFERENCE_M = 40_075_016.686


def _mercator_xy(lat, lon, world_px: float):
    """Web Mercator pixel coordinates (x east, y south) in a world *world_px* wide."""
    x = (np.asarray(lon) + 180.0) / 360.0 * world_px
    y = (1.0 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2.0 * world_px
    return x, y


def horizon_grid(
    dem: np.ndarray,
    x0: int,
    y0: int,
    world_px: int,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
) -> np.ndarray:
    """
    Return the (1800, 3600) horizon raster (tenths of a degree, -1 = no data).

    Built from a Web Mercator elevation mosaic *dem* whose top-left pixel is
    (x0, y0) in a world *world_px* pixels wide.  Cells whose centre is inside the
    box are filled.
    """
    out = np.full((_ROWS, _COLS), -1, dtype=np.int16)
    h, w = dem.shape
    offs = (
        np.arange(_LATTICE) + 0.5
    ) / _LATTICE * 0.1 - 0.05  # lattice offsets within a cell, degrees
    cols = np.arange(_COLS)
    lon_c = -180.0 + 0.1 * cols
    use = cols[(lon_c >= lon_min) & (lon_c <= lon_max)]
    if not use.size:
        return out
    for row in range(_ROWS):
        lat_c = 90.0 - 0.1 * row
        if not lat_min <= lat_c <= lat_max:
            continue
        mpp = (
            _EARTH_CIRCUMFERENCE_M * math.cos(math.radians(lat_c)) / world_px
        )  # metres per pixel here
        bearing = np.radians(
            [geometry.geomagnetic_pole_bearing(lat_c, lo) for lo in lon_c[use]]
        )
        px, _ = _mercator_xy(
            lat_c, lon_c[use][:, None] + offs[None, :], world_px
        )  # (cells, L)
        _, py = _mercator_xy(lat_c + offs, 0.0, world_px)  # (L,)
        ix = np.clip((px - x0).astype(int), 0, w - 1)[:, None, :]  # (cells, 1, L)
        iy = np.clip((py - y0).astype(int), 0, h - 1)[None, :, None]  # (1, L, 1)
        site = dem[iy, ix]  # (cells, L, L)
        best = np.zeros(site.shape, dtype=np.float32)
        for d in _SAMPLE_DISTANCES_M:
            dx = np.round(d * np.sin(bearing) / mpp).astype(int)[:, None, None]
            dy = np.round(-d * np.cos(bearing) / mpp).astype(int)[:, None, None]
            far = dem[np.clip(iy + dy, 0, h - 1), np.clip(ix + dx, 0, w - 1)]
            best = np.maximum(best, np.degrees(np.arctan2(far - site, d)))
        out[row, use] = np.round(np.median(best.reshape(len(use), -1), axis=1) * 10.0)
    return out


def main() -> int:
    lat_min, lat_max = settings.grid_lat_min, settings.grid_lat_max
    lon_min, lon_max = settings.grid_lon_min, settings.grid_lon_max
    n = 2**_ZOOM
    world_px = n * _TILE
    (xa, xb), (yb, ya) = (
        _mercator_xy(lat, lon, world_px)[i]
        for i, (lat, lon) in enumerate(
            (
                (0.0, np.array([lon_min - _MARGIN_DEG, lon_max + _MARGIN_DEG])),
                (
                    np.array(
                        [
                            max(lat_min - _MARGIN_DEG, -85.0),
                            min(lat_max + _MARGIN_DEG, 85.0),
                        ]
                    ),
                    0.0,
                ),
            )
        )
    )
    tx0, tx1 = max(int(xa // _TILE), 0), min(int(xb // _TILE), n - 1)
    ty0, ty1 = max(int(ya // _TILE), 0), min(int(yb // _TILE), n - 1)
    total = (tx1 - tx0 + 1) * (ty1 - ty0 + 1)
    print(
        f"Map box {lat_min}..{lat_max} N, {lon_min}..{lon_max} E: {total} tiles at zoom {_ZOOM}."
    )

    dem = np.zeros(((ty1 - ty0 + 1) * _TILE, (tx1 - tx0 + 1) * _TILE), dtype=np.float32)
    with httpx.Client(timeout=60.0, transport=httpx.HTTPTransport(retries=3)) as client:
        for ty in range(ty0, ty1 + 1):
            for tx in range(tx0, tx1 + 1):
                try:
                    resp = client.get(_URL.format(z=_ZOOM, x=tx, y=ty))
                    resp.raise_for_status()
                except httpx.HTTPError as exc:
                    print(f"Download failed for tile {tx},{ty}: {exc}", file=sys.stderr)
                    return 1
                rgb = np.asarray(
                    Image.open(io.BytesIO(resp.content)).convert("RGB"),
                    dtype=np.float32,
                )
                # Terrarium encoding: metres = R * 256 + G + B / 256 - 32768.  Sea floor counts as sea level.
                metres = (
                    rgb[..., 0] * 256.0 + rgb[..., 1] + rgb[..., 2] / 256.0 - 32768.0
                )
                dem[
                    (ty - ty0) * _TILE : (ty - ty0 + 1) * _TILE,
                    (tx - tx0) * _TILE : (tx - tx0 + 1) * _TILE,
                ] = np.maximum(metres, 0.0)
            print(f"  tile rows {ty - ty0 + 1}/{ty1 - ty0 + 1}", flush=True)

    out = horizon_grid(
        dem, tx0 * _TILE, ty0 * _TILE, world_px, lat_min, lat_max, lon_min, lon_max
    )
    np.save(_OUTPUT, out)
    filled = out[out >= 0]
    print(
        f"Wrote {_OUTPUT}: {filled.size} cells, median {np.median(filled) / 10:.1f} deg, "
        f"highest {filled.max() / 10:.1f} deg."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
