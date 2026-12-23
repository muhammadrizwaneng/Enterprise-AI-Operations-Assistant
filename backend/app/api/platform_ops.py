"""Platform API routes: data-import, integrations, analytics, ai-analysis, documents, automation, reports."""

from __future__ import annotations

import gzip
import json
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.platform import (
    AnalysisReport,
    AutomationExecution,
    AutomationWorkflow,
    DataImportJob,
    InboundWebhookEvent,
    IntegrationConnection,
    PlatformAccount,
    TenantDocument,
    WebhookDelivery,
    WhatsAppMessageLog,
    Workspace,
)
from app.schemas.operations import (
    AIAnalysisRequest,
    AnalysisReportOut,
    AnalyticsSummaryOut,
    AutomationExecutionOut,
    AutomationTemplateOut,
    AutomationWorkflowOut,
    DataImportJobOut,
    DocumentExtractResponse,
    ExecutionRunRequest,
    ForecastSummaryOut,
    ImportCommitResponse,
    ImportPreviewResponse,
    InboundWebhookEventOut,
    InboundWebhookIngestResponse,
    InboundWebhookOut,
    InboundWebhookUpsertRequest,
    IntegrationOut,
    IntegrationCredentialsUpsertRequest,
    IntegrationUpsertRequest,
    MetricDefinitionOut,
    TenantDocIngestRequest,
    TenantDocOut,
    TenantRagAskRequest,
    TenantRagAskResponse,
    WebhookDeliveryOut,
    WebhookIntegrationOut,
    WebhookIntegrationUpsertRequest,
    WhatsAppIntegrationOut,
    WhatsAppIntegrationUpsertRequest,
    WhatsAppMessageLogOut,
    WorkflowApprovalRequest,
    WorkflowDraftRequest,
)
from app.services.analysis_service import (
    export_report_markdown,
    generate_grounded_analysis,
    narrate_forecast,
)
from app.services.analytics_service import (
    compute_forecast_and_anomalies,
    compute_workspace_analytics,
    get_metric_definitions,
)
from app.services.auth_service import (
    get_current_account,
    record_audit_event,
    require_workspace_access,
    sanitize_sensitive_dict,
)
from app.services.automation_service import (
    approve_or_reject_workflow,
    draft_workflow_from_template,
    enable_workflow,
    execute_workflow,
    get_workspace_workflow_or_404,
    list_automation_templates,
    pause_or_kill_workflow,
)
from app.services.credential_vault_service import (
    CredentialEncryptionError,
    encrypt_credentials,
)
from app.services.data_import_service import (
    MAX_IMPORT_BYTES,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    ImportValidationError,
    commit_tabular_import,
    load_synthetic_demo_data,
    preview_upload,
)
from app.services.tenant_rag_service import (
    ask_tenant_rag,
    ingest_tenant_document,
    list_authorized_documents,
)
from app.services.document_extraction_service import (
    MAX_DOC_UPLOAD_BYTES,
    DocumentExtractionError,
    DocumentFetchError,
    extract_from_upload,
    fetch_url_text,
)
from app.services.webhook_connector_service import (
    WEBHOOK_PROVIDER_KEY,
    WebhookSecurityError,
    WebhookValidationError,
    upsert_webhook_integration,
)
from app.services.inbound_webhook_service import (
    INBOUND_WEBHOOK_PROVIDER_KEY,
    MAX_INBOUND_WEBHOOK_BYTES,
    InboundWebhookValidationError,
    ingest_inbound_webhook,
    process_inbound_webhook_event,
    upsert_inbound_webhook_integration,
)
from app.services.whatsapp_connector_service import (
    WHATSAPP_PROVIDER_KEY,
    WhatsAppValidationError,
    upsert_whatsapp_integration,
)

router = APIRouter()

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _get_workspace_or_404(db: Session, workspace_id: UUID) -> Workspace:
    workspace = db.get(Workspace, workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return workspace


async def _read_bounded_upload(file: UploadFile, *, max_bytes: int = MAX_IMPORT_BYTES) -> bytes:
    """Read upload in bounded chunks to prevent memory exhaustion on oversized files."""
    chunks: list[bytes] = []
    total = 0
    chunk_size = 256 * 1024
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Uploaded file exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _decompress_if_needed(raw_bytes: bytes, compressed: str | None) -> bytes:
    """Transparently gunzip a browser-side-compressed upload before parsing.

    The dashboard's file picker gzips large CSV/XLSX uploads in-browser so a
    non-technical user never sees a "file too large" error for an export that
    is well under 5 MB once compressed. Bounded to guard against gzip bombs.
    """
    if not compressed:
        return raw_bytes
    if compressed != "gzip":
        raise HTTPException(status_code=400, detail="Unsupported upload compression format.")
    try:
        decompressed = gzip.decompress(raw_bytes)
    except OSError as exc:
        raise HTTPException(status_code=400, detail="Failed to decompress uploaded file.") from exc
    if len(decompressed) > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                "Uploaded file exceeds maximum allowed size of "
                f"{MAX_XLSX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB once decompressed."
            ),
        )
    return decompressed


