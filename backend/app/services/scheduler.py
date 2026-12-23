"""
Lightweight in-process scheduler for proactive automation workflows.

No Redis/Celery/new infra — a single APScheduler BackgroundScheduler drives
one recurring job that calls into the existing, already-tested automation
engine (execute_workflow) with a deterministic per-period idempotency key,
so the existing unique-constraint + idempotency machinery in
automation_service.py guarantees at-most-once execution per schedule bucket
with zero new concurrency code.
"""

from __future__ import annotations

from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import SessionLocal
from app.models.platform import (
    AutomationExecution,
    AutomationWorkflow,
    PlatformAccount,
    Workspace,
)
from app.schemas.operations import ExecutionRunRequest
from app.services.automation_service import execute_workflow

logger = get_logger(__name__)

SCHEDULED_TRIGGER_TYPES = ("schedule:daily", "schedule:hourly")
SCHEDULER_POLL_INTERVAL_SECONDS = 15 * 60

_scheduler: BackgroundScheduler | None = None


def _bucket_for(trigger_type: str, now: datetime) -> str:
    """Schedule-period bucket string used as part of the idempotency key."""
    if trigger_type == "schedule:hourly":
        return now.strftime("%Y-%m-%d-%H")
    return now.strftime("%Y-%m-%d")


def run_due_scheduled_workflows() -> None:
    """Run every approved, enabled, non-paused scheduled workflow not yet run this bucket."""
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        workflows = list(
            db.scalars(
                select(AutomationWorkflow)
                .where(
                    AutomationWorkflow.approval_status == "approved",
                    AutomationWorkflow.is_enabled.is_(True),
                    AutomationWorkflow.is_paused.is_(False),
                    AutomationWorkflow.kill_switch_triggered.is_(False),
                    AutomationWorkflow.trigger_type.in_(SCHEDULED_TRIGGER_TYPES),
                )
                .with_for_update(skip_locked=True)
            ).all()
        )

        for workflow in workflows:
            bucket = _bucket_for(workflow.trigger_type, now)
            idempotency_key = f"schedule:{workflow.id}:{bucket}"

            already_ran = db.scalar(
                select(AutomationExecution).where(
                    AutomationExecution.workspace_id == workflow.workspace_id,
                    AutomationExecution.workflow_id == workflow.id,
                    AutomationExecution.idempotency_key == idempotency_key,
                )
            )
            if already_ran is not None:
                continue

            workspace = db.get(Workspace, workflow.workspace_id)
            actor_id = workflow.approved_by_id or workflow.created_by_id
            actor = db.get(PlatformAccount, actor_id) if actor_id else None
            if workspace is None or actor is None:
                continue

            try:
                execute_workflow(
                    db,
                    workspace=workspace,
                    workflow=workflow,
                    account=actor,
                    request=ExecutionRunRequest(idempotency_key=idempotency_key),
                )
                db.commit()
            except Exception:
                logger.exception(
                    "Scheduled workflow execution failed workflow_id=%s", workflow.id
                )
                db.rollback()
    finally:
        db.close()


def start_scheduler() -> BackgroundScheduler:
    """Start the in-process scheduler. Idempotent — safe to call once at app startup."""
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        run_due_scheduled_workflows,
        "interval",
        seconds=SCHEDULER_POLL_INTERVAL_SECONDS,
        id="run_due_scheduled_workflows",
        next_run_time=datetime.now(timezone.utc),
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info("Automation scheduler started (poll interval=%ss)", SCHEDULER_POLL_INTERVAL_SECONDS)
    return scheduler


def stop_scheduler() -> None:
    """Stop the in-process scheduler, if running."""
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
