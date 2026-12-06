# data_quality/rules/outliers.py
"""
P2-T05 (Part 3): Statistical Outlier Detection (IQR 1.5x & Z-Score |z| > 3).

Read-only quantitative anomaly detector scanning invoice totals, line quantities,
catalog/invoice prices, gross margins (`sale - cost`), expenses, payments,
treasury additions, and partner transactions.

Guarantees:
- Constant / zero-IQR and zero-stddev columns never raise `ZeroDivisionError`.
- Sensitive IDs are hashed deterministically via `_audit_common` redaction helpers.
- Repeatable-read / connection savepoint SQL isolation without mutating database state.
"""

from __future__ import annotations

import argparse
import math
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.rules._utils import (
    classify_scan_error,
    execute_in_savepoint,
    format_safe_record_id,
    is_sensitive_pk_column,
    quote_ident,
    redact_pk_value,
    resolve_distinct_export_paths,
    resolve_row_key_columns,
    sort_key_mixed_id,
    validate_positive_param,
)
from db.connection import get_app_session
from db.inspector import SchemaMetadata, inspect_schema
from db.io import atomic_write_text
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

DEFAULT_OUTLIERS_JSON_PATH = PROJECT_ROOT / "reports" / "dq_outliers.json"
DEFAULT_OUTLIERS_MD_PATH = PROJECT_ROOT / "reports" / "dq_outliers.md"

DEFAULT_IQR_MULTIPLIER = 1.5
DEFAULT_Z_THRESHOLD = 3.0
_CONSTANT_EPS = 1e-12

RepairTier = Literal["Tier 2 AI-Assist", "Tier 3 Human"]


@dataclass(frozen=True)
class OutlierTargetSpec:
    """Target table and numeric column or derived margin expression for outlier detection."""

    table_name: str
    column_name: str
    required_columns: tuple[str, ...]
    sql_expression: str | None = None


DEFAULT_OUTLIER_TARGETS: tuple[OutlierTargetSpec, ...] = (
    OutlierTargetSpec("invoices", "total", ("total",)),
    OutlierTargetSpec("invoices", "subtotal", ("subtotal",)),
    OutlierTargetSpec("invoices", "discount_amount", ("discount_amount",)),
    OutlierTargetSpec("invoices", "shipping_price", ("shipping_price",)),
    OutlierTargetSpec("invoices", "paid_amount", ("paid_amount",)),
    OutlierTargetSpec("invoices", "remaining_amount", ("remaining_amount",)),
    OutlierTargetSpec("invoice_items", "quantity", ("quantity",)),
    OutlierTargetSpec("invoice_items", "unit_sale_price", ("unit_sale_price",)),
    OutlierTargetSpec("invoice_items", "unit_cost_price", ("unit_cost_price",)),
    OutlierTargetSpec("invoice_items", "line_total", ("line_total",)),
    OutlierTargetSpec(
        "invoice_items",
        "unit_margin",
        ("unit_sale_price", "unit_cost_price"),
        sql_expression='"unit_sale_price" - "unit_cost_price"',
    ),
    OutlierTargetSpec("products", "sale_price", ("sale_price",)),
    OutlierTargetSpec("products", "cost_price", ("cost_price",)),
    OutlierTargetSpec(
        "products",
        "unit_margin",
        ("sale_price", "cost_price"),
        sql_expression='"sale_price" - "cost_price"',
    ),
    OutlierTargetSpec("manual_product_suggestions", "unit_price", ("unit_price",)),
    OutlierTargetSpec("manual_product_suggestions", "quantity", ("quantity",)),
    OutlierTargetSpec("expenses", "amount", ("amount",)),
    OutlierTargetSpec("payments", "amount", ("amount",)),
    OutlierTargetSpec("treasury_additions", "amount", ("amount",)),
    OutlierTargetSpec("partner_transactions", "amount", ("amount",)),
)


