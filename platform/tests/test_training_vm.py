"""/api/v1/training-vm on AWS (Plan D flow F4): the console invokes the retrain Lambda, never Hyperstack itself.

AWS is Floci (CLAUDE.md): a real python3.13 Lambda runs in a Floci container and answers the way the retrain Lambda
(deploy/terraform/modules/functions/src/retrain.py) does - status / start / stop, {"ok": false, "error": ...} for a refusal, and an
unhandled exception (FunctionError) for a crash. It echoes the payload, so the tests see what the console sent."""
from __future__ import annotations

import io
import json
import time
import zipfile

import pytest

from .conftest import floci_client

HANDLER = '''
def handler(event, _context):
    action = event.get("action")
    if action == "status":
        return {"ok": True, "vms": [{"id": 7, "name": "argus-train-x"}], "sent": event}
    if action == "start":
        if event["run_name"] == "crash-run":
            raise RuntimeError("Hyperstack said no")
        if event["run_name"] == "busy-run":
            return {"ok": False, "error": "one training VM at a time"}
        return {"ok": True, "vm_name": "argus-train-" + event["run_name"], "vm_id": 42, "sent": event}
    if action == "stop":
        return {"ok": True, "deleted": event["vm_id"], "sent": event}
    return {"ok": False, "error": "unknown action"}
'''


