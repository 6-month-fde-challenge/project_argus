"""Activating a run on AWS (Plan D flow F6): the GPU host's run is recorded in SSM, and a run the host does not have
yet is installed from S3 - only a candidate, judged from its synced report.

AWS is Floci (CLAUDE.md): the real set_active_run writes the SSM parameter, and SendCommand reaches a real EC2
instance that Floci runs as a container (the GPU host's stand-in). The Fraud Model API and the serving mode are not AWS:
they stay test doubles."""
from __future__ import annotations

import json
import time

import pytest

from app.core.errors import UpstreamError
from app.features.scoring import router as scoring_router
from app.infra import aws_serving

from .conftest import floci_client

APPROVAL = {"requested_by": "test-requester", "approved_by": "test-approver", "reason": "roll out the new run"}


def candidate(outputs, name):
    d = outputs / name
    for f in ("pilot/selected.json", "xgboost/model.json", "calibration/xgboost.json"):
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_text("{}")
    (d / "gate" / "decision.json").parent.mkdir(parents=True, exist_ok=True)
    (d / "gate" / "decision.json").write_text(json.dumps({"decision": "HYBRID"}))
    (d / "report.json").write_text(json.dumps({"config": {}, "stages": {"acceptance": {"status": "ok", "verdict": "GO"}}}))


@pytest.fixture(scope="module")
def gpu_host():
    """One EC2 instance on Floci for the module (it takes ~30 s to start), terminated afterwards."""
    ec2 = floci_client("ec2")
    image = next(i["ImageId"] for i in ec2.describe_images(Owners=["amazon"])["Images"]
                 if i.get("Name", "").startswith("al2023") and i.get("Architecture", "x86_64") == "x86_64")
    iid = ec2.run_instances(ImageId=image, InstanceType="t3.micro", MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
    try:
        for _ in range(90):
            if ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]["State"]["Name"] == "running":
                break
            time.sleep(2)
        else:
            pytest.fail(f"Floci EC2 instance {iid} did not reach running")
        yield iid
    finally:
        ec2.terminate_instances(InstanceIds=[iid])


def parameter(name: str) -> str | None:
    ssm = floci_client("ssm")
    try:
        return ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return None


def invocation(command_id: str, instance: str) -> dict:
    """The command as the instance ran it (it does not have the real refresh script: only the delivery is checked)."""
    ssm = floci_client("ssm")
    for _ in range(30):
        try:
            inv = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance)
            if inv["Status"] not in ("Pending", "InProgress", "Delayed"):
                return inv
        except ssm.exceptions.InvocationDoesNotExist:
            pass
        time.sleep(1)
    pytest.fail(f"command {command_id} never finished on {instance}")


@pytest.fixture
def aws(client, container, tree, monkeypatch, floci, gpu_host):
    name = f"/{floci.name()}/active-run"
    container.settings.deployment = "aws"
    container.settings.active_run_param = name
    container.settings.gpu_instance_id = gpu_host
    api = {"status": 200}

    async def mode(_c):
        return {"production": True, "active_run": "old_run"}

    async def admin_call(method, path, *a, **k):
        return api["status"], ({"active_run": path.split("/")[1]} if api["status"] == 200 else {"error": "NOT_FOUND"})

    monkeypatch.setattr(scoring_router, "serving_mode", mode)
    monkeypatch.setattr(container.scoring, "admin_call", admin_call)
    yield client, tree["outputs"], name, api
    try:
        floci_client("ssm").delete_parameter(Name=name)
    except Exception:  # noqa: BLE001 - the test never created it
        pass


# ------------------------------------------------------------------ set_active_run itself
def test_set_active_run_records_and_overwrites_the_parameter(floci, container):
    s = container.settings
    s.active_run_param, s.gpu_instance_id = f"/{floci.name()}/active-run", ""
    try:
        assert aws_serving.set_active_run(s, "run_a", refresh_now=True) == {
            "parameter": s.active_run_param, "run": "run_a", "refresh_command": None}  # no host: recorded only
        aws_serving.set_active_run(s, "run_b", refresh_now=False)
        p = floci_client("ssm").get_parameter(Name=s.active_run_param)["Parameter"]
        assert (p["Value"], p["Version"], p["Type"]) == ("run_b", 2, "String")
    finally:
        floci_client("ssm").delete_parameter(Name=s.active_run_param)


def test_set_active_run_sends_the_refresh_to_the_gpu_host(floci, container, gpu_host):
    s = container.settings
    s.active_run_param, s.gpu_instance_id = f"/{floci.name()}/active-run", gpu_host
    try:
        out = aws_serving.set_active_run(s, "run_c", refresh_now=True)
        inv = invocation(out["refresh_command"], gpu_host)
        cmd = floci_client("ssm").list_commands(CommandId=out["refresh_command"])["Commands"][0]
        assert cmd["DocumentName"] == "AWS-RunShellScript" and cmd["Parameters"]["commands"] == [aws_serving.REFRESH]
        assert cmd["Comment"] == "ARGUS: serve run_c" and inv["InstanceId"] == gpu_host
    finally:
        floci_client("ssm").delete_parameter(Name=s.active_run_param)


def test_an_unreachable_ssm_is_an_upstream_error(floci, container, monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")   # nothing listens: botocore connection error
    s = container.settings
    s.active_run_param, s.gpu_instance_id = "/argus-test/unreachable", ""
    with pytest.raises(UpstreamError, match="could not record the GPU host's run in SSM"):
        aws_serving.set_active_run(s, "run_d", refresh_now=False)


# ------------------------------------------------------------------ the console's activate, end to end on Floci
def test_a_run_already_on_the_host_switches_now_and_is_kept_after_restarts(aws):
    client, _, name, _ = aws
    r = client.post("/api/v1/scoring/models/new_run/activate", json={"approval": APPROVAL})
    assert r.status_code == 200 and r.json()["gpu_host"] == {"parameter": name, "run": "new_run", "refresh_command": None}
    assert parameter(name) == "new_run"          # recorded only (no SendCommand): the API already serves it


def test_a_candidate_the_host_lacks_is_installed_and_anything_else_refused(aws, gpu_host):
    client, outputs, name, api = aws
    api["status"] = 404
    candidate(outputs, "fresh")
    r = client.post("/api/v1/scoring/models/fresh/activate", json={"approval": APPROVAL})
    assert r.status_code == 202 and r.json()["status"] == "installing"
    assert parameter(name) == "fresh"
    assert invocation(r.json()["refresh_command"], gpu_host)["InstanceId"] == gpu_host   # reached the host
    r = client.post("/api/v1/scoring/models/sample_run/activate", json={"approval": APPROVAL})
    assert r.status_code == 409 and "only a candidate" in r.text   # unverified: never recorded for the host
    assert parameter(name) == "fresh"


def test_production_still_needs_two_people_on_aws(aws):
    client, _, name, _ = aws
    assert client.post("/api/v1/scoring/models/new_run/activate").status_code == 428
    assert parameter(name) is None


def test_locally_nothing_is_recorded(aws, container):
    client, _, name, _ = aws
    container.settings.deployment = "local"
    assert client.post("/api/v1/scoring/models/new_run/activate", json={"approval": APPROVAL}).status_code == 200
    assert parameter(name) is None
