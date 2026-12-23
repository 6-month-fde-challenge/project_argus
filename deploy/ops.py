#!/usr/bin/env python3
"""ARGUS on AWS (Plan D: AWS serves, Hyperstack only trains), one command at a time (Windows, Linux, macOS, GitHub
Actions). Needs: aws, terraform, docker (+ gh for CI wiring).

    python deploy/ops.py check                    read-only: tools, AWS identity, settings, name clashes, quotas
    python deploy/ops.py up                       everything: check -> bootstrap (state bucket, CI role, GitHub settings)
                                                  -> deploy -> secrets -> the URLs
    python deploy/ops.py deploy [--tag T]         plan, then apply that plan (both below, in one go)
    python deploy/ops.py plan [--tag T] [--out F] the registries (ECR), the 4 images (stream, platform, frontend, mlflow)
                                                  -> ECR, then `terraform plan` saved to F (deploy/terraform/tfplan)
                                                  and F.json (what Checkov scans); nothing else changes
    python deploy/ops.py apply [--plan F]         apply exactly the saved plan, then the code tarball and the dataset
                                                  -> S3, the dataset into the database, wait (CI: after the review)
    python deploy/ops.py images [--tag T]         only build + push the 4 images
    python deploy/ops.py code                     only upload the code tarball (the GPU host rebuilds scoring from it)
    python deploy/ops.py dataset [--force]        argus_sample_data -> the data bucket (check, upload, verify: the
                                                  dataset, its archive, the holdout), then the dataset Lambda loads it
                                                  into the database (RDS argus_data) and reports; --force: upload again
                                                  and reload every table (a re-ingest). Part of deploy.
    python deploy/ops.py secrets                  .env -> Secrets Manager <name>/training (HF, Hyperstack, hand-over key,
                                                  SSH public key): what scheduled training VMs need
    python deploy/ops.py handover-env [--write]   the 4 hand-over lines for the training .env (--write: into .env)
    python deploy/ops.py serve <run>              make <run> the GPU host's active run (refuses test / rejected runs)
    python deploy/ops.py register <run>           re-run the registrar for handover/<run>/ (verify, copy, MLflow)
    python deploy/ops.py retrain start|status|stop [--profile prod|smoke|<profile>] [--run R] [--flavor F]
                                                  [--set key=value ...] [--resume] [--vm-id ID]
    python deploy/ops.py user add <email> <group> [<group> ...]    console login (groups: analyst approver support mlops)
    python deploy/ops.py user list
    python deploy/ops.py status                   URLs, services, GPU host, active run, alarms
    python deploy/ops.py down [--all] [-y]        destroy EVERYTHING of the stack (empties the locked audit bucket
                                                  first) [--all: + the bootstrap state bucket, CI role and the
                                                  repository's CI environments and variables, last]
    python deploy/ops.py audit                    any AWS resource still tagged Project=<project>

GitHub (CI/CD): with `gh` logged in, the bootstrap stack owns the repository's CI environments and Actions variables
(Terraform, provider integrations/github; the `gh` login is passed as GITHUB_TOKEN for the run only), so `down --all`
removes them too. GITHUB_REQUIRE_REVIEW=false: `production` without a required reviewer (a private repository on a
free GitHub plan cannot have one).
Settings: deploy/terraform/environments/<ENVIRONMENT>.tfvars (reviewed in git) holds an environment's values. The
environment or the git-ignored .env next to docker-compose.yml adds:
  AWS_REGION (ap-south-1), PROJECT (argus), ENVIRONMENT (prod), GITHUB_REPO (owner/repo, default: the git remote)
  TF_VAR_allowed_cidrs   who may open the console (JSON list; default: this machine's public IP /32)
  TF_VAR_<name>          overrides one value of the .tfvars, e.g. TF_VAR_alert_email=me@example.com
State: s3://<project>-tfstate-<account>-<region>/<project>/<environment>/terraform.tfstate (locked while in use); the
bootstrap's own state is <project>/bootstrap/terraform.tfstate in the same bucket.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]            # argus_solution/
INFRA, BOOT = ROOT / "deploy" / "terraform", ROOT / "deploy" / "terraform" / "bootstrap"
PLAN = INFRA / "tfplan"                               # the saved plan (git-ignored; CI passes it from plan to apply)
# exists only while the bootstrap state is a local file: before the state bucket exists, and during `down --all`
BOOT_LOCAL = BOOT / "backend_override.tf"
KIT = ROOT / "argus_sample_data"                      # the dataset (argus_sample_data/ingest.py puts it into S3)
HOLDOUT = KIT / "data" / "parquet" / "transactions" / "holdout"
# the last dataset report (the dataset Lambda's), for the Dataset page of the UI on this machine
REPORTS = ROOT / "training" / "outputs" / "_dataset"
# ECR repo <name>/<key> <- build context (+ Dockerfile). Scoring and training are NOT pushed: the GPU host builds them
# from the code tarball (no 13 GB upload from a laptop).
IMAGES = {"stream": ROOT / "stream", "platform": ROOT / "platform", "frontend": ROOT / "frontend",
          "mlflow": ROOT / "deploy" / "images" / "mlflow"}
# the code tarball: what the GPU host builds scoring from and what a scheduled training VM runs
CONFIGS_KEY = "code/configs/"   # s3://<models>/code/configs/<profile>.yaml (upload_code)
CODE = ("docker-compose.yml", "training", "scoring_api", "deploy/common.sh", "deploy/hyperstack")
# .env keys copied to Secrets Manager <name>/training (values never printed)
TRAINING_KEYS = ("HF_TOKEN", "HYPERSTACK_API_KEY", "PIP_INDEX_URL")
GROUPS = ("analyst", "approver", "support", "mlops")
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
sys.path.insert(0, str(ROOT / "deploy" / "hyperstack"))
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(ROOT / "deploy"))


def log(msg: str) -> None:
    print(f"\n\033[1;34m==> {msg}\033[0m", flush=True)


def run(cmd, cwd=None, capture=False, check=True, input_=None, quiet=False) -> str:
    if not quiet:
        print("$ " + " ".join(str(c) for c in cmd), flush=True)
    r = subprocess.run([str(c) for c in cmd], cwd=cwd or ROOT, text=True, input=input_,
                       stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE if capture else None)
    if check and r.returncode != 0:
        if capture:
            sys.stderr.write((r.stderr or "") + (r.stdout or ""))
        sys.exit(f"command failed ({r.returncode}): {' '.join(str(c) for c in cmd[:4])} ...")
    return (r.stdout or "").strip() if capture else ""


def aws_json(*args, check=True):
    out = run(["aws", *args, "--output", "json"], capture=True, quiet=True, check=check)
    try:
        return json.loads(out or "null")
    except ValueError:
        return None


def load_env(path: Path) -> None:
    """KEY=VALUE lines of .env, without overriding variables already set in the environment. A key written twice
    takes its LAST value, like docker compose (a line appended later must win over the original one)."""
    if not path.exists():
        return
    values: dict[str, str] = {}
    raw = path.read_bytes()
    # Windows PowerShell 5.1 `>>` appends UTF-16: decode what is UTF-16, drop the NULs a mixed file would leave
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")
    text = text.replace("\x00", "").replace("﻿", "").replace("�", "")
    for line in text.splitlines():
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m:
            values[m.group(1)] = m.group(2).strip('"').strip("'")
    for key, value in values.items():
        if not os.getenv(key):
            os.environ[key] = value


def env_set(path: Path, updates: dict[str, str]) -> None:
    """Set KEY=VALUE lines in .env (replacing existing ones); values are never printed."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    lines = [ln for ln in lines if ln.split("=", 1)[0].strip() not in updates]
    lines += [f"{k}={v}" for k, v in updates.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def http(url: str, method: str = "GET", headers: dict | None = None, body: bytes | None = None, timeout: float = 6):
    """-> (status, text); status 0 when the host cannot be reached."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e)


class Ctx:
    def __init__(self, a):
        self.region, self.project, self.env = a.region, a.project, a.environment
        self.name = f"{self.project}-{self.env}"
        self.repo = a.github_repo
        self.github_synced = False   # the bootstrap (CI variables) was applied by this command already
        os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = self.region
        os.environ["TF_VAR_region"], os.environ["TF_VAR_project"], os.environ["TF_VAR_environment"] = \
            self.region, self.project, self.env
        os.environ.setdefault("TF_IN_AUTOMATION", "1")
        self._account = None

    @property
    def account(self) -> str:
        if not self._account:
            self._account = run(["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"],
                                capture=True, quiet=True)
        return self._account

    @property
    def registry(self) -> str:
        return f"{self.account}.dkr.ecr.{self.region}.amazonaws.com"

    @property
    def state_bucket(self) -> str:
        return os.getenv("TF_STATE_BUCKET") or f"{self.project}-tfstate-{self.account}-{self.region}"

    def bucket(self, kind: str) -> str:   # data | audit | models | logs (modules/storage)
        return f"{self.name}-{kind}-{self.account}"


# ------------------------------------------------------------------ settings
def allowed_cidrs() -> list[str]:
    """Who may open the console / MLflow / the stream API: TF_VAR_allowed_cidrs, else this machine's public IP. In CI
    there is no 'this machine': the value saved by `up` is used."""
    if os.getenv("TF_VAR_allowed_cidrs"):
        return json.loads(os.environ["TF_VAR_allowed_cidrs"])
    if os.getenv("GITHUB_ACTIONS") == "true":
        sys.exit("TF_VAR_allowed_cidrs is not set: run `python deploy/ops.py up` locally once (it saves ALLOWED_CIDRS)")
    status, me = http("https://checkip.amazonaws.com", timeout=5)
    if status == 200:
        return [f"{ipaddress.ip_address(me.strip())}/32"]
    sys.exit("cannot find this machine's public IP: set TF_VAR_allowed_cidrs='[\"<your ip>/32\"]'")


STACK_TF_VARS = {"region", "project", "environment"}   # set by Ctx from AWS_REGION / PROJECT / ENVIRONMENT
SECRET_TF_VARS: set[str] = set()                      # no Terraform variable is a secret (they live in Secrets Manager)


def saved_tf_vars() -> dict[str, str]:
    """Every non-secret TF_VAR_* of this machine, so CI deploys with exactly the same settings (certificate_arn,
    alert_email, gpu_host_enabled, ...) instead of silently falling back to the defaults. Names are compared
    lower-case: Windows reports environment variables upper-case."""
    out = {}
    for k, v in os.environ.items():
        if k.upper().startswith("TF_VAR_") and v:
            name = k[len("TF_VAR_"):].lower()
            if name not in SECRET_TF_VARS | STACK_TF_VARS | {"allowed_cidrs", "image_tag"}:
                out[name] = v
    return out


def restore_tf_vars() -> None:
    """CI: the TF_VARS repository variable saved by `up` -> TF_VAR_* (an explicit, non-empty TF_VAR_* still wins; a
    workflow line like `TF_VAR_x: ${{ vars.X }}` with X unset gives an empty string, which counts as unset)."""
    for name, value in json.loads(os.getenv("TF_VARS") or "{}").items():
        if not os.getenv(f"TF_VAR_{name}"):
            os.environ[f"TF_VAR_{name}"] = value


def preflight(need_docker=True) -> None:
    missing = [t for t in ["aws", "terraform"] + (["docker"] if need_docker else []) if not shutil.which(t)]
    if missing:
        sys.exit(f"missing tools on PATH: {', '.join(missing)}")
    if need_docker and subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        sys.exit("docker is not running")


# ------------------------------------------------------------------ what may serve live traffic
def run_refusal(status: str | None, run_name: str) -> str | None:
    """Why <run> must not become the live run on AWS (None when it may). There is no override: only a `candidate`
    (measured, GO on the holdout; the status the registry wrote into bundle.json by argus_ft/run_status.py) goes
    live. Test runs (smoke profile) check the code, never real payments; rejected runs failed their gates."""
    if status == "candidate":
        return None
    if status == "test":
        return f"{run_name} is a test run (smoke profile): never behind live traffic"
    if status == "rejected":
        return f"{run_name} was rejected by its gates (see its report): train again"
    if status == "unverified":
        return f"{run_name} is unverified (not measured, or no holdout acceptance): only a candidate goes live"
    return (f"{run_name} has no status in bundle.json: hand it over again (python deploy/hyperstack/hs.py handover "
            f"{run_name})")


def test_setup_serving(health: dict) -> str | None:
    """Why live AWS traffic must not meet this Fraud Model API (None when it may). There is no override.

    A test setup (the API runs configs/smoke.yaml, test_run: true) or a test run behind it is for checking the code,
    never for real payments. Production serves only measured runs; with no active model every payment is decided by
    the fail-open rule (warned, not refused)."""
    if health.get("setup") == "test":
        return ("the Fraud Model API runs the test setup (configs/smoke.yaml): the GPU host must serve "
                "configs/prod.yaml (terraform serving_config)")
    if health.get("active_run_status") == "test":
        return f"the active run {health.get('active_run')} is a test run (smoke profile): never behind live traffic"
    if "setup" not in health:
        return "the Fraud Model API is an older version (no setup in /v1/health): redeploy the code"
    return None


def describe_health(health: dict) -> tuple[bool, str]:
    """(ok, message) for a /v1/health body from the GPU host."""
    if why := test_setup_serving(health):
        return False, f"refused: {why}"
    if health.get("scorer") != "ok":
        return False, (f"the Fraud Model API has no active model ({health.get('status')}): every payment is decided by "
                       "the fail-open rule until a run is activated (python deploy/ops.py serve <run>)")
    return True, (f"Fraud Model API: {health.get('model_version')} ({health.get('active_run')}, "
                  f"{health.get('active_run_status')}), {health.get('setup')} setup")


# ------------------------------------------------------------------ check
def check(c: Ctx) -> bool:
    """Every setting, and that this project cannot collide with anything in the account / region. Creates nothing."""
    bad, warn = [], []
    good = lambda m: print(f"  \033[32mOK\033[0m   {m}")  # noqa: E731

    log(f"Checking {c.name} in {c.region}")
    for t in ["aws", "terraform", "docker"]:
        good(f"{t} found") if shutil.which(t) else bad.append(f"{t} is not installed / not on PATH")
    if shutil.which("terraform"):
        v = json.loads(run(["terraform", "version", "-json"], capture=True, quiet=True))["terraform_version"]
        if tuple(int(x) for x in re.findall(r"\d+", v)[:2]) < (1, 10):
            bad.append(f"terraform {v} is too old: 1.10 or newer (S3 state locking)")
    if shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        bad.append("Docker is not running")
    if shutil.which("gh") and subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0:
        good("GitHub CLI logged in: the bootstrap stack manages the CI environments and variables")
    else:
        warn.append("GitHub CLI not logged in (`gh auth login`): AWS deploys, but CI/CD is not wired to GitHub")

    signed_in = False
    if shutil.which("aws"):
        ident = subprocess.run(["aws", "sts", "get-caller-identity", "--output", "json"], capture_output=True, text=True)
        signed_in = ident.returncode == 0
        if signed_in:
            good(f"AWS identity {json.loads(ident.stdout)['Arn']}  region {c.region}")
        else:
            bad.append("AWS CLI has no valid credentials (`aws configure` or `aws login`)")

    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("TF_VAR_allowed_cidrs"):
        cidrs = allowed_cidrs()
        (warn.append if "0.0.0.0/0" in cidrs else good)(f"console reachable from {', '.join(cidrs)}")
    present = [k for k in TRAINING_KEYS if os.getenv(k)]
    good(f".env training settings present: {', '.join(present) or 'none'} (python deploy/ops.py secrets copies them)")
    import ingest  # argus_sample_data/ingest.py
    kit_problems = ingest.check(deep=False)
    (bad.append(f"argus_sample_data is incomplete ({kit_problems[0]}): restore it from git") if kit_problems
     else good("argus_sample_data complete (files and row counts as in its manifest)"))
    if os.getenv("TF_VAR_gpu_host_enabled", "true").lower() == "false":
        warn.append("TF_VAR_gpu_host_enabled=false: no Fraud Model API on AWS (every payment fail-open)")

    if signed_in:  # isolation (read-only)
        aws = lambda *a: subprocess.run(["aws", *a, "--region", c.region, "--output", "text"],  # noqa: E731
                                        capture_output=True, text=True)
        deployed = aws("s3api", "head-bucket", "--bucket", c.state_bucket).returncode == 0
        vpcs = len(aws("ec2", "describe-vpcs", "--query", "Vpcs[].VpcId").stdout.split())
        q = aws("service-quotas", "get-service-quota", "--service-code", "vpc", "--quota-code", "L-F678F1CE",
                "--query", "Quota.Value").stdout.strip()
        quota = int(float(q)) if q and q != "None" else 5
        if deployed:
            good(f"existing {c.name} state found: this updates the same stack")
        elif vpcs >= quota:
            bad.append(f"{vpcs}/{quota} VPCs used in {c.region}: raise the quota (this project needs its own VPC)")
        else:
            good(f"VPC quota: {vpcs}/{quota} used; this project adds its own VPC")
        # G and VT instances (g6/g5/g6e.xlarge = 4 vCPU each, one shared quota): 0 on new accounts
        if os.getenv("TF_VAR_gpu_host_enabled", "true").lower() != "false":
            spot = os.getenv("TF_VAR_gpu_spot", "false").lower() == "true"
            gq = aws("service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code",
                     "L-3819A6DF" if spot else "L-DB2E81BA", "--query", "Quota.Value").stdout.strip()
            if gq and gq != "None" and float(gq) < 4:
                bad.append(f"EC2 {'spot' if spot else 'on-demand'} G/VT vCPU quota is {gq} in {c.region}: request 4+ "
                           "(Service Quotas -> EC2 -> Running On-Demand G and VT instances) or set TF_VAR_gpu_host_enabled=false")
            elif gq and gq != "None":
                good(f"EC2 G/VT vCPU quota {float(gq):.0f} (the GPU host needs 4: one of {gpu_types_text(c.env)})")
        if not deployed:
            clashes = []
            if c.name in [a.rsplit("/", 1)[-1] for a in aws("ecs", "list-clusters", "--query", "clusterArns").stdout.split()]:
                clashes.append(f"ECS cluster {c.name}")
            clashes += [f"ECR {r}" for r in aws("ecr", "describe-repositories", "--query",
                                                "repositories[].repositoryName").stdout.split() if r.startswith(c.name + "/")]
            clashes += [f"ALB {n}" for n in aws("elbv2", "describe-load-balancers", "--query",
                                                "LoadBalancers[].LoadBalancerName").stdout.split() if n.startswith(c.name)]
            clashes += [f"IAM role {n}" for n in aws("iam", "list-roles", "--query",
                                                     f"Roles[?starts_with(RoleName,'{c.name}')].RoleName").stdout.split()]
            clashes += [f"Kinesis stream {n}" for n in aws("kinesis", "list-streams", "--query", "StreamNames").stdout.split()
                        if n.startswith(c.name + "-")]
            clashes += [f"secret {n}" for n in aws("secretsmanager", "list-secrets", "--query",
                                                   "SecretList[].Name").stdout.split() if n.startswith(c.name + "/")]
            clashes += [f"log group {n}" for n in aws("logs", "describe-log-groups", "--log-group-name-prefix",
                                                      f"/ecs/{c.name}", "--query", "logGroups[].logGroupName").stdout.split()]
            if clashes:
                bad.append("names this project would create already exist (not managed by it): " + ", ".join(clashes))
            else:
                good(f"no existing resource uses the '{c.name}' names: nothing else in {c.region} is touched")

    for w in warn:
        print(f"  \033[33mWARN\033[0m {w}")
    for b in bad:
        print(f"  \033[31mFAIL\033[0m {b}")
    print("\n  " + ("\033[32mready to deploy\033[0m" if not bad else "\033[31mfix the FAIL lines, then re-run\033[0m"))
    return not bad


# ------------------------------------------------------------------ terraform helpers
def backend_config(c: Ctx, key: str) -> list[str]:
    """The S3 backend: one bucket per account and region, one key per stack, a lock file next to the state."""
    return [f"-backend-config=bucket={c.state_bucket}", f"-backend-config=key={c.project}/{key}/terraform.tfstate",
            f"-backend-config=region={c.region}", "-backend-config=encrypt=true", "-backend-config=use_lockfile=true"]


def tf_init(c: Ctx) -> None:
    import dataset_bundle  # the dataset Lambda's folder: Terraform zips it (plan, apply and destroy read it)
    dataset_bundle.build(quiet=True)
    run(["terraform", f"-chdir={INFRA}", "init", "-input=false", "-reconfigure", *backend_config(c, c.env)])


def tf_vars(c: Ctx, tag: str | None = None) -> list[str]:
    """The environment's values file, then this machine's settings. A command-line -var wins over the file (a TF_VAR_*
    environment variable alone would lose to it), so TF_VAR_* of the environment or .env still override one value."""
    values = INFRA / "environments" / f"{c.env}.tfvars"
    if not values.exists():
        sys.exit(f"{values.relative_to(ROOT)} not found: copy environments/prod.tfvars for the environment '{c.env}'")
    over = {**saved_tf_vars(), "region": c.region, "project": c.project, "environment": c.env}
    if os.getenv("TF_VAR_allowed_cidrs"):
        over["allowed_cidrs"] = os.environ["TF_VAR_allowed_cidrs"]
    if tag:
        over["image_tag"] = tag
    return [f"-var-file=environments/{c.env}.tfvars"] + [f"-var={k}={v}" for k, v in sorted(over.items())]


def gpu_types_text(env: str) -> str:
    """The GPU types the host may get, as this deploy passes them: TF_VAR_gpu_instance_type (a pin), else
    TF_VAR_gpu_instance_types, else the environment file's gpu_instance_types (else variables.tf's default)."""
    if pin := os.getenv("TF_VAR_gpu_instance_type", "").strip():
        return pin
    listed = os.getenv("TF_VAR_gpu_instance_types", "")
    if not listed:
        values = INFRA / "environments" / f"{env}.tfvars"
        m = re.search(r"^gpu_instance_types\s*=\s*(\[[^\]]*\])", values.read_text(encoding="utf-8"), re.M) \
            if values.exists() else None
        listed = m.group(1) if m else '["g6.xlarge", "g5.xlarge", "g6e.xlarge"]'
    try:
        return ", ".join(json.loads(listed))
    except ValueError:
        return listed


def tf_outputs() -> dict:
    out = run(["terraform", f"-chdir={INFRA}", "output", "-json"], capture=True, check=False, quiet=True)
    try:
        return {k: v["value"] for k, v in json.loads(out or "{}").items()}
    except ValueError:
        return {}


def tf_output_raw(name: str) -> str:
    return run(["terraform", f"-chdir={INFRA}", "output", "-raw", name], capture=True, check=False, quiet=True)


def deployed_outputs(c: Ctx) -> dict:
    preflight(need_docker=False)
    tf_init(c)
    out = tf_outputs()
    if not out:
        sys.exit("not deployed (no Terraform outputs): python deploy/ops.py up")
    return out


def git(*args: str) -> subprocess.CompletedProcess | None:
    """A git command in the repository; None when git is not installed (a code export, a minimal container)."""
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    except OSError:
        return None


def git_tag() -> str:
    sha = git("rev-parse", "--short=10", "HEAD")
    if sha is not None and sha.returncode == 0 and sha.stdout.strip():
        status = git("status", "--porcelain")
        dirty = status.stdout.strip() if status is not None else ""
        return sha.stdout.strip() + ("-dirty" + time.strftime("%H%M%S") if dirty else "")
    return time.strftime("build-%Y%m%d-%H%M%S")


def detect_repo() -> str:
    r = git("remote", "get-url", "origin")
    url = r.stdout if r is not None else ""
    m = re.search(r"github\.com[:/]([^/]+/[^/.\s]+?)(?:\.git)?\s*$", url)
    return m.group(1) if m else ""


def boot_state() -> str:
    """`terraform state list` of the bootstrap ('' before its first apply)."""
    r = subprocess.run(["terraform", f"-chdir={BOOT}", "state", "list"], capture_output=True, text=True)
    return r.stdout or ""


def owns_oidc() -> bool:
    """True if the GitHub OIDC provider is in the bootstrap state (created by this project)."""
    return "aws_iam_openid_connect_provider.github" in boot_state()


def owns_github() -> bool:
    """True if the bootstrap state holds GitHub resources (CI environments, Actions variables)."""
    return any(line.startswith(("github_", "data.github_")) for line in boot_state().splitlines())


def github_token(c: Ctx) -> str:
    """The operator's `gh` login, for the bootstrap's GitHub provider: '' in CI (it never runs the bootstrap), without
    a repository or without `gh auth login`. Never printed, never written to a file."""
    if os.getenv("GITHUB_ACTIONS") == "true" or not c.repo or not shutil.which("gh"):
        return ""
    r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


class github_login:
    """GITHUB_TOKEN set for the bootstrap's Terraform commands only (the GitHub provider reads it), then removed."""
    def __init__(self, token: str):
        self.token, self.before = token, None

    def __enter__(self):
        self.before = os.environ.get("GITHUB_TOKEN")
        if self.token:
            os.environ["GITHUB_TOKEN"] = self.token
        return self

    def __exit__(self, *exc):
        if self.before is None:
            os.environ.pop("GITHUB_TOKEN", None)
        else:
            os.environ["GITHUB_TOKEN"] = self.before


