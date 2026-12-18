"""Redis key design for the serving feature store (LLD 3.1, hash-tagged by customer so a customer's keys share a slot).

  h90:{<customer>}           sorted set  score = attempt time (epoch ms), member = encode_entry(HistEntry)
                             the customer's attempts of the last 90 days; TTL 91 days, refreshed on every write.
                             Replaces LLD's cs / cd / cc / vel:1h / vel:24h keys: every one of FE-01, FE-02, FE-03,
                             FE-07 and the history is derived from it by state.snapshot(), the same rule training
                             uses, so serving and training can never disagree (LLD 6.4 parity).
  fail:{<customer>}          sorted set  score = outcome time (epoch ms), member = transaction id; TTL 25 hours (FE-05)
  dev:{<device>}:cust7d      sorted set  score = last time seen (epoch ms), member = customer id; TTL 8 days (FE-09)
  mcc:rate:<model version>   hash        merchant category -> FE-08 rate (from the run's features/feature_refs.json)
  list:block:device, list:block:card, list:allow:merchant, list:allow:customer      sets, no TTL (FR-RE-02/03)

Reads: ZRANGEBYSCORE h90 [now-90d, now], ZRANGEBYSCORE fail [now-24h, now], ZRANGEBYSCORE dev [now-7d, now] in one
pipeline (15 ms budget). Writes after the reply: one Lua script per customer (ZADD, ZREMRANGEBYSCORE older than the
window, PEXPIRE), so the counters stay atomic (FR-FE-03).
"""
from __future__ import annotations

import json

from .schema import MS_PER_DAY, MS_PER_HOUR, HistEntry

HISTORY_TTL_MS = 91 * MS_PER_DAY
FAILURES_TTL_MS = 25 * MS_PER_HOUR
DEVICE_TTL_MS = 8 * MS_PER_DAY
LISTS = ("list:block:device", "list:block:card", "list:allow:merchant", "list:allow:customer")


def history_key(customer_id: str) -> str:
    return f"h90:{{{customer_id}}}"


def failures_key(customer_id: str) -> str:
    return f"fail:{{{customer_id}}}"


def device_key(device_id: str) -> str:
    return f"dev:{{{device_id}}}:cust7d"


def mcc_rate_key(model_version: str) -> str:
    return f"mcc:rate:{model_version}"


def encode_entry(e: HistEntry) -> str:
    """Compact, deterministic member for h90 (the transaction id keeps two equal attempts distinct)."""
    return json.dumps([e.transaction_id, e.ts_ms, e.amount_paise, e.payment_channel, e.merchant_category, e.city,
                       e.device_id], separators=(",", ":"), ensure_ascii=True)


def decode_entry(member: str | bytes) -> HistEntry:
    tid, ts, amount, channel, mcc, city, device = json.loads(member)
    return HistEntry(tid, int(ts), int(amount), channel, mcc, city, device)
