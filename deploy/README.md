# ARGUS deployment: Hyperstack trains, AWS (ap-south-1) serves

The main [README](../README.md) runs everything on one machine with Docker ([SETUP.md](../SETUP.md)). This folder
takes the same solution to real infrastructure (Plan D):

- **Hyperstack** (an A100 VM, created and deleted through the Hyperstack API) **only trains**. A finished run's bundle
  goes to an S3 hand-over prefix, and a laptop copy is kept.
- **AWS ap-south-1** runs everything else: the admin console behind a Cognito login, the Fraud Model API on a GPU host,
  MLflow, the real-time stream (Kinesis → scorer → decision → action), the audit archive, monitoring and scheduled
  retraining.
- **GitHub Actions** tests every push and deploys `main` without stored AWS keys.
- **`terraform destroy` removes everything**, including what other stacks keep "persistent": models, the audit
  archive, the database, secrets and registries. The laptop copy of each run lets you bring a model back without
  retraining.

```
 Hyperstack (deploy/hyperstack)          AWS ap-south-1 (deploy/terraform, own VPC)
 ┌──────────────────────────────┐        ┌──────────────────────────────────────────────────────────────────────┐
 │ A100 VM, training only       │ upload │ S3 models/handover/<run>/ ──► registrar Lambda (sha256 check) ──►      │
 │ hs.py: create → setup →      │──only──►   models/<run>/ + MLflow registry (RDS PostgreSQL) + SNS e-mail      │
 │ train → upload → download →  │  key   │                                                                       │
 │ delete (billing stops)       │        │ ALB (HTTPS) + Cognito (MFA) ──► console (Fargate: frontend + platform) │
 └──────────────▲───────────────┘        │                             ├─► /mlflow (Fargate) · /live (stream)    │
     laptop copy │ training/outputs/<run>│ GPU host g6.xlarge (L4): Fraud Model API :8080, vLLM scorer + explainer│
                 │                       │   redis; images built on the host from the code in S3; models from S3  │
 retrain Lambda ─┘ (monthly / quarterly, │ Kinesis transactions ─► stream (Fargate) ─► decisions ─► Firehose ─► S3 │
  off by default; reaper every 30 min)   │   audit (Object Lock) · SNS actions · CloudWatch alarms + dashboard    │
                                         └──────────────────────────────────────────────────────────────────────┘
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
| Hyperstack VM (n3-A100x1 by default; x2 / x4 on request) | `training` image: the argus_ft ladder for `PROFILE=prod` (configs/prod_a100.yaml), `smoke` (the test profile) or another profile of `training/configs/` | created per run, deleted after it (`pipeline` always deletes unless `KEEP_VM=1`; it keeps the VM, loudly, only if the run would otherwise be lost). With 2+ GPUs independent stages run side by side |
| AWS EC2 g6.xlarge (NVIDIA L4 24 GB), public subnet, no inbound from the internet | Docker Compose: `scoring` (Fraud Model API), `vllm-scorer` (the run's FP8 scorer), `explainer` (AWQ), `redis` | Deep Learning AMI; builds `argus-training` / `argus-scoring` from the code tarball in S3; syncs `s3://…-models/models/` every 5 min; daily drift job (`argus_api.drift --publish`) |
| AWS Fargate | `console` (frontend nginx + platform + an S3 sync sidecar), `mlflow`, `stream` | console and MLflow on Fargate Spot; the stream on-demand |
| AWS managed | ALB + ACM, Cognito, RDS PostgreSQL 17 (db.t4g.micro), Kinesis ×2, Firehose, S3 ×4, KMS, Secrets Manager, SSM, ECR ×4, Lambda ×3, EventBridge Scheduler, SNS, CloudWatch | everything in Terraform state, everything destroyed by `down` |
| Laptop | `training/outputs/<run>` copies of every trained run; `deploy/ops.py`, `deploy/hyperstack/hs.py` | the only place a model survives a full destroy |

