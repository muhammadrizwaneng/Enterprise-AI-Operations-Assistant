# RAG end-to-end evaluation harness

Isolated evaluation of the **current** production cosine-search and RAG flow.

This folder does **not** change:

- production prompts
- configuration defaults
- document ingestion
- API request/response behavior

## Scope

Only the six already-approved Markdown policy documents that are indexed in
`document_embeddings` for `POST /api/v1/rag/ask`:

- `customer_support_guidelines.md`
- `delivery_policy.md`
- `employee_handbook.md`
- `privacy_policy.md`
- `product_documentation.md`
- `refund_policy.md`

`corpus_v2` and tenant documents are out of scope for this harness.

## What is scored

- Retrieval **hit@k** and **source-match** against expected document/chunk/evidence
- Unanswerable **abstention** (hard retrieval gate + heuristic refusal)
- **Errors**
- **Response latency**

LLM answers are recorded for inspection. They are **not** compared to hardcoded
expected answer strings.

## Fast / default tests (no external services)

```bash
PYTHONPATH=backend:. pytest tests/test_rag_e2e_eval.py -q
```

These tests mock search and RAG. They do not call PostgreSQL or Ollama.

## Live evaluation (explicit opt-in)

Requires local PostgreSQL with the six documents ingested, plus Ollama
(`nomic-embed-text` and `llama3.2`).

```bash
RAG_E2E_LIVE=1 PYTHONPATH=backend:. python -m experiments.rag_e2e_eval.runner --live
```

Optional pytest path:

```bash
RAG_E2E_LIVE=1 PYTHONPATH=backend:. pytest tests/test_rag_e2e_eval_live.py -q
```

Without `RAG_E2E_LIVE=1`, live tests are skipped and the default `pytest` run
does not call external RAG services.
