"""/api/v1/data/database: the dataset's database (RDS argus_data, loaded by the dataset Lambda).

AWS console: the report comes live from the dataset Lambda and an ingest is started through it (asynchronously). AWS
is Floci (CLAUDE.md): a real python3.13 Lambda runs in a Floci container and answers the way the dataset Lambda
(deploy/terraform/modules/functions/src/dataset.py) does. A PC: the last reports ops.py / rehearse.py dataset kept, and no ingest
through the API (it runs as an Operations action there)."""
from __future__ import annotations

import io
import json
import time
import zipfile

import pytest

from app.core.auth import required_roles

from .conftest import floci_client

HANDLER = '''
import os
def handler(event, _context):
    if event.get("action") == "report":
        status = "running" if os.environ.get("RUNNING") == "1" else "ok"
        return {"ok": True, "loaded": True, "dataset_id": "argus-test", "version": "1.0.0", "database": "argus_data",
                "tables": [{"table": "customers", "expected": 3, "rows": 3}],
                "checks": [{"check_name": "money_mismatch", "violations": 0}], "balance": [],
                "runs": [{"run_id": 1, "status": status, "mode": "load", "version": "1.0.0"}]}
    return {"ok": True, "sent": event}
'''


def _deploy(floci, running: bool) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("dataset.py", HANDLER)
    lam, name = floci_client("lambda"), floci.name("argus-test-dataset")
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="dataset.handler", Timeout=60,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()},
                        Environment={"Variables": {"RUNNING": "1" if running else "0"}})
    for _ in range(60):
        if lam.get_function_configuration(FunctionName=name).get("State", "Active") == "Active":
            break
        time.sleep(1)
    return name


@pytest.fixture
def dataset_lambda(floci, request):
    """The dataset Lambda's stand-in, deployed on Floci for one test and deleted afterwards."""
    name = _deploy(floci, getattr(request, "param", False))
    yield name
    floci_client("lambda").delete_function(FunctionName=name)


@pytest.fixture
def console(client, container, dataset_lambda):
    container.settings.deployment = "aws"
    container.settings.dataset_function = dataset_lambda
    return client, container


def test_the_console_reads_the_database_report_live(console):
    client, _ = console
    body = client.get("/api/v1/data/database").json()
    assert body["mode"] == "aws" and body["can_ingest"] is True
    rep = body["reports"][0]
    assert rep["target"] == "aws" and rep["ok"] is True and rep["tables"][0] == {"table": "customers", "expected": 3,
                                                                               "rows": 3}


def test_a_re_ingest_is_started_and_logged_with_who_and_why(console):
    client, c = console
    r = client.post("/api/v1/data/database/ingest", json={"force": True, "reason": "new dataset version"})
    assert r.status_code == 200 and r.json() == {"started": True, "force": True}
    change = c.changes.recent(1, "dataset")[0]
    assert change["summary"] == "re-ingest (reload every table) of the dataset started"
    assert change["details"]["force"] is True and change["reason"] == "new dataset version"


@pytest.mark.parametrize("dataset_lambda", [True], indirect=True)
def test_no_second_ingest_while_one_runs(console):
    client, c = console
    r = client.post("/api/v1/data/database/ingest", json={"force": False})
    assert r.status_code == 500 and "an ingest is running" in r.json()["message"]
    assert c.changes.recent(5, "dataset") == []


def test_a_missing_function_is_an_upstream_error(client, container, floci):
    container.settings.deployment = "aws"
    container.settings.dataset_function = floci.name("argus-test-absent")
    r = client.get("/api/v1/data/database")
    assert r.status_code == 502 and r.json()["message"].startswith("dataset Lambda:")


def test_a_pc_shows_the_last_reports_and_never_ingests_through_the_api(client, container, tree):
    body = client.get("/api/v1/data/database").json()
    assert body == {"mode": "local", "can_ingest": False, "reports": []}
    folder = tree["outputs"] / "_dataset"
    folder.mkdir()
    for target in ("floci", "aws"):
        (folder / f"{target}.json").write_text(json.dumps({"ok": True, "target": target, "tables": []}))
    assert [r["target"] for r in client.get("/api/v1/data/database").json()["reports"]] == ["aws", "floci"]
    assert "_dataset" not in client.get("/api/v1/runs").text   # a service folder, never a run
    r = client.post("/api/v1/data/database/ingest", json={"force": True})
    assert r.status_code == 409 and "Operations" in r.json()["message"]
    assert container.changes.recent(5, "dataset") == []


def test_only_mlops_may_start_an_ingest():
    assert required_roles("POST", "/api/v1/data/database/ingest") == ("mlops",)
    assert required_roles("GET", "/api/v1/data/database") is None
