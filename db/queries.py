# db/queries.py
"""
Base metadata helpers and read-only query utilities across PostgreSQL schemas.

Supports inspecting table metadata, computing single-roundtrip schema row counts,
routing ORM queries to `raw` (immutable source) or `public` via `schema_translate_map`,
and fetching baseline operational counts without hardcoding raw business records.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from db.models import (
    ALL_MODELS,
    MODEL_BY_TABLE,
    Base,
    Invoice,
    OrderStatus,
)

ALLOWED_SCHEMAS: frozenset[str] = frozenset({"public", "raw", "staging", "analytics", "dq_audit"})


def validate_schema_name(schema: str) -> str:
    """Validate that a target PostgreSQL schema belongs to the project allowlist."""
    if schema not in ALLOWED_SCHEMAS:
        raise ValueError(
            f"Unsupported schema {schema!r}. Allowed schemas: {sorted(ALLOWED_SCHEMAS)}"
        )
    return schema


def get_table_model(table_name: str) -> type[Base]:
    """Return the SQLAlchemy ORM model class registered for `table_name`."""
    try:
        return MODEL_BY_TABLE[table_name]
    except KeyError as exc:
        raise KeyError(f"Unknown table name in ORM registry: {table_name!r}") from exc


def get_registered_table_names() -> list[str]:
    """Return all 42 ORM-registered table names in sorted order."""
    return sorted(MODEL_BY_TABLE.keys())


def get_model_inventory() -> dict[str, dict[str, Any]]:
    """Return structural metadata (columns, PKs, FKs) from the ORM registry."""
    inventory: dict[str, dict[str, Any]] = {}
    for model in ALL_MODELS:
        table = model.__table__
        inventory[table.name] = {
            "model_name": model.__name__,
            "column_count": len(table.columns),
            "pk_columns": [col.name for col in table.primary_key.columns],
            "fk_count": len(table.foreign_keys),
        }
    return inventory


def begin_repeatable_read_sync(session: Session) -> None:
    """Start an idle sync Session in a REPEATABLE READ snapshot when no tx is active."""
    in_tx = getattr(session, "in_transaction", None)
    conn_fn = getattr(session, "connection", None)
    if callable(in_tx) and in_tx() is False and callable(conn_fn):
        conn_fn(execution_options={"isolation_level": "REPEATABLE READ"})


def schema_execution_options(schema: str = "raw") -> dict[str, Any]:
    """
    Build SQLAlchemy execution_options to route unqualified ORM tables into `schema`
    (for example, read-only ORM queries against `raw` or `staging`).
    """
    validate_schema_name(schema)
    return {"schema_translate_map": {None: schema}}


@contextmanager
def schema_session(
    bind: Engine | Connection | None = None,
    *,
    schema: str = "raw",
) -> Generator[Session, None, None]:
    """
    Open a dedicated Session bound with `schema_translate_map` so ORM identity
    maps and relationship lazy loads stay strictly isolated to `schema`.
    Defaults to the non-superuser read-only app engine when `bind` is omitted.
    """
    exec_opts = schema_execution_options(schema)
    if bind is None:
        from db.connection import get_app_engine

        target_bind = get_app_engine()
    else:
        target_bind = bind

    mapped_bind = target_bind.execution_options(**exec_opts)
    session = Session(bind=mapped_bind, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()


def get_schema_table_names(session: Session, schema: str = "public") -> list[str]:
    """Query `information_schema.tables` for all base tables in `schema`."""
    validate_schema_name(schema)
    rows = session.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = :schema AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        ),
        {"schema": schema},
    ).scalars()
    return list(rows)


def get_schema_row_counts(session: Session, schema: str = "public") -> dict[str, int]:
    """
    Return exact row counts for all base tables in `schema` using one SQL roundtrip.
    Never modifies data and handles empty tables cleanly (`0`).
    """
    validate_schema_name(schema)
    rows = session.execute(
        text(
            """
            SELECT
                c.relname AS table_name,
                (xpath('/row/cnt/text()', query_to_xml(
                    format('SELECT count(*) AS cnt FROM %I.%I', n.nspname, c.relname),
                    false, true, ''
                )))[1]::text::bigint AS row_cnt
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema
              AND c.relkind IN ('r', 'p')
            ORDER BY c.relname
            """
        ),
        {"schema": schema},
    ).all()
    return {row.table_name: int(row.row_cnt) for row in rows}


def partition_empty_tables(
    session: Session, schema: str = "public"
) -> tuple[dict[str, int], list[str]]:
    """
    Split `schema` tables into `(populated_counts, empty_table_names)`.
    Useful for diagnostics/profiling where the 17 zero-row tables skip row rules.
    """
    counts = get_schema_row_counts(session, schema=schema)
    populated = {tbl: cnt for tbl, cnt in counts.items() if cnt > 0}
    empty = [tbl for tbl, cnt in counts.items() if cnt == 0]
    return populated, empty


def fetch_invoice_summary_counts(
    session: Session,
    *,
    schema: str = "raw",
) -> dict[str, Any]:
    """
    Fetch read-only summary counts from `invoices` inside `schema` in a single
    snapshot-consistent SQL query using `schema_translate_map`.
    """
    exec_opts = schema_execution_options(schema)

    total_count, cancelled_count, draft_count, min_created, max_created = session.execute(
        select(
            func.count(Invoice.id),
            func.count(Invoice.id).filter(Invoice.status == OrderStatus.CANCELLED),
            func.count(Invoice.id).filter(Invoice.is_draft.is_(True)),
            func.min(Invoice.created_at),
            func.max(Invoice.created_at),
        ),
        execution_options=exec_opts,
    ).one()

    total_int = int(total_count or 0)
    cancelled_int = int(cancelled_count or 0)
    draft_int = int(draft_count or 0)

    return {
        "schema": schema,
        "total_invoices": total_int,
        "cancelled_invoices": cancelled_int,
        "active_non_cancelled": int(total_int - cancelled_int),
        "draft_invoices": draft_int,
        "min_created_at": min_created,
        "max_created_at": max_created,
    }
