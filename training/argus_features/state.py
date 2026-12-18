"""Customer state and its update rules (LLD 2.1 state.py; FR-FE-01, FR-FE-03).

Every history feature is read BEFORE the current attempt is applied, from data strictly available at that moment:

  history       the customer's attempts (successful and declined) in the preceding 90 days
  failures      FAILED outcomes already received (outcome time <= now) in the preceding 24 hours
  device users  customers seen on the device in the preceding 7 days (last-seen time per customer)

`snapshot()` is the one rule that turns that raw state into what a score needs. Both stores call it: `MemoryState`
(the training replay) and the serving Redis store (argus_features.keys), so the two can never disagree (LLD 6.4).
Windows are inclusive (an event exactly 90 days / 24 h / 1 h / 7 days old still counts), as in the dataset.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Protocol

from .schema import MS_PER_DAY, MS_PER_HOUR, HistEntry, Outcome, Txn

WINDOW_90D = 90 * MS_PER_DAY        # FE-01 average, FE-02 devices, FE-03 cities, history
WINDOW_30D = 30 * MS_PER_DAY        # previous_transactions
WINDOW_24H = 24 * MS_PER_HOUR       # FE-05 failures, FE-07 amount
WINDOW_1H = MS_PER_HOUR             # FE-07 count
WINDOW_7D = 7 * MS_PER_DAY          # FE-09 customers per device
HISTORY_MAX = 20                    # LLD 5.3: history entries in the prompt, newest first


@dataclass(frozen=True)
class Snapshot:
    """What one live score reads about a customer (and the device), before the attempt is applied."""
    recent: tuple[HistEntry, ...]       # newest first, at most 20, within 90 days (the prompt's [HIST])
    n90: int                            # attempts in 90 days
    sum90_paise: int                    # their total amount
    n30: int                            # attempts in 30 days (previous_transactions)
    devices90: frozenset[str]           # devices used in 90 days
    cities90: frozenset[str]            # customer cities seen in 90 days
    count_1h: int                       # attempts in the last hour (FE-07)
    amount_24h_paise: int               # their amount in 24 hours (FE-07)
    failed_24h: int                     # failed outcomes received in 24 hours (FE-05)
    device_customers_7d: int | None     # distinct customers on the device in 7 days; None: unknown device (FE-09)
    degraded: bool = False              # True: the store could not be read (LLD 6.1 FEATURES_DEGRADED)


def snapshot(entries: Iterable[HistEntry], failure_times: Iterable[int], device_last_seen: dict[str, int] | None,
             txn: Txn) -> Snapshot:
    """The pure rule: raw state -> Snapshot for `txn`. `entries` may hold anything (older entries, the same attempt
    already applied after a retry): only attempts before `txn` within 90 days count. `device_last_seen` maps
    customer -> last time seen on txn.device_id (None when the device is unknown)."""
    at = txn.ts_ms
    window = sorted((e for e in entries
                     if e.transaction_id != txn.transaction_id and e.ts_ms <= at and at - e.ts_ms <= WINDOW_90D),
                    key=lambda e: (e.ts_ms, e.transaction_id), reverse=True)
    devices = {e.device_id for e in window if e.device_id}
    cities = {e.city for e in window if e.city}
    users = None
    if txn.device_id is not None:
        users = sum(1 for seen in (device_last_seen or {}).values() if seen <= at and at - seen <= WINDOW_7D)
    return Snapshot(
        recent=tuple(window[:HISTORY_MAX]),
        n90=len(window),
        sum90_paise=sum(e.amount_paise for e in window),
        n30=sum(1 for e in window if at - e.ts_ms <= WINDOW_30D),
        devices90=frozenset(devices),
        cities90=frozenset(cities),
        count_1h=sum(1 for e in window if at - e.ts_ms <= WINDOW_1H),
        amount_24h_paise=sum(e.amount_paise for e in window if at - e.ts_ms <= WINDOW_24H),
        failed_24h=sum(1 for t in failure_times if t <= at and at - t <= WINDOW_24H),
        device_customers_7d=users,
    )


def empty_snapshot(txn: Txn) -> Snapshot:
    """Degraded read (Redis timeout / outage, LLD 6.1): no history; history features become unknown."""
    return Snapshot((), 0, 0, 0, frozenset(), frozenset(), 0, 0, 0, None, degraded=True)


class State(Protocol):
    """A customer-state store. Training: MemoryState. Serving: Redis (keys in argus_features.keys)."""

    def read(self, txn: Txn) -> Snapshot:
        """Everything compute_features needs for `txn`, before it is applied."""

    def apply_payment(self, txn: Txn) -> None:
        """Record the attempt (after its decision): history, velocity, devices, cities."""

    def apply_outcome(self, outcome: Outcome) -> None:
        """Record a payment outcome when it is received: FAILED counts towards FE-05."""


@dataclass
class MemoryState:
    """In-memory store with the same rule as serving (used by the replay and the parity test). Old entries are
    pruned as time moves forward, so memory stays bounded by the windows."""
    history: dict[str, list[HistEntry]] = field(default_factory=lambda: defaultdict(list))
    failures: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    devices: dict[str, dict[str, int]] = field(default_factory=lambda: defaultdict(dict))

    def read(self, txn: Txn) -> Snapshot:
        dev = self.devices.get(txn.device_id) if txn.device_id is not None else None
        return snapshot(self.history.get(txn.customer_id, ()), self.failures.get(txn.customer_id, ()), dev or {}, txn)

    def apply_payment(self, txn: Txn) -> None:
        h = self.history[txn.customer_id]
        h.append(HistEntry.of(txn))
        cutoff = txn.ts_ms - WINDOW_90D
        if h[0].ts_ms < cutoff:
            h[:] = [e for e in h if e.ts_ms >= cutoff]
        if txn.device_id is not None:
            users = self.devices[txn.device_id]
            users[txn.customer_id] = max(txn.ts_ms, users.get(txn.customer_id, txn.ts_ms))
            old = [c for c, seen in users.items() if txn.ts_ms - seen > WINDOW_7D]
            for c in old:
                del users[c]

    def apply_outcome(self, outcome: Outcome) -> None:
        if not outcome.failed:
            return
        f = self.failures[outcome.customer_id]
        f.append(outcome.ts_ms)
        cutoff = outcome.ts_ms - WINDOW_24H
        if f[0] < cutoff:
            f[:] = [t for t in f if t >= cutoff]
