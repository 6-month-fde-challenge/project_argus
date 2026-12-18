"""Stage 0c - PII redaction, de-duplication and the leak audit of every free-text training set (DR-01, DR-03).

  redact   Presidio (spaCy NER for PERSON + the Indian recognisers of argus_ft.pii: UPI id, PAN, Aadhaar, IFSC, +91
           phone, Luhn card numbers, e-mail, long digit runs) over the CPT documents, the gold explanations and the
           DPO chosen / rejected explanations. Each finding becomes <ENTITY>.
  dedup    MinHash LSH near-duplicate removal on the CPT corpus (Jaccard >= redact.dedup.threshold over word
           shingles; the first document in id order is kept). Gold and DPO rows are one per transaction: their exact
           duplicate texts are only counted (they are templated explanations by design).
  tokens   token counts per corpus (teacher tokenizer), before and after.
  audit    redact.audit_docs texts sampled (seeded) from the redacted output are scanned again with every pattern
           and the PERSON recogniser; any leak fails the run.

Outputs: redact/{cpt,gold,dpo}/part-00000.jsonl.gz (what every later stage trains on - see Ctx.redacted) and
redact/report.json. Free text never appears in the report: only counts.
"""
from __future__ import annotations

import gzip
import json
import random
import re
from collections import Counter
from pathlib import Path

from .. import data as D
from ..pii import DEFAULT_ENTITIES, Redactor, leaks

WORD = re.compile(r"\w+")


# ---------------------------------------------------------------- de-duplication

def shingles(text: str, n: int) -> set[str]:
    words = WORD.findall(text.lower())
    return {" ".join(words[i : i + n]) for i in range(max(1, len(words) - n + 1))}


def dedup_minhash(docs: list[dict], threshold: float, num_perm: int, shingle_words: int, seed: int = 1,
                  text_key: str = "text", id_key: str = "document_id") -> tuple[list[dict], list[dict]]:
    """-> (kept, removed). A document is removed when its estimated Jaccard similarity with an already kept one
    reaches `threshold`; `removed` rows carry the id of the kept document they duplicate."""
    from datasketch import MinHash, MinHashLSH

    lsh = MinHashLSH(threshold=threshold, num_perm=num_perm)
    kept, removed = [], []
    for d in sorted(docs, key=lambda d: d[id_key]):
        m = MinHash(num_perm=num_perm, seed=seed)
        m.update_batch([s.encode("utf-8") for s in shingles(d[text_key], shingle_words)])
        hits = lsh.query(m)
        if hits:
            removed.append({id_key: d[id_key], "duplicate_of": sorted(hits)[0]})
            continue
        lsh.insert(d[id_key], m)
        kept.append(d)
    return kept, removed


# ---------------------------------------------------------------- redaction of each corpus

class _Cached:
    """Templated explanations repeat thousands of times: analyse each distinct text once."""

    def __init__(self, redactor: Redactor):
        self.redactor, self.cache, self.entities = redactor, {}, Counter()

    def __call__(self, text: str) -> str:
        if text not in self.cache:
            self.cache[text] = self.redactor.redact(text)
        out, found = self.cache[text]
        self.entities.update(f.entity for f in found)
        return out


def redact_answer(raw: str, redact) -> str:
    """A DPO chosen / rejected answer: JSON with an explanation (only that is free text); else the whole string."""
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return redact(raw)
    if not isinstance(obj, dict) or not isinstance(obj.get("explanation"), str):
        return redact(raw)
    new = redact(obj["explanation"])
    if new == obj["explanation"]:
        return raw  # unchanged: keep the original bytes
    return json.dumps({**obj, "explanation": new}, ensure_ascii=False, separators=(",", ":"))


def _explanation(answer: str) -> str:
    try:
        obj = json.loads(answer)
        return obj["explanation"] if isinstance(obj, dict) and isinstance(obj.get("explanation"), str) else answer
    except (TypeError, ValueError):
        return answer


