# Project ARGUS: rules for working on this repository

VKPayments' fraud intelligence LLM, built to the five client documents (CRD, Architecture, Capacity Plan, HLD, LLD).
Training runs on Hyperstack (one GPU VM per run: A100 by default, any GPU of 48 GB or more, sizes from `training/configs/gpu/`; started from this machine by `hs.py` or from the AWS console by the
retrain Lambda); everything that serves payments runs on AWS ap-south-1.
Start with README.md, then SETUP.md and deploy/README.md.

## Never
- Commit or print secrets: `.env`, tokens, keys, passwords. Check keys by presence only.
- Add a demo, forced or "reuse another run" path. The week-8 gate always follows its measurement; the smoke profile is
  the only test profile and its runs are tagged `test` and never served in production.
- Let a run go live that is not a `candidate` (measured, GO on the holdout): `training/argus_ft/run_status.py` is the
  one rule. `platform/app/infra/run_status.py` is an identical copy (a test fails when they differ).
- Use real people's names in tests, scenarios or fixtures: use `test-requester` / `test-approver`.
- Call real AWS, Hyperstack or the internet from tests, or depend on a GPU in unit tests. Non-AWS services
  use mock transports and synthetic data.
- Fake or stub an AWS service in a test (see "Always": Floci only).

## Always
- Leave nothing behind. Every command, test run, rehearsal and script removes what it started, including the
  containers an emulator starts for it (Floci: Lambda, RDS, ECR, ECS), its networks, volumes and temporary files. A
  `down` / cleanup step removes exactly what its `up` created, and a test checks that. Remove unused images after a
  build, and scratch work when it is done. Never remove what another session or the user started.
- Test every AWS service with Floci only (`floci/floci`, pinned): the test suites, the local stream and the Terraform
  rehearsal all run against a Floci container.
- Every bug fix gets a test that fails without it.
- Cite the client requirement IDs (FR-*, NFR-*, LLD sections, MLOPS-*) in docstrings where code implements them; a
  departure from the documents goes in README.md, "Deviations from the client documents".
- Keep both ways of operating working: the UI (platform + frontend) and the command line (`argus.ps1`, `deploy/*.sh`,
  `deploy/ops.py`). A UI action runs the same command the scripts run (`deploy/ops_actions.json`).
- Pin versions (Python requirements, images, Terraform providers). Each image also installs its whole tested package
  set (`constraints.txt` next to its Dockerfile, transitive dependencies included): after changing a requirements.txt,
  rebuild, test, then regenerate that file from the image (the command is in its header).
- Line endings LF, except `argus.ps1` (CRLF).
- Transactions are always stamped with the current time (the API enforces the +-15 minute window).

## Tests (each in its own container; run them one at a time on a small Docker VM)
    .\argus.ps1 test          # platform, training, scoring, stream, deploy, frontend (starts a throwaway Floci for AWS)
    .\argus.ps1 aws-local up  # the real Terraform applied to Floci, the hand-over + MLflow promotion, the stream task
    .\argus.ps1 aws-local training   # after `up --keep`: training started from the console (stand-in Hyperstack, GPU)
    .\argus.ps1 clean         # remove everything local AWS testing left, cached emulator images included
CI (.github/workflows/ci.yml) runs the same suites against its own throwaway Floci (deploy/local/test_floci.py),
plus shellcheck, compose validation, terraform fmt / validate and Checkov (0 failed checks). deploy.yml plans,
waits for a reviewer, then applies exactly that plan.

## Terraform (deploy/terraform, see its README)
- The root only composes modules (`modules/<name>/`: main.tf, variables.tf, outputs.tf); resources live in a module.
- An environment's values go in `environments/<env>.tfvars`, never secrets or per-person values.
- State in S3 only (both stacks); never commit state or plans.
- A deliberate Checkov exception is `#checkov:skip=<id>:<reason>` next to the resource; never a skip without a reason.
