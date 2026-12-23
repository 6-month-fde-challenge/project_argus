"""AWS console sign-in (ALB + Cognito) and the two-person approval queue with signed-in users."""
from __future__ import annotations

import base64
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.core.auth import AlbCognitoVerifier
from app.core.config import Settings
from app.core.container import Container
from app.main import create_app

from .conftest import FakeRunner

REGION, POOL, CLIENT = "ap-south-1", "ap-south-1_TEST", "client123"
ALB = "arn:aws:elasticloadbalancing:ap-south-1:111122223333:loadbalancer/app/argus-console/abc"
ALB_KEY = ec.generate_private_key(ec.SECP256R1())
POOL_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def key_server() -> httpx.MockTransport:
    pem = ALB_KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    jwk = json.loads(RSAAlgorithm.to_jwk(POOL_KEY.public_key()))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == f"public-keys.auth.elb.{REGION}.amazonaws.com" and request.url.path == "/alb-kid":
            return httpx.Response(200, content=pem)
        if request.url.path == f"/{POOL}/.well-known/jwks.json":
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "pool-kid", "alg": "RS256", "use": "sig"}]})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def alb_token(claims: dict, header: dict) -> str:
    """x-amzn-oidc-data as the ALB makes it: every base64url segment padded with '=', and the ES256 signature taken
    over the PADDED header.payload (AWS: pass the token unchanged to the JWT library)."""
    def seg(raw: bytes) -> bytes:
        return base64.urlsafe_b64encode(raw)                                   # keeps the '=' padding
    signing_input = seg(json.dumps({"typ": "JWT", "alg": "ES256", **header}).encode()) + b"." + \
        seg(json.dumps(claims).encode())
    return (signing_input + b"." + seg(ECAlgorithm(ECAlgorithm.SHA256).sign(signing_input, ALB_KEY))).decode()


def headers(user: str, groups: list[str], signer: str = ALB, expired: bool = False) -> dict:
    sub = f"sub-{user}"
    exp = int(time.time()) + (-10 if expired else 600)
    data = alb_token({"sub": sub, "email": f"{user}@example.test", "username": user, "exp": exp},
                     {"kid": "alb-kid", "signer": signer, "exp": exp, "client": CLIENT})
    access = jwt.encode({"sub": sub, "username": user, "cognito:groups": groups, "token_use": "access",
                         "client_id": CLIENT, "iss": f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}",
                         "exp": exp}, POOL_KEY, algorithm="RS256", headers={"kid": "pool-kid"})
    return {"x-amzn-oidc-data": data, "x-amzn-oidc-accesstoken": access}


@pytest.fixture
def console(tree):
    s = Settings(outputs_dir=tree["outputs"], configs_dir=tree["configs"], data_dir=tree["data"],
                 docs_dir=tree["docs"], diagrams_dir=tree["diagrams"], repo_dir=tree["outputs"].parent,
                 scoring_url="http://127.0.0.1:9", mlflow_url="http://127.0.0.1:9", explainer_url="http://127.0.0.1:9",
                 stream_url="http://127.0.0.1:9", auth="alb-cognito", alb_arn=ALB, cognito_user_pool_id=POOL,
                 cognito_client_id=CLIENT, aws_region=REGION, cognito_domain="argus-test.auth.ap-south-1.amazoncognito.com",
                 public_url="https://console.example.test")
    c = Container(s, runner_override=FakeRunner())
    c.__dict__["verifier"] = AlbCognitoVerifier(REGION, ALB, POOL, CLIENT, transport=key_server())
    with TestClient(create_app(c, run_scheduler=False)) as client:
        yield client, c


def test_every_api_call_needs_a_verified_sign_in(console):
    client, _ = console
    assert client.get("/api/v1/runs").status_code == 401
    assert client.get("/api/v1/runs", headers=headers("ana", ["analyst"], signer="arn:aws:elb:other")).status_code == 401
    assert client.get("/api/v1/runs", headers=headers("ana", ["analyst"], expired=True)).status_code == 401
    forged = headers("ana", ["analyst"])
    forged["x-amzn-oidc-accesstoken"] = headers("mallory", ["mlops"])["x-amzn-oidc-accesstoken"]
    assert client.get("/api/v1/runs", headers=forged).status_code == 401        # tokens of two different users
    me = client.get("/api/v1/auth/me", headers=headers("ana", ["analyst"])).json()
    assert me["user"] == "ana@example.test" and me["groups"] == ["analyst"] and me["auth"] == "alb-cognito"
    assert me["logout_url"] == "/api/v1/auth/logout"
    out = client.get("/api/v1/auth/logout", headers=headers("ana", ["analyst"]), follow_redirects=False)
    assert out.status_code == 302 and out.headers["location"].startswith(
        "https://argus-test.auth.ap-south-1.amazoncognito.com/logout?client_id=client123&logout_uri=https%3A//console")
    assert "AWSELBAuthSessionCookie-0=" in out.headers.get("set-cookie", "")


