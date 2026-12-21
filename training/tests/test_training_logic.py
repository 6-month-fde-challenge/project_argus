"""Training-package logic that needs no GPU, no model and no dataset: metrics, thresholds, calibration as served,
prompt formats, label maturity, profile resolution, the acceptance checklist and the reports."""
from __future__ import annotations

import json

import numpy as np
import pytest

from argus_ft import data as D
from argus_ft.config import load_config
from argus_ft.metrics import (Calibrator, apply_calibration, at_review_capacity, at_threshold, curves, ece,
                              per_code_f1, ranking, threshold_for_precision, threshold_for_recall)

CONFIGS = __import__("pathlib").Path(__file__).resolve().parents[1] / "configs"


@pytest.fixture
def scored():
    """2,000 rows, 2% fraud, scores that separate the classes well but not perfectly."""
    rng = np.random.default_rng(0)
    labels = (rng.random(2000) < 0.02).astype(int)
    scores = rng.normal(0, 1, 2000) + 2.5 * labels
    return scores, labels


# ------------------------------------------------------------------ metrics
def test_ranking_handles_single_class_slices():
    assert ranking(np.array([0.1, 0.2]), np.array([0, 0]))["pr_auc"] is None


def test_threshold_for_recall_reaches_the_target(scored):
    scores, labels = scored
    t = threshold_for_recall(scores, labels, 0.85)
    assert at_threshold(scores, labels, t)["recall"] >= 0.85
    assert at_threshold(scores, labels, t + 1e-6)["recall"] < 0.85  # the highest cut-off that still does


def test_threshold_for_precision_reaches_the_target_or_the_best(scored):
    scores, labels = scored
    t = threshold_for_precision(scores, labels, 0.70)
    assert at_threshold(scores, labels, t)["precision"] >= 0.70
    best = threshold_for_precision(scores, labels, 1.01)  # unreachable: the best-precision cut-off instead
    assert at_threshold(scores, labels, best)["precision"] > 0
    assert threshold_for_recall(scores, np.zeros_like(labels), 0.85) is None
    assert threshold_for_precision(scores, np.zeros_like(labels), 0.7) is None


def test_curves_are_thin_and_bounded(scored):
    c = curves(*scored, points=50)
    assert len(c["pr"]["recall"]) <= 50 and len(c["roc"]["fpr"]) <= 50
    assert all(0 <= v <= 1 for v in c["pr"]["precision"] + c["roc"]["tpr"])
    assert curves(np.array([0.1, 0.2]), np.array([1, 1])) == {}


@pytest.mark.parametrize("method", ["platt", "isotonic"])
def test_a_saved_calibrator_gives_what_training_measured(scored, method):
    scores, labels = scored
    cal = Calibrator(method).fit(scores, labels)
    params = json.loads(json.dumps(cal.to_dict()))  # what calibration/<scorer>.json holds
    np.testing.assert_allclose(apply_calibration(params, scores), cal(scores), atol=1e-9)
    assert ece(apply_calibration(params, scores), labels) < 0.05


def test_review_capacity_and_per_code_f1(scored):
    scores, labels = scored
    cap = at_review_capacity(scores, labels, np.full(len(labels), 100.0))
    assert cap["reviewed"] >= 1 and 0 <= cap["recall"] <= 1
    logits = np.zeros((4, D.NUM_HEADS))
    logits[:, 1] = [3, 3, -3, -3]  # R01 head
    targets = np.zeros((4, D.NUM_HEADS))
    targets[:2, 1] = 1
    f1 = per_code_f1(logits, targets)
    assert f1["R01_NEW_DEVICE"] == 1.0 and set(f1) == set(D.REASON_CODES)


# ------------------------------------------------------------------ data
PROMPT = ("[TXN] id=TX_1 amt=12000.0 mcc=gift_cards channel=UPI time=00h Wed\n[CUST] age=57\n"
          "[HIST] -3d:UPI 500.0 grocery Pune | -9d:card 900.0 food Delhi\n[TASK] Assess fraud risk.")


