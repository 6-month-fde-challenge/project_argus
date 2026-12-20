"""Rehearse the AWS deployment on this machine, without an AWS account (guide: deploy/README.md, section 8).

USAGE
    python deploy/local/rehearse.py up       # apply, run every check, then terraform destroy (about 10 minutes)
    python deploy/local/rehearse.py up --keep  # the same without the destroy: the stack stays for inspection
    python deploy/local/rehearse.py up --no-ui  # without Floci's web console (on by default:
                                             #   http://127.0.0.1:4566/_floci/ui; `down` removes its container too)
    python deploy/local/rehearse.py training # after `up --keep` and `.\\argus.ps1 unserve`: training started from the
                                             #   console (retrain Lambda -> Hyperstack stand-in -> a stand-in VM on this
                                             #   GPU -> upload -> registrar -> Promote / Activate -> reaper), 1-2 hours
    python deploy/local/rehearse.py verify   # run the checks again (after `up --keep`)
    python deploy/local/rehearse.py dataset [--force]  # after `up --keep`: the dataset to S3 and the database again
                                             #   (--force: reload every table), as `ops.py dataset` does on AWS
    python deploy/local/rehearse.py destroy  # terraform destroy, then check that nothing of the stack is left
    python deploy/local/rehearse.py down     # remove everything the rehearsal created (the emulator, its containers)
    Same as: .\\argus.ps1 aws-local up|training|verify|dataset|destroy|down, or the UI: Operations -> Rehearse the AWS stack locally.
    On Linux (the GPU VM): python3 instead of python.

BEFORE `up`
    1. Docker is running.
    2. The stream image exists:   docker compose --profile stream build stream
    3. A run is served:           .\\argus.ps1 serve <run>   (else the "Fraud Model API reached" check fails)

WHAT `up` DOES
    1. Starts Floci (floci/floci, MIT), an open-source AWS emulator, as host "aws" on the compose network. It gets
       the Docker socket: ECS tasks, RDS and Lambda functions run as real containers (removed again by `down`).
    2. Copies deploy/terraform + deploy/local/floci_override.tf into the Docker volume argus-aws-local and applies it
       there: every AWS endpoint goes to the emulator, the state stays in the volume. The repository is not modified.
    3. Puts the dataset into the data bucket exactly as `ops.py deploy` does: argus_sample_data/ingest.py (check,
       upload, verify) with the AWS CLI, in a pinned Python image; and the labelled holdout under holdout/. Then
       invokes the dataset Lambda three times, as `ops.py dataset` does: it loads the dataset into the emulated RDS
       PostgreSQL (database argus_data, argus_sample_data/sql/argus_dataset.sql), a second ingest must add nothing,
       a forced re-ingest must reload every table.
    3b. The hand-over flow, as a Hyperstack run takes it on AWS: MLflow is started from its task definition; the run
       (--handover-run, default: the one the local API serves) goes up with `hs.py handover` and the upload-only key;
       the upload's S3 event must start the registrar Lambda (sha256 check, copy to models/<run>/, MLflow
       registration); the GPU host's own model sync (refresh.sh) pulls it; the scoring image's bundle check passes on
       the pulled copy; and ops.py's activation rule lets only a `candidate` go live.
    4. Runs the stream image (argus-stream:latest, the same Dockerfile as the ECR image) with the environment of the
       ECS task definition Terraform created and the secrets resolved from SSM, as ECS would inject them.
    5. Sends traffic: holdout replay from S3, synthetic payments, an attack wave, one payment from a blocklisted device.
    6. Prints PASS / FAIL per check.
    7. Destroys the stack as `ops.py down` does: the stream task stops, the Object Lock audit bucket is emptied with
       the GOVERNANCE bypass (one decision is archived first: Firehose does not deliver on the emulator), then
       `terraform destroy`. Then the state must be empty and no service may list anything named argus-local.
       Exits 1 when a check or the destroy fails.

    Every resource of the stack is applied (nothing skipped), a second `terraform plan` must change nothing, the
    alarms, dashboard, schedules and the S3 -> registrar trigger must exist, and the weekly-report Lambda is invoked.

WHAT THE EMULATOR CANNOT SHOW (confirm on the first real deployment: deploy/README.md, section 9)
    IAM enforcement, real networking (the load balancer, security groups), Fargate capacity, the GPU host (EC2 +
    user_data; the rehearsal uses the local Fraud Model API instead: gpu_host_enabled=false), the Cognito login page,
    and account quotas. The ECS services stay at 0 running tasks (their images are not pushed to the emulator's ECR);
    the stream task is started from its task definition by this script instead.

`down` removes the emulator, the stream task, every container the emulator started for the rehearsal (RDS, ECR,
Lambda) and the state volume. Only the Terraform provider cache (volume argus-tf-plugins) is kept.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True                             # no __pycache__ left in the checkout
sys.path.insert(0, str(Path(__file__).resolve().parent))   # dockerclean, next to this file

ROOT = Path(__file__).resolve().parents[2]
# the compose network (where `scoring` runs): <project>_default, the project being the folder name unless overridden
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", ROOT.name).lower()
NETWORK = PROJECT + "_default"
# when nothing is served yet, the rehearsal creates the compose network itself: with compose's labels (compose refuses
# a network of that name without them) and its own, so `down` removes it again once nothing uses it
NETWORK_LABELS = {"com.docker.compose.project": PROJECT, "com.docker.compose.network": "default",
                  "io.argus.rehearsal": "true"}
FLOCI_IMAGE = "floci/floci:2.7.0"
TF_IMAGE = "hashicorp/terraform:1.14.0"
# the console task's sidecar image (var.aws_cli_image): Floci's ECS pulls it when it starts that task
AWS_CLI_IMAGE = next(l.split('"')[1] for l in (Path(__file__).resolve().parents[1] / "terraform" / "variables.tf")
                     .read_text(encoding="utf-8").split('variable "aws_cli_image"', 1)[1].splitlines() if "default" in l)
STREAM_IMAGE = "argus-stream:latest"
KIT = Path(__file__).resolve().parents[2] / "argus_sample_data"
# argus_sample_data/ingest.py runs where `ops.py deploy` runs: Python + the AWS CLI. Here: the deploy tests' pinned
# Python image with the AWS CLI version they pin (deploy/tests/requirements.txt), so both test the same thing.
INGEST_IMAGE = "python:3.12.16-slim-bookworm"
AWSCLI_PIN = next(line.split()[0] for line in (Path(__file__).resolve().parents[1] / "tests" / "requirements.txt")
                  .read_text(encoding="utf-8").splitlines() if line.startswith("awscli=="))
VOLUME, EMULATOR, STREAM = "argus-aws-local", "argus-aws-local", "argus-aws-stream"
# the hand-over flow (a laptop run -> S3 -> registrar -> MLflow -> the GPU host's model sync):
# MLflow from deploy/images/mlflow, the image ops.py pushes to ECR, started from its task definition; built by the
# rehearsal and removed again by `down`
MLFLOW_IMAGE, MLFLOW, MLFLOW_PORT = "argus-mlflow:rehearsal", "argus-aws-mlflow", 5013
GPU_VOLUME = "argus-aws-gpuhost"           # /opt/argus of the emulated GPU host (its outputs/ after the model sync)
SCORING_IMAGE = "argus-scoring:latest"     # what the GPU host builds and runs: its bundle check is the API's own
# the AWS CLI image `hs.py handover` runs (no local AWS CLI); pulled by the hand-over, removed by `down`
HANDOVER_CLI_IMAGE = re.search(r'"(amazon/aws-cli:[^"]+)"', (ROOT / "deploy" / "hyperstack" / "hs.py")
                               .read_text(encoding="utf-8")).group(1)
REFRESH_TEMPLATE = ROOT / "deploy" / "terraform" / "modules" / "gpu_host" / "templates" / "gpu_refresh.sh.tftpl"
# the emulated GPU host's promote() needs bash, curl, python3 and the AWS CLI (the GPU host has them): Amazon Linux
# 2023 (also Floci's EC2 image; `clean` removes it) with the AWS CLI installed for the call
PROMOTE_IMAGE = "public.ecr.aws/amazonlinux/amazonlinux:2023"
# training started from the console (`training`, after `up --keep`): the console task (platform + frontend + its
# outputs sidecar) from its task definition; Hyperstack's API answered by a stand-in (Hyperstack is not AWS, the
# rehearsal never calls it); the VM a stand-in container that runs the retrain Lambda's cloud-init unchanged, on this
# machine's GPU through this machine's Docker
CONSOLE, CONSOLE_SYNC, CONSOLE_WEB, CONSOLE_PORT = "argus-aws-console", "argus-aws-console-sync", "argus-aws-console-web", 8015
CONSOLE_VOLUMES = ("argus-aws-console-outputs", "argus-aws-console-data", "argus-aws-console-state")
PLATFORM_IMAGE, FRONTEND_IMAGE = "argus-platform:latest", "argus-frontend:latest"
HYPERSTACK, HYPERSTACK_VOLUME = "argus-aws-hyperstack", "argus-aws-hyperstack"
STANDIN_URL = "http://hyperstack:8080/v1"
VM, VM_VOLUME, VM_IMAGE = "argus-aws-vm", "argus-aws-vm", "argus-vm:rehearsal"
VM_DOCKERFILE = ROOT / "deploy" / "local" / "vm" / "Dockerfile"
# the images the VM stand-in is built from (pulled by its build, removed by `down`)
VM_BASE_IMAGES = tuple(l.split()[1] for l in VM_DOCKERFILE.read_text(encoding="utf-8").splitlines()
                       if l.startswith("FROM "))
# what the VM pulls itself: setup_vm.sh's GPU check image (on Hyperstack it stays on the VM, deleted with it)
VM_PULLED = tuple(re.findall(r"(nvidia/cuda:[\w.-]+)", (ROOT / "deploy" / "hyperstack" / "setup_vm.sh")
                             .read_text(encoding="utf-8")))
VM_PROJECT = "argus"                       # compose's project on the VM (its folder /home/ubuntu/argus)
TRAINING_RUN = "aws_smoke"                 # the run the console starts (smoke: the test profile, fits a laptop GPU)
TRAINING_HOURS = 4                         # the VM's limit here (setup + model downloads + the smoke ladder)
APPROVAL = {"requested_by": "test-requester", "approved_by": "test-approver",
            "reason": "rehearsal: promote from the console"}
REGISTER_WAIT_S = 900                      # the registrar's cold start pulls the Lambda runtime, then copies the run
EMULATOR_PORT = 4566
PLUGINS = "argus-tf-plugins"      # the Terraform provider cache (kept between rehearsals; `clean` removes it)
STREAM_PORT = 8013
# Known emulator quirks a second plan shows that real AWS does not: (resource type, attribute, normaliser). Floci
# reports a same-account security group reference as "<account>/sg-..."; AWS returns "sg-...".
# what Floci reports differently from AWS, so a second plan shows a change AWS would not: (resource type, attribute,
# "is this difference only the emulator's?" given what the emulator returned and what Terraform wants)
EMULATOR_QUIRKS = (
    # a same-account security group reference comes back as "<account>/sg-..."
    ("aws_vpc_security_group_ingress_rule", "referenced_security_group_id",
     lambda got, want: str(got).split("/")[-1] == str(want).split("/")[-1]),
    # an anomaly-band alarm comes back without its ThresholdMetricId (AWS requires and returns it)
    ("aws_cloudwatch_metric_alarm", "threshold_metric_id", lambda got, want: got in (None, "")),
)
# the stack's values for the emulator are deploy/terraform/environments/local.tfvars (the local Fraud Model API instead
# of the GPU host, no login, no WAF); added here only what depends on this machine.
# The local API serves the test profile, whose deadline fits a laptop GPU (configs/smoke.yaml api.max_deadline_ms), not
# production's 300 ms: the task gets that budget, so it is scored by the model instead of failing open after the first
# slow call (on AWS the default, 0.3 s, stays)
LOCAL_API_DEADLINE_MS = int(re.search(r"max_deadline_ms:\s*(\d+)", (ROOT / "training" / "configs" / "smoke.yaml")
                                      .read_text(encoding="utf-8")).group(1))
VAR_FILE = "environments/local.tfvars"
TF_VARS = {"image_tag": "local", "scoring_timeout_s": str(LOCAL_API_DEADLINE_MS / 1000 + 1)}
# the emulator: our region, its own host name in the URLs it returns (queue URLs), containers it starts on our network
# and names for the containers it starts, so `down` removes exactly the rehearsal's (and Lambda containers are thrown
# away after each call)
# S3 objects on disk (in the emulator's own container, so `down` removes them): Floci's default keeps every object in
# memory, and a hand-over (a smoke run is ~3 GB) next to a served model ran a small Docker VM out of memory (OOM kill)
FLOCI_ENV = {"FLOCI_DEFAULT_REGION": "ap-south-1", "FLOCI_HOSTNAME": "aws", "FLOCI_SERVICES_UI_ENABLED": "false",
             "FLOCI_STORAGE_SERVICES_S3_MODE": "persistent",
             "FLOCI_SERVICES_LAMBDA_DOCKER_NETWORK": NETWORK, "FLOCI_SERVICES_LAMBDA_EPHEMERAL": "true",
             "FLOCI_SERVICES_LAMBDA_CONTAINER_NAME_PREFIX": f"{EMULATOR}-lambda-",
             "FLOCI_SERVICES_ECR_REGISTRY_CONTAINER_NAME": f"{EMULATOR}-ecr"}
# what Floci puts in front of the container names it is given (the ECR registry runs as floci-aws-<name>)
FLOCI_PREFIX = "floci-aws-"
# Floci's web console, on by default (`up --no-ui` leaves it out): the emulator starts one more container, the UI,
# named after the rehearsal so `down` removes it; its image pinned (Floci 2.7.0's own default), reachable from this
# machine only, and stopped with the emulator. Open http://127.0.0.1:4566/_floci/ui while the emulator runs: the
# console starts on the first visit (the first time its image downloads, about 2 minutes) and the page moves on to
# it, http://127.0.0.1:4500.
FLOCI_UI_IMAGE = "floci/floci-ui:0.11.0"
UI_CONTAINER = f"{EMULATOR}-ui"
FLOCI_UI_ENV = {"FLOCI_SERVICES_UI_ENABLED": "true", "FLOCI_SERVICES_UI_IMAGE": FLOCI_UI_IMAGE,
                "FLOCI_SERVICES_UI_CONTAINER_NAME": UI_CONTAINER, "FLOCI_SERVICES_UI_BIND_ADDRESS": "127.0.0.1",
                "FLOCI_SERVICES_UI_KEEP_RUNNING_ON_SHUTDOWN": "false"}


def ui_containers() -> list[str]:
    """The UI container under the name we give it, and with Floci's prefix in front (as it does for the ECR registry)."""
    return [UI_CONTAINER, FLOCI_PREFIX + UI_CONTAINER]
