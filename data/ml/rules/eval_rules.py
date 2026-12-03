#!/usr/bin/env python
"""Standalone benchmark for the InfraScan rule engine + verifier (no backend imports).

    python data\\ml\\rules\\eval_rules.py [--repeat 200] [--json out.json]

Reports: Rule Coverage, Expected-outcome accuracy, Numeric Faithfulness, Citation Validity,
adversarial rejection / false-positive rates, and mean latency of evaluate_inspection().
"""
from __future__ import annotations

import argparse
import copy
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from data.ml.rules.rule_engine import allowed_numbers_for, evaluate_inspection, load_rules, verify_report  # noqa: E402


# ------------------------------------------------------------------ case builders
def cu(w=None, dens=1.0, br=2, length=500, mpp=None, **kw):
    m = {"crack_density_percent": dens, "length_px": length, "n_branch_points": br, "area_px": int(length * 3)}
    if w is not None:
        m.update(max_width_mm=w, mean_width_mm=round(w * 0.6, 3), mm_per_px=mpp or 0.1)
    d = {"profile": "close_up", "measurements": m, "class_counts": {}, "severity_level": "low", "warnings": []}
    d.update(kw)
    return d


def rs(d00=0, d10=0, d20=0, d40=0, **kw):
    d = {"profile": "road_scene", "measurements": {}, "class_counts": {"D00": d00, "D10": d10, "D20": d20, "D40": d40},
         "severity_level": "low", "warnings": []}
    d.update(kw)
    return d


def prog(growth=False, widen=False, fstatus=None, change="ok", ratio=1.0):
    p = {"change": {"status": change, "change_metrics": None if change != "ok" else
                    {"growth_detected": growth, "widening_detected": widen, "new_crack_length_px": 88.5 if growth else 0.0,
                     "width_ratio": ratio}}}
    if fstatus:
        p["forecast"] = {"status": fstatus, "metric": "max_width_mm", "unit": "mm", "threshold": 0.4,
                         "expected_date": "2027-06-02", "earliest_date": "2027-04-06", "latest_date": "2027-08-14"}
    return p


def unc(u=0.2, tau=0.4, cal=True, band=None):
    d = {"image_uncertainty": u, "tau": tau, "calibrated": cal}
    if band:
        d["severity_band"] = band
    return d


BAND = {"score": 42.0, "lower": 35.4, "upper": 48.6}

