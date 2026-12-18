"""Lightweight tests for the read-only demo UI."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def demo_client(monkeypatch):
    monkeypatch.setattr("app.main.init_db", lambda: None)

    from app.main import app

    with TestClient(app) as client:
        yield client


def test_demo_route_returns_polished_page(demo_client):
    response = demo_client.get("/demo")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert "Live AI Operations Chat" in body
    assert "Retrieval Evaluation" in body
    assert "TOP_M_1" in body
    assert "11" in body
    assert "82" in body


def test_root_links_to_demo(demo_client):
    response = demo_client.get("/")
    assert response.status_code == 200
    assert response.json()["demo"] == "/demo"


def test_demo_loader_handles_missing_optional_json(monkeypatch):
    from app.api import demo as demo_module

    monkeypatch.setattr(
        demo_module,
        "TOP_M_RESULTS",
        demo_module.TOP_M_RESULTS.with_name("missing_optional_result.json"),
    )
    summary = demo_module._read_step12b_summary()
    assert summary["document_count"] == 11
    assert summary["chunk_count"] == 82
    assert summary["dataset_a_questions"] == 33
    assert summary["dataset_b_questions"] == 31


def test_ui_route_contains_all_project_modules(demo_client):
    response = demo_client.get("/ui")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert "AI Operations Chat" in body
    assert "Database & System" in body
    assert "Embeddings & Cosine Similarity" in body
    assert "Corpus v2" in body
    assert "TOP_M_1" in body
    assert "Selective Neighbor-Expansion Experiment" in body
    assert "same initial five pages" in body
    assert "does not invoke that chat endpoint" in body


def test_ui_similarity_endpoint(demo_client, monkeypatch):
    from app.api import demo as demo_module

    class MockEmbeddingClient:
        model = "nomic-embed-text"

        def embed_texts(self, texts):
            assert len(texts) == 2
            return [[1.0, 0.0, 0.0], [1.0, 0.0, 0.0]]

    monkeypatch.setattr(demo_module, "EmbeddingClient", MockEmbeddingClient)
    response = demo_client.post(
        "/api/v1/demo/similarity",
        json={"text_a": "hello", "text_b": "hello"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["model"] == "nomic-embed-text"
    assert body["dimensions"] == 3
    assert body["cosine_similarity"] == 1.0


def test_ui_similarity_reports_embedding_failure(demo_client, monkeypatch):
    from app.api import demo as demo_module

    class OfflineEmbeddingClient:
        model = "nomic-embed-text"

        def embed_texts(self, texts):
            raise demo_module.EmbeddingClientError("Ollama offline")

    monkeypatch.setattr(demo_module, "EmbeddingClient", OfflineEmbeddingClient)
    response = demo_client.post(
        "/api/v1/demo/similarity",
        json={"text_a": "a", "text_b": "b"},
    )
    assert response.status_code == 503
    assert "Ollama" in response.json()["detail"]


def test_project_guide_route_exists(demo_client):
    response = demo_client.get("/guide")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Enterprise AI" in response.text
    assert "Selective Neighbor-Expansion Experiment" in response.text
    assert "SemanticSearchService.search()" in response.text


def test_root_links_to_project_guide(demo_client):
    response = demo_client.get("/")
    assert response.status_code == 200
    assert response.json()["guide"] == "/guide"


def test_root_links_to_rag_playground(demo_client):
    response = demo_client.get("/")
    assert response.status_code == 200
    assert response.json()["rag_ui"] == "/rag-ui"


def test_rag_playground_renders_separate_interface(demo_client):
    response = demo_client.get("/rag-ui")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "RAG Playground" in response.text
    assert "/api/v1/rag/ask" in response.text
    assert "Retrieved Sources" in response.text
    assert 'id="top-k"' in response.text
    assert 'id="min-similarity"' in response.text
    assert "Query embedding" in response.text
    assert "POST /api/v1/rag/ask" in response.text
    assert "it does not make an HTTP request to" in response.text
