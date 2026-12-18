"""Authentication, signed session tokens, RBAC, tenant isolation, and audit logging."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.platform import (
    AuditLog,
    PlatformAccount,
    Workspace,
    WorkspaceMembership,
)

ROLE_RANK: dict[str, int] = {
    "member": 1,
    "admin": 2,
    "owner": 3,
}

SENSITIVE_KEY_TOKENS = (
    "secret",
    "password",
    "token",
    "api_key",
    "apikey",
    "credential",
    "private_key",
    "auth",
    "bearer",
    "access_key",
)


def sanitize_sensitive_dict(data: Any) -> Any:
    """Recursively redact sensitive keys from dictionaries/lists before storage or logging."""
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            key_lower = str(k).lower()
            if any(tok in key_lower for tok in SENSITIVE_KEY_TOKENS):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = sanitize_sensitive_dict(v)
        return cleaned
    if isinstance(data, list):
        return [sanitize_sensitive_dict(item) for item in data]
    return data


def hash_password(password: str, *, iterations: int = 120_000) -> str:
    """Hash a password with a random 16-byte salt using PBKDF2-HMAC-SHA256."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return (
        f"pbkdf2_sha256${iterations}$"
        f"{base64.urlsafe_b64encode(salt).decode('ascii')}$"
        f"{base64.urlsafe_b64encode(digest).decode('ascii')}"
    )


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash."""
    try:
        scheme, iter_str, salt_b64, digest_b64 = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_b64.encode("ascii"))
    except (ValueError, TypeError):
        return False

    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def create_access_token(
    account_id: UUID,
    email: str,
    *,
    token_version: int = 1,
    settings: Settings | None = None,
) -> tuple[str, datetime]:
    """Create an HMAC-SHA256 signed bearer token with expiration and token version."""
    cfg = settings or get_settings()
    if not cfg.auth_secret_key:
        raise RuntimeError("Authentication secret key is not configured.")
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=max(1, cfg.auth_token_ttl_hours))
    payload = {
        "sub": str(account_id),
        "email": email,
        "ver": int(token_version),
        "jti": secrets.token_hex(16),
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    payload_part = _b64encode(payload_bytes)
    sig = hmac.new(
        cfg.auth_secret_key.encode("utf-8"),
        payload_part.encode("ascii"),
        hashlib.sha256,
    ).digest()
    token = f"{payload_part}.{_b64encode(sig)}"
    return token, expires_at


def decode_access_token(token: str, settings: Settings | None = None) -> dict[str, Any]:
    """Verify signature and expiry of a bearer token and return claims."""
    cfg = settings or get_settings()
    try:
        payload_part, sig_part = token.split(".", 1)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token format",
        ) from exc

    expected_sig = hmac.new(
        cfg.auth_secret_key.encode("utf-8"),
        payload_part.encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        actual_sig = _b64decode(sig_part)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed authentication token signature",
        ) from exc

    if not hmac.compare_digest(actual_sig, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token signature",
        )

    try:
        claims = json.loads(_b64decode(payload_part).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed authentication token payload",
        ) from exc

    if not isinstance(claims, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed authentication token payload",
        )

    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int) or datetime.now(timezone.utc).timestamp() > exp:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired",
        )
    return claims


def get_current_account(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> PlatformAccount:
    """Resolve authenticated PlatformAccount from Bearer Authorization header."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer authorization token",
        )
    token = authorization.split(" ", 1)[1].strip()
    claims = decode_access_token(token)
    try:
        account_id = UUID(str(claims.get("sub", "")))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid subject in token",
        ) from exc

    account = db.get(PlatformAccount, account_id)
    if account is None or not account.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account not found or inactive",
        )
    token_ver = claims.get("ver")
    if isinstance(token_ver, bool) or not isinstance(token_ver, int) or token_ver != account.token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has been revoked",
        )
    return account


def revoke_account_tokens(
    account: PlatformAccount,
    *,
    disable_account: bool = False,
) -> None:
    """Increment token_version to invalidate all active tokens (and optionally disable account)."""
    if disable_account:
        account.is_active = False
    account.token_version = (account.token_version or 1) + 1


def record_audit_event(
    db: Session,
    *,
    workspace_id: UUID | None,
    actor: PlatformAccount | None,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
    actor_email_override: str | None = None,
) -> AuditLog:
    """Persist an append-only audit log entry with sensitive fields sanitized."""
    sanitized_details = sanitize_sensitive_dict(details or {})
    entry = AuditLog(
        workspace_id=workspace_id,
        actor_id=actor.id if actor else None,
        actor_email=actor.email if actor else actor_email_override,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        outcome=outcome,
        details=sanitized_details if isinstance(sanitized_details, dict) else {},
    )
    db.add(entry)
    return entry


