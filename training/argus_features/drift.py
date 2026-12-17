"""Drift (MLOPS-02; LLD 5.5): 10 quantile bins fixed at training time, PSI per feature and on the score.

Reference format (one entry per feature in outputs/<run>/drift_reference.json, and the "score" entry):

    numeric      {"kind": "numeric", "cuts": [<= 9 ascending interior cut points (deciles, ties removed)],
                  "proportions": [len(cuts) + 1 shares of the NON-missing values], "missing": <fraction missing>}
    categorical  {"kind": "categorical", "categories": [str(value), ...] (booleans: "True" / "False"),
                  "proportions": [one share per category, over the non-missing values], "missing": <fraction>}

Bin rule: a numeric value v falls in bin bisect_right(cuts, v). PSI compares the bins plus the missing fraction as a
bin of its own (categorical: plus an "other" bin for a value not seen at training, expected share 0), with every
share floored at 1e-4 so an empty bin never divides by zero. Alert when PSI > 0.2.
Pure Python: the scoring API's daily drift job imports it.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from typing import Iterable

BINS = 10
EPSILON = 1e-4
ALERT_PSI = 0.2


def _missing(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def _quantile(sorted_values: list[float], q: float) -> float:
    """Linear interpolation between closest ranks (numpy's default)."""
    pos = (len(sorted_values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def category(v) -> str:
    """The category label of a value: str(value) (True -> "True")."""
    return str(v)


def reference(values: Iterable, bins: int = BINS, kind: str | None = None) -> dict:
    """The training-time distribution of one feature (or of the score)."""
    values = list(values)
    present = [v for v in values if not _missing(v)]
    missing = (len(values) - len(present)) / len(values) if values else 0.0
    kind = kind or ("categorical" if present and all(isinstance(v, (bool, str)) for v in present) else "numeric")
    if kind == "categorical":
        categories = sorted({category(v) for v in present})
        n = max(len(present), 1)
        return {"kind": kind, "categories": categories,
                "proportions": [sum(1 for v in present if category(v) == c) / n for c in categories],
                "missing": missing}
    nums = sorted(float(v) for v in present)
    cuts = sorted({_quantile(nums, i / bins) for i in range(1, bins)}) if nums else []
    counts = [0] * (len(cuts) + 1)
    for v in nums:
        counts[bisect_right(cuts, v)] += 1
    n = max(len(nums), 1)
    return {"kind": "numeric", "cuts": cuts, "proportions": [c / n for c in counts], "missing": missing}


def _shares(ref: dict, values: list) -> tuple[list[float], list[float]]:
    """(expected, actual) shares over the same bins: the reference's bins (+ "other" for categorical), then missing."""
    n = max(len(values), 1)
    present = [v for v in values if not _missing(v)]
    keep = 1.0 - ref.get("missing", 0.0)
    if ref["kind"] == "categorical":
        index = {c: i for i, c in enumerate(ref["categories"])}
        counts = [0] * (len(index) + 1)  # + other
        for v in present:
            counts[index.get(category(v), len(index))] += 1
        expected = [p * keep for p in ref["proportions"]] + [0.0]
    else:
        counts = [0] * (len(ref["cuts"]) + 1)
        for v in present:
            counts[bisect_right(ref["cuts"], float(v))] += 1
        expected = [p * keep for p in ref["proportions"]]
    actual = [c / n for c in counts] + [(len(values) - len(present)) / n]
    return expected + [ref.get("missing", 0.0)], actual


def psi(ref: dict, values: list) -> float:
    """Population stability index of `values` against the training reference (missing values are their own bin)."""
    expected, actual = _shares(ref, list(values))
    total = 0.0
    for e, a in zip(expected, actual):
        e, a = max(e, EPSILON), max(a, EPSILON)
        total += (a - e) * math.log(a / e)
    return round(total, 6)
