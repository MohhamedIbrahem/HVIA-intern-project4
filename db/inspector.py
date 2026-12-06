# db/inspector.py
"""
Programmatic PostgreSQL schema, constraint, index, and relationship inspector.

Queries `information_schema` and `pg_catalog` (metadata only — zero raw business
records or PII) to inventory tables, columns, ENUM types, constraints, indexes,
foreign-key dependency graphs, and structural weak/missing constraints.

Exports:
- `reports/schema_metadata.json` (gitignored structured metadata)
- `docs/schema_documentation.md` (committed human-readable schema reference)
"""

from __future__ import annotations

import argparse
import os
import re
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from db.connection import get_app_session
from db.queries import get_schema_row_counts, validate_schema_name

logger = get_logger(__name__)

DEFAULT_JSON_REPORT_PATH = PROJECT_ROOT / "reports" / "schema_metadata.json"
DEFAULT_MARKDOWN_DOC_PATH = PROJECT_ROOT / "docs" / "schema_documentation.md"

_FK_ACTION_MAP: dict[str, str] = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}

_SENSITIVE_UNIQUE_COL_NAMES = frozenset({"phone", "email", "gmail", "mobile"})
_CATEGORICAL_COL_TOKENS = ("status", "type", "method", "kind", "channel", "frequency")


# ---------------------------------------------------------------------------
# Typed Metadata Models (Strictly Structural — Zero PII / Business Rows)
# ---------------------------------------------------------------------------
class ColumnMetadata(BaseModel):
    """Metadata describing a single PostgreSQL column."""

    name: str
    ordinal_position: int
    data_type: str
    formatted_type: str
    udt_name: str
    is_nullable: bool
    default: str | None = None
    max_length: int | None = None
    numeric_precision: int | None = None
    numeric_scale: int | None = None
    comment: str | None = None


class ForeignKeyMetadata(BaseModel):
    """Metadata describing a FOREIGN KEY constraint."""

    constraint_name: str
    columns: list[str]
    referred_schema: str
    referred_table: str
    referred_columns: list[str]
    on_update: str
    on_delete: str


class UniqueConstraintMetadata(BaseModel):
    """Metadata describing an explicit UNIQUE constraint or unique index."""

    name: str
    columns: list[str]
    source: Literal["constraint", "unique_index"]


class CheckConstraintMetadata(BaseModel):
    """Metadata describing an explicit CHECK constraint."""

    constraint_name: str
    definition: str
    columns: list[str] = Field(default_factory=list)


class IndexMetadata(BaseModel):
    """Metadata describing a PostgreSQL index."""

    name: str
    columns: list[str]
    key_columns: list[str] | None = None
    is_unique: bool
    is_primary: bool
    is_valid: bool = True
    predicate: str | None = None
    access_method: str
    definition: str

    @property
    def effective_key_columns(self) -> list[str]:
        """Return index key columns (excluding PostgreSQL `INCLUDE` columns)."""
        return self.key_columns if self.key_columns is not None else self.columns


class TableMetadata(BaseModel):
    """Complete structural metadata for one database table."""

    name: str
    row_count: int = 0
    column_count: int = 0
    is_empty: bool = False
    comment: str | None = None
    columns: list[ColumnMetadata] = Field(default_factory=list)
    primary_key: list[str] = Field(default_factory=list)
    foreign_keys: list[ForeignKeyMetadata] = Field(default_factory=list)
    unique_constraints: list[UniqueConstraintMetadata] = Field(default_factory=list)
    check_constraints: list[CheckConstraintMetadata] = Field(default_factory=list)
    indexes: list[IndexMetadata] = Field(default_factory=list)


class EnumMetadata(BaseModel):
    """PostgreSQL native ENUM type and ordered labels."""

    name: str
    schema_name: str
    labels: list[str]


class WeakConstraintFinding(BaseModel):
    """Identified missing or weak structural constraint (metadata-only finding)."""

    table: str
    column: str | None = None
    finding_type: str
    severity: Literal["HIGH", "MEDIUM", "LOW", "INFO"]
    description: str