def test_fmt_v2_adds_a_summary_and_drops_history_cities():
    v2 = D.to_format(PROMPT, "fmt-v2")
    assert "[SUMMARY] hist_n=2 hist_cities=2" in v2 and "Pune" not in v2.split("[SUMMARY]")[1]
    assert D.to_format(PROMPT, "fmt-v1") == PROMPT
    with pytest.raises(ValueError):
        D.to_format(PROMPT, "fmt-v9")


def test_label_maturity_and_downsampling():
    rows = [{"transaction_id": f"T{i}", "fraud_label": int(i < 3), "eligible_at_next_split_start": i % 2 == 0}
            for i in range(20)] + [{"transaction_id": "TX", "fraud_label": 0}]  # no flag: counted as mature
    mature = D.mature_labels_only(rows)
    assert len(mature) == 11 and all(D.label_mature(r) for r in mature)
    sampled = D.downsample_negatives(rows, 2, seed=1)
    assert sum(r["fraud_label"] for r in sampled) == 3 and len(sampled) == 9


# ------------------------------------------------------------------ profiles
@pytest.mark.parametrize("profile", ["base", "smoke", "prod_a100"])
def test_every_profile_resolves_and_lists_known_stages(profile):
    from argus_ft.prefetch import profile_models
    from argus_ft.stages import LADDER
    cfg = load_config(CONFIGS / f"{profile}.yaml")
    assert set(cfg.stages) <= set(LADDER)
    assert "acceptance" in cfg.stages and cfg.stages.index("acceptance") < cfg.stages.index("registry")
    order = cfg.stages.index
    # features + redaction before anything trains; memorisation after the last model, before acceptance
    assert order("data_checks") < order("features") < order("redact") < order("xgboost") < order("cpt")
    assert order("quantize") < order("memorisation") < order("acceptance")
    assert list(cfg.stages) == list(LADDER)  # every profile runs the whole ladder in ladder order
    assert cfg.redact.dedup.threshold == 0.85 and cfg.memorisation.min_run == 8 and cfg.checkpoints.eval_steps > 0
    assert cfg.acceptance.targets.recall == 0.85 and cfg.label_maturity.eligible_only is False
    assert len(profile_models(cfg)) >= 3


UNGATED_PILOT = ["Qwen/Qwen2.5-7B-Instruct", "mistralai/Mistral-7B-Instruct-v0.3", "Qwen/Qwen2.5-1.5B-Instruct"]


def test_production_pilots_three_ungated_apache_models():
    """CRD base-model selection: >= 3 open-weight models, 1B-8B, commercial licence. All three are Apache-2.0 and ungated
    on Hugging Face (Llama 3.2 / Gemma 2 need manual approval: README, deviations); Qwen2.5-3B is excluded (its licence
    does not allow commercial use)."""
    for name in ("base", "prod_a100"):
        cfg = load_config(CONFIGS / f"{name}.yaml")
        assert list(cfg.pilot.candidates) == UNGATED_PILOT, name
        assert "Qwen/Qwen2.5-3B-Instruct" not in cfg.pilot.candidates


@pytest.mark.parametrize("arch", ["Qwen2", "Mistral"])
def test_lora_targets_exist_in_every_pilot_architecture_and_the_scorer_runs_with_eos_padding(arch):
    """The LoRA target modules of the production profile name real layers of each pilot architecture (a wrong name
    makes PEFT fail at load time on the GPU VM); Mistral has no pad token, so the scorer pads with EOS
    (modeling.load_tokenizer) and must still score a right-padded batch."""
    transformers = pytest.importorskip("transformers")
    import torch
    from argus_ft.modeling import add_lora
    cfg = load_config(CONFIGS / "prod_a100.yaml")
    eos = 2
    conf = getattr(transformers, f"{arch}Config")(vocab_size=40, hidden_size=16, intermediate_size=32,
                                                  num_hidden_layers=1, num_attention_heads=2, num_key_value_heads=2,
                                                  max_position_embeddings=64, pad_token_id=eos, eos_token_id=eos,
                                                  num_labels=D.NUM_HEADS)
    torch.manual_seed(0)
    model = add_lora(getattr(transformers, f"{arch}ForSequenceClassification")(conf), "scorer", "lora", cfg.lora, False)
    adapted = {name.rsplit(".", 2)[-2] for name, _ in model.named_modules() if name.endswith(".lora_A")}
    assert set(cfg.lora.target_modules) <= adapted
    batch = torch.tensor([[5, 6, 7, eos, eos], [5, 6, 7, 8, 9]])
    out = model(input_ids=batch, attention_mask=(batch != eos).long()).logits
    assert out.shape == (2, D.NUM_HEADS) and torch.isfinite(out).all()


