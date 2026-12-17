"""Live feature store (LLD 3.1, FR-FE-01..03): the Redis-backed state gives exactly the features the training replay
computed (LLD 6.4 parity), degrades to request-only features when Redis fails, and applies payment outcomes.
No Redis server: a small in-memory fake with the same commands (the Lua writes are mirrored in Python here; the real
scripts run against Redis in the smoke run)."""
from __future__ import annotations

import json
from bisect import insort
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from argus_api import features as F
from argus_features import Location, MemoryState, Outcome, Txn, compute_features, prompt_hash, replay
from argus_features.schema import MS_PER_HOUR


class FakeRedis:
    """Sorted sets only: zadd / zrangebyscore / zremrangebyscore, a pipeline and the two registered scripts."""

    def __init__(self):
        self.z: dict[str, list[tuple[float, str]]] = {}
        self.fail_reads = False

    # -- commands
    def _zadd(self, key, score, member, gt=False):
        items = self.z.setdefault(key, [])
        for i, (s, m) in enumerate(items):
            if m == member:
                if gt and score <= s:
                    return
                items.pop(i)
                break
        insort(items, (float(score), member))

    def _zrem_below(self, key, cutoff):
        self.z[key] = [(s, m) for s, m in self.z.get(key, []) if s >= cutoff]

    def zrangebyscore(self, key, lo, hi, withscores=False):
        if self.fail_reads:
            raise TimeoutError("redis read timed out")
        out = [(m.encode(), s) for s, m in self.z.get(key, []) if lo <= s <= hi]
        return out if withscores else [m for m, _ in out]

    def pipeline(self, transaction=False):
        redis, calls = self, []

        class Pipe:
            def zrangebyscore(self, *a, **k):
                calls.append((a, k))

            def execute(self):
                return [redis.zrangebyscore(*a, **k) for a, k in calls]
        return Pipe()

    def register_script(self, source):
        if source == F.APPLY_PAYMENT:
            def pay(keys, args):
                ts, member, customer, cut_h, _, cut_d, _ = args
                self._zadd(keys[0], ts, member)
                self._zrem_below(keys[0], cut_h)
                if keys[1]:
                    self._zadd(keys[1], ts, customer, gt=True)
                    self._zrem_below(keys[1], cut_d)
            return pay

        def fail(keys, args):
            ts, tid, cut, _ = args
            self._zadd(keys[0], ts, tid)
            self._zrem_below(keys[0], cut)
        return fail

    def ping(self):
        return True


NOW = datetime(2026, 4, 12, 18, 17, tzinfo=timezone.utc)


def txn(i, customer="CUST_1", device="DEV_1", minutes=0, amount=500_00, city="Delhi", mcc="electronics"):
    at = NOW + timedelta(minutes=minutes)
    return Txn(f"T{i}", customer, device, amount, mcc, int(at.timestamp() * 1000), 32, 400,
               Location("Mumbai", 19.07, 72.87), Location(city, 28.61, 77.20) if city else None)


def request_of(t: Txn):
    """The API's validated request for `t` (attribute access, rupees, an aware datetime)."""
    loc = t.customer_location
    return SimpleNamespace(
        transaction_id=t.transaction_id, customer_id=t.customer_id, device_id=t.device_id,
        transaction_amount=t.amount_paise / 100, merchant_category=t.merchant_category,
        transaction_time=datetime.fromtimestamp(t.ts_ms / 1000, timezone.utc), customer_age=t.customer_age,
        account_age=t.account_age, merchant_location=t.merchant_location.__dict__,
        customer_location=loc.__dict__ if loc else None)


def history():
    txns = [txn(1, minutes=-60 * 24 * 10), txn(2, device="DEV_2", minutes=-300, city="Pune"),
            txn(3, minutes=-50, amount=9_000_00), txn(4, customer="CUST_2", minutes=-40),
            txn(5, minutes=-20, city=None), txn(6, device=None, minutes=-5), txn(7, minutes=0, amount=20_000_00)]
    outcomes = [Outcome("T3", "CUST_1", txns[2].ts_ms + 1000, "FAILED"),
                Outcome("T5", "CUST_1", txns[4].ts_ms + 1000, "FAILED"),
                Outcome("T4", "CUST_2", txns[3].ts_ms + 1000, "SUCCESS")]
    return txns, outcomes


