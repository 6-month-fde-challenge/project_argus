# ARGUS: setup from scratch

This guide takes you from a clean machine to a served model, then to production training on Hyperstack and serving
on AWS. Follow the parts in order. Each step says what to run and what you should see.

| Part | What you get | Time |
|---|---|---|
| [0. Accounts and keys](#0-accounts-and-keys) | every account, key and quota, and where each one goes | 1–3 days (AWS quota) |
| [A. The machine](#a-the-machine) | Git, Docker with GPU support, the code, `.env` | 30–60 min |
| [B. Build and start](#b-build-and-start) | the UI, the platform API and MLflow running | 30 min |
| [C. Laptop smoke test](#c-laptop-smoke-test) | the test profile trained, served and checked; the AWS stack rehearsed on Floci, both AWS flows included (S4a hand-over, S4b training from the console) | 1–2 h (+ 1–2 h for the S4b rehearsal) |
| [D. Production training on Hyperstack](#d-production-training-on-hyperstack) | `argus_prod` trained on an A100 from this machine, laptop copy kept; optionally served on this machine with Floci (no AWS) | 6–8 h (estimate) |
| [E. AWS: serve and stream](#e-aws-serve-and-stream) | the full stack in ap-south-1: a run handed over (S4a) or trained from the console (S4b), promoted from the console, serving, streaming | 1–2 h (+ training for S4b) |
| [F. Delete everything](#f-delete-everything) | nothing left, nothing billing: AWS, Hyperstack, this machine, the keys | 30 min |
| [G. Linux instead of Windows](#g-linux-instead-of-windows) | the same steps with `docker compose` and `deploy/compose/*.sh` | – |
| [H. Command reference](#h-command-reference) | every command in one table, with its UI page | – |

## The scenarios

ARGUS runs in five ways. Pick yours, then follow its route; each step links to its section below.

| # | Scenario | Training | Serving (scoring API, vLLM, Redis) | "AWS" services (Kinesis, S3, SNS, Lambdas…) | UI | Accounts | ≈ Cost |
|---|---|---|---|---|---|---|---|
| **S1** | **Laptop only** | this machine's GPU, test profile `smoke` | this machine | the stream's small local Kinesis (Floci) | http://localhost:3000 | none | ₹0 |
| **S2** | **Laptop + the AWS stack rehearsed on Floci** | as S1 | this machine | **the real Terraform applied to Floci**; both AWS flows below rehearsed (hand-over, training from the console), checked, then destroyed | localhost, and the emulated AWS console on http://127.0.0.1:8015 | none | ₹0 |
| **S3** | **Hyperstack training + serving on this machine with Floci** | **Hyperstack A100**, production profile | this machine | Floci, as S2 | localhost | Hyperstack, SSH key | ≈ ₹1,000–1,500 (Hyperstack) |
| **S4a** | **Real AWS, training started from this machine** (Hyperstack → laptop copy → hand-over) | Hyperstack A100, started by `hs.py` / Operations | **AWS EC2 GPU host** (g6.xlarge L4, or g5 / g6e: the first in stock) | **AWS ap-south-1** | AWS console (ALB + Cognito login) | all of part 0 | Hyperstack as S3 + AWS ≈ ₹105/h while up |
| **S4b** | **Real AWS first, training started from the AWS console** | Hyperstack A100, started by the retrain Lambda | as S4a | as S4a | as S4a | as S4a | as S4a |

Floci is an open-source AWS emulator that runs in a container on this machine: no AWS account, nothing billed. The
same Terraform files serve S2/S3 (on Floci) and S4a/S4b (on AWS); only `deploy/local/floci_override.tf`, applied to a
copy, points them at the emulator.

**S4a or S4b?** Both end in the same place: the run registered in MLflow and served by the GPU host, promoted from the
console. **S4a** suits a run trained before the AWS stack exists (AWS costs nothing while Hyperstack trains), and keeps
a laptop copy of every run (the only copy that survives `ops.py down --all`). **S4b** needs no laptop after
`ops.py up`: the console starts the VM, the VM uploads the run itself, and the reaper deletes the VM. AWS is up (and
billing) while it trains, unless you set `gpu_host_enabled = false` for that time.

```
S4a  this machine: hs.py pipeline ──► Hyperstack VM trains ──► laptop copy (training/outputs/<run>)
        └─► ops.py up ─► handover-env --write ─► hs.py handover <run> ─► S3 handover/<run>/ ─┐
S4b  ops.py up ─► console: Launch → Train on Hyperstack ─► retrain Lambda ─► Hyperstack VM   │
        trains, uploads with the upload-only key ─► S3 handover/<run>/ ───────────────────────┤
                                                                                              ▼
     registrar Lambda (S3 event): sha256 of every file ─► models/<run>/ ─► MLflow argus-fraud vN ─► e-mail
     console: Registry → Promote vN (a 2nd user approves on Approvals; candidate only)
        ─► MLflow alias "production" = vN ─► SSM active run ─► GPU host installs and serves it
     console: Live stream → Start traffic
```

**After the hand-over, everything is done in the console.** No command is needed once the run is in S3:

| What | Console | The same from the command line (optional) |
|---|---|---|
| See the registered run, its metrics, verdict and files | Registry → Registered models; Runs → the run | `ops.py status`; MLflow UI (Registry → Open MLflow) |
| Approve it for production | Registry → **Promote** on its version (a 2nd user approves on **Approvals**). Or set the `production` alias in the MLflow UI: the GPU host acts on it within 5 minutes | `ops.py serve <run>` |
| Switch back to an earlier run (rollback) | Scoring → Deployments → **Activate**, or Promote its version | `ops.py serve <earlier run>` |
| A hand-over the registrar did not register (its e-mail says why; a file that failed its sha256 must be handed over again first) | Registry → *Hand-overs waiting for the registrar* → **Register again** | `ops.py register <run>` |
| Retrain (S4b; also monthly/quarterly on a schedule) | Launch → **Train on Hyperstack** (profile, machine size, overrides, resume); *Delete VM* | `ops.py retrain start\|status\|stop` |
| Reload the dataset into the database | Dataset → Re-ingest | `ops.py dataset --force` |
| Thresholds, lists, rules | Rules & policy (two people) | admin API |
| Traffic | Live stream → Start / Stop | – |

What stays on the command line on purpose: creating and destroying the stack (`ops.py up` / `down`, or the CI
workflow with its reviewer), `ops.py secrets` (your `.env` → Secrets Manager; part of `up`), the first console user
(`ops.py user add`), and `ops.py audit`.

**Route S1: laptop only**
1. Keys: none ([K1](#k1-the-dataset-nothing-to-get): the dataset is in the repository). 2. [A](#a-the-machine): tools,
   code, `.env`.
3. [B](#b-build-and-start): build, start, dataset, tests. 4. [C1–C6](#c-laptop-smoke-test): train `smoke`, serve it,
scenarios, UI, stream. 5. [F3](#f3-this-machine): stop and clean.

**Route S2: + the AWS stack on Floci (both AWS flows rehearsed)**
1. Route S1, steps 1–4 (a `smoke` run served: the hand-over sends it).
2. [C7](#c7-rehearse-the-aws-stack-on-floci-no-aws-account): `.\argus.ps1 aws-local up --keep`: the stack, the
   dataset, **flow S4a** (the laptop run handed over, registered, pulled by the GPU host, the MLflow approval), the stream.
3. `.\argus.ps1 unserve`, then `.\argus.ps1 aws-local training`: **flow S4b** (the console's Train on Hyperstack →
   retrain Lambda → a stand-in Hyperstack VM on this GPU → upload → registrar → the console's Promote / Activate → the reaper).
4. `.\argus.ps1 aws-local destroy`, then `aws-local down`. 5. [C8](#c8-back-to-production-settings), then [F3](#f3-this-machine).

**Route S3: train on Hyperstack, serve here with Floci**
1. Keys: [K3](#k3-hyperstack-training-vms), [K4](#k4-ssh-key-pair)
   ([K2](#k2-hugging-face-token-optional) optional). 2. [A](#a-the-machine) and [B](#b-build-and-start).
3. Recommended: route S1 first (proves the code on this machine for free).
4. [D1–D5](#d-production-training-on-hyperstack): what is automated, settings, how keys travel, cost, keep this
   machine awake. 5. [D6](#d6-first-a-smoke-run-on-hyperstack): smoke run on Hyperstack.
6. [D7–D9](#d7-train): train `prod`, read the verdict, check no VM is left.
7. [D11](#d11-serve-the-trained-run-on-this-machine-with-the-aws-stack-on-floci-no-aws-account): serve it here, stream,
   rehearse the AWS stack on Floci. 8. [F2](#f2-hyperstack-stops-the-gpu-bill) and [F3](#f3-this-machine).

**Route S4a: train from this machine, then hand over to real AWS**
1. Keys: all of [part 0](#0-accounts-and-keys) (the AWS GPU quota can take days: request it first).
2. Route S3, steps 2–6: `hs.py pipeline --profile prod` trains on Hyperstack, downloads the laptop copy and deletes
   the VM (AWS need not be up).
3. [E1–E3](#e-aws-serve-and-stream): AWS login, `ops.py check` / `up`, console users.
4. [E4](#e4-hand-the-trained-run-over-to-aws): `ops.py handover-env --write`, `hs.py handover <run>` (the **last
   command**). 5. [E5](#e5-promote-the-candidate-from-the-console): console → Registry → **Promote**; a second user approves.
6. [E6](#e6-stream): console → Live stream. 7. [F1](#f1-aws-stops-the-aws-bill), [F2](#f2-hyperstack-stops-the-gpu-bill):
   destroy everything the same day.

(If the AWS stack is up before you train, run `ops.py handover-env --write` first: the VM then uploads the run itself
when it finishes, and step 4 is not needed. [D2](#d2-settings))

**Route S4b: AWS first, training from the AWS console**
1. Keys: all of [part 0](#0-accounts-and-keys); `HYPERSTACK_API_KEY` in `.env` (`ops.py up` copies it to Secrets Manager).
2. [A](#a-the-machine), then [E1–E3](#e-aws-serve-and-stream): `ops.py check` / `up` (the **last command**), console users.
3. [E7](#e7-training-from-the-aws-console-route-s4b): console → Launch → **Train on Hyperstack** (`prod`); follow it
   live on Runs. The VM uploads the run, the registrar registers it and e-mails you, the reaper deletes the VM.
4. [E5](#e5-promote-the-candidate-from-the-console): console → Registry → **Promote**; a second user approves.
5. [E6](#e6-stream): console → Live stream. 6. [F1](#f1-aws-stops-the-aws-bill), [F2](#f2-hyperstack-stops-the-gpu-bill).

**How to check that each scenario works**

| Check | S1 | S2 | S3 | S4a / S4b |
|---|---|---|---|---|
| Code tests (no account, AWS calls go to a throwaway Floci) | `.\argus.ps1 test` ([B6](#b6-run-the-tests)) | same | same | same, before deploying |
| API health | `curl.exe http://localhost:8080/v1/health` | same | same | `python deploy/ops.py status` (prints the active run and its health) |
| The CRD / LLD scenarios (worked example, fraud vs genuine, blocked device, two-person thresholds, allowlist, 400, 401, support lookup, change log; each restored afterwards) | `.\argus.ps1 scenarios` ([C4](#c4-run-the-scenarios)) | same | same | on the GPU host ([E5](#e5-promote-the-candidate-from-the-console)) |
| The UI | http://localhost:3000 | same | same | the console URL `ops.py up` printed (Cognito login) |
| The AWS stack | – | `.\argus.ps1 aws-local up --keep`, then `.\argus.ps1 unserve` and `aws-local training` (it ends with the checks; `verify` repeats them): every check PASS (stack, dataset, hand-over S4a, console training S4b, Promote, reaper, stream); `aws-local destroy`: every "gone" check PASS | same | `ops.py status`; after `down --all`: `ops.py audit` lists nothing |
| Nothing left behind | `docker ps -a` empty after `.\argus.ps1 down` | same, after `aws-local destroy` and `aws-local down` (`aws-local up` without `--keep` removes its emulator itself) | + `hs.py list`: no VM | + `ops.py audit` and `hs.py list` empty |

## The two UIs, and what each button does

The same UI (the `frontend` and `platform` images) runs in two places:

| | **Local UI**: `.\argus.ps1 up`, http://localhost:3000 | **AWS console**: deployed by Terraform on ECS (scenarios S4a / S4b) |
|---|---|---|
| Who it is for | the **operator** (you): build, train, deploy, destroy | the **client's users** (groups analyst, approver, support, mlops): score, review, approve, watch |
| Login | none (bound to this machine) | Cognito, password + MFA, only from `allowed_cidrs` |
| Pages | every page, including **Operations**, **Settings**, **AWS deployment** | the same minus those three: an application cannot create the infrastructure it runs on, and must not be able to destroy it |

**What the local UI's buttons run** (the same commands as the command line: `deploy/ops_actions.json`):

| Page → button | Runs | Where it runs | Needs |
|---|---|---|---|
| Launch, Runs, Scoring, Rules & policy, Approvals, Live stream | the platform API | the local containers | `.\argus.ps1 up` |
| Operations → serve / stop serving, scenarios, load test, stream, build, dataset sync, report | `argus.ps1 …` | this machine | the **operations agent**: `.\argus.ps1 agent start` |
| Operations → Train on Hyperstack (whole run: profile, machine size, overrides, resume), VM status / check / download / upload / delete / hand-over | `python deploy/hyperstack/hs.py …` | this machine (the VM at Hyperstack) | the agent, `HYPERSTACK_API_KEY`; **this machine on and awake for the whole run** (D5). A VM left running from this machine shows as a warning at the top of Operations. This is route S3 / S4a; route S4b starts training from the AWS console instead (E7) |
| Operations → Rehearse the AWS stack locally (up / training / verify / dataset / destroy / down), clean | `argus.ps1 aws-local …`, `argus.ps1 clean` | this machine (Floci) | the agent (C7) |
| Operations → AWS status, serve a run on AWS, training secrets, dataset to AWS, hand-over key into `.env` | `python deploy/ops.py …` | this machine, with your AWS login | the agent; the AWS CLI signed in (K5). Optional: once the stack is up, the AWS console does serving (Registry → Promote, E5) and training (E7) itself |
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

Parts B–D and the AWS commands of part E can also be done from the local UI (Launch, Scoring, Operations, Settings).
The command line and the local UI run the same commands (`deploy/ops_actions.json`). Once the AWS stack is up, the
**AWS console** takes over: Registry, Scoring, Launch, Runs, Dataset and Live stream there need no command (see "After
the hand-over, everything is done in the console" above).

---

## 0. Accounts and keys

Get these before you start. Each key goes in `.env` (part A3), except the AWS login, which stays in the AWS CLI.
**Never paste a key into a chat, a ticket, a commit or a screenshot.**

Which ones your route needs: S1 and S2 none; S3 K3 and K4 (K2 optional); S4a and S4b K3, K4 and K5 (K2, K6, K7
optional). For AWS the only key `.env` must hold is `HYPERSTACK_API_KEY`: `ops.py up` copies it (with `HF_TOKEN` when
set, and your public SSH key) into Secrets Manager, and Terraform generates every other secret of the stack (E2).

| # | What | Needed for | Goes into |
|---|---|---|---|
| K1 | nothing: the ARGUS dataset is in this repository (`argus_sample_data/`) | everything (training data) | nothing |
| K2 | Hugging Face token (optional: no model is gated) | faster, unthrottled model downloads | `.env`: `HF_TOKEN` |
| K3 | Hyperstack account, billing and API key | training on Hyperstack, from this machine (D) or from the AWS console (E7) | `.env`: `HYPERSTACK_API_KEY` (route S4b: `ops.py up` copies it to Secrets Manager) |
| K4 | An SSH key pair | the Hyperstack VM (D); its public half is also the key pair of VMs the AWS console starts (E7) | `~/.ssh/id_ed25519` (or `.env`: `HYPERSTACK_SSH_KEY`) |
| K5 | AWS account, an admin login for the CLI, the GPU quota | serving on AWS (E) | the AWS CLI profile (never `.env`) |
| K6 | GitHub: the `gh` login (optional) or a fine-grained token (UI deploys) | CI deploys, the UI's AWS page | `gh auth login`; `.env`: `ARGUS_GITHUB_TOKEN` |
| K7 | An e-mail address for alarms and the weekly report (optional) | E | `.env`: `TF_VAR_alert_email` |

The scoring tokens and the Redis password are **not** in this list: they are generated for you, on this machine by
`argus.ps1` (A4), on AWS by Terraform (E2).

### K1. The dataset (nothing to get)

The ARGUS dataset is part of this repository: [argus_sample_data/](argus_sample_data/README.md) (tables, training
files, the corpus, their manifest with checksums and row counts). No account or key is needed:

- **This machine and Hyperstack VMs it starts:** training reads the folder (`.\argus.ps1 sync` prepares
  `training/data` from it; `hs.py` pushes it to the VM with the code).
- **AWS:** every `ops.py up` / `deploy` checks it and puts it into the stack's private data bucket
  (`argus_sample_data/ingest.py`); training VMs started from the console, the GPU host and the console read it there.

Check it at any time, offline: `python argus_sample_data/ingest.py check` (checksums, row counts, data-quality
rules).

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
   (`n3-A100x1`) is priced per hour but billed by the minute, from creation to deletion; the production run takes
   about 6–8 h (an estimate; [D4](#d4-cost) has the costs).
3. **API key:** in the console, **API Keys** (under *Manage*, bottom left) → **Generate New API Key** → name it (for
   example `argus`) → copy the value **now**: it is shown only once.
4. Put it in `.env` as `HYPERSTACK_API_KEY`.

Nothing else is set up by hand: `hs.py` creates the environment (`argus`), registers your SSH public key as the key
pair (`argus-operator`) and opens SSH to this machine's public IP only. On route S4b the retrain Lambda does the same
from AWS (environment and key pair; its VMs accept no SSH). Keys do not expire; delete the old one in the console when
you rotate it (on AWS, then run `python deploy/ops.py secrets` so Secrets Manager gets the new one).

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
   is the first of `g6.xlarge`, `g5.xlarge`, `g6e.xlarge` that AWS has in stock (4 vCPUs each). The quota lets you
   launch one; it does not mean one is in stock: see E2, *What to expect*.
   - Console → **Service Quotas** → region **Mumbai** → **AWS services → Amazon Elastic Compute Cloud (Amazon EC2)** →
     **Running On-Demand G and VT instances** → **Request increase at account level** → **4** (or more).
   - Or: `aws service-quotas request-service-quota-increase --service-code ec2 --quota-code L-DB2E81BA --desired-value 4 --region ap-south-1`
   - With `TF_VAR_gpu_spot=true` (a cheaper spot GPU host) the quota is **All G and VT Spot Instance Requests**
     (`L-3819A6DF`) instead.
   - `python deploy/ops.py check` (E2) reads the quota and tells you if it is still too low.
5. **Cost:** see [deploy/README.md, section 2](deploy/README.md#2-cost). Set a budget alert in **Billing → Budgets**.

### K6. GitHub (optional)

- **`gh` login** (lets `ops.py up` set up CI deploys of `main`): after A1, `gh auth login` → GitHub.com → HTTPS →
  log in with a web browser. `up` creates two GitHub environments, both limited to `main`: `production-plan` (builds
  the images and saves the plan) and `production` (applies it), with you as the required reviewer of `production`.
  A push to `main` therefore stops after the plan until you open the run and press **Review deployments → Approve**.
  Required reviewers need a public repository or a paid GitHub plan. On a private repository with a free plan, set
  `GITHUB_REQUIRE_REVIEW=false` in `.env` before `up` (GitHub would refuse the reviewer); the apply then follows at once.
  The environments and the repository variables CI reads (`AWS_ROLE_ARN`, `AWS_REGION`, `PROJECT`, `ENVIRONMENT`,
  `ALLOWED_CIDRS`, `TF_VARS`) are Terraform resources of the bootstrap stack (provider `integrations/github`), so
  `down --all` deletes them too. Terraform uses your `gh` login for that run only; no GitHub token is stored. Keep
  `gh` logged in for every `up`, `bootstrap` and `down --all` after that: without it `ops.py` stops and asks for
  `gh auth login`, rather than letting Terraform delete the settings. Variables that an older `ops.py` created with
  `gh` are imported into the state automatically on the first run.
- **The UI's AWS deployment page** (deploy / destroy from the console) runs the repository's GitHub workflows with a
  **fine-grained token**: GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens →
  Generate new token** → *Repository access: Only select repositories* → this repository → *Repository permissions*:
  **Actions: Read and write**, **Secrets: Read and write**, **Variables: Read and write** (Metadata: read is added
  automatically). Set an expiry. Put it in `.env` as `ARGUS_GITHUB_TOKEN` (and `ARGUS_GITHUB_REPO=owner/repo` if the
  git remote is not the repository).

### K7. Alert e-mail (optional)

`TF_VAR_alert_email=you@example.com` in `.env`. After `ops.py up`, AWS sends a **subscription confirmation** e-mail:
click **Confirm subscription**, otherwise no alarm, weekly report, "run registered" notice from the registrar or
training notice (started, failed, VM deleted) reaches you. Without an e-mail the console still shows all of them
(Registry, Runs).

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
| `HF_TOKEN` | K2 | optional (copied to AWS too when set) |
| `HYPERSTACK_API_KEY` | K3 | Hyperstack training: routes S3 and S4a (part D), and S4b (`ops.py up` copies it to AWS Secrets Manager for the console's training, E7) |
| `ARGUS_GITHUB_TOKEN` | K6 | the UI's AWS deployment page only |
| `TF_VAR_alert_email` | K7 | optional |

Every other setting has a working default; `.env.example` explains each one, and the UI's **Settings** page edits the
same file. Some lines are written for you: `RUN_NAME` by `.\argus.ps1 serve` (the run this machine serves),
`SCORING_CONFIG` by the Settings page (C2), and `ARGUS_MODEL_BUCKET` / `ARGUS_HANDOVER_KEY_*` by
`ops.py handover-env --write` (route S4a, E4).

Leave the scoring tokens and the Redis password empty: they are generated (A4).

**`.env` and AWS.** Of this file, AWS receives only what `ops.py secrets` (part of `ops.py up`) copies:
`HYPERSTACK_API_KEY`, `HF_TOKEN` and `PIP_INDEX_URL` when set. The scoring tokens, the stream control key, the Redis
and MLflow database passwords of the AWS stack are generated by Terraform into Secrets Manager (`<name>/app`, E2);
the copies in `.env` serve this machine only. `RUN_NAME` and `SCORING_CONFIG` are local-serving settings too: on AWS
the live run is the SSM active-run parameter (set by the console's Promote / Activate, E5), and the API always runs the
production setup.

`.env` is git-ignored. **Never commit it and never paste its values anywhere.**

### A4. Secrets that are generated for you

`.\argus.ps1 up`, `serve`, `stream`, `apply`, `scenarios` and `loadtest` generate these when they are missing (Linux:
see part G):

| Key | Used by |
|---|---|
| `ARGUS_SCORING_TOKEN` | the stream and the platform calling `POST /v1/fraud/score` |
| `ARGUS_SCORING_ADMIN_TOKEN` | the admin API (thresholds, lists, models) |
| `REDIS_PASSWORD` | the live feature store |

Both scoring tokens must be at least 16 characters and different. The Settings page can rotate them; it never shows
the values. These are this machine's secrets only: the AWS stack has its own, generated by Terraform (E2).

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

### B3. Prepare the dataset

```powershell
.\argus.ps1 sync
```

This prepares `training/data/` from `argus_sample_data/` in this repository: the training files (checked against the
manifest's checksums) and the table snapshots training reads. No network; later runs copy only changes. A training
run also does it by itself when nothing is prepared yet.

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

This rehearses both AWS flows of the scenarios (S4a: a run handed over from this machine; S4b: training started from
the AWS console) on the **real** Terraform stack, applied to Floci. No AWS account, Hyperstack is never called,
nothing is billed. Before you start: the images are built (B1, including the stream image) and the smoke run is
served (C3).

**Step 1: the stack and flow S4a** (about 10 minutes)

```powershell
.\argus.ps1 aws-local up --keep   # or: python deploy/local/rehearse.py up --keep
                                  # UI: Operations -> Rehearse the AWS stack locally, tick keep
```

What it does, in order:

1. Creates every resource of the AWS stack on the emulator (a second `terraform plan` must change nothing).
2. Puts the dataset into the data bucket and loads it into Floci's RDS (a real PostgreSQL) with the dataset Lambda,
   as `ops.py up` does; a second ingest adds nothing, a re-ingest reloads every table. The local UI's Dataset page then
   shows that report (`floci`).
3. **The hand-over (S4a):** the run this machine serves (`RUN_NAME`; another with `--handover-run <run>`) goes up with
   `hs.py handover` and the upload-only key; the upload's S3 event starts the registrar Lambda (sha256 of every file,
   copy to `models/<run>/`, registration in MLflow, which runs from its ECS task definition); the GPU host's model sync
   (`refresh.sh`) pulls it and the API's bundle check passes; then the MLflow approval: the `production` alias on its
   version and `refresh.sh`'s `promote()`. A `smoke` run is a `test` run, so the activation rule and `promote()`
   **refuse** it, and that refusal is what the check expects: only a `candidate` may go live.
4. Runs the stream task from its task definition with real traffic against your served API: Kinesis (with the shard
   count or ON_DEMAND mode you set, README 16b), Firehose, the decisions stream, the BLOCK alert on SNS, CloudWatch
   metrics and alarms, the per-shard view the Live stream page draws.
5. Prints PASS / FAIL for every check and `N of M checks passed`. **No check may say FAIL.** The checks of flow S4b
   say `n/a` ("not run (rehearse.py training runs it)") until step 2 has run; every other check says PASS.

**Step 2: flow S4b, training from the console** (about 1–2 hours; needs the GPU)

```powershell
.\argus.ps1 unserve               # the training needs the GPU the served API holds
.\argus.ps1 aws-local training    # UI: the same action, command "training"
```

It starts the console task as ECS would (open http://127.0.0.1:8015 to use it like the AWS console; no login on the
emulator) and presses its **Train on Hyperstack** (profile `smoke`, run `aws_smoke`). The retrain Lambda calls a
stand-in for Hyperstack's API (`deploy/local/hyperstack_standin.py`), which "creates" the VM as a container on this
GPU (`deploy/local/vm/Dockerfile`) that runs the Lambda's cloud-init unchanged: setup, training, the progress upload,
then the upload of the bundle with the upload-only key. The registrar registers it, the console's Registry lists it,
the console's **Promote** and **Activate** refuse both test runs (neither the SSM active run nor the `production`
alias moves), and the reaper deletes the VM and its `.env`. It ends with the same check table, now with every check
PASS.

**Step 3: destroy and remove**

```powershell
.\argus.ps1 aws-local destroy     # as `ops.py down` does it, then checks that nothing of the stack is left
.\argus.ps1 aws-local down        # removes the emulator and everything it started
```

`destroy` empties the Object Lock audit bucket with the GOVERNANCE bypass (one archived decision is written first),
runs `terraform destroy` (`Destroy complete!`), and checks that the state is empty and no service lists anything of
the stack: every check PASS. `.\argus.ps1 aws-local verify` runs the checks of a kept stack again at any time, and
`.\argus.ps1 aws-local dataset [--force]` loads the dataset into it again.

**Only S4a, in one go:** `.\argus.ps1 aws-local up` without `--keep` does step 1, then destroys the stack and removes
the emulator by itself, ending with `Rehearsal PASSED: checks passed, terraform destroy left nothing, emulator
removed.`

Every run comes with Floci's web console, where you browse the emulated AWS like the AWS console: S3 buckets,
Kinesis streams, Lambda functions, CloudWatch logs, metrics and alarms, Secrets Manager, SNS, ECS and so on. Open
http://127.0.0.1:4566/_floci/ui while the emulator runs (with `--keep` it stays up:
`.\argus.ps1 aws-local up --keep`). The console starts on the first visit (the first time, its image downloads in
about 2 minutes) and the page moves on to http://127.0.0.1:4500. It runs as one more container, reachable from this
machine only; `.\argus.ps1 aws-local down` removes it with the emulator, and `.\argus.ps1 clean` removes its image.
To leave it out: `--no-ui` (in Operations: tick *no web console*).
What an emulator cannot show (IAM enforcement, the load balancer, Cognito, the GPU host's own EC2 instance and vLLM on
an L4, a real Hyperstack VM, quotas) is listed in
[deploy/README.md, sections 8 and 9](deploy/README.md#8-rehearse-the-aws-stack-locally-no-account).

The stream task gets the local API's time budget (the test profile allows a laptop GPU up to 6 s; on AWS the task
keeps production's 300 ms). The "Fraud Model API reached" line shows how many payments the model scored.

After `--keep`, or if a run was interrupted, the emulator stays until you remove it, with every container, volume and
network it started:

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

Remove `SCORING_CONFIG` from `.env` (or set it back to `configs/prod.yaml` on the Settings page) before you
serve a production run.

---

## D. Production training on Hyperstack

The production run `argus_prod` trains on one GPU VM at Hyperstack: an **A100 80 GB** by default, else the next machine of `HYPERSTACK_FLAVOR` in stock (H100 80 GB, L40 48 GB). `hs.py` creates the VM through the
Hyperstack API, trains, downloads a copy of the run to `training/outputs/` on this machine, and deletes the VM. No
AWS account is needed for any of it, and the AWS stack need not be up. This part is routes S3 and S4a; on route S4b
the AWS console starts the training instead ([E7](#e7-training-from-the-aws-console-route-s4b)) and this part is
skipped.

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

These `HYPERSTACK_*` settings are for `hs.py` on this machine. VMs the AWS console starts (route S4b) take the region,
image and machine sizes from the Terraform variable `hyperstack` instead (`deploy/terraform/variables.tf`; set it in
`environments/prod.tfvars` to change it).

Check the key and the image before you spend money:

```powershell
python deploy/hyperstack/hs.py list            # the API key works: lists ARGUS VMs (none yet)
python deploy/hyperstack/hs.py list --images   # the image is offered in your region
```

If the AWS stack is already up (part E), run `python deploy/ops.py handover-env --write` first. The VM then also
uploads the finished run straight to AWS, the registrar registers it, and E4 is not needed (route S4a). Without it (the
default), the run is only downloaded to this machine, and you hand it over later (E4). Either way AWS does not need to
be up while Hyperstack trains.

**Which GPU:** the pilot fine-tunes two 7B models (Qwen2.5-7B, Mistral-7B) with LoRA in bf16, and the 7B teacher is
then trained through CPT, SFT and DPO: about 15 GB of weights plus training memory, so the GPU needs 48 GB or more.
`prod.yaml` says `gpu: auto`: on the VM the run reads its GPU memory and takes the per-device batch sizes of
`training/configs/gpu/80gb.yaml` (A100 / H100) or `48gb.yaml` (L40, L40S, RTX A6000); gradient accumulation keeps the
batch each optimizer step sees the same on every GPU, so no batch size is set by hand. `HYPERSTACK_FLAVOR` (default
`n3-A100x1,n3-H100x1,n3-L40x1`) lists machines in order of preference: the first in stock is created. 16–24 GB cards
do not fit the 7B teacher (the run stops before training: add a `gpu/<N>gb.yaml` to support one).

### D3. How the code, the keys and the data reach the VM

| What | How | Where it ends up |
|---|---|---|
| **Code and dataset** | `hs.py push` packs `docker-compose.yml`, `training/`, `deploy/common.sh`, `deploy/hyperstack/` and the dataset `argus_sample_data/data` into a compressed archive in memory and streams it through the SSH connection. Never your prepared `training/data`, outputs, `.env` or caches | `~/argus_solution` on the VM |
| **Training settings** | only `HF_TOKEN`, `PIP_INDEX_URL` and the hand-over settings (`ARGUS_MODEL_BUCKET`, `ARGUS_HANDOVER_KEY_*`, `AWS_REGION`), those set, are read from your `.env` and sent through the SSH connection's input, **never as a command-line argument** (no process list or shell history shows them). Never printed | the VM's `~/argus_solution/.env`, readable by its owner only (`chmod 600`) |
| **Your public SSH key** | uploaded once as the key pair `argus-operator`; Hyperstack installs it on each new VM | the VM's `~ubuntu/.ssh/authorized_keys` |
| **Dataset** | with the code (above); `setup_vm.sh` prepares `training/data` from it. A VM the AWS console starts downloads the dataset archive from the data bucket through a presigned URL instead | the VM's disk |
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
training/outputs/argus_prod` → the VM deleted.

Follow it from a second window with `python deploy/hyperstack/hs.py logs`, or open a shell on the VM with
`python deploy/hyperstack/hs.py ssh` (more in D7a).

The VM is deleted on every exit, except when a finished run exists only on the VM. Then the pipeline keeps the VM and
says so: run `python deploy/hyperstack/hs.py download argus_prod`, then `python deploy/hyperstack/hs.py delete`.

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
creates it, `argus-train-<run>` when the AWS retrain Lambda does; `_` written as `-`), the run folder
(`training/outputs/<run>/` on the VM and here), the MLflow run, the S3 prefixes (`handover/<run>/`, then
`models/<run>/`), the MLflow model version's `run` tag and the served model (`RUN_NAME` on this machine; the SSM
active-run parameter on AWS). By default it is the profile's
(`argus_prod` for prod, `smoke` for smoke); choose your own with `--run-name`:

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
.\argus.ps1 report argus_prod
```

Open **Runs** → `argus_prod`. Look at:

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
python deploy/hyperstack/hs.py download argus_prod  # when it finished: the laptop copy (D7a: --replace)
python deploy/hyperstack/hs.py delete                    # always last
```

If training is still going, follow `logs` until it prints `finished with exit code 0`, then download and delete. Do
not run `train` again: that would start a second run on the same VM.

### D10a. If the run failed half way: resume it

A failed run keeps its finished stages: the pipeline downloads them to `training/outputs/<run>`, and the VM also
uploads them to the hand-over (`handover/<run>/partial.tar`) when it is set. Fix the cause, then:

```powershell
python deploy/hyperstack/hs.py pipeline --profile prod --run-name argus_prod --resume
```

A new VM gets this machine's copy and the ladder starts at the first unfinished stage (Operations: tick *Resume*).
From the AWS console: Launch → *Runs to resume* (E7). On this machine's GPU: the run page → **Resume**.

### D11. Serve the trained run on this machine, with the AWS stack on Floci (no AWS account)

After D8 shows a candidate:

```powershell
.\argus.ps1 up                          # the UI (http://localhost:3000), platform API, MLflow
.\argus.ps1 serve argus_prod       # Redis, the FP8 scorer, the Fraud Model API, the AWQ explainer on this GPU
curl.exe http://localhost:8080/v1/health
.\argus.ps1 scenarios                   # every CRD / LLD scenario
.\argus.ps1 stream                      # the Live stream page
.\argus.ps1 aws-local up                # the real Terraform on Floci, the hand-over, the stream task; then destroy (C7)
.\argus.ps1 stream stop                 # when you are done
.\argus.ps1 unserve
```

Leave `SCORING_CONFIG` unset (or `configs/prod.yaml`): the production setup, which activates candidates only.

Here the rehearsal's hand-over sends `argus_prod` (the run this machine serves). A candidate passes the
activation rule, and the MLflow approval makes it the emulated stack's active run: this is flow S4a with a real
production run. To rehearse flow S4b as well, use `aws-local up --keep`, then `unserve` and `aws-local training`
(C7, steps 2 and 3; its training is the `smoke` profile on this GPU).

| Piece | On real AWS (part E) | Here |
|---|---|---|
| Scoring API, vLLM scorer and explainer, Redis | the EC2 GPU host (g6.xlarge L4, or g5 / g6e) | `docker compose` on this machine's GPU |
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
python deploy/hyperstack/hs.py download argus_prod
python deploy/hyperstack/hs.py delete
```

`hs.py status` shows the VM this machine created; `hs.py list` shows every ARGUS VM. **Always end with `delete`:** the
VM bills by the minute until it is deleted.

---

## E. AWS: serve and stream

Everything runs in ap-south-1: the GPU host (scoring, vLLM scorer and explainer, Redis), the console behind ALB +
Cognito, MLflow, Kinesis and the stream, the audit archive and the alarms. Details:
[deploy/README.md](deploy/README.md).

| Route | Steps, in order | Last command on this machine |
|---|---|---|
| **S4a** (run trained from this machine, part D) | E1 → E2 → E3 → **E4** (hand-over) → E5 (Promote) → E6 (stream) | `hs.py handover <run>` (E4), or none when the VM uploaded the run itself (D2) |
| **S4b** (training from the AWS console) | E1 → E2 → E3 → **E7** (Train on Hyperstack) → E5 (Promote) → E6 (stream) | `ops.py up` (E2) and `ops.py user add` (E3) |

Everything after the last command is done in the console. Destroy with F1 (and F2) the same day.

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
3. Required in `.env` for route S4b only: `HYPERSTACK_API_KEY` (K3); `ops.py up` copies it to Secrets Manager. No
   other key is needed for AWS: the stack generates its own tokens and passwords (E2). Optional settings in `.env`:

| Key | Purpose |
|---|---|
| `TF_VAR_alert_email` | alarms, the weekly report, the registrar's and the training notices by e-mail (confirm the SNS mail, K7) |
| `TF_VAR_allowed_cidrs` | who may open the console (default: this machine's public IP) |
| `TF_VAR_audit_lock_mode`, `TF_VAR_audit_lock_days` | real production: `COMPLIANCE` and `1827`. The default (`GOVERNANCE`, 1 day) keeps a test stack destroyable |

4. Optional: `gh auth login` ([K6](#k6-github-optional)), so `up` also wires GitHub Actions (CI deploys of `main`).

### E2. Check, then bring it up

```powershell
python deploy/ops.py check     # read-only: tools, identity, settings, name clashes, quotas
python deploy/ops.py up        # check -> bootstrap -> registries + images -> terraform plan -> apply that plan
                               # -> code + dataset to S3 -> the dataset into the database -> secrets -> URLs
```

The stack's values are in `deploy/terraform/environments/prod.tfvars` (in git); a `TF_VAR_<name>` in `.env` overrides
one of them for your machine. The Terraform state is kept in S3 (bucket `argus-tfstate-<account>-ap-south-1`, created
by the bootstrap), never on this machine, so another machine (or CI) continues from the same state. Later changes:
`python deploy/ops.py deploy`, or `ops.py plan`, read what it will change, then `ops.py apply`
([deploy/terraform/README.md](deploy/terraform/README.md)).

(Or `.\argus.ps1 aws check` and `.\argus.ps1 aws up`.) Fix anything `check` reports before `up`. `up` prints the
console URL at the end; the GPU host keeps building its images for some minutes after that. Until a run is promoted
(E5) the GPU host has no active run (`ops.py status` shows none): promote one before you start the stream (E6).

**What to expect (first deployments hit these):**

- **The GPU can be out of stock.** The quota (K5) allows one GPU host; AWS may still have none of the three types in
  either zone. `up` then asks again every 30 s for up to `ARGUS_GPU_WAIT_MIN` minutes (default 60), printing each
  attempt, and builds the rest of the stack once it has one. Mumbai often had no g6 for hours; a g5.xlarge came first.
  If the wait runs out, run `up` again later: only the GPU host is asked for again.
- **Windows: `docker login` to ECR fails with `error storing credentials ... The stub received bad data`.** The ECR
  login token is too long for the Windows Credential Manager when you sign in through an assumed role or SSO (an
  access-key login usually works). Give Docker a config of its own for this one command, in the **same** PowerShell
  window (your own `~/.docker` is not changed):
  ```powershell
  $d = "$env:TEMP\argus-docker"; Copy-Item -Recurse "$env:USERPROFILE\.docker" $d -Force
  $c = Get-Content "$d\config.json" -Raw | ConvertFrom-Json
  $c | Add-Member -Force -NotePropertyName credHelpers -NotePropertyValue @{ "<account id>.dkr.ecr.ap-south-1.amazonaws.com" = "" }
  $c | ConvertTo-Json -Depth 10 | Set-Content -Encoding ascii "$d\config.json"
  $env:DOCKER_CONFIG = $d; python deploy/ops.py up; Remove-Item Env:DOCKER_CONFIG
  Remove-Item -Recurse -Force $d      # it holds the ECR token (valid 12 h)
  ```
  An empty `credHelpers` entry keeps that registry's login in the file instead of the Credential Manager.
  `docker logout` does not help, and neither does removing `credsStore`: Docker adds it back at login.
- **A later `up` while the GPU host serves: read the plan first.** `up` applies its plan straight away. A change to the
  GPU host's user data, launch template, `gpu_instance_types` order or `gpu_serving` **replaces** the host, and the
  replacement may find no GPU in stock (above). On a running stack use plan → check → apply instead:
  ```powershell
  python deploy/ops.py plan
  terraform -chdir=deploy/terraform show -no-color deploy/terraform/tfplan | Select-String "module.gpu_host"   # must print nothing
  python deploy/ops.py apply
  ```
  A normal code change rebuilds the 4 images, rolls the 3 ECS services and updates the Lambdas; the GPU host only
  rebuilds its images from the new code (scoring restarts for a few minutes; same machine, same model).

**The dataset.** `up` (and every `deploy`) ingests the dataset in two steps, both printed as they run:

1. `argus_sample_data/ingest.py` checks the files against the manifest and uploads them to the data bucket
   (`dataset/<version>/`, the archive, then `dataset/current.json`), then verifies S3.
2. The **dataset Lambda** loads them into the database `argus_data` on the stack's RDS instance (the one MLflow uses)
   and prints the report: rows per table against the manifest and the data-quality checks, ending with
   `argus-4f2d39e4323dd482 v1.0.0: the database matches the dataset` (the dataset id and version of its manifest).

The first load takes about a minute; later deploys add nothing (rows already there are kept). By hand:

```powershell
python deploy/ops.py dataset            # upload (only what changed), then ingest; a new dataset version reloads
python deploy/ops.py dataset --force    # re-ingest: drop the 14 tables and load them again
python deploy/ops.py dataset --report   # only the report
```

In the console: **Dataset** page → the database card shows the same report and the ingest log; a user in the `mlops`
group can **Ingest** or **Re-ingest** (a reason is required and recorded in the change log). The ingest in full:
[argus_sample_data/README.md](argus_sample_data/README.md).

**What goes to AWS Secrets Manager** (both secrets are encrypted with the stack's own KMS key and deleted at once by
`ops.py down`):

| Secret | Key-value pairs | From |
|---|---|---|
| `argus-prod/training` | `HF_TOKEN`, `HYPERSTACK_API_KEY`, `PIP_INDEX_URL` (those set) | **copied from your `.env`** by `ops.py secrets` (part of `up`), for retraining from AWS (E7) |
| | `ARGUS_HANDOVER_KEY_ID`, `ARGUS_HANDOVER_KEY_SECRET` | the upload-only S3 key Terraform creates; `ops.py secrets` writes it here (training VMs started from AWS upload with it) |
| | `HYPERSTACK_SSH_PUBLIC_KEY` | your **public** SSH key (never the private one) |
| `argus-prod/app` | `ARGUS_SCORING_TOKEN`, `ARGUS_SCORING_ADMIN_TOKEN`, `ARGUS_STREAM_CONTROL_KEY`, `REDIS_PASSWORD`, `MLFLOW_DB_PASSWORD` | **generated by Terraform**: your local tokens are not copied |

(`argus-prod` is the stack's name: project `argus`, environment `prod`.) Nothing else of `.env` leaves this machine.
The values are written to a temporary file for the AWS CLI (never a command-line argument) and never printed:
`ops.py` reports only the number of keys and which required ones are missing (`missing: HYPERSTACK_API_KEY` means
the console cannot start training, E7, until you add it to `.env` and run `python deploy/ops.py secrets`).

### E3. Add users

```powershell
python deploy/ops.py user add <your e-mail> mlops approver
python deploy/ops.py user add <a colleague's e-mail> approver
python deploy/ops.py user list
```

Groups: `analyst`, `approver`, `support`, `mlops`. Each user gets a temporary password by e-mail; the first sign-in
sets a password and an authenticator app (MFA). Signing in the first time:

1. Open the `console_url` from `up` (or `ops.py status`). The browser warns that the connection is not private: the
   load balancer has a self-signed certificate (no domain of yours is needed). Continue to the site (*Advanced* →
   *Proceed*).
2. Every page, MLflow (`/mlflow`) and the stream's docs (`/live/docs`) go through the same Cognito sign-in page. The
   user name is the e-mail you added; the password is the temporary one from the e-mail (from
   `no-reply@verificationemail.com`: check spam). Then set your own password and scan the QR code with an
   authenticator app.
3. The top bar shows your e-mail and groups. Approvals and the change log are kept in S3 (`console-state/` in the
   model bucket), so they survive a console restart and every `deploy`.

A change that needs two people is approved by a **different** user on the **Approvals** page, so create at least two
users: one in `mlops` (Launch → Train on Hyperstack, Promote, Activate, Dataset need it) and a second in `approver` or
`mlops` (accepts the promotion, E5).

### E4. Hand the trained run over to AWS

Route S4a only (route S4b's VM uploads the run itself: go to E7). If the run was trained before the stack existed,
send the laptop copy; these are the last commands of the route:

```powershell
python deploy/ops.py handover-env --write                  # the bucket and the upload-only key into .env
python deploy/hyperstack/hs.py handover argus_prod     # laptop copy -> S3 hand-over
```

(Local UI: Operations → *Hand-over key into .env*, then *Hand a laptop copy over to AWS*.) No Hyperstack VM is
needed for this: it sends the copy in `training/outputs/argus_prod`. A failed upload (a dropped connection) is
tried again by itself, up to 3 times, sending only what is missing; if it still fails, run the same `hs.py handover`
command again to resume. `bundle.json` always goes last, after every other file, so the registrar never sees half a run.

The registrar Lambda checks every sha256, copies the run to `models/argus_prod/`, registers it in MLflow and
e-mails you. If that fails, console → Registry → *Register again* (or `python deploy/ops.py register argus_prod`)
runs it again. From here on everything is done in the console.

### E5. Promote the candidate from the console

The registrar's e-mail says the run is registered. In the console:

1. **Registry** → Registered models → `argus-fraud`: the run's version, its status (`candidate`, `rejected`,
   `unverified` or `test`) and, once promoted, the `production` badge. **Runs** → the run: its stages, metrics and
   holdout verdict.
2. **Promote** on that version, with a reason. In production a second signed-in user (group `approver` or `mlops`)
   accepts it on **Approvals**; then it runs.
3. The console checks the run is a `candidate`, records it as the GPU host's active run (SSM), tells the host to
   install it, and sets MLflow's `production` alias on the version. A run that is not a candidate is refused (409) and
   nothing changes.

Other ways to the same result: **Scoring** → Deployments → **Activate** (also moves the alias); the `production` alias
set on the version in the MLflow UI (Registry → Open MLflow): the GPU host's `refresh.sh` acts on it within 5 minutes,
only for a candidate, and tags the version `promotion: active since ...` or `refused: ...`; or, from the command line
(optional), `python deploy/ops.py serve argus_prod` (the same candidate check and SSM active run, then waits for
the host's health; it does not move the MLflow alias).

What you see once it is live: Registry shows the version with `candidate` and `production`; a `test` version (a
`smoke` run) has **Promote** greyed out. The System page lists the services of the GPU host: with a **HYBRID** run (the
week-8 gate chose XGBoost as the scorer: the run's report says so) the vLLM *scorer* is **down by design** and the
XGBoost scorer runs inside the API; the *explainer* (vLLM) is up. Health then reads
`{"status":"ok","scorer":"ok","explainer":"ok"}`. MLflow (Model training → Model registry) holds the registered model
and its versions (tags `run`, `status`); the stages, metrics and loss charts of a run are on the console's **Runs**
page, not in MLflow.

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
  python -m argus_api.scenarios --config configs/prod.yaml --url http://localhost:8080
exit
```

The same scenarios as C4, with the same expected outcomes; every change they make is restored. From the console you
can also try transactions by hand: **Scoring** → send a sample.

### E6. Stream

Console → **Live stream** → **Start traffic**. The page animates every transaction through the pipeline: its Kinesis
shard, the stream scorer, the API's steps, the decision, the decisions stream and the audit (click one to trace it).
Decisions go to Kinesis, Firehose archives them to the audit bucket, and BLOCK actions go to SNS. For a festive peak,
raise `TF_VAR_kinesis_shards` (or set `TF_VAR_kinesis_mode=ON_DEMAND`) and `ops.py deploy` (README, section 16b).
The drift job runs daily on the GPU host at 00:30 UTC (06:00 IST).

### E7. Training from the AWS console (route S4b)

Nothing to run on this machine: the console starts the VM. Sign in as a user of group `mlops` (E3). Console →
**Launch** → **Train on Hyperstack**: profile (`prod`; `smoke` for a cheap first check, its run is a `test` run and
never goes live), a run name, machine size, overrides, resume; a reason. One training VM at a time. *Delete VM*
stops one (it asks first). The stack is up and billing while it trains (6–8 h for `prod`); the GPU host is not needed
until you promote, so you may deploy with `TF_VAR_gpu_host_enabled=false` for that time and back to `true` afterwards
([E](#e-aws-serve-and-stream), cost). Then:

1. The retrain Lambda creates the Hyperstack VM (the Hyperstack key stays in Secrets Manager; the VM never gets it).
2. The VM installs itself from presigned links (code, dataset, its `.env` with the upload-only key), trains, and
   sends its progress every minute: **Runs** → the run shows the stages, loss charts and `train.log` live.
3. It uploads the bundle to `handover/<run>/`; the registrar checks it, registers it in MLflow and e-mails you.
4. The reaper deletes the VM (and its `.env`) within 30 minutes.
5. Promote it: [E5](#e5-promote-the-candidate-from-the-console).

**What you see while the VM boots.** The Training VMs list shows the VM (`argus-train-<run>`, `_` written as `-`) with
its run, profile and machine, CREATING, then ACTIVE. Hyperstack's console (**Virtual Machines** → the VM → **Console
Logs**) shows the boot: `[argus] downloading the code, the dataset and the .env`, then `[argus] setup and training
start when cloud-init has finished (systemd unit argus-train)`, then the image's own boot steps (Hyperstack's image
disables `nvidia-fabricmanager` there) and `Cloud-init ... finished`. Only then do setup (Docker, the NVIDIA toolkit,
the training image: a few minutes) and training start, and **Runs** shows the run. The wait is
deliberate: a boot step reloads systemd, and a reload during training cuts the running container off the GPU (a run
then fails with `No CUDA GPUs are available` although the VM has one). The boot log never shows the presigned links.
A `smoke` run on an L40 takes about 35 minutes from ACTIVE to the hand-over; `prod` 6-8 hours.

**Run names.** Use a new run name for each start. A name that failed shows under *Runs to resume*: **Resume this run**
continues it from its first unfinished stage; for a fresh start give another name (the failed run's `FAILED` report
and finished stages stay in S3 for 14 days).

The same from the command line (optional):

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
it. Monthly and quarterly runs start on a schedule (EventBridge) when `retrain_enabled` is set
(`TF_VAR_retrain_enabled=true`); they too end registered, waiting for Promote (E5).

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
whose run is saved nowhere: past `training_max_hours` it e-mails once instead. With the VM, the reaper (and
`retrain stop`) deletes the VM's `.env` copy, `retrain/<run>/env`, with every version; a lifecycle rule removes any
left after 1 day.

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

Before you destroy:

1. **No training VM started from the console is still running:** console → Launch → Train on Hyperstack (the VMs it
   lists), or `python deploy/ops.py retrain status`. Stop it there (*Delete VM*, or `retrain stop --vm-id <id>`).
   Once the stack is gone, its reaper is gone too, and only you can delete such a VM (F2).
2. **Keep the runs you want.** `down` deletes the model bucket with every registered run. A run handed over from this
   machine (S4a) still has its laptop copy in `training/outputs/<run>`; a run trained from the console (S4b) exists
   only in S3. To keep one, copy it here first (the bucket is `argus-prod-models-<account id>`):
   `aws s3 sync s3://argus-prod-models-<account id>/models/<run>/ training/outputs/<run>/`.

```powershell
python deploy/ops.py status           # what is running now
python deploy/ops.py down --all       # asks you to type the stack name (argus-prod) to confirm; -y skips the question
python deploy/ops.py audit            # must list nothing tagged Project=argus
```

(Or `.\argus.ps1 aws down --all`, or the UI's **AWS deployment** page → **Destroy**, which runs the GitHub workflow
`destroy.yml`; it needs `ARGUS_GITHUB_TOKEN`, K6.)

- `down` empties the Object Lock audit bucket (with the GOVERNANCE bypass), then `terraform destroy` removes the
  whole stack: GPU host, console, ALB, Cognito users, MLflow and its database, Kinesis, Firehose, Lambdas, alarms,
  secrets, registries, models and the audit archive.
- `--all` then also removes the bootstrap: the Terraform state bucket, the GitHub CI role, and the repository's two
  CI environments and Actions variables (its state is moved out of the bucket first). Stay logged in with `gh` for
  this: if it holds GitHub settings and `gh` is not logged in, `down --all` stops before the bootstrap and asks for
  `gh auth login`; log in and run the same command again.
- A stack deployed with `protect_data = true` is refused: set it to `false`, deploy, then destroy.
- Without `--all`, the state bucket stays (a few cents a month) and the next `ops.py up` is faster.
- **It takes 20-40 minutes, and the end looks stuck.** The ECS services drain first (3-6 min), then RDS, the load
  balancer and the GPU host (`shutting-down` for several minutes). Last, Terraform repeats `Still destroying...` on the
  subnets, security groups and internet gateway: AWS releases the network interfaces of the deleted Lambdas only after
  20-40 minutes, and nothing in the VPC can go before that. Leave the window open and do not press Ctrl+C. Everything
  that bills by the hour is gone by then. If Terraform gives up (`DependencyViolation` or a timeout), run the same
  `python deploy/ops.py down --all` again a little later: it deletes only what is left.
- After `--all`, nothing of ARGUS is left in GitHub's settings either. What `down` never removes: the AWS identity
  you deploy with (created by hand, and Terraform runs as it: delete its access key as in F4), the default VPC and its
  three subnets (172.31.0.0/16, one per zone; AWS creates them in every region, free), and the account's own roles.
- Delete the AWS access key you used (F4) only after `down` and `audit` finished: they need it.
- AWS keeps the KMS key "pending deletion" for 7 days (its minimum), and `audit` may show deleted resources for a few
  minutes while the tag index catches up. Run `audit` again later if it lists anything.
- With `TF_VAR_audit_lock_mode=COMPLIANCE`, AWS refuses to delete locked audit objects until their retention ends: that
  is the point of COMPLIANCE. Use it only for a real production stack.
- Check the bill: AWS console → **Billing and Cost Management → Bills** for the current month. Bills, Cost Explorer
  and the credits balance lag 8-24 hours: credits that still show unused on the day are normal. For the hourly rates
  while the stack is up see [E](#e-aws-serve-and-stream) (cost).

### F2. Hyperstack (stops the GPU bill)

```powershell
python deploy/hyperstack/hs.py list          # every ARGUS VM, from any machine
python deploy/hyperstack/hs.py delete        # the VM this machine created (asks first; -y skips the question)
python deploy/hyperstack/hs.py list          # nothing left
```

- **Before deleting a VM that finished a run, make sure the run is safe:** `hs.py download <run>` (laptop copy) or
  `hs.py upload <run>` (AWS hand-over). The pipeline does this itself; `delete` on its own does not.
- A VM created by the AWS retrain Lambda (`argus-train-<run>`), while the stack is up: console → Launch → *Delete VM*,
  or `python deploy/ops.py retrain stop --vm-id <id>` (the id from `retrain status` or `hs.py list`). After the stack
  is gone: the Hyperstack console (next line).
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
later (route S4a without the training): `ops.py up`, `ops.py handover-env --write`, `hs.py handover <run>`, then
console → Registry → **Promote** (E5). No retraining is needed.

To remove **everything** ARGUS put on this machine (only when you are done with the project):

```powershell
docker compose --profile serve --profile stream --profile job down --volumes   # + the volumes redis-data and stream-data
docker images --filter reference='argus-*'        # the ARGUS images: remove them with docker rmi <name>
docker rmi vllm/vllm-openai:v0.33.0              # the vLLM image (about 35 GB)
docker volume rm argus-tf-plugins                 # the rehearsal's cached Terraform providers
```

Then delete the folder. **Copy `.env` somewhere safe first if you will need its keys again.**

### F4. Keys

When the project ends, or when someone who had a key leaves:

| Key | Revoke it at |
|---|---|
| Hyperstack API key | Hyperstack console → API Keys → delete |
| Hugging Face token | huggingface.co → Settings → Access Tokens → the token → Delete |
| GitHub token | GitHub → Settings → Developer settings → Fine-grained tokens → Delete |
| AWS access key (if you made one) | IAM → Users → your user → Security credentials → Deactivate, then Delete |
| AWS SSO login | `aws sso logout` (the Identity Center user can be removed in IAM Identity Center → Users) |
| The hand-over key (`ARGUS_HANDOVER_KEY_*`) | removed by `ops.py down` with the stack; delete the now useless lines `ARGUS_MODEL_BUCKET`, `ARGUS_HANDOVER_KEY_*` from `.env` |
| The AWS stack's secrets (`argus-prod/app`, `argus-prod/training`: its tokens and passwords, the copies of your Hyperstack key and HF token) | removed by `ops.py down` with the stack (no recovery window) |
| Scoring tokens, Redis password in `.env` | this machine only: Settings → rotate, or delete the lines from `.env` |

---

## G. Linux instead of Windows

The same steps, with `docker compose` and the scripts in `deploy/compose/`. Run everything from `argus_solution/`.

| Step | Windows | Linux |
|---|---|---|
| A4 secrets | generated by `argus.ps1` | `bash -c 'source deploy/common.sh; for k in ARGUS_SCORING_TOKEN ARGUS_SCORING_ADMIN_TOKEN REDIS_PASSWORD; do env_ensure_secret $k; done'` (or Settings → generate) |
| B1 build | `.\argus.ps1 build` | `docker compose build trainer && docker compose --profile serve build scoring && docker compose build platform frontend && docker compose --profile stream build stream` |
| B2 start | `.\argus.ps1 up` | `docker compose up -d` |
| B3 dataset | `.\argus.ps1 sync` | `docker compose run --rm --no-deps trainer python -m argus_ft.dataset` |
| B4 agent | `.\argus.ps1 agent start` | `python3 deploy/agent.py` (in its own terminal, or as a service) |
| B5 check | `.\argus.ps1 check [--full]` | `bash deploy/compose/check.sh [--full]` (both run `deploy/check.py`) |
| C1 train | `.\argus.ps1 train smoke` | `docker compose run --rm trainer python -m argus_ft.pipeline --config configs/smoke.yaml --no-sync` |
| C3 serve | `.\argus.ps1 serve smoke` | `bash deploy/compose/serve.sh smoke` |
| C4 scenarios | `.\argus.ps1 scenarios` | `docker compose --profile serve exec -T scoring python -m argus_api.scenarios --config configs/smoke.yaml --url http://localhost:8080` |
| settings change | `.\argus.ps1 apply <services>` | `bash deploy/compose/apply.sh <services>` |
| stream | `.\argus.ps1 stream` | `docker compose --profile stream up -d floci stream` |
| stop serving | `.\argus.ps1 unserve` | `bash deploy/compose/serve.sh stop` |
| B6 tests | `.\argus.ps1 test` | the same suites, one by one, as `.github/workflows/ci.yml` runs them (start the emulator first: `python3 deploy/local/test_floci.py up`, end with `down --test-images`) |
| C7 rehearsal | `.\argus.ps1 aws-local up [--keep]` / `training` / `verify` / `destroy` / `down` | `python3 deploy/local/rehearse.py up [--keep]` / `training` / `verify` / `destroy` / `down` |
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
| `.\argus.ps1 sync` | prepare the dataset (argus_sample_data → training/data) | Operations (Prepare the dataset) |
| `.\argus.ps1 prefetch <profile>` | download every model of a profile (checks gated access) | Operations |
| `.\argus.ps1 train <profile> [run]` | one training run (`smoke`, `prod`) | Launch |
| `.\argus.ps1 report <run>...` | `report.md` per run + `comparison.md` | Operations; Compare |
| `.\argus.ps1 serve [run]` / `unserve` | start / stop Redis, vLLM scorer, API :8080, explainer :8000 | Operations |
| `.\argus.ps1 apply <service>...` | recreate services after a `.env` change | Settings → Apply |
| `.\argus.ps1 scenarios` | every CRD / LLD scenario against the served API | Operations |
| `.\argus.ps1 loadtest [rps] [sec]` | API latency at a fixed rate | Operations |
| `.\argus.ps1 stream` / `stream stop` | local Kinesis (Floci, web console http://127.0.0.1:4567/_floci/ui) + stream scorer :8003 | Live stream |
| `.\argus.ps1 agent start\|stop\|status` | the operations agent (lets the UI run host commands) | – |
| `.\argus.ps1 logs [service\|job id]` | follow logs | Runs (job logs) |
| `.\argus.ps1 test` | every test suite, AWS on a throwaway Floci | – |
| `.\argus.ps1 aws-local up [--keep] [--no-ui] [--handover-run R]` | rehearse the AWS stack on Floci with flow S4a (the served run handed over), then destroy it (`--keep`: leave it up); Floci's web console comes with it (http://127.0.0.1:4566/_floci/ui), `--no-ui` leaves it out (C7) | Operations (Rehearse the AWS stack locally) |
| `.\argus.ps1 aws-local training` | a kept stack: flow S4b, training started from the emulated console (http://127.0.0.1:8015) on a stand-in VM on this GPU (`unserve` first; 1–2 h) | Operations (the same action, command `training`) |
| `.\argus.ps1 aws-local verify` / `destroy` / `down` | re-check a kept stack / destroy it / remove the emulator | Operations |
| `.\argus.ps1 aws-local dataset [--force]` | a kept stack: the dataset to its S3 and into its RDS again (`--force`: re-ingest) | Operations (Dataset to the local AWS stack), Dataset page |
| `.\argus.ps1 clean` | remove everything local AWS testing left, its cached images too | Operations |
| `.\argus.ps1 hyperstack <command>` | = `python deploy/hyperstack/hs.py <command>` | Operations → Hyperstack |
| `.\argus.ps1 aws <command>` | = `python deploy/ops.py <command>` | AWS deployment; Operations (status, serve, secrets, dataset, handover-env) |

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
| `bootstrap` | the Terraform state bucket (it also holds the bootstrap's own state), the GitHub CI role, the two GitHub environments and the repository variables |
| `plan [--tag T]` | the registries, images → ECR, then `terraform plan` saved to `deploy/terraform/tfplan` (nothing else changes) |
| `apply [--plan F]` | exactly the saved plan, then code and the dataset → S3 and the dataset into RDS (CI runs `plan`, a reviewer approves, then `apply`) |
| `deploy [--tag T]` | `plan` then `apply` |
| `images [--tag T]` / `code` | one part of `deploy` only (an image tag already in ECR is kept: the registries are immutable) |
| `dataset [--force] [--report]` | the dataset: check + upload to S3, then the dataset Lambda loads RDS `argus_data` (`--force`: re-ingest every table; `--report`: only the report) |
| `secrets` | `HF_TOKEN`, `HYPERSTACK_API_KEY`, `PIP_INDEX_URL` of `.env`, your public SSH key and the hand-over key → Secrets Manager `argus-prod/training` (for training from AWS, E7); part of `up` |
| `handover-env [--write]` | the hand-over bucket and upload-only key into `.env` (route S4a, E4). Use `--write`: without it the key is printed on the screen |
| `serve <run>` | optional; the console's Registry → Promote does it (E5): make a `candidate` the GPU host's active run (does not move the MLflow alias) |
| `register <run>` | optional; the console's Registry → *Register again* does it: re-run the registrar for a handed-over run |
| `retrain start\|status\|stop [--profile P] [--run R] [--flavor F] [--set k=v] [--resume] [--vm-id ID]` | optional; the console's Launch → Train on Hyperstack does it (E7): a Hyperstack training VM, created from AWS |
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
| Rehearsal `training`: "the local Fraud Model API holds the GPU" | `.\argus.ps1 unserve`, then `aws-local training` again |
| Rehearsal `training` / `dataset`: "no rehearsal running" | the stack must be kept: `.\argus.ps1 aws-local up --keep` first |
| Console: Promote or Activate refused (409) | the run is not a `candidate` (a `test`, `rejected` or `unverified` run never goes live): Runs → the run shows why |
| Console: a run sits under *Hand-overs waiting for the registrar* | the registrar's e-mail says why (a file failed its sha256: hand it over again); otherwise Registry → **Register again** |
| Console: Train on Hyperstack fails, or `ops.py up` says `missing: HYPERSTACK_API_KEY` | put the key in `.env` (K3), then `python deploy/ops.py secrets` |
| Activation refused: bundle check or feature version | the run's files changed, or older code built it: download it again, or retrain |
| Every decision says `FEATURES_DEGRADED` | Redis is down or slow: `.\argus.ps1 logs redis` |
| A training job stays queued | serving holds the GPU: `.\argus.ps1 unserve` |
| Hyperstack: image not offered | `hs.py list --images`, then set `HYPERSTACK_IMAGE` |
| Hyperstack: 401 / "unauthorized" | the API key is wrong or was deleted: generate a new one (K3) |
| Hyperstack: "key pair argus-operator … holds a different public key" | your SSH key changed since the key pair was registered: delete key pair `argus-operator` in the console (Key Pairs), then run again. No VM was created, nothing bills |
| Hyperstack: no capacity for the flavor | list several machines in `HYPERSTACK_FLAVOR` (or `--flavor n3-A100x1,n3-L40x1`): the first in stock is used. Or try later, or another region (`HYPERSTACK_REGION`, then `list --images`) |
| Hugging Face 401 / 403 on a model | a gated model was added to the profile: approval and a token are needed (K2) |
| `the dataset at … is damaged` / `incomplete` during `sync` or a deploy | a file of `argus_sample_data/data` changed or is missing: `git checkout -- argus_sample_data`, then `python argus_sample_data/ingest.py check` |
| AWS: `ExpiredToken` / "SSO session expired" | `aws sso login` again |
| AWS: `VcpuLimitExceeded` / G/VT quota 0 | the GPU quota (K5, step 4) |
| AWS: no alarm e-mails | confirm the SNS subscription e-mail (K7) |
| AWS: `check` reports a name clash or a quota | follow its message; see [deploy/README.md, section 10](deploy/README.md#10-troubleshooting) |
| AWS, Windows: `up` / `plan` stops at `docker login` with `The stub received bad data` | the ECR token is too long for the Windows Credential Manager: run it with a Docker config of its own ([E2](#e2-check-then-bring-it-up), *What to expect*) |
| AWS: `up` keeps printing GPU attempts (no capacity) | none of `gpu_instance_types` is in stock in either zone right now: it retries every 30 s for `ARGUS_GPU_WAIT_MIN` minutes; afterwards run `up` again (E2) |
| AWS CLI on Windows: `'charmap' codec can't encode character` | the output holds a character the console's code page lacks (log lines, emoji): `$env:PYTHONIOENCODING = "utf-8"` in that window |
| AWS CLI in Git Bash: `ParameterNotFound` for `/argus-prod/...` | Git Bash rewrote the leading `/` into a Windows path: `export MSYS_NO_PATHCONV=1`, or use PowerShell |
| Console: the browser says the connection is not private | the load balancer's self-signed certificate: continue to the site (E3) |
| Console: System page shows the vLLM scorer *down* | expected for a HYBRID run: XGBoost scores inside the API and only the explainer uses vLLM (E5) |
| Console training: the run fails at its first GPU stage with `No CUDA GPUs are available` | a systemd reload on the VM cut the container off the GPU. The current retrain Lambda starts training only after the VM's boot has finished: `python deploy/ops.py deploy` so the stack has the current code, then **Resume this run** (E7) |
| Console training: the VM is ACTIVE but **Runs** shows nothing for 10+ minutes | Hyperstack console → the VM → **Console Logs**: the `[argus]` lines show how far it got; a setup error ends in `handover/<run>/FAILED` and the alert e-mail (E7) |
| AWS: `ops.py down` repeats `Still destroying...` on subnets and security groups | AWS frees the deleted Lambdas' network interfaces after 20-40 minutes: wait; if it stops with an error, run `down` again (F1) |
| AWS: the credits / bill have not moved after a day of use | Billing and Cost Explorer lag 8-24 hours (F1) |

More: [README.md, section 20](README.md#20-troubleshooting).