**Model flow.** Train on Hyperstack → `upload.sh` sends the bundle with an upload-only key (files first, `bundle.json`
last) → the registrar Lambda checks every sha256, copies the run to `models/<run>/`, registers it in MLflow (model
`argus-fraud`, tags `run` and `status`) and e-mails you → you review it in the console and activate it (or
`python deploy/ops.py serve <run>`) → the GPU host serves it. Test runs (smoke) and rejected runs are refused.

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
| GPU host | g6.xlarge on-demand (`gpu_spot = true`: ~60% less, may be interrupted) | 1.00 |
| GPU host disk | 150 GB gp3 | 0.02 |
| Fargate | stream 0.5 vCPU / 1 GB on-demand; console + MLflow 0.5 vCPU / 1 GB each on Spot | 0.05 |
| Load balancer | ALB + ~1 LCU | 0.03 |
| RDS | db.t4g.micro + 20 GB gp3 | 0.03 |
| Kinesis | 2 streams × 1 provisioned shard (`kinesis_shards`; `kinesis_mode = ON_DEMAND` bills per stream-hour and GB instead) | 0.04 |
| Public IPv4 addresses | ALB (2), tasks (3), GPU host (1) | 0.03 |
| VPC interface endpoint | SNS, 1 AZ (only with `nat_mode = none`: the registrar Lambda needs it) | 0.01 |
| Secrets Manager, KMS, alarms, logs, Lambda, Firehose, S3 | | < 0.02 |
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
- Only `allowed_cidrs` (default: your public IP) reaches the load balancer. The GPU host, the tasks and RDS accept
  traffic only from the security groups that need them (stream/console → GPU host 8080, console → 8000, ALB → tasks,
  MLflow → RDS 5432, registrar Lambda → MLflow).
- Login: Cognito user pool (admin-created users only, TOTP MFA required, groups `analyst`, `approver`, `support`,
  `mlops`). The ALB authenticates every request (`authenticate-cognito`, 8 h session) before the console, `/mlflow`
  or `/live` see it; the platform verifies the ALB's signed headers and reads the groups.
- Secrets: Secrets Manager (KMS), never in an image, a log, Terraform variables or GitHub.
  `<name>/app` (generated): scoring tokens, stream control key, MLflow DB password, Redis password.
  `<name>/training` (from your `.env` via `ops.py secrets`): Supabase, HF token, Hyperstack key, hand-over key,
  SSH public key.
- Hyperstack gets an **upload-only** key: `PutObject` under `handover/` and nothing else (no read, no list outside
  it, no delete). Scheduled training VMs never get the Hyperstack API key; their `.env` comes from a presigned URL
  valid for 6 hours and is deleted when the VM is reaped.
