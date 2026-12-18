# ARGUS: setup from scratch

This guide takes you from a clean machine to a served model, then to production training on Hyperstack and serving
on AWS. Follow the parts in order. Each step says what to run and what you should see.

| Part | What you get | Time |
|---|---|---|
| [0. Accounts and keys](#0-accounts-and-keys) | every account, key and quota, and where each one goes | 1–3 days (AWS quota) |
| [A. The machine](#a-the-machine) | Git, Docker with GPU support, the code, `.env` | 30–60 min |
| [B. Build and start](#b-build-and-start) | the UI, the platform API and MLflow running | 30 min |
| [C. Laptop smoke test](#c-laptop-smoke-test) | the test profile trained, served and checked; the AWS stack rehearsed on Floci | 1–2 h |
| [D. Production training on Hyperstack](#d-production-training-on-hyperstack) | `argus_prod_a100` trained on an A100, laptop copy kept | about a day |
| [E. AWS: serve and stream](#e-aws-serve-and-stream) | the full stack in ap-south-1 serving a candidate | 1–2 h |
| [F. Delete everything](#f-delete-everything) | nothing left, nothing billing: AWS, Hyperstack, this machine, the keys | 30 min |
| [G. Linux instead of Windows](#g-linux-instead-of-windows) | the same steps with `docker compose` and `deploy/compose/*.sh` | – |
| [H. Command reference](#h-command-reference) | every command in one table, with its UI page | – |

**Which parts you need:**

| Goal | Parts |
|---|---|
| Run and test everything on this machine (no cloud account) | 0 (K1 only), A, B, C, F3 |
| Also rehearse the AWS deployment locally (still no account) | the same: C7 is the rehearsal |
| Train the production model on Hyperstack | 0 (K1–K4), A–D, F2 |
| Serve it on AWS | 0 (all), A–F |

Commands are for **Windows PowerShell**, run from `01_argus\argus_solution\`. Linux users: read part G, then follow
the same parts with the Linux commands. Every `.\argus.ps1` action prints the `docker compose` command it runs, so you
can always run that command yourself.

Parts B–E can also be done from the UI (Launch, Scoring, Operations, Settings). The command line and the UI run the
same commands (`deploy/ops_actions.json`).

---

## 0. Accounts and keys

Get these before you start. Each key goes in `.env` (part A3), except the AWS login, which stays in the AWS CLI.
**Never paste a key into a chat, a ticket, a commit or a screenshot.**

| # | What | Needed for | Goes into |
|---|---|---|---|
| K1 | Supabase project URL + key (the ARGUS dataset) | everything (training data) | `.env`: `SUPABASE_URL`, `SUPABASE_KEY` |
| K2 | Hugging Face token (optional: no model is gated) | faster, unthrottled model downloads | `.env`: `HF_TOKEN` |
| K3 | Hyperstack account, billing and API key | training on Hyperstack (D) | `.env`: `HYPERSTACK_API_KEY` |
| K4 | An SSH key pair | the Hyperstack VM (D) | `~/.ssh/id_ed25519` (or `.env`: `HYPERSTACK_SSH_KEY`) |
| K5 | AWS account, an admin login for the CLI, the GPU quota | serving on AWS (E) | the AWS CLI profile (never `.env`) |
| K6 | GitHub: the `gh` login (optional) or a fine-grained token (UI deploys) | CI deploys, the UI's AWS page | `gh auth login`; `.env`: `ARGUS_GITHUB_TOKEN` |
| K7 | An e-mail address for alarms and the weekly report (optional) | E | `.env`: `TF_VAR_alert_email` |

The scoring tokens and the Redis password are **not** in this list: they are generated for you (A4).

### K1. Supabase (the dataset)

The dataset lives in a Supabase project: files in the storage bucket `argus-data` and tables read through the REST
API. You need its **project URL** and a **key that can read the bucket and the tables**.

- If the data owner gave you the URL and key: use those, and skip to A3.
- If you own the project:
  1. Sign in at <https://supabase.com/dashboard> and open the project.
  2. **Project URL:** the **Connect** button at the top, or **Project Settings → Data API → Project URL**
     (`https://<project-ref>.supabase.co`).
  3. **Key:** **Project Settings → API Keys**. Use a **secret** key (`sb_secret_...`; older projects show it as
     `service_role`). It bypasses Row Level Security, which the private bucket needs. A publishable / `anon` key only
     works if RLS policies allow reading `argus-data` and the tables.
  4. Supabase is retiring the old `anon` / `service_role` keys during 2026: if your dashboard shows only those, create a
     secret key on the same page.

ARGUS only reads (`training/argus_ft/supabase_data.py`). **The key cannot be regenerated in this project's setup:
keep it only in `.env`.**

### K2. Hugging Face token (optional)

Every model the shipped profiles use is ungated and Apache-2.0: the pilot candidates Qwen2.5-7B-Instruct,
Mistral-7B-Instruct-v0.3 and Qwen2.5-1.5B-Instruct, and the students Qwen2.5-0.5B and Qwen2.5-1.5B-Instruct. **No token
is needed.** A token only raises Hugging Face's download limits (the production run downloads about 35 GB of weights).

If you want one:

1. Create an account at <https://huggingface.co/join>.
2. **Settings → Access Tokens → New token** (<https://huggingface.co/settings/tokens>), type **Read**.
3. Copy the token (`hf_...`) into `.env` as `HF_TOKEN`.

If you add a gated model to a profile later (for example Llama 3.2 or Gemma 2), the token is required, and its account
must have been approved on each model's page. `python deploy/hyperstack/hs.py check --full` and
`.\argus.ps1 prefetch <profile>` check that access before any training starts.

### K3. Hyperstack (training VMs)

1. Create an account at <https://console.hyperstack.cloud> and complete the sign-up checks.
2. **Billing:** add credit or a payment method in the console. A VM cannot be created without it. An A100 80 GB
   (`n3-A100x1`) bills by the hour while it exists; the production run takes about a day (deploy/README.md, section 2).
3. **API key:** in the console, **API Keys** (under *Manage*, bottom left) → **Generate New API Key** → name it (for
   example `argus`) → copy the value **now**: it is shown only once.
4. Put it in `.env` as `HYPERSTACK_API_KEY`.

Nothing else is set up by hand: `hs.py` creates the environment (`argus`), registers your SSH public key as the key
pair (`argus-operator`) and opens SSH to this machine's public IP only. Keys do not expire; delete the old one in the
console when you rotate it.

### K4. SSH key pair

```powershell
Test-Path $HOME\.ssh\id_ed25519          # True: you have one, skip the next line
ssh-keygen -t ed25519 -f $HOME\.ssh\id_ed25519
```

Press Enter for an empty passphrase, or set one and run `ssh-add` before training (the pipeline runs unattended). If
your key is elsewhere: `HYPERSTACK_SSH_KEY=<path>` in `.env` (the `.pub` next to it is registered).

### K5. AWS (serving)

1. **Account:** create one at <https://aws.amazon.com> (needs a card and phone verification). Turn on MFA for the root
   user, then stop using the root user.
2. **An admin login for the CLI (recommended: IAM Identity Center, short-lived credentials):**
   1. Console → **IAM Identity Center** → **Enable** (choose region `ap-south-1` if asked).
   2. **Users → Add user** (your e-mail) → accept the invitation e-mail and set a password + MFA.
   3. **Permission sets → Create → Predefined → AdministratorAccess**. `ops.py up` creates VPCs, IAM roles, KMS keys,
      a GPU instance and more, so it needs admin rights.
   4. **AWS accounts →** select the account → **Assign users** → your user + `AdministratorAccess`.
   5. Copy the **AWS access portal URL** from the Identity Center dashboard (`https://d-xxxxxxxxxx.awsapps.com/start`).
   6. On this machine (after A1 installed the AWS CLI):
      ```powershell
      aws configure sso          # session name: argus; start URL: the portal URL; region: ap-south-1;
                                 # then pick the account and AdministratorAccess; profile name: argus
      $env:AWS_PROFILE = "argus" # every command in this window uses it (add it to your PowerShell profile if you like)
      aws sts get-caller-identity   # prints your account and role: you are signed in
      ```
      The login lasts some hours; `aws sso login` renews it.
   - Alternative (simpler, less safe): an IAM user with `AdministratorAccess` and an access key (**IAM → Users →
     Security credentials → Create access key**), then `aws configure`. Delete the key when you are done (F4).
3. **Region:** everything runs in **Asia Pacific (Mumbai) `ap-south-1`**, enabled by default.
4. **GPU quota (do this first, it can take a day or more):** new accounts may launch **0** GPU instances. The GPU host
   is a `g6.xlarge` (4 vCPUs):
   - Console → **Service Quotas** → region **Mumbai** → **AWS services → Amazon Elastic Compute Cloud (Amazon EC2)** →
     **Running On-Demand G and VT instances** → **Request increase at account level** → **4** (or more).
   - Or: `aws service-quotas request-service-quota-increase --service-code ec2 --quota-code L-DB2E81BA --desired-value 4 --region ap-south-1`
   - With `TF_VAR_gpu_spot=true` (a cheaper spot GPU host) the quota is **All G and VT Spot Instance Requests**
     (`L-3819A6DF`) instead.
   - `python deploy/ops.py check` (E2) reads the quota and tells you if it is still too low.
5. **Cost:** see [deploy/README.md, section 2](deploy/README.md#2-cost). Set a budget alert in **Billing → Budgets**.

### K6. GitHub (optional)

- **`gh` login** (lets `ops.py up` set up CI deploys of `main`): after A1, `gh auth login` → GitHub.com → HTTPS →
  log in with a web browser.
- **The UI's AWS deployment page** (deploy / destroy from the console) runs the repository's GitHub workflows with a
  **fine-grained token**: GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens →
  Generate new token** → *Repository access: Only select repositories* → this repository → *Repository permissions*:
  **Actions: Read and write**, **Secrets: Read and write**, **Variables: Read and write** (Metadata: read is added
  automatically). Set an expiry. Put it in `.env` as `ARGUS_GITHUB_TOKEN` (and `ARGUS_GITHUB_REPO=owner/repo` if the
  git remote is not the repository).

### K7. Alert e-mail (optional)

`TF_VAR_alert_email=you@example.com` in `.env`. After `ops.py up`, AWS sends a **subscription confirmation** e-mail:
click **Confirm subscription**, otherwise no alarm or weekly report reaches you.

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

**Install on Windows 11** (PowerShell as Administrator; restart when Docker Desktop asks):

```powershell
wsl --install                                   # WSL 2 (Docker Desktop runs on it); restart afterwards
winget install -e --id Git.Git
winget install -e --id Docker.DockerDesktop
winget install -e --id Python.Python.3.12
winget install -e --id Amazon.AWSCLI            # part E only
winget install -e --id Hashicorp.Terraform      # part E only
winget install -e --id GitHub.cli               # optional (K6)
```

Close and reopen PowerShell so the new commands are found, then check each row of the table above.

**GPU in Docker:**
1. Install the current **NVIDIA driver for Windows** (<https://www.nvidia.com/Download/index.aspx>). Do **not** install a
   Linux NVIDIA driver inside WSL: the Windows driver is shared with it.
2. Docker Desktop → **Settings → General → Use the WSL 2 based engine** (on by default).
3. Check: `docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu24.04 nvidia-smi` prints your GPU. Then remove that
   test image: `docker rmi nvidia/cuda:12.6.0-base-ubuntu24.04`.

**Allow scripts once** (for `.\argus.ps1`): `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

**Disk:** keep about 80 GB free (images, models, outputs).

**Docker Desktop memory:** builds, tests and serving are heavy. Serving two vLLM servers, the API, Redis, the UI and
MLflow together needs about 8 GB for Docker. Create or edit `%UserProfile%\.wslconfig`:

```ini
[wsl2]
memory=10GB
```

then `wsl --shutdown` and restart Docker Desktop. Run one heavy job at a time (tests, training, serving).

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

Fill in (how to get each one: [part 0](#0-accounts-and-keys)):

| Key | From | Required |
|---|---|---|
| `SUPABASE_URL`, `SUPABASE_KEY` | K1 | yes |
| `HF_TOKEN` | K2 | optional |
| `HYPERSTACK_API_KEY` | K3 | Hyperstack training only (part D) |
| `ARGUS_GITHUB_TOKEN` | K6 | the UI's AWS deployment page only |
| `TF_VAR_alert_email` | K7 | optional |

Every other setting has a working default; `.env.example` explains each one, and the UI's **Settings** page edits the
same file.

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

1. The Hyperstack account, credit and API key: [K3](#k3-hyperstack-training-vms).
2. An SSH key pair: [K4](#k4-ssh-key-pair).
3. Optional: a Hugging Face token ([K2](#k2-hugging-face-token-optional)); no model is gated.
4. In `.env`:

| Key | Value |
|---|---|
| `HYPERSTACK_API_KEY` | the API key (required) |
| `HYPERSTACK_SSH_KEY` | only if your key is not `~/.ssh/id_ed25519` |
| `HYPERSTACK_REGION`, `HYPERSTACK_FLAVOR`, `HYPERSTACK_IMAGE` | only to change the defaults `CANADA-1`, `n3-A100x1`, `Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker` |
| `HYPERSTACK_MAX_HOURS` | only to change the overrun guard (prod 30 h, smoke 3 h) |
| `HF_TOKEN` | optional (no model is gated; raises download limits) |

Check the key and the image before you spend money:

```powershell
python deploy/hyperstack/hs.py list            # the API key works: lists ARGUS VMs (none yet)
python deploy/hyperstack/hs.py list --images   # the image is offered in your region
```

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

1. Sign in with the AWS CLI as an administrator ([K5](#k5-aws-serving)): `aws sso login` (or `aws configure` for an
   access key), in a PowerShell window where `$env:AWS_PROFILE` is set if you use a named profile. Check:
   `aws sts get-caller-identity`.
2. The GPU quota is approved ([K5](#k5-aws-serving), step 4). `ops.py check` reads it.
3. Optional settings in `.env`:

| Key | Purpose |
|---|---|
| `TF_VAR_alert_email` | alarms and the weekly report by e-mail (confirm the SNS mail) |
| `TF_VAR_allowed_cidrs` | who may open the console (default: this machine's public IP) |
| `TF_VAR_audit_lock_mode`, `TF_VAR_audit_lock_days` | real production: `COMPLIANCE` and `1827`. The default (`GOVERNANCE`, 1 day) keeps a test stack destroyable |

4. Optional: `gh auth login` ([K6](#k6-github-optional)), so `up` also wires GitHub Actions (CI deploys of `main`).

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

## F. Delete everything

Do the parts that apply, in this order. Each one removes only what ARGUS created.

### F1. AWS (stops the AWS bill)

```powershell
python deploy/ops.py status           # what is running now
python deploy/ops.py down --all       # asks you to type the stack name (argus-prod) to confirm; -y skips the question
python deploy/ops.py audit            # must list nothing tagged Project=argus
```

(Or `.\argus.ps1 aws down --all`, or the UI's **AWS deployment** page → **Destroy**, which runs the GitHub workflow `destroy.yml`; it needs `ARGUS_GITHUB_TOKEN`, K6.)

- `down` empties the Object Lock audit bucket (with the GOVERNANCE bypass), then `terraform destroy` removes the
  whole stack: GPU host, console, ALB, Cognito users, MLflow and its database, Kinesis, Firehose, Lambdas, alarms,
  secrets, registries, models and the audit archive.
- `--all` then also removes the bootstrap: the Terraform state bucket and the GitHub CI role.
- Without `--all`, the state bucket stays (a few cents a month) and the next `ops.py up` is faster.
- AWS keeps the KMS key "pending deletion" for 7 days (its minimum), and `audit` may show deleted resources for a few
  minutes while the tag index catches up. Run `audit` again later if it lists anything.
- With `TF_VAR_audit_lock_mode=COMPLIANCE`, AWS refuses to delete locked audit objects until their retention ends: that
  is the point of COMPLIANCE. Use it only for a real production stack.
- Check the bill: AWS console → **Billing and Cost Management → Bills** for the current month.

### F2. Hyperstack (stops the GPU bill)

```powershell
python deploy/hyperstack/hs.py list          # every ARGUS VM, from any machine
python deploy/hyperstack/hs.py delete        # the VM this machine created (asks first; -y skips the question)
python deploy/hyperstack/hs.py list          # nothing left
```

- **Before deleting a VM that finished a run, make sure the run is safe:** `hs.py download <run>` (laptop copy) or
  `hs.py upload <run>` (AWS hand-over). The pipeline does this itself; `delete` on its own does not.
- A VM created by the AWS retrain Lambda: `python deploy/ops.py retrain stop --vm-id <id>` (the id from
  `retrain status` or `hs.py list`).
- A VM this machine did not create: delete it in the Hyperstack console (**Virtual Machines** → the VM → **Delete**).
- The environment `argus` and the key pair `argus-operator` cost nothing and are reused. To remove them too:
  console → **Key Pairs** and **Environments**.
- Check the bill: Hyperstack console → **Billing** (usage per hour).

### F3. This machine

```powershell
.\argus.ps1 stream stop          # if it runs
.\argus.ps1 unserve              # if a run is served
.\argus.ps1 agent stop           # if the operations agent runs
.\argus.ps1 aws-local down       # if a rehearsal stack is still up (--keep)
.\argus.ps1 down                 # stops every container; data, runs and models stay on disk
.\argus.ps1 clean                # removes everything local AWS testing left, the cached emulator images too
```

Your runs in `training/outputs/` and the dataset in `training/data/` survive all of that. To bring a model back to AWS
later: `ops.py up`, `ops.py handover-env --write`, `hs.py handover <run>`, `ops.py serve <run>`. No retraining is
needed.

To remove **everything** ARGUS put on this machine (only when you are done with the project):

```powershell
docker compose --profile serve --profile stream --profile job down --volumes   # + the volumes redis-data and stream-data
docker images --filter reference='argus-*'        # the ARGUS images: remove them with docker rmi <name>
docker rmi vllm/vllm-openai:v0.33.0              # the vLLM image (about 35 GB)
docker volume rm argus-tf-plugins                 # the rehearsal's cached Terraform providers
```

Then delete the folder. **Copy `.env` somewhere safe first if you will need the Supabase key again.**

### F4. Keys

When the project ends, or when someone who had a key leaves:

| Key | Revoke it at |
|---|---|
| Hyperstack API key | Hyperstack console → API Keys → delete |
| Hugging Face token | huggingface.co → Settings → Access Tokens → the token → Delete |
| GitHub token | GitHub → Settings → Developer settings → Fine-grained tokens → Delete |
| AWS access key (if you made one) | IAM → Users → your user → Security credentials → Deactivate, then Delete |
| AWS SSO login | `aws sso logout` (the Identity Center user can be removed in IAM Identity Center → Users) |
| Supabase key | only the data owner can rotate it (Project Settings → API Keys); tell them |
| The hand-over key (`ARGUS_HANDOVER_KEY_*`) | removed by `ops.py down` with the stack |
| Scoring tokens, Redis password | local only: Settings → rotate, or delete the lines from `.env` |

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

## H. Command reference

Every command prints what it runs. The UI runs the same commands (`deploy/ops_actions.json`): the **UI** column names
the page.

### This machine (`argus.ps1`)

| Command | What it does | UI |
|---|---|---|
| `.\argus.ps1 build` | build every image (training first) | Operations |
| `.\argus.ps1 up` | UI :3000, platform API :8090, MLflow :5000 | – |
| `.\argus.ps1 down` | stop every container (data stays) | – |
| `.\argus.ps1 status` | containers, images, training jobs | System; Operations (check) |
| `.\argus.ps1 sync` | download / update the dataset from Supabase | Dataset; Operations |
| `.\argus.ps1 prefetch <profile>` | download every model of a profile (checks gated access) | Operations |
| `.\argus.ps1 train <profile> [run]` | one training run (`smoke`, `prod_a100`) | Launch |
| `.\argus.ps1 report <run>...` | `report.md` per run + `comparison.md` | Operations; Compare |
| `.\argus.ps1 serve [run]` / `unserve` | start / stop Redis, vLLM scorer, API :8080, explainer :8000 | Operations |
| `.\argus.ps1 apply <service>...` | recreate services after a `.env` change | Settings → Apply |
| `.\argus.ps1 scenarios` | every CRD / LLD scenario against the served API | Operations |
| `.\argus.ps1 loadtest [rps] [sec]` | API latency at a fixed rate | Operations |
| `.\argus.ps1 stream` / `stream stop` | local Kinesis (Floci) + stream scorer :8003 | Live stream |
| `.\argus.ps1 agent start\|stop\|status` | the operations agent (lets the UI run host commands) | – |
| `.\argus.ps1 logs [service\|job id]` | follow logs | Runs (job logs) |
| `.\argus.ps1 test` | every test suite, AWS on a throwaway Floci | – |
| `.\argus.ps1 aws-local up [--keep]` | rehearse the AWS stack on Floci, then destroy it | Operations |
| `.\argus.ps1 aws-local verify` / `destroy` / `down` | re-check a kept stack / destroy it / remove the emulator | Operations |
| `.\argus.ps1 clean` | remove everything local AWS testing left, its cached images too | Operations |
| `.\argus.ps1 hyperstack <command>` | = `python deploy/hyperstack/hs.py <command>` | Operations → Hyperstack |
| `.\argus.ps1 aws <command>` | = `python deploy/ops.py <command>` | AWS deployment; Operations (status, serve, secrets, handover-env) |

### Hyperstack (`python deploy/hyperstack/hs.py`)

| Command | What it does |
|---|---|
| `pipeline --profile prod\|smoke [--run-name R] [--keep-vm] [--no-download]` | everything, unattended: create → push → setup → train → upload / download → delete |
| `create [--profile P]` | create the VM (environment, key pair, SSH open to this machine's IP only) |
| `status` / `list [--images]` | this machine's VM / every ARGUS VM (the images offered) |
| `push` | copy the code and the training settings of `.env` to the VM |
| `setup --profile P` | install on the VM: Docker image, dataset, models |
| `check [--full]` | check the VM (`--full`: CUDA, gated models, tests) |
| `train --profile P [--run-name R] [--wait] [--no-upload] [-- --set key=value]` | start the run on the VM |
| `logs` | follow the VM's training log |
| `upload <run>` | on the VM: the run's bundle → the AWS hand-over |
| `download <run>` | the run's bundle → `training/outputs/<run>` |
| `handover <run>` | this machine's copy → the AWS hand-over (no VM needed) |
| `ssh [command]` | a shell on the VM, or one command |
| `delete [-y]` | delete the VM (billing stops) |

Linux: `bash deploy/hyperstack/pipeline.sh` (with `PROFILE=prod`), `vm.sh`, `bundle.sh`.

### AWS (`python deploy/ops.py`)

| Command | What it does |
|---|---|
| `check` | read-only: tools, identity, settings, name clashes, quotas |
| `up` | everything: check → bootstrap → deploy → secrets → URLs |
| `bootstrap` | the Terraform state bucket, the GitHub CI role and GitHub settings |
| `deploy [--tag T]` | images → ECR, code and datasets → S3, `terraform apply` (what CI runs) |
| `images [--tag T]` / `code` / `dataset` | one part of `deploy` only |
| `secrets` | the training settings of `.env` → Secrets Manager (for retraining from AWS) |
| `handover-env [--write]` | the hand-over bucket and upload-only key (into `.env` with `--write`) |
| `serve <run>` | make a `candidate` the GPU host's active run |
| `register <run>` | re-run the registrar for a handed-over run |
| `retrain start\|status\|stop [--profile P] [--run R] [--vm-id ID]` | a Hyperstack training VM, created from AWS |
| `user add <email> <group>...` / `user list` | console logins (`analyst`, `approver`, `support`, `mlops`) |
| `status` | URLs, services, GPU host, active run, alarms |
| `down [--all] [-y]` | destroy the stack (`--all`: also the bootstrap) |
| `audit` | anything still tagged `Project=argus` |

Global options: `--region` (default `ap-south-1`), `--project` (`argus`), `--environment` (`prod`),
`--github-repo owner/repo`.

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
| Hyperstack: 401 / "unauthorized" | the API key is wrong or was deleted: generate a new one (K3) |
| Hyperstack: "key pair argus-operator … holds a different public key" | your SSH key changed since the key pair was registered: delete key pair `argus-operator` in the console (Key Pairs), then run again. No VM was created, nothing bills |
| Hyperstack: no capacity for the flavor | try later, or another region with A100s (`HYPERSTACK_REGION`, then `list --images`) |
| Hugging Face 401 / 403 on a model | a gated model was added to the profile: approval and a token are needed (K2) |
| Supabase 401 / 403 during `sync` | wrong key, or a publishable key without read policies: use a secret key (K1) |
| AWS: `ExpiredToken` / "SSO session expired" | `aws sso login` again |
| AWS: `VcpuLimitExceeded` / G/VT quota 0 | the GPU quota (K5, step 4) |
| AWS: no alarm e-mails | confirm the SNS subscription e-mail (K7) |
| AWS: `check` reports a name clash or a quota | follow its message; see [deploy/README.md, section 10](deploy/README.md#10-troubleshooting) |

More: [README.md, section 20](README.md#20-troubleshooting).
