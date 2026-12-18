#!/usr/bin/env python3
"""Embed corpus_v2 into an isolated evaluation index (no database writes)."""

from __future__ import annotations

import argparse
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[3]
CORPUS_DOCS = ROOT / "experiments/retrieval_eval/corpus_v2/documents"
OUT_DIR = ROOT / "experiments/retrieval_eval/step12b_primary_chunk_scope/index"
INDEX_FILE = OUT_DIR / "corpus_v2_index.json"
CHUNK_SIZE = 500
CHUNK_OVERLAP = 100
EMBEDDING_MODEL = "nomic-embed-text"


def chunk_text(text: str, document_name: str) -> list[dict]:
    chunks = []
    start = 0
    index = 0
    step = CHUNK_SIZE - CHUNK_OVERLAP
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        piece = text[start:end]
        chunks.append({
            "document_name": document_name,
            "chunk_index": index,
            "chunk_text": piece,
            "character_count": len(piece),
        })
        index += 1
        if end >= len(text):
            break
        start += step
    return chunks


def embed(text: str, client: httpx.Client, base_url: str) -> list[float]:
    response = client.post(
        f"{base_url.rstrip('/')}/api/embeddings",
        json={"model": EMBEDDING_MODEL, "prompt": text},
    )
    response.raise_for_status()
    vector = response.json().get("embedding")
    if not isinstance(vector, list) or len(vector) != 768:
        raise RuntimeError(
            f"Invalid embedding dimension: {len(vector) if isinstance(vector, list) else 'missing'}"
        )
    return [float(value) for value in vector]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    if not CORPUS_DOCS.is_dir():
        raise RuntimeError(f"Corpus directory missing: {CORPUS_DOCS}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if INDEX_FILE.exists() and not args.force:
        print(f"Index already exists: {INDEX_FILE}")
        print("Use --force to rebuild.")
        return 0

    chunks = []
    for path in sorted(CORPUS_DOCS.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        chunks.extend(chunk_text(text, path.name))

    cache = {}
    with httpx.Client(timeout=120.0) as client:
        health = client.get(f"{args.ollama_url.rstrip('/')}/api/tags")
        health.raise_for_status()
        for chunk in chunks:
            key = chunk["chunk_text"]
            if key not in cache:
                cache[key] = embed(key, client, args.ollama_url)
            chunk["embedding"] = cache[key]

    report = {
        "corpus": str(CORPUS_DOCS),
        "embedding_model": EMBEDDING_MODEL,
        "embedding_dimensions": 768,
        "chunk_size": CHUNK_SIZE,
        "chunk_overlap": CHUNK_OVERLAP,
        "documents": sorted({chunk["document_name"] for chunk in chunks}),
        "document_count": len({chunk["document_name"] for chunk in chunks}),
        "chunk_count": len(chunks),
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "chunks": chunks,
    }
    INDEX_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        f"Wrote isolated index: {INDEX_FILE} "
        f"(documents={report['document_count']}, chunks={report['chunk_count']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
