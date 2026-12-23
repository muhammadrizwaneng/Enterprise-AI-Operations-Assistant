"""Opt-in live RAG E2E evaluation against PostgreSQL + Ollama.

Skipped unless RAG_E2E_LIVE=1 so the default pytest run does not call
external services for this harness.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RAG_E2E_LIVE", "").strip() != "1",
    reason="Live RAG E2E evaluation is opt-in via RAG_E2E_LIVE=1",
)


def test_live_runtime_uses_approved_indexed_corpus_only():
    from experiments.rag_e2e_eval.approved_corpus import APPROVED_INDEXED_DOCUMENTS
    from experiments.rag_e2e_eval.live import inspect_live_runtime

    runtime = inspect_live_runtime()
    assert set(runtime["indexed_chunk_counts"]) == set(APPROVED_INDEXED_DOCUMENTS)
    assert runtime["indexed_chunk_total"] > 0


def test_live_eval_runs_current_search_and_rag_without_exact_answer_matching():
    from experiments.rag_e2e_eval.live import LiveRagClient, LiveSearchClient, inspect_live_runtime
    from experiments.rag_e2e_eval.runner import run_evaluation, write_results

    runtime = inspect_live_runtime()
    search_client = LiveSearchClient()
    rag_client = LiveRagClient()
    try:
        payload = run_evaluation(
            search_client=search_client,
            rag_client=rag_client,
            rag_top_k=int(runtime["rag_top_k"]),
            rag_min_similarity=float(runtime["rag_min_similarity"]),
            mode="live",
            extra=runtime,
        )
    finally:
        search_client.close()
        rag_client.close()

    write_results(payload)
    summary = payload["summary"]
    assert summary["item_count"] >= 8
    assert "retrieval_document_hit_at_k" in summary
    assert "unanswerable_abstention_rate" in summary
    assert "rag_latency" in summary
    for row in payload["items"]:
        assert "expected_answer" not in row
