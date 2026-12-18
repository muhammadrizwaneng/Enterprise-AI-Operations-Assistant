# Security Fixes Report — Phase 2

**Date:** 2026-12-18  
**Scope:** Remediation and regression testing for findings `SEC-001` through `SEC-008` in [SECURITY_AUDIT_REPORT.md](file:///Volumes/ExtendDisk/code/Enterprise%20AI%20Operations%20Assistant/SECURITY_AUDIT_REPORT.md).

---

## Summary of Implemented Fixes

### 1. Authentication Secret Hardening (`SEC-001`)
- **Files:** `backend/app/core/config.py`, `backend/app/main.py`, `backend/app/services/auth_service.py`, `.env.example`
- **Changes:**
  - Removed the predictable default `"dev-local-only-change-auth-secret-key"`.
  - Added `is_weak_or_placeholder_secret()` and `Settings.validate_auth_secret()` requiring >= 32 chars, >= 10 unique chars, and rejecting known placeholders whenever `app_env` is outside local dev/test (`development`, `dev`, `local`, `test`, `testing`).
  - Added `validate_runtime_security()` inside FastAPI `lifespan()` so production startup aborts immediately if `AUTH_SECRET_KEY` is missing or weak.
  - Added `repr=False` on `auth_secret_key`, `openai_api_key`, and `anthropic_api_key`.
  - In local development/test with blank `AUTH_SECRET_KEY`, a process-random ephemeral secret is generated via `secrets.token_urlsafe(48)`.

### 2. PHI/PII Data Leakage Prevention (`SEC-002`)
- **Files:** `backend/app/services/data_import_service.py`, `backend/app/api/platform_ops.py`
- **Changes:**
  - Expanded `PHI_PII_COLUMN_PATTERNS` (`patient`, `prescription`, `diagnosis`, `dob`, `ssn`, `cnic`, `email`, `phone`, `address`, `credit_card`, `iban`, etc.) and added value-level regex detection/masking (`contains_pii_pattern`, `redact_pii_value`, `redact_row`).
  - `preview_upload()` now redacts sensitive columns and inline PII patterns in `sample_rows`.
  - `commit_tabular_import()` redacts `raw_row` before creating `ImportRejectedRow`, persisting `DataImportJob.rejected_samples`, or returning `rejected_rows_detail`.
  - Added `validate_column_mapping()` to enforce canonical field allowlists, verify source columns exist, and block mapping detected PHI/PII columns into canonical business fields without an approved policy.
  - Sanitized date/currency validation errors so raw cell values are never echoed back in error strings.
  - **Limitation Notice:** Header/regex PHI/PII detection is a defense-in-depth safeguard and does **not** guarantee HIPAA, GDPR, or local healthcare compliance; formal data-handling policies and BAAs/legal review are still required before handling regulated data.

### 3. Workspace RBAC & Last-Owner Protection (`SEC-003`)
- **Files:** `backend/app/services/auth_service.py`, `backend/app/api/platform_auth.py`, `backend/app/schemas/auth_workspace.py`
- **Changes:**
  - Added `assign_workspace_member_role()` and `remove_workspace_member()`:
    - Only an existing `owner` can assign `"owner"` or modify/remove an existing `"owner"`.
    - `admin` privilege escalation attempts return `403 Forbidden` and emit `workspace.privilege_escalation_blocked` audit logs.
    - Demoting or removing the last remaining `"owner"` is blocked with `400 Bad Request`.
  - Added server-side `PATCH` and `DELETE /api/workspaces/{workspace_id}/members/{target_account_id}` endpoints enforcing the same rules.

### 4. Data Import Hardening (`SEC-004`)
- **Files:** `backend/app/services/data_import_service.py`, `backend/app/api/platform_ops.py`
- **Changes:**
  - Bounded upload reading (`_read_bounded_upload`) with 5 MB ceiling (`413 Content Too Large`).
  - Restricted extensions to `.csv` and `.xlsx` with magic-byte checks (`PK\x03\x04` for `.xlsx`, binary rejection for `.csv`).
  - Added `.xlsx` ZIP-bomb limit (20 MB uncompressed), XML `<!DOCTYPE`/`<!ENTITY` XXE guard, and max row (10,000) / column (50) bounds.
  - Validated `entity_type` allowlist and wrapped per-record insertion in `db.begin_nested()` savepoints for race-safe duplicate handling.

### 5. Tenant Isolation & Integration Secret Redaction (`SEC-007`)
- **Files:** `backend/app/api/platform_ops.py`, `backend/app/services/auth_service.py`
- **Changes:**
  - Replaced top-level-only integration config filtering with recursive `sanitize_sensitive_dict()`.
  - Added tenant-scoped `DELETE /api/reports/{workspace_id}/{report_id}` and `DELETE /api/documents/{workspace_id}/{document_id}` (admin+ only, `workspace_id` enforced in `WHERE`).
  - Verified every query across all 9 tenant-scoped models filters by `workspace_id` and enforces `require_workspace_access`.

### 6. Automation Safety & Concurrency (`SEC-005`)
- **Files:** `backend/app/services/automation_service.py`, `backend/app/api/platform_ops.py`
- **Changes:**
  - Reserved idempotency slots atomically via `db.begin_nested()` + `IntegrityError` recovery before executing `_run_controlled_action` so concurrent duplicate requests execute at most once.
  - Enforced `rate_limit_per_hour` (`blocked_rate_limited`).
  - Locked `action_type` and `execution_mode: "internal_controlled"` to controlled templates.
  - Restricted workflow execution (`run_workflow_route`) to `admin`/`owner`, and high-risk `refund_review_action` approval to `owner` only.
  - Explicitly documented across template descriptions and execution payloads that current actions are internal controlled operations, **not** live Shopify/WhatsApp/Email external API calls.

### 7. Tenant RAG Prompt-Injection Hardening (`SEC-006`)
- **Files:** `backend/app/services/tenant_rag_service.py`
- **Changes:**
  - Moved retrieved document text out of the `system` message into the `user` message wrapped in `<UNTRUSTED_WORKSPACE_DOCUMENT>` tags, neutralizing tag breakouts (`[filtered-tag]`) and adding explicit anti-injection instructions in the `system` message.
  - Avoided logging raw document text or user questions.

### 8. Audit Logging & Immutability (`SEC-008`)
- **Files:** `backend/app/models/platform.py`, `backend/app/services/auth_service.py`, `backend/app/api/platform_auth.py`, `backend/app/db/migrations/001_audit_logs_nullable_workspace.sql`
- **Changes:**
  - Made `AuditLog.workspace_id` nullable so `auth.register`, `auth.login_success`, `auth.login_failed`, and `auth.login_disabled` are recorded cleanly, alongside `authorization.denied` and `workspace.privilege_escalation_blocked`.
  - Applied `sanitize_sensitive_dict()` to all `AuditLog.details`.
  - Added SQLAlchemy `before_update` and `before_delete` event listeners on `AuditLog` raising `ValueError`.
  - **Enforcement Note:** Immutability is enforced at the SQLAlchemy ORM/application layer; database-level enforcement against out-of-band SQL requires PostgreSQL `REVOKE UPDATE, DELETE ON audit_logs` or DB triggers.
