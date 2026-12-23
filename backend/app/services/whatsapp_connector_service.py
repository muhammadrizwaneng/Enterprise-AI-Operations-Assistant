"""
Outbound WhatsApp (Meta WhatsApp Cloud API) alert connector.

Mirrors the webhook_connector_service.py pattern: a provider_key on
IntegrationConnection, encrypted credentials via credential_vault_service,
an upsert_* function, and a dispatch_* function wired into the automation
engine's controlled execution path.

IMPORTANT — Meta template message requirement:
WhatsApp Cloud API requires business-initiated messages sent outside a 24h
customer-reply window to use a pre-approved message TEMPLATE (created and
approved in Meta Business Manager). This connector always sends template
messages for that reason — free-form text would be silently rejected in
production for proactive owner alerts (low-stock, daily summary, forecast).
Until a workspace admin configures real Meta credentials, the integration
defaults to status="mock": messages are logged (status="mocked") but never
actually sent, so the full flow is demoable without live WhatsApp access.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.models.platform import (
    AutomationExecution,
    AutomationWorkflow,
    IntegrationConnection,
    PlatformAccount,
    WhatsAppMessageLog,
    Workspace,
)
from app.services.auth_service import record_audit_event
from app.services.credential_vault_service import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)

WHATSAPP_PROVIDER_KEY = "whatsapp"

MAX_RECIPIENT_PHONE_LENGTH = 32
MAX_TEMPLATE_NAME_LENGTH = 120


class WhatsAppValidationError(ValueError):
    """Raised when WhatsApp integration configuration is invalid."""


class WhatsAppDeliveryError(RuntimeError):
    """Raised when outbound WhatsApp delivery fails, so the automation retry loop can act on it."""


def upsert_whatsapp_integration(
    db: Session,
    *,
    workspace_id: UUID,
    actor: PlatformAccount,
    phone_number_id: str,
    recipient_phone: str,
    template_name: str,
    template_language: str = "en_US",
    consent_granted: bool,
    access_token: str | None = None,
    display_name: str = "WhatsApp Alerts",
    settings: Settings | None = None,
) -> IntegrationConnection:
    """Create or update the workspace's outbound WhatsApp alert integration."""
    if not consent_granted:
        raise WhatsAppValidationError(
            "Explicit authorization consent is required before configuring WhatsApp alerts."
        )

    phone_number_id = (phone_number_id or "").strip()
    recipient_phone = (recipient_phone or "").strip()
    template_name = (template_name or "").strip()
    template_language = (template_language or "en_US").strip()

    if not phone_number_id:
        raise WhatsAppValidationError("phone_number_id is required.")
    if not recipient_phone or len(recipient_phone) > MAX_RECIPIENT_PHONE_LENGTH:
        raise WhatsAppValidationError("recipient_phone is empty or exceeds maximum length.")
    if not template_name or len(template_name) > MAX_TEMPLATE_NAME_LENGTH:
        raise WhatsAppValidationError("template_name is empty or exceeds maximum length.")

    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == WHATSAPP_PROVIDER_KEY,
        )
    )

    token_cleaned = (access_token or "").strip() if access_token is not None else None
    # Unlike the webhook signing secret, access_token is intentionally optional on
    # creation: omitting it keeps the integration in "mock" mode (see module
    # docstring) so the full alert flow is demoable before Meta credentials exist.

    now = datetime.now(timezone.utc)
    config = {
        "phone_number_id": phone_number_id,
        "recipient_phone": recipient_phone,
        "template_name": template_name,
        "template_language": template_language,
    }
    # Real dispatch only activates once an admin configures a live access token;
    # until then the integration stays in "mock" mode and messages are logged only.
    status_value = "connected" if token_cleaned or (conn and conn.encrypted_credentials) else "mock"

    if conn is None:
        conn = IntegrationConnection(
            workspace_id=workspace_id,
            provider_key=WHATSAPP_PROVIDER_KEY,
            display_name=display_name.strip() or "WhatsApp Alerts",
            status=status_value,
            consent_granted=True,
            config=config,
            last_synced_at=now,
        )
        db.add(conn)
    else:
        conn.display_name = display_name.strip() or conn.display_name
        conn.status = status_value
        conn.consent_granted = True
        conn.config = config
        conn.last_synced_at = now

    if token_cleaned:
        envelope, key_version = encrypt_credentials(
            {"access_token": token_cleaned},
            workspace_id=workspace_id,
            provider_key=WHATSAPP_PROVIDER_KEY,
            settings=settings,
        )
        conn.encrypted_credentials = envelope
        conn.credential_key_version = key_version
        conn.credentials_updated_at = now

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=actor,
        action="integration.whatsapp_configured",
        resource_type="integration",
        resource_id=WHATSAPP_PROVIDER_KEY,
        details={
            "phone_number_id": phone_number_id,
            "template_name": template_name,
            "token_updated": bool(token_cleaned),
            "status": status_value,
        },
    )
    db.flush()
    return conn


