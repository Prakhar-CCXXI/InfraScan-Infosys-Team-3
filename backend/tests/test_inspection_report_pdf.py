"""Offline tests for the inspection report PDF builder (no DB, no FastAPI)."""
import copy

import pytest

from backend.services.inspection_report_pdf import build_inspection_report_pdf, evidence_hash

CLOSE_UP = {
    "id": 42, "asset_id": 7, "image_path": "/uploads/a1.jpg", "created_at": "2026-12-01T10:00:00",
    "severity_level": "medium", "confidence_score": 0.88, "recommended_action": "Seal and monitor. \u2265 0.3 mm \u2013 check",
    "defect_details": {
        "profile": "close_up",
        "measurements": {"max_width_mm": 0.22, "mean_width_mm": 0.12, "crack_density_percent": 1.2, "length_px": 912, "n_branch_points": 4},
        "uncertainty": {"image_uncertainty": 0.31, "tau": 0.4, "calibrated": True},
        "progression": {"change": {"status": "unregistered"}, "forecast": {"status": "insufficient_data"}},
        "engineering_report": {"priority": "SCHEDULED_MAINTENANCE", "priority_rank": 2, "action_code": "SEAL_AND_MONITOR",
                               "scale_status": "calibrated", "narrative": "Narrative \u2013 with unicode \u2265.",
                               "matched_rules": [{"rule_id": "CU-CAL-2", "citation_id": "ACI-224R-T4.1",
                                                  "clause_status": "placeholder_verify", "action_code": "SEAL_AND_MONITOR"}],
                               "verification": {"ok": True, "n_numbers_checked": 5, "n_citations_checked": 1}},
    },
}


def test_close_up_pdf_builds(tmp_path):
    pdf = build_inspection_report_pdf(CLOSE_UP, tmp_path)
    assert pdf.startswith(b"%PDF") and len(pdf) > 3000


def test_road_scene_and_sparse_records_do_not_crash(tmp_path):
    road = {"id": 1, "asset_id": 2, "image_path": "r.jpg", "defect_details": {"profile": "road_scene", "class_counts": {"D40": 2}}}
    assert build_inspection_report_pdf(road, tmp_path).startswith(b"%PDF")
    assert build_inspection_report_pdf({}, tmp_path).startswith(b"%PDF")
    assert build_inspection_report_pdf({"id": 3, "defect_details": None}, tmp_path).startswith(b"%PDF")


def test_missing_or_corrupt_images_are_skipped(tmp_path):
    (tmp_path / "a1.jpg").write_bytes(b"not an image")
    assert build_inspection_report_pdf(CLOSE_UP, tmp_path).startswith(b"%PDF")


def test_evidence_hash_ignores_signoff_but_tracks_evidence():
    h = evidence_hash(CLOSE_UP)
    signed = copy.deepcopy(CLOSE_UP)
    signed["defect_details"]["engineer_verification"] = {"status": "CONFIRMED", "reviewer": "A"}
    assert evidence_hash(signed) == h
    changed = copy.deepcopy(CLOSE_UP)
    changed["defect_details"]["measurements"]["max_width_mm"] = 0.23
    assert evidence_hash(changed) != h
    assert len(h) == 64
