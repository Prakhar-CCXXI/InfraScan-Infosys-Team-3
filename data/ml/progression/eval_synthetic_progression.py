#!/usr/bin/env python
"""Synthetic benchmark for InfraScan multi-visit progression.

Run from the repository root (PowerShell):
    python data\\ml\\progression\\eval_synthetic_progression.py --uploads-dir uploads --max-images 20
    python data\\ml\\progression\\eval_synthetic_progression.py --synthetic-demo 12   # no uploads needed

Tests
  1. Null-change invariance  : camera warp + photometric shift + blur, zero crack growth
  2. Known synthetic growth  : (a) endpoint extension, (b) uniform widening, both under a camera warp
  3. Forecaster sanity       : noisy linear series with known threshold-crossing dates
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import cv2
import numpy as np
from skimage.morphology import skeletonize

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.ml.progression.change_detector import ChangeDetectorConfig, detect_change  # noqa: E402
from data.ml.progression.trend_forecaster import ForecastConfig, forecast_trend  # noqa: E402

_IMG_EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".JPG", ".JPEG", ".PNG")
_K8 = np.ones((3, 3), np.uint8)
_K8[1, 1] = 0


# ------------------------------------------------------------------------- data
def _cap(img, mask, max_side):
    h, w = img.shape[:2]
    s = min(1.0, max_side / float(max(h, w)))
    if s < 1.0:
        img = cv2.resize(img, (int(round(w * s)), int(round(h * s))), interpolation=cv2.INTER_AREA)
        mask = cv2.resize(mask, (img.shape[1], img.shape[0]), interpolation=cv2.INTER_NEAREST)
    return img, mask


def discover_pairs(uploads: Path, max_images: int, max_side: int, rng):
    pairs = []
    for mp in sorted(uploads.glob("*_mask.png")):
        stem = mp.name[: -len("_mask.png")]
        ip = next((uploads / (stem + e) for e in _IMG_EXTS if (uploads / (stem + e)).exists()), None)
        if ip is None:
            continue
        img, m = cv2.imread(str(ip), cv2.IMREAD_COLOR), cv2.imread(str(mp), cv2.IMREAD_GRAYSCALE)
        if img is None or m is None:
            continue
        m = (cv2.resize(m, (img.shape[1], img.shape[0]), interpolation=cv2.INTER_NEAREST)
             if m.shape != img.shape[:2] else m)
        img, m = _cap(img, (m > 127).astype(np.uint8), max_side)
        if int(skeletonize(m > 0).sum()) >= 80:       # need a real crack to test on
            pairs.append((stem, img, m))
    rng.shuffle(pairs)
    return pairs[:max_images]


def _random_walk(rng, start, angle, n_steps, step=5.0, jitter=0.22):
    pts, p, a = [np.array(start, float)], np.array(start, float), angle
    for _ in range(n_steps):
        a += rng.normal(0, jitter)
        p = p + step * np.array([math.cos(a), math.sin(a)])
        pts.append(p.copy())
    return np.round(np.array(pts)).astype(np.int32)


def make_synthetic_pair(rng, size=(768, 1024)):
    """Textured concrete-like image with random-walk cracks (stand-in when no uploads exist)."""
    h, w = size
    tex = np.zeros((h, w), np.float32)
    for sigma, wt in ((1.0, 0.5), (3.0, 0.8), (8.0, 1.0), (20.0, 0.8)):
        n = rng.normal(0, 1, (h, w)).astype(np.float32)
        n = cv2.GaussianBlur(n, (0, 0), sigma)
        tex += wt * n / (n.std() + 1e-6)
    tex = (tex - tex.min()) / (tex.max() - tex.min() + 1e-6)
    gray = 120 + 90 * tex
    for _ in range(300):                                   # pits / speckle
        cv2.circle(gray, (int(rng.integers(0, w)), int(rng.integers(0, h))), int(rng.integers(1, 4)),
                   float(rng.integers(60, 110)), -1)
    img = np.stack([gray * 0.92, gray * 0.97, gray], -1).clip(0, 255).astype(np.uint8)
    mask = np.zeros((h, w), np.uint8)
    for _ in range(int(rng.integers(2, 4))):
        start = (int(rng.integers(100, w - 100)), int(rng.integers(100, h - 100)))
        ang = float(rng.uniform(0, 2 * math.pi))
        main = _random_walk(rng, start, ang, int(rng.integers(50, 90)))
        paths = [main]
        for _b in range(int(rng.integers(1, 3))):
            k = int(rng.integers(10, len(main) - 10))
            paths.append(_random_walk(rng, main[k], ang + rng.choice([-1, 1]) * rng.uniform(0.6, 1.0),
                                      int(rng.integers(20, 45))))
        thick = int(rng.integers(2, 5))
        for p in paths:
            cv2.polylines(mask, [p.reshape(-1, 1, 2)], False, 1, thick)
    soft = cv2.GaussianBlur(mask.astype(np.float32), (0, 0), 0.8)
    img = (img * (1 - 0.65 * soft[..., None])).clip(0, 255).astype(np.uint8)
    return img, mask


# ------------------------------------------------------------------ revisit synth
def random_camera(h, w, rng):
    ang, sc = rng.uniform(-6, 6), rng.uniform(0.94, 1.06)
    A = np.vstack([cv2.getRotationMatrix2D((w / 2, h / 2), ang, sc), [0, 0, 1]])
    A[0, 2] += rng.uniform(-0.03, 0.03) * w
    A[1, 2] += rng.uniform(-0.03, 0.03) * h
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    jit = (rng.uniform(-0.015, 0.015, (4, 2)) * [w, h]).astype(np.float32)
    P = cv2.getPerspectiveTransform(src, src + jit)
    return P @ A


def apply_revisit(img, mask, rng, H=None):
    h, w = mask.shape
    H = random_camera(h, w, rng) if H is None else H
    out = cv2.warpPerspective(img, H, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    m = cv2.warpPerspective(mask, H, (w, h), flags=cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT)
    out = out.astype(np.float32) * rng.uniform(0.75, 1.25) + rng.uniform(-25, 25)
    sig = rng.uniform(0.0, 1.0)
    if sig > 0.3:
        out = cv2.GaussianBlur(out, (0, 0), sig)
    out += rng.normal(0, 2.0, out.shape)
    return out.clip(0, 255).astype(np.uint8), m


def _endpoints(skel, margin=25):
    nb = cv2.filter2D(skel.astype(np.uint8), -1, _K8, borderType=cv2.BORDER_CONSTANT)
    ys, xs = np.nonzero(skel & (nb == 1))
    h, w = skel.shape
    return [(int(x), int(y)) for x, y in zip(xs, ys) if margin < x < w - margin and margin < y < h - margin]


def _trace_back(skel, pt, steps=12):
    seen, cur = {pt}, pt
    for _ in range(steps):
        x, y = cur
        nxt = None
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                q = (x + dx, y + dy)
                if q != cur and q not in seen and 0 <= q[1] < skel.shape[0] and 0 <= q[0] < skel.shape[1] and skel[q[1], q[0]]:
                    nxt = q
                    break
            if nxt:
                break
        if nxt is None:
            break
        seen.add(nxt)
        cur = nxt
    return cur, len(seen) - 1


def grow_endpoints(img, mask, rng, tol_px, n_ext=4):
    """Extend up to n_ext crack endpoints. Returns (img2, mask2, gt_new_length_px) or None."""
    skel = skeletonize(mask > 0)
    eps = _endpoints(skel)
    if not eps:
        return None
    rng.shuffle(eps)
    h, w = mask.shape
    dt = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    thick_mask, line_mask = np.zeros_like(mask), np.zeros_like(mask)
    used = 0
    for pt in eps:
        if used >= n_ext:
            break
        back, k = _trace_back(skel, pt)
        if k < 6:
            continue
        ang = math.atan2(pt[1] - back[1], pt[0] - back[0])
        path = _random_walk(rng, pt, ang, int(rng.integers(8, 18)), step=5.0, jitter=0.10)
        path = path[(path[:, 0] > 2) & (path[:, 0] < w - 3) & (path[:, 1] > 2) & (path[:, 1] < h - 3)]
        if len(path) < 4:
            continue
        thick = max(2, int(round(2 * dt[pt[1], pt[0]] - 1)))
        cv2.polylines(thick_mask, [path.reshape(-1, 1, 2)], False, 1, thick)
        cv2.polylines(line_mask, [path.reshape(-1, 1, 2)], False, 1, 1)
        used += 1
    if used == 0:
        return None
    kt = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * tol_px + 1, 2 * tol_px + 1))
    near_old = cv2.dilate(skel.astype(np.uint8), kt) > 0
    gt_new = int(((line_mask > 0) & ~near_old).sum())
    mask2 = ((mask > 0) | (thick_mask > 0)).astype(np.uint8)
    img2 = img.copy()
    sel = thick_mask > 0
    img2[sel] = (img2[sel].astype(np.float32) * 0.35).astype(np.uint8)
    return img2, mask2, gt_new


def widen(img, mask, radius):
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    m2 = (cv2.dilate(mask, k) > 0).astype(np.uint8)
    img2 = img.copy()
    sel = (m2 > 0) & (mask == 0)
    img2[sel] = (img2[sel].astype(np.float32) * 0.4).astype(np.uint8)
    skel = skeletonize(mask > 0)

    def mean_w(m):
        dt = cv2.distanceTransform(m, cv2.DIST_L2, 5)
        return float(np.maximum(2 * dt - 1, 1.0)[skel].mean())
    return img2, m2, mean_w(m2) / mean_w(mask)


# ------------------------------------------------------------------------ tests
def _pct(x):
    return 100.0 * x


def _mean(xs):
    return float(np.mean(xs)) if len(xs) else float("nan")


def test_null(pairs, rng, cfg, false_growth_pct):
    rows = []
    for _, img, m in pairs:
        cimg, cm = apply_revisit(img, m, rng)
        t = time.perf_counter()
        r = detect_change(img, m, cimg, cm, cfg, render_overlay=False)
        ms = (time.perf_counter() - t) * 1e3
        ok = r.status == "ok"
        row = {"ok": ok, "ms": ms, "inliers": r.registration.get("n_inliers"), "method": r.registration.get("method")}
        if ok:
            cm_ = r.change_metrics
            prev_len = max(cm_["prev_length_px"], 1.0)
            row["new_ratio_pct"] = 100.0 * cm_["new_crack_length_px"] / prev_len
            row["false_growth"] = row["new_ratio_pct"] > false_growth_pct
            row["wr"] = cm_["width_ratio"]
        rows.append(row)
    oks = [r for r in rows if r["ok"]]
    return {
        "n": len(rows),
        "registration_success_pct": _pct(len(oks) / max(len(rows), 1)),
        "sift_share_pct": _pct(sum(r["method"] == "sift" for r in oks) / max(len(oks), 1)),
        "mean_inliers": _mean([r["inliers"] for r in oks if r["inliers"] is not None]),
        "false_growth_pct": _pct(_mean([float(r["false_growth"]) for r in oks])),
        "mean_new_length_pct_of_prev": _mean([r["new_ratio_pct"] for r in oks]),
        "mean_width_ratio": _mean([r["wr"] for r in oks if r.get("wr") is not None]),
        "mean_latency_ms": _mean([r["ms"] for r in rows]),
    }


def test_growth(pairs, rng, cfg):
    errs, rels, ok_n, tried, ms_all = [], [], 0, 0, []
    for _, img, m in pairs:
        g = grow_endpoints(img, m, rng, cfg.tolerance_px)
        if g is None:
            continue
        tried += 1
        img2, m2, gt = g
        cimg, cm = apply_revisit(img2, m2, rng)
        t = time.perf_counter()
        r = detect_change(img, m, cimg, cm, cfg, render_overlay=False)
        ms_all.append((time.perf_counter() - t) * 1e3)
        if r.status != "ok":
            continue
        ok_n += 1
        det = r.change_metrics["new_crack_length_px"]
        errs.append(abs(det - gt))
        rels.append(100.0 * abs(det - gt) / max(gt, 1))
    return {"n": tried, "registered": ok_n, "growth_length_mae_px": _mean(errs),
            "growth_length_rel_error_pct": _mean(rels), "median_rel_error_pct": float(np.median(rels)) if rels else float("nan"),
            "mean_latency_ms": _mean(ms_all)}


def test_widen(pairs, rng, cfg, radius):
    errs, ok_n, skipped = [], 0, 0
    for _, img, m in pairs:
        img2, m2, gt_ratio = widen(img, m, radius)
        cimg, cm = apply_revisit(img2, m2, rng)
        r = detect_change(img, m, cimg, cm, cfg, render_overlay=False)
        if r.status != "ok":
            continue
        ok_n += 1
        wr = r.change_metrics["width_ratio"]
        if wr is None:
            skipped += 1
            continue
        errs.append(100.0 * abs(wr - gt_ratio) / gt_ratio)
    return {"n": len(pairs), "registered": ok_n, "ratio_evaluated": len(errs), "ratio_unavailable": skipped,
            "widening_ratio_error_pct": _mean(errs)}


def test_forecaster(rng, n_trials, thr=0.40, noise_mm=0.01):
    cfg = ForecastConfig()
    out = {}
    for k in (4, 5):
        done = ok = covered = bounded = 0
        mae, widths = [], []
        while done < n_trials:
            w0, s = rng.uniform(0.08, 0.20), rng.uniform(0.005, 0.020)          # mm, mm per 30 d
            gaps = rng.uniform(30, 90, k - 1)
            days = np.concatenate([[0.0], np.cumsum(gaps)])
            if w0 + s * days[-1] / 30.0 >= 0.9 * thr:
                continue                                                         # already (nearly) failed
            done += 1
            y = w0 + s * days / 30.0 + rng.normal(0, noise_mm, k)
            t0 = np.datetime64("2025-01-01")
            hist = [{"timestamp": (t0 + np.timedelta64(int(d), "D")).astype("datetime64[s]").astype(object),
                     "measurements": {"max_width_mm": float(v)}} for d, v in zip(days, y)]
            res = forecast_trend(hist, cfg)
            if res["status"] != "ok":
                continue
            ok += 1
            true_from_last = (thr - w0) / s * 30.0 - days[-1]
            d = res["days_from_last_visit"]
            mae.append(abs(d["expected"] - true_from_last))
            lo, hi = d["earliest"], d["latest"]
            covered += int(lo - 1e-6 <= true_from_last and (hi is None or true_from_last <= hi + 1e-6))
            if hi is not None:
                bounded += 1
                widths.append(hi - lo)
        out[f"{k}_visits"] = {
            "trials": n_trials, "forecast_ok_pct": _pct(ok / n_trials),
            "crossing_date_mae_days": _mean(mae), "median_abs_err_days": float(np.median(mae)) if mae else float("nan"),
            "interval_coverage_pct": _pct(covered / max(ok, 1)),
            "bounded_interval_pct": _pct(bounded / max(ok, 1)),
            "median_bounded_width_days": float(np.median(widths)) if widths else float("nan"),
        }
    return out


# --------------------------------------------------------------------------- CLI
def _fmt(v):
    return "n/a" if (isinstance(v, float) and math.isnan(v)) else (f"{v:.2f}" if isinstance(v, float) else str(v))


def _print_table(title, rows):
    print(f"\n{title}")
    width = max(len(k) for k, _ in rows)
    print("  " + "-" * (width + 16))
    for k, v in rows:
        print(f"  {k:<{width}}  {_fmt(v):>12}")
    print("  " + "-" * (width + 16))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--uploads-dir", default=str(ROOT / "uploads"))
    ap.add_argument("--max-images", type=int, default=20)
    ap.add_argument("--max-side", type=int, default=1024)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--synthetic-demo", type=int, default=0,
                    help="generate N synthetic crack images instead of (or when no) uploads pairs are found")
    ap.add_argument("--false-growth-pct", type=float, default=5.0,
                    help="null test: new length above this %% of previous length counts as false growth")
    ap.add_argument("--widen-radius", type=int, default=1)
    ap.add_argument("--forecast-trials", type=int, default=300)
    ap.add_argument("--json", default=None, help="write all results to this JSON file")
    a = ap.parse_args(argv)

    rng = np.random.default_rng(a.seed)
    uploads = Path(a.uploads_dir)
    pairs, source = [], "uploads"
    if a.synthetic_demo <= 0 and uploads.is_dir():
        pairs = discover_pairs(uploads, a.max_images, a.max_side, rng)
    if not pairs:
        n = a.synthetic_demo or 0
        if n <= 0:
            print(f"No image/{{stem}}_mask.png pairs found in {uploads}. Re-run with --synthetic-demo N "
                  "to use generated stand-ins.", file=sys.stderr)
            return 2
        pairs = [(f"synthetic_{i:02d}", *make_synthetic_pair(rng)) for i in range(n)]
        source = "SYNTHETIC STAND-INS (not real photos)"
    print(f"InfraScan progression benchmark | source: {source} | pairs: {len(pairs)} | seed: {a.seed}")

    cfg = ChangeDetectorConfig()
    results = {"source": source, "n_pairs": len(pairs), "seed": a.seed}
    r1 = test_null(pairs, rng, cfg, a.false_growth_pct)
    _print_table("TEST 1  Null-change invariance (camera warp + lighting + blur, NO growth)", [
        ("Image pairs", r1["n"]), ("Registration success rate (%)", r1["registration_success_pct"]),
        ("  of which SIFT (%)", r1["sift_share_pct"]), ("Mean RANSAC inliers (SIFT)", r1["mean_inliers"]),
        (f"False growth rate (% pairs > {a.false_growth_pct:g}% new length)", r1["false_growth_pct"]),
        ("Mean spurious new length (% of prev)", r1["mean_new_length_pct_of_prev"]),
        ("Mean width ratio (ideal 1.00)", r1["mean_width_ratio"]), ("Mean latency (ms, this machine)", r1["mean_latency_ms"])])
    r2 = test_growth(pairs, rng, cfg)
    _print_table("TEST 2a Known growth (endpoint extension + camera warp)", [
        ("Pairs with extendable endpoints", r2["n"]), ("Registered", r2["registered"]),
        ("Growth-length MAE (px)", r2["growth_length_mae_px"]),
        ("Growth-length relative error (%)", r2["growth_length_rel_error_pct"]),
        ("  median relative error (%)", r2["median_rel_error_pct"]), ("Mean latency (ms)", r2["mean_latency_ms"])])
    r3 = test_widen(pairs, rng, cfg, a.widen_radius)
    _print_table(f"TEST 2b Known widening (dilate r={a.widen_radius} px + camera warp)", [
        ("Pairs", r3["n"]), ("Registered", r3["registered"]), ("Width ratio evaluated", r3["ratio_evaluated"]),
        ("Width ratio unavailable (too few points)", r3["ratio_unavailable"]),
        ("Widening-ratio error (%)", r3["widening_ratio_error_pct"])])
    r4 = test_forecaster(rng, a.forecast_trials)
    for key, v in r4.items():
        _print_table(f"TEST 3  Forecaster sanity, {key.replace('_', ' ')} (threshold 0.40 mm, noise 0.01 mm)", [
            ("Trials", v["trials"]), ("Forecast produced (%)", v["forecast_ok_pct"]),
            ("Crossing-date MAE (days)", v["crossing_date_mae_days"]),
            ("  median abs error (days)", v["median_abs_err_days"]),
            ("95% interval coverage (%)", v["interval_coverage_pct"]),
            ("Intervals with a finite upper bound (%)", v["bounded_interval_pct"]),
            ("  median finite interval width (days)", v["median_bounded_width_days"])])
    results.update(null_change=r1, known_growth=r2, known_widening=r3, forecaster=r4)
    if a.json:
        Path(a.json).write_text(json.dumps(results, indent=2, default=float), encoding="utf-8")
        print(f"\nResults written to {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