def bucket_exists(name: str) -> bool:
    return subprocess.run(["aws", "s3api", "head-bucket", "--bucket", name], capture_output=True).returncode == 0


def boot_backend(c: Ctx, remote: bool) -> None:
    """Where the bootstrap's state lives. In the state bucket (remote), like the main stack's, so every operator machine
    works from the same state; a local file only before that bucket exists and while `down --all` destroys it. Moving
    between the two copies the state (-migrate-state); a local file left by an older version is moved into the bucket."""
    if remote:
        BOOT_LOCAL.unlink(missing_ok=True)
        config = backend_config(c, "bootstrap")
    else:
        BOOT_LOCAL.write_text('terraform {\n  backend "local" {} # written by deploy/ops.py (git-ignored)\n}\n',
                              encoding="utf-8", newline="\n")
        config = []
    run(["terraform", f"-chdir={BOOT}", "init", "-input=false", "-migrate-state", "-force-copy", *config])
    if remote and "aws_s3_bucket.state" in run(["terraform", f"-chdir={BOOT}", "state", "list"], capture=True,
                                               check=False, quiet=True):
        for f in ("terraform.tfstate", "terraform.tfstate.backup"):  # copied into the bucket: no second copy
            (BOOT / f).unlink(missing_ok=True)


def boot_vars(c: Ctx, create_oidc: bool, manage_github: bool = False) -> list[str]:
    """The bootstrap's values. With manage_github, also what CI deploys with (the repository variables): the allow-list
    and TF_VARS of this machine, so the next push never redeploys with older ones. No secret goes to GitHub."""
    tf = lambda v: "true" if v else "false"  # noqa: E731
    out = [f"-var=project={c.project}", f"-var=region={c.region}", f"-var=github_repo={c.repo}",
           f"-var=create_oidc_provider={tf(create_oidc)}", f"-var=manage_github={tf(manage_github)}"]
    if manage_github:
        out += [f"-var=environment={c.env}", f"-var=allowed_cidrs={json.dumps(allowed_cidrs())}",
                f"-var=tf_vars={json.dumps(saved_tf_vars())}",
                f"-var=require_review={tf(os.getenv('GITHUB_REQUIRE_REVIEW', 'true').lower() != 'false')}"]
    return out


