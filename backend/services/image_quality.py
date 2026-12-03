from __future__ import annotations
from pathlib import Path
from typing import Any
import cv2
import numpy as np


def assess_image_quality(
    image_path: str | Path,
    blur_threshold: float = 80.0,
    low_light_threshold: float = 55.0,
) -> dict[str, Any]:
    """Compute blur (Laplacian variance) and brightness (mean luminance) metrics."""
    img = cv2.imread(str(image_path))
    if img is None:
        return {"status": "unreadable", "warnings": ["UNREADABLE_IMAGE"]}

    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    blur_score = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    brightness = float(np.mean(gray))

    is_blurry = blur_score < blur_threshold
    is_low_light = brightness < low_light_threshold

    warnings: list[str] = []
    if is_blurry:
        warnings.append("BLURRY_IMAGE")
    if is_low_light:
        warnings.append("LOW_LIGHT_IMAGE")

    quality_grade = "good"
    if is_blurry and is_low_light:
        quality_grade = "poor"
    elif is_blurry or is_low_light:
        quality_grade = "fair"

    return {
        "status": "ok",
        "width": int(w),
        "height": int(h),
        "blur_score": round(blur_score, 2),
        "blur_threshold": blur_threshold,
        "is_blurry": is_blurry,
        "brightness": round(brightness, 2),
        "low_light_threshold": low_light_threshold,
        "is_low_light": is_low_light,
        "quality_grade": quality_grade,
        "warnings": warnings,
    }
