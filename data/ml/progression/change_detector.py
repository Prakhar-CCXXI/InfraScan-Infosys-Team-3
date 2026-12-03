"""Multi-visit crack change detection for InfraScan (OpenCV + NumPy + scikit-image only).

Compares a previous visit ``(prev_bgr, prev_mask)`` with the current visit
``(curr_bgr, curr_mask)`` of the same asset:

1. Texture-based registration. SIFT + Lowe ratio + RANSAC homography on the
   *surrounding* wall/pavement texture (dilated crack pixels are masked out so
   features do not lock onto the thing that is changing). ECC (affine) on a
   512 px copy is the fallback. If both fail the result is ``status="unregistered"``
   and ``change_metrics`` is ``None`` -- numbers are never fabricated.
2. Mask / skeleton diff in the *current* frame. The previous mask is warped into
   the current frame, both are skeletonized, and the previous skeleton is dilated
   by ``tolerance_px`` to absorb registration jitter.
3. A colour-coded change-map JPEG (green = stable, red = new growth,
   cyan = previously masked / shifted).

Units
-----
All comparisons run at a working resolution (longest side <= ``work_max_side``).
Length / width values in ``change_metrics`` are converted back to *native pixels
of the current image* by dividing by the work scale. Skeleton length is a pixel
count, so the conversion is approximate for downscaled images. The same
definition is applied to both visits, so deltas and ratios are self-consistent.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import cv2
import numpy as np
from skimage.morphology import skeletonize

logger = logging.getLogger("infrascan.progression.change")

__all__ = [
    "ChangeDetectorConfig",
    "ChangeResult",
    "detect_change",
    "estimate_registration",
]

_GREEN = (0, 200, 0)      # BGR
_RED = (0, 0, 255)
_CYAN = (255, 255, 0)
_NB_KERNEL = np.ones((3, 3), np.uint8)
_NB_KERNEL[1, 1] = 0


@dataclass(frozen=True)
class ChangeDetectorConfig:
    work_max_side: int = 1024
    ecc_max_side: int = 512
    exclusion_dilate_px: int = 15        # crack exclusion radius for feature extraction (work px)
    sift_nfeatures: int = 3000
    sift_contrast_threshold: float = 0.02  # low-texture concrete needs a lower threshold
    lowe_ratio: float = 0.75
    ransac_reproj_px: float = 4.0
    min_inliers: int = 30
    ecc_iterations: int = 80
    ecc_eps: float = 1e-5
    ecc_min_cc: float = 0.5              # minimum ECC correlation coefficient to accept
    min_overlap_fraction: float = 0.4    # warped prev FOV must cover this much of current
    max_area_scale: float = 4.0          # warp area scale must lie in [1/x, x]
    max_anisotropy: float = 3.0          # sv_max / sv_min of the warp's affine part
    tolerance_px: int = 4                # skeleton tolerance radius (work px)
    min_new_component_px: int = 8        # drop jitter fragments shorter than this
    min_width_points: int = 20           # matched skeleton points needed for a width ratio
    mask_downscale_threshold: int = 51   # 0..255 coverage needed to keep a downscaled mask pixel
    growth_min_px: float = 10.0          # growth_detected needs >= this many new skeleton px ...
    growth_min_fraction: float = 0.05    # ... and >= this fraction of the previous length
    widening_ratio: float = 1.15         # widening_detected when valid width_ratio >= this
    overlay_jpeg_quality: int = 88
    overlay_darken: float = 0.55


@dataclass
class ChangeResult:
    status: str                                   # "ok" | "unregistered"
    reason: Optional[str] = None
    registration: dict[str, Any] = field(default_factory=dict)
    change_metrics: Optional[dict[str, Any]] = None
    overlay_jpeg: Optional[bytes] = None
    timings_ms: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe view (the JPEG bytes are intentionally excluded)."""
        return {
            "status": self.status,
            "reason": self.reason,
            "registration": self.registration,
            "change_metrics": self.change_metrics,
            "timings_ms": self.timings_ms,
        }


@dataclass
class _Prepared:
    bgr: np.ndarray
    gray: np.ndarray
    mask: np.ndarray      # uint8 {0,1} at work resolution
    scale: float          # work px per native px


