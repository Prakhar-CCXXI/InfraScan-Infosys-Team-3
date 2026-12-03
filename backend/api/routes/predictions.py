import os
"""FastAPI router for infrastructure damage analysis and AI predictions."""

from datetime import datetime
import io
import logging
from pathlib import Path
import sys
import types
from typing import Any, Literal
from uuid import uuid4

import aiofiles
import cv2
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
import numpy as np
from PIL import Image
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.core.config import REPO_ROOT, settings
from backend.db.session import get_async_db
from backend.models.prediction import Prediction
from backend.schemas.prediction import InferenceProfile, SensitivityPreset, PredictionResponse
from backend.services.ai_inference import (
    AIInferenceService,
    get_ai_inference_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/predictions", tags=["Predictions"])
images_router = APIRouter(prefix="/images", tags=["Images"])

PROFILE_DESCRIPTION = (
    "'close_up' = close-up pavement/concrete surface (U-Net crack mask + measurements); "
    "'road_scene' = dashcam-style road image (RDD2022 D00/D10/D20/D40 boxes); "
    "'auto' = auto-detect road_scene vs close_up from scene geometry."
)
SENSITIVITY_DESCRIPTION = (
    "Detection sensitivity preset: 'strict' (fewer false positives), "
    "'balanced' (default validated thresholds), or 'sensitive' (fainter cracks/potholes)."
)


def _ensure_extra_ml_paths() -> None:
    """Ensure preprocessing and explainability folders are importable."""
    for rel in ("data/ml/preprocessing", "data/ml/explain"):
        p = str((REPO_ROOT / rel).resolve())
        if p not in sys.path:
            sys.path.insert(0, p)


def _walk_nn_modules(root: Any):
    """Yield (hint_lower, nn.Module) pairs found inside AIInferenceService / InferenceService."""
    try:
        import torch.nn as nn
    except ImportError:
        return

    visited: set[int] = set()

    def _walk(obj: Any, hint: str = "", depth: int = 0):
        if obj is None or depth > 5 or id(obj) in visited or isinstance(obj, types.ModuleType):
            return
        visited.add(id(obj))

        if isinstance(obj, nn.Module):
            yield f"{hint} {type(obj).__name__}".lower(), obj
            return

        if isinstance(obj, dict):
            for k, v in obj.items():
                yield from _walk(v, f"{hint} {k}", depth + 1)
        elif isinstance(obj, (list, tuple)):
            for idx, v in enumerate(obj):
                yield from _walk(v, f"{hint}[{idx}]", depth + 1)
        else:
            if hasattr(obj, "__dict__"):
                for k, v in vars(obj).items():
                    yield from _walk(v, f"{hint} {k}", depth + 1)
            for slot in getattr(type(obj), "__slots__", ()):
                if isinstance(slot, str) and hasattr(obj, slot):
                    yield from _walk(getattr(obj, slot), f"{hint} {slot}", depth + 1)

    yield from _walk(root)


def _find_loaded_unet(ai_service: Any):
    """Locate the loaded U-Net torch.nn.Module inside AIInferenceService / InferenceService."""
    try:
        import torch
    except ImportError:
        return None, "cpu"

    candidates = []
    for name, mod in _walk_nn_modules(ai_service):
        if "convnext" in name or "_clf" in name or "classif" in name:
            continue
        priority = 0 if ("unet" in name or "seg" in name) else 1
        candidates.append((priority, mod))

    if not candidates:
        return None, torch.device("cpu")

    candidates.sort(key=lambda item: item[0])
    model = candidates[0][1]
    try:
        device = next(model.parameters()).device
    except StopIteration:
        device = torch.device("cpu")
    return model, device


def _find_loaded_classifier(ai_service: Any):
    """Locate the loaded SDNET2018 ConvNeXt-Tiny classifier inside InferenceService."""
    try:
        import torch
    except ImportError:
        return None, "cpu"

    for name, mod in _walk_nn_modules(ai_service):
        if "convnext" in name or "_clf" in name or "classif" in name:
            try:
                device = next(mod.parameters()).device
            except StopIteration:
                device = torch.device("cpu")
            return mod, device
    return None, torch.device("cpu")


def _get_classifier(ai_service: Any):
    """Return (ConvNeXt module, device), asking InferenceService to lazy-load it if needed."""
    clf_model, clf_dev = _find_loaded_classifier(ai_service)
    if clf_model is None:
        svc = getattr(ai_service, "_svc", None)
        ensure = getattr(svc, "_ensure_clf", None)
        if callable(ensure):
            try:
                ensure()
                clf_model, clf_dev = _find_loaded_classifier(ai_service)
            except Exception:
                logger.warning("ConvNeXt classifier could not be loaded for Grad-CAM", exc_info=True)
    return clf_model, clf_dev


def _is_flat_cam(cam: Any) -> bool:
    """True when a 2-D CAM is missing, near-zero, or effectively constant (renders as flat blue)."""
    if not isinstance(cam, np.ndarray) or cam.ndim != 2 or cam.size == 0:
        return True
    return float(cam.max()) < 0.05 or float(np.std(cam)) < 1e-3


def _convnext_gradcam(model: Any, rgb_uint8: np.ndarray, device: Any) -> np.ndarray | None:
    """Compute a leak-free Grad-CAM heatmap on ConvNeXt-Tiny's final feature stage."""
    import torch
    import torch.nn.functional as F
    from image_preprocessing import normalize_imagenet  # pyright: ignore[reportMissingImports]

    features = getattr(model, "features", None)
    if features is None or len(features) == 0:
        return None
    last_stage = features[-1]
    activations: list[torch.Tensor] = []

    def _fwd_hook(_module, _inp, output):
        activations.append(output)

    handle = last_stage.register_forward_hook(_fwd_hook)
    was_training = model.training
    try:
        model.eval()
        rgb256 = cv2.resize(rgb_uint8, (256, 256), interpolation=cv2.INTER_LINEAR)
        x = torch.from_numpy(normalize_imagenet(rgb256)).unsqueeze(0).to(device)
        x.requires_grad_(True)
        with torch.enable_grad():
            logit = model(x).reshape(-1)[0]
            if not activations:
                return None
            acts = activations[0]
            grads = torch.autograd.grad(logit, acts, retain_graph=False)[0]
        weights = grads.mean(dim=(2, 3), keepdim=True)
        cam = F.relu((weights * acts).sum(dim=1, keepdim=True))
        cam_np = cam.squeeze().detach().cpu().numpy().astype(np.float32)
        cmin, cmax = float(cam_np.min()), float(cam_np.max())
        if cmax - cmin > 1e-8:
            return (cam_np - cmin) / (cmax - cmin)
        return np.zeros_like(cam_np)
    finally:
        handle.remove()
        model.zero_grad(set_to_none=True)
        model.train(was_training)


def _extract_bgr_from_preprocess(pre: Any) -> np.ndarray | None:
    """Extract a uint8 BGR image from PreprocessResult regardless of field naming."""
    if pre is None:
        return None

    arr = None
    is_rgb = False

    if isinstance(pre, np.ndarray):
        arr = pre
    else:
        preferred_keys = (
            "bgr",
            "image_bgr",
            "rgb",
            "image_rgb",
            "image",
            "img",
            "processed",
            "resized",
            "array",
        )
        for key in preferred_keys:
            val = getattr(pre, key, None)
            if isinstance(val, np.ndarray) and val.ndim == 3 and val.shape[2] == 3:
                arr = val
                is_rgb = "rgb" in key.lower()
                break

        if arr is None and hasattr(pre, "__dict__"):
            for key, val in vars(pre).items():
                if isinstance(val, np.ndarray) and val.ndim == 3 and val.shape[2] == 3:
                    arr = val
                    is_rgb = "rgb" in key.lower()
                    break

    if arr is None:
        return None
    if arr.dtype != np.uint8:
        max_val = float(arr.max()) if arr.size else 1.0
        scale = 255.0 if max_val <= 1.0 else 1.0
        arr = np.clip(arr * scale, 0, 255).astype(np.uint8)
    if is_rgb:
        arr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    return arr


def _unet_seg_gradcam(
    model: Any,
    rgb_uint8: np.ndarray,
    device: Any,
    mask_gray: np.ndarray | None = None,
) -> np.ndarray | None:
    """Compute Seg-Grad-CAM on U-Net's final decoder block, aligned to the predicted segmentation mask."""
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
    from image_preprocessing import normalize_imagenet  # pyright: ignore[reportMissingImports]

    target_layer = None
    decoder = getattr(model, "decoder", None)
    if decoder is not None and hasattr(decoder, "blocks") and len(decoder.blocks) > 0:
        target_layer = decoder.blocks[-1]
    else:
        convs = [m for m in model.modules() if isinstance(m, nn.Conv2d)]
        if len(convs) >= 2:
            target_layer = convs[-2]
    if target_layer is None:
        return None

    activations: list[torch.Tensor] = []

    def _fwd_hook(_module, _inp, output):
        activations.append(output)

    handle = target_layer.register_forward_hook(_fwd_hook)
    was_training = model.training
    try:
        model.eval()
        rgb512 = cv2.resize(rgb_uint8, (512, 512), interpolation=cv2.INTER_LINEAR)
        x = torch.from_numpy(normalize_imagenet(rgb512)).unsqueeze(0).to(device)
        x.requires_grad_(True)

        mask_512 = None
        if isinstance(mask_gray, np.ndarray) and mask_gray.size > 0 and float(mask_gray.max()) > 0:
            mask_512 = (
                cv2.resize(mask_gray, (512, 512), interpolation=cv2.INTER_NEAREST) > 127
            ).astype(np.float32)

        with torch.enable_grad():
            logits = model(x)
            if isinstance(logits, (tuple, list)):
                logits = logits[0]
            if logits.ndim == 4 and logits.shape[1] > 1:
                logits = logits[:, 1:2, :, :]
            probs = torch.sigmoid(logits)

            if mask_512 is not None and mask_512.sum() > 0:
                target_mask = torch.from_numpy(mask_512).unsqueeze(0).unsqueeze(0).to(device)
                score = (logits * target_mask).sum()
            else:
                crack_mask = (probs > 0.20).float()
                score = (logits * crack_mask).sum() if crack_mask.sum() > 0 else logits.max()

            if not activations:
                return None
            acts = activations[0]
            grads = torch.autograd.grad(score, acts, retain_graph=False)[0]

        weights = grads.mean(dim=(2, 3), keepdim=True)
        cam = F.relu((weights * acts).sum(dim=1, keepdim=True))
        cam_np = cam.squeeze().detach().cpu().numpy().astype(np.float32)

        if float(cam_np.max()) < 1e-6:
            cam_np = probs.squeeze().detach().cpu().numpy().astype(np.float32)

        if cam_np.shape[:2] != (512, 512):
            cam_np = cv2.resize(cam_np, (512, 512), interpolation=cv2.INTER_CUBIC)

        cam_np = cv2.GaussianBlur(cam_np, (0, 0), sigmaX=4)
        cmin, cmax = float(cam_np.min()), float(cam_np.max())
        cam_norm = (cam_np - cmin) / (cmax - cmin) if cmax - cmin > 1e-8 else np.zeros_like(cam_np)

        # Keep Grad-CAM spatially aligned with the final hybrid segmentation mask
        if mask_512 is not None and mask_512.sum() > 0:
            glow = cv2.GaussianBlur(mask_512, (0, 0), sigmaX=12)
            gmax = float(glow.max())
            if gmax > 1e-8:
                glow = glow / gmax
                cam_norm = 0.6 * (cam_norm * (0.25 + 0.75 * glow)) + 0.4 * glow
                cmin, cmax = float(cam_norm.min()), float(cam_norm.max())
                if cmax - cmin > 1e-8:
                    cam_norm = (cam_norm - cmin) / (cmax - cmin)

        return cam_norm
    finally:
        handle.remove()
        model.zero_grad(set_to_none=True)
        model.train(was_training)

def _save_extra_visuals(
    image_bytes: bytes,
    content_type: str | None,
    profile: str,
    upload_dir: Path,
    stem: str,
    ai_service: AIInferenceService,
    use_classifier_cam: bool = False,
    mask_bytes: bytes | None = None,
) -> dict[str, str]:
    """Generate and save preprocessed image + Grad-CAM heatmap (U-Net Seg-Grad-CAM or ConvNeXt fallback) under UPLOAD_DIR."""
    _ensure_extra_ml_paths()
    urls: dict[str, str] = {}

    # 1. Preprocessed image (data/ml/preprocessing/image_preprocessing.py)
    pre_bgr = None
    try:
        from image_preprocessing import preprocess_image  # pyright: ignore[reportMissingImports]

        pre = preprocess_image(image_bytes, content_type)
        pre_bgr = _extract_bgr_from_preprocess(pre)
        if pre_bgr is not None:
            pre_name = f"{stem}_preprocessed.jpg"
            ok, buf = cv2.imencode(".jpg", pre_bgr)
            if ok:
                (upload_dir / pre_name).write_bytes(buf.tobytes())
                urls["pre"] = f"/uploads/{pre_name}"
        else:
            logger.warning(
                "Preprocessed image skipped: no 3-channel array found on %s",
                type(pre).__name__,
            )
    except Exception:
        logger.exception("Preprocessed image export failed")

    # 2. Grad-CAM heatmap for close_up (ConvNeXt-Tiny on hairline fallback, otherwise U-Net Seg-Grad-CAM)
    if profile == "close_up":
        try:
            from gradcam import overlay_heatmap  # pyright: ignore[reportMissingImports]

            if pre_bgr is None:
                arr = np.frombuffer(image_bytes, dtype=np.uint8)
                pre_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)

            if pre_bgr is not None:
                rgb = cv2.cvtColor(pre_bgr, cv2.COLOR_BGR2RGB)
                cam = None

                if use_classifier_cam:
                    clf_model, clf_dev = _get_classifier(ai_service)
                    if clf_model is not None:
                        cam = _convnext_gradcam(clf_model, rgb, clf_dev)
                    else:
                        logger.warning("Classifier Grad-CAM skipped: no loaded ConvNeXt module found")
                else:
                    unet_model, device = _find_loaded_unet(ai_service)
                    if unet_model is not None:
                        mask_gray = None
                        if mask_bytes:
                            m_arr = np.frombuffer(mask_bytes, dtype=np.uint8)
                            mask_gray = cv2.imdecode(m_arr, cv2.IMREAD_GRAYSCALE)
                        cam = _unet_seg_gradcam(unet_model, rgb, device, mask_gray=mask_gray)
                    else:
                        logger.warning("Grad-CAM skipped: no loaded U-Net nn.Module found on ai_service")

                    # U-Net CAM is flat/near-zero -> fall back to ConvNeXt-Tiny Grad-CAM
                    if _is_flat_cam(cam):
                        clf_model, clf_dev = _get_classifier(ai_service)
                        if clf_model is not None:
                            clf_cam = _convnext_gradcam(clf_model, rgb, clf_dev)
                            if isinstance(clf_cam, np.ndarray) and not _is_flat_cam(clf_cam):
                                cam = clf_cam
                            else:
                                logger.warning("ConvNeXt Grad-CAM fallback also flat; skipping heatmap")
                                cam = None
                        else:
                            logger.warning("U-Net Grad-CAM flat and no ConvNeXt classifier available")
                            cam = None

                if isinstance(cam, np.ndarray):
                    if cam.ndim == 2:
                        if cam.shape[:2] != pre_bgr.shape[:2]:
                            cam = cv2.resize(
                                cam.astype(np.float32),
                                (pre_bgr.shape[1], pre_bgr.shape[0]),
                                interpolation=cv2.INTER_CUBIC,
                            )
                        heat_bgr = overlay_heatmap(pre_bgr, cam, alpha=0.45)
                    else:
                        heat_bgr = cam

                    cam_name = f"{stem}_gradcam.jpg"
                    ok, buf = cv2.imencode(".jpg", heat_bgr)
                    if ok:
                        (upload_dir / cam_name).write_bytes(buf.tobytes())
                        urls["heat"] = f"/uploads/{cam_name}"
        except Exception:
            logger.exception("Grad-CAM export failed")

    return urls

