"""The local AWS rehearsal (deploy/local): the parts that need no Docker, and the static IAM check that keeps the
stream's AWS calls, the rehearsal's list of them and the task role in deploy/terraform/ecs.tf in step on every CI run."""
from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
ROOT = DEPLOY.parent
sys.path.insert(0, str(DEPLOY / "local"))   # dockerclean
spec = importlib.util.spec_from_file_location("rehearse", DEPLOY / "local" / "rehearse.py")
rehearse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rehearse)

# boto3 method -> IAM action. None = only reached against the local emulator (on AWS, Terraform creates the streams).
BOTO_TO_IAM = {
    "put_records": "kinesis:PutRecords", "get_records": "kinesis:GetRecords",
    "get_shard_iterator": "kinesis:GetShardIterator", "list_shards": "kinesis:ListShards",
    "describe_stream_summary": "kinesis:DescribeStreamSummary", "create_stream": None,
    "get_paginator": "s3:ListBucket", "download_file": "s3:GetObject",
    "publish": "sns:Publish", "put_metric_data": "cloudwatch:PutMetricData",
}


def calls_made() -> list[str]:
    """CALLS_MADE from inside.py, read without importing it (it needs boto3, which the deploy tests do not)."""
    tree = ast.parse((DEPLOY / "local" / "inside.py").read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "CALLS_MADE")
    return ast.literal_eval(node.value)


def stream_boto_methods() -> set[str]:
    src = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "stream" / "argus_stream").glob("*.py"))
    return {m for m in BOTO_TO_IAM if re.search(rf"\.{m}\(", src)}


# ------------------------------------------------------------------ IAM: code, rehearsal and task role agree
def test_every_aws_call_of_the_stream_is_in_the_rehearsal_list():
    used = stream_boto_methods()
    assert {"put_records", "get_records", "publish", "put_metric_data"} <= used     # the scan finds the real calls
    missing = sorted(BOTO_TO_IAM[m] for m in used if BOTO_TO_IAM[m] and BOTO_TO_IAM[m] not in calls_made())
    assert not missing, f"add to CALLS_MADE in deploy/local/inside.py (and the task role): {missing}"


def test_the_task_role_allows_every_call_the_stream_makes():
    ecs = (DEPLOY / "terraform" / "ecs.tf").read_text(encoding="utf-8")
    missing = [a for a in calls_made() if f'"{a}"' not in ecs]
    assert not missing, f"deploy/terraform/ecs.tf task role lacks {missing}"


# ------------------------------------------------------------------ the rehearsal's own logic
def change(address, actions, before=None, after=None, kind=None):
    return {"address": address, "type": kind or address.split(".")[0], "mode": "managed",
            "change": {"actions": actions, "before": before, "after": after}}


def test_a_second_plan_reports_real_drift_and_ignores_only_the_known_emulator_quirk():
    sg = "aws_vpc_security_group_ingress_rule.this[\"alb-console\"]"
    quirk = change(sg, ["update"], {"referenced_security_group_id": "000000000000/sg-1", "port": 443},
                   {"referenced_security_group_id": "sg-1", "port": 443})
    real = change(sg, ["update"], {"referenced_security_group_id": "000000000000/sg-1", "port": 443},
                  {"referenced_security_group_id": "sg-2", "port": 443})
    port = change("aws_vpc_security_group_ingress_rule.other", ["update"], {"from_port": 80}, {"from_port": 443})
    replace = change("aws_kinesis_stream.tx", ["delete", "create"], {"name": "a"}, {"name": "a"})
    noop = change("aws_iam_role.task", ["no-op"], {"name": "x"}, {"name": "x"})
    plan = {"resource_changes": [quirk, real, port, replace, noop,
                                 {"address": "data.aws_caller_identity.me", "type": "aws_caller_identity",
                                  "mode": "data", "change": {"actions": ["read"]}}]}
    assert rehearse.drift(plan) == [sg, "aws_vpc_security_group_ingress_rule.other", "aws_kinesis_stream.tx"]
    assert rehearse.drift({"resource_changes": [quirk, noop]}) == []