class SchemaMetadata(BaseModel):
    """Complete catalog inspection output for one PostgreSQL schema."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    table_count: int = 0
    populated_table_count: int = 0
    empty_table_count: int = 0
    empty_tables: list[str] = Field(default_factory=list)
    total_rows: int = 0
    enum_count: int = 0
    enums: list[EnumMetadata] = Field(default_factory=list)
    tables: dict[str, TableMetadata] = Field(default_factory=dict)
    fk_graph: dict[str, list[str]] = Field(default_factory=dict)
    reverse_fk_graph: dict[str, list[str]] = Field(default_factory=dict)
    weak_constraints: list[WeakConstraintFinding] = Field(default_factory=list)


def _empty_schema_metadata(schema: str) -> SchemaMetadata:
    """Build an empty SchemaMetadata instance for invalid or absent schemas."""
    return SchemaMetadata(schema_name=schema)


# ---------------------------------------------------------------------------
# Internal Catalog Queries
# ---------------------------------------------------------------------------
def _schema_exists(session: Session, schema: str) -> bool:
    """Return True when `schema` exists in `pg_namespace`."""
    found = session.execute(
        text("SELECT 1 FROM pg_namespace WHERE nspname = :schema"),
        {"schema": schema},
    ).scalar()
    return found is not None


def _fetch_table_comments(session: Session, schema: str) -> dict[str, str | None]:
    """Query `pg_class` + `obj_description` for all base/partitioned tables in `schema`."""
    rows = session.execute(
        text(
            """
            SELECT
                c.relname AS table_name,
                obj_description(c.oid, 'pg_class') AS table_comment
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema
              AND c.relkind IN ('r', 'p')
            ORDER BY c.relname
            """
        ),
        {"schema": schema},
    ).all()
    return {row.table_name: row.table_comment for row in rows}


def _fetch_columns(session: Session, schema: str) -> dict[str, list[ColumnMetadata]]:
    """Query `information_schema.columns` + `pg_catalog` details grouped by table name."""
    rows = session.execute(
        text(
            """
            SELECT
                isc.table_name,
                isc.column_name,
                isc.ordinal_position,
                isc.data_type,
                format_type(a.atttypid, a.atttypmod) AS formatted_type,
                isc.udt_name,
                (isc.is_nullable = 'YES') AS is_nullable,
                isc.column_default,
                isc.character_maximum_length,
                isc.numeric_precision,
                isc.numeric_scale,
                col_description(c.oid, a.attnum) AS column_comment
            FROM information_schema.columns isc
            JOIN pg_namespace n ON n.nspname = isc.table_schema
            JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = isc.table_name
            JOIN pg_attribute a ON a.attrelid = c.oid
                AND a.attname = isc.column_name
                AND a.attnum > 0
                AND NOT a.attisdropped
            WHERE isc.table_schema = :schema
            ORDER BY isc.table_name, isc.ordinal_position
            """
        ),
        {"schema": schema},
    ).all()

    cols_by_table: dict[str, list[ColumnMetadata]] = defaultdict(list)
    for row in rows:
        cols_by_table[row.table_name].append(
            ColumnMetadata(
                name=row.column_name,
                ordinal_position=int(row.ordinal_position),
                data_type=row.data_type,
                formatted_type=row.formatted_type,
                udt_name=row.udt_name,
                is_nullable=bool(row.is_nullable),
                default=row.column_default,
                max_length=row.character_maximum_length,
                numeric_precision=row.numeric_precision,
                numeric_scale=row.numeric_scale,
                comment=row.column_comment,
            )
        )
    return dict(cols_by_table)


def _fetch_enums(session: Session, schema: str) -> list[EnumMetadata]:
    """
    Fetch PostgreSQL ENUM types either owned by `schema` or referenced by columns
    inside `schema` (essential when inspecting `raw`, which uses `public` ENUMs).
    """
    rows = session.execute(
        text(
            """
            SELECT DISTINCT
                tn.nspname AS enum_schema,
                t.typname AS enum_name,
                e.enumsortorder,
                e.enumlabel
            FROM pg_type t
            JOIN pg_namespace tn ON tn.oid = t.typnamespace
            JOIN pg_enum e ON e.enumtypid = t.oid
            WHERE t.typtype = 'e'
              AND (
                  tn.nspname = :schema
                  OR EXISTS (
                      SELECT 1
                      FROM pg_attribute a
                      JOIN pg_class c ON c.oid = a.attrelid
                      JOIN pg_namespace cn ON cn.oid = c.relnamespace
                      WHERE cn.nspname = :schema
                        AND c.relkind IN ('r', 'p')
                        AND a.attnum > 0
                        AND NOT a.attisdropped
                        AND a.atttypid IN (t.oid, t.typarray)
                  )
              )
            ORDER BY tn.nspname, t.typname, e.enumsortorder
            """
        ),
        {"schema": schema},
    ).all()

    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for row in rows:
        grouped[(row.enum_schema, row.enum_name)].append(row.enumlabel)

    return [
        EnumMetadata(name=name, schema_name=enum_schema, labels=labels)
        for (enum_schema, name), labels in grouped.items()
    ]


def _fetch_constraints(
    session: Session,
    schema: str,
) -> tuple[
    dict[str, list[str]],
    dict[str, list[ForeignKeyMetadata]],
    dict[str, list[UniqueConstraintMetadata]],
    dict[str, list[CheckConstraintMetadata]],
]:
    """Query `pg_constraint` for PK, FK, UNIQUE, and explicit CHECK constraints."""
    pks: dict[str, list[str]] = defaultdict(list)
    fks: dict[str, list[ForeignKeyMetadata]] = defaultdict(list)
    uniques: dict[str, list[UniqueConstraintMetadata]] = defaultdict(list)
    checks: dict[str, list[CheckConstraintMetadata]] = defaultdict(list)

    rows = session.execute(
        text(
            """
            SELECT
                cls.relname AS table_name,
                c.conname AS constraint_name,
                c.contype::text AS contype,
                pg_get_constraintdef(c.oid, true) AS condef,
                rn.nspname AS ref_schema,
                rcls.relname AS ref_table,
                c.confupdtype::text AS confupdtype,
                c.confdeltype::text AS confdeltype,
                ARRAY(
                    SELECT a.attname
                    FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                    JOIN pg_attribute a ON a.attrelid = cls.oid AND a.attnum = k.attnum
                    ORDER BY k.ord
                ) AS local_cols,
                ARRAY(
                    SELECT ra.attname
                    FROM unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord)
                    JOIN pg_attribute ra ON ra.attrelid = rcls.oid AND ra.attnum = fk.attnum
                    ORDER BY fk.ord
                ) AS ref_cols
            FROM pg_constraint c
            JOIN pg_class cls ON cls.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = c.connamespace
            LEFT JOIN pg_class rcls ON rcls.oid = c.confrelid
            LEFT JOIN pg_namespace rn ON rn.oid = rcls.relnamespace
            WHERE n.nspname = :schema
              AND c.contype IN ('p', 'f', 'u', 'c')
            ORDER BY cls.relname, c.contype, c.conname
            """
        ),
        {"schema": schema},
    ).all()

    for row in rows:
        cols = list(row.local_cols or [])
        if row.contype == "p":
            pks[row.table_name] = cols
        elif row.contype == "f":
            fks[row.table_name].append(
                ForeignKeyMetadata(
                    constraint_name=row.constraint_name,
                    columns=cols,
                    referred_schema=row.ref_schema or schema,
                    referred_table=row.ref_table or "",
                    referred_columns=list(row.ref_cols or []),
                    on_update=_FK_ACTION_MAP.get(row.confupdtype or "a", "NO ACTION"),
                    on_delete=_FK_ACTION_MAP.get(row.confdeltype or "a", "NO ACTION"),
                )
            )
        elif row.contype == "u":
            uniques[row.table_name].append(
                UniqueConstraintMetadata(
                    name=row.constraint_name,
                    columns=cols,
                    source="constraint",
                )
            )
        elif row.contype == "c":
            checks[row.table_name].append(
                CheckConstraintMetadata(
                    constraint_name=row.constraint_name,
                    definition=row.condef,
                    columns=cols,
                )
            )

    return dict(pks), dict(fks), dict(uniques), dict(checks)


def _fetch_indexes(session: Session, schema: str) -> dict[str, list[IndexMetadata]]:
    """Query `pg_index` and `pg_am` for all table indexes in `schema`."""
    rows = session.execute(
        text(
            """
            SELECT
                tbl.relname AS table_name,
                icls.relname AS index_name,
                ix.indisunique AS is_unique,
                ix.indisprimary AS is_primary,
                ix.indisvalid AS is_valid,
                am.amname AS access_method,
                pg_get_indexdef(ix.indexrelid) AS index_def,
                pg_get_expr(ix.indpred, ix.indrelid) AS index_predicate,
                ARRAY(
                    SELECT COALESCE(a.attname, pg_get_indexdef(ix.indexrelid, k.ord::int, true))
                    FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord)
                    LEFT JOIN pg_attribute a ON a.attrelid = tbl.oid AND a.attnum = k.attnum
                    WHERE k.ord <= ix.indnkeyatts
                    ORDER BY k.ord
                ) AS key_cols,
                ARRAY(
                    SELECT COALESCE(a.attname, pg_get_indexdef(ix.indexrelid, k.ord::int, true))
                    FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord)
                    LEFT JOIN pg_attribute a ON a.attrelid = tbl.oid AND a.attnum = k.attnum
                    ORDER BY k.ord
                ) AS index_cols
            FROM pg_index ix
            JOIN pg_class tbl ON tbl.oid = ix.indrelid
            JOIN pg_namespace n ON n.oid = tbl.relnamespace
            JOIN pg_class icls ON icls.oid = ix.indexrelid
            JOIN pg_am am ON am.oid = icls.relam
            WHERE n.nspname = :schema
              AND tbl.relkind IN ('r', 'p')
            ORDER BY tbl.relname, icls.relname
            """
        ),
        {"schema": schema},
    ).all()

    indexes_by_table: dict[str, list[IndexMetadata]] = defaultdict(list)
    for row in rows:
        indexes_by_table[row.table_name].append(
            IndexMetadata(
                name=row.index_name,
                columns=list(row.index_cols or []),
                key_columns=list(row.key_cols or []),
                is_unique=bool(row.is_unique),
                is_primary=bool(row.is_primary),
                is_valid=bool(row.is_valid),
                predicate=row.index_predicate,
                access_method=row.access_method,
                definition=row.index_def,
            )
        )
    return dict(indexes_by_table)


# ---------------------------------------------------------------------------
# Graph & Weak-Constraint Analysis (Purely Metadata-Based)
# ---------------------------------------------------------------------------
def _format_fk_target(fk: ForeignKeyMetadata, schema_name: str | None) -> str:
    """Return bare table name for local FKs and `schema.table` for external FKs."""
    if not fk.referred_table:
        return ""
    if schema_name is not None and fk.referred_schema != schema_name:
        return f"{fk.referred_schema}.{fk.referred_table}"
    return fk.referred_table


def _check_covers_column(chk: CheckConstraintMetadata, col_name: str) -> bool:
    """Return True when `chk` covers `col_name` via catalog columns or definition text."""
    if chk.columns:
        return col_name in chk.columns
    return bool(re.search(rf"\b{re.escape(col_name)}\b", chk.definition))


def _build_fk_graphs(
    tables: dict[str, TableMetadata],
    schema_name: str | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Compute sorted `table -> parent_tables` and `parent -> child_tables` graphs."""
    fk_graph: dict[str, list[str]] = {}
    reverse_acc: dict[str, set[str]] = {tbl: set() for tbl in tables}

    for tbl_name in sorted(tables):
        parents = sorted(
            {
                target
                for fk in tables[tbl_name].foreign_keys
                if (target := _format_fk_target(fk, schema_name))
            }
        )
        fk_graph[tbl_name] = parents
        for parent in parents:
            reverse_acc.setdefault(parent, set()).add(tbl_name)

    reverse_fk_graph = {tbl: sorted(children) for tbl, children in sorted(reverse_acc.items())}
    return fk_graph, reverse_fk_graph


