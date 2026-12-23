"""The local AWS rehearsal (deploy/local): the parts that need no Docker, and the static IAM check that keeps the
stream's AWS calls, the rehearsal's list of them and the task role in deploy/terraform/modules/services in step on every CI run."""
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
    ecs = (DEPLOY / "terraform" / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    missing = [a for a in calls_made() if f'"{a}"' not in ecs]
    assert not missing, f"deploy/terraform/modules/services task role lacks {missing}"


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
    assert rehearse.STACK_PREFIX == f"argus-{local_tfvars()['environment']}"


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
def local_tfvars() -> dict[str, str]:
    """deploy/terraform/environments/local.tfvars: the rehearsal's values (simple `name = value` lines)."""
    text = (DEPLOY / "terraform" / "environments" / "local.tfvars").read_text(encoding="utf-8")
    return {m[0]: m[1].strip('"') for m in re.findall(r"^(\w+)\s*=\s*(\S+)", text, re.M)}


TYPE_TO_ENDPOINT = {
    "aws_cloudwatch_log": "logs", "aws_cloudwatch": "cloudwatch", "aws_ecr": "ecr", "aws_ecs": "ecs", "aws_iam": "iam",
    "aws_kinesis_firehose": "firehose", "aws_kinesis": "kinesis", "aws_lb": "elbv2", "aws_s3": "s3", "aws_sns": "sns",
    "aws_ssm": "ssm", "aws_sqs": "sqs", "aws_kms": "kms", "aws_caller_identity": "sts",
    "aws_internet_gateway": "ec2", "aws_route_table": "ec2", "aws_security_group": "ec2", "aws_subnet": "ec2",
    "aws_vpc": "ec2", "aws_availability_zones": "ec2", "aws_iam_policy_document": None,  # computed locally
    "aws_route": "ec2", "aws_eip": "ec2", "aws_nat_gateway": "ec2", "aws_instance": "ec2",
    "aws_launch_template": "ec2", "aws_ec2_fleet": "ec2", "aws_ami": "ec2",
    "aws_acm": "acm", "aws_cognito": "cognitoidp", "aws_db": "rds", "aws_lambda": "lambda", "aws_scheduler": "scheduler",
    "aws_secretsmanager": "secretsmanager", "aws_service_discovery": "servicediscovery",
    "aws_flow_log": "ec2", "aws_default_security_group": "ec2", "aws_wafv2": "wafv2",
    "aws_elb_service_account": None,  # a fixed table in the provider: no API call
}


def test_the_rehearsal_applies_the_streams_capacity_settings(monkeypatch, tmp_path):
    """A festive-peak setup (README 16b) is rehearsed as it would deploy: TF_VAR_kinesis_* / stream_batch_size from the
    environment or .env reach Terraform; nothing else of .env does, and the rehearsal's own settings always win."""
    for k in rehearse.CAPACITY_VARS:
        monkeypatch.delenv(f"TF_VAR_{k}", raising=False)
    monkeypatch.setattr(rehearse, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("TF_VAR_kinesis_shards=4\nTF_VAR_gpu_host_enabled=true\nHF_TOKEN=x\n", encoding="utf-8")
    monkeypatch.setenv("TF_VAR_kinesis_mode", "PROVISIONED")
    args = rehearse.tf_var_args()
    assert "kinesis_shards=4" in args and "kinesis_mode=PROVISIONED" in args
    assert args[0] == "-var-file=environments/local.tfvars" and "gpu_host_enabled=true" not in args
    assert not any("HF_TOKEN" in a for a in args) and not any(a.startswith("stream_batch_size") for a in args)


def test_the_rehearsal_replaces_the_gpu_host_with_the_local_api_and_applies_everything_else():
    values = local_tfvars()
    assert values["gpu_host_enabled"] == "false" and values["scoring_url_override"] == "http://scoring:8080"
    assert values["enable_login"] == "false" and values["protect_data"] == "false"
    src = (DEPLOY / "local" / "rehearse.py").read_text(encoding="utf-8")
    assert "-target" not in src and "EMULATOR_SKIPS" not in src       # Floci creates every resource type we use


def test_the_override_sends_every_resource_to_the_emulator_and_keeps_state_out_of_the_repo():
    tf = (DEPLOY / "local" / "floci_override.tf").read_text(encoding="utf-8")
    assert 'path = "/work/state/terraform.tfstate"' in tf
    endpoints = set(re.findall(r"^\s+([a-z0-9]+)\s+= \"http://aws:4566\"", tf, re.M))
    types = set(re.findall(r'^(?:resource|data) "(aws_[a-z0-9_]+)"', "\n".join(
        p.read_text(encoding="utf-8") for p in (DEPLOY / "terraform").rglob("*.tf")
        if ".terraform" not in p.parts and "bootstrap" not in p.parts), re.M))
    for t in sorted(types):
        prefix = max((p for p in TYPE_TO_ENDPOINT if t.startswith(p)), key=len, default=None)
        assert prefix, f"{t}: map it in TYPE_TO_ENDPOINT and add its endpoint to deploy/local/floci_override.tf"
        assert TYPE_TO_ENDPOINT[prefix] in endpoints | {None}, f"{t}: no emulator endpoint {TYPE_TO_ENDPOINT[prefix]}"


@pytest.mark.parametrize("value,ok", [("up", True), ("training", True), ("verify", True), ("dataset", True),
                                      ("down", True), ("rm -rf", False),
                                      ("", False)])
def test_operations_action_accepts_only_the_rehearsal_commands(value, ok):
    import sys
    sys.path.insert(0, str(DEPLOY))
    import ops_catalog
    actions = ops_catalog.load(ROOT)
    if ok:
        assert ops_catalog.validate(actions, "aws_local", {"command": value}, ROOT) == {
            "command": value, "keep": False, "no_ui": False, "force": False}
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
                       rehearse.FLOCI_UI_IMAGE, "argus-training:latest", "postgres:16"})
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
    runtimes = set(re.findall(r'runtime\s*=\s*"python(3\.\d+)"', (DEPLOY / "terraform" / "modules" / "functions" / "main.tf").read_text(encoding="utf-8")))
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


