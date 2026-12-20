"""FR-API-03, NFR-11: the audit log (feature vectors, logits, rules versions, ALLOW explanations) reaches the audit
bucket: argus_api.audit_archive writes the new complete lines as gzip chunks, each line exactly once, across rotations."""
from __future__ import annotations

import gzip
import json
import os
from datetime import datetime, timezone

from argus_api.audit import AuditLog
from argus_api.audit_archive import ship

NOW = datetime(2026, 12, 20, 10, 30, tzinfo=timezone.utc)


def shipped(spool) -> list[str]:
    """Every line in the spool's chunks, in the order they were written."""
    out = []
    for chunk in sorted(spool.rglob("*.jsonl.gz"), key=lambda p: (p.name.split("-")[1], int(p.name.split("-")[2].split(".")[0]))):
        out += gzip.decompress(chunk.read_bytes()).decode().splitlines()
    return out


def test_new_lines_are_shipped_once_each_and_a_half_written_line_waits(tmp_path):
    audit, spool = tmp_path / "audit.jsonl", tmp_path / "archive"
    audit.write_text('{"n": 1}\n{"n": 2}\n{"n": 3', encoding="utf-8")      # the last line is still being written
    first = ship(tmp_path, spool, NOW)
    assert len(first) == 1 and shipped(spool) == ['{"n": 1}', '{"n": 2}']
    assert first[0].relative_to(spool).parts[:3] == ("year=2026", "month=12", "day=20")
    assert ship(tmp_path, spool, NOW) == []                                    # nothing new: no empty chunk
    with audit.open("a", encoding="utf-8") as f:
        f.write('}\n{"n": 4}\n')
    ship(tmp_path, spool, NOW)
    assert shipped(spool) == ['{"n": 1}', '{"n": 2}', '{"n": 3}', '{"n": 4}']
    assert not list(spool.rglob("*.partial"))


def test_a_rotation_neither_repeats_nor_loses_a_line(tmp_path):
    """audit.py renames a full file (same inode) and starts a new one: both are followed."""
    log, spool = AuditLog(tmp_path / "audit.jsonl", max_bytes=300), tmp_path / "archive"
    for i in range(3):
        log.explanation(f"t{i}", "ALLOW explanation, written after the reply", "llm", 120)
    ship(tmp_path, spool, NOW)
    for i in range(3, 9):                                                      # rotates at least once
        log.explanation(f"t{i}", "ALLOW explanation, written after the reply", "llm", 120)
    assert len(log.files()) > 1
    ship(tmp_path, spool, NOW)
    ids = [json.loads(line)["transaction_id"] for line in shipped(spool)]
    assert sorted(ids) == [f"t{i}" for i in range(9)]                        # every record once, none twice


def test_a_new_file_on_a_reused_inode_starts_from_the_beginning(tmp_path):
    audit, spool = tmp_path / "audit.jsonl", tmp_path / "archive"
    audit.write_text('{"old": 1}\n{"old": 2}\n', encoding="utf-8")
    ship(tmp_path, spool, NOW)
    state = json.loads((spool / "state.json").read_text())
    ino = str(audit.stat().st_ino)
    assert state[ino]["offset"] == audit.stat().st_size
    audit.write_text('{"new": 1}\n{"new": 2}\n{"new": 3}\n', encoding="utf-8")   # same inode, other content
    ship(tmp_path, spool, NOW)
    assert shipped(spool)[-3:] == ['{"new": 1}', '{"new": 2}', '{"new": 3}']


def test_files_that_are_gone_are_forgotten_and_other_files_are_ignored(tmp_path):
    spool = tmp_path / "archive"
    (tmp_path / "audit-20261219T000000000000.jsonl").write_text('{"r": 1}\n', encoding="utf-8")
    (tmp_path / "drift").mkdir()
    (tmp_path / "drift" / "2026-12-20.json").write_text("{}", encoding="utf-8")
    ship(tmp_path, spool, NOW)
    assert shipped(spool) == ['{"r": 1}']
    os.remove(tmp_path / "audit-20261219T000000000000.jsonl")
    ship(tmp_path, spool, NOW)
    assert json.loads((spool / "state.json").read_text()) == {}
