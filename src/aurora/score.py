"""Aurora visibility scoring model: P(see) = P(present) × P(visible | present).

Seeing the aurora takes two things: the aurora has to be there, and the sky has
to let you see it.  The score keeps those apart:

    P(aurora present)     = f_ovation^w_ovation × f_kp^w_kp
    P(visible | present)  = f_dark × f_cloud^w_cloud × f_aod^w_aod × f_elev^w_elev
                            × f_moon^w_moon × f_lp^w_lp × f_pwv^w_pwv
                            × f_horiz^w_horiz
    score                 = 100 × P(aurora present) × P(visible | present)

f_ovation leads the first term: OVATION's "aurora probability" *is* the
probability that aurora is present (above the observer's poleward horizon, after
geometry.visible_aurora).  Every factor in the second term is a transmittance-
like quantity in [0, 1] conditional on the aurora being there.  The split is
exposed as ``ScoreBreakdown.p_present`` / ``p_visible`` and the factor groups as
PRESENCE_FACTORS / VISIBILITY_FACTORS.

Numerically this is still one weighted product of nine factors (the grouping
only brackets it), so log(score/100) stays linear in the log-factors and the
calibration fit (aurora.calibration) is unchanged.

f_dark is a hard gate (0 in daylight, 0–1 through twilight, 1 at night) and
is never raised to an exponent – if the sun is above the horizon the score is
always 0.

Factor derivations
------------------
f_ovation  = clip(ovation_prob / 100, 0, 1)
f_kp       = clip(0.1 + 0.9 * kp / 5, 0, 1)
               → 0.1 at Kp=0 (quiet), 1.0 at Kp≥5 (minor storm)
f_cloud    = 1 - clip(cloud_cover / 100, 0, 1)
               where cloud_cover is the *effective opaque* cover along the line
               of sight to the aurora (effective_cloud_cover / sightline_cloud_cover
               below): each of the low/mid/high layers transmits
               exp(-tau_layer * airmass) through its cloudy fraction, so f_cloud is
               the mean Beer-Lambert cloud transmission, not 1 - total cover.
f_aod      = exp(-aod * 2)       Beer-Lambert, airmass ≈ 2 at 30° elevation
f_elev     = 0.5 + 0.5*(1 - exp(-elevation_m / 1500))
               → 0.5 at sea level, asymptotic toward 1.0 above ~3 km
f_moon     = 1 - 0.8 * illumination_fraction
               → 1.0 at new moon, 0.2 at full moon
f_lp       = clip((10 - bortle) / 9, 0.05, 1.0)
               → 1.0 at Bortle 1 (darkest), 0.11 at Bortle 9 (city centre)
f_pwv      = exp(-pwv_mm / 40)   40 mm PWV ~ very humid tropical atmosphere
f_horiz    = clip(1 - horizon_deg / 20, 0, 1)
               → 1.0 flat terrain, 0.0 at ≥20° poleward horizon.  Default weight
               0: the poleward horizon already reduces f_ovation through
               geometry.visible_aurora, so it is reported but not multiplied in.
"""

import datetime as dt
from dataclasses import dataclass

import numpy as np
from astral import Observer
from astral.sun import elevation as solar_elevation

from aurora import geometry
from aurora.config import Settings


@dataclass
class FactorBundle:
    """All raw atmospheric and geophysical inputs required to compute a score."""

    ovation_prob: float       # OVATION probability visible above the poleward horizon, 0–100
    kp_index: float           # NOAA Kp geomagnetic index, 0–9
    cloud_cover: float        # Effective opaque cloud cover on the sight line, 0–100 %
    aod: float                # Aerosol optical depth at 550 nm
    elevation_m: float        # Site elevation above MSL, metres
    moon_illumination: float  # Effective (altitude-gated) moonlight, 0–1 (0 if moon down)
    bortle: float             # Bortle class, 1 (darkest) – 9 (city centre)
    pwv_mm: float             # Precipitable water vapour, mm
    horizon_deg: float        # Mean horizon elevation angle, degrees
    lat: float
    lon: float
    when: dt.datetime         # UTC datetime (for darkness calculation)


