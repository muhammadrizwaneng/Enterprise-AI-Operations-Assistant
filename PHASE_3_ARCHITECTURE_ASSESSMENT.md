# Phase 3 — Architecture Assessment & Implementation Blueprint

**Date:** 2026-12-18  
**Branch:** `main` (verified at `6e3a1d4` — Phase 2.2 merged)  
**Scope:** Architecture Assessment Only (No Code, Migration, or Package Changes)  
**Target Stack:** Python + FastAPI + PostgreSQL + SQLAlchemy + existing `LLMProvider` (Ollama / OpenAI-compatible)

---

## 1. Current Architecture Assessment

Inspection of `backend/app/` on `main` confirms a clean, layered FastAPI + PostgreSQL + SQLAlchemy architecture with two coexisting generations of routes:

1. **Legacy Single-Tenant Routes (`/api/v1/*`, `/demo`, `/ui`, `/rag-ui`, `/db`):**
   - Defined in `backend/app/api/routes.py`, `chat.py`, `search.py`, `rag.py`, `demo.py`, `db_browser.py`.
   - Backed by 11 single-tenant ORM models (`Role`, `User`, `Customer`, `Product`, `Order`, `OrderItem`, `Payment`, `SupportTicket`, `Conversation`, `Message`, `DocumentEmbedding`).
   - Uses `LLMProvider` (`OllamaProvider`, `OpenAICompatibleProvider` via `llm/factory.py`) and `EmbeddingClient` (`nomic-embed-text`, 768-d).

2. **Multi-Tenant Platform Routes (`/api/auth/*`, `/api/workspaces/*`, `/api/imports/*`, `/api/integrations/*`, `/api/analytics/*`, `/api/ai-analysis/*`, `/api/documents/*`, `/api/rag/*`, `/api/automation/*`, `/api/audit-logs/*`, `/platform`):**
   - Defined in `backend/app/api/platform_auth.py` and `backend/app/api/platform_ops.py`.
   - Backed by 13 multi-tenant ORM models in `backend/app/models/platform.py` (`PlatformAccount`, `Workspace`, `WorkspaceMembership`, `BusinessProfile`, `DataImportJob`, `BusinessRecord`, `IntegrationConnection`, `TenantDocument`, `TenantDocumentChunk`, `AnalysisReport`, `AutomationWorkflow`, `AutomationExecution`, `AuditLog`).

### Verified Implementation Matrix

| Capability | Actual Status | Verified Code Evidence |
|---|---|---|
| FastAPI App & Routing | **Already implemented** | `backend/app/main.py` registers 8 routers + `validate_runtime_security()` + `init_db()` in `lifespan()`. |
| PostgreSQL + SQLAlchemy ORM & Migrations | **Already implemented** | 24 ORM tables via `Base.metadata.create_all`; 3 idempotent SQL migrations in `backend/app/db/migrations/` (`001`–`003`). |
| Multi-Tenant Workspaces & RBAC | **Already implemented** | `Workspace`, `WorkspaceMembership` (`owner`/`admin`/`member`), `require_workspace_access()`, `with_for_update()` last-owner protection in `auth_service.py`. |
| Authentication, Token Revocation & Logout | **Already implemented** | PBKDF2-SHA256 passwords; HMAC-SHA256 tokens with `ver` (`PlatformAccount.token_version`) & `jti`; `POST /api/auth/logout` & `POST /api/auth/change-password`. |
| CSV/XLSX Imports & Quality Engine | **Already implemented** | `data_import_service.py` + `platform_ops.py`: 5 MB bounded upload, magic-byte/XXE/ZIP-bomb checks, PHI/PII redaction, savepoint duplicate handling. |
| Deterministic Analytics | **Already implemented** | `analytics_service.py` computes exact SQL/Python sales, AOV, returns, low-stock, freshness, and coverage metrics from `business_records`. |
| AI Analysis & `LLMProvider` | **Already implemented** | `analysis_service.py` separates `observed_facts` (from `analytics_service`) from `assumptions`, supports Markdown/JSON export, reuses `LLMProvider`. |
| Tenant-Scoped RAG | **Already implemented** | `tenant_rag_service.py` scopes `TenantDocument` & `TenantDocumentChunk` by `workspace_id` + `allowed_roles`, wraps context in `<UNTRUSTED_WORKSPACE_DOCUMENT>` tags. |
| Controlled Automation Workflows | **Already implemented** | `automation_service.py`: template allowlist, `owner`-only approval for `HIGH_RISK_TEMPLATES`, kill switch, `with_for_update()`, atomic idempotency savepoint, hourly rate limit, retries (`internal_controlled` only). |
| Audit Logging & PG Immutability | **Already implemented** | `AuditLog` ORM `before_update`/`before_delete` listeners + PostgreSQL trigger `trg_audit_logs_immutable` (`003_audit_logs_immutability_trigger.sql`). |
| External Business Integrations | **Partially implemented** | `IntegrationConnection` model + `GET/POST /api/integrations/{workspace_id}` store **metadata only** (`sanitize_sensitive_dict` strips all secrets); no live API connectors, encrypted secret storage, webhooks, or sync jobs exist yet. |

