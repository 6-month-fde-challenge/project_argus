"""/api/v1/scoring - the Fraud Model API through the platform (tokens stay server-side).

Responses keep the scoring API's own status codes and bodies (e.g. 400 INVALID_REQUEST with the field), so the
UI shows exactly what the Payment API would see.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse

from ...core.container import Container, get_container
from ...core.errors import BadRequest, Conflict
from ...infra import aws_serving, run_status
from ...core.governance import Approval, check_approval, serving_mode
from .samples import sample_requests

router = APIRouter(prefix="/scoring", tags=["scoring"])
LISTS = {"blocked_devices", "allowlisted_customers"}
REGISTERED_MODEL = "argus-fraud"   # what the registrar Lambda versions every handed-over run under (MLflow on AWS)


def _relay(result: tuple[int, object]) -> JSONResponse:
    status, body = result
    return JSONResponse(status_code=status, content=body)


@router.post("/score")
async def score(body: dict = Body(...), c: Container = Depends(get_container)):
    return _relay(await c.scoring.score(body))


@router.get("/health")
async def health(c: Container = Depends(get_container)):
    return _relay(await c.scoring.health())


@router.get("/samples")
def samples(c: Container = Depends(get_container)):
    """Ready-made CRD 10.2 requests: the CRD worked example plus real validation transactions."""
    return sample_requests(c.settings.data_dir)


@router.get("/drift")
async def drift(c: Container = Depends(get_container)):
    """The latest daily drift check (MLOPS-02): PSI per feature and on the score; above 0.2 is significant."""
    return _relay(await c.scoring.admin_call("GET", "drift"))


@router.get("/models")
async def models(c: Container = Depends(get_container)):
    return _relay(await c.scoring.admin_call("GET", "models"))


@router.post("/models/{run}/activate")
async def activate(run: str, approval: Approval | None = Body(None, embed=True), c: Container = Depends(get_container)):
    """Switch the live model. In production: two named people and a reason (it changes what live traffic meets); the
    API itself serves candidate runs only there (409 NOT_SERVABLE otherwise, with the reason)."""
    return await activate_run(c, run, approval)


async def activate_run(c: Container, run: str, approval: Approval | None, what: str = "",
                       version: str | None = None, model: str = REGISTERED_MODEL) -> JSONResponse:
    """The one way a run goes live, from the Scoring page (activate) and the Registry page (promote an MLflow
    version): the approval, the candidate rule, the Fraud Model API, on AWS the GPU host (SSM + refresh); then the
    registry's "production" alias marks the version that now serves (MLOPS-06/07, Architecture 5.2)."""
    response = await _activate(c, run, approval, what or f"activating {run}")
    if response.status_code in (200, 202):
        note = await mark_production(c, run, version, model)
        if note:
            body = json.loads(response.body)
            response = JSONResponse(status_code=response.status_code,
                                    content={**body, "registry": note} if isinstance(body, dict) else body)
    return response


async def mark_production(c: Container, run: str, version: str | None = None, model: str = REGISTERED_MODEL) -> str:
    """MLflow alias "production" -> the run's version (the given one, else its newest). Best effort: the switch has
    already happened; a registry that cannot be reached is reported, never a failed activation."""
    from ...core.errors import AppError
    try:
        if version is None:
            mine = [v for v in await c.mlflow.model_versions(model)
                    if {t["key"]: t["value"] for t in v.get("tags", []) or []}.get("run") == run]
            if not mine:   # on a PC runs are not handed over (no registrar): nothing to mark, nothing to say
                return (f"no {model} version for {run} in MLflow: production alias not moved"
                        if aws_serving.enabled(c.settings) else "")
            version = max(mine, key=lambda v: int(v["version"]))["version"]
        await c.mlflow.set_alias(model, "production", version)
        return f"MLflow: {model} version {version} is now 'production'"
    except AppError as e:
        return f"MLflow not updated ({e}); the run is live all the same" if aws_serving.enabled(c.settings) else ""


