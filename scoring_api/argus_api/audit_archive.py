"""Ships the Fraud Model API's audit log to the audit bucket (FR-API-03, LLD 3.3, NFR-11).

The audit log (outputs/_scoring/audit*.jsonl, audit.py) is the only record of every decision's feature vector, prompt
hash, raw logit and rules versions, and of the explanations written after the reply (ALLOW, or a missed deadline).
The decisions stream archives only what the stream publishes, so this job keeps the full log for the 5 years too.

    python -m argus_api.audit_archive --audit-dir outputs/_scoring --spool outputs/_scoring/archive

Each run writes the complete lines appended since the last run as one gzip chunk per file into the spool:
    <spool>/year=YYYY/month=MM/day=DD/<UTC stamp>-<inode>-<offset>.jsonl.gz
A chunk is written under a temporary name (.partial) and renamed when complete. The offsets already written are kept
per file in <spool>/state.json, keyed by inode (a rotation renames the file, the inode stays) with a fingerprint of the
file's first bytes (a reused inode starts again from 0). A line still being written (no newline yet) waits for the
next run. On the GPU host, refresh.sh runs this every 5 minutes, then moves the spool to
s3://<audit bucket>/scoring-audit/<instance id>/ (Object Lock: each chunk is a new object, never overwritten); a
failed upload stays in the spool for the next run.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

STATE = "state.json"
BLOCK = 32 * 2**20  # read at most this much per chunk (a rotated file is at most audit.py's max_bytes)


def _fingerprint(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.sha256(f.read(256)).hexdigest()


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def ship(audit_dir: Path, spool: Path, now: datetime | None = None) -> list[Path]:
    """Writes the new complete lines of every audit*.jsonl as chunks into `spool`; returns the chunks written."""
    now = now or datetime.now(timezone.utc)
    spool.mkdir(parents=True, exist_ok=True)
    state_path = spool / STATE
    old, state, written = _load_state(state_path), {}, []
    for path in sorted(audit_dir.glob("audit*.jsonl")):
        st = path.stat()
        ino, fp = str(st.st_ino), _fingerprint(path)
        seen = old.get(ino) or {}
        offset = seen.get("offset", 0) if seen.get("fingerprint") == fp else 0
        if st.st_size < offset:  # truncated or replaced: start again
            offset = 0
        while offset < st.st_size:
            with path.open("rb") as f:
                f.seek(offset)
                data = f.read(min(BLOCK, st.st_size - offset))
            end = data.rfind(b"\n") + 1
            if end == 0:  # no complete line yet (or one longer than BLOCK: read on to its end)
                if len(data) < BLOCK:
                    break
                with path.open("rb") as f:
                    f.seek(offset)
                    data = f.read()
                end = data.rfind(b"\n") + 1
                if end == 0:
                    break
            day = spool / f"year={now:%Y}" / f"month={now:%m}" / f"day={now:%d}"
            day.mkdir(parents=True, exist_ok=True)
            chunk = day / f"{now:%Y%m%dT%H%M%SZ}-{ino}-{offset}.jsonl.gz"
            tmp = chunk.with_name(chunk.name + ".partial")
            with gzip.open(tmp, "wb") as g:
                g.write(data[:end])
            os.replace(tmp, chunk)
            written.append(chunk)
            offset += end
            state[ino] = {"offset": offset, "fingerprint": fp, "file": path.name}
            _save_state(state_path, {**old, **state})  # after each chunk: a crash never ships a line twice
        state[ino] = {"offset": offset, "fingerprint": fp, "file": path.name}
    _save_state(state_path, state)  # files that are gone are forgotten
    return written


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--audit-dir", type=Path, default=Path("outputs/_scoring"))
    p.add_argument("--spool", type=Path, default=Path("outputs/_scoring/archive"))
    a = p.parse_args(argv)
    chunks = ship(a.audit_dir, a.spool)
    print(f"audit archive: {len(chunks)} new chunk(s) in {a.spool}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
