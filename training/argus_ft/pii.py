"""PII redaction of free text before it is trained on (DR-01) and the leak audit that proves it (DR-03).

Detection = Microsoft Presidio: an AnalyzerEngine on spaCy (PERSON, from the NER model) plus the Indian identifier
recognisers below, registered as Presidio PatternRecognizers. One pattern table (PATTERNS) drives both Presidio and
the pure-Python `scan()` the audit uses, so the audit checks the same rules the redaction applies:

    IN_UPI_ID       name@bank                         (a UPI virtual payment address)
    EMAIL_ADDRESS   name@domain.tld
    IN_PAN          ABCDE1234F                        (permanent account number)
    IN_AADHAAR      12 digits, first 2-9, optional separators; Verhoeff check digit -> high score
    IN_IFSC         ABCD0123456                       (bank branch code)
    IN_PHONE        +91 / 0 prefix optional, 10 digits starting 6-9
    CARD_NUMBER     13-19 digits, optional separators; Luhn-valid -> high score
    ACCOUNT_NUMBER  any other run of 10+ digits (bank account / card-like numbers that fail the check digit)

Every match is replaced by `<ENTITY>`; overlapping findings merge into one span (the highest-scoring entity names it).
Redaction runs to a fixed point (at most `max_passes`), so re-analysing a redacted text finds nothing new.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable

PLACEHOLDER = re.compile(r"<[A-Z][A-Z_]*>")


# ---------------------------------------------------------------- check digits

def luhn_ok(digits: str) -> bool:
    """Luhn (mod 10) check of a card number's digits."""
    ds = [int(c) for c in digits if c.isdigit()]
    if len(ds) < 12:
        return False
    total = 0
    for i, d in enumerate(reversed(ds)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_V_D = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
        [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
        [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
        [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_V_P = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
        [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
        [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def verhoeff_ok(digits: str) -> bool:
    """Verhoeff check (the Aadhaar check digit)."""
    ds = [int(c) for c in digits if c.isdigit()]
    if not ds:
        return False
    c = 0
    for i, d in enumerate(reversed(ds)):
        c = _V_D[c][_V_P[i % 8][d]]
    return c == 0


# ---------------------------------------------------------------- patterns

@dataclass(frozen=True)
class Pattern:
    entity: str
    regex: str
    score: float                                    # score without / with a passing validator
    validator: Callable[[str], bool] | None = None
    validated_score: float = 1.0


PATTERNS: tuple[Pattern, ...] = (
    Pattern("EMAIL_ADDRESS", r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+(?![\w-])", 0.9),
    Pattern("IN_UPI_ID", r"(?<![\w.@-])[a-zA-Z0-9][a-zA-Z0-9._-]{1,255}@[a-zA-Z][a-zA-Z0-9]{1,63}(?![\w.@-])", 0.8),
    Pattern("IN_PAN", r"(?<![A-Za-z0-9])[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z](?![A-Za-z0-9])", 0.85),
    Pattern("IN_AADHAAR", r"(?<![\w])[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}(?![\w])", 0.5, verhoeff_ok, 1.0),
    Pattern("IN_IFSC", r"(?<![A-Za-z0-9])[A-Z]{4}0[A-Z0-9]{6}(?![A-Za-z0-9])", 0.85),
    Pattern("IN_PHONE", r"(?<![\w+])(?:\+91[ -]?|91[ -]|0)?[6-9][0-9]{4}[ -]?[0-9]{5}(?![\w])", 0.7),
    Pattern("CARD_NUMBER", r"(?<![\w])[0-9](?:[ -]?[0-9]){12,18}(?![\w])", 0.5, luhn_ok, 1.0),
    Pattern("ACCOUNT_NUMBER", r"(?<![\w])[0-9]{10,}(?![\w])", 0.6),
)
PATTERN_ENTITIES = tuple(p.entity for p in PATTERNS)
DEFAULT_ENTITIES = ("PERSON", *PATTERN_ENTITIES)
_COMPILED = [(p, re.compile(p.regex)) for p in PATTERNS]


@dataclass(frozen=True)
class Finding:
    entity: str
    start: int
    end: int
    score: float


def scan(text: str, entities: Iterable[str] = PATTERN_ENTITIES, min_score: float = 0.0) -> list[Finding]:
    """Pattern findings (no NER) with their validated scores; placeholders never match (they hold no digits/@)."""
    wanted = set(entities)
    out = []
    for p, rx in _COMPILED:
        if p.entity not in wanted:
            continue
        for m in rx.finditer(text):
            score = p.validated_score if p.validator and p.validator(m.group()) else p.score
            if score >= min_score:
                out.append(Finding(p.entity, m.start(), m.end(), score))
    return out


def merge(findings: Iterable[Finding]) -> list[Finding]:
    """Overlapping findings -> one span each, named after the highest-scoring finding in it."""
    spans: list[Finding] = []
    for f in sorted(findings, key=lambda f: (f.start, -f.end)):
        if spans and f.start < spans[-1].end:
            last = spans[-1]
            best = last if last.score >= f.score else f
            spans[-1] = Finding(best.entity, last.start, max(last.end, f.end), max(last.score, f.score))
        else:
            spans.append(f)
    return spans


def apply(text: str, findings: Iterable[Finding]) -> str:
    out, pos = [], 0
    for f in merge(findings):
        out.append(text[pos:f.start])
        out.append(f"<{f.entity}>")
        pos = f.end
    out.append(text[pos:])
    return "".join(out)


# ---------------------------------------------------------------- Presidio

def _presidio_recognizers():
    from presidio_analyzer import Pattern as PPattern
    from presidio_analyzer import PatternRecognizer

    class Validated(PatternRecognizer):
        def __init__(self, p: Pattern):
            super().__init__(supported_entity=p.entity, name=f"argus_{p.entity.lower()}",
                             patterns=[PPattern(p.entity.lower(), p.regex, p.score)], supported_language="en")
            self._p = p

        def validate_result(self, pattern_text: str):  # True -> score 1.0; None -> keep the pattern score
            return True if self._p.validator and self._p.validator(pattern_text) else None

    return [Validated(p) for p in PATTERNS]


class Redactor:
    """Presidio analyzer + the Indian recognisers. `analyze(texts)` -> findings per text; `redact(texts)` -> texts."""

    def __init__(self, entities: Iterable[str] = DEFAULT_ENTITIES, score_threshold: float = 0.5,
                 spacy_model: str = "en_core_web_lg", allow_list: Iterable[str] = (), max_passes: int = 3):
        self.entities = list(entities)
        self.score_threshold = float(score_threshold)
        self.allow_list = sorted(set(allow_list))
        self.max_passes = max_passes
        self.spacy_model = spacy_model
        self._engine = None

    @property
    def engine(self):
        if self._engine is None:
            from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            nlp = NlpEngineProvider(nlp_configuration={
                "nlp_engine_name": "spacy", "models": [{"lang_code": "en", "model_name": self.spacy_model}],
            }).create_engine()
            registry = RecognizerRegistry(supported_languages=["en"])
            registry.load_predefined_recognizers(nlp_engine=nlp, languages=["en"])
            for r in _presidio_recognizers():
                registry.add_recognizer(r)
            self._engine = AnalyzerEngine(registry=registry, nlp_engine=nlp, supported_languages=["en"])
        return self._engine

    def analyze(self, text: str) -> list[Finding]:
        """Presidio findings at the score threshold, plus every pattern match whatever its score (the audit flags any
        pattern match, so redaction must remove them all). Allow-listed text and placeholders are never findings."""
        if not text:
            return []
        results = self.engine.analyze(text=text, language="en", entities=self.entities,
                                      score_threshold=self.score_threshold, allow_list=self.allow_list or None)
        found = [Finding(r.entity_type, r.start, r.end, float(r.score)) for r in results]
        found += scan(text, [e for e in self.entities if e in PATTERN_ENTITIES])
        allowed = set(self.allow_list)
        held = [(m.start(), m.end()) for m in PLACEHOLDER.finditer(text)]
        return [f for f in found if text[f.start:f.end] not in allowed
                and not any(f.start < e and s_ < f.end for s_, e in held)]

    def redact(self, text: str) -> tuple[str, list[Finding]]:
        """-> (redacted text, every finding of every pass). Repeats until a pass finds nothing (max_passes)."""
        everything: list[Finding] = []
        for _ in range(self.max_passes):
            found = self.analyze(text)
            if not found:
                break
            everything += merge(found)
            text = apply(text, found)
        return text, everything


def leaks(text: str, redactor: Redactor | None = None, score_threshold: float = 0.5,
          allow_list: Iterable[str] | None = None) -> list[dict]:
    """The audit of one redacted text: every pattern match (any score) and, with a redactor, every PERSON at the
    redaction threshold. Placeholders are removed first; allow-listed strings (default: the redactor's) are not PII.
    Empty = clean."""
    clean = PLACEHOLDER.sub(" ", text)
    allowed = set(allow_list if allow_list is not None else (redactor.allow_list if redactor else ()))
    found = [{"entity": f.entity, "text": clean[f.start:f.end]} for f in scan(clean)
             if clean[f.start:f.end] not in allowed]
    if redactor is not None and "PERSON" in redactor.entities:
        found += [{"entity": f.entity, "text": clean[f.start:f.end]} for f in redactor.analyze(clean)
                  if f.entity == "PERSON" and f.score >= score_threshold]
    return found