def _detections_from_defects(details: dict[str, Any]) -> list[dict[str, Any]]:
    """Rebuild Results.jsx detection rows from persisted road-scene `defects` (bounding_box.class_name/confidence)."""
    out: list[dict[str, Any]] = []
    for d in details.get("defects") or []:
        bb = d.get("bounding_box") or {}
        if not bb:
            continue
        code = bb.get("class_name") or d.get("defect_type")
        out.append({
            "id": d.get("id"),
            "class": code,
            "label": d.get("defect_type"),
            "confidence": bb.get("confidence"),
            "box_xyxy": [bb.get("x_min"), bb.get("y_min"), bb.get("x_max"), bb.get("y_max")],
        })
    return out


def _serialize_analysis(pred: Prediction) -> dict[str, Any]:
    """Format a persisted Prediction into the Damage Analysis schema expected by Results.jsx."""
    details = pred.defect_details or {}
    raw_inf = details.get("raw_inference") or {}
    meas = details.get("measurements") or {}
    sev = details.get("severity_assessment") or details.get("severity") or {}
    visuals = dict(details.get("visuals") or {})
    profile = (
        details.get("profile")
        or raw_inf.get("profile")
        or ("road_scene" if raw_inf.get("detections") else "close_up")
    )
    detections = details.get("detections") or []
    if profile == "road_scene":
        detections = detections or raw_inf.get("detections") or _detections_from_defects(details)
        if visuals.get("heat") == visuals.get("detect"):
            visuals["heat"] = None  # legacy records copied the overlay into the Grad-CAM slot

    cls_info = details.get("classification") or raw_inf.get("classification") or {}
    all_warnings = set(details.get("warnings") or []) | set(raw_inf.get("warnings") or [])
    hairline_fallback = "HAIRLINE_CRACK_CLASSIFIER_FALLBACK" in all_warnings

    # Suppress empty black mask image on classifier-only hairline crack fallbacks
    if profile == "close_up" and hairline_fallback and int(meas.get("area_px") or 0) == 0:
        visuals["mask"] = None

    original_url = visuals.get("original") or f"/uploads/{pred.image_filename}"
    visuals["original"] = original_url

    conf_val = round(
        float(
            (cls_info.get("probability") if hairline_fallback else None)
            or pred.confidence_score
            or 0.0
        ),
        4,
    )

    mm_px = float((meas.get("calibration") or {}).get("mm_per_px") or 0.0)
    k = mm_px if mm_px > 0 else 1.0  # px -> mm when calibrated (Results.jsx labels the unit)

    cracks = []
    if profile == "close_up" and meas:
        crack_type = (
            f"Hairline crack (SDNET2018 ConvNeXt · {conf_val * 100:.1f}%)"
            if hairline_fallback
            else (details.get("defect_type") or "Surface crack (U-Net)")
        )
        cracks.append({
            "id": 1,
            "type": crack_type,
            "confidence": conf_val,
            "lengthPx": round(float(meas.get("length_px") or 0.0) * k, 2),
            "avgWidthPx": round(float(meas.get("mean_width_px") or 0.0) * k, 2),
            "maxWidthPx": round(float(meas.get("max_width_px") or 0.0) * k, 2),
            "areaPx": round(float(meas.get("area_px") or 0.0) * k * k, 2) if mm_px > 0 else int(meas.get("area_px") or 0),
            "orientationDeg": round(float(meas.get("orientation_deg") or 0.0), 1),
            "branchPoints": int(meas.get("n_branch_points") or 0),
        })

    raw_density = meas.get("crack_density_percent")
    if raw_density is None:
        raw_density = details.get("crack_density_percentage")

    return {
        "inspectionId": f"PRED-{pred.id}",
        "predictionId": pred.id,
        "assetId": pred.asset_id,
        "profile": profile,
        "sensitivity": details.get("sensitivity") or raw_inf.get("sensitivity") or "balanced",
        "autoProfile": details.get("auto_profile") or raw_inf.get("auto_profile"),
        "progression": details.get("progression"),
        "uncertainty": details.get("uncertainty") or raw_inf.get("uncertainty"),
        "engineering_report": details.get("engineering_report"),
        "image_quality": details.get("image_quality"),
        "sample": False,
        "modelVersion": details.get("model_version") or f"InfraScan ({profile})",
        "images": {
            "original": visuals.get("original"),
            "pre": visuals.get("pre"),
            "detect": visuals.get("detect"),
            "mask": visuals.get("mask"),
            "heat": visuals.get("heat"),
        },
        "cracks": cracks,
        "detections": detections,
        "surfaceDamage": [],
        "crackDensityPct": round(float(raw_density or 0.0), 2),
        "calibrated": mm_px > 0,
        "severity": sev.get("label") or pred.severity_level or "Unknown",
        "severityScore": sev.get("score_0_100"),
        "severityExplanation": sev.get("explanation") or pred.defect_summary,
        "priority": sev.get("suggested_priority") or "Medium Priority",
        "confidence": conf_val,
        "reviewStatus": details.get("review_status") or "Pending engineer review",
    }


