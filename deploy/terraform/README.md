# ARGUS Terraform: the AWS stack (ap-south-1)

This folder describes everything ARGUS runs on AWS. The root is thin: it composes 12 modules, one per concern. One
values file per environment says how a deployment differs from the defaults. The state lives in S3, locked while in
use. You rarely run Terraform by hand: `python deploy/ops.py` and the GitHub workflows run it
([deploy/README.md](../README.md)). This page explains what they run and why.

## 1. Layout

```
deploy/terraform/
├── main.tf              the composition: the 12 modules in dependency order, each given only what it needs
├── variables.tf         every setting of the stack (description, type, default, validation)
├── outputs.tf           what ops.py, the workflows and the console read (URLs, bucket and function names, ...)
├── versions.tf          Terraform >= 1.10, pinned providers (exact builds in .terraform.lock.hcl), the S3 backend
├── providers.tf         the AWS provider; every resource is tagged Project / Environment / ManagedBy
├── environments/
│   ├── prod.tfvars      production's values (reviewed in git like the code)
│   └── local.tfvars     the local rehearsal's values (Floci, the AWS emulator)
├── modules/<name>/      main.tf, variables.tf, outputs.tf (+ templates/ or src/ where a module ships files)
└── bootstrap/           created once before everything else: the state bucket, the GitHub deploy role, the CI
                         environments and repository variables
```

