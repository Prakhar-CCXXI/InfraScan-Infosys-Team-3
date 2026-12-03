"""Professional inspection report PDF for InfraScan (fpdf2 only; no backend/DB imports).

    pdf_bytes = build_inspection_report_pdf(record_from_orm(prediction_row), upload_dir)

`record` is a plain dict with the Prediction columns (id, asset_id, image_path, image_filename, created_at,
severity_level, confidence_score, recommended_action, predicted_failure_date, defect_details). Everything inside
defect_details is optional; missing sections are skipped, never invented.
CLI check:  python backend/services/inspection_report_pdf.py record.json --uploads uploads --out report.pdf
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

from fpdf import FPDF
from fpdf.enums import XPos, YPos

NAVY, GREY, LIGHT = (24, 42, 74), (95, 105, 118), (242, 244, 247)
RANK_COLOUR = {0: (120, 130, 140), 1: (46, 139, 87), 2: (214, 150, 10), 3: (226, 102, 30), 4: (190, 30, 45)}
VERIFY_COLOUR = {"CONFIRMED": (46, 139, 87), "AMENDED": (214, 150, 10), "REJECTED": (190, 30, 45), "PENDING": (120, 130, 140)}
ROAD_NAMES = {"D00": "Longitudinal crack", "D10": "Transverse crack", "D20": "Alligator crack", "D40": "Pothole"}
_REPL = {"\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2265": ">=",
         "\u2264": "<=", "\u2192": "->", "\u2026": "...", "\u2022": "-", "\u00a0": " "}
_DISCLAIMER = "Visual screening only; cannot determine structural cause."

__all__ = ["build_inspection_report_pdf", "evidence_hash", "record_from_orm"]


def _t(x: Any) -> str:
    s = "" if x is None else str(x)
    for k, v in _REPL.items():
        s = s.replace(k, v)
    return s.encode("latin-1", "replace").decode("latin-1")


def _g(d: Any, *path: str, default: Any = None) -> Any:
    for p in path:
        if not isinstance(d, Mapping):
            return default
        d = d.get(p)
    return default if d is None else d


def _n(v: Any, nd: int = 2) -> str:
    if v is None or isinstance(v, bool):
        return "-"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return _t(v)
    return str(int(f)) if f == int(f) and abs(f) < 1e12 else f"{f:.{nd}f}".rstrip("0").rstrip(".")


def _dt(v: Any) -> str:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M UTC")
    return _t(v) if v else "-"


def record_from_orm(row: Any) -> dict:
    keys = ("id", "asset_id", "image_path", "image_filename", "created_at", "severity_level", "confidence_score",
            "recommended_action", "predicted_failure_date", "defect_summary", "defect_details")
    return {k: getattr(row, k, None) for k in keys}


def evidence_hash(record: Mapping[str, Any]) -> str:
    """SHA-256 over the CV/ML evidence. Engineer sign-off is excluded so it can change without breaking the hash."""
    det = dict(record.get("defect_details") or {})
    det.pop("engineer_verification", None)
    payload = {"id": record.get("id"), "asset_id": record.get("asset_id"), "created_at": str(record.get("created_at")),
               "severity_level": record.get("severity_level"), "recommended_action": record.get("recommended_action"),
               "defect_details": det}
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class _Doc(FPDF):
    def __init__(self, rid: str, ehash: str):
        super().__init__(format="A4")
        self.rid, self.ehash = rid, ehash
        self.set_margins(15, 15, 15)
        self.set_auto_page_break(True, 18)
        self.alias_nb_pages()

    def header(self):
        if self.page_no() == 1:
            return
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*GREY)
        self.cell(0, 6, _t(f"InfraScan inspection report  |  {self.rid}"), align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_draw_color(200, 205, 212)
        self.line(15, self.get_y(), 195, self.get_y())
        self.ln(3)

    def footer(self):
        self.set_y(-14)
        self.set_font("Helvetica", "", 7)
        self.set_text_color(*GREY)
        self.cell(0, 4, _t(f"Evidence SHA-256: {self.ehash[:32]}...   |   {_DISCLAIMER}"), align="L",
                  new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.cell(0, 4, f"Page {self.page_no()} of {{nb}}", align="R")

    # ---- helpers
    def h2(self, text: str):
        if self.get_y() > 255:
            self.add_page()
        self.ln(3)
        self.set_font("Helvetica", "B", 11)
        self.set_text_color(*NAVY)
        self.cell(0, 7, _t(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_draw_color(*NAVY)
        self.line(15, self.get_y(), 195, self.get_y())
        self.ln(2)
        self.set_text_color(30, 35, 45)
        self.set_font("Helvetica", "", 9.5)

    def para(self, text: str, size: float = 9.5, bold: bool = False, colour=(30, 35, 45)):
        self.set_font("Helvetica", "B" if bold else "", size)
        self.set_text_color(*colour)
        self.multi_cell(0, 5, _t(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_text_color(30, 35, 45)

    def table(self, rows, widths, header: Optional[list] = None):
        """Simple wrapped-cell table (fpdf2's table() mis-styles rows across versions)."""
        def draw(row, fill, bold=False, colour=(30, 35, 45)):
            self.set_font("Helvetica", "B" if bold else "", 9)
            n = max(len(self.multi_cell(w - 2, 5.2, _t(c), dry_run=True, output="LINES")) for w, c in zip(widths, row))
            h = 5.2 * max(n, 1) + 1.6
            if self.get_y() + h > 278:
                self.add_page()
            x, y = self.l_margin, self.get_y()
            for w, c in zip(widths, row):
                self.set_fill_color(*fill)
                self.rect(x, y, w, h, "F")
                self.set_text_color(*colour)
                self.set_xy(x + 1, y + 0.8)
                self.multi_cell(w - 2, 5.2, _t(c), new_x=XPos.RIGHT, new_y=YPos.TOP)
                x += w
            self.set_xy(self.l_margin, y + h)
        if header:
            draw(header, NAVY, True, (255, 255, 255))
        for i, row in enumerate(rows):
            draw(row, (246, 247, 250) if i % 2 else (255, 255, 255))
        self.set_text_color(30, 35, 45)
        self.set_font("Helvetica", "", 9.5)
        self.ln(1)

    def badge(self, text: str, colour, w: float = 0, h: float = 9, size: float = 11):
        self.set_fill_color(*colour)
        self.set_text_color(255, 255, 255)
        self.set_font("Helvetica", "B", size)
        self.cell(w, h, _t(text), fill=True, align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_text_color(30, 35, 45)
        self.set_font("Helvetica", "", 9.5)


def _jpeg(path: Path, max_px: int = 1000) -> Optional[tuple[io.BytesIO, float]]:
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((max_px, max_px))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=82)
            buf.seek(0)
            return buf, im.height / im.width
    except Exception:
        return None


def _find_images(record: Mapping[str, Any], upload_dir: Path) -> list[tuple[str, Path]]:
    det = record.get("defect_details") or {}
    name = Path(str(record.get("image_path") or record.get("image_filename") or "").replace("\\", "/")).name
    stem = Path(name).stem
    vis = {k: Path(str(v)).name for k, v in (_g(det, "visuals", default={}) or {}).items() if isinstance(v, str)}
    cands = [("Original image", name), ("Detection overlay", vis.get("overlay") or f"{stem}_overlay.jpg"),
             ("Change map vs previous visit (green stable, red new growth, cyan shifted)", vis.get("change") or f"{stem}_change.jpg")]
    return [(cap, upload_dir / n) for cap, n in cands if n and (upload_dir / n).is_file()]


def _image_block(pdf: _Doc, imgs: list[tuple[str, Path]]):
    col_w, i = 88, 0
    while i < len(imgs):
        pair = []
        for cap, p in imgs[i:i + 2]:
            j = _jpeg(p)
            if j:
                pair.append((cap, j))
        i += 2
        if not pair:
            continue
        h = max(col_w * ratio for _, (_, ratio) in pair)
        if pdf.get_y() + h + 12 > 280:
            pdf.add_page()
        y0 = pdf.get_y()
        for k, (cap, (buf, ratio)) in enumerate(pair):
            x = 15 + k * (col_w + 4)
            pdf.image(buf, x=x, y=y0, w=col_w)
            pdf.set_xy(x, y0 + col_w * ratio + 0.5)
            pdf.set_font("Helvetica", "I", 7.5)
            pdf.set_text_color(*GREY)
            pdf.multi_cell(col_w, 3.6, _t(cap), new_x=XPos.LEFT, new_y=YPos.NEXT)
        pdf.set_xy(15, y0 + h + 9)
        pdf.set_text_color(30, 35, 45)


def build_inspection_report_pdf(record: Mapping[str, Any], upload_dir: Path | str, *,
                                generated_at: Optional[datetime] = None) -> bytes:
    upload_dir = Path(upload_dir)
    det: Mapping[str, Any] = record.get("defect_details") or {}
    rep: Mapping[str, Any] = det.get("engineering_report") or {}
    meas: Mapping[str, Any] = det.get("measurements") or {}
    ver: Mapping[str, Any] = det.get("engineer_verification") or {}
    unc: Mapping[str, Any] = det.get("uncertainty") or {}
    prog: Mapping[str, Any] = det.get("progression") or {}
    eh = evidence_hash(record)
    rid = f"INF-{int(record.get('id') or 0):06d}"
    profile = det.get("profile") or rep.get("profile") or "-"
    rank = rep.get("priority_rank")
    colour = RANK_COLOUR.get(rank, (120, 130, 140))

    pdf = _Doc(rid, eh)
    pdf.add_page()
    # ---- title band
    pdf.set_fill_color(*NAVY)
    pdf.rect(0, 0, 210, 30, "F")
    pdf.set_xy(15, 8)
    pdf.set_font("Helvetica", "B", 19)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(110, 8, "InfraScan", new_x=XPos.RIGHT, new_y=YPos.TOP)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(70, 8, _t(rid), align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.set_font("Helvetica", "", 10.5)
    pdf.cell(0, 7, "Visual Inspection and Maintenance Screening Report", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_y(36)
    pdf.set_text_color(30, 35, 45)

    # ---- metadata
    pdf.table([
        ["Asset ID", _t(record.get("asset_id")), "Inspection date", _dt(record.get("created_at"))],
        ["Analysis profile", _t(str(profile).replace("_", " ")), "Report generated", _dt(generated_at or datetime.now())],
        ["Image file", Path(str(record.get("image_path") or record.get("image_filename") or "-").replace("\\", "/")).name,
         "Scale", _t(str(rep.get("scale_status", "-")).replace("_", " "))],
        ["Model severity", _t(record.get("severity_level") or "-"),
         "Model confidence", _n(record.get("confidence_score"), 3)],
    ], widths=(28, 62, 32, 58))

    # ---- priority
    pdf.h2("Maintenance priority")
    if rep:
        pdf.badge(f"{str(rep.get('priority', 'NOT RATED')).replace('_', ' ')}   |   {rep.get('action_code', '')}", colour)
        if rep.get("priority_escalated"):
            pdf.para("Priority was raised above the base rule tier by the modifiers listed under traceability.", 8.5, colour=GREY)
        if rep.get("engineer_review_required"):
            pdf.para("ENGINEER REVIEW REQUIRED before any maintenance decision.", 9.5, bold=True, colour=RANK_COLOUR[4])
    else:
        pdf.badge("NOT RATED (no rule-engine report stored for this record)", RANK_COLOUR[0])
    pdf.ln(1)
    pdf.set_fill_color(*LIGHT)
    pdf.multi_cell(0, 5.5, _t(record.get("recommended_action") or rep.get("recommended_action") or "-"), fill=True,
                   border=0, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # ---- engineer verification
    pdf.h2("Engineer verification")
    legacy = str(det.get("review_status") or "")
    status = str(ver.get("status") or ("PENDING" if not legacy or "pending" in legacy.lower() else legacy)).upper()
    pdf.badge(f"STATUS: {status}" + ("" if ver else "  (no sign-off recorded)"), VERIFY_COLOUR.get(status, VERIFY_COLOUR["PENDING"]), h=8, size=10)
    if ver:
        pdf.table([["Reviewer", ver.get("reviewer") or "-", "Reviewed at", _dt(ver.get("reviewed_at"))],
                   ["Final priority", ver.get("final_priority") or "-", "Verified evidence hash",
                    ("matches" if ver.get("evidence_hash") == eh else "DIFFERS from current record") if ver.get("evidence_hash") else "-"]],
                  widths=(28, 62, 38, 52))
        if ver.get("notes"):
            pdf.para("Notes: " + str(ver["notes"]), 9)
    else:
        pdf.para("Engineer: ______________________   Signature: ______________________   Date: ______________", 9, colour=GREY)

    # ---- evidence images
    imgs = _find_images(record, upload_dir)
    if imgs:
        pdf.h2("Visual evidence")
        _image_block(pdf, imgs)

    # ---- measurements
    pdf.h2("Measurements")
    rows = []
    if profile == "road_scene" or det.get("class_counts") and not meas:
        for code, nm in ROAD_NAMES.items():
            rows.append([code, nm, _n(_g(det, "class_counts", code, default=0), 0)])
        pdf.table(rows, widths=(20, 110, 50), header=["Class", "Defect type", "Detections"])
    elif meas:
        cal = rep.get("scale_status") == "calibrated" or meas.get("max_width_mm") is not None
        for lab, key, unit in (("Maximum crack width", "max_width_mm", "mm"), ("Mean crack width", "mean_width_mm", "mm"),
                               ("Maximum crack width", "max_width_px", "px"), ("Mean crack width", "mean_width_px", "px"),
                               ("Crack density", "crack_density_percent", "%"), ("Skeleton length", "length_px", "px"),
                               ("Crack area", "area_px", "px"), ("Branch points", "n_branch_points", ""),
                               ("Dominant orientation", "orientation_deg", "deg")):
            if meas.get(key) is None or (unit == "px" and key.endswith("width_px") and cal):
                continue
            rows.append([lab, f"{_n(meas.get(key))} {unit}".strip()])
        if not cal:
            rows.append(["Scale", "Not calibrated: no millimetre values are reported"])
        pdf.table(rows, widths=(70, 110), header=["Quantity", "Value"])
    else:
        pdf.para("No measurements stored.", 9, colour=GREY)

    # ---- findings
    if rep.get("narrative"):
        pdf.h2("Findings and recommendation")
        pdf.para(rep["narrative"], 9)

    # ---- progression
    if prog:
        pdf.h2("Progression (multi-visit)")
        ch, cm, fc = prog.get("change") or {}, _g(prog, "change", "change_metrics", default={}) or {}, prog.get("forecast") or {}
        rows = [["Change detection", _t(str(ch.get("status", "-")).replace("_", " "))]]
        if cm:
            rows += [["New crack length", f"{_n(cm.get('new_crack_length_px'))} px"], ["Net length change", f"{_n(cm.get('length_growth_pct'))} %"],
                     ["Width ratio vs previous", _n(cm.get("width_ratio"), 3)],
                     ["Growth / widening detected", f"{cm.get('growth_detected')} / {cm.get('widening_detected')}"]]
        rows.append(["Trend forecast", _t(str(fc.get("status", "-")).replace("_", " "))])
        if fc.get("expected_date"):
            rows += [["Expected threshold date", f"{fc.get('expected_date')} (range {fc.get('earliest_date') or '-'} to {fc.get('latest_date') or 'open-ended'})"],
                     ["Tracked metric", f"{fc.get('metric')} toward {_n(fc.get('threshold'))} {fc.get('unit') or ''}"]]
        pdf.table(rows, widths=(60, 120))
        pdf.para("Trend extrapolation only; not a validated structural failure model.", 8.5, colour=GREY)

    # ---- uncertainty
    if unc:
        pdf.h2("Model confidence and uncertainty")
        band = unc.get("severity_band") or {}
        rows = [["Image uncertainty", f"{_n(unc.get('image_uncertainty'), 3)} (escalation threshold {_n(unc.get('tau'), 3)}, calibrated: {unc.get('calibrated')})"],
                ["Test-time augmentation", "applied" if unc.get("tta_escalated") else "not needed"],
                ["Crack confidence (skeleton)", _n(unc.get("image_crack_confidence"), 3)]]
        if band:
            rows.append(["Severity band", f"{_n(band.get('score'))} (plausible {_n(band.get('lower'))} to {_n(band.get('upper'))})"])
        pdf.table(rows, widths=(60, 120))
        comps = (unc.get("components") or [])[:6]
        if comps:
            pdf.table([[c.get("label"), _n(c.get("area_px"), 0), _n(c.get("mask_confidence"), 3), _n(c.get("min_confidence"), 3)] for c in comps],
                      widths=(30, 40, 55, 55), header=["Crack #", "Area (px)", "Mean confidence", "Min confidence"])

    # ---- traceability
    if rep.get("matched_rules"):
        pdf.h2("Standards traceability")
        pdf.table([[m.get("rule_id"), m.get("citation_id"), str(m.get("clause_status", "")).replace("_", " "), m.get("action_code") or "modifier"]
                   for m in rep["matched_rules"]], widths=(35, 50, 45, 50), header=["Rule", "Citation", "Status", "Action"])
        pdf.para(rep.get("standards_notice") or "Clause references are indicative and must be verified against the licensed documents.", 8.5, colour=GREY)

    # ---- integrity
    pdf.h2("Evidence integrity")
    v = rep.get("verification") or {}
    pdf.table([["Evidence SHA-256", eh], ["Rule set", _t(rep.get("rules_version") or "-")],
               ["Automated claim check", ("passed" if v.get("ok") else "FAILED / not run") + f" ({v.get('n_numbers_checked', 0)} numbers, {v.get('n_citations_checked', 0)} citations checked)"]],
              widths=(40, 140))
    pdf.para(rep.get("disclaimer") or _DISCLAIMER, 9, bold=True)
    return bytes(pdf.output())


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("record_json"); ap.add_argument("--uploads", default="uploads"); ap.add_argument("--out", default="report.pdf")
    a = ap.parse_args()
    Path(a.out).write_bytes(build_inspection_report_pdf(json.loads(Path(a.record_json).read_text(encoding="utf-8")), a.uploads))
    print("wrote", a.out)
