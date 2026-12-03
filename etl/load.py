# etl/load.py
"""
P3-T06 (Part 3): Atomic Star-Schema Loader into `analytics`.

Loads transformed dimensions, facts, DQ summary metrics, and invoice lineage
into `analytics` inside a single PostgreSQL transaction / savepoint so that:
- Repeated loads are 100% idempotent (deterministic row counts & checksums).
- Any failure mid-load rolls back completely, leaving zero partial tables/rows.
- Only the explicit `analytics` target schema can ever be mutated.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution
from data_quality.repairer import assert_mutable_schema, ensure_dq_audit_schema
from data_quality.rules._audit_common import quote_ident
from db.connection import get_session
from etl.extract import compute_schema_checksum
from etl.transform import TransformBundle

logger = get_logger(__name__)

ANALYTICS_TARGET_SCHEMAS: frozenset[str] = frozenset({"analytics"})

ANALYTICS_TABLE_ORDER: tuple[str, ...] = (
    "dim_branches",
    "dim_sales_people",
    "dim_customers",
    "dim_products",
    "dim_dates",
    "fact_invoices",
    "fact_invoice_items",
    "fact_payments",
    "fact_expenses",
    "fact_treasury_movements",
    "dq_summary_metrics",
)


def _validate_analytics_target(schema_name: str) -> str:
    safe = assert_mutable_schema(schema_name)
    if safe not in ANALYTICS_TARGET_SCHEMAS:
        raise PermissionError(
            f"ETL analytics loader target schema must be one of {sorted(ANALYTICS_TARGET_SCHEMAS)}, got {safe!r}"
        )
    return safe


def build_analytics_ddl(schema_name: str = "analytics") -> tuple[str, ...]:
    """Return idempotent DDL statements creating all 11 star-schema tables in `schema_name`."""
    safe = _validate_analytics_target(schema_name)
    q = quote_ident(safe)
    return (
        f"CREATE SCHEMA IF NOT EXISTS {q}",
        f"""
        CREATE TABLE IF NOT EXISTS {q}.dim_branches (
            branch_id INTEGER PRIMARY KEY,
            raw_branch_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            archived BOOLEAN NOT NULL DEFAULT FALSE,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            created_cairo_date DATE
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {q}.dim_sales_people (
            sales_person_id INTEGER PRIMARY KEY,
            raw_sales_person_id INTEGER NOT NULL,
            branch_id INTEGER REFERENCES {q}.dim_branches(branch_id),
            name TEXT NOT NULL,
            name_normalized TEXT,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            archived BOOLEAN NOT NULL DEFAULT FALSE,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            created_cairo_date DATE
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {q}.dim_customers (
            customer_id INTEGER PRIMARY KEY,
            raw_customer_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            name_normalized TEXT,
            phone_valid BOOLEAN,
            is_duplicate_suspect BOOLEAN NOT NULL DEFAULT FALSE,
            archived BOOLEAN NOT NULL DEFAULT FALSE,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            created_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ,
            created_cairo_date DATE
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {q}.dim_products (
            product_id INTEGER PRIMARY KEY,
            raw_product_id INTEGER NOT NULL,
            sku TEXT NOT NULL,
            name TEXT NOT NULL,
            name_normalized TEXT,
            canonical_product_name TEXT,
            category_id INTEGER,
            category_name TEXT,
            suggested_category TEXT,
            sale_price NUMERIC(12, 2) NOT NULL,
            cost_price NUMERIC(12, 2) NOT NULL,
            unit_margin NUMERIC(12, 2) NOT NULL,
            margin_pct NUMERIC(18, 6),
            margin_band TEXT NOT NULL,
            price_invalid BOOLEAN NOT NULL DEFAULT FALSE,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            archived BOOLEAN NOT NULL DEFAULT FALSE,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            created_cairo_date DATE
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {q}.dim_dates (
            date_key INTEGER PRIMARY KEY,
            calendar_date DATE NOT NULL UNIQUE,
            year INTEGER NOT NULL,
            quarter INTEGER NOT NULL,
            month INTEGER NOT NULL,
            month_name TEXT NOT NULL,
            week_of_year INTEGER NOT NULL,
            day_of_month INTEGER NOT NULL,
            day_of_week INTEGER NOT NULL,
            day_name TEXT NOT NULL,
            is_weekend BOOLEAN NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {q}.fact_invoices (
            invoice_id INTEGER PRIMARY KEY,
            staging_invoice_id INTEGER NOT NULL,
            raw_invoice_id INTEGER NOT NULL,
            invoice_number TEXT NOT NULL,
            customer_id INTEGER REFERENCES {q}.dim_customers(customer_id),
            branch_id INTEGER REFERENCES {q}.dim_branches(branch_id),
            sales_person_id INTEGER REFERENCES {q}.dim_sales_people(sales_person_id),
            supplier_id INTEGER,
            is_supplier_importer BOOLEAN NOT NULL DEFAULT FALSE,
            party_type TEXT,
            status TEXT NOT NULL,
            is_draft BOOLEAN NOT NULL DEFAULT FALSE,
            is_valid_order BOOLEAN NOT NULL,
            payment_status TEXT NOT NULL,
            subtotal NUMERIC(12, 2) NOT NULL,
            discount_type TEXT NOT NULL DEFAULT '',
            discount_value NUMERIC(12, 2) NOT NULL DEFAULT 0,
            discount_amount NUMERIC(12, 2) NOT NULL DEFAULT 0,
            shipping_price NUMERIC(12, 2) NOT NULL DEFAULT 0,
            total NUMERIC(12, 2) NOT NULL,
            paid_amount NUMERIC(12, 2) NOT NULL,
            remaining_amount NUMERIC(12, 2) NOT NULL,
            created_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ,
            cancelled_at TIMESTAMPTZ,
            cairo_date DATE REFERENCES {q}.dim_dates(calendar_date),
            date_key INTEGER,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            dq_flags TEXT NOT NULL DEFAULT '[]',
            etl_batch_id TEXT NOT NULL
        )
        """,
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_inv_date ON {q}.fact_invoices(cairo_date)",
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_inv_cust ON {q}.fact_invoices(customer_id)",
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_inv_branch ON {q}.fact_invoices(branch_id)",
        f"""
        CREATE TABLE IF NOT EXISTS {q}.fact_invoice_items (
            invoice_item_id INTEGER PRIMARY KEY,
            staging_item_id INTEGER NOT NULL,
            raw_item_id INTEGER NOT NULL,
            invoice_id INTEGER REFERENCES {q}.fact_invoices(invoice_id),
            product_id INTEGER REFERENCES {q}.dim_products(product_id),
            raw_product_id INTEGER,
            matched_product_id INTEGER,
            matched_product_name TEXT,
            product_name TEXT NOT NULL,
            manual_product BOOLEAN NOT NULL DEFAULT FALSE,
            is_valid_order BOOLEAN NOT NULL,
            cairo_date DATE REFERENCES {q}.dim_dates(calendar_date),
            date_key INTEGER,
            quantity NUMERIC(14, 3) NOT NULL,
            unit_sale_price NUMERIC(12, 2) NOT NULL,
            unit_cost_price NUMERIC(12, 2) NOT NULL,
            line_total NUMERIC(12, 2) NOT NULL,
            margin_amount NUMERIC(14, 2) NOT NULL,
            margin_pct NUMERIC(18, 6),
            margin_band TEXT NOT NULL,
            price_override_reason TEXT NOT NULL DEFAULT '',
            price_review_status TEXT NOT NULL DEFAULT 'ok',
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            etl_batch_id TEXT NOT NULL
        )
        """,
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_items_inv ON {q}.fact_invoice_items(invoice_id)",
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_items_prod ON {q}.fact_invoice_items(product_id)",
        f"""
        CREATE TABLE IF NOT EXISTS {q}.fact_payments (
            payment_id INTEGER PRIMARY KEY,
            staging_payment_id INTEGER NOT NULL,
            raw_payment_id INTEGER NOT NULL,
            receipt_number TEXT NOT NULL,
            invoice_id INTEGER REFERENCES {q}.fact_invoices(invoice_id),
            customer_id INTEGER REFERENCES {q}.dim_customers(customer_id),
            branch_id INTEGER REFERENCES {q}.dim_branches(branch_id),
            amount NUMERIC(12, 2) NOT NULL,
            method TEXT NOT NULL,
            has_proof BOOLEAN NOT NULL DEFAULT FALSE,
            is_valid_order BOOLEAN NOT NULL DEFAULT TRUE,
            paid_at TIMESTAMPTZ,
            cairo_date DATE REFERENCES {q}.dim_dates(calendar_date),
            date_key INTEGER,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            etl_batch_id TEXT NOT NULL
        )
        """,
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_pay_inv ON {q}.fact_payments(invoice_id)",
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_pay_date ON {q}.fact_payments(cairo_date)",
        f"""
        CREATE TABLE IF NOT EXISTS {q}.fact_expenses (
            expense_id INTEGER PRIMARY KEY,
            staging_expense_id INTEGER NOT NULL,
            raw_expense_id INTEGER NOT NULL,
            branch_id INTEGER REFERENCES {q}.dim_branches(branch_id),
            amount NUMERIC(12, 2) NOT NULL,
            method TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_by_id INTEGER,
            created_at TIMESTAMPTZ,
            cairo_date DATE REFERENCES {q}.dim_dates(calendar_date),
            date_key INTEGER,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            etl_batch_id TEXT NOT NULL
        )
        """,
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_exp_date ON {q}.fact_expenses(cairo_date)",
        f"""
        CREATE TABLE IF NOT EXISTS {q}.fact_treasury_movements (
            movement_key TEXT PRIMARY KEY,
            source_table TEXT NOT NULL,
            source_pk INTEGER NOT NULL,
            raw_source_pk INTEGER NOT NULL,
            branch_id INTEGER REFERENCES {q}.dim_branches(branch_id),
            method TEXT NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('IN', 'OUT')),
            amount NUMERIC(14, 2) NOT NULL,
            signed_amount NUMERIC(14, 2) NOT NULL,
            transaction_type TEXT,
            invoice_id INTEGER REFERENCES {q}.fact_invoices(invoice_id),
            partner_id INTEGER,
            event_at TIMESTAMPTZ,
            cairo_date DATE REFERENCES {q}.dim_dates(calendar_date),
            date_key INTEGER,
            dq_status TEXT NOT NULL DEFAULT 'CLEAN',
            etl_batch_id TEXT NOT NULL
        )
        """,
        f"CREATE INDEX IF NOT EXISTS ix_analytics_fact_treas_src ON {q}.fact_treasury_movements(source_table, cairo_date)",
        f"""
        CREATE TABLE IF NOT EXISTS {q}.dq_summary_metrics (
            metric_key TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            source_schema TEXT NOT NULL,
            metric_value NUMERIC(18, 4) NOT NULL,
            detail_json JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        f"ALTER TABLE {q}.dim_products ALTER COLUMN margin_pct TYPE NUMERIC(18, 6)",
        f"ALTER TABLE {q}.fact_invoice_items ALTER COLUMN margin_pct TYPE NUMERIC(18, 6)",
    )


def _grant_readonly_select(session: Session, schema_name: str) -> None:
    """Grant read-only SELECT on analytics star-schema tables to `amira_readonly` if the role exists."""
    q = quote_ident(schema_name)
    table_grants = "; ".join(
        f"EXECUTE 'GRANT SELECT ON {q}.{quote_ident(tbl)} TO amira_readonly'"
        for tbl in ANALYTICS_TABLE_ORDER
    )
    session.execute(
        text(
            "DO $$ BEGIN "
            "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'amira_readonly') THEN "
            f"EXECUTE 'GRANT USAGE ON SCHEMA {q} TO amira_readonly'; "
            f"{table_grants}; "
            "END IF; "
            "END $$"
        )
    )


# ---------------------------------------------------------------------------
# Output Model
# ---------------------------------------------------------------------------
class AnalyticsLoadSummary(BaseModel):
    """Summary of atomic star-schema loading into `analytics`."""

    etl_batch_id: str
    target_schema: str
    loaded_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    table_row_counts: dict[str, int] = Field(default_factory=dict)
    total_rows_loaded: int = 0
    lineage_links_written: int = 0
    analytics_checksum_sha256: str = ""


# ---------------------------------------------------------------------------
# Bulk Insert & Atomic Load Helpers
# ---------------------------------------------------------------------------
_JSONB_COLUMNS: dict[str, frozenset[str]] = {
    "dq_summary_metrics": frozenset({"detail_json"}),
}

_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "dim_branches": (
        "branch_id",
        "raw_branch_id",
        "name",
        "active",
        "archived",
        "dq_status",
        "created_cairo_date",
    ),
    "dim_sales_people": (
        "sales_person_id",
        "raw_sales_person_id",
        "branch_id",
        "name",
        "name_normalized",
        "active",
        "archived",
        "dq_status",
        "created_cairo_date",
    ),
    "dim_customers": (
        "customer_id",
        "raw_customer_id",
        "name",
        "name_normalized",
        "phone_valid",
        "is_duplicate_suspect",
        "archived",
        "dq_status",
        "created_at",
        "updated_at",
        "created_cairo_date",
    ),
    "dim_products": (
        "product_id",
        "raw_product_id",
        "sku",
        "name",
        "name_normalized",
        "canonical_product_name",
        "category_id",
        "category_name",
        "suggested_category",
        "sale_price",
        "cost_price",
        "unit_margin",
        "margin_pct",
        "margin_band",
        "price_invalid",
        "active",
        "archived",
        "dq_status",
        "created_cairo_date",
    ),
    "dim_dates": (
        "date_key",
        "calendar_date",
        "year",
        "quarter",
        "month",
        "month_name",
        "week_of_year",
        "day_of_month",
        "day_of_week",
        "day_name",
        "is_weekend",
    ),
    "fact_invoices": (
        "invoice_id",
        "staging_invoice_id",
        "raw_invoice_id",
        "invoice_number",
        "customer_id",
        "branch_id",
        "sales_person_id",
        "supplier_id",
        "is_supplier_importer",
        "party_type",
        "status",
        "is_draft",
        "is_valid_order",
        "payment_status",
        "subtotal",
        "discount_type",
        "discount_value",
        "discount_amount",
        "shipping_price",
        "total",
        "paid_amount",
        "remaining_amount",
        "created_at",
        "updated_at",
        "cancelled_at",
        "cairo_date",
        "date_key",
        "dq_status",
        "dq_flags",
        "etl_batch_id",
    ),
    "fact_invoice_items": (
        "invoice_item_id",
        "staging_item_id",
        "raw_item_id",
        "invoice_id",
        "product_id",
        "raw_product_id",
        "matched_product_id",
        "matched_product_name",
        "product_name",
        "manual_product",
        "is_valid_order",
        "cairo_date",
        "date_key",
        "quantity",
        "unit_sale_price",
        "unit_cost_price",
        "line_total",
        "margin_amount",
        "margin_pct",
        "margin_band",
        "price_override_reason",
        "price_review_status",
        "dq_status",
        "etl_batch_id",
    ),
    "fact_payments": (
        "payment_id",
        "staging_payment_id",
        "raw_payment_id",
        "receipt_number",
        "invoice_id",
        "customer_id",
        "branch_id",
        "amount",
        "method",
        "has_proof",
        "is_valid_order",
        "paid_at",
        "cairo_date",
        "date_key",
        "dq_status",
        "etl_batch_id",
    ),
    "fact_expenses": (
        "expense_id",
        "staging_expense_id",
        "raw_expense_id",
        "branch_id",
        "amount",
        "method",
        "reason",
        "created_by_id",
        "created_at",
        "cairo_date",
        "date_key",
        "dq_status",
        "etl_batch_id",
    ),
    "fact_treasury_movements": (
        "movement_key",
        "source_table",
        "source_pk",
        "raw_source_pk",
        "branch_id",
        "method",
        "direction",
        "amount",
        "signed_amount",
        "transaction_type",
        "invoice_id",
        "partner_id",
        "event_at",
        "cairo_date",
        "date_key",
        "dq_status",
        "etl_batch_id",
    ),
    "dq_summary_metrics": (
        "metric_key",
        "category",
        "source_schema",
        "metric_value",
        "detail_json",
        "computed_at",
    ),
}


def _insert_table_rows(
    session: Session,
    schema_name: str,
    table_name: str,
    rows: Sequence[dict[str, Any]],
) -> int:
    """Bulk-insert `rows` into `schema_name.table_name` cleanly via parameterized SQL."""
    if not rows:
        return 0
    cols = _TABLE_COLUMNS[table_name]
    jsonb_cols = _JSONB_COLUMNS.get(table_name, frozenset())
    col_sql = ", ".join(quote_ident(c) for c in cols)
    val_sql = ", ".join(f"CAST(:{c} AS jsonb)" if c in jsonb_cols else f":{c}" for c in cols)
    stmt = text(
        f"INSERT INTO {quote_ident(schema_name)}.{quote_ident(table_name)} ({col_sql}) VALUES ({val_sql})"
    )
    payload = [{c: row.get(c) for c in cols} for row in rows]
    try:
        session.execute(stmt, payload)
    except SQLAlchemyError as exc:
        raise RuntimeError(
            f"Bulk insert failed for {schema_name}.{table_name} ({len(payload)} rows): {type(exc).__name__}"
        ) from None
    return len(payload)


@log_execution("etl.load")
def load_analytics_schema(
    bundle: TransformBundle,
    *,
    session: Session | None = None,
    target_schema: str = "analytics",
    record_lineage: bool = True,
    transform_version: str = "1.0.0",
) -> AnalyticsLoadSummary:
    """
    Atomically create/refresh all 11 star-schema tables in `analytics` and optionally
    persist `dq_audit.lineage_links` records for `fact_invoices`.

    On any error, rolls back the entire transaction/savepoint so no partial tables or
    incomplete rows persist in `analytics`.
    """
    safe_target = _validate_analytics_target(target_schema)

    def _run_load(active_session: Session) -> AnalyticsLoadSummary:
        with active_session.begin_nested() if session is not None else nullcontext():
            for ddl_stmt in build_analytics_ddl(safe_target):
                active_session.execute(text(ddl_stmt))

            q_tgt = quote_ident(safe_target)
            # Use MVCC-safe DELETE in reverse FK order (no SERIAL/IDENTITY cols) so
            # concurrent REPEATABLE READ snapshots never see truncated empty tables.
            for tbl in reversed(ANALYTICS_TABLE_ORDER):
                active_session.execute(text(f"DELETE FROM {q_tgt}.{quote_ident(tbl)}"))

            counts: dict[str, int] = {}
            total_loaded = 0
            for tbl in ANALYTICS_TABLE_ORDER:
                rows = getattr(bundle, tbl)
                inserted = _insert_table_rows(active_session, safe_target, tbl, rows)
                counts[tbl] = inserted
                total_loaded += inserted

            _grant_readonly_select(active_session, safe_target)

            lineage_cnt = 0
            if record_lineage and bundle.lineage_records:
                ensure_dq_audit_schema(active_session)
                active_session.execute(
                    text(
                        "INSERT INTO dq_audit.repair_batches (batch_id, executed_by, status, notes) "
                        "VALUES (:bid, 'etl_load', 'COMPLETED', 'Analytics star-schema load batch') "
                        "ON CONFLICT (batch_id) DO NOTHING"
                    ),
                    {"bid": bundle.etl_batch_id},
                )
                active_session.execute(
                    text(
                        "INSERT INTO dq_audit.lineage_links "
                        "(entity_type, raw_pk, staging_pk, batch_id, transform_version) "
                        "VALUES (:entity_type, :raw_pk, :staging_pk, :batch_id, :transform_version)"
                    ),
                    [
                        {
                            "entity_type": rec["entity_type"],
                            "raw_pk": rec["raw_pk"],
                            "staging_pk": rec["staging_pk"],
                            "batch_id": bundle.etl_batch_id,
                            "transform_version": transform_version,
                        }
                        for rec in bundle.lineage_records
                    ],
                )
                lineage_cnt = len(bundle.lineage_records)

            active_session.flush()
            manifest = compute_schema_checksum(
                active_session,
                schema=safe_target,
                tables=ANALYTICS_TABLE_ORDER,
                exclude_columns=("etl_batch_id", "computed_at"),
            )
            return AnalyticsLoadSummary(
                etl_batch_id=bundle.etl_batch_id,
                target_schema=safe_target,
                table_row_counts=counts,
                total_rows_loaded=total_loaded,
                lineage_links_written=lineage_cnt,
                analytics_checksum_sha256=manifest.schema_checksum_sha256,
            )

    if session is not None:
        return _run_load(session)
    with get_session() as admin_session:
        return _run_load(admin_session)
