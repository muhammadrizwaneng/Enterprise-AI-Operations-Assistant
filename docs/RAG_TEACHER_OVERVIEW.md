# Retrieval-Augmented Generation (RAG): Teacher Overview

## Project summary

This project includes a document-grounded question-answering flow. A user asks a question in the RAG Playground; the application searches document chunks that were indexed earlier, gives relevant evidence to a language model, and returns an answer with source passages.

The key idea is that the model is not expected to answer policy questions from memory alone. The application first retrieves relevant text from its document database and supplies that text as context.

## Two models and their roles

The default local setup uses Ollama:

- **`nomic-embed-text`** creates numerical embeddings for document chunks during ingestion and for the user's question during a RAG request. Its configured embedding size is 768 dimensions. It finds text with similar meaning; it does not write the final answer.
- **`llama3.2`** generates the answer after receiving the question and retrieved context.

The embedding model and the answer-generation model have different jobs. The default configuration uses the local Ollama service; environment settings can select a different supported language-model provider.

## End-to-end flow

```text
DOCUMENT PREPARATION (before the user asks a question)
Policy documents
  -> split into smaller text chunks
  -> create an embedding for each chunk
  -> store chunk text + embedding in PostgreSQL/pgvector

QUESTION ANSWERING (when the user submits a question)
RAG Playground
  -> POST /api/v1/rag/ask
  -> validate question and retrieval settings
  -> embed the question with nomic-embed-text
  -> rank stored chunks using cosine similarity
  -> optionally add adjacent chunks to the model context
  -> send question + evidence context to llama3.2
  -> return answer + retrieved source details to the browser
```

### 1. Documents are prepared ahead of time

Documents such as refund, delivery, and customer-support policies are divided into chunks. The embedding model converts each chunk into a vector, and the application stores the vector with its original text and document name.

This work happens through document ingestion, not every time a user asks a question. If a document changes, its indexed chunks need to be updated through ingestion before RAG can use the new content.

### 2. The browser sends the RAG request

The separate RAG Playground sends a JSON request to:

```http
POST /api/v1/rag/ask
Content-Type: application/json
```

It includes:

- `question`: the user's question;
- `top_k`: maximum number of matching chunks to retrieve (default 5);
- `min_similarity`: minimum similarity threshold (default 0.5, range 0–1).

The request is validated before retrieval. Invalid values are rejected instead of being silently accepted.

### 3. The question is embedded and matching chunks are retrieved

The application creates an embedding for the question. PostgreSQL/pgvector compares it with stored document embeddings using cosine distance, orders the closest matches first, applies the similarity threshold, and returns up to `top_k` chunks.

This is semantic vector search. The current RAG request does **not** implement BM25 keyword search, hybrid BM25-plus-vector search, or a separate reranker.

### 4. Context is assembled for the language model

When matching chunks exist, the application places their text into a clearly marked context section alongside the original question. Same-document neighboring chunks may also be added to the model's context when neighbor expansion is enabled. These neighbors can provide surrounding information; they do not rerank the original search results.

The configured RAG instructions tell the language model to use the provided evidence, avoid inventing company facts, and say when evidence is insufficient.

### 5. The answer and sources are returned

The API response includes the answer, model/provider details, the retrieval settings used, and the original ranked source chunks. The RAG Playground displays these so the user can inspect which passages support the answer.

If no chunks meet the retrieval threshold, the application returns an insufficient-evidence response and does not ask the language model to generate an answer from missing context.

## Worked example: refund question

### User question

> According to the Refund Policy, within what period can a customer request a refund for a delivered standard physical product?

### Example request

```json
{
  "question": "According to the Refund Policy, within what period can a customer request a refund for a delivered standard physical product?",
  "top_k": 5,
  "min_similarity": 0.5
}
```

### What the system does

1. Embeds the question.
2. Finds matching chunks from the documents already indexed in the configured database.
3. Supplies the matching policy evidence to `llama3.2`.
4. Returns the generated response and the source chunk information.

### Example of an evidence-based answer

> Standard physical products may be refunded if the request is submitted within 30 calendar days of delivery. Delivered orders are subject to inspection.

The relevant evidence is in the Refund Policy's **Eligibility Window** and **Order Status Rules** sections. This example assumes that the current Refund Policy has been ingested into the database and that retrieval returns the relevant chunks. The actual source chunk index and similarity score depend on the stored index and runtime search results.

## Important distinction: RAG is not normal chat

The normal Chat tab and the RAG Playground are separate flows:

- **Normal chat** uses `POST /api/v1/chat` and stores conversation history. It does not automatically search policy documents.
- **RAG Playground** uses `POST /api/v1/rag/ask`, retrieves document evidence, and is stateless: it does not store a chat conversation.

## Scope and limitations to explain

- The documents must already be ingested into the database used by the RAG service. A document file existing in the project does not by itself guarantee that it is indexed.
- The corpus-v2 Step 12B evaluation index is isolated evaluation data; it is not automatically added to the production RAG database.
- The current RAG retrieval method uses cosine-similarity vector search. BM25, hybrid search, and reranking are not part of this request flow.
- Step 12B's `TOP_M` neighbor experiment is an evaluation experiment, separate from a normal RAG request.
- RAG provides evidence to the language model, but users should still inspect the returned source passages.
- The default models are `nomic-embed-text` for embeddings and `llama3.2` for answer generation through local Ollama. Environment configuration may change the provider or model.

## Short presentation version

> “We prepare documents before users ask questions: split them into chunks, embed them with `nomic-embed-text`, and store the text and vectors in PostgreSQL with pgvector. At question time, the RAG API embeds only the question, retrieves the closest document chunks using cosine similarity, and gives those passages plus the question to `llama3.2`. The API returns the answer together with its source chunks. If retrieval finds no qualifying evidence, it returns an insufficient-information response instead. In the current implementation, retrieval is vector-based; BM25 and reranking are not included.”