# --------------------------------------------------------------------------- inputs
def _as_bgr(img: np.ndarray) -> np.ndarray:
    if img is None or not isinstance(img, np.ndarray) or img.size == 0:
        raise ValueError("image must be a non-empty numpy array")
    if img.dtype != np.uint8:
        img = np.clip(img, 0, 255).astype(np.uint8)
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    return img


def _as_binary_mask(mask: np.ndarray, shape_hw: tuple[int, int]) -> np.ndarray:
    if mask is None:
        raise ValueError("mask must not be None")
    m = np.asarray(mask)
    if m.ndim == 3:
        m = m[..., 0] if m.shape[2] == 1 else cv2.cvtColor(m.astype(np.uint8), cv2.COLOR_BGR2GRAY)
    if m.dtype == bool:
        b = m.astype(np.uint8)
    else:
        b = (m > (127 if m.size and m.max() > 1 else 0)).astype(np.uint8)
    h, w = shape_hw
    if b.shape != (h, w):
        b = cv2.resize(b, (w, h), interpolation=cv2.INTER_NEAREST)
    return b


def _prepare(bgr: np.ndarray, mask: np.ndarray, cfg: ChangeDetectorConfig) -> _Prepared:
    bgr = _as_bgr(bgr)
    h, w = bgr.shape[:2]
    m = _as_binary_mask(mask, (h, w))
    scale = min(1.0, cfg.work_max_side / float(max(h, w)))
    if scale < 1.0:
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        bgr = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_AREA)
        cov = cv2.resize(m * np.uint8(255), (nw, nh), interpolation=cv2.INTER_AREA)
        m = (cov >= cfg.mask_downscale_threshold).astype(np.uint8)
    return _Prepared(bgr=bgr, gray=cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), mask=m, scale=scale)


# ------------------------------------------------------------------- registration
def _exclusion(mask: np.ndarray, cfg: ChangeDetectorConfig) -> np.ndarray:
    """255 where features may be extracted (i.e. away from cracks)."""
    r = max(1, cfg.exclusion_dilate_px)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    return np.where(cv2.dilate(mask, k) > 0, 0, 255).astype(np.uint8)


def _homography_sane(H: Optional[np.ndarray], shape_hw: tuple[int, int],
                     cfg: ChangeDetectorConfig) -> tuple[bool, str]:
    if H is None or H.shape != (3, 3) or not np.all(np.isfinite(H)):
        return False, "non_finite"
    if abs(H[2, 2]) < 1e-12:
        return False, "zero_h22"
    H = H / H[2, 2]
    h, w = shape_hw
    corners = np.float64([[0, 0], [w, 0], [w, h], [0, h]])
    den = H[2, 0] * corners[:, 0] + H[2, 1] * corners[:, 1] + 1.0
    if np.any(den <= 1e-6):
        return False, "points_at_infinity"
    warped = (H @ np.vstack([corners.T, np.ones(4)]))[:2] / den
    warped = warped.T
    edges = np.roll(warped, -1, axis=0) - warped
    cross = edges[:, 0] * np.roll(edges, -1, axis=0)[:, 1] - edges[:, 1] * np.roll(edges, -1, axis=0)[:, 0]
    if not (np.all(cross > 0) or np.all(cross < 0)):
        return False, "non_convex_quad"
    x, y = warped[:, 0], warped[:, 1]
    area = 0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))
    ratio = area / float(w * h)
    if not (1.0 / cfg.max_area_scale <= ratio <= cfg.max_area_scale):
        return False, f"area_scale_{ratio:.2f}"
    sv = np.linalg.svd(H[:2, :2], compute_uv=False)
    if sv[-1] <= 1e-6 or sv[0] / sv[-1] > cfg.max_anisotropy:
        return False, "anisotropic"
    return True, "ok"


