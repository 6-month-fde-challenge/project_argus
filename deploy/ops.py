#!/usr/bin/env python3
"""ARGUS on AWS (Plan D: AWS serves, Hyperstack only trains), one command at a time (Windows, Linux, macOS, GitHub
Actions). Needs: aws, terraform, docker (+ gh for CI wiring).

    python deploy/ops.py check                    read-only: tools, AWS identity, settings, name clashes, quotas
    python deploy/ops.py up                       everything: check -> bootstrap (state bucket, CI role, GitHub settings)
                                                  -> deploy -> secrets -> the URLs
    python deploy/ops.py deploy [--tag T]         images (stream, platform, frontend, mlflow) -> ECR, the code tarball
                                                  and the datasets -> S3, terraform apply, wait (what CI runs)
    python deploy/ops.py images [--tag T]         only build + push the 4 images
    python deploy/ops.py code                     only upload the code tarball (the GPU host rebuilds scoring from it)
    python deploy/ops.py dataset                  (re)copy the holdout (stream producer) and the serving data (GPU host)
    python deploy/ops.py secrets                  .env -> Secrets Manager <name>/training (Supabase, HF, Hyperstack,
                                                  hand-over key, SSH public key): what scheduled training VMs need
    python deploy/ops.py handover-env [--write]   the 4 hand-over lines for the training .env (--write: into .env)
    python deploy/ops.py serve <run>              make <run> the GPU host's active run (refuses test / rejected runs)
    python deploy/ops.py register <run>           re-run the registrar for handover/<run>/ (verify, copy, MLflow)
    python deploy/ops.py retrain start|status|stop [--profile prod|smoke|<profile>] [--run R] [--flavor F]
                                                  [--set key=value ...] [--resume] [--vm-id ID]
    python deploy/ops.py user add <email> <group> [<group> ...]    console login (groups: analyst approver support mlops)
    python deploy/ops.py user list
    python deploy/ops.py status                   URLs, services, GPU host, active run, alarms
    python deploy/ops.py down [--all] [-y]        destroy EVERYTHING of the stack (empties the locked audit bucket
                                                  first) [--all: + the bootstrap state bucket and CI role, last]
    python deploy/ops.py audit                    any AWS resource still tagged Project=<project>

Settings come from the environment or the git-ignored .env next to docker-compose.yml:
  AWS_REGION (ap-south-1), PROJECT (argus), ENVIRONMENT (prod), GITHUB_REPO (owner/repo, default: the git remote)
  TF_VAR_allowed_cidrs   who may open the console (JSON list; default: this machine's public IP /32)
  TF_VAR_<name>          any Terraform variable, e.g. TF_VAR_alert_email=me@example.com, TF_VAR_gpu_host_enabled=false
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
DATA = ROOT / "training" / "data"
HOLDOUT = DATA / "raw" / "parquet" / "transactions" / "holdout"
# ECR repo <name>/<key> <- build context (+ Dockerfile). Scoring and training are NOT pushed: the GPU host builds them
# from the code tarball (no 13 GB upload from a laptop).
IMAGES = {"stream": ROOT / "stream", "platform": ROOT / "platform", "frontend": ROOT / "frontend",
          "mlflow": ROOT / "deploy" / "images" / "mlflow"}
# the code tarball: what the GPU host builds scoring from and what a scheduled training VM runs
CONFIGS_KEY = "code/configs/"   # s3://<models>/code/configs/<profile>.yaml (upload_code)
CODE = ("docker-compose.yml", "training", "scoring_api", "deploy/common.sh", "deploy/hyperstack")
# .env keys copied to Secrets Manager <name>/training (values never printed)
TRAINING_KEYS = ("SUPABASE_URL", "SUPABASE_KEY", "HF_TOKEN", "HYPERSTACK_API_KEY", "PIP_INDEX_URL")
GROUPS = ("analyst", "approver", "support", "mlops")
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
sys.path.insert(0, str(ROOT / "deploy" / "hyperstack"))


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

    def bucket(self, kind: str) -> str:   # data | audit | models | logs (storage.tf)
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
                "configs/prod_a100.yaml (terraform serving_config)")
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
        good("GitHub CLI logged in: CI/CD variables will be set")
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
    if not any(DATA.glob("db/*.parquet")):
        warn.append("training/data has no dataset on this machine: the GPU host gets no serving data until "
                    "`python deploy/ops.py dataset` runs after a dataset sync (argus.ps1 sync / prefetch)")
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
        # G and VT instances (g6.xlarge = 4 vCPU): the on-demand quota is 0 on new accounts
        if os.getenv("TF_VAR_gpu_host_enabled", "true").lower() != "false":
            spot = os.getenv("TF_VAR_gpu_spot", "false").lower() == "true"
            gq = aws("service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code",
                     "L-3819A6DF" if spot else "L-DB2E81BA", "--query", "Quota.Value").stdout.strip()
            if gq and gq != "None" and float(gq) < 4:
                bad.append(f"EC2 {'spot' if spot else 'on-demand'} G/VT vCPU quota is {gq} in {c.region}: request 4+ "
                           "(Service Quotas -> EC2 -> Running On-Demand G and VT instances) or set TF_VAR_gpu_host_enabled=false")
            elif gq and gq != "None":
                good(f"EC2 G/VT vCPU quota {float(gq):.0f} (the g6.xlarge GPU host needs 4)")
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
def tf_init(c: Ctx) -> None:
    run(["terraform", f"-chdir={INFRA}", "init", "-input=false", "-reconfigure",
         f"-backend-config=bucket={c.state_bucket}", f"-backend-config=key={c.project}/{c.env}/terraform.tfstate",
         f"-backend-config=region={c.region}", "-backend-config=encrypt=true", "-backend-config=use_lockfile=true"])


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


def owns_oidc() -> bool:
    """True if the GitHub OIDC provider is in the bootstrap state (created by this project)."""
    r = subprocess.run(["terraform", f"-chdir={BOOT}", "state", "list"], capture_output=True, text=True)
    return "aws_iam_openid_connect_provider.github" in (r.stdout or "")


# ------------------------------------------------------------------ bootstrap + GitHub
def bootstrap(c: Ctx) -> dict:
    log("Bootstrap: Terraform state bucket + GitHub Actions OIDC deploy role")
    providers = run(["aws", "iam", "list-open-id-connect-providers", "--output", "json"], capture=True, quiet=True)
    create = owns_oidc() or "token.actions.githubusercontent.com" not in providers  # never take over someone else's
    run(["terraform", f"-chdir={BOOT}", "init", "-input=false"])
    run(["terraform", f"-chdir={BOOT}", "apply", "-auto-approve", "-input=false",
         f"-var=github_repo={c.repo}", f"-var=create_oidc_provider={'true' if create else 'false'}"])
    out = {k: v["value"] for k, v in json.loads(run(["terraform", f"-chdir={BOOT}", "output", "-json"],
                                                    capture=True, quiet=True)).items()}
    if out.get("github_role_arn"):
        protect_environment(c)
        sync_github(c, {"AWS_ROLE_ARN": out["github_role_arn"], "AWS_REGION": c.region, "PROJECT": c.project,
                        "ENVIRONMENT": c.env})
    return out


def protect_environment(c: Ctx) -> None:
    """The deploy role trusts only the `production` environment: allow that environment on main only."""
    if not c.repo or not shutil.which("gh"):
        print("  gh not available: restrict the `production` environment to the main branch by hand "
              "(Settings -> Environments -> production -> Deployment branches)")
        return
    log(f"GitHub repo {c.repo}: environment `production` deploys from main only")
    run(["gh", "api", "-X", "PUT", f"repos/{c.repo}/environments/production", "--input", "-"], check=False,
        input_=json.dumps({"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}))
    run(["gh", "api", "-X", "POST", f"repos/{c.repo}/environments/production/deployment-branch-policies",
         "-f", "name=main", "-f", "type=branch"], check=False, quiet=True, capture=True)  # exists already: fine


def sync_github(c: Ctx, extra: dict | None = None) -> None:
    """The settings CI deploys with - allow-list, TF_VARS - set to what this machine just used, so the next push never
    redeploys with older ones. Local runs only: CI cannot (and must not) write them. No secret goes to GitHub."""
    if os.getenv("GITHUB_ACTIONS") == "true" or not c.repo or not shutil.which("gh"):
        return
    log(f"GitHub repo {c.repo}: Actions variables")
    for k, v in {**(extra or {}), "ALLOWED_CIDRS": json.dumps(allowed_cidrs()),
                 "TF_VARS": json.dumps(saved_tf_vars())}.items():
        if v:
            run(["gh", "variable", "set", k, "--body", v, "-R", c.repo], check=False)


# ------------------------------------------------------------------ images, code, datasets, secrets
def build_push(c: Ctx, tag: str, names=tuple(IMAGES)) -> None:
    log(f"Build + push {', '.join(names)} to {c.registry}/{c.name}/*:{tag}")
    password = run(["aws", "ecr", "get-login-password", "--region", c.region], capture=True, quiet=True)
    run(["docker", "login", "--username", "AWS", "--password-stdin", c.registry], input_=password)
    for name in names:
        url = f"{c.registry}/{c.name}/{name}"
        args = ["--build-arg", f"PIP_INDEX_URL={os.environ['PIP_INDEX_URL']}"] if os.getenv("PIP_INDEX_URL") else []
        run(["docker", "build", "--platform", "linux/amd64", *args, "-t", f"{url}:{tag}", "-t", f"{url}:latest",
             IMAGES[name]])
        run(["docker", "push", f"{url}:{tag}"])
        run(["docker", "push", f"{url}:latest"])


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


def supabase_holdout(dest: Path) -> bool:
    """Download parquet/transactions/holdout/ from the Supabase bucket (the same files the trainer syncs)."""
    url, key = os.getenv("SUPABASE_URL", "").rstrip("/"), os.getenv("SUPABASE_KEY", "")
    if not url or not key:
        return False
    auth = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    prefix = "parquet/transactions/holdout/"
    status, body = http(f"{url}/storage/v1/object/list/argus-data", "POST", auth,
                        json.dumps({"prefix": prefix, "limit": 1000}).encode(), timeout=60)
    if status != 200:
        print(f"  Supabase list failed ({status})")
        return False
    dest.mkdir(parents=True, exist_ok=True)
    for obj in (o for o in json.loads(body) if o["name"].endswith(".parquet")):
        req = urllib.request.Request(f"{url}/storage/v1/object/argus-data/{prefix}{obj['name']}", headers=auth)
        with urllib.request.urlopen(req, timeout=300) as r:
            (dest / obj["name"]).write_bytes(r.read())
    return any(dest.glob("*.parquet"))


def seed_dataset(c: Ctx, force: bool = False) -> None:
    """The labelled holdout -> s3://<data bucket>/holdout/ (the stream producer replays it), and the serving data
    (training/data: feature snapshot, prompts, rules) -> s3://<models>/data/ (the GPU host's Fraud Model API)."""
    data_bucket = c.bucket("data")
    # --no-paginate: the raw response (the CLI's paginator drops KeyCount, which made it always look empty)
    have = subprocess.run(["aws", "s3api", "list-objects-v2", "--bucket", data_bucket, "--prefix", "holdout/",
                           "--max-keys", "1", "--no-paginate", "--query", "KeyCount", "--output", "text"],
                          capture_output=True, text=True)
    if force or have.returncode != 0 or have.stdout.strip() in ("", "0", "None"):
        if any(HOLDOUT.glob("*.parquet")) or supabase_holdout(HOLDOUT):
            log(f"Holdout -> s3://{data_bucket}/holdout/")
            run(["aws", "s3", "sync", HOLDOUT, f"s3://{data_bucket}/holdout/", "--only-show-errors"])
        else:
            print("  holdout: none locally and no SUPABASE_URL / SUPABASE_KEY -> the producer sends synthetic traffic")
    if any(DATA.glob("db/*.parquet")):
        log(f"Serving data training/data -> s3://{c.bucket('models')}/data/")
        run(["aws", "s3", "sync", DATA, f"s3://{c.bucket('models')}/data/", "--only-show-errors",
             "--exclude", "*.tmp", "--exclude", "*.lock", "--exclude", ".cache/*"])
    else:
        print("  serving data: training/data/db is empty on this machine -> sync the dataset first "
              "(argus.ps1 sync, or docker compose run --rm trainer python -m argus_ft.supabase_data), then "
              "python deploy/ops.py dataset")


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
    values = json.loads(current) if isinstance(current, str) else {}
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
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_KEY", "HF_TOKEN", "HYPERSTACK_API_KEY") if not values.get(k)]
    print(f"  {out['training_secret_arn'].split(':')[-1]}: {len(values)} keys"
          + (f" (missing: {', '.join(missing)}: scheduled training needs them)" if missing else ""))