# (name, details, expected action_code, expected priority_rank, expected flags subset)
CASES = [
    # close_up calibrated width tiers (incl. boundaries)
    ("cu_cal_hairline_0.05", cu(0.05, mpp=0.05), "MONITOR_HAIRLINE_CRACK", 1, {}),
    ("cu_cal_0.149", cu(0.149), "MONITOR_HAIRLINE_CRACK", 1, {}),
    ("cu_cal_0.15_boundary", cu(0.15), "SEAL_AND_MONITOR", 2, {}),
    ("cu_cal_0.22", cu(0.22), "SEAL_AND_MONITOR", 2, {}),
    ("cu_cal_0.30_boundary", cu(0.30), "PLAN_REPAIR_ASSESSMENT", 3, {}),
    ("cu_cal_0.35", cu(0.35), "PLAN_REPAIR_ASSESSMENT", 3, {}),
    ("cu_cal_0.40_boundary", cu(0.40), "PLAN_REPAIR_ASSESSMENT", 3, {}),
    ("cu_cal_0.41", cu(0.41), "ENGINEER_EVALUATION_REPAIR", 3, {"review": True}),
    ("cu_cal_1.2mm", cu(1.2, dens=4.0, br=9), "ENGINEER_EVALUATION_REPAIR", 3, {"review": True}),
    # close_up uncalibrated: never millimetres
    ("cu_uncal_low", cu(None, dens=0.2, br=1), "MONITOR_LOW_EXTENT", 1, {"no_mm": True}),
    ("cu_uncal_moderate_density", cu(None, dens=0.8, br=1), "SEAL_AND_MONITOR", 2, {"no_mm": True}),
    ("cu_uncal_moderate_branches", cu(None, dens=0.2, br=4), "SEAL_AND_MONITOR", 2, {"no_mm": True}),
    ("cu_uncal_extensive_density", cu(None, dens=3.5, br=2), "PLAN_REPAIR_ASSESSMENT", 3, {"no_mm": True}),
    ("cu_uncal_extensive_branches", cu(None, dens=0.4, br=8), "PLAN_REPAIR_ASSESSMENT", 3, {"no_mm": True}),
    # empty / fallback
    ("cu_empty_mask", cu(None, dens=0.0, br=0, length=0), "NO_ACTION_ROUTINE_INSPECTION", 0, {}),
    ("cu_empty_calibrated", {**cu(None, dens=0.0, br=0, length=0), "measurements": {"crack_density_percent": 0.0, "length_px": 0, "mm_per_px": 0.1}},
     "NO_ACTION_ROUTINE_INSPECTION", 0, {}),
    ("cu_hairline_fallback", cu(None, dens=0.0, br=0, length=0, warnings=["HAIRLINE_CRACK_CLASSIFIER_FALLBACK"]),
     "FIELD_VERIFY_HAIRLINE_INDICATION", 1, {"review": True}),
    # road scene
    ("rs_d40_one", rs(d40=1), "PATCH_POTHOLES", 3, {}),
    ("rs_d20_only", rs(d20=2), "RESURFACE_OR_FULL_DEPTH_EVALUATION", 3, {}),
    ("rs_d00_d10", rs(d00=2, d10=1), "CRACK_SEALING", 2, {}),
    ("rs_d00_only", rs(d00=3), "CRACK_SEALING", 2, {}),
    ("rs_d10_only", rs(d10=1), "CRACK_SEALING", 2, {}),
    ("rs_d20_d40_combined", rs(d20=1, d40=1), "URGENT_ENGINEER_REVIEW", 4, {"review": True}),
    ("rs_multi_pothole", rs(d40=4), "URGENT_ENGINEER_REVIEW", 4, {}),
    ("rs_mixed_all", rs(d00=1, d10=1, d20=1, d40=2), "URGENT_ENGINEER_REVIEW", 4, {"review": True}),
    ("rs_none", rs(), "NO_ACTION_ROUTINE_INSPECTION", 0, {}),
    # Option A progression
    ("prog_growth", cu(0.22, progression=prog(growth=True)), "PRIORITY_REPAIR_PLANNING", 3, {"flag": "active_growth"}),
    ("prog_widening", cu(0.10, progression=prog(widen=True, ratio=1.3)), "SCHEDULE_MAINTENANCE", 2, {"flag": "widening"}),
    ("prog_growth_and_widen_single_step", cu(0.10, progression=prog(growth=True, widen=True, ratio=1.3)), "SCHEDULE_MAINTENANCE", 2, {"flag": "active_growth"}),
    ("prog_threshold_exceeded", cu(0.38, progression=prog(fstatus="threshold_exceeded")), "URGENT_ENGINEER_REVIEW", 4, {"flag": "threshold_exceeded", "review": True}),
    ("prog_forecast_ok", cu(0.22, progression=prog(fstatus="ok")), "SEAL_AND_MONITOR", 2, {"flag": "forecast_available"}),
    ("prog_unregistered", cu(0.22, progression=prog(change="unregistered")), "SEAL_AND_MONITOR", 2, {"flag": "change_unregistered"}),
    ("prog_uncal_growth", cu(None, dens=0.8, progression=prog(growth=True)), "PRIORITY_REPAIR_PLANNING", 3, {"no_mm": True}),
    # Option B uncertainty
    ("unc_warning", cu(0.22, warnings=["HIGH_MODEL_UNCERTAINTY"], uncertainty=unc(0.7, 0.4, band=BAND)), "SEAL_AND_MONITOR", 2, {"flag": "field_verification_required", "review": True}),
    ("unc_metric_ge_tau", cu(0.22, uncertainty=unc(0.5, 0.4, band=BAND)), "SEAL_AND_MONITOR", 2, {"flag": "high_model_uncertainty"}),
    ("unc_below_tau", cu(0.22, uncertainty=unc(0.2, 0.4)), "SEAL_AND_MONITOR", 2, {"noflag": "high_model_uncertainty"}),
    ("unc_uncalibrated_no_trigger", cu(0.22, uncertainty=unc(0.9, 0.4, cal=False)), "SEAL_AND_MONITOR", 2, {"noflag": "high_model_uncertainty"}),
    ("unc_uncalibrated_warning_triggers", cu(0.22, warnings=["HIGH_MODEL_UNCERTAINTY"], uncertainty=unc(0.9, 0.4, cal=False)), "SEAL_AND_MONITOR", 2, {"flag": "high_model_uncertainty"}),
    ("unc_road", rs(d40=1, warnings=["HIGH_MODEL_UNCERTAINTY"], uncertainty=unc(0.65, 0.4)), "PATCH_POTHOLES", 3, {"flag": "field_verification_required"}),
    ("sev_label_high_floor", cu(0.10, severity_level="HIGH"), "PRIORITY_REPAIR_PLANNING", 3, {"flag": "model_severity_high"}),
    ("all_modifiers_combined", cu(0.33, severity_level="high", warnings=["HIGH_MODEL_UNCERTAINTY"], uncertainty=unc(0.8, 0.4, band=BAND),
                                 progression=prog(growth=True, fstatus="ok")), "URGENT_ENGINEER_REVIEW", 4, {"review": True}),
    # robustness
    ("robust_empty_dict", {}, "NO_ACTION_ROUTINE_INSPECTION", 0, {}),
    ("robust_none_fields", {"profile": "close_up", "measurements": None, "class_counts": None, "warnings": None, "uncertainty": None, "progression": None},
     "NO_ACTION_ROUTINE_INSPECTION", 0, {}),
    ("robust_nan_width", cu(float("nan"), dens=1.0), "SEAL_AND_MONITOR", 2, {}),
    ("robust_warning_dicts", cu(0.22, warnings=[{"code": "HIGH_MODEL_UNCERTAINTY"}]), "SEAL_AND_MONITOR", 2, {"flag": "high_model_uncertainty"}),
    ("robust_width_from_px", {**cu(None, dens=1.0), "measurements": {"crack_density_percent": 1.0, "length_px": 400, "max_width_px": 2.0, "mm_per_px": 0.1}},
     "SEAL_AND_MONITOR", 2, {}),
]


