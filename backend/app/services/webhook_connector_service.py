"""Signed outbound webhook notification connector with SSRF protection and vault integration."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import socket
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpcore
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import DEV_ENVIRONMENTS, Settings, get_settings
from app.models.platform import (
    AutomationExecution,
    AutomationWorkflow,
    IntegrationConnection,
    PlatformAccount,
    WebhookDelivery,
    Workspace,
)
from app.services.auth_service import record_audit_event, sanitize_sensitive_dict
from app.services.credential_vault_service import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)

WEBHOOK_PROVIDER_KEY = "outbound_webhook"

APPROVED_WEBHOOK_EVENTS: frozenset[str] = frozenset(
    {
        "automation.ops_summary",
        "automation.low_stock_alert",
        "automation.sla_reminder",
        "automation.financial_refund_review",
        "automation.workflow_executed",
    }
)

TEMPLATE_TO_WEBHOOK_EVENT: dict[str, str] = {
    "daily_ops_summary": "automation.ops_summary",
    "low_stock_alert": "automation.low_stock_alert",
    "deadline_or_sla_reminder": "automation.sla_reminder",
    "refund_review_action": "automation.financial_refund_review",
    "webhook_notification": "automation.workflow_executed",
}

MAX_WEBHOOK_URL_LENGTH = 2048
MAX_WEBHOOK_PAYLOAD_BYTES = 65_536
MAX_WEBHOOK_RESPONSE_BYTES = 16_384
WEBHOOK_CONNECT_TIMEOUT_S = 3.0
WEBHOOK_READ_TIMEOUT_S = 5.0
SIGNATURE_TOLERANCE_SECONDS = 300

_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".arpa",
    ".home",
    ".lan",
    ".corp",
)


class WebhookValidationError(ValueError):
    """Raised when webhook configuration, event type, or payload is invalid."""


class WebhookSecurityError(ValueError):
    """Raised when a webhook destination violates SSRF or transport security rules."""


class WebhookDeliveryError(RuntimeError):
    """Raised when outbound webhook delivery fails safely without leaking secrets."""


def _assert_public_ip(raw_ip: str) -> None:
    """Reject any non-global, private, loopback, link-local, multicast, or reserved IP."""
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError as exc:
        raise WebhookSecurityError("Invalid webhook destination IP address.") from exc

    if ip.version == 6 and ip.ipv4_mapped is not None:
        _assert_public_ip(str(ip.ipv4_mapped))

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        raise WebhookSecurityError(
            "Webhook destination resolves to a disallowed internal or non-public network address."
        )


def validate_webhook_url(
    url: str, *, settings: Settings | None = None
) -> tuple[str, list[str]]:
    """
    Validate outbound webhook URL scheme, hostname, port, and resolved public IPs.
    Returns (cleaned_url, resolved_public_ips).
    """
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > MAX_WEBHOOK_URL_LENGTH:
        raise WebhookValidationError("Webhook endpoint URL is empty or exceeds maximum length.")

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    cfg = settings or get_settings()
    env_name = (cfg.app_env or "").strip().lower()

    if env_name not in DEV_ENVIRONMENTS:
        if scheme != "https":
            raise WebhookSecurityError("Webhook endpoint URL must use HTTPS in non-development environments.")
    elif scheme not in ("https", "http"):
        raise WebhookSecurityError("Webhook endpoint URL must use HTTPS or HTTP.")

    if parsed.username or parsed.password:
        raise WebhookSecurityError("Webhook endpoint URL must not contain embedded credentials.")
    if parsed.fragment:
        raise WebhookValidationError("Webhook endpoint URL must not contain a URL fragment.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise WebhookValidationError("Webhook endpoint URL must include a valid hostname.")

    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
        raise WebhookSecurityError("Webhook destination hostname is not permitted.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise WebhookValidationError("Webhook endpoint URL contains an invalid port.") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    elif port < 1 or port > 65535:
        raise WebhookValidationError("Webhook endpoint URL port is out of range.")

    # Literal IP address check
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        _assert_public_ip(str(ip))
        return cleaned, [str(ip)]

    # DNS resolution check (validates every returned address)
    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise WebhookSecurityError("Webhook destination host could not be resolved.") from exc

    resolved_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in addr_infos:
        if not sockaddr:
            continue
        addr = str(sockaddr[0])
        _assert_public_ip(addr)
        if addr not in resolved_ips:
            resolved_ips.append(addr)

    if not resolved_ips:
        raise WebhookSecurityError("Webhook destination host did not resolve to any public IP.")

    return cleaned, resolved_ips


def validate_subscribed_events(events: list[str]) -> list[str]:
    """Validate that all subscribed webhook events are explicitly approved."""
    if not events:
        raise WebhookValidationError("At least one approved webhook event must be subscribed.")
    normalized: list[str] = []
    for ev in events:
        cleaned = (ev or "").strip()
        if cleaned not in APPROVED_WEBHOOK_EVENTS:
            raise WebhookValidationError(f"Unsupported webhook event type '{cleaned}'.")
        if cleaned not in normalized:
            normalized.append(cleaned)
    return normalized


def sign_webhook_payload(
    signing_secret: str,
    *,
    timestamp: int,
    delivery_id: str,
    body_bytes: bytes,
) -> str:
    """
    Compute HMAC-SHA256 signature header:
      X-NovaForge-Signature-256: t=<unix_ts>,v1=<hex_hmac_sha256>
    Signed message format: "<timestamp>.<delivery_id>." + raw_body_bytes
    """
    if not signing_secret:
        raise WebhookValidationError("Webhook signing secret is required.")
    signed_message = f"{int(timestamp)}.{delivery_id}.".encode("utf-8") + body_bytes
    digest = hmac.new(
        signing_secret.encode("utf-8"),
        signed_message,
        hashlib.sha256,
    ).hexdigest()
    return f"t={int(timestamp)},v1={digest}"


def verify_webhook_signature(
    signing_secret: str,
    *,
    timestamp: str | int,
    delivery_id: str,
    body_bytes: bytes,
    signature_header: str,
    tolerance_seconds: int = SIGNATURE_TOLERANCE_SECONDS,
    now_ts: int | None = None,
) -> bool:
    """Verify an X-NovaForge-Signature-256 header with constant-time comparison and replay window."""
    if not signing_secret or not signature_header or not delivery_id:
        return False
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False

    current_ts = int(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    if abs(current_ts - ts_int) > max(0, tolerance_seconds):
        return False

    parts: dict[str, str] = {}
    for item in signature_header.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        parts[k.strip()] = v.strip()

    if parts.get("t") != str(ts_int) or not parts.get("v1"):
        return False

    expected_header = sign_webhook_payload(
        signing_secret,
        timestamp=ts_int,
        delivery_id=delivery_id,
        body_bytes=body_bytes,
    )
    expected_sig = expected_header.split("v1=", 1)[1]
    return hmac.compare_digest(expected_sig, parts["v1"])


def upsert_webhook_integration(
    db: Session,
    *,
    workspace_id: UUID,
    actor: PlatformAccount,
    endpoint_url: str,
    subscribed_events: list[str],
    consent_granted: bool,
    signing_secret: str | None = None,
    display_name: str = "Outbound Webhook Connector",
    settings: Settings | None = None,
) -> IntegrationConnection:
    """Create or update the workspace's signed outbound webhook integration."""
    if not consent_granted:
        raise WebhookValidationError(
            "Explicit authorization consent is required before configuring an outbound webhook."
        )

    cleaned_url, _ips = validate_webhook_url(endpoint_url, settings=settings)
    validated_events = validate_subscribed_events(subscribed_events)

    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == WEBHOOK_PROVIDER_KEY,
        )
    )

    secret_cleaned = (signing_secret or "").strip() if signing_secret is not None else None
    if conn is None and not secret_cleaned:
        raise WebhookValidationError("Signing secret is required when creating a webhook integration.")

    now = datetime.now(timezone.utc)
    if conn is None:
        conn = IntegrationConnection(
            workspace_id=workspace_id,
            provider_key=WEBHOOK_PROVIDER_KEY,
            display_name=display_name.strip() or "Outbound Webhook Connector",
            status="connected",
            consent_granted=True,
            config={
                "endpoint_url": cleaned_url,
                "subscribed_events": validated_events,
            },
            last_synced_at=now,
        )
        db.add(conn)
    else:
        conn.display_name = display_name.strip() or conn.display_name
        conn.status = "connected"
        conn.consent_granted = True
        conn.config = {
            "endpoint_url": cleaned_url,
            "subscribed_events": validated_events,
        }
        conn.last_synced_at = now

    if secret_cleaned:
        envelope, key_version = encrypt_credentials(
            {"signing_secret": secret_cleaned},
            workspace_id=workspace_id,
            provider_key=WEBHOOK_PROVIDER_KEY,
            settings=settings,
        )
        conn.encrypted_credentials = envelope
        conn.credential_key_version = key_version
        conn.credentials_updated_at = now

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=actor,
        action="integration.webhook_configured",
        resource_type="integration",
        resource_id=WEBHOOK_PROVIDER_KEY,
        details={
            "event_count": len(validated_events),
            "subscribed_events": validated_events,
            "secret_updated": bool(secret_cleaned),
        },
    )
    db.flush()
    return conn


