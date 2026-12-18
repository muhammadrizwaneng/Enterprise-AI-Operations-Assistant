# Phase 3.1A — Independent Adversarial Security Review

**Target:** Encrypted Integration Vault (Phase 3.1A)  
**Branch:** `phase-3.1a-encrypted-integration-vault`  
**Initial Pre-Remediation Verdict:** Not ready — security issues remain  
**Final Post-Remediation Verdict:** **Verified and ready to commit**

---

## Part 1 — Final Post-Remediation Verification & Evidence

All High, Medium, and test-coverage findings identified during the initial adversarial review have been remediated and independently verified against the actual source code and live PostgreSQL test suite.

### Final Findings Disposition Table

| ID | Severity | Area | Title | Final Status |
|---|---|---|---|---|
| F-01 | High | Dependencies | `cryptography==51.0.1` missing from `backend/requirements.txt` | **Remediated** |
| F-02 | High | Configuration | Production startup succeeds without `INTEGRATION_ENCRYPTION_KEY` | **Remediated** |
| F-03 | Medium | Cryptography | Unvalidated nonce/ciphertext length in `decrypt_credentials()` can raise unhandled `ValueError` | **Remediated** |
| F-04 | Medium | Configuration / Crypto | `INTEGRATION_ENCRYPTION_KEY_VERSION` lacks format/length validation and active-version enforcement | **Remediated** |
| F-05 | Low | Database / Migration | No DB `CHECK` constraint linking `encrypted_credentials`, `credential_key_version`, and `credentials_updated_at` | Deferred (non-blocking follow-up) |
| F-06 | Low | API / Updates | `PUT` replaces entire credential object; partial updates overwrite omitted keys | Documented (non-blocking follow-up) |
| F-07 | Low | Tests | Missing coverage for unique nonces, metadata-preserved updates, null legacy rows, and startup guard | **Remediated** |
| F-08 | Informational | Cryptography / Ops | No key rotation / multi-key keyring support; changing active key renders existing credentials undecryptable | Documented limitation |
| F-09 | Informational | Cryptography / Dev | Ephemeral dev key (`os.urandom(32)`) invalidates dev credentials on process restart | Expected dev behavior |

### Final Remediation Verification Evidence

- **F-01 (`backend/requirements.txt`):** Pinned `cryptography==51.0.1`. Verified `.venv/bin/python -m pip show cryptography` reports `Version: 51.0.1` and `app.services.credential_vault_service` imports cleanly.
- **F-02 (`backend/app/core/config.py`, `.env.example`, `tests/test_security_regression.py`):** Added `integration_vault_enabled: bool = True` (`INTEGRATION_VAULT_ENABLED=true`) and updated `validate_runtime_security()` to call `validate_encryption_config(active, require_key=bool(active.integration_vault_enabled))`. Verified in `test_missing_production_encryption_config_fails_safely`.
- **F-03 (`backend/app/services/credential_vault_service.py`):** Updated `decrypt_credentials()` to enforce single `:` and `.` delimiters, canonical URL-safe base64 (`validate=True`), 12-byte nonce, `>= 16`-byte ciphertext+tag, and catch `(InvalidTag, ValueError)` as `CredentialEncryptionError`. Verified in `test_malformed_envelopes_nonces_and_key_versions_rejected`.
- **F-04 (`backend/app/core/config.py`, `backend/app/services/credential_vault_service.py`):** Added `validate_encryption_key_version()` (`^[A-Za-z0-9_-]{1,20}$`) and enforced `key_version == active_version` in `decrypt_credentials()`. Verified in `test_aes256_gcm_round_trip_wrong_key_tamper_and_aad_isolation` and `test_malformed_envelopes_nonces_and_key_versions_rejected`.
- **F-07 (`tests/test_phase3_1a_vault_pg.py`):** Expanded to 5 PostgreSQL-backed tests covering all 17 security scenarios (unique nonces, malformed envelopes/nonces/encodings, invalid/overlength key versions, production startup guard, cross-tenant and member RBAC denials, null legacy rows, and metadata-preserved updates).
- **Final Regression Suites (PostgreSQL):**
  - `.venv/bin/pytest tests/test_phase3_1a_vault_pg.py -v` → `5 passed, 1 warning in 1.40s`
  - `.venv/bin/pytest tests/test_phase2_2_security_pg.py tests/test_security_regression.py -v` → `12 passed, 1 warning in 3.55s`
  - `.venv/bin/pytest -q` → `207 passed, 1 warning in 4.76s` (0 failed, 0 skipped, 0 errors)

---

## Part 2 — Historical Pre-Remediation Adversarial Findings (Baseline Audit Snapshot)

