from __future__ import annotations

import csv
import io
import json
import asyncio
import logging
from pathlib import Path
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fpdf import FPDF
from openpyxl import Workbook
from sqlalchemy import desc, select
from backend.api.routes.predictions import Prediction, _serialize_analysis, settings
from backend.db.session import get_async_db

router = APIRouter(prefix="/api/v1", tags=["reports", "notifications"])
logger = logging.getLogger(__name__)
READ_STATE_PATH = Path("data/notifications_read.json")


def _load_read_ids() -> set[str]:
    if not READ_STATE_PATH.exists():
        return set()
    try:
        return set(json.loads(READ_STATE_PATH.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save_read_ids(ids: set[str]) -> None:
    READ_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    READ_STATE_PATH.write_text(json.dumps(sorted(ids), indent=2), encoding="utf-8")


async def _fetch_prediction(db: Any, prediction_id: int) -> Prediction:
    stmt = select(Prediction).where(Prediction.id == prediction_id)
    res = await db.execute(stmt)
    pred = res.scalar_one_or_none()
    if pred is None:
        raise HTTPException(status_code=404, detail=f"Prediction {prediction_id} not found")
    return pred


def _flat_row(data: dict[str, Any]) -> dict[str, Any]:
    rep = data.get("engineering_report") or {}
    unc = data.get("uncertainty") or {}
    iq = data.get("image_quality") or {}
    cracks = data.get("cracks") or []
    c0 = cracks[0] if cracks else {}
    return {
        "inspection_id": data.get("inspectionId"),
        "asset_id": data.get("assetId"),
        "profile": data.get("profile"),
        "severity": data.get("severity"),
        "severity_score": data.get("severityScore"),
        "priority": rep.get("priority", ""),
        "recommended_action": rep.get("recommended_action", ""),
        "length": c0.get("lengthPx", ""),
        "avg_width": c0.get("avgWidthPx", ""),
        "max_width": c0.get("maxWidthPx", ""),
        "area": c0.get("areaPx", ""),
        "crack_confidence": unc.get("image_crack_confidence", ""),
        "image_uncertainty": unc.get("image_uncertainty", ""),
        "tta_escalated": unc.get("tta_escalated", ""),
        "quality_grade": iq.get("quality_grade", ""),
        "blur_score": iq.get("blur_score", ""),
        "brightness": iq.get("brightness", ""),
    }


def _pdf_safe(text: Any) -> str:
    return str(text).encode("latin-1", "replace").decode("latin-1")


def _build_pdf_bytes(data: dict[str, Any]) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)
    w = pdf.w - pdf.l_margin - pdf.r_margin

    pdf.set_font("Helvetica", "B", 16)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w, 10, _pdf_safe(f"InfraScan Inspection Report - {data.get('inspectionId')}"))

    pdf.set_font("Helvetica", "", 10)
    rep = data.get("engineering_report") or {}
    unc = data.get("uncertainty") or {}
    iq = data.get("image_quality") or {}

    lines = [
        f"Asset ID: {data.get('assetId')} | Profile: {data.get('profile')} | Sensitivity: {data.get('sensitivity')}",
        f"Severity: {data.get('severity')} (Score: {data.get('severityScore')}/100)",
        f"Priority: {rep.get('priority', 'N/A')} | Scale: {rep.get('scale_status', 'uncalibrated')}",
        f"Recommended Action: {rep.get('recommended_action', 'N/A')}",
    ]
    if unc:
        lines.append(
            f"Uncertainty: u={unc.get('image_uncertainty')} (tau={unc.get('tau')}) | "
            f"Crack Confidence={unc.get('image_crack_confidence')} | TTA Escalated={unc.get('tta_escalated')}"
        )
    if iq:
        lines.append(
            f"Image Quality: {iq.get('quality_grade')} | Blur={iq.get('blur_score')} | Brightness={iq.get('brightness')}"
        )

    for line in lines:
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(w, 7, _pdf_safe(line))

    cracks = data.get("cracks") or []
    if cracks:
        pdf.ln(3)
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(w, 8, "Crack Measurements")
        pdf.set_font("Helvetica", "", 10)
        c0 = cracks[0]
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(
            w,
            6,
            _pdf_safe(
                f"Type: {c0.get('type')} | Length: {c0.get('lengthPx')} | "
                f"Avg Width: {c0.get('avgWidthPx')} | Max Width: {c0.get('maxWidthPx')} | "
                f"Area: {c0.get('areaPx')} | Orientation: {c0.get('orientationDeg')} deg"
            ),
        )

    disclaimer = rep.get("disclaimer") or (
        "Visual screening only. Image-based assessments are decision support only and "
        "require qualified engineering review before any structural safety conclusion."
    )
    pdf.ln(5)
    pdf.set_font("Helvetica", "I", 9)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(w, 5, _pdf_safe(disclaimer))

    out = pdf.output()
    return out.encode("latin-1") if isinstance(out, str) else bytes(out)


