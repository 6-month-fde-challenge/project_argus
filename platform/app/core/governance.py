"""Serving setup and two-person approval: the rules every change made through the UI follows.

Serving setup (which profile the Fraud Model API runs with):
  production  a production profile (prod_a100): only a `candidate` run (measured, GO on the holdout) can go live
  test        the test profile (smoke.yaml, test_run: true): longer deadlines for a small GPU, and test runs can be
              served - for checking the whole system on a laptop or a fresh VM, never behind live traffic
It is read from both the configuration (.env SCORING_CONFIG -> that profile) and the live API's /v1/health. When either
says production, the stricter rules apply.

Approval: in production, a change that affects live scoring (serving profile, active run, serving actions, tokens,
AWS deploys) needs two different named people and a reason, like thresholds on Rules & policy. Without a login (the
local UI, reached through an SSH tunnel) this is an audit control: names and reasons land in the change log.
"""
from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel

from .errors import AppError

DEFAULT_SERVING_CONFIG = "configs/prod_a100.yaml"   # docker-compose.yml: ARGUS_CONFIG default


class ApprovalRequired(AppError):
    status, code = 428, "APPROVAL_REQUIRED"


class Approval(BaseModel):
    requested_by: str = ""
    approved_by: str = ""
    reason: str = ""


def person(name: str) -> str:
    """One spelling per person: trimmed, inner spaces collapsed, case-folded (as Rules & policy)."""
    return " ".join((name or "").split()).casefold()


def check_approval(approval: Approval | None, needed: bool, what: str) -> dict:
    """-> the approval fields for the change log ({} when not needed). Raises ApprovalRequired otherwise.

    With a login (AWS console, ARGUS_AUTH=alb-cognito) the names come from the sign-ins, never from the form: a change
    that needs two people is parked (428 APPROVAL_PENDING) until a different signed-in approver accepts it, and then
    runs again here with both identities (access.py)."""
    from .access import ApprovalPending, current_request
    ctx = current_request.get()
    if ctx is not None:
        if ctx.replay:
            return {"requested_by": person(ctx.replay["requester"]), "approved_by": person(ctx.replay["approver"]),
                    "reason": ctx.replay["reason"], "approval_id": ctx.replay["id"]}
        user = person(ctx.identity.user) if ctx.identity else ""
        reason = (approval.reason.strip() if approval else "") or ""
        if not needed:
            return {"requested_by": user, "reason": reason} if reason else {"requested_by": user}
        if not reason:
            raise ApprovalRequired(f"{what} affects live scoring in production: give a reason, then an approver "
                                   "(a different signed-in person) accepts it")
        item = ctx.queue.add(ctx, what, reason)
        raise ApprovalPending(f"{what}: sent for approval (request {item['id']}). It runs when a different signed-in "
                              f"{' or '.join(item['approver_roles'])} approves it on the Approvals page.")
    if not needed:
        if approval and (approval.requested_by or approval.reason):
            return {"requested_by": person(approval.requested_by), "approved_by": person(approval.approved_by),
                    "reason": approval.reason.strip()}
        return {}
    a = approval or Approval()
    req, appr, reason = person(a.requested_by), person(a.approved_by), a.reason.strip()
    if not req or not appr or not reason:
        raise ApprovalRequired(f"{what} affects live scoring in production: requested by, approved by and a "
                               "reason are required")
    if req == appr:
        raise ApprovalRequired("two-person approval: approved by must be a different person than requested by")
    return {"requested_by": req, "approved_by": appr, "reason": reason}


def configured_mode(container) -> dict:
    """From .env SCORING_CONFIG (what the API runs with after its next start): {config, setup[, error]}."""
    env = container.env.values() if container.env.exists() else {}
    config = env.get("SCORING_CONFIG") or DEFAULT_SERVING_CONFIG
    name = Path(config).stem
    try:
        setup = "test" if container.profiles.resolve(name).get("test_run") else "production"
    except AppError as e:
        return {"config": config, "setup": "unknown", "error": e.message}
    return {"config": config, "setup": setup}


async def serving_mode(container) -> dict:
    """{configured, live_setup, production, setup, active_run, active_run_status, ...}: production when either side
    says so. `active_run` is None while no model is live (payments are decided by fail-open)."""
    configured = configured_mode(container)
    live = None
    try:
        status, body = await container.scoring.request("GET", "/v1/health", timeout=3.0)  # never hang a page on it
        if status == 200 and isinstance(body, dict):
            live = body
    except AppError:
        pass
    live_setup = (live or {}).get("setup")
    # the AWS console (signed in, behind the ALB) always faces live payments: production rules whatever a profile says
    aws = container.settings.deployment == "aws" or container.settings.auth == "alb-cognito"
    production = aws or configured["setup"] == "production" or live_setup == "production"
    return {
        "configured": configured, "live_setup": live_setup, "production": production,
        "setup": "production" if production else ("test" if "test" in (configured["setup"], live_setup) else "unknown"),
        "active_run": (live or {}).get("active_run"), "active_run_status": (live or {}).get("active_run_status"),
        "active_run_status_reason": (live or {}).get("active_run_status_reason"),
        "mismatch": bool(live_setup and configured["setup"] in ("production", "test") and live_setup != configured["setup"]),
    }
