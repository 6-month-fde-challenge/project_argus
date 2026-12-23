"""Sign-in middleware and the two-person approval queue for the AWS console (ARGUS_AUTH=alb-cognito).

With a login, "two people" means two signed-in users: the requester's change is parked as a pending approval and
runs only when a different user with the right role approves it. The approved request is replayed inside the
platform exactly as it was sent (same method, path and body), with both identities attached, so every existing
endpoint keeps its own validation and change-log entry. Pending approvals expire after 24 h.

Without a login (ARGUS_AUTH=none, the local UI) nothing here applies: governance.check_approval takes the two
typed names as before.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from .auth import AlbCognitoVerifier, Forbidden, Identity, Unauthenticated, approver_roles, current_identity, required_roles
from .errors import AppError

EXPIRY_S = 24 * 3600
REPLAY_HEADER = "x-argus-replay"


@dataclass
class RequestContext:
    method: str
    path: str
    query: str
    body: bytes
    identity: Identity | None
    replay: dict | None = None      # {"requester", "approver", "reason", "id"} while an approved change runs
    queue: "ApprovalQueue | None" = None


current_request: ContextVar[RequestContext | None] = ContextVar("current_request", default=None)


class ApprovalPending(AppError):
    status, code = 428, "APPROVAL_PENDING"


class ApprovalQueue:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.secret = secrets.token_urlsafe(32)   # replays are recognised by this per-process secret only

    def _read(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []

    def _write(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[-500:], indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def list(self) -> list[dict]:
        now = time.time()
        with self._lock:
            items = self._read()
            for it in items:
                if it["status"] == "pending" and now - it["created"] > EXPIRY_S:
                    it["status"] = "expired"
            self._write(items)
        return sorted(items, key=lambda x: -x["created"])

    def get(self, approval_id: str) -> dict | None:
        return next((x for x in self._read() if x["id"] == approval_id), None)

    def add(self, ctx: RequestContext, what: str, reason: str) -> dict:
        item = {"id": uuid.uuid4().hex[:12], "created": time.time(), "status": "pending", "what": what,
                "reason": reason, "requested_by": ctx.identity.user if ctx.identity else "?",
                "approver_roles": list(approver_roles(ctx.path)), "method": ctx.method, "path": ctx.path,
                "query": ctx.query, "body": ctx.body.decode("utf-8", errors="replace"),
                "decided_by": None, "decided_at": None, "result": None}
        with self._lock:
            items = self._read()
            items.append(item)
            self._write(items)
        return item

    def update(self, approval_id: str, **fields) -> dict:
        with self._lock:
            items = self._read()
            item = next((x for x in items if x["id"] == approval_id), None)
            if item is None:
                raise KeyError(approval_id)
            item.update(fields)
            self._write(items)
            return item


def reason_of(body: bytes) -> str:
    """The reason the requester gave: body.approval.reason (the UI's approval fields) or body.reason."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    a = data.get("approval") if isinstance(data.get("approval"), dict) else {}
    return str(a.get("reason") or data.get("reason") or "").strip()


# Answered without a sign-in: the container's own health check (ECS, Docker HEALTHCHECK) calls it from inside the task,
# where no ALB adds a Cognito identity. It returns only {"status": "ok", "service": ...}, no data.
OPEN_PATHS = frozenset({"/api/v1/health"})


def install(app, settings, queue: ApprovalQueue, verifier: AlbCognitoVerifier | None) -> None:
    """The sign-in middleware: every /api request but OPEN_PATHS gets a verified identity (alb-cognito) and a
    RequestContext."""

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/") or settings.auth != "alb-cognito" or \
                (request.method == "GET" and path in OPEN_PATHS):
            return await call_next(request)
        body = await request.body()
        replay = request.headers.get(REPLAY_HEADER)
        try:
            if replay:
                secret, _, approval_id = replay.partition(":")
                item = queue.get(approval_id)
                if not secrets.compare_digest(secret, queue.secret) or not item or item["status"] != "approving":
                    raise Unauthenticated("invalid replay")
                identity = Identity(user=item["requested_by"])
                ctx = RequestContext(request.method, path, request.url.query, body, identity,
                                     {"id": approval_id, "requester": item["requested_by"],
                                      "approver": item["decided_by"], "reason": item["reason"]}, queue)
            else:
                identity = verifier.identify(request.headers)
                roles = required_roles(request.method, path)
                if roles is not None and not identity.has(*roles):
                    raise Forbidden(f"your role ({', '.join(identity.groups) or 'none'}) cannot do this: "
                                    f"needs {' or '.join(roles)}")
                ctx = RequestContext(request.method, path, request.url.query, body, identity, None, queue)
        except AppError as e:
            return JSONResponse(status_code=e.status, content={"error": e.code, "message": e.message})
        t1, t2 = current_identity.set(ctx.identity), current_request.set(ctx)
        try:
            return await call_next(request)
        finally:
            current_identity.reset(t1)
            current_request.reset(t2)
