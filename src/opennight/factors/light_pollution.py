"""
Light pollution lookup from a pre-processed Bortle-class raster.

The raster is stored as a numpy array at data/bortle.npy (generated once by
data/download_bortle.py).  Grid resolution is 0.1° with shape (1800, 3600)
covering latitudes −90 to +90 and longitudes −180 to +180.  It is sky glow, a
smooth field, so a place reads it between the centres of the cells around it.

If the file is missing (e.g. before the download script has been run) the
module returns a conservative default of Bortle 4 (rural/suburban sky) with
a warning, so the server can still start and operate.

Bortle scale reference:
  1  – Truly dark sky (zodiacal light visible)
  4  – Rural/suburban transition
  7  – Suburban sky
  9  – Inner-city sky
"""

import logging
from dataclasses import dataclass

import numpy as np

from opennight.config import DATA_DIR
from opennight.geometry import scalar

log = logging.getLogger(__name__)

_RASTER_PATH = DATA_DIR / "bortle.npy"
_BORTLE_DEFAULT = 4.0  # fallback when raster is unavailable
_grid: np.ndarray | None = None
_warned = False  # the missing-raster warning is logged once, not per lookup


def _load_grid() -> np.ndarray | None:
    """Load the Bortle raster on first use; return None if file is missing."""
    global _grid, _warned
    if _grid is not None:
        return _grid
    if not _RASTER_PATH.exists():
        if not _warned:
            _warned = True
            log.warning(
                "Bortle raster not found at %s – run data/download_bortle.py to "
                "generate it.  Using default Bortle %.0f.",
                _RASTER_PATH,
                _BORTLE_DEFAULT,
            )
        return None
    _grid = np.load(_RASTER_PATH)
    return _grid


@dataclass
class LightPollutionResult:
    bortle: float  # Bortle class at the site, 1–9


def fetch_light_pollution(lat: float, lon: float) -> LightPollutionResult:
    """
    Return the Bortle class at (lat, lon), interpolated from the pre-built raster.

    Grid layout (matches download_bortle.py output): the pixels of NASA's image.
      axis 0 – latitude  row 0 from 90°N to 89.9°N, row 1799 ends at 90°S
      axis 1 – longitude column 0 from 180°W to 179.9°W, column 3599 ends at 180°E
    So a cell begins at a multiple of 0.1° and is centred half a cell on, unlike
    the elevation and horizon rasters, whose cells are centred on the multiples.
    """
    grid = _load_grid()
    if grid is None:
        return LightPollutionResult(bortle=_BORTLE_DEFAULT)

    # Between the centres of the four cells around the place, by distance.  A
    # place on a 0.1° node, which is all the public pages ask for (they round
    # the place), gets the mean of the four cells that touch it.  Arrays of
    # places work too (the map).  Longitude wraps; a pole repeats its last row.
    rows, cols = grid.shape
    y = np.clip((90.0 - lat) / 0.1 - 0.5, 0, rows - 1)
    x = (lon + 180.0) / 0.1 - 0.5
    north, west = np.floor(y).astype(int), np.floor(x).astype(int)
    south, east = np.minimum(north + 1, rows - 1), (west + 1) % cols
    down, right = y - north, x - west
    west = west % cols
    value = (
        grid[north, west] * (1 - down) * (1 - right)
        + grid[north, east] * (1 - down) * right
        + grid[south, west] * down * (1 - right)
        + grid[south, east] * down * right
    )
    bortle = scalar(np.clip(value, 1.0, 9.0))
    return LightPollutionResult(bortle=bortle)