def test_the_floci_web_console_is_on_by_default_pinned_and_reachable_from_this_machine_only(monkeypatch):
    assert rehearse.emulator_env(ui=False)["FLOCI_SERVICES_UI_ENABLED"] == "false"   # `--no-ui`
    env = rehearse.emulator_env()
    assert env["FLOCI_SERVICES_UI_ENABLED"] == "true"
    assert env["FLOCI_SERVICES_UI_IMAGE"] == rehearse.FLOCI_UI_IMAGE and re.fullmatch(r"floci/floci-ui:\d+\.\d+\.\d+",
                                                                                     rehearse.FLOCI_UI_IMAGE)  # pinned
    assert env["FLOCI_SERVICES_UI_CONTAINER_NAME"].startswith(rehearse.EMULATOR)    # named after the rehearsal
    assert env["FLOCI_SERVICES_UI_BIND_ADDRESS"] == "127.0.0.1"
    assert env["FLOCI_SERVICES_UI_KEEP_RUNNING_ON_SHUTDOWN"] == "false"
    assert {k: v for k, v in env.items() if not k.startswith("FLOCI_SERVICES_UI_")} == \
        {k: v for k, v in rehearse.FLOCI_ENV.items() if not k.startswith("FLOCI_SERVICES_UI_")}   # nothing else changes
    with pytest.raises(SystemExit, match="--no-ui goes with `up`"):
        rehearse.main(["down", "--no-ui"])
    for argv, ui in ((["up"], True), (["up", "--no-ui"], False)):                    # what `up` starts the emulator with
        steps = _flow(monkeypatch)
        with pytest.raises(SystemExit):
            rehearse.main(argv)
        assert ("start_emulator", {"ui": ui}) in steps


