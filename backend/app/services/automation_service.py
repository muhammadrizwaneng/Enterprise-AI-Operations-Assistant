"""Controlled template-based automation engine with approvals, atomic idempotency, rate limits, retries, and kill switch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.platform import (
    AutomationExecution,
    AutomationWorkflow,
    PlatformAccount,
    Workspace,
    WorkspaceMembership,
)
from app.schemas.operations import (
    AutomationTemplateOut,
    ExecutionRunRequest,
    WorkflowDraftRequest,
)
from app.services.analytics_service import (
    compute_forecast_and_anomalies,
    compute_workspace_analytics,
)
from app.services.auth_service import record_audit_event, sanitize_sensitive_dict
from app.services.webhook_connector_service import (
    TEMPLATE_TO_WEBHOOK_EVENT,
    WebhookDeliveryError,
    WebhookSecurityError,
    WebhookValidationError,
    dispatch_workspace_webhook,
)
from app.services.whatsapp_connector_service import (
    WhatsAppDeliveryError,
    dispatch_workspace_whatsapp_message,
)

CONTROLLED_TEMPLATES: dict[str, AutomationTemplateOut] = {
    "daily_ops_summary": AutomationTemplateOut(
        template_key="daily_ops_summary",
        name="Daily Operations Summary",
        description=(
            "Internal controlled action: generates a grounded daily KPI & quality warning "
            "summary snapshot (does not send external emails/messages)."
        ),
        trigger_type="schedule:daily",
        default_condition={"min_records": 1},
        default_action={
            "channel": "dashboard_and_report",
            "action_type": "ops_summary",
            "execution_mode": "internal_controlled",
        },
        requires_approval=True,
    ),
    "low_stock_alert": AutomationTemplateOut(
        template_key="low_stock_alert",
        name="Low-Stock & Reorder Alert",
        description=(
            "Internal controlled action: evaluates deterministic reorder thresholds and "
            "records low-stock alert payloads (no external vendor POs executed)."
        ),
        trigger_type="threshold:stock_level",
        default_condition={"use_item_reorder_level": True},
        default_action={
            "channel": "owner_alert",
            "action_type": "low_stock_notification",
            "execution_mode": "internal_controlled",
        },
        requires_approval=True,
    ),
    "deadline_or_sla_reminder": AutomationTemplateOut(
        template_key="deadline_or_sla_reminder",
        name="Pending Order / Deliverable SLA Reminder",
        description=(
            "Internal controlled action: flags pending orders or deliverables needing attention "
            "(does not message external customers)."
        ),
        trigger_type="schedule:hourly",
        default_condition={"status": "pending"},
        default_action={
            "channel": "team_reminder",
            "action_type": "sla_reminder",
            "execution_mode": "internal_controlled",
        },
        requires_approval=True,
    ),
    "refund_review_action": AutomationTemplateOut(
        template_key="refund_review_action",
        name="Refund / Financial Adjustment Proposal",
        description=(
            "High-risk controlled action requiring explicit workspace owner approval before "
            "recording an internal billing review item (no live payment gateway transfer)."
        ),
        trigger_type="manual:owner_trigger",
        default_condition={"max_refund_amount": 500},
        default_action={
            "channel": "billing_queue",
            "action_type": "financial_refund",
            "execution_mode": "internal_controlled",
        },
        requires_approval=True,
    ),
    "webhook_notification": AutomationTemplateOut(
        template_key="webhook_notification",
        name="Signed Outbound Webhook Notification",
        description=(
            "External controlled action: dispatches an HMAC-SHA256 signed event notification "
            "to the workspace's configured HTTPS webhook endpoint after human approval."
        ),
        trigger_type="manual:approved_event",
        default_condition={"min_records": 0},
        default_action={
            "channel": "outbound_webhook",
            "action_type": "webhook_notification",
            "execution_mode": "external_webhook",
        },
        requires_approval=True,
    ),
    "whatsapp_low_stock_alert": AutomationTemplateOut(
        template_key="whatsapp_low_stock_alert",
        name="WhatsApp Low-Stock Alert",
        description=(
            "External controlled action: sends a WhatsApp template message listing "
            "low-stock items to the workspace's configured recipient after human approval."
        ),
        trigger_type="threshold:stock_level",
        default_condition={"use_item_reorder_level": True},
        default_action={
            "channel": "whatsapp",
            "action_type": "whatsapp_low_stock_alert",
            "execution_mode": "external_whatsapp",
        },
        requires_approval=True,
    ),
    "whatsapp_daily_summary": AutomationTemplateOut(
        template_key="whatsapp_daily_summary",
        name="WhatsApp Daily Operations Summary",
        description=(
            "External controlled action: sends a WhatsApp template message with the daily "
            "KPI summary and forecast/anomaly highlights after human approval."
        ),
        trigger_type="schedule:daily",
        default_condition={"min_records": 1},
        default_action={
            "channel": "whatsapp",
            "action_type": "whatsapp_daily_summary",
            "execution_mode": "external_whatsapp",
        },
        requires_approval=True,
    ),
}

HIGH_RISK_TEMPLATES = frozenset({"refund_review_action"})


def list_automation_templates() -> list[AutomationTemplateOut]:
    return list(CONTROLLED_TEMPLATES.values())


def draft_workflow_from_template(
    db: Session,
    *,
    workspace: Workspace,
    account: PlatformAccount,
    payload: WorkflowDraftRequest,
) -> AutomationWorkflow:
    """Create a workflow strictly from a controlled template with locked action_type."""
    template = CONTROLLED_TEMPLATES.get(payload.template_key)
    if template is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown controlled template '{payload.template_key}'.",
        )

    sanitized_cond = sanitize_sensitive_dict(payload.condition_config or {})
    sanitized_act = sanitize_sensitive_dict(payload.action_config or {})
    if not isinstance(sanitized_cond, dict):
        sanitized_cond = {}
    if not isinstance(sanitized_act, dict):
        sanitized_act = {}

    # Never allow user input to override controlled template action_type or execution_mode
    merged_action = {
        **sanitized_act,
        **template.default_action,
    }

    workflow = AutomationWorkflow(
        workspace_id=workspace.id,
        template_key=template.template_key,
        name=(payload.name or template.name).strip(),
        description=template.description,
        trigger_type=template.trigger_type,
        condition_config={**template.default_condition, **sanitized_cond},
        action_config=merged_action,
        requires_approval=True,
        approval_status="pending_approval",
        is_enabled=False,
        is_paused=False,
        kill_switch_triggered=False,
        max_retries=payload.max_retries,
        rate_limit_per_hour=payload.rate_limit_per_hour,
        created_by_id=account.id,
    )
    db.add(workflow)
    db.flush()
    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="workflow.drafted",
        resource_type="automation_workflow",
        resource_id=str(workflow.id),
        details={"template_key": template.template_key, "name": workflow.name},
    )
    db.flush()
    return workflow


def approve_or_reject_workflow(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    account: PlatformAccount,
    actor_membership: WorkspaceMembership,
    decision: str,
    note: str | None = None,
) -> AutomationWorkflow:
    """Approve or reject a workflow; high-risk financial templates require 'owner' role."""
    if workflow.template_key in HIGH_RISK_TEMPLATES and actor_membership.role != "owner":
        record_audit_event(
            db,
            workspace_id=workspace.id,
            actor=account,
            action="workflow.approval_denied",
            resource_type="automation_workflow",
            resource_id=str(workflow.id),
            outcome="denied",
            details={"reason": "owner_required_for_high_risk_template"},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="High-risk financial workflow approvals require the workspace 'owner' role.",
        )

    # Serialize state transitions on this workflow row in PostgreSQL
    db.scalar(
        select(AutomationWorkflow)
        .where(AutomationWorkflow.id == workflow.id)
        .with_for_update()
    )
    db.refresh(workflow)

    now = datetime.now(timezone.utc)
    if decision == "approve":
        workflow.approval_status = "approved"
        workflow.approved_by_id = account.id
        workflow.approved_at = now
        workflow.is_enabled = True
        workflow.is_paused = False
        workflow.kill_switch_triggered = False
        audit_action = "workflow.approved"
    else:
        workflow.approval_status = "rejected"
        workflow.approved_by_id = account.id
        workflow.approved_at = now
        workflow.is_enabled = False
        audit_action = "workflow.rejected"

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action=audit_action,
        resource_type="automation_workflow",
        resource_id=str(workflow.id),
        details={"decision": decision, "note": note},
    )
    db.flush()
    return workflow


def pause_or_kill_workflow(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    account: PlatformAccount,
    kill_switch: bool = False,
) -> AutomationWorkflow:
    """Pause or trigger kill-switch on a workflow immediately."""
    db.scalar(
        select(AutomationWorkflow)
        .where(AutomationWorkflow.id == workflow.id)
        .with_for_update()
    )
    db.refresh(workflow)
    workflow.is_paused = True
    workflow.is_enabled = False
    if kill_switch:
        workflow.kill_switch_triggered = True

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="workflow.kill_switch" if kill_switch else "workflow.paused",
        resource_type="automation_workflow",
        resource_id=str(workflow.id),
        details={"kill_switch": kill_switch},
    )
    db.flush()
    return workflow


def enable_workflow(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    account: PlatformAccount,
) -> AutomationWorkflow:
    """Re-enable an already-approved workflow."""
    db.scalar(
        select(AutomationWorkflow)
        .where(AutomationWorkflow.id == workflow.id)
        .with_for_update()
    )
    db.refresh(workflow)
    if workflow.approval_status != "approved":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot enable workflow before human approval.",
        )
    workflow.is_paused = False
    workflow.kill_switch_triggered = False
    workflow.is_enabled = True
    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="workflow.enabled",
        resource_type="automation_workflow",
        resource_id=str(workflow.id),
    )
    db.flush()
    return workflow


def _run_controlled_action(
    db: Session,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Execute deterministic internal controlled action logic (no live external side effects)."""
    analytics = compute_workspace_analytics(db, workspace)
    safe_payload = sanitize_sensitive_dict(payload)
    if workflow.template_key in ("low_stock_alert", "whatsapp_low_stock_alert"):
        return {
            "execution_mode": "internal_controlled",
            "action": "low_stock_notification",
            "low_stock_count": len(analytics.low_stock_items),
            "items": [i.model_dump() for i in analytics.low_stock_items],
        }
    if workflow.template_key in ("daily_ops_summary", "whatsapp_daily_summary"):
        forecast = compute_forecast_and_anomalies(db, workspace)
        return {
            "execution_mode": "internal_controlled",
            "action": "ops_summary",
            "currency": analytics.currency,
            "net_sales": analytics.net_sales,
            "completed_orders": analytics.completed_orders_count,
            "warnings": analytics.coverage.quality_warnings,
            "forecast": [f.model_dump() for f in forecast.forecast],
            "anomalies": [a.model_dump() for a in forecast.anomalies],
            "reorder_suggestions": [r.model_dump() for r in forecast.reorder_suggestions],
        }
    if workflow.template_key == "deadline_or_sla_reminder":
        return {
            "execution_mode": "internal_controlled",
            "action": "sla_reminder",
            "pending_orders_count": analytics.pending_orders_count,
        }
    return {
        "execution_mode": "internal_controlled",
        "action": workflow.action_config.get("action_type", "controlled_action"),
        "approved_by_id": str(workflow.approved_by_id) if workflow.approved_by_id else None,
        "payload_echo": safe_payload,
    }


