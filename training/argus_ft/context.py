"""Shared state passed to every stage: config, output paths, cached data and saved predictions.

Every stage reads its inputs from and writes its outputs to `outputs/<run_name>/`, so any stage can be
re-run on its own as long as the stages before it have produced their artefacts. Two of them feed every model:

  features/prompts.parquet   the `features` stage: every transaction prompt, rebuilt by event replay through
                             argus_features (the serialiser live scoring uses). Rows from the dataset files keep their
                             labels and targets; their prompt is replaced by this one (FR-FE-02).
  redact/{cpt,gold,dpo}/     the `redact` stage: the free text of every training set after PII redaction (DR-01),
                             the CPT corpus also de-duplicated (DR-03). No stage reads the raw corpora.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import numpy as np
import pandas as pd

from . import data as D
from .config import Config
from .events import EventLog
from .modeling import load_tokenizer


class Ctx:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.run_dir = Path(cfg.output_dir) / cfg.run_name
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.run_dir)  # live progress for the platform UI (stage set by the runner)
        self._sft: dict[str, list[dict]] = {}
        self._tokenizers: dict[str, object] = {}
        self._prompt_cache: dict[tuple, str] = {}  # (tokenizer, format, raw prompt) -> fitted prompt
        self._replayed: dict[str, str] | None = None

    def path(self, *parts: str) -> Path:
        p = self.run_dir.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    # ------------------------------------------------------------ models / tokenizers

    def _pilot_choice(self, key: str, default: str) -> str:
        selected = self.run_dir / "pilot" / "selected.json"
        return json.loads(selected.read_text())[key] if selected.exists() else default

    @property
    def teacher_model(self) -> str:
        """Base model chosen by the pilot (stage 2) if it has run, else `models.teacher` from the config."""
        return self._pilot_choice("teacher", self.cfg.models.teacher)

    @property
    def prompt_format(self) -> str:
        """Prompt format chosen by the pilot (FR-FE-07), else fmt-v1. Used for every later stage."""
        return self._pilot_choice("format", "fmt-v1")

    @property
    def teacher_base(self) -> str:
        """Weights the teacher stages start from: the CPT-merged model (stage 3) if it exists."""
        merged = self.run_dir / "cpt" / "merged"
        return str(merged) if (merged / "config.json").exists() else self.teacher_model

    @property
    def tokenizer(self):
        """Teacher tokenizer: fits prompts for the teacher scorer, explainer and DPO stages."""
        name = self.teacher_model
        if name not in self._tokenizers:
            self._tokenizers[name] = load_tokenizer(name)
        return self._tokenizers[name]

    # ------------------------------------------------------------ data

    @property
    def replayed_prompts(self) -> dict[str, str]:
        """transaction id -> fmt-v1 prompt from the `features` stage (event replay through argus_features)."""
        if self._replayed is None:
            f = self.run_dir / "features" / "prompts.parquet"
            if not f.exists():
                raise FileNotFoundError(f"{f} is missing: run the `features` stage first (it rebuilds every prompt "
                                        "with argus_features, the serialiser live scoring uses)")
            df = pd.read_parquet(f, columns=["transaction_id", "prompt"])
            self._replayed = dict(zip(df.transaction_id, df.prompt))
        return self._replayed

    def with_replayed_prompts(self, rows: list[dict]) -> list[dict]:
        """Copies of `rows` whose prompt is the replayed one (labels and targets unchanged)."""
        prompts = self.replayed_prompts
        missing = [r["transaction_id"] for r in rows if r["transaction_id"] not in prompts]
        if missing:
            raise RuntimeError(f"{len(missing)} rows have no replayed prompt (e.g. {missing[:3]}): run `features` again")
        return [{**r, "prompt": prompts[r["transaction_id"]]} for r in rows]

    def redacted(self, corpus: str) -> list[dict]:
        """The `redact` stage's output for corpus cpt | gold | dpo (PII-redacted; cpt also de-duplicated)."""
        folder = self.run_dir / "redact" / corpus
        if not any(folder.glob("*.jsonl.gz")):
            raise FileNotFoundError(f"{folder} is missing: run the `redact` stage first (DR-01: no training set may "
                                    "contain unredacted free text)")
        return D.read_jsonl_gz(folder)

    def gold(self) -> tuple[list[dict], list[dict]]:
        """Redacted gold explanations with replayed prompts: (train, the latest sft_explainer.val_rows held out)."""
        return D.split_latest(self.with_replayed_prompts(self.redacted("gold")), self.cfg.sft_explainer.val_rows)

    def dpo_pairs(self) -> tuple[list[dict], list[dict]]:
        """Redacted preference pairs with replayed prompts: (train, the latest dpo.eval_pairs held out)."""
        return D.split_latest(self.with_replayed_prompts(self.redacted("dpo")), self.cfg.dpo.eval_pairs)

    def checkpoint_split(self, rows: list, salt: int = 0) -> tuple[list, list]:
        """(train, eval) for a training stage: checkpoints.eval_fraction held out to pick the best checkpoint."""
        c = self.cfg.get("checkpoints") or {}
        return D.holdout_fraction(rows, c.get("eval_fraction") or 0.0, self.cfg.seed + 7919 + salt)

    def sft(self, split: str) -> list[dict]:
        """SFT rows sorted by transaction id (= time), with replayed prompts. Validation can be capped by
        eval.max_rows: a seeded random sample, so the subset still spans the whole validation period (the
        calibration stage splits it by time)."""
        if split not in self._sft:
            rows = self.with_replayed_prompts(D.load_sft(self.cfg.data_dir, split))
            n = self.cfg.eval.get("max_rows")
            if split != "train" and n and n < len(rows):
                rows = random.Random(self.cfg.seed).sample(rows, n)
            self._sft[split] = sorted(rows, key=lambda r: r["transaction_id"])
        return self._sft[split]

    def fitted(self, rows: list[dict], tokenizer=None, fmt: str | None = None) -> list[dict]:
        """Copies of `rows` with the prompt converted to `fmt` (default: the pilot's choice) and trimmed
        (oldest history first) to `max_length` tokens of `tokenizer` (default: the teacher's)."""
        tok, fmt = tokenizer or self.tokenizer, fmt or self.prompt_format
        key = lambda prompt: (tok.name_or_path, fmt, prompt)
        todo = list({r["prompt"] for r in rows if key(r["prompt"]) not in self._prompt_cache})
        if todo:  # everything may already be cached (e.g. the pilot fitted the same rows)
            converted = [D.to_format(p, fmt) for p in todo]
            for raw, fitted in zip(todo, D.fit_prompts(tok, converted, self.cfg.max_length)):
                self._prompt_cache[key(raw)] = fitted
        return [{**r, "prompt": self._prompt_cache[key(r["prompt"])]} for r in rows]

    def scorer_train_rows(self, stage: str) -> list[dict]:
        c = self.cfg[stage]
        rows = self.sft("train")
        if (self.cfg.get("label_maturity") or {}).get("eligible_only"):
            rows = D.mature_labels_only(rows)
        return D.downsample_negatives(rows, c["neg_per_pos"], self.cfg.seed + c.get("seed_offset", 0))

    # ------------------------------------------------------------ artefacts

    def save_preds(self, name: str, ids: list[str], logits: np.ndarray) -> None:
        np.savez(self.path("preds", f"{name}.npz"), ids=np.array(ids), logits=logits)

    def load_preds(self, name: str) -> tuple[np.ndarray, np.ndarray] | None:
        f = self.run_dir / "preds" / f"{name}.npz"
        if not f.exists():
            return None
        z = np.load(f)
        return z["ids"], z["logits"]

    def save_json(self, name: str, obj) -> None:
        self.path(name).write_text(json.dumps(obj, indent=2, ensure_ascii=False))