def test_the_live_stream_floci_opens_its_web_console_too_and_every_way_down_removes_it():
    """`.\\argus.ps1 stream` runs a second Floci (compose service `floci`): its console is on as well, pinned like the
    rehearsal's, on this machine only, on its own ports; stream stop / down / clean remove it under one name."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    floci = compose[compose.index("\n  floci:"):compose.index("\n  stream:")]
    assert 'FLOCI_SERVICES_UI_ENABLED: "true"' in floci
    assert f"FLOCI_SERVICES_UI_IMAGE: {rehearse.FLOCI_UI_IMAGE}" in floci              # the image clean removes
    assert f"FLOCI_SERVICES_UI_CONTAINER_NAME: {test_floci.STREAM_CONSOLE}" in floci
    assert "FLOCI_SERVICES_UI_BIND_ADDRESS: 127.0.0.1" in floci and 'KEEP_RUNNING_ON_SHUTDOWN: "false"' in floci
    assert 'ports: ["127.0.0.1:${ARGUS_FLOCI_PORT:-4567}:4566"]' in floci               # not the rehearsal's 4566
    assert "/var/run/docker.sock:/var/run/docker.sock" in floci                         # how Floci starts the console
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    assert f'--filter "name={test_floci.STREAM_CONSOLE}"' in ps1
    assert ps1.count("Remove-StreamConsole") == 3                                      # defined; stream stop; down


def test_clean_removes_a_stream_console_a_killed_floci_left_but_not_a_running_one(monkeypatch):
    removed = []
    monkeypatch.setattr(test_floci, "rehearsal_down", lambda: None)
    monkeypatch.setattr(test_floci, "down", lambda **k: None)
    monkeypatch.setattr(test_floci, "remove_containers", lambda names, run: removed.extend(names) or [])
    monkeypatch.setattr(test_floci, "remove_images", lambda images: [])
    for floci_running in (True, False):
        removed.clear()
        monkeypatch.setattr(test_floci, "docker", lambda *a, check=True, r=floci_running:
                            "abc" if r and a[:2] == ("ps", "-q") and "com.docker.compose.service=floci" in a[-1] else "")
        test_floci.clean()
        assert (test_floci.STREAM_CONSOLE in removed) is not floci_running
        assert (test_floci.FLOCI_PREFIX + test_floci.STREAM_CONSOLE in removed) is not floci_running


@pytest.mark.parametrize("ui_name", ["argus-aws-local-ui", "floci-aws-argus-aws-local-ui"])
def test_rehearsal_down_removes_the_web_console_container_whatever_floci_labels_it(monkeypatch, ui_name):
    """`up` makes the emulator start one more container (its web console); `down` removes it even when Floci does not mark it as
    one of its own (leftovers() would then not see it), and leaves other containers alone."""
    d = DockerState({"argus-aws-local": [], ui_name: ["ui-data"], "users-own": []},
                    volumes={"ui-data", "argus-aws-local", "argus-tf-plugins"})
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: d(*a))
    monkeypatch.setattr(rehearse, "leftovers", lambda: [])
    rehearse.down()
    assert set(d.containers) == {"users-own"} and d.volumes == {"argus-tf-plugins"}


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
    ecs = (DEPLOY / "terraform" / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    task = ecs[ecs.index('name         = "mlflow"'):ecs.index('resource "aws_ecs_service" "mlflow"')]
    assert '{ name = "MLFLOW_SERVER_ENABLE_JOB_EXECUTION", value = "false" },' in task
    assert "--workers ${var.sizes.mlflow.workers}" in task
    assert "workers = var.mlflow_workers" in (DEPLOY / "terraform" / "main.tf").read_text(encoding="utf-8")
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


def _flow(monkeypatch, verify_code=0, destroy_code=0):
    steps = []
    for name in ("preflight", "apply_stack", "seed_dataset", "ingest_three_times"):
        monkeypatch.setattr(rehearse, name, lambda n=name: steps.append(n))
    monkeypatch.setattr(rehearse, "start_emulator", lambda **k: steps.extend(["start_emulator", ("start_emulator", k)]))
    monkeypatch.setattr(rehearse, "handover_flow", lambda run: steps.append("handover_flow") or {"run": run})
    monkeypatch.setattr(rehearse, "run_stream", lambda: steps.append("run_stream") or {})
    monkeypatch.setattr(rehearse, "traffic", lambda *a: steps.append("traffic"))
    monkeypatch.setattr(rehearse, "verify", lambda: steps.append("verify") or verify_code)
    monkeypatch.setattr(rehearse, "destroy", lambda: steps.append("destroy") or destroy_code)
    monkeypatch.setattr(rehearse, "down", lambda: steps.append("down"))
    return steps


def test_a_rehearsal_ends_with_terraform_destroy_and_fails_when_the_destroy_leaves_something(monkeypatch):
    """terraform destroy was never exercised: `down` only threw the emulator and its state away. And `up` left the
    empty emulator running until someone ran `down`: a run removes what it started (CLAUDE.md)."""
    steps = _flow(monkeypatch)
    with pytest.raises(SystemExit) as e:
        rehearse.main(["up"])
    assert steps[-3:] == ["verify", "destroy", "down"] and e.value.code == 0
    # the dataset is put into S3 and loaded into RDS (load, keep, re-ingest) before the stream and the checks run
    assert steps.index("apply_stack") < steps.index("seed_dataset") < steps.index("ingest_three_times") < steps.index("verify")
    # the hand-over (flow S4a) after the dataset, before the stream (whose decisions must come from the handed-over run)
    assert steps.index("ingest_three_times") < steps.index("handover_flow") < steps.index("run_stream")
    for verify_code, destroy_code in ((0, 1), (1, 0)):
        steps = _flow(monkeypatch, verify_code, destroy_code)
        with pytest.raises(SystemExit) as e:
            rehearse.main(["up"])
        assert e.value.code == 1 and steps[-1] == "down"                # failed or not, the emulator goes
    steps = _flow(monkeypatch)
    with pytest.raises(SystemExit):
        rehearse.main(["up", "--keep"])                                  # kept for inspection: no destroy, no down
    assert "destroy" not in steps and "down" not in steps


def test_destroy_runs_as_ops_down_does_and_stops_when_the_audit_bucket_cannot_be_emptied(monkeypatch):
    calls = []
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: calls.append(("docker", *a)) or "")
    monkeypatch.setattr(rehearse, "terraform", lambda *a, **k: calls.append(("terraform", *a)) or "")
    codes = {"predestroy": 0, "gone": 0}

    class Done:
        def __init__(self, cmd):
            calls.append(("inside", cmd[-1]))
            self.returncode = codes[cmd[-1]]
    monkeypatch.setattr(rehearse.subprocess, "run", lambda cmd, **k: Done(cmd))
    assert rehearse.destroy() == 0
    order = [c[0] if c[0] != "inside" else c[1] for c in calls if c[0] in ("inside", "terraform")]
    assert order == ["predestroy", "terraform", "gone"]
    tf = next(c for c in calls if c[0] == "terraform")
    assert tf[1:4] == ("destroy", "-auto-approve", "-input=false") and "-var-file=environments/local.tfvars" in tf

    calls.clear()
    codes["predestroy"] = 1
    assert rehearse.destroy() == 1 and not any(c[0] == "terraform" for c in calls)
    codes.update(predestroy=0, gone=1)
    assert rehearse.destroy() == 1


def test_predestroy_empties_the_locked_audit_bucket_as_ops_down_does():
    src = (DEPLOY / "local" / "inside.py").read_text(encoding="utf-8")
    ops = (DEPLOY / "ops.py").read_text(encoding="utf-8")
    assert "--bypass-governance-retention" in ops and "BypassGovernanceRetention=True" in src
    assert "DeleteMarkers" in src and "DeleteMarkers" in ops


def test_the_ui_offers_every_rehearsal_command():
    import json
    action = json.loads((DEPLOY / "ops_actions.json").read_text(encoding="utf-8"))["actions"]["aws_local"]
    src = (DEPLOY / "local" / "rehearse.py").read_text(encoding="utf-8")
    choices = re.search(r'choices=\[([^\]]+)\]', src).group(1)
    assert action["params"]["command"]["options"] == [c.strip(' "') for c in choices.split(",")]


def test_destroy_leaves_no_log_group_terraform_does_not_own():
    """The destroy check excuses Floci's RDS ".../error" log group because AWS creates none: the database exports no
    logs. Exporting them would make AWS create log groups outside Terraform's state, left billing after `down`."""
    tf = "\n".join(p.read_text(encoding="utf-8") for p in (DEPLOY / "terraform").rglob("*.tf") if ".terraform" not in p.parts)
    assert "enabled_cloudwatch_logs_exports" not in tf
    src = (DEPLOY / "local" / "inside.py").read_text(encoding="utf-8")
    quirk = src[src.index("EMULATOR_LEFTOVERS"):].split("\n", 1)[0]
    ns: dict = {}
    exec(f"PREFIX = 'argus-local'\n{quirk}", ns)
    excused = ns["EMULATOR_LEFTOVERS"][0]
    assert excused("/aws/rds/instance/argus-local-mlflow/error")
    assert not excused("/aws/rds/instance/argus-local-mlflow/postgresql")       # a real export: never excused
    assert not excused("/ecs/argus-local/stream") and not excused("/aws/rds/instance/other-db/error")