---

## 2. Existing Reusable Components

Phase 3 can build directly on these verified components without rewrites:
1. **Tenant & RBAC Guard (`auth_service.py`):** `get_current_account`, `require_workspace_access`, `sanitize_sensitive_dict`, `record_audit_event`.
2. **Controlled Execution Engine (`automation_service.py`):** `AutomationWorkflow` + `AutomationExecution` already provide human approval gates, `HIGH_RISK_TEMPLATES` owner-only checks, `with_for_update()` row locking, atomic `idempotency_key` slot reservation, `rate_limit_per_hour`, `max_retries`, and kill-switch enforcement.
3. **Canonical Operational Store (`BusinessRecord` + `data_import_service.py`):** External data synced from e-commerce, CRM, or accounting providers can normalize into `business_records` (`record_type`, `external_id`, `occurred_at`, `amount`, `currency`, `status`, `extra_data`) so existing `analytics_service.py` and `analysis_service.py` work automatically.
4. **LLM & RAG Pipeline (`llm/factory.py`, `tenant_rag_service.py`):** Can summarize synced integration events or draft outbound messages without changing the provider abstraction.

---

## 3. Identified Architectural Gaps

| Gap | Current State | Why It Matters for Phase 3 |
|---|---|---|
| Encrypted Credential Storage | **Not implemented** | `IntegrationConnection.config` runs `sanitize_sensitive_dict`, which replaces `api_key`/`token`/`secret` with `"[REDACTED]"`. Live connectors need encrypted secret storage (e.g., envelope encryption using `AUTH_SECRET_KEY`-derived key or dedicated `INTEGRATION_ENCRYPTION_KEY` via Python `cryptography`/Fernet) while still returning `[REDACTED]` in API responses. |
| Provider Connector Abstraction | **Not implemented** | No `IntegrationConnector` base interface or provider registry exists (analogous to `LLMProvider` + `llm/factory.py`). |
| Outbound Action Execution | **Partially implemented** | `_run_controlled_action()` in `automation_service.py` only runs `internal_controlled` analytics/summary logic; it cannot dispatch external API calls (email, Slack/WhatsApp, Shopify, CRM). |
| Inbound Webhook / Event Handling | **Not implemented** | No endpoint or table exists to receive, verify (HMAC signature), deduplicate, and audit inbound provider webhooks. |
| Sync & Job State Tracking | **Partially implemented** | `DataImportJob` tracks file uploads, and `IntegrationConnection.last_synced_at` exists, but there is no `IntegrationSyncRun` / `IntegrationActivityLog` for per-sync cursors, partial failures, and retry state. |
| Background / Async Execution | **Not implemented** | FastAPI routes execute synchronously in request handlers. Long-running external syncs or webhook fan-outs need FastAPI `BackgroundTasks` or a lightweight PostgreSQL-backed job table (`FOR UPDATE SKIP LOCKED`)—no Celery/Redis required. |

---

## 4. Recommended Phase 3 Scope

Keep Phase 3 strictly incremental within the **Python + FastAPI + PostgreSQL + SQLAlchemy** stack:
- **In Scope:**
  1. Encrypted per-tenant integration credentials (never returned in plaintext via API or logs).
  2. A clean `IntegrationConnector` abstraction (`base.py` + `factory.py`) mirroring `backend/app/services/llm/`.
  3. Inbound webhook receiver with per-provider HMAC signature verification, replay/idempotency protection, and `AuditLog` recording.
  4. Extending `AutomationWorkflow` / `_run_controlled_action()` to support **approved** outbound connector actions (e.g., webhook/Slack/email notification) using existing approval, kill-switch, rate-limit, and idempotency guarantees.
  5. Syncing external records (e.g., orders/invoices) into `BusinessRecord` via `DataImportJob` / `IntegrationSyncRun` so deterministic analytics and AI reports immediately reflect live data.
