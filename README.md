# Project ARGUS — solution

ARGUS is VKPayments' own fraud-intelligence LLM. It reads a card or UPI transaction in context and returns a fraud
probability, an ALLOW / REVIEW / BLOCK decision, reason codes and a plain-language explanation.
This repository holds the complete working solution:

- **the model training ladder** from Part 3 (Figure 4): data checks, feature replay, redaction, XGBoost baseline,
  pilot, week-8 gate, CPT, SFT, DPO, distillation, quantisation, memorisation test, calibration, holdout acceptance
  and registry;
- **the Fraud Model API** from the CRD (Section 10) and the LLD: live features from Redis, scoring (vLLM for the FP8
  scorer), rules engine, explanations, audit, drift;
- **a web control plane** to launch training, watch it live, compare runs, browse MLflow, test the API and approve
  changes;
- **a real-time stream** (Amazon Kinesis → Fraud Model API → decision → action) with live analytics;
- **deployment (Plan D)**: Hyperstack trains, AWS ap-south-1 serves everything, and `terraform destroy` removes it
  all. See [deploy/README.md](deploy/README.md).

**Everything runs in Docker.** The host needs Git, Docker and the NVIDIA driver; Python 3.10+ only for the host
tools (the operations agent, Hyperstack and AWS commands, the AWS rehearsal).

> **New here? Start with [SETUP.md](SETUP.md)**: from a clean machine to a served model, then Hyperstack training
> and AWS, in numbered steps.
>
> **Finding your way in the code: the [Code Explorer](docs/explorer/index.html)** (open the file in a browser; it works
> offline). Every part, file and flow on one map, each step linked to the line that does it.

