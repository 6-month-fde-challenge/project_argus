"""FE-01 .. FE-10 (CRD section 7; feature catalogue FR-FE-04): pure functions of (transaction, snapshot).

Definitions, reproduced exactly from the dataset's feature pipeline (argus-features-1.0.0; checked row by row by the
training `features` stage):

  FE-01 amount_to_avg_ratio            amount / mean amount of the attempts in the preceding 90 days (4 decimals);
                                       unknown without history. average_transaction_value = that mean in rupees.
  FE-02 is_new_device                  device not used by the customer in the preceding 90 days; unknown device -> None
  FE-03 customer_merchant_distance_km  haversine (R = 6,371 km, 2 decimals); is_new_city: the customer's city not seen
                                       in the preceding 90 days. Unknown customer location -> both None
  FE-04 hour_of_day, is_night          IST hour; night = 00:00 to before 05:00
  FE-05 failed_transactions            FAILED outcomes received in the preceding 24 h; has_recent_failures: >= 3
  FE-06 account_age, is_new_account    complete days since account creation; new: < 30
  FE-07 txn_count_last_1h, txn_amount_last_24h_paise   prior attempts (declines included); the current one excluded
  FE-08 mcc_target_encoded_rate        merchant-category fraud rate fitted on training folds only (encoding.py)
  FE-09 distinct_customers_per_device_7d   customers on the device in the preceding 7 days; unknown device -> None
  FE-10 combined_risk_flags            count of: new device, geography (new city or > 500 km), night, recent
                                       failures, new account; an unknown value adds no flag
"""
from __future__ import annotations

import math
from decimal import ROUND_HALF_EVEN, Decimal

from .schema import IST, Txn, ms_to_datetime
from .state import Snapshot

FEATURE_VERSION = "argus-features-1.0.0"
EARTH_RADIUS_KM = 6371.0
NIGHT_END_HOUR = 5                  # FE-04: 00:00 <= hour < 05:00 IST
RECENT_FAILURES = 3                 # FE-05
NEW_ACCOUNT_DAYS = 30               # FE-06
GEO_MISMATCH_KM = 500               # FE-10 / R02
AMOUNT_SPIKE_RATIO = 5              # R05
VELOCITY_1H = 4                     # R07
HIGH_RISK_MCC = frozenset({"electronics", "gaming", "gift_cards"})  # FE-08 / R08

# The model's numeric inputs (XGBoost baseline, drift reference): FE-01..FE-10 plus the data-quality flags.
MODEL_FEATURES = [
    "amount_to_avg_ratio",              # FE-01
    "is_new_device",                    # FE-02
    "customer_merchant_distance_km",    # FE-03
    "is_new_city",                      # FE-03
    "hour_of_day", "is_night",          # FE-04
    "has_recent_failures",              # FE-05
    "is_new_account",                   # FE-06
    "txn_count_last_1h", "txn_amount_last_24h_paise",  # FE-07
    "mcc_target_encoded_rate",          # FE-08
    "distinct_customers_per_device_7d", # FE-09
    "combined_risk_flags",              # FE-10
    "missing_customer_location", "missing_device", "cold_start",
]
# Request-time look-ups the CRD says the service reads from the feature store (CRD 10.2 note).
LOOKUPS = ["previous_transactions", "average_transaction_value", "failed_transactions", "account_age"]
# Every key compute_features returns, in this order. Stable within a FEATURE_VERSION: the drift reference, the
# features stage output and the scoring API's audit record are keyed by these names.
FEATURE_KEYS = (
    "amount_to_avg_ratio", "is_new_device", "customer_merchant_distance_km", "is_new_city", "hour_of_day", "is_night",
    "failed_transactions", "has_recent_failures", "account_age", "is_new_account", "txn_count_last_1h",
    "txn_amount_last_24h_paise", "mcc_target_encoded_rate", "distinct_customers_per_device_7d", "combined_risk_flags",
    "missing_customer_location", "missing_device", "cold_start", "previous_transactions", "average_transaction_value",
    "average_paise",
)


