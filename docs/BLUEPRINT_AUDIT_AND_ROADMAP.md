# Blueprint Audit & Implementation Roadmap

**Blueprint:** Universal AI Business Operations Platform (End-to-End Product & Development Blueprint)  
**Audit Date:** 2026-12-18

---

## 1. Source-Code Audit (Phase 0)

| Component | Status Before Upgrade | Notes |
|---|---|---|
| FastAPI app & routing (`backend/app/main.py`) | **Working** | Clean router registration, lifespan `init_db()`, health & stats endpoints |
| PostgreSQL + SQLAlchemy ORM (`backend/app/db/`, `backend/app/models/`) | **Working** | Models for `roles`, `users`, `customers`, `products`, `orders`, `order_items`, `payments`, `support_tickets`, `conversations`, `messages`, `document_embeddings` |
| LLM Provider Abstraction (`backend/app/services/llm/`) | **Working** | `LLMProvider` base class, `OllamaProvider`, `OpenAICompatibleProvider`, `factory.py` |
| Embeddings & pgvector (`embedding_client.py`, `document_ingestion.py`) | **Working** | 768-d `nomic-embed-text` ingestion and cosine search |
| Semantic Search & RAG (`semantic_search.py`, `rag.py`, `neighbor_expansion.py`) | **Working** | Grounded RAG with ±1 neighbor chunk expansion and source attribution |
| UI & DB Browser (`templates/ui.html`, `templates/demo.html`, `templates/db/`) | **Working** | Single-tenant demo UI & CRUD database browser |
| Multi-tenant Auth & Workspaces | **Missing → Added** | `platform_accounts`, `workspaces`, `workspace_memberships`, PBKDF2-SHA256 + HMAC tokens, role checks, audit logs |
| Universal Onboarding & Discovery Agent | **Missing → Added** | `business_profiles`, structured facts vs assumptions vs unknowns vs hypotheses, follow-up discovery |
| CSV/Excel Import & Quality Engine | **Missing → Added** | Preview, mapping, duplicate/date/currency/PHI handling, rejected row reasons, synthetic industry demo data |
| Deterministic Analytics Engine | **Missing → Added** | Exact SQL/Python revenue, net sales, AOV, returns/cancellations, low-stock alerts, freshness & coverage |
| Grounded AI Analysis & Export | **Missing → Added** | Separates observed facts (linked to validated metrics) from assumptions; Markdown & JSON export |
| Tenant-Scoped Business RAG | **Missing → Added** | `tenant_documents` & `tenant_document_chunks` scoped by `workspace_id` and `allowed_roles` |
| Controlled Automation & Approvals | **Missing → Added** | Controlled templates, human approval gate, idempotency keys, retries, kill switch, execution logs |
| Universal Platform UI (`/platform`) | **Missing → Added** | Unified workspace dashboard covering all modules |

---

## 2. Architecture Rules Followed

1. **Reuse Before Rebuilding:** Kept existing FastAPI app, SQLAlchemy `Base`, `LLMProvider` / `OllamaProvider`, `EmbeddingClient`, and existing `/api/v1/*` routes untouched.
2. **No Premature Complexity:** Zero MongoDB, Redis, Celery, LangChain, LangGraph, MCP, or second vector database added.
3. **Facts vs Interpretation:** Deterministic Python/SQL computes all financial and operational numbers; LLM explains validated metrics and separates facts from assumptions.
4. **Tenant Isolation & Safety:** Every platform query, document retrieval, report, and workflow execution is scoped to `workspace_id` with membership verification, role enforcement, audit logging, and human approval gates.