def test_live_features_match_the_training_replay_exactly():
    """LLD 6.4: the serving path (Redis state, written after each reply) and the replay agree feature by feature and
    prompt by prompt."""
    txns, outcomes = history()
    expected = {r.txn.transaction_id: r for r in replay(txns, outcomes, lambda t: 0.04)}
    store = F.FeatureStore(F.RedisState(FakeRedis()), "/nonexistent")
    store.mcc_rate = lambda run, mcc: 0.04
    pending = sorted(outcomes, key=lambda o: o.ts_ms)
    for t in txns:
        due = [o for o in pending if o.ts_ms <= t.ts_ms]
        pending = [o for o in pending if o.ts_ms > t.ts_ms]
        store.apply_outcomes([{"transaction_id": o.transaction_id, "customer_id": o.customer_id, "status": o.status,
                               "time": o.ts_ms} for o in due])
        fv = store.lookup(request_of(t), "run")
        want = expected[t.transaction_id]
        assert fv.source == "LIVE"
        assert fv.values == want.features, t.transaction_id
        assert prompt_hash(fv.prompt) == prompt_hash(want.prompt)
        store.apply_payment(request_of(t))
    last = expected["T7"].features
    assert last["failed_transactions"] == 2 and last["txn_count_last_1h"] == 3 and last["is_new_device"] is False
    assert last["distinct_customers_per_device_7d"] == 2  # CUST_1 and CUST_2 on DEV_1


def test_a_failed_read_degrades_and_never_blocks():
    redis = FakeRedis()
    store = F.FeatureStore(F.RedisState(redis), "/nonexistent")
    t = txn(1)
    store.apply_payment(request_of(t))
    redis.fail_reads = True
    fv = store.lookup(request_of(txn(2, minutes=5)), None)
    assert fv.source == "FEATURES_DEGRADED"
    assert fv.values["previous_transactions"] is None and fv.values["is_new_device"] is None
    assert fv.values["hour_of_day"] is not None                      # request fields still give features
    assert store.health()["degraded_reads"] == 1 and store.health()["backend"] == "redis"


def test_outcomes_only_failures_count_and_old_ones_expire():
    state = MemoryState()
    store = F.FeatureStore(state, "/nonexistent")
    t = txn(9)
    old = t.ts_ms - 25 * MS_PER_HOUR
    assert store.apply_outcomes([
        {"transaction_id": "A", "customer_id": "CUST_1", "status": "failed", "time": old},
        {"transaction_id": "B", "customer_id": "CUST_1", "status": "FAILED", "time": t.ts_ms - 1000},
        {"transaction_id": "C", "customer_id": "CUST_1", "status": "SUCCESS", "time": t.ts_ms - 1000},
        {"transaction_id": "D", "customer_id": "CUST_1"},                                   # malformed: counted
    ]) == 3
    assert store.write_errors == 1
    assert store.lookup(request_of(t), None).values["failed_transactions"] == 1


def test_fe08_rates_come_from_the_run_and_unseen_categories_get_the_prior(tmp_path):
    refs = tmp_path / "r1" / "features" / "feature_refs.json"
    refs.parent.mkdir(parents=True)
    refs.write_text(json.dumps({"mcc_encoder": {"rates": {"electronics": {"rate": 0.12, "labels": 40}}}}))
    store = F.FeatureStore(MemoryState(), tmp_path)
    assert store.mcc_rate("r1", "electronics") == 0.12
    assert store.mcc_rate("r1", "never_seen") == F.unseen_rate()
    assert store.mcc_rate("missing_run", "electronics") is None   # no refs: unknown, never a guess
    assert store.mcc_rate(None, "electronics") is None


def test_request_only_matches_compute_features_on_an_empty_store():
    t = txn(1)
    fv = F.FeatureStore(MemoryState(), "/nonexistent").request_only(request_of(t))
    from argus_features.state import empty_snapshot
    assert fv.values == compute_features(t, empty_snapshot(t), None) and fv.source == "FEATURES_DEGRADED"


@pytest.mark.parametrize("url", ["", None])
def test_without_redis_url_the_store_is_in_memory_and_says_so(url):
    store = F.FeatureStore(F.open_state(url or "", None), "/nonexistent")
    assert store.health()["backend"] == "memory"


def test_the_optional_payment_channel_reaches_the_prompt_like_in_training():
    """The request's payment_channel (optional extension) gives the same prompt training built from the dataset
    row; without it the channel is `unk` (the CRD 10.2 contract)."""
    from argus_api.schemas import TransactionIn
    from argus_features import build_prompt
    from argus_features.state import empty_snapshot
    base = {"transaction_id": "T1", "customer_id": "C1", "transaction_amount": 999.0, "merchant_category": "food",
            "transaction_time": NOW.isoformat(), "customer_age": 30, "account_age": 400,
            "merchant_location": {"lat": 19.07, "lon": 72.87, "city": "Mumbai"}}
    store = F.FeatureStore(MemoryState(), "/nonexistent")
    with_channel = store.request_only(TransactionIn(**base, payment_channel="UPI"))
    t = Txn.from_request(TransactionIn(**base, payment_channel="UPI"))
    assert "channel=UPI" in with_channel.prompt
    assert with_channel.prompt == build_prompt(t, with_channel.values, ())
    assert "channel=unk" in store.request_only(TransactionIn(**base)).prompt
    assert "channel=NETBANKING" in store.request_only(TransactionIn(**base, payment_channel="NET BANKING")).prompt