> [!NOTE]
> The section below preserves the **original pre-remediation findings** recorded before fixes were applied, for audit traceability. All High, Medium, and test-coverage items below (`F-01`, `F-02`, `F-03`, `F-04`, `F-07`) have since been resolved and verified in Part 1.

### Initial Pre-Remediation Executive Summary

Phase 3.1A initially implemented an AES-256-GCM credential vault (`credential_vault_service.py`) with tenant- and provider-bound Associated Authenticated Data (AAD), RBAC-gated CRUD endpoints in `platform_ops.py`, PostgreSQL migration `004_integration_encrypted_credentials.sql`, and three tests in `tests/test_phase3_1a_vault_pg.py` (all 3 passed when executed against local PostgreSQL).

At the time of the initial review, **three blocking issues** and several defense-in-depth gaps were identified:

1. **High (now remediated):** `cryptography==51.0.1` was installed in `.venv` but **omitted from `backend/requirements.txt`**, causing guaranteed `ModuleNotFoundError` in any clean deployment.
2. **High (now remediated):** `validate_runtime_security()` called `validate_encryption_config(active, require_key=False)`, allowing **production startup to succeed without `INTEGRATION_ENCRYPTION_KEY`** (contradicting `.env.example` and deferring failure to runtime HTTP 500s).
3. **Medium (now remediated):** `decrypt_credentials()` did not validate nonce length or GCM tag length before calling `AESGCM.decrypt()`, allowing malformed envelopes (e.g., empty nonce) to raise an **unhandled `ValueError`** instead of `CredentialEncryptionError`, and `INTEGRATION_ENCRYPTION_KEY_VERSION` was not validated against delimiter characters (`:`, `.`) or the `VARCHAR(20)` column limit.

### Historical Detailed Findings (Pre-Remediation)

### [F-01] High — `cryptography==51.0.1` Missing from Dependency Manifest

- **File & Symbol:** `backend/requirements.txt` (entire file); `backend/app/services/credential_vault_service.py` (`L11-L12`)
- **Evidence:**
  - `pip show cryptography` in `.venv` reports `cryptography` version `51.0.1` installed.
  - `backend/requirements.txt` (`L1-L15`) lists 15 packages (`fastapi`, `uvicorn[standard]`, `sqlalchemy`, `psycopg[binary]`, `pydantic`, `pydantic-settings`, `python-dotenv`, `faker`, `pandas`, `pytest`, `httpx`, `jinja2`, `python-multipart`, `pgvector`, `openpyxl`) and **does not include `cryptography`**. No `pyproject.toml` or lockfile exists in the repository.
- **Operational Impact:** Any CI build, Docker image, or production deployment built from `backend/requirements.txt` will fail at application startup when `platform_ops.py` imports `credential_vault_service.py` (`ModuleNotFoundError: No module named 'cryptography'`).
- **Recommended Remediation:** Pin `cryptography==51.0.1` in `backend/requirements.txt` and verify a clean virtual environment install.

---

### [F-02] High — Production Startup Succeeds Without `INTEGRATION_ENCRYPTION_KEY`

- **File & Function:** `backend/app/core/config.py` — `validate_runtime_security()` (`L225-L238`); `backend/app/main.py` — `lifespan()` (`L25-L29`); `.env.example` (`L48`)
- **Evidence:**
  - `backend/app/core/config.py:238`:
    ```python
    validate_encryption_config(active, require_key=False)
    ```
  - `.env.example:48` states: `# Production startup FAILS if INTEGRATION_ENCRYPTION_KEY is missing or invalid.`
  - `tests/test_phase3_1a_vault_pg.py:198` only tests `validate_encryption_config(prod_cfg_no_key, require_key=True)`, which masks the fact that `validate_runtime_security()` passes `require_key=False`.
- **Exploit Scenario / Operational Impact:** A misconfigured production deployment (`APP_ENV=production`) with `INTEGRATION_ENCRYPTION_KEY=""` passes `lifespan` startup checks and serves traffic. Any subsequent attempt by a workspace admin to store or rotate credentials (`POST` / `PUT /api/integrations/{workspace_id}/{provider_key}/credentials`) fails with HTTP 500 (`CredentialEncryptionError`), causing silent operational outage until a credential write is attempted.
- **Recommended Remediation:** Pass `require_key=True` inside `validate_runtime_security()` for non-development environments (unless an explicit feature flag disables the vault), and add a test calling `validate_runtime_security()` directly on a production `Settings` object with an empty key.

---

### [F-03] Medium — Unvalidated Nonce and Ciphertext Length in `decrypt_credentials()`

