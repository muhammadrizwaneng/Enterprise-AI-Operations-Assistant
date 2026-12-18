"""Read-only demo UI for the Enterprise AI Operations Assistant."""

from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.services.embedding_client import EmbeddingClient, EmbeddingClientError

router = APIRouter(tags=["demo"])

APP_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = Path(__file__).resolve().parents[3]
TEMPLATES_DIR = APP_DIR / "templates"
TOP_M_RESULTS = (
    PROJECT_ROOT
    / "experiments/retrieval_eval/step12b_primary_chunk_scope/results"
    / "top_m_ablation_results.json"
)
CORPUS_DOCS = PROJECT_ROOT / "experiments/retrieval_eval/corpus_v2/documents"
FACT_REGISTRY = PROJECT_ROOT / "experiments/retrieval_eval/corpus_v2/FACT_REGISTRY.md"
COMPLETION_REPORTS = (
    PROJECT_ROOT / "experiments/retrieval_eval/STEP12B_COMPLETION_REPORT_2.md",
    PROJECT_ROOT / "experiments/retrieval_eval/STEP12B_COMPLETION_REPORT.md",
)
PROJECT_GUIDE = PROJECT_ROOT / "docs/FULL_LINE_BY_LINE_GUIDE_NON_TECH_AND_TECH.md"
RAG_FLOW_GUIDE = PROJECT_ROOT / "docs/RAG_REQUEST_FLOW_GUIDE.md"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

DEFAULT_STEP12B = {
    "document_count": 11,
    "chunk_count": 82,
    "dataset_a_questions": 33,
    "dataset_a_neighbor_needed": 5,
    "dataset_a_top_m_neighbor_recall": 1.0,
    "dataset_a_baseline_neighbor_recall": 0.0,
    "dataset_b_questions": 31,
    "dataset_b_neighbor_needed": 6,
    "dataset_b_top_m_neighbor_recall": 1.0,
    "dataset_b_baseline_neighbor_recall": 0.0,
    "selected_config": "TOP_M_1",
}


