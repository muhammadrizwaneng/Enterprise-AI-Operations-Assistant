"""Extract plain text from an uploaded PDF/TXT file or a safely-fetched URL for RAG document preview.

URL fetches reuse the same SSRF protections as the outbound webhook connector
(``_assert_public_ip`` / ``PinnedPublicIPTransport`` from ``webhook_connector_service``):
scheme/host/port validation, DNS-resolution IP checks, and a pinned-IP transport that
prevents DNS-rebinding between validation and connection. This endpoint is read-only
(GET, no redirects, bounded response size) rather than the signed POST webhooks use.
"""

from __future__ import annotations

import io
import ipaddress
import socket
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from app.core.config import DEV_ENVIRONMENTS, Settings, get_settings
from app.services.webhook_connector_service import (
    PinnedPublicIPTransport,
    _assert_public_ip,
)

MAX_DOC_URL_LENGTH = 2048
MAX_DOC_FETCH_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_DOC_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB raw upload ceiling
MAX_DOC_CONTENT_CHARS = 100_000  # matches TenantDocIngestRequest.content max_length
MAX_PDF_PAGES = 300
DOC_FETCH_CONNECT_TIMEOUT_S = 3.0
DOC_FETCH_READ_TIMEOUT_S = 6.0

ALLOWED_DOC_UPLOAD_EXTENSIONS = frozenset({".pdf", ".txt"})

_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".arpa",
    ".home",
    ".lan",
    ".corp",
)


class DocumentExtractionError(ValueError):
    """Raised when uploaded file content cannot be safely parsed into text."""


class DocumentFetchError(ValueError):
    """Raised when a document URL is invalid, unsafe, or cannot be fetched."""


def _truncate_doc_text(text: str) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) > MAX_DOC_CONTENT_CHARS:
        return cleaned[:MAX_DOC_CONTENT_CHARS]
    return cleaned


def extract_text_from_txt_bytes(raw: bytes) -> str:
    """Decode a plain-text upload, rejecting anything that looks like binary content."""
    if not raw:
        raise DocumentExtractionError("The file is empty.")
    if b"\x00" in raw[:4096]:
        raise DocumentExtractionError("The file does not appear to be plain text.")
    text = raw.decode("utf-8", errors="replace")
    cleaned = _truncate_doc_text(text)
    if not cleaned:
        raise DocumentExtractionError("No readable text found in the file.")
    return cleaned


def extract_text_from_pdf_bytes(raw: bytes) -> str:
    """Extract text from a PDF's pages, bounded by MAX_PDF_PAGES."""
    if not raw.startswith(b"%PDF-"):
        raise DocumentExtractionError("Invalid PDF file signature.")
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(raw))
    except (PdfReadError, ValueError) as exc:
        raise DocumentExtractionError(
            "Could not read the PDF file — it may be corrupted or encrypted."
        ) from exc
    if reader.is_encrypted:
        raise DocumentExtractionError("Encrypted/password-protected PDFs are not supported.")

    parts: list[str] = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    text = "\n".join(p for p in parts if p.strip())
    cleaned = _truncate_doc_text(text)
    if not cleaned:
        raise DocumentExtractionError(
            "No extractable text found in the PDF (it may contain only scanned images)."
        )
    return cleaned


