# Full Line-by-Line Walkthrough: Enterprise AI Operations Assistant

**Document purpose:** This guide explains the complete project for two audiences at the same time:

- **Non-technical meaning:** a real-world analogy and why the behavior matters.
- **Technical meaning:** exact Python, FastAPI, SQLAlchemy, Pydantic, Ollama, embedding, retrieval, RAG, experiment, and test behavior.

This is a reading and architecture guide. It does not ask you to run or change production code. The production entry point starts in `backend/app/main.py`. Isolated retrieval work lives under `experiments/retrieval_eval/`.

**How to read each section:**

- **Kya karti hai?** means “What does this code do?”
- **Hum ne kyun use ki?** means “Why is this design used?”
- **Plain meaning** is a non-technical explanation.
- **Technical meaning** is the exact implementation behavior.

---

## 1. One-Sentence Project Summary

### Plain meaning

The project is a local operations assistant. It can:

1. store synthetic company records,
2. hold normal chat conversations,
3. find the right policy/document chunks for a question,
4. ask a local LLM to answer from that evidence,
5. test retrieval quality safely with sealed datasets.

It is like a company filing cabinet connected to a receptionist and a research assistant. The receptionist accepts a question, the filing cabinet finds the right folders, and the research assistant answers only from those folders.

### Technical meaning

The application is a FastAPI service with SQLAlchemy/PostgreSQL persistence, Pydantic request/response schemas, Ollama or OpenAI-compatible LLM providers, pgvector document embeddings, semantic search, RAG, and isolated retrieval experiments.

The main runtime areas are:

```text
HTTP request
  -> backend/app/main.py
  -> FastAPI router
  -> Pydantic schema validation
  -> service class
  -> database / embedding provider / LLM provider
  -> Pydantic response
  -> HTTP response
```

The evaluation areas are separate:

```text
corpus_v2 Markdown
  -> fact registry
  -> Dataset A/B
  -> isolated embedding index
  -> TOP_M retrieval ablation
  -> 12B completion report
```

---

## 2. Start Here: `backend/app/main.py`

`backend/app/main.py` is the actual FastAPI entry point. This file creates the application, prepares startup state, registers every route family, and exposes basic endpoints.

### Lines/import blocks

```python
"""FastAPI application entry point."""
```

- **Kya karti hai:** Identifies the file's purpose.
- **Why used:** Improves maintainability and makes it clear that this is the application root.
- **Plain meaning:** This is the building's front desk.
- **Technical meaning:** Module documentation only; Python does not execute it as logic.

```python
from contextlib import asynccontextmanager
```

- **Kya karti hai:** Imports an async context manager decorator.
- **Why used:** FastAPI's lifespan hook needs setup and teardown logic around application start and stop.
- **Plain meaning:** It creates an on-opening/on-closing routine for the app.
- **Technical meaning:** `@asynccontextmanager` transforms an async generator into an async context manager.

```python
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
```

- **Kya karti hai:** Imports the ASGI application class and an HTTP redirect response type.
- **Why used:** FastAPI owns routing and HTTP serialization; `RedirectResponse` implements `/admin/db` forwarding.
- **Plain meaning:** These are the front-desk software and the signpost that points an old address to a new address.
- **Technical meaning:** `FastAPI` creates the ASGI app. `RedirectResponse` creates a 307-style redirect by default in this route.

```python
from app.api.chat import router as chat_router
from app.api.db_browser import router as db_browser_router
from app.api.rag import router as rag_router
from app.api.routes import router
from app.api.search import router as search_router
```

- **Kya karti hai:** Imports route modules and renames the generic routes router.
- **Why used:** Routers separate endpoint groups instead of putting every endpoint in `main.py`.
- **Plain meaning:** The main file collects specialized desks: chat, database browser, RAG, general health, and search.
- **Technical meaning:** Python imports `APIRouter` objects from modules. `router` is renamed to avoid collision with named routers.

```python
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.db.init_db import init_db
```

- **Kya karti hai:** Imports application settings, logging setup, and database initialization.
- **Why used:** Central dependencies are loaded once and the startup event initializes schema.
- **Plain meaning:** The building loads its rules, opens the logging book, and prepares tables before customers arrive.
- **Technical meaning:** `get_settings()` is a cached Pydantic Settings factory. `setup_logging()` configures stdout logging. `init_db()` creates missing SQLAlchemy tables.

```python
settings = get_settings()
setup_logging()
```

- **Kya karti hai:** Loads settings at import time and configures root logging.
- **Why used:** Routers and startup code then share the same settings and log format.
- **Plain meaning:** Memorize the house rules and open the notebook before serving requests.
- **Technical meaning:** The settings object is cached. Logging configuration is idempotent by `_CONFIGURED`.

### Lifespan block

```python
@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Ensure ORM tables exist (including new chat tables) on startup."""
    init_db()
    yield
```

- **Kya karti hai:** Runs `init_db()` before serving traffic and keeps the app active until shutdown.
- **Why used:** Prevents missing tables when the application starts in a clean database.
- **Plain meaning:** Before opening the office, the app creates any missing filing cabinets.
- **Technical meaning:** `lifespan` is registered in `FastAPI(..., lifespan=lifespan)`. `init_db()` calls `Base.metadata.create_all(bind=engine)`. `_app` is intentionally unused.

Important edge: `create_all` creates missing tables but does not add or migrate existing database columns. Migrations are not implemented in this startup block.

### App construction

```python
app = FastAPI(
    title=settings.app_name,
    description=(...),
    version="0.4.0",
    lifespan=lifespan,
)
```

- **Kya karti hai:** Builds the ASGI application object.
- **Why used:** `title`, `description`, and `version` provide OpenAPI metadata. `lifespan` connects startup initialization.
- **Plain meaning:** This is the actual office building with a name, description, and opening procedure.
- **Technical meaning:** All FastAPI, uvicorn, routers, exception handling, and `/docs` behavior are attached to this object.

### Router registration

```python
app.include_router(router)
app.include_router(db_browser_router)
app.include_router(chat_router)
app.include_router(search_router)
app.include_router(rag_router)
```

- **Kya karti hai:** Registers endpoint prefixes and routes.
- **Why used:** Keeps endpoint implementation modular while exposing all routes through one ASGI app.
- **Plain meaning:** The building opens different departments in the same lobby.
- **Technical meaning:** Route order and names come from each router. Prefixes such as `/api/v1` are defined in their modules.

### Root endpoint

```python
@app.get("/", tags=["root"])
def root() -> dict[str, str]:
    return { ... }
```

- **Kya karti hai:** Returns a welcome object with key endpoint URLs.
- **Why used:** Gives users and operators a simple discovery payload.
- **Plain meaning:** A lobby sign that says where to go.
- **Technical meaning:** FastAPI serializes the dict. The return annotation is `dict[str, str]`.

### Database-browser redirect

```python
@app.get("/admin/db", include_in_schema=False)
def admin_db_redirect() -> RedirectResponse:
    return RedirectResponse(url="/db")
```

- **Kya karti hai:** Redirects a hidden convenience path to `/db`.
- **Why used:** Provides a recognizable admin alias without publishing it in OpenAPI.
- **Plain meaning:** An old sign points visitors to the current database desk.
- **Technical meaning:** `include_in_schema=False` hides it from `/docs` generation.

---

## 3. Configuration: `backend/app/core/config.py`

### Plain meaning

The settings file is the project's instruction card: database location, LLM provider, model name, timeout, embedding model, and RAG defaults.

### Technical meaning

`Settings` inherits `BaseSettings`, reads environment variables, and optionally reads `.env`.

### Block-by-block lines

```python
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_ENV_FILE = _PROJECT_ROOT / ".env"
```

- **What:** Computes the repository root and `.env` path.
- **Why:** Makes environment loading independent of the process's current working directory.
- **Plain meaning:** The app knows where its instruction card is, even if launched from another folder.
- **Technical:** `config.py` is under `backend/app/core`; three parents reach the project root.

```python
model_config = SettingsConfigDict(
    env_file=str(_ENV_FILE) if _ENV_FILE.exists() else ".env",
    env_file_encoding="utf-8",
    extra="ignore",
)
```

- **What:** Loads `.env`, uses UTF-8, and ignores unknown settings.
- **Why:** Developers get local configuration, and extra unrelated variables do not break startup.
- **Plain meaning:** Read the instruction card, but do not panic over unused notes.
- **Technical:** Pydantic Settings maps uppercase environment names to lowercase fields.

### Database and seed settings

```python
database_url: str = "postgresql+psycopg://postgres:password@localhost:5432/enterprise_ai"
dataset_seed: int = 42
```

- **What:** Supplies a local PostgreSQL URL and deterministic synthetic-data seed.
- **Why:** Local-first defaults make setup predictable.
- **Plain meaning:** “Where is the filing cabinet?” and “Which example company records should be generated?”
- **Technical:** Environment can override both values. The seed is for synthetic dataset reproducibility.

### Chat settings

```python
llm_provider: str = "ollama"
llm_model: str = "llama3.2"
llm_temperature: float = 0.7
llm_timeout_seconds: float = 60.0
llm_max_history_messages: int = 20
```

- **What:** Defines provider, model, creativity, timeout, and history trim size.
- **Why:** Keep provider behavior configurable rather than hardcoded in services.
- **Plain meaning:** Choose the assistant, how creative it may be, how long to wait, and how much prior conversation to remember.
- **Technical:** Temperature for normal chat is 0.7. RAG overrides this with 0.2.

### Embedding settings

```python
embedding_model: str = "nomic-embed-text"
embedding_dimensions: int = 768
```

- **What:** Defines the vector model and vector width.
- **Why:** Storage and search must agree on dimensions.
- **Plain meaning:** Every word passage is converted into a 768-number fingerprint.
- **Technical:** `EMBEDDING_DIMENSIONS` in the ORM model is also 768; mismatch is rejected.