def test_an_alarm_the_emulator_returns_without_its_threshold_metric_is_not_drift_but_a_changed_one_is():
    """Floci drops ThresholdMetricId from an anomaly-band alarm, so the rehearsal failed on block_rate after a clean
    apply; a different band id is still a real change."""
    alarm = "aws_cloudwatch_metric_alarm.block_rate"
    dropped = change(alarm, ["update"], {"threshold_metric_id": None, "evaluation_periods": 2},
                     {"threshold_metric_id": "band", "evaluation_periods": 2})
    renamed = change(alarm, ["update"], {"threshold_metric_id": "old"}, {"threshold_metric_id": "band"})
    also_changed = change(alarm, ["update"], {"threshold_metric_id": None, "evaluation_periods": 2},
                          {"threshold_metric_id": "band", "evaluation_periods": 3})
    assert rehearse.drift({"resource_changes": [dropped]}) == []
    assert rehearse.drift({"resource_changes": [renamed]}) == [alarm]
    assert rehearse.drift({"resource_changes": [also_changed]}) == [alarm]

def test_down_removes_exactly_the_containers_the_emulator_started_for_the_rehearsal(monkeypatch):
    rows = "\n".join([
        "floci-aws-argus-aws-local-ecr\t",                         # its ECR registry (FLOCI_ENV's name, Floci's prefix)
        "argus-aws-local-ecr\t",                                   # the same, should Floci drop the prefix
        "argus-aws-local-lambda-argus-local-weekly-report-1\t",     # a Lambda container
        "floci-aws-rds-db-D00AF-7fb2b9\targus-local-mlflow",       # the RDS database of this stack
        "argus-test-floci-ecr\t",                                  # the test suites' emulator: not ours
        "floci-aws-argus-test-ecr\t",                              # the test suites' ECR registry: not ours
        "floci-aws-rds-db-OTHER\tsomeone-else-db",                 # another stack's database: not ours
    ])
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: rows)
    assert rehearse.leftovers() == ["floci-aws-argus-aws-local-ecr", "argus-aws-local-ecr",
                                    "argus-aws-local-lambda-argus-local-weekly-report-1", "floci-aws-rds-db-D00AF-7fb2b9"]
    env = rehearse.FLOCI_ENV
    assert env["FLOCI_SERVICES_ECR_REGISTRY_CONTAINER_NAME"].startswith(rehearse.EMULATOR)
    assert env["FLOCI_SERVICES_LAMBDA_CONTAINER_NAME_PREFIX"].startswith(rehearse.EMULATOR)
    assert env["FLOCI_SERVICES_LAMBDA_EPHEMERAL"] == "true"
    assert rehearse.STACK_PREFIX == f"argus-{rehearse.TF_VARS['environment']}"