def detect_weak_constraints(
    tables: dict[str, TableMetadata],
    schema_name: str | None = None,
) -> list[WeakConstraintFinding]:
    """
    Analyze table structures for missing/weak constraints without querying data:
    - Non-unique phone/email/mobile identifier columns (e.g. customers.phone)
    - Integer `*_id` columns missing FK constraints (e.g. invoice_items.price_reviewed_by_id)
    - Unindexed FK columns
    - Unconstrained categorical text fields lacking ENUM or CHECK constraints
    - Zero CHECK constraints on monetary/quantity tables
    - Foreign keys pointing to empty reference tables (e.g. products.category_id -> categories)
    """
    findings: list[WeakConstraintFinding] = []

    for tbl_name in sorted(tables):
        tbl = tables[tbl_name]
        pk_tuple = tuple(tbl.primary_key)
        unique_col_sets: set[tuple[str, ...]] = {
            tuple(uq.columns) for uq in tbl.unique_constraints if uq.columns
        }
        unique_col_sets.update(
            tuple(key_cols)
            for idx in tbl.indexes
            if idx.is_unique
            and idx.is_valid
            and not idx.predicate
            and (key_cols := idx.effective_key_columns)
        )
        indexed_prefixes: set[tuple[str, ...]] = {
            tuple(key_cols[:i])
            for idx in tbl.indexes
            if idx.is_valid and (key_cols := idx.effective_key_columns)
            for i in range(1, len(key_cols) + 1)
        }
        fk_cols = {col for fk in tbl.foreign_keys for col in fk.columns}

        # 1. Non-unique contact/identifier columns (phone, email, gmail, mobile)
        for col in tbl.columns:
            col_lower = col.name.lower()
            if col_lower in _SENSITIVE_UNIQUE_COL_NAMES and (col.name,) not in unique_col_sets:
                findings.append(
                    WeakConstraintFinding(
                        table=tbl_name,
                        column=col.name,
                        finding_type="non_unique_identifier",
                        severity="HIGH" if tbl_name == "customers" and col.name == "phone" else "MEDIUM",
                        description=(
                            f"{tbl_name}.{col.name} ({col.formatted_type}) has no UNIQUE constraint "
                            "or unique index, permitting duplicates and placeholder strings."
                        ),
                    )
                )

            # 2. Integer `*_id` columns lacking FK constraints
            if (
                col_lower.endswith("_id")
                and col.name not in pk_tuple
                and col.name not in fk_cols
                and col.udt_name in {"int2", "int4", "int8"}
            ):
                findings.append(
                    WeakConstraintFinding(
                        table=tbl_name,
                        column=col.name,
                        finding_type="missing_foreign_key",
                        severity="MEDIUM",
                        description=(
                            f"{tbl_name}.{col.name} looks like a relational ID column "
                            "but has no FOREIGN KEY constraint."
                        ),
                    )
                )

            # 3. Free-text categorical status/type/method columns without ENUM or CHECK
            has_col_check = any(_check_covers_column(chk, col.name) for chk in tbl.check_constraints)
            if (
                col.data_type in {"character varying", "text"}
                and col.udt_name in {"varchar", "text"}
                and any(tok in col_lower for tok in _CATEGORICAL_COL_TOKENS)
                and not has_col_check
            ):
                findings.append(
                    WeakConstraintFinding(
                        table=tbl_name,
                        column=col.name,
                        finding_type="unconstrained_categorical_text",
                        severity="LOW",
                        description=(
                            f"{tbl_name}.{col.name} ({col.formatted_type}) stores categorical "
                            "values without a PostgreSQL ENUM or CHECK constraint."
                        ),
                    )
                )

        # 4. Unindexed FK columns & FKs pointing to empty tables
        for fk in tbl.foreign_keys:
            fk_col_tuple = tuple(fk.columns)
            target_label = _format_fk_target(fk, schema_name) or fk.referred_table
            if fk_col_tuple and fk_col_tuple not in indexed_prefixes:
                findings.append(
                    WeakConstraintFinding(
                        table=tbl_name,
                        column=",".join(fk.columns),
                        finding_type="unindexed_foreign_key",
                        severity="LOW",
                        description=(
                            f"FK {fk.constraint_name} ({tbl_name}.{', '.join(fk.columns)} -> "
                            f"{target_label}) lacks a supporting index."
                        ),
                    )
                )
            is_local_ref = schema_name is None or fk.referred_schema == schema_name
            ref_tbl = tables.get(fk.referred_table) if is_local_ref else None
            if ref_tbl is not None and ref_tbl.is_empty and not tbl.is_empty:
                findings.append(
                    WeakConstraintFinding(
                        table=tbl_name,
                        column=",".join(fk.columns),
                        finding_type="fk_to_empty_reference_table",
                        severity="INFO",
                        description=(
                            f"Populated table {tbl_name} references empty lookup table "
                            f"{fk.referred_table} (0 rows) via {fk.constraint_name}."
                        ),
                    )
                )

        # 5. Numeric monetary/quantity tables lacking explicit CHECK constraints
        numeric_cols = [
            col.name
            for col in tbl.columns
            if col.data_type == "numeric"
        ]
        if numeric_cols and not tbl.check_constraints and not tbl.is_empty:
            findings.append(
                WeakConstraintFinding(
                    table=tbl_name,
                    column=", ".join(numeric_cols),
                    finding_type="missing_check_constraint",
                    severity="MEDIUM",
                    description=(
                        f"{tbl_name} has {len(numeric_cols)} numeric columns "
                        f"({', '.join(numeric_cols)}) with 0 explicit CHECK constraints."
                    ),
                )
            )

    return findings