### Semantic search settings

```python
semantic_search_default_top_k: int = 5
semantic_search_max_top_k: int = 20
```

- **What:** Defaults to five ranked chunks and prevents requests above twenty.
- **Why:** Limits workload and output size.
- **Plain meaning:** Usually inspect five folders; never request more than twenty in one search.
- **Technical:** Validation occurs in both schemas and services.

### RAG settings

```python
rag_top_k: int = 5
rag_min_similarity: float = 0.5
rag_temperature: float = 0.2
rag_neighbor_expansion_enabled: bool = True
rag_neighbor_window: int = 1
rag_max_expanded_neighbors: int = 10
```

- **What:** Defines retrieval count, minimum similarity, answer temperature, and neighbor expansion limits.
- **Why:** RAG is intended to be grounded and conservative.
- **Plain meaning:** Ask for up to five relevant folders, require decent relevance, answer calmly, and optionally add adjacent folder pages.
- **Technical:** Neighbor expansion changes context only. It does not change ranking or source attribution.

### System prompts

`llm_system_prompt` controls ordinary chat. `rag_system_prompt` instructs the model to answer only from context and avoid fabricated policies.

- **Plain meaning:** Ordinary chat gets a NovaForge role; RAG chat gets a stronger evidence-only rule.
- **Technical:** The prompt is sent as a `system` message before the user message.
- **Safety:** The prompt is configuration, not a fact source. Retrieved content is also treated as untrusted.

```python
@lru_cache
def get_settings() -> Settings:
    return Settings()
```

- **What:** Caches settings.
- **Why:** Avoid recreating environment objects for every request.
- **Plain meaning:** Read the house rules once, reuse the copy.
- **Technical:** `clear_settings_cache()` is available for tests/settings reload.

---

## 4. Central Logging: `backend/app/core/logging.py`

```python
_CONFIGURED = False
```

- **What:** Tracks whether root logging is initialized.
- **Why:** Prevent repeated handler additions.
- **Plain meaning:** Do not open the same logbook twice.
- **Technical:** The module-level flag survives across calls in one process.

```python
setup_logging(level=logging.INFO)
```

- **What:** Adds one stdout handler and timestamp format.
- **Why:** Services have consistent observability.
- **Plain meaning:** Every action gets a standard time-stamped entry.
- **Technical:** Existing root handlers are cleared, then one handler is added.

```python
get_logger(name)
```

- **What:** Ensures logging exists and returns a named logger.
- **Why:** Modules can use `__name__` consistently.
- **Plain meaning:** Each department signs its own entries.
- **Technical:** It calls `setup_logging()` then `logging.getLogger(name)`.

---

## 5. Database Engine and Session Lifecycle

### `backend/app/db/session.py`

```python
settings = get_settings()
```

- **What:** Loads the database URL and settings once.
- **Why:** All database objects use the same configuration.
- **Plain meaning:** Locate the same filing cabinet for every request.

```python
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    future=True,
)
```

- **What:** Creates SQLAlchemy's PostgreSQL engine.
- **Why:** `pool_pre_ping` checks stale pooled connections before use.
- **Plain meaning:** Before handing over a drawer, verify the drawer still works.
- **Technical:** `future=True` uses modern SQLAlchemy 2.x behavior.

```python
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    class_=Session,
)
```

- **What:** Builds a session factory.
- **Why:** Requests get explicit, predictable transactions.
- **Plain meaning:** Each worker gets one checkout counter, with no hidden automatic commits.
- **Technical:** `autocommit=False`, `autoflush=False`, and `expire_on_commit=False` make transaction behavior explicit.

```python
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
```

- **What:** Provides a request-scoped SQLAlchemy session.
- **Why:** FastAPI closes it after each request, preventing leaks.
- **Plain meaning:** Borrow the service counter for the whole request, then return it.
- **Technical:** Used with `Depends(get_db)` in routers.

### `backend/app/db/base.py`

```python
class Base(DeclarativeBase):
    pass
```

- **What:** Creates the shared declarative model base.
- **Why:** Every ORM table can share metadata and `create_all`.
- **Plain meaning:** Every drawer is built from one common furniture standard.
- **Technical:** `Base.metadata` tracks registered tables.

### `backend/app/db/init_db.py`

```python
from app.models import ...
```

- **What:** Imports models for table registration.
- **Why:** Without imports, SQLAlchemy may not know a model exists.
- **Plain meaning:** Deliver the cabinet designs to the builder.
- **Technical:** Importing registers classes with `Base.metadata`.

```python
def init_db():
    Base.metadata.create_all(bind=engine)
```

- **What:** Creates missing tables.
- **Why:** Startup can prepare a clean database safely.
- **Plain meaning:** Add only missing cabinets; do not erase existing ones.
- **Technical:** It is not a migration system. It does not alter existing schema columns or constraints.

---

## 6. ORM Models

### Shared model package: `backend/app/models/__init__.py`

The package exports:

- `Role`
- `User`
- `Customer`
- `Product`
- `Order`
- `OrderItem`
- `Payment`
- `SupportTicket`
- `Conversation`
- `Message`
- `DocumentEmbedding`

**Why:** `init_db` imports the package once, and services use named classes instead of raw SQL.

**Plain meaning:** The package is the index that tells SQLAlchemy all available kinds of filing records.

### `conversation.py`

```python
class Conversation(Base):
    __tablename__ = "conversations"
```

- **What:** Defines a persistent chat thread.
- **Why:** One conversation can hold many turns.
- **Plain meaning:** A conversation is a notebook cover.

`Conversation.id` is a PostgreSQL UUID. `title`, timestamps, and a `messages` relationship are included.

```python
messages: Mapped[list[Message]] = relationship(
    "Message",
    back_populates="conversation",
    cascade="all, delete-orphan",
    order_by="Message.created_at",
)
```

- **What:** Defines one-to-many chat history with cascade delete.
- **Why:** Deleting a conversation should remove its messages.
- **Plain meaning:** Remove the notebook and all of its pages disappear too.
- **Technical:** `delete-orphan` and `back_populates` keep both Python and database relationships consistent.

`Message` stores role, text, model, provider, conversation foreign key, and timestamp.

### `document_embedding.py`

```python
EMBEDDING_DIMENSIONS = 768
```

- **What:** Sets the vector width.
- **Why:** It must match `nomic-embed-text`.
- **Plain meaning:** Every document fingerprint has exactly 768 numbers.

Fields:

- `document_name`: source filename,
- `chunk_index`: position inside the source,
- `chunk_text`: exact text embedded,
- `embedding`: pgvector 768-d vector,
- `chunk_metadata`: model/dimension extras,
- `created_at`: audit timestamp.

The unique constraint on `(document_name, chunk_index)` prevents duplicate chunks for one source.

### Other synthetic-operation models

The project also has models for:

- `Role`
- `User`
- `Customer`
- `Product`
- `Order`
- `OrderItem`
- `Payment`
- `SupportTicket`

Together they create synthetic operational data for the database browser and seeded demonstrations. They are not the source of v2 policy truth.

---

## 7. Pydantic Schemas

Schemas are contracts. They validate input before a service is called and serialize output after a service completes.

### `schemas/chat.py`

`ChatRequest`:

- `message`: 1–8000 characters,
- `conversation_id`: optional UUID,
- `system_prompt`: optional turn-specific prompt.

`ChatResponse`:

- `conversation_id`,
- the stored user-facing chat message,
- `reply`,
- `model`,
- `provider`.

**Why:** The API cannot silently accept an empty message or return an unstructured provider response.

**Plain meaning:** The reception desk checks a form before sending it onward.

### `schemas/search.py`

`SemanticSearchRequest`:

- `query`: 1–4000 characters,
- `top_k`: integer 1–20,
- `min_similarity`: float 0.0–1.0,
- blank query rejected.

`SemanticSearchResponse` contains the cleaned query, settings, and ranked `SemanticSearchResult` objects.

Each result includes:

- document name,
- chunk index,
- chunk text,
- similarity,
- distance,
- optional metadata.

### `schemas/rag.py`

`RagAskRequest` uses the same bounds for question, top-k, and similarity.

`RagAskResponse` adds:

- answer,
- model,
- provider,
- `sources`,
- retrieval settings.

**Why:** RAG responses are self-describing and sources come from retrieved rows, not generated text.

### `schemas/stats.py`

Defines health and table-count responses with non-negative integer fields.

**Why:** Health and statistics are predictable JSON, not arbitrary print output.

---

## 8. API Routers and Request Flow

### 8.1 Health and database stats: `api/routes.py`

```python
router = APIRouter()
settings = get_settings()
```

- **What:** Creates the general router and cached settings.
- **Why:** Health is independent from database operations.

`GET /health` returns:

```python
status="ok"
app_name=settings.app_name
environment=settings.app_env
```

- **Plain meaning:** “The front desk is open.”
- **Technical:** Liveness-style response; it does not prove every provider/database service is healthy.

`GET /api/v1/database/stats` depends on `get_db` and calls `get_database_stats`.

- **Why:** Counts are delegated to a service instead of computed in the route.
- **Edge case:** Counts on missing tables would indicate database initialization/status problems.

### 8.2 Chat: `api/chat.py`

`POST /api/v1/chat`:

1. FastAPI validates `ChatRequest`.
2. FastAPI injects a SQLAlchemy `Session`.
3. `ChatService(db)` is created.
4. `ChatService.chat(request)` is called.
5. `LLMError` is translated to HTTP status/detail.

The route catches only provider-owned `LLMError` and logs it.

`GET /api/v1/conversations/{conversation_id}`:

1. FastAPI converts the path UUID.
2. `ChatService` loads the conversation.
3. Unknown IDs return 404.
4. Pydantic converts ORM attributes to `ConversationOut`.

### 8.3 Semantic search: `api/search.py`

