# InfraScan - AI-Powered Crack & Damage Assessment for Civil Infrastructure

End-to-end civil infrastructure inspection platform combining computer vision defect detection, pixel-level crack segmentation, engineering rule evaluation, longitudinal progression tracking, maintenance prioritization, and cryptographically signed PDF inspection reporting.

## Key Capabilities

- **CV & ML Pipeline:** Detects longitudinal (`D00`), transverse (`D10`), alligator (`D20`), and pothole (`D40`) defects with calibrated confidence, Selective Flip-TTA, crack morphometrics, and OpenCV blur/luminance quality checks.
- **Standards & Progression (`data/ml/`):** Evaluates defects against `ACI-224R` / `IRC-82` rules, tracks repeat-visit crack growth, and documents model governance in `data/MODEL_CARD.md`.
- **Engineer Sign-Off & Prioritization:** Persists `CONFIRMED` / `AMENDED` / `REJECTED` verification with a SHA-256 `evidence_hash` (`PATCH /api/v1/predictions/{id}/review`) and ranks assets via `GET /api/v1/maintenance/priorities`.
- **Inspection Reports & Exports:** Generates multi-section **PDF** reports (`fpdf2`) with embedded evidence images and sign-off verification tables, plus **CSV**, **Excel (`.xlsx`)**, and **JSON** exports (`GET /api/v1/reports/{id}/export`).

## Quick Start

### Backend (FastAPI + SQLite)
```powershell
.\venv\Scripts\Activate.ps1
$env:DATABASE_URL = "sqlite:///./infrascan_local.db"
$env:ASYNC_DATABASE_URL = "sqlite+aiosqlite:///./infrascan_local.db"
python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
```

### Frontend (React + Vite)
```powershell
cd frontend
npm install
npm run dev
```

### Tests
```powershell
python -m pytest backend/tests/test_inspection_report_pdf.py backend/tests/test_prioritizer.py backend/tests/test_ml_pipeline.py -v
```

## License

Licensed under the **MIT License** ? see `LICENSE.md` for details.
