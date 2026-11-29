# data_quality/profiler.py
"""
Concurrent automated PostgreSQL data profiler (strictly aggregate — zero raw PII).

Reuses `db/inspector.py` catalog discovery and computes per-table and per-column
aggregate metrics in SQL across all tables:
- Empty-table handling (`row_count=0`, `is_empty=True`, zero `ZeroDivisionError`)
- Per-column: null count/%, blank string count/%, distinct count, type distribution
- Numeric columns: min, max, mean, median, std (`STDDEV_SAMP`), Q1, Q3, IQR
- Temporal columns: min, max, span (`span_seconds`, `span_days`)
- Text columns: min/max/avg length and Unicode/encoding anomaly count (never min/max raw strings)

Supports synchronous execution (single session with savepoint isolation or bounded thread pool)
and asynchronous bounded concurrency (`asyncio.Semaphore(4)` via `get_app_async_session`).
"""

from __future__ import annotations

import argparse
import asyncio
import math
import time as _time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from config.logging_config import (
    SensitiveDataFilter,
    get_logger,
    log_execution,
    setup_logging,
)
from config.settings import PROJECT_ROOT
from db.connection import async_dispose_engines, get_app_async_session, get_app_session
from db.inspector import (
    ColumnMetadata,
    SchemaMetadata,
    TableMetadata,
    atomic_write_text,
    inspect_schema,
)
from db.queries import validate_schema_name

logger = get_logger(__name__)

DEFAULT_PROFILE_JSON_PATH = PROJECT_ROOT / "reports" / "data_profile.json"
DEFAULT_PROFILE_MD_PATH = PROJECT_ROOT / "reports" / "data_profile.md"

MAX_CONCURRENCY = 4
_COLUMN_BATCH_SIZE = 40

# Unicode encoding anomaly pattern applied server-side in PostgreSQL:
# replacement char U+FFFD, zero-width / directional controls, Arabic presentation forms, stray C0/DEL.
_ENCODING_ANOMALY_REGEX = (
    "[\ufffd"
    "\u200b-\u200f"
    "\u202a-\u202e"
    "\u2066-\u2069"
    "\ufeff"
    "\ufb50-\ufdff"
    "\ufe70-\ufeff"
    "\x01-\x08\x0b\x0c\x0e-\x1f\x7f]"
)

ColumnCategory = Literal["numeric", "temporal", "text", "boolean", "enum", "json", "other"]

_NUMERIC_UDT_NAMES = frozenset({"int2", "int4", "int8", "numeric", "float4", "float8"})
_TEMPORAL_DATA_TYPES = frozenset(
    {"date", "timestamp without time zone", "timestamp with time zone"}
)
_TEXT_DATA_TYPES = frozenset({"character varying", "text", "character"})
_JSON_DATA_TYPES = frozenset({"json", "jsonb"})


# ---------------------------------------------------------------------------
# Typed Aggregate Profile Models (Strictly Statistical — Zero PII / Samples)
# ---------------------------------------------------------------------------
class NumericStats(BaseModel):
    """Summary statistics for a numeric column (`double precision` precision)."""

    min: float | None = None
    max: float | None = None
    mean: float | None = None
    median: float | None = None
    std: float | None = None
    q1: float | None = None
    q3: float | None = None
    iqr: float | None = None


class TemporalStats(BaseModel):
    """Range and elapsed span summary for date/timestamp columns."""

    min: str | None = None
    max: str | None = None
    span_seconds: float | None = None
    span_days: float | None = None


class TextStats(BaseModel):
    """Aggregate length and encoding diagnostics for text columns (zero raw text values)."""

    min_length: int | None = None
    max_length: int | None = None
    avg_length: float | None = None
    encoding_anomaly_count: int = 0


class ColumnProfile(BaseModel):
    """Complete aggregate profile for a single table column."""

    column_name: str
    data_type: str
    udt_name: str
    category: ColumnCategory
    null_count: int = 0
    null_pct: float = 0.0
    blank_count: int | None = None
    blank_pct: float | None = None
    distinct_count: int = 0
    numeric_stats: NumericStats | None = None
    temporal_stats: TemporalStats | None = None
    text_stats: TextStats | None = None