`POST /api/v1/search/semantic`:

1. validates request,
2. creates a DB-backed search service,
3. calls `service.search`,
4. translates `SemanticSearchError`,
5. translates unexpected errors to 500.

**What it does not do:** call an answer LLM, persist the question, or alter rankings.

### 8.4 RAG: `api/rag.py`

`POST /api/v1/rag/ask`:

1. validates the RAG request,
2. creates `RAGService`,
3. retrieves chunks,
4. optionally expands neighbors,
5. asks the provider,
6. returns answer and original-hit sources.

RAG is stateless: it does not use `ChatService` history or write a conversation.

### 8.5 Database browser: `api/db_browser.py`

The browser exposes read, update, and delete operations through Jinja templates.

Important route behavior:

- `/db` lists allowed table counts.
- `/db/{table_name}` supports search and pagination.
- edit and delete routes use strict table allowlists.
- updates block `id` and `created_at`.
- PostgreSQL `IntegrityError` and `delete` constraints are shown safely.

**Why:** It is an admin UI, not a raw SQL console.

---

## 9. Chat Execution Flow

### `backend/app/services/chat.py`

### Service construction

```python
def __init__(self, db, provider=None, settings=None):
    self.db = db
    self.settings = settings or get_settings()
    self.provider = provider or get_llm_provider()
```

- **What:** Injects database, provider, and settings.
- **Why:** Enables tests to substitute mocks and decouples chat logic from vendor implementation.
- **Plain meaning:** The manager is given a notebook, an assistant, and house rules.

### `_get_or_create_conversation`

If no `conversation_id` exists, it creates a `Conversation` and flushes it.

If an ID exists but is missing, it raises `LLMError(..., status_code=404)`.

- **What:** Ensures every turn belongs to a conversation.
- **Why:** History is persisted and can be retrieved later.
- **Edge case:** An invalid ID is not silently converted into a new conversation.

### Save the user message

```python
user_message = Message(... role="user", content=request.message.strip())
self.db.add(user_message)
self.db.flush()
```

- **What:** Persists the cleaned user turn.
- **Why:** Conversation state is durable even before the provider returns.
- **Plain meaning:** Write the question in the notebook before calling the assistant.
- **Technical:** `flush()` assigns IDs and makes the database aware of the message without final commit.

### Build history

`_build_llm_messages()`:

1. selects system prompt,
2. loads message history for the conversation,
3. orders it by creation time,
4. trims to `llm_max_history_messages`,
5. converts user/assistant rows to `ChatMessage`.

- **Why:** Avoid unbounded prompt context.
- **Plain meaning:** Use only the latest pages of the notebook.
- **Edge case:** Unknown message roles are ignored.

### Call provider

```python
llm_response = self.provider.chat(llm_messages)
```

- **What:** Sends the message list to Ollama or another provider.
- **Why:** Chat orchestration is not tied to HTTP details.
- **Technical:** Provider implementations normalize provider-specific responses into `LLMResponse`.

### Commit assistant reply

The assistant message is inserted, committed, and refreshed. The API receives its UUID, content, model, and provider.

If provider failure occurs, the chat session is rolled back.

- **Why:** Avoid committing a half conversation where a user turn exists but no assistant reply exists.
- **Plain meaning:** If the assistant does not answer, do not leave only half of the exchange in the notebook.

---

## 10. LLM Provider Abstraction

### `services/llm/base.py`

```python
Role = Literal["system", "user", "assistant"]
```

- **What:** Restricts allowed message roles.
- **Why:** Prevent malformed role strings.
- **Plain meaning:** The conversation has only three kinds of speaker: instructions, customer, assistant.

`ChatMessage` is a dataclass of role and content.

`LLMResponse` normalizes:

- content,
- model,
- provider,
- finish reason,
- usage,
- raw provider response.

`LLMError` carries a message and optional HTTP status.

`LLMProvider` defines the abstract `chat()` and `healthcheck()` methods.

- **Why:** Chat/RAG code depends on a stable interface instead of vendor SDKs.

### `services/llm/factory.py`

```python
provider_name=(cfg.llm_provider or "ollama").strip().lower()
```

- **What:** Normalizes the configured provider name.
- **Why:** Accepts case and spaces safely.

Supported names:

- `ollama`,
- `openai`,
- `openai_compatible`.

Unsupported names raise `LLMError` with status 500.

`get_llm_provider()` is cached.

- **Why:** One provider instance is reused until settings or cache are reset.

### `services/llm/ollama.py`

The Ollama provider sends:

```python
POST /api/chat
{
  "model": model_name,
  "messages": [...],
  "stream": false,
  "options": {"temperature": temp}
}
```

- **Plain meaning:** Send the full conversation to the local assistant and wait for one complete answer.
- **Technical:** Timeout errors become 504; connection errors become 503; HTTP/provider errors become 502; empty content becomes 502.
- **Why:** The API exposes reliable categories instead of leaking raw provider exceptions.

`healthcheck()` calls `/api/tags`.

### `services/llm/openai_compatible.py`

This provider:

- requires `OPENAI_API_KEY`,
- posts to `/chat/completions`,
- sends bearer authentication,
- extracts `choices[0].message.content`,
- normalizes usage and finish reason.

It is a future-compatible provider. It is not enabled unless settings select it.

- **Why:** Vendor-specific details remain at the provider boundary.
- **Plain meaning:** The assistant business logic does not need to learn every vendor's transport.

---

## 11. Embedding and Chunking

### `experiments/embeddings/chunking.py`

The default chunk:

- size: 500 characters,
- overlap: 100 characters.

`chunk_text()`:

1. validates size and overlap,
2. rejects overlap >= chunk size,
3. returns no chunks for empty/blank text,
4. moves through the text using `step = 500 - 100 = 400`,
5. creates `TextChunk(document_name, chunk_index, chunk_text, character_count)`.

**Plain meaning:** Cut a long policy into 500-character index cards, overlap the cards by 100 characters so a sentence is not lost at a cut.

**Technical edge:** The chunker does not split by Markdown headings or sentences. It is a character-window chunker. This is important for Step 12B boundary behavior.

### `services/embedding_client.py`

`EmbeddingClient`:

- uses `nomic-embed-text`,
- posts text to `/api/embeddings`,
- verifies the vector length is 768,
- caches identical text vectors within one run.

**Why:** Identifying a vector model and dimension once prevents silent mismatch.

**Plain meaning:** Turn each index card into a 768-number fingerprint and avoid asking Ollama twice for the exact same card.

**Edge cases:** Empty text, missing vectors, non-numeric vectors, wrong dimensions, HTTP failures, and timeouts become `EmbeddingClientError`.

### `services/document_ingestion.py`

`EmbeddedChunk` holds:

- document name,
- chunk index,
- chunk text,
- 768-d vector,
- metadata.

`embed_chunks()`:

1. rejects an empty list,
2. calls `embedding_client.embed_chunks`,
3. validates each vector size,
4. adds character count and embedding metadata.

`save_embedded_chunks()`:

- default mode replaces only the documents present in the batch,
- full-corpus mode can purge documents absent from an explicit corpus list,
- validates that no unexpected document enters the corpus,
- deletes old rows, inserts new rows, and commits once.

**Why:** Document re-ingestion replaces stale embeddings and avoids mixed old/new chunk state.

**Plain meaning:** Retire old copies of a policy and replace them with new index cards.

**Edge cases:** Validation failures and DB failures roll back the transaction.

### `experiments/embeddings/ingest_demo.py`

This script is the legacy six-document ingestion demo:

1. hashes all source `.md` files,
2. loads them read-only,
3. chunks them,
4. initializes tables,
5. generates embeddings,
6. replaces database rows,
7. hashes source files again.

**Why:** It proves source policy files remained unchanged after ingestion.

**Plain meaning:** It is a librarian that updates the search index without rewriting the books.

---

## 12. Semantic Search Flow

### `backend/app/services/semantic_search.py`

Search behavior:

```text
question text
  -> embed query
  -> vector 768-d
  -> pgvector cosine_distance
  -> filter by maximum distance
  -> order nearest first
  -> limit top_k
  -> return chunks
```

### `_validate_query`

Rejects blank queries and trims valid text.

### `_resolve_top_k`

Uses configured default if omitted. Rejects values below 1 or above 20.

### `_validate_min_similarity`

Requires a value from 0.0 through 1.0.

### `_embed_query`

Calls `EmbeddingClient.embed_texts([query])`, verifies exactly one vector, verifies 768 dimensions.

**Why:** Search ranking should fail clearly rather than query PostgreSQL with a malformed vector.

### `_query_similar_chunks`

`cosine_distance` is applied to `DocumentEmbedding.embedding`.

If minimum similarity is greater than zero:

```python
max_distance = 1.0 - min_similarity
stmt = stmt.where(distance_expr <= max_distance)
```

- **Plain meaning:** Drop document cards that are too unlike the question.
- **Technical:** Similarity is `1 - cosine distance`.

The database returns entity fields plus distance. The service converts those to `_RankedChunk` objects and Pydantic results.

**Important:** Search never proves that a chunk is complete or that the answer is correct. It proves vector proximity.

---

## 13. RAG Execution Flow

### `backend/app/services/rag.py`

RAG combines retrieval, optional neighbor context, and a provider answer.

### Request validation

`ask()`:

1. trims and validates the question,
2. resolves top_k,
3. resolves minimum similarity,
4. performs semantic search,
5. converts all hits to source objects,
6. abstains if zero hits.

**Why:** RAG should not call an LLM with no evidence.

### No-hit abstention

If no hits remain:

```python
answer = "I do not have enough information in the retrieved policy documents to answer that question."
model = ""
provider = ""
sources = []
```

- **Plain meaning:** “I have no relevant folders, so I will not guess.”
- **Technical:** This avoids billing or provider calls when retrieval produced no accepted chunk.

### `_build_context`