def test_the_local_stream_sends_every_aws_client_to_floci_never_to_real_aws():
    """compose once set KINESIS_ENDPOINT only: SNS, CloudWatch and S3 clients of the local stream would have gone to
    the real AWS endpoints."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    stream = compose[compose.index("\n  stream:"):].split("\n  # ---", 1)[0]
    assert "AWS_ENDPOINT_URL: http://floci:4566" in stream and "KINESIS_ENDPOINT: http://floci:4566" in stream
    floci = compose[compose.index("\n  floci:"):compose.index("\n  stream:")]
    assert "image: floci/floci:2.7.0" in floci and "moto" not in compose.lower()


def test_scoring_token_from_env_file_else_none(tmp_path, monkeypatch):
    monkeypatch.setattr(rehearse, "ROOT", tmp_path)
    assert rehearse.scoring_token() == ""            # no built-in token: the rehearsal says the API will refuse
    (tmp_path / ".env").write_text("X=1\nARGUS_SCORING_TOKEN='s3cret'\n", encoding="utf-8")
    assert rehearse.scoring_token() == "s3cret"


def test_the_rehearsal_targets_the_compose_network_of_this_checkout():
    assert rehearse.NETWORK.endswith("_default") and rehearse.NETWORK == rehearse.NETWORK.lower()


# Terraform resource-type prefix -> the provider endpoint it calls. A new kind of resource fails this test until it is
# mapped here and given an endpoint in floci_override.tf (otherwise the rehearsal would call real AWS for it).
TYPE_TO_ENDPOINT = {
    "aws_cloudwatch_log": "logs", "aws_cloudwatch": "cloudwatch", "aws_ecr": "ecr", "aws_ecs": "ecs", "aws_iam": "iam",
    "aws_kinesis_firehose": "firehose", "aws_kinesis": "kinesis", "aws_lb": "elbv2", "aws_s3": "s3", "aws_sns": "sns",
    "aws_ssm": "ssm", "aws_sqs": "sqs", "aws_kms": "kms", "aws_caller_identity": "sts",
    "aws_internet_gateway": "ec2", "aws_route_table": "ec2", "aws_security_group": "ec2", "aws_subnet": "ec2",
    "aws_vpc": "ec2", "aws_availability_zones": "ec2", "aws_iam_policy_document": None,  # computed locally
    "aws_route": "ec2", "aws_eip": "ec2", "aws_nat_gateway": "ec2", "aws_instance": "ec2",
    "aws_acm": "acm", "aws_cognito": "cognitoidp", "aws_db": "rds", "aws_lambda": "lambda", "aws_scheduler": "scheduler",
    "aws_secretsmanager": "secretsmanager", "aws_service_discovery": "servicediscovery",
}


def test_the_rehearsal_replaces_the_gpu_host_with_the_local_api_and_applies_everything_else():
    assert rehearse.TF_VARS["gpu_host_enabled"] == "false"
    assert rehearse.TF_VARS["scoring_url_override"] == "http://scoring:8080"
    src = (DEPLOY / "local" / "rehearse.py").read_text(encoding="utf-8")
    assert "-target" not in src and "EMULATOR_SKIPS" not in src       # Floci creates every resource type we use


def test_the_override_sends_every_resource_to_the_emulator_and_keeps_state_out_of_the_repo():
    tf = (DEPLOY / "local" / "floci_override.tf").read_text(encoding="utf-8")
    assert 'path = "/work/state/terraform.tfstate"' in tf
    endpoints = set(re.findall(r"^\s+([a-z0-9]+)\s+= \"http://aws:4566\"", tf, re.M))
    types = set(re.findall(r'^(?:resource|data) "(aws_[a-z0-9_]+)"', "\n".join(
        p.read_text(encoding="utf-8") for p in (DEPLOY / "terraform").glob("*.tf")), re.M))
    for t in sorted(types):
        prefix = max((p for p in TYPE_TO_ENDPOINT if t.startswith(p)), key=len, default=None)
        assert prefix, f"{t}: map it in TYPE_TO_ENDPOINT and add its endpoint to deploy/local/floci_override.tf"
        assert TYPE_TO_ENDPOINT[prefix] in endpoints | {None}, f"{t}: no emulator endpoint {TYPE_TO_ENDPOINT[prefix]}"


@pytest.mark.parametrize("value,ok", [("up", True), ("verify", True), ("down", True), ("rm -rf", False), ("", False)])
def test_operations_action_accepts_only_the_rehearsal_commands(value, ok):
    import sys
    sys.path.insert(0, str(DEPLOY))
    import ops_catalog
    actions = ops_catalog.load(ROOT)
    if ok:
        assert ops_catalog.validate(actions, "aws_local", {"command": value}, ROOT) == {"command": value}
    else:
        with pytest.raises(ops_catalog.ActionError):
            ops_catalog.validate(actions, "aws_local", {"command": value}, ROOT)


def test_the_real_stack_never_points_at_the_emulator():
    """Floci is local only: the AWS deploy applies deploy/terraform as it is, so no endpoint override, emulator address
    or KINESIS_ENDPOINT may ever be in it (the stream on Fargate then uses the real Kinesis, SNS, S3, CloudWatch)."""
    for p in (DEPLOY / "terraform").rglob("*"):
        if p.is_file() and p.suffix in (".tf", ".tftpl", ".py", ".sh"):
            text = p.read_text(encoding="utf-8")
            for marker in ("endpoints {", "KINESIS_ENDPOINT", "AWS_ENDPOINT_URL", ":4566", "floci"):
                assert marker not in text, f"{p.relative_to(ROOT)} contains {marker!r}: emulator settings belong in deploy/local"
    assert "floci_override.tf" in (DEPLOY / "local" / "rehearse.py").read_text(encoding="utf-8")
    assert not (DEPLOY / "terraform" / "floci_override.tf").exists()


# ------------------------------------------------------------------ the test suites' Floci (deploy/local/test_floci.py)
spec_tf = importlib.util.spec_from_file_location("test_floci", DEPLOY / "local" / "test_floci.py")
test_floci = importlib.util.module_from_spec(spec_tf)
spec_tf.loader.exec_module(test_floci)


def container(name, created, **labels):
    return {"Name": "/" + name, "Created": created, "Config": {"Labels": labels}}


def test_test_floci_down_removes_only_what_it_started_never_the_rehearsal_or_older_containers():
    since = "2026-12-17T12:44:21.5Z"
    rows = [
        container("argus-test-floci", "2026-12-17T12:44:21.5Z"),                                # itself (no label)
        container("floci-aws-ec2-i-0abc", "2026-12-17T12:50:00.123456789Z", floci="true"),       # a test's EC2
        container("floci-aws-ec2-i-0old", "2026-12-17T12:44:21.12Z", floci="true"),              # before it: not ours
        container("argus-aws-local-ecr", "2026-12-17T12:51:00Z", floci="true"),                  # the rehearsal's
        container("floci-aws-rds-db-X", "2026-12-17T12:52:00Z", floci="true",
                  **{"io.floci.resource-id": "argus-local-mlflow"}),                              # the rehearsal's RDS
        container("unrelated", "2026-12-17T12:53:00Z"),                                          # not Floci's
    ]
    assert test_floci.started_by_us(rows, since) == ["floci-aws-ec2-i-0abc"]
    assert test_floci.created("2026-12-17T12:44:21Z") < test_floci.created("2026-12-17T12:44:21.000001Z")
    assert test_floci.REHEARSAL == (rehearse.EMULATOR,) and test_floci.REHEARSAL_STACK == rehearse.STACK_PREFIX
    assert test_floci.NAME != rehearse.EMULATOR and test_floci.NETWORK != rehearse.NETWORK
    assert test_floci.IMAGE == rehearse.FLOCI_IMAGE                                              # one pinned version
    assert test_floci.URL == "http://argus-test-floci:4566"


class FakeDocker:
    """The docker CLI over an in-memory set of images (the cleanup logic; the Docker daemon itself is not under test)."""
    def __init__(self, images, in_use=()):
        self.images, self.in_use, self.calls = set(images), set(in_use), []

    def __call__(self, *args, check=True):
        self.calls.append(args)
        if args[:2] == ("images", "-q"):
            return "" if args[2] == "--filter" else ("id" if args[2] in self.images else "")
        if args[0] == "rmi":
            self.images -= set(args[1:]) - self.in_use
        if args[:2] == ("images", "--format"):
            return "\n".join(sorted(self.images))
        return ""


def test_a_test_run_removes_its_test_images_and_clean_removes_every_emulator_image(monkeypatch):
    fake = FakeDocker({*test_floci.TEST_IMAGES, *test_floci.EMULATOR_IMAGES, rehearse.TF_IMAGE, rehearse.AWS_CLI_IMAGE,
                       "argus-training:latest", "postgres:16"})
    monkeypatch.setattr(test_floci, "docker", fake)
    monkeypatch.setattr(test_floci, "leftovers", lambda: [])
    test_floci.down(test_images=True)
    assert not fake.images & set(test_floci.TEST_IMAGES) and ("image", "prune", "-f") in fake.calls
    assert set(test_floci.EMULATOR_IMAGES) <= fake.images                 # the download cache stays after a test run

    monkeypatch.setattr(test_floci, "rehearsal_down", lambda: fake.calls.append(("rehearsal down",)))
    fake.in_use = {test_floci.IMAGE}                                      # the user's `argus.ps1 stream` is running
    test_floci.clean()
    assert ("rehearsal down",) in fake.calls
    assert fake.images == {"argus-training:latest", "postgres:16", test_floci.IMAGE}   # only what is not ours / in use


def test_the_emulator_image_list_follows_the_stack():
    runtimes = set(re.findall(r'runtime\s*=\s*"python(3\.\d+)"', (DEPLOY / "terraform" / "lambda.tf").read_text(encoding="utf-8")))
    assert runtimes and {f"public.ecr.aws/lambda/python:{v}" for v in runtimes} <= set(test_floci.EMULATOR_IMAGES)
    assert f"image: {test_floci.IMAGE}" in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert test_floci.IMAGE in test_floci.EMULATOR_IMAGES


class DockerState:
    """The docker CLI over in-memory containers {name: [volumes]}, volumes, networks (cleanup logic only)."""
    def __init__(self, containers, volumes=(), networks=(), stuck=()):
        self.containers = {k: list(v) for k, v in containers.items()}
        self.volumes, self.networks, self.stuck = set(volumes), set(networks), set(stuck)

    def __call__(self, *a, check=True):
        if a[:2] == ("ps", "-aq") and len(a) > 3:
            key, _, val = a[3].partition("=")
            if key == "name":
                return "id" if val.strip("^$") in self.containers else ""
            if key == "volume":
                return "id" if any(val in v for v in self.containers.values()) else ""
            return ""
        if a[:2] == ("ps", "-a") and "--filter" in a and a[a.index("--filter") + 1].startswith("network="):
            return "\n".join(sorted(self.containers))
        if a[0] == "inspect" and a[1] != "--format":
            import json
            return json.dumps([{"Mounts": [{"Type": "volume", "Name": v} for v in self.containers[n]]} for n in a[1:]])
        if a[0] == "inspect":
            return ""
        if a[0] == "rm":
            for n in [x for x in a[1:] if not x.startswith("-")]:
                if n not in self.stuck:
                    self.containers.pop(n, None)
        if a[:2] == ("volume", "inspect"):
            return a[-1] if a[-1] in self.volumes else ""
        if a[:2] == ("volume", "rm"):
            self.volumes.discard(a[2])
        if a[:2] == ("network", "ls"):
            return "id" if self.networks else ""
        if a[:2] == ("network", "rm") and not self.containers:
            self.networks.clear()
        return ""


def test_containers_go_with_their_volumes_except_one_another_container_still_uses():
    from dockerclean import remove_containers
    d = DockerState({"floci": ["anon1"], "rds": ["floci-aws-rds-db-x"], "users-db": ["shared"], "ours": ["shared"]},
                    volumes={"anon1", "floci-aws-rds-db-x", "shared", "users-own"})
    assert remove_containers(["floci", "rds", "ours", "never-existed"], d) == []
    assert d.containers == {"users-db": ["shared"]} and d.volumes == {"shared", "users-own"}


def test_down_removes_an_interrupted_suite_container_and_fails_when_anything_stays(monkeypatch):
    """An aborted `argus.ps1 test` left the platform suite's container running on argus-test: down removed only Floci,
    the network stayed (container attached), Floci's data volumes stayed, and down still reported success."""
    d = DockerState({"argus-test-floci": ["anon-floci"], "charming_keldysh": []}, volumes={"anon-floci"},
                    networks={"argus-test"})
    monkeypatch.setattr(test_floci, "docker", d)
    test_floci.down()
    assert not d.containers and not d.volumes and not d.networks

    d2 = DockerState({"argus-test-floci": [], "stuck_one": []}, networks={"argus-test"}, stuck={"stuck_one"})
    monkeypatch.setattr(test_floci, "docker", d2)
    with pytest.raises(SystemExit, match="stuck_one"):
        test_floci.down()