class PinnedPublicIPSyncBackend(httpcore.SyncBackend):
    """
    httpcore network backend that pins TCP connections to a pre-validated public IP literal.
    Prevents DNS rebinding between URL validation and socket connection while preserving
    the original hostname for HTTP Host, TLS SNI, and certificate verification.
    """

    def __init__(self, *, expected_host: str, pinned_ip: str) -> None:
        super().__init__()
        self._expected_host = expected_host.strip().lower().rstrip(".")
        _assert_public_ip(pinned_ip)
        self._pinned_ip = pinned_ip

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        normalized = (host or "").strip().lower().rstrip(".")
        if normalized != self._expected_host:
            raise httpcore.ConnectError("Webhook destination hostname mismatch.")
        _assert_public_ip(self._pinned_ip)
        return super().connect_tcp(
            self._pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class PinnedPublicIPTransport(httpx.HTTPTransport):
    """
    httpx transport backed by httpcore.ConnectionPool + PinnedPublicIPSyncBackend.
    Enforces TLS verification (verify=True, trust_env=False) and connects strictly
    to the pinned public IP address.
    """

    def __init__(self, *, expected_host: str, pinned_ip: str) -> None:
        super().__init__(verify=True, trust_env=False)
        ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
        self.pinned_ip = pinned_ip
        self.expected_host = expected_host
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            network_backend=PinnedPublicIPSyncBackend(
                expected_host=expected_host,
                pinned_ip=pinned_ip,
            ),
        )