def _read_step12b_summary() -> dict[str, object]:
    try:
        payload = json.loads(TOP_M_RESULTS.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict(DEFAULT_STEP12B)

    meta = payload.get("meta", {}) if isinstance(payload, dict) else {}
    dataset_a = payload.get("dataset_a", {}) if isinstance(payload, dict) else {}
    dataset_b = payload.get("dataset_b", {}) if isinstance(payload, dict) else {}
    freeze = payload.get("freeze", {}) if isinstance(payload, dict) else {}
    selected = freeze.get("selected", {}) if isinstance(freeze, dict) else {}

    def aggregate(dataset: dict[str, object], config: str) -> dict[str, object]:
        aggregates = dataset.get("aggregates", {}) if isinstance(dataset, dict) else {}
        if not isinstance(aggregates, dict):
            return {}
        value = aggregates.get(config, {})
        return value if isinstance(value, dict) else {}

    a_top_m = aggregate(dataset_a, "TOP_M_1")
    b_top_m = aggregate(dataset_b, "TOP_M_1")

    def pct(value: object, fallback: float) -> float:
        if not isinstance(value, (int, float)):
            return fallback
        number = float(value)
        return number if 0.0 <= number <= 1.0 else fallback

    def int_value(value: object, fallback: int) -> int:
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                pass
        return fallback

    a_count = int_value(dataset_a.get("question_count"), 33)
    b_count = int_value(dataset_b.get("question_count"), 31)

    return {
        "document_count": int_value(meta.get("document_count"), 11),
        "chunk_count": int_value(meta.get("chunk_count"), 82),
        "dataset_a_questions": a_count,
        "dataset_a_neighbor_needed": int_value(
            a_top_m.get("neighbor_needed_count"), 5
        ),
        "dataset_a_top_m_neighbor_recall": pct(
            a_top_m.get("neighbor_needed_mean_primary_recall"), 1.0
        ),
        "dataset_a_baseline_neighbor_recall": 0.0,
        "dataset_b_questions": b_count,
        "dataset_b_neighbor_needed": int_value(
            b_top_m.get("neighbor_needed_count"), 6
        ),
        "dataset_b_top_m_neighbor_recall": pct(
            b_top_m.get("neighbor_needed_mean_primary_recall"), 1.0
        ),
        "dataset_b_baseline_neighbor_recall": 0.0,
        "selected_config": str(selected.get("config", "TOP_M_1")),
    }


@router.get("/demo", response_class=HTMLResponse)
def demo(request: Request) -> HTMLResponse:
    """Render the read-only demo page."""
    return templates.TemplateResponse(
        request,
        "demo.html",
        {"step12b": _read_step12b_summary()},
    )


@router.get("/rag-ui", response_class=HTMLResponse)
def rag_ui(request: Request) -> HTMLResponse:
    """Render a separate interface for the existing stateless RAG endpoint."""
    return templates.TemplateResponse(
        request,
        "rag.html",
        {"rag_flow_html": _read_rag_flow_guide()},
    )


def _markdown_to_readable_html(markdown_text: str) -> str:
    """Small read-only Markdown renderer for the project guide page."""
    lines = markdown_text.splitlines()
    output: list[str] = []
    in_list = False
    in_code = False
    code_lines: list[str] = []

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            output.append("</ul>")
            in_list = False

    def close_code() -> None:
        nonlocal in_code
        if in_code:
            output.append(f"<pre><code>{escape(chr(10).join(code_lines))}</code></pre>")
            code_lines.clear()
            in_code = False

    for line in lines:
        if line.startswith("```"):
            if in_code:
                close_code()
            else:
                close_list()
                in_code = True
            continue

        if in_code:
            code_lines.append(line)
            continue

        if not line.strip():
            close_list()
            continue

        if line.startswith("# "):
            close_list()
            output.append(f"<h1>{escape(line[2:].strip())}</h1>")
        elif line.startswith("## "):
            close_list()
            output.append(f"<h2>{escape(line[3:].strip())}</h2>")
        elif line.startswith("### "):
            close_list()
            output.append(f"<h3>{escape(line[4:].strip())}</h3>")
        elif re.match(r"^[-*] ", line):
            if not in_list:
                output.append("<ul>")
                in_list = True
            item = escape(line[2:].strip())
            item = re.sub(r"`([^`]+)`", r"<code>\1</code>", item)
            item = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", item)
            output.append(f"<li>{item}</li>")
        elif re.match(r"^\d+\.\s", line):
            close_list()
            item = escape(re.sub(r"^\d+\.\s*", "", line))
            item = re.sub(r"`([^`]+)`", r"<code>\1</code>", item)
            output.append(f"<p>{item}</p>")
        else:
            close_list()
            text = escape(line.strip())
            text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
            text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
            output.append(f"<p>{text}</p>")

    close_list()
    close_code()
    return "\n".join(output)


def _read_rag_flow_guide() -> str:
    try:
        markdown = RAG_FLOW_GUIDE.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return (
            "<h2>RAG request-flow guide unavailable</h2>"
            "<p>The guide file could not be read. "
            "The live RAG form remains available above.</p>"
        )
    return _markdown_to_readable_html(markdown)


@router.get("/guide", response_class=HTMLResponse)
def guide(request: Request) -> HTMLResponse:
    """Serve the comprehensive project guide as readable HTML."""
    try:
        markdown = PROJECT_GUIDE.read_text(encoding="utf-8")
        rendered = _markdown_to_readable_html(markdown)
    except (FileNotFoundError, OSError):
        rendered = (
            "<h1>Project Guide Unavailable</h1>"
            "<p>The walkthrough document could not be found. "
            "Open the demo UI or API documentation instead.</p>"
        )
    return templates.TemplateResponse(
        request,
        "guide.html",
        {"guide_html": rendered},
    )


HOLDOUT_A = [
    "order_management_sop.md",
    "payment_processing_policy.md",
    "inventory_operations_sop.md",
    "account_operations_guide.md",
    "finance_credit_memo_policy.md",
]
HOLDOUT_B = [
    "support_queue_routing.md",
    "carrier_exception_playbook.md",
    "returns_warehouse_sop.md",
    "access_control_sop.md",
    "procurement_vendor_policy.md",
    "platform_uptime_sla.md",
]


class SimilarityRequest(BaseModel):
    text_a: str = Field(..., min_length=1, max_length=4000)
    text_b: str = Field(..., min_length=1, max_length=4000)


class SimilarityResponse(BaseModel):
    model: str
    dimensions: int
    cosine_similarity: float
    text_a_preview: str
    text_b_preview: str


def _read_corpus_summary() -> dict[str, object]:
    try:
        document_names = sorted(path.name for path in CORPUS_DOCS.glob("*.md"))
    except OSError:
        document_names = []

    if not document_names:
        document_names = sorted(set(HOLDOUT_A) | set(HOLDOUT_B))

    fact_count = 217
    try:
        fact_count = sum(
            1
            for line in FACT_REGISTRY.read_text(encoding="utf-8").splitlines()
            if line.startswith("| F-")
        )
    except (FileNotFoundError, OSError):
        pass

    step12b = _read_step12b_summary()
    return {
        "document_names": document_names,
        "document_count": len(document_names),
        "fact_count": fact_count,
        "holdout_a": HOLDOUT_A,
        "holdout_b": HOLDOUT_B,
        "step12b": step12b,
    }


def _read_completion_report() -> str:
    for path in COMPLETION_REPORTS:
        try:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return path.name
        except (FileNotFoundError, OSError):
            continue
    return "Report unavailable"


@router.get("/ui", response_class=HTMLResponse)
def ui(request: Request) -> HTMLResponse:
    """Render the unified project demo."""
    return templates.TemplateResponse(
        request,
        "ui.html",
        {
            "corpus": _read_corpus_summary(),
            "completion_report": _read_completion_report(),
        },
    )


@router.post(
    "/api/v1/demo/similarity",
    response_model=SimilarityResponse,
    tags=["demo"],
)
def demo_similarity(payload: SimilarityRequest) -> SimilarityResponse:
    """Compute cosine similarity for two texts using nomic-embed-text."""
    try:
        client = EmbeddingClient()
        vectors = client.embed_texts([payload.text_a.strip(), payload.text_b.strip()])
    except EmbeddingClientError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Ollama embedding service unavailable: {exc}",
        ) from exc

    if len(vectors) != 2:
        raise HTTPException(status_code=502, detail="Embedding service returned incomplete vectors")

    vector_a = vectors[0]
    vector_b = vectors[1]
    dot = sum(a * b for a, b in zip(vector_a, vector_b))
    norm_a = sum(a * a for a in vector_a) ** 0.5
    norm_b = sum(b * b for b in vector_b) ** 0.5
    cosine = 0.0 if norm_a == 0 or norm_b == 0 else dot / (norm_a * norm_b)

    return SimilarityResponse(
        model=client.model,
        dimensions=len(vector_a),
        cosine_similarity=max(-1.0, min(1.0, cosine)),
        text_a_preview=payload.text_a.strip()[:160],
        text_b_preview=payload.text_b.strip()[:160],
    )