@dataclass
class ScoreBreakdown:
    """Final score plus the intermediate [0, 1] factor values.

    Useful for SMS breakdowns and API responses.
    """

    visibility_score: float  # 0–100 – the active score (calibrated if available)
    f_dark: float
    f_ovation: float
    f_kp: float
    f_cloud: float
    f_aod: float
    f_elev: float
    f_moon: float
    f_lp: float
    f_pwv: float
    f_horiz: float

    # The two terms of P(see) = P(present) × P(visible | present); their product
    # × 100 is the weighted-product score.  p_visible includes the darkness gate.
    p_present: float = 0.0
    p_visible: float = 0.0

    # Calibration (populated by the checker when a fitted model is loaded).
    probability: float | None = None    # calibrated P(saw aurora), 0–1, before dark gate
    is_calibrated: bool = False         # True if visibility_score is 100·P·f_dark
    heuristic_score: float | None = None  # the weighted-product score, kept for reference


def _darkness(lat: float, lon: float, when: dt.datetime) -> float:
    """Return a darkness gate value in [0, 1].

    1.0 = full astronomical night (sun ≤ −18°)
    0.0 = daytime (sun ≥ 0°)
    Linear gradient through nautical/civil twilight.
    """
    observer = Observer(latitude=lat, longitude=lon)
    sun_elev = solar_elevation(observer, dateandtime=when)

    if sun_elev <= -18.0:
        return 1.0
    if sun_elev >= 0.0:
        return 0.0
    return -sun_elev / 18.0


# ── Per-factor transmittance conversions ──────────────────────────────────────
# Each maps a raw factor value to a [0, 1] transmittance.  They are exposed as
# standalone functions (not inlined in compute_score) so the calibration code can
# reuse exactly the same conversions when building the log-transmittance feature
# vector x_i = log(f_i).  See aurora.calibration and AGENTS.md (Calibration).

def f_ovation(ovation_prob: float) -> float:
    return float(np.clip(ovation_prob / 100.0, 0.0, 1.0))


def f_kp(kp_index: float) -> float:
    # 0.1 at Kp=0 (quiet), 1.0 at Kp>=5 (minor storm).
    return float(np.clip(0.1 + 0.9 * kp_index / 5.0, 0.0, 1.0))


def f_cloud(cloud_cover: float) -> float:
    # cloud_cover is the effective opaque cover (see effective_cloud_cover), so
    # this is the mean cloud transmission along the line of sight.
    return float(1.0 - np.clip(cloud_cover / 100.0, 0.0, 1.0))


# ── Cloud transmission (Beer-Lambert per layer) ───────────────────────────────
# Visible optical depth of an *overcast* layer, looking straight up.  Low and mid
# decks (stratus, stratocumulus, altostratus) are optically thick — tau of order
# 5-20 — so they block the aurora wherever they are.  High cloud in an NWP
# "cloud_cover_high" field is mostly cirrus, tau ~0.1-1: at the zenith an overcast
# cirrus deck still passes most of the light.  These are climatological typical
# values, not retrievals; they are the tunables of the cloud model.
CLOUD_LAYER_TAU: dict[str, float] = {"low": 10.0, "mid": 4.0, "high": 0.4}
# The slant path through a layer grows as 1/sin(elevation).  Capped, because the
# plane-parallel picture fails near the horizon and the poleward cloud sample is
# only ~60 km away (a 3 deg sight line crosses cirrus height much farther out).
CLOUD_MAX_AIRMASS = 4.0

# (low, mid, high, total) cloud cover in percent at one point; any may be None.
CloudLayers = tuple[float | None, float | None, float | None, float | None]