def _build_whatsapp_body_params(result_payload: dict[str, Any]) -> list[str]:
    """Build the WhatsApp template body parameters from a controlled-action result."""
    action = result_payload.get("action")
    if action == "low_stock_notification":
        items = result_payload.get("items") or []
        names = ", ".join(str(i.get("item_name")) for i in items[:5]) or "none"
        return [str(result_payload.get("low_stock_count", 0)), names]
    if action == "ops_summary":
        anomalies = result_payload.get("anomalies") or []
        anomaly_note = anomalies[0].get("deviation_note") if anomalies else "No anomalies detected."
        return [
            f"{result_payload.get('currency', '')} {result_payload.get('net_sales', 0)}",
            str(result_payload.get("completed_orders", 0)),
            str(anomaly_note),
        ]
    return [str(result_payload.get("action", "update"))]


def _recent_execution_count(db: Session, *, workspace_id: UUID, workflow_id: UUID) -> int:
    window_start = datetime.now(timezone.utc) - timedelta(hours=1)
    return int(
        db.scalar(
            select(func.count())
            .select_from(AutomationExecution)
            .where(
                AutomationExecution.workspace_id == workspace_id,
                AutomationExecution.workflow_id == workflow_id,
                AutomationExecution.created_at >= window_start,
                AutomationExecution.status.in_(("succeeded", "failed", "running")),
            )
        )
        or 0
    )


