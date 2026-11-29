# data_quality/rules/_utils.py
"""Shared non-PII security, identifier quoting, error, and export utilities for DQ rules."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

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

SENSITIVE_PK_TOKENS = ("phone", "mobile", "email", "gmail", "password", "secret", "token")


def quote_ident(ident: str) -> str:
    """Escape and double-quote a PostgreSQL identifier."""
    if not ident or "\x00" in ident:
        raise ValueError(f"Invalid PostgreSQL identifier: {ident!r}")
    return '"' + ident.replace('"', '""') + '"'


def is_sensitive_pk_column(col_name: str) -> bool:
    """Return True when a primary key column name may contain sensitive PII or secrets."""
    lower = col_name.lower()
    return lower in SENSITIVE_FIELD_COLUMNS or any(tok in lower for tok in SENSITIVE_PK_TOKENS)


def redact_pk_value(col: str, val: Any) -> str:
    """Return a deterministic opaque identifier for a sensitive PK component."""
    digest = hashlib.sha256(f"{col}:{val}".encode()).hexdigest()[:12]
    return f"redacted:{digest}"


def format_safe_record_id(row: Mapping[str, Any], pk_cols: list[str], row_idx: int) -> int | str:
    """Extract row identifier while hashing sensitive PK columns and composite components."""
    if not pk_cols:
        return row_idx

    if len(pk_cols) == 1:
        col = pk_cols[0]
        raw_pk = row[col]
        if is_sensitive_pk_column(col) and raw_pk is not None:
            return redact_pk_value(col, raw_pk)
        return raw_pk

    parts: list[Any] = []
    for col in pk_cols:
        raw_val = row[col]
        if is_sensitive_pk_column(col) and raw_val is not None:
            parts.append(redact_pk_value(col, raw_val))
        elif raw_val is None or isinstance(raw_val, (int, float, bool)):
            parts.append(raw_val)
        else:
            parts.append(str(raw_val))
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def classify_scan_error(exc: Exception) -> str:
    """Map an exception onto an allowlisted failure code without payload details."""
    if isinstance(exc, SQLAlchemyError):
        return "SQL_QUERY_FAILED"
    if isinstance(exc, ValueError):
        return "INVALID_IDENTIFIER"
    return "SCAN_FAILED"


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
        raise ValueError(f"json_path and markdown_path must be distinct files: {json_target}")
    return json_target, md_target