- **Explicitly Out of Scope (No New Infrastructure):**
  - No Redis, Celery, RabbitMQ, MongoDB, LangChain, LangGraph, or MCP servers.
  - No multi-provider OAuth marketplace UI until the core connector + credential + sync + action pipeline is proven with 1–2 concrete providers.

---

## 5. Proposed Incremental Implementation Phases

- **Phase 3.1 — Integration Credential Vault & Connector Core (Smallest Valuable Milestone):**
  - Encrypted secret storage on `IntegrationConnection` (or a dedicated `integration_credentials` column/table), `IntegrationConnector` base class + `health_check()` / `test_connection()`, and `IntegrationActivityLog` (or `AuditLog` + sync status).
  - First concrete read/notify connector (e.g., **Generic Signed Webhook / Slack Incoming Webhook** for outbound alerts + **Shopify or Stripe Read-Only Order Sync** into `BusinessRecord`).
- **Phase 3.2 — Inbound Webhook Ingestion & Normalization:**
  - `POST /api/webhooks/{workspace_id}/{provider_key}` with HMAC signature verification, event deduplication (`provider_event_id` unique constraint), and normalized ingestion into `BusinessRecord`.
- **Phase 3.3 — Approval-Gated Outbound Actions & Sync Scheduling:**
  - Wire `AutomationWorkflow` templates to real `IntegrationConnector` outbound actions (still gated by `requires_approval`, `HIGH_RISK_TEMPLATES` owner-only approval, `rate_limit_per_hour`, `kill_switch_triggered`, and `idempotency_key`).
  - Optional PostgreSQL-backed background sync worker using `SELECT ... FOR UPDATE SKIP LOCKED` if syncs exceed HTTP request timeouts.

---

## 6. Database Changes (Proposed Future Work — Not Yet Created)

1. **`integration_connections` (alter existing table):**
   - Add `encrypted_credentials: TEXT NULL` (stores Fernet/AES-GCM ciphertext; never serialized in `IntegrationOut`).
   - Add `sync_cursor: JSONB/JSON` and `last_error: TEXT NULL` for incremental syncs and safe error summaries.
2. **`integration_events` (new table, proposed for Phase 3.2):**
   - `id`, `workspace_id` (FK `workspaces.id`), `connection_id` (FK `integration_connections.id`), `provider_key`, `external_event_id`, `event_type`, `status` (`received`, `processed`, `ignored`, `failed`), `payload_sanitized` (`JSON`), `received_at`, `processed_at`.
   - Unique constraint `(workspace_id, provider_key, external_event_id)` for idempotent webhook processing.
3. **Migrations:** Delivered as idempotent SQL files (`004_*.sql`, etc.) under `backend/app/db/migrations/` plus matching ORM definitions.

---

## 7. API Changes (Proposed Future Work — Not Yet Implemented)

1. **Integration Connection & Health:**
   - `POST /api/integrations/{workspace_id}`: accept optional `credentials` dict (write-only; encrypted at rest, never returned; `IntegrationOut` returns `has_credentials: bool` + redacted `config`).
   - `POST /api/integrations/{workspace_id}/{provider_key}/test`: `admin`/`owner` only; tests connectivity via `IntegrationConnector.test_connection()` and logs to `AuditLog`.
   - `POST /api/integrations/{workspace_id}/{provider_key}/sync`: `admin`/`owner` only; triggers bounded sync into `BusinessRecord` with `idempotency_key`.
   - `DELETE /api/integrations/{workspace_id}/{provider_key}`: `admin`/`owner` only; revokes/deletes connection & credentials and logs to `AuditLog`.
2. **Inbound Webhooks (Phase 3.2):**
   - `POST /api/webhooks/{workspace_id}/{provider_key}`: unauthenticated by bearer token, authenticated by provider HMAC signature + `consent_granted == True` check.

---

## 8. Security & Tenant-Isolation Considerations