def test_rehearsal_down_removes_the_emulator_its_containers_their_volumes_and_the_state(monkeypatch):
    d = DockerState({"argus-aws-local": ["anon"], "argus-aws-stream": [], "argus-aws-local-ecr": ["floci-aws-ecr-registry-data"],
                     "floci-aws-rds-db-1": ["floci-aws-rds-db-1"]},
                    volumes={"anon", "floci-aws-ecr-registry-data", "floci-aws-rds-db-1", "argus-aws-local", "argus-tf-plugins"})
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: d(*a))
    monkeypatch.setattr(rehearse, "leftovers", lambda: ["argus-aws-local-ecr", "floci-aws-rds-db-1"])
    rehearse.down()
    assert not d.containers and d.volumes == {"argus-tf-plugins"}           # the provider cache: kept until `clean`


def test_argus_ps1_judges_a_command_by_its_exit_code_not_by_its_stderr():
    """`.\\argus.ps1 test *> log` aborted on a pytest warning: with "Stop", Windows PowerShell turns a redirected
    stderr line of a native program into a terminating error."""
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    run = ps1[ps1.index("function Run("):ps1.index("\n}", ps1.index("function Run("))]
    assert run.index('$ErrorActionPreference = "Continue"') < run.index("Invoke-Expression $cmd")
    assert 'if ($LASTEXITCODE -ne 0) { throw' in run
    test = ps1[ps1.index('  "test" {'):ps1.index('  "clean" {')]
    assert "test_floci.py up" in test and "finally { Run \"python deploy/local/test_floci.py down --test-images\" }" in test


