"""
One-time script to build the ground-elevation raster (data/elevation.npy).

Source: the Mapzen "terrarium" terrain tiles on the AWS Open Data registry
(https://registry.opendata.aws/terrain-tiles/; SRTM, GMTED2010, ETOPO1 and
others, attribution in README.md).  Zoom 4 is 16 x 16 Web Mercator tiles of
256 px: 0.088 degrees of longitude per pixel, each pixel the mean of the finer
data, which suits a 0.1 degree raster.  About 256 small PNG downloads.

Output: data/elevation.npy
  dtype  : int16, metres above sea level (sea and below-sea-level land = 0)
  shape  : (1800, 3600)  – row 0 = 90°N, row 1799 = 89.9°S; col 0 = 180°W
  A cell is centred on a multiple of 0.1°.  (A cell of data/bortle.npy begins at one.)
  Web Mercator ends at 85.05°: rows poleward of that are 0.

Usage:  uv run python data/download_elevation.py
Requires: numpy, pillow, httpx (all project dependencies).
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
_OUTPUT = Path(__file__).parent / "elevation.npy"
_ZOOM = 4
_TILE = 256
_ROWS, _COLS = 1800, 3600


def mercator_to_grid(mosaic: np.ndarray) -> np.ndarray:
    """
    Resample a whole-world Web Mercator array to the (1800, 3600) 0.1° grid.

    The array is square (row 0 = 85.05°N, col 0 = 180°W); nearest pixel.
    """
    size = mosaic.shape[0]
    lat = 90.0 - 0.1 * np.arange(_ROWS)
    lon = -180.0 + 0.1 * np.arange(_COLS)
    inside = np.abs(lat) < 85.0
    y = np.zeros(_ROWS)
    y[inside] = (1.0 - np.arcsinh(np.tan(np.radians(lat[inside]))) / np.pi) / 2.0 * size
    rows = np.clip(y.astype(int), 0, size - 1)
    cols = np.clip(((lon + 180.0) / 360.0 * size).astype(int), 0, size - 1)
    out = mosaic[np.ix_(rows, cols)]
    out[~inside] = 0
    return out


def main() -> int:
    n = 2**_ZOOM
    mosaic = np.zeros((n * _TILE, n * _TILE), dtype=np.float32)
    with httpx.Client(timeout=60.0, transport=httpx.HTTPTransport(retries=3)) as client:
        for ty in range(n):
            for tx in range(n):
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
                # Terrarium encoding: metres = R * 256 + G + B / 256 - 32768.
                metres = (
                    rgb[..., 0] * 256.0 + rgb[..., 1] + rgb[..., 2] / 256.0 - 32768.0
                )
                mosaic[ty * _TILE : (ty + 1) * _TILE, tx * _TILE : (tx + 1) * _TILE] = (
                    metres
                )
            print(f"  tile rows {ty + 1}/{n}", flush=True)
    out = np.clip(np.round(mercator_to_grid(mosaic)), 0, 9000).astype(np.int16)
    np.save(_OUTPUT, out)
    print(
        f"Wrote {_OUTPUT} ({_OUTPUT.stat().st_size / 1e6:.0f} MB); highest cell {int(out.max())} m."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
