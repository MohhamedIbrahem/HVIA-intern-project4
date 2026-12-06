# data_quality/rules/_utils.py
"""Canonical non-PII SQL, identifier quoting, PII-redaction, savepoint, and export utilities for DQ rules."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

SENSITIVE_FIELD_COLUMNS = frozenset(
    {
        "password_hash",
        "phone",
        "mobile",
        "email",
        "gmail",
        "shipping_receiver_phone",
        "image_url",
        "avatar_url",
        "file_url",
        "path",
        "mime",
        "destination",
    }
)
SENSITIVE_AUDIT_COLUMNS = SENSITIVE_FIELD_COLUMNS

SENSITIVE_PK_TOKENS = ("phone", "mobile", "email", "gmail", "password", "secret", "token")


def quote_ident(ident: str) -> str:
    """Escape and double-quote a PostgreSQL identifier safely."""
    if not ident or "\x00" in ident:
        raise ValueError(f"Invalid PostgreSQL identifier: {ident!r}")
    return '"' + ident.replace('"', '""') + '"'


def resolve_row_key_columns(tbl: Any) -> list[str]:
    """Return declared PK columns, or `['id']` only when present on `tbl`, else `[]`."""
    pk = getattr(tbl, "primary_key", None)
    if pk:
        return list(pk)
    if any(getattr(col, "name", None) == "id" for col in getattr(tbl, "columns", ())):
        return ["id"]
    return []


def sql_blank_text_expr(col_sql: str) -> str:
    """SQL predicate matching Python `str.strip() == ''` across spaces, tabs, newlines, and NBSP."""
    return f"{col_sql} ~ '^[\\s\\u00A0]*$'"


def is_sensitive_pk_column(col_name: str) -> bool:
    """Return True when a primary key column name may contain sensitive PII or secrets."""
    lower = col_name.lower()
    return lower in SENSITIVE_FIELD_COLUMNS or any(tok in lower for tok in SENSITIVE_PK_TOKENS)


def redact_pk_value(col: str, val: Any) -> str:
    """Return a deterministic opaque identifier for a sensitive PK component."""
    digest = hashlib.sha256(f"{col}:{val}".encode()).hexdigest()[:12]
    return f"redacted:{digest}"


def _coerce_scalar_id(raw_val: Any) -> int | float | bool | str | None:
    """Convert numpy/ORM scalar values to native Python JSON-safe primitives."""
    val = raw_val.item() if hasattr(raw_val, "item") else raw_val
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return val
    return str(val)


def format_safe_record_id(row: Mapping[str, Any], pk_cols: list[str], row_idx: int) -> int | float | bool | str:
    """Extract row identifier while hashing sensitive PK columns and composite components."""
    if not pk_cols:
        return row_idx

    if len(pk_cols) == 1:
        col = pk_cols[0]
        raw_pk = row[col]
        if is_sensitive_pk_column(col) and raw_pk is not None:
            return redact_pk_value(col, raw_pk)
        coerced = _coerce_scalar_id(raw_pk)
        return row_idx if coerced is None else coerced

    parts: list[Any] = []
    for col in pk_cols:
        raw_val = row[col]
        if is_sensitive_pk_column(col) and raw_val is not None:
            parts.append(redact_pk_value(col, raw_val))
        else:
            parts.append(_coerce_scalar_id(raw_val))
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def extract_record_id(row: Mapping[str, Any], pk_cols: list[str], row_idx: int) -> int | str:
    """Convenience wrapper extracting a safe `int | str` record identifier."""
    val = format_safe_record_id(row, pk_cols, row_idx)
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return str(val)


def sort_key_mixed_id(val: int | str) -> tuple[int, int, str]:
    """Order integer IDs numerically before string IDs."""
    if isinstance(val, int) and not isinstance(val, bool):
        return (0, val, "")
    return (1, 0, str(val))


def classify_scan_error(exc: Exception) -> str:
    """Map an exception onto an allowlisted failure code without payload details."""
    if isinstance(exc, SQLAlchemyError):
        return "SQL_QUERY_FAILED"
    if isinstance(exc, ValueError):
        return "INVALID_IDENTIFIER"
    return "SCAN_FAILED"


def validate_positive_param(value: float, name: str) -> float:
    """Validate finite strictly-positive numeric threshold/tolerance parameters."""
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return float(value)


def validate_non_negative_param(value: float, name: str) -> float:
    """Validate finite non-negative tolerance parameters."""
    if isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return float(value)


def resolve_distinct_export_paths(
    json_path: Path | None,
    markdown_path: Path | None,
    default_json: Path,
    default_md: Path,
) -> tuple[Path, Path]:
    """Resolve JSON and Markdown output targets and reject identical file paths."""
    json_target = (json_path or default_json).resolve()
    md_target = (markdown_path or default_md).resolve()
    if json_target == md_target:
        raise ValueError(
            f"JSON and Markdown export paths must resolve to distinct files: {json_target}"
        )
    return json_target, md_target


def execute_in_savepoint(active_session: Any, sql_fn: Any) -> Any:
    """Run read-only Core SQL inside a connection savepoint without flushing ORM state."""
    if isinstance(active_session, Session):
        with active_session.no_autoflush:
            conn: Connection = active_session.connection()
            with conn.begin_nested():
                return sql_fn(conn)
    with active_session.begin_nested():
        return sql_fn(active_session)
