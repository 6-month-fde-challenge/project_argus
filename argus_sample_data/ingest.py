"""ARGUS sample data: check the dataset in ./data, put it into S3, and load it into the stack's PostgreSQL database.

Files (run on your machine; S3 through the AWS CLI):
    python argus_sample_data/ingest.py check                     # offline: files, row counts, data-quality rules
    python argus_sample_data/ingest.py pack OUT.tar.gz           # the archive a training VM unpacks
    python argus_sample_data/ingest.py upload --bucket B         # check -> s3://B/dataset/<version>/ + the archive
    python argus_sample_data/ingest.py verify --bucket B         # every file in S3, the size the manifest says

Database (sql/argus_dataset.sql, section by section; run where the database is reachable):
    python argus_sample_data/ingest.py database [--force]        # create -> load -> lockdown -> report (the usual one)
    python argus_sample_data/ingest.py create | load | lockdown | checks | report
    python argus_sample_data/ingest.py reset --yes               # DROP every dataset table (the files stay)
        --database-url postgresql://user:password@host:5432/argus_data   (or DATABASE_URL)
        --source s3://<bucket>                                    (default: the files in ./data)

On AWS nothing here is run by hand: `python deploy/ops.py up | deploy | dataset` (and the GitHub deploy workflow)
runs check + upload + verify into the stack's data bucket, then invokes the dataset Lambda, which runs `database`
inside the VPC against the RDS instance (database argus_data) reading the shards from S3. The AWS console's Dataset
page shows its report and re-ingests. Every step is safe to re-run: `aws s3 sync` skips files already there, `load`
keeps rows already there (ON CONFLICT DO NOTHING), and a new dataset version (or --force) resets the tables first.

S3 layout (the stack's data bucket: private, encrypted at rest, removed with the stack):
    dataset/<version>/data/...              the dataset as it is here: tables/*.csv.gz shards, training/, corpus/,
                                            evaluation/, parquet/, manifest.json and the reference documents
    dataset/argus-sample-data.tar.gz        the same files in one archive: a training VM started from the AWS console
                                            downloads it through a presigned URL (no credentials on the VM)
    dataset/current.json                    which version the database loads (written last by upload)

TR-DATA-01..09 (CRD 7: time splits, label maturity, leakage), NFR-SEC (encrypted at rest, private, in the VPC).
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import ssl
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
SQL_FILE = HERE / "sql" / "argus_dataset.sql"
ARCHIVE_KEY = "dataset/argus-sample-data.tar.gz"  # = Terraform local.dataset_key (the retrain Lambda, the GPU host)
CURRENT_KEY = "dataset/current.json"              # the version the database loads
TOP_LEVEL = ("manifest.json", "quality_report.json", "data_dictionary.json", "feature_catalogue.json",
             "rules_config.json", "DATA_CARD.md")
LABEL_DELAY = timedelta(days=60)

csv.field_size_limit(50_000_000)  # documents carry long Markdown bodies


def load_manifest(data: Path | None = None) -> dict:
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    path = data / "manifest.json"
    if not path.is_file():
        raise SystemExit(f"{path} not found: this folder must hold the dataset (data/manifest.json)")
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def rows(data: Path, manifest: dict, table: str):
    """Every row of a table (dicts of text), shard by shard in manifest order."""
    for shard in manifest["tables"]:
        if shard["table"] == table:
            with gzip.open(data / shard["path"], "rt", encoding="utf-8", newline="") as f:
                yield from csv.DictReader(f)


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ------------------------------------------------------------------ check (offline)
def quality(data: Path, manifest: dict) -> dict[str, int]:
    """The dataset's data-quality rules; every count must be 0."""
    tx = {r["transaction_id"]: r for r in rows(data, manifest, "transactions")}
    created = {r["customer_id"]: ts(r["created_at"]) for r in rows(data, manifest, "customers")}
    v = Counter({k: 0 for k in ("money_mismatch", "label_delay_not_60_days", "feature_from_the_future",
                                "txn_before_account_created", "holdout_doc_in_training_corpus",
                                "dpo_pair_outside_train", "orphan_row")})
    for t in tx.values():
        if Decimal(t["amount_paise"]) != Decimal(t["transaction_amount"]) * 100:
            v["money_mismatch"] += 1
        if t["customer_id"] not in created:
            v["orphan_row"] += 1
        elif ts(t["transaction_time"]) < created[t["customer_id"]]:
            v["txn_before_account_created"] += 1
    for lab in rows(data, manifest, "labels"):
        t = tx.get(lab["transaction_id"])
        if t is None:
            v["orphan_row"] += 1
        elif ts(lab["label_available_at"]) != ts(t["transaction_time"]) + LABEL_DELAY:
            v["label_delay_not_60_days"] += 1
    for f in rows(data, manifest, "features"):
        t = tx.get(f["transaction_id"])
        if t is None:
            v["orphan_row"] += 1
        elif ts(f["feature_as_of"]) != ts(t["transaction_time"]) or ts(f["mcc_encoding_as_of"]) > ts(t["transaction_time"]):
            v["feature_from_the_future"] += 1
    v["holdout_doc_in_training_corpus"] = sum(d["cpt_eligible"] == "true" and d["split"] != "train"
                                              for d in rows(data, manifest, "documents"))
    v["dpo_pair_outside_train"] = sum(p["split"] != "train" for p in rows(data, manifest, "preference_pairs"))
    return dict(v)


