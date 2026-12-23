# Phase 3.2 — Secure Inbound Webhook Event Ingestion Test Report

**Date:** 2026-12-18  
**Target Database:** Local PostgreSQL (`127.0.0.1:5432`, database `enterprise_ai`)  
**External Systems:** Zero real third-party webhook providers used; signed requests generated locally in test harness.

---

## 1. Test Commands Executed & Actual Results

### A. Phase 3.2 PostgreSQL Inbound Webhook Tests
Command:
```bash
.venv/bin/pytest tests/test_phase3_2_inbound_webhook_pg.py -v
```
Result: **`4 passed, 1 warning in 2.33s`** (0 failed, 0 skipped, 0 errors)

Tests verified:
1. `test_inbound_config_rbac_vault_and_secret_redaction` — verifies `401` unauthenticated, `403` for `member` and cross-tenant users, opaque `endpoint_id` generation, encrypted secret storage via Phase 3.1A vault, secret preservation on `PUT` without `signing_secret`, zero secret leakage in responses/DB/audit logs, and `DELETE` RBAC.
2. `test_inbound_signature_raw_body_replay_content_type_and_size_guards` — verifies valid raw-body HMAC-SHA256 signature (`202` + `processed`), payload `workspace_id` spoofing ignored, sensitive payload field redaction, whitespace mutation breaking signature (`401`), invalid signature (`401`), expired timestamp replay rejection (`401`), uniform `401` on unknown `endpoint_id`, `415` on `text/plain`, `413` on `> 64 KB`, `400` on invalid JSON and unsupported events, and `409` on duplicate `delivery_id`.
3. `test_inbound_concurrent_duplicate_deliveries_prevented` — runs 4 concurrent `POST` requests with identical `delivery_id` via `ThreadPoolExecutor` against PostgreSQL; verifies exactly `1` returns `202`, `3` return `409`, and `1` row exists in `inbound_webhook_events`.
4. `test_inbound_workflow_approval_kill_switch_and_safe_retry` — verifies unapproved mapped workflow blocks execution (event persisted as `failed`), `member` cannot retry (`403`), approving workflow + admin retry transitions event to `processed` (`attempt_count=2`), retrying a `processed` event returns `409`, kill-switch blocks subsequent inbound-triggered runs, and `GET .../events` never exposes secrets.

### B. Complete Test Suite Against PostgreSQL (Including Phase 2, 3.1A, 3.1B, 3.2)
Command:
```bash
.venv/bin/pytest -q
```
Result: **`217 passed, 1 warning in 6.36s`** (0 failed, 0 skipped, 0 errors; warning is Starlette `httpx` deprecation warning in `TestClient`).