def test_only_the_smoke_profile_is_a_test_profile_and_production_uses_the_lld_values():
    profiles = {path.stem: load_config(path) for path in sorted(CONFIGS.glob("*.yaml"))}
    assert set(profiles) == {"base", "prod_a100", "prod_poc", "smoke"}  # prod_poc: prod_a100 with POC pass marks
    assert {name for name, cfg in profiles.items() if cfg.get("test_run")} == {"smoke"}
    for name in ("base", "prod_a100", "prod_poc"):
        cfg = profiles[name]
        assert cfg.models.teacher == "Qwen/Qwen2.5-7B-Instruct" and cfg.models.student_scorer == "Qwen/Qwen2.5-0.5B"
        assert cfg.max_length == 1024 and cfg.eval.max_rows is None and cfg.pilot.neg_per_pos == 20
        assert (cfg.lora.r, cfg.lora.alpha) == (64, 128) and cfg.dpo.beta == 0.1
        assert cfg.distill_scorer.temperature == 2.0 and cfg.quantize.calibration_samples == 512
        assert (cfg.cpt.epochs, cfg.cpt.lr, cfg.cpt.block_size) == (2, 2.0e-5, 2048)
        assert (cfg.api.deadline_ms, cfg.api.explain_cutoff_ms, cfg.api.time_window_minutes) == (250, 220, 15)
        assert "max_steps" not in cfg.sft_scorer and "token" not in cfg.api  # tokens come from .env only
    assert profiles["prod_a100"].run_name == "argus_prod_a100"


@pytest.mark.parametrize("bad", ["gate.mode=llm", "reuse_from=x", "api.allow_forced_runs=true", "api.token=t"])
def test_removed_settings_fail_loudly(bad):
    with pytest.raises(ValueError, match="removed"):
        load_config(CONFIGS / "smoke.yaml", [bad])


def test_overrides_are_typed():
    cfg = load_config(CONFIGS / "smoke.yaml", ["acceptance.latency_samples=7", "label_maturity.eligible_only=true"])
    assert cfg.acceptance.latency_samples == 7 and cfg.label_maturity.eligible_only is True


# ------------------------------------------------------------------ acceptance checklist + report
def _scorer(pr_auc, recall, precision, fpr, per_day, flagged=10):
    at = {"threshold": 0.6, "flagged": flagged, "precision": precision, "recall": recall,
          "false_positive_rate": fpr, "flagged_per_day": per_day}
    return {"holdout": {"pr_auc": pr_auc}, "policy": {"at_review": at, "at_block": at},
            "recommended": {"review_threshold": 0.3, "block_threshold": 0.7, "at_review": at, "at_block": at}}


def test_acceptance_objectives_and_verdict():
    from argus_ft.stages.acceptance import objectives
    cfg = load_config(CONFIGS / "base.yaml")
    good = objectives(_scorer(0.9, 0.9, 0.8, 0.001, 9000), _scorer(0.5, 0, 0, 0, 0), "scorer_student_fp8",
                      {"p99_ms": 40.0}, cfg.acceptance.targets)
    assert all(c["pass"] for c in good) and {c["id"] for c in good} >= {"OBJ-01", "OBJ-02", "OBJ-04", "OBJ-10"}
    hybrid = objectives(_scorer(0.3, 0.5, 0.2, 0.05, 30000, flagged=0), None, "xgboost", {"p99_ms": 900.0},
                        cfg.acceptance.targets)
    by_id = {c["id"]: c for c in hybrid}
    assert by_id["OBJ-04"]["pass"] is None and "HYBRID" in by_id["OBJ-04"]["note"]  # no LLM uplift to measure
    assert by_id["OBJ-02"]["pass"] is False and by_id["OBJ-10"]["pass"] is False


