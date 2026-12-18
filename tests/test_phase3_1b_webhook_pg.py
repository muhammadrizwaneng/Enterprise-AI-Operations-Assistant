"""Phase 3.1B PostgreSQL-backed Signed Outbound Webhook Connector Tests."""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import uuid
from pathlib import Path

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, clear_settings_cache, get_settings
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
    WebhookDelivery,
    Workspace,
    WorkspaceMembership,
)
from app.services.webhook_connector_service import (
    MAX_WEBHOOK_PAYLOAD_BYTES,
    MAX_WEBHOOK_RESPONSE_BYTES,
    WebhookSecurityError,
    WebhookValidationError,
    _send_signed_http_post,
    sign_webhook_payload,
    validate_subscribed_events,
    validate_webhook_url,
    verify_webhook_signature,
)

PHASE3_1B_TABLES = [
    PlatformAccount.__table__,
    Workspace.__table__,
    WorkspaceMembership.__table__,
    BusinessProfile.__table__,
    DataImportJob.__table__,
    BusinessRecord.__table__,
    IntegrationConnection.__table__,
    AutomationWorkflow.__table__,
    AutomationExecution.__table__,
    WebhookDelivery.__table__,
    AuditLog.__table__,
]

_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[1] / "backend" / "app" / "db" / "migrations"
)


@pytest.fixture
def pg_webhook_env(monkeypatch):
    """Isolated PostgreSQL schema with migrations 004 and 005 applied."""
    settings = get_settings()
    schema_name = f"phase3_1b_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_engine(settings.database_url, future=True)

    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    engine = create_engine(settings.database_url, future=True)

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_conn, _conn_record):
        with dbapi_conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema_name}"')

    Base.metadata.create_all(bind=engine, tables=PHASE3_1B_TABLES)

    mig_004 = (_MIGRATIONS_DIR / "004_integration_encrypted_credentials.sql").read_text()
    mig_005 = (_MIGRATIONS_DIR / "005_webhook_deliveries.sql").read_text()
    with engine.begin() as conn:
        conn.execute(text(mig_004))
        conn.execute(text(mig_005))
        conn.execute(text(mig_005))  # idempotency check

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


def _mock_public_dns(monkeypatch, ip: str = "93.184.216.34"):
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


def test_hmac_signature_generation_and_verification():
    secret = "whsec_super_secret_signing_key_12345"
    ts = 1766053000
    delivery_id = str(uuid.uuid4())
    body = b'{"event_type":"automation.workflow_executed","ok":true}'

    sig_header = sign_webhook_payload(
        secret, timestamp=ts, delivery_id=delivery_id, body_bytes=body
    )
    assert sig_header.startswith(f"t={ts},v1=")

    assert (
        verify_webhook_signature(
            secret,
            timestamp=ts,
            delivery_id=delivery_id,
            body_bytes=body,
            signature_header=sig_header,
            now_ts=ts + 10,
        )
        is True
    )
    # Tampered body fails
    assert (
        verify_webhook_signature(
            secret,
            timestamp=ts,
            delivery_id=delivery_id,
            body_bytes=b'{"event_type":"automation.workflow_executed","ok":false}',
            signature_header=sig_header,
            now_ts=ts + 10,
        )
        is False
    )
    # Expired timestamp fails
    assert (
        verify_webhook_signature(
            secret,
            timestamp=ts,
            delivery_id=delivery_id,
            body_bytes=body,
            signature_header=sig_header,
            tolerance_seconds=300,
            now_ts=ts + 301,
        )
        is False
    )
    # Wrong delivery_id fails
    assert (
        verify_webhook_signature(
            secret,
            timestamp=ts,
            delivery_id=str(uuid.uuid4()),
            body_bytes=body,
            signature_header=sig_header,
            now_ts=ts + 10,
        )
        is False
    )