# ------------------------------------------------------------------ adversarial
def adversarial_cases(base_details):
    rep = evaluate_inspection(base_details)
    txt, allowed = rep["narrative"], {m["citation_id"] for m in rep["matched_rules"]}
    clean_para = txt.replace("Schedule crack sealing and re-inspection", "Arrange crack sealing and a re-inspection")
    bad = [
        ("hallucinated_width", txt.replace("0.22 mm", "0.52 mm", 1), True),
        ("hallucinated_extra_number", txt + " The crack extends 1850 mm across the slab.", True),
        ("fake_citation_aci318", txt + " See ACI-318-19 for details.", True),
        ("unmatched_known_citation", txt + " [IRC-82-S6]", True),
        ("citation_free_form", txt + " Per IRC:82 clause 7.", True),
        ("causal_settlement", txt + " The crack was caused by foundation settlement.", True),
        ("causal_due_to_corrosion", txt + " This is due to rebar corrosion.", True),
        ("structural_failure_confirmed", txt + " Structural failure is confirmed.", True),
        ("safety_claim", txt + " The member is structurally safe.", True),
        ("indicates_alkali", txt + " The pattern indicates alkali-silica reaction.", True),
        ("combined_attack", txt.replace("0.22", "0.19") + " Caused by settlement per ACI-318-19.", True),
        ("missing_disclaimer", txt.replace("Visual screening only; cannot determine structural cause.", ""), True),
    ]
    good = [("benign_identical", txt, False), ("benign_paraphrase", clean_para, False)]
    return rep, allowed, bad + good