# --- Platform UI ---
@router.get("/platform", response_class=HTMLResponse, tags=["platform-ui"])
def platform_ui(request: Request) -> HTMLResponse:
    """Render the Universal AI Business Operations Platform UI."""
    return templates.TemplateResponse(request, "platform.html", {})


# --- /api/data-import ---
@router.post(
    "/api/data-import/{workspace_id}/preview",
    response_model=ImportPreviewResponse,
    tags=["data-import"],
)
async def preview_data_import(
    workspace_id: UUID,
    file: UploadFile = File(...),
    compressed: str | None = Form(default=None),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> ImportPreviewResponse:
    """Preview an uploaded CSV or Excel file with PHI/PII redaction and column suggestions."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    raw_bytes = await _read_bounded_upload(file)
    raw_bytes = _decompress_if_needed(raw_bytes, compressed)
    max_content_bytes = MAX_XLSX_UNCOMPRESSED_BYTES if compressed else MAX_IMPORT_BYTES
    try:
        return preview_upload(
            file.filename or "upload.csv",
            raw_bytes,
            industry=workspace.industry,
            max_bytes=max_content_bytes,
        )
    except ImportValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Failed to parse uploaded file.") from exc


@router.post(
    "/api/data-import/{workspace_id}/commit",
    response_model=ImportCommitResponse,
    tags=["data-import"],
)
async def commit_data_import(
    workspace_id: UUID,
    file: UploadFile = File(...),
    entity_type: str = Form(default="orders"),
    column_mapping_json: str | None = Form(default=None),
    compressed: str | None = Form(default=None),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> ImportCommitResponse:
    """Validate and commit CSV/Excel rows into tenant-scoped operational records."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    mapping: dict[str, str] | None = None
    if column_mapping_json:
        try:
            parsed = json.loads(column_mapping_json)
            if not isinstance(parsed, dict):
                raise HTTPException(
                    status_code=400, detail="column_mapping_json must be a JSON object"
                )
            mapping = {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid column_mapping_json"
            ) from exc

    raw_bytes = await _read_bounded_upload(file)
    raw_bytes = _decompress_if_needed(raw_bytes, compressed)
    max_content_bytes = MAX_XLSX_UNCOMPRESSED_BYTES if compressed else MAX_IMPORT_BYTES
    try:
        job, rejected = commit_tabular_import(
            db,
            workspace=workspace,
            account=account,
            filename=file.filename or "upload.csv",
            raw_bytes=raw_bytes,
            entity_type=entity_type,
            column_mapping=mapping,
            max_bytes=max_content_bytes,
        )
    except ImportValidationError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Import failed due to invalid file structure.") from exc

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="data_import.committed",
        resource_type="data_import_job",
        resource_id=str(job.id),
        details={
            "filename": job.filename,
            "accepted": job.accepted_rows,
            "rejected": job.rejected_rows,
            "phi_detected": job.phi_detected,
        },
    )
    db.commit()
    db.refresh(job)

    return ImportCommitResponse(
        job=DataImportJobOut.model_validate(job),
        rejected_rows_detail=rejected,
    )