async def _activate(c: Container, run: str, approval: Approval | None, what: str) -> JSONResponse:
    mode = await serving_mode(c)
    who = check_approval(approval, mode["production"], what)
    if aws_serving.enabled(c.settings):
        # AWS faces live payments: only a candidate, judged from its synced report, whatever setup the API answering
        # runs (the GPU host's is production; an API it does not know yet is never asked to decide this)
        if why := run_status.activation_refusal(c.settings.outputs_dir / run, False):
            raise Conflict(f"run '{run}' cannot go live: {why}")
    status, body = await c.scoring.admin_call("POST", f"models/{run}/activate")
    if aws_serving.enabled(c.settings) and status in (200, 404):
        # AWS (flow F6): the GPU host keeps serving this run after a restart; a run it does not have yet (404) is
        # installed from S3 now (the candidate rule above)
        recorded = await asyncio.to_thread(aws_serving.set_active_run, c.settings, run, status == 404)
        if status == 404:
            c.changes.add("activation", f"{run} is being installed on the GPU host", {"previous": mode.get("active_run"),
                          **recorded}, who)
            return JSONResponse(status_code=202, content={
                "status": "installing", "run": run, **recorded,
                "message": f"the GPU host downloads {run} from S3 and restarts scoring with it (a few minutes; payments "
                           "are decided by fail-open while it restarts)"})
        body = {**body, "gpu_host": recorded} if isinstance(body, dict) else body
    if status == 200:
        c.changes.add("activation", f"activated {run} on the Fraud Model API", {"previous": mode.get("active_run")}, who)
    return _relay((status, body))


@router.get("/admin/thresholds")
async def get_thresholds(c: Container = Depends(get_container)):
    return _relay(await c.scoring.admin_call("GET", "thresholds"))


def _signed_in(c: Container) -> bool:
    return c.settings.auth == "alb-cognito"


@router.post("/admin/thresholds")
async def set_thresholds(body: dict = Body(...), c: Container = Depends(get_container)):
    """FR-RE-03/04: two people. Without a login both names come in the body (the scoring API checks they differ);
    with a login they are the two signed-in users (the change waits for the approver, core/access.py)."""
    if _signed_in(c):
        who = check_approval(Approval(reason=str(body.get("reason") or "")), True, "changing the decision thresholds")
        body = {**body, "requested_by": who["requested_by"], "approved_by": who["approved_by"], "reason": who["reason"]}
    return _relay(await c.scoring.admin_call("POST", "thresholds", body))


def _list_change(c: Container, name: str, body: dict, verb: str) -> dict:
    """With a login, a hard-rule / allow-list change is approved by the product owner and carries both names."""
    if not _signed_in(c):
        return body
    who = check_approval(Approval(reason=str(body.get("reason") or "")), True, f"{verb} {name}")
    return {**body, "by": f"{who['requested_by']} (approved by {who['approved_by']})", "reason": who["reason"]}


@router.get("/admin/lists/{name}")
async def get_list(name: str, c: Container = Depends(get_container)):
    if name not in LISTS:
        raise BadRequest(f"list must be one of {sorted(LISTS)}")
    return _relay(await c.scoring.admin_call("GET", f"lists/{name}"))


@router.post("/admin/lists/{name}")
async def add_to_list(name: str, body: dict = Body(...), c: Container = Depends(get_container)):
    if name not in LISTS:
        raise BadRequest(f"list must be one of {sorted(LISTS)}")
    return _relay(await c.scoring.admin_call("POST", f"lists/{name}", _list_change(c, name, body, "adding to")))


@router.delete("/admin/lists/{name}")
async def remove_from_list(name: str, body: dict = Body(...), c: Container = Depends(get_container)):
    if name not in LISTS:
        raise BadRequest(f"list must be one of {sorted(LISTS)}")
    return _relay(await c.scoring.admin_call("DELETE", f"lists/{name}", _list_change(c, name, body, "removing from")))


@router.get("/admin/decisions/{transaction_id}")
async def decision(transaction_id: str, c: Container = Depends(get_container)):
    return _relay(await c.scoring.admin_call("GET", f"decisions/{transaction_id}"))


@router.get("/admin/decisions")
async def recent_decisions(c: Container = Depends(get_container)):
    return _relay(await c.scoring.admin_call("GET", "decisions"))


@router.get("/admin/changelog")
async def changelog(c: Container = Depends(get_container)):
    return _relay(await c.scoring.admin_call("GET", "changelog"))
