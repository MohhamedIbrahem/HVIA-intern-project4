# etl/extract.py
"""
P3-T06 (Part 1): Read-Only Schema Extraction & Checksums (`raw` & `staging`).

Extracts tables deterministically (ordered by primary key) and computes
cryptographic SHA-256 table/schema checksums plus exact `Decimal` financial
totals so the ETL pipeline can prove:
1. `raw` remains 100% unmodified before and after every pipeline execution.
2. Repeated runs over identical inputs produce identical row counts and checksums.
3. No raw PII is ever emitted to logs or serialized summaries.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution
from data_quality.rules._audit_common import quote_ident, resolve_row_key_columns
from db.connection import get_app_session
from db.inspector import SchemaMetadata, inspect_schema
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

# Core business tables required/read by the P3-T06 ETL pipeline
DEFAULT_ETL_SOURCE_TABLES: tuple[str, ...] = (
    "branches",
    "categories",
    "customers",
    "expenses",
    "invoice_items",
    "invoices",
    "manual_product_suggestions",
    "partner_transactions",
    "partners",
    "payment_proofs",
    "payments",
    "products",
    "refunds",
    "sales_people",
    "sales_targets",
    "supplier_payments",
    "treasury_additions",
    "users",
)

# `(table_name, expression_sql, metric_key)` financial invariants tracked in manifests
FINANCIAL_CHECKSUM_SPECS: tuple[tuple[str, str, str], ...] = (
    ("invoices", "COALESCE(SUM(total), 0)", "invoices.total_sum"),
    ("invoices", "COALESCE(SUM(subtotal), 0)", "invoices.subtotal_sum"),
    ("invoices", "COALESCE(SUM(paid_amount), 0)", "invoices.paid_amount_sum"),
    ("invoices", "COALESCE(SUM(remaining_amount), 0)", "invoices.remaining_amount_sum"),
    ("invoice_items", "COALESCE(SUM(line_total), 0)", "invoice_items.line_total_sum"),
    ("invoice_items", "COALESCE(SUM(unit_sale_price * quantity), 0)", "invoice_items.computed_line_sum"),
    ("payments", "COALESCE(SUM(amount), 0)", "payments.amount_sum"),
    ("expenses", "COALESCE(SUM(amount), 0)", "expenses.amount_sum"),
    ("treasury_additions", "COALESCE(SUM(amount), 0)", "treasury_additions.amount_sum"),
    ("partner_transactions", "COALESCE(SUM(amount), 0)", "partner_transactions.amount_sum"),
    ("refunds", "COALESCE(SUM(amount), 0)", "refunds.amount_sum"),
    ("supplier_payments", "COALESCE(SUM(amount), 0)", "supplier_payments.amount_sum"),
)


# ---------------------------------------------------------------------------
# Typed Manifest Models
# ---------------------------------------------------------------------------
class TableChecksum(BaseModel):
    """Deterministic row count and SHA-256 content checksum for one extracted table."""

    table_name: str
    row_count: int
    content_sha256: str


class ExtractManifest(BaseModel):
    """Schema-level extraction manifest (counts, SHA-256 checksums, financial totals)."""

    schema_name: str
    extracted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    table_count: int = 0
    total_rows: int = 0
    schema_checksum_sha256: str = ""
    tables: dict[str, TableChecksum] = Field(default_factory=dict)
    financial_totals: dict[str, Decimal] = Field(default_factory=dict)


class ExtractedDataset(BaseModel):
    """In-memory deterministic snapshot of extracted tables plus its checksum manifest."""

    manifest: ExtractManifest
    rows_by_table: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Serialization & Integrity Helpers
# ---------------------------------------------------------------------------
def _json_safe_cell(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, Decimal):
        return f"dec:{val.normalize()}"
    if isinstance(val, datetime):
        norm = val.astimezone(UTC) if val.tzinfo is not None else val.replace(tzinfo=UTC)
        return f"dt:{norm.isoformat()}"
    if isinstance(val, date):
        return f"d:{val.isoformat()}"
    if isinstance(val, (list, dict)):
        return json.dumps(val, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return str(val)


def _sortable_cell(val: Any) -> tuple[int, Any]:
    """Return a total-ordered, None-safe sort key for deterministic PK-less row sorting."""
    if val is None:
        return (0, "")
    if isinstance(val, bool):
        return (1, int(val))
    if isinstance(val, (int, float, Decimal)):
        try:
            dec = Decimal(str(val))
            if dec.is_finite():
                return (2, dec)
        except ArithmeticError:
            pass
        return (7, str(val))
    if isinstance(val, datetime):
        norm = val.astimezone(UTC) if val.tzinfo is not None else val.replace(tzinfo=UTC)
        return (3, norm.isoformat())
    if isinstance(val, date):
        return (4, val.isoformat())
    if isinstance(val, str):
        return (5, val)
    if isinstance(val, (list, dict)):
        return (6, json.dumps(val, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    return (7, str(val))


def _hash_table_rows(
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
    *,
    exclude_columns: Sequence[str] = (),
) -> str:
    """Compute a deterministic SHA-256 checksum across ordered rows (columns sorted)."""
    hasher = hashlib.sha256()
    excluded = set(exclude_columns)
    sorted_cols = sorted(c for c in columns if c not in excluded)
    hasher.update(json.dumps(sorted_cols, ensure_ascii=False).encode("utf-8"))
    for row in rows:
        encoded = json.dumps(
            [_json_safe_cell(row.get(c)) for c in sorted_cols],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        hasher.update(b"\n")
        hasher.update(encoded.encode("utf-8"))
    return hasher.hexdigest()


def _compute_financial_totals(
    session: Session,
    schema: str,
    meta: SchemaMetadata,
) -> dict[str, Decimal]:
    """Compute exact `Decimal` financial aggregates across populated tables in `schema`."""
    totals: dict[str, Decimal] = {}
    q_schema = quote_ident(schema)
    for tbl_name, agg_sql, metric_key in FINANCIAL_CHECKSUM_SPECS:
        if tbl_name not in meta.tables:
            continue
        col_names = {c.name for c in meta.tables[tbl_name].columns}
        # Skip spec if required column does not exist on synthetic partial fixtures
        if tbl_name == "invoices" and metric_key.endswith("total_sum") and "total" not in col_names:
            continue
        if tbl_name == "invoices" and metric_key.endswith("subtotal_sum") and "subtotal" not in col_names:
            continue
        if tbl_name == "invoices" and metric_key.endswith("paid_amount_sum") and "paid_amount" not in col_names:
            continue
        if (
            tbl_name == "invoices"
            and metric_key.endswith("remaining_amount_sum")
            and "remaining_amount" not in col_names
        ):
            continue
        if tbl_name == "invoice_items" and metric_key.endswith("line_total_sum") and "line_total" not in col_names:
            continue
        if (
            tbl_name == "invoice_items"
            and metric_key.endswith("computed_line_sum")
            and not ({"unit_sale_price", "quantity"} <= col_names)
        ):
            continue
        val = session.execute(
            text(f"SELECT {agg_sql} FROM {q_schema}.{quote_ident(tbl_name)}")
        ).scalar_one()
        totals[metric_key] = Decimal(str(val or 0)).quantize(Decimal("0.01"))
    return totals


# ---------------------------------------------------------------------------
# Public Extractors
# ---------------------------------------------------------------------------
def _extract_in_session(
    session: Session,
    *,
    schema: str,
    table_names: Sequence[str] | None,
    keep_rows: bool,
    exclude_columns: Sequence[str] = (),
) -> ExtractedDataset:
    safe_schema = validate_schema_name(schema)
    meta = inspect_schema(schema=safe_schema, session=session)
    if not meta.tables:
        raise ValueError(f"Schema {safe_schema!r} does not exist or contains no tables.")

    target_tables = (
        sorted(set(table_names) & set(meta.tables.keys()))
        if table_names is not None
        else sorted(meta.tables.keys())
    )

    q_schema = quote_ident(safe_schema)
    table_checksums: dict[str, TableChecksum] = {}
    rows_by_table: dict[str, list[dict[str, Any]]] = {}
    schema_hasher = hashlib.sha256()
    total_rows = 0

    for tbl_name in target_tables:
        t_meta = meta.tables[tbl_name]
        pk_cols = resolve_row_key_columns(t_meta)
        col_names = [c.name for c in t_meta.columns]
        order_sql = f" ORDER BY {', '.join(quote_ident(c) for c in pk_cols)}" if pk_cols else ""
        q_tbl = quote_ident(tbl_name)
        raw_rows = session.execute(text(f"SELECT * FROM {q_schema}.{q_tbl}{order_sql}")).mappings().all()
        materialized = [dict(r) for r in raw_rows]
        if not pk_cols and materialized:
            materialized.sort(key=lambda r: [_sortable_cell(r.get(c)) for c in sorted(col_names)])

        digest = _hash_table_rows(col_names, materialized, exclude_columns=exclude_columns)
        cnt = len(materialized)
        table_checksums[tbl_name] = TableChecksum(
            table_name=tbl_name,
            row_count=cnt,
            content_sha256=digest,
        )
        schema_hasher.update(f"{tbl_name}:{cnt}:{digest}\n".encode())
        total_rows += cnt
        if keep_rows:
            rows_by_table[tbl_name] = materialized

    fin_totals = _compute_financial_totals(session, safe_schema, meta)
    manifest = ExtractManifest(
        schema_name=safe_schema,
        table_count=len(target_tables),
        total_rows=total_rows,
        schema_checksum_sha256=schema_hasher.hexdigest(),
        tables=table_checksums,
        financial_totals=fin_totals,
    )
    return ExtractedDataset(manifest=manifest, rows_by_table=rows_by_table)


@log_execution("etl.extract")
def compute_schema_checksum(
    session: Session | None = None,
    *,
    schema: str = "raw",
    tables: Sequence[str] | None = None,
    exclude_columns: Sequence[str] = (),
) -> ExtractManifest:
    """Compute a deterministic SHA-256 + financial manifest for `schema` without mutating DB."""
    if session is None:
        with get_app_session() as app_session:
            begin_repeatable_read_sync(app_session)
            return _extract_in_session(
                app_session,
                schema=schema,
                table_names=tables,
                keep_rows=False,
                exclude_columns=exclude_columns,
            ).manifest
    begin_repeatable_read_sync(session)
    return _extract_in_session(
        session,
        schema=schema,
        table_names=tables,
        keep_rows=False,
        exclude_columns=exclude_columns,
    ).manifest


@log_execution("etl.extract")
def extract_schema_tables(
    session: Session | None = None,
    *,
    schema: str = "raw",
    table_names: Sequence[str] | None = None,
) -> ExtractedDataset:
    """Extract tables deterministically from `schema` alongside SHA-256 baseline checksums."""
    if session is None:
        with get_app_session() as app_session:
            begin_repeatable_read_sync(app_session)
            return _extract_in_session(
                app_session, schema=schema, table_names=table_names, keep_rows=True
            )
    begin_repeatable_read_sync(session)
    return _extract_in_session(session, schema=schema, table_names=table_names, keep_rows=True)


def verify_source_integrity(before: ExtractManifest, after: ExtractManifest) -> None:
    """Raise `RuntimeError` if `raw` checksums, row counts, or financial totals changed."""
    if before.schema_name != after.schema_name:
        raise ValueError(
            f"Manifest schema mismatch: {before.schema_name!r} vs {after.schema_name!r}"
        )
    if (
        before.total_rows != after.total_rows
        or before.schema_checksum_sha256 != after.schema_checksum_sha256
        or before.financial_totals != after.financial_totals
    ):
        raise RuntimeError(
            f"IMMUTABILITY VIOLATION: Source schema {before.schema_name!r} changed during ETL "
            f"(rows {before.total_rows}->{after.total_rows}, "
            f"checksum {before.schema_checksum_sha256[:12]}->{after.schema_checksum_sha256[:12]})."
        )