def class_balance(data: Path, manifest: dict) -> dict[str, tuple[int, int]]:
    """split -> (rows, fraud) from the labels table (CRD 7.2: about 0.6% fraud)."""
    out: dict[str, list[int]] = {}
    for lab in rows(data, manifest, "labels"):
        n = out.setdefault(lab["split"], [0, 0])
        n[0] += 1
        n[1] += lab["fraud_label"] == "1"
    return {k: (a, b) for k, (a, b) in out.items()}


def check(data: Path | None = None, deep: bool = True) -> list[str]:
    """Problems with the local dataset ([] = complete and clean): every file of the manifest present with its sha256,
    every table shard present with its row count, and (deep) the data-quality rules at 0."""
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    manifest, problems = load_manifest(data), []
    for f in manifest["files"]:
        p = data / f["path"]
        if not p.is_file():
            problems.append(f"missing {f['path']}")
        elif sha256(p) != f["sha256"]:
            problems.append(f"corrupt {f['path']} (sha256 differs from the manifest)")
    for shard in manifest["tables"]:
        p = data / shard["path"]
        if not p.is_file():
            problems.append(f"missing {shard['path']}")
            continue
        with gzip.open(p, "rt", encoding="utf-8", newline="") as fh:
            n = sum(1 for _ in csv.DictReader(fh))
        if n != shard["rows"]:
            problems.append(f"{shard['path']}: {n} rows, the manifest says {shard['rows']}")
    problems += [f"missing {name}" for name in TOP_LEVEL if not (data / name).is_file()]
    if deep and not problems:
        problems += [f"data-quality rule {k}: {n} violations" for k, n in quality(data, manifest).items() if n]
    return problems


def cmd_check(args) -> int:
    data = Path(args.data)
    problems = check(data)
    if problems:
        print("The dataset is not complete or not clean:\n  " + "\n  ".join(problems[:30]))
        return 1
    manifest = load_manifest(data)
    total = sum(s["rows"] for s in manifest["tables"])
    print(f"Dataset {manifest['dataset_id']} v{manifest['version']}: {len(manifest['tables'])} table shards "
          f"({total:,} rows), {len(manifest['files'])} training files: all present, checksums and row counts match, "
          "data-quality rules 0 violations.")
    for split, (n, fraud) in sorted(class_balance(data, manifest).items()):
        print(f"  {split:<11} {n:>7,} rows  {fraud:>4} fraud  {100 * fraud / n:.3f}%")
    return 0


# ------------------------------------------------------------------ pack / upload / verify
def files(data: Path | None = None) -> list[str]:
    """Every file of the dataset (relative to data/), sorted."""
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    manifest = load_manifest(data)
    names = {s["path"] for s in manifest["tables"]} | {f["path"] for f in manifest["files"]} | set(TOP_LEVEL)
    return sorted(n for n in names if (data / n).is_file())


def pack(out: Path, data: Path | None = None) -> Path:
    """data/ -> one .tar.gz (members data/<path>, fixed times: the same dataset always gives the same bytes)."""
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w") as tar:
        for rel in files(data):
            body = (data / rel).read_bytes()
            info = tarfile.TarInfo(f"data/{rel}")
            info.size, info.mtime, info.mode = len(body), 0, 0o644
            tar.addfile(info, io.BytesIO(body))
    return out


def prefix(data: Path | None = None) -> str:
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    return f"dataset/{load_manifest(data)['version']}/data/"


def aws(*args: str, capture: bool = False) -> str:
    done = subprocess.run(["aws", *args], check=True, text=True, capture_output=capture)
    return done.stdout if capture else ""