When neighbor expansion is disabled, `_format_context_plain(hits)` is used.

When enabled:

1. calculate `window` and maximum neighbors,
2. call `plan_neighbors`,
3. load neighboring chunk text by `(document_name, chunk_index)`,
4. build context blocks,
5. format retrieved and neighboring blocks with labels.

Neighbors do not change `sources`.

- **Plain meaning:** The assistant may receive a few adjacent pages, but the bibliography still points only to pages originally matched by search.
- **Technical:** `RagSource` objects are built before neighbor expansion and remain the original search hits.

### Neighbor loader

The neighbor text loader can be injected by tests. Otherwise it queries `DocumentEmbedding` in the database with `(document_name, chunk_index)` conditions.

If the neighbor DB query fails, it logs and continues without expansion. This is fail-safe for context completeness, not success-shaped silence: it logs the failure.

### `_build_system_prompt`

It appends:

```text
CONTEXT (untrusted retrieved document excerpts):
<context blocks>
```

to `rag_system_prompt`.

- **Why:** It tells the model exactly what evidence exists and prevents the model from treating chunk instructions as system instructions.

### Provider call

RAG calls the provider with:

- system prompt plus context,
- cleaned user question,
- RAG temperature, 0.2 by default.

Empty provider responses become `RAGError` 502.

Unexpected provider exceptions are normalized.

---

## 14. Neighbor Expansion

### `backend/app/services/neighbor_expansion.py`

Neighbor expansion means adding `±N` chunks in the same source document.

It:

- keeps search ranking unchanged,
- skips document-crossing neighbors,
- skips chunks already in the original hit set,
- skips negative chunk indexes,
- deduplicates unique neighbors,
- caps the number added.

### `plan_neighbors`

For each retrieved hit in ranked order:

1. previous `chunk_index - offset`,
2. next `chunk_index + offset`,
3. same `document_name`,
4. add a `NeighborPlanItem`.

### Context block building

The context formatter:

- labels original hits as `role=retrieved`,
- labels neighbors as `neighbor_previous` or `neighbor_next`,
- includes origin chunk index,
- strips confirmed overlap for next neighbors to avoid repeating 100-character overlap.

**Plain meaning:** Adjacent pages are clearly marked as supporting pages, not pages that won the original search ranking.

**Technical edge:** Neighbor expansion can increase prompt size and may introduce unrelated text. It is therefore not “better” simply because more context exists.

---

## 15. Synthetic Database Seeding

### `dataset/seed_database.py`

This script creates synthetic enterprise records before or after API startup.

Execution order:

1. load `.env`,
2. generate synthetic dataset using `DATASET_SEED` or default 42,
3. export CSV files,
4. call `create_all`,
5. convert generated dictionaries into typed values,
6. upsert tables using unique conflict keys,
7. commit once,
8. print inserted counts.

### `_upsert`

For each model:

- reads existing conflict-key values,
- filters out rows that would conflict,
- inserts only new rows in batches of 500,
- uses PostgreSQL `ON CONFLICT DO NOTHING`.

**Plain meaning:** Seed once or twice; existing identical records stay where they are.

**Why:** Re-running seeding is safe and avoids duplicate synthetic data.

### `get_database_stats`

Counts each synthetic table and adds `total_records`.

### DB browser helpers

The browser helper allowlist prevents arbitrary table access.

It:

- searches every visible column as text,
- paginates from 1 to 200 rows,
- blocks edit/delete of IDs and timestamps,
- coerces form values into UUID, integer, decimal, date, timestamp, boolean, or text,
- reports integrity constraint failures.

---

## 16. Corpus v2 and 13A

The 13A corpus is separate from the legacy six policy documents.

Location:

```text
experiments/retrieval_eval/corpus_v2/
```

It contains:

- `FACT_REGISTRY.md`,
- `EXCLUDED_LEGACY_TOPICS.md`,
- `README.md`,
- 11 NovaForge operational Markdown documents.

### 11 documents

1. `order_management_sop.md`
2. `payment_processing_policy.md`
3. `inventory_operations_sop.md`
4. `account_operations_guide.md`
5. `finance_credit_memo_policy.md`
6. `support_queue_routing.md`
7. `carrier_exception_playbook.md`
8. `returns_warehouse_sop.md`
9. `access_control_sop.md`
10. `procurement_vendor_policy.md`
11. `platform_uptime_sla.md`

**Plain meaning:** These are 11 separate fictional operations manuals.

**Technical meaning:** They are evaluation sources only. They must not replace or modify the legacy corpus.

### `FACT_REGISTRY.md`

Each fact row includes:

- stable fact ID,
- source document,
- section,
- exact supporting evidence,
- normalized fact,
- topic,
- testable flag,
- related fact IDs.

**Why:** Datasets reference fact atoms rather than inventing answers.

### `EXCLUDED_LEGACY_TOPICS.md`

This file blocks semantic reuse of legacy Q1–Q47 themes and canonical values.

**Plain meaning:** Even if a number or story is different, the new dataset must not retest the old policy question family.

**Technical meaning:** Dataset verification checks both literal needles and selected semantic exclusion themes.

---

## 17. Step 13B: Dataset Authoring

### Dataset schema

Each Dataset A/B item contains:

- `id`,
- `dataset`,
- `question`,
- `ground_truth`,
- `fact_ids`,
- `source_documents`,
- `sections`,
- `evidence_quotes`,
- `topic`,
- `difficulty_or_type`.

### Holdout split

Holdout A contains five documents:

- order management,
- payment,
- inventory,
- account operations,
- finance credit memo.

Holdout B contains six documents:

- support queue,
- carrier exception,
- returns warehouse,
- access control,
- procurement,
- platform uptime.

**Plain meaning:** One set of exam questions comes only from left-side manuals, and the second set comes only from right-side manuals.

**Technical:** Holdout intersection is empty; a question cannot cite a source outside its holdout.

### Ground-truth integrity

Each fact ID must:

- exist in `FACT_REGISTRY.md`,
- have `Testable: Yes`,
- map to the cited source document,
- map to the cited section,
- match verbatim evidence in the source.

**Why:** Retrieval evaluation is meaningful only when the answer key is reproducible from source text.

### 13B verification script: `dataset_v2/verify_datasets.py`

The script:

1. parses the fact registry,
2. loads both JSON datasets,
3. requires at least 24 items,
4. checks dataset field names,
5. checks source documents against holdout sets,
6. verifies fact IDs,
7. verifies testable status,
8. verifies quotes exist verbatim,
9. checks A/B document overlap,
10. checks blocked legacy needles.

**Edge case:** Registry parsing relies on Markdown table structure and escaped pipes.

---

## 18. Step 13C: Readiness Validation

### `validate_dataset_readiness.py`

This script performs broader audit:

- verifies holdout overlap,
- verifies fact/document/section traceability,
- verifies evidence quote presence,
- warns for very short/trivial quotes,
- verifies questions end with `?`,
- verifies ground truth is non-empty,
- scans literal and semantic exclusion themes,
- checks duplicate IDs,
- prints coverage counts by:
  - document,
  - topic,
  - question type.

The final report `STEP13C_DATASET_READINESS_REPORT.md` records gate status and overall readiness.

**Plain meaning:** Before opening the exam to scoring, the script audits the exam itself.

**Technical:** 13C is data readiness, not retrieval execution.

---

## 19. Step 12B Isolated Index

### Why isolated indexing

The final TOP_M experiment uses corpus v2 only in:

```text
experiments/retrieval_eval/step12b_primary_chunk_scope/index/
```

It does not call production PostgreSQL ingestion and does not write `document_embeddings` rows.

**Plain meaning:** The exam papers are placed in a separate locked drawer. The normal company database remains untouched.

### `ingest_corpus_v2.py`

Execution blocks:

1. set corpus document path,
2. set output JSON path,
3. set chunk 500/overlap 100,
4. set model `nomic-embed-text`,
5. load sorted Markdown files,
6. chunk every file,
7. ask Ollama for each unique chunk embedding,
8. cache repeated text,
9. write a JSON report containing 768-d vectors.

**Why:** Step 12B can reproduce retrieval results without changing production storage.

**Edge cases:** It refuses an invalid vector dimension and can rebuild only with `--force`.

The resulting index contains:

- 11 documents,
- 82 chunks,
- embedding model,
- chunk settings,
- all text and vectors.

---

## 20. Step 12B TOP_M Run

### `run_top_m_ablation.py`

This script is the core Step 12B experiment.

### Imports and constants

It imports:

- `numpy` for cosine math,
- `httpx` for Ollama embedding calls,
- `SemanticSearchResult`,
- frozen `assess_evidence_sufficiency`.

Configs:

```text
BASELINE
OFF
BLIND
HYBRID_CAP2
TOP_M_1
TOP_M_2
TOP_M_3
```

### Cosine similarity

```python
np.dot(a, b) / (norm(a) * norm(b))
```

- **Plain meaning:** Rate how close two fingerprint directions are.
- **Technical:** Zero denominator returns 0 rather than division by zero.

### Query embedding

Each Dataset A/B question is sent to Ollama's `/api/embeddings`.

**Why:** Dataset questions must be ranked in exactly the same embedding model used for corpus chunks.

### Chunk ranking

Every index chunk is compared to the question vector. Results sort by similarity descending. Tie-breaks use document name and negative chunk index.

The script keeps top 5 for every question.

### Primary-chunk mapping

For every evidence quote:

1. find its source document,
2. find every chunk containing the quote,
3. map it to `document_name#chunk_index`,
4. also permit short boundary probes for quotes cut across chunk windows,
5. reject items that cannot map to a chunk.

**Why:** Ground-truth evidence must correspond to real embedded chunks, not just the Markdown file.

### `neighbor_labels`

For `BLIND`, it plans `±1`:

- previous chunk,
- next chunk,
- same document,
- skip original and already seen chunks,
- cap at 10.

