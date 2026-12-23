# ARGUS deployment: Hyperstack trains, AWS (ap-south-1) serves

The main [README](../README.md) runs everything on one machine with Docker ([SETUP.md](../SETUP.md)). This folder
takes the same solution to real infrastructure (Plan D):

- **Hyperstack** (a GPU VM, A100 by default, created and deleted through the Hyperstack API) **only trains**. A finished run's bundle
  goes to an S3 hand-over prefix. The VM is started one of two ways ([SETUP.md](../SETUP.md) scenarios S4a / S4b):
  from this machine (`hs.py pipeline`, which also keeps a laptop copy of the run), or from the AWS console (Launch →
  *Train on Hyperstack*: the retrain Lambda creates the VM; no laptop needed).
- **AWS ap-south-1** runs everything else: the admin console behind a Cognito login, the Fraud Model API on a GPU host,
  MLflow, the real-time stream (Kinesis → scorer → decision → action), the audit archive, monitoring and scheduled
  retraining.
- **After the hand-over everything happens in the AWS console**: the registrar registers the run in MLflow by itself,
  and you promote it (Registry → *Promote*). The command line is kept for what is deliberately not a button: creating
  and destroying the stack (`ops.py up` / `down`, or CI), the secrets (part of `up`), the first console user and
  `ops.py audit`. Every console action still has its command (`ops.py serve`, `register`, `retrain`, `dataset`).
- **GitHub Actions** tests every push; on `main` it plans, waits for a reviewer to approve that plan, and applies
  exactly it, without stored AWS keys.
- **`terraform destroy` removes everything**, including what other stacks keep "persistent": models, the audit
  archive, the database, secrets and registries (`protect_data = true` in the environment's values turns on deletion
  protection, final snapshots and keeps buckets that are not empty). The laptop copy of each run trained from this
  machine lets you bring that model back without retraining.
- **The Terraform** is a thin root composing 12 modules, one values file per environment, state in S3:
  [deploy/terraform/README.md](terraform/README.md).

```
 Hyperstack (deploy/hyperstack)          AWS ap-south-1 (deploy/terraform, own VPC)
 ┌──────────────────────────────┐        ┌──────────────────────────────────────────────────────────────────────┐
 │ A100 VM, training only       │ upload │ S3 models/handover/<run>/ ──► registrar Lambda (sha256 check) ──►      │
 │ hs.py: create → setup →      │──only──►   models/<run>/ + MLflow registry (RDS PostgreSQL) + SNS e-mail      │
 │ train → upload → download →  │  key   │   ──► console: Registry → Promote ─► SSM active run + MLflow alias    │
 │ delete (billing stops)       │        │ ALB (HTTPS) + Cognito (MFA) ──► console (Fargate: frontend + platform) │
 └──────────────▲───────────────┘        │                             ├─► /mlflow (Fargate) · /live (stream)    │
     laptop copy │ training/outputs/<run>│ GPU host g6.xlarge (L4): Fraud Model API :8080, vLLM scorer + explainer│
                 │                       │   redis; images built on the host from the code in S3; models from S3  │
 retrain Lambda ─┘ (console Launch, or   │ Kinesis transactions ─► stream (Fargate) ─► decisions ─► Firehose ─► S3 │
  monthly / quarterly, off by default;   │   audit (Object Lock) · SNS actions · CloudWatch alarms + dashboard    │
  reaper every 30 min)                   └──────────────────────────────────────────────────────────────────────┘
```

