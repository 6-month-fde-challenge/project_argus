"""Stage 0b - Point-in-time features and prompts by event replay (LLD 5.4 step 4; FR-FE-01, FR-FE-02, FE-01..FE-10).

Every attempt in the `transactions` table is replayed in (transaction_time, transaction_id) order through the
argus_features library - the same State / compute_features / build_prompt calls the scoring API makes live - with each
payment outcome applied from the moment it is known. FE-08 uses the merchant-category encoder fitted on TRAINING
labels only, as it stood at the start of the transaction's month, frozen at the start of validation.

Answer key (training/serving parity): the replayed features are compared with the dataset's own `features` table (and
the look-ups of the `transactions` table), and the replayed fmt-v1 prompts with the SFT files' prompts, byte for byte.
More mismatching rows than `features.answer_key.max_mismatch_rate` fails the run: a model trained on features the
service cannot reproduce would be scored on different inputs in production.

Outputs (read by every later stage):
  features/features.parquet   transaction_id, split, every compute_features key, mcc_as_of, mcc_labels
  features/prompts.parquet    transaction_id, prompt (fmt-v1), prompt_sha256
  features/feature_refs.json  feature version, encoder freeze time, the frozen FE-08 rate table the service loads
"""
from __future__ import annotations

import json
import math
from collections import Counter

import pandas as pd

from argus_features import FEATURE_VERSION, MODEL_FEATURES, PROMPT_FORMATS, Outcome, Txn, prompt_hash, replay
from argus_features.compute import (AMOUNT_SPIKE_RATIO, GEO_MISMATCH_KM, HIGH_RISK_MCC, LOOKUPS, NEW_ACCOUNT_DAYS,
                                    NIGHT_END_HOUR, RECENT_FAILURES, VELOCITY_1H)
from argus_features.encoding import (PRIOR_COUNT, PRIOR_FRAUD, Label, MccEncoder, encoder_as_of, month_start_ms,
                                     unseen_rate)
from argus_features.schema import ms_to_datetime, to_ms
from argus_features.state import HISTORY_MAX

from .. import data as D
from ..supabase_data import fetch_tables

SPLITS = ("train", "validation", "holdout")
EXAMPLES = 5  # mismatch examples kept per column in the report


def _missing(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v)) or v is pd.NA


def _plain(v):
    """JSON-safe example value (numpy scalars -> Python, missing -> None)."""
    if _missing(v):
        return None
    return v.item() if hasattr(v, "item") else v


def same_value(got, want, tol: float) -> bool:
    """Answer-key equality: None == NaN, booleans (also 'True'/'False' text) by truth, numbers within `tol`."""
    if _missing(got) or _missing(want):
        return _missing(got) and _missing(want)
    if isinstance(want, str) and want in ("True", "False", "true", "false"):
        want = want.lower() == "true"
    if isinstance(got, bool) or isinstance(want, bool):
        return bool(got) == bool(want)
    try:
        return abs(float(got) - float(want)) <= tol
    except (TypeError, ValueError):
        return str(got) == str(want)


def compare(replayed: dict[str, dict], expected: dict[str, dict], columns: list[str], tol: float) -> dict:
    """Per-column mismatch counts and examples, and the number of rows with any mismatch."""
    counts, examples, bad_rows, missing = Counter(), {}, 0, []
    for tid, want in expected.items():
        got = replayed.get(tid)
        if got is None:
            missing.append(tid)
            continue
        row_bad = False
        for c in columns:
            if not same_value(got.get(c), want.get(c), tol):
                counts[c] += 1
                row_bad = True
                ex = examples.setdefault(c, [])
                if len(ex) < EXAMPLES:
                    ex.append({"transaction_id": tid, "replayed": _plain(got.get(c)), "dataset": _plain(want.get(c))})
        bad_rows += row_bad
    return {"rows": len(expected), "rows_mismatched": bad_rows + len(missing), "not_replayed": len(missing),
            "by_column": dict(counts), "examples": examples}


def load_events(db_dir: str) -> tuple[list[Txn], list[Outcome], pd.DataFrame, pd.DataFrame]:
    """(transactions, outcomes, labels joined with merchant category, the transactions table) from the snapshots."""
    p = fetch_tables(db_dir)
    tx = pd.read_parquet(p["transactions"])
    txns = [Txn.from_record(r) for r in tx.to_dict("records")]
    customer = {t.transaction_id: t.customer_id for t in txns}
    out = pd.read_parquet(p["payment_outcomes"])
    outcomes = [Outcome(str(r.transaction_id), customer[str(r.transaction_id)], to_ms(r.outcome_time), str(r.status))
                for r in out.itertuples() if str(r.transaction_id) in customer]
    labels = pd.read_parquet(p["labels"]).merge(tx[["transaction_id", "merchant_category"]], on="transaction_id")
    return txns, outcomes, labels, tx


def fit_encoder(labels: pd.DataFrame, txns: list[Txn]) -> tuple[MccEncoder, int]:
    """FE-08 encoder on training labels + the freeze time: the start of the IST month of the first validation attempt."""
    train = labels[labels.split == "train"]
    enc = MccEncoder([Label(str(r.merchant_category), bool(r.fraud_label), to_ms(r.label_available_at))
                      for r in train.itertuples()])
    validation = set(labels.loc[labels.split == "validation", "transaction_id"])
    first_val = min((t.ts_ms for t in txns if t.transaction_id in validation), default=None)
    if first_val is None:
        raise RuntimeError("no validation transactions: cannot freeze the FE-08 encoder")
    return enc, month_start_ms(first_val)