def test_argus_ps1_runs_every_program_through_a_helper_that_ignores_stderr():
    """Windows PowerShell 5.1 with ErrorActionPreference=Stop throws on any redirected stderr line of a program, even
    with 2>$null: `serve` aborted on compose's "Container ... Running", and `stop ... 2>$null` on "Stopping"."""
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    helpers = ("function Run(", "function Invoke-Optional(", "function Invoke-Quiet(", "function Get-Output(")
    body_ends = {h: ps1.index("\n}", ps1.index(h)) for h in helpers}
    for h in helpers:
        body = ps1[ps1.index(h):body_ends[h]]
        assert '$ErrorActionPreference = "Continue"' in body, h
    outside = ps1
    for h in helpers:                                    # the helpers are the only places that run a program
        outside = outside.replace(ps1[ps1.index(h):body_ends[h]], "")
    code = [ln for ln in outside.splitlines() if not ln.lstrip().startswith("#")]
    bad = [ln for ln in code if re.match(r"\s*(docker|python|git)\s", ln) or "Invoke-Expression" in ln
           or re.search(r"[@$]\(\s*(docker|python)\s", ln) or "2>$null" in ln]
    assert not bad, bad


def test_the_rehearsal_stamps_its_blocklisted_payment_with_the_current_time():
    """The BLOCK check failed: the payment said local time +05:30 from a UTC container (5.5 h stale), so the API
    rejected it (400) before the blocklist rule could BLOCK it. Every transaction carries the current time."""
    src = (DEPLOY / "local" / "inside.py").read_text(encoding="utf-8")
    block = src[src.index("def block("):src.index("\ndef ", src.index("def block(") + 1)]
    assert '"transaction_time": datetime.now(timezone.utc).isoformat()' in block
    assert "strftime" not in block and "+05:30" not in block


