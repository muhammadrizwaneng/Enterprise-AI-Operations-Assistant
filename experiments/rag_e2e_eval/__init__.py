"""Isolated RAG end-to-end evaluation harness.

Does not modify production prompts, configuration, ingestion, or APIs.
Default pytest uses mocks only. Live PostgreSQL/Ollama runs are opt-in.
"""

from experiments.rag_e2e_eval.dataset import EVAL_ITEMS, load_eval_items

__all__ = ["EVAL_ITEMS", "load_eval_items"]