# ---------------------------------------------------------------------------
# Public API & Exports
# ---------------------------------------------------------------------------
@log_execution("db.inspector")
def inspect_schema(
    session: Session | None = None,
    *,
    schema: str = "raw",
) -> SchemaMetadata:
    """
    Inspect all tables, columns, ENUMs, constraints, indexes, FK dependency
    graphs, and missing/weak constraints for `schema`.

    If `schema` fails project allowlist validation or does not exist in PostgreSQL,
    logs a warning and returns an empty `SchemaMetadata` object cleanly.
    """
    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for inspection (%s) — returning empty metadata", exc)
        return _empty_schema_metadata(schema)

    if session is None:
        with get_app_session() as app_session:
            return _inspect_with_session(app_session, schema=schema)
    return _inspect_with_session(session, schema=schema)


def _inspect_with_session(session: Session, *, schema: str) -> SchemaMetadata:
    """Execute read-only catalog inspection using `session`."""
    if not _schema_exists(session, schema):
        logger.warning("Schema %r does not exist in PostgreSQL — returning empty metadata", schema)
        return _empty_schema_metadata(schema)

    table_comments = _fetch_table_comments(session, schema)
    row_counts = get_schema_row_counts(session, schema=schema)
    cols_by_table = _fetch_columns(session, schema)
    enums = _fetch_enums(session, schema)
    pks, fks, uniques, checks = _fetch_constraints(session, schema)
    indexes = _fetch_indexes(session, schema)

    tables: dict[str, TableMetadata] = {}
    for tbl_name in sorted(table_comments):
        tbl_cols = cols_by_table.get(tbl_name, [])
        tbl_indexes = indexes.get(tbl_name, [])
        tbl_uniques = list(uniques.get(tbl_name, []))
        constraint_col_sets = {tuple(u.columns) for u in tbl_uniques}

        for idx in tbl_indexes:
            key_cols = idx.effective_key_columns
            if (
                idx.is_unique
                and idx.is_valid
                and not idx.is_primary
                and not idx.predicate
                and key_cols
                and tuple(key_cols) not in constraint_col_sets
            ):
                tbl_uniques.append(
                    UniqueConstraintMetadata(
                        name=idx.name,
                        columns=key_cols,
                        source="unique_index",
                    )
                )
                constraint_col_sets.add(tuple(key_cols))

        row_cnt = int(row_counts.get(tbl_name, 0))
        tables[tbl_name] = TableMetadata(
            name=tbl_name,
            row_count=row_cnt,
            column_count=len(tbl_cols),
            is_empty=(row_cnt == 0),
            comment=table_comments[tbl_name],
            columns=tbl_cols,
            primary_key=pks.get(tbl_name, []),
            foreign_keys=fks.get(tbl_name, []),
            unique_constraints=tbl_uniques,
            check_constraints=checks.get(tbl_name, []),
            indexes=tbl_indexes,
        )

    fk_graph, reverse_fk_graph = _build_fk_graphs(tables, schema_name=schema)
    weak_constraints = detect_weak_constraints(tables, schema_name=schema)
    empty_tables = [name for name, meta in tables.items() if meta.is_empty]

    metadata = SchemaMetadata(
        schema_name=schema,
        table_count=len(tables),
        populated_table_count=len(tables) - len(empty_tables),
        empty_table_count=len(empty_tables),
        empty_tables=empty_tables,
        total_rows=sum(meta.row_count for meta in tables.values()),
        enum_count=len(enums),
        enums=enums,
        tables=tables,
        fk_graph=fk_graph,
        reverse_fk_graph=reverse_fk_graph,
        weak_constraints=weak_constraints,
    )
    logger.info(
        "Inspected schema '%s': %d tables (%d populated, %d empty), %d ENUMs, %d total rows, %d weak-constraint findings",
        schema,
        metadata.table_count,
        metadata.populated_table_count,
        metadata.empty_table_count,
        metadata.enum_count,
        metadata.total_rows,
        len(metadata.weak_constraints),
    )
    return metadata