def _register_sift(prev: _Prepared, curr: _Prepared, cfg: ChangeDetectorConfig):
    info: dict[str, Any] = {"method": "sift"}
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    sift = cv2.SIFT_create(nfeatures=cfg.sift_nfeatures, contrastThreshold=cfg.sift_contrast_threshold)
    kp1, d1 = sift.detectAndCompute(clahe.apply(prev.gray), _exclusion(prev.mask, cfg))
    kp2, d2 = sift.detectAndCompute(clahe.apply(curr.gray), _exclusion(curr.mask, cfg))
    info["n_keypoints_prev"], info["n_keypoints_curr"] = len(kp1), len(kp2)
    if d1 is None or d2 is None or len(kp1) < 8 or len(kp2) < 8:
        info["reason"] = "too_few_keypoints"
        return None, info
    good = []
    for pair in cv2.BFMatcher(cv2.NORM_L2).knnMatch(d1, d2, k=2):
        if len(pair) == 2 and pair[0].distance < cfg.lowe_ratio * pair[1].distance:
            good.append(pair[0])
    info["n_good_matches"] = len(good)
    if len(good) < cfg.min_inliers:
        info["reason"] = "too_few_matches"
        return None, info
    src = np.float32([kp1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([kp2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    H, inl = cv2.findHomography(src, dst, cv2.RANSAC, cfg.ransac_reproj_px)
    if H is None or inl is None:
        info["reason"] = "homography_failed"
        return None, info
    info["n_inliers"] = int(inl.sum())
    if info["n_inliers"] < cfg.min_inliers:
        info["reason"] = "too_few_inliers"
        return None, info
    ok, why = _homography_sane(H, prev.gray.shape, cfg)
    if not ok:
        info["reason"] = f"degenerate_homography:{why}"
        return None, info
    return H / H[2, 2], info


def _neutralise(gray: np.ndarray, mask: np.ndarray, cfg: ChangeDetectorConfig) -> np.ndarray:
    """Inpaint dilated crack pixels so ECC does not lock onto the changing crack."""
    r = max(1, cfg.exclusion_dilate_px // 2)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    dil = cv2.dilate(mask, k)
    return cv2.inpaint(gray, dil, 3, cv2.INPAINT_TELEA) if dil.any() else gray


def _register_ecc(prev: _Prepared, curr: _Prepared, cfg: ChangeDetectorConfig):
    info: dict[str, Any] = {"method": "ecc"}
    ch, cw = curr.gray.shape
    ph, pw = prev.gray.shape
    s = min(1.0, cfg.ecc_max_side / float(max(ch, cw)))
    ew, eh = max(32, int(round(cw * s))), max(32, int(round(ch * s)))
    tmpl_mask = cv2.resize(curr.mask, (ew, eh), interpolation=cv2.INTER_NEAREST)
    inp_mask = cv2.resize(prev.mask, (ew, eh), interpolation=cv2.INTER_NEAREST)
    tmpl = _neutralise(cv2.resize(curr.gray, (ew, eh), interpolation=cv2.INTER_AREA), tmpl_mask, cfg)
    inp = _neutralise(cv2.resize(prev.gray, (ew, eh), interpolation=cv2.INTER_AREA), inp_mask, cfg)
    valid = _exclusion(tmpl_mask, cfg)
    warp = np.eye(2, 3, dtype=np.float32)
    crit = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, cfg.ecc_iterations, cfg.ecc_eps)
    try:
        cc, warp = cv2.findTransformECC(tmpl, inp, warp, cv2.MOTION_AFFINE, crit, valid, 5)
    except cv2.error as exc:  # no convergence / degenerate input
        info["reason"] = "ecc_no_convergence"
        info["detail"] = str(exc).splitlines()[0][:120]
        return None, info
    info["ecc_cc"] = float(cc)
    if cc < cfg.ecc_min_cc:
        info["reason"] = "ecc_low_correlation"
        return None, info
    w3 = np.vstack([warp.astype(np.float64), [0.0, 0.0, 1.0]])   # template(curr) -> input(prev)
    h_ecc = np.linalg.inv(w3)                                      # prev_ecc -> curr_ecc
    sp = np.diag([ew / pw, eh / ph, 1.0])                          # prev_work -> ecc
    sc = np.diag([ew / cw, eh / ch, 1.0])                          # curr_work -> ecc
    H = np.linalg.inv(sc) @ h_ecc @ sp
    ok, why = _homography_sane(H, prev.gray.shape, cfg)
    if not ok:
        info["reason"] = f"degenerate_homography:{why}"
        return None, info
    return H / H[2, 2], info


def estimate_registration(prev: _Prepared, curr: _Prepared, cfg: ChangeDetectorConfig):
    """SIFT first, ECC fallback. Returns (H prev_work->curr_work | None, info)."""
    attempts = []
    for fn in (_register_sift, _register_ecc):
        try:
            H, info = fn(prev, curr, cfg)
        except cv2.error as exc:
            H, info = None, {"method": fn.__name__.replace("_register_", ""), "reason": f"cv2_error:{str(exc)[:80]}"}
        attempts.append(info)
        if H is not None:
            out = dict(info)
            out["attempts"] = [a.get("method") + ":" + str(a.get("reason", "ok")) for a in attempts]
            out["homography_work"] = H.tolist()
            return H, out
    return None, {"method": None, "reason": attempts[-1].get("reason", "registration_failed"),
                  "attempts": [a.get("method") + ":" + str(a.get("reason", "ok")) for a in attempts]}


# ------------------------------------------------------------------------ the diff
def _skeleton(mask_bool: np.ndarray) -> np.ndarray:
    return skeletonize(mask_bool) if mask_bool.any() else np.zeros(mask_bool.shape, bool)


def _count_branch_points(skel: np.ndarray) -> int:
    """Junction clusters (>=3 skeleton neighbours). Staircase pixels can inflate the
    absolute count slightly; the same definition is used for both visits so the delta holds."""
    if not skel.any():
        return 0
    s = skel.astype(np.uint8)
    nb = cv2.filter2D(s, -1, _NB_KERNEL, borderType=cv2.BORDER_CONSTANT)
    junction = ((nb >= 3) & (s > 0)).astype(np.uint8)
    n, _ = cv2.connectedComponents(junction, connectivity=8)
    return int(n - 1)


def _drop_small(mask_bool: np.ndarray, min_px: int) -> np.ndarray:
    if min_px <= 1 or not mask_bool.any():
        return mask_bool
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask_bool.astype(np.uint8), connectivity=8)
    keep = np.zeros(n, bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= min_px
    return keep[lab]


def _skeleton_widths(mask_u8: np.ndarray, skel: np.ndarray) -> np.ndarray:
    dt = cv2.distanceTransform(mask_u8, cv2.DIST_L2, 5)
    return np.maximum(2.0 * dt - 1.0, 1.0)[skel]


def _render_overlay(curr_bgr, stable, new, lost, cfg: ChangeDetectorConfig) -> bytes:
    out = (curr_bgr.astype(np.float32) * cfg.overlay_darken).astype(np.uint8)
    k = np.ones((3, 3), np.uint8)
    for layer, colour in ((lost, _CYAN), (stable, _GREEN), (new, _RED)):
        if layer.any():
            out[cv2.dilate(layer.astype(np.uint8), k) > 0] = colour
    fs = max(0.45, out.shape[1] / 1800.0)
    y = int(24 * fs / 0.45)
    for colour, text in ((_GREEN, "stable crack"), (_RED, "new growth"), (_CYAN, "previously masked / shifted")):
        cv2.rectangle(out, (10, y - 12), (22, y), colour, -1)
        cv2.putText(out, text, (30, y), cv2.FONT_HERSHEY_SIMPLEX, fs, (255, 255, 255), 1, cv2.LINE_AA)
        y += int(22 * fs / 0.45)
    ok, buf = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), cfg.overlay_jpeg_quality])
    if not ok:
        raise RuntimeError("JPEG encoding of the change overlay failed")
    return buf.tobytes()


def _compare(prev: _Prepared, curr: _Prepared, H: np.ndarray, cfg: ChangeDetectorConfig):
    ch, cw = curr.gray.shape
    ph, pw = prev.gray.shape
    valid = cv2.warpPerspective(np.full((ph, pw), 255, np.uint8), H, (cw, ch),
                                flags=cv2.INTER_NEAREST, borderValue=0)
    valid = cv2.erode(valid, np.ones((3, 3), np.uint8), iterations=2) > 0
    overlap = float(valid.mean())
    if overlap < cfg.min_overlap_fraction:
        return None, overlap, None

    prev_w = cv2.warpPerspective(prev.mask, H, (cw, ch), flags=cv2.INTER_NEAREST, borderValue=0)
    prev_m = (prev_w > 0) & valid
    curr_m = (curr.mask > 0) & valid
    skel_p, skel_c = _skeleton(prev_m), _skeleton(curr_m)

    r = max(1, cfg.tolerance_px)
    ker = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    dil_p = cv2.dilate(skel_p.astype(np.uint8), ker) > 0
    dil_c = cv2.dilate(skel_c.astype(np.uint8), ker) > 0
    new = _drop_small(skel_c & ~dil_p, cfg.min_new_component_px)
    lost = _drop_small(skel_p & ~dil_c, cfg.min_new_component_px)
    stable = skel_c & dil_p

    inv = 1.0 / curr.scale
    len_p, len_c = int(skel_p.sum()), int(skel_c.sum())
    n_new, n_lost = int(new.sum()), int(lost.sum())

    wp = _skeleton_widths(prev_m.astype(np.uint8), skel_p & dil_c)
    wc = _skeleton_widths(curr_m.astype(np.uint8), skel_c & dil_p)
    width_ok = wp.size >= cfg.min_width_points and wc.size >= cfg.min_width_points
    mean_wp = float(wp.mean()) if wp.size else None
    mean_wc = float(wc.mean()) if wc.size else None
    ratio = (mean_wc / mean_wp) if (width_ok and mean_wp) else None

    bp_p, bp_c = _count_branch_points(skel_p), _count_branch_points(skel_c)
    metrics = {
        "prev_length_px": round(len_p * inv, 2),
        "curr_length_px": round(len_c * inv, 2),
        "new_crack_length_px": round(n_new * inv, 2),
        "lost_crack_length_px": round(n_lost * inv, 2),
        "net_length_delta_px": round((len_c - len_p) * inv, 2),
        "length_growth_pct": round(100.0 * (len_c - len_p) / len_p, 2) if len_p >= 10 else None,
        "width_ratio": round(ratio, 4) if ratio is not None else None,
        "mean_width_delta_px": round((mean_wc - mean_wp) * inv, 3) if (width_ok and mean_wp is not None) else None,
        "mean_width_prev_px": round(mean_wp * inv, 3) if mean_wp is not None else None,
        "mean_width_curr_px": round(mean_wc * inv, 3) if mean_wc is not None else None,
        "width_points_matched": int(min(wp.size, wc.size)),
        "prev_branch_points": bp_p,
        "curr_branch_points": bp_c,
        "new_branch_points": bp_c - bp_p,
        "growth_detected": bool(n_new >= cfg.growth_min_px and n_new >= cfg.growth_min_fraction * max(len_p, 1)),
        "widening_detected": bool(ratio is not None and ratio >= cfg.widening_ratio),
        "overlap_fraction": round(overlap, 4),
        "work_scale": round(curr.scale, 5),
        "tolerance_px": int(r),
        "units": "native pixels of the current image (skeleton pixel counts)",
    }
    return metrics, overlap, (stable, new, lost)


def detect_change(prev_bgr: np.ndarray, prev_mask: np.ndarray,
                  curr_bgr: np.ndarray, curr_mask: np.ndarray,
                  config: Optional[ChangeDetectorConfig] = None,
                  *, render_overlay: bool = True) -> ChangeResult:
    """Compare two visits of the same asset. Never raises for registration problems."""
    cfg = config or ChangeDetectorConfig()
    t0 = time.perf_counter()
    prev = _prepare(prev_bgr, prev_mask, cfg)
    curr = _prepare(curr_bgr, curr_mask, cfg)

    t1 = time.perf_counter()
    H, reg = estimate_registration(prev, curr, cfg)
    t2 = time.perf_counter()
    timings = {"prepare_ms": (t1 - t0) * 1e3, "registration_ms": (t2 - t1) * 1e3}
    reg["work_size_prev"] = [int(prev.gray.shape[1]), int(prev.gray.shape[0])]
    reg["work_size_curr"] = [int(curr.gray.shape[1]), int(curr.gray.shape[0])]

    if H is None:
        timings["total_ms"] = (time.perf_counter() - t0) * 1e3
        return ChangeResult("unregistered", reg.get("reason", "registration_failed"), reg, None, None,
                            {k: round(v, 1) for k, v in timings.items()})

    metrics, overlap, layers = _compare(prev, curr, H, cfg)
    t3 = time.perf_counter()
    timings["diff_ms"] = (t3 - t2) * 1e3
    reg["overlap_fraction"] = round(overlap, 4)
    if metrics is None:
        timings["total_ms"] = (t3 - t0) * 1e3
        return ChangeResult("unregistered", "insufficient_overlap", reg, None, None,
                            {k: round(v, 1) for k, v in timings.items()})

    overlay = _render_overlay(curr.bgr, *layers, cfg) if render_overlay else None
    t4 = time.perf_counter()
    timings["overlay_ms"] = (t4 - t3) * 1e3
    timings["total_ms"] = (t4 - t0) * 1e3
    return ChangeResult("ok", None, reg, metrics, overlay, {k: round(v, 1) for k, v in timings.items()})