def require_workspace_access(
    db: Session,
    *,
    workspace_id: UUID,
    account: PlatformAccount,
    min_role: str = "member",
) -> WorkspaceMembership:
    """Enforce tenant membership and minimum role on a workspace, auditing denials."""
    membership = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.account_id == account.id,
        )
    )
    if membership is None:
        if db.get(Workspace, workspace_id) is not None:
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor=account,
                action="authorization.denied",
                resource_type="workspace",
                resource_id=str(workspace_id),
                outcome="denied",
                details={"reason": "not_a_member", "required_role": min_role},
            )
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace access denied: account is not a member of this tenant",
        )

    if ROLE_RANK.get(membership.role, 0) < ROLE_RANK.get(min_role, 99):
        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor=account,
            action="authorization.denied",
            resource_type="workspace",
            resource_id=str(workspace_id),
            outcome="denied",
            details={
                "reason": "insufficient_role",
                "actor_role": membership.role,
                "required_role": min_role,
            },
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Insufficient workspace permissions (requires '{min_role}')",
        )
    return membership


def _count_workspace_owners(db: Session, workspace_id: UUID) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(WorkspaceMembership)
            .where(
                WorkspaceMembership.workspace_id == workspace_id,
                WorkspaceMembership.role == "owner",
            )
        )
        or 0
    )


def assign_workspace_member_role(
    db: Session,
    *,
    workspace_id: UUID,
    actor: PlatformAccount,
    actor_membership: WorkspaceMembership,
    target_account: PlatformAccount,
    new_role: str,
) -> WorkspaceMembership:
    """
    Assign or update a member's role with strict RBAC privilege-escalation guards:
    - Only an existing owner may assign the 'owner' role.
    - Admins cannot assign 'owner' or modify an existing 'owner'.
    - Cannot demote the last remaining 'owner' of a workspace.
    """
    if new_role not in ROLE_RANK:
        raise HTTPException(status_code=400, detail=f"Invalid role '{new_role}'")

    if new_role == "owner" and actor_membership.role != "owner":
        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor=actor,
            action="workspace.privilege_escalation_blocked",
            resource_type="workspace_membership",
            resource_id=str(target_account.id),
            outcome="denied",
            details={"attempted_role": new_role, "actor_role": actor_membership.role},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an existing workspace owner can assign the 'owner' role.",
        )

    # Serialize membership mutations per workspace under PostgreSQL row locking
    db.scalar(select(Workspace).where(Workspace.id == workspace_id).with_for_update())
    current_actor_membership = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.account_id == actor.id,
        )
    )
    if current_actor_membership is None or current_actor_membership.role not in ("admin", "owner"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient workspace permissions.",
        )
    actor_membership = current_actor_membership

    existing = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.account_id == target_account.id,
        )
    )
    if existing is not None:
        if existing.role == "owner" and actor_membership.role != "owner":
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor=actor,
                action="workspace.privilege_escalation_blocked",
                resource_type="workspace_membership",
                resource_id=str(target_account.id),
                outcome="denied",
                details={"reason": "admin_cannot_modify_owner"},
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only a workspace owner can modify an existing owner's role.",
            )

        if existing.role == "owner" and new_role != "owner":
            if _count_workspace_owners(db, workspace_id) <= 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot demote the last remaining workspace owner.",
                )

        previous_role = existing.role
        existing.role = new_role
        membership = existing
    else:
        previous_role = None
        membership = WorkspaceMembership(
            workspace_id=workspace_id,
            account_id=target_account.id,
            role=new_role,
        )
        db.add(membership)

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=actor,
        action="workspace.member_assigned",
        resource_type="workspace_membership",
        resource_id=str(target_account.id),
        details={
            "target_account_id": str(target_account.id),
            "previous_role": previous_role,
            "role": new_role,
        },
    )
    db.flush()
    return membership


def remove_workspace_member(
    db: Session,
    *,
    workspace_id: UUID,
    actor: PlatformAccount,
    actor_membership: WorkspaceMembership,
    target_account_id: UUID,
) -> None:
    """Remove a member from a workspace while preventing last-owner removal."""
    db.scalar(select(Workspace).where(Workspace.id == workspace_id).with_for_update())
    current_actor_membership = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.account_id == actor.id,
        )
    )
    if current_actor_membership is None or current_actor_membership.role not in ("admin", "owner"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient workspace permissions.",
        )
    actor_membership = current_actor_membership

    membership = db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.account_id == target_account_id,
        )
    )
    if membership is None:
        raise HTTPException(status_code=404, detail="Workspace membership not found")

    if membership.role == "owner":
        if actor_membership.role != "owner":
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor=actor,
                action="workspace.privilege_escalation_blocked",
                resource_type="workspace_membership",
                resource_id=str(target_account_id),
                outcome="denied",
                details={"reason": "admin_cannot_remove_owner"},
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only a workspace owner can remove another owner.",
            )
        if _count_workspace_owners(db, workspace_id) <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot remove the last remaining workspace owner.",
            )

    removed_role = membership.role
    db.delete(membership)
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor=actor,
        action="workspace.member_removed",
        resource_type="workspace_membership",
        resource_id=str(target_account_id),
        details={"target_account_id": str(target_account_id), "removed_role": removed_role},
    )
    db.flush()
