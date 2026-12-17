"""argus_features: the one feature and prompt library used by training AND live scoring (CRD FR-FE-02, LLD 2.1).

    schema      Txn, Location, Outcome, HistEntry: the inputs, in integer paise and UTC epoch milliseconds
    state       Snapshot (what one live score reads), snapshot() (the pure rule that derives it from raw state),
                State (the store protocol: memory for the replay, Redis for serving), MemoryState
    compute     compute_features(txn, snapshot, mcc_rate) -> FE-01..FE-10 (+ request look-ups, data-quality flags),
                reason_flags() (LLD 2.3: a reason code only with its supporting fact)
    serialise   build_prompt(txn, features, history, fmt) -> fmt-v1 / fmt-v2 (LLD 5.3), fit_prompt() (1,024-token cap)
    encoding    FE-08 merchant-category target encoding fitted on training folds only
    replay      replay(): event replay in time order -> point-in-time features + prompts for every transaction
    keys        Redis key design (LLD 3.1) and the record encoding the serving store uses
    drift       10-bin reference distributions and PSI (MLOPS-02)

Pure Python (standard library only): the scoring API imports it on the request path. Every function is deterministic:
the parity test (LLD 6.4) checks that the training replay and the incremental serving path give identical feature
vectors and identical prompt hashes.
"""
from .compute import FEATURE_KEYS, FEATURE_VERSION, MODEL_FEATURES, compute_features, reason_flags
from .drift import psi, reference
from .encoding import MccEncoder
from .replay import replay
from .schema import HistEntry, Location, Outcome, Txn
from .serialise import PROMPT_FORMATS, build_prompt, fit_prompt, prompt_hash, to_format
from .state import MemoryState, Snapshot, State, snapshot

__all__ = [
    "FEATURE_KEYS", "FEATURE_VERSION", "MODEL_FEATURES", "PROMPT_FORMATS", "HistEntry", "Location", "MccEncoder", "MemoryState",
    "Outcome", "Snapshot", "State", "Txn", "build_prompt", "compute_features", "fit_prompt", "prompt_hash", "psi",
    "reason_flags", "reference", "replay", "snapshot", "to_format",
]
