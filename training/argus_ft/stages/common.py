"""Training pieces shared by the stages: Trainer arguments, the best-checkpoint / early-stopping rule and the
multi-head scorer training used by the pilot (2), the SFT teacher scorer (4a) and the distilled student (6).

Best checkpoint (config `checkpoints`): the five training stages (CPT, SFT scorer, SFT explainer, DPO, distillation)
hold out `eval_fraction` of their training rows, evaluate the loss on them every `eval_steps` optimiser steps and at
the end, keep the trainable weights (LoRA adapters + trained heads) of the best evaluation in CPU memory, stop after
`patience` evaluations without improvement, and finish on the best weights. The pilot does not: every pair gets the
same fixed budget, so the comparison stays fair.
"""
from __future__ import annotations

import numpy as np
import torch
import torch.nn.functional as F
from transformers import DataCollatorWithPadding, Trainer, TrainerCallback, TrainingArguments

from .. import data as D
from ..modeling import DTYPE, add_lora, free_gpu, load_model, quant_for


def training_args(ctx, stage: str, c, causal: bool, evaluate: bool = False) -> TrainingArguments:
    """One place for every Trainer setting; speed/memory switches come from the `efficiency` config section.
    `causal`: text-generation model. Liger's fused linear+cross-entropy replaces the model's forward with a
    language-model one, so classification models (scorer heads) get only the norm / MLP / RoPE kernels.
    `evaluate`: evaluate the held-out loss every checkpoints.eval_steps (the best-checkpoint rule)."""
    eff = ctx.cfg.efficiency
    eval_steps = int((ctx.cfg.get("checkpoints") or {}).get("eval_steps") or 50)
    return TrainingArguments(
        output_dir=str(ctx.path(stage, "trainer")),
        num_train_epochs=c.get("epochs", 1),
        max_steps=c.get("max_steps", -1),
        per_device_train_batch_size=c["batch_size"],
        per_device_eval_batch_size=c["batch_size"],
        gradient_accumulation_steps=c["grad_accum"],
        learning_rate=c["lr"],
        warmup_steps=0.05,                    # a float in [0, 1) is a ratio of total steps (transformers v5)
        lr_scheduler_type="cosine",
        # QLoRA: paged 8-bit optimizer states; LoRA: fused AdamW kernel
        optim="paged_adamw_8bit" if c.get("method") == "qlora" else "adamw_torch_fused",
        bf16=DTYPE == torch.bfloat16,
        tf32=eff.tf32,                        # TF32 matmuls on Ampere+ for any fp32 math
        use_liger_kernel=eff.liger,           # fused RMSNorm / SwiGLU / RoPE (+ linear+cross-entropy for causal)
        liger_kernel_config=None if causal else {"fused_linear_cross_entropy": False, "cross_entropy": False},
        # batches of similar length -> less padding
        train_sampling_strategy="group_by_length" if eff.group_by_length else "random",
        dataloader_num_workers=eff.dataloader_workers,
        dataloader_pin_memory=True,
        # loss every 5 steps; every step for very short runs (smoke) so the live chart still gets points
        logging_steps=1 if 0 < c.get("max_steps", -1) <= 10 else 5,
        eval_strategy="steps" if evaluate else "no",
        eval_steps=eval_steps if evaluate else None,
        prediction_loss_only=True,            # the evaluation only needs the loss
        save_strategy="no",                   # the best weights are kept in memory (BestCheckpoint), not on disk
        report_to="none",
        remove_unused_columns=False,
        seed=ctx.cfg.seed,
    )


class BestCheckpoint:
    """Keeps the trainable weights of the lowest held-out loss in CPU memory; says when to stop early."""

    def __init__(self, patience: int | None, eval_rows: int, eval_steps: int, events=None):
        self.patience, self.eval_rows, self.eval_steps, self.events = patience, eval_rows, eval_steps, events
        self.evaluations: list[list] = []
        self.best_loss: float | None = None
        self.best_step: int | None = None
        self.stopped_early_at: int | None = None
        self.restored = False
        self.finished = False
        self._since_best = 0
        self._state: dict[str, torch.Tensor] | None = None

    def update(self, model, step: int, loss: float) -> bool:
        """Record one evaluation; returns True when training should stop early."""
        if self.finished or loss is None or (self.evaluations and self.evaluations[-1][0] == step):
            return False
        self.evaluations.append([int(step), round(float(loss), 6)])
        if self.best_loss is None or loss < self.best_loss:
            self.best_loss, self.best_step, self._since_best = float(loss), int(step), 0
            self._state = {n: p.detach().to("cpu", copy=True) for n, p in model.named_parameters() if p.requires_grad}
        else:
            self._since_best += 1
        if self.events:
            self.events.emit("eval", step=int(step), eval_loss=float(loss), best_step=self.best_step,
                             best_eval_loss=self.best_loss)
        stop = self.patience is not None and self.patience > 0 and self._since_best >= self.patience
        if stop and self.stopped_early_at is None:
            self.stopped_early_at = int(step)
        return stop

    @torch.no_grad()
    def finish(self, model, final_step: int) -> dict:
        """Load the best weights back into `model` (when the last ones are not the best) and summarise."""
        self.finished = True
        if self._state is not None and self.best_step != final_step:
            params = dict(model.named_parameters())
            for name, value in self._state.items():
                params[name].copy_(value.to(params[name].device, params[name].dtype))
            self.restored = True
        self._state = None
        summary = {"eval_rows": self.eval_rows, "eval_steps": self.eval_steps, "patience": self.patience,
                   "evaluations": self.evaluations, "best_step": self.best_step,
                   # rounded like `evaluations`, so the report's best value is one of its evaluations
                   "best_eval_loss": None if self.best_loss is None else round(float(self.best_loss), 6),
                   "final_step": int(final_step), "stopped_early": self.stopped_early_at is not None,
                   "stopped_at": self.stopped_early_at, "restored_best": self.restored}
        if self.events:
            self.events.emit("best_checkpoint", **{k: v for k, v in summary.items() if k != "evaluations"})
        return summary


