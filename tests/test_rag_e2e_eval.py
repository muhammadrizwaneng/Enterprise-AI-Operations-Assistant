"""Fast mocked tests for the isolated RAG E2E evaluation harness."""

from __future__ import annotations

import json
from pathlib import Path

from experiments.rag_e2e_eval.abstention import classify_abstention
from experiments.rag_e2e_eval.dataset import load_eval_items, validate_dataset_against_sources
from experiments.rag_e2e_eval.metrics import (
    RetrievedHit,
    evidence_hit_at_k,
    hit_at_k_chunk,
    hit_at_k_document,
    latency_summary,
)
from experiments.rag_e2e_eval.runner import run_evaluation, write_results
from app.services.rag import INSUFFICIENT_RETRIEVAL_ANSWER


def _hit(
    document_name: str,
    chunk_index: int,
    text: str,
    similarity: float = 0.81,
) -> RetrievedHit:
    return RetrievedHit(
        document_name=document_name,
        chunk_index=chunk_index,
        chunk_text=text,
        similarity=similarity,
        distance=1.0 - similarity,
    )


class FakeSearchClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, float]] = []

    def search(self, query: str, *, top_k: int, min_similarity: float) -> list[RetrievedHit]:
        self.calls.append((query, top_k, min_similarity))
        if "refund" in query.lower() or "calendar days" in query.lower():
            return [
                _hit("refund_policy.md", 1, "within **30 calendar days** of the delivery date.")
            ][:top_k]
        if min_similarity >= 0.5 and "ceo" in query.lower():
            return []
        return [_hit("employee_handbook.md", 0, "This handbook introduces company culture.")][:top_k]


class FakeRagClient:
    def ask(
        self,
        question: str,
        *,
        top_k: int,
        min_similarity: float,
    ) -> tuple[str, list[RetrievedHit], str, str]:
        if "ceo" in question.lower() or "revenue" in question.lower() or "cloud region" in question.lower() or "cash out" in question.lower():
            return INSUFFICIENT_RETRIEVAL_ANSWER, [], "", ""
        sources = [
            _hit("refund_policy.md", 1, "within **30 calendar days** of the delivery date.")
        ]
        # Wording is intentionally different from any source sentence.
        return "Customers can ask for money back inside the stated window.", sources, "mock", "mock"


def test_dataset_contains_answerable_and_unanswerable_items():
    items = load_eval_items()
    assert any(item.answerable for item in items)
    assert any(not item.answerable for item in items)
    assert all(not hasattr(item, "expected_answer") for item in items)


def test_dataset_ground_truth_matches_approved_source_documents():
    validate_dataset_against_sources()


def test_hit_at_k_and_evidence_metrics():
    item = next(row for row in load_eval_items() if row.item_id == "A1")
    hits = [
        _hit("delivery_policy.md", 0, "ships hardware"),
        _hit("refund_policy.md", 1, "within **30 calendar days** of the delivery date."),
    ]
    assert hit_at_k_document(item, hits, 1) is False
    assert hit_at_k_document(item, hits, 2) is True
    assert hit_at_k_chunk(item, hits, 1) is False
    assert hit_at_k_chunk(item, hits, 2) is True
    assert evidence_hit_at_k(item, hits, 2) is True


def test_unanswerable_metrics_are_not_scored_as_retrieval_hits():
    item = next(row for row in load_eval_items() if row.item_id == "U1")
    hits = [_hit("privacy_policy.md", 0, "privacy")]
    assert hit_at_k_document(item, hits, 5) is None
    assert hit_at_k_chunk(item, hits, 5) is None
    assert evidence_hit_at_k(item, hits, 5) is None


def test_abstention_detects_hard_gate_and_varied_refusal_wording():
    hard, kind = classify_abstention(answer=INSUFFICIENT_RETRIEVAL_ANSWER, source_count=0)
    assert hard is True
    assert kind == "hard_gate"

    varied, kind = classify_abstention(
        answer="The provided documents do not contain the requested executive contact.",
        source_count=2,
    )
    assert varied is True
    assert kind == "heuristic_refusal"

    answered, kind = classify_abstention(
        answer="The CEO mobile number is listed in the handbook.",
        source_count=2,
    )
    assert answered is False
    assert kind is None


def test_mocked_runner_scores_retrieval_abstention_errors_and_latency(tmp_path: Path):
    payload = run_evaluation(
        search_client=FakeSearchClient(),
        rag_client=FakeRagClient(),
        rag_top_k=5,
        rag_min_similarity=0.5,
        mode="mock",
    )
    summary = payload["summary"]
    assert summary["error_count"] == 0
    assert summary["unanswerable_abstention_rate"] == 1.0
    assert summary["search_latency"]["count"] == summary["item_count"]
    assert summary["rag_latency"]["count"] == summary["item_count"]
    # Answers are stored, but scoring must not require a specific LLM sentence.
    a1 = next(row for row in payload["items"] if row["item_id"] == "A1")
    assert a1["rag_answer"] == "Customers can ask for money back inside the stated window."
    assert a1["rag_source_document_match"] is True

    output = write_results(payload, tmp_path / "mock_results.json")
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["mode"] == "mock"


def test_latency_summary_percentiles():
    summary = latency_summary([10.0, 20.0, 30.0, 40.0, 50.0])
    assert summary["count"] == 5
    assert summary["p50_ms"] == 30.0
    assert summary["max_ms"] == 50.0


def test_default_live_runner_refuses_without_opt_in(monkeypatch):
    monkeypatch.delenv("RAG_E2E_LIVE", raising=False)
    from experiments.rag_e2e_eval.runner import main

    try:
        main([])
        raised = False
    except SystemExit as exc:
        raised = True
        assert "live" in str(exc).lower() or "opt-in" in str(exc).lower() or "RAG_E2E_LIVE" in str(exc)
    assert raised is True