# ---------------------------------------------------------------------------
# Typed Output Models
# ---------------------------------------------------------------------------
class NumericOutlierMetricSummary(BaseModel):
    """Distribution & IQR/Z-score fence summary for one numeric metric."""

    table_name: str
    column_name: str
    sample_count: int
    q1: float
    q3: float
    iqr: float
    mean: float
    std: float
    lower_iqr_fence: float
    upper_iqr_fence: float
    iqr_outlier_count: int
    zscore_outlier_count: int
    both_method_count: int
    total_flagged_count: int
    zero_iqr_constant: bool
    zero_std_constant: bool
    iqr_status: Literal["evaluated", "skipped_zero_iqr", "skipped_overflow", "insufficient_rows"]
    zscore_status: Literal["evaluated", "skipped_zero_std", "insufficient_rows"]
    diagnostic_summary: str


class OutlierRecordFinding(BaseModel):
    """Single row flagged by IQR (`1.5 * IQR`) and/or Z-score (`|z| > 3`)."""

    table_name: str | None = None
    column_name: str
    record_id: int | str
    metric_value: float
    iqr_flagged: bool
    zscore_flagged: bool
    z_score: float | None = None
    direction: Literal["HIGH", "LOW"]
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    repair_tier: RepairTier
    diagnostic_summary: str


def _summarize_outlier_counts(
    findings: Sequence[OutlierRecordFinding],
) -> tuple[dict[str, int], dict[str, int]]:
    by_metric = Counter(f"{f.table_name or 'record'}.{f.column_name}" for f in findings)
    by_table = Counter(f.table_name or "unknown" for f in findings)
    return dict(sorted(by_metric.items())), dict(sorted(by_table.items()))


