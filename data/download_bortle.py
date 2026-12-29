"""
One-time script to build the light-pollution raster (data/bortle.npy).

Source: NASA Earth at Night 2016 (Black Marble), the 0.1° grayscale image of
        annual night lights.  https://visibleearth.nasa.gov/images/144897

What matters for seeing the aurora is how bright the sky is, not how much
light leaves the ground underfoot: a dark field beside a city sits under that
city's glow.  So the image is turned into sky brightness in three steps.

1. Light leaving each cell.  The image is a picture, not a radiance product,
   so radiance is taken as (pixel / 255) ^ 1.5; times the cell's area.
2. Sky glow.  Each cell's light brightens the zenith sky of the cells around
   it in proportion to distance ^ -2.5 (Walker 1977, measured out to about
   100 km from cities), softened inside 5 km and cut off at 250 km.  One
   constant sets the scale: central Salt Lake City reads 18.0 mag/arcsec².
3. Bortle class.  The glow is added to a natural sky of 22.0 mag/arcsec² and
   the total is read against approximate zenith brightness for each class.

Limits: the exponent, the scale and the class boundaries are set by hand and
spot-checked at about twenty places in the western US, not fitted or compared
with a measured atlas; terrain does not shade the
glow; it is the brightness overhead, while the aurora is watched low toward
the pole, where a city in that direction matters more.

Output: data/bortle.npy
  dtype  : float32, Bortle class 1 (natural sky) to 9 (city centre)
  shape  : (1800, 3600)  – row 0 = 90°N, row 1799 = 90°S; col 0 = 180°W

Usage::

    cd /path/to/opennight
    python data/download_bortle.py

Requires: numpy, pillow, httpx (all in project dependencies).
"""

import io
import sys
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

# NASA Earth at Night (Black Marble) 2016 grayscale, 3600×1800 px, 0.1°/px.
# (The old NEO RenderData endpoint now returns an HTML page.)
# Catalog page: https://visibleearth.nasa.gov/images/144897
_URL = (
    "https://assets.science.nasa.gov/content/dam/science/esd/eo/images/"
    "imagerecords/144000/144897/BlackMarble_2016_01deg_gray.jpg"
)

_OUTPUT = Path(__file__).parent / "bortle.npy"

_STEP_DEG = 0.1
_CELL_KM = 11.12  # 0.1° of latitude
_GAMMA = 1.5  # pixel value -> relative radiance
_CORE_KM = 5.0  # softens the distance law inside a cell
_REACH_KM = 250.0  # no glow is counted from farther than this
_SCALE = 2263.0  # glow sum -> ratio to the natural sky (see the module docstring)

_NATURAL_SQM = 22.0  # mag/arcsec², natural moonless zenith
# Zenith brightness at which each class begins (mag/arcsec²).  Approximate: the
# Bortle scale is defined by what the eye sees, not by a meter.
_SQM = (22.0, 21.76, 21.6, 21.3, 20.8, 20.3, 19.25, 18.5, 18.0, 17.5)
_BORTLE = (1.0, 2.0, 3.0, 4.0, 4.5, 5.0, 6.0, 7.0, 8.0, 9.0)


def sky_brightness_ratio(pixels: np.ndarray) -> np.ndarray:
    """
    Return artificial / natural zenith sky brightness for each cell of the night-lights image.

    *pixels* is (n_lat, n_lon), values 0–255, row 0 at 90°N, covering the globe
    at 180 / n_lat degrees a cell.  Longitude wraps; the kernel is in km, so a
    cell's width shrinks with the cosine of its latitude.
    ``_SCALE`` and ``_CORE_KM`` are set for the 0.1° image (1800 rows): at
    another resolution the result is off by the ratio of cell areas.
    """
    n_lat, n_lon = pixels.shape
    cell_km = _CELL_KM * (180.0 / n_lat) / _STEP_DEG
    lat = 90.0 - (180.0 / n_lat) * np.arange(n_lat)
    cos = np.clip(np.cos(np.radians(lat)), 0.05, None)
    flux = (pixels.astype(np.float64) / 255.0) ** _GAMMA * cos[:, None]
    rows = int(_REACH_KM / cell_km)
    # Zero rows above and below, so a row near the edge has neighbours to add.
    flux_hat = np.pad(np.fft.rfft(flux, axis=1), ((rows, rows), (0, 0)))
    dy = cell_km * np.arange(rows + 1)[:, None]
    dj = np.minimum(np.arange(n_lon), n_lon - np.arange(n_lon))
    out = np.zeros_like(flux)
    # Only rows with light within reach: skips the oceans and the poles.
    near = np.convolve(flux.any(axis=1), np.ones(2 * rows + 1), "same") > 0
    for i in np.flatnonzero(near):
        d2 = dy**2 + (dj * cell_km * cos[i]) ** 2
        kernel = np.where(d2 <= _REACH_KM**2, (d2 + _CORE_KM**2) ** -1.25, 0.0)
        north = flux_hat[i : i + rows + 1][::-1]  # row i, then i-1, i-2, ...
        south = flux_hat[i + rows : i + 2 * rows + 1]  # row i, then i+1, i+2, ...
        both = north + south
        both[0] = north[0]  # row i itself, once
        out[i] = np.fft.irfft((both * np.fft.rfft(kernel, axis=1)).sum(axis=0), n_lon)
    return _SCALE * np.clip(out, 0.0, None)


def ratio_to_bortle(ratio: np.ndarray) -> np.ndarray:
    """Convert artificial / natural sky brightness to a Bortle class, 1.0–9.0."""
    sqm = _NATURAL_SQM - 2.5 * np.log10(1.0 + ratio)
    # np.interp wants rising x: brightness rises as the magnitude falls.
    return np.interp(-sqm, [-m for m in _SQM], _BORTLE).astype(np.float32)


def main() -> None:
    print("Downloading nighttime lights image from NASA Visible Earth…")
    print(f"  URL: {_URL}")

    try:
        with httpx.Client(follow_redirects=True, timeout=120.0) as client:
            resp = client.get(_URL)
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"Download failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if not resp.headers.get("content-type", "").startswith("image/"):
        print(
            f"Unexpected content-type {resp.headers.get('content-type')!r}; "
            "the NASA URL may have moved.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(
        f"Downloaded {len(resp.content) / 1e6:.1f} MB.  Spreading the light into sky glow…"
    )

    img = Image.open(io.BytesIO(resp.content)).convert("L")  # grayscale
    pixels = np.asarray(img, dtype=np.uint8)  # (1800, 3600)

    if pixels.shape != (1800, 3600):
        print(
            f"Unexpected image shape {pixels.shape}; expected (1800, 3600).",
            file=sys.stderr,
        )
        sys.exit(1)

    bortle_grid = ratio_to_bortle(sky_brightness_ratio(pixels))

    _OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    np.save(_OUTPUT, bortle_grid)

    print(f"Saved {_OUTPUT}  ({_OUTPUT.stat().st_size / 1e6:.1f} MB)")
    print("Bortle statistics:")
    print(
        f"  min={bortle_grid.min():.2f}  max={bortle_grid.max():.2f}  "
        f"mean={bortle_grid.mean():.2f}  median={np.median(bortle_grid):.2f}"
    )


if __name__ == "__main__":
    main()
