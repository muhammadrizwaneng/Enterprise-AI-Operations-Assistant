# Phase 3.1B — Signed Outbound Webhook Connector Test Report

**Date:** 2026-12-18  
**Target Database:** Local PostgreSQL (`127.0.0.1:5432`, database `enterprise_ai`)  
**External HTTP:** Mocked via `monkeypatch` on `httpx.Client` and `socket.getaddrinfo` (zero real outbound requests).

---

## 1. Test Commands Executed & Actual Results

### A. Phase 3.1B PostgreSQL Webhook Tests
Command:
```bash
.venv/bin/pytest tests/test_phase3_1b_webhook_pg.py -v
```
Result: **`6 passed, 1 warning in 1.96s`** (0 failed, 0 skipped, 0 errors)

Tests verified:
1. `test_hmac_signature_generation_and_verification` — verifies HMAC-SHA256 header generation, constant-time verification, tampered-body rejection, expired-timestamp rejection, and wrong-delivery-ID rejection.
2. `test_ssrf_protections_and_event_validation` — verifies production HTTPS enforcement, rejection of `localhost`, `.local`, `.internal`, `127.0.0.1`, `::1`, `10.0.0.5`, `172.16.0.10`, `192.168.1.1`, `169.254.169.254`, `0.0.0.0`, embedded URL credentials, private-IP DNS resolution, dual DNS answers containing a private IP, IPv4-mapped IPv6 / link-local addresses, and unsupported event types.
3. `test_pinned_transport_prevents_dns_rebinding_and_preserves_tls_sni` — verifies `PinnedPublicIPSyncBackend` + `PinnedPublicIPTransport` connect strictly to the pre-validated public IP even when DNS flips to `127.0.0.1` before connection, while preserving the original `Host` header, TLS `server_hostname` (SNI), `ssl.CERT_REQUIRED`, `check_hostname=True`, and blocking `302` redirects.
4. `test_webhook_config_rbac_isolation_and_secret_preservation` — verifies `401` unauthenticated, `403` for `member` and cross-tenant users, encrypted secret storage via Phase 3.1A vault, secret preservation when `signing_secret` is omitted on `PUT`, zero secret leakage in responses/DB/audit logs, and `DELETE` RBAC.
5. `test_webhook_automation_dispatch_signing_approval_and_idempotency` — verifies unapproved workflows are blocked with zero HTTP calls, approved workflows dispatch signed requests with redacted payloads, duplicate `idempotency_key` runs send zero duplicate HTTP requests, and `GET /webhooks/deliveries` records outcomes without secrets.
6. `test_webhook_redirect_timeout_oversized_and_retry_failures` — verifies `302` redirect rejection + retry to `200`, `httpx.ReadTimeout` safe failure, oversized response (`> 16 KB`) abortion, and oversized outbound payload (`> 64 KB`) rejection.

### B. Complete Test Suite Against PostgreSQL
Command:
```bash
.venv/bin/pytest -q
```
Result: **`213 passed, 1 warning in 11.75s`** (0 failed, 0 skipped, 0 errors; warning is Starlette `httpx` deprecation warning in `TestClient`).