def to_http_exception(exc: Exception) -> HTTPException:
    """Map ImageValidationError / ServiceError (anything with .http_status + .to_dict()) to HTTPException."""
    if hasattr(exc, "http_status") and hasattr(exc, "to_dict"):
        return HTTPException(status_code=int(exc.http_status), detail=exc.to_dict())
    logger.exception("Unexpected AI inference failure")
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={
            "status": "error",
            "schema_version": "infrascan-inference-0.1",
            "error": {
                "code": "INFERENCE_FAILED",
                "message": "An error occurred during AI computer vision inference.",
            },
        },
    )


def parse_asset_id(raw_val: Any) -> int:
    """Parse asset identifier into an integer matching the predictions table schema."""
    if raw_val is None:
        return 1
    if isinstance(raw_val, int):
        if raw_val <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Asset ID must be a positive integer.",
            )
        return raw_val

    s = str(raw_val).strip()
    if not s:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Field 'asset_id' cannot be blank.",
        )

    # Check for prefix like 'INF-001'
    if s.upper().startswith("INF-"):
        digits = "".join(c for c in s if c.isdigit())
        if digits:
            val = int(digits)
            if val > 0:
                return val

    try:
        val = int(s)
        if val <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Asset ID must be a positive integer.",
            )
        return val
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid asset identifier '{raw_val}'. Expected positive integer or 'INF-XXX'.",
        ) from exc