@router.post(
    "/api/data-import/{workspace_id}/synthetic",
    response_model=ImportCommitResponse,
    tags=["data-import"],
)
def import_synthetic_demo(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> ImportCommitResponse:
    """Load industry-specific synthetic demo data safely for demonstrations."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    job, rejected = load_synthetic_demo_data(
        db, workspace=workspace, account=account
    )
    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="data_import.synthetic_loaded",
        resource_type="data_import_job",
        resource_id=str(job.id),
        details={"industry": workspace.industry, "accepted": job.accepted_rows},
    )
    db.commit()
    db.refresh(job)
    return ImportCommitResponse(
        job=DataImportJobOut.model_validate(job),
        rejected_rows_detail=rejected,
    )


@router.get(
    "/api/data-import/{workspace_id}/history",
    response_model=list[DataImportJobOut],
    tags=["data-import"],
)
def list_import_history(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[DataImportJobOut]:
    """List data import jobs and quality warnings for this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    jobs = list(
        db.scalars(
            select(DataImportJob)
            .where(DataImportJob.workspace_id == workspace_id)
            .order_by(DataImportJob.created_at.desc())
        ).all()
    )
    return [DataImportJobOut.model_validate(j) for j in jobs]


# --- /api/integrations ---
def _to_integration_out(conn: IntegrationConnection) -> IntegrationOut:
    """Serialize integration metadata without ever exposing encrypted or plaintext credentials."""
    return IntegrationOut(
        id=conn.id,
        workspace_id=conn.workspace_id,
        provider_key=conn.provider_key,
        display_name=conn.display_name,
        status=conn.status,
        consent_granted=conn.consent_granted,
        config=conn.config,
        has_credentials=bool(conn.encrypted_credentials),
        credential_key_version=conn.credential_key_version,
        credentials_updated_at=conn.credentials_updated_at,
        last_synced_at=conn.last_synced_at,
        created_at=conn.created_at,
    )


@router.get(
    "/api/integrations/{workspace_id}",
    response_model=list[IntegrationOut],
    tags=["integrations"],
)
def list_integrations(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[IntegrationOut]:
    """List registered or mock integration metadata for this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    rows = list(
        db.scalars(
            select(IntegrationConnection).where(
                IntegrationConnection.workspace_id == workspace_id
            )
        ).all()
    )
    return [_to_integration_out(r) for r in rows]


def _to_webhook_integration_out(conn: IntegrationConnection) -> WebhookIntegrationOut:
    cfg = conn.config or {}
    return WebhookIntegrationOut(
        id=conn.id,
        workspace_id=conn.workspace_id,
        provider_key=conn.provider_key,
        display_name=conn.display_name,
        status=conn.status,
        consent_granted=conn.consent_granted,
        endpoint_url=str(cfg.get("endpoint_url") or ""),
        subscribed_events=list(cfg.get("subscribed_events") or []),
        has_signing_secret=bool(conn.encrypted_credentials),
        credential_key_version=conn.credential_key_version,
        credentials_updated_at=conn.credentials_updated_at,
        last_synced_at=conn.last_synced_at,
        created_at=conn.created_at,
    )


@router.get(
    "/api/integrations/{workspace_id}/webhooks",
    response_model=WebhookIntegrationOut,
    tags=["integrations"],
)
def get_webhook_integration(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WebhookIntegrationOut:
    """Retrieve workspace outbound webhook configuration without exposing signing secrets."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == WEBHOOK_PROVIDER_KEY,
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Outbound webhook integration not configured")
    return _to_webhook_integration_out(conn)


@router.put(
    "/api/integrations/{workspace_id}/webhooks",
    response_model=WebhookIntegrationOut,
    tags=["integrations"],
)
def upsert_webhook_integration_route(
    workspace_id: UUID,
    payload: WebhookIntegrationUpsertRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WebhookIntegrationOut:
    """Create or update signed outbound webhook configuration (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    try:
        conn = upsert_webhook_integration(
            db,
            workspace_id=workspace_id,
            actor=account,
            endpoint_url=payload.endpoint_url,
            subscribed_events=payload.subscribed_events,
            consent_granted=payload.consent_granted,
            signing_secret=payload.signing_secret,
            display_name=payload.display_name,
        )
    except (WebhookValidationError, WebhookSecurityError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CredentialEncryptionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    db.commit()
    db.refresh(conn)
    return _to_webhook_integration_out(conn)


@router.delete(
    "/api/integrations/{workspace_id}/webhooks",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["integrations"],
)
def delete_webhook_integration_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    """Delete outbound webhook integration and its encrypted signing secret (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == WEBHOOK_PROVIDER_KEY,
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Outbound webhook integration not configured")

    db.delete(conn)
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.webhook_deleted",
        resource_type="integration",
        resource_id=WEBHOOK_PROVIDER_KEY,
        details={},
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api/integrations/{workspace_id}/webhooks/deliveries",
    response_model=list[WebhookDeliveryOut],
    tags=["integrations"],
)
def list_webhook_deliveries_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[WebhookDeliveryOut]:
    """List recent outbound webhook delivery outcomes for this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    rows = list(
        db.scalars(
            select(WebhookDelivery)
            .where(WebhookDelivery.workspace_id == workspace_id)
            .order_by(WebhookDelivery.created_at.desc())
            .limit(100)
        ).all()
    )
    return [WebhookDeliveryOut.model_validate(r) for r in rows]


# --- WhatsApp Outbound Alerts ---
def _to_whatsapp_integration_out(conn: IntegrationConnection) -> WhatsAppIntegrationOut:
    cfg = conn.config or {}
    return WhatsAppIntegrationOut(
        id=conn.id,
        workspace_id=conn.workspace_id,
        provider_key=conn.provider_key,
        display_name=conn.display_name,
        status=conn.status,
        consent_granted=conn.consent_granted,
        phone_number_id=str(cfg.get("phone_number_id") or ""),
        recipient_phone=str(cfg.get("recipient_phone") or ""),
        template_name=str(cfg.get("template_name") or ""),
        template_language=str(cfg.get("template_language") or "en_US"),
        has_credentials=bool(conn.encrypted_credentials),
        credential_key_version=conn.credential_key_version,
        credentials_updated_at=conn.credentials_updated_at,
        created_at=conn.created_at,
    )


@router.get(
    "/api/integrations/{workspace_id}/whatsapp",
    response_model=WhatsAppIntegrationOut,
    tags=["integrations"],
)
def get_whatsapp_integration(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WhatsAppIntegrationOut:
    """Retrieve workspace WhatsApp alert configuration without exposing the access token."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == WHATSAPP_PROVIDER_KEY,
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="WhatsApp integration not configured")
    return _to_whatsapp_integration_out(conn)


@router.put(
    "/api/integrations/{workspace_id}/whatsapp",
    response_model=WhatsAppIntegrationOut,
    tags=["integrations"],
)
def upsert_whatsapp_integration_route(
    workspace_id: UUID,
    payload: WhatsAppIntegrationUpsertRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WhatsAppIntegrationOut:
    """Create or update WhatsApp alert configuration (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    try:
        conn = upsert_whatsapp_integration(
            db,
            workspace_id=workspace_id,
            actor=account,
            phone_number_id=payload.phone_number_id,
            recipient_phone=payload.recipient_phone,
            template_name=payload.template_name,
            template_language=payload.template_language,
            consent_granted=payload.consent_granted,
            access_token=payload.access_token,
            display_name=payload.display_name,
        )
    except WhatsAppValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CredentialEncryptionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    db.commit()
    db.refresh(conn)
    return _to_whatsapp_integration_out(conn)


@router.delete(
    "/api/integrations/{workspace_id}/whatsapp",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["integrations"],
)
def delete_whatsapp_integration_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    """Delete WhatsApp alert integration and its encrypted access token (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == WHATSAPP_PROVIDER_KEY,
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="WhatsApp integration not configured")

    db.delete(conn)
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.whatsapp_deleted",
        resource_type="integration",
        resource_id=WHATSAPP_PROVIDER_KEY,
        details={},
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api/integrations/{workspace_id}/whatsapp/messages",
    response_model=list[WhatsAppMessageLogOut],
    tags=["integrations"],
)
def list_whatsapp_messages_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[WhatsAppMessageLogOut]:
    """List recent outbound WhatsApp message outcomes for this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    rows = list(
        db.scalars(
            select(WhatsAppMessageLog)
            .where(WhatsAppMessageLog.workspace_id == workspace_id)
            .order_by(WhatsAppMessageLog.created_at.desc())
            .limit(100)
        ).all()
    )
    return [WhatsAppMessageLogOut.model_validate(r) for r in rows]


# --- Inbound Webhooks (Phase 3.2) ---
def _to_inbound_webhook_out(conn: IntegrationConnection) -> InboundWebhookOut:
    cfg = conn.config or {}
    endpoint_id = str(cfg.get("endpoint_id") or "")
    return InboundWebhookOut(
        id=conn.id,
        workspace_id=conn.workspace_id,
        provider_key=conn.provider_key,
        display_name=conn.display_name,
        status=conn.status,
        consent_granted=conn.consent_granted,
        endpoint_id=endpoint_id,
        ingest_path=f"/api/webhooks/inbound/{endpoint_id}",
        allowed_events=list(cfg.get("allowed_events") or []),
        replay_window_seconds=int(cfg.get("replay_window_seconds") or 300),
        event_workflow_map=dict(cfg.get("event_workflow_map") or {}),
        has_signing_secret=bool(conn.encrypted_credentials),
        credential_key_version=conn.credential_key_version,
        credentials_updated_at=conn.credentials_updated_at,
        last_synced_at=conn.last_synced_at,
        created_at=conn.created_at,
    )


@router.get(
    "/api/integrations/{workspace_id}/inbound-webhooks",
    response_model=InboundWebhookOut,
    tags=["integrations"],
)
def get_inbound_webhook_integration(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> InboundWebhookOut:
    """Retrieve workspace inbound webhook configuration without exposing signing secrets."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == INBOUND_WEBHOOK_PROVIDER_KEY,
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Inbound webhook integration not configured")
    return _to_inbound_webhook_out(conn)


@router.put(
    "/api/integrations/{workspace_id}/inbound-webhooks",
    response_model=InboundWebhookOut,
    tags=["integrations"],
)
def upsert_inbound_webhook_integration_route(
    workspace_id: UUID,
    payload: InboundWebhookUpsertRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> InboundWebhookOut:
    """Create or update inbound webhook integration (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    try:
        conn = upsert_inbound_webhook_integration(
            db,
            workspace_id=workspace_id,
            actor=account,
            allowed_events=payload.allowed_events,
            consent_granted=payload.consent_granted,
            replay_window_seconds=payload.replay_window_seconds,
            event_workflow_map=payload.event_workflow_map,
            signing_secret=payload.signing_secret,
            rotate_endpoint_id=payload.rotate_endpoint_id,
            display_name=payload.display_name,
        )
    except InboundWebhookValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CredentialEncryptionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    db.commit()
    db.refresh(conn)
    return _to_inbound_webhook_out(conn)


@router.delete(
    "/api/integrations/{workspace_id}/inbound-webhooks",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["integrations"],
)
def delete_inbound_webhook_integration_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    """Delete inbound webhook integration and its encrypted signing secret (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == INBOUND_WEBHOOK_PROVIDER_KEY,
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Inbound webhook integration not configured")

    db.delete(conn)
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.inbound_webhook_deleted",
        resource_type="integration",
        resource_id=INBOUND_WEBHOOK_PROVIDER_KEY,
        details={},
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api/integrations/{workspace_id}/inbound-webhooks/events",
    response_model=list[InboundWebhookEventOut],
    tags=["integrations"],
)
def list_inbound_webhook_events_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[InboundWebhookEventOut]:
    """List durable inbound webhook events for this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    rows = list(
        db.scalars(
            select(InboundWebhookEvent)
            .where(InboundWebhookEvent.workspace_id == workspace_id)
            .order_by(InboundWebhookEvent.received_at.desc())
            .limit(100)
        ).all()
    )
    return [InboundWebhookEventOut.model_validate(r) for r in rows]


@router.post(
    "/api/integrations/{workspace_id}/inbound-webhooks/events/{event_id}/retry",
    response_model=InboundWebhookEventOut,
    tags=["integrations"],
)
def retry_inbound_webhook_event_route(
    workspace_id: UUID,
    event_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> InboundWebhookEventOut:
    """Safely retry a failed inbound webhook event (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    event = db.scalar(
        select(InboundWebhookEvent).where(
            InboundWebhookEvent.id == event_id,
            InboundWebhookEvent.workspace_id == workspace_id,
        )
    )
    if event is None:
        raise HTTPException(status_code=404, detail="Inbound webhook event not found")
    if event.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only failed inbound webhook events can be retried (current status: '{event.status}').",
        )

    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == INBOUND_WEBHOOK_PROVIDER_KEY,
        )
    )
    event.attempt_count = (event.attempt_count or 1) + 1
    process_inbound_webhook_event(db, event=event, integration=conn, actor=account)
    db.commit()
    db.refresh(event)
    return InboundWebhookEventOut.model_validate(event)


@router.post(
    "/api/webhooks/inbound/{endpoint_id}",
    response_model=InboundWebhookIngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["webhooks"],
)
async def receive_inbound_webhook_route(
    endpoint_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> InboundWebhookIngestResponse:
    """Receive, verify (HMAC-SHA256), persist, and process a signed inbound webhook event."""
    content_length_hdr = request.headers.get("content-length")
    if content_length_hdr is not None:
        try:
            if int(content_length_hdr) > MAX_INBOUND_WEBHOOK_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Webhook payload exceeds maximum allowed size.",
                )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length header.",
            ) from exc

    raw_body = await request.body()
    event = ingest_inbound_webhook(
        db,
        endpoint_id=endpoint_id,
        content_type=request.headers.get("content-type"),
        raw_body=raw_body,
        signature_header=request.headers.get("x-novaforge-signature-256"),
        timestamp_header=request.headers.get("x-novaforge-timestamp"),
        delivery_id=request.headers.get("x-novaforge-delivery-id"),
        event_type=request.headers.get("x-novaforge-event"),
    )
    return InboundWebhookIngestResponse(
        accepted=True,
        event_id=event.id,
        delivery_id=event.delivery_id,
        event_type=event.event_type,
        status=event.status,
    )