def execute_workflow(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    account: PlatformAccount,
    request: ExecutionRunRequest,
) -> AutomationExecution:
    """
    Execute a controlled automation workflow safely:
    1. Enforce workspace scoping and idempotency key (atomic savepoint prevents races).
    2. Block and audit unapproved workflows.
    3. Block and audit paused / kill-switched workflows.
    4. Enforce per-hour rate limits.
    5. Retry transient errors up to max_retries without duplicating completed actions.
    """
    if workflow.workspace_id != workspace.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workflow does not belong to target workspace.",
        )

    # Lock workflow row in PostgreSQL to serialize rate-limit checks & idempotency slot claims
    db.scalar(
        select(AutomationWorkflow)
        .where(AutomationWorkflow.id == workflow.id)
        .with_for_update()
    )
    db.refresh(workflow)

    existing = db.scalar(
        select(AutomationExecution).where(
            AutomationExecution.workspace_id == workspace.id,
            AutomationExecution.workflow_id == workflow.id,
            AutomationExecution.idempotency_key == request.idempotency_key,
        )
    )
    if existing is not None:
        return existing

    # Serialize state transitions on this workflow row in PostgreSQL
    db.scalar(
        select(AutomationWorkflow)
        .where(AutomationWorkflow.id == workflow.id)
        .with_for_update()
    )
    db.refresh(workflow)

    now = datetime.now(timezone.utc)
    safe_trigger = sanitize_sensitive_dict(request.trigger_payload)
    if not isinstance(safe_trigger, dict):
        safe_trigger = {}

    if workflow.requires_approval and workflow.approval_status != "approved":
        return _record_blocked_execution(
            db,
            workspace=workspace,
            workflow=workflow,
            account=account,
            idempotency_key=request.idempotency_key,
            trigger_payload=safe_trigger,
            status_name="blocked_unapproved",
            audit_action="execution.blocked_unapproved",
            reason="Execution blocked: workflow has not received human approval.",
            now=now,
        )

    if workflow.is_paused or workflow.kill_switch_triggered or not workflow.is_enabled:
        return _record_blocked_execution(
            db,
            workspace=workspace,
            workflow=workflow,
            account=account,
            idempotency_key=request.idempotency_key,
            trigger_payload=safe_trigger,
            status_name="blocked_paused",
            audit_action="execution.blocked_paused",
            reason="Execution blocked: workflow is paused or kill-switch is active.",
            now=now,
        )

    if (
        _recent_execution_count(
            db, workspace_id=workspace.id, workflow_id=workflow.id
        )
        >= workflow.rate_limit_per_hour
    ):
        return _record_blocked_execution(
            db,
            workspace=workspace,
            workflow=workflow,
            account=account,
            idempotency_key=request.idempotency_key,
            trigger_payload=safe_trigger,
            status_name="blocked_rate_limited",
            audit_action="execution.blocked_rate_limited",
            reason="Execution blocked: workflow hourly rate limit exceeded.",
            now=now,
        )

    # Atomically claim the idempotency slot before executing any action
    execution = AutomationExecution(
        workspace_id=workspace.id,
        workflow_id=workflow.id,
        idempotency_key=request.idempotency_key,
        status="running",
        attempt_count=0,
        trigger_payload=safe_trigger,
        result_payload={},
        error_message=None,
    )
    try:
        with db.begin_nested():
            db.add(execution)
            db.flush()
    except IntegrityError:
        winner = db.scalar(
            select(AutomationExecution).where(
                AutomationExecution.workspace_id == workspace.id,
                AutomationExecution.workflow_id == workflow.id,
                AutomationExecution.idempotency_key == request.idempotency_key,
            )
        )
        if winner is not None:
            return winner
        raise

    attempts = 0
    max_attempts = 1 + max(0, workflow.max_retries)
    last_error: str | None = None
    result_payload: dict[str, Any] = {}
    final_status = "failed"

    for attempt_idx in range(1, max_attempts + 1):
        attempts = attempt_idx
        if attempt_idx <= request.simulate_transient_failures:
            last_error = f"Simulated transient connector failure on attempt {attempt_idx}"
            continue
        try:
            result_payload = _run_controlled_action(
                db, workspace, workflow, safe_trigger
            )
            should_dispatch_webhook = (
                workflow.template_key == "webhook_notification"
                or bool((workflow.action_config or {}).get("webhook_enabled"))
            )
            if should_dispatch_webhook:
                requested_event = (workflow.action_config or {}).get("event_type")
                event_type = (
                    str(requested_event).strip()
                    if requested_event
                    else TEMPLATE_TO_WEBHOOK_EVENT.get(
                        workflow.template_key, "automation.workflow_executed"
                    )
                )
                delivery = dispatch_workspace_webhook(
                    db,
                    workspace=workspace,
                    workflow=workflow,
                    execution=execution,
                    actor=account,
                    event_type=event_type,
                    payload_data=result_payload,
                    attempt_number=attempt_idx,
                )
                result_payload = {
                    **result_payload,
                    "webhook_delivery_id": delivery.delivery_id,
                    "webhook_event": delivery.event_type,
                    "webhook_http_status": delivery.http_status_code,
                }

            if (workflow.action_config or {}).get("channel") == "whatsapp":
                body_params = _build_whatsapp_body_params(result_payload)
                whatsapp_log = dispatch_workspace_whatsapp_message(
                    db,
                    workspace=workspace,
                    workflow=workflow,
                    execution=execution,
                    actor=account,
                    body_params=body_params,
                )
                result_payload = {
                    **result_payload,
                    "whatsapp_log_id": str(whatsapp_log.id),
                    "whatsapp_status": whatsapp_log.status,
                }
            final_status = "succeeded"
            last_error = None
            break
        except (WebhookDeliveryError, WebhookValidationError, WebhookSecurityError) as exc:
            last_error = str(exc)[:300]
        except WhatsAppDeliveryError as exc:
            last_error = str(exc)[:300]
        except Exception:
            last_error = "Controlled action execution failed"

    execution.status = final_status
    execution.attempt_count = attempts
    execution.result_payload = result_payload
    execution.error_message = last_error
    execution.completed_at = datetime.now(timezone.utc)

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action=f"execution.{final_status}",
        resource_type="automation_workflow",
        resource_id=str(workflow.id),
        outcome=final_status,
        details={
            "idempotency_key": request.idempotency_key,
            "attempt_count": attempts,
            "error": last_error,
        },
    )
    db.flush()
    return execution


