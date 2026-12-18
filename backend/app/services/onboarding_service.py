"""Universal Business Onboarding and Business Discovery Agent service."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.platform import BusinessProfile, Workspace
from app.schemas.auth_workspace import (
    BusinessProfileUpdateRequest,
    DiscoveryRunResponse,
)
from app.services.llm.base import ChatMessage, LLMError, LLMProvider
from app.services.llm.factory import get_llm_provider

logger = get_logger(__name__)

INDUSTRY_PROCESS_MAP: dict[str, list[str]] = {
    "medical_store": [
        "Product & batch inventory tracking",
        "Expiry date monitoring (non-patient stock only)",
        "Supplier reorder recommendations",
        "Daily sales & margin reconciliation",
    ],
    "ecommerce": [
        "Order & fulfillment tracking",
        "Product performance & conversion monitoring",
        "Returns & refund triage",
        "Low-stock & inventory alerts",
    ],
    "wholesale_retail": [
        "Purchase order & supplier tracking",
        "Stock movement & turnover analysis",
        "Sales trend & reorder planning",
    ],
    "restaurant": [
        "Daily POS sales & ticket size tracking",
        "Menu item performance & margin mix",
        "Ingredient stock & wastage monitoring",
    ],
    "agency": [
        "Client & project milestone tracking",
        "Content/deliverable pipeline management",
        "Deadline reminders & workload summaries",
    ],
    "other": [
        "Core sales/revenue tracking",
        "Operational task & bottleneck monitoring",
        "Documented SOP & policy retrieval",
    ],
}

PHI_KEYWORDS = ("patient", "prescription", "diagnosis", "medical history", "ehr", "emr", "ssn")


def _clean_list(items: list[str] | None) -> list[str]:
    if not items:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        val = str(item).strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            cleaned.append(val)
    return cleaned


def get_or_create_profile(db: Session, workspace: Workspace) -> BusinessProfile:
    """Fetch existing BusinessProfile for workspace or initialize an empty one."""
    profile = db.scalar(
        select(BusinessProfile).where(BusinessProfile.workspace_id == workspace.id)
    )
    if profile is not None:
        return profile

    profile = BusinessProfile(
        workspace_id=workspace.id,
        industry=workspace.industry,
        unknowns=[
            "products_services",
            "sales_channels",
            "data_sources",
            "goals",
            "pain_points",
            "operating_hours",
        ],
    )
    db.add(profile)
    db.flush()
    return profile


def recompute_facts_and_unknowns(profile: BusinessProfile) -> None:
    """
    Reconcile confirmed facts vs unknowns strictly from owner-supplied values.

    Never invents or fabricates missing details.
    """
    confirmed: list[str] = [f"Industry classification: {profile.industry}"]
    unknowns: list[str] = []

    if profile.business_model:
        confirmed.append(f"Business model: {profile.business_model}")
    else:
        unknowns.append("business_model")

    field_labels = [
        ("products_services", "Products/services"),
        ("locations", "Locations"),
        ("sales_channels", "Sales channels"),
        ("customer_types", "Customer types"),
        ("team_roles", "Team roles"),
        ("current_tools", "Current tools"),
        ("data_sources", "Available data sources"),
        ("goals", "Business goals"),
        ("pain_points", "Confirmed pain points"),
        ("constraints", "Operational constraints"),
    ]
    for attr, label in field_labels:
        values = getattr(profile, attr) or []
        if values:
            confirmed.append(f"{label}: {', '.join(values)}")
        else:
            unknowns.append(attr)

    if profile.operating_hours:
        confirmed.append(f"Operating hours: {profile.operating_hours}")
    else:
        unknowns.append("operating_hours")

    profile.confirmed_facts = confirmed
    profile.unknowns = unknowns


def update_business_profile(
    db: Session,
    workspace: Workspace,
    payload: BusinessProfileUpdateRequest,
) -> BusinessProfile:
    """Update structured business profile fields without inventing missing data."""
    profile = get_or_create_profile(db, workspace)

    if payload.industry is not None:
        profile.industry = payload.industry
        workspace.industry = payload.industry
    if payload.business_model is not None:
        profile.business_model = payload.business_model.strip() or None
    if payload.products_services is not None:
        profile.products_services = _clean_list(payload.products_services)
    if payload.locations is not None:
        profile.locations = _clean_list(payload.locations)
    if payload.sales_channels is not None:
        profile.sales_channels = _clean_list(payload.sales_channels)
    if payload.customer_types is not None:
        profile.customer_types = _clean_list(payload.customer_types)
    if payload.team_roles is not None:
        profile.team_roles = _clean_list(payload.team_roles)
    if payload.operating_hours is not None:
        profile.operating_hours = payload.operating_hours.strip() or None
    if payload.current_tools is not None:
        profile.current_tools = _clean_list(payload.current_tools)
    if payload.data_sources is not None:
        profile.data_sources = _clean_list(payload.data_sources)
    if payload.goals is not None:
        profile.goals = _clean_list(payload.goals)
    if payload.pain_points is not None:
        profile.pain_points = _clean_list(payload.pain_points)
    if payload.constraints is not None:
        profile.constraints = _clean_list(payload.constraints)
    if payload.owner_assumptions is not None:
        profile.owner_assumptions = _clean_list(payload.owner_assumptions)
    if payload.report_frequency is not None:
        profile.report_frequency = payload.report_frequency
    if payload.alert_thresholds is not None:
        profile.alert_thresholds = dict(payload.alert_thresholds)

    recompute_facts_and_unknowns(profile)
    db.flush()
    return profile


def run_business_discovery(
    db: Session,
    workspace: Workspace,
    *,
    notes: str | None = None,
    use_llm: bool = False,
    llm_provider: LLMProvider | None = None,
) -> DiscoveryRunResponse:
    """
    Analyze current profile & optional owner notes:
    - Generates targeted follow-up questions for unknowns/conflicts
    - Classifies business processes, stakeholders, and dependencies
    - Separates confirmed facts, owner assumptions, unknowns, and AI hypotheses
    """
    profile = get_or_create_profile(db, workspace)
    recompute_facts_and_unknowns(profile)

    warnings: list[str] = []
    questions: list[str] = []
    hypotheses: list[str] = []

    question_bank = {
        "products_services": "What are your primary products or services and top revenue categories?",
        "sales_channels": "Which sales channels do you operate (e.g., walk-in counter, Shopify, WhatsApp, B2B invoices)?",
        "data_sources": "Where does your operational data currently live (CSV/Excel, POS export, Shopify, accounting)?",
        "goals": "What specific operational or financial outcome would make the next 30 days a success?",
        "pain_points": "Which recurring report, manual reconciliation, or bottleneck costs the most time each week?",
        "operating_hours": "What are your standard operating hours and reporting timezone cutoffs?",
        "current_tools": "Which software tools or spreadsheets does your team use daily?",
        "team_roles": "Who on your team reviews reports vs approves financial/customer actions?",
    }

    for field_name in profile.unknowns:
        if field_name in question_bank:
            questions.append(question_bank[field_name])

    # Detect conflicts & industry-specific guardrails
    channels_lower = " ".join(profile.sales_channels).lower()
    sources_lower = " ".join(profile.data_sources).lower()
    notes_lower = (notes or "").lower()
    combined_text = " ".join(
        [
            notes_lower,
            " ".join(profile.products_services).lower(),
            " ".join(profile.pain_points).lower(),
        ]
    )

    if ("online" in channels_lower or "shopify" in channels_lower) and not any(
        k in sources_lower for k in ("shopify", "woocommerce", "csv", "excel", "order")
    ):
        warnings.append(
            "Online/e-commerce channel listed, but no online order export or connector is recorded in data_sources."
        )
        questions.append(
            "Can you export online orders as CSV/Excel or connect an e-commerce webhook?"
        )

    if profile.industry == "medical_store":
        if any(k in combined_text for k in PHI_KEYWORDS):
            warnings.append(
                "Medical/pharmacy compliance notice: patient-data / PHI features are excluded from the MVP. Keep imports strictly to product/batch/expiry/sales records."
            )
        hypotheses.append(
            "[AI Hypothesis] Batch expiry and low-stock reorder alerts likely offer the fastest operational impact without touching patient data."
        )
    elif profile.industry == "ecommerce":
        hypotheses.append(
            "[AI Hypothesis] Separating returns/cancellations from gross orders and tracking SKU stockouts may reveal margin leakage."
        )
    elif profile.industry == "agency":
        hypotheses.append(
            "[AI Hypothesis] Automating weekly client deliverable/deadline reminders can reduce manual status chasing."
        )
    elif profile.industry == "restaurant":
        hypotheses.append(
            "[AI Hypothesis] Daily menu mix and ingredient stock alerts can help manage high-turn perishables."
        )
    elif profile.industry == "wholesale_retail":
        hypotheses.append(
            "[AI Hypothesis] Tracking supplier lead times and slow-moving SKUs may free working capital."
        )
    else:
        hypotheses.append(
            "[AI Hypothesis] Starting with one clean CSV/Excel sales import and a weekly grounded summary establishes a reliable baseline."
        )

    if use_llm and notes:
        provider = llm_provider or get_llm_provider()
        try:
            prompt = (
                "You are a Business Discovery Analyst. Based ONLY on the confirmed facts and owner notes below, "
                "suggest up to 2 short AI hypotheses (prefixed with '[AI Hypothesis]') and up to 2 clarifying "
                "follow-up questions. Do NOT invent confirmed facts.\n"
                f"Industry: {profile.industry}\n"
                f"Confirmed facts: {json.dumps(profile.confirmed_facts)}\n"
                f"Unknowns: {json.dumps(profile.unknowns)}\n"
                f"Owner notes: {notes}"
            )
            resp = provider.chat(
                [
                    ChatMessage(role="system", content="Respond concisely in plain lines."),
                    ChatMessage(role="user", content=prompt),
                ],
                temperature=0.2,
            )
            for line in resp.content.splitlines():
                line_clean = re.sub(r"^[-*\d.\s]+", "", line).strip()
                if not line_clean:
                    continue
                if line_clean.endswith("?"):
                    if line_clean not in questions:
                        questions.append(line_clean)
                else:
                    tag = (
                        line_clean
                        if line_clean.startswith("[AI Hypothesis]")
                        else f"[AI Hypothesis] {line_clean}"
                    )
                    if tag not in hypotheses:
                        hypotheses.append(tag)
        except LLMError as exc:
            logger.warning("LLM discovery enrichment skipped: %s", exc)
            warnings.append(
                "Local LLM was unavailable during discovery; deterministic rules were used."
            )

    profile.discovery_questions = questions[:8]
    profile.ai_hypotheses = hypotheses[:5]
    db.flush()

    processes = INDUSTRY_PROCESS_MAP.get(profile.industry, INDUSTRY_PROCESS_MAP["other"])
    stakeholders = _clean_list(
        ["Business Owner (approver)"]
        + list(profile.team_roles)
        + [f"Data Source: {src}" for src in profile.data_sources]
    )

    from app.schemas.auth_workspace import BusinessProfileOut

    return DiscoveryRunResponse(
        profile=BusinessProfileOut.model_validate(profile),
        classified_business_type=profile.industry,
        identified_processes=processes,
        stakeholders_and_dependencies=stakeholders,
        conflicts_or_warnings=warnings,
        follow_up_questions=profile.discovery_questions,
    )