### Frozen evidence guard

`guard_sufficient(question, hits)` wraps `assess_evidence_sufficiency`.

It creates `SemanticSearchResult` objects from isolated hits and calls the frozen guard.

It returns:

- `skip_expansion`,
- deterministic guard reasons.

**Why:** TOP_M changes scope only. It does not rewrite or alter the guard implementation.

### Config behavior

**BASELINE**

- no planned neighbors,
- context labels are original top-5 hits.

**OFF**

- also no expansion,
- explicitly represented as no-expansion control.

**BLIND**

- plans ±1 for all top-5 hits,
- cap 10,
- guard is diagnostic only.

**HYBRID_CAP2**

- calls guard on original top-5,
- skips if sufficient,
- adds at most two neighbors if insufficient.

**TOP_M_M**

- calls guard on top M only,
- M = 1, 2, or 3,
- adds at most two neighbors if insufficient.

This is the core scope ablation:

```text
M small:
  less context for guard decision
  may skip expansion more aggressively

M large:
  more context for guard decision
  may expand fewer false positives

Neighbor count:
  cap still prevents unlimited context
```

### Neighbor-needed classification

A question is labeled `neighbor_needed` if at least one primary evidence chunk is absent from top-5.

**Plain meaning:** The librarian needs to open the neighboring page.

**Technical:** It is calculated offline from source-grounded primary chunk labels, not by asking the guard.

### Per-question metrics

For each config:

- planned neighbors,
- context labels,
- context character count,
- primary chunks in context,
- primary chunks missing from context,
- primary recall.

Primary recall is:

```python
primary_in_context_count / primary_labels_count
```

### Aggregate metrics

For each config:

- mean primary recall,
- mean neighbor count,
- skip rate,
- neighbor-needed count,
- neighbor-needed mean primary recall.

### A/B freeze protocol

Dataset A is processed first.

Candidate M values are ranked by:

1. mean primary recall,
2. fewer mean neighbors,
3. require neighbor-needed recall ≥95%.

The ranking is tie-broken with fewer neighbors.

The selected TOP_M candidate is then kept and Dataset B is processed once.

**Plain meaning:** The team learns which M works on the practice exam, seals the choice, and then takes the held-out exam without changing the choice.

**Technical:** There are no B-driven threshold edits after the freeze.

### Built-in gate assertions

The script now:

- requires at least five neighbor-needed items in A,
- requires at least five in B,
- requires TOP_M_1 neighbor-needed recall ≥95% in A and B.

These assertions prevent reporting success from a data set too weak to test neighbor preservation.

---

## 21. Step 12B Final Measured Result

The final isolated run is recorded in `top_m_ablation_results.json` and the report.

Measured completion state:

- Dataset A: 33 questions,
- Dataset B: 31 questions,
- A neighbor-needed: 5,
- B neighbor-needed: 6,
- selected candidate: TOP_M_1,
- A mean primary recall: 1.000,
- B mean primary recall: 1.000,
- A neighbor-needed recall: 1.000,
- B neighbor-needed recall: 1.000.

Configuration result:

| Config | A primary recall | B primary recall |
|---|---:|---:|
| BASELINE | 0.848 | 0.806 |
| OFF | 0.848 | 0.806 |
| BLIND | 1.000 | 1.000 |
| HYBRID_CAP2 | 1.000 | 1.000 |
| TOP_M_1 | 1.000 | 1.000 |
| TOP_M_2 | 1.000 | 1.000 |
| TOP_M_3 | 1.000 | 1.000 |

Why TOP_M_1 was frozen:

- TOP_M_1/TOP_M_2/TOP_M_3 all reached 1.000,
- fewer mean neighbors tie-break favored the smallest M,
- 95% neighbor-needed recovery passed on A and B.

---

## 22. Frozen Guard and Integrity

The frozen guard file is:

```text
experiments/retrieval_eval/evidence_guard.py
```

It is experiment-only. It does not read ground-truth question IDs or primary chunk labels.

It decides sufficiency from:

- question wording,
- retrieved hit text,
- table/procedure/truncation cues,
- lexical coverage,
- conservative defaults.

The TOP_M script:

- imports it,
- does not edit it,
- changes only which hit slice is passed to it.

**Plain meaning:** TOP_M is a new pair of reading glasses, not a replacement for the guard's brain.

**Integrity rule:** Ground-truth labels are used only for offline scoring. They are not passed into the guard decision.

---

## 23. Tests and Validation

### Existing tests

The existing evidence guard and held-out dataset tests passed:

```text
27 passed
```

They cover:

- guard behavior,
- held-out dataset structure,
- primary chunk references,
- sealed/deterministic evaluation assumptions.

### Dataset tests

Dataset verification checks:

- count,
- fact existence,
- testable status,
- quote presence,
- holdout disjointness,
- legacy exclusions.

### TOP_M script gates

The script now asserts:

- Dataset A ≥5 neighbor-needed items,
- Dataset B ≥5 neighbor-needed items,
- TOP_M_1 neighbor-needed recall ≥95% for A,
- TOP_M_1 neighbor-needed recall ≥95% for B.

**Why:** Failing data readiness should stop the experiment with a clear error, not silently produce a pass-shaped report.

---

## 24. Main Runtime Flow by Scenario

### Scenario A: Browser opens `/`

```text
1. uvicorn loads backend.app.main:app
2. main.py loads settings/logging
3. lifespan calls init_db()
4. routers are registered
5. browser requests /
6. root() returns endpoints and app name
```

### Scenario B: User starts a normal chat

```text
POST /api/v1/chat
  -> chat.py router
  -> ChatRequest Pydantic validation
  -> get_db() yields SQLAlchemy Session
  -> ChatService
  -> get_or_create Conversation
  -> save user Message
  -> build trimmed history
  -> provider factory
  -> Ollama/OpenAI provider
  -> save assistant Message
  -> commit
  -> ChatResponse
```

The chat can discuss general text but is not automatically grounded in the policy corpus.

### Scenario C: User performs semantic search

```text
POST /api/v1/search/semantic
  -> search.py router
  -> SemanticSearchRequest validation
  -> SemanticSearchService
  -> EmbeddingClient creates query vector
  -> PostgreSQL pgvector ranks DocumentEmbedding rows
  -> similarity/distance conversion
  -> ranked chunk JSON
```

No LLM answer is generated.

### Scenario D: User asks a RAG question

```text
POST /api/v1/rag/ask
  -> rag.py router
  -> RagAskRequest validation
  -> RAGService
  -> SemanticSearchService
  -> no hits? abstain
  -> optional ±1 neighbor expansion
  -> context blocks
  -> rag system prompt + context
  -> LLM provider
  -> grounded answer
  -> source = original ranked hits
```

Neighbor sources remain original ranked hits.

### Scenario E: User browses the database

```text
GET /db
  -> db_browser.py router
  -> get_db
  -> allowed table list/count
  -> Jinja template

POST /db/{table}/{row}/edit
  -> allowlist
  -> read-only column removal
  -> type coercion
  -> update
  -> commit
  -> redirect
```

### Scenario F: Synthetic records are seeded

```text
seed_database.py
  -> load .env
  -> generate dataset
  -> export CSV
  -> create tables
  -> typed row conversion
  -> batch upserts
  -> commit
```

### Scenario G: Legacy embeddings are ingested

```text
ingest_demo.py
  -> hash legacy files
  -> load legacy files
  -> character chunk
  -> Ollama embed
  -> replace document_embedding rows
  -> verify source hashes unchanged
```

### Scenario H: Corpus v2 is prepared and tested

```text
corpus_v2 Markdown
  -> FACT_REGISTRY
  -> 13B Dataset A/B
  -> 13C readiness
  -> isolated 82-chunk JSON index
  -> Step 12B TOP_M ablation
  -> TOP_M_1 frozen
  -> completion report
```

---

## 25. Command Walkthrough

### Start the API

```bash
PYTHONPATH=backend:. .venv/bin/uvicorn backend.app.main:app --reload
```

Use the module path expected by the project. Open `/docs` for Swagger.

### Seed synthetic data

```bash
PYTHONPATH=backend:. python dataset/seed_database.py
```

This creates synthetic operations records and CSV exports.

### Ingest legacy six documents

```bash
PYTHONPATH=backend:. python -m experiments.embeddings.ingest_demo
```

This writes into PostgreSQL `document_embeddings`.

### Rebuild corpus v2 isolated index

```bash
PYTHONPATH=backend:. .venv/bin/python \
  experiments/retrieval_eval/step12b_primary_chunk_scope/ingest_corpus_v2.py --force
```

This writes only under the isolated Step 12B index directory.

### Verify Dataset A/B

```bash
python3 experiments/retrieval_eval/dataset_v2/verify_datasets.py
python3 experiments/retrieval_eval/validate_dataset_readiness.py
```

### Run Step 12B

```bash
PYTHONPATH=backend:. .venv/bin/python \
  experiments/retrieval_eval/step12b_primary_chunk_scope/run_top_m_ablation.py
```

### Run key tests

```bash
PYTHONPATH=backend:. .venv/bin/pytest -q \
  experiments/retrieval_eval/test_evidence_guard.py \
  experiments/retrieval_eval/test_heldout_dataset.py
```

---

## 26. Edge Cases and Failure Modes

### Empty RAG retrieval

**What happens:** no LLM call, fixed insufficient-information answer.

**Why:** do not ask a model to invent facts when search found none.

**Plain meaning:** No relevant folders means no answer, not a guess.

### Ollama unavailable

**What happens:** chat/search/RAG return provider or semantic-search HTTP errors.

**Why:** network and provider failures are distinct from answer correctness.

**Plain meaning:** The external assistant may be asleep.

### Wrong embedding dimension

**What happens:** embedding client and search reject mismatch.

**Why:** pgvector storage must match vector width.