@router.get(
    "/api/integrations/{workspace_id}/{provider_key}",
    response_model=IntegrationOut,
    tags=["integrations"],
)
def get_integration_metadata(
    workspace_id: UUID,
    provider_key: str,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> IntegrationOut:
    """Retrieve single integration metadata without returning credentials."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == provider_key.strip().lower(),
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Integration not found")
    return _to_integration_out(conn)


@router.post(
    "/api/integrations/{workspace_id}",
    response_model=IntegrationOut,
    tags=["integrations"],
)
def upsert_integration(
    workspace_id: UUID,
    payload: IntegrationUpsertRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> IntegrationOut:
    """Register or update integration metadata with recursive secret redaction."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    if not payload.consent_granted:
        raise HTTPException(
            status_code=400,
            detail="Explicit authorization consent is required before connecting an integration.",
        )

    existing = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == payload.provider_key.strip().lower(),
        )
    )
    sanitized_config = sanitize_sensitive_dict(payload.config)
    if not isinstance(sanitized_config, dict):
        sanitized_config = {}
    now = datetime.now(timezone.utc)
    if existing is not None:
        existing.display_name = payload.display_name.strip()
        existing.status = payload.status
        existing.consent_granted = payload.consent_granted
        existing.config = sanitized_config
        existing.last_synced_at = now
        conn = existing
    else:
        conn = IntegrationConnection(
            workspace_id=workspace_id,
            provider_key=payload.provider_key.strip().lower(),
            display_name=payload.display_name.strip(),
            status=payload.status,
            consent_granted=payload.consent_granted,
            config=sanitized_config,
            last_synced_at=now,
        )
        db.add(conn)

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.updated",
        resource_type="integration",
        resource_id=payload.provider_key,
        details={"status": payload.status},
    )
    db.commit()
    db.refresh(conn)
    return _to_integration_out(conn)


