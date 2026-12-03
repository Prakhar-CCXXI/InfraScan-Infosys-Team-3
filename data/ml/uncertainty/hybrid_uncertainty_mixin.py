"""Uncertainty + flip-TTA escalation for HybridCrackPipeline, as a mixin.

Patch in hybrid_pipeline.py (3 lines):
    from data.ml.uncertainty.hybrid_uncertainty_mixin import UncertaintyTTAMixin
    class HybridCrackPipeline(UncertaintyTTAMixin, <existing bases>):   # mixin FIRST
        ...unchanged...

Flags (all default off => every call goes straight to the legacy method, byte-identical behaviour):
    INFRASCAN_ENABLE_UNCERTAINTY=1   compute metrics from raw logits, collect per-request stats
    INFRASCAN_ENABLE_TTA=1           also run h/v-flip TTA when image_uncertainty >= tau
    INFRASCAN_USE_CONFORMAL_PRESETS=1  additionally feed temperature-calibrated probabilities to the masks
Tiling: _unet_run tiles call _pad_run once per tile, so "uncertain tiles only" falls out for free.
PyTorch self.unet is never modified (Grad-CAM unaffected). Stats are thread-local: call
pipeline.pop_uncertainty() in the same thread right after predict()/_unet_run().
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Optional

import numpy as np

try:
    from .uncertainty_engine import (aggregate_tile_metrics, compute_uncertainty, get_config, should_escalate, sigmoid)
except ImportError:  # pragma: no cover - flat-folder usage
    from uncertainty_engine import (aggregate_tile_metrics, compute_uncertainty, get_config, should_escalate, sigmoid)

logger = logging.getLogger("infrascan.uncertainty.pipeline")
_TRUE = {"1", "true", "yes", "on"}


def _flag(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in _TRUE


def _to_numpy(x: Any) -> np.ndarray:
    if hasattr(x, "detach"):
        x = x.detach().cpu().numpy()
    return np.asarray(x)


class UncertaintyTTAMixin:
    _UNC_PAD_MODE = "reflect"     # match the padding mode of your legacy _pad_run if it differs
    _UNC_MULTIPLE = 32            # U-Net/ResNet34 stride

    # ---- flags -------------------------------------------------------------------------------
    def _unc_on(self) -> bool:
        return _flag("INFRASCAN_ENABLE_UNCERTAINTY") and not getattr(self, "_unc_broken", False)

    def _tta_on(self) -> bool:
        return self._unc_on() and _flag("INFRASCAN_ENABLE_TTA")

    # ---- raw logits (ONNX or PyTorch) ----------------------------------------------------------
    def _ort_to_logits(self, out: np.ndarray) -> np.ndarray:
        mode = os.getenv("INFRASCAN_ONNX_OUTPUT", "auto").strip().lower()
        if mode == "auto":
            if not hasattr(self, "_ort_is_prob"):
                self._ort_is_prob = bool(out.min() >= 0.0 and out.max() <= 1.0)
            is_prob = self._ort_is_prob
        else:
            is_prob = mode == "probs"
        if is_prob:
            p = np.clip(out.astype(np.float32), 1e-6, 1 - 1e-6)
            return np.log(p / (1.0 - p))
        return out.astype(np.float32, copy=False)

    def _pad_logits(self, x: Any) -> np.ndarray:
        """Same input as _pad_run; returns RAW logits cropped to the input size (numpy, model-native NCHW)."""
        xn = _to_numpy(x).astype(np.float32, copy=False)
        h, w = xn.shape[-2:]
        ph, pw = (-h) % self._UNC_MULTIPLE, (-w) % self._UNC_MULTIPLE
        if ph or pw:
            xn = np.pad(xn, [(0, 0)] * (xn.ndim - 2) + [(0, ph), (0, pw)], mode=self._UNC_PAD_MODE)
        xn = np.ascontiguousarray(xn)
        ort = getattr(self, "_unet_ort", None)
        if ort is not None and _flag("INFRASCAN_USE_ONNX"):
            out = self._ort_to_logits(np.asarray(ort.run(None, {ort.get_inputs()[0].name: xn})[0]))
        else:
            import torch
            dev = next(self.unet.parameters()).device
            with torch.no_grad():
                y = self.unet(torch.from_numpy(xn).to(dev))
            if isinstance(y, (list, tuple)):
                y = y[0]
            out = y.float().cpu().numpy()
        return out[..., :h, :w]

    # ---- thread-local stats --------------------------------------------------------------------
    def _unc_tls(self):
        if not hasattr(self, "_unc_local"):
            self._unc_local = threading.local()
        return self._unc_local

    def pop_uncertainty(self) -> Optional[dict]:
        tls = self._unc_tls()
        out, tls.result = getattr(tls, "result", None), None
        return out

    # ---- overrides ---------------------------------------------------------------------------
    def _pad_run(self, x):
        if not self._unc_on():
            return super()._pad_run(x)
        cfg = get_config()
        xn = _to_numpy(x)
        if not hasattr(self, "_unc_legacy_shape"):          # one-time parity / shape probe
            ref = _to_numpy(super()._pad_run(x))
            z_probe = self._pad_logits(xn)
            if ref.size != z_probe.size:
                logger.warning("uncertainty disabled: legacy _pad_run output size %s != logits size %s",
                               ref.shape, z_probe.shape)
                self._unc_broken = True
                return ref
            self._unc_legacy_shape = ref.shape
            logger.info("uncertainty parity vs legacy _pad_run: max|diff|=%.2e",
                        float(np.abs(ref.reshape(-1) - sigmoid(z_probe).reshape(-1)).max()))

        z0 = self._pad_logits(xn)
        _, m = compute_uncertainty(z0, cfg)
        rec = {"metrics": m, "escalated": False, "tta_extra_ms": 0.0, "tta_std": None}
        z = z0
        if self._tta_on() and should_escalate(m, cfg=cfg):
            t0 = time.perf_counter()
            zh = self._pad_logits(np.ascontiguousarray(xn[..., ::-1]))[..., ::-1]
            zv = self._pad_logits(np.ascontiguousarray(xn[..., ::-1, :]))[..., ::-1, :]
            views = np.stack([z0, zh, zv])
            z = views.mean(axis=0)
            pc = sigmoid(views / cfg.temperature)
            cand = (sigmoid(z0 / cfg.temperature) >= cfg.ambiguous_lo)[None]
            std = pc.std(axis=0)
            rec.update(escalated=True, tta_extra_ms=(time.perf_counter() - t0) * 1e3,
                       tta_std=float(std[cand[0]].mean()) if cand.any() else 0.0)
        tls = self._unc_tls()
        if not hasattr(tls, "calls"):
            tls.calls = []
        tls.calls.append(rec)
        t_apply = cfg.temperature if (cfg.calibrated and _flag("INFRASCAN_USE_CONFORMAL_PRESETS")) else 1.0
        return sigmoid(z / t_apply).reshape(self._unc_legacy_shape).astype(np.float32)

    def _unet_run(self, rgb):
        if not self._unc_on():
            return super()._unet_run(rgb)
        tls = self._unc_tls()
        tls.calls, tls.result = [], None
        try:
            out = super()._unet_run(rgb)
            calls = tls.calls
        finally:
            tls.calls = []
        if calls:
            cfg = get_config()
            esc = [c for c in calls if c["escalated"]]
            stds = [c["tta_std"] for c in esc if c["tta_std"] is not None]
            res = aggregate_tile_metrics([c["metrics"] for c in calls])
            res.update(tau=cfg.tau, tta_enabled=self._tta_on(), tta_escalated=bool(esc),
                       tta_tiles_escalated=len(esc), tta_tiles_total=len(calls),
                       tta_extra_ms=round(sum(c["tta_extra_ms"] for c in esc), 1),
                       tta_std=round(float(np.mean(stds)), 5) if stds else None,
                       probs_temperature_applied=bool(cfg.calibrated and _flag("INFRASCAN_USE_CONFORMAL_PRESETS")))
            tls.result = res
        return out