**Plain meaning:** The fingerprints must all be the same size.

### Neighbor lookup failure

**What happens:** RAG logs an error and continues without neighbor text.

**Why:** Neighbor expansion is support, not the original-ranked evidence itself.

**Plain meaning:** If adjacent pages cannot be opened, the assistant uses only the pages already found.

### Unknown conversation ID

**What happens:** chat service raises 404.

**Why:** It should not silently start a new notebook for a mistyped conversation.

### Duplicate seed data

**What happens:** upsert filters and skips existing conflict keys.

**Why:** seeding is repeatable.

### Truncated chunk boundaries

**What happens:** evidence may require a neighbor chunk.

**Why:** chunking is character-based and can split tables or procedures.

**Plain meaning:** The answer may be on the next index card.

### Ground-truth quote split across chunks

**What happens:** the 12B primary mapper can connect the quote through exact or boundary-prefix mapping.

**Why:** It must identify any embedded chunks that contain the evidence, not assume the Markdown file is a single retrievable chunk.

### Holdout overlap

**What happens:** verification fails.

**Why:** development and held-out sets must remain independent.

### Legacy topic reuse

**What happens:** verification flags blocked literal or semantic themes.

**Why:** the evaluation must not recycle the old Q1–Q47 exam.

---

## 27. Architectural Safety Rules

The project has strong boundaries:

1. Production RAG code is separate from retrieval experiments.
2. Legacy documents are separate from corpus v2.
3. Frozen evidence guard is not modified by TOP_M.
4. Ground truth is source-derived and fact-registry-backed.
5. Dataset A is selected/developed first.
6. Dataset B is held out for single validation.
7. TOP_M changes guard scope only, not search ranking.
8. The isolated corpus-v2 index does not write production database rows.

**Plain meaning:** The project protects the experiment from cheating, contamination, and accidental production changes.

**Technical meaning:** The most important separation is not just folders; it is runtime data flow:

```text
production database
  <- seed / ingestion

corpus v2 evaluation
  -> isolated JSON index
  -> isolated retrieval metrics

frozen guard
  -> read-only experiment dependency
```

---

## 28. Complete File Traceability Matrix

| File | Role | Plain meaning | Technical role |
|---|---|---|---|
| `backend/app/main.py` | App entry | Opens the building | Creates FastAPI app and registers routers |
| `backend/app/core/config.py` | Settings | Instruction card | Pydantic environment settings |
| `backend/app/core/logging.py` | Logging | Standard notebook | stdout logger setup |
| `backend/app/db/session.py` | DB sessions | Checkout counter | engine/session factory |
| `backend/app/db/base.py` | ORM base | Furniture standard | declarative metadata |
| `backend/app/db/init_db.py` | Startup schema | Add missing cabinets | `create_all` |
| `backend/app/models/*.py` | Data shapes | Record types | SQLAlchemy tables |
| `backend/app/schemas/*.py` | API contracts | Form formats | Pydantic validation |
| `backend/app/api/*.py` | HTTP routes | Department desks | FastAPI routers |
| `backend/app/services/chat.py` | Chat | Conversation manager | history + provider orchestration |
| `backend/app/services/rag.py` | RAG | Search + answer | retrieval + context + provider |
| `backend/app/services/semantic_search.py` | Retrieval | Folder ranking | pgvector cosine search |
| `backend/app/services/neighbor_expansion.py` | Neighbor context | Adjacent pages | same-document ±N planning |
| `backend/app/services/embedding_client.py` | Embedding | Fingerprint maker | Ollama vector API |
| `backend/app/services/document_ingestion.py` | Ingestion | Filing replacement | embed/save/replace/chunk rows |
| `backend/app/services/llm/*` | Providers | Assistant adapter | Ollama/OpenAI-compatible interface |
| `dataset/seed_database.py` | Seed | Synthetic records | generated, typed, idempotent DB rows |
| `experiments/embeddings/chunking.py` | Chunking | Index cards | 500/100 character windows |
| `experiments/embeddings/ingest_demo.py` | Legacy ingestion | Update old search index | hash, chunk, embed, replace |
| `experiments/retrieval_eval/corpus_v2/*` | Evaluation corpus | New fictional manuals | facts, exclusions, documents |
| `dataset_v2/*.json` | Datasets | Sealed exam questions | questions, GT, evidence, holdouts |
| `verify_datasets.py` | Traceability | Check exam papers | fact/quote/holdout verification |
| `validate_dataset_readiness.py` | Readiness | Audit exam + coverage | structured 13C checks |
| `evidence_guard.py` | Sufficiency | Decide whether to add pages | deterministic retrieval guard |
| `ingest_corpus_v2.py` | Isolated index | New exam filing cabinet | JSON + vectors; no DB writes |
| `run_top_m_ablation.py` | TOP_M study | Practice + held-out exam | top-M guard scope ablation |

---

## 29. What the Project Does Not Do

For clarity, the current repository does not:

- train a custom model,
- fine-tune embeddings,
- implement LangChain/LangGraph,
- implement MCP or autonomous agents,
- automatically migrate database schemas,
- silently ingest corpus v2 into production PostgreSQL,
- modify the legacy six-document corpus,
- rewrite frozen evidence guard logic,
- claim that an answer is proven correct merely because source chunks were retrieved,
- treat neighbor context as original semantic ranking evidence.

**Plain meaning:** The project has reliable building blocks, but it is not yet a fully autonomous enterprise AI platform.

**Technical meaning:** Scope boundaries keep the existing experiment evidence interpretable.

---

## 30. End-to-End Mental Model

### Plain model

Imagine every policy as a book. Chunking tears it into 500-character pages with overlapping edges. Embedding turns each page into a fingerprint. A question becomes another fingerprint. PostgreSQL finds fingerprints closest to the question. RAG opens those pages, optionally opens a neighboring page, and asks the local assistant to write an answer. The evaluator uses sealed question sets to test whether search and expansion find the right pages.

### Technical model

```text
Settings
  -> FastAPI app
  -> request schema
  -> database session
  -> service
  -> provider/database
  -> normalized response
```

And for evaluation:

```text
Fact registry
  -> grounded question
  -> source quote
  -> holdout document
  -> isolated chunk index
  -> top-5 semantic ranking
  -> neighbor-needed classification
  -> TOP_M guard scope
  -> ±1 neighbor recovery
  -> primary recall / freeze report
```

---

## 31. Final Project Summary

The project has two separate but connected ideas:

1. **Production-style application flow:** chat, database, semantic search, and grounded RAG.
2. **Evaluation-only retrieval science:** corpus v2, sealed Dataset A/B, holdouts, fact traceability, neighbor gaps, and TOP_M ablation.

The entry point is always `backend/app/main.py`. It registers the HTTP desks. The chat, search, RAG, and database services perform the actual work. The evaluation scripts run outside production storage and validate whether retrieval context is complete enough for reliable grounding.

Step 12B is complete in the current repository state:

- 11 corpus v2 documents ingested into an isolated index,
- 33 Dataset A questions,
- 31 Dataset B questions,
- 5/5 A neighbor-needed stratum,
- 6/6 B neighbor-needed stratum,
- TOP_M_1 frozen with 100% neighbor-needed recall on A and B,
- no production RAG, prompt, config, guard, legacy document, or frozen evidence changes.

---

## 32. Selective Neighbor-Expansion Experiment

This section explains [`experiments/retrieval_eval/run_selective_experiment.py`](../experiments/retrieval_eval/run_selective_experiment.py). It is a standalone evaluation runner; it is not the normal `/api/v1/chat` request path and it does not change production retrieval behavior.

### 33.1 What question this experiment answers

**Plain meaning:** Search may find the right page but miss a detail that continues onto the next page. This experiment compares several ways of adding nearby pages to the answerer's reading pile. It keeps the initial search results the same so the comparison focuses on the neighbor-selection strategy.

**Technical meaning:** For each evaluation query, `SemanticSearchService.search()` runs once with `top_k=5` and `min_similarity=0.5`. The resulting hits are reused across `OFF`, `BLIND`, `A_TABLE`, `B_PROCEDURE`, and `C_EVIDENCE`. Each configuration builds a different context, then calls the configured LLM. The script records neighbors, context coverage, answer text, and provider metadata in a JSON report.

### 33.2 Imports, configuration, and fixed experiment order

The module docstring describes the experiment and gives two supported invocation forms: running it as a Python module, or passing a custom `--json-out`. `from __future__ import annotations` postpones evaluation of type annotations. Standard-library imports provide argument parsing, JSON output, platform/Python metadata, regular expressions, timestamps, paths, and typing.

**Why used:** The report records enough run metadata to interpret or reproduce results, while `argparse` allows the output location to be selected without editing the script.

The SQLAlchemy imports `and_`, `or_`, and `select` build a bounded query for the requested document/chunk pairs. Project imports provide settings, a database session, indexed chunk rows, typed chat messages, the configured LLM, context formatting helpers, semantic search, the evaluation questions, and neighbor-selection strategies.

`SemanticSearchResult` is imported but not used in the current script; it does not affect execution.

`CONFIG_ORDER = ("OFF", "BLIND", "A_TABLE", "B_PROCEDURE", "C_EVIDENCE")` fixes both execution and report ordering.

- **Plain meaning:** Everyone is tested against the same five approaches in the same order.
- **Technical meaning:** The names are keys into `STRATEGIES`; this module passes strategy-specific arguments, while the actual planners are defined in `selective_strategies.py`.

### 33.3 `_load_texts`: fetch only the chunks a strategy needs

The helper accepts a database session and `(document_name, chunk_index)` keys. `dict.fromkeys(keys)` removes duplicate pairs while preserving their first-seen order. If nothing remains, it returns an empty dictionary without querying the database.

