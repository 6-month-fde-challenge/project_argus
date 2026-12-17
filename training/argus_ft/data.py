"""Load the ARGUS training files and turn them into tokenised datasets.

  scorer    training/sft/{train,validation,holdout} -> fraud_label + 8 reason codes (classification heads)
  explainer gold rows (redacted by the `redact` stage) -> JSON {reason_codes, explanation}
  dpo       preference pairs (redacted) -> chosen / rejected JSON answers
  cpt       domain documents (redacted and de-duplicated) -> raw text, packed into fixed blocks

The labels and targets come from these files; every prompt is rebuilt by the `features` stage (event replay through
argus_features, the same serialiser live scoring uses) and substituted by transaction id (context.Ctx).
fmt-v2 is derived from fmt-v1 exactly (argus_features.serialise.to_format), so the pilot compares both formats on the
same rows (FR-FE-07).
"""
from __future__ import annotations

import gzip
import json
import random
from pathlib import Path

from datasets import Dataset
from jinja2 import TemplateError

from argus_features.serialise import NO_HISTORY, PROMPT_FORMATS, fit_prompt, to_format  # noqa: F401 (re-exported)

REASON_CODES = [
    "R01_NEW_DEVICE", "R02_GEO_MISMATCH", "R03_ODD_HOUR", "R04_FAILED_ATTEMPTS",
    "R05_AMOUNT_SPIKE", "R06_NEW_ACCOUNT", "R07_VELOCITY", "R08_HIGH_RISK_MCC",
]
NUM_HEADS = 1 + len(REASON_CODES)  # head 0 = fraud, heads 1..8 = reason codes
SYSTEM_PROMPT = (
    "You are ARGUS-LM, VKPayments' fraud analyst model. Read the transaction context and reply with JSON only: "
    '{"reason_codes": [...], "explanation": "..."}. Cite only facts present in the input.'
)


def read_jsonl_gz(folder: Path) -> list[dict]:
    files = sorted(Path(folder).glob("*.jsonl.gz"))
    if not files:
        raise FileNotFoundError(f"No .jsonl.gz files in {folder} - run `python -m argus_ft.supabase_data` first")
    rows = []
    for f in files:
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            rows.extend(json.loads(line) for line in fh if line.strip())
    return rows


# ---------------------------------------------------------------- prompt length

def fit_prompts(tokenizer, prompts: list[str], max_tokens: int) -> list[str]:
    """Drop the oldest [HIST] entries until each prompt fits (FR-FE-05); one batched tokenizer call for the common
    case where it already fits."""
    lengths = [len(ids) for ids in tokenizer(prompts, add_special_tokens=False)["input_ids"]]
    count = lambda text: len(tokenizer(text, add_special_tokens=False)["input_ids"])  # noqa: E731
    return [p if n <= max_tokens else fit_prompt(p, count, max_tokens) for p, n in zip(prompts, lengths)]


# ---------------------------------------------------------------- row selection

def label_mature(row: dict) -> bool:
    """Was the row's label already known when the next split starts (`eligible_at_next_split_start`)? Labels mature
    60 days after the transaction, so a strict backtest must not train on the others. Rows without the flag count."""
    return bool(row.get("eligible_at_next_split_start", True))


def mature_labels_only(rows: list[dict]) -> list[dict]:
    return [r for r in rows if label_mature(r)]


def downsample_negatives(rows: list[dict], neg_per_pos: int, seed: int) -> list[dict]:
    """Keep every fraud row and neg_per_pos genuine rows per fraud (FR-ML-04); 0 keeps everything."""
    if neg_per_pos <= 0:
        return rows
    pos = [r for r in rows if r["fraud_label"] == 1]
    neg = [r for r in rows if r["fraud_label"] == 0]
    out = pos + random.Random(seed).sample(neg, min(len(neg), neg_per_pos * len(pos)))
    random.Random(seed).shuffle(out)
    return out


# ---------------------------------------------------------------- scorer (classification heads)

def load_sft(data_dir: str, split: str) -> list[dict]:
    return read_jsonl_gz(Path(data_dir) / "training" / "sft" / split)


def head_targets(row: dict) -> list[float]:
    codes = set(row["reason_targets"] or [])
    return [float(row["fraud_label"])] + [float(c in codes) for c in REASON_CODES]


def build_scorer_dataset(rows: list[dict], tokenizer, max_length: int, extra: dict[str, list] | None = None) -> Dataset:
    """rows must carry a pre-fitted `prompt`; `extra` adds columns such as teacher_logits for distillation."""
    enc = tokenizer([r["prompt"] for r in rows], truncation=True, max_length=max_length)
    cols = {"input_ids": enc["input_ids"], "attention_mask": enc["attention_mask"], "labels": [head_targets(r) for r in rows]}
    return Dataset.from_dict({**cols, **(extra or {})})


# ---------------------------------------------------------------- explainer / DPO (chat format)

def _messages(prompt: str, system: bool = True) -> list[dict]:
    if system:
        return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]
    return [{"role": "user", "content": f"{SYSTEM_PROMPT}\n\n{prompt}"}]  # template without a system role