def test_a_test_run_finds_its_prefixed_registry_and_leaves_the_rehearsals_alone(monkeypatch):
    """Floci runs the ECR registry as floci-aws-<configured name>: matching the bare name missed the test suites' own
    registry, and would have taken the rehearsal's for ours."""
    names = ["argus-test-floci", "floci-aws-argus-test-ecr", "floci-aws-argus-aws-local-ecr", "someone-else"]
    rows = [{"Name": f"/{n}", "Created": "2026-12-17T12:00:00Z", "Config": {"Labels": {"floci": "true"}}}
            for n in ("floci-aws-argus-aws-local-ecr", "floci-aws-argus-test-ecr")]

    def fake(*args, check=True):
        if args[:2] == ("inspect", "--format"):
            return "2026-12-17T11:00:00Z"                                  # our emulator started before both
        if args[0] == "inspect":
            return __import__("json").dumps(rows)
        if "-q" in args[1:3] or args[1] == "-aq":
            return "id1\nid2"
        if "--filter" in args and any(a.startswith("network=") for a in args):
            return ""
        return "\n".join(names)
    monkeypatch.setattr(test_floci, "docker", fake)
    assert test_floci.leftovers() == ["floci-aws-argus-test-ecr"]
    assert test_floci.started_by_us(rows, "2026-12-17T11:00:00Z") == ["floci-aws-argus-test-ecr"]