def listing(bucket: str, key_prefix: str) -> dict[str, int]:
    """key -> size of every object under a prefix."""
    out, token = {}, None
    while True:
        args = ["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", key_prefix, "--output", "json",
                "--no-paginate"] + (["--continuation-token", token] if token else [])
        page = json.loads(aws(*args, capture=True) or "{}")
        out.update({o["Key"]: o["Size"] for o in page.get("Contents", [])})
        token = page.get("NextContinuationToken")
        if not token:
            return out


def verify(bucket: str, data: Path | None = None) -> list[str]:
    """Problems with the dataset in S3 ([] = every file there, with the size it has here, plus the archive)."""
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    have, pre = listing(bucket, "dataset/"), prefix(data)
    problems = []
    for rel in files(data):
        size = (data / rel).stat().st_size
        if have.get(pre + rel) != size:
            problems.append(f"s3://{bucket}/{pre}{rel}: " + ("missing" if pre + rel not in have
                                                             else f"{have[pre + rel]} bytes, {size} expected"))
    for key in (ARCHIVE_KEY, CURRENT_KEY):
        if key not in have:
            problems.append(f"s3://{bucket}/{key}: missing")
    return problems


def upload(bucket: str, data: Path | None = None) -> None:
    """check -> the files under dataset/<version>/data/ and the archive. Refuses an incomplete or unclean dataset."""
    data = DATA if data is None else data  # read at call time (tests and ops.py swap DATA)
    problems = check(data)
    if problems:
        raise SystemExit("not uploaded, the dataset is not complete or not clean:\n  " + "\n  ".join(problems[:30]))
    pre = prefix(data)
    print(f"  dataset -> s3://{bucket}/{pre}")
    aws("s3", "sync", str(data), f"s3://{bucket}/{pre}", "--only-show-errors", "--exclude", "*",
        *[a for rel in files(data) for a in ("--include", rel)])
    with tempfile.TemporaryDirectory() as tmp:
        archive = pack(Path(tmp) / "argus-sample-data.tar.gz", data)
        print(f"  archive ({archive.stat().st_size / 1e6:.1f} MB) -> s3://{bucket}/{ARCHIVE_KEY}")
        aws("s3", "cp", str(archive), f"s3://{bucket}/{ARCHIVE_KEY}", "--only-show-errors")
        manifest = load_manifest(data)
        pointer = Path(tmp) / "current.json"
        pointer.write_text(json.dumps({"dataset_id": manifest["dataset_id"], "version": manifest["version"],
                                       "prefix": prefix(data)}), encoding="utf-8")
        print(f"  current version {manifest['version']} -> s3://{bucket}/{CURRENT_KEY}")
        aws("s3", "cp", str(pointer), f"s3://{bucket}/{CURRENT_KEY}", "--only-show-errors",
            "--content-type", "application/json")


# ------------------------------------------------------------------ database (sql/argus_dataset.sql)
# Parents before children, so every foreign key already exists when a row arrives; the key is what makes a re-run
# keep the rows already there (ON CONFLICT DO NOTHING).
LOAD_ORDER = {"customers": "customer_id", "merchants": "merchant_id", "devices": "device_id",
              "transactions": "transaction_id", "payment_outcomes": "transaction_id", "labels": "transaction_id",
              "features": "transaction_id", "legacy_cases": "legacy_case_id", "documents": "document_id",
              "gold_explanations": "example_id", "preference_pairs": "pair_id", "threshold_sets": "threshold_id",
              "hard_rules": "rule_id", "list_entries": "entry_id"}
LOCK_ID = 7_041_947  # pg_advisory_lock: one ingest at a time (the console and a deploy may both start one)


def split_statements(text: str) -> list[str]:
    """SQL text -> statements: a statement ends with ';' at the end of a line, outside a $$ ... $$ block."""
    out, current, in_block = [], [], False
    for line in text.splitlines():
        if not current and (not line.strip() or line.lstrip().startswith("--")):
            continue
        current.append(line)
        in_block ^= line.count("$$") % 2 == 1
        if not in_block and line.rstrip().endswith(";"):
            out.append("\n".join(current).strip().rstrip(";"))
            current = []
    if current and "\n".join(current).strip():
        out.append("\n".join(current).strip().rstrip(";"))
    return out