def handover_env(c: Ctx, write: bool) -> None:
    out = deployed_outputs(c)
    lines = {"ARGUS_MODEL_BUCKET": out["model_bucket"], "ARGUS_HANDOVER_KEY_ID": out["handover_key_id"],
             "ARGUS_HANDOVER_KEY_SECRET": tf_output_raw("handover_key_secret"), "AWS_REGION": c.region}
    if write:
        env_set(ROOT / ".env", lines)
        print(f"  .env: {', '.join(lines)} set (deploy/hyperstack/hs.py copies them to the training VM)")
    else:
        print("# the training VM's upload-only S3 key (python deploy/ops.py handover-env --write puts them in .env)")
        print("\n".join(f"{k}={v}" for k, v in lines.items()))


# ------------------------------------------------------------------ deploy
def deploy(c: Ctx, tag: str, wait: bool = True) -> dict:
    preflight()
    os.environ["TF_VAR_allowed_cidrs"] = json.dumps(allowed_cidrs())
    tf_init(c)
    log("Registries, buckets and parameters first (images and code must exist before the services)")
    run(["terraform", f"-chdir={INFRA}", "apply", "-auto-approve", "-input=false", "-target=aws_ecr_repository.this",
         "-target=aws_s3_bucket.this", "-target=aws_s3_bucket_server_side_encryption_configuration.this",
         "-target=aws_ssm_parameter.serving_code", "-target=aws_ssm_parameter.active_run"])
    build_push(c, tag)
    upload_code(c, tag)
    seed_dataset(c)
    log("terraform apply (VPC, ALB + Cognito, ECS, RDS, GPU host, Kinesis, Firehose, Lambda, CloudWatch)")
    run(["terraform", f"-chdir={INFRA}", "apply", "-auto-approve", "-input=false", f"-var=image_tag={tag}"])
    out = tf_outputs()
    if os.getenv("GITHUB_ACTIONS") != "true":
        secrets(c, out)
    if wait and out.get("services"):
        log("Waiting for the ECS services to become stable (~5 min)")
        if subprocess.run(["aws", "ecs", "wait", "services-stable", "--cluster", out["cluster"],
                           "--services", *out["services"]]).returncode != 0:
            print("  (not stable yet: `python deploy/ops.py status`)")
    summary(out)
    sync_github(c)
    return out


