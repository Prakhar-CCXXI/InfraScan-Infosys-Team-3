# InfraScan AI/ML Model Card & Verified Benchmarks

## 1. Deployed Models
- **Crack Segmentation (Close-Up):** U-Net (ResNet-34 encoder, ONNX CPU runtime) trained on Crack500.
- **Hairline Crack Fallback Classifier:** ConvNeXt-Tiny trained on SDNET2018.
- **Road Surface Defect Detection:** YOLO11s trained on RDD2022 (`D00`, `D10`, `D20`, `D40`).

## 2. Option A — Multi-Visit Progression & Change Detection
- **Registration Success Rate:** 95%
- **False Growth Rate (Static Pairs):** 0%
- **Length Delta Error:** 8.81%
- **Widening Error:** 1.27%
- **Outputs:** Visit-to-visit change overlay (`visuals.change`), growth/widening deltas, and threshold-crossing forecast.

## 3. Option B — Uncertainty Quantification, Calibration & Selective Flip-TTA
Evaluated on **348 Crack500 validation pairs** (174 calibration fit / 174 held-out test, 512px):
- **Temperature Scaling ($T$):** `1.3249`
- **Pixel NLL (before -> after):** `0.05882 -> 0.05478`
- **ECE (before -> after, held-out test):** `0.0129 -> 0.0116`
- **Escalation Threshold ($\tau$):** `0.4590` (`19.54%` escalation rate on test)
- **Error AUROC (`Dice < 0.6`):** `0.8516`
- **Spearman($u$, $1 - \text{Dice}$):** `0.7318`
- **Dice Gain on Escalated Images:** `+0.0231` (`0.7632` base -> `0.7677` selective TTA)
- **Conformal Sensitivity Presets (Held-Out Test FNR <= Target $\alpha$):**
  - `strict` ($\alpha=0.30$, $\lambda=0.82$): `test_FNR = 0.270`, `Dice = 0.748`, `Precision = 0.814`
  - `balanced` ($\alpha=0.20$, $\lambda=0.56$): `test_FNR = 0.172`, `Dice = 0.764`, `Precision = 0.743`
  - `sensitive` ($\alpha=0.10$, $\lambda=0.12$): `test_FNR = 0.064`, `Dice = 0.702`, `Precision = 0.584`

## 4. Deterministic Standards Rule Engine & Verifier
- **Standards Covered:** ACI 224R-01, IRC:82, and InfraScan quality/uncertainty/progression rules (23 rules).
- **Verification:** 100% coverage, 100% numerical faithfulness, 100% citation validity, 12/12 adversarial injections blocked.
- **CPU Latency (Intel i3):** `1.76 ms` mean per evaluation.

## 5. Limitations & Safety Notice
Visual screening only. Without physical scale calibration (`mm_per_px`), dimensions are reported in pixels. Image-based assessments are decision support only and require qualified civil engineering inspection before any structural safety decision.
