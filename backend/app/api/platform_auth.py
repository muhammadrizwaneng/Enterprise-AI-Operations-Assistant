"""Platform API routes: /api/auth, /api/workspaces, and /api/business-profile."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.platform import (
    AuditLog,
    PlatformAccount,
    Workspace,
    WorkspaceMembership,
)
from app.schemas.auth_workspace import (
    AccountOut,
    AuditLogOut,
    AuthTokenResponse,
    BusinessProfileOut,
    BusinessProfileUpdateRequest,
    DiscoveryRunRequest,
    DiscoveryRunResponse,
    LoginRequest,
    RegisterRequest,
    WorkspaceCreateRequest,
    WorkspaceMemberOut,
    WorkspaceMemberRequest,
    WorkspaceOut,
)
from app.services.auth_service import (
    create_access_token,
    get_current_account,
    hash_password,
    record_audit_event,
    require_workspace_access,
    verify_password,
)
from app.services.onboarding_service import (
    get_or_create_profile,
    recompute_facts_and_unknowns,
    run_business_discovery,
    update_business_profile,
)

router = APIRouter()


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "workspace"
    return f"{base[:60]}-{uuid.uuid4().hex[:6]}"


def _get_workspace_or_404(db: Session, workspace_id: UUID) -> Workspace:
    workspace = db.get(Workspace, workspace_id)
    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace not found",
        )
    return workspace


# --- /api/auth ---
@router.post(
    "/api/auth/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["auth"],
)
def register(
    payload: RegisterRequest,
    db: Session = Depends(get_db),
) -> AuthTokenResponse:
    """Register a new platform user account and return a signed bearer token."""
    email_norm = payload.email.strip().lower()
    if "@" not in email_norm:
        raise HTTPException(status_code=422, detail="Invalid email address")

    existing = db.scalar(
        select(PlatformAccount).where(PlatformAccount.email == email_norm)
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        )

    account = PlatformAccount(
        email=email_norm,
        full_name=payload.full_name.strip(),
        password_hash=hash_password(payload.password),
    )
    db.add(account)
    db.commit()
    db.refresh(account)

    token, expires_at = create_access_token(account.id, account.email)
    return AuthTokenResponse(
        access_token=token,
        expires_at=expires_at,
        account=AccountOut.model_validate(account),
    )


@router.post("/api/auth/login", response_model=AuthTokenResponse, tags=["auth"])
def login(
    payload: LoginRequest,
    db: Session = Depends(get_db),
) -> AuthTokenResponse:
    """Authenticate account credentials and return a bearer token."""
    email_norm = payload.email.strip().lower()
    account = db.scalar(
        select(PlatformAccount).where(PlatformAccount.email == email_norm)
    )
    if account is None or not verify_password(payload.password, account.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )
    if not account.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is disabled",
        )

    token, expires_at = create_access_token(account.id, account.email)
    return AuthTokenResponse(
        access_token=token,
        expires_at=expires_at,
        account=AccountOut.model_validate(account),
    )


@router.get("/api/auth/me", response_model=AccountOut, tags=["auth"])
def me(account: PlatformAccount = Depends(get_current_account)) -> AccountOut:
    """Return the currently authenticated platform account."""
    return AccountOut.model_validate(account)


# --- /api/workspaces ---
@router.post(
    "/api/workspaces",
    response_model=WorkspaceOut,
    status_code=status.HTTP_201_CREATED,
    tags=["workspaces"],
)
def create_workspace(
    payload: WorkspaceCreateRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WorkspaceOut:
    """Create a tenant workspace and grant the creator the 'owner' role."""
    if not payload.data_use_terms_accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Owner must accept data-use terms before creating a workspace.",
        )

    now = datetime.now(timezone.utc)
    workspace = Workspace(
        name=payload.name.strip(),
        slug=_slugify(payload.name),
        industry=payload.industry,
        currency=payload.currency.strip().upper(),
        timezone=payload.timezone.strip(),
        data_use_accepted=True,
        data_use_accepted_at=now,
        created_by_id=account.id,
    )
    db.add(workspace)
    db.flush()

    membership = WorkspaceMembership(
        workspace_id=workspace.id,
        account_id=account.id,
        role="owner",
    )
    db.add(membership)
    get_or_create_profile(db, workspace)

    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="workspace.created",
        resource_type="workspace",
        resource_id=str(workspace.id),
        details={"industry": workspace.industry, "currency": workspace.currency},
    )
    db.commit()
    db.refresh(workspace)

    out = WorkspaceOut.model_validate(workspace)
    out.role = "owner"
    return out


@router.get("/api/workspaces", response_model=list[WorkspaceOut], tags=["workspaces"])
def list_workspaces(
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[WorkspaceOut]:
    """List only workspaces where the authenticated user holds membership."""
    rows = db.execute(
        select(Workspace, WorkspaceMembership.role)
        .join(WorkspaceMembership, WorkspaceMembership.workspace_id == Workspace.id)
        .where(WorkspaceMembership.account_id == account.id)
        .order_by(Workspace.created_at.desc())
    ).all()
    results: list[WorkspaceOut] = []
    for ws, role in rows:
        item = WorkspaceOut.model_validate(ws)
        item.role = role
        results.append(item)
    return results


@router.get(
    "/api/workspaces/{workspace_id}",
    response_model=WorkspaceOut,
    tags=["workspaces"],
)
def get_workspace(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WorkspaceOut:
    """Fetch a workspace after verifying tenant membership."""
    membership = require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    out = WorkspaceOut.model_validate(workspace)
    out.role = membership.role
    return out


@router.post(
    "/api/workspaces/{workspace_id}/members",
    response_model=WorkspaceMemberOut,
    status_code=status.HTTP_201_CREATED,
    tags=["workspaces"],
)
def add_workspace_member(
    workspace_id: UUID,
    payload: WorkspaceMemberRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> WorkspaceMemberOut:
    """Owner or admin adds/updates a member's workspace role."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    _get_workspace_or_404(db, workspace_id)

    target_account = db.scalar(
        select(PlatformAccount).where(
            PlatformAccount.email == payload.email.strip().lower()
        )
    )
    if target_account is None:
        raise HTTPException(status_code=404, detail="Target account not found")

    existing = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.account_id == target_account.id,
        )
    )
    if existing is not None:
        existing.role = payload.role
        membership = existing
    else:
        membership = WorkspaceMembership(
            workspace_id=workspace_id,
            account_id=target_account.id,
            role=payload.role,
        )
        db.add(membership)

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=account,
        action="workspace.member_assigned",
        resource_type="workspace_membership",
        resource_id=str(target_account.id),
        details={"email": target_account.email, "role": payload.role},
    )
    db.commit()
    db.refresh(membership)

    return WorkspaceMemberOut(
        id=membership.id,
        account_id=target_account.id,
        email=target_account.email,
        full_name=target_account.full_name,
        role=membership.role,
        created_at=membership.created_at,
    )


