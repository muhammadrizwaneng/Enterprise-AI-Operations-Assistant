#!/usr/bin/env python3
"""Run Dataset A/B TOP_M primary-chunk-scope retrieval ablation."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np

from app.schemas.search import SemanticSearchResult
from experiments.retrieval_eval.evidence_guard import assess_evidence_sufficiency

ROOT = Path(__file__).resolve().parents[3]
EVAL = ROOT / "experiments/retrieval_eval"
INDEX_FILE = EVAL / "step12b_primary_chunk_scope/index/corpus_v2_index.json"
DATASETS = EVAL / "dataset_v2"
OUT_DIR = EVAL / "step12b_primary_chunk_scope/results"
FREEZE_RULE = "Highest mean final-context primary recall; tie-break fewer mean neighbors; require neighbor-needed recall >= 0.95."
CONFIGS = ("BASELINE", "OFF", "BLIND", "HYBRID_CAP2", "TOP_M_1", "TOP_M_2", "TOP_M_3")


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
    return 0.0 if denominator == 0 else float(np.dot(a, b) / denominator)


def embed_query(text: str, client: httpx.Client, base_url: str) -> np.ndarray:
    response = client.post(
        f"{base_url.rstrip('/')}/api/embeddings",
        json={"model": "nomic-embed-text", "prompt": text},
    )
    response.raise_for_status()
    vector = response.json().get("embedding")
    if not isinstance(vector, list) or len(vector) != 768:
        raise RuntimeError("Invalid query embedding")
    return np.asarray(vector, dtype=np.float32)


def load_primary_chunks(items: list[dict], docs_dir: Path) -> dict[str, set[str]]:
    primary = {}
    for item in items:
        labels = set()
        for doc in item["source_documents"]:
            text = (docs_dir / doc).read_text(encoding="utf-8")
            for quote in item["evidence_quotes"]:
                if quote in text:
                    pass
        primary[item["id"]] = labels
    return primary


def map_primary_chunks(
    items: list[dict],
    docs_dir: Path,
    chunks: list[dict],
) -> dict[str, set[str]]:
    mapped = {}
    for item in items:
        labels = set()
        for quote in item["evidence_quotes"]:
            for chunk in chunks:
                if chunk["document_name"] not in item["source_documents"]:
                    continue
                if quote in chunk["chunk_text"]:
                    labels.add(
                        f"{chunk['document_name']}#{chunk['chunk_index']}"
                    )
                    continue
                plain = quote.strip()
                for size in (40, 30, 20):
                    probe = plain[:size]
                    if len(probe) >= size and probe in chunk["chunk_text"]:
                        labels.add(
                            f"{chunk['document_name']}#{chunk['chunk_index']}"
                        )
                        break
        if not labels:
            raise RuntimeError(
                f"{item['id']}: evidence quote could not map to an embedded chunk"
            )
        mapped[item["id"]] = labels
    return mapped


def neighbor_labels(hits: list[dict], max_neighbors: int = 10) -> list[dict]:
    planned = []
    seen = set()
    original = {(h["document_name"], h["chunk_index"]) for h in hits}
    for hit in hits:
        for offset, direction in ((-1, "previous"), (1, "next")):
            key = (hit["document_name"], hit["chunk_index"] + offset)
            if key[1] < 0 or key in original or key in seen:
                continue
            seen.add(key)
            planned.append({
                "document_name": key[0],
                "chunk_index": key[1],
                "direction": direction,
            })
            if len(planned) >= max_neighbors:
                return planned
    return planned


def guard_sufficient(question: str, hits: list[dict]) -> tuple[bool, list[str]]:
    """Call the frozen evidence guard over a top-M isolated hit scope."""
    if not hits:
        return False, ["no_ranked_context"]
    scoped_hits = [
        SemanticSearchResult(
            document_name=h["document_name"],
            chunk_index=h["chunk_index"],
            chunk_text=h["chunk_text"],
            similarity=h["similarity"],
            distance=1.0 - h["similarity"],
        )
        for h in hits
    ]
    result = assess_evidence_sufficiency(question, scoped_hits)
    return result.skip_expansion, list(result.reasons)


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def run_dataset(
    dataset_name: str,
    items: list[dict],
    primary: dict[str, set[str]],
    index_chunks: list[dict],
    vectors: dict[str, np.ndarray],
    client: httpx.Client,
    ollama_url: str,
) -> dict:
    chunk_by_key = {
        f"{c['document_name']}#{c['chunk_index']}": c
        for c in index_chunks
    }

    questions = {}
    for item in items:
        query_vector = embed_query(item["question"], client, ollama_url)
        ranked = []
        for chunk in index_chunks:
            key = f"{chunk['document_name']}#{chunk['chunk_index']}"
            ranked.append({
                "document_name": chunk["document_name"],
                "chunk_index": chunk["chunk_index"],
                "chunk_text": chunk["chunk_text"],
                "similarity": cosine(query_vector, vectors[key]),
            })
        ranked.sort(
            key=lambda h: (h["similarity"], h["document_name"], -h["chunk_index"]),
            reverse=True,
        )
        hits = ranked[:5]
        primary_labels = primary[item["id"]]
        hit_labels = {f"{h['document_name']}#{h['chunk_index']}" for h in hits}
        missing = sorted(primary_labels - hit_labels)
        top1_labels = {f"{hits[0]['document_name']}#{hits[0]['chunk_index']}"} if hits else set()

        q_entry = {
            "question": item["question"],
            "primary_chunks": sorted(primary_labels),
            "semantic_hits": [
                {
                    "label": f"{h['document_name']}#{h['chunk_index']}",
                    "similarity": round(h["similarity"], 6),
                }
                for h in hits
            ],
            "offline_primary_coverage": {
                "primary_in_hits": sorted(primary_labels & hit_labels),
                "primary_missing_from_hits": missing,
                "all_primary_retrieved": not missing,
                "primary_in_top1": bool(primary_labels & top1_labels),
            },
            "stratum": [],
            "configs": {},
        }
        if missing:
            q_entry["stratum"].append("neighbor_needed")
        if primary_labels & top1_labels:
            q_entry["stratum"].append("primary_in_top1")
        if not missing:
            q_entry["stratum"].append("primary_in_top5")
        if item["difficulty_or_type"] in ("schedule", "threshold", "approval matrix", "role/approval"):
            q_entry["stratum"].append("scope_sensitive")

        for config in CONFIGS:
            if config == "BASELINE" or config == "OFF":
                planned = []
                context_labels = hit_labels
                guard = {"decision": "baseline" if config == "BASELINE" else "off", "skip_expansion": True, "reasons": []}
            elif config == "BLIND":
                planned = neighbor_labels(hits, max_neighbors=10)
                context_labels = hit_labels | {
                    f"{p['document_name']}#{p['chunk_index']}" for p in planned
                }
                guard = {"decision": "blind", "skip_expansion": False, "reasons": ["blind_plan"]}
            elif config == "HYBRID_CAP2":
                sufficient, reasons = guard_sufficient(item["question"], hits)
                planned = [] if sufficient else neighbor_labels(hits, max_neighbors=2)
                context_labels = hit_labels | {
                    f"{p['document_name']}#{p['chunk_index']}" for p in planned
                }
                guard = {
                    "decision": "sufficient" if sufficient else "insufficient",
                    "skip_expansion": sufficient,
                    "reasons": reasons,
                }
            else:
                m = int(config[-1])
                sufficient, reasons = guard_sufficient(item["question"], hits[:m])
                planned = [] if sufficient else neighbor_labels(hits, max_neighbors=2)
                context_labels = hit_labels | {
                    f"{p['document_name']}#{p['chunk_index']}" for p in planned
                }
                guard = {
                    "decision": "sufficient" if sufficient else "insufficient",
                    "skip_expansion": sufficient,
                    "reasons": reasons,
                    "scope_m": m,
                }

            primary_in_context = primary_labels & context_labels
            primary_missing_context = primary_labels - context_labels
            q_entry["configs"][config] = {
                "guard": guard,
                "planned_neighbors": [
                    f"{p['document_name']}#{p['chunk_index']}" for p in planned
                ],
                "context_chunk_labels": sorted(context_labels),
                "context_char_count": sum(
                    len(chunk_by_key[label]["chunk_text"])
                    for label in context_labels
                    if label in chunk_by_key
                ),
                "primary_in_context": sorted(primary_in_context),
                "primary_missing_from_context": sorted(primary_missing_context),
                "primary_recall": len(primary_in_context) / len(primary_labels),
            }

        questions[item["id"]] = q_entry

    aggregates = {}
    for config in CONFIGS:
        recalls = [q["configs"][config]["primary_recall"] for q in questions.values()]
        neighbor_counts = [len(q["configs"][config]["planned_neighbors"]) for q in questions.values()]
        skip_count = sum(
            1 for q in questions.values()
            if q["configs"][config]["guard"]["skip_expansion"]
        )
        neighbor_needed = [
            q["configs"][config]["primary_recall"]
            for q in questions.values()
            if "neighbor_needed" in q["stratum"]
        ]
        aggregates[config] = {
            "mean_primary_recall": round(mean(recalls), 6),
            "mean_neighbor_count": round(mean([float(n) for n in neighbor_counts]), 6),
            "skip_rate": round(skip_count / len(questions), 6),
            "neighbor_needed_count": len(neighbor_needed),
            "neighbor_needed_mean_primary_recall": round(mean(neighbor_needed), 6),
        }

    return {
        "dataset": dataset_name,
        "question_count": len(items),
        "questions": questions,
        "aggregates": aggregates,
    }


def select_m(a_report: dict) -> dict:
    candidates = []
    for m in ("TOP_M_1", "TOP_M_2", "TOP_M_3"):
        agg = a_report["aggregates"][m]
        candidates.append({
            "config": m,
            "mean_primary_recall": agg["mean_primary_recall"],
            "neighbor_needed_mean_primary_recall": agg["neighbor_needed_mean_primary_recall"],
            "mean_neighbor_count": agg["mean_neighbor_count"],
        })
    eligible = [
        c for c in candidates
        if c["neighbor_needed_mean_primary_recall"] >= 0.95
    ]
    pool = eligible or candidates
    pool.sort(
        key=lambda c: (
            c["mean_primary_recall"],
            -c["mean_neighbor_count"],
        ),
        reverse=True,
    )
    return {"freeze_rule": FREEZE_RULE, "ranking": pool, "selected": pool[0]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    args = parser.parse_args()

    if not INDEX_FILE.exists():
        raise RuntimeError(
            f"Isolated index missing: {INDEX_FILE}. Run ingest_corpus_v2.py first."
        )

    index = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    chunks = index["chunks"]
    vectors = {
        f"{c['document_name']}#{c['chunk_index']}": np.asarray(c["embedding"], dtype=np.float32)
        for c in chunks
    }

    dataset_a = json.loads((DATASETS / "dataset_a.json").read_text(encoding="utf-8"))
    dataset_b = json.loads((DATASETS / "dataset_b.json").read_text(encoding="utf-8"))
    docs_dir = EVAL / "corpus_v2/documents"
    primary_a = map_primary_chunks(dataset_a, docs_dir, chunks)
    primary_b = map_primary_chunks(dataset_b, docs_dir, chunks)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=120.0) as client:
        health = client.get(f"{args.ollama_url.rstrip('/')}/api/tags")
        health.raise_for_status()
        report_a = run_dataset(
            "A", dataset_a, primary_a, chunks, vectors, client, args.ollama_url
        )

        freeze = select_m(report_a)
        report_b = run_dataset(
            "B", dataset_b, primary_b, chunks, vectors, client, args.ollama_url
        )

        a_neighbor_count = report_a["aggregates"]["TOP_M_1"]["neighbor_needed_count"]
        b_neighbor_count = report_b["aggregates"]["TOP_M_1"]["neighbor_needed_count"]
        if a_neighbor_count < 5:
            raise RuntimeError(
                f"Step 12B Dataset A neighbor-needed gate failed: {a_neighbor_count}/5"
            )
        if b_neighbor_count < 5:
            raise RuntimeError(
                f"Step 12B Dataset B neighbor-needed gate failed: {b_neighbor_count}/5"
            )
        for dataset_name, report in (("A", report_a), ("B", report_b)):
            neighbor_recall = report["aggregates"]["TOP_M_1"][
                "neighbor_needed_mean_primary_recall"
            ]
            if neighbor_recall < 0.95:
                raise RuntimeError(
                    f"Step 12B Dataset {dataset_name} TOP_M_1 neighbor recall "
                    f"gate failed: {neighbor_recall:.3f} < 0.950"
                )

    report = {
        "meta": {
            "experiment": "step12b_primary_chunk_scope",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "embedding_model": index["embedding_model"],
            "chunk_size": index["chunk_size"],
            "chunk_overlap": index["chunk_overlap"],
            "document_count": index["document_count"],
            "chunk_count": index["chunk_count"],
            "configs": list(CONFIGS),
            "top_k": 5,
            "min_similarity": 0.0,
            "freeze_rule": FREEZE_RULE,
            "execution_order": "Dataset A development → freeze M → Dataset B held-out",
            "answer_scoring": "Retrieval/context primary-chunk coverage only; no LLM answer generation",
            "python": sys.version.split()[0],
        },
        "dataset_a": report_a,
        "freeze": freeze,
        "dataset_b": report_b,
    }
    output = OUT_DIR / "top_m_ablation_results.json"
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Wrote {output}")
    print(json.dumps({"freeze": freeze, "a": report_a["aggregates"], "b": report_b["aggregates"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
