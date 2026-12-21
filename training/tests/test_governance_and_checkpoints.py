"""Data governance (redaction, dedup, audit), memorisation, best checkpoints, the answer key, the drift reference,
the bundle manifest and XGBoost reason codes. No model downloads and no spaCy model: the Presidio engine itself is
exercised by the smoke run; here its pattern layer and the stage logic around it are tested."""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest
import torch

from argus_ft import pii
from argus_ft.bundle import BUNDLE, verify_bundle, write_bundle
from argus_ft.memorisation import longest_reproduced_run, ngram_doc_frequency, probes, summarise
from argus_ft.stages.common import BestCheckpoint


# ---------------------------------------------------------------- PII patterns and check digits

def test_check_digits():
    assert pii.luhn_ok("4111 1111 1111 1111") and not pii.luhn_ok("4111 1111 1111 1112")
    assert pii.verhoeff_ok("2363") and not pii.verhoeff_ok("2364")  # 236 + Verhoeff check digit 3


@pytest.mark.parametrize("text, entity", [
    ("pay ravi.k@okaxis now", "IN_UPI_ID"),
    ("mail a.b@example.co.in", "EMAIL_ADDRESS"),
    ("PAN ABCPE1234F on file", "IN_PAN"),
    ("IFSC HDFC0001234", "IN_IFSC"),
    ("call +91 98765 43210", "IN_PHONE"),
    ("call 9876543210", "IN_PHONE"),
    ("card 4111-1111-1111-1111", "CARD_NUMBER"),
    ("aadhaar 2345 6789 0123", "IN_AADHAAR"),
    ("acct 001234567890123", "ACCOUNT_NUMBER"),
])
def test_every_indian_identifier_is_found_and_replaced(text, entity):
    found = pii.merge(pii.scan(text))
    assert [f.entity for f in found] == [entity] or entity in {f.entity for f in found}
    redacted = pii.apply(text, found)
    assert f"<{found[0].entity}>" in redacted and not pii.scan(redacted)
    assert pii.leaks(redacted) == []


def test_plain_case_notes_are_left_alone():
    text = ("Amount 12000.0 at 00h; R02_GEO_MISMATCH: city Pune, 500-1000 km; 3 failed outcomes in 24 h. "
            "TX_0000010005 reviewed on 2025-10-03.")
    assert pii.scan(text) == []
    assert pii.leaks(text) == []


def test_overlapping_findings_merge_and_the_strongest_names_the_span():
    a, b = pii.Finding("CARD_NUMBER", 5, 24, 1.0), pii.Finding("ACCOUNT_NUMBER", 10, 20, 0.6)
    assert pii.merge([b, a]) == [pii.Finding("CARD_NUMBER", 5, 24, 1.0)]
    assert pii.apply("card 4111111111111111 x", [pii.Finding("CARD_NUMBER", 5, 21, 1.0)]) == "card <CARD_NUMBER> x"


def test_redactor_applies_patterns_whatever_the_ner_threshold(monkeypatch):
    r = pii.Redactor(score_threshold=0.99, allow_list=["HDFC0001234"])

    class Engine:  # stands in for Presidio: one PERSON finding, scored by NER
        def analyze(self, text, **kw):
            i = text.find("Ravi Kumar")
            return [] if i < 0 else [type("R", (), {"entity_type": "PERSON", "start": i, "end": i + 10, "score": 0.99})()]

    r._engine = Engine()
    out, found = r.redact("Ravi Kumar paid 2345 6789 0123 via IFSC HDFC0001234")
    assert out == "<PERSON> paid <IN_AADHAAR> via IFSC HDFC0001234"  # unvalidated Aadhaar (0.5) still removed
    assert {f.entity for f in found} == {"PERSON", "IN_AADHAAR"}
    assert pii.leaks(out, r) == []


# ---------------------------------------------------------------- redact stage helpers

def test_near_duplicates_are_removed_and_distinct_documents_kept():
    pytest.importorskip("datasketch")
    from argus_ft.stages.redact import dedup_minhash
    base = "the customer reported an unrecognised payment at an electronics merchant late at night " * 4
    docs = [{"document_id": "D1", "text": base + "case closed"},
            {"document_id": "D2", "text": base + "case closed."},
            {"document_id": "D3", "text": "a completely different playbook about device change and new accounts " * 4}]
    kept, removed = dedup_minhash(docs, threshold=0.85, num_perm=128, shingle_words=5)
    assert [d["document_id"] for d in kept] == ["D1", "D3"]
    assert removed == [{"document_id": "D2", "duplicate_of": "D1"}]


