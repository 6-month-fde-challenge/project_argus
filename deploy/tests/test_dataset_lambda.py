"""The dataset's database: argus_sample_data/sql/argus_dataset.sql, argus_sample_data/ingest.py's database steps and
the dataset Lambda (deploy/terraform/modules/functions/src/dataset.py) that runs them on AWS.

The Lambda is the real bundle (deploy/dataset_bundle.py: handler, ingest.py, the SQL file, the pinned driver), run by
Floci's Lambda service against Floci's RDS (a real PostgreSQL 17 container) and S3 (CLAUDE.md: AWS is Floci only).
The tests read the database directly with the same driver, from the test container."""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "argus_sample_data"
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(ROOT / "deploy"))
import dataset_bundle  # noqa: E402
import ingest  # noqa: E402

REGION = "ap-south-1"
PASSWORD = "test-password-1"


# ------------------------------------------------------------------ the SQL file and the dataset agree (no AWS)
def test_the_sql_file_has_the_five_sections_ingest_runs():
    assert set(ingest.sections()) == {"create", "lockdown", "checks", "balance", "reset"}


def test_every_table_of_the_sql_file_has_the_csv_columns_of_its_shards_in_order():
    """COPY maps CSV columns by position: the CREATE TABLE order must be the shards' header order."""
    columns, manifest = ingest.table_columns(), ingest.load_manifest()
    assert set(columns) - {"ingest_runs"} == set(ingest.LOAD_ORDER) == {s["table"] for s in manifest["tables"]}
    for table in ingest.LOAD_ORDER:
        shard = next(s for s in manifest["tables"] if s["table"] == table)
        with gzip.open(ingest.DATA / shard["path"], "rt", encoding="utf-8", newline="") as f:
            assert next(csv.reader(f)) == columns[table], table


def test_the_database_checks_are_the_offline_checks():
    """The SQL checks section and ingest.py check enforce the same rules (orphans: the foreign keys in the database)."""
    sql = " ".join(ingest.sections()["checks"])
    offline = set(ingest.quality(ingest.DATA, ingest.load_manifest())) - {"orphan_row"}
    assert offline == {name for name in offline if f"'{name}'" in sql} and sql.count("UNION ALL") == len(offline) - 1


def test_statements_split_at_semicolons_outside_dollar_blocks():
    text = "-- a note\nCREATE TABLE a (x int);\nDO $$\nBEGIN\n  PERFORM 1;\nEND $$;\n\nSELECT 1;\n"
    assert ingest.split_statements(text) == ["CREATE TABLE a (x int)", "DO $$\nBEGIN\n  PERFORM 1;\nEND $$", "SELECT 1"]


def test_a_reset_keeps_the_ingest_log():
    reset = " ".join(ingest.sections()["reset"])
    assert "public.customers" in reset and "ingest_runs" not in reset


def test_the_bundle_holds_the_handler_the_kit_and_the_pinned_driver(tmp_path):
    out = dataset_bundle.build(tmp_path / "b", quiet=True)
    names = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    assert {"dataset.py", "ingest.py", "sql/argus_dataset.sql", "pg8000/__init__.py", "scramp/__init__.py",
            "dateutil/__init__.py", "six.py"} <= names
    pins = dict(dataset_bundle.pins())
    assert pins["pg8000"] in {n.split("/")[0].removeprefix("pg8000-").removesuffix(".dist-info")
                              for n in names if n.startswith("pg8000-")}
    assert not any("__pycache__" in n for n in names)
    assert dataset_bundle.build(out, quiet=True) == out and (out / ".stamp").read_text() == dataset_bundle.stamp()