class TableProfileError(BaseModel):
    """Sanitized error record captured when profiling an individual table fails."""

    table_name: str
    error_type: str
    message: str


class TableProfile(BaseModel):
    """Aggregate profile for one PostgreSQL table."""

    table_name: str
    row_count: int = 0
    column_count: int = 0
    is_empty: bool = False
    status: Literal["profiled", "empty", "error"] = "profiled"
    error: str | None = None
    data_type_distribution: dict[str, int] = Field(default_factory=dict)
    columns: list[ColumnProfile] = Field(default_factory=list)


class SchemaProfile(BaseModel):
    """Complete schema-wide data quality profile."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    table_count: int = 0
    populated_table_count: int = 0
    empty_table_count: int = 0
    failed_table_count: int = 0
    total_rows: int = 0
    data_type_distribution: dict[str, int] = Field(default_factory=dict)
    tables: dict[str, TableProfile] = Field(default_factory=dict)
    errors: list[TableProfileError] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Internal Helpers (Shared by Sync & Async Profilers)
# ---------------------------------------------------------------------------
def _quote_ident(ident: str) -> str:
    """Escape and double-quote a validated PostgreSQL identifier."""
    if not ident or "\x00" in ident:
        raise ValueError(f"Invalid PostgreSQL identifier: {ident!r}")
    return '"' + ident.replace('"', '""') + '"'


def _classify_column(col: ColumnMetadata) -> ColumnCategory:
    """Map PostgreSQL column catalog types into a profiling category."""
    if col.data_type == "ARRAY":
        return "other"
    if col.udt_name in _NUMERIC_UDT_NAMES or col.data_type in {
        "smallint",
        "integer",
        "bigint",
        "numeric",
        "decimal",
        "real",
        "double precision",
    }:
        return "numeric"
    if col.data_type in _TEMPORAL_DATA_TYPES:
        return "temporal"
    if col.data_type in _TEXT_DATA_TYPES or col.udt_name in {"varchar", "text", "bpchar"}:
        return "text"
    if col.data_type == "boolean" or col.udt_name == "bool":
        return "boolean"
    if col.data_type == "USER-DEFINED":
        return "enum"
    if col.data_type in _JSON_DATA_TYPES or col.udt_name in _JSON_DATA_TYPES:
        return "json"
    return "other"


def _compute_type_distribution(columns: list[ColumnMetadata]) -> dict[str, int]:
    """Count column categories sorted by frequency then category name."""
    counts = Counter(_classify_column(col) for col in columns)
    return {cat: counts[cat] for cat in sorted(counts)}


def _safe_float(val: Any) -> float | None:
    """Convert numeric values cleanly to finite Python `float` (or None)."""
    if val is None:
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


def _safe_pct(count: int, total: int) -> float:
    """Compute percentage cleanly with `0.0` for empty tables."""
    if total <= 0:
        return 0.0
    return round((count / total) * 100.0, 4)


def _format_temporal(val: Any) -> str | None:
    """Format SQL date/datetime/time scalar deterministically to ISO-8601 string."""
    if val is None:
        return None
    if isinstance(val, (datetime, date, time)):
        return val.isoformat()
    return str(val)


def _empty_schema_profile(schema: str) -> SchemaProfile:
    """Return an empty SchemaProfile for invalid or empty schemas."""
    return SchemaProfile(schema_name=schema)


def _build_empty_table_profile(table: TableMetadata) -> TableProfile:
    """Create a zero-SQL `TableProfile` for an empty table (`row_count=0`)."""
    col_profiles: list[ColumnProfile] = []
    for col in table.columns:
        category = _classify_column(col)
        col_profiles.append(
            ColumnProfile(
                column_name=col.name,
                data_type=col.data_type,
                udt_name=col.udt_name,
                category=category,
                null_count=0,
                null_pct=0.0,
                blank_count=0 if category == "text" else None,
                blank_pct=0.0 if category == "text" else None,
                distinct_count=0,
                numeric_stats=NumericStats() if category == "numeric" else None,
                temporal_stats=TemporalStats() if category == "temporal" else None,
                text_stats=TextStats() if category == "text" else None,
            )
        )
    return TableProfile(
        table_name=table.name,
        row_count=0,
        column_count=len(table.columns),
        is_empty=True,
        status="empty",
        data_type_distribution=_compute_type_distribution(table.columns),
        columns=col_profiles,
    )


def _column_aggregate_expressions(idx: int, col: ColumnMetadata, category: ColumnCategory) -> list[str]:
    """Build SQL aggregate SELECT items for a single column using alias prefix `c{idx}`."""
    p = f"c{idx}"
    qcol = _quote_ident(col.name)
    is_plain_json = category == "json" and (col.data_type == "json" or col.udt_name == "json")
    distinct_expr = f"{qcol}::text" if (is_plain_json or category == "other") else qcol

    exprs = [
        f"COUNT(*) FILTER (WHERE {qcol} IS NULL) AS {p}_null",
        f"COUNT(DISTINCT {distinct_expr}) AS {p}_distinct",
    ]

    if category == "numeric":
        exprs.extend(
            [
                f"MIN({qcol})::double precision AS {p}_min",
                f"MAX({qcol})::double precision AS {p}_max",
                f"AVG({qcol})::double precision AS {p}_avg",
                f"STDDEV_SAMP({qcol})::double precision AS {p}_std",
                f"PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY {qcol}::double precision) AS {p}_q1",
                f"PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY {qcol}::double precision) AS {p}_med",
                f"PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY {qcol}::double precision) AS {p}_q3",
            ]
        )
    elif category == "temporal":
        span_diff = (
            f"MAX({qcol})::timestamp - MIN({qcol})::timestamp"
            if col.data_type == "date"
            else f"MAX({qcol}) - MIN({qcol})"
        )
        exprs.extend(
            [
                f"MIN({qcol}) AS {p}_min",
                f"MAX({qcol}) AS {p}_max",
                f"EXTRACT(EPOCH FROM ({span_diff}))::double precision AS {p}_span_sec",
            ]
        )
    elif category == "text":
        exprs.extend(
            [
                f"COUNT(*) FILTER (WHERE {qcol} IS NOT NULL AND btrim({qcol}::text) = '') AS {p}_blank",
                f"MIN(char_length({qcol}::text)) FILTER (WHERE {qcol} IS NOT NULL) AS {p}_len_min",
                f"MAX(char_length({qcol}::text)) FILTER (WHERE {qcol} IS NOT NULL) AS {p}_len_max",
                f"AVG(char_length({qcol}::text)) FILTER (WHERE {qcol} IS NOT NULL)::double precision AS {p}_len_avg",
                (
                    f"COUNT(*) FILTER (WHERE {qcol} IS NOT NULL AND ("
                    f"normalize({qcol}::text, NFC) IS DISTINCT FROM {qcol}::text "
                    f"OR {qcol}::text ~ :anomaly_pattern)) AS {p}_anomaly"
                ),
            ]
        )

    return exprs


def _build_table_profile_queries(
    schema: str,
    table: TableMetadata,
    *,
    batch_size: int = _COLUMN_BATCH_SIZE,
) -> list[tuple[str, bool]]:
    """
    Build batched single-table aggregate SQL statements `(sql, uses_anomaly_param)`.
    """
    validate_schema_name(schema)
    qualified_table = f"{_quote_ident(schema)}.{_quote_ident(table.name)}"

    if not table.columns:
        return [(f"SELECT COUNT(*)::bigint AS _row_count FROM {qualified_table}", False)]

    queries: list[tuple[str, bool]] = []
    for start in range(0, len(table.columns), batch_size):
        batch = table.columns[start : start + batch_size]
        select_parts: list[str] = ["COUNT(*)::bigint AS _row_count"] if start == 0 else []
        uses_anomaly = False

        for offset, col in enumerate(batch):
            idx = start + offset
            category = _classify_column(col)
            if category == "text":
                uses_anomaly = True
            select_parts.extend(_column_aggregate_expressions(idx, col, category))

        sql = f"SELECT {', '.join(select_parts)} FROM {qualified_table}"
        queries.append((sql, uses_anomaly))

    return queries


def _parse_column_profile(
    idx: int,
    col: ColumnMetadata,
    row_count: int,
    merged: dict[str, Any],
) -> ColumnProfile:
    """Parse one column's aggregate values from the SQL result mapping."""
    p = f"c{idx}"
    category = _classify_column(col)
    null_count = int(merged.get(f"{p}_null") or 0)
    distinct_count = int(merged.get(f"{p}_distinct") or 0)

    blank_count: int | None = None
    blank_pct: float | None = None
    numeric_stats: NumericStats | None = None
    temporal_stats: TemporalStats | None = None
    text_stats: TextStats | None = None

    if category == "numeric":
        q1 = _safe_float(merged.get(f"{p}_q1"))
        q3 = _safe_float(merged.get(f"{p}_q3"))
        iqr = _safe_float(q3 - q1) if (q1 is not None and q3 is not None) else None
        numeric_stats = NumericStats(
            min=_safe_float(merged.get(f"{p}_min")),
            max=_safe_float(merged.get(f"{p}_max")),
            mean=_safe_float(merged.get(f"{p}_avg")),
            median=_safe_float(merged.get(f"{p}_med")),
            std=_safe_float(merged.get(f"{p}_std")),
            q1=q1,
            q3=q3,
            iqr=iqr,
        )
    elif category == "temporal":
        span_sec = _safe_float(merged.get(f"{p}_span_sec"))
        span_days = round(span_sec / 86400.0, 4) if span_sec is not None else None
        temporal_stats = TemporalStats(
            min=_format_temporal(merged.get(f"{p}_min")),
            max=_format_temporal(merged.get(f"{p}_max")),
            span_seconds=span_sec,
            span_days=span_days,
        )
    elif category == "text":
        blank_count = int(merged.get(f"{p}_blank") or 0)
        blank_pct = _safe_pct(blank_count, row_count)
        min_len_raw = merged.get(f"{p}_len_min")
        max_len_raw = merged.get(f"{p}_len_max")
        text_stats = TextStats(
            min_length=int(min_len_raw) if min_len_raw is not None else None,
            max_length=int(max_len_raw) if max_len_raw is not None else None,
            avg_length=_safe_float(merged.get(f"{p}_len_avg")),
            encoding_anomaly_count=int(merged.get(f"{p}_anomaly") or 0),
        )

    return ColumnProfile(
        column_name=col.name,
        data_type=col.data_type,
        udt_name=col.udt_name,
        category=category,
        null_count=null_count,
        null_pct=_safe_pct(null_count, row_count),
        blank_count=blank_count,
        blank_pct=blank_pct,
        distinct_count=distinct_count,
        numeric_stats=numeric_stats,
        temporal_stats=temporal_stats,
        text_stats=text_stats,
    )