@router.get(
    "/api/workspaces/{workspace_id}/members",
    response_model=list[WorkspaceMemberOut],
    tags=["workspaces"],
)
def list_workspace_members(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[WorkspaceMemberOut]:
    """List workspace members (tenant-isolated)."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    rows = db.execute(
        select(WorkspaceMembership, PlatformAccount)
        .join(PlatformAccount, PlatformAccount.id == WorkspaceMembership.account_id)
        .where(WorkspaceMembership.workspace_id == workspace_id)
    ).all()
    return [
        WorkspaceMemberOut(
            id=m.id,
            account_id=acc.id,
            email=acc.email,
            full_name=acc.full_name,
            role=m.role,
            created_at=m.created_at,
        )
        for m, acc in rows
    ]


@router.get(
    "/api/workspaces/{workspace_id}/audit-logs",
    response_model=list[AuditLogOut],
    tags=["workspaces"],
)
def list_audit_logs(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> list[AuditLogOut]:
    """List immutable audit events for the workspace."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    logs = list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.workspace_id == workspace_id)
            .order_by(AuditLog.created_at.desc())
            .limit(100)
        ).all()
    )
    return [AuditLogOut.model_validate(log) for log in logs]


# --- /api/business-profile ---
@router.get(
    "/api/business-profile/{workspace_id}",
    response_model=BusinessProfileOut,
    tags=["business-profile"],
)
def get_business_profile(
    workspace_id: UUID,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> BusinessProfileOut:
    """Get structured business profile with facts, assumptions, and unknowns."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    profile = get_or_create_profile(db, workspace)
    recompute_facts_and_unknowns(profile)
    db.commit()
    db.refresh(profile)
    return BusinessProfileOut.model_validate(profile)


@router.put(
    "/api/business-profile/{workspace_id}",
    response_model=BusinessProfileOut,
    tags=["business-profile"],
)
def put_business_profile(
    workspace_id: UUID,
    payload: BusinessProfileUpdateRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> BusinessProfileOut:
    """Owner/admin creates or edits structured business profile."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="admin"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    profile = update_business_profile(db, workspace, payload)
    record_audit_event(
        db,
        workspace_id=workspace.id,
        actor=account,
        action="business_profile.updated",
        resource_type="business_profile",
        resource_id=str(profile.id),
        details={"industry": profile.industry},
    )
    db.commit()
    db.refresh(profile)
    return BusinessProfileOut.model_validate(profile)


@router.post(
    "/api/business-profile/{workspace_id}/discover",
    response_model=DiscoveryRunResponse,
    tags=["business-profile"],
)
def discover_business_profile(
    workspace_id: UUID,
    payload: DiscoveryRunRequest,
    account: PlatformAccount = Depends(get_current_account),
    db: Session = Depends(get_db),
) -> DiscoveryRunResponse:
    """Run the Business Discovery Agent to identify gaps, conflicts, and follow-up questions."""
    require_workspace_access(
        db, workspace_id=workspace_id, account=account, min_role="member"
    )
    workspace = _get_workspace_or_404(db, workspace_id)
    result = run_business_discovery(
        db,
        workspace,
        notes=payload.notes,
        use_llm=payload.use_llm,
    )
    db.commit()
    return result