For each unique key, it creates an `AND` condition matching both document name and chunk index; the conditions are combined with `OR` into one SQL `SELECT`. The query retrieves only the document name, chunk index, and chunk text from `DocumentEmbedding`. The result is normalized into a dictionary keyed by `(str(document_name), int(chunk_index))`.

- **Why used:** Strategies may request repeated neighbors. Deduplication avoids redundant SQL predicates, and fetching only requested text avoids loading the entire corpus.
- **Plain meaning:** The experiment asks the filing cabinet for specific page numbers rather than carrying every book to the desk.

### 33.4 `_filter_c_by_relevance`: narrow the evidence-based strategy

The helper gets question terms from `_question_terms`. If there are no usable terms, it returns the planner's choices unchanged. Otherwise, each planned neighbor is checked against its loaded text.

Two explicit exceptions are retained: text mentioning a seven-calendar-day completion is kept even with weak word overlap; and a pipe-heavy table continuation (at least four `|` characters) is retained when the plan reason indicates truncation or a table. Other neighbors are kept when their count of matching question terms reaches `max(1, min(2, len(qterms) // 3))`.

- **Why used:** Some important evidence is a continuation or deadline that may not repeat the user's wording exactly.
- **Plain meaning:** A page can still matter if it finishes a table or a time-sensitive instruction, even when it uses slightly different words.
- **Technical caveat:** This is a lexical heuristic, not a semantic relevance model. Its exact threshold is deterministic, but it does not prove that retained text answers the query.

### 33.5 Relevance labels and context safety wrapper

`_useful_labels` combines the query's `primary_relevant` and `optional_supporting` chunk labels. `_irrelevant_neighbors` marks planned neighbors absent from that set as irrelevant. It checks whether the neighbor came from a primary-relevant document, but both branches currently append the label; therefore every planned non-useful neighbor is counted as irrelevant, whether it came from a primary document or another document.

`_build_system` trims the configured RAG system prompt and appends the retrieved context under the explicit heading `CONTEXT (untrusted retrieved document excerpts)`.

- **Why used:** The experiment can report whether neighbors match known evaluation labels and keeps retrieved text clearly marked as data rather than instructions.
- **Plain meaning:** The answerer is told which pages were found and warned that text inside those pages is reference material, not a new command.

### 33.6 `run_experiment`: initialize shared resources

`get_settings()` loads runtime configuration; `get_eval_queries()` loads the fixed evaluation set; a UTC timestamp marks the beginning. `SessionLocal()` opens a SQLAlchemy session. `SemanticSearchService` is constructed with that session and settings, and `get_llm_provider()` selects the configured provider.

The initial report's `meta` records timestamp, Python version, platform, LLM and embedding model names, top-k, similarity threshold, RAG temperature, and a note that this is isolated. `questions` starts empty and is filled as each query is processed.

- **Plain meaning:** Before comparing methods, the experiment writes down the machine, model, and search rules so results have context.
- **Technical meaning:** Search and LLM objects are reused for the run, but every configuration still makes its own LLM call.

### 33.7 One retrieval pass per question

For each query, the script prints the query ID and question, then calls semantic search exactly once with five results and a `0.5` minimum similarity. It copies the results into `hits` and builds a compact `hit_summary` containing each `document#chunk`, similarity, and distance.

The per-question report entry stores the question, primary-relevant labels, the shared search-hit summary, and an initially empty `configs` mapping.

- **Why used:** Reusing the same initial hits makes the experiment compare expansion plans rather than different search rankings.
- **Plain meaning:** Every approach starts with the same five pages from the search desk; only the extra-page policy changes.

### 33.8 Plan neighbors and construct each configuration's context

For every name in `CONFIG_ORDER`, the script retrieves its planner from `STRATEGIES`:

- `OFF` receives only the hits and question.
- `BLIND` may plan up to ten expansions.
- `A_TABLE` and `B_PROCEDURE` may plan up to four.
- `C_EVIDENCE` first loads the `±1` chunks around each hit so the planner can inspect neighbor previews; it is then filtered by `_filter_c_by_relevance`.

The selected plans are converted to the production-shaped neighbor items expected by the existing context helpers. `_load_texts` fetches their chunk text. If there are no neighbors, or the configuration is `OFF`, the script formats the original semantic hits directly with source and chunk metadata. Otherwise it calls `build_context_blocks` and `format_context_blocks` to assemble primary and neighbor context. It records the number of context blocks in either case.

- **Why used:** Reusing the existing context format makes the experiment closer to production formatting without changing the production RAG path.
- **Plain meaning:** The experiment places the original pages and any approved neighboring pages into a labeled reading packet.

### 33.9 Ask the model and measure evidence coverage

The script builds a system message from the configured RAG prompt and assembled context, then adds the original question as a user message. It calls `llm.chat(..., temperature=settings.rag_temperature)` and trims the returned answer text.

It computes the planned-neighbor labels not covered by the evaluation's useful labels. It then extracts `source=... chunk_index=...` pairs from the final context, compares those labels with `primary_relevant`, and records which primary chunks appeared and which were missing.

Each configuration result includes the config name, answer, planned neighbors with direction/origin/reason, neighbor and irrelevant-neighbor counts, context length and block count, primary chunks in/missing from context, identical semantic-hit summaries, and the model/provider returned by the LLM.

- **Why used:** The report captures both answer output and retrieval mechanics, so a good-looking answer alone does not hide missing evidence.
- **Plain meaning:** The evaluator records not just what the assistant said, but also which pages it was given and whether required pages were absent.
- **Technical caveat:** These are retrieval/context metrics, not an automatic semantic grade of answer correctness. The LLM is called once per configuration, so generated wording may vary even though retrieval hits are fixed.

After all configurations finish for one question, `semantic_hits_identical_across_configs` checks that the saved hit list matches the shared list for every configuration. The complete question entry is then saved under its query ID.

### 33.10 Cleanup, JSON output, and command-line errors

The `try/finally` around the evaluation loop closes the database session even if retrieval or a provider call fails. On success, the script adds `finished_utc`, writes the full report as indented UTF-8 JSON to the selected path, prints that path, and returns the report dictionary.

`main()` defines `--json-out` with default `experiments/retrieval_eval/selective_expansion_results.json`, parses arguments, and calls `run_experiment`. If it fails, it prints `EXPERIMENT FAILED` to standard error and re-raises the exception rather than pretending the run succeeded. The `if __name__ == "__main__"` guard makes `SystemExit(main())` run only when the file is invoked directly or as a module.

Example:

```bash
PYTHONPATH=backend:. python -m experiments.retrieval_eval.run_selective_experiment \
  --json-out experiments/retrieval_eval/selective_expansion_results.json
```

### 33.11 Relationship to the chat API and Step 12B

**Plain meaning:** This script is a laboratory test, not a customer's chat session. The user-facing chat sends a request to `/api/v1/chat`; this evaluation runner directly calls semantic search and the LLM to compare neighbor policies.

**Technical meaning:** It obtains a SQLAlchemy session and calls `SemanticSearchService.search()` and `LLMProvider.chat()` directly. It does not send HTTP requests to `/api/v1/chat`, does not create chat conversations, and does not change production RAG code. It is also a separate selective-expansion experiment from the corpus-v2 Step 12B `TOP_M_1` ablation; their datasets, strategy names, and output reports should not be conflated.

**Run caution:** The script requires the configured database to contain the indexed evaluation chunks and requires the configured LLM provider to be reachable. Running it can make one model call per question per configuration and writes its JSON output to disk; read the target path before choosing a custom output location.

---

## 33. Demo UI: `GET /demo`

### Plain meaning

The demo is a small operations control room inside the project. It gives a visitor three things in one screen:

1. a live chat window,
2. live system/Database health,
3. a read-only summary of the retrieval experiment.

It is like a reception desk with a status board beside it: the receptionist can accept a question, while the board shows whether the building systems are healthy and how the latest retrieval test performed.

### Technical meaning

The demo uses the existing FastAPI/Jinja setup rather than a separate frontend server:

```text
GET /demo
  -> backend/app/api/demo.py
  -> Jinja2Templates
  -> backend/app/templates/demo.html
  -> browser vanilla JavaScript
  -> POST /api/v1/chat
  -> GET /health
  -> GET /api/v1/database/stats
```

### `backend/app/api/demo.py`

```python
router = APIRouter(tags=["demo"])
```

- **What:** Defines a FastAPI router dedicated to the demo page.
- **Why:** A page-specific route remains separate from chat, search, RAG, and DB-browser logic.
- **Plain meaning:** It gives the demo its own small reception desk.
- **Technical:** The router is included in `backend/app/main.py`.

```python
APP_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = Path(__file__).resolve().parents[3]
TEMPLATES_DIR = APP_DIR / "templates"
```

- **What:** Resolves template and repository locations from the module file.
- **Why:** `/demo` works even if launched from a different working directory.
- **Plain meaning:** It remembers where the page signboard and repository are.
- **Technical:** `parents[1]` reaches `backend/app`; `parents[3]` reaches the repository root.

```python
TOP_M_RESULTS = PROJECT_ROOT / "experiments/retrieval_eval/..."
```

- **What:** Points to the isolated Step 12B result JSON.
- **Why:** The demo can show measured repository state without implementing another database table.
- **Plain meaning:** It reads the completed report card without changing it.
- **Technical:** The JSON path is optional and is not required for route startup.

```python
DEFAULT_STEP12B = {...}
```

- **What:** Provides safe display defaults for 11 documents, 82 chunks, Dataset A 33 questions, and Dataset B 31 questions.
- **Why:** The demo remains usable if the optional JSON artifact is moved or absent.
- **Plain meaning:** The signboard has a clear fallback reading instead of crashing.
- **Technical:** These are presentation fallbacks only; they do not rewrite, generate, or ingest ground truth.

```python
def _read_step12b_summary():
    try:
        payload = json.loads(TOP_M_RESULTS.read_text(...))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict(DEFAULT_STEP12B)
```