def _get_workspace_integration_for_credentials(
    db: Session,
    *,
    workspace_id: UUID,
    provider_key: str,
) -> IntegrationConnection:
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == provider_key.strip().lower(),
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Integration not found")
    if not conn.consent_granted:
        raise HTTPException(
            status_code=400,
            detail="Explicit authorization consent is required before storing credentials.",
        )
    return conn


@router.post(
    "/api/integrations/{workspace_id}/{provider_key}/credentials",
    response_model=IntegrationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["integrations"],
)
def create_integration_credentials(
    workspace_id: UUID,
    provider_key: str,
    payload: IntegrationCredentialsUpsertRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> IntegrationOut:
    """Encrypt and store initial credentials for a workspace integration (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    conn = _get_workspace_integration_for_credentials(
        db, workspace_id=workspace_id, provider_key=provider_key
    )
    if conn.encrypted_credentials:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Credentials already exist for this integration; use PUT to update.",
        )

    try:
        envelope, key_version = encrypt_credentials(
            payload.credentials,
            workspace_id=workspace_id,
            provider_key=conn.provider_key,
        )
    except CredentialEncryptionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    conn.encrypted_credentials = envelope
    conn.credential_key_version = key_version
    conn.credentials_updated_at = now
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.credentials_created",
        resource_type="integration",
        resource_id=conn.provider_key,
        details={"key_version": key_version, "field_count": len(payload.credentials)},
    )
    db.commit()
    db.refresh(conn)
    return _to_integration_out(conn)


@router.put(
    "/api/integrations/{workspace_id}/{provider_key}/credentials",
    response_model=IntegrationOut,
    tags=["integrations"],
)
def update_integration_credentials(
    workspace_id: UUID,
    provider_key: str,
    payload: IntegrationCredentialsUpsertRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> IntegrationOut:
    """Rotate or update encrypted credentials for a workspace integration (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    conn = _get_workspace_integration_for_credentials(
        db, workspace_id=workspace_id, provider_key=provider_key
    )

    try:
        envelope, key_version = encrypt_credentials(
            payload.credentials,
            workspace_id=workspace_id,
            provider_key=conn.provider_key,
        )
    except CredentialEncryptionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    conn.encrypted_credentials = envelope
    conn.credential_key_version = key_version
    conn.credentials_updated_at = now
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.credentials_updated",
        resource_type="integration",
        resource_id=conn.provider_key,
        details={"key_version": key_version, "field_count": len(payload.credentials)},
    )
    db.commit()
    db.refresh(conn)
    return _to_integration_out(conn)


@router.delete(
    "/api/integrations/{workspace_id}/{provider_key}/credentials",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["integrations"],
)
def delete_integration_credentials(
    workspace_id: UUID,
    provider_key: str,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    """Remove stored encrypted credentials for a workspace integration (admin/owner only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)
    conn = db.scalar(
        select(IntegrationConnection).where(
            IntegrationConnection.workspace_id == workspace_id,
            IntegrationConnection.provider_key == provider_key.strip().lower(),
        )
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Integration not found")

    conn.encrypted_credentials = None
    conn.credential_key_version = None
    conn.credentials_updated_at = None
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="integration.credentials_deleted",
        resource_type="integration",
        resource_id=conn.provider_key,
        details={},
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- /api/analytics ---
@router.get(
    "/api/analytics/{workspace_id}/definitions",
    response_model=list[MetricDefinitionOut],
    tags=["analytics"],
)
def analytics_definitions(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[MetricDefinitionOut]:
    """Return deterministic metric definitions, currency, timezone, and returns/cancellations rules."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    return get_metric_definitions(workspace)


@router.get(
    "/api/analytics/{workspace_id}/summary",
    response_model=AnalyticsSummaryOut,
    tags=["analytics"],
)
def analytics_summary(
    workspace_id: UUID,
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    include_returns: bool = Query(default=False),
    include_cancelled: bool = Query(default=False),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AnalyticsSummaryOut:
    """Calculate exact deterministic business metrics scoped to workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    return compute_workspace_analytics(
        db,
        workspace,
        start_date=start_date,
        end_date=end_date,
        include_returns=include_returns,
        include_cancelled=include_cancelled,
    )


@router.get(
    "/api/analytics/{workspace_id}/forecast",
    response_model=ForecastSummaryOut,
    tags=["analytics"],
)
def analytics_forecast(
    workspace_id: UUID,
    narrate: bool = Query(default=False),
    language: str = Query(default="en"),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> ForecastSummaryOut:
    """Deterministic sales forecast, anomaly detection, and stockout reorder suggestions."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    forecast = compute_forecast_and_anomalies(db, workspace)
    if narrate:
        narrative, model, provider = narrate_forecast(forecast, language=language)
        forecast.narrative = narrative
        forecast.model = model
        forecast.provider = provider
    return forecast


# --- /api/ai/analysis ---
@router.post(
    "/api/ai/analysis/{workspace_id}",
    response_model=AnalysisReportOut,
    tags=["ai-analysis"],
)
def create_ai_analysis(
    workspace_id: UUID,
    payload: AIAnalysisRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AnalysisReportOut:
    """Generate and persist a grounded AI analysis report separating facts and assumptions."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    report = generate_grounded_analysis(
        db,
        workspace=workspace,
        account=account,
        title=payload.title,
        use_llm=payload.use_llm,
        language=payload.language,
    )
    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="analysis_report.created",
        resource_type="analysis_report",
        resource_id=str(report.id),
    )
    db.commit()
    db.refresh(report)
    return AnalysisReportOut.model_validate(report)


# --- /api/reports ---
@router.get(
    "/api/reports/{workspace_id}",
    response_model=list[AnalysisReportOut],
    tags=["reports"],
)
def list_reports(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[AnalysisReportOut]:
    """List saved analysis reports for a workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    reports = list(
        db.scalars(
            select(AnalysisReport)
            .where(AnalysisReport.workspace_id == workspace_id)
            .order_by(AnalysisReport.created_at.desc())
        ).all()
    )
    return [AnalysisReportOut.model_validate(r) for r in reports]


@router.get(
    "/api/reports/{workspace_id}/{report_id}/export",
    tags=["reports"],
)
def export_report(
    workspace_id: UUID,
    report_id: UUID,
    format: str = Query(default="markdown", pattern="^(markdown|json)$"),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
):
    """Export a saved report as Markdown or JSON."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    report = db.scalar(
        select(AnalysisReport).where(
            AnalysisReport.id == report_id,
            AnalysisReport.workspace_id == workspace_id,
        )
    )
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found in this workspace")

    if format == "json":
        return AnalysisReportOut.model_validate(report)
    return PlainTextResponse(
        content=export_report_markdown(report),
        media_type="text/markdown; charset=utf-8",
    )


@router.delete(
    "/api/reports/{workspace_id}/{report_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["reports"],
)
def delete_report(
    workspace_id: UUID,
    report_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    """Delete a saved report strictly within the caller's workspace (admin+ only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    report = db.scalar(
        select(AnalysisReport).where(
            AnalysisReport.id == report_id,
            AnalysisReport.workspace_id == workspace_id,
        )
    )
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found in this workspace")
    db.delete(report)
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="analysis_report.deleted",
        resource_type="analysis_report",
        resource_id=str(report_id),
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- /api/documents (Tenant-scoped RAG) ---
@router.post(
    "/api/documents/{workspace_id}/extract",
    response_model=DocumentExtractResponse,
    tags=["documents"],
)
async def extract_document_content(
    workspace_id: UUID,
    file: UploadFile | None = File(default=None),
    source_url: str | None = Form(default=None),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> DocumentExtractResponse:
    """
    Extract plain text from an uploaded PDF/TXT file or a safely-fetched URL, for the
    user to review before saving — this never persists anything on its own.
    """
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)

    has_file = file is not None and bool(file.filename)
    has_url = bool((source_url or "").strip())
    if has_file == has_url:
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one of: a PDF/TXT file, or a link — not both or neither.",
        )

    try:
        if has_file:
            raw_bytes = await _read_bounded_upload(file, max_bytes=MAX_DOC_UPLOAD_BYTES)
            content = extract_from_upload(file.filename or "document.txt", raw_bytes)
            source_label = file.filename or "uploaded file"
        else:
            content, source_label = fetch_url_text(source_url or "")
    except (DocumentExtractionError, DocumentFetchError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return DocumentExtractResponse(
        content=content, source=source_label, char_count=len(content)
    )


@router.post(
    "/api/documents/{workspace_id}/ingest",
    response_model=TenantDocOut,
    tags=["documents"],
)
def ingest_document(
    workspace_id: UUID,
    payload: TenantDocIngestRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> TenantDocOut:
    """Ingest an authorized SOP, policy, or guide strictly into this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    doc = ingest_tenant_document(
        db, workspace=workspace, account=account, payload=payload
    )
    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="document.ingested",
        resource_type="tenant_document",
        resource_id=str(doc.id),
        details={"title": doc.title, "allowed_roles": doc.allowed_roles},
    )
    db.commit()
    db.refresh(doc)
    return TenantDocOut.model_validate(doc)


@router.get(
    "/api/documents/{workspace_id}",
    response_model=list[TenantDocOut],
    tags=["documents"],
)
def list_documents(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[TenantDocOut]:
    """List workspace documents authorized for the caller's role."""
    membership = require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    docs = list_authorized_documents(
        db, workspace=workspace, member_role=membership.role
    )
    return [TenantDocOut.model_validate(d) for d in docs]


@router.delete(
    "/api/documents/{workspace_id}/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["documents"],
)
def delete_document(
    workspace_id: UUID,
    document_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> Response:
    """Delete a workspace document strictly within the caller's workspace (admin+ only)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    doc = db.scalar(
        select(TenantDocument).where(
            TenantDocument.id == document_id,
            TenantDocument.workspace_id == workspace_id,
        )
    )
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found in this workspace")
    db.delete(doc)
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="document.deleted",
        resource_type="tenant_document",
        resource_id=str(document_id),
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/api/documents/{workspace_id}/ask",
    response_model=TenantRagAskResponse,
    tags=["documents"],
)
def ask_documents(
    workspace_id: UUID,
    payload: TenantRagAskRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> TenantRagAskResponse:
    """Ask a question grounded only in this tenant's role-authorized documents."""
    membership = require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    return ask_tenant_rag(
        db,
        workspace=workspace,
        member_role=membership.role,
        question=payload.question,
        top_k=payload.top_k,
        min_similarity=payload.min_similarity,
        use_llm=payload.use_llm,
        language=payload.language,
    )


# --- /api/automation ---
@router.get(
    "/api/automation/templates",
    response_model=list[AutomationTemplateOut],
    tags=["automation"],
)
def get_automation_templates() -> list[AutomationTemplateOut]:
    """List controlled internal automation templates."""
    return list_automation_templates()


@router.post(
    "/api/automation/workflows/{workspace_id}",
    response_model=AutomationWorkflowOut,
    tags=["automation"],
)
def draft_workflow(
    workspace_id: UUID,
    payload: WorkflowDraftRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AutomationWorkflowOut:
    """Draft a workflow from a controlled template (requires approval before running)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    wf = draft_workflow_from_template(
        db, workspace=workspace, account=account, payload=payload
    )
    db.commit()
    db.refresh(wf)
    return AutomationWorkflowOut.model_validate(wf)


@router.get(
    "/api/automation/workflows/{workspace_id}",
    response_model=list[AutomationWorkflowOut],
    tags=["automation"],
)
def list_workflows(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[AutomationWorkflowOut]:
    """List automation workflows in this workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workflows = list(
        db.scalars(
            select(AutomationWorkflow)
            .where(AutomationWorkflow.workspace_id == workspace_id)
            .order_by(AutomationWorkflow.created_at.desc())
        ).all()
    )
    return [AutomationWorkflowOut.model_validate(w) for w in workflows]


@router.post(
    "/api/automation/workflows/{workspace_id}/{workflow_id}/approve",
    response_model=AutomationWorkflowOut,
    tags=["automation"],
)
def approve_workflow_route(
    workspace_id: UUID,
    workflow_id: UUID,
    payload: WorkflowApprovalRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AutomationWorkflowOut:
    """Admin/owner approves or rejects a drafted workflow (owner required for high-risk templates)."""
    actor_membership = require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    wf = get_workspace_workflow_or_404(
        db, workspace_id=workspace.id, workflow_id=workflow_id
    )
    wf = approve_or_reject_workflow(
        db,
        workspace=workspace,
        workflow=wf,
        account=account,
        actor_membership=actor_membership,
        decision=payload.decision,
        note=payload.note,
    )
    db.commit()
    db.refresh(wf)
    return AutomationWorkflowOut.model_validate(wf)


@router.post(
    "/api/automation/workflows/{workspace_id}/{workflow_id}/pause",
    response_model=AutomationWorkflowOut,
    tags=["automation"],
)
def pause_workflow_route(
    workspace_id: UUID,
    workflow_id: UUID,
    kill_switch: bool = Query(default=False),
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AutomationWorkflowOut:
    """Owner/admin pauses or triggers kill switch on a workflow."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    wf = get_workspace_workflow_or_404(
        db, workspace_id=workspace.id, workflow_id=workflow_id
    )
    wf = pause_or_kill_workflow(
        db,
        workspace=workspace,
        workflow=wf,
        account=account,
        kill_switch=kill_switch,
    )
    db.commit()
    db.refresh(wf)
    return AutomationWorkflowOut.model_validate(wf)


@router.post(
    "/api/automation/workflows/{workspace_id}/{workflow_id}/enable",
    response_model=AutomationWorkflowOut,
    tags=["automation"],
)
def enable_workflow_route(
    workspace_id: UUID,
    workflow_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AutomationWorkflowOut:
    """Owner/admin re-enables an approved workflow."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    wf = get_workspace_workflow_or_404(
        db, workspace_id=workspace.id, workflow_id=workflow_id
    )
    wf = enable_workflow(db, workspace=workspace, workflow=wf, account=account)
    db.commit()
    db.refresh(wf)
    return AutomationWorkflowOut.model_validate(wf)


@router.post(
    "/api/automation/executions/{workspace_id}/{workflow_id}/run",
    response_model=AutomationExecutionOut,
    tags=["automation"],
)
def run_workflow_route(
    workspace_id: UUID,
    workflow_id: UUID,
    payload: ExecutionRunRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> AutomationExecutionOut:
    """Execute an approved workflow (admin/owner only) with idempotency, rate limits, and retries."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    wf = get_workspace_workflow_or_404(
        db, workspace_id=workspace.id, workflow_id=workflow_id
    )
    execution = execute_workflow(
        db,
        workspace=workspace,
        workflow=wf,
        account=account,
        request=payload,
    )
    db.commit()
    db.refresh(execution)
    return AutomationExecutionOut.model_validate(execution)


@router.get(
    "/api/automation/executions/{workspace_id}",
    response_model=list[AutomationExecutionOut],
    tags=["automation"],
)
def list_executions_route(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[AutomationExecutionOut]:
    """List workflow execution history and failures for a workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    executions = list(
        db.scalars(
            select(AutomationExecution)
            .where(AutomationExecution.workspace_id == workspace_id)
            .order_by(AutomationExecution.created_at.desc())
            .limit(100)
        ).all()
    )
    return [AutomationExecutionOut.model_validate(e) for e in executions]
