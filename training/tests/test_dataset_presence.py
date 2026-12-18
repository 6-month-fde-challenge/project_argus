"""A fresh machine has no dataset: training must download it even when started with --no-sync (the UI default)."""
import pandas as pd

from argus_ft.supabase_data import REQUIRED, TABLES, _snapshot_ok, have_dataset


def _snapshot(path, table, drop=()):
    select = TABLES[table][0]
    cols = [c for c in (REQUIRED.get(table, ()) if select == "*" else select.split(",")) if c not in drop]
    pd.DataFrame({c: ["x"] for c in cols}).to_parquet(path, index=False)


def test_have_dataset_needs_the_manifest_and_every_table(tmp_path):
    raw, db = tmp_path / "raw", tmp_path / "db"
    assert not have_dataset(raw, db)                      # fresh machine
    raw.mkdir()
    (raw / "manifest.json").write_text("{}")
    db.mkdir()
    tables = list(TABLES)
    for t in tables[:-1]:
        _snapshot(db / f"{t}.parquet", t)
    assert not have_dataset(raw, db)                      # an interrupted first sync
    _snapshot(db / f"{tables[-1]}.parquet", tables[-1])
    assert have_dataset(raw, db)


def test_a_snapshot_without_the_columns_this_build_needs_is_fetched_again(tmp_path):
    good, old, broken = tmp_path / "good.parquet", tmp_path / "old.parquet", tmp_path / "broken.parquet"
    _snapshot(good, "transactions")
    _snapshot(old, "transactions", drop=("payment_channel",))   # an earlier build fetched fewer columns
    broken.write_bytes(b"x")                                      # truncated / not parquet
    assert _snapshot_ok(good, "transactions")
    assert not _snapshot_ok(old, "transactions")
    assert not _snapshot_ok(broken, "transactions")
    assert not _snapshot_ok(tmp_path / "missing.parquet", "transactions")