def _send_whatsapp_template_message(
    *,
    phone_number_id: str,
    access_token: str,
    recipient_phone: str,
    template_name: str,
    template_language: str,
    body_params: list[str],
    settings: Settings | None = None,
) -> tuple[str | None, str | None]:
    """
    POST a template message to the Meta WhatsApp Cloud API.
    Returns (external_message_id, sanitized_error_message).
    """
    cfg = settings or get_settings()
    url = f"{cfg.whatsapp_api_base_url.rstrip('/')}/{phone_number_id}/messages"
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": recipient_phone,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": template_language},
        },
    }
    if body_params:
        payload["template"]["components"] = [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": p} for p in body_params],
            }
        ]

    timeout = httpx.Timeout(
        connect=cfg.whatsapp_connect_timeout_seconds,
        read=cfg.whatsapp_read_timeout_seconds,
        write=cfg.whatsapp_read_timeout_seconds,
        pool=cfg.whatsapp_connect_timeout_seconds,
    )
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                url,
                json=payload,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
            )
        if 200 <= response.status_code < 300:
            data = response.json() if response.content else {}
            messages = data.get("messages") or []
            message_id = str(messages[0].get("id")) if messages else None
            return message_id, None
        return None, f"WhatsApp API returned HTTP {response.status_code}."
    except httpx.TimeoutException:
        return None, "WhatsApp message delivery timed out."
    except httpx.HTTPError:
        return None, "WhatsApp message delivery failed due to a transport error."


def dispatch_workspace_whatsapp_message(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    execution: AutomationExecution,
    actor: PlatformAccount,
    body_params: list[str] | None = None,
    settings: Settings | None = None,
) -> WhatsAppMessageLog:
    """
    Dispatch an approved outbound WhatsApp alert for an approved automation execution.
    Records a WhatsAppMessageLog row and sanitized AuditLog entry.
    Raises WhatsAppDeliveryError on failure so the automation engine can apply retry/failure state.
    """
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace.id,
            IntegrationConnection.provider_key == WHATSAPP_PROVIDER_KEY,
        )
    )
    if conn is None or not conn.consent_granted:
        raise WhatsAppDeliveryError("WhatsApp integration is not configured or not consented.")

    config = conn.config or {}
    phone_number_id = str(config.get("phone_number_id") or "").strip()
    recipient_phone = str(config.get("recipient_phone") or "").strip()
    template_name = str(config.get("template_name") or "").strip()
    template_language = str(config.get("template_language") or "en_US").strip()
    if not (phone_number_id and recipient_phone and template_name):
        raise WhatsAppDeliveryError("WhatsApp integration is missing required configuration.")

    body_params = body_params or []
    log_status: str
    external_message_id: str | None = None
    error_msg: str | None = None

    if conn.status != "connected" or not conn.encrypted_credentials:
        # Mock mode: demonstrate the full flow without live Meta credentials.
        log_status = "mocked"
    else:
        try:
            creds = decrypt_credentials(
                conn.encrypted_credentials,
                workspace_id=workspace.id,
                provider_key=WHATSAPP_PROVIDER_KEY,
                settings=settings,
            )
        except CredentialEncryptionError as exc:
            raise WhatsAppDeliveryError("Unable to decrypt WhatsApp access token.") from exc

        access_token = str(creds.get("access_token") or "")
        if not access_token:
            raise WhatsAppDeliveryError("WhatsApp access token is empty.")

        external_message_id, error_msg = _send_whatsapp_template_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            recipient_phone=recipient_phone,
            template_name=template_name,
            template_language=template_language,
            body_params=body_params,
            settings=settings,
        )
        log_status = "sent" if error_msg is None else "failed"

    log = WhatsAppMessageLog(
        workspace_id=workspace.id,
        workflow_id=workflow.id,
        execution_id=execution.id,
        recipient_phone=recipient_phone,
        template_name=template_name,
        status=log_status,
        external_message_id=external_message_id,
        error_message=error_msg[:300] if error_msg else None,
    )
    db.add(log)
    db.flush()

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=actor,
        action=f"whatsapp.message_{log_status}",
        resource_type="whatsapp_message_log",
        resource_id=str(log.id),
        outcome=log_status,
        details={
            "template_name": template_name,
            "idempotency_key": execution.idempotency_key,
            "error": error_msg[:150] if error_msg else None,
        },
    )
    db.flush()

    if log_status == "failed":
        raise WhatsAppDeliveryError(error_msg or "WhatsApp message delivery failed.")
    return log