def write_jsonl_gz(folder: Path, rows: list[dict]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.jsonl.gz"):
        old.unlink()
    path = folder / "part-00000.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return path


def _tokens(tokenizer, texts: list[str]) -> int:
    total = 0
    for i in range(0, len(texts), 256):
        total += sum(len(x) for x in tokenizer(texts[i : i + 256], add_special_tokens=False)["input_ids"])
    return total


def run(ctx) -> dict:
    cfg = ctx.cfg
    c = cfg.get("redact") or {}
    dd = c.get("dedup") or {}
    threshold = float(c.get("score_threshold", 0.5))
    redactor = Redactor(entities=c.get("entities") or DEFAULT_ENTITIES, score_threshold=threshold,
                        spacy_model=c.get("spacy_model", "en_core_web_lg"), allow_list=c.get("allow_list") or ())
    redact = _Cached(redactor)
    root = Path(cfg.data_dir) / "training"
    raw = {name: D.read_jsonl_gz(root / name / "train") for name in ("cpt", "gold", "dpo")}

    # ---- CPT: redact, then de-duplicate (near-duplicates are judged on what is actually trained on)
    progress = ctx.events.progress("redacting cpt")
    cpt = []
    for i, d in enumerate(raw["cpt"], 1):
        cpt.append({**d, "text": redact(d["text"])})
        progress(i, len(raw["cpt"]))
    cpt_kept, cpt_removed = dedup_minhash(cpt, float(dd.get("threshold", 0.85)), int(dd.get("num_perm", 128)),
                                          int(dd.get("shingle_words", 5)), seed=cfg.seed)

    # ---- gold explanations and DPO answers
    progress = ctx.events.progress("redacting gold + dpo")
    total = len(raw["gold"]) + len(raw["dpo"])
    gold = []
    for i, r in enumerate(raw["gold"], 1):
        target = r.get("target") or {}
        gold.append({**r, "target": {**target, "explanation": redact(target.get("explanation") or "")}})
        progress(i, total)
    dpo = []
    for i, r in enumerate(raw["dpo"], len(gold) + 1):
        dpo.append({**r, "chosen": redact_answer(r["chosen"], redact), "rejected": redact_answer(r["rejected"], redact)})
        progress(i, total)

    for name, rows in (("cpt", cpt_kept), ("gold", gold), ("dpo", dpo)):
        write_jsonl_gz(ctx.run_dir / "redact" / name, rows)

    # ---- token counts (teacher tokenizer)
    texts = {
        "cpt": ([d["text"] for d in raw["cpt"]], [d["text"] for d in cpt_kept]),
        "gold": ([(r.get("target") or {}).get("explanation") or "" for r in raw["gold"]],
                 [r["target"]["explanation"] for r in gold]),
        "dpo": ([_explanation(a) for r in raw["dpo"] for a in (r["chosen"], r["rejected"])],
                [_explanation(a) for r in dpo for a in (r["chosen"], r["rejected"])]),
    }
    tok = ctx.tokenizer
    tokens = {name: {"before": _tokens(tok, b), "after": _tokens(tok, a)} for name, (b, a) in texts.items()}

    # ---- audit: a seeded sample of the redacted output, scanned again; any leak fails the run
    pool = [("cpt", t) for t in texts["cpt"][1]] + [("gold", t) for t in texts["gold"][1]] + \
           [("dpo", t) for t in texts["dpo"][1]]
    n_audit = min(int(c.get("audit_docs", 1000)), len(pool))
    sample = random.Random(cfg.seed).sample(pool, n_audit)
    found = Counter()
    leaking = Counter()
    for corpus, text in sample:
        hits = leaks(text, redactor if "PERSON" in redactor.entities else None, threshold, redactor.allow_list)
        if hits:
            leaking[corpus] += 1
            found.update(h["entity"] for h in hits)
    audit = {"docs": n_audit, "leaking_docs": sum(leaking.values()), "by_corpus": dict(leaking),
             "by_entity": dict(found), "passed": not leaking}

    source = {d["document_id"]: d.get("source_kind") for d in cpt}
    report = {
        "engine": {"presidio": True, "spacy_model": redactor.spacy_model, "entities": redactor.entities,
                   "score_threshold": threshold, "allow_list": len(redactor.allow_list), "tokenizer": ctx.teacher_model},
        "redacted": {"entities": dict(redact.entities), "distinct_texts_analysed": len(redact.cache),
                     "changed": {name: sum(1 for b, a in zip(*texts[name]) if b != a) if name != "cpt" else
                                 sum(1 for d0, d1 in zip(raw["cpt"], cpt) if d0["text"] != d1["text"])
                                 for name in texts}},
        "dedup": {"corpus": "cpt", "method": "MinHash LSH over word shingles",
                  "threshold": float(dd.get("threshold", 0.85)), "num_perm": int(dd.get("num_perm", 128)),
                  "shingle_words": int(dd.get("shingle_words", 5)), "before": len(cpt), "after": len(cpt_kept),
                  "removed": len(cpt_removed),
                  "removed_by_source": dict(Counter(source[r["document_id"]] for r in cpt_removed)),
                  "exact_duplicate_texts": {"gold": len(texts["gold"][1]) - len(set(texts["gold"][1])),
                                            "dpo": len(texts["dpo"][1]) - len(set(texts["dpo"][1]))}},
        "documents": {"cpt": len(cpt_kept), "gold": len(gold), "dpo": len(dpo)},
        "tokens": tokens,
        "audit": audit,
    }
    ctx.save_json("redact/report.json", report)
    ctx.events.emit("metric", name="redaction_audit_leaks", value=audit["leaking_docs"])
    if not audit["passed"]:
        raise RuntimeError(f"PII audit failed: {audit['leaking_docs']} of {n_audit} sampled redacted texts still "
                           f"contain identifiers ({audit['by_entity']}); see redact/report.json")
    return report
