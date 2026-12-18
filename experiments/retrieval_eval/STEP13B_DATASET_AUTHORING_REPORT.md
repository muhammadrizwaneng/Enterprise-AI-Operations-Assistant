# Step 13B — Dataset A/B Authoring Report

**Date:** 2026-12-08
**Scope:** Authoring only
**Dataset root:** `experiments/retrieval_eval/dataset_v2/`

## Result

**PASS — Dataset A and Dataset B are authored and sealed for holdout evaluation.**

No production RAG code, prompts, configuration, legacy documents, historical results, frozen evidence, embeddings, vector database state, or TOP_M implementation was changed.

## Document-Level Holdout

### Holdout A

- `order_management_sop.md`
- `payment_processing_policy.md`
- `inventory_operations_sop.md`
- `account_operations_guide.md`
- `finance_credit_memo_policy.md`

### Holdout B

- `support_queue_routing.md`
- `carrier_exception_playbook.md`
- `returns_warehouse_sop.md`
- `access_control_sop.md`
- `procurement_vendor_policy.md`
- `platform_uptime_sla.md`

The holdouts are disjoint: no document appears in both sets.

## Dataset Counts

| Dataset | Questions | Source holdout documents |
|---|---:|---:|
| A | 24 | 5 |
| B | 24 | 6 |
| **Total** | **48** | **11** |

## Verification Summary

Automated verification was run with:

`python3 experiments/retrieval_eval/dataset_v2/verify_datasets.py`

Checks passed:

- Each dataset contains at least 24 questions.
- All Dataset A source documents are contained in Holdout A.
- All Dataset B source documents are contained in Holdout B.
- Holdout A and Holdout B have zero document overlap.
- The source-document sets used by Dataset A and Dataset B are disjoint.
- All referenced `fact_ids` exist in `FACT_REGISTRY.md`.
- 100% of referenced facts have `Testable: Yes`.
- 100% of evidence quotes occur verbatim in their cited source Markdown files.
- No blocked legacy canonical needle strings from `EXCLUDED_LEGACY_TOPICS.md` are present.
- Dataset A/B content was manually screened for blocked Q1-Q47 themes and semantic equivalents; no legacy topic was reused.

## Authoring Rules

- Questions use only facts registered in `corpus_v2/FACT_REGISTRY.md`.
- Questions and answers remain within their dataset holdout.
- Evidence quotes are exact substrings from cited source documents.
- Long, section-scoped quotes or complete table rows are used where possible to reduce ambiguity.
- No cross-document answer construction occurs within a question.

## Files Created

- `experiments/retrieval_eval/dataset_v2/dataset_a.json`
- `experiments/retrieval_eval/dataset_v2/dataset_b.json`
- `experiments/retrieval_eval/dataset_v2/verify_datasets.py`
- `experiments/retrieval_eval/STEP13B_DATASET_AUTHORING_REPORT.md`

## Verdict

**PASS.** Step 13B is complete. Dataset A and Dataset B are ready for review and sealed holdout use. Step 13C must not begin until this authoring step is reviewed.