def feature_refs(enc: MccEncoder, freeze_ms: int, categories: list[str]) -> dict:
    """What the scoring service needs to compute the same features live (features/feature_refs.json)."""
    return {
        "feature_version": FEATURE_VERSION,
        "model_features": MODEL_FEATURES,
        "lookups": LOOKUPS,
        "prompt_formats": list(PROMPT_FORMATS),
        "history_max": HISTORY_MAX,
        "mcc_encoder": {
            "frozen_at": ms_to_datetime(freeze_ms).isoformat().replace("+00:00", "Z"),
            "prior_fraud": PRIOR_FRAUD, "prior_count": PRIOR_COUNT, "unseen_rate": unseen_rate(),
            "rates": {m: {"rate": r, "labels": n} for m, (r, n) in sorted(enc.table(freeze_ms, categories).items())},
        },
        "thresholds": {"night_end_hour_ist": NIGHT_END_HOUR, "recent_failures": RECENT_FAILURES,
                       "new_account_days": NEW_ACCOUNT_DAYS, "geo_mismatch_km": GEO_MISMATCH_KM,
                       "amount_spike_ratio": AMOUNT_SPIKE_RATIO, "velocity_1h": VELOCITY_1H,
                       "high_risk_mcc": sorted(HIGH_RISK_MCC)},
    }


def run(ctx) -> dict:
    cfg = ctx.cfg
    key = (cfg.get("features") or {}).get("answer_key") or {}
    tol, max_rate = float(key.get("float_abs_tol", 1e-6)), float(key.get("max_mismatch_rate", 0.0))

    txns, outcomes, labels, tx = load_events(cfg.db_dir)
    enc, freeze_ms = fit_encoder(labels, txns)
    split = dict(zip(labels.transaction_id.astype(str), labels.split))
    mcc_as_of: dict[str, int] = {}
    mcc_labels: dict[str, int] = {}

    def mcc_rate(t: Txn) -> float:
        as_of = encoder_as_of(t.ts_ms, freeze_ms)
        rate, n = enc.rate(t.merchant_category, as_of)
        mcc_as_of[t.transaction_id], mcc_labels[t.transaction_id] = as_of, n
        return rate

    progress = ctx.events.progress("replay")
    feats: dict[str, dict] = {}
    prompts: dict[str, str] = {}
    degraded = 0
    for i, rp in enumerate(replay(txns, outcomes, mcc_rate), 1):
        feats[rp.txn.transaction_id] = rp.features
        prompts[rp.txn.transaction_id] = rp.prompt
        degraded += rp.snapshot.degraded
        progress(i, len(txns))

    # ---- outputs
    ids = sorted(feats)
    table = pd.DataFrame([{"transaction_id": t, "split": split.get(t), **feats[t],
                           "mcc_as_of": ms_to_datetime(mcc_as_of[t]).isoformat(), "mcc_labels": mcc_labels[t]}
                          for t in ids])
    table.to_parquet(ctx.path("features", "features.parquet"), index=False)
    pd.DataFrame({"transaction_id": ids, "prompt": [prompts[t] for t in ids],
                  "prompt_sha256": [prompt_hash(prompts[t]) for t in ids]}
                 ).to_parquet(ctx.path("features", "prompts.parquet"), index=False)
    categories = sorted(tx.merchant_category.astype(str).unique())
    ctx.save_json("features/feature_refs.json", feature_refs(enc, freeze_ms, categories))

    # ---- answer key: the dataset's features table + transaction look-ups, and the SFT prompts
    p = fetch_tables(cfg.db_dir)
    expected_df = pd.read_parquet(p["features"])
    lookups = [c for c in LOOKUPS if c in tx.columns and c not in expected_df.columns]
    expected_df = expected_df.merge(tx[["transaction_id", *lookups]], on="transaction_id", how="left")
    expected_df["transaction_id"] = expected_df.transaction_id.astype(str)
    columns = [c for c in [*MODEL_FEATURES, *LOOKUPS] if c in expected_df.columns]
    expected = {r["transaction_id"]: r for r in expected_df[["transaction_id", *columns]].to_dict("records")}
    feature_check = compare(feats, expected, columns, tol)

    sft_prompts = {r["transaction_id"]: {"prompt": r["prompt"]} for s in SPLITS for r in D.load_sft(cfg.data_dir, s)}
    prompt_check = compare({t: {"prompt": p_} for t, p_ in prompts.items()}, sft_prompts, ["prompt"], 0.0)
    for ex in prompt_check["examples"].get("prompt", []):  # whole prompts are long: keep the start only
        ex["replayed"], ex["dataset"] = (ex["replayed"] or "")[:160], (ex["dataset"] or "")[:160]

    rates = {name: round(chk["rows_mismatched"] / max(chk["rows"], 1), 6)
             for name, chk in (("features", feature_check), ("prompts", prompt_check))}
    passed = all(r <= max_rate for r in rates.values()) and feature_check["rows"] > 0 and prompt_check["rows"] > 0
    result = {
        "feature_version": FEATURE_VERSION,
        "transactions": len(txns), "outcomes": len(outcomes), "degraded_reads": degraded,
        "by_split": dict(Counter(split.get(t) for t in ids)),
        "mcc_encoder_frozen_at": ms_to_datetime(freeze_ms).isoformat(),
        "answer_key": {
            "float_abs_tol": tol, "max_mismatch_rate": max_rate, "mismatch_rate": rates, "passed": passed,
            "columns": columns, "features": feature_check, "prompts": prompt_check,
        },
    }
    ctx.events.emit("metric", name="answer_key_mismatch_rate", value=max(rates.values()))
    if not passed:
        ctx.save_json("features/answer_key_failed.json", result)
        raise RuntimeError(f"feature answer key failed: mismatch rates {rates} > {max_rate} "
                           f"(columns {feature_check['by_column']}); see features/answer_key_failed.json")
    return result
