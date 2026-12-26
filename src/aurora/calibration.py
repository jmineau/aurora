"""
Apply a fitted calibration to a score.

The fit is a logistic regression over the log-transmittances the scorer uses
(``calibration_fit.py`` says how and why, and trains it).  This half reads the
saved result and turns a score into P(saw aurora).  It never imports the
database: every live score and the public pages go through it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from aurora.config import DATA_DIR
from aurora.score import FACTOR_NAMES, transmittances

# Transmittances of 0 would send log() to -inf; floor them.
_FLOOR = 1e-3
_CALIBRATION_PATH = DATA_DIR / "calibration.json"


@dataclass
class Calibration:
    """A fitted model: intercept + one coefficient per factor, plus provenance."""

    intercept: float
    coefficients: dict[str, float]  # factor name -> β_i
    prior: dict[str, float]  # factor name -> hand weight used as prior mean
    l2: float
    n_samples: int
    n_positive: int
    metrics: dict = field(default_factory=dict)
    trained_at: str | None = None

    def to_json(self, path: Path | str = _CALIBRATION_PATH) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2))
        return path

    @classmethod
    def load(cls, path: Path | str = _CALIBRATION_PATH) -> Calibration | None:
        path = Path(path)
        if not path.exists():
            return None
        return cls(**json.loads(path.read_text()))


def feature_vector(transmittances: dict[str, float]) -> np.ndarray:
    """Log-transmittance feature vector x_i = log(f_i), ordered by FACTOR_NAMES."""
    return np.array(
        [np.log(max(transmittances[name], _FLOOR)) for name in FACTOR_NAMES],
        dtype=float,
    )


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return np.where(z >= 0, 1.0 / (1.0 + np.exp(-z)), np.exp(z) / (1.0 + np.exp(z)))


def predict_proba(
    X: np.ndarray, intercept: float, coefficients: np.ndarray
) -> np.ndarray:
    """P(saw aurora) for each row of log-transmittance features X."""
    X = np.atleast_2d(X)
    return _sigmoid(intercept + X @ np.asarray(coefficients))


def probability_from_bundle(bundle, cal: Calibration) -> float:
    """
    Calibrated P(saw aurora) for a live FactorBundle.

    Uses the same geometry-aware transmittances the scorer computes, so the
    features match what was logged and trained on.  Ungated by darkness — the
    caller applies the darkness gate (aurora isn't visible in daylight).
    """
    x = feature_vector(transmittances(bundle))
    coef = np.array(
        [cal.coefficients.get(name, 0.0) for name in FACTOR_NAMES], dtype=float
    )
    return float(predict_proba(x, cal.intercept, coef)[0])


def apply_calibration(breakdown, bundle, cal: Calibration):
    """
    Overlay a calibrated score onto a heuristic ScoreBreakdown, in place.

    Sets the calibrated probability, keeps the original weighted-product as
    ``heuristic_score``, and replaces ``visibility_score`` with the darkness-gated
    calibrated probability on a 0–100 scale (so the alert threshold reads as a
    percent chance).  Returns the same breakdown for convenience.
    """
    p = probability_from_bundle(bundle, cal)
    breakdown.heuristic_score = breakdown.visibility_score
    breakdown.probability = p
    breakdown.is_calibrated = True
    breakdown.visibility_score = max(0.0, min(100.0, breakdown.f_dark * p * 100.0))
    return breakdown
