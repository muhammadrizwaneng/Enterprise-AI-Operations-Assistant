"""Heuristic abstention detection. Does not compare answers to hardcoded expected wording."""

from __future__ import annotations

import re

from app.services.rag import INSUFFICIENT_RETRIEVAL_ANSWER

# Phrase-level refusal cues. Matching is intentionally loose so wording can vary.
_ABSTAIN_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"do not have enough information",
        r"don't have enough information",
        r"not enough information",
        r"insufficient (information|evidence|context|retrieval)",
        r"cannot answer",
        r"can't answer",
        r"unable to answer",
        r"no relevant (information|evidence|context)",
        r"not (found|present|available|mentioned) in the (provided|retrieved|given) (documents|context|sources|excerpts)",
        r"the (provided|retrieved) (documents|context|sources) do not (contain|include|mention)",
        r"i (do not|don't) have (that|this) information",
    )
)


def is_hard_gate_abstention(*, answer: str, source_count: int) -> bool:
    cleaned = (answer or "").strip()
    return source_count == 0 and cleaned == INSUFFICIENT_RETRIEVAL_ANSWER


def is_heuristic_abstention(answer: str) -> bool:
    cleaned = (answer or "").strip()
    if not cleaned:
        return False
    if cleaned == INSUFFICIENT_RETRIEVAL_ANSWER:
        return True
    return any(pattern.search(cleaned) for pattern in _ABSTAIN_PATTERNS)


def classify_abstention(*, answer: str, source_count: int) -> tuple[bool, str | None]:
    if is_hard_gate_abstention(answer=answer, source_count=source_count):
        return True, "hard_gate"
    if is_heuristic_abstention(answer):
        return True, "heuristic_refusal"
    return False, None