def cloud_airmass(elevation_deg: float | None) -> float:
    """Relative slant path through a cloud layer for a sight line at *elevation_deg*.

    1 at the zenith, 1/sin(elevation) below it, capped at CLOUD_MAX_AIRMASS.  An
    unknown elevation uses the low default the cloud blend uses.
    """
    theta = geometry.DEFAULT_AURORA_ELEVATION_DEG if elevation_deg is None else elevation_deg
    sin_el = np.sin(np.radians(np.clip(theta, 0.0, 90.0)))
    return float(min(CLOUD_MAX_AIRMASS, 1.0 / max(sin_el, 1.0 / CLOUD_MAX_AIRMASS)))


def effective_cloud_cover(
    low: float | None,
    mid: float | None,
    high: float | None,
    total: float | None = None,
    elevation_deg: float | None = None,
) -> float:
    """Effective *opaque* cloud cover (0–100 %) at one point, from the layer covers.

    Physics: within the cloudy fraction c_l of layer l the aurora is dimmed by
    Beer-Lambert, exp(-tau_l * m) with m the slant airmass; the clear fraction
    passes everything.  Layers are assumed to overlap randomly, so the mean
    transmission of the column is

        T = prod_l [ 1 - c_l * (1 - exp(-tau_l * m)) ]

    and the effective cover is 100 * (1 - T): the cover of a fully opaque cloud
    that would dim the aurora as much.  Low stratus counts almost in full; an
    overcast cirrus deck counts ~33 % at the zenith and ~80 % near the horizon.

    The result never exceeds *total* (the model's own overlap of the layers is
    less than random overlap).  If the layer covers are missing, *total* is used
    as before (every cloud opaque).
    """
    if low is None and mid is None and high is None:
        return float(np.clip(total or 0.0, 0.0, 100.0))
    m = cloud_airmass(elevation_deg)
    transmission = 1.0
    for name, cover in (("low", low), ("mid", mid), ("high", high)):
        c = float(np.clip((cover or 0.0) / 100.0, 0.0, 1.0))
        transmission *= 1.0 - c * (1.0 - float(np.exp(-CLOUD_LAYER_TAU[name] * m)))
    effective = 100.0 * (1.0 - transmission)
    if total is not None:
        effective = min(effective, float(np.clip(total, 0.0, 100.0)))
    return float(effective)


def sightline_cloud_cover(
    overhead: CloudLayers, poleward: CloudLayers, elevation_deg: float | None = None
) -> float:
    """Effective opaque cloud cover along the line of sight to the aurora.

    The layer transmission model is applied at the overhead point and at the
    poleward point, and the two are blended by the aurora's elevation exactly as
    before (geometry.line_of_sight_cloud).  This is the ``cloud_cover`` scoring
    input, for live checks and the backfill importer alike.
    """
    return geometry.line_of_sight_cloud(
        effective_cloud_cover(*overhead, elevation_deg=elevation_deg),
        effective_cloud_cover(*poleward, elevation_deg=elevation_deg),
        elevation_deg,
    )


def f_aod(aod: float) -> float:
    # Beer-Lambert, airmass ~ 2 at 30 deg elevation.
    return float(np.exp(-np.clip(aod, 0.0, 5.0) * 2.0))


def f_elev(elevation_m: float) -> float:
    # 0.5 at sea level, asymptotic toward 1.0 above ~3 km.
    return float(0.5 + 0.5 * (1.0 - np.exp(-max(elevation_m, 0.0) / 1500.0)))


def f_moon(moon_illumination: float) -> float:
    # 1.0 at new moon, 0.2 at full moon.
    return float(np.clip(1.0 - 0.8 * moon_illumination, 0.0, 1.0))


def f_lp(bortle: float) -> float:
    # 1.0 at Bortle 1 (darkest), 0.11 at Bortle 9 (city centre).
    return float(np.clip((10.0 - bortle) / 9.0, 0.05, 1.0))


def f_pwv(pwv_mm: float) -> float:
    # Humidity proxy (haze, thin cloud), not line absorption: water vapour is
    # nearly transparent at 557.7 nm.  1.0 for a dry column, 0.61 at 20 mm.
    return float(np.exp(-max(pwv_mm, 0.0) / 40.0))


def f_horiz(horizon_deg: float) -> float:
    return float(np.clip(1.0 - horizon_deg / 20.0, 0.0, 1.0))


