# RAG End-to-End Evaluation Report

**Date:** 2026-12-21  
**Harness:** `experiments/rag_e2e_eval/`  
**Live results:** `experiments/rag_e2e_eval/results/latest_results.json`  
**Production code changed:** none (prompts, config, ingestion, and APIs left as-is)

## Inspection summary

### RAG flow

`POST /api/v1/rag/ask` calls `RAGService.ask()`:

1. Embed the question with `nomic-embed-text`.
2. Rank `document_embeddings` by pgvector cosine distance (`<=>`); similarity = `1 - distance`.
3. Keep hits at or above `rag_min_similarity` (default **0.5**), up to `rag_top_k` (default **5**).
4. If no hits remain, return the hard-gate abstention string and skip the LLM.
5. Otherwise optionally expand same-document neighbor chunks into LLM context only.
6. Ask `llama3.2` with the current `rag_system_prompt` and temperature **0.2**.
7. API `sources` remain the original ranked search hits.

Search API default `min_similarity` is **0.0**, while RAG uses **0.5**. This harness records both retrieval views and scores hit@k on the RAG thresholds.

### Ingestion

`experiments.embeddings.ingest_demo` loads `dataset/documents/*.md`, chunks at size 500 / overlap 100, embeds with Ollama, and replace-writes `document_embeddings` per document. The harness did not re-ingest.

### Available / indexed documents

Live `document_embeddings` currently contains only the six approved policy files (**46** chunks):

| Document | Chunks |
|---|---|
| `customer_support_guidelines.md` | 8 |
| `delivery_policy.md` | 7 |
| `employee_handbook.md` | 7 |
| `privacy_policy.md` | 8 |
| `product_documentation.md` | 8 |
| `refund_policy.md` | 8 |

Out of scope for this run: `experiments/retrieval_eval/corpus_v2/` and tenant RAG tables (not used by `/api/v1/rag/ask`).

## Test set

Small set over already-approved, indexed documents only. Ground truth is source document, chunk, and evidence snippet. There is **no** hardcoded expected LLM answer.

**Answerable (8)**

| ID | Question focus | Expected source / evidence |
|---|---|---|
| A1 | Physical-product refund window | `refund_policy.md#1` / `30 calendar days` |
| A2 | Free-shipping threshold | `delivery_policy.md#2` / `$150.00` |
| A3 | PTO notice | `employee_handbook.md#5` / `7 days` |
| A4 | Privacy contact email | `privacy_policy.md#6` or `#7` / `privacy@novaforge.example` |
| A5 | Laptop standard warranty | `product_documentation.md#2` or `#5` / `12-month` or `12 months` |
| A6 | Required ticket fields | `customer_support_guidelines.md#3` / `Valid customer reference` |
| A7 | Below-threshold shipping fee | `delivery_policy.md#3` / `$9.99` |
| A8 | Personal-data sale | `privacy_policy.md#4` / `do **not** sell personal data` |

**Unanswerable (4):** CEO personal mobile number; Q3 2026 revenue; production DB cloud region; unused vacation cash-out.

## How scoring works

- **hit@k / source-match:** expected document, expected chunk, and evidence snippet in retrieved text.
- **Unanswerable abstention:** hard retrieval gate **or** heuristic refusal wording. Exact LLM sentences are not required.
- **Answerable generation:** answers are stored for inspection only. They are not compared to a gold answer string.
- **Errors / latency:** per-item exceptions plus search and RAG wall-clock time.

## Live run configuration

Observed production settings, unchanged:

- `rag_top_k=5`
- `rag_min_similarity=0.5`
- `rag_temperature=0.2`
- neighbor expansion **on**
- embeddings `nomic-embed-text`
- LLM `llama3.2`

Command:

```bash
RAG_E2E_LIVE=1 PYTHONPATH=backend:. python -m experiments.rag_e2e_eval.runner --live
```

## Results

Live run completed with **0 errors** across 12 items.

### Retrieval (RAG thresholds, answerable items)

| Metric | @1 | @3 | @5 |
|---|---|---|---|
| Document hit | 1.00 | 1.00 | 1.00 |
| Chunk hit | 0.875 | 0.875 | 0.875 |
| Evidence hit | 0.875 | 0.875 | 0.875 |

RAG source-match on the same answerable items:

- Document match: **1.00**
- Chunk match: **0.875**
- Evidence match: **0.875**