def test_mlflow_fits_the_memory_its_task_is_given():
    """MLflow 3 starts 4 web workers plus a background job runner and 3 job consumers (~2.4 GB measured): the ECS task
    has 1024 MB, so it would be killed and restarted in a loop. Both the task and the local service cap the workers
    and turn the (unused) job runner off."""
    ecs = (DEPLOY / "terraform" / "ecs.tf").read_text(encoding="utf-8")
    task = ecs[ecs.index('name         = "mlflow"'):ecs.index('resource "aws_ecs_service" "mlflow"')]
    assert '{ name = "MLFLOW_SERVER_ENABLE_JOB_EXECUTION", value = "false" }' in task
    assert "--workers ${var.mlflow_workers}" in task
    variables = (DEPLOY / "terraform" / "variables.tf").read_text(encoding="utf-8")
    default = lambda name: int(re.search(rf'variable "{name}" {{[^}}]*?default\s*=\s*(\d+)', variables, re.S).group(1))  # noqa: E731
    assert 250 + 200 * default("mlflow_workers") <= default("mlflow_memory")   # server + workers, ~200 MB each (measured)
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    local = compose[compose.index("\n  mlflow:"):compose.index("\n  scoring:")]
    assert 'MLFLOW_SERVER_ENABLE_JOB_EXECUTION: "false"' in local and "--workers 2" in local


def test_down_removes_the_vpc_networks_floci_made_for_ec2_and_only_those():
    """A test run left floci-aws-vpc-4566-... behind: Floci creates a Docker network per VPC that runs an EC2
    instance, and `down` removed only containers and volumes."""
    import json

    from dockerclean import created, remove_floci_networks
    nets = {"floci-aws-vpc-ours": "2026-12-17 15:24:09.521736106 +0000 UTC",      # Docker's network time format
            "floci-aws-vpc-older": "2026-12-17 09:00:00 +0000 UTC",                # before our emulator: not ours
            "floci-aws-vpc-busy": "2026-12-17 15:30:00 +0000 UTC"}                 # still has a container
    gone = []

    def run(*a):
        if a[:2] == ("network", "ls"):
            name = next((x.split("^")[1].rstrip("$") for x in a if x.startswith("name=")), None)
            left = [n for n in nets if n not in gone]
            return ("id" if name in left else "") if name else "\n".join(left)
        if a[:2] == ("network", "inspect"):
            return json.dumps([{"Name": n, "Created": t} for n, t in nets.items() if n not in gone])
        if a[:2] == ("network", "rm") and a[2] != "floci-aws-vpc-busy":
            gone.append(a[2])
        return ""
    assert created("2026-12-17 15:24:09.521736106 +0000 UTC") == created("2026-12-17T15:24:09.521736Z")
    assert remove_floci_networks("2026-12-17T15:00:00.1234567Z", run) == ["network floci-aws-vpc-busy"]
    assert gone == ["floci-aws-vpc-ours"]