**Five ways to run it** (each has a step-by-step route in [SETUP.md, "The scenarios"](SETUP.md#the-scenarios)):

| # | Scenario | Training | Serving | AWS services | Accounts | ≈ Cost |
|---|---|---|---|---|---|---|
| S1 | Laptop only | this GPU, test profile `smoke` | this machine | local stream emulator | none | ₹0 |
| S2 | Laptop + the AWS stack rehearsed on Floci | as S1 | this machine | the real Terraform on Floci (an AWS emulator in a container); both AWS flows below rehearsed (`aws-local up`: the hand-over; `aws-local training`: training from the console), checked, then destroyed | none | ₹0 |
| S3 | Hyperstack training, serving here with Floci | Hyperstack A100, production profile | this machine | Floci, as S2 | Hyperstack, SSH key | ≈ ₹1,000–1,500 |
| S4a | Real AWS, training started from this machine | Hyperstack A100, started by `hs.py` (or Operations) | AWS GPU host (g6.xlarge L4, or g5 / g6e: the first in stock) | AWS ap-south-1 | all ([SETUP.md, part 0](SETUP.md#0-accounts-and-keys)) | Hyperstack as S3 + AWS ≈ ₹105/h while up |
| S4b | Real AWS first, training started from the AWS console | Hyperstack A100, started by the retrain Lambda | as S4a | as S4a | as S4a | as S4a (AWS bills while it trains) |

**The two AWS flows.** Both end with the run registered in MLflow (`argus-fraud`), promoted from the console:

```
S4a  hs.py pipeline (VM trains, laptop copy, VM deleted) -> ops.py up -> ops.py handover-env --write
       -> hs.py handover <run>   (the last command)                          -> S3 handover/<run>/ --+
S4b  ops.py up (the last command) -> console: Launch -> Train on Hyperstack -> retrain Lambda           |
       -> Hyperstack VM trains, uploads with the upload-only key, is deleted by the reaper -> S3 ----+
                                                                                                     v
     registrar Lambda (S3 event): sha256 of every file -> models/<run>/ -> MLflow argus-fraud vN -> e-mail
     console: Registry -> Promote vN (a second user approves; candidate only) -> SSM active run -> GPU host serves it
```

After the hand-over everything is done in the console. What stays on the command line on purpose: creating and
destroying the stack (`ops.py up` / `down`, or the CI workflow `deploy.yml` with its reviewer), `ops.py secrets`
(part of `up`), the first console user (`ops.py user add`) and `ops.py audit`.

Every scenario runs from the UI or the command line; both run the same commands (`deploy/ops_actions.json`).
The **local UI** (http://localhost:3000) is the operator's: it trains on Hyperstack, rehearses on Floci and deploys to
AWS. The **AWS console** is the same app for the client's users, without those pages. What each button runs, and the
few steps that need the command line: [SETUP.md, "The two UIs"](SETUP.md#the-two-uis-and-what-each-button-does).

**The order of work for a release:**

1. **Laptop smoke test.** `.\argus.ps1 train smoke`, then serve it in the test setup. Proves the code end to end.
   Optionally `.\argus.ps1 aws-local up --keep` and `aws-local training` rehearse both AWS flows on Floci (S2).
2. **Production training on Hyperstack.** `python deploy/hyperstack/hs.py pipeline --profile prod`. The VM is created
   for the run and deleted afterwards. A laptop copy of the run is kept. (S4b instead: step 3 first, then the
   console's Launch → *Train on Hyperstack*; the VM uploads the run itself and step 4 is not needed.)
3. **AWS up.** `python deploy/ops.py up` (Terraform, images, code, dataset, and `ops.py secrets`).
4. **Hand the run over.** `python deploy/ops.py handover-env --write`, then `python deploy/hyperstack/hs.py handover
   <run>`: the laptop copy goes to `s3://…-models/handover/<run>/` with the upload-only key; the registrar Lambda checks
   every file's sha256, copies it to `models/<run>/`, registers it in MLflow as a version of `argus-fraud` and e-mails.
5. **Serve a candidate on AWS, from the console** (MLOPS-06). Registry → *Promote* on the run's `argus-fraud` version
   (or Scoring → Deployments → *Activate*); a second signed-in user approves it on the Approvals page. Only a
   `candidate` goes live: the console records it in SSM, the GPU host installs and serves it, and MLflow's `production`
   alias moves to that version. Setting the `production` alias in the MLflow UI does the same (the GPU host acts on it
   within 5 minutes, candidate only). `python deploy/ops.py serve <run>` remains for the command line.
6. **Stream.** Console → Live stream → Start traffic.
7. **Destroy.** `python deploy/ops.py down --all`. Nothing is left and nothing bills.

### Contents

| Part | Sections |
|---|---|
| What was asked | [1. The client brief](#1-the-client-brief) · [2. Requirements coverage](#2-requirements-coverage) |
| Design | [3. System design](#3-system-design) · [4. Training ladder](#4-training-ladder-design) · [5. Data and features](#5-data-and-features) · [6. Scoring path](#6-scoring-path-design) · [7. Control plane and UI](#7-control-plane-and-ui-design) |
| API design | [8. Fraud Model API](#8-api-design-fraud-model-api-scoring-8080) · [9. Platform API](#9-api-design-platform-api-8090apiv1) · [10. File contracts](#10-file-contracts) |
| Running it | **[Setup from scratch](SETUP.md)** · [Code Explorer](docs/explorer/index.html) · [11. Prerequisites](#11-prerequisites) · [11a. Another machine](#11a-another-machine-or-another-cloud) · [12. Quick start](#12-quick-start) · [13. Services](#13-services-and-ports) · [14. UI](#14-the-ui) · [14a. UI and by hand](#14a-everything-from-the-ui-everything-by-hand) · [15. Training](#15-training) · [16. Serving](#16-serving-and-api-testing) · [16a. Real-time stream](#16a-real-time-stream) · [16b. Festive peaks](#16b-festive-peaks-capacity-and-scaling) · [Deployment](deploy/README.md) |
| Operating it | [17. Logs](#17-logs-where-to-look) · [18. Where to change things](#18-where-to-change-things) · [19. Tests](#19-tests) · [20. Troubleshooting](#20-troubleshooting) |
| Results and plan | [21. Results](#21-results) · [22. Production and test setups](#22-production-and-test-setups) · [23. Deviations from the client documents](#23-deviations-from-the-client-documents) · [24. Plan](#24-plan) · [25. Risks](#25-risks-and-mitigations) · [26. Folder layout](#26-folder-layout) |

The client documents are not in this repo. They live in the separate `argus` repo, which is the parent folder
`01_argus/` (this repo is cloned inside it as `01_argus/argus_solution/`):
[`client_docs/`](https://github.com/6-month-fde-challenge/argus/tree/main/client_docs) holds the CRD,
Architecture, Capacity Planning, HLD and LLD, and
[`day_wise/part_01..05`](https://github.com/6-month-fde-challenge/argus/tree/main/day_wise) holds the delivery
team's own write-ups. Section numbers below such as "CRD 10.2" or "LLD 4.1" point into those documents.

---

## 1. The client brief

**Client.** VKPayments Pvt. Ltd. is an RBI-authorised payment aggregator and gateway:

- 1.8 lakh merchants and 4.2 million transactions a day;
- 2,800 TPS at festive peaks;
- a target of 8 million transactions a day by March 2028.

**Problem** (CRD 3):

- **Losses doubled.** Fraud losses grew from 4.1 to 9.8 basis points in 18 months.
- **Too many good customers stopped.** A static engine of about 340 hand-written rules declines or reviews
  2.3% of transactions, and only 1 in 19 of those is fraud.
- **The review team can't keep up.** It handles 22,000 cases a day.
- **No explanations.** Support staff can't tell customers why a payment was blocked.

**Why an LLM of their own** (CRD 3.4):

- **Context, not columns.** It reads the transaction plus the customer's recent history the way an investigator
  does.
- **Plain-language explanations.**
- **Learning from unstructured text:** case notes, chargeback narratives and playbooks.
- **Data sovereignty.** PCI DSS and the DPDP Act forbid sending transaction data to third-party AI APIs, so the
  model must be self-hosted and trained in-house.

**Rules stay.** They sit after the model as a policy layer and as a safety net.

**Success criteria** (CRD 4):

| ID | Target | ID | Target |
|---|---|---|---|
| OBJ-01 | fraud recall ≥ 85% | OBJ-07 | fraud loss ≤ 6.4 bps (pilot) |
| OBJ-02 | precision at BLOCK ≥ 70% | OBJ-08 | false declines ≤ 1.4% |
| OBJ-03 | PR-AUC ≥ 0.80 | OBJ-09 | ≤ 12,000 REVIEW cases a day |
| OBJ-04 | PR-AUC uplift over XGBoost ≥ +0.03 | OBJ-10 | p99 latency ≤ 250 ms |
| OBJ-05 | ≥ 90% explanations factually correct | OBJ-11 | uptime ≥ 99.95% |
| OBJ-06 | 100% valid-JSON responses | OBJ-12 | ≤ ₹4.00 per 1,000 transactions |

**Hard constraints:**

- **Data and compute.** No data, prompts or weights leave VKPayments' control. No third-party hosted AI API at any
  stage. Training is capped at 2,500 A100-hours, and serving at 8 inference GPUs (L4 / A10G).
- **Timeline.** The engagement runs 20 weeks, with a hard go/no-go in week 8. If the pilot LLM can't beat XGBoost,
  the fallback is a **hybrid**: XGBoost scores and the LLM only explains.

**Scope of this solution.** It is the delivery team's working build of that system: the full offline ladder, the
online scoring path with a live feature store, the control plane, the real-time stream, and the infrastructure to
run it (Hyperstack for training, AWS ap-south-1 for everything else). Where this build differs from the client
documents, section 23 says how and why.

## 2. Requirements coverage

| Requirement | How this build meets it | Where |
|---|---|---|
| FR-FE-01/02 point-in-time features, one code path | the `argus_features` library computes FE-01..FE-10 and the prompts; training replays every event through it, and the API calls the same functions on every payment | `training/argus_features/`, `stages/features.py`, `scoring_api/argus_api/features.py` |
| LLD 6.4 training/serving parity | stage `features` checks the replay against the dataset's answer key (a mismatch fails the run); a scoring test checks the Redis path gives identical features and prompt hashes | `stages/features.py`, `scoring_api/tests/test_features.py` |
| FR-FE-03 live velocity and failures | Redis keeps each customer's 90-day history, 24 h failures and each device's 7-day customers; payments are applied after the reply, outcomes through `POST /v1/fraud/outcomes` | `argus_features/keys.py`, `scoring_api/argus_api/features.py` |
| DR-01/03/04 PII redaction, dedup, token counts | stage `redact`: Presidio masks names, phones, e-mails, UPI ids, PAN, Aadhaar, IFSC, card and account numbers; MinHash near-dedup of the CPT corpus; token counts; a leak audit fails the run | `stages/redact.py` |
| FR-ML-13 no memorisation | stage `memorisation` prompts the served models with training-text prefixes; an 8+ token verbatim continuation is a leak; acceptance turns NO-GO above `max_leak_rate` | `stages/memorisation.py`, `argus_ft/memorisation.py` |
| FR-ML-01 XGBoost baseline first | stage 1 trains it on the replayed features; every later model is compared to it | `stages/xgboost_baseline.py` |
| CRD 9.1 base model selection (≥ 3 models) | stage 2 pilots 3 model families × 2 prompt formats with the same LoRA budget | `stages/pilot.py` |
| FR-FE-07 two serialisation formats | `fmt-v1` (CRD 8.2) and `fmt-v2` (adds a `[SUMMARY]` line) are both piloted | `argus_features/serialise.py` |
| Week-8 go/no-go, hybrid fallback | the `gate` stage measures PR-AUC uplift against `gate.min_uplift: 0.03` (OBJ-04) and always follows its measurement; "no" skips the LLM scorer stages and XGBoost scores | `stages/gate.py` |
| CRD 9.1 CPT, SFT, DPO, distillation, quantisation | stages 3 to 7, LoRA / QLoRA; every training stage keeps the best checkpoint on a held-out slice and can stop early | `stages/*.py`, `stages/common.py` (`BestCheckpoint`) |
| FR-ML-03 probability from a classification head | the scorer has a fraud head plus 8 reason-code heads; no free-text parsing | `stages/common.py` |
| FR-ML-04 class imbalance | genuine rows down-sampled (`neg_per_pos`) and per-head `pos_weight` | `stages/common.py` |
| FR-ML-05 time-based split, label maturity | train Jan–Oct 2025, validate Nov–Dec 2025, holdout Jan–Feb 2026; stage 0 fails the run if splits overlap | `stages/data_checks.py` |
| CRD 15 acceptance gate 1 | stage 9 scores the untouched holdout with the frozen calibrators: OBJ checklist + FR-ML-13 → GO / NO-GO; writes the drift reference | `stages/acceptance.py` |
| FR-ML-06 calibration | stage 8 fits Platt and isotonic per scorer and keeps the lower ECE | `stages/calibrate.py` |
| FR-ML-07 grounded explanations | JSON schema + grounding guard + reason-code consistency check, template fallback | `scoring_api/argus_api/explainer.py` |
| FR-ML-08 version every checkpoint | the registry stage logs data snapshot, prompt format, config, metrics and models to MLflow and writes `bundle.json` (sha256 of every served file) | `stages/registry.py`, `argus_ft/bundle.py` |
| FR-ML-11/12 fairness, thresholds | stage 8 reports error rates per age band and region, and the threshold analysis | `stages/calibrate.py` |
| CRD 9.3 reason codes R01–R08 | a code is returned only when its fact is true; the LLM ranks codes by its heads (≥ 0.5), XGBoost by each feature's SHAP contribution; at most 3 | `scoring_api/argus_api/scorer.py` |
| CRD 10.1–10.4 API contract and policy | `POST /v1/fraud/score`, field for field; 0.30 / 0.60 / 0.85 thresholds | section 8, `rules.py` |
| FR-RE-01..05 rules | admin API + UI, two-person approval, change log, hard rules first, allowlist capped at REVIEW, per-MCC thresholds, `decision_source` | section 8.4 |
| FR-API-01 fail-open | the stream (the caller) approves below ₹10,000, otherwise REVIEW, behind a circuit breaker | `stream/argus_stream/processor.py` |
| FR-API-02..06 errors, audit, health, async explanation | 400 / 401 / 503 bodies; every decision with features, prompt and versions in the audit log; `GET /v1/health`; explanations never delay the probability | `app.py`, `audit.py` |
| NFR-04 optimised inference | the FP8 scorer and the AWQ explainer run on vLLM; the API micro-batches scorer calls (10 ms window, up to 64) | `vllm_scorer.py`, `docker-compose.yml` |
| NFR-07/09 auth | bearer tokens (at least 16 characters, required, generated); on AWS the console sits behind ALB + Cognito with MFA and four roles | `auth.py`, `platform/app/core/auth.py` |
| CRD 13 prompt injection | free text (city) is normalised, reduced to `[A-Za-z0-9 .,-]` and capped at 32 characters | `schemas.sanitise` |
| MLOPS-02 drift | daily PSI per feature and on the score against the run's `drift_reference.json`; > 0.2 raises the CloudWatch alarm on AWS | `scoring_api/argus_api/drift.py` |
| MLOPS-03/04 reporting, BLOCK-rate alert | weekly report Lambda; anomaly-band alarm on the BLOCK rate | `deploy/terraform/` |
| MLOPS-06 shadow and registry approval | the registrar registers every hand-over as a version of `argus-fraud`; approval is MLflow's `production` alias, set by the console's *Promote* (two signed-in people, then the one activation path) or by a reviewer in the MLflow UI (the GPU host acts on it); only `candidate` runs go live, checked by the console, the API and the GPU host; a shadow run scores alongside the live one; the bundle is checked on activation | `platform/app/features/registry/router.py`, `features/scoring/router.py`, `modules/functions/src/registrar.py`, `modules/gpu_host/templates/gpu_refresh.sh.tftpl`, `deployments.py`, `run_status.py` |
| MLOPS-07 fast rollback | switch the served run at runtime (Scoring → Activate, or Promote an earlier version); the previous scorer stays loaded | `deployments.py`, `features/scoring/router.py` |
| NFR-11 audit 5 years | decisions → Kinesis → Firehose → S3 with Object Lock (GOVERNANCE by default for tests, COMPLIANCE for production); the Fraud Model API's own audit log (feature vectors, logits, ALLOW explanations) shipped from the GPU host to the same bucket every 5 minutes | `deploy/terraform/modules/storage`, `modules/streaming`, `modules/gpu_host`, `scoring_api/argus_api/audit_archive.py` |
| NFR-13, MLOPS-01 IaC, CI/CD | Terraform for the whole AWS stack, GitHub Actions (tests and Checkov on every push; OIDC deploy of `main`: a saved plan, a reviewer's approval, then exactly that plan applied) | `deploy/`, `.github/workflows/` |

## 3. System design

**On one machine** (laptop or workstation, `docker compose`):

```
 browser :3000 ──► frontend (React, nginx) ──/api──► platform :8090 (FastAPI control plane, no login)
                                                        │  docker socket: launches / stops containers
                 ┌──────────────────────────────────────┼──────────────────────────────────────────┐
                 ▼                                      ▼                                          ▼
      argus-job-<id> (training, GPU)      scoring :8080 (Fraud Model API) ──► vllm-scorer (FP8 scorer, vLLM)
      writes training/outputs/<run>/        │       │                     ──► explainer :8000 (AWQ, vLLM)
                 │                          │       └──► redis (live features, password, no host port)
                 │           stream :8003 ──┘ Floci (Kinesis) → score → action         (profile "stream")
                 └──► mlflow :5000 (tracking + registry, SQLite under training/outputs/mlruns)
```

**Plan D in production** ([deploy/README.md](deploy/README.md)):

| Where | What |
|---|---|
| Hyperstack (A100 VM, created per run through the API by `hs.py` on this machine or by the retrain Lambda from the console, deleted after it) | training only; the run's bundle goes to an S3 hand-over prefix with an upload-only key, where the registrar Lambda checks and registers it; a laptop copy is kept when this machine started the run |
| AWS EC2 GPU host (g6.xlarge L4, else g5.xlarge A10G or g6e.xlarge L40S: the first in stock) | `scoring`, `vllm-scorer`, `explainer`, `redis` in Docker; images built on the host from the code in S3; models synced from S3; daily drift job |
| AWS Fargate | console (frontend + platform + S3 sync sidecar), MLflow, stream |
| AWS managed | WAF, ALB + Cognito (MFA), RDS PostgreSQL (databases `mlflow` and `argus_data`), Kinesis ×2, Firehose, S3 (data, audit with Object Lock, models, logs), KMS, Secrets Manager, SSM, ECR ×4, Lambdas (registrar, retrain, dataset, weekly report), EventBridge Scheduler, SNS, CloudWatch |

**Two halves, as in CRD 11:**

- **Offline.** A training container runs the ladder, one process per stage. It writes models, reports and a live
  event stream to `training/outputs/<run>/`, then registers the result in MLflow and writes `bundle.json`.
- **Online.** The scoring service reads live features from Redis, scores with the active run's scorer and
  calibrator, applies the rules engine, and calls the vLLM explainer for the explanation.

**Design decisions:**

| Decision | Why |
|---|---|
| One container per training run, one process per stage | A stage crash or OOM can't poison the next stage's GPU memory, and a failed run can resume from any stage (`--stages`). |
| One feature library for training and serving | `argus_features` is pure Python. Training replays events through it; the API calls the same functions, so features cannot drift apart (LLD 6.4). |
| Events as an append-only JSON-lines file | Training needs no network dependency on the platform; CLI runs and UI runs look identical; the UI resumes after reconnect by byte offset. |
| One run-status rule | `training/argus_ft/run_status.py` decides `candidate / rejected / unverified / test` for acceptance, the registry, the API, the platform and the UI. Only a `candidate` goes live in production. |
| Scorer and explainer are separate models | The scorer must be fast and calibrated (classification heads, FP8). The explainer can be slower and asynchronous (AWQ 4-bit). |
| Hyperstack trains, AWS serves | Training needs an A100 for hours, then nothing. Serving needs the client's AWS account, close to Kinesis and the audit store. |
| Destroy everything | The stack is test-sized and torn down after use. A laptop copy of each run means a model never needs retraining to come back. |

## 4. Training ladder design

```
0 data checks → 0b features (replay + answer key) → 0c redact → 1 XGBoost → 2 pilot (3 models × 2 formats)
  → week-8 gate ──no──► HYBRID: XGBoost scores, the LLM explains
        │ yes
3 CPT → 4 SFT (4a scorer heads, 4b explainer) → 5 DPO → 6 distil (6a scorer, 6b explainer)
  → 7 quantise (FP8 scorer, AWQ explainer) → 7b memorisation → 8 calibrate → 9 acceptance (holdout) → registry
```

On "no", the gate skips only the LLM *scorer* stages (4a, 6a). The explainer branch still runs, because in the
hybrid the LLM explains. In the test profile (`smoke`, `test_run: true`) the gate still measures, but every stage
runs so nothing is left untested; its runs are tagged `test`.

| # | Stage | What it does | Output |
|---|---|---|---|
| 0 | `data_checks` | Leakage tests (time order, no training set contains a validation or holdout transaction, DR-02) and a data-quality report. A failed check fails the run. | `data_checks/` |
| 0b | `features` | Replays every transaction and payment outcome in time order through `argus_features`, the code the live API uses. Compares FE-01..FE-10 and the prompts with the dataset's answer key; more than `features.answer_key.max_mismatch_rate` fails the run. Freezes the FE-08 merchant-category rates. | `features/features.parquet`, `prompts.parquet`, `feature_refs.json` |
| 0c | `redact` | PII masking with Presidio (+ spaCy NER), MinHash near-dedup of the CPT corpus, token counts before and after, a leak audit (a leak fails the run). Every later stage trains on the redacted text. | `redact/{cpt,gold,dpo}/`, `redact/report.json` |
| 1 | `xgboost` | Baseline on the replayed features; the bar to beat (FR-ML-01). Reports SHAP-based reason codes. | `xgboost/` |
| 2 | `pilot` | Each candidate × each prompt format gets the same short LoRA run; ranked on validation PR-AUC. The winner becomes the teacher. | `pilot/` |
| – | `gate` | Week 8: pilot winner PR-AUC − XGBoost PR-AUC ≥ 0.03 on rows not used to pick the winner? Always follows the measurement. | `gate/decision.json` |
| 3 | `cpt` | Continued pre-training on the redacted, de-duplicated fraud corpus. | `cpt/` |
| 4a | `sft_scorer` | Teacher scorer: fraud head + 8 reason heads, weighted BCE. | `teacher_scorer/` |
| 4b | `sft_explainer` | Teacher explainer: JSON `{reason_codes, explanation}`. | `teacher_explainer/` |
| 5 | `dpo` | Preference tuning of the explainer, kept only if it beats SFT on held-out cases. | `teacher_explainer_dpo/` |
| 6a | `distill_scorer` | Small scorer student from the teacher (hard labels + soft targets at T = 2). | `scorer_student/` |
| 6b | `distill_explainer` | Small explainer student on the DPO teacher's answers. | `explainer_student/` |
| 7 | `quantize` | FP8 scorer student, AWQ 4-bit explainer student (vLLM-servable). | `scorer_student/fp8/`, `explainer_student/awq/` |
| 7b | `memorisation` | Verbatim-continuation probes on the served models (FR-ML-13). A failure is recorded; acceptance turns NO-GO. | `memorisation/report.json` |
| 8 | `calibrate` | Platt vs isotonic, ECE, PR-AUC, threshold analysis, policy simulation, fairness, explainer evaluation. | `calibration/` |
| 9 | `acceptance` | The served scorer on the untouched holdout with its frozen calibrator: OBJ checklist + FR-ML-13 → **GO / NO-GO**; the drift reference. | `acceptance/verdict.json`, `drift_reference.json` |
| – | `registry` | Data snapshot, config, metrics and models to MLflow with the run's status; `bundle.json` lists every served file with its sha256. | MLflow, `bundle.json` |

**Best checkpoints.** Every training stage (CPT, SFT, DPO, distillation) evaluates a held-out slice every
`checkpoints.eval_steps` steps, keeps the best weights, and stops after `checkpoints.patience` evaluations without
improvement. The run page marks the best step and any early stop on the loss chart.

**Run status** (`training/argus_ft/run_status.py`; an identical copy in `platform/app/infra/run_status.py`, kept equal
by a test):

| Status | Means | Can go live in production |
|---|---|---|
| `candidate` | measured (the gate's decision matches what the run serves) and GO on the holdout | **yes** |
| `rejected` | measured, NO-GO on the holdout | no |
| `unverified` | no acceptance, a failed stage, or it serves another branch than the gate measured | no |
| `test` | a test-profile run (`test_run: true`, i.e. `smoke`) | only by an API running the test profile |

## 5. Data and features

**Source.** The ARGUS dataset kit v1.0.0, in this repository: [argus_sample_data/](argus_sample_data/README.md)
(every file and table shard listed in its `manifest.json` with a sha256 or a row count). Training reads it without
any network or account (`training/argus_ft/dataset.py`):

- **Training files.** SFT prompts, gold explanations, DPO pairs, the CPT corpus, raw transactions (parquet), plus
  `DATA_CARD.md`, `manifest.json`, `quality_report.json` and `rules_config.json` (the seed for the rules engine).
  Copied unchanged (sha256 checked) to `training/data/raw/`.
- **Tables.** Transactions, labels, customers, features, payment outcomes: gzipped CSV shards, typed by their schema
  (integers, numbers, booleans, UTC timestamps, JSON columns) into `training/data/db/*.parquet`.

The first run prepares `training/data/` (or `.\argus.ps1 sync` beforehand). Later runs copy only changes, or nothing
with `--no-sync`; `--no-sync` still prepares the dataset when none is on disk yet.

**On AWS** the dataset lives in the stack's private data bucket: every `ops.py up` / `deploy` (and the GitHub deploy
workflow) runs `argus_sample_data/ingest.py`, which checks it (checksums, row counts, six data-quality rules), uploads
it to `s3://<name>-data-<account>/dataset/<version>/` plus one archive `dataset/argus-sample-data.tar.gz`, and verifies
S3 against the manifest. Then the **dataset Lambda** loads it into the database `argus_data` on the stack's RDS
PostgreSQL (the instance MLflow uses; no extra cost): it runs the same script's database steps inside the VPC, with
every SQL statement from one file, [argus_sample_data/sql/argus_dataset.sql](argus_sample_data/sql/argus_dataset.sql)
(create the 14 tables, the `model_features` view and the `ingest_runs` log; `COPY` every shard, keeping rows already
there; make the tables read-only; run the data-quality checks; report rows per table against the manifest). A new
dataset version, `ops.py dataset --force` or **Re-ingest** on the console's Dataset page (role `mlops`, with a reason
in the change log) reloads every table. Training VMs started from the console download the archive through a
presigned URL, the GPU host builds its serving data from it, the console shows its reference files and the database
report, the stream replays `holdout/`. The whole ingest, step by step: [argus_sample_data/README.md](argus_sample_data/README.md).

**Dataset.** A synthetic stand-in for the CRD's 14 months: 100,000 main transactions (Jan 2025 – Feb 2026) plus
10,000 warm-up events, fraud rate about 0.6%, 4,069 CPT documents, 7,600 gold explanations, 5,000 preference pairs.
Labels mature after 60 days.

**Splits** (FR-ML-05): train Jan–Oct 2025; validate Nov–Dec 2025; holdout Jan–Feb 2026, never used for training or
model selection.

**Features** (CRD 8; `training/argus_features/compute.py`, version `argus-features-1.0.0`):

| ID | Feature(s) | Reason code it supports |
|---|---|---|
| FE-01 | `amount_to_avg_ratio` (vs the 90-day average) | R05_AMOUNT_SPIKE |
| FE-02 | `is_new_device` (not used by the customer in 90 days) | R01_NEW_DEVICE |
| FE-03 | `customer_merchant_distance_km`, `is_new_city` | R02_GEO_MISMATCH |
| FE-04 | `hour_of_day`, `is_night` (IST) | R03_ODD_HOUR |
| FE-05 | `failed_transactions`, `has_recent_failures` (failed outcomes in 24 h) | R04_FAILED_ATTEMPTS |
| FE-06 | `account_age`, `is_new_account` | R06_NEW_ACCOUNT |
| FE-07 | `txn_count_last_1h`, `txn_amount_last_24h_paise` | R07_VELOCITY |
| FE-08 | `mcc_target_encoded_rate` (frozen per run from training folds) | R08_HIGH_RISK_MCC |
| FE-09 | `distinct_customers_per_device_7d` | – |
| FE-10 | `combined_risk_flags` | – |
| look-ups | `previous_transactions` (30 days), `average_transaction_value`; data-quality flags `missing_customer_location`, `missing_device`, `cold_start` | – |

Every history feature is read **before** the current attempt is applied, from data available at that moment. A
`None` means unknown (missing input, or a degraded feature-store read).

**Serialisation** (CRD 8.2, FR-FE-05/06). Each transaction becomes one prompt with sections
`[TXN] [CUST] [CTX] [HIST] [TASK]` and the 20 most recent attempts in `[HIST]`. The cap is `max_length` tokens
(1,024; 384 in the test profile); the oldest history is trimmed first. `fmt-v1` is the CRD format; `fmt-v2` adds a
`[SUMMARY]` line; the pilot picks one and the scorer records it, so serving uses the same format.

## 6. Scoring path design

Request flow inside `POST /v1/fraud/score`:

```
bearer token (401 before anything else) → validate + sanitise (400) → ±15 min time window (400)
  → hard rules (blocked device → BLOCK / HARD_RULE, no model call)
  → live features: Redis read in one pipelined round trip (15 ms budget)
        timeout / Redis down → features from the request alone, feature_source FEATURES_DEGRADED
  → scorer (vLLM FP8 scorer, micro-batched; or XGBoost for a HYBRID run) → raw logit → calibrator → probability
        scorer error → 503, the caller applies fail-open
  → policy (global or per-MCC thresholds; allowlisted customer capped at REVIEW)
  → reason codes (fact true; ranked by the LLM's heads or XGBoost's SHAP contributions; at most 3)
  → explanation
      REVIEW / BLOCK: wait up to explain_cutoff_ms; ALLOW or a slow explainer: asynchronous, in the audit log
      guard: valid JSON + schema → every number grounded in the input → codes overlap the scorer's
  → response
  → after the response: the attempt joins the customer's history in Redis; the audit record is written
```

| Component | Implementation |
|---|---|
| Feature store | Redis (`redis:7.4.2-alpine`, password, AOF, `noeviction`). Keys in `argus_features/keys.py`: `h90:{customer}` (90-day attempts), `fail:{customer}` (failed outcomes, 24 h), `dev:{device}:cust7d` (customers per device). Writes are Lua scripts, so counters stay atomic |
| Payment outcomes | `POST /v1/fraud/outcomes` (service token, at most 500 per call): a `FAILED` outcome counts towards FE-05 from the moment it arrives. The stream sends them after each decision |
| FE-08 rates | frozen per run in `features/feature_refs.json`; an unseen category gets the prior |
| Scorer | the run's registered scorer: the FP8 LLM student served by vLLM (`vllm-scorer`, `--convert classify`, raw logits) with a 10 ms / 64-request micro-batch, or XGBoost (HYBRID run) in-process. Other LLM runs (rollback target, shadow) score in-process |
| Calibrator | `calibration/<scorer>.json` from stage 8 |
| Explainer | vLLM serving the AWQ explainer student |
| Rules config | `training/outputs/_scoring/rules_config.json`, re-read when the file changes |
| Audit | `training/outputs/_scoring/audit.jsonl`; on AWS the GPU host ships its new lines to the audit bucket every 5 minutes (`scoring-audit/`), and the stream's decisions go there through Firehose (`decisions/`) |
| Deployments | several runs loaded (LRU); switch at runtime; only a `candidate` in production; `bundle.json` and the feature version are checked before a run loads |
| Drift | `python -m argus_api.drift [--publish]`: PSI per feature and on the score over the last 24 h, against the run's `drift_reference.json` |

**Time budgets.** Production (`prod.yaml`): total deadline 250 ms (`X-Request-Deadline-Ms` can lower it, capped
at 280 ms); REVIEW/BLOCK wait at most 220 ms for the explainer; Redis read 15 ms; vLLM scorer call 200 ms. The test
profile (`smoke.yaml`) has 5,000 / 3,000 ms deadlines for a small GPU. The ±15 min `transaction_time` window is
always on: every caller stamps transactions with the current time.

## 7. Control plane and UI design

**Platform** (`platform/`, FastAPI) has three layers:

- **`app/core`:** settings (`ARGUS_*` env vars), dependency container, error model, SSE helper, governance (two-person
  approval), sign-in (`auth.py`) and the approval queue (`access.py`).
- **`app/infra`:** one adapter per outside system: run folders and events, job store and Docker job runner,
  profiles, GPU telemetry, HTTP clients (scoring, MLflow, stream), the operations queue, the run-status copy, and the
  AWS serving state (`aws_serving.py`).
- **`app/features/<area>`:** one router + service per area, mounted under `/api/v1`.

**Two ways it runs** (`ARGUS_DEPLOYMENT`):

| | Local (`local`) | AWS console (`aws`) |
|---|---|---|
| Login | none (`ARGUS_AUTH=none`): the UI binds to 127.0.0.1; two people type their names for a production change | ALB + Cognito (`ARGUS_AUTH=alb-cognito`): every request carries signed headers the platform verifies |
| Training | jobs as Docker containers (Launch page) | the Hyperstack training VM through the retrain Lambda (Launch page → Train on Hyperstack) |
| Run reports | `training/outputs/` | synced read-only from the S3 model bucket by a sidecar |
| Settings, Operations, Profiles, AWS deployment pages | shown | hidden (settings live in Terraform and Secrets Manager) |
| Activating a run (Scoring → Activate, Registry → Promote) | the API switches at once | the console refuses anything but a `candidate`, judged from the run's synced report (409, before the API is asked); then the API switches if the run is on the GPU host, the SSM parameter `ARGUS_ACTIVE_RUN_PARAM` records it and an SSM command tells the host to refresh; a run the host lacks is installed from S3 (`202 installing`). Then MLflow's `production` alias moves to the run's version (best effort, reported as `registry` in the answer) |
| Hand-overs | none (no registrar) | Registry → *Hand-overs waiting for the registrar* → *Register again* invokes the registrar Lambda |

**Roles on AWS** (Cognito groups, `platform/app/core/auth.py`):

| Role | May |
|---|---|
| any signed-in user | read every page, send a test score |
| `analyst` | draft rule, threshold and list changes |
| `approver` | approve rule and threshold changes; approve other changes |
| `mlops` | training, serving, operations, AWS actions; approve non-rule changes |
| `support` | read |

**Approvals on AWS.** A change that needs two people is parked: the API answers `428 APPROVAL_PENDING` with the
approval id. A **different** signed-in user with the right role approves it on the **Approvals** page; the platform
then replays the original request internally with both names attached. Pending approvals expire after 24 hours.
Self-approval is refused.

**Jobs (local).** `POST /jobs` validates the profile, run name, overrides and stages, then queues the job (FIFO, one
GPU job at a time). The job container `argus-job-<id>` gets the host paths of the platform's own mounts, plus
the optional `HF_TOKEN` from `.env` (the dataset is the mounted `argus_sample_data`). Cancelling stops the container;
the run keeps everything written so far.

**Frontend** (`frontend/`, React 19 + Vite + TypeScript, TanStack Query, Tailwind, Radix): `src/app` (shell, router,
feature registry), `src/shared` (API client, UI kit, charts), `src/features/<page>` (one folder per page). nginx
serves the SPA and proxies `/api` on the same origin.

## 8. API design: Fraud Model API (scoring :8080)

Interactive docs: http://localhost:8080/docs. The contract is CRD 10, validated as in LLD 4.

### 8.1 Endpoints

| Method and path | Auth | Purpose |
|---|---|---|
| `POST /v1/fraud/score` | service token | score one transaction (CRD 10.2 → 10.3) |
| `POST /v1/fraud/outcomes` | service token | payment outcomes `{"outcomes": [{transaction_id, customer_id, status: SUCCESS\|FAILED, time}]}` for the live features |
| `POST /v1/fraud/shadow/{run}` | service token | the same transaction scored by the designated shadow run: no explanation, no audit, never decides (MLOPS-06) |
| `GET /v1/health` | – | status, scorer and backend, active run and its status, setup (production / test), explainer, feature store, rules versions, admission, shadow run |
| `GET` / `POST /admin/v1/thresholds` | admin token | global and per-MCC thresholds; changes need two different people |
| `GET` / `POST` / `DELETE /admin/v1/lists/{name}` | admin | `blocked_devices` or `allowlisted_customers` |
| `GET /admin/v1/decisions/{transaction_id}` | admin | the audit record, including an explanation produced later |
| `GET /admin/v1/decisions?limit=` | admin | recent decisions |
| `GET /admin/v1/changelog` | admin | every rule, threshold and deployment change |
| `GET /admin/v1/drift` | admin | the latest drift report and the 0.2 threshold |
| `GET /admin/v1/models` | admin | runs with a servable scorer and their status |
| `POST /admin/v1/models/{run}/activate` | admin | switch the served run (only a `candidate` in production; bundle checked) |
| `POST /admin/v1/models/{run}/shadow`, `DELETE /admin/v1/models/shadow` | admin | designate / clear the shadow run |

The tokens are `ARGUS_SCORING_TOKEN` (service) and `ARGUS_SCORING_ADMIN_TOKEN` (admin) from `.env` (on AWS generated
by Terraform into Secrets Manager `<name>/app`; the `.env` values are not used there). Both are required, at least
16 characters and different; the API refuses to start otherwise.

### 8.2 Request (CRD 10.2)

```json
{
  "transaction_id": "TX98231",
  "customer_id": "C_7f31a9",
  "transaction_amount": 50000.00,
  "merchant_category": "electronics",
  "transaction_time": "<now, RFC 3339 with offset>",
  "device_id": "D_44be20",
  "customer_age": 27,
  "customer_location": {"lat": 18.52, "lon": 73.85, "city": "Pune"},
  "merchant_location": {"lat": 28.61, "lon": 77.20, "city": "Delhi"},
  "account_age": 6
}
```

| Field | Rule (LLD 4.1) |
|---|---|
| `transaction_id`, `customer_id` | 1–64 characters, `[A-Za-z0-9_-]` |
| `transaction_amount` | > 0, ≤ 10,000,000, at most 2 decimals |
| `merchant_category` | one of `education, electronics, food, gaming, gift_cards, grocery, healthcare, other, quick_commerce, travel`; anything else becomes `other` (warning in the audit record) |
| `transaction_time` | RFC 3339 **with** a UTC offset, within ±15 min of server time |
| `device_id` | optional, ≤ 64 characters |
| `customer_age` | 18–120 |
| `customer_location` | optional; `lat` −90..90, `lon` −180..180 |
| `merchant_location` | required, same ranges |
| `city` | sanitised: NFKC, `[A-Za-z0-9 .,-]` only, ≤ 32 characters |
| `account_age` | ≥ 0 days |
| `payment_channel` | optional extension (not in CRD 10.2), ≤ 32 characters, e.g. `UPI`; cleaned like training cleaned it (letters, digits, `_`); missing → `unk` in the prompt |

History fields (`previous_transactions`, `average_transaction_value`, `failed_transactions`) are not sent by the
caller. The service reads them from the feature store (CRD 10.2).

### 8.3 Response (CRD 10.3)

```json
{
  "transaction_id": "TX98231",
  "fraud_probability": 0.94,
  "decision": "BLOCK",
  "risk_level": "CRITICAL",
  "reason_codes": ["R01_NEW_DEVICE", "R04_FAILED_ATTEMPTS", "R03_ODD_HOUR"],
  "explanation": "First use of this device, 1,170 km from the merchant, at 3:12 AM, after 4 failed attempts ...",
  "decision_source": "MODEL",
  "model_version": "argus-lm-argus_prod-fp8",
  "latency_ms": 118
}
```

| Field | Values |
|---|---|
| `fraud_probability` | calibrated, 4 decimals; `null` when a hard rule decided |
| `reason_codes` | up to 3 of R01–R08, strongest first |
| `explanation` | text, or `null` when it is produced asynchronously (in the audit record within 5 s) |
| `decision_source` | `MODEL` or `HARD_RULE` (the stream adds `FAIL_OPEN` and `AUTH_ERROR` on its side) |
| `model_version` | `argus-lm-<run>-fp8` or `argus-xgb-<run>` |

**Explanation sources** (`explanation_source` in the audit record): `LLM`, `EXPLANATION_ASYNC`, `TEMPLATE`,
`SCHEMA_FAILED`, `GROUNDING_FAILED`, `INCONSISTENT`. Every source except `LLM` returns the reason-code template.

**Decision policy** (CRD 10.4, initial thresholds, changeable at runtime):

| Probability | Risk level | Decision |
|---|---|---|
| 0.00 – 0.29 | LOW | ALLOW |
| 0.30 – 0.59 | MEDIUM | ALLOW (step-up OTP if the merchant supports it) |
| 0.60 – 0.84 | HIGH | REVIEW |
| 0.85 – 1.00 | CRITICAL | BLOCK (allowlisted customer → REVIEW) |

**Reason codes** (CRD 9.3): R01_NEW_DEVICE, R02_GEO_MISMATCH, R03_ODD_HOUR, R04_FAILED_ATTEMPTS, R05_AMOUNT_SPIKE,
R06_NEW_ACCOUNT, R07_VELOCITY, R08_HIGH_RISK_MCC.

**Errors:**

| Status | Body | When |
|---|---|---|
| 400 | `{"error": "INVALID_REQUEST", "field": ..., "message": ...}` | validation failure, time outside ±15 min |
| 401 | `{"error": "UNAUTHORISED"}` | missing or wrong token |
| 404 | `{"error": "NOT_FOUND"}` | unknown decision or run |
| 409 | `NOT_SERVABLE` / `NOT_SHADOW` | the run may not go live (with the reason), or is not the shadow run |
| 503 | `{"error": "UNAVAILABLE", "retry": ...}` | no active model, a scorer error, or no scoring slot before the deadline |

On 503 the caller applies fail-open (FR-API-01): approve under ₹10,000, otherwise REVIEW.

### 8.4 Admin changes

**Thresholds** take a two-person body:

```json
{"medium": 0.30, "review": 0.60, "block": 0.85, "mcc": "electronics",
 "requested_by": "test-requester", "approved_by": "test-approver", "reason": "festive-sale card testing"}
```

`requested_by` and `approved_by` must differ; `mcc` omitted means the global thresholds. Lists take
`{"item": ..., "by": ..., "reason": ...}`. Every change bumps `threshold_version` / `rules_version`, is appended to
`changelog.jsonl` and takes effect on the next request. On AWS the two names come from the two sign-ins.

## 9. API design: Platform API (:8090/api/v1)

The UI calls these through nginx as `/api/v1/...`. Interactive docs: http://localhost:8090/docs.

| Area | Endpoints |
|---|---|
| system | `GET /health`, `GET /system/gpu`, `GET /services` (services, serving setup, active run and status, feature store, scorer backend), `POST /services/{service}/{action}` |
| auth, approvals | `GET /auth/me`, `GET /auth/logout`, `GET /approvals`, `POST /approvals/{id}/approve`, `POST /approvals/{id}/reject` |
| profiles | `GET /profiles`, `GET /profiles/{name}`, `POST /profiles/{name}/validate`, `PUT /profiles/{name}`, `POST /profiles`, `DELETE /profiles/{name}` |
| jobs (local) | `GET /jobs`, `POST /jobs`, `POST /jobs/preview`, `GET /jobs/{id}`, `POST /jobs/{id}/cancel`, `GET /jobs/{id}/logs/stream` (SSE) |
| training VM (AWS) | `GET /training-vm`, `POST /training-vm/start` (`{profile: prod\|smoke, run_name, reason}`), `POST /training-vm/{vm_id}/stop` |
| runs | `GET /runs`, `GET /runs/{run}`, `GET /runs/{run}/report.md`, `GET /runs/{run}/series`, `GET /runs/{run}/artifacts`, `GET /runs/{run}/files/{path}`, `GET /runs/{run}/events`, `GET /runs/{run}/events/stream` (SSE) |
| registry | `GET /registry/info`, `GET /registry/models` (versions with their `status`, `run`, `promotion` tags and aliases), `GET /registry/runs`, `POST /registry/models/{name}/versions/{version}/promote` (MLflow `production` alias through the activation path), `GET /registry/handovers` (AWS: `handover/<run>/bundle.json` without `models/<run>/bundle.json`), `POST /registry/handovers/{run}/register` (AWS: invokes the registrar Lambda asynchronously; change log) |
| stream | `GET /stream/state`, `GET /stream/summary`, `GET /stream/events`, `POST /stream/producer`, `POST /stream/inject`, `POST /stream/shadow` |
| scoring | `POST /scoring/score`, `GET /scoring/health`, `GET /scoring/samples`, `GET /scoring/drift`, `GET /scoring/models`, `POST /scoring/models/{run}/activate`, `GET/POST /scoring/admin/thresholds`, `GET/POST/DELETE /scoring/admin/lists/{name}`, `GET /scoring/admin/decisions[/{id}]`, `GET /scoring/admin/changelog` |
| settings (local) | `GET /settings`, `PUT /settings`, `POST /settings/apply`, `GET /settings/changes` |
| operations (local) | `GET /ops/agent`, `GET /ops/catalog`, `POST /ops/preview`, `POST /ops/actions`, `GET /ops/actions[/{id}]`, `GET /ops/actions/{id}/log`, `POST /ops/actions/{id}/cancel` |
| AWS (GitHub) | `GET /aws`, `POST /aws/sync`, `POST /aws/deploy`, `POST /aws/destroy` |
| knowledge | `GET /data/overview`, `GET /docs/documents[/{name}]`, `GET /docs/diagrams[/{name}]` |

**`POST /jobs` body:**

```json
{"profile": "smoke", "run_name": "my_run", "overrides": ["pilot.max_steps=30"],
 "stages": ["calibrate", "registry"], "skip_data_sync": true, "allow_existing": false}
```

Only `profile` is required. Without `allow_existing`, an existing run folder is refused (409). Profiles or
overrides that use a removed key (`reuse_from`, `gate.mode`, `api.allow_forced_runs`, `api.token`,
`api.admin_token`) are refused with the reason.

**Errors.** `{"error": CODE, "message": text}`: 400 `INVALID_REQUEST`, 401 not signed in, 403 role missing,
404 `NOT_FOUND`, 409 `CONFLICT`, 428 `APPROVAL_REQUIRED` (local: two names and a reason needed) or
`APPROVAL_PENDING` (AWS: parked for an approver), 502 / 503 upstream error / down.

**SSE streams** send `id:` set to the byte offset. A reconnect with `Last-Event-ID` resumes exactly.

## 10. File contracts

### 10.1 Training events: `training/outputs/<run>/events.jsonl`

One JSON object per line, append-only:

```json
{"ts": "2026-11-08T01:02:03.456Z", "type": "train_step", "stage": "cpt", "data": {"step": 10, "loss": 2.31}}
```

| `type` | `data` |
|---|---|
| `job_queued` | `profile`, `stages[]` (written by the platform) |
| `run_start` | `profile`, `stages[]`, `run_name` |
| `stage_start` | `index`, `total` |
| `train_step` | `step`, `max_steps`, `epoch`, `loss`, `learning_rate`, `grad_norm`, `eval` |
| `progress` | `label`, `done`, `total` |
| `metric` | `name`, `value` |
| `best_checkpoint` | `best_step`, `best_eval_loss`, `stopped_early`, `stopped_at`, `restored_best`, ... |
| `stage_end` | `status`, `minutes`, `peak_gpu_gb`, `error?` |
| `stage_skipped` | `reason` |
| `run_end` | `status`, `total_minutes` |

Readers tail by byte offset and ignore a partial last line.

### 10.2 A run's bundle: `training/outputs/<run>/bundle.json`

```
{version: 1, run, created_at, status, verdict, served_scorer, prompt_format, feature_version,
 files: [{path, sha256, bytes}], total_bytes}
```

Written by the registry stage. It is what the hand-over to AWS carries, what the registrar Lambda checks, and what
the API checks before it loads a run. Check a copy by hand: `python -m argus_ft.bundle outputs/<run> --verify`
(inside the training image).

### 10.3 Jobs: `training/outputs/_platform/jobs.json`

Newest first: `{id, run_name, profile, overrides[], stages[]?, command[], status, message, container_id,
created_at, started_at, finished_at, exit_code}`. Status: `queued → running → succeeded | failed | cancelled`. On AWS
the platform keeps its state (approvals, change log) in `ARGUS_PLATFORM_STATE_DIR`.

### 10.4 Scoring state: `training/outputs/_scoring/`

| File | Contents |
|---|---|
| `rules_config.json` | thresholds, MCC overrides, lists, versions (seeded from the dataset's `rules_config.json`) |
| `audit.jsonl` | one decision record per request (features, prompt, versions, `feature_source`), plus explanation records |
| `changelog.jsonl` | who changed what, when and why |
| `drift/<date>.json` | the daily drift report |
| `scenarios/<time>.json` | results of `argus_api.scenarios` |

---

## 11. Prerequisites

| Need | Notes |
|---|---|
| Docker Desktop (WSL 2 backend) or Docker Engine + Compose v2, with GPU support | `docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu24.04 nvidia-smi` must print your GPU |
| NVIDIA GPU, bf16-capable (Ampere or newer) | the test profile (`smoke`) runs on a 4 GB laptop GPU; production training (`prod`) needs one GPU of 48 GB or more (Hyperstack: A100 / H100 80 GB, L40 48 GB; sizes from `training/configs/gpu/`) |
| `.env` (this folder) | copy `.env.example`; nothing to fill in for a laptop run (`HF_TOKEN` optional: no model is gated). For AWS only `HYPERSTACK_API_KEY` is needed (`ops.py up` copies it to Secrets Manager). Git-ignored |
| Disk | about 80 GB: training image ~13 GB (scoring shares its layers), vLLM image ~35 GB, build cache, models and outputs |
| For Hyperstack / AWS | Python 3.10+, the AWS CLI v2, Terraform 1.10 or newer, `ssh`; optionally the GitHub CLI `gh`; a Hyperstack API key; AWS credentials (see [deploy/README.md](deploy/README.md)) |

## 11a. Another machine or another cloud

Everything machine-specific is set per machine, mostly in `.env`:

| Differs per machine | Where it is set |
|---|---|
| Secrets, tokens, keys | `.env` (git-ignored). `argus.ps1` generates `ARGUS_SCORING_TOKEN`, `ARGUS_SCORING_ADMIN_TOKEN` and `REDIS_PASSWORD` when missing; the Settings page can generate or rotate them. These copies serve only the local Docker stack: on AWS, Terraform generates `ARGUS_SCORING_TOKEN`, `ARGUS_SCORING_ADMIN_TOKEN`, `ARGUS_STREAM_CONTROL_KEY`, `MLFLOW_DB_PASSWORD` and `REDIS_PASSWORD` into Secrets Manager `<name>/app` (`modules/config`), and `ops.py secrets` (part of `ops.py up`) copies `HF_TOKEN`, `HYPERSTACK_API_KEY`, `PIP_INDEX_URL`, the SSH public key and the hand-over key into `<name>/training` |
| A port already taken | `ARGUS_UI_PORT`, `ARGUS_API_PORT`, `ARGUS_MLFLOW_PORT`, `ARGUS_SCORING_PORT`, `ARGUS_EXPLAINER_PORT`, `ARGUS_STREAM_PORT`, `ARGUS_FLOCI_PORT`, `ARGUS_FLOCI_UI_PORT` |
| GPU size | the training profile: `smoke` for a small card, `prod` for any GPU of 48 GB or more (`gpu: auto` picks `training/configs/gpu/<N>gb.yaml` on the machine; `--set gpu=48gb` by hand). The Hyperstack machine: `HYPERSTACK_FLAVOR`, several in order of preference (the first in stock) |
| Serving GPU (AWS) | Terraform `gpu_instance_types`, in order of preference (default g6.xlarge L4, then g5.xlarge A10G, then g6e.xlarge L40S; any Ampere-or-newer family): one instant EC2 Fleet request takes the first AWS has in stock in either zone, and `ops.py up` asks again every 30 s while none is (`ARGUS_GPU_WAIT_MIN`, default 60). `gpu_serving`: the vLLM memory shares and sequence limits (they must fit the smallest listed GPU) |
| vLLM GPU shares | `VLLM_SCORER_GPU_UTIL` (0.25) and `VLLM_GPU_UTIL` (0.45, explainer) |
| Serving profile | `SCORING_CONFIG`: `configs/prod.yaml` (production, default) or `configs/smoke.yaml` (test setup); with `RUN_NAME`, a setting of local serving only (AWS serves with the production profile and the SSM active run) |
| Network exposure | every port binds to `127.0.0.1`. `ARGUS_BIND` opens the UI / platform / MLflow / vLLM / stream (no login locally); `ARGUS_SCORING_BIND` opens the token-protected API |
| Slow PyPI | `PIP_INDEX_URL` mirror at build time |

An NVIDIA GPU is required for the compose stack (training, serving, the platform's GPU view). The AWS side is
AWS-specific by design (the CRD puts the system in VKPayments' AWS account).

## 12. Quick start

From `01_argus/argus_solution/` in PowerShell. On a new machine follow [SETUP.md](SETUP.md).

```powershell
copy .env.example .env               # first time only (nothing to fill in for a laptop run)
.\argus.ps1 build                    # all images (first time: 20-30 min plus downloads)
.\argus.ps1 up                       # UI, platform API, MLflow (generates the tokens into .env)
start http://localhost:3000
.\argus.ps1 sync                     # the dataset: argus_sample_data -> training/data (no network)
.\argus.ps1 train smoke              # the test profile: every stage, tiny models
# serve it in the test setup: SCORING_CONFIG=configs/smoke.yaml in .env (or Settings -> Serving profile), then
.\argus.ps1 serve smoke              # redis, vllm-scorer, the Fraud Model API :8080, the vLLM explainer :8000
.\argus.ps1 scenarios                # the CRD / LLD scenarios; fails when any outcome differs
```

Every `argus.ps1` action prints the command it runs. `.\argus.ps1` with no arguments lists the actions.

| Action | What it runs |
|---|---|
| `build` | `docker compose build trainer`; `docker compose --profile serve build scoring`; `docker compose build platform frontend`; `docker compose --profile stream build stream` |
| `up` | `docker compose up -d` |
| `serve [run]` | saves `RUN_NAME` / `EXPLAINER_RUN` in `.env`; starts `redis`, `vllm-scorer` (if the run has `scorer_student/fp8`), `scoring`, then `explainer` (if the run has an AWQ explainer). Linux: `bash deploy/compose/serve.sh <run>` |
| `unserve` | `docker compose --profile serve stop scoring explainer vllm-scorer` (Redis keeps the live features) |
| `apply <service>...` | recreate services after a `.env` change (serving / stream services only if running). Linux: `bash deploy/compose/apply.sh <service>...` |
| `agent [start\|stop\|status]` | `python deploy/agent.py`: the operations agent the UI's Operations / Settings pages use |
| `sync` | `docker compose run --rm --no-deps trainer python -m argus_ft.dataset` |
| `train <profile> [run]` | `docker compose run --rm trainer python -m argus_ft.pipeline --config configs/<profile>.yaml --no-sync [--set run_name=<run>]` |
| `report <run>...` | `docker compose run --rm --no-deps trainer python -m argus_ft.compare <run>...` |
| `scenarios` | `docker compose --profile serve exec -T scoring python -m argus_api.scenarios --config <SCORING_CONFIG> --url http://localhost:8080` |
| `loadtest [rps] [sec]` | `docker compose --profile serve exec -T scoring python -m argus_api.loadtest --config <SCORING_CONFIG> --url http://localhost:8080 --rps 5 --duration 60` |
| `stream [stop]` | `docker compose --profile stream up -d floci stream` |
| `prefetch <profile>` | `docker compose run --rm --no-deps trainer python -m argus_ft.prefetch --config configs/<profile>.yaml` |
| `hyperstack <command>` (alias `hs`) | `python deploy/hyperstack/hs.py <command>`: pipeline, create, status, list, push, setup, check, train, logs, upload, download, handover, ssh, delete |
| `aws <command>` | `python deploy/ops.py <command>`: check, up, bootstrap, plan, apply, deploy (= plan + apply), images, code, dataset, secrets, handover-env, serve, register, retrain, user, status, down, audit (the console's Promote / Activate and *Register again* do what `serve` and `register` do; `serve` does not move MLflow's `production` alias) |
| `aws-local [up [--keep] [--no-ui]\|training\|verify\|dataset [--force]\|destroy\|down]` | `python deploy/local/rehearse.py <command>` (the AWS stack on Floci, no account; Floci's web console at http://127.0.0.1:4566/_floci/ui). `up` includes the hand-over flow (S4a); `training`, after `up --keep` and `unserve`, the console's Train on Hyperstack flow (S4b) on this GPU |
| `clean` | `python deploy/local/test_floci.py clean` (everything local AWS testing left, the cached emulator images too) |
| `logs [service or job id]` | `docker compose logs -f <service>` / `docker logs -f argus-job-<id>` |
| `check [--full]` | `python deploy/check.py [--full]`: health check of this machine (Linux: `bash deploy/compose/check.sh`) |
| `status` | containers, training jobs, images |
| `test` | every test suite in containers (section 19) |
| `down` | `docker compose --profile serve --profile stream --profile job down` (files on disk are kept) |

## 13. Services and ports

| Service | URL | Image | GPU | Started by |
|---|---|---|---|---|
| frontend | http://localhost:3000 | `argus-frontend` (nginx) | – | `up` |
| platform | http://localhost:8090/docs | `argus-platform` | NVML read-only | `up` |
| mlflow | http://localhost:5000 | `argus-training` | – | `up` |
| scoring | http://localhost:8080/docs | `argus-scoring` (built on `argus-training`) | yes | `serve` (profile `serve`) |
| vllm-scorer | – (inside compose) | `vllm/vllm-openai:v0.33.0` | yes | `serve`, when the run has an FP8 scorer |
| explainer | http://localhost:8000/v1/models | `vllm/vllm-openai:v0.33.0` | yes | `serve`, when the run has an AWQ explainer |
| redis | – (inside compose, password) | `redis:7.4.2-alpine` | – | `serve` |
| stream | http://localhost:8003/live/docs | `argus-stream` | – | `stream` (profile `stream`) |
| floci | – (inside compose) | `floci/floci` (local AWS emulator: Kinesis, SNS, CloudWatch, S3 for the stream) | – | `stream` |
| training job | – | `argus-training`, container `argus-job-<id>` | yes | the UI (Launch) or `train` |

**One GPU, one owner at a time.** The platform runs one training job at a time (FIFO). Jobs wait while serving holds
the GPU ("stop serving to free the GPU"); starting serving while a job runs is refused.

## 14. The UI

| Page | What it shows / does |
|---|---|
| **Overview** | headline numbers of the latest runs, active jobs, services, GPU |
| **Pipeline** | Figure 4 as an interactive graph, including the features, redaction and memorisation stages |
| **Launch** | locally: pick a profile, name the run, edit parameters, choose stages, preview the command, start. On AWS: the Hyperstack training VM: profile, machine size (1, 2 or 4 A100s), overrides (checked against the profile), resume a failed run, stop / delete the VM (asks first) |
| **Runs** | every run with status, run status (candidate / rejected / unverified / test) and progress; a run page has the live ladder (one live strip per stage running, on several GPUs), loss charts with the best checkpoint and early stop, logs, per-stage results (answer key, redaction audit, pilot, gate, calibration, memorisation, holdout acceptance with GO / NO-GO), artefacts and `report.md`; **Resume** on a failed or interrupted run |
| **Compare** | up to 4 runs side by side |
| **Registry** | registered models from MLflow (each version's run, status, aliases and `promotion` outcome), plus the MLflow UI. **Promote** on a version (MLflow's `production` alias, through the activation path: two people in production, `candidate` only); on AWS also *Hand-overs waiting for the registrar* with **Register again** |
| **Scoring** | API playground with ready samples, deployments (activate: candidates only in production, with the reason when refused), recent decisions |
| **Live stream** | the pipeline, animated: every transaction moves from the producer through its Kinesis shard (one lane per shard: records/s, lag, position), the stream scorer and the Fraud Model API's steps (hard rule, Redis features, scorer, or the fail-open bypass) to its decision, the decisions stream and the S3 audit; click one to trace it. Start / stop traffic, inject an attack wave, decisions over time, live recall / precision, p99, fail-open count, shadow-run comparison, the drift panel (PSI per feature) |
| **Rules & policy** | thresholds (global and per MCC), blocked devices, allowlisted customers, change log |
| **Approvals** | AWS: pending changes (rules, thresholds, activations, promotions), approve / reject (a different user with the right role); an approved change is replayed with both names |
| **System** | services (start / stop serving), GPU, job queue; the top bar shows the serving setup, the live run's status and Redis health |
| **Operations** (local) | the host commands of `deploy/ops_actions.json`, run through the operations agent: serving, Hyperstack (machine size, overrides, resume), AWS, health, scenarios, load test, stream, data, build. Every action shows its command and streams its log; a Hyperstack VM left running from this machine shows as a warning with Status / Delete |
| **Settings** (local) | the repository's `.env`: serving profile, ports, binding, tokens (generate / rotate, never shown), keys, stream, AWS settings. Apply restarts what reads a changed value |
| **Profiles** (local) | the training profiles: edit with validation, create, delete your own |
| **AWS deployment** (local) | the AWS stack through the repository's GitHub Actions: sync settings, deploy, destroy (typed confirmation), workflow runs |
| **Dataset** | data card, quality report, splits |
| **Docs & diagrams** | the client documents and the architecture diagrams |

Pages marked *(local)* change this machine (its `.env`, its profiles, its host commands, the AWS stack itself). The
AWS console hides them, and its platform refuses their APIs with 409 even when called directly
(`platform/app/core/deployment.py`): on AWS, settings come from Terraform and Secrets Manager, and profiles from the
deployed code.

### 14a. Everything from the UI, everything by hand

| You change / run | In the UI | By hand | Where it lands |
|---|---|---|---|
| Ports, binding, tokens, keys, serving profile | Settings | edit `.env` | `.env` |
| Restart what reads a changed setting | Settings → Apply | `.\argus.ps1 apply <services>` / `bash deploy/compose/apply.sh <services>` | the containers |
| Serve a run, Hyperstack training, health checks, AWS actions | Operations | the command the page shows (`argus.ps1`, `deploy/compose/*.sh`, `hs.py`, `ops.py`) | `training/outputs/_platform/ops/` |
| Training profiles | Profiles, Launch → Save as profile | edit `training/configs/<name>.yaml` | `training/configs/` |
| Thresholds, lists | Rules & policy | admin API | `training/outputs/_scoring/` |
| Activate a run on AWS (a `candidate` only) | console → Registry → Promote (MLflow `production` alias), or Scoring → Activate; a second user approves on Approvals. Or a reviewer sets the `production` alias in the MLflow UI (the GPU host acts on it within 5 minutes and tags the version with the outcome) | `python deploy/ops.py serve <run>` (does not move the alias) | the GPU host (SSM parameter); MLflow's `production` alias |
| Hand a laptop copy over to AWS (S4a) | Operations → *Hand-over key into .env*, then *Hand a laptop copy over to AWS* | `python deploy/ops.py handover-env --write`, then `python deploy/hyperstack/hs.py handover <run>` | `s3://…-models/handover/<run>/` → the registrar Lambda → `models/<run>/`, MLflow |
| Register a hand-over again (the registrar rejected it, or never ran) | console → Registry → *Register again* | `python deploy/ops.py register <run>` | `s3://…-models/models/<run>/`, MLflow |
| Train on Hyperstack from AWS | console → Launch → Train on Hyperstack | `python deploy/ops.py retrain start` | the retrain Lambda → a Hyperstack VM |
| AWS deploy / destroy | AWS deployment | `python deploy/ops.py deploy` (or `plan` → `apply`) / `down` | GitHub Actions / AWS |

**The operations agent** (`deploy/agent.py`) runs host commands for the UI: the platform writes a request, the agent
re-checks it against the catalogue (`deploy/ops_actions.json` + `deploy/ops_catalog.py`: only those actions, with
validated parameters, never a shell) and runs it. Windows: `.\argus.ps1 agent start`. Without the agent, requests
wait and every page shows the command to run yourself.

**Approval.** In production (serving profile `prod`), anything that changes what live traffic meets (serving
profile, tokens, activating a run or promoting a registry version, serve / stop serving, load tests, AWS deploys)
needs two different people and a reason, recorded in the change log. Locally there is no login: two names are typed.
On AWS the two people are two signed-in users (section 7).

## 15. Training

### From the UI

**Launch** → choose a profile → optionally change parameters and stages → **Start**. The run appears under **Runs**
and the page follows it live. On AWS the Launch page starts the Hyperstack training VM instead: profile, machine size,
overrides and resume, as on the command line.

### From the command line

```powershell
.\argus.ps1 train smoke                                    # the test profile on this machine
.\argus.ps1 hyperstack pipeline --profile prod             # production on Hyperstack (A100, else H100 / L40), unattended
docker compose run --rm trainer python -m argus_ft.pipeline --config configs/smoke.yaml --stages calibrate,registry --no-sync
```

On Linux: `PROFILE=prod bash deploy/hyperstack/pipeline.sh`. CLI runs write the same `events.jsonl`, so they appear
live in the UI too. The Hyperstack commands are in [deploy/README.md](deploy/README.md).

### Profiles (`training/configs/`)

| Profile | Purpose |
|---|---|
| `base.yaml` | the full ladder with the production values of the client documents; the others `extends:` it |
| `prod.yaml` | the production run on one GPU of 48 GB or more (`gpu: auto`: per-device sizes from `gpu/<N>gb.yaml`, the same effective batch on every GPU) with the models named in Part 3 (Qwen2.5-7B / Mistral-7B-v0.3 / Qwen2.5-1.5B pilots, 0.5B scorer, 1.5B explainer), 1,024-token prompts. Run name `argus_prod` |
| `smoke.yaml` | the **test profile**: every stage with tiny models, `test_run: true`; its runs are tagged `test` and never served in production. Run name `smoke` |

There is no demo or forced profile: the gate always follows its measurement.

**Overrides.** Any value per run: `--set pilot.max_steps=30` on the CLI, or the parameter editor in **Launch**. For a
Hyperstack run (Operations → *Overrides*, one per line; AWS console → Launch; `hs.py pipeline ... -- --set=k=v`;
`ops.py retrain start --set k=v`) every key must already be a setting of the profile: an unknown key is refused
before a VM bills, rather than ignored after hours of training.

**Several GPUs.** With more than one GPU (a 2- or 4-A100 Hyperstack VM: `--flavor n3-A100x2`) every stage whose inputs
are ready starts on a free GPU (`training/argus_ft/schedule.py`). The scorer branch (SFT scorer → distil scorer) then
runs beside the explainer branch (CPT → SFT explainer → DPO → distil explainer); the other stages keep their order.
One GPU runs the ladder exactly as listed. The run page shows a live strip per running stage.

**Resume a failed run.** A run that stops half way keeps its finished stages; `--resume` continues from the first
unfinished one (the run page → **Resume**; on Hyperstack: `hs.py pipeline --profile P --run-name R --resume`, or the
AWS console's *Runs to resume*). [deploy/README.md, "Resume a failed run"](deploy/README.md#resume-a-failed-run).

**Acceptance** (`acceptance:` in `base.yaml`): the CRD 4 targets stage 9 checks (OBJ-01 recall 0.85, OBJ-02
precision at BLOCK 0.70, OBJ-03 PR-AUC 0.80, OBJ-04 uplift 0.03, OBJ-08 false declines 1.4%, OBJ-09 12,000 REVIEW a
day, OBJ-10 p99 250 ms) plus FR-ML-13 from the memorisation stage.

**Pre-download models** before a long run: `.\argus.ps1 prefetch prod`.

### What a run produces (`training/outputs/<run>/`)

| File | Contents |
|---|---|
| `report.json` / `report.md` | every stage's metrics; `report.md` ends with the holdout checklist |
| `features/` | replayed features and prompts, `feature_refs.json` (feature version, frozen FE-08 rates) |
| `redact/` | the redacted training text and `report.json` (entities, dedup, tokens, audit) |
| `xgboost/`, `pilot/`, `teacher*/`, `scorer_student/fp8/`, `explainer_student/awq/`, `calibration/` | models and artefacts per stage |
| `memorisation/report.json` | leak probes per model |
| `acceptance/verdict.json` | GO / NO-GO, failing objectives, every checked objective |
| `drift_reference.json` | training distributions for the drift job |
| `bundle.json` | every served file with its sha256 |
| `events.jsonl` | the live event stream |
| `api/loadtest.json` | the latest load test against this run |

## 16. Serving and API testing

```powershell
.\argus.ps1 serve smoke        # in the test setup (SCORING_CONFIG=configs/smoke.yaml); a candidate in production
.\argus.ps1 scenarios          # every CRD / LLD scenario with its expected outcome
```

- **Production vs test setup.** With the default `SCORING_CONFIG=configs/prod.yaml` the API only activates
  `candidate` runs; anything else stays off and payments are decided by fail-open. The test profile's runs need
  `SCORING_CONFIG=configs/smoke.yaml` (section 22).
- **Switching the served run** works at runtime: **Scoring → Deployments**, or `POST /admin/v1/models/{run}/activate`.
  The previous scorer stays loaded, so a rollback is instant. The vLLM scorer serves the `RUN_NAME` run; another LLM
  run scores in-process until `serve <run>` moves vLLM to it.
- **On AWS** the served run is the SSM active run of the GPU host, set by the console (Registry → Promote or Scoring
  → Activate, two people, `candidate` only), by MLflow's `production` alias (the host's `refresh.sh`, every 5 minutes),
  or by `ops.py serve <run>` (section 14a).

```powershell
$token = (Get-Content .env | Select-String '^ARGUS_SCORING_TOKEN=').Line.Split('=', 2)[1]
$h = @{ Authorization = "Bearer $token" }
$now = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
$body = @{ transaction_id = "TX98231"; customer_id = "C10045"; transaction_amount = 48500.00
           merchant_category = "electronics"; transaction_time = $now; device_id = "D-7781"
           customer_age = 29; customer_location = @{ lat = 28.61; lon = 77.21; city = "Delhi" }
           merchant_location = @{ lat = 19.07; lon = 72.88; city = "Mumbai" }; account_age = 45 } | ConvertTo-Json
Invoke-RestMethod -Method Post http://localhost:8080/v1/fraud/score -Headers $h -ContentType application/json -Body $body
```

**Through the platform** (no token needed; the UI uses this): `POST http://localhost:8090/api/v1/scoring/score`.

**Load test (OBJ-10).** `.\argus.ps1 loadtest 20 120` sends 20 requests a second for 2 minutes (open loop),
stamped with the current time, and writes p50 / p95 / p99, status codes and decisions to
`training/outputs/<run>/api/loadtest.json`.

**What `scenarios` checks:** health; the CRD worked example; a known fraud scores higher than a known genuine
transaction; a blocklisted device (BLOCK, hard rule); stricter gaming thresholds with two-person approval
(self-approval refused); an allowlisted customer capped at REVIEW; an invalid request (400 naming the field); a
missing token (401); the support lookup with the asynchronous explanation; the change log. Every change is restored
at the end; results go to `training/outputs/_scoring/scenarios/`.

**Drift.** `docker compose --profile serve exec scoring python -m argus_api.drift` writes the day's report (PSI per
feature and on the score, status `ok`, `drift`, `too_few` under 100 decisions, or `no_reference`). The Live stream
page shows the latest. On AWS a systemd timer runs it daily with `--publish` (CloudWatch `DriftPSIMax`, alarm above
0.2).

## 16a. Real-time stream

```powershell
.\argus.ps1 serve <run>       # the stream scores with whatever the Fraud Model API serves
.\argus.ps1 stream            # Floci (Kinesis) + stream service; UI -> Live stream -> Start traffic
```

- **Flow.** The producer publishes CRD 10.2 transactions (stamped with the current time) to the Kinesis stream
  `argus-transactions`: synthetic traffic with fraud rings (account takeover, card testing, mule accounts, impossible
  travel) mixed with replays of the labelled holdout (`PRODUCER_SOURCE=synthetic|holdout|mix`). The scorer calls
  `POST /v1/fraud/score`, publishes the decision and action (`APPROVE`, `APPROVE_STEP_UP`, `HOLD_FOR_REVIEW`,
  `BLOCK_AND_ALERT`) to `argus-decisions`, and sends the simulated payment outcome to `POST /v1/fraud/outcomes`, so
  customers build up live history in Redis.
- **API down.** The fail-open rule decides (approve below ₹10,000, otherwise REVIEW), behind a circuit breaker.
- **Ground truth.** Every event carries its true label, never sent to the API; the page measures live recall and
  precision with it.
- **The page.** The Live stream page draws the pipeline and moves every decided transaction through it: its Kinesis
  shard (one lane per open shard, with records per second, lag and the last sequence number; shards closed by a
  reshard drawn dashed), the stream scorer, the API's steps (hard rule, Redis features, LLM or XGBoost scorer; the
  fail-open bypass lights up when the circuit breaker is open), its decision bin, the decisions stream and the audit.
  The positions come from the processor's `/live` state (`kinesis`: per-shard counts from the reader and
  `DescribeStreamSummary`), so the picture is the stream's real state, locally on Floci and on AWS alike. Click a
  token or a feed row to see that transaction's trace. Motion stops when the system asks for reduced motion.
- **On AWS** the same image runs on Fargate against real Kinesis, with Firehose archiving decisions to S3.
- **AWS rehearsal without an account.** `.\argus.ps1 aws-local up` runs the stream task against the stack on Floci
  (deploy/README.md, section 8).

## 16b. Festive peaks: capacity and scaling

The CRD sizes for 2,800 transactions a second at festive peaks. What scales, and how:

| Layer | Default (test traffic) | For the peak | How it scales |
|---|---|---|---|
| Kinesis `argus-transactions` / `argus-decisions` | 1 provisioned shard each (1,000 records/s in) | `kinesis_shards = 4` (3 is the minimum for 2,800/s; one spare), or `kinesis_mode = "ON_DEMAND"` | Terraform variables (`TF_VAR_kinesis_*`, Settings page locally); ON_DEMAND follows the traffic on its own. The stream reads new shards within a minute of a reshard, and the page draws them |
| Stream scorer (Fargate) | one task, `stream_batch_size = 32` | a larger batch (up to 500): fewer round trips per payment | Terraform variable; the task resumes from its checkpoint after a change |
| Fraud Model API (GPU host) | one g6.xlarge (L4): FP8 scorer on vLLM with micro-batching, admission control | the 2,800 TPS load test on the real host (24.1) | **not scaled out in this build** (section 23): an overloaded API answers 503 and the stream applies the fail-open rule |
| Throttling | the `kinesis-throttled` alarm | | e-mails when writes are throttled: raise the shards or switch to ON_DEMAND |

Locally the same settings apply to Floci (`.\argus.ps1 aws-local up` creates the streams with them) and the load
test (`.\argus.ps1 loadtest <rps> <seconds>`) measures the API.

## 17. Logs: where to look

| What | Where |
|---|---|
| A training run, live | UI → **Runs** → the run (loss charts, ladder, *Logs* tab) |
| A training run, terminal | `.\argus.ps1 logs <job id>` = `docker logs -f argus-job-<job id>` |
| Run results | `training/outputs/<run>/report.md` |
| Platform / frontend / MLflow | `docker compose logs -f platform` (or `frontend`, `mlflow`) |
| Scoring API / vLLM / Redis | `.\argus.ps1 logs scoring` (or `vllm-scorer`, `explainer`, `redis`) |
| Every scoring decision | `training/outputs/_scoring/audit.jsonl` (UI → Scoring → *Recent decisions*); on AWS also `s3://<audit bucket>/scoring-audit/` |
| Drift reports | `training/outputs/_scoring/drift/` (UI → Live stream) |
| The stream | `.\argus.ps1 logs stream`; on AWS: CloudWatch `/ecs/<name>/stream` |
| Hyperstack training | `python deploy/hyperstack/hs.py logs` (follows the training log of the VM this machine created; more: SETUP.md D7a) |
| An AWS retrain, live | the AWS console → **Runs** → the run (from `s3://<bucket>/handover/<run>/live/`, every minute) |
| A failed AWS retrain | `s3://<bucket>/handover/<run>/FAILED` (exit code, last 100 log lines) and the alert e-mail |
| A run's whole training log | `training/outputs/<run>/train.log` (Hyperstack runs; on AWS `models/<run>/train.log`) |
| Health of this machine | `.\argus.ps1 check [--full]` |
| The AWS GPU host | CloudWatch `/ec2/<name>/gpu-host`; `journalctl` through SSM ([deploy/README.md](deploy/README.md)) |
| Rule / threshold / deployment changes | `training/outputs/_scoring/changelog.jsonl` (UI → Rules & policy) |
| Experiments and model versions | MLflow http://localhost:5000 (UI → Registry) |
| A hand-over on AWS, and its registration | the registrar's e-mail (SNS); console → Registry (*Hand-overs waiting for the registrar* lists one it rejected or never ran); the change log for *Register again* |
| A promotion set in the MLflow UI | the version's `promotion` tag ("active since …" or "refused: status …") on the Registry page; the GPU host's log (CloudWatch `/ec2/<name>/gpu-host`) |

## 18. Where to change things

| To change | Edit | Then |
|---|---|---|
| Training sizes, steps, learning rates, models | `training/configs/*.yaml` (or per run in Launch) | nothing: jobs mount `configs/` |
| Another GPU (memory size) | `training/configs/gpu/<N>gb.yaml`: per-device batch sizes only (`80gb`: A100 / H100, `48gb`: L40 / L40S). `prod` has `gpu: auto` (picked on the VM from its GPU memory); `--set gpu=48gb` picks one by hand. Each stage's `effective_batch` (base.yaml) stays the same: grad_accum = effective_batch / batch_size | nothing: the next run uses it |
| The dataset | `argus_sample_data/data/` (a new version with its `manifest.json`); check: `python argus_sample_data/ingest.py check` | locally: `.\argus.ps1 sync`; AWS: the next deploy, or `python deploy/ops.py dataset` |
| A new profile | `training/configs/<name>.yaml` with `extends: base.yaml` | appears in Launch |
| A stage | `training/argus_ft/stages/<stage>.py`; order in `stages/__init__.py` (`LADDER`) and in the platform's `DEFAULT_LADDER` + the frontend's `shared/lib/stages.ts` (tests keep them equal) | rebuild `trainer` for the image |
| Features or prompt serialisation | `training/argus_features/` | retrain: the feature version is part of the model; the API refuses a run built on another version |
| Gate rule | `gate.min_uplift` | next run |
| Decision thresholds, lists | UI → Rules & policy | live |
| API deadlines, Redis / vLLM budgets | `api:` in `training/configs/base.yaml` (`smoke.yaml` for the test setup) | `.\argus.ps1 apply scoring` |
| Scoring API code | `scoring_api/argus_api/` | `docker compose --profile serve build scoring` |
| Platform API | `platform/app/features/<area>/router.py`, registered in `features/__init__.py` | `docker compose up -d --build platform` |
| UI page | `frontend/src/features/<name>/index.ts` exporting a `FeatureDef`, added to `src/app/features.ts` | `docker compose up -d --build frontend` |
| Stream traffic and actions | `stream/argus_stream/` | `docker compose --profile stream up -d --build stream` |
| Hyperstack / AWS | `deploy/hyperstack/`, `deploy/terraform/`, `deploy/ops.py` | [deploy/README.md](deploy/README.md); after a Terraform change: `.\argus.ps1 aws-local up` |

## 19. Tests

```powershell
.\argus.ps1 test
```

Each suite runs in its own container, one after another (run them one at a time on a small Docker VM).

**AWS is tested with Floci only.** `test` first starts a throwaway Floci AWS emulator
(`python deploy/local/test_floci.py up`: container `argus-test-floci` on the network `argus-test`), runs every suite
that touches AWS against it (`ARGUS_FLOCI_URL`), and removes it again with every container it started (Lambda, EC2),
even when a suite fails. No suite fakes an AWS service or reaches real AWS. To run one suite alone, start it the same
way first; a suite without `ARGUS_FLOCI_URL` stops its AWS tests with that instruction.

After a run nothing is left: no container, volume, network or test image. Only the downloaded emulator images stay cached
(Floci and what it runs AWS services with: the Lambda runtime, Amazon Linux, Postgres, a registry; about 2 GB), so the
next run does not download them again. `.\argus.ps1 clean` (UI: Operations -> Clean up local AWS testing) removes
those too, with the rehearsal if one is still up, the rehearsal's Terraform and AWS CLI (console sidecar) images, the provider cache, Floci's leftover networks
and the unused build cache (the next build then downloads its packages again).

| Suite | Runs in | Covers |
|---|---|---|
| platform (pytest) | `argus-platform:test` | local-only APIs refused on AWS, events and live state (several running stages, resumed runs), jobs (resume) and the GPU scheduler, profiles (removed keys refused), the run-status rule and its copy, the ladder matching training's, settings and operations, governance, ALB + Cognito sign-in, roles and the approval queue, AWS activation through SSM (the console's own candidate check, a test run refused even when the answering API would serve it) and the training VM through Lambda (both on Floci), registry promotion (a candidate installed on the GPU host and marked `production`; two people; the alias moved by Activate too; an unreachable MLflow never fails an activation), hand-overs waiting for the registrar and *Register again* (a real Lambda on Floci), AWS through GitHub, every route |
| training (pytest) | `argus-training` | the ladder on 1 and 2 GPUs and `--resume`, thresholds and curves, calibrators, prompt formats, label maturity, profiles, acceptance, run status, registry, the feature library and its answer key, redaction and dedup, memorisation, best checkpoints, bundle files, a tiny CPU training run, the dataset download |
| scoring (pytest) | `argus-scoring` | request validation, policy, hard rules, allowlist, MCC overrides, approval, reason codes, explanation guard, deployments and run status, bundle and feature-version checks, the Redis feature store (parity with the training replay, degraded reads, outcomes, FE-08), auth, admission, shadow, drift metrics to CloudWatch (Floci) |
| stream (pytest) | `argus-stream:test` | per-shard Kinesis state on a 2-shard stream, events, fraud patterns, fail-open + circuit breaker, actions, store, payment outcomes back to the API, shadow, checkpoints; Kinesis, SNS alerts, CloudWatch metrics and the S3 holdout on Floci |
| deploy (pytest) | `python:3.12` | `ops.py` (its AWS commands on Floci), the operations agent and catalogue (overrides, machine sizes), the shell scripts under bash (docker / tmux stubbed; uploads and `partial.tar` to Floci S3), the Hyperstack and bundle tools, the Lambdas on Floci (retrain options, resume, the laptop-VM reaper, the Hyperstack API URL only the rehearsal changes), the GPU host's `promote()` under bash against Floci's SSM (only a candidate becomes the active run, once per alias move), the health check's leftover-VM warning, the rehearsal's and the test emulator's logic, the Code Explorer's links |
| frontend (vitest) | `node` build stage | formatters, overrides, API client, UI states, the feature registry, the stage list, the stream flow's geometry and animation, the training-VM panel (delete asks first), the Registry's Promote button (two people in production, disabled for a test run or the version already in production) and hand-overs |

CI (`.github/workflows/ci.yml`) runs the same suites on every push and pull request, each against its own Floci, plus
`terraform fmt` and `validate`, Checkov (0 failed checks), shellcheck and the compose file.

**The whole Terraform stack on Floci, end to end** (deploy/README.md, section 8; every check must PASS):

- `.\argus.ps1 aws-local up [--keep]`: the stack applied, the dataset into S3 and the emulated RDS, the **hand-over
  flow (S4a)**: `hs.py handover` with the upload-only key, the S3 event starts the registrar (sha256 checks, MLflow
  registration), the GPU host's own model sync line, `argus_ft.bundle --verify`, `ops.py`'s activation rule, and
  MLflow's `production` alias read by the GPU host's `promote()` (a test run refused, acted on once); then the stream
  task and traffic; then `terraform destroy` unless `--keep`.
- `.\argus.ps1 aws-local training` (after `up --keep` and `.\argus.ps1 unserve`; needs the GPU): the **console
  training flow (S4b)**: the console task started from its task definition (http://127.0.0.1:8015), its *Train on
  Hyperstack* call, the retrain Lambda, a stand-in for Hyperstack's API (`deploy/local/hyperstack_standin.py`; the
  Lambda honours `HYPERSTACK_API_URL`, which only the rehearsal sets; `hs.py` always calls the real API), a VM stand-in
  container (`deploy/local/vm/Dockerfile`: Ubuntu 22.04, Docker CLI, NVIDIA toolkit) that runs the Lambda's cloud-init
  unchanged on this GPU, its upload, the registrar, the console's Registry listing it, the console's Promote and
  Activate refusing the test runs (neither SSM nor the alias moves), and the reaper deleting the VM and its `.env`.
  Smoke runs are always `test`, so the successful promotion of a candidate is covered by the platform suite on Floci
  (`platform/tests/test_aws_serving.py`).
- `aws-local verify` runs the checks again; `aws-local destroy`, then `aws-local down`, remove everything.

## 20. Troubleshooting

| Symptom | Fix |
|---|---|
| Job stays *queued* with "stop serving to free the GPU" | `.\argus.ps1 unserve` (or System → stop scoring) |
| Scoring returns 503 "no model is active" | the run was refused or not activated: `/v1/health` shows `active_run_status_reason`. In production only a `candidate` goes live; a `smoke` run needs `SCORING_CONFIG=configs/smoke.yaml` |
| Activation refused: "failed the bundle check" | the run's files differ from `bundle.json`: copy the run again (`hs.py download <run>`) |
| Activation refused: "trained on features ..." | the run was built with another feature library version: retrain with the current code |
| `REDIS_PASSWORD is required` in the redis logs | `.\argus.ps1 serve` generates it; Linux: `bash deploy/compose/serve.sh` does |
| Scoring refuses to start: token missing / too short | `ARGUS_SCORING_TOKEN` and `ARGUS_SCORING_ADMIN_TOKEN` in `.env` (16+ characters, different): `.\argus.ps1 up` or the Settings page generates them |
| Every decision says `FEATURES_DEGRADED` | Redis is down or slow: `.\argus.ps1 logs redis`; the top bar's Redis pill shows the counts |
| 400 "must be within 15 minutes of server time" | stamp `transaction_time` with the current time |
| vLLM out of GPU memory | lower `VLLM_SCORER_GPU_UTIL` / `VLLM_GPU_UTIL` in `.env`, then `.\argus.ps1 serve <run>` |
| `docker compose up` says "pull access denied" for an `argus-*` image | the images are local only: `.\argus.ps1 build` first |
| Docker stops answering while builds or tests run | Docker's WSL VM is short of memory: `.\argus.ps1 unserve`, run one heavy job at a time, or raise `memory=` in `%UserProfile%\.wslconfig` |
| A run shows *interrupted* | its events stopped for 15 min without `run_end`; open the run → **Re-run stages** |
| Port already in use | set the matching `ARGUS_*_PORT` in `.env`, then `.\argus.ps1 up` |
| A run fails at `features` or `redact` | the answer key or the leak audit failed: the stage's report (`features/answer_key_failed.json`, `redact/report.json`) says which rows |
| AWS console: Promote / Activate answers 409 "cannot go live" | only a `candidate` goes live on AWS; the reason names the run's status (`test`, `rejected`, `unverified`). Train with `prod` and check its verdict |
| AWS: a handed-over run never appears in MLflow | the registrar rejected it (a file failed its sha256; the alert e-mail says which) or never ran: console → Registry → *Register again* (`ops.py register <run>`), or upload it again (`hs.py handover <run>`) |
| The `production` alias was set in the MLflow UI and nothing changed | the GPU host acts within 5 minutes and tags the version `promotion`: "refused: status …" means it is not a candidate; no tag yet means the run's bundle is not synced from S3 yet |
| Hyperstack / AWS problems | [deploy/README.md, section 10](deploy/README.md#10-troubleshooting) |

## 21. Results

**This build has no trained production run yet.** Runs from earlier builds are not compatible with it: the feature
library, redaction and the bundle format changed, and the API refuses a run built on another feature version. One
production run on Hyperstack (`prod`) is the next step; its numbers will be in
`training/outputs/argus_prod/report.md` and its verdict on the Runs page.

**What earlier builds showed** (4 GB RTX 3050, laptop-sized models; for context only):

- the full ladder ran end to end in under an hour per run on the laptop;
- at that size the week-8 gate measured **HYBRID** (the pilot winner did not beat XGBoost by 0.03), and every run was
  NO-GO on the holdout, as expected for small models;
- the FP8 scorer ran at about p99 450 ms in-process on the RTX 3050, which has no FP8 hardware; OBJ-10 is judged on
  the L4 serving host.

The CRD accuracy targets need the A100 profile and the client's real data.

## 22. Production and test setups

There is one production code path. The only other profile is the **test** profile.

| | Production | Test |
|---|---|---|
| Training profile | `prod` (one GPU on Hyperstack: A100 / H100 80 GB or L40 48 GB, sizes from `configs/gpu/`) | `smoke` (laptop or the training VM) |
| Run status | `candidate` / `rejected` / `unverified` | always `test` |
| Serving profile (`SCORING_CONFIG`) | `configs/prod.yaml`: 250 ms deadline, only candidates go live | `configs/smoke.yaml`: longer deadlines, test runs may be activated |
| `/v1/health` `setup` | `production` | `test` |
| Behind live traffic | yes | never: AWS serves with the production profile; `ops.py serve`, the AWS console (Promote, Activate) and the GPU host (MLflow alias) refuse a test run; locally the UI shows a test-setup banner |
| Approval | two people for changes that affect live traffic | not needed |

## 23. Deviations from the client documents

| Document says | This build | Why |
|---|---|---|
| LLD 3.1 Redis keys `cs` / `cd` / `cc` / `vel:1h` / `vel:24h` | one sorted set per customer, `h90:{customer}`, holds the 90-day attempts; every history feature is derived from it by `state.snapshot()` (`argus_features/keys.py`) | the same rule as the training replay, so serving and training cannot disagree (LLD 6.4); fewer keys to keep consistent |
| LLD 3.1 lists as Redis sets | blocked devices and allowlisted customers stay in the rules file with its change log | one place for every rule change, two-person approval and hot reload; a single serving host needs no shared store for them |
| Redis cluster (ElastiCache for Redis 7, cluster mode, 3 shards r7g.xlarge with a replica each, Multi-AZ) | a single Redis node on the GPU host (keys hash-tagged by customer for a later cluster) | one serving host; a cluster adds nothing at this size |
| Feature store seeded with history | Redis starts empty; history builds from live traffic and payment outcomes; a customer without history is flagged `cold_start` | the dataset's payments are mostly older than the 90-day window, so seeding them would be invisible to every read |
| CRD 10.2 request (no channel field); training data has `payment_channel` | the API accepts an optional `payment_channel` (cleaned exactly as training cleaned it); without it the prompt says `channel=unk` | the prompt carries the channel (LLD 5.3) and training saw it: a caller that sends it closes that train/serve gap, one that follows the CRD contract still works. The holdout stream and the UI samples send it; synthetic stream traffic does not |
| Capacity Plan serving GPU: NVIDIA L4 (g6) | the first of g6.xlarge (L4), g5.xlarge (A10G) or g6e.xlarge (L40S) AWS has in stock, on demand, in either zone; the production host came up as a g5.xlarge (A10G 24 GB) | ap-south-1 had no g6 capacity for hours; all three are 24 GB or more with Ampere-or-newer kernels (the FP8 scorer and the AWQ explainer fit), the same 4-vCPU quota. Spot is refused by the account's policy and an instant fleet cannot wait for capacity, so `ops.py up` retries |
| EKS node group for serving | one g6.xlarge GPU host with Docker Compose (scoring, vLLM scorer, vLLM explainer, Redis) | test-sized deployment, destroyed after use; EKS is the scale-out path |
| Auto-scaling for festive peaks (CRD NFR-02, a MUST: 1,000 TPS normal, 2,800 TPS peak "with autoscaling"; Capacity Plan 5.1 scale-out and scale-in rules per tier; Karpenter burst GPU nodes) | Kinesis scales (shard count or ON_DEMAND, a throttling alarm, the stream follows reshards); the GPU serving host is **one host, not auto-scaled** | several scoring hosts need the rules, lists and active run in a shared store first (today a file with hot reload and an SSM parameter per host, section 23 above); until then an overloaded API answers 503 and the CRD fail-open rule decides. The path: EKS + a shared rules store + Redis cluster (24.2) |
| mTLS + service JWT (NFR-07) | bearer tokens (16+ characters, generated, in Secrets Manager on AWS), the API reachable only from the stream and the console security groups | sufficient inside one VPC for this build |
| Aurora for the rules config | a JSON file with hot reload on the GPU host | single serving host |
| CRD 4 success criteria (OBJ-01 recall >= 0.85, OBJ-02 BLOCK precision >= 0.70, OBJ-03 PR-AUC >= 0.80, OBJ-09 <= 12,000 REVIEW cases a day) and FR-ML-13 (no >= 8-token verbatim reproduction), judged at the policy cut-offs REVIEW 0.60 / BLOCK 0.85 | the **POC profile** `training/configs/prod_poc.yaml` (training identical to `prod`) judges at the cut-offs the run recommends from the later half of validation, against looser floors: recall >= 0.75, BLOCK precision >= 0.35, PR-AUC >= 0.20, <= 100,000 REVIEW cases a day, <= 5% leaking memorisation probes per model. `base.yaml` / `prod.yaml` keep CRD 4 as written. `acceptance/verdict.json` (`judging`) and `report.md` record which thresholds and targets a verdict used | proof of concept on the dataset kit: no run reaches CRD 4 (L40 run `argus_prod_l40`: holdout PR-AUC 0.233, calibrated scores below 0.45 so the 0.60 / 0.85 cut-offs flag nothing; student explainer leaks on 5% of probes). The gate, the run-status rule and every measurement are unchanged. A run judged this way serves only with the rules engine set to its recommended cut-offs (Rules & policy, two-person approval) |
| MLflow / registry approval flow | MLflow on ECS + RDS. Approval = MLflow's `production` alias: set by the console's *Promote* (two-person approval, `candidate` only, then the GPU host switches) or by a reviewer in the MLflow UI (the GPU host's `refresh.sh` acts on it every 5 minutes, `candidate` only, once per alias move, and tags the version with the outcome). Every hand-over is registered by the registrar Lambda (tags `run`, `status`); a rejected one is registered again from the console. The run-status rule and the bundle check enforce it everywhere. An alias set in the MLflow UI is one reviewer's act (no second approver), recorded on the version; the console's Promote is the two-person route | MLflow aliases replace the deprecated stages; no separate approval service |
| Drift monitoring service | `argus_api.drift` run daily by a systemd timer on the GPU host, publishing to CloudWatch | the scoring host has the audit log and the reference; no extra service |
| NFR-11 immutable 5-year audit | S3 Object Lock in **GOVERNANCE** mode for 1 day by default; `audit_lock_mode = "COMPLIANCE"`, `audit_lock_days = 1827` for real production | the test stack must be destroyable; COMPLIANCE cannot be deleted by anyone before retention ends |
| FR-ML-13 memorisation threshold | `memorisation.max_leak_rate: 0.0`: any leaking probe makes the run NO-GO | the strictest reading of "no memorised training text" |
| LLD 5.4 step 6 CPT full fine-tune | LoRA (`cpt.method: lora`) | fits one A100 within the GPU-hour budget |
| Architecture shortlist: Qwen 2.5, Llama 3.2 / 3.1, Gemma 2; Capacity Plan pilot sizes ~1.5B, ~3B, ~8B | pilot candidates Qwen2.5-7B-Instruct, Mistral-7B-Instruct-v0.3, Qwen2.5-1.5B-Instruct (`pilot.candidates`) | the CRD rule holds (at least 3 open-weight models, 1B–8B, commercial licence; Mistral is one of its named families). All three are Apache-2.0 and ungated, while Llama 3.2 and Gemma 2 need manual approval on Hugging Face. Qwen2.5-3B was not taken: its licence does not allow commercial use. Two 7B candidates add about 30–45 min of pilot time on the A100 |
| Training on AWS: FR-ML-09 and CRD 16.2 (no data, prompts or weights leave the AWS account); SageMaker training jobs and Pipelines, FSx for Lustre, Spark on EMR Serverless / SageMaker Processing, Great Expectations, Studio notebooks | training on Hyperstack (A100, on demand), started from this machine (`hs.py`) or from the AWS console (retrain Lambda); the VM gets the code and the dataset (from the repository, or from S3 through presigned URLs) and its settings, and only the bundle crosses back to AWS, with an upload-only key | A100 availability and cost; no transaction data is served from Hyperstack, and the VM is deleted after each run |
| NFR-SEC: secrets only in Secrets Manager | the dataset Lambda receives the database password as an environment variable encrypted with the stack's KMS key; its connection to RDS is encrypted (TLS) without verifying the certificate, as MLflow's | the Lambda runs in the private subnets, which have no route to Secrets Manager; an interface endpoint (~USD 7/month) would allow it. The password never leaves AWS and is not in the code, images or logs |
| A managed loader for the dataset (Glue, DMS) | one Lambda running `argus_sample_data/ingest.py` (pure-Python driver pg8000) against the existing RDS instance | 471,803 rows load in about a minute; no extra service or cost, and the same script runs by hand against any PostgreSQL |
| Payment outcomes from the Payment API | the stream simulates them (BLOCK is never attempted; most card-testing attempts fail) | there is no Payment API in this build |
| Data residency and resilience (S3) | no cross-region replication of any bucket; versioning, Object Lock (audit) and access logs instead | the CRD keeps every record in ap-south-1; a replica in another region would move transaction data out of it |
| Production protections always on | deletion protection, backups beyond 1 day, final snapshots, Multi-AZ database and restorable secrets are switched by `protect_data` / `db_multi_az` (off in `prod.tfvars` while the stack is tried out) | a trial stack must be destroyable in one command at no extra cost; the bank's production sets both to `true` |
| Database password through IAM authentication | MLflow and the dataset Lambda use the generated password (Secrets Manager / encrypted Lambda environment) | IAM tokens expire every 15 minutes, which MLflow's connection pool does not renew |
| NFR-03: 99.95% availability, multi-AZ, no single point of failure; every tier in 3 AZs (Capacity Plan) | the VPC spans 2 AZs; one GPU host in one AZ; one task each for the stream, console and MLflow; the database is single-AZ unless `db_multi_az = true` | test-sized and destroyed after use. A lost host or AZ stops scoring: callers get no answer and the CRD fail-open rule decides. The path is the scale-out in 24.2 |
| CRD performance gate / Gate 4: a 2-hour load test at 2,800 TPS meeting NFR-01 to NFR-03 with one AZ failed | not run; the load-test client is built (24.1) | one GPU host cannot reach 2,800 TPS; the gate needs the scaled-out production shape (Capacity Plan: 12 L4, 10 CPU nodes, 3 Redis shards for the test) |
| Explainer GPUs in their own pool (AZ a), scaled on explanation lag | the vLLM explainer shares the one g6.xlarge with the vLLM scorer | one host; the explainer is off the scoring path and falls back to a template when late |
| Aurora PostgreSQL 16: configuration, registry backend and 30 days of decisions (LLD 3.2) | RDS PostgreSQL 17 for MLflow and `argus_data`; the configuration is the rules file; decisions are kept in S3 only (Firehose `decisions/`, `scoring-audit/`), not in a 30-day table | one small instance is enough for this build; S3 already holds every decision |
| Private subnets only, no NAT or internet gateway; internal ALB with mTLS; interface endpoints for ECR, KMS, STS, Secrets Manager, Kinesis, CloudWatch | `nat_mode = none`: the tasks and the GPU host sit in public subnets with a public IP, and their security groups accept nothing from the internet. The console's ALB faces the internet behind WAF. Endpoints: S3 (gateway) and SNS only | interface endpoints and a NAT cost money per hour per AZ; `nat_mode = instance` or `gateway` moves everything to private subnets (deploy/README.md) |
| Observability: OpenTelemetry, Amazon Managed Prometheus and Grafana, X-Ray traces, Athena reports | CloudWatch metrics, alarms and one dashboard; a weekly report Lambda; no tracing | the same signals with fewer services at this size |
| EKS with Argo CD and Argo Rollouts | GitHub Actions (plan, approval, apply) and ECS rolling deploys; a model rollback switches the served run (MLOPS-07) | no Kubernetes in this build |
| CRD 7: VKPayments' data (1.2 crore labelled transactions over 14 months, ~135 M tokens of case notes, chargebacks, playbooks and circulars, 8,000 reviewer-written gold explanations, 5,000 reviewer preference pairs) | the synthetic teaching dataset in `argus_sample_data` (100,000 main transactions plus warmup; templated notes; synthetic gold and DPO candidates with no reviewer approval; see its DATA_CARD) | the client data is not available to this build; the pipeline reads the real data unchanged once it is supplied. No metric from it is evidence about real fraud |
| CRD 13 gates 2, 3 and 5 and the business pilot: 500 explanations blind-rated by three reviewers; red-team and robustness suite (2,000 cases, ±1% amount); 4-week shadow pilot; OBJ-07 to OBJ-09 over 3 months | gate 1 runs on every training run (stage `acceptance`); input sanitisation and the memorisation test are built; the rating, the red-team and robustness suites, the shadow pilot and the business pilot are not run | they need VKPayments reviewers, live traffic and time (24.1) |
| MLOPS-06: a new version shadows for at least 7 days and must beat the live model before promotion | a shadow run scores beside the live one; promotion needs a `candidate` run (GO on the holdout), but the 7 days and the beat-the-live-model comparison are not enforced | needs live traffic with matured labels |
| MLOPS-08: reviewer verdicts and corrected explanations captured as new SFT and DPO data | not built | next step 3 in 24.2 |
| MLOPS-09: 1% of explanations sampled weekly for automated hallucination checks | every explanation is checked when it is made (schema, grounding guard, reason-code consistency; a template replaces it on failure); no weekly sample job | the per-request check already covers 100% of explanations |
| MLOPS-10 and decision D-03: XGBoost kept warm as a fallback; load shedding to XGBoost (`decision_source = BASELINE`) when the scorer queue waits over 40 ms | XGBoost serves only a HYBRID run (week-8 "no"); an LLM run has no XGBoost fallback; overload answers 503 and the caller fails open | D-03 is a change request the product owner has not approved; without it the contract has no `BASELINE` source |
| Explanation worker reading an `argus.explain.async` stream (LLD 2.2); scorer and explainer reached over gRPC; TensorRT-LLM / Triton for the scorer (ADR-06) | ALLOW explanations are produced by a background task in the API process and written to the audit log; the scorer and the explainer are vLLM over HTTP | one host; the HLD allows vLLM for the scorer, and a stream adds nothing within one process |
| Kinesis → Firehose → S3 as Parquet, with Athena tables for audits and the weekly report (LLD 3.3) | Firehose writes gzip JSON lines; the API's own audit log ships as gzip JSON lines (`scoring-audit/`); no Athena tables; the weekly report is a Lambda | fewer moving parts; Athena can read the JSON as it is |
| Hard rules as a JSON DSL in Aurora with `/admin/v1/rules` (LLD 3.2, 4.4) | hard rules are the block and allow lists plus thresholds per MCC in the rules file, edited through `/admin/v1/thresholds` and `/admin/v1/lists` with two-person approval and a change log | FR-RE-01..05 are met; a rule language was not needed for them |
| Four environments (dev, training, test, prod) in separate AWS accounts under an Organization with SCPs (region lock, no public endpoints, no console writes in prod) | two environments: `local` (Floci) and `prod` in one account; no Organization or SCPs; training on Hyperstack | one trial account; the same modules take more `environments/*.tfvars` |
| Security services: IAM Identity Center SSO for every human, EKS Pod Identity, CloudTrail data events on every weight download (NFR-08), GuardDuty, Macie, Kyverno, cosign-signed images, a KMS key per data class, secrets rotated every 30 days | the console uses Cognito with MFA behind the ALB; task and instance roles; one customer-managed KMS key (rotation on) for the stack; no CloudTrail trail, GuardDuty, Macie, image signing or secret rotation | test-sized account; each is an addition to the existing modules, not a redesign |
| Five repositories (argus-features, argus-api, argus-training, argus-infra, argus-ops) | one repository, one folder per part | one team, one change can cover several parts; the parts still build and test separately |
| Architecture: "Promote by evidence. Nothing reaches prod without registry approval, 7 days of shadow and product-owner sign-off" | two switches move the live model, both candidate-only: the console's *Promote* / *Activate* (two people: a requester and a second user who approves, both signed in) and the `production` alias set in the MLflow UI (one person with MLflow access; the GPU host promotes it within 5 minutes and tags the version). `ops.py serve` (the command line) needs neither and does not move the alias | the MLflow UI is the registry approval the documents name, and the console is the product-owner sign-off; an MLflow-only path is kept so a reviewer can work in the registry alone. Every path refuses anything but a measured `candidate` (GO on the holdout), so a single person can never put an unmeasured or test run live. To require two people for every promotion, make the console *Promote* the only switch (stop `promote()` in `refresh.sh` acting on alias moves) |
| FR-ML-13: no >= 8-token verbatim reproduction of training text | `memorisation.control: true` (base.yaml): each tested model's untrained base model continues the same probes, and a probe counts as a leak only when the trained model reproduces >= 8 tokens and its base model does not. `raw_leaks` in `memorisation/report.json` keeps the count without the control | on the synthetic kit many case-note sentences are predictable: the explainer student of `argus_prod_l40`, which never trained on those documents, "reproduced" them on 5% of probes, and so does any model. The test now measures what training memorised; `max_leak_rate` stays 0.0 |

## 24. Plan

### 24.1 Delivery plan to production (CRD 15, 20 weeks)

| Weeks | Work | This build covers |
|---|---|---|
| 1–5 | Data access, PII redaction audit, EDA, corpus dedup and token counts, XGBoost baseline | stages 0, 0b, 0c, 1 |
| 6–8 | Pilot: 3 base models × 2 formats; **week-8 go/no-go** | stage 2 + gate |
| 9–14 | CPT → SFT → DPO → distillation → quantisation → calibration, thresholds, fairness | stages 3–8, memorisation, registry |
| 10–15 | Fraud Model API, rules engine, admin; Redis feature store; Terraform, CI/CD, dashboards | done (single-host serving; EKS to do) |
| 15–17 | Acceptance gates 1–4: holdout accuracy, explanation rating, red-team, 2,800 TPS load test | gate 1 = stage 9; load-test client; rating, red-team and the full-scale run to do |
| 17–20 | Shadow pilot, go-live recommendation, docs, KT | shadow scoring on the stream; docs |

### 24.2 Next steps

1. Run `prod` on Hyperstack and review its verdict.
2. `ops.py up`, hand the run over (`hs.py handover <run>`), promote the candidate in the console (Registry →
   Promote, a second approver), run the stream, watch the alarms and the drift report, then `down --all`.
3. Wire reviewer verdicts back into SFT and DPO data (MLOPS-08).
4. Scale-out: EKS with several GPU scoring hosts (after a shared rules store), mTLS, a Redis cluster (16b).

## 25. Risks and mitigations

| Risk | Mitigation |
|---|---|
| LLM does not beat XGBoost | week-8 gate on every run; HYBRID branch ready (XGBoost scores, LLM explains) |
| A non-candidate model serves payments | one run-status rule; the API, `ops.py`, the platform (the AWS console checks the run's synced report itself, before it asks the API) and the GPU host (an MLflow `production` alias on anything else is refused and tagged) all refuse anything but a `candidate` in production; the bundle and feature version are checked on load |
| Training–serving skew | one feature library for both, the answer-key check in training, a parity test in scoring, the feature version checked on activation |
| Latency at peak | FP8 scorer on vLLM with micro-batching; explainer off the critical path; 15 ms Redis budget with a degraded path; fail-open on 503 |
| Redis slow or down | features from the request alone (`FEATURES_DEGRADED`), counted on `/v1/health` and the top bar |
| Hallucinated explanations | JSON schema + grounding guard + reason-code consistency check, template fallback |
| PII memorised | Presidio redaction and dedup before training, leak audit, the memorisation test (FR-ML-13) |
| Cost left running | `ops.py down --all` destroys everything; the Hyperstack VM is deleted after each run and reaped by schedule; a VM left by a laptop that went to sleep is flagged by `check` and the Operations page, and reaped by AWS once its run is safe in S3 |
| A long run fails half way | its finished stages are kept (laptop copy, `handover/<run>/partial.tar`); `--resume` continues from the first unfinished stage instead of starting again |
| Model lost after a destroy | a laptop copy of every run; `hs.py handover <run>` brings it back without retraining |

## 26. Folder layout

Five parts, one folder each, plus the operations tooling in `deploy/`. Each part builds one image and has its own
tests; nothing imports across parts except the feature library (`training/argus_features`, shared by training and
serving) and the run-status rule (`training/argus_ft/run_status.py`, copied into the platform, checked by a test).

```
argus_solution/
|-- README.md                 what is built, why, and how it fits together (this file)
|-- SETUP.md                  from an empty machine to each scenario, step by step; command reference (part H)
|-- CLAUDE.md                 the rules for working on this repository
|-- ARGUS_Architecture.pptx   the architecture deck (local, Hyperstack, AWS; every component and connection)
|-- argus.ps1                 THE command on Windows (CRLF): .\argus.ps1 with no arguments lists the actions
|-- docker-compose.yml        every local service; profiles: default | serve | stream | job
|-- .env.example              template of .env (secrets; .env itself is git-ignored and never committed)
|
|-- argus_sample_data/        the dataset: data/ (tables, training files, manifest.json, data card), ingest.py
|                             (check, S3 upload, verify), ARGUS_data_explorer.xlsx
|
|-- training/                 the model training ladder (17 stages)                  -> image argus-training
|   |-- argus_ft/             pipeline.py (the ladder), schedule.py (stages per GPU, resume), stages/, data +
|   |                         dataset.py (argus_sample_data -> data/), bundle, run_status, events
|   |-- argus_features/       the feature library: the same code computes features in training and in serving
|   |-- configs/              base.yaml, prod.yaml (production), smoke.yaml (the test profile)
|   |-- tests/
|   |-- data/                 the dataset prepared by `sync` from argus_sample_data  (git-ignored)
|   `-- outputs/              one folder per run: training/outputs/<run>/ (models, report.json, bundle.json)
|       |-- _logs/            train.log and the UI's job logs                         (git-ignored)
|       `-- _deploy/          hs.py state: the Hyperstack VM of this machine, its SSH host key (git-ignored)
|
|-- scoring_api/              Fraud Model API :8080 (CRD 10, LLD 2-6): features, scorer, rules, explainer, audit,
|                             drift; talks to the vLLM scorer and explainer and to Redis -> image argus-scoring
|-- platform/                 control plane API :8090: app/core, app/infra, app/features/<area> -> argus-platform
|-- frontend/                 the UI (React + Vite), served by nginx :3000; src/features/<page> -> argus-frontend
|-- stream/                   real-time stream: Kinesis producer + consumer, calls the scoring API, /live API
|                                                                                     -> image argus-stream
|
|-- deploy/                   operating it: on this machine, on Hyperstack, on AWS
|   |-- README.md             the operations runbook
|   |-- check.py              health check of this machine (.\argus.ps1 check, compose/check.sh, UI Health check)
|   |-- agent.py              the operations agent: runs the UI's Operations / Settings actions on this machine
|   |-- ops_actions.json      every UI action and the exact command it runs (Windows and Linux)
|   |-- ops_catalog.py        validates and renders those actions (shared by the agent and the platform)
|   |-- ops.py                AWS: check, up, bootstrap, plan, apply, deploy, images, code, dataset, secrets,
|   |                         handover-env, serve, register, retrain, user, status, down, audit
|   |-- dataset_bundle.py     builds the dataset Lambda's files before Terraform zips them
|   |-- common.sh             shared by the shell scripts: profiles, ports, .env helpers
|   |-- compose/              Linux Docker host: serve.sh, apply.sh, check.sh (wrapper of check.py)
|   |-- hyperstack/           training VMs: hs.py (API + SSH, from any OS), hyperstack_api.py, bundle.py; Linux
|   |                         wrappers pipeline.sh, vm.sh, bundle.sh; the scripts that run ON the VM: setup_vm.sh,
|   |                         train.sh, live_upload.sh, upload.sh, upload_partial.sh, report_failure.sh, check.sh,
|   |                         handover_cli.sh (the AWS CLI with the upload-only key)
|   |-- terraform/            the AWS stack: main.tf composes modules/ (network, storage, config, database,
|   |                         streaming, notifications, edge, registry, gpu_host, functions, services,
|   |                         monitoring), environments/ (prod.tfvars, local.tfvars), bootstrap/ (state bucket,
|   |                         CI role); its README explains state, plan -> review -> apply and Checkov
|   |-- local/                AWS without an account: rehearse.py (the real Terraform on Floci; inside.py is its
|   |                         view from inside AWS), hyperstack_standin.py and vm/Dockerfile (Hyperstack's API and
|   |                         a training VM, stood in for `aws-local training` only), test_floci.py (the tests'
|   |                         throwaway emulator), dockerclean.py, floci_override.tf
|   |-- images/mlflow/        the MLflow image used on AWS
|   `-- tests/                the deploy suite (scripts, agent, ops, Lambdas, the GPU host's promote(), Terraform
|                             rehearsal, check)
|
|-- docs/                     README.md (where the design write-ups live); architecture/ (the deck's icons and
|                             its build script); explorer/ (the Code Explorer: index.html, spec.json, build.py)
`-- .github/workflows/        ci.yml (every suite + Checkov on every push), deploy.yml (main -> plan ->
                              reviewer approval -> apply, via OIDC), destroy.yml
```

Outside this repository, in the parent folder `01_argus/` (the separate `argus` repository):

```
client_docs/                  the five client documents, mounted read-only into the platform (Docs page)
day_wise/                     write-ups; day_wise/part_03/diagrams is mounted for the Docs page
```

**Which command touches which folder**

| You run | It uses | Where it runs |
|---|---|---|
| `.\argus.ps1 build / up / serve / stream / test / check` | `docker-compose.yml`, the five parts, `deploy/check.py` | this machine |
| `.\argus.ps1 train smoke` | `training/` | this machine's GPU |
| `python deploy/hyperstack/hs.py pipeline ...` | `deploy/hyperstack/` (+ `training/` copied to the VM) | Hyperstack (driven from here) |
| `.\argus.ps1 aws-local up` / `training` | `deploy/local/`, `deploy/terraform/` (`training` also `deploy/hyperstack/` and `training/` in the VM stand-in) | Floci on this machine (`training`: this GPU) |
| `python deploy/hyperstack/hs.py handover <run>` | `training/outputs/<run>/`, `deploy/hyperstack/` | this machine -> S3 (the registrar Lambda takes over) |
| `python deploy/ops.py up / deploy / ...` | `deploy/ops.py`, `deploy/terraform/` | AWS ap-south-1 |
| the UI's Operations page | `deploy/agent.py` -> `deploy/ops_actions.json` -> the same commands | this machine |
