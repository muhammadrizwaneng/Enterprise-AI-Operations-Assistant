"""End-to-end acceptance tests mapped to Blueprint Section 13."""

from __future__ import annotations

import io
import zipfile
from xml.sax.saxutils import escape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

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


@pytest.fixture
def platform_client(monkeypatch):
    """Isolated in-memory SQLite client for multi-tenant acceptance tests."""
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
        yield client
    app.dependency_overrides.clear()
    engine.dispose()


def _register_and_create_workspace(
    client: TestClient,
    *,
    email: str,
    full_name: str,
    ws_name: str,
    industry: str = "ecommerce",
    currency: str = "USD",
) -> tuple[dict[str, str], str]:
    reg = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "full_name": full_name,
            "password": "SecurePassword123",
        },
    )
    assert reg.status_code == 201, reg.text
    token = reg.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    ws = client.post(
        "/api/workspaces",
        headers=headers,
        json={
            "name": ws_name,
            "industry": industry,
            "currency": currency,
            "timezone": "UTC",
            "data_use_terms_accepted": True,
        },
    )
    assert ws.status_code == 201, ws.text
    return headers, ws.json()["id"]


def _build_minimal_xlsx(rows: list[list[str]]) -> bytes:
    """Create a valid minimal .xlsx archive in memory for upload testing."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets>'
            "</workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        row_xml = []
        for idx, row in enumerate(rows, start=1):
            cells = "".join(
                f'<c t="inlineStr"><is><t>{escape(str(val))}</t></is></c>'
                for val in row
            )
            row_xml.append(f'<row r="{idx}">{cells}</row>')
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(row_xml)}</sheetData>"
            "</worksheet>",
        )
    return buf.getvalue()


def test_platform_ui_and_templates_available(platform_client: TestClient):
    ui_res = platform_client.get("/platform")
    assert ui_res.status_code == 200
    assert "Universal AI Business Operations Platform" in ui_res.text

    tpl_res = platform_client.get("/api/automation/templates")
    assert tpl_res.status_code == 200
    keys = {t["template_key"] for t in tpl_res.json()}
    assert {"daily_ops_summary", "low_stock_alert", "refund_review_action"}.issubset(keys)


def test_integrations_consent_and_secret_stripping(platform_client: TestClient):
    headers, ws_id = _register_and_create_workspace(
        platform_client,
        email="integ@example.com",
        full_name="Integ Owner",
        ws_name="Integ Store",
    )
    # Consent=False must be rejected
    denied = platform_client.post(
        f"/api/integrations/{ws_id}",
        headers=headers,
        json={
            "provider_key": "shopify_mock",
            "display_name": "Shopify Store",
            "status": "mock",
            "consent_granted": False,
        },
    )
    assert denied.status_code == 400

    # Consent=True succeeds and strips secret-like keys from config
    ok = platform_client.post(
        f"/api/integrations/{ws_id}",
        headers=headers,
        json={
            "provider_key": "shopify_mock",
            "display_name": "Shopify Store",
            "status": "mock",
            "consent_granted": True,
            "config": {"shop_domain": "demo.myshopify.com", "api_key": "should-not-persist"},
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["config"] == {
        "shop_domain": "demo.myshopify.com",
        "api_key": "[REDACTED]",
    }

    defs = platform_client.get(f"/api/analytics/{ws_id}/definitions", headers=headers)
    assert defs.status_code == 200
    assert {d["key"] for d in defs.json()} >= {"gross_sales", "net_sales", "average_order_value"}


def test_onboarding_does_not_invent_unknowns(platform_client: TestClient):
    headers, ws_id = _register_and_create_workspace(
        platform_client,
        email="medowner@example.com",
        full_name="Ayesha Khan",
        ws_name="CarePlus Pharmacy",
        industry="medical_store",
    )

    # Update only products_services and sales_channels; leave operating_hours and data_sources empty
    upd = platform_client.put(
        f"/api/business-profile/{ws_id}",
        headers=headers,
        json={
            "products_services": ["OTC Medicines", "Supplements"],
            "sales_channels": ["Walk-in Counter"],
            "owner_assumptions": ["Evening rush accounts for 60% of sales"],
        },
    )
    assert upd.status_code == 200, upd.text
    profile = upd.json()
    assert "operating_hours" in profile["unknowns"]
    assert "data_sources" in profile["unknowns"]
    assert any("OTC Medicines" in fact for fact in profile["confirmed_facts"])
    assert profile["owner_assumptions"] == ["Evening rush accounts for 60% of sales"]

    # Discovery should flag medical PHI guard when patient data is mentioned
    disc = platform_client.post(
        f"/api/business-profile/{ws_id}/discover",
        headers=headers,
        json={"notes": "We also store patient prescription history", "use_llm": False},
    )
    assert disc.status_code == 200, disc.text
    body = disc.json()
    assert any("patient-data" in w.lower() for w in body["conflicts_or_warnings"])
    assert len(body["follow_up_questions"]) >= 1


def test_tenant_security_isolation(platform_client: TestClient):
    headers_a, ws_a = _register_and_create_workspace(
        platform_client,
        email="owner_a@example.com",
        full_name="Owner A",
        ws_name="Tenant Alpha",
    )
    headers_b, ws_b = _register_and_create_workspace(
        platform_client,
        email="owner_b@example.com",
        full_name="Owner B",
        ws_name="Tenant Beta",
    )

    # Workspace A cannot read or modify Workspace B
    assert platform_client.get(f"/api/workspaces/{ws_b}", headers=headers_a).status_code == 403
    assert (
        platform_client.get(f"/api/business-profile/{ws_b}", headers=headers_a).status_code
        == 403
    )
    assert (
        platform_client.put(
            f"/api/business-profile/{ws_b}",
            headers=headers_a,
            json={"goals": ["Tamper"]},
        ).status_code
        == 403
    )
    assert (
        platform_client.get(f"/api/analytics/{ws_b}/summary", headers=headers_a).status_code
        == 403
    )
    assert (
        platform_client.post(
            f"/api/documents/{ws_b}/ask",
            headers=headers_a,
            json={"question": "refund"},
        ).status_code
        == 403
    )
    # List workspaces returns only own tenant
    ws_list_a = platform_client.get("/api/workspaces", headers=headers_a).json()
    assert [w["id"] for w in ws_list_a] == [ws_a]
    ws_list_b = platform_client.get("/api/workspaces", headers=headers_b).json()
    assert [w["id"] for w in ws_list_b] == [ws_b]


def test_import_validation_duplicates_dates_currency_and_xlsx(platform_client: TestClient):
    headers, ws_id = _register_and_create_workspace(
        platform_client,
        email="importer@example.com",
        full_name="Tariq Ali",
        ws_name="Tariq Store",
        industry="medical_store",
    )

    csv_content = (
        "order_id,order_date,status,category,product_name,sku,qty,unit_price,total_amount,stock_quantity,reorder_level,patient_name\n"
        "ORD-1,2026-12-01,completed,OTC,Vitamin C,SKU-1,2,$10.00,$20.00,5,10,John Doe\n"
        "ORD-2,12/02/2026,paid,OTC,Zinc Tabs,SKU-2,1,15.00,\"$1,000.00\",25,10,Jane Doe\n"
        "ORD-1,2026-12-03,completed,OTC,Dup Order,SKU-1,1,10.00,10.00,5,10,Anon\n"
        ",2026-12-04,completed,OTC,Missing ID,SKU-3,1,5.00,5.00,5,10,Anon\n"
        "ORD-BAD-DATE,not-a-date,completed,OTC,Bad Date,SKU-4,1,5.00,5.00,5,10,Anon\n"
        "ORD-BAD-AMT,04-12-2026,completed,OTC,Bad Amt,SKU-5,1,abc,xyz,5,10,Anon\n"
    ).encode("utf-8")

    # Preview detects PHI column
    prev = platform_client.post(
        f"/api/data-import/{ws_id}/preview",
        headers=headers,
        files={"file": ("sales.csv", csv_content, "text/csv")},
    )
    assert prev.status_code == 200, prev.text
    assert prev.json()["phi_detected"] is True

    # Commit accepts 2 valid rows and explains all 4 rejected rows
    commit = platform_client.post(
        f"/api/data-import/{ws_id}/commit",
        headers=headers,
        files={"file": ("sales.csv", csv_content, "text/csv")},
    )
    assert commit.status_code == 200, commit.text
    body = commit.json()
    assert body["job"]["accepted_rows"] == 2
    assert body["job"]["rejected_rows"] == 4
    assert body["job"]["duplicate_rows"] == 1
    reasons = [r["reason"] for r in body["rejected_rows_detail"]]
    assert any("Duplicate" in r for r in reasons)
    assert any("Missing external_id" in r for r in reasons)
    assert any("Unrecognized date" in r for r in reasons)
    assert any("Invalid" in r for r in reasons)

    # Also verify XLSX upload works end-to-end
    xlsx_bytes = _build_minimal_xlsx(
        [
            ["order_id", "order_date", "status", "product_name", "qty", "total_amount"],
            ["XLS-100", "2026-12-05", "completed", "Excel Item", "3", "PKR 300.00"],
        ]
    )
    xlsx_res = platform_client.post(
        f"/api/data-import/{ws_id}/commit",
        headers=headers,
        files={"file": ("batch.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert xlsx_res.status_code == 200, xlsx_res.text
    assert xlsx_res.json()["job"]["accepted_rows"] == 1


def test_deterministic_metrics_and_grounded_ai_report(platform_client: TestClient):
    headers, ws_id = _register_and_create_workspace(
        platform_client,
        email="metrics@example.com",
        full_name="Sara Ahmed",
        ws_name="Nova Shop",
        industry="ecommerce",
        currency="USD",
    )

    csv_data = (
        "external_id,record_date,status,category,item_name,sku,quantity,unit_price,total_amount,stock_quantity,reorder_level\n"
        "O1,2026-12-01,completed,Audio,Headphones,SKU-HP,1,100.00,100.00,3,5\n"
        "O2,2026-12-02,completed,Audio,Earbuds,SKU-EB,2,50.00,100.00,20,5\n"
        "O3,2026-12-03,returned,Audio,Earbuds,SKU-EB,1,50.00,50.00,20,5\n"
        "O4,2026-12-04,cancelled,Cables,USB Cable,SKU-CB,1,25.00,25.00,15,5\n"
    ).encode("utf-8")

    imp = platform_client.post(
        f"/api/data-import/{ws_id}/commit",
        headers=headers,
        files={"file": ("orders.csv", csv_data, "text/csv")},
    )
    assert imp.status_code == 200
    assert imp.json()["job"]["accepted_rows"] == 4

    summary = platform_client.get(
        f"/api/analytics/{ws_id}/summary", headers=headers
    ).json()
    # Gross = 100 + 100 + 50 (returned before deduction) = 250.00; cancelled (25) excluded
    assert summary["gross_sales"] == pytest.approx(250.0)
    assert summary["returns_refunds_amount"] == pytest.approx(50.0)
    assert summary["cancelled_amount"] == pytest.approx(25.0)
    assert summary["net_sales"] == pytest.approx(200.0)
    assert summary["completed_orders_count"] == 2
    assert summary["average_order_value"] == pytest.approx(100.0)
    assert len(summary["low_stock_items"]) == 1
    assert summary["low_stock_items"][0]["sku"] == "SKU-HP"

    # Grounded AI Report traces numeric claims to deterministic metrics and labels assumptions
    rep_res = platform_client.post(
        f"/api/ai/analysis/{ws_id}",
        headers=headers,
        json={"use_llm": False},
    )
    assert rep_res.status_code == 200, rep_res.text
    report = rep_res.json()
    facts_by_key = {f["metric_key"]: f for f in report["observed_facts"]}
    assert facts_by_key["net_sales"]["value"] == pytest.approx(200.0)
    assert facts_by_key["average_order_value"]["value"] == pytest.approx(100.0)
    assert any("Low-Confidence" in a or "unknown" in a.lower() for a in report["assumptions"])

    # Export Markdown
    exp = platform_client.get(
        f"/api/reports/{ws_id}/{report['id']}/export?format=markdown",
        headers=headers,
    )
    assert exp.status_code == 200
    assert "Observed Facts (Validated Data)" in exp.text
    assert "200.00" in exp.text


def test_tenant_rag_isolation_and_role_filtering(platform_client: TestClient):
    headers_a, ws_a = _register_and_create_workspace(
        platform_client,
        email="rag_a@example.com",
        full_name="Owner A",
        ws_name="Workspace A",
    )
    headers_b, ws_b = _register_and_create_workspace(
        platform_client,
        email="rag_b@example.com",
        full_name="Owner B",
        ws_name="Workspace B",
    )

    # Add a second user as 'member' in Workspace A
    mem_reg = platform_client.post(
        "/api/auth/register",
        json={
            "email": "member_a@example.com",
            "full_name": "Member A",
            "password": "SecurePassword123",
        },
    )
    member_headers = {"Authorization": f"Bearer {mem_reg.json()['access_token']}"}
    assert (
        platform_client.post(
            f"/api/workspaces/{ws_a}/members",
            headers=headers_a,
            json={"email": "member_a@example.com", "role": "member"},
        ).status_code
        == 201
    )

    # Ingest public SOP and owner-only doc in Workspace A, plus secret doc in Workspace B
    assert (
        platform_client.post(
            f"/api/documents/{ws_a}/ingest",
            headers=headers_a,
            json={
                "title": "Alpha Return SOP",
                "doc_type": "sop",
                "content": "Alpha customers may return unopened items within 14 days for store credit.",
                "allowed_roles": ["owner", "admin", "member"],
            },
        ).status_code
        == 200
    )
    assert (
        platform_client.post(
            f"/api/documents/{ws_a}/ingest",
            headers=headers_a,
            json={
                "title": "Owner Payroll Vault",
                "doc_type": "policy",
                "content": "Confidential executive bonus budget is 15 percent of annual net profit.",
                "allowed_roles": ["owner"],
            },
        ).status_code
        == 200
    )
    assert (
        platform_client.post(
            f"/api/documents/{ws_b}/ingest",
            headers=headers_b,
            json={
                "title": "Beta Secret Formula",
                "doc_type": "sop",
                "content": "Beta proprietary supplier discount code is BETA-99-SECRET.",
                "allowed_roles": ["owner", "admin", "member"],
            },
        ).status_code
        == 200
    )

    # Workspace A member sees Return SOP, gets citation, CANNOT retrieve Owner Payroll or Tenant B secret
    rag_res = platform_client.post(
        f"/api/documents/{ws_a}/ask",
        headers=member_headers,
        json={"question": "How many days for Alpha customer return?", "use_llm": False},
    )
    assert rag_res.status_code == 200
    rag_body = rag_res.json()
    assert rag_body["sources"][0]["document_title"] == "Alpha Return SOP"
    assert "14 days" in rag_body["answer"]

    payroll_res = platform_client.post(
        f"/api/documents/{ws_a}/ask",
        headers=member_headers,
        json={"question": "executive bonus budget", "use_llm": False},
    ).json()
    assert all(s["document_title"] != "Owner Payroll Vault" for s in payroll_res["sources"])

    cross_res = platform_client.post(
        f"/api/documents/{ws_a}/ask",
        headers=headers_a,
        json={"question": "BETA-99-SECRET supplier discount", "use_llm": False},
    ).json()
    assert all(s["document_title"] != "Beta Secret Formula" for s in cross_res["sources"])


def test_automation_approval_idempotency_retries_and_kill_switch(platform_client: TestClient):
    headers, ws_id = _register_and_create_workspace(
        platform_client,
        email="auto@example.com",
        full_name="Ops Owner",
        ws_name="Auto Ops",
    )

    # Load synthetic data so workflow has valid low-stock items
    assert (
        platform_client.post(f"/api/data-import/{ws_id}/synthetic", headers=headers).status_code
        == 200
    )

    # Draft controlled workflow
    draft = platform_client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=headers,
        json={"template_key": "low_stock_alert"},
    )
    assert draft.status_code == 200, draft.text
    wf_id = draft.json()["id"]
    assert draft.json()["approval_status"] == "pending_approval"

    # 1) Unapproved action MUST NOT run
    blocked = platform_client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=headers,
        json={"idempotency_key": "run-unapproved-1"},
    )
    assert blocked.status_code == 200
    assert blocked.json()["status"] == "blocked_unapproved"

    # 2) Approve workflow
    approved = platform_client.post(
        f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
        headers=headers,
        json={"decision": "approve", "note": "Verified threshold"},
    )
    assert approved.status_code == 200
    assert approved.json()["approval_status"] == "approved"
    assert approved.json()["is_enabled"] is True

    # 3) Run with transient failure -> retries succeed, same idempotency_key does NOT duplicate
    exec1 = platform_client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=headers,
        json={"idempotency_key": "idem-key-100", "simulate_transient_failures": 1},
    )
    assert exec1.status_code == 200
    assert exec1.json()["status"] == "succeeded"
    assert exec1.json()["attempt_count"] == 2
    exec1_id = exec1.json()["id"]

    exec_dup = platform_client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=headers,
        json={"idempotency_key": "idem-key-100"},
    )
    assert exec_dup.status_code == 200
    assert exec_dup.json()["id"] == exec1_id

    # 4) Exceeding max_retries logs failure cleanly
    exec_fail = platform_client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=headers,
        json={"idempotency_key": "idem-fail-1", "simulate_transient_failures": 5},
    )
    assert exec_fail.status_code == 200
    assert exec_fail.json()["status"] == "failed"
    assert "Simulated transient connector failure" in exec_fail.json()["error_message"]

    # 5) Owner triggers kill switch / pause -> subsequent executions blocked
    paused = platform_client.post(
        f"/api/automation/workflows/{ws_id}/{wf_id}/pause?kill_switch=true",
        headers=headers,
    )
    assert paused.status_code == 200
    assert paused.json()["is_paused"] is True
    assert paused.json()["kill_switch_triggered"] is True

    blocked_paused = platform_client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=headers,
        json={"idempotency_key": "idem-after-pause"},
    )
    assert blocked_paused.status_code == 200
    assert blocked_paused.json()["status"] == "blocked_paused"

    # Audit trail records approval, executions, failure, and kill switch
    audits = platform_client.get(
        f"/api/workspaces/{ws_id}/audit-logs", headers=headers
    ).json()
    actions = {a["action"] for a in audits}
    assert "workflow.approved" in actions
    assert "workflow.kill_switch" in actions
    assert "execution.blocked_unapproved" in actions
    assert "execution.succeeded" in actions
    assert "execution.failed" in actions
    assert "execution.blocked_paused" in actions
