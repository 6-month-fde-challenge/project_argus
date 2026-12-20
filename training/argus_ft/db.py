"""Joined views over the table snapshots (data/db/*.parquet, built from argus_sample_data by argus_ft.dataset)."""
from __future__ import annotations

import pandas as pd

from .dataset import fetch_tables

AGE_BANDS = [(0, 25, "<25"), (25, 35, "25-34"), (35, 50, "35-49"), (50, 200, "50+")]


def age_band(age) -> str:
    if pd.isna(age):
        return "unknown"
    return next(label for lo, hi, label in AGE_BANDS if lo <= age < hi)


def transaction_facts(db_dir: str) -> pd.DataFrame:
    """One row per transaction: label, split, amount, time, customer age band and region."""
    p = fetch_tables(db_dir)
    tx, labels = pd.read_parquet(p["transactions"]), pd.read_parquet(p["labels"])
    # each column from one table only (no customer_age_x / split_y): the label and split from `labels`, the age as
    # recorded on the transaction (at that attempt), the region from `customers`
    tx = tx.drop(columns=[c for c in labels.columns if c != "transaction_id" and c in tx.columns])
    tx = tx.merge(labels, on="transaction_id")
    customers = pd.read_parquet(p["customers"])
    customers = customers[[c for c in customers.columns if c == "customer_id" or c not in tx.columns]]
    tx = tx.merge(customers, on="customer_id", how="left")
    tx["age_band"] = tx.customer_age.map(age_band)
    tx["region"] = tx.region.fillna("unknown")
    return tx.set_index("transaction_id")