def test_ssrf_protections_and_event_validation(monkeypatch):
    prod_cfg = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key=base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )

    # HTTP rejected in production
    with pytest.raises(WebhookSecurityError):
        validate_webhook_url("http://hooks.example.com/webhook", settings=prod_cfg)

    # Localhost, private IPs, link-local metadata, reserved, embedded creds rejected
    bad_urls = [
        "https://localhost/hook",
        "https://sub.localhost/hook",
        "https://internal.service.local/hook",
        "https://metadata.internal/latest",
        "https://127.0.0.1/hook",
        "https://[::1]/hook",
        "https://10.0.0.5/hook",
        "https://172.16.0.10/hook",
        "https://192.168.1.1/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://0.0.0.0/hook",
        "https://user:pass@hooks.example.com/hook",
    ]
    for url in bad_urls:
        with pytest.raises((WebhookSecurityError, WebhookValidationError)):
            validate_webhook_url(url, settings=prod_cfg)

    # DNS resolving to private IP (DNS rebinding / internal DNS) rejected
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 443))
        ],
    )
    with pytest.raises(WebhookSecurityError):
        validate_webhook_url("https://rebind.example.com/hook", settings=prod_cfg)

    # Public DNS succeeds
    _mock_public_dns(monkeypatch, "93.184.216.34")
    cleaned, ips = validate_webhook_url("https://hooks.example.com/events", settings=prod_cfg)
    assert cleaned == "https://hooks.example.com/events"
    assert ips == ["93.184.216.34"]

    # Unsupported event rejected
    with pytest.raises(WebhookValidationError):
        validate_subscribed_events(["arbitrary.evil_event"])

    # Multiple DNS answers containing one private IP must be rejected
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443)),
        ],
    )
    with pytest.raises(WebhookSecurityError):
        validate_webhook_url("https://dual-dns.example.com/hook", settings=prod_cfg)

    # IPv4-mapped IPv6 and link-local destinations must remain blocked
    for mapped_or_ll in (
        "https://[::ffff:127.0.0.1]/hook",
        "https://[::ffff:169.254.169.254]/hook",
        "https://[fe80::1]/hook",
        "https://169.254.169.254/latest/meta-data/",
    ):
        with pytest.raises(WebhookSecurityError):
            validate_webhook_url(mapped_or_ll, settings=prod_cfg)


def test_pinned_transport_prevents_dns_rebinding_and_preserves_tls_sni(monkeypatch):
    prod_cfg = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key=base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )

    # Phase 1: DNS resolves to public IP during validate_webhook_url()
    # Immediately afterward, simulate DNS rebinding to 127.0.0.1!
    dns_calls = {"count": 0}

    def _rebinding_getaddrinfo(host, port, *a, **kw):
        dns_calls["count"] += 1
        if dns_calls["count"] == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding_getaddrinfo)

    recorded: dict = {"connect_hosts": [], "sni_hostnames": [], "ssl_check_hostname": None, "ssl_verify_mode": None}

    class _MockNetworkStream(httpcore.NetworkStream):
        def __init__(self):
            self._reads = [
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok",
                b"",
            ]

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return self._reads.pop(0) if self._reads else b""

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            recorded.setdefault("sent_bytes", b"")
            recorded["sent_bytes"] += buffer

        def close(self) -> None:
            pass

        def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.NetworkStream:
            recorded["sni_hostnames"].append(server_hostname)
            recorded["ssl_check_hostname"] = ssl_context.check_hostname
            recorded["ssl_verify_mode"] = ssl_context.verify_mode
            return self

        def get_extra_info(self, info: str):
            return None

    def _mock_super_connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        recorded["connect_hosts"].append((host, port))
        return _MockNetworkStream()

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", _mock_super_connect_tcp)

    status_code, err = _send_signed_http_post(
        "https://hooks.example.com/events",
        body_bytes=b'{"ok":true}',
        headers={"Content-Type": "application/json"},
        settings=prod_cfg,
    )
    assert status_code == 200
    assert err is None
    # Socket connected strictly to the pre-validated public IP, NEVER 127.0.0.1 or hostname
    assert recorded["connect_hosts"] == [("93.184.216.34", 443)]
    # TLS SNI and full certificate/hostname verification preserved for original hostname
    assert recorded["sni_hostnames"] == ["hooks.example.com"]
    assert recorded["ssl_check_hostname"] is True
    assert recorded["ssl_verify_mode"] == ssl.CERT_REQUIRED
    # HTTP Host header preserved as original hostname
    assert b"host: hooks.example.com\r\n" in recorded["sent_bytes"].lower()

    # Redirect (302) to internal address is NOT followed
    dns_calls["count"] = 0

    class _RedirectStream(_MockNetworkStream):
        def __init__(self):
            self._reads = [
                b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/admin\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                b"",
            ]

    monkeypatch.setattr(
        httpcore.SyncBackend,
        "connect_tcp",
        lambda self, host, port, **kw: _RedirectStream(),
    )
    redir_status, redir_err = _send_signed_http_post(
        "https://hooks.example.com/events",
        body_bytes=b'{"ok":true}',
        headers={"Content-Type": "application/json"},
        settings=prod_cfg,
    )
    assert redir_status == 302
    assert redir_err == "Webhook redirect responses are not permitted."