def sections(path: Path = SQL_FILE) -> dict[str, list[str]]:
    """The SQL file's sections (`-- @section <name>` lines) -> their statements."""
    out, name, lines = {}, None, []
    for line in path.read_text(encoding="utf-8").splitlines() + ["-- @section _end"]:
        if line.startswith("-- @section "):
            if name:
                out[name] = split_statements("\n".join(lines))
            name, lines = line.split(None, 2)[2].strip(), []
        elif name:
            lines.append(line)
    return out


def table_columns(path: Path = SQL_FILE) -> dict[str, list[str]]:
    """table -> its columns in the order of CREATE TABLE (the CSV shards have the same columns in the same order)."""
    out = {}
    for stmt in sections(path)["create"]:
        if stmt.startswith("CREATE TABLE IF NOT EXISTS public."):
            name = stmt.split("public.", 1)[1].split()[0]
            body = stmt[stmt.index("(") + 1:stmt.rindex(")")]
            out[name] = [ln.split()[0] for ln in body.splitlines()
                         if ln.strip() and not ln.strip().startswith(("CHECK", "--", "PRIMARY", "UNIQUE"))]
    return out


class Source:
    """Where the shards come from: this folder, or the data bucket (the version dataset/current.json names)."""

    def __init__(self, where: str | Path | None = None):
        where = DATA if where is None else where  # read at call time (tests and ops.py swap DATA)
        where = str(where)
        if where.startswith("s3://"):
            import boto3  # in the Lambda runtime; on a laptop only for --source s3://
            self.s3, self.bucket = boto3.client("s3"), where[5:].strip("/").split("/")[0]
            current = json.loads(self.s3.get_object(Bucket=self.bucket, Key=CURRENT_KEY)["Body"].read())
            self.prefix, self.where = current["prefix"], f"s3://{self.bucket}/{current['prefix']}"
            self.manifest = json.loads(self.read("manifest.json"))
        else:
            self.s3, self.data, self.where = None, Path(where), str(Path(where))
            self.manifest = load_manifest(self.data)

    def read(self, rel: str) -> bytes:
        if self.s3:
            return self.s3.get_object(Bucket=self.bucket, Key=self.prefix + rel)["Body"].read()
        return (self.data / rel).read_bytes()

    def shards(self, table: str) -> list[dict]:
        return [s for s in self.manifest["tables"] if s["table"] == table]


def connect(url: str):
    """postgresql://user:password@host:port/database[?sslmode=require|disable] -> a pg8000 connection (autocommit).
    sslmode require (the default; RDS forces SSL): encrypted, the server certificate not verified (as MLflow's)."""
    from pg8000.native import Connection
    u = urlparse(url)
    if u.scheme not in ("postgresql", "postgres") or not u.hostname:
        raise SystemExit("a database URL looks like postgresql://user:password@host:5432/argus_data")
    context = None
    if parse_qs(u.query).get("sslmode", ["require"])[0] != "disable":
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    return Connection(user=unquote(u.username or ""), password=unquote(u.password or ""), host=u.hostname,
                      port=u.port or 5432, database=(u.path or "/").lstrip("/") or "postgres", ssl_context=context,
                      timeout=600, application_name="argus-ingest")


def ensure_database(admin_url: str, name: str) -> bool:
    """CREATE DATABASE <name> through an existing database (the RDS instance's first one) when it is missing."""
    from pg8000.native import identifier
    con = connect(admin_url)
    try:
        if con.run("SELECT 1 FROM pg_database WHERE datname = :n", n=name):
            return False
        con.run(f"CREATE DATABASE {identifier(name)}")
        return True
    finally:
        con.close()