def _companion_schema_link(output_path: Path | None) -> str:
    """Resolve the Markdown link target for `analytics_and_audit_schema.md` relative to `output_path`."""
    companion = (DEFAULT_MARKDOWN_DOC_PATH.parent / "analytics_and_audit_schema.md").resolve()
    if output_path is None:
        return companion.name
    base_dir = output_path.resolve().parent
    if base_dir == companion.parent:
        return companion.name
    try:
        return os.path.relpath(companion, base_dir).replace("\\", "/")
    except ValueError:
        return companion.as_uri()


def render_schema_markdown(
    metadata: SchemaMetadata,
    *,
    output_path: Path | None = None,
) -> str:
    """Render metadata-only Markdown schema documentation (zero business records)."""
    lines: list[str] = [
        f"# PostgreSQL Schema Documentation (`{metadata.schema_name}`)",
        "",
        f"*Generated programmatically by `db/inspector.py` on `{metadata.generated_at.isoformat()}` — catalog metadata only, zero business records.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{metadata.schema_name}` |",
        f"| Total Tables | {metadata.table_count} |",
        f"| Populated Tables | {metadata.populated_table_count} |",
        f"| Empty Tables (`0` rows) | {metadata.empty_table_count} |",
        f"| Total Rows | {metadata.total_rows:,} |",
        f"| ENUM Types | {metadata.enum_count} |",
        f"| Total Foreign Keys | {sum(len(t.foreign_keys) for t in metadata.tables.values())} |",
        f"| Weak/Missing Constraint Findings | {len(metadata.weak_constraints)} |",
        "",
        "## ENUM Types",
        "",
    ]

    if metadata.enums:
        lines.extend(["| ENUM Name | Defining Schema | Labels (Ordered) |", "|---|---|---|"])
        for enum_meta in metadata.enums:
            labels = ", ".join(f"`{lbl}`" for lbl in enum_meta.labels)
            lines.append(f"| `{enum_meta.name}` | `{enum_meta.schema_name}` | {labels} |")
    else:
        lines.append("_No ENUM types found._")

    lines.extend(["", "## Table Inventory", ""])
    if metadata.tables:
        lines.extend(
            [
                "| Table | Rows | Columns | PK | FKs | Uniques | Checks | Indexes | Empty? |",
                "|---|---:|---:|---|---:|---:|---:|---:|---|",
            ]
        )
        for tbl_name, tbl in metadata.tables.items():
            pk_str = ", ".join(f"`{c}`" for c in tbl.primary_key) or "—"
            empty_str = "Yes" if tbl.is_empty else "No"
            lines.append(
                f"| [`{tbl_name}`](#table-{tbl_name}) | "
                f"{tbl.row_count:,} | {tbl.column_count} | {pk_str} | "
                f"{len(tbl.foreign_keys)} | {len(tbl.unique_constraints)} | "
                f"{len(tbl.check_constraints)} | {len(tbl.indexes)} | {empty_str} |"
            )
    else:
        lines.append("_No tables found._")

    lines.extend(["", "## Foreign-Key Dependency Graph", ""])
    if any(metadata.fk_graph.values()):
        lines.append("```mermaid")
        lines.append("flowchart LR")
        for child, parents in metadata.fk_graph.items():
            for parent in parents:
                parent_expr = (
                    f'{parent.replace(".", "_")}["{parent}"]' if "." in parent else parent
                )
                lines.append(f"    {child} --> {parent_expr}")
        lines.append("```")
        lines.append("")
        lines.extend(["| Child Table | References (Parent Tables) | Referenced By (Child Tables) |", "|---|---|---|"])
        for tbl_name in metadata.tables:
            refs = ", ".join(f"`{p}`" for p in metadata.fk_graph.get(tbl_name, [])) or "—"
            rev = ", ".join(f"`{c}`" for c in metadata.reverse_fk_graph.get(tbl_name, [])) or "—"
            lines.append(f"| `{tbl_name}` | {refs} | {rev} |")
    else:
        lines.append("_No foreign keys defined._")

    lines.extend(["", "## Missing & Weak Constraints Catalog", ""])
    if metadata.weak_constraints:
        lines.extend(["| Severity | Type | Table | Column(s) | Description |", "|---|---|---|---|---|"])
        for finding in metadata.weak_constraints:
            col_str = f"`{finding.column}`" if finding.column else "—"
            lines.append(
                f"| `{finding.severity}` | `{finding.finding_type}` | `{finding.table}` | "
                f"{col_str} | {finding.description} |"
            )
    else:
        lines.append("_No weak constraints detected._")

    lines.extend(["", "## Detailed Table Reference", ""])
    for tbl_name, tbl in metadata.tables.items():
        lines.extend(
            [
                f"### Table `{tbl_name}`",
                "",
                f"- **Rows:** {tbl.row_count:,} | **Columns:** {tbl.column_count} | **Primary Key:** {', '.join(f'`{c}`' for c in tbl.primary_key) or 'None'}",
                "",
                "| # | Column | Type | Nullable | Default |",
                "|---:|---|---|---|---|",
            ]
        )
        for col in tbl.columns:
            nullable_str = "YES" if col.is_nullable else "NO"
            default_str = f"`{col.default}`" if col.default else "—"
            lines.append(
                f"| {col.ordinal_position} | `{col.name}` | `{col.formatted_type}` | {nullable_str} | {default_str} |"
            )
        if tbl.foreign_keys:
            lines.append("")
            lines.append("**Foreign Keys:**")
            for fk in tbl.foreign_keys:
                lines.append(
                    f"- `{fk.constraint_name}`: `({', '.join(fk.columns)})` → "
                    f"`{fk.referred_schema}.{fk.referred_table}({', '.join(fk.referred_columns)})` "
                    f"[ON UPDATE {fk.on_update}, ON DELETE {fk.on_delete}]"
                )
        if tbl.indexes:
            lines.append("")
            lines.append("**Indexes:**")
            for idx in tbl.indexes:
                kind = "PK" if idx.is_primary else ("UNIQUE" if idx.is_unique else "INDEX")
                lines.append(
                    f"- `{idx.name}` ({kind}, `{idx.access_method}`): `({', '.join(idx.columns)})`"
                )
        lines.append("")

    companion_target = _companion_schema_link(output_path)
    lines.extend(
        [
            "---",
            "",
            "## Related Schemas",
            "",
            f"For the populated analytical star schema (`analytics` · 11 tables) and governance audit tables (`dq_audit` · 7 tables), see [analytics_and_audit_schema.md]({companion_target}).",
        ]
    )

    return "\n".join(lines).rstrip() + "\n"