def test_the_api_check_counts_answers_over_the_run_not_the_last_call():
    """The check failed with 206 decisions scored because the last call (in the attack wave's burst) timed out."""
    tree = ast.parse((DEPLOY / "local" / "inside.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "api_reached")
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "inside.py", "exec"), ns)
    ok, detail = ns["api_reached"]({"scored": 206, "errors": 8, "status": "error (ReadTimeout)", "active_run": "smoke"}, "u")
    assert ok and "206 scored" in detail and "ReadTimeout" in detail
    assert ns["api_reached"]({"scored": 0, "errors": 5, "status": "error (ConnectError)"}, "u")[0] is False
    assert ns["api_reached"]({}, "u")[0] is None


def test_the_rehearsal_gives_the_stream_task_the_local_apis_budget_and_aws_keeps_300_ms():
    """With production's 300 ms against a laptop GPU, one slow call opened the breaker and a run scored 1 of 189
    payments with the model (the rest failed open), so the rehearsal barely exercised the API path."""
    smoke = (ROOT / "training" / "configs" / "smoke.yaml").read_text(encoding="utf-8")
    max_deadline_s = int(re.search(r"max_deadline_ms:\s*(\d+)", smoke).group(1)) / 1000
    assert float(rehearse.TF_VARS["scoring_timeout_s"]) > max_deadline_s
    variables = (DEPLOY / "terraform" / "variables.tf").read_text(encoding="utf-8")
    assert re.search(r'variable "scoring_timeout_s" \{[^}]*default\s*=\s*0\.3', variables, re.S)


