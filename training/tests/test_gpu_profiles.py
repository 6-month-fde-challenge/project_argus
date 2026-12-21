"""Machine sizes apart from training settings (configs/gpu/<N>gb.yaml), and the two training fixes from run
argus_prod_l40 (2026-12-21, one L40 48 GB because no A100 was in stock).

Before: the production profile was written for the A100 (prod_a100.yaml held its batch sizes). The L40 run halved
the batch sizes by hand with --set, which also halved the batch every optimizer step saw (pilot 16 -> 8, SFT 32 -> 16):
both 7B pilot pairs ended at chance (PR-AUC ~0.006). Now each stage states `effective_batch`, a GPU file sets only
per-device sizes, and grad_accum = effective_batch / batch_size is derived, so any GPU trains the same recipe.
The memorisation test counted text any model completes the same way as a leak: the explainer student, which never
trained on those documents, "leaked" on 5% of probes. With `memorisation.control` only what training added counts.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from argus_ft.config import GPU_KEYS, gpu_for_memory, gpu_names, load_config, read_gpu
from argus_ft.memorisation import summarise
from argus_ft.pipeline import effective_overrides
from argus_ft.stages.memorisation import base_models
from argus_ft.stages.pilot import pair_settings

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
TRAINED = ("pilot", "cpt", "sft_scorer", "sft_explainer", "dpo", "distill_scorer", "distill_explainer")


def _sizes(cfg) -> dict:
    return {s: (cfg[s]["batch_size"], cfg[s]["grad_accum"], cfg[s]["effective_batch"]) for s in TRAINED}


# ------------------------------------------------------------------ machine sizes apart from the recipe
def test_every_gpu_trains_the_same_effective_batch_as_the_a100():
    """The bug: the L40 run's smaller batches changed what each step learned from. Every GPU file must keep every
    stage's batch_size x grad_accum equal to the A100's (base.yaml effective_batch)."""
    a100 = load_config(CONFIGS / "prod.yaml", ["gpu=80gb"])
    assert {s: b * g for s, (b, g, _) in _sizes(a100).items()} == \
        {"pilot": 16, "cpt": 16, "sft_scorer": 32, "sft_explainer": 32, "dpo": 16, "distill_scorer": 32,
         "distill_explainer": 32}                             # the A100 production values (prod_a100.yaml before)
    assert _sizes(a100)["pilot"] == (16, 1, 16) and _sizes(a100)["dpo"] == (4, 4, 16)
    for gpu in gpu_names():
        cfg = load_config(CONFIGS / "prod.yaml", [f"gpu={gpu}"])
        for stage, (batch, accum, eff) in _sizes(cfg).items():
            assert batch * accum == eff == a100[stage]["effective_batch"], (gpu, stage)
    l40 = load_config(CONFIGS / "prod.yaml", ["gpu=48gb"])
    assert _sizes(l40)["pilot"] == (8, 2, 16) and _sizes(l40)["sft_scorer"] == (8, 4, 32)   # argus_prod_l40: 8 x 1
    assert l40.eval.batch_size == 32 and l40.efficiency.dataloader_workers == 4


def test_a_smaller_batch_by_hand_keeps_the_effective_batch():
    """--set <stage>.batch_size (an out-of-memory retry) raises the accumulation instead of shrinking the step."""
    cfg = load_config(CONFIGS / "prod.yaml", ["gpu=48gb", "cpt.batch_size=1", "pilot.batch_size=4"])
    assert (cfg.cpt.batch_size, cfg.cpt.grad_accum) == (1, 16) and (cfg.pilot.batch_size, cfg.pilot.grad_accum) == (4, 4)


@pytest.mark.parametrize("bad, why", [
    (["pilot.grad_accum=1"], "effective_batch instead"),          # the old way silently changed the recipe
    (["gpu=48gb", "pilot.batch_size=3"], "whole multiple"),       # 16 / 3: the step would not be 16
    (["gpu=12gb"], "no configs/gpu/12gb.yaml"),
])
def test_wrong_sizes_fail_before_anything_trains(bad, why):
    with pytest.raises(ValueError, match=why):
        load_config(CONFIGS / "prod.yaml", bad)


def test_gpu_files_hold_only_per_device_sizes(tmp_path):
    for gpu in gpu_names():
        raw = read_gpu(gpu)
        assert raw and all(set(keys) <= GPU_KEYS[section] for section, keys in raw.items()), gpu
    (tmp_path / "64gb.yaml").write_text("pilot: {batch_size: 8, lr: 0.1}\n")
    with pytest.raises(ValueError, match="pilot.lr"):
        read_gpu("64gb", tmp_path)


def test_production_profile_picks_its_sizes_on_the_gpu_and_names_no_gpu():
    """prod.yaml is not tied to one GPU: `gpu: auto` is resolved on the training machine (pipeline.auto_gpu); where
    there is no GPU (serving, the platform) the profile still loads, with base.yaml's sizes."""
    raw = (CONFIGS / "prod.yaml").read_text()
    assert "gpu: auto" in raw and "batch_size" not in raw
    cfg = load_config(CONFIGS / "prod.yaml")
    assert cfg.gpu == "auto" and cfg.pilot.grad_accum == cfg.pilot.effective_batch // cfg.pilot.batch_size
    assert not (CONFIGS / "prod_a100.yaml").exists()
    assert load_config(CONFIGS / "smoke.yaml").get("gpu") is None            # the test profile: base.yaml sizes