def _plain(value):
    """A database value -> JSON (the report goes to the Lambda's caller and the console)."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def query(con, sql: str) -> list[dict]:
    got = con.run(sql)
    names = [c["name"] for c in con.columns or []]
    return [{k: _plain(v) for k, v in zip(names, row)} for row in got or []]


def run_section(con, name: str, path: Path = SQL_FILE) -> list[dict]:
    """Every statement of one section; the rows of its last statement."""
    rows_out: list[dict] = []
    for stmt in sections(path)[name]:
        rows_out = query(con, stmt)
    return rows_out


def load(con, source: Source, tables=None, log=print) -> int:
    """The CSV shards -> the tables, table by table in LOAD_ORDER: COPY into a temporary table, then INSERT ... ON
    CONFLICT DO NOTHING (rows already there are kept), one transaction per table. Returns the rows added."""
    from pg8000.native import identifier
    columns, added = table_columns(), 0
    for table, key in LOAD_ORDER.items():
        if tables and table not in tables:
            continue
        cols = ", ".join(identifier(c) for c in columns[table])
        con.run("START TRANSACTION")
        try:
            con.run(f"CREATE TEMP TABLE stage (LIKE public.{identifier(table)}) ON COMMIT DROP")
            for shard in source.shards(table):
                body = gzip.decompress(source.read(shard["path"]))
                header = next(csv.reader(io.StringIO(body.split(b"\n", 1)[0].decode("utf-8"))))
                if header != columns[table]:
                    raise SystemExit(f"{shard['path']}: columns {header} differ from the table's {columns[table]}")
                con.run(f"COPY stage ({cols}) FROM STDIN WITH (FORMAT csv, HEADER true)", stream=io.BytesIO(body))
            con.run(f"INSERT INTO public.{identifier(table)} ({cols}) SELECT {cols} FROM stage "
                    f"ON CONFLICT ({identifier(key)}) DO NOTHING")
            n = con.row_count
            con.run("COMMIT")
        except BaseException:
            con.run("ROLLBACK")
            raise
        added += n
        log(f"  {table:<18} {n:>9,} rows added ({sum(s['rows'] for s in source.shards(table)):,} in the dataset)")
    return added


def report(con, manifest: dict) -> dict:
    """The database against the manifest: row counts per table, the data-quality checks, the class balance and the
    ingest log. ok = every table has the manifest's rows and every check is 0."""
    from pg8000.native import identifier
    expected = Counter()
    for shard in manifest["tables"]:
        expected[shard["table"]] += shard["rows"]
    have = {r["table_name"] for r in query(con, "SELECT table_name FROM information_schema.tables "
                                                "WHERE table_schema = 'public'")}
    tables = [{"table": t, "expected": expected[t],
               "rows": query(con, f"SELECT count(*) AS n FROM public.{identifier(t)}")[0]["n"] if t in have else None}
              for t in LOAD_ORDER]
    loaded = all(t["rows"] is not None for t in tables)
    checks = run_section(con, "checks") if loaded else []
    out = {"dataset_id": manifest["dataset_id"], "version": manifest["version"], "tables": tables,
           "checks": checks, "balance": run_section(con, "balance") if loaded else [],
           "runs": query(con, "SELECT run_id, version, source, mode, started_at, finished_at, rows_loaded, status, "
                              "message FROM public.ingest_runs ORDER BY run_id DESC LIMIT 10")
           if "ingest_runs" in have else []}
    out["ok"] = loaded and all(t["rows"] == t["expected"] for t in tables) and all(
        c["violations"] == 0 for c in checks)
    return out


def database(con, source: Source, force: bool = False, log=print) -> dict:
    """The whole database step (what the dataset Lambda runs): create -> (reset when forced or the version changed)
    -> load -> lockdown -> report, recorded in ingest_runs. One at a time (advisory lock)."""
    if not query(con, f"SELECT pg_try_advisory_lock({LOCK_ID}) AS got")[0]["got"]:
        raise SystemExit("another ingest is running on this database: wait for it to finish")
    try:
        man = source.manifest
        run_section(con, "create")
        last = query(con, "SELECT version FROM public.ingest_runs WHERE status = 'ok' ORDER BY run_id DESC LIMIT 1")
        reload = force or bool(last and last[0]["version"] != man["version"])
        if reload:
            log(f"reset: {'forced' if force else 'new version ' + man['version']}: dropping the dataset tables")
            run_section(con, "reset")
            run_section(con, "create")
        run_id = con.run("INSERT INTO public.ingest_runs (dataset_id, version, source, mode) VALUES (:d, :v, :s, :m) "
                         "RETURNING run_id", d=man["dataset_id"], v=man["version"], s=source.where,
                         m="reload" if reload else "load")[0][0]
        log(f"ingest run {run_id}: {man['dataset_id']} v{man['version']} from {source.where}")
        try:
            added = load(con, source, log=log)
            run_section(con, "lockdown")
            out = report(con, man)
        except BaseException as e:
            con.run("UPDATE public.ingest_runs SET status = 'failed', finished_at = now(), message = :m "
                    "WHERE run_id = :r", m=str(e)[:500], r=run_id)
            raise
        con.run("UPDATE public.ingest_runs SET status = :s, finished_at = now(), rows_loaded = :n, message = :m "
                "WHERE run_id = :r", s="ok" if out["ok"] else "failed", n=added, r=run_id,
                m=None if out["ok"] else "the database does not match the manifest, or a data-quality check failed")
        return report(con, man)
    finally:
        query(con, f"SELECT pg_advisory_unlock({LOCK_ID}) AS done")