1. **Credential Encryption at Rest:** Use a dedicated `INTEGRATION_ENCRYPTION_KEY` (validated in `Settings.validate_runtime_security()` for non-dev environments, never `AUTH_SECRET_KEY` directly without HKDF domain separation). Never log decrypted credentials or include them in `AuditLog.details` or `IntegrationOut`.
2. **SSRF Prevention:** Outbound connector URLs (especially user-supplied webhook URLs) must validate scheme (`https` in production) and block private/loopback/link-local IP ranges (`127.0.0.0/8`, `169.254.0.0/16`, `10.0.0.0/8`, `::1`, etc.) before making HTTP requests.
3. **Tenant Scoping:** Every connector call, webhook lookup, credential decryption, and `BusinessRecord` upsert must filter by `workspace_id` and verify `consent_granted == True` and `status != "disabled"`.
4. **Approval & Kill-Switch Preservation:** External write/financial actions must remain behind `AutomationWorkflow` human approval (`owner` for high-risk), `with_for_update()`, `idempotency_key`, `rate_limit_per_hour`, and `kill_switch_triggered`.
5. **PHI/PII Guard:** Synced external payloads must pass through `data_import_service` PII/PHI redaction before storing in `BusinessRecord` or `integration_events`.

---

## 9. Testing & Acceptance Criteria

- **Unit & Mocked Transport Tests:** Credential encryption/decryption round-trip, API secret non-disclosure (`IntegrationOut` never leaks ciphertext or plaintext), SSRF URL blocking, HMAC webhook signature verification, and connector retry/backoff behavior.
- **PostgreSQL Integration & Concurrency Tests:** Concurrent webhook delivery with identical `external_event_id` (unique constraint + savepoint recovery processes once); concurrent sync/outbound automation runs honoring `with_for_update()`, `idempotency_key`, and `rate_limit_per_hour`.
- **Full Regression:** Existing 202 tests (`test_phase2_2_security_pg.py`, `test_security_regression.py`, `test_platform_acceptance.py`, `test_chat.py`, etc.) continue to pass with zero regressions.

---

## 10. Risks, Dependencies & Deployment Considerations

- **Key Rotation Risk:** If `INTEGRATION_ENCRYPTION_KEY` changes without a key-ID/rotation strategy, existing `encrypted_credentials` become unreadable. Mitigate by prefixing ciphertext with a key version (e.g., `v1:...`).
- **External API Latency & Timeouts:** Synchronous HTTP calls inside FastAPI endpoints can tie up workers if providers are slow. Mitigate with strict connect/read timeouts (e.g., 5s/15s) and bounded batch sizes per sync.
- **Dependency Minimalism:** Encryption can use `cryptography` (or stdlib + `cryptography.fernet` if approved); outbound HTTP can use `httpx` (already installed in `.venv` via FastAPI/TestClient). No new infrastructure services required.

---

## Recommended Smallest Valuable Phase 3 Milestone (Phase 3.1)

**Milestone:** **Encrypted Integration Vault + Signed Outbound Webhook Notification Connector**

**Why this is the smallest valuable slice:** It exercises the full end-to-end security & execution pipeline—encrypted per-tenant credentials, SSRF-safe outbound HTTP, approval-gated `AutomationWorkflow` execution, idempotency, rate limiting, and `AuditLog`—while delivering immediate user value (real Slack/Teams/webhook alerts for `low_stock_alert` and `daily_ops_summary`) with only 1 migration and 0 new infrastructure.

**Acceptance Criteria:**
1. `admin`/`owner` can store a webhook URL/signing secret on `IntegrationConnection` (encrypted at rest; never returned in `GET`/`POST` responses or logs).
2. `POST /api/integrations/{workspace_id}/{provider_key}/test` verifies SSRF-safe connectivity and records an `AuditLog` entry.
3. Approving and running an `AutomationWorkflow` with the webhook connector dispatches a signed HTTP `POST` **only** when `approval_status == "approved"`, `is_enabled == True`, and `kill_switch_triggered == False`.
4. Duplicate `idempotency_key` requests under PostgreSQL concurrency dispatch the outbound webhook **at most once**, and `rate_limit_per_hour` blocks excess dispatches.
5. All existing 202 tests plus new Phase 3.1 PostgreSQL tests pass.