@pytest.mark.parametrize("device_bytes, expected", [
    (85_899_345_920, "80gb"),   # A100 80 GB (81,920 MiB)
    (85_520_809_984, "80gb"),   # H100 80 GB
    (48_305_799_168, "48gb"),   # L40 / L40S (46,068 MiB)
    (51_527_024_640, "48gb"),   # RTX 6000 Ada 48 GB
    (150_000_000_000, "80gb"),  # bigger than every file: the largest
])
def test_auto_picks_the_largest_file_the_gpu_holds(device_bytes, expected):
    assert gpu_for_memory(device_bytes) == expected


def test_a_gpu_smaller_than_every_file_is_refused():
    with pytest.raises(ValueError, match="add configs/gpu"):
        gpu_for_memory(25_769_803_776)   # 24 GB (L4, A10): too small for the 7B pilots; add a file to support it


def test_a_resumed_run_sizes_itself_for_the_gpu_it_resumes_on():
    report = {"overrides": ["gpu=48gb", "pilot.max_steps=30"]}
    assert effective_overrides(report, ["seed=7"], True) == ["pilot.max_steps=30", "seed=7"]
    assert effective_overrides(report, ["gpu=80gb"], True) == ["pilot.max_steps=30", "gpu=80gb"]


# ------------------------------------------------------------------ fix 3: the 7B pilot pairs
def test_the_7b_pilot_pairs_train_at_their_own_learning_rate():
    cfg = load_config(CONFIGS / "prod.yaml", ["gpu=48gb"])
    for model in ("Qwen/Qwen2.5-7B-Instruct", "mistralai/Mistral-7B-Instruct-v0.3"):
        used = pair_settings(cfg.pilot, model)
        assert used.lr == 1.0e-4 and used.batch_size * used.grad_accum == 16
    assert pair_settings(cfg.pilot, "Qwen/Qwen2.5-1.5B-Instruct").lr == 3.0e-4   # the pilot winner keeps its rate
    assert cfg.pilot.lr == 3.0e-4                                               # the pilot section is not changed


# ------------------------------------------------------------------ fix 2: memorisation measured against a control
def _probe(run: int) -> dict:
    return {"document_id": "d", "offset": 0, "run": run}


def test_text_the_untrained_model_also_reproduces_is_not_a_leak():
    """argus_prod_l40 student: 10 of 200 probes reproduced >= 8 tokens, and so does the base model it started from on
    the same prefixes (predictable sentences of the synthetic notes). Only what training added is memorisation."""
    trained = [_probe(19)] * 4 + [_probe(9)] * 6 + [_probe(0)] * 190
    base = [_probe(19)] * 4 + [_probe(12)] * 5 + [_probe(0)] * 191   # the base model completes 9 of the 10 alike
    raw = summarise({"explainer_student": trained}, 8, 1, 0.0)
    assert raw["models"]["explainer_student"]["leaks"] == 10 and not raw["passed"]
    controlled = summarise({"explainer_student": trained}, 8, 1, 0.0, {"explainer_student": base})
    m = controlled["models"]["explainer_student"]
    assert (m["leaks"], m["raw_leaks"], m["control"]["leaks"], m["longest_run"]) == (1, 10, 9, 9)
    assert controlled["controlled"] and not controlled["passed"]                  # 1 real leak still fails 0.0
    clean = summarise({"teacher": [_probe(20), _probe(0)]}, 8, 1, 0.0, {"teacher": [_probe(20), _probe(3)]})
    assert clean["passed"] and clean["leaks"] == 0 and clean["longest_verbatim_run"] == 0


def test_a_control_must_answer_every_probe():
    with pytest.raises(ValueError, match="control results"):
        summarise({"teacher": [_probe(9), _probe(0)]}, 8, 1, 0.0, {"teacher": [_probe(0)]})


def test_each_model_is_compared_with_the_model_it_started_from(tmp_path):
    cfg = load_config(CONFIGS / "prod.yaml")
    assert cfg.memorisation.control is True and cfg.memorisation.max_leak_rate == 0.0   # FR-ML-13 as written
    ctx = type("Ctx", (), {"cfg": cfg, "run_dir": tmp_path})()
    assert base_models(ctx) == {"teacher": "Qwen/Qwen2.5-7B-Instruct",
                                "explainer_student": "Qwen/Qwen2.5-1.5B-Instruct"}
    (tmp_path / "pilot").mkdir()
    (tmp_path / "pilot" / "selected.json").write_text('{"teacher": "Qwen/Qwen2.5-1.5B-Instruct"}')
    assert base_models(ctx)["teacher"] == "Qwen/Qwen2.5-1.5B-Instruct"           # the pilot winner (argus_prod_l40)