def _two_sets(policy_at, recommended_at, review=0.103, block=0.414):
    return {"holdout": {"pr_auc": 0.233},
            "policy": {"review_threshold": 0.6, "block_threshold": 0.85, "at_review": policy_at, "at_block": policy_at},
            "recommended": {"review_threshold": review, "block_threshold": block,
                            "at_review": recommended_at, "at_block": recommended_at}}


def test_acceptance_judges_at_the_thresholds_the_profile_names():
    """The POC profile judges at the recommended (validation-chosen) cut-offs and its looser targets; base judges at
    the policy cut-offs and CRD 4 as written. Numbers as measured by argus_prod_l40 (HYBRID, XGBoost served)."""
    from argus_ft.stages.acceptance import objectives
    nothing = {"threshold": 0.6, "flagged": 0, "precision": 0.0, "recall": 0.0, "false_positive_rate": 0.0,
               "flagged_per_day": 0}
    measured = {"threshold": 0.103, "flagged": 295, "precision": 0.40, "recall": 0.767,
                "false_positive_rate": 0.00022, "flagged_per_day": 89207}
    scorer, lat = _two_sets(nothing, measured), {"p99_ms": 0.6}
    poc = load_config(CONFIGS / "prod_poc.yaml").acceptance
    passed = objectives(scorer, None, "xgboost", lat, poc.targets, poc.thresholds)
    assert all(c["pass"] is not False for c in passed)
    crd = load_config(CONFIGS / "base.yaml").acceptance
    failed = {c["id"] for c in objectives(scorer, None, "xgboost", lat, crd.targets, crd.thresholds) if c["pass"] is False}
    assert failed == {"OBJ-01", "OBJ-02", "OBJ-03"}
    # a cut-off validation could not reach is judged as nothing flagged, never as a pass
    unreachable = _two_sets(nothing, None, review=None, block=None)
    rows = {c["id"]: c for c in objectives(unreachable, None, "xgboost", lat, poc.targets, "recommended")}
    assert rows["OBJ-01"]["pass"] is False and rows["OBJ-02"]["pass"] is False
    with pytest.raises(ValueError, match="thresholds"):
        objectives(scorer, None, "xgboost", lat, poc.targets, "holdout")


def test_poc_profile_loosens_only_the_pass_marks():
    """prod_poc trains exactly like prod_a100; base keeps CRD 4 / FR-ML-13 as written; the recommended cut-offs still
    aim at the CRD values (lowering the aims would move the cut-offs and worsen the holdout numbers)."""
    from argus_ft.stages.acceptance import recommend_aims
    base, prod, poc = (load_config(CONFIGS / f"{n}.yaml") for n in ("base", "prod_a100", "prod_poc"))
    crd = base.acceptance.targets
    assert base.acceptance.thresholds == "policy" and base.memorisation.max_leak_rate == 0.0
    assert (crd.recall, crd.precision_at_block, crd.pr_auc, crd.review_per_day) == (0.85, 0.70, 0.80, 12000)
    assert poc.acceptance.thresholds == "recommended" and poc.memorisation.max_leak_rate == 0.05
    assert poc.acceptance.targets.pr_auc < crd.pr_auc and poc.acceptance.targets.recall < crd.recall
    assert recommend_aims(poc.acceptance) == recommend_aims(base.acceptance) == {"recall": 0.85, "precision_at_block": 0.70}
    for section in ("pilot", "cpt", "sft_scorer", "sft_explainer", "dpo", "distill_scorer", "distill_explainer", "gate"):
        assert poc.get(section) == prod.get(section), section
    assert poc.run_name == "argus_prod_poc"