- **File & Function:** `backend/app/services/credential_vault_service.py` — `decrypt_credentials()` (`L94-L125`)
- **Evidence:**
  ```python
  key_version, rest = envelope.split(":", 1)
  nonce_b64, ct_b64 = rest.split(".", 1)
  nonce = _b64decode(nonce_b64)
  ciphertext = _b64decode(ct_b64)
  ...
  try:
      plaintext = aesgcm.decrypt(nonce, ciphertext, aad)
  except InvalidTag as exc:
      raise CredentialEncryptionError(
          "Credential decryption failed authentication check."
      ) from exc
  ```
- **Exploit Scenario / Operational Impact:**
  - `decrypt_credentials()` does not check that `len(nonce) == 12` or `len(ciphertext) >= 16` (AES-GCM tag size), nor does it reject extra `.` delimiters in `rest`.
  - If `nonce` is empty (e.g., an envelope like `"v1:.AAAA"` from corrupted storage or future caller input), `AESGCM.decrypt()` raises an **unhandled `ValueError`** (`Nonce must be between 1 and 2**31 - 1 bytes`) rather than `InvalidTag`, bypassing `except InvalidTag` and leaking an unhandled exception instead of `CredentialEncryptionError`.
- **Recommended Remediation:** Validate `len(nonce) == 12`, `len(ciphertext) >= 16`, and `rest.count(".") == 1` before calling `AESGCM.decrypt()`, raising `CredentialEncryptionError` on any violation; also catch `(InvalidTag, ValueError)` around `aesgcm.decrypt()`.

---

### [F-04] Medium — `INTEGRATION_ENCRYPTION_KEY_VERSION` Lacks Format/Length Validation and Active-Version Enforcement

- **File & Function:** `backend/app/services/credential_vault_service.py` — `_resolve_vault_key()` (`L37-L62`), `decrypt_credentials()` (`L108-L117`); `backend/app/core/config.py` (`L176`); `backend/app/models/platform.py` (`L294`)
- **Evidence:**
  - `IntegrationConnection.credential_key_version` is `String(20)` (`VARCHAR(20)`).
  - `Settings.integration_encryption_key_version` is an unvalidated `str = "v1"`.
  - `decrypt_credentials()` extracts `key_version` from the stored envelope (`L109`) and ignores `_active_version` (`L116`), passing the envelope's `key_version` into `_build_aad(workspace_id, provider_key, key_version)`.
- **Exploit Scenario / Operational Impact:**
  1. Setting `INTEGRATION_ENCRYPTION_KEY_VERSION` to a string containing `:` or `.` (e.g., `v1.0` or `prod:v1`) corrupts envelope parsing (`split(":", 1)` / `split(".", 1)`), and a value > 20 chars causes a PostgreSQL `StringDataRightTruncation` HTTP 500 on credential write.
  2. Changing `INTEGRATION_ENCRYPTION_KEY_VERSION` from `v1` to `v2` without changing the key bytes does not reject `v1` envelopes because `_active_version` is ignored; conversely, changing the key bytes causes `InvalidTag` rather than a clear key-version mismatch error.
- **Recommended Remediation:** Validate `integration_encryption_key_version` in `Settings` (e.g., regex `^[A-Za-z0-9_-]{1,20}$`). In `decrypt_credentials()`, verify `key_version == _active_version` (until a multi-key keyring is implemented) and raise `CredentialEncryptionError` on version mismatch.

---

### [F-05] Low — Database Metadata Can Become Inconsistent with Ciphertext

- **File:** `backend/app/db/migrations/004_integration_encrypted_credentials.sql` (`L1-L6`); `backend/app/models/platform.py` (`L293-L297`)
- **Evidence:** Migration 004 adds three independent nullable columns (`encrypted_credentials TEXT NULL`, `credential_key_version VARCHAR(20) NULL`, `credentials_updated_at TIMESTAMPTZ NULL`) without a `CHECK` constraint.
- **Operational Impact:** Direct SQL updates, partial migrations, or interrupted manual fixes can leave `encrypted_credentials IS NOT NULL` while `credential_key_version IS NULL` (or vice versa), causing `IntegrationOut` to report `has_credentials=True` with `credential_key_version=None`.
- **Recommended Remediation:** Add a `CHECK` constraint (e.g., all three columns `NULL` together or all three `NOT NULL` together) in a follow-up migration.

---

### [F-06] Low — `PUT` Replaces Entire Credential Object

- **File & Function:** `backend/app/api/platform_ops.py` — `update_integration_credentials()` (`L500-L545`)
- **Evidence:** `PUT /api/integrations/{workspace_id}/{provider_key}/credentials` encrypts `payload.credentials` as-is and overwrites `conn.encrypted_credentials`.
- **Operational Impact:** While semantically standard for `PUT` (full replacement), callers expecting partial updates (e.g., rotating `api_key` without re-sending `webhook_secret`) will overwrite omitted keys.
- **Recommended Remediation:** Document clearly in the OpenAPI docstring and schema that `PUT` performs full replacement of the credentials dictionary; add a `PATCH` merge flow only if partial rotation is needed later.

