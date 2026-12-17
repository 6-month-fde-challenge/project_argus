"""Stage 1 - XGBoost baseline on the engineered features (FR-ML-01): the bar the LLM must beat (OBJ-04).

Reads the point-in-time features the `features` stage rebuilt by event replay (features/features.parquet: the
argus_features values the scoring service computes live, checked against the dataset's `features` table) joined with
the `labels` table, trains on the train split and scores the validation split. In production it also stays warm as
the fallback scorer.

Reason codes (FR-ML-07 for the fallback path): `reason_contributions` ranks the features by their SHAP contribution
to the transaction's log-odds (XGBoost pred_contribs) and maps them to R01..R08.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from xgboost import DMatrix, XGBClassifier

from argus_features import MODEL_FEATURES

from .. import data as D
from ..metrics import ranking
from ..supabase_data import fetch_tables

# FE-01 .. FE-10 plus data-quality flags, in model column order (argus_features.MODEL_FEATURES)
FEATURES = list(MODEL_FEATURES)

# Feature -> the reason code its contribution supports (R01..R08, data.REASON_CODES). Flags without a reason code
# (time of day alone, data-quality flags) still rank but map to no code.
FEATURE_REASON = {
    "is_new_device": "R01_NEW_DEVICE",
    "customer_merchant_distance_km": "R02_GEO_MISMATCH", "is_new_city": "R02_GEO_MISMATCH",
    "has_recent_failures": "R04_FAILED_ATTEMPTS",
    "is_new_account": "R06_NEW_ACCOUNT",
    "amount_to_avg_ratio": "R05_AMOUNT_SPIKE",
    "is_night": "R03_ODD_HOUR", "hour_of_day": "R03_ODD_HOUR",
    "txn_count_last_1h": "R07_VELOCITY", "txn_amount_last_24h_paise": "R07_VELOCITY",
    "distinct_customers_per_device_7d": "R07_VELOCITY",
    "mcc_target_encoded_rate": "R08_HIGH_RISK_MCC",
}


def load_feature_table(ctx) -> pd.DataFrame:
    """The replayed features (features stage) joined with labels and split, in transaction-id order."""
    f = ctx.run_dir / "features" / "features.parquet"
    if not f.exists():
        raise FileNotFoundError(f"{f} is missing: run the `features` stage first")
    labels = pd.read_parquet(fetch_tables(ctx.cfg.db_dir)["labels"])[["transaction_id", "fraud_label"]]
    feats = pd.read_parquet(f, columns=["transaction_id", "split", *FEATURES])
    return feats.merge(labels, on="transaction_id").sort_values("transaction_id").reset_index(drop=True)


def to_matrix(df: pd.DataFrame) -> np.ndarray:
    """Booleans -> 0/1, missing values -> NaN (XGBoost learns a default branch for them)."""
    return np.column_stack([df[c].map(lambda v: np.nan if v is None else float(v)).to_numpy() for c in FEATURES])


def reason_contributions(model: XGBClassifier, x: np.ndarray, top: int = 3, min_contribution: float = 0.0,
                         reason_of: dict[str, str] | None = None) -> list[list[dict]]:
    """Per row: the features that raised the fraud log-odds most (SHAP values, XGBoost pred_contribs), ranked, each
    with its reason code - the fallback scorer's reason codes (FR-ML-07). Only contributions > min_contribution."""
    reason_of = FEATURE_REASON if reason_of is None else reason_of
    booster = model.get_booster()
    kw = {"iteration_range": (0, model.best_iteration + 1)} if getattr(model, "best_iteration", None) is not None else {}
    contribs = booster.predict(DMatrix(x, missing=np.nan), pred_contribs=True, **kw)[:, : len(FEATURES)]  # last = bias
    out = []
    for row in contribs:
        ranked = [(FEATURES[j], float(row[j])) for j in np.argsort(-row) if row[j] > min_contribution][:top]
        out.append([{"feature": f, "contribution": round(v, 6), "reason_code": reason_of.get(f)} for f, v in ranked])
    return out