def test_the_local_test_command_leaves_no_compose_network_behind():
    """`.\\argus.ps1 test` left argus_solution_default: `docker compose run` creates the project network and `--rm`
    removes only the container. The suites run with plain `docker run --rm`, the training code mounted read-only."""
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    test = ps1[ps1.index('  "test" {'):ps1.index('  "clean" {')]
    assert "docker compose run" not in test and "compose up" not in test
    assert "argus-training:latest" in test and ":/workspace/${_}:ro" in test


def test_the_local_test_command_writes_nothing_into_the_checkout():
    """The scoring suite left __pycache__ in training/ and scoring_api/: every suite that mounts code mounts it
    read-only and runs with PYTHONDONTWRITEBYTECODE."""
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    test = ps1[ps1.index('  "test" {'):ps1.index('  "clean" {')]
    for line in (x for x in test.splitlines() if "docker run" in x and "${PWD}" in x):
        mounts = re.findall(r'-v `"\$\{PWD\}[^`]*`"', line)
        assert mounts and all(m.endswith(':ro`"') for m in mounts), line
        assert "PYTHONDONTWRITEBYTECODE=1" in line or "argus-platform:test" in line, line


def test_services_that_mount_the_code_write_no_bytecode_into_the_checkout():
    """Serving left __pycache__ in training/: scoring and trainer import the mounted code. Each service that mounts
    ./training/argus_ft sets PYTHONDONTWRITEBYTECODE, itself or in its image (platform/Dockerfile)."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    blocks = re.split(r"\n  (?=[a-z][\w-]*:\n)", compose.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0])
    anchor = "*training-volumes" in compose and "./training/argus_ft:" in compose.split("x-training-volumes", 1)[1][:600]
    images = {"argus-platform": (ROOT / "platform" / "Dockerfile").read_text(encoding="utf-8")}
    for block in blocks:
        name = block.split(":", 1)[0].strip()
        if "./training/argus_ft:" in block or (anchor and "volumes: *training-volumes" in block):
            image = re.search(r"image: ([\w-]+)", block).group(1)
            assert 'PYTHONDONTWRITEBYTECODE: "1"' in block or "PYTHONDONTWRITEBYTECODE=1" in images.get(image, ""), name


def test_clean_knows_the_sidecar_image_the_rehearsal_pulls():
    """Floci's ECS starts the console task and pulls its outputs-sync sidecar: `clean` left that image behind."""
    assert rehearse.AWS_CLI_IMAGE == "public.ecr.aws/aws-cli/aws-cli:2.27.50"


def test_the_rehearsal_creates_the_compose_network_as_compose_would_and_removes_it_again(monkeypatch):
    """Rehearsing before anything was served created argus_solution_default without compose's labels: `docker compose
    up` then failed ("incorrect label com.docker.compose.network"), and `down` left the network behind."""
    calls = []

    def fake(*a, **k):
        calls.append(a)
        return "img" if a[0] == "images" else ""
    monkeypatch.setattr(rehearse, "docker", fake)
    rehearse.preflight()
    create = next(c for c in calls if c[:2] == ("network", "create"))
    assert create[-1] == rehearse.NETWORK
    for label in (f"com.docker.compose.project={rehearse.PROJECT}", "com.docker.compose.network=default",
                  "io.argus.rehearsal=true"):
        assert label in create

    state = {"label": True, "attached": False, "removed": False}

    def down_docker(*a, **k):
        if a[:2] == ("network", "ls"):
            return "net" if state["label"] or "label=io.argus.rehearsal=true" not in a else ""
        if a[:2] == ("ps", "-aq") and any(x.startswith("network=") for x in a):
            return "c1" if state["attached"] else ""
        if a[:2] == ("network", "rm"):
            state["removed"] = True
        return ""
    monkeypatch.setattr(rehearse, "docker", down_docker)
    monkeypatch.setattr(rehearse, "leftovers", lambda: [])
    rehearse.down()
    assert state["removed"]
    state.update(removed=False, attached=True)
    rehearse.down()                                                   # the user's served stack still uses it
    assert not state["removed"]
    state.update(attached=False, label=False)
    rehearse.down()                                                   # compose's own network: not ours
    assert not state["removed"]
