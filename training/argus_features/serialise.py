"""Prompt serialiser fmt-v1 / fmt-v2 (LLD 5.3; FR-FE-05, FR-FE-06, FR-FE-07; Gate 3 input sanitisation).

fmt-v1, five lines, values bucketed so the tokenizer sees stable patterns:

  [TXN]  id, amt (2 significant figures; above Rs 10 lakh "10L+"), mcc, channel, time (IST hour + weekday)
  [CUST] age, acct_age_days, avg_90d (rupees, 2 decimals), txns_30d, fails_24h     (integers capped at 999)
  [CTX]  new_device, city, merchant_city, new_city, dist_km (buckets), amt_ratio (1 decimal, max 99.9), txns_1h,
         amount_24h (rupees, 2 decimals), device_users_7d
  [HIST] newest first, at most 20: "<age>:<channel> <amount> <mcc> <city>" (age: -Nm / -Nh / -Nd), or "none observed"
  [TASK] the fixed instruction

Unknown values are the literal `unk`. Free text (cities, channel) is NFKC-normalised, reduced to [A-Za-z0-9 .,-],
capped at 32 characters and only ever placed inside a key=value slot. fmt-v2 = fmt-v1 with a [SUMMARY] line
(history count, distinct known cities) and history entries without their city (verified on the dataset's
format_comparison files). Reproduces every prompt of the dataset byte for byte (checked by the `features` stage).
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Callable, Sequence

from .schema import IST, MS_PER_DAY, MS_PER_HOUR, MS_PER_MINUTE, HistEntry, Txn, ms_to_datetime

PROMPT_FORMATS = ("fmt-v1", "fmt-v2")
NO_HISTORY = "none observed"            # an empty [HIST] block
TASK = "[TASK] Assess fraud risk using only the observed context."
MAX_TOKENS = 1024                       # FR-FE-05
TEN_LAKH_PAISE = 100_000_000            # Rs 10,00,000
DIST_BUCKETS = ((5, "<5"), (50, "5-50"), (200, "50-200"), (500, "200-500"), (1000, "500-1000"))
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")  # locale-independent %a
_FREE_TEXT = re.compile(r"[^A-Za-z0-9 .,\-]")
_TOKEN = re.compile(r"[^A-Za-z0-9_]")
_ID = re.compile(r"[^A-Za-z0-9_-]")    # LLD 4.1: transaction ids are ^[A-Za-z0-9_-]+$


def clean_text(value: str | None, limit: int = 32) -> str:
    """Gate 3: NFKC, only [A-Za-z0-9 .,-], at most `limit` characters; nothing left -> 'unk'."""
    if value is None:
        return "unk"
    text = _FREE_TEXT.sub("", unicodedata.normalize("NFKC", str(value))).strip()[:limit].strip()
    return text or "unk"


def clean_token(value: str | None) -> str:
    """Enumerated values (merchant category, channel): letters, digits and underscores only."""
    text = _TOKEN.sub("", unicodedata.normalize("NFKC", str(value))) if value is not None else ""
    return text[:32] or "unk"


def amount_text(paise: int) -> str:
    """2 significant figures, one decimal; above Rs 10 lakh '10L+'."""
    if paise > TEN_LAKH_PAISE:
        return "10L+"
    return f"{float(f'{paise / 100:.2g}'):.1f}"


def rupees_text(paise: int) -> str:
    """Exact rupees with 2 decimals from integer paise."""
    sign = "-" if paise < 0 else ""
    paise = abs(paise)
    return f"{sign}{paise // 100}.{paise % 100:02d}"


def distance_bucket(km: float | None) -> str:
    if km is None:
        return "unk"
    return next((label for limit, label in DIST_BUCKETS if km < limit), "1000+")


def age_text(delta_ms: int) -> str:
    """Relative age of a history entry: minutes (at least 1) under an hour, hours under a day, then days."""
    if delta_ms < MS_PER_HOUR:
        return f"-{max(1, delta_ms // MS_PER_MINUTE)}m"
    if delta_ms < MS_PER_DAY:
        return f"-{delta_ms // MS_PER_HOUR}h"
    return f"-{delta_ms // MS_PER_DAY}d"


def _yes_no(v) -> str:
    return "unk" if v is None else ("yes" if v else "no")


def _capped(v) -> str:
    return "unk" if v is None else str(min(int(v), 999))


def history_text(entries: Sequence[HistEntry], at_ms: int) -> str:
    if not entries:
        return NO_HISTORY
    return " | ".join(f"{age_text(at_ms - e.ts_ms)}:{clean_token(e.payment_channel)} {amount_text(e.amount_paise)} "
                      f"{clean_token(e.merchant_category)} {clean_text(e.city)}" for e in entries)


def build_prompt(txn: Txn, features: dict, history: Sequence[HistEntry], fmt: str = "fmt-v1") -> str:
    """The transaction prompt (LLD 2.2 build_prompt). `history`: Snapshot.recent (newest first, at most 20)."""
    local = ms_to_datetime(txn.ts_ms, IST)
    ratio = features.get("amount_to_avg_ratio")
    avg = features.get("average_paise")
    users = features.get("distinct_customers_per_device_7d")
    amount_24h = features.get("txn_amount_last_24h_paise")
    city = clean_text(txn.customer_location.city) if txn.customer_location else "unk"
    lines = [
        f"[TXN] id={_ID.sub('', txn.transaction_id)[:64] or 'unk'} "
        f"amt={amount_text(txn.amount_paise)} mcc={clean_token(txn.merchant_category)} "
        f"channel={clean_token(txn.payment_channel)} time={local.hour:02d}h {WEEKDAYS[local.weekday()]}",
        f"[CUST] age={int(txn.customer_age)} acct_age_days={_capped(txn.account_age)} "
        f"avg_90d={'unk' if avg is None else rupees_text(avg)} txns_30d={_capped(features.get('previous_transactions'))} "
        f"fails_24h={_capped(features.get('failed_transactions'))}",
        f"[CTX] new_device={_yes_no(features.get('is_new_device'))} city={city} "
        f"merchant_city={clean_text(txn.merchant_location.city)} new_city={_yes_no(features.get('is_new_city'))} "
        f"dist_km={distance_bucket(features.get('customer_merchant_distance_km'))} "
        f"amt_ratio={'unk' if ratio is None else f'{min(ratio, 99.9):.1f}'} "
        f"txns_1h={_capped(features.get('txn_count_last_1h'))} "
        f"amount_24h={'unk' if amount_24h is None else rupees_text(amount_24h)} "
        f"device_users_7d={'unk' if users is None else int(users)}",
        f"[HIST] {history_text(history, txn.ts_ms)}",
        TASK,
    ]
    return to_format("\n".join(lines), fmt)


# ---------------------------------------------------------------- fmt-v2 and the token cap

def _history_entries(line: str) -> list[str]:
    body = line[len("[HIST] "):]
    return [] if body == NO_HISTORY else body.split(" | ")


def to_format(prompt_v1: str, fmt: str) -> str:
    """fmt-v2 = fmt-v1 + a [SUMMARY] line (history count, distinct known cities); history entries lose their city."""
    if fmt not in PROMPT_FORMATS:
        raise ValueError(f"unknown prompt format {fmt!r}; expected one of {PROMPT_FORMATS}")
    if fmt == "fmt-v1":
        return prompt_v1
    out = []
    for line in prompt_v1.split("\n"):
        if not line.startswith("[HIST]"):
            out.append(line)
            continue
        entries = _history_entries(line)
        cities = {e.rsplit(" ", 1)[1] for e in entries} - {"unk"}
        out.append(f"[SUMMARY] hist_n={len(entries)} hist_cities={len(cities)}")
        out.append("[HIST] " + (" | ".join(e.rsplit(" ", 1)[0] for e in entries) if entries else NO_HISTORY))
    return "\n".join(out)


def fit_prompt(prompt: str, count_tokens: Callable[[str], int], max_tokens: int = MAX_TOKENS) -> str:
    """Drop the oldest [HIST] entries until the prompt fits `max_tokens` (FR-FE-05). Entries are newest first."""
    if count_tokens(prompt) <= max_tokens:
        return prompt
    lines = prompt.split("\n")
    idx = next((i for i, line in enumerate(lines) if line.startswith("[HIST]")), None)
    if idx is None:
        return prompt
    entries = _history_entries(lines[idx])
    while entries:
        entries.pop()
        lines[idx] = "[HIST] " + (" | ".join(entries) if entries else NO_HISTORY)
        if count_tokens("\n".join(lines)) <= max_tokens:
            break
    return "\n".join(lines)


def prompt_hash(prompt: str) -> str:
    """SHA-256 of the serialised prompt (LLD 3.3 audit field `prompt_hash`; the parity test compares these)."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()