def atomic_write_text(target: Path, content: str) -> Path:
    """Write UTF-8 text atomically via a temporary file in the same directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


_atomic_write_text = atomic_write_text


def write_schema_json(
    metadata: SchemaMetadata,
    output_path: Path | None = None,
) -> Path:
    """Serialize `SchemaMetadata` cleanly to `reports/schema_metadata.json`."""
    target = output_path or DEFAULT_JSON_REPORT_PATH
    atomic_write_text(target, metadata.model_dump_json(indent=2))
    logger.info("Wrote schema metadata JSON -> %s", target)
    return target


def write_schema_markdown(
    metadata: SchemaMetadata,
    output_path: Path | None = None,
) -> Path:
    """Render and save schema documentation Markdown to `docs/schema_documentation.md`."""
    target = output_path or DEFAULT_MARKDOWN_DOC_PATH
    atomic_write_text(target, render_schema_markdown(metadata, output_path=target))
    logger.info("Wrote schema documentation Markdown -> %s", target)
    return target


@log_execution("db.inspector.export")
def export_schema_artifacts(
    metadata: SchemaMetadata | None = None,
    *,
    schema: str = "raw",
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[SchemaMetadata, Path, Path]:
    """Inspect `schema` (if `metadata` not provided) and write JSON + Markdown artifacts."""
    meta = metadata or inspect_schema(schema=schema)
    written_json = write_schema_json(meta, output_path=json_path)
    written_md = write_schema_markdown(meta, output_path=markdown_path)
    return meta, written_json, written_md


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inspect PostgreSQL catalog and export schema docs.")
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to inspect (default: raw)")
    parser.add_argument("--json-out", type=Path, default=None, help="Output path for JSON metadata")
    parser.add_argument("--md-out", type=Path, default=None, help="Output path for Markdown doc")
    return parser.parse_args(argv)


if __name__ == "__main__":
    setup_logging()
    args = _parse_args()
    meta, json_out, md_out = export_schema_artifacts(
        schema=args.schema,
        json_path=args.json_out,
        markdown_path=args.md_out,
    )
    print(
        f"Schema '{meta.schema_name}': {meta.table_count} tables "
        f"({meta.empty_table_count} empty), {meta.enum_count} ENUMs, "
        f"{len(meta.weak_constraints)} weak-constraint findings -> {json_out}, {md_out}"
    )
