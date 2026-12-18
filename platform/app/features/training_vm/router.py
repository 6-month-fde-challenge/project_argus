"""/api/v1/training-vm - start, watch and stop the Hyperstack training VM from the AWS console (Plan D, flow F4).

The console never holds the Hyperstack key: it invokes the retrain Lambda (ARGUS_RETRAIN_FUNCTION), which reads the
key from Secrets Manager, creates the VM with the run's profile, and the VM uploads its bundle to the S3 hand-over
prefix and deletes itself. Only one training VM at a time. Locally (docker compose) training runs as a job instead
(/api/v1/jobs); there this API says so.
"""
from __future__ import annotations

import asyncio
import json
import re

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ...core.auth import current_identity
from ...core.container import Container, get_container
from ...core.errors import AppError, BadRequest, Conflict, UpstreamError

router = APIRouter(prefix="/training-vm", tags=["training-vm"])
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")


class StartRequest(BaseModel):
    profile: str = "prod"           # prod (prod_a100.yaml) | smoke (the test profile)
    run_name: str
    reason: str = ""


def _invoke(c: Container, payload: dict) -> dict:
    s = c.settings
    if s.deployment != "aws" or not s.retrain_function:
        raise Conflict("training runs as a local job here (Launch page); the training VM is the AWS console's")
    import boto3
    try:
        r = boto3.client("lambda", region_name=s.aws_region).invoke(
            FunctionName=s.retrain_function, InvocationType="RequestResponse", Payload=json.dumps(payload).encode())
        body = json.loads(r["Payload"].read() or b"{}")
    except Exception as e:  # noqa: BLE001 - botocore errors and timeouts alike
        raise UpstreamError(f"retrain Lambda: {e}") from e
    if r.get("FunctionError"):
        raise UpstreamError(f"retrain Lambda failed: {body.get('errorMessage') or body}")
    if body.get("ok") is False:
        raise AppError(body.get("error") or "refused")
    return body


@router.get("")
async def status(c: Container = Depends(get_container)):
    if c.settings.deployment != "aws":
        return {"available": False, "vms": []}
    return {"available": True, **await asyncio.to_thread(_invoke, c, {"action": "status"})}


@router.post("/start")
async def start(req: StartRequest, c: Container = Depends(get_container)):
    if req.profile not in ("prod", "smoke"):
        raise BadRequest("profile must be prod or smoke")
    if not RUN_RE.match(req.run_name) or req.run_name.startswith("_") or req.run_name == "mlruns":
        raise BadRequest("run_name: lowercase letters, digits, - and _ (2-63 characters)")
    who = current_identity.get()
    user = who.user if who else "local"
    body = await asyncio.to_thread(_invoke, c, {"action": "start", "profile": req.profile, "run_name": req.run_name,
                                                "requested_by": user, "approved_by": user, "reason": req.reason})
    c.changes.add("training", f"started training VM for {req.run_name} ({req.profile})",
                  {"vm": body.get("vm_name") or body.get("vm_id")}, {"requested_by": user, "reason": req.reason})
    return body


@router.post("/{vm_id}/stop")
async def stop(vm_id: str, c: Container = Depends(get_container)):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", vm_id):
        raise BadRequest("bad VM id")
    who = current_identity.get()
    body = await asyncio.to_thread(_invoke, c, {"action": "stop", "vm_id": vm_id})
    c.changes.add("training", f"stopped training VM {vm_id}", {}, {"requested_by": who.user if who else "local"})
    return body
