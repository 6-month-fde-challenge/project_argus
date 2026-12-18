"""Live features (LLD 3.1 Redis, FR-FE-01..03) through the shared feature library (argus_features, FR-FE-02).

Per payment:  Txn.from_request -> RedisState.read (ONE pipelined round trip, 15 ms timeout) -> snapshot() ->
compute_features (FE-01..FE-10) -> build_prompt (fmt-v1; the scorer converts it to its run's format). These are the
same functions the training replay used, so serving and training compute identical features (LLD 6.4 parity test).

After the reply:  apply_payment (the attempt joins the customer's history, velocity and the device's customers) and,
when the Payment API reports it, apply_outcome (a FAILED outcome counts towards FE-05). Each write is one Lua script,
so the counters stay atomic (FR-FE-03).

Degraded (LLD 6.1): when Redis times out or is down, history features are unknown and the score is computed from the
request fields only, marked FEATURES_DEGRADED in the audit record; payments are never blocked on the feature store.
Single Redis node (one serving host): the customer and device keys of one write are in one script; on a Redis
Cluster they would need the same hash slot (keys.py hash-tags by customer).
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

from argus_features import Outcome, Txn, build_prompt, compute_features, reason_flags
from argus_features import keys as K
from argus_features.encoding import unseen_rate
from argus_features.schema import HistEntry, to_ms
from argus_features.state import (WINDOW_7D, WINDOW_24H, WINDOW_90D, MemoryState, Snapshot, empty_snapshot,
                                   snapshot)

log = logging.getLogger("argus.features")


@dataclass
class FeatureVector:
    values: dict              # FE-01..FE-10 + look-ups + data-quality flags (argus_features.FEATURE_KEYS); None = unknown
    prompt: str               # fmt-v1 serialisation (LLD 5.3)
    source: str               # "LIVE" (feature store read) or "FEATURES_DEGRADED" (request fields only)
    flags: dict[str, bool] = field(default_factory=dict)  # reason code -> supporting fact (LLD 2.3)


# KEYS: h90, dev (or "" for no device)   ARGV: ts, member, customer, h90 cutoff, h90 ttl, dev cutoff, dev ttl
APPLY_PAYMENT = """
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', '(' .. ARGV[4])
redis.call('PEXPIRE', KEYS[1], ARGV[5])
if KEYS[2] ~= '' then
  redis.call('ZADD', KEYS[2], 'GT', ARGV[1], ARGV[3])
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', '(' .. ARGV[6])
  redis.call('PEXPIRE', KEYS[2], ARGV[7])
end
return 1
"""
# KEYS: fail   ARGV: ts, transaction id, cutoff, ttl
APPLY_FAILURE = """
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', '(' .. ARGV[3])
redis.call('PEXPIRE', KEYS[1], ARGV[4])
return 1
"""


class RedisState:
    """argus_features.State backed by Redis (keys.py). `client`: a redis.Redis (tests pass a fake)."""

    def __init__(self, client):
        self.r = client
        self._pay = client.register_script(APPLY_PAYMENT)
        self._fail = client.register_script(APPLY_FAILURE)

    def read(self, txn: Txn) -> Snapshot:
        at = txn.ts_ms
        p = self.r.pipeline(transaction=False)
        p.zrangebyscore(K.history_key(txn.customer_id), at - WINDOW_90D, at)
        p.zrangebyscore(K.failures_key(txn.customer_id), at - WINDOW_24H, at, withscores=True)
        if txn.device_id is not None:
            p.zrangebyscore(K.device_key(txn.device_id), at - WINDOW_7D, at, withscores=True)
        out = p.execute()
        entries = [K.decode_entry(m) for m in out[0]]
        failures = [int(s) for _, s in out[1]]
        devices = {(m.decode() if isinstance(m, bytes) else m): int(s) for m, s in out[2]} if txn.device_id else None
        return snapshot(entries, failures, devices, txn)

    def apply_payment(self, txn: Txn) -> None:
        dev = K.device_key(txn.device_id) if txn.device_id is not None else ""
        self._pay(keys=[K.history_key(txn.customer_id), dev],
                  args=[txn.ts_ms, K.encode_entry(HistEntry.of(txn)), txn.customer_id, txn.ts_ms - WINDOW_90D,
                        K.HISTORY_TTL_MS, txn.ts_ms - WINDOW_7D, K.DEVICE_TTL_MS])

    def apply_outcome(self, outcome: Outcome) -> None:
        if outcome.failed:
            self._fail(keys=[K.failures_key(outcome.customer_id)],
                       args=[outcome.ts_ms, outcome.transaction_id, outcome.ts_ms - WINDOW_24H, K.FAILURES_TTL_MS])


def connect(url: str, password: str | None, timeout_ms: float = 15.0):
    """A Redis client with the LLD 6.3 read budget as its socket timeout (no retries on the payment path)."""
    import redis
    return redis.Redis.from_url(url, password=password or None, socket_timeout=timeout_ms / 1000,
                                socket_connect_timeout=max(timeout_ms / 1000, 0.05), retry_on_timeout=False,
                                health_check_interval=30)


def open_state(url: str, password: str | None, timeout_ms: float = 15.0):
    """The service's store: Redis when REDIS_URL is set (every deployment sets it). Without it (a unit-test or a bare
    `uvicorn` run) an in-process MemoryState: same rule, but not shared and lost at restart - /v1/health reports
    backend "memory" so it cannot pass unnoticed."""
    if url:
        return RedisState(connect(url, password, timeout_ms))
    log.warning("REDIS_URL not set: live features kept in process memory (lost at restart)")
    return MemoryState()


class FeatureStore:
    """Live features for the scoring path. `state`: RedisState in the service (MemoryState-compatible in tests)."""

    def __init__(self, state, outputs_dir: Path):
        self.state, self.outputs_dir = state, Path(outputs_dir)
        self._rates: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()
        self.reads = self.degraded = self.write_errors = 0

    # ------------------------------------------------------------------ FE-08 (frozen per run)
    def mcc_rate(self, run: str | None, mcc: str) -> float | None:
        """The run's frozen merchant-category fraud rate (features/feature_refs.json); unseen category -> prior."""
        if not run:
            return None
        if run not in self._rates:
            path = self.outputs_dir / run / "features" / "feature_refs.json"
            rates = {}
            try:
                refs = json.loads(path.read_text(encoding="utf-8"))
                rates = {m: float(v["rate"]) for m, v in refs["mcc_encoder"]["rates"].items()}
            except (OSError, ValueError, KeyError):
                log.warning("%s missing or unreadable: FE-08 unknown for run %s", path, run)
            with self._lock:
                self._rates[run] = rates
        rates = self._rates[run]
        return rates.get(mcc, unseen_rate()) if rates else None

    # ------------------------------------------------------------------ reads
    def lookup(self, txn_in, run: str | None = None) -> FeatureVector:
        txn = Txn.from_request(txn_in)
        self.reads += 1
        try:
            snap, source = self.state.read(txn), "LIVE"
        except Exception as e:  # noqa: BLE001 - timeout, connection refused, auth: never block a payment (LLD 6.1)
            self.degraded += 1
            log.warning("feature store read failed (%s): FEATURES_DEGRADED", type(e).__name__)
            snap, source = empty_snapshot(txn), "FEATURES_DEGRADED"
        return self._vector(txn, snap, source, run)

    def request_only(self, txn_in, run: str | None = None) -> FeatureVector:
        """Degraded features from the request alone (also the warm-up input)."""
        txn = Txn.from_request(txn_in)
        return self._vector(txn, empty_snapshot(txn), "FEATURES_DEGRADED", run)

    def _vector(self, txn: Txn, snap: Snapshot, source: str, run: str | None) -> FeatureVector:
        values = compute_features(txn, snap, self.mcc_rate(run, txn.merchant_category))
        return FeatureVector(values, build_prompt(txn, values, snap.recent), source,
                             reason_flags(values, txn.merchant_category))

    # ------------------------------------------------------------------ writes (after the reply)
    def apply_payment(self, txn_in) -> None:
        try:
            self.state.apply_payment(Txn.from_request(txn_in))
        except Exception as e:  # noqa: BLE001 - after the reply: count and log, the next read still works
            self.write_errors += 1
            log.warning("feature store payment update failed: %s", e)

    def apply_outcomes(self, outcomes: list[dict]) -> int:
        applied = 0
        for o in outcomes:
            try:
                self.state.apply_outcome(Outcome(str(o["transaction_id"]), str(o["customer_id"]), to_ms(o["time"]),
                                                 str(o["status"]).upper()))
                applied += 1
            except Exception as e:  # noqa: BLE001
                self.write_errors += 1
                log.warning("feature store outcome update failed: %s", e)
        return applied

    def health(self) -> dict:
        ok = True
        try:
            ping = getattr(getattr(self.state, "r", None), "ping", None)
            ok = bool(ping()) if ping else True
        except Exception:  # noqa: BLE001
            ok = False
        return {"status": "ok" if ok else "down", "backend": "redis" if isinstance(self.state, RedisState) else "memory",
                "reads": self.reads, "degraded_reads": self.degraded,
                "write_errors": self.write_errors}