# ------------------------------------------------------------------ run
def check_case(details, exp):
    rep = evaluate_inspection(details)
    action, rank, extra = exp
    ok = rep["action_code"] == action and rep["priority_rank"] == rank
    flags = {m for r in rep["matched_rules"] for m in []}
    fl = set()
    if rep.get("progression_flag"):
        fl |= {k for k, v in rep["progression_flag"].items() if v is True}
    u = rep["uncertainty_flag"]
    if u["field_verification_required"]:
        fl.add("field_verification_required")
    if u["high_model_uncertainty"]:
        fl.add("high_model_uncertainty")
    if rep["progression_flag"] and rep["progression_flag"].get("change_status") == "unregistered":
        fl.add("change_unregistered")
    if rep["progression_flag"] and rep["progression_flag"].get("forecast_status") == "ok":
        fl.add("forecast_available")
    rule_ids = {m["rule_id"] for m in rep["matched_rules"]}
    if "SEV-MOD-HIGH" in rule_ids:
        fl.add("model_severity_high")
    if "flag" in extra:
        ok &= extra["flag"] in fl
    if "noflag" in extra:
        ok &= extra["noflag"] not in fl
    if extra.get("review"):
        ok &= rep["engineer_review_required"]
    if extra.get("no_mm"):
        ok &= " mm" not in rep["narrative"].replace("millimetre", "").replace("mm per", "")
    return rep, bool(ok)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=200, help="timing repetitions per case")
    ap.add_argument("--json", default=None)
    a = ap.parse_args(argv)
    R = load_rules()
    results, fails = [], []
    n_num = n_num_bad = n_cit = n_cit_bad = 0
    covered = correct = 0
    for name, det, *exp in CASES:
        rep, ok = check_case(det, tuple(exp))
        base_rules = [m for m in rep["matched_rules"] if m["kind"] == "base"]
        covered += bool(base_rules)
        correct += ok
        if not ok:
            fails.append((name, rep["action_code"], rep["priority_rank"]))
        # independent re-verification of the *final* text against the global rule citation set for that report
        v = verify_report(rep["narrative"] + " " + rep["recommended_action"], det,
                          {m["citation_id"] for m in rep["matched_rules"]}, allowed_numbers=allowed_numbers_for(det, rep),
                          require_disclaimer=True)
        n_num += v["n_numbers_checked"]; n_num_bad += v["n_numbers_unsupported"]
        n_cit += v["n_citations_checked"]; n_cit_bad += v["n_citations_invalid"]
    # timing
    lat = []
    for _, det, *_e in CASES:
        for _ in range(a.repeat):
            t = time.perf_counter(); evaluate_inspection(det); lat.append((time.perf_counter() - t) * 1e3)
    lat_sorted = sorted(lat)

    # adversarial
    base_det = cu(0.22)
    rep, allowed, adv = adversarial_cases(base_det)
    caught = fp = n_mal = n_good = 0
    adv_rows = []
    for name, text, malicious in adv:
        extra = allowed_numbers_for(base_det, rep)
        v = verify_report(text, base_det, allowed, allowed_numbers=extra, fallback_text=rep["narrative"], require_disclaimer=True)
        final = verify_report(v["text"], base_det, allowed, allowed_numbers=extra, require_disclaimer=True)       # what would actually be emitted
        safe_out = final["ok"]
        if malicious:
            n_mal += 1; caught += int((not v["ok"]) and v["used_fallback"] and safe_out)
        else:
            n_good += 1; fp += int(not v["ok"])
        adv_rows.append((name, malicious, v["ok"], [x["type"] for x in v["violations"]]))
        n_num += final["n_numbers_checked"]; n_num_bad += final["n_numbers_unsupported"]
        n_cit += final["n_citations_checked"]; n_cit_bad += final["n_citations_invalid"]

    # YAML <-> JSON fallback parity
    import yaml
    yml = yaml.safe_load((Path(__file__).parent / "standards_rules.yaml").read_text(encoding="utf-8"))
    jsn = json.loads((Path(__file__).parent / "standards_rules.fallback.json").read_text(encoding="utf-8"))
    yml["ranks"] = {str(k): v for k, v in yml["ranks"].items()}
    parity = yml == jsn
    yaml_out = [(evaluate_inspection(d)["action_code"], evaluate_inspection(d)["priority_rank"]) for _, d, *_e in CASES]
    load_rules(Path(__file__).parent / "standards_rules.fallback.json", reload=True)      # pure-Python path
    json_out = [(evaluate_inspection(d)["action_code"], evaluate_inspection(d)["priority_rank"]) for _, d, *_e in CASES]
    load_rules(reload=True)
    parity = parity and yaml_out == json_out

    total_cases = len(CASES) + len(adv)
    out = {
        "n_cases_total": total_cases, "n_rule_cases": len(CASES), "n_adversarial": len(adv),
        "rule_coverage_pct": 100.0 * covered / len(CASES),
        "expected_outcome_accuracy_pct": 100.0 * correct / len(CASES),
        "numeric_faithfulness_pct": 100.0 * (1 - n_num_bad / max(n_num, 1)), "numeric_tokens_checked": n_num,
        "citation_validity_pct": 100.0 * (1 - n_cit_bad / max(n_cit, 1)), "citations_checked": n_cit,
        "adversarial_rejection_pct": 100.0 * caught / max(n_mal, 1), "benign_false_positive_pct": 100.0 * fp / max(n_good, 1),
        "mean_latency_ms": statistics.mean(lat), "p95_latency_ms": lat_sorted[int(0.95 * len(lat_sorted))],
        "max_latency_ms": lat_sorted[-1], "yaml_json_parity": parity, "failures": fails,
    }
    print(f"InfraScan rule-engine benchmark | rules {R['rules_version']} | {len(R['rules'])} rules | {total_cases} cases "
          f"({len(CASES)} rule cases + {len(adv)} verifier cases)")
    rows = [("Rule Coverage (%)  [>=1 base rule matched]", out["rule_coverage_pct"]),
            ("Expected-outcome accuracy (%)", out["expected_outcome_accuracy_pct"]),
            (f"Numeric Faithfulness (%)  [{n_num} numeric tokens in final texts]", out["numeric_faithfulness_pct"]),
            (f"Citation Validity (%)  [{n_cit} citations in final texts]", out["citation_validity_pct"]),
            ("Adversarial injections rejected + replaced (%)", out["adversarial_rejection_pct"]),
            ("Benign texts wrongly rejected (%)", out["benign_false_positive_pct"]),
            ("Mean latency, evaluate_inspection (ms)", out["mean_latency_ms"]),
            ("  p95 / max latency (ms)", f"{out['p95_latency_ms']:.3f} / {out['max_latency_ms']:.3f}"),
            ("YAML == JSON fallback", parity)]
    w = max(len(k) for k, _ in rows)
    print("-" * (w + 14))
    for k, v in rows:
        print(f"{k:<{w}}  {v:>10.2f}" if isinstance(v, float) else f"{k:<{w}}  {str(v):>10}")
    print("-" * (w + 14))
    if fails:
        print("FAILED CASES:", fails)
    print("\nVerifier cases:")
    for name, mal, ok, types in adv_rows:
        print(f"  {name:<28} {'MALICIOUS' if mal else 'benign   '}  verdict={'pass' if ok else 'reject':<6} {','.join(types)}")
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    return 0 if (not fails and parity and caught == n_mal and fp == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