def _assemble_table_profile(table: TableMetadata, merged: dict[str, Any]) -> TableProfile:
    """Assemble `TableProfile` from merged aggregate SQL result mappings."""
    row_count = int(merged.get("_row_count", table.row_count) or 0)
    is_empty = row_count == 0
    columns = [
        _parse_column_profile(idx, col, row_count, merged)
        for idx, col in enumerate(table.columns)
    ]
    return TableProfile(
        table_name=table.name,
        row_count=row_count,
        column_count=len(table.columns),
        is_empty=is_empty,
        status="empty" if is_empty else "profiled",
        data_type_distribution=_compute_type_distribution(table.columns),
        columns=columns,
    )


def _error_table_profile(table: TableMetadata, exc: Exception) -> tuple[TableProfile, TableProfileError]:
    """Create sanitized failure profile + error entry for resilient partial profiling."""
    msg = SensitiveDataFilter._sanitize(str(exc))
    err = TableProfileError(
        table_name=table.name,
        error_type=type(exc).__name__,
        message=msg,
    )
    tbl_profile = TableProfile(
        table_name=table.name,
        row_count=table.row_count,
        column_count=len(table.columns),
        is_empty=table.is_empty,
        status="error",
        error=f"{type(exc).__name__}: {msg}",
        data_type_distribution=_compute_type_distribution(table.columns),
        columns=[],
    )
    return tbl_profile, err


