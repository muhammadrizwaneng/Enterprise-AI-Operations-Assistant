# RAG Request Flow: API Calls and What Happens

This guide follows one question from the RAG Playground through the backend, retrieval database, embedding provider, language model, and back to the browser.

## 1. The calls involved

There are two different kinds of calls. Keeping them separate makes it easier to understand the flow:

1. **Browser to this application:** `POST /api/v1/rag/ask`
2. **Application to providers, as needed:**
   - Embedding provider: `POST {OLLAMA_BASE_URL}/api/embeddings` (the default is local Ollama and `nomic-embed-text`).
   - Answer model: `POST {OLLAMA_BASE_URL}/api/chat` when Ollama is configured, or the configured OpenAI-compatible `/chat/completions` endpoint when that provider is selected.

The backend calls its `SemanticSearchService` directly; it does not make an HTTP request to `/api/v1/search/semantic`. It also does not call `/api/v1/chat`.

## 2. End-to-end map

```text
Browser at /rag-ui
  -> POST /api/v1/rag/ask {question, top_k, min_similarity}
  -> FastAPI validates RagAskRequest and opens a database session
  -> RAGService validates values and calls SemanticSearchService
  -> EmbeddingClient embeds the question through the configured embedding service
  -> PostgreSQL/pgvector ranks rows from document_embeddings
  -> no qualifying hits? return an insufficient-evidence answer; do not call the LLM
  -> otherwise optionally load adjacent chunks for LLM context
  -> configured LLM receives system instructions + retrieved context + question
  -> API returns answer, retrieval settings, model/provider, and original ranked sources
  -> browser displays the answer and source chunks
```

**Plain-language analogy:** The API is the librarian's request desk. The embedding service turns the question into a searchable fingerprint. The database finds the closest indexed passages. The model reads those passages and writes a response. The UI shows both the answer and the passages so the reader can check the evidence.

## 3. Browser request

The RAG Playground page is served by `GET /rag-ui`. When the user submits a question, its JavaScript sends a same-origin JSON request:

```http
POST /api/v1/rag/ask
Content-Type: application/json
```

Example request:

```json
{
  "question": "What steps does the indexed procedure require before escalation?",
  "top_k": 5,
  "min_similarity": 0.5
}
```

`top_k` is the maximum number of matching chunks to retrieve (1–20). `min_similarity` is a cosine-similarity cutoff between 0 and 1. The defaults are 5 and 0.5. A higher cutoff is stricter and may return fewer or no sources; a lower cutoff may admit less-related chunks.

The browser disables the submit button while waiting, displays API errors explicitly, and creates answer/source elements using `textContent`. Retrieved document text is displayed as text, not treated as executable HTML.

## 4. FastAPI route and request validation

`backend/app/api/rag.py` registers `POST /api/v1/rag/ask`. The router uses `Depends(get_db)` to obtain a SQLAlchemy `Session`. FastAPI validates the JSON against `RagAskRequest` before calling the route:

- `question`: 1–4000 characters and not whitespace-only;
- `top_k`: integer from 1 to 20;
- `min_similarity`: number from 0 to 1.

If a value is invalid, FastAPI returns HTTP 422 and does not run retrieval. `get_db()` closes the session in a `finally` block after the request, including when a later operation fails.

The endpoint constructs `RAGService` with the session and calls `ask(question, top_k, min_similarity)`. This endpoint is stateless: it does not create a conversation or save the question or answer in chat history.

## 5. Query embedding

`RAGService.ask()` trims and validates the question and resolves the effective retrieval settings. It calls `SemanticSearchService.search()` directly in Python.

`SemanticSearchService` asks `EmbeddingClient` to embed the question. By default, `EmbeddingClient` posts the question to the configured Ollama base URL's `/api/embeddings` endpoint with the configured embedding model (`nomic-embed-text` by default). The expected vector has 768 dimensions. The service rejects an empty or wrong-sized vector rather than searching with invalid data.

**Plain meaning:** The question is converted to a numerical fingerprint so the database can compare its meaning with fingerprints stored for document passages.

## 6. Database retrieval and ranking

`SemanticSearchService` performs a read-only ranked query against the `document_embeddings` table. Each row represents an ingested document chunk and contains its name, chunk index, text, metadata, and vector.

The query:

1. computes pgvector cosine distance between the question vector and stored vectors;
2. when `min_similarity > 0`, filters to distance `<= 1 - min_similarity`;
3. sorts by ascending distance (closest first);
4. limits the result to `top_k`.

The service reports `similarity = 1 - distance`. This is semantic retrieval, not a keyword-only search. The endpoint only searches documents whose chunks have already been ingested into this configured database.

## 7. No-result path

If no chunks pass the retrieval threshold, `RAGService` returns a normal response with the configured insufficient-retrieval message, an empty `sources` list, and the effective retrieval settings. It does **not** call the language model in this case.

The UI shows that no qualifying chunks were returned. This can mean the question did not match the indexed content, the cutoff was too strict, or the expected documents were not ingested into this database.

## 8. Context assembly when chunks are found

For each retrieved hit, the service prepares source attribution from the original ranked hit. If same-document neighbor expansion is enabled, it may load nearby chunks (by default a `±1` window, with a configured maximum) to give the model surrounding context.

Neighbor expansion affects the context sent to the model only. It does not rerank semantic hits, and added neighbors are not presented as original ranked search sources in the API response.

The service builds two model messages:

1. A system message containing the configured RAG instructions and a section marked `CONTEXT (untrusted retrieved document excerpts)`.
2. A user message containing the original question.

The configured RAG instructions tell the model to answer only from the provided context, avoid inventing company facts, treat retrieved text as untrusted data rather than instructions, and say when evidence is insufficient or only partially answers a question.

## 9. Answer generation and provider calls

`get_llm_provider()` selects the provider from application settings. The default configuration is Ollama with `llama3.2`; deployments can select the supported OpenAI-compatible provider if configured.

- With Ollama, `OllamaProvider` posts the messages to `{OLLAMA_BASE_URL}/api/chat`, with `stream: false` and the configured RAG temperature (default 0.2).
- With the OpenAI-compatible provider, the provider posts messages to its configured base URL's `/chat/completions` endpoint. Credentials come from configuration/environment, not from the browser.

This provider request is made by the backend only when retrieval produced at least one qualifying hit. The browser never calls Ollama directly.

## 10. Response shown in the UI

The API response follows `RagAskResponse` and contains:

- `question`: the cleaned question;
- `answer`: the generated answer or insufficient-retrieval message;
- `model` and `provider`: the model/provider used (empty when no model call was needed);
- `retrieval`: effective `top_k` and `min_similarity`;
- `sources`: original ranked hits, each with `document_name`, `chunk_index`, `similarity`, `distance`, and `chunk_text`.

The RAG Playground displays the answer, model/provider, retrieval settings, number of sources, and the text and scores of each returned source. Always inspect the sources; the API cannot guarantee an answer is correct merely because similar passages were found.

## 11. Errors and operational requirements

- Invalid request fields: HTTP 422.
- Embedding provider unavailable or invalid embedding: semantic-search error (normally HTTP 502).
- Database retrieval failure: HTTP 500.
- LLM unavailable, timed out, or returned no usable answer: mapped RAG error (commonly HTTP 503/504/502 depending on the cause).
- Unexpected route-level failure: HTTP 500 with a generic `RAG request failed` response; detailed exception is logged server-side.

RAG needs the configured database and `document_embeddings` data, an available embedding provider, and—when hits exist—an available configured LLM. The corpus-v2 Step 12B JSON index is an isolated evaluation artifact; it is **not automatically** ingested into the production RAG database.

## 12. Source files to follow

- `backend/app/templates/rag.html`: question form, request fields, error display, answer and source rendering.
- `backend/app/api/rag.py`: HTTP endpoint and database dependency.
- `backend/app/schemas/rag.py`: request validation and response data shapes.
- `backend/app/services/rag.py`: orchestration, context, abstention, and source attribution.
- `backend/app/services/semantic_search.py`: embedding the query and ranking database chunks.
- `backend/app/services/embedding_client.py`: embedding provider HTTP request.
- `backend/app/models/document_embedding.py`: indexed chunk storage model.
- `backend/app/services/llm/factory.py`: configured LLM provider selection.
- `backend/app/services/llm/ollama.py`: Ollama chat HTTP request.
- `backend/app/services/llm/openai_compatible.py`: optional compatible chat endpoint.
