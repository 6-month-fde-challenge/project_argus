"""FE-08: merchant-category target encoding, fitted on training folds only (CRD FE-08; LLD 5.4 step 5).

    rate(mcc, as_of) = (fraud + 0.6) / (count + 100)      over TRAINING-split labels already known before `as_of`

0.6 / 100 is the prior: the dataset's 0.6% fraud rate weighted as 100 pseudo-transactions. Each transaction uses
the encoder as of the start (IST midnight) of its own month, so a label is used only once it had matured; validation,
holdout and live scoring use one encoder frozen at the start of validation, so no validation or holdout label ever
fits it. Rates are rounded to 8 decimals (as in the dataset's `features` table).
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from .schema import IST, ms_to_datetime, to_ms

PRIOR_FRAUD = 0.6
PRIOR_COUNT = 100


def month_start_ms(ts_ms: int) -> int:
    """Start of the IST calendar month of `ts_ms`, as UTC epoch ms."""
    local = ms_to_datetime(ts_ms, IST)
    return to_ms(datetime(local.year, local.month, 1, tzinfo=IST))


@dataclass(frozen=True)
class Label:
    merchant_category: str
    fraud: bool
    available_ms: int           # when the label became known (label_available_at)


class MccEncoder:
    """Fit once on the training labels; `table(as_of)` is the encoder as it stood at `as_of`."""

    def __init__(self, labels: list[Label]):
        self._times: dict[str, list[int]] = defaultdict(list)
        self._fraud_prefix: dict[str, list[int]] = {}
        frauds: dict[str, list[tuple[int, bool]]] = defaultdict(list)
        for lab in labels:
            frauds[lab.merchant_category].append((lab.available_ms, lab.fraud))
        for mcc, items in frauds.items():
            items.sort()
            self._times[mcc] = [t for t, _ in items]
            prefix, total = [0], 0
            for _, f in items:
                total += int(f)
                prefix.append(total)
            self._fraud_prefix[mcc] = prefix
        self._cache: dict[int, dict[str, tuple[float, int]]] = {}

    def count(self, mcc: str, as_of_ms: int) -> tuple[int, int]:
        """(labels known strictly before as_of, frauds among them)."""
        times = self._times.get(mcc)
        if not times:
            return 0, 0
        n = bisect_left(times, as_of_ms)
        return n, self._fraud_prefix[mcc][n]

    def rate(self, mcc: str, as_of_ms: int) -> tuple[float, int]:
        """-> (smoothed rate, labels used)."""
        n, fraud = self.count(mcc, as_of_ms)
        return round((fraud + PRIOR_FRAUD) / (n + PRIOR_COUNT), 8), n

    def table(self, as_of_ms: int, categories=None) -> dict[str, tuple[float, int]]:
        if as_of_ms not in self._cache:
            self._cache[as_of_ms] = {m: self.rate(m, as_of_ms) for m in (categories or self._times)}
        return self._cache[as_of_ms]


def encoder_as_of(ts_ms: int, freeze_ms: int) -> int:
    """The encoder a transaction uses: its own month's start, never later than the freeze (validation start)."""
    return min(month_start_ms(ts_ms), freeze_ms)


def unseen_rate() -> float:
    """A category without any training label: the prior."""
    return round(PRIOR_FRAUD / PRIOR_COUNT, 8)