# the names Terraform gives this stack's resources (environment "local"): RDS containers carry them as resource id
STACK_PREFIX = "argus-local"
EMULATOR_ENV = {"AWS_ENDPOINT_URL": "http://aws:4566", "KINESIS_ENDPOINT": "http://aws:4566",
                "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test"}


def log(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


SECRET_ARG = re.compile(r"^(\w*(?:TOKEN|SECRET|PASSWORD|KEY)\w*)=.+$", re.IGNORECASE)


def shown(arg: str) -> str:
    """An argument as the log shows it: a secret-looking KEY=value never with its value (CLAUDE.md: no secrets)."""
    arg = SECRET_ARG.sub(r"\1=***", arg)
    return arg if len(arg) < 90 else arg[:87] + "..."


def docker(*args: str, check: bool = True, capture: bool = False, quiet: bool = False, stdin: str | None = None,
           env: dict | None = None) -> str:
    """`env`: values for `-e NAME` arguments (no `=value`): docker reads them from its own environment, so a secret
    is never on the command line, in the process list or in this log."""
    if not quiet:
        print("$ docker " + " ".join(shown(a) for a in args), flush=True)
    r = subprocess.run(["docker", *args], text=True, capture_output=capture, input=stdin, encoding="utf-8",
                       env={**os.environ, **{k: str(v) for k, v in env.items()}} if env else None)
    if check and r.returncode != 0:
        if capture:
            sys.stderr.write((r.stderr or "") + (r.stdout or ""))
        sys.exit(f"docker {args[0]} failed ({r.returncode})")
    return (r.stdout or "").strip() if capture else ""


def scoring_token() -> str:
    """The token the local Fraud Model API accepts: ARGUS_SCORING_TOKEN from .env ('' when there is none)."""
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("ARGUS_SCORING_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def terraform(*args: str, capture: bool = False) -> str:
    return docker("run", "--rm", "--network", NETWORK, "-v", f"{VOLUME}:/work", "-v", f"{PLUGINS}:/plugins",
                  "-e", "TF_PLUGIN_CACHE_DIR=/plugins", "-w", "/work/stack", TF_IMAGE, *args, capture=capture)


def inside(*args: str, mounts: tuple[str, ...] = (), capture: bool = False, check: bool = True,
           env: dict | None = None) -> str:
    extra = [x for m in mounts for x in ("-v", m)]
    return docker("run", "--rm", "--network", NETWORK, "-v", f"{VOLUME}:/work:ro", "-v",
                  f"{ROOT / 'deploy' / 'local' / 'inside.py'}:/inside.py:ro", *extra,
                  *[x for k, v in {**EMULATOR_ENV, "AWS_REGION": "ap-south-1"}.items() for x in ("-e", f"{k}={v}")],
                  *[x for k in (env or {}) for x in ("-e", k)],                  # values through the environment
                  "--entrypoint", "python", STREAM_IMAGE, "/inside.py", *args, capture=capture, check=check, env=env)


def wait_http(url: str, seconds: int, what: str) -> None:
    for _ in range(seconds):
        try:
            urllib.request.urlopen(url, timeout=3)
            return
        except OSError:
            time.sleep(1)
    sys.exit(f"{what} did not come up ({url})")


def control(path: str, body: dict, key: str) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{STREAM_PORT}/live/api/{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-Control-Key": key}, method="POST")
    return json.load(urllib.request.urlopen(req, timeout=30))


def drift(plan: dict) -> list[str]:
    """A plan taken right after apply -> the addresses it would still change (a perpetual diff: it would show on AWS on
    every deploy too). Known emulator quirks are not drift."""
    out = []
    for c in plan.get("resource_changes", []):
        if c["mode"] != "managed" or c["change"]["actions"] in (["no-op"], ["read"]):
            continue
        before, after = c["change"].get("before") or {}, c["change"].get("after") or {}
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        quirks = {attr for typ, attr, emulator_only in EMULATOR_QUIRKS if c["type"] == typ and attr in changed
                  and emulator_only(before.get(attr), after.get(attr))}
        if c["change"]["actions"] != ["update"] or changed - quirks:
            out.append(c["address"])
    return out


def leftovers() -> list[str]:
    """Containers the emulator started for this rehearsal: named after it (ECR registry, Lambda; Floci puts
    "floci-aws-" in front of the names FLOCI_ENV gives) or carrying this stack's resource names (RDS, ECS tasks).
    Nothing else on the machine matches."""
    rows = docker("ps", "-a", "--filter", "label=floci=true", "--format", '{{.Names}}\t{{.Label "io.floci.resource-id"}}',
                  capture=True, quiet=True, check=False)
    return [name for name, _, rid in (r.partition("\t") for r in rows.splitlines() if r)
            if name.removeprefix(FLOCI_PREFIX).startswith(EMULATOR) or rid.startswith(STACK_PREFIX)]


# ------------------------------------------------------------------ steps
def preflight() -> None:
    log("Preflight")
    docker("info", capture=True, quiet=True)
    if not docker("images", "-q", STREAM_IMAGE, capture=True, quiet=True):
        sys.exit(f"{STREAM_IMAGE} is missing: docker compose --profile stream build stream")
    if not docker("network", "ls", "-q", "--filter", f"name=^{NETWORK}$", capture=True, quiet=True):
        docker("network", "create", *[x for k, v in NETWORK_LABELS.items() for x in ("--label", f"{k}={v}")], NETWORK)
    print("docker ok, stream image present, network", NETWORK)
    if not docker("ps", "-q", "--filter", "label=com.docker.compose.service=scoring", capture=True, quiet=True):
        print("WARNING: no Fraud Model API is running (.\\argus.ps1 serve <run>): every decision will be the fail-open "
              "rule and the check 'Fraud Model API reached from the task' will fail")


def emulator_env(ui: bool = True) -> dict:
    """The emulator's settings; `ui` adds Floci's web console."""
    return {**FLOCI_ENV, **(FLOCI_UI_ENV if ui else {})}


def start_emulator(ui: bool = True) -> None:
    log(f"AWS emulator ({FLOCI_IMAGE}) as 'aws' on {NETWORK}" + (", with its web console" if ui else ""))
    from dockerclean import remove_containers               # a previous rehearsal's emulator, with its volumes
    remove_containers([EMULATOR, *ui_containers(), *leftovers()], lambda *a: docker(*a, check=False, capture=True, quiet=True))
    docker("run", "-d", "--name", EMULATOR, "--network", NETWORK, "--network-alias", "aws",
           "-p", f"127.0.0.1:{EMULATOR_PORT}:4566", "-v", "/var/run/docker.sock:/var/run/docker.sock",
           *[x for k, v in emulator_env(ui).items() for x in ("-e", f"{k}={v}")], FLOCI_IMAGE, capture=True)
    wait_http(f"http://127.0.0.1:{EMULATOR_PORT}/_localstack/health", 60, "the emulator")
    if ui:
        print(f"Floci web console: http://127.0.0.1:{EMULATOR_PORT}/_floci/ui (it starts on the first visit and moves on to "
              f"http://127.0.0.1:4500; `down` removes it)")


# the stream's capacity settings (README 16b) are rehearsed as they would deploy: TF_VAR_<name> from the environment or
# .env (Settings page), so a festive-peak setup (more shards, ON_DEMAND, a larger batch) is applied to Floci too
CAPACITY_VARS = ("kinesis_mode", "kinesis_shards", "stream_batch_size")


def env_file_value(key: str) -> str:
    """KEY's value in the environment, else in .env ('' when neither has it)."""
    if os.environ.get(key):
        return os.environ[key]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith(f"{key}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def tf_var_args() -> list[str]:
    capacity = {k: v for k in CAPACITY_VARS if (v := env_file_value(f"TF_VAR_{k}"))}
    return [f"-var-file={VAR_FILE}"] + [x for k, v in {**capacity, **TF_VARS}.items() for x in ("-var", f"{k}={v}")]


def apply_stack() -> None:
    log("Terraform: a copy of deploy/terraform, applied to the emulator")
    sys.path.insert(0, str(ROOT / "deploy"))
    import dataset_bundle  # the dataset Lambda's folder (.build/dataset), as ops.py builds it before Terraform
    dataset_bundle.build()
    docker("volume", "create", VOLUME, capture=True, quiet=True)
    src = ROOT / "deploy"
    docker("run", "--rm", "-v", f"{VOLUME}:/work", "-v", f"{src}:/src:ro", "--entrypoint", "sh", TF_IMAGE, "-c",
           "rm -rf /work/stack /work/state /work/hyperstack && mkdir -p /work/stack /work/state /work/hyperstack && "
           "cp /src/terraform/*.tf /src/terraform/.terraform.lock.hcl /work/stack/ && "
           "cp -r /src/terraform/modules /src/terraform/environments /work/stack/ && "
           "mkdir -p /work/stack/.build && cp -r /src/terraform/.build/dataset /work/stack/.build/ && "
           "cp /src/hyperstack/hyperstack_api.py /work/hyperstack/ && cp /src/local/floci_override.tf /work/stack/")
    terraform("init", "-input=false", "-no-color")
    var_args = tf_var_args()
    terraform("plan", "-input=false", "-no-color", "-out=/work/plan.out", *var_args)
    plan = json.loads(terraform("show", "-json", "/work/plan.out", capture=True))
    print(f"{sum(c['mode'] == 'managed' for c in plan['resource_changes'])} resources planned: all applied")
    terraform("apply", "-input=false", "-no-color", "/work/plan.out")
    log("Terraform: a second plan must change nothing")
    terraform("plan", "-input=false", "-no-color", "-out=/work/replan.out", *var_args)
    changes = drift(json.loads(terraform("show", "-json", "/work/replan.out", capture=True)))
    print("no changes" if not changes else f"would change again: {changes}")
    # the plan (alarms, schedules, ...) and the drift for the checks; via stdin: no command-line size limit
    for name, data in (("plan.json", plan), ("drift.json", changes)):
        docker("run", "--rm", "-i", "-v", f"{VOLUME}:/work", "--entrypoint", "sh", TF_IMAGE, "-c",
               f"cat > /work/{name}", stdin=json.dumps(data), quiet=True)


def seed_dataset() -> None:
    """What `ops.py deploy` does before the stack's services need the data: the dataset (check, upload, verify) and
    the holdout the stream producer replays."""
    log("The dataset into the data bucket (argus_sample_data/ingest.py, as ops.py deploy runs it)")
    bucket = next(b for b in json.loads(inside("describe", capture=True))["buckets"] if "-data-" in b)
    docker("run", "--rm", "--network", NETWORK, "-v", f"{KIT}:/kit:ro",
           *[x for k, v in EMULATOR_ENV.items() for x in ("-e", f"{k}={v}")], "-e", "AWS_DEFAULT_REGION=ap-south-1",
           INGEST_IMAGE, "sh", "-c", f"pip install -q --disable-pip-version-check --root-user-action=ignore "
           f"{AWSCLI_PIN} && python /kit/ingest.py upload --bucket {bucket}")
    holdout = KIT / "data" / "parquet" / "transactions" / "holdout"
    inside("seed", "/holdout", mounts=(f"{holdout}:/holdout:ro",))


def load_database(force: bool = False) -> dict:
    """The dataset Lambda (S3 -> the emulated RDS, database argus_data), as `ops.py dataset` invokes it: its log and
    report printed, the report kept for the UI's Dataset page (training/outputs/_dataset/floci.json)."""
    sys.path.insert(0, str(KIT))
    import ingest
    log("The dataset Lambda: S3 -> RDS PostgreSQL (argus_data)" + (", reload (--force)" if force else ""))
    rep = json.loads(inside("ingest", *(["--force"] if force else []), capture=True) or "{}")
    for line in rep.get("log", []):
        print("  " + line)
    if "tables" in rep:
        ingest.print_report(rep)
    else:
        print(rep.get("error") or rep.get("errorMessage") or rep)
    reports = ROOT / "training" / "outputs" / "_dataset"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "floci.json").write_text(json.dumps({**rep, "target": "floci", "received_at": time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, indent=1), encoding="utf-8")
    return rep


def ingest_three_times() -> None:
    """Load, load again (nothing may be added twice), reload (--force): the checks read /work/ingests.json."""
    runs = [load_database(), load_database(), load_database(force=True)]
    docker("run", "--rm", "-i", "-v", f"{VOLUME}:/work", "--entrypoint", "sh", TF_IMAGE, "-c",
           "cat > /work/ingests.json", stdin=json.dumps(runs), quiet=True)


def model_sync_command(template: Path = REFRESH_TEMPLATE) -> str:
    """The GPU host's model sync, exactly as refresh.sh runs it (the template's own command, so the rehearsal can never
    test a different one)."""
    m = re.search(r'(awsr s3 sync "s3://\$BUCKET/models/" outputs/.*?\|\| log "model sync failed")',
                  template.read_text(encoding="utf-8"), re.S)
    if not m:
        sys.exit(f"{template.name}: the model sync command was not found (the rehearsal runs it as the GPU host does)")
    return m.group(1)


def handover_run(arg: str = "") -> str:
    """The run the hand-over flow sends: --handover-run, else the run the local API serves (RUN_NAME)."""
    return arg or env_file_value("RUN_NAME")


def start_mlflow() -> None:
    """MLflow as ECS would start it from its task definition (its RDS backend, its secret), answering to the Cloud Map
    name the registrar Lambda calls (http://mlflow.<stack>.local:5000/mlflow)."""
    log("MLflow, as ECS would start it from its task definition (RDS backend; the registrar registers runs in it)")
    if not docker("images", "-q", MLFLOW_IMAGE, capture=True, quiet=True):
        docker("build", "-q", "-t", MLFLOW_IMAGE, str(ROOT / "deploy" / "images" / "mlflow"), capture=True)
    desc = json.loads(inside("describe", "mlflow", capture=True))
    env = {**desc["env"], **EMULATOR_ENV}
    alias = re.match(r"https?://([^:/]+)", desc["mlflow_url"]).group(1)
    docker("rm", "-f", MLFLOW, check=False, capture=True, quiet=True)
    docker("run", "-d", "--name", MLFLOW, "--network", NETWORK, "--network-alias", alias,
           "-p", f"127.0.0.1:{MLFLOW_PORT}:5000", *[x for k in env for x in ("-e", k)], MLFLOW_IMAGE, *desc["command"],
           capture=True, quiet=True, env=env)                                        # values: never in argv
    wait_http(f"http://127.0.0.1:{MLFLOW_PORT}/mlflow/", 180, "the MLflow task")
    print(f"MLflow up as {alias}:5000 (the registrar's MLFLOW_URL {desc['mlflow_url']})")


def store(name: str, data) -> None:
    docker("run", "--rm", "-i", "-v", f"{VOLUME}:/work", "--entrypoint", "sh", TF_IMAGE, "-c",
           f"cat > /work/{name}", stdin=json.dumps(data), quiet=True)


def handover_flow(run: str) -> dict:
    """A run trained on this machine goes the way a Hyperstack run goes on AWS, every step by the code that runs there:
      1. `hs.py handover <run>`: the laptop copy -> s3://<models>/handover/<run>/ with the upload-only key (bundle.json
         last)
      2. that upload's S3 event starts the registrar Lambda (nothing here invokes it): sha256 of every file, copy to
         models/<run>/, registration in MLflow, the hand-over prefix emptied
      3. the GPU host's model sync (refresh.sh's own `aws s3 sync` line) pulls models/ into its outputs/
      4. the API's bundle check (argus_ft.bundle --verify, in the scoring image the GPU host runs) on the pulled copy
      5. the activation rule (ops.py run_refusal): only a `candidate` goes live; a test run is refused
      6. the approval in MLflow: the "production" alias on the run's version, then the GPU host's promote() (refresh.sh):
         a candidate becomes the active run; anything else is refused and tagged on the version
    The results go to /work/handover.json; `verify` turns them into checks and re-reads S3 and MLflow."""
    out: dict = {"run": run}
    run_dir = ROOT / "training" / "outputs" / run
    if not run or not (run_dir / "report.json").is_file():
        out.update(run="", error=f"no finished run training/outputs/{run or '<none>'} (train one, or --handover-run)")
        store("handover.json", out)
        return out
    start_mlflow()
    log(f"Hand-over: {run} -> s3://<models>/handover/{run}/ with the upload-only key (hs.py handover)")
    key = json.loads(inside("handover-key", capture=True))                 # captured: the secret is never printed
    env = {**os.environ, "ARGUS_MODEL_BUCKET": key["bucket"], "ARGUS_HANDOVER_KEY_ID": key["id"],
           "ARGUS_HANDOVER_KEY_SECRET": key["secret"], "AWS_REGION": "ap-south-1",
           "AWS_ENDPOINT_URL": EMULATOR_ENV["AWS_ENDPOINT_URL"], "ARGUS_AWS_CLI_NETWORK": NETWORK}
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        env.pop(k, None)
    out["upload_rc"] = subprocess.run([sys.executable, str(ROOT / "deploy" / "hyperstack" / "hs.py"), "handover", run],
                                      env=env).returncode
    laptop = json.loads((run_dir / "bundle.json").read_text(encoding="utf-8"))   # as uploaded (hs.py writes it first)
    out["laptop_bundle"] = {"status": laptop.get("status"), "files": laptop.get("files", [])}
    log(f"The registrar Lambda, started by the upload's S3 event (waiting up to {REGISTER_WAIT_S} s)")
    out["registered"] = json.loads(inside("registered", run, str(REGISTER_WAIT_S), capture=True) or "{}")
    print(out["registered"])
    out["pull"] = gpu_host_pull(run, key["bucket"], laptop) if out["registered"].get("registered") else {}
    out["activation"] = activation(run, out["pull"].get("status"))
    out["promotion"] = mlflow_promotion(run) if out["pull"].get("rc") == 0 else {}
    out["promotion"]["status"] = out["pull"].get("status")
    store("handover.json", out)
    return out


def gpu_host_pull(run: str, bucket: str, laptop: dict) -> dict:
    """refresh.sh's model sync into an emulated /opt/argus, then the scoring image's bundle check on the pulled run."""
    log("The GPU host's model sync (refresh.sh's own command) and the API's bundle check on the pulled copy")
    docker("volume", "create", GPU_VOLUME, capture=True, quiet=True)
    script = ('set -u; REGION=ap-south-1; BUCKET="$MODELS"; awsr() { aws --region "$REGION" "$@"; }; '
              'log() { echo "[refresh] $*"; exit 1; }; mkdir -p /opt/argus/outputs && cd /opt/argus && '
              + model_sync_command())
    rc = subprocess.run(["docker", "run", "--rm", "--network", NETWORK, "-v", f"{GPU_VOLUME}:/opt/argus",
                         *[x for k, v in {**EMULATOR_ENV, "MODELS": bucket}.items() for x in ("-e", f"{k}={v}")],
                         "--entrypoint", "bash", AWS_CLI_IMAGE, "-c", script]).returncode
    pulled = docker("run", "--rm", "-v", f"{GPU_VOLUME}:/opt/argus:ro", "--entrypoint", "sh", AWS_CLI_IMAGE, "-c",
                    f"cat /opt/argus/outputs/{run}/bundle.json 2>/dev/null; echo; "
                    f"find /opt/argus/outputs/{run} -type f | wc -l", capture=True, quiet=True, check=False)
    body, _, count = pulled.rpartition("\n")
    try:
        got = json.loads(body)
    except ValueError:
        got = {}
    v = subprocess.run(["docker", "run", "--rm", "--network", "none", "-v", f"{GPU_VOLUME}:/opt/argus:ro",
                        SCORING_IMAGE, "python", "-m", "argus_ft.bundle", f"/opt/argus/outputs/{run}", "--verify"],
                       capture_output=True, text=True, encoding="utf-8")
    res = {"rc": rc, "files": int(count.strip() or 0), "status": got.get("status"),
           "same_bundle": bool(got) and got == laptop, "verify_rc": v.returncode,
           "verify_out": (v.stdout + v.stderr).strip()}
    print({k: res[k] for k in ("rc", "files", "status", "same_bundle", "verify_rc")}, res["verify_out"][-200:])
    return res


def refresh_functions(*names: str, template: Path = REFRESH_TEMPLATE) -> str:
    """Bash functions of the GPU host's refresh.sh, as written (Terraform's `$${` escape undone): the rehearsal runs the
    host's own code."""
    text = template.read_text(encoding="utf-8").replace("$${", "${")
    out = []
    for name in names:
        m = re.search(rf"^{name}\(\) \{{.*?^\}}$", text, re.S | re.M)
        if not m:
            sys.exit(f"{template.name}: function {name}() not found (the rehearsal runs it as the GPU host does)")
        out.append(m.group(0))
    return "\n".join(out)


def mlflow_call(path: str, body: dict | None = None, params: dict | None = None) -> dict:
    """MLflow's REST API on the rehearsal's MLflow task (what the MLflow UI calls when you set an alias)."""
    url = f"http://127.0.0.1:{MLFLOW_PORT}/mlflow/api/2.0/mlflow/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    return json.load(urllib.request.urlopen(req, timeout=20))


def mlflow_promotion(run: str) -> dict:
    """The approval in MLflow, as a reviewer gives it: the alias "production" on the run's version of argus-fraud.
    Then the GPU host's own promote() (refresh.sh) runs twice against Floci's SSM and the MLflow task: the first pass
    acts on it (a candidate becomes the active run; anything else is refused and tagged on the version), the second
    must do nothing (the alias did not move)."""
    log("MLflow promotion: the 'production' alias on the run's version -> the GPU host's promote() (refresh.sh)")
    found = mlflow_call("model-versions/search", params={"filter": "name='argus-fraud'"}).get("model_versions", [])
    mine = [v for v in found if {t["key"]: t["value"] for t in v.get("tags", [])}.get("run") == run]
    if not mine:
        return {"error": f"no MLflow version for {run}"}
    version = mine[-1]["version"]
    mlflow_call("registered-models/alias", {"name": "argus-fraud", "alias": "production", "version": version})
    desc = json.loads(inside("describe", "mlflow", capture=True))
    param = f"/{STACK_PREFIX}/active-run"
    script = ("set -u; dnf -q -y install awscli-2 >/dev/null 2>&1 || { echo 'awscli install failed'; exit 3; }; "
              f'REGION=ap-south-1; BUCKET=models; ACTIVE_PARAM="{param}"; MLFLOW_URL="{desc["mlflow_url"]}"; '
              'MODEL_NAME=argus-fraud; awsr() { aws --region "$REGION" "$@"; }; log() { echo "[refresh] $*"; }; '
              "cd /opt/argus; " + refresh_functions("mlflow_tag", "promote")
              + "\necho '--- pass 1'; promote; echo '--- pass 2'; promote; echo '--- active run:'; "
              'awsr ssm get-parameter --name "$ACTIVE_PARAM" --query Parameter.Value --output text')
    r = subprocess.run(["docker", "run", "--rm", "--network", NETWORK, "-v", f"{GPU_VOLUME}:/opt/argus",
                        *[x for k, v in EMULATOR_ENV.items() for x in ("-e", f"{k}={v}")], "--entrypoint", "bash",
                        PROMOTE_IMAGE, "-c", script], capture_output=True, text=True, encoding="utf-8")
    print(r.stdout.strip() + (("\n" + r.stderr.strip()) if r.stderr.strip() else ""))
    tags = {t["key"]: t["value"] for t in mlflow_call("model-versions/get", params={
        "name": "argus-fraud", "version": version})["model_version"].get("tags", [])}
    pass1, _, rest = r.stdout.partition("--- pass 2")
    pass2, _, active = rest.partition("--- active run:")
    return {"rc": r.returncode, "version": version, "pass1": pass1.split("--- pass 1", 1)[-1].strip(),
            "pass2": pass2.strip(), "active_run": active.strip(), "tag": tags.get("promotion", "")}


def activation(run: str, status: str | None) -> dict:
    """ops.py's rule for `aws serve <run>` (the same function, imported): only a candidate becomes the active run."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("argus_ops", ROOT / "deploy" / "ops.py")
    ops = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ops)
    why = ops.run_refusal(status, run)
    ok = status is not None and (why is None) == (status == "candidate")
    return {"ok": ok, "detail": f"status {status}: " + (f"refused ({why})" if why else "may go live")}


def run_stream() -> dict:
    log("The stream task, as ECS would start it from the task definition")
    if token := scoring_token():
        inside("token", env={"REHEARSAL_SCORING_TOKEN": token})
    else:
        print("no ARGUS_SCORING_TOKEN in .env: the local Fraud Model API will reject the stream (401)")
    desc = json.loads(inside("describe", capture=True))
    env = {**desc["env"], **EMULATOR_ENV}
    print("task image (on AWS):", desc["image"])
    print("task environment:", ", ".join(sorted(desc["env"])))
    inside("subscribe")
    docker("rm", "-f", STREAM, check=False, capture=True, quiet=True)
    docker("run", "-d", "--name", STREAM, "--network", NETWORK, "-p", f"127.0.0.1:{STREAM_PORT}:8003",
           *[x for k in env for x in ("-e", k)], STREAM_IMAGE, capture=True, quiet=True, env=env)  # keys: never in argv
    wait_http(f"http://127.0.0.1:{STREAM_PORT}/live/health", 90, "the stream task")
    return env


def traffic(env: dict, seconds: int) -> None:
    log(f"Traffic for {seconds} s (+ one payment from a blocklisted device, + one attack wave)")
    key = env["CONTROL_API_KEY"]
    time.sleep(8)
    print("producer:", control("producer", {"action": "start", "rate": 2}, key).get("running"))
    rules = next((p for p in (ROOT / "training" / "outputs" / "_scoring" / "rules_config.json",
                              ROOT / "training" / "data" / "raw" / "rules_config.json") if p.exists()), None)
    if rules:
        inside("block", "/rules.json", mounts=(f"{rules}:/rules.json:ro",))
    time.sleep(10)
    print("attack:", control("inject", {"n": 15, "fraud_type": "card_testing"}, key))
    time.sleep(seconds)
    print("producer stopped:", not control("producer", {"action": "stop"}, key).get("running"))
    time.sleep(5)


def console_call(method: str, path: str, body: dict | None = None, timeout: int = 120) -> tuple[int, dict]:
    """The console's API through its nginx, as the browser's buttons call it (http://127.0.0.1:8015/api/v1/...)."""
    req = urllib.request.Request(f"http://127.0.0.1:{CONSOLE_PORT}/api/v1/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def start_console() -> dict:
    """The console task as ECS would start it from its task definition: the outputs sidecar (registered runs' reports
    from S3), the platform and the frontend (nginx) sharing one network namespace, as in one Fargate task. Open
    http://127.0.0.1:8015 to use it like the AWS console (no login on the emulator: enable_login = false)."""
    log(f"The console task, as ECS would start it (open http://127.0.0.1:{CONSOLE_PORT})")
    from dockerclean import remove_containers
    remove_containers([CONSOLE_WEB, CONSOLE, CONSOLE_SYNC], lambda *a: docker(*a, check=False, capture=True, quiet=True))
    for v in CONSOLE_VOLUMES:
        docker("volume", "create", v, capture=True, quiet=True)
    outputs, data, state = CONSOLE_VOLUMES
    sync = json.loads(inside("describe", "console", "outputs-sync", capture=True))
    env = {**sync["env"], **EMULATOR_ENV}
    docker("run", "-d", "--name", CONSOLE_SYNC, "--network", NETWORK, "-v", f"{outputs}:/workspace/outputs",
           "-v", f"{data}:/workspace/data", *[x for k in env for x in ("-e", k)], "--entrypoint", "sh",
           AWS_CLI_IMAGE, "-c", sync["command"][0], capture=True, quiet=True, env=env)
    plat = json.loads(inside("describe", "console", "platform", capture=True))
    env = {**plat["env"], **EMULATOR_ENV}
    docker("run", "-d", "--name", CONSOLE, "--network", NETWORK, "-p", f"127.0.0.1:{CONSOLE_PORT}:80",
           "-v", f"{outputs}:/workspace/outputs:ro", "-v", f"{data}:/workspace/data:ro", "-v", f"{state}:/workspace/state",
           *[x for k in env for x in ("-e", k)], PLATFORM_IMAGE, capture=True, quiet=True, env=env)
    web = json.loads(inside("describe", "console", "frontend", capture=True))
    docker("run", "-d", "--name", CONSOLE_WEB, "--network", f"container:{CONSOLE}", FRONTEND_IMAGE, *web["command"],
           capture=True, quiet=True)
    wait_http(f"http://127.0.0.1:{CONSOLE_PORT}/api/v1/health", 180, "the console task")
    return plat["env"]


def standin_state() -> dict:
    out = docker("exec", HYPERSTACK, "cat", "/state/vms.json", capture=True, quiet=True, check=False)
    try:
        return json.loads(out)
    except ValueError:
        return {}


def start_hyperstack_standin() -> None:
    log("Hyperstack's API: the stand-in (deploy/local/hyperstack_standin.py), never the real one")
    docker("rm", "-f", HYPERSTACK, check=False, capture=True, quiet=True)
    # every `training` starts with no VMs: an earlier attempt's VM (its container already removed) is not left in the
    # stand-in's state, where the one-VM-at-a-time rule would refuse the new run
    docker("volume", "rm", "-f", HYPERSTACK_VOLUME, check=False, capture=True, quiet=True)
    docker("volume", "create", HYPERSTACK_VOLUME, capture=True, quiet=True)
    docker("run", "-d", "--name", HYPERSTACK, "--network", NETWORK, "--network-alias", "hyperstack",
           "-v", f"{HYPERSTACK_VOLUME}:/state", "-v", f"{ROOT / 'deploy' / 'local' / 'hyperstack_standin.py'}:/app.py:ro",
           INGEST_IMAGE, "python", "/app.py", "8080", capture=True, quiet=True)


def put_code_tarball() -> None:
    """The code tarball exactly as `ops.py deploy` builds it (bundle.code_tar of ops.CODE), into the state volume."""
    import importlib.util
    sys.path.insert(0, str(ROOT / "deploy" / "hyperstack"))
    from bundle import code_tar
    spec = importlib.util.spec_from_file_location("argus_ops", ROOT / "deploy" / "ops.py")
    ops = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ops)
    data = code_tar(ROOT, ops.CODE)
    subprocess.run(["docker", "run", "--rm", "-i", "-v", f"{VOLUME}:/work", "--entrypoint", "sh", TF_IMAGE, "-c",
                    "cat > /work/code.tar.gz"], input=data, check=True)
    print(f"code tarball: {len(data) / 1024 ** 2:.1f} MB ({', '.join(ops.CODE)})")


def boot_vm(user_data: str) -> dict:
    """The VM: the stand-in container runs the cloud-init script the retrain Lambda gave Hyperstack, unchanged but for
    its folder (/home/ubuntu/argus -> a Docker volume at the path this machine's Docker knows it by, so the training
    containers it starts get the same files). Then it waits for train.sh's tmux session, as the VM keeps running."""
    log("The training VM (the stand-in container) runs the Lambda's cloud-init: setup_vm.sh, then train.sh")
    if not docker("images", "-q", VM_IMAGE, capture=True, quiet=True):
        docker("build", "-q", "-t", VM_IMAGE, str(VM_DOCKERFILE.parent), capture=True)
    docker("rm", "-f", VM, check=False, capture=True, quiet=True)
    docker("volume", "create", VM_VOLUME, capture=True, quiet=True)
    mount = docker("volume", "inspect", "--format", "{{.Mountpoint}}", VM_VOLUME, capture=True, quiet=True).strip()
    home = f"{mount}/{VM_PROJECT}"
    script = (user_data.replace("/home/ubuntu/argus", home)
              + "\nset +x\nwhile sudo -u ubuntu tmux has-session -t train 2>/dev/null; do sleep 30; done\n"
              + "tail -n 5 training/outputs/_logs/train.log\n"
              + 'grep -q "finished with exit code 0" training/outputs/_logs/train.log\n')
    # the script goes in as a file (cloud-init runs it as one): never through a command line
    subprocess.run(["docker", "run", "--rm", "-i", "-v", f"{VM_VOLUME}:/vm", "--entrypoint", "sh", TF_IMAGE, "-c",
                    "cat > /vm/cloud-init.sh"], input=script.encode(), check=True)
    t0 = time.time()
    docker("run", "-d", "--name", VM, "--gpus", "all", "--network", NETWORK,
           "-v", "/var/run/docker.sock:/var/run/docker.sock", "-v", f"{VM_VOLUME}:{mount}",
           "-e", f"AWS_ENDPOINT_URL={EMULATOR_ENV['AWS_ENDPOINT_URL']}", "-e", f"ARGUS_AWS_CLI_NETWORK={NETWORK}",
           VM_IMAGE, "bash", f"{mount}/cloud-init.sh", capture=True, quiet=True)
    deadline, last = t0 + TRAINING_HOURS * 3600, ""
    while time.time() < deadline:
        if docker("inspect", "--format", "{{.State.Running}}", VM, capture=True, quiet=True).strip() != "true":
            break
        line = docker("logs", "--tail", "1", VM, capture=True, quiet=True, check=False).strip()[-160:]
        if line and line != last:
            print(f"  [{(time.time() - t0) / 60:5.1f} min] {line}")
            last = line
        time.sleep(60)
    else:
        docker("stop", VM, check=False, capture=True, quiet=True)
    code = int(docker("inspect", "--format", "{{.State.ExitCode}}", VM, capture=True, quiet=True).strip() or 1)
    print(docker("logs", "--tail", "25", VM, capture=True, quiet=True, check=False))
    files = docker("run", "--rm", "-v", f"{VM_VOLUME}:/vm:ro", "--entrypoint", "sh", AWS_CLI_IMAGE, "-c",
                   f"cd /vm/{VM_PROJECT}; grep -o 'finished with exit code [0-9]*' training/outputs/_logs/train.log | tail -1;"
                   f" echo '---'; cut -d= -f1 .env; echo '---'; cat training/outputs/{TRAINING_RUN}/bundle.json",
                   capture=True, quiet=True, check=False)
    finished, _, rest = files.partition("---")
    keys, _, bundle = rest.partition("---")
    try:
        got = json.loads(bundle)
    except ValueError:
        got = {}
    m = re.search(r"(\d+)\s*$", finished.strip())
    return {"exit": code, "finished": int(m.group(1)) if m else None, "minutes": round((time.time() - t0) / 60, 1),
            "env_keys": [k for k in keys.split() if k], "status": got.get("status"), "files": got.get("files", []),
            "bundle": got}


def mlflow_aliases() -> dict:
    """argus-fraud's aliases in MLflow ({alias: version}); {"error": ...} when MLflow cannot be read."""
    try:
        return {a["alias"]: a["version"] for a in mlflow_call(
            "registered-models/get", params={"name": "argus-fraud"})["registered_model"].get("aliases", [])}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


def console_promotions(runs: list[str]) -> list[dict]:
    """Promote (Registry page) and Activate (Scoring page), each called as its button calls it, with the two names
    (no login on the emulator)."""
    out = []
    _, models = console_call("GET", "registry/models")
    versions = {v.get("run"): v for m in models if isinstance(m, dict) and m.get("name") == "argus-fraud"
                for v in m.get("versions", [])} if isinstance(models, list) else {}
    for run in runs:
        v = versions.get(run)
        if v:
            code, body = console_call("POST", f"registry/models/argus-fraud/versions/{v['version']}/promote",
                                      {"approval": APPROVAL})
            out.append({"via": "Registry Promote", "run": run, "version": v["version"], "status": v.get("status"),
                        "http": code, "message": body.get("message") if isinstance(body, dict) else None})
        code, body = console_call("POST", f"scoring/models/{run}/activate", {"approval": APPROVAL})
        out.append({"via": "Scoring Activate", "run": run, "status": (v or {}).get("status"), "http": code,
                    "message": body.get("message") if isinstance(body, dict) else None})
    for c in out:
        print(f"  {c['via']}: {c['run']} ({c['status']}) -> HTTP {c['http']}: {(c.get('message') or '')[:140]}")
    return out


def training_flow(run: str = TRAINING_RUN, profile: str = "smoke") -> int:
    """Training started from the console, after `up --keep`, every step by the code that runs on AWS:
      1. the console's "Train on Hyperstack" (POST /api/v1/training-vm/start, as the Launch page calls it) -> the
         retrain Lambda -> Hyperstack's API (the stand-in): one VM, with the Lambda's cloud-init (presigned code,
         dataset and .env; never the Hyperstack key)
      2. the VM (the stand-in container) runs that cloud-init: setup_vm.sh, train.sh (the profile, on this GPU), then
         upload.sh with the upload-only key -> the S3 event -> the registrar -> models/<run>/ + MLflow
      3. the GPU host's model sync and the API's bundle check on the VM's run; the console's Registry lists it
      4. the console's Promote and Activate on both handed-over runs (this one and `up`'s laptop run): only a
         candidate goes live; a test run is refused and neither SSM nor MLflow's production alias moves
      5. the reaper (the retrain Lambda's 30-minute schedule) deletes the VM and its .env once the bundle is in S3
    Results: /work/training.json; `verify` turns them into checks. -> the verify exit code."""
    if docker("ps", "-q", "--filter", "name=vllm-scorer", "--filter", "status=running", capture=True, quiet=True).strip():
        sys.exit("the local Fraud Model API holds the GPU: .\\argus.ps1 unserve first (training needs it)")
    if not docker("ps", "-q", "--filter", f"name=^{EMULATOR}$", capture=True, quiet=True).strip():
        sys.exit("no rehearsal running: python deploy/local/rehearse.py up --keep first")
    out: dict = {"run": run}
    start_mlflow()
    start_hyperstack_standin()
    put_code_tarball()
    prep = json.loads(inside("prepare-training", "/work/code.tar.gz", "/configs", STANDIN_URL, capture=True,
                             mounts=(f"{ROOT / 'training' / 'configs'}:/configs:ro",)))
    print(f"retrain Lambda {prep['function']} -> {STANDIN_URL}; profiles {', '.join(prep['profiles'])}")
    platform_env = start_console()
    out["active_param"] = platform_env.get("ARGUS_ACTIVE_RUN_PARAM", "")
    log(f"Console: Train on Hyperstack ({profile}, run {run}), as the Launch page calls it")
    code, out["start"] = console_call("POST", "training-vm/start", {
        "profile": profile, "run_name": run, "reason": "rehearsal: training started from the console"})
    print(f"HTTP {code}: {out['start']}")
    st = standin_state()
    out["created"] = st.get("vms", [])
    if code != 200 or not out["start"].get("ok") or len(out["created"]) != 1:
        store("training.json", out)
        return verify()
    vm_id = out["created"][0]["id"]
    out["user_data"] = docker("exec", HYPERSTACK, "cat", f"/state/vm-{vm_id}.user_data", capture=True, quiet=True)
    _, out["console_status"] = console_call("GET", "training-vm")
    out["vm"] = boot_vm(out["user_data"])
    if out["vm"].get("exit") == 0 and out["vm"].get("finished") == 0:
        log(f"The registrar Lambda, started by the VM's upload (waiting up to {REGISTER_WAIT_S} s)")
        out["registered"] = json.loads(inside("registered", run, str(REGISTER_WAIT_S), capture=True) or "{}")
    else:                                   # nothing was uploaded: no registration to wait for (the checks say why)
        out["registered"] = {"registered": False, "why": f"the VM did not finish: {out['vm']}"}
    print(out["registered"])
    if out["registered"].get("registered"):
        out["pull"] = gpu_host_pull(run, prep["bucket"], out["vm"]["bundle"])
    time.sleep(70)                                              # the console's sidecar syncs every 60 s
    _, models = console_call("GET", "registry/models")
    out["console_versions"] = [v for m in models if isinstance(m, dict) and m.get("name") == "argus-fraud"
                               for v in m.get("versions", [])] if isinstance(models, list) else []
    laptop = ""
    h = docker("run", "--rm", "-v", f"{VOLUME}:/work:ro", "--entrypoint", "cat", TF_IMAGE, "/work/handover.json",
               capture=True, quiet=True, check=False)
    try:
        laptop = json.loads(h).get("run", "")
    except ValueError:
        pass
    out["aliases_before"] = mlflow_aliases()
    log("Console: Promote (Registry) and Activate (Scoring) on the handed-over runs, as the buttons call them")
    out["console_promotions"] = console_promotions([r for r in (laptop, run) if r])
    out["aliases_after"] = mlflow_aliases()
    log("The reaper (the retrain Lambda's 30-minute schedule)")
    out["reap"] = json.loads(inside("retrain", "reap", capture=True) or "{}")
    print(out["reap"])
    out["vms_after"] = standin_state().get("vms", [])
    store("training.json", out)
    return verify()


def remove_training() -> list[str]:
    """What `training` started: the VM and its training containers (compose project `argus` on the VM), the
    Hyperstack stand-in, the console task; their volumes, networks and the VM stand-in's images. -> what is left."""
    from dockerclean import exists, remove_containers
    run = lambda *a: docker(*a, check=False, capture=True, quiet=True)  # noqa: E731
    vm_runs = [c for c in run("ps", "-aq", "--filter", f"label=com.docker.compose.project={VM_PROJECT}").split() if c]
    left = remove_containers([VM, *vm_runs, HYPERSTACK, CONSOLE_WEB, CONSOLE, CONSOLE_SYNC], run)
    # the network compose made on the VM for its training containers (project `argus`, its default network), by name:
    # never another project's
    for net in run("network", "ls", "--format", "{{.Name}}", "--filter",
                   f"label=com.docker.compose.project={VM_PROJECT}").split():
        if net == f"{VM_PROJECT}_default":
            run("network", "rm", net)
    for v in (VM_VOLUME, HYPERSTACK_VOLUME, *CONSOLE_VOLUMES):
        if exists(v, run):
            run("volume", "rm", v)
            left += [f"volume {v}"] if exists(v, run) else []
    for image in (VM_IMAGE, *VM_BASE_IMAGES, *VM_PULLED):
        if run("images", "-q", image):
            run("rmi", image)
            left += [f"image {image}"] if run("images", "-q", image) else []
    return left


def verify() -> int:
    log("Checks")
    return subprocess.run(inside_cmd("verify")).returncode


def destroy() -> int:
    """`terraform destroy` on the emulator, the way `ops.py down` destroys the real stack: the stream task stops (on
    AWS the ECS service goes with the stack), the Object Lock audit bucket is emptied, Terraform destroys everything in
    its state, then nothing of the stack may be left. -> 0 when everything is gone."""
    from dockerclean import remove_containers
    log("Destroy: as `ops.py down` does it (empty the audit bucket, then terraform destroy)")
    remove_containers([STREAM, MLFLOW, VM, HYPERSTACK, CONSOLE_WEB, CONSOLE, CONSOLE_SYNC],
                      lambda *a: docker(*a, check=False, capture=True, quiet=True))
    if subprocess.run(inside_cmd("predestroy")).returncode != 0:
        print("the audit bucket could not be emptied: terraform destroy would fail on it")
        return 1
    terraform("destroy", "-auto-approve", "-input=false", "-no-color", *tf_var_args())
    log("Destroy checks")
    return subprocess.run(inside_cmd("gone")).returncode


def inside_cmd(*args: str) -> list[str]:
    """`docker run` of inside.py on the emulator's network with Terraform's state (read-only), for its exit code."""
    return ["docker", "run", "--rm", "--network", NETWORK, "-v", f"{VOLUME}:/work:ro", "-v",
            f"{ROOT / 'deploy' / 'local' / 'inside.py'}:/inside.py:ro", "-v", f"{KIT / 'data'}:/kit:ro",
            *[x for k, v in {**EMULATOR_ENV, "AWS_REGION": "ap-south-1", "REHEARSAL_PREFIX": STACK_PREFIX,
                             "REHEARSAL_STREAM_URL": f"http://{STREAM}:8003"}.items() for x in ("-e", f"{k}={v}")],
            "--entrypoint", "python", STREAM_IMAGE, "/inside.py", *args]


def down() -> None:
    """Everything `up` created: the stream task, the emulator, the containers it started (RDS, ECR, Lambda, the
    web console), every volume they used (named and anonymous) and the Terraform state. Fails if anything is
    left."""
    from dockerclean import exists, remove_containers, remove_floci_networks
    log("Removing the rehearsal (emulator, the containers it started, their volumes, stream task, Terraform state)")
    run = lambda *a: docker(*a, check=False, capture=True, quiet=True)  # noqa: E731
    started = leftovers()
    since = run("inspect", "--format", "{{.Created}}", EMULATOR).strip() or None
    left = remove_training()
    left += remove_containers([STREAM, MLFLOW, *ui_containers(), EMULATOR, *started], run)
    if since:                                                       # the VPC networks of EC2 instances it ran
        left += remove_floci_networks(since, run)
    for volume in (VOLUME, GPU_VOLUME):                             # the state; the emulated GPU host's outputs/
        if exists(volume, run):
            run("volume", "rm", volume)
    for image in (MLFLOW_IMAGE, HANDOVER_CLI_IMAGE):                # built / pulled by the hand-over flow
        if run("images", "-q", image):
            run("rmi", image)
            left += [f"image {image}"] if run("images", "-q", image) else []
    ours = run("network", "ls", "-q", "--filter", f"name=^{NETWORK}$", "--filter", "label=io.argus.rehearsal=true")
    if ours and not run("ps", "-aq", "--filter", f"network={NETWORK}"):
        run("network", "rm", NETWORK)                               # created by preflight, unused now
    left += [f"volume {v}" for v in (VOLUME, GPU_VOLUME) if exists(v, run)]
    if left:
        sys.exit(f"could not remove: {left}")
    print(f"removed ({len(started)} emulator-started containers, with their volumes); the Terraform provider cache "
          f"(volume {PLUGINS}) is kept for the next rehearsal: `.\\argus.ps1 clean` removes it")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="up", choices=["up", "training", "verify", "dataset", "destroy", "down"])
    ap.add_argument("--force", action="store_true", help="dataset: upload again and reload every table")
    ap.add_argument("--traffic-seconds", type=int, default=75, help="CloudWatch metrics flush every 60 s")
    ap.add_argument("--keep", action="store_true", help="up: keep the stack for inspection (no terraform destroy)")
    ap.add_argument("--handover-run", default="",
                    help="up: the run the hand-over flow sends to S3 (default: the run the local API serves, RUN_NAME)")
    ap.add_argument("--no-ui", action="store_true",
                    help="up: without Floci's web console (on by default: http://127.0.0.1:4566/_floci/ui)")
    a = ap.parse_args(argv)
    if a.no_ui and a.command != "up":                                # refused before anything runs
        sys.exit("--no-ui goes with `up` (the console starts with the emulator)")
    ui = not a.no_ui
    if a.command == "down":
        down()
        return
    if a.command == "verify":
        sys.exit(verify())
    if a.command == "dataset":                                       # a stack kept with `up --keep`
        if not docker("ps", "-q", "--filter", f"name=^{EMULATOR}$", capture=True, quiet=True).strip():
            sys.exit("no rehearsal running: python deploy/local/rehearse.py up --keep")
        seed_dataset()
        sys.exit(0 if load_database(force=a.force).get("ok") else 1)
    if a.command == "destroy":
        sys.exit(destroy())
    if a.command == "training":                                      # a stack kept with `up --keep`
        sys.exit(training_flow())
    preflight()
    start_emulator(ui=ui)
    apply_stack()
    seed_dataset()
    ingest_three_times()
    handover_flow(handover_run(a.handover_run))
    env = run_stream()
    traffic(env, a.traffic_seconds)
    code = verify()
    if a.keep:
        print(f"\nRehearsal {'PASSED' if code == 0 else 'FAILED (see deploy/README.md, section 10)'} (destroy not run: "
              f"--keep).\nStill running, for inspection:\n"
              f"  stream task API   http://127.0.0.1:{STREAM_PORT}/live/docs\n"
              f"  AWS emulator      http://127.0.0.1:{EMULATOR_PORT}/_localstack/health\n"
              + (f"  web console       http://127.0.0.1:{EMULATOR_PORT}/_floci/ui\n" if ui else "") +
              f"  checks again      python deploy/local/rehearse.py verify\n"
              f"  then destroy      python deploy/local/rehearse.py destroy\n"
              f"  remove it         python deploy/local/rehearse.py down")
        sys.exit(code)
    gone = destroy()
    down()  # the emulator, empty now, with what it started: a run leaves nothing behind (CLAUDE.md)
    ok = code == 0 and gone == 0
    print(f"\nRehearsal {'PASSED' if ok else 'FAILED (see deploy/README.md, section 10)'}: checks "
          f"{'passed' if code == 0 else 'FAILED'}, terraform destroy {'left nothing' if gone == 0 else 'left resources'}"
          f", emulator removed.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
