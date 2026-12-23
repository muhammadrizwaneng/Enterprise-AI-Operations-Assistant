# Phase 3.2 — Secure Inbound Webhook Event Ingestion Implementation Report

**Date:** 2026-12-18  
**Branch:** `phase-3.2-inbound-webhook-ingestion`  
**Scope:** Signed inbound webhook receiver with opaque endpoint IDs, raw-body HMAC-SHA256 verification, replay/idempotency protection, durable PostgreSQL persistence, and approval-gated workflow triggering (no new infrastructure).

---

## 1. Implementation Summary

### A. Inbound Webhook Service (`backend/app/services/inbound_webhook_service.py`)
- **Opaque Endpoint & Vault Integration:** `upsert_inbound_webhook_integration()` generates a 192-bit `secrets.token_urlsafe(24)` `endpoint_id` (no `workspace_id` or secret in URL) and encrypts `{"signing_secret": ...}` via Phase 3.1A `credential_vault_service.py` (`IntegrationConnection` with `provider_key="inbound_webhook"`). Omitting `signing_secret` on `PUT` preserves the existing encrypted secret.
- **Pre-Parse Validation & Raw-Body HMAC Verification (`ingest_inbound_webhook`):**
  - Enforces `Content-Type: application/json` (`415` otherwise), non-empty body (`400`), `<= 65,536` bytes (`413` on `Content-Length` or body), and valid `X-NovaForge-Delivery-Id` (`400`).
  - Resolves `IntegrationConnection` via constant-time `hmac.compare_digest` on `endpoint_id` and verifies `X-NovaForge-Signature-256` (`t=<ts>,v1=<hex>`) against the **exact raw request body** using `verify_webhook_signature()` (`hmac.compare_digest`) and configurable `replay_window_seconds` (`30..900`, default `300`).
  - Unknown endpoints, inactive integrations, expired timestamps, and invalid signatures all return a uniform `401 Unauthorized` (`"Invalid webhook signature or endpoint."`) and record sanitized `AuditLog` entries (`webhook.inbound_rejected`).
- **Event Allowlist, Sanitization & Durable Persistence:**
  - Enforces `APPROVED_INBOUND_EVENTS` (`external.order_created`, `external.order_updated`, `external.inventory_low`, `external.payment_refunded`, `external.ops_alert`) and per-workspace `allowed_events`.
  - Sanitizes JSON payloads via `sanitize_sensitive_dict()`, ignores any tenant/workspace IDs inside incoming payloads, computes `payload_sha256`, and persists `InboundWebhookEvent(status="received")` inside a savepoint (`with db.begin_nested():`), returning `409 Conflict` on duplicate `(workspace_id, delivery_id)`.
- **Separated Event Processing & Safe Retry (`process_inbound_webhook_event`):**
  - Transitions status `received` → `processing` → `processed` (or `failed` with sanitized `error_message`).
  - Optionally triggers a workspace-scoped `AutomationWorkflow` configured in `event_workflow_map` via `execute_workflow()`, preserving human approval, pause/kill-switch, hourly rate limit, and per-attempt idempotency (`inbound:{delivery_id}:attempt:{attempt_count}`).

### B. Database & Migration (`backend/app/models/platform.py`, `006_inbound_webhook_events.sql`)
- Added `InboundWebhookEvent` (`inbound_webhook_events`) with `uq_inbound_webhook_workspace_delivery` (`UNIQUE (workspace_id, delivery_id)`) and indexes on `workspace_id`, `integration_id`, and `endpoint_id`.
- Migration `006_inbound_webhook_events.sql` uses `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` (idempotent). Rollback: `DROP TABLE IF EXISTS inbound_webhook_events;` (only if removing Phase 3.2; drops ingested event history).

### C. API Routes (`backend/app/api/platform_ops.py`, `backend/app/schemas/operations.py`)
- `GET /api/integrations/{workspace_id}/inbound-webhooks` (`member`+, never returns secrets)
- `PUT /api/integrations/{workspace_id}/inbound-webhooks` (`admin`+)
- `DELETE /api/integrations/{workspace_id}/inbound-webhooks` (`admin`+)
- `GET /api/integrations/{workspace_id}/inbound-webhooks/events` (`member`+)
- `POST /api/integrations/{workspace_id}/inbound-webhooks/events/{event_id}/retry` (`admin`+, `failed` events only)
- `POST /api/webhooks/inbound/{endpoint_id}` (HMAC-SHA256 authenticated ingestion, returns `202 Accepted`)

---

## 2. Deferred Limitations
1. **Synchronous Post-Persistence Processing:** Event processing runs synchronously after durable `received` commit (no Redis/Celery/Kafka queue per Phase 3.2 constraints). Failed events can be retried safely by an admin via `POST .../retry`.
2. **Single Inbound Receiver per Workspace:** Uses `IntegrationConnection` (`uq_workspace_integration` with `provider_key="inbound_webhook"`).
3. **Endpoint Lookup Scaling:** `_find_integration_by_endpoint_id()` compares `config["endpoint_id"]` across `inbound_webhook` rows; at high tenant counts, an indexed `endpoint_id` column/hash should be added.