def _finalize_schema_profile(
    schema: str,
    meta: SchemaMetadata,
    table_profiles: dict[str, TableProfile],
    errors: list[TableProfileError],
) -> SchemaProfile:
    """Aggregate per-table profiles into schema-wide summary metrics."""
    ordered_tables = {name: table_profiles[name] for name in sorted(table_profiles)}
    empty_cnt = sum(1 for t in ordered_tables.values() if t.is_empty and t.status != "error")
    failed_cnt = sum(1 for t in ordered_tables.values() if t.status == "error")
    populated_cnt = sum(1 for t in ordered_tables.values() if not t.is_empty and t.status == "profiled")
    total_rows = sum(t.row_count for t in ordered_tables.values())

    all_cols = [col for tbl in meta.tables.values() for col in tbl.columns]
    type_dist = _compute_type_distribution(all_cols)

    return SchemaProfile(
        schema_name=schema,
        table_count=len(ordered_tables),
        populated_table_count=populated_cnt,
        empty_table_count=empty_cnt,
        failed_table_count=failed_cnt,
        total_rows=total_rows,
        data_type_distribution=type_dist,
        tables=ordered_tables,
        errors=sorted(errors, key=lambda e: e.table_name),
    )


# ---------------------------------------------------------------------------
# Synchronous Table & Schema Profilers
# ---------------------------------------------------------------------------
def _begin_repeatable_read_sync(session: Session) -> None:
    """Start an idle sync Session in a REPEATABLE READ snapshot when no tx is active."""
    in_tx = getattr(session, "in_transaction", None)
    conn_fn = getattr(session, "connection", None)
    if callable(in_tx) and in_tx() is False and callable(conn_fn):
        conn_fn(execution_options={"isolation_level": "REPEATABLE READ"})