@pytest.fixture
def retrain_lambda(floci):
    """The retrain Lambda's stand-in, deployed on Floci for one test and deleted afterwards."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("retrain.py", HANDLER)
    lam, name = floci_client("lambda"), floci.name("argus-test-retrain")
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="retrain.handler", Timeout=60,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()})
    for _ in range(60):
        if lam.get_function_configuration(FunctionName=name).get("State", "Active") == "Active":
            break
        time.sleep(1)
    yield name
    lam.delete_function(FunctionName=name)


@pytest.fixture
def console(client, container, retrain_lambda):
    container.settings.deployment = "aws"
    container.settings.retrain_function = retrain_lambda
    return client, container


def test_status_lists_the_training_vms(console):
    client, _ = console
    body = client.get("/api/v1/training-vm").json()
    assert body["available"] is True and body["vms"] == [{"id": 7, "name": "argus-train-x"}]
    assert body["sent"] == {"action": "status"}


def test_start_sends_profile_run_and_who_asked_and_logs_the_change(console):
    client, c = console
    r = client.post("/api/v1/training-vm/start", json={"profile": "smoke", "run_name": "argus-202612", "reason": "monthly"})
    assert r.status_code == 200 and r.json()["vm_name"] == "argus-train-argus-202612"
    sent = r.json()["sent"]
    assert {k: sent[k] for k in ("action", "profile", "run_name", "reason")} == {
        "action": "start", "profile": "smoke", "run_name": "argus-202612", "reason": "monthly"}
    assert c.changes.recent(1, "training")[0]["summary"] == "started training VM for argus-202612 (smoke)"


def test_stop_names_the_vm(console):
    client, c = console
    r = client.post("/api/v1/training-vm/42/stop")
    assert r.status_code == 200 and r.json()["deleted"] == "42" and r.json()["sent"]["action"] == "stop"
    assert c.changes.recent(1, "training")[0]["summary"] == "stopped training VM 42"


def test_a_refusal_from_the_lambda_is_a_conflict_and_nothing_is_logged(console):
    """Bug: a refusal (a training VM is already running) came back as 500 INTERNAL; it is the state, not a fault: 409."""
    client, c = console
    r = client.post("/api/v1/training-vm/start", json={"profile": "prod", "run_name": "busy-run"})
    assert r.status_code == 409 and r.json()["message"] == "one training VM at a time"
    assert c.changes.recent(5, "training") == []


def test_a_crashing_lambda_is_an_upstream_error(console):
    client, _ = console
    r = client.post("/api/v1/training-vm/start", json={"profile": "prod", "run_name": "crash-run"})
    assert r.status_code == 502 and "Hyperstack said no" in r.json()["message"]


def test_a_missing_function_is_an_upstream_error(client, container, floci):
    container.settings.deployment = "aws"
    container.settings.retrain_function = floci.name("argus-test-absent")
    r = client.get("/api/v1/training-vm")
    assert r.status_code == 502 and r.json()["message"].startswith("retrain Lambda:")


def test_bad_requests_never_reach_the_lambda(console):
    client, _ = console
    for profile in ("base", "prod_a100", "../x", ""):
        assert client.post("/api/v1/training-vm/start", json={"profile": profile, "run_name": "ok-run"}).status_code == 400
    assert client.post("/api/v1/training-vm/start", json={"run_name": "ok-run", "flavor": "a b"}).status_code == 400
    assert client.post("/api/v1/training-vm/start", json={"profile": "prod", "run_name": "Bad Name"}).status_code == 400
    assert client.post("/api/v1/training-vm/bad id!/stop").status_code in (400, 404)


# ---- the options an operator's machine has too: overrides (checked against the deployed profiles), machine, resume
@pytest.fixture
def deployed(console, floci, tree):
    """The models bucket with the profiles `ops.py deploy` uploads (code/configs/*.yaml), deleted afterwards."""
    client, c = console
    s3, bucket = floci_client("s3"), floci.name("argus-test-models")
    s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    for f in tree["configs"].glob("*.yaml"):
        s3.put_object(Bucket=bucket, Key=f"code/configs/{f.name}", Body=f.read_bytes())
    c.settings.model_bucket = bucket
    yield client, c, s3, bucket
    for o in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=o["Key"])
    s3.delete_bucket(Bucket=bucket)


def test_start_sends_checked_overrides_the_machine_and_resume(deployed):
    client, c, _, _ = deployed
    r = client.post("/api/v1/training-vm/start", json={
        "profile": "smoke", "run_name": "argus-202612", "overrides": [" pilot.lr=1e-4 ", "", "seed=7"],
        "flavor": "n3-A100x2", "resume": True})
    assert r.status_code == 200, r.text
    sent = r.json()["sent"]
    assert sent["overrides"] == ["pilot.lr=1e-4", "seed=7"] and sent["flavor"] == "n3-A100x2" and sent["resume"] is True
    assert c.changes.recent(1, "training")[0]["summary"] == "resumed training VM for argus-202612 (smoke)"


@pytest.mark.parametrize("override", ["pilto.lr=1", "pilot.lrr=1", "pilot={}", "gate.mode=llm", "no-equals"])
def test_an_unknown_or_bad_setting_is_refused_before_the_lambda(deployed, override):
    client, c, _, _ = deployed
    r = client.post("/api/v1/training-vm/start", json={"profile": "smoke", "run_name": "argus-x", "overrides": [override]})
    assert r.status_code == 400 and c.changes.recent(5, "training") == []


def test_overrides_need_the_deployed_profiles(deployed):
    client, c, s3, bucket = deployed
    for o in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=o["Key"])
    r = client.post("/api/v1/training-vm/start", json={"profile": "smoke", "run_name": "argus-x", "overrides": ["seed=1"]})
    assert r.status_code == 400 and "ops.py deploy" in r.json()["message"]
    r = client.post("/api/v1/training-vm/start", json={"profile": "smoke", "run_name": "argus-x"})   # none: no check
    assert r.status_code == 200 and r.json()["sent"]["overrides"] == []


def test_the_console_invokes_the_retrain_lambda_once_and_waits_longer_than_it_runs(console, monkeypatch):
    """Bug: the default botocore client (60 s read timeout, then retries) would invoke "start" again while a slow
    Hyperstack API still created the first VM: a second A100, or a false "already running". One attempt, and a read
    timeout longer than the Lambda's own timeout (Terraform)."""
    import re
    from pathlib import Path

    import boto3

    from app.features.training_vm import router
    client, _ = console
    seen = []
    real = boto3.client

    def spy(service, *a, **k):
        if service == "lambda":
            seen.append(k.get("config"))
        return real(service, *a, **k)
    monkeypatch.setattr(boto3, "client", spy)
    assert client.get("/api/v1/training-vm").status_code == 200
    cfg = seen[-1]
    assert cfg is not None and cfg.retries["total_max_attempts"] == 1
    tf = next(p for p in (Path("/deploy"), Path(__file__).resolve().parents[2] / "deploy") if p.is_dir())
    lam = (tf / "terraform" / "modules" / "functions" / "main.tf").read_text(encoding="utf-8")
    lambda_timeout = int(re.search(r'handler = "retrain\.handler", timeout = (\d+)', lam).group(1))
    assert cfg.read_timeout == router.RETRAIN_READ_TIMEOUT_S > lambda_timeout
