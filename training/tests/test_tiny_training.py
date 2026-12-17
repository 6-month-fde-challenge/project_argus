"""A real (tiny) training loop on the CPU: the DPO stage's optimiser loop with the best-checkpoint rule, on a randomly
initialised 1-layer Llama built from a config (no download, a few seconds). Catches shape / loss / checkpoint wiring
bugs without a GPU; the smoke profile covers the Trainer stages on a GPU."""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
import torch

transformers = pytest.importorskip("transformers")

from argus_ft.stages.common import BestCheckpoint  # noqa: E402
from argus_ft.stages.dpo import frozen_logps, heldout_loss, train_dpo  # noqa: E402

PAD = 0


def tiny_model():
    torch.manual_seed(0)
    cfg = transformers.LlamaConfig(vocab_size=40, hidden_size=16, intermediate_size=32, num_hidden_layers=1,
                                   num_attention_heads=2, num_key_value_heads=2, max_position_embeddings=64,
                                   pad_token_id=PAD)
    return transformers.LlamaForCausalLM(cfg)


def encode(prompt: list[int], answer: list[int]) -> dict:
    ids = prompt + answer
    return {"input_ids": ids, "attention_mask": [1] * len(ids), "labels": [-100] * len(prompt) + answer}


def pairs(n: int, seed: int):
    g = torch.Generator().manual_seed(seed)
    out = []
    for _ in range(n):
        prompt = torch.randint(5, 40, (int(torch.randint(3, 8, (1,), generator=g)),), generator=g).tolist()
        out.append((encode(prompt, [1, 2, 3, 4]), encode(prompt, [9, 9, 8])))  # chosen: a fixed, learnable answer
    return out


def test_dpo_loop_trains_evaluates_and_keeps_the_best_checkpoint():
    model = tiny_model()
    c = SimpleNamespace(lr=5e-3, epochs=2, batch_size=2, grad_accum=1, beta=0.1, rpo_alpha=1.0)
    train, held = pairs(8, 1), pairs(2, 2)
    ref_c, ref_r = frozen_logps(model, train, PAD, 2)
    eval_set = (held, *frozen_logps(model, held, PAD, 2))
    before = heldout_loss(model, *eval_set, c, PAD)

    best = BestCheckpoint(patience=None, eval_rows=len(held), eval_steps=1)
    losses, summary = train_dpo(model, train, ref_c, ref_r, c, PAD, seed=0, best=best, eval_set=eval_set)

    assert len(losses) == 8 and all(math.isfinite(x) for x in losses)
    assert summary["final_step"] == 8 and len(summary["evaluations"]) == 8 and not summary["stopped_early"]
    assert summary["best_eval_loss"] == min(loss for _, loss in summary["evaluations"])
    # the model now holds the best weights: its held-out loss is the best one recorded, below the untrained loss
    after = heldout_loss(model, *eval_set, c, PAD)
    assert math.isclose(after, summary["best_eval_loss"], rel_tol=1e-4, abs_tol=1e-5)
    assert after < before


def test_dpo_loop_stops_early_when_the_held_out_loss_stops_improving():
    model = tiny_model()
    c = SimpleNamespace(lr=0.0, epochs=3, batch_size=2, grad_accum=2, beta=0.1, rpo_alpha=1.0)  # lr 0: never improves
    train, held = pairs(8, 3), pairs(2, 4)
    ref_c, ref_r = frozen_logps(model, train, PAD, 2)
    best = BestCheckpoint(patience=2, eval_rows=2, eval_steps=1)
    _, summary = train_dpo(model, train, ref_c, ref_r, c, PAD, seed=0, best=best,
                           eval_set=(held, *frozen_logps(model, held, PAD, 2)))
    assert summary["stopped_early"] and summary["best_step"] == 1 and summary["stopped_at"] == 3
    assert summary["final_step"] == 3  # 3 optimiser steps of the 6 the schedule allowed
