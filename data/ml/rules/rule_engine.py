"""Deterministic visual-screening rule engine + numeric/citation/causal verifier for InfraScan.

    report = evaluate_inspection(defect_details)          # <5 ms, no LLM, never raises
    check  = verify_report(text, input_json, allowed_citations, fallback_text=template)

Rules live in standards_rules.yaml (PyYAML) or the generated standards_rules.fallback.json
(`python rule_engine.py --export-json`). Clause IDs are paraphrased placeholders: verify before relying.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

__all__ = ["evaluate_inspection", "verify_report", "extract_features", "load_rules", "allowed_numbers_for"]

_HERE = Path(__file__).resolve().parent
RULES_YAML = _HERE / "standards_rules.yaml"
RULES_JSON = _HERE / "standards_rules.fallback.json"
_RULES: dict[str, Any] = {}


# ----------------------------------------------------------------------------- rules I/O
def load_rules(path: Optional[Path] = None, *, reload: bool = False) -> dict:
    key = str(path or os.getenv("INFRASCAN_RULES_PATH") or "")
    if _RULES.get("_key") == key and not reload and "data" in _RULES:
        return _RULES["data"]
    p = Path(key) if key else RULES_YAML
    data = None
    if p.suffix in {".yaml", ".yml"}:
        try:
            import yaml
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
        except ImportError:
            p = RULES_JSON                     # PyYAML missing -> pure-Python JSON fallback
    if data is None:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
    data["ranks"] = {int(k): v for k, v in data["ranks"].items()}
    data["all_citations"] = {r["citation_id"] for r in data["rules"]}
    _RULES.update(_key=key, data=data)
    return data


# ----------------------------------------------------------------------------- features
_SEV_HIGH = {"high", "critical", "severe", "very high", "very_high"}


def _num(x: Any) -> Optional[float]:
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _codes(details: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    srcs = [details.get("warnings"), (details.get("uncertainty") or {}).get("warnings")]
    for src in srcs:
        for w in (src or []):
            if isinstance(w, str):
                out.add(w.strip().upper())
            elif isinstance(w, Mapping):
                for k in ("code", "type", "id", "name"):
                    if isinstance(w.get(k), str):
                        out.add(w[k].strip().upper())
    return out


def _fmt(v: Any) -> str:
    if v is None:
        return "not available"
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        s = f"{round(v, 3):.3f}".rstrip("0").rstrip(".")
        return s if s not in {"", "-0"} else "0"
    return str(v)


_METRIC_LABEL = {"max_width_mm": "maximum crack width", "crack_density_percent": "crack density",
                 "length_px": "crack length"}


def extract_features(details: Mapping[str, Any]) -> dict[str, Any]:
    meas = details.get("measurements") or {}
    counts = details.get("class_counts") or {}
    cnt = {k: int(_num(counts.get(k.upper())) or 0) for k in ("d00", "d10", "d20", "d40")}
    profile = details.get("profile") or details.get("resolved_profile")
    if profile not in {"close_up", "road_scene"}:
        profile = "road_scene" if (sum(cnt.values()) > 0 and not meas) else "close_up"

    mpp = _num(meas.get("mm_per_px")) or _num(details.get("mm_per_px"))
    width_mm = _num(meas.get("max_width_mm"))
    if width_mm is None and mpp and _num(meas.get("max_width_px")) is not None:
        width_mm = _num(meas.get("max_width_px")) * mpp
    density = _num(meas.get("crack_density_percent"))
    length = _num(meas.get("length_px"))
    area = _num(meas.get("area_px"))
    branches = _num(meas.get("n_branch_points"))
    total = sum(cnt.values())
    if profile == "road_scene":
        has_crack, scale = total > 0, "not_applicable"
    else:
        has_crack = any(v is not None and v > 0 for v in (density, length, area))
        scale = "calibrated" if width_mm is not None else "uncalibrated"

    codes = _codes(details)
    unc = details.get("uncertainty") or {}
    u, tau = _num(unc.get("image_uncertainty")), _num(unc.get("tau"))
    unc_calibrated = unc.get("calibrated", True) is not False
    by_metric = bool(unc_calibrated and u is not None and tau is not None and u >= tau)
    high = "HIGH_MODEL_UNCERTAINTY" in codes or by_metric
    band = unc.get("severity_band") if isinstance(unc.get("severity_band"), Mapping) else None
    band_text = ""
    if band and all(_num(band.get(k)) is not None for k in ("score", "lower", "upper")):
        band_text = (f"Severity score {_fmt(_num(band['score']))} "
                     f"(plausible range {_fmt(_num(band['lower']))} to {_fmt(_num(band['upper']))}).")
    if u is not None and tau is not None:
        detail = f"image uncertainty {_fmt(u)} against escalation threshold {_fmt(tau)}"
    else:
        detail = "flagged by the model warning"

    prog = details.get("progression") or {}
    change = prog.get("change") or {}
    cm = change.get("change_metrics") or {}
    fc = prog.get("forecast") or {}
    fstat = fc.get("status")

    feats = {
        "profile": profile, "scale_status": scale, "has_crack": bool(has_crack),
        "max_width_mm": width_mm, "mm_per_px": mpp, "crack_density_percent": density, "length_px": length,
        "n_branch_points": int(branches) if branches is not None else None,
        "d00": cnt["d00"], "d10": cnt["d10"], "d20": cnt["d20"], "d40": cnt["d40"], "total_defects": total,
        "fallback_flag": "HAIRLINE_CRACK_CLASSIFIER_FALLBACK" in codes,
        "high_uncertainty": high, "uncertainty_by_metric": by_metric, "uncertainty_calibrated": unc_calibrated,
        "image_uncertainty": u, "tau": tau, "uncertainty_detail": detail, "severity_band_text": band_text,
        "severity_high": str(details.get("severity_level", "")).strip().lower() in _SEV_HIGH,
        "change_status": change.get("status"),
        "growth_detected": cm.get("growth_detected") is True, "widening_detected": cm.get("widening_detected") is True,
        "new_crack_length_px": _num(cm.get("new_crack_length_px")), "width_ratio": _num(cm.get("width_ratio")),
        "forecast_status": fstat, "forecast_threshold": _num(fc.get("threshold")), "forecast_unit": fc.get("unit"),
        "forecast_metric_label": _METRIC_LABEL.get(fc.get("metric"), "the tracked metric"),
        "expected_date": fc.get("expected_date"), "earliest_date": fc.get("earliest_date"),
        "latest_date": fc.get("latest_date") or "not bounded within the forecast horizon",
    }
    return feats


# ----------------------------------------------------------------------------- matching
_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": lambda v, r: v == r, "ne": lambda v, r: v != r,
    "lt": lambda v, r: v is not None and v < r, "lte": lambda v, r: v is not None and v <= r,
    "gt": lambda v, r: v is not None and v > r, "gte": lambda v, r: v is not None and v >= r,
    "in": lambda v, r: v in r, "exists": lambda v, r: (v is not None) == bool(r),
}


def _cond_ok(feat: Mapping[str, Any], cond: Mapping[str, Any]) -> bool:
    for name, spec in cond.items():
        v = feat.get(name)
        spec = spec if isinstance(spec, Mapping) else {"eq": spec}
        for op, ref in spec.items():
            try:
                if not _OPS[op](v, ref):
                    return False
            except TypeError:
                return False
    return True


def _matches(rule: Mapping[str, Any], feat: Mapping[str, Any]) -> bool:
    if "when" in rule and not _cond_ok(feat, rule["when"]):
        return False
    if "any_of" in rule and not any(_cond_ok(feat, c) for c in rule["any_of"]):
        return False
    return True


def _numbers_in(obj: Any, out: set) -> None:
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        out.add(float(obj))
    elif isinstance(obj, Mapping):
        for v in obj.values():
            _numbers_in(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _numbers_in(v, out)


class _Safe(dict):
    def __missing__(self, key):
        return "not available"


def _render(template: str, feat: Mapping[str, Any]) -> str:
    return template.format_map(_Safe({k: _fmt(v) if not isinstance(v, str) else v for k, v in feat.items()}))


# ----------------------------------------------------------------------------- verifier
_CITE_RE = re.compile(r"\b(?:ACI|IRC|ASTM|AASHTO|ISO|INFRASCAN)[-: ]\s?[A-Za-z0-9][A-Za-z0-9.\-]*|\bIS[ :]\s?\d[\w.\-]*")
_CLASS_RE = re.compile(r"\bD(?:00|10|20|40)\b")
_NUM_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
_CAUSAL = [re.compile(p, re.I) for p in (
    r"\b(?:caused|causing) by\b",
    r"\bdue to (?:\w+ ){0,2}(?:settlement|corrosion|overload\w*|fatigue|shrinkage|alkali\w*|freeze|subsidence|foundation)",
    r"\bstructural(?:ly)? (?:failure|collapse)\b.{0,20}\b(?:confirmed|imminent|certain|has occurred)",
    r"\b(?:confirm\w*|prov\w+|diagnos\w+|indicates?|demonstrates?)\b.{0,50}\b(?:settlement|corrosion|overload\w*|shrinkage|alkali\w*|rebar|structural (?:failure|damage))",
    r"\b(?:will|is going to) (?:fail|collapse)\b",
    r"\b(?:is|are) (?:structurally )?(?:safe|unsafe)\b",
    r"\bunsafe for (?:use|traffic|occupancy)\b",
    r"\bstructural(?:ly)? (?:unsound|deficien\w+)\b",
)]
_DISCLAIMER = "Visual screening only; cannot determine structural cause."


def _add_variants(v: float, allowed: set) -> None:
    for k in range(5):
        allowed.add(round(v, k))
        allowed.add(round(abs(v), k))


def _collect_allowed(obj: Any, allowed: set) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        if math.isfinite(obj):
            _add_variants(float(obj), allowed)
    elif isinstance(obj, str):
        for tok in _NUM_RE.findall(_CLASS_RE.sub(" ", obj)):
            _add_variants(float(tok), allowed)
    elif isinstance(obj, Mapping):
        for v in obj.values():
            _collect_allowed(v, allowed)
    elif isinstance(obj, (list, tuple, set)):
        for v in obj:
            _collect_allowed(v, allowed)


def verify_report(report_text: str, input_json: Mapping[str, Any], allowed_citations: Iterable[str], *,
                  allowed_numbers: Iterable[float] = (), fallback_text: Optional[str] = None,
                  require_disclaimer: bool = False) -> dict:
    """(a) every number is in input_json / allowed_numbers, (b) every citation is allowed,
    (c) no forbidden causal claim. On any violation the text becomes fallback_text."""
    text = report_text or ""
    allowed_c = set(allowed_citations)
    violations: list[dict] = []

    cited = [c.rstrip(".,;:)]") for c in _CITE_RE.findall(text)]
    bad_c = [c for c in cited if c not in allowed_c]
    for c in sorted(set(bad_c)):
        violations.append({"type": "citation", "detail": c})

    allowed_n: set = set()
    _collect_allowed(input_json, allowed_n)
    for v in allowed_numbers:
        _add_variants(float(v), allowed_n)
    stripped = _CLASS_RE.sub(" ", _CITE_RE.sub(" ", text))
    toks = _NUM_RE.findall(stripped)
    bad_n = [t for t in toks if round(float(t), 6) not in {round(a, 6) for a in allowed_n}]
    for t in sorted(set(bad_n)):
        violations.append({"type": "numeric", "detail": t})

    for rx in _CAUSAL:
        m = rx.search(text)
        if m:
            violations.append({"type": "causal_claim", "detail": m.group(0)[:80]})
    if require_disclaimer and _DISCLAIMER not in text:
        violations.append({"type": "missing_disclaimer", "detail": _DISCLAIMER})

    ok = not violations
    return {
        "ok": ok, "violations": violations, "used_fallback": (not ok and fallback_text is not None),
        "text": text if ok else fallback_text,
        "checks": {"numeric_ok": not bad_n, "citation_ok": not bad_c,
                   "causal_ok": not any(v["type"] == "causal_claim" for v in violations)},
        "n_numbers_checked": len(toks), "n_numbers_unsupported": len(bad_n),
        "n_citations_checked": len(cited), "n_citations_invalid": len(bad_c),
    }


def _threshold_numbers(rules, feat) -> set:
    """Numbers a report may legitimately print besides the raw input: the matched rules' own thresholds and
    values derived deterministically from the input (e.g. width_mm = max_width_px * mm_per_px)."""
    thr: set = set()
    for r in rules:
        _numbers_in(r.get("when"), thr)
        _numbers_in(r.get("any_of"), thr)
        _numbers_in(r.get("thresholds"), thr)
    _numbers_in({k: v for k, v in feat.items() if not isinstance(v, str)}, thr)
    return thr


def allowed_numbers_for(details: Mapping[str, Any], report: Mapping[str, Any]) -> set:
    """Recompute the extra allowed numbers for an existing report (used by external verifiers / the eval)."""
    ids = {m["rule_id"] for m in report.get("matched_rules", [])}
    return _threshold_numbers([r for r in load_rules()["rules"] if r["id"] in ids], extract_features(details))


# ----------------------------------------------------------------------------- engine
def evaluate_inspection(details: Mapping[str, Any],
                        narrative_fn: Optional[Callable[[dict], str]] = None) -> dict:
    """Match rules deterministically and render a verified engineering_report. Never raises."""
    t0 = time.perf_counter()
    try:
        return _evaluate(details, narrative_fn, t0)
    except Exception as exc:                     # last-resort safe report
        rules = {}
        try:
            rules = load_rules()
        except Exception:
            pass
        return {"version": 1, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:120]}",
                "action_code": "FIELD_VERIFICATION_REQUIRED", "priority": "ROUTINE_MONITORING", "priority_rank": 1,
                "recommended_action": "Rule engine unavailable; field verification by a qualified engineer is required. "
                                      + (rules.get("disclaimer") or _DISCLAIMER),
                "matched_rules": [], "engineer_review_required": True, "disclaimer": rules.get("disclaimer") or _DISCLAIMER,
                "latency_ms": round((time.perf_counter() - t0) * 1e3, 3)}


def _evaluate(details, narrative_fn, t0):
    R = load_rules()
    feat = extract_features(details)
    ranks = R["ranks"]

    base, mods, seen_groups = [], [], set()
    for rule in R["rules"]:
        if not _matches(rule, feat):
            continue
        if rule["kind"] == "base":
            if rule.get("group") in seen_groups:
                continue
            seen_groups.add(rule.get("group"))
            base.append(rule)
        else:
            mods.append(rule)

    base_rank = max([r["rank"] for r in base], default=0)
    top = next((r for r in sorted(base, key=lambda r: -r["rank"])), None)
    esc_groups: dict[str, int] = {}
    min_rank, flags, review = 0, [], any(r.get("engineer_review") for r in base)
    for m in mods:
        if m.get("escalate"):
            g = m.get("escalation_group", m["id"])
            esc_groups[g] = max(esc_groups.get(g, 0), int(m["escalate"]))
        min_rank = max(min_rank, int(m.get("min_rank", 0)))
        flags += [f for f in m.get("flags", []) if f not in flags]
        review = review or bool(m.get("engineer_review"))
    esc = sum(esc_groups.values())
    final_rank = max(min(base_rank + esc, 4), min_rank)
    escalated = final_rank > base_rank
    action = ranks[final_rank]["action_code"] if escalated else (top["action_code"] if top else ranks[0]["action_code"])
    label = ranks[final_rank]["label"]

    ordered = sorted(base, key=lambda r: -r["rank"])
    summaries = [f"{_render(r['summary'], feat)} [{r['citation_id']}]" for r in ordered]
    mod_texts = [f"{_render(m['text'], feat)} [{m['citation_id']}]" for m in mods if m.get("text")]
    meas = []
    if feat["profile"] == "close_up" and feat["has_crack"]:
        m_ = details.get("measurements") or {}
        for lab, key, unit in (("maximum width", "max_width_mm", "mm"), ("mean width", "mean_width_mm", "mm"),
                               ("crack density", "crack_density_percent", "%"), ("skeleton length", "length_px", "px"),
                               ("branch points", "n_branch_points", "")):
            v = _num(m_.get(key))
            if v is not None and (unit != "mm" or feat["scale_status"] == "calibrated"):
                meas.append(f"{lab} {_fmt(v)}{(' ' + unit) if unit else ''}")
    evidence = ("Measured: " + "; ".join(meas) + ".") if meas else ""
    notice = R.get("standards_notice", "")
    disclaimer = R.get("disclaimer", _DISCLAIMER)
    head = f"Visual screening result: {label.replace('_', ' ').lower()} ({action})."
    template = " ".join(p for p in [head, *summaries, evidence, *mod_texts, disclaimer, notice] if p)

    short = _render(top["short"], feat) if top else ranks[0]["label"]
    extras = []
    if escalated and base:
        extras.append("Priority raised by " + ", ".join(f.replace("_", " ") for f in flags if f in
                      {"active_growth", "widening", "threshold_exceeded", "combined_distress", "multiple_potholes",
                       "model_severity_high"}) + ".")
    if "field_verification_required" in flags:
        extras.append("Field verification by a qualified engineer is required.")
    rec = f"{label.replace('_', ' ').title()}: {short} " + " ".join(e for e in extras if not e.endswith("by .")) + " " + disclaimer
    rec = re.sub(r"\s+", " ", rec).strip()
    if len(rec) > 480:
        rec = rec[:477].rsplit(" ", 1)[0] + "..."

    matched = [{"rule_id": r["id"], "kind": r["kind"], "group": r.get("group"), "citation_id": r["citation_id"],
                "clause_status": r.get("clause_status"), "action_code": r.get("action_code"), "rank": r.get("rank")}
               for r in ordered] + \
              [{"rule_id": m["id"], "kind": "modifier", "group": m.get("escalation_group"), "citation_id": m["citation_id"],
                "clause_status": m.get("clause_status"), "action_code": None, "rank": m.get("min_rank") or None}
               for m in mods]
    allowed_c = {m["citation_id"] for m in matched}
    thr = _threshold_numbers([*base, *mods], feat)

    narrative, source = template, "deterministic_template"
    if narrative_fn is not None:
        draft = narrative_fn({"action_code": action, "priority": label, "matched_rules": matched, "features": feat})
        chk = verify_report(draft, details, allowed_c, allowed_numbers=thr, fallback_text=template, require_disclaimer=True)
        narrative, source = chk["text"], ("external_verified" if chk["ok"] else "deterministic_template_fallback")
    verification = verify_report(narrative + " " + rec, details, allowed_c, allowed_numbers=thr, require_disclaimer=True)
    if not verification["ok"]:                   # a rule-file edit broke the template: fail safe, never emit
        narrative = f"{head} {disclaimer}"
        rec = f"{label.replace('_', ' ').title()}. Field verification by a qualified engineer is required. {disclaimer}"
        verification["used_fallback"], source = True, "safe_minimal_text"
        review = True
    verification.pop("text", None)

    prog_flag = None
    if feat["profile"] == "close_up" and (details.get("progression") or {}):
        prog_flag = {"change_status": feat["change_status"], "active_growth": "active_growth" in flags,
                     "widening": "widening" in flags, "threshold_exceeded": "threshold_exceeded" in flags,
                     "forecast_status": feat["forecast_status"], "forecast_available": "forecast_available" in flags}
    unc = details.get("uncertainty") or {}
    unc_flag = {"field_verification_required": "field_verification_required" in flags,
                "high_model_uncertainty": feat["high_uncertainty"], "hairline_fallback": feat["fallback_flag"],
                "image_uncertainty": feat["image_uncertainty"], "tau": feat["tau"],
                "calibrated": feat["uncertainty_calibrated"] if unc else None,
                "severity_band": unc.get("severity_band") if isinstance(unc.get("severity_band"), Mapping) else None}
    return {
        "version": 1, "status": "ok", "rules_version": R.get("rules_version"), "profile": feat["profile"],
        "scale_status": feat["scale_status"], "action_code": action,
        "base_action_code": top["action_code"] if top else None, "priority": label, "priority_rank": final_rank,
        "priority_escalated": escalated, "recommended_action": rec, "narrative": narrative, "narrative_source": source,
        "matched_rules": matched, "progression_flag": prog_flag, "uncertainty_flag": unc_flag,
        "engineer_review_required": bool(review), "verification": verification,
        "standards_notice": notice, "disclaimer": disclaimer,
        "latency_ms": round((time.perf_counter() - t0) * 1e3, 3),
    }


# ----------------------------------------------------------------------------- CLI
_DEMO = {"profile": "close_up", "severity_level": "medium", "warnings": ["HIGH_MODEL_UNCERTAINTY"],
         "measurements": {"max_width_mm": 0.35, "mean_width_mm": 0.21, "crack_density_percent": 1.2, "length_px": 912,
                          "n_branch_points": 4},
         "uncertainty": {"image_uncertainty": 0.62, "tau": 0.4, "calibrated": True,
                         "severity_band": {"score": 42.0, "lower": 35.4, "upper": 48.6}},
         "progression": {"change": {"status": "ok", "change_metrics": {"growth_detected": True, "new_crack_length_px": 88.5,
                                                                      "widening_detected": False}},
                         "forecast": {"status": "ok", "metric": "max_width_mm", "unit": "mm", "threshold": 0.4,
                                      "expected_date": "2027-06-02", "earliest_date": "2027-04-06", "latest_date": None}}}

if __name__ == "__main__":
    if "--export-json" in sys.argv:
        import yaml
        d = yaml.safe_load(RULES_YAML.read_text(encoding="utf-8"))
        RULES_JSON.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
        print("wrote", RULES_JSON)
    else:
        print(json.dumps(evaluate_inspection(_DEMO), indent=2, default=str))