def _profile_table_sync_with_session(session: Session, schema: str, table: TableMetadata) -> TableProfile:
    """Profile one table synchronously inside `session` using a consistent snapshot."""
    if table.is_empty:
        return _build_empty_table_profile(table)

    _begin_repeatable_read_sync(session)
    merged: dict[str, Any] = {}
    for sql, uses_anomaly in _build_table_profile_queries(schema, table):
        params = {"anomaly_pattern": _ENCODING_ANOMALY_REGEX} if uses_anomaly else {}
        mapping = session.execute(text(sql), params).mappings().one()
        merged.update(dict(mapping))
    return _assemble_table_profile(table, merged)


def _profile_table_sync_worker(schema: str, table: TableMetadata) -> TableProfile:
    """Profile one table in its own read-only application session."""
    with get_app_session() as worker_session:
        return _profile_table_sync_with_session(worker_session, schema, table)


@log_execution("data_quality.profiler")
def profile_schema(
    session: Session | None = None,
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    max_workers: int = MAX_CONCURRENCY,
) -> SchemaProfile:
    """
    Profile every table and column in `schema` synchronously.

    - If `session` is provided, runs sequentially per table inside isolated SAVEPOINTs
      so a single table failure is logged without aborting the outer session.
    - If `session` is omitted, profiles populated tables concurrently up to
      `max_workers` using dedicated non-superuser `get_app_session()` connections.
    """
    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for profiling (%s) — returning empty profile", exc)
        return _empty_schema_profile(schema)

    if max_workers < 1:
        raise ValueError(f"max_workers must be >= 1, got {max_workers}")

    if session is not None:
        _begin_repeatable_read_sync(session)

    meta = schema_metadata or inspect_schema(session=session, schema=schema)
    if meta.table_count == 0:
        return _empty_schema_profile(schema)

    table_profiles: dict[str, TableProfile] = {}
    errors: list[TableProfileError] = []

    if session is not None:
        for tbl_name, table in meta.tables.items():
            if table.is_empty:
                table_profiles[tbl_name] = _build_empty_table_profile(table)
                continue
            try:
                with session.begin_nested():
                    table_profiles[tbl_name] = _profile_table_sync_with_session(session, schema, table)
            except Exception as exc:
                logger.exception("Failed profiling table '%s.%s' — skipping", schema, tbl_name)
                err_profile, err = _error_table_profile(table, exc)
                table_profiles[tbl_name] = err_profile
                errors.append(err)
    else:
        populated: list[TableMetadata] = []
        for tbl_name, table in meta.tables.items():
            if table.is_empty:
                table_profiles[tbl_name] = _build_empty_table_profile(table)
            else:
                populated.append(table)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                table.name: executor.submit(_profile_table_sync_worker, schema, table)
                for table in populated
            }
            for tbl_name, future in futures.items():
                table = meta.tables[tbl_name]
                try:
                    table_profiles[tbl_name] = future.result()
                except Exception as exc:
                    logger.exception("Failed profiling table '%s.%s' — skipping", schema, tbl_name)
                    err_profile, err = _error_table_profile(table, exc)
                    table_profiles[tbl_name] = err_profile
                    errors.append(err)

    profile = _finalize_schema_profile(schema, meta, table_profiles, errors)
    logger.info(
        "Profiled schema '%s' (sync): %d tables (%d populated, %d empty, %d failed), %d total rows",
        schema,
        profile.table_count,
        profile.populated_table_count,
        profile.empty_table_count,
        profile.failed_table_count,
        profile.total_rows,
    )
    return profile


