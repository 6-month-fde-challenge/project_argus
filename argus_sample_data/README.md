# ARGUS sample data

The synthetic dataset ARGUS trains on, and how it is ingested. All data is synthetic. This folder is the source:
training reads it directly, and on AWS every deploy puts it into the stack's private S3 data bucket and loads it into
the database `argus_data` on the stack's RDS PostgreSQL.

```
argus_sample_data/
├── README.md                 <- you are here
├── ingest.py                 <- the ingest: check the files, put them into S3, load them into PostgreSQL
├── sql/argus_dataset.sql     <- every SQL statement the ingest runs, in five named sections
├── requirements.txt          <- the pinned PostgreSQL driver (pg8000) for the database steps
├── ARGUS_data_explorer.xlsx  <- 60 sample rows of every table, for browsing in Excel
└── data/
    ├── manifest.json         every file with its sha256 and every table shard with its row count (the source of truth)
    ├── tables/               14 tables as gzipped CSV shards (customers, transactions, labels, features, ...)
    ├── training/ evaluation/ corpus/ parquet/   the training files (SFT, gold, DPO, CPT, transactions as parquet)
    └── DATA_CARD.md, data_dictionary.json, feature_catalogue.json, quality_report.json, rules_config.json
```

## 1. The ingest at a glance

```
 argus_sample_data/data           S3 data bucket                           RDS PostgreSQL 17
 (this folder, in git)            <project>-<env>-data-<account>           database argus_data
┌─────────────────────┐ check   ┌──────────────────────────────────┐ dataset ┌───────────────────────┐
│ manifest.json       │ upload  │ dataset/<version>/data/...       │ Lambda  │ 14 tables + indexes   │
│ tables/*.csv.gz     │ ──────> │ dataset/argus-sample-data.tar.gz │ ──────> │ model_features (view) │
│ training/ corpus/ … │ verify  │ dataset/current.json (last)      │  COPY   │ ingest_runs (the log) │
└─────────────────────┘         └──────────────────────────────────┘         └───────────────────────┘
   ingest.py: file steps                                                  ingest.py: database steps
   (your machine or CI)                                                   (inside the VPC, in the Lambda)
```

Two halves, one script:

| Half | Steps | Where it runs | Needs |
|---|---|---|---|
| Files | `check` → `upload` → `verify` (and `pack`) | your machine or the GitHub deploy workflow, through `python deploy/ops.py up / deploy / dataset` | Python, the AWS CLI |
| Database | `database` = `create` → (`reset`) → `load` → `lockdown` → `checks` → `report` | on AWS: the **dataset Lambda** (`<name>-dataset`), inside the VPC next to the private database | `requirements.txt` (pg8000) |

The database is private (no public address), so the database half runs where the database is: the Lambda sits in
the stack's private subnets, reads the shards from S3 through the VPC gateway endpoint, and reaches RDS on port 5432
(the security groups allow exactly that). `deploy/dataset_bundle.py` packs the Lambda: its handler
(`deploy/terraform/modules/functions/src/dataset.py`), this `ingest.py`, the `sql/` folder and the pinned driver.

## 2. When it runs

| When | What starts it | What happens |
|---|---|---|
| `python deploy/ops.py up` / `deploy` (and every push to `main`, through the deploy workflow) | `ops.py` | the files go to S3 (skipped file by file when already there), then the Lambda ingests: nothing is added when the database already holds this version |
| You changed the dataset | `python deploy/ops.py dataset` (UI: Operations → Dataset to AWS) | the new version goes to S3; the Lambda sees a new version and reloads every table |
| You want a clean reload | `python deploy/ops.py dataset --force` · AWS console: **Dataset → Re-ingest** (role `mlops`, a reason is recorded in the change log) | upload again, drop the 14 tables, load them again |
| You only want to look | `python deploy/ops.py dataset --report` · AWS console: **Dataset** page | rows per table against the manifest, the checks, the class balance, the last 10 ingests |
| Local rehearsal (no AWS account) | `.\argus.ps1 aws-local up` (with `--keep`, then `.\argus.ps1 aws-local dataset [--force]`) | the same Lambda on Floci, against Floci's RDS (a real PostgreSQL) |

## 3. `ingest.py`: the file steps

```bash
python argus_sample_data/ingest.py check                 # offline: checksums, row counts, data-quality rules
python argus_sample_data/ingest.py pack OUT.tar.gz       # the archive, as training VMs receive it
python argus_sample_data/ingest.py upload --bucket B     # check -> S3 -> verify (what ops.py runs)
python argus_sample_data/ingest.py verify --bucket B     # every file in S3 with the size it has here, and current.json
```

- **`check`** reads `manifest.json`, then every file's sha256, every shard's row count, and the data-quality rules
  (below), straight from the CSV files. It refuses a dataset that is incomplete or breaks a rule, and prints the
  class balance of every time split (CRD 7.2: about 0.6 % fraud).
