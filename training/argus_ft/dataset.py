"""The ARGUS dataset for training: argus_sample_data/data (in this repository, or unpacked on a training VM from
s3://<data bucket>/dataset/argus-sample-data.tar.gz) -> data/raw (the training files) and data/db (table snapshots).

    python -m argus_ft.dataset [--out data/raw] [--db data/db] [--force]

No network: the kit is a folder of files. data/raw receives the training files unchanged (sha256 checked against the
kit's manifest.json); data/db receives one parquet snapshot per table the pipeline reads, typed by the kit's schema
(timestamps in UTC ISO text, numbers, booleans, JSON columns as compact JSON text). Same as `.\\argus.ps1 sync` and the
UI's Operations -> Prepare the dataset. TR-DATA-01..09 (CRD 7), LLD 5.4 step 1.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

csv.field_size_limit(50_000_000)  # documents carry long Markdown bodies

# The kit's training files that data/raw receives (manifest "files" + the reference documents next to them).
TOP_LEVEL = ("manifest.json", "quality_report.json", "data_dictionary.json", "feature_catalogue.json",
             "rules_config.json", "DATA_CARD.md")

# Column types of the tables the pipeline reads (argus_sample_data/README.md, "Tables"). t = text, i = integer,
# f = numeric / double precision, b = boolean, ts = timestamptz, j = jsonb.
SCHEMA: dict[str, dict[str, str]] = {
    "customers": {"customer_id": "t", "created_at": "ts", "customer_age": "i", "home_city": "t", "region": "t",
                  "is_synthetic": "b"},
    "transactions": {"transaction_id": "t", "customer_id": "t", "merchant_id": "t", "device_id": "t",
                     "amount_paise": "i", "transaction_amount": "f", "payment_channel": "t", "merchant_category": "t",
                     "transaction_time": "ts", "customer_age": "i", "customer_location": "j", "merchant_location": "j",
                     "account_age": "i", "previous_transactions": "i", "average_transaction_value": "f",
                     "failed_transactions": "i", "split": "t", "is_synthetic": "b"},
    "payment_outcomes": {"transaction_id": "t", "outcome_time": "ts", "status": "t", "failure_code": "t",
                         "is_synthetic": "b"},
    "labels": {"transaction_id": "t", "fraud_label": "i", "label_source": "t", "label_available_at": "ts",
               "split": "t", "eligible_at_next_split_start": "b", "is_synthetic": "b"},
    "features": {"transaction_id": "t", "feature_as_of": "ts", "amount_to_avg_ratio": "f", "is_new_device": "b",
                 "customer_merchant_distance_km": "f", "is_new_city": "b", "hour_of_day": "i", "is_night": "b",
                 "has_recent_failures": "b", "is_new_account": "b", "txn_count_last_1h": "i",
                 "txn_amount_last_24h_paise": "i", "distinct_customers_per_device_7d": "i",
                 "combined_risk_flags": "i", "mcc_target_encoded_rate": "f", "mcc_encoding_as_of": "ts",
                 "mcc_encoding_count": "i", "missing_customer_location": "b", "missing_device": "b",
                 "cold_start": "b", "reason_codes": "j", "feature_version": "t"},
}

# table -> (columns, sort key). The answer key (`features`), labels with their maturity times (FE-08 encoder,
# label-maturity filter), every attempt and its outcome (the event replay of argus_features: FE-01..FE-10 and the
# prompts), and customers (age band + region for the fairness report).
TABLES = {
    "features": ("*", "transaction_id"),
    "labels": ("transaction_id,fraud_label,split,label_available_at,eligible_at_next_split_start", "transaction_id"),
    "transactions": ("*", "transaction_id"),
    "payment_outcomes": ("transaction_id,outcome_time,status", "transaction_id"),
    "customers": ("customer_id,customer_age,region", "customer_id"),
}
# Columns a "*" snapshot must have (an earlier build kept `transactions` with four columns only).
REQUIRED = {
    "features": ("transaction_id", "amount_to_avg_ratio", "combined_risk_flags", "mcc_target_encoded_rate"),
    "transactions": ("transaction_id", "customer_id", "device_id", "amount_paise", "transaction_amount",
                     "payment_channel", "merchant_category", "transaction_time", "customer_age", "customer_location",
                     "merchant_location", "account_age", "previous_transactions", "average_transaction_value",
                     "failed_transactions", "split"),
}


def kit_dir() -> Path:
    """The kit's data folder: $ARGUS_DATASET_DIR, else argus_sample_data/data next to the code (a container mounts it
    at /workspace/argus_sample_data, a checkout has it at the repository root)."""
    if os.getenv("ARGUS_DATASET_DIR"):
        return Path(os.environ["ARGUS_DATASET_DIR"])
    here = Path(__file__).resolve()
    for root in (here.parents[1], here.parents[2]):
        if (root / "argus_sample_data" / "data" / "manifest.json").is_file():
            return root / "argus_sample_data" / "data"
    return here.parents[1] / "argus_sample_data" / "data"


def manifest(kit: Path) -> dict:
    path = kit / "manifest.json"
    if not path.is_file():
        raise FileNotFoundError(f"no dataset at {kit} (manifest.json missing): the repository's argus_sample_data/ "
                                "folder, or ARGUS_DATASET_DIR pointing at its data/ folder")
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ values: one canonical text form per type
def utc_text(value: str) -> str:
    """ISO timestamp -> UTC 'YYYY-MM-DDTHH:MM:SS[.ffffff without trailing zeros]+00:00' (the kit writes .000)."""
    ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    ts = (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    frac = f".{ts.microsecond:06d}".rstrip("0") if ts.microsecond else ""
    return ts.strftime("%Y-%m-%dT%H:%M:%S") + frac + "+00:00"


def _ordered(value):
    """JSON objects in one stable key order (shorter keys first, then alphabetical), nested ones too."""
    if isinstance(value, dict):
        return {k: _ordered(value[k]) for k in sorted(value, key=lambda k: (len(k), k))}
    if isinstance(value, list):
        return [_ordered(v) for v in value]
    return value


def json_text(value: str) -> str:
    return json.dumps(_ordered(json.loads(value)), separators=(",", ":"), ensure_ascii=False)


def convert(value: str, kind: str):
    """One CSV cell -> its typed value ('' is NULL)."""
    if value == "":
        return None
    if kind == "i":
        return int(value)
    if kind == "f":
        return float(value)
    if kind == "b":
        if value not in ("true", "false"):
            raise ValueError(f"not a boolean: {value!r}")
        return value == "true"
    if kind == "ts":
        return utc_text(value)
    if kind == "j":
        return json_text(value)
    return value


def read_table(kit: Path, table: str, columns: list[str] | None = None) -> pd.DataFrame:
    """Every shard of a table (manifest order) -> one typed DataFrame (all columns, or the given ones)."""
    types = SCHEMA[table]
    shards = [s["path"] for s in manifest(kit)["tables"] if s["table"] == table]
    if not shards:
        raise FileNotFoundError(f"no shards of table {table} in {kit / 'manifest.json'}")
    rows = []
    for rel in shards:
        with gzip.open(kit / rel, "rt", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            unknown = set(reader.fieldnames or ()) - set(types)
            if unknown:
                raise ValueError(f"{rel}: columns not in the schema: {sorted(unknown)}")
            cols = columns or list(reader.fieldnames)
            rows += [{c: convert(r[c], types[c]) for c in cols} for r in reader]
    return pd.DataFrame(rows, columns=columns or list(types))


# ------------------------------------------------------------------ snapshots (data/db) and training files (data/raw)
def _snapshot_ok(path: Path, table: str) -> bool:
    """A snapshot from an earlier build may lack columns this build needs: then it is built again."""
    try:
        have = set(pq.read_schema(path).names)
    except Exception:  # noqa: BLE001 - missing, truncated or not parquet: build it (again)
        return False
    select = TABLES[table][0]
    need = REQUIRED.get(table, ()) if select == "*" else select.split(",")
    return set(need) <= have


def fetch_tables(out_dir: str | Path = "data/db", kit: Path | None = None) -> dict[str, Path]:
    """Snapshot the tables to parquet once; later runs reuse a snapshot that has the columns this build needs."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for table, (select, order) in TABLES.items():
        path = paths[table] = out_dir / f"{table}.parquet"
        if _snapshot_ok(path, table):
            continue
        kit = kit or kit_dir()
        df = read_table(kit, table, None if select == "*" else select.split(","))
        df = df.sort_values(order, kind="stable").reset_index(drop=True)
        tmp = path.with_suffix(".parquet.tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(path)  # never a half-written snapshot that a later run would trust
        print(f"  table {table}: {len(df)} rows")
    return paths


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sync(out_dir: str | Path = "data/raw", force: bool = False, kit: Path | None = None) -> Path:
    """Copy the kit's training files to out_dir (a file already there with the manifest's sha256 is kept)."""
    out_dir, kit = Path(out_dir), kit or kit_dir()
    files = manifest(kit)["files"]
    copied = kept = 0
    for f in files:
        src, dst = kit / f["path"], out_dir / f["path"]
        if not src.is_file() or _sha256(src) != f["sha256"]:
            raise ValueError(f"the dataset at {kit} is damaged: {f['path']} is missing or does not match the manifest")
        if not force and dst.is_file() and _sha256(dst) == f["sha256"]:
            kept += 1
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        copied += 1
    for name in TOP_LEVEL:
        if (kit / name).is_file() and (force or not (out_dir / name).is_file()
                                       or (out_dir / name).read_bytes() != (kit / name).read_bytes()):
            shutil.copyfile(kit / name, out_dir / name)
            copied += 1
    print(f"dataset {kit} -> {out_dir}: {copied} copied, {kept} up to date")
    return out_dir


def have_dataset(data_dir: str | Path = "data/raw", db_dir: str | Path = "data/db") -> bool:
    """True once a sync has completed here: the manifest and every table snapshot (with the columns this build needs)
    are on disk."""
    return (Path(data_dir) / "manifest.json").is_file() and all(
        _snapshot_ok(Path(db_dir) / f"{t}.parquet", t) for t in TABLES)


def main(argv=None) -> None:
    """python -m argus_ft.dataset: the training files + table snapshots (only changes after the first time)."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/raw")
    ap.add_argument("--db", default="data/db", help="table snapshots folder ('' = skip the tables)")
    ap.add_argument("--force", action="store_true", help="copy and rebuild everything")
    args = ap.parse_args(argv)
    kit = kit_dir()
    sync(args.out, args.force, kit)
    if args.db:
        if args.force:
            for t in TABLES:
                (Path(args.db) / f"{t}.parquet").unlink(missing_ok=True)
        fetch_tables(args.db, kit)


if __name__ == "__main__":
    main()