- S3: all buckets private, TLS-only, encrypted (the model bucket with the stack's KMS key), the model bucket
  versioned and access-logged (every model download is recorded).
- CI: GitHub OIDC role, usable only by the `production` environment, which deploys from `main` only.

## 4. Settings

Everything comes from the git-ignored `.env` at the repository root (or the environment). Only AWS credentials and,
for Hyperstack, its API key are required.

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
| `HYPERSTACK_API_KEY` | hs.py, retrain Lambda | Hyperstack console → API keys |
| `HYPERSTACK_SSH_KEY` | hs.py | `~/.ssh/id_ed25519` (create one with `ssh-keygen -t ed25519`) |
| `HYPERSTACK_REGION`, `HYPERSTACK_FLAVOR`, `HYPERSTACK_IMAGE` | hs.py | `CANADA-1`, `n3-A100x1`, `Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker` (`hs.py list --images` / `--flavors` show the names); `--flavor` overrides the size per run |
| `TF_VAR_hyperstack` | Terraform | region, default flavor, `flavors` (the sizes the console and the retrain Lambda may start: default `n3-A100x1`, `x2`, `x4`), image |
| `TF_VAR_laptop_vm_grace_hours` | Terraform | `2`: how long after its run reached S3 the reaper waits before deleting a VM started from a laptop |
| `TF_VAR_kinesis_mode`, `TF_VAR_kinesis_shards`, `TF_VAR_stream_batch_size` | Terraform | `PROVISIONED`, `1` (shards per stream), `32`: the stream's capacity ([README, section 16b](../README.md#16b-festive-peaks-capacity-and-scaling)) |
| `SUPABASE_URL`, `SUPABASE_KEY`, `HF_TOKEN` | training VM | the dataset; `HF_TOKEN` is optional (every model is ungated; a token raises download limits) |
| `ARGUS_MODEL_BUCKET`, `ARGUS_HANDOVER_KEY_ID`, `ARGUS_HANDOVER_KEY_SECRET` | training VM | written by `python deploy/ops.py handover-env --write` after `up` |

## 5. Runbook

Commands from the repository root. Windows PowerShell: `python`; Linux / macOS: `python3`.

**Step 1: deploy AWS (≈ 25 min; the GPU host then builds its images in the background, ≈ 15–25 min).**

```bash
python deploy/ops.py check                 # read-only: tools, identity, quotas (G/VT vCPUs for g6.xlarge), name clashes
python deploy/ops.py up                    # bootstrap (state bucket, CI role) -> images -> code + data -> terraform apply
python deploy/ops.py user add you@example.com mlops approver    # e-mailed temporary password; MFA set at first sign-in
python deploy/ops.py handover-env --write  # the upload-only key into .env (for Hyperstack)
```

The first `up` prints the console URL. A new AWS account has a G/VT vCPU quota of 0: `check` says so; request 4
(Service Quotas → EC2 → *Running On-Demand G and VT instances*) a day ahead.

**Step 2: train on Hyperstack (unattended; the VM is deleted at the end).**

```bash
PROFILE=smoke bash deploy/hyperstack/pipeline.sh      # first: the test profile proves the whole path (~30 min)
PROFILE=prod  bash deploy/hyperstack/pipeline.sh      # the production run (A100, 10-20 h)
# Windows: python deploy/hyperstack/hs.py pipeline --profile prod
```

It creates the VM (SSH open to your IP only), copies the code and the training settings, runs `setup_vm.sh` and
`train.sh`, uploads the bundle to the hand-over, downloads the laptop copy to `training/outputs/<run>` (checked
against `bundle.json`) and deletes the VM. Every step also exists alone (`vm.sh`, `bundle.sh`,
[section 6](#6-script-reference)) and in the UI (Operations → Hyperstack).

**Step 3: activate the run.** The registrar e-mails you when the run is registered. Review it in the console (Runs),
then activate it there (Scoring → Deployments; a second signed-in user approves it on the Approvals page), or:

```bash
python deploy/ops.py serve argus_prod_a100   # refuses anything but a candidate; waits for /v1/health
```

Only a `candidate` (measured and GO on the holdout) is accepted. Both ways record the run in the SSM parameter
`active_run_parameter`, which the GPU host reads every 5 minutes and after every restart:

| The GPU host... | Console activation | `ops.py serve` |
|---|---|---|
| already has the run loaded | the API switches at once (200); the SSM parameter records it, so a restart keeps it | sets the parameter, runs `refresh.sh models`, waits for health |
| does not have it yet | the platform checks the run's synced report (not a candidate → 409), sets the parameter and runs `/opt/argus/bin/refresh.sh models` through SSM: **202 "installing"** | the same |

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
copy goes through the same registrar.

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

**Scheduled retraining** (`TF_VAR_retrain_enabled=true`, then `python deploy/ops.py secrets`): EventBridge starts the
retrain Lambda monthly (`argus_<yyyymm>`) and quarterly (`argus_<yyyymm>_q`). It creates the VM with a cloud-init
script that trains and uploads; the reaper (every 30 min) deletes the VM once `bundle.json` landed, once the VM
reported a failure (`handover/<run>/FAILED`: exit code + the last 100 log lines, e-mailed with the alert), or after
`training_max_hours` (30). These VMs accept no SSH: the `FAILED` file and the e-mail show why a run failed. One training VM at a time. By hand: `python deploy/ops.py retrain start --profile prod [--flavor F] [--set k=v ...] [--resume]`.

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
`train.sh` (tmux `train`; `UPLOAD_ONLY=1 bash train.sh <run>` uploads an existing run; `RESUME=1` continues one), `upload.sh <run>`,
`upload_partial.sh <run>` (a failed run's finished stages -> `handover/<run>/partial.tar`),
`live_upload.sh <run> [--loop]` (the run's progress every minute -> `handover/<run>/live/`, which the AWS console
shows live; started by `train.sh` when the hand-over is set), `report_failure.sh <run> <code>` (a failed run -> `handover/<run>/FAILED`; called by `train.sh` and the retrain
Lambda's cloud-init), `handover_cli.sh` (the upload-only key's AWS CLI, shared), `check.sh [--full]`,
`bundle.py <run dir> [--verify]`.

**Laptop / CI → AWS: `deploy/ops.py`**

| Command | Does |
|---|---|
| `check` · `up` · `bootstrap` · `deploy [--tag T]` | preflight · everything · state bucket + CI role · images + code + data + apply |
| `images [names]` · `code` · `dataset` | build + push stream/platform/frontend/mlflow · code tarball → S3 (the GPU host rebuilds) · holdout + serving data → S3 |
| `secrets` · `handover-env [--write]` | `.env` → `<name>/training` · the hand-over lines |
| `serve <run>` · `register <run>` · `retrain start\|status\|stop [--profile P] [--flavor F] [--set k=v] [--resume]` | activate a run · re-run the registrar · Hyperstack training through the Lambda (the console's options) |
| `user add <email> <groups…>` · `user list` | console logins |
| `status` · `down [--all] [-y]` · `audit` | URLs, services, GPU host, active run, alarms · destroy · leftovers |

**Linux Docker host (no AWS, a workstation running the compose stack):** `deploy/compose/serve.sh <run>|stop` (start
the stack and serve a run / stop serving), `apply.sh <services>` (recreate services after a `.env` change),
`check.sh [--full]` (health check: runs `deploy/check.py`). Windows: `argus.ps1 serve`, `apply`, `check`, `status`.

**Terraform: `deploy/terraform/`** network · alb (ALB, certificate, Cognito) · ecs (ECR, SSM, IAM, ECS services) ·
gpu (+ `templates/`) · rds · storage (S3, KMS, hand-over key) · secrets · kinesis (+ Firehose) · lambda (+ `lambda/`) ·
monitoring · outputs. `bootstrap/`: state bucket + GitHub OIDC role.

**Terraform outputs used by tools:** `console_url`, `model_bucket`, `handover_key_id`, `handover_key_secret`
(sensitive), `gpu_instance_id`, `active_run_parameter`, `code_parameter`, `retrain_function`, `registrar_function`,
`cognito_user_pool_id`, `cognito_client_id`, `cognito_domain`, `training_secret_arn`, `cluster`, `services`.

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

`python deploy/local/rehearse.py up|verify|down` (or `.\argus.ps1 aws-local up`, or the UI: Operations) applies the
real Terraform to **Floci** (`floci/floci`, an open-source AWS emulator in Docker, the only one this project uses),
with the local Fraud Model API instead of the GPU host (`gpu_host_enabled=false`). The repository's Terraform is not
changed: a copy plus `deploy/local/floci_override.tf` (endpoints, local state) is applied inside a Docker volume. The
same files then deploy to AWS unchanged (a test fails if an emulator setting ever reaches `deploy/terraform/`).

What it checks (PASS / FAIL each, exit 1 on any FAIL):

- every resource of the stack is created, and a second `terraform plan` changes nothing (no perpetual diff);
- Kinesis streams, Firehose to the audit bucket, the task definitions, secrets resolved as ECS injects them;
- the stream task, started from its task definition: consumes Kinesis, reaches the Fraud Model API (serve a run
  first: `.\argus.ps1 serve <run>`), replays the holdout from S3, publishes decisions, sends the BLOCK alert to SNS,
  publishes its CloudWatch metrics, and its task role allows every call it makes;
- the CloudWatch alarms and dashboard, the schedules, the S3 -> registrar trigger;
- a Lambda really runs: the weekly report (CloudWatch -> S3 -> SNS);
- **destroy**, as `ops.py down` does it: the Object Lock audit bucket is emptied with the GOVERNANCE bypass (one
  decision is archived first; the lock must refuse a plain delete), then `terraform destroy`; the state must be empty
  and no service (S3, Kinesis, Firehose, Lambda, SNS, SQS, secrets, ECS, ECR, RDS, alarms, dashboards, log groups,
  schedules, SSM, IAM, load balancers, KMS aliases, VPCs) may list anything of the stack. `up --keep` skips it;
  `destroy` runs it later.
- **web console (on by default)**: Floci's console comes with the emulator (`FLOCI_UI_ENV` in `rehearse.py`: image
  `floci/floci-ui:0.11.0` pinned, container `floci-aws-argus-aws-local-ui`, published on 127.0.0.1:4500 only, stopped
  with the emulator). Open http://127.0.0.1:4566/_floci/ui; it starts on the first visit. `down` removes it; `clean`
  removes its image. `up --no-ui` leaves it out. The Live stream's own Floci (`.\argus.ps1 stream`, compose service
  `floci`) has one too: http://127.0.0.1:4567/_floci/ui, moving on to 127.0.0.1:4501; `stream stop` and `down`
  remove it.

Floci runs RDS, ECR, the Lambda functions and EC2 instances as real containers; `down` removes them with their
volumes, the Docker networks Floci made for EC2, the emulator, the stream task and the state (it fails if anything is
left). The "no perpetual diff" check ignores only two known Floci differences (`EMULATOR_QUIRKS` in
`deploy/local/rehearse.py`): a security group reference returned as `<account>/sg-...`, and an anomaly-band alarm
returned without its `ThresholdMetricId`. AWS returns both as Terraform wrote them. After destroy, Floci's RDS leaves a
`/aws/rds/instance/<name>/error` log group that AWS does not create (the database exports no logs); the check names it
and does not count it. Not shown on an emulator: IAM enforcement, real networking (load
balancer, security groups), the Cognito sign-in page, Fargate capacity, the GPU host and account quotas (section 9).
The ECS services stay at 0 tasks (their images are not pushed to the emulator).

## 9. First real deployment: what only AWS and Hyperstack can confirm

- [ ] Hyperstack: the flavour / image names in your region (`hs.py list --images` / `--flavors`), VM creation, cloud-init on scheduled runs.
- [ ] A 2-GPU flavor: two stages really share the VM side by side (tested here with a stand-in ladder, not on two GPUs).
- [ ] Resume on a real VM: `partial.tar` uploads and a new VM continues from it (tested on Floci S3 and with stand-in stages).
- [ ] The reaper and a real laptop VM (labels, grace period, the e-mail): tested against a stand-in Hyperstack API.
- [ ] GPU host: the Deep Learning AMI boots with Docker + the NVIDIA runtime; the images build from the code tarball;
      the vLLM FP8 scorer and AWQ explainer fit the L4 (24 GB) with the default memory shares (0.25 / 0.45).
- [ ] Firehose writes into the Object-Lock audit bucket; `down` empties it with the governance bypass.
- [ ] MLflow under `/mlflow` (`--static-prefix`): the UI and the REST API (registrar) both answer there.
- [ ] ALB → Cognito sign-in with the self-signed certificate; the platform reads the groups.
- [ ] The BLOCK-rate anomaly alarm on a metric-math expression (it needs about a day of traffic to learn).
- [ ] The first real `ops.py down --all`: the audit bucket empties (GOVERNANCE only), `terraform destroy` completes,
      `ops.py audit` lists nothing, the KMS key shows "pending deletion" (7 days, no cost) and no ARGUS VM is left.

## 10. Troubleshooting

| Symptom | Look at |
|---|---|
| Console 503 | `ops.py status` (ECS rollout); CloudWatch log groups `/ecs/argus-prod/*` |
| No live model | `aws ssm start-session --target <gpu_instance_id>` → `journalctl -u argus-serving -u argus-models`; log group `/ec2/argus-prod/gpu-host` |
| Run not registered | log group `/aws/lambda/argus-prod-registrar`; `ops.py register <run>` re-runs it (a retry skips files already copied) |
| `serve refused` / console 409 | the run is not a candidate (test, rejected or unverified): the run page says why; train with `PROFILE=prod` |
| Console activation says "installing" for long | `journalctl -u argus-models` on the GPU host (through SSM); the run must be under `s3://…-models/models/<run>/` (registered) |
| Training VM still billing | `hs.py status` / `hs.py delete -y` (the Operations page shows a leftover VM); scheduled runs: `ops.py retrain status` / `retrain stop --vm-id ID` |
| A run failed half way | resume it ([section 5](#resume-a-failed-run)): `hs.py pipeline --profile P --run-name R --resume` / console Launch → Runs to resume |
| "unknown override" before a VM starts | the key is not a setting of that profile: check `training/configs/<profile>.yaml` (and `base.yaml`) |
| `down` leaves the audit bucket | a COMPLIANCE lock: it cannot be deleted before the retention ends (by design) |