GITHUB_VARIABLES = ("AWS_ROLE_ARN", "AWS_REGION", "PROJECT", "ENVIRONMENT", "ALLOWED_CIDRS", "TF_VARS")
CI_ENVIRONMENTS = ("production-plan", "production")   # the deploy role trusts only these (bootstrap/main.tf)


def adopt_github(c: Ctx, args: list[str]) -> None:
    """Earlier versions set the CI variables and environments with `gh`, outside Terraform: what already exists in the
    repository is imported into the bootstrap state once (creating it again would fail), then Terraform owns it."""
    state, repo = boot_state(), c.repo.split("/")[1]

    def adopt(address: str, ident: str) -> None:
        if address not in state:
            run(["terraform", f"-chdir={BOOT}", "import", "-input=false", *args, address, ident], check=False)

    for name in GITHUB_VARIABLES:
        if subprocess.run(["gh", "variable", "get", name, "-R", c.repo], capture_output=True).returncode == 0:
            adopt(f'github_actions_variable.ci["{name}"]', f"{repo}:{name}")
    for env in CI_ENVIRONMENTS:
        if subprocess.run(["gh", "api", f"repos/{c.repo}/environments/{env}"], capture_output=True).returncode != 0:
            continue
        adopt(f'github_repository_environment.ci["{env}"]', f"{repo}:{env}")
        policy = run(["gh", "api", f"repos/{c.repo}/environments/{env}/deployment-branch-policies", "--jq",
                      '.branch_policies[] | select(.name == "main") | .id'], capture=True, check=False, quiet=True)
        if policy.isdigit():
            adopt(f'github_repository_environment_deployment_policy.main_only["{env}"]', f"{repo}:{env}:{policy}")