A1–A7 retrieved the expected document, chunk, and evidence at rank 1.  
**A8 missed chunk/evidence:** top-5 hits were `privacy_policy.md#0`, `#6`, `#1`, `#7` and `product_documentation.md#0`. The selling prohibition lives in `privacy_policy.md#4`, which was not retrieved. Neighbor expansion could not add `#4` from those hits (`#6` neighbors are `#5`/`#7`).

### Abstention

| Slice | Result |
|---|---|
| Unanswerable abstention | **4/4 (1.00)** |
| Hard-gate abstentions | **0** |
| Heuristic refusals | **4** |
| Unanswerable retrieval nonempty | **4/4 (1.00)** |
| Answerable abstention | **1/8 (0.125)** — A8 |

Unanswerable questions still retrieved policy chunks above 0.5, so the empty-hit hard gate never fired. The LLM refused with insufficient-information wording instead. That is counted as abstention, not as exact-answer matching.

A8 is an answerable miss at generation time: the model said it did not have enough information, even though other privacy chunks were retrieved.

### Latency (live, local Ollama + PostgreSQL)

| Path | mean | p50 | p95 | max |
|---|---|---|---|---|
| Cosine search, RAG threshold 0.5 | 2066.8 ms | 166.1 ms | 10373.3 ms | 20652.2 ms |
| Cosine search, API default 0.0 | 24.1 ms | 23.0 ms | 33.3 ms | 35.5 ms |
| Full RAG ask | 9567.4 ms | 8206.8 ms | 17445.7 ms | 17556.5 ms |

Search at RAG threshold includes query embedding. The first items show Ollama warmup (A1 search ~1.96 s, A2 search ~20.7 s). Later searches were typically ~100–200 ms. API-default search reused the already-warm embedding path in this harness, so those times are **not** a cold end-to-end API measurement. RAG latency includes retrieval, optional neighbor lookup, and LLM generation.

## Tests

Default / mocked harness tests:

```bash
PYTHONPATH=backend:. pytest tests/test_rag_e2e_eval.py tests/test_rag_e2e_eval_live.py -q
```

Result: **8 passed, 2 skipped**. Live tests skip unless `RAG_E2E_LIVE=1`.

Full existing suite:

```bash
PYTHONPATH=backend:. pytest -q --tb=no
```

Result: **225 passed, 2 skipped, 1 warning** in 91.27s. The two skips are the opt-in live RAG E2E tests. Warning: Starlette/httpx TestClient deprecation.

## Limitations

1. **Small set.** 12 questions cannot represent the full policy corpus or production traffic.
2. **No exact answer grading.** A fluent but wrong answer can still score well on retrieval/source-match. Generation quality is only inspected, not gold-matched.
3. **Abstention is heuristic.** Refusal detection uses phrase patterns. A differently worded refusal could be missed; a partial answer that also says “not enough information” can be counted as abstention (A8 did both).
4. **Unanswerable retrieval is weak.** With `min_similarity=0.5` on a 46-chunk corpus, unrelated questions still retrieve header/contact chunks. Abstention currently depends on the LLM, not the retrieval gate.
5. **Chunk boundaries.** Evidence can sit in an adjacent chunk. A8 shows document-level hit with chunk/evidence miss.
6. **Neighbor expansion is invisible to source-match.** Sources stay original hits, so expanded context is not credited as a retrieved source.
7. **Latency is local and warm/cold mixed.** Numbers include one-process sequential embedding calls, not concurrent API load. The harness also calls search twice per item (RAG threshold and API default) in addition to RAG’s own retrieval.
8. **Scope.** `corpus_v2`, tenant documents, and `/api/documents/{workspace_id}/ask` were not evaluated.
9. **Existing suite is not fully offline.** Some pre-existing tests already talk to local PostgreSQL (chat history, `/db`, schema/platform PG tests). The new RAG live path is separately opt-in; default pytest skipped it.
10. **Single live snapshot.** One run on 2026-12-21; LLM wording and Ollama latency can vary across runs.

## Files added

All new evaluation artifacts live in this isolated folder, plus pytest entry points required by `pytest.ini` (`testpaths = tests`):

- `experiments/rag_e2e_eval/` dataset, metrics, runner, live adapters, README, results, this report
- `tests/test_rag_e2e_eval.py` mocked fast tests
- `tests/test_rag_e2e_eval_live.py` opt-in live tests
