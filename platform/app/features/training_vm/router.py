"""/api/v1/training-vm - start, watch and stop the Hyperstack training VM from the AWS console (Plan D, flow F4).

The console never holds the Hyperstack key: it invokes the retrain Lambda (ARGUS_RETRAIN_FUNCTION), which reads the
key from Secrets Manager, creates the VM with the run's profile, and the VM uploads its bundle to the S3 hand-over
prefix; the retrain Lambda's reaper then deletes it. Only one training VM at a time. Locally (docker compose) training runs as a job instead
(/api/v1/jobs), or on Hyperstack through Operations (hs.py pipeline); there this API says so.

A start takes the same options as hs.py pipeline on an operator's machine: any profile of the deployed code, single
setting overrides (key=value; every key must be a setting of that profile: checked here against the profiles
`ops.py deploy` uploaded to s3://<models>/code/configs/, before any VM bills), the machine size (one of the Terraform
variable hyperstack.flavors) and resume (continue a failed run from its first unfinished stage).
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ...core.auth import current_identity
from ...core.container import Container, get_container
from ...core.errors import BadRequest, Conflict, UpstreamError
from ...infra.profiles_repo import ProfileRepository

router = APIRouter(prefix="/training-vm", tags=["training-vm"])
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
FLAVOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,62}$")
CONFIGS = "code/configs/"


class StartRequest(BaseModel):
    profile: str = "prod"           # prod (prod_a100.yaml) | smoke (the test profile) | another deployed profile
    run_name: str
    reason: str = ""
    overrides: list[str] = []       # key=value, this run only
    flavor: str = ""                # empty: the default machine (Terraform hyperstack.flavor)
    resume: bool = False            # continue handover/<run>/partial.tar


def _check_overrides(c: Container, profile: str, overrides: list[str]) -> list[str]:
    """The deployed profiles (s3://<models>/code/configs/) -> the same check as Operations on an operator's machine."""
    import boto3
    s3 = boto3.client("s3", region_name=c.settings.aws_region)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            listed = s3.list_objects_v2(Bucket=c.settings.model_bucket, Prefix=CONFIGS).get("Contents", [])
            for o in listed:
                name = o["Key"][len(CONFIGS):]
                if name.endswith(".yaml") and "/" not in name:
                    s3.download_file(c.settings.model_bucket, o["Key"], str(Path(tmp) / name))
        except Exception as e:  # noqa: BLE001
            raise UpstreamError(f"reading the deployed profiles: {e}") from e
        if not any(Path(tmp).glob("*.yaml")):
            raise BadRequest("the deployed code has no profiles in S3 yet: run python deploy/ops.py deploy")
        return ProfileRepository(Path(tmp)).check_run_overrides(profile, overrides)


RETRAIN_READ_TIMEOUT_S = 130   # the retrain Lambda's timeout is 120 s (deploy/terraform/modules/functions)


def _invoke(c: Container, payload: dict) -> dict:
    s = c.settings
    if s.deployment != "aws" or not s.retrain_function:
        raise Conflict("training runs as a local job here (Launch page); the training VM is the AWS console's")
    import boto3
    from botocore.config import Config
    # one attempt and a read timeout longer than the Lambda's own (120 s): botocore's default (60 s, then retries)
    # would invoke "start" again while the first call still creates a VM - a second A100, or a false refusal
    client = boto3.client("lambda", region_name=s.aws_region,
                          config=Config(read_timeout=RETRAIN_READ_TIMEOUT_S, retries={"total_max_attempts": 1}))
    try:
        r = client.invoke(
            FunctionName=s.retrain_function, InvocationType="RequestResponse", Payload=json.dumps(payload).encode())
        body = json.loads(r["Payload"].read() or b"{}")
    except Exception as e:  # noqa: BLE001 - botocore errors and timeouts alike
        raise UpstreamError(f"retrain Lambda: {e}") from e
    if r.get("FunctionError"):
        raise UpstreamError(f"retrain Lambda failed: {body.get('errorMessage') or body}")
    if body.get("ok") is False:   # a refusal (one VM at a time, no code yet): the request conflicts with the state
        raise Conflict(body.get("error") or "refused")
    return body


@router.get("")
async def status(c: Container = Depends(get_container)):
    if c.settings.deployment != "aws":
        return {"available": False, "vms": []}
    return {"available": True, **await asyncio.to_thread(_invoke, c, {"action": "status"})}


@router.post("/start")
async def start(req: StartRequest, c: Container = Depends(get_container)):
    if not PROFILE_RE.match(req.profile) or req.profile in ("base", "prod_a100"):
        raise BadRequest("profile: prod, smoke or another deployed profile")
    if not RUN_RE.match(req.run_name) or req.run_name.startswith("_") or req.run_name == "mlruns":
        raise BadRequest("run_name: lowercase letters, digits, - and _ (2-63 characters)")
    if req.flavor and not FLAVOR_RE.match(req.flavor):
        raise BadRequest("flavor: a Hyperstack flavor name, e.g. n3-A100x2")
    if len(req.overrides) > 40:
        raise BadRequest("overrides: at most 40")
    if c.settings.deployment != "aws" or not c.settings.retrain_function:
        _invoke(c, {})   # the same refusal as every other call here
    overrides = (await asyncio.to_thread(_check_overrides, c, req.profile, req.overrides)) if any(
        o.strip() for o in req.overrides) else []
    who = current_identity.get()
    user = who.user if who else "local"
    body = await asyncio.to_thread(_invoke, c, {
        "action": "start", "profile": req.profile, "run_name": req.run_name, "requested_by": user, "approved_by": user,
        "reason": req.reason, "overrides": overrides, "flavor": req.flavor, "resume": req.resume})
    c.changes.add("training", f"{'resumed' if req.resume else 'started'} training VM for {req.run_name} ({req.profile})",
                  {"vm": body.get("vm_name") or body.get("vm_id"), "flavor": body.get("flavor"),
                   "overrides": overrides}, {"requested_by": user, "reason": req.reason})
    return body


@router.post("/{vm_id}/stop")
async def stop(vm_id: str, c: Container = Depends(get_container)):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vm_id):
        raise BadRequest("bad VM id")
    who = current_identity.get()
    body = await asyncio.to_thread(_invoke, c, {"action": "stop", "vm_id": vm_id})
    c.changes.add("training", f"stopped training VM {vm_id}", {}, {"requested_by": who.user if who else "local"})
    return body