def test_report_renders_the_acceptance_section():
    from argus_ft.compare import acceptance_rows
    acc = {"verdict": "NO-GO", "served": "xgboost", "rows": 5000, "fraud": 30, "failing": ["OBJ-03"],
           "objectives": [{"id": "OBJ-03", "name": "PR-AUC", "value": 0.31, "target": ">= 0.8", "pass": False},
                          {"id": "OBJ-09", "name": "REVIEW cases a day", "value": 9000, "target": "<= 12000", "pass": True}],
           "scorers": {"xgboost": _scorer(0.31, 0.5, 0.4, 0.01, 9000)},
           "latency": {"scorer": "xgboost", "where": "in-process", "p50_ms": 1.0, "p99_ms": 2.0}}
    text = "\n".join(acceptance_rows({"acceptance": acc}))
    assert "**NO-GO**" in text and "| OBJ-03 | PR-AUC | 0.31 | >= 0.8 | **FAIL** |" in text and "9000" in text
    assert "policy thresholds REVIEW 0.60 / BLOCK 0.85" in text  # a verdict without `judging` (older runs)
    assert acceptance_rows({}) == []
    poc = {**acc, "judging": {"thresholds": "recommended", "review_threshold": 0.103173, "block_threshold": 0.414319}}
    text = "\n".join(acceptance_rows({"acceptance": poc}))
    assert "**recommended** thresholds REVIEW 0.1032 / BLOCK 0.4143" in text and "README section 23" in text
    assert "policy thresholds REVIEW 0.60" not in text


def test_comparison_shows_every_runs_holdout_verdict(tmp_path):
    from argus_ft.compare import comparison
    run = tmp_path / "argus_x"
    run.mkdir()
    (run / "report.json").write_text(json.dumps({"stages": {
        "gate": {"decision": "HYBRID", "branch": "LLM"}, "quantize": {"scorer_fp8": {}, "explainer_awq": {}}, "acceptance": {
        "verdict": "NO-GO", "failing": ["OBJ-03"], "served": "xgboost", "rows": 10, "fraud": 1,
        "objectives": [], "scorers": {"xgboost": _scorer(0.3, 0.5, 0.4, 0.01, 9000)},
        "latency": {"scorer": "xgboost", "where": "x", "p50_ms": 1, "p99_ms": 2}}}}))
    text = comparison([run])
    assert "| Holdout acceptance |" in text and "| NO-GO (OBJ-03) |" in text and "`argus_x` - acceptance" in text
    # measured vs taken, both shown; serving an LLM the gate never measured makes the run unverified
    assert "| unverified | HYBRID | LLM | LLM (FP8 student) | LLM (AWQ student, vLLM) |" in text


# ------------------------------------------------------------------ run status (one rule everywhere)
def _run(root, name, decision=None, llm=False, test_run=False, acceptance=None):
    d = root / name
    d.mkdir()
    stages = {"acceptance": acceptance} if acceptance else {}
    (d / "report.json").write_text(json.dumps({"config": {"test_run": test_run}, "stages": stages}))
    if decision:
        (d / "gate").mkdir()
        (d / "gate" / "decision.json").write_text(json.dumps(decision))
    if llm:
        (d / "scorer_student" / "fp8").mkdir(parents=True)
    return d


GO = {"status": "ok", "verdict": "GO"}


