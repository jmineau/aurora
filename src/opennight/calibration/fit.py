"""
Calibrate the visibility model against ground-truth observations.

The hand-tuned scorer is, in log space, a linear model:

    log(score / 100) = log(f_dark) + Σ_i w_i · log(f_i)

so the weights ``w_i`` are the coefficients of a linear model over the
log-transmittances ``x_i = log(f_i)``.  This module fits those coefficients to
real labels instead of setting them by hand, by MAP logistic regression:

    P(saw aurora) = sigmoid( β₀ + Σ_i β_i · x_i )

with a Gaussian prior centred on the current hand weights.  With zero labels the
fit returns the hand weights exactly; as labels accumulate it moves off the prior
only where the data supports it.  Because ``x_i`` are the same log-transmittances
the scorer uses, each fitted ``β_i`` is directly comparable to the hand weight
``w_i`` — the model structure is preserved, only the numbers are learned.

The confusion-matrix framing (TP/FP/FN/TN) is just the joint distribution of
(did we alert, did they see it); here we model the more informative quantity —
P(saw | conditions) — and let the alert threshold be chosen on that probability.

Kp / OVATION double-count
-------------------------
Kp and OVATION measure the same geomagnetic driver (``score.REDUNDANT_FACTORS``),
so their features are strongly correlated and the product counts the driver
twice.  The fit handles that in three ways:

* **Looser prior on Kp.**  Its Gaussian prior is still centred on the hand weight
  (so zero labels still return the hand model exactly) but is
  ``_REDUNDANT_L2_SCALE`` times weaker, so when the data say OVATION already
  explains the sightings, Kp's coefficient is the one that gives way.
* **Kp cannot go negative.**  With collinear features an unconstrained fit can
  park a large positive weight on one and a negative weight on the other; "more
  geomagnetic activity makes aurora less likely" is never physical, so β_kp is
  bounded at 0 — where Kp is simply out of the model.
* **Explicit drop.**  ``calibrate(db, drop=("kp",))`` / ``opennight calibrate --drop
  kp`` fixes the coefficient at 0 and fits the rest.  Compare the cross-validated
  Brier score with and without to decide.

This module is pure/offline: assembly reads the DB, everything else is numpy +
scipy.  Run ``opennight calibrate`` to fit and inspect a report; the checker loads
the result (``calibration.apply_calibration``).
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys

import numpy as np
from scipy.optimize import minimize
from scipy.stats import rankdata
from sqlalchemy.orm import Session

from opennight.calibration.model import (
    Calibration,
    _sigmoid,
    feature_vector,
    predict_proba,
)
from opennight.config import Settings, settings
from opennight.db import AlertLog, Observation
from opennight.score import (
    FACTOR_NAMES,
    REDUNDANT_FACTORS,
    f_aod,
    f_cloud,
    f_elev,
    f_horiz,
    f_kp,
    f_lp,
    f_moon,
    f_ovation,
    f_pwv,
)

# Weak ridge on the intercept so it stays finite under separable data.
_INTERCEPT_L2 = 1e-2
_DEFAULT_L2 = 1.0
# Prior strength multiplier for factors that repeat another (Kp vs OVATION): a
# 4x weaker pull to the hand weight, i.e. a prior standard deviation 2x wider.
_REDUNDANT_L2_SCALE = 0.25
# Sightings and blank nights each needed before a fit replaces the hand weights.
# With one kind only, the intercept runs off and every night scores near 0 or 100.
MIN_PER_KIND = 10


# ── Feature construction ──────────────────────────────────────────────────────


def _impute(fn, value: float | None) -> float:
    """
    Transmittance for a raw factor, or a neutral 1.0 when it's missing.

    Only old snapshots miss any (the first importer stored no OVATION or Kp).  A
    transmittance of 1.0 sets x_i = log(1) = 0 so the missing factor contributes
    nothing to the linear predictor, without leaking the label.
    """
    return fn(value) if value is not None else 1.0


def _raw_transmittances(row: AlertLog) -> dict[str, float]:
    """
    Return the nine [0, 1] transmittances for a logged snapshot (same math as scoring).

    Missing factors (NULL on some old rows) are imputed to a neutral 1.0.
    """
    return {
        "ovation": _impute(f_ovation, row.ovation_prob),
        "kp": _impute(f_kp, row.kp_index),
        "cloud": _impute(f_cloud, row.cloud_cover),
        "aod": _impute(f_aod, row.aod),
        "elev": _impute(f_elev, row.elevation_m),
        "moon": _impute(f_moon, row.moon_illumination),
        "lp": _impute(f_lp, row.bortle),
        "pwv": _impute(f_pwv, row.pwv_mm),
        "horiz": _impute(f_horiz, row.horizon_deg),
    }


def features_from_snapshot(row: AlertLog) -> np.ndarray:
    """Feature vector for a logged snapshot (same conversions the scorer uses)."""
    return feature_vector(_raw_transmittances(row))


def hand_weight_prior(cfg: Settings = settings) -> np.ndarray:
    """Return the current hand-tuned weights, ordered by FACTOR_NAMES — the prior mean."""
    return np.array(
        [getattr(cfg, f"weight_{name}") for name in FACTOR_NAMES], dtype=float
    )


def assemble_dataset(db: Session) -> tuple[np.ndarray, np.ndarray]:
    """
    Build (X, y) from observations that are linked to a feature snapshot.

    Only observations with a linked ``AlertLog`` contribute (they are the ones
    that carry a factor vector).  y = 1 if the aurora was seen.

    Alerts sent because someone nearby saw it are left out: they pick low scores
    out of the nights when there was something to see, which the logged factors
    do not say, and would raise the chance of every low score.
    """
    rows = (
        db.query(Observation, AlertLog)
        .join(AlertLog, Observation.alert_log_id == AlertLog.id)
        .filter(AlertLog.seen_km.is_(None))
        .all()
    )
    if not rows:
        return np.empty((0, len(FACTOR_NAMES))), np.empty((0,))
    X = np.vstack([features_from_snapshot(alert) for _, alert in rows])
    y = np.array([1.0 if obs.saw_aurora else 0.0 for obs, _ in rows])
    return X, y


# ── Fit ───────────────────────────────────────────────────────────────────────


def prior_strength(l2: float = _DEFAULT_L2) -> np.ndarray:
    """
    Per-factor prior precision, ordered by FACTOR_NAMES.

    ``l2`` for every factor except the redundant ones (Kp), which get
    ``l2 * _REDUNDANT_L2_SCALE`` so the data can move them off the hand weight
    more easily.  The prior *mean* is untouched, so zero labels still return the
    hand weights.
    """
    return np.array(
        [
            l2 * (_REDUNDANT_L2_SCALE if name in REDUNDANT_FACTORS else 1.0)
            for name in FACTOR_NAMES
        ],
        dtype=float,
    )


def coefficient_bounds(
    drop: tuple[str, ...] = (),
) -> list[tuple[float | None, float | None]]:
    """L-BFGS-B bounds per factor: dropped → fixed at 0; redundant → β ≥ 0."""
    unknown = set(drop) - set(FACTOR_NAMES)
    if unknown:
        raise ValueError(f"cannot drop unknown factor(s): {sorted(unknown)}")
    bounds: list[tuple[float | None, float | None]] = []
    for name in FACTOR_NAMES:
        if name in drop:
            bounds.append((0.0, 0.0))
        elif name in REDUNDANT_FACTORS:
            bounds.append((0.0, None))
        else:
            bounds.append((None, None))
    return bounds


def fit(
    X: np.ndarray,
    y: np.ndarray,
    *,
    prior: np.ndarray,
    l2: float | np.ndarray = _DEFAULT_L2,
    bounds: list[tuple[float | None, float | None]] | None = None,
) -> tuple[float, np.ndarray]:
    """
    MAP logistic regression with a Gaussian prior centred on *prior*.

    Minimises  −loglik + ½·Σ_i l2_i·(β_i − prior_i)²  (+ a weak ridge on the
    intercept).  *l2* is one precision for all coefficients or one per
    coefficient (see ``prior_strength``).  *bounds* optionally boxes each
    coefficient (see ``coefficient_bounds``).  With no data the minimiser sits
    exactly at (0, prior) — clipped into *bounds*, which only matters for a
    factor that was explicitly dropped.  Returns (β₀, β).
    """
    n, p = X.shape
    lam = np.broadcast_to(np.asarray(l2, dtype=float), (p,))
    b0_prior = float(np.log((y.mean() + 1e-6) / (1 - y.mean() + 1e-6))) if n else 0.0

    def objective(theta: np.ndarray) -> tuple[float, np.ndarray]:
        b0, b = theta[0], theta[1:]
        z = b0 + X @ b if n else np.zeros(0)
        pr = _sigmoid(z)
        # Negative log-likelihood (0 when there is no data).
        eps = 1e-12
        nll = (
            -np.sum(y * np.log(pr + eps) + (1 - y) * np.log(1 - pr + eps)) if n else 0.0
        )
        # Gaussian priors: slopes toward `prior`, intercept toward base-rate logit.
        reg = (
            0.5 * np.sum(lam * (b - prior) ** 2)
            + 0.5 * _INTERCEPT_L2 * (b0 - b0_prior) ** 2
        )
        loss = nll + reg

        resid = (pr - y) if n else np.zeros(0)
        grad_b0 = (np.sum(resid) if n else 0.0) + _INTERCEPT_L2 * (b0 - b0_prior)
        grad_b = (X.T @ resid if n else np.zeros(p)) + lam * (b - prior)
        return loss, np.concatenate([[grad_b0], grad_b])

    start = np.asarray(prior, dtype=float)
    theta_bounds = None
    if bounds is not None:
        lo = np.array([-np.inf if b[0] is None else b[0] for b in bounds])
        hi = np.array([np.inf if b[1] is None else b[1] for b in bounds])
        start = np.clip(start, lo, hi)
        theta_bounds = [(None, None), *bounds]
    theta0 = np.concatenate([[b0_prior], start])
    res = minimize(objective, theta0, jac=True, method="L-BFGS-B", bounds=theta_bounds)
    return float(res.x[0]), res.x[1:]


def calibrate(
    db: Session,
    *,
    cfg: Settings = settings,
    l2: float = _DEFAULT_L2,
    drop: tuple[str, ...] = (),
) -> Calibration:
    """
    Assemble labels, fit, evaluate, and return a Calibration (unsaved).

    *drop* names factors to leave out of the model (coefficient fixed at 0) —
    meant for Kp, which repeats OVATION.  The default keeps every factor, with
    the hand weights as the prior mean.
    """
    X, y = assemble_dataset(db)
    prior = hand_weight_prior(cfg)
    lam = prior_strength(l2)
    bounds = coefficient_bounds(tuple(drop))
    intercept, coef = fit(X, y, prior=prior, l2=lam, bounds=bounds)

    metrics = evaluate(y, predict_proba(X, intercept, coef)) if len(y) else {}
    if len(y) >= 10:
        metrics["cv"] = cross_val_metrics(X, y, prior=prior, l2=lam, bounds=bounds)

    return Calibration(
        intercept=intercept,
        coefficients={
            name: float(c) for name, c in zip(FACTOR_NAMES, coef, strict=True)
        },
        prior={name: float(w) for name, w in zip(FACTOR_NAMES, prior, strict=True)},
        l2=l2,
        n_samples=int(len(y)),
        n_positive=int(y.sum()),
        metrics=metrics,
    )


# ── Metrics ───────────────────────────────────────────────────────────────────


def roc_auc(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    """AUC via the Mann–Whitney U statistic; a tie counts half. NaN if only one class."""
    pos = y_prob[y_true == 1]
    neg = y_prob[y_true == 0]
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    ranks = rankdata(np.concatenate([pos, neg]))
    r_pos = ranks[: len(pos)].sum()
    return float((r_pos - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


def reliability(y_true: np.ndarray, y_prob: np.ndarray, bins: int = 10) -> list[dict]:
    """Reliability-diagram data: per-bin count, mean predicted, observed frequency."""
    edges = np.linspace(0.0, 1.0, bins + 1)
    out = []
    for lo, hi in zip(edges[:-1], edges[1:], strict=True):
        mask = (y_prob >= lo) & (y_prob < hi if hi < 1.0 else y_prob <= hi)
        if not mask.any():
            continue
        out.append(
            {
                "bin": f"{lo:.1f}-{hi:.1f}",
                "count": int(mask.sum()),
                "mean_predicted": float(y_prob[mask].mean()),
                "observed_freq": float(y_true[mask].mean()),
            }
        )
    return out


def evaluate(y_true: np.ndarray, y_prob: np.ndarray, threshold: float = 0.5) -> dict:
    """In-sample metrics: Brier, AUC, precision/recall/confusion at *threshold*."""
    y_true = np.asarray(y_true, dtype=float)
    y_prob = np.asarray(y_prob, dtype=float)
    pred = (y_prob >= threshold).astype(float)
    tp = float(np.sum((pred == 1) & (y_true == 1)))
    fp = float(np.sum((pred == 1) & (y_true == 0)))
    fn = float(np.sum((pred == 0) & (y_true == 1)))
    tn = float(np.sum((pred == 0) & (y_true == 0)))
    precision = tp / (tp + fp) if (tp + fp) else float("nan")
    recall = tp / (tp + fn) if (tp + fn) else float("nan")
    return {
        "n": int(len(y_true)),
        "n_positive": int(y_true.sum()),
        "brier": float(np.mean((y_prob - y_true) ** 2)),
        "roc_auc": roc_auc(y_true, y_prob),
        "threshold": threshold,
        "precision": precision,
        "recall": recall,
        "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
        "reliability": reliability(y_true, y_prob),
    }


def cross_val_metrics(
    X: np.ndarray,
    y: np.ndarray,
    *,
    prior: np.ndarray,
    l2: float | np.ndarray,
    k: int = 5,
    bounds: list[tuple[float | None, float | None]] | None = None,
) -> dict:
    """
    k-fold out-of-sample Brier and AUC — the honest generalisation estimate.

    Deterministic folds (no shuffling) so results are reproducible.
    """
    n = len(y)
    folds = np.array_split(np.arange(n), min(k, n))
    oof = np.full(n, np.nan)
    for test_idx in folds:
        train_idx = np.setdiff1d(np.arange(n), test_idx)
        if len(train_idx) == 0:
            continue
        b0, b = fit(X[train_idx], y[train_idx], prior=prior, l2=l2, bounds=bounds)
        oof[test_idx] = predict_proba(X[test_idx], b0, b)
    return {
        "brier": float(np.mean((oof - y) ** 2)),
        "roc_auc": roc_auc(y, oof),
    }


# ── CLI ───────────────────────────────────────────────────────────────────────


def _format_report(cal: Calibration) -> str:
    lines = [
        "Aurora model calibration",
        "=" * 60,
        f"labels: {cal.n_samples}  (positive: {cal.n_positive}, "
        f"negative: {cal.n_samples - cal.n_positive})   l2={cal.l2}",
        "",
        f"{'factor':<9}{'prior_w':>10}{'fitted':>10}{'delta':>9}",
    ]
    for name in FACTOR_NAMES:
        w = cal.prior[name]
        b = cal.coefficients[name]
        note = (
            f"  repeats {REDUNDANT_FACTORS[name]} (loose prior, >= 0)"
            if name in REDUNDANT_FACTORS
            else ""
        )
        lines.append(f"{name:<9}{w:>10.3f}{b:>10.3f}{b - w:>9.3f}{note}")
    lines.append(f"{'intercept':<9}{'':>10}{cal.intercept:>10.3f}")

    m = cal.metrics
    if m:
        lines += [
            "",
            f"in-sample: Brier={m['brier']:.3f}  AUC={m['roc_auc']:.3f}  "
            f"P={m['precision']:.2f}  R={m['recall']:.2f} @thr={m['threshold']}",
        ]
        if "cv" in m:
            lines.append(
                f"{5}-fold CV: Brier={m['cv']['brier']:.3f}  AUC={m['cv']['roc_auc']:.3f}"
            )
        if m.get("reliability"):
            lines += ["", "reliability (bin: count  predicted -> observed):"]
            for r in m["reliability"]:
                lines.append(
                    f"  {r['bin']}: {r['count']:>4}  {r['mean_predicted']:.2f} -> {r['observed_freq']:.2f}"
                )
    if cal.n_samples < 10:
        lines += [
            "",
            "NOTE: very few labels — coefficients are dominated by the "
            "hand-weight prior and metrics are unreliable. Keep collecting.",
        ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    """
    Fit from the DB and report (``opennight calibrate``).

    The fit is saved only with ``MIN_PER_KIND`` labels of each kind; otherwise
    the exit status is 1.
    """
    parser = argparse.ArgumentParser(
        prog="opennight calibrate",
        description="Fit the visibility model to logged observations.",
    )
    parser.add_argument(
        "--drop",
        action="append",
        default=[],
        choices=FACTOR_NAMES,
        metavar="FACTOR",
        help="leave a factor out of the model (coefficient fixed at 0); e.g. "
        "--drop kp, since Kp repeats OVATION. Repeatable.",
    )
    args = parser.parse_args(argv)

    from opennight.db import SessionLocal, init_db

    init_db()
    db = SessionLocal()
    try:
        cal = calibrate(db, drop=tuple(args.drop))
    finally:
        db.close()

    # Stamp the training time here (not inside calibrate, which stays pure/testable).
    cal.trained_at = dt.datetime.now(dt.UTC).isoformat()
    print(_format_report(cal))
    n_negative = cal.n_samples - cal.n_positive
    if min(cal.n_positive, n_negative) < MIN_PER_KIND:
        # A file from before this check may be one of the bad ones.
        kept = (
            " The calibration written earlier is still in use: delete it to go back"
            " to the hand weights."
            if Calibration.load() is not None
            else ""
        )
        sys.exit(
            f"\nNo calibration written: it takes at least {MIN_PER_KIND} sightings and "
            f"{MIN_PER_KIND} reports of nothing seen, and there are "
            f"{cal.n_positive} and {n_negative}.{kept}"
        )
    path = cal.to_json()
    print(f"\nWrote {path}")


if __name__ == "__main__":
    main()
