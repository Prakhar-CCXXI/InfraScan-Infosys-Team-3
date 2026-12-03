#!/usr/bin/env python
"""Calibrate + evaluate U-Net uncertainty. Standalone: needs only uncertainty_engine.py next to it
(no backend / FastAPI imports).  Writes calibration.json.

Colab T4 (GT masks, full calibration):
    !pip -q install segmentation-models-pytorch
    !python calibrate_and_eval.py --unet-ckpt unet.pth --images-dir val/images --masks-dir val/masks \
        --device auto --out calibration.json
Local CPU smoke test (no GT):   python data\\ml\\uncertainty\\calibrate_and_eval.py --onnx unet.onnx --uploads-dir uploads
No model/data at all:           python data\\ml\\uncertainty\\calibrate_and_eval.py --selftest

Method (split val into calibration / held-out test, seeded):
  * temperature T      : minimise pixel NLL of sigmoid(z/T) on a uniform pixel sample of the cal split
  * conformal lambda   : conformal risk control on per-image pixel FNR (monotone loss in the threshold):
                         largest lambda with n/(n+1)*mean_i FNR_i(lambda) + 1/(n+1) <= alpha
  * tau                : smallest image_uncertainty cut-off that escalates <= --max-escalation of cal images
  * report (TEST split): ECE before/after, error AUROC, Dice base / TTA-all / selective TTA, FNR per preset
The conformal guarantee is on EXPECTED per-image pixel FNR and only holds for data exchangeable with the cal split.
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
from scipy import optimize, stats

try:
    from data.ml.uncertainty.uncertainty_engine import UncertaintyConfig, compute_uncertainty, sigmoid
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from uncertainty_engine import UncertaintyConfig, compute_uncertainty, sigmoid

MEAN = np.array([0.485, 0.456, 0.406], np.float32)
STD = np.array([0.229, 0.224, 0.225], np.float32)
IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


# ------------------------------------------------------------------ backends
class TorchBackend:
    name = "torch"

    def __init__(self, ckpt: str, device: str):
        import torch
        import segmentation_models_pytorch as smp
        self.torch = torch
        self.dev = ("cuda" if torch.cuda.is_available() else "cpu") if device == "auto" else device
        sd = torch.load(ckpt, map_location="cpu")
        if isinstance(sd, torch.nn.Module):
            model = sd
        else:
            if isinstance(sd, dict):
                for k in ("state_dict", "model_state_dict", "model"):
                    if isinstance(sd.get(k), dict):
                        sd = sd[k]
                        break
            sd = {k[7:] if k.startswith("module.") else k: v for k, v in sd.items()}
            model = smp.Unet("resnet34", encoder_weights=None, in_channels=3, classes=1)
            model.load_state_dict(sd, strict=True)
        self.model = model.to(self.dev).eval()

    def logits(self, x: np.ndarray) -> np.ndarray:
        with self.torch.no_grad():
            y = self.model(self.torch.from_numpy(x).to(self.dev))
        return y.float().cpu().numpy()[:, 0]

    def sync(self):
        if self.dev == "cuda":
            self.torch.cuda.synchronize()


class OrtBackend:
    name = "onnxruntime-cpu"

    def __init__(self, path: str):
        import onnxruntime as ort
        self.sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
        self.inp = self.sess.get_inputs()[0].name
        self._prob = None

    def logits(self, x: np.ndarray) -> np.ndarray:
        outs = [np.asarray(self.sess.run(None, {self.inp: x[i:i + 1]})[0]) for i in range(len(x))]
        out = np.concatenate(outs)[:, 0]
        if self._prob is None:
            self._prob = bool(out.min() >= 0 and out.max() <= 1)
        if self._prob:
            p = np.clip(out, 1e-6, 1 - 1e-6)
            out = np.log(p / (1 - p))
        return out.astype(np.float32)

    def sync(self):
        pass


# ------------------------------------------------------------------ data
def load_rgb(path: Path, size: int) -> np.ndarray:
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise IOError(path)
    return cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2RGB), (size, size), interpolation=cv2.INTER_AREA)


def to_nchw(rgb_batch):
    a = (np.stack(rgb_batch).astype(np.float32) / 255.0 - MEAN) / STD
    return np.ascontiguousarray(a.transpose(0, 3, 1, 2))


def find_mask(masks_dir: Path, stem: str):
    for suf in (".png", ".jpg", ".bmp", "_mask.png", "_mask.jpg", ".jpeg"):
        p = masks_dir / (stem + suf)
        if p.exists():
            return p
    return None


def discover(images_dir: Path, masks_dir: Path, max_images: int, rng):
    pairs = []
    for ip in sorted(images_dir.iterdir()):
        if ip.suffix.lower() in IMG_EXT:
            mp = find_mask(masks_dir, ip.stem)
            if mp is not None:
                pairs.append((ip, mp))
    rng.shuffle(pairs)
    return pairs[:max_images]


def collect(backend, items, size, batch, rng, with_gt=True):
    """Run base + h/v-flip logits. Returns float16 logits, gt bool, timing dict."""
    L0, Lt, GT = [], [], []
    t_base = t_extra = 0.0
    for i in range(0, len(items), batch):
        chunk = items[i:i + batch]
        rgb = [load_rgb(ip if with_gt else ip, size) for ip, _ in chunk]
        x = to_nchw(rgb)
        backend.sync(); t = time.perf_counter()
        z0 = backend.logits(x)
        backend.sync(); t_base += time.perf_counter() - t
        t = time.perf_counter()
        zh = backend.logits(np.ascontiguousarray(x[..., ::-1]))[..., ::-1]
        zv = backend.logits(np.ascontiguousarray(x[..., ::-1, :]))[..., ::-1, :]
        backend.sync(); t_extra += time.perf_counter() - t
        L0.append(z0.astype(np.float16))
        Lt.append(((z0 + zh + zv) / 3.0).astype(np.float16))
        if with_gt:
            for _, mp in chunk:
                m = cv2.imread(str(mp), cv2.IMREAD_GRAYSCALE)
                m = cv2.resize(m, (size, size), interpolation=cv2.INTER_NEAREST)
                GT.append(m > (127 if m.max() > 1 else 0))
        print(f"  inferred {min(i + batch, len(items))}/{len(items)}", end="\r", flush=True)
    print()
    n = len(items)
    return (np.concatenate(L0), np.concatenate(Lt), np.stack(GT) if GT else None,
            {"base_ms_per_img": 1e3 * t_base / n, "tta_extra_ms_per_img": 1e3 * t_extra / n})


# ------------------------------------------------------------------ metrics
def softplus(a):
    return np.logaddexp(0.0, a)


def fit_temperature(L, GT, idx, rng, frac=0.03):
    zs, ys = [], []
    for i in idx:
        sel = rng.random(L[i].shape) < frac
        zs.append(L[i][sel].astype(np.float64)); ys.append(GT[i][sel].astype(np.float64))
    z, y = np.concatenate(zs), np.concatenate(ys)
    nll = lambda logT: float(np.mean(softplus(z / math.exp(logT)) - y * (z / math.exp(logT))))  # noqa: E731
    res = optimize.minimize_scalar(nll, bounds=(math.log(0.25), math.log(8.0)), method="bounded")
    return float(math.exp(res.x)), nll(0.0), float(res.fun)


def ece(L, GT, idx, T, rng, frac=0.03, bins=15):
    ps, ys = [], []
    for i in idx:
        sel = rng.random(L[i].shape) < frac
        ps.append(sigmoid(L[i][sel].astype(np.float32) / T)); ys.append(GT[i][sel])
    p, y = np.concatenate(ps), np.concatenate(ys).astype(np.float64)
    edges = np.linspace(0, 1, bins + 1)
    b = np.clip(np.digitize(p, edges[1:-1]), 0, bins - 1)
    tot = 0.0
    for k in range(bins):
        m = b == k
        if m.any():
            tot += m.mean() * abs(p[m].mean() - y[m].mean())
    return float(tot)


def dice(pred, gt):
    s = pred.sum() + gt.sum()
    return 1.0 if s == 0 else 2.0 * float((pred & gt).sum()) / float(s)


def auroc(score, label):
    score, label = np.asarray(score, float), np.asarray(label, bool)
    npos, nneg = label.sum(), (~label).sum()
    if npos == 0 or nneg == 0:
        return float("nan")
    r = stats.rankdata(score)
    return float((r[label].sum() - npos * (npos + 1) / 2) / (npos * nneg))


def conformal_lambdas(L, GT, idx, T, alphas, min_gt_px=50):
    grid = np.round(np.arange(0.02, 0.951, 0.01), 3)
    fnr = []
    for i in idx:
        g = GT[i]
        if g.sum() < min_gt_px:
            continue
        pg = np.sort(sigmoid(L[i][g].astype(np.float32) / T))
        fnr.append(np.searchsorted(pg, grid, side="left") / len(pg))   # fraction of GT crack px with p < lambda
    fnr = np.array(fnr)
    n = len(fnr)
    risk = fnr.mean(0)
    out = {}
    for name, a in alphas.items():
        ok = np.nonzero(n / (n + 1.0) * risk + 1.0 / (n + 1.0) <= a)[0]
        lam = float(grid[ok[-1]]) if ok.size else float(grid[0])
        out[name] = {"alpha": a, "unet_thr": lam, "t_out": lam, "t_in_cap": lam,
                     "cal_risk": round(float(risk[np.searchsorted(grid, lam)]), 4), "cal_images": n,
                     "alpha_reachable": bool(ok.size)}
    return out


def pick_tau(u, max_esc):
    for c in np.unique(u):
        if c > 0 and float((u >= c).mean()) <= max_esc:
            return float(c)
    return float(u.max() + 1e-4) if len(u) else 0.4


def image_uncertainties(L, idx, cfg):
    return np.array([compute_uncertainty(L[i].astype(np.float32), cfg)[1]["image_uncertainty"] for i in idx])


# ------------------------------------------------------------------ main flows
def run_calibration(L0, Lt, GT, timing, args, rng):
    n = len(L0)
    perm = rng.permutation(n)
    ncal = max(2, int(round(args.cal_frac * n)))
    cal, test = perm[:ncal], perm[ncal:]
    if len(test) < 2:
        test = cal
        print("WARNING: too few images for a held-out split; evaluating on the calibration images.")
    alphas = dict(kv.split("=") for kv in args.alphas.split(","))
    alphas = {k: float(v) for k, v in alphas.items()}
    fit_idx = np.arange(n) if args.refit_all else cal

    T, nll0, nll1 = fit_temperature(L0, GT, fit_idx, rng)
    cfg_T = UncertaintyConfig(temperature=T, calibrated=True)
    presets = conformal_lambdas(L0, GT, fit_idx, T, alphas)
    u_cal = image_uncertainties(L0, fit_idx, cfg_T)
    tau = pick_tau(u_cal, args.max_escalation)
    high = max(float(np.quantile(u_cal, 0.95)), tau)
    cfg = UncertaintyConfig(temperature=T, calibrated=True, tau=tau, high_uncertainty=min(high, 1.0), presets=presets)

    # ---- held-out report
    e0, e1 = ece(L0, GT, test, 1.0, rng), ece(L0, GT, test, T, rng)
    u = image_uncertainties(L0, test, cfg)
    d_base = np.array([dice(L0[i] > 0, GT[i]) for i in test])
    d_tta = np.array([dice(Lt[i] > 0, GT[i]) for i in test])
    esc = u >= tau
    d_sel = np.where(esc, d_tta, d_base)
    has = np.array([GT[i].any() for i in test])
    fail = d_base < args.fail_dice
    auc = auroc(u[has], fail[has])
    rho = float(stats.spearmanr(u[has], 1 - d_base[has]).statistic) if has.sum() > 2 else float("nan")
    rows = {}
    for name, v in presets.items():
        fn, dc, pr = [], [], []
        for i in test:
            pm = sigmoid(L0[i].astype(np.float32) / T) >= v["unet_thr"]
            if GT[i].sum() >= 50:
                fn.append(float((GT[i] & ~pm).sum()) / GT[i].sum())
            dc.append(dice(pm, GT[i])); pr.append(float((pm & GT[i]).sum()) / max(pm.sum(), 1))
        rows[name] = {"alpha": v["alpha"], "unet_thr": v["unet_thr"], "test_fnr": float(np.mean(fn)),
                      "test_dice": float(np.mean(dc)), "test_precision": float(np.mean(pr))}
    rep = {
        "n_images": n, "n_cal": int(len(fit_idx)), "n_test": int(len(test)), "temperature": T,
        "nll_before": nll0, "nll_after": nll1, "ece_before": e0, "ece_after": e1,
        "tau": tau, "escalation_pct_test": 100.0 * float(esc.mean()), "error_auroc": auc, "spearman_u_vs_1_minus_dice": rho,
        "fail_dice_threshold": args.fail_dice, "dice_base": float(d_base.mean()), "dice_tta_all": float(d_tta.mean()),
        "dice_selective_tta": float(d_sel.mean()),
        "dice_gain_on_escalated": float((d_tta - d_base)[esc].mean()) if esc.any() else float("nan"),
        "latency_base_ms": timing["base_ms_per_img"], "latency_tta_extra_ms_if_escalated": timing["tta_extra_ms_per_img"],
        "latency_mean_selective_ms": timing["base_ms_per_img"] + float(esc.mean()) * timing["tta_extra_ms_per_img"],
        "presets": rows,
    }
    cfg.metadata = {k: (round(v, 5) if isinstance(v, float) else v) for k, v in rep.items() if k != "presets"}
    return cfg, rep


def f(v, nd=4):
    return "n/a" if (isinstance(v, float) and math.isnan(v)) else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def print_report(rep, backend_name):
    print(f"\n=== InfraScan U-Net uncertainty report | backend: {backend_name} ===")
    print(f"images: {rep['n_images']} (fit on {rep['n_cal']}, held-out test {rep['n_test']})")
    rows = [("Temperature T", rep["temperature"]), ("Pixel NLL before -> after", f"{rep['nll_before']:.5f} -> {rep['nll_after']:.5f}"),
            ("ECE before (T=1) [test]", rep["ece_before"]), ("ECE after  (T fit) [test]", rep["ece_after"]),
            ("tau (escalation cut-off)", rep["tau"]), ("Escalation rate [test] (%)", rep["escalation_pct_test"]),
            (f"Error AUROC (fail = Dice<{rep['fail_dice_threshold']})", rep["error_auroc"]),
            ("Spearman(u, 1-Dice)", rep["spearman_u_vs_1_minus_dice"]),
            ("Dice  base", rep["dice_base"]), ("Dice  TTA on all images", rep["dice_tta_all"]),
            ("Dice  selective TTA (escalated only)", rep["dice_selective_tta"]),
            ("Dice gain on escalated images", rep["dice_gain_on_escalated"]),
            ("Latency base (ms/img)", rep["latency_base_ms"]), ("Latency +TTA when escalated (ms)", rep["latency_tta_extra_ms_if_escalated"]),
            ("Latency mean with selective TTA (ms)", rep["latency_mean_selective_ms"])]
    w = max(len(k) for k, _ in rows)
    for k, v in rows:
        print(f"  {k:<{w}}  {f(v) if not isinstance(v, str) else v:>20}")
    print("\n  Conformal presets (held-out test)   alpha  lambda  test_FNR  test_Dice  precision")
    for name, r in rep["presets"].items():
        print(f"    {name:<10}                        {r['alpha']:.2f}   {r['unet_thr']:.2f}    {r['test_fnr']:.3f}     {r['test_dice']:.3f}      {r['test_precision']:.3f}")


def run_smoke(backend, uploads: Path, size, cfg, max_images, rng):
    skip = ("_mask", "_overlay", "_change", "_cam", "_gradcam", "_seg")
    files = [p for p in sorted(uploads.iterdir()) if p.suffix.lower() in IMG_EXT and not any(s in p.stem for s in skip)]
    rng.shuffle(files)
    items = [(p, None) for p in files[:max_images]]
    if not items:
        sys.exit(f"no images found in {uploads}")
    print(f"smoke test on {len(items)} uploads | calibration: {'yes (T=%.3f, tau=%.3f)' % (cfg.temperature, cfg.tau) if cfg.calibrated else 'NO (defaults; numbers are indicative only)'}")
    L0, Lt, _, timing = collect(backend, items, size, 1, rng, with_gt=False)
    u = np.array([compute_uncertainty(L0[i].astype(np.float32), cfg)[1] for i in range(len(L0))], dtype=object)
    uu = np.array([m["image_uncertainty"] for m in u])
    esc = uu >= cfg.tau
    flips = np.array([float(((L0[i] > 0) != (Lt[i] > 0)).mean()) for i in range(len(L0))])
    print(f"  image_uncertainty  mean {uu.mean():.3f}  median {np.median(uu):.3f}  p90 {np.quantile(uu, .9):.3f}  max {uu.max():.3f}")
    print(f"  would escalate     {100 * esc.mean():.1f}%  (tau={cfg.tau:.3f})")
    print(f"  mask pixels changed by TTA: mean {100 * flips.mean():.3f}% (escalated: {100 * flips[esc].mean() if esc.any() else float('nan'):.3f}%)")
    print(f"  latency            base {timing['base_ms_per_img']:.0f} ms | TTA extra {timing['tta_extra_ms_per_img']:.0f} ms | "
          f"mean selective {timing['base_ms_per_img'] + esc.mean() * timing['tta_extra_ms_per_img']:.0f} ms")


def synthetic_selftest(args, rng):
    """No model, no data: synthetic over-confident logits with known T_true, to validate the maths."""
    n, s, T_true = 160, 128, 2.2
    L0, Lt, GT = [], [], []
    for _ in range(n):
        g = np.zeros((s, s), np.uint8)
        for _c in range(int(rng.integers(0, 3))):
            pts = np.cumsum(rng.normal(0, 6, (25, 2)), 0) + rng.uniform(20, s - 20, 2)
            cv2.polylines(g, [pts.astype(np.int32).reshape(-1, 1, 2)], False, 1, int(rng.integers(2, 4)))
        margin = (2 * g.astype(np.float32) - 1) * 2.0
        hard = rng.uniform(0.1, 0.9)                                  # per-image difficulty
        noise = lambda: cv2.GaussianBlur(rng.normal(0, 1, (s, s)).astype(np.float32), (0, 0), 1.5) * 3.0 * hard  # noqa: E731
        z_true = margin + noise()
        p_true = 1 / (1 + np.exp(-z_true))
        GT.append(rng.random((s, s)) < p_true if g.any() else np.zeros((s, s), bool))   # labels drawn from calibrated p
        z0 = z_true * T_true + rng.normal(0, 0.6, (s, s)).astype(np.float32)           # over-confident model
        views = [z0] + [z_true * T_true + rng.normal(0, 0.6, (s, s)).astype(np.float32) for _ in range(2)]
        L0.append(z0.astype(np.float16)); Lt.append((sum(views) / 3).astype(np.float16))
    print(f"SELFTEST: synthetic over-confident logits, injected T_true={T_true}")
    return np.stack(L0), np.stack(Lt), np.stack(GT), {"base_ms_per_img": 0.0, "tta_extra_ms_per_img": 0.0}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--unet-ckpt"); ap.add_argument("--onnx")
    ap.add_argument("--images-dir"); ap.add_argument("--masks-dir"); ap.add_argument("--uploads-dir")
    ap.add_argument("--device", default="auto"); ap.add_argument("--out", default="calibration.json")
    ap.add_argument("--size", type=int, default=512); ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--max-images", type=int, default=800); ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--cal-frac", type=float, default=0.5)
    ap.add_argument("--alphas", default="strict=0.30,balanced=0.20,sensitive=0.10")
    ap.add_argument("--max-escalation", type=float, default=0.25)
    ap.add_argument("--fail-dice", type=float, default=0.60)
    ap.add_argument("--refit-all", action="store_true", help="after reporting on the split, fit the shipped values on ALL images")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    rng = np.random.default_rng(a.seed)

    if a.selftest:
        L0, Lt, GT, timing = synthetic_selftest(a, rng); name = "synthetic"
    else:
        if not (a.unet_ckpt or a.onnx):
            ap.error("need --unet-ckpt (Colab) or --onnx (local CPU), or --selftest")
        backend = TorchBackend(a.unet_ckpt, a.device) if a.unet_ckpt else OrtBackend(a.onnx)
        name = backend.name + (f"/{backend.dev}" if hasattr(backend, "dev") else "")
        if a.uploads_dir and not a.images_dir:
            cfg = UncertaintyConfig.load(Path(a.out) if Path(a.out).exists() else None)
            run_smoke(backend, Path(a.uploads_dir), a.size, cfg, min(a.max_images, 60), rng)
            return 0
        if not (a.images_dir and a.masks_dir):
            ap.error("calibration needs --images-dir and --masks-dir (or use --uploads-dir for the GT-free smoke test)")
        items = discover(Path(a.images_dir), Path(a.masks_dir), a.max_images, rng)
        if len(items) < 20:
            sys.exit(f"only {len(items)} image/mask pairs found - need at least 20")
        print(f"calibrating on {len(items)} pairs @ {a.size}px with {name}")
        L0, Lt, GT, timing = collect(backend, items, a.size, a.batch_size if a.unet_ckpt else 1, rng)

    cfg, rep = run_calibration(L0, Lt, GT, timing, a, rng)
    print_report(rep, name)
    Path(a.out).write_text(json.dumps(cfg.to_json_dict(), indent=2), encoding="utf-8")
    print(f"\nwrote {a.out}  (copy to data/ml/uncertainty/calibration.json)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