def print_report(rep: dict) -> None:
    print(f"\n{'table':<20}{'in the dataset':>15}{'in the database':>17}")
    for t in rep["tables"]:
        flag = "OK" if t["rows"] == t["expected"] else "MISMATCH"
        print(f"{t['table']:<20}{t['expected']:>15,}{'-' if t['rows'] is None else format(t['rows'], ','):>17}  {flag}")
    if rep["checks"]:
        print("\ndata-quality checks (violations must be 0):")
        for c in rep["checks"]:
            print(f"  {c['check_name']:<32}{c['violations']:>6}")
    if rep["balance"]:
        print("\nclass balance (labels):")
        for b in rep["balance"]:
            print(f"  {b['split']:<11}{b['rows']:>9,} rows {b['fraud']:>6} fraud  {b['fraud_pct']:.3f}%")
    print(f"\n{rep['dataset_id']} v{rep['version']}: " + ("the database matches the dataset" if rep["ok"]
                                                       else "the database does NOT match the dataset"))


def _url(args) -> str:
    url = args.database_url or os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("no database: --database-url postgresql://user:password@host:5432/argus_data "
                         "(or DATABASE_URL). On AWS: python deploy/ops.py dataset")
    return url


def cmd_db(args) -> int:
    con = connect(_url(args))
    try:
        if args.cmd == "reset":
            if not args.yes:
                raise SystemExit("this drops every dataset table: add --yes if you are sure")
            run_section(con, "reset")
            print("every dataset table dropped (the files and the ingest log stay)")
            return 0
        if args.cmd in ("create", "lockdown"):
            run_section(con, args.cmd)
            print(f"section {args.cmd} of {SQL_FILE.name}: done")
            return 0
        source = Source(args.source)
        if args.cmd == "load":
            load(con, source, args.table)
            return 0
        if args.cmd == "checks":
            for c in run_section(con, "checks"):
                print(f"  {c['check_name']:<32}{c['violations']:>6}")
            return 0
        rep = database(con, source, args.force) if args.cmd == "database" else report(con, source.manifest)
        print_report(rep)
        return 0 if rep["ok"] else 1
    finally:
        con.close()


def cmd_pack(args) -> int:
    out = pack(Path(args.out), Path(args.data))
    print(f"{out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


def cmd_upload(args) -> int:
    upload(args.bucket, Path(args.data))
    return cmd_verify(args)


def cmd_verify(args) -> int:
    problems = verify(args.bucket, Path(args.data))
    if problems:
        print("S3 does not hold the dataset:\n  " + "\n  ".join(problems[:30]))
        return 1
    print(f"s3://{args.bucket}/{prefix(Path(args.data))}: {len(files(Path(args.data)))} files, as in the manifest; "
          f"archive s3://{args.bucket}/{ARCHIVE_KEY} present")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", default=str(DATA), help="the dataset folder (default: data/ next to this script)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="files, row counts, data-quality rules (offline)").set_defaults(fn=cmd_check)
    p = sub.add_parser("pack", help="the archive a training VM unpacks")
    p.add_argument("out")
    p.set_defaults(fn=cmd_pack)
    for name, fn, text in (("upload", cmd_upload, "check -> S3 -> verify"), ("verify", cmd_verify, "S3 = manifest")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--bucket", required=True)
        p.set_defaults(fn=fn)
    for name, text in (("database", "create -> load -> lockdown -> report (a new version or --force: reset first)"),
                       ("create", "section create: tables, indexes, the view, the ingest log"),
                       ("load", "the CSV shards into the tables (rows already there are kept)"),
                       ("lockdown", "section lockdown: read-only for everyone but the loader"),
                       ("checks", "section checks: the data-quality rules"),
                       ("report", "the database against the manifest"),
                       ("reset", "section reset: DROP every dataset table")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--database-url", help="postgresql://user:password@host:5432/argus_data (or DATABASE_URL)")
        p.add_argument("--source", default=str(DATA), help="the shards: a folder (default ./data) or s3://<bucket>")
        if name == "database":
            p.add_argument("--force", action="store_true", help="reset and reload even when the version is loaded")
        if name == "load":
            p.add_argument("--table", action="append", choices=list(LOAD_ORDER), help="only this table (repeatable)")
        if name == "reset":
            p.add_argument("--yes", action="store_true", help="confirm: every dataset table is dropped")
        p.set_defaults(fn=cmd_db)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
