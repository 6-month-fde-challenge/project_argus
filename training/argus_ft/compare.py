"""Readable reports: outputs/<run>/report.md for each run, and outputs/comparison.md side by side.

  python -m argus_ft.compare argus_prod_a100 smoke
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .run_status import status as run_status

SCORER_NAMES = {"xgboost": "XGBoost", "teacher": "LLM teacher (bf16)", "scorer_student": "LLM student (bf16)",
                "scorer_student_fp8": "LLM student (FP8)"}
EXPLAINERS = [("sft_explainer", "Teacher after SFT"), ("dpo", "Teacher after DPO"),
              ("distill_explainer", "Student (bf16)"), ("quantize", "Student (AWQ 4-bit)")]


def _pct(x) -> str:
    return "–" if x is None else f"{100 * x:.1f}%"


def _num(x, digits=3) -> str:
    return "–" if x is None else f"{x:.{digits}f}"


def scorer_rows(stages: dict) -> list[str]:
    rows = []
    for key, label in SCORER_NAMES.items():
        r = stages.get("calibrate", {}).get(key)
        if not r or "test_half" not in r:
            continue
        cap = r.get("at_review_capacity")
        rows.append(
            f"| {label} | {_num(r['test_half']['pr_auc'])} | {_num(r['test_half']['roc_auc'])} | "
            f"{r['chosen_calibrator']} ({_num(r['ece'][r['chosen_calibrator']], 4)}) | "
            + (f"{_pct(cap['recall'])} / {_pct(cap['precision'])} / {_pct(cap['rupee_recall'])} | " if cap else "– | ")
            + f"{_pct(r['at_review']['recall'])} / {_pct(r['at_review']['precision'])} | "
            f"{_pct(r['at_block']['recall'])} / {_pct(r['at_block']['precision'])} |")
    return rows


def explainer_rows(stages: dict) -> list[str]:
    rows = []
    for key, label in EXPLAINERS:
        stage = stages.get(key, {})
        v = stage.get("explainer_awq", {}).get("validation") if key == "quantize" else stage.get("validation")
        if v:
            distinct = f"{v['distinct_code_sets']} of {v['gold_distinct_code_sets']}" if "distinct_code_sets" in v else "–"
            rows.append(f"| {label} | {_pct(v['json_valid_rate'])} | {_pct(v['schema_valid_rate'])} | "
                        f"{_num(v['reason_f1'])} | {_pct(v['guard_accepted_rate'])} | {distinct} |")
    return rows


def acceptance_rows(stages: dict) -> list[str]:
    """Stage 9: the holdout checklist for the served scorer."""
    acc = stages.get("acceptance")
    if not acc:
        return []
    ok = {True: "pass", False: "**FAIL**", None: "n/a"}
    if acc.get("test_run"):
        note = " (test-profile run: never promotable)"
    elif acc.get("measured") is False:
        note = f" (not a measured run - {acc.get('not_measured_reason')}: never promotable)"
    else:
        note = ""
    judging = acc.get("judging") or {"thresholds": "policy", "review_threshold": 0.6, "block_threshold": 0.85}
    if judging["thresholds"] == "policy":
        at = "policy thresholds REVIEW 0.60 / BLOCK 0.85"
    else:
        cut = lambda v: "none" if v is None else f"{v:.4f}"  # noqa: E731
        at = (f"**recommended** thresholds REVIEW {cut(judging['review_threshold'])} / BLOCK "
              f"{cut(judging['block_threshold'])} (POC targets, looser than CRD 4: README section 23)")
    out = [f"## Acceptance on the holdout: **{acc['verdict']}**{note}", "",
           f"Served scorer `{acc['served']}` on {acc['rows']:,} holdout rows ({acc['fraud']} fraud), frozen stage-8 "
           f"calibrator, {at}.", "",
           "| Objective | Measure | Value | Target | Result |", "|---|---|---|---|---|"]
    for c in acc["objectives"]:
        value = c["value"] if c["value"] is None or isinstance(c["value"], int) else f"{c['value']:.4g}"
        out.append(f"| {c['id']} | {c['name']} | {'–' if value is None else value} | {c['target']} | {ok[c['pass']]} |")
    rec = acc["scorers"][acc["served"]]["recommended"]
    if rec.get("review_threshold") is not None:
        out += ["", f"Recommended thresholds (chosen on the later half of validation for the recall / precision targets): "
                    f"REVIEW {rec['review_threshold']:.4f}, BLOCK {rec['block_threshold']:.4f}. On the holdout they give "
                    f"recall {_pct(rec['at_review']['recall'])} at REVIEW and precision {_pct(rec['at_block']['precision'])} "
                    "at BLOCK. Apply them only through Rules & policy (two-person approval)."]
    lat = acc["latency"]
    out += ["", f"Latency of `{lat['scorer']}` ({lat['where']}): p50 {lat['p50_ms']} ms, p99 {lat['p99_ms']} ms.", ""]
    return out


CHECKPOINT_STAGES = ("cpt", "sft_scorer", "sft_explainer", "dpo", "distill_scorer", "distill_explainer")


def data_rows(stages: dict) -> list[str]:
    """Feature answer key, redaction / de-duplication / token counts and the PII audit."""
    out = []
    f = stages.get("features", {})
    if f.get("answer_key"):
        ak = f["answer_key"]
        rates = ak.get("mismatch_rate", {})
        out += ["## Features (event replay, argus_features)", "",
                f"- {f.get('transactions')} transactions replayed ({f.get('feature_version')}); FE-08 encoder frozen at "
                f"{f.get('mcc_encoder_frozen_at')}",
                f"- Answer key: **{'passed' if ak.get('passed') else 'FAILED'}** - mismatching rows: features "
                f"{_pct(rates.get('features'))}, prompts {_pct(rates.get('prompts'))} (allowed "
                f"{_pct(ak.get('max_mismatch_rate'))})"]
        if ak.get("features", {}).get("by_column"):
            out.append(f"- Columns that differ: {ak['features']['by_column']}")
        out.append("")
    r = stages.get("redact", {})
    if r.get("audit"):
        d, t, a = r.get("dedup", {}), r.get("tokens", {}), r["audit"]
        out += ["## Data governance (redaction, de-duplication)", "",
                f"- Entities redacted: {r.get('redacted', {}).get('entities') or 'none found'}",
                f"- CPT near-duplicates (Jaccard >= {d.get('threshold')}): {d.get('before')} -> **{d.get('after')}** "
                f"documents ({d.get('removed')} removed)",
                "- Tokens before -> after: " + ", ".join(f"{k} {v.get('before')} -> {v.get('after')}" for k, v in t.items()),
                f"- Leak audit: **{'passed' if a.get('passed') else 'FAILED'}** ({a.get('leaking_docs')} of "
                f"{a.get('docs')} sampled texts leaking)", ""]
    m = stages.get("memorisation", {})
    if "passed" in m:
        out += ["## Memorisation (FR-ML-13)", "",
                f"- **{'passed' if m['passed'] else 'FAILED'}**: longest verbatim run {m.get('longest_verbatim_run')} "
                f"tokens (limit < {m.get('min_run')}); {m.get('leaks')} leaking of {m.get('samples')} probes"]
        out += [f"- {name}: {v.get('leaks')} / {v.get('samples')} leaking, longest {v.get('longest_run')}"
                for name, v in (m.get("models") or {}).items()]
        out.append("")
    return out


def checkpoint_rows(stages: dict) -> list[str]:
    rows = []
    for name in CHECKPOINT_STAGES:
        c = (stages.get(name) or {}).get("checkpoints")
        if c:
            rows.append(f"| {name} | {c.get('best_step')} | {_num(c.get('best_eval_loss'), 4)} | {c.get('final_step')} | "
                        f"{'yes, at ' + str(c.get('stopped_at')) if c.get('stopped_early') else 'no'} | "
                        f"{len(c.get('evaluations') or [])} |")
    if not rows:
        return []
    return ["## Best checkpoints", "", "| Stage | Best step | Best eval loss | Last step | Stopped early | Evaluations |",
            "|---|---|---|---|---|---|", *rows, ""]


def run_report(run_dir: Path) -> str:
    report = json.loads((run_dir / "report.json").read_text())
    st = report["stages"]
    gate, pilot, q = st.get("gate", {}), st.get("pilot", {}), st.get("quantize", {})
    scorer = "LLM (FP8 scorer student)" if "scorer_fp8" in q else "XGBoost (HYBRID path)"
    state, why = run_status(run_dir, report)
    if gate.get("branch") and gate.get("branch") != gate.get("decision"):
        scorer += f" (the gate measured {gate.get('decision')}; the test profile runs every stage)"
    out = [f"# Run `{run_dir.name}`", "",
           f"- Status: **{state}**" + (f" ({why})" if why else " (can be switched on to decide live payments)"),
           f"- Profile: `{report['profile']}`",
           f"- GPU: {report['gpu']}",
           f"- Pilot winner: **{pilot.get('selected', {}).get('teacher', '–')} / {pilot.get('selected', {}).get('format', '–')}**",
           f"- Week-8 gate: **{gate.get('decision', '–')}** (uplift {gate.get('uplift', '–')} vs required "
           f"{gate.get('required_uplift', '–')}); production scorer in this run: **{scorer}**", ""]
    out += data_rows(st)
    if pilot.get("grid"):
        out += ["## Pilot (models x formats)", "", "| Pair | PR-AUC | ROC-AUC |", "|---|---|---|"]
        out += [f"| {k.replace(' | ', ' × ')} | {_num(v['pr_auc'])} | {_num(v['roc_auc'])} |"
                for k, v in sorted(pilot["grid"].items(), key=lambda kv: -(kv[1]["pr_auc"] or 0))]
        out.append("")
    out += ["## Scorers (later half of validation, calibrated)", "",
            "| Scorer | PR-AUC | ROC-AUC | Calibrator (ECE) | Top 12,000/day to REVIEW: recall / precision / rupee recall | "
            "Policy REVIEW >=0.60: recall / precision | Policy BLOCK >=0.85: recall / precision |",
            "|---|---|---|---|---|---|---|", *scorer_rows(st), "",
            "## Explainers (held-out gold cases)", "",
            "| Explainer | Valid JSON | Valid schema | Reason-code F1 | Accepted by guard | Distinct answers (gold) |",
            "|---|---|---|---|---|---|",
            *explainer_rows(st), "", *acceptance_rows(st)]
    if q:
        out += ["## Quantisation", ""]
        if "scorer_fp8" in q:
            s = q["scorer_fp8"]
            out.append(f"- Scorer student: {s['bf16']['size_mb']} MB bf16 -> **{s['fp8']['size_mb']} MB FP8**; "
                       f"PR-AUC {_num(s['bf16']['validation']['pr_auc'])} -> {_num(s['fp8']['validation']['pr_auc'])}")
        e = q.get("explainer_awq", {})
        out += [f"- Explainer student: {e.get('bf16_size_mb')} MB bf16 -> **{e.get('awq_size_mb')} MB AWQ 4-bit** "
                f"(group size {e.get('group_size')})", ""]
    out += checkpoint_rows(st)
    out += ["## Stages", "", "| Stage | Status | Minutes | Peak GPU (GB) |", "|---|---|---|---|"]
    out += [f"| {k} | {v.get('status')} | {v.get('minutes')} | "
            f"{v.get('peak_gpu_gb')} |" for k, v in st.items()]
    return "\n".join(out) + "\n"


def comparison(run_dirs: list[Path]) -> str:
    out = ["# Run comparison", "",
           "Gate (measured) is what the week-8 gate measured; Branch is the one the run took (always the measured one, "
           "except in the test profile, which runs every stage). Status: candidate (can go live), rejected, unverified "
           "or test (argus_ft/run_status.py).",
           "", "| Run | Status | Gate (measured) | Branch | Scorer | Explainer | Pilot winner | Holdout acceptance |",
           "|---|---|---|---|---|---|---|---|"]
    for d in run_dirs:
        st = json.loads((d / "report.json").read_text())["stages"]
        sel = st.get("pilot", {}).get("selected", {})
        acc = st.get("acceptance", {})
        verdict = acc.get("verdict", "–") + (f" ({', '.join(acc['failing'])})" if acc.get("failing") else "")
        gate = st.get("gate", {})
        ran_llm = st.get("sft_scorer", {}).get("status") == "ok"
        gate = {**gate, "branch": "LLM" if ran_llm else gate.get("branch", gate.get("decision", "–"))}
        explainer = "LLM (AWQ student, vLLM)" if "explainer_awq" in st.get("quantize", {}) else "–"
        state, _ = run_status(d)
        out.append(f"| `{d.name}` | {state} | {gate.get('decision', '–')} | {gate.get('branch', gate.get('decision', '–'))} | "
                   f"{'LLM (FP8 student)' if 'scorer_fp8' in st.get('quantize', {}) else 'XGBoost'} | {explainer} | "
                   f"{sel.get('teacher', '–')} / {sel.get('format', '–')} | {verdict} |")
    for d in run_dirs:
        st = json.loads((d / "report.json").read_text())["stages"]
        out += ["", f"## `{d.name}` - scorers", "",
                "| Scorer | PR-AUC | ROC-AUC | Calibrator (ECE) | Top 12,000/day to REVIEW: recall / precision / rupee recall | "
                "Policy REVIEW >=0.60 | Policy BLOCK >=0.85 |", "|---|---|---|---|---|---|---|", *scorer_rows(st),
                "", f"## `{d.name}` - explainers", "",
                "| Explainer | Valid JSON | Valid schema | Reason-code F1 | Accepted by guard | Distinct answers (gold) |",
                "|---|---|---|---|---|---|",
                *explainer_rows(st), "", *(line.replace("## Acceptance", f"## `{d.name}` - acceptance")
                                           for line in acceptance_rows(st))]
    return "\n".join(out) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+", help="run names under outputs/")
    ap.add_argument("--outputs", default="outputs")
    args = ap.parse_args()
    run_dirs = [Path(args.outputs) / r for r in args.runs]
    for d in run_dirs:
        (d / "report.md").write_text(run_report(d), encoding="utf-8")
        print(f"wrote {d / 'report.md'}")
    if len(run_dirs) > 1:
        (Path(args.outputs) / "comparison.md").write_text(comparison(run_dirs), encoding="utf-8")
        print(f"wrote {Path(args.outputs) / 'comparison.md'}")


if __name__ == "__main__":
    main()