- **`upload`** runs `check` first and never sends a dataset that fails it. Then `aws s3 sync` of `data/` to
  `dataset/<version>/data/`, the archive (identical bytes for identical files), and **`dataset/current.json` last**:
  the pointer the database half reads, so it never sees a half-uploaded version.
- **`verify`** lists S3 and compares every file with the manifest.

The data-quality rules (each must count 0): the amount in paise equals the amount in rupees × 100; every label
arrives exactly 60 days after its transaction; features are computed at the transaction time and the merchant-category
encoding never from the future; no transaction before its customer's account existed; no holdout or validation
document in the training corpus; every DPO pair in the training split.

## 4. `ingest.py`: the database steps

```bash
python argus_sample_data/ingest.py database [--force]    # the usual one: everything below, in order
python argus_sample_data/ingest.py create                # the create section
python argus_sample_data/ingest.py load [--table T]      # COPY the shards (rows already there are kept)
python argus_sample_data/ingest.py lockdown              # the lockdown section
python argus_sample_data/ingest.py checks                # the checks section (every value must be 0)
python argus_sample_data/ingest.py report                # rows per table vs the manifest, checks, balance, the log
python argus_sample_data/ingest.py reset --yes           # DESTRUCTIVE: drop the 14 tables (the log and files stay)
    --database-url postgresql://user:password@host:5432/argus_data   (or the DATABASE_URL variable)
    --source s3://<bucket>                                (default: the files in ./data)
```

`database`, step by step (the function `database()`; the Lambda calls exactly this):

1. **Lock.** `pg_try_advisory_lock`: one ingest at a time; a second one is refused, not queued.
2. **Create.** The `create` section (every statement `IF NOT EXISTS`, so it is safe on a loaded database).
3. **Reset when needed.** If `--force`, or the last successful ingest loaded another version, the `reset` section
   drops the 14 tables and `create` runs again.
4. **Log the start.** One row in `ingest_runs` (`status = running`, mode `load` or `reload`, the source).
5. **Load** (`load()`), table by table in foreign-key order (parents first), one transaction per table:
   `COPY` every CSV shard into a temporary table, then `INSERT ... ON CONFLICT (<key>) DO NOTHING`. Rows already in
   the table are kept, so a repeated ingest adds 0 rows. A shard whose header differs from the table's columns is
   refused before anything is written.
6. **Lockdown.** The `lockdown` section.
7. **Report** (`report()`): rows per table against the manifest, the `checks` and `balance` sections, the last 10
   `ingest_runs`. `ok` = every table holds the manifest's rows and every check is 0.
8. **Log the end.** `ingest_runs` gets `ok` or `failed` (with the reason), `rows_loaded` and `finished_at`.
9. **Unlock.**

The connection is encrypted (`sslmode=require`, as on RDS; `?sslmode=disable` in the URL turns it off for a plain
local PostgreSQL).

## 5. `sql/argus_dataset.sql`: every statement, in five sections

`ingest.py` runs a section by its name (the `-- @section <name>` lines). No SQL lives anywhere else.

| Section | What it does |
|---|---|
| `create` | **Reference tables:** `customers`, `merchants`, `devices`. **Transactions and their outcome:** `transactions` (the CRD 7.1 fields minus the label), `payment_outcomes`, `labels` (`fraud_label` kept apart, so raw transactions never carry the answer), `features` (FE-01..FE-10, computed only from data before the transaction). **Text and LLM targets:** `legacy_cases`, `documents`, `gold_explanations`, `preference_pairs`. **Rules engine (CRD 10):** `threshold_sets`, `hard_rules`, `list_entries`. Then the indexes for the common filters, the view **`model_features`** (raw fields + features + label, one row per transaction), and **`ingest_runs`** (one row per ingest) |
| `lockdown` | creates the role `argus_reader` (no login, `SELECT` only); revokes `CREATE` on the schema and every table privilege from `PUBLIC`: only the loader (the database owner) can write. To give someone read access: `GRANT argus_reader TO <login role>` |
| `checks` | the six data-quality rules of section 3, as one query: `check_name`, `violations` |
| `balance` | rows, frauds and the fraud percentage of each time split, in time order |
| `reset` | **destructive:** drops the view and the 14 tables. `ingest_runs` stays: it is the history of every load, re-ingests included |

## 6. The database on AWS

| | |
|---|---|
| Instance | the stack's RDS PostgreSQL 17 (`db.t4g.micro`, private subnets, encrypted). It also holds the `mlflow` database; `argus_data` is a second database on the same instance: no extra instance, no extra cost |
| Created by | the dataset Lambda (`CREATE DATABASE argus_data` on its first ingest); removed with the instance by `ops.py down` |
| Read by | the dataset report (console Dataset page, `ops.py dataset --report`), and any analyst you grant `argus_reader`. Training, serving and the stream do not query it: they use the same version's files from the data bucket (the archive, the holdout parquet), so a database outage never stops scoring |
| Who can reach it | the MLflow task and the dataset Lambda (security groups); nothing from the internet |
| Credentials | the stack's generated database password; the Lambda receives it as an environment variable encrypted with the stack's KMS key (README.md, "Deviations from the client documents") |
| Terraform outputs | `dataset_function` (the Lambda), `dataset_database` (`argus_data on <instance>`) |

