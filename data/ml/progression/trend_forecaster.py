"""Per-asset crack progression forecasting for InfraScan.

Fits ``sklearn.linear_model.BayesianRidge`` to one tracked metric over elapsed time
and extrapolates to a configurable critical threshold.

Metric preference (first one that every visit can supply *and* has a threshold):
    1. ``max_width_mm``            (calibrated; needs mm_per_px on every visit)
    2. ``crack_density_percent``   (scale-free)
    3. ``length_px``               (only if a threshold is configured; default: none)

Uncertainty: time is centred before fitting so ``predict(return_std=True)`` yields
a sound slope-driven spread. The band is ``mean +/- z * std`` (std includes the
observation-noise term, so it is conservative) with a small absolute noise floor,
and ``z`` is a Student-t quantile (df = n - 2) because 3-5 visits is a tiny sample.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

import numpy as np
from sklearn.linear_model import BayesianRidge

try:  # scipy ships with scikit-learn
    from scipy import stats as _stats
except Exception:  # pragma: no cover
    _stats = None

METHOD = "bayesian_ridge_linear_extrapolation"
DISCLAIMER = "Trend extrapolation only; not a validated structural failure model."
_METRICS = (("max_width_mm", "mm"), ("crack_density_percent", "%"), ("length_px", "px"))
_DAYS_PER_STEP = 30.0

__all__ = ["ForecastConfig", "forecast_trend", "METHOD", "DISCLAIMER"]


def _env_float(name: str, default: Optional[float]) -> Optional[float]:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class ForecastConfig:
    thresholds: Mapping[str, Optional[float]] = field(default_factory=lambda: {
        "max_width_mm": 0.40,            # ACI 224R-style tolerable width, verify for your exposure class
        "crack_density_percent": 5.0,
        "length_px": None,               # image-size dependent: no default threshold
    })
    min_visits: int = 3
    min_span_days: float = 1.0
    horizon_days: float = 3650.0
    confidence: float = 0.95
    noise_floor_frac: float = 0.02       # absolute noise floor = frac * threshold
    use_student_t: bool = True

    @classmethod
    def from_env(cls) -> "ForecastConfig":
        return cls(thresholds={
            "max_width_mm": _env_float("INFRASCAN_CRITICAL_WIDTH_MM", 0.40),
            "crack_density_percent": _env_float("INFRASCAN_CRITICAL_DENSITY_PCT", 5.0),
            "length_px": _env_float("INFRASCAN_CRITICAL_LENGTH_PX", None),
        })


# ----------------------------------------------------------------------- helpers
def _to_naive_utc(ts: Any) -> Optional[datetime]:
    try:
        if isinstance(ts, datetime):
            dt = ts
        elif isinstance(ts, (int, float)) and math.isfinite(ts):
            dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        elif isinstance(ts, str):
            dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        else:
            return None
    except (ValueError, OSError, OverflowError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _finite(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def _metric_value(visit: Mapping[str, Any], metric: str) -> Optional[float]:
    meas = visit.get("measurements") or {}
    if metric == "max_width_mm":
        v = _finite(meas.get("max_width_mm"))
        if v is not None:
            return v
        mpp = _finite(visit.get("mm_per_px")) or _finite(meas.get("mm_per_px"))
        px = _finite(meas.get("max_width_px"))
        return px * mpp if (mpp and px is not None) else None
    return _finite(meas.get(metric))


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.date().isoformat() if dt else None


def _base(status: str, reason: Optional[str] = None, **extra: Any) -> dict[str, Any]:
    out = {
        "status": status,
        "reason": reason,
        "method": METHOD,
        "disclaimer": DISCLAIMER,
        "metric": None,
        "unit": None,
        "threshold": None,
        "n_visits_used": 0,
        "span_days": None,
        "slope_per_30d": None,
        "slope_std": None,
        "current_value": None,
        "expected_date": None,
        "earliest_date": None,
        "latest_date": None,
        "days_from_last_visit": None,
        "predicted_failure_date": None,   # ISO date string or None; mirrors expected_date
    }
    out.update(extra)
    return out


def _crossing(t_grid: np.ndarray, series: np.ndarray, thr: float) -> Optional[float]:
    idx = np.nonzero(series >= thr)[0]
    if idx.size == 0:
        return None
    i = int(idx[0])
    if i == 0:
        return float(t_grid[0])
    t0, t1, y0, y1 = t_grid[i - 1], t_grid[i], series[i - 1], series[i]
    return float(t1 if y1 == y0 else t0 + (thr - y0) * (t1 - t0) / (y1 - y0))


def _r(x: Optional[float], nd: int = 6) -> Optional[float]:
    return None if x is None else round(float(x), nd)


# ------------------------------------------------------------------------- public
def forecast_trend(history: Sequence[Mapping[str, Any]],
                   config: Optional[ForecastConfig] = None) -> dict[str, Any]:
    """history: ``[{prediction_id, timestamp, measurements, mm_per_px}, ...]`` for ONE asset."""
    cfg = config or ForecastConfig()
    visits = []
    for v in history or []:
        ts = _to_naive_utc(v.get("timestamp"))
        if ts is not None:
            visits.append((ts, v))
    visits.sort(key=lambda p: p[0])

    if len(visits) < cfg.min_visits:
        return _base("insufficient_data", f"need >= {cfg.min_visits} dated visits, have {len(visits)}",
                     n_visits_used=len(visits))
    span_days = (visits[-1][0] - visits[0][0]).total_seconds() / 86400.0
    if span_days < cfg.min_span_days:
        return _base("insufficient_data", "time span between visits is too short",
                     n_visits_used=len(visits), span_days=_r(span_days, 3))

    chosen = None
    skipped = []
    for metric, unit in _METRICS:
        thr = cfg.thresholds.get(metric)
        if thr is None or thr <= 0:
            skipped.append(f"{metric}:no_threshold")
            continue
        vals = [_metric_value(v, metric) for _, v in visits]
        if any(x is None for x in vals):
            skipped.append(f"{metric}:missing_on_some_visits")
            continue
        chosen = (metric, unit, float(thr), np.asarray(vals, float))
        break
    if chosen is None:
        return _base("insufficient_data", "no metric available on every visit with a configured threshold: "
                     + ", ".join(skipped), n_visits_used=len(visits), span_days=_r(span_days, 3))

    metric, unit, thr, y = chosen
    n = len(y)
    t0 = visits[0][0]
    t = np.asarray([(ts - t0).total_seconds() / 86400.0 / _DAYS_PER_STEP for ts, _ in visits])
    t_mean, t_last = float(t.mean()), float(t[-1])
    base = dict(metric=metric, unit=unit, threshold=thr, n_visits_used=n, span_days=_r(span_days, 2),
                current_value=_r(y[-1]), metric_selection_notes=skipped or None)

    try:
        model = BayesianRidge(fit_intercept=True, compute_score=False, max_iter=300)
        model.fit((t - t_mean).reshape(-1, 1), y)
        slope = float(model.coef_[0])
        slope_std = float(math.sqrt(max(float(model.sigma_[0, 0]), 0.0)))
    except Exception as exc:  # numerical failure on degenerate data
        return _base("insufficient_data", f"model_fit_failed: {type(exc).__name__}", **base)

    base.update(slope_per_30d=_r(slope), slope_std=_r(slope_std))

    if y[-1] >= thr:
        first = next(ts for (ts, _), val in zip(visits, y) if val >= thr)
        return _base("threshold_exceeded", "latest observed value is already at/above the critical threshold",
                     first_exceeded_date=_iso(first), **base)
    if slope <= 1e-12:
        return _base("stable_or_non_increasing", "fitted trend is flat or decreasing", **base)

    horizon = cfg.horizon_days / _DAYS_PER_STEP
    grid = t_last + np.linspace(0.0, horizon, int(horizon * 10) + 1)
    mean, std = model.predict((grid - t_mean).reshape(-1, 1), return_std=True)
    std = np.sqrt(std ** 2 + (cfg.noise_floor_frac * thr) ** 2)
    if cfg.use_student_t and _stats is not None:
        z = float(_stats.t.ppf(0.5 + cfg.confidence / 2.0, df=max(n - 2, 1)))
    else:
        z = 1.959964
    base["interval_z"] = _r(z, 3)

    t_exp = _crossing(grid, mean, thr)
    if t_exp is None:
        return _base("beyond_horizon", f"no threshold crossing within {int(cfg.horizon_days)} days", **base)
    t_early = _crossing(grid, mean + z * std, thr)
    t_late = _crossing(grid, mean - z * std, thr)

    last_ts = visits[-1][0]
    days = {k: (None if v is None else _r((v - t_last) * _DAYS_PER_STEP, 1))
            for k, v in (("expected", t_exp), ("earliest", t_early), ("latest", t_late))}
    dates = {k: (None if v is None else last_ts + timedelta(days=float(v) * 1.0))
             for k, v in days.items()}
    expected = _iso(dates["expected"])
    out = _base("ok", None, **base)
    out.update(expected_date=expected, earliest_date=_iso(dates["earliest"]), latest_date=_iso(dates["latest"]),
               days_from_last_visit=days, predicted_failure_date=expected,
               latest_date_note=("open-ended: upper uncertainty bound does not cross within the horizon"
                                 if dates["latest"] is None else None))
    return out
