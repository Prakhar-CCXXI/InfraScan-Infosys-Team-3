"""Maintenance prioritisation endpoints (read-only, no schema change)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select

from backend.api.routes.predictions import Prediction
from backend.db.session import get_async_db
from backend.services.inspection_report_pdf import record_from_orm
from data.ml.intel.prioritizer import rank_assets

router = APIRouter(prefix="/api/v1", tags=["maintenance"])


@router.get("/maintenance/priorities", summary="Ranked maintenance queue (latest inspection per asset)")
async def maintenance_priorities(
    limit: int = Query(50, ge=1, le=500),
    min_rank: int = Query(0, ge=0, le=4, description="0 NO_ACTION .. 4 URGENT_REVIEW"),
    db: Any = Depends(get_async_db),
) -> dict[str, Any]:
    rows = (await db.execute(select(Prediction).order_by(desc(Prediction.id)).limit(2000))).scalars().all()
    out = rank_assets([record_from_orm(r) for r in rows])
    out["items"] = [i for i in out["items"] if i["priority_rank"] >= min_rank][:limit]
    return out