def test_webhook_config_rbac_isolation_and_secret_preservation(pg_webhook_env, monkeypatch):
    _mock_public_dns(monkeypatch)
    client, SessionLocal, _engine = pg_webhook_env

    owner_h = _register(client, "wh_owner@example.com", "Owner")
    member_h = _register(client, "wh_member@example.com", "Member")
    other_h = _register(client, "wh_other@example.com", "Other")

    ws_id = _create_ws(client, owner_h, "Webhook Co")
    assert (
        client.post(
            f"/api/workspaces/{ws_id}/members",
            headers=owner_h,
            json={"email": "wh_member@example.com", "role": "member"},
        ).status_code
        == 201
    )

    secret_1 = "whsec_initial_secret_value_123456"

    # Unauthenticated -> 401; member & cross-tenant -> 403
    assert client.get(f"/api/integrations/{ws_id}/webhooks").status_code == 401
    assert (
        client.put(
            f"/api/integrations/{ws_id}/webhooks",
            headers=member_h,
            json={
                "endpoint_url": "https://hooks.example.com/events",
                "subscribed_events": ["automation.workflow_executed"],
                "consent_granted": True,
                "signing_secret": secret_1,
            },
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/integrations/{ws_id}/webhooks",
            headers=other_h,
            json={
                "endpoint_url": "https://hooks.example.com/events",
                "subscribed_events": ["automation.workflow_executed"],
                "consent_granted": True,
                "signing_secret": secret_1,
            },
        ).status_code
        == 403
    )

    # Owner creates webhook config -> 200; secret never exposed
    put_res = client.put(
        f"/api/integrations/{ws_id}/webhooks",
        headers=owner_h,
        json={
            "endpoint_url": "https://hooks.example.com/events",
            "subscribed_events": ["automation.workflow_executed", "automation.low_stock_alert"],
            "consent_granted": True,
            "signing_secret": secret_1,
        },
    )
    assert put_res.status_code == 200, put_res.text
    assert put_res.json()["has_signing_secret"] is True
    assert secret_1 not in put_res.text
    assert "encrypted_credentials" not in put_res.text

    # Updating URL without signing_secret preserves existing encrypted secret
    put_upd = client.put(
        f"/api/integrations/{ws_id}/webhooks",
        headers=owner_h,
        json={
            "endpoint_url": "https://hooks.example.com/events-v2",
            "subscribed_events": ["automation.workflow_executed"],
            "consent_granted": True,
        },
    )
    assert put_upd.status_code == 200
    assert put_upd.json()["has_signing_secret"] is True
    assert put_upd.json()["endpoint_url"] == "https://hooks.example.com/events-v2"

    # Member can read metadata (no secrets); cross-tenant gets 403
    get_res = client.get(f"/api/integrations/{ws_id}/webhooks", headers=member_h)
    assert get_res.status_code == 200
    assert secret_1 not in get_res.text
    assert client.get(f"/api/integrations/{ws_id}/webhooks", headers=other_h).status_code == 403

    # Verify DB stores encrypted secret (no plaintext) & AuditLog has no secrets
    with SessionLocal() as db:
        conn = db.scalar(
            select(IntegrationConnection).where(
                IntegrationConnection.workspace_id == uuid.UUID(ws_id),
                IntegrationConnection.provider_key == "outbound_webhook",
            )
        )
        assert conn is not None
        assert conn.encrypted_credentials is not None
        assert secret_1 not in conn.encrypted_credentials

        logs = list(
            db.scalars(
                select(AuditLog).where(
                    AuditLog.workspace_id == uuid.UUID(ws_id),
                    AuditLog.action == "integration.webhook_configured",
                )
            ).all()
        )
        assert len(logs) == 2
        for log in logs:
            assert secret_1 not in str(log.details)

    # Member cannot delete; owner deletes -> 204
    assert (
        client.delete(f"/api/integrations/{ws_id}/webhooks", headers=member_h).status_code
        == 403
    )
    assert (
        client.delete(f"/api/integrations/{ws_id}/webhooks", headers=owner_h).status_code
        == 204
    )