# ------------------------------------------------------------------ bootstrap + GitHub
GH_LOGIN_NEEDED = ("the bootstrap stack holds this repository's CI environments and variables: log in to GitHub "
                   "(`gh auth login`) and run the command again, so Terraform can {} them")


def bootstrap(c: Ctx) -> dict:
    """The state bucket, the GitHub OIDC deploy role and, with `gh` logged in, the GitHub side of CI/CD: the two
    environments (main only, `production` waits for a reviewer) and the Actions variables, as code like the
    rest of the stack, so `down --all` removes them. Local runs only: CI never applies the bootstrap."""
    log("Bootstrap: Terraform state bucket + GitHub Actions OIDC deploy role + the repository's CI settings")
    remote = bucket_exists(c.state_bucket)
    boot_backend(c, remote)
    providers = run(["aws", "iam", "list-open-id-connect-providers", "--output", "json"], capture=True, quiet=True)
    create = owns_oidc() or "token.actions.githubusercontent.com" not in providers  # never take over someone else's
    token = github_token(c)
    if not token and owns_github():
        sys.exit(GH_LOGIN_NEEDED.format("update"))   # without the login Terraform would plan to remove them
    args = boot_vars(c, create, manage_github=bool(token))
    with github_login(token):
        if token:
            adopt_github(c, args)
        run(["terraform", f"-chdir={BOOT}", "apply", "-auto-approve", "-input=false", *args])
    c.github_synced = True
    if not remote:
        log(f"The bootstrap's state -> s3://{c.state_bucket}/{c.project}/bootstrap/ (the bucket it just created)")
        boot_backend(c, True)
    out = {k: v["value"] for k, v in json.loads(run(["terraform", f"-chdir={BOOT}", "output", "-json"],
                                                    capture=True, quiet=True)).items()}
    if out.get("github_variables"):
        print(f"  GitHub repo {c.repo}: environments {', '.join(CI_ENVIRONMENTS)} (main only) and variables "
              f"{', '.join(out['github_variables'])}")
    elif c.repo:
        print("  gh not logged in: the repository's CI environments and variables were not set (`gh auth login`, "
              "then `python deploy/ops.py bootstrap`)")
    return out


# ------------------------------------------------------------------ images, code, datasets, secrets
def image_exists(c: Ctx, name: str, tag: str) -> bool:
    return subprocess.run(["aws", "ecr", "describe-images", "--repository-name", f"{c.name}/{name}", "--image-ids",
                           f"imageTag={tag}"], capture_output=True).returncode == 0


def build_push(c: Ctx, tag: str, names=tuple(IMAGES)) -> None:
    """Each image once per tag: the registries are immutable (a tag is always the same image, the services name it),
    so a tag already pushed is kept, never pushed over. No `latest`: nothing runs an image by a moving name."""
    log(f"Build + push {', '.join(names)} to {c.registry}/{c.name}/*:{tag}")
    todo = [n for n in names if not image_exists(c, n, tag)]
    for name in sorted(set(names) - set(todo)):
        print(f"  {name}:{tag} is in ECR already (immutable tags): kept")
    if not todo:
        return
    password = run(["aws", "ecr", "get-login-password", "--region", c.region], capture=True, quiet=True)
    run(["docker", "login", "--username", "AWS", "--password-stdin", c.registry], input_=password)
    for name in todo:
        url = f"{c.registry}/{c.name}/{name}:{tag}"
        args = ["--build-arg", f"PIP_INDEX_URL={os.environ['PIP_INDEX_URL']}"] if os.getenv("PIP_INDEX_URL") else []
        run(["docker", "build", "--platform", "linux/amd64", *args, "-t", url, IMAGES[name]])
        run(["docker", "push", url])
        run(["docker", "image", "rm", url], check=False, quiet=True, capture=True)  # pushed: no local copy left


def upload_code(c: Ctx, tag: str) -> str:
    """The code tarball -> s3://<models>/code/argus-<tag>.tar.gz and its training profiles -> code/configs/; the SSM
    code parameter points at the tarball (the GPU host rebuilds scoring when it changes, a training VM downloads it)."""
    from bundle import code_tar  # deploy/hyperstack/bundle.py (standard library)
    key = f"code/argus-{tag}.tar.gz"
    log(f"Code tarball -> s3://{c.bucket('models')}/{key}")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "code.tar.gz"
        path.write_bytes(code_tar(ROOT, CODE))
        print(f"  {path.stat().st_size / 1024 ** 2:.1f} MB ({', '.join(CODE)})")
        run(["aws", "s3", "cp", path, f"s3://{c.bucket('models')}/{key}", "--only-show-errors"])
    # the profiles of this code, readable without unpacking it: the console lists and checks them (training VM:
    # profile, overrides) and the retrain Lambda refuses a profile the code does not have. --delete: a profile
    # removed from the repository is no longer offered.
    run(["aws", "s3", "sync", ROOT / "training" / "configs", f"s3://{c.bucket('models')}/{CONFIGS_KEY}",
         "--exclude", "*", "--include", "*.yaml", "--delete", "--only-show-errors"])
    run(["aws", "ssm", "put-parameter", "--name", f"/{c.name}/code", "--value", key, "--type", "String",
         "--overwrite"], quiet=True, capture=True)
    return key