def _build_xlsx_bytes(rows: list[dict[str, Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "InfraScan Reports"
    if rows:
        headers = list(rows[0].keys())
        ws.append(headers)
        for r in rows:
            ws.append([r.get(h, "") for h in headers])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.get("/reports/{prediction_id}/export")
async def export_single_report(
    prediction_id: int,
    format: str = Query("pdf", pattern="^(pdf|csv|xlsx|json)$"),
    db: Any = Depends(get_async_db),
):
    pred = await _fetch_prediction(db, prediction_id)
    data = _serialize_analysis(pred)
    fname = f"infrascan_PRED-{prediction_id}"

    if format == "json":
        return JSONResponse(content=data)

    if format == "csv":
        row = _flat_row(data)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(row.keys()))
        writer.writeheader()
        writer.writerow(row)
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{fname}.csv"'},
        )

    if format == "xlsx":
        content = _build_xlsx_bytes([_flat_row(data)])
        return StreamingResponse(
            io.BytesIO(content),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}.xlsx"'},
        )

    try:
        from backend.services.inspection_report_pdf import build_inspection_report_pdf, record_from_orm
        pdf_bytes = await asyncio.to_thread(build_inspection_report_pdf, record_from_orm(pred), Path(settings.UPLOAD_DIR))
    except Exception:
        logger.warning("Professional PDF failed; using legacy PDF", exc_info=True)
        pdf_bytes = _build_pdf_bytes(data)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}.pdf"'},
    )


@router.get("/reports/export")
async def export_all_reports(
    format: str = Query("xlsx", pattern="^(csv|xlsx)$"),
    limit: int = Query(100, ge=1, le=500),
    db: Any = Depends(get_async_db),
):
    res = await db.execute(select(Prediction).order_by(desc(Prediction.id)).limit(limit))
    preds = res.scalars().all()
    rows = [_flat_row(_serialize_analysis(p)) for p in preds]

    if format == "csv":
        buf = io.StringIO()
        if rows:
            writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="infrascan_reports.csv"'},
        )

    content = _build_xlsx_bytes(rows)
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="infrascan_reports.xlsx"'},
    )


@router.get("/notifications")
async def list_notifications(db: Any = Depends(get_async_db)):
    read_ids = _load_read_ids()
    res = await db.execute(select(Prediction).order_by(desc(Prediction.id)).limit(30))
    preds = res.scalars().all()

    items: list[dict[str, Any]] = []
    for p in preds:
        data = _serialize_analysis(p)
        rep = data.get("engineering_report") or {}
        unc = data.get("uncertainty") or {}
        prog = (data.get("progression") or {}).get("change") or {}

        nid = f"NOTIF-{p.id}"
        priority = rep.get("priority") or ""
        sev = str(data.get("severity") or "")

        if priority == "URGENT_REVIEW" or "critical" in sev.lower() or "severe" in sev.lower():
            level = "Critical"
            title = f"Engineering review required ({data.get('inspectionId')})"
            msg = rep.get("recommended_action") or f"{sev} detected; qualified engineering review required."
        elif prog.get("active_growth") or prog.get("widening"):
            level = "High"
            title = f"Active crack progression ({data.get('inspectionId')})"
            msg = "Crack growth or widening detected compared to the previous visit."
        elif (rep.get("uncertainty_flag") or {}).get("field_verification_required") or unc.get("tta_escalated"):
            level = "Medium"
            title = f"High model uncertainty ({data.get('inspectionId')})"
            msg = "Field verification recommended due to elevated segmentation uncertainty."
        else:
            level = "Informational"
            title = f"Inspection completed ({data.get('inspectionId')})"
            msg = rep.get("recommended_action") or f"Assessment finished with severity: {sev or 'Recorded'}."

        ts = getattr(p, "created_at", None)
        items.append(
            {
                "id": nid,
                "predictionId": p.id,
                "assetId": p.asset_id,
                "level": level,
                "severity": level,
                "title": title,
                "message": msg,
                "read": nid in read_ids,
                "createdAt": ts.isoformat() if ts else "",
            }
        )
    return items


@router.post("/notifications/{notif_id}/read")
async def mark_notification_read(notif_id: str, db: Any = Depends(get_async_db)):
    read_ids = _load_read_ids()
    if notif_id == "all":
        res = await db.execute(select(Prediction.id).order_by(desc(Prediction.id)).limit(100))
        for pid in res.scalars().all():
            read_ids.add(f"NOTIF-{pid}")
    else:
        read_ids.add(notif_id)
    _save_read_ids(read_ids)
    return {"status": "ok", "read_count": len(read_ids)}