def summary(out: dict) -> None:
    log("ARGUS on AWS")
    for k in ("console_url", "mlflow_url", "stream_api_docs", "cloudwatch_dashboard", "gpu_instance_id",
              "model_bucket", "audit_bucket", "retrain_function"):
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


def invoke(function: str, payload: dict, check: bool = True) -> dict | None:
    """`aws lambda invoke` -> the function's JSON result (None when the call failed and check is False). The payload
    goes in as a file (fileb://): the same with AWS CLI v1 and v2, and no JSON quoting on the command line."""
    with tempfile.TemporaryDirectory() as tmp:
        p, f = Path(tmp) / "in.json", Path(tmp) / "out.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        cmd = ["aws", "lambda", "invoke", "--function-name", function, "--payload", f"fileb://{p}", str(f)]
        if check:
            run(cmd, quiet=True, capture=True)
        elif subprocess.run(cmd, capture_output=True).returncode != 0:
            return None
        return json.loads(f.read_text(encoding="utf-8"))


def register(c: Ctx, run_name: str) -> None:
    out = deployed_outputs(c)
    print(json.dumps(invoke(out["registrar_function"], {"run": run_name}), indent=2))


def retrain_profile(value: str) -> str:
    """prod, smoke or a profile of this checkout's training/configs (the retrain Lambda checks it against the deployed
    code again); never base (only extended) or prod_a100 (what prod trains)."""
    if value in ("prod", "smoke") or (re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$", value)
                                       and value not in ("base", "prod_a100")
                                       and (ROOT / "training" / "configs" / f"{value}.yaml").is_file()):
        return value
    raise argparse.ArgumentTypeError(f"'{value}': prod, smoke or a profile in training/configs (not base; prod_a100 is prod)")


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
    if subprocess.run(["aws", "s3api", "head-bucket", "--bucket", c.state_bucket], capture_output=True).returncode == 0:
        tf_init(c)
        out = tf_outputs()
        stop_training_vms(c, out)
        empty_bucket(out.get("audit_bucket") or c.bucket("audit"))  # Object Lock: force_destroy alone cannot
        log(f"terraform destroy {c.name} (only resources in this project's state)")
        os.environ.setdefault("TF_VAR_allowed_cidrs", json.dumps(["0.0.0.0/0"]))  # any value: destroy ignores it
        run(["terraform", f"-chdir={INFRA}", "destroy", "-auto-approve", "-input=false"])
    else:
        print(f"state bucket {c.state_bucket} not found: the main stack is already gone")
    if all_:
        log("Destroying the bootstrap stack (state bucket + CI role), last")
        if (BOOT / "terraform.tfstate").exists():
            run(["terraform", f"-chdir={BOOT}", "init", "-input=false"])
            run(["terraform", f"-chdir={BOOT}", "destroy", "-auto-approve", "-input=false", f"-var=github_repo={c.repo}",
                 f"-var=create_oidc_provider={'true' if owns_oidc() else 'false'}"])
        else:
            print("  no local bootstrap state (run `down --all` on the machine that ran `up`)")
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
    s = sub.add_parser("deploy")
    s.add_argument("--tag")
    s.add_argument("--no-wait", action="store_true")
    s = sub.add_parser("images")
    s.add_argument("--tag")
    s.add_argument("names", nargs="*", default=[], help=f"some of: {', '.join(IMAGES)} (default: all)")
    sub.add_parser("code")
    sub.add_parser("dataset")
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
    elif a.cmd == "images":
        if unknown := [n for n in a.names if n not in IMAGES]:
            sys.exit(f"unknown image(s) {', '.join(unknown)}: choose from {', '.join(IMAGES)}")
        preflight()
        build_push(c, a.tag or git_tag(), tuple(a.names) or tuple(IMAGES))
    elif a.cmd == "code":
        deployed_outputs(c)
        upload_code(c, git_tag())
    elif a.cmd == "dataset":
        deployed_outputs(c)
        seed_dataset(c, force=True)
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