def seed_dataset(c: Ctx, force: bool = False) -> None:
    """argus_sample_data -> the data bucket: the dataset under dataset/<version>/ and its archive (what a training VM
    and the GPU host unpack), checked before and verified after (argus_sample_data/ingest.py), and the labelled holdout
    under holdout/ (the stream producer replays it). Without force, a dataset already complete in S3 is left as it is."""
    import ingest  # argus_sample_data/ingest.py (standard library)
    data_bucket = c.bucket("data")
    if force or ingest.verify(data_bucket):
        log(f"Dataset argus_sample_data -> s3://{data_bucket}/dataset/")
        ingest.upload(data_bucket)
        problems = ingest.verify(data_bucket)
        if problems:
            sys.exit("the dataset in S3 does not match argus_sample_data:\n  " + "\n  ".join(problems[:20]))
    else:
        print(f"  dataset: s3://{data_bucket}/{ingest.prefix()} complete")
    # --no-paginate: the raw response (the CLI's paginator drops KeyCount, which made it always look empty)
    have = subprocess.run(["aws", "s3api", "list-objects-v2", "--bucket", data_bucket, "--prefix", "holdout/",
                           "--max-keys", "1", "--no-paginate", "--query", "KeyCount", "--output", "text"],
                          capture_output=True, text=True)
    if force or have.returncode != 0 or have.stdout.strip() in ("", "0", "None"):
        log(f"Holdout -> s3://{data_bucket}/holdout/")
        run(["aws", "s3", "sync", HOLDOUT, f"s3://{data_bucket}/holdout/", "--only-show-errors"])


def load_database(out: dict, force: bool = False, target: str = "aws") -> dict:
    """The dataset Lambda: the data bucket's dataset -> the database argus_data (sql/argus_dataset.sql: create ->
    load -> lockdown -> report). Without force, rows already there are kept (a new dataset version resets first);
    force reloads every table. Prints the report, keeps it for the UI (training/outputs/_dataset/<target>.json) and
    stops when the database does not match the dataset."""
    import ingest
    log(f"Dataset -> the database ({out.get('dataset_database', 'argus_data')}) through {out['dataset_function']}"
        + (" (reload)" if force else ""))
    rep = invoke(out["dataset_function"], {"action": "ingest", "force": force}, timeout_s=960) or {}
    keep_report(rep, target)
    for line in rep.get("log", []):
        print("  " + line)
    if "tables" in rep:
        ingest.print_report(rep)
    if not rep.get("ok"):
        sys.exit("the dataset Lambda did not load the dataset: "
                 f"{rep.get('error') or rep.get('errorMessage') or 'see the report above'}")
    return rep