def test_a_secret_never_reaches_the_command_line_or_the_log(monkeypatch, capsys):
    """The rehearsal printed `-e REHEARSAL_SCORING_TOKEN=<the .env token>` (CLAUDE.md: never print secrets). Secrets now
    go to docker through its environment (`-e NAME`), and the echo hides any KEY=value that looks secret."""
    secret = "s3cr3t-token-value-0123456789"
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(rehearse.subprocess, "run", lambda cmd, **k: seen.update(cmd=cmd, env=k.get("env")) or Done())
    rehearse.inside("token", env={"REHEARSAL_SCORING_TOKEN": secret})
    out = capsys.readouterr().out
    assert secret not in out and not any(secret in a for a in seen["cmd"])
    assert "REHEARSAL_SCORING_TOKEN" in seen["cmd"] and seen["env"]["REHEARSAL_SCORING_TOKEN"] == secret
    rehearse.docker("run", "-e", f"CONTROL_API_KEY={secret}", "img")                # an echo of KEY=value: masked
    assert secret not in capsys.readouterr().out
    assert rehearse.shown("AWS_REGION=ap-south-1") == "AWS_REGION=ap-south-1"           # the rest is shown as it is


# ------------------------------------------------------------------ the hand-over flow (laptop run -> AWS serving)
def test_the_rehearsal_runs_the_gpu_hosts_own_model_sync_command():
    """The emulated GPU host must pull models/ with refresh.sh's exact command, so a change there is rehearsed too."""
    cmd = rehearse.model_sync_command()
    assert cmd.startswith('awsr s3 sync "s3://$BUCKET/models/" outputs/') and cmd.endswith('|| log "model sync failed"')
    assert "--delete" in cmd and '--exclude "_*"' in cmd          # the scoring state (outputs/_scoring) is never touched
    assert cmd in rehearse.REFRESH_TEMPLATE.read_text(encoding="utf-8")


def test_a_template_without_the_model_sync_stops_the_rehearsal(tmp_path):
    t = tmp_path / "refresh.sh.tftpl"
    t.write_text("#!/bin/bash\necho nothing to sync\n")
    with pytest.raises(SystemExit):
        rehearse.model_sync_command(t)


@pytest.mark.parametrize("status, live", [("candidate", True), ("test", False), ("rejected", False),
                                          ("unverified", False)])
def test_the_activation_check_uses_ops_rule_only_a_candidate_goes_live(status, live):
    res = rehearse.activation("laptop_smoke", status)
    assert res["ok"] is True                                       # the rule decided as it must
    assert ("may go live" in res["detail"]) is live and ("refused" in res["detail"]) is not live


def test_a_run_whose_status_is_unknown_fails_the_activation_check():
    assert rehearse.activation("laptop_smoke", None)["ok"] is False   # nothing pulled: never a pass


def test_the_handover_sends_the_served_run_unless_one_is_named(monkeypatch):
    monkeypatch.setenv("RUN_NAME", "laptop_smoke")
    assert rehearse.handover_run() == "laptop_smoke"
    assert rehearse.handover_run("argus_prod") == "argus_prod"


