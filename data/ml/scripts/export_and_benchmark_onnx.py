import inspect
import time
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
import segmentation_models_pytorch as smp
import torch
from ultralytics import YOLO

REPO = Path(__file__).resolve().parents[3]
RDD_PT = REPO / "data/rdd2022_detection/checkpoints/yolo11s_rdd2022_s42/best.pt"
RDD_ONNX = RDD_PT.with_suffix(".onnx")
UNET_PT = REPO / "data/Crack500-YOLO-Segmentation/checkpoints/unet_best.pt"
UNET_ONNX = UNET_PT.with_suffix(".onnx")
ROAD_IMG = REPO / "uploads/2b830ec224ff423aacebdf34b011859e_20261202_111617.png"

MEAN = np.array([0.485, 0.456, 0.406], np.float32)
STD = np.array([0.229, 0.224, 0.225], np.float32)


def export_rdd() -> Path:
    print(f"\n[1/2] Exporting YOLO11s RDD2022 -> {RDD_ONNX.name} ...")
    model = YOLO(str(RDD_PT))
    out_path = Path(model.export(format="onnx", imgsz=640, opset=17, simplify=False, dynamic=False))
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"      Exported: {out_path} ({size_mb:.2f} MB)")
    return out_path


def export_unet() -> Path:
    print(f"\n[2/2] Exporting ResNet34 U-Net -> {UNET_ONNX.name} ...")
    unet = smp.Unet(encoder_name="resnet34", encoder_weights=None, in_channels=3, classes=1)
    unet.load_state_dict(torch.load(str(UNET_PT), map_location="cpu"))
    unet.eval()

    dummy = torch.randn(1, 3, 512, 512, dtype=torch.float32)
    export_kwargs = dict(
        opset_version=17,
        do_constant_folding=True,
        input_names=["input"],
        output_names=["logits"],
        dynamic_axes={
            "input": {0: "batch", 2: "height", 3: "width"},
            "logits": {0: "batch", 2: "height", 3: "width"},
        },
    )
    if "dynamo" in inspect.signature(torch.onnx.export).parameters:
        export_kwargs["dynamo"] = False

    with torch.no_grad():
        torch.onnx.export(unet, dummy, str(UNET_ONNX), **export_kwargs)

    size_mb = UNET_ONNX.stat().st_size / (1024 * 1024)
    print(f"      Exported: {UNET_ONNX} ({size_mb:.2f} MB)")
    return UNET_ONNX


def benchmark_rdd(runs: int = 5):
    print("\n=== BENCHMARK: YOLO11s RDD2022 (CPU) ===")
    bgr = cv2.imread(str(ROAD_IMG))
    if bgr is None:
        bgr = np.zeros((640, 640, 3), dtype=np.uint8)
        print("      (PRED-103 not found; using blank 640x640 test image)")

    pt_m = YOLO(str(RDD_PT))
    ox_m = YOLO(str(RDD_ONNX), task="detect")
    print("      ONNX class names:", ox_m.names)

    pt_r = pt_m.predict(bgr, imgsz=640, conf=0.233, device="cpu", verbose=False)[0]
    ox_r = ox_m.predict(bgr, imgsz=640, conf=0.233, device="cpu", verbose=False)[0]

    pt_dets = [(pt_m.names[int(c)], round(float(cf), 3)) for c, cf in zip(pt_r.boxes.cls.tolist(), pt_r.boxes.conf.tolist())]
    ox_dets = [(ox_m.names[int(c)], round(float(cf), 3)) for c, cf in zip(ox_r.boxes.cls.tolist(), ox_r.boxes.conf.tolist())]
    print("      PyTorch detections:", pt_dets)
    print("      ONNX    detections:", ox_dets)

    t0 = time.perf_counter()
    for _ in range(runs):
        pt_m.predict(bgr, imgsz=640, conf=0.233, device="cpu", verbose=False)
    pt_ms = (time.perf_counter() - t0) * 1000.0 / runs

    t0 = time.perf_counter()
    for _ in range(runs):
        ox_m.predict(bgr, imgsz=640, conf=0.233, device="cpu", verbose=False)
    ox_ms = (time.perf_counter() - t0) * 1000.0 / runs

    print(f"      PyTorch CPU: {pt_ms:.1f} ms | ONNX CPU: {ox_ms:.1f} ms | Speedup: {pt_ms / ox_ms:.2f}x")


def benchmark_unet(runs: int = 5):
    print("\n=== BENCHMARK: ResNet34 U-Net (512x512 CPU) ===")
    unet = smp.Unet(encoder_name="resnet34", encoder_weights=None, in_channels=3, classes=1)
    unet.load_state_dict(torch.load(str(UNET_PT), map_location="cpu"))
    unet.eval()

    sess_opts = ort.SessionOptions()
    sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(UNET_ONNX), sess_options=sess_opts, providers=["CPUExecutionProvider"])

    sample = next(
        (p for p in sorted((REPO / "uploads").glob("*.jpg")) if not any(k in p.stem.lower() for k in ("mask", "overlay", "gradcam", "preproc"))),
        None,
    )
    if sample is not None:
        rgb = cv2.cvtColor(cv2.resize(cv2.imread(str(sample)), (512, 512)), cv2.COLOR_BGR2RGB)
        x_np = ((rgb.astype(np.float32) / 255.0 - MEAN) / STD).transpose(2, 0, 1)[None, ...].copy()
        print("      Test image:", sample.name)
    else:
        x_np = np.random.randn(1, 3, 512, 512).astype(np.float32)
    x_pt = torch.from_numpy(x_np)

    with torch.no_grad():
        p_pt = torch.sigmoid(unet(x_pt)).numpy()
    logits_ox = sess.run(["logits"], {"input": x_np})[0]
    p_ox = 1.0 / (1.0 + np.exp(-np.clip(logits_ox, -50.0, 50.0)))

    max_diff = float(np.abs(p_pt - p_ox).max())
    m_pt, m_ox = (p_pt >= 0.45), (p_ox >= 0.45)
    inter = int((m_pt & m_ox).sum())
    union = int((m_pt | m_ox).sum())
    iou = 1.0 if union == 0 else inter / union
    print(f"      Parity -> max prob diff: {max_diff:.6f} | mask IoU @0.45: {iou:.6f}")

    t0 = time.perf_counter()
    with torch.no_grad():
        for _ in range(runs):
            _ = torch.sigmoid(unet(x_pt))
    pt_ms = (time.perf_counter() - t0) * 1000.0 / runs

    t0 = time.perf_counter()
    for _ in range(runs):
        _ = sess.run(["logits"], {"input": x_np})[0]
    ox_ms = (time.perf_counter() - t0) * 1000.0 / runs

    print(f"      PyTorch CPU: {pt_ms:.1f} ms | ONNX CPU: {ox_ms:.1f} ms | Speedup: {pt_ms / ox_ms:.2f}x")


if __name__ == "__main__":
    export_rdd()
    export_unet()
    benchmark_rdd()
    benchmark_unet()