def keep_report(rep: dict, target: str) -> None:
    """The last report per target (aws | floci) for the UI on this machine."""
    REPORTS.mkdir(parents=True, exist_ok=True)
    rep = {**rep, "target": target, "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    (REPORTS / f"{target}.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")


def ssh_public_key() -> str:
    """The operator's SSH public key (HYPERSTACK_SSH_KEY or ~/.ssh/id_ed25519), registered as the key pair of scheduled
    training VMs. No SSH port is opened on them: a failure is reported to handover/<run>/FAILED instead."""
    keys = [os.environ["HYPERSTACK_SSH_KEY"]] if os.getenv("HYPERSTACK_SSH_KEY") else \
        [str(Path.home() / ".ssh" / n) for n in ("id_ed25519", "id_rsa")]
    for key in keys:
        pub = Path(key + ".pub")
        if pub.exists():
            return pub.read_text(encoding="utf-8").strip()
    return ""


def secrets(c: Ctx, out: dict | None = None) -> None:
    """.env -> Secrets Manager <name>/training (merged with what is there; values never printed)."""
    out = out or deployed_outputs(c)
    arn = out["training_secret_arn"]
    current = aws_json("secretsmanager", "get-secret-value", "--secret-id", arn, "--query", "SecretString",
                       check=False) or "{}"
    kept = json.loads(current) if isinstance(current, str) else {}
    # only the keys this code writes: a key an earlier version wrote (and nothing reads any more) is dropped
    values = {k: kept[k] for k in (*TRAINING_KEYS, "HYPERSTACK_SSH_PUBLIC_KEY") if kept.get(k)}
    values.update({k: os.environ[k] for k in TRAINING_KEYS if os.getenv(k)})
    values["ARGUS_HANDOVER_KEY_ID"] = out["handover_key_id"]
    values["ARGUS_HANDOVER_KEY_SECRET"] = tf_output_raw("handover_key_secret")
    if pub := ssh_public_key():
        values["HYPERSTACK_SSH_PUBLIC_KEY"] = pub
    with tempfile.TemporaryDirectory() as tmp:  # a file, never a command line (process lists show arguments)
        f = Path(tmp) / "s.json"
        f.write_text(json.dumps(values), encoding="utf-8")
        run(["aws", "secretsmanager", "put-secret-value", "--secret-id", arn, "--secret-string", f"file://{f}"],
            quiet=True, capture=True)
    missing = [k for k in ("HYPERSTACK_API_KEY",) if not values.get(k)]
    print(f"  {out['training_secret_arn'].split(':')[-1]}: {len(values)} keys"
          + (f" (missing: {', '.join(missing)}: scheduled training needs them)" if missing else ""))


def handover_env(c: Ctx, write: bool) -> None:
    out = deployed_outputs(c)
    lines = {"ARGUS_MODEL_BUCKET": out["model_bucket"], "ARGUS_HANDOVER_KEY_ID": out["handover_key_id"],
             "ARGUS_HANDOVER_KEY_SECRET": tf_output_raw("handover_key_secret"), "AWS_REGION": c.region}
    if write:
        env_set(ROOT / ".env", lines)
        print(f"  .env: {', '.join(lines)} set (deploy/hyperstack/hs.py copies them to the training VM)")
    else:   # never the secret on a screen or in a log (CLAUDE.md): --write puts it straight into .env
        print("# the training VM's upload-only S3 key: python deploy/ops.py handover-env --write puts them in .env")
        print("\n".join(f"{k}={'<hidden: use --write>' if k.endswith('SECRET') else v}" for k, v in lines.items()))


# ------------------------------------------------------------------ deploy: plan -> (review) -> apply
def plan(c: Ctx, tag: str, plan_file: Path = PLAN, replace: tuple[str, ...] = ()) -> dict:
    """Everything a plan needs, then the plan itself, saved. The registries come first (one targeted apply, a no-op
    once they exist) because the services name images that must be in ECR. Writes plan_file and plan_file.json (the
    plan as JSON: what Checkov scans and the summary reads). Returns the counts of the planned changes.
    replace: resource addresses planned as replaced (-replace): the GPU fleet an earlier run left empty."""
    preflight()
    os.environ["TF_VAR_allowed_cidrs"] = json.dumps(allowed_cidrs())
    tf_init(c)
    log("The image registries (ECR) first: the services name images that must exist")
    run(["terraform", f"-chdir={INFRA}", "apply", "-auto-approve", "-input=false", "-target=module.registry",
         *tf_vars(c, tag)])
    build_push(c, tag)
    log(f"terraform plan -> {plan_file.relative_to(ROOT)}")
    run(["terraform", f"-chdir={INFRA}", "plan", "-input=false", f"-out={plan_file}",
         *[f"-replace={r}" for r in replace], *tf_vars(c, tag)])
    shown = run(["terraform", f"-chdir={INFRA}", "show", "-json", plan_file], capture=True, quiet=True)
    plan_file.with_suffix(".json").write_text(shown, encoding="utf-8")
    counts = plan_counts(json.loads(shown))
    print("  plan: " + ", ".join(f"{n} to {k}" for k, n in counts.items()))
    return counts


def plan_counts(plan_json: dict) -> dict:
    """{'add': n, 'change': n, 'replace': n, 'destroy': n} from `terraform show -json <plan>`."""
    counts = {"add": 0, "change": 0, "replace": 0, "destroy": 0}
    for rc in plan_json.get("resource_changes", []):
        actions = rc.get("change", {}).get("actions", [])
        key = "replace" if {"create", "delete"} <= set(actions) else \
            {"create": "add", "update": "change", "delete": "destroy"}.get(actions[0] if actions else "", "")
        if key:
            counts[key] += 1
    return counts


def plan_tag(plan_file: Path) -> str:
    """The image tag a saved plan deploys: the code tarball uploaded after it must be the same version."""
    shown = run(["terraform", f"-chdir={INFRA}", "show", "-json", plan_file], capture=True, quiet=True)
    return json.loads(shown).get("variables", {}).get("image_tag", {}).get("value", "")


def apply(c: Ctx, plan_file: Path = PLAN, wait: bool = True) -> dict:
    """Exactly the saved plan (Terraform refuses it if the state changed since), then what lives outside Terraform:
    the code tarball and the dataset (S3), the dataset in the database, the training secret."""
    preflight(need_docker=False)
    if not plan_file.exists():
        sys.exit(f"no saved plan at {plan_file}: python deploy/ops.py plan")
    tf_init(c)
    tag = plan_tag(plan_file)
    log("terraform apply (the saved plan: VPC, WAF + ALB + Cognito, ECS, RDS, GPU host, Kinesis, Firehose, Lambda, "
        "CloudWatch)")
    run(["terraform", f"-chdir={INFRA}", "apply", "-input=false", plan_file])
    for f in (plan_file, plan_file.with_suffix(".json")):   # applied: a saved plan cannot be applied twice
        f.unlink(missing_ok=True)
    out = tf_outputs()
    upload_code(c, tag)
    seed_dataset(c)
    load_database(out)
    if os.getenv("GITHUB_ACTIONS") != "true":
        secrets(c, out)
    if wait and out.get("services"):
        log("Waiting for the ECS services to become stable (~5 min)")
        if subprocess.run(["aws", "ecs", "wait", "services-stable", "--cluster", out["cluster"],
                           "--services", *out["services"]]).returncode != 0:
            print("  (not stable yet: `python deploy/ops.py status`)")
    summary(out)
    if not c.github_synced and github_token(c):   # '' in CI: it never applies the bootstrap
        bootstrap(c)   # the CI variables follow this machine's allow-list and TF_VARS (`up` applied them already)
    return out


GPU_FLEET = "module.gpu_host.aws_ec2_fleet.gpu[0]"
GPU_RETRY_S = 30


def gpu_fleet_empty() -> bool:
    """True when the GPU fleet is in the state without an instance: AWS had none of gpu_instance_types in stock in
    the host's subnets (the fleet's postcondition failed the apply). Any other failure leaves this False."""
    shown = run(["terraform", f"-chdir={INFRA}", "state", "show", "-no-color", GPU_FLEET],
                capture=True, check=False, quiet=True)
    return bool(shown) and not re.search(r'"i-[0-9a-f]{8,17}"', shown)


def gpu_request(c: Ctx, tag: str) -> bool:
    """One more GPU fleet request and nothing else: a targeted apply that replaces the empty fleet (with only what it
    depends on, all in place already: launch template, network, IAM). About 20 s, where a whole plan + apply round
    takes minutes. True when AWS placed a host; False when none of the listed types was in stock; any other failure
    stops (SystemExit, with Terraform's output)."""
    cmd = ["terraform", f"-chdir={INFRA}", "apply", "-auto-approve", "-input=false", f"-target={GPU_FLEET}",
           f"-replace={GPU_FLEET}", *tf_vars(c, tag)]
    r = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    if r.returncode == 0:
        return True
    if "NO_GPU_CAPACITY" in (r.stdout or "") + (r.stderr or ""):
        return False
    sys.stderr.write((r.stderr or "") + (r.stdout or ""))
    sys.exit(f"the GPU request failed ({r.returncode}): {' '.join(cmd[:4])} ...")


def wait_for_gpu(c: Ctx, tag: str, deadline: float) -> None:
    """Ask AWS for the GPU host again every GPU_RETRY_S seconds (the fleet request alone) until one is placed, or stop
    at the deadline."""
    until = time.strftime("%H:%M", time.localtime(deadline))
    log(f"No GPU in stock in any listed type and zone: asking again every {GPU_RETRY_S} s, the GPU request alone "
        f"(until {until}; ARGUS_GPU_WAIT_MIN sets how long)")
    tries = 0
    while time.time() + GPU_RETRY_S <= deadline:
        time.sleep(GPU_RETRY_S)
        tries += 1
        if gpu_request(c, tag):
            log(f"GPU host placed (request {tries}): now the rest of the stack")
            return
        print(f"  {time.strftime('%H:%M:%S')} request {tries}: none in stock", flush=True)
    sys.exit(f"NO_GPU_CAPACITY: no listed GPU came into stock until {until}: run python deploy/ops.py up again later "
             "(ARGUS_GPU_WAIT_MIN sets how long it waits)")


def deploy(c: Ctx, tag: str, wait: bool = True) -> dict:
    """Plan, then apply that plan: what an operator runs by hand (CI runs the two apart, with a review between).
    GPUs sell out (Capacity Plan: the serving GPU): when AWS has none of the listed types in stock in either zone, the
    apply fails on the GPU fleet and the rest stays applied. Then only the GPU request is sent again, every
    GPU_RETRY_S seconds until ARGUS_GPU_WAIT_MIN (default 60) minutes have passed, so a GPU that frees up is taken
    within seconds; once one is placed, a whole plan + apply brings up the rest (the services that wait on it)."""
    deadline = time.time() + float(os.getenv("ARGUS_GPU_WAIT_MIN", "60")) * 60
    # An earlier `up` that ran out of time left the fleet empty in the state: its postcondition would fail the plan
    # itself, so the first plan asks for the GPU again.
    replace: tuple[str, ...] = (GPU_FLEET,) if gpu_fleet_empty() else ()
    while True:
        plan(c, tag, replace=replace)
        replace = ()
        try:
            return apply(c, wait=wait)
        except SystemExit:
            if not gpu_fleet_empty() or time.time() + GPU_RETRY_S > deadline:
                raise
        wait_for_gpu(c, tag, deadline)


def summary(out: dict) -> None:
    log("ARGUS on AWS")
    for k in ("console_url", "mlflow_url", "stream_api_docs", "cloudwatch_dashboard", "gpu_instance_id",
              "gpu_instance_type", "model_bucket", "audit_bucket", "retrain_function"):
        if out.get(k):
            print(f"  {k:22s} {out[k]}")
    print("  Next: python deploy/ops.py user add <email> mlops   (console login: password + authenticator app)\n"
          "        hand a trained run over (python deploy/hyperstack/hs.py handover <run>), then activate it in the console\n"
          "        (or python deploy/ops.py serve <run>). The GPU host builds its images on first boot (~15-25 min).")


# ------------------------------------------------------------------ serving, registry, training
def gpu_command(c: Ctx, out: dict, script: str, timeout_s: int = 900) -> str:
    """Run a shell script on the GPU host (SSM Run Command) and return its output."""
    iid = out.get("gpu_instance_id")
    if not iid:
        sys.exit("no GPU host (gpu_host_enabled = false)")
    cmd = aws_json("ssm", "send-command", "--instance-ids", iid, "--document-name", "AWS-RunShellScript",
                   "--timeout-seconds", "60", "--parameters", json.dumps({"commands": [script],
                                                                          "executionTimeout": [str(timeout_s)]}))
    cid = cmd["Command"]["CommandId"]
    deadline = time.time() + timeout_s + 60
    while time.time() < deadline:
        time.sleep(5)
        inv = aws_json("ssm", "get-command-invocation", "--command-id", cid, "--instance-id", iid, check=False)
        if inv and inv.get("Status") not in ("Pending", "InProgress", "Delayed"):
            if inv["Status"] != "Success":
                sys.stderr.write(inv.get("StandardErrorContent", ""))
                sys.exit(f"GPU host command {inv['Status']}")
            return inv.get("StandardOutputContent", "")
    sys.exit("GPU host command timed out")


def serve(c: Ctx, run_name: str) -> None:
    if not RUN_RE.match(run_name):
        sys.exit("run: lower-case letters, digits, _ and - (2-63)")
    out = deployed_outputs(c)
    bucket = out["model_bucket"]
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "bundle.json"
        if subprocess.run(["aws", "s3", "cp", f"s3://{bucket}/models/{run_name}/bundle.json", str(f),
                           "--only-show-errors"], capture_output=True).returncode != 0:
            sys.exit(f"{run_name} is not registered (no s3://{bucket}/models/{run_name}/bundle.json): hand it over "
                     "first (python deploy/hyperstack/hs.py handover <run>)")
        bundle = json.loads(f.read_text(encoding="utf-8"))
    if why := run_refusal(bundle.get("status"), run_name):
        sys.exit(f"serve refused: {why}")
    log(f"Active run -> {run_name} (status {bundle.get('status')})")
    run(["aws", "ssm", "put-parameter", "--name", out["active_run_parameter"], "--value", run_name, "--type", "String",
         "--overwrite"], quiet=True, capture=True)
    body = gpu_command(c, out, "/opt/argus/bin/refresh.sh models >/dev/null 2>&1; for i in $(seq 1 60); do "
                               "curl -fs --max-time 3 http://127.0.0.1:8080/v1/health && exit 0; sleep 10; done; exit 1")
    ok, msg = describe_health(json.loads(body.strip().splitlines()[-1]))
    print(("  OK   " if ok else "  FAIL ") + msg)
    if not ok and msg.startswith("refused: "):
        run(["aws", "ssm", "put-parameter", "--name", out["active_run_parameter"], "--value", "none", "--type",
             "String", "--overwrite"], quiet=True, capture=True)
        sys.exit("serve refused: the active run was reset to none")


def invoke(function: str, payload: dict, check: bool = True, timeout_s: int = 60) -> dict | None:
    """`aws lambda invoke` -> the function's JSON result (None when the call failed and check is False). The payload
    goes in as a file (fileb://): the same with AWS CLI v1 and v2, and no JSON quoting on the command line. A long call
    (the dataset Lambda) gets a read timeout past its own, and no retry: a retried invoke would run it twice."""
    with tempfile.TemporaryDirectory() as tmp:
        p, f = Path(tmp) / "in.json", Path(tmp) / "out.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        cmd = ["aws", "lambda", "invoke", "--function-name", function, "--payload", f"fileb://{p}", str(f),
               "--cli-read-timeout", str(timeout_s)]
        env = {**os.environ, "AWS_MAX_ATTEMPTS": "1"} if timeout_s > 60 else None
        if timeout_s <= 60 and check:
            run(cmd, quiet=True, capture=True)
        else:
            done = subprocess.run(cmd, capture_output=True, text=True, env=env)
            if done.returncode != 0:
                if check:
                    sys.exit(f"aws lambda invoke {function} failed: {done.stderr.strip()[-600:]}")
                return None
        return json.loads(f.read_text(encoding="utf-8"))


