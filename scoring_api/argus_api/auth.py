"""Service and admin bearer tokens (CRD 10 / LLD 4.1; the client's design: mTLS + 15-min JWT, SSO + MFA for admins).

Both tokens are required and come only from the environment (.env locally, Secrets Manager on AWS):
ARGUS_SCORING_TOKEN for /v1/fraud/, ARGUS_SCORING_ADMIN_TOKEN for /admin/. The service refuses to start without them,
and the platform and the stream read the same two variables, so every side always agrees.
"""
from __future__ import annotations

import hmac
import os

TOKEN_ENV = {"token": "ARGUS_SCORING_TOKEN", "admin_token": "ARGUS_SCORING_ADMIN_TOKEN"}
MIN_LENGTH = 16


class MissingToken(RuntimeError):
    """A required bearer token is not set (or too short to be a secret)."""


def apply_token_env(api) -> None:
    """Put both tokens from the environment into `api` (in place); raise MissingToken when one is unusable."""
    for key, env in TOKEN_ENV.items():
        value = (os.environ.get(env) or "").strip()
        if len(value) < MIN_LENGTH:
            raise MissingToken(f"{env} must be set to a random secret of at least {MIN_LENGTH} characters "
                               "(.env: python -c \"import secrets; print(secrets.token_urlsafe(32))\")")
        api[key] = value
    if api["token"] == api["admin_token"]:
        raise MissingToken("ARGUS_SCORING_TOKEN and ARGUS_SCORING_ADMIN_TOKEN must differ")


def bearer_ok(authorization: str | None, token: str) -> bool:
    """Constant-time check of an `Authorization: Bearer <token>` header."""
    return hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode())


def required_token(path: str, api) -> str | None:
    """The token a path needs: the admin token for /admin/, the service token for /v1/fraud/, none otherwise
    (health, OpenAPI docs)."""
    if path.startswith("/admin/"):
        return api["admin_token"]
    if path.startswith("/v1/fraud/"):
        return api["token"]
    return None


def authorised(path: str, authorization: str | None, api) -> bool:
    """Checked before routing and body validation, so a caller without the token learns nothing (401, never 400)."""
    token = required_token(path, api)
    return token is None or bearer_ok(authorization, token)