# ------------------------------------------------------------------ a small dataset in the kit's layout
def _csv(header: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return gzip.compress(buf.getvalue().encode())


def small_dataset(version: str = "9.9.9", label_time: str = "2025-03-02T00:00:00.000+00:00") -> dict[str, bytes]:
    """rel path -> bytes: five tables (a document with a multi-line body and JSON) + manifest.json."""
    cols = ingest.table_columns()
    rows = {
        "customers": [["C1", "2020-01-01T00:00:00.000+00:00", "40", "Pune", "west", "true"]],
        "merchants": [["M1", "Synthetic Merchant 1", "grocery", '{"city":"Pune","lat":18.52}', "true"]],
        "devices": [["D1", "mobile", "true"], ["D2", "web", "true"]],
        "transactions": [["T1", "C1", "M1", "D1", "1000", "10.00", "UPI", "grocery", "2025-01-01T00:00:00.000+00:00",
                          "40", "", '{"city":"Pune"}', "100", "3", "12.50", "0", "train", "true"]],
        "labels": [["T1", "0", "mature_no_fraud", label_time, "train", "true", "true"]],
        "documents": [["DOC1", "guidelines", "A title", "T1", "", "train", "2025-01-02T00:00:00.000+00:00",
                       "# Heading\n\nline two, with a comma and \"quotes\"", "abc", "fam", "true", "synthetic",
                       "corpus/x", "1", '{"provenance":"synthetic"}', "true"]],
    }
    out, tables = {}, []
    for table, body in rows.items():
        rel = f"tables/{table}/all/part-00001.csv.gz"
        out[rel] = _csv(cols[table], body)
        tables.append({"path": rel, "rows": len(body), "table": table, "split": "all"})
    out["manifest.json"] = json.dumps({"dataset_id": "argus-test", "version": version, "tables": tables,
                                       "files": []}).encode()
    return out


def put_dataset(floci, bucket: str, files: dict[str, bytes]) -> None:
    version = json.loads(files["manifest.json"])["version"]
    prefix = f"dataset/{version}/data/"
    for rel, body in files.items():
        floci.put(bucket, prefix + rel, body)
    floci.put(bucket, ingest.CURRENT_KEY, json.dumps({"dataset_id": "argus-test", "version": version,
                                                      "prefix": prefix}).encode())


# ------------------------------------------------------------------ Floci: RDS + the Lambda
@pytest.fixture(scope="module")
def rds():
    """One PostgreSQL 17 instance on Floci's RDS for the module (it starts a container), deleted afterwards."""
    url = os.environ.get("ARGUS_FLOCI_URL", "").rstrip("/")
    if not url:
        pytest.skip("ARGUS_FLOCI_URL is not set (.\\argus.ps1 test starts a test Floci)")
    import boto3
    client = boto3.client("rds", region_name=REGION, endpoint_url=url, aws_access_key_id="test",
                          aws_secret_access_key="test")
    name = f"argus-test-db-{os.getpid()}"
    client.create_db_instance(DBInstanceIdentifier=name, Engine="postgres", EngineVersion="17",
                              DBInstanceClass="db.t4g.micro", AllocatedStorage=20, DBName="mlflow",
                              MasterUsername="mlflow", MasterUserPassword=PASSWORD)
    try:
        for _ in range(180):
            db = client.describe_db_instances(DBInstanceIdentifier=name)["DBInstances"][0]
            if db["DBInstanceStatus"] == "available":
                break
            time.sleep(2)
        else:
            pytest.fail(f"Floci's RDS instance {name} did not become available")
        yield {"host": db["Endpoint"]["Address"], "port": db["Endpoint"]["Port"]}
    finally:
        client.delete_db_instance(DBInstanceIdentifier=name, SkipFinalSnapshot=True)


@pytest.fixture(scope="module")
def bundle_zip(tmp_path_factory) -> bytes:
    out = dataset_bundle.build(tmp_path_factory.mktemp("bundle") / "dataset", quiet=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(out.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(out).as_posix())
    return buf.getvalue()


@pytest.fixture
def stack(floci, rds, bundle_zip):
    """A data bucket and the dataset Lambda as Terraform configures it (modules/functions), loading a database of its own."""
    import boto3
    from botocore.config import Config
    bucket, database = floci.bucket("argus-test-data"), floci.name("argus_test").replace("-", "_")
    lam, name = floci.client("lambda"), floci.name("argus-test-dataset")
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="dataset.handler", Timeout=300, MemorySize=1024,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": bundle_zip},
                        Environment={"Variables": {
                            "DATA_BUCKET": bucket, "DB_HOST": rds["host"], "DB_PORT": str(rds["port"]),
                            "DB_USER": "mlflow", "DB_PASSWORD": PASSWORD, "DB_NAME": database,
                            "DB_ADMIN_DATABASE": "mlflow", "DB_SSLMODE": "require"}})
    floci.on_cleanup(lambda: lam.delete_function(FunctionName=name))
    lam.get_waiter("function_active_v2").wait(FunctionName=name)
    slow = boto3.client("lambda", region_name=REGION, endpoint_url=floci.url,      # a cold start pulls the image
                        config=Config(read_timeout=600, retries={"max_attempts": 0}))

    def invoke(**event) -> dict:
        resp = slow.invoke(FunctionName=name, Payload=json.dumps(event).encode())
        body = json.loads(resp["Payload"].read() or b"{}")
        assert "FunctionError" not in resp, body
        return body

    def sql(query: str) -> list:
        con = ingest.connect(f"postgresql://mlflow:{PASSWORD}@{rds['host']}:{rds['port']}/{database}")
        try:
            return con.run(query)
        finally:
            con.close()

    yield floci, bucket, invoke, sql
    try:
        con = ingest.connect(f"postgresql://mlflow:{PASSWORD}@{rds['host']}:{rds['port']}/mlflow")
        con.run(f'DROP DATABASE IF EXISTS "{database}"')
        con.close()
    except Exception:  # noqa: BLE001 - the instance goes with the module anyway
        pass


def last_run(rep: dict) -> dict:
    return rep["runs"][0]


def test_before_any_dataset_the_lambda_says_so(stack):
    _, bucket, invoke, _ = stack
    rep = invoke(action="report")
    assert rep["ok"] is False and rep["loaded"] is False and f"s3://{bucket}" in rep["error"]


def test_ingest_loads_the_tables_then_keeps_them_then_reloads_on_force(stack):
    floci, bucket, invoke, sql = stack
    put_dataset(floci, bucket, small_dataset())
    assert invoke(action="report")["loaded"] is False                    # the database does not exist yet

    first = invoke(action="ingest")
    assert first["ok"] is True, first
    assert {t["table"]: t["rows"] for t in first["tables"] if t["expected"]} == {
        "customers": 1, "merchants": 1, "devices": 2, "transactions": 1, "labels": 1, "documents": 1}
    assert all(c["violations"] == 0 for c in first["checks"]) and len(first["checks"]) == 6
    assert last_run(first)["status"] == "ok" and last_run(first)["mode"] == "load" and last_run(first)["rows_loaded"] == 7
    assert any(line.startswith("database ") and "created" in line for line in first["log"])
    # values typed as the SQL file says: multi-line text intact, jsonb, NULL for an empty cell, timestamptz, numeric
    body, meta = sql("SELECT content, metadata FROM public.documents")[0]
    assert body == '# Heading\n\nline two, with a comma and "quotes"' and meta == {"provenance": "synthetic"}
    loc, amount, at = sql("SELECT customer_location, transaction_amount, transaction_time FROM public.transactions")[0]
    assert loc is None and str(amount) == "10.00" and at.isoformat() == "2025-01-01T00:00:00+00:00"

    again = invoke(action="ingest")
    assert again["ok"] is True and last_run(again)["rows_loaded"] == 0 and last_run(again)["mode"] == "load"

    forced = invoke(action="ingest", force=True)
    assert forced["ok"] is True and last_run(forced)["mode"] == "reload" and last_run(forced)["rows_loaded"] == 7
    assert [r["status"] for r in forced["runs"]] == ["ok", "ok", "ok"]   # the log survives the reset

    # lockdown: the read-only role reads everything and writes nothing
    assert sql("SELECT has_table_privilege('argus_reader', 'public.labels', 'SELECT'), "
               "has_table_privilege('argus_reader', 'public.labels', 'INSERT')")[0] == [True, False]


def test_a_new_dataset_version_reloads_without_force(stack):
    floci, bucket, invoke, sql = stack
    put_dataset(floci, bucket, small_dataset("9.9.9"))
    assert invoke(action="ingest")["ok"] is True
    put_dataset(floci, bucket, small_dataset("9.9.10"))
    rep = invoke(action="ingest")
    assert rep["ok"] is True and rep["version"] == "9.9.10" and last_run(rep)["mode"] == "reload"
    assert sql("SELECT version FROM public.ingest_runs ORDER BY run_id") == [["9.9.9"], ["9.9.10"]]


def test_a_data_quality_violation_fails_the_ingest_and_is_logged(stack):
    floci, bucket, invoke, _ = stack
    put_dataset(floci, bucket, small_dataset(label_time="2025-03-05T00:00:00.000+00:00"))   # not 60 days later
    rep = invoke(action="ingest")
    assert rep["ok"] is False
    assert {c["check_name"]: c["violations"] for c in rep["checks"]}["label_delay_not_60_days"] == 1
    assert last_run(rep)["status"] == "failed" and "data-quality" in last_run(rep)["message"]


def test_a_shard_with_other_columns_is_refused_and_nothing_of_that_table_is_loaded(stack):
    floci, bucket, invoke, sql = stack
    files = small_dataset()
    files["tables/devices/all/part-00001.csv.gz"] = _csv(["device_id", "is_synthetic", "device_kind"], [["D1", "true", "x"]])
    put_dataset(floci, bucket, files)
    rep = invoke(action="ingest")
    assert rep["ok"] is False and "devices" in rep["error"] and "columns" in rep["error"]
    assert sql("SELECT count(*) FROM public.devices") == [[0]]
    assert sql("SELECT status FROM public.ingest_runs ORDER BY run_id DESC LIMIT 1") == [["failed"]]


def test_an_unknown_action_is_refused(stack):
    _, _, invoke, _ = stack
    assert invoke(action="drop")["ok"] is False
