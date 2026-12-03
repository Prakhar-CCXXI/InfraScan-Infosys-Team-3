"""Transparent maintenance prioritisation over stored inspections (pure functions, no DB).

rank_assets(records) -> {"items": [...], "summary": {...}}
`records` = dicts with id, asset_id, created_at, defect_details (see backend.services.inspection_report_pdf.record_from_orm).
Latest record per asset_id is ranked; the previous record gives the trend. Every score point is itemised.
Engineer sign-off wins: CONFIRMED/AMENDED use final_priority, REJECTED drops the item to NO_ACTION.
Note: predictions.asset_id is an integer and is not linked to infrastructure_assets (UUID) in the current schema.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Mapping, Optional

from data.ml.rules.rule_engine import evaluate_inspection

RANK_LABEL = {0: "NO_ACTION", 1: "ROUTINE_MONITORING", 2: "SCHEDULED_MAINTENANCE", 3: "PRIORITY_MAINTENANCE", 4: "URGENT_REVIEW"}
LABEL_RANK = {v: k for k, v in RANK_LABEL.items()}
__all__ = ["rank_assets", "rule_input", "RANK_LABEL", "LABEL_RANK"]


def rule_input(details: Mapping[str, Any]) -> dict:
    """Same raw_inference fallback the upload route applies before calling the rule engine."""
    out = dict(details or {})
    raw = out.get("raw_inference")
    if isinstance(raw, Mapping):
        for k in ("measurements", "class_counts", "warnings", "severity"):
            if out.get(k) is None and raw.get(k) is not None:
                out[k] = raw[k]
    return out


def _ts(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v.replace(tzinfo=None) if v.tzinfo is None else v.astimezone(timezone.utc).replace(tzinfo=None)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d.replace(tzinfo=None) if d.tzinfo is None else d.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return datetime.min


def _model_rep(rec: Mapping[str, Any]) -> dict:
    d = rec.get("defect_details") or {}
    return d.get("engineering_report") or evaluate_inspection(rule_input(d))


def _days_to(iso: Optional[str], today: date) -> Optional[int]:
    try:
        return (date.fromisoformat(str(iso)[:10]) - today).days if iso else None
    except ValueError:
        return None


def _score(rec: Mapping[str, Any], prev: Optional[Mapping[str, Any]], today: date) -> dict:
    d = rec.get("defect_details") or {}
    rep = _model_rep(rec)
    ver = d.get("engineer_verification") or {}
    vstat = str(ver.get("status", "")).upper()
    base_rank = int(rep.get("priority_rank", 0) or 0)
    final = LABEL_RANK.get(str(ver.get("final_priority", "")).upper())
    if vstat in {"CONFIRMED", "AMENDED"} and final is not None:
        rank, source = final, "engineer"
    elif vstat == "REJECTED":
        rank, source = 0, "engineer_rejected"
    else:
        rank, source = base_rank, "model"

    pts: list[dict] = [{"factor": f"priority tier ({RANK_LABEL[rank].replace('_', ' ').lower()})", "points": rank * 14}]
    pf = rep.get("progression_flag") or {}
    rules = {m.get("rule_id") for m in rep.get("matched_rules", [])}
    fc = (d.get("progression") or {}).get("forecast") or {}
    days = _days_to(fc.get("expected_date"), today) if fc.get("status") == "ok" else None
    if source != "engineer_rejected":
        if pf.get("threshold_exceeded"):
            pts.append({"factor": "critical threshold already exceeded", "points": 20})
        if pf.get("active_growth"):
            pts.append({"factor": "active crack growth since previous visit", "points": 12})
        if pf.get("widening"):
            pts.append({"factor": "crack widening since previous visit", "points": 8})
        if days is not None:
            p = 12 if days <= 90 else 8 if days <= 180 else 4 if days <= 365 else 0
            if p:
                pts.append({"factor": f"forecast threshold within {days} days", "points": p})
        if "RS-MOD-MULTI-D40" in rules:
            pts.append({"factor": "multiple potholes", "points": 6})
        if "RS-MOD-COMBINED" in rules:
            pts.append({"factor": "alligator cracking with potholes", "points": 6})
    trend = "first_record"
    if prev is not None:
        pr = int(_model_rep(prev).get("priority_rank", 0) or 0)
        trend = "worsening" if base_rank > pr else "improving" if base_rank < pr else "stable"
        if trend == "worsening" and source == "model":
            pts.append({"factor": "worse than previous inspection", "points": 6})
    score = min(100, sum(p["points"] for p in pts))
    needs_ver = bool(rep.get("engineer_review_required")) and vstat not in {"CONFIRMED", "AMENDED", "REJECTED"}
    return {
        "asset_id": rec.get("asset_id"), "prediction_id": rec.get("id"), "inspected_at": str(rec.get("created_at")),
        "profile": rep.get("profile") or d.get("profile"), "priority": RANK_LABEL[rank], "priority_rank": rank,
        "priority_source": source, "score": score, "breakdown": pts, "action_code": rep.get("action_code"),
        "recommended_action": rep.get("recommended_action") or rec.get("recommended_action"),
        "trend": trend, "days_to_threshold": days, "needs_engineer_verification": needs_ver,
        "verification_status": vstat or "PENDING", "high_model_uncertainty": bool((rep.get("uncertainty_flag") or {}).get("high_model_uncertainty")),
    }


def rank_assets(records: list[Mapping[str, Any]], *, today: Optional[date] = None) -> dict:
    today = today or date.today()
    by_asset: dict[Any, list[Mapping[str, Any]]] = {}
    for r in records:
        by_asset.setdefault(r.get("asset_id"), []).append(r)
    items = []
    for aid, recs in by_asset.items():
        recs.sort(key=lambda r: (_ts(r.get("created_at")), r.get("id") or 0), reverse=True)
        item = _score(recs[0], recs[1] if len(recs) > 1 else None, today)
        item["n_inspections"] = len(recs)
        items.append(item)
    items.sort(key=lambda i: (-i["priority_rank"], -i["score"], -(_ts(i["inspected_at"]) - datetime.min).total_seconds()))
    for n, it in enumerate(items, 1):
        it["queue_position"] = n
    summary = {RANK_LABEL[k].lower(): sum(1 for i in items if i["priority_rank"] == k) for k in (4, 3, 2, 1, 0)}
    summary.update(total_assets=len(items), needs_engineer_verification=sum(i["needs_engineer_verification"] for i in items))
    return {"generated_on": today.isoformat(), "summary": summary, "items": items}