def _coerce_failure_date(iso: str):
    """Adapt ISO date/datetime string to Prediction.predicted_failure_date column type."""
    from sqlalchemy import Date, DateTime
    col_type = Prediction.__table__.c.predicted_failure_date.type
    dt = datetime.fromisoformat(iso)
    if isinstance(col_type, DateTime):
        return dt
    if isinstance(col_type, Date):
        return dt.date()
    return iso


async def process_and_store_image(
    file: UploadFile,
    asset_id: int,
    db: AsyncSession,
    ai_service: AIInferenceService,
    profile: str = "close_up",
    mm_per_px: float | None = None,
    sensitivity: str = "balanced",
) -> tuple[Prediction, str]:
    # 1. Filename validation
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No filename provided in upload payload.",
        )

    # 2. Content-type (MIME) validation
    if file.content_type not in settings.ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                f"Unsupported image media type '{file.content_type}'. "
                f"Allowed types are: {', '.join(settings.ALLOWED_IMAGE_TYPES)}"
            ),
        )

    # 3. Read image bytes asynchronously
    try:
        image_bytes = await file.read()
    except Exception as exc:
        logger.error(f"Failed to read uploaded file: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to read uploaded image asynchronously.",
        ) from exc

    # 4. Size validation
    file_size = len(image_bytes)
    if file_size == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded image file is empty (0 bytes).",
        )

    if file_size > settings.max_image_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File size exceeds maximum allowed threshold of {settings.MAX_IMAGE_SIZE_MB}MB.",
        )

    # 5. Deep Format & Integrity Verification (using Pillow)
    try:
        with Image.open(io.BytesIO(image_bytes)) as pil_img:
            pil_img.verify()
            detected_format = (pil_img.format or "").upper()
            if detected_format not in {"JPEG", "JPG", "PNG", "WEBP"}:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid image structure or unrecognized image format: {detected_format}",
                )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(f"Image verification failed: {exc}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is corrupted or not a valid image format.",
        ) from exc

    # 6. Real model inference FIRST (off the event loop, inside the adapter).
    #    Nothing is written to disk or the DB if inference is unavailable (503) or fails.
    file_suffix = Path(file.filename).suffix.lower() or ".jpg"
    stem = f"{uuid4().hex}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    unique_filename = f"{stem}{file_suffix}"
    try:
        inference_output = await ai_service.analyze(
            image_bytes=image_bytes,
            filename=unique_filename,
            content_type=file.content_type,
            profile=profile,
            artifact_stem=stem,
            mm_per_px=mm_per_px,
            calibration_source="manual" if mm_per_px else None,
            sensitivity=sensitivity,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise to_http_exception(exc) from exc

    # 7. Store original image + real mask/overlay + preprocessed/gradcam under UPLOAD_DIR
    upload_dir = Path(settings.UPLOAD_DIR)
    upload_dir.mkdir(parents=True, exist_ok=True)
    destination_path = upload_dir / unique_filename
    visuals: dict[str, str] = {"original": f"/uploads/{unique_filename}"}
    mask_bytes: bytes | None = None

    try:
        async with aiofiles.open(destination_path, "wb") as buffer:
            await buffer.write(image_bytes)
        for artifact_name, artifact_bytes in inference_output.artifacts.items():
            async with aiofiles.open(upload_dir / artifact_name, "wb") as buffer:
                await buffer.write(artifact_bytes)
            lower = artifact_name.lower()
            if "mask" in lower:
                visuals["mask"] = f"/uploads/{artifact_name}"
                mask_bytes = artifact_bytes
            elif "overlay" in lower or "detect" in lower or "box" in lower:
                visuals["detect"] = f"/uploads/{artifact_name}"
    except Exception as exc:
        logger.error(f"Error persisting file to disk: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to persist uploaded image file on storage.",
        ) from exc

    # Use ConvNeXt-Tiny Grad-CAM whenever the hairline classifier fallback fired
    details_dict = inference_output.defect_details or {}
    all_warnings = (
        set(details_dict.get("warnings") or [])
        | set((details_dict.get("raw_inference") or {}).get("warnings") or [])
    )
    use_classifier_cam = "HAIRLINE_CRACK_CLASSIFIER_FALLBACK" in all_warnings

    resolved_profile = details_dict.get("profile") or ("close_up" if profile == "auto" else profile)

    # Generate preprocessed image + Grad-CAM (best-effort; never blocks persistence)
    extra_visuals = _save_extra_visuals(
        image_bytes=image_bytes,
        content_type=file.content_type,
        profile=resolved_profile,
        upload_dir=upload_dir,
        stem=stem,
        ai_service=ai_service,
        use_classifier_cam=use_classifier_cam,
        mask_bytes=mask_bytes,
    )
    visuals.update(extra_visuals)

    enriched_details = dict(details_dict)
    enriched_details["visuals"] = visuals
    enriched_details["profile"] = resolved_profile
    enriched_details.setdefault("sensitivity", sensitivity)

    # 7b. Multi-visit progression (close_up only; fail-safe so it never blocks saving)
    prog_failure_date = inference_output.predicted_failure_date
    if resolved_profile == "close_up" and asset_id:
        try:
            import asyncio
            from sqlalchemy import select as sa_select
            from data.ml.progression.progression_service import (
                compute_progression,
                progression_enabled,
                visits_from_rows,
            )

            if progression_enabled():
                prior_rows = (
                    await db.execute(
                        sa_select(Prediction)
                        .where(Prediction.asset_id == asset_id)
                        .order_by(Prediction.created_at.asc())
                    )
                ).scalars().all()
                curr_mask_path = (
                    upload_dir / Path(visuals["mask"]).name
                    if visuals.get("mask")
                    else upload_dir / f"{stem}_mask.png"
                )
                prog = await asyncio.to_thread(
                    compute_progression,
                    prior_visits=visits_from_rows(prior_rows),
                    curr_image_path=destination_path,
                    curr_mask_path=curr_mask_path,
                    stem=stem,
                    curr_measurements=enriched_details.get("measurements") or {},
                    curr_mm_per_px=mm_per_px,
                    upload_dir=upload_dir,
                )
                enriched_details["progression"] = prog["progression"]
                visuals.update(prog.get("visuals") or {})
                iso = prog.get("predicted_failure_date")
                if iso:
                    prog_failure_date = _coerce_failure_date(iso)
        except Exception:
            logger.warning("Progression step failed; saving prediction without it", exc_info=True)

    # 7b. Image Quality Assessment (Laplacian blur + low-light luminance)
    try:
        from backend.services.image_quality import assess_image_quality

        iq = assess_image_quality(destination_path)
        enriched_details["image_quality"] = iq
        if iq.get("warnings"):
            existing_w = list(enriched_details.get("warnings") or [])
            for w_code in iq["warnings"]:
                if w_code not in existing_w:
                    existing_w.append(w_code)
            enriched_details["warnings"] = existing_w
    except Exception:
        logger.warning("Image quality assessment failed", exc_info=True)

    # 7c. Deterministic Standards Rule Engine (sees CV + Option B uncertainty + Option A progression)
    rule_recommended_action = inference_output.recommended_action
    if os.getenv("INFRASCAN_ENABLE_RULE_ENGINE", "1") == "1":
        try:
            from data.ml.rules.rule_engine import evaluate_inspection

            rule_input = dict(enriched_details)
            raw_inf = enriched_details.get("raw_inference")
            if isinstance(raw_inf, dict):
                for k in ("measurements", "class_counts", "warnings", "severity"):
                    if rule_input.get(k) is None and raw_inf.get(k) is not None:
                        rule_input[k] = raw_inf[k]
            report = evaluate_inspection(rule_input)
            if report.get("status") == "ok":
                enriched_details["engineering_report"] = report
                if report.get("recommended_action"):
                    rule_recommended_action = report["recommended_action"]
        except Exception:
            logger.warning("Rule engine failed; keeping fallback _ADVICE text", exc_info=True)

    # 8. Persist record
    prediction_record = Prediction(
        asset_id=asset_id,
        image_path=str(destination_path),
        image_filename=unique_filename,
        predicted_failure_date=prog_failure_date,
        confidence_score=inference_output.confidence_score,
        recommended_action=rule_recommended_action,
        severity_level=inference_output.severity_level,
        defect_summary=inference_output.defect_summary,
        defect_details=enriched_details,
    )

    db.add(prediction_record)
    await db.commit()
    await db.refresh(prediction_record)

    relative_url = f"/uploads/{unique_filename}"
    return prediction_record, relative_url


@router.post(
    "/analyze",
    response_model=PredictionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload image and perform AI crack/damage analysis",
    description=(
        "Accepts an infrastructure image, an asset_id and an optional inference `profile`. "
        "Runs the real InferenceService; returns 503 MODEL_UNAVAILABLE if models cannot be loaded "
        "(mock output only when ALLOW_MOCK_INFERENCE=1, and then tagged defect_details.source='mock')."
    ),
    responses={503: {"description": "Models unavailable (MODEL_UNAVAILABLE)"}},
)
async def analyze_infrastructure_image(
    asset_id: Any = Form(..., description="Unique infrastructure asset identifier (e.g. 1 or INF-001)"),
    file: UploadFile = File(..., description="Uploaded infrastructure inspection image"),
    profile: InferenceProfile = Form("close_up", description=PROFILE_DESCRIPTION),
    mm_per_px: float | None = Form(None, gt=0, description="Optional manual scale (mm per pixel)"),
    sensitivity: SensitivityPreset = Form("balanced", description=SENSITIVITY_DESCRIPTION),
    db: AsyncSession = Depends(get_async_db),
    ai_service: AIInferenceService = Depends(get_ai_inference_service),
) -> Prediction:
    """Validate image, run AI analysis, persist prediction, and return it."""
    parsed_id = parse_asset_id(asset_id)
    prediction_record, _ = await process_and_store_image(
        file=file,
        asset_id=parsed_id,
        db=db,
        ai_service=ai_service,
        profile=profile,
        mm_per_px=mm_per_px,
            sensitivity=sensitivity,
    )
    return prediction_record


@images_router.post(
    "/upload",
    status_code=status.HTTP_201_CREATED,
    summary="Upload inspection images from frontend form, store on backend, and run AI analysis",
)
async def upload_frontend_images(
    images: list[UploadFile] | None = File(None, description="Multiple uploaded images"),
    file: UploadFile | None = File(None, description="Single uploaded image"),
    assetId: str | None = Form(None),
    asset_id: str | None = Form(None),
    date: str | None = Form(None),
    inspector: str | None = Form(None),
    notes: str | None = Form(None),
    profile: InferenceProfile = Form("close_up", description=PROFILE_DESCRIPTION),
    mm_per_px: float | None = Form(None, gt=0, description="Optional manual scale (mm per pixel)"),
    sensitivity: SensitivityPreset = Form("balanced", description=SENSITIVITY_DESCRIPTION),
    db: AsyncSession = Depends(get_async_db),
    ai_service: AIInferenceService = Depends(get_ai_inference_service),
) -> dict[str, Any]:
    """Endpoint consumed by frontend Upload form. Receives image(s), saves to backend, and returns AI findings."""
    raw_asset = assetId or asset_id or "1"
    parsed_asset_id = parse_asset_id(raw_asset)

    # Consolidate uploaded files
    file_list: list[UploadFile] = []
    if images:
        file_list.extend(images)
    if file and file not in file_list:
        file_list.append(file)

    if not file_list:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please provide at least one valid image to upload.",
        )

    saved_images = []
    predictions_data = []

    for item in file_list:
        record, image_url = await process_and_store_image(
            file=item,
            asset_id=parsed_asset_id,
            db=db,
            ai_service=ai_service,
            profile=profile,
            mm_per_px=mm_per_px,
            sensitivity=sensitivity,
        )

        saved_images.append({
            "filename": record.image_filename,
            "image_path": record.image_path,
            "image_url": image_url,
        })

        predictions_data.append({
            "id": record.id,
            "asset_id": record.asset_id,
            "severity_level": record.severity_level,
            "confidence_score": record.confidence_score,
            "recommended_action": record.recommended_action,
            "predicted_failure_date": record.predicted_failure_date.isoformat() if record.predicted_failure_date else None,
            "defect_summary": record.defect_summary,
            "defect_details": record.defect_details,
            "image_url": image_url,
            "created_at": record.created_at.isoformat() if record.created_at else None,
        })

    primary_prediction = predictions_data[0]
    details = primary_prediction["defect_details"] or {}
    show_conf = details.get("confidence_basis") == "max_detection_confidence"
    conf_txt = f" (Confidence: {int(primary_prediction['confidence_score'] * 100)}%)" if show_conf else ""
    mock_txt = " [MOCK DATA - models unavailable]" if details.get("source") == "mock" else ""
    return {
        "status": "success",
        "message": (
            f"Successfully stored {len(file_list)} image(s) in backend storage!{mock_txt} "
            f"AI Assessment: {primary_prediction['severity_level']}{conf_txt}. "
            f"Action: {primary_prediction['recommended_action'][:80]}..."
        ),
        "count": len(file_list),
        "asset_id": parsed_asset_id,
        "inspector": inspector,
        "date": date,
        "profile": profile,
        "stored_images": saved_images,
        "predictions": predictions_data,
    }