def test_a_missing_run_is_recorded_as_a_failure_not_skipped(monkeypatch):
    stored = {}
    monkeypatch.setattr(rehearse, "store", lambda name, data: stored.update({name: data}))
    monkeypatch.setattr(rehearse, "start_mlflow", lambda: pytest.fail("nothing may start without a run"))
    out = rehearse.handover_flow("no_such_run_xyz")
    assert out["run"] == "" and "no finished run" in out["error"] and stored["handover.json"] == out


def test_the_handover_uses_the_cli_image_hs_py_runs_and_clean_and_down_remove_it():
    hs = (DEPLOY / "hyperstack" / "hs.py").read_text(encoding="utf-8")
    assert f'"{rehearse.HANDOVER_CLI_IMAGE}"' in hs
    floci = (DEPLOY / "local" / "test_floci.py").read_text(encoding="utf-8")
    assert "rehearse.MLFLOW_IMAGE" in floci and "rehearse.HANDOVER_CLI_IMAGE" in floci


def test_rehearsal_down_also_removes_the_mlflow_task_and_the_gpu_hosts_volume(monkeypatch):
    d = DockerState({rehearse.MLFLOW: [], "argus-aws-local": []},
                    volumes={rehearse.GPU_VOLUME, "argus-aws-local", "argus-tf-plugins"})
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: d(*a))
    monkeypatch.setattr(rehearse, "leftovers", lambda: [])
    rehearse.down()
    assert not d.containers and d.volumes == {"argus-tf-plugins"}


