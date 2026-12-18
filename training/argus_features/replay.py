"""Event replay (LLD 5.4 step 4): point-in-time features and prompts for every transaction, in time order.

Attempts are processed in (transaction_time, transaction_id) order. Before each attempt, every payment outcome whose
outcome time has been reached (<= the attempt's time) is applied; the attempt's features are read from the state;
then the attempt itself is applied. The same State calls the scoring path makes (read -> score -> apply), so the
features of the replay are exactly what live scoring would have computed (FR-FE-01, FR-FE-02).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Iterator

from .compute import compute_features
from .schema import Outcome, Txn
from .serialise import build_prompt
from .state import MemoryState, Snapshot, State


@dataclass(frozen=True)
class Replayed:
    txn: Txn
    snapshot: Snapshot
    features: dict
    prompt: str                     # fmt-v1 (convert with serialise.to_format)


def replay(transactions: Iterable[Txn], outcomes: Iterable[Outcome],
           mcc_rate: Callable[[Txn], float | None], state: State | None = None) -> Iterator[Replayed]:
    """Yield one Replayed per transaction, in time order. `mcc_rate(txn)` gives FE-08 for that transaction."""
    state = state or MemoryState()
    txns = sorted(transactions, key=lambda t: (t.ts_ms, t.transaction_id))
    pending = sorted(outcomes, key=lambda o: (o.ts_ms, o.transaction_id))
    i = 0
    for txn in txns:
        while i < len(pending) and pending[i].ts_ms <= txn.ts_ms:
            state.apply_outcome(pending[i])
            i += 1
        snap = state.read(txn)
        features = compute_features(txn, snap, mcc_rate(txn))
        yield Replayed(txn, snap, features, build_prompt(txn, features, snap.recent))
        state.apply_payment(txn)