The Lambda's events: `{"action": "ingest", "force": false}` and `{"action": "report"}`. It answers with the report
(plus `loaded`, `source`, `database` and the log lines). `ops.py` keeps the last report in
`training/outputs/_dataset/aws.json` (the rehearsal: `floci.json`), which the local UI's Dataset page shows.

## 7. Who reads the data, where

| Where | How it gets the data | Command |
|---|---|---|
| This machine (training, the local UI) | the trainer container mounts this folder read-only and prepares `training/data` from it | `.\argus.ps1 sync` (Operations → Prepare the dataset); every training run does it once by itself |
| A Hyperstack VM started from this machine (scenarios S3, S4a) | `hs.py` pushes `argus_sample_data/data` with the code | automatic (`hs.py pipeline`) |
| AWS: the data bucket and `argus_data` | `ops.py up` / `deploy` / `dataset` (and the GitHub deploy workflow) | automatic; after changing the dataset: `python deploy/ops.py dataset` |
| AWS: a training VM started from the console or the schedule (S4b) | the retrain Lambda gives it a presigned URL of `dataset/argus-sample-data.tar.gz` (no credentials on the VM) | automatic |
| AWS: the GPU serving host | downloads the archive when it changed (checked every 5 minutes) and builds its serving data from it | automatic |
| AWS: the console | its sync container copies the reference files; the Dataset page reads the database report live from the Lambda | automatic |
| AWS: the stream | replays `holdout/` (the labelled Jan-Feb 2026 split) | automatic |

S3 layout (the data bucket: private, public access blocked, encrypted at rest, removed by `ops.py down`):

| Key | What |
|---|---|
| `dataset/<version>/data/...` | this folder's `data/` as it is (version from `manifest.json`, 1.0.0 today) |
| `dataset/argus-sample-data.tar.gz` | the same files in one archive |
| `dataset/current.json` | `{dataset_id, version, prefix}`: the version the database loads (written last) |
| `holdout/*.parquet` | the labelled holdout the stream producer replays |

## 8. Tables

| Table | Rows | Key | What it is |
|---|---:|---|---|
| customers | 2,500 | customer_id | synthetic customers |
| merchants | 200 | merchant_id | synthetic merchants |
| devices | 10,120 | device_id | devices used for payments |
| transactions | 110,000 | transaction_id | payments (warmup / train / validation / holdout splits) |
| payment_outcomes | 110,000 | transaction_id | success / failure of each payment |
| labels | 110,000 | transaction_id | `fraud_label` (0/1), kept apart from transactions on purpose |
| features | 110,000 | transaction_id | engineered features FE-01 .. FE-10 |
| legacy_cases | 200 | legacy_case_id | closed investigation cases |
| documents | 5,256 | document_id | investigator notes, playbooks, guidelines, ... |
| gold_explanations | 8,500 | example_id | LLM fine-tuning targets |
| preference_pairs | 5,000 | pair_id | DPO chosen / rejected pairs |
| threshold_sets, hard_rules, list_entries | 1 / 2 / 24 | threshold_id, rule_id, entry_id | rules-engine configuration |

471,803 rows in all. Training reads five of them as typed snapshots (`training/argus_ft/dataset.py`): `features`,
`labels`, `transactions`, `payment_outcomes` and `customers`. Column meanings: `data/data_dictionary.json` and
`data/DATA_CARD.md`.

## 9. Try the database steps against a throwaway PostgreSQL

```bash
docker run -d --name argus-pg -e POSTGRES_PASSWORD=local-only -p 127.0.0.1:55432:5432 postgres:17-alpine
pip install -r argus_sample_data/requirements.txt
python argus_sample_data/ingest.py database \
  --database-url "postgresql://postgres:local-only@127.0.0.1:55432/postgres?sslmode=disable"
docker rm -f -v argus-pg                       # remove it again (container and its volume)
```

## 10. Changing the dataset

Replace the files under `data/` with the new version (its `manifest.json` included), run
`python argus_sample_data/ingest.py check`, commit, and deploy (or `python deploy/ops.py dataset`). The new version
lands next to the old one under `dataset/<version>/`, `current.json` moves to it, and the Lambda reloads every table
because the version changed. The archive, the GPU host and the console follow within minutes.
`training/tests/test_dataset.py` pins the exact tables training sees: a changed dataset changes those fingerprints,
which is the point at which the new numbers are reviewed.
