"""Grounded AI Business Analysis and Report Export service."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.platform import AnalysisReport, PlatformAccount, Workspace
from app.schemas.operations import ForecastSummaryOut
from app.services.analytics_service import compute_workspace_analytics
from app.services.language import apply_language_instruction
from app.services.llm.base import ChatMessage, LLMError, LLMProvider
from app.services.llm.factory import get_llm_provider
from app.services.onboarding_service import get_or_create_profile, recompute_facts_and_unknowns

logger = get_logger(__name__)


def generate_grounded_analysis(
    db: Session,
    *,
    workspace: Workspace,
    account: PlatformAccount,
    title: str | None = None,
    use_llm: bool = False,
    language: str = "en",
    llm_provider: LLMProvider | None = None,
) -> AnalysisReport:
    """
    Generate an evidence-grounded business report.

    Critical rule: observed_facts strictly use deterministic AnalyticsService numbers;
    assumptions and hypotheses are explicitly separated and labelled.
    """
    analytics = compute_workspace_analytics(db, workspace)
    profile = get_or_create_profile(db, workspace)
    recompute_facts_and_unknowns(profile)

    observed_facts: list[dict[str, Any]] = [
        {
            "statement": f"Net sales stand at {analytics.currency} {analytics.net_sales:.2f} across {analytics.completed_orders_count} completed order(s).",
            "metric_key": "net_sales",
            "value": analytics.net_sales,
            "evidence_source": "deterministic_analytics:business_records",
        },
        {
            "statement": f"Gross sales are {analytics.currency} {analytics.gross_sales:.2f}, with returns/refunds of {analytics.currency} {analytics.returns_refunds_amount:.2f} and cancelled orders totaling {analytics.currency} {analytics.cancelled_amount:.2f}.",
            "metric_key": "gross_sales",
            "value": analytics.gross_sales,
            "evidence_source": "deterministic_analytics:business_records",
        },
        {
            "statement": f"Average order value (AOV) is {analytics.currency} {analytics.average_order_value:.2f}.",
            "metric_key": "average_order_value",
            "value": analytics.average_order_value,
            "evidence_source": "deterministic_analytics:business_records",
        },
        {
            "statement": f"Dataset coverage includes {analytics.coverage.total_records} accepted record(s) and {len(analytics.low_stock_items)} item(s) at or below reorder level.",
            "metric_key": "low_stock_items_count",
            "value": len(analytics.low_stock_items),
            "evidence_source": "deterministic_analytics:business_records",
        },
    ]

    assumptions: list[str] = []
    for owner_assump in profile.owner_assumptions:
        assumptions.append(f"[Owner Assumption] {owner_assump}")
    for hyp in profile.ai_hypotheses:
        assumptions.append(hyp if hyp.startswith("[") else f"[AI Hypothesis] {hyp}")
    if analytics.coverage.total_records < 10:
        assumptions.append(
            "[Low-Confidence Warning] Fewer than 10 operational records exist; trends and averages may shift as more data is imported."
        )
    if profile.unknowns:
        assumptions.append(
            f"[Profile Gaps] Unconfirmed profile fields ({', '.join(profile.unknowns[:5])}) are treated as unknown and not assumed."
        )

    strengths: list[str] = []
    risks: list[str] = []
    bottlenecks: list[str] = []
    opportunities: list[str] = []
    recommendations: list[dict[str, Any]] = []

    if analytics.completed_orders_count > 0 and analytics.net_sales > 0:
        strengths.append(
            f"Positive validated net sales of {analytics.currency} {analytics.net_sales:.2f} with top item '{analytics.top_products[0].item_name}'."
            if analytics.top_products
            else f"Positive validated net sales of {analytics.currency} {analytics.net_sales:.2f}."
        )
    if analytics.coverage.total_rejected_rows_history == 0 and analytics.coverage.total_records > 0:
        strengths.append("Imported data passed validation with zero rejected rows.")

    if analytics.returns_refunds_amount > 0:
        risks.append(
            f"Returns/refunds total {analytics.currency} {analytics.returns_refunds_amount:.2f} across {analytics.returned_orders_count} order(s)."
        )
    if analytics.cancelled_orders_count > 0:
        risks.append(
            f"{analytics.cancelled_orders_count} cancelled order(s) worth {analytics.currency} {analytics.cancelled_amount:.2f} represent lost demand."
        )
    if analytics.low_stock_items:
        item_names = ", ".join(i.item_name for i in analytics.low_stock_items[:3])
        bottlenecks.append(
            f"{len(analytics.low_stock_items)} item(s) are at or below reorder threshold: {item_names}."
        )
        recommendations.append(
            {
                "title": "Enable Low-Stock Reorder Alert Workflow",
                "priority": "high",
                "rationale": f"{len(analytics.low_stock_items)} SKU(s) are at/below reorder level based on validated stock counts.",
                "suggested_template_key": "low_stock_alert",
                "requires_human_approval": True,
            }
        )

    if analytics.pending_orders_count > 0:
        bottlenecks.append(
            f"{analytics.pending_orders_count} order(s) remain in 'pending' status."
        )
        recommendations.append(
            {
                "title": "Set Up Pending Order / SLA Reminder",
                "priority": "medium",
                "rationale": f"{analytics.pending_orders_count} pending item(s) need follow-up to prevent cancellations.",
                "suggested_template_key": "deadline_or_sla_reminder",
                "requires_human_approval": True,
            }
        )

    opportunities.append(
        "Schedule a recurring grounded summary report so the owner reviews validated metrics without manual spreadsheet work."
    )
    recommendations.append(
        {
            "title": "Schedule Daily/Weekly Operations Summary",
            "priority": "medium",
            "rationale": "Automates delivery of validated KPIs while keeping human approval over actions.",
            "suggested_template_key": "daily_ops_summary",
            "requires_human_approval": True,
        }
    )

    overview = (
        f"Grounded analysis for {workspace.name} ({workspace.industry}): "
        f"{analytics.completed_orders_count} completed orders generated {analytics.currency} "
        f"{analytics.net_sales:.2f} in net sales (AOV {analytics.currency} {analytics.average_order_value:.2f})."
    )
    model_used = "deterministic"
    provider_used = "platform"
    warnings = list(analytics.coverage.quality_warnings)

    if use_llm:
        provider = llm_provider or get_llm_provider()
        try:
            prompt = (
                "Summarize these VALIDATED business metrics in 2-3 concise sentences. "
                "Do NOT invent any numbers that are not in the JSON below, and clearly note if data is sparse.\n"
                f"Metrics: {json.dumps(analytics.model_dump(), default=str)}"
            )
            system_content = apply_language_instruction(
                "You are an operations analyst. Never invent numbers.", language
            )
            resp = provider.chat(
                [
                    ChatMessage(role="system", content=system_content),
                    ChatMessage(role="user", content=prompt),
                ],
                temperature=0.2,
            )
            if resp.content.strip():
                overview = resp.content.strip()
                model_used = resp.model
                provider_used = resp.provider
        except LLMError as exc:
            logger.warning("LLM analysis narration skipped: %s", exc)
            warnings.append(
                "Local LLM was unavailable for narration; deterministic grounded summary was generated."
            )

    report = AnalysisReport(
        workspace_id=workspace.id,
        title=title or f"{workspace.name} — Grounded Operations Analysis",
        overview=overview,
        observed_facts=observed_facts,
        assumptions=assumptions,
        data_quality_warnings=warnings,
        strengths=strengths or ["Baseline workspace structure and audit controls are active."],
        risks=risks or ["No major financial risk signals detected in current sample."],
        bottlenecks=bottlenecks or ["No stock or pending-order bottlenecks detected yet."],
        opportunities=opportunities,
        recommendations=recommendations,
        metrics_snapshot=analytics.model_dump(mode="json"),
        model=model_used,
        provider=provider_used,
        created_by_id=account.id,
    )
    db.add(report)
    db.flush()
    return report


def export_report_markdown(report: AnalysisReport) -> str:
    """Render a validated AnalysisReport as clean Markdown for export."""
    lines = [
        f"# {report.title}",
        "",
        f"- **Generated at:** {report.created_at.isoformat()}",
        f"- **Model / Provider:** {report.model} ({report.provider})",
        "",
        "## Overview",
        report.overview,
        "",
        "## Observed Facts (Validated Data)",
    ]
    for fact in report.observed_facts:
        lines.append(
            f"- {fact.get('statement')} (`{fact.get('metric_key')}` = `{fact.get('value')}`, source: `{fact.get('evidence_source')}`)"
        )

    lines.extend(["", "## Assumptions & Unconfirmed Areas"])
    for item in report.assumptions or ["None recorded."]:
        lines.append(f"- {item}")

    lines.extend(["", "## Data Quality Warnings"])
    for w in report.data_quality_warnings or ["None."]:
        lines.append(f"- {w}")

    lines.extend(["", "## Strengths"])
    for s in report.strengths:
        lines.append(f"- {s}")

    lines.extend(["", "## Risks & Bottlenecks"])
    for r in report.risks + report.bottlenecks:
        lines.append(f"- {r}")

    lines.extend(["", "## Recommendations"])
    for rec in report.recommendations:
        lines.append(
            f"- **[{str(rec.get('priority', 'medium')).upper()}] {rec.get('title')}**: {rec.get('rationale')} (Template: `{rec.get('suggested_template_key')}`, Approval Required: {rec.get('requires_human_approval')})"
        )

    return "\n".join(lines) + "\n"


def narrate_forecast(
    forecast: ForecastSummaryOut,
    *,
    language: str = "en",
    llm_provider: LLMProvider | None = None,
) -> tuple[str | None, str | None, str | None]:
    """
    Narrate a deterministic ForecastSummaryOut in plain language via the LLM.

    Returns (narrative, model, provider); narrative is None if the LLM is
    unavailable or disabled — the deterministic forecast numbers are always
    valid on their own without narration.
    """
    provider = llm_provider or get_llm_provider()
    prompt = (
        "Explain these VALIDATED sales forecast, anomaly, and reorder figures in 2-4 "
        "concise sentences for a small business owner. Do NOT invent any numbers that "
        "are not in the JSON below.\n"
        f"Forecast data: {json.dumps(forecast.model_dump(mode='json'), default=str)}"
    )
    system_content = apply_language_instruction(
        "You are an operations analyst. Never invent numbers, only explain the figures given.",
        language,
    )
    try:
        resp = provider.chat(
            [
                ChatMessage(role="system", content=system_content),
                ChatMessage(role="user", content=prompt),
            ],
            temperature=0.2,
        )
    except LLMError as exc:
        logger.warning("LLM forecast narration skipped: %s", exc)
        return None, None, None

    narrative = resp.content.strip()
    if not narrative:
        return None, None, None
    return narrative, resp.model, resp.provider
