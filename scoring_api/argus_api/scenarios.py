"""Scenario check: drives a running scoring API through the CRD Section 10 / LLD Section 6 scenarios and checks every
outcome against what the documents require. Exits non-zero on any mismatch, so it can gate a deployment.

  docker compose --profile serve exec scoring python -m argus_api.scenarios --url http://localhost:8080
  python -m argus_api.scenarios --config configs/smoke.yaml --url http://scoring:8080   # a test setup

Every request is stamped with the current time (the API rejects transaction_time outside +-15 min, LLD 4.1).
The admin steps use the approver names `test-requester` / `test-approver`, never real people, and every change they
make is restored at the end (thresholds, allow list). Results: outputs/_scoring/scenarios/<UTC time>.json.

Scenarios: health; the CRD 10.2 worked example (a new customer: a live feature read, cold start); a known fraud vs a known
genuine validation transaction (the fraud must score higher); a blocklisted device (hard rule, BLOCK); stricter
gaming thresholds with two-person approval (self-approval refused, then BLOCK); an allowlisted customer capped at
REVIEW; an invalid request (400 naming the field); a missing token (401); the support lookup with the asynchronous
explanation from the audit log; and the change log.
"""
from __future__ import annotations

import argparse
import glob
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

from argus_ft.config import load_config

from .auth import apply_token_env