| Part | Sections |
|---|---|
| Understand it | [1. What runs where](#1-what-runs-where) · [2. Cost](#2-cost) · [3. Isolation and security](#3-isolation-and-security) |
| Do it | [4. Settings](#4-settings) · [5. Runbook](#5-runbook) · [6. Script reference](#6-script-reference) |
| Reference | [7. Monitoring](#7-monitoring-and-alarms) · [8. Rehearse locally](#8-rehearse-the-aws-stack-locally-no-account) · [9. What is not verified yet](#9-first-real-deployment-what-only-aws-and-hyperstack-can-confirm) · [10. Troubleshooting](#10-troubleshooting) |

---

## 1. What runs where

| Where | What | Notes |
|---|---|---|
| Hyperstack VM (n3-A100x1 by default; x2 / x4 on request) | `training` image: the argus_ft ladder for `PROFILE=prod` (configs/prod.yaml), `smoke` (the test profile) or another profile of `training/configs/` | created per run, deleted after it (`pipeline` always deletes unless `KEEP_VM=1`; it keeps the VM, loudly, only if the run would otherwise be lost). With 2+ GPUs independent stages run side by side |
| AWS EC2, the first of g6.xlarge (NVIDIA L4 24 GB), g5.xlarge (A10G 24 GB), g6e.xlarge (L40S 48 GB) in stock, public subnet, no inbound from the internet | Docker Compose: `scoring` (Fraud Model API), `vllm-scorer` (the run's FP8 scorer), `explainer` (AWQ), `redis` | Deep Learning AMI; builds `argus-training` / `argus-scoring` from the code tarball in S3; syncs `s3://…-models/models/` every 5 min; daily drift job (`argus_api.drift --publish`) |
| AWS Fargate | `console` (frontend nginx + platform + an S3 sync sidecar), `mlflow`, `stream` | console and MLflow on Fargate Spot; the stream on-demand |
| AWS managed | WAF, ALB + ACM, Cognito, RDS PostgreSQL 17 (db.t4g.micro: databases `mlflow` and `argus_data`), Kinesis ×2, Firehose, S3 ×4, KMS, Secrets Manager, SSM, ECR ×4, Lambda ×4, EventBridge Scheduler, SNS, CloudWatch | everything in Terraform state, everything destroyed by `down` |
| Laptop | `training/outputs/<run>` copies of every run trained from this machine (S4a); `deploy/ops.py`, `deploy/hyperstack/hs.py` | the only place a model survives a full destroy (a run started from the AWS console, S4b, has no laptop copy) |

**Model flow.** A run trained on Hyperstack reaches the hand-over prefix in one of three ways: the VM's `upload.sh`
at the end of training (a VM started from the console always; one started by `hs.py` when the hand-over key is in
`.env`), or `hs.py handover <run>` from the laptop copy (a run trained before the AWS stack existed: S4a's last
command). Each sends the bundle with the upload-only key (files first, `bundle.json` last). Then:

1. **Registered by itself.** The upload's S3 event starts the registrar Lambda: it checks every sha256, copies the run
   to `models/<run>/`, registers it in MLflow (model `argus-fraud`, tags `run` and `status`) and e-mails you. A
   hand-over it rejected stays listed in the console (Registry → *Hand-overs waiting for the registrar* →
   *Register again*; or `ops.py register <run>`).
2. **Promoted in the console.** Review the run (Runs, Registry), then Registry → *Promote* on its version (or Scoring →
   Deployments → *Activate*); in production a second signed-in user approves it on the Approvals page. The console
   refuses anything but a `candidate`, records the run in the SSM active-run parameter, has the GPU host install it
   through SSM when it does not have it yet, and moves MLflow's `production` alias to that version.
3. **Or approved in MLflow.** A reviewer may set the `production` alias in the MLflow UI instead: the GPU host's
   `refresh.sh` (every 5 minutes) acts on it once, only for a `candidate`, and tags the version `promotion`
   (`active since ...` or `refused: status ...`).
4. **Served.** The GPU host loads the active run; the console's Scoring page and `ops.py status` show it.

`python deploy/ops.py serve <run>` does step 2 from the command line (candidate only; it does not move the MLflow
alias). Test runs (smoke) and rejected runs are refused on every path.

**Data flow.** The dataset is part of the repository ([argus_sample_data/](../argus_sample_data/README.md)). Every
`ops.py up` / `deploy` (and `ops.py dataset`) runs `argus_sample_data/ingest.py`: it checks the files against the
manifest (sha256, row counts, data-quality rules), uploads them to `s3://<name>-data-<account>/dataset/<version>/`
with one archive (`dataset/argus-sample-data.tar.gz`) and a pointer (`dataset/current.json`), and verifies S3. Then the
**dataset Lambda** (in the VPC, next to the private database) creates the 14 tables of
`argus_sample_data/sql/argus_dataset.sql` in the database `argus_data` on the RDS instance, loads the CSV shards from
S3 with `COPY` (rows already there are kept; a new version or `--force` reloads), makes them read-only, runs the
data-quality checks and reports rows per table against the manifest. Readers: training VMs started from the console
(the archive, presigned), the GPU host (the archive, for its serving data), the console (the reference files, and the
database report live: Dataset page, where `mlops` can re-ingest), the stream (`holdout/`).

**Decisions.** The stream calls `POST /v1/fraud/score` on the GPU host. ALLOW → `APPROVE` (or `APPROVE_STEP_UP` at
MEDIUM risk), REVIEW → `HOLD_FOR_REVIEW`, BLOCK → `BLOCK_AND_ALERT` (also to SNS `argus-<env>-fraud-actions`). API down:
the CRD fail-open rule (approve below ₹10,000, otherwise hold; `FAIL_OPEN`). Token rejected: hold everything
(`AUTH_ERROR`).

## 2. Cost

ap-south-1 on-demand list prices, rounded, December 2026: check the
[AWS pricing calculator](https://calculator.aws/) before you rely on them. Data transfer, request charges and the free
tier are left out (all small at test traffic).

| Item | Size | ≈ USD / hour while up |
|---|---|---|
| GPU host | g6.xlarge on-demand (g5.xlarge: about US$ 1.21 / h when it is the one in stock) (`gpu_spot = true`: ~60% less, may be interrupted) | 1.00 |
| GPU host disk | 150 GB gp3 | 0.02 |
| Fargate | stream 0.5 vCPU / 1 GB on-demand; console + MLflow 0.5 vCPU / 1 GB each on Spot | 0.05 |
| Load balancer | ALB + ~1 LCU | 0.03 |
| RDS | db.t4g.micro + 20 GB gp3 | 0.03 |
| Kinesis | 2 streams × 1 provisioned shard (`kinesis_shards`; `kinesis_mode = ON_DEMAND` bills per stream-hour and GB instead) | 0.04 |
| Public IPv4 addresses | ALB (2), tasks (3), GPU host (1) | 0.03 |
| VPC interface endpoint | SNS, 1 AZ (only with `nat_mode = none`: the registrar Lambda needs it) | 0.01 |
| WAF | web ACL + 4 rules (`waf_enabled`; ≈ USD 9 / month + USD 0.60 per million requests) | 0.012 |
| Secrets Manager, KMS, alarms, logs (incl. VPC flow logs), Lambda, Firehose, S3 | | < 0.02 |
| **Total** | GPU host on | **≈ 1.2 / h** (≈ $29 / day) |
| | `gpu_host_enabled = false` (console, MLflow, stream only) | ≈ 0.2 / h |
| Hyperstack training | n3-A100x1, only while a run trains (prod on the dataset kit ≈ 6–8 h, an estimate until the first run's `report.json`; smoke ≈ 0.5–1 h) | ≈ 1.35–1.6 / h (x2 ≈ twice, x4 ≈ four times that, for fewer hours: see [Machine size](#machine-size-and-several-gpus)) |

**Cheapest choices made here (and how to change them):**

| Choice | Default | Alternative |
|---|---|---|
| NAT | `nat_mode = none`: tasks and the GPU host sit in public subnets with a public IP; their security groups accept nothing from the internet. S3 via a free gateway endpoint | `instance` (a t4g.nano NAT, ≈ $0.005 / h) or `gateway` (managed NAT, ≈ $0.06 / h + data): private subnets |
| Scoring images | built ON the GPU host from a 1–2 MB code tarball | pushing the 13 GB scoring image from a laptop is what this avoids |
| Certificate | self-signed (the browser warns once) when `domain_name` / `certificate_arn` are empty | your domain + ACM certificate |
| Audit lock | GOVERNANCE, 1 day (destroyable) | `audit_lock_mode = "COMPLIANCE"`, `audit_lock_days = 1827` (5 years) for production: then **nobody**, root included, can delete the audit bucket before the retention ends |

**After `python deploy/ops.py down --all`: nothing is left and nothing bills.** KMS keys sit in "pending deletion"
for 7 days (the AWS minimum; free in that state). Only a COMPLIANCE-mode audit lock would keep its objects.

## 3. Isolation and security

- Every name starts with `<project>-<environment>` (default `argus-prod`), every resource is tagged
  `Project=<project>`, and the stack has its own VPC. `ops.py check` refuses to deploy over names it does not own;
  `ops.py audit` lists anything still tagged.
- In front of the load balancer a **WAF** (`waf_enabled`, on in production): AWS managed rules (common exploits,
  known bad inputs such as Log4j, IP reputation) and a per-IP rate limit (`waf_rate_limit`, 2,000 per 5 minutes);
  blocked requests are logged (authorization and cookie headers redacted). The load balancer's access logs go to the
  logs bucket.
- Only `allowed_cidrs` (default: your public IP) reaches the load balancer. The GPU host, the tasks and RDS accept
  traffic only from the security groups that need them: load balancer → console 80, stream 8003, MLflow 5000; stream
  and console → GPU host 8080 (Fraud Model API); console → GPU host 8000 (explainer); console → stream 8003 and
  MLflow 5000; registrar Lambda → MLflow 5000; GPU host → MLflow 5000 (it reads the `production` alias: rule
  `gpu-mlflow`); MLflow and the dataset Lambda → RDS 5432. Out of the load balancer: the VPC, plus HTTPS to the
  internet for one reason, the Cognito login (the load balancer itself calls the user pool's token endpoint).
- Who can change the live model: the console (after the approval and the candidate check: `ssm:PutParameter` on the
  active-run parameter, `ssm:SendCommand` to the GPU host only) and the GPU host itself (`ssm:PutParameter` on that
  one parameter, for an MLflow promotion of a candidate). The console may invoke three Lambdas: retrain, dataset and
  registrar (*Register again*).
- Login: Cognito user pool (admin-created users only, TOTP MFA required, groups `analyst`, `approver`, `support`,
  `mlops`). The ALB authenticates every request (`authenticate-cognito`, 8 h session) before the console, `/mlflow`
  or `/live` see it; the platform verifies the ALB's signed headers and reads the groups.
- Secrets: Secrets Manager (KMS), never in an image, a log, Terraform variables or GitHub.
  `<name>/app` (generated by Terraform; nothing to put in `.env`): scoring tokens, stream control key, the database
  password, Redis password.
  `<name>/training` (written by `ops.py up` / `apply` on your machine, never by CI; `ops.py secrets` after a `.env`
  change): the Hyperstack key
  and the optional HF token from your `.env`, the hand-over key from Terraform, your SSH public key.
  One exception: the dataset Lambda gets the database password as an environment variable encrypted with the stack's
  KMS key, because the private subnets have no route to Secrets Manager (one more interface endpoint, ~USD 7/month,
  would change that).
- Hyperstack gets an **upload-only** key: `PutObject` under `handover/` and nothing else (no read, no list outside
  it, no delete). Scheduled training VMs never get the Hyperstack API key; their `.env` comes from a presigned URL
  valid for 6 hours and is deleted when the VM is reaped.
- S3: all buckets private, TLS-only, encrypted (models, data and audit with the stack's KMS key), versioned and
  access-logged (every model download is recorded). Log groups, the alerts topic, Kinesis, Firehose and the Lambda
  environments use the same key; the VPC's traffic is recorded in flow logs; the default security group allows nothing.
- CI: GitHub OIDC role, usable only by the `production-plan` (builds, plans) and `production` (applies after a
  reviewer's approval) environments, both restricted to `main`. The role may use only the stack's services, only in
  the stack's region, and IAM only for names starting with `<project>-`. Those environments and the repository
  variables CI reads are Terraform resources of the bootstrap stack (provider `integrations/github`, with the
  operator's `gh` login for the run only, never stored), so `down --all` removes them like the rest.
- Checked on every push by Checkov (`bridgecrew/checkov`, pinned): 0 failed checks; each deliberate exception carries
  its reason in the code (`#checkov:skip=<id>:<reason>`), and the plan job scans the saved plan again.

## 4. Settings

An environment's values live in **`deploy/terraform/environments/<ENVIRONMENT>.tfvars`** (`prod.tfvars`; the
rehearsal's is `local.tfvars`), reviewed in git like the code. Your machine's settings come from the git-ignored `.env`
at the repository root (or the environment): a `TF_VAR_<name>` there overrides one value of the file (`ops.py` passes
it as `-var`, which wins over the file). Only AWS credentials and, for Hyperstack, its API key are required: every
application token and password (scoring tokens, stream key, database and Redis passwords) is generated by Terraform
into Secrets Manager `<name>/app`, never written in `.env`.

| Setting | Used by | Default / note |
|---|---|---|
| AWS credentials | ops.py | `aws configure` / `aws login` / SSO; an admin-like identity for the first `up` |
| `AWS_REGION`, `PROJECT`, `ENVIRONMENT` | ops.py | `ap-south-1`, `argus`, `prod` |
| `TF_VAR_allowed_cidrs` | Terraform | `["<your IP>/32"]` (found automatically) |
| `TF_VAR_alert_email` | Terraform | alarms, registrations, the weekly report (confirm the SNS mail) |
| `TF_VAR_gpu_host_enabled` | Terraform | `true`; `false` = no GPU cost (every payment fail-open) |
| `TF_VAR_gpu_spot` | Terraform | `false` |
| `TF_VAR_nat_mode` | Terraform | `none` (see [Cost](#2-cost)) |
| `TF_VAR_domain_name`, `TF_VAR_certificate_arn` | Terraform | empty: self-signed certificate on the ALB name |
| `TF_VAR_retrain_enabled` | Terraform | `false`; `true` = monthly refresh + quarterly retrain on Hyperstack |
| `TF_VAR_audit_lock_mode`, `TF_VAR_audit_lock_days` | Terraform | `GOVERNANCE`, `1` |
| `TF_VAR_protect_data`, `TF_VAR_db_multi_az` | Terraform | `false`, `false`; production with real data: `true` (deletion protection, 7-day backups, final snapshot; `down` refuses until it is set back) and Multi-AZ (twice the database cost) |
| `TF_VAR_waf_enabled`, `TF_VAR_waf_rate_limit` | Terraform | `true`, `2000` (requests per IP per 5 minutes) |
| `HYPERSTACK_API_KEY` | hs.py, retrain Lambda | Hyperstack console → API keys; `ops.py up` copies it to `<name>/training`, where the retrain Lambda reads it |
| `HYPERSTACK_SSH_KEY` | hs.py | `~/.ssh/id_ed25519` (create one with `ssh-keygen -t ed25519`) |
| `HYPERSTACK_REGION`, `HYPERSTACK_FLAVOR`, `HYPERSTACK_IMAGE` | hs.py | `CANADA-1`, `n3-A100x1`, `Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker` (`hs.py list --images` / `--flavors` show the names); `--flavor` overrides the size per run |
| `TF_VAR_hyperstack` | Terraform | region, default flavor, `flavors` (the sizes the console and the retrain Lambda may start: default `n3-A100x1`, `x2`, `x4`), image |
| `TF_VAR_laptop_vm_grace_hours` | Terraform | `2`: how long after its run reached S3 the reaper waits before deleting a VM started from a laptop |
| `TF_VAR_kinesis_mode`, `TF_VAR_kinesis_shards`, `TF_VAR_stream_batch_size` | Terraform | `PROVISIONED`, `1` (shards per stream), `32`: the stream's capacity ([README, section 16b](../README.md#16b-festive-peaks-capacity-and-scaling)) |
| `HF_TOKEN` | training VM | optional: every model is ungated; a token raises download limits (copied to `<name>/training` like the Hyperstack key). The dataset needs no setting (it is in the repository) |
| `ARGUS_MODEL_BUCKET`, `ARGUS_HANDOVER_KEY_ID`, `ARGUS_HANDOVER_KEY_SECRET` | hs.py, a training VM started from this machine | S4a only: written by `python deploy/ops.py handover-env --write` after `up` (`hs.py handover`, and the VM's own upload, use them). A VM started from the console gets the key from the retrain Lambda |

## 5. Runbook

Commands from the repository root. Windows PowerShell: `python`; Linux / macOS: `python3`. Two orders work
([SETUP.md](../SETUP.md), routes S4a and S4b):

| Scenario | Order | The last command |
|---|---|---|
| **S4a**: training started from this machine | step 2a (train; AWS need not be up), step 1 (deploy), hand-over, step 3 in the console | `hs.py handover <run>` |
| **S4b**: AWS first, training started from the console | step 1 (deploy), step 2b in the console, step 3 in the console | `ops.py up` (and `ops.py user add`) |

**Step 1: deploy AWS (≈ 25 min; the GPU host then builds its images in the background, ≈ 15–25 min).**

```bash
python deploy/ops.py check                 # read-only: tools, identity, quotas (G/VT vCPUs for g6.xlarge), name clashes
python deploy/ops.py up                    # bootstrap (state bucket, CI role) -> registries + images -> terraform plan
                                           # -> apply that plan -> code + dataset -> the dataset into the database
                                           # (dataset Lambda) -> secrets (.env's HYPERSTACK_API_KEY -> <name>/training)
# later changes: `ops.py deploy` (the same plan + apply), or `ops.py plan`, read it, then `ops.py apply`
python deploy/ops.py user add you@example.com mlops approver    # e-mailed temporary password; MFA set at first sign-in
python deploy/ops.py handover-env --write  # S4a only: the upload-only key into .env (hs.py and its VMs upload with it)
```

The first `up` prints the console URL. A new AWS account has a G/VT vCPU quota of 0: `check` says so; request 4
(Service Quotas → EC2 → *Running On-Demand G and VT instances*) a day ahead. Two people are needed to promote in
production (the requester and an approver): add a second user the same way.

**Step 2a (S4a): train on Hyperstack from this machine (unattended; the VM is deleted at the end).**

```bash
PROFILE=smoke bash deploy/hyperstack/pipeline.sh      # first: the test profile proves the whole path (~30 min)
PROFILE=prod  bash deploy/hyperstack/pipeline.sh      # the production run (A100, about 6-8 h: an estimate)
# Windows: python deploy/hyperstack/hs.py pipeline --profile prod
```

It creates the VM (SSH open to your IP only), copies the code and the training settings, runs `setup_vm.sh` and
`train.sh`, uploads the bundle to the hand-over (when the hand-over key is in `.env`), downloads the laptop copy to
`training/outputs/<run>` (checked against `bundle.json`) and deletes the VM. Every step also exists alone (`vm.sh`,
`bundle.sh`, [section 6](#6-script-reference)) and in the UI (Operations → Hyperstack). A run trained before the AWS
stack existed is handed over afterwards, as the last command of the route:

```bash
python deploy/hyperstack/hs.py handover argus_prod   # the laptop copy -> S3 handover/<run>/ (upload-only key)
```

**Step 2b (S4b): train on Hyperstack from the AWS console.** Launch → *Train on Hyperstack*: profile, machine size,
overrides, resume ([below](#machine-size-and-several-gpus)). The console invokes the retrain Lambda (it never holds the
Hyperstack key), which creates the VM with a cloud-init that trains and uploads with the upload-only key; the run's
progress shows live on Runs, and the reaper deletes the VM once `bundle.json` is in S3. Command line, if you prefer:
`python deploy/ops.py retrain start --profile prod`.

**Step 3: promote the run, in the console.** The upload starts the registrar Lambda by itself; it e-mails you when the
run is registered (a hand-over it rejected: Registry → *Hand-overs waiting for the registrar* → *Register again*).
Review the run (Runs, Registry), then Registry → `argus-fraud` → *Promote* on its version (or Scoring → Deployments →
*Activate*); a second signed-in user approves it on the Approvals page. The version then carries MLflow's `production`
alias. A reviewer may instead set that alias in the MLflow UI: the GPU host's `refresh.sh` (every 5 minutes) acts on
it once: a candidate goes live, anything else is refused, and the version is tagged `promotion` (`active since ...` or
`refused: status ...`). From the command line:

```bash
python deploy/ops.py serve argus_prod   # refuses anything but a candidate; waits for /v1/health (no MLflow alias)
```

Only a `candidate` (measured and GO on the holdout) is accepted: the console checks the run's synced report before it
asks the Fraud Model API (not a candidate → 409), `ops.py serve` checks the registered `bundle.json`, the GPU host's
`promote()` checks its synced `bundle.json`. Every way records the run in the SSM parameter `active_run_parameter`,
which the GPU host reads every 5 minutes and after every restart:

| The GPU host... | Console Promote / Activate | `ops.py serve` |
|---|---|---|
| already has the run loaded | the API switches at once (200); the SSM parameter records it, so a restart keeps it | sets the parameter, runs `refresh.sh models` through SSM, waits for health |
| does not have it yet | sets the parameter and runs `/opt/argus/bin/refresh.sh models` through SSM (`SendCommand`): **202 "installing"** | the same |

While the host installs a new run (download, `bundle.json` check, service restart) it has no live scorer for a few
minutes, and the stream decides by the fail-open rule. If the API refuses the run after the restart, `ops.py serve`
resets the parameter to `none`.

**Step 4: use it.** Console → Live stream → *Start traffic*. `ops.py status` prints the CloudWatch dashboard link.

**Step 5: destroy everything.**

```bash
python deploy/ops.py down --all            # deletes a running training VM, empties the locked audit bucket,
                                           # terraform destroy, then the bootstrap stack; prints what is left (nothing)
```

**Bring a model back after a destroy, without retraining:** `ops.py up`, then
`bash deploy/hyperstack/bundle.sh handover <run>` (or `python deploy/hyperstack/hs.py handover <run>`): the laptop
copy goes through the same registrar, and is promoted again in the console. Only runs trained from this machine have a
laptop copy.

### Machine size and several GPUs

`hs.py pipeline --flavor n3-A100x2` (UI: Operations → Hyperstack → machine size; AWS console: Launch → Machine)
starts a bigger VM; `hs.py list --flavors` shows the sizes of your region. The ladder runs every stage whose inputs
are ready on a free GPU (`training/argus_ft/schedule.py`): on two GPUs the scorer branch (SFT scorer → distil scorer)
runs next to the explainer branch (CPT → SFT explainer → DPO → distil explainer); every other stage still runs alone,
in the listed order. One GPU behaves exactly as before. A size from the AWS console must be in the Terraform
allowlist `hyperstack.flavors`.

### Overrides

Single settings of a profile for one run, as `key=value` (the trainer's `--set`): `hs.py pipeline --profile prod --
--set=pilot.max_steps=30` (Operations: the *Overrides* box, one per line; AWS console: Launch → Overrides;
`ops.py retrain start --set pilot.max_steps=30`). Before a VM is created, every key is checked against the profile:
a key the profile does not have is refused (a typo would otherwise be ignored and the run would bill hours with the
wrong value). On AWS the console checks against the profiles `ops.py deploy` uploaded (`code/configs/`).

### Resume a failed run

A run that fails half way keeps what it finished. `train.sh` uploads the run without its checkpoints to
`handover/<run>/partial.tar` (`upload_partial.sh`, upload-only key; never registered, removed with the hand-over after
14 days), and the laptop keeps its copy when `hs.py` downloads it. To continue:

- **on Hyperstack, from the laptop**: `hs.py pipeline --profile prod --run-name <run> --resume` pushes this machine's
  copy to a new VM (UI: Operations → Hyperstack pipeline with *Resume* ticked);
- **on Hyperstack, from the AWS console**: Launch → *Runs to resume* lists every `partial.tar` (the run page's *Resume
  on Hyperstack* leads there); or `ops.py retrain start --run <run> --resume`;
- **on this machine's GPU**: the run page → *Resume*, or `python -m argus_ft.pipeline --config ... --resume`.

The ladder skips the stages `report.json` records as finished, and starts at the first unfinished one. A run whose
bundle reached S3 is never resumed (it is finished).

### VMs started from a laptop

`hs.py` deletes its VM at the end of a pipeline. If the laptop sleeps or loses its network first, the VM keeps
billing. Three guards:

- `.\argus.ps1 check` and the Operations page warn about the VM in `training/outputs/_deploy/hyperstack_vm.json`
  (a FAIL after 24 h), with *Status* and *Delete it…* buttons;
- the AWS reaper (every 30 min, whenever the stack is up) also looks at `argus-laptop-*` VMs: it deletes one only
  when its run reached S3 (or reported a failure) after the VM was created, more than `laptop_vm_grace_hours` (2) ago;
- it **never** deletes a VM whose run is saved nowhere, or one started with `--keep-vm` / `KEEP_VM=1` (label `keep=1`):
  past `training_max_hours` it e-mails once instead.

### Training started from AWS (the console or the schedule)

The retrain Lambda creates these VMs: from the console (Launch → *Train on Hyperstack*, S4b), from `python deploy/ops.py
retrain start --profile prod [--flavor F] [--set k=v ...] [--resume]`, or on a schedule. **Scheduled retraining**
(`TF_VAR_retrain_enabled=true`, then `python deploy/ops.py deploy`, which also copies the Hyperstack key to
`<name>/training`): EventBridge starts the Lambda monthly (`argus_<yyyymm>`) and quarterly (`argus_<yyyymm>_q`). The VM
gets a cloud-init script that trains and uploads. It only downloads (code, dataset, `.env`, through presigned links it
never prints), then hands setup and training to a systemd unit of their own (`argus-train`) that waits for cloud-init
to finish: the image's last boot steps (on Hyperstack, disabling `nvidia-fabricmanager`) reload systemd, and a reload
cuts a running container off the GPU. `setup_vm.sh` adds NVIDIA's `/dev/char` symlinks (a container then keeps the GPU
across a reload) and stops the automatic-update timers. Without systemd (the local rehearsal's VM container) the same
script runs in place. The run's profile, machine and resume flag are kept in `retrain/<run>/meta.json` as well (the VM
list does not return the labels) and deleted with the VM's `.env`. The reaper (every 30 min) deletes the VM once `bundle.json` landed,
once the VM reported a failure (`handover/<run>/FAILED`: exit code + the last 100 log lines, e-mailed with the alert),
or after `training_max_hours` (30). These VMs accept no SSH: the `FAILED` file and the e-mail show why a run failed.
One training VM at a time.

## 6. Script reference

**Laptop → Hyperstack: `deploy/hyperstack/`** (stdlib Python + ssh; Windows, Linux, macOS)

| Command | Does |
|---|---|
| `hs.py pipeline --profile prod\|smoke\|<profile> [--flavor F] [--resume] [--keep-vm] [--run-name R] [--replace] [-- --set=k=v ...]` | the whole run (create → push → setup → train → upload → download → delete); refuses a local run of the same name unless `--replace` (or `--resume`) |
| `hs.py create --profile P [--flavor F]` / `status` / `list [--images] [--flavors]` / `delete [-y]` | the VM (state in `training/outputs/_deploy/hyperstack_vm.json`; labels `run`, `profile`, `flavor`, `keep`) |
| `hs.py push` / `setup --profile P` / `check [--full]` | code + training settings to the VM / `setup_vm.sh` / `check.sh` on it |
| `hs.py train --profile P [--wait] [--no-upload] [--run-name R]` / `logs` | start training in tmux / follow it |
| `hs.py upload R` / `download R [--replace]` / `handover R` / `ssh` | VM → S3 hand-over / VM → laptop (checked, never mixed with a local run) / laptop → S3 hand-over / a shell |
| `pipeline.sh`, `vm.sh <cmd>`, `bundle.sh download\|upload\|handover R` | the same, as bash wrappers (`PROFILE`, `KEEP_VM`, `RUN_NAME`, `REPLACE`) |

**On the training VM:** `setup_vm.sh` (Docker + NVIDIA toolkit, `.env`, trainer image, data + model prefetch),
`train.sh` (tmux `train`; `UPLOAD_ONLY=1 bash train.sh <run>` uploads an existing run; `RESUME=1` continues one),
`upload.sh <run>`, `upload_partial.sh <run>` (a failed run's finished stages -> `handover/<run>/partial.tar`),
`live_upload.sh <run> [--loop]` (the run's progress every minute -> `handover/<run>/live/`, which the AWS console
shows live; started by `train.sh` when the hand-over is set), `report_failure.sh <run> <code>` (a failed run ->
`handover/<run>/FAILED`; called by `train.sh` and the retrain Lambda's cloud-init), `handover_cli.sh` (the upload-only
key's AWS CLI, shared), `check.sh [--full]`, `bundle.py <run dir> [--verify]`. The same scripts run on a VM started
from this machine and on one started by the retrain Lambda.

**Laptop / CI → AWS: `deploy/ops.py`**

| Command | Does |
|---|---|
| `check` · `up` · `bootstrap` | preflight · everything · state bucket (holding both stacks' state) + CI role + the two GitHub environments |
| `plan [--tag T] [--out F]` · `apply [--plan F]` · `deploy [--tag T]` | registries + images, then a saved plan (`deploy/terraform/tfplan`, and `.json` for Checkov) · exactly that plan, then code + data + database · both in one go |
| `images [names]` · `code` · `dataset [--force] [--report]` | build + push stream/platform/frontend/mlflow · code tarball → S3 (the GPU host rebuilds) · the dataset → S3 (checked, verified) + the holdout, then the dataset Lambda loads it into the database and reports (`--force`: upload again and reload every table; `--report`: only the report). The report is kept in `training/outputs/_dataset/aws.json` for the UI |
| `secrets` · `handover-env [--write]` | `.env` → `<name>/training` (also part of `up` / `apply`) · the hand-over lines for `.env` (S4a) |
| `serve <run>` · `register <run>` · `retrain start\|status\|stop [--profile P] [--flavor F] [--set k=v] [--resume]` | activate a candidate (SSM + refresh on the GPU host; the console's Promote / Activate also move the MLflow alias) · re-run the registrar (the console's *Register again*) · Hyperstack training through the Lambda (the console's Launch → *Train on Hyperstack*) |
| `user add <email> <groups…>` · `user list` | console logins |
| `status` · `down [--all] [-y]` · `audit` | URLs, services, GPU host, active run, alarms · destroy · leftovers |

**Linux Docker host (no AWS, a workstation running the compose stack):** `deploy/compose/serve.sh <run>|stop` (start
the stack and serve a run / stop serving), `apply.sh <services>` (recreate services after a `.env` change),
`check.sh [--full]` (health check: runs `deploy/check.py`). Windows: `argus.ps1 serve`, `apply`, `check`, `status`.

**Terraform: `deploy/terraform/`** ([its README](terraform/README.md)): `main.tf` composes the modules network ·
storage (S3, KMS, hand-over key) · config (Secrets Manager, SSM) · database (RDS) · streaming (Kinesis, Firehose) ·
notifications (SNS) · edge (WAF, ALB, certificate, Cognito) · registry (ECR) · gpu_host (+ `templates/`: its
`refresh.sh` syncs models, follows MLflow's `production` alias and applies the active run) · functions
(Lambdas, schedules; code in `src/`) · services (ECS Fargate) · monitoring; `environments/` holds the values per
environment; `bootstrap/`: state bucket + GitHub OIDC role.

**Terraform outputs used by tools:** `console_url`, `model_bucket`, `handover_key_id`, `handover_key_secret`
(sensitive), `gpu_instance_id`, `active_run_parameter`, `code_parameter`, `retrain_function`, `registrar_function`,
`cognito_user_pool_id`, `cognito_client_id`, `cognito_domain`, `training_secret_arn`, `cluster`, `services`,
`dataset_function`, `dataset_database`.

**The dataset: `argus_sample_data/`** ([its README](../argus_sample_data/README.md))

| Command | Does |
|---|---|
| `ingest.py check` | offline: every file against the manifest's sha256, every shard's row count, the data-quality rules |
| `ingest.py upload --bucket B` · `verify --bucket B` · `pack OUT` | check → S3 (`dataset/<version>/`, the archive, `current.json`) → verify · S3 against the manifest · the archive |
| `ingest.py database [--force]` · `create` · `load` · `lockdown` · `checks` · `report` · `reset --yes` | the database steps of `sql/argus_dataset.sql` against `--database-url` (on AWS the dataset Lambda runs `database`, reading the shards from S3) |
| `deploy/dataset_bundle.py` | the dataset Lambda's folder (`deploy/terraform/.build/dataset`: handler, ingest.py, the SQL file, the pinned driver); `ops.py` and the rehearsal build it before Terraform |

## 7. Monitoring and alarms

Namespace `Argus/<environment>`. Every alarm e-mails `alert_email` (SNS `argus-<env>-alerts`).

| Alarm | Fires when |
|---|---|
| `api-latency-p99` | the Fraud Model API's p99 seen by the stream > `latency_p99_ms` (250) for 5 min (OBJ-10) |
| `alb-5xx`, `alb-elb-5xx` | > 5 server errors in 5 min behind / from the load balancer (item 33) |
| `scoring-unreachable` | any fail-open decision |
| `scoring-auth` | the API rejected the stream's token |
| `no-live-model` | the GPU host reports no loaded scorer for 15 min |
| `drift` | `DriftPSIMax` (the largest PSI of any feature or the score) > 0.2 in the daily drift report (MLOPS-02). The report comes from `python -m argus_api.drift --publish`, run on the GPU host by `argus-drift.timer` at `drift_time` (00:30 UTC) |
| `block-rate-anomaly` | the hourly BLOCK rate leaves the band CloudWatch learned from its history (MLOPS-04) |
| `kinesis-lag` | the scorer is > 60 s behind |
| `kinesis-throttled` | writes to the transactions stream were throttled (provisioned shards full: raise `kinesis_shards` or use `ON_DEMAND`; README 16b) |
| `missed-fraud` | > 5 labelled frauds approved in 15 min |
| `gpu-host-status` | EC2 status checks fail |
| `unhealthy-*`, `cpu-*`, `memory-*` | an ECS service fails health checks / runs hot |

**Weekly report (MLOPS-03):** Mondays 03:30 UTC, `s3://…-models/reports/weekly/<date>.md|.json` and by e-mail.

## 8. Rehearse the AWS stack locally (no account)

`python deploy/local/rehearse.py` (or `.\argus.ps1 aws-local <command>`, or the UI: Operations → *Rehearse the AWS
stack locally*) applies the real Terraform to **Floci** (`floci/floci`, an open-source AWS emulator in Docker, the only
one this project uses), with the local Fraud Model API instead of the GPU host (`gpu_host_enabled=false`). The
repository's Terraform is not changed: a copy plus `deploy/local/floci_override.tf` (endpoints, local state) is applied
inside a Docker volume. The same files then deploy to AWS unchanged (a test fails if an emulator setting ever reaches
`deploy/terraform/`). Both AWS flows are rehearsed: `up` runs S4a's hand-over and MLflow approval, `training` runs S4b
(training started from the console).

| Command | Does |
|---|---|
| `up [--keep] [--no-ui] [--handover-run R]` | the emulator (with its web console unless `--no-ui`), the stack, the dataset, the hand-over of a laptop run (default: the run the local API serves), the stream, every check; then `destroy` and `down`. `--keep` stops after the checks and leaves it all running |
| `training` | after `up --keep` and `.\argus.ps1 unserve` (it needs the GPU): training started from the emulated console, end to end (about 1 to 2 hours), then every check again |
| `verify` | every check again, on a kept stack |
| `dataset [--force]` | the dataset into the emulated data bucket and database again (UI: Operations → Dataset to the local AWS stack) |
| `destroy` | `terraform destroy` as `ops.py down` runs it, then every "gone" check |
| `down` | removes the emulator and everything the rehearsal started (*What `down` removes*, below) |

Expected result: every check PASS (`verify` after `training` includes the hand-over, the console's training, Promote /
Activate and the reaper), and after `destroy` every "gone" check PASS.

What it checks (PASS / FAIL each, exit 1 on any FAIL):

- every resource of the stack is created, and a second `terraform plan` changes nothing (no perpetual diff);
- Kinesis streams, Firehose to the audit bucket, the task definitions, secrets resolved as ECS injects them;
- the stream task, started from its task definition: consumes Kinesis, reaches the Fraud Model API (serve a run
  first: `.\argus.ps1 serve <run>`), replays the holdout from S3, publishes decisions, sends the BLOCK alert to SNS,
  publishes its CloudWatch metrics, and its task role allows every call it makes;
- the CloudWatch alarms and dashboard, the schedules, the S3 -> registrar trigger;
- a Lambda really runs: the weekly report (CloudWatch -> S3 -> SNS);
- the dataset: `ingest.py` puts it into the data bucket as `ops.py deploy` does; the **dataset Lambda** loads it into
  the emulated RDS PostgreSQL (database `argus_data`), a second ingest adds nothing, a forced re-ingest reloads every
  table, and its report (what the console's Dataset page reads) matches the manifest with every data-quality check at
  0. With `up --keep`, `rehearse.py dataset [--force]` (UI: Operations → Dataset to the local AWS stack) runs it again;
  the Dataset page of the UI shows the last report;
- **the hand-over, end to end (flow S4a)**, as a Hyperstack run takes it (`--handover-run <run>`, default the run the local API
  serves): MLflow is started from its task definition (image `deploy/images/mlflow`, RDS backend) under the Cloud Map
  name the registrar calls; `hs.py handover <run>` uploads the laptop copy with the **upload-only key** Terraform
  created; that upload's S3 event must start the **registrar Lambda** by itself (nothing invokes it), which checks every
  sha256, copies the run to `models/<run>/`, registers it in MLflow (`argus-fraud`, tags run and status) and empties
  `handover/<run>/`; the **GPU host's own model sync** (the `aws s3 sync` line of `refresh.sh`, run as written) pulls
  it into an emulated `/opt/argus/outputs/`; the scoring image's bundle check (`argus_ft.bundle --verify`, what the API
  runs before it loads a run) passes on that copy; `ops.py`'s activation rule refuses anything but a `candidate`
  (a smoke run is `test`: refused); the approval in MLflow (the `production` alias on its version) runs the GPU host's
  own `promote()` (`refresh.sh`), which refuses it the same way and tags the version; and the stream's decisions come
  from that run;
- **training started from the console (flow S4b)** (`rehearse.py training`, after `up --keep` and `.\argus.ps1 unserve`: it
  needs the GPU; about 1 to 2 hours): the **console task** is started from its task definition (outputs sidecar,
  platform, frontend; open http://127.0.0.1:8015 to use it like the AWS console) and its *Train on Hyperstack* call
  goes to the **retrain Lambda**, which talks to a **stand-in for Hyperstack's API**
  (`deploy/local/hyperstack_standin.py`: Hyperstack is never called; only the rehearsal points the Lambda at it, with
  `HYPERSTACK_API_URL`). The VM is a
  **stand-in container** (`deploy/local/vm/Dockerfile`: Ubuntu 22.04, Docker CLI, NVIDIA Container Toolkit, like the
  Hyperstack image) that runs the Lambda's **cloud-init unchanged** but for its folder: presigned code, dataset and
  `.env` (never the Hyperstack key), `setup_vm.sh`, `train.sh` (smoke, on this machine's GPU), `upload.sh` with the
  upload-only key → the registrar → MLflow. Then: the GPU host's model sync and bundle check on that run, the console's
  Registry lists it, the console's **Promote** and **Activate** (called as the buttons call them, with two names)
  refuse both handed-over runs because they are `test` runs, and neither SSM nor MLflow's alias moves. The **reaper**
  (the retrain Lambda's 30-minute schedule) deletes the VM and its `.env` once the bundle is in S3. The success path of
  a promotion needs a `candidate`, which only a production run on an A100 makes: the platform's Floci tests cover it
  (`platform/tests/test_aws_serving.py`);
- **destroy**, as `ops.py down` does it: the Object Lock audit bucket is emptied with the GOVERNANCE bypass (one
  decision is archived first; whether the emulator refuses a plain delete is reported: AWS does), then
  `terraform destroy`; the state must be empty and no service (S3, Kinesis, Firehose, Lambda, SNS, SQS, secrets, ECS,
  ECR, RDS, alarms, dashboards, log groups, schedules, SSM, IAM, load balancers, KMS aliases, VPCs) may list anything
  of the stack. `up --keep` skips it; `destroy` runs it later.
- **web console (on by default)**: Floci's console comes with the emulator (`FLOCI_UI_ENV` in `rehearse.py`: image
  `floci/floci-ui:0.11.0` pinned, container `floci-aws-argus-aws-local-ui`, published on 127.0.0.1:4500 only, stopped
  with the emulator). Open http://127.0.0.1:4566/_floci/ui; it starts on the first visit. `down` removes it; `clean`
  removes its image. `up --no-ui` leaves it out. The Live stream's own Floci (`.\argus.ps1 stream`, compose service
  `floci`) has one too: http://127.0.0.1:4567/_floci/ui, moving on to 127.0.0.1:4501; `stream stop` and `down`
  remove it.

**What `down` removes.** Floci runs RDS, ECR, the Lambda functions and EC2 instances as real containers; `down`
removes them with their volumes, the Docker networks Floci made for EC2, the emulator, the stream and MLflow tasks, the emulated GPU host's
volume, the MLflow and AWS CLI images the hand-over used, what `training` started (the console task, the Hyperstack
stand-in, the VM stand-in with its training containers, their volumes and network, the VM image and the images it is
built from or pulls) and the state (it fails if anything is left).

The "no perpetual diff" check ignores only two known Floci differences (`EMULATOR_QUIRKS` in
`deploy/local/rehearse.py`): a security group reference returned as `<account>/sg-...`, and an anomaly-band alarm
returned without its `ThresholdMetricId`. AWS returns both as Terraform wrote them. After destroy, Floci's RDS leaves a
`/aws/rds/instance/<name>/error` log group that AWS does not create (the database exports no logs); the check names it
and does not count it. Not shown on an emulator: IAM enforcement, real networking (load balancer, security groups),
the Cognito sign-in page, Fargate capacity, the GPU host booting (EC2 user_data, image build, vLLM on the L4; its model
sync, bundle check and `promote()` are rehearsed), Hyperstack itself (a stand-in API and VM) and account quotas
(section 9). The ECS services stay at 0 tasks (their images are not pushed to the emulator; the rehearsal starts the
stream, MLflow and console tasks from their task definitions itself).

**Only the rehearsal points the tools at stand-ins.** `hs.py` and the VM's hand-over scripts (`handover_cli.sh`, which
`upload.sh`, `live_upload.sh` and `report_failure.sh` use) pass `AWS_ENDPOINT_URL` to their AWS CLI container, and
`--network $ARGUS_AWS_CLI_NETWORK` with it, only when `AWS_ENDPOINT_URL` is set. The retrain Lambda calls
`HYPERSTACK_API_URL` instead of Hyperstack's API only when that is set: Terraform never sets it, and `hs.py` always
calls the real API. On AWS none of these is set.

## 9. First real deployment: what only AWS and Hyperstack can confirm

- [ ] Hyperstack: the flavour / image names in your region (`hs.py list --images` / `--flavors`), VM creation, cloud-init on scheduled runs.
- [ ] A 2-GPU flavor: two stages really share the VM side by side (tested here with a stand-in ladder, not on two GPUs).
- [ ] Resume on a real VM: `partial.tar` uploads and a new VM continues from it (tested on Floci S3 and with stand-in stages).
- [ ] The reaper and a real laptop VM (labels, grace period, the e-mail): tested against a stand-in Hyperstack API.
- [ ] GPU host: the Deep Learning AMI boots with Docker + the NVIDIA runtime; the images build from the code tarball;
      the vLLM FP8 scorer and AWQ explainer fit the L4 (24 GB) with the default memory shares (0.25 / 0.45).
- [ ] Firehose writes into the Object-Lock audit bucket (`decisions/`): objects appear there and the Firehose metric
      `DeliveryToS3.Success` is 1 (S3 wants a checksum on every write to a bucket with default retention; Floci does
      not enforce it). `down` empties it with the governance bypass.
- [ ] The dataset Lambda in the private subnets: it reaches S3 through the gateway endpoint and RDS on 5432 (security
      groups), loads `argus_data` in about a minute, and the console's Dataset page shows its report and re-ingests.
- [ ] The GPU host's dataset step (`sync_dataset` in `refresh.sh`): it downloads the archive, builds its serving data
      with the training image, and runs again only when the archive changes (its ETag).
- [ ] The console's S3 sync sidecar brings the reference files of the version `dataset/current.json` names to the
      Dataset page (tested on Floci, including a rollback to an older version).
- [ ] The GPU host's audit log reaches `s3://<audit bucket>/scoring-audit/<instance id>/` within 5 minutes of the
      first decisions (`refresh.sh` → `argus_api.audit_archive`; the upload with `--checksum-algorithm`, which
      Object Lock requires, is tested on Floci, which does not enforce Object Lock).
- [ ] MLflow under `/mlflow` (`--static-prefix`): the UI and the REST API (registrar) both answer there.
- [ ] The promotion paths with a real `candidate`: Registry → *Promote* (two signed-in users) sets SSM, runs
      `refresh.sh models` on the GPU host through `SendCommand` and moves the `production` alias; an alias set in the
      MLflow UI is picked up by the GPU host's `promote()` within 5 minutes (it reaches MLflow's Cloud Map name on 5000:
      rule `gpu-mlflow`) and the version shows the `promotion` tag. (Rehearsed on Floci only with `test` runs, which
      are refused; the success path is covered by Floci tests: `platform/tests/test_aws_serving.py`,
      `deploy/tests/test_promote.py`.) Confirmed 2026-12-23 for Registry → *Promote* with two signed-in users: the
      GPU host installed the `candidate` and serves it; the MLflow-UI alias path is not yet confirmed.
- [ ] Registry → *Register again* invokes the registrar asynchronously and the hand-over leaves the waiting list.
- [x] Launch → *Train on Hyperstack* from the real console: the retrain Lambda creates the VM through the real
      Hyperstack API (rehearsed against a stand-in) and the run appears live on Runs. Confirmed 2026-12-23: a `smoke`
      run on n3-L40x1 trained all 17 stages, live on Runs, handed over, registered (MLflow version, status `test`,
      Promote refused), and the reaper deleted the VM. The first attempt had failed at its first stage (`No CUDA GPUs
      are available`: the image's boot reloaded systemd after training had started); training now waits for
      cloud-init ([section 5](#training-started-from-aws-the-console-or-the-schedule)).
- [x] ALB → Cognito sign-in with the self-signed certificate; the platform reads the groups. Confirmed 2026-12-23
      (two users, `mlops` + `approver`, MFA). (The load balancer calls
      Cognito's token endpoint itself: its group allows HTTPS out for that, rule "HTTPS to the Cognito login endpoints".)
- [ ] WAF: the managed rule groups allow the console's normal use (rule drafts, approvals; the body-size rule only
      counts) and the rate limit blocks a flood from one address; blocked requests appear in `aws-waf-logs-<name>`.
- [ ] The ALB's access logs and the VPC flow logs arrive (logs bucket `alb/`, log group `/vpc/<name>/flow`).
- [ ] The scoped deploy role is enough for a whole CI plan + apply + destroy (Floci does not check IAM). If AWS
      refuses an action, add it to `aws_iam_role_policy.stack` in `bootstrap/main.tf`; after a few deployments, IAM
      Access Analyzer can generate a tighter policy from the role's CloudTrail activity.
- [ ] The first `ops.py up` moves the bootstrap's state into the state bucket (`argus/bootstrap/terraform.tfstate`),
      and a push to `main` stops at the `production` environment until the reviewer approves the plan.
- [ ] The BLOCK-rate anomaly alarm on a metric-math expression (it needs about a day of traffic to learn).
- [x] At least one of `gpu_instance_types` is offered in one of the two zones (the quota alone is not enough).
      Confirmed 2026-12-23: Mumbai had no g6.xlarge for hours; the retries got a g5.xlarge (A10G) in ap-south-1a,
      which served a HYBRID run (XGBoost scorer + AWQ explainer, about 10 GB of GPU memory). To check offerings:
      `aws ec2 describe-instance-type-offerings --location-type availability-zone --filters Name=instance-type,Values=g6.xlarge,g5.xlarge,g6e.xlarge --region ap-south-1`.
      Offered is not in stock: one instant EC2 Fleet request asks for every listed type in both zones, and while
      none is in stock `ops.py up` asks for the GPU host alone again every 30 s (`ARGUS_GPU_WAIT_MIN`, default 60
      minutes), then builds the rest of the stack. Spot is not used (the account's policy refuses it).
- [ ] Never approve a plan (CI or local) that replaces or destroys `module.gpu_host` while the host serves: a
      replacement deletes the running host before AWS is asked for a new one. A change to its user data, launch
      template, `gpu_instance_types` order or `gpu_serving` replaces it.
      The subnets use the region's own zones only (never an opted-in Local Zone).
- [ ] The vLLM image (`vllm_image`) runs on the Deep Learning AMI's NVIDIA driver (its CUDA version), with the flags
      the GPU host passes (`--convert classify`, the pooler config): the same tag runs on this machine's GPU.
- [ ] The GPU host builds the training and scoring images with its own `docker build` (no BuildKit-only syntax in
      the Dockerfiles; a test checks it), and every image installs its frozen package set (`constraints.txt`).
- [ ] The GPU host's root disk (`gpu_root_gb`) over time: `refresh.sh` keeps a copy of every registered run under
      `models/` next to the images; watch the disk after a few production runs (delete old runs from `models/`, or
      raise `gpu_root_gb`).
- [ ] A brand-new account's first `ops.py up` may stop on IAM propagation or "unable to assume the ECS service-linked
      role": run it again (Terraform continues where it stopped).
- [x] `ops.py down`: the network interfaces of the Lambdas in the VPC take 20-40 minutes to be released, so
      `terraform destroy` waits on their security groups and subnets; that is AWS, not a hang. Seen on 2026-12-23:
      four Lambda interfaces (dataset, registrar) held the private subnets after the functions were gone.
- [ ] The first real `ops.py down --all`: the audit bucket empties (GOVERNANCE only), `terraform destroy` completes,
      `ops.py audit` lists nothing, the KMS key shows "pending deletion" (7 days, no cost) and no ARGUS VM is left.

## 10. Troubleshooting

| Symptom | Look at |
|---|---|
| Console 503 | `ops.py status` (ECS rollout); CloudWatch log groups `/ecs/argus-prod/*` |
| No live model | `aws ssm start-session --target <gpu_instance_id>` → `journalctl -u argus-serving -u argus-models`; log group `/ec2/argus-prod/gpu-host` |
| Dataset Lambda failed / Dataset page shows "does not match" | `python deploy/ops.py dataset --report`; log group `/aws/lambda/argus-prod-dataset`; `ops.py dataset --force` reloads every table |
| Run not registered | console → Registry → *Hand-overs waiting for the registrar* → *Register again* (or `ops.py register <run>`); log group `/aws/lambda/argus-prod-registrar` (a retry skips files already copied) |
| `serve refused` / console 409 on Promote or Activate | the run is not a candidate (test, rejected or unverified): the run page says why; train with `PROFILE=prod` |
| Promote says "production alias not moved" | the run is live, but MLflow could not be reached or has no `argus-fraud` version tagged with the run: Registry → hand-overs; the MLflow task's log group |
| The `production` alias set in the MLflow UI, nothing happens | the version's `promotion` tag says why (`refused: status ...`, `refused: no run tag`); no tag yet: the run is not in `models/` (registered?) or the next 5-minute pass has not run: `journalctl -u argus-models` on the GPU host. The host acts once per alias move: move it away and back to retry |
| Console activation says "installing" for long | `journalctl -u argus-models` on the GPU host (through SSM); the run must be under `s3://…-models/models/<run>/` (registered) |
| *Train on Hyperstack* fails | the console shows the retrain Lambda's answer; log group `/aws/lambda/argus-prod-retrain` (no `HYPERSTACK_API_KEY` in `<name>/training`: put it in `.env`, then `ops.py secrets`; a flavor outside `hyperstack.flavors`; another training VM still running) |
| Training VM still billing | `hs.py status` / `hs.py delete -y` (the Operations page shows a leftover VM); scheduled runs: `ops.py retrain status` / `retrain stop --vm-id ID` |
| A run failed half way | resume it ([section 5](#resume-a-failed-run)): `hs.py pipeline --profile P --run-name R --resume` / console Launch → Runs to resume |
| "unknown override" before a VM starts | the key is not a setting of that profile: check `training/configs/<profile>.yaml` (and `base.yaml`) |
| `down` leaves the audit bucket | a COMPLIANCE lock: it cannot be deleted before the retention ends (by design) |
| `down` repeats `Still destroying...` on subnets / security groups, or stops with `DependencyViolation` | the deleted Lambdas' network interfaces: AWS frees them after 20-40 minutes. Wait, or run `down` again later (it deletes only what is left) |
| `up` / `plan` on Windows: `docker login` → `The stub received bad data` | the ECR token (long with an assumed role or SSO) does not fit the Windows Credential Manager: a Docker config of its own with `credHelpers` for the registry ([SETUP.md, E2](../SETUP.md#e2-check-then-bring-it-up)) |
| Console training: `No CUDA GPUs are available` at the first GPU stage (`Can't initialize NVML` before it) | a systemd reload while training ran. The retrain Lambda waits for cloud-init now ([section 5](#training-started-from-aws-the-console-or-the-schedule)); with older code deployed: `ops.py deploy`, then resume the run |
| Console training: VM ACTIVE, nothing on Runs | Hyperstack console → the VM → Console Logs (`[argus]` lines; setup itself logs to `/var/log/argus-train.log` and the journal of unit `argus-train`); a setup error writes `handover/<run>/FAILED` |
| Console: Training VMs shows no profile | a VM started by older code (no `retrain/<run>/meta.json`); later starts show it |
| Console: System page shows the vLLM scorer down | a HYBRID run (XGBoost scorer in-process): by design; health shows `scorer: ok` |
| `hs.py handover` says `upload failed (3 attempts)` | the network or this machine dropped the upload three times: run the same `hs.py handover <run>` again; it sends only what is missing, and `bundle.json` (the registrar's trigger) goes last |
| Rehearsal: `Cannot allocate memory` in the hand-over, or the emulator exits 137 | the Docker VM is full (both vLLM servers + the stack + a ~3 GB upload): the stream needs only the scorer, so `docker compose stop explainer` before `aws-local up`, or give Docker more memory (WSL: `memory=` in `%UserProfile%\.wslconfig`). The emulator keeps S3 objects on disk, not in memory |
