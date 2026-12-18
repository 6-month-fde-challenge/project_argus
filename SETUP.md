# ARGUS: setup from scratch

This guide takes you from a clean machine to a served model, then to production training on Hyperstack and serving
on AWS. Follow the parts in order. Each step says what to run and what you should see.

| Part | What you get | Time |
|---|---|---|
| [0. Accounts and keys](#0-accounts-and-keys) | every account, key and quota, and where each one goes | 1–3 days (AWS quota) |
| [A. The machine](#a-the-machine) | Git, Docker with GPU support, the code, `.env` | 30–60 min |
| [B. Build and start](#b-build-and-start) | the UI, the platform API and MLflow running | 30 min |
| [C. Laptop smoke test](#c-laptop-smoke-test) | the test profile trained, served and checked; the AWS stack rehearsed on Floci | 1–2 h |
| [D. Production training on Hyperstack](#d-production-training-on-hyperstack) | `argus_prod_a100` trained on an A100, laptop copy kept; optionally served on this machine with Floci (no AWS) | 6–8 h (estimate) |
| [E. AWS: serve and stream](#e-aws-serve-and-stream) | the full stack in ap-south-1 serving a candidate | 1–2 h |
| [F. Delete everything](#f-delete-everything) | nothing left, nothing billing: AWS, Hyperstack, this machine, the keys | 30 min |
| [G. Linux instead of Windows](#g-linux-instead-of-windows) | the same steps with `docker compose` and `deploy/compose/*.sh` | – |
| [H. Command reference](#h-command-reference) | every command in one table, with its UI page | – |

## The four scenarios

ARGUS runs in four ways. Pick yours, then follow its route; each step links to its section below.

| # | Scenario | Training | Serving (scoring API, vLLM, Redis) | "AWS" services (Kinesis, S3, SNS, Lambdas…) | UI | Accounts | ≈ Cost |
|---|---|---|---|---|---|---|---|
| **S1** | **Laptop only** | this machine's GPU, test profile `smoke` | this machine | the stream's small local Kinesis (Floci) | http://localhost:3000 | Supabase key | ₹0 |
| **S2** | **Laptop + the AWS stack rehearsed on Floci** | as S1 | this machine | **the real Terraform applied to Floci**, checked, then destroyed | localhost | Supabase key | ₹0 |
| **S3** | **Hyperstack training + serving on this machine with Floci** | **Hyperstack A100**, production profile | this machine | Floci, as S2 | localhost | Supabase, Hyperstack, SSH key | ≈ ₹1,000–1,500 (Hyperstack) |
| **S4** | **Hyperstack training + real AWS** | Hyperstack A100 | **AWS EC2 GPU host** (g6.xlarge, L4) | **AWS ap-south-1** | AWS console (ALB + Cognito login) | all of part 0 | Hyperstack as S3 + AWS ≈ ₹105/h while up |

Floci is an open-source AWS emulator that runs in a container on this machine: no AWS account, nothing billed. The
same Terraform files serve S2/S3 (on Floci) and S4 (on AWS); only `deploy/local/floci_override.tf`, applied to a copy,
points them at the emulator.

**Route S1: laptop only**
1. Keys: [K1](#k1-supabase-the-dataset) (Supabase). 2. [A](#a-the-machine): tools, code, `.env`.
3. [B](#b-build-and-start): build, start, dataset, tests. 4. [C1–C6](#c-laptop-smoke-test): train `smoke`, serve it,
scenarios, UI, stream. 5. [F3](#f3-this-machine): stop and clean.

**Route S2: + the AWS stack on Floci**
1. Route S1, steps 1–4. 2. [C7](#c7-rehearse-the-aws-stack-on-floci-no-aws-account): `.\argus.ps1 aws-local up`.
3. [C8](#c8-back-to-production-settings), then [F3](#f3-this-machine).

**Route S3: train on Hyperstack, serve here with Floci**
1. Keys: [K1](#k1-supabase-the-dataset), [K3](#k3-hyperstack-training-vms), [K4](#k4-ssh-key-pair)
   ([K2](#k2-hugging-face-token-optional) optional). 2. [A](#a-the-machine) and [B](#b-build-and-start).
3. Recommended: route S1 first (proves the code on this machine for free).
4. [D1–D5](#d-production-training-on-hyperstack): what is automated, settings, how keys travel, cost, keep this
   machine awake. 5. [D6](#d6-first-a-smoke-run-on-hyperstack): smoke run on Hyperstack.
6. [D7–D9](#d7-train): train `prod`, read the verdict, check no VM is left.
7. [D11](#d11-serve-the-trained-run-on-this-machine-with-the-aws-stack-on-floci-no-aws-account): serve it here, stream,
   rehearse the AWS stack on Floci. 8. [F2](#f2-hyperstack-stops-the-gpu-bill) and [F3](#f3-this-machine).

**Route S4: train on Hyperstack, serve on real AWS**
1. Keys: all of [part 0](#0-accounts-and-keys) (the AWS GPU quota can take days: request it first).
2. Route S3, steps 2–6 (or train after step 3 below, with the hand-over set: [D2](#d2-settings)).
3. [E1–E3](#e-aws-serve-and-stream): AWS login, `ops.py check` / `up`, console users.
4. [E4–E6](#e4-hand-the-trained-run-over-to-aws): hand the run over, serve the candidate, stream.
5. [F1](#f1-aws-stops-the-aws-bill), [F2](#f2-hyperstack-stops-the-gpu-bill): destroy everything the same day.

**How to check that each scenario works**

| Check | S1 | S2 | S3 | S4 |
|---|---|---|---|---|
| Code tests (no account, AWS calls go to a throwaway Floci) | `.\argus.ps1 test` ([B6](#b6-run-the-tests)) | same | same | same, before deploying |
| API health | `curl.exe http://localhost:8080/v1/health` | same | same | `python deploy/ops.py status` (prints the active run and its health) |
| The CRD / LLD scenarios (worked example, fraud vs genuine, blocked device, two-person thresholds, allowlist, 400, 401, support lookup, change log; each restored afterwards) | `.\argus.ps1 scenarios` ([C4](#c4-run-the-scenarios)) | same | same | on the GPU host ([E5](#e5-serve-the-candidate)) |
| The UI | http://localhost:3000 | same | same | the console URL `ops.py up` printed (Cognito login) |
| The AWS stack | – | `.\argus.ps1 aws-local up`: 21 checks, `terraform destroy`, 20 "gone" checks, `Rehearsal PASSED` | same | `ops.py status`; after `down --all`: `ops.py audit` lists nothing |
| Nothing left behind | `docker ps -a` empty after `.\argus.ps1 down` | same (`aws-local up` removes its emulator) | + `hs.py list`: no VM | + `ops.py audit` and `hs.py list` empty |

## The two UIs, and what each button does

The same UI (the `frontend` and `platform` images) runs in two places:

| | **Local UI**: `.\argus.ps1 up`, http://localhost:3000 | **AWS console**: deployed by Terraform on ECS (scenario S4) |
|---|---|---|
| Who it is for | the **operator** (you): build, train, deploy, destroy | the **client's users** (groups analyst, approver, support, mlops): score, review, approve, watch |
| Login | none (bound to this machine) | Cognito, password + MFA, only from `allowed_cidrs` |
| Pages | every page, including **Operations**, **Settings**, **AWS deployment** | the same minus those three: an application cannot create the infrastructure it runs on, and must not be able to destroy it |

**What the local UI's buttons run** (the same commands as the command line: `deploy/ops_actions.json`):

| Page → button | Runs | Where it runs | Needs |
|---|---|---|---|
| Launch, Runs, Scoring, Rules & policy, Approvals, Live stream | the platform API | the local containers | `.\argus.ps1 up` |
| Operations → serve / stop serving, scenarios, load test, stream, build, dataset sync, report | `argus.ps1 …` | this machine | the **operations agent**: `.\argus.ps1 agent start` |
| Operations → Train on Hyperstack (whole run: profile, machine size, overrides, resume), VM status / check / download / upload / delete | `python deploy/hyperstack/hs.py …` | this machine (the VM at Hyperstack) | the agent, `HYPERSTACK_API_KEY`; **this machine on and awake for the whole run** (D5). A VM left running from this machine shows as a warning at the top of Operations |
| Operations → Rehearse the AWS stack locally (up / verify / destroy / down), clean | `argus.ps1 aws-local …`, `argus.ps1 clean` | this machine (Floci) | the agent |
| Operations → AWS status, serve a run on AWS, training secrets, hand-over key | `python deploy/ops.py …` | this machine, with your AWS login | the agent; the AWS CLI signed in (K5) |
| AWS deployment → Sync, **Deploy**, **Destroy** | the GitHub workflows `deploy.yml` / `destroy.yml` | **GitHub Actions** (assumes the CI role in AWS; nothing runs on this machine) | `ARGUS_GITHUB_TOKEN` (K6) and a **bootstrapped** account (below) |

**What only the command line does:**
1. Start the UI and the agent: `.\argus.ps1 up`, `.\argus.ps1 agent start`.
2. The **first** AWS setup: `python deploy/ops.py up` (or `bootstrap`) once, with your AWS login. It creates the
   Terraform state bucket and the GitHub CI role. Until then the AWS deployment page says "Not bootstrapped" and its
   Deploy button stays disabled.
3. Console users: `python deploy/ops.py user add <e-mail> <group>…`.

**Which code the UI deploys:** the Deploy and Destroy buttons run the workflows **from the `main` branch**, and
`deploy.yml` also runs on **every push to `main`** once the account is bootstrapped. Work on another branch is
deployed only from this machine: `python deploy/ops.py up` / `deploy` uses the code that is checked out.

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
   (`n3-A100x1`) bills by the hour while it exists; the production run takes about 6–8 h (an estimate; [D4](#d4-cost) has the costs).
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
winget install -e --id Amazon.SessionManagerPlugin   # part E only: a shell on the AWS GPU host (E5)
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
.\argus.ps1 check            # quick: GPU, disk, Docker, .env keys (present or not, never their values), data,
                             # images (size and age), finished runs, which services answer
.\argus.ps1 check --full     # + CUDA inside the training image, model access for ARGUS_PROFILE, and the platform
                             # and stream test suites (against a throwaway Floci; everything is removed afterwards)
.\argus.ps1 status           # what is running: containers, training jobs, images
```

The same check on Linux is `bash deploy/compose/check.sh [--full]`, and in the UI **Operations → Health check**. All
three run `deploy/check.py`. It ends with `ALL GOOD`, or lists the `FAIL` lines to fix (exit code 1).

Each kind of machine has its own check:

| Machine | Command | What it checks |
|---|---|---|
| this machine (laptop / Linux box) | `.\argus.ps1 check [--full]` | the above |
| the Hyperstack training VM | `python deploy/hyperstack/hs.py check [--full]` | GPU, disk, Docker, tmux, `.env`, data, the training image, runs, is training running, last log line |
| AWS, before deploying | `python deploy/ops.py check` | tools, settings, credentials, quotas, name collisions in the account |
| AWS, running | `python deploy/ops.py status` | services, GPU host, served run; plus the CloudWatch alarms (e-mail) |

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

Wait until `/v1/health` says `"status": "ok"` first: the vLLM servers compile for a minute or two after `serve`, and
until then scoring answers 503. With the tiny smoke models, `known_genuine` may fail: the smoke scorer can give the
known fraud and the known genuine transaction the same probability (both near 0), so "scored lower" cannot hold. That
is the size of the model, not the code; the production profile is what this check is for.

### C5. Try it from the UI

- **Scoring:** send a sample transaction; see the decision, reason codes and explanation.
- **Rules & policy:** change a threshold with two names (for example `test-requester` and `test-approver`) and a
  reason.
- **Live stream:** `.\argus.ps1 stream`, then **Start traffic**. Decisions, live recall and precision, and the drift
  panel appear. The stream runs on a local AWS emulator (Floci): open http://127.0.0.1:4567/_floci/ui to see its
  Kinesis streams, the SNS alert topic and the CloudWatch metrics in Floci's web console (it starts on the first
  visit and moves on to http://127.0.0.1:4501). `.\argus.ps1 stream stop` removes the console again.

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
`24 of 24 checks passed` / `Rehearsal PASSED`. The checks include: all resources created, a second plan changes
nothing, Kinesis (with the shard count or ON_DEMAND mode you set, README 16b), Firehose, secrets, the Fraud Model API reached, decisions published, the BLOCK alert on SNS, CloudWatch
metrics and alarms, the schedules, a Lambda run, and the per-shard view the Live stream page draws.

It then **destroys** the stack the way `python deploy/ops.py down` destroys the real one: it empties the Object Lock
audit bucket with the GOVERNANCE bypass (one archived decision is written first), runs `terraform destroy`, and checks
that the state is empty and no service lists anything of the stack. You should see
`Destroy complete! Resources: 191 destroyed.`, then `20 of 20 checks passed` and `Rehearsal PASSED`. To keep the
stack for inspection instead, use `.\argus.ps1 aws-local up --keep`, and later `.\argus.ps1 aws-local destroy`.
Every run comes with Floci's web console, where you browse the emulated AWS like the AWS console: S3 buckets,
Kinesis streams, Lambda functions, CloudWatch logs, metrics and alarms, Secrets Manager, SNS, ECS and so on. Open
http://127.0.0.1:4566/_floci/ui while the emulator runs (with `--keep` it stays up:
`.\argus.ps1 aws-local up --keep`). The console starts on the first visit (the first time, its image downloads in
about 2 minutes) and the page moves on to http://127.0.0.1:4500. It runs as one more container, reachable from this
machine only; `.\argus.ps1 aws-local down` removes it with the emulator, and `.\argus.ps1 clean` removes its image.
To leave it out: `--no-ui` (in Operations: tick *no web console*).
What an emulator cannot show (IAM enforcement, the load balancer,
Cognito, the GPU host, quotas) is listed in [deploy/README.md, sections 8 and 9](deploy/README.md#8-rehearse-the-aws-stack-locally-no-account).

The stream task gets the local API's time budget (the test profile allows a laptop GPU up to 6 s; on AWS the task
keeps production's 300 ms). The "Fraud Model API reached" line shows how many payments the model scored.

The run then removes the emulator, with every container, volume and network it started. After `--keep`, or if a
run was interrupted, remove it yourself:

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

The production run `argus_prod_a100` trains on one **A100 80 GB** VM at Hyperstack. `hs.py` creates the VM through the
Hyperstack API, trains, downloads a copy of the run to `training/outputs/` on this machine, and deletes the VM. No
AWS account is needed for any of it.

### D1. What is automated, and what is up to you

| Step | Who does it |
|---|---|
| Create the Hyperstack **environment** `argus` (region `CANADA-1`) | `hs.py`, through the API (reused when it exists) |
| Register your **public** SSH key as the key pair `argus-operator` | `hs.py`, through the API (reused when it exists, after checking it holds the same key) |
| Create the **VM** (flavor `n3-A100x1`, image `Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker`) | `hs.py` |
| Open **SSH (port 22) to your public IP only** | `hs.py` (it asks `checkip.amazonaws.com` for your IP; no AWS account involved) |
| Copy the **code** and the **training settings** to the VM | `hs.py`, over SSH (D3) |
| Install Docker, build the training image, download the dataset and the models | the VM itself (`setup_vm.sh`) |
| Train (all 17 stages), survive SSH drops | the VM, inside `tmux` |
| Download the finished run to `training/outputs/<run>` | `hs.py` |
| **Delete the VM** (billing stops) | `hs.py` |
| Paste the Hyperstack API key into `.env`, add credit | **you**, once (D2) |
| Keep this machine **switched on and awake** for the whole run | **you** (D5) |
| Check that **no VM is left** afterwards | **you** (D9) |
| Read the **verdict** (GO / NO-GO) | **you** (D8) |

There is no PuTTY, PuTTYgen or WinSCP step. `hs.py` uses the OpenSSH client built into Windows
(`C:\Windows\System32\OpenSSH\ssh.exe`), which reads the standard key `~/.ssh/id_ed25519` directly. PuTTYgen only
converts keys for PuTTY (`.ppk`), which is not used.

### D2. Settings

1. The Hyperstack account, credit and API key: [K3](#k3-hyperstack-training-vms).
2. An SSH key pair: [K4](#k4-ssh-key-pair). Check it exists:
   ```powershell
   type $HOME\.ssh\id_ed25519.pub              # the public key (safe to show; the private key id_ed25519 never is)
   ssh-keygen -l -f $HOME\.ssh\id_ed25519.pub   # its fingerprint, for comparing with the console later
   ```
3. Optional: a Hugging Face token ([K2](#k2-hugging-face-token-optional)). No model is gated; keep the `HF_TOKEN`
   line in `.env` (empty is fine) for later.
4. In `.env`:

| Key | Value |
|---|---|
| `HYPERSTACK_API_KEY` | the API key (required) |
| `HYPERSTACK_SSH_KEY` | only if your key is not `~/.ssh/id_ed25519` |
| `HYPERSTACK_REGION`, `HYPERSTACK_FLAVOR`, `HYPERSTACK_IMAGE` | only to change the defaults `CANADA-1`, `n3-A100x1`, `Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker` |
| `HYPERSTACK_KEYPAIR`, `HYPERSTACK_ENVIRONMENT` | only to change the names `argus-operator`, `argus` |
| `HYPERSTACK_MAX_HOURS` | only to change the overrun guard (prod 30 h, smoke 3 h) |
| `HF_TOKEN` | optional (no model is gated; raises download limits) |

Check the key and the image before you spend money:

```powershell
python deploy/hyperstack/hs.py list            # the API key works: lists ARGUS VMs (none yet)
python deploy/hyperstack/hs.py list --images   # the image is offered in your region
```

If the AWS stack is already up (part E), run `python deploy/ops.py handover-env --write` first. The VM then also
uploads the finished run straight to AWS. Without it (the default), the run is only downloaded to this machine.

**Why an A100:** the pilot fine-tunes two 7B models (Qwen2.5-7B, Mistral-7B) with LoRA in bf16, and the 7B teacher is
then trained through CPT, SFT and DPO: about 15 GB of weights plus training memory. The amount of data does not change
that; it changes only the time. A 48 GB card (`n3-RTX-A6000x1`) would also fit but needs its own profile with smaller
batch sizes (`prod_a100.yaml` sets them for 80 GB); 16–24 GB cards do not fit the 7B teacher.

### D3. How the code, the keys and the data reach the VM

| What | How | Where it ends up |
|---|---|---|
| **Code** | `hs.py push` packs `docker-compose.yml`, `training/`, `deploy/common.sh` and `deploy/hyperstack/` into a compressed archive in memory and streams it through the SSH connection. Never your dataset, outputs, `.env` or caches | `~/argus_solution` on the VM |
| **Training settings** | only `SUPABASE_URL`, `SUPABASE_KEY`, `HF_TOKEN` (when set) and the hand-over keys (when set) are read from your `.env` and sent through the SSH connection's input, **never as a command-line argument** (no process list or shell history shows them). Never printed | the VM's `~/argus_solution/.env`, readable by its owner only (`chmod 600`) |
| **Your public SSH key** | uploaded once as the key pair `argus-operator`; Hyperstack installs it on each new VM | the VM's `~ubuntu/.ssh/authorized_keys` |
| **Dataset** | the VM downloads it from Supabase with the key above | the VM's disk |
| **Model weights** | the VM downloads them from Hugging Face (all ungated) | the VM's disk |
| **The finished run** | `hs.py download` streams it back over SSH | `training/outputs/<run>` here |

When the VM is deleted, its disk goes with it: the copied `.env`, the dataset and the weights.

**The VM never receives** the Hyperstack API key, your scoring tokens, the Redis password or any AWS login.
**Nothing secret is saved in the repository:** the private key stays in `C:\Users\<you>\.ssh\`, the API key in the
git-ignored `.env`. `hs.py` keeps two small files about the VM in the git-ignored `training/outputs/_deploy/`:
`hyperstack_vm.json` (its id, name and IP) and `known_hosts` (its SSH host fingerprint).

**Key pair check:** when `argus-operator` already exists in Hyperstack, `hs.py` compares the public key stored there
(or its fingerprint) with your `.pub` file. If they differ (you made a new key on this machine), it stops **before**
creating a VM with: "key pair argus-operator … holds a different public key … No VM was created". Delete the key pair
in the console (**Key Pairs**) and run again; `hs.py` registers the new one.

### D4. Cost

Hyperstack quotes an hourly rate but bills on-demand VMs by the minute, from the moment the VM is created until it is
deleted: boot, setup, download, training, upload and the laptop copy all count, not only training (rates vary; check
the pricing page, and confirm in **Billing** after your first run). At about $1.35–1.40 per hour for `n3-A100x1` and
about ₹88 per US$:

| Run | Time (estimate) | ≈ ₹ |
|---|---|---|
| Smoke run (D6) | 0.5–1 h | 90–130 |
| Production run on the dataset kit (100,000 transactions), including setup and download (D7) | 6–8 h | 700–1,000 |
| Both | | ≈ 800–1,150 |
| With one rerun as a buffer | | ≈ 2,200 |

Add GST and your card's foreign-transaction fee (together about +20%). Each stage's real time is written to
`training/outputs/<run>/report.json` (`minutes`), so the first run replaces the estimate with a measurement. Serving
the run on this machine (D11) costs nothing.

### D5. Before a long run: keep this machine on and awake

The VM is deleted, and the overrun guard (`HYPERSTACK_MAX_HOURS`) is enforced, by the `hs.py pipeline` process **on
this machine**:

| What happens here | Effect |
|---|---|
| The network drops | fine: `hs.py` retries ("SSH dropped; the run continues on the VM in tmux") |
| The machine sleeps | `hs.py` pauses until it wakes; the VM keeps training and billing |
| The machine shuts down, loses power or restarts (Windows Update) | **nothing deletes the VM: it keeps billing** until you do D10 |

So, for the whole run:

1. Plug the machine in.
2. **Settings → System → Power → Screen and sleep → "When plugged in, put my device to sleep after": Never.**
3. **Settings → Windows Update → Pause updates** (1 week).
4. Leave the PowerShell window open.

Put both settings back after the run.

### D6. First: a smoke run on Hyperstack

```powershell
python deploy/hyperstack/hs.py pipeline --profile smoke
```

About 30–60 minutes. It proves the API key, the key pair, the VM, the image, the setup and the data download before
you pay for a production run. Its run (`smoke`) is tagged `test`: it is never served in production. Afterwards:
`python deploy/hyperstack/hs.py list` must show no VM.

### D7. Train

```powershell
python deploy/hyperstack/hs.py pipeline --profile prod
```

The same as `.\argus.ps1 hyperstack pipeline --profile prod`, as `PROFILE=prod bash deploy/hyperstack/pipeline.sh`
on Linux, and as Operations → Hyperstack in the UI (with the operations agent running, B4).

You should see, in order: `Hyperstack: environment argus (CANADA-1), key pair argus-operator` → `Create VM
argus-laptop-…` → `SSH open to <your IP>/32 only` → `VM … ready` → `code and N training settings copied` → the setup
steps 1/5 to 5/5 → the training log, stage by stage (`=== [i/17] <stage>`) → `VM -> this machine:
training/outputs/argus_prod_a100` → the VM deleted.

Follow it from a second window with `python deploy/hyperstack/hs.py logs`, or open a shell on the VM with
`python deploy/hyperstack/hs.py ssh` (more in D7a).

The VM is deleted on every exit, except when a finished run exists only on the VM. Then the pipeline keeps the VM and
says so: run `python deploy/hyperstack/hs.py download argus_prod_a100`, then `python deploy/hyperstack/hs.py delete`.

**Options** (the same in Operations → Train on Hyperstack):

```powershell
python deploy/hyperstack/hs.py list --flavors                               # the machine sizes of your region
python deploy/hyperstack/hs.py pipeline --profile prod --flavor n3-A100x2   # 2 A100s: the scorer and explainer
                                                                            # branches train side by side
python deploy/hyperstack/hs.py pipeline --profile prod -- --set=pilot.max_steps=30 --set=dpo.max_pairs=200
```

An override's key must be a setting of the profile (`training/configs/<profile>.yaml` or `base.yaml`): an unknown key
stops the command before a VM is created. A bigger machine costs more per hour for fewer hours; one A100 is the
measured default.

### D7a. Run names and training logs

**The run name is the one ID of a training run.** It names the Hyperstack VM (`argus-laptop-<run>` when this machine
creates it, `argus-train-<run>` when the AWS retrain Lambda does; `_` written as `-`), the run folder (`training/outputs/<run>/` on the VM and here), the MLflow run, the S3 prefixes
(`handover/<run>/`, then `models/<run>/`) and the served model (`RUN_NAME`). By default it is the profile's
(`argus_prod_a100` for prod, `smoke` for smoke); choose your own with `--run-name`:

```powershell
python deploy/hyperstack/hs.py pipeline --profile prod --run-name argus_prod_202612
```

**A run never overwrites another run here.** If `training/outputs/<run>` already exists on this machine, the pipeline
does not start (before any VM exists, so it costs nothing), and `download` refuses. Unpacking one run on top of another
would mix their files: the old run's scorer could end up next to the new run's report. Choose another run name, or
pass `--replace` to replace the local copy as a whole (`pipeline ... --replace`, `download <run> --replace`; in the UI:
the *replace* tick). Downloads are unpacked into `training/outputs/_download_<run>`, checked against `bundle.json`, and
only then moved into place; an interrupted download leaves the old folder untouched.

**Where the training log is, and how to see it:**

| Started by | The log | How to see it |
|---|---|---|
| `hs.py pipeline` (or the UI's *Train on Hyperstack*) | `training/outputs/_logs/train.log` on the VM | the pipeline prints it as it grows (about every minute); the UI shows the job's output live |
| anything, while the VM exists | the same file | `python deploy/hyperstack/hs.py logs` (follows it; Ctrl+C stops only the viewer) |
| | | `python deploy/hyperstack/hs.py ssh`, then `tail -f training/outputs/_logs/train.log`, or `tmux attach -t train` (leave with Ctrl-B, then D; never Ctrl+C there) |
| | | `python deploy/hyperstack/hs.py check`: is training running, and the last log line |
| the AWS retrain Lambda (E7), or any run with the AWS hand-over set | `/home/ubuntu/argus/training/outputs/_logs/train.log`, and `/var/log/argus-train.log` (the VM's setup) | **live in the AWS console**: **Runs** → the run (stages, loss charts, `train.log` among its files), refreshed every minute. The VM sends its progress to `s3://<bucket>/handover/<run>/live/` (E7). No SSH to these VMs: a failed run also writes `handover/<run>/FAILED` (exit code, last 100 log lines), and the alert e-mail carries those lines |
| training on this machine (`.\argus.ps1 train`, UI **Launch**) | the job's output, and `training/outputs/<run>/events.jsonl` | **Runs** → the run: stages and loss charts live, the *Logs* tab; MLflow http://localhost:5000 |
| any finished run | `training/outputs/<run>/report.json` (each stage's status, minutes and error), `train.log` (the whole training log, kept with the run) | `.\argus.ps1 report <run>`, or **Runs** in the UI (on AWS: `models/<run>/` in S3, and the console's Runs page) |

`hs.py logs` and `hs.py ssh` work for the VM this machine created (its address is in
`training/outputs/_deploy/hyperstack_vm.json`, which survives a restart).

### D8. Check the result

```powershell
.\argus.ps1 report argus_prod_a100
```

Open **Runs** → `argus_prod_a100`. Look at:

- the **pilot**: which of the 6 pairs (Qwen2.5-7B, Mistral-7B, Qwen2.5-1.5B × 2 prompt formats) won on validation
  PR-AUC;
- the **gate**: LLM (the pilot winner beat XGBoost by at least 0.03 PR-AUC) or HYBRID (XGBoost scores, the LLM only
  explains);
- the **holdout verdict**: GO or NO-GO;
- the **run status**: only a **candidate** (measured and GO) can be served in production. A NO-GO is a real result,
  not a failure of the tooling.

The served models are the two distilled students (Qwen2.5-0.5B scorer in FP8, Qwen2.5-1.5B explainer in AWQ 4-bit),
about 2 GB together. The 7B teacher is never served.

### D9. After every run: nothing left running

```powershell
python deploy/hyperstack/hs.py list      # must say: no ARGUS training VM
```

`.\argus.ps1 check` and the Operations page also warn while this machine's VM exists (a FAIL after 24 hours). With
the AWS stack up, its reaper deletes a VM a sleeping laptop left behind once the run is safe in S3 (2 hours after it
landed; never a VM started with `--keep-vm`, never one whose run is saved nowhere).

Then glance at **Billing** in the Hyperstack console. The environment `argus` and the key pair `argus-operator` stay
(they cost nothing and are reused).

### D10. If this machine died during a run

```powershell
python deploy/hyperstack/hs.py status                    # the VM this machine created: still running?
python deploy/hyperstack/hs.py logs                      # is training still going, or finished?
python deploy/hyperstack/hs.py download argus_prod_a100  # when it finished: the laptop copy (D7a: --replace)
python deploy/hyperstack/hs.py delete                    # always last
```

If training is still going, follow `logs` until it prints `finished with exit code 0`, then download and delete. Do
not run `train` again: that would start a second run on the same VM.

### D10a. If the run failed half way: resume it

A failed run keeps its finished stages: the pipeline downloads them to `training/outputs/<run>`, and the VM also
uploads them to the hand-over (`handover/<run>/partial.tar`) when it is set. Fix the cause, then:

```powershell
python deploy/hyperstack/hs.py pipeline --profile prod --run-name argus_prod_a100 --resume
```

A new VM gets this machine's copy and the ladder starts at the first unfinished stage (Operations: tick *Resume*).
From the AWS console: Launch → *Runs to resume* (E7). On this machine's GPU: the run page → **Resume**.

### D11. Serve the trained run on this machine, with the AWS stack on Floci (no AWS account)

After D8 shows a candidate:

```powershell
.\argus.ps1 up                          # the UI (http://localhost:3000), platform API, MLflow
.\argus.ps1 serve argus_prod_a100       # Redis, the FP8 scorer, the Fraud Model API, the AWQ explainer on this GPU
curl.exe http://localhost:8080/v1/health
.\argus.ps1 scenarios                   # every CRD / LLD scenario
.\argus.ps1 stream                      # the Live stream page
.\argus.ps1 aws-local up                # the real Terraform on Floci + the stream task against this API, then destroy
```

Leave `SCORING_CONFIG` unset (or `configs/prod_a100.yaml`): the production setup, which activates candidates only.

| Piece | On real AWS (part E) | Here |
|---|---|---|
| Scoring API, vLLM scorer and explainer, Redis | the EC2 GPU host (g6.xlarge, L4) | `docker compose` on this machine's GPU |
| The UI | ECS behind the ALB + Cognito login | `docker compose`, http://localhost:3000, no login, every page |
| Kinesis, Firehose, S3, SNS, SQS, Secrets Manager, alarms, schedules, Lambdas | AWS | Floci (C7): the same Terraform files, checked, then destroyed |
| Cost | ≈ $1.2/h (part E) | ₹0 |

What this cannot show: the GPU host itself (its startup script, the S3 download, vLLM on an L4), the load balancer,
the Cognito login, IAM and the quotas. Those need part E.

On a 4 GB laptop GPU the two vLLM servers get 25% and 45% of the memory (`VLLM_SCORER_GPU_UTIL`, `VLLM_GPU_UTIL`): the
students should fit, but tightly. If the explainer does not start, the API still decides every payment and explains
with templates (`/v1/health` says `degraded`). A laptop GPU does not meet the 250 ms p99 target; the latency that counts
is the one measured on the A100 during acceptance.

### D12. Step by step instead of the pipeline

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
Cognito, MLflow, Kinesis and the stream, the audit archive and the alarms. Details:
[deploy/README.md](deploy/README.md).

**Cost** (on-demand list prices; [deploy/README.md, section 2](deploy/README.md#2-cost) itemises them; ≈ ₹88 per US$):

| While the stack is up | ≈ US$ / h | ≈ ₹ / h |
|---|---|---|
| Everything, GPU host on | 1.2 | 105 |
| GPU host off (`TF_VAR_gpu_host_enabled=false`: console, MLflow, stream only) | 0.2 | 18 |

| Example | ≈ ₹ |
|---|---|
| `up` → a 4-hour demo → `down --all` (about 5 h billed) | 530 |
| Forgetting to destroy for a day | 2,550 |

Add 18% GST (AWS India). After `ops.py down --all` nothing bills.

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

**What goes to AWS Secrets Manager** (both secrets are encrypted with the stack's own KMS key and deleted at once by
`ops.py down`):

| Secret | Key-value pairs | From |
|---|---|---|
| `argus-prod/training` | `SUPABASE_URL`, `SUPABASE_KEY`, `HF_TOKEN`, `HYPERSTACK_API_KEY`, `PIP_INDEX_URL` (those set) | **copied from your `.env`** by `ops.py secrets` (part of `up`), for retraining from AWS (E7) |
| | `ARGUS_HANDOVER_KEY_ID`, `ARGUS_HANDOVER_KEY_SECRET` | created by Terraform (the upload-only S3 key) |
| | `HYPERSTACK_SSH_PUBLIC_KEY` | your **public** SSH key (never the private one) |
| `argus-prod/app` | `ARGUS_SCORING_TOKEN`, `ARGUS_SCORING_ADMIN_TOKEN`, `ARGUS_STREAM_CONTROL_KEY`, `REDIS_PASSWORD`, `MLFLOW_DB_PASSWORD` | **generated by Terraform**: your local tokens are not copied |

Nothing else of `.env` leaves this machine. The values are written to a temporary file for the AWS CLI (never a
command-line argument) and never printed: `ops.py` reports only the number of keys and which required ones are
missing.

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

It prints the URLs, the services, the GPU host (with its instance id), the active run and its health, and the alarms.

**Run the CRD / LLD scenarios on AWS.** The Fraud Model API on AWS is reachable only from the stream and the console,
not from your machine, so the scenarios run on the GPU host itself. The host has no SSH: you open a shell through
AWS Systems Manager. Not yet run on a real deployment (deploy/README.md, section 9):

```powershell
winget install -e --id Amazon.SessionManagerPlugin   # once: the AWS CLI's Session Manager plugin
python deploy/ops.py status                          # note the GPU host's instance id (i-...)
aws ssm start-session --target i-0123456789abcdef0 --region ap-south-1
```

Then, in that shell on the GPU host:

```bash
sudo docker compose -f /opt/argus/docker-compose.yml --env-file /opt/argus/.env exec -T scoring \
  python -m argus_api.scenarios --config configs/prod_a100.yaml --url http://localhost:8080
exit
```

The same scenarios as C4, with the same expected outcomes; every change they make is restored. From the console you
can also try transactions by hand: **Scoring** → send a sample.

### E6. Stream

Console → **Live stream** → **Start traffic**. The page animates every transaction through the pipeline: its Kinesis
shard, the stream scorer, the API's steps, the decision, the decisions stream and the audit (click one to trace it).
Decisions go to Kinesis, Firehose archives them to the audit bucket, and BLOCK actions go to SNS. For a festive peak,
raise `TF_VAR_kinesis_shards` (or set `TF_VAR_kinesis_mode=ON_DEMAND`) and `ops.py deploy` (README, section 16b). The drift job runs daily on the GPU host at 00:30 UTC (06:00 IST).

### E7. Retraining from AWS (optional)

Console → **Launch** → Training VM (profile, machine size, overrides, resume; *Delete VM* asks first), or:

```powershell
python deploy/ops.py retrain start --profile prod [--flavor n3-A100x2] [--set pilot.max_steps=30]
python deploy/ops.py retrain start --run argus_202612 --resume      # a failed run, from its partial.tar
python deploy/ops.py retrain status                                 # VMs, machine sizes, profiles, runs to resume
python deploy/ops.py retrain stop --vm-id <id>
```

The console offers the profiles `ops.py deploy` uploaded (`code/configs/`, so a new profile needs a deploy first) and
the machine sizes of the Terraform variable `hyperstack.flavors`; the console checks every override's key against the
profile before the Lambda is called.

The retrain Lambda creates the Hyperstack VM with the settings from Secrets Manager. The VM installs itself
(cloud-init), trains, and uploads the bundle to `handover/<run>/` with the upload-only key; the registrar registers
it. Monthly and quarterly runs start on a schedule (EventBridge) when `retrain_enabled` is set.

The **reaper** (every 30 minutes) deletes a training VM when:

| What it sees | Why | The alert e-mail says |
|---|---|---|
| `handover/<run>/bundle.json` or `models/<run>/bundle.json` | the run finished and is safe in S3 (also a NO-GO or a failed stage: the run is registered as *rejected* or *unverified*) | `bundle uploaded` |
| `handover/<run>/FAILED`, newer than the VM | the VM reported a failure: setup failed, the data download failed, the training process died before a report, or the upload failed | `training failed (exit code N)`, followed by the last 100 log lines |
| Hyperstack status `ERROR` | the VM itself failed | `VM in ERROR` |
| older than `training_max_hours` (30 h) | the overrun guard: nothing else stopped it | `over 30 h (overrun guard)` |

A VM your machine created with `hs.py` (`argus-laptop-<run>`) is your machine's to delete. The reaper deletes one
only when its run reached S3 (or reported a failure) after the VM was created, more than `laptop_vm_grace_hours` (2)
ago: the machine evidently stopped looking after it. Never one started with `--keep-vm` (label `keep=1`), never one
whose run is saved nowhere: past `training_max_hours` it e-mails once instead. With the VM, the reaper (and `retrain stop`) deletes the VM's `.env`
copy, `retrain/<run>/env`, with every version; a lifecycle rule removes any left after 1 day.

**Watching an AWS retrain live:** console → **Runs** → the run. While it trains, the VM sends `events.jsonl`,
`report.json` and its log to `s3://<bucket>/handover/<run>/live/` every minute (`deploy/hyperstack/live_upload.sh`),
and the console copies them every minute: the stages, the loss charts and `train.log` appear as for a local run.
When the run is registered, its final files (including the whole `train.log`) come from `models/<run>/`. The console
may read `handover/*/live/` only, never the rest of a hand-over. Cost: about 120 small uploads an hour (< ₹1 a run).

These VMs accept no SSH. The `FAILED` file and the e-mail are how you see why a run failed; the file stays in S3
for 14 days (the `handover/` lifecycle rule). `HF_TOKEN` is optional here too: the shipped models are ungated.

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
| B5 check | `.\argus.ps1 check [--full]` | `bash deploy/compose/check.sh [--full]` (both run `deploy/check.py`) |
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
| `.\argus.ps1 check [--full]` | health check of this machine (B5) | Operations (Health check) |
| `.\argus.ps1 status` | containers, images, training jobs | System |
| `.\argus.ps1 sync` | download / update the dataset from Supabase | Dataset; Operations |
| `.\argus.ps1 prefetch <profile>` | download every model of a profile (checks gated access) | Operations |
| `.\argus.ps1 train <profile> [run]` | one training run (`smoke`, `prod_a100`) | Launch |
| `.\argus.ps1 report <run>...` | `report.md` per run + `comparison.md` | Operations; Compare |
| `.\argus.ps1 serve [run]` / `unserve` | start / stop Redis, vLLM scorer, API :8080, explainer :8000 | Operations |
| `.\argus.ps1 apply <service>...` | recreate services after a `.env` change | Settings → Apply |
| `.\argus.ps1 scenarios` | every CRD / LLD scenario against the served API | Operations |
| `.\argus.ps1 loadtest [rps] [sec]` | API latency at a fixed rate | Operations |
| `.\argus.ps1 stream` / `stream stop` | local Kinesis (Floci, web console http://127.0.0.1:4567/_floci/ui) + stream scorer :8003 | Live stream |
| `.\argus.ps1 agent start\|stop\|status` | the operations agent (lets the UI run host commands) | – |
| `.\argus.ps1 logs [service\|job id]` | follow logs | Runs (job logs) |
| `.\argus.ps1 test` | every test suite, AWS on a throwaway Floci | – |
| `.\argus.ps1 aws-local up [--keep] [--no-ui]` | rehearse the AWS stack on Floci, then destroy it; Floci's web console comes with it (http://127.0.0.1:4566/_floci/ui), `--no-ui` leaves it out | Operations |
| `.\argus.ps1 aws-local verify` / `destroy` / `down` | re-check a kept stack / destroy it / remove the emulator | Operations |
| `.\argus.ps1 clean` | remove everything local AWS testing left, its cached images too | Operations |
| `.\argus.ps1 hyperstack <command>` | = `python deploy/hyperstack/hs.py <command>` | Operations → Hyperstack |
| `.\argus.ps1 aws <command>` | = `python deploy/ops.py <command>` | AWS deployment; Operations (status, serve, secrets, handover-env) |

### Hyperstack (`python deploy/hyperstack/hs.py`)

| Command | What it does |
|---|---|
| `pipeline --profile prod\|smoke\|<profile> [--run-name R] [--flavor F] [--resume] [--keep-vm] [--no-download] [--replace] [-- --set=k=v ...]` | everything, unattended: create → push → setup → train → upload / download → delete. Refuses to start when `training/outputs/<run>` exists here, unless `--replace` (D7a) or `--resume` (D10a) |
| `create [--profile P] [--flavor F]` | create the VM (environment, key pair, SSH open to this machine's IP only) |
| `status` / `list [--images] [--flavors]` | this machine's VM / every ARGUS VM (the images / machine sizes offered) |
| `push` | copy the code and the training settings of `.env` to the VM |
| `setup --profile P` | install on the VM: Docker image, dataset, models |
| `check [--full]` | check the VM: is training running, the last log line (`--full`: CUDA, model access, tests) |
| `train --profile P [--run-name R] [--wait] [--no-upload] [--resume] [-- --set key=value]` | start the run on the VM |
| `logs` | follow the VM's training log (D7a) |
| `upload <run>` | on the VM: the run's bundle → the AWS hand-over |
| `download <run> [--replace]` | the run's bundle → `training/outputs/<run>`, checked; refuses a local run of the same name unless `--replace` |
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
| `retrain start\|status\|stop [--profile P] [--run R] [--flavor F] [--set k=v] [--resume] [--vm-id ID]` | a Hyperstack training VM, created from AWS |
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
