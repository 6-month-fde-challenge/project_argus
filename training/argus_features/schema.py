"""Inputs of the feature library. Money in integer paise, time in UTC epoch milliseconds (LLD 1 conventions).

`Txn.from_record` reads a dataset row (the `transactions` table) and `Txn.from_request` the CRD 10.2 request fields,
so training and serving build the same object.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
IST = timezone(timedelta(hours=5, minutes=30))
MS_PER_DAY = 86_400_000
MS_PER_HOUR = 3_600_000
MS_PER_MINUTE = 60_000


def to_ms(value) -> int:
    """datetime (aware) or RFC 3339 / ISO 8601 text with an offset -> UTC epoch milliseconds (exact integer maths)."""
    if isinstance(value, (int,)) and not isinstance(value, bool):
        return value
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"time without a UTC offset: {value!r}")
    return (dt - EPOCH) // timedelta(milliseconds=1)


def ms_to_datetime(ms: int, tz=timezone.utc) -> datetime:
    return (EPOCH + timedelta(milliseconds=ms)).astimezone(tz)


def rupees_to_paise(amount) -> int:
    """'1234.56' / 1234.56 -> 123456 (exact for the 2-decimal amounts the API accepts)."""
    return int((Decimal(str(amount)) * 100).quantize(Decimal(1), ROUND_HALF_EVEN))


@dataclass(frozen=True)
class Location:
    city: str | None
    lat: float
    lon: float

    @classmethod
    def parse(cls, value) -> "Location | None":
        """A JSON object / dict with lat, lon and an optional city; None, NaN or '' -> None (unknown)."""
        if value is None or (isinstance(value, float) and value != value) or value == "":
            return None
        if isinstance(value, str):
            value = json.loads(value)
        if isinstance(value, dict):
            city = value.get("city")
            return cls(city if city not in ("", None) else None, float(value["lat"]), float(value["lon"]))
        return cls(getattr(value, "city", None), float(value.lat), float(value.lon))  # a pydantic model (the API)


@dataclass(frozen=True)
class Txn:
    """One authorisation attempt, as known when it is scored."""
    transaction_id: str
    customer_id: str
    device_id: str | None
    amount_paise: int
    merchant_category: str
    ts_ms: int                                  # transaction_time, UTC epoch ms
    customer_age: int
    account_age: int                            # complete days since the account was created
    merchant_location: Location
    customer_location: Location | None = None
    payment_channel: str | None = None          # in the dataset; not a CRD 10.2 request field (unknown -> "unk")

    @classmethod
    def from_record(cls, r: dict) -> "Txn":
        """A `transactions` table row (Supabase REST, parquet snapshot or the kit's CSV)."""
        device = r.get("device_id")
        if device is not None and (device != device or device == ""):  # NaN from pandas
            device = None
        return cls(
            transaction_id=str(r["transaction_id"]), customer_id=str(r["customer_id"]), device_id=device,
            amount_paise=int(r["amount_paise"]), merchant_category=str(r["merchant_category"]),
            ts_ms=to_ms(r["transaction_time"]), customer_age=int(r["customer_age"]), account_age=int(r["account_age"]),
            merchant_location=Location.parse(r["merchant_location"]),
            customer_location=Location.parse(r.get("customer_location")),
            payment_channel=r.get("payment_channel") or None,
        )

    @classmethod
    def from_request(cls, req) -> "Txn":
        """The scoring API's validated request (CRD 10.2 fields; attribute access)."""
        return cls(
            transaction_id=req.transaction_id, customer_id=req.customer_id, device_id=req.device_id,
            amount_paise=rupees_to_paise(req.transaction_amount), merchant_category=req.merchant_category,
            ts_ms=to_ms(req.transaction_time), customer_age=int(req.customer_age), account_age=int(req.account_age),
            merchant_location=Location.parse(req.merchant_location),
            customer_location=Location.parse(req.customer_location),
            payment_channel=getattr(req, "payment_channel", None),
        )


@dataclass(frozen=True)
class Outcome:
    """A payment outcome (FR-FE-03): failed attempts feed FE-05 from the moment the outcome is known."""
    transaction_id: str
    customer_id: str
    ts_ms: int                                  # outcome_time, UTC epoch ms
    status: str                                 # SUCCESS | FAILED

    @property
    def failed(self) -> bool:
        return self.status.upper() == "FAILED"


@dataclass(frozen=True)
class HistEntry:
    """One past authorisation attempt of a customer (successful or declined), as the history keeps it."""
    transaction_id: str
    ts_ms: int
    amount_paise: int
    payment_channel: str | None
    merchant_category: str
    city: str | None                            # the customer's city at that attempt (None: unknown)
    device_id: str | None

    @classmethod
    def of(cls, txn: Txn) -> "HistEntry":
        return cls(txn.transaction_id, txn.ts_ms, txn.amount_paise, txn.payment_channel, txn.merchant_category,
                   txn.customer_location.city if txn.customer_location else None, txn.device_id)