class BestCheckpointCallback(TrainerCallback):
    def __init__(self, best: BestCheckpoint):
        self.best = best

    def on_evaluate(self, args, state, control, metrics=None, model=None, **kwargs):
        if model is not None and self.best.update(model, state.global_step, (metrics or {}).get("eval_loss")):
            control.should_training_stop = True


def best_checkpoint(ctx, eval_rows: int) -> BestCheckpoint:
    c = ctx.cfg.get("checkpoints") or {}
    return BestCheckpoint(c.get("patience"), eval_rows, int(c.get("eval_steps") or 50), ctx.events)


def train_keeping_best(trainer: Trainer, best: BestCheckpoint | None) -> dict | None:
    """trainer.train(), then (with an evaluation set) one last evaluation and the best weights back in the model."""
    trainer.train()
    if best is None:
        return None
    step = trainer.state.global_step
    if not (best.evaluations and best.evaluations[-1][0] == step):  # the final weights, unless just evaluated
        best.update(trainer.model, step, trainer.evaluate().get("eval_loss"))  # (the callback dedupes the step)
    return best.finish(trainer.model, step)


def head_pos_weight(targets: np.ndarray, cap: float = 50.0) -> torch.Tensor:
    """Per-head neg/pos ratio for BCE (class imbalance, FR-ML-04)."""
    pos = targets.sum(0)
    return torch.tensor(np.clip((len(targets) - pos) / np.maximum(pos, 1), 1.0, cap), dtype=torch.float32)


def _heads(bce: torch.Tensor, reason_weight: float) -> torch.Tensor:
    return (bce[:, 0] + reason_weight * bce[:, 1:].mean(1)).mean()


class MultiHeadTrainer(Trainer):
    """Fraud head + 8 reason-code heads with weighted BCE. When the batch carries `teacher_logits`,
    the loss blends in knowledge distillation: alpha * hard-label loss + (1 - alpha) * soft-target loss."""

    def __init__(self, *args, pos_weight: torch.Tensor, reason_weight: float,
                 alpha: float = 1.0, temperature: float = 1.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.pos_weight, self.reason_weight = pos_weight, reason_weight
        self.alpha, self.temperature = alpha, temperature

    def compute_loss(self, model, inputs, return_outputs=False, **kwargs):
        labels = inputs.pop("labels").float()
        teacher = inputs.pop("teacher_logits", None)
        outputs = model(**inputs)
        logits = outputs.logits.float()
        hard = F.binary_cross_entropy_with_logits(logits, labels, pos_weight=self.pos_weight.to(logits.device), reduction="none")
        loss = _heads(hard, self.reason_weight)
        if teacher is not None:
            t = self.temperature
            soft = F.binary_cross_entropy_with_logits(logits / t, torch.sigmoid(teacher.float() / t), reduction="none") * t * t
            loss = self.alpha * loss + (1 - self.alpha) * _heads(soft, self.reason_weight)
        return (loss, outputs) if return_outputs else loss


def train_scorer(ctx, stage: str, base: str, tok, rows: list[dict], c, *, method: str = "lora", lora: dict | None = None,
                 teacher_logits: np.ndarray | None = None, alpha: float = 1.0, temperature: float = 1.0,
                 keep_best: bool = True):
    """Fine-tune `base` with LoRA + fraud/reason heads on pre-fitted `rows` -> (model, checkpoint summary or None).
    Passing `teacher_logits` turns on knowledge distillation (stage 6). `keep_best`: hold out checkpoints.eval_fraction
    of the rows and finish on the best checkpoint (off for the pilot's fixed-budget comparison)."""
    train_idx, eval_idx = ctx.checkpoint_split(list(range(len(rows)))) if keep_best else (list(range(len(rows))), [])

    def dataset(idx):
        extra = {"teacher_logits": teacher_logits[idx].tolist()} if teacher_logits is not None else None
        return D.build_scorer_dataset([rows[i] for i in idx], tok, ctx.cfg.max_length, extra=extra)

    ds, eval_ds = dataset(train_idx), (dataset(eval_idx) if eval_idx else None)
    model = load_model(base, "scorer", quant_for(method), num_labels=D.NUM_HEADS, pad_token_id=tok.pad_token_id)
    model = add_lora(model, "scorer", method, lora or ctx.cfg.lora, c.get("gradient_checkpointing", True))
    best = best_checkpoint(ctx, len(eval_idx)) if eval_ds is not None else None
    trainer = MultiHeadTrainer(
        model=model, args=training_args(ctx, stage, c, causal=False, evaluate=best is not None), train_dataset=ds,
        eval_dataset=eval_ds, data_collator=DataCollatorWithPadding(tok, pad_to_multiple_of=8),
        pos_weight=head_pos_weight(np.array(ds["labels"])), reason_weight=ctx.cfg.sft_scorer.reason_weight,
        alpha=alpha, temperature=temperature,
        callbacks=[ctx.events.trainer_callback()] + ([BestCheckpointCallback(best)] if best else []),
    )
    summary = train_keeping_best(trainer, best)
    del trainer  # drop optimizer state and cached activations before the model is used for scoring
    free_gpu()
    return model, summary