def extract_from_upload(filename: str, raw_bytes: bytes) -> str:
    """Route an uploaded file to the right extractor based on its extension."""
    if len(raw_bytes) > MAX_DOC_UPLOAD_BYTES:
        raise DocumentExtractionError(
            f"File exceeds maximum allowed size of {MAX_DOC_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    lower = (filename or "").strip().lower()
    if lower.endswith(".pdf"):
        return extract_text_from_pdf_bytes(raw_bytes)
    if lower.endswith(".txt"):
        return extract_text_from_txt_bytes(raw_bytes)
    raise DocumentExtractionError("Unsupported file type. Only .pdf and .txt files are permitted.")


class _TextExtractingParser(HTMLParser):
    """Collects visible text nodes from HTML, skipping script/style content."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self._parts.append(text)

    def get_text(self) -> str:
        return "\n".join(self._parts)


def _strip_html_to_text(raw: bytes) -> str:
    decoded = raw.decode("utf-8", errors="replace")
    parser = _TextExtractingParser()
    parser.feed(decoded)
    cleaned = _truncate_doc_text(parser.get_text())
    if not cleaned:
        raise DocumentFetchError("No readable text found at that link.")
    return cleaned


def _validate_document_fetch_url(
    url: str, *, settings: Settings | None = None
) -> tuple[str, list[str]]:
    """Validate a document-fetch URL's scheme, hostname, port, and resolved public IPs."""
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > MAX_DOC_URL_LENGTH:
        raise DocumentFetchError("Link is empty or exceeds maximum allowed length.")

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    cfg = settings or get_settings()
    env_name = (cfg.app_env or "").strip().lower()

    if env_name not in DEV_ENVIRONMENTS:
        if scheme != "https":
            raise DocumentFetchError("Link must use HTTPS.")
    elif scheme not in ("https", "http"):
        raise DocumentFetchError("Link must use HTTPS or HTTP.")

    if parsed.username or parsed.password:
        raise DocumentFetchError("Link must not contain embedded credentials.")
    if parsed.fragment:
        raise DocumentFetchError("Link must not contain a URL fragment.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise DocumentFetchError("Link must include a valid hostname.")
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
        raise DocumentFetchError("That link's destination is not permitted.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise DocumentFetchError("Link contains an invalid port.") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    elif port < 1 or port > 65535:
        raise DocumentFetchError("Link port is out of range.")

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        try:
            _assert_public_ip(str(ip))
        except ValueError as exc:
            raise DocumentFetchError(
                "That link's destination resolves to a disallowed internal or non-public network address."
            ) from exc
        return cleaned, [str(ip)]

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DocumentFetchError("That link's host could not be resolved.") from exc

    resolved_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in addr_infos:
        if not sockaddr:
            continue
        addr = str(sockaddr[0])
        try:
            _assert_public_ip(addr)
        except ValueError as exc:
            raise DocumentFetchError(
                "That link's destination resolves to a disallowed internal or non-public network address."
            ) from exc
        if addr not in resolved_ips:
            resolved_ips.append(addr)

    if not resolved_ips:
        raise DocumentFetchError("That link's host did not resolve to any public address.")

    return cleaned, resolved_ips


def fetch_url_text(url: str, *, settings: Settings | None = None) -> tuple[str, str]:
    """Safely GET a user-supplied URL and extract its text. Returns (text, cleaned_url)."""
    cleaned_url, resolved_ips = _validate_document_fetch_url(url, settings=settings)
    hostname = (urlsplit(cleaned_url).hostname or "").strip().lower().rstrip(".")
    pinned_ip = resolved_ips[0]

    timeout = httpx.Timeout(
        connect=DOC_FETCH_CONNECT_TIMEOUT_S,
        read=DOC_FETCH_READ_TIMEOUT_S,
        write=DOC_FETCH_READ_TIMEOUT_S,
        pool=DOC_FETCH_CONNECT_TIMEOUT_S,
    )
    transport = PinnedPublicIPTransport(expected_host=hostname, pinned_ip=pinned_ip)
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            with client.stream(
                "GET",
                cleaned_url,
                headers={"User-Agent": "EnterpriseAIOpsAssistant-DocFetch/1.0"},
            ) as response:
                if 300 <= response.status_code < 400:
                    raise DocumentFetchError(
                        "That link returned a redirect, which is not allowed for safety reasons."
                    )
                if response.status_code != 200:
                    raise DocumentFetchError(f"That link returned HTTP {response.status_code}.")

                content_type = (
                    response.headers.get("content-type", "").split(";")[0].strip().lower()
                )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_DOC_FETCH_RESPONSE_BYTES:
                        raise DocumentFetchError(
                            "The linked content exceeds the maximum allowed size of "
                            f"{MAX_DOC_FETCH_RESPONSE_BYTES // (1024 * 1024)} MB."
                        )
                    chunks.append(chunk)
                raw = b"".join(chunks)
    except httpx.TimeoutException as exc:
        raise DocumentFetchError("Fetching that link timed out.") from exc
    except httpx.HTTPError as exc:
        raise DocumentFetchError("Could not fetch that link due to a network error.") from exc

    if content_type == "application/pdf" or cleaned_url.lower().split("?")[0].endswith(".pdf"):
        text = extract_text_from_pdf_bytes(raw)
    elif content_type in ("text/html", "application/xhtml+xml") or b"<html" in raw[:2000].lower():
        text = _strip_html_to_text(raw)
    elif content_type.startswith("text/") or not content_type:
        text = extract_text_from_txt_bytes(raw)
    else:
        raise DocumentFetchError(
            f"Unsupported content type '{content_type or 'unknown'}' at that link."
        )

    return text, cleaned_url