def test_only_a_measured_run_with_a_go_is_a_candidate(tmp_path):
    from argus_ft.run_status import status
    hybrid, llm = {"decision": "HYBRID"}, {"decision": "LLM"}
    cases = {
        "measured_hybrid_go": (_run(tmp_path, "a", hybrid, acceptance=GO), "candidate"),
        "measured_llm_go": (_run(tmp_path, "b", llm, llm=True, acceptance=GO), "candidate"),
        "no_go": (_run(tmp_path, "c", hybrid, acceptance={**GO, "verdict": "NO-GO", "failing": ["OBJ-03"]}), "rejected"),
        "no_acceptance": (_run(tmp_path, "d", hybrid), "unverified"),
        "acceptance_failed": (_run(tmp_path, "e", hybrid, acceptance={"status": "failed", "error": "x"}), "unverified"),
        "no_decision": (_run(tmp_path, "f", acceptance=GO), "unverified"),
        "stale_llm_on_hybrid": (_run(tmp_path, "g", hybrid, llm=True, acceptance=GO), "unverified"),
        "llm_measured_xgb_served": (_run(tmp_path, "h", llm, acceptance=GO), "unverified"),
        "old_build_override": (_run(tmp_path, "i", {"decision": "HYBRID", "mode": "llm"}, acceptance=GO), "unverified"),
        "test_profile": (_run(tmp_path, "j", {**hybrid, "test_run": True}, llm=True, test_run=True, acceptance=GO), "test"),
    }
    for name, (d, want) in cases.items():
        got, why = status(d)
        assert got == want, name
        assert (why is None) is (want == "candidate"), name
    assert status(tmp_path / "missing")[0] == "unverified"


def test_production_activates_candidates_only_and_a_test_setup_also_test_runs(tmp_path):
    from argus_ft.run_status import activation_refusal, shadow_refusal
    candidate = _run(tmp_path, "cand", {"decision": "HYBRID"}, acceptance=GO)
    rejected = _run(tmp_path, "rej", {"decision": "HYBRID"}, acceptance={**GO, "verdict": "NO-GO"})
    test = _run(tmp_path, "smoke", {"decision": "HYBRID", "test_run": True}, llm=True, test_run=True, acceptance=GO)
    assert activation_refusal(candidate, test_setup=False) is None
    assert "candidate" in activation_refusal(rejected, test_setup=False)
    assert "test" in activation_refusal(test, test_setup=False)
    assert activation_refusal(test, test_setup=True) is None and activation_refusal(candidate, test_setup=True) is None
    assert shadow_refusal(rejected, test_setup=False) is None  # shadow never decides: any measured run
    assert shadow_refusal(test, test_setup=False) and shadow_refusal(test, test_setup=True) is None


def test_a_hybrid_gate_removes_every_stale_llm_scorer_artefact(tmp_path):
    from argus_ft.run_status import served_kind
    from argus_ft.runs import drop_llm_scorer
    d = tmp_path / "run"
    for rel in ("scorer_student/fp8/model.safetensors", "scorer_teacher/adapter/a.bin", "preds/teacher_val.npz",
                "preds/scorer_student_fp8_val.npz", "calibration/scorer_student_fp8.json", "calibration/teacher.json",
                "preds/xgboost_val.npz", "calibration/xgboost.json", "explainer_student/awq/x"):
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text("x")
    assert served_kind(d) == "LLM"
    removed = drop_llm_scorer(d)
    assert served_kind(d) == "HYBRID" and "scorer_student" in removed and "calibration/teacher.json" in removed
    # XGBoost and the explainer are untouched
    for rel in ("preds/xgboost_val.npz", "calibration/xgboost.json", "explainer_student/awq/x"):
        assert (d / rel).exists()


def test_registry_status_is_the_run_status(tmp_path):
    from argus_ft.stages.registry import registry_status
    d = _run(tmp_path, "r", {"decision": "HYBRID"}, acceptance=GO)
    report = json.loads((d / "report.json").read_text())
    assert registry_status(d, report) == ("candidate", None)
    assert registry_status(d, {**report, "stages": {}})[0] == "unverified"
    assert registry_status(d, {**report, "config": {"test_run": True}})[0] == "test"


def test_threshold_for_precision_never_splits_a_tie():
    # three rows tie at 0.9 (one fraud): no cut-off flags only the first of them, so precision 1.0 is not reachable
    probs = np.array([0.9, 0.9, 0.9, 0.5, 0.1])
    labels = np.array([1, 0, 0, 1, 0])
    t = threshold_for_precision(probs, labels, 0.9)
    assert at_threshold(probs, labels, t)["precision"] == max(
        at_threshold(probs, labels, c)["precision"] for c in (0.9, 0.5, 0.1))
    assert t in (0.9, 0.5)
