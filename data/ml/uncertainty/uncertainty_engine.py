"""Pixel-level uncertainty engine for the InfraScan U-Net (NumPy / OpenCV / skimage only).

No imports from the rest of the repo, so it also runs standalone on Colab.

Flow:  raw logits --(T)--> calibrated p --> entropy / ambiguous fraction --> image_uncertainty in [0,1]
       --> should_escalate(metrics, tau) --> (TTA in the pipeline mixin)
       final mask + p --> per-component skeleton confidence --> image_crack_confidence --> severity band
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import cv2
import numpy as np
from skimage.morphology import skeletonize

logger = logging.getLogger("infrascan.uncertainty")
CALIBRATION_PATH = Path(__file__).with_name("calibration.json")
_EPS = 1e-6

__all__ = ["UncertaintyConfig", "get_config", "sigmoid", "binary_entropy_bits", "recalibrate_probs",
           "compute_uncertainty", "aggregate_tile_metrics", "should_escalate", "component_confidence",
           "match_box_confidence", "severity_certainty_band", "conformal_preset", "preset_density_band"]


# ------------------------------------------------------------------ config
@dataclass
class UncertaintyConfig:
    temperature: float = 1.0
    calibrated: bool = False
    tau: float = 0.40                 # escalate when image_uncertainty >= tau (default is a guess until calibrated)
    high_uncertainty: float = 0.60    # HIGH_MODEL_UNCERTAINTY warning level
    ambiguous_lo: float = 0.20        # candidate-crack region: p >= lo
    ambiguous_hi: float = 0.70
    w_ambiguous: float = 0.5
    w_entropy: float = 0.5
    support_frac: float = 0.001       # <0.1% of pixels as candidates => uncertainty is shrunk (tiny blobs)
    presets: dict = field(default_factory=dict)   # {"strict": {"alpha","unet_thr","t_out","t_in_cap"}, ...}
    metadata: dict = field(default_factory=dict)
    source: str = "defaults"

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "UncertaintyConfig":
        cfg = cls()
        p = Path(path or os.getenv("INFRASCAN_CALIBRATION_PATH") or CALIBRATION_PATH)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            T = float(raw.get("temperature", 1.0))
            if 0.05 < T < 20.0:
                cfg.temperature, cfg.calibrated = T, bool(raw.get("calibrated", True))
            for k in ("tau", "high_uncertainty", "ambiguous_lo", "ambiguous_hi", "w_ambiguous", "w_entropy", "support_frac"):
                if k in raw and 0.0 < float(raw[k]) <= 1.0:
                    setattr(cfg, k, float(raw[k]))
            cfg.presets = {k: dict(v) for k, v in (raw.get("presets") or {}).items() if isinstance(v, dict)}
            cfg.metadata, cfg.source = dict(raw.get("metadata") or {}), str(p)
        except FileNotFoundError:
            pass
        except Exception as exc:   # corrupt file must never break inference
            logger.warning("ignoring unreadable calibration file %s: %s", p, exc)
            cfg = cls()
        env_tau = os.getenv("INFRASCAN_UNCERTAINTY_TAU")
        if env_tau:
            try:
                cfg.tau = float(env_tau)
            except ValueError:
                pass
        return cfg

    def to_json_dict(self) -> dict:
        d = asdict(self)
        d.pop("source", None)
        return d


_CACHE: dict = {}


def get_config(path: Optional[Path] = None, *, reload: bool = False) -> UncertaintyConfig:
    p = Path(path or os.getenv("INFRASCAN_CALIBRATION_PATH") or CALIBRATION_PATH)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        mtime = None
    key = (str(p), mtime, os.getenv("INFRASCAN_UNCERTAINTY_TAU"))
    if reload or key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = UncertaintyConfig.load(p)
    return _CACHE[key]


# ------------------------------------------------------------------ core math
def sigmoid(z: np.ndarray) -> np.ndarray:
    z = np.clip(np.asarray(z, np.float32), -30.0, 30.0)
    return (1.0 / (1.0 + np.exp(-z))).astype(np.float32)


def binary_entropy_bits(p: np.ndarray) -> np.ndarray:
    p = np.clip(np.asarray(p, np.float32), _EPS, 1.0 - _EPS)
    return (-(p * np.log2(p) + (1.0 - p) * np.log2(1.0 - p))).astype(np.float32)


def recalibrate_probs(p: np.ndarray, temperature: float) -> np.ndarray:
    """Apply temperature to an already-sigmoided map: sigmoid(logit(p) / T)."""
    if abs(temperature - 1.0) < 1e-6:
        return np.asarray(p, np.float32)
    p = np.clip(np.asarray(p, np.float32), _EPS, 1.0 - _EPS)
    return sigmoid(np.log(p / (1.0 - p)) / temperature)


def _squeeze_hw(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, np.float32)
    while a.ndim > 2:
        if a.shape[0] != 1:
            raise ValueError(f"expected a single-image logit map, got shape {a.shape}")
        a = a[0]
    return a


def compute_uncertainty(logits: np.ndarray, cfg: Optional[UncertaintyConfig] = None) -> tuple[np.ndarray, dict]:
    """Return (calibrated probability map HxW, JSON-safe metrics)."""
    cfg = cfg or get_config()
    z = _squeeze_hw(logits)
    p = sigmoid(z / cfg.temperature)
    cand = p >= cfg.ambiguous_lo
    n_cand = int(cand.sum())
    amb = cand & (p <= cfg.ambiguous_hi)
    if n_cand:
        amb_frac_c = float(amb.sum()) / n_cand
        mean_ent = float(binary_entropy_bits(p[cand]).mean())
    else:
        amb_frac_c = mean_ent = 0.0
    support = min(1.0, n_cand / max(cfg.support_frac * p.size, 1.0))
    wsum = max(cfg.w_ambiguous + cfg.w_entropy, 1e-9)
    u = support * (cfg.w_ambiguous * amb_frac_c + cfg.w_entropy * mean_ent) / wsum
    metrics = {
        "image_uncertainty": round(float(np.clip(u, 0.0, 1.0)), 4),
        "ambiguous_fraction": round(float(amb.sum()) / p.size, 6),
        "ambiguous_fraction_of_candidates": round(amb_frac_c, 4),
        "mean_crack_entropy": round(mean_ent, 4),
        "n_candidate_px": n_cand,
        "temperature": cfg.temperature,
        "calibrated": cfg.calibrated,
    }
    return p, metrics


def aggregate_tile_metrics(tile_metrics: Sequence[Mapping[str, Any]]) -> dict:
    """Candidate-pixel-weighted merge of per-tile metrics (used for tiled large images)."""
    if not tile_metrics:
        return {}
    w = np.array([max(m.get("n_candidate_px", 0), 0) for m in tile_metrics], float)
    if w.sum() <= 0:
        w = np.ones(len(tile_metrics))
    out = dict(tile_metrics[0])
    for k in ("image_uncertainty", "ambiguous_fraction", "ambiguous_fraction_of_candidates", "mean_crack_entropy"):
        out[k] = round(float(np.average([m.get(k, 0.0) for m in tile_metrics], weights=w)), 4)
    out["max_tile_uncertainty"] = round(max(m.get("image_uncertainty", 0.0) for m in tile_metrics), 4)
    out["n_candidate_px"] = int(sum(m.get("n_candidate_px", 0) for m in tile_metrics))
    return out


def should_escalate(metrics: Mapping[str, Any], tau: Optional[float] = None,
                    cfg: Optional[UncertaintyConfig] = None) -> bool:
    tau = tau if tau is not None else (cfg or get_config()).tau
    u = float(metrics.get("image_uncertainty", 0.0))
    return bool(u > 0.0 and u >= tau)


# ------------------------------------------------------------ per-crack confidence
def component_confidence(mask: np.ndarray, p: np.ndarray, *, max_components: int = 25):
    """Per connected component: mean calibrated p along its skeleton.
    Returns (components sorted by area desc, image_crack_confidence | None)."""
    m = (np.asarray(mask) > 0).astype(np.uint8)
    p = _squeeze_hw(p)
    if m.shape != p.shape:
        m = cv2.resize(m, (p.shape[1], p.shape[0]), interpolation=cv2.INTER_NEAREST)
    if not m.any():
        return [], None
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
    skel = skeletonize(m > 0)
    sl, sp = lab[skel], p[skel]
    cnt = np.bincount(sl, minlength=n)
    ssum = np.bincount(sl, weights=sp, minlength=n)
    sent = np.bincount(sl, weights=binary_entropy_bits(sp), minlength=n)
    smin = np.full(n, np.inf)
    np.minimum.at(smin, sl, sp)
    asum = np.bincount(lab[m > 0], weights=p[m > 0], minlength=n)
    comps = []
    for k in range(1, n):
        area = int(stats[k, cv2.CC_STAT_AREA])
        if cnt[k] > 0:
            conf, cmin, ent = ssum[k] / cnt[k], smin[k], sent[k] / cnt[k]
        else:                                   # degenerate: fall back to the mask pixels
            conf, cmin, ent = asum[k] / max(area, 1), asum[k] / max(area, 1), 0.0
        comps.append({
            "label": k,
            "bbox": [int(stats[k, cv2.CC_STAT_LEFT]), int(stats[k, cv2.CC_STAT_TOP]),
                     int(stats[k, cv2.CC_STAT_WIDTH]), int(stats[k, cv2.CC_STAT_HEIGHT])],
            "area_px": area, "skeleton_px": int(cnt[k]),
            "mask_confidence": round(float(conf), 4), "min_confidence": round(float(cmin), 4),
            "mean_entropy": round(float(ent), 4),
        })
    comps.sort(key=lambda c: -c["area_px"])
    tot = sum(c["area_px"] for c in comps)
    img_conf = round(float(sum(c["area_px"] * c["mask_confidence"] for c in comps) / max(tot, 1)), 4)
    return comps[:max_components], img_conf


def match_box_confidence(box_xyxy: Sequence[float], components: Sequence[Mapping[str, Any]]) -> Optional[float]:
    """Area-weighted mask_confidence of components whose bbox centre lies inside the box."""
    x1, y1, x2, y2 = [float(v) for v in box_xyxy]
    num = den = 0.0
    for c in components or []:
        bx, by, bw, bh = c["bbox"]
        cx, cy = bx + bw / 2.0, by + bh / 2.0
        if x1 - 2 <= cx <= x2 + 2 and y1 - 2 <= cy <= y2 + 2:
            num += c["area_px"] * c["mask_confidence"]
            den += c["area_px"]
    return round(num / den, 4) if den > 0 else None


# ------------------------------------------------------------- severity certainty
def severity_certainty_band(score: Optional[float], *, image_crack_confidence: Optional[float],
                            image_uncertainty: float, score_max: float = 100.0, max_rel_halfwidth: float = 0.5,
                            score_fn: Optional[Callable[[np.ndarray], float]] = None,
                            prob: Optional[np.ndarray] = None,
                            thr_lo: Optional[float] = None, thr_hi: Optional[float] = None) -> Optional[dict]:
    """Band around an existing severity score.

    Preferred (if score_fn+prob+thresholds given): re-score the mask at the liberal (thr_lo) and
    conservative (thr_hi) conformal thresholds -> mask-uncertainty propagated through YOUR severity function.
    Fallback: heuristic relative half-width = (1 - certainty) * max_rel_halfwidth.
    """
    if score is None:
        return None
    score = float(score)
    if image_crack_confidence is None:
        return {"score": round(score, 3), "lower": round(score, 3), "upper": round(score, 3),
                "certainty": None, "method": "no_crack_support"}
    certainty = float(np.clip(image_crack_confidence, 0, 1) * (1.0 - np.clip(image_uncertainty, 0, 1)))
    if score_fn is not None and prob is not None and thr_lo is not None and thr_hi is not None:
        p = _squeeze_hw(prob)
        s_lib, s_con = float(score_fn(p >= thr_lo)), float(score_fn(p >= thr_hi))
        lo, hi, method = min(s_con, score), max(s_lib, score), "mask_threshold_propagation"
    else:
        hw = (1.0 - certainty) * max_rel_halfwidth
        lo, hi, method = score * (1 - hw), score * (1 + hw), "heuristic_relative"
    return {"score": round(score, 3), "lower": round(float(np.clip(lo, 0, score_max)), 3),
            "upper": round(float(np.clip(hi, 0, score_max)), 3), "certainty": round(certainty, 4), "method": method}


# ------------------------------------------------------------- conformal presets
def conformal_preset(cfg: UncertaintyConfig, name: str) -> Optional[dict]:
    if not cfg.calibrated:
        return None
    v = cfg.presets.get(name)
    return dict(v) if v and "unet_thr" in v else None


def preset_density_band(p: np.ndarray, cfg: UncertaintyConfig) -> Optional[dict]:
    """crack_density_percent under strict / balanced / sensitive conformal thresholds."""
    if not cfg.calibrated or not all(k in cfg.presets for k in ("strict", "balanced", "sensitive")):
        return None
    p = _squeeze_hw(p)
    f = lambda n: round(100.0 * float((p >= cfg.presets[n]["unet_thr"]).mean()), 4)  # noqa: E731
    return {"lower": f("strict"), "expected": f("balanced"), "upper": f("sensitive")}
