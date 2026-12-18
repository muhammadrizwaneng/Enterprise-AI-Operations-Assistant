"""Phase 2.2 PostgreSQL-backed Security Hardening, Trigger & Concurrency Tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.platform import (
    AnalysisReport,
    AuditLog,
    AutomationExecution,
    AutomationWorkflow,
    BusinessProfile,
    BusinessRecord,
    DataImportJob,
    IntegrationConnection,
    PlatformAccount,
    TenantDocument,
    TenantDocumentChunk,
    Workspace,
    WorkspaceMembership,
)
from app.schemas.operations import ExecutionRunRequest, WorkflowDraftRequest
from app.services import automation_service
from app.services.auth_service import (
    _b64encode,
    assign_workspace_member_role,
    create_access_token,
    hash_password,
    record_audit_event,
    remove_workspace_member,
    revoke_account_tokens,
)

PLATFORM_TABLES = [
    PlatformAccount.__table__,
    Workspace.__table__,
    WorkspaceMembership.__table__,
    BusinessProfile.__table__,
    DataImportJob.__table__,
    BusinessRecord.__table__,
    IntegrationConnection.__table__,
    TenantDocument.__table__,
    TenantDocumentChunk.__table__,
    AnalysisReport.__table__,
    AutomationWorkflow.__table__,
    AutomationExecution.__table__,
    AuditLog.__table__,
]

_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[1] / "backend" / "app" / "db" / "migrations"
)


@pytest.fixture
def pg_env(monkeypatch):
    """
    Create an isolated PostgreSQL schema for Phase 2.2 verification,
    apply ORM tables + Phase 2.2 SQL migrations, and tear down cleanly.
    """
    settings = get_settings()
    schema_name = f"phase2_2_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_engine(settings.database_url, future=True)

    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    engine = create_engine(
        settings.database_url,
        future=True,
        pool_size=10,
        max_overflow=10,
    )

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_conn, _conn_record):
        with dbapi_conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema_name}"')

    Base.metadata.create_all(bind=engine, tables=PLATFORM_TABLES)

    # Apply Phase 2.2 migrations twice to verify idempotency on this isolated schema
    mig_002 = (_MIGRATIONS_DIR / "002_platform_accounts_token_version.sql").read_text()
    mig_003 = (_MIGRATIONS_DIR / "003_audit_logs_immutability_trigger.sql").read_text()
    with engine.begin() as conn:
        conn.execute(text(mig_002))
        conn.execute(text(mig_002))
        conn.execute(text(mig_003))
        conn.execute(text(mig_003))

    SessionLocal = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr("app.main.init_db", lambda: None)

    def _override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(app) as client:
            yield client, SessionLocal, engine
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
        with admin_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        admin_engine.dispose()


def _register(client: TestClient, email: str, name: str = "User") -> tuple[str, str, dict[str, str]]:
    res = client.post(
        "/api/auth/register",
        json={"email": email, "full_name": name, "password": "StrongPassword123!"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    token = body["access_token"]
    return body["account"]["id"], token, {"Authorization": f"Bearer {token}"}


def _create_ws(client: TestClient, headers: dict[str, str], name: str) -> str:
    res = client.post(
        "/api/workspaces",
        headers=headers,
        json={
            "name": name,
            "industry": "ecommerce",
            "currency": "USD",
            "timezone": "UTC",
            "data_use_terms_accepted": True,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


# --- Step 2: Token Revocation & Logout ---


def test_token_lifecycle_logout_password_change_disabled_and_expired(pg_env):
    client, SessionLocal, _engine = pg_env
    account_id, token1, headers1 = _register(client, "alice@example.com", "Alice")

    # 1. Valid token works
    me_ok = client.get("/api/auth/me", headers=headers1)
    assert me_ok.status_code == 200
    assert me_ok.json()["email"] == "alice@example.com"

    # 2. Malformed & expired tokens are rejected
    assert (
        client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-token"}).status_code
        == 401
    )
    cfg = get_settings()
    expired_payload = {
        "sub": account_id,
        "email": "alice@example.com",
        "ver": 1,
        "jti": secrets.token_hex(8),
        "iat": int((datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()),
        "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
    }
    p_part = _b64encode(
        json.dumps(expired_payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    sig = hmac.new(cfg.auth_secret_key.encode("utf-8"), p_part.encode("ascii"), hashlib.sha256).digest()
    expired_token = f"{p_part}.{_b64encode(sig)}"
    assert (
        client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired_token}"}).status_code
        == 401
    )

    # 3. Logout invalidates token1
    logout_res = client.post("/api/auth/logout", headers=headers1)
    assert logout_res.status_code == 200
    assert logout_res.json() == {"status": "logged_out"}
    assert client.get("/api/auth/me", headers=headers1).status_code == 401

    # 4. Login issues token2; password change invalidates token2
    login_res = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "StrongPassword123!"},
    )
    assert login_res.status_code == 200
    token2 = login_res.json()["access_token"]
    headers2 = {"Authorization": f"Bearer {token2}"}
    assert client.get("/api/auth/me", headers=headers2).status_code == 200

    pw_res = client.post(
        "/api/auth/change-password",
        headers=headers2,
        json={
            "current_password": "StrongPassword123!",
            "new_password": "EvenStrongerPassword456!",
        },
    )
    assert pw_res.status_code == 200
    assert client.get("/api/auth/me", headers=headers2).status_code == 401

    # Old password fails, new password succeeds
    assert (
        client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "StrongPassword123!"},
        ).status_code
        == 401
    )
    login3 = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "EvenStrongerPassword456!"},
    )
    assert login3.status_code == 200
    token3 = login3.json()["access_token"]
    headers3 = {"Authorization": f"Bearer {token3}"}
    assert client.get("/api/auth/me", headers=headers3).status_code == 200

    # 5. Disabling account blocks both existing tokens and login
    with SessionLocal() as db:
        acct = db.get(PlatformAccount, uuid.UUID(account_id))
        assert acct is not None
        revoke_account_tokens(acct, disable_account=True)
        db.commit()

    assert client.get("/api/auth/me", headers=headers3).status_code == 401
    assert (
        client.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "EvenStrongerPassword456!"},
        ).status_code
        == 403
    )


# --- Step 3: PostgreSQL-Level AuditLog Immutability ---


def test_postgresql_audit_log_immutability_trigger_and_orm_guards(pg_env):
    _client, SessionLocal, engine = pg_env

    # Normal INSERT succeeds
    with SessionLocal() as db:
        entry = record_audit_event(
            db,
            workspace_id=None,
            actor=None,
            actor_email_override="audit@example.com",
            action="test.insert",
            resource_type="platform_account",
            resource_id="123",
        )
        db.commit()
        entry_id = entry.id

    # ORM UPDATE rejected
    with SessionLocal() as db:
        row = db.get(AuditLog, entry_id)
        assert row is not None
        row.action = "tampered.action"
        with pytest.raises(ValueError, match="immutable"):
            db.commit()
        db.rollback()

    # ORM DELETE rejected
    with SessionLocal() as db:
        row = db.get(AuditLog, entry_id)
        assert row is not None
        db.delete(row)
        with pytest.raises(ValueError, match="immutable"):
            db.commit()
        db.rollback()

    # Direct SQL UPDATE rejected by PostgreSQL trigger
    with pytest.raises(DBAPIError, match="append-only"):
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE audit_logs SET action = 'tampered' WHERE id = :id"),
                {"id": entry_id},
            )

    # Direct SQL DELETE rejected by PostgreSQL trigger
    with pytest.raises(DBAPIError, match="append-only"):
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM audit_logs WHERE id = :id"),
                {"id": entry_id},
            )

    # Record remains intact
    with SessionLocal() as db:
        row = db.get(AuditLog, entry_id)
        assert row is not None
        assert row.action == "test.insert"


# --- Step 4: PostgreSQL Concurrency & Race-Condition Tests ---


def test_pg_concurrent_last_owner_protection_and_role_changes(pg_env):
    client, SessionLocal, _engine = pg_env
    owner1_id, _t1, h1 = _register(client, "owner1@example.com", "Owner 1")
    owner2_id, _t2, _h2 = _register(client, "owner2@example.com", "Owner 2")
    ws_id = uuid.UUID(_create_ws(client, h1, "Concurrent Co"))

    # Add owner2 as a second owner
    add_res = client.post(
        f"/api/workspaces/{ws_id}/members",
        headers=h1,
        json={"email": "owner2@example.com", "role": "owner"},
    )
    assert add_res.status_code == 201

    # Concurrently attempt to demote owner1 and remove owner2
    def _demote_owner1() -> int:
        with SessionLocal() as db:
            ws = db.get(Workspace, ws_id)
            actor = db.get(PlatformAccount, uuid.UUID(owner2_id))
            target = db.get(PlatformAccount, uuid.UUID(owner1_id))
            actor_mem = db.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.workspace_id == ws_id,
                    WorkspaceMembership.account_id == actor.id,
                )
            )
            try:
                assign_workspace_member_role(
                    db,
                    workspace_id=ws.id,
                    actor=actor,
                    actor_membership=actor_mem,
                    target_account=target,
                    new_role="member",
                )
                db.commit()
                return 200
            except Exception as exc:
                db.rollback()
                return getattr(exc, "status_code", 500)

    def _remove_owner2() -> int:
        with SessionLocal() as db:
            actor = db.get(PlatformAccount, uuid.UUID(owner1_id))
            actor_mem = db.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.workspace_id == ws_id,
                    WorkspaceMembership.account_id == actor.id,
                )
            )
            try:
                remove_workspace_member(
                    db,
                    workspace_id=ws_id,
                    actor=actor,
                    actor_membership=actor_mem,
                    target_account_id=uuid.UUID(owner2_id),
                )
                db.commit()
                return 204
            except Exception as exc:
                db.rollback()
                return getattr(exc, "status_code", 500)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_demote_owner1)
        f2 = pool.submit(_remove_owner2)
        results = sorted([f1.result(), f2.result()])

    # Exactly one succeeded (200 or 204) and the other was blocked (400 last-owner or 403 post-demotion)
    assert any(code in (400, 403) for code in results)
    assert any(code in (200, 204) for code in results)

    # At least one owner remains in PostgreSQL
    with SessionLocal() as db:
        owners = db.scalars(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == ws_id,
                WorkspaceMembership.role == "owner",
            )
        ).all()
        assert len(owners) == 1


def test_pg_concurrent_automation_idempotency_and_rate_limit(pg_env, monkeypatch):
    client, SessionLocal, _engine = pg_env
    owner_id, _t1, h1 = _register(client, "ops@example.com", "Ops Owner")
    ws_id = uuid.UUID(_create_ws(client, h1, "Automation Co"))

    # Create and approve workflow with rate_limit_per_hour=2
    with SessionLocal() as db:
        ws = db.get(Workspace, ws_id)
        acct = db.get(PlatformAccount, uuid.UUID(owner_id))
        mem = db.scalar(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == ws_id,
                WorkspaceMembership.account_id == acct.id,
            )
        )
        wf = automation_service.draft_workflow_from_template(
            db,
            workspace=ws,
            account=acct,
            payload=WorkflowDraftRequest(
                name="Concurrent Ops",
                template_key="daily_ops_summary",
                rate_limit_per_hour=2,
            ),
        )
        automation_service.approve_or_reject_workflow(
            db,
            workspace=ws,
            workflow=wf,
            account=acct,
            actor_membership=mem,
            decision="approve",
        )
        db.commit()
        wf_id = wf.id

    action_calls = 0

    def _counted_action(db, workspace, workflow, payload):
        nonlocal action_calls
        action_calls += 1
        return {"execution_mode": "internal_controlled", "action": "ops_summary"}

    monkeypatch.setattr(automation_service, "_run_controlled_action", _counted_action)

    # 1. 5 concurrent threads with the SAME idempotency_key -> action runs exactly once
    def _run_same_key(_i: int) -> tuple[str, str]:
        with SessionLocal() as db:
            ws = db.get(Workspace, ws_id)
            wf = db.get(AutomationWorkflow, wf_id)
            acct = db.get(PlatformAccount, uuid.UUID(owner_id))
            ex = automation_service.execute_workflow(
                db,
                workspace=ws,
                workflow=wf,
                account=acct,
                request=ExecutionRunRequest(idempotency_key="same-concurrent-key"),
            )
            db.commit()
            return str(ex.id), ex.status

    with ThreadPoolExecutor(max_workers=5) as pool:
        same_results = list(pool.map(_run_same_key, range(5)))

    assert action_calls == 1
    assert len({eid for eid, _ in same_results}) == 1
    assert all(st == "succeeded" for _, st in same_results)

    # 2. 4 more concurrent threads with DISTINCT idempotency keys (rate_limit_per_hour=2, 1 already used)
    # -> at most 1 more succeeds, 3 are blocked_rate_limited
    def _run_distinct_key(i: int) -> str:
        with SessionLocal() as db:
            ws = db.get(Workspace, ws_id)
            wf = db.get(AutomationWorkflow, wf_id)
            acct = db.get(PlatformAccount, uuid.UUID(owner_id))
            ex = automation_service.execute_workflow(
                db,
                workspace=ws,
                workflow=wf,
                account=acct,
                request=ExecutionRunRequest(idempotency_key=f"distinct-key-{i}"),
            )
            db.commit()
            return ex.status

    with ThreadPoolExecutor(max_workers=4) as pool:
        distinct_statuses = list(pool.map(_run_distinct_key, range(4)))

    assert distinct_statuses.count("succeeded") == 1
    assert distinct_statuses.count("blocked_rate_limited") == 3
    assert action_calls == 2
