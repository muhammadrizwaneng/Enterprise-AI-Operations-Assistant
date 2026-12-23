"""RAG E2E evaluation runner.

Default path is mock/offline. Live PostgreSQL + Ollama evaluation requires
``RAG_E2E_LIVE=1`` and ``--live``. Production RAG settings/prompts are read,
never written.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from experiments.rag_e2e_eval.abstention import classify_abstention
from experiments.rag_e2e_eval.approved_corpus import APPROVED_INDEXED_DOCUMENTS
from experiments.rag_e2e_eval.dataset import (
    EvalItem,
    load_eval_items,
    validate_dataset_against_sources,
)
from experiments.rag_e2e_eval.metrics import (
    ItemResult,
    RetrievedHit,
    evidence_hit_at_k,
    hit_at_k_chunk,
    hit_at_k_document,
    latency_summary,
    rate,
    serialize_hits,
    source_match,
)

RESULTS_DIR = Path(__file__).resolve().parent / "results"
LIVE_ENV_FLAG = "RAG_E2E_LIVE"
DEFAULT_K_VALUES = (1, 3, 5)


class SearchClient(Protocol):
    def search(
        self,
        query: str,
        *,
        top_k: int,
        min_similarity: float,
    ) -> list[RetrievedHit]:
        ...


class RagClient(Protocol):
    def ask(
        self,
        question: str,
        *,
        top_k: int,
        min_similarity: float,
    ) -> tuple[str, list[RetrievedHit], str, str]:
        """Return answer, sources, model, provider."""
        ...


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


def evaluate_item(
    item: EvalItem,
    *,
    search_client: SearchClient,
    rag_client: RagClient,
    rag_top_k: int,
    rag_min_similarity: float,
    search_api_default_min_similarity: float = 0.0,
    k_values: Sequence[int] = DEFAULT_K_VALUES,
) -> ItemResult:
    result = ItemResult(
        item_id=item.item_id,
        question=item.question,
        answerable=item.answerable,
    )
    try:
        started = _now_ms()
        rag_threshold_hits = search_client.search(
            item.question,
            top_k=rag_top_k,
            min_similarity=rag_min_similarity,
        )
        result.search_latency_ms = round(_now_ms() - started, 2)
        result.search_hits = serialize_hits(rag_threshold_hits)

        started = _now_ms()
        api_default_hits = search_client.search(
            item.question,
            top_k=rag_top_k,
            min_similarity=search_api_default_min_similarity,
        )
        result.search_api_default_latency_ms = round(_now_ms() - started, 2)
        result.search_api_default_hits = serialize_hits(api_default_hits)

        started = _now_ms()
        answer, rag_sources, model, provider = rag_client.ask(
            item.question,
            top_k=rag_top_k,
            min_similarity=rag_min_similarity,
        )
        result.rag_latency_ms = round(_now_ms() - started, 2)
        result.rag_answer = answer
        result.rag_model = model
        result.rag_provider = provider
        result.rag_sources = serialize_hits(rag_sources)

        for k in k_values:
            key = f"@{k}"
            result.retrieval_document_hit_at_k[key] = hit_at_k_document(
                item, rag_threshold_hits, k
            )
            result.retrieval_chunk_hit_at_k[key] = hit_at_k_chunk(
                item, rag_threshold_hits, k
            )
            result.retrieval_evidence_hit_at_k[key] = evidence_hit_at_k(
                item, rag_threshold_hits, k
            )

        result.rag_source_document_match = source_match(item, rag_sources)
        result.rag_source_chunk_match = hit_at_k_chunk(item, rag_sources, len(rag_sources))
        result.rag_source_evidence_match = evidence_hit_at_k(
            item, rag_sources, len(rag_sources)
        )

        if not item.answerable:
            result.unanswerable_retrieval_nonempty = bool(rag_threshold_hits)
            abstained, kind = classify_abstention(
                answer=answer,
                source_count=len(rag_sources),
            )
            result.abstained = abstained
            result.abstention_kind = kind
        else:
            abstained, kind = classify_abstention(
                answer=answer,
                source_count=len(rag_sources),
            )
            # Record accidental refusals; do not treat them as success.
            result.abstained = abstained
            result.abstention_kind = kind
    except Exception as exc:  # noqa: BLE001 - eval harness must capture per-item failures
        result.error = f"{type(exc).__name__}: {exc}"
    return result


def aggregate_results(
    items: Sequence[EvalItem],
    results: Sequence[ItemResult],
    *,
    k_values: Sequence[int] = DEFAULT_K_VALUES,
) -> dict[str, object]:
    by_id = {item.item_id: item for item in items}
    answerable = [row for row in results if row.answerable and row.error is None]
    unanswerable = [row for row in results if (not row.answerable) and row.error is None]
    errors = [row for row in results if row.error]

    retrieval_doc = {
        f"@{k}": rate(row.retrieval_document_hit_at_k.get(f"@{k}") for row in answerable)
        for k in k_values
    }
    retrieval_chunk = {
        f"@{k}": rate(row.retrieval_chunk_hit_at_k.get(f"@{k}") for row in answerable)
        for k in k_values
    }
    retrieval_evidence = {
        f"@{k}": rate(row.retrieval_evidence_hit_at_k.get(f"@{k}") for row in answerable)
        for k in k_values
    }

    return {
        "item_count": len(results),
        "answerable_count": sum(1 for item in items if item.answerable),
        "unanswerable_count": sum(1 for item in items if not item.answerable),
        "error_count": len(errors),
        "error_ids": [row.item_id for row in errors],
        "retrieval_document_hit_at_k": retrieval_doc,
        "retrieval_chunk_hit_at_k": retrieval_chunk,
        "retrieval_evidence_hit_at_k": retrieval_evidence,
        "rag_source_document_match_rate": rate(
            row.rag_source_document_match for row in answerable
        ),
        "rag_source_chunk_match_rate": rate(
            row.rag_source_chunk_match for row in answerable
        ),
        "rag_source_evidence_match_rate": rate(
            row.rag_source_evidence_match for row in answerable
        ),
        "answerable_abstention_rate": rate(row.abstained for row in answerable),
        "unanswerable_abstention_rate": rate(row.abstained for row in unanswerable),
        "unanswerable_retrieval_nonempty_rate": rate(
            row.unanswerable_retrieval_nonempty for row in unanswerable
        ),
        "unanswerable_hard_gate_count": sum(
            1 for row in unanswerable if row.abstention_kind == "hard_gate"
        ),
        "unanswerable_heuristic_refusal_count": sum(
            1 for row in unanswerable if row.abstention_kind == "heuristic_refusal"
        ),
        "search_latency": latency_summary(
            [row.search_latency_ms for row in results if row.search_latency_ms is not None]
        ),
        "search_api_default_latency": latency_summary(
            [
                row.search_api_default_latency_ms
                for row in results
                if row.search_api_default_latency_ms is not None
            ]
        ),
        "rag_latency": latency_summary(
            [row.rag_latency_ms for row in results if row.rag_latency_ms is not None]
        ),
        "scored_item_ids": [row.item_id for row in results if row.item_id in by_id],
    }


def run_evaluation(
    *,
    search_client: SearchClient,
    rag_client: RagClient,
    rag_top_k: int,
    rag_min_similarity: float,
    items: Sequence[EvalItem] | None = None,
    mode: str = "mock",
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    validate_dataset_against_sources()
    eval_items = list(items) if items is not None else load_eval_items()
    results = [
        evaluate_item(
            item,
            search_client=search_client,
            rag_client=rag_client,
            rag_top_k=rag_top_k,
            rag_min_similarity=rag_min_similarity,
        )
        for item in eval_items
    ]
    payload: dict[str, object] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "approved_indexed_documents": list(APPROVED_INDEXED_DOCUMENTS),
        "rag_top_k": rag_top_k,
        "rag_min_similarity": rag_min_similarity,
        "search_api_default_min_similarity": 0.0,
        "notes": [
            "LLM answers are stored for inspection only.",
            "No exact expected-answer string matching is performed.",
            "Hit@k uses RAG retrieval thresholds (top_k / min_similarity).",
        ],
        "summary": aggregate_results(eval_items, results),
        "items": [asdict(row) for row in results],
    }
    if extra:
        payload["runtime"] = extra
    return payload


def write_results(payload: dict[str, object], path: Path | None = None) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    target = path or (RESULTS_DIR / "latest_results.json")
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return target


def live_eval_enabled() -> bool:
    return os.environ.get(LIVE_ENV_FLAG, "").strip() == "1"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run isolated RAG E2E evaluation")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Evaluate against live PostgreSQL + Ollama. Requires RAG_E2E_LIVE=1.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional results JSON path (defaults to results/latest_results.json).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.live:
        raise SystemExit(
            "Refusing to run live services by default. "
            "Use mocked tests for offline checks, or pass --live with RAG_E2E_LIVE=1."
        )
    if not live_eval_enabled():
        raise SystemExit(
            f"Live evaluation is opt-in. Set {LIVE_ENV_FLAG}=1 to call PostgreSQL/Ollama."
        )

    from experiments.rag_e2e_eval.live import LiveRagClient, LiveSearchClient, inspect_live_runtime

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

    output = write_results(payload, args.output)
    print(f"Wrote {output}")
    print(json.dumps(payload["summary"], indent=2))
    return 0 if payload["summary"]["error_count"] == 0 else 1  # type: ignore[index]


if __name__ == "__main__":
    raise SystemExit(main())
