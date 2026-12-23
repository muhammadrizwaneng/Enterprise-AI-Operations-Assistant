"""Hardened CSV/Excel data import, PHI/PII redaction, validation, and synthetic seeding."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from xml.etree import ElementTree

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.platform import (
    BusinessRecord,
    DataImportJob,
    PlatformAccount,
    Workspace,
)
from app.schemas.operations import ImportPreviewResponse, ImportRejectedRow

MAX_IMPORT_BYTES = 5 * 1024 * 1024  # 5 MB upload ceiling
MAX_XLSX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MB ZIP-bomb ceiling
MAX_IMPORT_ROWS = 10_000
MAX_IMPORT_COLUMNS = 50
ALLOWED_EXTENSIONS = frozenset({".csv", ".xlsx"})
ALLOWED_ENTITY_TYPES = frozenset({"orders", "products", "inventory", "expenses"})

CANONICAL_SYNONYMS: dict[str, tuple[str, ...]] = {
    "external_id": (
        "external_id",
        "order_id",
        "order_number",
        "id",
        "invoice_id",
        "sku_id",
        "tx_id",
    ),
    "record_type": ("record_type", "type", "entry_type"),
    "record_date": (
        "record_date",
        "order_date",
        "date",
        "created_at",
        "tx_date",
        "sale_date",
    ),
    "status": ("status", "order_status", "state"),
    "category": ("category", "dept", "department", "group"),
    "item_name": (
        "item_name",
        "product_name",
        "product",
        "item",
        "service",
        "title",
        "name",
    ),
    "sku": ("sku", "product_code", "code", "batch_no", "batch"),
    "quantity": ("quantity", "qty", "units", "count"),
    "unit_price": ("unit_price", "price", "rate"),
    "total_amount": ("total_amount", "total", "amount", "revenue", "sales", "value"),
    "currency": ("currency", "curr"),
    "stock_quantity": ("stock_quantity", "stock", "on_hand", "inventory"),
    "reorder_level": ("reorder_level", "min_stock", "reorder_point"),
}

ALLOWED_CANONICAL_FIELDS = frozenset(CANONICAL_SYNONYMS.keys())

# Heuristic PHI/PII header substrings. Note: header/pattern detection is defense-in-depth
# and does NOT guarantee HIPAA, GDPR, or local healthcare privacy compliance.
PHI_PII_COLUMN_PATTERNS = (
    "patient",
    "prescription",
    "diagnosis",
    "dob",
    "date_of_birth",
    "birth_date",
    "ssn",
    "social_security",
    "cnic",
    "national_id",
    "passport",
    "medical_record",
    "mrn",
    "email",
    "phone",
    "mobile",
    "cell",
    "address",
    "street",
    "postal",
    "zip_code",
    "credit_card",
    "card_number",
    "iban",
    "bank_account",
    "customer_name",
    "full_name",
    "first_name",
    "last_name",
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CNIC_RE = re.compile(r"\b\d{5}-\d{7}-\d\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\s\-()]{8,15}\d)(?!\w)")

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%m-%d-%Y",
    "%b %d, %Y",
    "%d %b %Y",
)

STATUS_ALIASES: dict[str, str] = {
    "completed": "completed",
    "complete": "completed",
    "paid": "completed",
    "delivered": "completed",
    "fulfilled": "completed",
    "settled": "completed",
    "active": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "void": "cancelled",
    "returned": "returned",
    "return": "returned",
    "refunded": "returned",
    "refund": "returned",
    "pending": "pending",
    "processing": "pending",
    "open": "pending",
}

REDACTED = "[REDACTED]"


class ImportValidationError(ValueError):
    """Sanitized import validation error that never embeds raw user cell data."""


def _validate_upload_filename_and_bytes(
    filename: str, raw_bytes: bytes, *, max_bytes: int = MAX_IMPORT_BYTES
) -> str:
    """Verify extension, size bounds, and magic bytes; returns normalized extension."""
    cleaned_name = (filename or "").strip()
    lower = cleaned_name.lower()
    ext = ""
    for candidate in ALLOWED_EXTENSIONS:
        if lower.endswith(candidate):
            ext = candidate
            break
    if not ext:
        raise ImportValidationError(
            "Unsupported file type. Only .csv and .xlsx files are permitted."
        )

    if len(raw_bytes) == 0:
        raise ImportValidationError("Uploaded file is empty.")
    if len(raw_bytes) > max_bytes:
        raise ImportValidationError(
            f"File exceeds maximum allowed upload size of {max_bytes // (1024 * 1024)} MB."
        )

    if ext == ".xlsx":
        if not raw_bytes.startswith(b"PK\x03\x04"):
            raise ImportValidationError("Invalid .xlsx file signature.")
    else:
        if b"\x00" in raw_bytes[:4096] or raw_bytes.startswith(
            (b"PK\x03\x04", b"%PDF-", b"\x7fELF", b"MZ")
        ):
            raise ImportValidationError("CSV upload appears to contain binary content.")
    return ext


def _check_safe_xml_bytes(xml_bytes: bytes) -> None:
    """Reject XML containing DOCTYPE or ENTITY declarations (XXE / entity-expansion guard)."""
    head = xml_bytes[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ImportValidationError("Unsafe XML directives detected in workbook.")


def _read_xlsx_zip_checked(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Parse .xlsx safely via ZIP bounds + XML entity check (stdlib implementation)."""
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ImportValidationError("Malformed .xlsx archive.") from exc

    with zf_ctx as zf:
        total_uncompressed = sum(info.file_size for info in zf.infolist())
        if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ImportValidationError(
                "Workbook uncompressed size exceeds safe processing limit."
            )

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_bytes = zf.read("xl/sharedStrings.xml")
            _check_safe_xml_bytes(ss_bytes)
            try:
                root = ElementTree.fromstring(ss_bytes)
            except ElementTree.ParseError as exc:
                raise ImportValidationError("Malformed workbook shared strings XML.") from exc
            for si in root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    text_parts = [
                        t.text or ""
                        for t in si.iter()
                        if t.tag.endswith("}t") or t.tag == "t"
                    ]
                    shared_strings.append("".join(text_parts))

        sheet_candidates = sorted(
            n
            for n in zf.namelist()
            if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_candidates:
            raise ImportValidationError("Excel workbook contains no worksheets.")

        sheet_bytes = zf.read(sheet_candidates[0])
        _check_safe_xml_bytes(sheet_bytes)
        try:
            sheet_root = ElementTree.fromstring(sheet_bytes)
        except ElementTree.ParseError as exc:
            raise ImportValidationError("Malformed workbook worksheet XML.") from exc

        rows_data: list[list[str]] = []
        for row_el in sheet_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            if len(rows_data) > MAX_IMPORT_ROWS + 1:
                raise ImportValidationError(
                    f"Workbook exceeds maximum row limit of {MAX_IMPORT_ROWS}."
                )
            current: list[str] = []
            for cell in row_el:
                if not (cell.tag.endswith("}c") or cell.tag == "c"):
                    continue
                if len(current) >= MAX_IMPORT_COLUMNS:
                    raise ImportValidationError(
                        f"Workbook exceeds maximum column limit of {MAX_IMPORT_COLUMNS}."
                    )
                cell_type = cell.attrib.get("t", "")
                val_text = ""
                for child in cell:
                    if child.tag.endswith("}v") or child.tag == "v":
                        val_text = child.text or ""
                    elif child.tag.endswith("}is") or child.tag == "is":
                        val_text = "".join(
                            t.text or ""
                            for t in child.iter()
                            if t.tag.endswith("}t") or t.tag == "t"
                        )
                if cell_type == "s" and val_text.isdigit():
                    idx = int(val_text)
                    val_text = shared_strings[idx] if idx < len(shared_strings) else ""
                current.append(val_text)
            if any(c != "" for c in current):
                rows_data.append(current)

    if not rows_data:
        return []
    headers = [str(h).strip() for h in rows_data[0]]
    if len([h for h in headers if h]) > MAX_IMPORT_COLUMNS:
        raise ImportValidationError(
            f"Workbook exceeds maximum column limit of {MAX_IMPORT_COLUMNS}."
        )
    records: list[dict[str, Any]] = []
    for values in rows_data[1:]:
        padded = values + [""] * max(0, len(headers) - len(values))
        records.append({headers[i]: padded[i] for i in range(len(headers)) if headers[i]})
    return records


def parse_tabular_bytes(
    filename: str, raw_bytes: bytes, *, max_bytes: int = MAX_IMPORT_BYTES
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Validate and parse CSV or XLSX bytes into (source_type, columns, rows)."""
    ext = _validate_upload_filename_and_bytes(filename, raw_bytes, max_bytes=max_bytes)
    if ext == ".xlsx":
        # Always validate ZIP limits before reading with openpyxl or stdlib fallback
        _read_xlsx_zip_checked(raw_bytes)
        source_type = "excel"
        try:
            import openpyxl  # type: ignore

            wb = openpyxl.load_workbook(
                io.BytesIO(raw_bytes), read_only=True, data_only=True
            )
            ws = wb.active
            all_rows = []
            for idx, r in enumerate(ws.iter_rows(values_only=True)):
                if idx > MAX_IMPORT_ROWS + 1:
                    raise ImportValidationError(
                        f"Workbook exceeds maximum row limit of {MAX_IMPORT_ROWS}."
                    )
                all_rows.append(r)
            if not all_rows:
                return source_type, [], []
            headers = [str(h).strip() if h is not None else "" for h in all_rows[0]]
            columns = [h for h in headers if h]
            if len(columns) > MAX_IMPORT_COLUMNS:
                raise ImportValidationError(
                    f"Workbook exceeds maximum column limit of {MAX_IMPORT_COLUMNS}."
                )
            rows: list[dict[str, Any]] = []
            for raw_row in all_rows[1:]:
                if not any(v is not None and str(v).strip() != "" for v in raw_row):
                    continue
                row_dict = {
                    headers[i]: ("" if raw_row[i] is None else raw_row[i])
                    for i in range(len(headers))
                    if headers[i]
                }
                rows.append(row_dict)
            return source_type, columns, rows
        except ImportError:
            rows = _read_xlsx_zip_checked(raw_bytes)
            columns = list(rows[0].keys()) if rows else []
            return source_type, columns, rows

    source_type = "csv"
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("utf-8-sig", errors="replace")

    reader = csv.DictReader(io.StringIO(text))
    columns = [c.strip() for c in (reader.fieldnames or []) if c and c.strip()]
    if len(columns) > MAX_IMPORT_COLUMNS:
        raise ImportValidationError(
            f"CSV exceeds maximum column limit of {MAX_IMPORT_COLUMNS}."
        )
    rows = []
    for raw_row in reader:
        if None in raw_row:
            raise ImportValidationError("Malformed CSV row: extra unaligned columns.")
        cleaned = {
            k.strip(): (v.strip() if isinstance(v, str) else v)
            for k, v in raw_row.items()
            if k and k.strip()
        }
        if any(str(v or "").strip() != "" for v in cleaned.values()):
            rows.append(cleaned)
            if len(rows) > MAX_IMPORT_ROWS:
                raise ImportValidationError(
                    f"CSV exceeds maximum row limit of {MAX_IMPORT_ROWS}."
                )
    return source_type, columns, rows


def suggest_column_mapping(columns: list[str]) -> dict[str, str]:
    """Suggest canonical field -> source column mapping, excluding PHI/PII columns."""
    sensitive_set = set(detect_phi_columns(columns))
    lower_lookup = {
        col.strip().lower(): col for col in columns if col not in sensitive_set
    }
    mapping: dict[str, str] = {}
    for canonical, candidates in CANONICAL_SYNONYMS.items():
        for cand in candidates:
            if cand in lower_lookup:
                mapping[canonical] = lower_lookup[cand]
                break
    return mapping


def detect_phi_columns(columns: list[str]) -> list[str]:
    """
    Detect likely PHI/PII column names using header substring heuristics.

    Note: Header detection alone cannot guarantee HIPAA/GDPR compliance.
    """
    flagged: list[str] = []
    for col in columns:
        low = col.strip().lower()
        if any(pat in low for pat in PHI_PII_COLUMN_PATTERNS):
            flagged.append(col)
    return flagged


def contains_pii_pattern(value: Any) -> bool:
    """Return True if a scalar value matches common email/SSN/CNIC/card/phone PII patterns."""
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    if _EMAIL_RE.search(text) or _SSN_RE.search(text) or _CNIC_RE.search(text):
        return True
    if _CARD_RE.search(text) or _PHONE_RE.search(text):
        return True
    return False


def redact_pii_value(value: Any) -> Any:
    """Mask inline PII patterns inside scalar string values."""
    if value is None or isinstance(value, (int, float, Decimal, bool)):
        return value
    text = str(value)
    masked = _EMAIL_RE.sub(REDACTED, text)
    masked = _SSN_RE.sub(REDACTED, masked)
    masked = _CNIC_RE.sub(REDACTED, masked)
    masked = _CARD_RE.sub(REDACTED, masked)
    masked = _PHONE_RE.sub(REDACTED, masked)
    return masked


def redact_row(row: dict[str, Any], sensitive_columns: set[str]) -> dict[str, Any]:
    """Redact sensitive columns and inline PII patterns before previews, errors, or DB persistence."""
    redacted: dict[str, Any] = {}
    for key, val in row.items():
        if key in sensitive_columns:
            redacted[key] = REDACTED
        else:
            redacted[key] = redact_pii_value(val)
    return redacted


def validate_column_mapping(
    *,
    column_mapping: dict[str, str],
    source_columns: list[str],
    sensitive_columns: list[str],
    approved_sensitive_mapping_policy: bool = False,
) -> dict[str, str]:
    """
    Validate custom canonical->source mappings:
    - Canonical keys must be in ALLOWED_CANONICAL_FIELDS.
    - Source columns must exist in uploaded headers.
    - Sensitive PHI/PII columns cannot be mapped into business fields without an explicit policy.
    """
    source_set = set(source_columns)
    sensitive_set = set(sensitive_columns)
    validated: dict[str, str] = {}

    for canonical, source_col in column_mapping.items():
        canon_clean = str(canonical).strip()
        src_clean = str(source_col).strip()
        if canon_clean not in ALLOWED_CANONICAL_FIELDS:
            raise ImportValidationError(
                f"Invalid canonical mapping target '{canon_clean}'."
            )
        if not src_clean or src_clean not in source_set:
            raise ImportValidationError(
                f"Mapped source column for '{canon_clean}' does not exist in uploaded headers."
            )
        if src_clean in sensitive_set and not approved_sensitive_mapping_policy:
            raise ImportValidationError(
                f"Sensitive PHI/PII column cannot be mapped into '{canon_clean}' without an approved data-handling policy."
            )
        validated[canon_clean] = src_clean
    return validated


def preview_upload(
    filename: str,
    raw_bytes: bytes,
    *,
    industry: str = "other",
    max_bytes: int = MAX_IMPORT_BYTES,
) -> ImportPreviewResponse:
    """Return column detection, suggested mapping, PHI check, and redacted sample rows."""
    source_type, columns, rows = parse_tabular_bytes(filename, raw_bytes, max_bytes=max_bytes)
    mapping = suggest_column_mapping(columns)
    phi_cols = detect_phi_columns(columns)
    sensitive_set = set(phi_cols)
    warnings: list[str] = []

    has_cell_pii = any(
        contains_pii_pattern(val)
        for row in rows[:25]
        for k, val in row.items()
        if k not in sensitive_set
    )

    if phi_cols or has_cell_pii:
        warnings.append(
            "Sensitive PHI/PII columns or patterns detected and redacted in preview. "
            "Header/pattern detection is a heuristic safeguard and does not guarantee HIPAA/GDPR compliance."
        )
    elif industry == "medical_store":
        warnings.append(
            "Medical/pharmacy mode: map only product, batch, expiry, and sales columns; avoid patient-identifying data."
        )
    if "external_id" not in mapping:
        warnings.append(
            "No ID column auto-detected; map 'external_id' or ensure rows have unique IDs."
        )
    if "total_amount" not in mapping and "unit_price" not in mapping:
        warnings.append(
            "No price/total column detected; financial metrics require 'total_amount' or 'unit_price'."
        )

    redacted_samples = [redact_row(r, sensitive_set) for r in rows[:5]]

    return ImportPreviewResponse(
        filename=filename,
        source_type=source_type,
        total_rows=len(rows),
        columns=columns,
        suggested_mapping=mapping,
        sample_rows=redacted_samples,
        phi_detected=bool(phi_cols or has_cell_pii),
        warnings=warnings,
    )


def parse_flexible_date(value: Any) -> date | None:
    """Parse common ISO, US, EU, and named-month date strings safely."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    if len(text) > 40:
        raise ValueError("Unrecognized date format in record_date (value too long)")

    if "T" in text:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        except ValueError:
            pass

    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError("Unrecognized date format in record_date")


def parse_currency_decimal(value: Any) -> tuple[Decimal, str | None]:
    """Parse currency strings safely into (Decimal, detected_currency) without leaking raw text in errors."""
    if value is None or str(value).strip() == "":
        raise ValueError("Missing numeric amount")
    if isinstance(value, (int, float, Decimal)):
        try:
            dec = Decimal(str(value)).quantize(Decimal("0.01"))
        except InvalidOperation as exc:
            raise ValueError("Invalid numeric amount") from exc
        if not dec.is_finite():
            raise ValueError("Non-finite numeric amount")
        return dec, None

    text = str(value).strip()
    if len(text) > 40:
        raise ValueError("Invalid currency/amount format")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    detected_curr: str | None = None
    for code in ("USD", "PKR", "EUR", "GBP", "AED", "SAR"):
        if code in text.upper():
            detected_curr = code
            text = re.sub(code, "", text, flags=re.IGNORECASE)
            break
    if "$" in text and not detected_curr:
        detected_curr = "USD"

    cleaned = re.sub(r"[^\d.\-]", "", text.replace(",", ""))
    if not cleaned or cleaned in {"-", "."}:
        raise ValueError("Invalid currency/amount format")
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal amount") from exc
    if not dec.is_finite():
        raise ValueError("Non-finite numeric amount")

    if negative:
        dec = -abs(dec)
    return dec, detected_curr


def normalize_status(raw_status: Any) -> str:
    text = str(raw_status or "").strip().lower()
    if not text:
        return "completed"
    return STATUS_ALIASES.get(text, text[:30])


def commit_tabular_import(
    db: Session,
    *,
    workspace: Workspace,
    account: PlatformAccount,
    filename: str,
    raw_bytes: bytes,
    entity_type: str = "orders",
    column_mapping: dict[str, str] | None = None,
    approved_sensitive_mapping_policy: bool = False,
    max_bytes: int = MAX_IMPORT_BYTES,
) -> tuple[DataImportJob, list[ImportRejectedRow]]:
    """
    Validate, redact, clean, deduplicate, and ingest rows into BusinessRecord.

    Sensitive PHI/PII columns and patterns are redacted prior to storing rejected samples
    and returning API responses.
    """
    norm_entity_type = (entity_type or "orders").strip().lower()
    if norm_entity_type not in ALLOWED_ENTITY_TYPES:
        raise ImportValidationError(
            f"Invalid entity_type '{norm_entity_type}'. Allowed: {sorted(ALLOWED_ENTITY_TYPES)}."
        )

    source_type, columns, rows = parse_tabular_bytes(filename, raw_bytes, max_bytes=max_bytes)
    phi_cols = detect_phi_columns(columns)
    sensitive_set = set(phi_cols)

    if column_mapping is not None:
        mapping = validate_column_mapping(
            column_mapping=column_mapping,
            source_columns=columns,
            sensitive_columns=phi_cols,
            approved_sensitive_mapping_policy=approved_sensitive_mapping_policy,
        )
    else:
        mapping = suggest_column_mapping(columns)

    warnings: list[str] = []
    if phi_cols:
        warnings.append(
            f"PHI/PII columns excluded and redacted ({len(phi_cols)} column(s)). "
            "Heuristic detection does not replace formal HIPAA/GDPR controls."
        )

    existing_ids = set(
        db.scalars(
            select(BusinessRecord.external_id).where(
                BusinessRecord.workspace_id == workspace.id,
                BusinessRecord.record_type == norm_entity_type,
            )
        ).all()
    )
    seen_in_batch: set[str] = set()

    job = DataImportJob(
        workspace_id=workspace.id,
        filename=filename[:255],
        source_type=source_type,
        entity_type=norm_entity_type,
        status="processing",
        total_rows=len(rows),
        column_mapping=mapping,
        phi_detected=bool(phi_cols),
        created_by_id=account.id,
    )
    db.add(job)
    db.flush()

    accepted = 0
    duplicates = 0
    rejected_detail: list[ImportRejectedRow] = []
    missing_date_count = 0
    cell_pii_seen = False

    def get_mapped(row: dict[str, Any], canonical: str) -> Any:
        col = mapping.get(canonical, canonical)
        if col in sensitive_set and not approved_sensitive_mapping_policy:
            return None
        return row.get(col)

    def add_rejected(idx: int, row: dict[str, Any], reason: str) -> None:
        rejected_detail.append(
            ImportRejectedRow(
                row_number=idx,
                raw_row=redact_row(row, sensitive_set),
                reason=reason,
            )
        )

    for idx, row in enumerate(rows, start=1):
        if any(contains_pii_pattern(v) for k, v in row.items() if k not in sensitive_set):
            cell_pii_seen = True

        ext_id = str(get_mapped(row, "external_id") or "").strip()
        if not ext_id or contains_pii_pattern(ext_id):
            add_rejected(
                idx,
                row,
                "Missing external_id or invalid PII identifier",
            )
            continue

        if ext_id in seen_in_batch or ext_id in existing_ids:
            duplicates += 1
            add_rejected(idx, row, f"Duplicate external_id '{ext_id}'")
            continue

        raw_date = get_mapped(row, "record_date")
        try:
            parsed_date = parse_flexible_date(raw_date)
        except ValueError as exc:
            add_rejected(idx, row, str(exc))
            continue

        if parsed_date is None:
            missing_date_count += 1

        raw_qty = get_mapped(row, "quantity")
        try:
            quantity = (
                int(float(str(raw_qty).strip())) if str(raw_qty or "").strip() else 1
            )
        except ValueError:
            add_rejected(idx, row, "Invalid quantity (expected integer)")
            continue

        status_val = normalize_status(get_mapped(row, "status"))
        if quantity <= 0 and status_val != "returned":
            add_rejected(
                idx,
                row,
                f"Non-positive quantity ({quantity}) for non-return status '{status_val}'",
            )
            continue

        raw_unit = get_mapped(row, "unit_price")
        raw_total = get_mapped(row, "total_amount")
        curr_from_amt: str | None = None
        try:
            if str(raw_unit or "").strip():
                unit_price, curr_from_amt = parse_currency_decimal(raw_unit)
            else:
                unit_price = Decimal("0.00")

            if str(raw_total or "").strip():
                total_amount, curr_total = parse_currency_decimal(raw_total)
                curr_from_amt = curr_total or curr_from_amt
            elif unit_price != Decimal("0.00"):
                total_amount = (unit_price * abs(quantity)).quantize(Decimal("0.01"))
            else:
                raise ValueError("Missing both total_amount and unit_price")
        except ValueError as exc:
            add_rejected(idx, row, str(exc))
            continue

        raw_stock = get_mapped(row, "stock_quantity")
        raw_reorder = get_mapped(row, "reorder_level")
        stock_qty: int | None = None
        reorder_lvl: int | None = None
        try:
            if str(raw_stock or "").strip():
                stock_qty = int(float(str(raw_stock).strip()))
            if str(raw_reorder or "").strip():
                reorder_lvl = int(float(str(raw_reorder).strip()))
        except ValueError:
            add_rejected(idx, row, "Invalid stock_quantity or reorder_level integer")
            continue

        row_currency = (
            str(get_mapped(row, "currency") or curr_from_amt or workspace.currency)
            .strip()
            .upper()[:10]
        )

        # Strip PHI/PII columns and mask inline PII from extra_data
        safe_extra = {
            k: redact_pii_value(v) for k, v in row.items() if k not in sensitive_set
        }

        record = BusinessRecord(
            workspace_id=workspace.id,
            import_job_id=job.id,
            external_id=ext_id[:120],
            record_type=norm_entity_type[:40],
            record_date=parsed_date,
            status=status_val,
            category=(
                str(redact_pii_value(get_mapped(row, "category")) or "").strip()[:120]
                or None
            ),
            item_name=(
                str(redact_pii_value(get_mapped(row, "item_name")) or "").strip()[:200]
                or None
            ),
            sku=(str(redact_pii_value(get_mapped(row, "sku")) or "").strip()[:80] or None),
            quantity=abs(quantity),
            unit_price=unit_price,
            total_amount=abs(total_amount),
            currency=row_currency,
            stock_quantity=stock_qty,
            reorder_level=reorder_lvl,
            extra_data=safe_extra,
        )
        try:
            with db.begin_nested():
                db.add(record)
                db.flush()
        except IntegrityError:
            duplicates += 1
            add_rejected(idx, row, f"Duplicate external_id '{ext_id}'")
            continue

        seen_in_batch.add(ext_id)
        accepted += 1

    if cell_pii_seen:
        job.phi_detected = True
        warnings.append("Inline PII patterns were detected and redacted during import.")
    if missing_date_count:
        warnings.append(f"{missing_date_count} accepted row(s) had missing record_date.")
    if duplicates:
        warnings.append(
            f"{duplicates} duplicate row(s) were skipped with explicit rejection logs."
        )
    if rejected_detail:
        warnings.append(
            f"{len(rejected_detail)} row(s) rejected due to validation or duplicate rules."
        )

    job.accepted_rows = accepted
    job.rejected_rows = len(rejected_detail)
    job.duplicate_rows = duplicates
    job.quality_warnings = warnings
    job.rejected_samples = [r.model_dump() for r in rejected_detail[:25]]
    job.status = "completed" if accepted > 0 or len(rows) == 0 else "completed_with_errors"
    db.flush()

    return job, rejected_detail


SYNTHETIC_INDUSTRY_DATASETS: dict[str, list[dict[str, Any]]] = {
    "medical_store": [
        {
            "external_id": "MED-1001",
            "record_date": "2026-12-01",
            "status": "completed",
            "category": "Antibiotics",
            "item_name": "Amoxicillin 500mg Box",
            "sku": "BATCH-AMX-01",
            "quantity": 4,
            "unit_price": "18.50",
            "total_amount": "74.00",
            "stock_quantity": 8,
            "reorder_level": 15,
        },
        {
            "external_id": "MED-1002",
            "record_date": "2026-12-02",
            "status": "completed",
            "category": "OTC Pain Relief",
            "item_name": "Paracetamol 500mg Pack",
            "sku": "BATCH-PCM-09",
            "quantity": 10,
            "unit_price": "4.00",
            "total_amount": "40.00",
            "stock_quantity": 45,
            "reorder_level": 20,
        },
        {
            "external_id": "MED-1003",
            "record_date": "2026-12-03",
            "status": "returned",
            "category": "Supplements",
            "item_name": "Vitamin D3 Drops",
            "sku": "BATCH-VTD-03",
            "quantity": 1,
            "unit_price": "16.00",
            "total_amount": "16.00",
            "stock_quantity": 5,
            "reorder_level": 10,
        },
        {
            "external_id": "MED-1004",
            "record_date": "2026-12-04",
            "status": "completed",
            "category": "Chronic Care",
            "item_name": "Glucometer Strips 50ct",
            "sku": "BATCH-GLM-02",
            "quantity": 3,
            "unit_price": "28.00",
            "total_amount": "84.00",
            "stock_quantity": 4,
            "reorder_level": 12,
        },
    ],
    "ecommerce": [
        {
            "external_id": "EC-2001",
            "record_date": "2026-12-01",
            "status": "completed",
            "category": "Electronics",
            "item_name": "Wireless Desk Charger",
            "sku": "SKU-CHG-01",
            "quantity": 2,
            "unit_price": "45.00",
            "total_amount": "90.00",
            "stock_quantity": 6,
            "reorder_level": 10,
        },
        {
            "external_id": "EC-2002",
            "record_date": "2026-12-02",
            "status": "completed",
            "category": "Accessories",
            "item_name": "USB-C Braided Cable",
            "sku": "SKU-CBL-02",
            "quantity": 5,
            "unit_price": "15.00",
            "total_amount": "75.00",
            "stock_quantity": 40,
            "reorder_level": 15,
        },
        {
            "external_id": "EC-2003",
            "record_date": "2026-12-03",
            "status": "returned",
            "category": "Electronics",
            "item_name": "Wireless Desk Charger",
            "sku": "SKU-CHG-01",
            "quantity": 1,
            "unit_price": "45.00",
            "total_amount": "45.00",
            "stock_quantity": 6,
            "reorder_level": 10,
        },
        {
            "external_id": "EC-2004",
            "record_date": "2026-12-04",
            "status": "cancelled",
            "category": "Home Office",
            "item_name": "Ergonomic Laptop Stand",
            "sku": "SKU-STD-04",
            "quantity": 1,
            "unit_price": "60.00",
            "total_amount": "60.00",
            "stock_quantity": 14,
            "reorder_level": 8,
        },
    ],
    "restaurant": [
        {
            "external_id": "RST-3001",
            "record_date": "2026-12-01",
            "status": "completed",
            "category": "Mains",
            "item_name": "Grilled Chicken Platter",
            "sku": "MENU-GCP",
            "quantity": 12,
            "unit_price": "18.00",
            "total_amount": "216.00",
            "stock_quantity": 10,
            "reorder_level": 15,
        },
        {
            "external_id": "RST-3002",
            "record_date": "2026-12-02",
            "status": "completed",
            "category": "Beverages",
            "item_name": "Mint Lemonade Pitcher",
            "sku": "MENU-MLP",
            "quantity": 8,
            "unit_price": "9.50",
            "total_amount": "76.00",
            "stock_quantity": 30,
            "reorder_level": 12,
        },
        {
            "external_id": "RST-3003",
            "record_date": "2026-12-03",
            "status": "cancelled",
            "category": "Mains",
            "item_name": "Seafood Pasta",
            "sku": "MENU-SFP",
            "quantity": 2,
            "unit_price": "22.00",
            "total_amount": "44.00",
            "stock_quantity": 4,
            "reorder_level": 8,
        },
    ],
    "agency": [
        {
            "external_id": "AGY-4001",
            "record_date": "2026-12-01",
            "status": "completed",
            "category": "Retainer",
            "item_name": "Monthly Content Production",
            "sku": "PKG-CNT-01",
            "quantity": 1,
            "unit_price": "1800.00",
            "total_amount": "1800.00",
            "stock_quantity": 3,
            "reorder_level": 2,
        },
        {
            "external_id": "AGY-4002",
            "record_date": "2026-12-03",
            "status": "completed",
            "category": "Automation",
            "item_name": "CRM Workflow Setup",
            "sku": "PKG-AUT-02",
            "quantity": 1,
            "unit_price": "950.00",
            "total_amount": "950.00",
            "stock_quantity": 2,
            "reorder_level": 2,
        },
        {
            "external_id": "AGY-4003",
            "record_date": "2026-12-04",
            "status": "pending",
            "category": "Design",
            "item_name": "Landing Page Refresh",
            "sku": "PKG-DES-03",
            "quantity": 1,
            "unit_price": "600.00",
            "total_amount": "600.00",
            "stock_quantity": 1,
            "reorder_level": 2,
        },
    ],
}


def load_synthetic_demo_data(
    db: Session,
    *,
    workspace: Workspace,
    account: PlatformAccount,
) -> tuple[DataImportJob, list[ImportRejectedRow]]:
    """Generate and commit synthetic industry-safe demo CSV data for a workspace."""
    rows = SYNTHETIC_INDUSTRY_DATASETS.get(
        workspace.industry, SYNTHETIC_INDUSTRY_DATASETS["ecommerce"]
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    csv_bytes = buf.getvalue().encode("utf-8")

    job, rejected = commit_tabular_import(
        db,
        workspace=workspace,
        account=account,
        filename=f"synthetic_{workspace.industry}_demo.csv",
        raw_bytes=csv_bytes,
        entity_type="orders",
    )
    job.source_type = "synthetic"
    job.quality_warnings = [
        "Synthetic demonstration dataset loaded (contains zero real customer or patient data)."
    ] + list(job.quality_warnings)
    db.flush()
    return job, rejected