def test_dpo_answers_keep_their_bytes_unless_redacted():
    from argus_ft.stages.redact import redact_answer
    clean = '{"reason_codes":["R01_NEW_DEVICE"],"explanation":"New device."}'
    assert redact_answer(clean, lambda t: t) == clean
    dirty = '{"reason_codes":[],"explanation":"Call 9876543210."}'
    out = json.loads(redact_answer(dirty, lambda t: pii.apply(t, pii.scan(t))))
    assert out == {"reason_codes": [], "explanation": "Call <IN_PHONE>."}
    assert redact_answer("not json 9876543210", lambda t: pii.apply(t, pii.scan(t))) == "not json <IN_PHONE>"


# ---------------------------------------------------------------- memorisation (FR-ML-13)

def test_memorisation_counts_only_document_specific_runs():
    docs = [[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12], [1, 2, 3, 4, 5, 6, 7, 8, 50, 51, 52, 53]]
    df = ngram_doc_frequency(docs, 8)
    assert df[(1, 2, 3, 4, 5, 6, 7, 8)] == 2                       # shared boilerplate
    assert longest_reproduced_run([1, 2, 3, 4, 5, 6, 7, 8], df, 8, 1) == 0
    assert longest_reproduced_run([2, 3, 4, 5, 6, 7, 8, 9, 10, 11], df, 8, 1) == 10
    assert longest_reproduced_run([9, 9, 3, 4, 5, 6, 7, 8, 9, 10], df, 8, 1) == 8
    assert longest_reproduced_run([3, 4, 5, 6, 7, 8, 9], df, 8, 1) == 0  # 7 tokens: below the limit


def test_memorisation_probes_and_verdict():
    ps = probes([("A", list(range(100))), ("B", [1, 2])], samples=5, prefix_tokens=10, continuation_tokens=10, seed=1)
    assert len(ps) == 5 and all(p["document_id"] == "A" and len(p["prefix"]) == len(p["truth"]) == 10 for p in ps)
    assert all(p["truth"][0] == p["prefix"][-1] + 1 for p in ps)
    ok = summarise({"teacher": [{"document_id": "A", "run": 0}], "student": [{"document_id": "A", "run": 7}]}, 8, 1, 0.0)
    assert ok["passed"] and ok["longest_verbatim_run"] == 7 and ok["leaks"] == 0
    bad = summarise({"teacher": [{"document_id": "A", "run": 9}, {"document_id": "B", "run": 0}]}, 8, 1, 0.0)
    assert not bad["passed"] and bad["leaks"] == 1 and bad["models"]["teacher"]["leak_examples"][0]["run"] == 9
    assert not summarise({}, 8, 1, 0.0)["passed"]  # nothing tested is not a pass


def test_acceptance_turns_no_go_without_a_passing_memorisation_report(tmp_path):
    from argus_ft.stages.acceptance import memorisation_objective
    assert memorisation_objective(tmp_path)["pass"] is False
    (tmp_path / "memorisation").mkdir()
    (tmp_path / "memorisation" / "report.json").write_text(json.dumps(
        {"passed": True, "longest_verbatim_run": 5, "min_run": 8, "leaks": 0, "samples": 400}))
    row = memorisation_objective(tmp_path)
    assert row["id"] == "FR-ML-13" and row["pass"] is True and row["value"] == 5


def test_memorisation_is_re_judged_against_the_acceptance_profiles_allowance(tmp_path):
    """FR-ML-13 is re-judged from the per-model leak rates with the leak allowance of the profile running acceptance
    (POC 5%); 0.0 is FR-ML-13 as written. Rates as measured by argus_prod_l40."""
    from argus_ft.stages.acceptance import memorisation_objective
    (tmp_path / "memorisation").mkdir()
    (tmp_path / "memorisation" / "report.json").write_text(json.dumps(
        {"passed": False, "max_leak_rate": 0.0, "longest_verbatim_run": 19, "min_run": 8, "leaks": 16, "samples": 400,
         "models": {"teacher": {"leak_rate": 0.03}, "explainer_student": {"leak_rate": 0.05}}}))
    assert memorisation_objective(tmp_path)["pass"] is False                  # as the stage judged it
    assert memorisation_objective(tmp_path, 0.0)["pass"] is False             # FR-ML-13 as written
    poc = memorisation_objective(tmp_path, 0.05)
    assert poc["pass"] is True and "5%" in poc["target"] and "explainer_student 5.0%" in poc["note"]
    assert memorisation_objective(tmp_path, 0.04)["pass"] is False            # the student's 5% is over 4%
    (tmp_path / "memorisation" / "report.json").write_text(json.dumps({"passed": True, "models": {}}))
    assert memorisation_objective(tmp_path, 0.05)["pass"] is False            # no model probed is not a pass


