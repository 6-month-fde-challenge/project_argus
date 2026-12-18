"""Rehearse the AWS deployment on this machine, without an AWS account (guide: deploy/README.md, section 8).

USAGE
    python deploy/local/rehearse.py up       # apply, run every check, then terraform destroy (about 10 minutes)
    python deploy/local/rehearse.py up --keep  # the same without the destroy: the stack stays for inspection
    python deploy/local/rehearse.py up --no-ui  # without Floci's web console (on by default:
                                             #   http://127.0.0.1:4566/_floci/ui; `down` removes its container too)
    python deploy/local/rehearse.py verify   # run the checks again (after `up --keep`)
    python deploy/local/rehearse.py destroy  # terraform destroy, then check that nothing of the stack is left
    python deploy/local/rehearse.py down     # remove everything the rehearsal created (the emulator, its containers)
    Same as: .\\argus.ps1 aws-local up|verify|destroy|down, or the UI: Operations -> Rehearse the AWS stack locally.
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
    3. Runs the stream image (argus-stream:latest, the same Dockerfile as the ECR image) with the environment of the
       ECS task definition Terraform created and the secrets resolved from SSM, as ECS would inject them.
    4. Sends traffic: holdout replay from S3, synthetic payments, an attack wave, one payment from a blocklisted device.
    5. Prints PASS / FAIL per check.
    6. Destroys the stack as `ops.py down` does: the stream task stops, the Object Lock audit bucket is emptied with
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
VOLUME, EMULATOR, STREAM = "argus-aws-local", "argus-aws-local", "argus-aws-stream"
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
# the stack with the local Fraud Model API (compose service `scoring`) instead of the GPU host, no login
# the local API serves the test profile, whose deadline fits a laptop GPU (configs/smoke.yaml api.max_deadline_ms), not
# production's 300 ms: the task gets that budget, so it is scored by the model instead of failing open after the first
# slow call (on AWS the default, 0.3 s, stays)
LOCAL_API_DEADLINE_MS = int(re.search(r"max_deadline_ms:\s*(\d+)", (ROOT / "training" / "configs" / "smoke.yaml")
                                      .read_text(encoding="utf-8")).group(1))
TF_VARS = {"environment": "local", "allowed_cidrs": '["127.0.0.1/32"]', "image_tag": "local", "gpu_host_enabled": "false",
           "scoring_url_override": "http://scoring:8080", "enable_login": "false",
           "scoring_timeout_s": str(LOCAL_API_DEADLINE_MS / 1000 + 1)}
# the emulator: our region, its own host name in the URLs it returns (queue URLs), containers it starts on our network
# and names for the containers it starts, so `down` removes exactly the rehearsal's (and Lambda containers are thrown
# away after each call)
FLOCI_ENV = {"FLOCI_DEFAULT_REGION": "ap-south-1", "FLOCI_HOSTNAME": "aws", "FLOCI_SERVICES_UI_ENABLED": "false",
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
    return [x for k, v in {**capacity, **TF_VARS}.items() for x in ("-var", f"{k}={v}")]


def apply_stack() -> None:
    log("Terraform: a copy of deploy/terraform, applied to the emulator")
    docker("volume", "create", VOLUME, capture=True, quiet=True)
    src = ROOT / "deploy"
    docker("run", "--rm", "-v", f"{VOLUME}:/work", "-v", f"{src}:/src:ro", "--entrypoint", "sh", TF_IMAGE, "-c",
           "rm -rf /work/stack /work/state /work/hyperstack && mkdir -p /work/stack /work/state /work/hyperstack && "
           "cp /src/terraform/*.tf /src/terraform/.terraform.lock.hcl /work/stack/ && "
           "cp -r /src/terraform/templates /src/terraform/lambda /work/stack/ && "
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
    holdout = ROOT / "training" / "data" / "raw" / "parquet" / "transactions" / "holdout"
    if any(holdout.glob("*.parquet")):
        inside("seed", "/holdout", mounts=(f"{holdout}:/holdout:ro",))
    else:
        print("no local holdout (training/data): the producer uses synthetic traffic only")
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


def verify() -> int:
    log("Checks")
    return subprocess.run(inside_cmd("verify")).returncode


def destroy() -> int:
    """`terraform destroy` on the emulator, the way `ops.py down` destroys the real stack: the stream task stops (on
    AWS the ECS service goes with the stack), the Object Lock audit bucket is emptied, Terraform destroys everything in
    its state, then nothing of the stack may be left. -> 0 when everything is gone."""
    from dockerclean import remove_containers
    log("Destroy: as `ops.py down` does it (empty the audit bucket, then terraform destroy)")
    remove_containers([STREAM], lambda *a: docker(*a, check=False, capture=True, quiet=True))
    if subprocess.run(inside_cmd("predestroy")).returncode != 0:
        print("the audit bucket could not be emptied: terraform destroy would fail on it")
        return 1
    terraform("destroy", "-auto-approve", "-input=false", "-no-color", *tf_var_args())
    log("Destroy checks")
    return subprocess.run(inside_cmd("gone")).returncode


def inside_cmd(*args: str) -> list[str]:
    """`docker run` of inside.py on the emulator's network with Terraform's state (read-only), for its exit code."""
    return ["docker", "run", "--rm", "--network", NETWORK, "-v", f"{VOLUME}:/work:ro", "-v",
            f"{ROOT / 'deploy' / 'local' / 'inside.py'}:/inside.py:ro",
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
    left = remove_containers([STREAM, *ui_containers(), EMULATOR, *started], run)
    if since:                                                       # the VPC networks of EC2 instances it ran
        left += remove_floci_networks(since, run)
    if exists(VOLUME, run):
        run("volume", "rm", VOLUME)
    ours = run("network", "ls", "-q", "--filter", f"name=^{NETWORK}$", "--filter", "label=io.argus.rehearsal=true")
    if ours and not run("ps", "-aq", "--filter", f"network={NETWORK}"):
        run("network", "rm", NETWORK)                               # created by preflight, unused now
    left += [f"volume {VOLUME}"] if exists(VOLUME, run) else []
    if left:
        sys.exit(f"could not remove: {left}")
    print(f"removed ({len(started)} emulator-started containers, with their volumes); the Terraform provider cache "
          f"(volume {PLUGINS}) is kept for the next rehearsal: `.\\argus.ps1 clean` removes it")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="up", choices=["up", "verify", "destroy", "down"])
    ap.add_argument("--traffic-seconds", type=int, default=75, help="CloudWatch metrics flush every 60 s")
    ap.add_argument("--keep", action="store_true", help="up: keep the stack for inspection (no terraform destroy)")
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
    if a.command == "destroy":
        sys.exit(destroy())
    preflight()
    start_emulator(ui=ui)
    apply_stack()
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
