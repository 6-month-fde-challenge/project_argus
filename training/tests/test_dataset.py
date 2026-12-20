"""argus_ft.dataset: the training data comes from argus_sample_data (no network), exactly as the earlier hosted
database served it."""
from __future__ import annotations

import gzip
import hashlib
import json

import pandas as pd
import pytest

from argus_ft import dataset

# Fingerprints (column names + dtypes + every value) of the five table snapshots as the hosted database's REST API
# returned them on 2026-12-20, before the move to argus_sample_data. The kit build must reproduce them exactly, so the
# move changed no value, type, order or text form the training stages see.
REFERENCE = {
    "features": "9f573b72fddcc7b9af499b01ebf462cbab147d1c4a1f5197cdeff7fc2f47de00",
    "labels": "864c169d8eb6a1bb86c2a3699dbe75a18640481b70b83e97e4ef802d9c7fb3dd",
    "transactions": "8147e8e2e70c95f4949080e8d9b12452e031ee5ac7e396355f432febe7df9889",
    "payment_outcomes": "4547c8f9f703d4e740bfd044745d590c3992497296b7e152dadfc99bf1c1bf6f",
    "customers": "e6e1e070b719d9ffba478ac9a792b19f00a05b1b10281e9ed15e0dd02953dc89",
}


def fingerprint(df: pd.DataFrame) -> str:
    """Column names, dtypes and every value as CSV text. Lines end in \\n on every OS: to_csv's default is the OS line
    ending, which gave Windows and the Linux training image different fingerprints for identical tables."""
    text = repr(list(zip(df.columns, map(str, df.dtypes)))) + df.to_csv(index=False, lineterminator="\n")
    return hashlib.sha256(text.encode()).hexdigest()


def test_the_fingerprint_is_the_same_on_every_os():
    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    assert "\r" not in df.to_csv(index=False, lineterminator="\n")
    assert fingerprint(df) == hashlib.sha256(("[('a', 'int64'), ('b', 'str')]" + "a,b\n1,x\n2,y\n").encode()).hexdigest()


def test_the_kit_builds_the_same_tables_the_hosted_database_served(tmp_path):
    paths = dataset.fetch_tables(tmp_path / "db")
    got = {t: fingerprint(pd.read_parquet(p)) for t, p in paths.items()}
    assert got == REFERENCE


def test_the_training_files_are_copied_unchanged_and_kept_when_current(tmp_path, capsys):
    kit = dataset.kit_dir()
    files = dataset.manifest(kit)["files"]
    dataset.sync(tmp_path / "raw")
    for f in files:
        assert hashlib.sha256((tmp_path / "raw" / f["path"]).read_bytes()).hexdigest() == f["sha256"]
    for name in dataset.TOP_LEVEL:
        assert (tmp_path / "raw" / name).read_bytes() == (kit / name).read_bytes()
    capsys.readouterr()
    dataset.sync(tmp_path / "raw")
    assert f"0 copied, {len(files)} up to date" in capsys.readouterr().out


def _tiny_kit(tmp_path, rows: list[str], files=()):
    kit = tmp_path / "kit"
    shard = kit / "tables" / "customers" / "all" / "part-00001.csv.gz"
    shard.parent.mkdir(parents=True)
    with gzip.open(shard, "wt", encoding="utf-8", newline="") as f:
        f.write("customer_id,created_at,customer_age,home_city,region,is_synthetic\n" + "".join(rows))
    (kit / "manifest.json").write_text(json.dumps({
        "tables": [{"path": "tables/customers/all/part-00001.csv.gz", "rows": len(rows), "table": "customers"}],
        "files": list(files)}), encoding="utf-8")
    return kit


def test_a_damaged_training_file_stops_the_sync(tmp_path):
    kit = _tiny_kit(tmp_path, [], files=[{"path": "training/x.jsonl.gz", "sha256": "0" * 64}])
    (kit / "training").mkdir()
    (kit / "training" / "x.jsonl.gz").write_bytes(b"not what the manifest says")
    with pytest.raises(ValueError, match="does not match the manifest"):
        dataset.sync(tmp_path / "raw", kit=kit)