def _record_blocked_execution(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    account: PlatformAccount,
    idempotency_key: str,
    trigger_payload: dict[str, Any],
    status_name: str,
    audit_action: str,
    reason: str,
    now: datetime,
) -> AutomationExecution:
    execution = AutomationExecution(
        workspace_id=workspace.id,
        workflow_id=workflow.id,
        idempotency_key=idempotency_key,
        status=status_name,
        attempt_count=0,
        trigger_payload=trigger_payload,
        result_payload={},
        error_message=reason,
        completed_at=now,
    )
    try:
        with db.begin_nested():
            db.add(execution)
            db.flush()
    except IntegrityError:
        existing = db.scalar(
            select(AutomationExecution).where(
                AutomationExecution.workspace_id == workspace.id,
                AutomationExecution.workflow_id == workflow.id,
                AutomationExecution.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing
        raise

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action=audit_action,
        resource_type="automation_workflow",
        resource_id=str(workflow.id),
        outcome="blocked",
        details={"idempotency_key": idempotency_key},
    )
    db.flush()
    return execution


def get_workspace_workflow_or_404(
    db: Session, *, workspace_id: UUID, workflow_id: UUID
) -> AutomationWorkflow:
    workflow = db.scalar(
        select(AutomationWorkflow).where(
            AutomationWorkflow.id == workflow_id,
            AutomationWorkflow.workspace_id == workspace_id,
        )
    )
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Automation workflow not found in this workspace.",
        )
    return workflow
