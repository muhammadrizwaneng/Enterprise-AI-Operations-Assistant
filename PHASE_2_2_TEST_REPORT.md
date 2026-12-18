# Phase 2.2 — Test Execution Report

**Date:** 2026-12-18  
**Branch:** `phase-2.2-security-hardening`  
**Target Database:** Local PostgreSQL (`127.0.0.1:5432`, database `enterprise_ai`)

---

## 1. Test Commands Executed & Actual Output

### A. Targeted Regression & Phase 2.2 PostgreSQL Suite
Command:
```bash
.venv/bin/pytest tests/test_phase2_2_security_pg.py tests/test_security_regression.py tests/test_platform_acceptance.py tests/test_chat.py -v
```
Result: **`25 passed, 1 warning in 3.18s`** (0 failed, 0 skipped, 0 errors; warning is Starlette `httpx` deprecation warning in `TestClient`).

Breakdown:
- `tests/test_security_regression.py`: **8 passed** (in-memory SQLite isolation)
- `tests/test_platform_acceptance.py`: **8 passed** (in-memory SQLite isolation)
- `tests/test_chat.py`: **5 passed** (live PostgreSQL `enterprise_ai`)
- `tests/test_phase2_2_security_pg.py`: **4 passed** (isolated PostgreSQL schema `phase2_2_test_*` with migrations `002` & `003` applied twice for idempotency):
  1. `test_token_lifecycle_logout_password_change_disabled_and_expired` — verifies valid token, malformed/expired token rejection, `POST /api/auth/logout` revocation, `POST /api/auth/change-password` revocation, and disabled account rejection (`401` on `/api/auth/me`, `403` on `/api/auth/login`).
  2. `test_postgresql_audit_log_immutability_trigger_and_orm_guards` — verifies normal `INSERT` succeeds, ORM `UPDATE`/`DELETE` raise `ValueError`, and direct SQL `UPDATE`/`DELETE` raise PostgreSQL `DBAPIError` (`append-only`) from trigger `trg_audit_logs_immutable`.
  3. `test_pg_concurrent_last_owner_protection_and_role_changes` — verifies concurrent `assign_workspace_member_role` and `remove_workspace_member` across two PostgreSQL threads serialize via `SELECT ... FOR UPDATE` on `Workspace`, leaving exactly 1 owner intact.
  4. `test_pg_concurrent_automation_idempotency_and_rate_limit` — verifies 5 concurrent PostgreSQL threads with the same `idempotency_key` execute `_run_controlled_action` once, and 4 concurrent threads with distinct keys respect `rate_limit_per_hour=2` (1 succeeds, 3 `blocked_rate_limited`).

### B. Full Test Suite Against PostgreSQL
Command:
```bash
.venv/bin/pytest -q
```
Result: **`202 passed, 1 warning in 4.30s`** (0 failed, 0 skipped, 0 errors)

### C. Migration Idempotency Check on Live PostgreSQL (`enterprise_ai`)
- Applied `002_platform_accounts_token_version.sql` once and `003_audit_logs_immutability_trigger.sql` twice consecutively in a transaction against `enterprise_ai`: exited with code `0` (`Migrations 002 and 003 applied (003 executed twice for idempotency)`).