# ------------------------------------------------------------------ training started from the console (`training`)
@pytest.fixture
def standin(tmp_path, monkeypatch):
    """deploy/local/hyperstack_standin.py, served in this process on a free port, with its state in tmp_path."""
    import importlib.util
    import threading
    from http.server import ThreadingHTTPServer
    spec = importlib.util.spec_from_file_location("hyperstack_standin", DEPLOY / "local" / "hyperstack_standin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "STATE", tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1", tmp_path
    server.shutdown()


def test_the_hyperstack_stand_in_answers_the_client_the_retrain_lambda_uses(standin):
    """The rehearsal's Hyperstack is the real client (deploy/hyperstack/hyperstack_api.py) against the stand-in: the
    calls the retrain Lambda makes to start, list, reap and stop a VM, and the cloud-init it hands over is kept."""
    import sys
    sys.path.insert(0, str(DEPLOY / "hyperstack"))
    from hyperstack_api import Hyperstack, HyperstackError
    url, state = standin
    api = Hyperstack("rehearsal-stand-in", url)
    api.ensure_environment("argus", "CANADA-1")
    api.ensure_environment("argus", "CANADA-1")                       # idempotent, as on Hyperstack
    assert [f["name"] for f in api.flavors("CANADA-1")] == ["n3-A100x1", "n3-A100x2"]
    vm = api.create_vm("argus-train-aws-smoke", "argus", "n3-A100x1", "img", "argus",
                       user_data="#!/bin/bash\necho boot\n", labels=["argus", "run=aws_smoke", "profile=smoke"])
    assert vm["status"] == "ACTIVE" and api.vm(vm["id"])["name"] == "argus-train-aws-smoke"
    assert [v["name"] for v in api.vms("argus-train")] == ["argus-train-aws-smoke"] and api.vms("argus-laptop") == []
    assert (state / f"vm-{vm['id']}.user_data").read_text() == "#!/bin/bash\necho boot\n"
    assert api.delete_vm(vm["id"]) is True and api.delete_vm(vm["id"]) is False and api.vms() == []
    with pytest.raises(HyperstackError, match="401"):                  # no api_key header: refused, as Hyperstack does
        _no_key(url)


def _no_key(url):
    import urllib.error
    import urllib.request
    from hyperstack_api import HyperstackError
    try:
        urllib.request.urlopen(f"{url}/core/virtual-machines", timeout=5)
    except urllib.error.HTTPError as e:
        raise HyperstackError(f"HTTP {e.code}") from None


def test_the_retrain_lambda_reads_its_vm_fields_from_the_stand_in(standin, monkeypatch):
    """The fields the console's status and the reaper read (labels, created_at, flavor) come back as the Lambda
    parses them."""
    import importlib.util
    import sys
    url, _ = standin
    sys.path.insert(0, str(DEPLOY / "hyperstack"))
    from hyperstack_api import Hyperstack
    vm = Hyperstack("k", url).create_vm("argus-train-aws-smoke", "argus", "n3-A100x2", "img", "argus",
                                         labels=["argus", "run=aws_smoke", "profile=smoke", "flavor=n3-A100x2"])
    for k, v in {"MODEL_BUCKET": "m", "DATA_BUCKET": "d", "DATASET_KEY": "dataset/x.tar.gz", "TRAINING_SECRET": "s",
                 "CODE_PARAM": "/argus/code", "AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1",
                 "HYPERSTACK": '{"region": "CANADA-1", "flavor": "n3-A100x1", "image": "img", "environment": "argus",'
                               ' "keypair": "argus"}'}.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location(
        "retrain_standin", DEPLOY / "terraform" / "modules" / "functions" / "src" / "retrain.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    d = mod._describe(Hyperstack("k", url).vm(vm["id"]))
    assert (d["run_name"], d["profile"], d["flavor"]) == ("aws_smoke", "smoke", "n3-A100x2")
    assert mod._created(Hyperstack("k", url).vm(vm["id"])) is not None


def test_the_vm_runs_the_lambdas_cloud_init_unchanged_but_for_its_folder():
    """The stand-in VM may only move the cloud-init's folder (to where this machine's Docker sees it): every other
    line - the downloads, setup_vm.sh, train.sh - is the Lambda's own."""
    src = (DEPLOY / "local" / "rehearse.py").read_text(encoding="utf-8")
    boot = src[src.index("def boot_vm"):src.index("def console_promotions")]
    assert boot.count(".replace(") == 1 and 'user_data.replace("/home/ubuntu/argus", home)' in boot
    retrain = (DEPLOY / "terraform" / "modules" / "functions" / "src" / "retrain.py").read_text(encoding="utf-8")
    assert "mkdir -p /home/ubuntu/argus && cd /home/ubuntu/argus" in retrain


def test_the_vm_stand_in_is_what_the_hyperstack_image_brings_and_keeps_only_the_emulator_settings():
    dockerfile = (DEPLOY / "local" / "vm" / "Dockerfile").read_text(encoding="utf-8")
    variables = (DEPLOY / "terraform" / "variables.tf").read_text(encoding="utf-8")
    assert "Ubuntu Server 22.04" in variables and "FROM ubuntu:jammy-" in dockerfile    # the same release
    assert "nvidia-container-toolkit=${NVIDIA_TOOLKIT}" in dockerfile                  # setup_vm.sh checks it is there
    assert all(":" in i and not i.endswith(":latest") for i in rehearse.VM_BASE_IMAGES)  # pinned
    assert 'env_keep += "AWS_ENDPOINT_URL ARGUS_AWS_CLI_NETWORK"' in dockerfile


def test_rehearsal_down_also_removes_what_training_started(monkeypatch):
    names = [rehearse.VM, rehearse.HYPERSTACK, rehearse.CONSOLE_WEB, rehearse.CONSOLE, rehearse.CONSOLE_SYNC]
    vols = {rehearse.VM_VOLUME, rehearse.HYPERSTACK_VOLUME, *rehearse.CONSOLE_VOLUMES}
    d = DockerState({**{n: [] for n in names}, "argus-aws-local": []},
                    volumes=vols | {"argus-aws-local", "argus-tf-plugins"})
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: d(*a))
    monkeypatch.setattr(rehearse, "leftovers", lambda: [])
    rehearse.down()
    assert not d.containers and d.volumes == {"argus-tf-plugins"}


def test_destroy_stops_the_training_flows_containers_first():
    src = (DEPLOY / "local" / "rehearse.py").read_text(encoding="utf-8")
    body = src[src.index("def destroy"):src.index("def inside_cmd")]
    assert all(n in body for n in ("VM", "HYPERSTACK", "CONSOLE_WEB", "CONSOLE", "CONSOLE_SYNC"))


def test_the_emulator_keeps_s3_objects_on_disk_not_in_memory():
    """Bug: Floci keeps S3 objects in memory by default; the hand-over of a ~3 GB run next to a served model got the
    emulator OOM-killed on a small Docker VM (exit 137) and every later step failed. With or without the web console."""
    for ui in (True, False):
        assert rehearse.emulator_env(ui)["FLOCI_STORAGE_SERVICES_S3_MODE"] == "persistent"


def test_mlflow_call_posts_without_query_parameters(monkeypatch):
    """Bug: a local `import urllib.parse` made `urllib` local to mlflow_call, so every call without params (setting
    the production alias) raised UnboundLocalError and the rehearsal stopped at the MLflow approval."""
    import io
    seen = []

    def urlopen(req, timeout=None):
        seen.append((req.full_url, req.get_method(), req.data))
        return io.BytesIO(b"{}")
    monkeypatch.setattr(rehearse.urllib.request, "urlopen", urlopen)
    assert rehearse.mlflow_call("registered-models/alias", {"name": "argus-fraud", "alias": "production",
                                                            "version": "1"}) == {}
    assert rehearse.mlflow_call("model-versions/search", params={"filter": "name='argus-fraud'"}) == {}
    assert seen[0][1] == "POST" and seen[0][0].endswith("/registered-models/alias") and b"production" in seen[0][2]
    assert seen[1][1] == "GET" and "filter=name%3D%27argus-fraud%27" in seen[1][0]


def test_the_vm_stand_in_has_the_docker_group_setup_vm_adds_ubuntu_to():
    """Bug: the stand-in copied the Docker CLI in but had no `docker` group (the VM image's Docker package creates
    it), so setup_vm.sh's `usermod -aG docker` failed and the console-started training stopped at step 2."""
    dockerfile = (ROOT / "deploy" / "local" / "vm" / "Dockerfile").read_text(encoding="utf-8")
    assert "groupadd -f docker" in dockerfile
    assert "usermod -aG docker" in (ROOT / "deploy" / "hyperstack" / "setup_vm.sh").read_text(encoding="utf-8")


def test_each_training_starts_the_hyperstack_stand_in_with_no_vms(monkeypatch):
    """Bug: the stand-in's state volume outlived an attempt, so its VM (container already gone) stayed "running" and
    the next `training` was refused (one training VM at a time). The state is removed before the stand-in starts."""
    calls: list[tuple] = []
    monkeypatch.setattr(rehearse, "docker", lambda *a, **k: calls.append(a) or "")
    rehearse.start_hyperstack_standin()
    vol = [c[:2] for c in calls if c[0] == "volume"]
    assert vol == [("volume", "rm"), ("volume", "create")]
    assert calls.index(next(c for c in calls if c[:2] == ("volume", "rm"))) < calls.index(next(c for c in calls if c[0] == "run"))


def _inside_function(name: str) -> dict:
    tree = ast.parse((DEPLOY / "local" / "inside.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "inside.py", "exec"), ns)
    return ns


def test_the_console_promotion_check_compares_mlflow_with_before_the_buttons_not_with_no_alias():
    """`training` failed although every button was refused: `up`'s approval check had already set `production`."""
    refuse = _inside_function("promotions_refused")["promotions_refused"]
    calls = [{"via": "Registry Promote", "run": "laptop_smoke", "status": "test", "http": 409},
             {"via": "Scoring Activate", "run": "aws_smoke", "status": "test", "http": 409}]
    assert refuse(calls, "none", {"production": "1"}, {"production": "1"})
    assert not refuse(calls, "none", {"production": "1"}, {"production": "2"})        # a button moved the alias
    assert not refuse(calls, "none", {}, {"production": "2"})
    assert not refuse(calls, "aws_smoke", {}, {})                                     # SSM went live
    assert not refuse([dict(calls[0], http=200)], "none", {}, {})
    assert not refuse(calls, "none", {}, {"error": "unreachable"})
    assert not refuse([], "none", {}, {})


def test_the_holdout_replay_check_reads_the_whole_rehearsal_not_the_last_hour():
    """`training` checks the stream an hour or more after it ran: a 60-minute window saw no source at all."""
    src = (DEPLOY / "local" / "inside.py").read_text(encoding="utf-8")
    assert 'params={"minutes": SUMMARY_WINDOW_MIN}' in src and '"minutes": 60}' not in src
    tree = ast.parse(src)
    value = next(n.value for n in tree.body if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", "") == "SUMMARY_WINDOW_MIN" for t in n.targets))
    assert eval(compile(ast.Expression(value), "inside.py", "eval")) == 60 * 24 * 7   # the API's le= limit
    api = (DEPLOY.parent / "stream" / "argus_stream" / "api.py").read_text(encoding="utf-8")
    assert "le=60 * 24 * 7" in api