def test_webhook_automation_dispatch_signing_approval_and_idempotency(pg_webhook_env, monkeypatch):
    _mock_public_dns(monkeypatch)
    client, SessionLocal, _engine = pg_webhook_env

    owner_h = _register(client, "disp_owner@example.com", "Owner")
    ws_id = _create_ws(client, owner_h, "Dispatch Co")
    secret = "whsec_dispatch_signing_secret_999"

    assert (
        client.put(
            f"/api/integrations/{ws_id}/webhooks",
            headers=owner_h,
            json={
                "endpoint_url": "https://hooks.example.com/notify",
                "subscribed_events": ["automation.workflow_executed"],
                "consent_granted": True,
                "signing_secret": secret,
            },
        ).status_code
        == 200
    )

    captured_requests: list[dict] = []

    class _FakeStreamResponse:
        def __init__(self, status_code: int, chunks: list[bytes]):
            self.status_code = status_code
            self._chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            for c in self._chunks:
                yield c

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("follow_redirects") is False
            assert kwargs.get("trust_env") is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url, content=b"", headers=None):
            captured_requests.append(
                {"method": method, "url": url, "content": content, "headers": dict(headers or {})}
            )
            return _FakeStreamResponse(200, [b'{"received":true}'])

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    # Draft workflow (unapproved)
    wf_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={
            "template_key": "webhook_notification",
            "name": "Notify External Ops",
            "max_retries": 1,
        },
    )
    assert wf_res.status_code == 200, wf_res.text
    wf_id = wf_res.json()["id"]

    # Unapproved workflow MUST be blocked and send ZERO HTTP requests
    unapproved_run = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "idem-unapproved-1", "trigger_payload": {"order": "ORD-1"}},
    )
    assert unapproved_run.status_code == 200
    assert unapproved_run.json()["status"] == "blocked_unapproved"
    assert len(captured_requests) == 0

    # Approve workflow
    assert (
        client.post(
            f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
            headers=owner_h,
            json={"decision": "approve"},
        ).status_code
        == 200
    )

    # Run approved workflow -> dispatches signed webhook
    run_res = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={
            "idempotency_key": "idem-approved-1",
            "trigger_payload": {"order": "ORD-2", "api_key": "should-be-redacted"},
        },
    )
    assert run_res.status_code == 200, run_res.text
    assert run_res.json()["status"] == "succeeded"
    assert len(captured_requests) == 1

    req = captured_requests[0]
    hdrs = req["headers"]
    assert hdrs["X-NovaForge-Event"] == "automation.workflow_executed"
    assert hdrs["X-NovaForge-Idempotency-Key"] == "idem-approved-1"
    assert verify_webhook_signature(
        secret,
        timestamp=hdrs["X-NovaForge-Timestamp"],
        delivery_id=hdrs["X-NovaForge-Delivery-Id"],
        body_bytes=req["content"],
        signature_header=hdrs["X-NovaForge-Signature-256"],
        now_ts=int(hdrs["X-NovaForge-Timestamp"]),
    )
    # Sensitive field in trigger_payload was redacted before signing/sending
    parsed_body = json.loads(req["content"].decode("utf-8"))
    assert parsed_body["data"]["payload_echo"]["api_key"] == "[REDACTED]"

    # Duplicate execution with same idempotency_key -> zero duplicate HTTP dispatches
    dup_res = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "idem-approved-1", "trigger_payload": {"order": "ORD-2"}},
    )
    assert dup_res.status_code == 200
    assert dup_res.json()["id"] == run_res.json()["id"]
    assert len(captured_requests) == 1

    # Deliveries endpoint lists recorded outcome without secrets
    deliv_res = client.get(f"/api/integrations/{ws_id}/webhooks/deliveries", headers=owner_h)
    assert deliv_res.status_code == 200
    deliveries = deliv_res.json()
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "succeeded"
    assert deliveries[0]["http_status_code"] == 200
    assert secret not in deliv_res.text


