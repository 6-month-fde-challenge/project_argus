"""Stage 3 - Continued pre-training (domain adaptation) on the fraud text corpus.

LoRA on next-token prediction over investigator notes, chargeback narratives, playbooks and regulatory
exercises - the corpus as the `redact` stage left it (PII redacted, near-duplicates removed: DR-01, DR-03).
The held-out blocks give the perplexity before / after and pick the best checkpoint (stages/common.py).
The adapter is merged into the base weights, and every later teacher stage starts from them.
"""
from __future__ import annotations

import math

from transformers import DataCollatorForLanguageModeling, Trainer

from .. import data as D
from ..modeling import add_lora, free_gpu, load_model, merge_adapter, quant_for, save_adapter
from .common import BestCheckpointCallback, best_checkpoint, train_keeping_best, training_args


def run(ctx) -> dict:
    c, base, tok = ctx.cfg.cpt, ctx.teacher_model, ctx.tokenizer
    eval_fraction = (ctx.cfg.get("checkpoints") or {}).get("eval_fraction") or 0.05
    train_ds, eval_ds = D.build_cpt_dataset(ctx.redacted("cpt"), tok, c.max_docs, c.block_size, ctx.cfg.seed,
                                            eval_fraction)

    model = load_model(base, "causal", quant_for(c.method))
    model = add_lora(model, "causal", c.method, ctx.cfg.lora, c.gradient_checkpointing)
    best = best_checkpoint(ctx, len(eval_ds))
    trainer = Trainer(
        model=model, args=training_args(ctx, "cpt", c, causal=True, evaluate=True), train_dataset=train_ds,
        eval_dataset=eval_ds, data_collator=DataCollatorForLanguageModeling(tok, mlm=False),
        callbacks=[ctx.events.trainer_callback(), BestCheckpointCallback(best)],
    )
    loss_before = trainer.evaluate()["eval_loss"]  # step 0: the base model is the first candidate
    ctx.events.emit("metric", name="heldout_perplexity_before", value=math.exp(loss_before))
    checkpoints = train_keeping_best(trainer, best)
    loss_after = trainer.evaluate()["eval_loss"]  # the kept (best) weights
    ctx.events.emit("metric", name="heldout_perplexity_after", value=math.exp(loss_after))

    adapter = ctx.path("cpt", "adapter")
    save_adapter(model, tok, adapter)
    del model, trainer
    free_gpu()
    merge_adapter(base, str(adapter), ctx.path("cpt", "merged"), "causal", tok)

    return {
        "documents": min(c.max_docs, len(ctx.redacted("cpt"))), "train_tokens": len(train_ds) * c.block_size,
        "checkpoints": checkpoints,
        "heldout_perplexity_before": round(math.exp(loss_before), 2),
        "heldout_perplexity_after": round(math.exp(loss_after), 2),
    }