---

### [F-07] Low — Test Coverage Gaps in `tests/test_phase3_1a_vault_pg.py`

- **File:** `tests/test_phase3_1a_vault_pg.py` (`L1-L376`)
- **Evidence:** Executed `.venv/bin/pytest tests/test_phase3_1a_vault_pg.py -v` against PostgreSQL: **3 passed in 1.23s**.
- **Missing Test Cases:**
  1. **Unique nonce generation:** No test encrypts the same payload twice and asserts different nonces / envelopes.
  2. **Startup guard gap:** `validate_runtime_security()` is not tested for missing `INTEGRATION_ENCRYPTION_KEY` (only `validate_encryption_config(..., require_key=True)` is tested).
  3. **Existing records with `NULL` credential columns:** No test inserts `IntegrationConnection` rows before applying migration 004 (or tests `DELETE` on `NULL` credentials, or `POST /api/integrations/{workspace_id}` metadata updates preserving existing `encrypted_credentials`).
  4. **Additional RBAC & error-path checks:** Member `PUT`, unauthenticated `401`, cross-tenant `GET` / `DELETE`, and malformed-envelope `ValueError` handling are not explicitly covered.
- **Recommended Remediation:** Add unit and PostgreSQL integration tests covering all items above.

---

### [F-08] Informational — No Key Rotation / Multi-Key Support

- **File & Function:** `backend/app/services/credential_vault_service.py` — `_resolve_vault_key()` (`L37-L62`)
- **Evidence:** Only a single active key (`INTEGRATION_ENCRYPTION_KEY`) is supported.
- **Operational Impact:** Rotating `INTEGRATION_ENCRYPTION_KEY` in production immediately renders all existing `encrypted_credentials` rows undecryptable until re-encrypted or re-entered.
- **Recommended Remediation:** Document this limitation for Phase 3.1A operations and plan a multi-key keyring + background re-encryption workflow for a future milestone.

---

### [F-09] Informational — Ephemeral Development Key Invalidates Dev Credentials on Restart

- **File & Function:** `backend/app/services/credential_vault_service.py` (`L21, L59-L62`)
- **Evidence:** When `INTEGRATION_ENCRYPTION_KEY` is blank in `DEV_ENVIRONMENTS`, `_EPHEMERAL_DEV_VAULT_KEY = os.urandom(32)` is generated per process.
- **Operational Impact:** Credentials stored in local development without `INTEGRATION_ENCRYPTION_KEY` set in `.env` become undecryptable after server restart. This is safe (never falls back to plaintext) and expected for zero-config local dev.

---

### Historical Pre-Remediation Verification Checklist (Baseline Snapshot)

1. **Cryptographic Review:** AES-256-GCM via `cryptography.hazmat.primitives.ciphers.aead.AESGCM`, 12-byte `os.urandom(12)` nonce, tag verification via `InvalidTag`, 32-byte key parsing, `repr=False` on `Settings.integration_encryption_key`, and AAD binding `workspace_id:provider_key:key_version` are implemented. Gaps: F-03, F-04, F-08, F-09.
2. **Tenant Isolation:** `list_integrations`, `get_integration_metadata`, `upsert_integration`, `create_integration_credentials`, `update_integration_credentials`, and `delete_integration_credentials` all enforce `require_workspace_access(..., min_role="member"|"admin")` and filter by `workspace_id` + `provider_key`. Workspace membership/owner mutations in `auth_service.py` use `with_for_update()` and prevent privilege escalation or last-owner removal; no API exposes credentials to any role.
3. **API and Secret Exposure:** `IntegrationOut` never includes plaintext or `encrypted_credentials`. `db_browser.py` `ALLOWED_TABLES` excludes `integration_connections`. `AuditLog` records only `key_version` and `field_count` (plus `sanitize_sensitive_dict`). `IntegrationConnection` uses default object `__repr__`. Gap: F-06.
4. **Encryption Configuration:** Malformed keys fail fast in `Settings.validate_auth_secret()`. Gap: F-02 (`require_key=False` in `validate_runtime_security()`).
5. **Database and Migration Review:** `004_integration_encrypted_credentials.sql` is idempotent (`ALTER TABLE IF EXISTS ... ADD COLUMN IF NOT EXISTS`), uses `NULL` columns compatible with existing rows, and preserves `uq_workspace_integration`. No rollback script exists (dropping columns would destroy stored credentials). Gap: F-05.
6. **Dependency Review:** Gap: F-01 (`cryptography==51.0.1` missing from `backend/requirements.txt`).
7. **Test Review:** All 3 tests in `tests/test_phase3_1a_vault_pg.py` passed against PostgreSQL (`3 passed, 1 warning in 1.23s`). Gaps: F-07.
