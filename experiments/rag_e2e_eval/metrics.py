"""Retrieval, abstention, error, and latency metrics. No exact LLM answer matching."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from experiments.rag_e2e_eval.dataset import ChunkRef, EvalItem


@dataclass(frozen=True, slots=True)
class RetrievedHit:
    document_name: str
    chunk_index: int
    chunk_text: str
    similarity: float
    distance: float

    def key(self) -> tuple[str, int]:
        return (self.document_name, self.chunk_index)

    def label(self) -> str:
        return f"{self.document_name}#{self.chunk_index}"


def hit_at_k_document(item: EvalItem, hits: Sequence[RetrievedHit], k: int) -> bool | None:
    if not item.answerable:
        return None
    expected = set(item.expected_documents)
    return any(hit.document_name in expected for hit in hits[:k])


def hit_at_k_chunk(item: EvalItem, hits: Sequence[RetrievedHit], k: int) -> bool | None:
    if not item.answerable:
        return None
    expected = {chunk.key() for chunk in item.expected_chunks}
    return any(hit.key() in expected for hit in hits[:k])


def evidence_hit_at_k(item: EvalItem, hits: Sequence[RetrievedHit], k: int) -> bool | None:
    if not item.answerable:
        return None
    snippets = item.evidence_snippets
    return any(
        any(snippet in hit.chunk_text for snippet in snippets) for hit in hits[:k]
    )


def source_match(item: EvalItem, hits: Sequence[RetrievedHit]) -> bool | None:
    """True when RAG/search sources include an expected document."""
    return hit_at_k_document(item, hits, k=len(hits) if hits else 0)


def percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def latency_summary(values_ms: Sequence[float]) -> dict[str, float | None]:
    if not values_ms:
        return {"count": 0, "mean_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None}
    return {
        "count": len(values_ms),
        "mean_ms": round(statistics.fmean(values_ms), 2),
        "p50_ms": round(percentile(values_ms, 50) or 0.0, 2),
        "p95_ms": round(percentile(values_ms, 95) or 0.0, 2),
        "max_ms": round(max(values_ms), 2),
    }


def rate(flags: Iterable[bool | None]) -> float | None:
    scored = [flag for flag in flags if flag is not None]
    if not scored:
        return None
    return round(sum(1 for flag in scored if flag) / len(scored), 4)


@dataclass(slots=True)
class ItemResult:
    item_id: str
    question: str
    answerable: bool
    search_hits: list[dict[str, object]] = field(default_factory=list)
    search_api_default_hits: list[dict[str, object]] = field(default_factory=list)
    rag_sources: list[dict[str, object]] = field(default_factory=list)
    rag_answer: str | None = None
    rag_model: str | None = None
    rag_provider: str | None = None
    retrieval_document_hit_at_k: dict[str, bool | None] = field(default_factory=dict)
    retrieval_chunk_hit_at_k: dict[str, bool | None] = field(default_factory=dict)
    retrieval_evidence_hit_at_k: dict[str, bool | None] = field(default_factory=dict)
    rag_source_document_match: bool | None = None
    rag_source_chunk_match: bool | None = None
    rag_source_evidence_match: bool | None = None
    unanswerable_retrieval_nonempty: bool | None = None
    abstained: bool | None = None
    abstention_kind: str | None = None
    search_latency_ms: float | None = None
    search_api_default_latency_ms: float | None = None
    rag_latency_ms: float | None = None
    error: str | None = None


def serialize_hits(hits: Sequence[RetrievedHit]) -> list[dict[str, object]]:
    return [
        {
            "document_name": hit.document_name,
            "chunk_index": hit.chunk_index,
            "similarity": hit.similarity,
            "distance": hit.distance,
            "label": hit.label(),
        }
        for hit in hits
    ]


def expected_chunk_labels(chunks: Sequence[ChunkRef]) -> list[str]:
    return [chunk.label() for chunk in chunks]
