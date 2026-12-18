# Phase 3.1B — Signed Outbound Webhook Notification Connector Implementation Report

**Date:** 2026-12-18  
**Branch:** `phase-3.1b-outbound-webhook-connector`  
**Scope:** Tenant-isolated, SSRF-hardened, HMAC-SHA256 signed outbound webhook connector integrated with controlled automation workflows (no inbound webhooks, no new infrastructure).

---

## 1. Implementation Summary

### A. Webhook Connector Service (`backend/app/services/webhook_connector_service.py`)
- **SSRF Protection (`validate_webhook_url`, `_assert_public_ip`):**
  - Enforces `https` in non-development environments (`https`/`http` in `DEV_ENVIRONMENTS`).
  - Rejects embedded URL credentials, URL fragments, invalid ports, `localhost`, `.localhost`, `.local`, `.internal`, `.arpa`, `.home`, `.lan`, and `.corp` hostnames.
  - Resolves DNS via `socket.getaddrinfo()` and rejects any private, loopback, link-local (e.g. `169.254.169.254`), multicast, reserved, unspecified, or non-global IP (including IPv4-mapped IPv6).
  - Binds the validated public IP directly to the outbound socket via `PinnedPublicIPSyncBackend` (`httpcore.SyncBackend`) and `PinnedPublicIPTransport` (`httpx.HTTPTransport` + `httpcore.ConnectionPool`), preventing DNS rebinding between validation and TCP connect while preserving the original hostname for `Host`, TLS SNI, and `verify=True` certificate verification.
  - Disables redirects (`follow_redirects=False`) and proxy env vars (`trust_env=False`).
  - Enforces strict timeouts (`connect=3.0s`, `read=5.0s`), `64 KB` outbound payload limit, and `16 KB` response size limit.
- **HMAC-SHA256 Signing & Verification (`sign_webhook_payload`, `verify_webhook_signature`):**
  - Signature header: `X-NovaForge-Signature-256: t=<unix_ts>,v1=<hex_hmac_sha256>`
  - Signed message: `"{timestamp}.{delivery_id}." + raw_utf8_json_body`
  - Accompanying headers: `Content-Type: application/json`, `X-NovaForge-Event`, `X-NovaForge-Delivery-Id`, `X-NovaForge-Idempotency-Key`, `X-NovaForge-Timestamp`.
  - Verification helper uses `hmac.compare_digest` and a 300-second replay window.
- **Approved Events (`APPROVED_WEBHOOK_EVENTS`):**
  - `automation.ops_summary`, `automation.low_stock_alert`, `automation.sla_reminder`, `automation.financial_refund_review`, `automation.workflow_executed`.
- **Vault Integration:** Signing secrets are encrypted/decrypted via Phase 3.1A `credential_vault_service.py` (`IntegrationConnection` with `provider_key="outbound_webhook"`). Updating webhook config without `signing_secret` preserves the existing encrypted secret.

### B. Automation Integration (`backend/app/services/automation_service.py`)
- Added `webhook_notification` to `CONTROLLED_TEMPLATES` (`requires_approval=True`).
- Integrated `dispatch_workspace_webhook()` into `execute_workflow()` after approval, enabled, pause/kill-switch, rate-limit, and atomic idempotency checks.
- Reuses `execute_workflow()`'s existing `max_retries` loop and idempotency key deduplication.

### C. Database & API (`backend/app/models/platform.py`, `005_webhook_deliveries.sql`, `backend/app/api/platform_ops.py`, `backend/app/schemas/operations.py`)
- Added `WebhookDelivery` ORM model and idempotent migration `005_webhook_deliveries.sql` (`uq_webhook_delivery_workspace_idem_attempt`).
- Added endpoints:
  - `GET /api/integrations/{workspace_id}/webhooks` (`member`+ metadata only, never exposes secrets)
  - `PUT /api/integrations/{workspace_id}/webhooks` (`admin`+ create/update)
  - `DELETE /api/integrations/{workspace_id}/webhooks` (`admin`+ delete)
  - `GET /api/integrations/{workspace_id}/webhooks/deliveries` (`member`+ delivery history)

---

## 2. Receiver Verification Example (Python)

```python
import hashlib, hmac, time

def verify(secret: str, timestamp: str, delivery_id: str, raw_body: bytes, sig_header: str) -> bool:
    if abs(int(time.time()) - int(timestamp)) > 300:
        return False
    parts = dict(item.split("=", 1) for item in sig_header.split(",") if "=" in item)
    if parts.get("t") != timestamp:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{delivery_id}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, parts.get("v1", ""))
```

---

## 3. Deferred Limitations & Operational Requirements
1. **Synchronous Delivery:** Webhook dispatch runs synchronously inside `execute_workflow()` using its existing retry loop (no background worker queue/DLQ introduced in this milestone).
2. **Egress Network Policy:** Pre-flight DNS validation narrows DNS rebinding windows; production deployments should also enforce an egress firewall/network policy blocking RFC1918 and link-local ranges from application containers.
3. **Single Webhook Endpoint per Workspace:** Uses `IntegrationConnection` (`uq_workspace_integration` with `provider_key="outbound_webhook"`).
4. **No Inbound Webhooks:** Outbound-only in Phase 3.1B.