# ---------------------------------------------------------------------------
# Asynchronous Bounded Concurrent Profiler (`Semaphore(4)`)
# ---------------------------------------------------------------------------
async def _profile_table_async(
    semaphore: asyncio.Semaphore,
    schema: str,
    table: TableMetadata,
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
) -> tuple[TableProfile, TableProfileError | None]:
    """Profile one table asynchronously inside a bounded semaphore slot."""
    if table.is_empty:
        return _build_empty_table_profile(table), None

    async with semaphore:
        try:
            merged: dict[str, Any] = {}
            queries = _build_table_profile_queries(schema, table)
            async with session_factory() as async_session:
                in_tx = getattr(async_session, "in_transaction", None)
                conn_fn = getattr(async_session, "connection", None)
                if callable(conn_fn) and (not callable(in_tx) or in_tx() is False):
                    await conn_fn(execution_options={"isolation_level": "REPEATABLE READ"})
                for sql, uses_anomaly in queries:
                    params = {"anomaly_pattern": _ENCODING_ANOMALY_REGEX} if uses_anomaly else {}
                    res = await async_session.execute(text(sql), params)
                    merged.update(dict(res.mappings().one()))
            return _assemble_table_profile(table, merged), None
        except Exception as exc:
            logger.exception("Failed async profiling table '%s.%s' — skipping", schema, table.name)
            return _error_table_profile(table, exc)


