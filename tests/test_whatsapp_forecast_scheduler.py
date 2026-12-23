"""Phase 3.3: WhatsApp outbound alerts, forecasting/anomaly detection, and the scheduler."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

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
    IntegrationConnection,
    PlatformAccount,
    WhatsAppMessageLog,
    Workspace,
    WorkspaceMembership,
)

PLATFORM_TABLES = [
    PlatformAccount.__table__,
    Workspace.__table__,
    WorkspaceMembership.__table__,
    BusinessProfile.__table__,
    DataImportJob.__table__,
    BusinessRecord.__table__,
    IntegrationConnection.__table__,
    AutomationWorkflow.__table__,
    AutomationExecution.__table__,
    WhatsAppMessageLog.__table__,
    AuditLog.__table__,
]


@pytest.fixture
def platform_client(monkeypatch):
    """Isolated in-memory SQLite client (same pattern as test_platform_acceptance.py)."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine, tables=PLATFORM_TABLES)
    TestingSession = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )

    monkeypatch.setattr("app.main.init_db", lambda: None)

    def _override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client, TestingSession
    app.dependency_overrides.clear()
    engine.dispose()


def _register(client: TestClient, email: str, name: str = "Owner") -> dict[str, str]:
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
            "industry": "medical_store",
            "currency": "USD",
            "timezone": "UTC",
            "data_use_terms_accepted": True,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


# --- WhatsApp integration config & RBAC ---


def test_whatsapp_integration_rbac_and_mock_mode(platform_client):
    client, _Session = platform_client
    owner_h = _register(client, "wa_owner@example.com")
    member_h = _register(client, "wa_member@example.com")
    ws_id = _create_ws(client, owner_h, "WhatsApp Co")
    assert (
        client.post(
            f"/api/workspaces/{ws_id}/members",
            headers=owner_h,
            json={"email": "wa_member@example.com", "role": "member"},
        ).status_code
        == 201
    )

    # Member cannot configure
    assert (
        client.put(
            f"/api/integrations/{ws_id}/whatsapp",
            headers=member_h,
            json={
                "phone_number_id": "123456",
                "recipient_phone": "+15550001111",
                "template_name": "daily_alert",
            },
        ).status_code
        == 403
    )

    # Owner can configure WITHOUT an access_token -> stays in mock mode
    put_res = client.put(
        f"/api/integrations/{ws_id}/whatsapp",
        headers=owner_h,
        json={
            "phone_number_id": "123456",
            "recipient_phone": "+15550001111",
            "template_name": "daily_alert",
        },
    )
    assert put_res.status_code == 200, put_res.text
    body = put_res.json()
    assert body["status"] == "mock"
    assert body["has_credentials"] is False

    # Providing an access_token moves it to "connected" and is never echoed back
    secret_token = "EAAG_super_secret_meta_access_token_value"
    put_res2 = client.put(
        f"/api/integrations/{ws_id}/whatsapp",
        headers=owner_h,
        json={
            "phone_number_id": "123456",
            "recipient_phone": "+15550001111",
            "template_name": "daily_alert",
            "access_token": secret_token,
        },
    )
    assert put_res2.status_code == 200
    assert put_res2.json()["status"] == "connected"
    assert put_res2.json()["has_credentials"] is True
    assert secret_token not in put_res2.text

    # Member can read, not write
    get_res = client.get(f"/api/integrations/{ws_id}/whatsapp", headers=member_h)
    assert get_res.status_code == 200
    assert secret_token not in get_res.text
    assert (
        client.delete(f"/api/integrations/{ws_id}/whatsapp", headers=member_h).status_code
        == 403
    )
    assert (
        client.delete(f"/api/integrations/{ws_id}/whatsapp", headers=owner_h).status_code
        == 204
    )


def test_whatsapp_low_stock_alert_dispatches_in_mock_mode(platform_client):
    client, Session = platform_client
    owner_h = _register(client, "mock_owner@example.com")
    ws_id = _create_ws(client, owner_h, "Mock Dispatch Co")

    # Configure WhatsApp in mock mode (no access_token)
    assert (
        client.put(
            f"/api/integrations/{ws_id}/whatsapp",
            headers=owner_h,
            json={
                "phone_number_id": "123456",
                "recipient_phone": "+15550001111",
                "template_name": "low_stock_alert",
            },
        ).status_code
        == 200
    )

    wf_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={"template_key": "whatsapp_low_stock_alert", "max_retries": 1},
    )
    assert wf_res.status_code == 200, wf_res.text
    wf_id = wf_res.json()["id"]

    client.post(
        f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
        headers=owner_h,
        json={"decision": "approve"},
    )

    run_res = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "wa-idem-1", "trigger_payload": {}},
    )
    assert run_res.status_code == 200, run_res.text
    assert run_res.json()["status"] == "succeeded"
    assert run_res.json()["result_payload"]["whatsapp_status"] == "mocked"

    messages_res = client.get(f"/api/integrations/{ws_id}/whatsapp/messages", headers=owner_h)
    assert messages_res.status_code == 200
    messages = messages_res.json()
    assert len(messages) == 1
    assert messages[0]["status"] == "mocked"
    assert messages[0]["template_name"] == "low_stock_alert"