# ---------------------------------------------------------------- best checkpoint

def test_best_checkpoint_stops_early_and_restores_the_best_weights():
    model = torch.nn.Linear(2, 1, bias=False)
    best = BestCheckpoint(patience=2, eval_rows=10, eval_steps=5)
    stops = []
    for step, (w, loss) in enumerate([(1.0, 3.0), (2.0, 2.0), (3.0, 2.5), (4.0, 2.6)], 1):
        with torch.no_grad():
            model.weight.fill_(w)
        stops.append(best.update(model, step * 5, loss))
    assert stops == [False, False, False, True]
    assert best.update(model, 20, 1.0) is False  # the same step again is ignored
    summary = best.finish(model, 20)
    assert torch.all(model.weight == 2.0)
    assert summary["best_step"] == 10 and summary["stopped_early"] and summary["stopped_at"] == 20
    assert summary["restored_best"] and summary["evaluations"] == [[5, 3.0], [10, 2.0], [15, 2.5], [20, 2.6]]


def test_best_checkpoint_without_patience_never_stops_and_keeps_final_weights_when_best():
    model = torch.nn.Linear(1, 1)
    best = BestCheckpoint(patience=None, eval_rows=1, eval_steps=1)
    assert not any(best.update(model, s, l) for s, l in [(1, 3.0), (2, 4.0), (3, 5.0), (4, 1.0)])
    s = best.finish(model, 4)
    assert s["best_step"] == 4 and not s["restored_best"] and not s["stopped_early"]


# ---------------------------------------------------------------- answer key

def test_answer_key_equality_and_report():
    from argus_ft.stages.features import compare, same_value
    assert same_value(None, float("nan"), 1e-6) and same_value(True, "True", 0) and same_value(np.bool_(False), False, 0)
    assert same_value(0.1234567, 0.1234568, 1e-6) and not same_value(0.12, 0.13, 1e-6)
    assert not same_value(None, 0.0, 1e-6) and same_value("Pune", "Pune", 0)
    got = {"A": {"x": 1.0, "y": True}, "B": {"x": 2.0, "y": None}}
    want = {"A": {"x": 1.0, "y": True}, "B": {"x": 2.5, "y": None}, "C": {"x": 0.0, "y": False}}
    r = compare(got, want, ["x", "y"], 1e-6)
    assert r["rows"] == 3 and r["rows_mismatched"] == 2 and r["not_replayed"] == 1
    assert r["by_column"] == {"x": 1} and r["examples"]["x"][0] == {"transaction_id": "B", "replayed": 2.0, "dataset": 2.5}
    json.dumps(r)  # JSON-safe


# ---------------------------------------------------------------- drift reference written by acceptance

def test_drift_reference_has_the_agreed_schema(tmp_path):
    from argus_features import FEATURE_KEYS
    from argus_features.drift import psi
    from argus_ft.stages.acceptance import drift_reference

    ids = [f"TX_{i:04d}" for i in range(200)]
    rng = np.random.default_rng(0)
    cols = {k: rng.random(200) for k in FEATURE_KEYS}
    cols["is_new_device"] = [bool(i % 3) if i % 10 else None for i in range(200)]
    (tmp_path / "features").mkdir()
    pd.DataFrame({"transaction_id": ids, "split": "validation", **cols}).to_parquet(tmp_path / "features" / "features.parquet")
    (tmp_path / "calibration").mkdir()
    (tmp_path / "calibration" / "xgboost.json").write_text(json.dumps({"method": "platt", "slope": 1.0, "intercept": 0.0}))

    class Ctx:
        run_dir = tmp_path
        cfg = type("C", (), {"run_name": "r1"})()

        def load_preds(self, name):
            assert name == "xgboost_val"
            return np.array(ids), rng.normal(size=(200, 1))

    ref = drift_reference(Ctx(), "xgboost")
    assert ref["version"] == 1 and ref["run"] == "r1" and ref["n"] == 200 and ref["created_at"].endswith("Z")
    assert "validation" in ref["source"] and set(ref["features"]) == set(FEATURE_KEYS)
    num, cat, score = ref["features"]["amount_to_avg_ratio"], ref["features"]["is_new_device"], ref["score"]
    assert num["kind"] == "numeric" and len(num["cuts"]) == 9 and len(num["proportions"]) == 10
    assert cat == {"kind": "categorical", "categories": ["False", "True"], "proportions": cat["proportions"],
                   "missing": 0.1}
    assert math.isclose(sum(cat["proportions"]), 1.0)
    assert score["kind"] == "numeric" and score["missing"] == 0.0 and all(0 < c < 1 for c in score["cuts"])
    json.loads(json.dumps(ref))
    assert psi(num, list(cols["amount_to_avg_ratio"])) == 0.0