def haversine_km(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def average_paise(snap: Snapshot) -> int | None:
    """Mean attempt amount over 90 days in whole paise (half-even), None without history."""
    if snap.n90 == 0:
        return None
    return int((Decimal(snap.sum90_paise) / Decimal(snap.n90)).quantize(Decimal(1), ROUND_HALF_EVEN))


def compute_features(txn: Txn, snap: Snapshot, mcc_rate: float | None) -> dict:
    """Feature vector for one attempt, keyed by FEATURE_KEYS. None = unknown (missing input or degraded store read)."""
    local = ms_to_datetime(txn.ts_ms, IST)
    degraded = snap.degraded
    avg = None if degraded else average_paise(snap)
    ratio = None
    if avg is not None:
        exact = Decimal(txn.amount_paise * snap.n90) / Decimal(snap.sum90_paise)
        ratio = float(exact.quantize(Decimal("0.0001"), ROUND_HALF_EVEN))

    loc = txn.customer_location
    distance = None if loc is None else round(haversine_km(loc, txn.merchant_location), 2)
    new_city = None if loc is None or degraded else (loc.city not in snap.cities90)
    new_device = None if txn.device_id is None or degraded else (txn.device_id not in snap.devices90)
    failed = None if degraded else snap.failed_24h
    recent_failures = None if failed is None else failed >= RECENT_FAILURES
    night = local.hour < NIGHT_END_HOUR
    new_account = txn.account_age < NEW_ACCOUNT_DAYS
    geo = bool(new_city) or (distance is not None and distance > GEO_MISMATCH_KM)

    return {
        "amount_to_avg_ratio": ratio,
        "is_new_device": new_device,
        "customer_merchant_distance_km": distance,
        "is_new_city": new_city,
        "hour_of_day": local.hour,
        "is_night": night,
        "failed_transactions": failed,
        "has_recent_failures": recent_failures,
        "account_age": txn.account_age,
        "is_new_account": new_account,
        "txn_count_last_1h": None if degraded else snap.count_1h,
        "txn_amount_last_24h_paise": None if degraded else snap.amount_24h_paise,
        "mcc_target_encoded_rate": mcc_rate,
        "distinct_customers_per_device_7d": None if degraded else snap.device_customers_7d,
        "combined_risk_flags": sum((bool(new_device), geo, night, bool(recent_failures), new_account)),
        "missing_customer_location": loc is None,
        "missing_device": txn.device_id is None,
        "cold_start": None if degraded else snap.n90 == 0,
        # request-time look-ups (CRD 10.2: "looked up by the service from the feature store")
        "previous_transactions": None if degraded else snap.n30,
        "average_transaction_value": None if avg is None else avg / 100,
        "average_paise": avg,
    }


def _true(v) -> bool:
    return v is not None and not (isinstance(v, float) and math.isnan(v)) and bool(v)


def _num(v) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def reason_flags(features: dict, merchant_category: str) -> dict[str, bool]:
    """The fact behind each reason code (LLD 2.3: a code is returned only when its flag is true)."""
    dist, ratio, velocity = (_num(features.get(k)) for k in
                             ("customer_merchant_distance_km", "amount_to_avg_ratio", "txn_count_last_1h"))
    return {
        "R01_NEW_DEVICE": _true(features.get("is_new_device")),
        "R02_GEO_MISMATCH": (dist is not None and dist > GEO_MISMATCH_KM) or _true(features.get("is_new_city")),
        "R03_ODD_HOUR": _true(features.get("is_night")),
        "R04_FAILED_ATTEMPTS": _true(features.get("has_recent_failures")),
        "R05_AMOUNT_SPIKE": ratio is not None and ratio > AMOUNT_SPIKE_RATIO,
        "R06_NEW_ACCOUNT": _true(features.get("is_new_account")),
        "R07_VELOCITY": velocity is not None and velocity >= VELOCITY_1H,
        "R08_HIGH_RISK_MCC": merchant_category in HIGH_RISK_MCC,
    }