@router.get(
    "/latest/analysis",
    summary="Retrieve the latest persisted AI damage analysis for the frontend Results page",
)
async def get_latest_analysis(db: AsyncSession = Depends(get_async_db)) -> dict[str, Any]:
    result = await db.execute(select(Prediction).order_by(Prediction.id.desc()).limit(1))
    pred = result.scalar_one_or_none()
    if pred is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No predictions available yet.",
        )
    return _serialize_analysis(pred)


@router.get(
    "/{prediction_id}/analysis",
    summary="Retrieve full AI damage analysis (images, geometry, severity) for a prediction",
)
async def get_prediction_analysis(
    prediction_id: int,
    db: AsyncSession = Depends(get_async_db),
) -> dict[str, Any]:
    result = await db.execute(select(Prediction).where(Prediction.id == prediction_id))
    pred = result.scalar_one_or_none()
    if pred is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prediction with ID {prediction_id} not found.",
        )
    return _serialize_analysis(pred)


class ReviewUpdate(BaseModel):
    status: Literal["confirmed", "review_requested", "amended", "rejected"]
    notes: str | None = Field(None, max_length=2000)
    reviewer: str | None = Field(None, max_length=120)
    final_priority: Literal[
        "URGENT_REVIEW",
        "PRIORITY_MAINTENANCE",
        "SCHEDULED_MAINTENANCE",
        "ROUTINE_MONITORING",
        "NO_ACTION",
    ] | None = None


