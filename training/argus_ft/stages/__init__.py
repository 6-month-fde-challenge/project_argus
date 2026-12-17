"""The ARGUS-LM model ladder (Part 3, Section 5 / Figure 4), one module per stage, in run order.

    0 Data checks --> 0b Features (event replay + answer key) --> 0c Redact (PII, dedup, audit)
    --> 1 XGBoost --> 2 Pilot (3 models x 2 formats) --> Week-8 gate --no--> Hybrid: XGBoost scores
                                                              | yes
    3 CPT --> 4 SFT LoRA (4a fraud + reason heads, 4b explainer) --> 5 DPO
    6 Distil (6a scorer, 6b explainer) --> 7 Quantise (FP8, AWQ 4-bit) --> 7b Memorisation test
    --> 8 Calibrate --> 9 Acceptance (holdout; FR-ML-13; drift reference) --> Registry (MLflow + bundle.json)

On "no", the gate skips the LLM scorer stages (4a, 6a); the explainer branch still runs ("the LLM explains").
"""
from . import (acceptance, calibrate, cpt, data_checks, distill_explainer, distill_scorer, dpo, features, gate,
               memorisation, pilot, quantize, redact, registry, sft_explainer, sft_scorer, xgboost_baseline)

LADDER = {
    "data_checks":       data_checks.run,        # 0  leakage tests (fail the run) + data-quality report
    "features":          features.run,           # 0b event replay through argus_features + answer key (fails the run)
    "redact":            redact.run,             # 0c PII redaction, CPT near-dedup, token counts, leak audit (fails)
    "xgboost":           xgboost_baseline.run,   # 1  baseline on the replayed features - the bar to beat
    "pilot":             pilot.run,              # 2  candidate models x prompt formats, pick the best pair
    "gate":              gate.run,               #    week 8: +0.03 PR-AUC over XGBoost, else HYBRID
    "cpt":               cpt.run,                # 3  continued pre-training on the redacted, de-duplicated corpus
    "sft_scorer":        sft_scorer.run,         # 4a SFT: fraud head + 8 reason-code heads
    "sft_explainer":     sft_explainer.run,      # 4b SFT: JSON reason codes + explanation
    "dpo":               dpo.run,                # 5  preference tuning of the explainer
    "distill_scorer":    distill_scorer.run,     # 6a teacher scorer -> small scorer student
    "distill_explainer": distill_explainer.run,  # 6b DPO explainer -> small explainer student
    "quantize":          quantize.run,           # 7  FP8 scorer student, AWQ 4-bit explainer student
    "memorisation":      memorisation.run,       # 7b no >= 8-token verbatim training text (FR-ML-13)
    "calibrate":         calibrate.run,          # 8  Platt / isotonic + thresholds + policy + fairness
    "acceptance":        acceptance.run,         # 9  holdout: OBJ checklist + FR-ML-13, GO / NO-GO, drift reference
    "registry":          registry.run,           #    data snapshot, config, metrics, models, bundle.json -> MLflow
}
