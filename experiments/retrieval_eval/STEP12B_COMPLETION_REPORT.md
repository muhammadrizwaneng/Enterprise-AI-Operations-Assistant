# Step 12B — TOP_M Primary-Chunk-Scope Ablation Completion Report

**Date:** 2026-12-08
**Scope:** Isolated retrieval evaluation under `experiments/retrieval_eval/`

## Verdict

**PASS — Step 12B is complete.**

Dataset A and Dataset B now meet the predeclared document-holdout, traceability, and neighbor-needed stratum gates. TOP_M_1 is frozen as the Dataset A-selected candidate and validated once on Dataset B.

No production RAG code, prompts, configuration, legacy documents, historical experiment artifacts, frozen evidence guard, or production database embeddings were modified.

## Dataset Expansion

| Dataset | Questions | Neighbor-needed count | Required |
|---|---:|---:|---:|
| A | 33 | 5 | ≥5 |
| B | 31 | 6 | ≥5 |

Holdouts remain disjoint and all fact IDs and evidence quotes passed the 13B/13C verification gates.

## Ingestion

- NovaForge documents: 11
- Isolated chunks: 82
- Chunk size: 500 characters
- Chunk overlap: 100 characters
- Embedding model: `nomic-embed-text`
- Embedding dimensions: 768
- Storage: JSON-only evaluation index
- Production database writes: 0

Isolated index: `experiments/retrieval_eval/step12b_primary_chunk_scope/index/corpus_v2_index.json`

## Measured Results

### Dataset A — development selection

| Config | Mean primary recall | Mean neighbor count | Neighbor-needed count | Neighbor-needed recall |
|---|---:|---:|---:|---:|
| BASELINE | 1.000 | 0.000 | 5 | 0.000 |
| OFF | 1.000 | 0.000 | 5 | 0.000 |
| BLIND | 1.000 | 6.848 | 5 | 1.000 |
| HYBRID_CAP2 | 1.000 | 1.818 | 5 | 1.000 |
| TOP_M_1 | 1.000 | 1.879 | 5 | 1.000 |
| TOP_M_2 | 1.000 | 1.879 | 5 | 1.000 |
| TOP_M_3 | 1.000 | 1.879 | 5 | 1.000 |

TOP_M_1/TOP_M_2/TOP_M_3 tie on mean primary recall and neighbor-needed recall. TOP_M_1 is frozen by the predeclared highest recall / tie-break fewer neighbors selection.

### Dataset B — held-out validation

| Config | Mean primary recall | Mean neighbor count | Neighbor-needed count | Neighbor-needed recall |
|---|---:|---:|---:|---:|
| BASELINE | 0.806 | 0.000 | 6 | 0.000 |
| OFF | 0.806 | 0.000 | 6 | 0.000 |
| BLIND | 1.000 | 6.290 | 6 | 1.000 |
| HYBRID_CAP2 | 1.000 | 2.000 | 6 | 1.000 |
| TOP_M_1 | 1.000 | 1.871 | 6 | 1.000 |
| TOP_M_2 | 1.000 | 1.935 | 6 | 1.000 |
| TOP_M_3 | 1.000 | 2.000 | 6 | 1.000 |

The held-out TOP_M_1 result preserves 100% primary-chunk recall on all 6 neighbor-needed cases.

## Freeze

- Selected candidate: `TOP_M_1`
- A mean primary recall: 1.000
- A neighbor-needed recall: 1.000
- B mean primary recall: 1.000
- B neighbor-needed recall: 1.000
- Frozen selection: TOP_M_1

The freeze matches the predeclared rule: highest primary recall, tie-break fewer mean neighbors, and neighbor-needed recall ≥95%.

## Implementation

The TOP_M wrapper uses the unchanged frozen `assess_evidence_sufficiency` guard. `TOP_M_M` applies guard scope only to the top M ranked hits and permits at most two ±1 same-document neighbors when the guard is insufficient.

Artifacts:

- `experiments/retrieval_eval/step12b_primary_chunk_scope/run_top_m_ablation.py`
- `experiments/retrieval_eval/step12b_primary_chunk_scope/ingest_corpus_v2.py`
- `experiments/retrieval_eval/step12b_primary_chunk_scope/results/top_m_ablation_results.json`

## Verification

- Dataset A/B traceability: PASS
- Holdout disjointness: PASS
- Q1-Q47 literal and semantic exclusion: PASS
- Neighbor-needed Dataset A count: PASS (5)
- Neighbor-needed Dataset B count: PASS (6)
- TOP_M neighbor-needed recall threshold: PASS (1.000 in both datasets)

No frozen guard or production code changes were made.
