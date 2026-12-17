"""/api/v1/training-vm on AWS (Plan D flow F4): the console invokes the retrain Lambda, never Hyperstack itself.

AWS is Floci (CLAUDE.md): a real python3.13 Lambda runs in a Floci container and answers the way the retrain Lambda
(deploy/terraform/lambda/retrain.py) does - status / start / stop, {"ok": false, "error": ...} for a refusal, and an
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


def test_a_refusal_from_the_lambda_is_an_error_and_nothing_is_logged(console):
    client, c = console
    r = client.post("/api/v1/training-vm/start", json={"profile": "prod", "run_name": "busy-run"})
    assert r.status_code == 500 and r.json()["message"] == "one training VM at a time"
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
    assert client.post("/api/v1/training-vm/start", json={"profile": "huge", "run_name": "ok-run"}).status_code == 400
    assert client.post("/api/v1/training-vm/start", json={"profile": "prod", "run_name": "Bad Name"}).status_code == 400
    assert client.post("/api/v1/training-vm/bad id!/stop").status_code in (400, 404)
