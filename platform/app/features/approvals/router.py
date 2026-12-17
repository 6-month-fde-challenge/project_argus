"""/api/v1/auth/me and /api/v1/approvals - the signed-in user and the two-person approval queue.

Without a login (ARGUS_AUTH=none) /auth/me says so and the queue stays empty: changes carry both typed names instead.
"""
from __future__ import annotations

import time
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from ...core.access import REPLAY_HEADER
from ...core.auth import Forbidden, current_identity
from ...core.container import Container, get_container
from ...core.errors import Conflict, NotFound
from ...core.governance import person

router = APIRouter(tags=["approvals"])


@router.get("/auth/me")
def me(c: Container = Depends(get_container)):
    s = c.settings
    who = current_identity.get()
    logout = "/api/v1/auth/logout" if s.auth == "alb-cognito" and s.cognito_domain and s.public_url else None
    return {"auth": s.auth, "deployment": s.deployment, "user": who.user if who else None,
            "email": who.email if who else None, "groups": list(who.groups) if who else [], "logout_url": logout}


@router.get("/auth/logout")
def logout(c: Container = Depends(get_container)):
    """Sign out everywhere: expire the load balancer's session cookies, then end the Cognito session (its logout
    returns to the console, which asks for a fresh sign-in). Expiring the ALB cookies alone would sign straight in."""
    s = c.settings
    if s.auth != "alb-cognito" or not s.cognito_domain or not s.public_url:
        return RedirectResponse("/")
    r = RedirectResponse(f"https://{s.cognito_domain}/logout?client_id={quote(s.cognito_client_id)}"
                         f"&logout_uri={quote(s.public_url.rstrip('/') + '/')}", status_code=302)
    for i in range(4):  # the ALB shards a large session into AWSELBAuthSessionCookie-0..3
        r.set_cookie(f"AWSELBAuthSessionCookie-{i}", "", max_age=0, expires=0, path="/", secure=True, httponly=True)
    return r


@router.get("/approvals")
def pending(c: Container = Depends(get_container)):
    who = current_identity.get()
    items = c.approvals.list() if c.settings.auth == "alb-cognito" else []
    for it in items:  # what this user may do with each request
        it["can_decide"] = bool(who and it["status"] == "pending" and person(who.user) != person(it["requested_by"])
                                and who.has(*it["approver_roles"]))
        it.pop("body", None)  # bodies may hold new values of settings: shown on the requester's page, not here
    return items


def _decidable(c: Container, approval_id: str) -> dict:
    who = current_identity.get()
    item = next((x for x in c.approvals.list() if x["id"] == approval_id), None)
    if item is None:
        raise NotFound(f"no approval request {approval_id}")
    if item["status"] != "pending":
        raise Conflict(f"request {approval_id} is {item['status']}")
    if who is None or person(who.user) == person(item["requested_by"]):
        raise Forbidden("two-person approval: the requester cannot approve their own change")
    if not who.has(*item["approver_roles"]):
        raise Forbidden(f"approving this needs the {' or '.join(item['approver_roles'])} role")
    return item


@router.post("/approvals/{approval_id}/approve")
async def approve(approval_id: str, request: Request, c: Container = Depends(get_container)):
    """Run the parked change now, exactly as requested, with both identities (its endpoint logs it)."""
    item = _decidable(c, approval_id)
    who = current_identity.get()
    c.approvals.update(approval_id, status="approving", decided_by=who.user, decided_at=time.time())
    url = item["path"] + (f"?{item['query']}" if item["query"] else "")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=request.app), base_url="http://console") as client:
            r = await client.request(item["method"], url, content=item["body"].encode("utf-8"), timeout=600,
                                     headers={"content-type": "application/json",
                                              REPLAY_HEADER: f"{c.approvals.secret}:{approval_id}"})
        try:
            body = r.json()
        except ValueError:
            body = {"text": r.text[:2000]}
        status = "approved" if r.status_code < 400 else "failed"
    except Exception as e:  # noqa: BLE001 - the request must never stay "approving"
        status, body, r = "failed", {"error": "INTERNAL", "message": str(e)}, None
    c.approvals.update(approval_id, status=status, result={"status": r.status_code if r else 500, "body": body})
    return {"id": approval_id, "status": status, "result": body}


@router.post("/approvals/{approval_id}/reject")
def reject(approval_id: str, c: Container = Depends(get_container)):
    item = _decidable(c, approval_id)
    who = current_identity.get()
    c.approvals.update(approval_id, status="rejected", decided_by=who.user, decided_at=time.time())
    c.changes.add("approval", f"rejected: {item['what']}", {"approval_id": approval_id},
                  {"requested_by": person(item["requested_by"]), "approved_by": None, "rejected_by": person(who.user),
                   "reason": item["reason"]})
    return {"id": approval_id, "status": "rejected"}
