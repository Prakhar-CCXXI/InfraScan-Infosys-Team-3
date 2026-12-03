"""Glue between the FastAPI route and the progression ML modules.

Everything here is synchronous and file/dict based (no ORM objects, no event loop),
so the route can call it via ``await asyncio.to_thread(...)``.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import cv2

from .change_detector import ChangeDetectorConfig, detect_change
from .trend_forecaster import ForecastConfig, forecast_trend

logger = logging.getLogger("infrascan.progression")

__all__ = ["progression_enabled", "visits_from_rows", "compute_progression"]

_PROFILE_KEYS = ("resolved_profile", "profile", "analysis_profile")


def progression_enabled() -> bool:
    return os.getenv("INFRASCAN_ENABLE_PROGRESSION", "1").strip().lower() not in {"0", "false", "no", "off", ""}


def _row_profile(details: Mapping[str, Any]) -> Optional[str]:
    for key in _PROFILE_KEYS:
        val = details.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def visits_from_rows(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """Convert ORM ``Prediction`` rows (already loaded, any order) into plain dicts of
    prior close_up visits, oldest first. Rows whose stored profile is not close_up are skipped;
    rows with no stored profile are accepted only if they carry skeleton measurements."""
    visits = []
    for row in rows:
        details = getattr(row, "defect_details", None) or {}
        if not isinstance(details, Mapping):
            continue
        meas = details.get("measurements") or {}
        profile = _row_profile(details)
        if profile is not None and profile != "close_up":
            continue
        if profile is None and "length_px" not in meas:
            continue
        visits.append({
            "prediction_id": getattr(row, "id", None),
            "timestamp": getattr(row, "created_at", None),
            "image_name": Path(str(getattr(row, "image_path", "") or "")).name,
            "measurements": dict(meas),
            "mm_per_px": meas.get("mm_per_px"),
        })
    visits.sort(key=lambda v: (v["timestamp"] is None, v["timestamp"]))
    return visits


def _read_pair(image_path: Path, mask_path: Path):
    if not (image_path.is_file() and mask_path.is_file()):
        return None
    img = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
    mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)
    if img is None or mask is None:
        return None
    return img, mask


def _mask_name(image_name: str) -> str:
    return f"{Path(image_name).stem}_mask.png"


def compute_progression(*, prior_visits: Sequence[Mapping[str, Any]],
                        curr_image_path: Path, curr_mask_path: Path, stem: str,
                        curr_measurements: Mapping[str, Any], curr_mm_per_px: Optional[float],
                        upload_dir: Path, uploads_url_prefix: str = "/uploads",
                        curr_timestamp: Optional[datetime] = None,
                        change_cfg: Optional[ChangeDetectorConfig] = None,
                        forecast_cfg: Optional[ForecastConfig] = None) -> dict[str, Any]:
    """Run change detection (vs. the latest usable prior visit) and trend forecasting.

    Returns ``{"progression": dict, "visuals": dict, "predicted_failure_date": iso-str | None}``.
    Call it only after the current image and ``{stem}_mask.png`` are on disk.
    """
    upload_dir = Path(upload_dir)
    now = curr_timestamp or datetime.utcnow()
    visuals: dict[str, str] = {}
    change: dict[str, Any] = {"status": "no_previous_visit"}

    # ---- change detection against the most recent prior visit whose files still exist
    curr_pair = _read_pair(Path(curr_image_path), Path(curr_mask_path))
    if prior_visits and curr_pair is not None:
        for prev in reversed(list(prior_visits)):
            name = prev.get("image_name") or ""
            pair = _read_pair(upload_dir / name, upload_dir / _mask_name(name)) if name else None
            if pair is None:
                continue
            res = detect_change(pair[0], pair[1], curr_pair[0], curr_pair[1], change_cfg)
            change = res.to_dict()
            change["reference_prediction_id"] = prev.get("prediction_id")
            ref_ts = prev.get("timestamp")
            change["reference_timestamp"] = ref_ts.isoformat() if isinstance(ref_ts, datetime) else ref_ts
            if isinstance(ref_ts, datetime):
                change["days_between_visits"] = round((now - ref_ts.replace(tzinfo=None)).total_seconds() / 86400.0, 2)
            if res.overlay_jpeg:
                out_name = f"{stem}_change.jpg"
                (upload_dir / out_name).write_bytes(res.overlay_jpeg)
                visuals["change"] = f"{uploads_url_prefix.rstrip('/')}/{out_name}"
                change["overlay"] = visuals["change"]
            break
        else:
            change = {"status": "no_usable_previous_visit",
                      "reason": "no prior visit has both its image and *_mask.png on disk"}
    elif prior_visits and curr_pair is None:
        change = {"status": "error", "reason": "current image or mask could not be read"}

    # ---- trend forecast over all prior close_up visits + the current one
    history = [{"prediction_id": v.get("prediction_id"), "timestamp": v.get("timestamp"),
                "measurements": v.get("measurements") or {}, "mm_per_px": v.get("mm_per_px")}
               for v in prior_visits]
    history.append({"prediction_id": None, "timestamp": now, "measurements": dict(curr_measurements or {}),
                    "mm_per_px": curr_mm_per_px or (curr_measurements or {}).get("mm_per_px")})
    forecast = forecast_trend(history, forecast_cfg or ForecastConfig.from_env())

    progression = {"version": 1, "n_prior_visits": len(prior_visits), "change": change, "forecast": forecast}
    return {"progression": progression, "visuals": visuals,
            "predicted_failure_date": forecast.get("predicted_failure_date")}
