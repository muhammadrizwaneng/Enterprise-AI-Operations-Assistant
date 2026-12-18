"""Phase 3.1A PostgreSQL-backed Encrypted Integration Vault Tests."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import (
    Settings,
    get_settings,
    validate_encryption_config,
    validate_runtime_security,
)
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.platform import (
    AuditLog,
    BusinessProfile,
    IntegrationConnection,
    PlatformAccount,
    Workspace,
    WorkspaceMembership,
)
from app.services.credential_vault_service import (
    CredentialEncryptionError,
    decrypt_credentials,
    encrypt_credentials,
)

VAULT_TABLES = [
    PlatformAccount.__table__,
    Workspace.__table__,
    WorkspaceMembership.__table__,
    BusinessProfile.__table__,
    IntegrationConnection.__table__,
    AuditLog.__table__,
]

_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[1] / "backend" / "app" / "db" / "migrations"
)


@pytest.fixture
def pg_vault_env(monkeypatch):
    """Isolated PostgreSQL schema with Phase 2.2 + 3.1A migrations applied."""
    settings = get_settings()
    schema_name = f"phase3_1a_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_engine(settings.database_url, future=True)

    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    engine = create_engine(settings.database_url, future=True)

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_conn, _conn_record):
        with dbapi_conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema_name}"')

    Base.metadata.create_all(bind=engine, tables=VAULT_TABLES)

    mig_004 = (_MIGRATIONS_DIR / "004_integration_encrypted_credentials.sql").read_text()
    with engine.begin() as conn:
        conn.execute(text(mig_004))
        conn.execute(text(mig_004))

    SessionLocal = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr("app.main.init_db", lambda: None)

    test_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", test_key)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY_VERSION", "v1")
    from app.core.config import clear_settings_cache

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


def test_aes256_gcm_round_trip_wrong_key_tamper_and_aad_isolation():
    key1 = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    key2 = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    cfg1 = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key=key1,
        integration_encryption_key_version="v1",
    )
    cfg2 = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key=key2,
        integration_encryption_key_version="v1",
    )

    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    secret_payload = {"api_key": "live_secret_999", "webhook_secret": "whsec_abc"}

    envelope, key_ver = encrypt_credentials(
        secret_payload, workspace_id=ws_a, provider_key="shopify", settings=cfg1
    )
    assert key_ver == "v1"
    assert "live_secret_999" not in envelope
    assert "whsec_abc" not in envelope

    # Round trip succeeds with matching key + workspace + provider
    decrypted = decrypt_credentials(
        envelope, workspace_id=ws_a, provider_key="shopify", settings=cfg1
    )
    assert decrypted == secret_payload

    # Wrong key fails authentication
    with pytest.raises(CredentialEncryptionError):
        decrypt_credentials(
            envelope, workspace_id=ws_a, provider_key="shopify", settings=cfg2
        )

    # Tampered ciphertext fails authentication
    tampered = envelope[:-2] + ("AA" if not envelope.endswith("AA") else "BB")
    with pytest.raises(CredentialEncryptionError):
        decrypt_credentials(
            tampered, workspace_id=ws_a, provider_key="shopify", settings=cfg1
        )

    # Cross-workspace or cross-provider AAD swap fails authentication
    with pytest.raises(CredentialEncryptionError):
        decrypt_credentials(
            envelope, workspace_id=ws_b, provider_key="shopify", settings=cfg1
        )
    with pytest.raises(CredentialEncryptionError):
        decrypt_credentials(
            envelope, workspace_id=ws_a, provider_key="stripe", settings=cfg1
        )

    # Unique nonce generation on repeated encryption of identical payload
    envelope_2, _ = encrypt_credentials(
        secret_payload, workspace_id=ws_a, provider_key="shopify", settings=cfg1
    )
    assert envelope != envelope_2
    nonce_1 = envelope.split(":", 1)[1].split(".", 1)[0]
    nonce_2 = envelope_2.split(":", 1)[1].split(".", 1)[0]
    assert nonce_1 != nonce_2

    # Key version mismatch never silently decrypts
    cfg1_v2 = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key=key1,
        integration_encryption_key_version="v2",
    )
    with pytest.raises(CredentialEncryptionError):
        decrypt_credentials(
            envelope, workspace_id=ws_a, provider_key="shopify", settings=cfg1_v2
        )


def test_malformed_envelopes_nonces_and_key_versions_rejected():
    key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    cfg = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key=key,
        integration_encryption_key_version="v1",
    )
    ws_id = uuid.uuid4()
    valid_env, _ = encrypt_credentials(
        {"api_key": "secret_123"}, workspace_id=ws_id, provider_key="shopify", settings=cfg
    )
    valid_nonce_b64, valid_ct_b64 = valid_env.split(":", 1)[1].split(".", 1)

    short_nonce = base64.urlsafe_b64encode(os.urandom(4)).rstrip(b"=").decode("ascii")
    long_nonce = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")
    short_ct = base64.urlsafe_b64encode(b"short").rstrip(b"=").decode("ascii")

    malformed_envelopes = [
        "",
        "no-colon-or-dot",
        "v1:no-dot",
        "no-colon.part",
        f": {valid_nonce_b64}.{valid_ct_b64}",
        f"v1:.{valid_ct_b64}",  # empty nonce
        f"v1:{valid_nonce_b64}.",  # empty ciphertext
        f"v1:{short_nonce}.{valid_ct_b64}",  # invalid nonce length (<12)
        f"v1:{long_nonce}.{valid_ct_b64}",  # invalid nonce length (>12)
        f"v1:{valid_nonce_b64}.{short_ct}",  # ciphertext shorter than 16-byte GCM tag
        f"v1:{valid_nonce_b64}.!!!invalid_b64!!!",  # invalid ciphertext encoding
        f"v1:extra:{valid_nonce_b64}.{valid_ct_b64}",  # extra colon delimiter
        f"v1:{valid_nonce_b64}.{valid_ct_b64}.extra",  # extra dot delimiter
    ]
    for bad in malformed_envelopes:
        with pytest.raises(CredentialEncryptionError):
            decrypt_credentials(
                bad, workspace_id=ws_id, provider_key="shopify", settings=cfg
            )

    # Invalid & overlength key versions rejected at Settings creation
    for bad_ver in ("", "v1:prod", "v1.0", "v1 bad", "v" * 21):
        with pytest.raises(ValueError):
            Settings(
                _env_file=None,
                app_env="production",
                auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
                database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
                integration_encryption_key=key,
                integration_encryption_key_version=bad_ver,
            )


def test_missing_production_encryption_config_fails_safely():
    prod_cfg_no_key = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_encryption_key="",
    )
    # Startup guard MUST fail in production when vault is enabled and key is missing
    with pytest.raises(RuntimeError):
        validate_runtime_security(prod_cfg_no_key)
    with pytest.raises(RuntimeError):
        validate_encryption_config(prod_cfg_no_key, require_key=True)

    # Explicitly disabling the vault allows startup, while vault operations fail closed
    prod_cfg_vault_disabled = Settings(
        _env_file=None,
        app_env="production",
        auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
        database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
        integration_vault_enabled=False,
        integration_encryption_key="",
    )
    validate_runtime_security(prod_cfg_vault_disabled)
    with pytest.raises(CredentialEncryptionError):
        encrypt_credentials(
            {"api_key": "never-plaintext"},
            workspace_id=uuid.uuid4(),
            provider_key="shopify",
            settings=prod_cfg_vault_disabled,
        )

    with pytest.raises(CredentialEncryptionError):
        encrypt_credentials(
            {"api_key": "never-plaintext"},
            workspace_id=uuid.uuid4(),
            provider_key="shopify",
            settings=prod_cfg_no_key,
        )

    with pytest.raises(ValueError):
        Settings(
            _env_file=None,
            app_env="production",
            auth_secret_key="ProdSecretKeyWithHighEntropy1234567890",
            database_url="postgresql+psycopg://svc:StrongPass@db:5432/ops",
            integration_encryption_key="not-a-valid-32-byte-key",
        )


def test_vault_api_lifecycle_rbac_isolation_and_audit_sanitization(pg_vault_env):
    client, SessionLocal, _engine = pg_vault_env
    owner_h = _register(client, "vault_owner@example.com", "Owner")
    member_h = _register(client, "vault_member@example.com", "Member")
    other_h = _register(client, "vault_other@example.com", "Other")

    ws_id = _create_ws(client, owner_h, "Vault Co")
    other_ws_id = _create_ws(client, other_h, "Other Co")

    # Add member_h as 'member' to ws_id
    add_mem = client.post(
        f"/api/workspaces/{ws_id}/members",
        headers=owner_h,
        json={"email": "vault_member@example.com", "role": "member"},
    )
    assert add_mem.status_code == 201

    # Register integration
    reg_int = client.post(
        f"/api/integrations/{ws_id}",
        headers=owner_h,
        json={
            "provider_key": "shopify",
            "display_name": "Shopify Store",
            "status": "connected",
            "consent_granted": True,
            "config": {"shop_domain": "vault-co.myshopify.com"},
        },
    )
    assert reg_int.status_code == 200
    assert reg_int.json()["has_credentials"] is False

    # Member and cross-tenant user cannot create credentials
    secret_1 = "shpat_super_secret_token_111"
    secret_2 = "shpat_rotated_secret_token_222"
    # Unauthenticated and unauthorized (member / cross-tenant) credential operations
    assert (
        client.post(
            f"/api/integrations/{ws_id}/shopify/credentials",
            json={"credentials": {"access_token": secret_1}},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"/api/integrations/{ws_id}/shopify/credentials",
            headers=member_h,
            json={"credentials": {"access_token": secret_1}},
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/integrations/{ws_id}/shopify/credentials",
            headers=member_h,
            json={"credentials": {"access_token": secret_1}},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/integrations/{ws_id}/shopify/credentials",
            headers=other_h,
            json={"credentials": {"access_token": secret_1}},
        ).status_code
        == 403
    )
    assert (
        client.get(f"/api/integrations/{ws_id}", headers=other_h).status_code == 403
    )
    assert (
        client.get(f"/api/integrations/{ws_id}/shopify", headers=other_h).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/integrations/{ws_id}/shopify/credentials", headers=other_h
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/integrations/{other_ws_id}/shopify/credentials",
            headers=owner_h,
            json={"credentials": {"access_token": secret_1}},
        ).status_code
        == 403
    )

    # Owner creates credentials -> 201; response has no secrets
    create_res = client.post(
        f"/api/integrations/{ws_id}/shopify/credentials",
        headers=owner_h,
        json={"credentials": {"access_token": secret_1}},
    )
    assert create_res.status_code == 201, create_res.text
    assert create_res.json()["has_credentials"] is True
    assert create_res.json()["credential_key_version"] == "v1"
    assert secret_1 not in create_res.text
    assert "encrypted_credentials" not in create_res.text

    # Duplicate POST returns 409
    assert (
        client.post(
            f"/api/integrations/{ws_id}/shopify/credentials",
            headers=owner_h,
            json={"credentials": {"access_token": secret_2}},
        ).status_code
        == 409
    )

    # GET endpoints never return encrypted or decrypted credentials
    get_list = client.get(f"/api/integrations/{ws_id}", headers=member_h)
    assert get_list.status_code == 200
    assert secret_1 not in get_list.text
    assert "encrypted_credentials" not in get_list.text

    get_one = client.get(f"/api/integrations/{ws_id}/shopify", headers=member_h)
    assert get_one.status_code == 200
    assert get_one.json()["has_credentials"] is True
    assert secret_1 not in get_one.text
    assert "encrypted_credentials" not in get_one.text

    # Plaintext is never stored in PostgreSQL
    with SessionLocal() as db:
        conn_row = db.scalar(
            select(IntegrationConnection).where(
                IntegrationConnection.workspace_id == uuid.UUID(ws_id),
                IntegrationConnection.provider_key == "shopify",
            )
        )
        assert conn_row is not None
        assert conn_row.encrypted_credentials is not None
        assert secret_1 not in conn_row.encrypted_credentials

    # PUT rotates/updates credentials
    put_res = client.put(
        f"/api/integrations/{ws_id}/shopify/credentials",
        headers=owner_h,
        json={"credentials": {"access_token": secret_2}},
    )
    assert put_res.status_code == 200
    assert secret_2 not in put_res.text

    # Member cannot delete; owner deletes -> 204
    assert (
        client.delete(
            f"/api/integrations/{ws_id}/shopify/credentials",
            headers=member_h,
        ).status_code
        == 403
    )
    del_res = client.delete(
        f"/api/integrations/{ws_id}/shopify/credentials",
        headers=owner_h,
    )
    assert del_res.status_code == 204

    get_after_del = client.get(f"/api/integrations/{ws_id}/shopify", headers=owner_h)
    assert get_after_del.status_code == 200
    assert get_after_del.json()["has_credentials"] is False

    # AuditLog recorded created, updated, deleted with zero secrets
    with SessionLocal() as db:
        logs = list(
            db.scalars(
                select(AuditLog).where(
                    AuditLog.workspace_id == uuid.UUID(ws_id),
                    AuditLog.action.in_(
                        (
                            "integration.credentials_created",
                            "integration.credentials_updated",
                            "integration.credentials_deleted",
                        )
                    ),
                )
            ).all()
        )
        actions = {log.action for log in logs}
        assert actions == {
            "integration.credentials_created",
            "integration.credentials_updated",
            "integration.credentials_deleted",
        }
        for log in logs:
            serialized = str(log.details)
            assert secret_1 not in serialized
            assert secret_2 not in serialized


def test_existing_null_credential_records_and_metadata_preservation(pg_vault_env):
    client, SessionLocal, _engine = pg_vault_env
    owner_h = _register(client, "null_legacy_owner@example.com", "Legacy Owner")
    ws_id = _create_ws(client, owner_h, "Legacy Co")

    # Simulate an existing pre-vault IntegrationConnection row with NULL credential fields
    with SessionLocal() as db:
        legacy_row = IntegrationConnection(
            workspace_id=uuid.UUID(ws_id),
            provider_key="stripe",
            display_name="Legacy Stripe",
            status="connected",
            consent_granted=True,
            config={"mode": "live"},
            encrypted_credentials=None,
            credential_key_version=None,
            credentials_updated_at=None,
        )
        db.add(legacy_row)
        db.commit()

    # Reading metadata works cleanly with NULL credential fields
    get_res = client.get(f"/api/integrations/{ws_id}/stripe", headers=owner_h)
    assert get_res.status_code == 200
    assert get_res.json()["has_credentials"] is False
    assert get_res.json()["credential_key_version"] is None

    # Deleting when credentials are already NULL is idempotent (204)
    assert (
        client.delete(
            f"/api/integrations/{ws_id}/stripe/credentials", headers=owner_h
        ).status_code
        == 204
    )

    # Store credentials, then update integration metadata -> credentials remain intact
    secret = "sk_live_legacy_upgrade_123"
    assert (
        client.post(
            f"/api/integrations/{ws_id}/stripe/credentials",
            headers=owner_h,
            json={"credentials": {"api_key": secret}},
        ).status_code
        == 201
    )
    meta_upd = client.post(
        f"/api/integrations/{ws_id}",
        headers=owner_h,
        json={
            "provider_key": "stripe",
            "display_name": "Stripe Updated",
            "status": "connected",
            "consent_granted": True,
            "config": {"mode": "live", "api_key": "should-be-redacted"},
        },
    )
    assert meta_upd.status_code == 200
    assert meta_upd.json()["has_credentials"] is True
    assert meta_upd.json()["config"]["api_key"] == "[REDACTED]"
    assert secret not in meta_upd.text
