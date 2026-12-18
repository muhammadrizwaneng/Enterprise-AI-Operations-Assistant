"""Phase 3.2 PostgreSQL-backed Secure Inbound Webhook Event Ingestion Tests."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import clear_settings_cache, get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.platform import (
    AuditLog,
    AutomationExecution,
    AutomationWorkflow,
    BusinessProfile,
    BusinessRecord,
    DataImportJob,
    InboundWebhookEvent,
    IntegrationConnection,
    PlatformAccount,
    Workspace,
    WorkspaceMembership,
)
from app.services.inbound_webhook_service import MAX_INBOUND_WEBHOOK_BYTES
from app.services.webhook_connector_service import sign_webhook_payload

PHASE3_2_TABLES = [
    PlatformAccount.__table__,
    Workspace.__table__,
    WorkspaceMembership.__table__,
    BusinessProfile.__table__,
    DataImportJob.__table__,
    BusinessRecord.__table__,
    IntegrationConnection.__table__,
    AutomationWorkflow.__table__,
    AutomationExecution.__table__,
    InboundWebhookEvent.__table__,
    AuditLog.__table__,
]

_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[1] / "backend" / "app" / "db" / "migrations"
)


@pytest.fixture
def pg_inbound_env(monkeypatch):
    """Isolated PostgreSQL schema with migrations 004 and 006 applied."""
    settings = get_settings()
    schema_name = f"phase3_2_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_engine(settings.database_url, future=True)

    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    engine = create_engine(settings.database_url, future=True)

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_conn, _conn_record):
        with dbapi_conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema_name}"')

    Base.metadata.create_all(bind=engine, tables=PHASE3_2_TABLES)

    mig_004 = (_MIGRATIONS_DIR / "004_integration_encrypted_credentials.sql").read_text()
    mig_006 = (_MIGRATIONS_DIR / "006_inbound_webhook_events.sql").read_text()
    with engine.begin() as conn:
        conn.execute(text(mig_004))
        conn.execute(text(mig_006))
        conn.execute(text(mig_006))  # idempotency check

    SessionLocal = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr("app.main.init_db", lambda: None)

    test_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", test_key)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY_VERSION", "v1")
    clear_settings_cache()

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
        clear_settings_cache()
        engine.dispose()
        with admin_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        admin_engine.dispose()


def _register(client: TestClient, email: str, name: str = "User") -> dict[str, str]:
    res = client.post(
        "/api/auth/register",
        json={"email": email, "full_name": name, "password": "StrongPassword123!"},
    )
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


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


def _signed_headers(
    secret: str,
    *,
    delivery_id: str,
    event_type: str,
    raw_body: bytes,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = int(timestamp if timestamp is not None else datetime.now(timezone.utc).timestamp())
    sig = sign_webhook_payload(
        secret, timestamp=ts, delivery_id=delivery_id, body_bytes=raw_body
    )
    return {
        "Content-Type": "application/json",
        "X-NovaForge-Event": event_type,
        "X-NovaForge-Delivery-Id": delivery_id,
        "X-NovaForge-Timestamp": str(ts),
        "X-NovaForge-Signature-256": sig,
    }


def test_inbound_config_rbac_vault_and_secret_redaction(pg_inbound_env):
    client, SessionLocal, _engine = pg_inbound_env
    owner_h = _register(client, "in_owner@example.com", "Owner")
    member_h = _register(client, "in_member@example.com", "Member")
    other_h = _register(client, "in_other@example.com", "Other")

    ws_id = _create_ws(client, owner_h, "Inbound Co")
    other_ws_id = _create_ws(client, other_h, "Other Co")

    assert (
        client.post(
            f"/api/workspaces/{ws_id}/members",
            headers=owner_h,
            json={"email": "in_member@example.com", "role": "member"},
        ).status_code
        == 201
    )

    secret = "whsec_inbound_secret_token_123456"

    # Unauthenticated -> 401; member & cross-tenant -> 403
    assert client.get(f"/api/integrations/{ws_id}/inbound-webhooks").status_code == 401
    assert (
        client.put(
            f"/api/integrations/{ws_id}/inbound-webhooks",
            headers=member_h,
            json={
                "allowed_events": ["external.order_created"],
                "consent_granted": True,
                "signing_secret": secret,
            },
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/integrations/{ws_id}/inbound-webhooks",
            headers=other_h,
            json={
                "allowed_events": ["external.order_created"],
                "consent_granted": True,
                "signing_secret": secret,
            },
        ).status_code
        == 403
    )

    # Owner creates inbound webhook config -> opaque endpoint_id, secret encrypted & never returned
    put_res = client.put(
        f"/api/integrations/{ws_id}/inbound-webhooks",
        headers=owner_h,
        json={
            "allowed_events": ["external.order_created", "external.ops_alert"],
            "consent_granted": True,
            "replay_window_seconds": 180,
            "signing_secret": secret,
        },
    )
    assert put_res.status_code == 200, put_res.text
    data = put_res.json()
    assert data["has_signing_secret"] is True
    assert len(data["endpoint_id"]) >= 24
    assert ws_id not in data["endpoint_id"]
    assert secret not in put_res.text
    assert "encrypted_credentials" not in put_res.text

    # Updating without signing_secret preserves encrypted secret and endpoint_id
    put_upd = client.put(
        f"/api/integrations/{ws_id}/inbound-webhooks",
        headers=owner_h,
        json={
            "allowed_events": ["external.order_created"],
            "consent_granted": True,
            "replay_window_seconds": 120,
        },
    )
    assert put_upd.status_code == 200
    assert put_upd.json()["has_signing_secret"] is True
    assert put_upd.json()["endpoint_id"] == data["endpoint_id"]

    # Member can read config (no secrets); cross-tenant gets 403
    get_res = client.get(f"/api/integrations/{ws_id}/inbound-webhooks", headers=member_h)
    assert get_res.status_code == 200
    assert secret not in get_res.text
    assert (
        client.get(
            f"/api/integrations/{ws_id}/inbound-webhooks", headers=other_h
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/integrations/{other_ws_id}/inbound-webhooks", headers=owner_h
        ).status_code
        == 403
    )

    # DB stores encrypted secret (no plaintext); AuditLog has zero secrets
    with SessionLocal() as db:
        conn = db.scalar(
            select(IntegrationConnection).where(
                IntegrationConnection.workspace_id == uuid.UUID(ws_id),
                IntegrationConnection.provider_key == "inbound_webhook",
            )
        )
        assert conn is not None
        assert conn.encrypted_credentials is not None
        assert secret not in conn.encrypted_credentials
        logs = list(
            db.scalars(
                select(AuditLog).where(
                    AuditLog.workspace_id == uuid.UUID(ws_id),
                    AuditLog.action == "integration.inbound_webhook_configured",
                )
            ).all()
        )
        assert len(logs) == 2
        for log in logs:
            assert secret not in str(log.details)

    # Member cannot delete; owner deletes -> 204
    assert (
        client.delete(
            f"/api/integrations/{ws_id}/inbound-webhooks", headers=member_h
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/integrations/{ws_id}/inbound-webhooks", headers=owner_h
        ).status_code
        == 204
    )


def test_inbound_signature_raw_body_replay_content_type_and_size_guards(pg_inbound_env):
    client, SessionLocal, _engine = pg_inbound_env
    owner_h = _register(client, "sig_owner@example.com", "Owner")
    other_h = _register(client, "sig_other@example.com", "Other")
    ws_id = _create_ws(client, owner_h, "Sig Co")
    other_ws_id = _create_ws(client, other_h, "Foreign Co")
    secret = "whsec_raw_body_hmac_secret_987654"

    cfg_res = client.put(
        f"/api/integrations/{ws_id}/inbound-webhooks",
        headers=owner_h,
        json={
            "allowed_events": ["external.order_created"],
            "consent_granted": True,
            "replay_window_seconds": 60,
            "signing_secret": secret,
        },
    )
    endpoint_id = cfg_res.json()["endpoint_id"]
    ingest_url = f"/api/webhooks/inbound/{endpoint_id}"

    # 1. Valid signature with exact raw body -> 202 + secret fields in payload sanitized
    raw_body = (
        f'{{"order_id":"ORD-100","workspace_id":"{other_ws_id}","api_key":"secret-val"}}'
    ).encode("utf-8")
    hdrs = _signed_headers(
        secret,
        delivery_id="deliv-valid-1",
        event_type="external.order_created",
        raw_body=raw_body,
    )
    ok_res = client.post(ingest_url, content=raw_body, headers=hdrs)
    assert ok_res.status_code == 202, ok_res.text
    assert ok_res.json()["status"] == "processed"

    # Verify tenant isolation (never trusted payload workspace_id) & payload sanitization
    with SessionLocal() as db:
        ev = db.scalar(
            select(InboundWebhookEvent).where(
                InboundWebhookEvent.delivery_id == "deliv-valid-1"
            )
        )
        assert ev is not None
        assert str(ev.workspace_id) == ws_id
        assert ev.payload_sanitized["api_key"] == "[REDACTED]"

    # 2. Exact raw-body check: adding whitespace breaks signature -> 401
    mutated_body = raw_body + b" "
    assert (
        client.post(
            ingest_url,
            content=mutated_body,
            headers={
                **hdrs,
                "X-NovaForge-Delivery-Id": "deliv-whitespace-1",
            },
        ).status_code
        == 401
    )

    # 3. Invalid signature -> 401
    assert (
        client.post(
            ingest_url,
            content=raw_body,
            headers={
                **hdrs,
                "X-NovaForge-Delivery-Id": "deliv-bad-sig-1",
                "X-NovaForge-Signature-256": "t=1700000000,v1=0000",
            },
        ).status_code
        == 401
    )

    # 4. Expired timestamp (replay attack) -> 401
    expired_ts = int(datetime.now(timezone.utc).timestamp()) - 120
    expired_hdrs = _signed_headers(
        secret,
        delivery_id="deliv-expired-1",
        event_type="external.order_created",
        raw_body=raw_body,
        timestamp=expired_ts,
    )
    assert client.post(ingest_url, content=raw_body, headers=expired_hdrs).status_code == 401

    # 5. Unknown endpoint_id returns uniform 401 (no endpoint enumeration)
    unknown_res = client.post(
        f"/api/webhooks/inbound/{'x' * 32}",
        content=raw_body,
        headers=hdrs,
    )
    assert unknown_res.status_code == 401
    assert unknown_res.json()["detail"] == "Invalid webhook signature or endpoint."

    # 6. Unsupported Content-Type -> 415
    assert (
        client.post(
            ingest_url,
            content=raw_body,
            headers={**hdrs, "Content-Type": "text/plain"},
        ).status_code
        == 415
    )

    # 7. Oversized payload (> 64 KB) -> 413
    oversized = b'{"blob":"' + (b"A" * MAX_INBOUND_WEBHOOK_BYTES) + b'"}'
    assert (
        client.post(
            ingest_url,
            content=oversized,
            headers=_signed_headers(
                secret,
                delivery_id="deliv-big-1",
                event_type="external.order_created",
                raw_body=oversized,
            ),
        ).status_code
        == 413
    )

    # 8. Invalid JSON with valid signature -> 400
    bad_json = b"{not-valid-json"
    assert (
        client.post(
            ingest_url,
            content=bad_json,
            headers=_signed_headers(
                secret,
                delivery_id="deliv-badjson-1",
                event_type="external.order_created",
                raw_body=bad_json,
            ),
        ).status_code
        == 400
    )

    # 9. Unsupported event type -> 400
    assert (
        client.post(
            ingest_url,
            content=raw_body,
            headers=_signed_headers(
                secret,
                delivery_id="deliv-badevent-1",
                event_type="external.evil_event",
                raw_body=raw_body,
            ),
        ).status_code
        == 400
    )

    # 10. Duplicate delivery_id -> 409 Conflict
    assert client.post(ingest_url, content=raw_body, headers=hdrs).status_code == 409


def test_inbound_concurrent_duplicate_deliveries_prevented(pg_inbound_env):
    client, SessionLocal, _engine = pg_inbound_env
    owner_h = _register(client, "conc_owner@example.com", "Owner")
    ws_id = _create_ws(client, owner_h, "Concurrent Co")
    secret = "whsec_concurrent_secret_123456"

    cfg_res = client.put(
        f"/api/integrations/{ws_id}/inbound-webhooks",
        headers=owner_h,
        json={
            "allowed_events": ["external.order_created"],
            "consent_granted": True,
            "signing_secret": secret,
        },
    )
    endpoint_id = cfg_res.json()["endpoint_id"]
    raw_body = b'{"order_id":"ORD-RACE-1"}'
    hdrs = _signed_headers(
        secret,
        delivery_id="deliv-race-1",
        event_type="external.order_created",
        raw_body=raw_body,
    )

    def _send_once():
        return client.post(
            f"/api/webhooks/inbound/{endpoint_id}", content=raw_body, headers=hdrs
        ).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(lambda _: _send_once(), range(4)))

    assert codes.count(202) == 1
    assert codes.count(409) == 3

    with SessionLocal() as db:
        rows = list(
            db.scalars(
                select(InboundWebhookEvent).where(
                    InboundWebhookEvent.workspace_id == uuid.UUID(ws_id),
                    InboundWebhookEvent.delivery_id == "deliv-race-1",
                )
            ).all()
        )
        assert len(rows) == 1


def test_inbound_workflow_approval_kill_switch_and_safe_retry(pg_inbound_env):
    client, _SessionLocal, _engine = pg_inbound_env
    owner_h = _register(client, "wf_in_owner@example.com", "Owner")
    member_h = _register(client, "wf_in_member@example.com", "Member")
    ws_id = _create_ws(client, owner_h, "Workflow Inbound Co")

    assert (
        client.post(
            f"/api/workspaces/{ws_id}/members",
            headers=owner_h,
            json={"email": "wf_in_member@example.com", "role": "member"},
        ).status_code
        == 201
    )

    # Draft workflow (unapproved)
    wf_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={"template_key": "daily_ops_summary", "name": "Ops Summary on Alert"},
    )
    assert wf_res.status_code == 200
    wf_id = wf_res.json()["id"]

    secret = "whsec_workflow_mapping_secret_123"
    cfg_res = client.put(
        f"/api/integrations/{ws_id}/inbound-webhooks",
        headers=owner_h,
        json={
            "allowed_events": ["external.ops_alert"],
            "consent_granted": True,
            "event_workflow_map": {"external.ops_alert": wf_id},
            "signing_secret": secret,
        },
    )
    assert cfg_res.status_code == 200
    endpoint_id = cfg_res.json()["endpoint_id"]

    raw_body = b'{"alert":"high_latency"}'
    hdrs = _signed_headers(
        secret,
        delivery_id="deliv-wf-1",
        event_type="external.ops_alert",
        raw_body=raw_body,
    )

    # Unapproved workflow: event is durably persisted as 'failed', execution blocked
    res1 = client.post(f"/api/webhooks/inbound/{endpoint_id}", content=raw_body, headers=hdrs)
    assert res1.status_code == 202
    assert res1.json()["status"] == "failed"
    event_id = res1.json()["event_id"]

    # Member cannot retry -> 403
    assert (
        client.post(
            f"/api/integrations/{ws_id}/inbound-webhooks/events/{event_id}/retry",
            headers=member_h,
        ).status_code
        == 403
    )

    # Approve workflow, then admin retries -> succeeds with attempt_count=2
    assert (
        client.post(
            f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
            headers=owner_h,
            json={"decision": "approve"},
        ).status_code
        == 200
    )
    retry_res = client.post(
        f"/api/integrations/{ws_id}/inbound-webhooks/events/{event_id}/retry",
        headers=owner_h,
    )
    assert retry_res.status_code == 200, retry_res.text
    assert retry_res.json()["status"] == "processed"
    assert retry_res.json()["attempt_count"] == 2

    # Retrying an already-processed event -> 409 Conflict
    assert (
        client.post(
            f"/api/integrations/{ws_id}/inbound-webhooks/events/{event_id}/retry",
            headers=owner_h,
        ).status_code
        == 409
    )

    # Kill-switch blocks subsequent inbound-triggered workflow execution
    assert (
        client.post(
            f"/api/automation/workflows/{ws_id}/{wf_id}/pause?kill_switch=true",
            headers=owner_h,
        ).status_code
        == 200
    )
    hdrs2 = _signed_headers(
        secret,
        delivery_id="deliv-wf-2",
        event_type="external.ops_alert",
        raw_body=raw_body,
    )
    res2 = client.post(f"/api/webhooks/inbound/{endpoint_id}", content=raw_body, headers=hdrs2)
    assert res2.status_code == 202
    assert res2.json()["status"] == "failed"

    # Member can list events; zero secrets exposed
    ev_list = client.get(
        f"/api/integrations/{ws_id}/inbound-webhooks/events", headers=member_h
    )
    assert ev_list.status_code == 200
    assert len(ev_list.json()) == 2
    assert secret not in ev_list.text