def _render(tokenizer, messages_for, **kw) -> str:
    try:
        return tokenizer.apply_chat_template(messages_for(True), tokenize=False, **kw)
    except TemplateError:
        return tokenizer.apply_chat_template(messages_for(False), tokenize=False, **kw)


def chat_prefix(tokenizer, prompt: str) -> str:
    """Everything up to where the assistant's answer starts."""
    return _render(tokenizer, lambda s: _messages(prompt, s), add_generation_prompt=True)


def answer_suffix(tokenizer, prompt: str, answer: str) -> str:
    """The answer exactly as the chat template ends an assistant turn (end-of-turn token included)."""
    prefix = chat_prefix(tokenizer, prompt)
    full = _render(tokenizer, lambda s: _messages(prompt, s) + [{"role": "assistant", "content": answer}])
    return full[len(prefix):] if full.startswith(prefix) else answer + tokenizer.eos_token


def answer_codes(obj) -> list[str] | None:
    """`reason_codes` of a parsed answer if it is a list of strings, else None (models can emit anything)."""
    codes = obj.get("reason_codes") if isinstance(obj, dict) else None
    return codes if isinstance(codes, list) and all(isinstance(c, str) for c in codes) else None


def target_to_json(target: dict) -> str:
    return json.dumps({"reason_codes": target["reason_codes"], "explanation": target["explanation"]}, ensure_ascii=False)


def encode_prompt_answer(tokenizer, prompt: str, answer: str, max_length: int) -> dict:
    """Prompt tokens are masked with -100 so loss / log-probs cover only the answer."""
    prefix_ids = tokenizer(chat_prefix(tokenizer, prompt), add_special_tokens=False)["input_ids"]
    answer_ids = tokenizer(answer_suffix(tokenizer, prompt, answer), add_special_tokens=False)["input_ids"]
    input_ids = (prefix_ids + answer_ids)[:max_length]
    labels = ([-100] * len(prefix_ids) + answer_ids)[:max_length]
    return {"input_ids": input_ids, "attention_mask": [1] * len(input_ids), "labels": labels}


def split_latest(rows: list[dict], n_latest: int) -> tuple[list[dict], list[dict]]:
    """Time-ordered (transaction ids are time-ordered): the latest `n_latest` rows are held out."""
    rows = sorted(rows, key=lambda r: r["transaction_id"])
    if n_latest <= 0:                       # rows[:-0] would be empty: nothing held out means everything is training
        return rows, []
    return rows[:-n_latest], rows[-n_latest:]


def build_explainer_dataset(rows: list[dict], tokenizer, max_length: int, answer_key: str = "target") -> Dataset:
    """`answer_key` = "target" (gold answers) or a key holding teacher answers (explainer distillation)."""
    def answer(r):
        a = r[answer_key]
        return a if isinstance(a, str) else target_to_json(a)
    return Dataset.from_list([encode_prompt_answer(tokenizer, r["prompt"], answer(r), max_length) for r in rows])


def holdout_fraction(rows: list, fraction: float, seed: int) -> tuple[list, list]:
    """(train, eval): a seeded random `fraction` of `rows` (at least 1 row when fraction > 0) held out for the
    in-training evaluation that picks the best checkpoint (stages/common.py)."""
    if not fraction or len(rows) < 2:
        return list(rows), []
    n_eval = min(len(rows) - 1, max(1, round(len(rows) * fraction)))
    order = list(range(len(rows)))
    random.Random(seed).shuffle(order)
    held = set(order[:n_eval])
    return [r for i, r in enumerate(rows) if i not in held], [r for i, r in enumerate(rows) if i in held]


# ---------------------------------------------------------------- CPT

def build_cpt_dataset(docs: list[dict], tokenizer, max_docs: int, block_size: int, seed: int,
                      eval_fraction: float = 0.05) -> tuple[Dataset, Dataset]:
    """Concatenate documents (eos-separated) and cut into fixed blocks; the last `eval_fraction` of the blocks (at
    least one) are held out for perplexity and the best-checkpoint evaluation."""
    docs = random.Random(seed).sample(docs, min(max_docs, len(docs)))
    ids = []
    for ids_doc in tokenizer([d["text"] for d in docs], add_special_tokens=False)["input_ids"]:
        ids += ids_doc + [tokenizer.eos_token_id]
    blocks = [ids[i : i + block_size] for i in range(0, len(ids) - block_size + 1, block_size)]
    if len(blocks) < 2:
        raise ValueError(f"{len(blocks)} CPT block(s) of {block_size} tokens: too little text (raise cpt.max_docs)")
    n_eval = min(len(blocks) - 1, max(1, round(len(blocks) * (eval_fraction or 0.05))))
    to_ds = lambda bs: Dataset.from_dict({"input_ids": bs, "attention_mask": [[1] * block_size for _ in bs]})
    return to_ds(blocks[:-n_eval]), to_ds(blocks[-n_eval:])