def test_cells_take_the_schema_types(tmp_path):
    kit = _tiny_kit(tmp_path, ["C2,2020-06-27T18:30:00.000+00:00,60,Jaipur,north,true\n",
                               "C1,2021-01-01T05:30:00.250+05:30,,Pune,west,false\n"])
    df = dataset.read_table(kit, "customers")
    assert list(df.customer_id) == ["C2", "C1"]
    assert list(df.created_at) == ["2020-06-27T18:30:00+00:00", "2021-01-01T00:00:00.25+00:00"]
    assert df.customer_age.iloc[0] == 60 and pd.isna(df.customer_age.iloc[1])     # '' is NULL
    assert df.is_synthetic.tolist() == [True, False]


def test_the_snapshot_keeps_the_selected_columns_in_key_order(tmp_path, monkeypatch):
    kit = _tiny_kit(tmp_path, ["C2,2020-06-27T18:30:00.000+00:00,60,Jaipur,north,true\n",
                               "C1,2021-01-01T00:00:00.000+00:00,30,Pune,west,false\n"])
    monkeypatch.setattr(dataset, "TABLES", {"customers": dataset.TABLES["customers"]})
    paths = dataset.fetch_tables(tmp_path / "db", kit=kit)
    snap = pd.read_parquet(paths["customers"])
    assert list(snap.columns) == ["customer_id", "customer_age", "region"]
    assert list(snap.customer_id) == ["C1", "C2"]


@pytest.mark.parametrize("value, text", [
    ("2025-10-31T18:30:00.000+00:00", "2025-10-31T18:30:00+00:00"),
    ("2024-09-30T18:35:15.602+00:00", "2024-09-30T18:35:15.602+00:00"),
    ("2024-09-30T18:35:15.600+00:00", "2024-09-30T18:35:15.6+00:00"),
    ("2026-01-01T05:30:00+05:30", "2026-01-01T00:00:00+00:00"),
    ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00+00:00"),
])
def test_timestamps_have_one_utc_text_form(value, text):
    assert dataset.utc_text(value) == text


def test_json_cells_are_compact_with_a_stable_key_order():
    assert dataset.json_text('{"city": "Kolkata", "lat": 22.57, "lon": 88.36}') == \
        '{"lat":22.57,"lon":88.36,"city":"Kolkata"}'
    assert dataset.json_text('["R02_GEO_MISMATCH", "R03_ODD_HOUR"]') == '["R02_GEO_MISMATCH","R03_ODD_HOUR"]'
    assert dataset.json_text('{"b": {"zz": 1, "a": 2}}') == '{"b":{"a":2,"zz":1}}'


def test_a_cell_that_does_not_fit_its_type_is_refused():
    with pytest.raises(ValueError):
        dataset.convert("yes", "b")
    with pytest.raises(ValueError):
        dataset.convert("12.5", "i")


def test_a_column_outside_the_schema_is_refused(tmp_path):
    kit = tmp_path / "kit"
    shard = kit / "tables" / "customers" / "all" / "p.csv.gz"
    shard.parent.mkdir(parents=True)
    with gzip.open(shard, "wt", encoding="utf-8") as f:
        f.write("customer_id,surprise\nC1,x\n")
    (kit / "manifest.json").write_text(json.dumps({"tables": [{"path": "tables/customers/all/p.csv.gz",
                                                               "table": "customers", "rows": 1}], "files": []}))
    with pytest.raises(ValueError, match="surprise"):
        dataset.read_table(kit, "customers")


def test_the_kit_folder_can_be_pointed_at(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_DATASET_DIR", str(tmp_path))
    assert dataset.kit_dir() == tmp_path
    with pytest.raises(FileNotFoundError, match="manifest.json missing"):
        dataset.manifest(tmp_path)