def register(c: Ctx, run_name: str) -> None:
    out = deployed_outputs(c)
    print(json.dumps(invoke(out["registrar_function"], {"run": run_name}), indent=2))


def retrain_profile(value: str) -> str:
    """prod, smoke or a profile of this checkout's training/configs (the retrain Lambda checks it against the deployed
    code again); never base (only extended)."""
    if value in ("prod", "smoke") or (re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$", value)
                                       and value != "base"
                                       and (ROOT / "training" / "configs" / f"{value}.yaml").is_file()):
        return value
    raise argparse.ArgumentTypeError(f"'{value}': prod, smoke or a profile in training/configs (not base)")


def retrain(c: Ctx, action: str, profile: str, run_name: str, vm_id: str, flavor: str = "",
            overrides: list[str] | None = None, resume: bool = False) -> None:
    """The retrain Lambda, as the AWS console's Launch page calls it (MLOPS-01): the same profile, machine size,
    overrides and resume options; the Lambda validates them all before a VM is created."""
    out = deployed_outputs(c)
    payload = {"action": action}
    if action == "start":
        payload.update(profile=profile, run_name=run_name or f"argus_{time.strftime('%Y%m%d')}",
                       requested_by=os.getenv("USER") or os.getenv("USERNAME") or "ops.py", approved_by="ops.py",
                       reason="started from deploy/ops.py")
        if flavor:
            payload["flavor"] = flavor
        if overrides:
            payload["overrides"] = list(overrides)
        if resume:
            payload["resume"] = True
    elif action == "stop":
        payload["vm_id"] = vm_id
    result = invoke(out["retrain_function"], payload)
    print(json.dumps(result, indent=2))
    if result.get("ok") is False:
        sys.exit(1)


def user(c: Ctx, action: str, email: str, groups: list[str]) -> None:
    out = deployed_outputs(c)
    pool = out["cognito_user_pool_id"]
    if action == "list":
        users = aws_json("cognito-idp", "list-users", "--user-pool-id", pool) or {}
        for u in users.get("Users", []):
            mail = next((a["Value"] for a in u.get("Attributes", []) if a["Name"] == "email"), u["Username"])
            gs = aws_json("cognito-idp", "admin-list-groups-for-user", "--user-pool-id", pool, "--username",
                          u["Username"]) or {}
            print(f"  {mail:40s} {u.get('UserStatus'):24s} {', '.join(g['GroupName'] for g in gs.get('Groups', []))}")
        return
    bad = [g for g in groups if g not in GROUPS]
    if not email or "@" not in email or not groups or bad:
        sys.exit(f"usage: user add <email> <group> [...]  (groups: {', '.join(GROUPS)})")
    exists = subprocess.run(["aws", "cognito-idp", "admin-get-user", "--user-pool-id", pool, "--username", email],
                            capture_output=True).returncode == 0
    if not exists:
        run(["aws", "cognito-idp", "admin-create-user", "--user-pool-id", pool, "--username", email,
             "--user-attributes", f"Name=email,Value={email}", "Name=email_verified,Value=true",
             "--desired-delivery-mediums", "EMAIL"], quiet=True, capture=True)
        print(f"  {email}: invited (temporary password by e-mail; first sign-in sets a password and an authenticator app)")
    for g in groups:
        run(["aws", "cognito-idp", "admin-add-user-to-group", "--user-pool-id", pool, "--username", email,
             "--group-name", g], quiet=True, capture=True)
    print(f"  {email}: groups {', '.join(groups)}")


def status(c: Ctx) -> None:
    out = deployed_outputs(c)
    summary(out)
    run(["aws", "ecs", "describe-services", "--cluster", out["cluster"], "--services", *out["services"],
         "--query", "services[].{service:serviceName,status:status,running:runningCount,desired:desiredCount,"
                    "rollout:deployments[0].rolloutState}", "--output", "table"], check=False, quiet=True)
    if out.get("gpu_instance_id"):
        st = aws_json("ec2", "describe-instances", "--instance-ids", out["gpu_instance_id"], "--query",
                      "Reservations[0].Instances[0].State.Name", check=False)
        print(f"  GPU host {out['gpu_instance_id']}: {st}")
    active = run(["aws", "ssm", "get-parameter", "--name", out["active_run_parameter"], "--query", "Parameter.Value",
                  "--output", "text"], capture=True, check=False, quiet=True)
    print(f"  active run: {active or '?'}")
    alarms = aws_json("cloudwatch", "describe-alarms", "--state-value", "ALARM", "--alarm-name-prefix", c.name,
                      "--query", "MetricAlarms[].AlarmName", check=False) or []
    print(f"  alarms firing: {', '.join(alarms) or 'none'}")


# ------------------------------------------------------------------ down + audit
def empty_bucket(bucket: str) -> None:
    """Every object version and delete marker, bypassing GOVERNANCE retention (the audit bucket's Object Lock).
    A COMPLIANCE-mode lock cannot be bypassed by anyone: then the bucket stays until its retention ends."""
    if subprocess.run(["aws", "s3api", "head-bucket", "--bucket", bucket], capture_output=True).returncode != 0:
        return
    log(f"Emptying s3://{bucket} (all versions)")
    while True:
        page = aws_json("s3api", "list-object-versions", "--bucket", bucket, "--max-items", "1000", check=False) or {}
        objs = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                for o in (page.get("Versions") or []) + (page.get("DeleteMarkers") or [])]
        if not objs:
            return
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "d.json"
            f.write_text(json.dumps({"Objects": objs, "Quiet": True}), encoding="utf-8")
            r = aws_json("s3api", "delete-objects", "--bucket", bucket, "--bypass-governance-retention",
                         "--delete", f"file://{f}", check=False) or {}
        if r.get("Errors"):
            print(f"  {len(r['Errors'])} objects could not be deleted (first: {r['Errors'][0].get('Message')}); "
                  "a COMPLIANCE lock keeps them until the retention ends")
            return


