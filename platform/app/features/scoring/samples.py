"""Sample scoring requests for the playground: the CRD 10.2 worked example plus real validation transactions.

Every sample is stamped with the current time when it is handed out: the API accepts transaction_time only within
+-15 minutes of its clock (LLD 4.1). Time-of-day signals (R03 odd hours) therefore follow the real clock.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

CRD_EXAMPLE = {
    "transaction_id": "TX98231", "customer_id": "C_7f31a9", "transaction_amount": 50000.00,
    "merchant_category": "electronics", "transaction_time": "2025-11-14T03:12:44+05:30", "device_id": "D_44be20",
    "customer_age": 27, "customer_location": {"lat": 18.52, "lon": 73.85, "city": "Pune"},
    "merchant_location": {"lat": 28.61, "lon": 77.20, "city": "Delhi"}, "account_age": 6,
}


def _request(row) -> dict:
    loc = lambda s: json.loads(s) if isinstance(s, str) else None
    return {
        "transaction_id": row.transaction_id, "customer_id": row.customer_id,
        "transaction_amount": round(float(row.transaction_amount), 2), "merchant_category": row.merchant_category,
        "transaction_time": row.transaction_time.isoformat(),
        "device_id": row.device_id if isinstance(row.device_id, str) else None, "customer_age": int(row.customer_age),
        "customer_location": loc(row.customer_location), "merchant_location": loc(row.merchant_location),
        "account_age": int(row.account_age),
        # the API's optional extension: the channel the model saw in training (prompt [TXN] / [HIST], LLD 5.3)
        **({"payment_channel": row.payment_channel}
           if isinstance(getattr(row, "payment_channel", None), str) and row.payment_channel else {}),
    }


def _dataset_files(data_dir: str) -> tuple[tuple[str, float], ...]:
    """The validation parquet files with their modification times: the cache key, so a dataset synced (or replaced)
    after the platform started is picked up, and an empty result before the first sync is never kept."""
    files = sorted(Path(data_dir, "raw", "parquet", "transactions", "validation").glob("*.parquet"))
    return tuple((str(f), f.stat().st_mtime) for f in files)


@lru_cache(maxsize=2)
def _from_dataset(files: tuple[tuple[str, float], ...]) -> list[dict]:
    import pandas as pd
    if not files:
        return []
    df = pd.concat(pd.read_parquet(f) for f, _ in files)
    picks = [("Known fraud (validation)", df[df.fraud_label == 1].head(3)),
             ("Genuine payment (validation)", df[df.fraud_label == 0].head(3)),
             ("Gaming (originally night-time)", df[(df.merchant_category == "gaming") & (df.transaction_time.dt.hour < 2)].head(2))]
    out = []
    for label, rows in picks:
        for i, (_, row) in enumerate(rows.iterrows(), 1):
            out.append({"label": f"{label} #{i}", "request": _request(row),
                        "note": f"fraud_label={int(row.fraud_label)} (ground truth, not sent to the API)"})
    return out


def sample_requests(data_dir: Path) -> list[dict]:
    crd = {"label": "CRD 10.2 worked example (TX98231)", "request": CRD_EXAMPLE,
           "note": "a customer with no history in the feature store: a cold start (history features empty)"}
    invalid = {"label": "Invalid: negative amount", "request": {**CRD_EXAMPLE, "transaction_id": "TX_BAD", "transaction_amount": -5},
               "note": "expect HTTP 400 INVALID_REQUEST (FR-API-02)"}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = copy.deepcopy([crd, *_from_dataset(_dataset_files(str(data_dir))), invalid])  # never mutate the cache
    for sample in out:
        sample["request"]["transaction_time"] = now
    return out
