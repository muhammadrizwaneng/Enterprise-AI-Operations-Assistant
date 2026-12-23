"""Approved, already-indexed production policy documents for this harness."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOCUMENTS_DIR = PROJECT_ROOT / "dataset" / "documents"

# Production RAG (`POST /api/v1/rag/ask`) searches `document_embeddings`.
# These six Markdown files are the currently approved indexed corpus.
APPROVED_INDEXED_DOCUMENTS: tuple[str, ...] = (
    "customer_support_guidelines.md",
    "delivery_policy.md",
    "employee_handbook.md",
    "privacy_policy.md",
    "product_documentation.md",
    "refund_policy.md",
)
