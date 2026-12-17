"""Joined views over the table snapshots: every column comes from exactly one table (no pandas _x / _y suffixes)."""
from __future__ import annotations

import pandas as pd

from argus_ft import db, supabase_data


def test_transaction_facts_keeps_one_copy_of_every_column(tmp_path, monkeypatch):
    tx = pd.DataFrame({"transaction_id": ["T1", "T2"], "customer_id": ["C1", "C2"], "customer_age": [24, 61],
                       "split": ["train", "train"], "amount_paise": [100, 200]})
    labels = pd.DataFrame({"transaction_id": ["T1", "T2"], "fraud_label": [1, 0], "split": ["train", "validation"]})
    customers = pd.DataFrame({"customer_id": ["C1", "C2"], "customer_age": [30, 30], "region": ["west", None]})
    paths = {}
    for name, df in (("transactions", tx), ("labels", labels), ("customers", customers)):
        paths[name] = tmp_path / f"{name}.parquet"
        df.to_parquet(paths[name], index=False)
    monkeypatch.setattr(db, "fetch_tables", lambda _d: paths)
    facts = db.transaction_facts(str(tmp_path))
    assert not [c for c in facts.columns if c.endswith(("_x", "_y"))]
    assert facts.loc["T2", "split"] == "validation"                    # the split from `labels`
    assert list(facts.age_band) == ["<25", "50+"]                      # the age recorded on the transaction
    assert list(facts.region) == ["west", "unknown"]
    assert supabase_data.fetch_tables is not db.fetch_tables           # the real one is untouched


def test_holding_out_nothing_keeps_every_row_for_training():
    """rows[:-0] is empty: split_latest(rows, 0) returned no training rows at all."""
    from argus_ft.data import split_latest
    rows = [{"transaction_id": t} for t in ("T3", "T1", "T2")]
    assert split_latest(rows, 0) == (sorted(rows, key=lambda r: r["transaction_id"]), [])
    assert split_latest(rows, 1) == ([{"transaction_id": "T1"}, {"transaction_id": "T2"}], [{"transaction_id": "T3"}])