REQUESTER, APPROVER = "test-requester", "test-approver"
DECISIONS = {"ALLOW", "REVIEW", "BLOCK"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


CRD_EXAMPLE = {  # CRD 10.2 sample request (transaction not in the dataset -> scored from request fields only)
    "transaction_id": "TX98231", "customer_id": "C_7f31a9", "transaction_amount": 50000.00,
    "merchant_category": "electronics", "transaction_time": "2025-11-14T03:12:44+05:30", "device_id": "D_44be20",
    "customer_age": 27, "customer_location": {"lat": 18.52, "lon": 73.85, "city": "Pune"},
    "merchant_location": {"lat": 28.61, "lon": 77.20, "city": "Delhi"}, "account_age": 6,
}


def crd_example() -> dict:
    """The CRD 10.2 sample, stamped with the current time."""
    return {**CRD_EXAMPLE, "transaction_time": now_iso()}


def to_request(row: pd.Series) -> dict:
    """A dataset row as a CRD 10.2 request, stamped with the current time (history comes from the feature store)."""
    loc = lambda s: json.loads(s) if isinstance(s, str) else None
    return {
        "transaction_id": row.transaction_id, "customer_id": row.customer_id,
        "transaction_amount": round(float(row.transaction_amount), 2), "merchant_category": row.merchant_category,
        "transaction_time": now_iso(), "device_id": row.device_id if isinstance(row.device_id, str) else None,
        "customer_age": int(row.customer_age), "customer_location": loc(row.customer_location),
        "merchant_location": loc(row.merchant_location), "account_age": int(row.account_age),
    }


class Client:
    def __init__(self, url: str, token: str, admin_token: str):
        self.url, self.h, self.admin = url.rstrip("/"), {"Authorization": f"Bearer {token}"}, {"Authorization": f"Bearer {admin_token}"}

    def score(self, req: dict, headers: dict | None = None) -> tuple[int, dict]:
        r = requests.post(f"{self.url}/v1/fraud/score", json=req, headers=self.h if headers is None else headers, timeout=60)
        return r.status_code, r.json()

    def get(self, path: str, admin: bool = True) -> tuple[int, dict]:
        r = requests.get(f"{self.url}{path}", headers=self.admin if admin else self.h, timeout=30)
        return r.status_code, r.json()

    def send(self, method: str, path: str, body: dict) -> tuple[int, dict]:
        r = requests.request(method, f"{self.url}{path}", json=body, headers=self.admin, timeout=30)
        return r.status_code, r.json()


def wait_until_up(url: str, timeout_s: int = 600) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if requests.get(f"{url}/v1/health", timeout=5).ok:
                return
        except requests.ConnectionError:
            pass
        time.sleep(5)
    raise TimeoutError(f"API at {url} not up after {timeout_s}s")


class Checks:
    """Records each scenario with its expected outcome; `failed` lists every mismatch."""

    def __init__(self):
        self.results: list[dict] = []

    def record(self, name: str, what: str, status: int, body, expect: str, ok: bool) -> None:
        self.results.append({"scenario": name, "what_it_shows": what, "http_status": status, "expected": expect,
                             "pass": bool(ok), "response": body})
        print(f"\n[{'PASS' if ok else 'FAIL'}] {name} - {what}\n  expected: {expect}\n  HTTP {status}: "
              f"{json.dumps(body)[:600]}")

    @property
    def failed(self) -> list[str]:
        return [r["scenario"] for r in self.results if not r["pass"]]


# Re-scoring a transaction is not a repeat of the first call: every scored payment updates the customer's velocity
# features (FR-FE-03), so the second call sees one more recent payment and can score lower. With the smoke model the
# riskiest gaming transaction scored 0.0129 and then anywhere down to 0.0017. The scenario checks the thresholds
# mechanism, not the model, so the strict block threshold sits well below any such move.
RESCORE_SPREAD = 100.0


def strict_thresholds(p: float) -> dict[str, float]:
    """Gaming thresholds (FR-RE-04) that BLOCK a transaction first scored `p` when it is scored again, even
    RESCORE_SPREAD times lower; ordered 0 < medium < review < block < 1, as the rules engine requires (CRD 10.5)."""
    block = min(max(p / RESCORE_SPREAD, 1e-12), 0.5)  # never 0: the engine refuses a zero threshold
    return {k: float(f"{block * f:.3g}") for k, f in (("medium", 0.25), ("review", 0.5), ("block", 1.0))}


def decision_of(status: int, body: dict) -> str | None:
    return body.get("decision") if status == 200 and isinstance(body, dict) else None


def run(api: Client, cfg) -> Checks:
    c = Checks()
    val = pd.concat(pd.read_parquet(p) for p in glob.glob(f"{cfg.data_dir}/parquet/transactions/validation/*.parquet"))
    _, lists = api.get("/admin/v1/lists/blocked_devices")
    blocked = lists.get("blocked_devices") or []
    usable = val.device_id.notna() & ~val.device_id.isin(blocked)
    frauds = val[(val.fraud_label == 1) & usable].head(30)
    genuine = val[(val.fraud_label == 0) & val.customer_location.notna() & usable].iloc[0]
    gaming = val[(val.merchant_category == "gaming") & usable].head(30)

    status, body = api.get("/v1/health", admin=False)
    c.record("health", "GET /v1/health (LLD 4.2)", status, body, "200 with a live scorer",
             status == 200 and body.get("scorer") == "ok")

    status, body = api.score(crd_example())
    c.record("crd_example", "CRD 10.2 sample: a new transaction, scored from the request fields", status, body,
             "200 with ALLOW / REVIEW / BLOCK", decision_of(status, body) in DECISIONS)

    scored = [api.score(to_request(row)) for _, row in frauds.iterrows()]  # like a reviewer: top of the queue
    f_status, riskiest = max(scored, key=lambda s: s[1].get("fraud_probability") or 0)
    g_status, safe = api.score(to_request(genuine))
    risky_p, safe_p = riskiest.get("fraud_probability"), safe.get("fraud_probability")
    c.record("known_fraud", f"riskiest of {len(scored)} validation frauds (feature store hit)", f_status, riskiest,
             "200 with a fraud probability", f_status == 200 and risky_p is not None)
    c.record("known_genuine", "a validation transaction labelled genuine", g_status, safe,
             "200, scored lower than the known fraud", g_status == 200 and safe_p is not None
             and risky_p is not None and risky_p > safe_p)

    if blocked:
        status, body = api.score({**to_request(genuine), "transaction_id": "TX_SCENARIO_BLOCKED", "device_id": blocked[0]})
        c.record("hard_rule", "blocklisted device -> BLOCK before the model (FR-RE-02)", status, body,
                 "BLOCK from HARD_RULE", decision_of(status, body) == "BLOCK" and body.get("decision_source") == "HARD_RULE")

    # FR-RE-01 / 03 / 04: stricter gaming thresholds (two-person approval), allowlisted customer capped at REVIEW
    base = [(req, api.score(req)[1]) for req in (to_request(row) for _, row in gaming.iterrows())]
    gaming_req, before = max(base, key=lambda b: b[1].get("fraud_probability") or 0)
    p = before.get("fraud_probability") or 0.0
    _, current = api.get("/admin/v1/thresholds")
    restore = (current.get("mcc_thresholds") or {}).get("gaming") or current.get("thresholds")
    c.record("gaming_default", "riskiest gaming transaction under the current thresholds", 200, before,
             "a fraud probability above 0", p > 0)
    strict = {**strict_thresholds(p), "mcc": "gaming"}
    status, body = api.send("POST", "/admin/v1/thresholds",
                            {**strict, "requested_by": REQUESTER, "approved_by": REQUESTER, "reason": "scenario check"})
    c.record("self_approval_refused", "the requester cannot approve their own change (two-person rule)", status, body,
             "400", status == 400)
    status, body = api.send("POST", "/admin/v1/thresholds", {**strict, "requested_by": REQUESTER,
                                                              "approved_by": APPROVER, "reason": "scenario check"})
    c.record("stricter_thresholds", "stricter thresholds for gaming only (FR-RE-04), logged with who / why", status,
             body, "200", status == 200)
    status, body = api.score({**gaming_req, "transaction_time": now_iso()})
    c.record("gaming_strict", "same transaction under the stricter gaming thresholds", status, body, "BLOCK",
             decision_of(status, body) == "BLOCK")
    api.send("POST", "/admin/v1/lists/allowlisted_customers",
             {"item": gaming_req["customer_id"], "by": REQUESTER, "reason": "scenario check: trusted payer"})
    status, body = api.score({**gaming_req, "transaction_time": now_iso()})
    c.record("allowlist_cap", "same transaction, customer now allowlisted (FR-RE-03)", status, body,
             "capped at REVIEW", decision_of(status, body) == "REVIEW")
    api.send("DELETE", "/admin/v1/lists/allowlisted_customers",
             {"item": gaming_req["customer_id"], "by": REQUESTER, "reason": "scenario check: restore"})
    if restore:
        api.send("POST", "/admin/v1/thresholds", {**{k: restore[k] for k in ("medium", "review", "block")},
                                                  "mcc": "gaming", "requested_by": REQUESTER, "approved_by": APPROVER,
                                                  "reason": "scenario check: restore"})

    status, body = api.score({**crd_example(), "transaction_id": "TX_BAD", "transaction_amount": -5})
    c.record("invalid_request", "negative amount (FR-API-02)", status, body, "400 naming transaction_amount",
             status == 400 and body.get("field") == "transaction_amount")
    status, body = api.score({**crd_example(), "transaction_time": "2020-01-01T00:00:00+05:30"})
    c.record("stale_time", "transaction_time far from now (LLD 4.1)", status, body, "400 naming transaction_time",
             status == 400 and body.get("field") == "transaction_time")
    status, body = api.score(crd_example(), headers={})
    c.record("unauthorised", "missing service token", status, body, "401", status == 401)

    time.sleep(cfg.api.async_explain_timeout_s + 1)  # FR-API-05: async explanations reach the audit log within 5 s
    status, body = api.get(f"/admin/v1/decisions/{genuine.transaction_id}")
    c.record("support_lookup", "GET /admin/v1/decisions/{id}: decision + explanation from the audit log", status,
             body, "200 with an explanation", status == 200 and bool(body.get("explanation")))
    status, body = api.get("/admin/v1/changelog")
    c.record("changelog", "every config change with who and why (FR-RE-01)", status, body,
             "200 listing the test approver", status == 200 and APPROVER in json.dumps(body))
    return c


def main() -> None:
    ap = argparse.ArgumentParser(description="ARGUS scoring API scenario check (non-zero exit on any mismatch)")
    ap.add_argument("--config", default="configs/prod_a100.yaml", help="profile: data folder and timeouts")
    ap.add_argument("--url", default="http://scoring:8080")
    args = ap.parse_args()
    cfg = load_config(args.config)
    tokens = dict(cfg.api)
    apply_token_env(tokens)  # the same tokens the server uses
    api = Client(args.url, tokens["token"], tokens["admin_token"])
    wait_until_up(args.url)
    checks = run(api, cfg)

    out = Path(cfg.output_dir) / "_scoring" / "scenarios" / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"url": args.url, "failed": checks.failed, "results": checks.results}, indent=2, default=str))
    print(f"\nwrote {out}")
    if checks.failed:
        print(f"FAILED: {', '.join(checks.failed)}")
        sys.exit(1)
    print(f"all {len(checks.results)} scenarios passed")


if __name__ == "__main__":
    main()
