from __future__ import annotations

import json
from pathlib import Path
import cv2
import numpy as np
import pytest

from backend.services.image_quality import assess_image_quality
from data.ml.uncertainty.uncertainty_engine import conformal_preset, get_config
from data.ml.rules.rule_engine import evaluate_inspection


def test_calibration_json_loaded():
    cfg = get_config(reload=True)
    assert cfg.calibrated is True
    assert 1.0 < cfg.temperature < 2.0
    assert 0.1 < cfg.tau < 0.9
    for preset in ("strict", "balanced", "sensitive"):
        p = conformal_preset(cfg, preset)
        assert "lambda" in p or "threshold" in p or len(p) > 0


def test_image_quality_blur_and_low_light(tmp_path: Path):
    # Dark uniform image -> blurry + low-light
    dark = np.full((256, 256, 3), 20, dtype=np.uint8)
    dark_path = tmp_path / "dark.png"
    cv2.imwrite(str(dark_path), dark)
    res_dark = assess_image_quality(dark_path)
    assert res_dark["is_blurry"] is True
    assert res_dark["is_low_light"] is True
    assert res_dark["quality_grade"] == "poor"
    assert "BLURRY_IMAGE" in res_dark["warnings"]
    assert "LOW_LIGHT_IMAGE" in res_dark["warnings"]

    # High-contrast sharp checkerboard -> good
    sharp = np.zeros((256, 256, 3), dtype=np.uint8)
    sharp[::2, ::2] = 220
    sharp[1::2, 1::2] = 180
    sharp_path = tmp_path / "sharp.png"
    cv2.imwrite(str(sharp_path), sharp)
    res_sharp = assess_image_quality(sharp_path)
    assert res_sharp["is_blurry"] is False
    assert res_sharp["is_low_light"] is False
    assert res_sharp["quality_grade"] == "good"


def test_rule_engine_closeup_and_road_scene():
    closeup_payload = {
        "profile": "close_up",
        "measurements": {
            "length_px": 310.0,
            "mean_width_px": 9.5,
            "max_width_px": 14.2,
            "area_px": 3100,
            "crack_density_percent": 4.2,
        },
        "uncertainty": {
            "calibrated": True,
            "image_uncertainty": 0.72,
            "tau": 0.459,
            "tta_escalated": True,
        },
    }
    rep_cu = evaluate_inspection(closeup_payload)
    assert rep_cu["verification"]["ok"] is True
    assert rep_cu["priority"] in {
        "URGENT_REVIEW",
        "PRIORITY_MAINTENANCE",
        "SCHEDULED_MAINTENANCE",
        "ROUTINE_MONITORING",
        "NO_ACTION",
    }

    road_payload = {
        "profile": "road_scene",
        "detections": [{"label": "D40", "confidence": 0.68}],
    }
    rep_rd = evaluate_inspection(road_payload)
    assert rep_rd["verification"]["ok"] is True
    assert len(rep_rd["matched_rules"]) >= 1