def stop_training_vms(c: Ctx, out: dict) -> None:
    """A training VM started by the retrain Lambda would outlive the stack (and its reaper): delete it first."""
    if not out.get("retrain_function"):
        return
    listed = invoke(out["retrain_function"], {"action": "status"}, check=False) or {}
    for vm in listed.get("vms", []):
        print(f"  deleting training VM {vm.get('name')} ({vm.get('id')})")
        invoke(out["retrain_function"], {"action": "stop", "vm_id": vm.get("id")}, check=False)


def down(c: Ctx, all_: bool = False, yes: bool = False) -> None:
    preflight(need_docker=False)
    if not yes and input(f"Destroy EVERY resource of '{c.name}' in {c.region} (account {c.account}): models, audit "
                         f"archive, database, secrets{' and the bootstrap stack' if all_ else ''}? "
                         "Type the name to confirm: ").strip() != c.name:
        sys.exit("aborted")
    remote = bucket_exists(c.state_bucket)
    if remote:
        tf_init(c)
        out = tf_outputs()
        if out.get("protect_data"):
            sys.exit(f"'{c.name}' has protect_data = true (deletion protection on the database, load balancer and "
                     f"login): set protect_data = false in environments/{c.env}.tfvars, deploy, then destroy")
        stop_training_vms(c, out)
        empty_bucket(out.get("audit_bucket") or c.bucket("audit"))  # Object Lock: force_destroy alone cannot
        log(f"terraform destroy {c.name} (only resources in this project's state)")
        os.environ.setdefault("TF_VAR_allowed_cidrs", json.dumps(["0.0.0.0/0"]))  # any value: destroy ignores it
        run(["terraform", f"-chdir={INFRA}", "destroy", "-auto-approve", "-input=false", *tf_vars(c)])
    else:
        print(f"state bucket {c.state_bucket} not found: the main stack is already gone")
    if all_:
        log("Destroying the bootstrap stack (state bucket, CI role, the repository's CI environments and "
            "variables), last")
        if remote or (BOOT / "terraform.tfstate").exists():
            boot_backend(c, remote=False)  # the state leaves the bucket first: the bucket is destroyed with it
            token = github_token(c)
            if not token and owns_github():
                sys.exit(GH_LOGIN_NEEDED.format("remove"))   # the main stack is gone; rerun `down --all` after login
            with github_login(token):
                run(["terraform", f"-chdir={BOOT}", "destroy", "-auto-approve", "-input=false",
                     *boot_vars(c, owns_oidc(), manage_github=bool(token))])
            for f in (BOOT_LOCAL, BOOT / "terraform.tfstate", BOOT / "terraform.tfstate.backup"):
                f.unlink(missing_ok=True)
        else:
            print("  no bootstrap state found (neither the state bucket nor a local state file)")
    audit(c)


def audit(c: Ctx) -> None:
    log(f"AWS resources still tagged Project={c.project} in {c.region}")
    r = run(["aws", "resourcegroupstaggingapi", "get-resources", "--tag-filters", f"Key=Project,Values={c.project}",
             "--query", "ResourceTagMappingList[].ResourceARN", "--output", "text"], capture=True, check=False, quiet=True)
    arns = [a for a in r.split() if a]
    print("\n".join("  " + a for a in arns) if arns else "  none")
    print("  (the tagging index can lag a few minutes after a destroy; KMS keys stay 'pending deletion' for 7 days\n"
          "   and cost nothing in that state)")


def main(argv=None) -> None:
    load_env(ROOT / ".env")
    restore_tf_vars()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--region", default=os.getenv("AWS_REGION", "ap-south-1"))
    p.add_argument("--project", default=os.getenv("PROJECT", "argus"))
    p.add_argument("--environment", default=os.getenv("ENVIRONMENT", "prod"))
    p.add_argument("--github-repo", default=os.getenv("GITHUB_REPO") or detect_repo(),
                   help="owner/repo allowed to deploy from GitHub Actions")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("up")
    s.add_argument("--tag")
    s.add_argument("--no-wait", action="store_true")
    sub.add_parser("check", help="read-only: settings and isolation before deploying")
    sub.add_parser("bootstrap")
    s = sub.add_parser("deploy", help="plan, then apply that plan")
    s.add_argument("--tag")
    s.add_argument("--no-wait", action="store_true")
    s = sub.add_parser("plan", help="registries + images, then a saved terraform plan (nothing else changes)")
    s.add_argument("--tag")
    s.add_argument("--out", type=Path, default=PLAN)
    s = sub.add_parser("apply", help="apply a saved plan, then code, dataset, database")
    s.add_argument("--plan", type=Path, default=PLAN)
    s.add_argument("--no-wait", action="store_true")
    s = sub.add_parser("images")
    s.add_argument("--tag")
    s.add_argument("names", nargs="*", default=[], help=f"some of: {', '.join(IMAGES)} (default: all)")
    sub.add_parser("code")
    s = sub.add_parser("dataset", help="the dataset -> S3 -> the database (the dataset Lambda), with its report")
    s.add_argument("--force", action="store_true", help="upload again and reload every table (a re-ingest)")
    s.add_argument("--report", action="store_true", help="only the database's report (nothing loaded)")
    sub.add_parser("secrets")
    s = sub.add_parser("handover-env")
    s.add_argument("--write", action="store_true")
    s = sub.add_parser("serve")
    s.add_argument("run")
    s = sub.add_parser("register")
    s.add_argument("run")
    s = sub.add_parser("retrain")
    s.add_argument("action", choices=["start", "status", "stop"])
    s.add_argument("--profile", default="prod", type=retrain_profile,
                   help="prod, smoke or another profile of training/configs (deployed with the code)")
    s.add_argument("--run", default="")
    s.add_argument("--flavor", default="", help="a machine size of the Terraform allowlist (hyperstack.flavors)")
    s.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE",
                   help="a training override, repeatable (keys of the profile only)")
    s.add_argument("--resume", action="store_true", help="continue the failed run from its partial.tar")
    s.add_argument("--vm-id", default="")
    s = sub.add_parser("user")
    s.add_argument("action", choices=["add", "list"])
    s.add_argument("email", nargs="?", default="")
    s.add_argument("groups", nargs="*")
    sub.add_parser("status")
    s = sub.add_parser("down")
    s.add_argument("--all", action="store_true")
    s.add_argument("-y", "--yes", action="store_true")
    sub.add_parser("audit")
    a = p.parse_args(argv)
    c = Ctx(a)
    if a.cmd == "check":
        sys.exit(0 if check(c) else 1)
    elif a.cmd == "up":
        if not check(c):
            sys.exit("pre-deploy check failed: nothing was created")
        preflight()
        bootstrap(c)
        deploy(c, a.tag or git_tag(), wait=not a.no_wait)
    elif a.cmd == "bootstrap":
        preflight(need_docker=False)
        bootstrap(c)
    elif a.cmd == "deploy":
        deploy(c, a.tag or git_tag(), wait=not a.no_wait)
    elif a.cmd == "plan":
        plan(c, a.tag or git_tag(), a.out.resolve())
    elif a.cmd == "apply":
        apply(c, a.plan.resolve(), wait=not a.no_wait)
    elif a.cmd == "images":
        if unknown := [n for n in a.names if n not in IMAGES]:
            sys.exit(f"unknown image(s) {', '.join(unknown)}: choose from {', '.join(IMAGES)}")
        preflight()
        build_push(c, a.tag or git_tag(), tuple(a.names) or tuple(IMAGES))
    elif a.cmd == "code":
        deployed_outputs(c)
        upload_code(c, git_tag())
    elif a.cmd == "dataset":
        out = deployed_outputs(c)
        if a.report:
            import ingest
            rep = invoke(out["dataset_function"], {"action": "report"}) or {}
            keep_report(rep, "aws")
            ingest.print_report(rep) if "tables" in rep else print(rep.get("error") or rep)
            sys.exit(0 if rep.get("ok") else 1)
        seed_dataset(c, force=a.force)
        load_database(out, force=a.force)
    elif a.cmd == "secrets":
        secrets(c)
    elif a.cmd == "handover-env":
        handover_env(c, a.write)
    elif a.cmd == "serve":
        serve(c, a.run)
    elif a.cmd == "register":
        register(c, a.run)
    elif a.cmd == "retrain":
        retrain(c, a.action, a.profile, a.run, a.vm_id, a.flavor, a.overrides, a.resume)
    elif a.cmd == "user":
        user(c, a.action, a.email, a.groups)
    elif a.cmd == "status":
        status(c)
    elif a.cmd == "down":
        down(c, a.all, a.yes)
    elif a.cmd == "audit":
        audit(c)


if __name__ == "__main__":
    main()
