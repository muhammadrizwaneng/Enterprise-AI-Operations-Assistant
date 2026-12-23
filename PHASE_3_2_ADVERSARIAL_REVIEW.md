# Phase 3.2 — Adversarial Security Review

**Target:** Secure Inbound Webhook Event Ingestion (`phase-3.2-inbound-webhook-ingestion`)  
**Verdict:** **Verified and ready to commit** (0 Critical, 0 High, 0 Medium issues)

---

## Security Review Coverage

| Area | Verification & Evidence |
|---|---|
| Signature Verification | `ingest_inbound_webhook()` verifies `X-NovaForge-Signature-256` against the exact `raw_body` bytes *before* `json.loads()`, using `hmac.compare_digest` in `verify_webhook_signature()`. |
| Replay & Duplicate Protection | Enforces bounded `replay_window_seconds` (`30..900`), `X-NovaForge-Delivery-Id` format, and PostgreSQL `uq_inbound_webhook_workspace_delivery` (`UNIQUE (workspace_id, delivery_id)`) inside `with db.begin_nested():`. Concurrent duplicates return `409 Conflict`. |
| Tenant Isolation & Endpoint Privacy | `endpoint_id` is a server-generated 192-bit `secrets.token_urlsafe(24)` matched with `hmac.compare_digest`. Unknown endpoints and invalid signatures return an identical `401` message. Incoming payload `workspace_id` is ignored; `event_workflow_map` validates workflow ownership. |
| Authorization & Automation Gates | Config/delete/retry require `admin`+; reads require `member`+. Mapped workflows run through `execute_workflow()`, enforcing human approval, kill-switch, rate limits, and per-attempt idempotency. |
| Secret & Payload Exposure | Signing secrets are encrypted via Phase 3.1A vault and never returned in API responses or `AuditLog`. Incoming payloads are sanitized via `sanitize_sensitive_dict()` before persistence. |
| Request Bounds & Transaction Safety | Enforces `Content-Type: application/json`, `64 KB` size limit (on `Content-Length` and raw body), and commits durable `received` state before processing. |

---

## Findings Summary

| ID | Severity | Area | Finding & Status |
|---|---|---|---|
| I-01 | Low | Scalability | `_find_integration_by_endpoint_id()` iterates `inbound_webhook` `IntegrationConnection` rows in Python using `hmac.compare_digest`. Safe for current scale; add an indexed `endpoint_id` column/hash if scaling to thousands of tenants. |
| I-02 | Informational | Architecture | Post-persistence processing runs synchronously in the request handler (no Redis/Celery/Kafka per Phase 3.2 constraints). Admin `POST .../retry` handles failed events. |
| I-03 | Informational | Scope | Single `inbound_webhook` configuration per workspace (`uq_workspace_integration`). |