def test_the_albs_padded_sign_in_token_is_verified_as_sent(console):
    """Bug: the verifier stripped the ALB's '=' padding before checking the signature, but the ALB signs the padded
    segments, so every real sign-in failed with "Signature verification failed" (each page: Something went wrong)."""
    client, _ = console
    user = next(u for u in ("ana", "anna", "annie", "annika")                 # a payload the ALB pads with '='
                if "=" in headers(u, ["analyst"])["x-amzn-oidc-data"].split(".")[1])
    assert client.get("/api/v1/auth/me", headers=headers(user, ["analyst"])).status_code == 200
    tampered = headers(user, ["analyst"])
    h, p, s = tampered["x-amzn-oidc-data"].split(".")
    claims = json.loads(base64.urlsafe_b64decode(p))
    tampered["x-amzn-oidc-data"] = ".".join(
        [h, base64.urlsafe_b64encode(json.dumps({**claims, "email": "x@example.test"}).encode()).decode(), s])
    assert client.get("/api/v1/auth/me", headers=tampered).status_code == 401    # still checked: a changed claim fails


def test_a_person_is_named_by_their_email_not_by_cognitos_generated_username(console):
    """Bug: the pool signs in by e-mail, so Cognito's `username` is a UUID; the console showed and logged that UUID
    for every requester and approver."""
    client, _ = console
    h = headers("test-requester", ["analyst"])
    h["x-amzn-oidc-accesstoken"] = jwt.encode(
        {"sub": "sub-test-requester", "username": "e1839dfa-e031-7055-12ea-67296db998da", "cognito:groups": ["analyst"],
         "token_use": "access", "client_id": CLIENT, "iss": f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}",
         "exp": int(time.time()) + 600}, POOL_KEY, algorithm="RS256", headers={"kid": "pool-kid"})
    assert client.get("/api/v1/auth/me", headers=h).json()["user"] == "test-requester@example.test"


def test_the_container_health_check_needs_no_sign_in_and_nothing_else_is_opened(console):
    """Bug: with sign-in on (AWS), the task's own health check (GET /api/v1/health from inside the container, no ALB
    identity) got 401, so ECS kept the platform container unhealthy and the console never started."""
    client, _ = console
    r = client.get("/api/v1/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "service": "argus-platform"}
    assert client.post("/api/v1/health").status_code in (401, 405)                  # only the GET is open
    for path in ("/api/v1/health/", "/api/v1/healthz", "/api/v1/system", "/api/v1/runs", "/api/v1/scoring/health"):
        assert client.get(path).status_code == 401, path


def test_roles_decide_who_may_change_what(console):
    client, _ = console
    support = headers("sam", ["support"])
    assert client.get("/api/v1/runs", headers=support).status_code == 200                     # reading: any role
    r = client.post("/api/v1/jobs", json={"profile": "smoke"}, headers=support)
    assert r.status_code == 403 and "mlops" in r.json()["message"]
    assert client.post("/api/v1/scoring/admin/thresholds", json={}, headers=support).status_code == 403


def test_a_production_change_waits_for_a_different_signed_in_approver(console):
    client, c = console
    requester, approver = headers("mo", ["mlops"]), headers("pat", ["approver"])
    body = {"approval": {"reason": "roll forward"}}
    r = client.post("/api/v1/scoring/models/sample_run/activate", json=body, headers=requester)
    assert r.status_code == 428 and r.json()["error"] == "APPROVAL_PENDING"
    items = client.get("/api/v1/approvals", headers=approver).json()
    assert len(items) == 1 and items[0]["requested_by"] == "mo@example.test" and items[0]["can_decide"] and "body" not in items[0]
    pid = items[0]["id"]
    # nobody approves their own change, and the role must fit
    assert client.post(f"/api/v1/approvals/{pid}/approve", headers=headers("mo", ["mlops", "approver"])).status_code == 403
    assert client.post(f"/api/v1/approvals/{pid}/approve", headers=headers("ana", ["analyst"])).status_code == 403
    done = client.post(f"/api/v1/approvals/{pid}/approve", headers=approver).json()
    # the change ran with both identities (the scoring API is not running here: 502 -> recorded as failed)
    assert done["status"] == "failed" and done["result"]["error"] == "UPSTREAM_UNAVAILABLE"
    item = c.approvals.get(pid)
    assert item["decided_by"] == "pat@example.test" and item["status"] == "failed"
    assert client.post(f"/api/v1/approvals/{pid}/approve", headers=approver).status_code == 409   # decided once


def test_a_replay_header_without_the_secret_is_refused(console):
    client, c = console
    r = client.post("/api/v1/scoring/models/sample_run/activate", json={"approval": {"reason": "x"}},
                    headers={"x-argus-replay": "guess:abc"})
    assert r.status_code == 401


def test_rejected_requests_never_run_and_are_logged(console):
    client, c = console
    r = client.post("/api/v1/scoring/admin/thresholds", json={"medium": 0.3, "review": 0.5, "block": 0.8,
                                                             "reason": "tighter"}, headers=headers("ana", ["analyst"]))
    assert r.status_code == 428
    pid = client.get("/api/v1/approvals", headers=headers("pat", ["approver"])).json()[0]["id"]
    assert c.approvals.get(pid)["approver_roles"] == ["approver"]          # thresholds: the product owner only
    assert client.post(f"/api/v1/approvals/{pid}/approve", headers=headers("mo", ["mlops"])).status_code == 403
    assert client.post(f"/api/v1/approvals/{pid}/reject", headers=headers("pat", ["approver"])).json()["status"] == "rejected"
    assert c.changes.recent(10, "approval")[0]["summary"].startswith("rejected: changing the decision thresholds")


def test_the_local_ui_has_no_login(client):
    me = client.get("/api/v1/auth/me").json()
    assert me == {"auth": "none", "deployment": "local", "user": None, "email": None, "groups": [], "logout_url": None}
    assert client.get("/api/v1/approvals").json() == []
    assert client.get("/api/v1/training-vm").json() == {"available": False, "vms": []}

