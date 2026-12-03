"""Offline tests for maintenance ranking (no DB / FastAPI)."""
import copy
from datetime import date, datetime

from data.ml.intel.prioritizer import rank_assets
from data.ml.rules.rule_engine import evaluate_inspection


def _rec(i, asset, when, det):
    det = copy.deepcopy(det)
    det["engineering_report"] = evaluate_inspection(det)
    return {"id": i, "asset_id": asset, "created_at": when, "defect_details": det}


CU = lambda w: {"profile": "close_up", "measurements": {"max_width_mm": w, "crack_density_percent": 1.0, "length_px": 400, "n_branch_points": 2}}
ROAD = {"profile": "road_scene", "class_counts": {"D00": 0, "D10": 0, "D20": 0, "D40": 4}}


def test_ranking_order_and_breakdown():
    recs = [_rec(1, 1, datetime(2026, 12, 1), CU(0.05)), _rec(2, 2, datetime(2026, 12, 1), ROAD), _rec(3, 3, datetime(2026, 12, 1), CU(0.22))]
    out = rank_assets(recs, today=date(2026, 12, 3))
    ids = [i["asset_id"] for i in out["items"]]
    assert ids == [2, 3, 1]
    assert out["items"][0]["priority"] == "URGENT_REVIEW" and sum(p["points"] for p in out["items"][0]["breakdown"]) == out["items"][0]["score"]
    assert [i["queue_position"] for i in out["items"]] == [1, 2, 3]


def test_latest_record_wins_and_trend():
    recs = [_rec(1, 5, datetime(2026, 10, 1), CU(0.05)), _rec(2, 5, datetime(2026, 12, 1), CU(0.35))]
    item = rank_assets(recs, today=date(2026, 12, 3))["items"][0]
    assert item["prediction_id"] == 2 and item["trend"] == "worsening" and item["n_inspections"] == 2


def test_engineer_override_and_rejection():
    a = _rec(1, 1, datetime(2026, 12, 1), CU(0.05))
    a["defect_details"]["engineer_verification"] = {"status": "AMENDED", "final_priority": "PRIORITY_MAINTENANCE"}
    b = _rec(2, 2, datetime(2026, 12, 1), ROAD)
    b["defect_details"]["engineer_verification"] = {"status": "REJECTED"}
    items = {i["asset_id"]: i for i in rank_assets([a, b], today=date(2026, 12, 3))["items"]}
    assert items[1]["priority"] == "PRIORITY_MAINTENANCE" and items[1]["priority_source"] == "engineer"
    assert items[2]["priority"] == "NO_ACTION" and items[2]["priority_source"] == "engineer_rejected"


def test_legacy_record_without_report_is_still_ranked():
    legacy = {"id": 9, "asset_id": 9, "created_at": "2026-11-01T00:00:00", "defect_details": ROAD}
    assert rank_assets([legacy])["items"][0]["priority"] == "URGENT_REVIEW"
