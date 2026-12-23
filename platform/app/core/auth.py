"""Who is signed in (NFR-09, FR-RE-01..05): the AWS admin console sits behind an ALB with a Cognito login.

Modes (ARGUS_AUTH):
  none          local UI, reached on this machine or through an SSH tunnel: no login. Two-person approval is an audit
                control there (both names typed, recorded in the change log).
  alb-cognito   AWS: the load balancer signs the user in with Cognito (password + MFA) and forwards three headers.
                Every /api request is verified here, never trusted blindly:
                  x-amzn-oidc-data         the user's claims, ES256-signed by the ALB (key by `kid` from the regional
                                           public-key endpoint; the token's `signer` must be OUR load balancer)
                  x-amzn-oidc-accesstoken  the Cognito access token, RS256 against the user pool's JWKS; its
                                           `cognito:groups` are the roles
                Roles (Cognito groups): analyst (draft rules / thresholds, read everything), approver (the product
                owner: approves what another person requested), support (read-only + decision lookup), mlops
                (training, serving, AWS operations).
"""
from __future__ import annotations

import base64
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

import httpx

from .errors import AppError

ROLES = ("analyst", "approver", "support", "mlops")


class Unauthenticated(AppError):
    status, code = 401, "UNAUTHENTICATED"


class Forbidden(AppError):
    status, code = 403, "FORBIDDEN"


@dataclass(frozen=True)
class Identity:
    user: str                       # the Cognito username (email when sign-in is by email)
    email: str | None = None
    groups: tuple[str, ...] = field(default_factory=tuple)

    def has(self, *roles: str) -> bool:
        return any(r in self.groups for r in roles)


current_identity: ContextVar[Identity | None] = ContextVar("current_identity", default=None)


def _b64(segment: str) -> bytes:
    # the ALB pads its base64url segments with "=": accept both padded and unpadded
    segment = segment.rstrip("=")
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


class AlbCognitoVerifier:
    def __init__(self, region: str, alb_arn: str, user_pool_id: str, client_id: str,
                 transport: httpx.BaseTransport | None = None, now=time.time):
        if not (region and alb_arn and user_pool_id and client_id):
            raise RuntimeError("ARGUS_AUTH=alb-cognito needs AWS_REGION, ARGUS_ALB_ARN, ARGUS_COGNITO_USER_POOL_ID "
                               "and ARGUS_COGNITO_CLIENT_ID")
        self.region, self.alb_arn, self.pool, self.client_id = region, alb_arn, user_pool_id, client_id
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self.http = httpx.Client(timeout=5.0, transport=transport)
        self.now = now
        self._alb_keys: dict[str, object] = {}
        self._jwks: dict[str, object] = {}
        self._jwks_at = 0.0

    # ------------------------------------------------------------------ keys
    def _alb_key(self, kid: str):
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        if kid not in self._alb_keys:
            r = self.http.get(f"https://public-keys.auth.elb.{self.region}.amazonaws.com/{kid}")
            r.raise_for_status()
            self._alb_keys[kid] = load_pem_public_key(r.content)
        return self._alb_keys[kid]

    def _pool_key(self, kid: str):
        from jwt.algorithms import RSAAlgorithm
        if kid not in self._jwks or self.now() - self._jwks_at > 3600:
            r = self.http.get(f"{self.issuer}/.well-known/jwks.json")
            r.raise_for_status()
            self._jwks = {k["kid"]: RSAAlgorithm.from_jwk(json.dumps(k)) for k in r.json()["keys"]}
            self._jwks_at = self.now()
        if kid not in self._jwks:
            raise Unauthenticated("unknown signing key")
        return self._jwks[kid]

    # ------------------------------------------------------------------ tokens
    def _alb_claims(self, token: str) -> dict:
        import jwt
        parts = token.split(".")
        if len(parts) != 3:
            raise Unauthenticated("malformed sign-in token")
        header = json.loads(_b64(parts[0]))
        if header.get("alg") != "ES256" or header.get("signer") != self.alb_arn:
            raise Unauthenticated("the sign-in token was not issued by this console's load balancer")
        try:
            # verified exactly as sent: the ALB signs its PADDED header.payload, so stripping the '=' first changes the
            # signed bytes and every real token fails (AWS's own example passes the token unchanged)
            claims = jwt.decode(token, self._alb_key(header["kid"]), algorithms=["ES256"],
                                options={"verify_aud": False, "verify_exp": False})
        except jwt.PyJWTError as e:
            raise Unauthenticated(f"invalid sign-in token: {e}") from e
        if float(header.get("exp") or claims.get("exp") or 0) < self.now():
            raise Unauthenticated("the sign-in session expired: reload the page")
        return claims

    def _access_claims(self, token: str) -> dict:
        import jwt
        try:
            kid = jwt.get_unverified_header(token)["kid"]
            claims = jwt.decode(token, self._pool_key(kid), algorithms=["RS256"], issuer=self.issuer,
                                options={"verify_aud": False})
        except (jwt.PyJWTError, KeyError) as e:
            raise Unauthenticated(f"invalid access token: {e}") from e
        if claims.get("token_use") != "access" or claims.get("client_id") != self.client_id:
            raise Unauthenticated("the access token is not for this console")
        return claims

    def identify(self, headers) -> Identity:
        data, access = headers.get("x-amzn-oidc-data"), headers.get("x-amzn-oidc-accesstoken")
        if not data or not access:
            raise Unauthenticated("not signed in (the console is reached through its load balancer only)")
        user, token = self._alb_claims(data), self._access_claims(access)
        if user.get("sub") != token.get("sub"):
            raise Unauthenticated("the sign-in token and the access token belong to different users")
        groups = tuple(g for g in token.get("cognito:groups", []) if g in ROLES)
        # the e-mail first: the pool signs in by e-mail (username_attributes), so Cognito's `username` is a generated
        # id (a UUID) that would stand for the person in the change log, the approvals and the top bar
        return Identity(user=str(user.get("email") or token.get("username") or user.get("username") or user["sub"]),
                        email=user.get("email"), groups=groups)


# ---------------------------------------------------------------------- authorisation rules
def required_roles(method: str, path: str) -> tuple[str, ...] | None:
    """Roles allowed to make a request (None: any signed-in user). Reading is open to every role; changing needs one."""
    if method in ("GET", "HEAD", "OPTIONS"):
        return None
    if path.startswith("/api/v1/approvals/"):
        return ("approver", "mlops")              # who may decide is checked again per request (role of the change)
    if path.startswith("/api/v1/scoring/score") or path.startswith("/api/v1/auth/"):
        return None                               # a test score / sign-out changes nothing
    if path.startswith("/api/v1/scoring/admin/"):
        return ("analyst", "approver", "mlops")   # rules, thresholds, lists (FR-RE): drafted, then approved
    return ("mlops",)                             # training, serving, operations, settings, AWS


def approver_roles(path: str) -> tuple[str, ...]:
    """Who may approve a change to `path`: the product owner for rules and thresholds, else approver or MLOps."""
    if path.startswith("/api/v1/scoring/admin/"):
        return ("approver",)
    return ("approver", "mlops")