def _send_signed_http_post(
    endpoint_url: str,
    *,
    body_bytes: bytes,
    headers: dict[str, str],
    settings: Settings | None = None,
) -> tuple[int | None, str | None]:
    """
    Perform bounded, non-redirecting HTTPS POST pinned to a pre-validated public IP.
    Returns (http_status_code, sanitized_error_message).
    """
    cleaned_url, resolved_ips = validate_webhook_url(endpoint_url, settings=settings)
    hostname = (urlsplit(cleaned_url).hostname or "").strip().lower().rstrip(".")
    pinned_ip = resolved_ips[0]

    timeout = httpx.Timeout(
        connect=WEBHOOK_CONNECT_TIMEOUT_S,
        read=WEBHOOK_READ_TIMEOUT_S,
        write=WEBHOOK_READ_TIMEOUT_S,
        pool=WEBHOOK_CONNECT_TIMEOUT_S,
    )
    transport = PinnedPublicIPTransport(expected_host=hostname, pinned_ip=pinned_ip)
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            with client.stream(
                "POST",
                cleaned_url,
                content=body_bytes,
                headers=headers,
            ) as response:
                if 300 <= response.status_code < 400:
                    return response.status_code, "Webhook redirect responses are not permitted."

                total_read = 0
                for chunk in response.iter_bytes():
                    total_read += len(chunk)
                    if total_read > MAX_WEBHOOK_RESPONSE_BYTES:
                        return response.status_code, "Webhook response exceeded maximum allowed size."

                if 200 <= response.status_code < 300:
                    return response.status_code, None
                return response.status_code, f"Webhook endpoint returned HTTP {response.status_code}."
    except httpx.TimeoutException:
        return None, "Webhook delivery timed out."
    except httpx.HTTPError:
        return None, "Webhook delivery failed due to transport error."


