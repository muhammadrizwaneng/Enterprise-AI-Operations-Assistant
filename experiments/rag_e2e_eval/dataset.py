"""Load and validate the isolated RAG E2E evaluation dataset."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from experiments.embeddings.chunking import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    chunk_text,
    load_markdown_documents,
)
from experiments.rag_e2e_eval.approved_corpus import (
    APPROVED_INDEXED_DOCUMENTS,
    DOCUMENTS_DIR,
)

DATASET_PATH = Path(__file__).resolve().parent / "dataset.json"


@dataclass(frozen=True, slots=True)
class ChunkRef:
    document_name: str
    chunk_index: int

    def key(self) -> tuple[str, int]:
        return (self.document_name, self.chunk_index)

    def label(self) -> str:
        return f"{self.document_name}#{self.chunk_index}"


@dataclass(frozen=True, slots=True)
class EvalItem:
    item_id: str
    question: str
    answerable: bool
    expected_documents: tuple[str, ...]
    expected_chunks: tuple[ChunkRef, ...]
    evidence_snippets: tuple[str, ...]
    unanswerable_reason: str = ""


def _parse_item(raw: dict) -> EvalItem:
    chunks = tuple(
        ChunkRef(
            document_name=str(chunk["document_name"]),
            chunk_index=int(chunk["chunk_index"]),
        )
        for chunk in raw.get("expected_chunks", [])
    )
    return EvalItem(
        item_id=str(raw["id"]),
        question=str(raw["question"]).strip(),
        answerable=bool(raw["answerable"]),
        expected_documents=tuple(str(name) for name in raw.get("expected_documents", [])),
        expected_chunks=chunks,
        evidence_snippets=tuple(str(snippet) for snippet in raw.get("evidence_snippets", [])),
        unanswerable_reason=str(raw.get("unanswerable_reason", "")),
    )


def load_eval_items(path: Path | None = None) -> list[EvalItem]:
    payload = json.loads((path or DATASET_PATH).read_text(encoding="utf-8"))
    items = [_parse_item(raw) for raw in payload["items"]]
    if not items:
        raise ValueError("Evaluation dataset is empty")
    ids = [item.item_id for item in items]
    if len(ids) != len(set(ids)):
        raise ValueError("Evaluation dataset contains duplicate item ids")
    return items


EVAL_ITEMS = load_eval_items()


def _source_texts() -> dict[str, str]:
    loaded = dict(load_markdown_documents(DOCUMENTS_DIR))
    missing = [name for name in APPROVED_INDEXED_DOCUMENTS if name not in loaded]
    extra = [name for name in loaded if name not in APPROVED_INDEXED_DOCUMENTS]
    if missing or extra:
        raise ValueError(
            "Approved document set does not match dataset/documents/: "
            f"missing={missing} extra={extra}"
        )
    return loaded


def _local_chunks() -> dict[tuple[str, int], str]:
    mapping: dict[tuple[str, int], str] = {}
    for document_name, text in _source_texts().items():
        for chunk in chunk_text(
            text,
            chunk_size=DEFAULT_CHUNK_SIZE,
            chunk_overlap=DEFAULT_CHUNK_OVERLAP,
            document_name=document_name,
        ):
            mapping[(document_name, chunk.chunk_index)] = chunk.chunk_text
    return mapping


def validate_dataset_against_sources(items: list[EvalItem] | None = None) -> None:
    """Fail if ground-truth documents/chunks/evidence are not in the approved sources."""
    items = items if items is not None else load_eval_items()
    sources = _source_texts()
    chunks = _local_chunks()
    approved = set(APPROVED_INDEXED_DOCUMENTS)

    for item in items:
        if not item.question:
            raise ValueError(f"{item.item_id}: question is empty")
        if item.answerable:
            if not item.expected_documents:
                raise ValueError(f"{item.item_id}: answerable item needs expected documents")
            if not item.expected_chunks:
                raise ValueError(f"{item.item_id}: answerable item needs expected chunks")
            if not item.evidence_snippets:
                raise ValueError(f"{item.item_id}: answerable item needs evidence snippets")
            unknown_docs = [name for name in item.expected_documents if name not in approved]
            if unknown_docs:
                raise ValueError(f"{item.item_id}: documents not approved/indexed: {unknown_docs}")
            source_blob = "\n".join(sources[name] for name in item.expected_documents)
            if not any(snippet in source_blob for snippet in item.evidence_snippets):
                raise ValueError(
                    f"{item.item_id}: none of the evidence snippets appear in expected source documents"
                )
            for chunk in item.expected_chunks:
                if chunk.document_name not in item.expected_documents:
                    raise ValueError(
                        f"{item.item_id}: chunk {chunk.label()} is outside expected documents"
                    )
                text = chunks.get(chunk.key())
                if text is None:
                    raise ValueError(f"{item.item_id}: expected chunk {chunk.label()} does not exist")
                if not any(snippet in text for snippet in item.evidence_snippets):
                    raise ValueError(
                        f"{item.item_id}: expected chunk {chunk.label()} does not contain evidence"
                    )
        else:
            if item.expected_documents or item.expected_chunks or item.evidence_snippets:
                raise ValueError(
                    f"{item.item_id}: unanswerable items must not declare source/evidence ground truth"
                )
            if not item.unanswerable_reason:
                raise ValueError(f"{item.item_id}: unanswerable item needs a reason")
            corpus = "\n".join(sources.values()).lower()
            # Guard against accidentally labeling a documented fact as unanswerable.
            forbidden_needles = (
                "ceo personal",
                "q3 2026",
                "cloud region",
                "cash out",
                "cash-out",
            )
            if item.item_id.startswith("U") and any(needle in corpus for needle in forbidden_needles):
                raise ValueError(
                    f"{item.item_id}: corpus unexpectedly contains an unanswerable needle"
                )