REVIEW_LABELS = {
    "confirmed": "Confirmed by engineer",
    "review_requested": "Engineering review requested",
    "amended": "Amended by engineer",
    "rejected": "Rejected by engineer",
}


@router.patch(
    "/{prediction_id}/review",
    summary="Persist the engineer review status and cryptographic sign-off for a prediction",
)
async def update_review_status(
    prediction_id: int,
    body: ReviewUpdate,
    db: AsyncSession = Depends(get_async_db),
) -> dict[str, Any]:
    from backend.services.inspection_report_pdf import evidence_hash, record_from_orm

    result = await db.execute(select(Prediction).where(Prediction.id == prediction_id))
    pred = result.scalar_one_or_none()
    if pred is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prediction with ID {prediction_id} not found.",
        )
    now_iso = datetime.now().isoformat(timespec="seconds")
    details = dict(pred.defect_details or {})
    details["review_status"] = REVIEW_LABELS[body.status]
    details["review_notes"] = body.notes
    details["review_updated_at"] = now_iso
    pred.defect_details = details

    rep = details.get("engineering_report") or {}
    model_priority = str(rep.get("priority") or "ROUTINE_MONITORING").upper()

    if body.status == "rejected":
        ver_status = "REJECTED"
        final_prio = "NO_ACTION"
    elif body.status == "review_requested":
        ver_status = "PENDING"
        final_prio = body.final_priority or model_priority
    elif body.status == "amended" or (body.final_priority and body.final_priority != model_priority):
        ver_status = "AMENDED"
        final_prio = body.final_priority or model_priority
    else:
        ver_status = "CONFIRMED"
        final_prio = body.final_priority or model_priority

    eh = evidence_hash(record_from_orm(pred))
    verification = {
        "status": ver_status,
        "reviewer": (body.reviewer or details.get("inspector_name") or "Site Engineer").strip(),
        "reviewed_at": now_iso,
        "final_priority": final_prio,
        "evidence_hash": eh,
        "notes": body.notes,
    }
    details["engineer_verification"] = verification
    pred.defect_details = details
    flag_modified(pred, "defect_details")
    await db.commit()
    return {
        "predictionId": pred.id,
        "reviewStatus": details["review_status"],
        "notes": body.notes,
        "engineerVerification": verification,
    }


@router.get(
    "/{prediction_id}",
    response_model=PredictionResponse,
    summary="Retrieve prediction by record ID",
)
async def get_prediction_by_id(
    prediction_id: int,
    db: AsyncSession = Depends(get_async_db),
) -> Prediction:
    """Retrieve an existing AI damage prediction by its primary key ID."""
    query = select(Prediction).where(Prediction.id == prediction_id)
    result = await db.execute(query)
    prediction = result.scalar_one_or_none()

    if prediction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prediction with ID {prediction_id} not found.",
        )
    return prediction


@router.get(
    "/asset/{asset_id}",
    response_model=list[PredictionResponse],
    summary="Retrieve all predictions for a specific infrastructure asset",
)
async def get_predictions_for_asset(
    asset_id: int,
    db: AsyncSession = Depends(get_async_db),
) -> list[Prediction]:
    """Retrieve all historic AI predictions linked to a given asset_id."""
    query = (
        select(Prediction)
        .where(Prediction.asset_id == asset_id)
        .order_by(Prediction.created_at.desc())
    )
    result = await db.execute(query)
    predictions = result.scalars().all()
    return list(predictions)