def test_webhook_redirect_timeout_oversized_and_retry_failures(pg_webhook_env, monkeypatch):
    _mock_public_dns(monkeypatch)
    client, _SessionLocal, _engine = pg_webhook_env

    owner_h = _register(client, "err_owner@example.com", "Owner")
    ws_id = _create_ws(client, owner_h, "Error Co")
    secret = "whsec_error_handling_secret_12345"

    assert (
        client.put(
            f"/api/integrations/{ws_id}/webhooks",
            headers=owner_h,
            json={
                "endpoint_url": "https://hooks.example.com/flaky",
                "subscribed_events": ["automation.workflow_executed"],
                "consent_granted": True,
                "signing_secret": secret,
            },
        ).status_code
        == 200
    )

    wf_res = client.post(
        f"/api/automation/workflows/{ws_id}",
        headers=owner_h,
        json={"template_key": "webhook_notification", "max_retries": 1},
    )
    wf_id = wf_res.json()["id"]
    client.post(
        f"/api/automation/workflows/{ws_id}/{wf_id}/approve",
        headers=owner_h,
        json={"decision": "approve"},
    )

    class _StreamResp:
        def __init__(self, status_code: int, chunks: list[bytes]):
            self.status_code = status_code
            self._chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            for c in self._chunks:
                yield c

    # Scenario 1: Redirect (302) on attempt 1, 200 on attempt 2 (retry succeeds)
    attempt_calls = {"count": 0}

    class _RedirectThenOkClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, *a, **kw):
            attempt_calls["count"] += 1
            if attempt_calls["count"] == 1:
                return _StreamResp(302, [b""])
            return _StreamResp(200, [b"ok"])

    monkeypatch.setattr(httpx, "Client", _RedirectThenOkClient)
    r1 = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "idem-redirect-retry", "trigger_payload": {}},
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "succeeded"
    assert r1.json()["attempt_count"] == 2

    # Scenario 2: Timeout fails safely without leaking secrets
    class _TimeoutClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, *a, **kw):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "Client", _TimeoutClient)
    r2 = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "idem-timeout", "trigger_payload": {}},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "failed"
    assert "timed out" in (r2.json()["error_message"] or "").lower()
    assert secret not in r2.text

    # Scenario 3: Oversized response aborted safely
    class _OversizedRespClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, *a, **kw):
            return _StreamResp(200, [b"x" * (MAX_WEBHOOK_RESPONSE_BYTES + 100)])

    monkeypatch.setattr(httpx, "Client", _OversizedRespClient)
    r3 = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={"idempotency_key": "idem-oversized-resp", "trigger_payload": {}},
    )
    assert r3.status_code == 200
    assert r3.json()["status"] == "failed"
    assert "exceeded maximum allowed size" in (r3.json()["error_message"] or "").lower()

    # Scenario 4: Oversized outbound payload rejected before HTTP call
    r4 = client.post(
        f"/api/automation/executions/{ws_id}/{wf_id}/run",
        headers=owner_h,
        json={
            "idempotency_key": "idem-oversized-req",
            "trigger_payload": {"blob": "A" * (MAX_WEBHOOK_PAYLOAD_BYTES + 100)},
        },
    )
    assert r4.status_code == 200
    assert r4.json()["status"] == "failed"
    assert "exceeds maximum allowed size" in (r4.json()["error_message"] or "").lower()
