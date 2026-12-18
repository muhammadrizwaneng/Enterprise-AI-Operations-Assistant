"""Pydantic schemas for authentication, workspaces, onboarding, and discovery."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

IndustryType = Literal[
    "medical_store",
    "ecommerce",
    "wholesale_retail",
    "restaurant",
    "agency",
    "other",
]
WorkspaceRole = Literal["owner", "admin", "member"]


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    full_name: str = Field(..., min_length=1, max_length=150)
    password: str = Field(..., min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


class AuthStatusResponse(BaseModel):
    status: str


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    full_name: str
    is_active: bool
    created_at: datetime


class AuthTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    account: AccountOut


class WorkspaceCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=150)
    industry: IndustryType = "other"
    currency: str = Field(default="USD", min_length=3, max_length=10)
    timezone: str = Field(default="UTC", min_length=2, max_length=64)
    data_use_terms_accepted: bool = Field(
        ..., description="Owner must explicitly accept data-use terms."
    )


class WorkspaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    industry: str
    currency: str
    timezone: str
    data_use_accepted: bool
    role: str | None = None
    created_at: datetime


class WorkspaceMemberRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    role: WorkspaceRole = "member"


class WorkspaceMemberRoleUpdateRequest(BaseModel):
    role: WorkspaceRole


class WorkspaceMemberOut(BaseModel):
    id: UUID
    account_id: UUID
    email: str
    full_name: str
    role: str
    created_at: datetime


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID | None
    actor_email: str | None
    action: str
    resource_type: str
    resource_id: str | None
    outcome: str
    details: dict[str, Any]
    created_at: datetime


class BusinessProfileUpdateRequest(BaseModel):
    industry: IndustryType | None = None
    business_model: str | None = Field(default=None, max_length=120)
    products_services: list[str] | None = None
    locations: list[str] | None = None
    sales_channels: list[str] | None = None
    customer_types: list[str] | None = None
    team_roles: list[str] | None = None
    operating_hours: str | None = Field(default=None, max_length=120)
    current_tools: list[str] | None = None
    data_sources: list[str] | None = None
    goals: list[str] | None = None
    pain_points: list[str] | None = None
    constraints: list[str] | None = None
    owner_assumptions: list[str] | None = None
    report_frequency: Literal["daily", "weekly", "monthly"] | None = None
    alert_thresholds: dict[str, Any] | None = None


class BusinessProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    industry: str
    business_model: str | None
    products_services: list[str]
    locations: list[str]
    sales_channels: list[str]
    customer_types: list[str]
    team_roles: list[str]
    operating_hours: str | None
    current_tools: list[str]
    data_sources: list[str]
    goals: list[str]
    pain_points: list[str]
    constraints: list[str]
    confirmed_facts: list[str]
    owner_assumptions: list[str]
    unknowns: list[str]
    ai_hypotheses: list[str]
    discovery_questions: list[str]
    report_frequency: str
    alert_thresholds: dict[str, Any]
    updated_at: datetime


class DiscoveryRunRequest(BaseModel):
    notes: str | None = Field(
        default=None,
        max_length=4000,
        description="Optional free-text description or follow-up answers from the owner.",
    )
    use_llm: bool = Field(
        default=False,
        description="When true, uses configured LLM provider for AI hypotheses; otherwise uses deterministic classification.",
    )


class DiscoveryRunResponse(BaseModel):
    profile: BusinessProfileOut
    classified_business_type: str
    identified_processes: list[str]
    stakeholders_and_dependencies: list[str]
    conflicts_or_warnings: list[str]
    follow_up_questions: list[str]
