"""Urdu / Roman Urdu reply-language support (chat, RAG, tenant RAG, analysis narration)."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.platform import (
    PlatformAccount,
    TenantDocument,
    TenantDocumentChunk,
    Workspace,
)
from app.services.language import apply_language_instruction
from app.services.llm.base import LLMResponse
from app.services.rag import RAGService
from app.services.tenant_rag_service import ask_tenant_rag

PLATFORM_TABLES = [
    PlatformAccount.__table__,
    Workspace.__table__,
    TenantDocument.__table__,
    TenantDocumentChunk.__table__,
]


def test_apply_language_instruction_is_noop_for_english():
    base = "You are a helpful assistant."
    assert apply_language_instruction(base, "en") == base
    assert apply_language_instruction(base, None) == base
    assert apply_language_instruction(base, "unknown") == base


def test_apply_language_instruction_urdu_and_roman_urdu():
    base = "You are a helpful assistant."
    ur = apply_language_instruction(base, "ur")
    assert base in ur
    assert "Urdu script" in ur

    roman = apply_language_instruction(base, "roman_ur")
    assert base in roman
    assert "Roman Urdu" in roman
    assert "Latin alphabet" in roman


def test_rag_service_build_system_prompt_applies_language():
    mock_db = MagicMock()
    service = RAGService(mock_db, llm_provider=MagicMock())
    prompt_en = service._build_system_prompt("CONTEXT HERE", language="en")
    prompt_roman = service._build_system_prompt("CONTEXT HERE", language="roman_ur")

    assert "Roman Urdu" not in prompt_en
    assert "Roman Urdu" in prompt_roman
    assert "CONTEXT HERE" in prompt_roman


@pytest.fixture
def sqlite_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine, tables=PLATFORM_TABLES)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def test_tenant_rag_ask_applies_language_to_llm_system_prompt(sqlite_session):
    db = sqlite_session
    account = PlatformAccount(email="owner@test.local", password_hash="x", full_name="Owner")
    db.add(account)
    db.flush()

    workspace = Workspace(
        name="Test Co",
        slug=f"test-co-{uuid4().hex[:8]}",
        industry="ecommerce",
        currency="USD",
        timezone="UTC",
        created_by_id=account.id,
    )
    db.add(workspace)
    db.flush()

    doc = TenantDocument(
        workspace_id=workspace.id,
        title="Return Policy",
        doc_type="sop",
        allowed_roles=["owner", "admin", "member"],
        chunk_count=1,
        created_by_id=account.id,
    )
    db.add(doc)
    db.flush()
    db.add(
        TenantDocumentChunk(
            workspace_id=workspace.id,
            document_id=doc.id,
            chunk_index=0,
            chunk_text="Returns are accepted within 14 days of purchase.",
            embedding_vector=[1.0] * 64,
        )
    )
    db.commit()

    mock_provider = MagicMock()
    mock_provider.chat.return_value = LLMResponse(
        content="Jawab yahan hai", model="mock-model", provider="mock"
    )

    ask_tenant_rag(
        db,
        workspace=workspace,
        member_role="owner",
        question="What is the return window?",
        use_llm=True,
        language="roman_ur",
        embed_fn=lambda texts: [[1.0] * 64 for _ in texts],
        llm_provider=mock_provider,
    )

    assert mock_provider.chat.called
    messages = mock_provider.chat.call_args.args[0]
    system_message = next(m for m in messages if m.role == "system")
    assert "Roman Urdu" in system_message.content


def _db_available(client: TestClient) -> bool:
    try:
        response = client.get("/api/v1/database/stats")
    except OperationalError:
        return False
    return response.status_code == 200


def test_chat_api_threads_language_into_system_prompt(monkeypatch):
    mock_provider = MagicMock()
    mock_provider.chat.return_value = LLMResponse(
        content="Jee, main theek hoon.", model="mock-model", provider="mock"
    )
    monkeypatch.setattr("app.services.chat.get_llm_provider", lambda: mock_provider)
    monkeypatch.setattr("app.services.llm.factory.get_llm_provider", lambda: mock_provider)

    from app.main import app

    with TestClient(app) as client:
        if not _db_available(client):
            pytest.skip("PostgreSQL not available")

        response = client.post(
            "/api/v1/chat",
            json={"message": "Kya haal hai?", "language": "roman_ur"},
        )
        assert response.status_code == 200, response.text
        assert mock_provider.chat.called
        messages = mock_provider.chat.call_args.args[0]
        system_message = next(m for m in messages if m.role == "system")
        assert "Roman Urdu" in system_message.content
