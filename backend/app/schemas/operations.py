"""Pydantic schemas for data import, integrations, analytics, AI reports, RAG, and automations."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


# --- Data Import ---
class ImportPreviewResponse(BaseModel):
    filename: str
    source_type: str
    total_rows: int
    columns: list[str]
    suggested_mapping: dict[str, str]
    sample_rows: list[dict[str, Any]]
    phi_detected: bool
    warnings: list[str]


class ImportRejectedRow(BaseModel):
    row_number: int
    raw_row: dict[str, Any]
    reason: str


class DataImportJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    filename: str
    source_type: str
    entity_type: str
    status: str
    total_rows: int
    accepted_rows: int
    rejected_rows: int
    duplicate_rows: int
    column_mapping: dict[str, str]
    quality_warnings: list[str]
    rejected_samples: list[dict[str, Any]]
    phi_detected: bool
    created_at: datetime


class ImportCommitResponse(BaseModel):
    job: DataImportJobOut
    rejected_rows_detail: list[ImportRejectedRow]


# --- Integrations ---
class IntegrationUpsertRequest(BaseModel):
    provider_key: str = Field(..., min_length=2, max_length=60)
    display_name: str = Field(..., min_length=2, max_length=120)
    status: Literal["connected", "disconnected", "mock"] = "mock"
    consent_granted: bool = True
    config: dict[str, Any] = Field(default_factory=dict)


class IntegrationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    provider_key: str
    display_name: str
    status: str
    consent_granted: bool
    config: dict[str, Any]
    has_credentials: bool = False
    credential_key_version: str | None = None
    credentials_updated_at: datetime | None = None
    last_synced_at: datetime | None
    created_at: datetime


class IntegrationCredentialsUpsertRequest(BaseModel):
    credentials: dict[str, Any] = Field(..., min_length=1)


# --- Analytics ---
class MetricDefinitionOut(BaseModel):
    key: str
    name: str
    formula: str
    returns_treatment: str
    cancellations_treatment: str
    currency: str
    timezone: str


class ProductPerformanceOut(BaseModel):
    item_name: str
    sku: str | None
    units_sold: int
    revenue: float
    stock_quantity: int | None = None


class LowStockItemOut(BaseModel):
    external_id: str
    item_name: str
    sku: str | None
    stock_quantity: int
    reorder_level: int


class DailyTrendOut(BaseModel):
    date: str
    orders_count: int
    net_sales: float


class DataFreshnessOut(BaseModel):
    latest_record_date: date | None
    latest_import_at: datetime | None
    import_jobs_count: int


class DataCoverageOut(BaseModel):
    min_record_date: date | None
    max_record_date: date | None
    total_records: int
    total_rejected_rows_history: int
    quality_warnings: list[str]


class AnalyticsSummaryOut(BaseModel):
    workspace_id: UUID
    currency: str
    timezone: str
    completed_orders_count: int
    cancelled_orders_count: int
    returned_orders_count: int
    pending_orders_count: int
    gross_sales: float
    returns_refunds_amount: float
    cancelled_amount: float
    net_sales: float
    average_order_value: float
    top_products: list[ProductPerformanceOut]
    category_breakdown: dict[str, float]
    low_stock_items: list[LowStockItemOut]
    daily_trends: list[DailyTrendOut]
    data_freshness: DataFreshnessOut
    coverage: DataCoverageOut


# --- Forecasting & Anomaly Detection ---
class ForecastDayOut(BaseModel):
    date: str
    projected_net_sales: float


class AnomalyOut(BaseModel):
    date: str
    net_sales: float
    expected_mean: float
    deviation_note: str


class ReorderSuggestionOut(BaseModel):
    item_name: str
    sku: str | None
    stock_quantity: int
    estimated_days_until_stockout: float


class ForecastSummaryOut(BaseModel):
    workspace_id: UUID
    currency: str
    generated_at: datetime
    lookback_days: int
    forecast: list[ForecastDayOut]
    anomalies: list[AnomalyOut]
    reorder_suggestions: list[ReorderSuggestionOut]
    narrative: str | None = None
    model: str | None = None
    provider: str | None = None


# --- AI Analysis & Reports ---
class ObservedFactOut(BaseModel):
    statement: str
    metric_key: str
    value: float | int | str
    evidence_source: str


class RecommendationOut(BaseModel):
    title: str
    priority: Literal["high", "medium", "low"]
    rationale: str
    suggested_template_key: str | None = None
    requires_human_approval: bool = True


class AIAnalysisRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    use_llm: bool = Field(
        default=False,
        description="When true, uses configured LLMProvider to narrate validated metrics; falls back safely if offline.",
    )
    language: Literal["en", "ur", "roman_ur"] = Field(
        default="en",
        description="Narration language when use_llm=true: 'en', 'ur', or 'roman_ur'.",
    )


class AnalysisReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    title: str
    overview: str
    observed_facts: list[dict[str, Any]]
    assumptions: list[str]
    data_quality_warnings: list[str]
    strengths: list[str]
    risks: list[str]
    bottlenecks: list[str]
    opportunities: list[str]
    recommendations: list[dict[str, Any]]
    metrics_snapshot: dict[str, Any]
    model: str
    provider: str
    created_at: datetime


# --- Tenant-Scoped RAG Documents ---
class TenantDocIngestRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    doc_type: Literal["sop", "policy", "product_guide", "other"] = "sop"
    content: str = Field(..., min_length=10, max_length=100_000)
    allowed_roles: list[Literal["owner", "admin", "member"]] = Field(
        default_factory=lambda: ["owner", "admin", "member"]
    )


class DocumentExtractResponse(BaseModel):
    content: str
    source: str
    char_count: int


class TenantDocOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    title: str
    doc_type: str
    allowed_roles: list[str]
    chunk_count: int
    created_at: datetime


class TenantRagAskRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    top_k: int = Field(default=4, ge=1, le=10)
    min_similarity: float = Field(default=0.1, ge=0.0, le=1.0)
    use_llm: bool = Field(default=False)
    language: Literal["en", "ur", "roman_ur"] = Field(
        default="en",
        description="Reply language when use_llm=true: 'en', 'ur', or 'roman_ur'.",
    )


class TenantRagSourceOut(BaseModel):
    document_id: UUID
    document_title: str
    doc_type: str
    chunk_index: int
    similarity: float
    chunk_text: str


class TenantRagAskResponse(BaseModel):
    workspace_id: UUID
    question: str
    answer: str
    model: str
    provider: str
    sources: list[TenantRagSourceOut]


# --- Automations & Executions ---
class AutomationTemplateOut(BaseModel):
    template_key: str
    name: str
    description: str
    trigger_type: str
    default_condition: dict[str, Any]
    default_action: dict[str, Any]
    requires_approval: bool


class WorkflowDraftRequest(BaseModel):
    template_key: str
    name: str | None = Field(default=None, max_length=150)
    condition_config: dict[str, Any] = Field(default_factory=dict)
    action_config: dict[str, Any] = Field(default_factory=dict)
    max_retries: int = Field(default=2, ge=0, le=5)
    rate_limit_per_hour: int = Field(default=10, ge=1, le=100)


class WorkflowApprovalRequest(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = None


class AutomationWorkflowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    template_key: str
    name: str
    description: str
    trigger_type: str
    condition_config: dict[str, Any]
    action_config: dict[str, Any]
    requires_approval: bool
    approval_status: str
    approved_by_id: UUID | None
    approved_at: datetime | None
    is_enabled: bool
    is_paused: bool
    kill_switch_triggered: bool
    max_retries: int
    rate_limit_per_hour: int
    created_at: datetime


class ExecutionRunRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=3, max_length=120)
    trigger_payload: dict[str, Any] = Field(default_factory=dict)
    simulate_transient_failures: int = Field(
        default=0,
        ge=0,
        le=5,
        description="Optional test helper to simulate transient failures before retry.",
    )


class AutomationExecutionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    workflow_id: UUID
    idempotency_key: str
    status: str
    attempt_count: int
    trigger_payload: dict[str, Any]
    result_payload: dict[str, Any]
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None


# --- Outbound Webhooks (Phase 3.1B) ---
class WebhookIntegrationUpsertRequest(BaseModel):
    endpoint_url: str = Field(..., min_length=8, max_length=2048)
    subscribed_events: list[str] = Field(..., min_length=1)
    consent_granted: bool = True
    display_name: str = Field(
        default="Outbound Webhook Connector", min_length=2, max_length=120
    )
    signing_secret: str | None = Field(
        default=None,
        min_length=16,
        max_length=256,
        description="Required on initial creation; omit on update to preserve existing encrypted secret.",
    )


class WebhookIntegrationOut(BaseModel):
    id: UUID
    workspace_id: UUID
    provider_key: str
    display_name: str
    status: str
    consent_granted: bool
    endpoint_url: str
    subscribed_events: list[str]
    has_signing_secret: bool
    credential_key_version: str | None = None
    credentials_updated_at: datetime | None = None
    last_synced_at: datetime | None = None
    created_at: datetime


class WebhookDeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    integration_id: UUID | None
    workflow_id: UUID | None
    execution_id: UUID | None
    idempotency_key: str
    delivery_id: str
    event_type: str
    status: str
    http_status_code: int | None
    attempt_number: int
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None


# --- Inbound Webhooks (Phase 3.2) ---
class InboundWebhookUpsertRequest(BaseModel):
    allowed_events: list[str] = Field(..., min_length=1)
    consent_granted: bool = True
    replay_window_seconds: int = Field(default=300, ge=30, le=900)
    event_workflow_map: dict[str, UUID] = Field(default_factory=dict)
    display_name: str = Field(
        default="Inbound Webhook Receiver", min_length=2, max_length=120
    )
    signing_secret: str | None = Field(
        default=None,
        min_length=16,
        max_length=256,
        description="Required on initial creation; omit on update to preserve existing encrypted secret.",
    )
    rotate_endpoint_id: bool = False


class InboundWebhookOut(BaseModel):
    id: UUID
    workspace_id: UUID
    provider_key: str
    display_name: str
    status: str
    consent_granted: bool
    endpoint_id: str
    ingest_path: str
    allowed_events: list[str]
    replay_window_seconds: int
    event_workflow_map: dict[str, str]
    has_signing_secret: bool
    credential_key_version: str | None = None
    credentials_updated_at: datetime | None = None
    last_synced_at: datetime | None = None
    created_at: datetime


class InboundWebhookEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    integration_id: UUID | None
    endpoint_id: str
    delivery_id: str
    event_type: str
    idempotency_key: str
    status: str
    payload_sanitized: dict[str, Any]
    payload_sha256: str
    workflow_id: UUID | None
    execution_id: UUID | None
    attempt_count: int
    error_message: str | None
    received_at: datetime
    processed_at: datetime | None


class InboundWebhookIngestResponse(BaseModel):
    accepted: bool = True
    event_id: UUID
    delivery_id: str
    event_type: str
    status: str


# --- WhatsApp Outbound Alerts ---
class WhatsAppIntegrationUpsertRequest(BaseModel):
    phone_number_id: str = Field(..., min_length=3, max_length=60)
    recipient_phone: str = Field(..., min_length=6, max_length=32)
    template_name: str = Field(..., min_length=1, max_length=120)
    template_language: str = Field(default="en_US", max_length=20)
    consent_granted: bool = True
    display_name: str = Field(
        default="WhatsApp Alerts", min_length=2, max_length=120
    )
    access_token: str | None = Field(
        default=None,
        min_length=16,
        max_length=4096,
        description="Meta WhatsApp Cloud API access token. Optional — omit to "
        "keep the integration in mock mode (or preserve an existing token on update).",
    )


class WhatsAppIntegrationOut(BaseModel):
    id: UUID
    workspace_id: UUID
    provider_key: str
    display_name: str
    status: str
    consent_granted: bool
    phone_number_id: str
    recipient_phone: str
    template_name: str
    template_language: str
    has_credentials: bool
    credential_key_version: str | None = None
    credentials_updated_at: datetime | None = None
    created_at: datetime


class WhatsAppMessageLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    workflow_id: UUID | None
    execution_id: UUID | None
    recipient_phone: str
    template_name: str
    status: str
    external_message_id: str | None
    error_message: str | None
    created_at: datetime