async def async_profile_schema(
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    max_concurrency: int = MAX_CONCURRENCY,
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> SchemaProfile:
    """
    Profile every table and column in `schema` concurrently via `asyncio.Semaphore(4)`.

    Single-table failures are isolated, logged, and captured in `profile.errors`
    while remaining tables complete normally.
    """
    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for async profiling (%s) — returning empty profile", exc)
        return _empty_schema_profile(schema)

    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")

    t0 = _time.perf_counter()
    logger.info("[data_quality.profiler.async] Starting: async_profile_schema(schema=%r)", schema)

    meta = schema_metadata or await asyncio.to_thread(inspect_schema, schema=schema)
    if meta.table_count == 0:
        return _empty_schema_profile(schema)

    semaphore = asyncio.Semaphore(max_concurrency)
    factory = session_factory or get_app_async_session

    results = await asyncio.gather(
        *(
            _profile_table_async(semaphore, schema, table, factory)
            for table in meta.tables.values()
        )
    )

    table_profiles: dict[str, TableProfile] = {}
    errors: list[TableProfileError] = []
    for tbl_profile, err in results:
        table_profiles[tbl_profile.table_name] = tbl_profile
        if err is not None:
            errors.append(err)

    profile = _finalize_schema_profile(schema, meta, table_profiles, errors)
    elapsed = _time.perf_counter() - t0
    logger.info(
        "[data_quality.profiler.async] Completed: schema=%r concurrency=%d tables=%d "
        "(%d populated, %d empty, %d failed) rows=%d (%.2fs)",
        schema,
        max_concurrency,
        profile.table_count,
        profile.populated_table_count,
        profile.empty_table_count,
        profile.failed_table_count,
        profile.total_rows,
        elapsed,
    )
    return profile


# ---------------------------------------------------------------------------
# Rendering & Atomic Artifact Writers (Gitignored `reports/`)
# ---------------------------------------------------------------------------
def _fmt_num(val: float | None, precision: int = 2) -> str:
    if val is None:
        return "—"
    return f"{val:,.{precision}f}"


def render_profile_markdown(profile: SchemaProfile) -> str:
    """Render an aggregate-only Markdown report (strictly zero PII / sample rows)."""
    lines: list[str] = [
        f"# PostgreSQL Data Quality Profile (`{profile.schema_name}`)",
        "",
        f"*Generated programmatically by `data_quality/profiler.py` on `{profile.generated_at.isoformat()}` — aggregate statistics only, zero raw PII or business rows.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{profile.schema_name}` |",
        f"| Total Tables | {profile.table_count} |",
        f"| Populated Tables | {profile.populated_table_count} |",
        f"| Empty Tables (`0` rows) | {profile.empty_table_count} |",
        f"| Failed Tables | {profile.failed_table_count} |",
        f"| Total Rows | {profile.total_rows:,} |",
        "",
        "## Column Data Type Distribution",
        "",
    ]

    if profile.data_type_distribution:
        lines.extend(["| Category | Column Count |", "|---|---:|"])
        for cat, cnt in profile.data_type_distribution.items():
            lines.append(f"| `{cat}` | {cnt} |")
    else:
        lines.append("_No columns profiled._")

    if profile.errors:
        lines.extend(["", "## Profiling Errors", "", "| Table | Error Type | Message |", "|---|---|---|"])
        for err in profile.errors:
            safe_msg = err.message.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{err.table_name}` | `{err.error_type}` | {safe_msg} |")

    lines.extend(["", "## Table Profiles Summary", ""])
    if profile.tables:
        lines.extend(
            [
                "| Table | Status | Rows | Columns | Anomaly Columns |",
                "|---|---|---:|---:|---:|",
            ]
        )
        for tbl_name, tbl in profile.tables.items():
            anomaly_cols = sum(
                1
                for col in tbl.columns
                if col.text_stats and col.text_stats.encoding_anomaly_count > 0
            )
            lines.append(
                f"| [`{tbl_name}`](#table-{tbl_name}) | `{tbl.status}` | "
                f"{tbl.row_count:,} | {tbl.column_count} | {anomaly_cols} |"
            )
    else:
        lines.append("_No tables profiled._")

    lines.extend(["", "## Per-Table Column Profiles", ""])
    for tbl_name, tbl in profile.tables.items():
        lines.extend(
            [
                f"### Table `{tbl_name}`",
                "",
                f"- **Status:** `{tbl.status}` | **Rows:** {tbl.row_count:,} | **Columns:** {tbl.column_count}",
            ]
        )
        if tbl.error:
            lines.append(f"- **Error:** `{tbl.error}`")
            lines.append("")
            continue
        lines.extend(
            [
                "",
                "| Column | Category | Type | Nulls (%) | Blanks (%) | Distinct | Key Aggregate Metrics |",
                "|---|---|---|---:|---:|---:|---|",
            ]
        )
        for col in tbl.columns:
            blank_str = (
                f"{col.blank_count:,} ({col.blank_pct:.2f}%)"
                if col.blank_count is not None and col.blank_pct is not None
                else "—"
            )
            metrics_str = "—"
            if col.numeric_stats and col.numeric_stats.min is not None:
                ns = col.numeric_stats
                metrics_str = (
                    f"min={_fmt_num(ns.min)}, max={_fmt_num(ns.max)}, mean={_fmt_num(ns.mean)}, "
                    f"med={_fmt_num(ns.median)}, std={_fmt_num(ns.std)}, "
                    f"Q1={_fmt_num(ns.q1)}, Q3={_fmt_num(ns.q3)}, IQR={_fmt_num(ns.iqr)}"
                )
            elif col.temporal_stats and col.temporal_stats.min is not None:
                ts = col.temporal_stats
                metrics_str = f"{ts.min} .. {ts.max} ({_fmt_num(ts.span_days, 1)} days)"
            elif col.text_stats and col.text_stats.min_length is not None:
                txs = col.text_stats
                metrics_str = (
                    f"len=[{txs.min_length}, {txs.max_length}] (avg {_fmt_num(txs.avg_length, 1)}), "
                    f"anomalies={txs.encoding_anomaly_count}"
                )
            lines.append(
                f"| `{col.column_name}` | `{col.category}` | `{col.data_type}` | "
                f"{col.null_count:,} ({col.null_pct:.2f}%) | {blank_str} | "
                f"{col.distinct_count:,} | {metrics_str} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_profile_json(profile: SchemaProfile, output_path: Path | None = None) -> Path:
    """Serialize `SchemaProfile` atomically to `reports/data_profile.json`."""
    target = output_path or DEFAULT_PROFILE_JSON_PATH
    atomic_write_text(target, profile.model_dump_json(indent=2))
    logger.info("Wrote schema profile JSON -> %s", target)
    return target


def write_profile_markdown(profile: SchemaProfile, output_path: Path | None = None) -> Path:
    """Render and save `SchemaProfile` Markdown atomically to `reports/data_profile.md`."""
    target = output_path or DEFAULT_PROFILE_MD_PATH
    atomic_write_text(target, render_profile_markdown(profile))
    logger.info("Wrote schema profile Markdown -> %s", target)
    return target


@log_execution("data_quality.profiler.export")
def export_profile_artifacts(
    profile: SchemaProfile | None = None,
    *,
    schema: str = "raw",
    use_async: bool = True,
    max_concurrency: int = MAX_CONCURRENCY,
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[SchemaProfile, Path, Path]:
    """Profile `schema` (if `profile` not supplied) and write JSON + Markdown reports."""
    if profile is not None:
        resolved = profile
    elif use_async:
        async def _run_async_export() -> SchemaProfile:
            try:
                return await async_profile_schema(schema=schema, max_concurrency=max_concurrency)
            finally:
                await async_dispose_engines()

        resolved = asyncio.run(_run_async_export())
    else:
        resolved = profile_schema(schema=schema, max_workers=max_concurrency)

    written_json = write_profile_json(resolved, output_path=json_path)
    written_md = write_profile_markdown(resolved, output_path=markdown_path)
    return resolved, written_json, written_md


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run automated aggregate PostgreSQL data profiler and export reports."
    )
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to profile (default: raw)")
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Run with bounded sync ThreadPoolExecutor instead of asyncio.Semaphore(4)",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=MAX_CONCURRENCY,
        help="Maximum concurrent table profiling queries (default: 4)",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Output path for JSON profile")
    parser.add_argument("--md-out", type=Path, default=None, help="Output path for Markdown profile")
    return parser.parse_args(argv)


if __name__ == "__main__":
    setup_logging()
    args = _parse_args()
    prof, json_out, md_out = export_profile_artifacts(
        schema=args.schema,
        use_async=not args.sync,
        max_concurrency=args.max_concurrency,
        json_path=args.json_out,
        markdown_path=args.md_out,
    )
    print(
        f"Profiled '{prof.schema_name}': {prof.table_count} tables "
        f"({prof.populated_table_count} populated, {prof.empty_table_count} empty, "
        f"{prof.failed_table_count} failed), {prof.total_rows} total rows -> {json_out}, {md_out}"
    )
