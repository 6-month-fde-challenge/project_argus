"""Week-8 gate - does the LLM earn its place? (Part 3 Figure 4: "+0.03 PR-AUC?")

Compares the pilot winner with XGBoost on the same validation rows - the LATER half of the pilot's slice, which the
pilot did not select on (pilot/selected.json `boundary_id`) - and records the measured decision:
  LLM    (uplift >= gate.min_uplift) -> every stage runs; the LLM scores.
  HYBRID (otherwise)                 -> XGBoost scores, the LLM only explains: the LLM scorer stages are skipped.
The run always follows the measured decision. The one exception is the test profile (`test_run: true`, smoke.yaml):
it still measures and records the decision, but runs the LLM-scorer branch so that every stage is exercised; such a
run is tagged `test` (argus_ft.run_status) and never decides live payments in production.
"""
from __future__ import annotations

import json

import numpy as np

from ..metrics import ranking

LLM_SCORER_STAGES = ["sft_scorer", "distill_scorer"]


def run(ctx) -> dict:
    c = ctx.cfg.gate
    test_run = bool(ctx.cfg.get("test_run"))
    pilot = json.loads((ctx.run_dir / "pilot" / "selected.json").read_text())
    llm_ids, llm_logits = ctx.load_preds(pilot["preds"])
    xgb_ids, xgb_logits = ctx.load_preds("xgboost_val")

    xgb_by_id = dict(zip(xgb_ids, xgb_logits[:, 0]))
    labels_by_id = {r["transaction_id"]: r["fraud_label"] for r in ctx.sft("validation")}
    labels = np.array([labels_by_id[i] for i in llm_ids])
    xgb_scores = np.array([xgb_by_id[i] for i in llm_ids])
    # judge on rows the pilot did not rank on; a run from before the split (no boundary) or a later half without
    # fraud falls back to every row, and says so
    later = np.array([str(i) >= str(pilot["boundary_id"]) for i in llm_ids]) if pilot.get("boundary_id") else None
    if later is not None and pilot.get("selected_on") == "earlier half" and labels[later].min() != labels[later].max():
        judged_on = f"later half of the pilot rows ({int(later.sum())}), not used to select the pilot winner"
    else:
        later = np.ones(len(llm_ids), dtype=bool)
        judged_on = "all pilot rows (the pilot also selected on them)"
    llm = ranking(llm_logits[later, 0], labels[later])
    xgb = ranking(xgb_scores[later], labels[later])

    uplift = round((llm["pr_auc"] or 0.0) - (xgb["pr_auc"] or 0.0), 4)
    decision = "LLM" if uplift >= c.min_uplift else "HYBRID"
    branch = "LLM" if test_run else decision
    ctx.save_json("gate/decision.json",
                  {"decision": decision, "branch": branch, "test_run": test_run, "uplift": uplift, **pilot})
    return {
        "same_rows": int(later.sum()), "judged_on": judged_on, "llm": f"{pilot['teacher']} | {pilot['format']}",
        "llm_pr_auc": llm["pr_auc"], "xgboost_pr_auc": xgb["pr_auc"],
        "uplift": uplift, "required_uplift": c.min_uplift,
        "decision": decision, "branch": branch, "test_run": test_run,
        "skip_stages": LLM_SCORER_STAGES if branch == "HYBRID" else [],  # read by the pipeline runner
    }
