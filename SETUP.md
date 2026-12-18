# ARGUS: setup from scratch

This guide takes you from a clean machine to a served model, then to production training on Hyperstack and serving
on AWS. Follow the parts in order. Each step says what to run and what you should see.

| Part | What you get | Time |
|---|---|---|
| [A. The machine](#a-the-machine) | Git, Docker with GPU support, the code, `.env` | 30–60 min |
| [B. Build and start](#b-build-and-start) | the UI, the platform API and MLflow running | 30 min |
| [C. Laptop smoke test](#c-laptop-smoke-test) | the test profile trained, served and checked; the AWS stack rehearsed on Floci | 1–2 h |
| [D. Production training on Hyperstack](#d-production-training-on-hyperstack) | `argus_prod_a100` trained on an A100, laptop copy kept | about a day |
| [E. AWS: serve and stream](#e-aws-serve-and-stream) | the full stack in ap-south-1 serving a candidate | 1–2 h |
| [F. Destroy](#f-destroy) | nothing left, nothing billing | 20 min |
| [G. Linux instead of Windows](#g-linux-instead-of-windows) | the same steps with `docker compose` and `deploy/compose/*.sh` | – |

Commands are for **Windows PowerShell**, run from `01_argus\argus_solution\`. Linux users: read part G, then follow
the same parts with the Linux commands. Every `.\argus.ps1` action prints the `docker compose` command it runs, so you
can always run that command yourself.

Parts B–E can also be done from the UI (Launch, Scoring, Operations, Settings). The command line and the UI run the
same commands (`deploy/ops_actions.json`).

---

## A. The machine

### A1. Install the tools

| Tool | Needed for | Check |
|---|---|---|
| Git | the code | `git --version` |
| Docker Desktop (WSL 2 backend), or Docker Engine + Compose v2 on Linux | everything | `docker compose version` |
| NVIDIA driver + GPU support in Docker | training, serving | `docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu24.04 nvidia-smi` prints your GPU |
| Python 3.10+ | the host tools (operations agent, Hyperstack, AWS) | `python --version` |
| OpenSSH client | part D (the Hyperstack VM) | `ssh -V` |
| AWS CLI v2, Terraform 1.10 or newer; optionally the GitHub CLI `gh` | part E | `aws --version`, `terraform version` |

The GPU must support bf16 (Ampere or newer). The test profile runs on a 4 GB laptop GPU.

**Disk:** keep about 80 GB free (images, models, outputs).

**Docker Desktop memory:** builds and tests are heavy. If Docker stops answering, raise `memory=` in
`%UserProfile%\.wslconfig` and run one heavy job at a time.

### A2. Get the code

```powershell
git clone <the argus repo URL> 01_argus
cd 01_argus
git clone <the argus_solution repo URL> argus_solution
cd argus_solution
```

The parent folder `01_argus/` holds the client documents (`client_docs/`) and the write-ups (`day_wise/`). The
platform mounts them for the Docs page. The solution works without them; the Docs page is then empty.

### A3. Create `.env`

```powershell
copy .env.example .env
notepad .env
```

Fill in:

| Key | Where to get it | Required |
|---|---|---|
| `SUPABASE_URL`, `SUPABASE_KEY` | the Supabase project with the ARGUS dataset (read-only) | yes |
| `HF_TOKEN` | huggingface.co → Settings → Access Tokens; accept the Llama 3.2 and Gemma 2 licences first | production training only |

Leave the scoring tokens and the Redis password empty: they are generated (A4).

`.env` is git-ignored. **Never commit it and never paste its values anywhere.** The Supabase key cannot be
regenerated.

### A4. Secrets that are generated for you

`.\argus.ps1 up`, `serve`, `stream`, `apply`, `scenarios` and `loadtest` generate these when they are missing (Linux:
see part G):

| Key | Used by |
|---|---|
| `ARGUS_SCORING_TOKEN` | the stream and the platform calling `POST /v1/fraud/score` |
| `ARGUS_SCORING_ADMIN_TOKEN` | the admin API (thresholds, lists, models) |
| `REDIS_PASSWORD` | the live feature store |

Both scoring tokens must be at least 16 characters and different. The Settings page can rotate them; it never shows
the values.

---

## B. Build and start

### B1. Build the images

```powershell
.\argus.ps1 build
```

The first build takes 20–30 minutes plus downloads. It builds `argus-training` first, because `argus-scoring` and
MLflow are built on it. The vLLM image (about 35 GB) is pulled the first time you serve.

### B2. Start the control plane

```powershell
.\argus.ps1 up
start http://localhost:3000
```

You should see the ARGUS UI. The platform API docs are at http://localhost:8090/docs and MLflow at
http://localhost:5000. Locally there is no login.

### B3. Download the dataset

```powershell
.\argus.ps1 sync
```

This copies the Supabase dataset into `training/data/`. Later syncs only fetch changes. A training run also downloads
it by itself when none is on disk.

### B4. Optional: the operations agent

```powershell
.\argus.ps1 agent start
```

The Operations and Settings pages run host commands (serve, Hyperstack, AWS, scenarios) through this agent. Without
it, those pages show the command for you to run yourself. Stop it with `.\argus.ps1 agent stop`.

### B5. Check the machine

```powershell
.\argus.ps1 status
```

### B6. Run the tests

```powershell
.\argus.ps1 test
```

About 10 minutes. Each suite (platform, training, scoring, stream, deploy, frontend) runs in its own container. Every
AWS call goes to a throwaway **Floci** AWS emulator, never to real AWS, and no account is needed. You should see every
suite pass and, at the end, `test Floci removed`. Nothing is left behind except the cached emulator images (about
2 GB, kept for the next run). Details: [README.md, section 19](README.md#19-tests).

---

## C. Laptop smoke test

The test profile `smoke` runs **every stage** of the ladder with tiny models. Its runs are tagged `test`: they prove
the code works, and they are never served in production.

### C1. Train

```powershell
.\argus.ps1 train smoke
```

Or in the UI: **Launch** → profile `smoke` → **Start**, then follow **Runs** → `smoke`. Expect 30–60 minutes on a
small GPU. `training/outputs/smoke/report.md` has the results. A NO-GO verdict is normal for tiny models.

If a stage fails, the run page shows which one and why. Fix the cause, then re-run from that stage: open the run →
**Re-run stages**, or
`docker compose run --rm trainer python -m argus_ft.pipeline --config configs/smoke.yaml --stages <stage>,... --no-sync`.

### C2. Switch the API to the test setup

The Fraud Model API runs the production profile by default and only activates `candidate` runs. To serve a test run,
switch it to the test setup:

- UI: **Settings** → Serving profile → `configs/smoke.yaml` → Save → Apply; or
- by hand: add `SCORING_CONFIG=configs/smoke.yaml` to `.env`.

`/v1/health` then reports `"setup": "test"`, and the Live stream page shows a test-setup banner. Never put a test
setup behind real payments.

### C3. Serve

```powershell
.\argus.ps1 serve smoke
```

This starts `redis`, `vllm-scorer` (when the run has an FP8 scorer), `scoring` and the vLLM `explainer` (when the run
has an AWQ explainer). Check it:

```powershell
curl.exe http://localhost:8080/v1/health
```

You should see `"active_run": "smoke"`, `"setup": "test"`, `"feature_store"` with `"backend": "redis"`, and `"status":
"ok"` (`"degraded"` while the explainer is not up: explanations then come from templates).

### C4. Run the scenarios

```powershell
.\argus.ps1 scenarios
```

It runs every CRD / LLD scenario (worked example, fraud vs genuine, blocked device, two-person thresholds, allowlist,
400, 401, support lookup, change log), restores every change and exits non-zero on any mismatch. Results go to
`training/outputs/_scoring/scenarios/`.

### C5. Try it from the UI

- **Scoring:** send a sample transaction; see the decision, reason codes and explanation.
- **Rules & policy:** change a threshold with two names (for example `test-requester` and `test-approver`) and a
  reason.
- **Live stream:** `.\argus.ps1 stream`, then **Start traffic**. Decisions, live recall and precision, and the drift
  panel appear.

### C6. Optional: load test and drift

```powershell
.\argus.ps1 loadtest 5 60     # 5 requests/s for 60 s -> training/outputs/smoke/api/loadtest.json
docker compose --profile serve exec scoring python -m argus_api.drift
```

### C7. Rehearse the AWS stack on Floci (no AWS account)

With the smoke run still served (C3), apply the **real** Terraform stack to Floci and run the stream task against it:

```powershell
.\argus.ps1 aws-local up       # or: python deploy/local/rehearse.py up; UI: Operations -> Rehearse the AWS stack locally
```

About 10 minutes. It creates every resource of the AWS stack on the emulator, then runs the stream task from its task
definition with real traffic against your served API. It ends with a table of checks and
`21 of 21 checks passed` / `Rehearsal PASSED`. The checks include: all resources created, a second plan changes
nothing, Kinesis, Firehose, secrets, the Fraud Model API reached, decisions published, the BLOCK alert on SNS, CloudWatch
metrics and alarms, the schedules and a Lambda run.

It then **destroys** the stack the way `python deploy/ops.py down` destroys the real one: it empties the Object Lock
audit bucket with the GOVERNANCE bypass (one archived decision is written first), runs `terraform destroy`, and checks
that the state is empty and no service lists anything of the stack. You should see
`Destroy complete! Resources: 190 destroyed.`, then `20 of 20 checks passed` and `Rehearsal PASSED`. To keep the
stack for inspection instead, use `.\argus.ps1 aws-local up --keep`, and later `.\argus.ps1 aws-local destroy`.
What an emulator cannot show (IAM enforcement, the load balancer,
Cognito, the GPU host, quotas) is listed in [deploy/README.md, sections 8 and 9](deploy/README.md#8-rehearse-the-aws-stack-locally-no-account).

The stream task gets the local API's time budget (the test profile allows a laptop GPU up to 6 s; on AWS the task
keeps production's 300 ms). The "Fraud Model API reached" line shows how many payments the model scored.

Then remove the emulator, with every container, volume and network it started:

```powershell
.\argus.ps1 aws-local down
```

The same Terraform files then deploy to real AWS unchanged (part E): the emulator settings live only in
`deploy/local/floci_override.tf`, applied to a copy.

### C8. Back to production settings

```powershell
.\argus.ps1 stream stop
.\argus.ps1 unserve
```

Remove `SCORING_CONFIG` from `.env` (or set it back to `configs/prod_a100.yaml` on the Settings page) before you
serve a production run.

---

## D. Production training on Hyperstack

The production run `argus_prod_a100` needs an A100 80 GB. A Hyperstack VM is created for the run through the
Hyperstack API, trains, and is deleted afterwards. A copy of the run is downloaded to `training/outputs/` on your
machine.

### D1. Settings

1. Hyperstack console → API keys → create one.
2. An SSH key pair: `ssh-keygen -t ed25519 -f $HOME\.ssh\id_ed25519` (skip if you have one).
3. In `.env`:

| Key | Value |
|---|---|
| `HYPERSTACK_API_KEY` | the API key (required) |
| `HYPERSTACK_SSH_KEY` | only if your key is not `~/.ssh/id_ed25519` |
| `HYPERSTACK_REGION`, `HYPERSTACK_FLAVOR`, `HYPERSTACK_IMAGE` | only to change the defaults `CANADA-1`, `n3-A100x1`, `Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker` |
| `HYPERSTACK_MAX_HOURS` | only to change the overrun guard (prod 30 h, smoke 3 h) |
| `HF_TOKEN` | required for production (gated models) |

Check the image is offered in your region: `python deploy/hyperstack/hs.py list --images`.

If the AWS stack is already up (part E), run `python deploy/ops.py handover-env --write` first. The VM then also
uploads the finished run straight to AWS.

### D2. Optional: a smoke run on Hyperstack first

```powershell
python deploy/hyperstack/hs.py pipeline --profile smoke
```

About 30 minutes. It proves the VM, the image and the data download work before you spend a day on production.

### D3. Train

```powershell
python deploy/hyperstack/hs.py pipeline --profile prod
```

The same as `.\argus.ps1 hyperstack pipeline --profile prod`, as `PROFILE=prod bash deploy/hyperstack/pipeline.sh`
on Linux, and as Operations → Hyperstack in the UI.

The pipeline runs unattended: create the VM → copy the code and training settings → setup → train → upload the bundle
to AWS (when the hand-over is set) → download the laptop copy → delete the VM. Follow it from a second terminal with
`python deploy/hyperstack/hs.py logs`.

The VM is deleted on every exit, except when a finished run exists only on the VM. Then the pipeline keeps the VM and
says so: run `python deploy/hyperstack/hs.py download argus_prod_a100`, then `python deploy/hyperstack/hs.py delete`.

### D4. Check the result

```powershell
.\argus.ps1 report argus_prod_a100
```

Open **Runs** → `argus_prod_a100`. Look at the gate decision (LLM or HYBRID), the holdout verdict (GO / NO-GO) and the
run status. Only a **candidate** (measured and GO) can be served in production.

### D5. Step by step instead

```powershell
python deploy/hyperstack/hs.py create
python deploy/hyperstack/hs.py push
python deploy/hyperstack/hs.py setup --profile prod
python deploy/hyperstack/hs.py check
python deploy/hyperstack/hs.py train --profile prod --wait
python deploy/hyperstack/hs.py download argus_prod_a100
python deploy/hyperstack/hs.py delete
```

`hs.py status` shows the VM this machine created; `hs.py list` shows every ARGUS VM. **Always end with `delete`:** the
VM bills by the hour.

---

## E. AWS: serve and stream

Everything runs in ap-south-1: the GPU host (scoring, vLLM scorer and explainer, Redis), the console behind ALB +
Cognito, MLflow, Kinesis and the stream, the audit archive and the alarms. Costs and details:
[deploy/README.md](deploy/README.md).

### E1. AWS credentials and settings

1. Sign in with the AWS CLI to an account where you may create IAM roles, VPCs and EC2 GPU instances (`aws configure`
   or `aws sso login`). Check: `aws sts get-caller-identity`.
2. Optional settings in `.env`:

| Key | Purpose |
|---|---|
| `TF_VAR_alert_email` | alarms and the weekly report by e-mail (confirm the SNS mail) |
| `TF_VAR_allowed_cidrs` | who may open the console (default: this machine's public IP) |
| `TF_VAR_audit_lock_mode`, `TF_VAR_audit_lock_days` | real production: `COMPLIANCE` and `1827`. The default (`GOVERNANCE`, 1 day) keeps a test stack destroyable |

3. Optional: `gh auth login`, so `up` also wires GitHub Actions (CI deploys of `main`).

### E2. Check, then bring it up

```powershell
python deploy/ops.py check     # read-only: tools, identity, settings, name clashes, quotas
python deploy/ops.py up        # check -> bootstrap -> images, code, data -> terraform apply -> secrets -> URLs
```

(Or `.\argus.ps1 aws check` and `.\argus.ps1 aws up`.) Fix anything `check` reports before `up`. `up` prints the
console URL at the end; the GPU host keeps building its images for some minutes after that.

`up` also runs `python deploy/ops.py secrets`: it copies the training settings from `.env` to Secrets Manager, for
retraining from AWS. The values are never printed.

### E3. Add users

```powershell
python deploy/ops.py user add <your e-mail> mlops approver
python deploy/ops.py user add <a colleague's e-mail> approver
python deploy/ops.py user list
```

Groups: `analyst`, `approver`, `support`, `mlops`. Each user gets a temporary password by e-mail; the first sign-in
sets a password and an authenticator app (MFA). A change that needs two people is approved by a **different** user on
the **Approvals** page.

### E4. Hand the trained run over to AWS

If the run was trained before the stack existed, send the laptop copy:

```powershell
python deploy/ops.py handover-env --write                  # the bucket and the upload-only key into .env
python deploy/hyperstack/hs.py handover argus_prod_a100     # laptop copy -> S3 hand-over
```

The registrar Lambda checks every sha256, copies the run to `models/argus_prod_a100/`, registers it in MLflow and
e-mails you. If that fails, `python deploy/ops.py register argus_prod_a100` runs it again.

### E5. Serve the candidate

Either:

- console → **Scoring** → Deployments → activate `argus_prod_a100`; or
- `python deploy/ops.py serve argus_prod_a100`.

Only a `candidate` is accepted. Activation records the run in the SSM active-run parameter. If the GPU host already
has the run loaded, the API switches at once. Otherwise the console answers "installing": the host downloads the run,
checks `bundle.json` and restarts its services. For those few minutes payments are decided by the fail-open rule.

Check:

```powershell
python deploy/ops.py status
```

It prints the URLs, the services, the GPU host, the active run and its health, and the alarms.

### E6. Stream

Console → **Live stream** → **Start traffic**. Decisions go to Kinesis, Firehose archives them to the audit bucket,
and BLOCK actions go to SNS. The drift job runs daily on the GPU host at 00:30 UTC (06:00 IST).

### E7. Retraining from AWS (optional)

Console → **Launch** → Training VM, or:

```powershell
python deploy/ops.py retrain start --profile prod
python deploy/ops.py retrain status
python deploy/ops.py retrain stop --vm-id <id>
```

The retrain Lambda creates the Hyperstack VM with the settings from Secrets Manager. A reaper deletes overrunning VMs
every 30 minutes.

---

## F. Destroy

```powershell
python deploy/ops.py down --all
python deploy/ops.py audit            # anything still tagged Project=argus?
python deploy/hyperstack/hs.py list   # any ARGUS VM left?
```

`down` empties the audit bucket and destroys the whole stack (models, audit archive, database, secrets, registries).
`--all` also removes the bootstrap state bucket and the CI role. AWS deletes the KMS key 7 days later (its minimum).

Your laptop copies in `training/outputs/` survive. To bring a model back later: `ops.py up`,
`ops.py handover-env --write`, `hs.py handover <run>`, `ops.py serve <run>`. No retraining is needed.

Locally:

```powershell
.\argus.ps1 down      # stops every container; data, runs and models stay on disk
.\argus.ps1 clean     # removes everything local AWS testing left, the cached emulator images too
```

---

## G. Linux instead of Windows

The same steps, with `docker compose` and the scripts in `deploy/compose/`. Run everything from `argus_solution/`.

| Step | Windows | Linux |
|---|---|---|
| A4 secrets | generated by `argus.ps1` | `bash -c 'source deploy/common.sh; for k in ARGUS_SCORING_TOKEN ARGUS_SCORING_ADMIN_TOKEN REDIS_PASSWORD; do env_ensure_secret $k; done'` (or Settings → generate) |
| B1 build | `.\argus.ps1 build` | `docker compose build trainer && docker compose --profile serve build scoring && docker compose build platform frontend && docker compose --profile stream build stream` |
| B2 start | `.\argus.ps1 up` | `docker compose up -d` |
| B3 dataset | `.\argus.ps1 sync` | `docker compose run --rm --no-deps trainer python -m argus_ft.supabase_data` |
| B4 agent | `.\argus.ps1 agent start` | `python3 deploy/agent.py` (in its own terminal, or as a service) |
| B5 check | `.\argus.ps1 status` | `bash deploy/compose/check.sh` (`--full`: also CUDA, gated models, tests) |
| C1 train | `.\argus.ps1 train smoke` | `docker compose run --rm trainer python -m argus_ft.pipeline --config configs/smoke.yaml --no-sync` |
| C3 serve | `.\argus.ps1 serve smoke` | `bash deploy/compose/serve.sh smoke` |
| C4 scenarios | `.\argus.ps1 scenarios` | `docker compose --profile serve exec -T scoring python -m argus_api.scenarios --config configs/smoke.yaml --url http://localhost:8080` |
| settings change | `.\argus.ps1 apply <services>` | `bash deploy/compose/apply.sh <services>` |
| stream | `.\argus.ps1 stream` | `docker compose --profile stream up -d floci stream` |
| stop serving | `.\argus.ps1 unserve` | `bash deploy/compose/serve.sh stop` |
| B6 tests | `.\argus.ps1 test` | the same suites, one by one, as `.github/workflows/ci.yml` runs them (start the emulator first: `python3 deploy/local/test_floci.py up`, end with `down --test-images`) |
| C7 rehearsal | `.\argus.ps1 aws-local up` / `down` | `python3 deploy/local/rehearse.py up` / `down` |
| clean local AWS testing | `.\argus.ps1 clean` | `python3 deploy/local/test_floci.py clean` |
| D Hyperstack | `python deploy/hyperstack/hs.py pipeline --profile prod` | `PROFILE=prod bash deploy/hyperstack/pipeline.sh` (step by step: `deploy/hyperstack/vm.sh` and `bundle.sh`) |
| E AWS | `python deploy/ops.py ...` | `python3 deploy/ops.py ...` |
| stop all | `.\argus.ps1 down` | `docker compose --profile serve --profile stream --profile job down` |

`deploy/compose/serve.sh` generates `REDIS_PASSWORD`, but **not** the two scoring tokens. Generate them once (row A4)
before the first `docker compose up`.

---

## If something goes wrong

| Symptom | Fix |
|---|---|
| `docker run --gpus all ...` fails | install or update the NVIDIA driver; Docker Desktop: WSL 2 backend; Linux: the NVIDIA Container Toolkit |
| Health shows no active run, reason "test run" | step C2: serving `smoke` needs the test setup |
| Rehearsal: "Fraud Model API reached" fails | serve a run first (C3), then `.\argus.ps1 aws-local up` again |
| Activation refused: bundle check or feature version | the run's files changed, or older code built it: download it again, or retrain |
| Every decision says `FEATURES_DEGRADED` | Redis is down or slow: `.\argus.ps1 logs redis` |
| A training job stays queued | serving holds the GPU: `.\argus.ps1 unserve` |
| Hyperstack: image not offered | `hs.py list --images`, then set `HYPERSTACK_IMAGE` |
| AWS: `check` reports a name clash or a quota | follow its message; see [deploy/README.md, section 10](deploy/README.md#10-troubleshooting) |

More: [README.md, section 20](README.md#20-troubleshooting).
