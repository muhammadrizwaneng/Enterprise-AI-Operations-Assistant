"""Live adapters around production SemanticSearchService and RAGService.

Imported only for explicit opt-in live evaluation. Does not change prompts,
settings, ingestion, or API behavior.
"""

from __future__ import annotations

from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.document_embedding import DocumentEmbedding
from app.services.rag import RAGService
from app.services.semantic_search import SemanticSearchService
from experiments.rag_e2e_eval.approved_corpus import APPROVED_INDEXED_DOCUMENTS
from experiments.rag_e2e_eval.metrics import RetrievedHit


def inspect_live_runtime() -> dict[str, object]:
    settings = get_settings()
    with SessionLocal() as db:
        rows = db.execute(
            select(
                DocumentEmbedding.document_name,
                func.count().label("chunks"),
            ).group_by(DocumentEmbedding.document_name)
        ).all()
    indexed = {str(name): int(count) for name, count in rows}
    approved = set(APPROVED_INDEXED_DOCUMENTS)
    indexed_names = set(indexed)
    if indexed_names != approved:
        raise RuntimeError(
            "Live document_embeddings corpus does not match the approved indexed set: "
            f"indexed={sorted(indexed_names)} approved={sorted(approved)}"
        )
    return {
        "rag_top_k": settings.rag_top_k,
        "rag_min_similarity": settings.rag_min_similarity,
        "rag_temperature": settings.rag_temperature,
        "rag_neighbor_expansion_enabled": settings.rag_neighbor_expansion_enabled,
        "embedding_model": settings.embedding_model,
        "llm_model": settings.llm_model,
        "indexed_chunk_counts": indexed,
        "indexed_chunk_total": sum(indexed.values()),
    }


def _to_hits(results: list) -> list[RetrievedHit]:
    return [
        RetrievedHit(
            document_name=item.document_name,
            chunk_index=item.chunk_index,
            chunk_text=item.chunk_text,
            similarity=float(item.similarity),
            distance=float(item.distance),
        )
        for item in results
    ]


class LiveSearchClient:
    def __init__(self) -> None:
        self._db = SessionLocal()
        self._service = SemanticSearchService(self._db)

    def search(
        self,
        query: str,
        *,
        top_k: int,
        min_similarity: float,
    ) -> list[RetrievedHit]:
        response = self._service.search(
            query,
            top_k=top_k,
            min_similarity=min_similarity,
        )
        return _to_hits(list(response.results))

    def close(self) -> None:
        self._db.close()


class LiveRagClient:
    def __init__(self) -> None:
        self._db = SessionLocal()
        self._service = RAGService(self._db)

    def ask(
        self,
        question: str,
        *,
        top_k: int,
        min_similarity: float,
    ) -> tuple[str, list[RetrievedHit], str, str]:
        response = self._service.ask(
            question,
            top_k=top_k,
            min_similarity=min_similarity,
        )
        sources = [
            RetrievedHit(
                document_name=source.document_name,
                chunk_index=source.chunk_index,
                chunk_text=source.chunk_text,
                similarity=float(source.similarity),
                distance=float(source.distance),
            )
            for source in response.sources
        ]
        return response.answer, sources, response.model, response.provider

    def close(self) -> None:
        self._db.close()