def reason_codes(ranked: list[dict], flags: dict[str, bool] | None = None) -> list[str]:
    """Distinct reason codes of one row's ranked contributions, strongest first. With `flags`
    (argus_features.reason_flags of the row) a code is kept only when its fact holds (LLD 2.3 guard)."""
    seen: list[str] = []
    for item in ranked:
        code = item.get("reason_code")
        if code and code not in seen and (flags is None or flags.get(code)):
            seen.append(code)
    return seen


def class_weight(n_rows: int, n_fraud: int, mode: str) -> float:
    """scale_pos_weight (FR-ML-04): 'ratio' = genuine / fraud; 'sqrt' = its square root, which ranks as well and
    keeps the raw scores less extreme (the stage-8 calibrator maps them to probabilities either way)."""
    ratio = (n_rows - n_fraud) / max(n_fraud, 1)
    return float(np.sqrt(ratio)) if mode == "sqrt" else ratio


def run(ctx) -> dict:
    c = ctx.cfg.xgboost
    df = load_feature_table(ctx)
    train, val = df[df.split == "train"], df[df.split == "validation"]
    immature = 0
    if (ctx.cfg.get("label_maturity") or {}).get("eligible_only"):  # the same rows the LLM scorers leave out
        not_mature = {r["transaction_id"] for r in ctx.sft("train") if not D.label_mature(r)}
        keep = ~train.transaction_id.isin(not_mature)
        immature, train = int((~keep).sum()), train[keep]
    n_fraud = int(train.fraud_label.sum())
    # Early stopping looks only at the EARLIER half of validation - the rows before the same boundary stage 8 uses
    # (the median id of the validation sample it calibrates on). Every row of the later half, where scorers are
    # judged and thresholds recommended, stays out-of-sample.
    sample_ids = sorted(r["transaction_id"] for r in ctx.sft("validation"))
    stop_on = val[val.transaction_id < sample_ids[len(sample_ids) // 2]]

    model = XGBClassifier(
        n_estimators=c.n_estimators, max_depth=c.max_depth, learning_rate=c.learning_rate,
        subsample=0.8, colsample_bytree=0.8, min_child_weight=c.get("min_child_weight", 1),
        scale_pos_weight=class_weight(len(train), n_fraud, c.get("scale_pos_weight", "ratio")),
        early_stopping_rounds=c.get("early_stopping_rounds") or None,
        tree_method="hist", eval_metric="aucpr", n_jobs=-1, random_state=ctx.cfg.seed,
    )
    fit_kw = {"eval_set": [(to_matrix(stop_on), stop_on.fraud_label.to_numpy())], "verbose": False} \
        if c.get("early_stopping_rounds") else {}
    model.fit(to_matrix(train), train.fraud_label.to_numpy(), **fit_kw)
    model.save_model(ctx.path("xgboost", "model.json"))  # keeps best_iteration: serving predicts with the same trees

    proba = np.clip(model.predict_proba(to_matrix(val))[:, 1], 1e-7, 1 - 1e-7)
    logit = np.log(proba / (1 - proba))  # same log-odds scale as the LLM scorers, for calibration
    ctx.save_preds("xgboost_val", val.transaction_id.tolist(), logit[:, None])

    top = sorted(zip(FEATURES, model.feature_importances_.tolist()), key=lambda kv: -kv[1])[:5]
    # reason codes on the flagged validation rows: how often each code leads (the fallback explanation path)
    flagged = np.argsort(-logit)[: max(1, min(500, len(logit) // 100))]
    lead = pd.Series([(reason_codes(r) or ["none"])[0]
                      for r in reason_contributions(model, to_matrix(val.iloc[flagged]))]).value_counts()
    return {
        "source": "features stage (event replay, argus_features) + labels table",
        "train_rows": len(train), "train_fraud": n_fraud, "dropped_not_mature": immature,
        "trees": model.best_iteration + 1 if fit_kw else c.n_estimators,
        "early_stopping": f"earlier half of validation, patience {c.early_stopping_rounds}" if fit_kw else "off",
        "validation": ranking(logit, val.fraud_label.to_numpy()),
        "top_features": {k: round(v, 3) for k, v in top},
        "reason_codes": {"rows": len(flagged), "method": "pred_contribs (SHAP), top-1 reason code on the highest-scored "
                         "validation rows", "lead_code_counts": {k: int(v) for k, v in lead.items()}},
    }
