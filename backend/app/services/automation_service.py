"""Controlled template-based automation engine with approvals, idempotency, retries, and kill switch."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.platform import (
    AutomationExecution,
    AutomationWorkflow,
    PlatformAccount,
    Workspace,
)
from app.schemas.operations import (
    AutomationTemplateOut,
    ExecutionRunRequest,
    WorkflowDraftRequest,
)
from app.services.analytics_service import compute_workspace_analytics
from app.services.auth_service import record_audit_event

CONTROLLED_TEMPLATES: dict[str, AutomationTemplateOut] = {
    "daily_ops_summary": AutomationTemplateOut(
        template_key="daily_ops_summary",
        name="Daily Operations Summary",
        description="Generates a grounded daily KPI & quality warning summary for the owner.",
        trigger_type="schedule:daily",
        default_condition={"min_records": 1},
        default_action={"channel": "dashboard_and_report", "action_type": "ops_summary"},
        requires_approval=True,
    ),
    "low_stock_alert": AutomationTemplateOut(
        template_key="low_stock_alert",
        name="Low-Stock & Reorder Alert",
        description="Flags SKUs or batches at or below reorder threshold and drafts reorder suggestions.",
        trigger_type="threshold:stock_level",
        default_condition={"use_item_reorder_level": True},
        default_action={"channel": "owner_alert", "action_type": "low_stock_notification"},
        requires_approval=True,
    ),
    "deadline_or_sla_reminder": AutomationTemplateOut(
        template_key="deadline_or_sla_reminder",
        name="Pending Order / Deliverable SLA Reminder",
        description="Identifies pending orders or agency deliverables needing team attention.",
        trigger_type="schedule:hourly",
        default_condition={"status": "pending"},
        default_action={"channel": "team_reminder", "action_type": "sla_reminder"},
        requires_approval=True,
    ),
    "refund_review_action": AutomationTemplateOut(
        template_key="refund_review_action",
        name="Refund / Financial Adjustment Action",
        description="High-risk financial action requiring explicit owner/admin approval before execution.",
        trigger_type="manual:owner_trigger",
        default_condition={"max_refund_amount": 500},
        default_action={"channel": "billing_queue", "action_type": "financial_refund"},
        requires_approval=True,
    ),
}


def list_automation_templates() -> list[AutomationTemplateOut]:
    return list(CONTROLLED_TEMPLATES.values())


def draft_workflow_from_template(
    db: Session,
    *,
    workspace: Workspace,
    account: PlatformAccount,
    payload: WorkflowDraftRequest,
) -> AutomationWorkflow:
    """Create a workflow strictly from a controlled template (no arbitrary code execution)."""
    template = CONTROLLED_TEMPLATES.get(payload.template_key)
    if template is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown controlled template '{payload.template_key}'.",
        )

    workflow = AutomationWorkflow(
        workspace_id=workspace.id,
        template_key=template.template_key,
        name=(payload.name or template.name).strip(),
        description=template.description,
        trigger_type=template.trigger_type,
        condition_config={**template.default_condition, **payload.condition_config},
        action_config={**template.default_action, **payload.action_config},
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
    decision: str,
    note: str | None = None,
) -> AutomationWorkflow:
    """Owner/admin approves or rejects a workflow before it can run."""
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
    """Execute deterministic, sandboxed action logic for the controlled template."""
    analytics = compute_workspace_analytics(db, workspace)
    if workflow.template_key == "low_stock_alert":
        return {
            "action": "low_stock_notification",
            "low_stock_count": len(analytics.low_stock_items),
            "items": [i.model_dump() for i in analytics.low_stock_items],
        }
    if workflow.template_key == "daily_ops_summary":
        return {
            "action": "ops_summary",
            "currency": analytics.currency,
            "net_sales": analytics.net_sales,
            "completed_orders": analytics.completed_orders_count,
            "warnings": analytics.coverage.quality_warnings,
        }
    if workflow.template_key == "deadline_or_sla_reminder":
        return {
            "action": "sla_reminder",
            "pending_orders_count": analytics.pending_orders_count,
        }
    return {
        "action": workflow.action_config.get("action_type", "controlled_action"),
        "approved_by_id": str(workflow.approved_by_id) if workflow.approved_by_id else None,
        "payload_echo": payload,
    }


def execute_workflow(
    db: Session,
    *,
    workspace: Workspace,
    workflow: AutomationWorkflow,
    account: PlatformAccount,
    request: ExecutionRunRequest,
) -> AutomationExecution:
    """
    Execute an automation workflow safely:
    1. Enforce idempotency key (retries never duplicate succeeded actions).
    2. Block and log if unapproved.
    3. Block and log if paused / kill-switch active.
    4. Retry transient errors up to max_retries and log failures.
    """
    existing = db.scalar(
        select(AutomationExecution).where(
            AutomationExecution.workspace_id == workspace.id,
            AutomationExecution.workflow_id == workflow.id,
            AutomationExecution.idempotency_key == request.idempotency_key,
        )
    )
    if existing is not None:
        return existing

    now = datetime.now(timezone.utc)

    if workflow.requires_approval and workflow.approval_status != "approved":
        execution = AutomationExecution(
            workspace_id=workspace.id,
            workflow_id=workflow.id,
            idempotency_key=request.idempotency_key,
            status="blocked_unapproved",
            attempt_count=0,
            trigger_payload=request.trigger_payload,
            result_payload={},
            error_message="Execution blocked: workflow has not received human approval.",
            completed_at=now,
        )
        db.add(execution)
        record_audit_event(
            db,
            workspace_id=workspace.id,
            actor=account,
            action="execution.blocked_unapproved",
            resource_type="automation_workflow",
            resource_id=str(workflow.id),
            outcome="blocked",
            details={"idempotency_key": request.idempotency_key},
        )
        db.flush()
        return execution

    if workflow.is_paused or workflow.kill_switch_triggered or not workflow.is_enabled:
        execution = AutomationExecution(
            workspace_id=workspace.id,
            workflow_id=workflow.id,
            idempotency_key=request.idempotency_key,
            status="blocked_paused",
            attempt_count=0,
            trigger_payload=request.trigger_payload,
            result_payload={},
            error_message="Execution blocked: workflow is paused or kill-switch is active.",
            completed_at=now,
        )
        db.add(execution)
        record_audit_event(
            db,
            workspace_id=workspace.id,
            actor=account,
            action="execution.blocked_paused",
            resource_type="automation_workflow",
            resource_id=str(workflow.id),
            outcome="blocked",
            details={"idempotency_key": request.idempotency_key},
        )
        db.flush()
        return execution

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
                db, workspace, workflow, request.trigger_payload
            )
            final_status = "succeeded"
            last_error = None
            break
        except Exception as exc:
            last_error = str(exc)

    execution = AutomationExecution(
        workspace_id=workspace.id,
        workflow_id=workflow.id,
        idempotency_key=request.idempotency_key,
        status=final_status,
        attempt_count=attempts,
        trigger_payload=request.trigger_payload,
        result_payload=result_payload,
        error_message=last_error,
        completed_at=datetime.now(timezone.utc),
    )
    db.add(execution)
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
