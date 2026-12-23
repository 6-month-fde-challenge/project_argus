"""/api/v1/registry - MLflow tracking + model registry, shaped for the UI (MLflow's own UI is also embedded)."""
from __future__ import annotations

import asyncio
import json
import re

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel

from ...core.auth import current_identity
from ...core.container import Container, get_container
from ...core.errors import BadRequest, Conflict, UpstreamError
from ...core.governance import Approval
from ..scoring.router import activate_run

router = APIRouter(prefix="/registry", tags=["registry"])
EXPERIMENT = "argus-ladder"
RUN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,62}")
KEY_METRICS = ("calibrate.teacher.test_half.pr_auc", "calibrate.xgboost.test_half.pr_auc",
               "calibrate.scorer_student_fp8.test_half.pr_auc", "quantize.explainer_awq.awq_size_mb",
               "quantize.scorer_fp8.fp8.size_mb", "gate.uplift")


def _tags(entity: dict) -> dict:
    return {t["key"]: t["value"] for t in entity.get("tags", []) or []}


@router.get("/info")
def info(c: Container = Depends(get_container)):
    return {"mlflow_url": c.settings.mlflow_public_url, "experiment": EXPERIMENT}


@router.get("/models")
async def models(c: Container = Depends(get_container)):
    out = []
    for m in await c.mlflow.registered_models():
        versions = await c.mlflow.model_versions(m["name"])
        out.append({"name": m["name"], "created": m.get("creation_timestamp"), "updated": m.get("last_updated_timestamp"),
                    "versions": sorted(({"version": v["version"], "run_id": v.get("run_id"), "source": v.get("source"),
                                         "status": _tags(v).get("status", v.get("status")),
                                         "run": _tags(v).get("run"), "promotion": _tags(v).get("promotion"),
                                         "aliases": sorted(set(v.get("aliases") or []) | {
                                             a["alias"] for a in m.get("aliases") or [] if a.get("version") == v["version"]}),
                                         "created": v.get("creation_timestamp")} for v in versions),
                                       key=lambda v: -int(v["version"]))})
    return out


@router.post("/models/{name}/versions/{version}/promote")
async def promote(name: str, version: str, approval: Approval | None = Body(None, embed=True),
                  c: Container = Depends(get_container)):
    """Approve a registered version for production (MLflow's "production" alias), as the Architecture document's flow
    has it (5.2: a registry change promotes). It goes through the one activation path: in production two signed-in
    people (the Approvals page), only a `candidate` run, the Fraud Model API and on AWS the GPU host; the alias moves
    when the run is live. The run is the version's `run` tag (the registrar's), else its MLflow run's name."""
    v = await c.mlflow.model_version(name, version)
    run = _tags(v).get("run") or (await c.mlflow.run_name(v["run_id"]) if v.get("run_id") else None)
    if not run or not RUN_RE.fullmatch(run):
        raise BadRequest(f"{name} version {version} names no run (tag 'run'): it cannot be promoted")
    return await activate_run(c, run, approval, f"promoting {name} version {version} ({run}) to production",
                              version=version, model=name)


# ---------------------------------------------------------------- hand-overs the registrar has not registered
def _on_aws(c: Container) -> bool:
    return c.settings.deployment == "aws" and bool(c.settings.registrar_function and c.settings.model_bucket)


def _pending_handovers(c: Container) -> list[dict]:
    """handover/<run>/ folders with a bundle.json: the registrar deletes a hand-over once the run is copied AND in
    MLflow, so one still here was rejected (a file that does not match its sha256; the SNS topic said why), never
    processed, or copied to models/ while MLflow refused or was unreachable (`copied`: only the MLflow entry is
    missing). Runs still training only have live/."""
    import boto3
    s3, bucket = boto3.client("s3", region_name=c.settings.aws_region), c.settings.model_bucket
    try:
        runs = [p["Prefix"].split("/")[1] for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix="handover/", Delimiter="/") for p in page.get("CommonPrefixes", [])]
        out = []
        for run in runs:
            keys = [o for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"handover/{run}/")
                    for o in page.get("Contents", []) if "/live/" not in o["Key"]]
            if not any(o["Key"] == f"handover/{run}/bundle.json" for o in keys):
                continue
            copied = bool(s3.list_objects_v2(Bucket=bucket, Prefix=f"models/{run}/bundle.json").get("KeyCount"))
            out.append({"run": run, "files": len(keys), "bytes": sum(o["Size"] for o in keys), "copied": copied,
                        "uploaded": max(o["LastModified"] for o in keys).isoformat(timespec="seconds")})
        return out
    except Exception as e:  # noqa: BLE001 - botocore errors alike
        raise UpstreamError(f"model bucket: {e}") from e


class RegisterRequest(BaseModel):
    reason: str = ""


@router.get("/handovers")
async def handovers(c: Container = Depends(get_container)):
    """AWS console: hand-overs waiting for the registrar (MLOPS-04). A PC has none (no registrar there)."""
    if not _on_aws(c):
        return {"mode": "local", "handovers": []}
    return {"mode": "aws", "handovers": await asyncio.to_thread(_pending_handovers, c)}


@router.post("/handovers/{run}/register")
async def register_again(run: str, req: RegisterRequest | None = None, c: Container = Depends(get_container)):
    """Run the registrar again on a hand-over (the same Lambda the upload triggers; ops.py register on the command
    line). It verifies every file's sha256 again before anything is copied; it registers, never serves."""
    if not _on_aws(c):
        raise Conflict("hand-overs are registered on AWS only (python deploy/ops.py register <run> there)")
    if not RUN_RE.fullmatch(run):
        raise BadRequest(f"'{run}' is not a run name")
    if not any(h["run"] == run for h in await asyncio.to_thread(_pending_handovers, c)):
        raise Conflict(f"no hand-over of {run} is waiting (registered already, or never uploaded)")

    def invoke():
        import boto3
        try:   # asynchronous: copying a production bundle takes longer than a request through the load balancer may
            boto3.client("lambda", region_name=c.settings.aws_region).invoke(
                FunctionName=c.settings.registrar_function, InvocationType="Event", Payload=json.dumps({"run": run}).encode())
        except Exception as e:  # noqa: BLE001
            raise UpstreamError(f"registrar Lambda: {e}") from e
    await asyncio.to_thread(invoke)
    who = current_identity.get()
    c.changes.add("registry", f"registration of {run} started again", {"function": c.settings.registrar_function},
                  {"requested_by": who.user if who else "local", "reason": (req.reason if req else "")})
    return {"started": True, "run": run}


@router.get("/runs")
async def runs(c: Container = Depends(get_container)):
    exp = await c.mlflow.experiment(EXPERIMENT)
    if exp is None:
        return []
    out = []
    for r in await c.mlflow.runs(exp["experiment_id"]):
        info, data = r["info"], r.get("data", {})
        metrics = {m["key"]: m["value"] for m in data.get("metrics", [])}
        out.append({"run_id": info["run_id"], "run_name": info.get("run_name"), "status": info.get("status"),
                    "start_time": info.get("start_time"), "end_time": info.get("end_time"), "tags": _tags(data),
                    "key_metrics": {k: metrics[k] for k in KEY_METRICS if k in metrics}, "metric_count": len(metrics)})
    return out