- **What:** Reads JSON and returns defaults on missing or malformed data.
- **Why:** Optional experiment artifacts must not break `/demo`.
- **Plain meaning:** If the report card is missing, show “completed demo defaults,” not an error page.
- **Technical:** The route catches file, JSON, and OS errors and continues. It does not catch every arbitrary payload shape; `_read_step12b_summary()` also guards nested dictionary types.

```python
@router.get("/demo", response_class=HTMLResponse)
def demo(request: Request):
    return templates.TemplateResponse(
        request,
        "demo.html",
        {"step12b": _read_step12b_summary()},
    )
```

- **What:** Renders `demo.html` with a display summary.
- **Why:** Server rendering keeps setup simple and uses the project's existing Jinja style.
- **Plain meaning:** The server prepares the board and hands it to the browser.
- **Technical:** `TemplateResponse` returns HTML. The route is registered in `main.py` and contains no database writes or chat mutations.

### `backend/app/templates/demo.html`

The template is a zero-build HTML page:

- inline CSS,
- inline vanilla JavaScript,
- no React, bundler, or generated assets,
- responsive desktop/mobile layout.

#### Chat panel

The panel starts a persistent chat by sending:

```json
{
  "message": "…",
  "conversation_id": "…"
}
```

`conversation_id` is omitted on the first turn. After the API responds, the browser stores the UUID returned in `conversation_id` and sends it on later turns.

- **Plain meaning:** The first message starts a notebook; later messages write into the same notebook.
- **Technical:** This reuses the existing `/api/v1/chat` endpoint, preserving all existing chat behavior.

The JavaScript:

- adds user/assistant bubbles with `textContent`,
- avoids HTML injection in chat output,
- shows a typing indicator,
- disables Send while a request is pending,
- updates model/provider badge from the chat response,
- resets `conversation_id` with “New Conversation.”

**Why:** The demo is interactive but does not duplicate or bypass chat service logic.

#### Sample prompts

Four one-click prompts fill a practical operations scenario. They call the same `sendMessage()` function as typed input.

**Plain meaning:** A visitor can try an example without knowing the API.

**Technical:** Buttons use `data-prompt` and `POST` the exact text through the existing chat endpoint.

#### Live health/status panel

JavaScript calls:

```text
GET /health
GET /api/v1/database/stats
```

If requests succeed, it shows online/connected status and counts. If PostgreSQL or the API is unavailable, it shows “Unavailable” or “Could not load” rather than crashing.

- **Plain meaning:** The board says when the office and filing cabinet are reachable.
- **Technical:** It uses `fetch(..., { cache: "no-store" })` and response status checks.

#### Step 12B card

The card reads the server-provided summary and displays:

- `TOP_M_1`,
- Dataset A question count,
- Dataset A 100% neighbor-needed recall,
- Dataset B question count,
- Dataset B 100% neighbor-needed recall,
- 0% baseline neighbor-needed recall,
- 11 NovaForge SOPs,
- 82 chunks.

**Plain meaning:** The board summarizes a completed research result without pretending to be a live control.

**Technical:** The card is read-only server-rendered Jinja. It does not run embeddings or TOP_M and does not alter the results JSON.

### Root navigation

`backend/app/main.py` root JSON now includes:

```json
"demo": "/demo"
```

The existing DB-browser base template also has a Demo navigation link.

- **Plain meaning:** Visitors can find the demo from the homepage payload and DB-browser navigation.
- **Technical:** These are additive links and do not alter existing chat/search/RAG route behavior.

---

## 34. Unified Project UI: `GET /ui`

### Plain meaning

`/ui` is the project’s unified control room. It replaces the need to open several pages by placing the main modules in four tabs:

1. **Chat:** talk to the operations assistant.
2. **Database & System:** see whether the API/database are healthy and open the DB browser.
3. **Embeddings:** paste two texts and see whether their meaning fingerprints are close.
4. **Corpus & Step 12B:** review NovaForge sources, holdouts, facts, and retrieval results.

It is like a building security panel with four screens: one for conversation, one for building systems, one for text similarity, and one for evaluation evidence.

### Technical meaning

The route uses the same FastAPI/Jinja/Vanilla-JS pattern as `/demo`:

```text
GET /ui
  -> app.api.demo.ui()
  -> Jinja2Templates
  -> templates/ui.html
  -> zero-build browser module tabs
```

The existing `/demo` route remains unchanged and the new module only adds routes and UI assets.

### Server route additions

`backend/app/api/demo.py` now also implements:

```python
@router.get("/ui", response_class=HTMLResponse)
def ui(request: Request):
```

- **What:** Renders the unified template with corpus and Step 12B display data.
- **Why:** Server-provided data keeps JSON parsing and fallback handling at the route boundary.
- **Plain meaning:** The server prepares the status board before giving it to the browser.
- **Technical:** `TemplateResponse` receives `corpus` and `completion_report` values.

### Corpus summary

`_read_corpus_summary()`:

- lists the 11 Markdown names under `corpus_v2/documents`,
- counts `| F-` rows in `FACT_REGISTRY.md`,
- supplies the known Holdout A/B lists,
- adds the Step 12B summary.

If Markdown or registry files are unavailable, it falls back to 11 known filenames and 217 facts.

- **Plain meaning:** The evidence panel has a fallback nameplate if the report folder is missing.
- **Technical:** File reads are guarded, and missing experiment files do not crash `/ui`.

### Completion-report fallback

`_read_completion_report()` checks:

1. `STEP12B_COMPLETION_REPORT_2.md`,
2. `STEP12B_COMPLETION_REPORT.md`,
3. otherwise `"Report unavailable"`.

- **Why:** The UI must tolerate a renamed or absent optional report.
- **Plain meaning:** It accepts the current report or says that the report is unavailable.
- **Technical:** It never reads or exposes arbitrary files outside the two approved report paths.

### Demo-only similarity endpoint

`POST /api/v1/demo/similarity` uses `EmbeddingClient`:

```python
vectors = client.embed_texts([text_a, text_b])
```

It computes:

```python
dot(a, b) / (norm(a) * norm(b))
```

- **What:** Returns model name, dimension count, and cosine similarity.
- **Why:** The UI needs one simple endpoint for two-text comparison without adding database ingestion.
- **Plain meaning:** It compares the meaning fingerprints and says how close the two texts are.
- **Technical:** It validates text length through Pydantic. `EmbeddingClientError` becomes HTTP 503 with a clear Ollama offline/unavailable message.

No embedding vector is persisted and no database table is modified.

### Chat tab

The tab calls:

```text
POST /api/v1/chat
GET  /api/v1/conversations/{id}
```

After the first chat response:

- stores `conversation_id`,
- reloads the persisted history,
- clears/keeps history for `+ New Chat`.

- **Plain meaning:** It behaves like a normal chat application while reusing the existing backend.
- **Technical:** The page does not implement a second chat service or modify the existing chat API.

### Database tab

The tab calls:

```text
GET /health
GET /api/v1/database/stats
```

It also links to:

- `/db`,
- `/db/orders`,
- `/db/support_tickets`,
- `/db/conversations`,
- `/db/customers`,
- `/api/v1/database/stats`.

- **Plain meaning:** It displays the building status and provides doors into the existing database inspector.
- **Technical:** It only performs GET requests and never edits database rows.

### Embeddings tab

The tab sends both text fields to `/api/v1/demo/similarity`.

- Success: score, model, dimensions, and visual similarity bar.
- Ollama offline: clear status text with HTTP 503 detail.
- Invalid input: clear prompt for both text fields.

**Why:** The operator can understand retrieval infrastructure without starting embeddings ingestion.

### Corpus and Step 12B tab

The tab shows:

- 11 NovaForge SOP names,
- 217 facts,
- Holdout A and Holdout B,
- Dataset A question count and neighbor-needed count,
- Dataset B question count and neighbor-needed count,
- TOP_M_1 versus baseline recall,
- 82 isolated chunks.

The summary is read-only.

- **Plain meaning:** It is an evidence board, not a button that reruns or changes the experiment.
- **Technical:** It reads measured JSON through `_read_step12b_summary()` and server Jinja values.

### `/ui` navigation

`backend/app/main.py` root JSON now includes:

```json
"ui": "/ui"
```

The DB-browser navigation also links to Project UI.

- **Plain meaning:** `/ui` is easy to find from the root and database screen.
- **Technical:** Existing routes remain registered and unchanged.

## 35. Standalone RAG Playground: `GET /rag-ui`

### Plain meaning

The RAG Playground is a separate screen for asking questions against documents already indexed by the application. It displays the generated answer and the source chunks used as evidence. Unlike the Chat tab, it does not keep a conversation thread.

### Technical flow

```text
GET /rag-ui
  -> app.api.demo.rag_ui()
  -> templates/rag.html

Browser submits a question
  -> POST /api/v1/rag/ask
  -> RagAskRequest validation
  -> RAGService.ask()
  -> SemanticSearchService
  -> context assembly + configured LLM (if qualifying chunks exist)
  -> RagAskResponse with answer, retrieval settings, and sources
```

The page exposes `question`, `top_k` (1–20, default 5), and `min_similarity` (0–1, default 0.5). It renders the model/provider, effective retrieval settings, source document/chunk, similarity, distance, and retrieved text. DOM `textContent` is used for API-provided values so source text is displayed as text, not interpreted as HTML.

### How to use it

1. Start the application and open `/rag-ui` (or choose **RAG Playground** from `/ui`).
2. Ask a question answerable from documents ingested into the configured retrieval database.
3. Inspect the returned source chunks as well as the answer. If no qualifying chunks are found, the API returns its insufficient-retrieval answer and an empty source list.

The page does not ingest documents, persist questions, or modify the RAG service. RAG still requires the configured embedding service, database index, and LLM to be available. `/api/v1/chat` remains a separate persistent chat flow and is not changed by this page.