def dispatch_workspace_webhook(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    execution: AutomationExecution,
    actor: PlatformAccount,
    event_type: str,
    payload_data: dict[str, Any],
    attempt_number: int = 1,
    settings: Settings | None = None,
) -> WebhookDelivery:
    """
    Sign and dispatch an approved outbound webhook event for an approved automation execution.
    Records a WebhookDelivery row and sanitized AuditLog entry.
    Raises WebhookDeliveryError on failure so the automation engine can apply retry/failure state.
    """
    if event_type not in APPROVED_WEBHOOK_EVENTS:
        raise WebhookValidationError(f"Unsupported webhook event type '{event_type}'.")

    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace.id,
            IntegrationConnection.provider_key == WEBHOOK_PROVIDER_KEY,
        )
    )
    if conn is None or conn.status != "connected" or not conn.consent_granted:
        raise WebhookDeliveryError("Outbound webhook integration is not configured or not consented.")
    if not conn.encrypted_credentials:
        raise WebhookDeliveryError("Outbound webhook signing secret is not configured.")

    endpoint_url = str((conn.config or {}).get("endpoint_url") or "").strip()
    subscribed = (conn.config or {}).get("subscribed_events") or []
    if event_type not in subscribed:
        raise WebhookDeliveryError(f"Webhook integration is not subscribed to event '{event_type}'.")

    try:
        creds = decrypt_credentials(
            conn.encrypted_credentials,
            workspace_id=workspace.id,
            provider_key=WEBHOOK_PROVIDER_KEY,
            settings=settings,
        )
    except CredentialEncryptionError as exc:
        raise WebhookDeliveryError("Unable to decrypt webhook signing secret.") from exc

    signing_secret = str(creds.get("signing_secret") or "")
    if not signing_secret:
        raise WebhookDeliveryError("Outbound webhook signing secret is empty.")

    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    delivery_id = str(uuid.uuid4())

    safe_data = sanitize_sensitive_dict(payload_data)
    if not isinstance(safe_data, dict):
        safe_data = {}

    envelope = {
        "delivery_id": delivery_id,
        "idempotency_key": execution.idempotency_key,
        "event_type": event_type,
        "timestamp": ts,
        "workspace_id": str(workspace.id),
        "workflow_id": str(workflow.id),
        "execution_id": str(execution.id),
        "data": safe_data,
    }
    body_bytes = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(body_bytes) > MAX_WEBHOOK_PAYLOAD_BYTES:
        raise WebhookValidationError("Webhook payload exceeds maximum allowed size.")

    signature_header = sign_webhook_payload(
        signing_secret,
        timestamp=ts,
        delivery_id=delivery_id,
        body_bytes=body_bytes,
    )
    headers = {
        "Content-Type": "application/json",
        "X-NovaForge-Event": event_type,
        "X-NovaForge-Delivery-Id": delivery_id,
        "X-NovaForge-Idempotency-Key": execution.idempotency_key,
        "X-NovaForge-Timestamp": str(ts),
        "X-NovaForge-Signature-256": signature_header,
    }

    http_status: int | None = None
    error_msg: str | None = None
    delivery_status = "failed"

    try:
        http_status, error_msg = _send_signed_http_post(
            endpoint_url,
            body_bytes=body_bytes,
            headers=headers,
            settings=settings,
        )
        if error_msg is None:
            delivery_status = "succeeded"
    except (WebhookSecurityError, WebhookValidationError) as exc:
        delivery_status = "rejected"
        error_msg = str(exc)[:300]

    delivery = WebhookDelivery(
        workspace_id=workspace.id,
        integration_id=conn.id,
        workflow_id=workflow.id,
        execution_id=execution.id,
        idempotency_key=execution.idempotency_key,
        delivery_id=delivery_id,
        event_type=event_type,
        status=delivery_status,
        http_status_code=http_status,
        attempt_number=attempt_number,
        error_message=error_msg[:300] if error_msg else None,
        completed_at=datetime.now(timezone.utc),
    )
    db.add(delivery)
    db.flush()

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=actor,
        action=f"webhook.delivery_{delivery_status}",
        resource_type="webhook_delivery",
        resource_id=delivery_id,
        outcome=delivery_status,
        details={
            "event_type": event_type,
            "http_status_code": http_status,
            "attempt_number": attempt_number,
            "idempotency_key": execution.idempotency_key,
            "error": error_msg[:150] if error_msg else None,
        },
    )
    db.flush()

    if delivery_status != "succeeded":
        raise WebhookDeliveryError(error_msg or "Outbound webhook delivery failed.")
    return delivery