# ---------------------------------------------------------------- bundle manifest

def test_bundle_lists_checksums_and_detects_changes(tmp_path):
    (tmp_path / "xgboost").mkdir()
    (tmp_path / "xgboost" / "model.json").write_text("{}")
    (tmp_path / "calibration").mkdir()
    (tmp_path / "calibration" / "xgboost.json").write_text('{"method": "platt"}')
    (tmp_path / "drift_reference.json").write_text("{}")
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "feature_refs.json").write_text('{"feature_version": "argus-features-1.0.0"}')
    (tmp_path / "acceptance").mkdir()
    (tmp_path / "acceptance" / "verdict.json").write_text('{"verdict": "NO-GO", "served": "xgboost"}')
    (tmp_path / "unrelated.log").write_text("not part of the bundle")

    m = write_bundle(tmp_path, status="rejected")
    paths = [f["path"] for f in m["files"]]
    assert paths == ["xgboost/model.json", "calibration/xgboost.json", "acceptance/verdict.json",
                     "drift_reference.json", "features/feature_refs.json"]
    assert m["verdict"] == "NO-GO" and m["served_scorer"] == "xgboost" and m["status"] == "rejected"
    assert m["feature_version"] == "argus-features-1.0.0" and m["prompt_format"] == "fmt-v1"
    assert all(len(f["sha256"]) == 64 for f in m["files"]) and json.loads((tmp_path / BUNDLE).read_text()) == m
    assert verify_bundle(tmp_path) == []
    (tmp_path / "calibration" / "xgboost.json").write_text('{"method": "isotonic"}')
    (tmp_path / "drift_reference.json").unlink()
    assert sorted(verify_bundle(tmp_path)) == ["changed: calibration/xgboost.json", "missing: drift_reference.json"]


def test_a_bundle_without_a_feature_version_fails_the_check(tmp_path):
    """The scoring API refuses a run whose bundle has no feature version: the check (the GPU host's sync, the
    rehearsal) says so first, instead of passing a bundle that can never go live (a hand-over once dropped it)."""
    (tmp_path / "xgboost").mkdir()
    (tmp_path / "xgboost" / "model.json").write_text("{}")
    m = write_bundle(tmp_path, status="test")
    assert m["feature_version"] is None
    assert verify_bundle(tmp_path) == [f"{BUNDLE} has no feature_version (the API refuses the run)"]


# ---------------------------------------------------------------- XGBoost reason codes (pred_contribs)

def test_xgboost_reason_codes_follow_the_features_that_raised_the_score():
    pytest.importorskip("xgboost")
    from xgboost import XGBClassifier

    from argus_ft.stages.xgboost_baseline import FEATURES, reason_codes, reason_contributions
    rng = np.random.default_rng(1)
    x = rng.random((2000, len(FEATURES)))
    dev = FEATURES.index("is_new_device")
    x[:, dev] = rng.integers(0, 2, 2000)
    y = ((x[:, dev] == 1) & (rng.random(2000) < 0.8)).astype(int)
    model = XGBClassifier(n_estimators=30, max_depth=3).fit(x, y)
    row = x[:1].copy()
    row[0, dev] = 1
    ranked = reason_contributions(model, row, top=3)[0]
    assert ranked[0]["feature"] == "is_new_device" and ranked[0]["reason_code"] == "R01_NEW_DEVICE"
    assert all(r["contribution"] > 0 for r in ranked)
    assert reason_codes(ranked)[0] == "R01_NEW_DEVICE"
    assert "R01_NEW_DEVICE" not in reason_codes(ranked, flags={"R01_NEW_DEVICE": False})  # LLD 2.3 guard
