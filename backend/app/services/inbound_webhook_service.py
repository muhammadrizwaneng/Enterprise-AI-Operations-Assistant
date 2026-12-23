"""Secure inbound webhook event ingestion, HMAC-SHA256 verification, and durable processing."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.platform import (
    AutomationWorkflow,
    InboundWebhookEvent,
    IntegrationConnection,
    PlatformAccount,
    Workspace,
)
from app.schemas.operations import ExecutionRunRequest
from app.services.auth_service import record_audit_event, sanitize_sensitive_dict
from app.services.automation_service import execute_workflow
from app.services.credential_vault_service import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)
from app.services.webhook_connector_service import verify_webhook_signature

INBOUND_WEBHOOK_PROVIDER_KEY = "inbound_webhook"

APPROVED_INBOUND_EVENTS: frozenset[str] = frozenset(
    {
        "external.order_created",
        "external.order_updated",
        "external.inventory_low",
        "external.payment_refunded",
        "external.ops_alert",
    }
)

MAX_INBOUND_WEBHOOK_BYTES = 65_536
MIN_REPLAY_WINDOW_SECONDS = 30
MAX_REPLAY_WINDOW_SECONDS = 900
DEFAULT_REPLAY_WINDOW_SECONDS = 300

_ENDPOINT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
_DELIVERY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")


class InboundWebhookValidationError(ValueError):
    """Raised when inbound webhook configuration or request metadata is invalid."""


def validate_allowed_inbound_events(events: list[str]) -> list[str]:
    if not events:
        raise InboundWebhookValidationError("At least one approved inbound event must be allowed.")
    normalized: list[str] = []
    for ev in events:
        cleaned = (ev or "").strip()
        if cleaned not in APPROVED_INBOUND_EVENTS:
            raise InboundWebhookValidationError(f"Unsupported inbound webhook event '{cleaned}'.")
        if cleaned not in normalized:
            normalized.append(cleaned)
    return normalized


def validate_replay_window(seconds: int) -> int:
    if seconds < MIN_REPLAY_WINDOW_SECONDS or seconds > MAX_REPLAY_WINDOW_SECONDS:
        raise InboundWebhookValidationError(
            f"Replay window must be between {MIN_REPLAY_WINDOW_SECONDS} and {MAX_REPLAY_WINDOW_SECONDS} seconds."
        )
    return int(seconds)


def upsert_inbound_webhook_integration(
    db: Session,
    *,
    workspace_id: UUID,
    actor: PlatformAccount,
    allowed_events: list[str],
    consent_granted: bool,
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    event_workflow_map: dict[str, UUID] | None = None,
    signing_secret: str | None = None,
    rotate_endpoint_id: bool = False,
    display_name: str = "Inbound Webhook Receiver",
) -> IntegrationConnection:
    """Create or update workspace inbound webhook integration with encrypted secret and opaque endpoint."""
    if not consent_granted:
        raise InboundWebhookValidationError(
            "Explicit authorization consent is required before configuring an inbound webhook."
        )

    validated_events = validate_allowed_inbound_events(allowed_events)
    validated_window = validate_replay_window(replay_window_seconds)

    validated_map: dict[str, str] = {}
    for ev_key, wf_uuid in (event_workflow_map or {}).items():
        ev_clean = (ev_key or "").strip()
        if ev_clean not in validated_events:
            raise InboundWebhookValidationError(
                f"Mapped event '{ev_clean}' must be included in allowed_events."
            )
        wf = db.scalar(
            select(AutomationWorkflow).where(
                AutomationWorkflow.id == wf_uuid,
                AutomationWorkflow.workspace_id == workspace_id,
            )
        )
        if wf is None:
            raise InboundWebhookValidationError(
                "Mapped workflow does not exist in this workspace."
            )
        validated_map[ev_clean] = str(wf.id)

    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == INBOUND_WEBHOOK_PROVIDER_KEY,
        )
    )
    secret_cleaned = (signing_secret or "").strip() if signing_secret is not None else None
    if conn is None and not secret_cleaned:
        raise InboundWebhookValidationError(
            "Signing secret is required when creating an inbound webhook integration."
        )

    now = datetime.now(timezone.utc)
    if conn is None:
        endpoint_id = secrets.token_urlsafe(24)
        conn = IntegrationConnection(
            workspace_id=workspace_id,
            provider_key=INBOUND_WEBHOOK_PROVIDER_KEY,
            display_name=display_name.strip() or "Inbound Webhook Receiver",
            status="connected",
            consent_granted=True,
            config={
                "endpoint_id": endpoint_id,
                "allowed_events": validated_events,
                "replay_window_seconds": validated_window,
                "event_workflow_map": validated_map,
            },
            last_synced_at=now,
        )
        db.add(conn)
    else:
        existing_endpoint = str((conn.config or {}).get("endpoint_id") or "")
        endpoint_id = (
            secrets.token_urlsafe(24)
            if rotate_endpoint_id or not existing_endpoint
            else existing_endpoint
        )
        conn.display_name = display_name.strip() or conn.display_name
        conn.status = "connected"
        conn.consent_granted = True
        conn.config = {
            "endpoint_id": endpoint_id,
            "allowed_events": validated_events,
            "replay_window_seconds": validated_window,
            "event_workflow_map": validated_map,
        }
        conn.last_synced_at = now

    if secret_cleaned:
        envelope, key_version = encrypt_credentials(
            {"signing_secret": secret_cleaned},
            workspace_id=workspace_id,
            provider_key=INBOUND_WEBHOOK_PROVIDER_KEY,
        )
        conn.encrypted_credentials = envelope
        conn.credential_key_version = key_version
        conn.credentials_updated_at = now

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=actor,
        action="integration.inbound_webhook_configured",
        resource_type="integration",
        resource_id=INBOUND_WEBHOOK_PROVIDER_KEY,
        details={
            "allowed_events": validated_events,
            "replay_window_seconds": validated_window,
            "mapped_workflow_count": len(validated_map),
            "secret_updated": bool(secret_cleaned),
            "endpoint_rotated": bool(rotate_endpoint_id),
        },
    )
    db.flush()
    return conn


def _find_integration_by_endpoint_id(
    db: Session, endpoint_id: str
) -> IntegrationConnection | None:
    if not _ENDPOINT_ID_RE.fullmatch(endpoint_id or ""):
        return None
    candidates = list(
        db.scalars(
            select(IntegrationConnection).where(
                IntegrationConnection.provider_key == INBOUND_WEBHOOK_PROVIDER_KEY
            )
        ).all()
    )
    matched: IntegrationConnection | None = None
    for conn in candidates:
        candidate_ep = str((conn.config or {}).get("endpoint_id") or "")
        if candidate_ep and hmac.compare_digest(candidate_ep, endpoint_id):
            matched = conn
    return matched


def _audit_rejection(
    db: Session,
    *,
    workspace_id: UUID | None,
    reason: str,
    event_type: str | None = None,
    delivery_id: str | None = None,
) -> None:
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=None,
        action="webhook.inbound_rejected",
        resource_type="inbound_webhook",
        resource_id=delivery_id[:80] if delivery_id else None,
        outcome="rejected",
        details={
            "reason": reason,
            "event_type": event_type,
        },
    )
    db.commit()


def process_inbound_webhook_event(
    db: Session,
    *,
    event: InboundWebhookEvent,
    integration: IntegrationConnection | None,
    actor: PlatformAccount | None = None,
) -> InboundWebhookEvent:
    """
    Process a durably persisted inbound webhook event separately from HTTP ingestion.
    Never bypasses workflow approval, pause/kill-switch, rate limits, or idempotency.
    """
    event.status = "processing"
    db.flush()

    try:
        cfg = (integration.config or {}) if integration is not None else {}
        wf_map = cfg.get("event_workflow_map") or {}
        mapped_wf_id_str = wf_map.get(event.event_type)

        if mapped_wf_id_str:
            workspace = db.get(Workspace, event.workspace_id)
            if workspace is None:
                raise RuntimeError("Workspace not found for inbound event.")
            try:
                wf_uuid = UUID(str(mapped_wf_id_str))
            except ValueError as exc:
                raise RuntimeError("Invalid mapped workflow identifier.") from exc

            workflow = db.scalar(
                select(AutomationWorkflow).where(
                    AutomationWorkflow.id == wf_uuid,
                    AutomationWorkflow.workspace_id == event.workspace_id,
                )
            )
            if workflow is None:
                raise RuntimeError("Mapped workflow not found in workspace.")

            exec_actor = actor
            if exec_actor is None:
                exec_actor = db.get(PlatformAccount, workflow.approved_by_id or workflow.created_by_id)
            if exec_actor is None:
                raise RuntimeError("No authorized workspace actor available for workflow execution.")

            execution = execute_workflow(
                db,
                workspace=workspace,
                workflow=workflow,
                account=exec_actor,
                request=ExecutionRunRequest(
                    idempotency_key=f"inbound:{event.delivery_id}:attempt:{event.attempt_count}",
                    trigger_payload={
                        "inbound_event_id": str(event.id),
                        "event_type": event.event_type,
                        "delivery_id": event.delivery_id,
                        "payload": event.payload_sanitized,
                    },
                ),
            )
            event.workflow_id = workflow.id
            event.execution_id = execution.id
            if execution.status != "succeeded":
                raise RuntimeError(
                    execution.error_message or f"Workflow execution ended with status '{execution.status}'."
                )

        event.status = "processed"
        event.error_message = None
        event.processed_at = datetime.now(timezone.utc)
        record_audit_event(
            db,
            workspace_id=event.workspace_id,
            actor=actor,
            action="webhook.inbound_processed",
            resource_type="inbound_webhook_event",
            resource_id=str(event.id),
            outcome="success",
            details={
                "event_type": event.event_type,
                "delivery_id": event.delivery_id,
                "workflow_id": str(event.workflow_id) if event.workflow_id else None,
                "execution_id": str(event.execution_id) if event.execution_id else None,
            },
        )
    except Exception as exc:
        event.status = "failed"
        event.error_message = str(exc)[:300]
        event.processed_at = datetime.now(timezone.utc)
        record_audit_event(
            db,
            workspace_id=event.workspace_id,
            actor=actor,
            action="webhook.inbound_failed",
            resource_type="inbound_webhook_event",
            resource_id=str(event.id),
            outcome="failed",
            details={
                "event_type": event.event_type,
                "delivery_id": event.delivery_id,
                "error": event.error_message,
            },
        )

    db.flush()
    return event


def ingest_inbound_webhook(
    db: Session,
    *,
    endpoint_id: str,
    content_type: str | None,
    raw_body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    delivery_id: str | None,
    event_type: str | None,
) -> InboundWebhookEvent:
    """
    Authenticate, validate, durably persist, and trigger processing for an inbound webhook.
    Verifies HMAC-SHA256 against exact raw_body before JSON parsing.
    """
    ct_base = (content_type or "").split(";", 1)[0].strip().lower()
    if ct_base != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be application/json.",
        )

    if len(raw_body) > MAX_INBOUND_WEBHOOK_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook payload exceeds maximum allowed size.",
        )
    if not raw_body:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook request body must not be empty.",
        )

    clean_delivery_id = (delivery_id or "").strip()
    if not _DELIVERY_ID_RE.fullmatch(clean_delivery_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing or invalid X-NovaForge-Delivery-Id header.",
        )

    conn = _find_integration_by_endpoint_id(db, endpoint_id)
    if conn is None or conn.status != "connected" or not conn.consent_granted or not conn.encrypted_credentials:
        _audit_rejection(
            db,
            workspace_id=conn.workspace_id if conn is not None else None,
            reason="invalid_endpoint_or_inactive",
            event_type=(event_type or "").strip() or None,
            delivery_id=clean_delivery_id,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature or endpoint.",
        )

    try:
        creds = decrypt_credentials(
            conn.encrypted_credentials,
            workspace_id=conn.workspace_id,
            provider_key=INBOUND_WEBHOOK_PROVIDER_KEY,
        )
        signing_secret = str(creds.get("signing_secret") or "")
    except CredentialEncryptionError:
        signing_secret = ""

    replay_window = int((conn.config or {}).get("replay_window_seconds") or DEFAULT_REPLAY_WINDOW_SECONDS)
    sig_ok = bool(signing_secret) and verify_webhook_signature(
        signing_secret,
        timestamp=(timestamp_header or "").strip(),
        delivery_id=clean_delivery_id,
        body_bytes=raw_body,
        signature_header=(signature_header or "").strip(),
        tolerance_seconds=replay_window,
    )
    if not sig_ok:
        _audit_rejection(
            db,
            workspace_id=conn.workspace_id,
            reason="invalid_or_expired_signature",
            event_type=(event_type or "").strip() or None,
            delivery_id=clean_delivery_id,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature or endpoint.",
        )

    clean_event_type = (event_type or "").strip()
    allowed_events = list((conn.config or {}).get("allowed_events") or [])
    if clean_event_type not in APPROVED_INBOUND_EVENTS or clean_event_type not in allowed_events:
        _audit_rejection(
            db,
            workspace_id=conn.workspace_id,
            reason="unsupported_event_type",
            event_type=clean_event_type or None,
            delivery_id=clean_delivery_id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported or disallowed webhook event type.",
        )

    try:
        parsed_body = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _audit_rejection(
            db,
            workspace_id=conn.workspace_id,
            reason="invalid_json_payload",
            event_type=clean_event_type,
            delivery_id=clean_delivery_id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON webhook payload.",
        ) from exc

    if not isinstance(parsed_body, dict):
        _audit_rejection(
            db,
            workspace_id=conn.workspace_id,
            reason="non_object_json_payload",
            event_type=clean_event_type,
            delivery_id=clean_delivery_id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object.",
        )

    # Never trust workspace_id/tenant_id/account_id in incoming payload; always sanitize before storing
    sanitized_payload = sanitize_sensitive_dict(parsed_body)
    if not isinstance(sanitized_payload, dict):
        sanitized_payload = {}

    event = InboundWebhookEvent(
        workspace_id=conn.workspace_id,
        integration_id=conn.id,
        endpoint_id=endpoint_id,
        delivery_id=clean_delivery_id,
        event_type=clean_event_type,
        idempotency_key=f"{clean_event_type}:{clean_delivery_id}",
        status="received",
        payload_sanitized=sanitized_payload,
        payload_sha256=hashlib.sha256(raw_body).hexdigest(),
        attempt_count=1,
    )
    try:
        with db.begin_nested():
            db.add(event)
            db.flush()
    except IntegrityError as exc:
        record_audit_event(
            db,
            workspace_id=conn.workspace_id,
            actor=None,
            action="webhook.inbound_duplicate",
            resource_type="inbound_webhook",
            resource_id=clean_delivery_id[:80],
            outcome="rejected",
            details={"event_type": clean_event_type},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate webhook delivery.",
        ) from exc

    # Durable persistence of 'received' state before processing
    db.commit()
    db.refresh(event)

    process_inbound_webhook_event(db, event=event, integration=conn)
    db.commit()
    db.refresh(event)
    return event