| # | Module | What it creates | Notable inputs → outputs |
|---|---|---|---|
| 1 | `network` | VPC, 2 public + 2 private subnets, flow logs, gateway endpoint for S3 (+ SNS interface endpoint without NAT), optional NAT, one security group per role and the rules between them (`ingress_rules`: each names its source group, e.g. `gpu-mlflow`, the GPU host reading MLflow's `production` alias; the load balancer's HTTPS out to the Cognito login), the region's own zones only (no opted-in Local Zone) | `nat_mode`, `allowed_cidrs` → subnet ids, security group ids |
| 2 | `storage` | the stack's KMS key (explicit key policy), buckets `data`, `audit` (Object Lock), `models`, `logs`; lifecycles, access logs, TLS-only policies; the upload-only hand-over user | `protect_data`, `audit_lock_*` → bucket names / ARNs, key ARN |
| 3 | `config` | Secrets Manager `<name>/app` (every app token and password, generated here: nothing comes from `.env`) and `<name>/training` (created empty; `ops.py up` / `secrets` fill it: the Hyperstack key, the optional HF token, the hand-over key); SSM parameters `active-run` (the run the GPU host serves) and `code` | → secret ARNs, parameter names |
| 4 | `database` | RDS PostgreSQL 17 (TLS required, encrypted, backups): databases `mlflow` and `argus_data` | `db_multi_az`, `protect_data` → address |
| 5 | `streaming` | Kinesis `transactions`, `decisions`; Firehose decisions → audit bucket | `kinesis_mode`, `kinesis_shards` → stream names |
| 6 | `notifications` | SNS alerts (e-mail) and fraud actions topics | `alert_email` → topic ARNs |
| 7 | `edge` | WAF (managed rules, rate limit, logging), HTTPS load balancer (access logs), certificate, Cognito login | `waf_enabled`, `enable_login`, `domain_name` → console URL, target groups |
| 8 | `registry` | ECR repositories (immutable tags, scan on push, keep 10) | → repository URLs |
| 9 | `gpu_host` | the GPU host (an instant EC2 Fleet: the first of `gpu_instance_types` in stock in either zone, on demand): Fraud Model API, vLLM, Redis (user data in `templates/`). Its `refresh.sh` (every 5 min) syncs the registered models, follows MLflow's `production` alias (`promote()`: a candidate only) and applies the active run. IAM: reads `models/`, `code/`, the dataset archive, the app secret and both SSM parameters; writes only the `active-run` parameter and the audit chunks | `gpu_host_enabled`, `gpu_instance_types`, `mlflow_url`, `model_name` → instance id, address |
| 10 | `functions` | Lambdas registrar (started by the hand-over's S3 event), retrain (training VMs from the console or the schedule, and the 30-minute reaper), dataset, weekly report (code in `src/`), their schedules and the S3 trigger | `retrain_enabled`, `hyperstack` → function names, ARNs |
| 11 | `services` | ECS Fargate cluster: stream, console (+ S3 sync sidecar), MLflow; task roles; Cloud Map names. The console's role may invoke the retrain, dataset and registrar Lambdas (`functions` map; `ARGUS_REGISTRAR_FUNCTION` for *Register again*), write the `active-run` parameter and send the refresh command to the GPU host (Promote / Activate) | `image_tag`, sizes, `functions`, `gpu_host` → cluster, service names |
| 12 | `monitoring` | CloudWatch alarms (to the alerts topic) and the dashboard | `latency_p99_ms` → dashboard name |

**Rules the modules follow.** A module reads only its inputs (no global locals), names everything `<project>-<env>-…`,
and returns what others need as outputs. Order between modules comes from those references. Where a module must
wait for something it does not reference, it receives a ready marker (`egress_ready`, `logs_bucket_ready`,
`listener_ready`). Everything a module creates is destroyed with it.

## 2. Environments and values

`environments/<env>.tfvars` holds the values that differ from the defaults in `variables.tf`. It never holds secrets
(Secrets Manager) or per-person values. `allowed_cidrs` comes from ops.py (your public IP) and `alert_email` from
`.env`.

| Value | prod | local (rehearsal) |
|---|---|---|
| `gpu_host_enabled` | `true` (the first of `gpu_instance_types` in stock, on-demand) | `false`: the stream calls the local Fraud Model API |
| `enable_login` / `waf_enabled` | `true` / `true` | `false` / `false` (the emulator has neither) |
| `protect_data`, `db_multi_az` | `false` while being tried out; `true` for the bank's production | `false` |
| `audit_lock_mode` / `_days` | `GOVERNANCE` / 1 (`COMPLIANCE` / 1827 for the bank: NFR-11) | defaults |

A machine's `TF_VAR_<name>` (in `.env` or the environment) overrides one value for that machine. `ops.py` passes it
as `-var` after the file, because a `-var` wins over `-var-file` and a bare environment variable would not. To add an
environment (for example `staging`), copy `prod.tfvars` to `staging.tfvars` and run with `ENVIRONMENT=staging`. Its
names, state key and GitHub settings follow from that.

**`protect_data = true`** turns on deletion protection (database, load balancer, Cognito), 7-day backups and a final
snapshot. It also stops a destroy from deleting buckets or registries that are not empty, and lets you restore a
deleted secret for 7 days. `ops.py down` refuses to run while it is on.

## 3. State

| Stack | State | Lock |
|---|---|---|
| main (this folder) | `s3://<project>-tfstate-<account>-<region>/<project>/<env>/terraform.tfstate` | `use_lockfile` (S3-native, Terraform ≥ 1.10) |
| bootstrap | the same bucket, `<project>/bootstrap/terraform.tfstate` | the same |

The bucket is versioned (old states kept 90 days), encrypted, private and TLS-only. No state is ever written to the
repository (`*.tfstate` is git-ignored). The bootstrap creates the bucket that holds its own state. The first run
therefore keeps that state in a local file, and `ops.py bootstrap` moves it into the bucket right afterwards
(`terraform init -migrate-state`). `down --all` moves it back out before it destroys the bucket.

## 4. Commands

What `ops.py` runs, so you can follow it or run a step by hand from this folder:

```bash
terraform init -reconfigure -backend-config=bucket=<state bucket> -backend-config=key=argus/prod/terraform.tfstate \
               -backend-config=region=ap-south-1 -backend-config=encrypt=true -backend-config=use_lockfile=true
terraform fmt -check -recursive && terraform validate
terraform apply -target=module.registry -var-file=environments/prod.tfvars ...   # ECR first: images must exist
terraform plan  -var-file=environments/prod.tfvars -var=image_tag=<tag> -out=tfplan
terraform show -json tfplan > tfplan.json                                          # what Checkov scans
terraform apply tfplan                                                             # exactly the reviewed plan
terraform output -json
terraform destroy -var-file=environments/prod.tfvars                               # ops.py down empties the audit bucket first
```

| ops.py | Terraform underneath |
|---|---|
| `bootstrap` | `bootstrap/`: init (local, then migrated), apply |
| `plan [--tag T]` | init → `apply -target=module.registry` → images to ECR → `plan -out=tfplan` → `show -json` |
| `apply [--plan F]` | init → `apply tfplan`, then the code tarball, the dataset and the database load (outside Terraform) |
| `deploy` | `plan` then `apply` |
| `down [--all]` | `destroy` (then the bootstrap's, with `--all`) |
| `apply` / `up` (and `secrets`) | also copy `.env`'s Hyperstack key (and the optional HF token) into `<name>/training` |
| `status`, `serve`, `register`, `retrain`, `secrets`, ... | `output -json` |

## 5. CI: plan → review → apply

`.github/workflows/deploy.yml`, on every push to `main`, after all tests pass:

1. **plan** (GitHub environment `production-plan`) builds and pushes the images, saves the plan, scans the saved plan
   with Checkov and writes the plan summary on the run page. It uploads the plan as an artifact, kept 1 day; the
   plan holds generated values, so only the repository can read it.
2. **apply** (environment `production`, which requires a reviewer) waits until the reviewer approves what step 1
   printed, then applies exactly that plan. Terraform refuses the plan if the state changed in between.

The deploy role trusts only these two environments. The bootstrap stack creates both (`github_repository_environment`,
restricted to `main` by `github_repository_environment_deployment_policy`), makes you the reviewer of `production`, and
creates the repository variables the workflows read (`github_actions_variable`: AWS_ROLE_ARN, AWS_REGION, PROJECT,
ENVIRONMENT, ALLOWED_CIDRS, TF_VARS). `ops.py` passes your `gh` login as `GITHUB_TOKEN` for that run only; without a
login it manages no GitHub resource (`manage_github = false`), and it refuses to run against a state that holds some.
`down --all` destroys them with the rest of the bootstrap. Required reviewers need a public repository or a paid
GitHub plan: `GITHUB_REQUIRE_REVIEW=false` leaves them out, and the apply then follows the plan immediately. The role is scoped: only the stack's services, only in `var.region`, S3 only for
`<project>-*` buckets, IAM only for `<project>-*` names, and never its own role.

`ci.yml` checks every push: `terraform fmt -check -recursive`, `validate` (root and bootstrap), and **Checkov**
(`bridgecrew/checkov:3.4.15`): 0 failed checks. A deliberate exception is written next to the resource as
`#checkov:skip=<id>:<reason>`, and a test refuses a skip without a reason. Examples: cross-region replication (the CRD
keeps data in ap-south-1), log retention (`log_retention_days`, a cost setting), and the deploy role's wildcard
resources (the resources it creates do not exist yet).

## 6. Tested without an AWS account

`python deploy/local/rehearse.py up` (`.\argus.ps1 aws-local up`) copies this folder into a Docker volume, adds
`deploy/local/floci_override.tf` (every endpoint pointed at Floci, a local state file) and runs init, plan and apply
with `environments/local.tfvars`. A second plan must show no changes. It then rehearses the dataset load, a run's
hand-over (upload-only key, registrar, the GPU host's model sync and `promote()`) and the real stream task, checks it
all (every check must PASS), and destroys; nothing of the stack may be left. `rehearse.py training` (after
`up --keep`) adds training started from the console: the retrain Lambda against a stand-in Hyperstack API, a stand-in
VM, the registrar and the console's Promote. The real files are never changed: a test fails if an emulator
setting ever reaches this folder. The deploy tests (`deploy/tests/test_terraform.py`) keep the layout honest: every
module has its three files and is used, every input a module is given is declared, the environment files set only
declared variables, both states are in S3, and CI applies only an approved plan.