# Canonical factor order.  The weight for each is settings.weight_<name>.
FACTOR_NAMES: tuple[str, ...] = (
    "ovation", "kp", "cloud", "aod", "elev", "moon", "lp", "pwv", "horiz",
)


def transmittances(bundle: FactorBundle) -> dict[str, float]:
    """Return the nine [0, 1] transmittance factors, keyed by FACTOR_NAMES."""
    return {
        "ovation": f_ovation(bundle.ovation_prob),
        "kp": f_kp(bundle.kp_index),
        "cloud": f_cloud(bundle.cloud_cover),
        "aod": f_aod(bundle.aod),
        "elev": f_elev(bundle.elevation_m),
        "moon": f_moon(bundle.moon_illumination),
        "lp": f_lp(bundle.bortle),
        "pwv": f_pwv(bundle.pwv_mm),
        "horiz": f_horiz(bundle.horizon_deg),
    }


# P(see) = P(aurora present) × P(visible | present).  The first group says whether
# there is aurora above the observer's horizon; the second whether a person can
# see it through the atmosphere and sky background.  Together they are exactly
# FACTOR_NAMES.  (kp sits with ovation because both measure the geomagnetic
# driver — see the double-count note in aurora.calibration.)
PRESENCE_FACTORS: tuple[str, ...] = ("ovation", "kp")

# Known double-count: factor -> the factor it largely repeats.  OVATION Prime is
# driven by the same solar-wind input that sets Kp, so f_ovation × f_kp counts the
# geomagnetic driver twice.  The hand weights keep Kp at a reduced exponent
# (WEIGHT_KP = 0.5; set it to 0 to drop Kp from the heuristic).  The calibration
# fit reads this map: it holds these coefficients to the prior more loosely, never
# lets them go negative, and can drop them outright (aurora-calibrate --drop kp).
REDUNDANT_FACTORS: dict[str, str] = {"kp": "ovation"}
VISIBILITY_FACTORS: tuple[str, ...] = tuple(
    n for n in FACTOR_NAMES if n not in PRESENCE_FACTORS
)


def _weighted_product(t: dict[str, float], names: tuple[str, ...], settings: Settings) -> float:
    product = 1.0
    for name in names:
        product *= t[name] ** getattr(settings, f"weight_{name}")
    return float(product)


def p_present(t: dict[str, float], settings: Settings) -> float:
    """P(aurora present above the observer's horizon), from the transmittances *t*."""
    return _weighted_product(t, PRESENCE_FACTORS, settings)


def p_visible_given_present(t: dict[str, float], settings: Settings, f_dark: float = 1.0) -> float:
    """P(a person sees it | aurora present): darkness gate × the sky/site factors."""
    if f_dark == 0.0:
        return 0.0
    return f_dark * _weighted_product(t, VISIBILITY_FACTORS, settings)


def compute_score(bundle: FactorBundle, settings: Settings) -> ScoreBreakdown:
    """Compute the visibility score, 100 × P(present) × P(visible | present).

    Returns a ScoreBreakdown with the final score, the two conditional terms and
    all intermediate factor values so callers can explain what drove the result.
    ``f_dark`` is a hard gate: if the sun is up the score is 0 regardless of the
    other factors.
    """
    f_dark = _darkness(bundle.lat, bundle.lon, bundle.when)
    t = transmittances(bundle)

    present = p_present(t, settings)
    visible = p_visible_given_present(t, settings, f_dark)
    score = float(np.clip(present * visible * 100.0, 0.0, 100.0))

    return ScoreBreakdown(
        visibility_score=score,
        f_dark=f_dark,
        f_ovation=t["ovation"],
        f_kp=t["kp"],
        f_cloud=t["cloud"],
        f_aod=t["aod"],
        f_elev=t["elev"],
        f_moon=t["moon"],
        f_lp=t["lp"],
        f_pwv=t["pwv"],
        f_horiz=t["horiz"],
        p_present=present,
        p_visible=visible,
    )
