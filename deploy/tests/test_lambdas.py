"""The Lambda functions (deploy/terraform/lambda) against Floci: real S3, SNS, SSM, Secrets Manager and CloudWatch
calls (fixture `floci`, conftest.py). The registrar's checksum gate and copy order, the retrain function's refusals
and VM naming (the Hyperstack API is a stand-in: it is not AWS), the weekly report, and one function deployed to and
invoked on Floci's Lambda service."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

LAMBDA = Path(__file__).resolve().parents[1] / "terraform" / "lambda"
HYPERSTACK = Path(__file__).resolve().parents[1] / "hyperstack"


def load(name):
    """A fresh copy of the function module: its boto3 clients are created at import, on the emulator."""
    spec = importlib.util.spec_from_file_location(f"lambda_{name}", LAMBDA / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    """The function's real S3 client (on Floci), with the keys it copied to, in order: the copy ORDER is the
    property under test (bundle.json last), which S3 itself does not record."""

    def __init__(self, client):
        self._c, self.copies = client, []

    def copy(self, src, bucket, key, **kw):
        self.copies.append(key)
        return self._c.copy(src, bucket, key, **kw)

    def copy_object(self, **kw):
        self.copies.append(kw["Key"])
        return self._c.copy_object(**kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


@pytest.fixture
def aws(floci, monkeypatch):
    """A models bucket, an alerts topic (read through SQS), the training secret and the code parameter."""
    bucket = floci.bucket("argus-models")
    topic, queue = floci.topic()
    sm, ssm = floci.client("secretsmanager"), floci.client("ssm")
    secret = sm.create_secret(Name=floci.name("argus-training"), SecretString=json.dumps({
        "HYPERSTACK_API_KEY": "hs-key", "SUPABASE_URL": "u", "SUPABASE_KEY": "k", "HF_TOKEN": "h",
        "ARGUS_HANDOVER_KEY_ID": "id", "ARGUS_HANDOVER_KEY_SECRET": "sec"}))["ARN"]
    param = "/" + floci.name("argus") + "/code"
    ssm.put_parameter(Name=param, Value="code/argus-abc.tar.gz", Type="String")
    floci.put(bucket, "code/argus-abc.tar.gz", b"tgz")
    floci.on_cleanup(lambda: sm.delete_secret(SecretId=secret, ForceDeleteWithoutRecovery=True))
    floci.on_cleanup(lambda: ssm.delete_parameter(Name=param))
    for k, v in {"MODEL_BUCKET": bucket, "TRAINING_SECRET": secret, "CODE_PARAM": param, "ALERTS_TOPIC": topic,
                 "MLFLOW_URL": "",
                 "HYPERSTACK": json.dumps({"region": "CANADA-1", "flavor": "n3-A100x1", "image": "img",
                                           "environment": "argus", "keypair": "argus-operator"})}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.syspath_prepend(str(HYPERSTACK))
    floci.models, floci.queue = bucket, queue
    return floci


def handover(aws, run, files: dict[str, bytes], status="candidate", tamper=None):
    entries = []
    for path, body in files.items():
        aws.put(aws.models, f"handover/{run}/{path}", body)
        entries.append({"path": path, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
    if tamper:
        aws.put(aws.models, f"handover/{run}/{tamper}", b"tampered")
    aws.put(aws.models, f"handover/{run}/bundle.json", json.dumps({"run": run, "status": status, "files": entries}).encode())


def registrar(aws):
    reg = load("registrar")
    reg.s3 = Recorder(reg.s3)
    return reg


# ------------------------------------------------------------------ registrar
def test_registrar_verifies_copies_bundle_json_last_and_cleans_the_handover(aws):
    reg = registrar(aws)
    handover(aws, "argus_x", {"report.json": b"{}", "scorer_student/fp8/model.safetensors": b"w" * 5000})
    out = reg.handler({"Records": [{"s3": {"object": {"key": "handover/argus_x/bundle.json"}}}]}, None)
    assert out["results"][0]["ok"]
    assert reg.s3.copies[-1] == "models/argus_x/bundle.json"                       # the GPU host serves only after it
    assert aws.body(aws.models, "models/argus_x/scorer_student/fp8/model.safetensors") == b"w" * 5000
    head = aws.client("s3").head_object(Bucket=aws.models, Key="models/argus_x/scorer_student/fp8/model.safetensors")
    assert head["Metadata"]["sha256"] == hashlib.sha256(b"w" * 5000).hexdigest()  # a retry skips it by this
    assert aws.keys(aws.models, "handover/") == []
    assert "registered" in aws.messages(aws.queue)[-1]["Subject"]


def test_registrar_rejects_a_changed_file_and_copies_no_bundle_json(aws):
    reg = registrar(aws)
    handover(aws, "argus_y", {"report.json": b"{}", "model.bin": b"abc"}, tamper="model.bin")
    out = reg.handler({"run": "argus_y"}, None)
    assert not out["results"][0]["ok"] and "model.bin" in out["results"][0]["error"]
    assert "models/argus_y/bundle.json" not in aws.keys(aws.models)
    assert "handover/argus_y/bundle.json" in aws.keys(aws.models)
    assert "REJECTED" in aws.messages(aws.queue)[-1]["Subject"]


def test_registrar_refuses_paths_outside_the_run(aws):
    reg = registrar(aws)
    aws.put(aws.models, "handover/argus_z/bundle.json", json.dumps({"run": "argus_z", "status": "candidate", "files": [
        {"path": "../models/other/x", "bytes": 1, "sha256": "0" * 64}]}).encode())
    assert not reg.handler({"run": "argus_z"}, None)["results"][0]["ok"]
    assert aws.keys(aws.models, "models/") == []


def test_registrar_retry_skips_files_already_copied(aws):
    reg = registrar(aws)
    handover(aws, "argus_r", {"a.bin": b"1", "b.bin": b"2"})
    reg.register("argus_r")
    handover(aws, "argus_r", {"a.bin": b"1", "b.bin": b"2"})
    reg.s3.copies.clear()
    reg.register("argus_r")
    assert reg.s3.copies == ["models/argus_r/bundle.json"]


# ------------------------------------------------------------------ retrain (Hyperstack is not AWS: a stand-in)
class FakeHyperstack:
    vms_now: list = []
    created: list = []

    def __init__(self, key):
        assert key == "hs-key"

    def vms(self, prefix=""):
        return [v for v in FakeHyperstack.vms_now if v["name"].startswith(prefix)]

    def ensure_environment(self, *a):
        pass

    def ensure_keypair(self, *a):
        pass

    def create_vm(self, name, env, flavor, image, key, user_data=None, labels=None):
        FakeHyperstack.created.append({"name": name, "user_data": user_data, "labels": labels})
        return {"id": 7, "status": "CREATING"}

    def delete_vm(self, vm_id):
        FakeHyperstack.vms_now = [v for v in FakeHyperstack.vms_now if v["id"] != vm_id]
        return True


@pytest.fixture
def retrain(aws, monkeypatch):
    mod = load("retrain")
    monkeypatch.setattr(mod, "Hyperstack", FakeHyperstack)
    FakeHyperstack.vms_now, FakeHyperstack.created = [], []
    return mod


START = {"action": "start", "profile": "prod", "run_name": "argus_202612", "requested_by": "test-requester",
         "approved_by": "test-approver", "reason": "monthly refresh"}


def test_retrain_start_creates_one_vm_with_presigned_code_and_env_never_the_api_key(retrain, aws):
    out = retrain.handler(dict(START), None)
    assert out["ok"] and out["vm_name"] == "argus-train-argus-202612"
    ud = FakeHyperstack.created[0]["user_data"]
    assert "train.sh" in ud and "PROFILE=prod" in ud and "RUN_NAME=argus_202612" in ud
    assert "hs-key" not in ud and "KEY_SECRET" not in ud and "=sec" not in ud   # secrets: presigned URL only
    assert "code/argus-abc.tar.gz" in ud and "X-Amz-Signature" in ud           # presigned by S3 (the emulator)
    env = aws.body(aws.models, "retrain/argus_202612/env").decode()             # read from the training secret
    assert "ARGUS_HANDOVER_KEY_SECRET=sec" in env and "HYPERSTACK_API_KEY" not in env
    assert "run=argus_202612" in FakeHyperstack.created[0]["labels"]


@pytest.mark.parametrize("change,error", [({"profile": "prod_a100"}, "profile"), ({"run_name": "Bad"}, "run_name"),
                                          ({"run_name": ""}, "run_name")])
def test_retrain_start_refuses_bad_requests(retrain, change, error):
    out = retrain.handler({**START, **change}, None)
    assert not out["ok"] and error in out["error"] and not FakeHyperstack.created


def test_retrain_runs_one_vm_at_a_time_and_never_retrains_a_registered_run(retrain, aws):
    FakeHyperstack.vms_now = [{"id": 1, "name": "argus-train-argus-202611", "status": "ACTIVE"}]
    assert "one at a time" in retrain.handler(dict(START), None)["error"]
    FakeHyperstack.vms_now = []
    aws.put(aws.models, "models/argus_202612/bundle.json", b"{}")
    assert "already registered" in retrain.handler(dict(START), None)["error"]


def test_scheduled_run_names_get_the_month(retrain):
    out = retrain.handler({**START, "run_name": "argus_{yyyymm}"}, None)
    assert out["ok"] and out["vm_name"].startswith("argus-train-argus-2")


def test_reaper_deletes_finished_and_overrun_vms_only(retrain, aws):
    FakeHyperstack.vms_now = [
        {"id": 1, "name": "argus-train-argus-a", "status": "ACTIVE", "created_at": "2099-01-01T00:00:00"},
        {"id": 2, "name": "argus-train-argus-b", "status": "ACTIVE", "created_at": "2000-01-01T00:00:00"},
        {"id": 3, "name": "argus-train-argus-c", "status": "ACTIVE", "created_at": "2099-01-01T00:00:00"},
    ]
    aws.put(aws.models, "handover/argus_a/bundle.json", b"{}")       # no labels: the run comes back from the VM name
    out = retrain.handler({"action": "reap"}, None)
    assert sorted(d["name"] for d in out["deleted"]) == ["argus-train-argus-a", "argus-train-argus-b"]
    assert [v["id"] for v in FakeHyperstack.vms_now] == [3]


def test_unknown_action(retrain):
    assert not retrain.handler({"action": "rm"}, None)["ok"]


# ------------------------------------------------------------------ weekly report (MLOPS-03)
@pytest.fixture
def report_env(aws, monkeypatch):
    ns, prefix = "Argus/" + aws.name("test"), aws.name("argus-test") + "-"
    param = "/" + aws.name("argus") + "/active-run"
    ssm, cw = aws.client("ssm"), aws.client("cloudwatch")
    ssm.put_parameter(Name=param, Value="argus_prod", Type="String")
    aws.on_cleanup(lambda: ssm.delete_parameter(Name=param))
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    stream = [{"Name": "Service", "Value": "stream"}]
    cw.put_metric_data(Namespace=ns, MetricData=[
        {"MetricName": n, "Dimensions": stream, "Timestamp": yesterday, "Value": v, "Unit": "Count"}
        for n, v in (("Transactions", 200), ("Allowed", 180), ("Reviewed", 12), ("Blocked", 8), ("FailOpen", 1),
                     ("AuthErrors", 0), ("LabelledFraud", 10), ("FraudMissed", 2))])
    alarm = prefix + "kinesis-lag"
    cw.put_metric_alarm(AlarmName=alarm, Namespace=ns, MetricName="StreamLagMs", Dimensions=stream, Statistic="Maximum",
                        Period=60, EvaluationPeriods=1, Threshold=60000, ComparisonOperator="GreaterThanThreshold")
    cw.set_alarm_state(AlarmName=alarm, StateValue="ALARM", StateReason="test")
    aws.on_cleanup(lambda: cw.delete_alarms(AlarmNames=[alarm]))
    env = {"CW_NAMESPACE": ns, "ACTIVE_RUN_PARAM": param, "ALARM_PREFIX": prefix}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return {**env, "alarm": alarm, "day": yesterday.date().isoformat()}


def test_weekly_report_reads_cloudwatch_and_writes_s3_and_the_email(aws, report_env):
    mod = load("weekly_report")
    out = mod.handler({}, None)
    day = out["key"].rsplit("/", 1)[1][:-3]
    assert out["ok"] and sorted(aws.keys(aws.models, "reports/weekly/")) == [f"reports/weekly/{day}.json",
                                                                             f"reports/weekly/{day}.md"]
    r = json.loads(aws.body(aws.models, f"reports/weekly/{day}.json"))
    assert r["serving_run"] == "argus_prod" and r["total"]["Transactions"] == 200 and r["total"]["Blocked"] == 8
    assert r["block_rate"] == 0.04 and r["fraud_missed_rate"] == 0.2
    assert [d["day"] for d in r["daily"]] == [report_env["day"]] and r["alarms_firing"] == [report_env["alarm"]]
    mail = aws.messages(aws.queue)[-1]
    assert mail["Subject"] == f"ARGUS weekly report {day}" and "| transactions | 200 |" in mail["Message"]


# ------------------------------------------------------------------ deployed and invoked on Floci's Lambda service
def test_the_weekly_report_runs_as_a_lambda_function(aws, report_env):
    """The function packaged as Terraform packages it (one file, handler <module>.handler, python3.13), created and
    invoked on the emulator: it runs in the AWS Lambda runtime image and reaches S3 / CloudWatch / SSM / SNS."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.write(LAMBDA / "weekly_report.py", "weekly_report.py")
    lam, name = aws.client("lambda"), aws.name("argus-test-weekly")
    env = {"CW_NAMESPACE": report_env["CW_NAMESPACE"], "MODEL_BUCKET": aws.models, "ALERTS_TOPIC": "",
           "ACTIVE_RUN_PARAM": report_env["ACTIVE_RUN_PARAM"], "ALARM_PREFIX": report_env["ALARM_PREFIX"]}
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="weekly_report.handler", Timeout=120,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()},
                        Environment={"Variables": env})
    aws.on_cleanup(lambda: lam.delete_function(FunctionName=name))
    lam.get_waiter("function_active_v2").wait(FunctionName=name)
    import boto3
    from botocore.config import Config
    slow = boto3.client("lambda", region_name="ap-south-1", endpoint_url=aws.url,       # a cold start pulls the image
                        config=Config(read_timeout=300, retries={"max_attempts": 0}))
    resp = slow.invoke(FunctionName=name, Payload=b"{}")
    payload = json.loads(resp["Payload"].read())
    assert "FunctionError" not in resp, payload
    assert payload["ok"] and payload["key"] in aws.keys(aws.models, "reports/weekly/")
    assert json.loads(aws.body(aws.models, payload["key"][:-3] + ".json"))["total"]["Transactions"] == 200