class OutlierScanReport(BaseModel):
    """Complete P2-T05 Part 3 IQR & Z-score outlier report."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    iqr_multiplier: float = DEFAULT_IQR_MULTIPLIER
    z_threshold: float = DEFAULT_Z_THRESHOLD
    summaries: list[NumericOutlierMetricSummary] = Field(default_factory=list)
    findings: list[OutlierRecordFinding] = Field(default_factory=list)
    counts_by_metric: dict[str, int] = Field(default_factory=dict)
    counts_by_table: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_counts(self) -> OutlierScanReport:
        """Keep aggregate count maps aligned when built directly from finding lists."""
        by_m, by_t = _summarize_outlier_counts(self.findings)
        self.counts_by_metric = by_m
        self.counts_by_table = by_t
        return self


# ---------------------------------------------------------------------------
# Pure Statistical Detector (`IQR` & `Z-score` with constant-column safety)
# ---------------------------------------------------------------------------
def _extract_numeric_pairs(
    records: Any,
    *,
    id_column: str = "id",
    value_column: str = "value",
) -> list[tuple[int | str, float]]:
    if records is None:
        return []

    if hasattr(records, "iterrows") and hasattr(records, "columns"):
        cols = list(records.columns)
        if value_column not in cols or getattr(records, "empty", False):
            return []
        has_id = id_column in cols
        val_list = records[value_column].tolist()
        id_list = records[id_column].tolist() if has_id else list(range(1, len(val_list) + 1))
        pairs: list[tuple[int | str, float]] = []
        for rid_raw, raw_v in zip(id_list, val_list, strict=True):
            if isinstance(raw_v, bool) or raw_v is None:
                continue
            try:
                f = float(raw_v)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(f):
                continue
            rid = rid_raw.item() if hasattr(rid_raw, "item") else rid_raw
            if not isinstance(rid, int) or isinstance(rid, bool):
                rid = str(rid)
            pairs.append((rid, f))
        return pairs

    out: list[tuple[int | str, float]] = []
    for idx, item in enumerate(records, start=1):
        if isinstance(item, Mapping):
            rid_raw = item.get(id_column, idx)
            raw_v = item.get(value_column)
        elif isinstance(item, tuple) and len(item) >= 2:
            rid_raw, raw_v = item[0], item[1]
        else:
            rid_raw, raw_v = idx, item

        if isinstance(raw_v, bool) or raw_v is None:
            continue
        try:
            f = float(raw_v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(f):
            continue
        rid = rid_raw.item() if hasattr(rid_raw, "item") else rid_raw
        if not isinstance(rid, int) or isinstance(rid, bool):
            rid = str(rid)
        out.append((rid, f))
    return out


def detect_numeric_outliers(
    records: Any,
    *,
    table_name: str | None = None,
    column_name: str = "value",
    id_column: str = "id",
    value_column: str | None = None,
    iqr_multiplier: float = DEFAULT_IQR_MULTIPLIER,
    z_threshold: float = DEFAULT_Z_THRESHOLD,
) -> tuple[NumericOutlierMetricSummary, list[OutlierRecordFinding]]:
    """
    Detect statistical outliers via IQR (`1.5 * IQR`) and sample Z-score (`|z| > 3`).

    Gracefully skips IQR when `IQR == 0` and skips Z-score when `std == 0` without
    raising `ZeroDivisionError` or flooding constant/degenerate columns.
    """
    mult = validate_positive_param(iqr_multiplier, "iqr_multiplier")
    z_lim = validate_positive_param(z_threshold, "z_threshold")

    val_col = value_column or column_name
    pairs = _extract_numeric_pairs(records, id_column=id_column, value_column=val_col)
    if is_sensitive_pk_column(id_column):
        pairs = [(redact_pk_value(id_column, rid), val) for rid, val in pairs]

    tbl_label = table_name or "records"
    n = len(pairs)
    if n < 2:
        val_only = float(pairs[0][1]) if n == 1 else 0.0
        summary = NumericOutlierMetricSummary(
            table_name=tbl_label,
            column_name=column_name,
            sample_count=n,
            q1=val_only,
            q3=val_only,
            iqr=0.0,
            mean=val_only,
            std=0.0,
            lower_iqr_fence=val_only,
            upper_iqr_fence=val_only,
            iqr_outlier_count=0,
            zscore_outlier_count=0,
            both_method_count=0,
            total_flagged_count=0,
            zero_iqr_constant=True,
            zero_std_constant=True,
            iqr_status="insufficient_rows",
            zscore_status="insufficient_rows",
            diagnostic_summary=f"{tbl_label}.{column_name} has {n} numeric value(s) — skipped (< 2)",
        )
        return summary, []

    values = np.asarray([val for _, val in pairs], dtype=np.float64)
    q1, q3 = (float(x) for x in np.percentile(values, [25.0, 75.0]))
    iqr = max(0.0, q3 - q1)
    mean = float(np.mean(values))
    std = float(np.std(values, ddof=1))

    zero_iqr = iqr <= _CONSTANT_EPS
    zero_std = std <= _CONSTANT_EPS

    lower_fence = q1 - mult * iqr
    upper_fence = q3 + mult * iqr
    fences_finite = math.isfinite(lower_fence) and math.isfinite(upper_fence)
    iqr_enabled = (not zero_iqr) and fences_finite

    findings: list[OutlierRecordFinding] = []
    iqr_cnt = 0
    z_cnt = 0
    both_cnt = 0

    for rid, val in pairs:
        iqr_flag = iqr_enabled and (val < lower_fence or val > upper_fence)
        z_val = ((val - mean) / std) if not zero_std else None
        z_flag = z_val is not None and abs(z_val) > z_lim

        if not (iqr_flag or z_flag):
            continue

        if iqr_flag:
            iqr_cnt += 1
        if z_flag:
            z_cnt += 1
        if iqr_flag and z_flag:
            both_cnt += 1

        direction: Literal["HIGH", "LOW"] = "HIGH" if val >= mean else "LOW"
        if iqr_flag and z_flag:
            severity: Literal["HIGH", "MEDIUM", "LOW"] = "HIGH"
        elif z_flag:
            severity = "MEDIUM"
        else:
            severity = "MEDIUM" if direction == "HIGH" else "LOW"

        tier: RepairTier = "Tier 3 Human" if (iqr_flag and z_flag) else "Tier 2 AI-Assist"
        z_txt = f"{z_val:+.2f}" if z_val is not None else "n/a"
        fence_txt = f"[{lower_fence:,.2f}, {upper_fence:,.2f}]" if fences_finite else "overflow"
        findings.append(
            OutlierRecordFinding(
                table_name=table_name,
                column_name=column_name,
                record_id=rid,
                metric_value=round(val, 4),
                iqr_flagged=iqr_flag,
                zscore_flagged=z_flag,
                z_score=round(z_val, 3) if z_val is not None else None,
                direction=direction,
                severity=severity,
                repair_tier=tier,
                diagnostic_summary=(
                    f"{tbl_label}#{rid}.{column_name}={val:,.2f} ({direction}, z={z_txt}, "
                    f"iqr_fence={fence_txt})"
                ),
            )
        )

    findings.sort(
        key=lambda f: (-abs(f.z_score or 0.0), -abs(f.metric_value), sort_key_mixed_id(f.record_id))
    )

    iqr_status: Literal["evaluated", "skipped_zero_iqr", "skipped_overflow", "insufficient_rows"]
    if zero_iqr:
        iqr_status = "skipped_zero_iqr"
    elif not fences_finite:
        iqr_status = "skipped_overflow"
    else:
        iqr_status = "evaluated"

    summary = NumericOutlierMetricSummary(
        table_name=tbl_label,
        column_name=column_name,
        sample_count=n,
        q1=round(q1, 4),
        q3=round(q3, 4),
        iqr=round(iqr, 4),
        mean=round(mean, 4),
        std=round(std, 4),
        lower_iqr_fence=round(lower_fence, 4) if math.isfinite(lower_fence) else 0.0,
        upper_iqr_fence=round(upper_fence, 4) if math.isfinite(upper_fence) else 0.0,
        iqr_outlier_count=iqr_cnt,
        zscore_outlier_count=z_cnt,
        both_method_count=both_cnt,
        total_flagged_count=len(findings),
        zero_iqr_constant=zero_iqr,
        zero_std_constant=zero_std,
        iqr_status=iqr_status,
        zscore_status="skipped_zero_std" if zero_std else "evaluated",
        diagnostic_summary=(
            f"{tbl_label}.{column_name}: n={n}, Q1={q1:,.2f}, Q3={q3:,.2f}, IQR={iqr:,.2f}, "
            f"mean={mean:,.2f}, std={std:,.2f}, flagged={len(findings)}"
        ),
    )
    return summary, findings


# ---------------------------------------------------------------------------
# Live PostgreSQL Scanner, Report Renderer & CLI
# ---------------------------------------------------------------------------
@log_execution("data_quality.rules.outliers")
def scan_schema_outliers(
    session: Session | None = None,
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    targets: Sequence[OutlierTargetSpec] = DEFAULT_OUTLIER_TARGETS,
    iqr_multiplier: float = DEFAULT_IQR_MULTIPLIER,
    z_threshold: float = DEFAULT_Z_THRESHOLD,
) -> OutlierScanReport:
    """
    Scan target numeric amounts, prices, quantities, and profit margins in `schema`
    using IQR (`1.5 * IQR`) and sample Z-score (`|z| > 3`).
    """
    iqr_multiplier = validate_positive_param(iqr_multiplier, "iqr_multiplier")
    z_threshold = validate_positive_param(z_threshold, "z_threshold")

    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for outlier scan (%s)", exc)
        return OutlierScanReport(
            schema_name=schema,
            iqr_multiplier=iqr_multiplier,
            z_threshold=z_threshold,
        )

    def _run(active_session: Any) -> OutlierScanReport:
        if isinstance(active_session, Session):
            with active_session.no_autoflush:
                return _run_no_flush(active_session)
        return _run_no_flush(active_session)

    def _run_no_flush(active_session: Any) -> OutlierScanReport:
        meta = schema_metadata or inspect_schema(session=active_session, schema=schema)
        if meta.table_count == 0:
            return OutlierScanReport(
                schema_name=schema,
                iqr_multiplier=iqr_multiplier,
                z_threshold=z_threshold,
            )

        summaries: list[NumericOutlierMetricSummary] = []
        findings: list[OutlierRecordFinding] = []
        errors: list[str] = []

        for spec in targets:
            t_meta = meta.tables.get(spec.table_name)
            if t_meta is None or t_meta.is_empty:
                continue
            col_names = {c.name for c in t_meta.columns}
            if not all(rc in col_names for rc in spec.required_columns):
                continue

            pk_cols = resolve_row_key_columns(t_meta)
            pk_select = ", ".join(quote_ident(c) for c in pk_cols)
            select_prefix = f"{pk_select}, " if pk_select else ""
            order_clause = f" ORDER BY {pk_select}" if pk_select else ""
            metric_expr = spec.sql_expression or quote_ident(spec.column_name)
            sql = (
                f"SELECT {select_prefix}({metric_expr})::double precision AS metric_val "
                f"FROM {quote_ident(schema)}.{quote_ident(spec.table_name)}"
                f"{order_clause}"
            )
            try:
                rows = execute_in_savepoint(
                    active_session,
                    lambda ex, q=sql: ex.execute(text(q)).mappings().all(),
                )
                pairs = [
                    (format_safe_record_id(row, pk_cols, idx), row["metric_val"])
                    for idx, row in enumerate(rows, start=1)
                ]
                summary, detected = detect_numeric_outliers(
                    pairs,
                    table_name=spec.table_name,
                    column_name=spec.column_name,
                    iqr_multiplier=iqr_multiplier,
                    z_threshold=z_threshold,
                )
                summaries.append(summary)
                findings.extend(detected)
            except Exception as exc:  # noqa: BLE001
                code = classify_scan_error(exc)
                logger.error(
                    "Outlier scan failed on %r.%r (%s)", spec.table_name, spec.column_name, code
                )
                errors.append(f"outliers.{spec.table_name}.{spec.column_name}: {code}")

        return OutlierScanReport(
            schema_name=schema,
            iqr_multiplier=iqr_multiplier,
            z_threshold=z_threshold,
            summaries=summaries,
            findings=findings,
            errors=errors,
        )

    if session is None:
        with get_app_session() as app_session:
            begin_repeatable_read_sync(app_session)
            report = _run(app_session)
    else:
        begin_repeatable_read_sync(session)
        report = _run(session)

    logger.info(
        "Outlier audit '%s': %d metrics analyzed, %d outlier records flagged",
        schema,
        len(report.summaries),
        len(report.findings),
    )
    return report


def render_outliers_markdown(report: OutlierScanReport) -> str:
    """Render non-PII Markdown summary report for `OutlierScanReport`."""
    lines: list[str] = [
        f"# Statistical Outlier Diagnostics (`{report.schema_name}`)",
        "",
        f"*Generated by `data_quality/rules/outliers.py` on `{report.generated_at.isoformat()}` — IDs, fences, and Z-scores only, zero raw PII.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{report.schema_name}` |",
        f"| IQR Multiplier | {report.iqr_multiplier:.2f} |",
        f"| Z-Score Threshold | abs(z) > {report.z_threshold:.2f} |",
        f"| Metrics Evaluated | {len(report.summaries):,} |",
        f"| Total Outlier Flags | {len(report.findings):,} |",
        "",
        "## Metric Distribution & Outlier Summary",
        "",
    ]

    if report.summaries:
        lines.extend(
            [
                "| Table.Column | Rows | Q1 | Q3 | IQR | Upper Fence | IQR Outliers | abs(z) > 3 Outliers | Flagged Total |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for s in report.summaries:
            lines.append(
                f"| `{s.table_name}.{s.column_name}` | {s.sample_count:,} | {s.q1:,.2f} | {s.q3:,.2f} | "
                f"{s.iqr:,.2f} | {s.upper_iqr_fence:,.2f} | {s.iqr_outlier_count:,} | "
                f"{s.zscore_outlier_count:,} | {s.total_flagged_count:,} |"
            )
    else:
        lines.append("_No numeric metrics evaluated._")

    lines.extend(["", "## High-Severity Outliers (Flagged by Both IQR and Z-Score)", ""])
    high_findings = [f for f in report.findings if f.iqr_flagged and f.zscore_flagged][:25]
    if high_findings:
        lines.extend(["| Metric | Record ID | Value | Z-Score | Direction |", "|---|---|---:|---:|---|"])
        for f in high_findings:
            z_txt = f"{f.z_score:+.2f}" if f.z_score is not None else "n/a"
            lines.append(
                f"| `{f.table_name or 'records'}.{f.column_name}` | `{f.record_id}` | "
                f"{f.metric_value:,.2f} | {z_txt} | `{f.direction}` |"
            )
    else:
        lines.append("_No dual-method extreme outliers detected._")

    if report.errors:
        lines.extend(["", "## Scan Errors", ""])
        for err in report.errors:
            lines.append(f"- `{err}`")

    return "\n".join(lines).rstrip() + "\n"


def export_outliers_artifacts(
    report: OutlierScanReport | None = None,
    *,
    schema: str = "raw",
    iqr_multiplier: float = DEFAULT_IQR_MULTIPLIER,
    z_threshold: float = DEFAULT_Z_THRESHOLD,
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[OutlierScanReport, Path, Path]:
    """Run statistical outlier scan (if `report` not supplied) and write JSON + Markdown artifacts."""
    json_target, md_target = resolve_distinct_export_paths(
        json_path,
        markdown_path,
        DEFAULT_OUTLIERS_JSON_PATH,
        DEFAULT_OUTLIERS_MD_PATH,
    )
    resolved = (
        report
        if report is not None
        else scan_schema_outliers(
            schema=schema,
            iqr_multiplier=iqr_multiplier,
            z_threshold=z_threshold,
        )
    )
    atomic_write_text(json_target, resolved.model_dump_json(indent=2))
    atomic_write_text(md_target, render_outliers_markdown(resolved))
    logger.info("Wrote outlier diagnostics -> %s, %s", json_target, md_target)
    return resolved, json_target, md_target


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run non-mutating IQR (1.5x) and Z-score (|z| > 3) statistical outlier detection."
    )
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to inspect (default: raw)")
    parser.add_argument("--iqr-multiplier", type=float, default=DEFAULT_IQR_MULTIPLIER)
    parser.add_argument("--z-threshold", type=float, default=DEFAULT_Z_THRESHOLD)
    parser.add_argument("--json-out", type=Path, default=None, help="Output JSON report path")
    parser.add_argument("--md-out", type=Path, default=None, help="Output Markdown report path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint validating args and reporting partial errors cleanly."""
    setup_logging()
    args = _parse_args(argv)
    try:
        validate_schema_name(args.schema)
        rep, j_out, m_out = export_outliers_artifacts(
            schema=args.schema,
            iqr_multiplier=args.iqr_multiplier,
            z_threshold=args.z_threshold,
            json_path=args.json_out,
            markdown_path=args.md_out,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"Outlier audit '{rep.schema_name}': {len(rep.summaries)} metrics evaluated, "
        f"{len(rep.findings)} outlier records flagged -> {j_out}, {m_out}"
    )
    if rep.errors:
        print(
            f"Error: Outlier audit completed with {len(rep.errors)} partial failure(s): "
            f"{'; '.join(rep.errors)}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