def test_whatsapp_dispatch_fails_cleanly_when_not_configured(platform_client):
    client, _Session = platform_client
    owner_h = _register(client, "noconf_owner@example.com")
    ws_id = _create_ws(client, owner_h, "No Config Co")

    wf_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={"template_key": "whatsapp_daily_summary", "max_retries": 0},
    )
    wf_id = wf_res.json()["id"]
    client.post(
        f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
        headers=owner_h,
        json={"decision": "approve"},
    )
    run_res = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "wa-idem-noconf", "trigger_payload": {}},
    )
    assert run_res.status_code == 200
    assert run_res.json()["status"] == "failed"
    assert "not configured" in (run_res.json()["error_message"] or "").lower()


# --- Forecasting & anomaly detection ---


def _insert_business_record(
    db,
    *,
    workspace_id,
    import_job_id,
    external_id: str,
    record_date: date,
    total_amount: str,
    status_value: str = "completed",
    item_name: str = "Widget",
    sku: str | None = "SKU-1",
    quantity: int = 1,
    stock_quantity: int | None = None,
    reorder_level: int | None = None,
) -> None:
    db.add(
        BusinessRecord(
            workspace_id=workspace_id,
            import_job_id=import_job_id,
            external_id=external_id,
            record_type="order",
            record_date=record_date,
            status=status_value,
            item_name=item_name,
            sku=sku,
            quantity=quantity,
            unit_price=total_amount,
            total_amount=total_amount,
            currency="USD",
            stock_quantity=stock_quantity,
            reorder_level=reorder_level,
        )
    )


def test_forecast_endpoint_detects_anomaly_and_reorder_suggestion(platform_client):
    client, Session = platform_client
    owner_h = _register(client, "forecast_owner@example.com")
    ws_id = _create_ws(client, owner_h, "Forecast Co")

    with Session() as db:
        account = db.scalar(select(PlatformAccount).where(PlatformAccount.email == "forecast_owner@example.com"))
        job = DataImportJob(
            workspace_id=uuid.UUID(ws_id),
            filename="seed.csv",
            source_type="csv",
            entity_type="orders",
            created_by_id=account.id,
        )
        db.add(job)
        db.flush()

        today = datetime.now(timezone.utc).date()
        # 10 normal days at ~100 net sales each (completed orders).
        for i in range(10, 0, -1):
            _insert_business_record(
                db,
                workspace_id=uuid.UUID(ws_id),
                import_job_id=job.id,
                external_id=f"ORD-{i}",
                record_date=today - timedelta(days=i),
                total_amount="100.00",
                quantity=5,
                stock_quantity=20,
                reorder_level=10,
            )
        # Most recent day is a huge spike -> should be flagged as an anomaly.
        _insert_business_record(
            db,
            workspace_id=uuid.UUID(ws_id),
            import_job_id=job.id,
            external_id="ORD-SPIKE",
            record_date=today,
            total_amount="900.00",
            quantity=5,
            stock_quantity=5,
            reorder_level=10,
        )
        db.commit()

    res = client.get(f"/api/analytics/{ws_id}/forecast", headers=owner_h)
    assert res.status_code == 200, res.text
    data = res.json()

    assert len(data["forecast"]) == 7
    assert all(f["projected_net_sales"] >= 0 for f in data["forecast"])

    assert len(data["anomalies"]) == 1
    anomaly = data["anomalies"][0]
    assert anomaly["net_sales"] == 900.0
    assert "above" in anomaly["deviation_note"].lower()

    # Low stock (5 <= reorder_level 10) with measurable sales velocity -> reorder suggestion
    assert len(data["reorder_suggestions"]) == 1
    suggestion = data["reorder_suggestions"][0]
    assert suggestion["stock_quantity"] == 5
    assert suggestion["estimated_days_until_stockout"] > 0


# --- Scheduler ---


def test_scheduler_runs_due_workflow_once_and_skips_blocked_ones(platform_client, monkeypatch):
    client, Session = platform_client
    owner_h = _register(client, "sched_owner@example.com")
    ws_id = _create_ws(client, owner_h, "Scheduler Co")

    wf_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={"template_key": "daily_ops_summary", "max_retries": 0},
    )
    wf_id = wf_res.json()["id"]
    client.post(
        f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
        headers=owner_h,
        json={"decision": "approve"},
    )

    # A second workflow that is paused -> scheduler must skip it entirely.
    wf2_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={"template_key": "daily_ops_summary", "max_retries": 0},
    )
    wf2_id = wf2_res.json()["id"]
    client.post(
        f"/api/automation/workflows/{ws_id}/{wf2_id}/approve",
        headers=owner_h,
        json={"decision": "approve"},
    )
    client.post(f"/api/automation/workflows/{ws_id}/{wf2_id}/pause", headers=owner_h)

    from app.services import scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "SessionLocal", Session)

    scheduler_module.run_due_scheduled_workflows()
    scheduler_module.run_due_scheduled_workflows()  # second call must be a no-op (idempotent)

    with Session() as db:
        scheduled_execs = list(
            db.scalars(
                select(AutomationExecution).where(
                    AutomationExecution.workflow_id == uuid.UUID(wf_id),
                    AutomationExecution.idempotency_key.like("schedule:%"),
                )
            ).all()
        )
        assert len(scheduled_execs) == 1
        assert scheduled_execs[0].status == "succeeded"

        paused_execs = list(
            db.scalars(
                select(AutomationExecution).where(
                    AutomationExecution.workflow_id == uuid.UUID(wf2_id)
                )
            ).all()
        )
        assert len(paused_execs) == 0
