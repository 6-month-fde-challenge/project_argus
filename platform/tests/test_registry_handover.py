"""/api/v1/registry/handovers: a hand-over the registrar has not registered (MLOPS-04), and "Register again" from the
AWS console instead of `python deploy/ops.py register <run>` on a laptop.

AWS is Floci (CLAUDE.md): the model bucket is a real Floci bucket and the registrar is a real python3.13 Lambda on Floci
(a stand-in: the real one copies and registers, which the rehearsal checks end to end)."""
from __future__ import annotations

import io
import time
import zipfile

import pytest

from .conftest import floci_client

HANDLER = '''
def handler(event, _context):
    return {"results": [{"ok": True, "run": event.get("run")}]}
'''


@pytest.fixture
def bucket(floci):
    s3, name = floci_client("s3"), floci.name("argus-test-models")
    s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    put = lambda key: s3.put_object(Bucket=name, Key=key, Body=b"{}")  # noqa: E731
    for key in ("handover/rejected_run/bundle.json", "handover/rejected_run/xgboost/model.json",   # rejected: waiting
                "models/done_run/bundle.json",                                    # registered (hand-over deleted)
                "handover/nomlflow_run/bundle.json", "models/nomlflow_run/bundle.json",  # copied, MLflow failed
                "handover/training_run/live/report.json"):                                         # still training
        put(key)
    yield name
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=name):
        for o in page.get("Contents", []):
            s3.delete_object(Bucket=name, Key=o["Key"])
    s3.delete_bucket(Bucket=name)


@pytest.fixture
def registrar(floci):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("registrar.py", HANDLER)
    lam, name = floci_client("lambda"), floci.name("argus-test-registrar")
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="registrar.handler", Timeout=60,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()})
    for _ in range(60):
        if lam.get_function_configuration(FunctionName=name).get("State", "Active") == "Active":
            break
        time.sleep(1)
    yield name
    lam.delete_function(FunctionName=name)


@pytest.fixture
def console(client, container, bucket, registrar):
    s = container.settings
    s.deployment, s.model_bucket, s.registrar_function = "aws", bucket, registrar
    return client, container


def test_only_a_handover_the_registrar_has_not_registered_is_listed(console):
    client, _ = console
    body = client.get("/api/v1/registry/handovers").json()
    assert body["mode"] == "aws" and [h["run"] for h in body["handovers"]] == ["nomlflow_run", "rejected_run"]
    nomlflow, rejected = body["handovers"]
    assert rejected["files"] == 2 and not rejected["copied"]
    # Bug: copied to models/ while MLflow was down, the run was hidden here and could never get its MLflow entry
    assert nomlflow["copied"]


def test_register_again_starts_the_registrar_and_is_logged(console):
    client, c = console
    r = client.post("/api/v1/registry/handovers/rejected_run/register", json={"reason": "uploaded the fixed file"})
    assert r.status_code == 200 and r.json() == {"started": True, "run": "rejected_run"}
    change = c.changes.recent(1, "registry")[0]
    assert change["summary"] == "registration of rejected_run started again"
    assert change["reason"] == "uploaded the fixed file"


@pytest.mark.parametrize("run", ["done_run", "training_run", "never_uploaded"])
def test_nothing_is_registered_again_that_is_not_waiting(console, run):
    client, c = console
    r = client.post(f"/api/v1/registry/handovers/{run}/register", json={})
    assert r.status_code == 409 and "no hand-over" in r.json()["message"]
    assert c.changes.recent(5, "registry") == []


def test_a_missing_registrar_is_an_upstream_error(console, floci):
    client, c = console
    c.settings.registrar_function = floci.name("argus-test-absent")
    r = client.post("/api/v1/registry/handovers/rejected_run/register", json={})
    assert r.status_code == 502 and r.json()["message"].startswith("registrar Lambda:")


def test_a_pc_lists_none_and_registers_nothing(client):
    assert client.get("/api/v1/registry/handovers").json() == {"mode": "local", "handovers": []}
    assert client.post("/api/v1/registry/handovers/rejected_run/register", json={}).status_code == 409
